"""iOS 下一集预加载（#143 后续，默认关闭）：开关、边界与触发时机回归。"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from starlette.requests import Request

ROOT = Path(os.environ.get("FNM_REPO_ROOT") or Path(__file__).resolve().parents[1])
for p in (ROOT / "proxy", ROOT / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import app as appmod  # noqa: E402
import config as configmod  # noqa: E402

LINE = "lzi::lzm3u8"
IOS_UA = "1.13.0 (com.trim.media.ios; build:1130000; iOS 27.2) Flutter/3.11.5"


class _Proc:
    def __init__(self, returncode=None):
        self.returncode = returncode

    def kill(self):
        self.returncode = -9


def _request(ua: str = IOS_UA, query: bytes = b"", range_header: str = "") -> Request:
    headers = [(b"user-agent", ua.encode())]
    if range_header:
        headers.append((b"range", range_header.encode()))
    return Request({"type": "http", "method": "GET",
                    "path": "/v/media/online/mg/relay",
                    "query_string": query, "headers": headers})


def _target(line: str = LINE, index: int = 0) -> dict:
    return {"url": f"https://cdn.test/ep{index}.m3u8", "headers": {},
            "line": line, "index": index, "online_guid": "og1",
            "m3u8": True, "_fixed_line": True}


def _cand(line: str = LINE, index: int = 1) -> dict:
    return {"url": f"https://cdn.test/ep{index}.m3u8", "headers": {},
            "line": line, "index": index, "online_guid": "og1",
            "m3u8": True, "kind": "episode"}


class IosNextPreloadTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._old_state = dict(appmod._IOS_NEXT_PREFETCH_STATE)
        self._old_last = dict(appmod._IOS_NEXT_PREFETCH_LAST)
        appmod._IOS_NEXT_PREFETCH_STATE.update(
            {"task": None, "current": "", "active": False})
        appmod._IOS_NEXT_PREFETCH_LAST.clear()
        self.tmp = tempfile.TemporaryDirectory(prefix="fnmedia-ios-next-")
        self.addCleanup(self.tmp.cleanup)
        self.dir_patch = patch.object(appmod, "_RELAY_DIR", self.tmp.name)
        self.dir_patch.start()
        self.addCleanup(self.dir_patch.stop)
        self.probe_patch = patch.object(appmod, "_relay_probe_meta",
                                       new=AsyncMock())
        self.probe_patch.start()
        self.addCleanup(self.probe_patch.stop)
        self.saved_jobs = dict(appmod._RELAY_JOBS)
        appmod._RELAY_JOBS.clear()
        self.addCleanup(self._restore_globals)

    def _restore_globals(self):
        appmod._RELAY_JOBS.clear()
        appmod._RELAY_JOBS.update(self.saved_jobs)
        appmod._IOS_NEXT_PREFETCH_STATE.clear()
        appmod._IOS_NEXT_PREFETCH_STATE.update(self._old_state)
        appmod._IOS_NEXT_PREFETCH_LAST.clear()
        appmod._IOS_NEXT_PREFETCH_LAST.update(self._old_last)

    async def _run_task(self, job: dict, *, cfg: bool = True, cand=None,
                        ensure=None, wrapper=None, duration=None):
        cand = cand if cand is not None else _cand()
        ensure = ensure or AsyncMock(return_value={"key": "next"})
        wrapper = wrapper or (lambda t: ("HLS", True))
        with patch.object(appmod, "_IOS_NEXT_PRELOAD_DELAY", 0.0), \
                patch.object(appmod, "_IOS_NEXT_PRELOAD_STABLE_WAIT", 0.2), \
                patch.object(appmod, "_IOS_NEXT_PRELOAD_POLL", 0.01), \
                patch.object(appmod.config, "peek",
                             return_value={"ios_next_preload_enabled": cfg}), \
                patch.object(appmod, "_next_episode_cand",
                             return_value=cand), \
                patch.object(appmod, "_apply_hongguo_wrapper",
                             new=AsyncMock()), \
                patch.object(appmod, "_guess_wrapper", side_effect=wrapper), \
                patch.object(appmod, "_ensure_relay_job", new=ensure):
            await appmod._ios_next_preload_task(
                _target(), _request(), job, "cur")
        return ensure

    async def test_default_off_and_config_toggle_roundtrip(self):
        self.assertIs(configmod.DEFAULTS["ios_next_preload_enabled"], False)
        ui = (ROOT / "proxy" / "admin_ui.py").read_text(encoding="utf-8")
        for needle in ("iosNextPreload", "ios_next_preload_enabled",
                       "iOS 下一集预加载"):
            self.assertIn(needle, ui)

        class _Post:
            async def json(self):
                return {"ios_next_preload_enabled": True}

        with patch.object(appmod.config, "save") as save:
            response = await appmod.ext_set_config(_Post())
        self.assertEqual(response["code"], 0)
        save.assert_called_once()
        self.assertIs(save.call_args.args[0]["ios_next_preload_enabled"], True)

    async def test_next_episode_cand_falls_back_to_brief_lines_same_line(self):
        brief = {"guid": "og1", "title": "剧", "type": "TV",
                 "lines": {LINE: [{"url": "https://cdn.test/e0.m3u8"},
                                  {"url": "https://cdn.test/e1.m3u8",
                                   "headers": {"Referer": "x"}}]}}
        with patch.object(appmod.store, "get_title_by_guid", return_value=None), \
                patch.object(appmod, "_play_brief", return_value=brief), \
                patch.object(appmod.store, "resolve_episode", return_value=None), \
                patch.object(appmod.inj, "is_tv", return_value=True):
            cand = appmod._next_episode_cand(
                {"online_guid": "og1", "line": LINE, "index": 0,
                 "headers": {}})
        self.assertIsNotNone(cand)
        self.assertEqual(cand["line"], LINE)
        self.assertEqual(cand["index"], 1)
        self.assertEqual(cand["url"], "https://cdn.test/e1.m3u8")
        self.assertEqual(cand["headers"], {"Referer": "x"})

    async def test_schedule_requires_switch_ios_and_is_single_flight(self):
        target = _target()
        job = {"key": "cur", "start": 0, "proc": _Proc(0), "duration": 65}
        started = []
        req = _request()
        with patch.object(appmod.config, "peek",
                          return_value={"ios_next_preload_enabled": False}), \
                patch.object(appmod, "_bg_task",
                             side_effect=lambda c: started.append(c)):
            appmod._ios_maybe_schedule_next_preload(target, req, job)
        self.assertEqual(started, [])

        with patch.object(appmod.config, "peek",
                          return_value={"ios_next_preload_enabled": True}), \
                patch.object(appmod, "_bg_task",
                             side_effect=lambda c: started.append(c)):
            appmod._ios_maybe_schedule_next_preload(target, req, job)
            appmod._ios_maybe_schedule_next_preload(target, req, job)
            appmod._ios_maybe_schedule_next_preload(
                target, _request(ua="TVBox/1.0"), job)
            appmod._ios_maybe_schedule_next_preload(
                target, req, dict(job, error="remux_failed"))
        self.assertEqual(len(started), 1)
        for coro in started:
            coro.close()

    async def test_task_preloads_next_same_line_after_current_finishes(self):
        job = {"key": "cur", "proc": _Proc(0), "duration": 65}
        appmod._RELAY_JOBS["cur"] = job
        with patch.object(appmod, "_IOS_NEXT_PRELOAD_DELAY", 0.0), \
                patch.object(appmod, "_IOS_NEXT_PRELOAD_STABLE_WAIT", 0.2), \
                patch.object(appmod.config, "peek",
                             return_value={"ios_next_preload_enabled": True}), \
                patch.object(appmod, "_next_episode_cand", return_value=_cand()), \
                patch.object(appmod, "_apply_hongguo_wrapper", new=AsyncMock()), \
                patch.object(appmod, "_guess_wrapper", return_value=("HLS", True)), \
                patch.object(appmod, "_ensure_relay_job",
                             new=AsyncMock(return_value={"key": "next"})) as ensure:
            await appmod._ios_next_preload_task(
                _target(), _request(query=b"line=lzi%3A%3Alzm3u8&index=0&start=1326"),
                job, "cur")
        ensure.assert_awaited_once()
        arg = ensure.await_args.args[0]
        self.assertEqual(arg["line"], LINE)
        self.assertEqual(arg["index"], 1)
        self.assertEqual(arg["online_guid"], "og1")
        self.assertEqual(arg["_relay_start"], 0)
        req = ensure.await_args.args[1]
        self.assertEqual(req.query_params.get("start"), "0")
        self.assertEqual(req.query_params.get("index"), "1")

    async def test_task_skips_short_or_failed_or_unstable_current(self):
        cand = _cand()
        for job in ({"key": "cur", "proc": _Proc(0), "duration": 60},
                    {"key": "cur", "proc": _Proc(1), "duration": 65},
                    {"key": "cur", "proc": _Proc(None), "duration": 65}):
            appmod._RELAY_JOBS["cur"] = job
            ensure = await self._run_task(job, cand=cand)
            ensure.assert_not_awaited()

    async def test_task_skips_disabled_or_non_hls_or_cross_line(self):
        job = {"key": "cur", "proc": _Proc(0), "duration": 65}
        appmod._RELAY_JOBS["cur"] = job
        ensure = await self._run_task(job, cfg=False)
        ensure.assert_not_awaited()
        appmod._RELAY_JOBS["cur"] = job
        ensure = await self._run_task(
            job, wrapper=lambda t: ("MP4", False))
        ensure.assert_not_awaited()
        appmod._RELAY_JOBS["cur"] = job
        ensure = await self._run_task(job, cand=_cand(line="other::line"))
        ensure.assert_not_awaited()
        appmod._RELAY_JOBS["cur"] = job
        ensure = await self._run_task(job, cand=_cand(index=2))
        ensure.assert_not_awaited()

    async def test_task_failure_is_silent_and_releases_active_flag(self):
        job = {"key": "cur", "proc": _Proc(0), "duration": 65}
        appmod._RELAY_JOBS["cur"] = job
        ensure = await self._run_task(
            job, ensure=AsyncMock(side_effect=RuntimeError("source down")))
        ensure.assert_awaited_once()
        self.assertFalse(appmod._IOS_NEXT_PREFETCH_STATE["active"])

    async def test_relay_range_triggers_preload_but_probe_does_not(self):
        path = os.path.join(self.tmp.name, "cur.mkv")
        Path(path).write_bytes(b"x" * 200)
        job = {"proc": _Proc(0), "path": path, "ts": time.time(),
               "duration": 65, "size_est": 200, "active": 0, "cues": [(0, 0)]}
        target = _target()
        for rng, expected in (("bytes=0-99", 1), ("bytes=0-1", 0)):
            with patch.object(appmod, "_pick_episode", return_value=target), \
                    patch.object(appmod, "_ensure_relay_job",
                                 new=AsyncMock(return_value=job)), \
                    patch.object(appmod, "_ios_maybe_schedule_next_preload") as sched:
                response = await appmod.ios_relay(
                    "mg", _request(range_header=rng))
                self.assertEqual(response.status_code, 206)
                self.assertEqual(sched.call_count, expected, rng)
                if response.body:
                    response.body = b""


if __name__ == "__main__":
    unittest.main()
