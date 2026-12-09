#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""「驱动」页后端：授权口令 + 远程拉取驱动/站点配置包 + 登记 fnmedia 源。

授权口令由发行者预设，随包只带 PBKDF2-HMAC-SHA256(随机 16 字节盐, 600000 轮)
哈希（proxy/driver_license.py，可用 FNM_DRIVER_SEAL_SALT/HASH/ITER 覆盖）：
使用者只能输入作者的口令解锁与安装，不能在页面自行设定或修改口令。

安全边界：
- 哈希只与输入对比（hmac.compare_digest），不回显；错误按来源 IP 持久化限流；
- 解锁后签发内存令牌（默认 30 分钟），管理接口用 X-Driver-Token 校验；
- 启用驱动必须再次校验同一口令；
- 远程配置包仅允许 http(s)、≤2MB、拒绝内嵌凭据/链路本地/跨主机内网地址
  （本机引擎地址的主机例外），重定向后的最终地址同样复查。
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import state_paths

_STATE_NAME = "driver_admin.json"
_LOCK = threading.RLock()
_SESSIONS: dict[str, float] = {}
_SESSION_TTL = 30 * 60
_MAX_BUNDLE = 2 * 1024 * 1024
_MAX_SITES = 200
_TIMEOUT = 10.0
# 站点探测/校验要抓首页、分类页、详情页和清单，首次常常 1-2 分钟（DNS/TLS 冷启动更慢）
_ENGINE_SLOW_TIMEOUT = 180.0
_ITERATIONS = 600_000      # 封印哈希默认轮数（proxy/driver_license.py 可覆盖）
_FAIL_WINDOW = 300.0
_FAIL_LIMIT = 5           # 同一来源：5 次 / 5 分钟
_GLOBAL_FAIL_LIMIT = 20   # 全站：20 次 / 5 分钟（限制分布式轮询，又不容易把主人锁死）

_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{1,64}$")
_SUFFIX_RE = re.compile(r"^[a-z0-9](?:[a-z0-9\-]{0,62}\.)+[a-z]{2,24}$")

DEFAULTS = {
    "engine_url": "http://127.0.0.1:18831",
    "bundle_url": "",
    "engine_token": "",
    "enabled": False,
    "sites": [],
    "source_ids": [],
    "source_map": {},
    "version": "",
    "last_pull_at": 0,
    "last_pull_ok": False,
    "last_error": "",
    "fails": [],
    "updated_at": 0,
}


class DriverAdminError(Exception):
    """带 HTTP 状态码的管理错误，路由层直接映射成 JSON。"""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _state_dir() -> str:
    """专用子目录，权限 0700：同机其他账号无法读取或替换口令状态。"""
    path = state_paths.data_dir("driver")
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def _path() -> str:
    path = os.path.join(_state_dir(), _STATE_NAME)
    legacy = os.path.join(state_paths.data_dir(), _STATE_NAME)
    if not os.path.exists(path) and os.path.exists(legacy):
        try:
            os.replace(legacy, path)
            os.chmod(path, 0o600)
        except OSError:
            pass
    return path


def _read() -> dict:
    try:
        with open(_path(), "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except FileNotFoundError:
        raw = {}
    except (OSError, ValueError):
        raw = {}
    state = json.loads(json.dumps(DEFAULTS))
    if isinstance(raw, dict):
        state.update({k: v for k, v in raw.items() if k in state})
    return state


def _write(state: dict) -> None:
    state = dict(state)
    state["updated_at"] = int(time.time())
    path = _path()
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=2)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _digest(passphrase: str, salt_hex: str,
            iterations: int = _ITERATIONS) -> str:
    return hashlib.pbkdf2_hmac(
        "sha256", passphrase.encode("utf-8"),
        bytes.fromhex(salt_hex), int(iterations or _ITERATIONS)).hex()


def _norm_code(value) -> str:
    """口令输入归一化：去首尾空白、统一大写（与 tools/driver_license.py 一致）。"""
    return str(value or "").strip().upper()


