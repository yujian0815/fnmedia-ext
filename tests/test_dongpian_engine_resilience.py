"""懂片帝起播稳定性回归：429 退避、线路解析缓存、本地清单不重复重试。"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "proxy" / "assets" / "dongpian-engine"))
sys.path.insert(0, str(ROOT / "proxy"))

from hgengine.drivers.dongpian import DongpianSite  # noqa: E402
import app as appmod  # noqa: E402


class _Resp:
    def __init__(self, status, body):
        self.status = status
        self._body = body

    def read(self):
        return self._body

    def close(self):
        pass


class EngineResilienceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = patch.dict(os.environ, {"HGE_SESSION_DIR": self.tmp.name})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.site = DongpianSite("dongpian", {
            "base": "https://example.invalid",
            "rate_limit_delay": 0.001,
            "rate_limit_retries": 2,
        })

    def test_429_is_retried_with_backoff(self):
        seq = [_Resp(429, b'{"message":"too many"}'), _Resp(200, b'{"ok":true}')]
        calls = []

        def fake_open(method, url, headers, body, timeout):
            calls.append(url)
            return seq.pop(0)

        with patch.object(self.site, "_open", fake_open):
            status, raw, _text = self.site._fetch("GET", "/v1/test")
        self.assertEqual(status, 200)
        self.assertEqual(raw, b'{"ok":true}')
        self.assertEqual(len(calls), 2, "429 应退避重试一次后恢复")

    def test_429_retry_is_bounded(self):
        calls = []

        def fake_open(method, url, headers, body, timeout):
            calls.append(url)
            return _Resp(429, b'{"message":"too many"}')

        with patch.object(self.site, "_open", fake_open):
            status, _raw, _text = self.site._fetch("GET", "/v1/test")
        self.assertEqual(status, 429)
        self.assertEqual(len(calls), 3, "首试 + 2 次重试后应放弃")

    def test_playback_lines_are_cached(self):
        raw = {"lines": [{
            "url": "https://cdn.test/a.m3u8", "url_kind": "m3u8",
            "provider_id": "p1", "label": "L1", "resolve_required": False,
        }]}
        with patch.object(self.site, "_json", return_value=raw) as js:
            first = self.site._playback_lines("media-1", "token-1")
            second = self.site._playback_lines("media-1", "token-1")
        self.assertEqual(js.call_count, 1)
        self.assertEqual(first[0]["url"], second[0]["url"])
        # 缓存返回副本，调用方修改不应污染缓存
        second[0]["url"] = "mutated"
        self.assertEqual(self.site._playback_lines("media-1", "token-1")[0]["url"],
                         "https://cdn.test/a.m3u8")

    def test_resolved_ticket_is_cached(self):
        reply = {"line": {"url": "https://cdn.test/b.m3u8",
                          "url_kind": "m3u8", "provider_id": "p1"}}
        with patch.object(self.site, "_json", return_value=reply) as js:
            first = self.site._resolve_ticket({"ticket": "ticket-abc"})
            second = self.site._resolve_ticket({"ticket": "ticket-abc"})
        self.assertEqual(js.call_count, 1)
        self.assertEqual(first["url"], second["url"])


class SlowLineClassificationTests(unittest.TestCase):
    def test_dongpian_resolver_is_treated_as_slow_source(self):
        self.assertTrue(appmod._is_slow_line({
            "line": "custom_edf963fb60::懂片帝｜第4季",
            "url": "http://127.0.0.1:18832/s/dongpian/play/av_x/1.m3u8",
        }))
        self.assertTrue(appmod._is_slow_line({
            "line": "custom_x::线路", "url": "http://127.0.0.1:18832/s/dongpian/play/av_x/1.m3u8"}))
        self.assertFalse(appmod._is_slow_line({
            "line": "custom_x::普通线", "url": "https://cdn.test/a.m3u8"}))


class LocalEnginePlaylistRetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_local_engine_playlist_is_not_retried(self):
        r = _Resp(502, b'{"error":"HLS fail"}')
        r.status_code = 502
        r.text = '{"error":"HLS fail"}'
        with patch.object(appmod, "ext_get_retry", new=AsyncMock(return_value=r)) as get:
            text, _url = await appmod._fetch_playlist(
                object(), "http://127.0.0.1:18832/s/dongpian/play/x/1.m3u8", {})
        self.assertIsNone(text)
        self.assertEqual(get.await_args.kwargs.get("tries"), 1,
                         "本地引擎 502 不应由插件重复重试")

    async def test_external_playlist_keeps_retries(self):
        r = _Resp(502, b'err')
        r.status_code = 502
        r.text = 'err'
        with patch.object(appmod, "ext_get_retry", new=AsyncMock(return_value=r)) as get:
            text, _url = await appmod._fetch_playlist(
                object(), "https://cdn.example.test/a.m3u8", {})
        self.assertIsNone(text)
        self.assertEqual(get.await_args.kwargs.get("tries"), 3)


if __name__ == "__main__":
    unittest.main()
