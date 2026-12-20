"""PanSou 网盘高清在 stream/list、stream 与 play/play 的直放契约一致（#164）。"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import app as appmod
from starlette.requests import Request
from store import episode_guid, ep_media_guid, ep_video_guid


def _brief(title="蚊子杯最后一役"):
    return {"guid": "og", "title": title, "type_name": "电影",
            "year": "2026", "poster": "", "overview": "",
            "lines": {"lzi::lzm3u8": [{"title": "正片",
                                       "url": "https://lzi.test/v.m3u8", "direct": True}]}}


def _pansou_target(title="蚊子杯最后一役", index=0):
    return {"online_guid": "og", "index": index, "line": appmod.PANSOU_LINE,
            "ep_guid": "", "url": "pansou://manual", "headers": {},
            "title": title, "kind": "title", "_fixed_line": True,
            "_pansou_manual": True}


def _post_request(body: dict, ua: str = "Mozilla/5.0") -> Request:
    payload = json.dumps(body).encode()

    async def receive():
        return {"type": "http.request", "body": payload, "more_body": False}

    return Request({"type": "http", "method": "POST", "path": "/v/api/v1/stream",
                    "headers": [(b"user-agent", ua.encode())],
                    "query_string": b""}, receive)


def _get_request(ua: str = "Mozilla/5.0") -> Request:
    return Request({"type": "http", "method": "GET", "path": "/",
                    "headers": [(b"user-agent", ua.encode())],
                    "query_string": b""})


@unittest.skipUnless(hasattr(appmod, "_pansou_manual_target"),
                     "公开构建不含 PanSou 手动线")
class PansouStreamContractTests(unittest.IsolatedAsyncioTestCase):
    def test_guess_wrapper_pansou_is_mp4_not_hls(self):
        target = {"line": appmod.PANSOU_LINE, "xsrc": True,
                  "url": "pansou://manual"}
        self.assertEqual(appmod._guess_wrapper(target), ("MP4", False))

    def test_stream_play_link_pansou_relative_direct_without_auto(self):
        target = _pansou_target()
        for ua in ("Mozilla/5.0", "Runner/1.13.0 ios"):
            link = appmod._stream_play_link(target, "MG1", _get_request(ua))
            self.assertTrue(link.startswith("/v/media/online/MG1/direct?"), link)
            self.assertIn("line=builtin-pansou", link)
            self.assertNotIn("auto=", link)
            self.assertNotIn("preset.m3u8", link)

    async def test_stream_post_pansou_returns_mp4_direct_and_triggers_transfer(self):
        target = _pansou_target()
        brief = _brief()
        mg = ep_media_guid(episode_guid("og", "", 0), appmod.PANSOU_LINE)
        request = _post_request({"media_guid": mg})
        with patch.object(appmod, "_load_t4_detail", new=AsyncMock(return_value=None), create=True), \
                patch.object(appmod, "_xlib_on", return_value=False, create=True), \
                patch.object(appmod, "_fixed_media_target", return_value=target), \
                patch.object(appmod.store, "get_title_by_guid", return_value=brief), \
                patch.object(appmod, "_play_brief", return_value=brief), \
                patch.object(appmod, "_qualities", return_value=[]), \
                patch.object(appmod, "_ios_stream_playlist_meta",
                             new=AsyncMock(return_value={})), \
                patch.object(appmod, "_pansou_mark_user_pick") as mark, \
                patch.object(appmod, "_pansou_manual_arm") as arm, \
                patch.object(appmod, "_pansou_manual_kick") as kick, \
                patch.object(appmod, "_pansou_manual_state", return_value=""), \
                patch.object(appmod, "_schedule_next_episode_prewarm"):
            response = await appmod.stream_post(request)
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.body)["data"]
        self.assertEqual(data["video_stream"]["wrapper"], "MP4")
        self.assertEqual(data["file_stream"]["file_name"], "蚊子杯最后一役.mp4")
        link = data["play_link"]
        self.assertTrue(link.startswith(f"/v/media/online/{mg}/direct?"), link)
        self.assertIn("line=builtin-pansou", link)
        self.assertNotIn("auto=", link)
        self.assertNotIn("preset.m3u8", link)
        mark.assert_called_once_with(mg)
        arm.assert_called_once_with(mg, "蚊子杯最后一役", 0)
        kick.assert_called_once_with(mg)

    async def test_stream_list_pansou_reports_mp4_direct_without_side_effects(self):
        target = _pansou_target()
        brief = _brief()
        with patch.object(appmod, "_load_t4_detail", new=AsyncMock(return_value=None), create=True), \
                patch.object(appmod, "_xlib_on", return_value=False, create=True), \
                patch.object(appmod, "_fixed_media_target", return_value=target), \
                patch.object(appmod.store, "get_title_by_guid", return_value=brief), \
                patch.object(appmod.store, "tv_episode_guids", return_value=[]), \
                patch.object(appmod, "_qualities", return_value=[]), \
                patch.object(appmod, "_warm_playlist"), \
                patch.object(appmod, "_pansou_register_media") as reg, \
                patch.object(appmod, "_pansou_mark_user_pick") as mark, \
                patch.object(appmod, "_pansou_manual_kick") as kick:
            resp = await appmod._stream_list_impl(
                appmod._line_item_guid("og", appmod.PANSOU_LINE, 0), _get_request())
        sl = json.loads(resp.body)["data"]
        eg = episode_guid("og", "", 0)
        self.assertEqual(sl["files"][0]["guid"], ep_media_guid(eg, appmod.PANSOU_LINE))
        self.assertEqual(sl["video_streams"][0]["guid"], ep_video_guid(eg, appmod.PANSOU_LINE))
        self.assertEqual(sl["video_streams"][0]["wrapper"], "MP4")
        self.assertTrue(sl["files"][0]["file_name"].endswith(".mp4"))
        link = sl["play_link"]
        self.assertTrue(link.startswith("/v/media/online/"), link)
        self.assertIn("/direct?", link)
        self.assertIn("line=builtin-pansou", link)
        self.assertNotIn("auto=", link)
        self.assertNotIn("preset.m3u8", link)
        reg.assert_called_once_with("og", 0)
        mark.assert_not_called()
        kick.assert_not_called()

    async def test_direct_proxy_arms_title_when_missing_state(self):
        from starlette.requests import Request as StarletteRequest
        req = StarletteRequest({"type": "http", "method": "GET", "path": "/",
                               "query_string": b"index=0", "headers": []})
        target = _pansou_target(index=0, title="蚊子杯最后一役")
        snap = {"url": "/v/api/ext/pan/play?fid=FID", "pan": True,
                "pan_provider": "quark", "m3u8": False,
                "line": appmod.PANSOU_LINE}
        with patch.object(appmod, "_fixed_media_target", return_value=target), \
                patch.object(appmod, "_await_pansou_target",
                             new=AsyncMock(return_value=snap)), \
                patch.object(appmod, "_pansou_mark_user_pick") as mark, \
                patch.object(appmod, "_pansou_manual_arm") as arm, \
                patch.object(appmod, "_pansou_manual_kick") as kick, \
                patch.object(appmod, "_pansou_manual_state", return_value=""):
            resp = await appmod.direct_proxy("MGX", req)
        self.assertEqual(resp.status_code, 302)
        mark.assert_called_once_with("MGX")
        arm.assert_called_once_with("MGX", "蚊子杯最后一役", 0)
        kick.assert_not_called()


if __name__ == "__main__":
    unittest.main()
