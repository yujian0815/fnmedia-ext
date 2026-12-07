#!/usr/bin/env python3
"""网盘登录态桥：TVBox / Guard 云盘源复用「网盘管理」里已登录的账号。

设计边界：
- 只读取各网盘模块已持久化的登录态，不复制、不新增凭据文件；
- 不改变网盘模块的登录/转存/播放接口，也不参与 v0.2.42 的选线/竞速；
- ext 只在调用自研引擎前临时合并，原始 guard_ext 始终保留在配置里，
  用户退出某个网盘后下一次调用立即不再注入。
"""
from __future__ import annotations

import importlib
import json
import re
import threading
import time

# provider -> (module, display name)
PROVIDERS: dict[str, tuple[str, str]] = {
    "quark": ("pan", "夸克"),
    "uc": ("panuc", "UC"),
    "ali": ("panali", "阿里云盘"),
    "baidu": ("panbaidu", "百度"),
    "xunlei": ("panxunlei", "迅雷"),
    "115": ("pan115", "115"),
    "guangya": ("panguangya", "光鸭"),
}
_DISPLAY = {k: v[1] for k, v in PROVIDERS.items()}

# api / 名称 / ext 中的站点特征。顺序有意义：先具体网盘，再通用。
_HINTS: list[tuple[str, re.Pattern]] = [
    ("quark", re.compile(r"(quark|夸克|誇克)", re.I)),
    ("uc", re.compile(r"(uc(?:drive|pan|网盘|網盤)|uc\.cn|(?<![a-z])uc(?![a-z]))", re.I)),
    ("ali", re.compile(r"(ali(?:yundrive|pan|yun)|阿里云盘|阿里雲盤)", re.I)),
    ("baidu", re.compile(r"(baidu|百度网盘|百度網盤)", re.I)),
    ("xunlei", re.compile(r"(xunlei|迅雷)", re.I)),
    ("115", re.compile(r"(?<![0-9])115(?![0-9])", re.I)),
    ("guangya", re.compile(r"(guangya|光鸭|光鴨)", re.I)),
]
_AUTH_KEY = re.compile(
    r"^(cookie|cookies|token|access_?token|refresh_?token|authorization|auth|"
    r"pan_?token|pan_?cookie|bduss|stoken|uid|user_?id|drive_?id)$", re.I)

_CACHE: dict[str, tuple[float, dict]] = {}
_CACHE_LOCK = threading.Lock()
_TTL = 45.0


def display_name(provider: str) -> str:
    return _DISPLAY.get(str(provider or ""), str(provider or ""))


def provider_for(api: str = "", name: str = "", ext=None) -> str:
    """从 CatVod api/站点名/ext 判断网盘类型；识别不了返回空串。"""
    text = " ".join(str(x or "") for x in (api, name))
    for provider, pat in _HINTS:
        if pat.search(text):
            return provider
    if ext:
        raw = json.dumps(ext, ensure_ascii=False) if not isinstance(ext, str) else ext
        low = raw[:4096]
        for provider, pat in _HINTS:
            if pat.search(low):
                return provider
    return ""


def _scrub_value(value):
    """递归移除 ext 中的登录凭据，保留站点配置。"""
    if isinstance(value, dict):
        return {k: _scrub_value(v) for k, v in value.items()
                if not _AUTH_KEY.match(str(k))}
    if isinstance(value, list):
        return [_scrub_value(v) for v in value]
    return value


def scrub_ext(ext):
    """去掉订阅 ext 里的 cookie/token；纯凭据字符串直接清空。

    统一登录态在导入/播放时由 merge_ext 注入，订阅里的旧凭据不落库。
    """
    if isinstance(ext, (dict, list)):
        cleaned = _scrub_value(ext)
        return cleaned or ""
    if ext is None:
        return ""
    text = str(ext).strip()
    if not text:
        return ""
    if text[:1] in ("{", "["):
        try:
            cleaned = _scrub_value(json.loads(text))
        except (TypeError, ValueError):
            return text
        if isinstance(cleaned, (dict, list)):
            return json.dumps(cleaned, ensure_ascii=False, separators=(",", ":")) if cleaned else ""
    # 形如 "k=v; k2=v2" 的裸 cookie 串不是可保留配置。
    if "=" in text and (";" in text or len(text) > 24) and "://" not in text:
        return ""
    return text


def _module(provider: str):
    spec = PROVIDERS.get(str(provider or ""))
    if not spec:
        return None
    try:
        return importlib.import_module(spec[0])
    except Exception:
        return None


