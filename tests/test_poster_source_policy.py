"""海报图源策略：四库优先豆瓣封面、已知死图床直接降级（展示层，不碰播放）。"""
import base64
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "proxy"))

import inject  # noqa: E402

PREFIX = "/v/api/v1/sys/img/online/"


def _decode(path: str) -> str:
    glass = path
    if glass.startswith(PREFIX):
        glass = glass[len(PREFIX):]
    glass = glass.rsplit(".", 1)[0]
    glass += "=" * (-len(glass) % 4)
    return base64.urlsafe_b64decode(glass.encode()).decode()


def _lib_brief(**kw):
    b = {"guid": "g1", "title": "流浪地球", "year": "2019",
         "chart": {"cat": "movie"},
         "poster": "http://src.example/a.jpg"}
    b.update(kw)
    return b


class LibPosterTests(unittest.TestCase):
    def setUp(self):
        p = mock.patch("tmdb._lib_whitelist", return_value=["chart", "catalog"])
        p.start()
        self.addCleanup(p.stop)
        inject.set_host_dead_provider(None)

    def test_four_lib_prefers_douban_poster(self):
        b = _lib_brief()
        with mock.patch("douban.lookup", return_value={
                "poster": "https://img9.doubanio.com/view/photo/s_ratio_poster/x.jpg"}):
            path = inject._poster_for_brief(b)
        self.assertTrue(path.startswith(PREFIX))
        self.assertIn("doubanio.com", _decode(path))
        self.assertNotIn("src.example", _decode(path))

    def test_four_lib_miss_keeps_source_and_prefetches(self):
        b = _lib_brief()
        with mock.patch("douban.lookup", return_value=None) as look, \
                mock.patch("douban.prefetch") as pre:
            path = inject._poster_for_brief(b)
        self.assertIn("src.example", _decode(path))
        look.assert_called_once()
        pre.assert_called_once()

    def test_non_lib_brief_never_queries_douban(self):
        b = {"guid": "g2", "title": "某网剧", "year": "2025",
             "catalog_scope": "standalone:custom",
             "poster": "http://src.example/b.jpg"}
        with mock.patch("douban.lookup", side_effect=AssertionError("不应查豆瓣")), \
                mock.patch("douban.prefetch", side_effect=AssertionError("不应补抓")):
            path = inject._poster_for_brief(b)
        self.assertIn("src.example", _decode(path))

    def test_dead_host_falls_back_to_title_poster(self):
        b = _lib_brief(poster="http://dead.example/x.jpg")
        inject.set_host_dead_provider(lambda h: h == "dead.example")
        self.addCleanup(inject.set_host_dead_provider, None)
        with mock.patch("douban.lookup", return_value=None), \
                mock.patch("douban.prefetch"):
            path = inject._poster_for_brief(b)
        self.assertTrue(path.startswith("/v/api/ext/poster/title"))
        self.assertIn("%E6%B5%81%E6%B5%AA", path)   # 片名已编码进兜底海报

    def test_dead_provider_error_keeps_source(self):
        b = _lib_brief(poster="http://flaky.example/x.jpg")
        inject.set_host_dead_provider(mock.Mock(side_effect=RuntimeError("boom")))
        self.addCleanup(inject.set_host_dead_provider, None)
        with mock.patch("douban.lookup", return_value=None), \
                mock.patch("douban.prefetch"):
            path = inject._poster_for_brief(b)
        self.assertIn("flaky.example", _decode(path))

    def test_lib_poster_keeps_pan_badge(self):
        b = _lib_brief(**{"_pan": "夸克"})
        with mock.patch("douban.lookup", return_value={
                "poster": "https://img1.doubanio.com/p.jpg"}):
            path = inject._poster_for_brief(b)
        import json
        payload = json.loads(_decode(path))
        self.assertEqual(payload["p"], "夸克")
        self.assertIn("doubanio.com", payload["u"])


class ChartItemPosterTests(unittest.TestCase):
    def setUp(self):
        p = mock.patch("tmdb._lib_whitelist", return_value=["chart", "catalog"])
        p.start()
        self.addCleanup(p.stop)
        inject.set_host_dead_provider(None)

    def test_chart_item_prefers_douban_cover(self):
        item = {"guid": "c1", "title": "繁花", "year": "2023", "cat": "tv",
                "cover": "http://slow.example/f.jpg"}
        with mock.patch("douban.lookup", return_value={
                "poster": "https://img2.doubanio.com/view/photo/m_ratio_poster/p1.jpg"}):
            path = inject.poster_for_chart_item(item)
        self.assertTrue(path.startswith(PREFIX))
        self.assertIn("doubanio.com", _decode(path))


class CatalogWallPosterTests(unittest.IsolatedAsyncioTestCase):
    """媒体库封面墙（catalog 四库库卡 / mdb detail）必须走统一图源策略。"""

    def setUp(self):
        from starlette.requests import Request
        import app as appmod
        import catalog as catalogmod
        self.appmod = appmod
        self.catalogmod = catalogmod
        self.request = Request({"type": "http", "method": "GET", "path": "/",
                                "headers": [], "query_string": b""})
        p = mock.patch("tmdb._lib_whitelist", return_value=["chart", "catalog"])
        p.start()
        self.addCleanup(p.stop)
        inject.set_host_dead_provider(None)

    async def test_mdb_detail_wall_uses_douban_cover(self):
        brief = _lib_brief(guid="catwall1", poster="http://slow.example/w.jpg",
                           chart={"cat": "catalog"})
        with mock.patch.object(self.appmod, "_viewer_can_open_lib",
                               return_value=True), \
                mock.patch.object(self.appmod.catalog, "available",
                                  return_value=True), \
                mock.patch.object(self.appmod.catalog, "cached_page_briefs",
                                  return_value=[brief]), \
                mock.patch("douban.lookup", return_value={
                    "poster": "https://img3.doubanio.com/w.jpg"}):
            resp = await self.appmod.mdb_detail(
                self.appmod.CATALOG_LIB_GUIDS["movie"], self.request)
        import json
        data = json.loads(resp.body)["data"]
        self.assertEqual(len(data["posters"]), 1)
        self.assertIn("doubanio.com", _decode(data["posters"][0]))

    def test_cached_page_briefs_dedups_by_poster(self):
        cat = self.catalogmod.catalog
        key = cat._scope_key(self.catalogmod.AGG_SCOPE, "movie")
        dense = {key: [
            {"title": "A", "poster": "http://s/a.jpg"},
            {"title": "A dup", "poster": "http://s/a.jpg"},
            {"title": "B", "poster": "http://s/b.jpg"},
        ]}
        # 用替换引用而不是原地增删：全局 catalog 单例的 _dense 会被后台线程
        # 定期落盘，测试里原地 clear 会让门禁的 state 指纹变化（GATE_CRASH）。
        with mock.patch.object(cat, "_dense", dense), \
                mock.patch.object(cat, "_page_cache", {}):
            briefs = cat.cached_page_briefs("movie", 8)
            posters = cat.cached_page_posters("movie", 8)
        self.assertEqual([b["title"] for b in briefs], ["A", "B"])
        self.assertEqual(posters, ["http://s/a.jpg", "http://s/b.jpg"])


if __name__ == "__main__":
    unittest.main()
