"""用户授权后的极速起播增强：动态线路状态、播放期搜索限流、下一集预取。"""
from __future__ import annotations

import asyncio
import os
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(os.environ.get("FNM_REPO_ROOT") or Path(__file__).resolve().parents[1])
for p in (ROOT / "proxy", ROOT / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import app as appmod
import live
import providers
import segprefetch


class LivePlayingTests(unittest.TestCase):
    def setUp(self):
        live.reset()

    def tearDown(self):
        live.reset()

    def test_playback_request_marks_playing(self):
        live.record("TrimMedia-Web", "127.0.0.1", "GET", "/v/x/seg", "", 200,
                    "local", title="测试", line="cms::a", stage="seg")
        self.assertTrue(live.is_playing())

    def test_browse_only_is_not_playing(self):
        live.record("TrimMedia-Web", "127.0.0.1", "GET", "/v/api/v1/item/x", "",
                    200, "local", title="测试", stage="detail")
        self.assertFalse(live.is_playing())

    def test_old_playback_session_expires(self):
        live.record("TrimMedia-Web", "127.0.0.1", "GET", "/v/x/seg", "", 200,
                    "local", title="测试", line="cms::a", stage="seg")
        with live._LOCK:
            for dev in live._DEVICES.values():
                dev["session"]["at"] = 1000.0
        self.assertFalse(live.is_playing(now=1000.0 + live.PLAYING_TTL + 1))


class LineStateBadgeTests(unittest.TestCase):
    def setUp(self):
        appmod._STARTUP_READY.clear()
        appmod._LINE_VERIFIED.clear()
        appmod._LINE_RESOLVING.clear()

    def tearDown(self):
        appmod._STARTUP_READY.clear()
        appmod._LINE_VERIFIED.clear()
        appmod._LINE_RESOLVING.clear()

    def test_ready_state_badge_when_startup_segment_cached(self):
        now = time.time()
        appmod._STARTUP_READY[("og1", "cms::a", 0)] = (now, "http://x/1.ts")
        with patch.object(appmod, "_line_is_bad", return_value=False), \
                patch.object(appmod.sourcehealth, "source_key_of", return_value=None), \
                patch.object(appmod.segprefetch, "ready", return_value=True):
            self.assertEqual(appmod._line_wall_state("og1", "cms::a", 0), "ready")
            self.assertEqual(appmod._line_speed_badge("og1", "cms::a", 0),
                             "🟢已就绪 · ")

    def test_ready_state_falls_back_after_segment_taken(self):
        appmod._STARTUP_READY[("og1", "cms::a", 0)] = (time.time(), "http://x/1.ts")
        with patch.object(appmod, "_line_is_bad", return_value=False), \
                patch.object(appmod.sourcehealth, "source_key_of", return_value=None), \
                patch.object(appmod.segprefetch, "ready", return_value=False):
            self.assertEqual(appmod._line_wall_state("og1", "cms::a", 0), "")

    def test_resolving_state_visible_until_end(self):
        cand = {"online_guid": "og1", "line": "drpy::a", "index": 0, "drpy": True}
        with patch.object(appmod, "_line_is_bad", return_value=False), \
                patch.object(appmod.sourcehealth, "source_key_of", return_value=None):
            self.assertTrue(appmod._line_resolving_begin(cand))
            self.assertEqual(appmod._line_wall_state("og1", "drpy::a", 0), "resolving")
            appmod._line_resolving_end(cand)
            self.assertEqual(appmod._line_wall_state("og1", "drpy::a", 0), "")

    def test_bad_state_takes_precedence_over_speed(self):
        appmod.linepredict.reset()
        appmod.linepredict.record_line_latency("og2", 0, "cms::a", 0.75)
        with patch.object(appmod, "_line_is_bad", return_value=True):
            self.assertEqual(appmod._line_wall_state("og2", "cms::a", 0), "bad")
            self.assertEqual(appmod._line_speed_badge("og2", "cms::a", 0),
                             "🔴暂不可用 · ⚡0.75s · ")
        appmod.linepredict.reset()

    def test_wall_speed_title_strips_state_and_speed(self):
        self.assertEqual(
            appmod._wall_speed_title("🟢已就绪 · ⚡0.80s · 360资源｜片名"),
            "360资源｜片名")
        self.assertEqual(
            appmod._wall_speed_title("🟡解析中 · 360资源｜片名"),
            "360资源｜片名")


class NextEpisodePrewarmTests(unittest.TestCase):
    def setUp(self):
        appmod._NEXT_EP_PREFETCH.clear()

    def tearDown(self):
        appmod._NEXT_EP_PREFETCH.clear()

    def test_next_episode_cand_requires_same_line_and_next_index(self):
        brief = {"guid": "og1", "title": "剧", "type": "TV"}
        ok = {"url": "http://x/2.m3u8", "line": "cms::a", "index": 1,
              "headers": {}, "title": "剧"}
        with patch.object(appmod.store, "get_title_by_guid", return_value=brief), \
                patch.object(appmod.inj, "is_tv", return_value=True), \
                patch.object(appmod.store, "resolve_episode", return_value=ok):
            cand = appmod._next_episode_cand(
                {"online_guid": "og1", "line": "cms::a", "index": 0,
                 "headers": {"User-Agent": "ua"}})
        self.assertIsNotNone(cand)
        self.assertEqual(cand["index"], 1)
        self.assertEqual(cand["online_guid"], "og1")
        self.assertEqual(cand["kind"], "episode")

    def test_next_episode_cand_rejects_out_of_range_clamp(self):
        brief = {"guid": "og1", "title": "剧", "type": "TV"}
        clamped = {"url": "http://x/last.m3u8", "line": "cms::a", "index": 5,
                   "headers": {}}
        with patch.object(appmod.store, "get_title_by_guid", return_value=brief), \
                patch.object(appmod.inj, "is_tv", return_value=True), \
                patch.object(appmod.store, "resolve_episode", return_value=clamped):
            self.assertIsNone(appmod._next_episode_cand(
                {"online_guid": "og1", "line": "cms::a", "index": 5}))

    def test_schedule_skips_ios_and_coalesces_duplicate(self):
        cand = {"url": "http://x/2.m3u8", "line": "cms::a", "index": 1,
                "online_guid": "og1", "headers": {}}
        started = []
        fake_req = SimpleNamespace()
        with patch.object(appmod, "_client_of",
                          return_value=SimpleNamespace(kind=appmod.clientmod.WEB)), \
                patch.object(appmod, "_next_episode_cand", return_value=cand), \
                patch.object(appmod, "_startup_direct", return_value=True), \
                patch.object(appmod, "_bg_task", side_effect=lambda c: started.append(c)):
            picked = {"online_guid": "og1", "line": "cms::a", "index": 0}
            appmod._schedule_next_episode_prewarm(picked, fake_req)
            appmod._schedule_next_episode_prewarm(picked, fake_req)
        self.assertEqual(len(started), 1)
        for coro in started:
            coro.close()
        with patch.object(appmod, "_client_of",
                          return_value=SimpleNamespace(kind=appmod.clientmod.IOS)), \
                patch.object(appmod, "_next_episode_cand", return_value=cand), \
                patch.object(appmod, "_startup_direct", return_value=True), \
                patch.object(appmod, "_bg_task", side_effect=lambda c: started.append(c)):
            appmod._schedule_next_episode_prewarm(
                {"online_guid": "og1", "line": "cms::a", "index": 0}, fake_req)
        self.assertEqual(len(started), 1)


class PlaybackSearchThrottleTests(unittest.IsolatedAsyncioTestCase):
    async def test_search_cms_limits_concurrency_during_playback(self):
        active = {"now": 0, "max": 0}

        async def fake_search(client, source, keyword):
            active["now"] += 1
            active["max"] = max(active["max"], active["now"])
            try:
                await asyncio.sleep(0.05)
                return []
            finally:
                active["now"] -= 1

        sources = [{"id": f"s{i}", "enabled": True,
                    "api": "http://example.invalid/api.php/provide/vod/"}
                   for i in range(30)]
        with patch.object(live, "is_playing", return_value=True), \
                patch.object(providers, "search_source",
                             new=AsyncMock(side_effect=fake_search)):
            await providers._search_cms("测试", sources, soft_timeout=0.8)
        self.assertGreater(active["max"], 1)
        self.assertLessEqual(active["max"], 24)


if __name__ == "__main__":
    unittest.main()
