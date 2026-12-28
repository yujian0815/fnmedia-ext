"""Legacy Python station endpoints: list/probe only legacy py:// sources."""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import app as appmod  # noqa: E402


class _Request:
    def __init__(self, payload=None):
        self.payload = payload or {}

    async def json(self):
        return self.payload


class LegacyPysourceTests(unittest.IsolatedAsyncioTestCase):
    async def test_list_only_exposes_legacy_py_sources(self):
        sources = [
            {"id": "py-abc", "name": "legacy", "api": "py://abc",
             "enabled": True, "pyspider": True, "drpy": True, "kind": "py"},
            {"id": "pyspider-sub-x", "name": "remote",
             "api": "pyspider://pyspider-sub-x", "enabled": True,
             "pyspider": True},
        ]
        with patch.object(appmod.config, "all_sources", return_value=sources), \
                patch.object(appmod._pyspider, "available", return_value=True), \
                patch.object(appmod._pyspider, "_python", return_value="python3"), \
                patch.object(appmod._pyspider, "list_scripts", return_value=[]):
            resp = await appmod.pysource_list()
        data = json.loads(resp.body)
        rows = data["data"]["sources"]
        self.assertEqual([r["id"] for r in rows], ["py-abc"])
        self.assertEqual(rows[0]["key"], "abc")

    async def test_probe_runs_search_with_default_keyword(self):
        source = {"id": "py-abc", "name": "legacy", "api": "py://abc",
                  "pyspider": True}
        seen = {}

        def fake_probe(path, keyword=""):
            seen.update(path=path, keyword=keyword)
            return {"ok": True, "classes": 2, "search": 1, "search_ok": True,
                    "keyword": keyword, "error": ""}

        with patch.object(appmod.config, "all_sources", return_value=[source]), \
                patch.object(appmod._pyspider, "script_path",
                             return_value="/tmp/fake.py"), \
                patch.object(appmod.os.path, "isfile", return_value=True), \
                patch.object(appmod._pyspider, "probe", side_effect=fake_probe):
            resp = await appmod.pysource_probe(_Request({"id": "py-abc"}))
        data = json.loads(resp.body)
        self.assertEqual(seen, {"path": "/tmp/fake.py", "keyword": "庆余年"})
        self.assertTrue(data["data"]["search_ok"])
        self.assertEqual(data["data"]["search"], 1)
        self.assertEqual(data["data"]["keyword"], "庆余年")

    async def test_probe_honors_custom_keyword(self):
        source = {"id": "py-abc", "name": "legacy", "api": "py://abc",
                  "pyspider": True}
        seen = {}

        def fake_probe(path, keyword=""):
            seen["keyword"] = keyword
            return {"ok": True, "classes": 1, "search": 0, "search_ok": True,
                    "keyword": keyword, "error": ""}

        with patch.object(appmod.config, "all_sources", return_value=[source]), \
                patch.object(appmod._pyspider, "script_path",
                             return_value="/tmp/fake.py"), \
                patch.object(appmod.os.path, "isfile", return_value=True), \
                patch.object(appmod._pyspider, "probe", side_effect=fake_probe):
            resp = await appmod.pysource_probe(_Request(
                {"id": "py-abc", "keyword": "哈利·波特"}))
        data = json.loads(resp.body)
        self.assertEqual(seen["keyword"], "哈利·波特")
        self.assertEqual(data["data"]["keyword"], "哈利·波特")
        self.assertEqual(data["data"]["search"], 0)

    async def test_subscription_source_gets_engine_guidance(self):
        source = {"id": "pyspider-sub-x", "name": "remote",
                  "api": "pyspider://pyspider-sub-x", "pyspider": True}
        with patch.object(appmod.config, "all_sources", return_value=[source]):
            resp = await appmod.pysource_probe(_Request({"id": "pyspider-sub-x"}))
        self.assertEqual(resp.status_code, 400)
        data = json.loads(resp.body)
        self.assertIn("引擎管理", data["msg"])


if __name__ == "__main__":
    unittest.main()
