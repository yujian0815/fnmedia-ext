"""订阅导入 Guard 原生源：命中适配层且探测有内容才启用，其余仍只报告。"""
import asyncio
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "proxy"))

import config as configmod  # noqa: E402
import providers  # noqa: E402

_SOURCES = [
    {"id": "guard-native-dm84", "guard_api": "csp_Dm84", "guard_native": True},
    {"id": "guard-native-nmyswv", "guard_api": "csp_Nmyswv", "guard_native": True},
]


class _Cfg:
    def __init__(self, enabled):
        self.enabled = dict(enabled)
        self.calls = []

    def enable_guard_native(self, sid, ext="", pan_auth=""):
        self.calls.append((sid, ext, pan_auth))
        if sid not in self.enabled:
            return False, False
        already = self.enabled[sid]
        self.enabled[sid] = True
        return True, already


async def _home_ok(method, **kwargs):
    return {"class": [{"type_id": 1, "type_name": "电影"}], "list": []}


class GuardSubscriptionImportTests(unittest.TestCase):
    def setUp(self):
        self._src = mock.patch.object(providers, "DEFAULT_SOURCES", list(_SOURCES))
        self._src.start()
        self.addCleanup(self._src.stop)
        self._avail = mock.patch("guard_native_engine.available", return_value=True)
        self._avail.start()
        self.addCleanup(self._avail.stop)
        self._inv = mock.patch("guard_native_engine.invoke", side_effect=_home_ok)
        self._inv.start()
        self.addCleanup(self._inv.stop)

    def _run(self, sites, cfg):
        return asyncio.run(providers.guard_native_import_sites(sites, cfg))

    def test_supported_site_enabled_with_ext(self):
        cfg = _Cfg({"guard-native-dm84": False})
        report = self._run([{"key": "dm84", "name": "Dm84动漫", "api": "csp_Dm84",
                             "ext": "http://example.test/ext.json"}], cfg)
        self.assertFalse(report["skipped_runtime"])
        self.assertEqual(report["added"], 1)
        self.assertEqual(report["enabled_count"], 1)
        self.assertEqual(cfg.calls, [("guard-native-dm84", "http://example.test/ext.json", "")])
        self.assertTrue(report["items"][0]["enabled"])

    def test_already_enabled_counts_updated(self):
        cfg = _Cfg({"guard-native-dm84": True})
        report = self._run([{"key": "dm84", "api": "csp_Dm84"}], cfg)
        self.assertEqual(report["added"], 0)
        self.assertEqual(report["updated"], 1)

    def test_unsupported_api_report_only(self):
        cfg = _Cfg({"guard-native-dm84": False})
        report = self._run([{"key": "x", "name": "未知加固", "api": "csp_UnknownGuard"}], cfg)
        self.assertEqual(report["added"], 0)
        self.assertEqual(cfg.calls, [])
        self.assertEqual(report["items"][0]["reason"], "订阅未声明 Guard jar")

    def test_dict_ext_needs_login_skipped(self):
        cfg = _Cfg({"guard-native-dm84": False})
        report = self._run([{"key": "dm84", "api": "csp_Dm84",
                             "ext": {"token": "secret"}}], cfg)
        self.assertEqual(cfg.calls, [])
        self.assertTrue(report["items"][0]["reason"].startswith("需登录态外部配置"))

    def test_benign_dict_ext_serialized_and_passed(self):
        cfg = _Cfg({"guard-native-dm84": False})
        ext = {"siteUrl": "https://www.libvio.pw/", "Cloud-drive": "tvfan/Cloud-drive.txt"}
        report = self._run([{"key": "dm84", "api": "csp_Dm84", "ext": ext}], cfg)
        self.assertEqual(report["enabled_count"], 1)
        self.assertEqual(cfg.calls, [("guard-native-dm84",
                                     '{"siteUrl":"https://www.libvio.pw/","Cloud-drive":"tvfan/Cloud-drive.txt"}', "")])

    def test_pan_login_scrubs_old_cookie_from_ext(self):
        cfg = _Cfg({"guard-native-dm84": False})
        site = {"key": "quark", "name": "夸克分享", "api": "csp_Dm84",
                "ext": {"siteUrl": "https://pan.quark.cn", "cookie": "quark=OLD"}}
        with mock.patch.object(providers.panauth, "available", return_value=True), \
                mock.patch.object(providers.panauth, "provider_for", return_value="quark"):
            report = self._run([site], cfg)
        self.assertEqual(report["enabled_count"], 1)
        sid, ext, pan_auth = cfg.calls[0]
        self.assertNotIn("OLD", ext)
        self.assertEqual(json.loads(ext), {"siteUrl": "https://pan.quark.cn"})
        self.assertEqual(pan_auth, "quark")

    def test_pan_login_required_message_names_provider(self):
        cfg = _Cfg({"guard-native-dm84": False})
        site = {"key": "quark", "api": "csp_Dm84",
                "ext": {"cookie": "quark=OLD"}}
        with mock.patch.object(providers.panauth, "available", return_value=False), \
                mock.patch.object(providers.panauth, "provider_for", return_value="quark"):
            report = self._run([site], cfg)
        self.assertEqual(cfg.calls, [])
        self.assertIn("夸克", report["items"][0]["reason"])

    def test_guard_risky_rejects_credential_ext(self):
        import tvbox
        guard_is_risky = getattr(tvbox, "guard_is_risky")
        self.assertTrue(guard_is_risky({"api": "csp_X", "ext": {"cookie": "a=b"}}))
        self.assertFalse(guard_is_risky({"api": "csp_X", "ext": {"siteUrl": "https://x/"}}))

    def test_engine_missing_report_only(self):
        cfg = _Cfg({"guard-native-dm84": False})
        with mock.patch("guard_native_engine.available", return_value=False):
            report = self._run([{"key": "dm84", "api": "csp_Dm84"}], cfg)
        self.assertTrue(report["skipped_runtime"])
        self.assertEqual(cfg.calls, [])
        self.assertEqual(report["reason"], "Guard 原生引擎未安装")

    def test_probe_empty_not_enabled(self):
        cfg = _Cfg({"guard-native-dm84": False})

        async def _empty(method, **kwargs):
            return {"class": [], "list": []}

        with mock.patch("guard_native_engine.invoke", side_effect=_empty):
            report = self._run([{"key": "dm84", "api": "csp_Dm84"}], cfg)
        self.assertEqual(cfg.calls, [])
        self.assertEqual(report["items"][0]["reason"], "原生探测无内容")

    def test_probe_falls_back_to_category_when_home_empty(self):
        cfg = _Cfg({"guard-native-dm84": False})
        calls = []

        async def _empty_home(method, **kwargs):
            calls.append(method)
            if method == "home":
                return {"class": [], "list": []}
            return {"class": [{"type_id": 1, "type_name": "电影"}], "list": []}

        with mock.patch("guard_native_engine.invoke", side_effect=_empty_home):
            report = self._run([{"key": "dm84", "api": "csp_Dm84"}], cfg)
        self.assertEqual(calls, ["home", "category"])
        self.assertEqual(report["enabled_count"], 1)

    def test_search_only_site_enabled_by_search_fallback(self):
        cfg = _Cfg({"guard-native-dm84": False})
        calls = []

        async def _only_search(method, **kwargs):
            calls.append(method)
            if method == "search":
                return {"list": [{"vod_name": "庆余年"}]}
            return {"class": [], "list": []}

        with mock.patch("guard_native_engine.invoke", side_effect=_only_search):
            report = self._run([{"key": "dm84", "api": "csp_Dm84"}], cfg)
        self.assertEqual(calls, ["home", "category", "search"])
        self.assertEqual(report["enabled_count"], 1)

    def test_site_cap_zero_probes_every_site(self):
        cfg = _Cfg({"guard-native-dm84": True})
        sites = [{"key": f"dm84-{i}", "api": "csp_Dm84"} for i in range(3)]
        with mock.patch.dict(os.environ, {"FNM_GUARD_IMPORT_MAX": "0"}):
            report = self._run(sites, cfg)
        self.assertEqual(len(report["items"]), 3)
        self.assertTrue(all(item.get("reason") != "超出本次探测上限" for item in report["items"]))

    def test_probe_error_not_enabled(self):
        cfg = _Cfg({"guard-native-dm84": False})

        async def _boom(method, **kwargs):
            raise RuntimeError("upstream html")

        with mock.patch("guard_native_engine.invoke", side_effect=_boom):
            report = self._run([{"key": "dm84", "api": "csp_Dm84"}], cfg)
        self.assertEqual(cfg.calls, [])
        self.assertEqual(report["items"][0]["reason"], "原生探测无内容")


