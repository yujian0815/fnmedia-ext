"""翻页即预热（深翻线路墙秒开）的单测（2026-12-12）。

契约：
1) 每页只预热前 N 条，folder 前缀/重复/负缓存条目跳过；
2) 队列有上限，快速连翻不堆积；
3) worker 串行消费，0 线进负缓存，已有线的卡不再重复绑定；
4) worker 结束复位任务句柄，空队列不报错。
"""
import asyncio
import os
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(os.environ.get("FNM_REPO_ROOT") or Path(__file__).resolve().parents[1])
for p in (ROOT / "proxy", ROOT / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import app as appmod  # noqa: E402


def _reset():
    appmod._WALL_WARM_QUEUE.clear()
    appmod._WALL_WARM_SEEN.clear()
    appmod._WALL_WARM_NEG.clear()
    appmod._WALL_WARM_TASK = None


class EnqueueTests(unittest.TestCase):
    def setUp(self):
        _reset()

    def test_only_first_limit_enqueued(self):
        briefs = [{"guid": f"g{i}"} for i in range(10)]
        n = appmod._wall_warm_enqueue(briefs, 4)
        self.assertEqual(n, 4)
        self.assertEqual(appmod._WALL_WARM_QUEUE, ["g0", "g1", "g2", "g3"])

    def test_folder_prefixed_and_empty_skipped(self):
        briefs = [{"guid": "fnmedia-line-folder:abc"},
                  {"guid": ""}, {}, {"guid": "real"}]
        n = appmod._wall_warm_enqueue(briefs, 4)
        self.assertEqual(n, 1)
        self.assertEqual(appmod._WALL_WARM_QUEUE, ["real"])

    def test_repeat_page_not_requeued(self):
        briefs = [{"guid": "g0"}, {"guid": "g1"}]
        self.assertEqual(appmod._wall_warm_enqueue(briefs, 4), 2)
        appmod._WALL_WARM_QUEUE.clear()
        self.assertEqual(appmod._wall_warm_enqueue(briefs, 4), 0)
        self.assertEqual(appmod._WALL_WARM_QUEUE, [])

    def test_negative_cache_blocks_retry(self):
        appmod._WALL_WARM_NEG["dead"] = time.monotonic()
        self.assertEqual(appmod._wall_warm_enqueue([{"guid": "dead"}], 4), 0)

    def test_queue_cap(self):
        old = appmod._WALL_WARM_MAXQ
        appmod._WALL_WARM_MAXQ = 2
        try:
            n = appmod._wall_warm_enqueue(
                [{"guid": f"g{i}"} for i in range(5)], 5)
            self.assertEqual(n, 2)
            self.assertEqual(len(appmod._WALL_WARM_QUEUE), 2)
        finally:
            appmod._WALL_WARM_MAXQ = old


class SourceScaleTests(unittest.TestCase):
    def test_prewarm_disabled_when_source_count_over_limit(self):
        limit = appmod._WALL_WARM_MAX_SOURCES
        with patch.object(appmod.config, "enabled_sources",
                          return_value=[{}] * (limit + 1)):
            self.assertFalse(appmod._wall_warm_allowed())
        with patch.object(appmod.config, "enabled_sources",
                          return_value=[{}] * limit):
            self.assertTrue(appmod._wall_warm_allowed())


class WorkerTests(unittest.TestCase):
    def setUp(self):
        _reset()

    def test_empty_title_goes_negative(self):
        appmod._WALL_WARM_QUEUE.extend(["a", "b"])
        with patch.object(appmod.store, "get_title_by_guid", return_value=None), \
                patch.object(appmod, "_start_folder_bind", return_value=None):
            asyncio.run(asyncio.wait_for(appmod._wall_warm_worker(), timeout=5))
        self.assertEqual(appmod._WALL_WARM_QUEUE, [])
        self.assertIn("a", appmod._WALL_WARM_NEG)
        self.assertIn("b", appmod._WALL_WARM_NEG)
        self.assertIsNone(appmod._WALL_WARM_TASK)

    def test_warm_title_not_rebound(self):
        appmod._WALL_WARM_QUEUE.extend(["ok"])
        title = {"lines": {"l1": [{"url": "u"}]}}
        with patch.object(appmod.store, "get_title_by_guid", return_value=title), \
                patch.object(appmod, "_start_folder_bind") as bind:
            asyncio.run(asyncio.wait_for(appmod._wall_warm_worker(), timeout=5))
        bind.assert_not_called()
        self.assertNotIn("ok", appmod._WALL_WARM_NEG)
        self.assertEqual(appmod._WALL_WARM_QUEUE, [])

    def test_bind_then_lines_present_no_negative(self):
        appmod._WALL_WARM_QUEUE.extend(["t1"])
        seq = iter([None, {"lines": {"l": []}}])
        with patch.object(appmod.store, "get_title_by_guid",
                          side_effect=lambda g: next(seq)), \
                patch.object(appmod, "_start_folder_bind", return_value=None):
            asyncio.run(asyncio.wait_for(appmod._wall_warm_worker(), timeout=5))
        self.assertNotIn("t1", appmod._WALL_WARM_NEG)


if __name__ == "__main__":
    unittest.main()
