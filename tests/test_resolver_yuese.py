#!/usr/bin/env python3
"""月色视频（yuese）驱动：把站点自有 JSON API 翻译成中性模型 / 苹果CMS 形态。

站点载荷是 AES-128-CBC（key 与 IV 都是前端常量），封面是 .aes 加密图。
独立 resolver 跑在系统 python（装了 cryptography），插件测试环境可能没有，
因此涉及真解密的用例在缺少依赖时跳过；线上已用真实站点端到端验证过解密链路。
"""
from __future__ import annotations

import base64
import json
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "proxy" / "assets" / "hongguo-resolver"
if str(ASSETS) not in sys.path:
    sys.path.insert(0, str(ASSETS))

from resolver.base import DriverError  # noqa: E402
from resolver.drivers import yuese as yuese_mod  # noqa: E402
from resolver.drivers.yuese import YueseDriver  # noqa: E402

try:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    HAVE_CRYPTO = True
except Exception:  # noqa: BLE001
    HAVE_CRYPTO = False

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _card(vid: str = "182745", **extra) -> dict:
    row = {"video_id": vid, "title": f"标题{vid}", "duration": 2312,
           "rating": 4.5, "video_img": f"https://tp.example/{vid}/1.jpg.aes",
           "is_hd": True, "file_dimensions": "404x720"}
    row.update(extra)
    return row


def _aes_encrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    pad = 16 - len(data) % 16
    data = data + bytes([pad]) * pad
    enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return enc.update(data) + enc.finalize()


