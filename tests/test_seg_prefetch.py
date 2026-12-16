"""分片单步预取（#159）回归：只预取相邻下一片，且绝不改变当前分片路径。"""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import app as appmod
import hls_short
import segprefetch
from starlette.requests import Request
from starlette.responses import StreamingResponse

SRC_A = "https://cdn.example.com/a.ts"
SRC_B = "https://cdn.example.com/b.ts"
SRC_C = "https://cdn.example.com/c.ts"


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


def _req(src=SRC_A, extra=None, headers=None, method="GET"):
    from urllib.parse import urlencode
    qs = urlencode(extra or {"u": appmod.b64e(src)})
    return Request({"type": "http", "method": method, "path": "/seg",
                    "headers": headers or [], "query_string": qs.encode()})


class ChainTableTests(unittest.TestCase):
    def setUp(self):
        segprefetch.clear()

    def test_register_chain_links_neighbours_in_order(self):
        n = segprefetch.register_chain([SRC_A, SRC_B, SRC_C])
        self.assertEqual(n, 2)
        self.assertEqual(segprefetch.next_of(SRC_A), SRC_B)
        self.assertEqual(segprefetch.next_of(SRC_B), SRC_C)
        self.assertEqual(segprefetch.next_of(SRC_C), "")

    def test_register_chain_ignores_empty_and_duplicates(self):
        segprefetch.register_chain([SRC_A, "", SRC_A, SRC_B])
        self.assertEqual(segprefetch.next_of(SRC_A), SRC_B)

    def test_next_of_expires(self):
        segprefetch.register_chain([SRC_A, SRC_B])
        ts, nxt = segprefetch._next[SRC_A]
        segprefetch._next[SRC_A] = (ts - segprefetch._NEXT_TTL - 1, nxt)
        self.assertEqual(segprefetch.next_of(SRC_A), "")

    def test_cache_is_single_use(self):
        segprefetch.put(SRC_B, 200, {"content-type": "video/mp2t"}, b"xyz")
        hit = segprefetch.take(SRC_B)
        self.assertIsNotNone(hit)
        self.assertEqual(hit[0], 200)
        self.assertEqual(hit[2], b"xyz")
        self.assertIsNone(segprefetch.take(SRC_B))

    def test_cache_entry_expires(self):
        segprefetch.put(SRC_B, 200, {}, b"xyz")
        ts, st, hdr, body = segprefetch._cache[SRC_B]
        segprefetch._cache[SRC_B] = (ts - segprefetch.CACHE_TTL - 1, st, hdr, body)
        self.assertIsNone(segprefetch.take(SRC_B))

    def test_cache_respects_count_and_byte_caps(self):
        for i in range(segprefetch.CACHE_MAX + 3):
            segprefetch.put("u%d" % i, 200, {}, b"x")
        self.assertLessEqual(len(segprefetch._cache), segprefetch.CACHE_MAX)
        self.assertIsNone(segprefetch.take("u0"))
        segprefetch.clear()
        big = b"x" * (segprefetch.CACHE_BYTES_MAX - 4)
        segprefetch.put("big", 200, {}, big)
        segprefetch.put("more", 200, {}, b"y" * 8)
        self.assertNotIn("big", segprefetch._cache)

    def test_inflight_guard_blocks_duplicates(self):
        self.assertTrue(segprefetch.try_begin(SRC_A))
        self.assertFalse(segprefetch.try_begin(SRC_A))
        segprefetch.end(SRC_A)
        self.assertTrue(segprefetch.try_begin(SRC_A))


class ChainParseTests(unittest.TestCase):
    def test_chain_urls_from_long_form_playlist(self):
        body = "\n".join([
            "#EXTM3U",
            "#EXTINF:4.0,",
            "/v/media/online/mg/seg?u=%s&index=0" % appmod.b64e(SRC_A),
            "#EXTINF:4.0,",
            "/v/media/online/mg/seg?u=%s&index=1" % appmod.b64e(SRC_B),
        ]).encode()
        self.assertEqual(appmod._seg_chain_urls(body), [SRC_A, SRC_B])

    def test_chain_urls_from_ios_short_form(self):
        sid = hls_short.put_segment("mg", "seg", "u=%s&index=0" % appmod.b64e(SRC_C))
        body = ("#EXTM3U\n/v/media/online/seg/%s.ts\n" % sid).encode()
        self.assertEqual(appmod._seg_chain_urls(body), [SRC_C])

    def test_chain_urls_ignore_non_segment_lines(self):
        body = b"#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI=\"/k\"\n/v/media/online/mg/main\n"
        self.assertEqual(appmod._seg_chain_urls(body), [])


class HlsSegPrefetchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        segprefetch.clear()
        appmod._SEG_PREFETCH_SEM = None

    def tearDown(self):
        segprefetch.clear()
        appmod._SEG_PREFETCH_SEM = None

    def _patches(self, upstream=None):
        upstream = upstream or FakeResponse()
        return (
            patch.object(appmod, "_await_pending_chart", new=AsyncMock(return_value="")),
            patch.object(appmod, "_pick_episode", return_value={
                "headers": {}, "line": "lzi::lzm3u8", "online_guid": "og", "index": 0}),
            patch.object(appmod, "ext_get_stream_retry",
                         new=AsyncMock(return_value=upstream)),
            patch.object(appmod.store, "online_guid_by_media", return_value="og"),
            patch.object(appmod.linepredict, "record_seg"),
        )

    async def test_cache_hit_skips_upstream(self):
        segprefetch.register_chain([SRC_A, SRC_B])
        segprefetch.put(SRC_A, 200, {"content-type": "video/mp2t"}, b"cached-body")
        ps = self._patches()
        with ps[0], ps[1], ps[2] as stream_get, ps[3], ps[4]:
            resp = await appmod.hls_seg("mg", _req(SRC_A))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.body, b"cached-body")
        self.assertEqual(resp.headers.get("content-type"), "video/mp2t")
        stream_get.assert_not_called()

    async def test_cache_hit_also_primes_next_segment(self):
        # 命中路径也要接力：否则命中一次、漏一次，播放每隔一片仍卡。
        segprefetch.register_chain([SRC_A, SRC_B])
        segprefetch.put(SRC_A, 200, {"content-type": "video/mp2t"}, b"cached-body")
        captured = []
        ps = self._patches()
        with ps[0], ps[1], ps[2], ps[3], ps[4], \
                patch.object(appmod, "_bg_task", side_effect=lambda c: captured.append(c)), \
                patch.object(appmod, "ext_get_retry",
                             new=AsyncMock(return_value=FakeResponse(chunks=(b"next",)))):
            resp = await appmod.hls_seg("mg", _req(SRC_A))
            self.assertEqual(resp.body, b"cached-body")
            self.assertEqual(len(captured), 1)
            await captured[0]
        self.assertIsNotNone(segprefetch.take(SRC_B))

    async def test_next_segment_is_prefetched_once(self):
        segprefetch.register_chain([SRC_A, SRC_B])
        upstream = FakeResponse()
        fetched = FakeResponse(chunks=(b"next-bytes",))
        captured = []
        ps = self._patches(upstream)
        with ps[0], ps[1], ps[2], ps[3], ps[4], \
                patch.object(appmod, "_bg_task", side_effect=lambda c: captured.append(c)), \
                patch.object(appmod, "ext_get_retry", new=AsyncMock(return_value=fetched)) as bg:
            resp = await appmod.hls_seg("mg", _req(SRC_A))
            self.assertIsInstance(resp, StreamingResponse)
            self.assertEqual(len(captured), 1)
            await captured[0]
        bg.assert_awaited_once()
        self.assertEqual(bg.await_args.args[1], SRC_B)
        hit = segprefetch.take(SRC_B)
        self.assertIsNotNone(hit)
        self.assertEqual(hit[2], b"next-bytes")
        self.assertTrue(fetched.closed)

    async def test_range_request_never_prefetches_or_hits_cache(self):
        segprefetch.register_chain([SRC_A, SRC_B])
        segprefetch.put(SRC_A, 200, {}, b"cached")
        captured = []
        ps = self._patches()
        with ps[0], ps[1], ps[2], ps[3], ps[4], \
                patch.object(appmod, "_bg_task", side_effect=lambda c: captured.append(c)):
            await appmod.hls_seg("mg", _req(SRC_A, headers=[(b"range", b"bytes=0-99")]))
        self.assertEqual(captured, [])
        self.assertIsNotNone(segprefetch.take(SRC_A))

    def _dec_qs(self):
        return {"u": appmod.b64e(SRC_A), "dec": "1",
                "k": appmod.b64e("00" * 16), "iv": appmod.b64e("00" * 16)}

    async def test_decrypt_segment_prefetches_plaintext(self):
        # 加密线（dec=1）同样预取：缓存里只放解密后的明文 TS。
        segprefetch.register_chain([SRC_A, SRC_B])
        captured = []
        plain = b"\x47" + b"\x00" * 200
        ps = self._patches()
        with ps[0], ps[1], ps[2], ps[3], ps[4], \
                patch.object(appmod, "_bg_task", side_effect=lambda c: captured.append(c)), \
                patch.object(appmod, "ext_get_retry",
                             new=AsyncMock(return_value=FakeResponse(chunks=(b"cipher",)))), \
                patch("quality._aes_cbc_decrypt",
                      new=AsyncMock(return_value=plain)):
            await appmod.hls_seg("mg", _req(extra=self._dec_qs()))
            self.assertEqual(len(captured), 1)
            await captured[0]
        hit = segprefetch.take(SRC_B)
        self.assertIsNotNone(hit)
        self.assertEqual(hit[2], plain)

    async def test_decrypt_cache_hit_serves_plaintext(self):
        segprefetch.register_chain([SRC_A, SRC_B])
        segprefetch.put(SRC_A, 200, {"content-type": "video/mp2t"}, b"plain-ts")
        ps = self._patches()
        with ps[0], ps[1], ps[2] as stream_get, ps[3], ps[4]:
            resp = await appmod.hls_seg("mg", _req(extra=self._dec_qs()))
        self.assertEqual(resp.body, b"plain-ts")
        stream_get.assert_not_called()

    async def test_pan_segment_never_prefetches(self):
        segprefetch.register_chain([SRC_A, SRC_B])
        captured = []
        ps = self._patches()
        with ps[0], ps[1], ps[2], ps[3], ps[4], \
                patch.object(appmod, "_bg_task", side_effect=lambda c: captured.append(c)), \
                patch.object(appmod, "ext_get_retry", new=AsyncMock(return_value=FakeResponse())):
            await appmod.hls_seg("pan-quark-x",
                                 _req("https://drive.quark.cn/a.ts"))
        self.assertEqual(captured, [])


if __name__ == "__main__":
    unittest.main()