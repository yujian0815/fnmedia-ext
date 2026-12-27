# -*- coding: utf-8 -*-
"""批1 P0 回归：ext 鉴权/CSRF/本地放行/开关/status 无凭据/titles 无 pwd/文件权限。"""
from __future__ import annotations

import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import ext_auth

GW = {"host": "nas.local:6688", "x-forwarded-for": "192.168.1.9",
      "origin": "http://nas.local:6688"}
ADMIN = {"known": True, "is_admin": True, "guid": "g1", "name": "jan"}
KNOWN = {"known": True, "is_admin": False, "guid": "g2", "name": "u"}
ANON = {"known": False, "is_admin": False}


class ClassifyTests(unittest.TestCase):
    def test_levels(self):
        self.assertEqual(ext_auth.classify("POST", "/v/api/ext/config"), "admin")
        self.assertEqual(ext_auth.classify("POST", "/v/api/ext/pan/cookie"), "admin")
        self.assertEqual(ext_auth.classify("GET", "/v/api/ext/status"), "admin")
        self.assertEqual(ext_auth.classify("GET", "/v/api/ext/catvod/credentials"), "admin")
        for path in ("/v/api/ext/catvod/home", "/v/api/ext/catvod/search",
                     "/v/api/ext/drpy/detail", "/v/api/ext/drpy/play",
                     "/v/api/ext/guard/home", "/v/api/ext/guard-native/search"):
            self.assertEqual(ext_auth.classify("GET", path), "admin", path)
        self.assertFalse(ext_auth.authorize(
            "GET", "/v/api/ext/catvod/search", GW, KNOWN)[0])
        self.assertEqual(
            ext_auth.classify("GET", "/v/ext/catvod/redirect"), "open")
        self.assertEqual(ext_auth.classify(
            "GET", "/v/api/ext/guard-native/dash/k/index.m3u8"), "open")
        self.assertEqual(ext_auth.classify("GET", "/v/api/ext/skip-marks"), "known")
        self.assertEqual(ext_auth.classify("DELETE", "/v/api/ext/skip-marks"), "known")
        self.assertEqual(ext_auth.classify("POST", "/v/api/ext/danmaku/comments"), "known")
        self.assertEqual(ext_auth.classify("GET", "/v/api/ext/whoami"), "open")
        self.assertEqual(ext_auth.classify("GET", "/v/api/ext/pan/play"), "open")
        self.assertEqual(ext_auth.classify("GET", "/v/api/ext/poster/title"), "open")
        self.assertIsNone(ext_auth.classify("POST", "/v/api/v1/play/info"))


