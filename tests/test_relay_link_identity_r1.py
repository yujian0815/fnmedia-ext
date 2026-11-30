"""R1：交到客户端的播放链接必须能被紧接着的请求解析。

覆盖（单元级，不需要起服务）：
- `_stream_link_media_guid` 在固定线/iOS 且没有 media_guid 时返回空串，
  绝不退回行级 guid；
- `_stream_play_link` 对空身份抛 ValueError（漏判必须在回归里炸出来）；
- 请求路径调用点先判空，空身份不调用 `_stream_play_link`；
- error_code 枚举集合 == 代码里真实出现的取值集合；
- `relay_link_resolve_miss` 按原因累计，且进 status。
"""
from __future__ import annotations

import os
import re
import sys
import json
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "proxy"))

import app as appmod  # noqa: E402

APP_PY = Path(appmod.__file__)


class LinkIdentityTests(unittest.TestCase):
    def test_fixed_without_video_streams_returns_empty_not_row_guid(self):
        guid = "fnmedia-line-item:abc123"
        sl = {"video_streams": []}
        got = appmod._stream_link_media_guid(guid, sl, None, {"line": "l"})
        self.assertEqual(got, "", "固定线缺少 media guid 时不得退回行级 guid")

    def test_fixed_with_video_streams_uses_media_guid(self):
        guid = "fnmedia-line-item:abc123"
        sl = {"video_streams": [{"media_guid": "26eeda9a41f73ea12eaf071ec86c9eec"}]}
        got = appmod._stream_link_media_guid(guid, sl, None, {"line": "l"})
        self.assertEqual(got, "26eeda9a41f73ea12eaf071ec86c9eec")

    def test_non_fixed_keeps_guid(self):
        guid = "8633b7670fc01b81130b75964c899717"
        self.assertEqual(
            appmod._stream_link_media_guid(guid, {"video_streams": []}, None, None), guid)

    def test_stream_play_link_rejects_empty_identity(self):
        target = {"line": "custom_x::y", "index": 0, "url": "http://example/1.m3u8"}
        with self.assertRaises(ValueError):
            appmod._stream_play_link(target, "")
        # 冻结 QA 契约：目标为空时返回空串、不抛（调用方不得 500）。
        for bad in (None, {}):
            self.assertEqual(appmod._stream_play_link(bad, "mg-x", None), "")

    def test_missing_identity_never_reaches_link_minting(self):
        """前置判断必须挡住铸造：用调用事实证明，不 grep 源码文本。"""
        target = {"line": "custom_x::y", "index": 0, "url": "http://example/1.m3u8"}
        sl = {"video_streams": []}
        with unittest.mock.patch.object(
                appmod, "_stream_play_link",
                side_effect=AssertionError("不应铸造 play_link")) as mint:
            got = appmod._attach_stream_play_link(
                "fnmedia-line-item:x", sl, target, None, {"line": "l"})
        self.assertFalse(mint.called, "空身份不得调用 _stream_play_link")
        self.assertEqual(got, "")
        self.assertEqual(sl["play_link"], "")
        self.assertEqual(sl["error_code"], "media_guid_unavailable")

    def test_present_identity_mints_link_with_media_guid(self):
        """正对照：有 media guid 时才铸造，且用 media 级身份。"""
        target = {"line": "custom_x::y", "index": 0, "url": "http://example/1.m3u8"}
        sl = {"video_streams": [{"media_guid": "26eeda9a41f73ea12eaf071ec86c9eec"}]}
        with unittest.mock.patch.object(
                appmod, "_stream_play_link", return_value="/v/media/online/x/relay") as mint:
            got = appmod._attach_stream_play_link(
                "fnmedia-line-item:x", sl, target, None, {"line": "l"})
        self.assertEqual(got, "26eeda9a41f73ea12eaf071ec86c9eec")
        self.assertEqual(sl["play_link"], "/v/media/online/x/relay")
        self.assertEqual(mint.call_args[0][1], "26eeda9a41f73ea12eaf071ec86c9eec")

    def test_error_code_enum_is_single_source(self):
        """枚举由 app.PLAY_LINK_ERROR_CODES 单源派生，不靠 grep 字面量。"""
        self.assertEqual(set(appmod.PLAY_LINK_ERROR_CODES),
                         {"media_guid_unavailable", "line_not_ready"})
        for code in appmod.PLAY_LINK_ERROR_CODES:
            self.assertEqual(appmod._play_link_error(code), code)
        with self.assertRaises(ValueError):
            appmod._play_link_error("row_guid_unsupported")

    def test_both_error_codes_are_reachable_by_behavior(self):
        """两个取值都必须有真实触发路径，否则枚举里会有永不出现的死值。"""
        # media_guid_unavailable：固定线缺 video_streams 时身份为空。
        self.assertEqual(
            appmod._stream_link_media_guid("fnmedia-line-item:x",
                                           {"video_streams": []}, None, {"line": "l"}),
            "")
        # line_not_ready：_pick_episode 解析失败时的机器可读响应。
        import asyncio

        def _boom(_mg, _request):
            return None

        with unittest.mock.patch.object(appmod, "_pick_episode", _boom):
            resp = asyncio.run(appmod.ios_relay("row-or-unknown", None))
        self.assertEqual(resp.status_code, 404)
        body = resp.body.decode("utf-8")
        self.assertIn('"error_code":"line_not_ready"', body.replace(" ", ""))
        self.assertIn("no-store", resp.headers.get("cache-control", ""))

    def test_resolve_miss_counter_is_monotonic_delta(self):
        before = dict(appmod._RELAY_LINK_MISS)
        appmod._relay_link_resolve_miss("line_not_ready")
        appmod._relay_link_resolve_miss("line_not_ready")
        after = dict(appmod._RELAY_LINK_MISS)
        self.assertEqual(after.get("line_not_ready", 0) - before.get("line_not_ready", 0), 2)
        src = APP_PY.read_text(encoding="utf-8")
        self.assertIn('"relay_link_resolve_miss": dict(_RELAY_LINK_MISS)', src,
                      "计数必须进 /v/api/ext/status")

