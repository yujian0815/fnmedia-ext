"""Seedhub 四盘详情兜底：页面解析、多网盘 link_start 与线路映射（全部离线）。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import pan
import providers


DETAIL_HTML = """<html><head>
<title>庆余年 第二季 - SeedHub | 影视&动漫分享</title>
<meta name="description" content="范闲率领使团踏上归途。">
<meta property="og:image" content="https://img.example/cover.jpg">
</head><body>
<a target="_blank" data-link="drive.uc.cn" href="/link_start/?redirect_to=pan_id_682781&movie_title=x">UC 4K</a>
<a target="_blank" data-link="pan.quark.cn" href="/link_start/?redirect_to=pan_id_807985&movie_title=x">夸克 4K</a>
<a target="_blank" data-link="pan.quark.cn" href="/link_start/?redirect_to=pan_id_976217&movie_title=x">夸克 1080P</a>
<a target="_blank" data-link="pan.quark.cn" href="/link_start/?redirect_to=pan_id_419276&movie_title=x">夸克 全两季</a>
<a target="_blank" data-link="pan.quark.cn" href="/link_start/?redirect_to=pan_id_111111&movie_title=x">夸克 第四条</a>
<a target="_blank" data-link="pan.baidu.com" href="/link_start/?redirect_to=pan_id_836735&movie_title=x">百度 4K</a>
<a target="_blank" data-link="pan.xunlei.com" href="/link_start/?redirect_to=pan_id_785440&movie_title=x">迅雷 4K</a>
</body></html>"""

LINKSTART_HTML = """<html><body>
<a href="https://drive.uc.cn/s/7bac1b9d97ce4">UC</a>
</body></html>"""


class _Resp:
    def __init__(self, text="", url="http://seed/hub", status_code=200):
        self.text = text
        self.url = url
        self.status_code = status_code


class _Client:
    def __init__(self, detail=None, linkstart=None):
        self.detail = detail
        self.linkstart = linkstart

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, url):
        if "/movies/" in url:
            return self.detail
        return self.linkstart


class SeedhubDetailTests(unittest.TestCase):
    def test_movie_parses_title_and_caps_each_provider(self):
        with patch.object(pan, "_SEEDHUB_BASE", "http://seed/hub"), \
             patch.object(pan, "_seedhub_client", return_value=_Client(_Resp(DETAIL_HTML))):
            movie = pan.seedhub_movie("/movies/52761/@folder")
        self.assertEqual(movie["title"], "庆余年 第二季")
        self.assertEqual(movie["overview"], "范闲率领使团踏上归途。")
        self.assertEqual(movie["poster"], "https://img.example/cover.jpg")
        quark = [e for e in movie["entries"] if e["provider"] == "quark"]
        self.assertEqual(len(quark), 3)  # 每条线路最多 3 个候选
        self.assertEqual([e["pan_id"] for e in quark], ["807985", "976217", "419276"])
        self.assertEqual(movie["entries"][0]["provider"], "quark")  # 夸克优先
        self.assertTrue(movie["entries"][0]["link"].endswith("redirect_to=pan_id_807985"))

    def test_movie_rejects_non_seedhub_id(self):
        self.assertIsNone(pan.seedhub_movie("/tv/123"))


class SeedhubResolveTests(unittest.TestCase):
    def test_linkstart_returns_uc_share(self):
        with patch.object(pan, "_SEEDHUB_BASE", "http://seed/hub"), \
             patch.object(pan, "_seedhub_client", return_value=_Client(
                 linkstart=_Resp(LINKSTART_HTML, url="http://seed/hub/link_start/"))):
            out = pan.resolve_linkstart("682781")
        self.assertEqual(out, "https://drive.uc.cn/s/7bac1b9d97ce4")

    def test_linkstart_keeps_baidu_password(self):
        page = '<a href="https://pan.baidu.com/s/1VhupElgMxs-ZbNAK-jeBZw?pwd=x7e5">bd</a>'
        with patch.object(pan, "_SEEDHUB_BASE", "http://seed/hub"), \
             patch.object(pan, "_seedhub_client", return_value=_Client(
                 linkstart=_Resp(page, url="http://seed/hub/link_start/"))):
            out = pan.resolve_linkstart("836735")
        self.assertEqual(out, "https://pan.baidu.com/s/1VhupElgMxs-ZbNAK-jeBZw?pwd=x7e5")

    def test_linkstart_empty_on_failure(self):
        with patch.object(pan, "_seedhub_client", side_effect=RuntimeError("boom")):
            self.assertEqual(pan.resolve_linkstart("1"), "")


class SeedhubTitleTests(unittest.IsolatedAsyncioTestCase):
    async def test_title_builds_pan_lines_without_transfer(self):
        movie = {
            "title": "庆余年 第二季", "overview": "x", "poster": "p",
            "entries": [
                {"pan_id": "1", "provider": "quark", "title": "夸克一",
                 "link": "http://seed/hub/link_start/?redirect_to=pan_id_1"},
                {"pan_id": "2", "provider": "quark", "title": "夸克二",
                 "link": "http://seed/hub/link_start/?redirect_to=pan_id_2"},
                {"pan_id": "3", "provider": "uc", "title": "UC一",
                 "link": "http://seed/hub/link_start/?redirect_to=pan_id_3"},
            ]}
        source = {"id": "guard-native-sub-x", "guard_api": "csp_Seedhub"}
        with patch.object(pan, "seedhub_movie", return_value=movie):
            title = await providers._seedhub_pan_title(
                source, "/movies/52761/@folder")
        self.assertEqual(title.title, "庆余年 第二季")
        self.assertEqual(list(title.sources), ["夸克", "夸克·2", "UC"])
        first = title.sources["夸克"][0]
        self.assertTrue(first.guard)
        self.assertEqual(first.play_from, "seedhub-pan:夸克")
        # 详情阶段不能转存，只保留 link_start 中转地址。
        self.assertIn("redirect_to=pan_id_1", first.url)
        self.assertEqual(first.url, "http://seed/hub/link_start/?redirect_to=pan_id_1")

    async def test_title_none_for_other_sources(self):
        source = {"id": "x", "guard_api": "csp_Jpys"}
        with patch.object(pan, "seedhub_movie", return_value=None):
            self.assertIsNone(await providers._seedhub_pan_title(source, "/movies/1"))

    async def test_seedhub_detail_exception_falls_back_to_html(self):
        """Seedhub spider 对现站 HTML 会抛 source_empty，异常也必须进四盘兜底。"""
        movie = {
            "title": "庆余年 第二季", "overview": "", "poster": "",
            "entries": [{"pan_id": "1", "provider": "quark", "title": "夸克",
                         "link": "http://seed/hub/link_start/?redirect_to=pan_id_1"}]}
        source = {"id": "guard-native-sub-x", "guard_api": "csp_Seedhub"}
        with patch("guard_native_engine.invoke",
                   side_effect=RuntimeError("source_empty")), \
                patch.object(pan, "seedhub_movie", return_value=movie):
            title = await providers.guard_native_get_title(
                None, source, "/movies/52761/@folder")
        self.assertIsNotNone(title)
        self.assertEqual(list(title.sources), ["夸克"])

    async def test_other_source_detail_exception_still_raises(self):
        source = {"id": "x", "guard_api": "csp_Jpys"}
        with patch("guard_native_engine.invoke", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                await providers.guard_native_get_title(None, source, "1")


if __name__ == "__main__":
    unittest.main()
