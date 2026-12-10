"""线路墙磁盘缓存的新提交失效契约（2026-12-10）。

线上现象：guard/xinmo 首轮 20–30s 才返回、缺年份归并要等第二批搜索落库，
墙行快照（state/line_folders.json）却是请求那一刻投影的；之后 6h TTL 内
直接命中旧快照，用户看到「线路墙还是没有 TVBox 线路」。

契约：
1) 缓存记快照当时的源线数 ``lines``；
2) store 里该片线路**变多**时缓存判过期，重投影墙行并写新快照；
3) 线路变少/缺失不判过期（源临时失败不得把用户可用的墙抖没）。
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(os.environ.get("FNM_REPO_ROOT") or Path(__file__).resolve().parents[1])
for p in (ROOT / "proxy", ROOT / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import app as appmod  # noqa: E402


class WallCacheSupersededTests(unittest.TestCase):
    def test_store_grew_marks_cache_stale(self):
        rec = {"lines": 2, "list": [{"title": "a"}]}
        brief = {"lines": {"l1": [{}], "l2": [{}], "l3": [{}]}}
        with patch.object(appmod.store, "get_title_by_guid", return_value=brief):
            self.assertTrue(appmod._wall_cache_superseded("g", rec))

    def test_same_count_is_fresh(self):
        rec = {"lines": 3}
        with patch.object(appmod.store, "get_title_by_guid",
                          return_value={"lines": {"a": [{}], "b": [{}], "c": [{}]}}):
            self.assertFalse(appmod._wall_cache_superseded("g", rec))

    def test_store_shrank_is_fresh(self):
        # 源被删/失败导致线变少：旧墙继续用到 TTL/手动刷新，不抖动。
        rec = {"lines": 5}
        with patch.object(appmod.store, "get_title_by_guid",
                          return_value={"lines": {"a": [{}]}}):
            self.assertFalse(appmod._wall_cache_superseded("g", rec))

    def test_missing_store_brief_is_fresh(self):
        with patch.object(appmod.store, "get_title_by_guid", return_value=None):
            self.assertFalse(appmod._wall_cache_superseded("g", {"lines": 4}))

    def test_legacy_record_without_lines(self):
        # 老快照没有 lines 字段（=0）：store 有任意线就重投影一次并补写新形状。
        with patch.object(appmod.store, "get_title_by_guid",
                          return_value={"lines": {"a": [{}]}}):
            self.assertTrue(appmod._wall_cache_superseded("g", {"total": 1}))

    def test_put_records_line_count(self):
        with tempfile.TemporaryDirectory() as td,                 patch.object(appmod, "_wall_cache_enabled", lambda: True),                 patch.object(appmod, "_FOLDERS_WALL_PATH",
                             Path(td) / "line_folders.json"):
            appmod._wall_cache_put("g", "片", 2, [{"title": "卡"}], "Movie", lines=7)
            rec = appmod._wall_cache_get("g")
            self.assertEqual(rec.get("lines"), 7)
            self.assertEqual(rec.get("total"), 2)
            raw = json.loads((Path(td) / "line_folders.json").read_text("utf-8"))
            self.assertEqual(raw["g"]["lines"], 7)

    def test_dedupe_same_display_name(self):
        # s360 与 custom_ba10… 都显示「360资源」：按优先级排序后只留第一张。
        rows = [{"title": "360资源｜片"}, {"title": "优酷资源｜片"},
                {"title": "360资源｜片"}, {"title": "优酷资源｜片"}]
        out = appmod._dedupe_wall_rows(rows)
        self.assertEqual([r["title"] for r in out],
                         ["360资源｜片", "优酷资源｜片"])

    def test_dedupe_keeps_untitled_rows(self):
        rows = [{"title": ""}, {}, {"title": "A"}, {"title": "A"}]
        self.assertEqual(len(appmod._dedupe_wall_rows(rows)), 3)

    def test_put_defaults_lines_zero(self):
        with tempfile.TemporaryDirectory() as td,                 patch.object(appmod, "_wall_cache_enabled", lambda: True),                 patch.object(appmod, "_FOLDERS_WALL_PATH",
                             Path(td) / "line_folders.json"):
            appmod._wall_cache_put("g", "片", 1, [{"title": "卡"}], "TV")
            self.assertEqual(appmod._wall_cache_get("g").get("lines"), 0)


if __name__ == "__main__":
    unittest.main()
