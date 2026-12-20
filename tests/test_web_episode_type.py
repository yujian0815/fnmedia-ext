"""固定线路集卡身份（#140）：来源卡 TV / 集卡 Episode 不能共用同一 guid。"""
from __future__ import annotations

import asyncio
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from starlette.requests import Request

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import app as appmod
import client as clientmod
from store import episode_guid, ep_media_guid, ep_video_guid

WEB_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def web_request(path: str) -> Request:
    return Request({"type": "http", "method": "GET", "path": path,
                    "query_string": b"", "app": appmod.app,
                    "headers": [(b"user-agent", WEB_UA.encode())]})


def tv_brief(ep_count=8):
    return {"guid": "og", "title": "多集内容", "year": "2026",
            "type_name": "日韩动漫", "poster": "https://img.test/p.jpg",
            "overview": "测试简介",
            "lines": {"lzi::lzm3u8": [
                {"title": f"第{i+1:02d}集", "url": f"https://lzi.test/v{i}.m3u8",
                 "direct": True} for i in range(ep_count)]}}


def movie_brief():
    return {"guid": "og", "title": "电影内容", "year": "2026",
            "type_name": "电影", "poster": "https://img.test/p.jpg",
            "lines": {"lzi::lzm3u8": [{"title": "正片",
                                      "url": "https://lzi.test/v.m3u8",
                                      "direct": True}]}}


class LineItemMarkerTests(unittest.TestCase):
    def test_legacy_guid_stays_unmarked_and_parses(self):
        guid = appmod._line_item_guid("og", "lzi::lzm3u8", 3)
        self.assertFalse(appmod._line_item_is_episode(guid))
        self.assertEqual(appmod._parse_line_item_parts(guid),
                         ("og", "lzi::lzm3u8", 3, None))

    def test_episode_guid_carries_season_and_marker(self):
        guid = appmod._line_item_guid("og", "lzi::lzm3u8", 3, 2, True)
        self.assertTrue(appmod._line_item_is_episode(guid))
        self.assertEqual(appmod._parse_line_item_parts(guid),
                         ("og", "lzi::lzm3u8", 3, 2))
        # 身份解析只看前三段，播放/历史/媒体反查都不受标记影响
        self.assertEqual(appmod._parse_line_item_guid(guid),
                         ("og", "lzi::lzm3u8", 3))

    def test_episode_marker_without_season_defaults_to_first(self):
        guid = appmod._line_item_guid("og", "lzi::lzm3u8", 0, None, True)
        self.assertTrue(appmod._line_item_is_episode(guid))
        self.assertEqual(appmod._parse_line_item_parts(guid)[3], 1)

    def test_unknown_fifth_segment_is_rejected(self):
        import base64
        raw = base64.urlsafe_b64encode(b"og|lzi::lzm3u8|0|1|xx").decode().rstrip("=")
        self.assertIsNone(appmod._parse_line_item_parts(
            appmod._LINE_ITEM_PREFIX + raw))


class EpisodeDetailTests(unittest.IsolatedAsyncioTestCase):
    async def test_marked_guid_returns_episode_shape(self):
        brief = tv_brief(8)
        guid = appmod._line_item_guid("og", "lzi::lzm3u8", 3, 1, True)
        with patch.object(appmod.store, "get_title_by_guid",
                          side_effect=lambda g: brief if g == "og" else None):
            response = await appmod.item_detail(guid, web_request(f"/v/api/v1/item/{guid}"))
        data = json.loads(response.body)["data"]
        self.assertEqual(data["type"], "Episode")
        self.assertEqual(data["guid"], guid)
        self.assertEqual(data["parent_guid"],
                         appmod._line_season_guid("og", "lzi::lzm3u8", 1))
        self.assertEqual(data["season_number"], 1)
        self.assertEqual(data["episode_number"], 4)
        self.assertEqual(data["can_play"], 1)
        self.assertEqual(data["media_guid"],
                         ep_media_guid(episode_guid("og", "", 3), "lzi::lzm3u8"))
        self.assertEqual(data["video_guid"],
                         ep_video_guid(episode_guid("og", "", 3), "lzi::lzm3u8"))
        self.assertGreaterEqual(int(data["number_of_episodes"]), 8)
        self.assertEqual(data["overview"], "测试简介")

    async def test_wall_card_guid_still_tv(self):
        brief = tv_brief(8)
        guid = appmod._line_item_guid("og", "lzi::lzm3u8", 2)
        with patch.object(appmod.store, "get_title_by_guid",
                          side_effect=lambda g: brief if g == "og" else None):
            response = await appmod.item_detail(guid, web_request(f"/v/api/v1/item/{guid}"))
        self.assertEqual(json.loads(response.body)["data"]["type"], "TV")

    async def test_movie_card_guid_still_movie(self):
        brief = movie_brief()
        guid = appmod._line_item_guid("og", "lzi::lzm3u8", 0)
        with patch.object(appmod.store, "get_title_by_guid",
                          side_effect=lambda g: brief if g == "og" else None):
            response = await appmod.item_detail(guid, web_request(f"/v/api/v1/item/{guid}"))
        self.assertEqual(json.loads(response.body)["data"]["type"], "Movie")

    async def test_unknown_episode_index_falls_back_to_card(self):
        brief = tv_brief(8)
        guid = appmod._line_item_guid("og", "lzi::lzm3u8", 99, 1, True)
        with patch.object(appmod.store, "get_title_by_guid",
                          side_effect=lambda g: brief if g == "og" else None):
            response = await appmod.item_detail(guid, web_request(f"/v/api/v1/item/{guid}"))
        # 找不到该集时退回来源卡形状，至少不会 500/透传
        self.assertEqual(json.loads(response.body)["data"]["type"], "TV")


