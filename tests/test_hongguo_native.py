import os
import sys
import tempfile
import unittest
import importlib.util
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "proxy"))

import hongguo_native as hn  # noqa: E402

_HAS_HONGGUO_DEPLOY = importlib.util.find_spec("hongguo_deploy") is not None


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
                mock.patch.object(hn, "_binary_version", return_value=node_version), \
                mock.patch.object(hn, "_NODE_CACHE",
                                  {"path": "/usr/bin/node", "lib": "", "version": node_version, "error": ""}):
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
        self.assertIn(hn.RUNTIME_VERSION, pre["message"])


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

    @unittest.skipUnless(os.name == "posix", "systemd 单元仅 Linux")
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
        self.assertIn("HONGGUO_TC_WAIT_MS=45000", text)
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


@unittest.skipUnless(_HAS_HONGGUO_DEPLOY, "红果内核部署模块仅完整构建")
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


@unittest.skipUnless(_HAS_HONGGUO_DEPLOY, "红果内核部署模块仅完整构建")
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

    def test_node_with_missing_shared_library_falls_back_to_runnable(self):
        """#152：v26 缺 libatomic.so.1 起不来 → 换能跑的 v24，而不是写进单元后失败。"""
        broken = "/vol3/@appcenter/nodejs_v26/bin/node"
        good = "/vol3/@appcenter/nodejs_v24/bin/node"
        err = (f"{broken}: error while loading shared libraries: libatomic.so.1: "
               "cannot open shared object file: No such file or directory")

        def fake(binary, *args, env=None):
            return err if binary == broken else "v24.22.3"

        with mock.patch.dict(hn._NODE_CACHE, {}, clear=True), \
                mock.patch.object(hn, "_node_candidates",
                                  return_value=[broken, good]), \
                mock.patch.object(hn, "_lib_dirs", return_value=[]), \
                mock.patch.object(hn, "_binary_version", side_effect=fake):
            os.environ.pop("HONGGUO_NODE", None)
            self.assertEqual(hn._node(), good)
            self.assertEqual(hn._NODE_CACHE["version"], "v24.22.3")

    def test_node_needing_package_libs_gets_library_path(self):
        """包内 lib 目录能救的 node：选它，并把 LD_LIBRARY_PATH 写进 systemd 单元。"""
        node = "/vol3/@appcenter/nodejs_v26/bin/node"
        lib = "/vol3/@appcenter/nodejs_v26/lib"
        err = (f"{node}: error while loading shared libraries: libatomic.so.1: "
               "cannot open shared object file: No such file or directory")

        def fake(binary, *args, env=None):
            if env and env.get("LD_LIBRARY_PATH") == lib:
                return "v26.4.0"
            return err

        with mock.patch.dict(hn._NODE_CACHE, {}, clear=True), \
                mock.patch.object(hn, "_node_candidates", return_value=[node]), \
                mock.patch.object(hn, "_lib_dirs", return_value=[lib]), \
                mock.patch.object(hn, "_binary_version", side_effect=fake):
            os.environ.pop("HONGGUO_NODE", None)
            self.assertEqual(hn._node(), node)
            self.assertEqual(hn._NODE_CACHE["lib"], lib)
            self.assertEqual(hn._NODE_CACHE["version"], "v26.4.0")
            self.assertIn(f"Environment=LD_LIBRARY_PATH={lib}", hn._unit_text())

    def test_preflight_reports_unusable_node_detail(self):
        err = ("/usr/bin/node: error while loading shared libraries: "
               "libatomic.so.1: cannot open shared object file: No such file")
        with tempfile.TemporaryDirectory() as td:
            core = Path(td)
            (core / "server" / "src").mkdir(parents=True)
            (core / hn.ENTRY).write_text("// main", encoding="utf-8")
            (core / hn.COMPAT).write_text("// compat", encoding="utf-8")
            with mock.patch.object(hn, "CORE", core), \
                    mock.patch.object(hn, "_node", return_value=""), \
                    mock.patch.dict(hn._NODE_CACHE, {"error": err}, clear=True):
                res = hn.preflight()
        self.assertFalse(res["ok"])
        self.assertEqual(res["stage"], "node_unusable")
        self.assertIn("libatomic.so.1", res["message"])


