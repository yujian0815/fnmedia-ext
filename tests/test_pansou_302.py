"""盘搜 302 免中转改造回归：相关度归一化、关键词拆分、阿里/UC 直链 302。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch, AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import pansou
import app as appmod


class PansouRelevanceTests(unittest.TestCase):
    def test_colon_variant_matches(self):
        # 归一化去冒号：分享 note 带冒号也能匹配无冒号关键词（此前漏掉阿里/UC 源）
        self.assertEqual(
            pansou._relevance("生化危机：爆发夜 Resident Evil (2026)", "生化危机爆发夜"),
            100)

    def test_unrelated_rejected(self):
        self.assertEqual(pansou._relevance("流浪地球2 (2023)", "生化危机爆发夜"), 0)

    def test_token_fallback(self):
        # 空格分词逐词命中
        self.assertGreater(
            pansou._relevance("生化危机 爆发夜 4K", "生化危机 爆发夜"), 0)

    def test_search_kw_keeps_subtitle_space_separated(self):
        kw = appmod._pansou_search_kw("生化危机：爆发夜")
        self.assertIn("爆发夜", kw)
        self.assertIn(" ", kw)  # 空格分隔便于拆主名做双关键词召回


class PansouDirect302Tests(unittest.IsolatedAsyncioTestCase):
    async def test_direct_302_to_ali_signed_url_no_relay(self):
        # 阿里原画直链免 Cookie：/direct 应 302 到签名直链（客户端直连 CDN，免 NAS 中转）
        from starlette.requests import Request
        req = Request({"type": "http", "method": "GET", "path": "/",
                       "query_string": b"index=0", "headers": []})
        snap = {"url": "/v/api/ext/pan/ali/play?fid=FID1", "pan": True,
                "pan_provider": "ali", "m3u8": False,
                "line": "builtin-pansou::PanSou网盘高清"}
        fake_mod = type("M", (), {})()
        fake_mod.playable = lambda fid: {"url": "https://dl1-v6.aliyundrive.cloud/signed", "m3u8": False}
        with patch.object(appmod, "_fixed_media_target",
                          return_value={"_pansou_manual": True}), \
                patch.object(appmod, "_await_pansou_target",
                          new=AsyncMock(return_value=snap)), \
                patch.dict(appmod._PAN_MODS, {"ali": fake_mod}, clear=False):
            resp = await appmod.direct_proxy("MGX", req)
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.headers["location"],
                         "https://dl1-v6.aliyundrive.cloud/signed")

    async def test_direct_quark_falls_back_to_relay(self):
        # 夸克需 Cookie：/direct 302 回 /pan/play 由 NAS 注入 Cookie 中转
        from starlette.requests import Request
        req = Request({"type": "http", "method": "GET", "path": "/",
                       "query_string": b"index=0", "headers": []})
        snap = {"url": "/v/api/ext/pan/play?fid=FID2", "pan": True,
                "pan_provider": "quark", "m3u8": False,
                "line": "builtin-pansou::PanSou网盘高清"}
        with patch.object(appmod, "_fixed_media_target",
                          return_value={"_pansou_manual": True}), \
                patch.object(appmod, "_await_pansou_target",
                          new=AsyncMock(return_value=snap)):
            resp = await appmod.direct_proxy("MGX", req)
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.headers["location"], "/v/api/ext/pan/play?fid=FID2")


class PansouDeadMsgTests(unittest.TestCase):
    def test_dead_msg_window(self):
        import time as _t
        mg = "MGDEAD"
        with patch.object(appmod, "_pansou_manual_state", return_value="dead"), \
                patch.object(appmod, "_pansou_is_user_pick", return_value=True), \
                patch.dict(appmod._PAN_DEAD_MSG_T0, {}, clear=True):
            self.assertTrue(appmod._pansou_dead_msg_active(mg))   # 首次记 t0
            self.assertTrue(appmod._pansou_dead_msg_active(mg))   # 窗口内
            appmod._PAN_DEAD_MSG_T0[mg] = _t.time() - appmod._PAN_DEAD_MSG_WIN - 1
            self.assertFalse(appmod._pansou_dead_msg_active(mg))  # 窗口过后放行
            # 过期后保持 False，不重置 t0 重新提示
            self.assertFalse(appmod._pansou_dead_msg_active(mg))

    def test_dead_msg_requires_user_pick(self):
        with patch.object(appmod, "_pansou_manual_state", return_value="dead"), \
                patch.object(appmod, "_pansou_is_user_pick", return_value=False), \
                patch.dict(appmod._PAN_DEAD_MSG_T0, {}, clear=True):
            self.assertFalse(appmod._pansou_dead_msg_active("MGX"))

    def test_dead_msg_only_when_dead(self):
        with patch.object(appmod, "_pansou_manual_state", return_value="ready"), \
                patch.object(appmod, "_pansou_is_user_pick", return_value=True), \
                patch.dict(appmod._PAN_DEAD_MSG_T0, {}, clear=True):
            self.assertFalse(appmod._pansou_dead_msg_active("MGX"))

    def test_message_ts_builds(self):
        # 纯文字提示分片可生成（ffmpeg 可用时）；无 ffmpeg 环境跳过。
        import panqr
        if not panqr.ffmpeg_available():
            self.skipTest("ffmpeg not available")
        data = panqr.build_message_ts("网盘分享已失效", "已切换在线线路")
        self.assertTrue(data and len(data) > 1000)
        self.assertEqual(data[:1], b"\x47")  # TS 同步字节


if __name__ == "__main__":
    unittest.main()


class PansouTitleArmTests(unittest.IsolatedAsyncioTestCase):
    """虚拟网盘 mg 不在 store 绑定时，片名须经 _PANSOU_MEDIA_MAP→_play_brief 还原，
    否则 main 手切分支空标题只回占位、不 arm → 占位分片永不 kick → 永远不出画。"""

    def setUp(self):
        self.mg = "pansou-virtual-mg-0001"
        appmod._PANSOU_MEDIA_MAP[self.mg] = ("og-pansou", 0)

    def tearDown(self):
        appmod._PANSOU_MEDIA_MAP.pop(self.mg, None)

    def test_title_resolves_via_map_and_play_brief(self):
        with patch.object(appmod.store, "resolve_media_guid", return_value=None), \
                patch.object(appmod, "chart_guid_by_media", return_value=None), \
                patch.object(appmod, "_play_brief",
                             return_value={"guid": "og-pansou", "title": "给阿嬷的情书"}):
            self.assertEqual(appmod._title_for_media(self.mg), "给阿嬷的情书")

    async def test_main_manual_pansou_arms_with_resolved_title(self):
        from urllib.parse import urlencode
        from starlette.requests import Request
        req = Request({"type": "http", "method": "GET",
                       "path": f"/v/media/online/{self.mg}/main.m3u8",
                       "query_string": urlencode(
                           {"line": appmod.PANSOU_LINE, "index": 0}).encode(),
                       "headers": [(b"user-agent", b"Mozilla/5.0")]})
        armed = []
        with patch.object(appmod.store, "resolve_media_guid", return_value=None), \
                patch.object(appmod, "chart_guid_by_media", return_value=None), \
                patch.object(appmod, "_play_brief",
                             return_value={"guid": "og-pansou", "title": "给阿嬷的情书"}), \
                patch.object(appmod, "_pansou_is_user_pick", return_value=True), \
                patch.object(appmod, "_pansou_manual_state", return_value=""), \
                patch.object(appmod, "_pansou_manual_arm",
                             side_effect=lambda mg, t, i: armed.append((mg, t, i))):
            resp = await appmod.hls_main(self.mg, req)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(armed, [(self.mg, "给阿嬷的情书", 0)])


class PansouMediaMapPersistenceTests(unittest.TestCase):
    """重启后缓存网盘卡 mg 必须能反查身份：映射持久化+启动加载。"""

    def test_register_flush_and_reload(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            st = Path(td) / "pansou_media.json"
            with patch.object(appmod, "_PANSOU_MEDIA_STATE", st), \
                    patch.object(appmod, "_pansou_available", return_value=True):
                appmod._PANSOU_MEDIA_MAP.clear()
                appmod._pansou_register_media("og-persist", 0)
                appmod._pansou_flush_media_map()
                self.assertTrue(st.exists())
                appmod._PANSOU_MEDIA_MAP.clear()
                appmod._pansou_load_media_map()
                mg = appmod.ep_media_guid(
                    appmod.episode_guid("og-persist", "", 0), appmod.PANSOU_LINE)
                self.assertEqual(appmod._PANSOU_MEDIA_MAP.get(mg),
                                 ("og-persist", 0))
        appmod._PANSOU_MEDIA_MAP.clear()


class HongguoMainSelfHealTests(unittest.IsolatedAsyncioTestCase):
    """红果是普通 CMS（同步真清单秒播）：App/TV 原生播放器不解占位自愈 HLS，
    归入慢源占位会转圈不出画。上游瞬时 5xx 用 503+Retry-After 让客户端重试。"""

    def test_hongguo_line_is_normal_cms_not_slow(self):
        hg = {"line": "红果短剧(Web容器)",
              "url": "http://127.0.0.1:18821/s/hongguo_web/play/x.m3u8"}
        self.assertTrue(appmod._is_hongguo_line(hg))
        self.assertFalse(appmod._is_slow_line(hg))
        self.assertTrue(appmod._is_hongguo_line(
            {"line": "其它名字", "url": "http://127.0.0.1:18821/s/hongguo_web/p.m3u8"}))
        self.assertFalse(appmod._is_slow_line(
            {"line": "baofeng::m3u8", "url": "https://bfzyapi.com/x.m3u8"}))

    async def test_main_fetch_fail_returns_retryable_503_not_502(self):
        from urllib.parse import urlencode
        from starlette.requests import Request
        mg = "hg-main-selfheal-0001"
        target = {"line": "红果短剧(Web容器)", "index": 0, "online_guid": "og-hg",
                  "url": "http://127.0.0.1:18821/s/hongguo_web/play/x.m3u8",
                  "m3u8": True}
        req = Request({"type": "http", "method": "GET",
                       "path": f"/v/media/online/{mg}/main.m3u8",
                       "query_string": urlencode(
                           {"line": target["line"], "index": 0}).encode(),
                       "headers": [(b"user-agent", b"Mozilla/5.0")]})
        with patch.object(appmod.store, "resolve_media_guid", return_value=target), \
                patch.object(appmod, "_pick_episode", return_value=target), \
                patch.object(appmod, "_get_playlist_cached",
                             new=AsyncMock(return_value=None)):
            resp = await appmod.hls_main(mg, req)
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.headers.get("retry-after"), "2")


class PlaylistPartialCacheTests(unittest.IsolatedAsyncioTestCase):
    """上游渐进残清单（无 ENDLIST）不得按 120s 缓存：否则播放器拿 1 片窗口停摆
    到过期（首点「播放出错」/加载很久才继续）。残清单只保鲜 2s。"""

    async def test_partial_body_expires_in_2s_and_full_body_keeps_ttl(self):
        key = "partial-cache-test"
        appmod._PLAYLIST_CACHE.pop(key, None)
        appmod._CHAMPION_KEYS.discard(key)
        partial = "#EXTM3U\n#EXTINF:4.0,\nseg0.ts\n"
        full = partial + "#EXT-X-ENDLIST\n"
        appmod._playlist_cache_put(key, partial, champion=True)
        self.assertNotIn(key, appmod._CHAMPION_KEYS)
        hit = appmod._PLAYLIST_CACHE[key]
        self.assertLessEqual(appmod._PLAYLIST_TTL - (
            __import__("time").time() - hit[0]), 2.5)
        appmod._playlist_cache_put(key, full, champion=True)
        self.assertIn(key, appmod._CHAMPION_KEYS)
        hit = appmod._PLAYLIST_CACHE[key]
        self.assertGreater(appmod._PLAYLIST_TTL - (
            __import__("time").time() - hit[0]), 100)
        appmod._PLAYLIST_CACHE.pop(key, None)
        appmod._CHAMPION_KEYS.discard(key)
