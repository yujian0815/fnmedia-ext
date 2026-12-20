"""issue #130：空白配置的引导资源站与“添加源立即建库”回归。"""
from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "proxy"))

import app as appmod  # noqa: E402
import config as cfgmod  # noqa: E402
import providers  # noqa: E402

BOOT_IDS = [s["id"] for s in providers.BOOTSTRAP_SOURCES]


class _Req:
    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


class BootstrapConfigTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        patches = [
            mock.patch.object(cfgmod, "_STATE", self.tmp / "config.json"),
        ]
        if hasattr(providers, "sync_drpy_remote_sources"):
            patches.append(mock.patch.object(providers, "sync_drpy_remote_sources",
                                             lambda: {}))
        if hasattr(providers, "refresh_guard_native_sources"):
            patches.append(mock.patch.object(providers, "refresh_guard_native_sources",
                                             lambda: set()))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def _ids(self):
        return [s["id"] for s in cfgmod.config.all_sources()]

    def test_fresh_install_seeds_working_cms(self):
        cfgmod.config.load()
        rows = {s["id"]: s for s in cfgmod.config.all_sources()}
        for sid in BOOT_IDS:
            self.assertIn(sid, rows)
            self.assertTrue(rows[sid]["enabled"])
            self.assertTrue(rows[sid]["builtin"])
            self.assertTrue(rows[sid]["api"].startswith("https://"))

    def test_existing_cms_is_not_duplicated(self):
        cfgmod.config.save({"sources": [{
            "id": "custom_mine", "name": "我的源",
            "api": "https://mine.example/api.php/provide/vod",
            "enabled": True, "builtin": False}], "removed_ids": []})
        cfgmod.config.load()
        ids = self._ids()
        self.assertIn("custom_mine", ids)
        for sid in BOOT_IDS:
            self.assertNotIn(sid, ids)

    def test_xsrc_only_still_gets_bootstrap(self):
        # 全新完整版只有未配置的小雅（xsrc），不能算“已有可用 CMS”。
        cfgmod.config.save({"sources": [{
            "id": "xiaoya", "name": "小雅网盘", "api": "catvod://xiaoya",
            "enabled": True, "catvod": True, "xsrc": True, "builtin": True}],
            "removed_ids": []})
        cfgmod.config.load()
        for sid in BOOT_IDS:
            self.assertIn(sid, self._ids())

    def test_removed_bootstrap_stays_removed(self):
        cfgmod.config.save({"sources": [], "removed_ids": [BOOT_IDS[0]]})
        cfgmod.config.load()
        self.assertNotIn(BOOT_IDS[0], self._ids())
        self.assertIn(BOOT_IDS[1], self._ids())

    def test_restore_hidden_bootstrap(self):
        cfgmod.config.load()
        ok, _ = cfgmod.config.remove_source(BOOT_IDS[0])
        self.assertTrue(ok)
        cfgmod.config.load()
        self.assertNotIn(BOOT_IDS[0], self._ids())
        ok, _ = cfgmod.config.restore_builtin(BOOT_IDS[0])
        self.assertTrue(ok)
        self.assertIn(BOOT_IDS[0], self._ids())


class SourceAddRefreshTests(unittest.TestCase):
    def test_adding_cms_refreshes_routes_immediately(self):
        calls = []

        class _Cfg:
            def add_source(self, *args, **kwargs):
                return True, "custom_x"

        with mock.patch.object(appmod, "config", _Cfg()), \
                mock.patch.object(appmod, "_schedule_routes_refresh",
                                  lambda: calls.append(1)):
            out = asyncio.run(appmod.ext_source_add(
                _Req({"name": "新源", "api": "https://x.example/api.php",
                      "enabled": True})))
        self.assertEqual(out["code"], 0)
        self.assertEqual(calls, [1])


if __name__ == "__main__":
    unittest.main()