class YueseDriverTests(unittest.TestCase):
    def setUp(self):
        yuese_mod._CACHE.clear()
        self.drv = YueseDriver("yuese", {"name": "月色视频",
                                         "base": "https://ys.example.icu"})
        self.calls: list[tuple[str, dict]] = []

    def tearDown(self):
        yuese_mod._CACHE.clear()

    def _patch(self, mapping):
        self.timeouts: list = []

        def fake(path, params=None, timeout=None):
            self.calls.append((path, dict(params or {})))
            self.timeouts.append(timeout)
            value = mapping[path]
            return value(params or {}) if callable(value) else value
        self.drv._raw_get = fake

    # ------------------------------------------------------------ 分类/列表
    def test_categories_unwraps_double_envelope(self):
        self._patch({"classification": {"error": 0, "content": [
            {"category_id": 1, "title": "国产视频"},
            {"category_id": 48, "title": "成人动漫"},
            {"category_id": None, "title": "无 id 的噪声"},
            {"category_id": 9, "title": ""},
        ]}})
        cats = self.drv.categories()
        self.assertEqual([(c.id, c.name) for c in cats],
                         [("1", "国产视频"), ("48", "成人动漫")])

    def test_home_uses_index_byall_list_new(self):
        self._patch({"index_byall": {"list_new": {
            "total": 173045, "per_page": 24, "current_page": 1,
            "last_page": 7211, "data": [_card(), _card("182746")]}}})
        page = self.drv.home(2)
        self.assertEqual(page.pagecount, 7211)
        self.assertEqual(page.total, 173045)
        self.assertEqual(page.limit, 24)
        card = page.items[0]
        self.assertEqual(card.id, "182745")
        self.assertEqual(card.title, "标题182745")
        self.assertEqual(card.remarks, "38:32 · HD")
        self.assertEqual(card.score, "4.5")
        self.assertTrue(card.poster.endswith("1.jpg.aes"))
        self.assertEqual(self.calls[0][0], "index_byall")
        self.assertEqual(self.calls[0][1], {"page": 2})

    def test_category_passes_categories_param_and_type_name(self):
        self._patch({"index": {"total": 91516, "per_page": 24,
                              "last_page": 3814, "category_name": "国产视频",
                              "data": [_card()]}})
        page = self.drv.category("1", 3)
        path, params = self.calls[0]
        self.assertEqual(path, "index")
        self.assertEqual(params["categories"], "1")   # 站点只认 categories
        self.assertNotIn("category_id", params)
        self.assertEqual(params["page"], 3)
        self.assertEqual(params["size"], 24)
        self.assertEqual(params["sort"], "post_date")
        self.assertEqual(page.items[0].type_name, "国产视频")

    def test_search_reports_site_page_size(self):
        self._patch({"search": {"total": 94237, "per_page": 10,
                               "last_page": 9424, "data": [_card()]}})
        page = self.drv.search(" 国产 ", 1)
        self.assertEqual(self.calls[0][1], {"keyword": "国产", "page": 1})
        self.assertEqual(page.limit, 10)
        self.assertEqual(len(page.items), 1)

    def test_category_result_is_cached_but_switch_line_is_not(self):
        self._patch({"index": {"data": [_card()], "total": 1},
                     "switch_line": {"video_url": "https://cdn.example/a.m3u8?t=1"}})
        self.drv.category("1", 1)
        self.drv.category("1", 1)
        self.assertEqual(len(self.calls), 1)
        self.drv.resolve_stream("182745", "1")
        self.drv.resolve_stream("182745", "1")
        self.assertEqual([c[0] for c in self.calls].count("switch_line"), 2)

    # ------------------------------------------------------------ 详情/播放
    def test_detail_builds_single_episode_and_remarks(self):
        self._patch({"detail": {
            "video_id": 182793, "title": "某片", "duration": 3658,
            "file_dimensions": "404x720", "is_hd": True,
            "description": "简介", "rating": 0,
            "video_img": "", "categories": [{"title": "吃瓜黑料"}],
            "screenshots": [{"thumb": "https://tp.example/s.jpg.aes"}],
        }})
        det = self.drv.detail("182793")
        self.assertEqual(det.id, "182793")
        self.assertEqual(det.type_name, "吃瓜黑料")
        self.assertEqual(det.poster, "https://tp.example/s.jpg.aes")
        self.assertEqual(det.remarks, "1:00:58 · 404x720 · HD")
        self.assertEqual(det.score, "")
        self.assertEqual(len(det.episodes), 1)
        self.assertEqual(det.episodes[0].play_ref, "1")
        self.assertEqual(self.calls[0][1], {"id": "182793"})  # 参数名必须是 id

    def test_detail_empty_raises(self):
        self._patch({"detail": {}})
        with self.assertRaises(DriverError):
            self.drv.detail("1")

    def test_resolve_stream_marks_hls(self):
        self._patch({"switch_line": {"video_url": "https://cdn.example/x/plist.m3u8?k=1&t=2"}})
        out = self.drv.resolve_stream("182745", "1")
        self.assertEqual(out["kind"], "hls")
        self.assertEqual(out["headers"], {})
        self.assertIn("plist.m3u8", out["manifest"])
        self.assertEqual(self.calls[0][1], {"video_id": "182745"})

    def test_resolve_stream_marks_file_and_rejects_empty(self):
        self._patch({"switch_line": {"video_url": "https://cdn.example/a.mp4"}})
        self.assertEqual(self.drv.resolve_stream("1", "1")["kind"], "file")
        self.drv._raw_get = lambda path, params=None, timeout=None: {"video_url": ""}
        with self.assertRaises(DriverError):
            self.drv.resolve_stream("1", "1")

    def test_switch_line_uses_short_budget_and_retries_once(self):
        attempts = []

        def fake(path, params=None, timeout=None):
            attempts.append((path, params, timeout))
            if len(attempts) == 1:
                raise DriverError("月色视频接口请求失败：ReadTimeout")
            return {"video_url": "https://cdn.example/x/plist.m3u8?k=2"}

        self.drv._raw_get = fake
        out = self.drv.resolve_stream("182745", "1")
        self.assertEqual(out["kind"], "hls")
        self.assertEqual(len(attempts), 2)          # 起播路径只重试一次
        self.assertEqual(attempts[0][2], 8.0)       # 短预算，不让插件等到网关超时
        self.assertEqual(attempts[0][1], {"video_id": "182745"})

    def test_switch_line_reports_error_after_two_failures(self):
        self.drv._raw_get = mock.Mock(
            side_effect=DriverError("月色视频接口请求失败：ReadTimeout"))
        with self.assertRaises(DriverError):
            self.drv.resolve_stream("182745", "1")
        self.assertEqual(self.drv._raw_get.call_count, 2)

    def test_switch_line_never_requests_decoy_line(self):
        # line_idx=1（static.you-hu.com）的分片是伪装成 .jpg 的真实 JPEG 图片，
        # 播放器/ffmpeg 都解不出画面；所以无论成功失败都只请求默认线路。
        self._patch({"switch_line": {"video_url": "https://cdn.example/a.m3u8?t=1"}})
        self.drv.resolve_stream("182745", "1")
        self.drv.resolve_stream("182745", "1")
        self.drv._raw_get = mock.Mock(
            side_effect=DriverError("月色视频接口请求失败：ReadTimeout"))
        with self.assertRaises(DriverError):
            self.drv.resolve_stream("182745", "1")
        for _path, params in self.calls:
            self.assertNotIn("line_idx", params)
        for call in self.drv._raw_get.call_args_list:
            self.assertNotIn("line_idx", call.args[1] if len(call.args) > 1 else {})

    def test_get_wraps_http_and_network_errors(self):
        err = urllib.error.HTTPError("https://ys.example.icu/api", 403, "Forbidden", None, None)
        with mock.patch.object(yuese_mod, "_http_client", return_value=None), \
                mock.patch.object(yuese_mod.urllib.request, "urlopen", side_effect=err):
            with self.assertRaises(DriverError) as ctx:
                self.drv._raw_get("classification")
        self.assertIn("403", str(ctx.exception))
        with mock.patch.object(yuese_mod, "_http_client", return_value=None), \
                mock.patch.object(yuese_mod.urllib.request, "urlopen", side_effect=OSError("boom")):
            with self.assertRaises(DriverError) as ctx2:
                self.drv._raw_get("classification")
        self.assertIn("OSError", str(ctx2.exception))

    def test_get_rejects_error_envelope(self):
        resp = mock.MagicMock()
        resp.read.return_value = json.dumps(
            {"error": 1, "message": "视频ID不能为空"}).encode()
        resp.__enter__ = lambda s: resp
        resp.__exit__ = lambda *a: False
        with mock.patch.object(yuese_mod, "_http_client", return_value=None), \
                mock.patch.object(yuese_mod.urllib.request, "urlopen", return_value=resp):
            with self.assertRaises(DriverError) as ctx:
                self.drv._raw_get("detail", {"video_id": "1"})
        self.assertIn("视频ID不能为空", str(ctx.exception))

    def test_get_reuses_keepalive_client_when_available(self):
        resp = mock.MagicMock()
        resp.status_code = 200
        resp.content = json.dumps({"error": 0, "content": {"ok": 1}}).encode()
        client = mock.MagicMock()
        client.get.return_value = resp
        with mock.patch.object(yuese_mod, "_http_client", return_value=client):
            self.assertEqual(self.drv._raw_get("classification"), {"ok": 1})
        headers = client.get.call_args.kwargs["headers"]
        self.assertEqual(headers["Referer"], "https://ys.example.icu/")
        self.assertIn("Chrome/131", headers["User-Agent"])

    def test_get_keepalive_client_errors_become_driver_errors(self):
        client = mock.MagicMock()
        client.get.side_effect = OSError("boom")
        with mock.patch.object(yuese_mod, "_http_client", return_value=client):
            with self.assertRaises(DriverError) as ctx:
                self.drv._raw_get("classification")
        self.assertIn("OSError", str(ctx.exception))
        resp = mock.MagicMock()
        resp.status_code = 502
        resp.content = b""
        client2 = mock.MagicMock()
        client2.get.return_value = resp
        with mock.patch.object(yuese_mod, "_http_client", return_value=client2):
            with self.assertRaises(DriverError) as ctx2:
                self.drv._raw_get("classification")
        self.assertIn("502", str(ctx2.exception))

    # ------------------------------------------------------------ 信封/解密
    def test_unwrap_passes_plain_content(self):
        self.assertEqual(yuese_mod._unwrap([{"a": 1}]), [{"a": 1}])
        self.assertEqual(yuese_mod._unwrap({"video_url": "x"}), {"video_url": "x"})

    @unittest.skipUnless(HAVE_CRYPTO, "需要 cryptography")
    def test_unwrap_decrypts_encrypted_payload(self):
        payload = {"list_new": {"data": [{"video_id": 1}]}}
        cipher = _aes_encrypt(yuese_mod._API_KEY, yuese_mod._API_KEY,
                              json.dumps(payload).encode())
        wrapped = {"encrypt": 1, "encryptData": base64.b64encode(cipher).decode()}
        self.assertEqual(yuese_mod._unwrap(wrapped), payload)
        nested = {"error": 0, "content": wrapped}
        self.assertEqual(yuese_mod._unwrap(nested), payload)

    @unittest.skipUnless(HAVE_CRYPTO, "需要 cryptography")
    def test_decode_poster_decrypts_aes_cover(self):
        jpeg = b"\xff\xd8\xff\xe0" + b"body" * 8
        iv = b"0123456789abcdef"
        blob = iv + _aes_encrypt(yuese_mod._IMG_KEY, iv, jpeg)
        body, mime = self.drv.decode_poster(blob)
        self.assertEqual(body, jpeg)
        self.assertEqual(mime, "image/jpeg")

    def test_decode_poster_passes_through_real_image(self):
        body, mime = self.drv.decode_poster(PNG_MAGIC + b"rest")
        self.assertTrue(body.startswith(PNG_MAGIC))
        self.assertEqual(mime, "image/png")

    def test_decode_poster_passes_through_unparseable(self):
        body, mime = self.drv.decode_poster(b"short")
        self.assertEqual(body, b"short")


