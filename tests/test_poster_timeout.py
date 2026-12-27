"""海报回源超时预算：慢图床不再把整面海报墙拖到十几秒。

实测 12h 内 207 次海报请求 p90≈6.9s、10% 超过 8s、尾部 15–17s；
给单次回源 8s 读预算，超预算直接占位（浏览器 max-age=3600 会再试）。
"""
import os
import sys
from pathlib import Path
from unittest import mock

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))
os.environ.setdefault("FNM_STATE_DIR", "/tmp/fnm-test-state-a")

import app as appmod  # noqa: E402


class FakeResp:
    def __init__(self, status=200, content=b"\xff\xd8\xffjpeg"):
        self.status_code = status
        self.content = content
        self.headers = {"content-type": "image/jpeg"}


class FakeClient:
    def __init__(self, exc=None):
        self.exc = exc
        self.calls = []

    async def get(self, url, headers=None, timeout=None, **kw):
        self.calls.append(timeout)
        if self.exc:
            raise self.exc
        return FakeResp()


def _request():
    return mock.Mock()


class TestPosterBudget:
    def test_request_uses_bounded_timeout(self):
        cli = FakeClient()
        with mock.patch.object(appmod, "_poster_http", lambda req: cli):
            resp = __import__("asyncio").run(
                appmod._poster_fetch(_request(), "https://img.test/a.jpg", {}, "img.test"))
        assert resp.status_code == 200
        assert len(cli.calls) == 1
        assert cli.calls[0].read == appmod._POSTER_READ_TIMEOUT
        assert appmod._POSTER_READ_TIMEOUT <= 10

    def test_read_timeout_not_retried(self):
        cli = FakeClient(exc=httpx.ReadTimeout("slow"))
        with mock.patch.object(appmod, "_poster_http", lambda req: cli), \
                mock.patch.object(appmod.netutil, "async_client") as retry:
            with pytest.raises(Exception):
                __import__("asyncio").run(
                    appmod._poster_fetch(_request(), "https://img.test/b.jpg", {}, "img.test"))
        assert len(cli.calls) == 1, "读超时不应再发一轮"
        assert retry.call_count == 0

    def test_connect_error_still_retries_once(self):
        cli = FakeClient(exc=httpx.ConnectError("refused"))

        class RetryClient:
            def __init__(self, *a, **k):
                self.calls = 0

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def get(self, url, headers=None):
                self.calls += 1
                return FakeResp()

        rc = RetryClient()
        with mock.patch.object(appmod, "_poster_http", lambda req: cli), \
                mock.patch.object(appmod.netutil, "async_client", lambda *a, **k: rc):
            resp = __import__("asyncio").run(
                appmod._poster_fetch(_request(), "https://img.test/c.jpg", {}, "img.test"))
        assert resp.status_code == 200
        assert rc.calls == 1

    def test_total_timeout_bounds_slow_upstream(self):
        import time
        async def slow_fetch(*a, **k):
            await __import__("asyncio").sleep(10)
            raise AssertionError("should be cancelled")
        tok = appmod.inj._poster("https://img.test/slow.jpg")[len(appmod.inj._IMG_BASE):-4]
        start = time.monotonic()
        with mock.patch.object(appmod, "_poster_host_dead", return_value=False), \
                mock.patch.object(appmod, "_poster_slow_dead", return_value=False), \
                mock.patch.object(appmod, "_POSTER_TOTAL_TIMEOUT", 0.08), \
                mock.patch.object(appmod, "_poster_fallback",
                                  return_value=appmod.Response(content=b"fallback",
                                                               media_type="image/jpeg")), \
                mock.patch.object(appmod, "_poster_slow_failed") as slow_failed, \
                mock.patch.object(appmod, "_poster_fetch", side_effect=slow_fetch):
            resp = __import__("asyncio").run(
                appmod._serve_online_poster(tok, _request()))
        elapsed = time.monotonic() - start
        assert resp.status_code == 200
        assert elapsed < 0.6, elapsed
        assert slow_failed.call_count == 1

    def test_douban_and_other_hosts_have_separate_semaphores(self):
        assert appmod._poster_sem_for("img3.doubanio.com") is appmod._POSTER_SEM
        assert appmod._poster_sem_for("movie.douban.com") is appmod._POSTER_SEM
        assert appmod._poster_sem_for("pic.jijizyimg.com") is appmod._POSTER_OTHER_SEM
        assert appmod._poster_sem_for("image.tmdb.org") is appmod._POSTER_OTHER_SEM
        assert appmod._POSTER_READ_TIMEOUT <= 3
        assert appmod._POSTER_TOTAL_TIMEOUT <= 4
        want = int(os.environ.get("FNM_POSTER_OTHER_CONCURRENCY", "3") or 3)
        assert appmod._POSTER_OTHER_SEM._value == want
