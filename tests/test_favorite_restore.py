"""issue #180：更新/重启后收藏夹仍应展示持久化的在线收藏。

在线 titles 只在内存/榜单缓存中；state/marks.json 跨升级保留。旧实现只从
store/chart 取元信息，titles 被裁剪后收藏卡返回 None，收藏栏数量与条目
一起消失。这里覆盖元信息兜底与无元信息旧记录的兼容行为。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import app as appmod  # noqa: E402


class FavoriteFallbackTests(unittest.TestCase):
    def _patches(self, brief=None, chart=False):
        return (
            patch.object(appmod.store, "get_title_by_guid", return_value=brief),
            patch.object(appmod.chart_cache, "is_chart_guid",
                         return_value=chart),
            patch.object(appmod.marks, "is_favorite", return_value=False),
            patch.object(appmod.marks, "is_watched", return_value=False),
        )

    def test_falls_back_to_saved_record_when_title_missing(self):
        rec = {
            "guid": "3d8bea9ac036429db18854bbd662ffc3",
            "title": "闪婚老公动了心",
            "type": "TV",
            "poster": "https://img.example/poster.jpg",
            "year": "2026",
            "remarks": "全84集",
            "ancestor_name": "🌐在线资源",
        }
        ps = self._patches(brief=None, chart=False)
        with ps[0], ps[1], ps[2], ps[3]:
            row = appmod._favorite_card(rec)
        self.assertIsNotNone(row)
        self.assertEqual(row["guid"], rec["guid"])
        self.assertEqual(row["title"], "【在线】闪婚老公动了心 ·全84集")
        self.assertEqual(row["type"], "TV")
        self.assertEqual(row["release_date"], "2026")
        self.assertEqual(row["number_of_seasons"], 1)
        self.assertTrue(row["poster"].startswith("/v/api/v1/sys/img/online/"))

    def test_movie_type_kept_from_saved_record(self):
        rec = {
            "guid": "movie-guid",
            "title": "红辣椒",
            "type": "Movie",
            "poster": "",
            "year": "2006",
            "remarks": "",
        }
        ps = self._patches()
        with ps[0], ps[1], ps[2], ps[3]:
            row = appmod._favorite_card(rec)
        self.assertIsNotNone(row)
        self.assertEqual(row["type"], "Movie")
        self.assertEqual(row["number_of_seasons"], 0)

    def test_live_brief_takes_priority_over_saved_record(self):
        brief = {
            "guid": "g-live",
            "title": "在线片名",
            "type_name": "电影",
            "year": "2025",
            "remarks": "",
            "poster": "",
        }
        rec = {"guid": "g-live", "title": "旧缓存片名", "type": "TV"}
        ps = self._patches(brief=brief, chart=False)
        with ps[0], ps[1], ps[2], ps[3]:
            row = appmod._favorite_card(rec)
        self.assertIsNotNone(row)
        self.assertIn("在线片名", row["title"])
        self.assertEqual(row["type"], "Movie")

    def test_old_record_without_metadata_still_skipped(self):
        rec = {"guid": "legacy-guid", "ts": 1}
        ps = self._patches(brief=None, chart=False)
        with ps[0], ps[1], ps[2], ps[3]:
            self.assertIsNone(appmod._favorite_card(rec))


if __name__ == "__main__":
    unittest.main()
