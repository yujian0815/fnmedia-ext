"""内存预算与缓存裁剪（面向 1G/2G 小内存机器）。

设计约束（与 AGENTS.md 的秒播底线一致）：
- 只裁「可重建的缓存 / 冷启动快照」，不动播放路径上的在途请求、清单、分片；
- 预算由物理内存或 cgroup 上限推导，可用 FNM_MEM_LIMIT_MB 显式覆盖；
- 采用注册式回调：各模块把 trim 交给这里，看门狗在超过软限时调用；
- 所有函数都必须便宜、可在任意线程调用（看门狗是普通线程）。
"""
from __future__ import annotations

import gc
import os
import threading
import time

_LOCK = threading.RLock()
_TRIMS: dict[str, "callable"] = {}
_WATCH: dict = {"thread": None, "stop": False, "last": 0.0, "trims": 0}
_LOG = None
# 看门狗轮询间隔。原 30s 在 catalog 刷新这类瞬时涨内存的场景下，会让占用先
# 冲到 MemoryHigh 再裁剪；缩到 10s 更早介入，且空转开销只有几毫秒。
DEFAULT_WATCH_INTERVAL = 10.0


def _log() -> None:
    global _LOG
    if _LOG is None:
        import logging
        _LOG = logging.getLogger("memguard")
    return _LOG


# ------------------------------------------------------------------ 机器容量
def _meminfo_mb() -> int:
    try:
        with open("/proc/meminfo", encoding="ascii") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) // 1024
    except Exception:
        pass
    return 0


def _cgroup_dir() -> str:
    """本进程所在的 cgroup 目录（v2 一级层级；读不到退回根目录）。"""
    try:
        with open("/proc/self/cgroup", encoding="ascii") as f:
            for line in f:
                parts = line.strip().split(":", 2)
                if len(parts) == 3 and parts[0] == "0" and parts[1] == "":
                    rel = parts[2].strip("/")
                    base = "/sys/fs/cgroup"
                    return os.path.join(base, rel) if rel else base
    except Exception:
        pass
    return "/sys/fs/cgroup"


def _read_mb(path: str) -> int:
    try:
        with open(path, encoding="ascii") as f:
            raw = f.read().strip()
    except Exception:
        return 0
    if not raw or raw == "max":
        return 0
    try:
        val = int(raw)
    except ValueError:
        return 0
    return val // (1024 * 1024) if val > 0 else 0


def _cgroup_mb() -> int:
    """cgroup v2/v1 的内存上限；无限制或读不到返回 0。

    必须读「本进程所在」的 cgroup：服务被 systemd 加了 MemoryMax 之后，
    根 cgroup 仍是 max，只有自己的 memory.max 才反映真实上限。
    """
    root = _cgroup_dir()
    for path in (os.path.join(root, "memory.max"),
                 "/sys/fs/cgroup/memory.max"):
        val = _read_mb(path)
        if val:
            return val
    for path in (os.path.join(root, "memory/memory.limit_in_bytes"),):
        try:
            with open(path, encoding="ascii") as f:
                val = int(f.read().strip())
            # v1 用 9223372036854771712 表示“无限制”
            if 0 < val < (1 << 50):
                return val // (1024 * 1024)
        except Exception:
            pass
    return 0


def _cgroup_usage_mb() -> int:
    root = _cgroup_dir()
    for path in (os.path.join(root, "memory.current"),
                 "/sys/fs/cgroup/memory.current"):
        val = _read_mb(path)
        if val:
            return val
    try:
        with open(os.path.join(root, "memory/memory.usage_in_bytes"),
                  encoding="ascii") as f:
            return int(f.read().strip()) // (1024 * 1024)
    except Exception:
        pass
    return 0


def limit_mb() -> int:
    """本插件可用的内存上限（MB）。FNM_MEM_LIMIT_MB 优先。"""
    env = os.environ.get("FNM_MEM_LIMIT_MB", "").strip()
    if env.isdigit() and int(env) > 0:
        return int(env)
    total = _meminfo_mb()
    cg = _cgroup_mb()
    if cg and (not total or cg < total):
        total = cg
    return total or 2048


