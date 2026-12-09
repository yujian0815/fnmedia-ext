# -*- coding: utf-8 -*-
"""「驱动」管理接口的路由级测试：锁定态、授权口令解锁、令牌校验。

授权口令由发行版封印（proxy/driver_license.py，测试用 FNM_DRIVER_SEAL_* 覆盖），
页面不能设置或修改口令，因此 /pass 路由恒为 403。

当前环境的 starlette/anyio 版本不兼容 ASGI 中间件（BaseHTTPMiddleware 报
'anyio.create_memory_object_stream' 不可下标），因此这里直接构造 Request
调用路由协程，绕开中间件栈；远程拉取逻辑由 tests/test_driver_admin.py 用
假 fetcher 覆盖。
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
TEST_HASH = hashlib.pbkdf2_hmac("sha256", TEST_CODE.strip().upper().encode("utf-8"),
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


class DriverRouteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = {"FNM_STATE_DIR": self.tmp.name}
        env.update(SEAL_ENV)
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        da._SESSIONS.clear()

    def _patch_blocking(self):
        return mock.patch.object(appmod.netutil, "run_blocking_source",
                                 side_effect=_inline)

    async def test_status_locked_and_sealed_without_details(self):
        response = await appmod.ext_driver_status(
            make_request(path="/v/api/ext/driver/status"))
        data = (await payload(response))["data"]
        self.assertTrue(data["sealed"])
        self.assertTrue(data["locked"])
        self.assertNotIn("engine_url", data)
        self.assertNotIn("sites", data)

    async def test_unlock_then_token_access(self):
        with self._patch_blocking():
            bad = await appmod.ext_driver_unlock(make_request(
                "POST", "/v/api/ext/driver/unlock", body={"pass": "nope"}))
            self.assertEqual(bad.status_code, 403)

            ok = await appmod.ext_driver_unlock(make_request(
                "POST", "/v/api/ext/driver/unlock",
                body={"pass": TEST_CODE}))
            ok_body = await payload(ok)
            self.assertEqual(ok_body["code"], 0, ok_body)
            token = ok_body["data"]["token"]
            self.assertTrue(token)
            self.assertFalse(ok_body["data"]["status"]["locked"])

        unlocked = await appmod.ext_driver_status(make_request(
            path="/v/api/ext/driver/status", token=token))
        unlocked_body = await payload(unlocked)
        self.assertFalse(unlocked_body["data"]["locked"])
        self.assertIn("engine_url", unlocked_body["data"])

        via_query = await appmod.ext_driver_status(make_request(
            path="/v/api/ext/driver/status",
            query="token=" + token))
        self.assertFalse((await payload(via_query))["data"]["locked"])

        locked = await appmod.ext_driver_status(
            make_request(path="/v/api/ext/driver/status"))
        self.assertTrue((await payload(locked))["data"]["locked"])

    async def test_pass_route_is_forbidden(self):
        with self._patch_blocking():
            response = await appmod.ext_driver_pass(make_request(
                "POST", "/v/api/ext/driver/pass",
                body={"old": "", "new": "another-pass-1"}))
            self.assertEqual(response.status_code, 403)
            body = await payload(response)
            self.assertIn("授权口令", body["msg"])

    async def test_management_routes_reject_missing_token(self):
        with self._patch_blocking():
            enabled = await appmod.ext_driver_enable(make_request(
                "POST", "/v/api/ext/driver/enable",
                body={"pass": TEST_CODE}))
            self.assertEqual(enabled.status_code, 401)
            pulled = await appmod.ext_driver_pull(
                make_request("POST", "/v/api/ext/driver/pull", body={}))
            self.assertEqual(pulled.status_code, 401)
            disabled = await appmod.ext_driver_disable(
                make_request("POST", "/v/api/ext/driver/disable", body={}))
            self.assertEqual(disabled.status_code, 401)

    async def test_bad_json_body_is_handled(self):
        request = make_request("POST", "/v/api/ext/driver/unlock")

        async def bad_receive():
            return {"type": "http.request", "body": b"not-json",
                    "more_body": False}

        request._receive = bad_receive
        response = await appmod.ext_driver_unlock(request)
        self.assertEqual(response.status_code, 403)


if __name__ == "__main__":
    unittest.main()
