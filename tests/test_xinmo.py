# -*- coding: utf-8 -*-
"""心魔/TVBox 配置原生解析器测试（纯本地 fixture，不联网）。"""
from __future__ import annotations

import base64
import json
import sys
import unittest
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import xinmo  # noqa: E402
import providers  # noqa: E402

CFG = {
    "站名": "测试站",
    "作者": "心魔",
    "主页url": "https://demo.test",
    "分类": "电影$movie#剧集$tv#",
    "分类url": "https://demo.test/list/{cateId}/page/{catePg}.html",
    "数组": '<li class="vod&&</li>',
    "标题": 'a>&&</a>',
    "链接": 'href="&&"',
    "图片": 'data-original="&&"',
    "副标题": 'class="state">&&</em>',
    "年代": '年份：&&</p>',
    "地区": '地区：&&</p>',
    "播放数组": '<div class="pl&&</div>',
    "播放列表": '<a href="&&</a>',
    "播放链接": 'href="&&"',
    "嗅探词": ".m3u8#.mp4",
    "直接播放": "0",
}

LIST_HTML = """
<ul>
<li class="vod"><a href="/p/111-1-1.html" title="复仇笔记"><img data-original="https://img.test/a.jpg"/></a>
<em class="state">HD</em></li>
<li class="vod"><a href="/p/222-1-1.html"><img data-original="https://img.test/b.jpg"/></a>
<em class="state">已完结</em></li>
</ul>
"""

DETAIL_HTML = """
<h1>复仇笔记</h1>
<div class="pic"><img data-original="https://img.test/a.jpg"/></div>
<p>年份：2026</p><p>地区：韩国</p>
<div class="pl"><ul><li><a href="/p/111-1-1.html">第01集</a></li>
<li><a href="/p/111-1-2.html">第02集</a></li></ul></div>
<div class="pl"><ul><li><a href="/p/111-2-1.html">第01集</a></li></ul></div>
"""

PLAY_HTML = """
<div class="play-list">
<script>var player_aaaa={"url":"https:\\/\\/cdn.test\\/x\\/index.m3u8",</script>
</div>
"""


@pytest.fixture()
def site(tmp_path, monkeypatch):
    d = tmp_path / "xinmo" / "sites"
    d.mkdir(parents=True)
    monkeypatch.setattr(xinmo, "_state_dir", lambda: d)
    return d


def test_is_config_and_import(site):
    assert xinmo.is_config(CFG)
    assert not xinmo.is_config({"sites": []})
    assert not xinmo.is_config({"主页url": "https://x"})
    rows = xinmo.import_configs([{"cfg": CFG, "name": "测试站"}])
    assert len(rows) == 1
    src = rows[0]
    assert src["xinmo"] is True and src["api"].startswith("xinmo://")
    assert src["id"] == "xinmo-" + src["xinmo_key"]
    assert xinmo.site(src["xinmo_key"])["主页url"] == "https://demo.test"
    assert any(s["key"] == src["xinmo_key"] for s in xinmo.sites())
    xinmo.drop(src["xinmo_key"])
    assert xinmo.site(src["xinmo_key"]) is None


def test_home_and_category(site, monkeypatch):
    monkeypatch.setattr(xinmo, "fetch_page", lambda url, **kw: (LIST_HTML, url))
    cats = xinmo.home(CFG)["class"]
    assert [c["type_id"] for c in cats] == ["movie", "tv"]
    rows = xinmo.category(CFG, "movie", 1)
    assert len(rows) == 2
    assert rows[0]["vod_name"] == "复仇笔记"
    assert rows[0]["vod_id"] == "https://demo.test/p/111-1-1.html"
    assert rows[0]["vod_pic"] == "https://img.test/a.jpg"
    assert rows[0]["vod_remarks"] == "HD"


def test_search_template(site, monkeypatch):
    monkeypatch.setattr(xinmo, "fetch_page", lambda url, **kw: (LIST_HTML, url))
    cfg = dict(CFG, 搜索url="https://demo.test/search?wd={wd}&page={catePg}")
    rows = xinmo.search(cfg, "复仇")
    assert rows and rows[0]["vod_name"] == "复仇笔记"


def test_detail_and_play(site, monkeypatch):
    monkeypatch.setattr(xinmo, "fetch_page",
                        lambda url, **kw: ((DETAIL_HTML if "detail/111" in url
                                            else PLAY_HTML), url))
    det = xinmo.detail(CFG, "https://demo.test/detail/111.html")
    assert det["vod_name"] == "复仇笔记"
    assert det["vod_year"] == "2026"
    froms = det["vod_play_from"].split("$$$")
    assert len(froms) == 2
    first = det["vod_play_url"].split("$$$")[0]
    assert "第01集$https://demo.test/p/111-1-1.html" == first.split("#")[0]
    res = xinmo.play(CFG, froms[0], "https://demo.test/p/111-1-1.html")
    assert res["url"] == "https://cdn.test/x/index.m3u8"


