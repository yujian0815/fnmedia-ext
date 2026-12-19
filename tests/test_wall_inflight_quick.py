"""complete 相位 + 在途补全时也要先出墙（生产 3.2s 白屏回归）。

2026-12-13 生产日志：guid=6c6a8a7a… 首开 path=fast total_ms=976 rows=21
lines=2（快源先提交 2 条并标 complete），Android 客户端凭 partial 自动补拉
时全源聚合正在跑，旧 quick 条件被 `_wall_phase != "complete"` 挡掉 →
第二次请求 path=full bind_ms=3697、客户端 elapsed_ms=3219 才看到墙。

新契约：已有 ≥2 条真线、且**本片已有一个在途补全任务**跑过
_FOLDER_WALL_QUICK_AGE 时，无论相位是否 complete 都立刻用已到线路出墙
（partial=true），不新建任务、不改变首次播放的选线/竞速。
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


TWO_LINES = {
    "custom_a::m3u8": [{"title": "正片", "url": "https://a.test/v.m3u8"}],
    "custom_b::m3u8": [{"title": "正片", "url": "https://b.test/v.m3u8"}],
}


class InflightCompleteQuickTests(unittest.IsolatedAsyncioTestCase):
    async def _call(self, *, phase="complete", wait=0.5, inflight=True):
        b = brief()
        b["lines"] = TWO_LINES
        loop = asyncio.get_running_loop()
        pending = loop.create_future()          # 在途全源补全，永不完成
        started = {"n": 0}

        def _start(*_a, **_kw):
            started["n"] += 1
            return pending

        patches = [
            patch.object(appmod.store, "get_title_by_guid", return_value=b),
            patch.object(appmod, "_folder_sources_changed",
                         new=lambda: False),
            patch.object(appmod, "_FOLDER_SOURCE_HASH", "cur"),
            patch.object(appmod, "_FOLDER_SOURCE_SEEN", {"og": "cur"}),
            patch.object(appmod, "_FOLDER_FULL_TASKS",
                         {"og": pending} if inflight else {}),
            patch.object(appmod, "_FOLDER_FULL_START",
                         {"og": time.monotonic() - 2.0}),
            patch.object(appmod.store, "folder_phase_revision",
                         return_value=(phase, 3)),
            patch.object(appmod, "_start_folder_bind", new=_start),
            patch.object(appmod.store, "target_lines",
                         side_effect=lambda _b: [target("custom_a::m3u8"),
                                                 target("custom_b::m3u8")]),
            patch.object(appmod, "ensure_folder_bound", new=_no_bind),
            patch.object(appmod.chart_cache, "get_guid", return_value={}),
            patch.object(appmod, "_XIAOYA_MAN_EPS", {}),
            patch.object(appmod, "_PANSOU_MEDIA_MAP", {}),
            patch.object(appmod, "_xiaoya_available", return_value=False),
            patch.object(appmod, "_vod_pansou_card", return_value=None),
            patch.object(appmod, "_vod_line_card",
                         new=lambda b2, line, idx, og: {"line": line,
                                                        "episodes": []}),
            patch.object(appmod.clientmod, "normalize_cards",
                         new=lambda rows, client: rows),
            patch.object(appmod, "_FOLDER_WALL_HARD_WAIT", wait),
            patch.object(appmod, "_FOLDER_WALL_TIER1_WAIT", wait),
            patch.object(appmod, "_wall_soft_used", return_value=0),
            patch.object(appmod, "_wall_cooldown_ok", return_value=True),
        ]
        for p in patches:
            p.start()
        try:
            t0 = time.monotonic()
            with self.assertLogs("fnmedia", level="INFO") as logs:
                resp = await appmod._vod_line_folder(
                    "og", {}, clientmod.Client(kind="android"))
            elapsed = time.monotonic() - t0
        finally:
            for p in reversed(patches):
                p.stop()
            pending.cancel()
        return elapsed, json.loads(resp.body)["data"], "\n".join(logs.output), started

    async def test_complete_phase_with_inflight_bind_returns_immediately(self):
        elapsed, data, logs, started = await self._call(wait=0.5)
        self.assertLess(elapsed, 0.2,
                        "complete 相位在途补全仍走了等待分支：%.3fs" % elapsed)
        self.assertIn("needs_full reason=quick", logs)
        self.assertIs(data["partial"], True)
        self.assertEqual(len(data["list"]), 2)
        self.assertEqual(started["n"], 0, "已有在途任务时不得再起新任务")

    async def test_single_line_inflight_returns_after_quick_age(self):
        """首次冷开只有 1 条线、全源补全在途：到 QUICK_AGE 先出墙，不等满 2~4s。"""
        b = brief()
        b["lines"] = {"custom_a::m3u8": [{"title": "正片", "url": "https://a.test/v.m3u8"}]}
        loop = asyncio.get_running_loop()
        pending = loop.create_future()
        started = {"n": 0}

        def _start(*_a, **_kw):
            started["n"] += 1
            return pending

        patches = [
            patch.object(appmod.store, "get_title_by_guid", return_value=b),
            patch.object(appmod, "_folder_sources_changed", new=lambda: False),
            patch.object(appmod, "_FOLDER_SOURCE_HASH", "cur"),
            patch.object(appmod, "_FOLDER_SOURCE_SEEN", {"og": "cur"}),
            patch.object(appmod, "_FOLDER_FULL_TASKS", {"og": pending}),
            patch.object(appmod, "_FOLDER_FULL_START", {"og": time.monotonic()}),
            patch.object(appmod.store, "folder_phase_revision",
                         return_value=("complete", 3)),
            patch.object(appmod, "_start_folder_bind", new=_start),
            patch.object(appmod.store, "target_lines",
                         side_effect=lambda _b: [target("custom_a::m3u8")]),
            patch.object(appmod, "ensure_folder_bound", new=_no_bind),
            patch.object(appmod.chart_cache, "get_guid", return_value={}),
            patch.object(appmod, "_XIAOYA_MAN_EPS", {}),
            patch.object(appmod, "_PANSOU_MEDIA_MAP", {}),
            patch.object(appmod, "_xiaoya_available", return_value=False),
            patch.object(appmod, "_vod_pansou_card", return_value=None),
            patch.object(appmod, "_vod_line_card",
                         new=lambda b2, line, idx, og: {"line": line, "episodes": []}),
            patch.object(appmod.clientmod, "normalize_cards",
                         new=lambda rows, client: rows),
            patch.object(appmod, "_FOLDER_WALL_HARD_WAIT", 1.5),
            patch.object(appmod, "_FOLDER_WALL_TIER1_WAIT", 1.5),
            patch.object(appmod, "_FOLDER_WALL_POLL", 0.05),
            patch.object(appmod, "_FOLDER_WALL_QUICK_AGE", 0.1),
            patch.object(appmod, "_wall_soft_used", return_value=0),
            patch.object(appmod, "_wall_cooldown_ok", return_value=True),
        ]
        for p in patches:
            p.start()
        try:
            t0 = time.monotonic()
            with self.assertLogs("fnmedia", level="INFO") as logs:
                resp = await appmod._vod_line_folder(
                    "og", {}, clientmod.Client(kind="android"))
            elapsed = time.monotonic() - t0
        finally:
            for p in reversed(patches):
                p.stop()
            pending.cancel()
        data = json.loads(resp.body)["data"]
        self.assertLess(elapsed, 0.6,
                        "单线冷开在途补全仍等满档位：%.3fs" % elapsed)
        self.assertIn("wall_wait_exit=quick_age", "\n".join(logs.output))
        self.assertIs(data["partial"], True)
        self.assertEqual(len(data["list"]), 1)

    async def test_settled_complete_wall_still_not_partial(self):
        # 没有在途任务的真终态 2 条墙：仍是完整响应（partial=False），
        # 不能被"complete 放行"连带改成 partial，否则客户端会无限补拉。
        elapsed, data, logs, started = await self._call(wait=0.5,
                                                        inflight=False)
        self.assertIs(data["partial"], False)
        self.assertLess(elapsed, 0.2)
        self.assertIn("needs_full reason=quick", logs)
        self.assertGreaterEqual(started["n"], 0)


if __name__ == "__main__":
    unittest.main()
