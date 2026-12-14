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

    async def get(self, url, headers=None, timeout=None):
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
