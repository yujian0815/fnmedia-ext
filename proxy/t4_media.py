"""Bounded header-aware network delivery; no transcoding or video decoding."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import time
from collections import OrderedDict
from dataclasses import replace
from urllib.parse import urljoin, urlsplit

import httpx
from fastapi.responses import RedirectResponse, Response, StreamingResponse

import t4
from t4_metadata import MediaProbe

PREFIX = "/v/media/t4-resource"
MAX_MANIFEST = 2 * 1024 * 1024
# A long 2s-segment movie can exceed 4500 segments (issue #192). The old
# 4096-entry cap evicted the first segment tokens while the rewritten manifest
# was still being built, so players got 410 for the first fragment and retried
# the main manifest forever. Keep enough room for several long playlists.
MAX_RESOURCES = 65536
_log = logging.getLogger("fnmedia.t4.media")


def _url_brief(url: str) -> str:
    """Log host+path only; signed query strings can contain credentials."""
    try:
        parts = urlsplit(str(url))
        return (parts.hostname or "") + (parts.path or "")[:140]
    except Exception:  # noqa: BLE001
        return ""


class T4Media:
    def __init__(self):
        self._resources = OrderedDict()
        self._resource_key = secrets.token_bytes(32)
        self.metadata = MediaProbe()

    def resource(self, url: str, playback: t4.Playback, *, manifest=False,
                 suffix: str | None = None) -> str:
        # HLS implicit byte ranges require repeated URIs to stay identical.
        identity = json.dumps([url, sorted(playback.headers.items()),
                               playback.wrapper, manifest,
                               playback.inline], separators=(",", ":"))
        token = hashlib.blake2s(identity.encode(), key=self._resource_key,
                               digest_size=18).hexdigest()
        now = time.monotonic()
        self._resources.pop(token, None)
        while self._resources and (len(self._resources) >= MAX_RESOURCES or
                                  next(iter(self._resources.values()))[0] <= now):
            self._resources.popitem(last=False)
        # Child resources of an inline playlist are ordinary remote URLs; the
        # inline body only belongs to the playlist it was returned for.
        target = playback
        if playback.inline and url != playback.url:
            target = replace(playback, inline="")
        # Native players decide HLS vs raw media from the URL suffix before
        # reading Content-Type. Keep playlists .m3u8, keys .key, and media
        # segments .ts (or their original extension).
        if suffix is None:
            if manifest:
                suffix = ".m3u8"
            else:
                path = urlsplit(url).path
                tail = path.rsplit("/", 1)[-1]
                ext = ("." + tail.rsplit(".", 1)[1].lower()) if "." in tail else ""
                suffix = ext if (ext and len(ext) <= 6 and ext[1:].isalnum()) else ".ts"
        key = token + suffix
        self._resources[key] = now + 6 * 3600, url, target, manifest
        return f"{PREFIX}/{key}"

    async def resource_response(self, client, token: str, request):
        hit = self._resources.get(token)
        if not hit or hit[0] <= time.monotonic():
            self._resources.pop(token, None)
            return Response("T4 播放会话已过期，请重新播放", status_code=410)
        _, url, playback, manifest = hit
        return await self.deliver(client, url, playback, request, manifest=manifest)

    async def identify(self, client, playback: t4.Playback) -> t4.Playback:
        if playback.identified or playback.wrapper == "DASH" or playback.inline:
            return playback
        # Cloud links can be named .mp4 and even advertise MP4 while serving MKV.
        # Inspect at most 4 KiB once per short-lived playback, never decode video.
        headers = httpx.Headers(playback.headers)
        if playback.wrapper != "HLS":
            headers["Range"] = "bytes=0-4095"
        page_like = False
        try:
            async with client.stream("GET", playback.url, headers=headers,
                                     timeout=10, follow_redirects=True) as response:
                response.raise_for_status()
                prefix = await anext(response.aiter_bytes(chunk_size=4096), b"")
                ctype = str(response.headers.get("content-type") or "").lower()
                wrapper = ""
                if prefix.lstrip(b"\xef\xbb\xbf \r\n\t").startswith(b"#EXTM3U"):
                    wrapper = "HLS"
                elif len(prefix) >= 12 and prefix[4:8] == b"ftyp":
                    wrapper = "MP4"
                elif prefix.startswith(b"\x1a\x45\xdf\xa3") and b"matroska" in prefix:
                    wrapper = "MKV"
                page_like = "html" in ctype
                if wrapper:
                    if wrapper in ("MP4", "MKV"):
                        span = re.fullmatch(
                            r"bytes \d+-\d+/(\d+)",
                            response.headers.get("content-range", ""))
                        size = ""
                        if span and response.status_code == 206:
                            size = span[1]
                        elif response.status_code == 200:
                            size = response.headers.get("content-length", "")
                        if size.isdigit():
                            playback.size = int(size)
                    _log.info("T4 media identified method=GET declared=%s wrapper=%s",
                              playback.wrapper or "unknown", wrapper)
                    playback.wrapper = wrapper
                    playback.identified = True
                    return playback
        except httpx.HTTPError as exc:
            status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else 0
            _log.info("T4 media identify method=GET http=%s error=%s",
                      status, type(exc).__name__)
        if page_like:
            # Some T4 sources return a share/play page (e.g. dytt) for a
            # line whose play result has no URL wrapper. Resolve it with the
            # same webpage parser used by DRPY jx rules instead of failing
            # with a 502 "无法识别 T4 媒体格式" (#195 comment / #192 source).
            try:
                import webparse
                resolved = await webparse.resolve(
                    client, playback.url, headers=dict(playback.headers),
                    cache=False)
            except Exception:
                resolved = None
            if resolved:
                media_url, media_headers = resolved
                path = str(media_url).split("?", 1)[0].lower()
                if path.endswith(".m3u8"):
                    playback.wrapper = "HLS"
                elif path.endswith(".mp4"):
                    playback.wrapper = "MP4"
                elif path.endswith(".mkv"):
                    playback.wrapper = "MKV"
                else:
                    playback.wrapper = playback.wrapper or "HLS"
                playback.url = str(media_url)
                playback.headers = {**playback.headers,
                                    **(media_headers or {})}
                playback.identified = True
                _log.info("T4 media webpage resolved wrapper=%s url=%s",
                          playback.wrapper, _url_brief(media_url))
                return playback
        raise t4.T4Error("无法识别 T4 媒体格式，请检查媒体 GET 响应或服务端 type")

    def _rewrite_manifest(self, text: str, base: str,
                          playback: t4.Playback) -> str:
        master = any(line.strip().startswith("#EXT-X-STREAM-INF:")
                     for line in text.splitlines())
        lines = []
        for line in text.splitlines():
            stripped = line.strip()
            if stripped and not stripped.startswith("#"):
                line = self.resource(urljoin(base, stripped), playback,
                                     manifest=master)
            elif 'URI="' in line:
                playlist = stripped.startswith((
                    "#EXT-X-MEDIA:", "#EXT-X-I-FRAME-STREAM-INF:",
                    "#EXT-X-IMAGE-STREAM-INF:", "#EXT-X-RENDITION-REPORT:"))
                key_uri = stripped.startswith((
                    "#EXT-X-KEY:", "#EXT-X-SESSION-KEY:"))
                line = re.sub(r'URI="([^"]+)"', lambda match:
                              'URI="' + self.resource(
                                  urljoin(base, match[1]), playback,
                                  manifest=playlist,
                                  suffix=".key" if key_uri else None) + '"',
                              line)
            lines.append(line)
        return "\n".join(lines) + "\n"

    def _inline_response(self, playback: t4.Playback, request):
        if not playback.inline.lstrip().startswith("#EXTM3U"):
            raise t4.T4Error("T4 返回的不是 HLS 清单")
        headers = {"Cache-Control": "no-store"}
        if request.method == "HEAD":
            return Response(status_code=200,
                            media_type="application/vnd.apple.mpegurl",
                            headers=headers)
        return Response(self._rewrite_manifest(playback.inline, playback.url,
                                               playback),
                        media_type="application/vnd.apple.mpegurl",
                        headers=headers)

    async def deliver(self, client, url: str, playback: t4.Playback, request,
                      *, manifest: bool | None = None,
                      flatten_master: bool = False,
                      flatten_single_master: bool = False):
        if playback.inline:
            return self._inline_response(playback, request)
        if not playback.needs_proxy:
            return RedirectResponse(url, status_code=302,
                                    headers={"Cache-Control": "no-store"})
        headers = httpx.Headers(playback.headers)
        # HLS manifests must be fetched whole. Forwarding the player's
        # byte-range (iOS probes /media/range with small ranges) upstream
        # returns a partial playlist such as "#", which is then rejected as
        # "not an HLS manifest" (issue #192). Only media/segment requests
        # should carry Range/If-Range.
        is_manifest_req = (playback.wrapper == "HLS"
                           if manifest is None else bool(manifest))
        if not is_manifest_req:
            for name in ("range", "if-range"):
                if name in request.headers:
                    headers[name] = request.headers[name]
        upstream = None
        try:
            req = client.build_request(request.method, url, headers=headers,
                                       timeout=httpx.Timeout(60, connect=10))
            upstream = await client.send(req, stream=True, follow_redirects=True)
            if upstream.status_code >= 400:
                status = upstream.status_code
                _log.warning("T4 media delivery method=%s http=%s wrapper=%s",
                             request.method, status, playback.wrapper)
                extra = {"Content-Range": upstream.headers["content-range"]} \
                    if status == 416 and "content-range" in upstream.headers else {}
                await upstream.aclose()
                return Response(f"T4 媒体返回 HTTP {status}", status_code=status, headers=extra)
            ctype = upstream.headers.get("content-type", "").lower()
            is_manifest = (playback.wrapper == "HLS" if manifest is None else manifest) or \
                "mpegurl" in ctype or \
                upstream.url.path.lower().endswith(".m3u8")
            if is_manifest and request.method != "HEAD":
                data = bytearray()
                async for chunk in upstream.aiter_bytes():
                    data.extend(chunk)
                    if len(data) > MAX_MANIFEST:
                        raise t4.T4Error("T4 HLS 清单超过大小限制")
                text = data.decode("utf-8-sig")
                if not text.lstrip().startswith("#EXTM3U"):
                    raise t4.T4Error("T4 返回的不是 HLS 清单")
                base = str(upstream.url)
                if flatten_master or (flatten_single_master and
                                      self._single_variant_master(text)):
                    text, base = await self._flatten_master(
                        client, text, base, headers)
                body = self._rewrite_manifest(text, base, playback)
                await upstream.aclose()
                return Response(body,
                                media_type="application/vnd.apple.mpegurl",
                                headers={"Cache-Control": "no-store"})
            forwarded = {k: v for k, v in upstream.headers.items() if k.lower() in (
                "content-type", "content-length", "content-range", "accept-ranges",
                "content-encoding", "etag", "last-modified")}
            if url == playback.url and ctype.split(";", 1)[0] in (
                    "", "application/octet-stream", "binary/octet-stream"):
                mime = {"MP4": "video/mp4", "MKV": "video/x-matroska"}.get(playback.wrapper)
                if mime:
                    forwarded["content-type"] = mime
            forwarded["Cache-Control"] = "no-store"
            if request.method == "HEAD":
                await upstream.aclose()
                if is_manifest:
                    response = Response(status_code=upstream.status_code,
                                        media_type="application/vnd.apple.mpegurl",
                                        headers={"Cache-Control": "no-store"})
                    # GET rewrites the manifest, so the origin length is not ours.
                    if "content-length" in response.headers:
                        del response.headers["content-length"]
                    return response
                return Response(status_code=upstream.status_code, headers=forwarded)
        except (httpx.HTTPError, UnicodeError, t4.T4Error) as exc:
            _log.warning(
                "T4 media delivery method=%s error=%s message=%s wrapper=%s "
                "url=%s", request.method, type(exc).__name__,
                str(exc)[:160], playback.wrapper, _url_brief(url))
            if upstream is not None:
                await upstream.aclose()
            return Response("T4 媒体网络请求失败", status_code=502)
        except BaseException:
            if upstream is not None:
                await upstream.aclose()
            raise

        async def pump():
            try:
                async for chunk in upstream.aiter_raw(chunk_size=256 * 1024):
                    yield chunk
            finally:
                await upstream.aclose()

        return StreamingResponse(pump(), status_code=upstream.status_code,
                                 headers=forwarded)

    @staticmethod
    def _single_variant_master(text: str) -> bool:
        """A master with exactly one variant has no quality menu; return its
        media playlist directly so clients with weak master support (iOS) and
        proxies that misclassify the player UA always get playable output."""
        lines = text.splitlines()
        if any(line.strip().startswith("#EXT-X-MEDIA:")
               for line in lines):
            return False
        return sum(line.strip().startswith("#EXT-X-STREAM-INF:")
                   for line in lines) == 1

    async def _flatten_master(self, client, text: str, base: str,
                              headers, depth: int = 0) -> tuple[str, str]:
        """Follow the first HLS variant for clients that do not follow master
        playlists (iOS 1.13). Returns media playlist text + its final URL."""
        if depth >= 3 or "#EXT-X-STREAM-INF" not in text:
            return text, base
        variant = next((line.strip() for line in text.splitlines()
                        if line.strip() and not line.lstrip().startswith("#")),
                       "")
        if not variant:
            return text, base
        child_url = urljoin(base, variant)
        try:
            response = await client.get(
                child_url, headers=headers, timeout=30,
                follow_redirects=True)
        except httpx.HTTPError as exc:
            raise t4.T4Error("T4 HLS 子清单请求失败") from exc
        if response.status_code != 200:
            raise t4.T4Error(
                f"T4 HLS 子清单返回 HTTP {response.status_code}")
        child = response.text or ""
        if not child.lstrip().startswith("#EXTM3U"):
            raise t4.T4Error("T4 HLS 子清单不是有效清单")
        return await self._flatten_master(
            client, child, str(response.url), headers, depth + 1)
