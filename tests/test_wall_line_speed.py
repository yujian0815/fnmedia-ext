"""线路墙速度角标（本片每线路实测延迟/吞吐）契约。

产品需求：用户要知道「这条线到底快不快」，希望墙里能直接看到速度。
约束：角标只读已有实测证据（播放分片吞吐 / 竞速与预热探到的起播延迟 /
源级健康画像），绝不为了显示速度新增任何探测、预热或阻塞。

契约：
1) linepredict 记每条被真实探测过的线（跨集聚合），并带 TTL；
2) 有真实播放吞吐优先显示吞吐（⚡3.4MB/s），否则显示实测延迟（⚡1.20s / 🕒4.20s）；
3) 都没有时退回源级健康平均延迟（⚡均1.20s），仍无则不显示；
4) 角标不参与同名去重，避免重复卡复活；
5) 角标只影响卡片标题文本，不改 guid/线路身份与播放行为。
"""
import os
import sys
import json
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(os.environ.get("FNM_REPO_ROOT") or Path(__file__).resolve().parents[1])
for p in (ROOT / "proxy", ROOT / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import app as appmod  # noqa: E402
import client as clientmod  # noqa: E402
import linepredict  # noqa: E402


class LineLatencyMemoryTests(unittest.TestCase):
    def setUp(self):
        linepredict.reset()

    def tearDown(self):
        linepredict.reset()

    def test_record_and_read(self):
        linepredict.record_line_latency("og1", 0, "cms::a", 1.25)
        self.assertAlmostEqual(linepredict.line_latency("og1", 0, "cms::a"), 1.25)

    def test_rejects_absurd_latency(self):
        linepredict.record_line_latency("og1", 0, "cms::a", 0)
        linepredict.record_line_latency("og1", 0, "cms::a", 999)
        self.assertIsNone(linepredict.line_latency("og1", 0, "cms::a"))

    def test_ttl_expiry(self):
        linepredict.record_line_latency("og1", 0, "cms::a", 0.8)
        key = linepredict._linelat_key("og1", 0, "cms::a")
        old = time.time() - linepredict._LINELAT_TTL - 5
        linepredict._LINELAT[key] = (old, 0.8)
        self.assertIsNone(linepredict.line_latency("og1", 0, "cms::a"))

    def test_title_speed_prefers_latency_then_throughput(self):
        linepredict.record_line_latency("og1", 0, "cms::a", 2.0)
        ev = linepredict.title_line_speed("og1", "cms::a")
        self.assertEqual(ev[0], "latency")
        self.assertAlmostEqual(ev[1], 2.0)
        linepredict.record_seg("og1", 3, "cms::a", 1.0, nbytes=3 * 1024 * 1024)
        ev = linepredict.title_line_speed("og1", "cms::a")
        self.assertEqual(ev[0], "rate")
        self.assertAlmostEqual(ev[1], 3 * 1024 * 1024)

    def test_title_speed_aggregates_across_episodes(self):
        linepredict.record_line_latency("og1", 2, "cms::a", 5.0)
        linepredict.record_line_latency("og1", 7, "cms::a", 0.9)
        ev = linepredict.title_line_speed("og1", "cms::a")
        self.assertEqual(ev[0], "latency")
        self.assertAlmostEqual(ev[1], 0.9)  # 取最快的一集作证据
        self.assertIsNone(linepredict.title_line_speed("og2", "cms::a"))


class SpeedBadgeTests(unittest.TestCase):
    def setUp(self):
        linepredict.reset()

    def tearDown(self):
        linepredict.reset()

    def test_empty_when_unmeasured(self):
        with patch.object(appmod.sourcehealth, "stats", return_value={}):
            self.assertEqual(appmod._line_speed_badge("og1", "cms::a"), "")

    def test_fast_latency_badge(self):
        linepredict.record_line_latency("og1", 0, "cms::a", 0.75)
        self.assertEqual(appmod._line_speed_badge("og1", "cms::a"), "⚡0.75s · ")

    def test_slow_latency_badge(self):
        linepredict.record_line_latency("og1", 0, "cms::a", 4.2)
        self.assertEqual(appmod._line_speed_badge("og1", "cms::a"), "🕒4.20s · ")

    def test_throughput_badge(self):
        linepredict.record_seg("og1", 0, "cms::a", 0.5, nbytes=1700000)
        self.assertEqual(appmod._line_speed_badge("og1", "cms::a"), "⚡3.2MB/s · ")

    def test_source_level_fallback(self):
        with patch.object(appmod.sourcehealth, "stats",
                          return_value={"samples": 5, "avg_latency": 1.1}):
            self.assertEqual(appmod._line_speed_badge("og1", "cms::a"), "⚡均1.10s · ")

    def test_source_fallback_needs_samples(self):
        with patch.object(appmod.sourcehealth, "stats",
                          return_value={"samples": 1, "avg_latency": 1.1}):
            self.assertEqual(appmod._line_speed_badge("og1", "cms::a"), "")

    def test_badge_stripped_from_dedupe_key(self):
        self.assertEqual(appmod._wall_speed_title("⚡1.20s · 360资源｜片名"),
                         "360资源｜片名")
        self.assertEqual(appmod._wall_speed_title("🕒均2.30s · 360资源｜片名"),
                         "360资源｜片名")
        self.assertEqual(appmod._wall_speed_title("⚡3.4MB/s · 360资源｜片名"),
                         "360资源｜片名")
        self.assertEqual(appmod._wall_speed_title("360资源｜片名"), "360资源｜片名")

    def test_same_source_name_still_deduped_with_badges(self):
        rows = [{"title": "⚡0.80s · 360资源｜片名"},
                {"title": "🕒4.00s · 360资源｜片名"},
                {"title": "⚡1.00s · 优酷｜片名"}]
        out = appmod._dedupe_wall_rows(rows)
        self.assertEqual(len(out), 2)
        self.assertEqual(out[0]["title"], "⚡0.80s · 360资源｜片名")

    def test_wall_card_title_carries_badge(self):
        linepredict.record_line_latency("og9", 0, "cms::a", 0.9)
        brief = {"guid": "og9", "title": "测试片", "type": "Movie",
                 "poster": "", "overview": "", "lines": {"cms::a": [{}]}}
        fake = {"guid": "x", "title": "测试片", "posters": "", "type": "TV"}
        with patch.object(appmod.inj, "detail_item", return_value=dict(fake)), \
                patch.object(appmod.inj, "is_tv", return_value=False):
            row = appmod._vod_line_card(brief, "cms::a", 0, "parent")
        self.assertTrue(row["title"].startswith("⚡0.90s · "))
        self.assertTrue(row["title"].endswith("cms｜测试片"))


class WallOrderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        linepredict.reset()

    def tearDown(self):
        linepredict.reset()

    def test_speed_key_prefers_faster_evidence(self):
        with patch.object(appmod.sourcehealth, "stats", return_value={}):
            self.assertEqual(appmod._wall_line_speed_key("og1", "cms::a"), (3, 0.0))
            linepredict.record_line_latency("og1", 0, "cms::a", 2.0)
            linepredict.record_line_latency("og1", 0, "cms::b", 0.8)
            self.assertEqual(appmod._wall_line_speed_key("og1", "cms::b"), (1, 0.8))
            self.assertLess(appmod._wall_line_speed_key("og1", "cms::b"),
                            appmod._wall_line_speed_key("og1", "cms::a"))
            linepredict.record_seg("og1", 0, "cms::a", 1.0, nbytes=3 * 1024 * 1024)
            linepredict.record_seg("og1", 0, "cms::c", 1.0, nbytes=1024 * 1024)
            self.assertLess(appmod._wall_line_speed_key("og1", "cms::a"),
                            appmod._wall_line_speed_key("og1", "cms::c"))
            self.assertLess(appmod._wall_line_speed_key("og1", "cms::a"),
                            appmod._wall_line_speed_key("og1", "cms::b"))

    def test_source_health_fallback_ordered(self):
        def _st(key):
            return {"samples": 5, "avg_latency": 1.1} if "fast" in key else {
                "samples": 5, "avg_latency": 3.5} if "slow" in key else {}
        with patch.object(appmod.sourcehealth, "stats", side_effect=_st):
            self.assertLess(appmod._wall_line_speed_key("og1", "fast::a"),
                            appmod._wall_line_speed_key("og1", "slow::a"))
            self.assertLess(appmod._wall_line_speed_key("og1", "slow::a"),
                            appmod._wall_line_speed_key("og1", "unknown::a"))

    async def test_wall_cards_sorted_fastest_first(self):
        from tests.test_vod_line_folders import brief, target
        b = brief()
        lines = {"slow::a": [{"title": "正片", "url": "https://a.test/v.m3u8", "direct": True}],
                 "fast::b": [{"title": "正片", "url": "https://b.test/v.m3u8", "direct": True}],
                 "mid::c": [{"title": "正片", "url": "https://c.test/v.m3u8", "direct": True}]}
        b["lines"] = lines
        tgts = [target("slow::a"), target("fast::b"), target("mid::c")]
        linepredict.record_line_latency("og", 0, "slow::a", 4.0)
        linepredict.record_line_latency("og", 0, "fast::b", 0.6)
        linepredict.record_line_latency("og", 0, "mid::c", 1.5)
        patches = [
            patch.object(appmod.store, "get_title_by_guid", return_value=b),
            patch.object(appmod.store, "target_lines", return_value=tgts),
            patch.object(appmod.store, "tv_episode_guids", return_value=[]),
            patch.object(appmod, "_start_folder_bind", return_value=None),
            patch.object(appmod, "_xiaoya_available", return_value=False),
            patch.object(appmod, "_vod_pansou_card", return_value=None),
            patch.object(appmod, "_XIAOYA_MAN_EPS", {}),
            patch.object(appmod, "_PANSOU_MEDIA_MAP", {}),
            patch.object(appmod, "_FOLDER_SOURCE_SEEN", {"og": appmod._FOLDER_SOURCE_HASH}),
            patch.object(appmod, "_FOLDER_FULL_TASKS", {}),
            patch.object(appmod, "_wall_cooldown_ok", return_value=True),
            patch.object(appmod, "_wall_soft_used", return_value=0),
            patch.object(appmod, "_folder_sources_changed", return_value=False),
            patch.object(appmod.clientmod, "normalize_cards", new=lambda rows, c: rows),
        ]
        for p in patches:
            p.start()
        try:
            resp = await appmod._vod_line_folder("og", {}, clientmod.Client(kind="web"))
        finally:
            for p in reversed(patches):
                p.stop()
        rows = json.loads(resp.body)["data"]["list"]
        self.assertEqual(len(rows), 3)
        names = [r["title"] for r in rows]
        self.assertIn("fast｜", names[0])
        self.assertIn("mid｜", names[1])
        self.assertIn("slow｜", names[2])


if __name__ == "__main__":
    unittest.main()