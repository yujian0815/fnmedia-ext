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


if __name__ == "__main__":
    unittest.main()
