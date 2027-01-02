"""弹幕注入层（/v 页面自动挂载）的契约测试。

不联网、不碰真实 state：只校验代理改写 HTML 的三个不变量——
  1) 只在弹幕组件可用时注入；
  2) 注入标签落在 </body> 前、且对同一份响应幂等；
  3) gzip 响应能解压改写（改写后由调用方去掉 content-encoding）。
"""
from __future__ import annotations

import gzip
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import app as appmod
import danmaku


class InjectHtmlTests(unittest.TestCase):
    def test_tag_is_inserted_before_body_end(self):
        out = appmod._dm_inject_html(b"<html><body><div>x</div></body></html>", "")
        self.assertIsNotNone(out)
        tag = appmod._DANMAKU_INJECT_TAG.encode()
        self.assertIn(tag, out)
        self.assertTrue(out.endswith(b"</body></html>"))
        self.assertEqual(out.count(tag), 1)

    def test_is_idempotent(self):
        once = appmod._dm_inject_html(b"<html><body></body></html>", "")
        twice = appmod._dm_inject_html(once, "")
        self.assertIsNone(twice, "已经注入过的页面不能再插一次")

    def test_without_body_tag_appends(self):
        out = appmod._dm_inject_html(b"<div>fragment</div>", "")
        self.assertTrue(out.endswith(appmod._DANMAKU_INJECT_TAG.encode()))

    def test_gzip_payload_is_decoded_and_rewritten(self):
        raw = b"<html><body><p>hi</p></body></html>"
        out = appmod._dm_inject_html(gzip.compress(raw), "gzip")
        self.assertIsNotNone(out)
        # 改写后是明文（调用方负责去掉 content-encoding）
        self.assertIn(b"<p>hi</p>", out)
        self.assertIn(appmod._DANMAKU_INJECT_TAG.encode(), out)

    def test_brotli_is_left_untouched(self):
        self.assertIsNone(appmod._dm_inject_html(b"\x00\x01", "br"))

    def test_broken_gzip_returns_none(self):
        self.assertIsNone(appmod._dm_inject_html(b"not-gzip", "gzip"))


class InjectGateTests(unittest.TestCase):
    def test_gate_open_when_component_running(self):
        with patch.object(danmaku, "enabled", return_value=True), \
             patch.object(danmaku, "_external", return_value=False), \
             patch.object(danmaku, "running", return_value=False):
            self.assertTrue(appmod._dm_want_inject())

    def test_gate_open_for_external_instance(self):
        with patch.object(danmaku, "enabled", return_value=False), \
             patch.object(danmaku, "_external", return_value=True), \
             patch.object(danmaku, "running", return_value=False):
            self.assertTrue(appmod._dm_want_inject())

    def test_gate_closed_by_default(self):
        with patch.object(danmaku, "enabled", return_value=False), \
             patch.object(danmaku, "_external", return_value=False), \
             patch.object(danmaku, "running", return_value=False):
            self.assertFalse(appmod._dm_want_inject())

    def test_gate_never_raises(self):
        with patch.object(danmaku, "enabled", side_effect=RuntimeError("boom")):
            self.assertFalse(appmod._dm_want_inject())


class InjectRouteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=appmod.app),
            base_url="http://media.example.com")
        self.addAsyncCleanup(self.client.aclose)

    async def test_inject_js_is_served(self):
        r = await self.client.get("/v/danmaku/inject.js")
        self.assertEqual(r.status_code, 200)
        self.assertIn("javascript", r.headers.get("content-type", ""))
        self.assertIn("__fnmediaDanmaku", r.text)
        self.assertIn("/v/api/ext/danmaku/status", r.text)
        self.assertIn("/v/api/ext/danmaku/comments", r.text)
        # play/info 必须走页面已加载的官方客户端签名，不能裸 fetch（会 invalid sign）。
        self.assertIn("function officialApi", r.text)
        self.assertIn("client.play.info", r.text)
        self.assertIn("loadPlayInfo(guid)", r.text)
        # issue #133 增强版设置面板：持久化、密度/上限、屏蔽、快捷键与全屏重挂。
        for token in (
            "fnmedia-danmaku-settings-v1",
            "setSetting",
            "rebuildComments",
            "mergeDuplicates",
            "subtitleAvoid",
            "fullscreenchange",
            "window.__fnmediaDanmakuTest",
            # 渲染性能回归：布局检查不能每帧执行；文本用离屏精灵缓存，
            # 无活跃弹幕时不再每帧清空整张画布。
            "scheduleFit",
            "lastFitCheck",
            "spriteFor",
            "drawImage",
            "hadDrawn",
        ):
            self.assertIn(token, r.text)
        # tick 中不得无条件调用 fit()（曾导致每帧强制回流 + 样式重写）
        tick_src = r.text[r.text.index("function tick(now)"):r.text.index("function loadDanmaku()")]
        self.assertEqual(tick_src.count("fit();"), 1)
        self.assertIn("lastFitCheck > 500", tick_src)

    async def test_inject_js_is_not_cacheable(self):
        r = await self.client.get("/v/danmaku/inject.js")
        self.assertIn("no-cache", (r.headers.get("cache-control") or ""))


class ForwardInjectTests(unittest.IsolatedAsyncioTestCase):
    """走真实 catch-all → forward_upstream_streaming，验证注入与「缺失资源 404」。"""

    PAGE = b"<html><body><h1>fnOS</h1></body></html>"

    async def asyncSetUp(self):
        def handler(request: httpx.Request) -> httpx.Response:
            # 上游对任何路径都回 200 + text/html（和真实 trim_media 的分块回退一致）
            return httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"},
                                  content=self.PAGE)

        transport = httpx.MockTransport(handler)
        self.up = httpx.AsyncClient(transport=transport)
        self.addAsyncCleanup(self.up.aclose)
        patcher = patch.object(appmod, "up_client", lambda req: self.up)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=appmod.app),
            base_url="http://media.example.com")
        self.addAsyncCleanup(self.client.aclose)

    async def test_missing_asset_is_404_not_html(self):
        r = await self.client.get("/v/assets/gone-abc123.js")
        self.assertEqual(r.status_code, 404)
        self.assertNotIn("<html", r.text)

    async def test_page_is_untouched_when_component_off(self):
        with patch.object(appmod, "_dm_want_inject", return_value=False):
            r = await self.client.get("/v/")
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("/v/danmaku/inject.js", r.text)

    async def test_page_gets_script_when_component_ready(self):
        with patch.object(appmod, "_dm_want_inject", return_value=True):
            r = await self.client.get("/v/")
        self.assertEqual(r.status_code, 200)
        self.assertIn('/v/danmaku/inject.js', r.text)
        self.assertLess(r.text.index("/v/danmaku/inject.js"), r.text.index("</body>"))


if __name__ == "__main__":
    unittest.main()
