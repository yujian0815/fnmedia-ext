"""T4 源接入二级线路墙：后台探测匹配 + 卡片身份直指 T4 集卡（不改 CMS 播放）。"""
from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import store as storemod
import t4_wall


SOURCE = {"id": "t4_demo", "name": "云霄T4", "kind": "t4", "enabled": True}
BRIEF = {"guid": "og-cms-1", "title": "两京十五日", "year": "2026", "type": "TV"}


def _cand(title="两京十五日", year="2026", vod_id="v1"):
    return SimpleNamespace(provider="t4:t4_demo", vod_id=vod_id, title=title,
                           year=year)


class FakeConfig:
    def __init__(self, sources=(SOURCE,), enabled=True):
        self._sources = list(sources)
        self._enabled = enabled

    def get(self):
        return {"t4_library_enabled": self._enabled}

    def peek(self):
        return self.get()

    def enabled_sources(self):
        return list(self._sources)


class FakeStore:
    """够 t4_wall 用的最小 store：guid 用真实的 storemod.make_guid 算。"""

    def __init__(self):
        self.titles = {}
        self.episodes = {}

    def get_title_by_guid(self, guid):
        return self.titles.get(guid)

    def remember_titles(self, briefs):
        out = []
        for title in briefs:
            guid = storemod.make_guid(title)
            self.titles[guid] = {"guid": guid, "title": title.title,
                                 "year": getattr(title, "year", ""), "lines": {}}
            out.append({"guid": guid})
        return out

    def load_detail(self, guid, episodes):
        self.titles[guid]["lines"] = {"高清线路1": [1]}
        self.episodes[guid] = episodes

    def tv_episode_guids(self, guid, regular_only=True):
        return [f"eg{i}" for i in range(int(self.episodes.get(guid, 0)))]


class T4WallProbeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        t4_wall.reset()
        self.store = FakeStore()
        self.cfg = FakeConfig()
        self.client = object()
        self.events = []

    async def asyncTearDown(self):
        t4_wall.reset()

    async def _probe(self, rows, episodes=13, with_lines=True, on_match=None):
        async def fake_search(client, source, keyword):
            self.events.append(keyword)
            return list(rows)

        async def ensure(client, guid):
            if with_lines:
                self.store.load_detail(guid, episodes)

        with patch.object(t4_wall.t4, "search", fake_search):
            started = t4_wall.kick(self.client, self.cfg, self.store, BRIEF,
                                   ensure, on_match)
            self.assertTrue(started)
            for _ in range(200):
                await asyncio.sleep(0.01)
                if t4_wall.cached(BRIEF["guid"], SOURCE["id"])[0]:
                    break
            else:
                self.fail("probe never finished")

    async def test_same_title_and_year_creates_card(self):
        hits = []
        await self._probe([_cand()], on_match=lambda: hits.append(1))
        found = t4_wall.matches(BRIEF["guid"])
        self.assertEqual(len(found), 1)
        info = found[0]
        self.assertEqual(info["source_id"], SOURCE["id"])
        self.assertEqual(info["source_name"], "云霄T4")
        self.assertEqual(info["year"], "2026")
        self.assertEqual(info["episodes"], 13)
        self.assertEqual(info["guid"], storemod.make_guid(_cand()))
        self.assertEqual(hits, [1])
        self.assertEqual(self.events, ["两京十五日"])

    async def test_second_view_uses_cache_and_does_not_search_again(self):
        await self._probe([_cand()])
        async def boom(*args, **kwargs):
            raise AssertionError("cached probe must not search again")
        with patch.object(t4_wall.t4, "search", boom):
            self.assertFalse(t4_wall.kick(self.client, self.cfg, self.store,
                                          BRIEF, None))

    async def test_year_conflict_has_no_card(self):
        await self._probe([_cand(year="2019")])
        self.assertEqual(t4_wall.matches(BRIEF["guid"]), [])
        self.assertTrue(t4_wall.cached(BRIEF["guid"], SOURCE["id"])[0])

    async def test_partial_title_is_not_a_match(self):
        await self._probe([_cand(title="两京十五日之风起沧州")])
        self.assertEqual(t4_wall.matches(BRIEF["guid"]), [])

    async def test_punctuation_difference_still_matches(self):
        await self._probe([_cand(title="两京·十五日")])
        self.assertEqual(len(t4_wall.matches(BRIEF["guid"])), 1)

    async def test_candidate_without_year_is_verified_by_detail(self):
        await self._probe([_cand(year="")])
        found = t4_wall.matches(BRIEF["guid"])
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["year"], "2026")

    async def test_detail_without_lines_gives_no_card(self):
        await self._probe([_cand()], with_lines=False)
        self.assertEqual(t4_wall.matches(BRIEF["guid"]), [])

    async def test_search_failure_is_negative_cached(self):
        async def boom(*args, **kwargs):
            raise RuntimeError("cloudflare")
        with patch.object(t4_wall.t4, "search", boom):
            self.assertTrue(t4_wall.kick(self.client, self.cfg, self.store,
                                          BRIEF, None))
            for _ in range(200):
                await asyncio.sleep(0.01)
                if t4_wall.cached(BRIEF["guid"], SOURCE["id"])[0]:
                    break
            else:
                self.fail("failed probe never settled")
        self.assertEqual(t4_wall.matches(BRIEF["guid"]), [])

    async def test_slow_search_timeout_is_not_negative_cached(self):
        async def slow(*args, **kwargs):
            raise asyncio.TimeoutError()
        with patch.object(t4_wall.t4, "search", slow):
            self.assertTrue(t4_wall.kick(self.client, self.cfg, self.store,
                                          BRIEF, None))
            key = (BRIEF["guid"], SOURCE["id"])
            for _ in range(200):
                await asyncio.sleep(0.01)
                if key not in t4_wall._INFLIGHT:
                    break
            else:
                self.fail("timed out probe never settled")
        self.assertFalse(t4_wall.cached(BRIEF["guid"], SOURCE["id"])[0])
        self.assertEqual(
            [s["id"] for s in t4_wall.pending_sources(self.cfg, BRIEF["guid"])],
            [SOURCE["id"]])

    async def test_slow_detail_timeout_is_not_negative_cached(self):
        async def fake_search(client, source, keyword):
            return [_cand()]

        async def slow_detail(client, guid):
            raise asyncio.TimeoutError()

        with patch.object(t4_wall.t4, "search", fake_search):
            self.assertTrue(t4_wall.kick(self.client, self.cfg, self.store,
                                          BRIEF, slow_detail))
            key = (BRIEF["guid"], SOURCE["id"])
            for _ in range(200):
                await asyncio.sleep(0.01)
                if key not in t4_wall._INFLIGHT:
                    break
            else:
                self.fail("timed out detail probe never settled")
        self.assertFalse(t4_wall.cached(BRIEF["guid"], SOURCE["id"])[0])

    async def test_disabled_t4_library_probes_nothing(self):
        cfg = FakeConfig(enabled=False)
        self.assertFalse(t4_wall.kick(self.client, cfg, self.store, BRIEF, None))


