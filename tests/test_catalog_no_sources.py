"""issue #130：没有任何资源站时，建库要给出可操作错误而不是“分类就绪”。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "proxy"))

import catalog as catalogmod  # noqa: E402


class NoSourceRefreshTests(unittest.IsolatedAsyncioTestCase):
    async def test_refresh_without_sources_reports_actionable_error(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"FNM_STATE_DIR": tmp}):
            cat = catalogmod.Catalog()
            status = await cat.refresh_routes([])
            refresh = status["refresh"]
            self.assertEqual(refresh["error"],
                             "未获取到可用分类：请添加或启用资源站")
            self.assertEqual(refresh["done"], 1)
            self.assertEqual(refresh["total"], 1)
            self.assertFalse(refresh["refreshing"])
            self.assertTrue(cat.routes_stale())
            self.assertFalse(
                (Path(tmp) / "catalog_routes.json").exists(),
                "空路由不能覆盖/写入线上可用快照")


if __name__ == "__main__":
    unittest.main()
