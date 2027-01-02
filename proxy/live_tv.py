#!/usr/bin/env python3
"""直播电视（IPTV / M3U 与已有 Python 直播源）独立模块。

本模块与 VOD 播放链路完全隔离：

- 用户可登记 M3U/IPTV 地址（保存到 state/live_tv.json），按分组浏览频道；
- 已登记的 Python 直播源（由 providers.is_live_source 识别）只在这里提供
  频道目录与 playerContent 解析，不参与电影/电视剧搜索；
- 浏览器只拿到 /v/live-tv/stream?t=<随机短时令牌>，真实上游地址与请求头
  保存在服务端内存中；令牌由管理员在播放接口里签发，不能充当开放代理；
- 上游 HLS 清单在服务端改写为同源令牌地址，分片/密钥/子清单经同一入口转发，
  解决浏览器直连 IPTV 的 CORS 与 Referer/UA 防盗链问题。

公开构建不包含 Python/DRPY 运行时；对应函数用构建期私有块包裹并保留
空实现，M3U 功能在公开构建中可用。
"""
from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import os
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

import features
import netutil
from state_paths import state_path

_log = logging.getLogger("fnmedia.live_tv")

STATE_FILE = "live_tv.json"
MAX_SOURCES = 20
MAX_M3U_BYTES = 8 * 1024 * 1024
MAX_CHANNELS = 4000
MAX_MANIFEST_BYTES = 2 * 1024 * 1024
CHANNEL_CACHE_TTL = 300.0
TOKEN_TTL = 6 * 3600.0
MAX_TOKENS = 8192
DEFAULT_UA = "Mozilla/5.0"

_SOURCE_LOCK = threading.RLock()
_CHANNEL_CACHE: dict[str, tuple[float, list[dict]]] = {}
_TOKENS: dict[str, dict] = {}
_TOKENS_LOCK = threading.Lock()
_RECOVERED_SCRIPTS: dict[str, str] = {}

_ATTR_RE = re.compile(r'([A-Za-z0-9_-]+)\s*=\s*"([^"]*)"')
_URI_ATTR_RE = re.compile(r'URI="([^"]*)"')
_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")
_ALLOWED_HEADERS = {
    "user-agent", "referer", "origin", "cookie", "authorization", "accept",
    "accept-language",
}
_HEADER_CANON = {
    "user-agent": "User-Agent",
    "referer": "Referer",
    "origin": "Origin",
    "cookie": "Cookie",
    "authorization": "Authorization",
    "accept": "Accept",
    "accept-language": "Accept-Language",
}
_VIDEO_SUFFIXES = (".mp4", ".m4v", ".webm", ".mov", ".mkv")


class LiveTvError(Exception):
    """对用户可读的直播源/播放错误。"""


def _is_http_url(value: Any) -> bool:
    try:
        u = urlsplit(str(value or "").strip())
    except ValueError:
        return False
    return u.scheme.lower() in ("http", "https") and bool(u.hostname)


def _clean_text(value: Any, limit: int = 300) -> str:
    return re.sub(r"[\x00-\x1f\x7f]+", " ", str(value or "")).strip()[:limit]


# ---------------------------------------------------------------- 源登记

def _state_file() -> Path:
    return Path(state_path(STATE_FILE))


def _load_state() -> dict:
    path = _state_file()
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {"sources": []}
    except OSError as exc:
        _log.warning("read %s failed: %s", path, exc)
        return {"sources": []}
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        _log.warning("ignoring corrupt %s", path)
        return {"sources": []}
    if not isinstance(data, dict) or not isinstance(data.get("sources"), list):
        return {"sources": []}
    rows = []
    seen = set()
    for item in data["sources"]:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        if not _is_http_url(url) or url in seen:
            continue
        seen.add(url)
        sid = _m3u_source_id(url)
        rows.append({
            "id": sid,
            "kind": "m3u",
            "name": _clean_text(item.get("name") or "IPTV 直播源", 60),
            "url": url[:2048],
            "enabled": bool(item.get("enabled", True)),
        })
        if len(rows) >= MAX_SOURCES:
            break
    return {"sources": rows}


