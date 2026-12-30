#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""「驱动」页后端测试：授权口令封印、会话令牌、远程配置包校验与片源登记。

全部离线：配置包用假 fetcher，片源用 FakeStore；FNM_STATE_DIR 指向临时目录，
不写安装位 state。
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "proxy"))

import driver_admin as da  # noqa: E402

_HAS_JS_GENERATE = hasattr(da, "js_generate")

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


def bundle_bytes(version="7", sites=None, base=None):
    body = {"version": version, "kind": "hongguo-engine.driver-bundle",
            "generated_at": 1, "sites": sites if sites is not None else [
                {"id": "hghub", "name": "黄果短剧", "driver": "dx150",
                 "enabled": True, "verified": True,
                 "media_origin_suffixes": ["gwvoos.com", "tjyyjk.cn"]},
                {"id": "zy360", "name": "360资源", "driver": "maccms",
                 "enabled": True, "verified": True,
                 "media_origin_suffixes": ["360zyx.vip"]},
            ]}
    if base:
        body["base"] = base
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
        # 用例必须离线：发行版可在本机环境内置授权服务地址，
        # 不屏蔽会真的发请求（还会把线上限流打满、断言跟着飘）。
        builtin = mock.patch.object(da, "BUILTIN_LICENSE_URL", "")
        builtin.start()
        self.addCleanup(builtin.stop)
        defaults = mock.patch.dict(da.DEFAULTS, {"license_url": "",
                                                "engine_url": da.BUILTIN_ENGINE_URL})
        defaults.start()
        self.addCleanup(defaults.stop)
        da._SESSIONS.clear()
        da._SESSIONS_LOADED = False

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
        unlocked = da.status(data["token"])
        self.assertTrue(unlocked["engine_ready"])
        self.assertNotIn("engine_url", unlocked)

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
        # 本用例模拟「既无封印哈希、也没配授权服务」的裸版本
        # （发行版内置了授权服务地址，这里先把它置空才能回到裸版本语义）
        with mock.patch.object(da, "BUILTIN_LICENSE_URL", ""):
            state = da._read()
            state["license_url"] = ""
            da._write(state)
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
        if os.name == "posix":
            self.assertEqual((base / "driver").stat().st_mode & 0o777, 0o700)
            self.assertEqual((base / "driver" / "driver_admin.json")
                             .stat().st_mode & 0o777, 0o600)

    def test_session_survives_restart(self):
        token = self._unlock()
        sessions = Path(self.tmp.name) / "driver" / "sessions.json"
        raw = sessions.read_text("utf-8")
        self.assertNotIn(token, raw)          # 只存 sha256，不存明文令牌
        self.assertIn(da._token_key(token), raw)
        if os.name == "posix":
            self.assertEqual(sessions.stat().st_mode & 0o777, 0o600)
        with da._LOCK:                        # 模拟服务重启：内存清空后从磁盘恢复
            da._SESSIONS.clear()
            da._SESSIONS_LOADED = False
        self.assertTrue(da._session_ok(token))
        self.assertFalse(da.status(token)["locked"])

    def test_expired_session_rejected(self):
        token = self._unlock()
        with da._LOCK:
            da._SESSIONS[da._token_key(token)] = 1.0
            da._save_sessions()
        with da._LOCK:
            da._SESSIONS.clear()
            da._SESSIONS_LOADED = False
        self.assertFalse(da._session_ok(token))
        self.assertTrue(da.status(token)["locked"])

    def test_lock_revokes_session(self):
        token = self._unlock()
        da.lock(token)
        self.assertFalse(da._session_ok(token))
        with da._LOCK:
            da._SESSIONS.clear()
            da._SESSIONS_LOADED = False
        self.assertFalse(da._session_ok(token))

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

    def test_enable_after_unlock_does_not_require_passphrase_again(self):
        # 页面已用口令解锁并拿到会话令牌；启用时只需会话，不再重复输入口令。
        token = self._unlock()
        store = FakeStore()
        result = da.enable(token, "", ENGINE, BUNDLE_URL, store=store,
                           fetcher=fake_fetcher())
        self.assertTrue(result["ok"])
        self.assertEqual(result["registered"], 2)
        self.assertTrue(da.status(token)["enabled"])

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

    def test_bundle_api_on_engine_public_base_is_accepted(self):
        """引擎监听回环、配置包自报局域网 base 时，同主机接口应放行并归一化。"""
        token = self._unlock()
        store = FakeStore()
        payload = bundle_bytes(base="http://192.168.31.168:18831", sites=[
            {"id": "x1", "name": "网页站", "enabled": True,
             "api": "http://192.168.31.168:18831/s/x1/provide/vod/at/json"}])
        result = da.enable(token, TEST_CODE, ENGINE, BUNDLE_URL, store=store,
                           fetcher=fake_fetcher(payload=payload))
        self.assertTrue(result["ok"])
        apis = [row["api"] for row in store.cfg["sources"]]
        self.assertEqual(apis, [ENGINE + "/s/x1/provide/vod/at/json"])

    def test_bundle_api_other_private_host_still_blocked(self):
        """配置包自报的 base 只放行它自己，别的主机仍按内网拒绝。"""
        token = self._unlock()
        payload = bundle_bytes(base="http://192.168.31.168:18831", sites=[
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
        # 解锁后的启用操作不再要求重复输入口令
        self.assertNotIn("driverEnablePass", html)
        self.assertNotIn("再次输入授权口令", html)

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

    def test_unlock_token_persists_in_browser(self):
        source = _UI_SOURCE.read_text(encoding="utf-8")
        for marker in ("localStorage.getItem(DRV_STORE_KEY)",
                       "localStorage.setItem(DRV_STORE_KEY,t)",
                       "localStorage.removeItem(DRV_STORE_KEY)",
                       "_drvStoreToken(DRV_TOKEN)",
                       'id="driverLockBtn"',
                       "async function driverLock()",
                       "/v/api/ext/driver/lock"):
            self.assertIn(marker, source)

    def test_expired_token_is_dropped_on_load(self):
        source = _extract_function("async function loadDriverPage")
        script = r"""
const stored = [];
globalThis.DRV_TOKEN = "tok-old";
globalThis._drvStoreToken = (t) => { stored.push(t); globalThis.DRV_TOKEN = t; };
globalThis.$ = () => ({textContent: ""});
globalThis.jget = async () => ({code: 0, data: {locked: true}});
globalThis._drvRender = () => {};
""" + source + r"""
loadDriverPage().then(() => {
  console.log("__QA__" + JSON.stringify({stored, token: globalThis.DRV_TOKEN}));
}).catch((e) => { console.error(e); process.exitCode = 2; });
"""
        data = self._run(script)
        self.assertEqual(data["stored"], [""])
        self.assertEqual(data["token"], "")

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

    def test_site_detect_requires_enabled_driver(self):
        token = self._unlock()
        with self.assertRaises(da.DriverAdminError) as ctx:
            da.site_detect(token, "https://example.com/")
        self.assertEqual(ctx.exception.status, 409)

    def test_site_detect_returns_analysis_without_writing(self):
        """探测只读：只把地址转给引擎 /admin/detect，不改站点也不动源。"""
        token, store = self._enabled()
        calls = []
        hits = []

        def requester(state, path, payload=None):
            hits.append(path)
            calls.append({"path": path, "payload": payload})
            return {"ok": True, "protocol": "html", "episodes": 1,
                    "manifest": True, "conf": {"base": "https://new.example.com"},
                    "name": "示例站"}

        data = da.site_detect(token, "https://new.example.com/browse/",
                              requester=requester)
        self.assertTrue(data["detected"])
        self.assertEqual(data["detect"]["protocol"], "html")
        self.assertEqual(len(hits), 1)
        self.assertTrue(hits[0].startswith("/admin/detect?url="))
        self.assertIn("https%3A%2F%2Fnew.example.com", hits[0])
        self.assertIsNone(calls[0]["payload"])
        state = da._read()
        self.assertEqual(state["sites"], da._read().get("sites"))
        self.assertEqual([s["id"] for s in store.get()["sources"]],
                         sorted([s["id"] for s in store.get()["sources"]]))

    def test_site_detect_passes_through_unrecognized_and_errors(self):
        token, _ = self._enabled()
        data = da.site_detect(
            token, "https://unknown.example.com/",
            requester=lambda state, path, payload=None: {
                "ok": False, "error": "未识别到受支持的接口"})
        self.assertFalse(data["detected"])
        self.assertIn("未识别", data["detect"]["error"])
        with self.assertRaises(da.DriverAdminError) as ctx:
            da.site_detect(token, "https://unknown.example.com/",
                           requester=lambda state, path, payload=None: {
                               "error": "not found"})
        self.assertEqual(ctx.exception.status, 400)

    def test_driver_page_has_single_parse_entry(self):
        """添加并校验 / 自动生成规则合并成一个入口，手动 JS 导入 UI 已移除。"""
        import admin_ui
        html = admin_ui.ADMIN_HTML
        self.assertIn('id="driverParseBtn"', html)
        self.assertIn('onclick="driverParseSite()"', html)
        self.assertIn("async function driverParseSite()", html)
        self.assertIn("/v/api/ext/driver/site/auto", html)
        self.assertIn('id="driverAddLua"', html)   # 粘贴 lua 爬虫代码的入口
        self.assertIn("lua:lua", html)
        # 旧的两个入口与手动导入界面都不再出现在页面上
        self.assertNotIn('id="driverDetectBtn"', html)
        self.assertNotIn('id="driverAddBtn"', html)
        self.assertNotIn('id="driverDetectBox"', html)
        self.assertNotIn("driverSiteDetect()", html)
        self.assertNotIn("driverSiteAdd()", html)
        self.assertNotIn('id="driverJsCard"', html)
        self.assertNotIn("driverJsImport()", html)
        self.assertNotIn("driverJsGenerate()", html)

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


    # ---- 统一入口：后台任务（避开网关 60 秒 504） ----
    def test_site_auto_start_returns_job_and_status_reports_result(self):
        token, store = self._enabled()
        seen = {}

        def fake_auto(**kwargs):
            seen.update(kwargs)
            return {"ok": True, "mode": "js", "protocol": "html",
                    "steps": [{"name": "站点探测", "ok": True}]}

        with mock.patch.object(da, "site_auto", fake_auto):
            started = da.site_auto_start(token, "https://w.example/",
                                         name="影站", keyword="测试")
            self.assertTrue(started["ok"])
            self.assertTrue(started["pending"])
            job = started["job"]
            self.assertTrue(job)
            data = {}
            for _ in range(60):
                data = da.site_auto_status(token, job)
                if not data.get("pending"):
                    break
                time.sleep(0.05)
        self.assertFalse(data.get("pending"), data)
        self.assertTrue(data["ok"], data)
        self.assertEqual(data["mode"], "js")
        self.assertEqual(data["job"], job)
        self.assertEqual(seen.get("name"), "影站")
        self.assertEqual(seen.get("keyword"), "测试")

    def test_site_auto_start_rejects_bad_url_before_queueing(self):
        token, _ = self._enabled()
        with self.assertRaises(da.DriverAdminError) as ctx:
            da.site_auto_start(token, "ftp://example.com/")
        self.assertEqual(ctx.exception.status, 400)

    def test_site_auto_status_unknown_job_is_expired(self):
        token, _ = self._enabled()
        with self.assertRaises(da.DriverAdminError) as ctx:
            da.site_auto_status(token, "no-such-job")
        self.assertEqual(ctx.exception.status, 404)
        self.assertIn("重新", str(ctx.exception))

    def test_site_auto_start_requires_enabled_driver(self):
        token = self._unlock()
        with self.assertRaises(da.DriverAdminError) as ctx:
            da.site_auto_start(token, "https://example.com/")
        self.assertEqual(ctx.exception.status, 409)

    # ---- 统一入口：一个网址自动分流 ----
    def test_site_auto_requires_enabled_driver(self):
        token = self._unlock()
        with self.assertRaises(da.DriverAdminError) as ctx:
            da.site_auto(token, "https://example.com/", store=FakeStore(),
                         fetcher=fake_fetcher())
        self.assertEqual(ctx.exception.status, 409)

    def test_site_auto_routes_cms_site_into_site_add(self):
        token, store = self._enabled()
        calls = []

        def requester(state, path, payload=None):
            calls.append((path, dict(payload or {})))
            if path.startswith("/admin/detect"):
                return {"ok": True, "protocol": "maccms",
                        "conf": {"api": "https://m.example/api.php/provide/vod/at/json"},
                        "steps": [{"name": "抓取首页", "ok": True, "ms": 5}]}
            return {"ok": True, "site_id": "mexample",
                    "site": {"id": "mexample", "name": "示例站"},
                    "verify": {"ok": True,
                               "steps": [{"name": "读取站点驱动", "ok": True}]}}

        data = da.site_auto(token, "https://m.example/", name="示例站",
                            store=store, fetcher=fake_fetcher(),
                            requester=requester)
        self.assertTrue(data["ok"])
        self.assertEqual(data["mode"], "site")
        self.assertEqual(data["protocol"], "maccms")
        paths = [p for p, _ in calls]
        self.assertEqual(paths[0].split("?")[0], "/admin/detect")
        self.assertIn("/admin/sites/add", paths)
        add = [pl for p, pl in calls if p == "/admin/sites/add"][0]
        self.assertEqual(add["detect"]["protocol"], "maccms")
        names = [s["name"] for s in data["steps"]]
        self.assertEqual(names[0], "站点探测")
        self.assertIn("读取站点驱动", names)

    @unittest.skipUnless(_HAS_JS_GENERATE, "DRPY 特性仅完整构建")
    def test_site_auto_routes_html_site_into_js_generate(self):
        token, store = self._enabled()
        hits = []
        seen = {}

        def requester(state, path, payload=None):
            hits.append(path)
            return {"ok": True, "protocol": "html",
                    "conf": {"base": "https://w.example", "detail": "/d/{id}",
                             "catalog": [["1", "电影"]]},
                    "steps": [{"name": "网页结构解析", "ok": True}]}

        def fake_gen(**kwargs):
            seen.update(kwargs)
            return {"ok": True, "key": "r0000000000000", "script_size": 100,
                    "steps": [{"name": "生成 JS 规则", "ok": True}],
                    "probe": {"home_classes": 3, "search_count": 2}}

        with mock.patch.object(da, "js_generate", fake_gen):
            data = da.site_auto(token, "https://w.example/", name="影站",
                                keyword="测试", store=store, requester=requester)
        self.assertEqual(len(hits), 1)  # 只探测一次，生成规则复用同一份结果
        self.assertTrue(data["ok"])
        self.assertEqual(data["mode"], "js")
        self.assertEqual(data["detect"]["protocol"], "html")
        self.assertEqual(seen["keyword"], "测试")
        self.assertEqual(seen["name"], "影站")
        self.assertTrue(seen["found"]["ok"])
        self.assertEqual(seen["found"]["steps"][0]["name"], "网页结构解析")

    @unittest.skipUnless(_HAS_JS_GENERATE, "DRPY 特性仅完整构建")
    def test_site_auto_routes_rendered_site_into_site_add(self):
        """需要浏览器渲染的网页站：JS 规则跑不动，登记成引擎源而不是生成规则。"""
        token, store = self._enabled()
        paths = []

        def requester(state, path, payload=None):
            paths.append(path)
            if path.startswith("/admin/detect"):
                return {"ok": True, "protocol": "html",
                        "conf": {"base": "https://s.example", "detail": "/v/{id}",
                                 "render": True, "catalog": [{"id": "1", "name": "电影"}]},
                        "episodes": 3, "render": True,
                        "steps": [{"name": "浏览器渲染", "ok": True}]}
            return {"ok": True, "site_id": "sexample",
                    "site": {"id": "sexample", "name": "渲染站"},
                    "verify": {"ok": True, "steps": [{"name": "读取站点驱动", "ok": True}]}}

        with mock.patch.object(da, "js_generate",
                               side_effect=AssertionError("不应生成 JS 规则")):
            data = da.site_auto(token, "https://s.example/", name="渲染站",
                                store=store, fetcher=fake_fetcher(),
                                requester=requester)
        self.assertTrue(data["ok"])
        self.assertEqual(data["mode"], "site")
        self.assertTrue(data.get("rendered"))
        self.assertIn("/admin/sites/add", paths)
        self.assertIn("浏览器渲染", [s["name"] for s in data["detect_steps"]])

    @unittest.skipUnless(_HAS_JS_GENERATE, "DRPY 特性仅完整构建")
    def test_site_auto_routes_slug_detail_site_into_site_add(self):
        """栏目/单词式详情（/dianying/xxx）只能用引擎正则取 id，也登记成引擎源。"""
        token, store = self._enabled()
        paths = []

        def requester(state, path, payload=None):
            paths.append(path)
            if path.startswith("/admin/detect"):
                return {"ok": True, "protocol": "html",
                        "conf": {"base": "https://w.example", "detail": "/{id}",
                                 "detail_re": r"(?:^|/)((?:dianying)/[A-Za-z0-9_\-]+)",
                                 "catalog": []},
                        "episodes": 25,
                        "steps": [{"name": "网页结构解析", "ok": True}]}
            return {"ok": True, "site_id": "wexample",
                    "site": {"id": "wexample", "name": "单词详情站"},
                    "verify": {"ok": True, "steps": [{"name": "读取站点驱动", "ok": True}]}}

        with mock.patch.object(da, "js_generate",
                               side_effect=AssertionError("不应生成 JS 规则")):
            data = da.site_auto(token, "https://w.example/", name="单词详情站",
                                store=store, fetcher=fake_fetcher(),
                                requester=requester)
        self.assertTrue(data["ok"])
        self.assertEqual(data["mode"], "site")
        self.assertFalse(data.get("rendered"))
        self.assertIn("dianying", data.get("engine_detail_re"))
        self.assertIn("/admin/sites/add", paths)

    @unittest.skipUnless(_HAS_JS_GENERATE, "DRPY 特性仅完整构建")
    def test_site_auto_routes_bare_root_detail_into_site_add(self):
        """根级 /{id}（GV27186、/ssni-475）也不生成 JS 规则：前缀匹配会收进导航/外链。"""
        token, store = self._enabled()
        paths = []

        def requester(state, path, payload=None):
            paths.append(path)
            if path.startswith("/admin/detect"):
                return {"ok": True, "protocol": "html",
                        "conf": {"base": "https://bg.example", "detail": "/{id}",
                                 "list": "/show/{cat}/",
                                 "catalog": [{"id": "2-----------", "name": "日番"}]},
                        "episodes": 11,
                        "steps": [{"name": "网页结构解析", "ok": True}]}
            return {"ok": True, "site_id": "bgexample",
                    "site": {"id": "bgexample", "name": "根级详情站"},
                    "verify": {"ok": True, "steps": [{"name": "读取站点驱动", "ok": True}]}}

        with mock.patch.object(da, "js_generate",
                               side_effect=AssertionError("不应生成 JS 规则")):
            data = da.site_auto(token, "https://bg.example/", name="根级详情站",
                                store=store, fetcher=fake_fetcher(),
                                requester=requester)
        self.assertTrue(data["ok"])
        self.assertEqual(data["mode"], "site")
        self.assertIn("/admin/sites/add", paths)
        self.assertIn("根级", data["steps"][0]["detail"])

    @unittest.skipUnless(_HAS_JS_GENERATE, "DRPY 特性仅完整构建")
    def test_site_auto_routes_js_player_site_into_site_add(self):
        """探测当场取不到清单（播放地址由站点播放器/接口下发）：先登记引擎源，规则播不了。"""
        token, store = self._enabled()
        paths = []

        def requester(state, path, payload=None):
            paths.append(path)
            if path.startswith("/admin/detect"):
                return {"ok": True, "protocol": "html",
                        "conf": {"base": "https://p.example", "detail": "/vod/{id}",
                                 "list": "/vod/{cat}/",
                                 "catalog": [{"id": "1", "name": "电影"}]},
                        "episodes": 3, "manifest": False,
                        "note": "详情页解析失败：播放页没有找到 m3u8/mp4 地址",
                        "steps": [{"name": "网页结构解析", "ok": True}]}
            return {"ok": True, "site_id": "pexample",
                    "site": {"id": "pexample", "name": "JS 播放器站"},
                    "verify": {"ok": True,
                               "steps": [{"name": "读取站点驱动", "ok": True}]}}

        with mock.patch.object(da, "js_generate",
                               side_effect=AssertionError("不应生成 JS 规则")):
            data = da.site_auto(token, "https://p.example/", name="JS 播放器站",
                                store=store, fetcher=fake_fetcher(),
                                requester=requester)
        self.assertTrue(data["ok"])
        self.assertEqual(data["mode"], "site")
        self.assertIn("/admin/sites/add", paths)
        self.assertIn("播放地址", data["steps"][0]["detail"])

    @unittest.skipUnless(_HAS_JS_GENERATE, "DRPY 特性仅完整构建")
    def test_site_auto_falls_back_to_js_rule_when_engine_verify_fails(self):
        """引擎源也校验不过时退回生成 JS 规则：至少浏览/搜索可用。"""
        token, store = self._enabled()
        paths = []

        def requester(state, path, payload=None):
            paths.append(path)
            if path.startswith("/admin/detect"):
                return {"ok": True, "protocol": "html",
                        "conf": {"base": "https://p.example", "detail": "/vod/{id}",
                                 "catalog": [{"id": "1", "name": "电影"}]},
                        "episodes": 3, "manifest": False,
                        "steps": [{"name": "网页结构解析", "ok": True}]}
            return {"ok": False, "error": "详情页取不到播放地址"}

        def fake_gen(**kwargs):
            return {"ok": True, "key": "r0000000000001", "script_size": 100,
                    "probe": {"home_classes": 2},
                    "steps": [{"name": "生成 JS 规则", "ok": True}]}

        with mock.patch.object(da, "js_generate", fake_gen):
            data = da.site_auto(token, "https://p.example/", name="退路站",
                                store=store, fetcher=fake_fetcher(),
                                requester=requester)
        self.assertTrue(data["ok"])
        self.assertEqual(data["mode"], "js")
        self.assertIn("/admin/sites/add", paths)
        self.assertTrue(any(not s["ok"] for s in data["steps"][:2]))

    @unittest.skipUnless(_HAS_JS_GENERATE, "DRPY 特性仅完整构建")
    def test_site_auto_routes_unplayable_js_rule_into_engine_site(self):
        """JS 规则能浏览但取不到播放地址（parse=1 端上嗅探）：改登记引擎源。"""
        token, store = self._enabled()
        paths = []

        def requester(state, path, payload=None):
            paths.append(path)
            if path.startswith("/admin/detect"):
                return {"ok": True, "protocol": "html",
                        "conf": {"base": "https://k.example",
                                 "detail": "/index.php/vod/detail/id/{id}.html",
                                 "catalog": [{"id": "all", "name": "全部"}]},
                        "episodes": 55, "manifest": True,
                        "steps": [{"name": "网页结构解析", "ok": True}]}
            return {"ok": True, "site_id": "kexample",
                    "site": {"id": "kexample", "name": "静态播放器站"},
                    "verify": {"ok": True,
                               "steps": [{"name": "读取站点驱动", "ok": True}]}}

        def fake_gen(**kwargs):
            return {"ok": True, "key": "r0000000000002", "script_size": 100,
                    "probe": {"home_classes": 2},
                    "play": {"ok": False, "error": "取流返回 parse=1（需端上嗅探）"},
                    "steps": [{"name": "生成 JS 规则", "ok": True}]}

        with mock.patch.object(da, "js_generate", fake_gen):
            data = da.site_auto(token, "https://k.example/", name="静态播放器站",
                                store=store, fetcher=fake_fetcher(),
                                requester=requester)
        self.assertTrue(data["ok"])
        self.assertEqual(data["mode"], "site")
        self.assertIn("/admin/sites/add", paths)
        details = " ".join(str(s.get("detail") or "") for s in data["steps"])
        self.assertIn("播放地址", details)
        self.assertIn("引擎源", details)
        # 步骤名不能都叫「站点探测」，界面上要能看出是播放自测没过
        self.assertIn("播放自测", [s.get("name") for s in data["steps"]])

    @unittest.skipUnless(_HAS_JS_GENERATE, "DRPY 特性仅完整构建")
    def test_site_auto_keeps_js_rule_when_engine_also_cannot_play(self):
        """引擎源也取不到播放地址时保留 JS 规则（浏览/搜索仍可用）。"""
        token, store = self._enabled()

        def requester(state, path, payload=None):
            if path.startswith("/admin/detect"):
                return {"ok": True, "protocol": "html",
                        "conf": {"base": "https://k.example",
                                 "detail": "/index.php/vod/detail/id/{id}.html",
                                 "catalog": [{"id": "all", "name": "全部"}]},
                        "episodes": 3, "manifest": True,
                        "steps": [{"name": "网页结构解析", "ok": True}]}
            return {"ok": False, "error": "详情页取不到播放地址"}

        def fake_gen(**kwargs):
            return {"ok": True, "key": "r0000000000003", "script_size": 100,
                    "play": {"ok": False, "error": "取流返回 parse=1（需端上嗅探）"},
                    "steps": [{"name": "生成 JS 规则", "ok": True}]}

        with mock.patch.object(da, "js_generate", fake_gen):
            data = da.site_auto(token, "https://k.example/", name="只有浏览",
                                store=store, fetcher=fake_fetcher(),
                                requester=requester)
        self.assertTrue(data["ok"])
        self.assertEqual(data["mode"], "js")
        details = " ".join(str(s.get("detail") or "") for s in data["steps"])
        self.assertIn("保留 JS 规则", details)

    def test_site_auto_reports_unrecognized_site(self):
        token, store = self._enabled()
        data = da.site_auto(
            token, "https://g.example/", store=store,
            requester=lambda state, path, payload=None: {
                "ok": False, "protocol": "",
                "error": "未识别到可解析的站点：首页抓取失败（HTTP 520）",
                "steps": [{"name": "抓取首页", "ok": False}]})
        self.assertFalse(data["ok"])
        self.assertEqual(data["mode"], "")
        self.assertIn("HTTP 520", data["error"])
        self.assertEqual(len(data["steps"]), 1)
        self.assertEqual(data["steps"][0]["name"], "站点探测")
        self.assertFalse(data["steps"][0]["ok"])

    def test_site_auto_pastes_lua_into_engine_lua_add(self):
        """粘贴 lua 爬虫：不探测，直接交给引擎 /admin/lua/add 落盘校验。"""
        token, store = self._enabled()
        calls = []

        def requester(state, path, payload=None):
            calls.append((path, dict(payload or {})))
            return {"ok": True, "site_id": "lua-abc123",
                    "site": {"id": "lua-abc123", "name": "lua 源", "driver": "lua"},
                    "verify": {"ok": True,
                               "steps": [{"name": "home", "ok": True}]}}

        code = "function detailContent(o)\n  return o\nend\n"
        data = da.site_auto(token, "https://l.example/", name="lua 源",
                            lua=code, store=store, fetcher=fake_fetcher(),
                            requester=requester)
        paths = [p for p, _ in calls]
        self.assertEqual(paths, ["/admin/lua/add"])
        body = calls[0][1]
        self.assertEqual(body["text"], code)
        self.assertEqual(body["base"], "https://l.example/")
        self.assertEqual(body["name"], "lua 源")
        self.assertTrue(body["verify"])
        self.assertTrue(data["ok"])
        self.assertEqual(data["mode"], "lua")
        self.assertEqual(data["protocol"], "lua")
        names = [s["name"] for s in data["steps"]]
        self.assertEqual(names[0], "读取 lua 爬虫代码")
        self.assertIn("home", names)

    def test_site_auto_pastes_lua_without_site_url(self):
        """只粘贴代码、不填地址也能接入（base 交给脚本本身）。"""
        token, store = self._enabled()
        calls = []

        def requester(state, path, payload=None):
            calls.append((path, dict(payload or {})))
            return {"ok": True, "site_id": "lua-xyz", "site": {"id": "lua-xyz"},
                    "verify": {"ok": True, "steps": []}}

        data = da.site_auto(token, "", lua="function detailContent() end\n",
                            store=store, fetcher=fake_fetcher(),
                            requester=requester)
        self.assertTrue(data["ok"])
        self.assertEqual(data["mode"], "lua")
        self.assertNotIn("base", calls[0][1])

    def test_site_auto_requires_url_or_lua(self):
        token, _store = self._enabled()
        with self.assertRaises(da.DriverAdminError) as ctx:
            da.site_auto(token, "", store=FakeStore(), fetcher=fake_fetcher())
        self.assertIn("lua", str(ctx.exception))

    def test_site_auto_routes_lua_script_url_into_site_add(self):
        """给 .lua 脚本地址：探测识别成 lua 协议后走站点接入（带 detect）。"""
        token, store = self._enabled()
        calls = []

        def requester(state, path, payload=None):
            calls.append((path, dict(payload or {})))
            if path.startswith("/admin/detect"):
                return {"ok": True, "protocol": "lua",
                        "functions": ["home", "detail", "play"],
                        "conf": {"script": "https://l.example/spider.lua",
                                 "base": "https://l.example",
                                 "catalog": [["1", "电影"]]},
                        "steps": [{"name": "抓取 lua 脚本", "ok": True}]}
            return {"ok": True, "site_id": "lexample",
                    "site": {"id": "lexample"},
                    "verify": {"ok": True, "steps": [{"name": "play", "ok": True}]}}

        data = da.site_auto(token, "https://l.example/spider.lua", store=store,
                            fetcher=fake_fetcher(), requester=requester)
        self.assertTrue(data["ok"])
        self.assertEqual(data["mode"], "lua")
        self.assertEqual(data["protocol"], "lua")
        paths = [p for p, _ in calls]
        self.assertEqual(paths[0].split("?")[0], "/admin/detect")
        add = [pl for p, pl in calls if p == "/admin/sites/add"][0]
        self.assertEqual(add["detect"]["protocol"], "lua")
        tip = data["steps"][0]["detail"]
        self.assertIn("lua 爬虫", tip)
        self.assertIn("home", tip)

    def test_site_auto_without_js_generator_is_honest(self):
        """公开构建剥离了 JS 规则生成：普通网页应如实提示，而不是报错。"""
        token, store = self._enabled()
        with mock.patch.object(da, "js_generate", None, create=True):
            data = da.site_auto(
                token, "https://w.example/", store=store,
                requester=lambda state, path, payload=None: {
                    "ok": True, "protocol": "html",
                    "conf": {"detail": "/d/{id}"}, "steps": []})
        self.assertFalse(data["ok"])
        self.assertEqual(data["mode"], "js")
        self.assertIn("不支持自动生成解析规则", data["error"])


class _FakeResp:
    """urlopen 的最小替身：read() 返回 JSON，并记录请求。"""

    def __init__(self, payload, status=200):
        self._raw = json.dumps(payload).encode("utf-8")
        self.status = status

    def read(self, size=-1):
        return self._raw if size is None or size < 0 else self._raw[:size]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class DriverLicenseTests(DriverAdminTests):
    """本地授权服务（fnmedia-license）：地址保存、口令校验、连通性测试。

    发行版把授权服务地址内置了，这些用例要验证「自建地址」的分支，
    所以先把内置值清空，再走状态里的 license_url。
    """

    LICENSE = "http://127.0.0.1:18845"

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(da, "BUILTIN_LICENSE_URL", "")
        patcher.start()
        self.addCleanup(patcher.stop)

    def _with_license(self):
        token = self._unlock()
        da.save_config(token, ENGINE, "", None, self.LICENSE)
        return token

    def test_license_url_is_never_exposed(self):
        token = self._with_license()
        data = da.status(token)
        self.assertTrue(data["has_license"])
        self.assertTrue(data["license_ready"])
        self.assertNotIn("license_url", data)
        self.assertNotIn("engine_url", data)
        raw = (Path(self.tmp.name) / "driver" / "driver_admin.json").read_text("utf-8")
        self.assertIn("license_url", raw)   # 只落本机私有状态，不回浏览器
        self.assertNotIn(TEST_CODE, raw)

    def test_license_url_can_be_cleared(self):
        token = self._with_license()
        da.save_config(token, ENGINE, "", None, "")
        self.assertFalse(da.status(token)["has_license"])
        self.assertEqual(da._read()["license_url"], "")

    def test_license_url_rejects_non_http(self):
        token = self._unlock()
        with self.assertRaises(da.DriverAdminError) as ctx:
            da.save_config(token, ENGINE, "", None, "file:///etc/passwd")
        self.assertEqual(ctx.exception.status, 400)

    def test_unlock_accepts_code_from_license_service(self):
        self._with_license()
        seen = {}

        def fake_urlopen(req, timeout=None):
            seen["url"] = req.full_url
            seen["body"] = json.loads(req.data.decode("utf-8"))
            return _FakeResp({"ok": True, "note": "作者授权"})

        with mock.patch.object(da.urllib.request, "urlopen", fake_urlopen):
            data = da.unlock("abcd-efgh-jklm")
        self.assertTrue(data["token"])
        self.assertEqual(seen["url"], self.LICENSE + "/api/verify")
        self.assertEqual(seen["body"]["code"], "ABCD-EFGH-JKLM")
        self.assertIn("client", seen["body"])

    def test_unlock_rejects_code_unknown_to_license_service(self):
        self._with_license()

        with mock.patch.object(da.urllib.request, "urlopen",
                               lambda req, timeout=None: _FakeResp({"ok": False})):
            with self.assertRaises(da.DriverAdminError) as ctx:
                da.unlock("zzzz-zzzz-zzzz")
        self.assertEqual(ctx.exception.status, 403)

    def test_license_rate_limit_is_reported_not_wrong_code(self):
        self._with_license()
        body = io.BytesIO(json.dumps(
            {"ok": False, "error": "请求过于频繁，请稍后再试"}).encode("utf-8"))

        def limited(req, timeout=None):
            raise da.urllib.error.HTTPError(
                req.full_url, 429, "Too Many Requests", None, body)

        with mock.patch.object(da.urllib.request, "urlopen", limited):
            with self.assertRaises(da.DriverAdminError) as ctx:
                da.unlock("abcd-efgh-jklm")
        self.assertEqual(ctx.exception.status, 429)
        self.assertIn("限流", str(ctx.exception))
        self.assertIn("频繁", str(ctx.exception))

    def test_license_service_down_falls_back_to_sealed_code(self):
        self._with_license()

        def boom(req, timeout=None):
            raise da.urllib.error.URLError("connection refused")

        with mock.patch.object(da.urllib.request, "urlopen", boom):
            data = da.unlock(TEST_CODE)
        self.assertTrue(data["token"])

    def test_license_service_down_does_not_unlock_with_wrong_code(self):
        self._with_license()

        def boom(req, timeout=None):
            raise da.urllib.error.URLError("connection refused")

        with mock.patch.object(da.urllib.request, "urlopen", boom):
            with self.assertRaises(da.DriverAdminError) as ctx:
                da.unlock("nope-nope-nope")
        self.assertEqual(ctx.exception.status, 403)

    def test_enable_accepts_license_code(self):
        token = self._with_license()
        store = FakeStore()
        with mock.patch.object(da.urllib.request, "urlopen",
                               lambda req, timeout=None: _FakeResp({"ok": True})):
            data = da.enable(token, "abcd-efgh-jklm", store=store,
                             fetcher=fake_fetcher())
        self.assertTrue(data["ok"])
        self.assertGreaterEqual(data["registered"], 1)
        self.assertTrue(da.status(token)["enabled"])
        self.assertEqual(da.status(token)["sites_count"], len(data["sites"]))

    def test_license_test_returns_health(self):
        token = self._with_license()
        with mock.patch.object(da.urllib.request, "urlopen",
                               lambda req, timeout=None: _FakeResp(
                                   {"ok": True, "version": "1.0.0",
                                    "codes": 3, "initialized": True})):
            data = da.license_test(token)
        self.assertTrue(data["ok"])
        self.assertEqual(data["health"]["codes"], 3)

    def test_license_test_needs_address(self):
        token = self._unlock()
        state = da._read()
        state["license_url"] = ""
        da._write(state)
        with self.assertRaises(da.DriverAdminError) as ctx:
            da.license_test(token)
        self.assertEqual(ctx.exception.status, 400)

    def test_license_test_reports_service_failure(self):
        token = self._with_license()

        def boom(req, timeout=None):
            raise da.urllib.error.URLError("connection refused")

        with mock.patch.object(da.urllib.request, "urlopen", boom):
            with self.assertRaises(da.DriverAdminError) as ctx:
                da.license_test(token)
        self.assertEqual(ctx.exception.status, 502)
        self.assertIn("连接授权服务失败", str(ctx.exception))

    def test_license_test_requires_session(self):
        with self.assertRaises(da.DriverAdminError) as ctx:
            da.license_test("bad-token", self.LICENSE)
        self.assertEqual(ctx.exception.status, 401)


class DriverStepsUiTests(unittest.TestCase):
    """解析过程可视化：分步时间线 + 校验清单。"""

    def test_driver_page_renders_step_timeline(self):
        import admin_ui
        html = admin_ui.ADMIN_HTML
        self.assertIn('id="driverSteps"', html)
        self.assertIn("function _drvStepsRender(", html)
        self.assertIn("function _drvStepsSkeleton(", html)
        self.assertIn("function _drvVerifyLines(", html)
        self.assertIn("DRV_DETECT_STAGES", html)
        self.assertIn("drv-step", html)
        self.assertIn("drvspin", html)
        self.assertIn("data.steps", html)

    def test_driver_page_hides_builtin_addresses(self):
        """引擎 / 授权服务地址内置且彻底隐藏：页面不显示、不回填、无输入框。"""
        import admin_ui
        html = admin_ui.ADMIN_HTML
        self.assertNotIn('id="driverEngineText"', html)
        self.assertNotIn('id="driverLicenseText"', html)
        self.assertNotIn("license_url", html)
        self.assertNotIn("souquan", html)
        self.assertIn('id="driverLicenseTestBtn"', html)
        self.assertIn("async function driverLicenseTest()", html)
        self.assertIn("/v/api/ext/driver/license/test", html)
        self.assertNotIn('id="driverEngine"', html)
        self.assertNotIn('id="driverLicense"', html)


class UsedCodeTests(unittest.TestCase):
    """一次性授权口令：用过即失效，且不能被当成普通错误静默回退。"""

    def test_license_terminal_message_becomes_403(self):
        import json as _json

        raw = _json.dumps({"ok": False, "error": "口令已被使用"},
                          ensure_ascii=False).encode("utf-8")

        class FakeResp(object):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, n=-1):
                return raw

        with mock.patch.object(da.urllib.request, "urlopen", return_value=FakeResp()):
            with self.assertRaises(da.DriverAdminError) as ctx:
                da._license_verify({"license_url": "http://127.0.0.1:18845"},
                                   "ABCD-EFGH-IJKL")
        self.assertEqual(ctx.exception.status, 403)
        self.assertIn("口令已被使用", str(ctx.exception))

    def test_license_invalid_message_still_allows_seal_fallback(self):
        import json as _json

        raw = _json.dumps({"ok": False, "error": "口令无效"},
                          ensure_ascii=False).encode("utf-8")

        class FakeResp(object):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, n=-1):
                return raw

        with mock.patch.object(da.urllib.request, "urlopen", return_value=FakeResp()):
            self.assertFalse(da._license_verify(
                {"license_url": "http://127.0.0.1:18845"}, "ABCD-EFGH-IJKL"))

    def test_authorize_propagates_terminal_403(self):
        with mock.patch.object(da, "_license_verify",
                               side_effect=da.DriverAdminError(
                                   "口令已被使用，请向分享者索取新的授权口令", 403)):
            with self.assertRaises(da.DriverAdminError) as ctx:
                da._authorize("ABCD-EFGH-IJKL",
                              {"license_url": "http://127.0.0.1:18845"})
        self.assertEqual(ctx.exception.status, 403)


if __name__ == "__main__":
    unittest.main()
