# -*- coding: utf-8 -*-
"""drpy 池化：单进程串行会让 44 个 JS 源排成 108s，线路墙 24s 预算全灭。"""
from __future__ import annotations

import importlib.util
import os
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "proxy"))

try:
    import drpy  # noqa: E402
except ModuleNotFoundError:  # 公开构建剥离 drpy
    drpy = None
import providers  # noqa: E402

POOL = ROOT / "spider-runner" / "app" / "pool.py"

_HAS_DRPY = drpy is not None


def load_runner_pool():
    spec = importlib.util.spec_from_file_location("spider_runner_pool", POOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@unittest.skipUnless(_HAS_DRPY, "DRPY 特性仅完整构建")
class PoolSizeTests(unittest.TestCase):
    def tearDown(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FNM_DRPY_POOL", None)
        drpy._sidecar = None

    def test_default_and_override(self):
        os.environ.pop("FNM_DRPY_POOL", None)
        self.assertEqual(drpy._pool_size(), 4)
        os.environ["FNM_DRPY_POOL"] = "6"
        self.assertEqual(drpy._pool_size(), 6)

    def test_runner_active_uses_runner_pool(self):
        with mock.patch.object(drpy, "_runner_active", return_value=True):
            self.assertEqual(drpy.pool_size(), 8)
        with mock.patch.object(drpy, "_runner_active", return_value=False), \
                mock.patch.dict(os.environ, {"FNM_DRPY_POOL": "4"}):
            self.assertEqual(drpy.pool_size(), 4)

    def test_clamped(self):
        os.environ["FNM_DRPY_POOL"] = "0"
        self.assertEqual(drpy._pool_size(), 1)
        os.environ["FNM_DRPY_POOL"] = "99"
        self.assertEqual(drpy._pool_size(), 8)
        os.environ["FNM_DRPY_POOL"] = "oops"
        self.assertEqual(drpy._pool_size(), 4)


class _FakeSidecar:
    """记录并发峰值；sleep 模拟一次 JS 站点解析。"""

    lock = threading.Lock()
    active = 0
    peak = 0
    seen: list[int] = []

    def __init__(self, heap_mb=None):
        self.heap_mb = heap_mb
        self.calls = 0

    def call(self, payload, timeout=90.0):
        with _FakeSidecar.lock:
            _FakeSidecar.active += 1
            _FakeSidecar.peak = max(_FakeSidecar.peak, _FakeSidecar.active)
            self.calls += 1
        try:
            time.sleep(0.15)
            return [{"vod_name": "x"}]
        finally:
            with _FakeSidecar.lock:
                _FakeSidecar.active -= 1

    def stop(self):
        pass


@unittest.skipUnless(_HAS_DRPY, "DRPY 特性仅完整构建")
class PoolDispatchTests(unittest.TestCase):
    def setUp(self):
        _FakeSidecar.active = 0
        _FakeSidecar.peak = 0
        self._patch = mock.patch.object(drpy, "Sidecar", _FakeSidecar)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()
        drpy._sidecar = None

    def test_calls_run_in_parallel_up_to_pool_size(self):
        pool = drpy.SidecarPool(3)
        out = []

        def work():
            out.append(pool.call({"engine": "drpy"}, timeout=5.0))

        threads = [threading.Thread(target=work) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        self.assertEqual(len(out), 6)
        self.assertEqual(_FakeSidecar.peak, 3)
        self.assertEqual(sum(m.calls for m in pool._members), 6)

    def test_heap_is_split_by_pool_size(self):
        pool = drpy.SidecarPool(4)
        self.assertTrue(all(64 <= m.heap_mb <= 192 for m in pool._members))


@unittest.skipUnless(_HAS_DRPY, "DRPY 特性仅完整构建")
class PoolQueueTimeoutTests(unittest.TestCase):
    def test_full_pool_times_out_instead_of_queueing(self):
        entered = threading.Event()

        class _Slow:
            def __init__(self):
                self.entered = entered

            def call(self, payload, timeout=90.0):
                self.entered.set()
                time.sleep(0.6)
                return {}

            def stop(self):
                pass

        with mock.patch.object(drpy, "Sidecar",
                               lambda heap_mb=None: _Slow()):
            pool = drpy.SidecarPool(1)
            holder = []
            t = threading.Thread(target=lambda: holder.append(
                pool.call({}, timeout=3.0)))
            t.start()
            self.assertTrue(entered.wait(2.0), "第一条调用未进入 sidecar")
            with self.assertRaises(TimeoutError):
                pool.call({}, timeout=0.05)
            t.join(3)
            self.assertEqual(len(holder), 1)
        drpy._sidecar = None


@unittest.skipUnless(_HAS_DRPY, "DRPY 特性仅完整构建")
class CallTimeoutTests(unittest.TestCase):
    def tearDown(self):
        drpy._sidecar = None

    def test_search_passes_deadline_to_sidecar(self):
        seen = []

        class _Pool:
            size = 4

            def call(self, payload, timeout=90.0):
                seen.append((payload.get("method"), timeout))
                return {"list": [{"vod_name": "多喜一家人"}]}

        drpy._sidecar = _Pool()
        with mock.patch("runner_client.enabled", return_value=False):
            rows = drpy.search({"ext": "/x.js"}, "多喜一家人", False, 1,
                               timeout=8.0)
        self.assertEqual(len(rows), 1)
        self.assertEqual(seen, [("search", 8.0)])

    def test_play_and_detail_accept_deadline(self):
        seen = []

        class _Pool:
            size = 4

            def call(self, payload, timeout=90.0):
                seen.append(timeout)
                return {"url": "https://cdn/x.m3u8"}

        drpy._sidecar = _Pool()
        with mock.patch("runner_client.enabled", return_value=False):
            drpy.play({"ext": "/x.js"}, "线路", "1", timeout=12.0)
        self.assertEqual(seen[-1], 12.0)


@unittest.skipUnless(_HAS_DRPY, "DRPY 特性仅完整构建")
class ProviderDrpyTimeoutTests(unittest.IsolatedAsyncioTestCase):
    async def test_provider_passes_search_deadline(self):
        seen = {}

        def fake_search(site, keyword, quick=False, pg=1, timeout=None):
            seen.update(timeout=timeout, keyword=keyword)
            return [{"vod_id": "1", "vod_name": "多喜一家人",
                     "vod_pic": "p.jpg"}]

        source = {"id": "drpy-sub-x", "name": "源", "api": "drpy://sub/x.js",
                  "drpy": True, "enabled": True}
        with mock.patch.object(drpy, "search", fake_search):
            with mock.patch.object(providers, "_drpy_site",
                                   return_value={"ext": "/x.js"}):
                rows = await providers.drpy_search_source(None, source, "多喜一家人")
        self.assertEqual(len(rows), 1)
        self.assertEqual(seen["timeout"], providers.DRPY_SEARCH_TIMEOUT)


@unittest.skipUnless(_HAS_DRPY and POOL.is_file(),
                     "spider-runner 不随包发布，冻结副本里没有本地部署专属代码")
class RunnerPoolTests(unittest.TestCase):
    def setUp(self):
        self.pool = load_runner_pool()

    def test_node_backend_is_a_pool(self):
        sidecars = self.pool.build_sidecars()
        node = sidecars.get("node")
        self.assertIsInstance(node, self.pool.SidecarPool)
        self.assertEqual(node.size, self.pool.NODE_POOL)

    def test_pool_dispatch_and_status(self):
        class _Fake:
            def __init__(self):
                self.calls = 0

            def call(self, payload, timeout=120.0):
                self.calls += 1
                return {"ok": True}

            def stop(self):
                pass

            def reap_if_idle(self, idle_for):
                return False

            def _alive(self):
                return False

        pool = self.pool.SidecarPool("node", [_Fake(), _Fake()])
        self.assertEqual(pool.call({}), {"ok": True})
        status = pool.status()
        self.assertEqual(status["pool_size"], 2)
        self.assertEqual(status["running"], 0)

    def test_reaper_accepts_pool(self):
        class _Fake:
            def reap_if_idle(self, idle_for):
                return False

        thread = self.pool.start_reaper({"node": _Fake()}, idle_for=0)
        self.assertIsNone(thread)


if __name__ == "__main__":
    unittest.main()
