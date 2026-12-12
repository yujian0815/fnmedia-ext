"""L23：墙分档等待按请求起点全局记账 + dense 快照深度有界加深。

机制不变契约：档1/档2/≥4 提前退/软计数/provisional 语义保持；
只把 ensure 等已耗时间计入 4s 总预算（防 4+4 双花），快照深度 44→200
（扫描本就抓到该深度，落盘不新增上游请求）。
"""
import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))
import app as a  # noqa: E402
import catalog as cm  # noqa: E402


class WallGlobalBudgetTests(unittest.IsolatedAsyncioTestCase):
    async def test_elapsed_counts_into_total_budget(self):
        fut = asyncio.get_event_loop().create_future()  # 永不完成
        with mock.patch.object(a, "_FOLDER_WALL_TIER1_WAIT", 0.3), \
                mock.patch.object(a, "_FOLDER_WALL_HARD_WAIT", 0.6), \
                mock.patch.object(a, "_FOLDER_WALL_POLL", 0.05):
            t0 = time.monotonic()
            pending, reason = await a._wall_tiered_wait(
                fut, t0, lambda: 1, 1, "g-budget", 1,
                caller="route", count=False, elapsed=0.4)
            spent = time.monotonic() - t0
        # 档1 份额已被 ensure 耗光 → 只花硬顶剩余 0.2s，绝不重花档1
        self.assertTrue(pending)
        self.assertLess(spent, 0.45)
        self.assertEqual(reason, "hard_cap")

    async def test_zero_elapsed_keeps_tier_relations(self):
        fut = asyncio.get_event_loop().create_future()
        with mock.patch.object(a, "_FOLDER_WALL_TIER1_WAIT", 0.3), \
                mock.patch.object(a, "_FOLDER_WALL_HARD_WAIT", 0.6), \
                mock.patch.object(a, "_FOLDER_WALL_POLL", 0.05):
            t0 = time.monotonic()
            pending, reason = await a._wall_tiered_wait(
                fut, t0, lambda: 1, 1, "g-budget0", 1,
                caller="route", count=False, elapsed=0.0)
            spent = time.monotonic() - t0
        self.assertTrue(pending)
        self.assertGreaterEqual(spent, 0.5)  # 档1+档2 全份额
        self.assertEqual(reason, "hard_cap")

    async def test_growth_floor_returns_on_first_new_line(self):
        # 冷开 0 条：第一条真线一到就出墙，不再等满档1/档2。
        fut = asyncio.get_event_loop().create_future()
        reads = {"n": 0}

        async def fill():
            await asyncio.sleep(0.1)
            reads["n"] = 1

        with (mock.patch.object(a, "_FOLDER_WALL_TIER1_WAIT", 0.6),
              mock.patch.object(a, "_FOLDER_WALL_HARD_WAIT", 2.0),
              mock.patch.object(a, "_FOLDER_WALL_POLL", 0.05)):
            task = asyncio.create_task(fill())
            t0 = time.monotonic()
            pending, reason = await a._wall_tiered_wait(
                fut, t0, lambda: reads["n"], 0, "g-grow-first", 1,
                caller="route", count=False, growth_floor=1)
            spent = time.monotonic() - t0
            await task
        self.assertTrue(pending)
        self.assertEqual(reason, "grew")
        self.assertLess(spent, 0.5)

    async def test_growth_floor_catches_line_during_hard_phase(self):
        # 档1 内零增长，硬顶段才到 2 条：轮询必须立刻返回，不能拖到 refresh 收口。
        fut = asyncio.get_event_loop().create_future()
        reads = {"n": 0}

        async def fill():
            await asyncio.sleep(0.4)
            reads["n"] = 2

        with (mock.patch.object(a, "_FOLDER_WALL_TIER1_WAIT", 0.2),
              mock.patch.object(a, "_FOLDER_WALL_HARD_WAIT", 2.0),
              mock.patch.object(a, "_FOLDER_WALL_POLL", 0.05)):
            task = asyncio.create_task(fill())
            t0 = time.monotonic()
            pending, reason = await a._wall_tiered_wait(
                fut, t0, lambda: reads["n"], 0, "g-grow-hard", 1,
                caller="route", count=False, growth_floor=1)
            spent = time.monotonic() - t0
            await task
        self.assertTrue(pending)
        self.assertEqual(reason, "grew")
        self.assertLess(spent, 1.0)

    async def test_early_exit_still_wins_with_elapsed(self):
        fut = asyncio.get_event_loop().create_future()
        reads = {"n": 1}

        def read():
            return reads["n"]

        async def fill():
            await asyncio.sleep(0.1)
            reads["n"] = 4
            fut.set_result({})

        with mock.patch.object(a, "_FOLDER_WALL_TIER1_WAIT", 0.3), \
                mock.patch.object(a, "_FOLDER_WALL_HARD_WAIT", 0.6), \
                mock.patch.object(a, "_FOLDER_WALL_POLL", 0.05):
            task = asyncio.create_task(fill())
            t0 = time.monotonic()
            pending, reason = await a._wall_tiered_wait(
                fut, t0, read, 1, "g-budget-early", 1,
                caller="route", count=False, elapsed=0.1)
            spent = time.monotonic() - t0
            await task
        self.assertFalse(pending)
        self.assertEqual(reason, "done")
        self.assertLess(spent, 0.3)


class DenseSnapshotDepthTests(unittest.TestCase):
    def test_snapshot_keeps_200_rows_per_cat(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {"FNM_STATE_DIR": td}):
                c = cm.Catalog()
                rows = [{"guid": "g%d" % i, "title": "t%d" % i}
                        for i in range(250)]
                c._dense["__agg__:movie"] = rows
                c._save_dense()
                p = Path(td) / "catalog_dense.json"
                self.assertTrue(p.exists())
                dense = {}
                raw = p.read_text(encoding="utf-8")
                dec = json.JSONDecoder()
                i = 0
                while i < len(raw):
                    while i < len(raw) and raw[i] in " \t\r\n":
                        i += 1
                    if i >= len(raw):
                        break
                    obj, i = dec.raw_decode(raw, i)
                    # 新格式 JSONL：首行 header，其后每行 [key, rows]；
                    # 兼容旧格式 {"dense": {...}} 整包。
                    if isinstance(obj, dict) and isinstance(obj.get("dense"), dict):
                        dense.update(obj["dense"])
                    elif (isinstance(obj, list) and len(obj) == 2
                          and isinstance(obj[0], str)):
                        dense[obj[0]] = obj[1]
                self.assertEqual(len(dense["__agg__:movie"]), 200)
                c2 = cm.Catalog()
                self.assertEqual(len(c2._dense["__agg__:movie"]), 200)


if __name__ == "__main__":
    unittest.main()