class AuthorizeTests(unittest.TestCase):
    def test_unauthorized_write_rejected(self):
        ok, code, msg = ext_auth.authorize("POST", "/v/api/ext/config", GW, ANON)
        self.assertFalse(ok); self.assertEqual(code, 403); self.assertIn("管理员", msg)

    def test_known_non_admin_write_rejected_read_ok(self):
        self.assertFalse(ext_auth.authorize("POST", "/v/api/ext/config", GW, KNOWN)[0])
        self.assertTrue(ext_auth.authorize("GET", "/v/api/ext/skip-marks", GW, KNOWN)[0])
        self.assertTrue(ext_auth.authorize("DELETE", "/v/api/ext/skip-marks", GW, KNOWN)[0])
        self.assertFalse(ext_auth.authorize("GET", "/v/api/ext/skip-marks", GW, ANON)[0])

    def test_admin_write_ok(self):
        self.assertTrue(ext_auth.authorize("POST", "/v/api/ext/config", GW, ADMIN)[0])

    def test_local_direct_allowed(self):
        tok = "local-token-test-" + "x" * 32
        ext_auth.set_local_token(tok)
        self.addCleanup(ext_auth.set_local_token, "")
        for h in ({"host": "x"}, {"host": "localhost"},
                  {"host": "fnmedia.self"}, {}):
            # 仅 Host 不再放行（防反代伪造 Host 绕过）。
            self.assertFalse(ext_auth.authorize(
                "POST", "/v/api/ext/cache/clear", h, ANON)[0], h)
            self.assertTrue(ext_auth.authorize(
                "POST", "/v/api/ext/cache/clear",
                dict(h, **{"x-fnmedia-local": tok}), ANON)[0], h)
        for h in ({"host": "x"}, {"host": "localhost"},
                  {"host": "fnmedia.self"}, {}):
            self.assertTrue(ext_auth.is_local_direct(h, "127.0.0.1"))
            self.assertTrue(ext_auth.is_local_direct(h, "testclient"))
        self.assertTrue(ext_auth.is_local_direct(
            {"host": "x", "x-fnmedia-local": tok}))
        self.assertFalse(ext_auth.is_local_direct(
            {"host": "x", "x-fnmedia-local": "wrong"}))

    def test_gateway_not_local(self):
        self.assertFalse(ext_auth.is_local_direct(GW))
        self.assertFalse(ext_auth.is_local_direct({"host": "localhost"}))
        self.assertFalse(ext_auth.is_local_direct(
            {"host": "localhost", "x-fnmedia-via": "webui-gateway"}))
        self.assertFalse(ext_auth.is_local_direct(
            {"host": "localhost", "origin": "http://localhost:6688"}))

    def test_local_token_file_private_and_stable(self):
        old = ext_auth.local_token()
        try:
            with tempfile.TemporaryDirectory() as td:
                tok = ext_auth.ensure_local_token(td)
                self.assertGreaterEqual(len(tok), 32)
                path = Path(td) / "local-admin-token"
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                self.assertEqual(ext_auth.ensure_local_token(td), tok)
                self.assertTrue(ext_auth.is_local_direct(
                    {"host": "localhost", "x-fnmedia-local": tok}))
                self.assertFalse(ext_auth.is_local_direct(
                    {"host": "localhost", "x-fnmedia-local": "wrong"}))
                self.assertFalse(ext_auth.is_local_direct({"host": "localhost"}))
        finally:
            ext_auth.set_local_token(old)

    def test_csrf_blocked(self):
        evil = dict(GW, origin="http://evil.example")
        ok, code, _ = ext_auth.authorize("POST", "/v/api/ext/config", evil, ADMIN)
        self.assertFalse(ok); self.assertEqual(code, 403)
        self.assertFalse(ext_auth.csrf_ok(dict(GW, **{"sec-fetch-site": "cross-site"})))
        self.assertTrue(ext_auth.csrf_ok(GW))

    def test_switch_off_restores_old_behavior(self):
        self.assertTrue(ext_auth.authorize(
            "POST", "/v/api/ext/config", GW, ANON, enabled=False)[0])


class CsrfProxyFixTests(unittest.TestCase):
    """#177：手机 App WebView/FN Connect 反代下 Origin/Host 同源判断误拒。"""

    def test_admin_header_is_csrf_proof_even_if_origin_differs(self):
        h = {"host": "nas.local:6688",
             "origin": "https://office.app.5ddd.com:61418",
             "sec-fetch-site": "cross-site",
             "x-fnmedia-admin": "1"}
        self.assertTrue(ext_auth.csrf_ok(h))
        self.assertTrue(ext_auth.authorize(
            "POST", "/v/api/ext/config", h, ADMIN)[0])

    def test_admin_header_still_requires_admin_login(self):
        h = {"host": "nas.local:6688", "origin": "http://nas.local:6688",
             "x-fnmedia-admin": "1"}
        ok, code, msg = ext_auth.authorize(
            "POST", "/v/api/ext/config", h, ANON)
        self.assertFalse(ok)
        self.assertEqual(code, 403)
        self.assertIn("管理员", msg)

    def test_origin_mismatch_without_admin_header_still_rejected(self):
        h = {"host": "nas.local:6688",
             "origin": "https://office.app.5ddd.com:61418"}
        self.assertFalse(ext_auth.csrf_ok(h))
        self.assertFalse(ext_auth.authorize(
            "POST", "/v/api/ext/config", h, ADMIN)[0])

    def test_forwarded_host_list_accepts_any_matching_candidate(self):
        h = {"host": "127.0.0.1:5666",
             "x-forwarded-host": "office.app.5ddd.com, office.app.5ddd.com:61418",
             "origin": "https://office.app.5ddd.com:61418"}
        self.assertTrue(ext_auth.csrf_ok(h))
        self.assertFalse(ext_auth.csrf_ok(dict(h, origin="http://evil.example")))

    def test_origin_debug_is_sanitized(self):
        info = ext_auth.origin_debug({
            "origin": "https://x.example:61418/app?token=1",
            "referer": "https://x.example/admin/secret?t=2",
            "host": "nas.local:6688",
            "x-forwarded-host": "x.example, nas.local",
            "sec-fetch-site": "cross-site",
            "x-fnmedia-admin": "1"})
        self.assertEqual(info["origin"], "x.example")
        self.assertNotIn("token", str(info))
        self.assertNotIn("secret", str(info))

    def test_admin_ui_fetch_wrapper_sets_header_for_ext_writes(self):
        import admin_ui
        html = admin_ui.ADMIN_HTML
        self.assertIn('h.set("X-Fnmedia-Admin","1")', html)
        self.assertIn('x.pathname.startsWith("/v/api/ext/")', html)
        self.assertIn("window.fetch=function(input,init)", html)


