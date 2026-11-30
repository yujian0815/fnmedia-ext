"""beta.10 播放批正式契约用例（QA 钉契约，进冻结）。

形状四方签：sentinel 六键黑名单 + 双源取值、G5 占位进 prepare 返回已证实、
G10 prepare 成功清残留键、b9.1 store 重建、b9.2 history 反查、② not_found
fail-closed（②-media 结构化 reason + ②-app 消费）。镜像 dev 副本探针
probe_b10.py（1dfb2c23，16 格）的已签形状，加冻结所需的 state 隔离。

红先基线 = beta.9 app.py df73db25 / xlib.py 993e1277 / xiaoya_media.py 75647138。
"""
import asyncio
import os
import tempfile
import unittest
from unittest import mock

import proxy.app as appmod
import proxy.catvod as catvod

LINE = appmod.XIAOYA_LINE
FAIL_KEYS = {"probe_unavailable", "not_found", "bind_timeout",
             "search_or_detail_error", "invalid_file_or_episode", "disabled"}


def prepared(**kw):
    t = {"url": "http://192.168.31.168:5678/d/a/b.mkv?sign=1",
         "_xiaoya_path": "/每日更新/电影/a/b.mkv",
         "_xiaoya_manual": True, "_fixed_line": True,
         "online_guid": "og1", "index": 0, "line": LINE,
         "_xiaoya_compat": {"mode": "audio",
                            "reason": "copy video; convert unsupported audio to AAC"}}
    t.update(kw)
    return t


class _StateIso(unittest.TestCase):
    """隔离 FNM_STATE_DIR 与 folders 全局态，避免顺序污染（beta.8 t4 教训）。"""

    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="b10qa-")
        self._old_state = os.environ.get("FNM_STATE_DIR")
        os.environ["FNM_STATE_DIR"] = self._tmp
        self._old_folders_path = appmod._FOLDERS_STATE_PATH
        self._old_folders_loaded = appmod._FOLDERS_STATE_LOADED
        appmod._FOLDERS_STATE_PATH = os.path.join(self._tmp, "folders.json")
        appmod._FOLDERS_STATE_LOADED = False
        appmod._FOLDERS_STATE.clear()

    def tearDown(self):
        appmod._FOLDERS_STATE_PATH = self._old_folders_path
        appmod._FOLDERS_STATE_LOADED = self._old_folders_loaded
        appmod._FOLDERS_STATE.clear()
        if self._old_state is None:
            os.environ.pop("FNM_STATE_DIR", None)
        else:
            os.environ["FNM_STATE_DIR"] = self._old_state


