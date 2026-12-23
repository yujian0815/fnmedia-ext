"""线路墙按速度排序补齐（展示层探测）契约。

墙打开时对本片缺少速度证据的廉价直放线做有界并发探活（拿到首播延迟就登记），
用来让线路墙按实测速度快慢排序；单飞、上限 24 条、全局并发默认 12，
已有源级健康画像的源优先探测（死亡冷却沉底），
只影响墙排序与角标，不改选线/竞速/清单/分片。"""
import asyncio
import json
import os
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

ROOT = Path(os.environ.get("FNM_REPO_ROOT") or Path(__file__).resolve().parents[1])
for p in (ROOT / "proxy", ROOT / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import app as appmod  # noqa: E402
import client as clientmod  # noqa: E402
import linepredict  # noqa: E402


class _Base(unittest.IsolatedAsyncioTestCase):
    ENV = {"FNM_WALL_SPEED_PROBE_IN_TESTS": "1",
           "FNM_WALL_SPEED_CONCURRENCY": "3",
           "FNM_WALL_SPEED_WAIT": "0.05"}

    def setUp(self):
        linepredict.reset()
        appmod._wall_speed_reset()
        self._env = patch.dict(os.environ, self.ENV)
        self._env.start()

    def tearDown(self):
        appmod._wall_speed_reset()
        linepredict.reset()
        self._env.stop()


class CandidateTests(_Base):
    def test_skips_special_and_measured_lines(self):
        lines = [
            {"line": "a::direct", "url": "https://a/v.m3u8", "m3u8": True},
            {"line": "b::resolve", "url": "https://b/share", "resolve": True},
            {"line": "c::guard", "url": "https://c/v.m3u8", "guard": True},
            {"line": "d::xsrc", "url": "https://d/v", "xsrc": True},
            {"line": "e::dup", "url": "https://a/v.m3u8", "m3u8": True},
            {"line": "x::measured", "url": "https://x/v.m3u8", "m3u8": True},
        ]
        linepredict.record_line_latency("og", 0, "x::measured", 0.5)
        out = appmod._wall_speed_candidates("og", 2, "测试片", lines)
        self.assertEqual([c["line"] for c in out], ["a::direct", "e::dup"])
        self.assertEqual(out[0]["online_guid"], "og")
        self.assertEqual(out[0]["index"], 2)
        self.assertEqual(out[0]["title"], "测试片")

    def test_caps_lines_per_title(self):
        lines = [{"line": f"s{i}::a", "url": f"https://s{i}/v.m3u8",
                  "m3u8": True} for i in range(40)]
        out = appmod._wall_speed_candidates("og", 0, "片", lines)
        self.assertEqual(len(out), appmod._WALL_PROBE_MAX_LINES)

    def test_orders_candidates_by_source_health(self):
        lines = [
            {"line": "dead::a", "url": "https://d/v.m3u8", "m3u8": True},
            {"line": "slow::a", "url": "https://s/v.m3u8", "m3u8": True},
            {"line": "new::a", "url": "https://n/v.m3u8", "m3u8": True},
            {"line": "fast::a", "url": "https://f/v.m3u8", "m3u8": True},
        ]
        now = time.time()
        stats = {
            "dead": {"n": 5, "ok": 0, "lat": 0.0, "fails": 5,
                     "last_ok": 0.0, "last_fail": now, "dead_until": now + 120},
            "slow": {"n": 4, "ok": 4, "lat": 36.0, "fails": 0,
                     "last_ok": now, "last_fail": 0.0, "dead_until": 0.0},
            "fast": {"n": 4, "ok": 4, "lat": 0.8, "fails": 0,
                     "last_ok": now, "last_fail": 0.0, "dead_until": 0.0},
        }
        with patch.dict(appmod.sourcehealth._STATS, stats, clear=True):
            out = appmod._wall_speed_candidates("og", 0, "片", lines)
        # 2026-12-22 阈值调优：slow 均值 9s、样本 4 已判慢（grade1），
        # 未知源（中性权重）优先于已知慢源被探测，死源仍最后。
        self.assertEqual([c["line"] for c in out],
                         ["fast::a", "new::a", "slow::a", "dead::a"])


class ProbeWorkerTests(_Base):
    def _lines(self, n):
        return [{"line": f"s{i}::a", "url": f"https://s{i}/v.m3u8",
                 "m3u8": True} for i in range(n)]

    async def test_bounded_concurrency_and_cache_invalidation(self):
        active = 0
        peak = 0

        async def fake_probe(c, request, build_hls=False, measure_seg=False):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.05)
            active -= 1
            linepredict.record_line_latency(
                c["online_guid"], c["index"], c["line"], 0.5)
            return 0.5

        brief = {"guid": "og", "title": "测试片"}
        with patch.object(appmod, "_probe_latency", side_effect=fake_probe), \
                patch.object(appmod, "_wall_cache_reorder") as reorder:
            task = appmod._wall_speed_probe_kick(
                "parent", 0, brief, self._lines(9), object())
            self.assertIsNotNone(task)
            await task
            reorder.assert_called_once_with("parent")
        self.assertEqual(peak, 3)
        self.assertEqual(appmod._WALL_SPEED_TASKS, {})
        self.assertAlmostEqual(
            linepredict.line_latency("og", 0, "s0::a"), 0.5)

    async def test_failed_probe_does_not_invalidate_cache(self):
        brief = {"guid": "og", "title": "片"}
        with patch.object(appmod, "_probe_latency", new=AsyncMock(return_value=None)), \
                patch.object(appmod, "_wall_cache_forget") as forget, \
                patch.object(appmod, "_wall_cache_reorder") as reorder:
            task = appmod._wall_speed_probe_kick(
                "parent", 0, brief, self._lines(2), object())
            self.assertIsNotNone(task)
            await task
            forget.assert_not_called()
            reorder.assert_not_called()

    async def test_single_flight_returns_same_task(self):
        started = asyncio.Event()

        async def fake_probe(c, request, build_hls=False, measure_seg=False):
            started.set()
            await asyncio.sleep(0.2)
            return 1.0

        brief = {"guid": "og", "title": "片"}
        lines = self._lines(2)
        with patch.object(appmod, "_probe_latency", side_effect=fake_probe), \
                patch.object(appmod, "_wall_cache_forget"):
            t1 = appmod._wall_speed_probe_kick("parent", 0, brief, lines, object())
            await started.wait()
            t2 = appmod._wall_speed_probe_kick("parent", 0, brief, lines, object())
            self.assertIs(t1, t2)
            await t1

    async def test_short_wait_returns_before_slow_probe(self):
        async def fake_probe(c, request, build_hls=False, measure_seg=False):
            await asyncio.sleep(0.3)
            return 1.0

        brief = {"guid": "og", "title": "片"}
        with patch.dict(os.environ, {"FNM_WALL_SPEED_WAIT": "0.05"}), \
                patch.object(appmod, "_probe_latency", side_effect=fake_probe), \
                patch.object(appmod, "_wall_cache_forget"):
            t0 = time.monotonic()
            task = appmod._wall_speed_probe_kick(
                "parent", 0, brief, self._lines(1), object())
            await appmod._wall_speed_wait(task)
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 0.2)
            self.assertFalse(task.done())
            await task

    async def test_disabled_by_env(self):
        brief = {"guid": "og", "title": "片"}
        with patch.dict(os.environ, {"FNM_DISABLE_WALL_SPEED_PROBE": "1"}), \
                patch.object(appmod, "_probe_latency") as probe:
            self.assertIsNone(appmod._wall_speed_probe_kick(
                "parent", 0, brief, self._lines(2), object()))
            probe.assert_not_called()


