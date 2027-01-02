"""直播电视 API 经真实 FastAPI 中间件的端点回归。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "proxy"))

import live_tv  # noqa: E402

GW = {"host": "nas.local:6688", "x-forwarded-for": "192.168.1.9",
      "origin": "http://nas.local:6688"}
ADMIN = {"known": True, "is_admin": True, "guid": "g1", "name": "jan"}

M3U = """#EXTM3U
#EXTINF:-1 group-title="央视",CCTV-1
http://up.example/live/cctv1.m3u8
#EXTINF:-1 group-title="卫视",湖南卫视
http://up.example/live/hunan.m3u8
"""


class _FakeResponse:
    def __init__(self, body: bytes, headers: dict | None = None):
        self._body = body
        self.status_code = 200
        self.headers = httpx.Headers(headers or {})
        self.url = httpx.URL("http://up.example/live/cctv1.m3u8")
        self.encoding = "utf-8"

    async def aiter_bytes(self):
        yield self._body

    async def aclose(self):
        pass


class _FakeClient:
    def __init__(self, response):
        self.response = response

    def build_request(self, method, url, headers=None):
        return type("Req", (), {"method": method, "url": url})()

    async def send(self, request, stream=False):
        return self.response

    async def aclose(self):
        pass


class LiveTvApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as appmod
        from fastapi.testclient import TestClient
        cls.appmod = appmod
        cls.client = TestClient(appmod.app, raise_server_exceptions=False)

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(
            prefix="live-tv-api-", dir=str((ROOT / ".work" / "tmp").mkdir(
                parents=True, exist_ok=True) or (ROOT / ".work" / "tmp")))
        self.state_path = Path(self._tmp.name) / "live_tv.json"
        live_tv._CHANNEL_CACHE.clear()
        live_tv.clear_tokens()
        for patcher in (
            patch.object(live_tv, "_state_file", return_value=self.state_path),
            patch.object(live_tv, "_python_live_sources", return_value=[]),
            patch.object(live_tv, "_drpy_live_sources", return_value=[]),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self):
        self._tmp.cleanup()

    def request(self, method: str, path: str, *, admin: bool = True, **kw):
        headers = dict(GW)
        headers["x-fnmedia-admin"] = "1"
        user = ADMIN if admin else {"known": True, "is_admin": False}
        with patch.object(self.appmod.fnusers, "resolve", return_value=user), \
                patch.object(self.appmod.config, "maybe_reload", return_value=None), \
                patch.object(self.appmod.config, "peek",
                             return_value={"ext_auth_enabled": True}):
            return self.client.request(method, path, headers=headers, **kw)

    def test_auth_and_sources_channels_play_stream(self):
        r = self.request("GET", "/v/api/ext/live-tv/sources", admin=False)
        self.assertEqual(r.status_code, 403)
        r = self.request("GET", "/v/api/ext/live-tv/sources")
        self.assertEqual(r.status_code, 200)
        self.assertIn("no-store", r.headers.get("cache-control", ""))
        self.assertEqual(r.json()["data"]["sources"], [])

        r = self.request("POST", "/v/api/ext/live-tv/sources",
                         json={"name": "测试 IPTV",
                               "url": "http://iptv.example/list.m3u"})
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()["data"]
        source = data["source"]
        self.assertEqual(source["name"], "测试 IPTV")
        self.assertEqual(len(data["sources"]), 1)

        async def fetch(url, headers=None, timeout=20.0):
            return M3U

        with patch.object(live_tv, "_fetch_text", new=fetch):
            r = self.request("GET", "/v/api/ext/live-tv/channels?source="
                             + source["id"])
            self.assertEqual(r.status_code, 200, r.text)
            self.assertIn("no-store", r.headers.get("cache-control", ""))
            chdata = r.json()["data"]
            self.assertEqual(chdata["total"], 2)
            channel = chdata["groups"][0]["channels"][0]
            r = self.request("POST", "/v/api/ext/live-tv/play",
                             json={"source": source["id"],
                                   "channel": channel["id"]})
            self.assertEqual(r.status_code, 200, r.text)
            play = r.json()["data"]
            self.assertTrue(play["url"].startswith("/v/live-tv/stream?t="))
            stream_url = play["url"]

        # 播放流入口不在 ext 鉴权范围；随机令牌失效时应 403。
        bad = self.client.get("/v/live-tv/stream?t=bad")
        self.assertEqual(bad.status_code, 403)
        response = _FakeResponse(
            b"#EXTM3U\n#EXTINF:6,\nseg.ts\n",
            {"Content-Type": "application/vnd.apple.mpegurl"})
        with patch.object(live_tv.netutil, "async_client",
                          return_value=_FakeClient(response)):
            stream = self.client.get(stream_url)
        self.assertEqual(stream.status_code, 200)
        self.assertIn("/v/live-tv/stream?t=", stream.text)
        self.assertNotIn("up.example", stream.text)

        r = self.request("POST", "/v/api/ext/live-tv/sources/delete",
                         json={"id": source["id"]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["data"]["sources"], [])

    def test_invalid_url_and_unknown_channel(self):
        r = self.request("POST", "/v/api/ext/live-tv/sources",
                         json={"name": "bad", "url": "javascript:alert(1)"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("http(s)", r.json()["msg"])
        r = self.request("POST", "/v/api/ext/live-tv/play",
                         json={"source": "none", "channel": "none"})
        self.assertEqual(r.status_code, 400)

    def test_admin_page_exposes_live_tv_ui(self):
        r = self.client.get("/v/online-admin")
        self.assertEqual(r.status_code, 200)
        html = r.text
        for needle in ('id="page-livetv"', 'id="ltvVideo"',
                       'data-page="livetv"', "loadLiveTv",
                       "liveTvPlay", "Hls.isSupported",
                       'opt.cache="no-store"', '+Date.now()'):
            self.assertIn(needle, html)


if __name__ == "__main__":
    unittest.main()
