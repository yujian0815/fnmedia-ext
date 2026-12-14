import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "proxy"))

import hongguo_native as hn  # noqa: E402


def _make_core(root: Path, *, with_compat: bool = True) -> Path:
    """造一个最小内核目录：server/src/main.js + compat.js + config.json。"""
    core = root / "core"
    (core / "server" / "src").mkdir(parents=True)
    (core / "server" / "config").mkdir(parents=True)
    (core / "server" / "src" / "main.js").write_text("//entry\n", encoding="utf-8")
    if with_compat:
        (core / "server" / "src" / "compat.js").write_text("//compat\n", encoding="utf-8")
    (core / "server" / "config" / "config.json").write_text("{}", encoding="utf-8")
    # 运行期目录不该被复制进 APP
    (core / "server" / "stream-cache").mkdir()
    (core / "server" / "stream-cache" / "junk.mp4").write_bytes(b"x")
    (core / "__pycache__").mkdir()
    (core / "__pycache__" / "x.pyc").write_bytes(b"x")
    (core / "web").mkdir()
    (core / "web" / "index.html").write_text("x", encoding="utf-8")
    return core


class NativePreflightTests(unittest.TestCase):
    def _preflight(self, core: Path | None, node_version: str = "v24.22.3"):
        with mock.patch.object(hn, "CORE", core if core is not None else Path("/nonexistent/core")), \
                mock.patch.object(hn, "_node", return_value="/usr/bin/node"), \
                mock.patch.object(hn, "_python", return_value=""), \
                mock.patch.object(hn, "_ffmpeg", return_value=""), \
                mock.patch.object(hn, "_binary_version", return_value=node_version):
            return hn.preflight()

    def test_missing_core_blocks_deploy(self):
        pre = self._preflight(None)
        self.assertFalse(pre["ok"])
        self.assertEqual(pre["stage"], "asset_missing")

    def test_incomplete_core_blocks_deploy(self):
        with tempfile.TemporaryDirectory() as td:
            core = _make_core(Path(td), with_compat=False)
            pre = self._preflight(core)
        self.assertFalse(pre["ok"])
        self.assertEqual(pre["stage"], "asset_incomplete")

    def test_old_node_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            core = _make_core(Path(td))
            pre = self._preflight(core, node_version="v18.20.0")
        self.assertFalse(pre["ok"])
        self.assertEqual(pre["stage"], "node_too_old")

    def test_ready_without_python_or_ffmpeg(self):
        with tempfile.TemporaryDirectory() as td:
            core = _make_core(Path(td))
            pre = self._preflight(core)
        self.assertTrue(pre["ok"])
        self.assertEqual(pre["stage"], "ready")
        self.assertFalse(pre["python"])
        self.assertFalse(pre["ffmpeg"])
        self.assertIn("1.4.1", pre["message"])


