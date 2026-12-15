#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""#157 管理台「测试豆瓣」结论要可诊断。

豆瓣被限流/软封禁时返回 200 + 空数组，旧实现把它和真正的网络故障都报成
「豆瓣连接失败」，用户无法判断原因。这里锁定 probe() 的四种结论分类
（ok / empty / http / network）与端点的提示文案。
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "proxy"))

import douban  # noqa: E402


class _Resp:
    def __init__(self, status, payload=None):
        self.status_code = status
        self._payload = payload

    def json(self):
        return self._payload


class _Cli:
    """最小 httpx.Client 替身：只用到上下文管理与 get。"""

    def __init__(self, resp=None, exc=None):
        self._resp = resp
        self._exc = exc

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def get(self, url, headers=None):
        if self._exc is not None:
            raise self._exc
        return self._resp


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self._patches = [
            mock.patch.object(douban, "_throttle", lambda: None),
            mock.patch.object(douban, "_proxy", lambda: ""),
            mock.patch.object(douban, "_EMPTY_STREAK", [0]),
            mock.patch.object(douban, "_COOLDOWN_UNTIL", [0.0]),
        ]
        for p in self._patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in self._patches])

    def _run(self, client):
        with mock.patch.object(douban, "_new_client", lambda *a, **k: client):
            return douban.probe()

    def test_ok_when_rows_returned(self):
        info = self._run(_Cli(_Resp(200, [{"title": "盗梦空间", "id": "3541415"}])))
        self.assertTrue(info["ok"])
        self.assertEqual(info["reason"], "ok")
        self.assertEqual(info["rows"], 1)
        self.assertEqual(info["status"], 200)

    def test_empty_200_is_throttled_not_network(self):
        info = self._run(_Cli(_Resp(200, [])))
        self.assertFalse(info["ok"])
        self.assertEqual(info["reason"], "empty")
        self.assertEqual(info["rows"], 0)
        # 空结果计入熔断计数，连续多次后暂停重试
        self.assertEqual(douban._EMPTY_STREAK[0], 1)

    def test_http_error_reported_with_status(self):
        info = self._run(_Cli(_Resp(403, None)))
        self.assertFalse(info["ok"])
        self.assertEqual(info["reason"], "http")
        self.assertEqual(info["status"], 403)
        self.assertIn("403", info["error"])

    def test_network_error_reported(self):
        info = self._run(_Cli(exc=ConnectError("boom")))
        self.assertFalse(info["ok"])
        self.assertEqual(info["reason"], "network")
        self.assertIn("ConnectError", info["error"])

    def test_proxy_fallback_recovers(self):
        direct = _Cli(exc=ConnectError("direct down"))
        proxied = _Cli(_Resp(200, [{"title": "盗梦空间", "id": "1"}]))
        def _factory(proxy=""):
            return proxied if proxy else direct

        with mock.patch.object(douban, "_proxy", lambda: "http://127.0.0.1:7890"), \
                mock.patch.object(douban, "_new_client", _factory):
            info = douban.probe()
        self.assertTrue(info["ok"])
        self.assertEqual(info["via"], "proxy")

    def test_cooldown_left_is_reported(self):
        import time
        with mock.patch.object(douban, "_COOLDOWN_UNTIL",
                               [time.time() + 120]):
            info = self._run(_Cli(_Resp(200, [])))
        self.assertGreater(info["cooldown_left"], 60)


class ConnectError(Exception):
    pass


