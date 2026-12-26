# -*- coding: utf-8 -*-
"""TMDB 连接自检：区分无 Key / 权限 / 限流 / 空结果 / 网络代理失败，且不泄露凭证。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "proxy"))

import tmdb  # noqa: E402


class TmdbProbeTests(unittest.TestCase):
    def test_no_key(self):
        with mock.patch.object(tmdb, "_key", return_value=""):
            info = tmdb.probe()
        self.assertFalse(info["ok"])
        self.assertEqual(info["reason"], "no_key")

    def test_ok_reports_proxy_mode_without_credentials(self):
        def fake_get(path, params, diag=None):
            diag.update({"proxy_mode": "explicit", "attempts": ["proxy"],
                         "explicit_proxy": True, "fallback_proxy": True,
                         "last_status": 200})
            return {"results": [{"id": 1}, {"id": 2}]}

        with mock.patch.object(tmdb, "_key", return_value="secret-key"), \
                mock.patch.object(tmdb, "_get", side_effect=fake_get):
            info = tmdb.probe()
        self.assertTrue(info["ok"])
        self.assertEqual(info["reason"], "ok")
        self.assertEqual(info["rows"], 2)
        self.assertEqual(info["proxy_mode"], "explicit")
        self.assertIn("TMDB 专用代理", info["msg"])
        self.assertNotIn("secret-key", str(info))

    def test_auth_failure_is_distinct(self):
        def fake_get(path, params, diag=None):
            diag.update({"last_status": 401, "proxy_mode": "none", "attempts": ["direct"]})
            return None

        with mock.patch.object(tmdb, "_key", return_value="x"), \
                mock.patch.object(tmdb, "_get", side_effect=fake_get):
            info = tmdb.probe()
        self.assertFalse(info["ok"])
        self.assertEqual(info["reason"], "auth")
        self.assertIn("401", info["msg"])

    def test_network_failure_guides_proxy_check(self):
        def fake_get(path, params, diag=None):
            diag.update({"last_error": "ConnectError", "proxy_mode": "explicit",
                         "attempts": ["proxy", "direct"]})
            return None

        with mock.patch.object(tmdb, "_key", return_value="x"), \
                mock.patch.object(tmdb, "_get", side_effect=fake_get):
            info = tmdb.probe()
        self.assertFalse(info["ok"])
        self.assertEqual(info["reason"], "network")
        self.assertIn("网络或代理不可达", info["msg"])
        self.assertIn("TMDB 专用代理", info["msg"])
        self.assertIn("ConnectError", info["msg"])

    def test_empty_results_are_not_reported_as_success(self):
        def fake_get(path, params, diag=None):
            diag.update({"last_status": 200, "proxy_mode": "none", "attempts": ["direct"]})
            return {"results": []}

        with mock.patch.object(tmdb, "_key", return_value="x"), \
                mock.patch.object(tmdb, "_get", side_effect=fake_get):
            info = tmdb.probe()
        self.assertFalse(info["ok"])
        self.assertEqual(info["reason"], "empty")
        self.assertIn("0 条结果", info["msg"])


if __name__ == "__main__":
    unittest.main()
