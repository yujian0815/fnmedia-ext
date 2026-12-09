import io
import os
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "proxy"))

import hongguo_native as hn  # noqa: E402


def _make_asset(path: Path, *, malicious: bool = False) -> None:
    with tarfile.open(path, "w:gz") as tf:
        data = b"console.log('ok')\n"
        info = tarfile.TarInfo("server/index.mjs")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
        real = b"real"
        info = tarfile.TarInfo("server/real.txt")
        info.size = len(real)
        tf.addfile(info, io.BytesIO(real))
        link = tarfile.TarInfo("server/node_modules/link")
        link.type = tarfile.SYMTYPE
        link.linkname = "../real.txt"
        tf.addfile(link)
        if malicious:
            bad = tarfile.TarInfo("../escape.txt")
            bad.size = 1
            tf.addfile(bad, io.BytesIO(b"x"))


class NativePreflightTests(unittest.TestCase):
    def _preflight(self, versions: dict[str, str]):
        with tempfile.TemporaryDirectory() as td:
            asset = Path(td) / "runtime.tar.gz"
            asset.write_bytes(b"x")
            with mock.patch.object(hn, "ASSET", asset), \
                    mock.patch.object(hn, "_node", return_value="/usr/bin/node"), \
                    mock.patch.object(hn, "_python", return_value="/usr/bin/python3"), \
                    mock.patch.object(hn, "_ffmpeg", return_value=""), \
                    mock.patch.object(hn, "_binary_version", side_effect=lambda b, *a: versions.get(b, "")):
                return hn.preflight()

    def test_old_node_is_rejected(self):
        pre = self._preflight({"/usr/bin/node": "v22.12.0", "/usr/bin/python3": "Python 3.11.2"})
        self.assertFalse(pre["ok"])
        self.assertEqual(pre["stage"], "node_too_old")

    def test_ready_without_ffmpeg_warns_only(self):
        pre = self._preflight({"/usr/bin/node": "v24.22.3", "/usr/bin/python3": "Python 3.11.2"})
        self.assertTrue(pre["ok"])
        self.assertIn("ffmpeg", pre["warning"])

    def test_missing_asset_blocks_deploy(self):
        with mock.patch.object(hn, "ASSET", Path("/nonexistent/runtime.tar.gz")):
            pre = hn.preflight()
        self.assertFalse(pre["ok"])
        self.assertEqual(pre["stage"], "asset_missing")


class NativeRuntimeTests(unittest.TestCase):
    def test_install_extracts_runtime_and_symlinks(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            asset = root / "runtime.tar.gz"
            _make_asset(asset)
            home = root / "home"
            with mock.patch.object(hn, "ASSET", asset), \
                    mock.patch.object(hn, "HOME", home), \
                    mock.patch.object(hn, "APP", home / "app"), \
                    mock.patch.object(hn, "DATA", home / "data"):
                hn.install_runtime()
                self.assertTrue((home / "app" / "server" / "index.mjs").is_file())
                self.assertEqual((home / "app" / "server" / "node_modules" / "link").read_text(), "real")
                self.assertTrue((home / "data" / "sdk-cache").is_dir())

    def test_install_rejects_path_traversal(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            asset = root / "runtime.tar.gz"
            _make_asset(asset, malicious=True)
            home = root / "home"
            with mock.patch.object(hn, "ASSET", asset), \
                    mock.patch.object(hn, "HOME", home), \
                    mock.patch.object(hn, "APP", home / "app"), \
                    mock.patch.object(hn, "DATA", home / "data"):
                with self.assertRaises(RuntimeError):
                    hn.install_runtime()

    def test_unit_has_native_exec_and_no_docker(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with mock.patch.object(hn, "APP", root / "app"), \
                    mock.patch.object(hn, "DATA", root / "data"), \
                    mock.patch.object(hn, "VENV", root / "venv"), \
                    mock.patch.object(hn, "_node", return_value="/usr/bin/node"), \
                    mock.patch.object(hn, "_ffmpeg", return_value="/usr/bin/ffmpeg"):
                text = hn._unit_text()
        self.assertIn("ExecStart=/usr/bin/node", text)
        self.assertIn("PORT=8787", text)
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
                                      return_value=(True, "HTTP 200", {"version": "0.14.33"})):
                status = hn.status()
        self.assertTrue(status["running"])
        self.assertTrue(status["healthy"])
        self.assertIn("0.14.33", status["status"])


class RuntimeModeTests(unittest.TestCase):
    def test_default_is_docker(self):
        import hongguo_deploy as hg
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.dict(os.environ, {}, clear=False), \
                mock.patch.object(hg, "RUNTIME_FILE", Path(td) / "hongguo-runtime.txt"):
            os.environ.pop("HONGGUO_RUNTIME", None)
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
        fake.RUNTIME_VERSION = "0.14.33"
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
        self.assertEqual(data["image"], "native:0.14.33")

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
    def test_copies_volume_once(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); src = root / "volume"; data = root / "native-data"
            src.mkdir(); (src / "config.json").write_text("{}")
            (src / "sources-state.json").write_text("{}")
            (src / "hongguo.db").write_bytes(b"db")
            (src / "sdk-cache").mkdir(); (src / "sdk-cache" / "lib.so").write_bytes(b"x")
            with mock.patch.object(hn, "DATA", data), \
                    mock.patch.object(hn, "_docker_data_dir", return_value=src):
                result = hn.migrate_docker_data()
            self.assertTrue(result["ok"])
            self.assertIn("sdk-cache/", result["copied"])
            self.assertEqual((data / "sources-state.json").read_text(), "{}")
            self.assertTrue((data / "sdk-cache" / "lib.so").is_file())
            with mock.patch.object(hn, "DATA", data), \
                    mock.patch.object(hn, "_docker_data_dir") as again:
                skipped = hn.migrate_docker_data()
            self.assertEqual(skipped["skipped"], "already_initialized")
            again.assert_not_called()

    def test_no_volume_is_not_an_error(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(hn, "DATA", Path(td) / "data"), \
                    mock.patch.object(hn, "_docker_data_dir", return_value=None):
                result = hn.migrate_docker_data()
            self.assertEqual(result["skipped"], "no_docker_volume")


if __name__ == "__main__":
    unittest.main()