class EndpointTests(unittest.IsolatedAsyncioTestCase):
    """端点把 probe 的分类翻译成人能看懂的结论。"""

    async def _call(self, info):
        import app as appmod
        with mock.patch.object(douban, "probe", lambda: info), \
                mock.patch.object(douban, "enabled", lambda: True):
            return await appmod.ext_douban_test(None)

    async def test_ok_message_has_count(self):
        out = await self._call({"ok": True, "reason": "ok", "rows": 3,
                                "elapsed_ms": 120, "status": 200})
        self.assertEqual(out["code"], 0)
        self.assertIn("3 条", out["msg"])
        self.assertIn("120ms", out["msg"])

    async def test_empty_message_mentions_throttle(self):
        out = await self._call({"ok": False, "reason": "empty", "rows": 0,
                                "elapsed_ms": 90, "status": 200,
                                "cooldown_left": 0})
        self.assertEqual(out["code"], 1)
        self.assertIn("限流", out["msg"])
        self.assertNotIn("不可达", out["msg"])

    async def test_empty_message_shows_cooldown_left(self):
        out = await self._call({"ok": False, "reason": "empty", "rows": 0,
                                "elapsed_ms": 90, "status": 200,
                                "cooldown_left": 240})
        self.assertIn("240 秒", out["msg"])

    async def test_http_message_shows_status(self):
        out = await self._call({"ok": False, "reason": "http", "status": 403,
                                "error": "HTTP 403", "elapsed_ms": 50})
        self.assertIn("HTTP 403", out["msg"])

    async def test_network_message_shows_error(self):
        out = await self._call({"ok": False, "reason": "network",
                                "error": "ConnectTimeout: timed out"})
        self.assertIn("不可达", out["msg"])
        self.assertIn("ConnectTimeout", out["msg"])


class _RoutedCli(_Cli):
    """按 URL 返回不同响应的替身（suggest vs rexxar）。"""

    def __init__(self, by_marker):
        super().__init__()
        self._by = by_marker

    def get(self, url, headers=None):
        for marker, resp in self._by.items():
            if marker in url:
                return resp
        return _Resp(404, None)


class RexxarFallbackTests(unittest.TestCase):
    def setUp(self):
        self._patches = [
            mock.patch.object(douban, "_throttle", lambda: None),
            mock.patch.object(douban, "_proxy", lambda: ""),
            mock.patch.object(douban, "_EMPTY_STREAK", [0]),
            mock.patch.object(douban, "_COOLDOWN_UNTIL", [0.0]),
        ]
        for p in self._patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in self._patches])

    def test_probe_uses_rexxar_when_suggest_throttled(self):
        cli = _RoutedCli({
            "subject_suggest": _Resp(200, []),
            "search/subjects": _Resp(200, {"subjects": {"items": [
                {"target": {"id": "3541415", "title": "盗梦空间", "year": "2010"},
                 "target_id": "3541415", "target_type": "movie"}]}}),
        })
        with mock.patch.object(douban, "_new_client", lambda *a, **k: cli):
            info = douban.probe()
        self.assertTrue(info["ok"])
        self.assertEqual(info["via"], "rexxar")
        self.assertEqual(info["rows"], 1)
        self.assertIn("限流", info["detail"])

    def test_probe_empty_when_both_endpoints_empty(self):
        cli = _RoutedCli({"subject_suggest": _Resp(200, []),
                          "search/subjects": _Resp(200, {"subjects": {"items": []}})})
        with mock.patch.object(douban, "_new_client", lambda *a, **k: cli):
            info = douban.probe()
        self.assertFalse(info["ok"])
        self.assertEqual(info["reason"], "empty")

    def test_fetch_falls_back_to_rexxar(self):
        brief = {"title": "盗梦空间", "year": "2010"}
        calls = {}

        def _search(client, title, kind="movie"):
            calls["kind"] = kind
            return [{"id": "3541415", "title": "盗梦空间", "year": "2010"}]

        with mock.patch.object(douban, "_new_client", lambda *a, **k: _Cli()), \
                mock.patch.object(douban, "_get", lambda *a, **k: []), \
                mock.patch.object(douban, "_rexxar_search", _search), \
                mock.patch.object(douban, "_fetch_by_id",
                                  lambda cli, did: {"title": "盗梦空间", "id": did}), \
                mock.patch.object(douban, "_note_suggest", lambda rows: None):
            data = douban._fetch(brief)
        self.assertEqual(data["id"], "3541415")
        self.assertEqual(calls["kind"], "movie")


if __name__ == "__main__":
    unittest.main()
