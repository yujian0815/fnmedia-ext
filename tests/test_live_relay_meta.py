# -*- coding: utf-8 -*-
"""实时播放诊断：relay 成功/失败都在会话事件中带出任务元数据。"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "proxy"))

import app as appmod  # noqa: E402
import live  # noqa: E402
from starlette.requests import Request  # noqa: E402


class LiveRelayMetaTests(unittest.TestCase):
    def setUp(self):
        live.reset()

    def tearDown(self):
        live.reset()

    def _request(self, title, line, note):
        scope = {
            "type": "http", "method": "GET",
            "path": appmod.ONLINE_PREFIX + "/mg-test/relay",
            "query_string": b"line=x&index=0&start=0",
            "headers": [(b"user-agent", b"trimemedia-web/1.0")],
            "client": ("10.0.0.8", 12345),
        }
        req = Request(scope)
        req.state.live_title = title
        req.state.live_line = line
        req.state.live_note = note
        return req

    def test_success_relay_keeps_job_metadata_in_session_note(self):
        req = self._request("短剧", "红果", "relay start=0s end=65.0s size=123456 cues=3 gen=abc123")
        appmod._live_record(req, 206, req.url.path)
        dev = live.snapshot()["devices"][0]
        sess = dev["session"]
        self.assertIsNotNone(sess)
        self.assertIn("relay start=0s end=65.0s size=123456", sess["log"][-1]["note"])

    def test_error_relay_keeps_error_note_and_dead_reason(self):
        req = self._request("短剧", "红果", "relay dead reason=remux_failed gen=abc123")
        appmod._live_record(req, 502, req.url.path)
        ev = live.snapshot()["devices"][0]["session"]["log"][-1]
        self.assertEqual(ev["status"], 502)
        self.assertIn("上游抓取失败", ev["note"])
        self.assertIn("relay dead reason=remux_failed", ev["note"])


if __name__ == "__main__":
    unittest.main()
