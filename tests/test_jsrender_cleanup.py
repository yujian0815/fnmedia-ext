"""jsrender 进程/临时目录清理回归。

背景：旧实现超时只杀 node，chromium 子进程变孤儿常驻（实测 167MB/2h24m），
profile 目录落在系统盘 /tmp 且异常退出不清理。这里守住新的清理契约。
"""
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "proxy"))
import jsrender  # noqa: E402


class TestProfileRoot:
    def test_default_not_system_tmp(self, monkeypatch):
        monkeypatch.delenv("FNM_JS_PROFILE_DIR", raising=False)
        root = jsrender.profile_root()
        assert root.name == "jsrender"
        assert not str(root).startswith("/tmp/")

    def test_env_override_used_at_import(self):
        # _PROFILE_ROOT 在 import 时求值；真实进程里由环境变量决定，
        # 这里直接验证「配置值会被 path 化并落到该目录」的契约。
        assert isinstance(jsrender._PROFILE_ROOT, Path)
        assert jsrender.profile_root() == jsrender._PROFILE_ROOT


class TestSweep:
    def test_removes_old_keeps_new(self, tmp_path, monkeypatch):
        monkeypatch.setattr(jsrender, "_PROFILE_ROOT", tmp_path)
        old = tmp_path / "run-old"
        new = tmp_path / "run-new"
        old.mkdir()
        new.mkdir()
        (old / "x").write_text("1")
        past = time.time() - jsrender._PROFILE_TTL - 60
        os.utime(old, (past, past))
        assert jsrender.sweep_profiles() == 1
        assert not old.exists() and new.exists()


class TestKillGroup:
    def test_kills_whole_group(self):
        proc = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(60)"],
                                start_new_session=True)
        try:
            assert proc.poll() is None
            jsrender._kill_group(proc)
            assert proc.poll() is not None
        finally:
            if proc.poll() is None:
                proc.kill()


class TestTerminateGroup:
    def test_sigterm_grace_runs_cleanup_handler(self, tmp_path):
        marker = tmp_path / "term.txt"
        ready = tmp_path / "ready.txt"
        code = (
            "import signal,sys,time\n"
            "signal.signal(signal.SIGTERM, lambda *a: "
            "(open(sys.argv[1], 'w').write('ok'), sys.exit(0)))\n"
            "open(sys.argv[2], 'w').write('1')\n"
            "time.sleep(60)\n"
        )
        proc = subprocess.Popen([sys.executable, "-c", code, str(marker), str(ready)],
                                start_new_session=True)
        try:
            for _ in range(100):
                if ready.exists():
                    break
                time.sleep(0.02)
            assert ready.exists()
            jsrender._terminate_group(proc, grace=2.0)
            assert marker.read_text() == "ok"
            assert proc.poll() is not None
        finally:
            if proc.poll() is None:
                jsrender._kill_group(proc)


class TestKillProfileTree:
    def test_kills_detached_chrome_by_unique_profile(self, tmp_path):
        root = tmp_path / "run-unique"
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time;time.sleep(60)",
             "--user-data-dir=" + str(root / "run-x")], start_new_session=True)
        try:
            assert jsrender._kill_profile_tree(root) >= 1
            proc.wait(timeout=3)
            assert proc.poll() is not None
        finally:
            if proc.poll() is None:
                jsrender._kill_group(proc)


class TestRenderTimeoutCleanup:
    def test_timeout_kills_detached_child_tree(self, tmp_path, monkeypatch):
        script = tmp_path / "fake_node.py"
        script.write_text(
            "import os, subprocess, sys, time\n"
            "root = os.environ['FNM_JS_PROFILE_ROOT']\n"
            "os.makedirs(root, exist_ok=True)\n"
            "child = subprocess.Popen([sys.executable, '-c', "
            "'import time;time.sleep(60)', "
            "'--user-data-dir=' + root + '/run-x/chrome'], start_new_session=True)\n"
            "open(os.environ['TEST_PID_FILE'], 'w').write(str(child.pid))\n"
            "time.sleep(60)\n"
        )
        monkeypatch.setattr(jsrender, "_SCRIPT", script)
        monkeypatch.setattr(jsrender, "node_binary", lambda: sys.executable)
        monkeypatch.setattr(jsrender, "chrome_binary", lambda: "/bin/true")
        monkeypatch.setattr(jsrender, "_PROFILE_ROOT", tmp_path / "profiles")
        pid_file = tmp_path / "child.pid"
        monkeypatch.setenv("TEST_PID_FILE", str(pid_file))
        try:
            assert jsrender.render("https://timeout.test/page", timeout=0.8) == ""
            pid = int(pid_file.read_text())

            def alive():
                try:
                    state = Path("/proc/%d/stat" % pid).read_text(
                        "utf-8", "replace").rsplit(")", 1)[1].split()[0]
                    return state != "Z"
                except OSError:
                    return False

            for _ in range(40):
                if not alive():
                    break
                time.sleep(0.05)
            assert not alive(), "timeout left detached chromium child alive"
        finally:
            if pid_file.exists():
                try:
                    os.kill(int(pid_file.read_text()), 9)
                except OSError:
                    pass


class TestReapOrphans:
    def _spawn(self, root):
        return subprocess.Popen(
            [sys.executable, "-c", "import time;time.sleep(60)",
             "--user-data-dir=" + str(root)], start_new_session=True)

    def test_skips_active_process(self, tmp_path, monkeypatch):
        monkeypatch.setattr(jsrender, "_PROFILE_ROOT", tmp_path)
        proc = self._spawn(tmp_path)
        jsrender._ACTIVE.add(proc.pid)
        try:
            assert jsrender.reap_orphans(force=True)["killed"] == 0
            assert proc.poll() is None
        finally:
            jsrender._ACTIVE.discard(proc.pid)
            jsrender._kill_group(proc)

    def test_skips_fresh_process(self, tmp_path, monkeypatch):
        monkeypatch.setattr(jsrender, "_PROFILE_ROOT", tmp_path)
        proc = self._spawn(tmp_path)
        try:
            assert jsrender.reap_orphans(force=True)["killed"] == 0
            assert proc.poll() is None
        finally:
            jsrender._kill_group(proc)

    def test_kills_old_orphan(self, tmp_path, monkeypatch):
        monkeypatch.setattr(jsrender, "_PROFILE_ROOT", tmp_path)
        proc = self._spawn(tmp_path)
        try:
            monkeypatch.setattr(jsrender, "_proc_age", lambda pid: 99999.0)
            assert jsrender.reap_orphans(force=True)["killed"] >= 1
            time.sleep(0.3)
            assert proc.poll() is not None
        finally:
            if proc.poll() is None:
                jsrender._kill_group(proc)


class TestStatus:
    def test_status_reports_profile_root(self):
        st = jsrender.status()
        assert Path(st["profile_root"]) == jsrender.profile_root()
