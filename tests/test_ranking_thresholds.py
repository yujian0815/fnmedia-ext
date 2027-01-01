#!/usr/bin/env python3
"""排序阈值调优回归（2026-12-22 用户授权）。

新默认（模拟选型 threshold_sim.py）：dead3/cool120/min4/deg0.5/slow4、
冠军记忆 TTL 60min、墙吞吐证据窗 30min（竞速新鲜窗仍 180s）。
legacy 预设一键回滚旧值。抖动源误杀保护：非连续失败不熔断、
冷却后放行试探、成功即清熔断。
"""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "proxy"))

import linepredict
import sourcehealth


class SourceHealthThresholdTest(unittest.TestCase):
    def setUp(self):
        sourcehealth.configure(**sourcehealth.TUNED)
        with sourcehealth._LOCK:
            sourcehealth._STATS.clear()

    def tearDown(self):
        sourcehealth.configure(**sourcehealth.TUNED)
        with sourcehealth._LOCK:
            sourcehealth._STATS.clear()

    def test_tuned_defaults(self):
        self.assertEqual(sourcehealth.thresholds(), {
            "dead_fails": 3, "dead_cooldown": 120, "min_samples": 4,
            "degraded_fail_rate": 0.5, "slow_latency": 4.0})

    def test_dead_after_three_consecutive_fails(self):
        for _ in range(2):
            sourcehealth.record("s1", False)
        self.assertFalse(sourcehealth.is_dead("s1"))
        sourcehealth.record("s1", False)
        self.assertTrue(sourcehealth.is_dead("s1"))
        # 冷却 120s：121s 后放行试探
        self.assertFalse(sourcehealth.is_dead(
            "s1", now=time.time() + 121))

    def test_flaky_nonconsecutive_fails_never_dead(self):
        # 抖动源：失败被成功打断，永不熔断（误杀保护）
        for _ in range(10):
            sourcehealth.record("flaky", False)
            sourcehealth.record("flaky", False)
            sourcehealth.record("flaky", True, 0.7)
        self.assertFalse(sourcehealth.is_dead("flaky"))

    def test_success_clears_dead(self):
        for _ in range(3):
            sourcehealth.record("s2", False)
        self.assertTrue(sourcehealth.is_dead("s2"))
        sourcehealth.record("s2", True, 0.5)
        self.assertFalse(sourcehealth.is_dead("s2"))

    def test_degraded_needs_min_samples(self):
        # n=3、失败率 67%：样本不足不判差
        sourcehealth.record("d1", False)
        sourcehealth.record("d1", True, 1.0)
        sourcehealth.record("d1", False)
        self.assertEqual(sourcehealth.display_grade("d1"), 0)
        # n=4、失败率 75% > 0.5：判差（grade2），但非连续失败不熔断
        sourcehealth.record("d1", False)
        self.assertEqual(sourcehealth.display_grade("d1"), 2)
        self.assertFalse(sourcehealth.is_dead("d1"))

    def test_slow_grade_at_4s(self):
        for _ in range(4):
            sourcehealth.record("slow", True, 4.5)
        self.assertEqual(sourcehealth.display_grade("slow"), 1)
        for _ in range(4):
            sourcehealth.record("ok", True, 3.9)
        self.assertEqual(sourcehealth.display_grade("ok"), 0)

    def test_legacy_rollback(self):
        sourcehealth.configure(**sourcehealth.LEGACY)
        self.assertEqual(sourcehealth.thresholds()["dead_fails"], 5)
        self.assertEqual(sourcehealth.thresholds()["slow_latency"], 12.0)
        for _ in range(4):
            sourcehealth.record("slow", True, 4.5)
            sourcehealth.record("dead", False)
        # 旧阈值下：4.5s 不判慢、4 连败不熔断
        self.assertEqual(sourcehealth.display_grade("slow"), 0)
        self.assertFalse(sourcehealth.is_dead("dead"))
        sourcehealth.record("dead", False)
        self.assertTrue(sourcehealth.is_dead("dead"))

    def test_configure_clamps_and_ignores_garbage(self):
        out = sourcehealth.configure(dead_fails=999, slow_latency="x",
                                     degraded_fail_rate=5)
        self.assertEqual(out["dead_fails"], 10)
        self.assertEqual(out["slow_latency"], 4.0)  # 非法值忽略
        self.assertEqual(out["degraded_fail_rate"], 0.95)