def _save_state(state: dict) -> None:
    path = _state_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp-" + secrets.token_hex(4))
    payload = json.dumps({"sources": state.get("sources") or []},
                         ensure_ascii=False, indent=2)
    try:
        tmp.write_text(payload, encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _m3u_source_id(url: str) -> str:
    return "iptv-" + hashlib.sha1(url.strip().encode("utf-8")).hexdigest()[:12]


def load_iptv_sources() -> list[dict]:
    with _SOURCE_LOCK:
        return [dict(s) for s in _load_state()["sources"]]


def save_iptv_source(name: str, url: str, *, enabled: bool = True,
                     source_id: str = "") -> dict:
    """新增或更新一个 IPTV/M3U 源；返回登记后的源。"""
    url = str(url or "").strip()[:2048]
    source_id = str(source_id or "").strip()
    with _SOURCE_LOCK:
        state = _load_state()
        rows = state["sources"]
        hit = None
        if source_id:
            hit = next((s for s in rows if s["id"] == source_id), None)
        if not url and hit is not None:
            # 启停/改名时允许沿用已登记的地址。
            url = str(hit.get("url") or "")
        if not _is_http_url(url):
            raise LiveTvError("直播源地址必须是 http(s):// 开头的 M3U/IPTV 地址")
        name = _clean_text(name, 60) or (hit or {}).get("name") or "IPTV 直播源"
        if hit is None:
            same = next((s for s in rows if s["url"] == url), None)
            hit = same
        if hit is None:
            if len(rows) >= MAX_SOURCES:
                raise LiveTvError(f"最多登记 {MAX_SOURCES} 个 IPTV 直播源")
            hit = {
                "id": _m3u_source_id(url),
                "kind": "m3u",
                "name": name,
                "url": url,
                "enabled": bool(enabled),
            }
            rows.append(hit)
        else:
            hit["name"] = name
            hit["url"] = url
            hit["id"] = _m3u_source_id(url)
            hit["enabled"] = bool(enabled)
        _save_state(state)
    _invalidate_channels(hit["id"])
    return dict(hit)


def delete_iptv_source(source_id: str) -> bool:
    source_id = str(source_id or "").strip()
    if not source_id:
        return False
    with _SOURCE_LOCK:
        state = _load_state()
        rows = state["sources"]
        kept = [s for s in rows if s["id"] != source_id]
        if len(kept) == len(rows):
            return False
        state["sources"] = kept
        _save_state(state)
    _invalidate_channels(source_id)
    return True


def _invalidate_channels(source_id: str) -> None:
    for key in [k for k in _CHANNEL_CACHE if k.startswith(str(source_id) + "::")]:
        _CHANNEL_CACHE.pop(key, None)


def _pyspider_recoverable(source: dict) -> bool:
    """订阅脚本缺失时是否还有可尝试的恢复地址。"""
    if _is_http_url(source.get("py_url")) \
            or _is_http_url(source.get("py_subscription_url")):
        return True
    for field in ("py_ext", "api"):
        value = str(source.get(field) or "").strip()
        if _is_http_url(value) and urlsplit(value).path.lower().endswith(".py"):
            return True
    return False


def _python_live_sources() -> list[dict]:
    """从已登记的 Python 蜘蛛源里挑出直播源（频道目录型）。"""
    if not features.PYSPIDER:
        return []
    try:
        import config as cfgmod
        import providers
    except Exception:  # noqa: BLE001
        return []
    rows = []
    for src in cfgmod.config.all_sources():
        if not src.get("pyspider"):
            continue
        api = str(src.get("api") or "")
        try:
            live = providers.is_live_source(src)
        except Exception:  # noqa: BLE001
            live = str(src.get("media_kind") or "").lower() == "live"
        if not live:
            continue
        is_user_py = api.startswith("py://")
        rows.append({
            "id": str(src.get("id") or ""),
            "kind": "py" if is_user_py else "python",
            "name": _clean_text(src.get("name") or src.get("id"), 80),
            "enabled": bool(src.get("enabled", True)),
            "builtin": bool(src.get("builtin")),
            "available": (_py_worker_available(api) if is_user_py
                          else bool(providers._pyspider_ready(src)
                                    or _pyspider_recoverable(src))),
        })
    return rows


def _py_worker_available(api: str) -> bool:
    """用户 Python 源脚本是否还在 state/pyspider/scripts 下。"""
    key = str(api or "")[len("py://"):]
    if not key:
        return False
    try:
        import pyspiders
        return os.path.isfile(pyspiders.script_path(key))
    except Exception:  # noqa: BLE001
        return False


def _drpy_live_sources() -> list[dict]:
    """已登记的 DRPY 直播源（虎牙/斗鱼等只有房间目录的规则源）。"""
    if not features.DRPY:
        return []
    try:
        import config as cfgmod
        import providers
    except Exception:  # noqa: BLE001
        return []
    rows = []
    for src in cfgmod.config.all_sources():
        if not src.get("drpy"):
            continue
        api = str(src.get("api") or "")
        # 用户 Python 站源（py://）由 pyspiders worker 执行，归入直播页的
        # Python 源，不在这里重复列出。
        if api.startswith("py://"):
            continue
        try:
            live = providers.is_live_source(src)
        except Exception:  # noqa: BLE001
            live = str(src.get("media_kind") or "").lower() == "live"
        if not live:
            continue
        rows.append({
            "id": str(src.get("id") or ""),
            "kind": "drpy",
            "name": _clean_text(src.get("name") or src.get("id"), 80),
            "enabled": bool(src.get("enabled", True)),
            "builtin": bool(src.get("builtin")),
        })
    return rows


def all_sources() -> list[dict]:
    return load_iptv_sources() + _python_live_sources() + _drpy_live_sources()


def _source_public(src: dict) -> dict:
    if src.get("kind") == "m3u":
        return {
            "id": src["id"], "kind": "m3u", "name": src["name"],
            "url": src.get("url", ""), "enabled": bool(src.get("enabled")),
        }
    return {
        "id": src["id"], "kind": src.get("kind", "python"),
        "name": src["name"],
        "enabled": bool(src.get("enabled")),
        "builtin": bool(src.get("builtin")),
        **({"available": bool(src.get("available", True))}
           if src.get("kind") in ("python", "py") else {}),
    }


def sources_overview() -> dict:
    return {"sources": [_source_public(s) for s in all_sources()]}


def get_source(source_id: str) -> dict | None:
    source_id = str(source_id or "")
    if not source_id:
        return None
    for src in all_sources():
        if src.get("id") == source_id:
            return src
    return None


# ---------------------------------------------------------------- M3U 解析

def _split_extinf(line: str) -> tuple[str, str]:
    """拆 #EXTINF 的属性段与频道名；属性内的逗号不算分隔符。"""
    in_quotes = False
    for idx, ch in enumerate(line):
        if ch == '"':
            in_quotes = not in_quotes
        elif ch == "," and not in_quotes:
            return line[:idx], line[idx + 1:]
    return line, ""


def _extinf_attrs(head: str) -> dict:
    attrs = {}
    for key, value in _ATTR_RE.findall(head):
        attrs[key.strip().lower()] = html.unescape(value)
    return attrs


def parse_m3u(text: str, source_id: str = "",
              source_name: str = "") -> list[dict]:
    """解析 M3U/IPTV 文本为频道行（内部行含 _url/_headers）。"""
    rows: list[dict] = []
    seen: set[tuple[str, str]] = set()
    pending: dict | None = None
    pending_headers: dict[str, str] = {}
    pending_group = ""
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip().lstrip("\ufeff")
        if not line:
            continue
        if line.startswith("#EXTINF"):
            head, name = _split_extinf(line)
            attrs = _extinf_attrs(head)
            pending = {
                "name": _clean_text(html.unescape(name), 160) or "",
                "logo": attrs.get("tvg-logo") or attrs.get("logo") or "",
                "tvg_id": attrs.get("tvg-id") or "",
                "group": _clean_text(
                    attrs.get("group-title") or pending_group or "", 80),
            }
            pending_headers = {}
            continue
        if line.startswith("#EXTGRP:"):
            pending_group = _clean_text(line.split(":", 1)[1], 80)
            if pending is not None and not pending.get("group"):
                pending["group"] = pending_group
            continue
        if line.startswith("#EXTVLCOPT:"):
            opt = line.split(":", 1)[1]
            key, sep, value = opt.partition("=")
            if not sep:
                continue
            key = key.strip().lower()
            mapped = {
                "http-user-agent": "User-Agent",
                "http-referrer": "Referer",
                "http-origin": "Origin",
                "http-cookie": "Cookie",
                "http-authorization": "Authorization",
            }.get(key)
            if mapped and value.strip():
                pending_headers[mapped] = value.strip()[:2048]
            continue
        if line.startswith("#"):
            continue
        if not _is_http_url(line):
            pending = None
            pending_headers = {}
            continue
        if pending is None:
            # 没有 EXTINF 的裸地址：用主机名/文件名兜底，而不是整段 URL 暴露。
            name = _clean_text(
                Path(urlsplit(line).path).name or urlsplit(line).hostname or
                "未命名频道", 80)
            group = pending_group or "未分组"
        else:
            name = pending["name"] or _clean_text(
                Path(urlsplit(line).path).name or "未命名频道", 80)
            group = pending["group"] or pending_group or "未分组"
        if len(rows) >= MAX_CHANNELS:
            break
        # 同一 URL 重复登记只保留先出现的频道（常见于多个分组复用同一路流）。
        key = line
        if key in seen:
            pending = None
            pending_headers = {}
            continue
        seen.add(key)
        cid = "m_" + hashlib.sha1(
            (str(source_id) + "\n" + name + "\n" + line).encode("utf-8")
        ).hexdigest()[:20]
        rows.append({
            "id": cid,
            "name": name,
            "logo": pending["logo"] if pending else "",
            "group": group,
            "_url": line,
            "_headers": dict(pending_headers),
        })
        pending = None
        pending_headers = {}
    return rows


async def _fetch_text(url: str, headers: dict | None = None,
                      timeout: float = 20.0) -> str:
    hdrs = {"User-Agent": DEFAULT_UA}
    hdrs.update(clean_headers(headers))
    try:
        async with netutil.async_client(
                timeout=timeout, follow_redirects=True,
                verify=netutil.tls_verify()) as client:
            async with client.stream("GET", url, headers=hdrs) as resp:
                if resp.status_code >= 400:
                    raise LiveTvError(
                        f"直播源返回 HTTP {resp.status_code}")
                size = 0
                chunks = []
                async for chunk in resp.aiter_bytes():
                    size += len(chunk)
                    if size > MAX_M3U_BYTES:
                        raise LiveTvError("M3U 文件过大（超过 8MB）")
                    chunks.append(chunk)
                raw = b"".join(chunks)
                encoding = resp.encoding or "utf-8"
                try:
                    return raw.decode(encoding, errors="replace")
                except LookupError:
                    return raw.decode("utf-8", errors="replace")
    except LiveTvError:
        raise
    except httpx.TimeoutException as exc:
        raise LiveTvError("读取直播源超时") from exc
    except httpx.HTTPError as exc:
        raise LiveTvError(f"读取直播源失败：{type(exc).__name__}") from exc


async def _fetch_bytes(url: str, *, timeout: float = 20.0,
                       limit: int = MAX_M3U_BYTES) -> bytes:
    """读取远程脚本/小文件（有大小上限，复用直播取源代理配置）。"""
    try:
        async with netutil.async_client(
                timeout=timeout, follow_redirects=True,
                verify=netutil.tls_verify()) as client:
            async with client.stream("GET", url, headers={
                    "User-Agent": DEFAULT_UA}) as resp:
                if resp.status_code >= 400:
                    raise LiveTvError(f"重新下载脚本失败：HTTP {resp.status_code}")
                chunks = []
                size = 0
                async for chunk in resp.aiter_bytes():
                    size += len(chunk)
                    if size > limit:
                        raise LiveTvError("远程脚本过大")
                    chunks.append(chunk)
                return b"".join(chunks)
    except LiveTvError:
        raise
    except httpx.TimeoutException as exc:
        raise LiveTvError("重新下载 Python 直播源脚本超时") from exc
    except httpx.HTTPError as exc:
        raise LiveTvError(
            f"重新下载 Python 直播源脚本失败：{type(exc).__name__}") from exc


async def _m3u_channels(source: dict, *, refresh: bool = False) -> list[dict]:
    sid = str(source.get("id") or "")
    url = str(source.get("url") or "")
    key = f"{sid}::{url}"
    now = time.monotonic()
    if not refresh:
        cached = _CHANNEL_CACHE.get(key)
        if cached and now - cached[0] < CHANNEL_CACHE_TTL:
            return [dict(r) for r in cached[1]]
    text = await _fetch_text(url)
    rows = parse_m3u(text, sid, str(source.get("name") or ""))
    if not rows:
        raise LiveTvError("M3U 中没有可用的 http(s) 直播频道")
    if len(_CHANNEL_CACHE) > 64:
        for old in sorted(_CHANNEL_CACHE, key=lambda k: _CHANNEL_CACHE[k][0])[:16]:
            _CHANNEL_CACHE.pop(old, None)
    _CHANNEL_CACHE[key] = (time.monotonic(), [dict(r) for r in rows])
    return rows


# ---------------------------------------------------------------- Python 直播源

def _rows_of(data: Any) -> list:
    if isinstance(data, list):
        return data
    if not isinstance(data, dict):
        return []
    for key in ("list", "vod_list", "data", "items"):
        value = data.get(key)
        if isinstance(value, list):
            return value
        if isinstance(value, dict):
            nested = _rows_of(value)
            if nested:
                return nested
    return []


def _classes_of(data: Any) -> list[dict]:
    if not isinstance(data, dict):
        return []
    value = data.get("class", data.get("classes"))
    if isinstance(value, list):
        return [c for c in value if isinstance(c, dict)]
    return []


def _row_name(row: dict) -> str:
    return _clean_text(row.get("vod_name") or row.get("name") or
                       row.get("title") or "", 160)


def _row_vod_id(row: dict) -> str:
    return _clean_text(row.get("vod_id") or row.get("id") or "", 500)


def _row_logo(row: dict) -> str:
    return _clean_text(row.get("vod_pic") or row.get("pic") or
                       row.get("logo") or "", 1000)


def _row_group(row: dict, fallback: str) -> str:
    return _clean_text(row.get("type_name") or row.get("group") or
                       fallback or "直播", 80)


def _python_channel_row(row: dict, fallback_group: str) -> dict | None:
    if not isinstance(row, dict):
        return None
    name = _row_name(row)
    if not name:
        return None
    vid = _row_vod_id(row)
    direct = str(row.get("url") or row.get("vod_url") or "").strip()
    group = _row_group(row, fallback_group)
    if vid:
        cid = "p_" + hashlib.sha1(
            (vid + "\n" + group).encode("utf-8")).hexdigest()[:20]
        return {"id": cid, "name": name, "logo": _row_logo(row),
                "group": group, "_vod_id": vid, "_flag": group,
                "_url": direct if _is_http_url(direct) else ""}
    if _is_http_url(direct):
        cid = "u_" + hashlib.sha1(direct.encode("utf-8")).hexdigest()[:20]
        return {"id": cid, "name": name, "logo": _row_logo(row),
                "group": group, "_url": direct, "_headers": {}}
    return None


def _dedupe_channels(rows: list[dict]) -> list[dict]:
    out: list[dict] = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or not row.get("id"):
            continue
        if row["id"] in seen:
            continue
        seen.add(row["id"])
        out.append(row)
        if len(out) >= MAX_CHANNELS:
            break
    return out



if not features.PYSPIDER:
    async def _python_channels(source: dict) -> list[dict]:
        raise LiveTvError("当前构建不包含 Python 直播源支持")

    async def _python_play(source: dict, channel: dict) -> tuple[str, dict]:
        raise LiveTvError("当前构建不包含 Python 直播源支持")


# 用户 Python 站源（api=py://<key>，脚本在 state/pyspider/scripts）走
# pyspiders worker；它们没有 py_script，不能按订阅型 pyspider 读取。
async def _py_source_channels(source: dict) -> list[dict]:
    import pyspiders
    api = str(source.get("api") or "")
    key = api[len("py://"):] if api.startswith("py://") else ""
    script = pyspiders.script_path(key) if key else ""
    if not script or not os.path.isfile(script):
        raise LiveTvError("Python 直播源脚本不存在或不可读")
    source_name = str(source.get("name") or "直播")

    async def call(fn, *args, timeout: float = 12.0):
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(fn, script, *args, timeout=timeout),
                timeout=timeout + 1.0)
        except asyncio.TimeoutError as exc:
            raise LiveTvError("Python 直播源响应超时") from exc

    rows: list[dict] = []
    groups: list[tuple[str, str]] = []
    try:
        home = await call(pyspiders.home)
    except Exception as exc:  # noqa: BLE001
        _log.info("live pysource home failed source=%s: %s",
                  source.get("id"), str(exc)[:160])
        home = {}

    def add_rows(data: Any, fallback_group: str) -> None:
        for value in _rows_of(data):
            row = _python_channel_row(value, fallback_group)
            if row:
                rows.append(row)

    add_rows(home, source_name)
    for cls in _classes_of(home):
        if len(groups) >= 12:
            break
        tid = str(cls.get("type_id") or cls.get("tid") or cls.get("id") or "")
        cname = _clean_text(cls.get("type_name") or cls.get("name") or
                            cls.get("title") or "", 80)
        if tid:
            groups.append((tid, cname or source_name))

    if not rows and groups:
        sem = asyncio.Semaphore(4)

        async def load_group(tid: str, cname: str):
            async with sem:
                try:
                    data = await call(pyspiders.category, tid, 1, {})
                except Exception as exc:  # noqa: BLE001
                    _log.info("live pysource category failed source=%s tid=%s: %s",
                              source.get("id"), tid, str(exc)[:120])
                    return []
                out = []
                for value in _rows_of(data):
                    row = _python_channel_row(value, cname)
                    if row:
                        out.append(row)
                return out

        collected = await asyncio.gather(
            *(load_group(tid, cname) for tid, cname in groups),
            return_exceptions=True)
        for item in collected:
            if isinstance(item, list):
                rows.extend(item)

    if not rows:
        for key_word in ("直播", "央视"):
            try:
                data = await call(pyspiders.search, key_word, False, 1)
            except Exception:  # noqa: BLE001
                continue
            add_rows(data, source_name)
            if rows:
                break

    rows = _dedupe_channels(rows)
    if not rows:
        raise LiveTvError("该直播源没有返回频道（home/category/search 均为空）")
    return rows


