import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))
import app
import providers


class VarietySearchTests(unittest.TestCase):
    def test_chinese_and_arabic_season_titles_match(self):
        self.assertEqual(app._norm_title("现在就出发第四季"),
                         app._norm_title("现在就出发 第4季"))
        self.assertEqual(app._search_rel("现在就出发 第4季", "2026",
                                         "现在就出发第四季"), 2)

    def test_special_remark_does_not_discard_main_show(self):
        title = providers.OnlineTitle(
            provider="test", vod_id="v", title="现在就出发 第4季",
            type_name="大陆综艺/综艺", year="2026", area="", updated="",
            remarks="2026-12-27 特辑", score="", poster="", overview="",
            actor="", director="",
            sources={"懂片帝｜第4季": [providers.Episode(
                title="第1期", url="https://example.invalid/1.m3u8",
                direct=True)]},
        )
        briefs = app._briefs_from_titles(
            [title], "现在就出发第四季", 12, [{"id": "test"}],
            persist=False)
        self.assertEqual(len(briefs), 1)
        ordered = app._search_order(briefs, "现在就出发第四季")
        self.assertEqual([b["title"] for b in ordered],
                         ["现在就出发 第4季"])


if __name__ == "__main__":
    unittest.main()
