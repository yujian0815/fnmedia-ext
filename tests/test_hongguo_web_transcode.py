"""红果换核（hongguo-web 1.4.x）后的「直出 MP4 / 转码 HLS」选择逻辑回归。

背景：内核直出的是片源原编码，实测红果整库基本只有 HEVC（bytevc1）。但飞牛 Web
播放器是 hls.js 管线，喂它 `/direct` 的 MP4 会重试几次后报错（2026-12-09 15:45
实测：main 302 → /direct 206 → 播放器 4 秒内重试 3 次后失败）；同时 EVENT 清单没
有 ENDLIST，导致不能拖动、`#EXT-X-START` 注入不进去（＝没有自动续播）。

策略（用户 2026-12-09 选定）：**Web 默认转码 H.264 HLS（静态 VOD 清单 + 分片按需
转码），App/TV/iOS/鸿蒙等原生客户端直出 MP4**；可用开关强制任一侧：

- `FNM_HONGGUO_WEB_HLS=1` / `FNM_HONGGUO_WEB_DIRECT=1`（环境变量，最高优先）
- 配置项 `hongguo_web_hls` / `hongguo_web_direct`
- 播放地址 `?mode=hls|tc` / `?mode=mp4|direct` / `?hls=1`

这里回归：默认分支、四种显式开关、补参幂等、探测缓存键不互相污染。
不联网：探测缓存预置命中值，避免真实请求。
"""
import asyncio
import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))
import app as a  # noqa: E402

WEB_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
IOS_UA = "fnmedia/1.14.0 (com.trim.media.ios; iOS 17.4; iPhone15,2)"
TV_UA = "fnmedia/1.14.0 (com.trim.tv; Android 11; FnTV)"
ANDROID_UA = "fnmedia/1.14.0 (Dalvik/2.1.0; Android 13; Pixel 7)"


class _Req:
    """最小请求桩：_client_of 只读 headers['user-agent']，开关读 query_params。"""

    def __init__(self, ua: str, query: str = "", host: str = "nas.local:5666"):
        self.headers = {"user-agent": ua, "host": host}
        self.query_params = dict(
            p.split("=", 1) for p in query.split("&") if "=" in p)
        self.url = type("U", (), {"scheme": "http"})()


class _ReqNoUA(_Req):
    def __init__(self, query: str = ""):
        self.headers = {}
        self.query_params = dict(
            p.split("=", 1) for p in query.split("&") if "=" in p)
        self.url = type("U", (), {"scheme": "http"})()


def _target(url: str) -> dict:
    return {"url": url, "line": "红果短剧(Web容器)", "index": 1,
            "online_guid": "hgw-series-1", "headers": {}}


PAGE_URL = "http://127.0.0.1:18821/s/hongguo_web/play/7712756416481610777/1.m3u8"


