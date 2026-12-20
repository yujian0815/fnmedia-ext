"""FPK 生命周期脚本：依赖服务就绪等待、失败诊断日志与在线兜底预算回归（#168）。"""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]
CMD_SRC = ROOT / "packaging/fpk/cmd"


@unittest.skipUnless(os.name == "posix", "FPK 生命周期脚本仅 POSIX/Linux")
class FpkLifecycleTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="fnmedia-fpk-")
        self.root = Path(self._tmp.name)
        self.stage = self.root / "stage"
        self.app = self.stage / "app"
        self.repo = self.app / "repo"
        shutil.copytree(CMD_SRC, self.stage / "cmd")
        (self.stage / "manifest").write_text('version="1.4.61"\n', encoding="utf-8")
        (self.repo / "deploy").mkdir(parents=True)
        self.sock = self.root / "media.sock"
        self.log = self.root / "var/fnmedia-app.log"
        self.temp_log = self.root / "temp-lifecycle.log"
        self.env = os.environ.copy()
        for key in list(self.env):
            if key.startswith(("FNMEDIA_", "TRIM_")) or key == "wizard_agree_terms":
                self.env.pop(key, None)
        self.env.update({
            "TRIM_APPDEST": str(self.app),
            "TRIM_PKGVAR": str(self.root / "var"),
            "TRIM_TEMP_LOGFILE": str(self.temp_log),
            "FNMEDIA_MEDIA_SOCK": str(self.sock),
            "wizard_agree_terms": "agree",
        })
        self._sock = None

    def tearDown(self):
        if self._sock is not None:
            self._sock.close()
        self._tmp.cleanup()

    def open_socket(self):
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(self.sock))
        srv.listen(1)
        self._sock = srv
        return srv

    def write_script(self, rel, body):
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/usr/bin/env bash\n" + body, encoding="utf-8")
        path.chmod(0o755)
        return path

    def fake_venv_python(self, body):
        path = self.repo / ".venv/bin/python"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/usr/bin/env bash\n" + body, encoding="utf-8")
        path.chmod(0o755)
        return path

    def run_cmd(self, name, extra=None, timeout=20):
        env = self.env.copy()
        if extra:
            env.update(extra)
        return subprocess.run(
            ["bash", str(self.stage / "cmd" / name)],
            cwd=str(self.root), env=env, capture_output=True, text=True, timeout=timeout,
        )

    def test_install_init_waits_for_delayed_dependency_socket(self):
        holder = []

        def delayed_bind():
            time.sleep(0.8)
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(self.sock))
            srv.listen(1)
            holder.append(srv)

        t = threading.Thread(target=delayed_bind, daemon=True)
        t.start()
        try:
            proc = self.run_cmd("install_init", {"FNMEDIA_DEP_WAIT_SEC": "5"})
        finally:
            t.join(timeout=5)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = self.log.read_text(encoding="utf-8")
        self.assertIn("BEGIN install_init", text)
        self.assertIn("waiting for dependency socket", text)
        self.assertIn("dependency socket ready", text)
        self.assertIn("DONE install_init", text)
        for srv in holder:
            srv.close()

    def test_install_init_times_out_with_actionable_reason_and_log_tail(self):
        proc = self.run_cmd("install_init", {"FNMEDIA_DEP_WAIT_SEC": "0"})
        self.assertEqual(proc.returncode, 1)
        text = self.log.read_text(encoding="utf-8")
        self.assertIn("BEGIN install_init", text)
        self.assertIn("wizard terms accepted", text)
        self.assertIn("missing after 0s", text)
        self.assertIn("FAIL: 未检测到官方「飞牛影视」", text)
        temp_text = self.temp_log.read_text(encoding="utf-8")
        self.assertIn("未检测到官方「飞牛影视」", temp_text)
        self.assertIn("media.sock", temp_text)
        self.assertIn("trim.media", temp_text)
        self.assertIn("最近生命周期日志", temp_text)
        self.assertIn("BEGIN install_init", temp_text)

    def test_install_init_stops_on_unaccepted_terms_before_waiting(self):
        started = time.monotonic()
        proc = self.run_cmd("install_init", {"FNMEDIA_DEP_WAIT_SEC": "10", "wizard_agree_terms": "no"})
        self.assertEqual(proc.returncode, 1)
        self.assertLess(time.monotonic() - started, 4)
        text = self.log.read_text(encoding="utf-8")
        self.assertNotIn("waiting for dependency socket", text)
        self.assertIn("免责声明", self.temp_log.read_text(encoding="utf-8"))

    def test_install_callback_failure_moves_install_log_tail_to_temp_file(self):
        self.open_socket()
        self.fake_venv_python("exit 0\n")
        self.write_script("deploy/install.sh", 'echo "FAKE-INSTALL-MARKER-168"\necho "ERROR: simulated service failure" >&2\nexit 7\n')
        proc = self.run_cmd("install_callback")
        self.assertEqual(proc.returncode, 1)
        text = self.log.read_text(encoding="utf-8")
        for needle in ("BEGIN install_callback", "install.sh start", "install.sh exit=7",
                       "FAKE-INSTALL-MARKER-168", "FAIL: 接管服务启动失败"):
            self.assertIn(needle, text)
        temp_text = self.temp_log.read_text(encoding="utf-8")
        self.assertIn("接管服务启动失败（deploy/install.sh exit=7）", temp_text)
        self.assertIn("FAKE-INSTALL-MARKER-168", temp_text)
        self.assertIn("最近生命周期日志", temp_text)

    def test_install_callback_exports_log_path_to_bootstrap_and_tails_it(self):
        self.open_socket()
        self.fake_venv_python("exit 1\n")
        self.write_script("deploy/install.sh", "exit 0\n")
        self.write_script(
            "deploy/bootstrap_deps.sh",
            'echo "[fake-bootstrap] marker-168 log=${FNMEDIA_LOG}" >> "${FNMEDIA_LOG}"\nexit 3\n',
        )
        proc = self.run_cmd("install_callback")
        self.assertEqual(proc.returncode, 1)
        text = self.log.read_text(encoding="utf-8")
        self.assertIn(f"[fake-bootstrap] marker-168 log={self.log}", text)
        self.assertIn("deps: bootstrap exit=3", text)
        self.assertIn("Python 运行环境准备失败（bootstrap_deps.sh exit=3", text)
        temp_text = self.temp_log.read_text(encoding="utf-8")
        self.assertIn("[fake-bootstrap] marker-168", temp_text)
        self.assertIn("bootstrap_deps.sh exit=3", temp_text)

    def test_install_callback_success_path_logs_phases(self):
        self.open_socket()
        self.fake_venv_python("exit 0\n")
        self.write_script("deploy/install.sh", 'echo "FAKE-INSTALL-OK"\nexit 0\n')
        proc = self.run_cmd("install_callback")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = self.log.read_text(encoding="utf-8")
        self.assertIn("install.sh start", text)
        self.assertIn("FAKE-INSTALL-OK", text)
        self.assertIn("DONE install_callback", text)

    def test_upgrade_callback_failure_logs_exit_and_service_output(self):
        self.fake_venv_python("exit 0\n")
        self.write_script("deploy/install.sh", 'echo "UPGRADE-MARKER-168"\necho "ERROR: upgrade fail" >&2\nexit 9\n')
        (self.root / "var").mkdir(parents=True, exist_ok=True)
        proc = self.run_cmd("upgrade_callback")
        self.assertEqual(proc.returncode, 1)
        text = self.log.read_text(encoding="utf-8")
        self.assertIn("BEGIN upgrade_callback", text)
        self.assertIn("no state backup found", text)
        self.assertIn("install.sh exit=9", text)
        self.assertIn("UPGRADE-MARKER-168", text)
        temp_text = self.temp_log.read_text(encoding="utf-8")
        self.assertIn("升级后接管服务启动失败（deploy/install.sh exit=9）", temp_text)
        self.assertIn("UPGRADE-MARKER-168", temp_text)

    def test_upgrade_callback_restores_state_and_cleans_backup_on_success(self):
        self.fake_venv_python("exit 0\n")
        self.write_script("deploy/install.sh", "exit 0\n")
        backup = self.root / "var/upgrade-backup"
        (backup / "state").mkdir(parents=True)
        (backup / "state/history.json").write_text('{"ok": true}', encoding="utf-8")
        import tarfile
        with tarfile.open(backup / "state.tar.gz", "w:gz") as tf:
            tf.add(backup / "state", arcname="state")
        proc = self.run_cmd("upgrade_callback")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual((self.repo / "state/history.json").read_text(encoding="utf-8"), '{"ok": true}')
        self.assertFalse(backup.exists())
        text = self.log.read_text(encoding="utf-8")
        self.assertIn("state restored from", text)
        self.assertIn("DONE upgrade_callback", text)

    @unittest.skipUnless(shutil.which("timeout"), "需要 coreutils timeout")
    def test_bootstrap_online_fallback_is_bounded_and_logs_timeout(self):
        shutil.copy2(ROOT / "deploy/bootstrap_deps.sh", self.repo / "deploy/bootstrap_deps.sh")
        self.fake_venv_python("exit 1\n")
        pip = self.repo / ".venv/bin/pip"
        pip.write_text("#!/usr/bin/env bash\necho \"fake-pip $*\" >> \"${FAKE_PIP_LOG}\"\nexec sleep 60\n", encoding="utf-8")
        pip.chmod(0o755)
        pip_log = self.root / "pip.log"
        started = time.monotonic()
        proc = subprocess.run(
            ["bash", str(self.repo / "deploy/bootstrap_deps.sh")],
            cwd=str(self.repo), env={**self.env, "FNMEDIA_LOG": str(self.log),
                "FNMEDIA_REQUIRE_NET": "1", "FNMEDIA_CORE_NET_BUDGET_SEC": "1",
                "FNMEDIA_OPTIONAL_NET_BUDGET_SEC": "0", "FAKE_PIP_LOG": str(pip_log)},
            capture_output=True, text=True, timeout=20,
        )
        elapsed = time.monotonic() - started
        self.assertEqual(proc.returncode, 3, proc.stderr)
        self.assertLess(elapsed, 8)
        text = self.log.read_text(encoding="utf-8")
        self.assertIn("BEGIN bootstrap_deps", text)
        self.assertIn("核心依赖在线安装总预算：1s", text)
        self.assertTrue("源超时" in text or "超预算" in text, text)
        self.assertIn("FAIL: 依赖在线安装全部失败", text)

    @unittest.skipUnless(shutil.which("timeout"), "需要 coreutils timeout")
    def test_bootstrap_optional_dependencies_share_budget_and_degrade(self):
        shutil.copy2(ROOT / "deploy/bootstrap_deps.sh", self.repo / "deploy/bootstrap_deps.sh")
        self.fake_venv_python('case "${2:-}" in *fastapi*) exit 0 ;; *) exit 1 ;; esac\n')
        pip = self.repo / ".venv/bin/pip"
        pip.write_text("#!/usr/bin/env bash\necho \"fake-pip $*\" >> \"${FAKE_PIP_LOG}\"\nexec sleep 60\n", encoding="utf-8")
        pip.chmod(0o755)
        pip_log = self.root / "pip.log"
        started = time.monotonic()
        proc = subprocess.run(
            ["bash", str(self.repo / "deploy/bootstrap_deps.sh")],
            cwd=str(self.repo), env={**self.env, "FNMEDIA_LOG": str(self.log),
                "FNMEDIA_CORE_NET_BUDGET_SEC": "60", "FNMEDIA_OPTIONAL_NET_BUDGET_SEC": "1",
                "FAKE_PIP_LOG": str(pip_log)},
            capture_output=True, text=True, timeout=20,
        )
        elapsed = time.monotonic() - started
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertLess(elapsed, 8)
        text = self.log.read_text(encoding="utf-8")
        self.assertIn("核心依赖已就绪", text)
        self.assertIn("可选依赖 Pillow 在线安装尝试", text)
        self.assertIn("超预算", text)
        self.assertIn("DONE bootstrap_deps", text)


if __name__ == "__main__":
    unittest.main()
