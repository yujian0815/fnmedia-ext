#!/usr/bin/env python3
"""冷墙预算 + 搜索连接池回归（2026-12-22 用户授权，第十三节）。

冷墙：preset tuned 只动 poll 0.2→0.1 / quick_age 0.9→0.6，
hard/tier1/full/bind 不变；legacy 一键回滚；config 热调带钳制与
不变量（tier1≤hard、fast_soft≤bind、poll≤tier1）。
wall_budget_summary：route 样本满 50 打分位数汇总。
连接池：指纹分池复用、配置变更失效、借用不关闭、淘汰/关闭、
开关关闭与构造失败降级新建。
"""
import asyncio
import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "proxy"))
os.environ["FNM_CLIENT_POOL_IN_TESTS"] = "1"

import app as appmod
import netutil


class WallBudgetApplyTest(unittest.TestCase):
    def tearDown(self):
        with patch.object(appmod.config, "peek",
                          return_value={"wall_budget_preset": "tuned"}):
            appmod._apply_wall_budget()

    def _apply(self, cfg):
        with patch.object(appmod.config, "peek", return_value=cfg):
            return appmod._apply_wall_budget()

    def test_tuned_defaults(self):
        self._apply({"wall_budget_preset": "tuned"})
        self.assertEqual(appmod._FOLDER_WALL_POLL, 0.1)
        self.assertEqual(appmod._FOLDER_WALL_QUICK_AGE, 0.6)
        self.assertEqual(appmod._FOLDER_WALL_HARD_WAIT, 4.0)
        self.assertEqual(appmod._FOLDER_WALL_TIER1_WAIT, 2.0)
        self.assertEqual(appmod._FOLDER_WALL_FULL_LINES, 4)
        self.assertEqual(appmod._FOLDER_BIND_WAIT, 1.6)
        self.assertEqual(appmod._LINE_FILL_CONCURRENCY, 8)

    def test_legacy_rollback(self):
        self._apply({"wall_budget_preset": "legacy",
                     "wall_poll_sec": 0.05, "wall_quick_age_sec": 0.1})
        # legacy 忽略单项覆盖，全部回旧值
        self.assertEqual(appmod._FOLDER_WALL_POLL, 0.2)
        self.assertEqual(appmod._FOLDER_WALL_QUICK_AGE, 0.9)
        self.assertEqual(appmod._FOLDER_WALL_HARD_WAIT, 4.0)

    def test_config_override_clamped_and_invariants(self):
        self._apply({"wall_budget_preset": "tuned",
                     "wall_hard_wait_sec": 999,
                     "wall_tier1_wait_sec": 99,
                     "wall_poll_sec": 99,
                     "wall_bind_wait_sec": 0.5,
                     "wall_fast_soft_sec": 9,
                     "wall_full_lines": 0,
                     "line_fill_concurrency": 999})
        self.assertEqual(appmod._FOLDER_WALL_HARD_WAIT, 30.0)
        self.assertLessEqual(appmod._FOLDER_WALL_TIER1_WAIT,
                             appmod._FOLDER_WALL_HARD_WAIT)
        self.assertLessEqual(appmod._FOLDER_WALL_POLL,
                             appmod._FOLDER_WALL_TIER1_WAIT)
        self.assertLessEqual(appmod._FOLDER_FAST_SOFT,
                             appmod._FOLDER_BIND_WAIT)
        self.assertEqual(appmod._FOLDER_WALL_FULL_LINES, 1)
        self.assertEqual(appmod._LINE_FILL_CONCURRENCY, 32)

    def test_invalid_values_ignored(self):
        self._apply({"wall_budget_preset": "tuned",
                     "wall_poll_sec": "junk", "wall_hard_wait_sec": None})
        self.assertEqual(appmod._FOLDER_WALL_POLL, 0.1)
        self.assertEqual(appmod._FOLDER_WALL_HARD_WAIT, 4.0)

    def test_fill_semaphore_replaced_on_concurrency_change(self):
        old = appmod._LINE_FILL_SEM
        self._apply({"wall_budget_preset": "tuned",
                     "line_fill_concurrency": 4})
        self.assertIsNot(appmod._LINE_FILL_SEM, old)
        self.assertEqual(appmod._LINE_FILL_CONCURRENCY, 4)


