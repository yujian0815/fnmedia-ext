"""红果 iOS relay 路径必须带 mode=hls，避免 no-mode 整集下载超时（#143）。"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from starlette.requests import Request

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import app as appmod  # noqa: E402
from store import ep_media_guid, episode_guid  # noqa: E402


HG_LINE = "custom_0a98083b36::红果短剧(Web容器)"
HG_URL = "http://127.0.0.1:18821/s/hongguo_web/play/7716027118269778969/1.m3u8"
IOS_UA = b"1.13.0 (com.trim.media.ios; build:113)"


class _Proc:
    def __init__(self):
        self.returncode = None
        self.killed = False

    def kill(self):
        self.killed = True
        self.returncode = -9


def _ios_get_request() -> Request:
    return Request({"type": "http", "method": "GET",
                    "path": "/v/media/online/mg/relay", "query_string": b"",
                    "headers": [(b"user-agent", IOS_UA)]})


def _ios_stream_request(mg: str) -> Request:
    payload = json.dumps({"media_guid": mg}).encode()

    async def receive():
        return {"type": "http.request", "body": payload, "more_body": False}

    return Request({"type": "http", "method": "POST", "path": "/v/api/v1/stream",
                    "query_string": b"",
                    "headers": [(b"user-agent", IOS_UA)]}, receive)


def _hg_target() -> dict:
    return {"url": HG_URL, "headers": {}, "line": HG_LINE, "index": 0,
            "online_guid": "og", "m3u8": True, "_fixed_line": True}


def _brief() -> dict:
    return {"guid": "og", "title": "红果测试剧", "type_name": "电视剧",
            "lines": {HG_LINE: [{"title": "第1集", "url": HG_URL}]}}


class HongguoIosRelayTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="fnmedia-hg-relay-test-")
        self.addCleanup(self.tmp.cleanup)
        self.dir_patch = patch.object(appmod, "_RELAY_DIR", self.tmp.name)
        self.dir_patch.start()
        self.addCleanup(self.dir_patch.stop)
        self.probe_patch = patch.object(appmod, "_relay_probe_meta",
                                        new=AsyncMock())
        self.probe_patch.start()
        self.addCleanup(self.probe_patch.stop)
        appmod._RELAY_JOBS.clear()
        self.addCleanup(appmod._RELAY_JOBS.clear)
        appmod._RELAY_RESUME_FALLBACK.clear()
        self.addCleanup(appmod._RELAY_RESUME_FALLBACK.clear)
        appmod._RELAY_REUSE_ALIAS.clear()
        self.addCleanup(appmod._RELAY_REUSE_ALIAS.clear)
        appmod._RELAY_RESERVED_GENERATION.clear()
        self.addCleanup(appmod._RELAY_RESERVED_GENERATION.clear)
        appmod._RELAY_PUBLISHED_TOTAL.clear()
        self.addCleanup(appmod._RELAY_PUBLISHED_TOTAL.clear)
        appmod._RELAY_PLAY_CONTEXT.clear()
        self.addCleanup(appmod._RELAY_PLAY_CONTEXT.clear)
        if hasattr(appmod, "_RELAY_LOCK"):
            appmod._RELAY_LOCK = asyncio.Lock()

    async def asyncTearDown(self):
        tasks = [j.get("index_task") for j in appmod._RELAY_JOBS.values()
                 if j.get("index_task") is not None]
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def test_ensure_relay_job_requests_hongguo_hls_mode(self):
        target = _hg_target()
        calls = []

        async def spawn(*args, **kwargs):
            calls.append(args)
            return _Proc()

        with patch.object(appmod, "_hongguo_hls_mode", return_value=True), \
                patch.object(appmod.asyncio, "create_subprocess_exec", new=spawn):
            job = await appmod._ensure_relay_job(target, _ios_get_request())
        self.assertTrue(target.get("_hongguo_mode_hls"))
        self.assertFalse(target.get("_direct_mp4"))
        self.assertIn("mode=hls", target["url"])
        self.assertTrue(job.get("path"))
        self.assertEqual(len(calls), 1)
        args = calls[0]
        input_url = args[args.index("-i") + 1]
        self.assertIn("mode=hls", input_url)
        self.assertNotIn(HG_URL + " ", " ".join(args))

    async def test_ensure_relay_job_without_request_still_forces_hls(self):
        target = _hg_target()
        calls = []

        async def spawn(*args, **kwargs):
            calls.append(args)
            return _Proc()

        with patch.object(appmod.asyncio, "create_subprocess_exec", new=spawn):
            await appmod._ensure_relay_job(target, None)
        self.assertIn("mode=hls", target["url"])
        self.assertFalse(target.get("_direct_mp4"))
        args = calls[0]
        self.assertIn("mode=hls", args[args.index("-i") + 1])

    async def test_stream_post_wraps_before_ios_relay_spawn(self):
        target = _hg_target()
        target["direct"] = True
        brief = _brief()
        eg = episode_guid("og", "", 0)
        mg = ep_media_guid(eg, HG_LINE)
        sl = {"files": [{"guid": "f", "name": "第1集", "size": 1024}],
              "video_streams": [{"guid": "v", "media_guid": "f",
                                 "resolution_type": "原画", "bps": 0}],
              "audio_streams": []}
        spawned = []

        def fake_spawn(tgt, req):
            spawned.append((str(tgt.get("url") or ""),
                            bool(tgt.get("_hongguo_mode_hls")),
                            tgt.get("_direct_mp4")))

        with patch.object(appmod, "_xlib_on", return_value=False, create=True), \
                patch.object(appmod, "_fixed_media_target", return_value=None), \
                patch.object(appmod.store, "resolve_media_guid", return_value=target), \
                patch.object(appmod.store, "get_title_by_guid", return_value=brief), \
                patch.object(appmod, "_play_brief", return_value=brief), \
                patch.object(appmod, "_qualities", return_value=[]), \
                patch.object(appmod, "_ios_stream_playlist_meta",
                             new=AsyncMock(return_value={})), \
                patch.object(appmod.inj, "stream_list", return_value=sl), \
                patch.object(appmod, "_hongguo_hls_mode", return_value=True), \
                patch.object(appmod, "_apply_ios_relay_metadata") as relay_meta, \
                patch.object(appmod, "_relay_spawn_background", side_effect=fake_spawn) as spawn, \
                patch.object(appmod, "_stream_play_link", return_value="/relay/test"), \
                patch.object(appmod, "_schedule_next_episode_prewarm"):
            response = await appmod.stream_post(_ios_stream_request(mg))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(spawned), 1, "iOS 红果默认走 relay，必须触发后台预热")
        url, hls_mode, direct = spawned[0]
        self.assertIn("mode=hls", url)
        self.assertTrue(hls_mode)
        self.assertFalse(direct)
        relay_meta.assert_called_once()
        spawn.assert_called_once()
        data = json.loads(response.body)["data"]
        self.assertEqual(data["play_link"], "/relay/test")

    async def test_stream_post_leaves_non_hongguo_url_untouched(self):
        target = {"url": "https://cdn.test/normal.m3u8", "headers": {},
                  "line": "lzi::lzm3u8", "index": 0, "online_guid": "og",
                  "m3u8": True, "_fixed_line": True}
        brief = {"guid": "og", "title": "普通剧", "type_name": "电视剧",
                 "lines": {"lzi::lzm3u8": [{"title": "第1集",
                                             "url": "https://cdn.test/normal.m3u8"}]}}
        eg = episode_guid("og", "", 0)
        mg = ep_media_guid(eg, "lzi::lzm3u8")
        sl = {"files": [{"guid": "f", "name": "第1集", "size": 1024}],
              "video_streams": [{"guid": "v", "media_guid": "f",
                                 "resolution_type": "原画", "bps": 0}],
              "audio_streams": []}
        spawned = []

        def fake_spawn(tgt, req):
            spawned.append(dict(tgt))

        with patch.object(appmod, "_xlib_on", return_value=False, create=True), \
                patch.object(appmod, "_fixed_media_target", return_value=None), \
                patch.object(appmod.store, "resolve_media_guid", return_value=target), \
                patch.object(appmod.store, "get_title_by_guid", return_value=brief), \
                patch.object(appmod, "_play_brief", return_value=brief), \
                patch.object(appmod, "_qualities", return_value=[]), \
                patch.object(appmod, "_ios_stream_playlist_meta",
                             new=AsyncMock(return_value={})), \
                patch.object(appmod.inj, "stream_list", return_value=sl), \
                patch.object(appmod, "_apply_ios_relay_metadata"), \
                patch.object(appmod, "_relay_spawn_background", side_effect=fake_spawn), \
                patch.object(appmod, "_stream_play_link", return_value="/relay/test"), \
                patch.object(appmod, "_schedule_next_episode_prewarm"):
            response = await appmod.stream_post(_ios_stream_request(mg))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(spawned), 1)
        self.assertNotIn("mode=hls", spawned[0]["url"])
        self.assertNotIn("_hongguo_mode_hls", spawned[0])
        self.assertNotIn("_direct_mp4", spawned[0])

    async def test_stream_post_waits_for_real_metadata_before_responding(self):
        # #143 新版 iOS App：stream 首次不能再返回 5400s/2.7GB 猜测值，
        # 必须等刚启动的 relay 拿到真实时长/大小，与随后 206 Content-Range 一致。
        target = _hg_target()
        target["direct"] = True
        brief = _brief()
        eg = episode_guid("og", "", 0)
        mg = ep_media_guid(eg, HG_LINE)
        sl = {"files": [{"guid": "f", "name": "第1集", "size": 0}],
              "video_streams": [{"guid": "v", "media_guid": "f",
                                 "resolution_type": "原画", "bps": 0}],
              "audio_streams": []}

        async def create_job(tgt):
            await asyncio.sleep(0.08)
            key = appmod._relay_key(dict(tgt, _relay_start=0))
            appmod._RELAY_JOBS[key] = {
                "key": key, "start": 0, "duration": 98,
                "duration_source": "ffprobe", "size_est": 49_000_000,
                "zero_based": False, "proc": None, "index_task": None}

        def fake_spawn(tgt, req):
            return asyncio.create_task(create_job(tgt))

        with patch.object(appmod, "_xlib_on", return_value=False, create=True), \
                patch.object(appmod, "_fixed_media_target", return_value=None), \
                patch.object(appmod.store, "resolve_media_guid", return_value=target), \
                patch.object(appmod.store, "get_title_by_guid", return_value=brief), \
                patch.object(appmod, "_play_brief", return_value=brief), \
                patch.object(appmod, "_ios_resume_seconds", return_value=0), \
                patch.object(appmod, "_qualities", return_value=[]), \
                patch.object(appmod, "_ios_stream_playlist_meta",
                             new=AsyncMock(return_value={})), \
                patch.object(appmod.inj, "stream_list", return_value=sl), \
                patch.object(appmod, "_hongguo_hls_mode", return_value=True), \
                patch.object(appmod, "_relay_spawn_background", side_effect=fake_spawn), \
                patch.object(appmod, "_stream_play_link", return_value="/relay/test"), \
                patch.object(appmod, "_schedule_next_episode_prewarm"):
            response = await appmod.stream_post(_ios_stream_request(mg))
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.body)["data"]
        self.assertEqual(data["video_stream"]["duration"], 98)
        self.assertEqual(data["file_stream"]["size"], 49_000_000)

    async def test_cold_probe_and_first_range_use_extended_hongguo_wait(self):
        """#143：低配 NAS 红果冷启动首片慢，首包不能按普通线路 10/12s 提前 503。"""
        target = _hg_target()
        key = appmod._relay_key(dict(target, _relay_start=0))
        fd, path = tempfile.mkstemp(prefix="hg-cold-", suffix=".mkv", dir=self.tmp.name)
        os.close(fd)
        pending = asyncio.create_task(asyncio.sleep(60))
        self.addCleanup(pending.cancel)
        for range_header in ("bytes=0-", "bytes=0-65535"):
            job = {"proc": _Proc(), "path": path, "ts": time.time(), "duration": 0,
                   "size_est": 0, "active": 0, "key": key, "start": 0,
                   "has_media": None, "index_task": pending}
            appmod._RELAY_JOBS[key] = job
            wait = AsyncMock(return_value=0)
            request = _ios_get_request()
            request.scope["headers"].append((b"range", range_header.encode()))
            with patch.object(appmod, "_pick_episode", return_value=target), \
                    patch.object(appmod, "_ensure_relay_job",
                                 new=AsyncMock(return_value=job)), \
                    patch.object(appmod, "_relay_wait_size", new=wait), \
                    patch.object(appmod, "_RELAY_HONGGUO_COLD_WAIT", 2.5):
                response = await appmod.ios_relay("mg", request)
            self.assertEqual(response.status_code, 503)
            self.assertEqual(wait.await_args.args[2], 2.5)

    async def test_stream_post_title_falls_back_to_play_brief_when_store_evicted(self):
        # titles.json 裁剪后 store 可能没有该片；仍要从 _play_brief 兜底拿片名，
        # 不能把 relay 文件名回落成通用的 video.mkv（#143 截图）。
        target = _hg_target()
        brief = _brief()
        eg = episode_guid("og", "", 0)
        mg = ep_media_guid(eg, HG_LINE)
        sl = {"files": [{"guid": "f", "name": "第1集", "size": 1024}],
              "video_streams": [{"guid": "v", "media_guid": "f",
                                 "resolution_type": "原画", "bps": 0}],
              "audio_streams": []}
        with patch.object(appmod, "_xlib_on", return_value=False, create=True), \
                patch.object(appmod, "_fixed_media_target", return_value=None), \
                patch.object(appmod.store, "resolve_media_guid", return_value=target), \
                patch.object(appmod.store, "get_title_by_guid", return_value=None), \
                patch.object(appmod, "_play_brief", return_value=brief), \
                patch.object(appmod, "_qualities", return_value=[]), \
                patch.object(appmod, "_ios_stream_playlist_meta",
                             new=AsyncMock(return_value={})), \
                patch.object(appmod.inj, "stream_list", return_value=sl), \
                patch.object(appmod, "_hongguo_hls_mode", return_value=True), \
                patch.object(appmod, "_relay_spawn_background"), \
                patch.object(appmod, "_stream_play_link", return_value="/relay/test"), \
                patch.object(appmod, "_schedule_next_episode_prewarm"):
            response = await appmod.stream_post(_ios_stream_request(mg))
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.body)["data"]
        self.assertEqual(data["file_stream"]["file_name"], "红果测试剧.mkv")
        self.assertTrue(data["file_stream"]["path"].endswith("/红果测试剧.mkv"))

    async def test_cold_full_get_uses_extended_hongguo_wait(self):
        # #143：红果冷启动的整包 GET 也不能按普通 12s 窗口提前 503。
        target = _hg_target()
        key = appmod._relay_key(dict(target, _relay_start=0))
        pending = asyncio.create_task(asyncio.sleep(60))
        self.addCleanup(pending.cancel)
        job = {"proc": _Proc(),
               "path": os.path.join(self.tmp.name, "absent.mkv"),
               "ts": time.time(), "duration": 0, "size_est": 0,
               "active": 0, "key": key, "start": 0,
               "has_media": None, "index_task": pending}
        appmod._RELAY_JOBS[key] = job
        request = _ios_get_request()
        with patch.object(appmod, "_pick_episode", return_value=target), \
                patch.object(appmod, "_ensure_relay_job",
                             new=AsyncMock(return_value=job)), \
                patch.object(appmod, "_RELAY_HONGGUO_COLD_WAIT", 0.15):
            t0 = time.monotonic()
            response = await appmod.ios_relay("mg", request)
            elapsed = time.monotonic() - t0
        self.assertEqual(response.status_code, 503)
        self.assertGreaterEqual(elapsed, 0.12)


if __name__ == "__main__":
    unittest.main()
