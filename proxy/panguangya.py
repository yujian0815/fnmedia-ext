"""光鸭云盘（guangyapan）网盘模块。

能力对齐 quark/uc/ali/115 模块：扫码登录（OAuth Device Code）、Token 导入、
分享解析转存、目录浏览、换播放直链。接口与 OpenList 官方 guangyapan 驱动一致。

- 账号域：https://account.guangyapan.com（设备码 / token / 用户信息）
- 业务域：https://api.guangyapan.com（文件列表 / 直链 / 转存 / 建目录）
"""

from __future__ import annotations

import io
import json
import os
import state_paths
import re
import time
import urllib.parse
import urllib.request


ACCOUNT_BASE = "https://account.guangyapan.com"
API_BASE = "https://api.guangyapan.com"

CLIENT_ID = "aMe-8VSlkrbQXpUR"
CLIENT_VERSION = "0.0.1"
SDK_VERSION = "9.0.2"
PROTOCOL_VERSION = "301"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36")

STATE_PATH = state_paths.state_path("pan_guangya.json")

SAVE_DIR = "fnmedia转存"
VIDEO_EXT = (".mp4", ".mkv", ".avi", ".mov", ".m4v", ".flv", ".ts", ".webm",
             ".rmvb", ".rm", ".wmv", ".mpg", ".mpeg", ".m2ts", ".iso")


class PanError(Exception):
    pass


# ------------------------------------------------------------------ 状态存取
def _now() -> int:
    return int(time.time())


def _load() -> dict:
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:  # noqa: BLE001
        return {}


def _save(st: dict) -> None:
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_PATH)


def _device_id(st: dict | None = None) -> str:
    st = st if st is not None else _load()
    did = st.get("device_id") or ""
    if not did:
        import uuid
        did = str(uuid.uuid4())
        st["device_id"] = did
        _save(st)
    return did


def _account_headers(did: str) -> dict:
    return {
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "User-Agent": UA,
        "Origin": "https://www.guangyapan.com",
        "Referer": "https://www.guangyapan.com/",
        "X-Client-Id": CLIENT_ID,
        "X-Client-Version": CLIENT_VERSION,
        "X-Protocol-Version": PROTOCOL_VERSION,
        "X-SDK-Version": SDK_VERSION,
        "X-Device-Id": did,
        "X-Device-Name": "PC-Chrome",
        "X-Device-Model": "chrome%2F147.0.0.0",
        "X-Net-Work-Type": "NONE",
        "X-OS-Version": "MacIntel",
        "X-Platform-Version": "1",
        "X-Provider-Name": "NONE",
    }


def _api_headers(token: str, did: str) -> dict:
    return {
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "User-Agent": UA,
        "Origin": "https://www.guangyapan.com",
        "Referer": "https://www.guangyapan.com/",
        "Authorization": "Bearer " + token,
        "Did": did,
        "Dt": "4",
    }


def _post(url: str, body: dict, headers: dict, timeout: float = 30) -> dict:
    raw = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=raw, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace") or "{}")
    except urllib.error.HTTPError as exc:  # 4xx 也带回包体（device 轮询依赖）
        try:
            return json.loads(exc.read().decode("utf-8", "replace") or "{}")
        except Exception:  # noqa: BLE001
            raise PanError(f"请求失败：HTTP {exc.code}") from None
    except Exception as exc:  # noqa: BLE001
        raise PanError(f"网络请求失败：{str(exc)[:120]}") from None


def _ok(j: dict) -> bool:
    if not isinstance(j, dict):
        return False
    if j.get("error"):
        return False
    code = j.get("code")
    if code not in (None, 0):
        return False
    msg = (j.get("msg") or "").strip().lower()
    return msg in ("", "success", "ok")


# ------------------------------------------------------------------ 登录态
def logged_in() -> bool:
    st = _load()
    return bool(st.get("access_token") or st.get("refresh_token"))


def account_info_safe() -> dict:
    st = _load()
    return {"logged_in": logged_in(),
            "nickname": st.get("nickname") or "", "vip": bool(st.get("vip")),
            "phone": st.get("phone") or "", "uid": st.get("uid") or "",
            "saved_ts": int(st.get("login_at") or 0)}


def _refresh_token(st: dict) -> bool:
    rt = st.get("refresh_token") or ""
    if not rt:
        return False
    did = _device_id(st)
    j = _post(ACCOUNT_BASE + "/v1/auth/token",
              {"grant_type": "refresh_token", "refresh_token": rt, "client_id": CLIENT_ID},
              _account_headers(did))
    if not j.get("access_token"):
        return False
    st["access_token"] = j["access_token"]
    st["refresh_token"] = j.get("refresh_token") or rt
    st["expires_at"] = _now() + int(j.get("expires_in") or 7200)
    _save(st)
    return True


