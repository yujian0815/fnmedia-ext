"""FongMi / OK影视 弹幕接口反代：地址改写与格式。

客户端（TVBox 系）把「弹幕接口」填成
    http://<NAS>:<端口>/v/danmaku/api/v2/fongmi/danmaku?name={name}&episode={episode}
期望拿到 JSON 数组 [{name, url}]，其中 url 必须从客户端所在的网络可达。
上游 danmu_api 会按它自己看到的请求地址拼（127.0.0.1:<组件端口>），所以代理必须改写。
"""
from __future__ import annotations

import json
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import app as appmod  # noqa: E402

UPSTREAM_ITEMS = [
    {"name": "庆余年 第1集", "url": "http://127.0.0.1:19321/api/v2/comment/10039?format=xml"},
    {"name": "庆余年 第2集", "url": "/api/v2/comment/10040?format=xml"},
]


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        body = json.dumps(UPSTREAM_ITEMS, ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class FongmiProxyTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.port = cls.srv.server_address[1]
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    async def asyncSetUp(self):
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=appmod.app),
            base_url="http://media.example.com:5666")
        self.addAsyncCleanup(self.client.aclose)

    def _patches(self):
        return [
            patch.object(appmod.danmaku, "enabled", lambda: True),
            patch.object(appmod.danmaku, "base_url", lambda: f"http://127.0.0.1:{self.port}"),
        ]

    async def test_urls_are_rewritten_to_the_requesting_host(self):
        for p in self._patches():
            p.start()
            self.addCleanup(p.stop)
        r = await self.client.get(
            "/v/danmaku/api/v2/fongmi/danmaku",
            params={"name": "庆余年", "episode": "第1集"})
        self.assertEqual(r.status_code, 200)
        items = r.json()
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["url"],
                         "http://media.example.com:5666/v/danmaku/api/v2/comment/10039?format=xml")
        # 相对路径也要落到本服务的反代前缀下
        self.assertEqual(items[1]["url"],
                         "http://media.example.com:5666/v/danmaku/api/v2/comment/10040?format=xml")
        self.assertEqual(items[0]["name"], "庆余年 第1集")

    async def test_disabled_component_returns_503(self):
        for p in self._patches():
            p.start()
            self.addCleanup(p.stop)
        with patch.object(appmod.danmaku, "enabled", lambda: False), \
                patch.object(appmod.danmaku, "_external", lambda: False):
            r = await self.client.get("/v/danmaku/api/v2/fongmi/danmaku",
                                      params={"name": "x", "episode": "1"})
        self.assertEqual(r.status_code, 503)


if __name__ == "__main__":
    unittest.main()
