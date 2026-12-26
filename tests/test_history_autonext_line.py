"""继续观看固定线路集卡：基础集/季 guid 必须能恢复上次线路并自动下一集（#143）。"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from starlette.requests import Request

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import app as appmod
import admin_ui
from store import episode_guid, season_guid


IOS_UA = b"1.13.2 (com.trim.media.ios; build:1132012; iOS 27.3.1) Flutter/3.11.5"
LINE = "红果短剧(Web容器)"
OG = "og-history-autonext"


def _brief():
    eps = [{"title": f"第{i + 1}集", "url": f"https://test.example/v{i}.m3u8",
            "direct": True} for i in range(4)]
    return {"guid": OG, "title": "测试连播剧", "year": "2026",
            "type_name": "电视剧", "poster": "", "overview": "",
            "lines": {LINE: eps}}


def _request(method: str, path: str, payload: dict | None = None) -> Request:
    raw = json.dumps(payload).encode() if payload is not None else b""
    headers = [(b"user-agent", IOS_UA)]
    if payload is not None:
        headers.append((b"content-type", b"application/json"))
    sent = False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": raw, "more_body": False}
        return {"type": "http.disconnect"}

    return Request({"type": "http", "method": method, "path": path,
                    "query_string": b"", "headers": headers}, receive)


def _target(line: str = LINE, index: int = 0):
    return {"url": f"https://test.example/v{index}.m3u8", "headers": {},
            "line": line, "index": index, "total": 4,
            "ep_title": f"第{index + 1}集", "m3u8": True, "direct": True}


class HistoryCardAutoNextTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.brief = _brief()
        self.all_eg = [episode_guid(OG, "", i) for i in range(4)]
        self.eg = self.all_eg[1]
        self.snapshot = {
            "guid": OG, "title": self.brief["title"],
            "type_name": self.brief["type_name"], "_ep_index": 1,
            "_ep_guid": self.eg, "_line": LINE,
            "lines": {LINE: [self.brief["lines"][LINE][1]]},
        }
        appmod.history.record({"item_guid": self.eg, "ts": 30,
                              "duration": 60}, snapshot=self.snapshot)

    def tearDown(self):
        appmod.history.delete(self.all_eg + [OG])

    def _patches(self):
        return (
            patch.dict(appmod._FIXED_LINE_CTX, clear=True),
            patch.object(appmod.store, "get_title_by_guid",
                         side_effect=lambda g: self.brief if g == OG else None),
            patch.object(appmod.store, "get_episode", return_value=None),
            patch.object(appmod.store, "get_season", return_value=None),
            patch.object(appmod.store, "resolve_episode",
                         side_effect=lambda og, line, idx: _target(line, idx)),
            patch.object(appmod, "_play_brief", return_value=self.brief),
            patch.object(appmod, "_xlib_on", return_value=False),
            patch.object(appmod, "_ios_zero_timeline_play_info",
                         lambda *a, **k: None),
            patch.object(appmod, "_ios_prepare_playlist", return_value=False),
            patch.object(appmod, "_load_t4_detail",
                         new=AsyncMock(return_value=None)),
        )

    async def test_continue_watching_base_episode_resolves_to_fixed_line(self):
        request = _request("POST", "/v/api/v1/play/info",
                           {"item_guid": self.eg, "guid": self.eg})
        patches = self._patches()
        for p in patches:
            p.start()
        try:
            resp = await appmod.play_info(request)
        finally:
            for p in reversed(patches):
                p.stop()
        data = json.loads(resp.body)["data"]
        expect = appmod._line_item_guid(OG, LINE, 1, episode=True)
        self.assertEqual(data["guid"], expect)
        self.assertEqual(data["item"]["guid"], expect)
        self.assertEqual(data["parent_guid"],
                         appmod._line_season_guid(OG, LINE, 1))
        self.assertEqual(data["item"]["parent_guid"], data["parent_guid"])
        self.assertEqual(data["item"]["episode_number"], 2)
        self.assertEqual(data["media_guid"],
                         appmod.ep_media_guid(self.eg, LINE))

    async def test_base_season_episode_list_uses_history_line_without_ctx(self):
        request = _request("GET", f"/v/api/v1/episode/list/{season_guid(OG, 1)}")
        patches = self._patches()
        for p in patches:
            p.start()
        try:
            resp = await appmod.episode_list_route(season_guid(OG, 1), request)
        finally:
            for p in reversed(patches):
                p.stop()
        data = json.loads(resp.body)["data"]
        self.assertEqual(len(data), 4)
        self.assertEqual(data[1]["guid"],
                         appmod._line_item_guid(OG, LINE, 1, episode=True))
        self.assertEqual(data[1]["parent_guid"],
                         appmod._line_season_guid(OG, LINE, 1))
        self.assertEqual(data[1]["media_guid"],
                         appmod.ep_media_guid(self.eg, LINE))

    def test_diagnosis_explains_499_as_client_cancel(self):
        self.assertIn("客户端主动取消请求（499）", admin_ui.ADMIN_HTML)


if __name__ == "__main__":
    unittest.main()