def test_play_data_play_attr(site, monkeypatch):
    payload = "abc" + base64.b64encode(b"https://cdn.test/y/index.m3u8").decode()
    html = '<div id="player" data-play="%s"></div>' % payload
    monkeypatch.setattr(xinmo, "fetch_page", lambda url, **kw: (html, url))
    res = xinmo.play(dict(CFG, 直接播放="0"), "线路1", "https://demo.test/p/1-1-1.html")
    assert res["url"] == "https://cdn.test/y/index.m3u8"


def test_episodes_marked_xinmo():
    src = {"id": "xinmo-sub-1", "xinmo": True, "xinmo_key": "k"}
    det = {"vod_id": "https://demo.test/p/1.html", "vod_name": "复仇笔记",
           "vod_play_from": "线路1$$$线路2",
           "vod_play_url": "第01集$https://demo.test/p/1-1-1.html#第02集$https://demo.test/p/1-1-2.html"
                           "$$$第01集$https://demo.test/p/1-2-1.html"}
    t = providers.xinmo_title_from_vod(src, det)
    eps = [e for _k, v in t.sources.items() for e in v]
    assert eps and all(e.xinmo for e in eps)
    assert eps[0].play_from == "xinmo-sub-1:线路1"
    assert eps[0].direct is True


def test_split_sites():
    items = [
        {"name": "A", "api": "csp_XBPQ", "ext": "./XBPQ/A.json"},
        {"name": "B", "api": "csp_XBPQ", "ext": "https://x/B.jar"},
        {"name": "C", "api": "csp_XBPQ"},
    ]
    cands, rest = providers.xinmo_split_sites(items, "https://base.test/sub/yw.json")
    assert [c["name"] for c in cands] == ["A"]
    assert cands[0]["_xinmo_ext_url"].endswith("/XBPQ/A.json")
    assert [r["name"] for r in rest] == ["B", "C"]


class XinmoUnittestTests(unittest.TestCase):
    """门禁走 unittest discover，这里覆盖 argparse 之外的解析主链路。"""

    def _state(self):
        import tempfile
        d = Path(tempfile.mkdtemp(prefix='fnm-xinmo-u-')) / 'xinmo' / 'sites'
        d.mkdir(parents=True)
        return d

    def test_import_site_and_home(self):
        from unittest import mock
        d = self._state()
        with mock.patch.object(xinmo, '_state_dir', lambda: d):
            rows = xinmo.import_configs([{'cfg': CFG, 'name': '测试站'}])
            self.assertEqual(len(rows), 1)
            key = rows[0]['xinmo_key']
            self.assertTrue(rows[0]['xinmo'])
            self.assertEqual(xinmo.site(key)['主页url'], 'https://demo.test')
        cats = xinmo.home(CFG)['class']
        self.assertEqual([c['type_id'] for c in cats], ['movie', 'tv'])

    def test_category_detail_play(self):
        from unittest import mock
        d = self._state()

        def fake(url, **kw):
            if 'detail/111' in url:
                return DETAIL_HTML, url
            if '/p/111-1-1.html' in url:
                return PLAY_HTML, url
            return LIST_HTML, url

        with mock.patch.object(xinmo, '_state_dir', lambda: d), \
                mock.patch.object(xinmo, 'fetch_page', fake):
            rows = xinmo.category(CFG, 'movie', 1)
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]['vod_name'], '复仇笔记')
            det = xinmo.detail(CFG, 'https://demo.test/detail/111.html')
            self.assertEqual(det['vod_name'], '复仇笔记')
            res = xinmo.play(CFG, '线路1', 'https://demo.test/p/111-1-1.html')
            self.assertEqual(res['url'], 'https://cdn.test/x/index.m3u8')


class XinmoConfigReloadTests(unittest.TestCase):
    """重启/重载后 xinmo 源不能退化成普通 CMS 源。"""

    def test_xinmo_source_survives_config_reload(self):
        import tempfile
        import config as cfgmod
        tmp = Path(tempfile.mkdtemp(prefix='fnm-xinmo-cfg-'))
        state = tmp / 'config.json'
        state.write_text(json.dumps({
            'sources': [{
                'id': 'xinmo-sub-abc', 'name': '冷曦影视',
                'api': 'xinmo://deadbeef', 'enabled': True,
                'xinmo': True, 'xinmo_key': 'deadbeef',
                'xinmo_name': '冷曦影视', 'xinmo_subscription': True,
                'xinmo_subscription_url': 'https://example.com/yw.json',
            }],
        }), 'utf-8')
        orig = cfgmod._STATE
        cfgmod._STATE = state
        try:
            cfgmod.config.load()
            src = next((s for s in cfgmod.config.all_sources()
                        if s.get('id') == 'xinmo-sub-abc'), None)
            self.assertIsNotNone(src)
            self.assertTrue(src.get('xinmo'))
            self.assertEqual(src.get('xinmo_key'), 'deadbeef')
            self.assertEqual(src.get('xinmo_name'), '冷曦影视')
        finally:
            cfgmod._STATE = orig
            cfgmod.config.load()
