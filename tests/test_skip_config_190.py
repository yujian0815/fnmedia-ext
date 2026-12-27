"""#190 回归：Apple TV/iOS setConfigByItem、实体库透传、虚拟库按基础季共享。"""
from __future__ import annotations

import json
import sys
import tempfile
import types
import unittest
import unittest.mock
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.responses import JSONResponse

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import app as appmod
import client as clientmod
import history
import inject
import skip_marks as sm

OFFICIAL = "0b10d767319eb8cab9d99373ede48d0a"


class _Req:
    def __init__(self, body):
        self._body = body
        self.headers = {}

    async def json(self):
        return self._body


class _Case(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._state = patch.object(sm, "_STATE",
                                   Path(self._tmp.name) / "skip_marks.json")
        self._state.start()
        self.addCleanup(self._state.stop)
        self._map = patch.dict(sm._EPISODE_SEASON, clear=True)
        self._map.start()
        self.addCleanup(self._map.stop)
        tokens = history.set_current_user("user-190")
        self.addCleanup(history.reset_current_user, tokens)

    def _entity_store(self):
        return (patch.object(appmod.store, "get_title_by_guid", return_value=None),
                patch.object(appmod.store, "get_season", return_value=None),
                patch.object(appmod.store, "get_episode_target", return_value=None))

    async def test_official_entity_guid_forwarded_upstream(self):
        store_patches = self._entity_store()
        resp = JSONResponse({"msg": "", "code": 0, "data": None})
        fwd = AsyncMock(return_value=resp)
        with store_patches[0], store_patches[1], store_patches[2], \
                patch.object(appmod, "forward_upstream", fwd):
            out = await appmod.play_set_config_by_item(
                _Req({"guid": OFFICIAL, "skip_opening": 85}))
        self.assertIs(out, resp)
        self.assertEqual(fwd.await_count, 1)
        self.assertEqual(sm.get(OFFICIAL)["skip_opening"], 0)

    async def test_official_entity_nested_payload_forwarded(self):
        store_patches = self._entity_store()
        resp = JSONResponse({"msg": "", "code": 0, "data": None})
        fwd = AsyncMock(return_value=resp)
        with store_patches[0], store_patches[1], store_patches[2], \
                patch.object(appmod, "forward_upstream", fwd):
            out = await appmod.play_set_config_by_item(_Req({
                "guid": "media-official",
                "play_config": {"guid": OFFICIAL, "skip_opening": 85}}))
        self.assertIs(out, resp)
        self.assertEqual(fwd.await_count, 1)
        self.assertEqual(sm.get(OFFICIAL)["skip_opening"], 0)

    async def test_ios_virtual_nested_returns_null_and_stores_base_season(self):
        base = appmod.season_guid("og-190", 1)
        seasons = patch.object(appmod.store, "get_season",
                               return_value={"online_guid": "og-190", "season": 1})
        empty_titles = patch.object(appmod.store, "get_title_by_guid", return_value=None)
        empty_eps = patch.object(appmod.store, "get_episode_target", return_value=None)
        fwd = AsyncMock()
        with seasons, empty_titles, empty_eps, \
                patch.object(appmod, "_client_of",
                             return_value=types.SimpleNamespace(kind=clientmod.IOS)), \
                patch.object(appmod, "forward_upstream", fwd):
            resp = await appmod.play_set_config_by_item(_Req({
                "guid": "media-v",
                "play_config": {"guid": base, "skip_opening": 85,
                                 "skip_ending": 206}}))
        self.assertEqual(json.loads(resp.body),
                         {"code": 0, "msg": "", "data": None})
        self.assertEqual(fwd.await_count, 0)
        self.assertEqual(sm.play_config(base),
                         {"guid": base, "skip_opening": 85, "skip_ending": 206})

    async def test_tv_line_season_returns_null_and_stores_base_season(self):
        line_season = appmod._line_season_guid("og-190", "line::x", 1)
        base = appmod.season_guid("og-190", 1)
        with patch.object(appmod, "_client_of",
                          return_value=types.SimpleNamespace(kind=clientmod.TV)):
            resp = await appmod.play_set_config_by_item(_Req({
                "guid": line_season, "skip_opening": 90, "skip_ending": 110}))
        self.assertEqual(json.loads(resp.body),
                         {"code": 0, "msg": "", "data": None})
        self.assertEqual(sm.play_config(base),
                         {"guid": base, "skip_opening": 90, "skip_ending": 110})

    async def test_web_keeps_nested_response(self):
        line_season = appmod._line_season_guid("og-190", "line::x", 1)
        base = appmod.season_guid("og-190", 1)
        with patch.object(appmod, "_client_of",
                          return_value=types.SimpleNamespace(kind="")):
            resp = await appmod.play_set_config_by_item(_Req({
                "guid": line_season, "skip_opening": 90}))
        data = json.loads(resp.body)
        self.assertEqual(data["data"]["guid"], base)
        self.assertEqual(data["data"]["play_config"]["skip_opening"], 90)

    def test_episode_play_info_reads_base_season_and_registers_episode(self):
        base = appmod.season_guid("og-190", 1)
        line_season = appmod._line_season_guid("og-190", "line::x", 1)
        sm.set_mark(base, {"skip_opening": 85, "skip_ending": 100})
        info = inject.episode_play_info({
            "ep_guid": "ep-190", "online_guid": "og-190",
            "season_guid": line_season, "season": 1, "index": 0,
            "episode_number": 1, "ep_title": "第1集"})
        self.assertEqual(info["play_config"],
                         {"guid": base, "skip_opening": 85, "skip_ending": 100})
        self.assertEqual(sm.canonical_guid("ep-190"), base)

    def test_episode_list_cards_share_base_season_config(self):
        brief = {
            "guid": "og-190", "title": "测试剧", "type_name": "电视剧",
            "year": "2026",
            "lines": {"l1": [
                {"ep_guid": "eg-190-1", "ep_title": "第1集",
                 "direct": True, "episode_number": 1},
                {"ep_guid": "eg-190-2", "ep_title": "第2集",
                 "direct": True, "episode_number": 2},
            ]},
        }
        first = inject.episode_list(brief, line="l1")
        self.assertEqual(len(first), 2)
        base = first[0]["parent_guid"]
        self.assertEqual(first[0]["play_config"]["guid"], base)
        self.assertEqual(sm.canonical_guid("eg-190-1"), base)
        sm.set_mark(base, {"skip_opening": 77})
        again = inject.episode_list(brief, line="l1")
        self.assertEqual(again[0]["play_config"]["skip_opening"], 77)
        self.assertEqual(again[1]["play_config"]["guid"], base)

    def test_tv_card_keeps_play_config_and_client_aligns_guid(self):
        profile = clientmod.Client(kind=clientmod.TV, is_tv=True, strict_card=True)
        row = {"guid": "ep", "type": "Episode", "parent_guid": "line-season",
               "play_config": {"guid": "base", "skip_opening": 85}}
        card = clientmod.normalize_card(dict(row), profile)
        self.assertIn("play_config", card)
        self.assertEqual(card["play_config"]["skip_opening"], 85)
        web = clientmod.Client(kind=clientmod.WEB, strict_card=False)
        obj = {"parent_guid": "line-season",
               "play_config": {"guid": "base", "skip_opening": 85}}
        out = clientmod.normalize_detail(obj, web)
        self.assertEqual(out["play_config"]["guid"], "line-season")
        self.assertEqual(obj["play_config"]["guid"], "base")

    def test_episode_season_alias_map_is_bounded(self):
        for i in range(2100):
            sm.register_episode(f"ep-{i}", "base-season")
        self.assertLessEqual(len(sm._EPISODE_SEASON), 2048)
        self.assertEqual(sm.canonical_guid("ep-2099"), "base-season")
        self.assertEqual(sm.canonical_guid("ep-0"), "ep-0")


if __name__ == "__main__":
    unittest.main()
