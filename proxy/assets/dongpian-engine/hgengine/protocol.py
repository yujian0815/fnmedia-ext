#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Dongpian bundle HTTP helpers."""
from __future__ import annotations

import json
import urllib.error
import urllib.request

from .urlutil import ascii_url

DEFAULT_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _fresh_request(req: urllib.request.Request) -> urllib.request.Request:
    fresh = urllib.request.Request(
        req.full_url, data=req.data, headers=dict(req.header_items()),
        method=req.get_method())
    for key, value in (getattr(req, "unredirected_hdrs", None) or {}).items():
        fresh.add_unredirected_header(key, value)
    return fresh


def open_with_fallback(req: urllib.request.Request, timeout: float):
    try:
        return urllib.request.urlopen(_fresh_request(req), timeout=timeout)
    except urllib.error.HTTPError as exc:
        if exc.code not in (403, 407):
            raise
        exc.close()
        return _DIRECT_OPENER.open(_fresh_request(req), timeout=timeout)
    except Exception:  # noqa: BLE001
        return _DIRECT_OPENER.open(_fresh_request(req), timeout=timeout)


def http_get_bytes(url: str, timeout: float = 20.0, headers: dict | None = None) -> bytes:
    req = urllib.request.Request(ascii_url(url),
                                 headers={"User-Agent": DEFAULT_UA, **(headers or {})})
    with open_with_fallback(req, timeout) as r:
        return r.read()
