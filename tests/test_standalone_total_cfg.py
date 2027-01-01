"""#155：独立库固定条数可配置（管理台 + 校验上限），不影响播放策略。"""
from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import admin_ui
import app as appmod
import catalog
import config as cfgmod


class _StubConfig:
    """接管 config.save，避免测试写到真实 state。"""

    def __init__(self):
        self.saved: dict = {}

    def get(self):
        return {"standalone_fixed_total": 240}

    def peek(self):
        return self.get()

    def save(self, patch: dict) -> None:
        self.saved = dict(patch)


class StandaloneTotalConfigTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.cfg = _StubConfig()
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=appmod.app),
            base_url="http://media.example.com")
        self.addAsyncCleanup(self.client.aclose)
        self.patcher = patch.object(appmod, "config", self.cfg)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    async def test_accepts_custom_total(self):
        r = await self.client.post("/v/api/ext/config",
                                   json={"standalone_fixed_total": 5000})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.cfg.saved.get("standalone_fixed_total"), 5000)

    async def test_clamps_to_supported_range(self):
        r = await self.client.post("/v/api/ext/config",
                                   json={"standalone_fixed_total": 99999})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.cfg.saved.get("standalone_fixed_total"), 20000)
        r = await self.client.post("/v/api/ext/config",
                                   json={"standalone_fixed_total": -5})
        self.assertEqual(self.cfg.saved.get("standalone_fixed_total"), 0)

    async def test_zero_means_unlimited(self):
        r = await self.client.post("/v/api/ext/config",
                                   json={"standalone_fixed_total": 0})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.cfg.saved.get("standalone_fixed_total"), 0)


class StandaloneTotalAdminUiTests(unittest.TestCase):
    def _library_section(self) -> str:
        html = admin_ui.ADMIN_HTML
        start = html.index('id="page-library"')
        end = html.find('<section class="page', start + 1)
        return html[start:end if end >= 0 else len(html)]

    def test_control_exists_once_in_library_page(self):
        section = self._library_section()
        self.assertEqual(section.count('id="standaloneTotal"'), 1)
        self.assertIn('max="20000"', section)
        self.assertIn("0 = 不限制", section)

    def test_control_reads_and_saves_config(self):
        html = admin_ui.ADMIN_HTML
        self.assertIn('$("standaloneTotal").value=(CFG.standalone_fixed_total', html)
        self.assertIn("body.standalone_fixed_total=Math.max(0,Math.min(20000,", html)


class StandaloneFixedTotalReaderTests(unittest.TestCase):
    def test_fixed_total_from_config(self):
        with patch.object(cfgmod, "config") as cfg:
            cfg.peek.return_value = {"standalone_fixed_total": 500}
            self.assertEqual(catalog._standalone_fixed_total(), 500)
            cfg.peek.return_value = {"standalone_fixed_total": 0}
            self.assertEqual(catalog._standalone_fixed_total(), 0)
            cfg.peek.return_value = {"standalone_fixed_total": "800"}
            self.assertEqual(catalog._standalone_fixed_total(), 800)


if __name__ == "__main__":
    unittest.main()
