"""TV 端首字母搜索：短字母查询按片名拼音首字母匹配在线片库缓存并返回卡片。"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from starlette.requests import Request

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import app as appmod  # noqa: E402
import pinyin_initials  # noqa: E402

TV_UA = "1.4.2 (com.trim.tv; build:14209; Android 35) okHttp/4.9.0"
WEB_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0 Safari/537.36"


def _request(q: str, ua: str = TV_UA) -> Request:
    return Request({
        "type": "http", "method": "GET",
        "path": "/v/api/v1/search/list",
        "query_string": ("q=" + q).encode(),
        "headers": [(b"user-agent", ua.encode())],
        "app": appmod.app,
    })


def _brief(guid: str, title: str, year: str = "2026",
           lines: dict | None = None) -> dict:
    return {
        "guid": guid, "online_id": "src:" + guid, "title": title,
        "year": year, "type_name": "电影",
        "poster": "https://img.example/p.jpg", "overview": "",
        "remarks": "正片",
        "lines": lines or {"src": [{"title": "正片",
                                      "url": "https://cdn.example/a.m3u8",
                                      "direct": True}]},
        "catalog_cat": "动作片", "catalog_scope": "__agg__",
        "catalog_source": "custom_test",
    }


class PinyinInitialsTests(unittest.TestCase):
    def test_common_title_initials(self):
        self.assertEqual(pinyin_initials.initials("复仇者联盟5：毁灭之日"),
                         "fczlmhmzr")
        self.assertEqual(pinyin_initials.initials("非常治疗师"), "fczls")
        self.assertEqual(pinyin_initials.initials("庆余年"), "qyn")
        self.assertEqual(pinyin_initials.initials(""), "")

    def test_tv_keyword_detection(self):
        tv = appmod.clientmod.parse_user_agent(TV_UA)
        web = appmod.clientmod.parse_user_agent(WEB_UA)
        self.assertEqual(appmod._tv_initial_keyword("FCZ", tv), "fcz")
        self.assertEqual(appmod._tv_initial_keyword("fcz", tv), "fcz")
        self.assertEqual(appmod._tv_initial_keyword("F", tv), "")
        self.assertEqual(appmod._tv_initial_keyword("复仇者", tv), "")
        self.assertEqual(appmod._tv_initial_keyword("FCZ", web), "")
        self.assertFalse(appmod._should_online("FCZ"))


class CatalogInitialsTests(unittest.TestCase):
    def setUp(self):
        self.rows = [
            _brief("g-fcz", "复仇者", "1996"),
            _brief("g-lm5", "复仇者联盟5", "2026"),
            _brief("g-zls", "非常治疗师", "2026"),
            _brief("g-qyn", "庆余年", "2019"),
        ]

    def test_search_by_initials_matches_and_orders(self):
        with patch.object(appmod.catalog, "_dense",
                          {"__agg__:动作片": self.rows}), \
                patch.object(appmod.catalog, "_page_cache", {}), \
                patch.object(appmod.catalog, "_standalone_cache", {}):
            got = appmod.catalog.search_by_initials("FCZ", 12)
        self.assertEqual([b["title"] for b in got],
                         ["复仇者", "非常治疗师", "复仇者联盟5"])

    def test_search_by_initials_requires_two_letters(self):
        self.assertEqual(appmod.catalog.search_by_initials("F", 12), [])
        self.assertEqual(appmod.catalog.search_by_initials("复仇", 12), [])


class TvInitialSearchEndpointTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.rows = [
            _brief("g-fcz", "复仇者", "1996"),
            _brief("g-lm5", "复仇者联盟5", "2026"),
            _brief("g-zls", "非常治疗师", "2026"),
        ]

    async def _call(self, q: str, ua: str = TV_UA, upstream=None):
        async def fake_local(_request):
            return appmod.Response(
                content=json.dumps(upstream or {"code": 0, "msg": "", "data": []}),
                media_type="application/json")
        async def fail_online(*_a, **_kw):
            raise AssertionError("首字母搜索不应触发原始在线扇出")
        with patch.object(appmod, "forward_upstream", new=fake_local), \
                patch.object(appmod, "_search_online_fast", new=fail_online), \
                patch.object(appmod.catalog, "_dense",
                              {"__agg__:动作片": self.rows}), \
                patch.object(appmod.catalog, "_page_cache", {}), \
                patch.object(appmod.catalog, "_standalone_cache", {}), \
                patch.object(appmod, "_poster_warm_kick", lambda *a, **k: None):
            response = await appmod.search_list(_request(q, ua))
        return json.loads(response.body)

    async def test_tv_fcz_returns_online_cards(self):
        payload = await self._call("FCZ")
        self.assertEqual(payload["code"], 0)
        titles = [row.get("title") for row in payload["data"]]
        self.assertEqual(len(titles), 3)
        self.assertTrue(any("复仇者联盟5" in t for t in titles))
        # TV 搜索必须回原生可播卡，不能转 Directory（#187：TV 搜索页
        # 会忽略 Directory，只剩本地结果）。
        self.assertTrue(all(row.get("type") in ("Movie", "TV")
                            for row in payload["data"]))
        self.assertFalse(any(str(row.get("guid", "")).startswith(
            "fnmedia-line-folder:") for row in payload["data"]))
        self.assertTrue(all(row.get("can_play") == 1
                            for row in payload["data"]))
        self.assertTrue(all(row.get("play_item_guid") == row.get("guid")
                            for row in payload["data"]))
        self.assertTrue(all(row.get("status") == "1" for row in payload["data"]))

    async def test_tv_fcz_masks_upstream_invalid_sign(self):
        payload = await self._call(
            "FCZ", upstream={"code": 5000, "msg": "invalid sign", "data": []})
        self.assertEqual(payload["code"], 0)
        self.assertEqual(len(payload["data"]), 3)

    async def test_non_tv_does_not_use_initials_expansion(self):
        with patch.object(appmod.catalog, "search_by_initials",
                          side_effect=AssertionError("非 TV 不应走首字母扩展")):
            payload = await self._call("FCZ", ua=WEB_UA)
        self.assertEqual(payload["data"], [])

    async def test_tv_single_letter_does_not_expand(self):
        with patch.object(appmod.catalog, "search_by_initials",
                          side_effect=AssertionError("单字母不应扩展")):
            payload = await self._call("F")
        self.assertEqual(payload["data"], [])


if __name__ == "__main__":
    unittest.main()
