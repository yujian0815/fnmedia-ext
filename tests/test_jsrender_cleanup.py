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
