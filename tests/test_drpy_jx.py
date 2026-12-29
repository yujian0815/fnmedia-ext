#!/usr/bin/env python3
"""DRPY rules that need TVBox jx/parse page handling (#193)."""
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "proxy"))

import app as appmod


class DrpyJxTest(unittest.IsolatedAsyncioTestCase):
    source = {"id": "drpy-sub-x", "name": "企鹅｜X", "drpy": True,
              "api": "drpy://sub/x.js"}

    def config(self):
        return SimpleNamespace(all_sources=lambda: [self.source])

    async def test_jx_page_is_marked_unsupported(self):
        picked = {
            "url": "https://v.qq.com/x/cover/mzc0020062b3p6v/r4102ph2iie.html",
            "play_from": "drpy-sub-x:正片",
            "line": "drpy-sub-x::企鹅｜X",
            "drpy": True,
        }
        page = {"parse": 0, "jx": 1,
                "url": "https://v.qq.com/x/cover/mzc0020062b3p6v/r4102ph2iie.html"}
        with patch.object(appmod, "config", self.config()), \
                patch.object(appmod.providers, "_drpy_site",
                             return_value={"ext": "x"}), \
                patch.object(appmod.netutil, "run_playback_source",
                             AsyncMock(return_value=page)):
            ok = await appmod._resolve_drpy(picked)
        self.assertFalse(ok)
        self.assertTrue(picked["drpy_unsupported"])
        self.assertFalse(picked["drpy"])
        self.assertIn("jx", picked["drpy_error"])
        response = appmod._drpy_unsupported_response(picked)
        self.assertEqual(response.status_code, 503)
        self.assertIn("jx", response.body.decode())

    async def test_direct_drpy_result_still_resolves(self):
        picked = {"url": "vid", "play_from": "drpy-sub-x:正片",
                  "line": "drpy-sub-x::正片", "drpy": True}
        direct = {"parse": 0, "jx": 0,
                  "url": "https://cdn.test/playlist.m3u8",
                  "header": {"User-Agent": "Mozilla/5.0"}}
        with patch.object(appmod, "config", self.config()), \
                patch.object(appmod.providers, "_drpy_site",
                             return_value={"ext": "x"}), \
                patch.object(appmod.netutil, "run_playback_source",
                             AsyncMock(return_value=direct)):
            ok = await appmod._resolve_drpy(picked)
        self.assertTrue(ok)
        self.assertFalse(picked.get("drpy"))
        self.assertNotIn("drpy_unsupported", picked)
        self.assertEqual(picked["url"], "https://cdn.test/playlist.m3u8")
        self.assertTrue(picked["m3u8"])


if __name__ == "__main__":
    unittest.main()
