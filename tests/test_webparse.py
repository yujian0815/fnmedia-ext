#!/usr/bin/env python3
"""Web-page parsing for DRPY jx results (Tencent getinfo + generic sniff)."""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import webparse


class WebParseTests(unittest.IsolatedAsyncioTestCase):
    async def test_tencent_page_resolves_to_mp4(self):
        payload = {
            "em": 0,
            "vl": {"vi": [{
                "fn": "gzc_1000102.mp4",
                "fvkey": "TESTKEY",
                "ul": {"ui": [{"url": "http://cdn.test/path/"}]},
            }]},
        }
        seen = {}

        def handler(request):
            seen["url"] = str(request.url)
            seen["ua"] = request.headers.get("user-agent", "")
            return httpx.Response(
                200, text="QZOutputJson=" + json.dumps(payload) + ";")

        async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler)) as client:
            found = await webparse.resolve(
                client,
                "https://v.qq.com/x/cover/mzc0020062b3p6v/r4102ph2iie.html")
        self.assertIsNotNone(found)
        url, headers = found
        self.assertEqual(url, "http://cdn.test/path/gzc_1000102.mp4?vkey=TESTKEY")
        self.assertIn("vids=r4102ph2iie", seen["url"])
        self.assertIn("Mozilla/5.0", seen["ua"])
        self.assertEqual(headers["Referer"], "https://v.qq.com/")

    async def test_unknown_page_returns_none(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda _: httpx.Response(404))) as client:
            found = await webparse.resolve(
                client, "https://not-video.example/watch/1")
        self.assertIsNone(found)


if __name__ == "__main__":
    unittest.main()
