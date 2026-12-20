"""海量四库支持 TVBox 源（csp / 心魔）——GitHub #141。

原建库只认苹果CMS接口，guard_native(csp) 与 xinmo 源无法贡献分类路由，
用户开了「海量四库」影视里也看不到。这里覆盖：分类表归一、分类页冷卡、
冷卡不被聚合库丢弃、首页头部补详情拿线路。
"""
from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import catalog


def _run(coro):
    # 门禁用 unittest 跑（无 pytest 提供的现行事件循环），统一用 asyncio.run。
    return asyncio.run(coro)


class _FakeResp:
    def __init__(self, data):
        self._data = data

    def json(self):
        return self._data


class TvboxClassTests(unittest.TestCase):
    def test_xinmo_classes_normalized(self):
        src = {"id": "x1", "name": "心魔站", "api": "xinmo://k1", "xinmo": True}
        home = {"class": [{"type_id": "1", "type_name": "电影"},
                          {"type_id": "2", "type_name": "电视剧"},
                          {"type_name": "无ID丢弃"}]}
        with patch.object(catalog.providers, "_xinmo_cfg",
                          return_value={"分类url": "https://a.test/"}), \
                patch("xinmo.home", return_value=home):
            got = _run(catalog._fetch_class_list(None, src))
        self.assertEqual([c["type_name"] for c in got], ["电影", "电视剧"])
        self.assertEqual(got[0]["type_id"], "1")
        self.assertEqual(got[0]["type_pid"], "0")

    @unittest.skipUnless(hasattr(catalog.providers, "_guard_native_call_kwargs"),
                         "GUARD 特性仅完整构建")
    def test_guard_classes_normalized(self):
        src = {"id": "g1", "api": "guard-native://guard-X",
               "guard_native": True, "guard_api": "csp_X"}
        home = {"class": [{"type_id": "mf", "type_name": "电影"},
                          {"typeId": "tv", "typeName": "剧集"}]}
        async def fake_invoke(method, **kw):
            self.assertEqual(method, "home")
            return home
        with patch.object(catalog.providers, "_guard_native_call_kwargs",
                          return_value={}), \
                patch("guard_native_engine.invoke", fake_invoke):
            got = _run(catalog._fetch_class_list(None, src))
        self.assertEqual({c["type_id"] for c in got}, {"mf", "tv"})


class TvboxPageTests(unittest.TestCase):
    def test_xinmo_page_rows_become_vods(self):
        src = {"id": "x1", "api": "xinmo://k1", "xinmo": True}
        rows = {"rows": [{"vod_id": "https://a.test/v/1.html",
                          "vod_name": "片子甲", "vod_pic": "https://p/1.jpg",
                          "vod_remarks": "更新至2集"}]}
        with patch.object(catalog.providers, "_xinmo_cfg",
                          return_value={"分类url": "https://a.test/"}), \
                patch("xinmo.probe_category", return_value=rows):
            vods, pc = _run(catalog._fetch_category_page(None, src, "1", 1))
        self.assertEqual(vods[0]["vod_name"], "片子甲")
        self.assertEqual(vods[0]["vod_id"], "https://a.test/v/1.html")
        self.assertEqual(pc, 2)

    @unittest.skipUnless(hasattr(catalog.providers, "_guard_native_call_kwargs"),
                         "GUARD 特性仅完整构建")
    def test_guard_page_and_failure_are_soft(self):
        src = {"id": "g1", "api": "guard-native://guard-X",
               "guard_native": True, "guard_api": "csp_X"}
        async def ok_invoke(method, **kw):
            return {"list": [{"vod_id": "60", "vod_name": "片子乙",
                              "vod_pic": "https://p/2.jpg"}],
                    "pagecount": 5}
        with patch.object(catalog.providers, "_guard_native_call_kwargs",
                          return_value={}), \
                patch("guard_native_engine.invoke", ok_invoke):
            vods, pc = _run(catalog._fetch_category_page(None, src, "1", 1))
        self.assertEqual(vods[0]["vod_name"], "片子乙")
        self.assertEqual(pc, 5)

        async def boom(method, **kw):
            raise RuntimeError("Spider returned empty content")
        with patch.object(catalog.providers, "_guard_native_call_kwargs",
                          return_value={}), \
                patch("guard_native_engine.invoke", boom):
            self.assertEqual(_run(catalog._fetch_category_page(None, src, "1", 1)),
                             ([], 0))


