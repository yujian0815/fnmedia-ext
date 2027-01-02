#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""HLS 清单改写与受限媒体代理。

为什么要改写：上游清单里的密钥、初始化段、分片都是带签名（auth_key）的绝对地址，
且密钥/分片与清单不在同一域。直接把上游地址交给播放器会有三个问题：

1. 签名 URL 暴露给客户端，可被转贴、可被客户端记录；
2. 客户端在无代理/无 UA 的情况下可能取不到（防盗链）；
3. 跨源地址无法校验，代理层会退化成任意 URL 转发器。

因此由本引擎取一次清单，把每个 URI 换成 /s/<site>/seg/<random token>，
token 只存在于进程内的 LRU 表里，同时绑定：站点、目标 URL、目标源站、资源类型、
回源请求头、以及该站点的媒体源策略。客户端永远看不到真实 URL。
"""
from __future__ import annotations

import contextlib
import http.client
import json
import mimetypes
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import socket
import ssl
from collections import OrderedDict

from .errors import DriverError
from .urlutil import ascii_url

_URI_ATTR = re.compile(r'URI="([^"]+)"')
_CONTENT_RANGE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$", re.I)

# 清单内资源类型 -> 回源与响应时的语义
KIND_PLAYLIST = "playlist"
KIND_KEY = "key"
KIND_INIT = "init"
KIND_SEGMENT = "segment"


def header_of(headers, name: str, default: str = "") -> str:
    for key, value in (headers or {}).items():
        if str(key).lower() == name.lower():
            return str(value)
    return default


def looks_html(body: bytes) -> bool:
    prefix = body[:512].lstrip().lower()
    return prefix.startswith((b"<!doctype html", b"<html", b"<head", b"<body"))


def looks_json(body: bytes) -> bool:
    """只把完整 UTF-8 JSON 对象/数组当错误体，避免误伤二进制密钥。"""
    try:
        text = body.decode("utf-8-sig")
    except UnicodeDecodeError:
        return False
    if not text.lstrip().startswith(("{", "[")):
        return False
    try:
        json.loads(text)
    except (TypeError, ValueError):
        return False
    return True


def playlist_text(body: bytes) -> str:
    if looks_html(body):
        raise DriverError("上游以成功状态返回 HTML，已拒绝作为 HLS 清单")
    try:
        text = body.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise DriverError("HLS 清单不是有效 UTF-8") from exc
    lines = text.splitlines()
    if not lines or lines[0] != "#EXTM3U":
        raise DriverError("上游返回的不是有效 HLS 清单")
    return text


def parse_origin(url: str) -> tuple[str, str, int]:
    """(scheme, host, port)；拒绝内嵌凭据，避免把账号密码带进代理表。"""
    try:
        parsed = urllib.parse.urlsplit(url)
        port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    except ValueError as exc:
        raise DriverError("媒体地址端口无效") from exc
    if (parsed.scheme.lower() not in ("http", "https") or not parsed.hostname
            or parsed.username is not None or parsed.password is not None):
        raise DriverError("媒体代理仅允许无内嵌凭据的 HTTP(S) 地址")
    return parsed.scheme.lower(), parsed.hostname.lower(), port


def host_in_suffixes(host: str, suffixes: tuple[str, ...]) -> bool:
    """按 DNS 标签边界匹配，避免 evil-qnlycc.cn 冒用 qnlycc.cn。"""
    host = (host or "").lower().rstrip(".")
    if not host or not suffixes:
        return False
    return any(host == suffix or host.endswith("." + suffix) for suffix in suffixes)


def site_policy(site) -> tuple[bool, tuple[str, ...]]:
    """站点允许的媒体源。跨 CDN 必须显式声明；未声明即严格同源。"""
    conf = getattr(site, "conf", None) or {}
    cross = conf.get("media_cross_origin")
    if cross is None:
        cross = getattr(site, "media_cross_origin", False)
    suffixes = conf.get("media_origin_suffixes")
    if suffixes is None:
        suffixes = getattr(site, "media_origin_suffixes", ())
    clean: list[str] = []
    for item in suffixes if isinstance(suffixes, (list, tuple)) else ():
        text = str(item).strip().lower().lstrip(".")
        # 只接受真实域名后缀，拒绝 TLD/路径/端口形式，防止白名单退化成开放代理。
        if text and "." in text and "/" not in text and ":" not in text and " " not in text:
            clean.append(text)
    return bool(cross), tuple(clean)


def resolve_target(uri: str, base_url: str, origin: tuple[str, str, int],
                   policy: tuple[bool, tuple[str, ...]] | None = None) -> str:
    """解析清单内资源；跨源仅在站点声明的媒体域族内允许。"""
    if not uri or "\x00" in uri:
        raise DriverError("HLS 清单包含空资源地址")
    target = urllib.parse.urljoin(base_url, uri)
    target_origin = parse_origin(target)
    if target_origin == origin:
        return target
    cross, suffixes = policy or (False, ())
    if cross and host_in_suffixes(target_origin[1], suffixes):
        return target
    raise DriverError("HLS 资源不在允许的媒体源内，已拒绝代理（%s）" % target_origin[1])


def target_allowed(target: tuple[str, str, int], origin: tuple[str, str, int],
                   policy: tuple[bool, tuple[str, ...]] | None) -> bool:
    if target == origin:
        return True
    cross, suffixes = policy or (False, ())
    return bool(cross) and host_in_suffixes(target[1], suffixes)


def resource_kind(uri: str, default: str = KIND_SEGMENT) -> str:
    path = urllib.parse.urlsplit(uri).path.lower()
    return KIND_PLAYLIST if path.endswith(".m3u8") else default


_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _clone_request(req: urllib.request.Request, url: str | None = None) -> urllib.request.Request:
    """复制一份请求再发。

    urllib 在代理连接失败后会把 req.host 改写成代理地址（实测 open_url 里
    代理失败后复用同一个 Request 做直连，仍然连接到已失效的代理端口，
    直接 ConnectionRefused）；所以每次尝试都必须用全新的 Request。
    """
    fresh = urllib.request.Request(
        ascii_url(url or req.full_url), data=req.data,
        headers=dict(req.header_items()), method=req.get_method())
    for key, value in (getattr(req, "unredirected_hdrs", None) or {}).items():
        fresh.add_unredirected_header(key, value)
    return fresh


def open_url(req: urllib.request.Request, timeout: float):
    """发请求：先走环境代理（HTTP_PROXY 等），代理失败换直连，整体再重试一轮。

    媒体 CDN 常常「直连可用、走代理反而 TLS 握手失败」（反之亦有），
    边缘节点也会偶发掐断握手，所以不把代理写死，并且给 TLS 抖动两次机会。
    最后一招：https 的 TLS 始终握手失败时，用同 URL 的 http 再试（媒体内容不是凭据）。
    """
    def _attempt(target, use_proxy: bool):
        fresh = _clone_request(target)
        if use_proxy:
            return urllib.request.urlopen(fresh, timeout=timeout)
        return _DIRECT_OPENER.open(fresh, timeout=timeout)

    if quick_on():
        return open_url_quick(req, timeout)

    last = None
    for _round in range(2):
        for use_proxy in (True, False):
            try:
                return _attempt(req, use_proxy)
            except urllib.error.HTTPError as exc:
                # 代理自己出错时也会回 403/5xx（规则拒绝、认证失败、上游被打死）；
                # 媒体 CDN 常常「直连可用、走代理被拒」，所以这些码都不当最终结论。
                if use_proxy and exc.code in (403, 407):
                    last = exc
                    exc.close()
                    continue
                if exc.code < 500:
                    raise
                last = exc
                exc.close()
            except Exception as exc:  # noqa: BLE001
                last = exc
        time.sleep(0.15)

    if req.full_url.startswith("https://"):
        downgraded = urllib.request.Request(
            req.full_url.replace("https://", "http://", 1),
            headers=dict(req.header_items()), method=req.get_method())
        for use_proxy in (True, False):
            try:
                return _attempt(downgraded, use_proxy)
            except urllib.error.HTTPError as exc:
                if use_proxy and exc.code in (403, 407):
                    last = exc
                    exc.close()
                    continue
                if exc.code < 500:
                    raise
                last = exc
                exc.close()
            except Exception as exc:  # noqa: BLE001
                last = exc
    raise last


_QUICK_TL = threading.local()


@contextlib.contextmanager
def quick_mode(on: bool = True):
    """探测期临时切到轻量抓取（同线程生效）。

    open_url 为媒体可用性会做「两轮代理/直连 + https 降级」，最坏 6 次、每次等满
    timeout；批量验证失效接口时单个请求就能烧掉 90s，把「接一个站」拖到几分钟。
    """
    old = getattr(_QUICK_TL, "on", False)
    _QUICK_TL.on = bool(on)
    try:
        yield
    finally:
        _QUICK_TL.on = old


def quick_on() -> bool:
    return bool(getattr(_QUICK_TL, "on", False))


def open_url_quick(req: urllib.request.Request, timeout: float):
    """探测用的轻量请求：代理一次、直连一次就收手。

    open_url 为了媒体可用性会做「两轮代理/直连 + https 降级」，最坏 6 次、每次
    都要等满 timeout；批量验证失效接口时（首页里 12 个候选全是死域名）单个请求
    就能烧掉 90s，把「接一个站」拖到 3 分钟以上。探测只关心「通/不通」。
    """
    last = None
    for use_proxy in (True, False):
        fresh = _clone_request(req)
        try:
            if use_proxy:
                return urllib.request.urlopen(fresh, timeout=timeout)
            return _DIRECT_OPENER.open(fresh, timeout=timeout)
        except urllib.error.HTTPError as exc:
            if use_proxy and exc.code in (403, 407):
                # 代理自己回 403/407（规则拒绝/上游被掐）不代表站点不可用：直连再试一次。
                # 探测期也不许把这种「代理出口被拒」当成站点结论（k9dm 这类站直连 200）。
                last = exc
                exc.close()
                continue
            if exc.code < 500:
                raise
            last = exc
            exc.close()
        except Exception as exc:  # noqa: BLE001
            last = exc
    raise last


def _http_error_body(exc: urllib.error.HTTPError) -> bytes:
    """读错误响应体：被代理/边缘节点掐断时只用已读到的部分，不抛异常。"""
    try:
        return exc.read()
    except http.client.IncompleteRead as partial:
        return partial.partial or b""
    except Exception:  # noqa: BLE001
        return b""


def fetch_direct(url: str, *, headers: dict | None = None, timeout: float = 10.0) -> dict:
    """绕过环境代理直连一次。

    Cloudflare 一类站点会直接拒绝机房/代理出口（返回 520），但直连正常；
    探测首页与网页驱动抓页时用它做兜底，不改任何播放路径。
    """
    req = urllib.request.Request(ascii_url(url),
                                 headers={"User-Agent": "Mozilla/5.0", **(headers or {})})
    try:
        with _DIRECT_OPENER.open(req, timeout=timeout) as response:
            return {"body": response.read(), "status": int(response.status),
                    "headers": dict(response.headers.items()), "url": response.geturl(),
                    "route": "direct"}
    except urllib.error.HTTPError as exc:
        return {"body": _http_error_body(exc), "status": int(exc.code),
                "headers": dict(exc.headers.items()) if exc.headers else {},
                "url": exc.geturl(), "route": "direct"}
    except Exception as exc:  # noqa: BLE001
        return {"body": b"", "status": 0, "headers": {}, "url": url,
                "route": "direct", "error": type(exc).__name__}


def fetch_resource(url: str, *, headers: dict | None = None, timeout: float = 30.0) -> dict:
    req = urllib.request.Request(ascii_url(url),
                                 headers={"User-Agent": "Mozilla/5.0", **(headers or {})})
    quick = quick_on()
    try:
        for attempt in range(1 if quick else 2):
            try:
                with open_url(req, timeout) as response:
                    try:
                        body = response.read()
                    except http.client.IncompleteRead as exc:
                        # 上游 Content-Length 比实际 body 长（边缘节点掐断）：
                        # 页面/清单读到的部分通常够解析，先收下；媒体分片不冒这个险。
                        body = exc.partial or b""
                        ctype = (response.headers.get("Content-Type") or "").lower()
                        texty = (not ctype or "text" in ctype or "mpegurl" in ctype
                                 or "json" in ctype or "xml" in ctype)
                        if len(body) > 512 and texty:
                            return {"body": body, "status": int(response.status),
                                    "headers": dict(response.headers.items()),
                                    "url": response.geturl()}
                        if attempt:
                            raise
                        time.sleep(0.2)
                        continue
                    return {"body": body, "status": int(response.status),
                            "headers": dict(response.headers.items()),
                            "url": response.geturl()}
            except http.client.IncompleteRead:
                if attempt:
                    raise
                time.sleep(0.2)
            except Exception:
                raise
    except urllib.error.HTTPError as exc:
        return {"body": _http_error_body(exc), "status": int(exc.code),
                "headers": dict(exc.headers.items()) if exc.headers else {},
                "url": exc.geturl()}
    except Exception as exc:
        # 不把带签名参数的上游 URL 回显给客户端。
        raise DriverError(f"媒体上游请求失败：{type(exc).__name__}") from exc


def fetch_any(url: str, *, method: str = "GET", headers: dict | None = None,
              body: bytes | str | None = None, timeout: float = 15.0,
              allow_redirect: bool = True) -> dict:
    """带方法与请求体的通用抓取（lua 爬虫的 req()/fetch() 用）。

    只服务于爬虫侧的 HTTP 调用，和播放路径无关：仍然复用 open_url 的
    「代理 / 直连 / 重试」策略，不额外引入缓存或全局连接。
    """
    data = body.encode("utf-8") if isinstance(body, str) else body
    req = urllib.request.Request(
        ascii_url(url), data=data, method=method.upper(),
        headers={"User-Agent": "Mozilla/5.0", **(headers or {})})
    try:
        with open_url(req, timeout) as response:
            try:
                payload = response.read()
            except http.client.IncompleteRead as exc:
                payload = exc.partial or b""
            return {"body": payload, "status": int(response.status),
                    "headers": dict(response.headers.items()),
                    "url": response.geturl(), "route": "auto"}
    except urllib.error.HTTPError as exc:
        return {"body": _http_error_body(exc), "status": int(exc.code),
                "headers": dict(exc.headers.items()) if exc.headers else {},
                "url": exc.geturl(), "route": "auto"}
    except Exception as exc:  # noqa: BLE001
        raise DriverError(f"爬虫请求失败：{type(exc).__name__}") from exc


def validate_response(response: dict, kind: str = "") -> None:
    status = response["status"]
    body = response["body"]
    if status not in (200, 206):
        raise DriverError(f"媒体上游返回 HTTP {status}")
    content_type = header_of(response["headers"], "Content-Type")
    mime = content_type.split(";", 1)[0].strip().lower()
    subtype = mime.partition("/")[2]
    if looks_html(body) or "text/html" in content_type.lower():
        raise DriverError("媒体上游返回 HTML，已拒绝")
    if subtype in ("json", "x-json") or subtype.endswith("+json") or looks_json(body):
        raise DriverError("媒体上游返回 JSON，已拒绝")
    if kind == KIND_PLAYLIST:
        playlist_text(body)
    if status == 206:
        if not _CONTENT_RANGE.match(header_of(response["headers"], "Content-Range")):
            raise DriverError("媒体上游 206 缺少有效 Content-Range")


def media_type(url: str, kind: str, upstream_type: str = "") -> str:
    if kind == KIND_PLAYLIST:
        return "application/vnd.apple.mpegurl"
    if kind == KIND_KEY:
        return "application/octet-stream"
    if kind == KIND_INIT:
        return "video/mp4"
    ext = os.path.splitext(urllib.parse.urlsplit(url).path.lower())[1]
    known = {".m4s": "video/mp4", ".mp4": "video/mp4", ".ts": "video/mp2t",
             ".m2ts": "video/mp2t", ".aac": "audio/aac", ".mp3": "audio/mpeg",
             ".vtt": "text/vtt", ".webvtt": "text/vtt"}
    if ext in known:
        return known[ext]
    guessed = mimetypes.guess_type(urllib.parse.urlsplit(url).path)[0]
    if guessed:
        return guessed
    clean = upstream_type.split(";", 1)[0].strip().lower()
    return clean if clean and clean != "text/html" else "application/octet-stream"


class MediaProxy:
    """清单改写 + 受限回源。token 表随进程生命周期，重启即失效（客户端重新取清单）。"""

    def __init__(self, ttl: float = 3600.0, limit: int = 8192):
        self.ttl = ttl
        self.limit = limit
        self._targets: "OrderedDict[str, dict]" = OrderedDict()
        self._lock = threading.Lock()

    # ---- token 表 ----
    def register(self, site_id: str, target: str, origin: tuple[str, str, int],
                 kind: str, headers: dict | None = None,
                 policy: tuple[bool, tuple[str, ...]] | None = None) -> str:
        now = time.time()
        token = secrets.token_urlsafe(18)
        with self._lock:
            expired = [key for key, item in self._targets.items() if item["expires"] <= now]
            for key in expired:
                self._targets.pop(key, None)
            while len(self._targets) >= self.limit:
                self._targets.popitem(last=False)
            self._targets[token] = {
                "site_id": site_id, "url": target, "origin": origin, "kind": kind,
                "headers": dict(headers or {}), "expires": now + self.ttl,
                # 签发时的媒体源策略：后续 /seg 与嵌套清单沿用，不随配置漂移。
                "policy": tuple(policy or (False, ())),
            }
        return token

    def lookup(self, token: str) -> dict | None:
        with self._lock:
            item = self._targets.get(token)
            if not item:
                return None
            self._targets.move_to_end(token)
            item = dict(item)
        if item["expires"] <= time.time():
            return None
        return item

    def token_count(self) -> int:
        with self._lock:
            return len(self._targets)

    # ---- 改写 ----
    def rewrite(self, body: bytes, base_url: str, public_base: str, site_id: str,
                origin: tuple[str, str, int] | None = None,
                request_headers: dict | None = None,
                policy: tuple[bool, tuple[str, ...]] | None = None) -> bytes:
        """把 variant/key/init/分片全部改写成 <public_base>/s/<site>/seg/<token>。"""
        text = playlist_text(body)
        origin = origin or parse_origin(base_url)

        def proxy_url(uri: str, kind: str) -> str:
            target = resolve_target(uri, base_url, origin, policy)
            token = self.register(site_id, target, parse_origin(target), kind,
                                  request_headers, policy)
            return f"{public_base}/s/{site_id}/seg/{token}"

        output = []
        for raw_line in text.splitlines(keepends=True):
            ending = "\r\n" if raw_line.endswith("\r\n") else (
                "\n" if raw_line.endswith("\n") else "")
            line = raw_line[:-len(ending)] if ending else raw_line
            stripped = line.strip()
            if not stripped:
                output.append(raw_line)
                continue
            if stripped.startswith("#"):
                upper = stripped.upper()
                if "URI=" in upper:
                    def replace(match):
                        kind = (KIND_INIT if upper.startswith("#EXT-X-MAP:")
                                else KIND_KEY if upper.startswith(("#EXT-X-KEY:", "#EXT-X-SESSION-KEY:"))
                                else resource_kind(match.group(1)))
                        return f'URI="{proxy_url(match.group(1), kind)}"'
                    line = _URI_ATTR.sub(replace, line)
            else:
                leading = line[:len(line) - len(line.lstrip())]
                trailing = line[len(line.rstrip()):]
                line = leading + proxy_url(stripped, resource_kind(stripped)) + trailing
            output.append(line + ending)
        return "".join(output).encode("utf-8")
