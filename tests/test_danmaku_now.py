"""弹幕浮层用的「当前播放」快照接口契约。

浮层 App 只认 `/v/api/ext/danmaku/now`：
- 没播放时返回空 data；
- play/record 上报后带上片名/季集/进度；
- 超过 22 秒没上报视为已停止（playing=false，position 冻结）。
"""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import app as appmod


class DanmakuNowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        appmod._DM_NOW.clear()
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=appmod.app),
            base_url="http://media.example.com")
        self.addAsyncCleanup(self.client.aclose)
        self.addCleanup(appmod._DM_NOW.clear)

    async def test_empty_when_nothing_playing(self):
        r = await self.client.get("/v/api/ext/danmaku/now")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["code"], 0)
        self.assertEqual(body["data"], {})
        self.assertIn("server_time", body)

    async def test_capture_records_title_season_episode(self):
        episode = {"online_guid": "og-1", "index": 2}
        brief = {"title": "庆余年", "season_number": 2}
        with patch.object(appmod.store, "get_episode", return_value=episode), \
                patch.object(appmod.store, "get_title_by_guid", return_value=brief):
            appmod._dm_capture_play("ig-1", {"item_guid": "ig-1", "ts": 120, "duration": 2700})

        r = await self.client.get("/v/api/ext/danmaku/now")
        d = r.json()["data"]
        self.assertEqual(d["title"], "庆余年")
        self.assertEqual(d["season"], 2)
        self.assertEqual(d["episode"], 3)  # index 是 0 基
        self.assertEqual(d["duration"], 2700)
        self.assertTrue(d["playing"])
        self.assertGreaterEqual(d["position"], 120)

    async def test_unknown_episode_is_ignored(self):
        with patch.object(appmod.store, "get_episode", return_value=None), \
                patch.object(appmod.store, "get_title_by_guid", return_value=None):
            appmod._dm_capture_play("nope", {"item_guid": "nope", "ts": 10})
        r = await self.client.get("/v/api/ext/danmaku/now")
        self.assertEqual(r.json()["data"], {})

    async def test_stale_capture_is_not_playing(self):
        appmod._DM_NOW.update({
            "title": "旧片", "season": 0, "episode": 1, "ts": 50.0,
            "duration": 100, "guid": "g", "media_guid": "", "at": time.time() - 60,
        })
        r = await self.client.get("/v/api/ext/danmaku/now")
        d = r.json()["data"]
        self.assertFalse(d["playing"])
        self.assertAlmostEqual(d["position"], 50.0, places=2)


if __name__ == "__main__":
    unittest.main()
