"""更新必须以独立脚本 apply-result 为准（issue #49）。"""
from __future__ import annotations

import hashlib
import json
import time
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import updater


class ApplyResultTests(unittest.TestCase):
    def setUp(self):
        self._old_state = dict(updater._STATE)
        updater._STATE.update(status="idle", progress="", last_error="",
                              updated_version="", finished_at=0.0)
        self.td = tempfile.TemporaryDirectory()
        root = Path(self.td.name)
        self.state_file = root / "state.json"
        self.result_file = root / "apply-result"
        self.patches = [patch.object(updater, "_STATE_FILE", self.state_file),
                        patch.object(updater, "_APPLY_RESULT_FILE", self.result_file),
                        patch.object(updater, "_BASE_DIR", root / "base")]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        updater._STATE.clear()
        updater._STATE.update(self._old_state)
        self.td.cleanup()

    def test_install_waits_for_ok_result(self):
        payload = b"abc"
        digest = hashlib.sha256(payload).hexdigest()
        info = {"version": "9.9.9", "asset_name": "updater-test.fpk",
                "asset_size": len(payload), "asset": "https://dl.test/pkg",
                "sum_url": "https://dl.test/sum"}

        def _download(_url, path, _size):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(payload)

        with patch.object(updater, "_download_with_fallbacks", side_effect=_download), \
                patch.object(updater, "_get_text_with_fallbacks", return_value=digest), \
                patch.object(updater, "_launch_transient_updater") as launch:
            updater._blocking_install(info, None)
        launch.assert_called_once()
        self.assertEqual(updater._STATE["status"], "installing")
        self.assertEqual(updater.status()["status"], "installing")

        self.result_file.write_text("OK 9.9.9")
        view = updater.status()
        self.assertEqual(view["status"], "done")
        self.assertEqual(view["updated_version"], "9.9.9")

    def test_fail_result_becomes_error_not_done(self):
        updater._STATE.update(status="installing", progress="安装中")
        self.result_file.write_text("FAIL service did not start")
        view = updater.status()
        self.assertEqual(view["status"], "error")
        self.assertIn("service did not start", view["last_error"])

    def test_restore_installing_without_result_stays_installing(self):
        self.state_file.write_text('{"status":"installing","progress":"安装中"}')
        updater._restore()
        self.assertEqual(updater._STATE["status"], "installing")

    def test_restore_download_interrupted_is_error(self):
        self.state_file.write_text('{"status":"downloading","progress":"下载中"}')
        updater._restore()
        self.assertEqual(updater._STATE["status"], "error")
        self.assertIn("重新发起更新", updater._STATE["progress"])

    def test_restore_ok_result_completes(self):
        self.state_file.write_text('{"status":"installing","progress":"安装中"}')
        self.result_file.write_text("OK 1.2.3")
        updater._restore()
        self.assertEqual(updater._STATE["status"], "done")
        self.assertEqual(updater._STATE["updated_version"], "1.2.3")

    def test_check_reconciles_result_instead_of_stale_installing(self):
        """issue #169：管理页重新检测走 /update/check，必须核对 apply-result。"""
        updater._STATE.update(
            status="installing", progress="正在应用更新，等待脚本结果确认…",
            updated_version="9.9.9", install_started=time.time() - 30,
            finished_at=0.0, apply_result_path=str(self.result_file),
            info={"version": "9.9.9", "current_version": "9.9.9",
                  "update_available": False},
            last_check=time.time(), update_unit="fnmedia-ext-auto-update.service")
        self.result_file.write_text("OK 9.9.9")
        view = updater.check_sync(False)
        self.assertEqual(view["status"], "done")
        self.assertEqual(view["updated_version"], "9.9.9")

        # 强制检查走 busy 分支也不能回显旧的 installing。
        updater._STATE.update(status="installing", progress="等待中", finished_at=0.0)
        view = updater.check_sync(True)
        self.assertEqual(view["status"], "done")

    def test_restore_matching_version_completes_without_watchdog_wait(self):
        """issue #169：新版本进程已启动、结果标记缺失时立即完成，不等 600s。"""
        started = time.time() - 60
        self.state_file.write_text(json.dumps({
            "status": "installing", "progress": "正在应用更新，等待脚本结果确认…",
            "updated_version": "9.9.9", "install_started": started,
            "info": None, "apply_result_path": "", "update_unit": ""}))
        with patch.object(updater, "_PROCESS_STARTED_AT", time.time()), \
                patch.object(updater, "current_version", return_value="9.9.9"), \
                patch.object(updater, "_unit_active", return_value=False):
            updater._restore()
        self.assertEqual(updater._STATE["status"], "done")
        self.assertEqual(updater._STATE["updated_version"], "9.9.9")
        self.assertEqual(updater._STATE["last_error"], "")

    def test_view_version_match_completes_after_restart(self):
        started = time.time() - 60
        updater._STATE.update(
            status="installing", progress="正在应用更新，等待脚本结果确认…",
            updated_version="9.9.9", install_started=started,
            finished_at=0.0, last_error="", info=None,
            apply_result_path=str(self.result_file),
            update_unit="fnmedia-ext-auto-update.service")
        with patch.object(updater, "_PROCESS_STARTED_AT", time.time()), \
                patch.object(updater, "current_version", return_value="9.9.9"), \
                patch.object(updater, "_unit_active", return_value=False):
            view = updater.status()
        self.assertEqual(view["status"], "done")
        self.assertEqual(view["updated_version"], "9.9.9")