async def _py_play(source: dict, channel: dict) -> tuple[str, dict]:
    import pyspiders
    api = str(source.get("api") or "")
    key = api[len("py://"):] if api.startswith("py://") else ""
    script = pyspiders.script_path(key) if key else ""
    if not script or not os.path.isfile(script):
        raise LiveTvError("Python 直播源脚本不存在或不可读")
    vid = str(channel.get("_vod_id") or "")
    if not vid:
        raise LiveTvError("频道缺少播放标识")

    async def call(fn, *args, timeout: float = 20.0):
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(fn, script, *args, timeout=timeout),
                timeout=timeout + 1.0)
        except asyncio.TimeoutError as exc:
            raise LiveTvError("Python 直播源解析超时") from exc

    flags = []
    for value in (channel.get("_flag"), channel.get("group"), "live",
                  source.get("name"), "default"):
        text = str(value or "").strip()
        if text and text not in flags:
            flags.append(text)
    last_error = ""
    for flag in flags[:4]:
        try:
            result = await call(pyspiders.play, flag, vid)
        except Exception as exc:  # noqa: BLE001
            last_error = str(exc)[:160]
            continue
        if not isinstance(result, dict):
            continue
        url = str(result.get("url") or "").strip()
        if _is_http_url(url):
            return url, clean_headers(
                result.get("header") or result.get("headers"))
        parse = str(result.get("parse", "0") or "0")
        jx = str(result.get("jx", "0") or "0")
        if parse not in ("0", "false", "") or jx not in ("0", "false", ""):
            last_error = (f"规则要求网页解析（parse={parse}, jx={jx}），"
                          "但没有返回直链")
        else:
            last_error = "播放函数没有返回 http(s) 地址"
    try:
        detail = await call(pyspiders.detail, vid)
        row = detail if isinstance(detail, dict) else {}
        froms = str(row.get("vod_play_from") or "").split("$$$")
        urls = str(row.get("vod_play_url") or "").split("$$$")
        for idx, flag in enumerate(froms):
            if not flag:
                continue
            line = urls[idx] if idx < len(urls) else ""
            first = line.split("#")[0]
            episode_id = first.split("$", 1)[1] if "$" in first else first
            if not episode_id:
                continue
            result = await call(pyspiders.play, flag, episode_id)
            if not isinstance(result, dict):
                continue
            url = str(result.get("url") or "").strip()
            if _is_http_url(url):
                return url, clean_headers(
                    result.get("header") or result.get("headers"))
    except Exception as exc:  # noqa: BLE001
        last_error = str(exc)[:160]
    raise LiveTvError("直播源解析播放地址失败" +
                      (f"：{last_error}" if last_error else ""))