def rss_mb(pid: int | None = None) -> int:
    try:
        with open(f"/proc/{pid or os.getpid()}/status", encoding="ascii") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) // 1024
    except Exception:
        pass
    return 0


def usage_mb() -> int:
    """优先用 cgroup 当前占用（含子进程），读不到退化为自身 RSS。"""
    cg = _cgroup_usage_mb()
    return cg or rss_mb()


def tier() -> str:
    lim = limit_mb()
    if lim <= 1100:
        return "tiny"          # 1G 级机器
    if lim <= 2000:
        return "small"         # 2G 级机器
    return "normal"


# 各档预算（MB 或条数）。dense/page 是估算的 JSON 体量，不是 RSS。
_BUDGETS = {
    "tiny": {"dense_mb": 28, "page_mb": 10, "cache_mb": 12,
             "java_xmx_mb": 96, "resident": 1, "node_heap_mb": 64,
             "search_items": 120, "agg_items": 160},
    "small": {"dense_mb": 56, "page_mb": 20, "cache_mb": 28,
              "java_xmx_mb": 128, "resident": 2, "node_heap_mb": 96,
              "search_items": 240, "agg_items": 320},
    "normal": {"dense_mb": 128, "page_mb": 40, "cache_mb": 56,
               "java_xmx_mb": 256, "resident": 4, "node_heap_mb": 192,
               "search_items": 480, "agg_items": 800},
}


def budget(key: str, default=None):
    """取某档预算。key 允许带或不带 _mb 后缀（dense / dense_mb 等价），
    显式环境变量 FNM_<KEY>_MB 优先，条数类键忽略环境变量。"""
    raw = str(key)
    base = raw[:-3] if raw.endswith("_mb") else raw
    tier_budgets = _BUDGETS[tier()]
    val = tier_budgets.get(base + "_mb", tier_budgets.get(base, default))
    env = os.environ.get("FNM_" + base.upper() + "_MB", "").strip()
    if env.isdigit() and int(env) > 0 and isinstance(val, int) and "items" not in base:
        return int(env)
    return val


def soft_mb() -> int:
    """软限：超过就该裁缓存了。留出 20% 给播放/清单等不可裁部分。"""
    return max(64, int(limit_mb() * 0.8))


def hard_mb() -> int:
    return max(96, int(limit_mb() * 0.95))


def target_mb() -> int:
    """裁剪目标线：超过它就该动手裁缓存。

    soft/hard 是 cgroup 上限的比例，问题在于「上限」本身可能远大于本服务的合理
    占用（例如 31G 机器给 2G 上限），于是缓存可以涨到 1.2G 才触发裁剪。目标线
    按上限的一半估算并夹在 280-1400MB，可用 FNM_MEM_TARGET_MB 覆盖。
    """
    env = os.environ.get("FNM_MEM_TARGET_MB", "").strip()
    if env.isdigit() and int(env) > 0:
        return int(env)
    return max(280, min(1400, int(limit_mb() * 0.5)))


def _level_for(used: int, target: int) -> int:
    """达到目标线裁 1 次；超过 15% 时激进裁（0 表示不用裁）。"""
    if target <= 0:
        return 0
    if used >= int(target * 1.15):
        return 2
    if used >= target:
        return 1
    return 0


def _trace_top(n: int = 12) -> list[str]:
    """调试用：按类型统计堆里最大的对象（FNM_MEM_TRACE=1 时在裁剪后打印）。

    只在排查「裁完缓存 RSS 仍然不降」时开启；正常路径绝不调用。
    """
    import sys

    try:
        import gc as _gc
        objs = _gc.get_objects()
    except Exception:
        return []
    agg: dict[str, list[int]] = {}
    for ob in objs:
        try:
            name = type(ob).__name__
            size = sys.getsizeof(ob)
        except Exception:
            continue
        slot = agg.get(name)
        if slot is None:
            slot = agg[name] = [0, 0]
        slot[0] += 1
        slot[1] += size
    ranked = sorted(agg.items(), key=lambda kv: kv[1][1], reverse=True)[:n]
    return [f"{k}: {v[0]} 个 / {v[1] // (1024 * 1024)}MB" for k, v in ranked]