class SentinelGrids(_StateIso, unittest.IsolatedAsyncioTestCase):
    def test_g1_prepared_http_released(self):
        self.assertEqual(appmod._relay_sentinel_kind(prepared()), "",
                         "已解析 http target 必须放行")

    def test_g2_prepared_native_released(self):
        t = prepared(url=catvod.NATIVE_PREFIX + "/每日更新/电影/a/b.mkv")
        self.assertEqual(appmod._relay_sentinel_kind(t), "",
                         "已解析 native target 必须放行")

    def test_g3_placeholder_still_blocked(self):
        t = {"url": "xiaoya://placeholder", "_xiaoya_manual": True, "line": LINE}
        self.assertEqual(appmod._relay_sentinel_kind(t), "xiaoya")

    async def test_g4_resolve_manual_prepared_passes(self):
        t = prepared()
        got = await appmod._relay_resolve_manual("mg1", t)
        self.assertIs(got, t, "已解析 target 不得抛 404 invalid_file_or_episode")

    async def test_g5_ensure_relay_job_rejudges_after_prepare(self):
        # 占位进（sentinel=xiaoya），prepare 解析成已证实 target：
        # 必须在 prepare 之后重判，否则旧 sentinel 把它永久钉成 pending。
        placeholder = {"url": "xiaoya://placeholder", "_xiaoya_manual": True,
                       "line": LINE, "online_guid": "og1"}
        resolved = prepared(_xiaoya_compat={"mode": "direct", "reason": "copy video"})
        with mock.patch.object(appmod, "_xiaoya_prepare",
                               new=mock.AsyncMock(return_value=(resolved, {},
                                                                resolved["_xiaoya_compat"]))):
            with self.assertRaises(ValueError) as cm:
                await appmod._ensure_relay_job(placeholder, None)
        self.assertIn("应走原画direct", str(cm.exception),
                      "prepare 后必须重判 sentinel：应落 compat 兜底而不是 pending")

    async def test_g10_prepare_clears_stale_error(self):
        t = prepared(_xiaoya_error="bind_timeout")
        import xiaoya_media
        with mock.patch.object(xiaoya_media, "resolve_input",
                               new=mock.AsyncMock(return_value=("http://cdn.example/x.mkv", []))):
            ready, _meta, comp = await appmod._xiaoya_prepare(t, None)
        self.assertEqual(str(ready.get("_xiaoya_error") or ""), "",
                         "本轮取到 path 必须清掉上一轮残留失败键")
        self.assertEqual(appmod._relay_sentinel_kind(ready), "",
                         "重绑成功的 target 不得被残留键判成未证实")

    async def test_g6_mode_error_not_found_explicit(self):
        t = {"url": "", "_xiaoya_manual": True, "line": LINE, "online_guid": "og1",
             "_xiaoya_error": "not_found",
             "_xiaoya_compat": {"mode": "error", "reason": "not_found"}}
        self.assertEqual(appmod._relay_sentinel_kind(t), "xiaoya")
        with self.assertRaises(appmod._RelayManualPending) as cm:
            await appmod._relay_resolve_manual("mg1", t)
        self.assertEqual(cm.exception.payload.get("reason"), "not_found",
                         "未证实必须给确定原因，不能一律 invalid_file_or_episode")

    def test_g7_probe_unavailable_not_released(self):
        t = prepared(_xiaoya_compat={"mode": "direct", "reason": "probe_unavailable"})
        self.assertEqual(appmod._relay_sentinel_kind(t), "xiaoya",
                         "probe 失败的 /d/ 假链不得放行")

    def test_g8_residual_error_key_with_direct_mode(self):
        t = prepared(_xiaoya_error="bind_timeout")
        t.pop("_xiaoya_compat")
        self.assertEqual(appmod._relay_sentinel_kind(t), "xiaoya",
                         "残留失败键经 _xiaoya_error 带入时也不得放行")

    def test_g8b_all_six_keys_blocked(self):
        for k in sorted(FAIL_KEYS):
            with self.subTest(reason=k):
                t = prepared(_xiaoya_compat={"mode": "direct", "reason": k})
                self.assertEqual(appmod._relay_sentinel_kind(t), "xiaoya")


class B91Rebuild(_StateIso):
    def test_g9_unmapped_xiaoya_media_recovers_from_store(self):
        with mock.patch.object(appmod.store, "recover_fixed_line_target", return_value=None), \
             mock.patch.object(appmod.store, "online_guid_by_media", return_value="og1"), \
             mock.patch.object(appmod.store, "get_title_by_guid", return_value=None), \
             mock.patch.object(appmod, "_xiaoya_available", return_value=True), \
             mock.patch.object(appmod, "_PANSOU_MEDIA_MAP", {}), \
             mock.patch.object(appmod, "_XIAOYA_MEDIA_MAP", {}):
            got = appmod._fixed_media_target("ddcf6d6e5510f57015d072c57c6a4201",
                                             None, LINE, 3)
        self.assertIsNotNone(got, "map miss 但 store 能解出 og 时不得 410")
        self.assertEqual(got.get("line"), LINE)
        self.assertEqual(int(got.get("index", -1)), 3)