if not features.DRPY:
    async def _drpy_source_channels(source: dict) -> list[dict]:
        raise LiveTvError("当前构建不包含 DRPY 直播源支持")

    async def _drpy_play(source: dict,
                         channel: dict) -> tuple[str, dict]:
        raise LiveTvError("当前构建不包含 DRPY 直播源支持")


# ---------------------------------------------------------------- 频道/播放

async def channels_for(source: dict, *, refresh: bool = False) -> list[dict]:
    sid = str(source.get("id") or "")
    if source.get("kind") == "m3u":
        return await _m3u_channels(source, refresh=refresh)
    if source.get("kind") in ("python", "py"):
        is_user_py = source.get("kind") == "py"
        if not is_user_py and not features.PYSPIDER:
            raise LiveTvError("当前构建不包含 Python 直播源支持")
        key = f"{sid}::{source.get('kind')}"
        now = time.monotonic()
        if not refresh:
            cached = _CHANNEL_CACHE.get(key)
            if cached and now - cached[0] < CHANNEL_CACHE_TTL:
                return [dict(r) for r in cached[1]]
        rows = (await _py_source_channels(source) if is_user_py
                else await _python_channels(source))
        _CHANNEL_CACHE[key] = (time.monotonic(), [dict(r) for r in rows])
        return rows
    if source.get("kind") == "drpy":
        if not features.DRPY:
            raise LiveTvError("当前构建不包含 DRPY 直播源支持")
        key = f"{sid}::drpy"
        now = time.monotonic()
        if not refresh:
            cached = _CHANNEL_CACHE.get(key)
            if cached and now - cached[0] < CHANNEL_CACHE_TTL:
                return [dict(r) for r in cached[1]]
        rows = await _drpy_source_channels(source)
        _CHANNEL_CACHE[key] = (time.monotonic(), [dict(r) for r in rows])
        return rows
    raise LiveTvError("未知的直播源类型")


