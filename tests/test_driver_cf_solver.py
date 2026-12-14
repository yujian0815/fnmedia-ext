#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""「驱动」页 Cloudflare 求解器（FlareSolverr）：后端转发与路由测试。

全部离线：引擎接口用假的 _engine_json 顶替，FNM_STATE_DIR 指向临时目录。
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from starlette.requests import Request

ROOT = Path(__file__).resolve().parents[1]
for entry in (str(ROOT), str(ROOT / "proxy")):
    if entry not in sys.path:
        sys.path.insert(0, entry)

import app as appmod  # noqa: E402
import driver_admin as da  # noqa: E402

TEST_CODE = "qa-seal-code-2026"
TEST_SALT = "00112233445566778899aabbccddeeff"
TEST_ITER = 1000
TEST_HASH = hashlib.pbkdf2_hmac("sha256",
                                TEST_CODE.strip().upper().encode("utf-8"),
                                bytes.fromhex(TEST_SALT), TEST_ITER).hex()
SEAL_ENV = {"FNM_DRIVER_SEAL_SALT": TEST_SALT,
            "FNM_DRIVER_SEAL_HASH": TEST_HASH,
            "FNM_DRIVER_SEAL_ITER": str(TEST_ITER)}


def make_request(method="GET", path="/", token="", body=None, query=""):
    raw = b"" if body is None else json.dumps(body).encode("utf-8")
    headers = []
    if body is not None:
        headers.append((b"content-type", b"application/json"))
    if token:
        headers.append((b"x-driver-token", token.encode("utf-8")))
    scope = {
        "type": "http", "http_version": "1.1", "method": method,
        "path": path, "raw_path": path.encode("utf-8"), "root_path": "",
        "scheme": "http", "query_string": query.encode("utf-8"),
        "headers": headers, "client": ("127.0.0.1", 12345),
        "server": ("qa.local", 80),
    }
    state = {"sent": False}

    async def receive():
        if state["sent"]:
            return {"type": "http.disconnect"}
        state["sent"] = True
        return {"type": "http.request", "body": raw, "more_body": False}

    return Request(scope, receive)


async def payload(response):
    if isinstance(response, dict):
        return response
    return json.loads(response.body.decode("utf-8"))


async def _inline(function, *args, **kwargs):
    return function(*args, **kwargs)


def _sealed_env(testcase):
    tmp = tempfile.TemporaryDirectory()
    testcase.addCleanup(tmp.cleanup)
    env = {"FNM_STATE_DIR": tmp.name}
    env.update(SEAL_ENV)
    patcher = mock.patch.dict(os.environ, env)
    patcher.start()
    testcase.addCleanup(patcher.stop)
    builtin = mock.patch.object(da, "BUILTIN_LICENSE_URL", "")
    builtin.start()
    testcase.addCleanup(builtin.stop)
    defaults = mock.patch.dict(da.DEFAULTS, {"license_url": "",
                                            "engine_url": da.BUILTIN_ENGINE_URL})
    defaults.start()
    testcase.addCleanup(defaults.stop)
    da._SESSIONS.clear()
    da._SESSIONS_LOADED = False


CF_STATUS = {"ok": True, "enabled": True,
             "solver": "http://192.168.31.168:8193/v1",
             "solver_source": "settings", "proxy": "",
             "proxy_source": "env",
             "settings_file": "/tmp/sites/.cf_settings.json",
             "sessions": [], "blocked": []}


