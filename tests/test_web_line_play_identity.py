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
from unittest.mock import patch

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
        self.assertEqual(data["guid"], guid)
        self.assertEqual(data["guid"], data["item"]["guid"])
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


if __name__ == "__main__":
    unittest.main()
