#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""「驱动」页后端测试：授权口令封印、会话令牌、远程配置包校验与片源登记。

全部离线：配置包用假 fetcher，片源用 FakeStore；FNM_STATE_DIR 指向临时目录，
不写安装位 state。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "proxy"))

import driver_admin as da  # noqa: E402

ENGINE = "http://127.0.0.1:18831"
BUNDLE_URL = ENGINE + "/admin/bundle.json"

TEST_CODE = "qa-seal-code-2026"
TEST_SALT = "00112233445566778899aabbccddeeff"
TEST_ITER = 1000
TEST_HASH = hashlib.pbkdf2_hmac("sha256", TEST_CODE.strip().upper().encode("utf-8"),
                               bytes.fromhex(TEST_SALT), TEST_ITER).hex()
SEAL_ENV = {"FNM_DRIVER_SEAL_SALT": TEST_SALT,
            "FNM_DRIVER_SEAL_HASH": TEST_HASH,
            "FNM_DRIVER_SEAL_ITER": str(TEST_ITER)}


class FakeStore:
    """最小 Store 替身：只实现驱动登记用到的接口。"""

    def __init__(self):
        self.cfg = {"sources": []}

    def get(self):
        return self.cfg

    def all_sources(self):
        return [dict(row) for row in self.cfg["sources"]]

    def save(self, patch):
        for key, value in (patch or {}).items():
            self.cfg[key] = value

    def add_source(self, name, api, enabled=True, standalone=False,
                   cms_style="auto"):
        sid = "custom_" + hashlib.md5(api.strip().encode()).hexdigest()[:10]
        if any(row["id"] == sid or row.get("api") == api
               for row in self.cfg["sources"]):
            return False, "该资源站地址已存在"
        self.cfg["sources"].append({
            "id": sid, "name": name, "api": api, "enabled": bool(enabled),
            "standalone": bool(standalone), "builtin": False})
        return True, sid

    def remove_source(self, sid):
        before = len(self.cfg["sources"])
        self.cfg["sources"] = [row for row in self.cfg["sources"]
                               if row["id"] != sid]
        return (len(self.cfg["sources"]) != before), "ok"


def bundle_bytes(version="7", sites=None):
    body = {"version": version, "kind": "hongguo-engine.driver-bundle",
            "generated_at": 1, "sites": sites if sites is not None else [
                {"id": "hghub", "name": "黄果短剧", "driver": "dx150",
                 "enabled": True, "verified": True,
                 "media_origin_suffixes": ["gwvoos.com", "tjyyjk.cn"]},
                {"id": "zy360", "name": "360资源", "driver": "maccms",
                 "enabled": True, "verified": True,
                 "media_origin_suffixes": ["360zyx.vip"]},
            ]}
    return json.dumps(body, ensure_ascii=False).encode("utf-8")


def fake_fetcher(payload=None, final=BUNDLE_URL):
    raw = bundle_bytes() if payload is None else payload

    def _fetch(url, timeout=None):
        return final, raw

    return _fetch


class DriverAdminTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = {"FNM_STATE_DIR": self.tmp.name}
        env.update(SEAL_ENV)
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        da._SESSIONS.clear()

    def _unlock(self, ip=""):
        data = da.unlock(TEST_CODE, ip=ip)
        self.assertTrue(data["token"])
        return data["token"]

    # ---- 授权口令（发行者封印）与会话 ----
    def test_seal_is_exposed_as_status_without_secrets(self):
        data = da.status("")
        self.assertTrue(data["sealed"])
        self.assertTrue(data["locked"])
        self.assertNotIn("engine_url", data)
        self.assertNotIn("sites", data)
        self.assertNotIn(TEST_CODE, json.dumps(data))
        self.assertNotIn(TEST_HASH, json.dumps(data))

    def test_unlock_accepts_sealed_code_and_normalizes_case(self):
        data = da.unlock(TEST_CODE.lower())
        self.assertTrue(data["token"])
        self.assertFalse(data["status"]["locked"])
        self.assertEqual(data["status"]["sites"], [])
        self.assertIn("engine_url", da.status(data["token"]))

    def test_wrong_code_rejected_then_throttled(self):
        with self.assertRaises(da.DriverAdminError) as ctx:
            da.unlock("wrong-code")
        self.assertEqual(ctx.exception.status, 403)
        for _ in range(4):
            with self.assertRaises(da.DriverAdminError) as ctx:
                da.unlock("wrong-code")
            self.assertEqual(ctx.exception.status, 403)
        with self.assertRaises(da.DriverAdminError) as ctx:
            da.unlock("wrong-code")
        self.assertEqual(ctx.exception.status, 429)
        self.assertEqual(da.unlock(TEST_CODE, ip="10.1.1.1")["status"]["locked"], False)

    def test_passphrase_cannot_be_changed_from_page(self):
        token = self._unlock()
        for kwargs in ({"old": TEST_CODE, "new": "another-pass-1"},
                       {"old": "", "new": "another-pass-1"}):
            with self.assertRaises(da.DriverAdminError) as ctx:
                da.set_pass(token, **kwargs)
            self.assertEqual(ctx.exception.status, 403)
            self.assertIn("授权口令", str(ctx.exception))
        self.assertTrue(da.unlock(TEST_CODE)["token"])

    def test_state_file_never_contains_code_or_hash(self):
        self._unlock()
        raw = (Path(self.tmp.name) / "driver" / "driver_admin.json").read_text("utf-8")
        self.assertNotIn(TEST_CODE, raw)
        self.assertNotIn(TEST_HASH, raw)
        state = json.loads(raw)
        for key in ("pass_hash", "pass_salt", "setup_token", "seal"):
            self.assertNotIn(key, state)

    def test_missing_seal_blocks_unlock(self):
        with mock.patch.dict(os.environ, {"FNM_DRIVER_SEAL_SALT": "",
                                          "FNM_DRIVER_SEAL_HASH": "",
                                          "FNM_DRIVER_SEAL_ITER": ""}):
            with mock.patch.dict(sys.modules, {"driver_license": None}):
                self.assertFalse(da.sealed())
                data = da.status("")
                self.assertFalse(data["sealed"])
                self.assertTrue(data["locked"])
                with self.assertRaises(da.DriverAdminError) as ctx:
                    da.unlock(TEST_CODE)
                self.assertEqual(ctx.exception.status, 503)

    def test_throttle_is_per_ip_and_persisted(self):
        self._unlock(ip="10.0.0.1")
        for _ in range(5):
            with self.assertRaises(da.DriverAdminError):
                da.unlock("nope-nope-1", ip="10.0.0.9")
        with self.assertRaises(da.DriverAdminError) as ctx:
            da.unlock("nope-nope-1", ip="10.0.0.9")
        self.assertEqual(ctx.exception.status, 429)
        self.assertTrue(da.unlock(TEST_CODE, ip="10.0.0.10")["token"])
        state = json.loads((Path(self.tmp.name) / "driver" / "driver_admin.json")
                           .read_text("utf-8"))
        self.assertTrue(all(r[1] == "10.0.0.9" for r in state["fails"]))

    def test_state_dir_is_private(self):
        self._unlock()
        base = Path(self.tmp.name)
        self.assertEqual((base / "driver").stat().st_mode & 0o777, 0o700)
        self.assertEqual((base / "driver" / "driver_admin.json")
                         .stat().st_mode & 0o777, 0o600)

    def test_locked_status_hides_details(self):
        self._unlock()
        locked = da.status("")
        self.assertTrue(locked["locked"])
        self.assertNotIn("engine_url", locked)
        self.assertNotIn("sites", locked)

    # ---- 启用 / 拉取 / 停用 ----
    def test_enable_registers_sources_from_remote_bundle(self):
        token = self._unlock()
        store = FakeStore()
        result = da.enable(token, TEST_CODE, ENGINE, BUNDLE_URL, store=store,
                           fetcher=fake_fetcher())
        self.assertTrue(result["ok"])
        self.assertEqual(result["version"], "7")
        self.assertEqual(len(result["sites"]), 2)
        self.assertEqual(result["registered"], 2)
        self.assertEqual(len(store.cfg["sources"]), 2)
        api = store.cfg["sources"][0]["api"]
        self.assertTrue(api.startswith(ENGINE + "/s/"))
        self.assertTrue(api.endswith("/provide/vod/at/json"))
        state = da.status(token)
        self.assertTrue(state["enabled"])
        self.assertEqual(len(state["source_ids"]), 2)
        self.assertTrue(state["last_pull_ok"])

    def test_enable_requires_same_passphrase(self):
        token = self._unlock()
        with self.assertRaises(da.DriverAdminError) as ctx:
            da.enable(token, "not-the-pass", ENGINE, BUNDLE_URL,
                      store=FakeStore(), fetcher=fake_fetcher())
        self.assertEqual(ctx.exception.status, 403)

    def test_enable_without_token_rejected(self):
        self._unlock()
        with self.assertRaises(da.DriverAdminError) as ctx:
            da.enable("", "driver-pass-1", ENGINE, BUNDLE_URL,
                      store=FakeStore(), fetcher=fake_fetcher())
        self.assertEqual(ctx.exception.status, 401)

    def test_bad_bundle_rejected_and_state_keeps_error(self):
        token = self._unlock()
        store = FakeStore()
        with self.assertRaises(da.DriverAdminError) as ctx:
            da.enable(token, TEST_CODE, ENGINE, BUNDLE_URL, store=store,
                      fetcher=fake_fetcher(payload=b'{"sites": []}'))
        self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(store.cfg["sources"], [])
        state = da.status(token)
        self.assertFalse(state["last_pull_ok"])
        self.assertIn("缺少站点", state["last_error"])

    def test_bundle_with_illegal_site_id_rejected(self):
        token = self._unlock()
        payload = bundle_bytes(sites=[
            {"id": "bad id/..", "name": "x", "enabled": True}])
        with self.assertRaises(da.DriverAdminError) as ctx:
            da.enable(token, TEST_CODE, ENGINE, BUNDLE_URL, store=FakeStore(),
                      fetcher=fake_fetcher(payload=payload))
        self.assertEqual(ctx.exception.status, 400)

    def test_disable_and_reenable_are_reversible(self):
        token = self._unlock()
        store = FakeStore()
        da.enable(token, TEST_CODE, ENGINE, BUNDLE_URL, store=store,
                  fetcher=fake_fetcher())
        result = da.disable(token, store=store)
        self.assertEqual(result["disabled"], 2)
        self.assertTrue(all(not row["enabled"] for row in store.cfg["sources"]))
        self.assertFalse(da.status(token)["enabled"])
        with self.assertRaises(da.DriverAdminError):
            da.pull(token, store=store, fetcher=fake_fetcher())
        again = da.enable(token, TEST_CODE, ENGINE, BUNDLE_URL, store=store,
                          fetcher=fake_fetcher())
        self.assertTrue(again["ok"])
        self.assertTrue(all(row["enabled"] for row in store.cfg["sources"]))
        self.assertTrue(da.status(token)["enabled"])

    def test_private_bundle_host_blocked(self):
        token = self._unlock()
        with self.assertRaises(da.DriverAdminError) as ctx:
            da.enable(token, TEST_CODE, ENGINE, "http://10.0.0.5/bundle.json",
                      store=FakeStore(), fetcher=fake_fetcher())
        self.assertIn("内网", str(ctx.exception))

    def test_bundle_url_must_be_http(self):
        token = self._unlock()
        with self.assertRaises(da.DriverAdminError):
            da.enable(token, TEST_CODE, ENGINE, "file:///etc/passwd",
                      store=FakeStore(), fetcher=fake_fetcher())

    def test_bundle_api_with_private_host_blocked(self):
        token = self._unlock()
        payload = bundle_bytes(sites=[
            {"id": "x1", "name": "内网", "enabled": True,
             "api": "http://192.168.1.2/api.php/provide/vod/at/json"}])
        with self.assertRaises(da.DriverAdminError) as ctx:
            da.enable(token, TEST_CODE, ENGINE, BUNDLE_URL, store=FakeStore(),
                      fetcher=fake_fetcher(payload=payload))
        self.assertIn("内网", str(ctx.exception))

    def test_config_requires_unlocked_session(self):
        token = self._unlock()
        with self.assertRaises(da.DriverAdminError) as ctx:
            da.save_config("", ENGINE, "")
        self.assertEqual(ctx.exception.status, 401)
        data = da.save_config(token, ENGINE, BUNDLE_URL)
        self.assertTrue(data["ok"])
        self.assertEqual(da.status(token)["bundle_url"], BUNDLE_URL)