class SecretTests(unittest.TestCase):
    def test_status_no_tmdb_proxy_credential(self):
        import app as appmod
        dto = appmod._status_config_dto({
            "tmdb_proxy": "http://user:pass@proxy.local:7890",
            "tmdb_enabled": True})
        self.assertNotIn("tmdb_proxy", dto)
        self.assertTrue(dto["has_tmdb_proxy"])
        self.assertNotIn("pass", str(dto))

    def test_titles_strip_pwd(self):
        brief = {"title": "x", "lines": {"pan": [
            {"title": "ep1", "pwd": "abcd",
             "url": "https://pan.quark.cn/s/xyz?pwd=abcd&foo=1"}]}}
        out = ext_auth.strip_share_secrets(brief)
        self.assertNotIn("pwd", str(out))
        self.assertNotIn("abcd", str(out))
        self.assertIn("foo=1", str(out))
        self.assertIn("pwd=abcd", brief["lines"]["pan"][0]["url"])  # 原数据不动

    def test_tighten_permissions(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for name in ("config.json", "titles.json", "my_cookie.json",
                         "charts.json"):
                (root / name).write_text("{}")
                os.chmod(root / name, 0o666)
            os.chmod(root, 0o777)
            ext_auth.tighten_state_permissions(root)
            self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o700)
            for name in ("config.json", "titles.json", "my_cookie.json"):
                self.assertEqual(
                    stat.S_IMODE((root / name).stat().st_mode), 0o600, name)


class MiddlewareTests(unittest.TestCase):
    """经真实 FastAPI 中间件验证（不跑 lifespan）。"""

    @classmethod
    def setUpClass(cls):
        import app as appmod
        from fastapi.testclient import TestClient
        cls.appmod = appmod
        cls.client = TestClient(appmod.app, raise_server_exceptions=False)

    def _post(self, headers, user):
        with patch.object(self.appmod.fnusers, "resolve", return_value=user), \
                patch.object(self.appmod.config, "maybe_reload", return_value=None), \
                patch.object(self.appmod.config, "peek",
                             return_value={"ext_auth_enabled": True}):
            return self.client.post("/v/api/ext/live/clear", headers=headers)

    def test_gateway_anon_write_403(self):
        r = self._post(GW, ANON)
        self.assertEqual(r.status_code, 403)
        self.assertIn("管理员", r.json()["msg"])

    def test_gateway_admin_write_ok(self):
        self.assertEqual(self._post(GW, ADMIN).status_code, 200)

    def test_local_write_ok(self):
        self.assertEqual(self._post({"host": "x"}, ANON).status_code, 200)

    def test_csrf_write_403_even_admin(self):
        r = self._post(dict(GW, origin="http://evil.example"), ADMIN)
        self.assertEqual(r.status_code, 403)

    def test_gateway_mobile_origin_with_admin_header_ok(self):
        h = dict(GW, origin="https://office.app.5ddd.com:61418",
                 **{"x-fnmedia-admin": "1"})
        self.assertEqual(self._post(h, ADMIN).status_code, 200)
        self.assertEqual(self._post(h, ANON).status_code, 403)

    def test_switch_off(self):
        with patch.object(self.appmod.fnusers, "resolve", return_value=ANON), \
                patch.object(self.appmod.config, "maybe_reload", return_value=None), \
                patch.object(self.appmod.config, "peek",
                             return_value={"ext_auth_enabled": False}):
            r = self.client.post("/v/api/ext/live/clear", headers=GW)
        self.assertEqual(r.status_code, 200)


if __name__ == "__main__":
    unittest.main()
