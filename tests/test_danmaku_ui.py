"""弹幕播放页与 danmu_api 反代的契约测试。

不联网、不启动真实组件：反代用 httpx.MockTransport 假上游，
播放页只校验关键钩子（hls.js、canvas、play/info、comments 接口）。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import app as appmod
import danmaku


class DanmakuPlayerPageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=appmod.app),
            base_url="http://media.example.com")
        self.addAsyncCleanup(self.client.aclose)

    async def test_player_page_carries_its_hooks(self):
        r = await self.client.get("/v/danmaku/play")
        self.assertEqual(r.status_code, 200)
        html = r.text
        self.assertIn("/v/danmaku/static/hls.min.js", html)
        self.assertIn('<canvas id="dm">', html)
        self.assertIn("/v/api/v1/play/info", html)
        self.assertIn("/v/api/ext/danmaku/comments", html)
        self.assertIn("no-store", (r.headers.get("cache-control") or ""))
        # 渲染性能回归：离屏文本精灵 + 无活跃弹幕时跳过整屏清除。
        for token in ("spriteFor", "S.sprites", "drawImage", "hadDrawn"):
            self.assertIn(token, html)

    async def test_hls_js_is_served_from_assets(self):
        r = await self.client.get("/v/danmaku/static/hls.min.js")
        self.assertEqual(r.status_code, 200)
        self.assertIn("javascript", (r.headers.get("content-type") or ""))
        self.assertGreater(len(r.content), 100_000)


class DanmakuProxyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.seen = []

        def handler(request: httpx.Request) -> httpx.Response:
            self.seen.append(request)
            if request.url.path.endswith("/match"):
                return httpx.Response(200, json={"isMatched": True, "matches": [{"episodeId": 42}],
                                                "echo": request.content.decode()})
            return httpx.Response(200, json={"count": 1, "comments": [{"cid": 1, "p": "1,1,16777215,[x]", "m": "hi"}]})

        real_client = httpx.AsyncClient

        def fake_client(*args, **kwargs):
            kwargs.pop("timeout", None)
            return real_client(transport=httpx.MockTransport(handler), timeout=20.0)

        # 先把测试客户端建好：下面把 httpx.AsyncClient 换掉是全局生效的，
        # 建晚了 ASGITransport 也会被换成 MockTransport。
        self.client = real_client(transport=httpx.ASGITransport(app=appmod.app),
                                  base_url="http://media.example.com")
        self.addAsyncCleanup(self.client.aclose)
        self.patches = [
            patch.object(appmod.httpx, "AsyncClient", fake_client),
            patch.object(danmaku, "enabled", lambda: True),
            patch.object(danmaku, "_external", lambda: True),
            patch.object(danmaku, "base_url", lambda: "http://danmu.test"),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    async def test_post_match_is_forwarded_with_body(self):
        r = await self.client.post("/v/danmaku/api/v2/match", json={"fileName": "庆余年 S02E01"})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["isMatched"])
        self.assertEqual(r.headers.get("access-control-allow-origin"), "*")
        self.assertIn("庆余年", r.json()["echo"])
        self.assertEqual(self.seen[-1].url.path, "/api/v2/match")

    async def test_get_comment_keeps_query_and_path(self):
        r = await self.client.get("/v/danmaku/api/v2/comment/42?format=json&chConvert=1")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["count"], 1)
        sent = self.seen[-1]
        self.assertEqual(sent.url.path, "/api/v2/comment/42")
        self.assertIn("format=json", str(sent.url))

    async def test_options_preflight(self):
        r = await self.client.options("/v/danmaku/api/v2/match")
        self.assertEqual(r.status_code, 204)
        self.assertEqual(r.headers.get("access-control-allow-methods"), "GET, POST, OPTIONS")


class DanmakuProxyDisabledTests(unittest.IsolatedAsyncioTestCase):
    async def test_disabled_returns_503_with_hint(self):
        with patch.object(danmaku, "enabled", lambda: False), \
             patch.object(danmaku, "_external", lambda: False):
            client = httpx.AsyncClient(transport=httpx.ASGITransport(app=appmod.app),
                                       base_url="http://media.example.com")
            try:
                r = await client.post("/v/danmaku/api/v2/match", json={"fileName": "x"})
            finally:
                await client.aclose()
        self.assertEqual(r.status_code, 503)
        self.assertIn("未启用", r.json()["msg"])


class DanmakuCommentsContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_for_title_result_is_marked_enabled_for_player(self):
        fake = {"matched": True, "episode_id": 7, "count": 1,
                "items": [{"time": 1.0, "mode": 1, "color": 16777215, "text": "hi"}]}

        async def _for_title(*a, **k):
            return dict(fake)

        with patch.object(danmaku, "for_title", _for_title), \
             patch.object(danmaku, "running", lambda: True):
            client = httpx.AsyncClient(transport=httpx.ASGITransport(app=appmod.app),
                                       base_url="http://media.example.com")
            try:
                r = await client.post("/v/api/ext/danmaku/comments",
                                      json={"title": "庆余年", "season": 2, "episode": 1})
            finally:
                await client.aclose()
        self.assertEqual(r.status_code, 200)
        data = r.json()["data"]
        self.assertTrue(data["enabled"])
        self.assertEqual(data["count"], 1)


if __name__ == "__main__":
    unittest.main()