class B92HistoryRebuild(_StateIso):
    def test_g11_history_reverse_lookup_when_title_evicted(self):
        mg = "ddcf6d6e5510f57015d072c57c6a4201"
        rec = {"media_guid": mg, "video_guid": "",
               "snapshot": {"guid": "95d42e3b40ccefe45689c4e7df0b4fe4",
                            "title": "生化危机：爆发夜"}}
        with mock.patch.object(appmod.store, "recover_fixed_line_target", return_value=None), \
             mock.patch.object(appmod.store, "online_guid_by_media", return_value=None), \
             mock.patch.object(appmod.store, "resolve_media_guid", return_value=None), \
             mock.patch.object(appmod.store, "get_title_by_guid", return_value=None), \
             mock.patch.object(appmod.history, "all", return_value=[rec]), \
             mock.patch.object(appmod, "_xiaoya_available", return_value=True), \
             mock.patch.object(appmod, "_PANSOU_MEDIA_MAP", {}), \
             mock.patch.object(appmod, "_XIAOYA_MEDIA_MAP", {}):
            got = appmod._fixed_media_target(mg, None, LINE, 3)
        self.assertIsNotNone(got, "title 被淘汰后必须能经历史反查重建，不得 410")
        self.assertEqual(got.get("online_guid"), "95d42e3b40ccefe45689c4e7df0b4fe4")
        self.assertEqual(int(got.get("index", -1)), 3)


class B92NoHistory(_StateIso):
    def test_g12_evicted_and_no_history_gives_not_found(self):
        mg = "ddcf6d6e5510f57015d072c57c6a4201"
        with mock.patch.object(appmod.store, "recover_fixed_line_target", return_value=None), \
             mock.patch.object(appmod.store, "online_guid_by_media", return_value=None), \
             mock.patch.object(appmod.store, "resolve_media_guid", return_value=None), \
             mock.patch.object(appmod.store, "get_title_by_guid", return_value=None), \
             mock.patch.object(appmod.history, "all", return_value=[]), \
             mock.patch.object(appmod, "_PANSOU_MEDIA_MAP", {}), \
             mock.patch.object(appmod, "_XIAOYA_MEDIA_MAP", {}):
            got = appmod._fixed_media_target(mg, None, LINE, 3)
        self.assertIsNone(got, "两条重建路都断时不得造出假 target")
        r = appmod._fixed_line_error_response(LINE)
        self.assertEqual(r.status_code, 404)
        body = r.body.decode("utf-8")
        self.assertIn("not_found", body)
        self.assertIn("小雅无此片", body)


class PrepareFailClosed(_StateIso, unittest.IsolatedAsyncioTestCase):
    async def test_g13_not_found_signal_fails_closed(self):
        import xiaoya_media
        t = prepared()
        t.pop("_xiaoya_compat", None)   # 去掉 preset，否则走复用支根本不 probe
        with mock.patch.object(xiaoya_media, "probe",
                               new=mock.AsyncMock(return_value={"ok": False, "error": "not_found"})):
            ready, meta, comp = await appmod._xiaoya_prepare(t, None)
        self.assertEqual(comp.get("mode"), "error")
        self.assertEqual(comp.get("reason"), "not_found")
        self.assertEqual(str(ready.get("url") or ""), "", "不得留下 /d/ 假链")
        self.assertEqual(str(ready.get("_xiaoya_path") or ""), "")
        self.assertEqual(appmod._relay_sentinel_kind(ready), "xiaoya")

    async def test_g14_probe_slow_keeps_direct_but_blocked(self):
        import xiaoya_media
        t = prepared()
        t.pop("_xiaoya_compat", None)
        with mock.patch.object(xiaoya_media, "probe",
                               new=mock.AsyncMock(return_value={"ok": False, "error": "probe_failed"})):
            ready, meta, comp = await appmod._xiaoya_prepare(t, None)
        self.assertEqual(comp.get("reason"), "probe_unavailable",
                         "探测慢/抖动仍保留 direct 兜底（Web 302 best-effort 不受影响）")
        self.assertEqual(appmod._relay_sentinel_kind(ready), "xiaoya",
                         "但 relay 不放行")

    def test_g15_resolve_fallback_classifies_no_direct_link(self):
        import xiaoya_media
        xiaoya_media._RESOLVE_FALLBACK.clear()
        libmod = xiaoya_media.xlib if hasattr(xiaoya_media, "xlib") else __import__("xlib")
        with mock.patch.object(libmod, "library") as lib:
            lib.signed_raw = mock.AsyncMock(
                side_effect=RuntimeError("小雅转存代理无直链: status=200"))
            asyncio.new_event_loop().run_until_complete(
                xiaoya_media.resolve_input("/a/missing.mkv"))
        self.assertEqual(xiaoya_media._RESOLVE_FALLBACK.get("/a/missing.mkv"), "not_found")


if __name__ == "__main__":
    unittest.main(verbosity=2)