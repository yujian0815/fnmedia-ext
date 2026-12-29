"""分片并行预拉取窗口 + 内存缓存池（2026-12-29）回归。"""
from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import app as appmod  # noqa: E402
import config as configmod  # noqa: E402
import segprefetch  # noqa: E402
from starlette.requests import Request  # noqa: E402
from starlette.responses import StreamingResponse  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
SRC_A = "https://cdn.example.com/w-a.ts"
SRC_B = "https://cdn.example.com/w-b.ts"
SRC_C = "https://cdn.example.com/w-c.ts"
SRC_D = "https://cdn.example.com/w-d.ts"
SRC_E = "https://cdn.example.com/w-e.ts"


class FakeResponse:
    def __init__(self, chunks=(b"abc",), headers=None, status=200):
        self.chunks = list(chunks)
        self.headers = headers or {"content-type": "video/mp2t"}
        self.status_code = status
        self.closed = False

    async def aiter_raw(self, chunk_size=None):
        for c in self.chunks:
            yield c

    async def aread(self):
        return b"".join(self.chunks)

    @property
    def content(self):
        return b"".join(self.chunks)

    async def aclose(self):
        self.closed = True


def _req(src=SRC_A, headers=None):
    params = {"u": appmod.b64e(src)}
    params["s"] = appmod._seg_sig("mg", src, "")
    qs = urlencode(params)
    return Request({"type": "http", "method": "GET", "path": "/seg",
                    "headers": headers or [], "query_string": qs.encode()})


class WindowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._old = {
            "enabled": segprefetch.ENABLED,
            "lookahead": segprefetch.LOOKAHEAD,
            "concurrency": segprefetch.CONCURRENCY,
            "cache_ttl": segprefetch.CACHE_TTL,
            "cache_mb": segprefetch.CACHE_BYTES_MAX // (1024 * 1024),
        }
        segprefetch.clear()
        appmod._SEG_PREFETCH_SEM = None

    def tearDown(self):
        segprefetch.configure(**self._old)
        segprefetch.clear()
        appmod._SEG_PREFETCH_SEM = None

    def test_window_of_returns_ahead_in_order(self):
        segprefetch.register_chain([SRC_A, SRC_B, SRC_C, SRC_D, SRC_E])
        segprefetch.configure(lookahead=3)
        self.assertEqual(segprefetch.window_of(SRC_A),
                         [SRC_B, SRC_C, SRC_D])
        self.assertEqual(segprefetch.window_of(SRC_C), [SRC_D, SRC_E])
        self.assertEqual(segprefetch.window_of(SRC_E), [])
        self.assertEqual(segprefetch.window_of(SRC_A, 1), [SRC_B])

    def test_window_stops_at_end_and_cycle(self):
        segprefetch.register_chain([SRC_A, SRC_B])
        self.assertEqual(segprefetch.window_of(SRC_A, 5), [SRC_B])
        # 人工制造环：window_of 必须终止且不重复返回
        segprefetch._next[SRC_B] = segprefetch._next[SRC_A]
        self.assertEqual(segprefetch.window_of(SRC_A, 5), [SRC_B])

    def test_cache_pool_keeps_multiple_prefetched_segments(self):
        for i, u in enumerate((SRC_B, SRC_C, SRC_D)):
            self.assertTrue(segprefetch.put(u, 200, {"content-type": "video/mp2t"},
                                            b"seg%d" % i))
        for i, u in enumerate((SRC_B, SRC_C, SRC_D)):
            hit = segprefetch.take(u)
            self.assertIsNotNone(hit)
            self.assertEqual(hit[2], b"seg%d" % i)

    def test_configure_clamps_and_disabled_clears_pool(self):
        segprefetch.put(SRC_A, 200, {}, b"x")
        segprefetch.configure(enabled=True, lookahead=999, concurrency=0,
                              cache_ttl=9999, cache_mb=1)
        self.assertEqual(segprefetch.LOOKAHEAD, 8)
        self.assertEqual(segprefetch.CONCURRENCY, 1)
        self.assertEqual(segprefetch.CACHE_TTL, 600.0)
        self.assertEqual(segprefetch.CACHE_BYTES_MAX, 8 * 1024 * 1024)
        segprefetch.configure(enabled=False)
        self.assertFalse(segprefetch.ENABLED)
        self.assertEqual(segprefetch.depth(), 0)
        self.assertFalse(segprefetch.put(SRC_A, 200, {}, b"x"))

    def test_memguard_trim_drops_oldest_half(self):
        with patch.object(segprefetch, "CACHE_MAX", 4), \
                patch.object(segprefetch, "CACHE_BYTES_MAX", 1024):
            for u in (SRC_A, SRC_B, SRC_C, SRC_D):
                segprefetch.put(u, 200, {}, b"x")
            dropped = segprefetch.trim(1)
        self.assertGreaterEqual(dropped, 2)
        self.assertEqual(list(segprefetch._cache), [SRC_C, SRC_D])

    def _patches(self, upstream=None):
        upstream = upstream or FakeResponse()
        return (
            patch.object(appmod, "_await_pending_chart",
                         new=AsyncMock(return_value="")),
            patch.object(appmod, "_pick_episode", return_value={
                "headers": {}, "line": "lzi::lzm3u8",
                "online_guid": "og", "index": 0}),
            patch.object(appmod, "ext_get_stream_retry",
                         new=AsyncMock(return_value=upstream)),
            patch.object(appmod.store, "online_guid_by_media",
                         return_value="og"),
            patch.object(appmod.linepredict, "record_seg"),
        )

    async def test_cache_hit_primes_parallel_window(self):
        segprefetch.configure(lookahead=3, concurrency=2)
        segprefetch.register_chain([SRC_A, SRC_B, SRC_C, SRC_D, SRC_E])
        segprefetch.put(SRC_A, 200, {"content-type": "video/mp2t"}, b"cur")
        captured = []
        bg = AsyncMock(return_value=FakeResponse(chunks=(b"next",)))
        ps = self._patches()
        with ps[0], ps[1], ps[2], ps[3], ps[4], \
                patch.object(appmod, "_bg_task",
                             side_effect=lambda c: _spawn(c, captured)), \
                patch.object(appmod, "ext_get_retry", new=bg):
            resp = await appmod.hls_seg("mg", _req(SRC_A))
            self.assertEqual(resp.body, b"cur")
            self.assertEqual(len(captured), 3)
            await asyncio.gather(*captured)
        urls = [c.args[1] for c in bg.await_args_list]
        self.assertEqual(urls, [SRC_B, SRC_C, SRC_D])
        for u in (SRC_B, SRC_C, SRC_D):
            self.assertIsNotNone(segprefetch.take(u))
        # 只预取有限窗口，不拉第 5 片
        self.assertIsNone(segprefetch.take(SRC_E))

    async def test_window_prefetch_runs_in_parallel_up_to_concurrency(self):
        segprefetch.configure(lookahead=3, concurrency=2)
        segprefetch.register_chain([SRC_A, SRC_B, SRC_C, SRC_D])
        segprefetch.put(SRC_A, 200, {"content-type": "video/mp2t"}, b"cur")
        state = {"active": 0, "max": 0}

        async def slow_get(*a, **kw):
            state["active"] += 1
            state["max"] = max(state["max"], state["active"])
            await asyncio.sleep(0.05)
            state["active"] -= 1
            return FakeResponse(chunks=(b"next",))

        captured = []
        ps = self._patches()
        with ps[0], ps[1], ps[2], ps[3], ps[4], \
                patch.object(appmod, "_bg_task",
                             side_effect=lambda c: _spawn(c, captured)), \
                patch.object(appmod, "ext_get_retry", new=slow_get):
            await appmod.hls_seg("mg", _req(SRC_A))
            await asyncio.gather(*captured)
        self.assertEqual(len(captured), 3)
        self.assertEqual(state["max"], 2)
        for u in (SRC_B, SRC_C, SRC_D):
            self.assertIsNotNone(segprefetch.take(u))

    async def test_upstream_success_kicks_ahead_window(self):
        segprefetch.configure(lookahead=2, concurrency=2)
        segprefetch.register_chain([SRC_A, SRC_B, SRC_C])
        captured = []
        fetched = FakeResponse(chunks=(b"next",))
        ps = self._patches(FakeResponse(chunks=(b"current",)))
        with ps[0], ps[1], ps[2] as stream_get, ps[3], ps[4], \
                patch.object(appmod, "_bg_task",
                             side_effect=lambda c: _spawn(c, captured)), \
                patch.object(appmod, "ext_get_retry", new=AsyncMock(return_value=fetched)) as bg:
            resp = await appmod.hls_seg("mg", _req(SRC_A))
            self.assertIsInstance(resp, StreamingResponse)
            self.assertEqual(len(captured), 2)
            await asyncio.gather(*captured)
        self.assertEqual([c.args[1] for c in bg.await_args_list],
                         [SRC_B, SRC_C])
        self.assertIsNotNone(segprefetch.take(SRC_B))
        self.assertIsNotNone(segprefetch.take(SRC_C))

    async def test_lookahead_one_keeps_single_next_semantics(self):
        segprefetch.configure(lookahead=1)
        segprefetch.register_chain([SRC_A, SRC_B, SRC_C])
        segprefetch.put(SRC_A, 200, {"content-type": "video/mp2t"}, b"cur")
        captured = []
        bg = AsyncMock(return_value=FakeResponse(chunks=(b"next",)))
        ps = self._patches()
        with ps[0], ps[1], ps[2], ps[3], ps[4], \
                patch.object(appmod, "_bg_task",
                             side_effect=lambda c: _spawn(c, captured)), \
                patch.object(appmod, "ext_get_retry", new=bg):
            await appmod.hls_seg("mg", _req(SRC_A))
            await asyncio.gather(*captured)
        self.assertEqual([c.args[1] for c in bg.await_args_list], [SRC_B])
        self.assertIsNone(segprefetch.take(SRC_C))