class YueseServerCmsTests(unittest.TestCase):
    """server 层把 driver 卡片翻成苹果CMS 形态（插件就是按这个方言接源的）。"""

    def setUp(self):
        import importlib.util
        yuese_mod._CACHE.clear()
        # server.py 会 import resolver.registry；默认 registry 拉起 dx150（依赖
        # cryptography），独立环境用 registry_standalone —— 与线上一致。
        if "resolver.registry" not in sys.modules:
            reg_spec = importlib.util.spec_from_file_location(
                "resolver.registry", ASSETS / "resolver" / "registry_standalone.py")
            reg = importlib.util.module_from_spec(reg_spec)
            sys.modules["resolver.registry"] = reg
            reg_spec.loader.exec_module(reg)
        spec = importlib.util.spec_from_file_location("yuese_server", ASSETS / "server.py")
        self.server = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.server)
        self.drv = YueseDriver("yuese", {"name": "月色视频"})
        self.drv._raw_get = lambda path, params=None: {
            "detail": {"video_id": 182793, "title": "某片", "duration": 3658,
                       "categories": [{"title": "吃瓜黑料"}],
                       "video_img": "https://tp.example/1.jpg.aes"}}[path]

    def tearDown(self):
        yuese_mod._CACHE.clear()

    def test_detail_to_cms_keeps_line_identity(self):
        det = self.drv.detail("182793")
        cms = self.server._detail_to_cms(self.drv, "yuese", det, base="http://127.0.0.1:18821")
        self.assertEqual(cms["vod_id"], "182793")
        self.assertEqual(cms["type_name"], "吃瓜黑料")
        ep = det.episodes[0]
        self.assertEqual(
            cms["vod_play_url"],
            f"{ep.title}$http://127.0.0.1:18821/s/yuese/play/182793/{ep.play_ref}.m3u8")
        self.assertIn("/img/yuese?u=", cms["vod_pic"])

    def test_image_hook_prefers_driver_bytes(self):
        """封面回源走 driver 钩子：白名单图床直连，比统一出口（系统代理）快一个量级。"""
        class _Drv:
            def fetch_image(self, url):
                return b"HOOKBYTES"

        with mock.patch.object(self.server, "http_get_bytes") as fallback:
            self.assertEqual(self.server._fetch_image(_Drv(), "https://tp/x.aes"),
                             b"HOOKBYTES")
        fallback.assert_not_called()

    def test_image_hook_declining_falls_back_to_shared_fetch(self):
        class _Drv:
            def fetch_image(self, url):
                return None

        with mock.patch.object(self.server, "http_get_bytes",
                               return_value=b"SYS") as fallback:
            self.assertEqual(self.server._fetch_image(_Drv(), "https://cdn/x.aes"),
                             b"SYS")
        fallback.assert_called_once_with("https://cdn/x.aes")


