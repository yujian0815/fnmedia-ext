"""直播电视模块（IPTV/M3U + Python 直播源）离线回归。"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "proxy"))

import ext_auth  # noqa: E402
import features  # noqa: E402
import live_tv  # noqa: E402

M3U = """#EXTM3U
#EXTINF:-1 tvg-id="cctv1" tvg-logo="https://img.example/c1.png" group-title="央视",CCTV-1 综合
#EXTVLCOPT:http-user-agent=MyPlayer/1.0
#EXTVLCOPT:http-referrer=https://ref.example/
http://up.example/live/cctv1.m3u8
#EXTINF:-1 group-title="卫视",湖南卫视
http://up.example/live/hunan.m3u8
#EXTGRP:地方台
#EXTINF:-1,浙江卫视
https://up.example/live/zhejiang.m3u8
#EXTINF:-1,重复频道
http://up.example/live/cctv1.m3u8
#EXTINF:-1,无效跳转
rtmp://up.example/live/rtmp
"""


class _FakeResponse:
    def __init__(self, body: bytes, *, status: int = 200,
                 headers: dict | None = None, url: str = "http://up.example/x"):
        self._body = body
        self.status_code = status
        self.headers = httpx.Headers(headers or {})
        self.url = httpx.URL(url)
        self.encoding = "utf-8"
        self.closed = False

    async def aiter_bytes(self):
        if self._body:
            yield self._body

    async def aclose(self):
        self.closed = True


class _FakeClient:
    def __init__(self, response: _FakeResponse):
        self.response = response
        self.requests = []
        self.closed = False

    def build_request(self, method, url, headers=None):
        self.requests.append((method, url, dict(headers or {})))
        return type("Req", (), {"method": method, "url": url,
                                "headers": headers or {}})()

    async def send(self, request, stream=False):
        return self.response

    async def aclose(self):
        self.closed = True


class LiveTvStateTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(
            prefix="live-tv-", dir=str((ROOT / ".work" / "tmp").mkdir(
                parents=True, exist_ok=True) or (ROOT / ".work" / "tmp")))
        self._old = {k: os.environ.get(k) for k in ("FNM_STATE_DIR",)}
        os.environ["FNM_STATE_DIR"] = self._tmp.name
        live_tv._CHANNEL_CACHE.clear()
        live_tv.clear_tokens()
        # 本机 state/config.json 可能已有真实的 Python/DRPY 直播源；状态 CRUD
        # 测试只验证 IPTV 登记，不把运行配置混进断言。
        for name in ("_python_live_sources", "_drpy_live_sources"):
            patcher = mock.patch.object(live_tv, name, return_value=[])
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self):
        for key, value in self._old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self._tmp.cleanup()

    def test_source_crud(self):
        rows = live_tv.sources_overview()["sources"]
        self.assertEqual(rows, [])
        saved = live_tv.save_iptv_source("我的 IPTV", "http://iptv.example/list.m3u")
        self.assertEqual(saved["kind"], "m3u")
        self.assertTrue(saved["id"].startswith("iptv-"))
        saved2 = live_tv.save_iptv_source(
            "改名", "", enabled=False, source_id=saved["id"])
        self.assertEqual(saved2["name"], "改名")
        self.assertFalse(saved2["enabled"])
        self.assertEqual(saved2["url"], "http://iptv.example/list.m3u")
        rows = live_tv.sources_overview()["sources"]
        self.assertEqual(len(rows), 1)
        self.assertTrue(live_tv.delete_iptv_source(saved["id"]))
        self.assertEqual(live_tv.sources_overview()["sources"], [])
        self.assertFalse(live_tv.delete_iptv_source(saved["id"]))

    def test_invalid_source_url_rejected(self):
        with self.assertRaises(live_tv.LiveTvError):
            live_tv.save_iptv_source("bad", "file:///etc/passwd")
        self.assertEqual(live_tv.sources_overview()["sources"], [])

    def test_m3u_parse_groups_headers_dedupe(self):
        rows = live_tv.parse_m3u(M3U, "iptv-test", "测试")
        self.assertEqual([r["name"] for r in rows],
                         ["CCTV-1 综合", "湖南卫视", "浙江卫视"])
        self.assertEqual(rows[0]["group"], "央视")
        self.assertEqual(rows[0]["_headers"]["User-Agent"], "MyPlayer/1.0")
        self.assertEqual(rows[0]["_headers"]["Referer"], "https://ref.example/")
        self.assertEqual(rows[1]["group"], "卫视")
        self.assertEqual(rows[1]["_headers"], {})
        self.assertEqual(rows[2]["group"], "地方台")
        self.assertTrue(all(r["id"].startswith("m_") for r in rows))
        # 同一条 URL 重复出现时只保留第一次（不同名字也只留先出现的那个）。
        self.assertEqual(len({r["_url"] for r in rows}), 3)

    def test_m3u_parse_bom_and_bare_url(self):
        rows = live_tv.parse_m3u(
            "\ufeff#EXTM3U\nhttp://up.example/a/b.m3u8\n", "s", "n")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "b.m3u8")
        self.assertEqual(rows[0]["group"], "未分组")

    def test_channels_view_and_play(self):
        saved = live_tv.save_iptv_source("我的 IPTV", "http://iptv.example/list.m3u")

        async def fetch(url, headers=None, timeout=20.0):
            self.assertEqual(url, "http://iptv.example/list.m3u")
            return M3U

        with mock.patch.object(live_tv, "_fetch_text", new=fetch):
            view = asyncio.run(live_tv.channels_view(saved["id"]))
            self.assertEqual(view["total"], 3)
            self.assertEqual([g["name"] for g in view["groups"]],
                             ["央视", "卫视", "地方台"])
            channel = view["groups"][0]["channels"][0]
            play = asyncio.run(live_tv.resolve_play(saved["id"], channel["id"]))
            self.assertEqual(play["kind"], "hls")
            self.assertTrue(play["url"].startswith("/v/live-tv/stream?t="))
            token = play["url"].split("t=", 1)[1]
            entry = live_tv._take_token(token)
            self.assertEqual(entry["url"], "http://up.example/live/cctv1.m3u8")
            self.assertEqual(entry["headers"]["User-Agent"], "MyPlayer/1.0")

    def test_disabled_iptv_source_cannot_play(self):
        saved = live_tv.save_iptv_source(
            "停用", "http://iptv.example/list.m3u", enabled=False)

        async def fetch(url, headers=None, timeout=20.0):
            return M3U

        with mock.patch.object(live_tv, "_fetch_text", new=fetch):
            view = asyncio.run(live_tv.channels_view(saved["id"]))
            channel = view["groups"][0]["channels"][0]
            with self.assertRaises(live_tv.LiveTvError):
                asyncio.run(live_tv.resolve_play(saved["id"], channel["id"]))

    def test_manifest_rewrite_and_token_isolation(self):
        hdrs = {"Referer": "https://ref.example/", "User-Agent": "UA"}
        text = (
            "#EXTM3U\n"
            '#EXT-X-KEY:METHOD=AES-128,URI="key.bin"\n'
            '#EXT-X-MAP:URI="init.mp4"\n'
            "#EXTINF:6,\nseg-1.ts\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=800000\nsub/index.m3u8\n")
        out = live_tv.rewrite_manifest(text, "http://up.example/live/main.m3u8",
                                      hdrs)
        self.assertNotIn("http://up.example", out)
        self.assertIn('/v/live-tv/stream?t=', out)
        tokens = []
        for line in out.splitlines():
            if "/v/live-tv/stream?t=" in line:
                # URI="...t=token" 或整行 URL
                token = line.split("?t=", 1)[1].strip('"')
                tokens.append(token)
        self.assertEqual(len(tokens), 4)
        entries = [live_tv._take_token(t) for t in tokens]
        self.assertEqual([e["url"] for e in entries], [
            "http://up.example/live/key.bin",
            "http://up.example/live/init.mp4",
            "http://up.example/live/seg-1.ts",
            "http://up.example/live/sub/index.m3u8",
        ])
        self.assertTrue(all(e["headers"] == hdrs for e in entries))

    def test_stream_manifest_proxy(self):
        body = ("#EXTM3U\n#EXTINF:6,\n"
                "http://cdn.example/live/seg.ts\n").encode()
        response = _FakeResponse(
            body, headers={"Content-Type": "application/vnd.apple.mpegurl"},
            url="http://up.example/live/index.m3u8")
        client = _FakeClient(response)
        token = live_tv._issue_token(
            "http://up.example/live/index.m3u8",
            {"User-Agent": "LiveUA", "Referer": "https://ref/"})
        with mock.patch.object(live_tv.netutil, "async_client",
                               return_value=client):
            resp = asyncio.run(live_tv.stream_response(token))
        self.assertEqual(resp.status_code, 200)
        text = resp.body.decode()
        self.assertIn("/v/live-tv/stream?t=", text)
        self.assertNotIn("cdn.example", text)
        self.assertTrue(client.closed)
        self.assertTrue(response.closed)
        self.assertIn(("GET", "http://up.example/live/index.m3u8",
                       {"User-Agent": "LiveUA",
                        "Referer": "https://ref/"}),
                      [(m, u, {k: v for k, v in h.items()})
                       for m, u, h in client.requests])

    def test_stream_segment_passthrough_range(self):
        response = _FakeResponse(
            b"TS-DATA", status=206,
            headers={"Content-Type": "video/mp2t",
                     "Content-Length": "7",
                     "Content-Range": "bytes 0-6/100"})
        client = _FakeClient(response)
        token = live_tv._issue_token("http://up.example/live/seg.ts")
        with mock.patch.object(live_tv.netutil, "async_client",
                               return_value=client):
            resp = asyncio.run(live_tv.stream_response(
                token, range_header="bytes=0-6"))
        self.assertEqual(resp.status_code, 206)
        self.assertEqual(resp.headers["content-type"], "video/mp2t")
        self.assertEqual(resp.headers["content-range"], "bytes 0-6/100")
        chunks = asyncio.run(_collect(resp.body_iterator))
        self.assertEqual(b"".join(chunks), b"TS-DATA")
        self.assertEqual(client.requests[0][2]["Range"], "bytes=0-6")
        self.assertTrue(client.closed)

    def test_stream_bad_token_and_non_manifest(self):
        resp = asyncio.run(live_tv.stream_response("not-a-token"))
        self.assertEqual(resp.status_code, 403)
        self.assertIn("凭证", resp.body.decode())
        response = _FakeResponse(
            b"<html>blocked</html>",
            headers={"Content-Type": "application/vnd.apple.mpegurl"})
        token = live_tv._issue_token("http://up.example/live/x.m3u8")
        with mock.patch.object(live_tv.netutil, "async_client",
                               return_value=_FakeClient(response)):
            resp = asyncio.run(live_tv.stream_response(token))
        self.assertEqual(resp.status_code, 502)
        self.assertIn("不是 HLS 清单", resp.body.decode())

    def test_expired_token_rejected(self):
        token = live_tv._issue_token("http://up.example/live/x.m3u8")
        with live_tv._TOKENS_LOCK:
            live_tv._TOKENS[token]["exp"] = time.time() - 1
        self.assertIsNone(live_tv._take_token(token))

    def test_clean_headers_restricts_names_and_newlines(self):
        hdrs = live_tv.clean_headers({
            "User-Agent": "UA\r\nX: y", "Referer": "https://r/",
            "X-Evil": "1", "bad name": "2", "Cookie": "a=b",
        })
        self.assertEqual(hdrs, {"User-Agent": "UA X: y",
                                "Referer": "https://r/", "Cookie": "a=b"})


async def _collect(iterator):
    out = []
    async for chunk in iterator:
        out.append(chunk)
    return out


class LiveTvAuthTests(unittest.TestCase):
    def test_ext_live_tv_is_admin_read(self):
        self.assertEqual(
            ext_auth.classify("GET", "/v/api/ext/live-tv/sources"), "admin")
        self.assertEqual(
            ext_auth.classify("POST", "/v/api/ext/live-tv/play"), "admin")
        # 真正取流的入口在 /v/live-tv 下，自带短时令牌，不经过 ext 分类。
        self.assertIsNone(ext_auth.classify("GET", "/v/live-tv/stream"))


class LiveTvUserPySourceTests(unittest.TestCase):
    """用户 Python 站源（api=py://）使用 pyspiders worker 的真实契约。"""

    def setUp(self):
        import pyspiders

        self._tmp = tempfile.TemporaryDirectory(
            prefix="live-tv-pysrc-", dir=str((ROOT / ".work" / "tmp").mkdir(
                parents=True, exist_ok=True) or (ROOT / ".work" / "tmp")))
        self.scripts = Path(self._tmp.name) / "scripts"
        self.scripts.mkdir(parents=True, exist_ok=True)
        (self.scripts / "cctvprobe.py").write_text('''
def home(ctx):
    return {"class": [{"type_id": "cctv", "type_name": "央视"}], "list": []}

def category(ctx, tid, pg, quick, extend):
    return {"list": [
        {"vod_id": "cctv1", "vod_name": "CCTV-1 综合", "type_name": "央视"},
    ]}

def play(ctx, flag, id):
    return {"url": "http://live.example/%s.m3u8" % id,
            "header": {"Referer": "https://ref.example/"}}
''', encoding="utf-8")
        self._patch = mock.patch.object(
            pyspiders, "_SCRIPTS", str(self.scripts))
        self._patch.start()
        self.addCleanup(self._patch.stop)
        self.addCleanup(self._tmp.cleanup)
        live_tv._CHANNEL_CACHE.clear()
        self.source = {
            "id": "py-cctvprobe", "kind": "py", "name": "央视大全",
            "api": "py://cctvprobe", "pyspider": True, "drpy": True,
        }

    def test_real_worker_channels_and_play(self):
        rows = asyncio.run(live_tv._py_source_channels(self.source))
        self.assertEqual(rows[0]["name"], "CCTV-1 综合")
        self.assertEqual(rows[0]["group"], "央视")
        self.assertEqual(rows[0]["_vod_id"], "cctv1")
        url, headers = asyncio.run(
            live_tv._py_play(self.source, rows[0]))
        self.assertEqual(url, "http://live.example/cctv1.m3u8")
        self.assertEqual(headers["Referer"], "https://ref.example/")

    def test_available_flag_reflects_script_file(self):
        self.assertTrue(live_tv._py_worker_available("py://cctvprobe"))
        self.assertFalse(live_tv._py_worker_available("py://missing"))






if __name__ == "__main__":
    unittest.main()
