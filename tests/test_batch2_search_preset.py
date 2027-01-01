#!/usr/bin/env python3
"""批2 P1 回归（1.4.78）：搜索进线路墙、preset 首变体、搜索错配、
结果级缓存、T4 占位抑制、集数去重。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "proxy"))

import app as appmod
import config as configmod
import inject as inj
import t4_wall
from starlette.requests import Request


def _brief(guid, title, year="", lines=1, provider="cms", remarks="",
           type_name=""):
    return {"guid": guid, "title": title, "year": year, "remarks": remarks,
            "type_name": type_name, "poster": "", "overview": "",
            "lines": {f"{provider}::line{i}": [{"url": "https://x.test/a.m3u8",
                                                "direct": True}]
                      for i in range(lines)}}


class _FakeConfig:
    def __init__(self, cfg=None):
        self._cfg = {"search_line_wall": True, "sources": [
            {"id": "custom_hg", "name": "红果短剧(Web容器)"},
            {"id": "cms", "name": "普通源"}]}
        self._cfg.update(cfg or {})

    def peek(self):
        return self._cfg

    def get(self):
        return dict(self._cfg)


class SearchLineWallDefaultTests(unittest.TestCase):
    def test_defaults_on(self):
        self.assertTrue(configmod.DEFAULTS["search_line_wall"])

    def test_migration_once_and_rollback_kept(self):
        with tempfile.TemporaryDirectory() as td:
            state = Path(td) / "config.json"
            state.write_text(json.dumps({"search_line_wall": False}),
                             encoding="utf-8")
            with patch.object(configmod, "_STATE", state):
                cfg = configmod.Config()
                self.assertTrue(cfg.peek()["search_line_wall"])
                self.assertTrue(cfg.peek()["search_line_wall_default_v2"])
                cfg.save({"search_line_wall": False})
                cfg2 = configmod.Config()
                self.assertFalse(cfg2.peek()["search_line_wall"])

    def test_search_card_directory_by_default_native_when_off(self):
        brief = _brief("g1", "庆余年", "2024", remarks="全46集")
        with patch.object(appmod, "config", _FakeConfig()):
            card = appmod._search_result_card(dict(brief))
        self.assertEqual(card["type"], "Directory")
        with patch.object(appmod, "config",
                          _FakeConfig({"search_line_wall": False})):
            card = appmod._search_result_card(dict(brief))
        self.assertEqual(card["type"], "TV")


class SearchRankingTests(unittest.TestCase):
    def setUp(self):
        self._patch = patch.object(appmod, "config", _FakeConfig())
        self._patch.start()

    def tearDown(self):
        self._patch.stop()

    def test_year_suffix_variant_below_clean_exact(self):
        rows = appmod._search_order([
            _brief("old", "繁花1990", "1990", lines=3, remarks="全88集"),
            _brief("real", "繁花", "2023", lines=1, remarks="全30集"),
        ], "繁花")
        self.assertEqual([r["guid"] for r in rows], ["real", "old"])

    def test_program_and_short_only_demoted(self):
        rows = appmod._search_order([
            _brief("talk", "流浪地球2访谈", "2023", lines=3),
            _brief("short", "狂飙", "2023", lines=3, provider="custom_hg"),
            _brief("real", "狂飙", "2023", lines=1),
        ], "狂飙")
        self.assertEqual(rows[0]["guid"], "real")
        rows = appmod._search_order([
            _brief("talk", "流浪地球2访谈", "2023", lines=3),
            _brief("real2", "流浪地球2", "2023", lines=1),
        ], "流浪地球2")
        self.assertEqual(rows[0]["guid"], "real2")

    def test_same_title_year_deduped_richest_kept(self):
        rows = appmod._search_order([
            _brief("thin", "三体", "2023", lines=1),
            _brief("rich", "三体", "2023", lines=2),
            _brief("other", "三体", "2024", lines=1),
        ], "三体")
        self.assertEqual([r["guid"] for r in rows], ["rich", "other"])

    def test_yearless_exact_duplicate_dropped_when_one_year(self):
        rows = appmod._search_order([
            _brief("dated", "庆余年", "2019", remarks="已完结"),
            _brief("yearless", "庆余年", "", lines=3, remarks="全46集"),
            _brief("s2", "庆余年第二季", "2024", remarks="全36集"),
        ], "庆余年")
        self.assertEqual([r["guid"] for r in rows], ["dated", "s2"])

    def test_unrelated_long_cjk_query_returns_empty(self):
        rows = appmod._search_order([
            _brief("x", "女人我最大", "2026"),
        ], "不存在的片名xyz")
        self.assertEqual(rows, [])

    def test_wall_cached_rows_short_and_pan_demoted(self):
        rows = appmod._wall_rows_penalty_sort([
            {"title": "黄果短剧｜庆余年"},
            {"title": "优酷资源｜庆余年"},
            {"title": "盘她┃夸父网盘｜庆余年"},
            {"title": "🎞️网盘高清（PanSou）｜庆余年"},
        ])
        self.assertEqual([r["title"].split("｜")[0] for r in rows],
                         ["优酷资源", "黄果短剧", "盘她┃夸父网盘",
                          "🎞️网盘高清（PanSou）"])

    def test_exact_hit_ignores_year_suffix_variant(self):
        self.assertFalse(appmod._exact_query_hit(
            "繁花", [{"title": "繁花1990", "year": "1990"}]))
        self.assertTrue(appmod._exact_query_hit(
            "繁花", [{"title": "繁花", "year": "2023"}]))


class EpisodeCountTests(unittest.TestCase):
    def test_total_remarks_wins_over_merged_lines(self):
        brief = {"title": "庆余年", "remarks": "全46集",
                 "lines": {"a::l": [{"episode_number": i + 1}
                                    for i in range(82)]}}
        self.assertEqual(inj.display_ep_count(brief), 46)

    def test_duplicate_episodes_deduped(self):
        eps = [{"episode_number": i} for i in range(1, 47)]
        brief = {"title": "庆余年", "remarks": "更新至46集",
                 "lines": {"a::l": eps + eps[:36]}}
        self.assertEqual(inj.display_ep_count(brief), 46)


class SearchResultCacheTests(unittest.IsolatedAsyncioTestCase):
    async def test_partial_payload_cached_and_reused(self):
        appmod._search_cache.clear()
        appmod._SEARCH_STABLE.clear()

    async def test_empty_partial_not_reused_while_producer_pending(self):
        """慢源仍在跑时，空首屏缓存不能遮住随后到达的结果。"""
        appmod._search_cache.clear()
        appmod._SEARCH_STABLE.clear()
        empty = appmod.SearchResult({
            "items": [], "complete": False, "partial": True, "final": False,
            "cache_control": "no-store", "refetch": True})
        filled = appmod.SearchResult({
            "items": [_brief("g1", "大将军扛楼养活百万大军", remarks="全80集")],
            "complete": False, "partial": True, "final": False,
            "cache_control": "no-store", "refetch": True})
        calls = []

        async def fake_aggregate(*a, **k):
            calls.append(1)
            return empty if len(calls) == 1 else filled

        key = appmod._aggregate_key("大将军扛楼", "fast")
        missing = object()
        old = appmod._AGG_PROGRESS.get(key, missing)
        appmod._AGG_PROGRESS[key] = {"final": False}
        try:
            with patch.object(appmod, "config", _FakeConfig()), \
                    patch.object(appmod, "_aggregate_briefs", fake_aggregate):
                first = await appmod.online_search("大将军扛楼", None, fast_only=True)
                second = await appmod.online_search("大将军扛楼", None, fast_only=True)
        finally:
            if old is missing:
                appmod._AGG_PROGRESS.pop(key, None)
            else:
                appmod._AGG_PROGRESS[key] = old
            appmod._search_cache.clear()
            appmod._SEARCH_STABLE.clear()
        self.assertEqual(len(calls), 2)
        self.assertEqual(first["items"], [])
        self.assertEqual(len(second["items"]), 1)
        self.assertIn("大将军", str(second["items"][0].get("title") or ""))
        partial = appmod.SearchResult({
            "items": [_brief("g1", "庆余年", "2024", remarks="全46集")],
            "complete": False, "partial": True, "final": False,
            "cache_control": "no-store", "refetch": True})
        calls = []

        async def fake_aggregate(*a, **k):
            calls.append(1)
            return partial

        with patch.object(appmod, "config", _FakeConfig()), \
                patch.object(appmod, "_aggregate_briefs", fake_aggregate):
            first = await appmod.online_search("庆余年", None, fast_only=True)
            second = await appmod.online_search("庆余年", None, fast_only=True)
        self.assertEqual(len(calls), 1)
        self.assertEqual(first["items"][0]["type"], "Directory")
        self.assertEqual(second["items"][0]["guid"],
                         first["items"][0]["guid"])
        appmod._search_cache.clear()
        appmod._SEARCH_STABLE.clear()


def _req(query):
    return Request({"type": "http", "method": "GET",
                    "path": "/v/online/mg/preset.m3u8",
                    "query_string": query.encode(),
                    "headers": [(b"user-agent", b"Mozilla/5.0 Chrome")],
                    "app": appmod.app})


class PresetFirstVariantTests(unittest.IsolatedAsyncioTestCase):
    async def test_fixed_clicked_line_is_first_variant(self):
        picked = {"online_guid": "og", "line": "guangsu::gsm3u8",
                  "index": 0, "url": "https://cms.test/gs.m3u8",
                  "title": "庆余年", "_fixed_line": True}
        pan = {"online_guid": "og", "line": "guard-x::夸克",
               "index": 0, "url": "https://pan.quark.cn/s/abc123",
               "resolve": True, "title": "庆余年"}
        short = {"online_guid": "og", "line": "custom_hg::红果短剧",
                 "index": 0, "url": "https://cms.test/hg.m3u8",
                 "title": "庆余年"}
        with patch.object(appmod, "_pick_episode", return_value=picked), \
                patch.object(appmod, "_dodge_known_bad",
                             side_effect=lambda p, r: p), \
                patch.object(appmod.store, "target_lines",
                             return_value=[pan, short, picked]), \
                patch.object(appmod.store, "get_title_by_guid",
                             return_value={"title": "庆余年",
                                           "type_name": "国产剧"}), \
                patch.object(appmod, "_fastest_on", return_value=False), \
                patch.object(appmod, "_pansou_available", return_value=False), \
                patch.object(appmod, "start_fill_lines"), \
                patch.object(appmod, "_warm_preset_lines"):
            resp = await appmod.hls_preset("mg", _req("index=0"))
        body = resp.body.decode()
        variants = [ln for ln in body.splitlines()
                    if ln.startswith("main.m3u8")]
        self.assertTrue(variants)
        self.assertIn("guangsu", variants[0])

    async def test_no_pick_pan_and_short_not_first(self):
        picked = {"online_guid": "og", "line": "custom_hg::红果短剧",
                  "index": 0, "url": "https://cms.test/hg.m3u8",
                  "title": "狂飙"}
        normal = {"online_guid": "og", "line": "ffzy::ffm3u8",
                  "index": 0, "url": "https://cms.test/ff.m3u8",
                  "title": "狂飙"}
        pan = {"online_guid": "og", "line": "guard-x::夸克",
               "index": 0, "url": "https://pan.quark.cn/s/abc123",
               "resolve": True, "title": "狂飙"}
        with patch.object(appmod, "_pick_episode", return_value=picked), \
                patch.object(appmod, "_dodge_known_bad",
                             side_effect=lambda p, r: p), \
                patch.object(appmod.store, "target_lines",
                             return_value=[pan, picked, normal]), \
                patch.object(appmod.store, "get_title_by_guid",
                             return_value={"title": "狂飙",
                                           "type_name": "国产剧"}), \
                patch.object(appmod, "_fastest_on", return_value=False), \
                patch.object(appmod, "_pansou_available", return_value=False), \
                patch.object(appmod, "_line_pick_of", return_value=""), \
                patch.object(appmod, "start_fill_lines"), \
                patch.object(appmod, "_warm_preset_lines"):
            resp = await appmod.hls_preset("mg", _req("index=0"))
        variants = [ln for ln in resp.body.decode().splitlines()
                    if ln.startswith("main.m3u8")]
        self.assertIn("ffzy", variants[0])


class T4PlaceholderNoiseTests(unittest.TestCase):
    def setUp(self):
        t4_wall.reset()

    def tearDown(self):
        t4_wall.reset()

    def test_consecutive_misses_suppress_placeholder_and_stats(self):
        for i in range(5):
            t4_wall._remember(f"og{i}", "t4_demo", None)
        self.assertTrue(t4_wall.placeholder_suppressed("t4_demo"))
        st = t4_wall.stats()["t4_demo"]
        self.assertEqual(st["probes"], 5)
        self.assertEqual(st["hit_rate"], 0.0)
        t4_wall._remember("ogx", "t4_demo", {"guid": "g"})
        self.assertFalse(t4_wall.placeholder_suppressed("t4_demo"))

    def test_many_pending_collapse_to_one_card(self):
        sources = [{"id": f"t4_{i}", "name": f"源{i}", "kind": "t4",
                    "enabled": True} for i in range(5)]

        class Cfg:
            def get(self):
                return {"t4_library_enabled": True,
                        "t4_wall_placeholder_enabled": True}

            def peek(self):
                return self.get()

            def enabled_sources(self):
                return list(sources)

        brief = {"guid": "og1", "title": "庆余年", "year": "2024",
                 "type": "TV", "poster": ""}
        with patch.object(appmod, "config", Cfg()), \
                patch.object(appmod, "_t4_wall_probe_client",
                             return_value=object()), \
                patch.object(t4_wall, "kick", return_value=True):
            rows = appmod._t4_wall_tail_rows(dict(brief), 0, "og1")
        placeholders = [r for r in rows if appmod._is_t4_placeholder(r)]
        self.assertEqual(len(placeholders), 1)
        self.assertIn("5 个源", placeholders[0]["title"])


if __name__ == "__main__":
    unittest.main()
