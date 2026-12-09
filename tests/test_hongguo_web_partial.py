"""红果 Web 首播出错修复：渐进残清单对 Web 回直播式占位+后台补全 job；App 不变。"""
import asyncio
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "proxy"))
import app as appmod  # noqa: E402

PARTIAL = ("#EXTM3U\n#EXT-X-VERSION:7\n#EXT-X-TARGETDURATION:4\n"
           "#EXT-X-MAP:URI=\"seg?u=aA\"\n#EXTINF:4.0,\nseg?u=aA\n")
FULL = PARTIAL + "#EXTINF:4.0,\nseg?u=aB\n#EXT-X-ENDLIST\n"


def _req(ua, extra_query=""):
    from starlette.requests import Request
    qs = "line=%E7%BA%A2%E6%9E%9C&index=0"
    if extra_query:
        qs += "&" + extra_query
    scope = {"type": "http", "method": "GET", "path": "/v/media/online/m/main.m3u8",
             "headers": [(b"user-agent", ua.encode())],
             "query_string": qs.encode()}
    return Request(scope)


class HongguoWebPartialTests(unittest.TestCase):
    def setUp(self):
        appmod._HONGGUO_PROBES.clear()

    def _run_main(self, ua, body):
        picked = {"line": "红果短剧(Web容器)", "index": 0, "url": "http://127.0.0.1:8080/hongguo_web/a.m3u8"}

        async def fake_get(mg, p, request, **kw):
            return body

        async def fake_verify(b, request, p):
            return True

        with mock.patch.object(appmod, "_pick_episode", lambda mg, r: picked), \
                mock.patch.object(appmod, "_get_playlist_cached", fake_get), \
                mock.patch.object(appmod, "_verify_rewritten_first_seg", fake_verify), \
                mock.patch.object(appmod, "_is_slow_line", lambda p: False), \
                mock.patch.object(appmod, "_hg_full_job", lambda *a: None), \
                mock.patch.object(appmod.sourcehealth, "record", lambda *a: None), \
                mock.patch.object(appmod.sourcehealth, "source_key_of",
                                  lambda *a: None):
            resp = asyncio.run(appmod._hls_main_impl("m", _req(ua)))
        return resp

    def test_web_partial_gets_live_placeholder(self):
        resp = self._run_main("Mozilla/5.0 (Windows NT 10.0) Chrome/158.0.0.0",
                              PARTIAL)
        text = resp.body.decode()
        self.assertIn("placeholder.ts", text)
        self.assertNotIn("#EXT-X-ENDLIST", text)

    def test_app_partial_unchanged(self):
        resp = self._run_main("fnOS/1.0 Android/14", PARTIAL)
        self.assertIn("#EXTINF", resp.body.decode())
        self.assertNotIn("placeholder.ts", resp.body.decode())

    def test_web_full_returned_directly(self):
        resp = self._run_main("Mozilla/5.0 (Windows NT 10.0) Chrome/158.0.0.0",
                              FULL)
        self.assertIn("#EXT-X-ENDLIST", resp.body.decode())

    def test_full_job_caches_complete_playlist(self):
        picked = {"line": "红果短剧(Web容器)", "index": 0, "url": "http://127.0.0.1:8080/hongguo_web/a.m3u8"}
        key = appmod._playlist_cache_key(picked)
        calls = {"n": 0}

        async def fake_build(mg, p, request):
            calls["n"] += 1
            return (FULL if calls["n"] >= 2 else PARTIAL), "http://127.0.0.1:8080/hongguo_web/"

        async def run():
            with mock.patch.object(appmod, "_build_playlist_body", fake_build), \
                    mock.patch.object(appmod.asyncio, "sleep",
                                      mock.AsyncMock()):
                appmod._HG_FULL_JOBS.pop(key, None)
                appmod._hg_full_job("m", picked, _req("Mozilla/5.0"))
                task = appmod._HG_FULL_JOBS.get(key)
                if task:
                    await task
        asyncio.run(run())
        hit = appmod._PLAYLIST_CACHE.get(key)
        self.assertIsNotNone(hit)
        self.assertIn("#EXT-X-ENDLIST", hit[1])
        appmod._PLAYLIST_CACHE.pop(key, None)
        appmod._CHAMPION_KEYS.discard(key)

    def test_hongguo_fake_m3u8_is_treated_as_direct_mp4(self):
        picked = {"line": "红果短剧(Web容器)", "index": 0, "headers": {},
                  "url": "http://127.0.0.1:8080/s/hongguo_web/play/1/1.m3u8"}
        async def fake_resolve(target, request):
            return target
        async def fake_probe(request, url, headers):
            return True
        with mock.patch.object(appmod, "_resolve_if_needed", fake_resolve), \
                mock.patch.object(appmod, "_hongguo_url_is_direct_mp4", fake_probe):
            body, base = asyncio.run(
                appmod._build_playlist_body("m", picked,
                                            _req("fnOS/1.0 Android/14", "mode=mp4")))
        self.assertIs(body, appmod._NOT_HLS)
        self.assertIsNone(base)
        self.assertTrue(picked["_direct_mp4"])

    def test_hongguo_guess_wrapper_follows_probe(self):
        picked = {"line": "红果短剧(Web容器)", "index": 0,
                  "url": "http://127.0.0.1:8080/s/hongguo_web/play/1/1.m3u8"}
        self.assertEqual(appmod._guess_wrapper(picked), ("HLS", True))
        picked["_direct_mp4"] = True
        self.assertEqual(appmod._guess_wrapper(picked), ("MP4", False))

    def test_apply_hongguo_wrapper_probes_and_caches_on_target(self):
        """显式直出（?mode=mp4）时，探测结果按 target 缓存、不重复探测。"""
        picked = {"line": "红果短剧(Web容器)", "index": 0, "headers": {},
                  "url": "http://127.0.0.1:8080/s/hongguo_web/play/1/1.m3u8"}
        calls = {"n": 0}

        async def fake_probe(request, url, headers):
            calls["n"] += 1
            return True

        other = {"line": "红果短剧(Web容器)", "index": 0, "headers": {},
                 "url": "http://127.0.0.1:8080/s/hongguo_web/play/1/1.m3u8"}

        async def run():
            with mock.patch.object(appmod, "_hongguo_url_is_direct_mp4", fake_probe):
                q = "mode=mp4"
                await appmod._apply_hongguo_wrapper(picked, _req("fnOS/1.0 Android/14", q))
                await appmod._apply_hongguo_wrapper(picked, _req("fnOS/1.0 Android/14", q))
                await appmod._apply_hongguo_wrapper(other, _req("fnOS/1.0 Android/14", q))

        asyncio.run(run())
        self.assertEqual(calls["n"], 1)
        self.assertTrue(picked["_direct_mp4"])
        self.assertTrue(other["_direct_mp4"])
        self.assertEqual(appmod._guess_wrapper(picked), ("MP4", False))

    def test_web_ua_defaults_to_transcode_without_probe(self):
        """默认分流：Web 不探测直出 MP4，直接改请求转码清单（wrapper=HLS）。

        飞牛 Web 播放器是 hls.js 管线，喂它 /direct 的 MP4 会重试后报错，所以 Web
        默认转码；探测只对 App/TV 等原生客户端做。
        """
        picked = {"line": "红果短剧(Web容器)", "index": 0, "headers": {},
                  "url": "http://127.0.0.1:8080/s/hongguo_web/play/1/1.m3u8"}
        calls = {"n": 0}

        async def fake_probe(request, url, headers):
            calls["n"] += 1
            return True

        async def run():
            with mock.patch.dict(os.environ, {}, clear=False), \
                    mock.patch.object(appmod, "_hongguo_url_is_direct_mp4", fake_probe):
                os.environ.pop(appmod._HONGGUO_DIRECT_ENV, None)
                await appmod._apply_hongguo_wrapper(
                    picked, _req("Mozilla/5.0 (Windows NT 10.0) Chrome/158.0.0.0"))

        asyncio.run(run())
        self.assertEqual(calls["n"], 0, "Web 默认转码，不该探测直出 MP4")
        self.assertFalse(picked["_direct_mp4"])
        self.assertTrue(picked.get("_hongguo_mode_hls"))
        self.assertIn("mode=hls", picked["url"])
        self.assertEqual(appmod._guess_wrapper(picked), ("HLS", True))

    def test_web_ua_direct_switch_probes_mp4(self):
        """显式直出开关（?mode=mp4 / FNM_HONGGUO_WEB_DIRECT=1）下 Web 也探测 MP4。"""
        picked = {"line": "红果短剧(Web容器)", "index": 0, "headers": {},
                  "url": "http://127.0.0.1:8080/s/hongguo_web/play/1/1.m3u8"}
        calls = {"n": 0}

        async def fake_probe(request, url, headers):
            calls["n"] += 1
            return True

        async def run():
            with mock.patch.object(appmod, "_hongguo_url_is_direct_mp4", fake_probe):
                await appmod._apply_hongguo_wrapper(
                    picked, _req("Mozilla/5.0 (Windows NT 10.0) Chrome/158.0.0.0",
                                 "mode=mp4"))

        asyncio.run(run())
        self.assertEqual(calls["n"], 1)
        self.assertTrue(picked["_direct_mp4"])
        self.assertEqual(appmod._guess_wrapper(picked), ("MP4", False))

    def test_web_ua_opt_in_switch_skips_probe_and_uses_hls(self):
        """显式开关（FNM_HONGGUO_WEB_HLS=1）让原生端也跳过探测、改请求转码清单。"""
        picked = {"line": "红果短剧(Web容器)", "index": 0, "headers": {},
                  "url": "http://127.0.0.1:8080/s/hongguo_web/play/1/1.m3u8"}
        calls = {"n": 0}

        async def fake_probe(request, url, headers):
            calls["n"] += 1
            return True

        async def run():
            with mock.patch.dict(os.environ, {appmod._HONGGUO_HLS_ENV: "1"}), \
                    mock.patch.object(appmod, "_hongguo_url_is_direct_mp4", fake_probe):
                await appmod._apply_hongguo_wrapper(
                    picked, _req("fnOS/1.0 Android/14"))

        asyncio.run(run())
        self.assertEqual(calls["n"], 0, "转码模式不需要探测直出 MP4")
        self.assertFalse(picked["_direct_mp4"])
        self.assertTrue(picked.get("_hongguo_mode_hls"))
        self.assertIn("mode=hls", picked["url"])
        self.assertEqual(appmod._guess_wrapper(picked), ("HLS", True))

    def test_apply_hongguo_wrapper_keeps_hls_when_upstream_is_hls(self):
        picked = {"line": "红果短剧(Web容器)", "index": 0, "headers": {},
                  "url": "http://127.0.0.1:8080/s/hongguo_web/play/1/1.m3u8"}

        async def fake_probe(request, url, headers):
            return False

        async def run():
            with mock.patch.object(appmod, "_hongguo_url_is_direct_mp4", fake_probe):
                await appmod._apply_hongguo_wrapper(picked, _req("Mozilla/5.0"))

        asyncio.run(run())
        self.assertFalse(picked["_direct_mp4"])
        self.assertEqual(appmod._guess_wrapper(picked), ("HLS", True))
