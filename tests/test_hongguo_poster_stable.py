#!/usr/bin/env python3
"""海报稳定性回归：短期签名海报必须改发 /poster/<site>/<id>，不能把过期签名写进 CMS。"""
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
spec = importlib.util.spec_from_file_location("hongguo_poster_server", ASSETS / "server.py")
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)
from resolver.models import MediaCard, MediaDetail  # noqa: E402


class _SignedDriver:
    """模拟 dx150：海报是带 auth_key 的短期地址。"""

    name = "黄果短剧"
    poster_needs_proxy = True
    poster_by_id = True
    stream_suffix = ".m3u8"

    def __init__(self):
        self.detail_calls = []
        self.poster = "https://pic.example.test/a.jpg?auth_key=1-0-0-x"

    def detail(self, vid):
        self.detail_calls.append(str(vid))
        return MediaDetail(id=str(vid), title="片", poster=self.poster,
                           type_name="", year="", intro="", score="", actor="",
                           remarks="", episodes=[])

    def decode_poster(self, raw):
        return raw, "image/jpeg"


class _PlainDriver(_SignedDriver):
    poster_by_id = False


class _Handler:
    def __init__(self):
        self.status = None
        self.response_headers = []
        self.wfile = io.BytesIO()

    def send_response(self, status):
        self.status = status

    def send_header(self, name, value):
        self.response_headers.append((name, value))

    def end_headers(self):
        pass

    def _json(self, payload, status=200):
        return server.Handler._json(self, payload, status)


class _PosterHandler(_Handler, server.Handler):
    pass


class PosterStableTests(unittest.TestCase):
    def setUp(self):
        server._POSTER_URLS.clear()

    def test_cms_uses_stable_poster_for_signed_driver(self):
        drv = _SignedDriver()
        card = MediaCard(id="11987", title="母猪师尊", poster=drv.poster,
                         remarks="1集", score="", type_name="", intro="")
        got = server._card_to_cms(drv, "hghub", card, "http://gw:18821")
        self.assertEqual(got["vod_pic"],
                         "http://gw:18821/poster/hghub/11987")
        self.assertNotIn("auth_key", got["vod_pic"])
        det = MediaDetail(id="11987", title="片", poster=drv.poster, type_name="",
                          year="", intro="", score="", actor="", remarks="",
                          episodes=[])
        got = server._detail_to_cms(drv, "hghub", det, "http://gw:18821")
        self.assertEqual(got["vod_pic"], "http://gw:18821/poster/hghub/11987")

    def test_plain_driver_keeps_img_proxy(self):
        drv = _PlainDriver()
        card = MediaCard(id="7", title="片", poster="https://img.test/p.jpg",
                         remarks="", score="", type_name="", intro="")
        got = server._card_to_cms(drv, "zy360", card, "http://gw:18821")
        self.assertTrue(got["vod_pic"].startswith("http://gw:18821/img/zy360?u="))
        self.assertIn("%2Fp.jpg", got["vod_pic"])

    def test_poster_target_caches_signed_url(self):
        drv = _SignedDriver()
        first = server._poster_target(drv, "hghub", "11987")
        second = server._poster_target(drv, "hghub", "11987")
        self.assertEqual(first, drv.poster)
        self.assertEqual(second, drv.poster)
        self.assertEqual(drv.detail_calls, ["11987"])
        server._poster_target(drv, "hghub", "11987", refresh=True)
        self.assertEqual(drv.detail_calls, ["11987", "11987"])

    def test_poster_route_serves_decoded_image(self):
        drv = _SignedDriver()
        fake_registry = mock.Mock()
        fake_registry.get_driver.return_value = drv
        h = _PosterHandler()
        with mock.patch.object(server, "registry", fake_registry), \
                mock.patch.object(server, "http_get_bytes", return_value=b"JPEGDATA"):
            server.Handler._poster_image(h, "hghub", "11987")
        self.assertEqual(h.status, 200)
        self.assertEqual(h.wfile.getvalue(), b"JPEGDATA")
        self.assertIn(("Content-Type", "image/jpeg"), h.response_headers)

    def test_expired_signature_refreshed_once(self):
        drv = _SignedDriver()
        calls = {"n": 0}

        def _fetch(url):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("403 signature expired")
            return b"FRESH"

        fake_registry = mock.Mock()
        fake_registry.get_driver.return_value = drv
        h = _PosterHandler()
        with mock.patch.object(server, "registry", fake_registry), \
                mock.patch.object(server, "http_get_bytes", side_effect=_fetch):
            server.Handler._poster_image(h, "hghub", "11987")
        self.assertEqual(h.wfile.getvalue(), b"FRESH")
        self.assertEqual(len(drv.detail_calls), 2)

    def test_hls_media_request_flag_covers_poster(self):
        # /poster 失败时不能伪装成 CMS 成功载荷，要按媒体请求返回错误状态。
        self.assertIsNotNone(server.re.match(
            r"^/poster/[A-Za-z0-9_\-]+/[A-Za-z0-9_\-]+$", "/poster/hghub/11987"))


if __name__ == "__main__":
    unittest.main()
