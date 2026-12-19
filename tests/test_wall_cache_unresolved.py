"""线路墙磁盘缓存不得下发当前解析不到固定线目标的旧卡（2026-12-17）。

现场：进程重启后 store 重建，state/line_folders.json 里还留着「热热｜APP」旧卡，
但该源线尚未重新合并进 store/catalog；用户点卡 → stream/list 固定线入口
_fixed_media_target 返回 None → 410「固定线路已失效」→ 客户端显示播放出错。
契约：缓存快出前按点击时同一解析器校验，不可解析的卡暂不出墙，后台补全后再出。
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


class WallCacheUnresolvedTests(unittest.IsolatedAsyncioTestCase):
    def test_unresolved_fixed_line_is_not_playable(self):
        row = _row("og1", "pyspider-sub-x::热热｜APP", "热热｜APP｜片")
        with patch.object(appmod, "_fixed_media_target", return_value=None):
            self.assertFalse(appmod._wall_row_playable(row))

    def test_resolved_fixed_line_is_playable(self):
        row = _row("og1", "custom_a::m3u8", "源A｜片")
        with patch.object(appmod, "_fixed_media_target",
                          return_value={"line": "custom_a::m3u8"}):
            self.assertTrue(appmod._wall_row_playable(row))

    def test_t4_virtual_line_is_left_to_t4_pipeline(self):
        row = _row("og1", "builtin-t4::源A", "源A｜片")
        with patch.object(appmod, "_fixed_media_target", return_value=None):
            self.assertTrue(appmod._wall_row_playable(row))

    def test_non_fixed_card_is_kept(self):
        self.assertTrue(appmod._wall_row_playable({"guid": "fnmedia-line-folder:og1"}))
        self.assertTrue(appmod._wall_row_playable({"guid": "plain-guid"}))
        self.assertTrue(appmod._wall_row_playable({}))

    def test_resolver_exception_drops_row_not_500(self):
        row = _row("og1", "custom_a::m3u8", "源A｜片")
        with patch.object(appmod, "_fixed_media_target",
                          side_effect=RuntimeError("boom")):
            self.assertFalse(appmod._wall_row_playable(row))

    def test_filter_keeps_playable_and_logs_dropped(self):
        keep = _row("og1", "custom_a::m3u8", "源A｜片")
        drop = _row("og1", "pyspider-sub-x::热热｜APP", "热热｜APP｜片")
        self.assertTrue(json.dumps(keep, ensure_ascii=False))
        with patch.object(appmod, "_fixed_media_target",
                          side_effect=lambda guid: (
                              {"line": "custom_a::m3u8"}
                              if guid == keep["guid"] else None)):
            with self.assertLogs("fnmedia", level="WARNING") as logs:
                kept, dropped = appmod._filter_wall_cache_rows("og1", [keep, drop])
        self.assertEqual([r["guid"] for r in kept], [keep["guid"]])
        self.assertEqual(dropped, 1)
        self.assertTrue(any("wall_cache skip_unresolved" in line
                            for line in logs.output))

    async def test_disk_cache_response_hides_unresolved_card_and_triggers_rebind(self):
        keep = _row("og1", "custom_a::m3u8", "源A｜片")
        drop = _row("og1", "pyspider-sub-x::热热｜APP", "热热｜APP｜片")
        cache = {"title": "片", "total": 2, "category": "Movie",
                 "lines": 2, "list": [keep, drop]}
        started = []

        def _start(guid, *, force=False):
            started.append((guid, force))
            return None

        patches = [
            patch.object(appmod, "_wall_cache_get", return_value=dict(cache)),
            patch.object(appmod, "_wall_cache_superseded", return_value=False),
            patch.object(appmod, "_wall_cache_put"),
            patch.object(appmod, "_start_folder_bind", new=_start),
            patch.object(appmod, "_wall_speed_kick_cached"),
            patch.object(appmod, "_register_wall_rows"),
            patch.object(appmod.clientmod, "normalize_cards",
                         new=lambda rows, client: rows),
            patch.object(appmod, "_fixed_media_target",
                         side_effect=lambda guid: (
                             {"line": "custom_a::m3u8"}
                             if guid == keep["guid"] else None)),
        ]
        for p in patches:
            p.start()
        try:
            with self.assertLogs("fnmedia", level="WARNING"):
                resp = await appmod._vod_line_folder(
                    "og1", {}, clientmod.Client(kind="android"))
        finally:
            for p in reversed(patches):
                p.stop()
        data = json.loads(resp.body)["data"]
        self.assertEqual(data["total"], 1)
        self.assertEqual([r["guid"] for r in data["list"]], [keep["guid"]])
        self.assertIs(data["partial"], True,
                      "旧卡被滤掉后墙不完整，客户端应自动补拉")
        self.assertEqual(started, [("og1", True)],
                         "必须后台强制补全，让被滤线路重新可用")

    async def test_disk_cache_all_unresolved_falls_through_not_empty_stale_wall(self):
        drop = _row("og1", "pyspider-sub-x::热热｜APP", "热热｜APP｜片")
        cache = {"title": "片", "total": 1, "category": "Movie",
                 "lines": 1, "list": [drop]}
        bound = []

        async def _ensure(guid, *, force=False):
            bound.append(guid)
            return None

        patches = [
            patch.object(appmod, "_wall_cache_get", return_value=dict(cache)),
            patch.object(appmod, "_wall_cache_superseded", return_value=False),
            patch.object(appmod, "_wall_cache_put"),
            patch.object(appmod, "_start_folder_bind"),
            patch.object(appmod, "_wall_speed_kick_cached"),
            patch.object(appmod, "_register_wall_rows"),
            patch.object(appmod.clientmod, "normalize_cards",
                         new=lambda rows, client: rows),
            patch.object(appmod.store, "get_title_by_guid", return_value=None),
            patch.object(appmod.catalog, "find_brief_by_guid", return_value=None),
            patch.object(appmod, "ensure_folder_bound", new=_ensure),
            patch.object(appmod, "_folders_state_load", return_value={}),
            patch.object(appmod, "_folder_response_headers", return_value={}),
            patch.object(appmod, "_fixed_media_target", return_value=None),
        ]
        for p in patches:
            p.start()
        try:
            with self.assertLogs("fnmedia", level="WARNING"):
                resp = await appmod._vod_line_folder(
                    "og1", {}, clientmod.Client(kind="android"))
        finally:
            for p in reversed(patches):
                p.stop()
        data = json.loads(resp.body)["data"]
        self.assertEqual(data["total"], 0)
        self.assertEqual(data["list"], [])
        self.assertEqual(bound, ["og1"],
                         "全不可解析时应走重建/绑定路径而不是复用空旧快照")


if __name__ == "__main__":
    unittest.main()
