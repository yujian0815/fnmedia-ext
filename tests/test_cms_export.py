#!/usr/bin/env python3
"""CMS source export: include URL-subscription CMS sources and support file download."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import app as appmod
import subscriptions


class _FakeConfig:
    def __init__(self, sources):
        self._sources = list(sources)

    def all_sources(self):
        return [dict(s) for s in self._sources]


class CmsExportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        state = Path(self.tmp.name) / "subscriptions.json"
        patcher = patch.object(subscriptions, "_STATE", state)
        patcher.start()
        self.addCleanup(patcher.stop)
        subscriptions.register(
            "https://sub.example/tv", name="订阅",
            lines=[{"name": "订阅 CMS", "api": "https://a.example/api.php",
                    "source_id": "cms-a", "format": "cms", "status": "enabled"}])
        self.sources = [
            {"id": "cms-a", "name": "A", "api": "https://a.example/api.php",
             "enabled": True},
            {"id": "cms-b", "name": "B", "api": "https://b.example/api.php",
             "enabled": True},
            {"id": "guard-x", "name": "G", "api": "guard://X", "guard": True},
        ]

    async def test_export_includes_subscription_cms_sources(self):
        with patch.object(appmod, "config", _FakeConfig(self.sources)):
            out = await appmod.ext_source_export(
                SimpleNamespace(query_params={}))
        self.assertEqual(out["code"], 0)
        names = [s["name"] for s in out["data"]["sources"]]
        self.assertEqual(names, ["A", "B"])

    async def test_export_download_is_attachment(self):
        with patch.object(appmod, "config", _FakeConfig(self.sources)):
            response = await appmod.ext_source_export(
                SimpleNamespace(query_params={"download": "1"}))
        self.assertEqual(response.status_code, 200)
        self.assertIn("attachment", response.headers["content-disposition"])
        self.assertIn("fnmedia-cms-sources.json",
                      response.headers["content-disposition"])
        body = json.loads(response.body)
        self.assertEqual([s["name"] for s in body["sources"]], ["A", "B"])


if __name__ == "__main__":
    unittest.main()
