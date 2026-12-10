# -*- coding: utf-8 -*-
"""心魔配置导入：失败原因分类与多分类回退（纯本地，不联网）。"""
from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import xinmo  # noqa: E402
import providers  # noqa: E402

CFG = {
    "站名": "测试站",
    "主页url": "https://demo.test",
    "分类": "电影$movie#剧集$tv#综艺$va#",
    "分类url": "https://demo.test/list/{cateId}/page/{catePg}.html",
    "数组": '<li class="vod&&</li>',
    "标题": 'a>&&</a>',
    "链接": 'href="&&"',
    "图片": 'data-original="&&"',
}

LIST_HTML = "".join(
    '<li class="vod"><a href="/p/%d-1-1.html" title="片%d">x</a></li>' % (i, i)
    for i in range(1, 6))


class FakeCfg:
    def __init__(self):
        self.calls = []

    def upsert_xinmo_source(self, subscription, key, saved, name):
        self.calls.append(key)
        return "sid-x", False


def _patch_import(monkeypatch, probe, cfg=None, item=None):
    item = item or {"name": "测试站", "_xinmo_ext_url": "https://demo.test/x.json"}
    monkeypatch.setattr(providers, "_fetch_subscription_ext",
                        lambda url: _async_text("{}"))
    monkeypatch.setattr(xinmo, "is_config", lambda obj: True)
    monkeypatch.setattr(xinmo, "probe_category", probe)
    monkeypatch.setattr(xinmo, "import_configs",
                        lambda items: [{"xinmo_key": "k1", "api": "xinmo://k1"}])
    fake = cfg or FakeCfg()
    report = asyncio.run(providers.xinmo_import_sites([item], fake,
                                                       subscription="s"))
    return report, fake


async def _async_text(text):
    return text


class ImportReasonTests(unittest.TestCase):
    def test_page_fetched_but_no_rows(self):
        import time

        def probe(cfg, tid, pg, **kw):
            time.sleep(0)
            return {"rows": [], "page_len": 5000, "url": "u"}

        with pytest.MonkeyPatch.context() as mp:
            report, fake = _patch_import(mp, probe)
        item = report["items"][0]
        self.assertFalse(item["enabled"])
        self.assertIn("规则与页面不匹配", item["reason"])
        self.assertFalse(fake.calls)

    def test_page_not_fetched(self):
        def probe(cfg, tid, pg, **kw):
            return {"rows": [], "page_len": 0, "url": "u"}

        with pytest.MonkeyPatch.context() as mp:
            report, _ = _patch_import(mp, probe)
        self.assertIn("抓不到", report["items"][0]["reason"])

    def test_timeout_reported_as_timeout(self):
        def probe(cfg, tid, pg, **kw):
            raise asyncio.TimeoutError()

        with pytest.MonkeyPatch.context() as mp:
            report, _ = _patch_import(mp, probe)
        self.assertIn("无响应", report["items"][0]["reason"])

    def test_second_category_rescues_site(self):
        def probe(cfg, tid, pg, **kw):
            if tid == "movie":
                return {"rows": [], "page_len": 4000, "url": "u"}
            return {"rows": [{"vod_name": "片1", "vod_id": "u1"}],
                    "page_len": 4000, "url": "u"}

        with pytest.MonkeyPatch.context() as mp:
            report, fake = _patch_import(mp, probe)
        item = report["items"][0]
        self.assertTrue(item["enabled"])
        self.assertEqual(report["enabled_count"], 1)
        self.assertEqual(fake.calls, ["k1"])


class ProbeCategoryTests(unittest.TestCase):
    def test_base_hint_stripped_from_url(self):
        seen = {}

        def fake_fetch(url, *, referer="", timeout=None):
            seen["url"] = url
            return LIST_HTML, url

        cfg = dict(CFG)
        cfg["分类url"] = ("https://demo.test/{cateId}/index_{catePg}.html"
                          "[https://cdn.demo.test/base/]")
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(xinmo, "fetch_page", fake_fetch)
            out = xinmo.probe_category(cfg, "movie", 1)
        self.assertEqual(seen["url"],
                         "https://demo.test/movie/index_1.html")
        self.assertEqual(len(out["rows"]), 5)
        self.assertEqual(out["page_len"], len(LIST_HTML))

    def test_relative_links_use_base_hint(self):
        cfg = dict(CFG)
        cfg["分类url"] = "https://demo.test/list/{cateId}.html[https://img.demo.test]"
        html = "".join('<li class="vod"><a href="/p/%d-1-1.html" title="片%d">x</a></li>'
                       % (i, i) for i in range(1, 6))
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(xinmo, "fetch_page",
                       lambda url, *, referer="", timeout=None: (html, url))
            rows = xinmo.category(cfg, "movie", 1)
        self.assertTrue(rows)
        # 基准地址换成 base hint 后，相对链接应解析到该主机
        self.assertTrue(all(r["vod_id"].startswith("https://img.demo.test/")
                            for r in rows))