class EpisodeListGuidTests(unittest.IsolatedAsyncioTestCase):
    async def test_fixed_line_episode_rows_carry_episode_marker(self):
        brief = tv_brief(6)
        season_guid = appmod._line_season_guid("og", "lzi::lzm3u8", 1)
        with patch.object(appmod.store, "get_season", return_value=None), \
                patch.object(appmod.store, "get_title_by_guid",
                             side_effect=lambda g: brief if g == "og" else None), \
                patch.object(appmod, "_play_brief", return_value=brief):
            response = await appmod.episode_list_route(
                season_guid, web_request(f"/v/api/v1/episode/list/{season_guid}"))
        rows = json.loads(response.body)["data"]
        self.assertEqual(len(rows), 6)
        for i, row in enumerate(rows):
            self.assertTrue(appmod._line_item_is_episode(row["guid"]))
            self.assertEqual(appmod._parse_line_item_parts(row["guid"]),
                             ("og", "lzi::lzm3u8", i, 1))
            self.assertEqual(row["type"], "Episode")
            self.assertEqual(row["parent_guid"], season_guid)

    async def test_episode_row_guid_resolves_to_episode_item(self):
        brief = tv_brief(6)
        season_guid = appmod._line_season_guid("og", "lzi::lzm3u8", 1)
        with patch.object(appmod.store, "get_season", return_value=None), \
                patch.object(appmod, "_play_brief", return_value=brief), \
                patch.object(appmod.store, "get_title_by_guid",
                             side_effect=lambda g: brief if g == "og" else None):
            listing = await appmod.episode_list_route(
                season_guid, web_request(f"/v/api/v1/episode/list/{season_guid}"))
            row_guid = json.loads(listing.body)["data"][2]["guid"]
            detail = await appmod.item_detail(
                row_guid, web_request(f"/v/api/v1/item/{row_guid}"))
        data = json.loads(detail.body)["data"]
        self.assertEqual(data["type"], "Episode")
        self.assertEqual(data["episode_number"], 3)

    async def test_native_play_info_guid_matches_episode_rows(self):
        # 首页线路墙进入固定线路：App/TV/Web 的 play/info 外层 guid 必须与
        # episode/list 集卡行 guid 完全一致，原生端才能按 guid 匹配当前播放项并
        # 在播完时自动切下一集；外层 parent_guid 同指向 line-season。
        brief = tv_brief(6)
        line_guid = appmod._line_item_guid("og", "lzi::lzm3u8", 0)
        season_guid = appmod._line_season_guid("og", "lzi::lzm3u8", 1)
        tgt = {"url": "https://lzi.test/v0.m3u8", "headers": {},
               "line": "lzi::lzm3u8", "index": 0, "total": 6,
               "ep_title": "第01集", "m3u8": True}
        with patch.object(appmod.store, "get_season", return_value=None), \
                patch.object(appmod.store, "get_title_by_guid",
                             side_effect=lambda g: brief if g == "og" else None), \
                patch.object(appmod, "_play_brief", return_value=brief):
            listing = await appmod.episode_list_route(
                season_guid, web_request(f"/v/api/v1/episode/list/{season_guid}"))
        rows = json.loads(listing.body)["data"]
        for kind in ("android", "tv", "web"):
            with patch.object(appmod.store, "get_title_by_guid",
                              side_effect=lambda g: brief if g == "og" else None), \
                    patch.object(appmod.store, "resolve_episode",
                                 return_value=tgt), \
                    patch.object(appmod.store, "get_episode", return_value=None), \
                    patch.object(appmod.store, "get_season", return_value=None), \
                    patch.object(appmod.store, "list_episodes", return_value=[]):
                resp = appmod._vod_play_info(
                    line_guid, clientmod.Client(kind=kind))
            data = json.loads(resp.body)["data"]
            self.assertEqual(data["type"], "Episode", kind)
            self.assertTrue(appmod._line_item_is_episode(data["guid"]), kind)
            self.assertEqual(data["guid"], rows[0]["guid"], kind)
            self.assertEqual(data["guid"], data["item"]["guid"], kind)
            self.assertEqual(data["parent_guid"], season_guid, kind)
            self.assertEqual(data["parent_guid"],
                             data["item"]["parent_guid"], kind)
            self.assertEqual(data["parent_guid"],
                             rows[0]["parent_guid"], kind)


if __name__ == "__main__":
    unittest.main()
