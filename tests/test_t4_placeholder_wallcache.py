#!/usr/bin/env python3
"""T4 首墙占位卡 + 墙缓存落盘降压回归（2026-12-22 用户授权，第十四节）。

T4：探测未出结论首墙出不可播占位卡、开关关回旧行为、已命中出真卡不
出占位、未命中不出占位、占位不进快照落盘、缓存命中路径也排探测。
落盘：trailing 防抖合并+max_delay 封顶、gzip 同路径魔数兼容旧明文、
内容未变跳过写、回滚明文可读。
"""
import gzip
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "proxy"))

import app as appmod
import t4_wall

SOURCE = {"id": "t4_demo", "name": "云霄T4", "kind": "t4", "enabled": True}
BRIEF = {"guid": "og-cms-1", "title": "两京十五日", "year": "2026",
         "type": "TV", "poster": "https://img.example.com/p.jpg"}


class FakeConfig:
    def __init__(self, cfg=None, sources=(SOURCE,)):
        self._cfg = {"t4_library_enabled": True,
                     "t4_wall_placeholder_enabled": True}
        self._cfg.update(cfg or {})
        self._sources = list(sources)

    def get(self):
        return dict(self._cfg)

    def peek(self):
        return self._cfg

    def enabled_sources(self):
        return list(self._sources)


