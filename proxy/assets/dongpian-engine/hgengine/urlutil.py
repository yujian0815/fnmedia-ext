#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""URL 进网络栈前的 ASCII 归一。

urllib 的 Request 与 HTTP 头的值都只接受 ASCII/latin-1，而真实站点给的播放地址
常带中文文件名（解码后的 GBK 标题、中文路径）。不转义会抛 UnicodeEncodeError：
表现为 /play 回 {"error": "媒体上游请求失败：UnicodeEncodeError"} 或 302 后的空响应体。
已编码的 %XX 必须原样保留，否则会二次编码。
"""
from __future__ import annotations

import urllib.parse

PATH_SAFE = "/%:@!$&'()*+,;=~[]"
QUERY_SAFE = "=&%:@!$'()*+,;/?~[]"


def ascii_url(url: str) -> str:
    """把 URL 里的非 ASCII 字符百分号转义；纯 ASCII 的 URL 原样返回。"""
    if not url:
        return url
    try:
        url.encode("ascii")
    except UnicodeEncodeError:
        pass
    else:
        return url
    parts = urllib.parse.urlsplit(url)
    netloc = parts.netloc
    try:
        netloc.encode("ascii")
    except UnicodeEncodeError:  # 中文域名：转 IDNA，失败就按 UTF-8 百分号转义
        try:
            netloc = netloc.encode("idna").decode("ascii")
        except Exception:  # noqa: BLE001
            netloc = urllib.parse.quote(netloc, safe=":@[]%")
    return urllib.parse.urlunsplit((
        parts.scheme, netloc,
        urllib.parse.quote(parts.path, safe=PATH_SAFE),
        urllib.parse.quote(parts.query, safe=QUERY_SAFE),
        urllib.parse.quote(parts.fragment, safe=QUERY_SAFE),
    ))