def _access_token(force_refresh: bool = False) -> str:
    st = _load()
    tok = st.get("access_token") or ""
    exp = int(st.get("expires_at") or 0)
    if force_refresh or (tok and exp and exp - 120 < _now()) or not tok:
        if _refresh_token(st):
            tok = st.get("access_token")
    if not tok:
        raise PanError("光鸭云盘未登录")
    return tok


def _api(path: str, body: dict, retry: bool = True) -> dict:
    st = _load()
    did = _device_id(st)
    tok = _access_token()
    j = _post(API_BASE + path, body, _api_headers(tok, did))
    if retry and not _ok(j) and (j.get("code") in (401, 403) or "token" in str(j.get("msg", "")).lower()):
        if _refresh_token(st):
            j = _post(API_BASE + path, body, _api_headers(st["access_token"], did))
    if not _ok(j):
        raise PanError(f"{j.get('msg') or j.get('error') or '接口返回异常'}（code={j.get('code')}）")
    return j.get("data") or {}


def _fetch_me(st: dict) -> None:
    try:
        tok = st.get("access_token")
        did = _device_id(st)
        j = _post(ACCOUNT_BASE + "/v1/user/me", {}, _api_headers(tok, did))
        if isinstance(j, dict):
            st["uid"] = str(j.get("sub") or j.get("uid") or st.get("uid") or "")
            st["nickname"] = j.get("nickname") or j.get("name") or st.get("nickname") or "光鸭用户"
            st["phone"] = j.get("phone") or st.get("phone") or ""
        _save(st)
    except Exception:  # noqa: BLE001
        pass


# ------------------------------------------------------------------ 扫码登录
def qr_png(text: str, scale: int = 9) -> bytes:
    import segno
    buf = io.BytesIO()
    segno.make(text, error="m").save(buf, kind="png", scale=scale, border=2)
    return buf.getvalue()


def qr_start() -> dict:
    st = _load()
    did = _device_id(st)
    j = _post(ACCOUNT_BASE + "/v1/auth/device/code",
              {"client_id": CLIENT_ID, "scope": "user"}, _account_headers(did))
    dc = j.get("device_code") or (j.get("data") or {}).get("device_code")
    if not dc:
        raise PanError("生成光鸭登录码失败：" + str(j.get("error") or j.get("msg") or "无 device_code")[:100])
    url = (j.get("verification_uri_complete")
           or (j.get("data") or {}).get("verification_uri_complete")
           or "https://www.guangyapan.com/")
    st["pending"] = {"device_code": dc,
                     "interval": int(j.get("interval") or 2),
                     "expires_at": _now() + int(j.get("expires_in") or 120)}
    _save(st)
    return {"token": dc, "request_id": dc, "qr_text": url,
            "user_code": j.get("user_code") or "", "url": url}


def qr_poll(session: dict) -> dict:
    st = _load()
    pend = st.get("pending") or {}
    dc = (session or {}).get("device_code") or (session or {}).get("token") or pend.get("device_code")
    if not dc:
        return {"status": "expired", "msg": "登录会话已失效，请重新生成"}
    exp = int(pend.get("expires_at") or 0)
    if exp and exp < _now():
        st.pop("pending", None)
        _save(st)
        return {"status": "expired"}
    j = _post(ACCOUNT_BASE + "/v1/auth/token",
              {"grant_type": "urn:ietf:params:oauth:grant-type:device_code",
               "device_code": dc, "client_id": CLIENT_ID},
              _account_headers(_device_id(st)))
    err = str(j.get("error") or "")
    if err == "authorization_pending":
        return {"status": "waiting"}
    if err == "slow_down":
        return {"status": "waiting"}
    if err in ("access_denied", "expired_token"):
        st.pop("pending", None)
        _save(st)
        return {"status": "expired",
                "msg": "已取消授权" if err == "access_denied" else "二维码已过期"}
    tok = j.get("access_token")
    if not tok:
        return {"status": "waiting"}
    st["access_token"] = tok
    st["refresh_token"] = j.get("refresh_token") or ""
    st["expires_at"] = _now() + int(j.get("expires_in") or 7200)
    st.pop("pending", None)
    st["login_at"] = _now()
    _save(st)
    _fetch_me(st)
    return {"status": "success", "nickname": st.get("nickname") or "光鸭用户"}