class WallBudgetSummaryTest(unittest.TestCase):
    def setUp(self):
        appmod._WALL_BUDGET_SAMPLES.clear()

    def tearDown(self):
        appmod._WALL_BUDGET_SAMPLES.clear()

    def test_summary_after_batch(self):
        out = None
        for i in range(appmod._WALL_BUDGET_SUMMARY_EVERY):
            out = appmod._wall_budget_observe(
                100 + i * 10, 50 + i * 10, 0 if i < 5 else 4,
                10, 20, 30)
        self.assertIsNotNone(out)
        self.assertEqual(out["n"], 50)
        self.assertEqual(out["empty_rate"], 0.1)
        self.assertGreater(out["total_p90"], out["total_p50"])
        self.assertEqual(appmod._WALL_BUDGET_SAMPLES, [])

    def test_no_summary_before_batch(self):
        self.assertIsNone(appmod._wall_budget_observe(100, 50, 4))
        self.assertEqual(len(appmod._WALL_BUDGET_SAMPLES), 1)


class _FakeClient:
    def __init__(self):
        self.closed = False
        self.calls = 0

    async def get(self, url, **kw):
        self.calls += 1
        return ("ok", url)

    async def aclose(self):
        self.closed = True

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.aclose()


class ClientPoolTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.made = []

        def factory(*a, **kw):
            c = _FakeClient()
            self.made.append(c)
            return c
        self._factory = patch.object(netutil, "async_client", factory)
        self._factory.start()
        await netutil.aclose_pools()

    async def asyncTearDown(self):
        await netutil.aclose_pools()
        self._factory.stop()

    async def test_reuse_across_searches(self):
        for _ in range(3):
            async with netutil.pooled_async_client() as c:
                self.assertEqual(await c.get("https://x/"), ("ok", "https://x/"))
        self.assertEqual(len(self.made), 1)
        self.assertFalse(self.made[0].closed)
        self.assertGreaterEqual(netutil.pool_stats()["hits"], 2)

    async def test_fingerprint_separates_pools(self):
        async with netutil.pooled_async_client(timeout=12.0):
            pass
        async with netutil.pooled_async_client(timeout=3.0):
            pass
        async with netutil.pooled_async_client(verify=False):
            pass
        async with netutil.pooled_async_client(px="http://127.0.0.1:9"):
            pass
        self.assertEqual(len(self.made), 4)

    async def test_concurrent_borrow_refcount(self):
        c1 = netutil.pooled_async_client()
        c2 = netutil.pooled_async_client()
        async with c1, c2:
            self.assertEqual(netutil.pool_stats()["refs"], 2)
        self.assertEqual(netutil.pool_stats()["refs"], 0)
        self.assertEqual(len(self.made), 1)

    async def test_aclose_pools_closes_idle(self):
        async with netutil.pooled_async_client():
            pass
        await netutil.aclose_pools()
        self.assertTrue(self.made[0].closed)
        self.assertEqual(netutil.pool_stats()["pools"], 0)

    async def test_stale_closed_on_release(self):
        handle = netutil.pooled_async_client()
        async with handle:
            await netutil.aclose_pools()  # 有借用：标 stale 不立即关
            self.assertFalse(self.made[0].closed)
        self.assertTrue(self.made[0].closed)

    async def test_disabled_falls_back_to_new_client(self):
        with patch.object(netutil, "_pool_enabled", return_value=False):
            async with netutil.pooled_async_client() as c:
                pass
            async with netutil.pooled_async_client() as c:
                pass
        self.assertEqual(len(self.made), 2)

    async def test_construction_failure_degrades(self):
        calls = {"n": 0}

        def flaky(*a, **kw):
            calls["n"] += 1
            if kw.get("limits") is not None:
                raise RuntimeError("boom")
            c = _FakeClient()
            self.made.append(c)
            return c
        with patch.object(netutil, "async_client", flaky):
            async with netutil.pooled_async_client() as c:
                self.assertEqual(await c.get("u"), ("ok", "u"))
        self.assertGreaterEqual(netutil.pool_stats()["fallbacks"], 1)


if __name__ == "__main__":
    unittest.main()