class T4PlaceholderTest(unittest.TestCase):
    def setUp(self):
        t4_wall.reset()
        self.cfg = FakeConfig()
        self._patches = [
            patch.object(appmod, "config", self.cfg),
            patch.object(appmod, "_t4_wall_probe_client",
                         return_value=object()),
            # kick 不真起探测（无事件循环也会自退），这里只验尾行投影
            patch.object(t4_wall, "kick", return_value=True),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in self._patches:
            p.stop()
        t4_wall.reset()

    def test_pending_source_gets_unplayable_placeholder(self):
        rows = appmod._t4_wall_tail_rows(dict(BRIEF), 0, "og-cms-1")
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertTrue(appmod._is_t4_placeholder(row))
        self.assertEqual(row["can_play"], 0)
        self.assertEqual(row["media_guid"], "")
        self.assertEqual(row["play_item_guid"], "")
        self.assertIn("探测中", row["title"])

    def test_pending_guid_detail_is_answered_locally(self):
        guid = appmod._T4_PENDING_PREFIX + "og-cms-1:t4_demo"
        with patch.object(appmod.store, "get_title_by_guid",
                          return_value=dict(BRIEF)):
            response = appmod._t4_pending_detail(
                guid, SimpleNamespace(headers={}))
        data = json.loads(response.body)["data"]
        self.assertEqual(data["can_play"], 0)
        self.assertEqual(data["media_guid"], "")
        self.assertEqual(data["play_item_guid"], "")
        self.assertIn("探测中", data["title"])
        self.assertIn("后台确认", data["overview"])

    def test_placeholder_switch_off_is_legacy(self):
        self.cfg._cfg["t4_wall_placeholder_enabled"] = False
        rows = appmod._t4_wall_tail_rows(dict(BRIEF), 0, "og-cms-1")
        self.assertEqual(rows, [])

    def test_negative_conclusion_no_placeholder(self):
        t4_wall._remember("og-cms-1", "t4_demo", None)
        rows = appmod._t4_wall_tail_rows(dict(BRIEF), 0, "og-cms-1")
        self.assertEqual(rows, [])

    def test_pending_sources_excludes_concluded(self):
        self.assertEqual(len(t4_wall.pending_sources(self.cfg, "og-cms-1")), 1)
        t4_wall._remember("og-cms-1", "t4_demo", None)
        self.assertEqual(t4_wall.pending_sources(self.cfg, "og-cms-1"), [])

    def test_cache_projection_kicks_probe_and_adds_placeholder(self):
        cached = [{"guid": "row1", "title": "源｜片", "can_play": 1}]
        with patch.object(appmod.store, "get_title_by_guid",
                          return_value=dict(BRIEF)):
            rows, pending = appmod._wall_rows_with_t4(
                "og-cms-1", cached, "两京十五日")
        self.assertTrue(pending)
        self.assertEqual(len(rows), 2)
        self.assertTrue(appmod._is_t4_placeholder(rows[-1]))

    def test_cache_projection_strips_stale_placeholder(self):
        stale = appmod._t4_wall_placeholder_card(dict(BRIEF), SOURCE,
                                                 "og-cms-1")
        t4_wall._remember("og-cms-1", "t4_demo", None)  # 已确认无此片
        with patch.object(appmod.store, "get_title_by_guid",
                          return_value=dict(BRIEF)):
            rows, pending = appmod._wall_rows_with_t4(
                "og-cms-1", [stale], "两京十五日")
        self.assertFalse(pending)
        self.assertEqual(rows, [])


class WallCachePersistTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "line_folders.json"
        appmod._WALL_CACHE_MEM = None
        appmod._WALL_CACHE_LAST_HASH = None
        appmod._WALL_CACHE_DIRTY = False
        appmod._WALL_CACHE_FIRST_DIRTY = None
        self._old_path = appmod._FOLDERS_WALL_PATH
        appmod._FOLDERS_WALL_PATH = self.path

    def tearDown(self):
        appmod._FOLDERS_WALL_PATH = self._old_path
        appmod._WALL_CACHE_MEM = None
        appmod._WALL_CACHE_LAST_HASH = None
        if appmod._WALL_CACHE_TIMER is not None:
            appmod._WALL_CACHE_TIMER.cancel()
            appmod._WALL_CACHE_TIMER = None
        self.tmp.cleanup()

    def _data(self, n=200):
        now = time.time()
        return {f"og{i}": {"title": f"片{i}", "total": 2, "category": "Movie",
                           "lines": 2, "at": now,
                           "list": [{"guid": f"g{i}_{j}", "title": "源｜片" * 20}
                                    for j in range(2)]}
                for i in range(n)}

    def test_gzip_roundtrip_and_smaller(self):
        data = self._data()
        with patch.object(appmod.config, "peek", return_value={
                "wall_cache_compress_enabled": True}):
            appmod._wall_cache_write_sync(self.path, data)
            blob = self.path.read_bytes()
            self.assertEqual(blob[:2], b"\x1f\x8b")
            self.assertLess(len(blob),
                            len(json.dumps(data).encode()) // 3)
            appmod._WALL_CACHE_MEM = None
            loaded = appmod._wall_cache_load()
        self.assertEqual(len(loaded), 200)

    def test_legacy_plaintext_still_loads(self):
        data = self._data(3)
        self.path.write_text(json.dumps(data, ensure_ascii=False), "utf-8")
        loaded = appmod._wall_cache_load()
        self.assertEqual(len(loaded), 3)

    def test_rollback_writes_plaintext(self):
        data = self._data()
        with patch.object(appmod.config, "peek", return_value={
                "wall_cache_compress_enabled": False}):
            appmod._wall_cache_write_sync(self.path, data)
        blob = self.path.read_bytes()
        self.assertNotEqual(blob[:2], b"\x1f\x8b")
        self.assertEqual(len(json.loads(blob.decode())), 200)

    def test_unchanged_content_skips_write(self):
        data = self._data(5)
        with patch.object(appmod.config, "peek", return_value={}):
            appmod._wall_cache_write_sync(self.path, data)
            mtime = self.path.stat().st_mtime_ns
            time.sleep(0.02)
            appmod._wall_cache_write_sync(self.path, data)
        self.assertEqual(self.path.stat().st_mtime_ns, mtime)

    def test_trailing_debounce_merges_burst(self):
        cfg = {"wall_cache_write_delay_sec": 0.25,
               "wall_cache_write_max_delay_sec": 5.0}
        with patch.object(appmod.config, "peek", return_value=cfg), \
                patch.object(appmod, "_wall_cache_flush") as flush:
            for _ in range(10):
                appmod._wall_cache_schedule_write()
                time.sleep(0.05)
            # 持续更新期间不应触发（trailing），静默后只触发一次
            self.assertEqual(flush.call_count, 0)
            time.sleep(0.45)
            self.assertEqual(flush.call_count, 1)

    def test_max_delay_caps_wait(self):
        cfg = {"wall_cache_write_delay_sec": 5.0,
               "wall_cache_write_max_delay_sec": 0.3}
        with patch.object(appmod.config, "peek", return_value=cfg), \
                patch.object(appmod, "_wall_cache_flush") as flush:
            appmod._wall_cache_schedule_write()
            time.sleep(0.15)
            appmod._wall_cache_schedule_write()  # 重置 trailing 但封顶不变
            time.sleep(0.35)
            self.assertEqual(flush.call_count, 1)

    def test_placeholder_stripped_from_snapshot(self):
        placeholder = {"guid": appmod._T4_PENDING_PREFIX + "og:t4_demo",
                       "title": "探测中", "can_play": 0}
        real = {"guid": "row1", "title": "源｜片", "can_play": 1}
        with patch.object(appmod, "_wall_cache_enabled", return_value=True):
            appmod._wall_cache_put("og1", "片", 2, [real, placeholder],
                                   "Movie", lines=1)
        rec = appmod._wall_cache_load()["og1"]
        self.assertEqual([r["guid"] for r in rec["list"]], ["row1"])
        self.assertEqual(rec["total"], 1)

    def test_write_params_clamped(self):
        with patch.object(appmod.config, "peek", return_value={
                "wall_cache_write_delay_sec": 999,
                "wall_cache_write_max_delay_sec": 1}):
            delay, max_delay, _c = appmod._wall_cache_write_params()
        self.assertEqual(delay, 30.0)
        self.assertEqual(max_delay, 1.0)  # 独立封顶，不被 delay 抬高


if __name__ == "__main__":
    unittest.main()
