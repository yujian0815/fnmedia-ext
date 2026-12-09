#!/usr/bin/env python3
"""resolver 媒体源策略：跨 CDN 放行必须由 driver 显式声明，默认严格同源。"""
from __future__ import annotations

import importlib.util
import io
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "proxy" / "assets" / "hongguo-resolver"
if str(ASSETS) not in sys.path:
    sys.path.insert(0, str(ASSETS))

registry_spec = importlib.util.spec_from_file_location(
    "resolver.registry", ASSETS / "resolver" / "registry_standalone.py")
registry_module = importlib.util.module_from_spec(registry_spec)
sys.modules["resolver.registry"] = registry_module
registry_spec.loader.exec_module(registry_module)
spec = importlib.util.spec_from_file_location("policy_server", ASSETS / "server.py")
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)
from resolver.base import BaseDriver, DriverError  # noqa: E402

MANIFEST_URL = "https://yd-lphu-hls.tjyyjk.cn/hls/abc/index.m3u8"
MANIFEST = (
    b'#EXTM3U\n#EXT-X-VERSION:3\n'
    b'#EXT-X-KEY:METHOD=AES-128,URI="https://tp8.qnlycc.cn/videos5/a/crypt.key?auth_key=k1",IV=0x0\n'
    b'#EXTINF:4,\nhttps://tp8.qnlycc.cn/videos5/a/0000.ts?auth_key=s1\n'
    b'#EXTINF:4,\nhttps://tp8.qnlycc.cn/videos5/a/0001.ts?auth_key=s2\n'
    b'#EXT-X-ENDLIST\n')


class Handler:
    def __init__(self, host: str = "media.example.test", range_header: str = ""):
        self.headers = {"Host": host}
        if range_header:
            self.headers["Range"] = range_header
        self.status = None
        self.response_headers = []
        self.wfile = io.BytesIO()
        self.json = None

    def send_response(self, status):
        self.status = status

    def send_header(self, name, value):
        self.response_headers.append((name, value))

    def end_headers(self):
        pass

    def header(self, name):
        values = [v for k, v in self.response_headers if k.lower() == name.lower()]
        return values[-1] if values else ""

    def _json(self, payload, status=200):
        self.json = payload
        return server.Handler._json(self, payload, status)


class StrictDriver:
    site_id = "strict_fixture"

    def __init__(self, stream):
        self.stream = stream
        self.conf = {}

    def resolve_stream(self, media_id, play_ref):
        return self.stream


class CrossDriver(StrictDriver):
    site_id = "cross_fixture"
    media_cross_origin = True
    media_origin_suffixes = ("qnlycc.cn", "tjyyjk.cn")


