"""虚拟媒体库清单分组契约：/v/api/ext/libs 的榜单/海量库必须带 group。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import app


class VirtualLibGroupTests(unittest.TestCase):
    def test_chart_and_catalog_rows_expose_groups(self):
        rows = app._virtual_lib_list()
        charts = [r for r in rows if r.get("kind") == "chart"]
        catalogs = [r for r in rows if r.get("kind") == "catalog"]
        self.assertTrue(charts, "应至少返回一个榜单库")
        self.assertTrue(catalogs, "应至少返回一个海量库")
        for row in charts:
            self.assertEqual(row.get("group"), "hot", row.get("key"))
        for row in catalogs:
            self.assertEqual(row.get("group"), "catalog", row.get("key"))


if __name__ == "__main__":
    unittest.main()
