"""分片单步预取（#159）回归：只预取相邻下一片，且绝不改变当前分片路径。"""
from __future__ import annotations

import asyncio
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import app as appmod
import hls_short
import segprefetch
import quality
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
    params = dict(extra or {"u": appmod.b64e(src)})
    real_src = src
    if "u" in params:
        try:
            real_src = appmod.b64d(params["u"])
        except Exception:
            pass
    qs_extra = urlencode({k: v for k, v in params.items()
                          if k not in ("u", "s")})
    if "u" in params and "s" not in params:
        params["s"] = appmod._seg_sig("mg", real_src, qs_extra)
    qs = urlencode(params)
    return Request({"type": "http", "method": method, "path": "/seg",
                    "headers": headers or [], "query_string": qs.encode()})


def _mismatched_ts():
    """PAT 登记 PMT_PID=0x0EFF，但 PMT 实际在 0x0FFF（月色视频的真实形态）。"""
    def pkt(pid, payload, pusi=False):
        head = bytes([0x47, (0x40 if pusi else 0) | ((pid >> 8) & 0x1F),
                      pid & 0xFF, 0x10])
        return head + payload + b"\xff" * (184 - len(payload))
    pat = bytes([0x00, 0x00, 0xB0, 0x0D, 0x00, 0x01, 0xC1, 0x00, 0x00,
                 0x00, 0x01, 0xEE, 0xFF, 0, 0, 0, 0])
    pmt = bytes([0x00, 0x02, 0xB0, 0x12, 0x00, 0x01, 0xC1, 0, 0, 0, 0, 0])
    return pkt(0, pat, pusi=True) + pkt(0x0FFF, pmt, pusi=True) + pkt(0x0100, b"")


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
        # 用小上限验证淘汰逻辑，避免单测按默认 128MB 池真实分配大字符串。
        with patch.object(segprefetch, "CACHE_MAX", 5), \
                patch.object(segprefetch, "CACHE_BYTES_MAX", 1024):
            for i in range(8):
                segprefetch.put("u%d" % i, 200, {}, b"x")
            self.assertLessEqual(len(segprefetch._cache), 5)
            self.assertIsNone(segprefetch.take("u0"))
            segprefetch.clear()
            segprefetch.put("big", 200, {}, b"x" * 1020)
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

    async def test_range_request_hits_cache_with_slice(self):
        # 批4：Range 请求可命中预取缓存并切片回 206，不再回源整片。
        segprefetch.register_chain([SRC_A, SRC_B])
        segprefetch.put(SRC_A, 200, {}, b"cached-body")
        captured = []
        ps = self._patches()
        with ps[0], ps[1], ps[2], ps[3], ps[4], \
                patch.object(appmod, "_bg_task", side_effect=lambda c: captured.append(c)):
            resp = await appmod.hls_seg("mg", _req(SRC_A, headers=[(b"range", b"bytes=0-5")]))
        self.assertEqual(resp.status_code, 206)
        self.assertEqual(resp.body, b"cached")
        self.assertEqual(resp.headers["content-range"], "bytes 0-5/11")

    def _dec_qs(self):
        return {"u": appmod.b64e(SRC_A), "dec": "1",
                "k": appmod.b64e("00" * 16), "iv": appmod.b64e("00" * 16)}

    async def test_decrypt_segment_prefetches_plaintext(self):
        # 加密线（dec=1）同样预取：缓存里只放解密后的明文 TS。
        segprefetch.register_chain([SRC_A, SRC_B])
        segprefetch.remember_dec(SRC_B, {"dec": "1", "k": appmod.b64e("00" * 16), "iv": appmod.b64e("00" * 16)})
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

    async def test_encrypted_unknown_dec_is_not_cached(self):
        # 加密会话但拿不到该片自己的 k/iv：宁可不预取，也不把密文塞进缓存。
        segprefetch.register_chain([SRC_A, SRC_B])
        captured = []
        ps = self._patches()
        with ps[0], ps[1], ps[2], ps[3], ps[4], \
                patch.object(appmod, "_bg_task", side_effect=lambda c: captured.append(c)), \
                patch.object(appmod, "ext_get_retry",
                             new=AsyncMock(return_value=FakeResponse(chunks=(b"cipher",)))):
            await appmod.hls_seg("mg", _req(extra=self._dec_qs()))
            self.assertEqual(len(captured), 1)
            await captured[0]
        self.assertIsNone(segprefetch.take(SRC_B))

    async def test_decrypt_cache_hit_serves_plaintext(self):
        segprefetch.register_chain([SRC_A, SRC_B])
        segprefetch.put(SRC_A, 200, {"content-type": "video/mp2t"}, b"plain-ts")
        ps = self._patches()
        with ps[0], ps[1], ps[2] as stream_get, ps[3], ps[4]:
            resp = await appmod.hls_seg("mg", _req(extra=self._dec_qs()))
        self.assertEqual(resp.body, b"plain-ts")
        stream_get.assert_not_called()

    async def test_decrypt_segment_repairs_pmt_pid_for_browser_players(self):
        segprefetch.register_chain([SRC_A, SRC_B])
        mismatched = _mismatched_ts()
        ps = self._patches()
        with ps[0], ps[1], ps[2], ps[3], ps[4], \
                patch.object(appmod, "_bg_task", side_effect=lambda c: None), \
                patch.object(appmod, "ext_get_retry",
                             new=AsyncMock(return_value=FakeResponse(chunks=(b"cipher",)))), \
                patch("quality._aes_cbc_decrypt", new=AsyncMock(return_value=mismatched)):
            resp = await appmod.hls_seg("mg", _req(extra=self._dec_qs()))
        self.assertEqual(resp.body[189:191], bytes([0x4E, 0xFF]))

    async def test_prefetch_repairs_pmt_pid(self):
        segprefetch.register_chain([SRC_A, SRC_B])
        segprefetch.remember_dec(SRC_B, {"dec": "1", "k": appmod.b64e("00" * 16),
                                         "iv": appmod.b64e("00" * 16)})
        mismatched = _mismatched_ts()
        captured = []
        ps = self._patches()
        with ps[0], ps[1], ps[2], ps[3], ps[4], \
                patch.object(appmod, "_bg_task", side_effect=lambda c: captured.append(c)), \
                patch.object(appmod, "ext_get_retry",
                             new=AsyncMock(return_value=FakeResponse(chunks=(b"cipher",)))), \
                patch("quality._aes_cbc_decrypt", new=AsyncMock(return_value=mismatched)):
            await appmod.hls_seg("mg", _req(extra=self._dec_qs()))
            self.assertEqual(len(captured), 1)
            await captured[0]
        hit = segprefetch.take(SRC_B)
        self.assertIsNotNone(hit)
        self.assertEqual(hit[2][189:191], bytes([0x4E, 0xFF]))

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
class PlaylistPrefetchTests(unittest.IsolatedAsyncioTestCase):
    """清单生成即预取首片 + 加密参数登记（起播省掉首片回源）。"""

    def setUp(self):
        segprefetch.clear()

    def tearDown(self):
        segprefetch.clear()

    def _req(self):
        return Request({"type": "http", "method": "GET",
                        "path": "/v/media/online/mg/main.m3u8",
                        "headers": [], "query_string": b""})

    async def test_playlist_kicks_first_segment_prefetch(self):
        body = ("#EXTM3U\n#EXTINF:4.0,\n/v/media/online/mg/seg?u=%s&index=0\n"
                "#EXTINF:4.0,\n/v/media/online/mg/seg?u=%s&index=1\n"
                % (appmod.b64e(SRC_A), appmod.b64e(SRC_B))).encode()
        captured = []
        with patch.object(appmod, "_pick_episode", return_value={"headers": {}}), \
                patch.object(appmod, "_bg_task", side_effect=lambda c: captured.append(c)), \
                patch.object(appmod, "ext_get_retry",
                             new=AsyncMock(return_value=FakeResponse(chunks=(b"first",)))):
            appmod._m3u8_resp(body, self._req())
            self.assertEqual(len(captured), 1)
            await captured[0]
        hit = segprefetch.take(SRC_A)
        self.assertIsNotNone(hit)
        self.assertEqual(hit[2], b"first")
        self.assertEqual(segprefetch.next_of(SRC_A), SRC_B)

    async def test_playlist_remembers_decryption_params(self):
        k = appmod.b64e("11" * 16)
        iv = appmod.b64e("22" * 16)
        body = ("#EXTM3U\n#EXTINF:4.0,\n/v/media/online/mg/seg?u=%s&dec=1&k=%s&iv=%s\n"
                % (appmod.b64e(SRC_A), k, iv)).encode()
        with patch.object(appmod, "_pick_episode", return_value={"headers": {}}), \
                patch.object(appmod, "_bg_task", side_effect=lambda c: c.close()), \
                patch.object(appmod, "ext_get_retry",
                             new=AsyncMock(return_value=FakeResponse())):
            appmod._m3u8_resp(body, self._req())
        self.assertEqual(segprefetch.dec_of(SRC_A), {"dec": "1", "k": k, "iv": iv})

    async def test_playlist_without_segments_does_not_prefetch(self):
        captured = []
        with patch.object(appmod, "_bg_task", side_effect=lambda c: captured.append(c)):
            appmod._m3u8_resp(b"#EXTM3U\n#EXT-X-ENDLIST\n", self._req())
        self.assertEqual(captured, [])


