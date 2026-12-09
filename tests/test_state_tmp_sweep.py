"""state/*.tmp 孤儿清扫回归：只删超过 max_age 的临时文件，正在写的保留。"""
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "proxy"))

import catalog as catalogmod  # noqa: E402


class SweepStaleTmpTests(unittest.TestCase):
    def test_sweeps_only_old_tmp_files(self):
        with tempfile.TemporaryDirectory() as d:
            old = os.path.join(d, "tmpabc123.tmp")
            fresh = os.path.join(d, "tmpdef456.tmp")
            keep = os.path.join(d, "catalog_dense.json")
            for p in (old, fresh, keep):
                with open(p, "w", encoding="utf-8") as fh:
                    fh.write("x" * 16)
            past = time.time() - 3600
            os.utime(old, (past, past))
            with mock.patch.dict(os.environ, {"FNM_STATE_DIR": d}):
                out = catalogmod.sweep_stale_tmp(max_age=600)
            self.assertEqual(out["removed"], 1)
            self.assertGreaterEqual(out["bytes"], 16)
            self.assertFalse(os.path.exists(old))
            self.assertTrue(os.path.exists(fresh))
            self.assertTrue(os.path.exists(keep))

    def test_keeps_everything_when_all_fresh(self):
        with tempfile.TemporaryDirectory() as d:
            fresh = os.path.join(d, "tmpzzz.tmp")
            with open(fresh, "w", encoding="utf-8") as fh:
                fh.write("y")
            with mock.patch.dict(os.environ, {"FNM_STATE_DIR": d}):
                out = catalogmod.sweep_stale_tmp()
            self.assertEqual(out["removed"], 0)
            self.assertEqual(out["skipped"], 1)
            self.assertTrue(os.path.exists(fresh))

    def test_app_registers_periodic_sweep(self):
        with open(os.path.join(ROOT, "proxy", "app.py"), encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("_state_tmp_sweep_loop", src)
        self.assertIn("tmp_sweep_task", src)
        self.assertIn("catalogmod.sweep_stale_tmp()", src)

    def test_missing_state_dir_is_safe(self):
        with tempfile.TemporaryDirectory() as d:
            missing = os.path.join(d, "nope")
            with mock.patch.dict(os.environ, {"FNM_STATE_DIR": missing}):
                out = catalogmod.sweep_stale_tmp()
            self.assertEqual(out, {"removed": 0, "bytes": 0, "skipped": 0})


if __name__ == "__main__":
    unittest.main()
