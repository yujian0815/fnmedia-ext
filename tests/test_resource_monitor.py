"""插件后台资源监控：采样口径、cgroup 解析、接口与鉴权级别。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import ext_auth
import resmon


def _snap(t, cpu_seconds, rss_bytes=4096, host_cores=4):
    return {
        "t": t,
        "source": "cgroup",
        "cpu_seconds": cpu_seconds,
        "processes": [{"pid": os.getpid(), "role": "插件进程",
                       "name": "python", "rss_bytes": rss_bytes}],
        "rss_bytes": rss_bytes,
        "host_total_bytes": 10_000_000,
        "host_avail_bytes": 5_000_000,
        "host_cores": host_cores,
        "host_loadavg": [0.5, 0.4, 0.3],
        "cgroup_current_bytes": rss_bytes,
        "cgroup_peak_bytes": rss_bytes,
        "cgroup_max_bytes": None,
        "cgroup_anon_bytes": rss_bytes,
        "cgroup_file_bytes": 0,
    }


class ResmonSampleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        resmon.reset_cache()

    def tearDown(self):
        resmon.reset_cache()

    async def test_first_sample_uses_short_window(self):
        first = _snap(100.0, 10.0, 1024)
        second = _snap(101.0, 11.0, 2048)
        with patch.object(resmon, "_collect", side_effect=[first, second]), \
                patch.object(resmon, "SAMPLE_SECONDS", 0.01):
            data = await resmon.sample()
        self.assertEqual(data["cpu"]["host_cores"], 4)
        self.assertAlmostEqual(data["cpu"]["cores"], 1.0, places=3)
        self.assertAlmostEqual(data["cpu"]["percent"], 25.0, places=3)
        self.assertEqual(data["cpu"]["total_seconds"], 11.0)
        self.assertEqual(data["memory"]["rss_bytes"], 2048)
        self.assertEqual(data["memory"]["percent"], 0.02)
        self.assertEqual(data["process_count"], 1)
        self.assertEqual(data["sample_seconds"], 1.0)

    async def test_subsequent_sample_uses_previous_baseline(self):
        seq = [_snap(100.0, 10.0), _snap(101.0, 11.0), _snap(102.0, 11.5)]
        with patch.object(resmon, "_collect", side_effect=seq), \
                patch.object(resmon, "SAMPLE_SECONDS", 0.01):
            await resmon.sample()
            data = await resmon.sample()
        self.assertAlmostEqual(data["cpu"]["cores"], 0.5, places=3)
        self.assertAlmostEqual(data["cpu"]["percent"], 12.5, places=3)
        self.assertEqual(data["sample_seconds"], 1.0)

    async def test_stale_baseline_resamples_current_window(self):
        seq = [_snap(100.0, 10.0), _snap(101.0, 11.0),
               _snap(200.0, 20.0), _snap(201.0, 21.0)]
        with patch.object(resmon, "_collect", side_effect=seq), \
                patch.object(resmon, "SAMPLE_SECONDS", 0.01):
            await resmon.sample()
            data = await resmon.sample()
        self.assertAlmostEqual(data["cpu"]["cores"], 1.0, places=3)
        self.assertEqual(data["sample_seconds"], 1.0)

    async def test_real_machine_sample_is_sane(self):
        data = await resmon.sample()
        self.assertIn(data["source"], ("cgroup", "process_tree"))
        self.assertGreaterEqual(data["cpu"]["percent"], 0.0)
        self.assertGreaterEqual(data["memory"]["rss_bytes"], 0)
        self.assertGreaterEqual(data["host"]["cores"], 1)
        self.assertEqual(data["process_count"], len(data["processes"]))
        self.assertTrue(any(p["pid"] == os.getpid() for p in data["processes"]))


class ResmonCgroupTests(unittest.TestCase):
    def test_service_cgroup_files_are_parsed(self):
        with tempfile.TemporaryDirectory() as td:
            cg = Path(td)
            (cg / "cgroup.procs").write_text(str(os.getpid()) + "\n")
            (cg / "cpu.stat").write_text("usage_usec 1500000\nuser_usec 1\n")
            (cg / "memory.current").write_text("123456\n")
            (cg / "memory.peak").write_text("200000\n")
            (cg / "memory.max").write_text("max\n")
            (cg / "memory.stat").write_text("anon 100\nfile 200\n")
            with patch.object(resmon, "_service_cgroup", return_value=cg):
                snap = resmon._collect()
        self.assertEqual(snap["source"], "cgroup")
        self.assertAlmostEqual(snap["cpu_seconds"], 1.5, places=3)
        self.assertEqual(snap["cgroup_current_bytes"], 123456)
        self.assertEqual(snap["cgroup_peak_bytes"], 200000)
        self.assertIsNone(snap["cgroup_max_bytes"])
        self.assertEqual(snap["cgroup_anon_bytes"], 100)
        self.assertEqual(snap["cgroup_file_bytes"], 200)
        self.assertTrue(any(p["pid"] == os.getpid() for p in snap["processes"]))

    def test_fallback_process_tree_includes_self(self):
        with patch.object(resmon, "_service_cgroup", return_value=None):
            snap = resmon._collect()
        self.assertEqual(snap["source"], "process_tree")
        self.assertTrue(any(p["pid"] == os.getpid() for p in snap["processes"]))
        self.assertGreaterEqual(snap["rss_bytes"], 0)


class ResourceEndpointTests(unittest.IsolatedAsyncioTestCase):
    async def test_endpoint_is_admin_and_wraps_payload(self):
        self.assertEqual(ext_auth.classify("GET", "/v/api/ext/resources"), "admin")
        import app as appmod
        fake = {"source": "cgroup", "cpu": {"percent": 0.1}}
        self.assertIn("/v/api/ext/resources",
                      {getattr(r, "path", None) for r in appmod.app.routes})
        with patch.object(appmod.resmon, "sample", new=AsyncMock(return_value=fake)):
            payload = await appmod.ext_resources(None)
        self.assertEqual(payload, {"code": 0, "msg": "", "data": fake})
        with patch.object(appmod.resmon, "sample",
                          new=AsyncMock(side_effect=RuntimeError("boom"))):
            failed = await appmod.ext_resources(None)
        self.assertEqual(failed["code"], 1)
        self.assertIsNone(failed["data"])


if __name__ == "__main__":
    unittest.main()