if __name__ == "__main__":
    unittest.main()


class WatchdogTests(unittest.TestCase):
    """issue #156：脚本无结果时轮询也要跑看门狗，不能永久停在 installing。"""

    def setUp(self):
        self._old_state = dict(updater._STATE)
        self.td = tempfile.TemporaryDirectory()
        root = Path(self.td.name)
        self.state_file = root / "state.json"
        self.result_file = root / "apply-result"
        self.patches = [patch.object(updater, "_STATE_FILE", self.state_file),
                        patch.object(updater, "_APPLY_RESULT_FILE", self.result_file),
                        patch.object(updater, "_BASE_DIR", root / "base")]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        updater._STATE.clear()
        updater._STATE.update(self._old_state)
        self.td.cleanup()

    def _installing(self, ago: float) -> None:
        updater._STATE.update(
            status="installing", progress="升级脚本已启动，等待执行结果确认…",
            last_error="", updated_version="9.9.9", info=None,
            install_started=time.time() - ago, finished_at=0.0,
            update_unit="fnmedia-ext-auto-update.service")

    def test_view_times_out_when_unit_gone(self):
        self._installing(updater._INSTALL_WATCHDOG_SEC + 100)
        with patch.object(updater, "_unit_active", return_value=False):
            view = updater.status()
        self.assertEqual(view["status"], "error")
        self.assertIn("看门狗", view["last_error"])
        self.assertEqual(json.loads(self.state_file.read_text(encoding="utf-8"))["status"], "error")

    def test_view_keeps_installing_while_unit_alive(self):
        self._installing(updater._INSTALL_WATCHDOG_SEC + 100)
        with patch.object(updater, "_unit_active", return_value=True):
            view = updater.status()
        self.assertEqual(view["status"], "installing")

    def test_view_hard_cap_even_if_unit_reports_active(self):
        self._installing(updater._INSTALL_WATCHDOG_SEC * 2 + 100)
        with patch.object(updater, "_unit_active", return_value=True):
            view = updater.status()
        self.assertEqual(view["status"], "error")
        self.assertIn("长时间无结果", view["last_error"])

    def test_restore_times_out_when_unit_gone(self):
        self._installing(updater._INSTALL_WATCHDOG_SEC + 100)
        updater._persist()  # _restore 读的是落盘快照（服务重启后的场景）
        updater._STATE.update(status="idle", install_started=0.0)
        with patch.object(updater, "_unit_active", return_value=False):
            updater._restore()
        self.assertEqual(updater._STATE["status"], "error")

    def test_upgrade_script_writes_fail_on_any_exit(self):
        work = Path(self.td.name) / "work"
        work.mkdir()
        script = updater._write_upgrade_script(
            Path(self.td.name) / "pkg.fpk", "1.4.25", work)
        body = script.read_text(encoding="utf-8")
        self.assertIn("trap cleanup EXIT", body)
        self.assertIn('[ ! -s "$MARK" ]', body)

    def test_upgrade_script_marks_app_started_in_appcenter(self):
        """issue #176：自更新只走 systemctl，应用中心会停在未启用；脚本必须补 start。"""
        work = Path(self.td.name) / "work"
        work.mkdir()
        script = updater._write_upgrade_script(
            Path(self.td.name) / "pkg.fpk", "1.4.25", work)
        body = script.read_text(encoding="utf-8")
        self.assertIn('start fnmedia-ext', body)
        self.assertIn('command -v appcenter-cli', body)
        self.assertIn('/usr/trim/bin/appcenter-cli', body)
        start_idx = body.index('"$AC" start fnmedia-ext')
        self.assertGreater(start_idx, body.index('bash "$ROOT/deploy/install.sh"'))
        self.assertGreater(start_idx, body.index('systemctl is-active --quiet fnmedia-ext.service'))
        self.assertLess(start_idx, body.index('echo "OK $NEWVER" > "$MARK"'))
        self.assertIn('appcenter start 失败（不影响服务）', body)

    def test_watchdog_uses_state_mtime_when_install_started_missing(self):
        # issue #160：旧版本 race 落盘的 installing 没有 install_started。
        updater._STATE.update(
            status="installing", progress="正在应用更新，等待脚本结果确认…",
            last_error="", updated_version="", info=None, finished_at=0.0,
            install_started=0.0, apply_result_path="", update_unit="")
        updater._persist()
        old = time.time() - updater._INSTALL_WATCHDOG_SEC - 100
        import os
        os.utime(self.state_file, (old, old))
        with patch.object(updater, "_unit_active", return_value=False):
            view = updater.status()
        self.assertEqual(view["status"], "error")
        self.assertIn("看门狗", view["last_error"])

    def test_watchdog_fresh_missing_started_stays_installing(self):
        updater._STATE.update(
            status="installing", progress="正在应用更新，等待脚本结果确认…",
            last_error="", updated_version="", info=None, finished_at=0.0,
            install_started=0.0, apply_result_path="", update_unit="")
        updater._persist()
        view = updater.status()
        self.assertEqual(view["status"], "installing")

    def test_stale_installing_with_version_matches_is_done(self):
        # issue #160：升级实际已成功到 1.4.31，但结果路径未落盘 → 不能永远卡住。
        updater._STATE.update(
            status="installing", progress="正在应用更新，等待脚本结果确认…",
            last_error="", updated_version="", info={"version": "9.9.9"},
            finished_at=0.0, install_started=0.0, apply_result_path="")
        updater._persist()
        old = time.time() - updater._INSTALL_WATCHDOG_SEC - 100
        import os
        os.utime(self.state_file, (old, old))
        with patch.object(updater, "current_version", return_value="9.9.9"), \
                patch.object(updater, "_unit_active", return_value=False):
            view = updater.status()
        self.assertEqual(view["status"], "done")
        self.assertEqual(view["updated_version"], "9.9.9")
        self.assertEqual(view["last_error"], "")

    def test_launch_persists_result_path_before_spawn(self):
        # issue #160：脚本可能在本函数返回前停服，spawn 前必须已落盘结果路径。
        import os
        old_base = updater._BASE_DIR
        updater._BASE_DIR = Path(self.td.name) / "base"
        try:
            captured = {}

            def _fake_popen(cmd, *a, **kw):
                captured["state"] = json.loads(
                    self.state_file.read_text(encoding="utf-8"))
                return object()

            fake_euid = os.geteuid() if hasattr(os, "geteuid") else 0
            with patch.object(updater.os, "geteuid", return_value=fake_euid,
                              create=True), \
                    patch.object(updater.subprocess, "Popen", side_effect=_fake_popen), \
                    patch.object(updater, "time",
                                 type("FakeTime", (), {"time": staticmethod(time.time),
                                                       "sleep": staticmethod(lambda _s: None)})()):
                meta = updater._launch_transient_updater(
                    Path(self.td.name) / "pkg.fpk", "9.9.9")
            st = captured["state"]
            self.assertEqual(st["status"], "installing")
            self.assertEqual(st["apply_result_path"], meta["apply_result_path"])
            self.assertEqual(st["updated_version"], "9.9.9")
            self.assertTrue(st["install_started"] > 0)
            self.assertTrue(Path(st["work_dir"]).is_dir())
        finally:
            updater._BASE_DIR = old_base
