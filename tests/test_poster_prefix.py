#!/usr/bin/env python3
"""海报 URL 前缀回归：飞牛前置网关只转发 /v/*，裸 /online/* 会 404。

生产实测公网入口 GET /online/<tok>.jpg → 404（影视 Web 自己的 nginx），
而 /v/api/v1/sys/img/online/<tok>.jpg → 200，卡片因此长期显示占位图。"""
import os
import sys
import unittest
from unittest.mock import AsyncMock, patch

import httpx

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "proxy"))

import inject  # noqa: E402

IMG = "/v/api/v1/sys/img/online/"


class PosterPrefixTests(unittest.TestCase):
    def test_plain_poster_uses_v_prefix(self):
        p = inject._poster("https://img.example/a.jpg")
        self.assertTrue(p.startswith(IMG), p)
        self.assertTrue(p.endswith(".jpg"), p)
        self.assertFalse(p.startswith("/online/"), p)

    def test_badged_poster_uses_v_prefix(self):
        p = inject._poster_badged("https://img.example/a.jpg", "网盘", 1, 2)
        self.assertTrue(p.startswith(IMG), p)

    def test_backdrop_keeps_crop_param(self):
        p = inject._backdrop("https://img.example/a.jpg")
        self.assertTrue(p.startswith(IMG), p)
        self.assertTrue(p.endswith("?crop=16x9"), p)

    def test_empty_poster_stays_empty(self):
        self.assertEqual(inject._poster(""), "")
        self.assertEqual(inject._poster("/local/path.jpg"), "/local/path.jpg")



class NativeDoublePrefixTests(unittest.IsolatedAsyncioTestCase):
    """安卓/iOS 原生客户端会把相对海报路径再套一层 /v/api/v1/sys/img/ 前缀。

    1.4.20 之前海报是 /online/<tok>.jpg，客户端拼接后恰好落到 …/sys/img/online/…
    正式路由；改成 /v/api/v1/sys/img/online/<tok>.jpg 后拼接结果变成
    …/sys/img/v/api/v1/sys/img/online/<tok>.jpg，未命中路由 → 原生端首页封面全空。
    """

    async def test_double_prefixed_online_poster_route(self):
        import app as appmod

        tok = inject._poster("https://img.example/a.jpg")
        self.assertTrue(tok.startswith(IMG), tok)
        doubled = "/v/api/v1/sys/img" + tok
        self.assertIn("/v/api/v1/sys/img/v/api/v1/sys/img/online/", doubled)
        with patch.object(appmod, "_serve_online_poster",
                          new=AsyncMock(return_value=appmod.Response(
                              content=b"IMG", media_type="image/jpeg"))):
            async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=appmod.app),
                    base_url="http://poster.test") as cli:
                for url in (tok, doubled):
                    resp = await cli.get(url)
                    self.assertEqual(resp.status_code, 200, url)
                    self.assertEqual(resp.content, b"IMG", url)


if __name__ == "__main__":
    unittest.main()