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


class RelaxJsonTests(unittest.TestCase):
    r"""配置里未转义的反斜杠（TVB云播 实测 Invalid \escape）不能让整站判死。"""

    def test_invalid_escape_is_repaired(self):
        # 反斜杠 + 非合法转义字符（Windows 路径）：stric json 报 Invalid \escape
        text = r'{"站名":"TVB云播","主页url":"https://a.test/","数组":"C:\Users\list"}'
        obj = xinmo.load_config(text)
        self.assertEqual(obj["站名"], "TVB云播")
        self.assertEqual(obj["数组"], "C:\\Users\\list")

    def test_unicode_escape_kept(self):
        obj = xinmo.load_config('{"站名":"\\u4e2d\\u6587"}')
        self.assertEqual(obj["站名"], "中文")

    def test_valid_json_untouched(self):
        text = '{"站名":"正常","分类url":"https://a.test/{cateId}/{catePg}.html"}'
        self.assertEqual(xinmo.load_config(text)["站名"], "正常")


class PlayPathPreferenceTests(unittest.TestCase):
    """详情页同时有「相关推荐」详情链接与选集播放链接时，只取播放链接。"""

    PAGE = (
        '<html><body><h1>奥德赛2026</h1>'
        '<a href="/mevoddetail/110001.html">推荐A</a>'
        '<a href="/mevoddetail/110002.html">推荐B</a>'
        '<a href="/mevodtype/1.html">电影</a>'
        '<a href="/mevodplay/110969-1-1.html">第1集</a>'
        '<a href="/mevodplay/110969-1-2.html">第2集</a>'
        '</body></html>')

    def test_only_play_links_kept(self):
        cfg = {"播放数组": "", "播放链接": 'href="&&"', "播放标题": ""}
        d = xinmo.parse_detail(self.PAGE, cfg, "https://cupfoxl.com/mevoddetail/110969.html")
        urls = [e.split("$")[-1] for e in d["vod_play_url"].split("#")]
        self.assertEqual(len(urls), 2)
        self.assertTrue(all("/mevodplay/" in u for u in urls))

    def test_type_links_are_nav(self):
        self.assertFalse(xinmo._valid_detail_url(
            "https://cupfoxl.com/mevodtype/1.html", "https://cupfoxl.com/mevoddetail/1.html"))
        self.assertFalse(xinmo._valid_detail_url(
            "https://cupfoxl.com/mevodshow/6--------1.html", "https://cupfoxl.com/mevoddetail/1.html"))
        self.assertTrue(xinmo._valid_detail_url(
            "https://cupfoxl.com/mevodplay/110969-1-1.html", "https://cupfoxl.com/mevoddetail/110969.html"))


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


class QueryDetailUrlTests(unittest.TestCase):
    """详情 ID 在查询串里的站（看剧吧 /con/?225225.html）。"""

    def test_query_detail_url_accepted(self):
        base = "https://www.kjbaa.com/search.php?page=1&tid=1"
        for good in ("https://www.kjbaa.com/con/?225225.html",
                     "https://site.test/index.php?m=vod-detail&id=12345"):
            self.assertTrue(xinmo._valid_detail_url(good, base), good)

    def test_category_query_still_rejected(self):
        base = "https://www.kjbaa.com/"
        for bad in ("https://www.kjbaa.com/cat/?1.html",
                    "https://www.kjbaa.com/cat/?99.html",
                    "https://www.kjbaa.com/con/"):
            self.assertFalse(xinmo._valid_detail_url(bad, base), bad)

    def test_short_query_number_rejected(self):
        # 4 位以下当分类页码，不认成影片 ID
        self.assertFalse(xinmo._valid_detail_url(
            "https://site.test/con/?123.html", "https://site.test/"))

    def test_query_style_list_parses(self):
        page = "".join(
            f'<div class="item"><a href="/con/?22522{n}.html" title="片名{n}">'
            f'<img data-original="/p{n}.jpg"></a></div>' for n in range(6))
        cfg = {"分类url": "https://www.kjbaa.com/search.php?page={catePg}&tid={cateId}",
               "链接": 'href="&&"', "图片": 'data-original="&&"'}
        with mock.patch.object(xinmo, "fetch_page", return_value=(page, "")):
            res = xinmo.probe_category(cfg, "1", 1)
        self.assertEqual(len(res["rows"]), 6)
        self.assertEqual(res["rows"][0]["vod_name"], "片名0")


if __name__ == "__main__":
    unittest.main()