class DecTableTests(unittest.TestCase):
    def setUp(self):
        segprefetch.clear()

    def tearDown(self):
        segprefetch.clear()

    def test_remember_and_read_dec(self):
        segprefetch.remember_dec(SRC_A, {"dec": "1", "k": "kk", "iv": "ii"})
        self.assertEqual(segprefetch.dec_of(SRC_A), {"dec": "1", "k": "kk", "iv": "ii"})
        self.assertIsNone(segprefetch.dec_of(SRC_B))

    def test_plain_segment_is_not_remembered(self):
        segprefetch.remember_dec(SRC_A, None)
        segprefetch.remember_dec(SRC_B, {"dec": "0", "k": "", "iv": ""})
        self.assertIsNone(segprefetch.dec_of(SRC_A))
        self.assertIsNone(segprefetch.dec_of(SRC_B))

    def test_dec_entry_expires(self):
        segprefetch.remember_dec(SRC_A, {"dec": "1", "k": "kk", "iv": "ii"})
        ts, val = segprefetch._dec[SRC_A]
        segprefetch._dec[SRC_A] = (ts - segprefetch._NEXT_TTL - 1, val)
        self.assertIsNone(segprefetch.dec_of(SRC_A))

    def test_seg_items_parse_dec_and_plain(self):
        k = appmod.b64e("33" * 16)
        iv = appmod.b64e("44" * 16)
        body = ("#EXTM3U\n/v/media/online/mg/seg?u=%s&index=0\n"
                "/v/media/online/mg/seg?u=%s&dec=1&k=%s&iv=%s\n"
                % (appmod.b64e(SRC_A), appmod.b64e(SRC_B), k, iv)).encode()
        items = appmod._seg_items(body)
        self.assertEqual([it["u"] for it in items], [SRC_A, SRC_B])
        self.assertIsNone(items[0]["dec"])
        self.assertEqual(items[1]["dec"], {"dec": "1", "k": k, "iv": iv})


