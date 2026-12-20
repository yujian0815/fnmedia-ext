"""内存预算与看门狗回归（1G/2G 小内存机器的档位与裁剪）。"""
from __future__ import annotations

import os
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import memguard  # noqa: E402


class MemLimitTests(unittest.TestCase):
    def test_env_override_wins(self):
        with patch.dict(os.environ, {"FNM_MEM_LIMIT_MB": "1536"}):
            self.assertEqual(memguard.limit_mb(), 1536)

    def test_cgroup_smaller_than_meminfo_wins(self):
        os.environ.pop("FNM_MEM_LIMIT_MB", None)
        with patch.object(memguard, "_meminfo_mb", return_value=4096), \
                patch.object(memguard, "_cgroup_mb", return_value=1024):
            self.assertEqual(memguard.limit_mb(), 1024)

    def test_unlimited_cgroup_falls_back_to_meminfo(self):
        os.environ.pop("FNM_MEM_LIMIT_MB", None)
        with patch.object(memguard, "_meminfo_mb", return_value=2048), \
                patch.object(memguard, "_cgroup_mb", return_value=0):
            self.assertEqual(memguard.limit_mb(), 2048)

    def test_tier_boundaries(self):
        cases = {1024: "tiny", 1100: "tiny", 1101: "small",
                 2000: "small", 2001: "normal", 4096: "normal"}
        for mb, want in cases.items():
            with patch.object(memguard, "_meminfo_mb", return_value=mb), \
                    patch.object(memguard, "_cgroup_mb", return_value=0), \
                    patch.dict(os.environ, {"FNM_MEM_LIMIT_MB": str(mb)}):
                self.assertEqual(memguard.tier(), want, mb)
                self.assertEqual(memguard.limit_mb(), mb)


