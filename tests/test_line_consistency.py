"""固定线路一致性：关闭竞速后尊重显式线路，固定线路卡绝不静默换线。

用户报「当前播放的线路跟显示的线路不一致」：线路墙是固定点选身份，任何自动
竞速/静默提速/抓流失败换线都会让画面来自另一条线，而线路菜单仍高亮点选线。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from starlette.requests import Request

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import app as appmod
import config


def _req(query: str) -> Request:
    return Request({"type": "http", "method": "GET",
                    "path": "/v/online/mg/preset.m3u8",
                    "query_string": query.encode(),
                    "headers": [(b"user-agent", b"Mozilla/5.0 trimemedia-web Chrome")],
                    "app": appmod.app})


class FixedLineNoFailoverTests(unittest.IsolatedAsyncioTestCase):
    async def test_fixed_line_probe_failure_keeps_selected_line(self):
        target = {"online_guid": "og", "line": "lzi::lzm3u8", "index": 0,
                  "title": "空枪", "ep_title": "第1集", "_fixed_line": True}
        find = AsyncMock(return_value={"line": "baofeng::bfzym3u8"})
        with patch.object(appmod, "_probe_target", new=AsyncMock(return_value=False)), \
                patch.object(appmod, "_find_playable", new=find), \
                patch.object(appmod, "_mark_line_bad") as mark:
            out = await appmod._ensure_playable(target, _req(""), auto=True)
        self.assertIs(out, target)
        self.assertEqual(out["line"], "lzi::lzm3u8")
        find.assert_not_awaited()
        mark.assert_called_once_with(target)


class PresetRespectsExplicitLineTests(unittest.IsolatedAsyncioTestCase):
    async def test_racing_off_keeps_user_selected_line_in_master(self):
        picked = {"online_guid": "og", "line": "lzi::lzm3u8", "index": 0,
                  "url": "https://cms.test/lzi.m3u8", "title": "空枪",
                  "ep_title": "第1集"}
        other = {"online_guid": "og", "line": "baofeng::bfzym3u8", "index": 0,
                 "url": "https://cms.test/bf.m3u8", "title": "空枪",
                 "ep_title": "第1集"}
        with patch.object(appmod, "_pick_episode", return_value=picked), \
                patch.object(appmod, "_dodge_known_bad", side_effect=lambda p, r: p), \
                patch.object(appmod.store, "target_lines", return_value=[other, picked]), \
                patch.object(appmod, "remembered_fast_line",
                             return_value="baofeng::bfzym3u8"), \
                patch.object(appmod, "_fastest_on", return_value=False), \
                patch.object(appmod, "_pansou_available", return_value=False), \
                patch.object(appmod, "_warm_preset_lines"):
            resp = await appmod.hls_preset(
                "mg", _req("line=lzi%3A%3Alzm3u8&auto=1&index=0"))
        body = resp.body.decode()
        self.assertIn("line=lzi%3A%3Alzm3u8", body)
        self.assertNotIn("baofeng", body)
        self.assertNotIn("auto=1", body)

    async def test_fixed_line_never_takes_champion_even_if_racing_on(self):
        picked = {"online_guid": "og", "line": "lzi::lzm3u8", "index": 0,
                  "url": "https://cms.test/lzi.m3u8", "title": "空枪",
                  "ep_title": "第1集", "_fixed_line": True}
        other = {"online_guid": "og", "line": "baofeng::bfzym3u8", "index": 0,
                 "url": "https://cms.test/bf.m3u8", "title": "空枪",
                 "ep_title": "第1集"}
        with patch.object(appmod, "_pick_episode", return_value=picked), \
                patch.object(appmod, "_dodge_known_bad", side_effect=lambda p, r: p), \
                patch.object(appmod.store, "target_lines", return_value=[other, picked]), \
                patch.object(appmod, "remembered_fast_line",
                             return_value="baofeng::bfzym3u8"), \
                patch.object(appmod, "_fastest_on", return_value=True), \
                patch.object(appmod, "_pansou_available", return_value=False), \
                patch.object(appmod, "_warm_preset_lines"):
            resp = await appmod.hls_preset(
                "mg", _req("line=lzi%3A%3Alzm3u8&auto=1&index=0"))
        body = resp.body.decode()
        self.assertIn("line=lzi%3A%3Alzm3u8", body)
        self.assertNotIn("baofeng", body)
        self.assertNotIn("auto=1", body)


class CatalogFixedRecoveryTests(unittest.TestCase):
    def test_catalog_brief_recovers_raw_line_card(self):
        brief = {"guid": "og", "title": "寂静之地2", "type_name": "科幻片",
                 "lines": {"jjm3u8": [{"url": "https://cdn.test/jjm3u8/index.m3u8",
                                       "m3u8": True}]}}
        mg = appmod._line_item_guid("og", "jjm3u8", 0)
        with patch.object(appmod.store, "get_title_by_guid", return_value=None), \
                patch.object(appmod.catalog, "find_brief_by_guid",
                             return_value=brief), \
                patch.object(appmod.store, "resolve_episode", return_value=None):
            target = appmod._fixed_media_target(
                mg, _req("line=jjm3u8&index=0"))
        self.assertIsNotNone(target)
        self.assertEqual(target["line"], "jjm3u8")
        self.assertTrue(target["_fixed_line"])
        self.assertTrue(target["m3u8"])
        self.assertIn("jjm3u8/index.m3u8", target["url"])

    def test_recovered_media_guid_keeps_line_headers(self):
        target = {"online_guid": "og", "line": "jjm3u8", "index": 0,
                  "url": "https://cdn.test/jjm3u8/index.m3u8",
                  "headers": {"Referer": "https://caiji.jjzyapi.com/"},
                  "_fixed_line": True, "_catalog_recovered": True}
        appmod._CATALOG_MEDIA_TARGETS["mg-alias"] = target
        try:
            with patch.object(appmod, "_fixed_media_target", return_value=None):
                got = appmod._pick_episode(
                    "mg-alias", _req("line=jjm3u8&index=0"))
        finally:
            appmod._CATALOG_MEDIA_TARGETS.pop("mg-alias", None)
        self.assertIsNotNone(got)
        self.assertEqual(got["line"], "jjm3u8")
        self.assertEqual(got["headers"]["Referer"], "https://caiji.jjzyapi.com/")

    def test_recovered_line_is_first_quality(self):
        target = {"online_guid": "og", "line": "jjm3u8", "index": 0,
                  "url": "https://cdn.test/jjm3u8/index.m3u8",
                  "m3u8": True, "label": "jjm3u8", "_fixed_line": True}
        with patch.object(appmod, "_line_choices", return_value=[
                {"line": "custom_95b7509422::xiguam3u8", "m3u8": True,
                 "label": "影院•西瓜"}]):
            quals = appmod._qualities(target)
        self.assertEqual(quals[0]["resolution"], "jjm3u8")
        self.assertEqual(quals[0]["bitrate"],
                         appmod._line_bitrate("jjm3u8"))


class DirectFixedLineTests(unittest.IsolatedAsyncioTestCase):
    async def _redirect(self, target):
        with patch.object(appmod, "_await_pending_chart",
                          new=AsyncMock(return_value=None)), \
                patch.object(appmod.store, "resolve_media_guid", return_value=target), \
                patch.object(appmod, "_ensure_playable",
                             new=AsyncMock(return_value=target)), \
                patch.object(appmod, "_autofail_on", return_value=True):
            return await appmod.direct_proxy(
                "mg", _req("line=lzi%3A%3Alzm3u8&index=0"))

    async def test_fixed_direct_hls_redirect_has_no_auto(self):
        target = {"online_guid": "og", "line": "lzi::lzm3u8", "index": 0,
                  "url": "https://cms.test/lzi.m3u8", "_fixed_line": True}
        resp = await self._redirect(target)
        self.assertEqual(resp.status_code, 302)
        location = resp.headers["location"]
        self.assertIn("line=lzi%3A%3Alzm3u8", location)
        self.assertNotIn("auto=1", location)

    async def test_non_fixed_direct_hls_redirect_keeps_auto(self):
        target = {"online_guid": "og", "line": "lzi::lzm3u8", "index": 0,
                  "url": "https://cms.test/lzi.m3u8"}
        resp = await self._redirect(target)
        self.assertEqual(resp.status_code, 302)
        self.assertIn("auto=1", resp.headers["location"])


class RacingDefaultOffTests(unittest.TestCase):
    def test_default_racing_is_off(self):
        self.assertIs(config.DEFAULTS["line_fastest"], False)

    def test_auto_paths_are_guarded_by_fastest_switch(self):
        src = (Path(__file__).resolve().parents[1] / "proxy" / "app.py").read_text(
            encoding="utf-8")
        self.assertIn('if _auto_start and _fastest_on() and not picked.get("_fixed_line"):', src)
        self.assertIn('if auto_play and _fastest_on() and not _p.get("_fixed_line") \\', src)
        self.assertIn('if auto_play and _fastest_on() and not _p.get("_fixed_line"):', src)
        self.assertIn('if _autofail_on() and not _p.get("_fixed_line"):', src)


if __name__ == "__main__":
    unittest.main()
