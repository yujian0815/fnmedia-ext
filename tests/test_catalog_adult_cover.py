#!/usr/bin/env python3
"""Aggregate category covers must never use adult/source posters (#198)."""
from __future__ import annotations

import os
import sys
import threading
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "proxy"))

import catalog as catalogmod


class CatalogAdultCoverTests(unittest.TestCase):
    def setUp(self):
        self.cat = object.__new__(catalogmod.Catalog)
        self.cat._lock = threading.RLock()
        self.cat._page_cache = {}
        self.cat._dense = {
            self.cat._scope_key(catalogmod.AGG_SCOPE, "anime"): [
                {"guid": "safe", "title": "普通动漫", "poster": "safe.jpg",
                 "catalog_cat": "anime", "catalog_source": "normal"},
                {"guid": "adult-title", "title": "某里番合集",
                 "poster": "adult1.jpg", "catalog_cat": "anime",
                 "catalog_source": "normal"},
                {"guid": "adult-source", "title": "普通标题",
                 "poster": "adult2.jpg", "catalog_cat": "anime",
                 "catalog_source": "adult-source"},
                {"guid": "adult-cat", "title": "动漫",
                 "poster": "adult3.jpg", "catalog_cat": "adult",
                 "catalog_source": "normal"},
            ],
        }
        self.cat._source_by_id = lambda sid: (
            {"id": "adult-source", "adult": True}
            if sid == "adult-source" else
            {"id": str(sid), "adult": False})

    def test_aggregate_cover_skips_adult_entries(self):
        briefs = self.cat.cached_page_briefs("anime", 8)
        self.assertEqual([b["guid"] for b in briefs], ["safe"])
        self.assertEqual(self.cat.cached_page_posters("anime", 8), ["safe.jpg"])

    def test_standalone_scope_keeps_its_own_posters(self):
        self.cat._dense[
            self.cat._scope_key("adult-source", "anime")] = [
            {"guid": "own", "title": "里番", "poster": "own.jpg",
             "catalog_cat": "anime", "catalog_source": "adult-source"}]
        briefs = self.cat.cached_page_briefs("anime", 8, "adult-source")
        self.assertEqual([b["guid"] for b in briefs], ["own"])


if __name__ == "__main__":
    unittest.main()
