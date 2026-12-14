"""T4 源手动新增/编辑（引擎页“新增 T4 源”）的离线契约。"""
from __future__ import annotations
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))
import config as configmod
import t4


API = "https://t4.example.com/api.php/provide/vod"


class FakeRequest:
    def __init__(self, payload):
        self._payload = payload

    async def json(self):
        return self._payload


class ConfigT4ManualTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self._p = patch.object(configmod, "_STATE",
                               Path(self.temp.name) / "config.json")
        self._p.start()
        self.addCleanup(self._p.stop)
        self.config = configmod.Config()

    def _t4(self):
        return [s for s in self.config.all_sources() if s.get("kind") == "t4"]

    def test_add_writes_type4_shape(self):
        ok, sid = self.config.add_t4_source("测试 T4", API, '{"k":1}',
                                            enabled=False, searchable=False,
                                            method="post")
        self.assertTrue(ok, sid)
        self.assertEqual(sid, t4.source_id(API, '{"k":1}'))
        rows = self._t4()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["id"], sid)
        self.assertEqual(row["kind"], "t4")
        self.assertEqual(row["raw_type"], "4")
        self.assertEqual(row["ext"], '{"k":1}')
        self.assertEqual(row["method"], "POST")
        self.assertFalse(row["enabled"])
        self.assertFalse(row["searchable"])
        self.assertFalse(row["builtin"])
        self.assertFalse(row["standalone"])
        self.assertEqual(self.config.get()["sources"][-1]["id"], sid)

    def test_dict_ext_is_serialised(self):
        ok, sid = self.config.add_t4_source("字典 ext", API, {"b": [1, 2]})
        self.assertTrue(ok, sid)
        row = self._t4()[0]
        self.assertEqual(json.loads(row["ext"]), {"b": [1, 2]})
        self.assertEqual(sid, t4.source_id(API, row["ext"]))

    def test_add_rejects_same_api_and_ext(self):
        ok, _ = self.config.add_t4_source("第一个", API)
        self.assertTrue(ok)
        ok2, msg = self.config.add_t4_source("第二个", API)
        self.assertFalse(ok2)
        self.assertIn("已存在", msg)
        self.assertEqual(len(self._t4()), 1)

    def test_same_api_different_ext_is_allowed(self):
        ok, a = self.config.add_t4_source("甲", API, "e1")
        self.assertTrue(ok)
        ok, b = self.config.add_t4_source("乙", API, "e2")
        self.assertTrue(ok)
        self.assertNotEqual(a, b)
        self.assertEqual(len(self._t4()), 2)

    def test_add_rejects_bad_api_and_defaults_name(self):
        ok, msg = self.config.add_t4_source("坏地址", "t4.example.com/api")
        self.assertFalse(ok)
        self.assertIn("http", msg)
        ok, sid = self.config.add_t4_source("", API)
        self.assertTrue(ok, sid)
        self.assertEqual(self._t4()[0]["name"], "t4.example.com")

    def test_rename_keeps_id(self):
        ok, sid = self.config.add_t4_source("原名", API)
        self.assertTrue(ok)
        ok, newid = self.config.update_t4_source(sid, name="新名字")
        self.assertTrue(ok, newid)
        self.assertEqual(newid, sid)
        row = self._t4()[0]
        self.assertEqual(row["name"], "新名字")
        self.assertEqual(row["api"], API)

    def test_ext_change_rebuilds_id(self):
        ok, sid = self.config.add_t4_source("原名", API)
        self.assertTrue(ok)
        ok, newid = self.config.update_t4_source(sid, ext='{"x":2}')
        self.assertTrue(ok, newid)
        self.assertNotEqual(newid, sid)
        self.assertEqual(newid, t4.source_id(API, '{"x":2}'))
        ids = {s["id"] for s in self._t4()}
        self.assertEqual(ids, {newid})
        self.assertEqual(self._t4()[0]["name"], "原名")

    def test_update_flags_and_method(self):
        ok, sid = self.config.add_t4_source("原名", API)
        self.assertTrue(ok)
        ok, _ = self.config.update_t4_source(sid, searchable=False, method="POST")
        self.assertTrue(ok)
        row = self._t4()[0]
        self.assertFalse(row["searchable"])
        self.assertEqual(row["method"], "POST")

    def test_update_rejects_missing_and_builtin(self):
        ok, msg = self.config.update_t4_source("t4_nope", name="x")
        self.assertFalse(ok)
        self.assertIn("不存在", msg)
        cfg = self.config.get()
        cfg["sources"].append({"id": "t4_builtin", "name": "内置", "api": API,
                               "kind": "t4", "builtin": True})
        self.config.save({"sources": cfg["sources"]})
        ok, msg = self.config.update_t4_source("t4_builtin", api=API + "/2")
        self.assertFalse(ok)
        self.assertIn("内置", msg)

    def test_update_rejects_duplicate_combination(self):
        ok, a = self.config.add_t4_source("A", API, "e1")
        self.assertTrue(ok)
        ok, b = self.config.add_t4_source("B", API, "e2")
        self.assertTrue(ok)
        ok, msg = self.config.update_t4_source(b, ext="e1")
        self.assertFalse(ok)
        self.assertIn("已存在", msg)
        self.assertEqual({s["id"] for s in self._t4()}, {a, b})


