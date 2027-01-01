import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))
import app


class LineSeasonTitleTests(unittest.TestCase):
    def test_line_label_season_and_title_conflict_removed(self):
        line = "custom_edf963fb60::懂片帝｜第7季"
        self.assertEqual(app._line_label_season(line), 7)
        self.assertEqual(app._line_label_season("src::懂片帝"), 0)
        self.assertEqual(app._title_without_season("向往的生活 第1季"),
                         "向往的生活")
        self.assertEqual(
            app._display_title_for_line("向往的生活 第1季", line, True),
            "向往的生活")

    def test_old_wall_cache_season_conflict_is_detected(self):
        self.assertTrue(app._wall_season_conflict_title(
            "懂片帝｜第7季｜向往的生活 第1季"))
        self.assertFalse(app._wall_season_conflict_title(
            "懂片帝｜第7季｜向往的生活"))
        self.assertFalse(app._wall_season_conflict_title(
            "懂片帝｜第1季｜向往的生活 第1季"))

    def test_line_card_and_play_info_use_season_7(self):
        brief = {
            "guid": "og-test", "title": "向往的生活 第1季",
            "type_name": "综艺", "year": "2026", "overview": "",
            "remarks": "全12集",
            "poster": "", "lines": {
                "custom_edf963fb60::懂片帝｜第7季": [
                    {"url": "https://example.invalid/7-1.m3u8",
                     "direct": True}]},
        }
        line = "custom_edf963fb60::懂片帝｜第7季"
        with patch.object(app, "_line_episode_count", return_value=1), \
                patch.object(app, "_register_line_media"):
            row = app._vod_line_card(
                brief, line, 0, "fnmedia-line-folder:og-test",
                base_row={"posters": "", "episode_number": 0})
        self.assertIn("第7季", row["title"])
        self.assertNotIn("第1季", row["title"])
        self.assertTrue(row["title"].endswith("向往的生活"))
        self.assertEqual(row["season_number"], 7)


if __name__ == "__main__":
    unittest.main()
