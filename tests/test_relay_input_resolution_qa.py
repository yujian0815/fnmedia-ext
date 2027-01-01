"""2c P0：占位线路（pansou/xiaoya manual）必须先解析出真实地址，哨兵绝不可进 ffmpeg。

运行态证据（2b 部署后）：PanSou 线 stderr `Error opening input: Protocol not found`
—— 因为 `_pansou_manual_target()` 的 `url` 是菜单哨兵 `pansou://manual`
（`_xiaoya_empty_target()` 同族 `xiaoya://manual`），它只用于出现在线路菜单里，
不解析、不搜索、不转存。红果线的 5XX 是本地 reshipper 上游 502，不属本文件。

契约（本文件即判据，接口名以产品实现为准）：
  `_relay_sentinel_kind(target)` / `_relay_input_wait()` /
  `_relay_resolve_manual(mg, target)` / `_relay_manual_pending_response(pend)`
1. 状态三分：pending → 503 + `Retry-After: 2` + `Cache-Control: no-store` +
   `X-Fnmedia-Relay-Pending: 1`；源里明确没有 → 404 + `reason`（不回显哨兵）；
   ffmpeg 真跑挂才 502。409 不使用。
2. 哨兵永不出现在 spawn 的 argv 任何元素里；解析未完成时**根本不 spawn**。
3. 等待有界：预算用尽返回 503，且 `_RELAY_RESERVED_GENERATION`/`_RELAY_JOBS` 零新增。
4. 小雅 `_xiaoya_ffmpeg_args` 只允许 UA/proxy/headers；出现 `-i`（或哨兵）即契约
   被破坏，必须显式中止，**不得静默清洗**（会留下悬空 `-i` 被 ffmpeg 吞 token）。
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

# 农场纪律：候选验证必须能指向候选树，并打印真正被 import 的 app.py。
_ROOT = Path(os.environ.get("FNM_REPO_ROOT") or Path(__file__).resolve().parents[1])
for _p in (_ROOT / "proxy", _ROOT / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import app as appmod  # noqa: E402
from test_ios_relay import _Proc, _request  # noqa: E402  （同目录既有替身）

_HAS_PANSOU_MANUAL = hasattr(appmod, "_PANSOU_MAN_STATE")

print("APP_FILE=%s" % getattr(appmod, "__file__", "?"))

SENTINELS = ("pansou://manual", "xiaoya://manual")


class _Captured(Exception):
    """捕获 argv 后中断，避免真的起 ffmpeg。"""


def _argv_list(argv) -> list[str]:
    return [str(x) for x in argv]


class _RelayInputResolutionTests(unittest.IsolatedAsyncioTestCase):
    def _pansou_target(self) -> dict:
        return {
            "url": "pansou://manual", "line": appmod.PANSOU_LINE, "index": 0,
            "headers": {}, "xsrc": True, "_pansou_manual": True,
            "online_guid": "og-x", "media_guid": "mg-x",
        }

    def _xiaoya_target(self) -> dict:
        return {
            "url": "xiaoya://manual", "line": "builtin-xiaoya::小雅资源",
            "index": 0, "season": 1, "headers": {}, "xsrc": True, "catvod": True,
            "_xiaoya_manual": True,
            # 真实形状：resolve_input() 只产 UA/proxy/headers，绝不产 -i。
            "_xiaoya_ffmpeg_args": [
                "-user_agent", "Mozilla/5.0 fnmedia-ext",
                "-headers", "X: 1\r\n",
            ],
            "online_guid": "og-y", "media_guid": "mg-y",
        }

    async def _capture_argv(self, target: dict) -> list[list[str]]:
        captured: list[list[str]] = []
        prep = AsyncMock(return_value=(dict(target), {}, {"mode": "video"}))
        tmpdir = tempfile.mkdtemp(prefix="relay-iso-")
        residue_legacy = self._legacy_relay_files()

        async def _fake_exec(*args, **kwargs):
            captured.append(_argv_list(args))
            raise _Captured("argv captured")

        with patch.object(appmod, "_RELAY_DIR", tmpdir), \
                patch.object(appmod, "_xiaoya_prepare", prep), \
                patch.object(appmod.asyncio, "create_subprocess_exec", _fake_exec):
            try:
                await appmod._ensure_relay_job(dict(target))
            except (_Captured, appmod._RelayManualPending):
                pass
            except ValueError as exc:
                self.assertIn("unresolved", str(exc).lower(),
                              "解析未完成必须以显式 unresolved 中止：%s" % exc)
            except Exception as exc:  # noqa: BLE001
                self.fail("非预期异常：%s: %s" % (type(exc).__name__, exc))
        for argv in captured:
            self.assertTrue(str(argv[-1]).startswith(tmpdir),
                            "输出路径没走 tmp relay 目录：%s" % (argv[-1],))
        self.assertEqual(self._legacy_relay_files(), residue_legacy,
                         "用例污染了 proxy/state/relay 目录")
        return captured

    async def test_unresolved_drpy_never_reaches_ffmpeg(self):
        target = {
            "url": "https://search.youku.com/api/search?appScene=show_episode",
            "line": "drpy-sub-x::🦐优酷", "index": 0, "headers": {},
            "xsrc": True, "drpy": True, "online_guid": "og-dp",
            "media_guid": "mg-dp", "play_from": "drpy-sub-x:正片",
        }
        exec_mock = AsyncMock(side_effect=AssertionError("ffmpeg must not spawn"))
        with patch.object(appmod, "_resolve_if_needed",
                          AsyncMock(return_value=dict(target, drpy_unsupported=True))), \
                patch.object(appmod.asyncio, "create_subprocess_exec", exec_mock):
            with self.assertRaises(appmod._RelayManualPending) as ctx:
                await appmod._ensure_relay_job(dict(target), _request())
        self.assertEqual(ctx.exception.kind, "drpy")
        self.assertEqual(ctx.exception.state, "unsupported")
        exec_mock.assert_not_awaited()

    @staticmethod
    def _legacy_relay_files() -> int:
        d = _ROOT / "proxy" / "state" / "relay"
        try:
            return len([p for p in d.iterdir() if p.is_file()])
        except OSError:
            return 0

    @unittest.skipUnless(_HAS_PANSOU_MANUAL, "PanSou 手动线路仅完整构建")
    def test_need_login_retries_only_once_after_scan(self):
        """扫码成功后只允许触发一次重搜：连续两次 kick 不得产生两轮 503。

        契约：`need_login` 由 kick 现成逻辑处理（登录态变已登录 → pop 状态 → 再
        trigger）。若状态没被弹出，每次拉占位都会再 trigger 一次，用户扫码回来会
        看到第二轮 503 pending。
        """
        mg = "mg-needlogin-kick"
        appmod._PANSOU_MAN_STATE[mg] = "need_login"
        appmod._PANSOU_MAN_META[mg] = ("一道划痕，满城风雨", 0)
        appmod._PANSOU_MAN_LOGIN[mg] = "quark"
        calls = []

        def _fake_trigger(*a, **kw):
            # 记录"重搜开始时"的状态：正确实现必须先 pop need_login 再 trigger，
            # 否则扫码回来仍是 need_login，下一次拉占位会再进一次重搜。
            calls.append((appmod._PANSOU_MAN_STATE.get(mg),
                          appmod._PANSOU_MAN_LOGIN.get(mg)))
            appmod._PANSOU_MAN_STATE[mg] = "pending"

        try:
            with patch.dict(appmod._PAN_MODS, {"quark": object()}, clear=False), \
                    patch.object(appmod, "_pan_module_logged_in", return_value=True), \
                    patch.object(appmod, "_pansou_manual_trigger", _fake_trigger):
                appmod._pansou_manual_kick(mg)
                appmod._pansou_manual_kick(mg)
            self.assertEqual(len(calls), 1,
                             f"扫码成功只许触发一次重搜，实际 {len(calls)} 次（会看到两轮 503）")
            self.assertIn(calls[0][0], (None, ""),
                          "重搜前必须先清掉 need_login 状态，实际 %r" % (calls[0],))
            self.assertIsNone(calls[0][1],
                              "重搜前必须清掉登录盘标记，实际 %r" % (calls[0],))
        finally:
            for d in (appmod._PANSOU_MAN_STATE, appmod._PANSOU_MAN_META,
                      appmod._PANSOU_MAN_LOGIN):
                d.pop(mg, None)

    @unittest.skipUnless(_HAS_PANSOU_MANUAL, "PanSou 手动线路仅完整构建")
    def test_dead_cooldown_expires_and_kicks_again(self):
        """dead 的 60s 冷却必须真的会过期：过期后 kick 要重新发起搜索。

        反向风险（架构提）：arm 改成不碰 dead 之后，若重搜不刷新 `TS`，`now-ts`
        永远 >= 窗口 → 冷却退化成"每次拉占位都重搜"；若 `TS` 被错误地在每次 kick
        里刷新，又会退化成"永久冷却"。这里只钉住"过期即重搜 / 未过期不重搜"。
        """
        mg = "mg-dead-cool"
        appmod._PANSOU_MAN_STATE[mg] = "dead"
        appmod._PANSOU_MAN_META[mg] = ("一道划痕，满城风雨", 0)
        calls = []
        fake = lambda *a, **kw: calls.append(a)  # noqa: E731
        try:
            with patch.object(appmod, "_pansou_manual_trigger", fake):
                appmod._PANSOU_MAN_TS[mg] = time.time() - 5
                appmod._pansou_manual_kick(mg)
                self.assertEqual(calls, [], "冷却窗口内不得重搜（否则每次拉占位都重来）")
                appmod._PANSOU_MAN_TS[mg] = time.time() - 61
                appmod._pansou_manual_kick(mg)
                self.assertEqual(len(calls), 1,
                                 f"冷却过期后必须重搜一次，实际 calls={len(calls)}")
        finally:
            for d in (appmod._PANSOU_MAN_STATE, appmod._PANSOU_MAN_TS,
                      appmod._PANSOU_MAN_META):
                d.pop(mg, None)

    async def test_failed_bound_job_is_not_reused_for_same_url_identity(self):
        """绑定过的 job 进入 error 后，同一 URL 必须重新 spawn，不得复用坏 job。

        反向风险（架构提）：play 侧提前 return 命中 job 时若不看 `error`，一次 ffmpeg
        失败会让同一 URL 永久 502，用户连重试都没有；同时旧绑定必须已被清掉。
        """
        mg, line = "mg-bound-err", "builtin-pansou::PanSou网盘高清"
        identity = appmod._relay_url_identity(mg, line, 0, 0, None)
        target = {"url": "https://cdn.test/bad.m3u8", "online_guid": mg,
                  "line": line, "index": 0, "duration": 0}
        key = appmod._relay_key(dict(target, _relay_start=0))
        job = {"generation": "g-err", "key": key, "start": 0, "active": 0,
               "ts": time.time(), "delivered": 0, "has_media": None, "error": "boom",
               "proc": _Proc(returncode=1), "path": "/tmp/missing-g-err.mkv"}
        appmod._RELAY_JOBS[key] = job
        appmod._RELAY_JOB_IDENTITY[identity] = key
        spawned = []

        async def _fake_exec(*args, **kwargs):
            spawned.append(args)
            raise _Captured("respawn attempted")

        try:
            with patch.object(appmod.asyncio, "create_subprocess_exec", _fake_exec):
                try:
                    await appmod._ensure_relay_job(
                        dict(target, _relay_start=0, _relay_gid=identity))
                except (_Captured, appmod._RelayManualPending):
                    pass
            self.assertTrue(spawned,
                            "绑定的 job 已 error，必须重新 spawn（否则该 URL 永久 502）")
        finally:
            appmod._RELAY_JOBS.pop(key, None)
            appmod._RELAY_JOB_IDENTITY.pop(identity, None)

    @unittest.skipUnless(_HAS_PANSOU_MANUAL, "PanSou 手动线路仅完整构建")
    def test_arm_does_not_reset_dead_state(self):
        """菜单预取 main 会调 `_pansou_manual_arm`；它**不得**把 dead 冲成 armed。

        事故形态：dead 后 `_PANSOU_MAN_TS` 被 arm 刷新成 now → kick 的 60s 冷却
        失效 → 每次进线路都重搜一次、再报一次 503，用户永远等不到确定答案。
        """
        mg = "mg-arm-dead"
        t0 = time.time() - 5
        appmod._PANSOU_MAN_STATE[mg] = "dead"
        appmod._PANSOU_MAN_TS[mg] = t0
        appmod._PANSOU_MAN_ERR[mg] = "PanSou 未找到可原画播放的网盘分享"
        try:
            appmod._pansou_manual_arm(mg, "一道划痕，满城风雨", 0)
            self.assertEqual(appmod._PANSOU_MAN_STATE.get(mg), "dead",
                             "arm 不得把 dead 改成 armed（否则冷却窗口失效、重复搜索）")
            self.assertEqual(appmod._PANSOU_MAN_TS.get(mg), t0,
                             "arm 不得刷新 dead 的时间戳（冷却基准不能被重置）")
        finally:
            for d in (appmod._PANSOU_MAN_STATE, appmod._PANSOU_MAN_TS,
                      appmod._PANSOU_MAN_ERR):
                d.pop(mg, None)

    @unittest.skipUnless(_HAS_PANSOU_MANUAL, "PanSou 手动线路仅完整构建")
    def test_arm_does_not_reset_need_login_state(self):
        mg = "mg-arm-needlogin"
        t0 = time.time() - 5
        appmod._PANSOU_MAN_STATE[mg] = "need_login"
        appmod._PANSOU_MAN_TS[mg] = t0
        try:
            appmod._pansou_manual_arm(mg, "x", 0)
            self.assertEqual(appmod._PANSOU_MAN_STATE.get(mg), "need_login",
                             "need_login 的扫码重试由 kick 现成逻辑负责，不靠 arm 重置")
            self.assertEqual(appmod._PANSOU_MAN_TS.get(mg), t0)
        finally:
            for d in (appmod._PANSOU_MAN_STATE, appmod._PANSOU_MAN_TS):
                d.pop(mg, None)

    async def test_pansou_sentinel_never_reaches_ffmpeg_argv(self):
        captured = await self._capture_argv(self._pansou_target())
        for argv in captured:
            for arg in argv:
                for sentinel in SENTINELS:
                    self.assertNotIn(sentinel, arg, "哨兵进了 ffmpeg argv：%r" % (argv,))

    async def test_xiaoya_sentinel_never_reaches_ffmpeg_argv(self):
        captured = await self._capture_argv(self._xiaoya_target())
        for argv in captured:
            for arg in argv:
                for sentinel in SENTINELS:
                    self.assertNotIn(sentinel, arg, "哨兵进了 ffmpeg argv：%r" % (argv,))

    async def test_unresolved_target_does_not_spawn(self):
        """解析未完成时不允许 spawn —— 用"捕获到任何 argv"作为失败信号。"""
        captured = await self._capture_argv(self._pansou_target())
        self.assertEqual(captured, [], "解析未完成却 spawn 了 ffmpeg：%r" % (captured,))

    def test_pending_headers_contract_values(self):
        """三件套的默认值必须由产品常量给出，不依赖调用方 payload。"""
        headers = appmod._relay_pending_headers()
        self.assertEqual(headers.get("Retry-After"), "2")
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        self.assertEqual(headers.get("X-Fnmedia-Relay-Pending"), "1")

    def test_pending_maps_to_503_with_headers(self):
        pend = appmod._RelayManualPending("pansou", "pending",
                                          {"status": 503, "retry_after": "2"})
        resp = appmod._relay_manual_pending_response(pend, "线", 0)
        self.assertEqual(resp.status_code, 503, "pending 必须是 503")
        self.assertEqual(resp.headers.get("Retry-After"), "2")
        self.assertEqual(resp.headers.get("Cache-Control"), "no-store")
        self.assertEqual(resp.headers.get("X-Fnmedia-Relay-Pending"), "1")

    def test_source_empty_maps_to_404_with_reason(self):
        pend = appmod._RelayManualPending("pansou", "pansou_dead", {"status": 404})
        resp = appmod._relay_manual_pending_response(pend, "线", 0)
        self.assertEqual(resp.status_code, 404)
        reason = str(pend.state or "")
        self.assertTrue(reason, "解析明确失败必须带 reason")
        for sentinel in SENTINELS:
            self.assertNotIn(sentinel, reason, "reason 不得回显哨兵")

    async def test_wait_is_bounded_and_leaves_no_residue(self):
        """走真实路由解析入口：预算用尽必须抛 pending(503)，且零泄漏。"""
        reserved_before = dict(appmod._RELAY_RESERVED_GENERATION)
        jobs_before = dict(appmod._RELAY_JOBS)
        target = dict(self._pansou_target())
        started = time.monotonic()
        with patch.object(appmod, "_relay_input_wait", return_value=0.2), \
                patch.object(appmod, "_pansou_manual_state", return_value="pending"):
            with self.assertRaises(appmod._RelayManualPending) as ctx:
                await appmod._relay_resolve_manual("mg-x", target)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 2.0, "等待必须有界（FNM_RELAY_INPUT_WAIT）")
        self.assertEqual(int((ctx.exception.payload or {}).get("status") or 0), 503)
        self.assertEqual(dict(appmod._RELAY_RESERVED_GENERATION), reserved_before,
                         "503 之后不得留下预留代际")
        self.assertEqual(dict(appmod._RELAY_JOBS), jobs_before, "503 之后不得留下 job")

    async def test_route_pending_manual_returns_503_with_headers(self):
        """路由级：占位线路 pending 必须由 ios_relay 映射成 503，不 spawn。"""
        target = dict(self._pansou_target())
        with patch.object(appmod, "_pick_episode", return_value=target), \
                patch.object(appmod, "_relay_input_wait", return_value=0.0), \
                patch.object(appmod, "_pansou_manual_state", return_value="pending"), \
                patch.object(appmod, "_ensure_relay_job",
                             AsyncMock(side_effect=AssertionError("pending 不得进入 spawn 流程"))), \
                patch.object(appmod.asyncio, "create_subprocess_exec",
                             AsyncMock(side_effect=AssertionError("should not spawn"))):
            resp = await appmod.ios_relay("mg-x", _request())
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.headers.get("Retry-After"), "2")
        self.assertEqual(resp.headers.get("X-Fnmedia-Relay-Pending"), "1")

    async def test_route_xiaoya_manual_returns_404_with_reason(self):
        """路由级：小雅占位线无集号数据 → 404 + reason，且 body 不含哨兵。"""
        target = dict(self._xiaoya_target())
        with patch.object(appmod, "_pick_episode", return_value=target), \
                patch.object(appmod, "_xiaoya_prepare",
                             AsyncMock(return_value=(dict(target), {}, {"mode": "video"}))), \
                patch.object(appmod, "_ensure_relay_job",
                             AsyncMock(side_effect=AssertionError("404 后不得进入 spawn"))), \
                patch.object(appmod.asyncio, "create_subprocess_exec",
                             AsyncMock(side_effect=AssertionError("should not spawn"))):
            resp = await appmod.ios_relay("mg-y", _request())
        self.assertEqual(resp.status_code, 404)
        body = bytes(resp.body).decode("utf-8", "replace")
        self.assertIn("invalid_file_or_episode", body)
        for sentinel in SENTINELS:
            self.assertNotIn(sentinel, body)

    def test_relay_input_args_headers_reach_argv(self):
        target = {
            "url": "https://example.invalid/v.m3u8", "headers": {
                "User-Agent": "UA-X", "Cookie": "a=1",
                "Referer": "https://r.invalid/",
            }, "_relay_full_headers": True,
        }
        argv = appmod._relay_input_args(target)
        joined = " ".join(argv)
        self.assertIn("-user_agent", argv)
        self.assertIn("UA-X", joined)
        self.assertIn("-headers", argv)
        self.assertIn("Cookie: a=1", joined)
        self.assertIn("Referer: https://r.invalid/", joined)

    def test_xiaoya_ffmpeg_args_are_passed_through(self):
        target = self._xiaoya_target()
        argv = appmod._relay_input_args(target)
        self.assertEqual(argv, target["_xiaoya_ffmpeg_args"])
        self.assertIn("-user_agent", argv)
        self.assertIn("-headers", argv)

    def test_xiaoya_args_with_input_marker_aborts(self):
        """args 出现 `-i`（或哨兵）必须显式中止，不得静默清洗留悬空 `-i`。"""
        target = self._xiaoya_target()
        target["_xiaoya_ffmpeg_args"] = [
            "-headers", "X: 1\r\n", "-i", "http://real.invalid/x.mkv"]
        with self.assertRaises(appmod._RelayManualPending):
            appmod._relay_input_args(target)

    def test_header_value_with_sentinel_aborts(self):
        """普通 CMS 路径：头值里混进哨兵同样是契约破坏，必须显式中止。"""
        target = {"url": "https://example.invalid/v.m3u8",
                  "headers": {"X-Bad": "pansou://manual"}}
        with self.assertRaises(appmod._RelayManualPending):
            appmod._relay_input_args(target)

    def test_xiaoya_args_with_sentinel_aborts(self):
        target = self._xiaoya_target()
        target["_xiaoya_ffmpeg_args"] = [
            "-headers", "X: 1\r\n", "-i", "xiaoya://manual"]
        with self.assertRaises(appmod._RelayManualPending):
            appmod._relay_input_args(target)


if __name__ == "__main__":
    unittest.main()