class PlayPlayPassthroughTests(unittest.TestCase):
    """官方信封总带 code（成功=0）：按值判，官方可播不得被转 4xx。"""

    def _req(self, payload):
        from starlette.requests import Request
        raw = json.dumps(payload).encode()

        async def receive():
            return {"type": "http.request", "body": raw, "more_body": False}

        scope = {"type": "http", "method": "POST",
                 "path": "/v/api/v1/play/play",
                 "headers": [(b"content-type", b"application/json")],
                 "query_string": b""}
        return Request(scope, receive)

    def _run(self, upstream_payload):
        import asyncio
        from starlette.responses import JSONResponse

        async def fake_forward(_request):
            return JSONResponse(upstream_payload, status_code=200)

        req = self._req({"media_guid": "mg-official"})
        with unittest.mock.patch.object(appmod.store, "resolve_media_guid", lambda _m: None), \
                unittest.mock.patch.object(appmod, "_fixed_media_target", lambda *_a, **_k: None), \
                unittest.mock.patch.object(appmod, "forward_upstream", fake_forward):
            return asyncio.run(appmod.play_play(req))

    def test_official_success_passes_through(self):
        before = dict(appmod._RELAY_LINK_MISS)
        resp = self._run({"code": 0, "msg": "", "data": {"play_link": "/v/media/online/x/preset.m3u8"}})
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b"preset.m3u8", bytes(resp.body))
        after = dict(appmod._RELAY_LINK_MISS)
        self.assertEqual(after.get("line_not_ready", 0) - before.get("line_not_ready", 0), 0,
                         "官方成功响应不得计入 line_not_ready")

    def test_official_auth_failed_becomes_4xx(self):
        before = dict(appmod._RELAY_LINK_MISS)
        resp = self._run({"code": -2, "msg": "Auth Failed"})
        self.assertGreaterEqual(resp.status_code, 400)
        body = bytes(resp.body).decode("utf-8")
        self.assertIn('"error_code":"line_not_ready"', body)
        self.assertIn('"reason":"line_not_ready"', body)
        after = dict(appmod._RELAY_LINK_MISS)
        self.assertEqual(after.get("line_not_ready", 0) - before.get("line_not_ready", 0), 1)


if __name__ == "__main__":
    unittest.main()