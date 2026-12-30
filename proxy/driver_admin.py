#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""「驱动」页后端：授权口令 + 远程拉取驱动/站点配置包 + 登记 fnmedia 源。

授权口令由发行者预设，随包只带 PBKDF2-HMAC-SHA256(随机 16 字节盐, 600000 轮)
哈希（proxy/driver_license.py，可用 FNM_DRIVER_SEAL_SALT/HASH/ITER 覆盖）：
使用者只能输入作者的口令解锁与安装，不能在页面自行设定或修改口令。

安全边界：
- 哈希只与输入对比（hmac.compare_digest），不回显；错误按来源 IP 持久化限流；
- 解锁后签发令牌（默认 7 天，落盘保存 token 的 sha256，刷新页面/服务重启仍有效，可主动锁定），
  管理接口用 X-Driver-Token 校验；解锁即代表口令已通过，启用等管理操作不再重复索取口令
  （旧客户端仍传 pass 时继续校验，避免静默忽略错误口令）；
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
_SESSIONS: dict[str, float] = {}   # sha256(token) -> 过期时间戳
_SESSIONS_LOADED = False
_SESSION_TTL = 7 * 24 * 3600       # 7 天：网页记住令牌后不必每次进页面都输口令
_SESSIONS_NAME = "sessions.json"
_MAX_BUNDLE = 2 * 1024 * 1024
_MAX_SITES = 200
_TIMEOUT = 10.0
# 站点探测/校验要抓首页、分类页、详情页和清单，首次常常 1-2 分钟（DNS/TLS 冷启动更慢）
_ENGINE_SLOW_TIMEOUT = 180.0
_LICENSE_TIMEOUT = 8.0     # 本地授权服务（fnmedia-license）校验超时
_ITERATIONS = 600_000      # 封印哈希默认轮数（proxy/driver_license.py 可覆盖）
_FAIL_WINDOW = 300.0
_FAIL_LIMIT = 5           # 同一来源：5 次 / 5 分钟
_GLOBAL_FAIL_LIMIT = 20   # 全站：20 次 / 5 分钟（限制分布式轮询，又不容易把主人锁死）

_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{1,64}$")
_SUFFIX_RE = re.compile(r"^[a-z0-9](?:[a-z0-9\-]{0,62}\.)+[a-z]{2,24}$")

# 引擎地址内置为本机回环；授权服务地址**不写进发行物**（公开构建里没有任何
# 可被扫描/抓取的服务器地址），只从本机环境读取。授权服务与本应用同机，
# 校验走 127.0.0.1，不经过公网域名或 DNS。
BUILTIN_ENGINE_URL = (os.environ.get("FNM_DRIVER_ENGINE_URL")
                      or "http://127.0.0.1:18831").strip()
BUILTIN_LICENSE_URL = (os.environ.get("FNM_DRIVER_LICENSE_URL") or "").strip()
# 授权服务所在机器的本机密钥文件（0600，只有 root/fnmedia-license 可读），
# 用它证明校验请求来自本机驱动进程，而不是公网上的任意扫描器。
def _default_license_env_file() -> str:
    """按应用数据目录向上推导同级 @appdata 里的授权服务密钥文件。

    默认布局 <卷>/@appdata/fnmedia-license/state/engine.env；不写死卷标/安装位，
    换安装目录或换卷仍能命中。找不到时返回空串（授权校验退回发行者封印口令），
    需要异机部署时用 FNM_DRIVER_LICENSE_ENV_FILE 指定。
    """
    try:
        base = os.path.abspath(state_paths.data_dir())
    except Exception:
        return ""
    tail = os.path.join("fnmedia-license", "state", "engine.env")
    cur = base
    for _ in range(8):
        parent = os.path.dirname(cur)
        if not parent or parent == cur:
            break
        cur = parent
        for cand in (os.path.join(cur, tail),
                     os.path.join(cur, "@appdata", tail)):
            if os.path.isfile(cand):
                return cand
    return ""


LICENSE_ENV_FILE = (os.environ.get("FNM_DRIVER_LICENSE_ENV_FILE") or "").strip() \
    or _default_license_env_file()
LICENSE_VERIFY_HEADER = "X-FNM-Verify-Key"
# 授权服务判定为「终态」的拒绝原因：这类口令已作废，不能再回退封印校验。
_LICENSE_TERMINAL = ("口令已被使用", "口令已吊销", "口令已过期")