class NativeRepairTests(unittest.TestCase):
    def _app(self, root: Path, *, version: str = "1.4.1", with_compat: bool = True) -> Path:
        app = root / "app"
        (app / "server" / "src").mkdir(parents=True)
        (app / "server" / "src" / "main.js").write_text("//entry\n", encoding="utf-8")
        if with_compat:
            (app / "server" / "src" / "compat.js").write_text("//compat\n", encoding="utf-8")
        (app / "package.json").write_text('{"version": "%s"}' % version, encoding="utf-8")
        return app

    def test_repair_reinstalls_when_installed_version_differs(self):
        with tempfile.TemporaryDirectory() as td:
            app = self._app(Path(td), version="1.4.1")
            with mock.patch.object(hn, "APP", app), \
                    mock.patch.object(hn, "preflight", return_value={"ok": True, "message": ""}), \
                    mock.patch.object(hn, "deploy") as deploy:
                hn.repair()
            deploy.assert_called_once_with()

    def test_repair_reinstalls_when_compat_missing(self):
        with tempfile.TemporaryDirectory() as td:
            app = self._app(Path(td), version=hn.RUNTIME_VERSION, with_compat=False)
            with mock.patch.object(hn, "APP", app), \
                    mock.patch.object(hn, "preflight", return_value={"ok": True, "message": ""}), \
                    mock.patch.object(hn, "deploy") as deploy:
                hn.repair()
            deploy.assert_called_once_with()

    def test_repair_only_restarts_when_version_matches(self):
        with tempfile.TemporaryDirectory() as td:
            app = self._app(Path(td), version=hn.RUNTIME_VERSION)
            restart = mock.Mock(stdout="active", stderr="", returncode=0)
            with mock.patch.object(hn, "APP", app), \
                    mock.patch.object(hn, "preflight", return_value={"ok": True, "message": ""}), \
                    mock.patch.object(hn, "_core_matches", return_value=True), \
                    mock.patch.object(hn, "deploy") as deploy, \
                    mock.patch.object(hn, "write_unit") as write_unit, \
                    mock.patch.object(hn, "_systemctl", return_value=restart) as systemctl, \
                    mock.patch.object(hn, "_wait_health"), \
                    mock.patch.object(hn, "status", return_value={"healthy": True}):
                res = hn.repair()
            self.assertTrue(res["healthy"])
            deploy.assert_not_called()
            write_unit.assert_called_once_with()
            self.assertEqual(systemctl.call_args.args, ("restart", hn.UNIT_NAME))

    def test_repair_reinstalls_when_bundled_core_changed(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            core = _make_core(root)
            app = root / "home" / "app"
            with mock.patch.object(hn, "CORE", core), \
                    mock.patch.object(hn, "HOME", root / "home"), \
                    mock.patch.object(hn, "APP", app), \
                    mock.patch.object(hn, "DATA", root / "home" / "data"), \
                    mock.patch.object(hn, "CACHE", root / "home" / "data" / "stream-cache"), \
                    mock.patch.object(hn, "DOWNLOAD", root / "home" / "data" / "download"):
                hn.install_runtime()
                (app / "package.json").write_text(
                    '{"version": "%s"}' % hn.RUNTIME_VERSION, encoding="utf-8")
                self.assertTrue(hn._core_matches())
                # 版本号没变，但内置内核文件已更新：修复必须重装而不是只重启。
                (core / "server" / "src" / "main.js").write_text("//changed\n", encoding="utf-8")
                with mock.patch.object(hn, "preflight", return_value={"ok": True, "message": ""}), \
                        mock.patch.object(hn, "deploy") as deploy:
                    hn.repair()
                deploy.assert_called_once_with()

    def test_auto_update_skips_when_native_not_installed(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(hn, "UNIT_PATH", Path(td) / "missing.service"), \
                    mock.patch.object(hn, "repair") as repair:
                res = hn.auto_update_if_installed()
            self.assertTrue(res["ok"])
            self.assertEqual(res["skipped"], "native_not_installed")
            repair.assert_not_called()

    def test_auto_update_repairs_when_native_installed(self):
        with tempfile.TemporaryDirectory() as td:
            unit = Path(td) / "hongguo-web.service"
            unit.write_text("[Unit]\n", encoding="utf-8")
            active = mock.Mock(stdout="active\n", stderr="", returncode=0)
            enabled = mock.Mock(stdout="enabled\n", stderr="", returncode=0)
            with mock.patch.object(hn, "UNIT_PATH", unit), \
                    mock.patch.object(hn, "RUNTIME_FILE", Path(td) / "runtime.txt"), \
                    mock.patch.object(hn, "_systemctl", side_effect=[active, enabled]) as systemctl, \
                    mock.patch.object(hn, "repair", return_value={"healthy": True}) as repair:
                res = hn.auto_update_if_installed()
            self.assertTrue(res["ok"])
            self.assertTrue(res["updated"])
            repair.assert_called_once_with()
            self.assertEqual([c.args[0] for c in systemctl.call_args_list],
                             ["is-active", "is-enabled"])

    def test_auto_update_skips_docker_mode(self):
        with tempfile.TemporaryDirectory() as td:
            unit = Path(td) / "hongguo-web.service"
            unit.write_text("[Unit]\n", encoding="utf-8")
            runtime = Path(td) / "runtime.txt"
            runtime.write_text("docker\n", encoding="utf-8")
            with mock.patch.object(hn, "UNIT_PATH", unit), \
                    mock.patch.object(hn, "RUNTIME_FILE", runtime), \
                    mock.patch.object(hn, "_systemctl") as systemctl, \
                    mock.patch.object(hn, "repair") as repair:
                res = hn.auto_update_if_installed()
            self.assertTrue(res["ok"])
            self.assertEqual(res["skipped"], "docker_mode")
            systemctl.assert_not_called()
            repair.assert_not_called()

    def test_auto_update_skips_inactive_disabled_unit(self):
        with tempfile.TemporaryDirectory() as td:
            unit = Path(td) / "hongguo-web.service"
            unit.write_text("[Unit]\n", encoding="utf-8")
            inactive = mock.Mock(stdout="inactive\n", stderr="", returncode=3)
            disabled = mock.Mock(stdout="disabled\n", stderr="", returncode=1)
            with mock.patch.object(hn, "UNIT_PATH", unit), \
                    mock.patch.object(hn, "RUNTIME_FILE", Path(td) / "runtime.txt"), \
                    mock.patch.object(hn, "_systemctl", side_effect=[inactive, disabled]), \
                    mock.patch.object(hn, "repair") as repair:
                res = hn.auto_update_if_installed()
            self.assertTrue(res["ok"])
            self.assertEqual(res["skipped"], "native_inactive")
            repair.assert_not_called()


if __name__ == "__main__":
    unittest.main()
