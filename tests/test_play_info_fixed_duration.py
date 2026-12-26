"""固定线路 play/info 真实片长对齐（#143：进度条未走完提前跳集）。"""
from __future__ import annotations

import asyncio
import json
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from starlette.requests import Request

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import app as appmod
import client as clientmod
from store import episode_guid, ep_media_guid


IOS_UA = b"1.13.2 (com.trim.media.ios; build:1132012; iOS 27.3.1) Flutter/3.11.5"
LINE = "lzi::lzm3u8"


def _play_info_request(payload: dict) -> Request:
    raw = json.dumps(payload).encode()
    sent = False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": raw, "more_body": False}
        return {"type": "http.disconnect"}

    return Request({
        "type": "http", "method": "POST", "path": "/v/api/v1/play/info",
        "query_string": b"",
        "headers": [(b"user-agent", IOS_UA),
                    (b"content-type", b"application/json")],
    }, receive)


class FixedPlayInfoDurationTests(unittest.IsolatedAsyncioTestCase):
    def _setup(self, *, fill=True, extinf="65.0", target_og="og"):
        b = {"guid": "og", "title": "谁让这个文盲修仙的", "year": "2026",
             "type_name": "电视剧", "poster": "", "overview": "", "runtime": 1,
             "lines": {LINE: [
                 {"title": "第1集", "url": "https://lzi.test/v0.m3u8",
                  "direct": True, "duration": 60},
                 {"title": "第2集", "url": "https://lzi.test/v1.m3u8",
                  "direct": True, "duration": 60},
             ]}}
        eg = episode_guid("og", "", 0)
        ep = {"ep_guid": eg, "online_guid": "og",
              "season_guid": "season-og", "index": 0, "season": 1,
              "title": b["title"], "ep_title": "第1集",
              "duration": 60, "runtime": 1}
        target = {"url": "https://lzi.test/v0.m3u8", "headers": {},
                  "line": LINE, "index": 0, "total": 2,
                  "ep_title": "第1集", "m3u8": True,
                  "online_guid": target_og}
        key = f"{target_og}|{LINE}|0"
        fut = asyncio.get_running_loop().create_future()

        def fake_prepare(_mg, _target, request):
            request.state.fixed_play_cache_key = key
            if fill and not getattr(fake_prepare, "started", False):
                fake_prepare.started = True

                async def _fill():
                    # 复现生产：_warm_playlist 用 create_task 启动，FUT 到下一轮
                    # 事件循环才登记，此时 play/info 首响应已生成。
                    await asyncio.sleep(0.01)
                    appmod._PLAYLIST_FUT[key] = fut
                    await asyncio.sleep(0.05)
                    body = f"#EXTINF:{extinf},\n#EXTINF:0.0,\n"
                    appmod._PLAYLIST_CACHE[key] = (time.time(), body)
                    if not fut.done():
                        fut.set_result(body)

                asyncio.get_running_loop().create_task(_fill())
            elif not fill and not getattr(fake_prepare, "started", False):
                fake_prepare.started = True

                async def _register_only():
                    await asyncio.sleep(0.01)
                    appmod._PLAYLIST_FUT[key] = fut

                asyncio.get_running_loop().create_task(_register_only())
            return True

        return b, ep, eg, target, fake_prepare

    async def test_first_play_info_waits_for_playlist_real_duration(self):
        b, ep, eg, target, fake_prepare = self._setup(fill=True)
        guid = appmod._line_item_guid("og", LINE, 0, 1, episode=True)
        request = _play_info_request({"item_guid": guid, "guid": guid})
        with patch.dict(appmod._PLAYLIST_FUT, clear=True), \
                patch.dict(appmod._PLAYLIST_CACHE, clear=True), \
                patch.object(appmod.store, "get_title_by_guid", return_value=b), \
                patch.object(appmod.store, "get_episode", return_value=ep), \
                patch.object(appmod.store, "resolve_episode", return_value=target), \
                patch.object(appmod.store, "tv_episode_guids", return_value=[eg]), \
                patch.object(appmod.store, "list_episodes", return_value=b["lines"][LINE]), \
                patch.object(appmod, "_ios_prepare_playlist", side_effect=fake_prepare), \
                patch.object(appmod, "_ios_relay_job_for", return_value=({}, 0, "")):
            started = time.monotonic()
            resp = await appmod.play_info(request)
            elapsed = time.monotonic() - started
        data = json.loads(resp.body)["data"]
        # 首次请求原本只能拿到源站近似 60s；后台清单 65s 就绪后必须回填真实片长，
        # 否则 App 会在 60*95%=57s 提前切集（截图 00:57/01:05 即此现象）。
        self.assertEqual(data["item"]["duration"], 65)
        self.assertEqual(data["item"]["runtime"], 1)
        self.assertEqual(data["type"], "Episode")
        self.assertGreaterEqual(elapsed, 0.04)
        self.assertLess(elapsed, 0.4)
        self.assertEqual(data["item"]["media_guid"], ep_media_guid(eg, LINE))

    async def test_first_play_info_uses_target_cache_key_without_online_guid(self):
        # 生产固定线路 target.online_guid 为空，清单缓存键是 "|line|index"；
        # 不能再按 guid 的 og 查缓存，否则永远等不到、首响仍停留在近似值。
        b, ep, eg, target, fake_prepare = self._setup(
            fill=True, extinf="65.6", target_og="")
        guid = appmod._line_item_guid("og", LINE, 0, 1, episode=True)
        request = _play_info_request({"item_guid": guid, "guid": guid})
        with patch.dict(appmod._PLAYLIST_FUT, clear=True), \
                patch.dict(appmod._PLAYLIST_CACHE, clear=True), \
                patch.object(appmod.store, "get_title_by_guid", return_value=b), \
                patch.object(appmod.store, "get_episode", return_value=ep), \
                patch.object(appmod.store, "resolve_episode", return_value=target), \
                patch.object(appmod.store, "tv_episode_guids", return_value=[eg]), \
                patch.object(appmod.store, "list_episodes", return_value=b["lines"][LINE]), \
                patch.object(appmod, "_ios_prepare_playlist", side_effect=fake_prepare), \
                patch.object(appmod, "_ios_relay_job_for", return_value=({}, 0, "")):
            resp = await appmod.play_info(request)
        data = json.loads(resp.body)["data"]
        self.assertEqual(data["item"]["duration"], 65)
        self.assertEqual(data["item"]["runtime"], 1)

    async def test_no_playlist_warm_returns_without_waiting(self):
        b, ep, eg, target, fake_prepare = self._setup(fill=True)
        guid = appmod._line_item_guid("og", LINE, 0, 1, episode=True)
        request = _play_info_request({"item_guid": guid, "guid": guid})

        def no_warm(_mg, _target, _request):
            return False

        with patch.dict(appmod._PLAYLIST_FUT, clear=True), \
                patch.dict(appmod._PLAYLIST_CACHE, clear=True), \
                patch.object(appmod.store, "get_title_by_guid", return_value=b), \
                patch.object(appmod.store, "get_episode", return_value=ep), \
                patch.object(appmod.store, "resolve_episode", return_value=target), \
                patch.object(appmod.store, "tv_episode_guids", return_value=[eg]), \
                patch.object(appmod.store, "list_episodes", return_value=b["lines"][LINE]), \
                patch.object(appmod, "_ios_prepare_playlist", side_effect=no_warm), \
                patch.object(appmod, "_ios_relay_job_for", return_value=({}, 0, "")):
            started = time.monotonic()
            resp = await appmod.play_info(request)
            elapsed = time.monotonic() - started
        data = json.loads(resp.body)["data"]
        self.assertEqual(data["item"]["duration"], 60)
        self.assertLess(elapsed, 0.3)

    async def test_timeout_falls_back_to_original_duration(self):
        b, ep, eg, target, fake_prepare = self._setup(fill=False)
        guid = appmod._line_item_guid("og", LINE, 0, 1, episode=True)
        request = _play_info_request({"item_guid": guid, "guid": guid})
        with patch.dict(appmod._PLAYLIST_FUT, clear=True), \
                patch.dict(appmod._PLAYLIST_CACHE, clear=True), \
                patch.object(appmod.store, "get_title_by_guid", return_value=b), \
                patch.object(appmod.store, "get_episode", return_value=ep), \
                patch.object(appmod.store, "resolve_episode", return_value=target), \
                patch.object(appmod.store, "tv_episode_guids", return_value=[eg]), \
                patch.object(appmod.store, "list_episodes", return_value=b["lines"][LINE]), \
                patch.object(appmod, "_ios_prepare_playlist", side_effect=fake_prepare), \
                patch.object(appmod, "_ios_relay_job_for", return_value=({}, 0, "")):
            started = time.monotonic()
            resp = await appmod.play_info(request)
            elapsed = time.monotonic() - started
        data = json.loads(resp.body)["data"]
        self.assertEqual(data["item"]["duration"], 60)
        self.assertGreaterEqual(elapsed, 0.55)
        self.assertLess(elapsed, 1.1)


if __name__ == "__main__":
    unittest.main()
