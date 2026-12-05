"""片名归一：语言/画质/版本尾缀只改变同一部片的聚合，不吞掉季集与独立片名。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "proxy"))

import app  # noqa: E402


class TitleNormNoiseTest(unittest.TestCase):
    def test_language_and_quality_suffixes_collapse(self):
        base = app._norm_title("流浪地球2")
        for variant in ("流浪地球2 4K", "流浪地球2[国语]", "流浪地球2 蓝光",
                        "流浪地球2 国粤双语", "流浪地球2 高清版"):
            self.assertEqual(app._norm_title(variant), base, variant)

    def test_cantonese_suffix_collapses_but_keeps_real_title(self):
        self.assertEqual(app._norm_title("美人余粤语"), app._norm_title("美人余"))
        # 片名本身就是噪声词时不得归成空串
        self.assertEqual(app._norm_title("蓝光"), "蓝光")
        self.assertEqual(app._norm_title("4K"), "4k")

    def test_season_and_movie_suffixes_are_not_noise(self):
        self.assertNotEqual(app._norm_title("庆余年第二季"),
                            app._norm_title("庆余年"))
        self.assertNotEqual(app._norm_title("名侦探柯南剧场版"),
                            app._norm_title("名侦探柯南"))

    def test_year_stays_a_separate_group_key(self):
        self.assertEqual(app._norm_title("流浪地球 2019"),
                         app._norm_title("流浪地球"))


if __name__ == "__main__":
    unittest.main()