def _public_channel(ch: dict) -> dict:
    return {
        "id": ch["id"], "name": ch["name"],
        "logo": ch.get("logo") or "", "group": ch.get("group") or "未分组",
    }


async def channels_view(source_id: str, *, refresh: bool = False) -> dict:
    source = get_source(source_id)
    if source is None:
        raise LiveTvError("直播源不存在或已删除")
    rows = await channels_for(source, refresh=refresh)
    groups: dict[str, list[dict]] = {}
    for row in rows:
        groups.setdefault(row.get("group") or "未分组", []).append(
            _public_channel(row))
    return {
        "source": _source_public(source),
        "groups": [{"name": name, "channels": items}
                   for name, items in groups.items()],
        "total": len(rows),
    }


def _stream_kind(url: str) -> str:
    path = urlsplit(url).path.lower()
    return "direct" if path.endswith(_VIDEO_SUFFIXES) else "hls"


async def resolve_play(source_id: str, channel_id: str, *,
                       refresh: bool = False) -> dict:
    source = get_source(source_id)
    if source is None:
        raise LiveTvError("直播源不存在或已删除")
    if source.get("kind") == "m3u" and not source.get("enabled", True):
        raise LiveTvError("该 IPTV 直播源已停用，请先启用")
    rows = await channels_for(source, refresh=refresh)
    channel = next((r for r in rows if r.get("id") == str(channel_id)), None)
    if channel is None:
        raise LiveTvError("频道不存在或列表已更新，请刷新频道列表")
    if source.get("kind") == "m3u":
        url = str(channel.get("_url") or "")
        headers = clean_headers(channel.get("_headers"))
    elif source.get("kind") == "py" and not channel.get("_url"):
        url, headers = await _py_play(source, channel)
    elif source.get("kind") == "drpy" and not channel.get("_url"):
        url, headers = await _drpy_play(source, channel)
    elif channel.get("_url"):
        url = str(channel.get("_url") or "")
        headers = clean_headers(channel.get("_headers"))
    else:
        url, headers = await _python_play(source, channel)
    if not _is_http_url(url):
        raise LiveTvError("直播源返回的播放地址不是 http(s) 链接")
    token = _issue_token(url, headers)
    return {
        "url": f"/v/live-tv/stream?t={token}",
        "kind": _stream_kind(url),
        "source": _source_public(source),
        "channel": _public_channel(channel),
    }


