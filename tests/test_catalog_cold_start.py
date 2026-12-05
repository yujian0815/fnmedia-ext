"""冷启动 play/info：独立库卡片未进 store 时的有界等待回归。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import app as appmod  # noqa: E402


class ColdStartCatalogBriefTests(unittest.IsolatedAsyncioTestCase):
    async def test_waits_until_catalog_warm_and_returns_brief(self):
        brief = {"guid": "g-cold", "title": "冷启动片"}
        with patch.object(appmod, "_BOOT_MONO", appmod._clock.monotonic()), \
                patch.object(appmod.catalog, "routes_stale", return_value=True), \
                patch.object(appmod, "_remember_catalog_brief",
                             side_effect=[None, None, brief]) as remember:
            got = await appmod._cold_start_catalog_brief("g-cold", timeout=2.0)
        self.assertEqual(got, brief)
        self.assertEqual(remember.call_count, 3)

    async def test_timeout_returns_none(self):
        with patch.object(appmod, "_BOOT_MONO", appmod._clock.monotonic()), \
                patch.object(appmod.catalog, "routes_stale", return_value=True), \
                patch.object(appmod, "_remember_catalog_brief",
                             return_value=None):
            got = await appmod._cold_start_catalog_brief("g-miss", timeout=0.0)
        self.assertIsNone(got)

    async def test_no_wait_after_boot_window(self):
        with patch.object(appmod, "_BOOT_MONO",
                          appmod._clock.monotonic() - 1000), \
                patch.object(appmod, "catalog") as cat, \
                patch.object(appmod, "_remember_catalog_brief") as remember:
            got = await appmod._cold_start_catalog_brief("g-warm")
        self.assertIsNone(got)
        remember.assert_not_called()
        cat.routes_stale.assert_not_called()


if __name__ == "__main__":
    unittest.main()