class AdminPageTests(unittest.TestCase):
    def test_driver_page_markup_present(self):
        import admin_ui
        html = admin_ui.ADMIN_HTML
        self.assertIn('id="page-driver"', html)
        self.assertIn('data-page="driver"', html)
        self.assertIn("/v/api/ext/driver/unlock", html)
        self.assertIn("/v/api/ext/driver/enable", html)
        self.assertIn("driverEnable()", html)
        self.assertIn('id="driverGate"', html)
        self.assertIn("授权口令", html)

    def test_page_has_no_passphrase_setup_flow(self):
        import admin_ui
        html = admin_ui.ADMIN_HTML
        for marker in ("driverSetupToken", "driverNewPass", "driverSetFirstPass",
                       "driverChangePass", "driverPassCard", "setup_token",
                       "初始口令", "修改开启口令"):
            self.assertNotIn(marker, html)


_UI_SOURCE = ROOT / "proxy" / "admin_ui.py"


def _extract_function(name):
    source = _UI_SOURCE.read_text(encoding="utf-8")
    marker = "function " + name + "("
    if name.startswith("async "):
        marker = name + "("
    start = source.find(marker)
    if start < 0:
        raise AssertionError("function %s not found" % name)
    end = source.find("\n}", start)
    if end < 0:
        raise AssertionError("end of %s not found" % name)
    return source[start:end + 2]


