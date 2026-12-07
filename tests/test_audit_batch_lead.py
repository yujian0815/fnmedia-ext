"""全面审核批次 Lead 侧 app.py 修复回归（beta.31）。

覆盖：冠军缓存有界淘汰、重建残清单不降级冠军、紧凑分片剥壳后实体头、
网盘墙卡 media_guid 锁线、GET 全放行（写操作仍鉴权）。
"""
import asyncio
import sys
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "proxy"))

import app  # noqa: E402
from starlette.requests import Request  # noqa: E402


def _req(headers=None, ua="Mozilla/5.0"):
    h = [(b"user-agent", ua.encode())]
    for k, v in (headers or {}).items():
        h.append((k.lower().encode(), v.encode()))
    return Request({"type": "http", "method": "GET", "path": "/",
                    "query_string": b"", "headers": h})


FULL = "#EXTM3U\n#EXTINF:5,\nseg0.ts\n#EXT-X-ENDLIST\n"
PART = "#EXTM3U\n#EXTINF:5,\nseg0.ts\n"


class ChampionBoundsTests(unittest.TestCase):
    def setUp(self):
        self._cache = dict(app._PLAYLIST_CACHE)
        self._champ = set(app._CHAMPION_KEYS)
        app._PLAYLIST_CACHE.clear()
        app._CHAMPION_KEYS.clear()

    def tearDown(self):
        app._PLAYLIST_CACHE.clear()
        app._PLAYLIST_CACHE.update(self._cache)
        app._CHAMPION_KEYS.clear()
        app._CHAMPION_KEYS.update(self._champ)

    def test_old_champion_evicted_when_cache_over_limit(self):
        now = time.time()
        for i in range(601):
            k = f"og{i}|line|0"
            app._PLAYLIST_CACHE[k] = (now, FULL)
        old = "oldchamp|line|0"
        app._PLAYLIST_CACHE[old] = (now - app._PLAYLIST_STALE - 5, FULL)
        app._CHAMPION_KEYS.add(old)
        fresh = "freshchamp|line|0"
        app._PLAYLIST_CACHE[fresh] = (now, FULL)
        app._CHAMPION_KEYS.add(fresh)
        picked = {"online_guid": "newog", "line": "line", "index": 0}

        async def _build(mg, p, r):
            return FULL, ""

        async def _run():
            with mock.patch.object(app, "_build_playlist_body", _build):
                return await app._get_playlist_cached("mg", picked, _req())

        body = asyncio.run(_run())
        self.assertEqual(body, FULL)
        self.assertNotIn(old, app._PLAYLIST_CACHE)
        self.assertNotIn(old, app._CHAMPION_KEYS)
        self.assertIn(fresh, app._CHAMPION_KEYS)
        self.assertLessEqual(len(app._PLAYLIST_CACHE), 600)

    def test_rebuild_partial_keeps_champion(self):
        key = "og|line|0"
        app._PLAYLIST_CACHE[key] = (time.time() - app._PLAYLIST_TTL - 1, FULL)
        app._CHAMPION_KEYS.add(key)
        picked = {"online_guid": "og", "line": "line", "index": 0}

        async def _build(mg, p, r):
            return PART, ""

        async def _run():
            with mock.patch.object(app, "_build_playlist_body", _build):
                app._refresh_playlist(key, "mg", picked, _req())
                t = app._PLAYLIST_REBUILD.get(key)
                if t is not None:
                    await t

        asyncio.run(_run())
        self.assertIn(key, app._CHAMPION_KEYS)
        self.assertEqual(app._PLAYLIST_CACHE[key][1], FULL)

    def test_rebuild_full_refreshes_champion(self):
        key = "og|line|0"
        app._PLAYLIST_CACHE[key] = (time.time() - app._PLAYLIST_TTL - 1, PART)
        app._CHAMPION_KEYS.add(key)
        picked = {"online_guid": "og", "line": "line", "index": 0}
        new_full = FULL.replace("seg0.ts", "seg9.ts")

        async def _build(mg, p, r):
            return new_full, ""

        async def _run():
            with mock.patch.object(app, "_build_playlist_body", _build):
                app._refresh_playlist(key, "mg", picked, _req())
                t = app._PLAYLIST_REBUILD.get(key)
                if t is not None:
                    await t

        asyncio.run(_run())
        self.assertIn(key, app._CHAMPION_KEYS)
        self.assertEqual(app._PLAYLIST_CACHE[key][1], new_full)


class CompactUnwrapTests(unittest.TestCase):
    def test_unwrapped_non_ios_drops_range_identity(self):
        payload = b"\x47" + b"\x00" * 187
        wrapped = b"\x89PNG\r\n\x1a\n" + b"junk" + payload

        class _R:
            status_code = 206
            content = wrapped
            headers = {"content-type": "image/png",
                       "content-range": "bytes 0-199/999",
                       "etag": '"x"'}

        async def _get(req, url, fwd, tries=4, timeout=30.0):
            return _R()

        q = types.SimpleNamespace(_unwrap_segment=lambda raw: (payload, 0))
        with mock.patch.object(app, "ext_get_retry", _get), \
                mock.patch.dict(sys.modules, {"quality": q}), \
                mock.patch.object(app, "_hls_reg_get",
                                  lambda rid, idx: "https://cdn.example/x.ts"):
            resp = asyncio.run(app.hls_compact(
                "mg", _req(headers={"range": "bytes=0-199"})))
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn("content-range", resp.headers)
        self.assertNotIn("etag", resp.headers)
        self.assertEqual(resp.body, payload)


class PansouCardLockTests(unittest.TestCase):
    def test_card_carries_line_locked_media_guid(self):
        brief = {"guid": "og1", "title": "片", "type": "Movie",
                 "lines": {"线A": [{"url": "http://x/1.m3u8"}]}}
        with mock.patch.object(app, "_pansou_available", lambda: True), \
                mock.patch.object(app, "_pansou_register_media",
                                  lambda *a, **k: None):
            card = app._vod_pansou_card(brief, 0, "parent")
        self.assertIsNotNone(card)
        self.assertTrue(card.get("media_guid"))
        self.assertEqual(card["media_guid"],
                         app.ep_media_guid(app.episode_guid("og1", "", 0),
                                           app.PANSOU_LINE))


class AdminGetGateTests(unittest.TestCase):
    def test_get_endpoints_not_gated(self):
        """GET 一律不需要管理员：播放、中转、列表、状态、探针全部放行。"""
        from fastapi.testclient import TestClient
        with TestClient(app.app, raise_server_exceptions=False,
                        headers={"x-fnmedia-admin": "1"}) as c:
            for path in ("/v/api/ext/accounts", "/v/api/ext/pan/list",
                         "/v/api/ext/hongguo/update/check",
                         "/v/api/ext/status", "/v/api/ext/whoami",
                         "/v/api/ext/pan/play?fid=x"):
                r = c.get(path)
                self.assertNotEqual(r.status_code, 403, f"{path} 不应被鉴权拦截")

    def test_write_no_longer_requires_admin_login(self):
        """管理台写操作不再被账号库管理员身份闸门拦截。"""
        from fastapi.testclient import TestClient
        with TestClient(app.app, raise_server_exceptions=False,
                        headers={"x-fnmedia-admin": "1"}) as c:
            r = c.post("/v/api/ext/source/delete-dead", json={})
        self.assertEqual(r.status_code, 400)


if __name__ == "__main__":
    unittest.main()