def available(provider: str) -> bool:
    """只看已持久化状态，不发网络请求（导入分类/管理页展示用）。"""
    mod = _module(provider)
    if mod is None:
        return False
    try:
        return bool(mod.account_info_safe().get("logged_in"))
    except Exception:
        return False


def _credential_uncached(provider: str) -> dict:
    mod = _module(provider)
    if mod is None:
        return {}
    out: dict = {}
    try:
        if provider in ("quark", "uc", "baidu"):
            cookie = str(mod.auth_cookie_or_raise() or "")
            if cookie:
                out["cookie"] = cookie
        elif provider == "115":
            cookie = str(mod._cookie_of() or "")
            if cookie:
                out["cookie"] = cookie
        elif provider == "ali":
            st = mod._load()
            token = str(mod.access_token() or "")
            if token:
                out["token"] = token
                out["access_token"] = token
            rt = str(st.get("refresh_token") or "")
            if rt:
                out["refresh_token"] = rt
        elif provider == "xunlei":
            st = mod._load()
            token = str(mod.access_token() or "")
            if token:
                out["token"] = token
                out["access_token"] = token
            rt = str(st.get("refresh_token") or "")
            if rt:
                out["refresh_token"] = rt
        elif provider == "guangya":
            st = mod._load()
            token = str(mod._access_token() or "")
            if token:
                out["token"] = token
                out["access_token"] = token
            rt = str(st.get("refresh_token") or "")
            if rt:
                out["refresh_token"] = rt
    except Exception:
        return {}
    return out


def credential(provider: str) -> dict:
    """取当前登录凭据（可能触发各模块自己的续期，失败返回空）。

    缓存只在「仍处于登录态且凭据非空」时生效：用户退出网盘或刚登录后，
    下一次调用立即反映真实状态，不会继续注入旧 cookie。
    """
    provider = str(provider or "")
    if provider not in PROVIDERS:
        return {}
    if not available(provider):
        invalidate(provider)
        return {}
    now = time.time()
    with _CACHE_LOCK:
        hit = _CACHE.get(provider)
        if hit and now - hit[0] < _TTL:
            return dict(hit[1])
    out = _credential_uncached(provider)
    if out:
        with _CACHE_LOCK:
            _CACHE[provider] = (now, dict(out))
    else:
        invalidate(provider)
    return out


def invalidate(provider: str = "") -> None:
    with _CACHE_LOCK:
        if provider:
            _CACHE.pop(str(provider), None)
        else:
            _CACHE.clear()


def _merge_dict(ext: dict, cred: dict) -> dict:
    """替换 ext 里已有的认证字段；没有认证字段时补最常见的 cookie/token。"""
    out = dict(ext)
    replaced = False
    for key in list(out.keys()):
        norm = str(key or "").strip().lower().replace("-", "_")
        if not _AUTH_KEY.match(norm):
            continue
        # 只替换语义相同的值：cookie 字段不塞 token，反之亦然。
        if "cookie" in norm and "cookie" in cred:
            out[key] = cred["cookie"]
            replaced = True
        elif "token" in norm or norm in ("auth", "authorization"):
            if "token" in cred:
                out[key] = cred["token"]
                replaced = True
            elif "cookie" in cred and norm in ("auth", "authorization"):
                out[key] = cred["cookie"]
                replaced = True
    if not replaced:
        if "cookie" in cred:
            out.setdefault("cookie", cred["cookie"])
        elif "token" in cred:
            out.setdefault("token", cred["token"])
    if "refresh_token" in cred:
        for key in ("refresh_token", "refreshToken", "refreshTokenValue"):
            if key in out:
                out[key] = cred["refresh_token"]
    return out


def merge_ext(provider: str, ext) -> str:
    """把网盘登录态合并进 CatVod ext；失败/未登录时原样返回。"""
    raw = str(ext or "")
    cred = credential(provider)
    if not cred:
        return raw
    stripped = raw.strip()
    if not stripped:
        return cred.get("cookie") or cred.get("token") or ""
    if stripped.startswith("{") or stripped.startswith("["):
        try:
            obj = json.loads(stripped)
        except Exception:
            return raw
        if isinstance(obj, dict):
            try:
                return json.dumps(_merge_dict(obj, cred), ensure_ascii=False,
                                  separators=(",", ":"))[:4096]
            except Exception:
                return raw
        return raw
    # 纯 cookie 或纯 token：只替换同形态的字符串，URL/JSON 配置保持不动。
    if cred.get("cookie") and (not stripped or "=" in stripped) and "://" not in stripped:
        return cred["cookie"][:4096]
    if cred.get("token") and "://" not in stripped and "{" not in stripped:
        return cred["token"][:4096]
    return raw
