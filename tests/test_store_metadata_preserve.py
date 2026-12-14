"""聚合/补线写回 store 时不得冲掉详情元数据（#146 回归）。

背景：`remember_merged` 旧实现是整包替换，`_aggregate_folder_briefs` 产出的
最小 brief（只有片名/年份/线路）会把详情里的简介、演员、评分、海报以及 t4 已
加载的 locator 一起冲掉，现象是详情页简介变空、播放页元数据丢失。
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "proxy"))

import store as storemod  # noqa: E402

GUID = "og-metadata-preserve"


def _rich_title() -> dict:
    return {
        "guid": GUID,
        "title": "测试剧",
        "year": "2024",
        "overview": "原有简介",
        "actor": "原有主演",
        "director": "原有导演",
        "score": "8.5",
        "poster": "http://img.test/a.jpg",
        "locator": {"kind": "t4", "source_id": "t4_x", "vod_id": "movie-1",
                    "content_key": "movie-1", "loaded_at": 1234.5},
        "lines": {"alpha::m3u8": [{"ep_name": "第01集", "url": "http://a/1.m3u8"}]},
    }


def _aggregate_brief() -> dict:
    return {
        "guid": GUID,
        "title": "测试剧",
        "year": "2024",
        "overview": "",
        "locator": {"kind": "cms"},
        "lines": {
            "alpha::m3u8": [{"ep_name": "第01集", "url": "http://a/1.m3u8"}],
            "beta::m3u8": [{"ep_name": "第01集", "url": "http://b/1.m3u8"}],
        },
    }


class RememberMergedPreserveTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="fnmedia-meta-")
        self.addCleanup(self.temp.cleanup)
        patcher = patch.object(storemod, "_STATE",
                               Path(self.temp.name) / "titles.json")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.store = storemod.Store()
        self.addCleanup(self.store.close)
        self.store.remember_merged([_rich_title()])

    def test_aggregate_brief_does_not_erase_detail_metadata(self):
        self.store.remember_merged([_aggregate_brief()])
        rec = self.store.get_title_by_guid(GUID)
        self.assertEqual(rec["overview"], "原有简介")
        self.assertEqual(rec["actor"], "原有主演")
        self.assertEqual(rec["director"], "原有导演")
        self.assertEqual(rec["score"], "8.5")

    def test_aggregate_brief_keeps_t4_locator_loaded_at(self):
        self.store.remember_merged([_aggregate_brief()])
        rec = self.store.get_title_by_guid(GUID)
        self.assertEqual(rec["locator"]["loaded_at"], 1234.5)
        self.assertEqual(rec["locator"]["kind"], "t4")

    def test_aggregate_brief_still_merges_new_lines(self):
        self.store.remember_merged([_aggregate_brief()])
        rec = self.store.get_title_by_guid(GUID)
        self.assertIn("beta::m3u8", rec["lines"])

    def test_aggregate_brief_cannot_clear_metadata_with_empty_values(self):
        brief = _aggregate_brief()
        brief["overview"] = ""
        brief["actor"] = ""
        self.store.remember_merged([brief])
        rec = self.store.get_title_by_guid(GUID)
        self.assertEqual(rec["overview"], "原有简介")
        self.assertEqual(rec["actor"], "原有主演")


class MergeSourceResultsPreserveTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="fnmedia-meta2-")
        self.addCleanup(self.temp.cleanup)
        patcher = patch.object(storemod, "_STATE",
                               Path(self.temp.name) / "titles.json")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.store = storemod.Store()
        self.addCleanup(self.store.close)
        self.store.remember_merged([_rich_title()])

    def test_metadata_brief_does_not_erase_overview(self):
        brief = _aggregate_brief()
        alpha_lines = {"alpha::m3u8": brief["lines"]["alpha::m3u8"]}
        beta_lines = {"beta::m3u8": brief["lines"]["beta::m3u8"]}
        self.store.merge_source_results(
            GUID, "hash-1", "complete", 1, brief,
            {"alpha": {"status": storemod.STATUS_SUCCESS_ROWS,
                       "lines": alpha_lines},
             "beta": {"status": storemod.STATUS_SUCCESS_ROWS,
                      "lines": beta_lines}},
            reason="test")
        rec = self.store.get_title_by_guid(GUID)
        self.assertEqual(rec["overview"], "原有简介")
        self.assertIn("beta::m3u8", rec["lines"])


if __name__ == "__main__":
    unittest.main()
