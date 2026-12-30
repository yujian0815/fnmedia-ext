#!/usr/bin/env python3
"""红果 short-drama detail merges all upstream seasons (#197)."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "proxy" / "assets" / "hongguo-resolver"))

from resolver.drivers.hongguo_web import HongguoWebDriver  # noqa: E402


class HongguoSeasonMergeTests(unittest.TestCase):
    def setUp(self):
        self.driver = HongguoWebDriver(
            "hg", {"base": "http://hg.test", "source": "hongguo"})
        self.calls = []

        def fake_get(path, **params):
            self.calls.append((path, params))
            if path == "/api/detail":
                sid = str(params.get("id"))
                if sid == "100":
                    return {
                        "id": "100", "title": "某剧 第二季",
                        "episodes": [
                            {"id": "e21", "name": "第1集"},
                            {"id": "e22", "name": "第2集"}],
                        "seasons": [],
                    }
                if sid == "101":
                    return {
                        "id": "101", "title": "某剧 第一季",
                        "episodes": [
                            {"id": "e11", "name": "第1集"},
                            {"id": "e12", "name": "第2集"}],
                        "seasons": [],
                    }
            if path == "/seasons":
                return {
                    "series_id": "100", "season": 2,
                    "seasons": [
                        {"series_id": "101", "title": "某剧 第一季",
                         "season": 1, "score": 90}],
                }
            if path == "/api/play":
                return {"url": "/media/" + str(params.get("id")) + ".mp4",
                        "type": "mp4"}
            raise AssertionError(f"unexpected {path}")

        self.driver._get = fake_get

    def test_detail_merges_other_seasons_in_order(self):
        detail = self.driver.detail("100")
        self.assertEqual(
            [ep.title for ep in detail.episodes],
            ["第1季 第1集", "第1季 第2集",
             "第2季 第1集", "第2季 第2集"])
        self.assertEqual(
            [ep.play_ref for ep in detail.episodes],
            ["101:e11", "101:e12", "100:e21", "100:e22"])
        self.assertEqual(detail.remarks, "共 4 集")
        self.assertEqual(detail.extra["merged_seasons"], [1, 2])

    def test_composite_play_ref_resolves_owner_series(self):
        playback = self.driver.resolve_stream("100", "101:e11")
        self.assertIn("/media/e11.mp4", playback["manifest"])
        play_calls = [params for path, params in self.calls
                      if path == "/api/play"]
        self.assertEqual(play_calls[-1]["sid"], "101")
        self.assertEqual(play_calls[-1]["id"], "e11")

    def test_single_season_detail_keeps_plain_refs(self):
        self.driver._get = lambda path, **params: (
            {"id": "200", "title": "单季剧",
             "episodes": [{"id": "e1", "name": "第1集"}],
             "seasons": []}
            if path == "/api/detail" else
            ({"series_id": "200", "season": 1, "seasons": []}
             if path == "/seasons" else
             (_ for _ in ()).throw(AssertionError(path))))
        detail = self.driver.detail("200")
        self.assertEqual([ep.play_ref for ep in detail.episodes], ["e1"])
        self.assertEqual(detail.episodes[0].title, "第1集")


if __name__ == "__main__":
    unittest.main()