@unittest.skipUnless(shutil.which("node"), "node is required")
class DriverPageJsTests(unittest.TestCase):
    """用 Node 执行生产页面里的函数，验证令牌传递与门禁渲染。"""

    def _run(self, script):
        completed = subprocess.run(
            [shutil.which("node"), "-e", script],
            capture_output=True, text=True, timeout=15, check=False)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        lines = [line for line in completed.stdout.splitlines()
                 if line.startswith("__QA__")]
        self.assertEqual(len(lines), 1, completed.stdout + completed.stderr)
        return json.loads(lines[0][len("__QA__"):])

    def test_load_driver_page_passes_unlock_token(self):
        source = _extract_function("async function loadDriverPage")
        script = r'''
const calls = [];
globalThis.DRV_TOKEN = "tok-123";
globalThis.jget = async (url) => { calls.push(url); return {code: 0, data: {locked: false}}; };
globalThis._drvRender = () => {};
''' + source + r'''
loadDriverPage().then(() => {
  console.log("__QA__" + JSON.stringify(calls));
}).catch((error) => { console.error(error); process.exitCode = 2; });
'''
        calls = self._run(script)
        self.assertEqual(calls, ["/v/api/ext/driver/status?token=tok-123"])

    def test_load_driver_page_without_token_has_no_query(self):
        source = _extract_function("async function loadDriverPage")
        script = r'''
const calls = [];
globalThis.DRV_TOKEN = "";
globalThis.jget = async (url) => { calls.push(url); return {code: 0, data: {locked: true}}; };
globalThis._drvRender = () => {};
''' + source + r'''
loadDriverPage().then(() => {
  console.log("__QA__" + JSON.stringify(calls));
}).catch((error) => { console.error(error); process.exitCode = 2; });
'''
        self.assertEqual(self._run(script), ["/v/api/ext/driver/status"])

    def test_gate_renders_first_time_and_unlock_rows(self):
        render = _extract_function("_drvRender")
        fmt = _extract_function("_drvFmt")
        sites = _extract_function("_drvRenderSites")
        site_btn = _extract_function("_drvSiteBtn")
        script = r'''
const els = {};
function el(id){
  if(!els[id]) els[id] = {style:{}, textContent:"", value:"", innerHTML:"",
                          className:"", disabled:false};
  return els[id];
}
globalThis.$ = el;
globalThis.esc = (value) => String(value == null ? "" : value);
globalThis.DRV_DATA = {};
''' + fmt + "\n" + site_btn + "\n" + sites + "\n" + render + r'''
        _drvRender({sealed: false, locked: true, sites: []});
const first = {
  gate: el("driverGate").style.display,
  unlockRow: el("driverUnlockRow").style.display,
  pill: el("driverGatePill").textContent,
  msg: el("driverGateMsg").textContent,
};
_drvRender({sealed: true, locked: true, sites: []});
const hasPass = {
  unlockRow: el("driverUnlockRow").style.display,
  pill: el("driverGatePill").textContent,
};
_drvRender({sealed: true, locked: false, enabled: true, version: "3",
            sites: [{id: "hghub", name: "黄果", driver: "dx150",
                     enabled: true, verified: true,
                     media_origin_suffixes: ["gwvoos.com"]}],
            source_ids: ["custom_1"]});
const unlocked = {
  gate: el("driverGate").style.display,
  panel: el("driverPanel").style.display,
  pill: el("driverPill").textContent,
  counts: el("driverCounts").textContent,
  table: el("driverSites").innerHTML,
};
console.log("__QA__" + JSON.stringify({first, hasPass, unlocked}));
'''
        result = self._run(script)
        self.assertEqual(result["first"]["gate"], "")
        self.assertEqual(result["first"]["unlockRow"], "none")
        self.assertEqual(result["first"]["pill"], "未配置")
        self.assertIn("未配置授权口令", result["first"]["msg"])
        self.assertEqual(result["hasPass"]["unlockRow"], "")
        self.assertEqual(result["hasPass"]["pill"], "未解锁")
        self.assertEqual(result["unlocked"]["gate"], "none")
        self.assertEqual(result["unlocked"]["panel"], "")
        self.assertEqual(result["unlocked"]["pill"], "已启用")
        self.assertEqual(result["unlocked"]["counts"], "1 个站点 / 1 个已登记源")
        self.assertIn("黄果", result["unlocked"]["table"])
        self.assertIn("gwvoos.com", result["unlocked"]["table"])