DEFAULTS = {
    "engine_url": BUILTIN_ENGINE_URL,
    "bundle_url": "",
    "engine_token": "",
    # 内置授权服务（发行者的 fnmedia-license 公网入口）；使用者的授权码由它签发。
    "license_url": BUILTIN_LICENSE_URL,
    "license_ok_at": 0,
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
    # 两个地址内置：旧状态里被改过的值一律丢弃，页面也没有入口可改。
    # 内置值为空（离线构建 / 单元测试）时保留状态里的值，便于自建授权服务。
    state["engine_url"] = (BUILTIN_ENGINE_URL or state.get("engine_url")
                           or DEFAULTS["engine_url"])
    state["license_url"] = BUILTIN_LICENSE_URL or state.get("license_url") or ""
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


def _license_base(state: dict) -> str:
    """本地授权服务地址（fnmedia-license）；留空表示只用发行者封印口令。"""
    raw = str(state.get("license_url") or "").strip()
    if not raw:
        return ""
    return _public_url(raw, "授权服务地址").rstrip("/")


def _license_verify_key() -> str:
    """本机授权服务的校验密钥；只从环境或 0600 文件读取，绝不下发页面。"""
    key = str(os.environ.get("FNM_DRIVER_LICENSE_KEY") or "").strip()
    if key:
        return key
    try:
        with open(LICENSE_ENV_FILE, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                name, _, value = line.partition("=")
                if name.strip() == "FNM_LICENSE_VERIFY_KEY":
                    return value.strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def _license_verify(state: dict, passphrase: str) -> bool:
    """向本地授权服务校验口令。

    返回 True 表示服务确认有效；False 表示服务明确拒绝或未配置；
    服务不可达/异常时抛 DriverAdminError(502)，由 _authorize 回退封印校验，
    避免授权服务临时故障把发行者自己锁在门外。
    """
    base = _license_base(state)
    if not base:
        return False
    payload = json.dumps({
        "code": _norm_code(passphrase),
        "client": socket.gethostname(),
    }).encode("utf-8")
    headers = {"Content-Type": "application/json",
               "User-Agent": "fnmedia-driver/1.0"}
    verify_key = _license_verify_key()
    if verify_key:
        headers[LICENSE_VERIFY_HEADER] = verify_key
    req = urllib.request.Request(
        base + "/api/verify", data=payload, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=_LICENSE_TIMEOUT) as resp:
            raw = resp.read(65536)
    except urllib.error.HTTPError as exc:
        if exc.code in (400, 401, 403, 404, 409):
            return False
        if exc.code == 429:
            detail = ""
            try:
                obj = json.loads(exc.read(4096).decode("utf-8", "replace"))
                detail = str(obj.get("error") or "")
            except Exception:  # noqa: BLE001
                pass
            raise DriverAdminError(
                "授权服务限流：" + (detail or "请求过于频繁，请稍后再试"), 429)
        raise DriverAdminError("授权服务返回 HTTP %s" % exc.code, 502)
    except Exception as exc:  # noqa: BLE001
        raise DriverAdminError("连接授权服务失败：%s" % str(exc)[:160], 502)
    try:
        obj = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return False
    if not isinstance(obj, dict):
        return False
    if obj.get("ok"):
        state["license_ok_at"] = int(time.time())
        return True
    message = str(obj.get("error") or "").strip()
    if message in _LICENSE_TERMINAL:
        # 一次性口令用过即失效：如实告知，别退化成「口令不正确」或回退封印。
        raise DriverAdminError(message + "，请向分享者索取新的授权口令", 403)
    return False


def _license_health(base: str, timeout: float = _LICENSE_TIMEOUT) -> dict:
    """读取授权服务健康信息（页面「测试连接」用）。"""
    req = urllib.request.Request(
        base + "/api/health", method="GET",
        headers={"Accept": "application/json",
                 "User-Agent": "fnmedia-driver/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(65536)
    except urllib.error.HTTPError as exc:
        raise DriverAdminError("授权服务返回 HTTP %s" % exc.code, 502)
    except Exception as exc:  # noqa: BLE001
        raise DriverAdminError("连接授权服务失败：%s" % str(exc)[:160], 502)
    try:
        obj = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        raise DriverAdminError("授权服务返回的不是 JSON", 502)
    if not isinstance(obj, dict) or not obj.get("ok"):
        raise DriverAdminError("授权服务未就绪（/api/health 返回异常）", 502)
    return obj


def _authorize(passphrase: str, state: dict) -> bool:
    """口令授权：先问本地授权服务，服务不可达时回退发行者封印哈希。"""
    try:
        if _license_verify(state, passphrase):
            return True
    except DriverAdminError as exc:
        # 限流与终态（已使用/已吊销/已过期）要如实告诉用户，
        # 否则会被当成「口令不正确」反复重试，或错误地回退封印校验。
        if getattr(exc, "status", 0) in (403, 429):
            raise
    return _verify_code(passphrase)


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


def _check_remote(url: str, engine_url: str, label: str = "配置包地址",
                  allowed_hosts=()) -> None:
    """阻止把管理端当跳板访问内网：内网/回环只允许引擎自身主机。

    引擎常常监听回环、同时在配置包里用对外地址（HGE_PUBLIC_BASE / 局域网 IP）
    给出 CMS 接口，两者是同机的不同名字；因此除引擎主机外，还允许调用方
    显式声明的主机（配置包自报的 base）。
    """
    parsed = urllib.parse.urlsplit(url)
    engine_host = (urllib.parse.urlsplit(engine_url).hostname or "").lower()
    owned = {str(h or "").strip().lower() for h in allowed_hosts}
    owned.add(engine_host)
    owned.discard("")
    host = (parsed.hostname or "").lower()
    if not host:
        raise DriverAdminError("%s缺少主机名" % label)
    for ip in _host_ips(host):
        if ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
            raise DriverAdminError("%s指向保留地址，已拒绝" % label)
        if (ip.is_loopback or ip.is_private) and host not in owned:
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
    base = str(obj.get("base") or "").strip()
    base_host = (urllib.parse.urlsplit(base).hostname or "").lower() if base else ""
    engine_base = str(engine_url or "").rstrip("/")
    engine_host = (urllib.parse.urlsplit(engine_base).hostname or "").lower()
    owned_hosts = {engine_host, base_host} - {""}
    sites = []
    for index, entry in enumerate(entries, 1):
        if not isinstance(entry, dict):
            raise DriverAdminError("配置包第 %d 个站点不是对象" % index)
        api = str(entry.get("api") or "").strip()
        if api:
            _public_url(api, "站点接口")
            _check_remote(api, engine_url, "站点接口",
                          allowed_hosts=(base_host,))
            parts = urllib.parse.urlsplit(api)
            if ((parts.hostname or "").lower() in owned_hosts
                    and parts.path.startswith("/s/")):
                # 统一改写成引擎地址：引擎自报的对外 base 与本机回环是同一实例，
                # 用引擎地址可避免同一站点因主机名不同被重复登记。
                api = engine_base + parts.path + (
                    ("?" + parts.query) if parts.query else "")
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


def _set_standalone(store, ids, standalone: bool = True) -> int:
    wanted = {x for x in ids if x}
    if not wanted:
        return 0
    changed = 0
    cfg = store.get()
    for row in cfg.get("sources", []):
        if row.get("id") in wanted and bool(row.get("standalone")) != bool(standalone):
            row["standalone"] = bool(standalone)
            changed += 1
    if changed:
        store.save({"sources": cfg.get("sources", [])})
    return changed


def _ensure_dongpian_priority(store, sid: str) -> None:
    """懂片帝模块的播放默认线：未显式设置时给懂片帝源最高优先级。"""
    if not sid:
        return
    cfg = store.get()
    pr = dict(cfg.get("source_priority") or {})
    if sid in pr:
        return
    pr[sid] = 90
    store.save({"source_priority": pr})


def _set_source_api(store, sid: str, api: str) -> int:
    if not sid or not api:
        return 0
    changed = 0
    cfg = store.get()
    for row in cfg.get("sources", []):
        if row.get("id") == sid and str(row.get("api") or "") != api:
            row["api"] = api
            changed += 1
    if changed:
        store.save({"sources": cfg.get("sources", [])})
    return changed


def _bundled_dongpian_api() -> str:
    try:
        import dongpian_bundled as _dpb
        base = _dpb.ensure_started()
        return (base.rstrip("/") + "/s/dongpian/provide/vod/at/json") if base else ""
    except Exception:  # noqa: BLE001
        return ""


def _reconcile(state: dict, engine: str, bundle_url: str,
                store=None, fetcher=None) -> dict:
    """按引擎配置包对齐 fnmedia 源：新增/恢复启用、停用已关闭、删除已移除。"""
    final, raw = _fetch_bundle(state, bundle_url, fetcher)
    _check_remote(final, engine)
    version, sites = _parse_bundle(raw, engine)
    store = _store(store)
    mapping, registered, warnings = {}, [], []
    _dp_api = _bundled_dongpian_api()
    if _dp_api:
        for row in store.all_sources():
            if "/s/dongpian/" in str(row.get("api") or "").lower() \
                    or str(row.get("name") or "") == "懂片帝":
                _set_source_api(store, row["id"], _dp_api)
    for site in sites:
        if not site["enabled"]:
            continue
        api = site["api"] or "%s/s/%s/provide/vod/at/json" % (
            engine.rstrip("/"), site["id"])
        if site["id"] == "dongpian" and _dp_api:
            api = _dp_api
        ok, info = store.add_source(site["name"] or site["id"], api,
                                    enabled=True,
                                    standalone=(site["id"] == "dongpian"),
                                    cms_style="auto")
        sid = info if ok else _find_source_id(store, api)
        if not sid:
            warnings.append("%s：%s" % (site["name"] or site["id"], info))
            continue
        if not ok:
            _set_enabled(store, [sid], True)
        if site["id"] == "dongpian":
            _set_standalone(store, [sid], True)
            _ensure_dongpian_priority(store, sid)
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


def _token_key(token: str) -> str:
    return hashlib.sha256(str(token or "").encode("utf-8")).hexdigest()


def _sessions_path() -> str:
    return os.path.join(_state_dir(), _SESSIONS_NAME)


def _load_sessions() -> None:
    """会话落盘：只保存 token 的 sha256，刷新页面或服务重启后不必重新输口令。"""
    global _SESSIONS_LOADED
    if _SESSIONS_LOADED:
        return
    _SESSIONS_LOADED = True
    try:
        with open(_sessions_path(), "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return
    now = time.time()
    if not isinstance(raw, dict):
        return
    for key, exp in raw.items():
        key = str(key)
        if not re.fullmatch(r"[0-9a-f]{64}", key):
            continue
        try:
            exp = float(exp)
        except (TypeError, ValueError):
            continue
        if exp > now:
            _SESSIONS.setdefault(key, exp)


def _save_sessions() -> None:
    path = _sessions_path()
    tmp = path + ".tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({k: int(v) for k, v in _SESSIONS.items()}, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _new_session() -> str:
    token = secrets.token_urlsafe(24)
    now = time.time()
    with _LOCK:
        _load_sessions()
        for key, exp in list(_SESSIONS.items()):
            if exp <= now:
                _SESSIONS.pop(key, None)
        _SESSIONS[_token_key(token)] = now + _SESSION_TTL
        _save_sessions()
    return token


def _session_ok(token: str) -> bool:
    if not token:
        return False
    with _LOCK:
        _load_sessions()
        key = _token_key(token)
        exp = _SESSIONS.get(key)
        if not exp:
            return False
        if exp <= time.time():
            _SESSIONS.pop(key, None)
            _save_sessions()
            return False
        return True


def lock(token: str = "") -> dict:
    """主动锁定：让网页上「锁定」按钮立即作废当前会话。"""
    with _LOCK:
        _load_sessions()
        if token and _SESSIONS.pop(_token_key(token), None):
            _save_sessions()
    return {"ok": True}


def _require_session(token: str) -> None:
    if not _session_ok(token):
        raise DriverAdminError("管理窗口未解锁或会话已过期，请重新输入口令", 401)


def status(token: str = "") -> dict:
    state = _read()
    is_sealed = sealed()
    try:
        license_url = _license_base(state)
    except DriverAdminError:
        license_url = ""
    configured = is_sealed or bool(license_url)
    locked = (not configured) or (not _session_ok(token))
    data = {"sealed": configured, "has_pass": configured,
            "has_license": bool(license_url), "locked": locked,
            "enabled": bool(state.get("enabled")),
            "sites_count": len(state.get("sites") or []),
            "version": state.get("version", ""),
            "setup_required": False}
    if locked:
        return data
    data.update({
        # 引擎/授权服务地址一律不回传浏览器：页面不需要它，泄露只会被用来扫服务器。
        "engine_ready": bool(state.get("engine_url")),
        "license_ready": bool(license_url),
        "bundle_url": state.get("bundle_url", ""),
        "license_ok_at": int(state.get("license_ok_at") or 0),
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
    if not (sealed() or _license_base(state)):
        raise DriverAdminError(
            "本版本未配置授权口令（proxy/driver_license.py 没有封印哈希，"
            "也没有内置授权服务），驱动安装不可用", 503)
    _check_throttle(state, ip)
    if not _authorize(passphrase, state):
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
                bundle_url: str = "", engine_token=None,
                license_url=None) -> dict:
    _require_session(token)
    state = _read()
    _apply_engine_token(state, engine_token)
    # 引擎地址、授权服务地址内置：请求里带的值一律忽略（旧页面缓存也不会生效）。
    engine = BUILTIN_ENGINE_URL or _public_url(
        engine_url or state.get("engine_url") or "", "引擎地址")
    bundle = str(bundle_url if bundle_url is not None
                 else state.get("bundle_url") or "").strip()
    if bundle:
        bundle = _public_url(bundle, "配置包地址")
        _check_remote(bundle, engine)
    if BUILTIN_LICENSE_URL:
        license_final = BUILTIN_LICENSE_URL
    elif license_url is not None:
        raw = str(license_url or "").strip()
        license_final = _public_url(raw, "授权服务地址").rstrip("/") if raw else ""
    else:
        license_final = state.get("license_url") or ""
    state.update({"engine_url": engine, "bundle_url": bundle,
                  "license_url": license_final})
    _write(state)
    return {"ok": True, "status": status(token)}


def license_test(token: str = "", license_url: str = "") -> dict:
    """测试授权服务连通性（GET /api/health），不需要驱动已启用。"""
    _require_session(token)
    state = _read()
    raw = str(license_url or "").strip() or str(state.get("license_url") or "").strip()
    if not raw:
        raise DriverAdminError("本版本未内置授权服务地址，请联系发行者", 400)
    base = _public_url(raw, "授权服务地址").rstrip("/")
    health = _license_health(base)
    return {"ok": True, "health": health}


def enable(token: str, passphrase: str, engine_url: str = "",
           bundle_url: str = "", store=None, fetcher=None,
           ip: str = "") -> dict:
    _require_session(token)
    state = _read()
    if not (sealed() or _license_base(state)):
        raise DriverAdminError(
            "本版本未配置授权口令（proxy/driver_license.py 没有封印哈希，"
            "也没有内置授权服务），驱动安装不可用", 503)
    # 会话令牌（由 unlock 用口令签发）就是本页的授权凭证；页面已经解锁后再次
    # 点「启用并拉取」不再要求重复输入口令。旧客户端若仍提交 pass，继续校验，
    # 以免错误口令被静默接受。
    if passphrase:
        _check_throttle(state, ip)
        if not _authorize(passphrase, state):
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


def site_detect(token: str = "", url: str = "", engine_url: str = "",
                engine_token=None, requester=None) -> dict:
    """只探测、不落盘：让用户先看到「这个网址被识别成什么」。"""
    _require_session(token)
    state = _read()
    if not state.get("enabled"):
        raise DriverAdminError("驱动尚未启用，请先输入口令启用驱动", 409)
    engine = _engine_of(state, engine_url)
    _apply_engine_token(state, engine_token)
    target = _public_url(url, "站点地址")
    path = "/admin/detect?url=" + urllib.parse.quote(target, safe="")
    call = requester or _engine_slow
    result = call(state, path)
    if not isinstance(result, dict):
        raise DriverAdminError("引擎探测结果不是 JSON 对象", 502)
    if "ok" not in result and result.get("error"):
        raise DriverAdminError(str(result.get("error"))[:300], 400)
    return {"detected": bool(result.get("ok")),
            "url": target,
            "detect": result}




def site_add(token: str = "", url: str = "", name: str = "",
             site_id: str = "", engine_url: str = "",
             engine_token=None, store=None, fetcher=None,
             requester=None, detect: dict | None = None) -> dict:
    """经引擎自动探测并新增站点；成功后立刻对齐 fnmedia 源。"""
    _require_session(token)
    state = _read()
    if not state.get("enabled"):
        raise DriverAdminError("驱动尚未启用，请先输入口令启用驱动", 409)
    engine = _engine_of(state, engine_url)
    _apply_engine_token(state, engine_token)
    body = {"url": _public_url(url, "站点地址"), "verify": True, "save": True}
    if isinstance(detect, dict) and detect.get("ok"):
        # 统一入口已经把探测结果带过来了：引擎直接按它建配置，不再重复探测。
        body["detect"] = detect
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
    verify = result.get("verify") if isinstance(result.get("verify"), dict) else {}
    return _after_engine_change(
        state, token, engine, store=store, fetcher=fetcher,
        extra={"site_id": result.get("site_id") or sid,
               "site": result.get("site"),
               "verify": verify,
               "steps": verify.get("steps") or result.get("steps") or []})


def _site_auto_lua(state: dict, token: str, engine: str, code: str,
                   base_hint: str, name: str, site_id: str, call, steps: list,
                   store=None, fetcher=None) -> dict:
    """粘贴的 lua 爬虫：交给引擎落盘 + 校验，再对齐 fnmedia 源。"""
    size = len(code.encode("utf-8"))
    if size > 512 * 1024:
        raise DriverAdminError("lua 爬虫代码过大（上限 512KB）")
    steps.append({"name": "读取 lua 爬虫代码", "ok": True, "ms": 1,
                  "detail": "%d 字节，交给引擎落盘并校验" % size})
    body: dict = {"text": code, "verify": True, "save": True}
    if base_hint:
        body["base"] = base_hint
    label = str(name or "").strip()[:60]
    if label:
        body["name"] = label
    sid = str(site_id or "").strip()
    if sid:
        if not _ID_RE.match(sid):
            raise DriverAdminError("站点 id 只允许字母、数字、下划线、短横线（≤64）")
        body["id"] = sid
    result = _engine_result(call(state, "/admin/lua/add", body), "接入 lua 爬虫")
    verify = result.get("verify") if isinstance(result.get("verify"), dict) else {}
    return _after_engine_change(
        state, token, engine, store=store, fetcher=fetcher,
        extra={"mode": "lua", "protocol": "lua",
               "site_id": result.get("site_id") or sid,
               "site": result.get("site"), "verify": verify,
               "detect": {}, "detect_steps": [],
               "steps": steps + list(verify.get("steps") or
                                     result.get("steps") or [])})


def _engine_only_reason(shape: dict) -> str:
    """这个站点结构只能用引擎驱动（JS 规则表达不出来）时返回原因，否则空串。"""
    if not isinstance(shape, dict):
        return ""
    if shape.get("render"):
        return "需要浏览器渲染的影视网页"
    if str(shape.get("detail_re") or "").strip():
        return "栏目/单词式详情路径的影视网页"
    detail = str(shape.get("detail") or "").strip().rstrip("/")
    if detail in ("/{id}", "/{id}.html", "/{id}/index.html"):
        # 根级 /{id}（GV27186、/ssni-475 这类）：JS 规则只能做前缀匹配，
        # 容易把导航段/站外链接当影片，播放页取流链也弱于引擎
        return "根级 /{id} 详情路径的影视网页"
    return ""


def site_auto(token: str = "", url: str = "", name: str = "", site_id: str = "",
              keyword: str = "", lua: str = "", engine_url: str = "",
              engine_token=None, store=None, fetcher=None, requester=None) -> dict:
    """统一入口：填视频网址或粘贴 lua 爬虫，自动分流——CMS / 黄果 / lua 直接接入，
    普通网页生成解析规则。"""
    _require_session(token)
    state = _read()
    if not state.get("enabled"):
        raise DriverAdminError("驱动尚未启用，请先输入口令启用驱动", 409)
    engine = _engine_of(state, engine_url)
    _apply_engine_token(state, engine_token)
    raw_url = str(url or "").strip()
    code = str(lua or "")
    if not raw_url and not code.strip():
        raise DriverAdminError("需要站点地址或 lua 爬虫代码")
    target = _public_url(raw_url, "站点地址") if raw_url else ""
    call = requester or _engine_slow

    steps: list = []
    started = time.monotonic()

    def step(ok: bool, detail: str, label: str = "站点探测") -> None:
        steps.append({"name": label, "ok": bool(ok),
                      "ms": max(1, int((time.monotonic() - started) * 1000)),
                      "detail": str(detail)[:300]})

    # 粘贴了 lua 爬虫代码：不用探测，直接交给引擎落盘 + 校验。
    if code.strip():
        return _site_auto_lua(state, token, engine, code, target,
                              str(name or ""), str(site_id or ""), call, steps,
                              store=store, fetcher=fetcher)

    try:
        found = call(state, "/admin/detect?url=" +
                     urllib.parse.quote(target, safe="") + "&lite=1")
    except DriverAdminError as exc:
        step(False, str(exc))
        return {"ok": False, "mode": "", "protocol": "", "error": str(exc),
                "steps": steps}
    if not isinstance(found, dict):
        raise DriverAdminError("引擎探测结果不是 JSON 对象", 502)
    protocol = str(found.get("protocol") or "")
    if not found.get("ok"):
        message = str(found.get("error") or "未识别到受支持的站点结构")[:300]
        step(False, message)
        return {"ok": False, "mode": "", "protocol": protocol, "error": message,
                "detect": found, "detect_steps": found.get("steps") or [],
                "steps": steps}

    if protocol in ("maccms", "dx150", "lua"):
        if protocol == "lua":
            funcs = found.get("functions") or []
            if isinstance(funcs, dict):
                funcs = [k for k, v in funcs.items() if v]
            step(True, "识别为 lua 爬虫（函数：%s），直接接入并校验" % (
                "、".join(str(f) for f in funcs) or "-"))
        else:
            step(True, "识别为%s，直接接入并校验" % (
                "苹果CMS 站点" if protocol == "maccms" else "黄果 dx150 站点"))
        result = site_add(token=token, url=target, name=name, site_id=site_id,
                          engine_url=engine, engine_token=engine_token,
                          store=store, fetcher=fetcher, requester=call,
                          detect=found)
        verify = result.get("verify") if isinstance(result.get("verify"), dict) else {}
        result.update({"mode": "lua" if protocol == "lua" else "site",
                       "protocol": protocol, "detect": found,
                       "detect_steps": found.get("steps") or [],
                       "steps": steps + list(verify.get("steps") or
                                             result.get("steps") or [])})
        return result

    if protocol != "html":
        message = "该站点暂不支持自动解析（协议：%s）" % (protocol or "未知")
        step(False, message)
        return {"ok": False, "mode": "", "protocol": protocol, "error": message,
                "detect": found, "detect_steps": found.get("steps") or [],
                "steps": steps}

    shape = found.get("conf") or {}
    engine_only = _engine_only_reason(shape)
    # 探测当场取不到清单 = 播放地址由站点播放器/接口下发。JS 规则跑在 Node 里没有浏览器，
    # 这类站多半「接入成功但播不了」；引擎那条链多两跳（player_aaaa 的播放器页、
    # 播放页渲染兜底），成功率明显更高 —— 先登记成引擎源，校验不通过再退回生成规则。
    play_lost = (not engine_only and not bool(found.get("manifest"))
                 and int(found.get("episodes") or 0) > 0)
    if engine_only or play_lost:
        reason = engine_only or "播放地址由播放器/JS 下发的影视网页"
        step(True, "识别为%s，登记为引擎源（详情模板 %s · 分类 %d 个）" % (
            reason, shape.get("detail") or "-",
            len(shape.get("catalog") or [])))
        result = None
        failure = ""
        try:
            result = site_add(token=token, url=target, name=name, site_id=site_id,
                              engine_url=engine, engine_token=engine_token,
                              store=store, fetcher=fetcher, requester=call,
                              detect=found)
        except DriverAdminError as exc:
            if engine_only:
                raise
            failure = str(exc)
        verify = result.get("verify") if isinstance(result, dict) and isinstance(
            result.get("verify"), dict) else {}
        verify_ok = bool(result) and bool(verify.get("ok", result.get("ok")))
        if engine_only or verify_ok:
            result.update({"mode": "site", "protocol": protocol,
                           "rendered": bool(shape.get("render")),
                           "engine_detail_re": str(shape.get("detail_re") or ""),
                           "detect": found,
                           "detect_steps": found.get("steps") or [],
                           "steps": steps + list(verify.get("steps") or
                                                 result.get("steps") or [])})
            return result
        # 引擎校验没过（详情/播放都取不到）也别直接判死：JS 规则至少能浏览和搜索。
        detail = failure or str(verify.get("error") or "").strip()
        step(False, "引擎源校验未通过%s，改用 JS 规则（浏览/搜索可用）" % (
            "：" + detail[:120] if detail else ""))

    # 普通影视网页：走「自动生成 JS 规则源」；公开构建里该私有能力被剥离，
    # globals() 取不到函数，这里如实提示而不是报错。
    generator = globals().get("js_generate")
    if not callable(generator):
        message = "当前构建不支持自动生成解析规则（仅支持苹果CMS / 黄果站点）"
        step(False, message)
        return {"ok": False, "mode": "js", "protocol": protocol, "error": message,
                "detect": found, "detect_steps": found.get("steps") or [],
                "steps": steps}
    step(True, "识别为普通影视网页（详情模板 %s · 分类 %d 个），生成解析规则" % (
        shape.get("detail") or "-", len(shape.get("catalog") or [])))
    result = generator(token=token, url=target, name=name, keyword=keyword,
                       enable=True, found=found)
    if not isinstance(result, dict):
        result = {"ok": False, "error": "生成解析规则失败"}
    play_test = result.get("play") if isinstance(result.get("play"), dict) else {}
    if result.get("ok") and play_test and not play_test.get("ok"):
        # 规则能浏览、但 Node 里取不到播放地址（parse=1 端上嗅探 / 地址由页面 JS 下发）：
        # 先试引擎源（player_aaaa 播放器页 + 播放页渲染兜底），校验通过就以引擎源接入。
        why = str(play_test.get("error") or "")[:120]
        step(False, "JS 规则取不到播放地址%s，改试引擎源" % (
            "：" + why if why else ""), label="播放自测")
        site_result = None
        try:
            site_result = site_add(token=token, url=target, name=name,
                                   site_id=site_id, engine_url=engine,
                                   engine_token=engine_token, store=store,
                                   fetcher=fetcher, requester=call,
                                   detect=found)
        except DriverAdminError as exc:
            why = why or str(exc)[:120]
        site_verify = site_result.get("verify") if isinstance(
            site_result, dict) and isinstance(site_result.get("verify"), dict) else {}
        if site_result and bool(site_verify.get("ok", site_result.get("ok"))):
            site_result.update({"mode": "site", "protocol": protocol,
                                "rendered": bool(shape.get("render")),
                                "engine_detail_re": str(shape.get("detail_re") or ""),
                                "detect": found,
                                "detect_steps": found.get("steps") or [],
                                "steps": steps + list(site_verify.get("steps") or
                                                      site_result.get("steps") or [])})
            return site_result
        step(False, "引擎源校验也未通过%s，保留 JS 规则（浏览/搜索可用）" % (
            "：" + why if why else ""), label="播放自测")
    result.update({"mode": "js", "protocol": protocol, "detect": found,
                   "detect_steps": found.get("steps") or [],
                   "steps": steps + list(result.get("steps") or [])})
    return result


_AUTO_JOBS: dict[str, dict] = {}
_AUTO_JOB_TTL = 3600
_AUTO_JOB_MAX = 24


def _prune_auto_jobs() -> None:
    """后台解析任务只留最近一小时、最多 24 条，避免长时间运行内存堆积。"""
    cut = time.time() - _AUTO_JOB_TTL
    for key in [k for k, v in _AUTO_JOBS.items() if float(v.get("at") or 0) < cut]:
        _AUTO_JOBS.pop(key, None)
    if len(_AUTO_JOBS) > _AUTO_JOB_MAX:
        for key, _ in sorted(_AUTO_JOBS.items(),
                             key=lambda kv: float(kv[1].get("at") or 0))[:len(_AUTO_JOBS) - _AUTO_JOB_MAX]:
            _AUTO_JOBS.pop(key, None)


def site_auto_start(token: str = "", url: str = "", name: str = "", site_id: str = "",
                    keyword: str = "", lua: str = "", engine_url: str = "",
                    engine_token=None) -> dict:
    """「解析并接入」放到后台线程执行，立即返回任务号。

    站点探测 + 接入校验 + 生成规则常需要 1-3 分钟，超过 fnOS 网关的单请求时限
    （约 60 秒会回 504）。任务号由前端轮询 site_auto_status 取结果。
    也可以只粘贴 lua 爬虫代码（url 留空），交给引擎 /admin/lua/add 落盘校验。
    """
    _require_session(token)
    state = _read()
    if not state.get("enabled"):
        raise DriverAdminError("驱动尚未启用，请先输入口令启用驱动", 409)
    # 地址/站点 id 的校验同步做：参数不合法立刻 400，不必排队到后台。
    raw_url = str(url or "").strip()
    code = str(lua or "")
    if not raw_url and not code.strip():
        raise DriverAdminError("需要站点地址或 lua 爬虫代码")
    target = _public_url(raw_url, "站点地址") if raw_url else ""
    label = str(name or "").strip()[:60]
    sid = str(site_id or "").strip()
    if sid and not _ID_RE.match(sid):
        raise DriverAdminError("站点 id 只允许字母、数字、下划线、短横线（≤64）")
    _prune_auto_jobs()
    job = secrets.token_urlsafe(9)
    holder = {"at": time.time(), "started": time.time(), "pending": True,
              "url": target, "result": None, "error": ""}
    _AUTO_JOBS[job] = holder

    def run() -> None:
        try:
            holder["result"] = site_auto(
                token=token, url=target, name=label, site_id=sid,
                keyword=str(keyword or ""), lua=code, engine_url=engine_url,
                engine_token=engine_token)
        except DriverAdminError as exc:
            holder["error"] = str(exc)
        except Exception as exc:                     # 后台线程：异常要落到任务结果
            holder["error"] = "解析失败：%s" % (exc,)
        holder["pending"] = False
        holder["at"] = time.time()

    threading.Thread(target=run, name="driver-site-auto", daemon=True).start()
    return {"ok": True, "pending": True, "job": job, "url": target}


def site_auto_status(token: str = "", job: str = "") -> dict:
    """查后台解析任务：pending 期间返回已耗时，完成后返回 site_auto 的完整结果。"""
    _require_session(token)
    key = str(job or "").strip()
    if not key:
        raise DriverAdminError("需要任务号")
    holder = _AUTO_JOBS.get(key)
    if not holder:
        raise DriverAdminError("解析任务已过期，请重新点击「解析并接入」", 404)
    if holder.get("pending"):
        return {"ok": True, "pending": True, "job": key,
                "url": holder.get("url") or "",
                "elapsed_ms": int((time.time() - float(holder.get("started") or 0)) * 1000)}
    if holder.get("error"):
        message = str(holder["error"])[:300]
        return {"ok": False, "pending": False, "job": key, "error": message,
                "steps": [{"name": "解析未完成", "ok": False, "ms": 1,
                           "detail": message}]}
    result = holder.get("result")
    if not isinstance(result, dict):
        result = {"ok": False, "error": "解析结果异常"}
    result = dict(result)
    result.update({"pending": False, "job": key})
    return result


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


# ===== Cloudflare 求解器（FlareSolverr）=====
# 引擎抓不到正文、或抓到的是挑战页时，会把这个页面交给 FlareSolverr 过一次验证
# （普通 managed challenge 可解，被 WAF 硬封的站点仍然不行）。配置存在引擎侧
# （sites/.cf_settings.json），插件只负责转发与校验，不保存求解器地址。
_CF_TIMEOUT = 20.0
_CF_TEST_TIMEOUT = 200.0   # 引擎侧上限 180s，客户端多留一段
_CF_SOLVER_RE = re.compile(r"^https?://[^\s]+$")
_CF_PROXY_RE = re.compile(r"^(?:https?|socks5h?)://[^\s]+$")


def cf_status(token: str = "", engine_url: str = "", engine_token=None) -> dict:
    """Cloudflare 求解器当前配置（持久化在引擎侧）。"""
    _require_session(token)
    state = _read()
    _apply_engine_token(state, engine_token)
    return _engine_result(
        _engine_json(state, "/admin/cf", timeout=_CF_TIMEOUT), "读取求解器配置")


def cf_config(token: str = "", engine_url: str = "", engine_token=None,
              solver=None, proxy=None, clear: bool = False) -> dict:
    """保存/清空求解器地址与解挑战代理；空串表示清空该项。"""
    _require_session(token)
    state = _read()
    _apply_engine_token(state, engine_token)
    payload: dict = {}
    if clear:
        payload.update({"solver": "", "proxy": ""})
    else:
        if solver is not None:
            text = str(solver).strip()
            if text and not _CF_SOLVER_RE.match(text):
                raise DriverAdminError(
                    "求解器地址要写成 http(s)://host:port/v1（留空表示关闭兜底）", 400)
            payload["solver"] = text
        if proxy is not None:
            text = str(proxy).strip()
            if text and not _CF_PROXY_RE.match(text):
                raise DriverAdminError(
                    "代理地址要写成 scheme://[user:pass@]host:port", 400)
            payload["proxy"] = text
    if not payload:
        raise DriverAdminError("没有要保存的内容", 400)
    return _engine_result(
        _engine_json(state, "/admin/cf", payload, timeout=_CF_TIMEOUT),
        "保存求解器配置")


def cf_test(token: str = "", url: str = "", engine_url: str = "",
            engine_token=None, timeout: float = 120.0) -> dict:
    """用求解器实抓一个页面，验证挑战能否通过。"""
    _require_session(token)
    state = _read()
    _apply_engine_token(state, engine_token)
    target = str(url or "").strip() or "https://nowsecure.nl/"
    if not _CF_SOLVER_RE.match(target):
        raise DriverAdminError("需要测试的 http(s) 地址", 400)
    try:
        seconds = float(timeout or 120.0)
    except (TypeError, ValueError):
        seconds = 120.0
    seconds = max(20.0, min(180.0, seconds))
    return _engine_result(
        _engine_json(state, "/admin/cf/test",
                     {"url": target, "timeout": seconds},
                     timeout=_CF_TEST_TIMEOUT),
        "解挑战测试")