# ---------------------------------------------------------------- 令牌与清理

def clean_headers(value: Any) -> dict[str, str]:
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return {}
        try:
            value = json.loads(text)
        except ValueError:
            # 兼容 "Key: Value" 单行头
            key, sep, val = text.partition(":")
            value = {key.strip(): val.strip()} if sep else {}
    if not isinstance(value, dict):
        return {}
    out: dict[str, str] = {}
    for key, val in list(value.items())[:12]:
        name = str(key or "").strip()
        if not _HEADER_NAME_RE.match(name) or \
                name.lower() not in _ALLOWED_HEADERS:
            continue
        text = re.sub(r"[\r\n]+", " ", str(
            val if val is not None else "")).strip()[:2048]
        if not text:
            continue
        out[_HEADER_CANON.get(name.lower(), name)] = text
    return out


def _prune_tokens(now: float) -> None:
    expired = [k for k, v in _TOKENS.items() if v["exp"] <= now]
    for key in expired:
        _TOKENS.pop(key, None)
    while len(_TOKENS) > MAX_TOKENS:
        _TOKENS.pop(next(iter(_TOKENS)), None)


def _issue_token(url: str, headers: dict | None = None) -> str:
    if not _is_http_url(url):
        raise LiveTvError("仅支持 http(s) 直播地址")
    hdrs = clean_headers(headers)
    token = secrets.token_urlsafe(24)
    now = time.time()
    with _TOKENS_LOCK:
        _prune_tokens(now)
        _TOKENS[token] = {"url": url, "headers": hdrs,
                          "exp": now + TOKEN_TTL}
    return token


