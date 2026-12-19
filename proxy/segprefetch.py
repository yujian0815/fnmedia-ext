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

import asyncio
import logging
import os
import time
from collections import OrderedDict

_log = logging.getLogger("fnmedia.segprefetch")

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
_startup_urls: set[str] = set()
_inflight: "set[str]" = set()
_waiters: "dict[str, list]" = {}
# 加密参数表：上游分片 URL → (写入时刻, {"dec","k","iv"})
_dec: "OrderedDict[str, tuple[float, dict]]" = OrderedDict()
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


def put(url: str, status: int, headers: dict, body: bytes, *, startup=False) -> bool:
    """写入预取结果；超过条数/字节上限按最旧淘汰。"""
    if not url or not body:
        return False
    _cache[url] = (time.time(), int(status), dict(headers or {}), bytes(body))
    _cache.move_to_end(url)
    _startup_urls.discard(url)
    if startup:
        _startup_urls.add(url)
    while len(_cache) > CACHE_MAX:
        _cache.popitem(last=False)
    total = sum(len(v[3]) for v in _cache.values())
    while total > CACHE_BYTES_MAX and len(_cache) > 1:
        _k, _v = _cache.popitem(last=False)
        total -= len(_v[3])
    _startup_urls.intersection_update(_cache)
    _notify(url, True)
    if _prefetched and _prefetched % 20 == 0:
        _log.info("seg prefetch stats next=%d cached=%d hits=%d misses=%d "
                  "prefetched=%d inflight=%d", len(_next), len(_cache), _hits,
                  _misses, _prefetched, len(_inflight))
    return True


def take(url: str):
    """普通分片取后即删，点播首片保留一次重播机会；过期返回 None。"""
    global _hits, _misses
    if not url:
        return None
    hit = _cache.pop(url, None)
    replay = url in _startup_urls
    _startup_urls.discard(url)
    if not hit:
        _misses += 1
        return None
    if time.time() - hit[0] > CACHE_TTL:
        _misses += 1
        return None
    # Only a validated VOD start segment gets one replay. Do not renew its
    # TTL or allocate a second copy. Sequential prefetch stays single-use.
    if replay:
        _cache[url] = hit
    _hits += 1
    if _hits % 20 == 0:
        _log.info("seg prefetch stats next=%d cached=%d hits=%d misses=%d "
                  "prefetched=%d inflight=%d", len(_next), len(_cache), _hits,
                  _misses, _prefetched, len(_inflight))
    return hit[1], hit[2], hit[3]


def ready(url: str) -> bool:
    """Non-consuming check used before scheduling another fetch."""
    hit = _cache.get(url)
    return bool(hit and time.time() - hit[0] <= CACHE_TTL)


def try_begin(url: str) -> bool:
    """同一分片只允许一个预取在飞，避免播放器并发切换时重复回源。"""
    if not url or url in _inflight or ready(url):
        return False
    _inflight.add(url)
    return True


def end(url: str) -> None:
    _inflight.discard(url)
    _notify(url, False)


def _notify(url: str, ok: bool) -> None:
    """唤醒正在等这一片的请求（在飞去重：播放器要的分片正在预取）。"""
    waiters = _waiters.pop(url, None)
    if not waiters:
        return
    for fut in waiters:
        if fut.done():
            continue
        try:
            fut.set_result(bool(ok))
        except Exception:
            pass


def inflight(url: str) -> bool:
    """该分片是否正在后台预取（用于在跑去重）。"""
    return bool(url) and url in _inflight


async def wait_result(url: str, timeout: float = 1.2) -> bool:
    """等一个在飞预取的结果；超时或失败返回 False（绝不会抛给调用方）。"""
    if not url:
        return False
    if ready(url):
        return True
    if url not in _inflight:
        return False
    try:
        fut = asyncio.get_running_loop().create_future()
    except Exception:
        return False
    _waiters.setdefault(url, []).append(fut)
    try:
        await asyncio.wait_for(fut, timeout)
    except Exception:
        pass
    finally:
        lst = _waiters.get(url)
        if lst:
            try:
                lst.remove(fut)
            except ValueError:
                pass
            if not lst:
                _waiters.pop(url, None)
    return ready(url)


def remember_dec(url: str, dec) -> None:
    """登记分片的加密参数，供后续接力预取使用（明文分片不登记）。"""
    if not url or not isinstance(dec, dict):
        return
    if (dec.get("dec") or "") != "1" or not dec.get("k") or not dec.get("iv"):
        return
    _dec[url] = (time.time(), {"dec": "1", "k": dec["k"], "iv": dec["iv"]})
    _dec.move_to_end(url)
    while len(_dec) > _NEXT_MAX:
        _dec.popitem(last=False)


def dec_of(url: str):
    """取分片的加密参数；未知或过期返回 None。"""
    if not url:
        return None
    hit = _dec.get(url)
    if not hit:
        return None
    if time.time() - hit[0] > _NEXT_TTL:
        _dec.pop(url, None)
        return None
    return dict(hit[1])


def mark_prefetched() -> None:
    global _prefetched
    _prefetched += 1


def depth() -> int:
    return len(_cache)


def info() -> dict:
    return {"enabled": bool(ENABLED), "next": len(_next), "cached": len(_cache),
            "inflight": len(_inflight), "hits": _hits, "misses": _misses,
            "prefetched": _prefetched, "dec": len(_dec),
            "waiters": sum(len(v) for v in _waiters.values())}


def clear() -> None:
    """测试用：清空所有状态。"""
    global _hits, _misses, _prefetched
    _next.clear()
    _cache.clear()
    _startup_urls.clear()
    _inflight.clear()
    _dec.clear()
    _waiters.clear()
    _hits = _misses = _prefetched = 0