def _spawn(coro, bucket):
    task = asyncio.create_task(coro)
    bucket.append(task)
    return task


class ConfigDefaultsTests(unittest.TestCase):
    def test_defaults_and_admin_ui_controls(self):
        self.assertIs(configmod.DEFAULTS["seg_prefetch_enabled"], True)
        self.assertEqual(configmod.DEFAULTS["seg_prefetch_ahead"], 3)
        self.assertEqual(configmod.DEFAULTS["seg_prefetch_concurrency"], 2)
        self.assertEqual(configmod.DEFAULTS["seg_prefetch_cache_mb"], 128)
        self.assertEqual(configmod.DEFAULTS["seg_prefetch_cache_ttl_sec"], 120)
        ui = (ROOT / "proxy" / "admin_ui.py").read_text(encoding="utf-8")
        for needle in ("segPrefetch", "seg_prefetch_enabled",
                       "分片并行预拉取", "segPrefetchAhead",
                       "seg_prefetch_ahead"):
            self.assertIn(needle, ui)


class ConfigSaveTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._old = {
            "enabled": segprefetch.ENABLED,
            "lookahead": segprefetch.LOOKAHEAD,
            "concurrency": segprefetch.CONCURRENCY,
            "cache_ttl": segprefetch.CACHE_TTL,
            "cache_mb": segprefetch.CACHE_BYTES_MAX // (1024 * 1024),
        }

    def tearDown(self):
        segprefetch.configure(**self._old)
        appmod._SEG_PREFETCH_SEM = None

    async def test_ext_set_config_accepts_and_applies_seg_prefetch_keys(self):
        class _Post:
            async def json(self):
                return {"seg_prefetch_enabled": False,
                        "seg_prefetch_ahead": 9,
                        "seg_prefetch_concurrency": 0,
                        "seg_prefetch_cache_mb": 4096,
                        "seg_prefetch_cache_ttl_sec": 1}

        with patch.object(appmod.config, "save",
                          return_value={"applied": [], "ignored": []}) as save:
            response = await appmod.ext_set_config(_Post())
        self.assertEqual(response["code"], 0)
        saved = save.call_args.args[0]
        self.assertIs(saved["seg_prefetch_enabled"], False)
        self.assertEqual(saved["seg_prefetch_ahead"], 8)
        self.assertEqual(saved["seg_prefetch_concurrency"], 1)
        self.assertEqual(saved["seg_prefetch_cache_mb"], 1024)
        self.assertEqual(saved["seg_prefetch_cache_ttl_sec"], 10.0)


if __name__ == "__main__":
    unittest.main()
