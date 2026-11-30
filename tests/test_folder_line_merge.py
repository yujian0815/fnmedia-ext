"""二级目录线路合并 + 小雅手动线不被竞速覆盖的回归测试。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "proxy"))

import app as appmod  # noqa: E402


class FolderLineMergeTests(unittest.TestCase):
    def test_merge_unions_all_matched_sources(self):
        briefs = [
            {"title": "这一秒过火", "year": "2026",
             "lines": {"youku::ukyun": [{"n": 1}]}},
            {"title": "这一秒过火", "year": "2026",
             "lines": {"custom_a::x": [{"n": 1}, {"n": 2}]}},
            {"title": "这一秒过火", "year": "2026",
             "lines": {"custom_b::y": [{"n": 1}]}},
            {"title": "别的片", "year": "2026",
             "lines": {"custom_c::z": [{"n": 1}]}},
        ]
        merged = appmod._merge_folder_briefs("这一秒过火", "2026", briefs)
        self.assertIsNotNone(merged)
        self.assertEqual(set(merged["lines"]),
                         {"youku::ukyun", "custom_a::x", "custom_b::y"})

    def test_merge_keeps_longer_episode_list(self):
        briefs = [
            {"title": "片", "year": "2026", "lines": {"a::1": [{"n": 1}]}},
            {"title": "片", "year": "2026",
             "lines": {"a::1": [{"n": 1}, {"n": 2}, {"n": 3}]}},
        ]
        merged = appmod._merge_folder_briefs("片", "2026", briefs)
        self.assertEqual(len(merged["lines"]["a::1"]), 3)

    def test_merge_rejects_wrong_title(self):
        briefs = [{"title": "完全不同的片", "year": "2026",
                   "lines": {"a::1": [{"n": 1}]}}]
        self.assertIsNone(appmod._merge_folder_briefs("这一秒过火", "2026", briefs))

    def test_missing_year_target_rejects_multiple_known_years(self):
        briefs = [
            {"title": "片", "year": "2024", "lines": {"a::1": [{"n": 1}]}},
            {"title": "片", "year": "2026", "lines": {"b::1": [{"n": 1}]}},
        ]
        self.assertIsNone(appmod._merge_folder_briefs("片", "", briefs))
        self.assertTrue(appmod._folder_year_conflict("片", "", briefs))

    def test_missing_year_target_merges_only_unambiguous_version(self):
        briefs = [
            {"title": "片", "year": "2026", "lines": {"a::1": [{"n": 1}]}},
            {"title": "片", "year": "", "lines": {"b::1": [{"n": 1}]}},
        ]
        merged = appmod._merge_folder_briefs("片", "", briefs)
        self.assertEqual(merged["year"], "2026")
        self.assertEqual(set(merged["lines"]), {"a::1", "b::1"})
        self.assertEqual(set(appmod._merge_folder_briefs(
            "片", "", [dict(row, year="") for row in briefs])["lines"]),
            {"a::1", "b::1"})

    def test_title_suffix_is_a_known_year(self):
        briefs = [
            {"title": "片 2024", "year": "", "lines": {"a::1": [{"n": 1}]}},
            {"title": "片", "year": "2026", "lines": {"b::1": [{"n": 1}]}},
        ]
        self.assertIsNone(appmod._merge_folder_briefs("片", "", briefs))
        merged = appmod._merge_folder_briefs("片 2026", "", briefs)
        self.assertEqual(set(merged["lines"]), {"b::1"})


class XiaoyaManualNoAutoTests(unittest.TestCase):
    def test_xiaoya_manual_target_has_no_auto(self):
        target = {
            "url": "xiaoya://manual", "line": appmod.XIAOYA_LINE, "index": 0,
            "season": 1, "online_guid": "og", "ep_guid": "", "kind": "title",
            "headers": {}, "xsrc": True, "catvod": True,
            "play_from": "xiaoya:小雅资源", "m3u8": False,
            "_xiaoya_manual": True,
        }
        link = appmod._stream_play_link(target, "mg", None)
        self.assertNotIn("auto=1", link)
        self.assertIn("line=", link)

    def test_normal_line_still_has_auto(self):
        target = {"url": "https://cdn.test/v.m3u8", "line": "youku::ukm3u8",
                  "index": 0, "headers": {}}
        link = appmod._stream_play_link(target, "mg", None)
        self.assertIn("auto=1", link)


if __name__ == "__main__":
    unittest.main()