class YueseImageFetchTests(unittest.TestCase):
    """封面图床出口：白名单域名直连（绕系统代理），其余交给统一出口。"""

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b"JPEGBYTES"

    def _opener(self, opened):
        outer = self

        class _Opener:
            def open(self, req, timeout=None):
                opened["url"] = req.full_url
                opened["timeout"] = timeout
                opened["headers"] = dict(req.header_items())
                return outer._Resp()

        return _Opener()

    def test_whitelisted_host_bypasses_system_proxy(self):
        drv = YueseDriver("yuese", {"name": "月色视频",
                                   "base": "https://ys.example.icu"})
        opened: dict = {}
        with mock.patch.object(yuese_mod.urllib.request, "ProxyHandler") as ph, \
                mock.patch.object(yuese_mod.urllib.request, "build_opener",
                                  side_effect=lambda *h: self._opener(opened)) as build:
            body = drv.fetch_image("https://tp.fdhxwp.com/a/1.jpg.aes")
        self.assertEqual(body, b"JPEGBYTES")
        ph.assert_called_once_with({})
        build.assert_called_once()
        self.assertEqual(opened["url"], "https://tp.fdhxwp.com/a/1.jpg.aes")
        self.assertEqual(opened["headers"].get("Referer"), "https://ys.example.icu/")

    def test_unknown_host_is_left_to_shared_fetch(self):
        drv = YueseDriver("yuese", {"name": "月色视频"})
        with mock.patch.object(yuese_mod.urllib.request, "build_opener") as build:
            self.assertIsNone(drv.fetch_image("https://img.example.com/a.jpg"))
        build.assert_not_called()

    def test_direct_hosts_conf_overrides_default_and_matches_subdomain(self):
        drv = YueseDriver("yuese", {"name": "月色视频",
                                   "direct_hosts": ["cdn.example.com"]})
        self.assertEqual(drv.direct_hosts, ["cdn.example.com"])
        opened: dict = {}
        with mock.patch.object(yuese_mod.urllib.request, "ProxyHandler") as ph, \
                mock.patch.object(yuese_mod.urllib.request, "build_opener",
                                  side_effect=lambda *h: self._opener(opened)):
            self.assertEqual(drv.fetch_image("https://a.cdn.example.com/x.aes"),
                             b"JPEGBYTES")
            self.assertIsNone(drv.fetch_image("https://tp.fdhxwp.com/x.aes"))
        ph.assert_called_once_with({})


if __name__ == "__main__":
    unittest.main()
