"""搜索地址推导：只用「搜索模式」的站点也能搜索（/mevodshow→/mevodsearch）。"""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))
os.environ.setdefault("FNM_STATE_DIR", "/tmp/fnm-test-state-a")

import xinmo  # noqa: E402

CFG = {"站名": "电影蜜蜂", "主页url": "https://www.demo.test/",
       "分类": "电影$1#", "分类url": "https://www.demo.test/mevodshow/{cateId}---.html",
       "数组": "", "链接": 'href="&&"', "图片": 'data-original="&&"'}
LIST = "".join(
    '<div class="card"><a href="/mevoddetail/%d.html" title="%s">'
    '<img data-original="https://img.test/%d.jpg" alt="%s"></a></div>'
    % (i, n, i, n)
    for i, n in enumerate(["庆余年第一季", "庆余年第二季", "庆余年特别版",
                           "庆余年番外", "庆余年电影版"], start=1))


class SearchCandidateTests(unittest.TestCase):
    def test_derives_search_path_from_category_path(self):
        cands = xinmo._search_candidates(CFG, "%E5%BA%86", 1)
        self.assertTrue(cands)
        self.assertTrue(any("/mevodsearch/" in c for c in cands), cands)

    def test_no_hint_returns_empty(self):
        cfg = dict(CFG, 分类url="https://www.demo.test/")
        self.assertEqual(xinmo._search_candidates(cfg, "kw", 1), [])


class SearchFallbackTests(unittest.TestCase):
    def test_search_mode_without_url_tries_derived_path(self):
        seen = []

        def fake_fetch(url, **kw):
            seen.append(url)
            return LIST if "/mevodsearch/" in url else ""

        with mock.patch.object(xinmo, "fetch", fake_fetch):
            rows = xinmo.search(CFG, "庆余年")
        self.assertEqual(len(rows), 5)
        self.assertEqual(rows[0]["vod_name"], "庆余年第一季")
        self.assertTrue(any("/mevodsearch/" in u for u in seen))


if __name__ == "__main__":
    unittest.main()