class CgroupDetectionTests(unittest.TestCase):
    def test_reads_own_cgroup_limit_not_root(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            Path(td, "memory.max").write_text(str(2048 * 1024 * 1024))
            with patch.object(memguard, "_cgroup_dir", return_value=td):
                self.assertEqual(memguard._cgroup_mb(), 2048)

    def test_unlimited_own_cgroup_falls_back_to_root(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            Path(td, "memory.max").write_text("max")
            with patch.object(memguard, "_cgroup_dir", return_value=td):
                self.assertEqual(memguard._cgroup_mb(), 0)

    def test_usage_reads_own_cgroup_current(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            Path(td, "memory.current").write_text(str(300 * 1024 * 1024))
            with patch.object(memguard, "_cgroup_dir", return_value=td):
                self.assertEqual(memguard._cgroup_usage_mb(), 300)

    def test_cgroup_dir_parses_proc_self_cgroup(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            proc = Path(td) / "cgroup"
            proc.write_text("0::/system.slice/fnmedia-ext.service\n")
            real_open = open

            def fake_open(path, *args, **kwargs):
                if path == "/proc/self/cgroup":
                    return real_open(proc, *args, **kwargs)
                return real_open(path, *args, **kwargs)
            with patch("builtins.open", side_effect=fake_open):
                got = memguard._cgroup_dir()
            self.assertTrue(got.endswith("system.slice/fnmedia-ext.service"))


class BudgetTests(unittest.TestCase):
    def _limits(self, mb):
        return (patch.object(memguard, "_meminfo_mb", return_value=mb),
                patch.object(memguard, "_cgroup_mb", return_value=0))

    def test_tier_budgets_apply(self):
        p1, p2 = self._limits(1024)
        os.environ.pop("FNM_MEM_LIMIT_MB", None)
        with p1, p2:
            self.assertEqual(memguard.budget("dense"), 28)
            self.assertEqual(memguard.budget("dense_mb"), 28)
            self.assertEqual(memguard.budget("page"), 10)
            self.assertEqual(memguard.budget("java_xmx"), 96)
            self.assertEqual(memguard.budget("node_heap"), 64)
            self.assertEqual(memguard.budget("resident"), 1)
            self.assertEqual(memguard.budget("search_items"), 120)

    def test_small_and_normal_tiers(self):
        for mb, dense, resident in ((1600, 56, 2), (8192, 128, 4)):
            p1, p2 = self._limits(mb)
            os.environ.pop("FNM_MEM_LIMIT_MB", None)
            with p1, p2:
                self.assertEqual(memguard.budget("dense"), dense)
                self.assertEqual(memguard.budget("resident"), resident)

    def test_env_override_per_key(self):
        p1, p2 = self._limits(1024)
        with p1, p2, patch.dict(os.environ, {"FNM_DENSE_MB": "50"}):
            self.assertEqual(memguard.budget("dense"), 50)
            self.assertEqual(memguard.budget("dense_mb"), 50)

    def test_items_keys_ignore_env_override(self):
        p1, p2 = self._limits(1024)
        with p1, p2, patch.dict(os.environ, {"FNM_SEARCH_ITEMS_MB": "9999"}):
            self.assertEqual(memguard.budget("search_items"), 120)

    def test_target_line_is_half_of_limit_and_clamped(self):
        with patch.dict(os.environ, {"FNM_MEM_LIMIT_MB": "1000"}, clear=False):
            os.environ.pop("FNM_MEM_TARGET_MB", None)
            self.assertEqual(memguard.target_mb(), 500)
        with patch.dict(os.environ, {"FNM_MEM_LIMIT_MB": "400"}, clear=False):
            os.environ.pop("FNM_MEM_TARGET_MB", None)
            self.assertEqual(memguard.target_mb(), 280)
        with patch.dict(os.environ, {"FNM_MEM_LIMIT_MB": "8192"}, clear=False):
            os.environ.pop("FNM_MEM_TARGET_MB", None)
            self.assertEqual(memguard.target_mb(), 1400)
        with patch.dict(os.environ, {"FNM_MEM_TARGET_MB": "333"}):
            self.assertEqual(memguard.target_mb(), 333)

    def test_trim_level_escalates_above_target(self):
        self.assertEqual(memguard._level_for(100, 300), 0)
        self.assertEqual(memguard._level_for(300, 300), 1)
        self.assertEqual(memguard._level_for(344, 300), 1)
        self.assertEqual(memguard._level_for(345, 300), 2)

    def test_soft_and_hard_limits_leave_headroom(self):
        with patch.dict(os.environ, {"FNM_MEM_LIMIT_MB": "1000"}):
            self.assertEqual(memguard.soft_mb(), 800)
            self.assertEqual(memguard.hard_mb(), 950)
        with patch.dict(os.environ, {"FNM_MEM_LIMIT_MB": "50"}):
            self.assertEqual(memguard.soft_mb(), 64)
            self.assertEqual(memguard.hard_mb(), 96)


class TrimTests(unittest.TestCase):
    def setUp(self):
        memguard._TRIMS.clear()
        memguard._WATCH["trims"] = 0

    tearDown = setUp

    def test_register_and_trim_calls_with_level(self):
        calls = []
        memguard.register("a", lambda level: calls.append(level) or 3)
        out = memguard.trim(2)
        self.assertEqual(out["a"], 3)
        self.assertEqual(calls, [2])

    def test_callback_without_argument_still_runs(self):
        memguard.register("legacy", lambda: 7)
        self.assertEqual(memguard.trim(2)["legacy"], 7)

    def test_callback_failure_is_isolated(self):
        def boom(level):
            raise RuntimeError("cache busy")
        memguard.register("bad", boom)
        memguard.register("ok", lambda level: 1)
        out = memguard.trim(1)
        self.assertTrue(str(out["bad"]).startswith("err:"))
        self.assertEqual(out["ok"], 1)

    def test_describe_reports_tier_and_registered(self):
        memguard.register("catalog", lambda level: {})
        with patch.dict(os.environ, {"FNM_MEM_LIMIT_MB": "1024"}):
            info = memguard.describe()
        self.assertEqual(info["tier"], "tiny")
        self.assertIn("catalog", info["registered"])
        self.assertLess(info["soft_mb"], info["hard_mb"])

    def test_watchdog_start_is_idempotent_and_stoppable(self):
        with patch.object(memguard, "usage_mb", return_value=0):
            memguard.start_watchdog(interval=3600)
            first = memguard._WATCH["thread"]
            memguard.start_watchdog(interval=3600)
            self.assertIs(memguard._WATCH["thread"], first)
            memguard.stop_watchdog()
            first.join(timeout=5)

    def test_check_now_trims_when_over_target(self):
        calls = []
        memguard.register("a", lambda level: calls.append(level) or {})
        main_thread = threading.get_ident()
        seq = iter([1500, 900])

        def fake_usage():
            # 进程内可能还有后台 memguard 看门狗线程并发采样；只让本测试线程
            # 消费预设序列，避免看门狗抢走 side_effect 造成偶发误报。
            if threading.get_ident() != main_thread:
                return 900
            return next(seq, 900)

        with patch.object(memguard, "usage_mb", side_effect=fake_usage), \
                patch.object(memguard, "target_mb", return_value=1000), \
                patch.object(memguard, "_release_os"):
            level = memguard.check_now()
        self.assertEqual(level, 2)
        self.assertEqual(calls, [2])
        self.assertEqual(memguard._WATCH["trims"], 1)

    def test_check_now_noop_below_target(self):
        calls = []
        memguard.register("a", lambda level: calls.append(level))
        with patch.object(memguard, "usage_mb", return_value=500), \
                patch.object(memguard, "target_mb", return_value=1000):
            self.assertEqual(memguard.check_now(), 0)
        self.assertEqual(calls, [])
        self.assertEqual(memguard._WATCH["trims"], 0)

    def test_watchdog_default_interval_shortened(self):
        self.assertLessEqual(memguard.DEFAULT_WATCH_INTERVAL, 10.0)
        self.assertGreater(memguard.DEFAULT_WATCH_INTERVAL, 0.0)


if __name__ == "__main__":
    unittest.main()
