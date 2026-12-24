"""红果内核「检查上游更新」按钮的回归测试。

覆盖三件事：版本号比较、GitHub 结果归一（新版/持平/领先/不可解析）、
10 分钟缓存与 force 重查。全部走 mock，不联网。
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


def _release(tag: str, body: str = "notes") -> dict:
    return {
        "tag_name": tag,
        "published_at": "2026-12-09T06:04:40Z",
        "html_url": "https://github.com/sunnysky123/hongguo-web/releases/tag/%s" % tag,
        "body": body,
    }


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
    def setUp(self):
        hn._kernel_cache.update({"ts": 0.0, "data": None})
        self.addCleanup(hn._kernel_cache.update, {"ts": 0.0, "data": None})

    def _status(self, payload, error="", local="1.4.1", bundled=None, fetch=None):
        fetcher = fetch or mock.Mock(return_value=(payload, "direct", error))
        with mock.patch.object(hn, "RUNTIME_VERSION", bundled or local), \
                mock.patch.object(hn, "installed_version", return_value=local), \
                mock.patch.object(hn, "_fetch_latest_release", fetcher):
            data = hn.kernel_status()
        return data, fetcher

    def test_newer_upstream_marks_update_available(self):
        data, _ = self._status(_release("v1.4.2"))
        self.assertTrue(data["ok"])
        self.assertTrue(data["update_available"])
        self.assertEqual(data["status"], "new")
        self.assertEqual(data["latest"], "1.4.2")
        self.assertIn("1.4.2", data["message"])
        self.assertEqual(data["html_url"],
                         "https://github.com/sunnysky123/hongguo-web/releases/tag/v1.4.2")
        self.assertEqual(data["published_at"], "2026-12-09 06:04:40")

    def test_same_version_is_not_an_update(self):
        data, _ = self._status(_release("v1.4.1"))
        self.assertEqual(data["status"], "same")
        self.assertFalse(data["update_available"])
        self.assertIn("已是最新", data["message"])

    def test_local_ahead_of_upstream(self):
        data, _ = self._status(_release("v1.3.9"))
        self.assertEqual(data["status"], "ahead")
        self.assertFalse(data["update_available"])
        self.assertIn("还新", data["message"])

    def test_unparseable_tag_is_unknown_but_ok(self):
        data, _ = self._status(_release("nightly"))
        self.assertEqual(data["status"], "unknown")
        self.assertFalse(data["update_available"])
        self.assertTrue(data["ok"])

    def test_network_failure_is_reported_and_not_cached(self):
        data, fetcher = self._status(None, error="ConnectError: boom")
        self.assertFalse(data["ok"])
        self.assertEqual(data["status"], "unknown")
        self.assertIn("ConnectError", data["message"])
        self.assertIsNone(hn._kernel_cache["data"])
        # 失败不写缓存：下一次点击必须真的再去查（要在同一个 patch 内，
        # 否则第二次会走真实网络）
        with mock.patch.object(hn, "_fetch_latest_release", fetcher):
            hn.kernel_status()
        self.assertEqual(fetcher.call_count, 2)

    def test_notes_trimmed(self):
        data, _ = self._status(_release("v1.4.2", body="x" * 5000))
        self.assertLessEqual(len(data["notes"]), 600)

    def test_bundled_newer_than_installed_recommends_one_click_repair(self):
        data, _ = self._status(_release("v1.4.2"), local="1.4.1", bundled="1.4.2")
        self.assertTrue(data["update_available"])
        self.assertEqual(data["bundled"], "1.4.2")
        self.assertIn("一键修复", data["message"])
        self.assertIn("不要手动替换插件文件", data["message"])

    def test_upstream_newer_than_bundled_tells_user_to_upgrade_plugin(self):
        data, _ = self._status(_release("v1.4.3"), local="1.4.2", bundled="1.4.2")
        self.assertTrue(data["update_available"])
        self.assertIn("等待插件发布新版", data["message"])
        self.assertIn("不要手动替换插件文件", data["message"])
        self.assertIn("手动替换会被一键修复覆盖", data["message"])
        self.assertNotIn("docs/HONGGUO_CORE.md", data["message"])

    def test_cache_short_circuits_within_ttl(self):
        fetcher = mock.Mock(return_value=(_release("v1.4.1"), "direct", ""))
        self._status(None, fetch=fetcher)
        with mock.patch.object(hn, "_fetch_latest_release", fetcher):
            again = hn.kernel_status()
        self.assertEqual(fetcher.call_count, 1)
        self.assertTrue(again["cached"])

    def test_force_bypasses_cache(self):
        fetcher = mock.Mock(return_value=(_release("v1.4.1"), "direct", ""))
        self._status(None, fetch=fetcher)
        with mock.patch.object(hn, "_fetch_latest_release", fetcher):
            hn.kernel_status(force=True)
        self.assertEqual(fetcher.call_count, 2)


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
        # 走独占单线程池，避免慢 GitHub 占住 netutil 的取源小池
        self.assertIn("functools.partial(_hn.kernel_status, force=force)", src)
        self.assertIn("hg-kernel-check", src)

    @unittest.skipUnless(_HAS_HONGGUO_DEPLOY, "红果内核按钮仅完整构建")
    def test_admin_ui_has_button_and_handler(self):
        src = (ROOT / "proxy" / "admin_ui.py").read_text(encoding="utf-8")
        for needle in ("检查内核更新", "checkHongguoKernel", "hgKernelLatest",
                       "hgKernelChecked", "/v/api/ext/hongguo/kernel?refresh=1"):
            self.assertIn(needle, src)
        # 只保留按钮：不再有外链（打开发行页 / 订阅 RSS），也不渲染更新内容
        for gone in ("打开发行页", "订阅 RSS", "releases.atom", "hgKernelNotes"):
            self.assertNotIn(gone, src)


if __name__ == "__main__":
    unittest.main()
