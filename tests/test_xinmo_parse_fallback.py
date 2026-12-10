"""心魔解析器兜底：卡片链接/标题、脚本样式打码、导航链接过滤、渲染钩子。"""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))
os.environ.setdefault("FNM_STATE_DIR", "/tmp/fnm-test-state-a")

import xinmo  # noqa: E402

CARDS = "".join(
    '<div class="c"><a href="/v/%d.html" title="%s"><img alt="%s"></a></div>'
    % (i, name, name)
    for i, name in enumerate(
        ["吞天巨蛙", "枕边秘密", "猎毒风暴", "无名之辈", "长夜将尽", "星海旅人"], start=1))


class CardFallbackTests(unittest.TestCase):
    def test_missing_link_rule_uses_card_anchor(self):
        cfg = {"站名": "快看", "分类": "电影$1#", "数组": 'class="tu"&&</li>',
               "图片": 'data-src="&&"'}
        page = ('<ul>' + "".join(
            '<li><div class="tu"><a href="/v/17281%d.html" title="%s">'
            '<img data-src="https://img.example/%d.jpg" alt="%s"></a></div></li>'
            % (i, n, i, n) for i, n in enumerate(
                ["吞天巨蛙", "枕边秘密", "猎毒风暴", "无名之辈", "长夜将尽", "星海旅人"])) +
            '</ul>')
        rows = xinmo.parse_list(page, cfg, "http://site.test/s/1/page/1.html")
        self.assertEqual([r["vod_name"] for r in rows],
                         ["吞天巨蛙", "枕边秘密", "猎毒风暴", "无名之辈", "长夜将尽", "星海旅人"])
        self.assertEqual(rows[0]["vod_id"], "http://site.test/v/172810.html")

    def test_missing_title_rule_uses_img_alt(self):
        cfg = {"分类": "电影$1#", "数组": 'class="card"&&</div>'}
        page = "".join(
            '<div class="card"><a href="/v/%d.html"><img alt="%s"></a></div>' % (i, n)
            for i, n in enumerate(
                ["片名甲", "片名乙", "片名丙", "片名丁", "片名戊"], start=1))
        rows = xinmo.parse_list(page, cfg, "http://site.test/")
        self.assertEqual([r["vod_name"] for r in rows],
                         ["片名甲", "片名乙", "片名丙", "片名丁", "片名戊"])


class MaskTests(unittest.TestCase):
    def test_array_rule_matching_css_is_ignored(self):
        cfg = {"分类": "电影$1#", "数组": "myui-vodlist__thumb&&</div>"}
        page = ('<style>.myui-vodlist__thumb{background:url(/x.gif)}</style>'
                + "".join(
                    '<a href="/vod/%d/"><img alt="%s"></a>' % (i, n)
                    for i, n in enumerate(
                        ["如何做爱", "众归于我", "勿言推理", "只想爱你", "盲点", "怒海"],
                        start=19791)))
        rows = xinmo.parse_list(page, cfg, "http://site.test/")
        self.assertEqual(len(rows), 6)
        self.assertTrue(all("/vod/" in r["vod_id"] for r in rows))

    def test_nav_links_rejected(self):
        base = "http://site.test/"
        for bad in ("http://site.test/vodtype/37.html",
                    "http://site.test/vodsearch/%E5%8F%98%E5%BD%A2-----------",
                    "http://site.test/list/2.html",
                    "http://site.test/gbook.php"):
            self.assertFalse(xinmo._valid_detail_url(bad, base), bad)
        self.assertTrue(xinmo._valid_detail_url("http://site.test/v/172818.html", base))


class RedirectBaseTests(unittest.TestCase):
    def test_probe_uses_final_url_as_base(self):
        cfg = {"分类": "电影$1#", "分类url": "https://old.test/s/{cateId}/page/{catePg}.html"}
        with mock.patch.object(xinmo, "fetch_page",
                               return_value=(CARDS, "https://new.test/s/1/page/1.html")):
            res = xinmo.probe_category(cfg, "1", 1)
        self.assertEqual(len(res["rows"]), 6)
        self.assertEqual(res["rows"][0]["vod_id"], "https://new.test/v/1.html")
        self.assertEqual(res["final"], "https://new.test/s/1/page/1.html")


class RenderHookTests(unittest.TestCase):
    def test_render_used_when_rule_matches_nothing(self):
        cfg = {"分类": "电影$1#", "分类url": "http://site.test/s/{cateId}/{catePg}.html"}
        with mock.patch.object(xinmo, "fetch_page", return_value=("<html><body>Redir</body></html>", "")), \
                mock.patch.object(xinmo, "_render_page", return_value=CARDS) as rp:
            res = xinmo.probe_category(cfg, "1", 1)
        rp.assert_called_once()
        self.assertTrue(res["rendered"])
        self.assertEqual(len(res["rows"]), 6)

    def test_no_render_when_rules_work(self):
        cfg = {"分类": "电影$1#", "分类url": "http://site.test/s/{cateId}/{catePg}.html"}
        with mock.patch.object(xinmo, "fetch_page", return_value=(CARDS, "")), \
                mock.patch.object(xinmo, "_render_page") as rp:
            res = xinmo.probe_category(cfg, "1", 1)
        rp.assert_not_called()
        self.assertFalse(res["rendered"])
        self.assertEqual(len(res["rows"]), 6)


if __name__ == "__main__":
    unittest.main()
