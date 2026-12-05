"""后台 SPS 扫描结果在清单缓存命中时的零网络套用。"""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import app as appmod


BODY = ("#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:2.0,\n"
        "http://p.test/a.ts\n#EXTINF:2.0,\nhttp://p.test/b.ts\n"
        "#EXTINF:2.0,\nhttp://p.test/c.ts\n#EXT-X-ENDLIST\n")


class AdDropCacheTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.picked = {"online_guid": "g-ad", "line": "l-ad", "index": 0}
        self.key = appmod._playlist_cache_key(self.picked)
        appmod._PLAYLIST_CACHE.pop(self.key, None)
        appmod._AD_DROP_IDX.pop(self.key, None)

    def tearDown(self):
        appmod._PLAYLIST_CACHE.pop(self.key, None)
        appmod._AD_DROP_IDX.pop(self.key, None)

    async def test_cache_hit_cuts_scanned_segment_without_upstream(self):
        appmod._PLAYLIST_CACHE[self.key] = (time.time(), BODY)
        appmod._AD_DROP_IDX[self.key] = (frozenset({1}), time.time())
        out = await appmod._get_playlist_cached("mg-ad", self.picked, None)
        self.assertIn("http://p.test/a.ts", out)
        self.assertNotIn("http://p.test/b.ts", out)
        self.assertIn("http://p.test/c.ts", out)
        # 缓存保留原始清单，重复命中仍按原始序号切除，不会误删后续分片
        self.assertIn("http://p.test/b.ts",
                      appmod._PLAYLIST_CACHE[self.key][1])
        again = await appmod._get_playlist_cached("mg-ad", self.picked, None)
        self.assertEqual(again, out)

    async def test_expired_drop_index_is_ignored(self):
        appmod._PLAYLIST_CACHE[self.key] = (time.time(), BODY)
        appmod._AD_DROP_IDX[self.key] = (
            frozenset({1}), time.time() - appmod._AD_DROP_IDX_TTL - 1)
        out = await appmod._get_playlist_cached("mg-ad", self.picked, None)
        self.assertEqual(out, BODY)
        self.assertNotIn(self.key, appmod._AD_DROP_IDX)


if __name__ == "__main__":
    unittest.main()
