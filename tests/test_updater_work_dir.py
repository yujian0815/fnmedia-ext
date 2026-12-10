"""更新必须真的生成升级脚本：历史实现漏传 work 参数（issue #136）。"""
from __future__ import annotations

import hashlib
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import updater


class LaunchUpdaterTests(unittest.TestCase):
    def setUp(self):
        self._old_state = dict(updater._STATE)
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.patches = [patch.object(updater, "_STATE_FILE", self.root / "state.json"),
                        patch.object(updater, "_APPLY_RESULT_FILE", self.root / "apply-result"),
                        patch.object(updater, "_new_work_dir",
                                     side_effect=lambda: self._mkwork()),
                        patch.object(updater.subprocess, "Popen")]
        self._work_no = 0
        for p in self.patches:
            p.start()

    def _mkwork(self):
        self._work_no += 1
        w = self.root / ("run-%d" % self._work_no)
        w.mkdir()
        return w

    def tearDown(self):
        for p in self.patches:
            p.stop()
        updater._STATE.clear()
        updater._STATE.update(self._old_state)
        self.td.cleanup()

    def test_launch_passes_work_dir_to_script_writer(self):
        pkg = self.root / "pkg.fpk"
        pkg.write_bytes(b"x")
        seen = {}

        def _fake_write(_pkg, _version, work):
            seen["work"] = work
            script = Path(work) / "apply-update.sh"
            script.write_text("#!/bin/bash\n")
            return script

        with patch.object(updater, "_write_upgrade_script", side_effect=_fake_write):
            meta = updater._launch_transient_updater(pkg, "9.9.10")
        self.assertIn("work", seen, "_launch_transient_updater 必须传 work 参数")
        self.assertEqual(Path(meta["work_dir"]), Path(seen["work"]))
        self.assertEqual(meta["apply_result_path"], str(Path(seen["work"]) / "apply-result"))
        self.assertGreater(meta["install_started"], 0)

    def test_blocking_install_records_work_dir(self):
        payload = b"abc"
        digest = hashlib.sha256(payload).hexdigest()
        info = {"version": "9.9.10", "asset_name": "updater-test.fpk",
                "asset_size": len(payload), "asset": "https://dl.test/pkg",
                "sum_url": "https://dl.test/sum"}

        def _download(_url, path, _size):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(payload)

        work = self.root / "run-x"
        work.mkdir()
        launch = {"work_dir": str(work),
                  "apply_result_path": str(work / "apply-result"),
                  "install_started": 123.0, "update_unit": "fnmedia-ext-auto-update.service"}
        with patch.object(updater, "_download_with_fallbacks", side_effect=_download), \
                patch.object(updater, "_get_text_with_fallbacks", return_value=digest), \
                patch.object(updater, "_launch_transient_updater", return_value=launch):
            updater._blocking_install(info, None)
        self.assertEqual(updater._STATE["status"], "installing")
        self.assertEqual(updater._STATE["work_dir"], str(work))
        self.assertEqual(updater._STATE["apply_result_path"], str(work / "apply-result"))
        self.assertEqual(updater._STATE["update_unit"], "fnmedia-ext-auto-update.service")


if __name__ == "__main__":
    unittest.main()