def set_cookie(raw: str) -> dict:
    """兼容前端“粘贴凭据”：支持整段 JSON、裸 access_token、refresh_token。"""
    raw = (raw or "").strip()
    if not raw:
        raise PanError("请填入 access_token / refresh_token")
    st = _load()
    tok, rt = "", ""
    if raw.startswith("{"):
        try:
            j = json.loads(raw)
        except Exception:  # noqa: BLE001
            raise PanError("凭据格式错误：不是合法 JSON") from None
        tok = j.get("access_token") or j.get("accessToken") or ""
        rt = j.get("refresh_token") or j.get("refreshToken") or ""
    else:
        tok = raw
    if rt and not tok:
        st["refresh_token"] = rt
        if not _refresh_token(st):
            raise PanError("refresh_token 无效或已过期")
    else:
        st["access_token"] = tok
        st["refresh_token"] = rt or st.get("refresh_token") or ""
        st["expires_at"] = _now() + 7200
        _save(st)
        if not rt:
            _save(st)
    _fetch_me(st)
    if not st.get("access_token"):
        raise PanError("凭据校验失败，请重新扫码登录")
    return {"nickname": st.get("nickname") or "光鸭用户"}


def logout() -> None:
    st = _load()
    for k in ("access_token", "refresh_token", "expires_at", "pending", "nickname", "uid", "phone", "vip"):
        st.pop(k, None)
    _save(st)


# ------------------------------------------------------------------ 分享解析
_SHARE_RE = re.compile(r"guangyapan\.com/s/([A-Za-z0-9_\-]+)(?:\?[^\s]*?code=([A-Za-z0-9]+))?")


def parse_share(url: str) -> tuple[str, str]:
    m = _SHARE_RE.search(url or "")
    if not m:
        raise PanError("不是光鸭云盘分享链接")
    sid = m.group(1)
    code = m.group(2) or ""
    if not code:
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        code = (q.get("code") or q.get("pwd") or [""])[0]
    return sid, code


def _public_post(path: str, body: dict) -> dict:
    st = _load()
    did = _device_id(st)
    h = {
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "User-Agent": UA,
        "Origin": "https://www.guangyapan.com",
        "Referer": "https://www.guangyapan.com/",
        "Did": did,
        "Dt": "4",
    }
    j = _post(API_BASE + path, body, h)
    if not _ok(j):
        raise PanError(f"{j.get('msg') or j.get('error') or '接口返回异常'}（code={j.get('code')}）")
    return j.get("data") or {}


def _share_access_token(share_id: str, code: str) -> str:
    summ = _public_post("/nd.bizuserres.s/v1/get_share_summary", {"shareId": share_id})
    need = bool(summ.get("needCode"))
    if need and not code:
        raise PanError("该分享需要提取码，请带上 ?code=xxxx 再试")
    if summ.get("shareType") in (2, "2") or summ.get("dirType") == 99:
        pass
    d = _public_post("/nd.bizuserres.s/v1/get_share_access_token",
                     {"shareId": share_id, "code": code})
    tok = d.get("accessToken") or d.get("access_token") or ""
    if not tok:
        raise PanError("提取码错误或分享已失效")
    return tok


def _share_files(token: str, parent_id: str = "") -> list:
    out: list = []
    for page in range(0, 100):
        d = _public_post("/nd.bizuserres.s/v1/get_share_page_files_list",
                         {"accessToken": token, "parentId": parent_id,
                          "page": page, "pageSize": 100,
                          "orderBy": 0, "sortType": 0})
        lst = d.get("list") or d.get("files") or []
        out.extend(lst)
        total = int(d.get("total") or 0)
        if len(lst) < 100 or (total and len(out) >= total):
            break
    return out


def _create_dir(name: str, parent_id: str = "") -> str:
    d = _api("/nd.bizuserres.s/v1/file/create_dir", {"parentId": parent_id, "dirName": name})
    return str(d.get("fileId") or d.get("id") or "")


def _file_list(parent_id: str = "", page_size: int = 200) -> list:
    out: list = []
    for page in range(0, 100):
        d = _api("/userres/v1/file/get_file_list",
                 {"parentId": parent_id, "page": page, "pageSize": page_size,
                  "orderBy": 0, "sortType": 0})
        lst = d.get("list") or []
        out.extend(lst)
        total = int(d.get("total") or 0)
        if len(lst) < page_size or (total and len(out) >= total):
            break
    return out


def _ensure_save_dir() -> str:
    for it in _file_list(""):
        if str(it.get("fileName")) == SAVE_DIR and int(it.get("resType") or 0) == 2:
            return str(it.get("fileId") or "")
    return _create_dir(SAVE_DIR)


def _is_dir(it: dict) -> bool:
    return int(it.get("resType") or 0) == 2


def _wait_files(cid: str, names: set, need: int, timeout: float = 40.0) -> dict:
    got: dict = {}
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            for it in _file_list(cid):
                nm = str(it.get("fileName") or "")
                if nm in names and not _is_dir(it):
                    got[nm] = it
        except Exception:  # noqa: BLE001
            pass
        if len(got) >= need:
            break
        time.sleep(2.0)
    return got


