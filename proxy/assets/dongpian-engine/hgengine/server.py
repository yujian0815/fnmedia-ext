#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""懂片帝内置解析引擎 HTTP 门面。

端点：
  GET /                              健康检查 + 站点清单
  GET /sites                         站点清单
  GET /subscription.json             TVBox / 影视 订阅
  GET /img/<site>?u=<url>            海报（按站点配置 AES-CBC 解密）
  GET /s/<site>/provide/vod/at/json  苹果CMS type=1（列表/搜索/详情/分类）
  GET /s/<site>/ai?q=<prompt>        AI 找片（站点支持 ai_search 时；回环或管理员令牌）
  GET /s/<site>/auth/status          懂片帝等站点账号/额度状态
  POST /s/<site>/auth/login          账号密码登录（只保存会话 cookie）
  POST /s/<site>/auth/cookie         导入官方会话 cookie
  POST /s/<site>/auth/logout         退出账号（回到访客）
  GET /s/<site>/play/<id>/<ep>.m3u8  HLS 清单（URI 全部改写为 /seg/<token>）
  GET /s/<site>/seg/<token>          受限回源（key / init / 分片 / 嵌套清单，支持 Range）
  GET /parse        ?site=&id=&ep=   302 到真实流
  GET /parse.m3u8   ?site=&id=&ep=  直出改写后的清单
