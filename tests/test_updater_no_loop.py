"""更新完成后不得继续提示可更新（issue 用户反馈：下载到 100% 仍循环提示）。"""
from __future__ import annotations

import asyncio
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import updater


class NoUpdateLoopTests(unittest.TestCase):
    def setUp(self):
        self._old_state = {k: (dict(v) if isinstance(v, dict) else v)
                           for k, v in updater._STATE.items()}
        updater._STATE.update(
            last_check=0.0, last_error="", info=None, status="idle",
            progress="", installed_path="", updated_version="",
            finished_at=0.0, apply_result_path="", install_started=0.0,
            work_dir="", update_unit="")
        self.td = tempfile.TemporaryDirectory()
        root = Path(self.td.name)
        self.state_file = root / "state.json"
        self.result_file = root / "apply-result"
        self.patches = [
            patch.object(updater, "_STATE_FILE", self.state_file),
            patch.object(updater, "_APPLY_RESULT_FILE", self.result_file),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        updater._STATE.clear()
        updater._STATE.update(self._old_state)
        self.td.cleanup()

    def test_cached_result_clears_when_version_catches_up(self):
        """安装完成后的 30 分钟缓存不能继续宣称有更新。"""
        updater._STATE.update(
            last_check=time.time(), status="idle",
            info={"version": "1.4.7", "current_version": "0.0.0",
                  "update_available": True, "asset": "https://dl.test/a.fpk"})
        with patch.object(updater, "current_version", return_value="1.4.7"):
            view = updater.check_sync(force=False)
        self.assertEqual(view["current_version"], "1.4.7")
        self.assertFalse(view["update"]["update_available"])
        self.assertFalse(updater._STATE["info"]["update_available"])

    def test_start_update_refuses_when_target_not_newer(self):
        updater._STATE.update(
            status="idle",
            info={"version": "1.4.7", "current_version": "1.4.7",
                  "update_available": True, "asset": "https://dl.test/a.fpk"})
        with patch.object(updater, "current_version", return_value="1.4.7"), \
                patch.object(updater, "_blocking_install") as install:
            result = asyncio.run(updater.start_update())
        self.assertEqual(result["code"], 400)
        self.assertIn("最新", result["msg"])
        install.assert_not_called()
        self.assertFalse(updater._STATE["info"]["update_available"])

    def test_done_state_expires_to_idle(self):
        updater._STATE.update(
            status="done", updated_version="1.4.7",
            finished_at=time.time() - updater._DONE_TTL - 1)
        view = updater.status()
        self.assertEqual(view["status"], "idle")
        self.assertEqual(view["updated_version"], "1.4.7")

    def test_old_apply_result_does_not_reenter_done_after_expiry(self):
        updater._STATE.update(status="idle", finished_at=0.0)
        self.result_file.write_text("OK 1.4.7")
        view = updater.status()
        self.assertEqual(view["status"], "idle")

    def test_current_version_falls_back_to_known_installed(self):
        root = Path(self.td.name)
        updater._STATE["info"] = {"current_version": "1.2.3",
                                  "update_available": False}
        with patch.object(updater, "_ROOT", root), \
                patch.object(updater, "__file__", str(root / "updater.py")):
            self.assertEqual(updater.current_version(), "1.2.3")

    def test_ok_result_clears_stale_update_flag(self):
        updater._STATE.update(
            status="installing", updated_version="1.4.7",
            info={"version": "1.4.7", "current_version": "0.0.0",
                  "update_available": True})
        self.result_file.write_text("OK 1.4.7")
        with patch.object(updater, "current_version", return_value="1.4.7"):
            view = updater.status()
        self.assertEqual(view["status"], "done")
        self.assertFalse(view["update"]["update_available"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