class ChampionTtlTest(unittest.TestCase):
    def setUp(self):
        linepredict.configure(ttl_sec=3600, wall_rate_ttl_sec=1800)
        linepredict.reset()

    def tearDown(self):
        linepredict.configure(ttl_sec=3600, wall_rate_ttl_sec=1800)
        linepredict.reset()

    def test_default_ttl_60min(self):
        self.assertEqual(linepredict._TTL, 3600)
        linepredict.remember("og|0", "src::a", 0.5)
        # 31 分钟后仍命中（旧 30min 已过期）
        ts, line, lat = linepredict._FAST["og|0"]
        linepredict._FAST["og|0"] = (ts - 31 * 60, line, lat)
        self.assertEqual(linepredict.fastest("og|0"), "src::a")
        # 61 分钟后过期
        linepredict._FAST["og|0"] = (ts - 61 * 60, line, lat)
        self.assertIsNone(linepredict.fastest("og|0"))

    def test_configure_ttl_rollback_30min(self):
        linepredict.configure(ttl_sec=1800)
        linepredict.remember("og|0", "src::a", 0.5)
        ts, line, lat = linepredict._FAST["og|0"]
        linepredict._FAST["og|0"] = (ts - 31 * 60, line, lat)
        self.assertIsNone(linepredict.fastest("og|0"))

    def test_wall_rate_evidence_window_vs_race_freshness(self):
        linepredict.record_seg("og", 0, "src::a", 1.0, nbytes=2_000_000)
        key = linepredict._seg_key("og", 0, "src::a")
        ts, rates = linepredict._SEG_RATE[key]
        # 10 分钟前的吞吐：墙展示仍算证据，竞速 throughput 不认（180s）
        linepredict._SEG_RATE[key] = (ts - 600, rates)
        ev = linepredict.title_line_speed("og", "src::a")
        self.assertEqual(ev[0], "rate")
        self.assertIsNone(linepredict.throughput("og", 0, "src::a"))
        # throughput 不得删掉墙证据
        self.assertIn(key, linepredict._SEG_RATE)
        # 31 分钟后墙证据也过期
        linepredict._SEG_RATE[key] = (ts - 31 * 60, rates)
        self.assertIsNone(linepredict.title_line_speed("og", "src::a"))

    def test_persist_format_compat_and_prune(self):
        with tempfile.TemporaryDirectory() as td:
            state = Path(td) / "linepredict_fast.json"
            now = time.time()
            # 旧格式文件：40min 前的记忆在新 TTL 下可恢复，70min 的丢弃
            state.write_text(json.dumps({"fast": {
                "og|0": [now - 40 * 60, "src::a", 0.5],
                "og|1": [now - 70 * 60, "src::b", 0.6],
            }}), encoding="utf-8")
            with patch.object(linepredict, "_STATE", state):
                self.assertEqual(linepredict.load_persisted(), 1)
                self.assertEqual(linepredict.fastest("og|0"), "src::a")
                self.assertIsNone(linepredict.fastest("og|1"))
                # 落盘清过期、格式不变
                linepredict._FAST["og|2"] = (now - 70 * 60, "src::c", 0.7)
                linepredict._persist_now()
                saved = json.loads(state.read_text(encoding="utf-8"))
                self.assertIn("og|0", saved["fast"])
                self.assertNotIn("og|2", saved["fast"])


class ApplyThresholdsTest(unittest.TestCase):
    """app._apply_ranking_thresholds：preset 切换与 config 注入。"""

    def tearDown(self):
        sourcehealth.configure(**sourcehealth.TUNED)
        linepredict.configure(ttl_sec=3600, wall_rate_ttl_sec=1800)

    def test_legacy_and_tuned_presets(self):
        import app as appmod
        with patch.object(linepredict, "set_persist") as sp:
            with patch.object(appmod.config, "peek", return_value={
                    "ranking_thresholds_preset": "legacy",
                    "prewarm_mode": "realtime"}):
                appmod._apply_ranking_thresholds()
            self.assertEqual(sourcehealth.DEAD_FAILS, 5)
            self.assertEqual(linepredict._TTL, 1800)
            self.assertEqual(linepredict._WALL_RATE_TTL, 180)
            sp.assert_called_with(False)
            with patch.object(appmod.config, "peek", return_value={
                    "ranking_thresholds_preset": "tuned",
                    "health_dead_fails": 4,
                    "linepredict_ttl_min": 45,
                    "linepredict_persist": True,
                    "prewarm_mode": "realtime"}):
                appmod._apply_ranking_thresholds()
            self.assertEqual(sourcehealth.DEAD_FAILS, 4)
            self.assertEqual(linepredict._TTL, 2700)
            sp.assert_called_with(True)


if __name__ == "__main__":
    unittest.main()
