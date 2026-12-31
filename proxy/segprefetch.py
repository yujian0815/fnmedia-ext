"""分片顺序表 + 后续分片并行预拉取（纯内存缓存池、可配置、可关闭）。

背景：v0.2.42 秒播底线要求当前分片走原有路径，不许改变清单/竞速/选线语义。
清单里相邻分片是确定的；播放器请求当前片时，后台按顺序把后续若干片并行拉进
内存缓存池，播放器随后请求它们时若仍在 TTL 内就直接返回，省掉源站往返与等待。

约束：
  * 只预取清单里紧随当前播放位置的有界窗口（默认 3 片），不预取完整清单；
  * 不缓存到磁盘、不做海报/清单缓存；
  * 预取失败只记日志，绝不影响当前分片的响应路径；
  * 遇 Range、AES 解密、网盘线按原有语义处理（加密片缓存解密后的明文 TS）；
  * 缓存池有总字节/TTL/条数上限，并注册到 memguard 压力裁剪。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import shutil
import threading
import time
from collections import OrderedDict

_log = logging.getLogger("fnmedia.segprefetch")


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        v = int(float((os.environ.get(name) or "").strip()))
        return max(lo, min(hi, v))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    try:
        v = float((os.environ.get(name) or "").strip())
        return max(lo, min(hi, v))
    except (TypeError, ValueError):
        return default


ENABLED = (os.environ.get("FNM_SEG_PREFETCH", "1") or "").strip().lower() \
    not in ("0", "false", "off", "no")

# 顺序表：上游分片 URL → 下一个上游分片 URL
_NEXT_TTL = 900.0
_NEXT_MAX = 4000
# 预取缓存池：上游分片 URL → (写入时刻, 状态码, 响应头, 字节)
# 默认：128MB / 64 片 / TTL 120s，向前预取 3 片、并发 2 路。
CACHE_TTL = _env_float("FNM_SEG_PREFETCH_CACHE_TTL", 120.0, 10.0, 600.0)
CACHE_MAX = _env_int("FNM_SEG_PREFETCH_CACHE_MAX", 64, 1, 256)
CACHE_BYTES_MAX = _env_int("FNM_SEG_PREFETCH_CACHE_MB", 128, 8, 1024) * 1024 * 1024
LOOKAHEAD = _env_int("FNM_SEG_PREFETCH_AHEAD", 3, 1, 8)
CONCURRENCY = _env_int("FNM_SEG_PREFETCH_CONCURRENCY", 2, 1, 8)

# 磁盘分片池：默认关闭，由 app._apply_seg_prefetch 按 config 开启。必须显式配置目录，
# 避免未初始化时把分片写进 repo/proxy/state。整集预取仅在磁盘池开启时生效。
DISK_ENABLED = False
DISK_TTL = 86400.0
DISK_BYTES_MAX = 2048 * 1024 * 1024
DISK_DIR = ""
EPISODE_ENABLED = False
EPISODE_LIMIT = 0
_EPISODE_HARD_MAX = 2000
_disk_lock = threading.RLock()
_disk_index: "OrderedDict[str, tuple[float, int, str]]" = OrderedDict()
_disk_bytes = 0
_disk_loaded_dir = ""

_next: "OrderedDict[str, tuple[float, str]]" = OrderedDict()
_prev: "OrderedDict[str, tuple[float, str]]" = OrderedDict()
_cache: "OrderedDict[str, tuple[float, int, dict, bytes]]" = OrderedDict()
_startup_urls: set[str] = set()
_inflight: "set[str]" = set()
_waiters: "dict[str, list]" = {}
# 加密参数表：上游分片 URL → (写入时刻, {"dec","k","iv"})
_dec: "OrderedDict[str, tuple[float, dict]]" = OrderedDict()
_hits = 0
_misses = 0
_prefetched = 0


def configure(*, enabled=None, lookahead=None, concurrency=None,
              cache_ttl=None, cache_mb=None, cache_max=None,
              disk_enabled=None, disk_ttl=None, disk_mb=None, disk_dir=None,
              episode_enabled=None, episode_limit=None) -> dict:
    """按管理台配置热更新缓存池参数；环境变量（FNM_SEG_PREFETCH*）可作为
    运维级覆盖/紧急关闭。非法值钳制到安全范围。返回当前参数快照。"""
    global ENABLED, LOOKAHEAD, CONCURRENCY, CACHE_TTL, CACHE_MAX, CACHE_BYTES_MAX
    global DISK_ENABLED, DISK_TTL, DISK_BYTES_MAX, DISK_DIR
    global EPISODE_ENABLED, EPISODE_LIMIT
    if enabled is not None:
        ENABLED = bool(enabled)
    if (os.environ.get("FNM_SEG_PREFETCH") or "").strip().lower() in (
            "0", "false", "off", "no"):
        ENABLED = False
    if lookahead is not None:
        LOOKAHEAD = _clamp_int(lookahead, 1, 8, LOOKAHEAD)
    if concurrency is not None:
        CONCURRENCY = _clamp_int(concurrency, 1, 8, CONCURRENCY)
    if cache_ttl is not None:
        CACHE_TTL = _clamp_float(cache_ttl, 10.0, 600.0, CACHE_TTL)
    if cache_mb is not None:
        CACHE_BYTES_MAX = _clamp_int(
            cache_mb, 8, 1024,
            CACHE_BYTES_MAX // (1024 * 1024)) * 1024 * 1024
    if cache_max is not None:
        CACHE_MAX = _clamp_int(cache_max, 1, 256, CACHE_MAX)
    if disk_enabled is not None:
        DISK_ENABLED = bool(disk_enabled)
    if disk_ttl is not None:
        DISK_TTL = _clamp_float(disk_ttl, 60.0, 604800.0, DISK_TTL)
    if disk_mb is not None:
        DISK_BYTES_MAX = _clamp_int(disk_mb, 64, 8192,
                                    DISK_BYTES_MAX // (1024 * 1024)) * 1024 * 1024
    if disk_dir is not None:
        DISK_DIR = str(disk_dir or "")
    if episode_enabled is not None:
        EPISODE_ENABLED = bool(episode_enabled)
    if episode_limit is not None:
        EPISODE_LIMIT = _clamp_int(episode_limit, 0, _EPISODE_HARD_MAX, EPISODE_LIMIT)
    # 运维环境变量优先级高于管理台（便于一键关闭/压测）
    LOOKAHEAD = _env_int("FNM_SEG_PREFETCH_AHEAD", LOOKAHEAD, 1, 8)
    CONCURRENCY = _env_int("FNM_SEG_PREFETCH_CONCURRENCY", CONCURRENCY, 1, 8)
    CACHE_TTL = _env_float("FNM_SEG_PREFETCH_CACHE_TTL", CACHE_TTL, 10.0, 600.0)
    CACHE_MAX = _env_int("FNM_SEG_PREFETCH_CACHE_MAX", CACHE_MAX, 1, 256)
    CACHE_BYTES_MAX = _env_int("FNM_SEG_PREFETCH_CACHE_MB",
                               CACHE_BYTES_MAX // (1024 * 1024), 8, 1024) * 1024 * 1024
    if not ENABLED:
        _cache.clear()
        _startup_urls.clear()
    else:
        _evict_cache()
    if DISK_ENABLED and DISK_DIR:
        try:
            _disk_load_index()
            _disk_prune()
        except Exception:  # noqa: BLE001
            _log.info("seg disk cache unavailable", exc_info=True)
    return info()


def _clamp_int(value, lo: int, hi: int, default: int) -> int:
    try:
        return max(lo, min(hi, int(float(value))))
    except (TypeError, ValueError):
        return default


def _clamp_float(value, lo: float, hi: float, default: float) -> float:
    try:
        return max(lo, min(hi, float(value)))
    except (TypeError, ValueError):
        return default


def _evict_cache() -> None:
    now = time.time()
    for k in list(_cache):
        if now - _cache[k][0] > CACHE_TTL:
            _cache.pop(k, None)
    while len(_cache) > CACHE_MAX:
        _cache.popitem(last=False)
    total = sum(len(v[3]) for v in _cache.values())
    while total > CACHE_BYTES_MAX and len(_cache) > 1:
        _k, _v = _cache.popitem(last=False)
        total -= len(_v[3])
    _startup_urls.intersection_update(_cache)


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
            _prev[u] = (now, prev)
            _prev.move_to_end(u)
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


def window_of(url: str, count=None) -> list[str]:
    """返回紧随 url 之后的最多 count 个上游 URL（按播放顺序）。"""
    if not url or not ENABLED:
        return []
    try:
        n = LOOKAHEAD if count is None else int(count)
    except (TypeError, ValueError):
        n = LOOKAHEAD
    n = max(0, min(8, n))
    out: list[str] = []
    seen = {url}
    cur = url
    while len(out) < n:
        nxt = next_of(cur)
        if not nxt or nxt in seen:
            break
        seen.add(nxt)
        out.append(nxt)
        cur = nxt
    return out


def put(url: str, status: int, headers: dict, body: bytes, *, startup=False) -> bool:
    """写入预取结果；超过条数/字节上限按最旧淘汰。"""
    if not ENABLED or not url or not body:
        return False
    _cache[url] = (time.time(), int(status), dict(headers or {}), bytes(body))
    _cache.move_to_end(url)
    _startup_urls.discard(url)
    if startup:
        _startup_urls.add(url)
    _evict_cache()
    _notify(url, True)
    if _prefetched and _prefetched % 20 == 0:
        _log.info("seg prefetch stats next=%d cached=%d hits=%d misses=%d "
                  "prefetched=%d inflight=%d", len(_next), len(_cache), _hits,
                  _misses, _prefetched, len(_inflight))
    return True


def take(url: str):
    """普通分片取后即删，点播首片保留一次重播机会；过期返回 None。"""
    global _hits, _misses
    if not ENABLED or not url:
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
    if not ENABLED:
        return False
    hit = _cache.get(url)
    if hit and time.time() - hit[0] <= CACHE_TTL:
        return True
    return disk_ready(url)


def try_begin(url: str) -> bool:
    """同一分片只允许一个预取在飞，避免播放器并发切换时重复回源。"""
    if not ENABLED or not url or url in _inflight or ready(url):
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


def trim(level: int = 1) -> int:
    """memguard 回调：内存紧张时清过期并丢弃最旧的一半/四分之三。

    只裁可重新拉取的预取池，不动在途任务、顺序表与加密参数表。"""
    factor = 4 if int(level) >= 2 else 2
    dropped = 0
    now = time.time()
    for k in list(_cache):
        if now - _cache[k][0] > CACHE_TTL:
            _cache.pop(k, None)
            dropped += 1
    max_items = max(1, CACHE_MAX // factor)
    while len(_cache) > max_items:
        _cache.popitem(last=False)
        dropped += 1
    max_bytes = max(1, CACHE_BYTES_MAX // factor)
    total = sum(len(v[3]) for v in _cache.values())
    while total > max_bytes and _cache:
        _k, _v = _cache.popitem(last=False)
        total -= len(_v[3])
        dropped += 1
    _startup_urls.intersection_update(_cache)
    return dropped


def _disk_key(url: str) -> str:
    return hashlib.sha256(str(url or "").encode("utf-8")).hexdigest()


def _disk_paths(url: str) -> tuple[str, str]:
    key = _disk_key(url)
    base = os.path.join(DISK_DIR, key[:2])
    return os.path.join(base, key + ".bin"), os.path.join(base, key + ".meta")


def _disk_load_index() -> None:
    global _disk_index, _disk_bytes, _disk_loaded_dir
    if not DISK_ENABLED or not DISK_DIR:
        return
    with _disk_lock:
        if _disk_loaded_dir == DISK_DIR and _disk_index:
            return
        _disk_index = OrderedDict()
        _disk_bytes = 0
        _disk_loaded_dir = DISK_DIR
        try:
            for root, _dirs, files in os.walk(DISK_DIR):
                for name in files:
                    if not name.endswith(".meta"):
                        continue
                    mp = os.path.join(root, name)
                    try:
                        meta = json.loads(open(mp, "r", encoding="utf-8").read())
                        url = str(meta.get("url") or "")
                        if not url:
                            continue
                        bp = mp[:-5] + ".bin"
                        if not os.path.isfile(bp):
                            continue
                        size = int(os.path.getsize(bp) or 0)
                        ts = float(meta.get("ts") or 0)
                        _disk_index[url] = (ts, size, bp)
                        _disk_bytes += size
                    except Exception:  # noqa: BLE001
                        continue
        except Exception:  # noqa: BLE001
            _disk_index = OrderedDict()


def _disk_remove_locked(url: str) -> None:
    global _disk_bytes
    hit = _disk_index.pop(url, None)
    if not hit:
        return
    _disk_bytes = max(0, _disk_bytes - int(hit[1] or 0))
    try:
        os.remove(hit[2])
        os.remove(hit[2][:-4] + ".meta")
    except OSError:
        pass


def _disk_prune() -> None:
    global _disk_bytes
    if not DISK_ENABLED or not DISK_DIR:
        return
    _disk_load_index()
    now = time.time()
    removed = 0
    with _disk_lock:
        for url, (ts, _size, _path) in list(_disk_index.items()):
            if now - ts > DISK_TTL:
                _disk_remove_locked(url)
                removed += 1
        while _disk_bytes > DISK_BYTES_MAX and _disk_index:
            url = next(iter(_disk_index))
            _disk_remove_locked(url)
            removed += 1
    if removed:
        _log.info("seg disk cache pruned=%d bytes=%d", removed, _disk_bytes)


def disk_ready(url: str) -> bool:
    if not DISK_ENABLED or not url or not DISK_DIR:
        return False
    _disk_load_index()
    with _disk_lock:
        hit = _disk_index.get(url)
        if not hit:
            return False
        if time.time() - hit[0] > DISK_TTL:
            _disk_remove_locked(url)
            return False
        return os.path.isfile(hit[2])


def _disk_put_sync(url: str, status: int, headers: dict, body: bytes) -> bool:
    global _disk_bytes
    if not DISK_ENABLED or not DISK_DIR or not url or not body:
        return False
    _disk_load_index()
    bp, mp = _disk_paths(url)
    try:
        os.makedirs(os.path.dirname(bp), exist_ok=True)
        with _disk_lock:
            prev = _disk_index.get(url)
            if prev:
                _disk_bytes = max(0, _disk_bytes - int(prev[1] or 0))
            tmp_bin = bp + ".tmp"
            with open(tmp_bin, "wb") as fh:
                fh.write(body)
                fh.flush()
            os.replace(tmp_bin, bp)
            meta = {"url": url, "ts": time.time(), "status": int(status or 200),
                    "headers": dict(headers or {}), "size": len(body)}
            tmp_meta = mp + ".tmp"
            with open(tmp_meta, "w", encoding="utf-8") as fh:
                json.dump(meta, fh, ensure_ascii=False)
            os.replace(tmp_meta, mp)
            _disk_index.pop(url, None)
            _disk_index[url] = (meta["ts"], len(body), bp)
            _disk_bytes += len(body)
        if _disk_bytes > DISK_BYTES_MAX:
            _disk_prune()
        return True
    except Exception:  # noqa: BLE001
        _log.info("seg disk put failed", exc_info=True)
        return False


async def disk_put(url: str, status: int, headers: dict, body: bytes) -> bool:
    if not DISK_ENABLED or not url or not body:
        return False
    try:
        return await asyncio.to_thread(_disk_put_sync, url, status, headers, body)
    except Exception:  # noqa: BLE001
        return False


def _disk_get_sync(url: str):
    if not DISK_ENABLED or not url or not DISK_DIR:
        return None
    _disk_load_index()
    with _disk_lock:
        hit = _disk_index.get(url)
        if not hit:
            return None
        if time.time() - hit[0] > DISK_TTL:
            _disk_remove_locked(url)
            return None
        try:
            mp = hit[2][:-4] + ".meta"
            meta = json.loads(open(mp, "r", encoding="utf-8").read())
            body = open(hit[2], "rb").read()
        except Exception:  # noqa: BLE001
            _disk_remove_locked(url)
            return None
    return int(meta.get("status") or 200), dict(meta.get("headers") or {}), body


async def disk_get(url: str):
    if not DISK_ENABLED or not url:
        return None
    try:
        return await asyncio.to_thread(_disk_get_sync, url)
    except Exception:  # noqa: BLE001
        return None


def chain_root(url: str) -> str:
    """沿分片链反向找首个分片，用于整集预取只发起一次。"""
    cur = str(url or "")
    if not cur:
        return ""
    seen = {cur}
    for _ in range(_EPISODE_HARD_MAX + 8):
        hit = _prev.get(cur)
        if not hit:
            break
        if time.time() - hit[0] > _NEXT_TTL:
            break
        nxt = hit[1]
        if not nxt or nxt in seen:
            break
        seen.add(nxt)
        cur = nxt
    return cur


def episode_window(url: str, limit=None) -> list[str]:
    """当前分片之后整集剩余分片（磁盘池模式），0/None=不设人工上限。"""
    if not DISK_ENABLED or not EPISODE_ENABLED or not url:
        return []
    try:
        n = EPISODE_LIMIT if limit is None else int(limit)
    except (TypeError, ValueError):
        n = EPISODE_LIMIT
    n = max(0, min(_EPISODE_HARD_MAX, n))
    out: list[str] = []
    seen = {url}
    cur = url
    while len(out) < (n or _EPISODE_HARD_MAX):
        nxt = next_of(cur)
        if not nxt or nxt in seen:
            break
        seen.add(nxt)
        out.append(nxt)
        cur = nxt
    return out


def disk_stats() -> dict:
    _disk_load_index()
    with _disk_lock:
        return {"enabled": bool(DISK_ENABLED), "dir": DISK_DIR,
                "cached": len(_disk_index), "bytes": _disk_bytes,
                "max_bytes": DISK_BYTES_MAX, "ttl": DISK_TTL,
                "episode": bool(EPISODE_ENABLED), "episode_limit": EPISODE_LIMIT}


def info() -> dict:
    return {"enabled": bool(ENABLED), "next": len(_next), "cached": len(_cache),
            "inflight": len(_inflight), "hits": _hits, "misses": _misses,
            "prefetched": _prefetched, "dec": len(_dec),
            "waiters": sum(len(v) for v in _waiters.values()),
            "bytes": sum(len(v[3]) for v in _cache.values()),
            "lookahead": LOOKAHEAD, "concurrency": CONCURRENCY,
            "cache_ttl": CACHE_TTL, "cache_max": CACHE_MAX,
            "cache_mb": round(CACHE_BYTES_MAX / (1024 * 1024), 1),
            "disk": disk_stats()}


def clear() -> None:
    """测试用：清空所有状态。"""
    global _hits, _misses, _prefetched
    _next.clear()
    _prev.clear()
    _cache.clear()
    _startup_urls.clear()
    _inflight.clear()
    _dec.clear()
    _waiters.clear()
    _hits = _misses = _prefetched = 0
