"""海报代理 SSRF 回归：token 必须签名；跨主机重定向不得进入内网。"""
from __future__ import annotations

import asyncio
import base64
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from starlette.requests import Request

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import app as appmod
import inject

IMG = inject._IMG_BASE
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 32


def _req():
    return Request({"type": "http", "method": "GET",
                    "path": "/v/api/v1/sys/img/online/x.jpg",
                    "query_string": b"", "headers": []})


def _unsigned(url: str) -> str:
    tok = base64.urlsafe_b64encode(url.encode()).decode().rstrip("=")
    return tok + ".jpg"


def _signed(url: str) -> str:
    return inject._poster(url)[len(IMG):]


class PosterTokenSecurityTests(unittest.IsolatedAsyncioTestCase):
    async def test_unsigned_internal_token_is_not_fetched(self):
        fetch = AsyncMock()
        with patch.object(appmod, "_poster_fetch", fetch):
            resp = await appmod._serve_online_poster(
                _unsigned("http://127.0.0.1:2298/healthz"), _req())
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.headers["content-type"].startswith("image/"))
        fetch.assert_not_awaited()

    async def test_unsigned_external_token_is_not_fetched(self):
        fetch = AsyncMock()
        with patch.object(appmod, "_poster_fetch", fetch):
            resp = await appmod._serve_online_poster(
                _unsigned("https://img.example/a.jpg"), _req())
        self.assertEqual(resp.status_code, 200)
        fetch.assert_not_awaited()

    async def test_tampered_signed_token_is_rejected(self):
        tok = _signed("https://img.example/a.jpg")
        base, sig, _ext = tok.split(".", 2)
        tampered = f"{base}.{'0' * len(sig)}.jpg"
        fetch = AsyncMock()
        with patch.object(appmod, "_poster_fetch", fetch):
            resp = await appmod._serve_online_poster(tampered, _req())
        self.assertEqual(resp.status_code, 200)
        fetch.assert_not_awaited()

    async def test_signed_lan_wrapper_still_fetches(self):
        # 旧版红果 hghub 局域网图床包装（真实生产配置）：签名 token 仍可回源。
        url = ("http://192.168.31.168:18821/img/hghub?u="
               "https%3A%2F%2Fimg.example%2Fa.jpg")
        fetch = AsyncMock(return_value=httpx.Response(
            200, content=JPEG, headers={"content-type": "image/jpeg"}))
        with patch.object(appmod, "_poster_fetch", fetch):
            resp = await appmod._serve_online_poster(_signed(url), _req())
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.body, JPEG)
        fetch.assert_awaited_once()

    async def test_cross_host_redirect_to_internal_is_blocked(self):
        seen = []

        class RedirectClient:
            async def get(self, url, **kw):
                seen.append(url)
                return httpx.Response(302, headers={
                    "location": "http://127.0.0.1:2298/healthz"})

        with patch.object(appmod, "_poster_http", return_value=RedirectClient()):
            with self.assertRaises(ValueError):
                await appmod._poster_fetch(
                    _req(), "https://img.example/r.jpg", {}, "img.example")
        self.assertEqual(seen, ["https://img.example/r.jpg"])

    async def test_same_host_redirect_is_followed_manually(self):
        seen = []

        class RedirectClient:
            async def get(self, url, **kw):
                seen.append(url)
                if len(seen) == 1:
                    return httpx.Response(302, headers={"location": "/a2.jpg"})
                return httpx.Response(200, content=JPEG,
                                      headers={"content-type": "image/jpeg"})

        with patch.object(appmod, "_poster_http", return_value=RedirectClient()):
            r = await appmod._poster_fetch(
                _req(), "https://img.example/a.jpg", {}, "img.example")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(seen, ["https://img.example/a.jpg",
                                "https://img.example/a2.jpg"])

    def test_redirect_safety_helper_blocks_private_and_single_label(self):
        for bad in ("http://127.0.0.1/x", "http://localhost/x",
                    "http://10.1.2.3/x", "http://[::1]/x",
                    "http://intranet/x", "file:///etc/passwd"):
            self.assertFalse(appmod._poster_url_safe(bad), bad)
        self.assertTrue(appmod._poster_url_safe("https://img.example/x"))


if __name__ == "__main__":
    unittest.main()
