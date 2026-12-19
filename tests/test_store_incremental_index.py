"""Store incremental index must equal a full rebuild after every mutation."""
import copy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))
import providers
import store


def _snapshot(db):
    return {
        "ep": copy.deepcopy(db._ep_index),
        "media": copy.deepcopy(db._media_index),
        "t4g": copy.deepcopy(db._t4_episode_guids),
        "seasons": copy.deepcopy(db._season_index),
        "t4s": copy.deepcopy(db._t4_seasons),
    }


def _ep(title, url, **kw):
    return dict({"title": title, "url": url, "direct": True}, **kw)


class IncrementalIndexTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = store.Store(Path(self.tmp.name) / "titles.json")

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def assertSynced(self):
        inc = _snapshot(self.db)
        self.assertFalse(self.db._index_dirty)
        self.db._rebuild_index()
        full = _snapshot(self.db)
        self.assertEqual(inc, full)
        # keep the full rebuild; the next mutation starts from a live index again
        self.db._index_dirty = False

    def test_merged_titles_update_drop_lines_and_remove_source(self):
        b1 = {"guid": "g1", "title": "A", "locator": {}, "lines": {
            "s1::a": [_ep("E1", "https://x/a1.m3u8"), _ep("E2", "https://x/a2.m3u8")],
            "s2::b": [_ep("E1", "https://x/b1.m3u8")]}}
        b2 = {"guid": "g2", "title": "B", "locator": {}, "lines": {
            "s1::a": [_ep("E1", "https://x/c1.m3u8")]}}
        self.db.remember_merged([b1, b2])
        self.assertSynced()
        self.assertIn(store.media_guid("g1"), self.db._media_index)
        self.assertEqual(self.db.best_line("g1"), "s1::a")

        # Drop the default line -> default and eps must move to s2::b.
        b1b = {"guid": "g1", "title": "A", "locator": {}, "lines": {
            "s2::b": [_ep("E1", "https://x/b1.m3u8"), _ep("E2", "https://x/b2.m3u8")]}}
        self.db.remember_merged([b1b])
        self.assertSynced()
        self.assertEqual(self.db.best_line("g1"), "s2::b")
        self.assertEqual(self.db.episode_count("g1"), 2)

        # Drop one source entirely.
        self.assertEqual(self.db.remove_source("s2"), 1)
        self.assertSynced()
        self.assertIn("g1", self.db._titles)
        self.assertIsNone(self.db.best_line("g1"))
        self.assertFalse(any(ep.get("online_guid") == "g1"
                             for ep in self.db._ep_index.values()))
        self.assertTrue(self.db.media_guid_known(store.media_guid("g2")))

        self.assertTrue(self.db.remove_title("g2"))
        self.assertSynced()
        self.assertFalse(self.db.media_guid_known(store.media_guid("g2")))

    def test_t4_replace_and_remove(self):
        t4_brief = {"guid": "t4g", "title": "T4Show",
                    "locator": {"kind": "t4", "source_id": "s1", "vod_id": "v1"},
                    "lines": {"s1::a": [
                        _ep("第1集", "https://x/t41.m3u8", t4=True),
                        _ep("第2集", "https://x/t42.m3u8", t4=True)]}}
        self.db.remember_merged([t4_brief])
        self.assertSynced()
        self.assertEqual(len(self.db._t4_episode_guids["t4g"]), 2)
        first = self.db._t4_episode_guids["t4g"][0]
        self.assertTrue(self.db.media_guid_known(store.ep_media_guid(first, "")))

        title = providers.OnlineTitle(
            provider="s1", vod_id="v1", title="T4Show", type_name="剧", year="2024",
            area="", updated="", remarks="", score="", poster="", overview="",
            actor="", director="",
            sources={"s1::a": [
                providers.Episode("第1集", "https://x/t41.m3u8", True, t4=True),
                providers.Episode("第2集", "https://x/t42.m3u8", True, t4=True),
                providers.Episode("第3集", "https://x/t43.m3u8", True, t4=True)],
                "sx::c": [
                providers.Episode("第1集", "https://x/t4c1.m3u8", True, t4=True)]},
            locator={"kind": "t4", "source_id": "s1", "vod_id": "v1"})
        self.db.replace_t4_detail("t4g", title)
        self.assertSynced()
        self.assertEqual(len(self.db._t4_episode_guids["t4g"]), 3)
        self.assertEqual(self.db._t4_rows(self.db._titles["t4g"])[0]["per"].keys(),
                         {"s1::a", "sx::c"})

        self.assertTrue(self.db.remove_title("t4g"))
        self.assertSynced()
        self.assertNotIn("t4g", self.db._t4_episode_guids)
        self.assertNotIn("t4g", self.db._t4_seasons)
        self.assertFalse(any(v.get("online_guid") == "t4g"
                             for v in self.db._season_index.values()))

    def test_remember_titles_and_detail(self):
        t = providers.OnlineTitle(
            provider="s1", vod_id="9", title="Show", type_name="剧", year="2024",
            area="", updated="", remarks="", score="", poster="", overview="",
            actor="", director="",
            sources={"s1::a": [providers.Episode("E1", "https://x/1.m3u8", True)]})
        self.db.remember_titles([t])
        self.assertSynced()
        g = store.make_guid(t)
        self.assertTrue(self.db.media_guid_known(store.media_guid(g)))
        self.db.remember_detail(t)
        self.assertSynced()

    def test_prune_drops_index_entries(self):
        with patch.object(store, "_cache_cfg", return_value=(3, 0, 0)):
            for i in range(5):
                self.db.remember_merged([{
                    "guid": f"p{i}", "title": f"P{i}", "locator": {},
                    "lines": {"s1::a": [_ep("E1", f"https://x/{i}.m3u8")]}}])
                self.assertSynced()
            self.assertEqual(set(self.db._titles), {"p2", "p3", "p4"})
            self.assertFalse(self.db.media_guid_known(store.media_guid("p0")))
            self.assertFalse(self.db.media_guid_known(store.media_guid("p1")))


if __name__ == "__main__":
    unittest.main()
