"""Engine-source health probes used by the unified engine page."""
from __future__ import annotations

import sys
import unittest
import importlib.util
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import app as appmod
import providers

_HAS_DRPY = importlib.util.find_spec("drpy") is not None
_HAS_GUARD = importlib.util.find_spec("guard_native_engine") is not None


class EngineHealthProbeTests(unittest.IsolatedAsyncioTestCase):
    @unittest.skipUnless(_HAS_DRPY, "DRPY 特性仅完整构建")
    async def test_drpy_probe_only_runs_the_requested_source(self):
        seen = {}

        def fake_probe(keyword, limit, keys):
            seen.update(keyword=keyword, limit=limit, keys=keys)
            return [{"key": "abc", "alive": True, "search_count": 3,
                     "home_classes": 0, "error": ""}]

        with patch("drpy.probe_remote_sources", side_effect=fake_probe):
            row = await appmod._probe_engine_source(
                {"id": "d1", "name": "DRPY", "drpy": True,
                 "api": "drpy://sub/abc.js", "enabled": True}, "测试")
        self.assertTrue(row["ok"])
        self.assertEqual(row["count"], 3)
        self.assertEqual(seen, {"keyword": "测试", "limit": 0, "keys": ["abc"]})

    @unittest.skipUnless(_HAS_GUARD, "GUARD 特性仅完整构建")
    async def test_guard_native_probe_uses_home_before_keyword(self):
        calls = []

        async def fake_invoke(action, **kwargs):
            calls.append(action)
            return {"list": [{"vod_id": "1", "vod_name": "测试影片"}]}

        with patch("guard_native_engine.invoke", side_effect=fake_invoke):
            row = await appmod._probe_engine_source(
                {"id": "g1", "guard_native": True, "guard_api": "csp_Test"})
        self.assertTrue(row["ok"])
        self.assertEqual(row["count"], 1)
        self.assertEqual(row["source"], "home")
        self.assertEqual(calls, ["home"])

    @unittest.skipUnless(_HAS_GUARD, "GUARD 特性仅完整构建")
    async def test_live_guard_probe_skips_empty_class_ids(self):
        calls = []

        async def fake_invoke(action, **kwargs):
            calls.append((action, kwargs.get("tid")))
            if action == "home":
                return {"list": [], "class": [{"type_id": ""}, {"type_id": "1"}]}
            return {"list": [{"vod_id": "1"}]}

        with patch("guard_native_engine.invoke", side_effect=fake_invoke):
            row = await appmod._probe_engine_source(
                {"id": "live1", "guard_native": True, "guard_api": "csp_Live",
                 "media_kind": "live", "guard_searchable": False})
        self.assertTrue(row["ok"])
        self.assertEqual(row["source"], "category")
        self.assertEqual(calls, [("home", None), ("category", "1")])

    @unittest.skipUnless(_HAS_GUARD, "GUARD 特性仅完整构建")
    async def test_guard_native_probe_reports_empty_keyword_as_failure(self):
        with patch("guard_native_engine.invoke", return_value={"list": []}):
            row = await appmod._probe_engine_source(
                {"id": "g1", "guard_native": True, "guard_api": "csp_Test"})
        self.assertFalse(row["ok"])
        self.assertIn("无结果", row["error"])

    async def test_t4_probe_uses_source_aware_probe(self):
        async def fake_probe(api, keyword="", timeout=0, source=None):
            return {"ok": True, "count": 2, "error": ""}

        with patch("providers.probe_source", side_effect=fake_probe):
            row = await appmod._probe_engine_source(
                {"id": "t1", "kind": "t4", "api": "http://t4/api"})
        self.assertTrue(row["ok"])
        self.assertEqual(row["count"], 2)

    async def test_pyspider_probe_uses_search_and_reports_keyword(self):
        source = {"id": "pyspider-sub-x", "name": "Python",
                  "pyspider": True, "enabled": True}
        with patch.object(providers, "pyspider_search_source",
                          new=AsyncMock(return_value=[object()])) as search:
            row = await appmod._probe_engine_source(source, "庆余年")
        self.assertTrue(row["ok"])
        self.assertEqual(row["count"], 1)
        self.assertEqual(row["keyword"], "庆余年")
        search.assert_awaited_once_with(None, source, "庆余年", _raise=True)

    async def test_pyspider_probe_reports_real_search_error(self):
        source = {"id": "pyspider-sub-x", "name": "Python",
                  "pyspider": True, "enabled": True}
        with patch.object(providers, "pyspider_search_source",
                          new=AsyncMock(side_effect=TimeoutError("脚本执行超时"))):
            row = await appmod._probe_engine_source(source, "哈利·波特")
        self.assertFalse(row["ok"])
        self.assertIn("搜索“哈利·波特”失败", row["error"])
        self.assertIn("脚本执行超时", row["error"])
        self.assertEqual(row["keyword"], "哈利·波特")


if __name__ == "__main__":
    unittest.main()
