"""批4 性能/体验回归：海报慢源后台补拉、详情 hd、清单 ETag、Range 切片。"""
from __future__ import annotations
import asyncio, base64, sys, unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
import httpx
from starlette.requests import Request
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))
import app as appmod
import inject as inj

def _tok(url):
    return base64.urlsafe_b64encode(url.encode()).decode().rstrip("=")
def _req(path="/online/x.jpg", qs=b"", headers=None):
    return Request({"type": "http", "method": "GET", "path": path,
                    "query_string": qs, "headers": headers or []})

class HdNormalizeTests(unittest.TestCase):
    def test_douban_hd_upgrades(self):
        for small in ("s_ratio_poster", "m_ratio_poster"):
            u = f"https://img3.doubanio.com/view/photo/{small}/public/p1.jpg"
            self.assertIn("/l_ratio_poster/", appmod._normalize_poster_url(u, hd=True))
            self.assertIn("/s_ratio_poster/", appmod._normalize_poster_url(u))
    def test_tmdb_hd_upgrades(self):
        u = "https://image.tmdb.org/t/p/w500/abc.jpg"
        self.assertEqual(appmod._normalize_poster_url(u, hd=True),
                         "https://image.tmdb.org/t/p/w780/abc.jpg")
        self.assertEqual(appmod._normalize_poster_url(u), u)
    def test_detail_item_hd_poster(self):
        b = {"guid": "g1", "title": "繁花", "year": "2023",
             "poster": "https://img3.doubanio.com/view/photo/s_ratio_poster/public/p1.jpg",
             "lines": {"l1": [{"url": "https://x/1.m3u8", "index": 0}]}}
        with patch("tmdb.enrich", return_value=None), patch("tmdb.enabled", return_value=True):
            row = inj.detail_item(b)
        self.assertIn("hd=1", row["posters"])
        self.assertIn("hd=1", row["backdrops"])

class PosterFallbackTests(unittest.TestCase):
    def test_fallback_short_ttl(self):
        r = appmod._poster_fallback("繁花", "2023")
        self.assertEqual(r.headers["cache-control"], "max-age=60")
    def test_hd_fetch_falls_back_to_original(self):
        jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 32
        calls = []
        async def fake_fetch(request, url, headers, host):
            calls.append(url)
            if "l_ratio" in url:
                return httpx.Response(404, content=b"no")
            return httpx.Response(200, content=jpeg, headers={"content-type": "image/jpeg"})
        u = "https://img3.doubanio.com/view/photo/s_ratio_poster/public/p1.jpg"
        with patch.object(appmod, "_poster_fetch", fake_fetch):
            resp = asyncio.run(appmod._serve_online_poster(
                _tok(u) + ".jpg", _req(qs=b"hd=1")))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.body, jpeg)
        self.assertIn("l_ratio", calls[0]); self.assertIn("s_ratio", calls[1])

class RangeParseTests(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(appmod._parse_single_range("bytes=0-1023", 5000), (0, 1023))
        self.assertEqual(appmod._parse_single_range("bytes=4000-", 5000), (4000, 4999))
        self.assertEqual(appmod._parse_single_range("bytes=-100", 5000), (4900, 4999))
        self.assertIsNone(appmod._parse_single_range("bytes=0-1,3-4", 5000))
        self.assertIsNone(appmod._parse_single_range("bytes=9999-", 5000))
        self.assertIsNone(appmod._parse_single_range("", 5000))

class M3u8EtagTests(unittest.TestCase):
    BODY = "#EXTM3U\n#EXTINF:6,\nseg?u=abc\n#EXT-X-ENDLIST\n"
    def test_vod_etag_and_304(self):
        r1 = appmod._m3u8_resp(self.BODY, _req("/v/media/online/mg/main.m3u8"))
        self.assertEqual(r1.status_code, 200)
        tag = r1.headers["etag"]; self.assertTrue(tag)
        r2 = appmod._m3u8_resp(self.BODY, _req(
            "/v/media/online/mg/main.m3u8",
            headers=[(b"if-none-match", tag.encode())]))
        self.assertEqual(r2.status_code, 304)
        self.assertEqual(r2.body, b"")
    def test_placeholder_not_cached(self):
        body = "#EXTM3U\n#EXTINF:2,\n_placeholder/placeholder.ts\n"
        r = appmod._m3u8_resp(body, _req("/v/media/online/mg/main.m3u8"))
        self.assertNotIn("etag", r.headers)

class SegOkCacheTests(unittest.TestCase):
    def test_prefetch_ready_records_seg_ok(self):
        import segprefetch
        body = "#EXTM3U\n/v/media/online/mg/seg?u=" + _tok("https://cdn.example/1.ts") + "\n#EXT-X-ENDLIST\n"
        appmod._SEG_OK_CACHE.pop("https://cdn.example/1.ts", None)
        with patch.object(segprefetch, "ready", return_value=True):
            ok = asyncio.run(appmod._verify_rewritten_first_seg(body, _req(), {"line": "l"}))
        self.assertTrue(ok)
        self.assertIn("https://cdn.example/1.ts", appmod._SEG_OK_CACHE)

if __name__ == "__main__":
    unittest.main()
