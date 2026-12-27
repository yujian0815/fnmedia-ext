"""分片 URL 签名：阻止 /seg 被当作任意 URL 代理（SSRF）。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qsl, urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import app as appmod
import segprefetch
from starlette.requests import Request
from starlette.responses import StreamingResponse


class _Upstream:
    def __init__(self):
        self.headers = {"content-type": "video/mp2t"}
        self.status_code = 200
        self.closed = False

    async def aiter_raw(self, chunk_size=None):
        yield b"\x47" * 188

    async def aread(self):
        return b"\x47" * 188

    async def aclose(self):
        self.closed = True


def _req(query: str, mg: str = "mg"):
    return Request({"type": "http", "method": "GET",
                    "path": f"/v/media/online/{mg}/seg",
                    "headers": [], "query_string": query.encode()})


def _signed_query(mg: str, src: str, extra: str = "") -> str:
    return appmod._seg_url(mg, src, extra).split("?", 1)[1]


class SegSignatureSecurityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        segprefetch.clear()
        appmod._SEG_SECRET = None

    def tearDown(self):
        segprefetch.clear()

    async def test_unsigned_internal_url_is_rejected_before_upstream(self):
        internal = "http://127.0.0.1:2298/healthz"
        req = _req("u=" + appmod.b64e(internal))
        with patch.object(appmod, "ext_get_stream_retry", new=AsyncMock()) as s, \
                patch.object(appmod, "ext_get_retry", new=AsyncMock()) as b:
            resp = await appmod.hls_seg("mg", req)
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.body, b"bad sig")
        s.assert_not_awaited()
        b.assert_not_awaited()

    async def test_signature_binds_mg_url_and_extra_query(self):
        src = "https://cdn.example.com/a.ts"
        signed = _signed_query("mg", src, "index=0")
        # 换 mg
        with patch.object(appmod, "ext_get_stream_retry", new=AsyncMock()) as s:
            resp = await appmod.hls_seg("other-mg", _req(signed, "other-mg"))
        self.assertEqual(resp.status_code, 403)
        s.assert_not_awaited()
        # 篡改 u 为内网地址，保留原签名
        parts = dict(parse_qsl(signed, keep_blank_values=True))
        parts["u"] = appmod.b64e("http://127.0.0.1:2298/healthz")
        tampered = urlencode(parts)
        with patch.object(appmod, "ext_get_stream_retry", new=AsyncMock()) as s:
            resp = await appmod.hls_seg("mg", _req(tampered))
        self.assertEqual(resp.status_code, 403)
        s.assert_not_awaited()
        # 追加/篡改附加参数
        with patch.object(appmod, "ext_get_stream_retry", new=AsyncMock()) as s:
            resp = await appmod.hls_seg("mg", _req(signed + "&line=evil"))
        self.assertEqual(resp.status_code, 403)
        s.assert_not_awaited()

    async def test_valid_signed_url_still_relays(self):
        src = "https://cdn.example.com/a.ts"
        req = _req(_signed_query("mg", src, "index=0"))
        upstream = _Upstream()
        with patch.object(appmod, "_await_pending_chart", new=AsyncMock(return_value="")), \
                patch.object(appmod, "_pick_episode", return_value={"headers": {}}), \
                patch.object(appmod, "ext_get_stream_retry",
                             new=AsyncMock(return_value=upstream)) as fetch, \
                patch.object(appmod.store, "online_guid_by_media", return_value="og"), \
                patch.object(appmod.linepredict, "record_seg"):
            resp = await appmod.hls_seg("mg", req)
        self.assertEqual(resp.status_code, 200)
        fetch.assert_awaited_once()
        if isinstance(resp, StreamingResponse):
            await resp.body_iterator.aclose()


if __name__ == "__main__":
    unittest.main()
