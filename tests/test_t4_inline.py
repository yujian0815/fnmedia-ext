"""Inline HLS playlists returned directly by a T4 service."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))
import t4
import t4_media

API = "http://t4.test/api/demo?token=test"

MASTER = """#EXTM3U
#EXT-X-VERSION:3
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="cn",URI="audio.m3u8"
#EXT-X-STREAM-INF:BANDWIDTH=1800000,AUDIO="aud"
media/index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=900000
https://cdn.test/low/index.m3u8
#EXT-X-ENDLIST"""


def request(method="GET"):
    return SimpleNamespace(method=method, headers={})


class InlinePlaybackTests(unittest.TestCase):
    def test_inline_master_is_accepted(self):
        playback = t4.playback({"url": MASTER}, API)
        self.assertEqual(playback.wrapper, "HLS")
        self.assertEqual(playback.inline, MASTER)
        self.assertEqual(playback.url, API)
        self.assertTrue(playback.needs_proxy)

    def test_inline_dash_is_rejected_clearly(self):
        with self.assertRaises(t4.T4Error) as ctx:
            t4.playback({"url": '<?xml version="1.0"?><MPD/>'}, API)
        self.assertIn("内联 DASH", str(ctx.exception))

    def test_inline_non_playlist_is_rejected(self):
        with self.assertRaises(t4.T4Error) as ctx:
            t4.playback({"url": "#EXTINF:4,\nseg.ts"}, API)
        self.assertIn("不是 HLS 清单", str(ctx.exception))

    def test_oversized_inline_is_rejected(self):
        big = "#EXTM3U\n" + "#EXTINF:1,\nseg.ts\n" * 140000
        self.assertGreater(len(big), t4.MAX_INLINE)
        with self.assertRaises(t4.T4Error) as ctx:
            t4.playback({"url": big}, API)
        self.assertIn("超过大小限制", str(ctx.exception))

    def test_remote_playlist_unchanged(self):
        playback = t4.playback({"url": "/media/1.m3u8"}, API)
        self.assertEqual(playback.inline, "")
        self.assertEqual(playback.url, "http://t4.test/media/1.m3u8")


class InlineDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def test_inline_manifest_rewritten_and_served(self):
        media = t4_media.T4Media()
        playback = t4.playback({"url": MASTER}, API)
        response = asyncio_run(media.deliver(None, playback.url, playback,
                                             request()))
        body = response.body.decode()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertIn(t4_media.PREFIX, body)
        self.assertNotIn("media/index.m3u8", body)
        self.assertNotIn("https://cdn.test/low/index.m3u8", body)
        self.assertIn('URI="' + t4_media.PREFIX, body)
        self.assertEqual(body.count(t4_media.PREFIX), 3)
        self.assertIn("#EXT-X-STREAM-INF", body)

    def test_inline_head_has_no_body(self):
        media = t4_media.T4Media()
        playback = t4.playback({"url": MASTER}, API)
        response = asyncio_run(media.deliver(None, playback.url, playback,
                                             request("HEAD")))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.body, b"")

    def test_identify_never_fetches_inline(self):
        media = t4_media.T4Media()
        playback = t4.playback({"url": MASTER}, API)
        transport = httpx.MockTransport(
            lambda _: self.fail("inline playlist must not be fetched"))
        async def run():
            async with httpx.AsyncClient(transport=transport) as client:
                return await media.identify(client, playback)
        self.assertIs(asyncio_run(run()), playback)
        self.assertEqual(playback.wrapper, "HLS")

    def test_child_resources_are_not_inline(self):
        media = t4_media.T4Media()
        playback = t4.playback({"url": MASTER}, API)
        token = media.resource("http://t4.test/api/media/index.m3u8", playback,
                               manifest=True).rsplit("/", 1)[-1]
        stored = media._resources[token][2]
        self.assertEqual(stored.inline, "")
        self.assertEqual(stored.wrapper, "HLS")

    def test_inline_tokens_follow_body(self):
        media = t4_media.T4Media()
        first = t4.playback({"url": MASTER}, API)
        other = MASTER.replace("media/index.m3u8", "media/second.m3u8")
        second = t4.playback({"url": other}, API)
        self.assertNotEqual(
            media.resource(first.url, first, manifest=True),
            media.resource(second.url, second, manifest=True))


def asyncio_run(coro):
    import asyncio
    return asyncio.new_event_loop().run_until_complete(coro)


if __name__ == "__main__":
    unittest.main()