def _release_os() -> None:
    """把刚释放的堆页还给系统（glibc malloc_trim；非 glibc/异常时忽略）。

    只清缓存不 trim 时 RSS 只涨不落，小内存机器上仍会被 cgroup 记满。
    """
    try:
        import ctypes

        libc = ctypes.CDLL("libc.so.6")
        libc.malloc_trim(0)
    except Exception:
        pass


# ------------------------------------------------------------------ 注册/裁剪
def register(name: str, fn) -> None:
    with _LOCK:
        _TRIMS[str(name)] = fn


def trim(level: int = 1) -> dict:
    """调用所有已注册的裁剪回调。level=2 更激进（丢更多缓存）。"""
    with _LOCK:
        items = list(_TRIMS.items())
    out: dict[str, object] = {}
    for name, fn in items:
        try:
            out[name] = fn(int(level))
        except TypeError:
            try:
                out[name] = fn()
            except Exception as exc:  # 缓存裁剪失败不能影响主流程
                out[name] = f"err:{exc}"
        except Exception as exc:
            out[name] = f"err:{exc}"
    try:
        gc.collect()
    except Exception:
        pass
    _release_os()
    return out


def _check_once() -> tuple[int, int, int]:
    """做一次内存检查并按需裁剪，返回 (level, used, after)。"""
    used = usage_mb()
    target = target_mb()
    level = _level_for(used, target)
    if not level:
        return 0, used, used
    res = trim(level)
    after = usage_mb()
    with _LOCK:
        _WATCH["trims"] += 1
        _WATCH["last_used"] = after
    if level >= 2:
        _log().warning("内存 %sMB ≥ 目标线 %sMB，已激进裁剪缓存（%sMB）：%s",
                       used, target, after, res)
    else:
        _log().info("内存 %sMB ≥ 目标线 %sMB，已裁剪缓存（%sMB）：%s",
                    used, target, after, res)
    if os.environ.get("FNM_MEM_TRACE") == "1":
        try:
            _log().info("堆内最大类型：%s", "; ".join(_trace_top()))
        except Exception:
            pass
    return level, used, after


def check_now() -> int:
    """在刷新/建库等已知会涨内存的长任务里主动触发一次检查，返回裁剪等级。"""
    try:
        level, _, _ = _check_once()
        return int(level)
    except Exception:
        return 0


def _watch_loop(interval: float) -> None:
    stall = 0
    while not _WATCH["stop"]:
        time.sleep(max(2.0, float(interval) * (1 + min(3, stall))))
        try:
            level, used, after = _check_once()
            if not level:
                stall = 0
                continue
            # 裁完没回落说明占用不在可裁缓存里：拉长间隔，避免每 30s 空跑。
            stall = stall + 1 if after >= used - 8 and level >= 2 else 0
        except Exception:
            pass


def start_watchdog(interval: float = DEFAULT_WATCH_INTERVAL) -> None:
    with _LOCK:
        if _WATCH["thread"] is not None and _WATCH["thread"].is_alive():
            return
        _WATCH["stop"] = False
        th = threading.Thread(target=_watch_loop, args=(interval,),
                              name="memguard", daemon=True)
        _WATCH["thread"] = th
        th.start()


def stop_watchdog() -> None:
    _WATCH["stop"] = True


def describe() -> dict:
    return {"tier": tier(), "limit_mb": limit_mb(), "soft_mb": soft_mb(),
            "hard_mb": hard_mb(), "target_mb": target_mb(), "usage_mb": usage_mb(),
            "rss_mb": rss_mb(), "budgets": dict(_BUDGETS[tier()]),
            "trims": _WATCH["trims"],
            "registered": sorted(_TRIMS)}
