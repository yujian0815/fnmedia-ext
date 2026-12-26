"""网盘分享链接识别：必须保留 ?pwd= 提取码，且不能把迅雷短链截断到 /s。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import app as appmod


class PanUrlMatchTests(unittest.TestCase):
    def _match(self, url: str) -> tuple[str, str]:
        pv = appmod._pan_match(url)
        self.assertIsNotNone(pv, url)
        m = pv["re"].search(url)
        self.assertIsNotNone(m, url)
        return pv["key"], m.group(0)

    def test_xunlei_full_share_url_keeps_pwd(self):
        url = "https://pan.xunlei.com/s/VP7c7J-9WvrFUFLCA3QGm9_kA1?pwd=ywjj"
        key, got = self._match(url)
        self.assertEqual(key, "xunlei")
        # 正则从域名起匹配，_resolve_guard_pan 负责补 https:// 前缀。
        self.assertEqual("https://" + got, url)

    def test_baidu_full_share_url_keeps_pwd(self):
        url = "https://pan.baidu.com/s/14ULnlH9VrJR_0VSL8MsLfg?pwd=5voe"
        key, got = self._match(url)
        self.assertEqual(key, "baidu")
        self.assertEqual("https://" + got, url)

    def test_quark_and_uc_keep_pwd(self):
        for url, key in (
            ("https://pan.quark.cn/s/abc123?pwd=1234", "quark"),
            ("https://drive.uc.cn/s/abc123?pwd=1234", "uc"),
            ("https://www.alipan.com/s/abc123?pwd=1234", "ali"),
        ):
            with self.subTest(url=url):
                got_key, got = self._match(url)
                self.assertEqual(got_key, key)
                self.assertEqual("https://" + got, url)

    def test_html_attribute_stops_at_quote(self):
        text = '<a href="https://pan.xunlei.com/s/VPabc?pwd=zz">x</a>'
        key, got = self._match(text)
        self.assertEqual(key, "xunlei")
        self.assertEqual(got, "pan.xunlei.com/s/VPabc?pwd=zz")


class BriefPanFlagTests(unittest.TestCase):
    def test_pan_link_found_in_later_episode(self):
        brief = {"lines": {"src::线路A": [
            {"url": "https://media.invalid/1.m3u8"},
            {"url": "https://pan.quark.cn/s/abc123?pwd=1234"},
        ]}}
        label, _grade, _keys = appmod._brief_line_flags(brief)
        self.assertEqual(label, "夸克")

    def test_upper_case_pan_domain_still_detected(self):
        brief = {"lines": {"src::线路A": [
            {"url": "HTTPS://PAN.QUARK.CN/s/abc123?pwd=1234"},
        ]}}
        label, _grade, _keys = appmod._brief_line_flags(brief)
        self.assertEqual(label, "夸克")

    def test_plain_media_line_skips_per_episode_pan_scan(self):
        brief = {"lines": {"src::线路A": [
            {"url": "https://media.invalid/1.m3u8"},
            {"url": "https://media.invalid/2.m3u8"},
        ]}}
        with patch.object(appmod, "_pan_match") as pan:
            label, _grade, _keys = appmod._brief_line_flags(brief)
        self.assertEqual(label, "")
        pan.assert_not_called()


if __name__ == "__main__":
    unittest.main()