class InflightJoinTests(unittest.IsolatedAsyncioTestCase):
    """播放器要的分片正在预取时，等预取结果而不是重复回源。"""

    def setUp(self):
        segprefetch.clear()
        appmod._SEG_PREFETCH_SEM = None

    def tearDown(self):
        segprefetch.clear()
        appmod._SEG_PREFETCH_SEM = None

    async def test_waiter_gets_value_put_by_prefetch(self):
        segprefetch.try_begin(SRC_A)
        task = asyncio.create_task(segprefetch.wait_result(SRC_A, 2.0))
        await asyncio.sleep(0)
        segprefetch.put(SRC_A, 200, {"content-type": "video/mp2t"}, b"join")
        segprefetch.end(SRC_A)
        self.assertTrue(await task)
        self.assertEqual(segprefetch.take(SRC_A)[2], b"join")

    async def test_waiter_returns_false_on_failed_prefetch(self):
        segprefetch.try_begin(SRC_A)
        task = asyncio.create_task(segprefetch.wait_result(SRC_A, 2.0))
        await asyncio.sleep(0)
        segprefetch.end(SRC_A)
        self.assertFalse(await task)

    async def test_hls_seg_joins_inflight_instead_of_double_fetch(self):
        async def _fake_wait(url, timeout=1.2):
            segprefetch.put(url, 200, {"content-type": "video/mp2t"}, b"joined-body")
            return True

        ps = HlsSegPrefetchTests._patches(self)
        with ps[0], ps[1], ps[2] as stream_get, ps[3], ps[4], \
                patch.object(segprefetch, "inflight", return_value=True), \
                patch.object(segprefetch, "wait_result", new=_fake_wait):
            resp = await appmod.hls_seg("mg", _req(SRC_A))
        self.assertEqual(resp.body, b"joined-body")
        stream_get.assert_not_called()

    async def test_hls_seg_waits_briefly_for_prefetch(self):
        # 预取已接近完成时仍可等短暂窗口直接命中，避免重复拉第二份。
        seen = {}
        async def _fake_wait(url, timeout=1.2):
            seen["timeout"] = timeout
            segprefetch.put(url, 200, {"content-type": "video/mp2t"}, b"slow-body")
            return True

        ps = HlsSegPrefetchTests._patches(self)
        with ps[0], ps[1], ps[2] as stream_get, ps[3], ps[4], \
                patch.object(segprefetch, "inflight", return_value=True), \
                patch.object(segprefetch, "wait_result", new=_fake_wait):
            resp = await appmod.hls_seg("mg", _req(SRC_A))
        self.assertEqual(resp.body, b"slow-body")
        self.assertEqual(seen.get("timeout"), appmod._SEG_PREFETCH_JOIN_WAIT)
        self.assertGreaterEqual(appmod._SEG_PREFETCH_JOIN_WAIT, 0.05)
        self.assertLessEqual(appmod._SEG_PREFETCH_JOIN_WAIT, 2.0)
        stream_get.assert_not_called()

    async def test_hls_seg_cancels_slow_prefetch_and_streams(self):
        # 慢源整段预取常 10s+：播放器来取时必须取消后台整段下载并走原流式回源。
        async def _fake_wait(url, timeout=1.2):
            return False

        ps = HlsSegPrefetchTests._patches(self)
        with ps[0], ps[1], ps[2] as stream_get, ps[3], ps[4], \
                patch.object(segprefetch, "inflight", return_value=True), \
                patch.object(segprefetch, "wait_result", new=_fake_wait), \
                patch.object(appmod, "_seg_cancel_prefetch") as cancel:
            resp = await appmod.hls_seg("mg", _req(SRC_A))
        cancel.assert_called_once_with(SRC_A)
        stream_get.assert_called_once()
        self.assertEqual(resp.status_code, 200)
