"""Web 端固定线路选集链的身份一致性（GitHub #140）。

Web 播放页用 play/info 的 outer guid 做 /video/<guid> 路由，并用 outer
parent_guid 拉 season/list；两者若回基础集/基础季 guid，会丢固定线路，
且 /season/list/<基础季 md5> 会落到官方后端（invalid sign）→ 前端回首页。
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import app as appmod
import client as clientmod
from store import episode_guid


def multi_episode_brief(ep_count=8):
    def ep(i):
        return {"title": f"第{i+1:02d}集", "url": f"https://lzi.test/v{i}.m3u8",
                "direct": True}
    return {"guid": "og", "title": "多集内容", "year": "2026",
            "type_name": "日韩动漫", "poster": "https://img.test/p.jpg",
            "overview": "", "lines": {"lzi::lzm3u8": [ep(i) for i in range(ep_count)]}}


def target(line="lzi::lzm3u8", index=0):
    return {"url": f"https://lzi.test/v{index}.m3u8", "headers": {},
            "line": line, "index": index, "total": 8,
            "ep_title": f"第{index + 1:02d}集", "m3u8": True}


class WebLinePlayIdentityTests(unittest.TestCase):
    def setUp(self):
        self.brief = multi_episode_brief(8)
        self.all_eg = [episode_guid("og", "", i) for i in range(8)]

    def _play_info(self, index=5, kind="web"):
        with patch.object(appmod.store, "get_title_by_guid",
                          return_value=self.brief), \
                patch.object(appmod.store, "get_episode",
                             side_effect=lambda g: {
                                 "index": self.all_eg.index(g), "ep_guid": g,
                                 "online_guid": "og", "season_guid": "season",
                                 "title": self.brief["title"],
                                 "ep_title": f"第{self.all_eg.index(g)+1}集"}
                             if g in self.all_eg else None), \
                patch.object(appmod.store, "resolve_episode",
                             side_effect=lambda og, line, idx: target(line, idx)), \
                patch.object(appmod.store, "list_episodes",
                             side_effect=lambda og, line=None:
                             self.brief["lines"][line]):
            guid = appmod._line_item_guid("og", "lzi::lzm3u8", index)
            response = appmod._vod_play_info(
                guid, clientmod.Client(kind=kind))
        return guid, json.loads(response.body)["data"]

    def test_web_play_info_outer_identities_are_line_scoped(self):
        guid, data = self._play_info(5)
        self.assertEqual(data["type"], "Episode")
        self.assertEqual(
            data["guid"],
            appmod._line_item_guid("og", "lzi::lzm3u8", 5, episode=True))
        self.assertEqual(data["guid"], data["item"]["guid"])
        self.assertEqual(data["guid"], data["item"]["play_item_guid"])
        self.assertEqual(data["parent_guid"], data["item"]["parent_guid"])
        self.assertEqual(data["item"]["episode_number"], 6)
        self.assertEqual(data["item"]["season_number"], 1)

    def test_web_play_info_parent_is_resolvable_line_season(self):
        _guid, data = self._play_info(5)
        parsed = appmod._parse_line_season_guid(data["parent_guid"])
        self.assertIsNotNone(parsed, data["parent_guid"])
        self.assertEqual(parsed[0], "og")
        self.assertEqual(parsed[1], "lzi::lzm3u8")
        self.assertEqual(parsed[2], 1)

    def test_line_season_detail_reports_real_season_number(self):
        season_guid_ = appmod._line_season_guid("og", "lzi::lzm3u8", 1)
        # 只给季列表打桩：门禁环境 store 是空的，走 store.seasons 会 KeyError。
        row = appmod.inj._base_item(
            guid=appmod.season_guid("og", 1), type="Season", title="第 1 季",
            parent_guid="og", parent_title=self.brief["title"],
            season_number=1, number_of_episodes=8, can_play=None, poster="")
        with patch.object(appmod.store, "get_title_by_guid",
                          return_value=self.brief), \
                patch.object(appmod.inj, "season_list", return_value=[row]):
            response = appmod._vod_line_season_detail(
                season_guid_, clientmod.Client(kind="web"))
        data = json.loads(response.body)["data"]
        self.assertEqual(data["guid"], season_guid_)
        self.assertEqual(data["season_number"], 1)
        self.assertEqual(data["can_play"], 1)


class BaseSeasonResolutionTests(unittest.IsolatedAsyncioTestCase):
    """基础季 guid（本地 md5）必须本地返回季卡，不能透传官方后端。

    Web 播放页用 outer parent_guid 拉 season/list；基础季 md5 透传会
    invalid sign → 前端 404 → 3 秒后自动回首页（GitHub #140）。
    """

    WEB_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0 Safari/537.36"

    def setUp(self):
        self.brief = multi_episode_brief(6)
        self.season = appmod.season_guid("og", 1)

    def _request(self, path):
        from starlette.requests import Request
        return Request({"type": "http", "method": "GET", "path": path,
                        "query_string": b"", "app": appmod.app,
                        "headers": [(b"user-agent", self.WEB_UA.encode())]})

    def _season_row(self):
        return appmod.inj._base_item(
            guid=self.season, type="Season", title="第 1 季", parent_guid="og",
            parent_title=self.brief["title"], season_number=1,
            number_of_episodes=0, can_play=None, poster="")

    async def test_base_season_guid_answered_locally_for_web(self):
        with patch.object(appmod, "_play_brief",
                          side_effect=lambda g: self.brief if g == "og" else {}), \
                patch.object(appmod.store, "get_season",
                             return_value={"online_guid": "og", "season": 1,
                                           "episode_guids": []}), \
                patch.object(appmod.inj, "season_list",
                             return_value=[self._season_row()]), \
                patch.object(appmod, "forward_upstream",
                             new=AsyncMock(side_effect=AssertionError("不应透传官方后端"))):
            response = await appmod.season_list_route(
                self.season,
                self._request(f"/v/api/v1/season/list/{self.season}"))
        data = json.loads(response.body)["data"]
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["type"], "Season")
        self.assertEqual(data[0]["can_play"], 1)

    async def test_web_season_reports_episode_count_without_index(self):
        with patch.object(appmod, "_play_brief",
                          side_effect=lambda g: self.brief if g == "og" else {}), \
                patch.object(appmod.store, "get_season",
                             return_value={"online_guid": "og", "season": 1,
                                           "episode_guids": []}), \
                patch.object(appmod.store, "tv_episode_guids",
                             return_value=[]), \
                patch.object(appmod.store, "best_line",
                             return_value="lzi::lzm3u8"), \
                patch.object(appmod.inj, "season_list",
                             return_value=[self._season_row()]):
            response = await appmod.season_list_route(
                self.season,
                self._request(f"/v/api/v1/season/list/{self.season}"))
        data = json.loads(response.body)["data"]
        self.assertEqual(data[0]["number_of_episodes"], 6)

    async def test_unknown_guid_still_forwards_upstream(self):
        movie = {"guid": "og", "title": "电影", "year": "2026",
                 "type_name": "动作片",
                 "lines": {"lzi::lzm3u8": [{"url": "u"}]}}
        forwarded = AsyncMock(return_value=appmod.JSONResponse(
            {"code": 0, "msg": "", "data": []}))
        with patch.object(appmod, "_play_brief", return_value=movie), \
                patch.object(appmod.store, "get_season", return_value=None), \
                patch.object(appmod, "forward_upstream", new=forwarded):
            response = await appmod.season_list_route(
                "not-a-local-season",
                self._request("/v/api/v1/season/list/x"))
        self.assertEqual(json.loads(response.body)["code"], 0)
        forwarded.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
