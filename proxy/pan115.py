#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""第三方网盘播放支持（115 网盘）。【私有：公开构建整体删除本文件】

链路：
  1) 扫码登录：qrcodeapi 取 uid/sign → 手机 115 App 扫码确认 →
     passportapi login/qrcode 下发 UID/CID/SEID → 持久化 state/pan_115.json。
     也可直接粘贴网页版 Cookie（含 UID/CID/SEID）。
  2) 分享转存：115cdn webapi/share/snap 列分享 → webapi/share/receive 转入
     固定目录「fnmedia转存」。
  3) 取直链：proapi/app/chrome/downurl（m115 RSA/XOR 加密的 pickcode）换
     短时效 CDN 地址，再由 /v/api/ext/pan/p115/play 服务端代理取流。

接口依据：115 网页端 / 浏览器端公开接口，参考 115driver、OpenList 115 驱动。
"""
from __future__ import annotations
import state_paths

import base64
import hashlib
import json
import logging
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx

import netutil


# 优先用内联在 proxy/_vendor 的 segno（fpk 现场无需联网安装），回退系统包
_VENDOR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_vendor")
if os.path.isdir(_VENDOR) and _VENDOR not in sys.path:
    sys.path.insert(0, _VENDOR)
try:
    import segno  # type: ignore
except Exception:  # noqa: BLE001
    segno = None  # type: ignore


def qr_png(text: str, scale: int = 9) -> bytes:
    """把文本渲染成黑白 PNG 二维码（登录扫码用）。"""
    import io
    if segno is None:
        raise RuntimeError("缺少二维码渲染组件 segno")
    buf = io.BytesIO()
    segno.make(text, error="m").save(buf, kind="png", scale=scale,
                                     border=2, dark="#000000", light="#ffffff")
    return buf.getvalue()


_STATE_PATH = state_paths.state_path("pan_115.json")
SAVE_DIR = "fnmedia转存"

VIDEO_EXT = (".mp4", ".mkv", ".avi", ".mov", ".m4v", ".flv", ".ts", ".webm",
             ".rmvb", ".rm", ".wmv", ".mpg", ".mpeg", ".m2ts", ".iso")

_UA_WEB = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36")
_UA_DL = "Mozilla/5.0 115Browser/27.0.5.7"
_QR_HOST = "https://qrcodeapi.115.com"
_QR_STATUS = _QR_HOST + "/get/status/"
# 115 扫码登录按客户端分接口：token/图片/换取凭据都要用同一客户端前缀。
# 用户实测：网页端、安卓电视端、微信小程序、支付宝小程序均可用。
QR_CLIENTS = {
    "web": {"label": "网页登录", "prefix": "api/1.0/web/1.0", "app": "web"},
    "tv": {"label": "115网盘安卓电视端", "prefix": "api/1.0/tv/1.0", "app": "tv"},
    "wechatmini": {"label": "115生活微信小程序",
                   "prefix": "api/1.0/wechatmini/1.0", "app": "wechatmini"},
    "alipaymini": {"label": "115生活支付宝小程序",
                   "prefix": "api/1.0/alipaymini/1.0", "app": "alipaymini"},
}
QR_CLIENT_ORDER = ("web", "tv", "wechatmini", "alipaymini")
_WEBAPI = "https://webapi.115.com"


class PanError(RuntimeError):
    pass


_log = logging.getLogger("fnmedia.pan115")


def _now() -> int:
    return int(time.time())


# --------------------------------------------------------------- 持久化
def _load() -> dict:
    try:
        with open(_STATE_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save(st: dict) -> None:
    os.makedirs(os.path.dirname(_STATE_PATH), exist_ok=True)
    tmp = _STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False)
    os.replace(tmp, _STATE_PATH)
    try:
        os.chmod(_STATE_PATH, 0o600)
    except Exception:
        pass


def _cookie_of(st: dict | None = None) -> str:
    st = st if st is not None else _load()
    m = st.get("cookies") or {}
    if m:
        return "; ".join(f"{k}={v}" for k, v in m.items() if v)
    return st.get("cookie", "") or ""


def _parse_cookie(raw: str) -> dict:
    out = {}
    for part in re.split(r"[;\r\n]+", raw or ""):
        part = part.strip()
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        k, v = k.strip(), v.strip()
        if k and v and k.lower() != "cookie":
            out[k] = v
    return out


_LIST_KEYS = ("list", "files", "items", "records", "data")


def _json_obj(r, what: str) -> dict:
    """把 115 响应统一成 dict。

    115 部分接口（尤其 files/getid、files）会直接返回 JSON 数组，
    这里包一层 {"data": [...]}，避免后续 `.get` 崩在 list 上。
    """
    try:
        j = r.json()
    except Exception:  # noqa: BLE001
        raise PanError(f"{what}：HTTP {r.status_code}，接口未返回 JSON")
    if isinstance(j, list):
        return {"data": j}
    if not isinstance(j, dict):
        raise PanError(f"{what}：接口返回格式异常")
    return j


def _list_field(j: dict, *keys) -> list:
    """取出列表字段，兼容 data 直接是数组 / data.list / files 等写法。"""
    keys = keys or _LIST_KEYS
    d = j.get("data") if isinstance(j, dict) else None
    for src in (d, j):
        if isinstance(src, list):
            return src
        if isinstance(src, dict):
            for k in keys:
                v = src.get(k)
                if isinstance(v, list):
                    return v
    return []


# 共享连接池：旧实现每个请求新建 httpx.Client，snap/ensure/receive/dir
# 每一步都要重新 TCP+TLS 握手。按 cookie 哈希缓存一个 Client 复用连接；
# 调用方仍用 with，但退出不关闭共享池（httpx Client 线程安全）。
_CLIENTS: dict[str, httpx.Client] = {}
_CLIENTS_LOCK = threading.Lock()
_SAVE_DIR_CACHE: dict[str, str] = {}


def _cookie_key(cookie: str) -> str:
    return hashlib.sha256((cookie or "").encode()).hexdigest()[:16]


class _SharedClient:
    def __init__(self, inner: httpx.Client):
        self._inner = inner

    def __enter__(self):
        return self._inner

    def __exit__(self, *exc):
        return False


def _client(cookie: str = "") -> _SharedClient:
    key = _cookie_key(cookie)
    with _CLIENTS_LOCK:
        cli = _CLIENTS.get(key)
        if cli is None or cli.is_closed:
            h = {"User-Agent": _UA_WEB,
                 "Accept": "application/json, text/plain, */*",
                 "Referer": "https://115.com/", "Origin": "https://115.com"}
            if cookie:
                h["Cookie"] = cookie
            cli = httpx.Client(
                verify=netutil.tls_verify(), trust_env=False, timeout=30,
                follow_redirects=True, headers=h,
                limits=httpx.Limits(max_connections=8,
                                    max_keepalive_connections=8))
            # 只保留当前账号的池，换号/登出不留旧连接
            for old in list(_CLIENTS.values()):
                try:
                    old.close()
                except Exception:  # noqa: BLE001
                    pass
            _CLIENTS.clear()
            _CLIENTS[key] = cli
    return _SharedClient(cli)


def _reset_session_caches() -> None:
    with _CLIENTS_LOCK:
        for cli in _CLIENTS.values():
            try:
                cli.close()
            except Exception:  # noqa: BLE001
                pass
        _CLIENTS.clear()
    _SAVE_DIR_CACHE.clear()


def logged_in() -> bool:
    c = _load().get("cookies") or {}
    return bool(c.get("UID") and c.get("SEID"))


def account_info_safe() -> dict:
    st = _load()
    return {"logged_in": logged_in(), "nickname": st.get("nickname", ""),
            "uid": (st.get("cookies") or {}).get("UID", ""),
            "saved_ts": st.get("saved_ts", 0)}


# --------------------------------------------------------------- 扫码登录
def qr_clients() -> list[dict]:
    """可选的扫码客户端（网页 / 安卓电视端 / 微信小程序 / 支付宝小程序）。"""
    return [{"key": k, "label": QR_CLIENTS[k]["label"]}
            for k in QR_CLIENT_ORDER]


def qr_start(client: str = "web") -> dict:
    """申请扫码登录二维码内容。返回 {uid,time,sign,qr_text,client}。

    注意：token 接口只发号，服务端要等二维码图片被请求过才真正建立扫码会话。
    不请求图片直接查状态，/get/status/ 会挂起约 30s（表现为前端一直不刷新），
    因此这里必须紧接着访问一次官方二维码图片接口做“激活”。
    """
    client = client if client in QR_CLIENTS else "web"
    prefix = QR_CLIENTS[client]["prefix"]
    with _client() as c:
        r = c.get(f"{_QR_HOST}/{prefix}/token/",
                  params={"t": str(int(time.time() * 1000))})
        try:
            j = r.json()
        except Exception:  # noqa: BLE001
            raise PanError(f"获取二维码失败：HTTP {r.status_code}")
        if j.get("state") not in (1, True) or not (j.get("data") or {}).get("uid"):
            raise PanError(f"获取二维码失败：{j.get('message') or '未知错误'}")
        d = j["data"]
        uid = str(d["uid"])
        img = b""
        mime = ""
        try:
            ri = c.get(f"{_QR_HOST}/{prefix}/qrcode",
                       params={"qrfrom": "1", "uid": uid,
                               "_": str(int(time.time() * 1000))}, timeout=10)
            ct = (ri.headers.get("content-type") or "").lower()
            # 官方二维码图片：内容由 115 按所选端生成，优先原样下发。
            # 本地 segno 重画只能还原文本，端类型会退化成网页码。
            if ri.status_code == 200 and ct.startswith("image/") and ri.content:
                img, mime = ri.content, ct.split(";")[0].strip()
        except Exception:  # noqa: BLE001
            pass  # 激活失败不阻断，后续状态轮询仍可走长轮询
    qr_text = d.get("qrcode") or f"https://115.com/scan/dg-{uid}"
    return {"uid": uid, "time": str(d.get("time", "")),
            "sign": str(d.get("sign", "")), "qr_text": qr_text,
            "qr_image": img, "qr_mime": mime,
            "client": client, "client_label": QR_CLIENTS[client]["label"]}


def _qr_login(client: str, uid: str, c: httpx.Client) -> dict:
    """扫码确认后换取登录 Cookie。多端接口失败时回退网页端再试一次。"""
    apps = [QR_CLIENTS.get(client, QR_CLIENTS["web"])["app"]]
    if apps[0] != "web":
        apps.append("web")
    cookies: dict = {}
    err = ""
    h = {"Referer": "https://115.com/", "Origin": "https://115.com",
         "X-Requested-With": "XMLHttpRequest",
         "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"}
    for a in apps:
        try:
            lr = c.post(f"https://passportapi.115.com/app/1.0/{a}/1.0/login/qrcode/",
                        data={"account": uid, "app": a}, headers=h, timeout=20)
            try:
                lj = lr.json()
            except Exception:  # noqa: BLE001
                err = f"HTTP {lr.status_code}"
                continue
            cookies = dict((lj.get("data") or {}).get("cookie") or {})
            for k, v in lr.cookies.items():
                cookies.setdefault(k, v)
            if cookies.get("SEID"):
                break
            err = str(lj.get("message") or lj.get("error") or "").strip()
        except Exception as exc:  # noqa: BLE001
            err = f"{type(exc).__name__}: {str(exc)[:100]}"
    if not cookies.get("SEID"):
        # 风控/未确认时 115 会返回“老乡验证失败”，把原因透传给前端便于排查。
        return {"status": "error",
                "message": "换取登录凭据失败：" + (err or "115 未返回 Cookie")}
    if not cookies.get("UID"):
        cookies["UID"] = str(cookies.get("UID") or "")
    try:
        nickname, uid2 = _whoami(cookies)
    except Exception as exc:  # noqa: BLE001
        # 凭据拿到了但校验接口不通（网络/风控）：明确报错，避免前端静默卡住。
        return {"status": "error",
                "message": f"已取得登录凭据但校验失败：{str(exc)[:120]}"}
    st = _load()
    st.update(cookies={k: str(v) for k, v in cookies.items()}, nickname=nickname,
              uid=uid2 or str(cookies.get("UID", "")), saved_ts=_now())
    _save(st)
    return {"status": "success", "nickname": nickname}


def qr_poll(session: dict) -> dict:
    """轮询扫码状态。

    115 真实返回：{state:1, code:0, data:{status:0|1|2, msg, version}}，
    状态在 ``data.status``（顶层 state 只表示请求成功），旧代码误把 state 当
    扫码状态，导致扫码确认后永远停在“已扫码”。
    data 为空表示本次长轮询（约 30s）内状态未变化，按等待处理。
    """
    uid = str(session.get("uid") or "")
    if not uid:
        return {"status": "expired", "message": "二维码会话无效"}
    client = session.get("client") or "web"
    if client not in QR_CLIENTS:
        client = "web"
    with _client() as c:
        try:
            r = c.get(_QR_STATUS, params={"uid": uid,
                                          "time": str(session.get("time", "")),
                                          "sign": str(session.get("sign", ""))},
                      timeout=45)
        except httpx.TimeoutException:
            return {"status": "waiting", "message": "等待扫码"}
        except Exception as exc:  # noqa: BLE001
            return {"status": "waiting",
                    "message": f"状态查询异常：{type(exc).__name__}"}
        try:
            j = r.json()
        except Exception:  # noqa: BLE001
            return {"status": "waiting", "message": "状态查询失败"}
        data = j.get("data") or {}
        status = data.get("status")
        if status is None:
            # 兼容旧式返回：顶层 code/state 直接给状态
            legacy = j.get("code")
            if legacy in (1, 2, -1, -2) and j.get("state") in (0, None):
                status = legacy
        if status == 2:
            return _qr_login(client, uid, c)
        if status == 1:
            return {"status": "scanned", "message": "已扫码，请在手机上确认"}
        if status in (-1, -2, 3, 4, 5):
            return {"status": "expired",
                    "message": "二维码已过期" if status in (-1, 3, 4, 5)
                    else "已取消登录"}
        return {"status": "waiting", "message": "等待扫码"}


def _whoami(cookies: dict) -> tuple[str, str]:
    """校验 Cookie 并取昵称；失败抛 PanError。"""
    cookie = "; ".join(f"{k}={v}" for k, v in cookies.items() if v)
    try:
        with _client(cookie) as c:
            r = c.get(f"{_WEBAPI}/files",
                      params={"aid": 1, "cid": 0, "limit": 1, "offset": 0,
                              "show_dir": 1, "format": "json"})
            j = r.json()
    except Exception:  # noqa: BLE001
        raise PanError("Cookie 校验失败（网络异常或响应非 JSON）")
    if not j.get("state"):
        raise PanError(f"Cookie 校验失败：{j.get('message') or '可能已过期'}")
    nickname, uid = "115用户", str(cookies.get("UID", ""))
    try:
        with _client(cookie) as c:
            j2 = c.get(f"{_WEBAPI}/user/info").json()
        d2 = j2.get("data") or {}
        nickname = d2.get("uname") or d2.get("nickname") or nickname
        uid = str(d2.get("uid") or uid)
    except Exception:  # noqa: BLE001
        pass
    return nickname, uid


def set_cookie(raw: str) -> dict:
    """粘贴网页版 Cookie（需含 UID/CID/SEID）导入登录态。"""
    raw = (raw or "").strip()
    raw = re.sub(r"^\s*cookie\s*[:：]\s*", "", raw, flags=re.I).strip()
    cookies = _parse_cookie(raw)
    if not cookies.get("UID") or not cookies.get("SEID"):
        raise PanError("Cookie 缺少 UID 或 SEID，请登录 115 网页版后整行复制")
    nickname, uid = _whoami(cookies)
    st = _load()
    st.update(cookies=cookies, nickname=nickname, uid=uid, saved_ts=_now())
    _save(st)
    _reset_session_caches()
    return {"nickname": nickname, "uid": uid}


def logout() -> None:
    st = _load()
    for k in ("cookies", "cookie", "nickname", "uid", "saved_ts"):
        st.pop(k, None)
    _save(st)
    _reset_session_caches()


# --------------------------------------------------------------- 115 参数加密
_N = int(
    "8686980c0f5a24c4b9d43020cd2c22703ff3f450756529058b1cf88f09b86021"
    "36477198a6e2683149659bd122c33592fdb5ad47944ad1ea4d36c6b172aad633"
    "8c3bb6ac6227502d010993ac967d1aef00f0c8e038de2e4d3bc2ec368af2e9f1"
    "0a6f1eda4f7262f136420c07c331b871bf139f74f3010e3c4fe57df3afb71683", 16)
_E = 0x10001
_KEY_LEN = _N.bit_length() // 8

_XOR_SEED = bytes([
    0xf0, 0xe5, 0x69, 0xae, 0xbf, 0xdc, 0xbf, 0x8a, 0x1a, 0x45, 0xe8, 0xbe,
    0x7d, 0xa6, 0x73, 0xb8, 0xde, 0x8f, 0xe7, 0xc4, 0x45, 0xda, 0x86, 0xc4,
    0x9b, 0x64, 0x8b, 0x14, 0x6a, 0xb4, 0xf1, 0xaa, 0x38, 0x01, 0x35, 0x9e,
    0x26, 0x69, 0x2c, 0x86, 0x00, 0x6b, 0x4f, 0xa5, 0x36, 0x34, 0x62, 0xa6,
    0x2a, 0x96, 0x68, 0x18, 0xf2, 0x4a, 0xfd, 0xbd, 0x6b, 0x97, 0x8f, 0x4d,
    0x8f, 0x89, 0x13, 0xb7, 0x6c, 0x8e, 0x93, 0xed, 0x0e, 0x0d, 0x48, 0x3e,
    0xd7, 0x2f, 0x88, 0xd8, 0xfe, 0xfe, 0x7e, 0x86, 0x50, 0x95, 0x4f, 0xd1,
    0xeb, 0x83, 0x26, 0x34, 0xdb, 0x66, 0x7b, 0x9c, 0x7e, 0x9d, 0x7a, 0x81,
    0x32, 0xea, 0xb6, 0x33, 0xde, 0x3a, 0xa9, 0x59, 0x34, 0x66, 0x3b, 0xaa,
    0xba, 0x81, 0x60, 0x48, 0xb9, 0xd5, 0x81, 0x9c, 0xf8, 0x6c, 0x84, 0x77,
    0xff, 0x54, 0x78, 0x26, 0x5f, 0xbe, 0xe8, 0x1e, 0x36, 0x9f, 0x34, 0x80,
    0x5c, 0x45, 0x2c, 0x9b, 0x76, 0xd5, 0x1b, 0x8f, 0xcc, 0xc3, 0xb8, 0xf5,
])
_XOR_CLIENT_KEY = bytes([0x78, 0x06, 0xad, 0x4c, 0x33, 0x86, 0x5d, 0x18,
                         0x4c, 0x01, 0x3f, 0x46])


def _xor_derive(seed: bytes, size: int) -> bytes:
    key = bytearray(size)
    for i in range(size):
        key[i] = (seed[i] + _XOR_SEED[size * i]) & 0xff
        key[i] ^= _XOR_SEED[size * (size - i - 1)]
    return bytes(key)


def _xor_transform(data: bytearray, key: bytes) -> None:
    data_size, key_size = len(data), len(key)
    mod = data_size % 4
    for i in range(mod):
        data[i] ^= key[i % key_size]
    for i in range(mod, data_size):
        data[i] ^= key[(i - mod) % key_size]


def _rsa_encrypt(raw: bytes) -> bytes:
    out = bytearray()
    for pos in range(0, len(raw), _KEY_LEN - 11):
        chunk = raw[pos:pos + _KEY_LEN - 11]
        pad_size = _KEY_LEN - len(chunk) - 3
        pad = os.urandom(pad_size)
        buf = bytearray(_KEY_LEN)
        buf[0], buf[1] = 0, 2
        for i, b in enumerate(pad):
            buf[2 + i] = b % 0xFF + 0x01
        buf[pad_size + 2] = 0
        buf[pad_size + 3:] = chunk
        enc = pow(int.from_bytes(bytes(buf), "big"), _E, _N)
        out += enc.to_bytes(_KEY_LEN, "big")
    return bytes(out)


def _rsa_decrypt(raw: bytes) -> bytes:
    out = bytearray()
    for pos in range(0, len(raw), _KEY_LEN):
        chunk = raw[pos:pos + _KEY_LEN]
        dec = pow(int.from_bytes(chunk, "big"), _E, _N).to_bytes(
            max(_KEY_LEN, len(chunk) + 1), "big")
        # 去 PKCS#1 填充：跳过开头的 0x00
        for i, b in enumerate(dec):
            if b == 0 and i != 0:
                out += dec[i + 1:]
                break
    return bytes(out)


def encode_params(data: dict, key: bytes) -> str:
    """115 接口 data 参数加密（key 为 16 字节）。"""
    payload = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode()
    buf = bytearray(16 + len(payload))
    buf[:16] = key
    buf[16:] = payload
    body = buf[16:]
    _xor_transform(body, _xor_derive(key, 4))
    body.reverse()
    _xor_transform(body, _XOR_CLIENT_KEY)
    buf[16:] = body
    return base64.b64encode(_rsa_encrypt(bytes(buf))).decode()


def decode_params(encoded: str, key: bytes) -> dict:
    """115 接口 data 参数解密。"""
    data = _rsa_decrypt(base64.b64decode(encoded))
    k = data[:16]
    body = bytearray(data[16:])
    _xor_transform(body, _xor_derive(k, 12))
    body.reverse()
    _xor_transform(body, _xor_derive(k, 4))
    return json.loads(body.decode("utf-8"))


# --------------------------------------------------------------- 分享解析
_SHARE_RE = re.compile(r"115\.com/s/([A-Za-z0-9]+)")
_RANDOM_KEY = b"0123456789abcdef"


def parse_share(url: str) -> tuple[str, str]:
    """从分享 URL 提取 (share_code, receive_code)。"""
    m = _SHARE_RE.search(url or "")
    if not m:
        raise PanError("不是有效的 115 分享链接（应形如 https://115.com/s/xxxx）")
    code = ""
    m2 = re.search(r"[?&](?:password|pwd|code)=([A-Za-z0-9]{1,8})", url or "")
    if m2:
        code = m2.group(1)
    return m.group(1), code


def _snap_list(cookie: str, share_code: str, receive_code: str,
               cid: str = "") -> dict:
    ref = f"https://115.com/s/{share_code}"
    if receive_code:
        ref += f"?password={receive_code}"
    with _client(cookie) as c:
        r = c.get("https://115cdn.com/webapi/share/snap",
                  params={"share_code": share_code, "receive_code": receive_code,
                          "cid": cid, "limit": 200, "offset": 0,
                          "format": "json", "asc": 0},
                  headers={"Referer": ref})
        try:
            return _json_obj(r, "分享信息读取失败")
        except PanError:
            raise


def _snap_entries(j: dict) -> tuple[dict, list]:
    if not j.get("state"):
        raise PanError(f"分享解析失败：{j.get('message') or '链接失效或提取码错误'}")
    data = j.get("data")
    if isinstance(data, list):
        return {"list": data}, data
    data = data if isinstance(data, dict) else {}
    return data, _list_field(j, "list", "files", "items")


def _ensure_save_dir(cookie: str) -> str:
    """找到/创建固定转存目录，返回其 cid（成功结果按账号缓存，省一次 RTT）。"""
    cached = _SAVE_DIR_CACHE.get(_cookie_key(cookie))
    if cached:
        return cached
    cid = _ensure_save_dir_uncached(cookie)
    if cid and cid != "0":
        _SAVE_DIR_CACHE[_cookie_key(cookie)] = cid
    return cid


def _ensure_save_dir_uncached(cookie: str) -> str:
    with _client(cookie) as c:
        try:
            j = _json_obj(c.get(f"{_WEBAPI}/files/getid",
                                params={"cid": 0, "name": SAVE_DIR}),
                          "查询转存目录失败")
            d = j.get("data")
            cid = ((d.get("cid") if isinstance(d, dict) else "") or j.get("cid")
                   or (j.get("data") if isinstance(j.get("data"), (str, int)) else ""))
            if cid and str(cid) not in ("0", "", "None"):
                return str(cid)
        except Exception:  # noqa: BLE001
            pass
        try:
            j = _json_obj(c.post(f"{_WEBAPI}/files/add",
                                 data={"pid": 0, "cname": SAVE_DIR}),
                          "创建转存目录失败")
            d = j.get("data")
            cid = ((d.get("cid") if isinstance(d, dict) else "") or j.get("cid")
                   or (j.get("data") if isinstance(j.get("data"), (str, int)) else ""))
            if cid and str(cid) not in ("0", "", "None"):
                return str(cid)
        except Exception:  # noqa: BLE001
            pass
    return "0"


def _dir_list(cookie: str, cid: str, strict: bool = False) -> list:
    with _client(cookie) as c:
        r = c.get(f"{_WEBAPI}/files",
                  params={"aid": 1, "cid": cid or 0, "o": "user_ptime",
                          "asc": 0, "offset": 0, "limit": 200, "show_dir": 1,
                          "snap": 0, "natsort": 1, "record_open_time": 1,
                          "format": "json"})
    try:
        j = _json_obj(r, "读取目录失败")
    except PanError:
        if strict:
            raise
        return []
    if strict and j.get("state") is False:
        raise PanError("读取目录失败：" + str(
            j.get("message") or j.get("error") or "115 登录状态可能已失效，请重新登录"))
    return [it for it in _list_field(j) if isinstance(it, dict)]


def _wait_files(cookie: str, cid: str, names: set,
                timeout: float = 25.0) -> dict:
    """转存后等待文件落地，按文件名取回 {name: item}。"""
    deadline = time.time() + timeout
    got: dict = {}
    while True:
        for it in _dir_list(cookie, cid):
            nm = it.get("n") or it.get("file_name") or ""
            if nm in names:
                got[nm] = it
        if len(got) >= len(names) or time.time() >= deadline:
            return got
        time.sleep(1.2)


def resolve_share(url: str, passcode_hint: str = "") -> dict:
    """解析 115 分享：转存 → 列视频 → 返回可播条目。"""
    cookie = _cookie_of()
    if not cookie:
        raise PanError("115 网盘未登录，请先扫码登录或粘贴 Cookie")
    share_code, code = parse_share(url)
    if passcode_hint and not code:
        code = passcode_hint
    _t0 = time.monotonic()
    root, lst = _snap_entries(_snap_list(cookie, share_code, code))
    title = str(root.get("share_title") or root.get("title") or "115分享")
    items = list(lst)
    # 单层子目录（剧集常在子文件夹里）：最多 6 个子目录有界并行列取，
    # 旧实现逐个串行等 RTT。结果按原目录顺序合并，单目录失败仍忽略。
    sub_dirs = [str(x.get("cid") or x.get("fid") or "")
                for x in lst if str(x.get("t")) == "0" or x.get("dir")][:6]
    sub_dirs = [d for d in sub_dirs if d]
    if len(sub_dirs) == 1:
        try:
            _, sub = _snap_entries(
                _snap_list(cookie, share_code, code, sub_dirs[0]))
            items += sub
        except Exception:  # noqa: BLE001
            pass
    elif sub_dirs:
        def _sub(did):
            try:
                return _snap_entries(
                    _snap_list(cookie, share_code, code, did))[1]
            except Exception:  # noqa: BLE001
                return []
        with ThreadPoolExecutor(max_workers=min(6, len(sub_dirs))) as ex:
            for sub in ex.map(_sub, sub_dirs):
                items += sub
    vids, seen = [], set()
    for it in items:
        nm = str(it.get("n") or it.get("file_name") or "")
        if not nm or not nm.lower().endswith(VIDEO_EXT):
            continue
        fid = str(it.get("fid") or it.get("file_id") or "")
        if not fid or fid in seen:
            continue
        seen.add(fid)
        vids.append({"name": nm, "size": int(it.get("s") or it.get("size") or 0),
                     "fid": fid, "fid_token": str(it.get("pc") or "")})
    if not vids:
        raise PanError("分享内没有可播放的视频文件")
    _t_snap = time.monotonic()
    to_cid = _ensure_save_dir(cookie)
    # 转存（已存在同名文件时 115 会返回失败，后续按文件名找回即可）
    # 转存请求彼此独立：有界并行（4）替代逐个串行等 RTT；
    # 任一请求异常仍按旧语义整体报「转存失败」。
    def _receive(v):
        with _client(cookie) as c:
            c.post(f"{_WEBAPI}/share/receive",
                   data={"share_code": share_code, "receive_code": code,
                         "file_id": v["fid"], "cid": to_cid},
                   headers={"Referer": f"https://115.com/s/{share_code}"})
    try:
        targets = vids[:30]
        if len(targets) == 1:
            _receive(targets[0])
        elif targets:
            with ThreadPoolExecutor(max_workers=min(4, len(targets))) as ex:
                list(ex.map(_receive, targets))
    except Exception as exc:  # noqa: BLE001
        raise PanError(f"转存失败：{str(exc)[:120]}")
    _t_recv = time.monotonic()
    saved = _wait_files(cookie, to_cid, {v["name"] for v in vids})
    _log.info("pan115 resolve snap_ms=%d recv_ms=%d wait_ms=%d vids=%d",
              int((_t_snap - _t0) * 1000), int((_t_recv - _t_snap) * 1000),
              int((time.monotonic() - _t_recv) * 1000), len(vids))
    out = []
    for v in vids:
        it = saved.get(v["name"])
        if not it:
            continue
        pc = str(it.get("pc") or it.get("pick_code") or "")
        if not pc:
            continue
        out.append({"name": v["name"],
                    "size": int(it.get("s") or v["size"] or 0),
                    "fid": pc,
                    "url": f"/v/api/ext/pan/p115/play?fid={pc}"})
    if not out:
        raise PanError("转存成功但文件尚未落地，请稍后重试或查看网盘转存目录")
    return {"title": title, "items": out}


def save_dir_cid() -> str:
    cookie = _cookie_of()
    if not cookie:
        return "0"
    try:
        return _ensure_save_dir(cookie)
    except Exception:  # noqa: BLE001
        return "0"


def list_dir(fid: str = "") -> dict:
    """列出自己 115 网盘某目录（默认转存目录）。"""
    cookie = _cookie_of()
    if not cookie:
        raise PanError("115 网盘未登录，请先扫码登录")
    cid = fid or save_dir_cid()
    items = []
    for it in _dir_list(cookie, cid, strict=True):
        nm = it.get("n") or it.get("file_name") or it.get("name") or ""
        if not nm:
            continue
        fid_v = it.get("fid")
        cid_v = it.get("cid")
        is_dir = bool(it.get("is_dir")) or bool(it.get("dir")) \
            or (bool(cid_v) and not fid_v) or str(it.get("t")) == "0"
        pc = str(it.get("pc") or it.get("pick_code") or "")
        sha = str(it.get("sha") or "")
        playable = (not is_dir) and nm.lower().endswith(VIDEO_EXT) and bool(pc)
        items.append({"name": nm,
                      "fid": str(fid_v or cid_v or pc or ""),
                      "sha": sha,
                      "dir": is_dir, "playable": playable,
                      "size": int(it.get("s") or it.get("size") or 0),
                      "play": (f"/v/api/ext/pan/p115/play?fid={pc or fid_v or ''}"
                               if playable else "")})
    items.sort(key=lambda x: (not x["dir"], x["name"]))
    return {"fid": cid, "title": "转存目录 · " + SAVE_DIR, "items": items}


# --------------------------------------------------------------- 取播放直链
def _download_url(pickcode: str) -> str:
    cookie = _cookie_of()
    if not cookie:
        raise PanError("115 网盘未登录")
    ts = str(int(time.time() * 1000))
    payload = encode_params({"pickcode": pickcode}, _RANDOM_KEY)
    h = {"User-Agent": _UA_DL, "Cookie": cookie, "Referer": "https://115.com/",
         "Origin": "https://115.com", "Accept": "application/json, text/plain, */*",
         "Content-Type": "application/json"}
    with httpx.Client(verify=netutil.tls_verify(), trust_env=False, timeout=30,
                      follow_redirects=True, headers=h) as c:
        r = c.post(f"https://proapi.115.com/app/chrome/downurl?t={ts}",
                   json={"data": payload})
    try:
        j = r.json()
    except Exception:  # noqa: BLE001
        raise PanError(f"取直链失败：HTTP {r.status_code}")
    if not j.get("state"):
        raise PanError(f"取直链失败：{j.get('message') or '接口返回异常'}")
    data = j.get("data")
    if isinstance(data, str):
        raw_s = data.strip()
        try:
            data = json.loads(raw_s)
        except Exception:  # noqa: BLE001
            try:
                data = decode_params(raw_s, _RANDOM_KEY)
            except Exception:  # noqa: BLE001
                raise PanError("取直链失败：响应解密异常")
    url = ""
    if isinstance(data, dict):
        # 形如 {fid: {"url": {"url": "..."}}}
        for v in data.values():
            if isinstance(v, dict):
                u = v.get("url")
                if isinstance(u, dict):
                    url = u.get("url") or ""
                elif isinstance(u, str):
                    url = u
                url = url or v.get("download_url") or v.get("file_url") or ""
            if url:
                break
    if not url:
        raise PanError("取直链失败：未返回下载地址（可能被风控或文件不可下载）")
    return url


def playable(fid: str) -> dict:
    """按 pickcode 实时换播放直链。"""
    url = _download_url(fid)
    cache_touch(fid)
    return {"url": url, "resolution": "original", "m3u8": False,
            "headers": stream_headers()}


def playable_url(fid: str) -> str:
    return playable(fid)["url"]


def auth_cookie_or_raise() -> str:
    """仅做登录校验；播放直链自带签名，不向 CDN 透传 Cookie。"""
    cookie = _cookie_of()
    if not cookie:
        raise PanError("115 网盘未登录")
    return ""


def stream_headers() -> dict:
    """115 CDN 需要浏览器 UA + Referer，否则 403。"""
    return {"User-Agent": _UA_DL, "Referer": "https://115.com/"}


# --------------------------------------------------------------- 转存缓存账本
def cache_register(fids, meta=None) -> None:
    return None


def cache_touch(fid) -> None:
    return None


def cache_summary() -> dict:
    return {"count": 0, "size": 0, "oldest_age": 0}


def cleanup_expired(ttl_seconds=6 * 3600, max_delete=50) -> dict:
    # 与夸克/UC/阿里同契约，避免未来接入统一清理循环时把 dict 当 int 用。
    return {"deleted": 0, "freed": 0, "reason": "not_supported"}
