"""search_list：官方库转发与在线检索必须并行，而不是串行叠加等待。"""
from __future__ import annotations

import asyncio
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from starlette.requests import Request

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import app as appmod


class SearchListConcurrencyTests(unittest.IsolatedAsyncioTestCase):
    async def test_local_and_online_run_concurrently(self):
        local_started = asyncio.Event()
        online_started = asyncio.Event()
        item = {"guid": "online-1", "title": "并发验证", "media_guid": "m1"}

        async def fake_local(_request):
            local_started.set()
            # 串行实现里在线检索尚未启动，这里会超时失败。
            await asyncio.wait_for(online_started.wait(), timeout=0.6)
            return appmod.Response(
                content='{"code":0,"data":[]}', media_type="application/json")

        async def fake_online(q, client, fast_only=False):
            online_started.set()
            await asyncio.wait_for(local_started.wait(), timeout=0.6)
            return [item]

        req = Request({"type": "http", "method": "GET",
                       "path": "/v/api/v1/search/list",
                       "query_string": "q=并发验证".encode(),
                       "headers": [], "app": appmod.app})
        with patch.object(appmod, "forward_upstream", new=fake_local), \
                patch.object(appmod, "online_search", new=fake_online), \
                patch.object(appmod, "_should_online", return_value=True), \
                patch.object(appmod.vlibs, "account_online_allowed", return_value=True), \
                patch.object(appmod, "src_client", return_value=object()), \
                patch.object(appmod.clientmod, "normalize_cards",
                             side_effect=lambda rows, _client: rows):
            response = await asyncio.wait_for(appmod.search_list(req), timeout=1.5)

        data = json.loads(response.body)["data"]
        titles = [row.get("title") for row in data]
        self.assertIn("并发验证", titles)
        self.assertTrue(local_started.is_set())
        self.assertTrue(online_started.is_set())

    async def test_upstream_error_is_masked_when_online_returns_items(self):
        item = {"guid": "online-1", "title": "信封修复验证", "media_guid": "m1"}

        async def fake_local(_request):
            return appmod.Response(
                content='{"code":5000,"msg":"invalid sign","data":[]}',
                media_type="application/json")

        async def fake_online(q, client, fast_only=False):
            return {"items": [item], "complete": False, "partial": True,
                    "final": False}

        req = Request({"type": "http", "method": "GET",
                       "path": "/v/api/v1/search/list",
                       "query_string": "q=信封修复验证".encode(),
                       "headers": [], "app": appmod.app})
        with patch.object(appmod, "forward_upstream", new=fake_local), \
                patch.object(appmod, "online_search", new=fake_online), \
                patch.object(appmod, "_should_online", return_value=True), \
                patch.object(appmod.vlibs, "account_online_allowed", return_value=True), \
                patch.object(appmod, "src_client", return_value=object()), \
                patch.object(appmod.clientmod, "normalize_cards",
                             side_effect=lambda rows, _client: rows):
            response = await asyncio.wait_for(appmod.search_list(req), timeout=1.5)

        payload = json.loads(response.body)
        self.assertEqual(payload["code"], 0)
        self.assertEqual(payload["msg"], "")
        self.assertEqual([row.get("title") for row in payload["data"]],
                         ["信封修复验证"])

    async def test_upstream_error_drops_invalid_local_items(self):
        item = {"guid": "online-1", "title": "懂片帝结果", "media_guid": "m1"}
        bad_local = [{"guid": "local-bad", "title": "无关成人结果"}]

        async def fake_local(_request):
            return appmod.Response(
                content=json.dumps({"code": 5000, "msg": "invalid sign",
                                    "data": bad_local}),
                media_type="application/json")

        async def fake_online(q, client, fast_only=False):
            return {"items": [item], "complete": False, "partial": True,
                    "final": False}

        req = Request({"type": "http", "method": "GET",
                       "path": "/v/api/v1/search/list",
                       "query_string": "q=现在就出发".encode(),
                       "headers": [], "app": appmod.app})
        with patch.object(appmod, "forward_upstream", new=fake_local), \
                patch.object(appmod, "online_search", new=fake_online), \
                patch.object(appmod, "_should_online", return_value=True), \
                patch.object(appmod.vlibs, "account_online_allowed", return_value=True), \
                patch.object(appmod, "src_client", return_value=object()), \
                patch.object(appmod.clientmod, "normalize_cards",
                             side_effect=lambda rows, _client: rows):
            response = await asyncio.wait_for(appmod.search_list(req), timeout=1.5)

        payload = json.loads(response.body)
        self.assertEqual(payload["code"], 0)
        self.assertEqual([row.get("title") for row in payload["data"]],
                         ["懂片帝结果"])

    async def test_upstream_error_is_preserved_without_online_items(self):
        async def fake_local(_request):
            return appmod.Response(
                content='{"code":5000,"msg":"invalid sign","data":[]}',
                media_type="application/json")

        async def fake_online(q, client, fast_only=False):
            return []

        req = Request({"type": "http", "method": "GET",
                       "path": "/v/api/v1/search/list",
                       "query_string": "q=信封修复验证".encode(),
                       "headers": [], "app": appmod.app})
        with patch.object(appmod, "forward_upstream", new=fake_local), \
                patch.object(appmod, "online_search", new=fake_online), \
                patch.object(appmod, "_should_online", return_value=True), \
                patch.object(appmod.vlibs, "account_online_allowed", return_value=True), \
                patch.object(appmod, "src_client", return_value=object()):
            response = await asyncio.wait_for(appmod.search_list(req), timeout=1.5)

        payload = json.loads(response.body)
        self.assertEqual(payload["code"], 5000)
        self.assertEqual(payload["msg"], "invalid sign")
        self.assertEqual(payload["data"], [])


if __name__ == "__main__":
    unittest.main()