class DriverCfAdminTests(unittest.TestCase):
    def setUp(self):
        _sealed_env(self)
        self.token = da.unlock(TEST_CODE)["token"]

    def test_requires_unlocked_session(self):
        for call in (lambda: da.cf_status(""),
                     lambda: da.cf_config("", solver="http://x:1/v1"),
                     lambda: da.cf_test("", url="https://example.com/")):
            with self.assertRaises(da.DriverAdminError) as ctx:
                call()
            self.assertEqual(ctx.exception.status, 401)

    def test_status_forwards_to_engine(self):
        with mock.patch.object(da, "_engine_json",
                               return_value=CF_STATUS) as engine:
            data = da.cf_status(self.token)
        self.assertTrue(data["enabled"])
        self.assertEqual(engine.call_args[0][1], "/admin/cf")

    def test_config_sends_only_given_fields(self):
        with mock.patch.object(da, "_engine_json",
                               return_value=CF_STATUS) as engine:
            da.cf_config(self.token, solver=" http://192.168.31.168:8193/v1 ")
        self.assertEqual(engine.call_args[0][1], "/admin/cf")
        self.assertEqual(engine.call_args[0][2],
                         {"solver": "http://192.168.31.168:8193/v1"})

        with mock.patch.object(da, "_engine_json",
                               return_value=CF_STATUS) as engine2:
            da.cf_config(self.token, clear=True)
        self.assertEqual(engine2.call_args[0][2],
                         {"solver": "", "proxy": ""})

    def test_config_rejects_bad_addresses(self):
        with self.assertRaises(da.DriverAdminError) as ctx:
            da.cf_config(self.token, solver="192.168.31.168:8193")
        self.assertEqual(ctx.exception.status, 400)
        with self.assertRaises(da.DriverAdminError) as ctx2:
            da.cf_config(self.token, proxy="ftp://x:1")
        self.assertEqual(ctx2.exception.status, 400)
        with self.assertRaises(da.DriverAdminError):
            da.cf_config(self.token)

    def test_test_clamps_timeout_and_default_url(self):
        with mock.patch.object(da, "_engine_json",
                               return_value={"ok": True, "ms": 5000,
                                             "bytes": 1000, "title": "t"}) as engine:
            da.cf_test(self.token, timeout=900)
        self.assertEqual(engine.call_args[0][1], "/admin/cf/test")
        sent = engine.call_args[0][2]
        self.assertEqual(sent["url"], "https://nowsecure.nl/")
        self.assertEqual(sent["timeout"], 180.0)

    def test_engine_failure_becomes_driver_error(self):
        with mock.patch.object(da, "_engine_json",
                               return_value={"ok": False,
                                             "error": "求解失败：站点被 WAF 硬封"}):
            with self.assertRaises(da.DriverAdminError) as ctx:
                da.cf_test(self.token, url="https://example.com/")
        self.assertIn("WAF", str(ctx.exception))


class DriverCfRouteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        _sealed_env(self)

    def _patch_blocking(self):
        return mock.patch.object(appmod.netutil, "run_blocking_source",
                                 side_effect=_inline)

    async def _token(self):
        with self._patch_blocking():
            unlocked = await appmod.ext_driver_unlock(make_request(
                "POST", "/v/api/ext/driver/unlock",
                body={"pass": TEST_CODE}))
        return (await payload(unlocked))["data"]["token"]

    async def test_routes_require_token(self):
        with mock.patch.object(da, "_engine_json",
                               return_value=CF_STATUS), self._patch_blocking():
            got = await appmod.ext_driver_cf_status(
                make_request(path="/v/api/ext/driver/cf"))
            self.assertEqual(got.status_code, 401)
            saved = await appmod.ext_driver_cf_config(make_request(
                "POST", "/v/api/ext/driver/cf", body={"clear": True}))
            self.assertEqual(saved.status_code, 401)
            tested = await appmod.ext_driver_cf_test(make_request(
                "POST", "/v/api/ext/driver/cf/test", body={}))
            self.assertEqual(tested.status_code, 401)

    async def test_status_route_returns_engine_config(self):
        token = await self._token()
        with mock.patch.object(da, "_engine_json",
                               return_value=CF_STATUS), self._patch_blocking():
            response = await appmod.ext_driver_cf_status(make_request(
                path="/v/api/ext/driver/cf", token=token))
        body = await payload(response)
        self.assertEqual(body["code"], 0, body)
        self.assertEqual(body["data"]["solver_source"], "settings")

    async def test_config_route_keeps_clear_semantics(self):
        token = await self._token()
        with mock.patch.object(da, "_engine_json",
                               return_value=CF_STATUS) as engine, \
                self._patch_blocking():
            response = await appmod.ext_driver_cf_config(make_request(
                "POST", "/v/api/ext/driver/cf", token=token,
                body={"solver": "", "proxy": ""}))
        self.assertEqual((await payload(response))["code"], 0)
        self.assertEqual(engine.call_args[0][2], {"solver": "", "proxy": ""})

    async def test_test_route_returns_timing(self):
        token = await self._token()
        shaped = {"ok": True, "ms": 5785, "url": "https://nowsecure.nl/",
                  "bytes": 179901, "title": "nowsecure.nl"}
        with mock.patch.object(da, "_engine_json",
                               return_value=shaped), self._patch_blocking():
            response = await appmod.ext_driver_cf_test(make_request(
                "POST", "/v/api/ext/driver/cf/test", token=token,
                body={"url": "https://nowsecure.nl/"}))
        body = await payload(response)
        self.assertEqual(body["code"], 0, body)
        self.assertEqual(body["data"]["bytes"], 179901)


class DriverCfMarkupTests(unittest.TestCase):
    def test_driver_page_has_cf_solver_card(self):
        import admin_ui
        html = admin_ui.ADMIN_HTML
        for marker in ('id="driverCfCard"', 'id="driverCfSolver"',
                       'id="driverCfProxy"', 'id="driverCfTestUrl"',
                       "driverCfSave()", "driverCfTest()", "driverCfClear()",
                       "Cloudflare 求解器"):
            self.assertIn(marker, html)
        self.assertIn('"/v/api/ext/driver/cf"' + "", html)


if __name__ == "__main__":
    unittest.main()
