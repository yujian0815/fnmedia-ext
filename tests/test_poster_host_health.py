"""死图床短 TTL 负缓存：连续连不上的图床不再让每张海报都等满连接预算。

生产实测 empimage.slcache.com / img3.doubanio.com 挂掉时，单张海报先 connect 4s、
再重试 3.5s，整面墙几十张都在烧预算。这里只跳过「回源这个动作」：不缓存图片
本体、不加 ETag/304，图床恢复后窗口一过自动重试。
"""
import asyncio
import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))
os.environ.setdefault("FNM_STATE_DIR", "/tmp/fnm-test-state-poster-health")

import app as appmod  # noqa: E402
import inject  # noqa: E402


POSTER_URL = "https://img3.doubanio.com/view/photo/s_ratio_poster/public/p1.jpg"
HOST = "img3.doubanio.com"


class FakeResp:
    def __init__(self, status=200, content=b"\xff\xd8\xffjpeg"):
        self.status_code = status
        self.content = content
        self.headers = {"content-type": "image/jpeg"}


def _request():
    return mock.Mock()


def _token(url=POSTER_URL):
    return inject._poster(url)[len(inject._IMG_BASE):-4]


def _serve(fetch, token=None):
    with mock.patch.object(appmod, "_poster_fetch", new=fetch):
        return asyncio.run(
            appmod._serve_online_poster(token or _token(), _request()))


class PosterHostHealthTests(unittest.TestCase):
    def setUp(self):
        appmod._POSTER_HOST_FAIL.clear()
        appmod._POSTER_SLOW_FAIL.clear()

    def tearDown(self):
        appmod._POSTER_HOST_FAIL.clear()
        appmod._POSTER_SLOW_FAIL.clear()

    def test_dead_host_short_circuits_after_threshold(self):
        fetch = mock.AsyncMock(side_effect=httpx.ConnectTimeout("dead host"))
        for _ in range(appmod._POSTER_HOST_FAIL_MIN):
            resp = _serve(fetch)
            self.assertEqual(resp.status_code, 200)
            self.assertIn(b"<svg", resp.body)
        before = fetch.await_count
        resp = _serve(fetch)
        self.assertEqual(fetch.await_count, before,
                         "连续连不上的图床不应再回源")
        self.assertIn(b"<svg", resp.body)
        # 占位图短 TTL 让浏览器重试（批4 后台补拉入缓存后换回真海报），不引入 ETag/304
        self.assertEqual(resp.headers.get("cache-control"), "max-age=60")
        self.assertNotIn("etag", {k.lower() for k in resp.headers})

    def test_read_timeout_uses_slow_cache_not_dead_host(self):
        fetch = mock.AsyncMock(side_effect=httpx.ReadTimeout("slow image"))
        for _ in range(appmod._POSTER_SLOW_MIN):
            resp = _serve(fetch)
            self.assertIn(b"<svg", resp.body)
        self.assertEqual(fetch.await_count, appmod._POSTER_SLOW_MIN)
        self.assertFalse(appmod._poster_host_dead(HOST),
                         "读超时不按连接失败判死")
        self.assertTrue(appmod._poster_slow_dead(HOST))
        resp = _serve(fetch)
        self.assertEqual(fetch.await_count, appmod._POSTER_SLOW_MIN,
                         "连续超时后应跳过该图床")
        self.assertIn(b"<svg", resp.body)

    def test_success_clears_failure_record(self):
        for _ in range(appmod._POSTER_HOST_FAIL_MIN):
            _serve(mock.AsyncMock(side_effect=httpx.ConnectTimeout("dead")))
        self.assertTrue(appmod._poster_host_dead(HOST))
        # 窗口过期后第一次探测成功，失败记录要清掉，别让图床恢复后继续被跳
        ts, fails = appmod._POSTER_HOST_FAIL[HOST]
        appmod._POSTER_HOST_FAIL[HOST] = (
            time.time() - appmod._POSTER_HOST_FAIL_TTL - 1, fails)
        ok = mock.AsyncMock(return_value=FakeResp())
        resp = _serve(ok)
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(appmod._poster_host_dead(HOST))
        self.assertNotIn(HOST, appmod._POSTER_HOST_FAIL)

    def test_window_expiry_probes_again(self):
        appmod._POSTER_HOST_FAIL[HOST] = (
            time.time() - appmod._POSTER_HOST_FAIL_TTL - 1, 99)
        fetch = mock.AsyncMock(return_value=FakeResp())
        resp = _serve(fetch)
        self.assertEqual(fetch.await_count, 1)
        self.assertEqual(resp.status_code, 200)

    def test_old_failures_do_not_accumulate(self):
        appmod._POSTER_HOST_FAIL[HOST] = (
            time.time() - appmod._POSTER_HOST_FAIL_TTL - 1,
            appmod._POSTER_HOST_FAIL_MIN - 1)
        appmod._poster_host_failed(HOST)
        self.assertFalse(appmod._poster_host_dead(HOST),
                         "窗口外的旧失败不该凑满阈值")

    def test_dead_record_is_bounded(self):
        now = time.time()
        for i in range(600):
            appmod._POSTER_HOST_FAIL[f"h{i}.test"] = (now, 5)
        appmod._poster_host_failed("fresh.test")
        self.assertLessEqual(len(appmod._POSTER_HOST_FAIL), 513)


if __name__ == "__main__":
    unittest.main()