class NativeRuntimeTests(unittest.TestCase):
    def _install(self, root: Path, core: Path):
        home = root / "home"
        with mock.patch.object(hn, "CORE", core), \
                mock.patch.object(hn, "HOME", home), \
                mock.patch.object(hn, "APP", home / "app"), \
                mock.patch.object(hn, "DATA", home / "data"), \
                mock.patch.object(hn, "CACHE", home / "data" / "stream-cache"), \
                mock.patch.object(hn, "DOWNLOAD", home / "data" / "download"):
            hn.install_runtime()
        return home

    def test_install_copies_core_and_makes_runtime_dirs(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            core = _make_core(root)
            home = self._install(root, core)
            self.assertTrue((home / "app" / "server" / "src" / "main.js").is_file())
            self.assertTrue((home / "app" / "server" / "src" / "compat.js").is_file())
            self.assertTrue((home / "app" / "server" / "config" / "config.json").is_file())
            self.assertTrue((home / "app" / "web" / "index.html").is_file())
            # 运行期产物不复制
            self.assertFalse((home / "app" / "__pycache__").exists())
            self.assertFalse((home / "app" / "server" / "stream-cache" / "junk.mp4").exists())
            # 数据目录建好
            self.assertTrue((home / "data" / "stream-cache").is_dir())
            self.assertTrue((home / "data" / "download").is_dir())

    def test_install_rejects_incomplete_core(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            core = _make_core(root, with_compat=False)
            with self.assertRaises(RuntimeError):
                self._install(root, core)

    def test_install_keeps_existing_api_keys(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            core = _make_core(root)
            old = root / "home" / "app" / "server" / "config"
            old.mkdir(parents=True)
            (old / "apikeys.json").write_text('{"keys": []}', encoding="utf-8")
            home = self._install(root, core)
            kept = (home / "app" / "server" / "config" / "apikeys.json")
            self.assertTrue(kept.is_file())
            self.assertEqual(kept.read_text(encoding="utf-8"), '{"keys": []}')

    def test_unit_runs_core_entry_without_venv(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with mock.patch.object(hn, "APP", root / "app"), \
                    mock.patch.object(hn, "DATA", root / "data"), \
                    mock.patch.object(hn, "CACHE", root / "data" / "stream-cache"), \
                    mock.patch.object(hn, "DOWNLOAD", root / "data" / "download"), \
                    mock.patch.object(hn, "_node", return_value="/usr/bin/node"):
                text = hn._unit_text()
        self.assertIn("ExecStart=/usr/bin/node", text)
        self.assertIn("server/src/main.js", text)
        self.assertIn("PORT=8787", text)
        self.assertIn("HONGGUO_STREAM_CACHE=", text)
        self.assertIn("HONGGUO_DOWNLOAD_DIR=", text)
        self.assertIn("HG_OPEN_BROWSER=0", text)
        self.assertNotIn("venv", text)
        self.assertNotIn("HONGGUO_PYTHON", text)
        self.assertNotIn("index.mjs", text)
        exec_line = next(line for line in text.splitlines() if line.startswith("ExecStart="))
        self.assertNotIn("docker", exec_line.lower())

    def test_status_reads_unit_and_health(self):
        with tempfile.TemporaryDirectory() as td:
            unit = Path(td) / "hongguo-web.service"
            unit.write_text("x", encoding="utf-8")
            with mock.patch.object(hn, "UNIT_PATH", unit), \
                    mock.patch.object(hn, "_systemctl",
                                      return_value=mock.Mock(returncode=0, stdout="active\n")), \
                    mock.patch.object(hn, "health",
                                      return_value=(True, "HTTP 200", {"version": "1.4.1"})):
                status = hn.status()
        self.assertTrue(status["running"])
        self.assertTrue(status["healthy"])
        self.assertIn("1.4.1", status["status"])

    def test_ensure_venv_is_noop(self):
        self.assertIsNone(hn.ensure_venv())


class RuntimeModeTests(unittest.TestCase):
    def test_default_is_native(self):
        # 原生内核是目标形态；Docker 只在用户显式切换后作为回滚路径。
        import hongguo_deploy as hg
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.dict(os.environ, {}, clear=False), \
                mock.patch.object(hg, "RUNTIME_FILE", Path(td) / "hongguo-runtime.txt"):
            os.environ.pop("HONGGUO_RUNTIME", None)
            self.assertEqual(hg._runtime_mode(), "native")

    def test_saved_docker_mode_is_honoured(self):
        import hongguo_deploy as hg
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.dict(os.environ, {}, clear=False), \
                mock.patch.object(hg, "RUNTIME_FILE", Path(td) / "hongguo-runtime.txt"):
            os.environ.pop("HONGGUO_RUNTIME", None)
            self.assertEqual(hg.set_runtime_mode("docker"), "docker")
            self.assertEqual(hg._runtime_mode(), "docker")

    def test_saved_native_mode_is_read(self):
        import hongguo_deploy as hg
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.dict(os.environ, {}, clear=False), \
                mock.patch.object(hg, "RUNTIME_FILE", Path(td) / "hongguo-runtime.txt"):
            os.environ.pop("HONGGUO_RUNTIME", None)
            self.assertEqual(hg.set_runtime_mode("native"), "native")
            self.assertEqual(hg._runtime_mode(), "native")

    def test_env_overrides_saved_mode(self):
        import hongguo_deploy as hg
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(hg, "RUNTIME_FILE", Path(td) / "hongguo-runtime.txt"), \
                mock.patch.dict(os.environ, {"HONGGUO_RUNTIME": "docker"}):
            hg.set_runtime_mode("native")
            self.assertEqual(hg._runtime_mode(), "docker")

    def test_rejects_unknown_mode(self):
        import hongguo_deploy as hg
        with self.assertRaises(ValueError):
            hg.set_runtime_mode("podman")


class NativeDeployDispatchTests(unittest.TestCase):
    def test_native_mode_dispatches_status(self):
        import hongguo_deploy as hg
        fake = mock.Mock()
        fake.preflight.return_value = {"ok": True, "message": ""}
        fake.RUNTIME_VERSION = "1.4.1"
        fake.HOME = "/tmp/native"
        fake.status.return_value = {"exists": True, "running": True, "healthy": True,
                                    "status": "原生 active", "health_message": ""}
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.dict(os.environ, {"HONGGUO_RUNTIME": "native"}), \
                mock.patch.object(hg, "_native", return_value=fake), \
                mock.patch.object(hg, "HOME", Path(td)), \
                mock.patch.object(hg, "resolver_ready", return_value=(True, "")), \
                mock.patch.object(hg, "_cms_health", return_value=(True, "")):
            data = hg.status()
        self.assertEqual(data["runtime"], "native")
        self.assertTrue(data["available"])
        self.assertTrue(data["healthy"])
        self.assertEqual(data["image"], "native:1.4.1")

    def test_native_deploy_stops_docker_when_not_running(self):
        import hongguo_deploy as hg
        fake = mock.Mock()
        fake.preflight.return_value = {"ok": True, "message": ""}
        fake.status.return_value = {"running": False}
        fake.health.return_value = (True, "", {})
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.dict(os.environ, {"HONGGUO_RUNTIME": "native"}), \
                mock.patch.object(hg, "_native", return_value=fake), \
                mock.patch.object(hg, "HOME", Path(td)), \
                mock.patch.object(hg, "ensure_resolver"), \
                mock.patch.object(hg, "_stop_docker_for_native") as stop_docker:
            hg._native_deploy_work(mock.Mock())
        stop_docker.assert_called_once()

    def test_native_deploy_work_reaches_ready(self):
        import hongguo_deploy as hg
        fake = mock.Mock()
        fake.preflight.return_value = {"ok": True, "message": ""}
        fake.health.return_value = (True, "", {})
        source = mock.Mock()
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.dict(os.environ, {"HONGGUO_RUNTIME": "native"}), \
                mock.patch.object(hg, "_native", return_value=fake), \
                mock.patch.object(hg, "HOME", Path(td)), \
                mock.patch.object(hg, "ensure_resolver") as resolver:
            hg._native_deploy_work(source)
        fake.deploy.assert_called_once()
        resolver.assert_called_once()
        source.assert_called_once()
        self.assertEqual(hg._JOB["stage"], "ready")


class DockerDataMigrationTests(unittest.TestCase):
    def test_legacy_migration_is_disabled_for_core_1_4_0(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(hn, "DATA", Path(td) / "data"), \
                    mock.patch.object(hn, "_docker_data_dir") as probe:
                result = hn.migrate_docker_data()
        self.assertTrue(result["ok"])
        self.assertEqual(result["skipped"], "core_1_4_0_no_legacy_state")
        probe.assert_not_called()


class NodeDiscoveryTests(unittest.TestCase):
    """#152：fnOS 的 Node 应用包内没有 target 层，且系统 PATH 上是 v18。"""

    def test_candidates_cover_package_without_target_dir(self):
        with tempfile.TemporaryDirectory() as td:
            pkg = Path(td) / "nodejs_v24" / "bin"
            pkg.mkdir(parents=True)
            node = pkg / "node"
            node.write_text("#!/bin/sh\n", encoding="utf-8")
            node.chmod(0o755)
            with mock.patch.object(hn, "_NODE_ROOTS", (td,)), \
                    mock.patch.object(hn, "shutil") as sh:
                sh.which.return_value = None
                found = hn._node_candidates()
        self.assertEqual([os.path.realpath(p) for p in found],
                         [os.path.realpath(str(node))])

    def test_candidates_cover_both_layouts(self):
        with tempfile.TemporaryDirectory() as td:
            for tail in ("nodejs_v22/target/bin", "nodejs_v26/bin"):
                d = Path(td) / tail
                d.mkdir(parents=True)
                f = d / "node"
                f.write_text("#!/bin/sh\n", encoding="utf-8")
                f.chmod(0o755)
            with mock.patch.object(hn, "_NODE_ROOTS", (td,)), \
                    mock.patch.object(hn, "shutil") as sh:
                sh.which.return_value = None
                found = hn._node_candidates()
        self.assertEqual(len(found), 2)

    def test_node_prefers_newest_at_least_min_over_path_old(self):
        ver = {"/usr/bin/node": "v18.20.4",
               "/vol3/@appcenter/nodejs_v24/bin/node": "v24.22.3"}
        with mock.patch.dict(hn._NODE_CACHE, {}, clear=True), \
                mock.patch.object(hn, "_node_candidates", return_value=list(ver)), \
                mock.patch.object(hn, "_binary_version",
                                  side_effect=lambda p, *a: ver[p]):
            os.environ.pop("HONGGUO_NODE", None)
            self.assertEqual(hn._node(),
                             "/vol3/@appcenter/nodejs_v24/bin/node")
            # 命中缓存后不再重新探测
            with mock.patch.object(hn, "_binary_version",
                                   side_effect=AssertionError("rescanned")):
                self.assertEqual(hn._node(),
                                 "/vol3/@appcenter/nodejs_v24/bin/node")

    def test_node_picks_highest_when_all_too_old(self):
        ver = {"/usr/bin/node": "v18.20.4", "/opt/node18b/bin/node": "v18.19.0"}
        with mock.patch.dict(hn._NODE_CACHE, {}, clear=True), \
                mock.patch.object(hn, "_node_candidates", return_value=list(ver)), \
                mock.patch.object(hn, "_binary_version",
                                  side_effect=lambda p, *a: ver[p]):
            os.environ.pop("HONGGUO_NODE", None)
            self.assertEqual(hn._node(), "/usr/bin/node")


if __name__ == "__main__":
    unittest.main()
