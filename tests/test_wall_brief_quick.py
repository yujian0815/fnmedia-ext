"""分页 brief 的已知线数直接出墙：点开先看到已到线路，不等在途聚合。

海量库翻页时 catalog 分页 brief 已经带线；点开这部片的线路墙时，本片还没进
store，线路只存在于 catalog brief。旧行为会因为存在在途聚合任务而进入
1.6~4s 分档等待（用户看到空白墙）。新契约：`_brief_from_catalog` 为真且有
≥1 条已知线时立刻用这些线出墙（partial=true），后台继续补全。
"""
import asyncio
import json
import time
import unittest
from unittest.mock import patch

from tests.test_vod_line_folders import brief, target

import app as appmod
import client as clientmod


async def _no_bind(*_a, **_kw):
    return None


class BriefLinesQuickTests(unittest.IsolatedAsyncioTestCase):
    async def _call_with_catalog_brief(self, *, with_lines=True):
        original = brief()
        original["lines"] = ({"baofeng::bfzym3u8": [
            {"title": "正片", "url": "https://baofeng.test/v.m3u8"}]}
            if with_lines else {})
        loop = asyncio.get_running_loop()
        pending = loop.create_future()          # 在途聚合，永不完成
        patches = [
            patch.object(appmod.store, "get_title_by_guid", return_value=None),
            patch.object(appmod.catalog, "find_brief_by_guid",
                         return_value=original),
            patch.object(appmod, "_folder_sources_changed",
                         new=lambda: False),
            patch.object(appmod, "_FOLDER_SOURCE_HASH", "cur"),
            patch.object(appmod, "_FOLDER_SOURCE_SEEN", {"og": "cur"}),
            patch.object(appmod, "_FOLDER_FULL_TASKS", {"og": pending}),
            patch.object(appmod, "_start_folder_bind",
                         new=lambda *a, **kw: pending),
            patch.object(appmod.store, "target_lines",
                         side_effect=lambda _b: (
                             [target("baofeng::bfzym3u8")] if with_lines else [])),
            patch.object(appmod, "ensure_folder_bound",
                         new=_no_bind),
            patch.object(appmod.chart_cache, "get_guid", return_value={}),
            patch.object(appmod, "_XIAOYA_MAN_EPS", {}),
            patch.object(appmod, "_PANSOU_MEDIA_MAP", {}),
            patch.object(appmod, "_xiaoya_available", return_value=False),
            patch.object(appmod, "_vod_pansou_card", return_value=None),
            patch.object(appmod, "_vod_line_card",
                         new=lambda b, line, idx, og: {"line": line,
                                                       "episodes": []}),
            patch.object(appmod.clientmod, "normalize_cards",
                         new=lambda rows, client: rows),
            patch.object(appmod, "_FOLDER_WALL_HARD_WAIT", 0.05),
            patch.object(appmod, "_FOLDER_WALL_TIER1_WAIT", 0.05),
            patch.object(appmod, "_wall_soft_used", return_value=0),
            patch.object(appmod, "_wall_cooldown_ok", return_value=True),
        ]
        for p in patches:
            p.start()
        try:
            t0 = time.monotonic()
            with self.assertLogs("fnmedia", level="INFO") as logs:
                resp = await appmod._vod_line_folder(
                    "og", {}, clientmod.Client(kind="ios"))
            elapsed = time.monotonic() - t0
        finally:
            for p in reversed(patches):
                p.stop()
            pending.cancel()
        return elapsed, json.loads(resp.body)["data"], "\n".join(logs.output)

    async def test_catalog_brief_lines_render_without_waiting_inflight(self):
        elapsed, data, logs = await self._call_with_catalog_brief()
        self.assertLess(elapsed, 0.3,
                        "分页 brief 已知线仍进了等待分支：%.3fs" % elapsed)
        self.assertIn("needs_full reason=quick", logs)
        self.assertTrue(data["list"], "已知线路必须直接出卡")
        self.assertEqual(data["list"][0]["line"], "baofeng::bfzym3u8")
        self.assertIs(data["partial"], True, "仍有源在跑时必须标 partial")

    async def test_catalog_brief_without_lines_is_honest_empty(self):
        # 分页 brief 没有任何已知线时不能凭快路径造卡：仍是空墙，交给后台聚合。
        _elapsed, data, _logs = await self._call_with_catalog_brief(
            with_lines=False)
        self.assertEqual(data["total"], 0)
        self.assertEqual(data["list"], [])


if __name__ == "__main__":
    unittest.main()
