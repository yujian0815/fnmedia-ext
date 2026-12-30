"""Best-effort web-page parsing for DRPY jx/parse results.

TVBox rules often return a play page with ``{parse:0, url:<page>, jx:1}`` and
rely on the TVBox client's jx parser. fnOS has no such client parser, so we
resolve the common Tencent video pages via their public getinfo endpoint and
fall back to the existing generic sniff engine (player_aaaa / embedded m3u8 /
iframe) for other sites. Unsupported pages still fail fast in app.py.
"""
from __future__ import annotations

import json
import re
from urllib.parse import parse_qs, urlsplit

import httpx

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
_VID_RE = re.compile(r"/([A-Za-z0-9]{6,})\.html")


def _tencent_vid(page_url: str) -> str:
    try:
        parts = urlsplit(page_url)
    except ValueError:
        return ""
    host = (parts.hostname or "").lower()
    if host != "v.qq.com" and not host.endswith(".v.qq.com"):
        return ""
    q = parse_qs(parts.query)
    vid = str((q.get("vid") or [""])[0] or "")
    if vid:
        return vid
    match = _VID_RE.search(parts.path or "")
    return match.group(1) if match else ""


async def _resolve_tencent(client, page_url: str, timeout: float):
    vid = _tencent_vid(page_url)
    if not vid:
        return None
    headers = {"User-Agent": _UA, "Referer": "https://v.qq.com/"}
    params = {"vids": vid, "platform": "101001", "charge": "0",
              "otype": "json", "defn": "shd"}
    try:
        response = await client.get(
            "https://vv.video.qq.com/getinfo", params=params,
            headers=headers, timeout=timeout, follow_redirects=True)
    except httpx.HTTPError:
        return None
    if response.status_code != 200:
        return None
    text = response.text or ""
    match = re.search(r"QZOutputJson\s*=\s*(\{.*\})\s*;?", text, re.S)
    try:
        data = json.loads(match.group(1) if match else text)
    except (ValueError, TypeError):
        return None
    if str(data.get("em") or "0") not in ("0", ""):
        return None
    for item in ((data.get("vl") or {}).get("vi") or []):
        if not isinstance(item, dict):
            continue
        fn = str(item.get("fn") or "")
        fvkey = str(item.get("fvkey") or "")
        for entry in ((item.get("ul") or {}).get("ui") or []):
            if not isinstance(entry, dict):
                continue
            base = str(entry.get("url") or "")
            if not base:
                continue
            media = base + fn
            if fvkey:
                media += ("&" if "?" in media else "?") + "vkey=" + fvkey
            return media, dict(headers)
    return None


async def resolve(client, page_url: str, headers: dict | None = None,
                  timeout: float = 15.0, *, cache: bool = True):
    """Return ``(media_url, headers)`` or None. Never raises on parse failure."""
    page_url = str(page_url or "").strip()
    if not page_url:
        return None
    headers = dict(headers or {})
    owned = client is None
    if owned:
        client = httpx.AsyncClient(trust_env=False, follow_redirects=True,
                                   timeout=timeout)
    try:
        found = await _resolve_tencent(client, page_url, timeout)
        if found:
            return found
        try:
            parts = urlsplit(page_url)
            origin = (f"{parts.scheme}://{parts.netloc}/"
                      if parts.scheme and parts.netloc else "https://v.qq.com/")
        except ValueError:
            origin = "https://v.qq.com/"
        referer = str(headers.get("Referer") or origin)
        try:
            import sniff
            media = await sniff.sniff(
                client, page_url, referer, cache=cache)
        except Exception:
            media = None
        if media:
            out = dict(headers)
            out.setdefault("User-Agent", _UA)
            # The media host is commonly protected by the full play-page URL,
            # not only its origin. Keep the caller's explicit Referer if set.
            out.setdefault("Referer", page_url)
            return media, out
        return None
    finally:
        if owned:
            await client.aclose()
