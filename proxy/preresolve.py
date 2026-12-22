"""非直放线有界预解析（墙前 1–2 张，后台、单飞、失败静默）。

背景：线路墙预热（第十节）只覆盖直放 m3u8 卡；解析/跳转/心魔等非直放线
点开后才串行走「解析分享页/跳转 → 真实地址 → 清单」，是起播慢的大头。
2026-12-22 用户明确授权扩大到非直放线有界预解析，本模块是该授权的落地，
边界如下（与 docs/PLAYBACK_BASELINE.md 第十一节一致）：

* 只对墙当前页顺序里最靠前的 ``MAX_CARDS`` 张非直放卡预解析，后台任务，
  绝不阻塞出墙；全局并发 ``MAX_CONCURRENT``、单卡总超时 ``TIMEOUT``、
  同 key 冷却 ``COOLDOWN``、单飞去重。
* 只缓存解析结果（真实地址等白名单字段，内存、TTL ``CACHE_TTL``、有界
  ``CACHE_MAX``），点开时 ``apply_cached`` 复用；不改变选线/竞速/清单/
  分片语义，不预取首片，不落盘。
* 安全红线：网盘类（pan 标记、PanSou/小雅虚拟线、分享链接）**永不**
  预解析——转存有账号副作用，预检也可能触发登录态刷新；T4 已有自己的
  后台探测，同样排除。需要登录态的步骤不预执行。
* 私有模块（Guard/DRPY/CatVod/Python Spider 等不在公开克隆）通过
  ``register_resolver(kind, fn, side_effect_free=True)`` 接入：fn 必须是
  无副作用的纯解析（不转存、不登录、不写状态）、可被取消、失败返回
  None；未注册或未声明无副作用的 kind 永不预解析（默认拒绝）。
* 开关：配置 ``wall_preresolve_enabled``（默认开，理由见 app 侧注释）；
  环境变量 ``FNM_DISABLE_PRERESOLVE=1`` 一票关闭；unittest 默认关闭
  （``FNM_PRERESOLVE_IN_TESTS=1`` 可在测试中开启），避免单测打真实网络。
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys
import time
from collections import OrderedDict

_log = logging.getLogger("fnmedia.preresolve")

MAX_CARDS = 2            # 每面墙最多预解析的非直放卡数
MAX_CONCURRENT = 2       # 全局并发上限（不占满事件循环/连接池）
TIMEOUT = 10.0           # 单卡解析总超时（秒），超时静默放弃
COOLDOWN = 60.0          # 同 key 两次预解析最小间隔（秒）
CACHE_TTL = 90.0         # 解析结果缓存时长（秒，短于清单 120s，防签名过期）
CACHE_MAX = 128          # 缓存条目上限

# 解析结果白名单字段：只允许这些字段进缓存/被复用，杜绝把私有状态带进点击路径。
_RESULT_FIELDS = ("url", "headers", "m3u8", "redirect", "resolve", "xinmo",
                  # 私有解析器可用这些字段清除自身标记，避免点击路径重复解析
                  "guard", "drpy", "catvod", "spider_src", "pyspider", "xsrc")

# 永不预解析的线路名前缀（网盘虚拟线/小雅/T4/烧录）。
_NEVER_LINE_PREFIXES = ("builtin-pansou::", "builtin-xiaoya::", "xiaoya::",
                        "pan-", "t4-", "burn-")
# 私有解析线标记 → kind；必须有注册的无副作用解析器才允许预解析。
_PRIVATE_FLAGS = (("guard", "guard"), ("drpy", "drpy"), ("catvod", "catvod"),
                  ("spider_src", "spider"), ("pyspider", "pyspider"),
                  ("xsrc", "xsrc"))
_PRIVATE_LINE_PREFIXES = (("guard-", "guard"), ("drpy-", "drpy"),
                          ("catvod-", "catvod"), ("spider-", "spider"),
                          ("pyspider-", "pyspider"))

_resolvers: dict[str, object] = {}
_cache: "OrderedDict[str, tuple[float, str, dict]]" = OrderedDict()
_inflight: set[str] = set()
_last_at: dict[str, float] = {}
_sem: "asyncio.Semaphore | None" = None
_tasks: set = set()
_stats = {"scheduled": 0, "completed": 0, "failed": 0, "timeout": 0,
          "cache_hits": 0, "skipped": 0}


def enabled(config_enabled: bool = True) -> bool:
    """总开关：环境变量一票关闭 > 配置开关 > unittest 默认关闭。"""
    if os.environ.get("FNM_DISABLE_PRERESOLVE"):
        return False
    if not config_enabled:
        return False
    if "unittest" in sys.modules and \
            os.environ.get("FNM_PRERESOLVE_IN_TESTS") != "1":
        return False
    return True


def register_resolver(kind: str, fn, *, side_effect_free: bool = False) -> bool:
    """私有模块接入点。必须显式声明无副作用，否则拒绝注册。

    fn 签名：``async fn(cand: dict, request) -> dict | None``，cand 是线路
    目标的副本；返回解析后的字段 dict（至少含 http(s) ``url``），失败/不
    适用返回 None。fn 不得转存、登录、写状态；必须能被 asyncio 取消。
    """
    if not kind or fn is None or not side_effect_free:
        _log.warning("preresolve resolver %r refused: side_effect_free "
                     "must be explicitly True", kind)
        return False
    _resolvers[str(kind)] = fn
    return True


def registered_resolver(kind: str):
    return _resolvers.get(str(kind or ""))


def classify(cand: dict) -> str | None:
    """判定一张卡是否可预解析，返回 kind 或 None（不可/不需要）。

    网盘/T4/烧录恒 None；私有线仅当对应 kind 已注册无副作用解析器时
    返回 kind；公开解析线（xinmo/redirect/resolve）直接返回 kind；
    直放线返回 None（已有墙预热覆盖，不重复）。
    """
    if not isinstance(cand, dict) or not cand.get("url"):
        return None
    if cand.get("pan") or cand.get("t4") or cand.get("_pansou_manual") \
            or cand.get("_xiaoya_manual") or cand.get("_burn_manual"):
        return None
    line = str(cand.get("line") or "")
    if line.startswith(_NEVER_LINE_PREFIXES):
        return None
    for flag, kind in _PRIVATE_FLAGS:
        if cand.get(flag):
            return kind if kind in _resolvers else None
    for prefix, kind in _PRIVATE_LINE_PREFIXES:
        if line.startswith(prefix):
            return kind if kind in _resolvers else None
    if cand.get("xinmo"):
        return "xinmo"
    if cand.get("redirect"):
        return "redirect"
    if cand.get("resolve"):
        return "resolve"
    return None


def _extract_fields(resolved: dict, orig_url: str) -> dict | None:
    """从解析后的目标副本提取白名单字段；地址没变或非 http(s) 视为无结果。"""
    if not isinstance(resolved, dict):
        return None
    url = str(resolved.get("url") or "")
    if not url.startswith(("http://", "https://")) or url == orig_url:
        return None
    fields = {k: resolved[k] for k in _RESULT_FIELDS if k in resolved}
    fields["url"] = url
    if isinstance(fields.get("headers"), dict):
        fields["headers"] = dict(fields["headers"])
    return fields


def cache_put(key: str, orig_url: str, fields: dict) -> None:
    _cache[key] = (time.time(), orig_url, dict(fields))
    _cache.move_to_end(key)
    while len(_cache) > CACHE_MAX:
        _cache.popitem(last=False)


def cache_get(key: str, orig_url: str) -> dict | None:
    hit = _cache.get(key)
    if not hit:
        return None
    ts, saved_orig, fields = hit
    if saved_orig != orig_url or time.time() - ts >= CACHE_TTL:
        _cache.pop(key, None)
        return None
    _cache.move_to_end(key)
    return dict(fields)


def apply_cached(cand: dict, key: str) -> bool:
    """点击路径复用：缓存命中且原始地址一致时把解析结果写回 cand。

    只在 cand 仍带待解析标记（xinmo/redirect/resolve 或私有标记）时生效；
    未命中返回 False，调用方走原解析流程，语义不变。
    """
    if not isinstance(cand, dict) or not key:
        return False
    fields = cache_get(key, str(cand.get("url") or ""))
    if not fields:
        return False
    cand.update(fields)
    _stats["cache_hits"] += 1
    return True


def _semaphore() -> asyncio.Semaphore:
    global _sem
    if _sem is None:
        _sem = asyncio.Semaphore(MAX_CONCURRENT)
    return _sem


def schedule(candidates, resolver, *, config_enabled: bool = True) -> int:
    """后台有界预解析。candidates: [(key, cand)]（已按墙序排好）。

    resolver: ``async resolver(kind, cand_copy) -> dict | None``，返回解析
    后的目标副本（或字段 dict）。最多取前 ``MAX_CARDS`` 张可预解析卡；
    已缓存/在途/冷却中的卡占用名额但不重复发起（不滑向后面的卡）。
    返回实际发起数。任何异常静默，绝不阻塞/影响出墙。
    """
    if not enabled(config_enabled) or not candidates or resolver is None:
        return 0
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return 0
    now = time.time()
    started = 0
    taken = 0
    for key, cand in candidates:
        if taken >= MAX_CARDS:
            break
        kind = classify(cand)
        if kind is None or not key:
            continue
        taken += 1
        orig_url = str(cand.get("url") or "")
        if cache_get(key, orig_url) is not None or key in _inflight:
            _stats["skipped"] += 1
            continue
        last = _last_at.get(key)
        if last and now - last < COOLDOWN:
            _stats["skipped"] += 1
            continue
        _last_at[key] = now
        if len(_last_at) > 300:
            for old in list(_last_at)[:100]:
                _last_at.pop(old, None)
        _inflight.add(key)
        _stats["scheduled"] += 1
        started += 1
        task = asyncio.create_task(
            _run_one(key, kind, dict(cand), orig_url, resolver))
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)
    return started


async def _run_one(key, kind, cand, orig_url, resolver) -> None:
    t0 = time.monotonic()
    try:
        async with _semaphore():
            resolved = await asyncio.wait_for(
                resolver(kind, cand), timeout=TIMEOUT)
        fields = _extract_fields(resolved, orig_url)
        if fields:
            cache_put(key, orig_url, fields)
            _stats["completed"] += 1
            _log.info("preresolve ok kind=%s key=%s ms=%d",
                      kind, key, int((time.monotonic() - t0) * 1000))
        else:
            _stats["failed"] += 1
    except asyncio.TimeoutError:
        _stats["timeout"] += 1
        _log.info("preresolve timeout kind=%s key=%s", kind, key)
    except Exception:  # noqa: BLE001 预解析失败静默降级，点击走原流程
        _stats["failed"] += 1
        _log.debug("preresolve failed kind=%s key=%s", kind, key,
                   exc_info=True)
    finally:
        _inflight.discard(key)


def stats() -> dict:
    return dict(_stats, cache_size=len(_cache), inflight=len(_inflight))


def reset_for_tests() -> None:
    _cache.clear()
    _inflight.clear()
    _last_at.clear()
    _resolvers.clear()
    for k in _stats:
        _stats[k] = 0
