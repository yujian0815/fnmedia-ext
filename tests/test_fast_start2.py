"""用户 m58950 授权的预取/清单策略增强回归。"""
from __future__ import annotations

import asyncio
import os
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(os.environ.get("FNM_REPO_ROOT") or Path(__file__).resolve().parents[1])
for p in (ROOT / "proxy", ROOT / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import app as appmod
import segprefetch

SRC_A = "https://cdn.example.com/a.ts"


class KickFirstSegTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        segprefetch.clear()
        appmod._SEG_PREFETCH_TASKS.clear()

    def tearDown(self):
        segprefetch.clear()
        appmod._SEG_PREFETCH_TASKS.clear()

    def _body(self):
        line = appmod._seg_url("movie", SRC_A, "")
        return ("#EXTM3U\n#EXTINF:4.0,\n" + line + "\n").encode()

    async def test_kicks_first_seg_without_range_header(self):
        req = SimpleNamespace()
        with patch.object(appmod, "_client_of",
                          return_value=SimpleNamespace(kind=appmod.clientmod.WEB)), \
                patch.object(appmod, "_startup_direct", return_value=True), \
                patch.object(appmod, "_seg_remember_dec"), \
                patch.object(appmod, "_seg_kick_prefetch") as kick:
            appmod._kick_first_seg_for_picked(
                req, {"headers": {"Range": "bytes=0-", "Referer": "https://r/"}},
                self._body())
        kick.assert_called_once()
        args = kick.call_args[0]
        self.assertEqual(args[1], SRC_A)
        self.assertNotIn("Range", args[2])
        self.assertEqual(args[2].get("Referer"), "https://r/")

    async def test_skips_ios_and_already_ready(self):
        req = SimpleNamespace()
        with patch.object(appmod, "_client_of",
                          return_value=SimpleNamespace(kind=appmod.clientmod.IOS)), \
                patch.object(appmod, "_seg_remember_dec"), \
                patch.object(appmod, "_seg_kick_prefetch") as kick:
            appmod._kick_first_seg_for_picked(req, {}, self._body())
        kick.assert_not_called()
        segprefetch.put(SRC_A, 200, {"content-type": "video/mp2t"}, b"x" * 376)
        with patch.object(appmod, "_client_of",
                          return_value=SimpleNamespace(kind=appmod.clientmod.WEB)), \
                patch.object(appmod, "_startup_direct", return_value=True), \
                patch.object(appmod, "_seg_remember_dec"), \
                patch.object(appmod, "_seg_kick_prefetch") as kick:
            appmod._kick_first_seg_for_picked(req, {}, self._body())
        kick.assert_not_called()

    async def test_skips_non_direct_source(self):
        req = SimpleNamespace()
        with patch.object(appmod, "_client_of",
                          return_value=SimpleNamespace(kind=appmod.clientmod.WEB)), \
                patch.object(appmod, "_startup_direct", return_value=False), \
                patch.object(appmod, "_seg_remember_dec"), \
                patch.object(appmod, "_seg_kick_prefetch") as kick:
            appmod._kick_first_seg_for_picked(req, {}, self._body())
        kick.assert_not_called()


class WarmPlaylistTests(unittest.IsolatedAsyncioTestCase):
    async def test_warm_playlist_builds_then_kicks_first_seg(self):
        pending = []
        picked = {"online_guid": "og", "line": "cms::a", "index": 0,
                  "url": "https://x/a.m3u8", "headers": {}}
        with patch.dict(appmod._PLAYLIST_CACHE, clear=True), \
                patch.dict(appmod._PLAYLIST_FUT, clear=True), \
                patch.object(appmod, "_client_of",
                             return_value=SimpleNamespace(kind=appmod.clientmod.WEB)), \
                patch.object(appmod, "_get_playlist_cached",
                             new=AsyncMock(return_value="#EXTM3U\n")) as get, \
                patch.object(appmod, "_kick_first_seg_for_picked") as kick, \
                patch.object(appmod, "_bg_task",
                             side_effect=lambda c: pending.append(c)):
            appmod._warm_playlist("mg", picked, SimpleNamespace())
            self.assertEqual(len(pending), 1)
            await pending[0]
        get.assert_awaited_once()
        kick.assert_called_once()

    async def test_warm_playlist_fresh_cache_kicks_first_seg(self):
        picked = {"online_guid": "og", "line": "cms::a", "index": 0,
                  "url": "https://x/a.m3u8", "headers": {}}
        body = "#EXTM3U\n"
        with patch.dict(appmod._PLAYLIST_CACHE, clear=True), \
                patch.dict(appmod._PLAYLIST_FUT, clear=True), \
                patch.object(appmod, "_client_of",
                             return_value=SimpleNamespace(kind=appmod.clientmod.WEB)), \
                patch.object(appmod, "_get_playlist_cached",
                             new=AsyncMock()) as get, \
                patch.object(appmod, "_kick_first_seg_for_picked") as kick, \
                patch.object(appmod, "_bg_task") as bg:
            appmod._PLAYLIST_CACHE[appmod._playlist_cache_key(picked)] = (time.time(), body)
            appmod._warm_playlist("mg", picked, SimpleNamespace())
        kick.assert_called_once()
        get.assert_not_awaited()
        bg.assert_not_called()

    async def test_warm_playlist_inflight_kicks_first_seg_after_done(self):
        picked = {"online_guid": "og", "line": "cms::a", "index": 0,
                  "url": "https://x/a.m3u8", "headers": {}}
        pending = []
        fut = asyncio.get_running_loop().create_future()
        with patch.dict(appmod._PLAYLIST_CACHE, clear=True), \
                patch.dict(appmod._PLAYLIST_FUT, clear=True), \
                patch.object(appmod, "_client_of",
                             return_value=SimpleNamespace(kind=appmod.clientmod.WEB)), \
                patch.object(appmod, "_get_playlist_cached",
                             new=AsyncMock()) as get, \
                patch.object(appmod, "_kick_first_seg_for_picked") as kick, \
                patch.object(appmod, "_bg_task",
                             side_effect=lambda c: pending.append(c)):
            appmod._PLAYLIST_FUT[appmod._playlist_cache_key(picked)] = fut
            appmod._warm_playlist("mg", picked, SimpleNamespace())
            self.assertEqual(len(pending), 1)
            kick.assert_not_called()
            fut.set_result(b"#EXTM3U\n")
            await pending[0]
        kick.assert_called_once()
        get.assert_not_awaited()

    async def test_warm_playlist_does_not_enable_wall_reuse_for_ios(self):
        pending = []
        seen = {}
        picked = {"online_guid": "og", "line": "cms::a", "index": 0,
                  "url": "https://x/a.m3u8", "headers": {}}
        async def _get(*a, **kw):
            seen["flag"] = appmod._PREWARM_BUILD.get()
            return "#EXTM3U\n"
        with patch.dict(appmod._PLAYLIST_CACHE, clear=True), \
                patch.dict(appmod._PLAYLIST_FUT, clear=True), \
                patch.object(appmod, "_client_of",
                             return_value=SimpleNamespace(kind=appmod.clientmod.IOS)), \
                patch.object(appmod, "_get_playlist_cached", new=_get), \
                patch.object(appmod, "_kick_first_seg_for_picked") as kick, \
                patch.object(appmod, "_bg_task",
                             side_effect=lambda c: pending.append(c)):
            appmod._warm_playlist("mg", picked, SimpleNamespace())
            await pending[0]
        self.assertIs(seen.get("flag"), False)
        kick.assert_not_called()


class WallPrewarmTests(unittest.TestCase):
    def setUp(self):
        appmod._WALL_PREWARM_AT.clear()

    def tearDown(self):
        appmod._WALL_PREWARM_AT.clear()

    def _rows(self, n=5):
        rows = []
        for i in range(n):
            line = "cms::l%d" % i
            guid = appmod._line_item_guid("og", line, 0)
            rows.append({"guid": guid, "play_item_guid": guid,
                         "media_guid": "mg%d" % i})
        return rows

    def _resolve(self, og, line, idx, *a):
        return {"url": "https://x/%s.m3u8" % line, "line": line,
                "headers": {}, "index": idx, "online_guid": og}

    def test_prewarms_at_most_four_and_honours_cooldown(self):
        import time as _t
        with patch.object(appmod.store, "resolve_episode", side_effect=self._resolve), \
                patch.object(appmod, "_startup_direct", return_value=True), \
                patch.object(appmod, "_warm_playlist") as warm, \
                patch.dict(appmod._PLAYLIST_CACHE, clear=True), \
                patch.dict(appmod._PLAYLIST_FUT, clear=True):
            appmod._wall_prewarm_rows(self._rows(), object(), "og", 0, "片")
            self.assertEqual(warm.call_count, 4)
            lines = [c.args[1]["line"] for c in warm.call_args_list]
            self.assertEqual(lines, ["cms::l0", "cms::l1", "cms::l2", "cms::l3"])
            # 冷却期内重复调用不重复预热
            appmod._wall_prewarm_rows(self._rows(), object(), "og", 0, "片")
            self.assertEqual(warm.call_count, 4)
            # 冷却过期后可再次预热
            for k in list(appmod._WALL_PREWARM_AT):
                appmod._WALL_PREWARM_AT[k] = _t.time() - 60
            appmod._wall_prewarm_rows(self._rows(), object(), "og", 0, "片")
            self.assertEqual(warm.call_count, 8)

    def test_skips_non_direct_lines(self):
        def _resolve_html(og, line, idx, *a):
            return {"url": "https://x/%s.html" % line, "line": line,
                    "headers": {}, "index": idx, "online_guid": og}
        with patch.object(appmod.store, "resolve_episode", side_effect=_resolve_html), \
                patch.object(appmod, "_warm_playlist") as warm:
            appmod._wall_prewarm_rows(self._rows(), object(), "og", 0, "片")
        warm.assert_not_called()


class WarmReuseTests(unittest.IsolatedAsyncioTestCase):
    CAND = {"online_guid": "og", "line": "cms::a", "index": 0,
            "url": "https://x/a.m3u8", "headers": {}}

    def _body(self):
        return "#EXTM3U\n#EXTINF:4.0,\n" + appmod._seg_url("mg", SRC_A, "") + "\n"

    async def test_fresh_cache_or_inflight_allows_skip(self):
        key = appmod._playlist_cache_key(self.CAND)
        now = __import__("time").time()
        with patch.object(appmod, "_startup_direct", return_value=True), \
                patch.dict(appmod._PLAYLIST_CACHE, {key: (now, self._body())}, clear=True), \
                patch.dict(appmod._PLAYLIST_FUT, clear=True):
            self.assertTrue(appmod._warm_playlist_reusable(self.CAND))
            # 过期清单不再可复用
            appmod._PLAYLIST_CACHE[key] = (now - appmod._PLAYLIST_TTL - 1, self._body())
            self.assertFalse(appmod._warm_playlist_reusable(self.CAND))
        with patch.object(appmod, "_startup_direct", return_value=True), \
                patch.dict(appmod._PLAYLIST_CACHE, clear=True), \
                patch.dict(appmod._PLAYLIST_FUT, clear=True):
            fut = asyncio.get_running_loop().create_future()
            appmod._PLAYLIST_FUT[key] = fut
            self.assertTrue(appmod._warm_playlist_reusable(self.CAND))
            fut.set_result(None)
            self.assertFalse(appmod._warm_playlist_reusable(self.CAND))

    async def test_non_direct_or_empty_cache_does_not_skip_probe(self):
        key = appmod._playlist_cache_key(self.CAND)
        now = __import__("time").time()
        with patch.object(appmod, "_startup_direct", return_value=True), \
                patch.dict(appmod._PLAYLIST_CACHE, {key: (now, "#EXTM3U\n")}, clear=True), \
                patch.dict(appmod._PLAYLIST_FUT, clear=True):
            self.assertFalse(appmod._warm_playlist_reusable(self.CAND))
        with patch.object(appmod, "_startup_direct", return_value=False), \
                patch.dict(appmod._PLAYLIST_CACHE, {key: (now, self._body())}, clear=True), \
                patch.dict(appmod._PLAYLIST_FUT, clear=True):
            self.assertFalse(appmod._warm_playlist_reusable(self.CAND))


class WallRoutePrewarmTests(unittest.IsolatedAsyncioTestCase):
    CACHE = {
        "title": "测试片", "total": 2, "category": "Movie", "lines": 2,
        "at": 0.0, "list": [{"title": "源A｜测试片"}, {"title": "源B｜测试片"}],
    }

    def setUp(self):
        appmod._WALL_FORCE_SERVED.clear()

    def tearDown(self):
        appmod._WALL_FORCE_SERVED.clear()

    async def _call(self, body):
        async def _no_bind(*_a, **_kw):
            return None
        with patch.object(appmod, "_wall_cache_get", return_value=dict(self.CACHE)), \
                patch.object(appmod, "_wall_cache_superseded", return_value=False), \
                patch.object(appmod, "_wall_force_instant_ok", return_value=True), \
                patch.object(appmod, "_start_folder_bind", new=_no_bind), \
                patch.object(appmod, "_wall_speed_kick_cached"), \
                patch.object(appmod, "_register_wall_rows"), \
                patch.object(appmod, "_wall_prewarm_rows") as prewarm, \
                patch.object(appmod.clientmod, "normalize_cards",
                             new=lambda rows, client: rows):
            resp = await appmod._vod_line_folder(
                "og", body, appmod.clientmod.Client(kind="android"))
        return resp, prewarm

    async def test_cached_wall_still_prewarms_first_two_cards(self):
        resp, prewarm = await self._call({})
        self.assertEqual(resp.status_code, 200)
        prewarm.assert_called_once()
        rows, _req, og, _idx, title = prewarm.call_args[0]
        self.assertEqual(og, "og")
        self.assertEqual(title, "测试片")
        self.assertEqual(len(rows), 2)

    async def test_force_instant_wall_still_prewarms_first_two_cards(self):
        resp, prewarm = await self._call({"refresh": 1})
        self.assertEqual(resp.status_code, 200)
        prewarm.assert_called_once()
        rows, _req, og, _idx, title = prewarm.call_args[0]
        self.assertEqual(og, "og")
        self.assertEqual(title, "测试片")
        self.assertEqual(len(rows), 2)


if __name__ == "__main__":
    unittest.main()
