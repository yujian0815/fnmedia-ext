"""结构启发式去广告：SSAI KEY 三明治、编号三明治、孤立短块与放弃阀。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import adfilter


def _playlist(blocks):
    lines = ["#EXTM3U"]
    for dur, uris in blocks:
        for uri in uris:
            lines.extend([f"#EXTINF:{dur},", uri])
        lines.append("#EXT-X-DISCONTINUITY")
    return "\n".join(lines) + "\n"


class AdFilterHeuristicTests(unittest.TestCase):
    def test_key_sandwich_ssai_is_removed_and_content_key_restored(self):
        lines = [
            "#EXTM3U",
            '#EXT-X-KEY:METHOD=AES-128,URI="https://cdn.test/k"',
            '#EXT-X-MAP:URI="https://cdn.test/init.mp4"',
        ]
        for i in range(10):
            lines.extend(["#EXTINF:6.0,", f"https://cdn.test/main/a{i}.ts"])
        lines.append("#EXT-X-KEY:METHOD=NONE")
        for i in range(4):
            lines.extend(["#EXTINF:6.0,", f"https://cdn.test/ad/{i}.ts"])
        lines.append('#EXT-X-KEY:METHOD=AES-128,URI="https://cdn.test/k"')
        for i in range(10):
            lines.extend(["#EXTINF:6.0,", f"https://cdn.test/main/b{i}.ts"])
        text = "\n".join(lines) + "\n"

        out, removed = adfilter._detect_ad_blocks(text)
        self.assertEqual(removed, 4)
        self.assertNotIn("cdn.test/ad/", out)
        self.assertNotIn("METHOD=NONE", out)
        self.assertIn("main/a0.ts", out)
        self.assertIn("main/b9.ts", out)
        # 广告段之后的正文必须仍有可解密的正片 KEY 与初始化段。
        self.assertIn('METHOD=AES-128,URI="https://cdn.test/k"', out)
        self.assertIn("#EXT-X-MAP", out)
        self.assertEqual(out.count("#EXTINF"), 20)

    def test_number_sandwich_removes_short_misnumbered_block(self):
        text = _playlist([
            (6.0, [f"https://cdn.test/main/{i}.ts" for i in range(1, 11)]),
            (7.0, [f"https://cdn.test/ad/{i}.ts" for i in range(100, 103)]),
            (6.0, [f"https://cdn.test/main/{i}.ts" for i in range(11, 21)]),
            (6.0, [f"https://cdn.test/main/{i}.ts" for i in range(21, 31)]),
        ])
        out, removed = adfilter._detect_ad_blocks(text)
        self.assertEqual(removed, 3)
        self.assertNotIn("cdn.test/ad/", out)
        self.assertIn("main/1.ts", out)
        self.assertIn("main/11.ts", out)
        self.assertIn("main/30.ts", out)

    def test_continuous_numbering_is_not_touched(self):
        text = _playlist([
            (6.0, [f"https://cdn.test/main/{i}.ts" for i in range(b, b + 10)])
            for b in (1, 11, 21)
        ])
        model = adfilter._parse_media_model(text.splitlines())
        self.assertEqual(adfilter._smart_rule_drops(model), set())
        out, removed = adfilter._detect_ad_blocks(text)
        self.assertEqual(removed, 0)
        self.assertEqual(out, text)

    def test_isolated_short_block_with_fractional_duration(self):
        text = _playlist([
            (6.0, [f"https://cdn.test/main/a{i}.ts" for i in range(10)]),
            (4.866667, [f"https://cdn.test/adx/x{i}.ts" for i in range(3)]),
            (6.0, [f"https://cdn.test/main/b{i}.ts" for i in range(10)]),
        ])
        out, removed = adfilter._detect_ad_blocks(text)
        self.assertEqual(removed, 3)
        self.assertNotIn("cdn.test/adx/", out)
        self.assertIn("main/a0.ts", out)
        self.assertIn("main/b9.ts", out)

    def test_over_30_percent_candidate_drops_are_abandoned(self):
        # 10 个分片里结构规则想删 4 个（40%），超过放弃阀，整份清单保持原样。
        lines = [
            "#EXTM3U",
            '#EXT-X-KEY:METHOD=AES-128,URI="https://cdn.test/k"',
        ]
        for i in range(3):
            lines.extend(["#EXTINF:6.0,", f"https://cdn.test/main/a{i}.ts"])
        lines.append("#EXT-X-KEY:METHOD=NONE")
        for i in range(4):
            lines.extend(["#EXTINF:6.0,", f"https://cdn.test/ad/{i}.ts"])
        lines.append('#EXT-X-KEY:METHOD=AES-128,URI="https://cdn.test/k"')
        for i in range(3):
            lines.extend(["#EXTINF:6.0,", f"https://cdn.test/main/b{i}.ts"])
        text = "\n".join(lines) + "\n"

        out, removed = adfilter._detect_ad_blocks(text)
        self.assertEqual(removed, 0)
        self.assertEqual(out, text)

    def test_sanitizer_rejects_a_rebuild_that_changes_uri_order(self):
        text = _playlist([
            (6.0, ["https://cdn.test/a.ts", "https://cdn.test/b.ts"]),
            (6.0, ["https://cdn.test/c.ts"]),
        ])
        model = adfilter._parse_media_model(text.splitlines())
        broken = text.replace("https://cdn.test/a.ts", "https://evil.test/x.ts")
        self.assertIsNone(adfilter._sanitize_rebuilt(
            text, broken, model["entries"], set()))

    def test_tail_index_ignores_query_string(self):
        self.assertEqual(adfilter._tail_index("https://c/seg5.ts?token=1"), 5)
        self.assertIsNone(adfilter._tail_index("https://c/seg.ts"))

    def test_cdn_failover_blocks_are_not_treated_as_ads(self):
        # 正常内容中途/片尾切到备用 CDN，分片时长与命名不变：不能删。
        mid = _playlist([
            (6.0, [f"https://cdn1.test/main/{i}.ts" for i in range(10)]),
            (6.0, [f"https://cdn2.test/main/{i}.ts" for i in range(10, 20)]),
            (6.0, [f"https://cdn1.test/main/{i}.ts" for i in range(20, 30)]),
        ])
        out, removed = adfilter._detect_ad_blocks(mid)
        self.assertEqual(removed, 0)
        self.assertEqual(out, mid)

        tail = _playlist([
            (6.0, [f"https://cdn1.test/main/{i}.ts" for i in range(20)]),
            (4.0, [f"https://cdn2.test/main/{i}.ts" for i in range(20, 23)]),
        ])
        out, removed = adfilter._detect_ad_blocks(tail)
        self.assertEqual(removed, 0)
        self.assertEqual(out, tail)

    def test_second_pass_is_idempotent(self):
        text = _playlist([
            (6.0, [f"https://cdn.test/main/{i}.ts" for i in range(1, 11)]),
            (7.0, [f"https://cdn.test/ad/{i}.ts" for i in range(100, 103)]),
            (6.0, [f"https://cdn.test/main/{i}.ts" for i in range(11, 21)]),
        ])
        first, _ = adfilter._detect_ad_blocks(text)
        second, removed = adfilter._detect_ad_blocks(first)
        self.assertEqual(removed, 0)
        self.assertEqual(second, first)


if __name__ == "__main__":
    unittest.main()