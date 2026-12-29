#!/usr/bin/env python3
"""插件服务进程组资源监控（CPU / 内存 / 进程明细）。

优先读取 systemd service 的 cgroup v2 统计；无法确认专属 cgroup 时回退到
当前进程及其子孙进程树。采样只读取 /proc 与 cgroup 文件，不依赖 psutil，
不记录命令行，避免把启动参数中的凭据带进管理接口。
"""
from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path

_PROC = Path("/proc")
_CGROUP_ROOT = Path("/sys/fs/cgroup")
_CGROUP_UNIT = "fnmedia-ext.service"
SAMPLE_SECONDS = 0.25
MAX_BASELINE_AGE = 15.0
_LAST = None


def reset_cache() -> None:
    """丢弃上次采样基准（测试与进程重启后调用）。"""
    global _LAST
    _LAST = None


def _read_text(path) -> str:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except Exception:
        return ""


def _int_or_none(raw: str):
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return None


def _service_cgroup():
    """返回当前插件的 systemd 服务 cgroup 目录；非专属服务返回 None。"""
    configured = (os.environ.get("FNM_RESOURCE_CGROUP") or "").strip()
    if configured:
        p = Path(configured)
        if (p / "cgroup.procs").exists():
            return p
    rel = ""
    for line in _read_text(_PROC / "self" / "cgroup").splitlines():
        parts = line.split(":", 2)
        if len(parts) == 3 and parts[0] == "0":
            rel = parts[2].strip()
            break
    if not rel or rel == "/":
        return None
    unit = rel.rstrip("/").rsplit("/", 1)[-1]
    if not (unit == _CGROUP_UNIT or unit.startswith("fnmedia-ext-")
            or unit.startswith("fnmedia-ext@")):
        return None
    p = _CGROUP_ROOT / rel.lstrip("/")
    return p if (p / "cgroup.procs").exists() else None


def _cgroup_pids(cg: Path) -> set[int]:
    pids: set[int] = set()
    try:
        files = [cg / "cgroup.procs"] + sorted(cg.rglob("cgroup.procs"))
    except Exception:
        files = [cg / "cgroup.procs"]
    seen = set()
    for f in files:
        if f in seen:
            continue
        seen.add(f)
        for line in _read_text(f).splitlines():
            try:
                pids.add(int(line.strip()))
            except ValueError:
                pass
    return pids


def _cgroup_cpu_seconds(cg: Path, pids: set[int]) -> float:
    for line in _read_text(cg / "cpu.stat").splitlines():
        if line.startswith("usage_usec "):
            try:
                return float(line.split()[1]) / 1_000_000.0
            except (IndexError, ValueError):
                break
    return _pids_cpu_seconds(pids)


def _cgroup_memory(cg: Path) -> dict:
    cur = _int_or_none(_read_text(cg / "memory.current"))
    peak = _int_or_none(_read_text(cg / "memory.peak"))
    raw_max = _read_text(cg / "memory.max").strip()
    max_bytes = None if raw_max in ("", "max") else _int_or_none(raw_max)
    anon = file_cache = None
    for line in _read_text(cg / "memory.stat").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] == "anon":
            anon = _int_or_none(parts[1])
        elif len(parts) == 2 and parts[0] == "file":
            file_cache = _int_or_none(parts[1])
    return {
        "cgroup_current_bytes": cur,
        "cgroup_peak_bytes": peak,
        "cgroup_max_bytes": max_bytes,
        "cgroup_anon_bytes": anon,
        "cgroup_file_bytes": file_cache,
    }


def _proc_stat(pid: int):
    raw = _read_text(_PROC / str(pid) / "stat")
    rp = raw.rfind(")")
    if rp < 0:
        return None
    rest = raw[rp + 2:].split()
    if len(rest) < 13:
        return None
    try:
        return {"state": rest[0], "ppid": int(rest[1]),
                "utime": int(rest[11]), "stime": int(rest[12])}
    except ValueError:
        return None


def _clock_ticks() -> int:
    try:
        return int(os.sysconf("SC_CLK_TCK"))
    except Exception:
        return 100


def _pids_cpu_seconds(pids: set[int]) -> float:
    ticks = _clock_ticks()
    total = 0
    for pid in pids:
        st = _proc_stat(pid)
        if st:
            total += st["utime"] + st["stime"]
    return total / float(ticks or 100)


def _proc_rss(pid: int) -> int:
    for line in _read_text(_PROC / str(pid) / "status").splitlines():
        if line.startswith("VmRSS:"):
            try:
                return int(line.split()[1]) * 1024
            except (IndexError, ValueError):
                return 0
    return 0


def _proc_role(pid: int, comm: str) -> str:
    cmd = _read_text(_PROC / str(pid) / "cmdline").replace("\0", " ").lower()
    if "supervise.py" in cmd:
        return "接管守护"
    if "webui_gateway.py" in cmd:
        return "桌面网关"
    if "danmu_api" in cmd or "danmaku" in cmd:
        return "弹幕服务"
    if "uvicorn" in cmd and ("app:app" in cmd or "proxy" in cmd):
        return "主应用"
    if "uvicorn" in cmd:
        return "服务进程"
    return "插件进程"


def _process_rows(pids: set[int]) -> list[dict]:
    rows = []
    for pid in sorted(pids):
        st = _proc_stat(pid)
        if not st or st["state"] == "Z":
            continue
        comm = _read_text(_PROC / str(pid) / "comm").strip() or "?"
        rows.append({"pid": pid, "role": _proc_role(pid, comm),
                     "name": comm, "rss_bytes": _proc_rss(pid)})
    rows.sort(key=lambda r: (-r["rss_bytes"], r["pid"]))
    return rows