class DriverSiteOpsTests(DriverAdminTests):
    """站点增删改：经引擎管理接口操作后立刻对齐 fnmedia 源。"""

    # ---- 站点管理（新增 / 修改 / 删除） ----
    def _engine(self, calls, results=None):
        results = results or {}

        def _call(state, path, payload=None):
            calls.append({"path": path, "payload": dict(payload or {}),
                          "state": dict(state)})
            if path in results:
                out = results[path]
                return out(payload) if callable(out) else out
            return {"ok": True, "site": {"id": (payload or {}).get("id")}}

        return _call

    def _enabled(self):
        token = self._unlock()
        store = FakeStore()
        da.enable(token, TEST_CODE, store=store, fetcher=fake_fetcher())
        return token, store

    def test_site_add_requires_enabled_driver(self):
        token = self._unlock()
        with self.assertRaises(da.DriverAdminError) as ctx:
            da.site_add(token, "https://example.com/", store=FakeStore(),
                        fetcher=fake_fetcher())
        self.assertEqual(ctx.exception.status, 409)
        self.assertIn("尚未启用", str(ctx.exception))

    def test_site_ops_use_long_engine_timeout(self):
        """站点新增/修改/校验要实抓页面，必须按 180 秒超时调用引擎。"""
        token, store = self._enabled()
        seen = {}

        def fake(state, path, payload=None, timeout=0):
            seen[path] = timeout
            return {"ok": True,
                    "site": {"id": (payload or {}).get("id") or "hghub"}}

        payload = bundle_bytes(sites=[
            {"id": "hghub", "name": "黄果短剧", "driver": "dx150",
             "enabled": True, "verified": True}])
        fetcher = fake_fetcher(payload=payload)
        original = da._engine_json
        da._engine_json = fake
        try:
            da.site_add(token, "https://new.example.com/", site_id="hghub",
                        store=store, fetcher=fetcher)
            da.site_update(token, "hghub", name="改名", store=store,
                           fetcher=fetcher)
            da.site_verify(token, "hghub", store=store, fetcher=fetcher)
        finally:
            da._engine_json = original
        for path in ("/admin/sites/add", "/admin/sites/update",
                     "/admin/sites/verify"):
            self.assertGreaterEqual(seen[path], 120, path)

    def test_site_add_registers_source_and_saves_engine_token(self):
        token, store = self._enabled()
        calls = []
        payload = bundle_bytes(sites=[
            {"id": "hghub", "name": "黄果短剧", "driver": "dx150",
             "enabled": True, "verified": True},
            {"id": "zy360", "name": "360资源", "driver": "maccms",
             "enabled": True, "verified": True},
            {"id": "newsite", "name": "新站点", "driver": "html",
             "enabled": True, "verified": True},
        ])
        data = da.site_add(token, "https://new.example.com/", name="新站点",
                           site_id="newsite", engine_token="hge-token",
                           store=store, fetcher=fake_fetcher(payload=payload),
                           requester=self._engine(calls))
        self.assertTrue(data["ok"])
        self.assertEqual(len(data["sites"]), 3)
        self.assertEqual(data["registered"], 3)
        self.assertEqual(len(store.get()["sources"]), 3)
        self.assertEqual(calls[0]["path"], "/admin/sites/add")
        self.assertEqual(calls[0]["payload"]["site_id"], "newsite")
        self.assertEqual(calls[0]["payload"]["url"], "https://new.example.com/")
        self.assertEqual(calls[0]["state"]["engine_token"], "hge-token")
        state = da._read()
        self.assertEqual(state["engine_token"], "hge-token")
        self.assertEqual(len(state["source_map"]), 3)
        self.assertIn("newsite", state["source_map"])

    def test_site_update_disables_and_reenables_source(self):
        token, store = self._enabled()
        calls = []
        off = bundle_bytes(sites=[
            {"id": "hghub", "name": "黄果短剧", "driver": "dx150",
             "enabled": True, "verified": True},
            {"id": "zy360", "name": "360资源", "driver": "maccms",
             "enabled": False, "verified": True},
        ])
        da.site_update(token, "zy360", enabled=False, store=store,
                       fetcher=fake_fetcher(payload=off),
                       requester=self._engine(calls))
        rows = {row["api"].split("/s/")[1].split("/")[0]: row
                for row in store.get()["sources"]}
        self.assertFalse(rows["zy360"]["enabled"])
        self.assertTrue(rows["hghub"]["enabled"])
        da.site_update(token, "zy360", enabled=True, store=store,
                       fetcher=fake_fetcher(),
                       requester=self._engine(calls))
        rows = {row["api"].split("/s/")[1].split("/")[0]: row
                for row in store.get()["sources"]}
        self.assertTrue(rows["zy360"]["enabled"])
        self.assertEqual(calls[-1]["payload"]["enabled"], True)

    def test_site_remove_deletes_registered_source(self):
        token, store = self._enabled()
        calls = []
        only_hg = bundle_bytes(sites=[
            {"id": "hghub", "name": "黄果短剧", "driver": "dx150",
             "enabled": True, "verified": True},
        ])
        data = da.site_remove(token, "zy360", store=store,
                              fetcher=fake_fetcher(payload=only_hg),
                              requester=self._engine(calls))
        self.assertTrue(data["ok"])
        self.assertEqual(len(store.get()["sources"]), 1)
        self.assertEqual(len(data["sites"]), 1)
        state = da._read()
        self.assertNotIn("zy360", state["source_map"])
        self.assertEqual(calls[0]["path"], "/admin/sites/remove")

    def test_site_add_surfaces_engine_error(self):
        token, store = self._enabled()
        calls = []
        engine = self._engine(calls, {
            "/admin/sites/add": {"ok": False, "error": "站点打不开：HTTP 403"}})
        with self.assertRaises(da.DriverAdminError) as ctx:
            da.site_add(token, "https://broken.example.com/", store=store,
                        fetcher=fake_fetcher(), requester=engine)
        self.assertEqual(ctx.exception.status, 422)
        self.assertIn("站点打不开", str(ctx.exception))

    def test_site_ops_require_unlocked_session(self):
        token, store = self._enabled()
        for call in (
            lambda: da.site_add("bad-token", "https://example.com/",
                                store=store, fetcher=fake_fetcher()),
            lambda: da.site_update("bad-token", "hghub", name="x",
                                   store=store, fetcher=fake_fetcher()),
            lambda: da.site_remove("bad-token", "hghub", store=store,
                                   fetcher=fake_fetcher()),
        ):
            with self.assertRaises(da.DriverAdminError) as ctx:
                call()
            self.assertEqual(ctx.exception.status, 401)


if __name__ == "__main__":
    unittest.main()
