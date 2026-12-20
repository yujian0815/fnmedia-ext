#!/usr/bin/env python3
"""多多影视可选依赖（wasmtime）缺失时的降级契约（#153）。

解码器没装时 decode_url 必然失败：线路起播 302 到占位 master，播放器就着
占位分片无限循环 = 黑屏。因此必须：扇出里剔除、菜单里隐藏、日志点明原因。
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

try:
    import dduo  # noqa: E402
except ModuleNotFoundError:  # 公开构建剥离 dduo
    dduo = None
import providers  # noqa: E402
import store as storemod  # noqa: E402

_HAS_DDUO = dduo is not None
_HAS_DDUO_PROVIDER = hasattr(providers, "dduo_search_source")


@unittest.skipUnless(_HAS_DDUO, "DDUO 特性仅完整构建")
class DduoAvailableTests(unittest.TestCase):
    def test_missing_wasmtime_reports_unavailable(self):
        with patch.object(dduo, "_wt", None):
            self.assertFalse(dduo.available())

    def test_missing_wasm_file_reports_unavailable(self):
        with patch.object(dduo, "_wt", object()), \
             patch.object(dduo, "WASM_PATH", "/nonexistent/dduotv.wasm"):
            self.assertFalse(dduo.available())

    def test_ready_when_module_and_wasm_present(self):
        with tempfile.NamedTemporaryFile(suffix=".wasm") as fh, \
             patch.object(dduo, "_wt", object()), \
             patch.object(dduo, "WASM_PATH", fh.name):
            self.assertTrue(dduo.available())


class StoreLineSkipTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = storemod.Store(Path(self._tmp.name) / "titles.json")
        self.guid = "og"
        self.store._titles[self.guid] = {
            "guid": self.guid, "title": "火旺", "year": "2026",
            "lines": {
                "dduo::CO4K": [{"url": "tok", "direct": True, "xsrc": True,
                                "play_from": "CO4K"}],
                "custom_aaa::m3u8": [{"url": "https://a/x.m3u8",
                                      "direct": True}],
            },
        }

    def tearDown(self):
        storemod.LINE_SKIP_PREFIXES = ()
        self._tmp.cleanup()

    def _lines(self):
        return [x["line"] for x in self.store.target_lines(
            {"online_guid": self.guid, "index": 0})]

    def test_dduo_lines_hidden_when_prefix_registered(self):
        storemod.LINE_SKIP_PREFIXES = ("dduo::",)
        self.assertEqual(self._lines(), ["custom_aaa::m3u8"])

    def test_no_prefix_keeps_all_lines(self):
        storemod.LINE_SKIP_PREFIXES = ()
        self.assertIn("dduo::CO4K", self._lines())


@unittest.skipUnless(_HAS_DDUO and _HAS_DDUO_PROVIDER, "DDUO 特性仅完整构建")
class SearchSkipTests(unittest.IsolatedAsyncioTestCase):
    async def test_xsrc_sources_skipped_when_decoder_missing(self):
        src = {"id": "dduo", "enabled": True, "xsrc": True, "api": "https://x"}
        other = {"id": "custom_aaa", "enabled": True, "api": "https://y"}
        boom = AsyncMock(side_effect=AssertionError("dduo 不应被调用"))
        with patch.object(dduo, "available", return_value=False), \
             patch.object(providers, "dduo_search_source", boom), \
             patch.object(providers.features, "DDUO", True):
            await providers.search_all("火旺", [src, other], budget=1.0)
        boom.assert_not_awaited()


@unittest.skipUnless(_HAS_DDUO and _HAS_DDUO_PROVIDER, "DDUO 特性仅完整构建")
class AppAvailabilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as appmod  # noqa: F401  (导入即注册路由，与本用例无关)
        cls.appmod = sys.modules["app"]

    def tearDown(self):
        with patch.object(dduo, "available", return_value=True):
            self.appmod._apply_dduo_availability()

    def test_hides_dduo_lines_without_decoder(self):
        with patch.object(dduo, "available", return_value=False):
            self.assertFalse(self.appmod._apply_dduo_availability())
        self.assertEqual(storemod.LINE_SKIP_PREFIXES, ("dduo::",))

    def test_keeps_lines_with_decoder(self):
        with patch.object(dduo, "available", return_value=True):
            self.assertTrue(self.appmod._apply_dduo_availability())
        self.assertEqual(storemod.LINE_SKIP_PREFIXES, ())


if __name__ == "__main__":
    unittest.main()