class EnableGuardNativeConfigTests(unittest.TestCase):
    def _instance(self, sources):
        cfg = object.__new__(configmod.Config)
        data = {"sources": sources}
        patch_get = mock.patch.object(configmod.Config, "get", return_value=data)
        patch_persist = mock.patch.object(configmod.Config, "_persist", lambda self, c: None)
        patch_get.start()
        patch_persist.start()
        self.addCleanup(patch_get.stop)
        self.addCleanup(patch_persist.stop)
        return cfg, data

    def test_enables_builtin_native_source_and_stores_ext(self):
        cfg, data = self._instance([
            {"id": "guard-native-dm84", "guard_native": True, "enabled": False}])
        ok, already = cfg.enable_guard_native("guard-native-dm84", ext="http://e/x")
        self.assertTrue(ok)
        self.assertFalse(already)
        self.assertTrue(data["sources"][0]["enabled"])
        self.assertEqual(data["sources"][0]["guard_ext"], "http://e/x")

    def test_rejects_non_native_and_missing(self):
        cfg, _data = self._instance([
            {"id": "guard-old", "guard": True, "enabled": False}])
        self.assertEqual(cfg.enable_guard_native("guard-old"), (False, False))
        self.assertEqual(cfg.enable_guard_native("nope"), (False, False))


class GuardLiveSearchSkipTests(unittest.TestCase):
    def test_live_source_skips_search_invoke(self):
        with mock.patch("guard_native_engine.invoke",
                        side_effect=AssertionError("live source must not invoke search")) as inv:
            rows = asyncio.run(providers.guard_native_search_source(
                None, {"guard_api": "csp_Doubao", "media_kind": "live"}, "直播"))
        self.assertEqual(rows, [])
        inv.assert_not_called()

    def test_vod_source_still_searches(self):
        async def _fake(method, **kwargs):
            return {"list": [{"vod_id": "1", "vod_name": "片名"}]}

        with mock.patch("guard_native_engine.invoke", side_effect=_fake) as inv:
            rows = asyncio.run(providers.guard_native_search_source(
                None, {"guard_api": "csp_Dm84", "id": "guard-native-dm84",
                       "name": "Dm84"}, "斗罗大陆"))
        self.assertTrue(inv.called)
        self.assertIsInstance(rows, list)


if __name__ == "__main__":
    unittest.main()
