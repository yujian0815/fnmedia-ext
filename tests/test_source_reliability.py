"""XML 接口保留、探活回退与小众源健康判定。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import cmscompat
import providers
import tvbox


class SourceReliabilityTests(unittest.IsolatedAsyncioTestCase):
    def test_explicit_xml_api_is_not_rewritten_to_json(self):
        status, normalized = tvbox.classify_site({
            "name": "XML源", "type": 1,
            "api": "https://example.com/provide/vod/at/xml?token=abc"})
        self.assertEqual(status, "add_xml")
        self.assertEqual(normalized["api"],
                         "https://example.com/provide/vod/at/xml?token=abc")

    async def test_probe_list_fallback_parses_xml(self):
        xml = """<?xml version='1.0' encoding='utf-8'?><rss><list><video>
          <id>1</id><name>测试影片</name><type>电影</type><year>2026</year>
          <play_url>https://cdn.test/v.m3u8</play_url></video></list></rss>"""
        detail = type("Resp", (), {"text": "<rss></rss>", "status_code": 200})()
        listing = type("Resp", (), {"text": xml, "status_code": 200})()
        client = AsyncMock()
        client.get.side_effect = [detail, listing]
        with patch.object(providers.netutil, "async_client") as factory:
            factory.return_value.__aenter__.return_value = client
            # 第一次 detail 无结果，第二次 ac=list 返回 XML 合法结构。
            detail.json = lambda: {"code": 1, "list": []}
            result = await providers.probe_source(
                "https://example.com/provide/vod/at/xml", keyword="不存在")
        self.assertTrue(result["ok"])
        self.assertEqual(result["count"], 0)
        self.assertIn("接口正常", result["error"])

    async def test_niche_valid_source_is_not_marked_dead(self):
        with patch.object(providers, "probe_source",
                          new=AsyncMock(return_value={
                              "ok": True, "status": 200, "elapsed_ms": 20,
                              "count": 0, "sample": "", "error": "接口正常（该词无结果）"})):
            result = await providers.probe_source_alive({"api": "https://cms.test"})
        self.assertIsNone(result["alive"])
        self.assertTrue(result["reachable"])


class CmsSubscriptionMisdetectionTests(unittest.IsolatedAsyncioTestCase):
    """issue #185：TVBox 订阅的 sites/lives 不能当 CMS 影片列表。"""

    def test_tvbox_sites_are_not_cms_rows(self):
        raw = {"spider": "http://x/spider.jar", "wallpaper": "http://x/bg.jpg",
               "sites": [
                   {"key": "db", "name": "豆瓣", "type": 3, "api": "csp_Douban"},
                   {"key": "cms", "name": "采集", "type": 1,
                    "api": "https://cms.example/api.php/provide/vod"},
               ]}
        self.assertTrue(cmscompat.looks_like_tvbox_config(raw))
        self.assertIsNone(cmscompat.norm_payload(raw))
        resp = type("Resp", (), {"json": lambda self: raw})()
        self.assertIsNone(providers._cms_response(resp))

    def test_tvbox_lives_are_not_cms_rows(self):
        raw = {"spider": "http://x/spider.jar",
               "lives": [{"name": "平台直播", "type": 0,
                          "url": "http://x/live.m3u8"}]}
        self.assertTrue(cmscompat.looks_like_tvbox_config(raw))
        self.assertIsNone(cmscompat.norm_payload(raw))

    def test_nested_cms_payload_still_normalizes(self):
        nested = {"code": 200, "data": {"items": [
            {"id": "18", "title": "测试", "play_url": "https://media.test/a.m3u8"}]}}
        self.assertFalse(cmscompat.looks_like_tvbox_config(nested))
        normalized = cmscompat.norm_payload(nested)
        self.assertEqual(normalized["list"][0]["vod_name"], "测试")

    async def test_probe_reports_tvbox_subscription_not_false_success(self):
        info = {"tvbox": True, "sites": 168, "lives": 20}
        with patch.object(providers, "cms_feed", new=AsyncMock(return_value=None)), \
                patch.object(providers, "_tvbox_config_info",
                             new=AsyncMock(return_value=info)):
            result = await providers.probe_source(
                "https://mpimg.cn/text.php?hash=aeada10283cf466c508e6b05b5a11719")
        self.assertFalse(result["ok"])
        self.assertEqual(result["count"], 0)
        self.assertIn("TVBox", result["error"])
        self.assertIn("168", result["error"])
        self.assertIn("订阅导入", result["error"])

    async def test_tvbox_config_info_preserves_original_query(self):
        raw = {"spider": "http://x/spider.jar", "sites": [
            {"key": "a", "name": "A", "type": 3, "api": "csp_A"},
            {"key": "b", "name": "B", "type": 1,
             "api": "https://x/api.php/provide/vod"}]}
        seen = {}

        async def fake_get(url, **kwargs):
            seen["url"] = str(url)
            seen.update(kwargs)
            return type("Resp", (), {"status_code": 200,
                                     "json": lambda self: raw})()

        client = AsyncMock()
        client.get.side_effect = fake_get
        with patch.object(providers.netutil, "async_client") as factory:
            factory.return_value.__aenter__.return_value = client
            info = await providers._tvbox_config_info(
                "https://mpimg.cn/text.php?hash=aeada10283cf466c508e6b05b5a11719",
                timeout=1)
        self.assertEqual(seen["url"],
                         "https://mpimg.cn/text.php?hash=aeada10283cf466c508e6b05b5a11719")
        self.assertNotIn("params", seen)
        self.assertEqual(info, {"tvbox": True, "sites": 2, "lives": 0})


if __name__ == "__main__":
    unittest.main()
