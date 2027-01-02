"""TV 搜索在线结果保持原生可播卡（#187 回归）。

1.4.78 起搜索默认走 search_line_wall，把在线结果转成 Directory；
TV 搜索页只渲染原生 Movie/TV 卡，导致在线结果被忽略、只剩官方本地库。
Web/iOS/Android 的线路墙行为必须保持不变。
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from starlette.requests import Request

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import app as appmod  # noqa: E402

TV_UA = "1.4.2 (com.trim.tv; build:14209; Android 35) okHttp/4.9.0"
WEB_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0 Safari/537.36"


def _brief(guid: str = "g1", title: str = "庆余年", year: str = "2024") -> dict:
    return {
        "guid": guid, "online_id": "src:" + guid, "title": title,
        "year": year, "type_name": "电视剧",
        "poster": "https://img.example/p.jpg", "overview": "",
        "remarks": "全46集",
        "lines": {"cms::line0": [{
            "title": "正片", "url": "https://cdn.example/a.m3u8", "direct": True}]},
        "catalog_cat": "国产剧", "catalog_scope": "__agg__",
        "catalog_source": "custom_test",
    }


class _FakeConfig:
    def __init__(self, cfg=None):
        self._cfg = {"search_line_wall": True, "online_first": True,
                     "max_per_keyword": 12}
        self._cfg.update(cfg or {})

    def peek(self):
        return self._cfg

    def get(self):
        return dict(self._cfg)


def _request(ua: str = TV_UA, q: str = "测试片", headers=None) -> Request:
    hdrs = [(b"user-agent", ua.encode())] if ua else []
    hdrs.extend(headers or [])
    return Request({
        "type": "http", "method": "GET",
        "path": "/v/api/v1/search/list",
        "query_string": ("q=" + q).encode(),
        "headers": hdrs, "app": appmod.app,
    })


class TvClientDetectionTests(unittest.TestCase):
    def test_ua_gap_falls_back_to_client_hint_headers(self):
        for name, value in (("x-trim-client", b"tv"),
                            ("x-access-source", b"tv")):
            profile = appmod._client_of(_request(
                "MoviePilot/3.2.1", headers=[(name.encode(), value)]))
            self.assertTrue(profile.is_tv, name)
            self.assertTrue(profile.strict_card, name)

    def test_android_flutter_ua_with_tv_hint_is_tv(self):
        # 新版 FnTV/Android TV 可能沿用 com.trim.media 或 Dart Flutter UA，
        # 仅靠 fnOS 网关的 X-Trim-Client/X-Access-Source 才能识别为 TV。
        for ua in ("1.13.2 (com.trim.media; build:1132012; Android 17) okHttp/4.9.0",
                   "Dart/3.11 (dart:io)"):
            for name, value in (("x-trim-client", b"tv"),
                                ("x-access-source", b"android_tv")):
                profile = appmod._client_of(_request(
                    ua, headers=[(name.encode(), value)]))
                self.assertTrue(profile.is_tv, (ua, name))
                self.assertTrue(profile.strict_card, (ua, name))

    def test_hint_does_not_override_known_web_ua(self):
        profile = appmod._client_of(_request(
            WEB_UA, headers=[(b"x-trim-client", b"tv")]))
        self.assertFalse(profile.is_tv)
        self.assertTrue(profile.is_web)


class SearchCardFormTests(unittest.TestCase):
    def test_native_flag_skips_line_wall_even_when_default_on(self):
        brief = _brief()
        with patch.object(appmod, "config", _FakeConfig()):
            wall = appmod._search_result_card(dict(brief))
            native = appmod._search_result_card(dict(brief), native=True)
        self.assertEqual(wall["type"], "Directory")
        self.assertTrue(wall["guid"].startswith("fnmedia-line-folder:"))
        self.assertEqual(wall["can_play"], 0)
        self.assertEqual(native["type"], "TV")
        self.assertEqual(native["guid"], "g1")
        self.assertEqual(native["can_play"], 1)
        self.assertEqual(native["play_item_guid"], "g1")


class OnlineSearchNativeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        appmod._search_cache.clear()
        appmod._SEARCH_STABLE.clear()
        self.brief = _brief()
        result = appmod.SearchResult({
            "items": [self.brief], "complete": True, "partial": False,
            "final": True, "cache_control": "no-store", "refetch": False,
            "completed_sources": [], "pending_sources": [], "pending_count": 0,
            "failed_sources": {},
        })

        async def fake_aggregate(*_a, **_kw):
            return result

        self._patches = [patch.object(appmod, "config", _FakeConfig()),
                         patch.object(appmod, "_aggregate_briefs", fake_aggregate)]
        for p in self._patches:
            p.start()

    async def asyncTearDown(self):
        for p in self._patches:
            p.stop()
        appmod._search_cache.clear()
        appmod._SEARCH_STABLE.clear()

    async def test_native_and_wall_cards_have_separate_cache_entries(self):
        wall = await appmod.online_search("庆余年", None, fast_only=True)
        native = await appmod.online_search("庆余年", None, fast_only=True,
                                            native_cards=True)
        self.assertEqual(wall["items"][0]["type"], "Directory")
        self.assertEqual(native["items"][0]["type"], "TV")
        self.assertEqual(native["items"][0]["guid"], "g1")
        self.assertEqual(len(appmod._search_cache), 2)


class SearchListTvWiringTests(unittest.IsolatedAsyncioTestCase):
    async def _call(self, ua: str):
        captured = []

        async def fake_online(q, client, fast_only=False, native_cards=False):
            captured.append(bool(native_cards))
            card = appmod._search_result_card(
                _brief(), native=bool(native_cards))
            return appmod.SearchResult({
                "items": [card], "complete": True, "partial": False,
                "final": True, "cache_control": "no-store", "search_id": "sid",
            })

        async def fake_local(_request):
            return appmod.Response(
                content=json.dumps({"code": 0, "msg": "", "data": [
                    {"guid": "local-1", "title": "本地片", "type": "Movie"}]}),
                media_type="application/json")

        with patch.object(appmod, "config", _FakeConfig()), \
                patch.object(appmod, "online_search", new=fake_online), \
                patch.object(appmod, "forward_upstream", new=fake_local), \
                patch.object(appmod.vlibs, "account_online_allowed",
                             lambda _v: True), \
                patch.object(appmod, "_poster_warm_kick", lambda *a, **k: None):
            response = await appmod.search_list(_request(ua))
        return json.loads(response.body), captured

    async def test_tv_gets_native_playable_card_and_no_meta(self):
        payload, captured = await self._call(TV_UA)
        self.assertEqual(captured, [True])
        card = payload["data"][0]
        self.assertEqual(card["type"], "TV")
        self.assertEqual(card["guid"], "g1")
        self.assertEqual(card["can_play"], 1)
        self.assertEqual(card["play_item_guid"], "g1")
        self.assertEqual(card["status"], "1")
        self.assertEqual(card["release_date"], "2024-01-01")
        self.assertNotIn("fnmedia_search", payload)
        self.assertEqual(payload["data"][1]["guid"], "local-1")

    async def test_web_keeps_directory_line_wall(self):
        payload, captured = await self._call(WEB_UA)
        self.assertEqual(captured, [False])
        card = payload["data"][0]
        self.assertEqual(card["type"], "Directory")
        self.assertTrue(card["guid"].startswith("fnmedia-line-folder:"))


if __name__ == "__main__":
    unittest.main()
