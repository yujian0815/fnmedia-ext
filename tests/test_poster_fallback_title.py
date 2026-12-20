#!/usr/bin/env python3
"""海报兜底：token 里带片名，回源失败时回本地片名海报（JPEG），不再是万用占位。

线上事故背景：热门四库海报墙整墙空卡——豆瓣图床并发下 ConnectTimeout，
_poster_fallback 回 300x450 蓝色 SVG，部分客户端不渲染该 SVG，卡片显示成
空渐变 +「—」。修复：卡片 token 带 t/y，兜底时按片名渲染真实 JPEG。"""
import asyncio
import base64
import json
import os
import sys
import unittest
from unittest.mock import patch

import httpx

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "proxy"))

import inject  # noqa: E402

IMG = "/v/api/v1/sys/img/online/"


def _tok_payload(path: str) -> dict | str:
    raw = path[len(IMG):].split(".")[0]
    raw += "=" * (-len(raw) % 4)
    text = base64.urlsafe_b64decode(raw).decode("utf-8")
    if text.startswith("{"):
        return json.loads(text)
    return text


class TitledTokenTests(unittest.TestCase):
    def test_title_and_year_are_carried(self):
        p = inject._poster_titled("https://img.example/a.jpg", "我活过", "2024")
        self.assertTrue(p.startswith(IMG), p)
        self.assertTrue(p.endswith(".jpg"), p)
        self.assertEqual(_tok_payload(p),
                         {"u": "https://img.example/a.jpg", "t": "我活过", "y": "2024"})

    def test_without_title_keeps_plain_token(self):
        p = inject._poster_titled("https://img.example/a.jpg")
        self.assertTrue(p.startswith(IMG), p)
        self.assertEqual(_tok_payload(p), "https://img.example/a.jpg")

    def test_without_url_but_title_yields_title_only_token(self):
        p = inject._poster_titled("", "无图片", "2026")
        self.assertTrue(p.startswith(IMG), p)
        self.assertEqual(_tok_payload(p),
                         {"u": "", "t": "无图片", "y": "2026"})

    def test_detail_item_posters_carry_title_and_year(self):
        brief = {"guid": "g1", "title": "泥面人", "year": "2025",
                 "poster": "https://img.example/a.jpg", "type_name": "剧情片",
                 "overview": "", "lines": {}}
        with patch("tmdb.enabled", return_value=False):
            row = inject.detail_item(brief)
        for key in ("posters", "backdrops"):
            payload = _tok_payload(row[key])
            self.assertEqual(payload["t"], "泥面人", key)
            self.assertEqual(payload["y"], "2025", key)

    def test_badged_token_carries_title_without_losing_badge(self):
        p = inject._poster_badged("https://img.example/a.jpg", "网盘", None, None,
                                  "狂飙", "2023")
        payload = _tok_payload(p)
        self.assertEqual(payload["u"], "https://img.example/a.jpg")
        self.assertEqual(payload["p"], "网盘")
        self.assertEqual(payload["t"], "狂飙")
        self.assertEqual(payload["y"], "2023")

    def test_badged_token_without_badge_and_with_title_still_titled(self):
        p = inject._poster_badged("https://img.example/a.jpg", "", None, None,
                                  "狂飙", "2023")
        self.assertEqual(_tok_payload(p)["t"], "狂飙")

    def test_poster_for_brief_passes_title(self):
        brief = {"guid": "g1", "title": "泥面人", "year": "2025",
                 "poster": "https://img.example/a.jpg"}
        payload = _tok_payload(inject._poster_for_brief(brief))
        self.assertEqual(payload["t"], "泥面人")
        self.assertEqual(payload["y"], "2025")


class PosterFallbackTests(unittest.IsolatedAsyncioTestCase):
    def _appmod(self):
        import app as appmod
        return appmod

    def test_tok_meta_roundtrip(self):
        appmod = self._appmod()
        tok = inject._poster_titled("https://img.example/a.jpg", "泥面人", "2025")
        tok_path = tok[len(IMG):]
        self.assertEqual(appmod._poster_tok_meta(tok_path), ("泥面人", "2025"))
        plain = inject._poster("https://img.example/a.jpg")[len(IMG):]
        self.assertEqual(appmod._poster_tok_meta(plain), ("", ""))

    async def test_fallback_renders_title_jpeg(self):
        import titleposter
        if not titleposter.available():
            self.skipTest("no bundled font")
        appmod = self._appmod()
        resp = appmod._poster_fallback("泥面人", "2025")
        self.assertEqual(resp.media_type, "image/jpeg")
        self.assertTrue(resp.body.startswith(b"\xff\xd8\xff"), resp.body[:8])

    async def test_fallback_without_title_still_svg(self):
        appmod = self._appmod()
        resp = appmod._poster_fallback()
        self.assertIn("svg", resp.media_type)

    async def test_fallback_degrades_to_svg_when_render_fails(self):
        import titleposter
        appmod = self._appmod()
        with patch.object(titleposter, "render", side_effect=RuntimeError("boom")):
            resp = appmod._poster_fallback("泥面人", "2025")
        self.assertIn("svg", resp.media_type)

    async def test_serve_returns_title_jpeg_when_upstream_times_out(self):
        import titleposter
        if not titleposter.available():
            self.skipTest("no bundled font")
        appmod = self._appmod()
        tok = inject._poster_titled("https://img.example/a.jpg", "泥面人", "2025")
        tok_path = tok[len(IMG):]
        with patch.object(appmod, "_poster_host_dead", return_value=False), \
                patch.object(appmod, "_poster_fetch",
                             side_effect=httpx.ConnectTimeout("boom")), \
                patch.object(appmod, "_poster_host_failed"):
            resp = await appmod._serve_online_poster(tok_path, _Req())
        self.assertEqual(resp.media_type, "image/jpeg")
        self.assertTrue(resp.body.startswith(b"\xff\xd8\xff"), resp.body[:8])

    def test_concurrency_limiter_exists(self):
        appmod = self._appmod()
        self.assertIsInstance(appmod._POSTER_SEM, asyncio.Semaphore)
        want = int(os.environ.get("FNM_POSTER_CONCURRENCY", "6") or 6)
        self.assertEqual(appmod._POSTER_SEM._value, want)


class _Req:
    class query_params:
        @staticmethod
        def get(key, default=""):
            return default


if __name__ == "__main__":
    unittest.main()