def _wait_task(task_id: str, timeout: float = 40.0) -> None:
    if not task_id:
        time.sleep(2.0)
        return
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            d = _api("/nd.bizuserres.s/v1/get_task_status", {"taskId": task_id})
            if int(d.get("status") or 0) in (2, 3):
                return
        except Exception:  # noqa: BLE001
            pass
        time.sleep(2.0)


def resolve_share(url: str, passcode_hint: str = "") -> dict:
    share_id, code = parse_share(url)
    if not code and passcode_hint:
        code = passcode_hint.strip()
    token = _share_access_token(share_id, code)
    files = _share_files(token, "")
    vids = [f for f in files
            if not _is_dir(f) and str(f.get("fileName") or "").lower().endswith(VIDEO_EXT)]
    if not vids:
        dirs = [f for f in files if _is_dir(f)]
        for d in dirs[:3]:
            sub = _share_files(token, str(d.get("fileId") or ""))
            vids.extend([f for f in sub
                         if not _is_dir(f) and str(f.get("fileName") or "").lower().endswith(VIDEO_EXT)])
            if vids:
                break
    if not vids:
        raise PanError("分享内没有可播放的视频文件")
    cid = _ensure_save_dir()
    names = {str(v.get("fileName") or "") for v in vids[:30]}
    d = _api("/nd.bizuserres.s/v1/restore_share",
             {"accessToken": token, "fileIds": [v.get("fileId") for v in vids[:30]],
              "parentId": cid})
    _wait_task(str(d.get("taskId") or ""))
    saved = _wait_files(cid, names, len(names))
    out = []
    for v in vids:
        nm = str(v.get("fileName") or "")
        it = saved.get(nm)
        if not it:
            continue
        fid = str(it.get("fileId") or "")
        if not fid:
            continue
        out.append({"name": nm, "size": int(it.get("fileSize") or v.get("fileSize") or 0),
                    "fid": fid, "url": f"/v/api/ext/pan/guangya/play?fid={fid}"})
    if not out:
        raise PanError("转存成功但文件尚未落地，请稍后在网盘转存目录查看")
    title = ""
    try:
        title = str((_public_post("/nd.bizuserres.s/v1/get_share_summary",
                                  {"shareId": share_id}) or {}).get("title") or "")
    except Exception:  # noqa: BLE001
        pass
    return {"title": title or "光鸭云盘分享", "items": out}


# ------------------------------------------------------------------ 目录与播放
def save_dir_id() -> str:
    if not logged_in():
        return ""
    try:
        return _ensure_save_dir()
    except Exception:  # noqa: BLE001
        return ""


def list_dir(fid: str = "") -> dict:
    cid = fid or save_dir_id()
    items = []
    for it in _file_list(cid):
        nm = str(it.get("fileName") or "")
        is_dir = _is_dir(it)
        f = str(it.get("fileId") or "")
        playable_ = (not is_dir) and nm.lower().endswith(VIDEO_EXT)
        items.append({"name": nm, "fid": f, "dir": is_dir, "playable": playable_,
                      "size": int(it.get("fileSize") or 0),
                      "play": (f"/v/api/ext/pan/guangya/play?fid={f}" if playable_ else "")})
    items.sort(key=lambda x: (not x["dir"], x["name"]))
    return {"fid": cid, "title": "转存目录 · " + SAVE_DIR, "items": items}


def _download_url(fid: str) -> str:
    d = _api("/nd.bizuserres.s/v1/get_res_download_url", {"fileId": fid})
    for _k in ("signedURL", "signedUrl", "downloadUrl", "downloadURL",
               "download_url", "url", "fileUrl"):
        v = d.get(_k) if isinstance(d, dict) else None
        if isinstance(v, dict):
            v = v.get("url") or v.get("signedURL") or ""
        if v:
            return str(v).strip()
    url = ""
    if not url:
        raise PanError("取播放直链失败：接口未返回地址")
    return url


def playable(fid: str) -> dict:
    return {"url": _download_url(fid), "resolution": "original", "m3u8": False,
            "headers": stream_headers()}


def playable_url(fid: str) -> str:
    return playable(fid)["url"]


def auth_cookie_or_raise() -> str:
    if not logged_in():
        raise PanError("光鸭云盘未登录")
    return ""


def stream_headers() -> dict:
    return {"User-Agent": UA, "Referer": "https://www.guangyapan.com/"}


# ------------------------------------------------------------------ 转存缓存（占位）
def cache_register(fids, meta=None) -> None:
    return None


def cache_touch(fid) -> None:
    return None


def cache_summary() -> dict:
    return {"count": 0, "size": 0, "oldest_age": 0}


def cleanup_expired(ttl_seconds=6 * 3600, max_delete=50) -> dict:
    # 与夸克/UC/阿里同契约，避免未来接入统一清理循环时把 dict 当 int 用。
    return {"deleted": 0, "freed": 0, "reason": "not_supported"}
