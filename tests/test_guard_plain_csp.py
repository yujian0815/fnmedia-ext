import asyncio
import json
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "proxy"))

import providers


class SubscriptionExtUrlTests(unittest.TestCase):
    def test_relative_json_path_is_resolved_against_subscription(self):
        got = providers._subscription_ext_url(
            "./XBPQ/熊猫影视.json", "https://host/sub/yw.json")
        self.assertEqual(got, "https://host/sub/XBPQ/熊猫影视.json")

    def test_bare_json_name_is_resolved(self):
        got = providers._subscription_ext_url(
            "XBPQ/6080.json", "https://host/sub/yw.json")
        self.assertEqual(got, "https://host/sub/XBPQ/6080.json")

    def test_inline_json_and_absolute_urls_are_left_alone(self):
        self.assertEqual(providers._subscription_ext_url('{"a":1}', "https://h/x.json"), "")
        self.assertEqual(providers._subscription_ext_url(
            "https://cdn/x.json", "https://h/x.json"), "")

    def test_non_http_base_is_ignored(self):
        self.assertEqual(providers._subscription_ext_url("./a.json", "sha256:abc"), "")


def _fake_engine(calls):
    module = types.ModuleType("guard_native_engine")

    def available():
        return True

    async def invoke(method, **kwargs):
        calls.append((method, kwargs))
        # plain 站点只认真实条目：静态 class 不算命中（XBPQ 这类安卓蜘蛛
        # 能返回 class/filters 但列表永远为空）。
        return {"class": [{"type_name": "电影", "type_id": "1"}],
                "list": [{"vod_id": "1", "vod_name": "测试"}]}

    module.available = available
    module.invoke = invoke
    return module


class _Cfg:
    def __init__(self, saved):
        self.saved = saved

    def all_sources(self):
        # 让 enabled 判定与真实配置一致：登记成功后新源已启用。
        return [{"id": "guard-plain-1", "enabled": True}]

    def upsert_guard_subscription(self, subscription, key, template, name, ext,
                                  searchable, jar="", pan_auth=""):
        self.saved.append({"key": key, "name": name, "template": template,
                           "ext": ext, "jar": jar, "searchable": searchable})
        return "guard-plain-1", False


@unittest.skipUnless(hasattr(providers, "guard_native_import_sites"),
                     "GUARD 特性仅完整构建")
class PlainCspImportTests(unittest.IsolatedAsyncioTestCase):
    async def test_plain_csp_site_registers_with_resolved_ext(self):
        calls, saved = [], []
        engine = _fake_engine(calls)

        async def install(url, require_guard_lib=True, **kwargs):
            return {"path": "/tmp/plain.jar", "url": url}

        installer = types.ModuleType("guard_native_installer")
        installer.install_subscription_jar = install
        installer.jar_has_guard_lib = lambda path: False
        installer.InstallError = RuntimeError

        async def fetch(url):
            self.assertEqual(url, "https://host/sub/XBPQ/x.json")
            return '{"站点":"x"}'

        site = {"key": "熊猫影视", "name": "🐼熊猫影视", "api": "csp_XBPQ",
                "jar": "https://host/sub/HeChengChaXiu.jar",
                "ext": "./XBPQ/x.json", "searchable": 1}
        modules = {"guard_native_engine": engine, "guard_native_installer": installer}
        with mock.patch.dict(sys.modules, modules), \
                mock.patch.object(providers, "_fetch_subscription_ext", fetch):
            report = await providers.guard_native_import_sites(
                [site], _Cfg(saved), subscription="https://host/sub/yw.json",
                deadline_seconds=20)

        self.assertEqual(report["enabled_count"], 1)
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["ext"], '{"站点":"x"}')
        self.assertEqual(saved[0]["template"].get("guard_plain"), True)
        self.assertEqual(saved[0]["template"].get("guard_api"), "csp_XBPQ")
        self.assertEqual(saved[0]["jar"], "/tmp/plain.jar")
        self.assertEqual(calls[0][1].get("ext"), '{"站点":"x"}')
        self.assertTrue(calls[0][1].get("plain"))


if __name__ == "__main__":
    unittest.main()
