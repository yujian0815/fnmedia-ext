#!/usr/bin/env python3
"""订阅注册与有界自动刷新（LibreTV 语义，独立实现）。

- 周期按订阅各自 refresh_days；0 = 纯手动。
- 单次最多 5 个、并发 2、连续失败 3 次后暂停自动刷新。
- 拉取/解析失败只记录错误，不删除旧源；手动成功一次清除失败计数。
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path

_STATE = Path(__file__).resolve().parent.parent / "state" / "subscriptions.json"
_REFRESH_TASK: asyncio.Task | None = None


def _load() -> dict:
    try:
        if _STATE.exists():
            data = json.loads(_STATE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data.get("subscriptions") or {}
    except Exception:
        pass
    return {}


def _save(items: dict) -> None:
    _STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = _STATE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"subscriptions": items}, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    tmp.replace(_STATE)


def _days(value) -> int:
    try:
        return max(0, min(365, int(value))
        )
    except (TypeError, ValueError):
        return 1


def register(url: str, *, name: str = "", refresh_days=1,
             lines: list | None = None, kind: str = "") -> dict:
    """登记/更新一个订阅；lines 为本次解析出的线路快照（管理页展示用）。

    每条线路都会写入稳定指纹 fp（名称 + 地址/键），用于跨订阅去重与逐条管理。
    created 只在首次登记时写一次，去重时「先添加的订阅保留」按它排序。
    """
    url = str(url or "").strip()
    if not url:
        return {}
    items = _load()
    old = items.get(url) or {}
    keep = _prepare_lines(lines) if isinstance(lines, list) else \
        _prepare_lines(old.get("lines") or [])
    keep_blocked = [str(x) for x in (old.get("blocked") or []) if str(x)]
    keep_blocked_ids = [str(x) for x in (old.get("blocked_ids") or []) if str(x)]
    rec = {"url": url, "name": name or old.get("name", ""),
           "refresh_days": _days(refresh_days if refresh_days is not None
                                  else old.get("refresh_days", 1)),
           "created": int(old.get("created") or time.time()),
           "last_sync": int(time.time()), "fail_streak": 0, "last_error": "",
           "kind": kind or old.get("kind", ""),
           "blocked": keep_blocked,
           "blocked_ids": keep_blocked_ids,
           "lines": keep}
    items[url] = rec
    _save(items)
    return rec


def get(url: str) -> dict:
    return _load().get(str(url or "").strip()) or {}


def update(url: str, *, name=None, refresh_days=None, url_new=None) -> dict:
    """修改订阅名称/刷新周期/地址；地址变更时搬移记录键。"""
    url = str(url or "").strip()
    items = _load()
    rec = items.get(url)
    if rec is None:
        return {}
    if name is not None:
        rec["name"] = str(name)[:80]
    if refresh_days is not None:
        rec["refresh_days"] = _days(refresh_days)
        rec["fail_streak"] = 0
        rec["last_error"] = ""
    target = str(url_new or "").strip()
    if target and target != url:
        if target in items:
            raise ValueError("目标订阅地址已存在")
        items.pop(url, None)
        rec["url"] = target
        items[target] = rec
    items[rec["url"]] = rec
    _save(items)
    return rec


def remove(url: str) -> dict:
    """删除订阅记录（不动物理源；调用方按需清理线路）。"""
    url = str(url or "").strip()
    items = _load()
    rec = items.pop(url, None)
    if rec is not None:
        _save(items)
    return rec or {}


def set_refresh_days(url: str, days) -> dict:
    items = _load()
    rec = items.get(url) or {"url": url, "last_sync": 0, "fail_streak": 0,
                             "last_error": ""}
    rec["refresh_days"] = _days(days)
    rec["fail_streak"] = 0
    rec["last_error"] = ""
    items[url] = rec
    _save(items)
    return rec


def list_subscriptions() -> list[dict]:
    return sorted(_load().values(), key=lambda x: x.get("url", ""))


def mark_success(url: str) -> None:
    items = _load()
    if url not in items:
        return
    items[url]["last_sync"] = int(time.time())
    items[url]["fail_streak"] = 0
    items[url]["last_error"] = ""
    _save(items)


def mark_failure(url: str, message: str) -> None:
    items = _load()
    if url not in items:
        return
    items[url]["fail_streak"] = int(items[url].get("fail_streak", 0)) + 1
    items[url]["last_error"] = str(message)[:300]
    _save(items)


def due(now: float | None = None, *, limit: int = 5) -> list[dict]:
    now = now or time.time()
    out = []
    for rec in list_subscriptions():
        days = int(rec.get("refresh_days") or 0)
        if days <= 0 or int(rec.get("fail_streak", 0)) >= 3:
            continue
        last = float(rec.get("last_sync") or 0)
        if not last or now - last >= days * 86400:
            out.append(rec)
    return out[:max(1, min(5, int(limit)))]


async def refresh_due(refresh_func, now: float | None = None) -> dict:
    targets = due(now)
    results = []
    cursor = 0

    async def worker():
        nonlocal cursor
        while cursor < len(targets):
            rec = targets[cursor]
            cursor += 1
            try:
                await refresh_func(rec["url"])
            except Exception as exc:  # noqa: BLE001
                mark_failure(rec["url"], str(exc))
                results.append({"url": rec["url"], "ok": False,
                                "error": str(exc)[:200]})
            else:
                mark_success(rec["url"])
                results.append({"url": rec["url"], "ok": True})

    await asyncio.gather(*[worker() for _ in range(min(2, len(targets) or 1))])
    return {"total": len(targets), "ok": sum(1 for r in results if r["ok"]),
            "results": results}


def start_scheduler(refresh_func) -> None:
    """服务启动时注册一次；后台标签页/离线语义由 fnOS 服务自身进程约束。"""
    global _REFRESH_TASK
    if _REFRESH_TASK and not _REFRESH_TASK.done():
        return

    async def loop():
        # 首启延迟 30 秒，避免与库预热/搜索争抢；周期检查每 15 分钟。
        await asyncio.sleep(30)
        while True:
            try:
                await refresh_due(refresh_func)
            except Exception:
                pass
            await asyncio.sleep(900)

    _REFRESH_TASK = asyncio.create_task(loop(), name="subscription-auto-refresh")
    return _REFRESH_TASK

# ---------------- 线路指纹 / 跨订阅去重 / 逐条管理 ----------------

def _norm(value) -> str:
    text = re.sub(r"\s+", "", str(value or "").strip().lower())
    return text.rstrip("/")


def line_fp(line: dict) -> str:
    """一条线路的稳定指纹：名称 + (API 或 key)。

    同一站点在两个订阅里名称与地址一致 → 同一指纹，可判定重复；
    不同站点共用同一个 jar（api=csp_XBPQ）但名称不同 → 指纹不同，不会误杀。
    """
    name = _norm(line.get("name"))
    api = str(line.get("api") or "").strip()
    # 共用同一 jar 的 csp_/xinmo/原生指向不是唯一标识：同 jar 下几十个站点
    # 的 api 完全一样，用它做指纹会把不同站点误判成重复。这类只按名称判重。
    if api.startswith(("csp_", "xinmo://", "guard-native://")):
        ident = ""
    else:
        ident = (_norm(api) or _norm(line.get("key"))
                 or _norm(line.get("source_id")))
    return f"{name}|{ident}" if ident else name


def _prepare_lines(lines: list) -> list[dict]:
    out: list[dict] = []
    for raw in lines or []:
        if not isinstance(raw, dict):
            continue
        line = dict(raw)
        line["fp"] = line.get("fp") or line_fp(line)
        line.setdefault("status", "disabled")
        line.setdefault("reason", "")
        out.append(line)
    return out


def replace_lines(url: str, lines: list) -> dict:
    items = _load()
    rec = items.get(str(url or "").strip())
    if rec is None:
        return {}
    rec["lines"] = _prepare_lines(lines)
    _save(items)
    return rec


def foreign_index(url: str, known_ids: set | None = None) -> dict[str, dict]:
    """其他订阅已占用的线路：fp -> {url, name}。

    known_ids 给出时跳过「源已不存在」的残留快照行，避免删源后仍阻碍导入。
    """
    out: dict[str, dict] = {}
    me = str(url or "").strip()
    for rec in list_subscriptions():
        if str(rec.get("url") or "") == me:
            continue
        owner = {"url": rec.get("url", ""), "name": rec.get("name", "")}
        for line in rec.get("lines") or []:
            if str(line.get("status") or "") == "duplicate":
                continue
            sid = str(line.get("source_id") or "")
            if known_ids is not None and sid and sid not in known_ids:
                continue
            out.setdefault(str(line.get("fp") or line_fp(line)), owner)
    return out


def dup_owner(line: dict, index: dict[str, dict]) -> dict | None:
    return index.get(line_fp(line))


def mark_duplicates(lines: list, index: dict[str, dict]) -> list[dict]:
    """把与更早订阅重复的线路标为 duplicate 并写清归属，返回重复项。"""
    dups: list[dict] = []
    for line in lines or []:
        owner = dup_owner(line, index)
        if not owner:
            continue
        line["status"] = "duplicate"
        line["reason"] = "与订阅「%s」重复，已剔除" % (
            owner.get("name") or owner.get("url") or "其他订阅")
        line["dup_of"] = owner
        dups.append(line)
    return dups


def dup_line(rec: dict, name: str, api: str = "", key: str = "",
             fmt: str = "") -> dict:
    """构造一条「因重复被剔除」的快照行（不再导入对应源）。"""
    line = {"name": str(name or key or api or "未命名")[:80],
            "api": str(api or ""), "format": fmt, "status": "duplicate",
            "reason": "", "source_id": "", "key": str(key or ""),
            "jar": False}
    line["fp"] = line_fp(line)
    return line


def set_line_state(url: str, fp: str, **fields) -> dict:
    """更新某条线路的状态（探活结果 / 启用状态 / 原因），按指纹定位。"""
    items = _load()
    rec = items.get(str(url or "").strip())
    if rec is None:
        return {}
    hit = None
    for line in rec.get("lines") or []:
        if str(line.get("fp") or line_fp(line)) == str(fp):
            line.update({k: v for k, v in fields.items() if v is not None})
            hit = dict(line)
            break
    if hit is not None:
        _save(items)
    return hit or {}


def find_line(url: str, fp: str) -> dict:
    for line in (get(url).get("lines") or []):
        if str(line.get("fp") or line_fp(line)) == str(fp):
            return dict(line)
    return {}


def block_line(url: str, fp: str, source_id: str = "") -> dict:
    """记住用户明确删除的线路指纹/源 ID，订阅刷新时不再自动导入该线路。"""
    items = _load()
    rec = items.get(str(url or "").strip())
    fp = str(fp or "").strip()
    sid = str(source_id or "").strip()
    if rec is None or (not fp and not sid):
        return {}
    blocked = [str(x) for x in (rec.get("blocked") or []) if str(x)]
    blocked_ids = [str(x) for x in (rec.get("blocked_ids") or []) if str(x)]
    changed = False
    if fp and fp not in blocked:
        blocked.append(fp)
        changed = True
    if sid and sid not in blocked_ids:
        blocked_ids.append(sid)
        changed = True
    if changed:
        rec["blocked"] = blocked
        rec["blocked_ids"] = blocked_ids
        _save(items)
    return rec


def blocked_fps(url: str) -> set[str]:
    rec = _load().get(str(url or "").strip()) or {}
    return {str(x) for x in (rec.get("blocked") or []) if str(x)}


def blocked_ids(url: str) -> set[str]:
    rec = _load().get(str(url or "").strip()) or {}
    return {str(x) for x in (rec.get("blocked_ids") or []) if str(x)}


def tidy_duplicates(known_ids: set | None = None) -> dict:
    """全库去重：按订阅创建时间先后，后出现的同名同地址线路标为重复。

    返回 {"marked": n, "by_url": {url: n}}；不改动源本身，调用方决定是否删源。
    """
    subs = sorted(list_subscriptions(),
                  key=lambda r: (int(r.get("created") or 0), str(r.get("url"))))
    seen: dict[str, dict] = {}
    marked: dict[str, int] = {}
    for rec in subs:
        owner_me = {"url": rec.get("url", ""), "name": rec.get("name", "")}
        for line in rec.get("lines") or []:
            if str(line.get("status") or "") == "duplicate":
                continue
            sid = str(line.get("source_id") or "")
            if known_ids is not None and sid and sid not in known_ids:
                continue
            fp = str(line.get("fp") or line_fp(line))
            owner = seen.get(fp)
            if owner is None:
                seen[fp] = owner_me
                continue
            line["status"] = "duplicate"
            line["reason"] = "与订阅「%s」重复，已剔除" % (
                owner.get("name") or owner.get("url") or "其他订阅")
            line["dup_of"] = owner
            key = str(rec.get("url") or "")
            marked[key] = marked.get(key, 0) + 1
    if marked:
        _save({str(r.get("url")): r for r in subs})
    return {"marked": sum(marked.values()), "by_url": marked}