class MediaPolicyTests(unittest.TestCase):
    def setUp(self):
        with server._PROXY_LOCK:
            server._PROXY_TARGETS.clear()

    # ---- 域名边界 ----
    def test_suffix_match_requires_dns_label_boundary(self):
        suffixes = ("qnlycc.cn",)
        for host in ("qnlycc.cn", "tp8.qnlycc.cn", "TP8.QNLYCC.CN", "a.b.qnlycc.cn"):
            with self.subTest(host=host):
                self.assertTrue(server._host_in_suffixes(host, suffixes))
        for host in ("evil-qnlycc.cn", "qnlycc.cn.evil.com", "xqnlycc.cn", "", "cn"):
            with self.subTest(host=host):
                self.assertFalse(server._host_in_suffixes(host, suffixes))

    # ---- 策略解析 ----
    def test_policy_defaults_to_strict_and_rejects_weak_suffixes(self):
        self.assertEqual(server._media_policy(StrictDriver(None)), (False, ()))
        weak = CrossDriver(None)
        weak.media_origin_suffixes = ("com", "a/b", "", ".qnlycc.cn", "tp8.qnlycc.cn:443")
        self.assertEqual(server._media_policy(weak), (True, ("qnlycc.cn",)))

    def test_site_conf_overrides_driver_attributes(self):
        driver = CrossDriver(None)
        driver.conf = {"media_cross_origin": False, "media_origin_suffixes": ["example.test"]}
        self.assertEqual(server._media_policy(driver), (False, ("example.test",)))

    # ---- 清单重写 ----
    def test_declared_cross_origin_resources_are_proxied(self):
        driver = CrossDriver({"kind": "hls", "manifest": MANIFEST_URL, "headers": {}})
        handler = Handler()
        response = {"body": MANIFEST, "status": 200, "url": MANIFEST_URL,
                    "headers": {"Content-Type": "application/vnd.apple.mpegurl"}}
        with mock.patch.object(server, "_fetch", return_value=response):
            server.Handler._serve_manifest(handler, driver, "1", "1")
        self.assertEqual(handler.status, 200)
        body = handler.wfile.getvalue().decode()
        self.assertNotIn("qnlycc.cn", body)
        self.assertNotIn("auth_key", body)
        self.assertEqual(body.count("/s/cross_fixture/seg/"), 3)
        items = list(server._PROXY_TARGETS.values())
        self.assertEqual(sorted(item["kind"] for item in items), ["key", "segment", "segment"])
        self.assertTrue(all(item["origin"] == ("https", "tp8.qnlycc.cn", 443) for item in items))
        self.assertTrue(all(item["policy"] == (True, ("qnlycc.cn", "tjyyjk.cn")) for item in items))

    def test_undeclared_cross_origin_still_rejected(self):
        driver = StrictDriver({"kind": "hls", "manifest": MANIFEST_URL, "headers": {}})
        handler = Handler()
        response = {"body": MANIFEST, "status": 200, "url": MANIFEST_URL,
                    "headers": {"Content-Type": "application/vnd.apple.mpegurl"}}
        with mock.patch.object(server, "_fetch", return_value=response):
            with self.assertRaises(DriverError):
                server.Handler._serve_manifest(handler, driver, "1", "1")

    # ---- /seg 重定向校验 ----
    def test_redirect_within_allowlist_is_accepted(self):
        origin = ("https", "tp8.qnlycc.cn", 443)
        token = server._register_proxy("cross_fixture", "https://tp8.qnlycc.cn/a.ts", origin,
                                       "segment", policy=(True, ("qnlycc.cn",)))
        handler = Handler(range_header="bytes=0-1")
        response = {"body": b"\x00\x01", "status": 206,
                    "url": "https://tp2.qnlycc.cn/a.ts",
                    "headers": {"Content-Type": "video/mp2t", "Content-Range": "bytes 0-1/2"}}
        with mock.patch.object(server, "_fetch", return_value=response):
            server.Handler._serve_proxy(handler, "cross_fixture", token)
        self.assertEqual(handler.status, 206)

    def test_redirect_outside_allowlist_is_rejected(self):
        origin = ("https", "tp8.qnlycc.cn", 443)
        token = server._register_proxy("cross_fixture", "https://tp8.qnlycc.cn/a.ts", origin,
                                       "segment", policy=(True, ("qnlycc.cn",)))
        handler = Handler()
        response = {"body": b"\x00\x01", "status": 200,
                    "url": "https://evil-qnlycc.cn/a.ts",
                    "headers": {"Content-Type": "video/mp2t"}}
        with mock.patch.object(server, "_fetch", return_value=response):
            with self.assertRaises(DriverError):
                server.Handler._serve_proxy(handler, "cross_fixture", token)

    def test_token_origin_still_must_match_registered_target(self):
        token = server._register_proxy("cross_fixture", "https://tp8.qnlycc.cn/a.ts",
                                       ("https", "tp2.qnlycc.cn", 443), "segment",
                                       policy=(True, ("qnlycc.cn",)))
        handler = Handler()
        with mock.patch.object(server, "_fetch") as fetch:
            server.Handler._serve_proxy(handler, "cross_fixture", token)
            fetch.assert_not_called()
        self.assertEqual(handler.status, 403)


class BaseDriverPolicyTests(unittest.TestCase):
    def test_base_driver_defaults_to_strict_same_origin(self):
        self.assertFalse(BaseDriver.media_cross_origin)
        self.assertEqual(BaseDriver.media_origin_suffixes, ())

    def test_dx150_declares_its_cdn_families(self):
        try:
            from resolver.drivers.dx150 import Dx150Driver
        except ImportError as exc:  # 精简 venv 未装 cryptography，跳过导入型断言
            self.skipTest(f"dx150 依赖不可用: {exc}")

        self.assertTrue(Dx150Driver.media_cross_origin)
        # gwvoos.com：2026-12 起上游密钥/分片 CDN（tp{N}.gwvoos.com），与清单域 tjyyjk.cn 跨源
        self.assertEqual(
            Dx150Driver.media_origin_suffixes,
            ("qnlycc.cn", "tjyyjk.cn", "gwvoos.com"),
        )
        # hongguo_web 仍是严格同源，不受 dx150 声明影响
        from resolver.drivers.hongguo_web import HongguoWebDriver

        self.assertFalse(HongguoWebDriver.media_cross_origin)
        self.assertEqual(HongguoWebDriver.media_origin_suffixes, ())


if __name__ == "__main__":
    unittest.main()
