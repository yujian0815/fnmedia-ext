"""综艺/多季 CMS 的季号与固定线路集列表一致性回归（m73457）。"""
from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "proxy"))

import app as appmod  # noqa: E402
import client as clientmod  # noqa: E402
import inject as inj  # noqa: E402
import store as storemod  # noqa: E402
from store import (ep_media_guid, episode_guid, season_guid)  # noqa: E402

GUID = "og-variety-season-test"
DEFAULT_LINE = "youku::ukm3u8"
FIXED_LINE = "custom_gsm::gsm3u8"


def _ep(title: str, url: str) -> dict:
    return {"title": title, "url": url, "direct": True}


def variety_brief(title="声生不息 第三季", default_titles=None, fixed_titles=None) -> dict:
    default_titles = default_titles or [
        "第20261001期先导片", "第20261008期第1期上", "第20261015期第2期上",
        "第20261022期第3期上", "第20261029期第4期上",
    ]
    fixed_titles = fixed_titles or [
        "第1期上", "第2期上", "第3期上", "第4期上",
    ]
    lines = {
        DEFAULT_LINE: [_ep(t, f"https://default.test/{i}.m3u8")
                        for i, t in enumerate(default_titles)],
        FIXED_LINE: [_ep(t, f"https://fixed.test/{i}.m3u8")
                     for i, t in enumerate(fixed_titles)],
    }
    return {"guid": GUID, "title": title, "type_name": "大陆综艺",
            "year": "2026", "poster": "", "overview": "", "lines": lines}


class VarietySeasonTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="fnmedia-variety-")
        self.addCleanup(self.temp.cleanup)
        p = patch.object(storemod, "_STATE", Path(self.temp.name) / "titles.json")
        p.start()
        self.addCleanup(p.stop)
        self.store = storemod.Store()
        self.addCleanup(self.store.close)
        self.store.remember_merged([variety_brief()])
        p1 = patch.object(storemod, "store", self.store)
        p2 = patch.object(appmod, "store", self.store)
        p1.start(); p2.start()
        self.addCleanup(p1.stop); self.addCleanup(p2.stop)
        self._saved_line_map = dict(appmod._LINE_MEDIA_MAP)
        appmod._LINE_MEDIA_MAP.clear()
        self.addCleanup(self._restore_line_map)

    def _restore_line_map(self):
        appmod._LINE_MEDIA_MAP.clear()
        appmod._LINE_MEDIA_MAP.update(self._saved_line_map)
        appmod._FIXED_LINE_CTX.pop(GUID, None)

    def test_title_season_number_parses_cn_and_arabic(self):
        cases = {
            "现在就出发 第四季": 4,
            "名侦探学院 第十季": 10,
            "爱情盲选第十一季": 11,
            "心动的信号第9季": 9,
            "某节目 Season 5": 5,
            "某节目 S02": 2,
            "第二十二季": 22,
            "声生不息·宝岛季": 1,
            "无季号节目": 1,
        }
        for title, want in cases.items():
            self.assertEqual(storemod.title_season_number(title), want, title)

    def test_detail_season_and_store_season_indexes_use_title_season(self):
        detail = inj.detail_item(self.store.get_title_by_guid(GUID))
        self.assertEqual(detail["type"], "TV")
        self.assertEqual(detail["season_number"], 3)
        self.assertEqual(detail["number_of_seasons"], 1)
        seasons = self.store.seasons(GUID)
        self.assertEqual([s["season"] for s in seasons], [3])
        self.assertEqual(seasons[0]["guid"], season_guid(GUID, 3))
        self.assertEqual(len(seasons[0]["episode_guids"]), 5)
        # 兼容旧第1季 guid 查询：仍返回真实第3季
        self.assertEqual(self.store.get_season(season_guid(GUID, 1))["season"], 3)
        self.assertEqual(self.store.get_season(season_guid(GUID, 3))["season"], 3)
        ep = self.store.get_episode(episode_guid(GUID, "", 0))
        self.assertEqual(ep["season"], 3)
        self.assertEqual(ep["season_guid"], season_guid(GUID, 3))

    def test_inject_fixed_line_episode_list_uses_own_titles_and_season(self):
        b = self.store.get_title_by_guid(GUID)
        default_rows = inj.episode_list(b, 3)
        self.assertEqual(len(default_rows), 5)
        self.assertEqual(default_rows[0]["title"], "第20261001期先导片")
        self.assertTrue(all(r["season_number"] == 3 for r in default_rows))
        self.assertEqual(default_rows[0]["parent_guid"], season_guid(GUID, 3))
        fixed_rows = inj.episode_list(b, 3, line=FIXED_LINE)
        self.assertEqual(len(fixed_rows), 4)
        self.assertEqual([r["title"] for r in fixed_rows],
                         ["第1期上", "第2期上", "第3期上", "第4期上"])
        self.assertTrue(all(r["season_number"] == 3 for r in fixed_rows))
        self.assertTrue(all(r["parent_guid"] == season_guid(GUID, 3)
                            for r in fixed_rows))

    def test_remember_merged_keeps_existing_lines_and_longer_episodes(self):
        merged = variety_brief(default_titles=["占位第1集"])
        merged["lines"]["newline::m3u8"] = [_ep("第1期", "https://new.test/0.m3u8")]
        self.store.remember_merged([merged], preserve_lines=True)
        rec = self.store.get_title_by_guid(GUID)
        self.assertEqual(len(rec["lines"][DEFAULT_LINE]), 5)
        self.assertEqual(len(rec["lines"][FIXED_LINE]), 4)
        self.assertIn("newline::m3u8", rec["lines"])

    async def test_fixed_line_episode_route_returns_own_list_and_play_target(self):
        line_item = appmod._line_item_guid(GUID, FIXED_LINE, 0)
        req = appmod.Request({"type": "http", "method": "GET",
                              "path": f"/v/api/v1/episode/list/{line_item}",
                              "query_string": b"", "headers": [],
                              "app": appmod.app})
        with patch.object(appmod, "_load_t4_detail",
                          new=AsyncMock(return_value=None)):
            resp = await appmod.episode_list_route(line_item, req)
        rows = json.loads(resp.body)["data"]
        self.assertEqual(len(rows), 4)
        self.assertEqual([r["title"] for r in rows],
                         ["第1期上", "第2期上", "第3期上", "第4期上"])
        self.assertTrue(all(r["season_number"] == 3 for r in rows))
        self.assertEqual(rows[0]["parent_guid"],
                         appmod._line_season_guid(GUID, FIXED_LINE, 3))
        self.assertEqual(rows[3]["guid"],
                         appmod._line_item_guid(GUID, FIXED_LINE, 3, 3, episode=True))
        self.assertEqual(rows[3]["media_guid"],
                         ep_media_guid(episode_guid(GUID, "", 3), FIXED_LINE))
        # 即使 store 的旧索引恢复失败，也应能凭固定线路登记恢复第4期（index 3）。
        with patch.object(self.store, "recover_fixed_line_target", return_value=None):
            target = appmod._fixed_media_target(rows[3]["media_guid"])
        self.assertIsNotNone(target)
        self.assertEqual(target["line"], FIXED_LINE)
        self.assertEqual(target["index"], 3)
        self.assertEqual(target["ep_title"], "第4期上")

    async def test_fixed_line_longer_than_default_resolves_tail_episode(self):
        longer = [f"第{i + 1}期上" for i in range(6)]
        self.store.remember_merged([variety_brief(fixed_titles=longer)])
        line_item = appmod._line_item_guid(GUID, FIXED_LINE, 5)
        req = appmod.Request({"type": "http", "method": "GET",
                              "path": f"/v/api/v1/episode/list/{line_item}",
                              "query_string": b"", "headers": [],
                              "app": appmod.app})
        with patch.object(appmod, "_load_t4_detail",
                          new=AsyncMock(return_value=None)):
            resp = await appmod.episode_list_route(line_item, req)
        rows = json.loads(resp.body)["data"]
        self.assertEqual(len(rows), 6)
        self.assertEqual(rows[5]["title"], "第6期上")
        self.assertEqual(rows[5]["media_guid"],
                         ep_media_guid(episode_guid(GUID, "", 5), FIXED_LINE))
        # 默认线只有 5 集，store 旧索引没有第 6 集；固定线路登记必须仍能恢复。
        with patch.object(self.store, "recover_fixed_line_target", return_value=None):
            target = appmod._fixed_media_target(rows[5]["media_guid"])
        self.assertIsNotNone(target)
        self.assertEqual(target["line"], FIXED_LINE)
        self.assertEqual(target["index"], 5)
        self.assertEqual(target["ep_title"], "第6期上")

    async def test_fixed_line_season_list_route_uses_title_season(self):
        line_item = appmod._line_item_guid(GUID, FIXED_LINE, 0)
        req = appmod.Request({"type": "http", "method": "GET",
                              "path": f"/v/api/v1/season/list/{line_item}",
                              "query_string": b"", "headers": [],
                              "app": appmod.app})
        with patch.object(appmod, "_load_t4_detail",
                          new=AsyncMock(return_value=None)):
            resp = await appmod.season_list_route(line_item, req)
        rows = json.loads(resp.body)["data"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["season_number"], 3)
        self.assertEqual(rows[0]["guid"],
                         appmod._line_season_guid(GUID, FIXED_LINE, 3))
        self.assertIn("3", rows[0]["title"])

    async def test_xiaoya_season_list_uses_bound_season_not_title_season(self):
        if (not getattr(getattr(appmod, "features", None), "CATVOD", False)
                or not hasattr(appmod, "XIAOYA_LINE")
                or not hasattr(appmod, "_XIAOYA_MAN_EPS")):
            self.skipTest("xiaoya private feature disabled")
        bound = [{"number": i + 1, "season": 1, "title": f"第{i + 1}期",
                  "url": f"xiaoya-native:/剧/{i}.mkv"} for i in range(2)]
        appmod._XIAOYA_MAN_EPS[GUID] = (time.time(), bound)
        try:
            line_item = appmod._line_item_guid(GUID, appmod.XIAOYA_LINE, 0, 1)
            req = appmod.Request({"type": "http", "method": "GET",
                                  "path": f"/v/api/v1/season/list/{line_item}",
                                  "query_string": b"", "headers": [],
                                  "app": appmod.app})
            with patch.object(appmod, "_load_t4_detail",
                              new=AsyncMock(return_value=None)):
                resp = await appmod.season_list_route(line_item, req)
            rows = json.loads(resp.body)["data"]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["season_number"], 1)
            self.assertEqual(rows[0]["guid"],
                             appmod._line_season_guid(GUID, appmod.XIAOYA_LINE, 1))
            detail = appmod._vod_line_season_detail(
                appmod._line_season_guid(GUID, appmod.XIAOYA_LINE, 1),
                clientmod.Client(kind="web"))
            data = json.loads(detail.body)["data"]
            self.assertEqual(data["season_number"], 1)
            self.assertEqual(data["number_of_episodes"], 2)
        finally:
            appmod._XIAOYA_MAN_EPS.pop(GUID, None)

    async def test_fixed_line_play_info_and_episode_detail_match_fixed_line(self):
        line_item = appmod._line_item_guid(GUID, FIXED_LINE, 3)
        with patch.object(appmod.history, "get", return_value=None):
            resp = appmod._vod_play_info(
                line_item, clientmod.Client(kind="android"), None)
        data = json.loads(resp.body)["data"]
        self.assertEqual(data["type"], "Episode")
        # App/TV 保持原生 TV 模型：item 为系列详情，选集身份由 guid/parent 表达。
        self.assertEqual(data["item"]["title"], "声生不息 第三季")
        self.assertEqual(data["item"]["season_number"], 3)
        self.assertEqual(data["item"]["episode_number"], 4)
        self.assertEqual(data["item"]["parent_guid"],
                         appmod._line_season_guid(GUID, FIXED_LINE, 3))
        self.assertEqual(data["guid"],
                         appmod._line_item_guid(GUID, FIXED_LINE, 3, 3, episode=True))
        with patch.object(appmod.history, "get", return_value=None):
            web_resp = appmod._vod_play_info(
                line_item, clientmod.Client(kind="web"), None)
        web_data = json.loads(web_resp.body)["data"]
        self.assertEqual(web_data["type"], "Episode")
        self.assertEqual(web_data["item"]["title"], "第4期上")
        self.assertEqual(web_data["item"]["episode_number"], 4)
        ep_guid = appmod._line_item_guid(GUID, FIXED_LINE, 3, 3, episode=True)
        detail_resp = appmod._vod_line_episode_detail(ep_guid,
                                                      clientmod.Client(kind="web"))
        detail = json.loads(detail_resp.body)["data"]
        self.assertEqual(detail["title"], "第4期上")
        self.assertEqual(detail["season_number"], 3)
        self.assertEqual(detail["episode_number"], 4)
        self.assertEqual(detail["parent_guid"],
                         appmod._line_season_guid(GUID, FIXED_LINE, 3))


if __name__ == "__main__":
    unittest.main()
