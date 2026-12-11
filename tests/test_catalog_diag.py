"""海量四库建库诊断（GitHub #141）。

用户常反馈「开了海量四库开关却在影视里看不到四张库卡」。实际原因是分类
路由为空：只有苹果CMS接口的资源站能建海量四库，TVBox/心魔/drpy 订阅源
不参与。这里保证诊断能给出可执行的原因，而不是一直显示「建库中…」。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import app as appmod


def _status(routes=0, refreshing=False, pct=0, error="", ok_cats=0):
    cats = {cat: {"routes": routes if cat == "movie" else 0}
            for cat, _t, _c in appmod.catalogmod.CATALOG_CATEGORIES}
    return {"updated_at": 0,
            "refresh": {"refreshing": refreshing, "pct": pct,
                        "ok_cats": ok_cats, "error": error},
            "categories": cats}


class CatalogDiagTests(unittest.TestCase):
    def diag(self, sources, status):
        with patch.object(appmod.config, "enabled_sources",
                          return_value=sources), \
                patch.object(appmod.catalog, "status", return_value=status):
            return appmod._catalog_diag()

    def test_cms_source_counted(self):
        srcs = [{"id": "c1", "api": "https://a.test/api.php/provide/vod/"},
                {"id": "g1", "api": "guard-native://guard-X", "guard_native": True},
                {"id": "x1", "api": "xinmo://abc", "xinmo": True},
                {"id": "d1", "api": "https://d.test/api", "drpy": True}]
        d = self.diag(srcs, _status())
        self.assertEqual(d["cms_sources"], 1)
        self.assertIn("分类路由尚未建立", d["reason"])
        self.assertIn("立即重建", d["reason"])

    def test_no_cms_source_explains_tvbox(self):
        srcs = [{"id": "g1", "api": "guard-native://guard-X", "guard_native": True},
                {"id": "x1", "api": "xinmo://abc", "xinmo": True}]
        d = self.diag(srcs, _status())
        self.assertEqual(d["cms_sources"], 0)
        self.assertIn("苹果CMS", d["reason"])
        self.assertIn("TVBox", d["reason"])

    def test_routes_present_no_reason(self):
        d = self.diag([{"id": "c1", "api": "https://a.test/api.php/provide/vod/"}],
                      _status(routes=6))
        self.assertEqual(d["reason"], "")
        self.assertEqual(d["routes"], 6)

    def test_refreshing_reason(self):
        d = self.diag([], _status(refreshing=True, pct=37))
        self.assertTrue(d["refreshing"])
        self.assertIn("37%", d["reason"])

    def test_refresh_error_surfaced(self):
        d = self.diag([{"id": "c1", "api": "https://a.test/api.php/provide/vod/"}],
                      _status(error="建库未完成（超时或被取消）"))
        self.assertIn("建库未完成", d["reason"])


if __name__ == "__main__":
    unittest.main()
