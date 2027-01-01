"""海报响应缓存（内存 LRU + state 磁盘 + ETag/304）。

海报代理原先每次请求都回源图床；海报墙滚动/重进会重复拉同一批图片。
这里缓存最终响应字节（已含角标/横幅裁切），内存命中同步返回；磁盘
读取只走独立 2 线程池，磁盘写与索引防抖合并，绝不占用 asyncio 默认
线程池（DNS/连接共用那个池）。

缓存只是加速层：任何异常都当作未命中，不影响回源与占位回退。
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

_INDEX_DEBOUNCE = 2.0
_SNIFF_HEAD = 16


def _etag(data: bytes) -> str:
    return '"' + hashlib.blake2b(data, digest_size=12).hexdigest() + '"'


def sniff_image_type(data: bytes) -> str:
    head = data[:_SNIFF_HEAD]
    if head[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return ""


class PosterStore:
    """线程/事件循环安全的双层海报缓存。

    内存层只由事件循环线程读写；磁盘层由独立双线程执行器读写。
    """

    def __init__(self, directory=None, *, mem_max_items: int = 800,
                 mem_max_bytes: int = 64 * 1024 * 1024,
                 disk_max_files: int = 6000,
                 disk_max_bytes: int = 640 * 1024 * 1024):
        self._dir = Path(directory) if directory else None
        self._mem: "OrderedDict[str, tuple[str, bytes, str]]" = OrderedDict()
        self._mem_bytes = 0
        self._mem_max_items = int(mem_max_items)
        self._mem_max_bytes = int(mem_max_bytes)
        self._disk_max_files = int(disk_max_files)
        self._disk_max_bytes = int(disk_max_bytes)
        self._exec = ThreadPoolExecutor(max_workers=2, thread_name_prefix="poster-store")
        self._disk_lock = threading.Lock()
        self._index: dict[str, tuple[int, float, str]] | None = None
        self._dirty = False
        self._timer: "threading.Timer | None" = None
        self._pending: set[str] = set()
        self._hits_mem = 0
        self._hits_disk = 0
        self._misses = 0
        self._writes = 0

    # ---------- 内存层 ----------
    def _mem_get(self, key: str):
        rec = self._mem.get(key)
        if rec is None:
            return None
        self._mem.move_to_end(key)
        self._hits_mem += 1
        return rec

    def _mem_put(self, key: str, ctype: str, data: bytes, etag: str) -> None:
        old = self._mem.pop(key, None)
        if old is not None:
            self._mem_bytes -= len(old[1])
        self._mem[key] = (ctype, data, etag)
        self._mem_bytes += len(data)
        while (len(self._mem) > self._mem_max_items
               or self._mem_bytes > self._mem_max_bytes) and self._mem:
            _, drop = self._mem.popitem(last=False)
            self._mem_bytes -= len(drop[1])
        self._mem_bytes = max(0, self._mem_bytes)

    def memory_get(self, key: str):
        """仅查内存（供列表预热/诊断，不触发磁盘 IO）。"""
        return self._mem_get(key)

    def stats(self) -> dict:
        total = self._hits_mem + self._hits_disk + self._misses
        return {"hits_mem": self._hits_mem, "hits_disk": self._hits_disk,
                "misses": self._misses, "writes": self._writes,
                "hit_rate": round((self._hits_mem + self._hits_disk) / total, 4)
                if total else None,
                "mem_items": len(self._mem), "mem_bytes": self._mem_bytes}

    def clear_memory(self) -> None:
        self._mem.clear()
        self._mem_bytes = 0

    # ---------- 磁盘层 ----------
    @staticmethod
    def _fname(key: str) -> str:
        return hashlib.sha1(key.encode("utf-8", "replace")).hexdigest()

    def _disk_path(self, fname: str) -> Path:
        return self._dir / (fname + ".bin")

    def _ensure_index(self) -> dict[str, tuple[int, float, str]]:
        """必须在 _disk_lock 内调用。"""
        if self._index is not None:
            return self._index
        index: dict[str, tuple[int, float, str]] = {}
        if self._dir is not None:
            try:
                raw = json.loads((self._dir / "index.json").read_text("utf-8"))
                if isinstance(raw, dict):
                    for fn, meta in raw.items():
                        try:
                            size, at, ct = int(meta[0]), float(meta[1]), str(meta[2])
                        except Exception:
                            continue
                        if len(fn) == 40 and all(c in "0123456789abcdef" for c in fn):
                            index[fn] = (size, at, ct)
            except Exception:
                index = {}
        self._index = index
        return index

    def _disk_get_sync(self, key: str):
        if self._dir is None:
            return None
        fname = self._fname(key)
        with self._disk_lock:
            index = self._ensure_index()
            meta = index.get(fname)
        if meta is None:
            return None
        try:
            data = self._disk_path(fname).read_bytes()
        except OSError:
            with self._disk_lock:
                self._ensure_index().pop(fname, None)
                self._dirty = True
            return None
        if not data:
            return None
        ctype = meta[2] or sniff_image_type(data) or "image/jpeg"
        return ctype, data, _etag(data)

    def _disk_put_sync(self, key: str, ctype: str, data: bytes) -> None:
        if self._dir is None:
            return
        fname = self._fname(key)
        tmp = self._dir / (fname + ".tmp")
        dst = self._disk_path(fname)
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            tmp.write_bytes(data)
            os.replace(tmp, dst)
        except Exception:
            try:
                tmp.unlink()
            except OSError:
                pass
            return
        with self._disk_lock:
            index = self._ensure_index()
            now = time.time()
            index[fname] = (len(data), now, ctype)
            self._writes += 1
            self._prune_locked(index)
            self._dirty = True
            self._schedule_index_locked()

    def _prune_locked(self, index: dict) -> None:
        if len(index) <= self._disk_max_files and sum(v[0] for v in index.values()) <= self._disk_max_bytes:
            return
        items = sorted(index.items(), key=lambda kv: kv[1][1])
        total = sum(v[0] for v in index.values())
        i = 0
        while items and (len(index) > self._disk_max_files or total > self._disk_max_bytes):
            fn, meta = items[i]
            i += 1
            index.pop(fn, None)
            total -= int(meta[0] or 0)
            try:
                self._disk_path(fn).unlink()
            except OSError:
                pass

    def _schedule_index_locked(self) -> None:
        if self._timer is not None:
            try:
                if self._timer.is_alive():
                    return
            except Exception:
                pass
        self._timer = threading.Timer(_INDEX_DEBOUNCE, self._flush_index_soon)
        self._timer.daemon = True
        self._timer.start()

    def _flush_index_soon(self) -> None:
        with self._disk_lock:
            self._timer = None
            if not self._dirty:
                return
            index = self._ensure_index()
            payload = {fn: [int(v[0]), float(v[1]), str(v[2])] for fn, v in index.items()}
            self._dirty = False
        self._write_index(payload)

    def _write_index(self, payload: dict) -> None:
        if self._dir is None:
            return
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            tmp = self._dir / "index.json.tmp"
            tmp.write_text(json.dumps(payload, separators=(",", ":")), "utf-8")
            os.replace(tmp, self._dir / "index.json")
        except Exception:
            pass

    def flush_index(self) -> None:
        with self._disk_lock:
            self._timer = None
            if not self._dirty:
                return
            index = self._ensure_index()
            payload = {fn: [int(v[0]), float(v[1]), str(v[2])] for fn, v in index.items()}
            self._dirty = False
        self._write_index(payload)

    # ---------- 异步 API ----------
    async def get(self, key: str):
        hit = self._mem_get(key)
        if hit is not None:
            return hit
        if self._dir is None:
            self._misses += 1
            return None
        import asyncio
        loop = asyncio.get_running_loop()
        try:
            rec = await loop.run_in_executor(self._exec, self._disk_get_sync, key)
        except Exception:
            rec = None
        if rec is None:
            self._misses += 1
            return None
        ctype, data, etag = rec
        self._hits_disk += 1
        self._mem_put(key, ctype, data, etag)
        return (ctype, data, etag)

    def put_memory(self, key: str, ctype: str, data: bytes,
                   etag: str = "") -> str:
        tag = etag or _etag(data)
        self._mem_put(key, ctype, data, tag)
        return tag

    def schedule_put(self, key: str, ctype: str, data: bytes,
                     etag: str = "") -> None:
        """写内存后异步落盘；同 key 在途写去重。etag 可由调用方复用。"""
        self.put_memory(key, ctype, data, etag)
        if self._dir is None:
            return
        with self._disk_lock:
            fname = self._fname(key)
            if fname in self._pending:
                return
            self._pending.add(fname)

        def _job():
            try:
                self._disk_put_sync(key, ctype, data)
            finally:
                with self._disk_lock:
                    self._pending.discard(fname)

        try:
            self._exec.submit(_job)
        except Exception:
            with self._disk_lock:
                self._pending.discard(fname)

    def stats(self) -> dict:
        with self._disk_lock:
            index = self._ensure_index() if self._dir is not None else {}
            disk_files = len(index)
            disk_bytes = sum(v[0] for v in index.values())
        return {"mem_items": len(self._mem), "mem_bytes": self._mem_bytes,
                "disk_files": disk_files, "disk_bytes": disk_bytes,
                "hits_mem": self._hits_mem, "hits_disk": self._hits_disk,
                "misses": self._misses, "writes": self._writes}

    def close(self) -> None:
        try:
            t = self._timer
            if t is not None:
                t.cancel()
                self._timer = None
        except Exception:
            pass
        try:
            self._exec.shutdown(wait=True, cancel_futures=False)
        except Exception:
            pass
        try:
            self.flush_index()
        except Exception:
            pass
