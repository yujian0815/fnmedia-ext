"""分类页/目录卡没有封面时的兜底：本地渲染片名海报。

很多 TVBox / 心魔 / 订阅源条目没有 vod_pic，海量四库的「分类目录卡」在首次
访问时也还没有缓存海报。原来这些卡片 poster 为空，Web/App 海报墙会出现整块
空卡（用户反馈「影视分类里面的海报封面无法显示」）。这里把这些空封面统一回退
到插件本地渲染的片名海报（/v/api/ext/poster/title），由 Pillow 本地出图，
不依赖外网图床，也不触碰播放链路。
"""
from __future__ import annotations

import sys
import unittest
import urllib.parse
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import app as appmod
import inject


class TitlePosterPathTests(unittest.TestCase):
    def test_path_encodes_title_and_year(self):
        p = inject.title_poster_path("庆余年", "2019")
        self.assertTrue(p.startswith("/v/api/ext/poster/title?"))
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(p).query)
        self.assertEqual(q["t"], ["庆余年"])
        self.assertEqual(q["y"], ["2019"])

    def test_year_digits_only(self):
        p = inject.title_poster_path("狂飙", "2023年")
        self.assertEqual(urllib.parse.parse_qs(urllib.parse.urlsplit(p).query)["y"],
                         ["2023"])

    def test_blank_title_returns_empty(self):
        self.assertEqual(inject.title_poster_path("", "2020"), "")
        self.assertEqual(inject.title_poster_path("   ", ""), "")


def _no_douban():
    """豆瓣命中会让空封面换成豆瓣真海报，单测里固定成未命中以验证本地兜底。"""
    return patch("douban.lookup", return_value=None), \
        patch("douban.prefetch", return_value=None)


class BriefPosterFallbackTests(unittest.TestCase):
    def test_brief_without_poster_gets_title_poster(self):
        lk, pf = _no_douban()
        with lk, pf:
            row = inject.search_item({"guid": "g1", "title": "庆余年", "year": "2019"})
        self.assertTrue(row["poster"].startswith("/v/api/ext/poster/title?"))
        self.assertEqual(
            urllib.parse.parse_qs(urllib.parse.urlsplit(row["poster"]).query)["t"],
            ["庆余年"])

    def test_brief_without_poster_or_title_stays_empty(self):
        lk, pf = _no_douban()
        with lk, pf:
            row = inject.search_item({"guid": "g2", "title": ""})
        self.assertEqual(row["poster"], "")

    def test_http_poster_still_proxied_not_replaced(self):
        row = inject.search_item({"guid": "g3", "title": "狂飙",
                                  "poster": "https://pic.jijizyimg.com/a.jpg"})
        self.assertTrue(row["poster"].startswith("/v/api/v1/sys/img/online/"))


class FineCategoryCardPosterTests(unittest.TestCase):
    def test_empty_cache_falls_back_to_title_poster(self):
        fine = [{"key": "动作片", "title": "动作片", "cat": "movie"}]
        client = object()
        with patch.object(appmod.catalogmod.catalog, "fine_categories",
                          return_value=fine), \
                patch.object(appmod.catalog, "cached_page_briefs",
                             return_value=[]), \
                patch.object(appmod.catalogmod, "catalog_title",
                             return_value="🎞海量电影"), \
                patch.object(appmod.catalogmod, "catalog_mdb",
                             return_value="Movie"), \
                patch.object(appmod.clientmod, "normalize_cards",
                             side_effect=lambda rows, _c: rows):
            cards = appmod._fine_category_cards("movie", client)
        self.assertEqual(len(cards), 1)
        self.assertTrue(cards[0]["poster"].startswith("/v/api/ext/poster/title?"))
        self.assertEqual(cards[0]["guid"], "fnmedia-cat-lib:动作片")

    def test_cached_poster_kept(self):
        fine = [{"key": "动作片", "title": "动作片", "cat": "movie"}]
        client = object()
        with patch.object(appmod.catalogmod.catalog, "fine_categories",
                          return_value=fine), \
                patch.object(appmod.catalog, "cached_page_briefs",
                             return_value=[{"title": "动作片", "year": "",
                                            "poster": "https://pic.jijizyimg.com/a.jpg"}]), \
                patch.object(appmod.catalogmod, "catalog_title",
                             return_value="🎞海量电影"), \
                patch.object(appmod.catalogmod, "catalog_mdb",
                             return_value="Movie"), \
                patch.object(appmod.clientmod, "normalize_cards",
                             side_effect=lambda rows, _c: rows):
            cards = appmod._fine_category_cards("movie", client)
        self.assertTrue(cards[0]["poster"].startswith("/v/api/v1/sys/img/online/"))


if __name__ == "__main__":
    unittest.main()
