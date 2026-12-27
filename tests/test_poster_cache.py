"""海报双层缓存、ETag/304 与列表预热的回归测试。"""
from __future__ import annotations

import asyncio
import base64
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from starlette.requests import Request

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "proxy"))

import app as appmod  # noqa: E402
import inject  # noqa: E402
import posterstore  # noqa: E402

JPEG = b"\xff\xd8\xff\xe0" + b"\x01" * 128


def _tok(url: str) -> str:
    return inject._poster(url)[len(inject._IMG_BASE):-4]


def _request(headers=()) -> Request:
    return Request({"type": "http", "method": "GET", "path": "/online/x.jpg",
                    "query_string": b"", "headers": [(k.encode(), v.encode()) for k, v in headers]})


class PosterStoreTests(unittest.TestCase):
    def setUp(self):
        tmp = REPO / ".work" / "tmp"
        tmp.mkdir(parents=True, exist_ok=True)
        self._td = tempfile.TemporaryDirectory(dir=str(tmp), prefix="posterstore-test-")
        self.addCleanup(self._td.cleanup)

    def test_memory_hit_and_etag(self):
        st = posterstore.PosterStore(Path(self._td.name) / "c")
        self.addCleanup(st.close)
        tag = st.put_memory("k", "image/jpeg", JPEG)
        self.assertEqual(tag, posterstore._etag(JPEG))
        rec = asyncio.run(st.get("k"))
        self.assertEqual(rec, ("image/jpeg", JPEG, tag))
        self.assertEqual(st.stats()["hits_mem"], 1)

    def test_disk_roundtrip_after_memory_clear(self):
        d = Path(self._td.name) / "c"
        st = posterstore.PosterStore(d)
        st.schedule_put("k", "image/jpeg", JPEG)
        deadline = time.time() + 3
        while time.time() < deadline and st.stats()["disk_files"] < 1:
            time.sleep(0.02)
        st.flush_index()
        st.clear_memory()
        rec = asyncio.run(st.get("k"))
        self.assertIsNotNone(rec)
        self.assertEqual(rec[1], JPEG)
        st.close()
        st2 = posterstore.PosterStore(d)
        self.addCleanup(st2.close)
        rec2 = asyncio.run(st2.get("k"))
        self.assertIsNotNone(rec2)
        self.assertEqual(rec2[1], JPEG)

    def test_sniff_image_type(self):
        self.assertEqual(posterstore.sniff_image_type(JPEG), "image/jpeg")
        self.assertEqual(posterstore.sniff_image_type(b"\x89PNG\r\n\x1a\nxx"), "image/png")
        self.assertEqual(posterstore.sniff_image_type(b"RIFF1234WEBP"), "image/webp")
        self.assertEqual(posterstore.sniff_image_type(b"GIF89a"), "image/gif")
        self.assertEqual(posterstore.sniff_image_type(b"not-image"), "")

    def test_lru_capacity(self):
        st = posterstore.PosterStore(None, mem_max_items=2)
        self.addCleanup(st.close)
        st.put_memory("a", "image/jpeg", JPEG)
        st.put_memory("b", "image/jpeg", JPEG + b"b")
        st.put_memory("c", "image/jpeg", JPEG + b"c")
        self.assertIsNone(st.memory_get("a"))
        self.assertIsNotNone(st.memory_get("b"))
        self.assertIsNotNone(st.memory_get("c"))


