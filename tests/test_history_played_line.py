"""Keep the played source even when it falls outside the six-line snapshot."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))
import history


class PlayedLineSnapshot(unittest.TestCase):
    def setUp(self):
        self.lines = {f"source{i}": [{"url": f"{i}-0"}, {"url": f"{i}-1"}]
                      for i in range(9)}
        self.brief = {"guid": "movie", "title": "title", "lines": self.lines}

    def test_movie_keeps_played_line_and_first_five(self):
        snap = history.build_snapshot(self.brief, line="source8")
        self.assertEqual(list(snap["lines"]), list(self.lines)[:5] + ["source8"])
        self.assertEqual(snap["lines"][snap["_line"]], [{"url": "8-0"}])
        self.assertEqual(len(self.lines), 9)
        self.assertEqual(len(self.lines["source8"]), 2)

    def test_series_uses_correct_episode_and_preserves_identity(self):
        ep = {"index": 1, "ep_guid": "hashed"}
        snap = history.build_snapshot(self.brief, "hashed", ep, line="source7")
        self.assertEqual(snap["_ep_guid"], "hashed")
        self.assertEqual(snap["_ep_index"], 1)
        self.assertEqual(snap["lines"]["source7"], [{"url": "7-1"}])
        self.assertEqual(len(snap["lines"]), 6)

    def test_missing_or_short_line_cannot_evict_a_valid_episode(self):
        self.lines["source8"] = [{"url": "wrong-episode"}]
        self.lines["source7"] = [{}, None]
        for line in ("source8", "source7", "unknown", "source2", ""):
            snap = history.build_snapshot(self.brief, "hashed", {"index": 1}, line)
            self.assertEqual(list(snap["lines"]), list(self.lines)[:6])

    def test_oversized_played_line_preserves_existing_fallbacks(self):
        self.lines["source8"] = [{"url": "x" * history._SNAPSHOT_MAX_BYTES}]
        snap = history.build_snapshot(self.brief, line="source8")
        self.assertEqual(list(snap["lines"]), list(self.lines)[:6])
        self.assertEqual(snap["_line"], "source8")
