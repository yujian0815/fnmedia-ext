"""缓存线路墙的 PanSou 网盘卡投影。

背景：线路墙快照可能建于 PanSou 未启用/全局搜索尚未出卡/旧版本，
命中缓存早退时旧实现直接返回快照行，网盘卡要等 6h TTL 或手动刷新。
反向关闭 PanSou 后旧快照里的网盘卡也必须立即撤下，且撤卡不能把墙误判成
"有不可解析线路"从而触发后台强制补全。
"""
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(os.environ.get("FNM_REPO_ROOT") or Path(__file__).resolve().parents[1])
for p in (ROOT / "proxy", ROOT / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import app as appmod  # noqa: E402
import client as clientmod  # noqa: E402


def _row(og, line, title, index=0):
    eg = appmod.episode_guid(og, "", index)
    return {
        "guid": appmod._line_item_guid(og, line, index),
        "media_guid": appmod.ep_media_guid(eg, line),
        "video_guid": appmod.ep_video_guid(eg, line),
        "title": title, "type": "Movie",
    }


def _pansou_row(og="og1", index=0, title="🎞️网盘高清（PanSou）｜片"):
    return {
        "guid": appmod._line_item_guid(og, appmod.PANSOU_LINE, index),
        "play_item_guid": appmod._line_item_guid(og, appmod.PANSOU_LINE, index),
        "title": title, "type": "Movie", "can_play": 1,
    }


class WallPansouProjectionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        appmod._WALL_FORCE_SERVED.clear()

    def tearDown(self):
        appmod._WALL_FORCE_SERVED.clear()

    def test_helper_appends_card_from_current_brief(self):
        row = _row("og1", "custom_a::m3u8", "源A｜片")
        calls = []
        brief = {"guid": "og1", "title": "片", "type_name": "电影"}
        with patch.object(appmod, "_pansou_available", return_value=True), \
                patch.object(appmod.store, "get_title_by_guid", return_value=brief), \
                patch.object(appmod, "_vod_resume_index", return_value=0), \
                patch.object(appmod, "_vod_pansou_card",
                             side_effect=lambda b, i, p: calls.append((b, i, p)) or _pansou_row()):
            rows = appmod._wall_rows_with_pansou("og1", [row], "片", "Movie")
        self.assertEqual([r["guid"] for r in rows], [row["guid"], _pansou_row()["guid"]])
        self.assertEqual(calls, [(brief, 0, "og1")])

    def test_helper_replaces_cached_card_without_duplicating(self):
        row = _row("og1", "custom_a::m3u8", "源A｜片")
        stale = _pansou_row(title="旧网盘卡｜片")
        fresh = _pansou_row(title="🎞️网盘高清（PanSou）｜片")
        with patch.object(appmod, "_pansou_available", return_value=True), \
                patch.object(appmod.store, "get_title_by_guid",
                             return_value={"guid": "og1", "title": "片"}), \
                patch.object(appmod, "_vod_resume_index", return_value=0), \
                patch.object(appmod, "_vod_pansou_card", return_value=fresh):
            rows = appmod._wall_rows_with_pansou("og1", [row, stale], "片", "Movie")
        pansou = [r for r in rows if appmod._wall_row_is_pansou(r)]
        self.assertEqual(len(pansou), 1)
        self.assertEqual(pansou[0]["title"], fresh["title"])

    def test_helper_removes_stale_card_when_pansou_disabled(self):
        row = _row("og1", "custom_a::m3u8", "源A｜片")
        stale = _pansou_row()
        with patch.object(appmod, "_pansou_available", return_value=False), \
                patch.object(appmod, "_vod_pansou_card") as card:
            rows = appmod._wall_rows_with_pansou("og1", [row, stale], "片", "Movie")
        self.assertEqual([r["guid"] for r in rows], [row["guid"]])
        card.assert_not_called()

    def test_helper_falls_back_to_title_and_tv_category_hint(self):
        row = dict(_row("og1", "custom_a::m3u8", "源A｜片"), number_of_episodes=12)
        seen = {}
        with patch.object(appmod, "_pansou_available", return_value=True), \
                patch.object(appmod.store, "get_title_by_guid", return_value=None), \
                patch.object(appmod.catalog, "find_brief_by_guid", return_value=None), \
                patch.object(appmod.chart_cache, "get_guid", return_value={}), \
                patch.object(appmod, "_vod_resume_index", return_value=0), \
                patch.object(appmod, "_vod_pansou_card",
                             side_effect=lambda b, i, p: seen.update(brief=b) or _pansou_row()):
            appmod._wall_rows_with_pansou("og1", [row], "片", "TV")
        self.assertEqual(seen["brief"]["type_name"], "电视剧")
        self.assertEqual(len(seen["brief"]["lines"]["__wall__"]), 12)

    async def _disk_cache_call(self, cache, *, available=True, start=None):
        started = []
        card = _pansou_row()

        def _start(guid, *, force=False):
            started.append((guid, force))
            return None

        def _fixed(guid):
            if appmod._wall_row_is_pansou({"guid": guid}):
                return {"line": appmod.PANSOU_LINE}
            return {"line": "custom_a::m3u8"}

        patches = [
            patch.object(appmod, "_wall_cache_get", return_value=dict(cache)),
            patch.object(appmod, "_wall_cache_superseded", return_value=False),
            patch.object(appmod, "_wall_cache_mark_generation"),
            patch.object(appmod, "_wall_cache_put"),
            patch.object(appmod, "_start_folder_bind", new=_start),
            patch.object(appmod, "_wall_speed_kick_cached"),
            patch.object(appmod, "_register_wall_rows"),
            patch.object(appmod, "_wall_prewarm_rows"),
            patch.object(appmod, "_pansou_available", return_value=available),
            patch.object(appmod.store, "get_title_by_guid",
                         return_value={"guid": "og1", "title": "片",
                                       "type_name": "电影"}),
            patch.object(appmod, "_vod_resume_index", return_value=0),
            patch.object(appmod, "_vod_pansou_card",
                         return_value=(card if available else None)),
            patch.object(appmod.clientmod, "normalize_cards",
                         new=lambda rows, client: rows),
            patch.object(appmod, "_fixed_media_target", side_effect=_fixed),
            patch.object(appmod, "_folder_response_headers", return_value={}),
        ]
        for p in patches:
            p.start()
        try:
            resp = await appmod._vod_line_folder(
                "og1", {}, clientmod.Client(kind="android"))
        finally:
            for p in reversed(patches):
                p.stop()
        return json.loads(resp.body)["data"], started

    async def test_disk_cache_hit_appends_pansou_card(self):
        keep = _row("og1", "custom_a::m3u8", "源A｜片")
        cache = {"title": "片", "total": 1, "category": "Movie",
                 "lines": 1, "list": [keep]}
        data, started = await self._disk_cache_call(cache)
        guids = [r["guid"] for r in data["list"]]
        self.assertEqual(data["total"], 2)
        self.assertEqual(len(data["list"]), 2)
        self.assertTrue(any(appmod._wall_row_is_pansou(r) for r in data["list"]))
        self.assertIs(data["partial"], False)
        self.assertEqual(started, [], "补齐网盘卡不应触发额外后台重建每请求")

    async def test_disk_cache_hit_drops_stale_pansou_card_when_disabled(self):
        keep = _row("og1", "custom_a::m3u8", "源A｜片")
        stale = _pansou_row()
        cache = {"title": "片", "total": 2, "category": "Movie",
                 "lines": 1, "list": [keep, stale]}
        data, started = await self._disk_cache_call(cache, available=False)
        self.assertEqual([r["guid"] for r in data["list"]], [keep["guid"]])
        self.assertEqual(data["total"], 1)
        self.assertIs(data["partial"], False,
                      "撤下失效网盘卡不是路由失效，不应触发后台强制补全")
        self.assertEqual(started, [])

    async def test_force_instant_cache_appends_pansou_card(self):
        keep = _row("og1", "custom_a::m3u8", "源A｜片")
        cache = {"title": "片", "total": 1, "category": "Movie",
                 "lines": 1, "list": [keep]}
        started = []
        card = _pansou_row()

        def _start(guid, *, force=False):
            started.append((guid, force))
            return None

        patches = [
            patch.object(appmod, "_wall_cache_get", return_value=dict(cache)),
            patch.object(appmod, "_wall_cache_superseded", return_value=False),
            patch.object(appmod, "_wall_cache_mark_generation"),
            patch.object(appmod, "_start_folder_bind", new=_start),
            patch.object(appmod, "_wall_speed_kick_cached"),
            patch.object(appmod, "_register_wall_rows"),
            patch.object(appmod, "_wall_prewarm_rows"),
            patch.object(appmod, "_wall_force_instant_mark"),
            patch.object(appmod, "_pansou_available", return_value=True),
            patch.object(appmod.store, "get_title_by_guid",
                         return_value={"guid": "og1", "title": "片"}),
            patch.object(appmod, "_vod_resume_index", return_value=0),
            patch.object(appmod, "_vod_pansou_card", return_value=card),
            patch.object(appmod.clientmod, "normalize_cards",
                         new=lambda rows, client: rows),
            patch.object(appmod, "_fixed_media_target",
                         side_effect=lambda guid: {
                             "line": (appmod.PANSOU_LINE
                                      if appmod._wall_row_is_pansou({"guid": guid})
                                      else "custom_a::m3u8")}),
            patch.object(appmod, "_folder_response_headers", return_value={}),
        ]
        for p in patches:
            p.start()
        try:
            resp = await appmod._vod_line_folder(
                "og1", {"refresh": 1}, clientmod.Client(kind="android"))
        finally:
            for p in reversed(patches):
                p.stop()
        data = json.loads(resp.body)["data"]
        self.assertEqual(data["total"], 2)
        self.assertTrue(any(appmod._wall_row_is_pansou(r) for r in data["list"]))
        self.assertIs(data["partial"], True)
        self.assertEqual(started, [("og1", True)])


if __name__ == "__main__":
    unittest.main()