class PosterRouteCacheTests(unittest.TestCase):
    def setUp(self):
        tmp = REPO / ".work" / "tmp"
        tmp.mkdir(parents=True, exist_ok=True)
        self._td = tempfile.TemporaryDirectory(dir=str(tmp), prefix="posterroute-test-")
        self.addCleanup(self._td.cleanup)
        self.store = posterstore.PosterStore(Path(self._td.name) / "c")
        self.addCleanup(self.store.close)
        self._p1 = patch.object(appmod, "_poster_cache_enabled", lambda: True)
        self._p2 = patch.object(appmod, "_POSTER_CACHE", self.store)
        self._p1.start(); self._p2.start()
        self.addCleanup(self._p1.stop); self.addCleanup(self._p2.stop)
        appmod._POSTER_HOST_FAIL.clear(); appmod._POSTER_SLOW_FAIL.clear()

    def test_second_request_served_from_cache_and_etag_304(self):
        url = "https://img.example/p1.jpg"
        fetch = AsyncMock(return_value=httpx.Response(
            200, content=JPEG, headers={"content-type": "image/jpeg"}))
        path = _tok(url) + ".jpg"
        with patch.object(appmod, "_poster_fetch", fetch):
            r1 = asyncio.run(appmod._serve_online_poster(path, _request()))
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(r1.body, JPEG)
            self.assertTrue(r1.headers.get("etag"))
            self.assertEqual(fetch.await_count, 1)
            r2 = asyncio.run(appmod._serve_online_poster(path, _request()))
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(r2.body, JPEG)
            self.assertEqual(fetch.await_count, 1)
            tag = r2.headers["etag"]
            r3 = asyncio.run(appmod._serve_online_poster(
                path, _request([("if-none-match", tag)])))
            self.assertEqual(r3.status_code, 304)
            self.assertEqual(r3.body, b"")
            self.assertEqual(fetch.await_count, 1)

    def test_weak_etag_matches(self):
        tag = '"abc"'
        req = _request([("if-none-match", "W/" + tag)])
        self.assertTrue(appmod._poster_inm_matches(req, tag))
        self.assertTrue(appmod._poster_inm_matches(_request([("if-none-match", "*")]), tag))

    def test_singleflight_merges_concurrent_misses(self):
        async def slow_fetch(*a, **kw):
            await asyncio.sleep(0.05)
            return httpx.Response(200, content=JPEG, headers={"content-type": "image/jpeg"})
        fetch = AsyncMock(side_effect=slow_fetch)
        path = _tok("https://img.example/p2.jpg") + ".jpg"
        async def run():
            with patch.object(appmod, "_poster_fetch", fetch):
                rs = await asyncio.gather(*[appmod._serve_online_poster(path, _request()) for _ in range(5)])
                return rs
        rs = asyncio.run(run())
        self.assertTrue(all(r.status_code == 200 for r in rs))
        self.assertEqual(fetch.await_count, 1)

    def test_cache_failure_falls_back_to_upstream(self):
        async def broken(*a, **kw):
            raise RuntimeError("disk broken")
        url = "https://img.example/p3.jpg"
        fetch = AsyncMock(return_value=httpx.Response(
            200, content=JPEG, headers={"content-type": "image/jpeg"}))
        with patch.object(self.store, "get", broken), patch.object(appmod, "_poster_fetch", fetch):
            r = asyncio.run(appmod._serve_online_poster(_tok(url) + ".jpg", _request()))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.body, JPEG)
        fetch.assert_awaited_once()

    def test_token_crop_marks_landscape_even_without_query(self):
        # iOS 加载海报可能丢掉 ?crop=16x9：token 内的 c=16x9 仍要触发横幅裁切。
        path = inject._backdrop("https://img.example/portrait.jpg", "测试剧", "2025")
        self.assertTrue(path.endswith("?crop=16x9"), path)
        no_query = path.split("?", 1)[0]
        crossed = {}

        async def fake_build(*a, **kw):
            crossed["landscape"] = a[7]
            return "image/jpeg", JPEG, posterstore._etag(JPEG)

        with patch.object(appmod, "_poster_build", side_effect=fake_build):
            r = asyncio.run(appmod._serve_online_poster(no_query, _request()))
        self.assertEqual(r.status_code, 200)
        self.assertTrue(crossed.get("landscape"))


class PosterWarmTests(unittest.TestCase):
    def test_extract_urls_bounded(self):
        payload = {"list": [{"poster": "/v/api/v1/sys/img/online/abc.jpg"},
                           {"poster": "/v/api/v1/sys/img/online/def.jpg?crop=16x9"}]}
        urls = appmod._poster_warm_urls(payload, 30)
        self.assertEqual(len(urls), 2)
        self.assertEqual(len(appmod._poster_warm_urls(payload, 1)), 1)
        self.assertFalse(appmod._poster_warm_looks_like("https://x/a.jpg"))
        self.assertTrue(appmod._poster_warm_looks_like("/v/api/v1/sys/img/online/abc.jpg"))


if __name__ == "__main__":
    unittest.main()
