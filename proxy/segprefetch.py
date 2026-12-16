"""分片顺序表 + 下一分片单步预取（纯内存、短 TTL、可关闭）。

背景（#159）：v0.2.42 秒播底线要求当前分片走原有路径，不许改变清单/竞速/选线语义。
这里只做一件增量的事：清单里相邻分片是确定的，播放器请求第 N 片时，后台用同一条
keep-alive 连接把第 N+1 片（紧跟当前播放位置的那一片）拉进内存；播放器随后请求它时
若仍在 TTL 内就直接返回，省掉一次源站往返。

约束（见 AGENTS.md）：
  * 只预取 1 片，不串行预取多条 main、不做全量预热；
  * 不缓存到磁盘、不做海报/清单缓存；
  * 预取失败只记日志，绝不影响当前分片的响应路径；
  * 遇 Range（iOS 断点续传/seek）、AES 解密、网盘线一律不预取也不命中。
"""
from __future__ import annotations

import os
import time
from collections import OrderedDict

ENABLED = (os.environ.get("FNM_SEG_PREFETCH", "1") or "").strip().lower() \
    not in ("0", "false")

# 顺序表：上游分片 URL → 下一个上游分片 URL
_NEXT_TTL = 900.0
_NEXT_MAX = 4000
# 预取缓存：上游分片 URL → (写入时刻, 状态码, 响应头, 字节)
CACHE_TTL = 8.0
CACHE_MAX = 6
CACHE_BYTES_MAX = 24 * 1024 * 1024

_next: "OrderedDict[str, tuple[float, str]]" = OrderedDict()
_cache: "OrderedDict[str, tuple[float, int, dict, bytes]]" = OrderedDict()
_inflight: "set[str]" = set()
_hits = 0
_misses = 0
_prefetched = 0


def register_chain(urls) -> int:
    """按清单顺序登记相邻关系，返回登记的对数。空串/重复行自然忽略。"""
    now = time.time()
    n = 0
    prev = ""
    for u in urls or ():
        u = u or ""
        if not u:
            continue
        if prev and prev != u:
            _next[prev] = (now, u)
            _next.move_to_end(prev)
            n += 1
        prev = u
    while len(_next) > _NEXT_MAX:
        _next.popitem(last=False)
    return n


def next_of(url: str) -> str:
    """返回该分片的下一个上游 URL；未知或已过期返回空串。"""
    if not url:
        return ""
    hit = _next.get(url)
    if not hit:
        return ""
    if time.time() - hit[0] > _NEXT_TTL:
        _next.pop(url, None)
        return ""
    return hit[1]


def put(url: str, status: int, headers: dict, body: bytes) -> bool:
    """写入预取结果；超过条数/字节上限按最旧淘汰。"""
    if not url or not body:
        return False
    _cache[url] = (time.time(), int(status), dict(headers or {}), bytes(body))
    _cache.move_to_end(url)
    while len(_cache) > CACHE_MAX:
        _cache.popitem(last=False)
    total = sum(len(v[3]) for v in _cache.values())
    while total > CACHE_BYTES_MAX and len(_cache) > 1:
        _k, _v = _cache.popitem(last=False)
        total -= len(_v[3])
    return True


def take(url: str):
    """取用预取结果（单次，取后即删）；过期返回 None。"""
    global _hits, _misses
    if not url:
        return None
    hit = _cache.pop(url, None)
    if not hit:
        _misses += 1
        return None
    if time.time() - hit[0] > CACHE_TTL:
        _misses += 1
        return None
    _hits += 1
    return hit[1], hit[2], hit[3]


def try_begin(url: str) -> bool:
    """同一分片只允许一个预取在飞，避免播放器并发切换时重复回源。"""
    if not url or url in _inflight:
        return False
    _inflight.add(url)
    return True


def end(url: str) -> None:
    _inflight.discard(url)


def mark_prefetched() -> None:
    global _prefetched
    _prefetched += 1


def depth() -> int:
    return len(_cache)


def info() -> dict:
    return {"enabled": bool(ENABLED), "next": len(_next), "cached": len(_cache),
            "inflight": len(_inflight), "hits": _hits, "misses": _misses,
            "prefetched": _prefetched}


def clear() -> None:
    """测试用：清空所有状态。"""
    global _hits, _misses, _prefetched
    _next.clear()
    _cache.clear()
    _inflight.clear()
    _hits = _misses = _prefetched = 0