"""
from __future__ import annotations

import hmac
import json
import os
import re
import threading
import time
import urllib.parse
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import __version__
from .config import SiteRegistry
from .drivers import available as available_drivers
from .errors import DriverError
from .hls import (KIND_PLAYLIST, MediaProxy, fetch_direct, fetch_resource, header_of,
                  media_type, parse_origin, playlist_text, site_policy,
                  target_allowed, validate_response)
from .protocol import http_get_bytes
from .urlutil import ascii_url

DOLLAR = "$"  # 苹果CMS 的 集名$地址 分隔符，单独成常量以免字符串拼接歧义


def _authorized(handler, qs: dict) -> bool:
    """本机回环直连免令牌；外部访问必须带 HGE_ADMIN_TOKEN。"""
    try:
        ip = (getattr(handler, "client_address", None) or ("",))[0]
    except Exception:  # noqa: BLE001
        return False
    if ip in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
        return True
    token = os.environ.get("HGE_ADMIN_TOKEN", "").strip()
    if not token:
        return False
    headers = getattr(handler, "headers", {}) or {}
    given = (headers.get("X-HGE-Token") or (qs.get("token") or [""])[0] or "").strip()
    return hmac.compare_digest(given, token)



def media_fetch(site, url: str, *, headers: dict | None = None,
                timeout: float = 30.0) -> dict:
    """取站点媒体：站点声明 media_direct 时先直连，失败再回落到常规代理链路。"""
    conf = getattr(site, "conf", None) or {}
    if conf.get("media_direct"):
        result = fetch_direct(url, headers=headers, timeout=timeout)
        if int(result.get("status") or 0) > 0:
            return result
    return fetch_resource(url, headers=headers, timeout=timeout)

# 上游海报若是短期签名地址，把它写进 CMS 会被
# 调用方缓存到过期。站点声明 poster_by_id 时改发 /poster/<site>/<id>，由这里在
# 请求时重新解签。
_POSTER_TTL = 1800.0
_POSTER_LIMIT = 4096
_POSTER_LOCK = threading.Lock()
_POSTER_URLS: "OrderedDict[str, tuple[float, str]]" = OrderedDict()

DEFAULT_BASE = "http://127.0.0.1:18831"


def base_url(handler, fallback: str = DEFAULT_BASE) -> str:
    """按请求 Host 生成对外地址；HGE_PUBLIC_BASE 可强制覆盖（反代/域名场景）。"""
    configured = os.environ.get("HGE_PUBLIC_BASE", "").strip()
    if configured:
        return configured.rstrip("/")
    headers = getattr(handler, "headers", {}) or {}
    host = (headers.get("X-Forwarded-Host") or headers.get("Host") or "").split(",")[0].strip()
    if not host:
        return fallback.rstrip("/")
    scheme = (headers.get("X-Forwarded-Proto") or "http").split(",")[0].strip()
    if scheme not in ("http", "https"):
        scheme = "http"
    return f"{scheme}://{host}"


def ascii_location(url: str) -> str:
    """Location 头只能是 latin-1：非 ASCII 一律百分号转义（详见 urlutil.ascii_url）。"""
    return ascii_url(url)


def poster_url(site, site_id: str, url: str, base: str, vid: str = "") -> str:
    if getattr(site, "poster_by_id", False) and vid:
        return f"{base}/poster/{site_id}/{urllib.parse.quote(str(vid), safe='')}"
    if not url:
        return ""
    if getattr(site, "poster_needs_proxy", True):
        return f"{base}/img/{site_id}?u={urllib.parse.quote(url, safe='')}"
    return url


def poster_target(site, site_id: str, vid: str, refresh: bool = False) -> str:
    """按影片 id 取当前有效的海报地址（短 TTL 内存缓存）。"""
    key = f"{site_id}|{vid}"
    if not refresh:
        with _POSTER_LOCK:
            hit = _POSTER_URLS.get(key)
            if hit and hit[0] > time.time():
                return hit[1]
    detail = site.detail(str(vid))
    url = getattr(detail, "poster", "") or ""
    if not url:
        raise DriverError("该影片没有可用海报")
    with _POSTER_LOCK:
        _POSTER_URLS[key] = (time.time() + _POSTER_TTL, url)
        _POSTER_URLS.move_to_end(key)
        while len(_POSTER_URLS) > _POSTER_LIMIT:
            _POSTER_URLS.popitem(last=False)
    return url


def card_episode_count(card) -> int:
    """列表卡的总集数；缺省按单集。多集必须在此展开，否则播放器会把剧当电影。"""
    extra = getattr(card, "extra", None) or {}
    for key in ("total_episodes", "episode_count"):
        try:
            n = int(extra.get(key) or 0)
        except (TypeError, ValueError):
            continue
        if n > 0:
            return min(n, 1000)
    return 1


def _multi_season_cms(site, site_id: str, base: str, seasons) -> tuple[str, str]:
    """多季卡片：每季一条 CMS 线路，播放 URL 以该季 variant id 为段首。"""
    if not isinstance(seasons, list):
        return "", ""
    froms, groups = [], []
    suffix = getattr(site, "stream_suffix", ".m3u8")
    for season in seasons:
        if not isinstance(season, dict):
            continue
        vid = str(season.get("variant_id") or "").strip()
        try:
            count = int(season.get("count") or 0)
        except (TypeError, ValueError):
            count = 0
        label = str(season.get("label") or "").strip()
        if not vid or count <= 0:
            continue
        q = urllib.parse.quote(vid, safe="")
        froms.append(f"{site.name}｜{label or vid}")
        groups.append("#".join(
            f"第{ep}集{DOLLAR}{base}/s/{site_id}/play/{q}/{ep}{suffix}"
            for ep in range(1, min(count, 1000) + 1)))
    if len(froms) <= 1:
        return "", ""
    return "$$$".join(froms), "$$$".join(groups)


def _official_cms_lines(site, site_id: str, base: str, variant: str,
                        count: int, official, season_label: str = ""):
    """把官方 line_options 展开成 CMS 多线路（每线路 URL 带 dp_line=provider_id）。"""
    if not isinstance(official, list) or not official:
        return [], []
    froms, groups = [], []
    suffix = getattr(site, "stream_suffix", ".m3u8")
    qid = urllib.parse.quote(str(variant or ""), safe="")
    for item in official:
        if not isinstance(item, dict):
            continue
        pid = str(item.get("provider_id") or "").strip()
        label = str(item.get("label") or pid).strip()
        group = str(item.get("group") or "ordinary").strip()
        if not pid or not qid or count <= 0:
            continue
        name = site.name
        if season_label:
            name += "｜" + season_label
        name += "｜" + ("官方线路" if group == "official" else "普通线路") + "｜" + label
        dp = urllib.parse.quote(pid, safe="")
        froms.append(name[:96])
        groups.append("#".join(
            f"第{ep}集{DOLLAR}{base}/s/{site_id}/play/{qid}/{ep}{suffix}?dp_line={dp}"
            for ep in range(1, min(int(count), 1000) + 1)))
    return froms, groups


def card_to_cms(site, site_id: str, card, base: str) -> dict:
    vid = card.id
    out = {
        "vod_id": vid,
        "vod_name": card.title,
        "vod_pic": poster_url(site, site_id, card.poster, base, vid),
        "vod_remarks": card.remarks,
        "vod_score": card.score,
        "vod_year": "",
        "vod_area": "",
        "type_name": card.type_name,
        "vod_content": card.intro,
    }
    if vid:
        extra = getattr(card, "extra", None) or {}
        official = extra.get("official_lines")
        seasons = extra.get("seasons")
        if isinstance(official, list) and len(official) > 1:
            froms, groups = [], []
            if isinstance(seasons, list) and len(seasons) > 1:
                for season in seasons:
                    if not isinstance(season, dict):
                        continue
                    sf, sg = _official_cms_lines(
                        site, site_id, base, season.get("variant_id") or "",
                        int(season.get("count") or 0), official,
                        str(season.get("label") or ""))
                    froms.extend(sf); groups.extend(sg)
            else:
                froms, groups = _official_cms_lines(
                    site, site_id, base, vid, card_episode_count(card), official)
            if froms:
                out["vod_play_from"] = "$$$".join(froms)
                out["vod_play_url"] = "$$$".join(groups)
                return out
        froms, groups = _multi_season_cms(site, site_id, base, seasons)
        if froms:
            out["vod_play_from"] = froms
            out["vod_play_url"] = groups
            return out
        out["vod_play_from"] = site.name
        suffix = getattr(site, "stream_suffix", ".m3u8")
        qid = urllib.parse.quote(str(vid), safe="")
        out["vod_play_url"] = "#".join(
            f"第{ep}集{DOLLAR}{base}/s/{site_id}/play/{qid}/{ep}{suffix}"
            for ep in range(1, card_episode_count(card) + 1))
    return out


def detail_to_cms(site, site_id: str, det, base: str) -> dict:
    suffix = getattr(site, "stream_suffix", ".m3u8")
    out = {
        "vod_id": det.id,
        "vod_name": det.title,
        "vod_pic": poster_url(site, site_id, det.poster, base, det.id),
        "type_name": det.type_name,
        "vod_year": det.year,
        "vod_content": det.intro,
        "vod_score": det.score,
        "vod_actor": det.actor,
        "vod_remarks": det.remarks,
    }
    seasons = (getattr(det, "extra", None) or {}).get("seasons")
    froms, groups = _multi_season_cms(site, site_id, base, seasons)
    if froms:
        out["vod_play_from"] = froms
        out["vod_play_url"] = groups
        return out
    names = [ep.title for ep in det.episodes]
    # 影片 id 可能是「栏目/单词」或整段播放页地址，必须编码成单段路径，
    # 否则 /play/<id>/<ref>.m3u8 会被路由按斜杠拆开，选集地址取不到。
    qid = urllib.parse.quote(str(det.id), safe="")
    urls = [f"{base}/s/{site_id}/play/{qid}/"
            f"{urllib.parse.quote(ep.play_ref, safe='')}{suffix}"
            for ep in det.episodes]
    out["vod_play_from"] = site.name
    out["vod_play_url"] = "#".join(f"{n}{DOLLAR}{u}" for n, u in zip(names, urls))
    return out


def page_to_cms(site, site_id: str, page, base: str) -> dict:
    return {
        "page": page.page,
        "pagecount": page.pagecount,
        "limit": str(page.limit),
        "total": page.total,
        "list": [card_to_cms(site, site_id, c, base) for c in page.items],
    }


class App:
    """注册表 + 媒体代理，便于测试注入与多实例。"""

    def __init__(self, registry: SiteRegistry | None = None,
                 proxy: MediaProxy | None = None):
        self.registry = registry or SiteRegistry()
        self.proxy = proxy or MediaProxy()

    def sites(self) -> list[dict]:
        return self.registry.list_sites()


class Handler(BaseHTTPRequestHandler):
    server_version = "HongguoEngine/" + __version__
    app: App = None  # 由 build_server() 注入

    def log_message(self, fmt, *args):
        pass

    # ---- 响应 ----
    def _write(self, body: bytes):
        """客户端提前断开时不要抛 BrokenPipe 到日志。"""
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, obj: dict, status: int = 200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self._write(body)

    def _bytes(self, body: bytes, ctype: str, status: int = 200,
               extra: dict | None = None, cache: str = "public, max-age=86400"):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.send_header("Cache-Control", cache)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self._write(body)

    def _send_upstream(self, response: dict, body: bytes | None = None,
                       content_type: str | None = None):
        payload = response["body"] if body is None else body
        headers = response["headers"]
        self.send_response(response["status"])
        self.send_header("Content-Type", content_type or header_of(
            headers, "Content-Type", "application/octet-stream"))
        self.send_header("Content-Length", str(len(payload)))
        for key in ("Content-Range", "Accept-Ranges"):
            value = header_of(headers, key)
            if value:
                self.send_header(key, value)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self._write(payload)

    # ---- 路由 ----
    def do_GET(self):
        media_request = False
        try:
            parsed = urllib.parse.urlparse(self.path)
            path, qs = parsed.path, urllib.parse.parse_qs(parsed.query)
            media_request = bool(re.match(r"^/s/[A-Za-z0-9_\-]+/(?:play/|seg/)", path)
                                 or path in ("/parse", "/parse.m3u8"))

            if path in ("/", "/health"):
                return self._json({"ok": True, "engine": "hongguo-engine",
                                   "version": __version__,
                                   "sites": self.app.sites(),
                                   "protocols": available_drivers(),
                                   "proxy_tokens": self.app.proxy.token_count()})
            if path == "/sites":
                return self._json({"sites": self.app.sites()})

            if path.startswith(("/admin/", "/export/")):
                return self._json({"error": "not found"}, 404)
            if path in ("/subscription.json", "/tvbox.json"):
                base = base_url(self)
                return self._json({
                    "spider": "", "sites": [
                        {"key": "hge_" + s["id"], "name": s["name"], "type": 1,
                         "api": f"{base}/s/{s['id']}/provide/vod/at/json",
                         "searchable": 1, "quickSearch": 1, "filterable": 1}
                        for s in self.app.sites()],
                    "lives": [], "parses": [], "flags": ["youxiang"], "wallpapers": []})

            m = re.match(r"^/poster/([A-Za-z0-9_\-]+)/([A-Za-z0-9_\-]+)$", path)
            if m:
                return self._poster_image(m.group(1), m.group(2))

            m = re.match(r"^/img/([A-Za-z0-9_\-]+)$", path)
            if m:
                return self._image(m.group(1), qs)

            m = re.match(r"^/s/([A-Za-z0-9_\-]+)(/.*)?$", path)
            if m:
                return self._site(m.group(1), m.group(2) or "/", qs)

            if path in ("/parse", "/parse.m3u8"):
                return self._parse(qs, want_m3u8=path.endswith(".m3u8"))

            return self._json({"error": "not found"}, 404)
        except Exception as exc:  # noqa: BLE001
            if media_request:
                message = str(exc)[:160] if isinstance(exc, DriverError) else type(exc).__name__
                return self._json({"error": message or "媒体请求失败"}, 502)
            return self._json({"code": 0, "msg": str(exc)[:160], "list": []}, 200)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path, qs = parsed.path, urllib.parse.parse_qs(parsed.query)
        try:
            _auth_m = re.match(
                r"^/s/([A-Za-z0-9_\-]+)/auth/(login|cookie|logout|captcha|register|qr/start|qr/poll|qr/cancel)$", path)
            if not _auth_m:
                return self._json({"error": "not found"}, 404)
            if not _authorized(self, qs):
                return self._json({"error": "unauthorized"}, 401)
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            raw = self.rfile.read(min(length, 1 << 20)) if length else b"{}"
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except (UnicodeDecodeError, ValueError):
                return self._json({"error": "请求体不是有效 JSON"}, 400)
            if not isinstance(body, dict):
                return self._json({"error": "请求体需为 JSON 对象"}, 400)
            return self._site_auth(_auth_m.group(1), _auth_m.group(2), body)
        except DriverError as exc:
            return self._json({"error": str(exc)[:200]}, 400)
        except Exception as exc:  # noqa: BLE001
            return self._json({"error": type(exc).__name__}, 500)

    # ---- 业务 ----
    def _poster_image(self, site_id: str, vid: str):
        site = self.app.registry.get(site_id)
        headers = site.image_headers() if hasattr(site, "image_headers") else None
        try:
            url = poster_target(site, site_id, vid)
            raw = http_get_bytes(url, headers=headers)
        except Exception:  # noqa: BLE001 签名过期/上游抖动：换新签名再取一次
            url = poster_target(site, site_id, vid, refresh=True)
            raw = http_get_bytes(url, headers=headers)
        img, mime = site.decode_poster(raw)
        return self._bytes(img, mime)

    def _image(self, site_id: str, qs: dict):
        u = (qs.get("u") or [""])[0]
        if not u:
            return self._json({"error": "missing u"}, 400)
        site = self.app.registry.get(site_id)
        headers = site.image_headers() if hasattr(site, "image_headers") else None
        conf = getattr(site, "conf", None) or {}
        raw = b""
        if conf.get("media_direct"):
            direct = fetch_direct(u, headers=headers, timeout=20.0)
            if int(direct.get("status") or 0) == 200:
                raw = direct.get("body") or b""
        if not raw:
            raw = http_get_bytes(u, headers=headers)
        img, mime = site.decode_poster(raw)
        return self._bytes(img, mime)

    def _site(self, site_id: str, sub: str, qs: dict):
        site = self.app.registry.get(site_id)

        if sub == "/ai":
            if not _authorized(self, qs):
                return self._json({"error": "unauthorized"}, 401)
            prompt = str((qs.get("q") or [""])[0]).strip()
            if not prompt:
                return self._json({"error": "缺少 q 参数"}, 400)
            method = getattr(site, "ai_search", None)
            if not callable(method):
                return self._json({"error": "该站点不支持 AI 找片"}, 404)
            enrich = str((qs.get("episodes") or [""])[0]).strip().lower() in (
                "1", "true", "yes")
            try:
                if enrich:
                    try:
                        data = method(prompt, enrich_episodes=True)
                    except TypeError:
                        data = method(prompt)
                else:
                    data = method(prompt)
            except DriverError as exc:
                return self._json({"ok": False, "error": str(exc)[:200]}, 502)
            out = dict(data) if isinstance(data, dict) else {"answer": str(data)}
            out.setdefault("prompt", prompt)
            return self._json({"ok": True, **out})

        if sub == "/lines":
            if not _authorized(self, qs):
                return self._json({"error": "unauthorized"}, 401)
            media_id = str((qs.get("media_id") or [""])[0])
            ref = str((qs.get("ref") or [""])[0])
            method = getattr(site, "line_options", None)
            if not callable(method):
                return self._json({"error": "该站点不支持线路列表"}, 404)
            try:
                data = method(media_id, ref)
            except DriverError as exc:
                return self._json({"ok": False, "error": str(exc)[:200]}, 502)
            return self._json({"ok": True, **data})

        if sub == "/invite":
            if not _authorized(self, qs):
                return self._json({"error": "unauthorized"}, 401)
            try:
                summary = site.invite_summary() if callable(
                    getattr(site, "invite_summary", None)) else {}
                progress = site.invite_progress() if callable(
                    getattr(site, "invite_progress", None)) else {}
            except DriverError as exc:
                return self._json({"ok": False, "error": str(exc)[:200]}, 502)
            return self._json({"ok": True, "summary": summary,
                               "progress": progress})

        if sub == "/auth/status":
            if not _authorized(self, qs):
                return self._json({"error": "unauthorized"}, 401)
            method = getattr(site, "auth_status", None)
            if not callable(method):
                return self._json({"error": "该站点不支持账号登录"}, 404)
            try:
                data = method()
            except DriverError as exc:
                return self._json({"ok": False, "error": str(exc)[:200]}, 502)
            return self._json({"ok": True, **data})

        m = re.match(r"^/seg/([A-Za-z0-9_\-]+)$", sub)
        if m:
            return self._serve_proxy(site_id, m.group(1))

        m = re.match(r"^/play/([^/]+)/(.+)\.(m3u8|mp4)$", sub)
        if m:
            return self._serve_manifest(site, urllib.parse.unquote(m.group(1)),
                                        urllib.parse.unquote(m.group(2)), qs)

        if "/provide/vod" in sub:
            return self._cms(site, site_id, qs)
        return self._json({"error": "not found"}, 404)

    def _site_auth(self, site_id: str, action: str, body: dict):
        site = self.app.registry.get(site_id)
        try:
            if action == "login":
                method = getattr(site, "login", None)
                if not callable(method):
                    return self._json({"error": "该站点不支持账号登录"}, 404)
                data = method(str(body.get("account") or ""),
                              str(body.get("password") or ""))
            elif action == "captcha":
                method = getattr(site, "captcha", None)
                if not callable(method):
                    return self._json({"error": "该站点不支持验证码"}, 404)
                data = method()
            elif action == "register":
                method = getattr(site, "register", None)
                if not callable(method):
                    return self._json({"error": "该站点不支持注册"}, 404)
                data = method(str(body.get("account") or ""),
                              str(body.get("password") or ""),
                              str(body.get("captcha_id") or ""),
                              str(body.get("captcha_answer") or ""),
                              str(body.get("invite_code") or ""))
            elif action == "qr/start":
                method = getattr(site, "qr_login_start", None)
                if not callable(method):
                    return self._json({"error": "该站点不支持扫码登录"}, 404)
                data = method()
            elif action == "qr/poll":
                method = getattr(site, "qr_login_poll", None)
                if not callable(method):
                    return self._json({"error": "该站点不支持扫码登录"}, 404)
                data = method(str(body.get("id") or ""),
                              str(body.get("proof") or ""))
            elif action == "qr/cancel":
                method = getattr(site, "qr_login_cancel", None)
                if not callable(method):
                    return self._json({"error": "该站点不支持扫码登录"}, 404)
                data = method(str(body.get("id") or ""),
                              str(body.get("proof") or ""))
            elif action == "cookie":
                method = getattr(site, "import_cookie", None)
                if not callable(method):
                    return self._json({"error": "该站点不支持 Cookie 登录"}, 404)
                data = method(str(body.get("cookie") or ""))
            else:
                method = getattr(site, "logout", None)
                if not callable(method):
                    return self._json({"error": "该站点不支持退出登录"}, 404)
                data = method()
        except DriverError as exc:
            return self._json({"ok": False, "error": str(exc)[:200]}, 400)
        out = dict(data) if isinstance(data, dict) else {}
        return self._json({"ok": True, **out})

    def _serve_manifest(self, site, media_id: str, play_ref: str, qs=None):
        line_id = str(((qs or {}).get("dp_line") or [""])[0] or "")
        states = []
        first_error = None
        try:
            if line_id:
                states.append(site.resolve_stream(media_id, play_ref, line_id=line_id))
            else:
                states.append(site.resolve_stream(media_id, play_ref))
        except Exception as exc:  # noqa: BLE001
            first_error = exc
        # 聚合线（未显式 dp_line）默认线路解析/清单拉取失败时，回退到直连 HLS
        # 备选（如 hongniu/xinlang），避免单个上游 CDN 慢或 429 拖死整次起播。
        if not line_id and (not states or states[0].get("kind") == "hls"):
            try:
                states.extend(site.fallback_streams(media_id, play_ref))
            except Exception:  # noqa: BLE001
                pass
        manifest_timeout = float(((getattr(site, "conf", None) or {}).get(
            "manifest_timeout", 6.0) or 6.0))
        manifest_timeout = max(2.0, min(15.0, manifest_timeout))
        last_error = first_error
        for state in states:
            manifest = state.get("manifest") or ""
            headers = state.get("headers") or {}
            if state.get("kind") != "hls":
                # MP4 等直链：仍走统一 .m3u8 分发入口，再 302 回退真实地址。
                self.send_response(302)
                self.send_header("Location", ascii_location(manifest))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return
            try:
                response = media_fetch(site, manifest, headers=headers,
                                       timeout=manifest_timeout)
                validate_response(response, KIND_PLAYLIST)
                body = self.app.proxy.rewrite(
                    response["body"], response["url"], base_url(self),
                    site.site_id, request_headers=headers,
                    policy=site_policy(site))
                return self._send_upstream(response, body,
                                           "application/vnd.apple.mpegurl")
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                continue
        if first_error is not None:
            raise first_error
        if last_error is not None:
            raise last_error
        raise DriverError("懂片帝没有可用播放线路")

    def _serve_proxy(self, site_id: str, token: str):
        item = self.app.proxy.lookup(token)
        if not item:
            return self._json({"error": "媒体代理句柄不存在或已过期"}, 404)
        if item["site_id"] != site_id:
            return self._json({"error": "媒体代理站点不匹配"}, 403)
        # 每次使用再校验：即使内部状态被污染也不能跨源转发。
        if parse_origin(item["url"]) != item["origin"]:
            return self._json({"error": "媒体代理源站不匹配"}, 403)
        site = self.app.registry.get(site_id)
        headers = dict(item["headers"])
        range_header = header_of(self.headers, "Range")
        if range_header:
            headers["Range"] = range_header
        response = media_fetch(site, item["url"], headers=headers)
        validate_response(response, item["kind"])
        if not target_allowed(parse_origin(response["url"]), item["origin"],
                              item.get("policy")):
            raise DriverError("媒体上游重定向到不同源站，已拒绝")
        if item["kind"] == KIND_PLAYLIST:
            body = self.app.proxy.rewrite(response["body"], response["url"],
                                          base_url(self), site_id, item["origin"],
                                          item["headers"], policy=item.get("policy"))
            return self._send_upstream(response, body, "application/vnd.apple.mpegurl")
        content_type = media_type(item["url"], item["kind"],
                                  header_of(response["headers"], "Content-Type"))
        return self._send_upstream(response, content_type=content_type)

    def _cms(self, site, site_id: str, qs: dict):
        base = base_url(self)
        ac = (qs.get("ac") or ["list"])[0]
        try:
            pg = max(1, int((qs.get("pg") or [1])[0]))
        except ValueError:
            pg = 1

        if qs.get("ids"):
            det = site.detail(qs["ids"][0])
            return self._json({"code": 1, "msg": "success",
                               "list": [detail_to_cms(site, site_id, det, base)]})
        classes = [{"type_id": c.id, "type_name": c.name} for c in site.categories()]
        if qs.get("wd"):
            page = site.search(qs["wd"][0], pg)
        else:
            tid = (qs.get("t") or [""])[0]
            if tid:
                page = site.category(tid, pg)
            elif ac == "detail":
                return self._json({"code": 1, "msg": "success", "class": classes,
                                   "list": []})
            else:
                page = site.home(pg)
        out = {"code": 1, "msg": "success", "class": classes}
        out.update(page_to_cms(site, site_id, page, base))
        self._json(out)

    def _parse(self, qs: dict, want_m3u8: bool):
        site_id = (qs.get("site") or [""])[0]
        media_id = (qs.get("id") or [""])[0]
        ep = (qs.get("ep") or ["1"])[0]
        if not site_id or not media_id:
            return self._json({"error": "需要 site 与 id 参数"}, 400)
        site = self.app.registry.get(site_id)
        state = site.resolve_stream(media_id, ep)
        if state.get("kind") == "hls" and want_m3u8:
            headers = state.get("headers") or {}
            response = fetch_resource(state["manifest"], headers=headers)
            validate_response(response, KIND_PLAYLIST)
            body = self.app.proxy.rewrite(response["body"], response["url"],
                                          base_url(self), site_id,
                                          request_headers=headers,
                                          policy=site_policy(site))
            return self._send_upstream(response, body, "application/vnd.apple.mpegurl")
        self.send_response(302)
        self.send_header("Location", ascii_location(state["manifest"]))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()


def build_server(host: str = "127.0.0.1", port: int = 18831,
                 app: App | None = None) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"app": app or App()})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    return server


def serve(host: str = "127.0.0.1", port: int = 18831, app: App | None = None):
    server = build_server(host, port, app)
    print(f"hongguo-engine listening on http://{host}:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
