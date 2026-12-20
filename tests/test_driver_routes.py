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
        builtin = mock.patch.object(da, "BUILTIN_LICENSE_URL", "")
        builtin.start()
        self.addCleanup(builtin.stop)
        defaults = mock.patch.dict(da.DEFAULTS, {"license_url": "",
                                                "engine_url": da.BUILTIN_ENGINE_URL})
        defaults.start()
        self.addCleanup(defaults.stop)
        da._SESSIONS.clear()
        da._SESSIONS_LOADED = False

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
        self.assertTrue(unlocked_body["data"]["engine_ready"])
        self.assertNotIn("engine_url", unlocked_body["data"])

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

    async def test_site_detect_route_requires_token_and_enabled(self):
        with self._patch_blocking():
            no_token = await appmod.ext_driver_site_detect(make_request(
                "POST", "/v/api/ext/driver/site/detect",
                body={"url": "https://example.com/"}))
            self.assertEqual(no_token.status_code, 401)
            unlocked = await appmod.ext_driver_unlock(make_request(
                "POST", "/v/api/ext/driver/unlock",
                body={"pass": TEST_CODE}))
            token = (await payload(unlocked))["data"]["token"]
            disabled = await appmod.ext_driver_site_detect(make_request(
                "POST", "/v/api/ext/driver/site/detect", token=token,
                body={"url": "https://example.com/"}))
            self.assertEqual(disabled.status_code, 409)
            self.assertIn("尚未启用", (await payload(disabled))["msg"])

    async def test_config_route_keeps_builtin_addresses(self):
        """引擎地址、授权服务地址内置：请求里改地址不会生效。"""
        builtin = "https://license.example:6688"
        with mock.patch.object(da, "BUILTIN_LICENSE_URL", builtin), \
                mock.patch.dict(da.DEFAULTS, {"license_url": builtin}), \
                self._patch_blocking():
            unlocked = await appmod.ext_driver_unlock(make_request(
                "POST", "/v/api/ext/driver/unlock",
                body={"pass": TEST_CODE}))
            token = (await payload(unlocked))["data"]["token"]
            saved = await appmod.ext_driver_config(make_request(
                "POST", "/v/api/ext/driver/config", token=token,
                body={"engine_url": "http://10.9.9.9:1234",
                      "license_url": "http://10.9.9.9:5678"}))
            body = await payload(saved)
            self.assertEqual(body["code"], 0, body)
            status = body["data"]["status"]
            self.assertTrue(status["has_license"])
            self.assertTrue(status["license_ready"])
            self.assertTrue(status["engine_ready"])
            # 地址不进浏览器：状态接口只回布尔与时间戳。
            self.assertNotIn("engine_url", status)
            self.assertNotIn("license_url", status)

    async def test_license_test_route_requires_token(self):
        with self._patch_blocking():
            response = await appmod.ext_driver_license_test(make_request(
                "POST", "/v/api/ext/driver/license/test",
                body={"license_url": "http://127.0.0.1:18845"}))
            self.assertEqual(response.status_code, 401)

    async def test_license_test_route_returns_health(self):
        class _Resp:
            status = 200

            def read(self, size=-1):
                return json.dumps({"ok": True, "version": "1.0.0",
                                   "codes": 2, "initialized": True}).encode()

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        with self._patch_blocking():
            unlocked = await appmod.ext_driver_unlock(make_request(
                "POST", "/v/api/ext/driver/unlock",
                body={"pass": TEST_CODE}))
            token = (await payload(unlocked))["data"]["token"]
            with mock.patch.object(da.urllib.request, "urlopen",
                                   lambda req, timeout=None: _Resp()):
                response = await appmod.ext_driver_license_test(make_request(
                    "POST", "/v/api/ext/driver/license/test", token=token,
                    body={"license_url": "http://127.0.0.1:18845"}))
            body = await payload(response)
            self.assertEqual(body["code"], 0, body)
            self.assertEqual(body["data"]["health"]["codes"], 2)
            self.assertNotIn("url", body["data"])

    @unittest.skipUnless(hasattr(appmod, "ext_driver_js_import"), "DRPY 特性仅完整构建")
    async def test_js_import_route_requires_token_and_returns_steps(self):
        import features as features_mod

        fake = mock.MagicMock()
        fake.import_script_text.return_value = {"key": "r95c2790abb48",
                                                "name": "小蜜蜂影院",
                                                "shape": "drpy"}
        fake.available.return_value = True
        fake.probe_one.return_value = {"alive": True, "home_classes": 5,
                                       "search_count": 3, "error": ""}
        fake.set_remote_enabled.return_value = True
        # 路由里会 config.load() 并清缓存；这里隔离掉真实配置写入
        with self._patch_blocking():
            no_token = await appmod.ext_driver_js_import(make_request(
                "POST", "/v/api/ext/driver/js/import",
                body={"text": "var rule={}"}))
            self.assertEqual(no_token.status_code, 401)

            unlocked = await appmod.ext_driver_unlock(make_request(
                "POST", "/v/api/ext/driver/unlock",
                body={"pass": TEST_CODE}))
            token = (await payload(unlocked))["data"]["token"]
            with mock.patch.dict(sys.modules, {"drpy": fake}), \
                    mock.patch.object(features_mod, "DRPY", True):
                response = await appmod.ext_driver_js_import(make_request(
                    "POST", "/v/api/ext/driver/js/import", token=token,
                    body={"text": "var rule={}", "keyword": "测试"}))
        body = await payload(response)
        self.assertEqual(body["code"], 0, body)
        data = body["data"]
        self.assertTrue(data["ok"], data)
        self.assertEqual(data["source_id"], "drpy-sub-r95c2790abb48")
        self.assertEqual(len(data["steps"]), 6)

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