def _ancestor_chain() -> list[int]:
    chain = []
    pid = os.getpid()
    seen = set()
    while pid > 1 and pid not in seen:
        seen.add(pid)
        chain.append(pid)
        st = _proc_stat(pid)
        if not st:
            break
        pid = st["ppid"]
    return chain


def _plugin_root_pid() -> int:
    for pid in _ancestor_chain():
        cmd = _read_text(_PROC / str(pid) / "cmdline").replace("\0", " ")
        if "supervise.py" in cmd:
            return pid
    return os.getpid()


def _tree_pids(root: int) -> set[int]:
    children: dict[int, list[int]] = {}
    try:
        entries = [p for p in _PROC.iterdir() if p.name.isdigit()]
    except Exception:
        return {root}
    for entry in entries:
        st = _proc_stat(int(entry.name))
        if st:
            children.setdefault(st["ppid"], []).append(int(entry.name))
    out: set[int] = set()
    stack = [root]
    while stack:
        pid = stack.pop()
        if pid in out:
            continue
        out.add(pid)
        stack.extend(children.get(pid, []))
    return out


def _host_memory() -> tuple[int, int]:
    total = avail = 0
    for line in _read_text(_PROC / "meminfo").splitlines():
        if line.startswith("MemTotal:"):
            total = _int_or_none(line.split()[1]) or 0
        elif line.startswith("MemAvailable:"):
            avail = _int_or_none(line.split()[1]) or 0
    return total * 1024, avail * 1024


def _host_cores() -> int:
    try:
        return max(1, int(os.cpu_count() or 1))
    except Exception:
        return 1


def _loadavg() -> list[float]:
    try:
        return [round(float(x), 2) for x in _read_text(_PROC / "loadavg").split()[:3]]
    except Exception:
        return []


def _collect() -> dict:
    cg = _service_cgroup()
    cg_mem = {}
    if cg is not None:
        source = "cgroup"
        pids = _cgroup_pids(cg)
        rows = _process_rows(pids)
        cpu_seconds = _cgroup_cpu_seconds(cg, pids)
        cg_mem = _cgroup_memory(cg)
    else:
        source = "process_tree"
        root = _plugin_root_pid()
        pids = _tree_pids(root)
        rows = _process_rows(pids)
        cpu_seconds = _pids_cpu_seconds({int(r["pid"]) for r in rows})
    total, avail = _host_memory()
    return {
        "t": time.monotonic(),
        "source": source,
        "cpu_seconds": cpu_seconds,
        "processes": rows,
        "rss_bytes": sum(int(r.get("rss_bytes") or 0) for r in rows),
        "host_total_bytes": total,
        "host_avail_bytes": avail,
        "host_cores": _host_cores(),
        "host_loadavg": _loadavg(),
        **cg_mem,
    }


async def sample() -> dict:
    """采样一次资源占用；首次/间隔过久时用短窗口即时采样。"""
    global _LAST
    cur = _collect()
    prev = _LAST
    age = (cur["t"] - prev["t"]) if prev is not None else None
    if age is None or age < 0.2 or age > MAX_BASELINE_AGE:
        await asyncio.sleep(max(0.01, SAMPLE_SECONDS))
        prev = cur
        cur = _collect()
    dt = max(1e-6, cur["t"] - prev["t"])
    dcpu = max(0.0, cur["cpu_seconds"] - prev["cpu_seconds"])
    cores = dcpu / dt
    host_cores = max(1, int(cur.get("host_cores") or 1))
    cpu_percent = cores / host_cores * 100.0
    _LAST = cur
    rss = int(cur.get("rss_bytes") or 0)
    total = int(cur.get("host_total_bytes") or 0)
    processes = cur.get("processes") or []
    return {
        "source": cur.get("source") or "process_tree",
        "sampled_at": round(time.time(), 3),
        "sample_seconds": round(dt, 2),
        "cpu": {
            "percent": round(cpu_percent, 4),
            "cores": round(cores, 4),
            "host_cores": host_cores,
            "total_seconds": round(float(cur.get("cpu_seconds") or 0), 1),
        },
        "memory": {
            "rss_bytes": rss,
            "percent": round((rss / total * 100.0) if total else 0.0, 2),
            "host_total_bytes": total,
            "host_available_bytes": int(cur.get("host_avail_bytes") or 0),
            "cgroup_current_bytes": cur.get("cgroup_current_bytes"),
            "cgroup_peak_bytes": cur.get("cgroup_peak_bytes"),
            "cgroup_max_bytes": cur.get("cgroup_max_bytes"),
            "cgroup_anon_bytes": cur.get("cgroup_anon_bytes"),
            "cgroup_file_bytes": cur.get("cgroup_file_bytes"),
        },
        "process_count": len(processes),
        "processes": [
            {"pid": int(p.get("pid") or 0),
             "role": str(p.get("role") or "插件进程"),
             "name": str(p.get("name") or ""),
             "rss_bytes": int(p.get("rss_bytes") or 0)}
            for p in processes
        ],
        "host": {
            "cores": host_cores,
            "memory_total_bytes": total,
            "memory_available_bytes": int(cur.get("host_avail_bytes") or 0),
            "loadavg": cur.get("host_loadavg") or [],
        },
    }
