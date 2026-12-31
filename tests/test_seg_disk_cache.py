import asyncio
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))
import segprefetch
import app as appmod
from starlette.requests import Request


class SegDiskCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="segdisk-")
        segprefetch.clear()
        segprefetch.configure(enabled=True, lookahead=3, concurrency=2,
                              cache_ttl=120, cache_mb=128,
                              disk_enabled=True, disk_ttl=600, disk_mb=64,
                              disk_dir=self.tmp, episode_enabled=True,
                              episode_limit=0)

    def tearDown(self):
        segprefetch.configure(enabled=True, disk_enabled=False, disk_dir="",
                              episode_enabled=False)
        segprefetch.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_disk_put_get_survives_memory_clear(self):
        async def go():
            body = b"segment-bytes"
            ok = await segprefetch.disk_put(
                "https://cdn.example/a.ts", 200,
                {"content-type": "video/mp2t"}, body)
            self.assertTrue(ok)
            segprefetch.clear()
            self.assertTrue(segprefetch.ready("https://cdn.example/a.ts"))
            hit = await segprefetch.disk_get("https://cdn.example/a.ts")
            self.assertIsNotNone(hit)
            self.assertEqual(hit[2], body)
            self.assertEqual(hit[1]["content-type"], "video/mp2t")
        asyncio.run(go())

    def test_episode_window_lists_remaining_segments(self):
        urls = [f"https://cdn.example/{i}.ts" for i in range(5)]
        segprefetch.register_chain(urls)
        self.assertEqual(segprefetch.episode_window(urls[0]),
                         urls[1:])

    def test_episode_kick_runs_once_per_chain(self):
        from unittest.mock import patch
        urls = [f"https://cdn.example/e{i}.ts" for i in range(4)]
        segprefetch.register_chain(urls)
        appmod._SEG_EPISODE_KICKED.clear()
        req = Request({"type": "http", "method": "GET", "path": "/seg",
                       "headers": [], "query_string": b""})
        with patch.object(appmod, "_seg_kick_prefetch") as kick:
            appmod._seg_kick_window(req, urls[0], {})
            first = [c.args[1] for c in kick.call_args_list]
        self.assertEqual(first, urls[1:])
        appmod._SEG_EPISODE_KICKED.clear()


if __name__ == "__main__":
    unittest.main()