def _take_token(token: str) -> dict | None:
    token = str(token or "")
    if not token:
        return None
    now = time.time()
    with _TOKENS_LOCK:
        entry = _TOKENS.get(token)
        if not entry:
            return None
        if entry["exp"] <= now:
            _TOKENS.pop(token, None)
            return None
        return {"url": entry["url"], "headers": dict(entry["headers"])}


def clear_tokens() -> None:
    with _TOKENS_LOCK:
        _TOKENS.clear()


# ---------------------------------------------------------------- HLS 代理

def _proxy_ref(base_url: str, ref: str, headers: dict) -> str:
    ref = html.unescape(str(ref or "").strip())
    if not ref or ref.startswith(("data:", "skd:")):
        return ref
    absolute = urljoin(base_url, ref)
    if not _is_http_url(absolute):
        return ref
    return "/v/live-tv/stream?t=" + _issue_token(absolute, headers)


def rewrite_manifest(text: str, base_url: str,
                     headers: dict | None = None) -> str:
    """把 HLS 清单里的子清单/分片/密钥 URI 改成同源令牌地址。"""
    out: list[str] = []
    hdrs = clean_headers(headers)
    for line in str(text or "").splitlines():
        stripped = line.strip()
        if not stripped:
            out.append("")
            continue
        if stripped.startswith("#"):
            if 'URI="' in stripped:
                stripped = _URI_ATTR_RE.sub(
                    lambda m: 'URI="' + _proxy_ref(
                        base_url, m.group(1), hdrs) + '"', stripped)
            out.append(stripped)
            continue
        out.append(_proxy_ref(base_url, stripped, hdrs))
    return "\n".join(out) + "\n"


