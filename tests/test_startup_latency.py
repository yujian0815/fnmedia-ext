"""Cold wall deadline and per-race VOD handoff regression tests."""
import asyncio
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from starlette.requests import Request

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))
import app


class StartupLatencyTests(unittest.IsolatedAsyncioTestCase):
    def test_wall_deadline(self):
        with patch.object(app._clock, "monotonic", return_value=10.06):
            self.assertAlmostEqual(app._wall_wait_remaining(10, 0.35, True), 0.02)
            self.assertEqual(app._wall_wait_remaining(9, 0.5, True), 0)
            self.assertEqual(app._wall_wait_remaining(9, 0.35, False), 0.35)

    async def test_late_card_invalidates_snapshot_only_when_found(self):
        with patch.object(app, "_wall_cache_forget") as forget:
            for found in (False, True):
                task = asyncio.create_task(asyncio.sleep(0, result=found))
                await task
                app._wall_xiaoya_done(task, "movie")
            forget.assert_called_once_with("movie")

    async def race(self, end=True, headers=True, delay=0):
        calls = []
        async def upstream(req):
            calls.append(req.url.path)
            if delay:
                await asyncio.sleep(delay)
            if req.url.path.endswith(".ts"):
                self.assertEqual(req.headers["range"], "bytes=0-2047")
                return httpx.Response(206, content=b"\x47" * 2048)
            if req.url.path == "/master.m3u8":
                return httpx.Response(200, text="#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000\nsub/list.m3u8\n")
            return httpx.Response(200, text="#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4,\na.ts\n"
                                  + ("#EXT-X-ENDLIST\n" if end else ""))

        cand = dict(online_guid="cold", line="cms::a", index=0,
                    url="https://media.test/master.m3u8",
                    headers={"Referer": "https://media.test/"} if headers else {})
        req = Request({"type": "http", "method": "GET", "path": "/main.m3u8",
                       "headers": [], "app": app.app})
        req.state._play_mg = "mg"
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as cli:
            with (patch.object(app, "ext_client", return_value=cli),
                  patch.object(app, "src_client", return_value=cli),
                  patch.object(app, "_race_candidates", return_value=[cand]),
                  patch.object(app.store, "best_line", return_value=""),
                  patch.object(app, "_remember_fast"),
                  patch.object(app, "_note_line_latency"),
                  patch.object(app, "_PLAYLIST_CACHE", {}),
                  patch.object(app, "_CHAMPION_KEYS", set()),
                  patch.object(app, "_PLAYLIST_FUT", {})):
                self.assertEqual(await app._race_fastest(cand, req), cand)
                body = app._PLAYLIST_CACHE[app._playlist_cache_key(cand)][1]
                self.assertIn("/mg/seg?", body)
                self.assertIn("/sub/a.ts", calls)
        return calls

    async def test_complete_vod_reuses_verified_variant(self):
        self.assertEqual(await self.race(), ["/master.m3u8", "/sub/list.m3u8", "/sub/a.ts"])
        self.assertIsNone(app._RACE_VOD.get())

    async def test_live_and_different_default_headers_refetch(self):
        for calls in (await self.race(end=False), await self.race(headers=False)):
            self.assertEqual(calls.count("/master.m3u8"), 2)

    async def test_ignored_range_does_not_download_tail(self):
        class LongBody(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"a" * 1024
                yield b"b" * 1024
                raise AssertionError("probe downloaded past requested range")

        response = httpx.Response(200, stream=LongBody())
        try:
            head = await app._read_probe_head(response)
            self.assertEqual(head, b"a" * 1024 + b"b" * 1024)
        finally:
            await response.aclose()

    async def test_short_probe_preserves_error_body(self):
        for body in (b"", b"<error>", b"{}", b"short"):
            response = httpx.Response(200, content=body)
            self.assertEqual(await app._read_probe_head(response), body)