class WallRouteOrderTests(_Base):
    ENV = {"FNM_WALL_SPEED_PROBE_IN_TESTS": "1",
           "FNM_WALL_SPEED_CONCURRENCY": "4",
           "FNM_WALL_SPEED_WAIT": "0.8"}

    async def test_wall_sorted_by_probed_speed(self):
        from tests.test_vod_line_folders import brief, target
        b = brief()
        b["lines"] = {
            "slow::a": [{"title": "正片", "url": "https://a.test/v.m3u8", "direct": True}],
            "fast::b": [{"title": "正片", "url": "https://b.test/v.m3u8", "direct": True}],
        }
        tgts = [target("slow::a"), target("fast::b")]

        async def fake_probe(c, request, build_hls=False, measure_seg=False):
            lat = 0.2 if c["line"].startswith("fast") else 2.5
            await asyncio.sleep(0.01)
            linepredict.record_line_latency(
                c["online_guid"], c["index"], c["line"], lat)
            return lat

        patches = [
            patch.object(appmod, "_probe_latency", side_effect=fake_probe),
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
            resp = await appmod._vod_line_folder(
                "og", {}, clientmod.Client(kind="web"), request=object())
        finally:
            for p in reversed(patches):
                p.stop()
        rows = json.loads(resp.body)["data"]["list"]
        self.assertEqual(len(rows), 2)
        self.assertIn("fast｜", rows[0]["title"])
        self.assertIn("slow｜", rows[1]["title"])
        self.assertTrue(rows[0]["title"].startswith("⚡0.20s · "))
        self.assertTrue(rows[1]["title"].startswith("🕒2.50s · "))


if __name__ == "__main__":
    unittest.main()
