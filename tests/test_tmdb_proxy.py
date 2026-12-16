"""TMDB 专用代理 + 豆瓣限流改走 TMDB 的回归（不打真实网络）。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import tmdb


class _Resp:
    def __init__(self, status=200, payload=b'{"results": [{"id": 1}]}'):
        self.status = status
        self.content = payload


class _Pool:
    def __init__(self, log, name, fail=False, resp=None):
        self.log = log
        self.name = name
        self.fail = fail
        self.resp = resp or _Resp()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def request(self, *a, **kw):
        self.log.append(self.name)
        if self.fail:
            raise RuntimeError("proxy down")
        return self.resp


class ProxySelectionTests(unittest.TestCase):
    def setUp(self):
        tmdb._CHANNEL_GOOD.update(proxy="", until=0.0)

    def test_explicit_proxy_preferred_first(self):
        log = []
        def pool(*a, **kw):
            return _Pool(log, "direct")
        def prox(*a, **kw):
            return _Pool(log, "proxy")
        with mock.patch("tmdb._key", return_value="f" * 32), \
                mock.patch("tmdb._explicit_proxy", return_value="http://127.0.0.1:7890"), \
                mock.patch("tmdb.httpcore.HTTPProxy", side_effect=prox), \
                mock.patch("tmdb.httpcore.ConnectionPool", side_effect=pool):
            out = tmdb._get("/search/movie", {"query": "x"})
        self.assertEqual(out, {"results": [{"id": 1}]})
        self.assertEqual(log, ["proxy"])

    def test_no_explicit_proxy_direct_first(self):
        log = []
        with mock.patch("tmdb._key", return_value="f" * 32), \
                mock.patch("tmdb._explicit_proxy", return_value=""), \
                mock.patch("tmdb._fallback_proxy", return_value="http://127.0.0.1:7890"), \
                mock.patch("tmdb.httpcore.HTTPProxy", side_effect=lambda *a, **kw: _Pool(log, "proxy")), \
                mock.patch("tmdb.httpcore.ConnectionPool", side_effect=lambda *a, **kw: _Pool(log, "direct")):
            tmdb._get("/search/movie", {"query": "x"})
        self.assertEqual(log, ["direct"])

    def test_explicit_proxy_failure_falls_back_to_direct(self):
        log = []
        with mock.patch("tmdb._key", return_value="f" * 32), \
                mock.patch("tmdb._explicit_proxy", return_value="http://127.0.0.1:7890"), \
                mock.patch("tmdb.httpcore.HTTPProxy", side_effect=lambda *a, **kw: _Pool(log, "proxy", fail=True)), \
                mock.patch("tmdb.httpcore.ConnectionPool", side_effect=lambda *a, **kw: _Pool(log, "direct")), \
                mock.patch("tmdb.time.sleep", return_value=None):
            out = tmdb._get("/search/movie", {"query": "x"})
        self.assertEqual(out, {"results": [{"id": 1}]})
        self.assertEqual(log[:2], ["proxy", "direct"])


class DoubanBlockedTests(unittest.TestCase):
    def test_cached_poster_reads_cache(self):
        brief = {"title": "奥德赛", "year": "2026", "type_name": "电影"}
        with mock.patch("tmdb.lookup", return_value={"poster": "https://image.tmdb.org/p.jpg"}):
            self.assertEqual(tmdb.cached_poster(brief), "https://image.tmdb.org/p.jpg")

    def test_cached_poster_empty_without_cache(self):
        with mock.patch("tmdb.lookup", return_value=None):
            self.assertEqual(tmdb.cached_poster({"title": "X"}), "")

    def test_enrich_skips_douban_when_blocked(self):
        brief = {"title": "奥德赛", "year": "2026"}
        with mock.patch("tmdb.lib_allowed", return_value=True), \
                mock.patch("tmdb.prefetch"), mock.patch("tmdb.lookup", return_value=None), \
                mock.patch("douban.enabled", return_value=True), \
                mock.patch("douban.blocked", return_value=True), \
                mock.patch("douban.enrich") as de:
            self.assertIsNone(tmdb.enrich(brief))
        de.assert_not_called()

    def test_enrich_uses_douban_when_not_blocked(self):
        brief = {"title": "奥德赛", "year": "2026"}
        with mock.patch("tmdb.lib_allowed", return_value=True), \
                mock.patch("tmdb.prefetch"), mock.patch("tmdb.lookup", return_value=None), \
                mock.patch("douban.enabled", return_value=True), \
                mock.patch("douban.blocked", return_value=False), \
                mock.patch("douban.enrich", return_value={"overview": "x"}) as de:
            self.assertEqual(tmdb.enrich(brief), {"overview": "x"})
        de.assert_called_once()


class InjectLibPosterTests(unittest.TestCase):
    def test_lib_poster_falls_back_to_tmdb_when_douban_blocked(self):
        import inject
        b = {"title": "奥德赛", "year": "2026"}
        with mock.patch("tmdb.lib_allowed", return_value=True), \
                mock.patch("tmdb.cached_poster", return_value="https://image.tmdb.org/p.jpg"), \
                mock.patch("tmdb.prefetch_brief"), \
                mock.patch("douban.blocked", return_value=True), \
                mock.patch("douban.lookup") as dl:
            self.assertEqual(inject._lib_poster(b), "https://image.tmdb.org/p.jpg")
        dl.assert_not_called()

    def test_lib_poster_uses_douban_hit_first(self):
        import inject
        b = {"title": "奥德赛", "year": "2026"}
        with mock.patch("tmdb.lib_allowed", return_value=True), \
                mock.patch("tmdb.cached_poster", return_value="https://image.tmdb.org/p.jpg"), \
                mock.patch("douban.blocked", return_value=False), \
                mock.patch("douban.lookup", return_value={"poster": "https://img3.doubanio.com/p.jpg"}):
            self.assertEqual(inject._lib_poster(b), "https://img3.doubanio.com/p.jpg")


if __name__ == "__main__":
    unittest.main()