class ApiT4ManualTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self._p = patch.object(configmod, "_STATE",
                               Path(self.temp.name) / "config.json")
        self._p.start()
        self.addCleanup(self._p.stop)
        import app as appmod
        self.appmod = appmod
        self.cfg = configmod.Config()
        self._p2 = patch.object(appmod, "config", self.cfg)
        self._p2.start()
        self.addCleanup(self._p2.stop)

    async def test_add_endpoint_accepts_t4(self):
        from fastapi.responses import JSONResponse
        req = FakeRequest({"kind": "t4", "name": "接口新增", "api": API,
                           "ext": "", "method": "POST", "searchable": False})
        out = await self.appmod.ext_source_add(req)
        self.assertNotIsInstance(out, JSONResponse)
        self.assertEqual(out["code"], 0)
        sid = out["data"]["id"]
        self.assertEqual(sid, t4.source_id(API, None))
        row = next(s for s in self.cfg.all_sources() if s["id"] == sid)
        self.assertEqual(row["kind"], "t4")
        self.assertEqual(row["method"], "POST")
        self.assertFalse(row["searchable"])

    async def test_add_endpoint_duplicate_is_400(self):
        from fastapi.responses import JSONResponse
        ok, _ = self.cfg.add_t4_source("先有", API)
        self.assertTrue(ok)
        out = await self.appmod.ext_source_add(FakeRequest(
            {"kind": "t4", "name": "重复", "api": API}))
        self.assertIsInstance(out, JSONResponse)
        self.assertEqual(out.status_code, 400)

    async def test_update_endpoint_edits_ext_and_name(self):
        ok, sid = self.cfg.add_t4_source("旧名", API, "old")
        self.assertTrue(ok)
        out = await self.appmod.ext_source_update(FakeRequest(
            {"id": sid, "name": "新名", "ext": "new", "searchable": False}))
        newid = out["data"]["id"]
        self.assertNotEqual(newid, sid)
        row = next(s for s in self.cfg.all_sources() if s["id"] == newid)
        self.assertEqual(row["name"], "新名")
        self.assertEqual(row["ext"], "new")
        self.assertFalse(row["searchable"])

    async def test_update_endpoint_rename_only_keeps_id(self):
        ok, sid = self.cfg.add_t4_source("旧名", API)
        self.assertTrue(ok)
        out = await self.appmod.ext_source_update(FakeRequest(
            {"id": sid, "name": "只改名"}))
        self.assertEqual(out["data"]["id"], sid)
        row = next(s for s in self.cfg.all_sources() if s["id"] == sid)
        self.assertEqual(row["name"], "只改名")

    async def test_update_endpoint_missing_source_404(self):
        from fastapi.responses import JSONResponse
        out = await self.appmod.ext_source_update(FakeRequest(
            {"id": "t4_missing", "name": "x"}))
        self.assertIsInstance(out, JSONResponse)
        self.assertEqual(out.status_code, 404)


if __name__ == "__main__":
    unittest.main()