class TvboxBriefTests(unittest.TestCase):
    def setUp(self):
        self.cat = catalog.Catalog()

    def test_cold_card_kept_for_aggregate(self):
        src = {"id": "x1", "name": "心魔站", "api": "xinmo://k1", "xinmo": True}
        route = {"source_id": "x1", "type_id": "1", "type_name": "电影"}
        vods = [{"vod_id": "https://a.test/v/9.html", "vod_name": "冷卡片",
                 "vod_pic": "https://p/9.jpg"}]
        briefs = self.cat._briefs_from_vods(vods, src, route, catalog.AGG_SCOPE, "movie")
        self.assertEqual(len(briefs), 1)
        self.assertEqual(briefs[0]["title"], "冷卡片")
        self.assertEqual(briefs[0]["lines"], {})
        self.assertEqual(briefs[0]["catalog_source"], "x1")

    @unittest.skipUnless(hasattr(catalog.providers, "_guard_native_call_kwargs"),
                         "GUARD 特性仅完整构建")
    def test_guard_cold_card_has_no_placeholder_line(self):
        src = {"id": "g1", "name": "csp站", "api": "guard-native://guard-X",
               "guard_native": True, "guard_api": "csp_X"}
        route = {"source_id": "g1", "type_id": "mf", "type_name": "电影"}
        vods = [{"vod_id": "88", "vod_name": "加固冷卡", "vod_pic": ""}]
        briefs = self.cat._briefs_from_vods(vods, src, route, catalog.AGG_SCOPE, "movie")
        self.assertEqual(len(briefs), 1)
        self.assertEqual(briefs[0]["lines"], {})

    def test_cms_source_without_lines_still_dropped(self):
        src = {"id": "c1", "api": "https://a.test/api.php/provide/vod/"}
        route = {"source_id": "c1", "type_id": "1", "type_name": "电影"}
        vods = [{"vod_id": "1", "vod_name": "无线路CMS片", "vod_pic": ""}]
        briefs = self.cat._briefs_from_vods(vods, src, route, catalog.AGG_SCOPE, "movie")
        self.assertEqual(briefs, [])


class TvboxFillTests(unittest.TestCase):
    def test_xinmo_fill_merges_play_fields(self):
        src = {"id": "x1", "api": "xinmo://k1", "xinmo": True}
        vods = [{"vod_id": "https://a.test/v/1.html", "vod_name": "片子甲"},
                {"vod_id": "https://a.test/v/2.html", "vod_name": "片子乙"}]
        detail = {"vod_play_from": "线路1",
                  "vod_play_url": "第1集$https://cdn.test/1.m3u8"}
        with patch.object(catalog.providers, "_xinmo_cfg",
                          return_value={"分类url": "https://a.test/"}), \
                patch("xinmo.detail", return_value=detail):
            _run(catalog._tvbox_fill_details(src, vods, 4))
        self.assertEqual(vods[0]["vod_play_url"], detail["vod_play_url"])
        self.assertEqual(vods[0]["vod_play_from"], "线路1")

    @unittest.skipUnless(hasattr(catalog.providers, "_guard_native_call_kwargs"),
                         "GUARD 特性仅完整构建")
    def test_fill_skips_failures(self):
        src = {"id": "g1", "api": "guard-native://guard-X",
               "guard_native": True, "guard_api": "csp_X"}
        vods = [{"vod_id": "1"}, {"vod_id": "2"}]
        async def boom(method, **kw):
            raise RuntimeError("x")
        with patch.object(catalog.providers, "_guard_native_call_kwargs",
                          return_value={}), \
                patch("guard_native_engine.invoke", boom):
            _run(catalog._tvbox_fill_details(src, vods, 4))
        self.assertNotIn("vod_play_url", vods[0])


if __name__ == "__main__":
    unittest.main()