class HongguoHlsModeTest(unittest.TestCase):
    def _clean_env(self):
        env = {k: v for k, v in os.environ.items()
               if k not in (a._HONGGUO_HLS_ENV, a._HONGGUO_DIRECT_ENV)}
        return mock.patch.dict(os.environ, env, clear=True)

    def test_web_defaults_to_transcode(self):
        with self._clean_env():
            self.assertTrue(a._hongguo_hls_mode(_Req(WEB_UA)))

    def test_native_clients_default_to_transcode_too(self):
        # 2026-12-09 真机反馈：App 播放器跟着 preset→main→302 /direct 拿到 HEVC MP4
        # 后同样播不出（同一 URL 连取四次），所以原生客户端也默认转码。
        with self._clean_env():
            for ua in (IOS_UA, TV_UA, ANDROID_UA):
                self.assertTrue(a._hongguo_hls_mode(_Req(ua)), ua)

    def test_unknown_ua_defaults_to_transcode(self):
        # 无 UA 一律按「可能播不了 HEVC」处理，转码最稳妥。
        with self._clean_env():
            self.assertTrue(a._hongguo_hls_mode(_ReqNoUA()))

    def test_env_direct_wins_over_default_and_hls_env(self):
        with self._clean_env(), \
                mock.patch.dict(os.environ, {a._HONGGUO_DIRECT_ENV: "1",
                                             a._HONGGUO_HLS_ENV: "1"}):
            self.assertFalse(a._hongguo_hls_mode(_Req(WEB_UA)))

    def test_env_hls_keeps_transcode_on(self):
        with self._clean_env(), \
                mock.patch.dict(os.environ, {a._HONGGUO_HLS_ENV: "1"}):
            self.assertTrue(a._hongguo_hls_mode(_Req(TV_UA)))

    def test_env_direct_switches_native_to_direct(self):
        with self._clean_env(), \
                mock.patch.dict(os.environ, {a._HONGGUO_DIRECT_ENV: "1"}):
            self.assertFalse(a._hongguo_hls_mode(_Req(ANDROID_UA)))

    def test_query_switch_both_ways(self):
        with self._clean_env():
            self.assertTrue(a._hongguo_hls_mode(_Req(IOS_UA, "mode=hls")))
            self.assertTrue(a._hongguo_hls_mode(_Req(IOS_UA, "hls=1")))
            self.assertFalse(a._hongguo_hls_mode(_Req(WEB_UA, "mode=mp4")))
            self.assertFalse(a._hongguo_hls_mode(_Req(WEB_UA, "mode=direct")))

    def test_config_switch_both_ways(self):
        with self._clean_env():
            with mock.patch.object(a.config, "peek",
                                   return_value={"hongguo_web_direct": True}):
                self.assertFalse(a._hongguo_hls_mode(_Req(WEB_UA)))
            with mock.patch.object(a.config, "peek",
                                   return_value={"hongguo_web_hls": True}):
                self.assertTrue(a._hongguo_hls_mode(_Req(TV_UA)))

    def test_mode_param_is_idempotent(self):
        once = a._hongguo_url_with_mode(PAGE_URL)
        self.assertIn("mode=hls", once)
        self.assertEqual(a._hongguo_url_with_mode(once), once)
        self.assertEqual(once, a._hongguo_url_with_mode(PAGE_URL))

    def test_mode_param_keeps_existing_query(self):
        url = PAGE_URL + "?at=tok123"
        out = a._hongguo_url_with_mode(url)
        self.assertIn("at=tok123", out)
        self.assertIn("mode=hls", out)

    def test_mode_param_tolerates_empty(self):
        self.assertEqual(a._hongguo_url_with_mode(""), "")


class HongguoWrapperTest(unittest.TestCase):
    def tearDown(self):
        a._HONGGUO_PROBES.clear()

    def test_web_default_switches_to_hls_without_probe(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(a._HONGGUO_DIRECT_ENV, None)
            target = _target(PAGE_URL)
            asyncio.run(a._apply_hongguo_wrapper(target, _Req(WEB_UA)))
        self.assertFalse(target["_direct_mp4"])
        self.assertTrue(target["_hongguo_mode_hls"])
        self.assertIn("mode=hls", target["url"])

    def test_native_client_still_probes_direct(self):
        # 直出要显式开关：默认全员转码，?mode=mp4 时原生端仍探测直出 MP4。
        target = _target(PAGE_URL)
        a._HONGGUO_PROBES[a._hongguo_probe_key(target)] = (True, time.time())
        asyncio.run(a._apply_hongguo_wrapper(target, _Req(IOS_UA, "mode=mp4")))
        self.assertTrue(target["_direct_mp4"])
        self.assertNotIn("mode=", target["url"])
        self.assertFalse(target.get("_hongguo_mode_hls"))

    def test_probe_key_separates_modes(self):
        direct = _target(PAGE_URL)
        hls = dict(_target(PAGE_URL), _hongguo_mode_hls=True)
        self.assertNotEqual(a._hongguo_probe_key(direct), a._hongguo_probe_key(hls))

    def test_hls_does_not_poison_direct_probe_cache(self):
        target = _target(PAGE_URL)
        asyncio.run(a._apply_hongguo_wrapper(target, _Req(WEB_UA)))
        native = _target(PAGE_URL)
        a._HONGGUO_PROBES[a._hongguo_probe_key(native)] = (True, time.time())
        asyncio.run(a._apply_hongguo_wrapper(native, _Req(IOS_UA, "mode=mp4")))
        self.assertTrue(native["_direct_mp4"])


if __name__ == "__main__":
    unittest.main()
