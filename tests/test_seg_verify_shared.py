"""首片验活单飞/预热复用回归（秒播策略：Range 验活与首片预取并行）。"""
from __future__ import annotations

import asyncio
import os
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx

ROOT = Path(os.environ.get("FNM_REPO_ROOT") or Path(__file__).resolve().parents[1])
for p in (ROOT / "proxy", ROOT / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import app as appmod
import segprefetch

SRC = "https://cdn.example.com/first.ts"


class _FakeRequest:
    def __init__(self, cli):
        self.app = SimpleNamespace(state=SimpleNamespace(ext=cli))
        self.state = SimpleNamespace()
        self.headers = {"user-agent": "Mozilla/5.0"}
        self.query_params = {}

    def url_for(self, *a, **kw):  # pragma: no cover - 仅兜底
        return "http://test/"


def _body():
    line = appmod._seg_url("movie", SRC, "")
    return "#EXTM3U\n#EXTINF:4.0,\n" + line + "\n"


class SegVerifySharedTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        segprefetch.clear()
        appmod._SEG_OK_CACHE.clear()
        appmod._SEG_VERIFY_TASKS.clear()
        appmod._SEG_PREFETCH_TASKS.clear()

    def tearDown(self):
        for task in list(appmod._SEG_VERIFY_TASKS.values()):
            if not task.done():
                task.cancel()
        segprefetch.clear()
        appmod._SEG_OK_CACHE.clear()
        appmod._SEG_VERIFY_TASKS.clear()
        appmod._SEG_PREFETCH_TASKS.clear()

    async def test_verify_task_single_flight_shared_by_main(self):
        calls = []

        async def handler(req):
            calls.append(req)
            self.assertTrue((req.headers.get("range") or "").startswith("bytes="))
            await asyncio.sleep(0.05)
            return httpx.Response(206, content=b"\x47" * 376)

        async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler)) as cli:
            req = _FakeRequest(cli)
            picked = {"line": "cms::a", "headers": {"User-Agent": "ua"}}
            body = _body()
            task = appmod._seg_verify_task(req, picked, SRC)
            self.assertIsNotNone(task)
            self.assertTrue(await appmod._verify_rewritten_first_seg(
                body, req, picked))
            self.assertEqual(len(calls), 1)
            # 验活结果写入正缓存，后续 main 不再回源探测。
            self.assertTrue(await appmod._verify_rewritten_first_seg(
                body, req, picked))
            self.assertEqual(len(calls), 1)

    async def test_kick_starts_verify_and_main_joins_it(self):
        calls = []

        async def handler(req):
            calls.append(req)
            await asyncio.sleep(0.02)
            return httpx.Response(206, content=b"\x47" * 376)

        async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler)) as cli:
            req = _FakeRequest(cli)
            picked = {"line": "cms::a", "headers": {}}
            body = _body()
            with patch.object(appmod, "_client_of",
                              return_value=SimpleNamespace(kind=appmod.clientmod.WEB)), \
                    patch.object(appmod, "_startup_direct", return_value=True), \
                    patch.object(appmod, "_seg_remember_dec"), \
                    patch.object(appmod, "_seg_kick_prefetch") as kick:
                kick.side_effect = lambda _r, url, *_a, **_kw: (
                    segprefetch.try_begin(url))
                appmod._kick_first_seg_for_picked(req, picked, body)
                kick.assert_called_once()
                self.assertIn(SRC, appmod._SEG_VERIFY_TASKS)
                self.assertTrue(await appmod._verify_rewritten_first_seg(
                    body, req, picked))
            self.assertEqual(len(calls), 1)

    async def test_prefetch_completion_wins_over_slow_range(self):
        calls = []

        async def handler(req):
            calls.append(req)
            await asyncio.sleep(2.0)
            return httpx.Response(206, content=b"\x47" * 376)

        async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler)) as cli:
            req = _FakeRequest(cli)
            picked = {"line": "cms::a", "headers": {}}
            body = _body()
            with patch.object(appmod, "_client_of",
                              return_value=SimpleNamespace(kind=appmod.clientmod.WEB)), \
                    patch.object(appmod, "_startup_direct", return_value=True), \
                    patch.object(appmod, "_seg_remember_dec"), \
                    patch.object(appmod, "_seg_kick_prefetch") as kick:
                kick.side_effect = lambda _r, url, *_a, **_kw: (
                    segprefetch.try_begin(url))
                appmod._kick_first_seg_for_picked(req, picked, body)

                async def _complete_prefetch():
                    await asyncio.sleep(0.05)
                    segprefetch.put(SRC, 200,
                                    {"content-type": "video/mp2t"},
                                    b"\x47" * 376)
                asyncio.create_task(_complete_prefetch())
                t0 = time.monotonic()
                ok = await appmod._verify_rewritten_first_seg(
                    body, req, picked)
                elapsed = time.monotonic() - t0
            # 整片预取先到就直接算验活成功，不再等 2s 的 Range 探测。
            self.assertTrue(ok)
            self.assertLess(elapsed, 0.6)
            self.assertEqual(len(calls), 1)

    async def test_shared_verify_false_keeps_failover_result(self):
        calls = []

        async def handler(req):
            calls.append(req)
            await asyncio.sleep(0.02)
            return httpx.Response(404)

        async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler)) as cli:
            req = _FakeRequest(cli)
            picked = {"line": "cms::a", "headers": {}}
            body = _body()
            task = appmod._seg_verify_task(req, picked, SRC)
            self.assertIsNotNone(task)
            self.assertFalse(await appmod._verify_rewritten_first_seg(
                body, req, picked))
            self.assertFalse(task.result())
            self.assertEqual(len(calls), 1)
            self.assertNotIn(SRC, appmod._SEG_OK_CACHE)

    async def test_plain_request_without_ext_client_skips_background(self):
        req = SimpleNamespace()
        self.assertIsNone(appmod._seg_verify_task(req, {}, SRC))

