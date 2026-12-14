"""目录前台受4秒预算约束，完整任务在后台原子补全且不重复扇出。"""
import asyncio
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import app as appmod
import client as clientmod
from tests.test_vod_line_folders import brief, target


class FolderFullResponseTests(unittest.IsolatedAsyncioTestCase):
    async def _run_delayed_refresh(self, *, stale: bool, cold: bool) -> tuple[dict, dict]:
        original = brief()
        original["lines"] = {"youku::m3u8": [{"title": "正片", "url": "https://old/v"}]}
        merged = dict(original)
        merged["lines"] = dict(original["lines"], **{
            "new-cms::m3u8": [{"title": "正片", "url": "https://new/v"}]})
        current = {"brief": None if cold else original}
        loop = asyncio.get_running_loop()
        pending = loop.create_future()

        async def finish_full():
            await asyncio.sleep(0.03)
            current["brief"] = merged
            pending.set_result(merged)

        worker = asyncio.create_task(finish_full())
        immediate = loop.create_future()
        immediate.set_result(original)
        seen = {} if cold else {"og": "old" if stale else "current"}
        with patch.object(appmod, "_FOLDER_BIND_WAIT", 0.001), \
                patch.object(appmod, "_FOLDER_FULL_WAIT", 0.2), \
                patch.object(appmod, "_FOLDER_SOURCE_HASH", "current"), \
                patch.object(appmod, "_FOLDER_SOURCE_SEEN", seen), \
                patch.object(appmod, "_FOLDER_FULL_TASKS", {"og": pending}), \
                patch.object(appmod, "_folder_sources_changed", return_value=False), \
                patch.object(appmod.store, "get_title_by_guid",
                             side_effect=lambda _guid: current["brief"]), \
                patch.object(appmod.store, "target_lines",
                             side_effect=lambda _brief: [target(line)
                                 for line in (current["brief"] or {}).get("lines", {})]), \
                patch.object(appmod, "_start_folder_bind",
                             return_value=pending if stale else immediate), \
                patch.object(appmod, "ensure_folder_bound", new=AsyncMock(return_value=None)), \
                patch.object(appmod.chart_cache, "get_guid",
                             return_value={"title": "测试片", "year": "2026"}), \
                patch.object(appmod.catalog, "find_brief_by_guid",
                             return_value=None), \
                patch.object(appmod, "_XIAOYA_MAN_EPS", {}), \
                patch.object(appmod, "_PANSOU_MEDIA_MAP", {}), \
                patch.object(appmod, "_vod_resume_index", return_value=0), \
                patch.object(appmod, "_xiaoya_available", return_value=False), \
                patch.object(appmod, "_vod_pansou_card", return_value=None):
            response = await appmod._vod_line_folder(
                "og", {}, clientmod.Client(kind="ios"))
        await worker
        return json.loads(response.body)["data"], current

    async def test_stale_source_joins_existing_full_task_within_budget(self):
        data, current = await self._run_delayed_refresh(stale=True, cold=False)
        self.assertEqual(data["total"], 2)
        self.assertIn("new-cms｜", str(data["list"]))
        self.assertEqual(len(current["brief"]["lines"]), 2)

    async def test_incomplete_lines_return_lkg_while_same_task_finishes(self):
        # 契约在 W2 改变：旧契约是"先回旧线（total=1）、后台任务稍后补"，
        # 量的是已废弃的 _FOLDER_FULL_WAIT；新契约是同一次请求内分档等待，
        # 后台任务在 2s 档内完成时首响就带补全后的线。
        data, current = await self._run_delayed_refresh(stale=False, cold=False)
        self.assertEqual(data["total"], 2)
        self.assertIs(data["partial"], True)  # real=2 < 4，仍未满墙
        self.assertIn("new-cms｜", str(data["list"]))
        # 同一个后台任务补全，不另起搜索、不丢旧线。
        self.assertEqual(set(current["brief"]["lines"]), {"youku::m3u8", "new-cms::m3u8"})

    async def test_cold_folder_does_not_wait_a_second_time_for_full_task(self):
        data, current = await self._run_delayed_refresh(stale=False, cold=True)
        self.assertEqual(data["total"], 0)
        self.assertEqual(data["list"], [])
        self.assertEqual(set(current["brief"]["lines"]), {"youku::m3u8", "new-cms::m3u8"})


if __name__ == "__main__":
    unittest.main()
