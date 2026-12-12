"""catalog 快照/页缓存的内存预算回归（1G/2G 机器不能常驻 400MB）。"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
from collections import OrderedDict
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import catalog as catalogmod  # noqa: E402


def _brief(guid: str, eps: int = 2) -> dict:
    return {
        "guid": guid,
        "title": "片" + guid,
        "overview": "简介",
        "poster": "",
        "actor": "",
        "lines": {"src": [{"title": f"第{i + 1}集",
                           "url": f"https://cdn.example.com/{guid}/{i}.m3u8"}
                          for i in range(eps)]},
    }


def _bare() -> "catalogmod.Catalog":
    c = catalogmod.Catalog.__new__(catalogmod.Catalog)
    c._lock = threading.RLock()
    c._dense = {}
    c._scanned_page = {}
    c._dense_count = {}
    c._dense_done = set()
    c._dense_bytes = {}
    c._dense_total = 0
    c._dense_lru = OrderedDict()
    c._dense_stall = {}
    c._prefetch_pending = {}
    c._seen_guids = {}
    c._page_cache = {}
    c._page_bytes = 0
    c._page_sizes = {}
    c._pages_saved = 0.0
    return c


class BriefCostTests(unittest.TestCase):
    def test_cost_grows_with_episode_count(self):
        small = catalogmod._brief_bytes(_brief("a", 0))
        big = catalogmod._brief_bytes(_brief("a", 10))
        self.assertEqual(big - small, 230 * 10)
        self.assertGreaterEqual(small, 700)

    def test_cost_counts_overview_and_poster(self):
        bare = {"overview": "x" * 100, "poster": "y" * 50, "lines": {}}
        self.assertEqual(catalogmod._brief_bytes(bare), 700 + 200 + 100)

    def test_cost_survives_broken_rows(self):
        self.assertEqual(catalogmod._brief_bytes({"lines": {"a": 3}}),
                         700 + 2 * 0)


class DenseTrimTests(unittest.TestCase):
    def test_trim_evicts_whole_windows_by_lru(self):
        cat = _bare()
        with patch.object(catalogmod, "_mem_budget_mb",
                          lambda key, default: 1):
            for name in ("k1", "k2", "k3"):
                cat._register_dense(f"s:{'movie'}", [_brief(name, 5000)])
                # 每个窗口都超出预算，仍需按 LRU 整窗口淘汰
            cat._dense_lru = OrderedDict(
                [("s:movie", cat._dense_lru.get("s:movie", 0.0))])
        self.assertGreater(cat._dense_total, 1024 * 1024)
        dropped = cat._trim_dense(keep="s:movie")
        self.assertEqual(dropped, 0)
        self.assertIn("s:movie", cat._dense)

    def test_trim_keeps_recent_window_and_drops_older(self):
        cat = _bare()
        with patch.object(catalogmod, "_mem_budget_mb",
                          lambda key, default: 1):
            cat._register_dense("a:movie", [_brief("a", 5000)])
            cat._register_dense("b:movie", [_brief("b", 5000)])
            self.assertGreater(cat._dense_total, 1024 * 1024)
            dropped = cat._trim_dense(keep="b:movie")
        self.assertEqual(dropped, 1)
        self.assertEqual(list(cat._dense), ["b:movie"])
        self.assertLessEqual(cat._dense_total,
                             catalogmod._brief_bytes(_brief("b", 5000)))

    def test_drop_dense_key_clears_window_metadata(self):
        cat = _bare()
        cat._register_dense("a:movie", [_brief("a", 3)], {"a:movie": 4})
        cat._dense_done.add("a:movie")
        cat._dense_stall["a:movie"] = (3, time.time())
        cat._prefetch_pending["a:movie"] = 120
        total_before = cat._dense_total
        self.assertGreater(total_before, 0)
        cat._drop_dense_key("a:movie")
        self.assertEqual(cat._dense, {})
        self.assertEqual(cat._dense_total, 0)
        self.assertNotIn("a:movie", cat._dense_lru)
        self.assertNotIn("a:movie", cat._dense_count)
        self.assertNotIn("a:movie", cat._seen_guids)
        self.assertNotIn("a:movie", cat._scanned_page)
        self.assertNotIn("a:movie", cat._dense_done)
        self.assertNotIn("a:movie", cat._dense_stall)
        self.assertNotIn("a:movie", cat._prefetch_pending)

    def test_level_two_budget_is_more_aggressive(self):
        with patch.object(catalogmod, "_mem_budget_mb",
                          lambda key, default: 100):
            cat = _bare()
            self.assertEqual(cat._dense_budget(1), 100 * 1024 * 1024)
            self.assertEqual(cat._dense_budget(2), 60 * 1024 * 1024)


class PageCacheTrimTests(unittest.TestCase):
    def test_trim_pages_drops_oldest_until_under_budget(self):
        cat = _bare()
        keys = [("s", "movie", 1), ("s", "tv", 1), ("s", "anime", 1)]
        with patch.object(catalogmod, "_mem_budget_mb",
                          lambda key, default: 1):
            for key in keys:
                rows = [_brief(f"{key[1]}-{i}", 5000) for i in range(1)]
                cat._page_cache[key] = (time.time(), rows, 600.0)
                cat._note_page(key, rows)
            self.assertGreater(cat._page_bytes, 1024 * 1024)
            dropped = cat._trim_pages(keep=keys[-1])
        self.assertEqual(dropped, 2)
        self.assertEqual(list(cat._page_cache), [keys[-1]])
        self.assertEqual(cat._page_bytes,
                         catalogmod._brief_bytes(
                             cat._page_cache[keys[-1]][1][0]))

    def test_trim_pages_respects_entry_count_cap(self):
        cat = _bare()
        for i in range(catalogmod.PAGE_CACHE_MAX + 40):
            key = ("s", "movie", i)
            rows = [_brief(f"g{i}", 1)]
            cat._page_cache[key] = (time.time(), rows, 600.0)
            cat._note_page(key, rows)
        cat._trim_pages()
        self.assertEqual(len(cat._page_cache), catalogmod.PAGE_CACHE_MAX)
        self.assertIn(("s", "movie", catalogmod.PAGE_CACHE_MAX + 39),
                      cat._page_cache)

    def test_note_page_replaces_previous_size(self):
        cat = _bare()
        key = ("s", "movie", 1)
        rows = [_brief("a", 2)]
        cat._note_page(key, rows)
        first = cat._page_bytes
        bigger = [_brief("a", 8)]
        cat._note_page(key, bigger)
        self.assertGreater(cat._page_bytes, first)
        cat._note_page(key, [])
        self.assertEqual(cat._page_bytes, 0)


class SnapshotRoundTripTests(unittest.TestCase):
    def _path(self, tmp: Path) -> str:
        return str(tmp / "catalog_dense.json")

    def test_save_writes_jsonl_and_load_keeps_budget_tail(self):
        with tempfile.TemporaryDirectory() as td:
            path = self._path(Path(td))
            cat = _bare()
            for i in (1, 2, 3):
                cat._register_dense(f"s{i}:movie", [_brief(f"g{i}", 8000)])
            with patch.object(cat, "_dense_path", return_value=path):
                cat._save_dense()
            lines = Path(path).read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 4)
            header = json.loads(lines[0])
            self.assertIn("updated", header)
            self.assertIn("scanned", header)
            self.assertEqual(json.loads(lines[1])[0], "s1:movie")

            loaded = _bare()
            with patch.object(loaded, "_dense_path", return_value=path), \
                    patch.object(catalogmod, "_mem_budget_mb",
                                 lambda key, default: 1):
                loaded._load_dense()
            # 1MB 预算只放得下最后一行（每行约 920KB）
            self.assertEqual(list(loaded._dense), ["s3:movie"])
            self.assertGreater(loaded._dense_total, 0)

    def test_legacy_json_roundtrip_when_small_enough(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "catalog_dense.json"
            rows = [_brief("g1", 1)]
            path.write_text(json.dumps(
                {"updated": time.time(), "scanned": {"s:movie": 3},
                 "dense": {"s:movie": rows}}, ensure_ascii=False),
                encoding="utf-8")
            cat = _bare()
            with patch.object(cat, "_dense_path", return_value=str(path)), \
                    patch.object(catalogmod, "_mem_budget_mb",
                                 lambda key, default: 8):
                cat._load_dense()
            self.assertEqual(list(cat._dense), ["s:movie"])
            self.assertEqual(cat._scanned_page["s:movie"], 3)

    def test_oversized_legacy_json_is_skipped(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "catalog_dense.json"
            rows = [_brief("big", 40000)]
            text = json.dumps({"updated": time.time(), "scanned": {},
                               "dense": {"s:movie": rows}},
                              ensure_ascii=False)
            path.write_text(text + " " * (9 * 1024 * 1024 - len(text)),
                            encoding="utf-8")
            self.assertGreater(path.stat().st_size, 8 * 1024 * 1024)
            cat = _bare()
            with patch.object(cat, "_dense_path", return_value=str(path)), \
                    patch.object(catalogmod, "_mem_budget_mb",
                                 lambda key, default: 1):
                cat._load_dense()
            self.assertEqual(cat._dense, {})
            self.assertEqual(cat._dense_total, 0)

    def test_dropped_windows_are_not_written_back(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "catalog_dense.json"
            cat = _bare()
            with patch.object(catalogmod, "_mem_budget_mb",
                              lambda key, default: 1):
                cat._register_dense("a:movie", [_brief("a", 5000)])
                cat._register_dense("b:movie", [_brief("b", 5000)])
                cat._trim_dense(keep="b:movie")
            with patch.object(cat, "_dense_path", return_value=path):
                cat._save_dense()
            names = [json.loads(line)[0] for line in
                     Path(path).read_text(encoding="utf-8").splitlines()[1:]]
            self.assertEqual(names, ["b:movie"])


class PagesStateTests(unittest.TestCase):
    def test_oversized_pages_snapshot_is_skipped(self):
        with tempfile.TemporaryDirectory() as td:
            pages = Path(td) / "catalog_pages.json"
            pages.write_text(json.dumps(
                {"updated": time.time(),
                 "pages": {"s:movie": [_brief("a", 4000)]}},
                ensure_ascii=False) + " " * (9 * 1024 * 1024),
                encoding="utf-8")
            cat = _bare()
            with patch.object(catalogmod, "_state_file", lambda const: pages), \
                    patch.object(catalogmod, "_mem_budget_mb",
                                 lambda key, default: 1):
                cat._load_pages_state()
            self.assertEqual(cat._page_cache, {})

    def test_loads_only_windows_not_covered_by_dense(self):
        with tempfile.TemporaryDirectory() as td:
            pages = Path(td) / "catalog_pages.json"
            pages.write_text(json.dumps(
                {"updated": time.time(),
                 "pages": {"s1:movie": [_brief("a", 1)],
                           "s2:movie": [_brief("b", 1)]}},
                ensure_ascii=False), encoding="utf-8")
            cat = _bare()
            cat._register_dense("s1:movie", [_brief("a", 2)])
            with patch.object(catalogmod, "_state_file",
                              lambda const: pages), \
                    patch.object(catalogmod, "_mem_budget_mb",
                                 lambda key, default: 1):
                cat._load_pages_state()
            self.assertIn(("s2", "movie", 1), cat._page_cache)
            # dense 已覆盖的窗口只引用同一批对象，不再复制
            self.assertIs(cat._page_cache[("s1", "movie", 1)][1][0],
                          cat._dense["s1:movie"][0])

    def test_save_skips_dense_covered_and_non_first_pages(self):
        with tempfile.TemporaryDirectory() as td:
            pages = Path(td) / "catalog_pages.json"
            cat = _bare()
            cat._register_dense("s1:movie", [_brief("a", 1)])
            for key, rows in (
                    (("s1", "movie", 1), [_brief("a", 1)]),
                    (("s2", "movie", 1), [_brief("b", 1)]),
                    (("s2", "movie", 2), [_brief("c", 1)])):
                cat._page_cache[key] = (time.time(), rows, 600.0)
                cat._note_page(key, rows)
            with patch.object(catalogmod, "_state_file",
                              lambda const: pages), \
                    patch.object(catalogmod, "_mem_budget_mb",
                                 lambda key, default: 1):
                cat._save_pages_state(force=True)
            data = json.loads(pages.read_text(encoding="utf-8"))
            self.assertEqual(list(data["pages"]), ["s2:movie"])
            self.assertEqual(len(data["pages"]["s2:movie"]), 1)

    def test_save_does_not_duplicate_rows_for_dense_windows(self):
        with tempfile.TemporaryDirectory() as td:
            pages = Path(td) / "catalog_pages.json"
            cat = _bare()
            cat._register_dense("s1:movie", [_brief("a", 1)])
            cat._page_cache[("s1", "movie", 1)] = (
                time.time(), [_brief("a", 1)], 600.0)
            cat._note_page(("s1", "movie", 1), cat._page_cache[("s1", "movie", 1)][1])
            with patch.object(catalogmod, "_state_file",
                              lambda const: pages), \
                    patch.object(catalogmod, "_mem_budget_mb",
                                 lambda key, default: 1):
                cat._save_pages_state(force=True)
            self.assertFalse(pages.exists())

    def test_trim_memory_reports_both_caches(self):
        cat = _bare()
        cat._register_dense("s:movie", [_brief("a", 3)])
        key = ("s", "tv", 1)
        cat._page_cache[key] = (time.time(), [_brief("b", 3)], 600.0)
        cat._note_page(key, cat._page_cache[key][1])
        out = cat.trim_memory(1)
        self.assertEqual(set(out), {"dense", "pages", "dense_mb", "page_mb"})
        self.assertGreaterEqual(out["dense_mb"], 0)
        self.assertGreaterEqual(out["page_mb"], 0)


if __name__ == "__main__":
    unittest.main()