def _seal() -> tuple:
    """授权口令封印 (salt_hex, hash_hex, iterations)。

    默认取自随包的 proxy/driver_license.py；环境变量
    FNM_DRIVER_SEAL_SALT / FNM_DRIVER_SEAL_HASH / FNM_DRIVER_SEAL_ITER 可覆盖
    （私有部署或调试时无需重写文件）。
    """
    salt = str(os.environ.get("FNM_DRIVER_SEAL_SALT") or "").strip()
    digest = str(os.environ.get("FNM_DRIVER_SEAL_HASH") or "").strip()
    raw_iter = str(os.environ.get("FNM_DRIVER_SEAL_ITER") or "").strip()
    if not (salt and digest):
        try:
            import driver_license as license_mod  # type: ignore
        except Exception:  # noqa: BLE001
            license_mod = None
        if license_mod is not None:
            salt = salt or str(getattr(license_mod, "SALT_HEX", "") or "").strip()
            digest = digest or str(getattr(license_mod, "HASH_HEX", "") or "").strip()
            raw_iter = raw_iter or str(getattr(license_mod, "ITERATIONS", "") or "")
    try:
        iterations = int(raw_iter or _ITERATIONS)
    except (TypeError, ValueError):
        iterations = _ITERATIONS
    return salt, digest, max(iterations, 1)


def sealed() -> bool:
    """本版本是否带有授权口令封印。"""
    salt, digest, _ = _seal()
    return bool(salt and digest)


def _verify_code(passphrase: str) -> bool:
    salt, digest, iterations = _seal()
    if not (salt and digest):
        return False
    try:
        got = _digest(_norm_code(passphrase), salt, iterations)
    except ValueError:
        return False
    return hmac.compare_digest(got, digest)


def _recent_fails(state: dict, now: float) -> list:
    rows = state.get("fails") or []
    keep = []
    for row in rows:
        try:
            ts, ip = float(row[0]), str(row[1])
        except (TypeError, ValueError, IndexError):
            continue
        if now - ts < _FAIL_WINDOW:
            keep.append([ts, ip])
    return keep


def _note_fail(state: dict, ip: str = "") -> None:
    now = time.time()
    keep = _recent_fails(state, now)
    keep.append([now, str(ip or "")])
    state["fails"] = keep
    _write(state)


def _check_throttle(state: dict, ip: str = "") -> None:
    now = time.time()
    keep = _recent_fails(state, now)
    same_ip = [r for r in keep if r[1] == str(ip or "")]
    if len(same_ip) >= _FAIL_LIMIT or len(keep) >= _GLOBAL_FAIL_LIMIT:
        raise DriverAdminError("口令错误次数过多，请 5 分钟后再试", 429)


def _clear_fails(state: dict, ip: str = "") -> None:
    now = time.time()
    state["fails"] = [r for r in _recent_fails(state, now)
                      if r[1] != str(ip or "")]
    _write(state)


def _public_url(url: str, label: str = "地址") -> str:
    value = str(url or "").strip()
    if not value:
        raise DriverAdminError("需要%s" % label)
    if len(value) > 500 or any(ch in value for ch in "\r\n\t "):
        raise DriverAdminError("%s不合法" % label)
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise DriverAdminError("%s需为 http(s):// 地址" % label)
    if parsed.username or parsed.password:
        raise DriverAdminError("%s不能包含账号密码" % label)
    return value


def _host_ips(host: str) -> set:
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError as exc:
        raise DriverAdminError("无法解析主机 %s：%s" % (host, exc))
    out = set()
    for info in infos:
        try:
            out.add(ipaddress.ip_address(info[4][0]))
        except ValueError:
            continue
    return out


def _check_remote(url: str, engine_url: str, label: str = "配置包地址") -> None:
    """阻止把管理端当跳板访问内网：内网/回环只允许引擎自身主机。"""
    parsed = urllib.parse.urlsplit(url)
    engine_host = (urllib.parse.urlsplit(engine_url).hostname or "").lower()
    host = (parsed.hostname or "").lower()
    if not host:
        raise DriverAdminError("%s缺少主机名" % label)
    for ip in _host_ips(host):
        if ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
            raise DriverAdminError("%s指向保留地址，已拒绝" % label)
        if (ip.is_loopback or ip.is_private) and host != engine_host:
            raise DriverAdminError("%s指向内网地址，已拒绝" % label)