class T4WallCardIdentityTests(unittest.TestCase):
    """卡片的 media_guid 必须是 T4 集的 ep_media_guid(eg, "")，不能登记成 CMS 线。"""

    def setUp(self):
        import app as appmod
        self.appmod = appmod

    def test_card_media_guid_points_at_t4_episode(self):
        appmod = self.appmod
        og = "og-t4-1"
        tb = {"guid": og, "title": "两京十五日", "year": "2026",
              "type": "TV", "type_name": "电视剧",
              "lines": {"高清线路1": [{"title": "第1集", "url": "http://x/1.m3u8",
                                     "t4": True, "episode_key": "k1"},
                                    {"title": "第2集", "url": "http://x/2.m3u8",
                                     "t4": True, "episode_key": "k2"}]}}
        eg = "eg-t4-1"
        fake_store = SimpleNamespace(
            get_title_by_guid=lambda g: dict(tb) if g == og else None,
            tv_episode_guids=lambda g, regular_only=True: [eg, "eg-t4-2"],
            episode_guid_at=lambda g, i: [eg, "eg-t4-2"][i],
        )
        info = {"guid": og, "source_id": SOURCE["id"], "source_name": "云霄T4",
                "year": "2026", "episodes": 2}
        registered = []
        with patch.object(appmod, "store", fake_store), \
                patch.object(appmod, "_apply_marks", lambda row: row), \
                patch.object(appmod, "_register_line_media",
                             lambda *a, **k: registered.append(a)):
            row = appmod._t4_wall_card(BRIEF, info, 1, "og-cms-1")
        self.assertIsNotNone(row)
        self.assertEqual(row["media_guid"], storemod.ep_media_guid("eg-t4-2", ""))
        self.assertEqual(row["video_guid"], storemod.ep_video_guid("eg-t4-2", ""))
        self.assertEqual(registered, [])
        self.assertEqual(row["type"], "TV")
        self.assertEqual(row["number_of_episodes"], 2)
        self.assertEqual(row["episode_number"], 2)
        self.assertIn("云霄T4", row["title"])
        parsed = appmod._parse_line_item_parts(row["guid"])
        self.assertEqual(parsed, ("og-cms-1", "builtin-t4::云霄T4", 1, None))

    def test_movie_card_is_movie_type(self):
        appmod = self.appmod
        og = "og-t4-2"
        tb = {"guid": og, "title": "某电影", "year": "2025",
              "type": "Movie", "type_name": "电影",
              "lines": {"高清线路1": [{"url": "http://x/m.mp4", "t4": True}]}}
        fake_store = SimpleNamespace(
            get_title_by_guid=lambda g: dict(tb) if g == og else None,
            tv_episode_guids=lambda g, regular_only=True: [],
            episode_guid_at=lambda g, i: "eg-m",
        )
        info = {"guid": og, "source_id": SOURCE["id"], "source_name": "云霄T4"}
        with patch.object(appmod, "store", fake_store), \
                patch.object(appmod, "_apply_marks", lambda row: row):
            row = appmod._t4_wall_card({"guid": "og-cms-2", "title": "某电影",
                                        "type": "Movie"}, info, 9, "og-cms-2")
        self.assertEqual(row["media_guid"], storemod.ep_media_guid("eg-m", ""))
        self.assertEqual(row["type"], "Movie")
        self.assertEqual(row["episode_number"], 0)


if __name__ == "__main__":
    unittest.main()
