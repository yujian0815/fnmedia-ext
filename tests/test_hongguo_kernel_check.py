"""红果内核兼容检查的回归测试。

覆盖四件事：版本号比较、本地安装版本 vs 插件内置兼容版本的比对
（一致/过旧/缺兼容后缀/高于内置/不可解析）、检查过程不联网且不返回
上游字段，以及管理页不再展示「上游最新」版本。
"""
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


class KernelVersionTupleTests(unittest.TestCase):
    def test_parses_prefixed_and_bare(self):
        self.assertEqual(hn._version_tuple("v1.4.1"), (1, 4, 1))
        self.assertEqual(hn._version_tuple("1.4.10"), (1, 4, 10))
        self.assertEqual(hn._version_tuple("  v2.0 "), (2, 0))

    def test_unparseable_is_empty(self):
        self.assertEqual(hn._version_tuple(""), ())
        self.assertEqual(hn._version_tuple("nightly"), ())

    def test_ordering_differs_by_numeric_not_string(self):
        self.assertGreater(hn._version_tuple("1.4.10"), hn._version_tuple("1.4.9"))


class KernelStatusTests(unittest.TestCase):
    def _status(self, local, bundled=None, force=False):
        bundled = bundled or hn.RUNTIME_VERSION
        with mock.patch.object(hn, "RUNTIME_VERSION", bundled), \
                mock.patch.object(hn, "installed_version", return_value=local):
            return hn.kernel_status(force=force)

    def test_matching_bundled_is_current_and_has_no_upstream_fields(self):
        data = self._status(hn.RUNTIME_VERSION)
        self.assertTrue(data["ok"])
        self.assertEqual(data["status"], "same")
        self.assertFalse(data["update_available"])
        self.assertEqual(data["local"], hn.RUNTIME_VERSION)
        self.assertEqual(data["bundled"], hn.RUNTIME_VERSION)
        self.assertIn("已是最新兼容内核", data["message"])
        self.assertIn("插件版本", data["message"])
        self.assertNotIn("上游", data["message"])
        for gone in ("latest", "published_at", "notes", "html_url", "atom",
                     "endpoint", "cached", "repo"):
            self.assertNotIn(gone, data)

    def test_installed_older_recommends_one_click_repair(self):
        data = self._status("1.4.1", "1.4.2+fnmedia.2")
        self.assertTrue(data["ok"])
        self.assertEqual(data["status"], "update")
        self.assertTrue(data["update_available"])
        self.assertEqual(data["bundled"], "1.4.2+fnmedia.2")
        self.assertIn("1.4.2+fnmedia.2", data["message"])
        self.assertIn("一键修复", data["message"])
        self.assertIn("不要手动替换插件文件", data["message"])

    def test_same_base_without_compat_suffix_is_mismatch(self):
        data = self._status("1.4.2", "1.4.2+fnmedia.2")
        self.assertEqual(data["status"], "mismatch")
        self.assertTrue(data["update_available"])
        self.assertIn("不一致", data["message"])
        self.assertIn("兼容补丁", data["message"])
        self.assertIn("一键修复", data["message"])

    def test_local_newer_than_bundled_recommends_restore(self):
        data = self._status("1.5.0", "1.4.2+fnmedia.2")
        self.assertEqual(data["status"], "ahead")
        self.assertTrue(data["update_available"])
        self.assertIn("高于", data["message"])
        self.assertIn("一键修复", data["message"])

    def test_unparseable_local_is_mismatch_but_ok(self):
        data = self._status("nightly", "1.4.2+fnmedia.2")
        self.assertTrue(data["ok"])
        self.assertEqual(data["status"], "mismatch")
        self.assertTrue(data["update_available"])
        self.assertIn("不一致", data["message"])

    def test_local_only_check_never_calls_network(self):
        with mock.patch.object(hn, "RUNTIME_VERSION", hn.RUNTIME_VERSION), \
                mock.patch.object(hn, "installed_version", return_value=hn.RUNTIME_VERSION), \
                mock.patch.object(hn.httpx, "get",
                                  side_effect=AssertionError("内核检查不应联网")):
            first = hn.kernel_status()
            second = hn.kernel_status(force=True)
        self.assertTrue(first["ok"])
        self.assertTrue(second["ok"])
        self.assertEqual(first["status"], "same")
        self.assertEqual(second["status"], "same")
        self.assertFalse(hasattr(hn, "_fetch_latest_release"))
        self.assertFalse(hasattr(hn, "_kernel_cache"))
        self.assertFalse(hasattr(hn, "KERNEL_API"))


class KernelSurfaceTests(unittest.TestCase):
    def test_installed_version_reads_app_package_and_falls_back(self):
        with tempfile.TemporaryDirectory() as td:
            app = Path(td)
            (app / "package.json").write_text('{"version": "1.4.2"}', encoding="utf-8")
            with mock.patch.object(hn, "APP", app):
                self.assertEqual(hn.installed_version(), "1.4.2")
            with mock.patch.object(hn, "APP", Path(td) / "missing"):
                self.assertEqual(hn.installed_version(), hn.RUNTIME_VERSION)

    @unittest.skipUnless(_HAS_HONGGUO_DEPLOY, "红果内核路由仅完整构建")
    def test_route_registered(self):
        src = (ROOT / "proxy" / "app.py").read_text(encoding="utf-8")
        self.assertIn('/v/api/ext/hongguo/kernel"', src)
        self.assertIn("functools.partial(_hn.kernel_status, force=force)", src)
        self.assertIn("hg-kernel-check", src)
        self.assertIn("不查询上游", src)

    @unittest.skipUnless(_HAS_HONGGUO_DEPLOY, "红果内核按钮仅完整构建")
    def test_admin_ui_has_button_and_handler(self):
        src = (ROOT / "proxy" / "admin_ui.py").read_text(encoding="utf-8")
        for needle in ("检查内核状态", "checkHongguoKernel", "hgKernelBundled",
                       "hgKernelChecked", "/v/api/ext/hongguo/kernel?refresh=1"):
            self.assertIn(needle, src)
        # 只做本地兼容性核对：不显示上游版本，也不再有外链/上游 release 内容
        for gone in ("检查内核更新", "上游最新", "上游有新版", "hgKernelLatest",
                     "查询 GitHub 发行页", "打开发行页", "订阅 RSS",
                     "releases.atom", "hgKernelNotes"):
            self.assertNotIn(gone, src)


if __name__ == "__main__":
    unittest.main()