def _fetch(url: str, timeout: float = _TIMEOUT,
           headers: dict | None = None) -> tuple[str, bytes]:
    merged = {"User-Agent": "fnmedia-driver/1.0", "Accept": "application/json"}
    if isinstance(headers, dict):
        merged.update({str(k): str(v) for k, v in headers.items() if v})
    req = urllib.request.Request(url, headers=merged)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            raw = resp.read(_MAX_BUNDLE + 1)
            final = resp.geturl() or url
    except urllib.error.HTTPError as exc:
        raise DriverAdminError("拉取配置包失败：HTTP %s" % exc.code, 502)
    except Exception as exc:  # noqa: BLE001
        raise DriverAdminError("拉取配置包失败：%s" % str(exc)[:160], 502)
    if status != 200:
        raise DriverAdminError("拉取配置包失败：HTTP %s" % status, 502)
    if len(raw) > _MAX_BUNDLE:
        raise DriverAdminError("配置包超过 2MB，已拒绝", 413)
    return final, raw


def _engine_headers(state: dict) -> dict:
    """引擎管理令牌（HGE_ADMIN_TOKEN）：非回环访问必须带。"""
    token = str(state.get("engine_token") or "").strip()
    return {"X-HGE-Token": token} if token else {}


def _engine_json(state: dict, path: str, payload: dict | None = None,
                 timeout: float = 20.0) -> dict:
    """调用引擎管理接口，返回解析后的 JSON；错误统一成 DriverAdminError。"""
    engine = _public_url(state.get("engine_url") or "http://127.0.0.1:18831",
                         "引擎地址")
    url = engine.rstrip("/") + path
    _check_remote(url, engine, "引擎地址")
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"User-Agent": "fnmedia-driver/1.0",
               "Accept": "application/json"}
    headers.update(_engine_headers(state))
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(
        url, data=data, headers=headers, method="POST" if data is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(_MAX_BUNDLE + 1)
            status = getattr(resp, "status", 200)
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            body = exc.read(8192)
            obj = json.loads(body.decode("utf-8", "replace"))
            if isinstance(obj, dict):
                detail = str(obj.get("error") or obj.get("msg") or "")[:200]
        except Exception:  # noqa: BLE001
            detail = ""
        raise DriverAdminError(
            "引擎返回 HTTP %s%s" % (exc.code, ("：" + detail) if detail else ""),
            502 if exc.code >= 500 else 400)
    except Exception as exc:  # noqa: BLE001
        raise DriverAdminError("连接引擎失败：%s" % str(exc)[:160], 502)
    if status != 200:
        raise DriverAdminError("引擎返回 HTTP %s" % status, 502)
    if len(raw) > _MAX_BUNDLE:
        raise DriverAdminError("引擎响应超过 2MB，已拒绝", 413)
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise DriverAdminError("引擎响应不是有效 JSON", 502)
    if not isinstance(obj, dict):
        raise DriverAdminError("引擎响应需为 JSON 对象", 502)
    return obj


def _engine_slow(state: dict, path: str, payload: dict | None = None) -> dict:
    """站点新增/修改/校验：引擎要实抓多个页面，给足 180 秒。"""
    return _engine_json(state, path, payload, timeout=_ENGINE_SLOW_TIMEOUT)


def _fetch_bundle(state: dict, url: str, fetcher=None) -> tuple[str, bytes]:
    headers = _engine_headers(state)
    if fetcher is None:
        return _fetch(url, headers=headers)
    if headers:
        try:
            return fetcher(url, headers=headers)
        except TypeError:
            return fetcher(url)
    return fetcher(url)


def _engine_result(result: dict, action: str, status: int = 422) -> dict:
    """把引擎 {ok:false,...} 统一抛成带可读信息的错误。"""
    if result.get("ok"):
        return result
    message = str(result.get("error") or "").strip()
    if not message:
        verify = result.get("verify") if isinstance(result.get("verify"), dict) else {}
        message = str(verify.get("error") or "").strip()
    raise DriverAdminError(message or ("%s失败" % action), status)


def _parse_bundle(raw: bytes, engine_url: str) -> tuple[str, list]:
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise DriverAdminError("配置包不是有效 JSON")
    if not isinstance(obj, dict):
        raise DriverAdminError("配置包需为 JSON 对象")
    entries = obj.get("sites")
    if entries is None:
        entries = obj.get("sources")
    if not isinstance(entries, list) or not entries:
        raise DriverAdminError("配置包缺少站点（sites/sources）")
    if len(entries) > _MAX_SITES:
        raise DriverAdminError("配置包站点过多（上限 %d）" % _MAX_SITES)
    version = str(obj.get("version") or "")[:40]
    sites = []
    for index, entry in enumerate(entries, 1):
        if not isinstance(entry, dict):
            raise DriverAdminError("配置包第 %d 个站点不是对象" % index)
        api = str(entry.get("api") or "").strip()
        if api:
            _public_url(api, "站点接口")
            _check_remote(api, engine_url, "站点接口")
        sid = str(entry.get("id") or entry.get("site_id") or "").strip()
        if not sid:
            sid = "site%d" % index
        if not _ID_RE.match(sid):
            raise DriverAdminError("站点 id 只允许字母数字下划线短横线：%s" % sid[:40])
        name = str(entry.get("name") or sid).strip()[:60]
        suffixes = []
        for item in (entry.get("media_origin_suffixes") or []):
            suffix = str(item or "").strip().lower()
            if suffix and _SUFFIX_RE.match(suffix) and suffix not in suffixes:
                suffixes.append(suffix)
        sites.append({
            "id": sid,
            "name": name,
            "driver": str(entry.get("driver") or "")[:20],
            "enabled": bool(entry.get("enabled", True)),
            "verified": bool(entry.get("verified", False)),
            "api": api,
            "media_origin_suffixes": suffixes,
        })
    return version, sites


def _store(store=None):
    if store is not None:
        return store
    import config
    return config.config


def _find_source_id(store, api: str) -> str:
    wanted = str(api or "").rstrip("/").lower()
    for row in store.all_sources():
        if str(row.get("api") or "").rstrip("/").lower() == wanted:
            return str(row.get("id") or "")
    return ""


def _set_enabled(store, ids, enabled: bool) -> int:
    wanted = {x for x in ids if x}
    if not wanted:
        return 0
    changed = 0
    cfg = store.get()
    for row in cfg.get("sources", []):
        if row.get("id") in wanted and bool(row.get("enabled")) != bool(enabled):
            row["enabled"] = bool(enabled)
            changed += 1
    if changed:
        store.save({"sources": cfg.get("sources", [])})
    return changed


def _reconcile(state: dict, engine: str, bundle_url: str,
                store=None, fetcher=None) -> dict:
    """按引擎配置包对齐 fnmedia 源：新增/恢复启用、停用已关闭、删除已移除。"""
    final, raw = _fetch_bundle(state, bundle_url, fetcher)
    _check_remote(final, engine)
    version, sites = _parse_bundle(raw, engine)
    store = _store(store)
    mapping, registered, warnings = {}, [], []
    for site in sites:
        if not site["enabled"]:
            continue
        api = site["api"] or "%s/s/%s/provide/vod/at/json" % (
            engine.rstrip("/"), site["id"])
        ok, info = store.add_source(site["name"] or site["id"], api,
                                    enabled=True, standalone=False,
                                    cms_style="auto")
        sid = info if ok else _find_source_id(store, api)
        if not sid:
            warnings.append("%s：%s" % (site["name"] or site["id"], info))
            continue
        if not ok:
            _set_enabled(store, [sid], True)
        mapping[site["id"]] = sid
        registered.append(sid)
    present = {site["id"] for site in sites}
    old_map = dict(state.get("source_map") or {})
    disabled, removed = [], []
    for site_id, sid in old_map.items():
        if site_id in mapping:
            continue
        if site_id in present:
            disabled.append(sid)
        else:
            removed.append(sid)
    if disabled:
        _set_enabled(store, disabled, False)
    for sid in removed:
        try:
            store.remove_source(sid)
        except Exception:  # noqa: BLE001
            pass
    state.update({"sites": sites, "source_map": mapping,
                  "source_ids": list(dict.fromkeys(registered))})
    return {"version": version, "sites": sites,
            "registered": len(registered), "warnings": warnings,
            "disabled": len(disabled), "removed": len(removed)}


def _pull(state: dict, engine: str, bundle_url: str, store=None,
          fetcher=None) -> dict:
    detail = _reconcile(state, engine, bundle_url, store=store, fetcher=fetcher)
    state.update({"enabled": True, "engine_url": engine,
                  "bundle_url": bundle_url, "version": detail["version"],
                  "last_pull_at": int(time.time()), "last_pull_ok": True,
                  "last_error": ""})
    _write(state)
    return {"ok": True, "version": detail["version"],
            "generated_at": int(time.time()), "engine_url": engine,
            "bundle_url": bundle_url, "sites": detail["sites"],
            "registered": detail["registered"],
            "warnings": detail["warnings"]}


def _new_session() -> str:
    token = secrets.token_urlsafe(24)
    now = time.time()
    with _LOCK:
        for key, exp in list(_SESSIONS.items()):
            if exp <= now:
                _SESSIONS.pop(key, None)
        _SESSIONS[token] = now + _SESSION_TTL
    return token


def _session_ok(token: str) -> bool:
    if not token:
        return False
    with _LOCK:
        exp = _SESSIONS.get(token)
        if not exp:
            return False
        if exp <= time.time():
            _SESSIONS.pop(token, None)
            return False
        return True


def _require_session(token: str) -> None:
    if not _session_ok(token):
        raise DriverAdminError("管理窗口未解锁或会话已过期，请重新输入口令", 401)


def status(token: str = "") -> dict:
    state = _read()
    is_sealed = sealed()
    locked = (not is_sealed) or (not _session_ok(token))
    data = {"sealed": is_sealed, "has_pass": is_sealed, "locked": locked,
            "enabled": bool(state.get("enabled")),
            "sites_count": len(state.get("sites") or []),
            "version": state.get("version", ""),
            "setup_required": False}
    if locked:
        return data
    data.update({
        "engine_url": state.get("engine_url", ""),
        "bundle_url": state.get("bundle_url", ""),
        "has_engine_token": bool(state.get("engine_token")),
        "sites": state.get("sites") or [],
        "source_ids": state.get("source_ids") or [],
        "last_pull_at": int(state.get("last_pull_at") or 0),
        "last_pull_ok": bool(state.get("last_pull_ok")),
        "last_error": state.get("last_error", ""),
    })
    return data


def unlock(passphrase: str, ip: str = "") -> dict:
    state = _read()
    if not sealed():
        raise DriverAdminError(
            "本版本未配置授权口令（proxy/driver_license.py），驱动安装不可用", 503)
    _check_throttle(state, ip)
    if not _verify_code(passphrase):
        _note_fail(state, ip)
        raise DriverAdminError("授权口令不正确", 403)
    _clear_fails(state, ip)
    token = _new_session()
    return {"token": token, "status": status(token)}


def set_pass(token: str = "", old: str = "", new: str = "", setup: str = "",
             ip: str = "") -> dict:
    """授权口令由发行版封印，页面不允许修改。"""
    raise DriverAdminError(
        "授权口令由发行者预设，不能在页面修改；如需更换请联系发行者重新打包", 403)


def save_config(token: str, engine_url: str = "",
                bundle_url: str = "", engine_token=None) -> dict:
    _require_session(token)
    state = _read()
    _apply_engine_token(state, engine_token)
    engine = _public_url(engine_url or state.get("engine_url") or "",
                         "引擎地址")
    bundle = str(bundle_url if bundle_url is not None
                 else state.get("bundle_url") or "").strip()
    if bundle:
        bundle = _public_url(bundle, "配置包地址")
        _check_remote(bundle, engine)
    state.update({"engine_url": engine, "bundle_url": bundle})
    _write(state)
    return {"ok": True, "status": status(token)}


def enable(token: str, passphrase: str, engine_url: str = "",
           bundle_url: str = "", store=None, fetcher=None,
           ip: str = "") -> dict:
    _require_session(token)
    state = _read()
    if not sealed():
        raise DriverAdminError(
            "本版本未配置授权口令（proxy/driver_license.py），驱动安装不可用", 503)
    _check_throttle(state, ip)
    if not _verify_code(passphrase):
        _note_fail(state, ip)
        raise DriverAdminError("授权口令不正确", 403)
    _clear_fails(state, ip)
    engine = _public_url(engine_url or state.get("engine_url") or "",
                         "引擎地址")
    bundle = str(bundle_url or state.get("bundle_url") or "").strip()
    if not bundle:
        bundle = engine.rstrip("/") + "/admin/bundle.json"
    bundle = _public_url(bundle, "配置包地址")
    _check_remote(bundle, engine)
    try:
        return _pull(state, engine, bundle, store=store, fetcher=fetcher)
    except DriverAdminError as exc:
        state.update({"last_error": str(exc), "last_pull_ok": False})
        _write(state)
        raise


def pull(token: str, store=None, fetcher=None) -> dict:
    _require_session(token)
    state = _read()
    if not state.get("enabled"):
        raise DriverAdminError("驱动尚未启用，请先启用")
    engine = state.get("engine_url") or "http://127.0.0.1:18831"
    bundle = state.get("bundle_url") or (engine.rstrip("/") + "/admin/bundle.json")
    _check_remote(bundle, engine)
    try:
        return _pull(state, engine, bundle, store=store, fetcher=fetcher)
    except DriverAdminError as exc:
        state.update({"last_error": str(exc), "last_pull_ok": False})
        _write(state)
        raise


def _engine_of(state: dict, engine_url: str = "") -> str:
    return _public_url(engine_url or state.get("engine_url")
                       or "http://127.0.0.1:18831", "引擎地址")


def _apply_engine_token(state: dict, engine_token) -> None:
    if engine_token is not None:
        state["engine_token"] = str(engine_token or "").strip()[:200]


def _after_engine_change(state: dict, token: str, engine: str,
                         store=None, fetcher=None,
                         extra: dict | None = None) -> dict:
    """站点变更后立即对齐本地源；驱动未启用时只维护站点表。"""
    payload = dict(extra or {})
    if state.get("enabled"):
        bundle = state.get("bundle_url") or (
            engine.rstrip("/") + "/admin/bundle.json")
        bundle = _public_url(bundle, "配置包地址")
        _check_remote(bundle, engine)
        try:
            detail = _reconcile(state, engine, bundle,
                                store=store, fetcher=fetcher)
        except DriverAdminError as exc:
            state.update({"last_error": str(exc), "last_pull_ok": False})
            _write(state)
            raise
        state.update({"engine_url": engine, "last_pull_at": int(time.time()),
                      "last_pull_ok": True, "last_error": ""})
        payload.update({"registered": detail["registered"],
                        "warnings": detail["warnings"]})
    else:
        state["engine_url"] = engine
        sites = list(state.get("sites") or [])
        changed = payload.get("site")
        if isinstance(changed, dict) and changed.get("id"):
            sites = [s for s in sites if s.get("id") != changed["id"]]
            sites.append({k: changed.get(k) for k in
                          ("id", "name", "driver", "enabled", "verified",
                           "api", "media_origin_suffixes")})
        removed = payload.get("removed")
        if removed:
            sites = [s for s in sites if s.get("id") != removed]
            mapping = dict(state.get("source_map") or {})
            mapping.pop(removed, None)
            state["source_map"] = mapping
        state["sites"] = sites
    _write(state)
    payload.update({"ok": True, "sites": state.get("sites") or [],
                    "status": status(token)})
    return payload


def site_add(token: str = "", url: str = "", name: str = "",
             site_id: str = "", engine_url: str = "",
             engine_token=None, store=None, fetcher=None,
             requester=None) -> dict:
    """经引擎自动探测并新增站点；成功后立刻对齐 fnmedia 源。"""
    _require_session(token)
    state = _read()
    if not state.get("enabled"):
        raise DriverAdminError("驱动尚未启用，请先输入口令启用驱动", 409)
    engine = _engine_of(state, engine_url)
    _apply_engine_token(state, engine_token)
    body = {"url": _public_url(url, "站点地址"), "verify": True, "save": True}
    label = str(name or "").strip()[:60]
    if label:
        body["name"] = label
    sid = str(site_id or "").strip()
    if sid:
        if not _ID_RE.match(sid):
            raise DriverAdminError("站点 id 只允许字母、数字、下划线、短横线（≤64）")
        body["site_id"] = sid
    call = requester or _engine_slow
    result = _engine_result(call(state, "/admin/sites/add", body), "添加站点")
    return _after_engine_change(
        state, token, engine, store=store, fetcher=fetcher,
        extra={"site_id": result.get("site_id") or sid,
               "site": result.get("site")})


def site_update(token: str = "", site_id: str = "", name=None, enabled=None,
                url: str = "", verify: bool = True, engine_url: str = "",
                engine_token=None, store=None, fetcher=None,
                requester=None) -> dict:
    """改站点名称/启用状态/地址（地址会重新探测），可选重新校验。"""
    _require_session(token)
    state = _read()
    sid = str(site_id or "").strip()
    if not sid:
        raise DriverAdminError("需要站点 id")
    engine = _engine_of(state, engine_url)
    _apply_engine_token(state, engine_token)
    body = {"id": sid, "verify": bool(verify)}
    if name is not None:
        body["name"] = str(name).strip()[:60]
    if enabled is not None:
        body["enabled"] = bool(enabled)
    if url:
        body["url"] = _public_url(url, "站点地址")
    call = requester or _engine_slow
    result = _engine_result(call(state, "/admin/sites/update", body), "更新站点")
    return _after_engine_change(
        state, token, engine, store=store, fetcher=fetcher,
        extra={"site_id": sid, "site": result.get("site"),
               "changed": result.get("changed")})


def site_remove(token: str = "", site_id: str = "", engine_url: str = "",
                engine_token=None, store=None, fetcher=None,
                requester=None) -> dict:
    """删除引擎站点，并移除对应的 fnmedia 自定义源。"""
    _require_session(token)
    state = _read()
    sid = str(site_id or "").strip()
    if not sid:
        raise DriverAdminError("需要站点 id")
    engine = _engine_of(state, engine_url)
    _apply_engine_token(state, engine_token)
    call = requester or _engine_json
    result = _engine_result(call(state, "/admin/sites/remove", {"id": sid}),
                            "删除站点")
    return _after_engine_change(
        state, token, engine, store=store, fetcher=fetcher,
        extra={"removed": sid, "site_id": sid,
               "site": result.get("site")})


def site_verify(token: str = "", site_id: str = "", engine_url: str = "",
                engine_token=None, store=None, fetcher=None,
                requester=None) -> dict:
    """重新校验引擎站点（刷新白名单），随后对齐本地源。"""
    _require_session(token)
    state = _read()
    sid = str(site_id or "").strip()
    if not sid:
        raise DriverAdminError("需要站点 id")
    engine = _engine_of(state, engine_url)
    _apply_engine_token(state, engine_token)
    call = requester or _engine_slow
    result = _engine_result(
        call(state, "/admin/sites/verify", {"id": sid, "refresh_policy": True}),
        "校验站点")
    return _after_engine_change(
        state, token, engine, store=store, fetcher=fetcher,
        extra={"site_id": sid, "site": result.get("site"),
               "verify": result.get("verify")})


def disable(token: str, store=None) -> dict:
    _require_session(token)
    state = _read()
    count = _set_enabled(_store(store), state.get("source_ids") or [], False)
    state.update({"enabled": False, "last_pull_ok": bool(state.get("last_pull_ok"))})
    _write(state)
    return {"ok": True, "disabled": count, "status": status(token)}