def _is_manifest_hint(url: str, resp: httpx.Response) -> bool:
    path = urlsplit(url).path.lower()
    if path.endswith((".m3u8", ".m3u")):
        return True
    ctype = (resp.headers.get("content-type") or "").lower()
    return "mpegurl" in ctype or "m3u8" in url.lower()


def _copy_response_headers(resp: httpx.Response) -> dict[str, str]:
    out = {
        "Access-Control-Allow-Origin": "*",
        "Cache-Control": "no-store",
        "Access-Control-Expose-Headers":
            "Content-Length, Content-Range, Accept-Ranges",
    }
    for name in ("Content-Type", "Content-Length", "Content-Range",
                 "Accept-Ranges", "Last-Modified", "ETag"):
        value = resp.headers.get(name)
        if value:
            out[name] = value
    if (resp.headers.get("content-encoding") or "").strip():
        out.pop("Content-Length", None)
        out.pop("Content-Range", None)
    return out


async def stream_response(token: str, *, range_header: str = "",
                          head: bool = False):
    """返回 HLS/媒体流响应；令牌无效时返回 403 文本。"""
    entry = _take_token(token)
    if entry is None:
        return _text_response("直播播放凭证无效或已过期，请重新选择频道", 403)
    url = entry["url"]
    headers = {"User-Agent": DEFAULT_UA}
    headers.update(entry["headers"])
    if range_header:
        headers["Range"] = range_header
    timeout = httpx.Timeout(connect=10.0, read=30.0, write=10.0, pool=5.0)
    client = netutil.async_client(
        timeout=timeout, follow_redirects=True, verify=netutil.tls_verify())
    try:
        resp = await client.send(client.build_request("GET", url,
                                                      headers=headers),
                                 stream=True)
    except Exception as exc:  # noqa: BLE001
        await client.aclose()
        _log.info("live stream connect failed host=%s err=%s",
                  urlsplit(url).hostname, type(exc).__name__)
        return _text_response(f"直播源连接失败：{type(exc).__name__}", 502)

    try:
        if resp.status_code >= 400:
            status = resp.status_code
            await resp.aclose()
            await client.aclose()
            return _text_response(f"直播源返回 HTTP {status}", 502)
        if _is_manifest_hint(url, resp):
            chunks = []
            size = 0
            async for chunk in resp.aiter_bytes():
                size += len(chunk)
                if size > MAX_MANIFEST_BYTES:
                    await resp.aclose()
                    await client.aclose()
                    return _text_response("直播清单过大", 502)
                chunks.append(chunk)
            body = b"".join(chunks)
            base_url = str(resp.url)
            await resp.aclose()
            await client.aclose()
            text = body.decode(resp.encoding or "utf-8", errors="replace")
            if "#EXTM3U" not in text:
                if head:
                    return _text_response(
                        "", 200,
                        media_type="application/vnd.apple.mpegurl")
                return _text_response(
                    "直播源返回的不是 HLS 清单（可能是网页或错误页）", 502)
            rewritten = rewrite_manifest(text, base_url, entry["headers"])
            if head:
                return _text_response(
                    "", 200, media_type="application/vnd.apple.mpegurl")
            return _text_response(rewritten, 200,
                                  media_type="application/vnd.apple.mpegurl")
        out_headers = _copy_response_headers(resp)
        if head:
            status = resp.status_code
            await resp.aclose()
            await client.aclose()
            return _text_response("", status, headers=out_headers)

        async def body_iter():
            try:
                async for chunk in resp.aiter_bytes():
                    if chunk:
                        yield chunk
            finally:
                try:
                    await resp.aclose()
                finally:
                    await client.aclose()

        from starlette.responses import StreamingResponse

        return StreamingResponse(
            body_iter(), status_code=resp.status_code, headers=out_headers)
    except Exception as exc:  # noqa: BLE001
        try:
            await resp.aclose()
        except Exception:  # noqa: BLE001
            pass
        try:
            await client.aclose()
        except Exception:  # noqa: BLE001
            pass
        _log.info("live stream failed host=%s err=%s",
                  urlsplit(url).hostname, type(exc).__name__)
        return _text_response("直播代理读取失败", 502)


def _text_response(body: str, status: int = 200, *,
                   media_type: str = "text/plain; charset=utf-8",
                   headers: dict | None = None):
    # 延迟导入，避免模块被测试单独导入时引入 Starlette 之外的重依赖。
    from starlette.responses import Response

    hdrs = {"Access-Control-Allow-Origin": "*", "Cache-Control": "no-store"}
    if headers:
        hdrs.update(headers)
    if body and media_type.startswith("text/plain") and "Content-Type" not in hdrs:
        hdrs["Content-Type"] = media_type
    elif media_type.startswith("application/vnd.apple.mpegurl"):
        hdrs["Content-Type"] = media_type
    return Response(body, status_code=status, headers=hdrs)
