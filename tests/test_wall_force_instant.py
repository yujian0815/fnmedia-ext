"""刷新（refresh=1）命中新鲜墙快照时先出墙 + 后台真刷新。

生产背景（2026-12-13 近 6h）：线路墙 path=full 共 22 次、均值 3438ms，其中
多数来自客户端进入二级目录时带的 refresh=1：旧实现对 force 一律绕过快照，
等完整全源聚合才返回，用户看到 3.4s 白屏。新契约：有可用快照时立刻出墙
（partial=true）并后台 force 补全；同片 20s 内只快出一次，紧接着的补拉走
正常等待并 join 在途任务，保证新线路几秒内自然替换。
"""
import contextlib
import json
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import app as appmod
import client as clientmod


async def _no_bind(*_a, **_kw):
    return None


CACHE = {
    "title": "测试片", "total": 2, "category": "Movie", "lines": 2,
    "at": time.time(),
    "list": [{"title": "源A｜测试片", "line": "custom_a::m3u8",
              "episodes": []},
             {"title": "源B｜测试片", "line": "custom_b::m3u8",
              "episodes": []}],
}


class ForceInstantTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        appmod._WALL_FORCE_SERVED.clear()

    def tearDown(self):
        appmod._WALL_FORCE_SERVED.clear()

    async def _call(self, *, superseded=False, expect_logs=True):
        started = {"n": 0, "force": None}

        def _start(guid, *, force=False):
            started["n"] += 1
            started["force"] = force
            return None

        patches = [
            patch.object(appmod, "_wall_cache_get", return_value=dict(CACHE)),
            patch.object(appmod, "_wall_cache_superseded",
                         return_value=superseded),
            patch.object(appmod, "_start_folder_bind", new=_start),
            patch.object(appmod.store, "get_title_by_guid", return_value=None),
            patch.object(appmod, "ensure_folder_bound", new=_no_bind),
            patch.object(appmod.chart_cache, "get_guid", return_value={}),
            patch.object(appmod, "_XIAOYA_MAN_EPS", {}),
            patch.object(appmod, "_PANSOU_MEDIA_MAP", {}),
            patch.object(appmod, "_xiaoya_available", return_value=False),
            patch.object(appmod.clientmod, "normalize_cards",
                         new=lambda rows, client: rows),
        ]
        for p in patches:
            p.start()
        try:
            t0 = time.monotonic()
            cm = (self.assertLogs("fnmedia", level="INFO") if expect_logs
                  else contextlib.nullcontext())
            with cm as logs:
                resp = await appmod._vod_line_folder(
                    "og", {"refresh": 1}, clientmod.Client(kind="android"))
            elapsed = time.monotonic() - t0
        finally:
            for p in reversed(patches):
                p.stop()
        text = "\n".join(logs.output) if expect_logs else ""
        return elapsed, json.loads(resp.body)["data"], text, started

    async def test_force_with_fresh_cache_returns_immediately(self):
        elapsed, data, logs, started = await self._call()
        self.assertLess(elapsed, 0.2,
                        "refresh=1 命中快照仍在等全源聚合：%.3fs" % elapsed)
        self.assertIn("wall_force_instant", logs)
        self.assertIs(data["partial"], True)
        self.assertEqual(data["total"], 2)
        self.assertEqual(len(data["list"]), 2)
        self.assertEqual(started["n"], 1, "快出后必须真的起一次后台刷新")
        self.assertIs(started["force"], True)

    async def test_second_force_within_gap_does_not_serve_cache(self):
        await self._call()
        self.assertFalse(appmod._wall_force_instant_ok("og"),
                         "同片 20s 内又快出，会把旧墙钉死")

    async def test_gap_expiry_allows_instant_again(self):
        appmod._wall_force_instant_mark("og")
        with patch.object(appmod, "_WALL_FORCE_GAP", 0.0):
            self.assertTrue(appmod._wall_force_instant_ok("og"))

    async def test_superseded_cache_is_not_served(self):
        elapsed, data, logs, started = await self._call(superseded=True,
                                                       expect_logs=False)
        self.assertEqual(started["n"], 0, "快照已过期时不得跳过真刷新")
        self.assertEqual(data["total"], 0)


if __name__ == "__main__":
    unittest.main()
