#!/usr/bin/env python3
"""批3 P1 回归（1.4.79）：字幕注入链、死配置清理、幽灵键、PanSou 五家
口径（管理台/默认串）、关键开关可达、可观测性统计与日志脱敏。"""
from __future__ import annotations

import ast
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "proxy"))

import app as appmod
import config as configmod
import ext_auth

ROOT = Path(__file__).resolve().parents[1]
IOS_UA = "1.12.2 (com.trim.media.ios; build:1122011; iOS 27.2) Flutter/3.11.5"
WEB_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"


def _req(ua, headers=None, path="/v/api/v1/play/info"):
    h = {"user-agent": ua, "host": "nas.local:6688"}
    h.update(headers or {})
    return SimpleNamespace(
        headers=h,
        url=SimpleNamespace(path=path, scheme="http", netloc="nas.local:6688"))


def _payload(title="庆余年", season=1, episode=1):
    return {"code": 0, "data": {
        "subtitle_guid": "", "subtitle_link": "", "subtitle_streams": [],
        "item": {"title": title, "tv_title": title, "type": "tv",
                 "season_number": season, "episode_number": episode}}}


class DeadConfigTests(unittest.TestCase):
    def test_no_duplicate_defaults_keys(self):
        tree = ast.parse((ROOT / "proxy" / "config.py").read_text("utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and \
                    getattr(node.targets[0], "id", "") == "DEFAULTS":
                keys = [k.value for k in node.value.keys
                        if isinstance(k, ast.Constant)]
                self.assertEqual(len(keys), len(set(keys)),
                                 f"DEFAULTS 重复键: {keys}")
                return
        self.fail("DEFAULTS not found")

    def test_dead_keys_removed_and_deprecated(self):
        for k in ("filter_ethic", "home_line_wall", "web_transcode",
                  "text_blur", "admin_token"):
            self.assertNotIn(k, configmod.DEFAULTS)
            self.assertIn(k, configmod._DEPRECATED)

    def test_videoblur_module_removed(self):
        self.assertFalse((ROOT / "proxy" / "videoblur.py").exists())

    def test_main_ready_budget_has_default(self):
        self.assertEqual(configmod.DEFAULTS["main_ready_budget"], 2.4)

    def test_old_config_dead_and_unknown_keys_compat(self):
        with tempfile.TemporaryDirectory() as td:
            state = Path(td) / "config.json"
            state.write_text(json.dumps({
                "filter_ethic": False, "text_blur": {"enabled": True},
                "home_line_wall": False, "some_future_key": 123,
                "search_line_wall": True,
                "search_line_wall_default_v2": True}), encoding="utf-8")
            with patch.object(configmod, "_STATE", state):
                cfg = configmod.Config()   # 未知键不报错
                peek = cfg.peek()
                self.assertNotIn("filter_ethic", peek)
                self.assertNotIn("text_blur", peek)
                self.assertNotIn("home_line_wall", peek)
                self.assertEqual(peek["some_future_key"], 123)

    def test_save_reports_ignored_ghost_keys(self):
        with tempfile.TemporaryDirectory() as td:
            state = Path(td) / "config.json"
            state.write_text("{}", encoding="utf-8")
            with patch.object(configmod, "_STATE", state):
                cfg = configmod.Config()
                r = cfg.save({"main_ready_budget": 1.5,
                              "line_fastest_budget": 9,
                              "wall_preresolve_enabled": False})
                self.assertIn("main_ready_budget", r["applied"])
                self.assertIn("wall_preresolve_enabled", r["applied"])
                self.assertEqual(r["ignored"], ["line_fastest_budget"])
                self.assertEqual(cfg.peek()["main_ready_budget"], 1.5)
                self.assertNotIn("line_fastest_budget", cfg.peek())


class SubtitleStampTests(unittest.TestCase):
    def setUp(self):
        self._warm = patch.object(appmod, "_dm_warm", lambda *a: None)
        self._warm.start()
        self.addCleanup(self._warm.stop)

    def test_app_client_full_stamp(self):
        obj = _payload()
        self.assertTrue(appmod._dm_stamp_payload(obj, _req(IOS_UA)))
        d = obj["data"]
        self.assertTrue(d["subtitle_guid"].startswith("danmaku."))
        self.assertIn("/v/api/v1/subtitle/dl/danmaku.", d["subtitle_link"])
        self.assertEqual(len(d["subtitle_streams"]), 1)
        self.assertEqual(d["subtitle_streams"][0]["title"], "弹幕")
        # guid 可解码回片名/季/集，ASS 直链入口可达
        self.assertEqual(appmod._dm_sub_decode(d["subtitle_guid"]),
                         ("庆余年", 1, 1))

    def test_web_client_menu_only_not_autoselected(self):
        obj = _payload()
        self.assertTrue(appmod._dm_stamp_payload(obj, _req(WEB_UA)))
        d = obj["data"]
        self.assertEqual(d["subtitle_guid"], "")       # 不自动选中
        self.assertIn("/v/api/v1/subtitle/dl/", d["subtitle_link"])
        self.assertEqual(len(d["subtitle_streams"]), 1)  # 菜单轨在

    def test_generic_title_not_stamped_wrong_show(self):
        obj = _payload(title="播放")
        self.assertFalse(appmod._dm_stamp_payload(obj, _req(IOS_UA)))
        self.assertEqual(obj["data"]["subtitle_streams"], [])

    def test_existing_subtitle_kept(self):
        obj = _payload()
        obj["data"]["subtitle_guid"] = "official-sub"
        self.assertFalse(appmod._dm_stamp_payload(obj, _req(IOS_UA)))
        self.assertEqual(obj["data"]["subtitle_guid"], "official-sub")

    def test_origin_respects_forwarded_proto_host(self):
        req = _req(IOS_UA, {"x-forwarded-proto": "https",
                            "x-forwarded-host": "nas.example:6688"})
        self.assertEqual(appmod._dm_origin(req), "https://nas.example:6688")
        obj = _payload()
        appmod._dm_stamp_payload(obj, req)
        self.assertTrue(obj["data"]["subtitle_link"].startswith(
            "https://nas.example:6688/v/api/v1/subtitle/dl/"))

    def test_stamp_idempotent_streams(self):
        obj = _payload()
        appmod._dm_stamp_payload(obj, _req(WEB_UA))
        appmod._dm_stamp_payload(obj, _req(WEB_UA))
        self.assertEqual(len(obj["data"]["subtitle_streams"]), 1)


class ObservabilityTests(unittest.TestCase):
    def test_wall_budget_stats_p50_p90(self):
        saved = (list(appmod._WALL_BUDGET_SAMPLES),
                 appmod._WALL_BUDGET_TOTAL, appmod._WALL_BUDGET_LAST)
        try:
            appmod._WALL_BUDGET_SAMPLES.clear()
            appmod._WALL_BUDGET_TOTAL = 0
            appmod._WALL_BUDGET_LAST = None
            for ms in range(100, 200, 10):
                appmod._wall_budget_observe(ms, ms // 2, 3)
            st = appmod._wall_budget_stats()
            self.assertEqual(st["samples_total"], 10)
            self.assertEqual(st["pending"], 10)
            self.assertGreaterEqual(st["current"]["total_p90"],
                                    st["current"]["total_p50"])
            for _ in range(40):
                appmod._wall_budget_observe(300, 100, 2)
            st = appmod._wall_budget_stats()
            self.assertIsNotNone(st["last_summary"])
            self.assertEqual(st["last_summary"]["n"], 50)
        finally:
            appmod._WALL_BUDGET_SAMPLES[:] = saved[0]
            appmod._WALL_BUDGET_TOTAL, appmod._WALL_BUDGET_LAST = saved[1:]

    def test_observability_shape(self):
        obs = appmod._observability()
        for k in ("preresolve", "wall_budget", "subtitle", "log"):
            self.assertIn(k, obs)
        self.assertIn("cache_hits", obs["preresolve"])
        self.assertIn("samples_total", obs["wall_budget"])

    def test_stats_and_logs_are_admin_get(self):
        self.assertEqual(ext_auth.classify("GET", "/v/api/ext/stats"), "admin")
        self.assertEqual(ext_auth.classify("GET", "/v/api/ext/logs"), "admin")

    def test_log_redaction(self):
        line = ("GET /x?token=abc123 password=hunter2 "
                "proxy http://user:pass@host:7890/ ok")
        out = appmod._redact_log_line(line)
        self.assertNotIn("abc123", out)
        self.assertNotIn("hunter2", out)
        self.assertNotIn("user:pass", out)


class AdminReachabilityTests(unittest.TestCase):
    def test_key_switches_in_admin_ui(self):
        html = (ROOT / "proxy" / "admin_ui.py").read_text("utf-8")
        for token in ("wallPreresolve", "wall_preresolve_enabled",
                      "linepredict_enabled"):
            self.assertIn(token, html)

    def test_pansou_five_cloud_types_default_string(self):
        html = (ROOT / "proxy" / "admin_ui.py").read_text("utf-8")
        self.assertIn("quark,uc,aliyun,115,guangya", html)
        app_src = (ROOT / "proxy" / "app.py").read_text("utf-8")
        # 完整版保存接口五家；公开版无私有段时至少不出现三家 valid 集
        self.assertNotIn('valid = {"quark", "uc", "aliyun"}', app_src)


if __name__ == "__main__":
    unittest.main()
