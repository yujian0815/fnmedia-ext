#!/usr/bin/env python3
"""去广告规则 host 匹配与长清单正则防卡死回归。"""
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "proxy"))

import adfilter  # noqa: E402


class HostMatchTest(unittest.TestCase):
    def test_short_fragment_does_not_match_inside_label(self):
        # "c1" 是暴风源的短片段；pic1.mgzywpic.com 含裸子串 c1，但标签不匹配。
        self.assertFalse(adfilter._host_matches(
            ["bfengbf.com", "bfzy", "c1"],
            "https://pic1.mgzywpic.com/20261203/ta8eCy8F/hls/index.m3u8"))

    def test_short_fragment_matches_label(self):
        self.assertTrue(adfilter._host_matches(
            ["c1"], "https://c1.example.com/a.m3u8"))
        self.assertTrue(adfilter._host_matches(
            ["c1"], "https://c1-cdn.example.com/a.m3u8"))

    def test_domain_fragment_matches_suffix_or_label(self):
        self.assertTrue(adfilter._host_matches(
            ["ffzy"], "https://vip.ffzy.com/a.m3u8"))
        self.assertTrue(adfilter._host_matches(
            ["vip.ffzy"], "https://vip.ffzy.com/a.m3u8"))
        self.assertFalse(adfilter._host_matches(
            ["ffzy"], "https://example.com/a.m3u8"))


class LongPlaylistRegexTest(unittest.TestCase):
    PAT = r"#EXTINF.*?\s+.*?adjump.*?\.ts\s+"

    def _playlist(self, n=1800):
        lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:3"]
        for i in range(n):
            lines.append("#EXTINF:3.000,")
            lines.append("https://cdn.example.com/seg%d.ts" % i)
        lines.append("#EXT-X-ENDLIST")
        return "\n".join(lines)

    def test_absent_anchor_skips_catastrophic_regex(self):
        text = self._playlist()
        t0 = time.monotonic()
        out = adfilter._apply_host_regex(text, [self.PAT])
        elapsed = time.monotonic() - t0
        self.assertEqual(out, text)
        self.assertLess(elapsed, 1.0)

    def test_present_anchor_still_filters(self):
        text = ("#EXTM3U\n#EXTINF:3.000,\n"
                "https://cdn.example.com/adjump.ts\n"
                "https://cdn.example.com/seg1.ts\n")
        out = adfilter._apply_host_regex(text, [self.PAT])
        self.assertNotIn("adjump.ts", out)
        self.assertIn("seg1.ts", out)


if __name__ == "__main__":
    unittest.main()
