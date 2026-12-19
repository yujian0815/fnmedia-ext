"""门禁夹具卫生：测试不得依赖源码树可写，也不得往仓库里写文件。

对应架构师口径（2026-11-26）：
1. 只读安装位/只读源码树必须能跑这些夹具（`tempfile` 不带 `dir=`，遵守 TMPDIR）；
2. 静态守卫：这两个文件不得再出现 `Path.cwd()/.work` 或 `dir=<仓库>` 形态。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TESTS = ROOT / "tests"


def _run_discover(pattern: str, cwd: str, tmpdir: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["TMPDIR"] = tmpdir
    env["PYTHONPATH"] = os.pathsep.join(
        [str(ROOT), str(ROOT / "tools"), env.get("PYTHONPATH", "")]).rstrip(os.pathsep)
    return subprocess.run(
        [sys.executable, "-m", "unittest", "discover",
         "-s", str(TESTS), "-t", str(TESTS), "-p", pattern],
        cwd=cwd, env=env, capture_output=True, text=True, timeout=240)


class GateFixtureHygieneTests(unittest.TestCase):
    def test_fixtures_do_not_reference_repo_workdir(self):
        for name in ("test_store_flush.py", "test_release_scripts.py"):
            text = (TESTS / name).read_text(encoding="utf-8")
            self.assertNotIn('Path.cwd() / ".work"', text, name)
            self.assertNotIn('dir=root_tmp', text, name)
            self.assertNotIn('Path.cwd() / ".work" / "tmp"', text, name)

    def test_store_flush_runs_with_read_only_cwd(self):
        """cwd 指向只读目录仍要 0 error，且不往仓库写文件。"""
        tmpdir = tempfile.mkdtemp(prefix="gate-ro-")
        read_only = tempfile.mkdtemp(prefix="gate-cwd-")
        before = subprocess.run(["git", "status", "--porcelain"], cwd=ROOT,
                                capture_output=True, text=True).stdout
        try:
            os.chmod(read_only, 0o555)
            result = _run_discover("test_store_flush.py", read_only, tmpdir)
        finally:
            os.chmod(read_only, 0o755)
            shutil.rmtree(read_only, ignore_errors=True)
            shutil.rmtree(tmpdir, ignore_errors=True)
        after = subprocess.run(["git", "status", "--porcelain"], cwd=ROOT,
                               capture_output=True, text=True).stdout
        self.assertEqual(result.returncode, 0,
                         f"只读 cwd 下夹具应全绿：\n{result.stdout}\n{result.stderr}")
        self.assertIn("Ran 4 tests", result.stderr + result.stdout)
        self.assertEqual(before, after, "测试不得改变仓库工作树状态")

    def test_release_scripts_fixture_uses_env_dir(self):
        tmpdir = tempfile.mkdtemp(prefix="gate-ws-")
        try:
            result = _run_discover("test_release_scripts.py", str(ROOT), tmpdir)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)
        self.assertEqual(result.returncode, 0,
                         f"workspace_dir 夹具应全绿：\n{result.stdout}\n{result.stderr}")


if __name__ == "__main__":
    unittest.main()
