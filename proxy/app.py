#!/usr/bin/env python3
"""fnmedia-ext 主代理（FastAPI）。

链路：nginx(/v) -> 本代理(UDS) -> trim-media 官方后端(upstream UDS)
策略：
  - 搜索 GET /v/api/v1/search/list   透传本地结果 + 追加在线资源
  - 详情 GET /v/api/v1/item/<guid>   在线 guid 返回伪造详情
  - 播放 POST /play/info、GET /stream/list、POST /stream、POST /play/play
                                     在线 guid/media_guid 返回伪造链路
  - 流   GET /v/media/online/<mg>/*  HLS 代理（重写 m3u8 分片/密钥）
  - 海报 GET /v/online/poster        外站海报同源代理
  - 其余全部原样透传官方后端
"""
from __future__ import annotations

import asyncio
import functools
from concurrent.futures import ThreadPoolExecutor
import base64
import contextlib
from contextvars import ContextVar
import gzip
import hashlib
import importlib
import json
import math
import os
import random
import signal
import subprocess
import re
import stat as stat_module
import struct
import sys
import tempfile
import threading
import time
import urllib.parse
import zlib
from pathlib import Path
from types import SimpleNamespace

# 产品自己的时钟引用：测试用 `patch.object(appmod, "_clock", 桩)` 冻结它，
# 不许再 patch `appmod.time`（那就是 stdlib time 模块本身，会把 asyncio 的
# 定时器一起冻住 → sleep/wait_for 永不返回，实测全量可达 900s 被杀）。
_clock = SimpleNamespace(monotonic=time.monotonic, time=time.time)

# Guard DASH 预热钩子；私有 GUARD 构建块会注入真实实现，公开构建保持 None。
_GUARD_DASH_PROBE = None
_GUARD_LOGIN_PRESET = None

import httpx
from fastapi import FastAPI, Request, Response
from starlette.requests import ClientDisconnect
from fastapi.responses import (HTMLResponse, JSONResponse, RedirectResponse,
                               StreamingResponse, FileResponse)

import features
import store as storemod  # 模块级：状态/移除原因枚举的单一来源在 store.py
import netutil
import providers
import sourcehealth
import hls_short
import linepredict
import segprefetch
import t4
from t4_service import T4Service
from t4_media import T4Media
import t4_metadata
from t4_browser import T4Browser, LIB_GUID as T4_LIB_GUID, LIB_TITLE as T4_LIB_TITLE
import t4_wall  # T4 源接入二级线路墙（手动卡，探测在后台）
import client as clientmod
import live as livemod
import danmaku  # 弹幕可选组件（未安装时所有调用静默失败）
import danmaku_ui
import danmakuburn as dm_burn  # 弹幕烧录（预生成 HLS，按需、单并发）
import panqr
import inject as inj
import config as cfgmod
from config import config
import vlibs
import pyspiders as _pyspider
import fnusers
import hot as hotmod
from hot import hot_cache
import charts as chartmod
from charts import chart_cache
import chartbind
import catalog as catalogmod
from catalog import catalog
import history as histmod
from history import history
import marks as marksmod
from marks import marks
import updater
from store import (store, make_guid, media_guid, video_guid, is_online_guid,
                   season_guid, episode_guid, ep_media_guid, ep_video_guid)

# T4 运行时【懒加载】：导入期保持 None，绝不构造重型对象（T4Browser.__init__ 会读
# 节点状态文件并创建 asyncio.Semaphore，导入期构造既做磁盘 I/O 又有事件循环风险）。
# 仅当确实存在已启用的 T4 源、相关路由被调用时才按需创建，未启用 T4 时零开销，也保证
# CMS 共存契约：普通 CMS 请求路径永远不会实例化 T4 运行时。
t4_service = None
t4_media = None
t4_browser = None


def _get_t4_service():
    global t4_service
    if t4_service is None:
        t4_service = T4Service(store, config)
    return t4_service


def _get_t4_media():
    global t4_media
    if t4_media is None:
        t4_media = T4Media()
    return t4_media


def _get_t4_browser():
    global t4_browser
    if t4_browser is None:
        t4_browser = T4Browser(store, config)
    return t4_browser


def _t4_sources():
    if not config.get().get("t4_library_enabled", True):
        return []
    return [s for s in config.enabled_sources() if s.get("kind") == "t4"]


def _t4_node(guid):
    if not guid:
        return None
    if t4_browser is not None:
        return t4_browser.node(guid)
    # 尚未构造浏览器：仅当确实启用了 T4 源时才创建，避免普通 CMS 路径误实例化
    if not any(s.get("kind") == "t4" for s in config.enabled_sources()):
        return None
    return _get_t4_browser().node(guid)


UPSTREAM_SOCK = os.environ.get("FNMEDIA_UPSTREAM_SOCK",
                               "/var/run/trim_media_upstream.sock")
# 本服务自调用：网盘原画/转码播放地址、HLS 探测/改写等需要把根相对地址绝对化后
# 由本机再请求一次。默认走本应用接管的 unix socket（SELF_SOCK），与 nginx 对外
# 端口完全解耦——用户把飞牛影视改成任意非标准端口都不影响自调用（全端口兼容）。
# 仅当显式设置 FNM_SELF_BASE（TCP 回环基址）时才退回旧的 nginx TCP 自调用。
SELF_SOCK = os.environ.get("FNM_SELF_SOCK", "/var/run/trim_media.sock")
SELF_BASE = os.environ.get("FNM_SELF_BASE", "http://fnmedia.self")
_SELF_UDS = not os.environ.get("FNM_SELF_BASE")
_SELF_BRIDGE = {"base": "", "srv": None}  # ffmpeg 回环桥（惰性启动）
ONLINE_PREFIX = "/v/media/online"


def _self_url(url: str) -> str:
    """把本服务根相对地址绝对化为自调用地址；外站绝对地址原样返回。"""
    if url.startswith("/"):
        return SELF_BASE.rstrip("/") + url
    return url


def _is_self_url(url: str) -> bool:
    """是否本服务自调用地址（_self_url 产物）。外站地址返回 False。"""
    return isinstance(url, str) and url.startswith(SELF_BASE.rstrip("/") + "/")


def _self_or(client, req: Request, url: str):
    """自调用地址改走 unix socket 客户端（端口无关）；外站地址用原客户端。

    显式配置 FNM_SELF_BASE 时保持 TCP 回环（_SELF_UDS=False），原样走原客户端。
    """
    if _SELF_UDS and _is_self_url(url):
        return self_client(req)
    return client
_search_cache: dict[tuple[str, int, bool], tuple[float, SearchResult]] = {}
# Kept for extension compatibility; producer ownership lives in _AGG_INFLIGHT.
_search_inflight: dict[str, asyncio.Future] = {}
CACHE_TTL = 120
# One independent producer per (normalized query incl. trailing year, source
# epoch).  fast_only only bounds how long a caller waits; it never filters
# sources, so heavy/guard/T4 lines stay in the same fan-out and late joiners
# share it.  Only complete generations enter the authoritative 120s cache;
# partial generations are no-store and keep every successful source's cards.
_AGG_CACHE: dict[tuple[str, int, str], tuple[float, dict]] = {}
_AGG_INFLIGHT: dict[tuple[str, int, str], asyncio.Task] = {}
_AGG_PROGRESS: dict[tuple[str, int, str], dict] = {}
_AGG_SOURCE_EPOCH = 0
AGG_CACHE_TTL = 120
_AGG_CACHE_MAX = 800


def _cache_cap(key: str, fallback: int) -> int:
    """小内存机器的缓存条数上限（memguard 按档位给值，失败退回历史值）。"""
    try:
        import memguard
        val = int(memguard.budget(key, fallback))
        return val if val > 0 else fallback
    except Exception:
        return fallback


def trim_search_caches(level: int = 1) -> int:
    """memguard 回调：先清过期，再按条数上限丢最早的一半。

    只裁可重算的搜索结果缓存，绝不动在途请求、播放清单或线路记忆。
    """
    now = time.time()
    dropped = 0
    try:
        for key, (ts, _payload) in list(_search_cache.items()):
            if now - float(ts) >= CACHE_TTL:
                _search_cache.pop(key, None)
                dropped += 1
        for key, (ts, _data) in list(_AGG_CACHE.items()):
            if now - float(ts) >= AGG_CACHE_TTL:
                _AGG_CACHE.pop(key, None)
                dropped += 1
        cap = _cache_cap("search_items", _AGG_CACHE_MAX)
        if len(_search_cache) > cap:
            for old in list(_search_cache)[:max(1, len(_search_cache) - cap // 2)]:
                _search_cache.pop(old, None)
                dropped += 1
        acap = _cache_cap("agg_items", _AGG_CACHE_MAX)
        if len(_AGG_CACHE) > acap:
            for old in list(_AGG_CACHE)[:max(1, len(_AGG_CACHE) - acap // 2)]:
                _AGG_CACHE.pop(old, None)
                dropped += 1
    except Exception:
        return dropped
    return dropped
T4_STREAM_READY_BUDGET = 8.0
# 在线热门按内容拆成 4 个虚拟媒体库。guid 由固定串 md5 派生，保持稳定。
HOT_CATEGORIES = [
    ("movie",   "🌐在线电影", "Movie"),
    ("tv",      "🌐在线剧集", "TV"),
    ("anime",   "🌐在线动漫", "Mix"),
    ("variety", "🌐在线综艺", "Mix"),
]
HOT_LIB_GUIDS: dict[str, str] = {
    "movie":   "f4f27c311388d90f658670995a7fddb8",
    "tv":      "2a6937a71b652ea061a68456a72e69a8",
    "anime":   "5036a366ecfc047b4732b6bc2a39c3d8",
    "variety": "61d5d026ae7390a9f333b5d3a43ef5ff",
}
HOT_GUID_CAT = {g: c for c, g in HOT_LIB_GUIDS.items()}
# 兼容历史单库 guid：旧链接/旧缓存仍可打开，映射到剧集库。
HOT_LEGACY_GUID = "a110c1a0b1a04000900010000000f001"
HOT_DEFAULT_TITLE = "🌐在线热门"

# 真实榜单虚拟媒体库（方案 B：豆瓣周榜/推荐做展示，点击时按需搜源解析播放）。
CHART_LIB_GUIDS: dict[str, str] = {
    "movie":   "0b10d767319eb8cab9d99373ede48d0a",
    "tv":      "9e75c8f2616bd01851911eea649db367",
    "anime":   "18372cada44b72c305343c2bfcc026f0",
    "variety": "cb606d5f699560c630c97f7acc84f75b",
}
CHART_GUID_CAT = {g: c for c, g in CHART_LIB_GUIDS.items()}
# chart guid -> 已解析（挂载到 store）的可播放 brief
_chart_resolved: dict[str, dict] = {}
_chart_resolving: dict[str, asyncio.Future] = {}
# 秒进播放页时，榜单片可能尚未绑定；暂记 media_guid -> chart guid，
# 让播放页内的 stream/play/HLS 请求能找到同一个后台绑定任务，而不是漏给官方后端。
_PENDING_MEDIA_CHART: dict[str, str] = {}
# 已确认暂无可播源的榜单片：短时间内不要反复全网搜索（TTL 10 分钟）。
_CHART_FAILED_TS: dict[str, float] = {}
_CHART_FAILED_TTL = 10 * 60
# 快源未命中、慢源兜底仍在进行时的短冷却（秒）：避免反复压源站，但不把播放页锁死。
_CHART_FAST_MISS_TTL = 45.0
# 榜单绑定的聚合候选窗口：比全局搜索的 12 宽，避免兜底热榜长剧挤掉同名真片。
_CHART_BIND_MAXN = 60
# 失败等级：""=快源未命中(短冷却,慢源兜底中) / "dead"=快源+全源均确认无源(长冷却)
_CHART_FAIL_LEVEL: dict[str, str] = {}
# 正在跑“慢源兜底”的榜单 guid，避免对同一卡片重复起全源搜索
_CHART_SLOW_RUNNING: set[str] = set()
# 浏览热门库时的后台预解析并发上限（仅限流预取，播放触发的解析不限流）
_CHART_PREFETCH_SEM: "asyncio.Semaphore | None" = None


def _chart_cooldown_left(guid: str) -> float:
    """剩余冷却秒数：dead（快源+全源均无）按长 TTL，快源未命中按短 TTL。<=0 可重试。"""
    ts = _CHART_FAILED_TS.get(guid, 0)
    if not ts:
        return 0.0
    ttl = _CHART_FAILED_TTL if _CHART_FAIL_LEVEL.get(guid) == "dead" \
        else _CHART_FAST_MISS_TTL
    return ttl - (time.time() - ts)


def _chart_prefetch_sem() -> asyncio.Semaphore:
    global _CHART_PREFETCH_SEM
    if _CHART_PREFETCH_SEM is None:
        _CHART_PREFETCH_SEM = asyncio.Semaphore(6)
    return _CHART_PREFETCH_SEM

# 海量分类片库（方案 C：按资源站分类深翻，每类数千部，无限滚动）。
CATALOG_LIB_GUIDS: dict[str, str] = {
    "movie":   "e91dd7347a49dbd874fb8a0e78ad7ad7",
    "tv":      "196381f891d66a4de32f9032e8f244f3",
    "anime":   "97fc49015edcb20cc423658401711b6c",
    "variety": "cfff30730cffca2d1357e0c2b52fc2f5",
}
CATALOG_GUID_CAT = {g: c for c, g in CATALOG_LIB_GUIDS.items()}
# 一级细分类目录 guid 前缀：guid = 前缀 + 归一化细分类键（如 短剧/国产剧）。
# 浏览/卡片/权限闸门全部复用海量库机制，仅 L1 粒度变细。
CATALOG_FINE_PREFIX = "fnmedia-cat-lib:"


def fine_lib_guid(key: str) -> str:
    return CATALOG_FINE_PREFIX + key


def fine_lib_key(guid: str) -> str | None:
    g = str(guid or "")
    return g[len(CATALOG_FINE_PREFIX):] if g.startswith(CATALOG_FINE_PREFIX) else None

# —— 单源独立媒体库：每个启用 standalone 的源生成一张库卡片 ——
_STANDALONE_PREFIX = "fnmedia-standalone:"


def standalone_lib_guid(source_id: str) -> str:
    return hashlib.md5((_STANDALONE_PREFIX + source_id).encode()).hexdigest()


def standalone_source_of(lib_guid: str) -> str | None:
    """库 guid 反查 source_id；非独立库返回 None。"""
    if not lib_guid:
        return None
    for s in config.all_sources():
        if standalone_lib_guid(s["id"]) == lib_guid:
            return s["id"]
    return None


def standalone_sources_active() -> list[dict]:
    return [s for s in config.enabled_sources() if s.get("standalone")]


def _vkey_for_guid(guid: str) -> str | None:
    """虚拟库 guid → 稳定库键（含动态库现场反查）；非虚拟库返回 None。"""
    if not guid:
        return None
    if _t4_node(guid):
        return vlibs.K_T4
    k = vlibs.key_of_guid(guid)
    if k:
        return k
    sid = standalone_source_of(guid)
    if sid:
        return vlibs.make_key(vlibs.K_STANDALONE, sid)
    return None


def _viewer_can_open_lib(request: Request, guid: str) -> bool:
    """当前账号是否允许打开该虚拟库（隐藏/无权限返回 False）。非虚拟库恒 True。"""
    key = _vkey_for_guid(guid)
    if not key:
        return True
    return vlibs.account_can_see(fnusers.resolve(request), key)



def standalone_lib_name(src: dict) -> str:
    base = "📡" + (src.get("name") or src.get("id") or "")
    return base






def charts_enabled() -> bool:
    return bool(config.get().get("hot_library_enabled", True))


def catalog_enabled() -> bool:
    """海量四库独立开关（与热门榜单互不影响）。"""
    return bool(config.get().get("catalog_library_enabled", True))


_CATALOG_DIAG_AT = [0.0]


def _catalog_cms_sources() -> list[dict]:
    """可参与海量四库建库的源：只有苹果CMS接口的普通源。

    TVBox（guard/guard_native）、心魔（xinmo）、drpy、pyspider、T4 的 api 都不是
    苹果CMS接口，catalog.refresh_routes 的 cms_feed 必然失败，无从贡献分类路由。
    """
    out: list[dict] = []
    for s in config.enabled_sources():
        api = str(s.get("api") or "").strip()
        if not api.startswith(("http://", "https://")):
            continue  # xinmo:// / guard-native:// / 其它伪协议不是苹果CMS接口
        if (s.get("guard") or s.get("guard_native") or s.get("drpy")
                or s.get("xinmo") or s.get("pyspider") or s.get("xsrc")
                or s.get("spider_src") or s.get("kind") == "t4"):
            continue
        out.append(s)
    return out


def _catalog_tvbox_sources() -> list[dict]:
    """TVBox 类源（csp / 心魔）：会尝试建库，但分类页成功率低于苹果CMS。"""
    out: list[dict] = []
    for s in config.enabled_sources():
        api = str(s.get("api") or "")
        if (s.get("guard_native") or api.startswith("guard-native://")
                or s.get("xinmo") or api.startswith("xinmo://")):
            out.append(s)
    return out


def _catalog_diag() -> dict:
    """海量四库建库诊断：为什么影视里看不到四张库卡。"""
    st = catalog.status()
    prog = st.get("refresh") or {}
    cats = st.get("categories") or {}
    routes = sum(int((v or {}).get("routes") or 0) for v in cats.values())
    cms = _catalog_cms_sources()
    tvbox = _catalog_tvbox_sources()
    if routes:
        reason = ""
    elif prog.get("refreshing"):
        reason = ("正在建立分类路由（%s%%）：TVBox / csp / 心魔 / drpy 订阅源"
                  "不参与海量四库" % (prog.get("pct") or 0))
    elif not cms:
        reason = ("当前没有苹果CMS资源站；已尝试 %d 个 TVBox 源（csp / 心魔）"
                  "但它们的分类页不足以建库。海量四库主要依赖苹果CMS接口："
                  "请添加苹果CMS资源站，或在「资源站」页把单个站设为独立媒体库。"
                  % len(tvbox))
    else:
        reason = ("分类路由尚未建立（%d 个苹果CMS源）：%s。"
                  "可点「立即重建海量库」重试。"
                  % (len(cms), prog.get("error") or "资源站分类接口没有有效返回"))
    return {"cms_sources": len(cms), "tvbox_sources": len(tvbox),
            "routes": routes,
            "refreshing": bool(prog.get("refreshing")),
            "ok_cats": int(prog.get("ok_cats") or 0),
            "error": str(prog.get("error") or ""), "reason": reason}


def any_virtual_lib_enabled() -> bool:
    if charts_enabled() or catalog_enabled() or _t4_sources():
        return True
    return False


def _tv_compat_date(v) -> str:
    """TV/盒子端用严格日期解析：'2026' 年份会抛异常导致整页空白，补成完整日期。"""
    s = str(v or "").strip()
    if len(s) == 4 and s.isdigit():
        return f"{s}-01-01"
    return s


def _client_of(request: Request) -> clientmod.Client:
    """从请求 UA 解析客户端画像（TV/iOS/Android/Web）。"""
    return clientmod.parse_user_agent(request.headers.get("user-agent", ""))


def _tv_compat_card(row: dict) -> dict:
    """已废弃的单点规整，保留为兼容包装；新代码请用 client.normalize_card。"""
    return clientmod.normalize_card(
        row, clientmod.Client(kind=clientmod.TV, is_tv=True, strict_card=True))


def chart_card(item: dict) -> dict:
    """榜单条目 → 媒体库卡片（不解析播放；点击详情时才搜源）。"""
    def _chart_poster():
        # 已搜源绑定：海报烧网盘名/本片预测速度角标；未绑定用纯海报，避免列表期探测
        try:
            bound = store.get_title_by_guid(item["guid"])
            if bound:
                return _brief_poster_badged(bound)
        except Exception:
            pass
        return inj.poster_for_chart_item(item)
    cat = item["cat"]
    typ = "Movie" if cat == "movie" else "TV"
    year = item.get("year") or ""
    rating = item.get("rating") or 0
    tags = item.get("tags") or []
    overview = item.get("desc") or ("、".join(tags) if tags else "")
    title = item["title"]
    guid = item["guid"]
    row = {
        "guid": guid,
        # TV/盒子端(Flutter)列表模型要求 video_guid/path/runtime，缺失会整库“加载失败”；
        # 手机端较宽松。video_guid 与播放/详情接口用的 video_guid(guid) 保持一致。
        "video_guid": video_guid(guid),
        "path": "",
        "runtime": 0,
        "lan": "zh-CN",
        "imdb_id": "",
        "trim_id": "",
        "tv_title": "",
        "parent_guid": "",
        "parent_title": "",
        "title": title,
        "type": typ,
        "genres": tags[:3],
        "poster": _chart_poster(),
        "poster_width": 0,
        "poster_height": 0,
        "is_favorite": 0,
        "watched": 0,
        "watched_ts": 0,
        "vote_average": str(rating) if rating else "0",
        "media_stream": {"resolutions": None, "audio_type": None, "color_range_type": None},
        "release_date": year,
        "season_number": 0,
        "episode_number": 0,
        "air_date": year,
        "number_of_seasons": 1 if typ == "TV" else 0,
        "number_of_episodes": 0,
        "local_number_of_seasons": 0,
        "local_number_of_episodes": 0,
        # 未解析前乐观标记可播，保证卡片有播放入口；解析失败时详情页会提示暂无片源
        "can_play": 1,
        "status": "豆瓣热榜",
        "overview": overview[:500],
        "ancestor_guid": CHART_LIB_GUIDS[cat],
        "ancestor_name": chartmod.chart_cat_title(cat),
        "ancestor_category": chartmod.chart_cat_mdb(cat),
        "ts": 0,
        "duration": 0,
        "single_child_guid": "",
        "file_name": "",
    }
    return _vod_directory_card(row)


def prewarm_persist_mode() -> bool:
    """预热方式开关：
    True  = 方案B 持久化（绑定结果落盘，重启直接恢复，少重新搜源）；
    False = 方案A 实时（重启后启动任务现场 resolve，默认）。"""
    return str(config.get().get("prewarm_mode", "realtime")) == "persist"


def _persist_chart_binding(guid: str, bound: dict) -> None:
    """方案B：把榜单绑定结果落盘（仅持久化模式）。失败静默，不影响播放。"""
    try:
        if prewarm_persist_mode() and guid and bound:
            chartbind.bind_store.remember(guid, bound)
    except Exception:
        pass


def _restore_chart_bindings() -> int:
    """方案B：启动时从磁盘恢复榜单绑定到 store（返回恢复条数）。

    过期绑定也恢复进内存（避免冷点），但播放链若发现死链仍会重新 resolve；
    同时后台预热会对失效片刷新。"""
    try:
        if not prewarm_persist_mode():
            return 0
        restored = 0
        for cat, _t, _g in chartmod.CHART_CATEGORIES:
            for it in chart_cache.items(cat):
                guid = it.get("guid")
                if not guid or store.get_title_by_guid(guid):
                    continue
                brief = chartbind.bind_store.get(guid)
                if not brief:
                    continue
                if not _chart_binding_matches(guid, brief):
                    chartbind.bind_store.forget(guid)
                    continue
                b = dict(brief)
                b["guid"] = guid  # 确保挂到榜单卡片 guid
                try:
                    store.remember_merged([b])
                    restored += 1
                except Exception:
                    pass
        return restored
    except Exception:
        return 0


_CHART_VARIANT_SUFFIX_RE = re.compile(
    r"^(?:(?:普通话|国语|粤语|英语|日语|韩语|中字|中英双字|中文字幕|"
    r"hd|高清|超清|蓝光|完整版|未删减|正片)+)$", re.I)
# 资源站常见的“片名+年份/语言版本”后缀，如《美人余2026》《璀璨之城粤语》。
# 仅允许短的年份或语言/清晰度词，避免《突如其来》误匹配《突如其来的假期》。
_FOLDER_VARIANT_SUFFIX_RE = re.compile(
    r"^(?:(?:19|20)\d{2}|普通话|国语|粤语|英语|日语|韩语|中字|中英双字|"
    r"中文字幕|hd|高清|超清|蓝光|完整版|未删减|正片|版)+$", re.I)


# 目录卡名字里的平台噪声：只在白名单内剥离，避免把《【斗罗大陆】》这类真名剥掉。
_FOLDER_NOISE_TAGS = frozenset({
    "在线", "完结", "全集", "hd", "高清", "超清", "蓝光", "国语", "粤语",
    "中字", "独播", "热播", "新片", "推荐",
})
_FOLDER_NOISE_TAG_RE = re.compile(r"^\s*[【\[（(]\s*([^】\]）)]{1,8})\s*[】\]）)]\s*")
# 必须带分隔符 + 固定词；纯后缀（无分隔符）不剥，防止把片名本身当噪声。
_FOLDER_NOISE_SUFFIX_RE = re.compile(
    r"\s*[·・\-—_|/]\s*(?:全\s*\d+\s*集|全\s*\d+\s*季|\d+\s*集全|已完结|连载中|"
    r"更新至\s*\d*\s*[集期]?|完结)\s*$")
_FOLDER_NOISE_MATCHES = 0


def _folder_noise_hits() -> int:
    return _FOLDER_NOISE_MATCHES


def _folder_strip_noise_prefix(title: str) -> str | None:
    """剥掉白名单内的前置【在线】类标签；不匹配返回 None。"""
    match = _FOLDER_NOISE_TAG_RE.match(title or "")
    if not match:
        return None
    tag = match.group(1).strip().lower()
    if tag not in _FOLDER_NOISE_TAGS:
        return None
    rest = title[match.end():].strip()
    return rest or None


def _folder_strip_noise_suffix(title: str) -> str | None:
    """剥掉「·全51集 / ·已完结 / 更新至12集」类尾部噪声；剩余少于 2 个汉字则放弃。"""
    text = (title or "").strip()
    match = _FOLDER_NOISE_SUFFIX_RE.search(text)
    if not match:
        return None
    rest = text[:match.start()].strip()
    if len(re.findall(r"[\u4e00-\u9fff]", rest)) < 2:
        return None
    return rest


def _folder_title_variants(title: str) -> list[str]:
    """{原串, 去前缀标签, 去后缀噪声, 两者都去}；用于变体比较，绝不替换展示名。"""
    base = str(title or "").strip()
    variants: list[str] = []

    def _add(value: str | None) -> None:
        value = (value or "").strip()
        if value and value not in variants:
            variants.append(value)

    _add(base)
    prefixless = _folder_strip_noise_prefix(base)
    _add(prefixless)
    for candidate in (base, prefixless):
        if candidate:
            _add(_folder_strip_noise_suffix(candidate))
    return variants


def _folder_rank_variant(want_raw: str, want_year: str, name_raw: str,
                         brief_year: str) -> int:
    """单个变体组合的相关度；语义与原 `_folder_title_rank` 保持一致。"""
    want = _norm_title(want_raw)
    name = _norm_title(name_raw)
    if not want or not name:
        return 99
    if want_year and brief_year and want_year != brief_year:
        return 99
    suffix_year = re.search(r"(?:19|20)\d{2}\s*$", name_raw)
    if (name == want and want_year and suffix_year
            and suffix_year.group().strip() != want_year
            and _norm_title(name_raw[:suffix_year.start()]) == want):
        return 99
    if name == want:
        return 0
    if name.startswith(want):
        suffix = name[len(want):]
        if suffix and _FOLDER_VARIANT_SUFFIX_RE.fullmatch(suffix):
            return 1
    return 99


def _folder_title_rank(title: str, want_year: str, brief: dict) -> int:
    """二级目录绑定的片名相关度：对目标 × brief 的变体组合取最小 rank。

    目录卡名常带「【在线】」「·全51集」类平台噪声，而聚合 brief 是干净片名；
    变体比较只会让匹配变好，不会把原本能匹配的组合变坏。`_norm_title` 不动。
    """
    global _FOLDER_NOISE_MATCHES
    raw_want = str(title or "").strip()
    raw_name = str(brief.get("title") or "").strip()
    if not raw_want or not raw_name:
        return 99
    if not want_year:
        target_suffix_year = re.search(r"(?:19|20)\d{2}\s*$", raw_want)
        want_year = target_suffix_year.group().strip() if target_suffix_year else ""
    brief_year = str(brief.get("year") or "")
    want_variants = _folder_title_variants(raw_want)
    name_variants = _folder_title_variants(raw_name)
    best = 99
    for want_variant in want_variants:
        for name_variant in name_variants:
            best = min(best, _folder_rank_variant(want_variant, want_year,
                                                  name_variant, brief_year))
            if best == 0:
                if want_variant != raw_want or name_variant != raw_name:
                    _FOLDER_NOISE_MATCHES += 1
                return 0
    return best


def _folder_title_rank_legacy(title: str, want_year: str, brief: dict) -> int:
    """原实现保留为基线对照（测试用），生产只走变体版本。"""
    want = _norm_title(title)
    name = _norm_title(brief.get("title", ""))
    if not want or not name:
        return 99
    if not want_year:
        target_suffix_year = re.search(r"(?:19|20)\d{2}\s*$", str(title).strip())
        want_year = target_suffix_year.group().strip() if target_suffix_year else ""
    brief_year = str(brief.get("year") or "")
    if want_year and brief_year and want_year != brief_year:
        return 99
    raw_name = str(brief.get("title") or "").strip()
    suffix_year = re.search(r"(?:19|20)\d{2}\s*$", raw_name)
    if (name == want and want_year and suffix_year
            and suffix_year.group().strip() != want_year
            and _norm_title(raw_name[:suffix_year.start()]) == want):
        return 99
    if name == want:
        return 0
    if name.startswith(want):
        suffix = name[len(want):]
        if suffix and _FOLDER_VARIANT_SUFFIX_RE.fullmatch(suffix):
            return 1
    return 99


def _pick_folder_brief(title: str, want_year: str, briefs: list[dict]) -> dict | None:
    ranked = sorted(((_folder_title_rank(title, want_year, b), i, b)
                     for i, b in enumerate(briefs)), key=lambda x: (x[0], x[1]))
    return ranked[0][2] if ranked and ranked[0][0] < 99 else None


def _folder_year_conflict(title: str, want_year: str,
                          briefs: list[dict]) -> bool:
    """无年份目标遇到多个已知年份时必须拒绝绑定，不能猜测版本。"""
    target_year = _title_known_year(title, want_year)
    if target_year:
        return False
    years = {
        _title_known_year(str(b.get("title") or ""), str(b.get("year") or ""))
        for b in briefs
        if _folder_title_rank(title, want_year, b) < 99
        and _title_known_year(str(b.get("title") or ""), str(b.get("year") or ""))
    }
    return len(years) >= 2


def _folder_source_alias() -> dict[str, str]:
    """显示名 → 源 id 的唯一派生表（历史内置线路的归属解析用）。

    新线路的 key 前缀就是 ``source["id"]``（``_map_vod`` 用 ``provider=source["id"]``），
    不需要别名；早期内置卡（红果 Web 容器等）把显示名写进了前缀，删除/禁用源时
    若按字符串猜归属就会把它们误判成「源已消失」并清线。别名表从配置与
    ``hongguo_deploy`` 常量派生，绝不在本文件重复显示名字面量。
    """
    alias: dict[str, str] = {}
    try:
        for source in config.all_sources():
            sid = str(source.get("id") or "")
            name = str(source.get("name") or "").strip()
            if sid and name:
                alias.setdefault(name, sid)
    except Exception:  # noqa: BLE001 - 归属解析失败时退回原始前缀
        return alias
    try:
        import hongguo_deploy as _hg
        alias.setdefault(_hg.HONGGUO_SOURCE_NAME,
                         config.make_custom_id(_hg.RESOLVER_API))
    except Exception:  # noqa: BLE001 - 红果模块缺席时不影响其它归属
        pass
    return alias


def _folder_line_owner(line: str, alias: dict[str, str] | None = None,
                       known: set[str] | None = None) -> str | None:
    """把线路 key 解析成归属源 id；无法判定归属的内置线返回 None（永不清除）。

    ``known`` 是本代已知源 id（配置 + 本批 producer 源）：第三方/测试源的 id 未必
    带 ``custom_`` 前缀，只按形状判断会把合法线路判成“无法归属”而丢墙。
    """
    prefix = str(line).split("::", 1)[0]
    if not prefix:
        return None
    table = _folder_source_alias() if alias is None else alias
    if prefix in table:
        return table[prefix]
    if known and prefix in known:
        return prefix
    try:
        configured = {str(s.get("id") or "") for s in config.all_sources()}
    except Exception:  # noqa: BLE001
        configured = set()
    if configured:
        known = (known or set()) | configured
    if prefix in (known or set()) or _looks_like_source_id(prefix):
        return prefix
    # 无 id 形态、也不在配置里的历史内置线（如加密/dx150 线路）不归任何源管理。
    return None


def _looks_like_source_id(prefix: str) -> bool:
    """源 id 形态：ASCII 无空白（custom_*/builtin-*/t4:* 与测试桩 id 都在此列）。

    CJK/带括号的历史显示名不算 id，必须靠别名表映射，否则会被误当“源已删除”。
    """
    if not prefix or not prefix.isascii():
        return False
    return not any(ch.isspace() for ch in prefix) and "::" not in prefix


def _merge_folder_briefs(title: str, want_year: str,
                         briefs: list[dict], *,
                         reason_out: dict | None = None) -> dict | None:
    """合并同名且版本无歧义的线路；缺年份目标绝不跨多个已知年份猜测。

    ``reason_out`` 是取证出口：三个 ``return None`` 的成因事后无法反推，
    必须在函数内部当场记下（``merge_reason`` / ``rank_hist`` / 计数），
    否则 drop 行里的 ``merge_reason`` 会变成永远填 none 的死令牌。
    """
    target_year = _title_known_year(title, want_year)
    ranked = sorted(((_folder_title_rank(title, target_year, b), i, b)
                     for i, b in enumerate(briefs)), key=lambda x: (x[0], x[1]))
    _hist: dict[str, int] = {}
    _n_rank99 = 0
    _n_year_conflict = 0
    for rank, _index, _brief in ranked:
        key = "99" if rank >= 99 else str(rank)
        _hist[key] = _hist.get(key, 0) + 1
    matched = []
    for rank, _index, brief in ranked:
        if rank >= 99:
            _n_rank99 += 1
            continue
        year = _title_known_year(str(brief.get("title") or ""),
                                str(brief.get("year") or ""))
        if target_year and year and year != target_year:
            _n_year_conflict += 1
            continue
        matched.append((year, brief))
    if reason_out is not None:
        reason_out["rank_hist"] = dict(sorted(_hist.items(), key=lambda kv: kv[0]))
        reason_out["rank_ge99"] = _n_rank99
    if not matched:
        if reason_out is not None:
            reason_out["merge_reason"] = (
                "year_conflict" if _n_year_conflict else "rank99")
        return None
    known_years = {year for year, _brief in matched if year}
    if not target_year and len(known_years) >= 2:
        if reason_out is not None:
            reason_out["merge_reason"] = "year_ambiguous"
        return None
    selected_year = target_year or (next(iter(known_years)) if known_years else "")
    if selected_year:
        matched = [(year, brief) for year, brief in matched
                   if not year or year == selected_year]
    if not matched:
        if reason_out is not None:
            reason_out["merge_reason"] = "year_ambiguous"
        return None
    base = dict(matched[0][1])
    if selected_year and not base.get("year"):
        base["year"] = selected_year
    lines = dict(base.get("lines") or {})
    for _year, brief in matched[1:]:
        for key, value in (brief.get("lines") or {}).items():
            if key not in lines or len(value) > len(lines.get(key) or []):
                lines[key] = value
    base["lines"] = lines
    if reason_out is not None:
        reason_out["merge_reason"] = "none" if lines else "no_lines"
    return base


def _chart_title_rank(item: dict, brief: dict) -> int:
    """榜单→资源站片名相关度：完整同名最优先，其次仅允许语言/清晰度后缀。
    不能沿用 242 的任意包含匹配，否则《突如其来》会错绑《突如其来的假期》。"""
    want = _norm_title(item.get("title", ""))
    name = _norm_title(brief.get("title", ""))
    if not want or not name:
        return 99
    want_year = str(item.get("year") or "")
    brief_year = str(brief.get("year") or "")
    if want_year and brief_year and want_year != brief_year:
        return 99
    if name == want:
        return 0
    if name.startswith(want):
        suffix = name[len(want):]
        if suffix and _CHART_VARIANT_SUFFIX_RE.fullmatch(suffix):
            return 1
    tokens = [_norm_title(t) for t in re.split(r"[\s]+", item.get("title", ""))
              if _norm_title(t)]
    if len(tokens) > 1 and all(tok in name for tok in tokens):
        return 2
    return 99


def _chart_binding_matches(guid: str, brief: dict | None) -> bool:
    item = chart_cache.get_guid(guid)
    return bool(item and brief and _chart_title_rank(item, brief) < 99)


def _drop_chart_binding(guid: str) -> None:
    """废弃已落盘的错误榜单绑定，并同步清理内存播放索引。"""
    try:
        with store._lock:
            store._titles.pop(guid, None)
            store._orig.pop(guid, None)
            store._dirty = True
            store._rebuild_index()
        chartbind.bind_store.forget(guid)
    except Exception:
        pass


def _best_chart_brief(item: dict, briefs: list[dict]) -> dict | None:
    ranked = sorted(((_chart_title_rank(item, b), i, b)
                     for i, b in enumerate(briefs)), key=lambda x: (x[0], x[1]))
    return ranked[0][2] if ranked and ranked[0][0] < 99 else None


# 快速模式未命中后、后台跑全源兜底的 chart guid（去重，避免重复全源搜索压源站）
_CHART_FULL_FALLBACK: set[str] = set()


def _schedule_full_fallback(guid: str) -> None:
    """快速绑定（快源）未命中时，后台静默跑一次完整绑定（含全源兜底）。

    不阻塞当前请求；命中后写入 store，用户刷新/重进二级目录即可看到线路。"""
    if guid in _CHART_FULL_FALLBACK or store.get_title_by_guid(guid):
        return
    _CHART_FULL_FALLBACK.add(guid)

    async def _job():
        try:
            # 常规参数：6s 快源软超时 + 25s 全源兜底；force 绕过短冷却
            await resolve_chart(guid, force=True)
        except Exception:
            pass
        finally:
            _CHART_FULL_FALLBACK.discard(guid)

    _bg_task(_job())


def start_resolve_chart(guid: str, *, prefetch: bool = False,
                        force: bool = False,
                        fast_soft_timeout: float = 6.0,
                        fast_skip_fallback: bool = False) -> asyncio.Future | None:
    """启动榜单 guid 的后台解析（单飞），立即返回在途 Future；不阻塞当前请求。

    prefetch=True 表示“浏览热门库时提前解析”，受并发信号量限流（避免一次翻页
    对十几个片名并发聚合搜索压垮源站）；播放链路上的即时解析(prefetch=False)
    不限流，保证优先级。force=True 忽略近期失败冷却（播放页 phwait 重试时用，
    避免一次瞬时搜不到就被锁 10 分钟、热门片一直占位不恢复）。
    fast_soft_timeout：快源搜索软超时；二级目录等交互入口可传小值（~2s）让快速
    CMS 源尽快命中，避免被个别 7s+ 慢源拖到 App 网关超时。
    fast_skip_fallback：快速模式下快源未中即结束、不做 25s 全源兜底（浏览预取/
    二级目录用），完整兜底留给播放链路的常规解析，避免单飞任务被长兜底占住。"""
    existing = store.get_title_by_guid(guid)
    if existing and not _chart_binding_matches(guid, existing):
        _drop_chart_binding(guid)
        existing = None
    if existing:
        return None
    if not force and _chart_cooldown_left(guid) > 0:
        return None
    fut = _chart_resolving.get(guid)
    if fut is not None:
        return fut
    fut = asyncio.get_event_loop().create_future()
    _chart_resolving[guid] = fut

    async def work():
        _rel = None
        if prefetch:
            try:
                await asyncio.wait_for(_chart_prefetch_sem().acquire(), timeout=30)
                _rel = True
            except Exception:
                _rel = False
            if not _rel:
                # 限流排队超时：放弃这次预取（不置失败，播放时仍会正常解析）
                _chart_resolving.pop(guid, None)
                if not fut.done():
                    fut.set_result(None)
                return
        try:
            item = chart_cache.get_guid(guid)
            if not item:
                fut.set_result(None)
                return
            # 快源优先绑定，避免全源慢搜索超过首次播放等待窗口；只有无可靠匹配时
            # 才全源兜底。两阶段共用同名/变体/年份校验，绝不放宽错片绑定。
            briefs = await asyncio.wait_for(
                _aggregate_briefs(item["title"], _CHART_BIND_MAXN,
                                  fast_only=True, soft_timeout=fast_soft_timeout,
                                  include_t4=False),
                timeout=max(8.0, fast_soft_timeout + 2.0))
            best = _best_chart_brief(item, briefs)
            if best is None and not fast_skip_fallback:
                briefs = await asyncio.wait_for(
                    _aggregate_briefs(item["title"], _CHART_BIND_MAXN), timeout=25)
                best = _best_chart_brief(item, briefs)
            if best is not None:
                # 关键：把可播放 brief 的身份换成 chart guid，使播放链挂到榜单卡片
                bound = dict(best)
                bound["guid"] = guid
                bound["chart"] = {"title": item["title"], "cat": item["cat"],
                                  "cover": item.get("cover", ""),
                                  "rating": item.get("rating", 0)}
                _chart_resolved[guid] = bound
                store.remember_merged([bound])
                _persist_chart_binding(guid, bound)
                schedule_prewarm_title(guid, 0)
                _PENDING_MEDIA_CHART.pop(media_guid(guid), None)
                _CHART_FAILED_TS.pop(guid, None)
                _CHART_FAIL_LEVEL.pop(guid, None)
            else:
                # 快源未命中（慢源兜底后台进行中）：短冷却 + 非 dead 等级，播放页约
                # 45s 后可再触发；慢源兜底确认全无源才升级为 dead 长冷却。
                _CHART_FAIL_LEVEL[guid] = ""
                _CHART_FAILED_TS[guid] = time.time()
                # 快速模式（浏览预取/二级目录）跳过了同步全源兜底：这里另起后台
                # 完整绑定，不阻塞当前请求；用户稍后重进/刷新即可命中全源结果。
                if fast_skip_fallback:
                    _schedule_full_fallback(guid)
            if not fut.done():
                fut.set_result(best)
        except Exception:
            if not fut.done():
                fut.set_result(None)
        finally:
            _chart_resolving.pop(guid, None)
            if _rel:
                _chart_prefetch_sem().release()

    _bg_task(work())
    return fut


async def resolve_chart(guid: str, *, force: bool = False) -> dict | None:
    """用榜单片名去 CMS 聚合搜索，把最匹配的可播放 brief 挂到该 chart guid。

    单 flight；命中后在内存和 store 都登记，之后整条 season/episode/play 链复用。
    """
    existing = store.get_title_by_guid(guid)
    if existing and not _chart_binding_matches(guid, existing):
        _drop_chart_binding(guid)
        existing = None
    if existing:
        return existing
    fut = start_resolve_chart(guid, force=force)
    if fut is None:
        return store.get_title_by_guid(guid)
    return await fut


# 二级目录按需搜索绑定的在途去重（guid -> Future），避免同片并发重复全网搜索
_FOLDER_BIND_FUT: dict[str, asyncio.Future] = {}


def _folder_title_hint(guid: str) -> str:
    """零网络获取某 guid 的片名：chart 缓存 → catalog 内存反查 → store。"""
    item = chart_cache.get_guid(guid)
    if item and item.get("title"):
        return item["title"]
    cb = catalog.find_brief_by_guid(guid)
    if cb and cb.get("title"):
        return cb["title"]
    b = store.get_title_by_guid(guid)
    hit = (b or {}).get("title", "")
    if hit:
        return hit
    # 第四级兜底：state/folders.json（重启后 chart/catalog/titles 都可能为空）
    rec = _folders_state_load().get(str(guid)) or {}
    return str(rec.get("title") or "")


# ---- 冷启片名兜底：state/folders.json（第四级，独立于 titles.json 的 4MB 裁剪） ----
# 动机：重启后 chart_cache / catalog / titles.json 都可能为空（_snapshot_capped 淘汰最旧卡），
# 于是 _start_folder_bind._work 首行 `if not title: return` 直接返回，refresh=true 也救不回。
_FOLDERS_STATE_PATH = Path(
    os.environ.get("FNM_STATE_DIR")
    or (Path(__file__).resolve().parent.parent / "state")) / "folders.json"
_FOLDERS_STATE_MAX = 2000
# 首页线路墙的磁盘行缓存（1.4.116 的 line_folders.json 语义）：重启后完整墙
# 直接复用，不再为同一部片重新搜索/等源；partial 墙不缓存，避免把半成品冻住。
_FOLDERS_WALL_PATH = _FOLDERS_STATE_PATH.with_name("line_folders.json")
_FOLDERS_WALL_TTL = 6 * 3600.0
_FOLDERS_WALL_MAX = 500
_FOLDERS_STATE: dict[str, dict] = {}
_FOLDERS_STATE_LOADED = False
_FOLDERS_STATE_LOCK = threading.Lock()


def _folders_state_load() -> dict:
    """只读一次磁盘；损坏/缺失都退回空表，绝不影响主流程。"""
    global _FOLDERS_STATE_LOADED
    with _FOLDERS_STATE_LOCK:
        if _FOLDERS_STATE_LOADED:
            return _FOLDERS_STATE
        _FOLDERS_STATE_LOADED = True
        try:
            raw = json.loads(_FOLDERS_STATE_PATH.read_text("utf-8"))
        except Exception:
            raw = None
        if isinstance(raw, dict):
            items = list(raw.items())[-_FOLDERS_STATE_MAX:]
            for guid, rec in items:
                if not isinstance(rec, dict):
                    continue
                title = str(rec.get("title") or "")
                if not guid or not title:
                    continue
                _FOLDERS_STATE[str(guid)] = {"title": title,
                                             "year": str(rec.get("year") or ""),
                                             "at": float(rec.get("at") or 0.0)}
        return _FOLDERS_STATE


def _folders_state_save() -> None:
    try:
        _FOLDERS_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = _FOLDERS_STATE_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(_FOLDERS_STATE, ensure_ascii=False), "utf-8")
        os.replace(tmp, _FOLDERS_STATE_PATH)
    except Exception as exc:  # noqa: BLE001
        _log.warning("folders state save failed path=%s err=%r", _FOLDERS_STATE_PATH, exc)


def _wall_cache_enabled() -> bool:
    """测试/探针进程禁用磁盘缓存：避免用例之间互相污染，也不写真实 state。

    本仓库的回归用 ``unittest discover`` 跑，不会设置 ``PYTEST_CURRENT_TEST``；
    若只认 pytest，缓存会把上一个用例的完整墙（可能只有 1 条源线）带进下一个
    用例，表现为小雅手动卡/刷新头/预算计数全部缺失。产品进程不会 import
    unittest，因此以 ``unittest`` 已加载作为测试进程判据，并保留显式开关。
    """
    if os.environ.get("FNM_DISABLE_WALL_CACHE"):
        return False
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    return "unittest" not in sys.modules


def _wall_cache_load() -> dict:
    """线路墙磁盘缓存：损坏/缺失一律空表，绝不影响主流程。"""
    try:
        raw = json.loads(_FOLDERS_WALL_PATH.read_text("utf-8"))
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    now = _clock.time()
    out = {}
    for guid, rec in raw.items():
        if not isinstance(rec, dict):
            continue
        try:
            at = float(rec.get("at") or 0.0)
        except (TypeError, ValueError):
            continue
        if now - at > _FOLDERS_WALL_TTL:
            continue
        if not isinstance(rec.get("list"), list) or not rec["list"]:
            continue
        out[str(guid)] = rec
    return out


_WALL_FORCE_SERVED: dict[str, float] = {}
_WALL_FORCE_GAP = 20.0   # 同片刷新快出间隔：更近的补拉走正常等待
_WALL_FORCE_MAX = 300


def _wall_force_instant_ok(parent: str) -> bool:
    """刷新请求能否先出快照（同片 20s 内只快出一次）。"""
    try:
        ts = _WALL_FORCE_SERVED.get(str(parent))
    except TypeError:
        return False
    if ts is None:
        return True
    return (_clock.monotonic() - float(ts)) >= _WALL_FORCE_GAP


def _wall_force_instant_mark(parent: str) -> None:
    """记住该片刚快出过一次，避免持续返回旧墙而不给刷新机会。"""
    _WALL_FORCE_SERVED[str(parent)] = _clock.monotonic()
    if len(_WALL_FORCE_SERVED) > _WALL_FORCE_MAX:
        drop = len(_WALL_FORCE_SERVED) - _WALL_FORCE_MAX
        for k in sorted(_WALL_FORCE_SERVED, key=lambda x: _WALL_FORCE_SERVED[x])[:drop]:
            _WALL_FORCE_SERVED.pop(k, None)


def _wall_cache_get(parent: str) -> dict | None:
    if not _wall_cache_enabled():
        return None
    rec = _wall_cache_load().get(str(parent))
    return rec if isinstance(rec, dict) else None



def _wall_cache_forget(parent: str) -> None:
    """丢掉该片的磁盘墙快照。

    T4 探测是后台任务：这一轮出墙时还没有结论，墙已被缓存成「无 T4 卡」的完整
    快照；命中后不清掉，用户要等 6 小时 TTL 才看得到新卡。"""
    try:
        raw = json.loads(_FOLDERS_WALL_PATH.read_text("utf-8"))
        if not isinstance(raw, dict) or str(parent) not in raw:
            return
        raw.pop(str(parent), None)
        tmp = _FOLDERS_WALL_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(raw, ensure_ascii=False), "utf-8")
        os.replace(tmp, _FOLDERS_WALL_PATH)
    except Exception:  # noqa: BLE001
        pass


def _dedupe_wall_rows(rows: list[dict]) -> list[dict]:
    """同名卡只留一张（按源优先级排序后的第一张）。

    不同 owner 可能共用同一个显示名（s360 与 custom_ba10… 都叫「360资源」），
    按源去重后仍会出现两张同名卡。缓存快照与本轮投影都要过这道闸，
    否则已落盘的旧快照会继续把重复卡发给客户端直到 TTL 到期。
    """
    seen: set[str] = set()
    out: list[dict] = []
    for row in rows or []:
        # 速度角标（· ⚡1.2s）不参与去重：同名不同 owner 的卡角标往往不同，
        # 带着角标比较会重新冒出重复卡。
        name = _wall_speed_title(str((row or {}).get("title") or ""))
        if name and name in seen:
            continue
        if name:
            seen.add(name)
        out.append(row)
    return out


def _wall_cache_superseded(parent: str, rec: dict) -> bool:
    """磁盘墙快照是否已被更新的提交超越。

    ``line_folders.json`` 只记快照当时的源线数；store 里该片线路变多，说明
    有一代新提交把线写进了库（典型：guard/xinmo 首轮 20–30s 才返回、缺年份
    归并把 ``最新/最热`` 组的线并进正片组）。此时必须重投影墙行，否则 6h
    TTL 内用户一直看到旧墙、抱怨「线路墙还是没有 TVBox 线路」。
    只判"变多"：线路减少（源被删/临时失败）继续用旧墙到 TTL/手动刷新，
    避免一次失败把用户可用的墙抖没。
    """
    rec_n = 0
    try:
        rec_n = int(rec.get("lines") or 0)
    except (TypeError, ValueError):
        rec_n = 0
    brief = store.get_title_by_guid(str(parent)) or {}
    cur_n = len([ln for ln in (brief.get("lines") or {}) if ln])
    return cur_n > rec_n


def _wall_cache_put(parent: str, title: str, total: int,
                    rows: list[dict], category: str, lines: int = 0) -> None:
    """只缓存完整墙；LRU 按 at 淘汰，落盘原子替换。

    ``lines`` 记快照当时的源线数，供 ``_wall_cache_superseded`` 判新提交
    （TVBox 源晚到 / 缺年份归并补线）是否已让这份墙过期。
    """
    if not _wall_cache_enabled():
        return
    try:
        cur = _wall_cache_load()
        cur[str(parent)] = {"title": title, "total": int(total),
                            "list": rows, "category": category,
                            "lines": int(lines or 0),
                            "at": _clock.time()}
        if len(cur) > _FOLDERS_WALL_MAX:
            keep = sorted(cur.items(), key=lambda kv: float(kv[1].get("at") or 0))[-_FOLDERS_WALL_MAX:]
            cur = dict(keep)
        _FOLDERS_WALL_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = _FOLDERS_WALL_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cur, ensure_ascii=False), "utf-8")
        os.replace(tmp, _FOLDERS_WALL_PATH)
    except Exception as exc:  # noqa: BLE001
        _log.warning("wall cache save failed path=%s err=%r",
                     _FOLDERS_WALL_PATH, exc)


def _folder_remember_title(guid: str, title: str, year: str = "",
                           src: str = "commit", lines: int = -1) -> None:
    """记一片名（LRU 上限 2000，按 at 淘汰最旧）。

    ``src`` 只用于区分写入来源，不改变落盘形状：
    - ``commit``：本次提交真的把线路写进库（片名快照与提交同批落盘）；
    - ``bind_hint``：榜单兜底名（bind 起跑时先给第四级兜底一个名字，与线无关）。
    每个调用点都必须显式表态，禁止"又一个地方悄悄写"（beta.8 契约）。
    """
    if not guid or not title:
        return
    _at = time.time()          # 算一次、落盘与日志共用（at 交叉校验靠它）
    st = _folders_state_load()
    with _FOLDERS_STATE_LOCK:
        st[str(guid)] = {"title": str(title), "year": str(year or ""),
                         "at": _at}
        if len(st) > _FOLDERS_STATE_MAX:
            for old in sorted(st, key=lambda g: st[g].get("at") or 0.0)[:len(st) - _FOLDERS_STATE_MAX]:
                st.pop(old, None)
    _folders_state_save()
    if src == "commit":
        _log.info("folder title remember src=commit guid=%s lines=%d at=%r",
                  guid, int(lines), _at)
    elif src == "bind_hint":
        # bind_hint 路径本来就没有行数：不塞 lines=0（0 与"没有"不能共用一个字面量）
        _log.info("folder title remember src=bind_hint guid=%s at=%r", guid, _at)
    else:
        _log.info("folder title remember src=%s guid=%s at=%r", src, guid, _at)


def _folder_title_hint_cached(guid: str) -> str:
    """兼容入口：_folder_title_hint 已自带持久化兜底。"""
    return _folder_title_hint(guid)


def _play_brief(og: str) -> dict:
    """指定线路卡播放/绑定用的 brief：titles.json 优先，缺失时按目录墙兜底重建。

    海量库冷片的 brief 可能被 titles.json 的 4MB 裁剪淘汰，但二级目录墙仍渲染了
    它的小雅/网盘线路卡（片名快照落在 folders.json）。若此处只读 titles.json 拿到
    空 brief，小雅绑定会因 title="" 失败、流容器会因 inj.stream_list 缺 guid 抛
    KeyError 500，App 随即静默回退 CMS 竞速线——违背「指定线路播放」。故依次用
    catalog 内存反查 / chart 缓存 / folders.json 片名快照兜底，绝不返回缺 guid 的
    空壳让上层崩溃。兜底 brief 只用于本地解析与按需搜索绑定，不写回 titles.json。
    """
    b = store.get_title_by_guid(og)
    if b and b.get("guid"):
        return b
    fb = catalog.find_brief_by_guid(og) or chart_cache.get_guid(og) or {}
    rec = _folders_state_load().get(str(og)) or {}
    title = str(fb.get("title") or rec.get("title") or "")
    if not title:
        return b or {}
    out = dict(fb) if isinstance(fb, dict) else {}
    out["guid"] = og
    out["title"] = title
    out["year"] = str(fb.get("year") or rec.get("year") or "")
    return out


# 公开/lite 占位：完整版由私有块的真实现覆盖。指定线路上下文与盘搜错误表
# 在公开路由（episode/list、play/info、relay）里被引用，定义必须留在公开区，
# 否则剥离后运行期 NameError。lite 无小雅/盘搜源，二者恒空、stub 恒 None。
_FIXED_LINE_CTX: dict[str, str] = {}
_PANSOU_MAN_ERR: dict[str, str] = {}


def _xiaoya_pick_episode(rows: list[dict], og: str, index: int,
                         season: int | None = None):
    return None


def _xiaoya_cached_duration(target: dict) -> float:
    """lite 占位：完整版私有块覆盖为读源探测缓存的真实片长。"""
    return 0.0


# 二级目录快源未命中后的全源兜底在途去重（guid）
_FOLDER_FULL_FB: set[str] = set()
# 在途任务句柄与去重集合分开：目录刷新可等待同一个Task，不能对set按下标。
_FOLDER_FULL_TASKS: dict[str, asyncio.Task] = {}
# 任务启动时间（monotonic）：路由据此判断"在途已跑够久，先给 LKG"。
_FOLDER_FULL_START: dict[str, float] = {}
# 早返回后的后台续跑任务：同一 (guid, source_hash, bind_gen) 只允许一条，
# 退出时 cancel + 有界等待（不许无声消失在 event loop 默认 handler 里）。
_FOLDER_CONT_TASKS: set[asyncio.Task] = set()
# 任务启动时的源版本；新增CMS后旧搜索不得冒充新版本的完成结果。
_FOLDER_FULL_TASK_SOURCES: dict[str, str] = {}
# 已完成全源线路补全的 guid：避免每次进入二级目录都重复扇出全源搜索。
_FOLDER_FULL_DONE: set[str] = set()
# DONE 但存在失败源（DONE-with-degraded）：墙停止 refreshing、展示已绑定线路，
# 失败源按 _FOLDER_DEGRADED_RETRY 的指数退避增量重试，成功即并线。
_FOLDER_DONE_DEGRADED: set[str] = set()
# 只在 CMS 配置变化时失效旧目录；保存哈希，不保存密钥或完整配置。
_FOLDER_SOURCE_HASH = ""
# 每部影片最后完成补全时对应的源版本；重启后也需在首次打开时补一次。
_FOLDER_SOURCE_SEEN: dict[str, str] = {}
# 本代"搜回来但一条都匹配不上"（merge_reason 非 none 或 merge 后 0 行）：
# 只用于响应头 no_match + partial=true，让客户端知道"空是搜不到，不是还在跑"。
# 键 (guid, source_hash)；成功落行或换代即清。
_FOLDER_NO_MATCH: dict[tuple[str, str], float] = {}
# store 代际只在锁内提交；revision 全局单调，旧 source_hash 的迟到任务无法覆盖新代。
_FOLDER_REVISION = 0
_FOLDER_REVISION_LOCK = threading.Lock()
# Degraded final generations have a bounded per-(guid, source_hash) retry delay.
# The store keeps LKG; a 0.25s partial-cache TTL must not become a full-source loop.
_FOLDER_DEGRADED_RETRY: dict[tuple[str, str], tuple[float, float]] = {}
_FOLDER_RETRY_MAX_SECONDS = 60.0
_FOLDER_RETRY_MAX_KEYS = 2048


def _next_folder_revision() -> int:
    global _FOLDER_REVISION
    with _FOLDER_REVISION_LOCK:
        _FOLDER_REVISION += 1
        return _FOLDER_REVISION


def _folder_commit_signature(guid: str, source_results: dict) -> tuple:
    """本次提交的内容指纹：源 → (状态, 该源线路集合)。"""
    rows = []
    for source_id in sorted(source_results or {}):
        entry = source_results[source_id] or {}
        lines = entry.get("lines")
        rows.append((str(source_id), tuple(sorted(lines or {}))))
    return tuple(rows)


def _folder_stored_signature(guid: str, source_results: dict) -> tuple:
    """已落库的对应指纹；只对比本次出现的源，避免被墓碑/diabled 干扰。"""
    title = store.get_title_by_guid(guid) or {}
    lines = title.get("lines") or {}
    rows = []
    for source_id in sorted(source_results or {}):
        owned = tuple(sorted(line for line in lines
                             if _line_owner_for_signature(line) == source_id))
        rows.append((str(source_id), owned))
    return tuple(rows)


def _line_owner_for_signature(line: str) -> str:
    alias = _folder_source_alias()
    return _folder_line_owner(line, alias) or str(line).split("::", 1)[0]


def _folder_prepare_generation(guid: str, title: str, want_year: str,
                               briefs: list[dict], *,
                               sources: dict[str, dict],
                               source_status: dict[str, str]) -> dict | None:
    """把搜索快照规整成可提交的逐源结果；不取号、不写 store（纯函数）。

    拆出来的目的：D5 要在**提交前**判断"这一代内容与已落库的一致吗"，而内容
    指纹只能从这里拿；也因此"取号次数"能成为可断言契约。
    """
    if _folder_year_conflict(title, want_year, briefs):
        _log.warning("folder binding ambiguous years guid=%s title=%s",
                     guid, title)
        return None
    _merge_info: dict = {}
    merged = _merge_folder_briefs(title, want_year, briefs, reason_out=_merge_info)
    bound = dict(merged or {"title": title, "year": want_year, "lines": {}})
    bound["guid"] = guid
    if merged is not None:
        _inherit_lib_identity(guid, bound)
    if merged is None and _folder_line_count(briefs) > 0:
        # P0（beta.8，B 形态：上游返回的全是无关片）：本次有候选线、但合并后 0 条。
        # 不许提交空代（会把 accepted=True 写进库并让 revision 白涨），更不许置
        # FULL_DONE/SOURCE_SEEN（用户下次进来就不再重试，看着像插件坏了）。
        # 返回 None = 保留既有快照、本次不写库，由上层按"未匹配"标记 + 退避重试。
        _log.info(
            "folder drop guid=%s briefs_lines=%s merged_lines=0 owned_lines=0 "
            "committed_lines=0 merge_reason=%s rank_hist=%s unowned_prefix=[] "
            "known_ids=na alias_keys=na",
            guid, _folder_line_count(briefs),
            _merge_info.get("merge_reason"), _merge_info.get("rank_hist"))
        return None
    alias = _folder_source_alias()
    enabled_ids = {str(s.get("id") or "") for s in config.enabled_sources()}
    # known_ids 必须含**配置里的全部源 id**（含已禁用）：墓碑只在"正向解析出
    # 一个真实源 id、且该源当前不在启用集合"时才允许注入。少了这一半，"真禁用
    # 源"就永远清不掉（死线留墙）；把裸行名（m3u8/mgtv）也当 id 收进来则会走回
    # 洗线（11-27 17:25 事故），所以配置集与"长得像 id"必须分开判。
    try:
        _all_ids = {str(s.get("id") or "") for s in config.all_sources()}
    except Exception:  # noqa: BLE001 - 配置读取失败时退回启用集
        _all_ids = set()
    known_ids = enabled_ids | _all_ids | {str(k) for k in (sources or {})}
    owned: dict[str, dict[str, list]] = {}
    line_owner_of: dict[str, str] = {}
    for line, episodes in (bound.get("lines") or {}).items():
        owner = _folder_line_owner(line, alias, known_ids)
        if not owner:
            continue
        prefix = str(line).split("::", 1)[0]
        if prefix != owner:
            line_owner_of[prefix] = owner
        owned.setdefault(owner, {})[line] = episodes
    # 归属映射的遍历源必须是"已有 ∪ 本次"：legacy 显示名前缀的老线路不在本次
    # bound.lines 里。但"本轮行数"仍只看 bound —— 否则历史上存在的线会把
    # 上游"报成功但零行"伪装成 success_rows，degraded_empty 永远归一化不出来。
    for line in (store.get_title_by_guid(guid) or {}).get("lines") or {}:
        owner = _folder_line_owner(line, alias, known_ids)
        if not owner:
            continue
        prefix = str(line).split("::", 1)[0]
        if prefix != owner:
            line_owner_of[prefix] = owner
    # 取证：归属解析失败的线名前缀（前 3）。没有这批样本，"归属丢线"只是一句话；
    # 有了它才分得清是别名表缺项还是 known_ids 少了本批源。
    _unowned: dict[str, int] = {}
    for line in (bound.get("lines") or {}):
        if _folder_line_owner(line, alias, known_ids):
            continue
        _prefix = str(line).split("::", 1)[0][:40]
        _unowned[_prefix] = _unowned.get(_prefix, 0) + 1
    _unowned_top = sorted(_unowned.items(), key=lambda kv: (-kv[1], kv[0]))[:3]
    _drop_info = {
        "briefs_lines": _folder_line_count(briefs),
        "merged_lines": len(((merged or {}).get("lines")) or {}),
        "merge_reason": _merge_info.get("merge_reason", "none"),
        "rank_hist": _merge_info.get("rank_hist") or {},
        "rank_ge99": _merge_info.get("rank_ge99", 0),
        "unowned_prefix": _unowned_top,
        "known_ids": len(known_ids),
        "alias_keys": len(alias),
    }
    source_results: dict[str, dict] = {}
    status_map = source_status or {}
    for source_id, source in (sources or {}).items():
        # folder 不绑定 T4 搜索卡，也不能把手动加载的 T4 详情误判为空并删除。
        if source.get("kind") == "t4":
            continue
        status = status_map.get(source_id)
        if status not in storemod.FOLDER_STATUS_VALUES:
            continue  # provisional 阶段 pending 源既不成功也不失败。
        lines = owned.get(source_id) or {}
        if status == storemod.STATUS_SUCCESS_ROWS and not lines:
            # 契约（提交层唯一归一化点之一，另一处在 store.merge_source_results）：
            # 上游"报成功但零行"不是"查到 0 条"，必须落成 degraded_empty —— 保
            # last-known-good、任何 phase 都不清线；若落成 success_empty，complete
            # 轮的"可清"规则会把已有线路再删一遍，等于同一 bug 换入口复发。
            status = storemod.STATUS_DEGRADED_EMPTY
        result: dict = {"status": status}
        # P0（beta.8）：软超时把慢源改写成 timeout 后，若这里只信 status，快照里
        # 已经抓到的行会在本步被整批丢掉 —— 落库 0 行却 accepted=True 并置
        # FULL_DONE，用户首次进入是空墙且不再自动重试。终态且手里有行的源一律
        # 带行、状态原样保留；行只来自本代快照 `owned[sid]`，绝不回落 store 的
        # LKG（否则 302 场景下会拿上一代已失效的 k 去播，403 比空墙更差）。
        if lines and (status == storemod.STATUS_SUCCESS_ROWS
                      or status in (storemod.STATUS_TIMEOUT,
                                    storemod.STATUS_DEGRADED_EMPTY,
                                    storemod.STATUS_ERROR)):
            result["lines"] = lines
        source_results[source_id] = result
    # A new store generation starts from the previous LKG lines.  Sources which
    # disappeared from the enabled set therefore need an explicit tombstone;
    # merely omitting them from search progress would leave deleted/disabled CMS
    # cards alive forever.  Ownership comes from the line key (provider id by
    # construction) plus the display-name alias table for legacy builtin cards.
    # P0（2026-11-27 17:25 洗线事故根因）：墓碑只在"本次快照真的产出过线路"时注入。
    # 空壳快照（producer 只塞了卡、每条 lines 都为空、源还没 settled）无法区分
    # "源确实消失"与"源还没报"，此时注入 disabled 会让 store 的 disabled 分支
    # 直接删掉用户已缓存的线路（before=2 after=0 removed=['m3u8','mgtv']）。
    # 同一代际后续的 complete 快照还会重新求值，故跳过不丢墓碑。
    snapshot_lines = sum(len(v or {}) for v in owned.values())
    _drop_info["owned_lines"] = snapshot_lines
    _terminal = {storemod.STATUS_SUCCESS_ROWS, storemod.STATUS_SUCCESS_EMPTY,
                 storemod.STATUS_DEGRADED_EMPTY, storemod.STATUS_ERROR,
                 storemod.STATUS_TIMEOUT, storemod.STATUS_DISABLED}
    _settled = bool(status_map) and all(
        status_map.get(sid) in _terminal for sid in (sources or {}))
    previous = store.get_title_by_guid(guid) or {}
    # 允许注入的三种情形：快照有线（正常）；全源 settled（收口）；**配置里已经
    # 一个启用源都没有**（全删/全禁用）—— 否则最后一句源被删时死线永远清不掉。
    # 反例（DP 2026-11-27 20:33 实测）：`sources={}` 但配置里仍有启用源时，
    # 空快照**没有**任何源报过 disabled，此时若允许注入，complete 轮会把别人的
    # 线路当死线删掉（`before=2 after=0`）——这是比"清不掉死线"更坏的错。
    # 终版条件（架构九格真值表，四人签字）：只有"配置里一个启用源都没有、且确实
    # 配过源"时才把空快照当权威空；`_all_ids` 也为空（配置全清）时无法区分
    # "源被删"与"还没配过"，不注入。C1a/C3 设计格（sources 非空但全禁用）同属
    # 当代清线，故不在此处再要求 `not sources`。
    if snapshot_lines > 0 or _settled or (not enabled_ids and bool(_all_ids)):
        for line in previous.get("lines") or {}:
            prefix = str(line).split("::", 1)[0]
            owner = _folder_line_owner(line, alias, known_ids)
            alias_hit = prefix in alias
            # 「解析不出 owner」不等于「owner 被禁用」：裸行名（如 m3u8/mgtv）虽然
            # 长得像 id，但它只是历史线路键，不是任何配置源。只有**正向解析**
            # （命中别名表，或 owner 确实是本代已知源 id）才允许注入墓碑删线；
            # 解析不到的一律保留——宁可墙上多留一条旧线，不可删用户已有的线。
            known_hit = bool(owner) and owner in known_ids
            enabled_hit = bool(owner) and owner in enabled_ids
            # 正向解析 = 行名自带 `source::` 前缀（归属由构造保证）、或 owner 命中
            # 别名表/本代已知源 id。裸行名（`m3u8`/`mgtv`，生产事故形状）没有前缀，
            # 形状判据也认它，所以这里必须**不认形状**：认了就等于没修。
            prefixed = "::" in str(line)
            positively_resolved = bool(prefixed or alias_hit or known_hit)
            # 无头源（小雅/盘搜）的手动线永远不当墓碑处理：它们由用户手挂，
            # 没有"配置里被禁用"这个状态可言。
            manual_owner = owner in {"builtin-xiaoya", "builtin-pansou",
                                     "xiaoya", "pansou"}
            # 日志的 inject 必须是**最终动作**，不能是中间判据：早先这一列打了
            # `positively_resolved`，于是"已启用、保留"的红果线也显示 inject=True，
            # 让人误判成"注入了却没删"。
            inject = bool(positively_resolved and not enabled_hit
                          and owner not in source_results and not manual_owner)
            _log.info(
                "folder tombstone check line=%s owner=%r prefixed=%s alias_hit=%s "
                "known_ids_hit=%s enabled_ids_hit=%s inject=%s",
                line, owner, prefixed, alias_hit, known_hit, enabled_hit, inject)
            if not inject:
                continue
            source_results[owner] = {"status": storemod.STATUS_DISABLED}
            _log.info("folder tombstone source=%s line=%s owner=%s enabled=%s",
                      owner, line, owner, enabled_hit)
        _tombstone_skipped = False
    else:
        _tombstone_skipped = True
        # P0-44：skip 的两种成因必须可分辨——`no_configured_sources` 表示配置里
        # 一个启用源都没有、且确实配过源（权威空，只是当前无可清目标）；
        # `empty_snapshot` 表示生产者还没报（不能当权威空，故不注入）。
        _skip_reason = ("no_configured_sources"
                        if not enabled_ids else "empty_snapshot")
        _log.info("folder tombstone skip reason=%s guid=%s rows=%s",
                  _skip_reason, guid, len(list(briefs or [])))
    if not source_results and merged is None:
        # skip 分支仍要交一个"空载荷"给提交层：墓碑扫描被跳过 ≠ 本次刷新无效。
        # 交 None 会让 `_commit_folder_generation` 直接返回 None（上一代线路虽保住，
        # 但"刷新被吞"与"提交成功但无变更"在日志/状态上不可分辨，且既有成对用例
        # 依赖本次调用返回已提交快照）。空载荷不含任何注入，store 侧不删线。
        if not _tombstone_skipped or _skip_reason != "no_configured_sources":
            return None
    metadata = bound if merged is not None or store.get_title_by_guid(guid) else None
    return {"merged": merged, "bound": bound, "metadata": metadata,
            "source_results": source_results, "line_owner_of": line_owner_of,
            "known_ids": known_ids, "drop_info": _drop_info}


def _folder_next_revision(guid: str, phase: str, prepared: dict) -> int:
    """D5：complete 且内容与已提交的 complete 完全一致时复用当前号，不取号。

    provisional 一律取新号 —— 复用会撞 store 的 generation_complete 拒绝，那
    是把"修刷新"换成"丢首屏"，属新回归。
    """
    if phase == "complete":
        try:
            prev_phase, prev_rev = store.folder_phase_revision(guid)
        except (TypeError, ValueError) as exc:  # 形状异常的回退：绝不因此丢首屏
            _log.warning("folder phase revision unavailable guid=%s err=%r", guid, exc)
            return _next_folder_revision()
        if (prev_phase == "complete"
                and _folder_commit_signature(guid, prepared["source_results"])
                == _folder_stored_signature(guid, prepared["source_results"])):
            return int(prev_rev)
    return _next_folder_revision()


def _commit_folder_generation(guid: str, title: str, want_year: str,
                              briefs: list[dict], *,
                              sources: dict[str, dict],
                              source_status: dict[str, str],
                              source_hash: str, phase: str, revision: int,
                              reason: str,
                              prepared: dict | None = None,
                              ctx: str = "") -> dict | None:
    """把搜索快照转换为逐源结果，唯一写入口是 store 的锁内原子合并。

    ``sources``/``source_status`` 由 producer 直接交给提交层，不再从展示层快照
    （``SearchResult``）里找 ``sources`` 键：展示对象没有这个键时，所有源都会被
    当成"没有 rows"，提交层只剩墓碑，``accepted``/``FULL_DONE`` 永远不成立。
    """
    status_map = source_status or {}
    if prepared is None:
        prepared = _folder_prepare_generation(
            guid, title, want_year, briefs,
            sources=sources, source_status=status_map)
    if prepared is None:
        return None
    merged = prepared["merged"]
    bound = prepared["bound"]
    metadata = prepared["metadata"]
    source_results = prepared["source_results"]
    line_owner_of = prepared["line_owner_of"]
    alias = _folder_source_alias()
    known_ids = prepared.get("known_ids") or set()
    # ctx 走 store 实例属性（不改 merge 的公开签名，避免打红既有 spy 用例）：
    # 日志里能看出这条 merge 是哪条路径、哪一代提交的。
    try:
        store._folder_log_ctx = ctx or ""  # noqa: SLF001 - 同包调试钩子
    except Exception:  # noqa: BLE001 - 日志上下文绝不能影响提交
        pass
    committed = store.merge_source_results(
        guid, source_hash, phase, revision, metadata, source_results,
        reason=reason, line_owner_of=line_owner_of)
    if committed is not None and not committed.get("accepted"):
        # 结构化拒绝证据：一次就能区分"brief 没进来"/"brief 的 lines 为空"/
        # "线数下降保护"/"代际过期"。只读 store 快照，不改任何状态。
        try:
            rows = []
            for brief in list(briefs)[:12]:
                keys = [str(k) for k in (brief.get("lines") or {})][:4]
                rows.append({
                    "owner": (_folder_line_owner(keys[0], alias, known_ids)
                              if keys else ""),
                    "title": str(brief.get("title") or "")[:40],
                    "rank": _folder_title_rank(title, want_year, brief),
                    "lines": len(brief.get("lines") or {}),
                    "keys": keys,
                })
            store_lines = []
            for line in list((store.get_title_by_guid(guid) or {}).get("lines") or {})[:8]:
                store_lines.append({"line": line,
                                    "owner": _folder_line_owner(line, alias, known_ids)})
            _log.info(
                "folder commit rejected guid=%s title=%s phase=%s revision=%s "
                "reason=%s before=%s after=%s briefs=%d brief_rows=%s store_lines=%s",
                guid, title[:40], phase, revision, committed.get("reason"),
                committed.get("before"), committed.get("after"), len(briefs),
                json.dumps(rows, ensure_ascii=False),
                json.dumps(store_lines, ensure_ascii=False))
        except Exception as exc:  # noqa: BLE001
            _log.warning("folder reject dump failed guid=%s err=%r", guid, exc)
    return committed


def _folder_sources_changed() -> bool:
    """源新增/启用/更新后，旧的部分缓存与完成标记不得阻止目录补全。"""
    global _FOLDER_SOURCE_HASH, _AGG_SOURCE_EPOCH
    try:
        rows = [tuple(str(s.get(k) or "") for k in
                      ("id", "api", "type", "kind", "catvod", "detail"))
                for s in config.enabled_sources()]
        signature = hashlib.sha256(json.dumps(
            sorted(rows), ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
    except Exception:  # noqa: BLE001
        return False
    if signature == _FOLDER_SOURCE_HASH:
        return False
    _FOLDER_SOURCE_HASH = signature
    _FOLDER_FULL_DONE.clear()
    _FOLDER_DONE_DEGRADED.clear()
    _FOLDER_SOURCE_SEEN.clear()
    _FOLDER_DEGRADED_RETRY.clear()
    _FOLDER_EARLY_SRC.clear()   # 代际变了，上一代的"已提交来源"不得挡住新代抢跑
    _AGG_SOURCE_EPOCH += 1
    _AGG_CACHE.clear()
    # 旧在途Future留给原等待者，但新搜索不得复用；旧任务也不得pop新Future。
    _AGG_INFLIGHT.clear()
    return True


def _inherit_lib_identity(guid: str, bound: dict) -> None:
    """冷片按片名搜源绑定时，继承其来源目录的库身份（chart/catalog 标记）。

    搜索聚合出的 brief 本身不带库归属；不继承的话，海量库冷片绑定后就认不出
    所属媒体库（TMDB 按库识别等会漏掉）。纯本地反查、零网络，只补展示层身份
    字段，不改 guid/线路/播放链。"""
    try:
        meta = chart_cache.get_guid(guid)
        if meta:
            bound["chart"] = {"title": meta.get("title", ""),
                              "cat": meta.get("cat", ""),
                              "cover": meta.get("cover", ""),
                              "rating": meta.get("rating", 0)}
            if meta.get("id"):
                bound["douban_id"] = str(meta["id"])
            return
        cb = catalog.find_brief_by_guid(guid)
        if cb is None:
            cb = catalog.identity_of_guid(guid)
        if cb:
            for k in ("catalog_cat", "catalog_scope", "catalog_source"):
                if cb.get(k) is not None:
                    bound[k] = cb[k]
    except Exception:
        pass


async def _aggregate_folder_briefs(title: str, maxn: int | None, **kwargs):
    """目录卡名带平台噪声时先用剥离名搜索，无命中再回退原名一次。

    库里的卡名常是「一道划痕，满城风雨 ·全51集」，而资源站里是干净片名；直接拿
    卡名当 query 会全源 miss。剥离只在帮上忙时生效：剥离名 0 条时仍按原名再搜一次。
    """
    raw = str(title or "").strip()
    cleaned = (_folder_strip_noise_suffix(_folder_strip_noise_prefix(raw) or raw)
               or raw).strip()
    soft = kwargs.get("soft_timeout")
    if soft and cleaned and cleaned != raw:
        # 两次尝试共享同一预算：各花一份 soft_timeout 会把 1.5s 抬成 3s+，
        # 冷启首帧就必然越过 2.0s 前台窗（实测 4019ms 的成因之一）。
        deadline = _clock.monotonic() + max(0.05, float(soft))
        first = dict(kwargs)
        first["soft_timeout"] = max(0.05, float(soft) * 0.6)
        result = await _aggregate_briefs(cleaned, maxn, **first)
        if len(result):
            return result
        left = deadline - _clock.monotonic()
        if left <= 0.05:
            return result
        kwargs = dict(kwargs)
        kwargs["soft_timeout"] = left
    elif cleaned and cleaned != raw:
        result = await _aggregate_briefs(cleaned, maxn, **kwargs)
        if len(result):
            return result
    return await _aggregate_briefs(raw, maxn, **kwargs)


def _schedule_folder_full_fallback(guid: str, title: str,
                                   want_year: str, *, force: bool = False) -> asyncio.Task | None:
    """Join the sole search producer and atomically commit its final generation.

    A foreground timeout never cancels this task.  It may commit a provisional
    snapshot, but only a complete, non-degraded final generation marks the guid done.
    """
    _folder_sources_changed()
    source_hash = _FOLDER_SOURCE_HASH
    if force:
        _FOLDER_FULL_DONE.discard(guid)
        _FOLDER_DONE_DEGRADED.discard(guid)
    # 普通 DONE 不再扇出；DONE-with-degraded 仍允许在退避窗口之后重试失败源。
    if guid in _FOLDER_FULL_DONE and guid not in _FOLDER_DONE_DEGRADED:
        return None
    if guid in _FOLDER_FULL_FB:
        task = _FOLDER_FULL_TASKS.get(guid)
        if task is not None and _FOLDER_FULL_TASK_SOURCES.get(guid) == source_hash:
            # 在途任务先 join，绝不重复扇出（手动刷新也一样）。
            if not task.done():
                return task
            # 已兑现的旧任务不能挡住用户手动刷新：否则 broken 窗口里落成
            # “只有 1 条蜘蛛线”的墙，即使点刷新也永远拿回同一份快照，
            # 直到进程重启（2026-12-06 生产实测：CMS 源看着像不进墙）。
            if force:
                _FOLDER_FULL_FB.discard(guid)
                _FOLDER_FULL_TASKS.pop(guid, None)
                _FOLDER_FULL_TASK_SOURCES.pop(guid, None)
                _FOLDER_FULL_START.pop(guid, None)
            else:
                return task
    retry_key = (guid, source_hash)
    retry_at, retry_delay = _FOLDER_DEGRADED_RETRY.get(retry_key, (0.0, 0.0))
    if retry_at > _clock.monotonic():
        return None  # 退避窗口内绝不重新全源扇出。
    _FOLDER_DEGRADED_RETRY.pop(retry_key, None)
    if force:
        for _k in [k for k in _FOLDER_EARLY_SRC if k[0] == guid]:
            _FOLDER_EARLY_SRC.pop(_k, None)
    # 退避重试沿用 refresh：只重建这一代 producer，让失败源真正再取一次，
    # 而 store 的逐源合并会把成功源的新线路增量并入（revision 单调）。
    retry_refresh = force or guid in _FOLDER_DONE_DEGRADED
    _FOLDER_FULL_FB.add(guid)

    async def _job():
        try:
            bind_gen = int(_FOLDER_BIND_GEN.get(guid, 0)) + 1
            _FOLDER_BIND_GEN[guid] = bind_gen
            early_key = (guid, source_hash, bind_gen)
            _log.info("folder bind path=full guid=%s force=%s title_src=given", guid, bool(force))
            progress: dict = {}
            _wall_t0 = _clock.monotonic()
            # W2e：墙给聚合一个 3.5s（不超过墙硬顶）的软窗口，到点先提交已到源，
            # 未返回的源标 timeout 走 degraded 退避、晚到按增量并线。
            _wall_soft = min(3.5, max(0.5, float(_FOLDER_WALL_HARD_WAIT)
                                     - (_clock.monotonic() - _wall_t0)))
            agg = asyncio.create_task(_aggregate_folder_briefs(
                title, _CHART_BIND_MAXN, include_t4=False,
                wait_complete=True, refresh=retry_refresh,
                progress_out=progress, soft_timeout=_wall_soft))
            early = False
            early_lines = 0
            early_ms = 0
            _early_rows_n = 0
            _early_lines_n = 0
            # 冷启时片名在库里、线路还没落库，前台只 join 这条全源任务；不在这里
            # 抢跑就必然等到预算到点（实测 bind_ms=1601~1603 的成因）。抢跑只发
            # provisional；同代际完整落库后清账，避免第二次冷开被旧账挡住。
            # 抢跑计时走产品自己的 `_clock`，不读 `_clock.monotonic()`：后者就是 stdlib
            # 模块属性，测试一冻全局时钟，asyncio 的 sleep/wait_for 也一起冻死。
            # 轮数是兜底：万一有人把 `_clock` 也冻住，最多退化到点兜底，不死循环。
            early_deadline = _clock.monotonic() + min(float(_FOLDER_EARLY_WAIT),
                                                      float(_FOLDER_BIND_WAIT))
            rounds = 0
            while not agg.done():
                if rounds >= int(_FOLDER_EARLY_MAX_ROUNDS):
                    break
                rounds += 1
                if _clock.monotonic() >= early_deadline:
                    break
                if source_hash != _FOLDER_SOURCE_HASH:
                    break
                if early_key in _FOLDER_EARLY_SRC:
                    # 用 `in` 不用真值判断：值可能是 0/空结构，真值判断会让
                    # 双提交守卫失效（架构 2026-11-27 点名的同构隐患）。
                    break  # 快屏路径已提交过这一代，绝不双提交
                _snap = _folder_early_rows(title, progress)
                # 抢跑谓词只看 lines：墙上一行 = 一条线（_vod_line_folder 按线路投影）。
                if _folder_line_count(_snap) >= int(_FOLDER_EARLY_RESULTS):
                    snap_lines = _folder_line_count(_snap)
                    prepared_e = _folder_prepare_generation(
                        guid, title, want_year, list(_snap),
                        sources=progress.get("sources") or {},
                        source_status=progress.get("source_status") or {})
                    if prepared_e is not None:
                        committed_e = _commit_folder_generation(
                            guid, title, want_year, list(_snap),
                            sources=progress.get("sources") or {},
                            source_status=progress.get("source_status") or {},
                            source_hash=source_hash, phase="provisional",
                            revision=_folder_next_revision(
                                guid, "provisional", prepared_e),
                            reason="folder-progress", prepared=prepared_e)
                        if committed_e is not None and committed_e.get("accepted"):
                            _FOLDER_EARLY_SRC[early_key] = {
                                "early_ms": max(
                                    0, int((_clock.monotonic() - _wall_t0) * 1000)),
                                "gen": int(_FOLDER_BIND_GEN.get(guid, 0)),
                            }
                            early = True
                            early_lines = snap_lines
                            # 让等墙的路由用"已提交快照"立刻组响应：不提前把
                            # bind future 兑现，用户仍会等到预算到点，日志再好看
                            # 也没意义（架构 15:50 的 dt 判据）。
                            _fast = _FOLDER_BIND_FUT.get(guid)
                            _fsnap = (committed_e or {}).get("brief") or {}
                            _early_rows_n = len(_snap)
                            _early_lines_n = len((_fsnap or {}).get("lines") or {})
                            # 片名落盘必须在起后台续跑之前：否则续跑先 complete、
                            # 前台再写 provisional 的条目就倒序了（架构 15:50）。
                            # 但只在"真落了行"时写：merge 可能把抢跑快照全刷掉而
                            # ``accepted`` 仍为真，无条件写会把 0 行卡写回 folders.json。
                            if _early_lines_n > 0:
                                _folder_remember_title(
                                    guid, title, want_year,
                                    src="commit", lines=_early_lines_n)
                            if _fast is not None and not _fast.done() and _fsnap:
                                _fast.set_result(_fsnap)
                            # 早提交口径：bind_ms 必须在"提交那一刻"取，不能等整段
                            # try 末尾才取点——否则 early=1 的行永远 ≈预算，判据
                            # 「early=1 且 bind_ms≤1400」在生产上不可达。
                            early_ms = int((_clock.monotonic() - _wall_t0) * 1000)
                        break
                if rounds <= _FOLDER_EARLY_SPIN:
                    await asyncio.sleep(0)
                else:
                    await asyncio.sleep(0.05)
            # 抢跑结束后只能再花"剩余预算"，绝不能无条件 await 全源任务：
            # 聚合永不返回时前台墙会一直 refreshing（预算外没有第二次提交点）。
            async def _finish(wait_budget: bool, log_wall: bool) -> None:
                """收口一次冷开：等聚合到它该到的点，然后提交。

                早返回时本函数跑在后台续跑任务里（wait_budget=False、log_wall=False）：
                用户已经拿到墙，这里只补 complete，绝不再发第二条 provisional。
                """
                # 闭包里给 early_lines 赋值会把它变成 _finish 的局部名，
                # 只有 accepted 分支赋值时日志行会 UnboundLocalError；这里先取一份。
                # 这里取的是**提交结果**行数（= len(committed.brief.lines)），
                # 不是抢跑快照 early_lines；beta.7 上曾是快照口径，beta.8 起统一。
                _lines_at_commit = _early_lines_n
                got = None
                try:
                    if wait_budget:
                        # 预算按"墙的分档窗口"算，不按 `_clock` 差值算：抢跑循环
                        # 每读一次时钟就前进（夹具 FakeClock 步长 0.5s），用差值
                        # 扣预算会把它扣成 ≤0 ⇒ 聚合恰好在跑也拿不到结果 ⇒
                        # 每轮 0 行 skip、墙永远 refreshing（收敛用例 A/B 打红）。
                        # `_wall_tiered_wait` 内部只按实际等掉的切片计时。
                        def _read_lines() -> int:
                            return _folder_line_count(
                                _folder_early_rows(title, progress))
                        remaining = (float(_FOLDER_BIND_WAIT)
                                     - (_clock.monotonic() - _wall_t0))
                        if remaining > _FOLDER_REMAINING_EPS:
                            # 计数只在 route 侧记（DP/QA 11:59）：一次用户请求
                            # 若 route 与 job 各 bump 一次，2 条卡的 used 会走
                            # 2,4（"连续 3 次"变成 1.5 次）。job 只负责等和打
                            # 日志（caller=job），不消耗额度。
                            await _wall_tiered_wait(
                                agg, _wall_t0, _read_lines,
                                entered=_read_lines(), parent=guid,
                                gen=int(_FOLDER_BIND_GEN.get(guid, 0)),
                                caller="job", count=False)
                        else:
                            # 预算已被抢跑窗口耗光：绝不再 wait_for（预算只花一次），
                            # 但必须让"已经就绪"的聚合把结果落地——夹具里 producer
                            # 立刻返回，少这一次 yield 就会 0 行 skip、六轮全
                            # refreshing（收敛 A/B 实测红）。
                            await asyncio.sleep(0)
                        try:
                            got = agg.result() if agg.done() else None
                        except Exception:  # noqa: BLE001
                            got = None
                    else:
                        got = await asyncio.shield(agg)
                except asyncio.TimeoutError:
                    got = None
                if got is None:
                    briefs = _folder_early_rows(title, progress) or []
                    briefs_final = False
                    briefs_complete = False
                    failed_sources = {}
                else:
                    briefs = got
                    briefs_final = bool(got.get("final"))
                    briefs_complete = bool(got.get("complete"))
                    failed_sources = dict(got.get("failed_sources") or {})
                # 门槛（言/架构 17:48-17:50 裁定）：complete 只在**全源 settled**
                # 时允许出现。还有 pending/未知/未 settled 的 timeout 时，0 行提交
                # 就是 P0 同形伤害（用户已缓存线路被洗掉），一律降成 provisional，
                # 再由 A 的 skip_no_lines 挡掉 0 行提交。
                # 以返回快照为唯一事实源：软超时那条路径把 pending 写成了
                # STATUS_TIMEOUT，共享 dict 里它们仍是非终态；读共享那份会让
                # _settled_all=False ⇒ phase 永远 provisional（响应头继续
                # refreshing）。共享 dict 本体一字节不动。
                # 并集，不是替换：快照把"视图内的软超时源"写成终态（这是要的），
                # 但视图外的源（include_t4=False 时未到的 T4）只在共享 dict 里且
                # 仍 pending —— 必须保留，否则 _settled_all 被视图收窄成 True，
                # skip_no_lines 那道 P0 闸会放行 0 行 complete 提交（洗线）。
                _st = dict(progress.get("source_status") or {})
                if got is not None:
                    _st.update(got.get("source_status") or {})
                # 两值：并集是唯一路径（got 为 None 时才只能读共享）。
                _status_src = "merge" if got is not None else "shared"
                _terminal = {storemod.STATUS_SUCCESS_ROWS,
                             storemod.STATUS_SUCCESS_EMPTY,
                             storemod.STATUS_DEGRADED_EMPTY,
                             storemod.STATUS_ERROR, storemod.STATUS_TIMEOUT,
                             storemod.STATUS_DISABLED}
                _settled_all = bool(_st) and all(
                    str(v) in _terminal for v in _st.values())
                # 把"两种 provisional"分开报：视图外还有源在跑（T4/main.m3u8）
                # 与视图内仍有非终态是两件事，报告里不许靠猜。`soft_timeout`
                # 不能放进 blocked_by：timeout 在 _st 里是终态，_settled_all 恰
                # 恰为真，那个枚举值永远不可达（死令牌），且会抢在
                # view_out_pending 前面误标。软超时改为独立令牌 soft_marked。
                _snap_st = (dict(got.get("source_status") or {})
                            if got is not None else {})
                _view_out_pending = any(
                    str(v) not in _terminal
                    for k, v in _st.items() if k not in _snap_st)
                # 来源必须是"我们走了软超时截断"，不是"有源 timeout"：
                # 源自己超时（producer finally）也会是 timeout，扫 _snap_st 会误报。
                # 全文件只有 _soft_timeout_snapshot 写这个字面量。
                _soft_marked = int(any(
                    str(v) == "soft_timeout"
                    for v in failed_sources.values()))
                if _soft_marked:
                    # 只观测、不计数：计数唯一落点是 route 的 `_wall_tiered_wait`
                    # 出口（job 侧 count=False）。这里再 bump 会让同一请求 +2。
                    _log.info("wall_soft_timeout used=%s max=%s guid=%s",
                              _wall_soft_used(guid),
                              int(_FOLDER_WALL_SOFT_MAX), guid)
                elif (briefs_final and _settled_all
                      and _folder_line_count(briefs)
                      >= int(_FOLDER_WALL_FULL_LINES)):
                    # 清零只认"真拿到 4 条"（言 10:59 定稿）：聚合跑完但只有 2 条
                    # 不算达标——否则 2 条卡的循环是"等3.5→等3.5→恰好accepted清零→
                    # 第4次又等"，乙对用户抱怨的那张卡一步都不前进。
                    _wall_soft_reset(guid, "final_ok4")
                _blocked_by = ("none" if _settled_all
                               else ("view_out_pending" if _view_out_pending
                                     else "view_in_pending"))
                _real_lines = _folder_line_count(briefs)
                _log.info("folder full refresh status_src=%s guid=%s "
                          "phase=%s settled=%s blocked_by=%s soft_marked=%s "
                          "real=%s",
                          _status_src, guid,
                          "complete" if _settled_all else "provisional",
                          _settled_all, _blocked_by, _soft_marked, _real_lines)
                if briefs_final and not _settled_all:
                    _log.info("folder full refresh downgrade reason=unsettled "
                              "guid=%s status=%s", guid, _st)
                phase = "complete" if (briefs_final and _settled_all) else "provisional"
                reason = "folder-full" if not force else "folder-manual-refresh"

                # P0（2026-11-27 17:25 洗线事故）：到点拿到的快照可能只有"卡壳"、
                # 一条线都没有（producer 已塞 brief 但每卡 lines 为空）。这种快照
                # 一旦已 accepted 的 provisional 落库，folder merge 会把用户已缓存
                # 的线路合并成 0 条（before=2 after=0 removed=['m3u8','mgtv']）。
                # 契约：lines=0 一律不提交，保持 pending、保留旧快照。
                # 只对"到点/超时拿到的部分快照"生效（got is None ⇒ 还没到终态）：
                # 真正 final 的 0 行是合法终态（全源都空），要照旧落库让墙收口，
                # 否则墙会永远 refreshing（convergence 五格契约）。
                briefs_lines = _real_lines
                # 零行提交只允许**全源 settled 的终态**（上游确实都空了，收口用）。
                # 超时空壳（got is None）与"没 settled 就 0 行"都是 P0 同形伤害：
                # 保留旧快照永远比清空用户缓存安全。
                skip_no_lines = bool(briefs_lines <= 0 and (got is None or not _settled_all))
                if skip_no_lines:
                    _log.info("folder full refresh skip reason=no_lines guid=%s "
                              "reason_tag=%s rows=%s", guid, reason, len(briefs))
                    prepared = None
                else:
                    prepared = _folder_prepare_generation(
                        guid, title, want_year, list(briefs),
                        sources=progress.get("sources") or {},
                        source_status=_st)

                def _commit(rev: int) -> dict | None:
                    return _commit_folder_generation(
                        guid, title, want_year, list(briefs),
                        sources=progress.get("sources") or {},
                        source_status=_st,
                        source_hash=source_hash, phase=phase, revision=rev,
                        reason=reason, prepared=prepared,
                        ctx="path=full commit=_job bind_gen=%s"
                            % _FOLDER_BIND_GEN.get(guid, 0))

                # revision 必须在提交前一刻分配：全源聚合要等 2–30s，若在 await 前
                # 取号，search-persist 的逐次合并会先把 _FOLDER_REVISION 推高，提交时
                # 必然被判 stale_revision 拒绝，accepted 恒 False → FULL_DONE 永不置位
                # （墙永久 refreshing）。D5：内容没变的 complete 复用现号（不取号），
                # 只有内容变化或 provisional 才取新号；stale 时用新号重提一次。
                if early and not briefs_final:
                    # 早返回之后只许 complete：全源还没到终态就什么都不提交，
                    # 已有 provisional 已落库，墙照样可播。
                    committed = None
                elif skip_no_lines:
                    # 同上：到点拿到的空壳绝不提交（连 provisional 都不发）。
                    committed = None
                elif prepared is None:
                    committed = None
                else:
                    committed = _commit(_folder_next_revision(guid, phase, prepared))
                    if (committed is not None and not committed.get("accepted")
                            and committed.get("reason") == "stale_revision"):
                        committed = _commit(_next_folder_revision())
                revision = int((committed or {}).get("revision")
                               or _FOLDER_REVISION)
                failures = failed_sources
                # 本代真正落库的行数：全源路径与早提交路径的唯一分母。
                _lines_committed = len(
                    ((committed or {}).get("brief") or {}).get("lines") or {})
                same_generation = source_hash == _FOLDER_SOURCE_HASH
                accepted = bool(committed is not None and committed.get("accepted"))
                if same_generation:
                    # W2 冷却：下一次进入若仍不足 4 条，按这次结果决定是否再聚合。
                    _FOLDER_FORCE_TS[guid] = (
                        source_hash, _clock.monotonic(),
                        float(_FOLDER_WALL_FORCE_TTL_OK)
                        if (accepted
                            and _lines_committed >= int(_FOLDER_WALL_FULL_LINES))
                        else float(_FOLDER_WALL_FORCE_TTL_ZERO))
                if accepted and not early:
                    # `lines_at_commit` 的语义是"提交进库的行数"（受钉测试
                    # `test_folder_wall_latency_qa.py` 按此断），不能再拿快照行数
                    # 顶替 —— 那正是 65 vs 0 两个数互相打脸的根源（beta.8 P0）。
                    _lines_at_commit = _lines_committed
                _drop = dict((prepared or {}).get("drop_info") or {})
                _drop["committed_lines"] = _lines_committed
                if int(_drop.get("briefs_lines") or 0) > 0 \
                        and int(_drop.get("committed_lines") or 0) == 0:
                    # 抓到候选线却没有一条落库：把四道门（合并/归属/状态/提交）
                    # 的计数与成因一次打全，禁止再用两个不同分母互相充当证据。
                    _log.info(
                        "folder drop guid=%s briefs_lines=%s merged_lines=%s "
                        "owned_lines=%s committed_lines=%s merge_reason=%s "
                        "rank_hist=%s unowned_prefix=%s known_ids=%s alias_keys=%s",
                        guid, _drop.get("briefs_lines"), _drop.get("merged_lines"),
                        _drop.get("owned_lines"), _drop.get("committed_lines"),
                        _drop.get("merge_reason"), _drop.get("rank_hist"),
                        _drop.get("unowned_prefix"), _drop.get("known_ids"),
                        _drop.get("alias_keys"))
                    _FOLDER_NO_MATCH[(str(guid), str(source_hash))] = _clock.monotonic()
                if accepted and _lines_committed > 0:
                    # 片名快照只跟"真的把线路写进库"的那次提交同批落盘（beta.8 修正）：
                    # 判据用 `_lines_committed`（本代落库行数），不是 `_folder_line_count(briefs)`
                    # —— 后者是 raw 快照，`merged=0` 的卡会因此写出"有卡无 lines"的
                    # folders.json，与 `test_folder_wall_latency_qa.py:1008` 双向一致冲突。
                    # 与下方 `_can_lock` 用同一分母，不允许同一事实两个分母。
                    # 反方向一律不写：未 accepted 或 0 线落库零副作用。
                    _folder_remember_title(guid, title, want_year,
                                           src="commit", lines=_lines_committed)
                    _FOLDER_NO_MATCH.pop((str(guid), str(source_hash)), None)
                # 本代这一次收口结束就作废：不论 accepted / 0 行 skip / 超时中止 /
                # 非终态，都要清。残留会让下一次同代请求读到别人的 early_ms 当自证
                # （架构 2026-11-27：header 只在"本代本周期真发生早提交"时出现）。
                if same_generation:
                    _FOLDER_EARLY_SRC.pop(early_key, None)
                _can_lock = bool(_lines_committed > 0
                                 or int(_drop.get("briefs_lines") or 0) <= 0)
                if accepted and briefs_final and same_generation and _can_lock:
                    # FULL_DONE 语义 = 本代全部源到达终态（成功/失败/超时都算终态）。
                    # P0（beta.8）：`briefs>0 而落库=0` 是"抓到又丢"，必须留待重试，
                    # 不许用 FULL_DONE/SOURCE_SEEN 把这张卡锁死到退避或手动刷新。
                    # 墙停止 refreshing、已有线路立即可播；失败源转入 DONE-with-degraded
                    # 退避重试，重试成功按 source_epoch/revision 增量并线。
                    _FOLDER_FULL_DONE.add(guid)
                    _FOLDER_SOURCE_SEEN[guid] = source_hash
                    if failures or not briefs_complete \
                            or bool((committed or {}).get("degraded")):
                        _FOLDER_DONE_DEGRADED.add(guid)
                        delay = min(_FOLDER_RETRY_MAX_SECONDS,
                                    max(1.0, (retry_delay or 0.0) * 2))
                        _FOLDER_DEGRADED_RETRY[retry_key] = (
                            _clock.monotonic() + delay, delay)
                        if len(_FOLDER_DEGRADED_RETRY) > _FOLDER_RETRY_MAX_KEYS:
                            for old_key in list(_FOLDER_DEGRADED_RETRY)[
                                    :_FOLDER_RETRY_MAX_KEYS // 4]:
                                _FOLDER_DEGRADED_RETRY.pop(old_key, None)
                    else:
                        _FOLDER_DONE_DEGRADED.discard(guid)
                        _FOLDER_DEGRADED_RETRY.pop(retry_key, None)
                elif briefs_final and same_generation and committed is not None:
                    delay = min(_FOLDER_RETRY_MAX_SECONDS,
                                max(1.0, (retry_delay or 0.0) * 2))
                    _FOLDER_DEGRADED_RETRY[retry_key] = (_clock.monotonic() + delay, delay)
                    if len(_FOLDER_DEGRADED_RETRY) > _FOLDER_RETRY_MAX_KEYS:
                        for old_key in list(_FOLDER_DEGRADED_RETRY)[
                                :_FOLDER_RETRY_MAX_KEYS // 4]:
                            _FOLDER_DEGRADED_RETRY.pop(old_key, None)
                current = (committed or {}).get("brief") or store.get_title_by_guid(guid)
                _log.info(
                    "folder generation guid=%s source_hash=%s phase=%s revision=%d "
                    "items=%d lines=%d accepted=%s degraded=%s",
                    guid, source_hash, phase, revision, len(briefs),
                    len((current or {}).get("lines") or {}),
                    bool((committed or {}).get("accepted")),
                    bool((committed or {}).get("degraded")))
                if not log_wall:
                    return
                # bind_ms 口径（架构/QA 15:19 钉死，不许改）：打点时刻 − bind 起点，
                # **含提交落库**（_commit_folder_generation 返回之后才取点）；本行同时
                # 是 total_ms，判据 bind_ms≤1400（早返回）/≈预算（未早返回）。
                _wall_ms = int((_clock.monotonic() - _wall_t0) * 1000)
                _log.info(
                    "wall_budget fast=%s slow=%s total_ms=%s guid=%s bind_ms=%s "
                    "rows=%s lines=%s early=%s lines_at_commit=%s "
                    "lines_snapshot=%s lines_committed=%s path=full "
                    "early_src=%s rounds=%s bind_gen=%s",
                    int(_FOLDER_FAST_SOFT * 1000), int(_FOLDER_BIND_WAIT * 1000),
                    _wall_ms, guid, (early_ms if early else _wall_ms), len(briefs),
                    len((current or {}).get("lines") or {}),
                    int(bool(early)), _lines_at_commit,
                    _folder_line_count(briefs), _lines_committed,
                    "fallback" if early else "none", rounds,
                    int(_FOLDER_BIND_GEN.get(guid, 0)))

            if early:
                # 早提交已兑现 bind future：本次冷开只打这一条 wall_budget 行
                # （bind_ms=提交时刻、total_ms≈bind_ms），全源聚合转后台续跑。
                _log.info(
                    "wall_budget fast=%s slow=%s total_ms=%s guid=%s bind_ms=%s "
                    "rows=%s lines=%s early=1 lines_at_commit=%s "
                    "lines_snapshot=%s lines_committed=%s path=full "
                    "early_ms=%s early_src=fallback rounds=%s bind_gen=%s",
                    int(_FOLDER_FAST_SOFT * 1000), int(_FOLDER_BIND_WAIT * 1000),
                    early_ms, guid, early_ms, _early_rows_n,
                    _early_lines_n, _early_lines_n, early_lines, _early_lines_n,
                    early_ms, rounds,
                    int(_FOLDER_BIND_GEN.get(guid, 0)))
                _cont = asyncio.create_task(_finish(False, False))
                _FOLDER_CONT_TASKS.add(_cont)
                _cont.add_done_callback(_FOLDER_CONT_TASKS.discard)

                def _cont_done(_t, _g=guid, _h=source_hash):
                    # 早提交后 `_job` 立刻返回，它的 finally 因句柄已被换成
                    # `_cont` 而不会清账；这里补上，否则 `_FOLDER_FULL_FB` 会
                    # 永久留着"已完成"的句柄，手动刷新也只能 join 到旧快照。
                    if _FOLDER_FULL_TASKS.get(_g) is _t:
                        _FOLDER_FULL_FB.discard(_g)
                        _FOLDER_FULL_TASKS.pop(_g, None)
                        _FOLDER_FULL_START.pop(_g, None)
                        if _FOLDER_FULL_TASK_SOURCES.get(_g) == _h:
                            _FOLDER_FULL_TASK_SOURCES.pop(_g, None)

                _cont.add_done_callback(_cont_done)
                if _FOLDER_FULL_TASKS.get(guid) is task:
                    _FOLDER_FULL_TASKS[guid] = _cont
                    _FOLDER_FULL_TASK_SOURCES[guid] = source_hash
                return store.get_title_by_guid(guid)
            await _finish(True, True)
        except Exception as exc:  # noqa: BLE001
            _log.warning("folder full fallback failed guid=%s title=%s err=%r",
                         guid, title, exc)
        finally:
            # 迟到的旧任务不得清除新一代任务的在途句柄。
            if _FOLDER_FULL_TASKS.get(guid) is task:
                _FOLDER_FULL_FB.discard(guid)
                _FOLDER_FULL_TASKS.pop(guid, None)
                _FOLDER_FULL_TASK_SOURCES.pop(guid, None)
                _FOLDER_FULL_START.pop(guid, None)
        return store.get_title_by_guid(guid)

    task = asyncio.create_task(_job())
    _FOLDER_FULL_START[guid] = _clock.monotonic()
    _FOLDER_FULL_TASKS[guid] = task
    _FOLDER_FULL_TASK_SOURCES[guid] = source_hash
    return task


def _folder_title_src(guid: str) -> str:
    """这次片名是从哪一级拿到的（只读，用于 wall 日志判读）。"""
    try:
        if (chart_cache.get_guid(guid) or {}).get("title"):
            return "chart"
    except Exception:  # noqa: BLE001
        pass
    try:
        if (catalog.find_brief_by_guid(guid) or {}).get("title"):
            return "catalog"
    except Exception:  # noqa: BLE001
        pass
    try:
        if store.get_title_by_guid(guid):
            return "store"
    except Exception:  # noqa: BLE001
        pass
    try:
        if (guid or "") in _FOLDERS_STATE:
            return "remember"
    except Exception:  # noqa: BLE001
        pass
    return "none"


def _folder_early_rows(title: str, progress: dict) -> list:
    """抢跑取已到线路：优先 producer 增量投放，其次按快源快照投影。只读，不落库。"""
    rows = progress.get("briefs")
    if isinstance(rows, (list, tuple)) and rows:
        return list(rows)
    if progress.get("sources"):
        try:
            return list(_aggregate_snapshot(
                title, _aggregate_key(title, "fast"), progress,
                maxn=_CHART_BIND_MAXN, fast_only=True, include_t4=False))
        except Exception:  # noqa: BLE001
            return []
    return []


def _folder_line_count(rows) -> int:
    n = 0
    for b in rows or ():
        try:
            n += len((b or {}).get("lines") or {})
        except Exception:  # noqa: BLE001
            continue
    return n


def _start_folder_bind(guid: str, *, force: bool = False) -> asyncio.Future:
    """Start or join one title's folder binding; callers never own the producer."""
    _folder_sources_changed()
    if force:
        _FOLDER_FULL_DONE.discard(guid)
        _FOLDER_DONE_DEGRADED.discard(guid)
    existing = store.get_title_by_guid(guid)
    if existing:
        stale_source = _FOLDER_SOURCE_SEEN.get(guid) != _FOLDER_SOURCE_HASH
        degraded_retry = guid in _FOLDER_DONE_DEGRADED
        try:
            if force or stale_source or degraded_retry or (
                    guid not in _FOLDER_FULL_DONE
                    and len(existing.get("lines") or {}) < 6):
                task = _schedule_folder_full_fallback(
                    guid, _folder_title_hint(guid) or existing.get("title", ""),
                    str(existing.get("year") or ""), force=force)
                if (stale_source or force) and task is not None:
                    return task
        except Exception:  # noqa: BLE001
            pass
        f = asyncio.get_event_loop().create_future()
        f.set_result(existing)
        return f
    # A current-generation all-empty DONE is a legitimate final result.  There
    # may be no title row to persist without metadata, so DONE itself must stop
    # the same source epoch from being searched again.
    if guid in _FOLDER_FULL_DONE \
            and _FOLDER_SOURCE_SEEN.get(guid) == _FOLDER_SOURCE_HASH:
        f = asyncio.get_event_loop().create_future()
        f.set_result(None)
        return f
    fut = _FOLDER_BIND_FUT.get(guid)
    if fut is not None:
        return fut  # 手动刷新也先 join 本片现有任务，绝不重复扇出。
    fut = asyncio.get_event_loop().create_future()
    _FOLDER_BIND_FUT[guid] = fut

    async def _work():
        try:
            title = _folder_title_hint_cached(guid)
            if not title:
                return
            _title_src = _folder_title_src(guid)
            _folder_remember_title(
                guid, title,
                str((chart_cache.get_guid(guid) or {}).get("year") or ""),
                src="bind_hint")
            want_year = str((chart_cache.get_guid(guid) or {}).get("year") or
                            (catalog.find_brief_by_guid(guid) or {}).get("year") or "")
            source_hash = _FOLDER_SOURCE_HASH
            progress: dict = {}
            # 首帧预算 = 面向前台窗的硬上限：到点必须有一次可播提交，
            # 否则用户看到的是空墙（冷启实测 4019ms 的直接症状）。
            budget = max(0.05, float(_FOLDER_BIND_WAIT))
            agg = asyncio.create_task(_aggregate_folder_briefs(
                title, _CHART_BIND_MAXN, fast_only=True,
                soft_timeout=min(float(_FOLDER_FAST_SOFT), budget),
                include_t4=False, refresh=force, progress_out=progress))
            briefs = None
            timed_out = False
            # 早提交只有一处：`_schedule_folder_full_fallback._job`（真冷开走的那条路）。
            # 快屏路径只做到点兜底，避免同一代际两处提交。
            early = False
            _wall_t0_local = _clock.monotonic()
            try:
                briefs = await asyncio.wait_for(
                    asyncio.shield(agg), timeout=budget)
            except asyncio.TimeoutError:
                timed_out = True
            if briefs is None:
                # 到点：只用"已经到的"线路提交，绝不空提交（空墙比不提交更糟）。
                try:
                    briefs = _folder_early_rows(title, progress) or None
                except Exception:  # noqa: BLE001
                    briefs = None
            if briefs is None:
                briefs = []
            rows = list(briefs)
            _T = (storemod.STATUS_SUCCESS_ROWS, storemod.STATUS_SUCCESS_EMPTY,
                  "error", "timeout", "skipped")
            _status = dict(progress.get("source_status") or {})
            _all_settled = bool(_status) and all(
                str(v) in _T for v in _status.values())
            # 抢跑提交只发 provisional：聚合尚未返回就宣称 complete 会把"只知道部分源"的
            # 快照当成终态，后续全源结果只能靠 full 兜底再补，语义上也不算完成。
            final = (not timed_out and not early and _all_settled)
            # 全源在预算内全部终态 → 一次 complete；否则只发 content-bearing 的
            # provisional（reason 可识别为进度提交），收齐后由后台全源任务补 complete。
            phase = "complete" if final else "provisional"
            reason = "folder-fast-complete" if final else "folder-progress"
            _early_snap = fut.result() if fut.done() else None
            if isinstance(_early_snap, dict) and (_early_snap.get("lines") or {}):
                # 全源抢跑已提交并兑现了 bind future：快屏这里绝不再提交
                # （同代际双 provisional 禁令），只补一行 fast 观测日志就收工。
                _log.info("folder bind path=fast guid=%s rows=%s phase=skip "
                          "reason=early_committed title_src=%s",
                          guid, len(rows), _title_src)
                _log.info(
                    "wall_budget fast=%s slow=%s total_ms=%s guid=%s bind_ms=%s "
                    "rows=%s lines=%s early=0 lines_at_commit=%s path=fast",
                    int(_FOLDER_FAST_SOFT * 1000), int(_FOLDER_BIND_WAIT * 1000),
                    int((_clock.monotonic() - _wall_t0_local) * 1000), guid,
                    int((_clock.monotonic() - _wall_t0_local) * 1000),
                    len(rows), len(_early_snap.get("lines") or {}),
                    len(rows))
                return
            prepared = (None if not rows else _folder_prepare_generation(
                guid, title, want_year, rows,
                sources=progress.get("sources") or {},
                source_status=progress.get("source_status") or {}))
            committed = (None if prepared is None else
                         _commit_folder_generation(
                             guid, title, want_year, rows,
                             sources=progress.get("sources") or {},
                             source_status=progress.get("source_status") or {},
                             source_hash=source_hash, phase=phase,
                             revision=_folder_next_revision(guid, phase, prepared),
                             reason=reason, prepared=prepared,
                             ctx="path=fast commit=_work bind_gen=%s"
                                 % _FOLDER_BIND_GEN.get(guid, 0)))
            _schedule_folder_full_fallback(guid, title, want_year)
            _log.info("folder bind path=fast guid=%s rows=%s phase=%s title_src=%s",
                      guid, len(rows), phase, _title_src)
            # bind_ms 口径：从本次绑定开始到提交完成（含 store 落库）的墙钟毫秒；
            # 与判据 bind_ms≤1700（非早）/≤1400（早）同一口径，不含响应序列化。
            _log.info(
                "wall_budget fast=%s slow=%s total_ms=%s guid=%s bind_ms=%s rows=%s "
                "lines=%s early=%s lines_at_commit=%s path=fast",
                int(_FOLDER_FAST_SOFT * 1000), int(_FOLDER_BIND_WAIT * 1000),
                int((_clock.monotonic() - _wall_t0_local) * 1000), guid,
                int((_clock.monotonic() - _wall_t0_local) * 1000), len(rows),
                len(((committed or {}).get("brief") or {}).get("lines") or {}),
                int(bool(early)), _folder_line_count(rows))
            bound = (committed or {}).get("brief")
            if bound is not None and (committed or {}).get("accepted") \
                    and (bound.get("lines") or {}):
                if not fut.done():
                    fut.set_result(bound)
        except Exception as exc:  # noqa: BLE001
            _log.warning("folder first-screen bind failed guid=%s err=%r", guid, exc, exc_info=True)
        finally:
            if _FOLDER_BIND_FUT.get(guid) is fut:
                _FOLDER_BIND_FUT.pop(guid, None)
            if not fut.done():
                fut.set_result(None)

    _bg_task(_work())
    return fut


def prefetch_folder_binding(guid: str) -> None:
    """非阻塞预绑定：folder 详情请求时提前触发，利用详情→列表的时间窗完成搜索。

    已绑定/已在途则直接复用，不重复扇出；调用方无需 await。"""
    try:
        if store.get_title_by_guid(guid):
            return
        _start_folder_bind(guid)
    except Exception:
        pass


async def ensure_folder_bound(guid: str, *, force: bool = False) -> dict | None:
    """Bind this title on demand within the foreground budget; background work continues."""
    fut = _start_folder_bind(guid, force=force)
    try:
        # W2（beta.5）：无快照的冷片也必须能吃满墙预算（否则 1.6s 后空墙，
        # 分档等待根本没机会跑）。S1：BIND_WAIT → WALL_HARD_WAIT。
        bound = await asyncio.wait_for(asyncio.shield(fut),
                                       timeout=_FOLDER_WALL_HARD_WAIT)
        if bound:
            return bound
    except Exception:
        pass
    return store.get_title_by_guid(guid)


def chart_guid_by_media(mg: str) -> str:
    """识别请求路径里的 mg 是否属于榜单/热门片。mg 可能【本身就是 chart guid】
    （媒体库直进），也可能是其确定性 media_guid（详情页进入/已绑定），二者都要认。"""
    if mg and chart_cache.is_chart_guid(mg):
        return mg
    og = _PENDING_MEDIA_CHART.get(mg) or store.online_guid_by_media(mg)
    if og and chart_cache.is_chart_guid(og):
        return og
    # 重启后 _PENDING_MEDIA_CHART 已清空、记录也未绑定：mg 是 media_guid(chart_guid)
    # 的确定性哈希，直接在榜单缓存里反查，保证占位自修复通道仍能找到并触发绑定。
    return _chart_guid_scan(mg)


def _chart_guid_scan(mg: str) -> str:
    try:
        for cat, _t, _c in chartmod.CHART_CATEGORIES:
            for it in chart_cache.items(cat):
                g = it.get("guid")
                if g and (media_guid(g) == mg or video_guid(g) == mg):
                    return g
    except Exception:
        return ""
    return ""


def _title_for_media(mg: str) -> str:
    """media/video guid → 片名。优先用已绑定记录；未绑定时在榜单缓存里反查，
    供手切网盘线（不依赖 CMS 绑定）按片名搜索转存。"""
    try:
        b = store.resolve_media_guid(mg)
        t = (b or {}).get("title") or (b or {}).get("ep_title") or ""
        if t:
            return t
        # 网盘/小雅虚拟 mg 是哈希、不在 store 绑定里：卡片渲染时已登记
        # _PANSOU_MEDIA_MAP[mg]=(og,…)，据此还原影片身份并通过 _play_brief
        # （titles→catalog→chart→folders 快照）取片名。否则 main 手切网盘分支
        # 拿空标题只回占位、不 arm，占位分片永不 kick → 永远不出画。
        _ref = _PANSOU_MEDIA_MAP.get(mg)
        if _ref:
            _pb = _play_brief(_ref[0])
            _pt = _pb.get("title") or ""
            if _pt:
                return _pt
        og = chart_guid_by_media(mg)
        if og:
            for cat, _t, _c in chartmod.CHART_CATEGORIES:
                for it in chart_cache.items(cat):
                    if it.get("guid") == og:
                        return str(it.get("title") or "")
    except Exception:
        return ""
    return ""


# 普通库片“补齐全网同名线路”的后台状态（与榜单绑定分开，避免误判失败）：
# og -> 上次尝试时间。成功合并更多线路后线路已在记录内，可短周期复查新源。
_LINE_FILL_TS: dict[str, float] = {}
_LINE_FILL_TTL = 10 * 60
_LINE_FILL_MIN = 6   # 记录内线路数达到该值即视为已较全，不再补
# 补线并发闸门：高负载/批量浏览时避免几十个聚合任务同时抢占事件循环，
# 把海报/播放请求拖到十几秒。限制同时在途的补线任务数。
_LINE_FILL_CONCURRENCY = 8   # 补线并发（2→8：更早出线，首批即可播）
_LINE_FILL_SEM = asyncio.Semaphore(_LINE_FILL_CONCURRENCY)
_LINE_FILL_INFLIGHT_MAX = 24  # 全局在途上限：并发抬高不等于并发失控
_LINE_FILL_MAX_INFLIGHT = _LINE_FILL_INFLIGHT_MAX
_LINE_FILL_INFLIGHT = 0
# 同一影片的补线在途去重：详情页、起播、目录预热几乎同时触发时不重复跑搜索。
_LINE_FILL_RUNNING: set = set()


def start_fill_lines(og: str) -> None:
    """仅做同名同年线路数据聚合，不改变242的竞速/选线/清单/分片策略。
    最多2个后台任务；首次播放仍先用现有线路，聚合完成后重开线路菜单显示全集。

    触发点：详情页打开（用户看简介的几秒即可先补）、起播（stream/preset）、
    目录页首屏（有界）。#146 实测教训：旧实现先把 _LINE_FILL_TS 写死，
    一旦这次被并发闸门拒绝（或聚合超时），同一部片 10 分钟内再也不会补，
    线路菜单就长期只有 1 个源。现在只有任务真正跑完才记 TTL，并在途去重。"""
    if not og or chart_cache.is_chart_guid(og):
        return
    now = time.time()
    if now - _LINE_FILL_TS.get(og, 0) < _LINE_FILL_TTL:
        return
    cur = store.get_title_by_guid(og) or {}
    if len(cur.get("lines") or {}) >= _LINE_FILL_MIN:
        _LINE_FILL_TS[og] = now
        return
    if og in _LINE_FILL_RUNNING:
        return
    _LINE_FILL_RUNNING.add(og)

    async def work():
        global _LINE_FILL_INFLIGHT
        skipped = False
        try:
            if _LINE_FILL_INFLIGHT >= _LINE_FILL_MAX_INFLIGHT:
                skipped = True
                _log.info("line fill skipped inflight=%s og=%s",
                          _LINE_FILL_INFLIGHT, og)
                return
            async with _LINE_FILL_SEM:
                _LINE_FILL_INFLIGHT += 1
                try:
                    await _fill_lines_work(og, cur)
                finally:
                    _LINE_FILL_INFLIGHT -= 1
        finally:
            _LINE_FILL_RUNNING.discard(og)
            if not skipped:
                _LINE_FILL_TS[og] = time.time()

    _bg_task(work())


async def _fill_lines_work(og: str, cur: dict) -> None:
    """单个补线任务的实际工作（从 start_fill_lines 拆出，便于并发闸门控制）。"""
    try:
        title = cur.get("title") or ""
        want_year = str(cur.get("year") or "")
        want = _norm_title(title)
        if not want:
            return
        def _pick_same(briefs):
            """选同名同部：规范名完全相等；年份强一致（有年份时只接受同年，
            候选缺年份也不并入），双方都缺年份才放宽，防止同名不同片串源。"""
            best = None
            for b in briefs or ():
                nb = _norm_title(b.get("title", ""))
                by = str(b.get("year") or "")
                if nb != want:
                    continue
                if (want_year or by) and by != want_year:
                    continue
                if best is None or len(b.get("lines") or {}) > \
                        len(best.get("lines") or {}):
                    best = b
            return best

        async def _gather(fast_only: bool, soft: float):
            return await asyncio.wait_for(
                _aggregate_briefs(title, maxn=20, fast_only=fast_only,
                                  soft_timeout=soft), timeout=soft + 6.0)

        lines = dict(cur.get("lines") or {})
        added = 0
        pick = _pick_same(await _gather(True, 6.0))
        for lk, eps in ((pick or {}).get("lines") or {}).items():
            if eps and lk not in lines:
                lines[lk] = eps
                added += 1
        if not added:
            # 快源聚合没带来新线（用户源以 TVBox/guard 为主时是常态）：再做一轮
            # 全源聚合。仍然是「同名同年」数据聚合、后台有界执行，不阻塞起播，
            # 只影响线路菜单里可切换的条数（#146：找到了一个源就不继续找）。
            try:
                pick = _pick_same(await _gather(False, 8.0))
            except Exception:  # noqa: BLE001
                pick = None
            for lk, eps in ((pick or {}).get("lines") or {}).items():
                if eps and lk not in lines:
                    lines[lk] = eps
                    added += 1
        if not added:
            return
        merged = dict(cur)
        merged["lines"] = lines
        # 保持当前记录身份（og 不变，播放链/历史不断），只扩充线路
        merged["guid"] = og
        store.remember_merged([merged])
        _log.info("补线: 《%s》 +%d 条 (共 %d 条线路)",
                  title, added, len(lines))
        # 补进了更多源后重选本片最快线：
        #  - 此前【没有任何预测】（首探时目录片只有单一源/尚无廉价 m3u8，未形成冠军）
        #  - 或只预测到慢档（≥SLOW_SEC）
        # 都要清掉并在更全的候选里重新预热，否则这类片补线后永远不会再被预热，
        # 首次点击只能现场冷竞速 ~2.4s。
        try:
            ekey = f"{og}|0"
            lat = linepredict.latency(ekey)
            if lat is None or lat >= linepredict.SLOW_SEC:
                if lat is not None:
                    linepredict.invalidate(ekey)
                linepredict.clear_inflight(ekey)
                schedule_prewarm_title(og, 0)
        except Exception:
            pass
    except asyncio.TimeoutError:
        # 高负载下补线超时是常态，降级为 debug，不打 traceback 刷屏/占用 IO
        _log.debug("补线超时 og=%s", og)
    except Exception:
        _log.debug("补线失败 og=%s", og, exc_info=True)


async def resolve_chart_by_media(mg: str) -> dict | None:
    """播放页内用 media_guid 找回榜单片并等待其后台绑定完成。"""
    target = store.resolve_media_guid(mg)
    if target:
        return target
    og = chart_guid_by_media(mg)
    if og:
        await resolve_chart(og)
        _PENDING_MEDIA_CHART.pop(mg, None)
        return store.resolve_media_guid(mg)
    return None


def _instant_play_response(mg: str, body_video_guid: str = ""):
    """榜单源尚未绑定时的瞬时播放返回：先把播放器带进加载页，真正匹配延后到 preset。"""
    play_link = f"{ONLINE_PREFIX}/{mg}/preset.m3u8?index=0"
    return JSONResponse({"code": 0, "msg": "", "data": {
        "audio_guid": "", "audio_index": -1, "hls_time": 6,
        "is_subtitle_external": 0, "media_guid": mg,
        "play_link": play_link, "subtitle_guid": "", "subtitle_index": -1,
        "subtitle_link": "", "video_guid": body_video_guid or vg_for(mg),
        "video_index": 0, "wrapper": "HLS",
        "non_fatal_errno": None, "video_encoder": "",
        "not_supported_resolution": "", "supported_highest_resolution": ""}})


def _instant_stream_payload(mg: str):
    """与 _instant_play_response 配套：只返回最小可播元数据，绝不等待搜源。"""
    f = {
        "guid": mg, "path": "在线/加载中.m3u8", "file_name": "加载中.m3u8",
        "size": 0, "timestamp": 0, "type": 1, "sort_num": 0, "can_play": 1,
        "play_error": "", "create_time": 0, "update_time": 0,
        "parent_fv_guid": "", "file_birth_time": 0, "progress_thumb_hash_dir": "",
    }
    v = {
        "media_guid": mg, "title": "", "guid": vg_for(mg),
        "resolution_type": "1080p", "color_range_type": "SDR",
        "codec_name": "h264", "codec_type": "video", "color_range": "tv",
        "profile": "High", "index": 0, "width": 1920, "height": 1080,
        "coded_width": 0, "coded_height": 0, "display_aspect_ratio": "16:9",
        "pix_fmt": "yuv420p", "level": "40", "color_space": "",
        "color_transfer": "", "color_primaries": "", "duration": 0,
        "dv_profile": 0, "refs": 1, "r_frame_rate": "25 fps",
        "avg_frame_rate": "25 fps", "bits_per_raw_sample": "8", "bps": 0,
        "progressive": 1, "bit_depth": 8, "wrapper": "HLS",
        "create_time": 0, "update_time": 0, "rotation": 0, "ext1": 0,
        "is_bluray": False,
    }
    return {
        "files": [f], "video_streams": [v], "audio_streams": [],
        "subtitle_streams": [], "qualities": [], "cloud_storage_info": None,
    }


def _instant_stream_response(mg: str):
    return JSONResponse({"code": 0, "msg": "",
                         "data": _instant_stream_payload(mg)})


def _no_source_response():
    # 明确属于我们的在线榜单片、但源解析失败/暂无线路：返回本地可识别错误，
    # 不能转发官方（它不认识虚拟 media guid，会报“权限不足/Auth Failed”）。
    return JSONResponse({"code": 4001, "msg": "暂无可用在线片源，请稍后重试或切换其他影片",
                         "data": None}, status_code=200)


def hot_cat_title(cat: str) -> str:
    for c, title, _ in HOT_CATEGORIES:
        if c == cat:
            return title
    return HOT_DEFAULT_TITLE


def hot_cat_category(cat: str) -> str:
    for c, _, mdbcat in HOT_CATEGORIES:
        if c == cat:
            return mdbcat
    return "Mix"


def is_hot_guid(guid: str) -> bool:
    return guid in HOT_GUID_CAT or guid == HOT_LEGACY_GUID


def b64e(u: str) -> str:
    return base64.urlsafe_b64encode(u.encode()).decode().rstrip("=")


def b64d(s: str) -> str:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4)).decode()


async def _pan_cache_cleanup_once() -> dict:
    """对已登录的夸克/UC/阿里各执行一次过期转存清理（lite 无 pan 模块则跳过）。"""
    out = {}
    try:
        ttl = int(float(config.get().get("pan_cache_ttl_hours", 6) or 6)) * 3600
    except (TypeError, ValueError):
        ttl = 6 * 3600
    for name, modname in (("quark", "pan"), ("uc", "panuc"), ("ali", "panali")):
        try:
            mod = __import__(modname)
        except Exception:
            continue
        try:
            if not getattr(mod, "logged_in", lambda: False)():
                continue
            res = await asyncio.to_thread(mod.cleanup_expired, ttl)
            if res and res.get("deleted"):
                _log.info("网盘缓存清理 %s 删除=%d 释放=%.1fMB",
                          name, res.get("deleted", 0),
                          res.get("freed", 0) / 1048576)
            out[name] = res
        except Exception:
            _log.info("网盘缓存清理失败 %s", name, exc_info=True)
    return out




async def lifespan(app: FastAPI):
    # 启动清扫写盘中断留下的 state/*.tmp 孤儿（发布/重启打断 dense 快照落盘），
    # 只删 10 分钟前的临时文件，正在写的新 tmp 不受影响。
    try:
        _swept = catalogmod.sweep_stale_tmp()
        if _swept.get("removed"):
            _log.info("stale state tmp swept on startup: removed=%s bytes=%s",
                      _swept["removed"], _swept["bytes"])
    except Exception as exc:  # noqa: BLE001
        _log.warning("stale state tmp sweep failed: %r", exc)
    # 内存预算：小内存机器（1G/2G）按档位收紧缓存，并注册可裁剪的缓存回调。
    # 只裁可重建的搜索/首屏缓存，绝不触碰播放清单、线路记忆与在途请求。
    try:
        import memguard as _mg
        _mg.register("catalog", catalog.trim_memory)
        _mg.register("search_cache", trim_search_caches)
        try:
            import titleposter as _tp
            _mg.register("titleposter", _tp.trim)
        except Exception:  # noqa: BLE001
            pass
        _mg.start_watchdog()
        _log.info("memory guard ready: %s", _mg.describe())
    except Exception as exc:  # noqa: BLE001
        _log.warning("memory guard unavailable: %r", exc)
    try:
        import guard_native_engine as _guard_engine
        _guard_engine.start_reaper()
    except Exception as exc:  # noqa: BLE001
        _log.info("guard resident reaper unavailable: %r", exc)
    # 先从磁盘恢复榜单/热门缓存：重启后内存为空，若不 load，热门媒体库的
    # media_guid 无法反查到 chart_guid（chart_guid_by_media/_chart_guid_scan 都依赖
    # 这份缓存），hls_main 拿不到任何线路、只能一直回“加载中”占位；海量媒体库不依赖
    # 榜单缓存故表现为秒播。磁盘恢复是同步本地 IO，先让热门库立即可用，后台再联网刷新。
    try:
        chart_cache.load()
    except Exception as exc:  # noqa: BLE001
        _log.warning("chart cache load on startup failed: %s", exc)
    # 启动孤儿清扫：重启后内存表为空，宽限外的 .mkv 必然是孤儿。
    try:
        _relay_sweep_all(set())
    except Exception as exc:  # noqa: BLE001
        _log.warning("iOS relay orphan sweep on startup failed: %r", exc)
    # 方案B：从磁盘恢复榜单绑定（线路），重启后热门片无需重新全网搜源
    try:
        _n = _restore_chart_bindings()
        if _n:
            _log.info("chart bindings restored on startup: %d", _n)
    except Exception as exc:  # noqa: BLE001
        _log.warning("chart binding restore failed: %s", exc)
    # 弹幕可选组件：默认关闭。开启且本地已安装时后台拉起 Node 子进程；
    # 任何失败都只记日志，不参与播放路径。
    try:
        _dmsg = config.get()
        if bool(_dmsg.get("danmaku_enabled")) and bool(_dmsg.get("danmaku_autostart", True)):
            if danmaku.installed() and not danmaku.running():
                asyncio.create_task(asyncio.to_thread(danmaku.start))
    except Exception as exc:  # noqa: BLE001
        _log.warning("danmaku autostart skipped: %r", exc)
    # 小雅/原生线路：后台预热 catvod 侧车 JVM。侧车只在首次调用时启动，
    # 管理页第一次打开 /catvod/home 要等 7s+ 冷启动；这里在服务起来后异步拉起，
    # 用户点进来即热态。只在小雅已配置时预热，不联网、不占播放线程。
    async def _catvod_warm_once():
        await asyncio.sleep(8)
        try:
            if not features.CATVOD:
                return
            import catvod as _cv
            if not _cv.available() or not str(_cv.XIAOYA.get("server") or "").strip():
                return
            info = await asyncio.to_thread(_cv.warm)
            _log.info("catvod sidecar warmed: %s", info)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            _log.info("catvod sidecar warm skipped: %r", exc)
    app.state.catvod_warm_task = asyncio.create_task(_catvod_warm_once())
    # 方案B：同时恢复冠军线记忆（重启即秒播，不用现建播放清单）
    try:
        if prewarm_persist_mode():
            linepredict.set_persist(True)
    except Exception:  # noqa: BLE001
        pass
    # 网盘转存缓存定时清理（默认保留 6h，每小时检查；配置关闭则不跑）。
    async def _pan_cache_loop():
        try:
            await asyncio.sleep(90)  # 启动后等服务稳定再首轮
            while True:
                try:
                    if bool(config.get().get("pan_cache_cleanup_enabled", True)):
                        await _pan_cache_cleanup_once()
                except Exception:
                    pass
                # 定时清理间隔（默认 6 小时，可配置）：到期转存资源按 TTL 清理，
                # 防止持续转存撑爆网盘容量。
                try:
                    _iv = int(float(config.get().get(
                        "pan_cache_cleanup_interval_hours", 6) or 6))
                except (TypeError, ValueError):
                    _iv = 6
                await asyncio.sleep(max(1, _iv) * 3600)
        except asyncio.CancelledError:
            pass
    app.state.pan_cache_task = asyncio.create_task(_pan_cache_loop())

    # 红果容器版本自动检查（只读 registry + docker inspect，不升级、不改容器）：
    # 升级仍由显式一键接口触发，这里只负责把"有新版本"刷新进
    # state/update-status.json，插件管理页打开即可看到提醒。
    # HONGGUO_UPDATE_CHECK_S<=0 关闭；默认 6 小时，抖动 ±10%（可 patch 的 random.uniform）。
    try:
        _hg_check_interval = float(os.environ.get("HONGGUO_UPDATE_CHECK_S", "21600") or 21600)
    except (TypeError, ValueError):
        _hg_check_interval = 21600.0

    async def _hongguo_update_loop(interval: float):
        try:
            import hongguo_deploy as _hg
        except ImportError:
            # 公开构建会 strip 私有块，模块可能整体不存在：跳过而不是让启动失败。
            _log.info("hongguo update auto-check skipped: hongguo_deploy unavailable")
            return
        except Exception as exc:  # noqa: BLE001
            _log.warning("hongguo update auto-check unavailable err=%r", exc)
            return
        await asyncio.sleep(min(120.0, interval))
        while True:
            try:
                data = await asyncio.to_thread(_hg.check_update, None, False)
                if data.get("update_available"):
                    _log.info("hongguo update available current=%s latest=%s",
                              (data.get("current") or {}).get("version", ""),
                              (data.get("latest") or {}).get("version", ""))
                else:
                    _log.info("hongguo update check status=%s message=%s",
                              data.get("status", ""), data.get("message", ""))
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                # 每轮只一条 warning，不刷屏；失败明细由 check_update 自身写进
                # update-status.json（status/error/checked_at），管理页能看到"上次检查失败"。
                _log.warning("hongguo update auto-check failed err=%r", exc)
            try:
                await asyncio.sleep(random.uniform(interval * 0.9, interval * 1.1))
            except asyncio.CancelledError:
                raise

    if _hg_check_interval > 0:
        app.state.hongguo_update_task = asyncio.create_task(
            _hongguo_update_loop(_hg_check_interval))
    else:
        app.state.hongguo_update_task = None
        _log.info("hongguo update auto-check disabled by HONGGUO_UPDATE_CHECK_S")

    app.state.up = httpx.AsyncClient(
        transport=httpx.AsyncHTTPTransport(uds=UPSTREAM_SOCK),
        timeout=httpx.Timeout(120), trust_env=False)
    app.state.ext = httpx.AsyncClient(
        timeout=httpx.Timeout(30), trust_env=False, follow_redirects=True)
    # 海报专用客户端：与预热/播放的 ext 连接池隔离，避免全量预热等后台任务耗尽连接
    # 或污染 keepalive 后海报请求被拖到几十秒。限制并发连接，读超时单独收窄。
    # keepalive 与并发同宽、存活 300s：海报墙翻页/二次打开/隔几分钟再浏览
    # 都能复用图床 TLS 连接，省掉每个图床 0.6~1.6s 的 TCP+TLS 重建；仍是
    # 纯透传，不做任何服务端缓存。
    app.state.poster_http = httpx.AsyncClient(
        timeout=httpx.Timeout(connect=8.0, read=15.0, write=10.0, pool=5.0),
        trust_env=False, follow_redirects=True,
        limits=httpx.Limits(max_connections=32, max_keepalive_connections=32,
                            keepalive_expiry=300.0))
    app.state.stop_hot = asyncio.Event()
    app.state.hot_task = asyncio.create_task(_hot_worker(app))
    # 重启后后台预热热门四库首屏（纯 CMS 冠军线），消除冷启动首批片慢/无线路
    app.state.startup_warm = asyncio.create_task(startup_prewarm_hot())

    # 运行期也会留下 *.tmp 快照孤儿（启动清扫只能覆盖上一次运行留下的）：
    # 首次 5 分钟后扫一遍，之后每 30 分钟一次，只删 10 分钟以上没动的文件。
    async def _state_tmp_sweep_loop():
        while True:
            await asyncio.sleep(300 if not getattr(app.state, "_tmp_sweep_once", False) else 1800)
            app.state._tmp_sweep_once = True
            try:
                res = await asyncio.to_thread(catalogmod.sweep_stale_tmp)
                if res.get("removed"):
                    _log.info("stale state tmp swept: removed=%s bytes=%s",
                             res.get("removed"), res.get("bytes"))
            except Exception:
                pass
    app.state.tmp_sweep_task = asyncio.create_task(_state_tmp_sweep_loop())

    # 源健康画像：每 5 分钟把内存统计落盘一次（热路径零 IO）
    async def _health_flush_loop():
        while True:
            await asyncio.sleep(300)
            try:
                await asyncio.to_thread(sourcehealth.flush)
            except Exception:
                pass
    app.state.health_task = asyncio.create_task(_health_flush_loop())


    # 后台只读检查 GitHub 更新（仅提示，绝不自动安装）
    app.state.stop_update = asyncio.Event()
    app.state.update_task = asyncio.create_task(
        updater.periodic_loop(app.state.stop_update))

    # 订阅按各自周期有界刷新：单次≤5、并发≤2、连续失败3次暂停；
    # 失败保留旧源，不在起播/搜索关键路径执行。
    async def _refresh_subscription(url: str):
        class _Req:
            async def json(self):
                return {"url": url}
        resp = await ext_import_subscription(_Req())
        if resp.get("code") != 0:
            raise RuntimeError(resp.get("msg") or "订阅刷新失败")
    import subscriptions as _subs
    app.state.subscription_task = _subs.start_scheduler(_refresh_subscription)

    # 不再创建 Android resident/autostart 任务。

    try:
        yield
    finally:
        app.state.stop_hot.set()
        app.state.hot_task.cancel()
        try:
            app.state.pan_cache_task.cancel()
        except Exception:
            pass
        for _cont in list(_FOLDER_CONT_TASKS):
            _cont.cancel()
        if _FOLDER_CONT_TASKS:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait(list(_FOLDER_CONT_TASKS), timeout=2.0)
        _hg_update_task = getattr(app.state, "hongguo_update_task", None)
        if _hg_update_task is not None:
            _hg_update_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await _hg_update_task
        try:
            await app.state.hot_task
        except (asyncio.CancelledError, Exception):
            pass
        try:
            app.state.health_task.cancel()
        except Exception:
            pass
        try:
            await asyncio.to_thread(sourcehealth.flush)
        except Exception:
            pass
        try:
            import guard_native_engine as _guard_engine
            await _guard_engine.stop_reaper()
        except Exception:
            pass
        # 退出前落盘：限频/debounce 写盘多为 daemon Timer，进程退出即杀，
        # 未 flush 的进度/榜单绑定/目录快照/网盘映射会丢（审计 P2）。
        # 各 flush 幂等、独立吞异常，合计不阻塞退出超过 ~2s。
        def _shutdown_flush() -> None:
            for _name, _fn in (
                    ("history", lambda: history.flush()),
                    ("chartbind", lambda: chartbind.bind_store.flush()),
                    ("store", lambda: store.flush(wait=False)),
                    ("catalog", lambda: getattr(catalog, "flush", lambda: None)()),
                    ("pansou", _pansou_flush_media_map)):
                try:
                    _fn()
                except Exception as _exc:
                    _log.warning("shutdown flush %s failed: %r", _name, _exc)
        try:
            await asyncio.wait_for(asyncio.to_thread(_shutdown_flush), timeout=2.0)
        except Exception:
            pass
        try:
            app.state.stop_update.set()
            app.state.update_task.cancel()
            await app.state.update_task
        except (asyncio.CancelledError, Exception):
            pass
        if t4_media is not None:
            await t4_media.metadata.close()
        await app.state.up.aclose()
        await app.state.ext.aclose()
        # 关闭前把防抖未落盘的小雅 guid 与在线资源缓存同步写一次。
        try:
            await asyncio.to_thread(_xiaoya_close_media_map)
        except Exception:
            pass
        try:
            await asyncio.to_thread(store.close)
        except Exception:
            pass
        try:
            danmaku.stop()
        except Exception:
            pass


async def _hot_worker(app: FastAPI):
    """榜单 + 海量库路由后台刷新。启动先读旧缓存，稍等再刷新；之后按配置轮询。"""
    await asyncio.sleep(4)
    while not app.state.stop_hot.is_set():
        cfg = config.get()
        charts_on = cfg.get("hot_library_enabled", True)
        catalog_on = cfg.get("catalog_library_enabled", True)
        interval = max(1800, int(cfg.get("hot_refresh_interval", 6 * 3600)))
        if charts_on and chart_cache.stale(interval):
            try:
                await asyncio.wait_for(chart_cache.refresh(force=True),
                                       timeout=chartmod.REFRESH_TIMEOUT)
            except asyncio.TimeoutError:
                _log.warning("chart refresh timed out; keeping previous cache")
            except Exception as exc:
                _log.warning("chart refresh failed, keeping previous cache: %s", exc)
        if catalog_on and catalog.routes_stale():
            try:
                await asyncio.wait_for(
                    catalog.refresh_routes(config.enabled_sources()),
                    timeout=90)
            except Exception as exc:
                _log.warning("catalog routes failed: %s", exc)
        try:
            await asyncio.wait_for(app.state.stop_hot.wait(), timeout=300)
        except asyncio.TimeoutError:
            pass


app = FastAPI(lifespan=lifespan)

import logging
_log = logging.getLogger("fnmedia")


# 审核修复（L24）：后台任务强引用保活。裸 create_task 的任务只被事件循环弱引用，
# GC 可在途中回收 → 单飞 producer 被取消时 fut 永不完成、请求挂死；长驻 loop
# 被回收则预热/海报静默停摆。统一走强引用集合 + 完成回调（异常落日志，不再静默）。
_BG_TASKS: set = set()


def _bg_done(t) -> None:
    _BG_TASKS.discard(t)
    if not t.cancelled():
        exc = t.exception()
        if exc is not None:
            _log.warning("bg task failed: %r", exc)


def _bg_task(coro):
    t = asyncio.get_running_loop().create_task(coro)
    _BG_TASKS.add(t)
    t.add_done_callback(_bg_done)
    return t
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
# 关闭 httpx/httpcore 每条请求一行的 INFO 噪音（建库/资源站轮询会刷爆日志）；
# 保留我们自己在 uvicorn/fnmedia logger 中打印的访问日志。
for _noisy in ("httpx", "httpcore", "httpcore.http11", "httpcore.connection",
               "httpcore._sync.connection", "httpcore._async.connection"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)


def _diagnostic_query(request: Request) -> str:
    return urllib.parse.urlencode([
        (k, "<redacted>" if k.lower() in (
            "playlink", "play-link", "token", "authorization") else v)
        for k, v in request.query_params.multi_items()])


@app.middleware("http")
async def _access(request: Request, call_next):
    started = _clock.monotonic()
    # 在线播放历史按飞牛账号分区（issue #5）：为本次请求设置当前用户上下文。
    # fnusers 带 30s 缓存，识别失败/无 token 落到全局分区，行为同旧版。
    # /v/api/v1/media/range 也必须识别账号：它在这里计算 iOS 续播 start，
    # 漏掉该前缀会读空的全局历史并额外启动一路从 0 秒下载的 ffmpeg。
    _hist_tokens = None
    try:
        if request.url.path.startswith(("/v/api/v1/play/", "/v/api/v1/item/",
                                        "/v/api/v1/play", "/v/api/v1/media/",
                                        "/v/api/v1/favorite",
                                        "/v/media/online", "/v/api/ext/skip-marks")):
            _u = fnusers.resolve(request)
            if _u.get("known"):
                _hist_tokens = histmod.set_current_user(
                    _u.get("guid"), bool(_u.get("is_admin")))
    except Exception:
        _hist_tokens = None
    try:
        resp = await call_next(request)
    finally:
        if _hist_tokens is not None:
            histmod.reset_current_user(_hist_tokens)
    p = request.url.path
    if "/api/" in p or p.startswith(ONLINE_PREFIX) or p.startswith("/v/media"):
        query = _diagnostic_query(request)
        _log.info("%s %s -> %s client=%s elapsed_ms=%d", request.method,
                  (p + ("?" + query if query else ""))[:120],
                  resp.status_code, _client_of(request).label,
                  int((_clock.monotonic() - started) * 1000))
    _live_record(request, resp.status_code, p)
    return resp


# 实时诊断：需要展示的播放链路路径 -> 阶段标签
_LIVE_STAGES = [
    ("/v/api/v1/mediadb/list", "library", "local"),
    ("/v/api/v1/mdb/", "library", "local"),
    ("/v/api/v1/mediadb/sum", "library", "mixed"),
    ("/v/api/v1/item/list", "browse", "local"),
    ("/v/api/v1/search/list", "search", "mixed"),
    ("/v/api/v1/item/", "detail", "mixed"),
    ("/v/api/v1/season/list", "season", "local"),
    ("/v/api/v1/episode/list", "episode", "local"),
    ("/v/api/v1/stream/list", "streams", "local"),
    ("/v/api/v1/play/info", "play", "local"),
    ("/v/api/v1/stream", "play", "local"),
    ("/v/api/v1/play/play", "play", "local"),
    ("/v/api/v1/media/range/", "media", "local"),
    ("/v/api/v1/favorite/list", "favorite", "mixed"),
    ("/v/api/v1/play/list", "history", "mixed"),
]
# 即使走了官方透传，也属于“本地与官方合并”的路径（不能简单判为纯透传）
_LIVE_MERGE_PATHS = {"/v/api/v1/mediadb/list", "/v/api/v1/mediadb/sum",
                     "/v/api/v1/search/list",
                     "/v/api/v1/favorite/list", "/v/api/v1/play/list"}


def _live_stage(p: str):
    for pref, stage, origin in _LIVE_STAGES:
        if p.startswith(pref):
            return stage, origin
    if p.startswith(ONLINE_PREFIX):
        if p.endswith(".m3u8"):
            return "hls", "local"
        if p.endswith("/seg"):
            return "seg", "local"
        if p.endswith("/direct"):
            return "direct", "local"
        return "media", "local"
    return None, None


def _live_target_for(path: str, query_params) -> tuple[str, str]:
    """尽力从播放 URL 的 mg 反查片名与线路，仅用于实时展示。"""
    try:
        mg = ""
        if path.startswith(ONLINE_PREFIX):
            mg = path[len(ONLINE_PREFIX) + 1:].split("/", 1)[0]
        elif path.startswith("/v/api/v1/media/range/"):
            mg = path.rsplit("/", 1)[-1]
        if mg:
            tgt = store.resolve_media_guid(mg)
            if tgt:
                title = (tgt.get("ep_title") or tgt.get("title") or "")[:40]
                return title, str(tgt.get("line") or "")
    except Exception:
        pass
    return "", ""


def _live_record(request: Request, status: int, path: str) -> None:
    try:
        stage, default_origin = _live_stage(path)
        if not stage:
            return
        touched_up = bool(getattr(request.state, "live_upstream", False))
        origin = getattr(request.state, "live_origin", "") or (
            "mixed" if touched_up and path in _LIVE_MERGE_PATHS
            else ("upstream" if touched_up else default_origin))
        looked_title, looked_line = _live_target_for(path, request.query_params)
        title = str(getattr(request.state, "live_title", "") or looked_title or "")
        line = str(getattr(request.state, "live_line", "") or "")
        if not line:
            line = str(request.query_params.get("line", "") or looked_line or "")
        ip = request.headers.get("x-real-ip") or \
            request.headers.get("x-forwarded-for", "").split(",")[0].strip() or \
            (request.client.host if request.client else "")
        note = ""
        if status >= 400:
            note = {403: "源站鉴权拒绝", 404: "无此片源/线路",
                    500: "服务端错误", 502: "上游抓取失败",
                    503: "暂无可播片源", 504: "上游超时"}.get(status, "请求失败")
        livemod.record(request.headers.get("user-agent", ""), ip,
                       request.method, path, _diagnostic_query(request), status,
                       origin, title=title, stage=stage, note=note, line=line)
    except Exception:
        pass  # 诊断本身绝不影响正常请求


def up_client(req: Request) -> httpx.AsyncClient:
    return req.app.state.up


def ext_client(req: Request) -> httpx.AsyncClient:
    return req.app.state.ext


def self_client(req: Request | None = None) -> httpx.AsyncClient:
    """本应用自调用客户端：经 unix socket 直达自身，端口无关（全端口兼容）。

    惰性构建并缓存于 app.state；supervise 未接管（无 SELF_SOCK）时回退 ext。
    无 Request 的后台任务可传 None，直接用全局 app。
    """
    st = (req.app if req is not None else app).state
    cli = getattr(st, "self_cli", None)
    if cli is not None and not cli.is_closed:
        return cli
    if not os.path.exists(SELF_SOCK):
        return st.ext
    cli = httpx.AsyncClient(
        transport=httpx.AsyncHTTPTransport(uds=SELF_SOCK),
        timeout=httpx.Timeout(30), trust_env=False, follow_redirects=True)
    st.self_cli = cli
    return cli


def _poster_http(req: Request) -> httpx.AsyncClient:
    """海报专用客户端（连接池与预热/播放隔离）；未就绪时回退 ext。"""
    try:
        c = req.app.state.poster_http
        if c is not None and not c.is_closed:
            return c
    except Exception:
        pass
    return req.app.state.ext


def src_client(req: Request) -> httpx.AsyncClient:
    """访问资源站取源（搜索/分类/探测/解析播放地址）的客户端。

    遵循「源代理」开关 source_proxy_mode：off 直连 / on 全走代理 /
    auto 直连失败按主机自动切代理。代理 URL 或模式变化时惰性重建。
    媒体分片/海报等流量仍走直连 ext_client，不增加代理带宽。"""
    px = netutil.source_proxy()
    mode = netutil.proxy_mode()
    st = req.app.state
    cur = getattr(st, "src_proxy_key", None)
    key = (mode, px)
    if not hasattr(st, "src") or cur != key:
        old = getattr(st, "src", None)
        # px=None：交给 netutil 按模式构造（auto 时为自适应客户端）
        st.src = netutil.async_client(timeout=30.0)
        st.src_proxy_key = key
        st.src_proxy_url = px
        if old is not None:
            try:
                _bg_task(old.aclose())
            except Exception:
                pass
    return st.src


# 源站/CDN 偶发抖动（keep-alive 失效、瞬时 5xx/429、读超时）在长视频播放中必然出现。
# 一次失败就给播放器 502 会表现为“播到一半弹出播放出错”。所有外站 GET
# （m3u8、分片、密钥、直链）统一走带退避的重试。
_RETRY_STATUS = {429, 500, 502, 503, 504}
_RETRIABLE_EXC = (httpx.TimeoutException, httpx.TransportError)


async def ext_get_retry(req: Request, url: str, headers: dict | None = None,
                        *, tries: int = 3, timeout: float | None = 20.0,
                        follow_redirects: bool | None = None):
    """带重试的外站 GET。成功（2xx/3xx 或不可重试状态码）即返回；网络异常或
    可重试状态码指数退避后重试，最后一次把原始响应/异常交给调用方。"""
    client = _self_or(ext_client(req), req, url)
    last_exc: Exception | None = None
    r = None
    for attempt in range(tries):
        try:
            _kw = ({} if follow_redirects is None
                   else {"follow_redirects": follow_redirects})
            r = await client.get(url, headers=headers or {}, timeout=timeout,
                                 **_kw)
            if r.status_code not in _RETRY_STATUS or attempt == tries - 1:
                return r
            await r.aclose()
        except _RETRIABLE_EXC as exc:
            last_exc = exc
        if attempt < tries - 1:
            await asyncio.sleep(0.25 * (2 ** attempt))
    if last_exc is not None:
        raise last_exc
    return r  # type: ignore[return-value]


# 透传上游响应头时必须丢弃的 hop-by-hop / 会与本代理冲突的头。
_HOP_HEADERS = {"connection", "content-length", "content-encoding",
                "transfer-encoding", "keep-alive", "upgrade", "proxy-authenticate",
                "proxy-authorization", "te", "trailers", "host",
                # server/date 由本服务 uvicorn 自行生成；透传上游会出现重复的
                # server/date 同名头，移动/TV 严格播放器可能判为非法响应（http error）。
                "server", "date"}
# 上游资源站常自带 CORS 头；若再叠加我们的 ACAO，会产生重复 Access-Control-* 头，
# 属于非法响应（同名头出现多次且可能取值冲突）。Web 端通常容忍，但移动/TV 的严格
# 播放器会直接判 “http error”。统一丢弃上游 CORS 头，由本服务单点签发。
_UPSTREAM_CORS_HEADERS = {
    "access-control-allow-origin", "access-control-allow-methods",
    "access-control-allow-headers", "access-control-allow-credentials",
    "access-control-max-age", "access-control-expose-headers",
}


def _safe_response_headers(src, drop: "set[str] | None" = None) -> "dict[str, str]":
    """把上游响应头过滤成可安全回传的 latin-1 头字典。

    关键修复：不少资源站会在 Content-Disposition / Set-Cookie / 自定义头里塞中文
    （如 filename="第一集.ts"）。HTTP 头只允许 latin-1，原值直接交给 Starlette 会抛
    UnicodeEncodeError 导致整个响应 500，播放器拉到该分片/清单即“播放出错”。
    这里：①丢 hop-by-hop 与调用方指定头；②值无法 latin-1 编码的头一律丢弃
    （Content-Disposition 对解码无意义），绝不因一个头毁掉整个播放响应。
    """
    blocked = _HOP_HEADERS | _UPSTREAM_CORS_HEADERS | (drop or set())
    out: dict[str, str] = {}
    for k, v in src.items():
        if k.lower() in blocked:
            continue
        try:
            v.encode("latin-1")
        except (UnicodeEncodeError, AttributeError):
            continue  # 非 latin-1（含中文）头：对播放无价值，丢弃
        out[k] = v
    return out


async def ext_get_stream_retry(req: Request, url: str, headers: dict | None = None,
                               *, tries: int = 3, timeout: float | None = 20.0,
                               follow_redirects: bool | None = None):
    """与 ext_get_retry 相同的退避/状态语义，但不预读响应体。

    仅供普通 HLS 分片做真实边下边传；调用方必须负责关闭响应。需要 AES 解密、
    PNG 剥壳、网盘 Cookie 或非 identity 编码时，仍可 await aread() 后走整段路径。
    """
    client = _self_or(ext_client(req), req, url)
    last_exc: Exception | None = None
    r = None
    for attempt in range(tries):
        try:
            request = client.build_request("GET", url, headers=headers or {},
                                           timeout=timeout)
            _kw = ({} if follow_redirects is None
                   else {"follow_redirects": follow_redirects})
            r = await client.send(request, stream=True, **_kw)
            if r.status_code not in _RETRY_STATUS or attempt == tries - 1:
                return r
            await r.aclose()
        except _RETRIABLE_EXC as exc:
            last_exc = exc
            if r is not None:
                try:
                    await r.aclose()
                except Exception:
                    pass
                r = None
        if attempt < tries - 1:
            await asyncio.sleep(0.25 * (2 ** attempt))
    if last_exc is not None:
        raise last_exc
    return r  # type: ignore[return-value]


async def forward_upstream(request: Request) -> Response:
    """原样透传官方后端（走 unix socket）。"""
    # 实时诊断：标记本请求接触过官方后端
    try:
        request.state.live_upstream = True
    except Exception:
        pass
    client = up_client(request)
    url = "http://localhost" + request.url.path
    if request.url.query:
        url += "?" + request.url.query
    body = await request.body()
    headers = {k: v for k, v in request.headers.items()
               if k.lower() not in ("connection", "content-length", "host")}
    headers["Host"] = "localhost"
    try:
        r = await client.request(request.method, url, headers=headers, content=body)
    except Exception as exc:
        return JSONResponse({"code": -1, "msg": f"upstream {type(exc).__name__}", "data": None},
                            status_code=502)
    resp_headers = _safe_response_headers(r.headers)
    return Response(content=r.content, status_code=r.status_code,
                    headers=resp_headers,
                    media_type=r.headers.get("content-type"))


# ---------------------------------------------------------------- 弹幕注入
# fnOS 影视 Web 前端的页面（/v/…）与脚本都经 nginx 转到本进程的 unix socket，
# 所以不用改官方静态文件：在 HTML 响应里补一个 <script src="/v/danmaku/inject.js" defer>
# 就能让播放器页带上弹幕层。注入只在弹幕组件可用时进行，组件关闭时完全不碰响应体。
_DANMAKU_INJECT_TAG = '<script src="/v/danmaku/inject.js" defer></script>'
_DANMAKU_INJECT_MARK = "/v/danmaku/inject.js"


def _dm_want_inject() -> bool:
    """弹幕组件可用（自建实例在跑 / 填了外部实例 / 开关打开）才注入。"""
    try:
        return bool(danmaku.enabled() or danmaku._external() or danmaku.running())
    except Exception:
        return False


def _dm_inject_html(data: bytes, encoding: str) -> bytes | None:
    """把注入标签塞进 HTML 的 </body> 前；返回 None 表示不改（调用方原样返回）。

    响应可能是 gzip/deflate 压缩的：先解压再改写，改写后不重新压缩，
    由调用方去掉 content-encoding/length（HTML 只有几 KB，省一次压缩更稳）。
    """
    enc = (encoding or "").strip().lower()
    try:
        if enc == "gzip":
            raw = gzip.decompress(data)
        elif enc == "deflate":
            raw = zlib.decompress(data)
        elif enc in ("br", "zstd", "zst"):
            return None
        else:
            raw = data
    except Exception:
        return None
    if _DANMAKU_INJECT_MARK.encode() in raw or b"data-fnmedia-danmaku" in raw:
        return None
    tag = _DANMAKU_INJECT_TAG.encode()
    pos = raw.lower().rfind(b"</body>")
    out = raw[:pos] + tag + raw[pos:] if pos >= 0 else raw + tag
    return out


# ---- 官方客户端：把弹幕写成 ASS 字幕轨 ----
# fnOS 官方 App（Flutter + ijkplayer）的渲染层没有弹幕组件，但播放器静态链接了
# libass（libijkplayer.so 内有 ass_render_frame / IjkMediaPlayer_libAssRerender），
# 能渲染 ASS 的 \move 动画。于是把弹幕生成 ASS 字幕轨，塞进 play/info 的
# subtitle_link/subtitle_guid（外部字幕），App 的原生字幕层就会画出滚动弹幕，
# 不需要改包、也不改动视频与清单。
_DM_SUB_PREFIX = "danmaku."
_DM_SUB_PATHS = ("/v/api/v1/play/info", "/v/api/v1/stream/list",
                 "/v/api/v1/stream")


def _dm_sub_on() -> bool:
    try:
        return bool(danmaku.enabled() or danmaku._external() or danmaku.running())
    except Exception:
        return False


def _dm_sub_guid(title: str, season: int, episode: int) -> str:
    raw = json.dumps([str(title), int(season or 0), int(episode or 0)],
                     ensure_ascii=False).encode("utf-8")
    return _DM_SUB_PREFIX + base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _dm_sub_decode(guid: str) -> tuple[str, int, int] | None:
    body = guid[len(_DM_SUB_PREFIX):] if guid.startswith(_DM_SUB_PREFIX) else ""
    if not body:
        return None
    try:
        raw = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
        title, season, episode = json.loads(raw.decode("utf-8"))
        return str(title), int(season), int(episode)
    except Exception:
        return None


def _dm_origin(request: Request) -> str:
    host = request.headers.get("host") or request.url.netloc
    return f"{request.url.scheme}://{host}"


def _dm_rec_is_movie(rec: dict) -> bool:
    """单集影片：所有线路加起来最多 1 个条目。连续剧/动漫/综艺不走这里。"""
    try:
        if "电影" in str(rec.get("type_name") or ""):
            return True
        lines = rec.get("lines") or {}
        counts = [len(v) for v in lines.values() if isinstance(v, list)]
        if not counts:
            return False           # 没有线路信息：不猜，交给调用方原有季集
        return max(counts) <= 1
    except Exception:  # noqa: BLE001
        return False


def _dm_title_from_path(request: Request) -> tuple[str, int, int]:
    """stream/list/<线路卡 guid> → (剧名, 季, 集)。查不到返回空串。"""
    path = request.url.path
    pre = "/v/api/v1/stream/list/"
    if not path.startswith(pre):
        return "", 0, 0
    try:
        raw = urllib.parse.unquote(path[len(pre):].strip("/"))
        parts = _parse_line_item_parts(raw)
        if not parts:
            return "", 0, 0
        og, _line, idx = parts[0], parts[1], parts[2]
        rec = store.get_title_by_guid(og) or {}
        title = str(rec.get("title") or "").strip()
        if not title:
            return "", 0, 0
        if _dm_rec_is_movie(rec):
            return title, 0, 0
        return title, int(rec.get("season") or 0), int(idx) + 1
    except Exception:
        return "", 0, 0


def _dm_stamp_payload(obj: dict, request: Request, guid_hint: str = "") -> bool:
    """给 play/info、stream/list 的 data 挂一条「弹幕」外部字幕轨。"""
    if not isinstance(obj, dict) or obj.get("code") not in (0, None):
        return False
    try:
        if not config.get().get("danmaku_native_sub", True):
            return False
    except Exception:
        pass
    # 网页端走 canvas 注入层，不需要（也不该）在官方播放器 UI 里多出一条字幕
    try:
        if _client_of(request).kind == clientmod.WEB:
            return False
    except Exception:
        pass
    data = obj.get("data")
    if not isinstance(data, dict):
        return False
    # 官方已有字幕时不抢：保留用户原本的字幕选择
    if str(data.get("subtitle_guid") or "").strip():
        return False
    item = data.get("item") if isinstance(data.get("item"), dict) else {}
    title = str(item.get("tv_title") or item.get("title") or "").strip()
    try:
        season = int(item.get("season_number") or 0)
        episode = int(item.get("episode_number") or 0)
    except (TypeError, ValueError):
        season = episode = 0
    if not title:
        # stream/list 没有 item：从路径里的线路卡 guid 反查剧名与集号
        title, season, episode = _dm_title_from_path(request)
    if not title:
        # play/info 的 item 偶尔没带标题：用线路卡登记表 / 媒体库标题兜底
        try:
            for _mg in (data.get("media_guid"), data.get("guid"),
                        (data.get("video_streams") or [{}])[0].get("media_guid")
                        if isinstance(data.get("video_streams"), list) and data.get("video_streams")
                        else None):
                ref = _line_media_ref(_mg) if _mg else None
                if ref:
                    rec = store.get_title_by_guid(ref[0]) or {}
                    title = str(rec.get("title") or "").strip()
                    if title:
                        season = int(rec.get("season") or season or 0)
                        episode = episode or (int(ref[2]) + 1)
                        break
        except Exception:
            title = title or ""
    if not title and guid_hint:
        # play/info 带 item_guid、stream 带 media_guid：反查真实剧名与集号
        try:
            target = _fixed_media_target(guid_hint) or store.resolve_media_guid(guid_hint)
        except Exception:  # noqa: BLE001
            target = None
        if isinstance(target, dict):
            title = str(target.get("tv_title") or target.get("title") or
                        target.get("show_title") or "").strip()
            rec = {}
            try:
                rec = store.get_title_by_guid(target.get("online_guid") or "") or {}
            except Exception:  # noqa: BLE001
                rec = {}
            title = title or str(rec.get("title") or "").strip()
            if title:
                if str(target.get("kind") or rec.get("kind") or "") == "episode":
                    season = int(target.get("season") or rec.get("season") or season or 0)
                    episode = int(target.get("index", 0) or 0) + 1 or episode
                else:
                    season, episode = 0, 0
    if not title:
        # 宁可不下发，也不要给客户端一条空字幕轨
        return False
    # 单集影片统一 0/0：同一部电影在不同接口里会给出 (0,0)/(0,1)/(1,1)，
    # 三个 guid 各生成一份 ASS，App 选中空的那份就等于没有弹幕。
    try:
        _movie = str(item.get("type") or "").strip().lower() in ("movie", "vod")
        if not _movie:
            for _rg in (item.get("parent_guid"), guid_hint):
                _rec = store.get_title_by_guid(str(_rg or "")) or {}
                if _rec and _dm_rec_is_movie(_rec):
                    _movie = True
                    break
        if _movie:
            season, episode = 0, 0
    except Exception:  # noqa: BLE001
        pass
    guid = _dm_sub_guid(title, season, episode)
    link = f"{_dm_origin(request)}/v/api/v1/subtitle/dl/{guid}"
    data["subtitle_guid"] = guid
    data["is_subtitle_external"] = 1
    data["subtitle_link"] = link
    # 官方 App 的字幕菜单读 subtitle_streams（流的数组），只给顶层字段它不显示。
    streams = data.get("subtitle_streams")
    if not isinstance(streams, list):
        streams = []
        data["subtitle_streams"] = streams
    streams.append({"guid": guid, "link": link, "is_external": 1,
                    "language": "zh", "index": 0, "codec_name": "ass",
                    "title": "弹幕"})
    try:
        _log.info("danmaku sub track title=%s s=%s e=%s guid=%s", title, season,
                  episode, guid[:40])
    except Exception:
        pass
    # 开播即预热：play/info 一解析出片名就在后台生成 ASS，用户打开字幕菜单时
    # 往往已经就绪（play/record 也会预热，两处互补；同片 10 分钟只跑一次）。
    _dm_warm(title, season, episode)
    return True


@app.middleware("http")
async def _dm_subtitle_mw(request: Request, call_next):
    """只在 play/info、stream 这类小 JSON 上改写，媒体流不经过这里。"""
    if not _dm_sub_on() or not request.url.path.startswith(_DM_SUB_PATHS):
        return await call_next(request)
    guid_hint = ""
    _p = request.url.path.rstrip("/")
    if request.method == "POST" and (_p.endswith("/play/info") or _p.endswith("/stream")):
        try:
            raw = await request.body()      # Starlette 缓存，下游仍能读
            hint_body = json.loads(raw or b"{}")
            guid_hint = str(hint_body.get("item_guid") or hint_body.get("guid")
                            or hint_body.get("media_guid") or "")
        except Exception:  # noqa: BLE001
            guid_hint = ""
    response = await call_next(request)
    if "application/json" not in (response.headers.get("content-type") or ""):
        return response
    if getattr(response, "body_iterator", None) is None:   # 普通 Response（测试/短路径）
        body = bytes(getattr(response, "body", b"") or b"")
    else:
        chunks = []
        async for chunk in response.body_iterator:
            chunks.append(chunk if isinstance(chunk, bytes) else str(chunk).encode())
        body = b"".join(chunks)
    try:
        obj = json.loads(body)
    except Exception:
        obj = None
    if isinstance(obj, dict) and _dm_stamp_payload(obj, request, guid_hint):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    headers = {k: v for k, v in response.headers.items()
               if k.lower() not in ("content-length", "content-encoding")}
    headers["content-length"] = str(len(body))
    return Response(content=body, status_code=response.status_code, headers=headers)


# 需要逐块流式转发的响应类型（视频/文件/媒体流）。这些绝不能整包缓冲，
# 否则本地播放几 GB 的影片会被一次性读进内存，打满 RAM+swap 拖死整机。
_STREAM_CONTENT_TYPE = (    "video/", "audio/", "application/octet-stream", "application/x-mpegurl",
    "application/vnd.apple.mpegurl", "image/", "multipart/", "binary",
)


def _is_stream_response(headers) -> bool:
    ct = (headers.get("content-type") or "").lower()
    return any(t in ct for t in _STREAM_CONTENT_TYPE)


async def forward_upstream_streaming(request: Request) -> Response:
    """流式原样透传官方后端：逐块转发、不缓冲整文件，支持 Range 拖动。

    本地库视频/下载等大响应必须走这里。仅在判定为大文件/媒体流时流式，
    普通 JSON 仍走缓冲版 forward_upstream（具名 JSON 路由直接调它，不受影响）。
    """
    try:
        request.state.live_upstream = True
    except Exception:
        pass
    client = up_client(request)
    url = "http://localhost" + request.url.path
    if request.url.query:
        url += "?" + request.url.query
    body = await request.body()
    headers = {k: v for k, v in request.headers.items()
               if k.lower() not in ("connection", "content-length", "host")}
    headers["Host"] = "localhost"
    # 大文件读取不能受普通 120s 总超时限制：用极宽 read 超时，连接阶段保持短超时。
    stream_timeout = httpx.Timeout(connect=10.0, read=None, write=120.0, pool=10.0)
    req = client.build_request(request.method, url, headers=headers, content=body,
                               timeout=stream_timeout)
    try:
        up = await client.send(req, stream=True)
    except Exception as exc:
        return JSONResponse({"code": -1, "msg": f"upstream {type(exc).__name__}",
                             "data": None}, status_code=502)

    # 仅当能确定是“小响应”时才整包缓冲（普通 JSON API）；媒体/文件、超大响应、
    # 或大小未知（分块）一律流式，绝不把大文件读进内存。
    _SMALL_MAX = 4 * 1024 * 1024
    ct = (up.headers.get("content-type") or "").lower()
    is_html = "text/html" in ct
    # 官方前端是 Vite 构建：静态资源缺失时上游回 index.html（200 + text/html）。
    # 浏览器把这段 HTML 当 module 解析会整页空白（React #130），而且刷新也不会好——
    # 这里让缺失的 /v/assets/*、/v/static/* 明确 404，前端能立刻报错/重试而不是假成功。
    if (up.status_code == 200 and is_html
            and request.url.path.startswith(("/v/assets/", "/v/static/"))):
        await up.aclose()
        return Response(content="/* missing asset */", status_code=404,
                        media_type="text/plain; charset=utf-8",
                        headers={"Cache-Control": "no-store"})
    # 弹幕注入只在 HTML 上做；官方页面是分块(chunked)响应、不带长度，必须放行缓冲。
    inject_html = bool(is_html and _dm_want_inject())
    looks_json = ("json" in ct) or ct.startswith("text/") or ct == ""
    try:
        clen = int(up.headers.get("content-length", "-1"))
    except (TypeError, ValueError):
        clen = -1
    buffer_small = (request.method != "HEAD" and looks_json
                    and (0 <= clen <= _SMALL_MAX or (clen < 0 and inject_html)))
    if buffer_small:
        try:
            data = await up.aread()
            resp_headers = _safe_response_headers(up.headers)
            if inject_html and up.status_code == 200 and data:
                _patched = _dm_inject_html(data, up.headers.get("content-encoding", ""))
                if _patched is not None:
                    data = _patched
                    for _k in ("content-encoding", "content-length", "etag", "last-modified"):
                        resp_headers.pop(_k, None)
                    resp_headers["cache-control"] = "no-cache"
            return Response(content=data, status_code=up.status_code,
                            headers=resp_headers,
                            media_type=up.headers.get("content-type"))
        finally:
            await up.aclose()

    resp_headers = _safe_response_headers(up.headers)
    # 流式透传需保留 length/range/encoding（aiter_raw 是原始字节，与 encoding 一致），
    # 这几个被默认安全过滤丢弃，这里显式补回；播放器拖动(Range)依赖它们。
    for _k in ("content-length", "content-range", "content-encoding",
               "accept-ranges"):
        _v = up.headers.get(_k)
        if _v is not None:
            try:
                _v.encode("latin-1")
                resp_headers[_k] = _v
            except Exception:
                pass

    async def gen():
        try:
            async for chunk in up.aiter_raw(chunk_size=256 * 1024):
                if chunk:
                    yield chunk
        except Exception:
            # 客户端拖动/中断会触发取消：静默结束，连接由 finally 归还
            pass
        finally:
            await up.aclose()

    return StreamingResponse(gen(), status_code=up.status_code,
                             headers=resp_headers,
                             media_type=up.headers.get("content-type"))


# ------------------------------------------------------------- 在线搜索

class SearchResult(dict):
    """Structured search result with a temporary legacy list-view adapter.

    New callers use ``result["items"]`` and the explicit partial/final metadata.
    Older internal/extension callers which iterate the private helper still see the
    item list instead of mapping keys during the transition.
    """

    def __iter__(self):
        return iter(dict.__getitem__(self, "items"))

    def __len__(self):
        return len(dict.__getitem__(self, "items"))

    def __getitem__(self, key):
        if isinstance(key, (int, slice)):
            return dict.__getitem__(self, "items")[key]
        return dict.__getitem__(self, key)


_AGG_PARTIAL: dict[tuple[str, int, str], tuple[float, dict]] = {}
_AGG_PARTIAL_TTL = 0.25
_SEARCH_FINAL_WAIT = 10.0
# 全量代（线路墙/目录补全）给 TVBox 原生订阅源留出冷启窗口：它们并发受
# heavy_sem 限制，随便一个都要 2–15s，10s 统一预算会把慢源整批取消，墙里
# 只剩少数快 Guard 线。首屏/搜索等待仍用 _SEARCH_FINAL_WAIT，不额外变慢。
_SEARCH_FULL_WAIT = 24.0
# 首屏等待预算可用环境变量调（A/B 与灰度用；默认 2.0 字节不变）。
# 只影响搜索首屏等多久，不改慢源补发逻辑与外层 6s 上限。
try:
    _SEARCH_FIRST_SCREEN_WAIT = min(6.0, max(0.2, float(
        os.environ.get("FNM_SEARCH_FIRST_SCREEN_WAIT") or 2.0)))
except (TypeError, ValueError):
    _SEARCH_FIRST_SCREEN_WAIT = 2.0
# 在线搜索首屏后若仍缺目标片名，再等一个短窗口把慢源结果并进同一响应。
# 只用于搜索（目录/线路墙仍走各自的首屏预算），且外层的 6s 超时不变。
_SEARCH_LATE_GRACE = 2.0
# 目录全源补全在后台跑，必须等 producer 真正 final 才能把该片标记 DONE；
# 与首屏共用 10s 预算会正好卡在 producer 收尾之前，导致墙永远 refreshing。
_SEARCH_FULL_COMMIT_WAIT = 30.0


def _aggregate_query_key(keyword: str) -> str:
    # Keep a trailing year in the producer identity: it changes the upstream query.
    return re.sub(r"\s+", " ", (keyword or "").strip()).casefold()


def _aggregate_sources(fast_only: bool = False) -> list[dict]:
    out = [s for s in config.enabled_sources()
           if not (features.ADULT and s.get("adult"))
           # 小雅只经 builtin-xiaoya 虚拟手动线调用；目录占位绝不入 store。
           and s.get("id") != "xiaoya"]
    if fast_only:
        # A permanently dead native guard source (this host's redroid runtime is
        # gone, so it never answers) must not hold every first screen hostage.
        # Every other source - ordinary CMS, remote T4 online libraries and the
        # heavy/private kinds - stays exactly as before; only guard lines are
        # deferred to the full generation, which is what binds their wall line.
        # A slow member still makes this view partial (never authoritative),
        # but the first screen returns on its own budget instead of waiting.
        out = [s for s in out
               if not s.get("guard") and not s.get("guard_native")]
    return out


def _fast_source(source: dict) -> bool:
    return not providers._is_heavy_search_source(source) and bool(source.get("api")) \
        and source.get("id") not in ("dduo", "xiaoya")


def _aggregate_key(keyword: str, scope: str = "full") -> tuple[str, int, str]:
    """One key per (normalized query incl. trailing year, source epoch, scope).

    ``scope`` is part of the producer identity, not just a wait budget: a first
    screen must be able to finish while a permanently dead native guard source
    (redroid removed) never returns, so the fast view fans out over the fast
    source set only.  The directory full generation keeps every source —
    heavy/guard lines still have to appear for "new sources must show up".
    Two scopes may fan out over the fast sources twice; that is cheaper than
    letting one dead source poison every search.
    """
    _folder_sources_changed()
    scope = "fast" if str(scope).lower().startswith("fast") else "full"
    return (_aggregate_query_key(keyword), _AGG_SOURCE_EPOCH, scope)


def _ensure_aggregate_task(keyword: str, *, refresh: bool = False,
                           fast_only: bool = False):
    """Return the sole producer for (normalized query, source epoch).

    The task is never owned by a request coroutine.  Late/old tasks use identity
    checks during cleanup, and source_hash remains attached to their progress so a
    stale generation cannot commit into a new folder generation.

    Every enabled source (including heavy/guard/guard_native and T4) belongs to
    this one fan-out; providers runs heavy sources in their own pool, so a slow
    guard source can neither delay the fast first screen nor starve fast vendors.
    """
    key = _aggregate_key(keyword, "fast" if fast_only else "full")
    current = _AGG_INFLIGHT.get(key)
    if current is not None and not current.done():
        return key, current, _AGG_PROGRESS[key]
    if refresh:
        _AGG_CACHE.pop(key, None)
        _AGG_PARTIAL.pop(key, None)
    sources = _aggregate_sources(fast_only)
    progress = {
        "sources": {str(s.get("id") or ""): s for s in sources},
        "source_hash": _FOLDER_SOURCE_HASH,
        "search_id": hashlib.sha256(
            f"{key[0]}\0{key[1]}\0{time.time_ns()}".encode()).hexdigest()[:16],
        "final": False,
        "wall_t0": _clock.monotonic(),
    }

    async def produce():
        try:
            returned = await providers.search_all(
                keyword, sources,
                budget=(_SEARCH_FINAL_WAIT if fast_only else _SEARCH_FULL_WAIT),
                # A result count is a reason to publish a first screen, never a
                # reason to cancel the independent producer.
                early_min_wait=_SEARCH_FINAL_WAIT,
                early_min_results=10 ** 9, progress=progress)
            # Async extension providers written against the legacy list API do
            # not populate progress.  Adapt their return value to real per-source
            # rows instead of silently converting a successful search to empty.
            if "completed_sources" not in progress:
                grouped = {str(s.get("id") or ""): [] for s in sources}
                for title in returned or []:
                    grouped.setdefault(str(title.provider), []).append(title)
                progress["results"] = grouped
                progress["completed_sources"] = list(grouped)
                progress["pending_sources"] = []
                progress["failed_sources"] = {}
                progress["source_status"] = {
                    sid: (storemod.STATUS_SUCCESS_ROWS if rows
                          else storemod.STATUS_SUCCESS_EMPTY)
                    for sid, rows in grouped.items()
                }
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            progress["producer_error"] = type(exc).__name__
        finally:
            # Every source left by an exceptional producer exit is explicitly
            # failed, never presented as an authoritative complete/empty result.
            pending = list(progress.get("pending_sources") or [])
            failed = progress.setdefault("failed_sources", {})
            status = progress.setdefault("source_status", {})
            if not pending:
                settled = set(progress.get("completed_sources") or []) | set(failed)
                pending = [sid for sid in progress.get("sources", {}) if sid not in settled]
            for sid in pending:
                failed[sid] = str(progress.get("producer_error") or "timeout")
                status[sid] = "error" if progress.get("producer_error") else "timeout"
            progress["pending_sources"] = []
            progress["final"] = True
            complete = not failed and not progress.get("producer_error")
            # Only an all-source successful final generation becomes the 120s
            # authoritative cache and replaces native merged cards in the store.
            # Recheck the source epoch immediately before the synchronous store
            # write.  A producer from an old source generation may finish for its
            # original waiters, but must never persist or become the new cache.
            current_generation = _aggregate_key(keyword, key[2]) == key
            final = _aggregate_snapshot(keyword, key, progress, maxn=None,
                                        fast_only=False, include_t4=True,
                                        persist=False)
            # Persist successful-source briefs per source_epoch even when the final
            # generation is partial (a permanently dead source must not stop search
            # cards from being opened).  Only a complete generation enters the 120s
            # authoritative cache below; partial commits never mark a folder done.
            if current_generation:
                _persist_search_briefs(final["items"], progress, complete=complete)
            if complete and current_generation:
                _AGG_CACHE[key] = (time.time(), progress)
                _acap = _cache_cap("agg_items", _AGG_CACHE_MAX)
                if len(_AGG_CACHE) > _acap:
                    for old in list(_AGG_CACHE)[:_acap // 2]:
                        _AGG_CACHE.pop(old, None)
            elif current_generation:
                _AGG_PARTIAL[key] = (time.time(), progress)
            task = asyncio.current_task()
            if _AGG_INFLIGHT.get(key) is task:
                _AGG_INFLIGHT.pop(key, None)
            # Keep progress available to folder committers joining at the finish.
            _AGG_PROGRESS[key] = progress
            final["final"] = True

    task = asyncio.create_task(produce(), name=f"fnmedia-search-{key[1]}")
    _AGG_INFLIGHT[key] = task
    _AGG_PROGRESS[key] = progress
    return key, task, progress


def _persist_search_briefs(merged: list[dict], progress: dict, *,
                           complete: bool) -> None:
    """Commit search briefs per source_epoch through the store's atomic merge.

    Decoupled from ``complete``: a partial final still persists every successful
    source so its cards can be opened.  Only the producer's own source set is
    touched — heavy/guard lines bound by a folder full generation are never
    mentioned here and therefore preserved (LKG).  timeout/error keep LKG;
    success_empty clears only that source.  T4 search cards keep their dedicated
    remember_merged path (index rebuild + loaded-detail protection).
    """
    source_hash = progress.get("source_hash") or _FOLDER_SOURCE_HASH
    if not source_hash:
        return
    status_map = progress.get("source_status") or {}
    sources = progress.get("sources") or {}
    phase = "complete" if complete else "provisional"
    t4_cards: list[dict] = []
    # 每个 folder guid 每轮只取一个号：提交是"每代一次"，不是"每 brief 一次"。
    # 逐 brief 取号会把全局计数器按 brief 数放大（items=41 → 每轮 +42），
    # 使后台补全提交永远追不上 search-persist 推高的 revision（stale_revision）。
    revs: dict[str, int] = {}
    for brief in merged:
        if brief.get("locator", {}).get("kind") == "t4":
            t4_cards.append(brief)
            continue
        guid = brief.get("guid")
        if not guid:
            continue
        owned: dict[str, dict[str, list]] = {}
        for line, episodes in (brief.get("lines") or {}).items():
            source_id = str(line).split("::", 1)[0]
            owned.setdefault(source_id, {})[line] = episodes
        source_results: dict[str, dict] = {}
        for source_id, source in sources.items():
            if source.get("kind") == "t4":
                continue
            status = status_map.get(source_id)
            if status not in storemod.FOLDER_STATUS_VALUES:
                continue  # pending sources neither succeed nor fail yet.
            lines = owned.get(source_id) or {}
            if status in {storemod.STATUS_SUCCESS_ROWS,
                          storemod.STATUS_SUCCESS_EMPTY}:
                status = (storemod.STATUS_SUCCESS_ROWS if lines
                          else storemod.STATUS_SUCCESS_EMPTY)
            entry: dict = {"status": status}
            if status == storemod.STATUS_SUCCESS_ROWS:
                entry["lines"] = lines
            source_results[source_id] = entry
        if not source_results:
            continue
        metadata = {k: v for k, v in brief.items() if k not in {"guid", "lines"}}
        # A first screen commits before the producer finishes, and the producer
        # commits again in its finally block.  Re-committing an unchanged
        # (source, status, line-set) is pure write amplification and also makes
        # "how many commits did this generation make" unanswerable, so skip it.
        marks: dict = progress.setdefault("persisted_marks", {})
        fresh: dict[str, dict] = {}
        for sid, entry in source_results.items():
            mark = (entry.get("status"), tuple(sorted(entry.get("lines") or {})))
            if marks.get(f"{guid}|{sid}") == mark:
                continue
            fresh[sid] = entry
        if not fresh:
            continue
        try:
            store.merge_source_results(
                guid, source_hash, phase,
                revs.setdefault(guid, _next_folder_revision()),
                metadata, fresh, reason="search-persist",
                line_owner_of=_folder_source_alias())
        except Exception as exc:  # noqa: BLE001
            _log.warning("search persist failed guid=%s err=%r", guid, exc)
            continue
        for sid, entry in fresh.items():
            marks[f"{guid}|{sid}"] = (entry.get("status"),
                                     tuple(sorted(entry.get("lines") or {})))
    if t4_cards:
        try:
            store.remember_merged(t4_cards)
        except Exception as exc:  # noqa: BLE001
            _log.warning("search t4 persist failed err=%r", exc)


def _aggregate_snapshot(keyword: str, key: tuple[str, int, str], progress: dict,
                        *, maxn: int | None, fast_only: bool,
                        include_t4: bool, persist: bool = False) -> SearchResult:
    sources = progress.get("sources") or {}
    allowed = {
        sid for sid, source in sources.items()
        if (include_t4 or source.get("kind") != "t4")
        # A fast view must not advertise a line it never waited for: dead
        # native guards and heavy/private sources belong to the full
        # generation.  Remote T4 libraries stay, like in the fan-out above.
        and (not fast_only
             or (not source.get("guard") and not source.get("guard_native")))
    }
    titles = [title for sid, rows in (progress.get("results") or {}).items()
              if sid in allowed for title in rows]
    items = _briefs_from_titles(titles, keyword, maxn, list(sources.values()),
                                persist=persist)
    all_failed = progress.get("failed_sources") or {}
    completed = [sid for sid in (progress.get("completed_sources") or [])
                 if sid in allowed]
    failed = {sid: err for sid, err in all_failed.items() if sid in allowed}
    pending = [sid for sid in allowed if sid not in completed and sid not in failed]
    # Completion is scoped to this view.  A folder which does not bind T4 cards
    # must not wait forever on an unrelated T4 failure/pending source.
    final = all(sid in completed or sid in failed for sid in allowed)
    complete = final and not pending and not failed \
        and not progress.get("producer_error")
    try:
        wt0 = float(progress.get("wall_t0") or 0.0)
        logged = progress.get("wall_logged")
        if logged is None:
            logged = progress["wall_logged"] = set()
        if wt0:
            ms = int((_clock.monotonic() - wt0) * 1000)
            for sid in list(completed) + list(failed):
                if sid in logged:
                    continue
                logged.add(sid)
                _log.info("wall_src source=%s ms=%s status=%s", sid, ms,
                          "ok" if sid in completed else "error")
    except Exception:  # noqa: BLE001 - 埋点绝不打断搜索
        pass
    return SearchResult({
        "items": items,
        "complete": complete,
        "partial": not complete,
        "final": final,
        "completed_sources": completed,
        "pending_sources": pending,
        "pending_count": len(pending),
        "failed_sources": failed,
        "producer_error": progress.get("producer_error", ""),
        "source_status": {sid: status for sid, status in
                          (progress.get("source_status") or {}).items() if sid in allowed},
        "source_epoch": key[1],
        "search_id": progress.get("search_id", ""),
        "cache_control": "public, max-age=120" if complete else "no-store",
        # Polling/refetch or opening detail is required: background completion
        # does not mutate a response which was already returned to a client.
        "refetch": not complete,
    })


def _soft_timeout_snapshot(keyword: str, key: tuple[str, int, str],
                           progress: dict, snapshot: dict, *, maxn: int | None,
                           fast_only: bool, include_t4: bool):
    """W2e：软超时到点，把仍未返回的源标成 timeout 后按终态重算一次快照。

    只在本地 copy 上标：`progress` 是 joiner 共享的同一个 dict（见
    `_AGG_PROGRESS[key] = progress`），就地改会让还在等的 joiner 看到假终态。
    标 timeout 是刻意的：提交层据此判 `degraded` 并走退避重试，晚到的源随后
    按增量并线；不标则 `final=False`，`FULL_DONE/SEEN` 永不置位、墙永久 refreshing。
    """
    pending = list(snapshot.get("pending_sources") or [])
    if not pending:
        return None
    # 只有"已经有源返回"的卡才许截断。一条线都没有时截断出来的空快照会走
    # 0 行提交路径（要么被 skip_no_lines 拦掉、要么把用户的旧线路洗掉），
    # 对冷片没有任何收益：零行卡按原契约等满硬顶、空墙 + partial=true。
    if not (progress.get("completed_sources") or []):
        return None
    # 浅拷贝不够：failed_sources/source_status/wall_logged 都是嵌套对象，
    # 共享会让 3.5s 这次重算把还没到的源提前写成 error 埋点（wall_src 证据
    # 会全变成"3.5s error"），也会污染还在等的 joiner。
    shadow = dict(progress)
    shadow["failed_sources"] = dict(progress.get("failed_sources") or {})
    shadow["completed_sources"] = list(progress.get("completed_sources") or [])
    shadow["source_status"] = dict(progress.get("source_status") or {})
    shadow["wall_logged"] = set(progress.get("wall_logged") or ())
    for sid in pending:
        shadow["failed_sources"][sid] = "soft_timeout"
        shadow["source_status"][sid] = storemod.STATUS_TIMEOUT
    # 埋点循环只对 completed+failed 打 wall_src。影子快照里这些源已经算
    # "failed"，若不先把它们记为已 log，3.5s 这次重算就会给还没到的源提前
    # 打一条 status=error，13:00 的证据表会出现"3.5s error + 8.5s ok"两行
    # 同一源。共享 set 不动，真收口仍由共享那份打真实 ok/error。
    shadow["wall_logged"].update(pending)
    try:
        res = _aggregate_snapshot(keyword, key, shadow, maxn=maxn,
                                  fast_only=fast_only, include_t4=include_t4)
    except Exception:  # noqa: BLE001 - 软超时绝不把搜索变成 500
        return None
    # 兜底：影子快照里一条线都没有就放弃截断（见上面的零行说明）。
    _lines = 0
    for _it in (res.get("items") or []):
        _lines += len(((_it or {}).get("lines") or {}))
    if _lines <= 0:
        return None
    return res


def _query_title_hit(keyword: str, items: list[dict]) -> bool:
    """查询词是否已被某条结果的片名覆盖（不要求完全相等）。

    用于搜索首屏的慢源补发判定：像「爱情」这种宽词，结果片名里都带目标词，
    已经能满足用户，不必再为慢源多等；只有片名完全没有出现时才值得补发。
    """
    want = _norm_title(keyword)
    if not want:
        return False
    for item in items:
        title = _norm_title(str(item.get("title") or ""))
        if want in title:
            return True
    return False


def _exact_query_hit(keyword: str, items: list[dict]) -> bool:
    want = _norm_title(keyword)
    match = re.search(r"(?:19|20)\d{2}", keyword or "")
    year = match.group(0) if match else ""
    for item in items:
        if _norm_title(str(item.get("title") or "")) != want:
            continue
        item_year = _title_known_year(str(item.get("title") or ""),
                                     str(item.get("year") or ""))
        if year and item_year != year:
            continue
        return True
    return False


async def _aggregate_briefs(keyword: str, maxn: int | None = None,
                            fast_only: bool = False,
                            soft_timeout: float | None = None,
                            *, include_t4: bool = True,
                            refresh: bool = False,
                            early_min_wait: float | None = None,
                            early_min_results: int | None = None,
                            wait_complete: bool = False,
                            late_grace: float = 0.0,
                            progress_out: dict | None = None) -> SearchResult:
    """Return a partial first screen or join the one final source generation."""
    del early_min_wait, early_min_results  # result counts never cancel producers
    # fast_only selects the *fast producer* (scope is part of its identity): the
    # first screen may finish while a dead native guard source never returns.
    # Directory full completion keeps calling this with fast_only=False, so
    # heavy/guard lines are still bound for the wall.
    key = _aggregate_key(keyword, "fast" if fast_only else "full")
    wait_full = wait_complete or (not fast_only and soft_timeout is None)
    now = time.time()

    def _commit_first_screen(snapshot: SearchResult, progress: dict) -> SearchResult:
        """Persist successful briefs of the returned screen before it leaves.

        A client opens a card as soon as it is drawn; waiting for the producer's
        final event (~10s for a dead source) made the item a 5000/``invalid sign``
        passthrough in between.  Only the current source generation may commit,
        and a partial screen never marks the folder complete.
        """
        if progress_out is not None:
            # 提交层需要 producer 的逐源事实（哪些源出了 rows/终态），而展示层
            # SearchResult 不携带 sources；这里显式交出内部契约，绝不进响应 JSON。
            try:
                progress_out.pop("briefs", None)
                progress_out["sources"] = dict(progress.get("sources") or {})
                progress_out["source_status"] = dict(
                    progress.get("source_status") or {})
            except Exception:  # noqa: BLE001
                pass
        try:
            if _aggregate_key(keyword, key[2]) != key:
                return snapshot
            items = snapshot.get("items") or []
            if items:
                _persist_search_briefs(items, progress,
                                       complete=bool(snapshot.get("complete")))
        except Exception as exc:  # noqa: BLE001 - never fail a search on persistence
            _log.warning("search first-screen persist failed: %r", exc)
        return snapshot
    hit = None if refresh else _AGG_CACHE.get(key)
    if hit and now - hit[0] < AGG_CACHE_TTL:
        return _commit_first_screen(
            _aggregate_snapshot(keyword, key, hit[1], maxn=maxn,
                                fast_only=fast_only, include_t4=include_t4), hit[1])
    current = _AGG_INFLIGHT.get(key)
    if current is None or current.done():
        partial = None if refresh else _AGG_PARTIAL.get(key)
        if partial and now - partial[0] < _AGG_PARTIAL_TTL and not wait_full:
            return _commit_first_screen(
                _aggregate_snapshot(keyword, key, partial[1], maxn=maxn,
                                    fast_only=fast_only, include_t4=include_t4),
                partial[1])
    key, task, progress = _ensure_aggregate_task(
        keyword, refresh=refresh, fast_only=fast_only)
    # W2e：墙路径同时传 wait_complete=True 与 soft_timeout。原来 wait_full 恒真
    # ⇒ budget 恒 30s，soft_timeout 永远读不到（V1 假绿的根）；这里显式长出第三支。
    # 其余调用方 soft_timeout=None，行为一字节不变。
    if wait_complete and soft_timeout is not None:
        budget = min(_SEARCH_FULL_COMMIT_WAIT, float(soft_timeout))
    elif wait_full:
        budget = _SEARCH_FULL_COMMIT_WAIT if wait_complete else _SEARCH_FINAL_WAIT
    else:
        budget = min(_SEARCH_FIRST_SCREEN_WAIT,
                     max(0.05, soft_timeout or _SEARCH_FIRST_SCREEN_WAIT))
    deadline = _clock.monotonic() + budget
    grace_used = False
    # 只在首个轮询间隔接收一次到站通知，避免逐源重建大列表。
    first_rows = (fast_only or progress_out is not None) and not progress.get("results")
    while True:
        snapshot = _aggregate_snapshot(keyword, key, progress, maxn=maxn,
                                       fast_only=fast_only, include_t4=include_t4)
        if snapshot["final"]:
            return _commit_first_screen(snapshot, progress)
        # Exact title+year is useful immediately, even before the 2s boundary.
        # 完整聚合仍等待慢源；把同一代已计算的首屏交给目录的早提交逻辑。
        # 只复制展示数据，绝不在共享 producer 中伪造完成态。
        if (wait_complete and progress_out is not None and snapshot["items"]
                and key[1] == _AGG_SOURCE_EPOCH
                and _AGG_PROGRESS.get(key) is progress):
            progress_out.update(briefs=list(snapshot["items"]),
                                sources=dict(progress["sources"]),
                                source_status=dict(snapshot["source_status"]))
        if not wait_full and _exact_query_hit(keyword, snapshot["items"]):
            return _commit_first_screen(snapshot, progress)
        left = deadline - _clock.monotonic()
        if left <= 0:
            # 搜索首屏后最痛的是“目标片名还没到、先返回一堆无关片”。只在
            # 目标片名尚未出现在任何结果里且仍有源在跑时多等一小段；命中/已收口
            # 立即返回。「爱情」这类宽词只要片名包含查询词就算已覆盖，不再多等。
            if (not wait_full and not grace_used and late_grace > 0
                    and snapshot.get("pending_count")
                    and not _query_title_hit(keyword, snapshot["items"])):
                grace_used = True
                deadline = _clock.monotonic() + max(0.05, float(late_grace))
                _log.info("search late grace keyword=%s pending=%s items=%s",
                          keyword, snapshot.get("pending_count"),
                          len(snapshot["items"]))
                continue
            if wait_complete and soft_timeout is not None:
                _shadow = _soft_timeout_snapshot(
                    keyword, key, progress, snapshot, maxn=maxn,
                    fast_only=fast_only, include_t4=include_t4)
                if _shadow is not None:
                    _log.info("aggregate soft_timeout commit keyword=%s budget_ms=%s "
                              "pending=%s", keyword,
                              int(float(budget) * 1000),
                              len(snapshot.get("pending_sources") or []))
                    return _commit_first_screen(_shadow, progress)
            return _commit_first_screen(snapshot, progress)
        if first_rows:
            first_rows = False
            signal = asyncio.get_running_loop().create_future()
            waiters = progress.setdefault("_first_row_waiters", set())
            waiters.add(signal)
            try:
                await asyncio.wait((task, signal), timeout=min(0.1, left),
                                   return_when=asyncio.FIRST_COMPLETED)
            finally:
                waiters.discard(signal)
                if not waiters:
                    progress.pop("_first_row_waiters", None)
            continue
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=min(0.1, left))
        except asyncio.TimeoutError:
            pass


def _briefs_from_titles(titles: list, keyword: str, maxn: int | None,
                        sources: list[dict], *, persist: bool = False) -> list[dict]:
    if maxn is None:
        maxn = int(config.get().get("max_per_keyword", 12))
    # 跨源同名合并：同 规范化片名+年份 聚成一个条目，每个来源各成一条
    # 播放线路（供播放器「切换线路」）；过滤解说/预告/无直链。
    loose_ids = {s["id"] for s in sources if s.get("loose_filter")}
    # T4 search cards intentionally have no episode list. Never merge them by name.
    remote = [inj.brief_of(t) for t in titles if t.locator.get("kind") == "t4"
              and not catalogmod._is_adult_category(t.type_name)
              and not catalogmod.is_redline(t.title, t.remarks)
              and (t.provider in loose_ids or not config.is_junk(t.title, t.remarks))]
    titles = [t for t in titles if t.locator.get("kind") != "t4"]
    groups: dict[tuple, dict] = {}

    # 预筛可分组标题。加固/爬虫源常缺年份，分组后统一在下面按“唯一已知年份”
    # 规则吸收；这里只做红线段/垃圾片名/不可播过滤。
    cand: list = []
    for t in titles:
        try:
            if catalogmod.is_redline(t.title, t.remarks):
                continue
        except Exception:
            pass
        if catalogmod._is_adult_category(t.type_name):
            continue
        if t.provider not in loose_ids and config.is_junk(t.title, t.remarks):
            continue
        playable = [e for line in t.sources.values() for e in line
                    if e.direct or e.resolve]
        if not playable:
            continue
        nt = _norm_title(t.title)
        cand.append((t, nt, playable))

    def _group_key_for(ntitle: str, year: str) -> tuple:
        # 年份是不同版本/同名片的硬边界。缺年份的源只与其他【同样缺年份】的同名
        # 结果合并（独立成组），绝不再乐观并入“有年份且票数最多”的组——否则同名的
        # 老片/短片/不同版本会被并进同一菜单，切线路就播成与海报不符的另一部片。
        return (ntitle, year or "")

    for t, nt, playable in cand:
        key = _group_key_for(nt, _title_known_year(t.title, t.year))
        g = groups.get(key)
        if g is None:
            g = {"rep": t, "lines": {}}
            groups[key] = g
        for lname, eps in t.sources.items():
            play = [e for e in eps if e.direct or e.resolve]
            if not play:
                continue
            lkey = f"{t.provider}::{lname}"
            # 同 key 保留直链更多（更优）者；否则集数更多者
            cur = g["lines"].get(lkey)
            nd_new = sum(1 for e in play if e.direct)
            nd_cur = sum(1 for e in (cur or []) if e.get("direct"))
            if cur is None or nd_new > nd_cur or \
                    (nd_new == nd_cur and len(play) > len(cur)):
                g["lines"][lkey] = [e.__dict__ for e in play]
    # 缺年份/伪年份的组归并（本文件 P0：线路墙缺 TVBox 线的主因）。
    # 加固/爬虫源（guard_native、xinmo、pyspider）经常不带年份，甚至有站点把
    # 「最新」「最热」塞进 year 字段；这些结果若独立成组，(a) 用户点开有年份的
    # 正片卡时那些线路不在这张墙上，(b) 组会被 maxn 按相关度截断（同名结果往往
    # 不止一组），连被 _merge_folder_briefs 看到的机会都没有。
    # 只允许并入【唯一】真实年份：同名存在两个及以上真实年份时一律保持独立，
    # 那正是 9c110ae 修掉的串片事故（缺年份/伪年份并进错误版本，切线路播成
    # 另一部同名片）。规则与 _merge_folder_briefs 的 year_ambiguous 判定一致。
    _real_year_re = re.compile(r"(?:19|20)\d{2}")
    _years_by_title: dict[str, list[str]] = {}
    for _ntitle, _year in list(groups):
        _years_by_title.setdefault(_ntitle, []).append(_year)
    _absorbed_groups = 0
    for _ntitle, _years in _years_by_title.items():
        _known = [y for y in _years if _real_year_re.fullmatch(y)]
        if len(_known) != 1:
            continue
        _dst = groups.get((_ntitle, _known[0]))
        if _dst is None:
            continue
        for _year in _years:
            if _year == _known[0] or _real_year_re.fullmatch(_year):
                continue
            _src = groups.pop((_ntitle, _year), None)
            if not _src or not _src.get("lines"):
                continue
            for _lkey, _eps in _src["lines"].items():
                _cur = _dst["lines"].get(_lkey)
                if _cur is None or len(_eps) > len(_cur):
                    _dst["lines"][_lkey] = _eps
            _absorbed_groups += 1
    if _absorbed_groups:
        _log.info("briefs yearless merged=%s keyword=%s", _absorbed_groups, keyword)
    # 排序：热门资源优先高质量源（源质量权重），同权重再按可播直链总数（跨线路）降序；
    # 开启「自动优选」时叠加实测健康度（死亡/高失败率/慢源排后，issue #4）。
    prefer_q = bool(config.get().get("prefer_quality_source", True))
    auto_best = bool(config.get().get("auto_best_source", True))
    overrides = config.get().get("source_priority") or {}
    _now_h = time.time()

    def _group_key(g) -> tuple:
        lines_n = sum(len(v) for v in g["lines"].values())
        if not prefer_q:
            base = (0, lines_n)
        else:
            pr = providers.source_priority({"id": g["rep"].provider}, overrides)
            base = (pr, lines_n)
        if auto_best:
            # 用该标题首个线路对应的源 key 取健康权重；不健康源的组整体下沉
            any_line = next(iter(g["lines"].keys()), "")
            sk = sourcehealth.source_key_of(any_line)
            grade, avg_lat, fail = sourcehealth.weight(sk, _now_h) if sk else (1, 5.0, 1.0)
            # 把健康档放在质量权重之后、直链数之前：高质量死源也不会排到健康源前太多
            return (base[0], -grade, lines_n, -fail, -avg_lat)
        return base

    # Relevance is the primary contract.  Source quality/health/line count may
    # only break ties inside exact-title+query-year, exact-title and fuzzy tiers;
    # applying maxn before this sort used to hide the requested remake/version.
    query_title = _norm_title(keyword)
    query_year_match = re.search(r"(?:19|20)\d{2}", keyword or "")
    query_year = query_year_match.group(0) if query_year_match else ""

    def _relevance(title: str, year: str) -> int:
        exact = _norm_title(title) == query_title
        if exact and query_year and str(year or "") == query_year:
            return 3
        if exact:
            return 2
        nt = _norm_title(title)
        if query_title and len(query_title) >= 2 and query_title in nt:
            return 1
        return 0

    ranked: list[tuple[int, tuple, dict]] = []
    for g in groups.values():
        brief = inj.brief_of(g["rep"])
        brief["lines"] = g["lines"]
        # 预算海报角标：网盘资源名 + 最优线路健康等级（搜索/媒体库海报通用）
        try:
            _pl, _hg, _ = _brief_line_flags(brief)
            brief["_pan"] = _pl
            brief["_health"] = _hg
        except Exception:  # noqa: BLE001
            pass
        ranked.append((_relevance(brief.get("title", ""),
                                  _title_known_year(brief.get("title", ""),
                                                    brief.get("year", ""))),
                       _group_key(g), brief))
    for brief in remote:
        locator = brief.get("locator") or {}
        sid = str(locator.get("source_id") or locator.get("provider") or "")
        priority = providers.source_priority({"id": sid}, overrides) if sid else 0
        quality = (priority, sum(len(v) for v in (brief.get("lines") or {}).values()))
        ranked.append((_relevance(brief.get("title", ""),
                                  _title_known_year(brief.get("title", ""),
                                                    brief.get("year", ""))),
                       quality, brief))
    merged = [entry[2] for entry in sorted(
        ranked, key=lambda entry: (entry[0], entry[1]), reverse=True)[:maxn]]
    # Partial snapshots are deliberately read-only.  The independent producer
    # commits once, only after every source has a successful final status.
    return store.remember_merged(merged) if persist else merged


async def online_search(keyword: str, client: httpx.AsyncClient,
                        fast_only: bool = False) -> SearchResult:
    """Return cards plus explicit partial/final state without owning the producer.

    Search, chart and folder callers all join the same producer; ``fast_only``
    only bounds the first-screen wait, so heavy/T4 results already present are
    never hidden and 20 concurrent identical queries still share one fan-out.
    """
    del client  # provider fan-out owns its bounded clients; no request client is captured.
    aggregate_key = _aggregate_key(keyword, "fast" if fast_only else "full")
    cache_key = (aggregate_key[0], aggregate_key[1], aggregate_key[2], fast_only)
    now = time.time()
    cached = _search_cache.get(cache_key)
    if cached and now - cached[0] < CACHE_TTL:
        return cached[1]
    raw_result = await _aggregate_briefs(
        keyword, fast_only=fast_only, soft_timeout=_SEARCH_FIRST_SCREEN_WAIT,
        late_grace=_SEARCH_LATE_GRACE)
    if isinstance(raw_result, dict):
        result = raw_result
    else:
        # Compatibility for private extensions/tests which still replace the old
        # list-returning aggregator.  Real producers always return SearchResult.
        legacy_items = list(raw_result or [])
        result = SearchResult({
            "items": legacy_items, "complete": True, "partial": False,
            "final": True, "completed_sources": [], "pending_sources": [],
            "pending_count": 0, "failed_sources": {}, "producer_error": "",
            "source_status": {}, "source_epoch": aggregate_key[1], "search_id": "",
            "cache_control": "public, max-age=120", "refetch": False,
        })
    briefs = _search_stable_briefs(aggregate_key, keyword, result["items"])
    items = [_get_t4_browser().media_card(b)
             if b.get("locator", {}).get("kind") == "t4" else _search_result_card(b)
             for b in briefs]
    # No poster/playback prewarm here: search only returns this query's cards.
    payload = SearchResult(dict(result))
    payload["items"] = items
    if result["complete"]:
        _search_cache[cache_key] = (time.time(), payload)
        _scap = _cache_cap("search_items", _AGG_CACHE_MAX)
        if len(_search_cache) > _scap:
            for old in list(_search_cache)[:_scap // 2]:
                _search_cache.pop(old, None)
    return payload


def _title_known_year(title: str, year: str = "") -> str:
    """An explicit year field or a trailing title year is known; never invent one."""
    if str(year or "").strip():
        return str(year).strip()
    match = re.search(r"((?:19|20)\d{2})\s*$", title or "")
    return match.group(1) if match else ""


_TITLE_NOISE_SUFFIX_RE = re.compile(
    r"(?:国粤双语|国语版|粤语版|国语|粤语|英语|日语|韩语|中字|双语|"
    r"加长版|未删减版|完整版|导演剪辑版|高清版|超清版|高清|超清|蓝光|"
    r"4k|1080p|720p|hdr|hd|bd|tc)$", re.I)


def _norm_title(t: str) -> str:
    """跨源同名归并的片名规范化：去空白/标点/语言画质后缀，便于把不同站的同一部片聚到一起。"""
    import unicodedata
    # 全角字母/数字/标点先折叠（ＨＤ -> hd、２０２４ -> 2024），否则同片不同写法
    # 会被拆成两组，线路墙/详情绑定因此少一半。
    t = unicodedata.normalize("NFKC", t or "").strip().lower()
    # 去掉空格与常见分隔标点
    t = re.sub(r"[\s·・:：,，.。!！?？'’\"\-—_()（）\[\]【】]+", "", t)
    # 去掉尾部的语言/画质/版本标记（「流浪地球2 4K」「美人余粤语」与正片同名）。
    # 仅去掉整段尾缀且剩余片名非空，避免把片名本身就叫「蓝光」的作品清空；
    # 「第二季」「剧场版」等不是噪声，保留为不同作品。
    for _ in range(3):
        stripped = _TITLE_NOISE_SUFFIX_RE.sub("", t)
        if stripped == t or not stripped:
            break
        t = stripped
    # 去掉年份尾缀（年份单独作为合并键）
    t = re.sub(r"(19|20)\d{2}$", "", t)
    return t




# —— 搜索结果的确定性 ——
# 首屏只等 2s，慢源晚到就会被用户看着“少了”；同一关键词连搜两次，两次
# 快照里已到达的源集合不同，条目数就跟着跳（#142）。这里给同一 (查询, 源代次)
# 加一层只增不减的短期并集：慢源晚到的条目会补进后续快照，不再时有时无；
# 排序改成完全确定性键（相关度、线路数、片名、guid），与源到达顺序无关，
# 截断因此稳定。完全不相关（片名不含关键词）的条目只在有相关命中时丢弃。
_SEARCH_STABLE_TTL = 900.0
_SEARCH_STABLE_MAX = 200
_SEARCH_STABLE: dict[tuple, tuple[float, list[dict]]] = {}


def _search_rel(title: str, year: str, keyword: str) -> int:
    """0=与关键词无关；1=包含；2=同名；3=同名同年。"""
    query_title = _norm_title(keyword)
    if not query_title:
        return 1
    query_year_match = re.search(r"(?:19|20)\d{2}", keyword or "")
    query_year = query_year_match.group(0) if query_year_match else ""
    ntitle = _norm_title(title)
    if ntitle == query_title:
        return 3 if (query_year and str(year or "") == query_year) else 2
    if len(query_title) >= 2 and query_title in ntitle:
        return 1
    return 0


def _search_union(old: list[dict], new: list[dict]) -> list[dict]:
    """按 guid 合并两代搜索结果；线路更全的一份胜出，绝不因晚到而丢片。"""
    merged: dict[str, dict] = {}
    for brief in list(old or []) + list(new or []):
        guid = str(brief.get("guid") or "")
        if not guid:
            continue
        prev = merged.get(guid)
        if prev is None:
            merged[guid] = brief
            continue
        prev_n = sum(len(v) for v in (prev.get("lines") or {}).values())
        cur_n = sum(len(v) for v in (brief.get("lines") or {}).values())
        if cur_n >= prev_n:
            merged[guid] = brief
    return list(merged.values())


def _search_order(briefs: list[dict], keyword: str) -> list[dict]:
    """确定性排序；有相关命中时丢掉完全无关的条目（只影响搜索首屏）。"""
    ranked = []
    for brief in briefs or []:
        rel = _search_rel(brief.get("title") or "", brief.get("year") or "",
                          keyword)
        lines_n = sum(len(v) for v in (brief.get("lines") or {}).values())
        ranked.append((rel, lines_n, _norm_title(brief.get("title") or ""),
                       str(brief.get("guid") or ""), brief))
    ranked.sort(key=lambda row: (-row[0], -row[1], row[2], row[3]))
    if any(row[0] > 0 for row in ranked):
        ranked = [row for row in ranked if row[0] > 0]
    return [row[4] for row in ranked]


def _search_stable_briefs(aggregate_key: tuple, keyword: str,
                          briefs: list[dict]) -> list[dict]:
    """同一 (查询, 源代次) 的结果 15 分钟内只增不减且顺序确定。"""
    key = (aggregate_key[0], aggregate_key[1])
    now = time.time()
    prev = _SEARCH_STABLE.get(key)
    prev_briefs = prev[1] if prev and now - prev[0] < _SEARCH_STABLE_TTL else []
    merged = _search_order(_search_union(prev_briefs, briefs), keyword)
    _SEARCH_STABLE[key] = (now, merged)
    if len(_SEARCH_STABLE) > _SEARCH_STABLE_MAX:
        for old_key in list(_SEARCH_STABLE)[:_SEARCH_STABLE_MAX // 2]:
            _SEARCH_STABLE.pop(old_key, None)
    return merged

_CJK_RE = re.compile(r"[一-鿿]")
# 拼音输入碎片：含音节分隔符 ' 或 ’（gan、gang't、gang'tie'xia）
_PINYIN_SEP_RE = re.compile(r"['’]")


def _should_online(q: str) -> bool:
    """只对"整词"触发在线搜索：
       - 含中文（输入法上屏后）→ 触发
       - 拼音碎片（含 ' 分隔符，或纯小写短音节 ≤6 字符）→ 不触发
       - 英文整词：含空格的多词，或长度 ≥7 的单词（Inception）→ 触发
    """
    if _CJK_RE.search(q):
        # 输入法逐字上屏（“电”->“电视”->“电视剧”）时，单字即触发一次全源
        # 搜索会浪费连接并挤占下一次查询。至少两个字符才是有效词。
        return len(re.sub(r"\s+", "", q)) >= 2
    if _PINYIN_SEP_RE.search(q):
        return False
    if " " in q.strip() and len(q.strip()) >= 4:
        return True
    # 纯单词：拼音音节最长 6（zhuang），用 7 作为英文词门槛
    return len(q) >= 7


# ------------------------------------------------------------- 在线热门媒体库

def _brief_line_flags(brief: dict) -> tuple[str, int | None, set]:
    """扫描 brief 的所有线路，返回 (网盘名标注, 最优健康等级, 网盘源key集合)。

    网盘名：任一线路播放地址命中网盘特征即给出（如"夸克"/"UC"/"阿里"），多盘取首个；
    健康等级：在非死线路里取最优（grade 数值越小越优）；全死则返回 3。"""
    pan_names: list[str] = []
    pan_keys: set = set()
    grades: list[int] = []
    for lname, eps in (brief.get("lines") or {}).items():
        src_key = sourcehealth.source_key_of(lname)
        if src_key:
            g = sourcehealth.display_grade(src_key)
            if g is not None:
                grades.append(g)
        for e in eps:
            url = str(e.get("url") or "")
            pv = _pan_match(url) if url else None
            if pv is not None:
                nm = pv.get("name", "")
                tag = nm.replace("网盘", "")
                if tag and tag not in pan_names:
                    pan_names.append(tag)
                if src_key:
                    pan_keys.add(src_key)
    pan_label = "/".join(pan_names[:3])
    # 只在有真实探测样本时显示健康点；全死(3)且无更优时显示红点
    live = [g for g in grades if g != 3] or grades
    grade = min(live) if live else None
    return pan_label, grade, pan_keys


# 向注入层提供海报角标（网盘名 + 健康等级），使所有 search_item 路径统一生效
try:
    def _badge_flags(b):
        pan, health, keys = _brief_line_flags(b)
        try:
            speed = linepredict.grade(f"{b.get('guid', '')}|0")
        except Exception:
            speed = None
        return pan, health, speed
    inj.set_badge_provider(_badge_flags)
    # 卡片生成时避开已被判定死掉的图床（延迟解析：该函数定义在模块尾部）。
    inj.set_host_dead_provider(lambda host: _poster_host_dead(host))
except Exception:  # noqa: BLE001
    pass


def _brief_poster_badged(brief: dict) -> str:
    """按 brief 线路生成带角标的海报路径。

    只保留网盘资源 ☁ 文字角标；不再烧录测速/健康圆点——后者需要后端逐张下载
    原图并用 Pillow 合成重编码（to_thread），海报墙几十张图会显著拖慢加载，
    且速度信息已在播放时由自动竞速/线路预测体现，无需画在封面上。"""
    # 图源与搜索卡一致：四库优先豆瓣封面；已判死的图床直接换本地片名海报，
    # 否则海报墙会对着一个必然 8s 超时的 URL 干等（展示层，不碰播放）。
    cover = inj.preferred_cover(brief)
    if not cover:
        return ""
    if cover.startswith("http"):
        try:
            prov = inj._host_dead_provider
            if prov is not None and prov(inj._host_of(cover)):
                return inj.title_poster_path(brief.get("title") or "",
                                             brief.get("year") or "")
        except Exception:  # noqa: BLE001
            pass
    pan_label, _health_grade, _ = _brief_line_flags(brief)
    _t = brief.get("title") or ""
    _y = brief.get("year") or ""
    try:
        # health_grade / speed_grade 一律不传（None）→ 纯 CMS 片直接透传原图，
        # 零 Pillow 合成开销；仅网盘资源走一次 ☁ 角标合成。
        return inj._poster_badged(cover, pan_label, None, None, _t, _y)
    except Exception:  # noqa: BLE001
        return inj._poster_titled(cover, _t, _y)


def _hot_card(brief: dict, cat: str) -> dict:
    row = inj.search_item(brief)
    # 海报墙角标：网盘资源 + 源健康点（烧进海报图，原生库无需改 UI）
    try:
        bp = _brief_poster_badged(brief)
        if bp:
            row["poster"] = bp
    except Exception:  # noqa: BLE001
        pass
    # 媒体库内不再重复显示【在线】前缀，让海报墙更接近原生媒体库体验
    title = (brief.get("title") or "").strip()
    remarks = (brief.get("remarks") or "").strip()
    row["title"] = title + (f" ·{remarks}" if remarks else "")
    row["ancestor_guid"] = HOT_LIB_GUIDS[cat]
    row["ancestor_name"] = hot_cat_title(cat)
    row["ancestor_category"] = hot_cat_category(cat)
    row["video_guid"] = video_guid(brief["guid"])
    return _vod_directory_card(row)


def _hot_cat_items(cat: str) -> list[dict]:
    return [b for b in hot_cache.items() if inj.hot_category(b) == cat]


def _hot_rows_all(body: dict, cat: str) -> list[dict]:
    items = _hot_cat_items(cat)
    # parent_guid 可能用于目录/分组；热门库只有一层，非根 parent 直接为空。
    parent = (body.get("parent_guid") or "").strip()
    if parent:
        return []
    rows = [_hot_card(b, cat) for b in items]
    tags = body.get("tags")
    if isinstance(tags, dict):
        wanted = set(tags.get("type") or [])
        media_wanted = wanted & {"Movie", "TV", "Movie,TV"}
        if "Movie,TV" in media_wanted:
            media_wanted.discard("Movie,TV")
            media_wanted.update({"Movie", "TV"})
        if media_wanted:
            rows = [r for r in rows
                    if r.get("type") in media_wanted or r.get("type") == "Directory"]
        watched = str(tags.get("watched") or "")
        if watched in {"0", "1"}:
            want_watched = watched == "1"
            filtered = []
            for r in rows:
                rec = history.get(r["guid"])
                is_watched = bool(rec and rec.get("duration") and
                                  int(rec.get("ts") or 0) >= int(rec.get("duration") or 0) * 0.95)
                if is_watched == want_watched:
                    filtered.append(r)
            rows = filtered
    elif isinstance(tags, list):
        wanted = set(tags) & {"Movie", "TV"}
        if wanted:
            rows = [r for r in rows
                    if r.get("type") in wanted or r.get("type") == "Directory"]

    rows = [_apply_marks(r) for r in rows]
    if int(body.get("is_favorite") or 0):
        rows = [r for r in rows if r.get("is_favorite")]
    kw = str(body.get("keyword") or body.get("q") or body.get("title") or "").strip().lower()
    if kw:
        rows = [r for r in rows if kw in (r.get("title") or "").lower()]

    col = body.get("sort_column", "create_time")
    order = str(body.get("sort_type", "DESC")).upper()
    reverse = order.lower() != "asc"

    def rank(r: dict):
        g = r["guid"]
        b = hot_cache.get_guid(g) or {}
        h = b.get("hot") or {}
        return (h.get("rank") if reverse else -int(h.get("rank") or 0))

    if col == "sort_title":
        rows.sort(key=lambda r: (r.get("title") or ""), reverse=reverse)
    elif col in ("release_date", "air_date", "year"):
        rows.sort(key=lambda r: (r.get("release_date") or ""), reverse=reverse)
    elif col in ("vote_average", "score"):
        def score(r):
            try:
                return float(r.get("vote_average") or 0)
            except ValueError:
                return 0
        rows.sort(key=lambda r: (score(r), rank(r)), reverse=True)
    # create_time / 默认：保持 collect_hot 已计算好的热门顺序，不在这里二次排序。
    return rows


def _chart_rows_all(body: dict, cat: str) -> list[dict]:
    items = chart_cache.items(cat)
    parent = (body.get("parent_guid") or "").strip()
    if parent:
        return []
    rows = [chart_card(it) for it in items]
    tags = body.get("tags")
    if isinstance(tags, dict):
        wanted = set(tags.get("type") or [])
        media_wanted = wanted & {"Movie", "TV", "Movie,TV"}
        if "Movie,TV" in media_wanted:
            media_wanted.discard("Movie,TV")
            media_wanted.update({"Movie", "TV"})
        if media_wanted:
            rows = [r for r in rows
                    if r.get("type") in media_wanted or r.get("type") == "Directory"]
    elif isinstance(tags, list):
        wanted = set(tags) & {"Movie", "TV"}
        if wanted:
            rows = [r for r in rows
                    if r.get("type") in wanted or r.get("type") == "Directory"]
    rows = [_apply_marks(r) for r in rows]
    if int(body.get("is_favorite") or 0):
        rows = [r for r in rows if r.get("is_favorite")]
    kw = str(body.get("keyword") or body.get("q") or body.get("title") or "").strip().lower()
    if kw:
        rows = [r for r in rows if kw in (r.get("title") or "").lower()]

    col = body.get("sort_column", "create_time")
    order = str(body.get("sort_type", "DESC")).upper()
    reverse = order.lower() != "asc"
    # 榜单原始顺序即热度顺序（周榜 rank 在前）。评分/年份/片名排序时保留榜单次序作次级键。
    indexed = list(enumerate(rows))
    if col == "sort_title":
        indexed.sort(key=lambda kv: (kv[1].get("title") or ""), reverse=reverse)
    elif col in ("release_date", "air_date", "year"):
        indexed.sort(key=lambda kv: (kv[1].get("release_date") or ""), reverse=reverse)
    elif col in ("vote_average", "score"):
        def sc(r):
            try:
                return float(r.get("vote_average") or 0)
            except ValueError:
                return 0
        indexed.sort(key=lambda kv: sc(kv[1]), reverse=True)
    return [r for _, r in indexed]


def _fine_category_cards(coarse: str, client, ancestor_guid: str = "",
                         ancestor_name: str = "") -> list[dict]:
    """库内嵌套的视频分类目录卡：仅海量四库第一页顶部展示本大类的细分类
    （动作片/国产剧/短剧…），点入才是资源列表→线路墙；热门四库已改为直接
    平铺榜单影片，不再调用本函数。不单独占用媒体库 L1，避免一级列表膨胀成
    上百张卡。卡片走与资源目录卡同一构造器，保证 Web/App 必需字段齐全
    （缺字段会让客户端解析失败报「网络异常」）。"""
    ag = ancestor_guid or CATALOG_LIB_GUIDS.get(coarse, "")
    an = ancestor_name or catalogmod.catalog_title(coarse)
    # 判死已过窗口的细分类先在后台复探一次首页：有内容才放回目录，避免用户
    # 在目录里看到卡片、点进去却是空白。单飞有界（每次 2 类），不阻塞出页。
    try:
        catalogmod.catalog.schedule_fine_recheck(2)
    except Exception:  # noqa: BLE001
        pass
    cards = []
    for fc in catalogmod.catalog.fine_categories():
        if fc["cat"] != coarse:
            continue
        # 承载封面走统一图源策略：四库条目优先豆瓣封面、死图床降级
        ps = [inj._poster_for_brief(b)
              for b in catalog.cached_page_briefs(fc["key"], 4)]
        row = inj._base_item(
            guid=fine_lib_guid(fc["key"]), type="Directory",
            title=fc["title"], parent_guid=ag, parent_title=an,
            tv_title=an, can_play=0, play_error="")
        # 该细分类页面尚未取过时缓存里没有海报：用本地渲染的分类名海报兜底，
        # 避免「海量四库 → 分类目录」一整屏空封面（首次访问必现）。
        row["poster"] = (ps[0] if ps else "") or inj.title_poster_path(fc["title"])
        row["ancestor_guid"] = ag
        row["ancestor_name"] = an
        row["ancestor_category"] = catalogmod.catalog_mdb(coarse)
        row["play_item_guid"] = ""
        # 与 Web 已验证可解析的资源目录卡逐字段对齐（beta.20 实证差异字段
        # 致 Web 首页「网络异常」）：status 用「在线」、补 runtime/video_guid、
        # parent_guid 留空（导航靠 ancestor_guid）、不带 posters 额外键。
        row["status"] = "在线"
        row["runtime"] = 0
        row["video_guid"] = video_guid(fine_lib_guid(fc["key"]))
        row["parent_guid"] = ""
        row["path"] = ""
        # 不用 _vod_directory_card：它会把 guid 改写成 line-folder（分类 guid 丢失）。
        cards.append(row)
    return clientmod.normalize_cards(cards, client)


def _catalog_card(brief: dict, cat: str) -> dict:
    row = inj.search_item(brief)
    title = (brief.get("title") or "").strip()
    remarks = (brief.get("remarks") or "").strip()
    row["title"] = title + (f" ·{remarks}" if remarks else "")
    row["ancestor_guid"] = CATALOG_LIB_GUIDS.get(cat) or fine_lib_guid(cat)
    row["ancestor_name"] = (catalogmod.catalog_title(cat)
                            if cat in CATALOG_LIB_GUIDS
                            else catalogmod.catalog.fine_title(cat))
    row["ancestor_category"] = catalogmod.catalog_mdb(
        cat if cat in CATALOG_LIB_GUIDS else catalogmod.catalog.fine_coarse(cat))
    row["video_guid"] = video_guid(brief["guid"])
    return _vod_directory_card(row)


_BOOT_MONO = _clock.monotonic()


def _catalog_boot_warming() -> bool:
    """启动后 catalog 尚未就绪：路由未刷新、正在刷新，或独立库首屏还没预热。"""
    try:
        if catalog.routes_stale() or getattr(catalog, "_refreshing", False):
            return True
        return (bool(standalone_sources_active())
                and not getattr(catalog, "_standalone_cache", None))
    except Exception:  # noqa: BLE001
        return False


async def _cold_start_catalog_brief(guid: str, timeout: float = 6.0) -> dict | None:
    """冷启动窗口内，等 catalog 把扩展注入的独立库卡片写进内存再落 store。

    重启后客户端可能直接拿上一次的 item_guid 请求 play/info，此时 catalog 的
    8s 延迟预热还没跑完，store 里没有该卡片，原逻辑会透传官方并得到 Auth Failed。
    这里只在启动后 120s 内、catalog 确实未就绪时做有界等待；命中即落 store，
    超时或正常运行期立即返回 None，不改变既有起播路径与新请求延迟。
    """
    if not guid:
        return None
    try:
        if _clock.monotonic() - _BOOT_MONO > 120:
            return None
        if not _catalog_boot_warming():
            return None
    except Exception:  # noqa: BLE001
        return None
    deadline = _clock.monotonic() + max(0.0, timeout)
    while True:
        cb = _remember_catalog_brief(guid)
        if cb:
            return cb
        if _clock.monotonic() >= deadline:
            return None
        await asyncio.sleep(0.2)


def _remember_catalog_brief(guid: str) -> dict | None:
    """独立库/榜单列表卡从未写入 store：按需把 catalog 内存反查的 brief 落库。

    纯本地、零网络（catalog.find_brief_by_guid 只查已缓存列表/分页）。命中后
    详情与播放链路才能走本地 store；找不到返回 None，调用方继续官方透传。"""
    try:
        cb = catalog.find_brief_by_guid(guid)
    except Exception:  # noqa: BLE001
        return None
    if not cb:
        return None
    try:
        store.remember_merged([cb])
    except Exception:  # noqa: BLE001
        pass
    return cb


# 安卓分类「批次」游标（#127）：App 对 Directory 节点不发 page2，只能靠用户
# 下拉刷新触发新的 page=1。这里把同设备同分类连续的 page=1 视为“刷新”，每次
# 推给下一批，300 条滑完后下拉一次就换新的一批，不会卡死在同一段。
_MOBILE_BATCH: dict = {}
_MOBILE_BATCH_RESET = 5 * 60.0   # 超过 5 分钟视为重新进入 → 从第一批开始


def _mb_key(request, cat: str) -> tuple:
    ip = ""
    try:
        ip = request.client.host if request.client else ""
    except Exception:  # noqa: BLE001
        pass
    ua = ""
    try:
        ua = (request.headers.get("user-agent", "") or "")[:48]
    except Exception:  # noqa: BLE001
        pass
    return (ip, ua, cat)


def _mobile_batch_begin(request, cat: str) -> int:
    """返回本批起始偏移。同一设备/分类在 5 分钟内再次 page=1 → 下一批。"""
    try:
        key = _mb_key(request, cat)
        st = _MOBILE_BATCH.get(key)
        if st and (time.time() - st.get("ts", 0)) < _MOBILE_BATCH_RESET:
            return int(st.get("next") or 0)
        return 0
    except Exception:  # noqa: BLE001
        return 0


def _mobile_batch_commit(request, cat: str, start: int, served: int) -> None:
    """记下本批实际给了多少，下一批从 start+served 开始。"""
    try:
        key = _mb_key(request, cat)
        _MOBILE_BATCH[key] = {"ts": time.time(),
                              "next": int(start) + int(served)}
        if len(_MOBILE_BATCH) > 200:
            for k in list(_MOBILE_BATCH)[:100]:
                _MOBILE_BATCH.pop(k, None)
    except Exception:  # noqa: BLE001
        pass


def _catalog_filter(rows: list[dict], body: dict) -> list[dict]:
    tags = body.get("tags")
    if isinstance(tags, dict):
        wanted = set(tags.get("type") or [])
        mw = wanted & {"Movie", "TV", "Movie,TV"}
        if "Movie,TV" in mw:
            mw.discard("Movie,TV"); mw.update({"Movie", "TV"})
        if mw:
            rows = [r for r in rows
                    if r.get("type") in mw or r.get("type") == "Directory"]
    elif isinstance(tags, list):
        wanted = set(tags) & {"Movie", "TV"}
        if wanted:
            rows = [r for r in rows
                    if r.get("type") in wanted or r.get("type") == "Directory"]
    rows = [_apply_marks(r) for r in rows]
    if int(body.get("is_favorite") or 0):
        rows = [r for r in rows if r.get("is_favorite")]
    kw = str(body.get("keyword") or body.get("q") or body.get("title") or "").strip().lower()
    if kw:
        rows = [r for r in rows if kw in (r.get("title") or "").lower()]
    # 海量库由资源站按“最近更新”排序，前端默认排序即保持此顺序；
    # 用户显式按评分/年份/片名排序时在本页内排序（单页内有效）。
    col = body.get("sort_column", "create_time")
    reverse = str(body.get("sort_type", "DESC")).upper() != "ASC"
    if col == "sort_title":
        rows = sorted(rows, key=lambda r: r.get("title") or "", reverse=reverse)
    elif col in ("release_date", "air_date", "year"):
        rows = sorted(rows, key=lambda r: r.get("release_date") or "", reverse=reverse)
    elif col in ("vote_average", "score"):
        def sc(r):
            try:
                return float(r.get("vote_average") or 0)
            except ValueError:
                return 0
        rows = sorted(rows, key=sc, reverse=True)
    return rows


def _page_args(body: dict, total: int) -> tuple[int, int, int]:
    page_size = max(1, min(int(body.get("page_size") or 22), 100))
    page = int(body.get("page") or body.get("p") or body.get("page_index")
               or body.get("pn") or 1)
    page = max(1, page)
    offset = int(body.get("offset") if body.get("offset") is not None else
                 (page - 1) * page_size)
    offset = max(0, min(offset, total))
    return page_size, offset, min(offset + page_size, total)


async def _json_from_upstream(upstream: Response) -> dict | None:
    try:
        data = json.loads(upstream.body)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


# 官方 mediadb/sum 偶尔要 2~3 秒（鉴权/汇总抖动）。媒体库首屏会等它，
# 用户看到的就是“转圈”。这里缓存上一份官方成功响应，最多等 1.2 秒：
# 超时直接回快照 + 虚拟库计数，后台不用阻塞首屏。键按 Authorization，
# 不同账号的官方库计数不能串。
_MEDIADB_SUM_CACHE: dict[str, tuple[float, dict]] = {}
# 官方「收藏」媒体库 guid（mediadb/list 里发现：标题为收藏/我的收藏/收藏夹）。
# 官方库只统计自己的数据库，在线收藏写不进去，卡片计数会一直是 0/空。
_FAV_LIB_GUIDS: set[str] = set()
_FAV_LIB_TITLES = ("收藏", "我的收藏", "收藏夹", "Favorites")
_MEDIADB_SUM_TTL = 120.0
_MEDIADB_SUM_WAIT = 1.2


def _reset_mediadb_sum_cache() -> None:
    _MEDIADB_SUM_CACHE.clear()


# 管理端关闭/恢复某张虚拟库后，下一次客户端轮询必须看到与库列表一致的计数。
# 这里只做“补热”：清掉首屏计数缓存，并按需补一次榜单/分类数据；单飞 + 延迟，
# 不阻塞 toggle 请求，也不改变播放、选线、竞速和分片路径。
_LIB_REFRESH_TASK: asyncio.Task | None = None
_LIB_REFRESH_PENDING: set[str] = set()


def _schedule_lib_refresh(key: str) -> None:
    global _LIB_REFRESH_TASK
    _LIB_REFRESH_PENDING.add(key)
    if _LIB_REFRESH_TASK is None or _LIB_REFRESH_TASK.done():
        _LIB_REFRESH_TASK = asyncio.create_task(_refresh_libs_after_visibility())


async def _refresh_libs_after_visibility() -> None:
    global _LIB_REFRESH_TASK
    try:
        await asyncio.sleep(0.8)
        keys = set(_LIB_REFRESH_PENDING)
        _LIB_REFRESH_PENDING.clear()
        _reset_mediadb_sum_cache()
        if charts_enabled() and any(k.startswith("chart:") for k in keys):
            cats = [c for c, _t, _c in chartmod.CHART_CATEGORIES
                    if not vlibs.is_hidden(vlibs.make_key(vlibs.K_CHART, c))]
            if cats:
                await asyncio.wait_for(chart_cache.refresh(force=True), timeout=60)
        if catalog_enabled() and any(k.startswith("catalog:") for k in keys):
            cats = [c for c, _t, _c in catalogmod.CATALOG_CATEGORIES
                    if not vlibs.is_hidden(vlibs.make_key(vlibs.K_CATALOG, c))]
            # 只有可见分类真的缺路由时才重建，避免每次隐藏都全量深翻资源站。
            if cats and any(not catalog.available(c) for c in cats):
                await asyncio.wait_for(
                    catalog.refresh_routes(config.enabled_sources()), timeout=90)
    except Exception as exc:  # noqa: BLE001
        _log.warning("refresh libs after visibility change failed: %s", exc)
    finally:
        _LIB_REFRESH_TASK = None
        if _LIB_REFRESH_PENDING:
            _schedule_lib_refresh("")




@app.post("/v/api/v1/user/getData")
async def user_get_data(request: Request):
    """虚拟库的 per-lib 用户数据：官方后端不认识我们的虚拟库 guid，透传会回
    code=-6 → Web 首页弹「网络异常」。虚拟库一律本地回 code0 空数据；
    真实本地库仍透传官方。"""
    try:
        body = await request.json()
    except Exception:
        body = {}
    # Web 用 {key: <库guid>, lan} 取 per-lib 用户数据（App 用 {guid}）；
    # 两种形状都要识别虚拟库，否则官方回 -6 → Web 首页「网络异常」。
    guid = str((body or {}).get("guid") or (body or {}).get("key") or "")
    if guid and _vkey_for_guid(guid):
        return JSONResponse({"code": 0, "msg": "", "data": {}})
    return await forward_upstream(request)


@app.api_route("/v/api/v1/mediadb/list", methods=["GET", "POST"])
async def mediadb_list(request: Request):
    upstream = await forward_upstream(request)
    # 当前账号（用于按账号显隐；识别失败/管理员安全放行）
    viewer = fnusers.resolve(request)
    # 热门四库与海量四库各有独立开关；两类都关时才完全不注入（单源独立库/加固专区
    # 仍应展示，故这里只判断“聚合四库”开关）。
    if not any_virtual_lib_enabled():
        return upstream
    payload = await _json_from_upstream(upstream)
    dbs = payload.get("data") if payload else None
    vlib_guids = (set(CHART_LIB_GUIDS.values()) | set(CATALOG_LIB_GUIDS.values())
                  | {fine_lib_guid(fc["key"])
                     for fc in catalogmod.catalog.fine_categories()}
                  | {standalone_lib_guid(s["id"]) for s in config.all_sources()}
                  | {T4_LIB_GUID})
    # 始终由插件重建虚拟库列表：需要按账号授权 / 手动隐藏 / 自定义顺序过滤，不能直接
    # 透传可能已含“旧虚拟库”的上游响应。先剥掉上游里残留的我们自己的虚拟库，再统一注入。
    if isinstance(dbs, list):
        # 官方「收藏」库只统计官方数据库，在线收藏写不进去 → 卡片永远无数字。
        # 发现它的 guid，mediadb/sum 里用插件本地收藏数补齐（见 mediadb_sum）。
        for _d in dbs:
            try:
                if str(_d.get("title") or "").strip() in _FAV_LIB_TITLES:
                    _FAV_LIB_GUIDS.add(str(_d.get("guid") or ""))
            except Exception:
                pass
        dbs = [d for d in dbs if d.get("guid") not in vlib_guids]
    synthetic = not isinstance(dbs, list)
    if synthetic:
        # 官方失败、鉴权失败（invalid sign）或返回了异常形状时，都由插件用
        # 自己的虚拟库兜底。不能把官方错误原样透传，否则客户端会整页“加载失败”。
        dbs = []
    try:
        inserts = []
        if _t4_sources():
            inserts.append(_get_t4_browser().library())
        # 1) 豆瓣真实榜单四库（独立开关 hot_library_enabled）
        if charts_enabled():
            for cat, _t, _c in chartmod.CHART_CATEGORIES:
                ps = []
                for it in chart_cache.items(cat):
                    p = inj.poster_for_chart_item(it)
                    if p:
                        ps.append(p)
                    if len(ps) >= 8:
                        break
                inserts.append({
                    "guid": CHART_LIB_GUIDS[cat],
                    "title": chartmod.chart_cat_title(cat),
                    "poster": ps[0] if ps else "",
                    "posters": ps,
                    "category": chartmod.chart_cat_mdb(cat),
                    "view_type": 0, "poster_type": 0, "refresh_disabled": True,
                })
        # 2) 海量分类片库（资源站深翻）；仅在已建立分类路由时展示。
        # 海报只读本页/密集缓存，绝不在此联网抓取——TV/安卓 App 对该接口超时很敏感，
        # 一次资源站首页请求可能耗时十余秒，导致客户端提示“加载失败/媒体库不存在”。
        # 海量四库独立开关 catalog_library_enabled
        _cat_ok = any(catalog.available(c) for c, _, _ in catalogmod.CATALOG_CATEGORIES)
        if catalog_enabled() and not _cat_ok:
            _now = time.time()
            if _now - _CATALOG_DIAG_AT[0] > 300:
                _CATALOG_DIAG_AT[0] = _now
                _log.info("catalog libs hidden: %s", _catalog_diag()["reason"])
        if catalog_enabled() and _cat_ok:
            for cat, _t, _c in catalogmod.CATALOG_CATEGORIES:
                if not catalog.available(cat):
                    continue
                ps = [inj._poster_for_brief(b)
                      for b in catalog.cached_page_briefs(cat, 8)]
                inserts.append({
                    "guid": CATALOG_LIB_GUIDS[cat],
                    "title": catalogmod.catalog_title(cat),
                    "poster": ps[0] if ps else "",
                    "posters": ps,
                    "category": catalogmod.catalog_mdb(cat),
                    "view_type": 0, "poster_type": 0, "refresh_disabled": True,
                })
        # 3) 单源独立媒体库（用户在管理页为某个源勾选“作为独立媒体库”）
        for s in standalone_sources_active():
            scope = s["id"]
            # 独立库是用户显式启用的长期配置，不能因重启/一次路由探测失败
            # 就隐藏整张卡片。路由未就绪时仍显示库，后台重建后补内容/海报。
            if not catalog.standalone_available(scope) and \
                    catalog.routes_stale() and not catalog._refreshing:
                _bg_task(catalog.refresh_routes(config.enabled_sources()))
            ps: list[str] = []
            # 独立库（红果/黄果/18JAV…）不走聚合 get_window，海报只在
            # _standalone_cache 或启动恢复的持久流里，_dense 永远为空——所以
            # 这里必须用独立库专用取值口，不能复用聚合缓存（#135 两次复现）。
            try:
                ps = catalog.cached_standalone_posters(scope, 8)
            except Exception:
                ps = []
            if not ps:
                try:
                    ps = [(b.get("poster") or "").strip()
                          for b in catalog.standalone_poster_briefs(scope, 8)
                          if (b.get("poster") or "").strip()]
                except Exception:
                    ps = []
            if not ps:
                # 重启后首次、且该库从未被打开过：后台建路由 + 补首屏，
                # 下一次刷新即有封面；绝不阻塞 mediadb/list。
                _log.info("lib poster miss scope=%s", scope)
                _bg_task(catalog.warm_standalone(scope))
            inserts.append({
                "guid": standalone_lib_guid(scope),
                "title": standalone_lib_name(s),
                "poster": ps[0] if ps else "",
                "posters": [inj._poster(p) for p in ps],
                "category": "Mix", "view_type": 0, "poster_type": 0,
                "refresh_disabled": True,
            })
        # 4) TVBox 加固源专区（每个启用且运行时在线的加固源一张库卡片）。
        # 海报只读缓存（后台预热），绝不在此联网——该接口对超时极敏感。

        # 5) 小雅分类媒体库（电影/剧集/综艺/动漫/纪录片/短剧 各一张卡片）
        # —— 统一：为每张虚拟库建立 guid→稳定库键 映射（供显隐/授权/排序）——
        guid2key: dict[str, str] = {T4_LIB_GUID: vlibs.K_T4}
        for cat, g in CHART_LIB_GUIDS.items():
            guid2key[g] = vlibs.make_key(vlibs.K_CHART, cat)
        for cat, g in CATALOG_LIB_GUIDS.items():
            guid2key[g] = vlibs.make_key(vlibs.K_CATALOG, cat)
        for s in standalone_sources_active():
            guid2key[standalone_lib_guid(s["id"])] = vlibs.make_key(vlibs.K_STANDALONE, s["id"])

        # 1) 标注库键；2) 过滤“管理员隐藏”与“当前账号无权限”的库
        visible = []
        for d in inserts:
            key = guid2key.get(d["guid"], "")
            d["_vkey"] = key
            if key and not vlibs.account_can_see(viewer, key):
                continue
            visible.append(d)

        # 3) 虚拟库之间按自定义顺序排列（未列出的保持原有次序追加在后）
        ordered_keys = vlibs.lib_order()

        def _ko(d):
            k = d.get("_vkey", "")
            try:
                return ordered_keys.index(k)
            except ValueError:
                return 10_000_000

        indexed = [d for d in visible if _ko(d) < 10_000_000]
        tail = [d for d in visible if _ko(d) >= 10_000_000]
        indexed.sort(key=_ko)
        visible = indexed + tail

        # 4) 相对本地库的位置：front=之前；back=之后；after=插到指定本地库之后。
        pinned_set = config.pinned_lib_guids()
        pinned = [d for d in visible if d["guid"] in pinned_set]
        rest = [d for d in visible if d["guid"] not in pinned_set]
        placement = vlibs.lib_placement_default()
        for i, d in enumerate(pinned):
            d["sort_num"] = 20_000_000 - i
        for d in visible:
            d.pop("_vkey", None)
        if placement == "back":
            for i, d in enumerate(rest):
                d["sort_num"] = 0
            dbs.extend(pinned + rest)
        elif placement == "after":
            anchor = vlibs.lib_anchor()
            pos = next((i for i, d in enumerate(dbs) if d.get("guid") == anchor), -1)
            for i, d in enumerate(rest):
                d["sort_num"] = 10_000_000 - i
            block = pinned + rest
            if pos >= 0:
                for d in reversed(block):
                    dbs.insert(pos + 1, d)
            else:
                # 锚点库不存在（被删/改名）→ 兜底放到本地库之后
                dbs.extend(block)
        else:  # front
            for i, d in enumerate(rest):
                d["sort_num"] = 10_000_000 - i
            dbs[0:0] = rest
            dbs[0:0] = pinned
        if not isinstance(payload, dict):
            payload = {"code": 0, "msg": "", "data": []}
        # 官方该接口失败时我们用虚拟库兜底，必须把整体码改为成功，否则 App 直接报错
        if payload.get("code") != 0:
            payload["code"] = 0
            payload["msg"] = ""
        if synthetic:
            # POST 打到官方不支持的路径时上游会带 message=Not Implemented，
            # 即便我们已改成 code=0，严格客户端仍可能把 message 当错误弹出来。
            payload.pop("message", None)
        payload["data"] = dbs
        return JSONResponse(payload)
    except Exception as exc:
        _log.warning("inject virtual mediadb failed: %s", exc)
        return upstream


@app.get("/v/api/v1/mdb/{guid}")
async def mdb_detail(guid: str, request: Request):
    """App（Flutter）打开媒体库前会用 /mdb/<guid> 校验库是否存在。"""
    # 子账号无权限 / 被隐藏的虚拟库：伪装成“库不存在”，防止直接用 guid 进入
    if not _viewer_can_open_lib(request, guid):
        return JSONResponse({"code": -6, "msg": "此媒体库不存在", "data": None})

    if guid == T4_LIB_GUID:
        # 无启用的 T4 源：库视为不存在（-6），且绝不实例化 T4 浏览器（共存契约）。
        if not _t4_sources():
            return JSONResponse({"code": -6, "msg": "T4 library unavailable",
                                 "data": None})
        return JSONResponse({"code": 0, "msg": "", "data": _get_t4_browser().library(detail=True)})
    async def posters_for(items: list[str], n: int = 8) -> list[str]:
        ps = []
        for cover in items:
            p = inj._poster(cover)
            if p:
                ps.append(p)
            if len(ps) >= n:
                break
        return ps

    vguid = None
    if guid in CHART_GUID_CAT:
        cat = CHART_GUID_CAT[guid]
        try:
            posters = await posters_for([it.get("cover") or ""
                                         for it in chart_cache.items(cat)])
        except Exception:
            posters = []
        payload = {
            "guid": guid,
            "name": chartmod.chart_cat_title(cat),
            "category": chartmod.chart_cat_mdb(cat),
            "dir_list": [], "lan": "zh-CN", "auto_scrap_subtitle": 0,
            "include_adult": False, "subtitle_lan": "zh-CN",
            "poster": posters[0] if posters else "",
            "poster_type": 0, "posters": posters,
            "view_type": 0, "last_update_time": 0, "sort_num": 0,
            "auto_progress_thumb": 0, "skip_filesize": 0,
            "prefer_local_nfo": 0, "refresh_disabled": True,
        }
        return JSONResponse({"code": 0, "msg": "", "data": payload})

    if guid in CATALOG_GUID_CAT:
        cat = CATALOG_GUID_CAT[guid]
        posters = []
        try:
            if catalog.available(cat):
                posters = [inj._poster_for_brief(b)
                           for b in catalog.cached_page_briefs(cat, 8)]
        except Exception:
            posters = []
        payload = {
            "guid": guid,
            "name": catalogmod.catalog_title(cat),
            "category": catalogmod.catalog_mdb(cat),
            "dir_list": [], "lan": "zh-CN", "auto_scrap_subtitle": 0,
            "include_adult": False, "subtitle_lan": "zh-CN",
            "poster": posters[0] if posters else "",
            "poster_type": 0, "posters": posters,
            "view_type": 0, "last_update_time": 0, "sort_num": 0,
            "auto_progress_thumb": 0, "skip_filesize": 0,
            "prefer_local_nfo": 0, "refresh_disabled": True,
        }
        return JSONResponse({"code": 0, "msg": "", "data": payload})

    # 单源独立媒体库
    sscope = standalone_source_of(guid)
    if sscope and any(s["id"] == sscope for s in standalone_sources_active()):
        src = next((s for s in config.all_sources() if s["id"] == sscope), {})
        posters = []
        try:
            ps: list[str] = []
            for cat in list(catalogmod.CATALOG_CATEGORIES):
                if catalog.available(cat, sscope):
                    for p in catalog.cached_page_posters(cat, 8, sscope):
                        if p not in ps:
                            ps.append(p)
                    if len(ps) >= 8:
                        break
            posters = [inj._poster(p) for p in ps[:8]]
        except Exception:
            posters = []
        payload = {
            "guid": guid, "name": standalone_lib_name(src),
            "category": "Mix",
            "dir_list": [], "lan": "zh-CN", "auto_scrap_subtitle": 0,
            "include_adult": False, "subtitle_lan": "zh-CN",
            "poster": posters[0] if posters else "",
            "poster_type": 0, "posters": posters,
            "view_type": 0, "last_update_time": 0, "sort_num": 0,
            "auto_progress_thumb": 0, "skip_filesize": 0,
            "prefer_local_nfo": 0, "refresh_disabled": True,
        }
        return JSONResponse({"code": 0, "msg": "", "data": payload})

    # TVBox 加固源专区库

    # 小雅分类媒体库

    # 兼容旧热门库 guid
    if is_hot_guid(guid):
        cat = HOT_GUID_CAT.get(guid) or ("tv" if guid == HOT_LEGACY_GUID else "movie")
        return JSONResponse({"code": 0, "msg": "", "data": {
            "guid": guid, "name": chartmod.chart_cat_title(cat),
            "category": chartmod.chart_cat_mdb(cat),
            "dir_list": [], "lan": "zh-CN", "auto_scrap_subtitle": 0,
            "include_adult": False, "subtitle_lan": "zh-CN",
            "poster": "", "poster_type": 0, "posters": [],
            "view_type": 0, "last_update_time": 0, "sort_num": 0,
            "auto_progress_thumb": 0, "skip_filesize": 0,
            "prefer_local_nfo": 0, "refresh_disabled": True}})

    return await forward_upstream(request)


@app.api_route("/v/api/v1/mediadb/sum", methods=["GET", "POST"])
async def mediadb_sum(request: Request):
    if not any_virtual_lib_enabled():
        return await forward_upstream(request)
    # 首屏计数走短缓存：官方成功响应最多等 1.2s，超时/鉴权失败就回上一份
    # 成功快照；下面再叠加本插件的虚拟库计数。缓存只存“官方原始响应”，
    # 不存注入后的结果，避免 total 每次重复累加。
    ckey = (request.headers.get("authorization")
            or request.headers.get("x-authx") or "anon")
    now = time.monotonic()
    cached = _MEDIADB_SUM_CACHE.get(ckey)
    payload = None
    synthetic = True
    if cached and now - cached[0] < _MEDIADB_SUM_TTL:
        payload = {"code": 0, "msg": "",
                   "data": dict(cached[1].get("data") or {})}
        synthetic = False
    else:
        got = None
        try:
            upstream = await asyncio.wait_for(
                forward_upstream(request), timeout=_MEDIADB_SUM_WAIT)
            got = await _json_from_upstream(upstream)
        except Exception:
            got = None
        if got and got.get("code") == 0 and isinstance(got.get("data"), dict):
            payload = got
            synthetic = False
            _MEDIADB_SUM_CACHE[ckey] = (
                now, {"code": 0, "msg": "",
                      "data": dict(got.get("data") or {})})
            if len(_MEDIADB_SUM_CACHE) > 64:
                oldest = min(_MEDIADB_SUM_CACHE,
                             key=lambda k: _MEDIADB_SUM_CACHE[k][0])
                _MEDIADB_SUM_CACHE.pop(oldest, None)
        elif cached:
            payload = {"code": 0, "msg": "",
                       "data": dict(cached[1].get("data") or {})}
            synthetic = False
        else:
            payload = {"code": 0, "msg": "", "data": {}}
    if not isinstance(payload.get("data"), dict):
        payload["data"] = {}
    # 计数与收藏夹读取共用同一账号分区（收藏按飞牛账号隔离，issue #121）
    _vtokens = None
    try:
        _vu = fnusers.resolve(request)
        if _vu.get("known"):
            _vtokens = histmod.set_current_user(
                _vu.get("guid"), bool(_vu.get("is_admin")))
    except Exception:
        _vtokens = None
    total_added = 0
    # 计数必须和 mediadb/list 使用同一套显隐语义：管理员关掉的库不能再报数，
    # 否则客户端按计数找卡片会落空（关闭海量后热门空白即由此放大）。
    if _t4_sources() and not vlibs.is_hidden(vlibs.K_T4) and \
            _viewer_can_open_lib(request, T4_LIB_GUID):
        count = len(_t4_sources())
        payload["data"][T4_LIB_GUID] = count
        total_added += count
    if charts_enabled():
        for cat, _t, _c in chartmod.CHART_CATEGORIES:
            if vlibs.is_hidden(vlibs.make_key(vlibs.K_CHART, cat)):
                continue
            n = len(chart_cache.items(cat))
            if n:
                payload["data"][CHART_LIB_GUIDS[cat]] = n
                total_added += n
    if catalog_enabled():
        for cat, _t, _c in catalogmod.CATALOG_CATEGORIES:
            if vlibs.is_hidden(vlibs.make_key(vlibs.K_CATALOG, cat)):
                continue
            if catalog.available(cat):
                n = catalog.total(cat)
                if n:
                    payload["data"][CATALOG_LIB_GUIDS[cat]] = n
                    total_added += n
    for s in standalone_sources_active():
        scope = s["id"]
        if vlibs.is_hidden(vlibs.make_key(vlibs.K_STANDALONE, scope)):
            continue
        if catalog.standalone_available(scope):
            pool = list(catalogmod.CATALOG_CATEGORIES)
            if features.ADULT and s.get("adult"):
                pool = pool + [(catalogmod.ADULT_CAT, "", "")]
            n = sum(catalog.total(c, scope) for c, _, _ in pool)
            if n:
                payload["data"][standalone_lib_guid(scope)] = n
                total_added += n
    # 官方「收藏」卡：官方计数只覆盖它自己的数据库，这里补上插件本地收藏，
    # 卡片才能显示真实条数（issue #121）。
    try:
        _nfav = len(marks.favorite_records())
        if _nfav:
            for _fg in list(_FAV_LIB_GUIDS):
                cur = int(payload["data"].get(_fg) or 0)
                if _nfav > cur:
                    payload["data"][_fg] = _nfav
                    total_added += _nfav - cur
    except Exception:
        pass
    if total_added:
        payload["data"]["total"] = int(payload["data"].get("total", 0)) + total_added
    if synthetic:
        payload.pop("message", None)
    if _vtokens is not None:
        try:
            histmod.reset_current_user(_vtokens)
        except Exception:
            pass
    return JSONResponse(payload)






_LINE_FOLDER_PREFIX = "fnmedia-line-folder:"
_LINE_ITEM_PREFIX = "fnmedia-line-item:"
_LINE_SEASON_PREFIX = "fnmedia-line-season:"
# 集卡 guid 的第 5 段标记（#140）：同一部剧的「来源卡」与「集卡」不能用同一个
# guid——Web 集页拿 item.type 校验路由类型，来源卡是 TV、集卡必须是 Episode，
# 否则前端守卫直接 replace('/')（用户看到的「选一集就跳回首页」）。
_LINE_ITEM_EP_SUFFIX = "ep"


def _line_season_guid(og: str, line: str, season: int = 1) -> str:
    raw = f"{og}|{line}|{int(season or 1)}".encode("utf-8")
    return _LINE_SEASON_PREFIX + base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _parse_line_season_guid(guid: str) -> tuple[str, str, int] | None:
    if not isinstance(guid, str) or not guid.startswith(_LINE_SEASON_PREFIX):
        return None
    try:
        token = guid[len(_LINE_SEASON_PREFIX):]
        token += "=" * (-len(token) % 4)
        og, line, season = base64.urlsafe_b64decode(token.encode()).decode().split("|", 2)
        return og, line, int(season or 1)
    except Exception:
        return None


def _line_folder_guid(og: str) -> str:
    if isinstance(og, str) and og.startswith(_LINE_FOLDER_PREFIX):
        return og  # 幂等，避免多次包装
    return _LINE_FOLDER_PREFIX + og


def _parse_line_folder_guid(guid: str) -> str | None:
    if isinstance(guid, str) and guid.startswith(_LINE_FOLDER_PREFIX):
        return guid[len(_LINE_FOLDER_PREFIX):]
    return None


def _line_item_guid(og: str, line: str, index: int = 0,
                    season: int | None = None,
                    episode: bool = False) -> str:
    # 旧三段格式逐字保留；仅小雅多季线路使用第四段，非小雅不受影响。
    # episode=True 追加第 5 段 "|ep"：身份仍按前三段解析，只用来区分线路墙
    # 来源卡（item.type=TV）与季页集卡（item.type=Episode）。
    raw_text = f"{og}|{line}|{int(index or 0)}"
    if season is not None or episode:
        raw_text += f"|{max(1, int(season or 1))}"
    if episode:
        raw_text += f"|{_LINE_ITEM_EP_SUFFIX}"
    raw = raw_text.encode("utf-8")
    return _LINE_ITEM_PREFIX + base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _parse_line_item_parts(guid: str) -> tuple[str, str, int, int | None] | None:
    if not isinstance(guid, str) or not guid.startswith(_LINE_ITEM_PREFIX):
        return None
    try:
        token = guid[len(_LINE_ITEM_PREFIX):]
        token += "=" * (-len(token) % 4)
        parts = base64.urlsafe_b64decode(token.encode()).decode().split("|")
        if len(parts) == 5 and parts[4] == _LINE_ITEM_EP_SUFFIX:
            parts = parts[:4]
        if len(parts) not in (3, 4):
            return None
        return (parts[0], parts[1], int(parts[2] or 0),
                max(1, int(parts[3])) if len(parts) == 4 else None)
    except Exception:
        return None


def _line_item_is_episode(guid: str) -> bool:
    """集卡 guid（带 "|ep" 标记）→ True；线路墙来源卡/影片卡 → False。"""
    if not isinstance(guid, str) or not guid.startswith(_LINE_ITEM_PREFIX):
        return False
    try:
        token = guid[len(_LINE_ITEM_PREFIX):]
        token += "=" * (-len(token) % 4)
        parts = base64.urlsafe_b64decode(token.encode()).decode().split("|")
        return len(parts) == 5 and parts[4] == _LINE_ITEM_EP_SUFFIX
    except Exception:
        return False


def _parse_line_item_guid(guid: str) -> tuple[str, str, int] | None:
    parts = _parse_line_item_parts(guid)
    return parts[:3] if parts else None


def _vod_directory_card(row: dict) -> dict:
    """一级影片卡改为文件夹；进入后陈列该片线路海报，不展开季集。"""
    row["type"] = "Directory"
    row["guid"] = _line_folder_guid(row["guid"])
    row["can_play"] = 0
    row["play_item_guid"] = ""
    row["play_error"] = ""
    row["ancestor_category"] = "Mix"
    row["number_of_episodes"] = 0
    row["number_of_seasons"] = 0
    row["local_number_of_episodes"] = 0
    row["local_number_of_seasons"] = 0
    row["season_number"] = 0
    row["episode_number"] = 0
    return row


def _search_result_card(brief: dict) -> dict:
    """搜索结果一级卡：与媒体库一致的「文件夹 → 二级线路墙」形态。

    默认关闭：搜索结果保持开发版主线形态——一张卡带集数/季数聚合，点开直接播
    最优线路。开启 search_line_wall 后才把可播卡转成 Directory：点击进入该片的
    二级目录，按来源列出线路卡由用户选线路（与首页线路墙一致）；只有一条线路也
    转目录。缺省值必须是 False，否则会顶掉主线的集数聚合。
    """
    row = inj.search_item(brief)
    try:
        if not config.get().get("search_line_wall", False):
            return row
        if not brief.get("guid") or not brief.get("lines"):
            return row
        return _vod_directory_card(row)
    except Exception:  # noqa: BLE001
        return row


def _vod_resume_index(brief: dict) -> int:
    if not inj.is_tv(brief):
        return 0
    try:
        ep_guids = store.tv_episode_guids(brief.get("guid", ""), regular_only=True)
        target_eg, _ = history.resume_episode(ep_guids)
        ep = store.get_episode(target_eg) if target_eg else None
        return int((ep or {}).get("index", 0) or 0)
    except Exception:
        return 0


def _line_episode_count(og: str, line: str) -> int:
    """固定线路的可播集数：优先按该线路直放集统计（保持各线路独立集数），
    解析线（direct=False，list_episodes 为 0）回退到全局集索引，避免显示 0。"""
    if dm_burn.is_line(line):
        # 烧录线只按“已生成完的集”计数：集号可能与原线路不同步，按 index 对齐。
        try:
            return dm_burn.episodes_count(dm_burn.key_of_line(line))
        except Exception:  # noqa: BLE001
            return 0
    try:
        per_line = len(store.list_episodes(og, line))
        if per_line > 0:
            return per_line
    except Exception:
        pass
    try:
        return len(store.tv_episode_guids(og, regular_only=True))
    except Exception:
        return 0


_SPEED_HEAD_RE = re.compile(r"^[⚡🕒](?:均)?\d+(?:\.\d+)?(?:KB/s|MB/s|s) · ")


def _line_speed_badge(og: str, line: str, index: int = 0) -> str:
    """线路墙卡片上的速度角标（只读已有实测证据，绝不发起探测）。

    优先级：该片该线真实播放吞吐 → 该片该线实测起播延迟 → 源级健康平均延迟。
    都没有就返回空串（不显示，避免给用户“未测也像很快”的错觉）。"""
    try:
        ev = linepredict.title_line_speed(og, line)
        if ev:
            kind, val = ev
            if kind == "rate" and val > 0:
                if val >= 1024 * 1024:
                    return f"⚡{val / 1048576:.1f}MB/s · "
                return f"⚡{max(1.0, val / 1024):.0f}KB/s · "
            if kind == "latency" and val > 0:
                return f"{'⚡' if val < 1.5 else '🕒'}{val:.2f}s · "
        st = sourcehealth.stats(sourcehealth.source_key_of(line))
        if st.get("samples", 0) >= 3 and st.get("avg_latency"):
            lat = float(st["avg_latency"])
            return f"{'⚡' if lat < 1.5 else '🕒'}均{lat:.2f}s · "
    except Exception:
        pass
    return ""



def _wall_line_speed_key(og: str, line: str) -> tuple[int, float]:
    """线路墙排序键：有实测证据的线排前面，越快越靠前；没证据落回源优先级。

    只读既有证据（真实播放吞吐 / 本片实测起播延迟 / 源级健康平均延迟），
    排序本身只读既有证据；缺失的本片证据由展示层 `_wall_speed_probe_kick`
    有界并发地补（见下方），不参与选线、竞速、清单或分片。
    0=吞吐（越大越快）、1=本片延迟、2=源级均值、3=无。"""
    try:
        ev = linepredict.title_line_speed(og, line)
        if ev:
            kind, val = ev
            if kind == "rate" and val > 0:
                return (0, -float(val))
            if kind == "latency" and val > 0:
                return (1, float(val))
        st = sourcehealth.stats(sourcehealth.source_key_of(line))
        if st.get("samples", 0) >= 3 and st.get("avg_latency"):
            return (2, float(st["avg_latency"]))
    except Exception:
        pass
    return (3, 0.0)


# ── 线路墙速度补齐（展示层）：只为「按速度快慢排线路卡」补本片实测证据。
# 有界并发 + 单飞 + 只探廉价直放线；绝不改选线/竞速/清单/分片，也不阻塞起播。
_WALL_SPEED_TASKS: dict[tuple[str, int], "asyncio.Task"] = {}
_WALL_SPEED_SEM = None
_WALL_PROBE_MAX_LINES = 24
_WALL_PROBE_SKIP_FLAGS = ("xsrc", "guard", "drpy", "catvod", "spider_src",
                          "pyspider", "xinmo", "resolve", "redirect", "pan")


def _wall_speed_probe_enabled() -> bool:
    """墙测速探测开关；unittest 进程默认关闭，避免用例互相起后台任务。"""
    if os.environ.get("FNM_DISABLE_WALL_SPEED_PROBE"):
        return False
    if "unittest" in sys.modules and os.environ.get(
            "FNM_WALL_SPEED_PROBE_IN_TESTS") != "1":
        return False
    return True


def _wall_speed_wait_sec() -> float:
    try:
        v = float(os.environ.get("FNM_WALL_SPEED_WAIT", "0.5") or 0.5)
    except (TypeError, ValueError):
        v = 0.5
    return max(0.0, min(3.0, v))


def _wall_speed_probe_timeout() -> float:
    try:
        v = float(os.environ.get("FNM_WALL_SPEED_TIMEOUT", "3.0") or 3.0)
    except (TypeError, ValueError):
        v = 3.0
    return max(0.5, min(8.0, v))


def _wall_speed_sem():
    global _WALL_SPEED_SEM
    if _WALL_SPEED_SEM is None:
        try:
            n = int(os.environ.get("FNM_WALL_SPEED_CONCURRENCY", "12") or 12)
        except (TypeError, ValueError):
            n = 12
        _WALL_SPEED_SEM = asyncio.Semaphore(max(1, min(24, n)))
    return _WALL_SPEED_SEM


def _wall_speed_reset() -> None:
    """测试用：清空单飞表与并发信号量。"""
    global _WALL_SPEED_SEM
    for t in list(_WALL_SPEED_TASKS.values()):
        if not t.done():
            t.cancel()
    _WALL_SPEED_TASKS.clear()
    _WALL_SPEED_SEM = None


def _wall_speed_candidates(og: str, index: int, title: str,
                           lines: list[dict]) -> list[dict]:
    """挑出需要补测速证据的廉价直放线（跳过解析型/加固型/专用源线）。

    已有源级健康画像的源按权重优先探测：死亡冷却最后、已知快的源排最前，
    让首墙 0.5s 等待窗优先拿到最可能快线路的实测证据；同权重保持原优先级。"""
    out: list[dict] = []
    seen: set[str] = set()
    for t in lines or []:
        if not isinstance(t, dict):
            continue
        line = str(t.get("line") or "")
        url = str(t.get("url") or "")
        if not line or not url or line in seen:
            continue
        if any(t.get(k) for k in _WALL_PROBE_SKIP_FLAGS):
            continue
        if line.startswith(("xiaoya::", "builtin-pansou::", "builtin-xiaoya::")):
            continue
        try:
            if linepredict.title_line_speed(str(og), line):
                continue
        except Exception:  # noqa: BLE001
            pass
        seen.add(line)
        out.append(dict(t, online_guid=str(og), index=int(index or 0),
                        title=str(title or "")))
    if len(out) > 1:
        def _rank(t: dict) -> tuple:
            try:
                sk = sourcehealth.source_key_of(str(t.get("line") or ""))
                return sourcehealth.weight(sk) if sk else (2, 0.0, 0.0)
            except Exception:  # noqa: BLE001
                return (2, 0.0, 0.0)
        out.sort(key=_rank)
    return out[:_WALL_PROBE_MAX_LINES]


async def _wall_speed_probe_worker(key: tuple[str, int], og: str, parent: str,
                                   request, cands: list[dict]) -> bool:
    """并发探测本片各条廉价线路的首播延迟，登记后丢弃墙快照以便下次按速度重排。"""
    sem = _wall_speed_sem()
    timeout = _wall_speed_probe_timeout()

    async def _one(c: dict) -> bool:
        async with sem:
            try:
                lat = await asyncio.wait_for(
                    _probe_latency(c, request, build_hls=False,
                                   measure_seg=False), timeout)
            except Exception:  # noqa: BLE001
                return False
            return lat is not None

    recorded = False
    try:
        results = await asyncio.gather(
            *(_one(c) for c in cands), return_exceptions=True)
        recorded = any(r is True for r in results)
    except Exception:  # noqa: BLE001
        recorded = False
    finally:
        if recorded:
            try:
                _wall_cache_forget(parent)
            except Exception:  # noqa: BLE001
                pass
    return recorded


def _wall_speed_probe_kick(parent: str, index: int, brief: dict,
                           lines: list[dict], request):
    """为线路墙启动/复用一个后台测速任务（同片同集单飞）。"""
    try:
        if not _wall_speed_probe_enabled() or request is None:
            return None
        og = str((brief or {}).get("guid") or parent)
        key = (og, int(index or 0))
        cur = _WALL_SPEED_TASKS.get(key)
        if cur is not None and not cur.done():
            return cur
        cands = _wall_speed_candidates(
            og, int(index or 0), str((brief or {}).get("title") or ""), lines)
        if not cands:
            return None
        task = _bg_task(_wall_speed_probe_worker(
            key, og, str(parent), request, cands))
        _WALL_SPEED_TASKS[key] = task

        def _done(t, _k=key):
            if _WALL_SPEED_TASKS.get(_k) is t:
                _WALL_SPEED_TASKS.pop(_k, None)

        task.add_done_callback(_done)
        return task
    except Exception:  # noqa: BLE001
        return None


def _wall_speed_kick_cached(parent: str, request):
    """墙快照命中时若有缺证据的线，后台补测速并在完成后让快照失效。"""
    try:
        if not _wall_speed_probe_enabled() or request is None:
            return None
        b = store.get_title_by_guid(parent)
        if not b:
            return None
        idx = _vod_resume_index(b)
        lines = store.target_lines({"online_guid": parent, "index": idx})
        return _wall_speed_probe_kick(parent, idx, b, lines, request)
    except Exception:  # noqa: BLE001
        return None


def _wall_wait_remaining(started: float, limit: float, ready: bool) -> float:
    """已有正片时，辅助信息共用首屏预算。空墙仍等可能唯一可用的小雅。"""
    if not ready:
        return limit
    return min(limit, max(0.0, started + 0.08 - _clock.monotonic()))


def _wall_xiaoya_done(task, parent: str) -> None:
    if not task.cancelled() and task.exception() is None and task.result():
        _wall_cache_forget(parent)


async def _wall_speed_wait(task, *, started=None) -> None:
    """给首次出墙的本片测速一个很短的等待窗口；超时就走后台补齐。"""
    if task is None or task.done():
        return
    w = _wall_speed_wait_sec()
    if started is not None and "FNM_WALL_SPEED_WAIT" not in os.environ:
        w = _wall_wait_remaining(started, w, True)
    if w <= 0:
        return
    try:
        await asyncio.wait({task}, timeout=w)
    except Exception:  # noqa: BLE001
        pass


def _wall_speed_title(title: str) -> str:
    """去掉速度角标后的卡名（同名去重用）。"""
    return _SPEED_HEAD_RE.sub("", title or "")


_WALL_BASE_ROW: dict | None = None


def _vod_line_card(brief: dict, line: str, index: int, parent: str,
                   base_row: dict | None = None) -> dict:
    global _WALL_BASE_ROW
    og = brief["guid"]
    provider = line.split("::", 1)[0]
    source = _provider_display(provider)
    title = brief.get("title", "")
    if base_row is None:
        base_row = _WALL_BASE_ROW
    row = dict(base_row) if base_row else inj.detail_item(brief)
    item_guid = _line_item_guid(og, line, index)
    folder_guid = _line_folder_guid(og)
    is_tv = inj.is_tv(brief)
    if is_tv:
        ep_count = _line_episode_count(og, line)
        row.update({
            "type": "TV",
            "number_of_seasons": 1,
            "number_of_episodes": ep_count,
        })
    else:
        row.update({
            "type": "Movie",
            "number_of_seasons": 0,
            "number_of_episodes": 0,
            "local_number_of_episodes": 0,
            "local_number_of_seasons": 0,
        })
    row.update({
        "guid": item_guid,
        # 角标放最前：列表卡片只显示标题前段，放后面要点进详情才看得见。
        "title": _line_speed_badge(og, line, index) + f"{source}｜{title}",
        "can_play": 1,
        "play_item_guid": item_guid,
        "parent_guid": folder_guid,
        "parent_title": title,
        "ancestor_guid": folder_guid,
        "ancestor_name": title,
        "ancestor_category": row.get("type"),
        "local_number_of_episodes": 0,
        "local_number_of_seasons": 0,
        "overview": f"来源：{source}\n点击按该线路直接播放，不自动竞速。\n\n"
                    + (brief.get("overview") or ""),
        # TV/盒子/iOS 列表模型必填（见 inject.search_item 注释）：缺 video_guid/
        # poster/path/runtime 等会整库“加载失败”或卡片不渲染。detail_item 不含这些
        # 列表字段，这里按 search_item 的合规形状补齐，保证二级线路墙在各端可渲染。
        "video_guid": ep_video_guid(episode_guid(og, "", index), line),
        # App（Flutter 严格模型）起播身份读 item.media_guid；若缺省(None)会回退
        # 历史续播的 CMS 通用 mg，导致点指定线路卡却播竞速线。必须与 video_guid
        # 同一 eg/line 补齐 line-locked media_guid，使 item→stream→media/range
        # 全程锁定本线路（小雅/网盘/CMS 固定线均适用），不自动竞速。
        "media_guid": ep_media_guid(episode_guid(og, "", index), line),
        "poster": row.get("posters") or inj._poster(inj._f(brief, "poster")),
        "path": "",
        "lan": "zh-CN",
        "runtime": 0,
        "single_child_guid": "",
        "file_name": "",
        "ts": 0,
        "watched": 0,
        "episode_number": row.get("episode_number") or 0,
    })
    _register_line_media(row.get("media_guid", ""), og, line, index)
    return _apply_marks(row)


def _vod_pansou_card(brief: dict, index: int, parent: str) -> dict | None:
    """二级线路墙网盘高清卡的 lite 安全兜底：公开构建恒无网盘线，返回 None。

    完整版的真实实现（构造 PanSou 虚拟线路卡）在下方网盘私有特性段内覆盖。"""
    return None



def _t4_wall_probe_client():
    """T4 后台探测用的外网客户端（无请求上下文时也能取到）。"""
    cli = getattr(app.state, "ext", None)
    if cli is not None and not getattr(cli, "is_closed", False):
        return cli
    try:
        return self_client(None)
    except Exception:  # noqa: BLE001
        return None


async def _t4_wall_ensure_detail(client, guid: str):
    """用 T4 服务既有的单飞锁/locator 校验拉详情，不在这里重写一遍规则。"""
    if not _t4_sources():
        return None
    try:
        return await _get_t4_service().ensure_detail(client, guid)
    except t4.T4Error as exc:
        _log.info("t4 wall detail %s: %s", guid, exc)
        return None


def _t4_wall_card(brief: dict, info: dict, index: int, parent: str) -> dict | None:
    """T4 源手动卡：身份直指 T4 自己的集卡，播放走既有 T4 管线。

    卡片的 media_guid 用 T4 集的 ``ep_media_guid(eg, "")``：store 的 T4 索引已把
    它映射成 ``target(t4=True)``，play/play 因此零改动落到 ``_t4_play_response``；
    这里绝不能调 ``_register_line_media``（那会把它登记成 CMS 固定线，反而改道）。
    """
    og = str(info.get("guid") or "")
    tb = store.get_title_by_guid(og) or {}
    if not tb.get("lines"):
        return None
    cms = str(brief.get("guid") or parent)
    name = str(info.get("source_name") or info.get("source_id") or "T4")
    is_tv = inj.is_tv(tb) or inj.is_tv(brief)
    idx = 0
    eps = 0
    if is_tv:
        try:
            eps = len(store.tv_episode_guids(og, regular_only=True))
        except Exception:  # noqa: BLE001
            eps = 0
        if eps:
            idx = max(0, min(int(index or 0), eps - 1))
    eg = store.episode_guid_at(og, idx) or store.episode_guid_at(og, 0)
    if not eg:
        return None
    line = t4_wall.line_name(str(info.get("source_id") or ""), name)
    item_guid = _line_item_guid(cms, line, idx)
    folder_guid = _line_folder_guid(cms)
    page_title = str(brief.get("title") or tb.get("title") or "")
    row = inj.detail_item(tb)
    row.update({
        "guid": item_guid,
        "title": f"{name}｜{str(tb.get('title') or page_title)}",
        "can_play": 1,
        "play_item_guid": item_guid,
        "parent_guid": folder_guid,
        "parent_title": page_title,
        "ancestor_guid": folder_guid,
        "ancestor_name": page_title,
        "video_guid": ep_video_guid(eg, ""),
        "media_guid": ep_media_guid(eg, ""),
        "poster": row.get("posters") or inj._poster(inj._f(tb, "poster")),
        "path": "",
        "lan": "zh-CN",
        "runtime": 0,
        "single_child_guid": "",
        "file_name": "",
        "ts": 0,
        "watched": 0,
        "local_number_of_episodes": 0,
        "local_number_of_seasons": 0,
    })
    if is_tv:
        row.update({"type": "TV", "number_of_seasons": 1,
                    "number_of_episodes": max(1, eps),
                    "episode_number": (idx + 1) if eps else 0})
    else:
        row.update({"type": "Movie", "number_of_seasons": 0,
                    "number_of_episodes": 0, "episode_number": 0})
    row["ancestor_category"] = row.get("type")
    row["overview"] = (f"来源：{name}（T4 源）\n点击按该源直接播放，不自动竞速。"
                       "\n\n" + str(brief.get("overview") or ""))
    return _apply_marks(row)


# PanSou 虚拟手动线不在 store：其 media/video guid 是 ep_media_guid 哈希，既不带
# line-item 前缀、也无法被 store.resolve_media_guid 反查。若不登记反查映射，
# play/play、media/range、preset/main 拿到该 guid 会一律透传官方（invalid sign），
# 网盘「搜索→转存→原画」触发链整条不启动（表现为点网盘卡无任何反应）。
# 这里登记 guid→(og,index)，_fixed_media_target 据此还原网盘手动线目标。
# lite 构建 _pansou_available() 恒 False，登记为空操作，绝不出现网盘线。
_PANSOU_MEDIA_MAP: dict[str, tuple] = {}
# 映射必须持久化：重启后 titles.json 重建、净盘-only 片 brief 不在 store，
# 客户端缓存的网盘卡 mg 若无法反查身份，main/direct 会落通用占位/retry 环→无法播放。
_PANSOU_MEDIA_STATE = Path(
    os.environ.get("FNM_STATE_DIR")
    or (Path(__file__).resolve().parent.parent / "state")
) / "pansou_media.json"
_PANSOU_MEDIA_LOCK = threading.Lock()
_PANSOU_MEDIA_TIMER: threading.Timer | None = None


def _pansou_flush_media_map() -> None:
    global _PANSOU_MEDIA_TIMER
    with _PANSOU_MEDIA_LOCK:
        _PANSOU_MEDIA_TIMER = None
        try:
            _PANSOU_MEDIA_STATE.parent.mkdir(parents=True, exist_ok=True)
            tmp = _PANSOU_MEDIA_STATE.with_suffix(".tmp")
            tmp.write_text(json.dumps({"map": dict(_PANSOU_MEDIA_MAP)},
                                      ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, _PANSOU_MEDIA_STATE)
        except Exception:  # noqa: BLE001  落盘失败不影响本次播放
            pass


def _pansou_schedule_media_save() -> None:
    global _PANSOU_MEDIA_TIMER
    with _PANSOU_MEDIA_LOCK:
        if _PANSOU_MEDIA_TIMER is not None:
            return
        _PANSOU_MEDIA_TIMER = threading.Timer(2.0, _pansou_flush_media_map)
        _PANSOU_MEDIA_TIMER.daemon = True
        _PANSOU_MEDIA_TIMER.start()


def _pansou_load_media_map() -> None:
    try:
        j = json.loads(_PANSOU_MEDIA_STATE.read_text(encoding="utf-8"))
        rows = []
        for mg, ref in (j.get("map") or {}).items():
            if isinstance(ref, (list, tuple)) and len(ref) == 2:
                rows.append((str(mg), (str(ref[0]), int(ref[1]))))
        with _PANSOU_MEDIA_LOCK:
            _PANSOU_MEDIA_MAP.update(rows)
    except Exception:  # noqa: BLE001  无文件/损坏=空映射，首次渲染会重新登记
        pass


_pansou_load_media_map()


def _pansou_register_media(og: str, index: int = 0) -> None:
    try:
        if not og or not _pansou_available():
            return
        idx = int(index or 0)
        eg = episode_guid(og, "", idx)
        ref = (og, idx)
        mg_key = ep_media_guid(eg, PANSOU_LINE)
        vg_key = ep_video_guid(eg, PANSOU_LINE)
        with _PANSOU_MEDIA_LOCK:
            is_new = (_PANSOU_MEDIA_MAP.get(mg_key) != ref
                      or _PANSOU_MEDIA_MAP.get(vg_key) != ref)
            _PANSOU_MEDIA_MAP[mg_key] = ref
            _PANSOU_MEDIA_MAP[vg_key] = ref
        if is_new:
            _pansou_schedule_media_save()
    except Exception:  # noqa: BLE001  登记失败不得影响卡片/播放信息返回
        pass


def _history_og_by_media(mg: str) -> str:
    """Recover an exact media identity from the current user's history."""
    if not mg:
        return ""
    for rec in history.all():
        if mg in (rec.get("media_guid"), rec.get("video_guid")):
            snap = rec.get("snapshot")
            if isinstance(snap, dict) and snap.get("guid"):
                return str(snap["guid"])
    return ""


# catalog 恢复的旧固定卡：播放清单/分片用旧线路 media guid，store 已无该线路
# 条目，短时间内按下发的 media guid 反查同一 target（进程内、上限 512）。
_CATALOG_MEDIA_TARGETS: dict[str, dict] = {}


def _catalog_fixed_target(og: str, line: str, index: int) -> dict | None:
    """线路墙缓存里的原始线路名（如 jjm3u8）在 store 重建后可能只剩
    另一来源的绑定；用同一部片的 catalog brief 恢复该线路卡的真实目标。

    这保留了用户点选的线路身份，不改成默认线，也不参与竞速。
    """
    try:
        brief = catalog.find_brief_by_guid(og) or {}
    except Exception:  # noqa: BLE001
        return None
    eps = (brief.get("lines") or {}).get(line)
    if not isinstance(eps, list) or not (0 <= int(index) < len(eps)):
        return None
    e = eps[int(index)] or {}
    url = str(e.get("url") or "")
    if not url:
        return None
    _m3u8 = bool(e.get("m3u8")) or bool(
        re.search(r"\.m3u8(\?|$)", url, re.I))
    target = {
        "online_guid": og, "line": line, "index": int(index),
        "url": url, "headers": dict(e.get("headers") or {}),
        "m3u8": _m3u8, "direct": bool(e.get("direct")),
        "resolve": bool(e.get("resolve")), "redirect": bool(e.get("redirect")),
        "xsrc": bool(e.get("xsrc")), "catvod": False, "drpy": False,
        "guard": False, "t4": False, "pyspider": False,
        "play_from": str(e.get("play_from") or ""),
        "title": str(brief.get("title") or ""),
        "type_name": str(brief.get("type_name") or ""),
        "_fixed_line": True, "_catalog_recovered": True,
    }
    try:
        _eg = episode_guid(og, "", int(index))
        for _key in (ep_media_guid(_eg, line), ep_video_guid(_eg, line)):
            _CATALOG_MEDIA_TARGETS[_key] = dict(target)
        while len(_CATALOG_MEDIA_TARGETS) > 512:
            _CATALOG_MEDIA_TARGETS.pop(next(iter(_CATALOG_MEDIA_TARGETS)))
    except Exception:  # noqa: BLE001
        pass
    return target


# 线路墙卡片在渲染时登记 (media_guid → og/line/index)：客户端点击卡片只带
# media_guid 调 play/play，store 重启后该片未绑定时无法反查线路身份，会误判
# 410 line_not_ready（客户端显示“没有访问权限”）。此表让固定线身份随卡片恢复。
_LINE_MEDIA_MAP: dict[str, tuple] = {}
# 烧录线的清单由本进程提供，客户端播放时按 (series_key, index) 取回自调用基址：
# 播放解析是同步函数，不能 await 回环桥，所以在渲染线路墙（异步）时登记。
_BURN_URL: dict[tuple[str, int], str] = {}


def _burn_media_url(skey: str, index: int) -> str:
    hit = _BURN_URL.get((skey, int(index)))
    if hit:
        return hit
    base = str(_SELF_BRIDGE.get("base") or "").rstrip("/") or SELF_BASE.rstrip("/")
    return base + dm_burn.playlist_rel(skey, int(index))


def _register_line_media(mg: str, og: str, line: str, index: int,
                         season: int = 1) -> None:
    if not mg or not og or not line:
        return
    if len(_LINE_MEDIA_MAP) > 4096:
        _LINE_MEDIA_MAP.clear()
    try:
        _LINE_MEDIA_MAP[str(mg)] = (str(og), str(line), int(index or 0),
                                    int(season or 1))
    except (TypeError, ValueError):
        return


def _register_wall_rows(rows) -> None:
    """线路墙行（含磁盘缓存回放）按行内 guid 登记固定线身份。

    缓存里存的是渲染好的卡片，重启后 map 为空；行 guid 自带 og/line/index，
    这里统一回填，客户端只带 media_guid 调 play/play 也能锁定原线路。
    """
    for _r in rows or []:
        if not isinstance(_r, dict):
            continue
        _mg = str(_r.get("media_guid") or "")
        _parts = _parse_line_item_parts(str(_r.get("guid") or ""))
        if not _mg or not _parts:
            continue
        _register_line_media(_mg, _parts[0], _parts[1], _parts[2],
                             _parts[3] if len(_parts) > 3 else 1)


def _line_media_ref(mg: str):
    return _LINE_MEDIA_MAP.get(str(mg or ""))



def _burn_fixed_target(og: str, line: str, index: int) -> dict | None:
    """烧录版固定线目标：只认磁盘上已完成的集，未完成按固定线失效处理。"""
    try:
        skey = dm_burn.key_of_line(line)
        meta = dm_burn.read_meta(skey, int(index))
    except Exception:  # noqa: BLE001
        return None
    if not meta or meta.get("state") != "done":
        return None
    try:
        brief = store.get_title_by_guid(og) or catalog.find_brief_by_guid(og) or {}
    except Exception:  # noqa: BLE001
        brief = {}
    is_tv = False
    try:
        is_tv = bool(inj.is_tv(brief))
    except Exception:  # noqa: BLE001
        is_tv = False
    return {"url": _burn_media_url(skey, int(index)), "line": line,
            "index": int(index),
            "season": int(meta.get("season") or 0) or 1,
            "kind": "episode" if is_tv else "title",
            "ep_guid": episode_guid(og, "", int(index)) if is_tv else "",
            "online_guid": og,
            "title": brief.get("title", "") or meta.get("title", ""),
            "m3u8": True, "resolve": False, "_fixed_line": True,
            "_burn_manual": True, "headers": {}}


def _fixed_media_target(mg: str, request: Request | None = None,
                        line: str | None = None,
                        index: int | None = None) -> dict | None:
    """恢复真实URL哈希/线路卡携带的固定线身份，绝不自动竞速。"""
    query_line = line or ""
    query_index = index
    if request is not None:
        query_line = query_line or request.query_params.get("line", "")
        if query_index is None and request.query_params.get("index") is not None:
            try:
                query_index = int(request.query_params.get("index"))
            except (TypeError, ValueError):
                query_index = None
    recovered = store.recover_fixed_line_target(mg, query_line or None, query_index)
    if recovered is not None:
        return recovered
    # 固定线卡片渲染时登记的 (og/line/index)：store 未绑定该片/该线路已被
    # 重建时仍按用户点选的那条线路恢复，绝不放回竞速或误判 410。
    _lref = _line_media_ref(mg)
    if _lref:
        _log_, _lline, _lidx, _lseason = _lref
        if query_index is not None:
            _lidx = int(query_index)
        if dm_burn.is_line(_lline):
            _burn_t = _burn_fixed_target(_log_, _lline, _lidx)
            if _burn_t:
                return _burn_t
        _lt = None
        try:
            _lt = store.resolve_episode(_log_, _lline, _lidx)
        except Exception:  # noqa: BLE001
            _lt = None
        if not _lt or _lt.get("line") != _lline:
            _lt = _catalog_fixed_target(_log_, _lline, _lidx)
        if _lt and _lt.get("line") == _lline:
            return dict(_lt, _fixed_line=True)
    parts = _parse_line_item_parts(mg)
    parsed = parts[:3] if parts else None
    fixed_season = parts[3] if parts else 1
    if not parsed:
        season_parsed = _parse_line_season_guid(mg)
        if season_parsed:
            og, line, fixed_season = season_parsed
            parsed = (og, line, 0)
    if not parsed:
        # 网盘/小雅虚拟线的 media/video guid 是哈希：用登记的反查映射还原。
        ref = _PANSOU_MEDIA_MAP.get(mg)
        if ref:
            parsed = (ref[0], PANSOU_LINE, ref[1])
        else:
            ref = _XIAOYA_MEDIA_MAP.get(mg)
            if ref:
                parsed = (ref[0], XIAOYA_LINE, ref[1])
                fixed_season = int(ref[2]) if len(ref) > 2 else 1
            elif _is_xiaoya_line_name(query_line):
                # 冷启动/映射未回填：通用 media_guid 显式带小雅线时，按 store 反解
                # 影片身份现场恢复小雅目标，绝不 return None 让 _fixed_line_rejected
                # 判 410（用户点的小雅卡明明有持久化绑定）。title 级用
                # online_guid_by_media，episode 级用 resolve_media_guid 取 og+index。
                _rog = store.online_guid_by_media(mg)
                _ridx = query_index
                if not _rog:
                    _rt = store.resolve_media_guid(mg)
                    if _rt:
                        _rog = _rt.get("online_guid")
                        if _ridx is None:
                            _ridx = _rt.get("index")
                _rog = _rog or _history_og_by_media(mg)
                if _rog:
                    parsed = (_rog, XIAOYA_LINE, max(0, int(_ridx or 0)))
                else:
                    return None
            else:
                return None
    og, line, index = parsed
    if request is not None:
        try:
            index = int(request.query_params.get("index", index) or index)
        except (TypeError, ValueError):
            pass
        if _is_xiaoya_line_name(line):
            try:
                fixed_season = max(1, int(request.query_params.get(
                    "season", fixed_season) or fixed_season))
            except (TypeError, ValueError):
                pass
    brief = store.get_title_by_guid(og) or catalog.find_brief_by_guid(og)
    if not brief:
        # 小雅 media map 是独立的持久化身份；store 短暂未回填时仍允许
        # media/range/direct 取流，其它线路保持原有 store miss 行为。
        if not _is_xiaoya_line_name(line):
            return None
        brief = {"guid": og, "title": "", "type_name": "电影"}
    # 弹幕烧录版是独立的手动线：清单由本进程生成，不解析任何资源站，
    # 也不参与竞速；只认已生成完的集，未生成完按固定线失效处理。
    if dm_burn.is_line(line):
        return _burn_fixed_target(og, line, index)
    # PanSou/小雅是虚拟手动线（不在 store），构造专用 target，不解析、不测速。
    if _is_pansou_line_name(line):
        target = _pansou_manual_target(index)
    elif _is_xiaoya_line_name(line):
        if not _xiaoya_available():
            return None
        target = _xiaoya_manual_target(og, index, fixed_season)
    else:
        target = store.resolve_episode(og, line, index)
        # 普通 store 对非法 line 有默认线兼容；固定线路入口必须禁止该回落。
        # 线路墙旧卡片的原始线路名（store 已换绑到另一来源）用 catalog brief
        # 恢复同一线路，避免点开就 410；恢复失败仍按固定线失效处理。
        if not target or target.get("line") != line:
            target = _catalog_fixed_target(og, line, index)
        if not target or target.get("line") != line:
            return None
    is_tv = inj.is_tv(brief)
    base_eg = (_xiaoya_episode_guid(og, index, fixed_season)
               if is_tv and _is_xiaoya_line_name(line)
               else episode_guid(og, "", index) if is_tv else "")
    return dict(target, online_guid=og, title=brief.get("title", ""),
                ep_guid=target.get("ep_guid") or base_eg,
                kind=target.get("kind") or ("episode" if is_tv else "title"),
                _fixed_line=True)


def _fixed_line_rejected(mg: str, request: Request, target: dict | None,
                         line: str | None = None,
                         index: int | None = None) -> bool:
    """显式固定线/集号失效时给明确错误，不能借普通默认线冒充成功。"""
    wanted_line = line or request.query_params.get("line", "")
    raw_index = index if index is not None else request.query_params.get("index")
    auto = request.query_params.get("auto") == "1"
    if target is not None:
        if wanted_line and not auto and target.get("line") != wanted_line:
            return True
        if raw_index is not None and (wanted_line or target.get("_fixed_line")):
            try:
                return int(target.get("index", 0) or 0) != int(raw_index)
            except (TypeError, ValueError):
                return True
        return False
    if _is_xiaoya_line_name(wanted_line) and not auto:
        return True
    if _parse_line_item_parts(mg) or _parse_line_season_guid(mg):
        return True
    if wanted_line or raw_index is not None:
        return bool(store.recover_fixed_line_target(mg)
                    or store.online_guid_by_media(mg))
    return False


def _fixed_line_error_response(line: str = "") -> JSONResponse:
    # 小雅线走到这里＝所有身份重建路都断（title 被榜单淘汰、历史里也没有这条），
    # 给确定原因而不是笼统 410：客户端能显示"小雅无此片"，不是静默干等。
    if _is_xiaoya_line_name(str(line or "")):
        return JSONResponse({
            "code": -1, "reason": "not_found",
            "msg": "小雅无此片或缺少该分集，请换线路或重新打开线路列表",
            "data": {"reason": "not_found"},
        }, status_code=404)
    return JSONResponse({
        "code": -1, "msg": "固定线路已失效或缺少该分集，请重新打开线路列表", "data": None,
    }, status_code=410)


def _vod_folder_detail_data(guid: str) -> dict | None:
    """构造二级线路文件夹的 Directory 详情对象（不含响应包装）。"""
    og = _parse_line_folder_guid(guid)
    if not og:
        return None
    brief = store.get_title_by_guid(og)
    if not brief:
        # 重启后 titles.json 重建可能不含净盘-only 片：folders/catalog 快照兜底，
        # 否则目录详情透传官方 invalid sign，整条网盘/小雅链入口即死。
        brief = _play_brief(og) or None
    if brief:
        row = inj.detail_item(brief)
    else:
        item = chart_cache.get_guid(og)
        if not item:
            return None
        row = chart_card(item)
    row["guid"] = _line_folder_guid(og)
    row = _vod_directory_card(row)
    # chart_card 的 genres 是豆瓣文字标签（如“律政/连续上榜”），而原生详情与
    # play/info 的 genres 契约是数字类型 ID 列表。冷片首次进入若原样下发，严格
    # 客户端会在绑定完成前就解析失败；绑定后 detail_item 又变回 []，形成“首次
    # 失败、刷新就好”的假象。folder 目录没有官方类型 ID，统一使用合法空列表。
    row["genres"] = [g for g in (row.get("genres") or [])
                     if isinstance(g, int) and not isinstance(g, bool)]
    # Directory 卡同样走列表模型，缺 video_guid/poster/path 等会导致 TV/盒子整库
    # “加载失败”、iOS 不渲染（见 inject.search_item 注释）。detail_item/chart_card
    # 不含这些列表字段，这里按 search_item 合规形状补齐。
    _poster_fallback = row.get("posters") or (
        inj._poster(inj._f(brief, "poster")) if brief else "")
    row.setdefault("video_guid", video_guid(og))
    row.setdefault("poster", _poster_fallback)
    row.setdefault("path", "")
    row.setdefault("lan", "zh-CN")
    row.setdefault("runtime", 0)
    row.setdefault("single_child_guid", "")
    row.setdefault("file_name", "")
    row.setdefault("ts", 0)
    row.setdefault("watched", 0)
    return row


def _vod_folder_detail(guid: str, client) -> JSONResponse | None:
    """仅专用文件夹 guid 返回目录；原影片详情与播放身份保持不变。"""
    row = _vod_folder_detail_data(guid)
    if row is None:
        return None
    # TV 端详情页「播放」按钮以目录卡本身作为播放身份。目录卡默认
    # can_play=0 且 play_item_guid 为空，strict 客户端取不到可播身份，会在
    # play/info + stream/list 均成功之后回查本详情，判定不可播并提示
    # 「视频文件不存在/已被移动」，全程不发起 play/play。
    # 这里只对 TV 端把播放身份指向该片续播集；手机端与网页端仍拿到原来的
    # 目录卡，浏览与选线行为不变。
    if getattr(client, "is_tv", False):
        og = _parse_line_folder_guid(guid)
        brief = (store.get_title_by_guid(og) if og else None) \
            or (_play_brief(og) if og else None)
        if brief and inj.is_tv(brief):
            try:
                ep_guid = episode_guid(og, "", _vod_resume_index(brief))
            except Exception:
                ep_guid = ""
            if ep_guid:
                row = dict(row)
                row["play_item_guid"] = ep_guid
                row["can_play"] = 1
    return JSONResponse({"code": 0, "msg": "", "data":
                         clientmod.normalize_detail(row, client)})


def _vod_folder_play_info(guid: str, client) -> JSONResponse | None:
    """二级线路文件夹的原生 play/info。

    play/info 与 item 详情不是同一模型：前者必须携带 playback 外层字段和嵌套
    item，直接返回 Directory 详情会让客户端在进入线路列表前解析失败。
    """
    og = _parse_line_folder_guid(guid)
    row = _vod_folder_detail_data(guid)
    if not og or row is None:
        return None
    # TV 端兜底：部分严格客户端在目录卡上仍用目录 guid 请求 play/info，
    # 拿到 type=Directory 会判定不可播。这类客户端统一折算成该片续播集的
    # 原生 play/info，后续 stream/list、play/play 全部走集 guid 的既有链路；
    # 手机端与网页端保持原有 Directory 返回不变。
    if getattr(client, "is_tv", False):
        brief = store.get_title_by_guid(og) or _play_brief(og) or {}
        if inj.is_tv(brief):
            ep_guid = ""
            try:
                ep_guid = episode_guid(og, "", _vod_resume_index(brief))
            except Exception:
                ep_guid = ""
            ep = store.get_episode(ep_guid) if ep_guid else None
            if ep is not None:
                ep_info = inj.episode_play_info(ep)
                rec = history.get(ep_guid)
                if rec:
                    ep_info["ts"] = rec.get("ts", 0)
                _ensure_resume_duration(ep_info)
                return JSONResponse({"code": 0, "msg": "", "data":
                                     clientmod.normalize_detail(ep_info, client)})
    info = {
        "grand_guid": "",
        "guid": guid,
        "parent_guid": "",
        "play_config": None,
        "ts": 0,
        "type": "Directory",
        "video_guid": row.get("video_guid") or video_guid(og),
        "audio_guid": "",
        "subtitle_guid": "",
        "media_guid": media_guid(og),
        "item": row,
        "direct_link_audio_index": -1,
    }
    return JSONResponse({"code": 0, "msg": "", "data":
                         clientmod.normalize_detail(info, client)})


def _vod_line_episode_detail(guid: str, client) -> JSONResponse | None:
    """固定线路集卡详情（#140）。

    线路墙的「来源卡」与季页的「集卡」是两种资源：前者必须 TV/Movie（客户端按
    影片模型渲染选集入口），后者必须 Episode（Web 集页用 item.type 校验路由
    类型，不匹配就 replace('/') 回首页）。episode_list 给集卡打上 "|ep" 标记，
    这里据此返回原生 Episode 形状，播放身份仍按前三段解析，不影响固定线路播放。
    """
    parts = _parse_line_item_parts(guid)
    if not parts or not _line_item_is_episode(guid):
        return None
    og, line, index, season_no = parts
    season_number = int(season_no or 1)
    brief = store.get_title_by_guid(og) or _play_brief(og)
    if not brief or not inj.is_tv(brief):
        return None
    rows = inj.episode_list(brief, season_number)
    picked = None
    for i, row in enumerate(rows):
        if row.pop("_fnm_ep_idx", i) == index:
            picked = row
            break
    if picked is None:
        return None
    base_eg = str(picked.get("guid") or "") or episode_guid(og, "", index)
    line_season = _line_season_guid(og, line, season_number)
    _poster = picked.get("poster") or inj._poster(inj._f(brief, "poster"))
    picked.update({
        "guid": guid,
        "type": "Episode",
        "parent_guid": line_season,
        "parent_title": inj.season_title(season_number),
        "tv_title": brief.get("title") or "",
        "season_number": season_number,
        "episode_number": picked.get("episode_number") or (index + 1),
        "number_of_seasons": 1,
        "number_of_episodes": max(_line_episode_count(og, line),
                                 int(picked.get("number_of_episodes") or 0)),
        "can_play": 1,
        "play_item_guid": guid,
        "play_error": "",
        "media_guid": ep_media_guid(base_eg, line),
        "video_guid": ep_video_guid(base_eg, line),
        "poster": _poster,
        "ancestor_guid": og,
        "ancestor_name": brief.get("title") or "",
        "ancestor_category": "TV",
    })
    if not picked.get("overview"):
        picked["overview"] = brief.get("overview") or ""
    return JSONResponse({"code": 0, "msg": "", "data":
                         clientmod.normalize_detail(picked, client)})


def _vod_line_detail(guid: str, client) -> JSONResponse | None:
    if _line_item_is_episode(guid):
        episode = _vod_line_episode_detail(guid, client)
        if episode is not None:
            return episode
    parsed = _parse_line_item_guid(guid)
    if not parsed:
        return None
    og, line, index = parsed
    brief = store.get_title_by_guid(og) or _play_brief(og)
    if not brief:
        return None
    if _is_pansou_line_name(line):
        row = _vod_pansou_card(brief, index, og)
        if row is None:
            return None
    else:
        source = _provider_display(line.split("::", 1)[0])
        row = _vod_line_card(brief, line, index, og)
    return JSONResponse({"code": 0, "msg": "", "data":
                         clientmod.normalize_detail(row, client)})


def _vod_line_season_detail(guid: str, client) -> JSONResponse | None:
    """固定线路季卡详情：返回带真实集数的 Season 节点（点击后由 episode/list 出集）。"""
    parsed = _parse_line_season_guid(guid)
    if not parsed:
        return None
    og, line, season_no = parsed
    brief = store.get_title_by_guid(og) or _play_brief(og)
    if not brief or not inj.is_tv(brief):
        return None
    rows = inj.season_list(brief)
    row = next((r for r in rows
                if int(r.get("season_number") or 1) == int(season_no or 1)), None)
    if row is None and rows:
        row = rows[0]
    if row is None:
        return None
    # 固定线路身份，保证后续 episode/list 沿同一线路取集
    row["guid"] = _line_season_guid(og, line, int(season_no or 1))
    row["parent_guid"] = _line_item_guid(og, line, 0)
    row["season_number"] = int(season_no or 1)
    # Web 端季卡必须可播放且带真实集数，否则不渲染选集入口（见 season_list_route）。
    if client.kind == clientmod.WEB:
        row["can_play"] = 1
        if not row.get("number_of_episodes"):
            row["number_of_episodes"] = _line_episode_count(og, line)
    return JSONResponse({"code": 0, "msg": "", "data":
                         clientmod.normalize_detail(row, client)})


# 二级目录按需 join 本片任务：快源先给首屏，前台 4 秒硬截止。
# 超时返回 LKG/空列表，后台同一 producer 继续补全；不再有 25/65 秒串行等待。
_FOLDER_BIND_WAIT = 1.6
_FOLDER_FULL_WAIT = 1.6
_FOLDER_FAST_SOFT = 1.2
_FOLDER_FAST_HARD = 1.6
_FOLDER_DETAIL_BIND_WAIT = 1.6
# 兼容旧调用签名；结果数量不会触发 producer 取消。
# 到点收口的"剩余预算"容差：小于此值视为预算已用完，不再 wait_for（防 2×预算）。
_FOLDER_REMAINING_EPS = 0.005
_FOLDER_EARLY_WAIT = 1.4
_FOLDER_EARLY_RESULTS = 3
# W2（beta.5）：冷开墙单次响应内分档。先给 2s 让"凑到 4 条"立即返回；
# 不足再宽限到 5s 硬上限，到点仍返回真实条数 + partial，绝不后台两段式。
_FOLDER_WALL_TIER1_WAIT = 2.0
_FOLDER_WALL_HARD_WAIT = 4.0
_FOLDER_WALL_FULL_LINES = 4
# 乙（DP/言 2026-11-28 10:50 定稿）：同代软超时计满 SOFT_MAX 次后，墙不再"举牌 + 白等"，
# 直接返回上一代快照 + partial=true。计数器键 (guid, source_hash)：换代自动从头计数、
# 绝无按 guid 全局累加（否则换源后永不吐 refreshing，用户看不到"还在加载"）。
# 与退避的关系：退避到期重开时计数不清零（否则每 6s 又举一次牌，等于没限流）；
# 只有真 final 提交（complete + 全源 settled + soft_marked=0）或换代才清零。
_FOLDER_WALL_SOFT_MAX = 3
# 停车冷却（言 10:57 定稿）：计满 3 次后本代不再自动聚合，但 10 分钟后放行一次
# 自动尝试（先 reset reason=park_ttl）。没有它，所有 real<4 的卡在源配置不变前
# 会永久停在旧数据——从"一直加载"变成"永远不更新"，是更坏的失败形状。
_FOLDER_WALL_SOFT_PARK_TTL = 600.0
_FOLDER_SOFT_PARK_TS: dict[tuple[str, str], float] = {}
_FOLDER_SOFT_COUNT: dict[tuple[str, str], int] = {}
# 幂等键表：(guid, source_hash, bind_gen) 已计过 ⇒ 本代只 +1 一次。
# `_wall_tiered_wait` 有路由与 `_job` 两个调用者，等的是同一代同一件事；
# 没有这道闸，同代双调用会把"3 次上限"变成 1.5 次（DP 11:44 定稿）。
# 无增长提前退出：只在进入时 real<4 启用；每 200ms 读一次真实线数，
# 到 2.0s 相对进入时零增长即返回（有增长就继续等到硬顶）。
_FOLDER_WALL_POLL = 0.2
# 已有真线且在途刷新已跑过此时长：直接秒回 LKG + partial，避免同一代每次重开
# 都重新等满分档预算（2026-12-06 生产 9400bc 实测：3s 前已有 2 条仍等满 4s）。
_FOLDER_WALL_QUICK_AGE = 0.9
# 重聚合冷却：`_FOLDER_FORCE_TS[parent] = (source_hash, mono, ttl)`。
# 成功 6s、零行 20s；source_hash 一变立即放行（换源不用等 TTL）。
_FOLDER_WALL_FORCE_TTL_OK = 6.0
_FOLDER_WALL_FORCE_TTL_ZERO = 20.0
_FOLDER_FORCE_TS: dict[str, tuple] = {}
# 轮数上限 = 冻钟（或聚合永不返回）时的唯一退出路径。取 64 的依据：
# 正常钟在 1.4s 窗口内实测让出 R=37 轮后到点退出；cap 必须显著大于 R，
# 否则机器更快/负载更轻时 cap 会先于 deadline 触发，把「到点提交」变成
# 「撞顶提交」（本轮修过的片名快照缺口就在那条路径上）。64 ≈ 1.73×R，
# 满足 R/cap=0.578 ≤ 0.7；冻钟退出按 ~80ms/轮实测约 5.1s，仍在 8s 内。
# 它不承诺防"全局冻结 stdlib 时钟"——那会让 asyncio 定时器一起停摆，产品侧不做忙等。
# 算术口径：64 × 0.05s = 3.2s > 1.4s 窗口（即 cap 只可能在窗口外触发）。
# 改 `_FOLDER_EARLY_WAIT` 必须同步复测 R 并重算本值。
_FOLDER_EARLY_MAX_ROUNDS = 64
# 前 SPIN 轮用零延迟让出（不消耗真实预算）：同步/立即完成的聚合（单测 stub、
# 缓存命中）一两个事件循环轮次就 done，不该被 50ms 定时器拖住；之后才降到
# 50ms 节奏，正常时钟下 1.4s 窗口内仍是 28 轮量级，不影响早返回触发点。
_FOLDER_EARLY_SPIN = 8
# 有内容即返回只能有一处提交：`_FOLDER_EARLY_SRC[(guid, source_hash, bind_gen)]`
# -> {"early_ms": int, "gen": bind_gen}。一名一值：日志 `early_ms=` 与响应头
# `X-Fnmedia-Folder-Early-Ms` 都从这一个值取，不另设同义字段。
# 键里必须带 bind_gen：只用 (guid, source_hash) 会跨次冷开永久命中，导致第二次
# 冷开第一轮就 break，把"驱逐"这条判据变成测缓存。
_FOLDER_EARLY_SRC_MAX = 64


class _BoundedEarlyTable(dict):
    """有界标记表：写入即按插入序淘汰最旧键，且绝不淘汰刚写入的那一个。

    产品侧只在兜底任务里写；测试会直接 `table[k] = v` 压到上限来验证有界，
    所以上限必须在 `__setitem__` 里生效，而不是依赖调用点手写 while pop。
    """

    def __init__(self, limit=None):  # noqa: D107 - 见类文档
        super().__init__()
        self._limit = int(_FOLDER_EARLY_SRC_MAX if limit is None else limit)

    def __setitem__(self, key, value):  # noqa: D105 - 见类文档
        super().__setitem__(key, value)
        while len(self) > self._limit:
            oldest = next(iter(self))
            if oldest == key:
                break
            super().__delitem__(oldest)


_FOLDER_EARLY_SRC: "_BoundedEarlyTable" = _BoundedEarlyTable()
# 每次"绑定"（含强制刷新）自增，用来把标记表按代切片。
# 这是**单调计数表**，不是待办标记：真机每次冷开都会留一条，所以必须自己
# 有界（插入序淘汰最旧卡），否则随冷开过的卡片数无限增长。刻意不做 pop：
# 计数一旦回退到旧值，就可能与上一代 `(guid, source_hash, bind_gen)` 键撞车，
# 把"新一代还没提交"误判成"已提交"，直接丢掉早返回。
_FOLDER_BIND_GEN_MAX = 256
_FOLDER_BIND_GEN: "_BoundedEarlyTable" = _BoundedEarlyTable(_FOLDER_BIND_GEN_MAX)


def _folder_response_headers(guid: str, total: int) -> dict[str, str]:
    """Tell non-auto-refresh clients whether this is a partial cold wall.

    Empty is a valid terminal generation too; only the source epoch, not the
    number of cards, distinguishes a complete wall from one still refreshing.
    """
    if guid in _FOLDER_FULL_DONE \
            and _FOLDER_SOURCE_SEEN.get(guid) == _FOLDER_SOURCE_HASH:
        return {}
    # 乙：本代软超时次数用尽 ⇒ 不再举 refreshing 牌子（墙停在 LKG + partial=true）。
    # 上限只管"嘴"：真 final 到达时 FULL_DONE 仍会置位、头自然消失。
    if _wall_soft_used(guid) >= int(_FOLDER_WALL_SOFT_MAX):
        return {}
    if (str(guid), str(_FOLDER_SOURCE_HASH)) in _FOLDER_NO_MATCH:
        # 本代已确认"搜回来没有一条匹配"：空墙是终态事实，不是还在跑。
        # 仍带 Retry-After，让客户端按退避重进（重进会重新聚合一次）。
        return {"X-Fnmedia-Folder-State": "no_match", "Retry-After": "30",
                "Cache-Control": "no-store"}
    retry_after = 1
    retry_at, _delay = _FOLDER_DEGRADED_RETRY.get(
        (guid, _FOLDER_SOURCE_HASH), (0.0, 0.0))
    if retry_at > _clock.monotonic():
        retry_after = max(1, math.ceil(retry_at - _clock.monotonic()))
    return {"X-Fnmedia-Folder-State": "refreshing",
            "Retry-After": str(retry_after), "Cache-Control": "no-store"}


def _wall_soft_key(guid: str) -> tuple[str, str]:
    return (str(guid), str(_FOLDER_SOURCE_HASH))


def _wall_soft_used(guid: str) -> int:
    """本代（guid + source_hash）已用掉的软超时次数。"""
    try:
        return int(_FOLDER_SOFT_COUNT.get(_wall_soft_key(guid), 0))
    except Exception:
        return 0


def _wall_soft_bump(guid: str, gen: int | None = None) -> int:
    """本代"未达 final 的刷新尝试" +1。

    不按代去重（gen 参数仅为兼容保留）：route 在一次请求里只调一次
    `_wall_tiered_wait`、只有一个出口，"一次请求一格"是结构性质；用
    `(guid, hash, gen)` 去重反而会吞掉"同一代里用户又打开两次"。
    """
    key = _wall_soft_key(guid)
    used = int(_FOLDER_SOFT_COUNT.get(key, 0)) + 1
    _FOLDER_SOFT_COUNT[key] = used
    return used


def _wall_soft_reset(guid: str, reason: str = "epoch") -> None:
    used = _wall_soft_used(guid)
    _FOLDER_SOFT_COUNT.pop(_wall_soft_key(guid), None)
    _log.info("wall_soft_reset reason=%s used=%s\u21920 guid=%s hash=%s "
              "caller=route gen=%s",
              str(reason), used, str(guid)[:16],
              str(_FOLDER_SOURCE_HASH or "")[:8],
              int(_FOLDER_BIND_GEN.get(guid, 0)))


def _wall_cooldown_ok(parent: str, source_hash: str) -> bool:
    """重聚合冷却：同代同片在 TTL 内不重复聚合；换源或过期立即放行。"""
    rec = _FOLDER_FORCE_TS.get(parent)
    if not rec:
        return True
    try:
        _sh, _mono, _ttl = rec
    except (TypeError, ValueError):
        return True
    if str(_sh) != str(source_hash):
        return True
    return (_clock.monotonic() - float(_mono)) >= float(_ttl)


def _wall_cooldown_left(parent: str) -> int:
    """冷却剩余毫秒（只进日志）。"""
    rec = _FOLDER_FORCE_TS.get(parent)
    if not rec:
        return 0
    try:
        _sh, _mono, _ttl = rec
    except (TypeError, ValueError):
        return 0
    return max(0, int((float(_ttl) - (_clock.monotonic() - float(_mono))) * 1000))


async def _wall_tiered_wait(refresh, t0: float, read_count, entered: int | None = None,
                            parent: str = "", gen: int | None = None,
                            caller: str = "route",
                            count: bool = True,
                            elapsed: float = 0.0,
                            growth_floor: int | None = None) -> tuple[bool, str]:
    """W2：单次响应内分档等待绑定，返回"仍有源在跑"（partial 判据）。

    全局预算（L23）：`elapsed` 为本墙请求此前已耗时间（如 ensure_folder_bound
    的 join）。分档/硬顶按"4 秒总预算"从请求起点记账，避免 ensure 与分档串行
    双花（最坏 4+4=8s）；档1/档2/提前退/软计数语义不变。

    档 1：最多 2s；期间凑满 `_FOLDER_WALL_FULL_LINES` 条立即返回（一次出多条）。
    档 2：不足则同一请求内宽限到 4s 硬顶；到点无论几条都返回，绝不另起后台两段式。
    共享 future 用 shield 等，超时不取消 producer（后台继续补全是既有契约）。

    首行提速：`growth_floor` 非空时，轮询中一旦真实线数比进入时增长且达到该
    下限，立即返回（partial=True，不计软超时）。冷开 0→1/2 条不必再白等
    2–4s，后台 producer 继续补全，下一次轮询自然拿到更多线路。

    乙（DP 11:55 定稿）：**所有 return 走同一个 `_exit`**——每次进入分档等待，
    只要结束时分档真线仍 <4 就 +1（`done`/`no_growth`/`hard_cap` 都算、`soft_timeout`
    另有自己的出口但共用幂等键），同代 `(guid, source_hash, bind_gen)` 只 +1 一次。
    """
    if refresh is None:
        return False, "done"
    _entered_n = int(entered or 0)
    _tier1 = min(float(_FOLDER_WALL_TIER1_WAIT), float(_FOLDER_WALL_HARD_WAIT))
    _hard = float(_FOLDER_WALL_HARD_WAIT)
    _poll = float(_FOLDER_WALL_POLL) if int(entered) < int(_FOLDER_WALL_FULL_LINES) else 0.0
    # 时间只按"实际等掉的切片"累计，不读 monotonic：FakeClock 夹具每次读数前进
    # 0.5s，按读数算预算会在几轮轮询内把 4s 假耗尽，producer 还没跑完就返回 0 条
    # （收敛用例 6 轮全 refreshing）。切片求和与真实睡眠一一对应，两种时钟下同义。
    # L23：请求起点已耗时间（ensure join 等）计入总预算，档1/档2 只花剩余份额。
    _spent = max(0.0, min(float(elapsed), float(_hard)))

    # 计数只在 `_exit` 一处（QA 11:02 根因 / 言 11:03 定案）：入口再 bump 一次
    # 会让同一请求 +2（入口 gen 与退出 gen 不等时幂等表挡不住），"连续 3 次"
    # 实际只等于 1.5 次。入口只读，不写。
    _used_before = _wall_soft_used(parent)
    _used_at_entry = _used_before

    _hash8 = str(_FOLDER_SOURCE_HASH or "")[:8]

    def _exit(pending: bool, reason: str) -> tuple[bool, str]:
        real_now = int(read_count())
        used_after = int(_wall_soft_used(parent))
        # grew 是"已拿到新增真线，主动先给"，不应消耗本代 3 次软超时预算；
        # 否则连续两次首行提前返回就会把墙停车，反而看不到后续补全。
        if count and reason != "grew" and real_now < int(_FOLDER_WALL_FULL_LINES):
            # 不传 gen：route 在一次请求里只有一个出口，"一次请求一格"由结构保证。
            # 用 `(guid, hash, gen)` 去重会把"同一代里用户再打开两次"吞掉
            # （used 永远停在 1、budget_exhausted 永不触发）。
            used_after = int(_wall_soft_bump(parent))
        # 日志无条件打：`caller=job` 那行是"后台确实进了等待且没计数"的唯一正面
        # 证据；只在 count=True 时打，会让那一格只能靠"没有 bump"侧面推断。
        if count:
            _log.info("wall_wait_exit=%s at_ms=%s guid=%s real=%s entered=%s "
                      "soft_used=%s\u2192%s hash=%s caller=%s bind_gen=%s count=1",
                      reason, int(_spent * 1000), parent, real_now, int(entered),
                      _used_before, used_after, _hash8, caller,
                      int(_FOLDER_BIND_GEN.get(parent, 0)))
        else:
            _log.info("wall_wait_exit=%s at_ms=%s guid=%s real=%s entered=%s "
                      "soft_used_unchanged=%s hash=%s caller=%s bind_gen=%s count=0",
                      reason, int(_spent * 1000), parent, real_now, int(entered),
                      used_after, _hash8, caller,
                      int(_FOLDER_BIND_GEN.get(parent, 0)))
        return pending, reason

    while not refresh.done() and _spent < _tier1 - _FOLDER_REMAINING_EPS:
        left = _tier1 - _spent
        _slice = min(_poll, left) if _poll > 0 else left
        try:
            await asyncio.wait_for(asyncio.shield(refresh), timeout=_slice)
        except asyncio.TimeoutError:
            # 切片超时 = 只是"这一小段没等到"，必须照常读一次真实线数：
            # 直接 continue 会让"4 条已经凑满"也白等到 2s 档末（V2' 首响变慢）。
            pass
        except Exception:  # noqa: BLE001
            break
        _spent += _slice
        _cnt = int(read_count())
        if _cnt >= int(_FOLDER_WALL_FULL_LINES):
            break
        if (growth_floor is not None and _cnt >= int(growth_floor)
                and _cnt > _entered_n):
            return _exit(True, "grew")
    _reason = "done"
    if not refresh.done() and int(read_count()) < int(_FOLDER_WALL_FULL_LINES):
        hard_left = _hard - _spent
        if hard_left > _FOLDER_REMAINING_EPS and _poll <= 0:
            try:
                await asyncio.wait_for(asyncio.shield(refresh), timeout=hard_left)
            except asyncio.TimeoutError:
                _reason = "hard_cap"
                _log.warning("folder wall hard cap reached guid=%s lines=%s hard_ms=%s",
                             parent, int(read_count()), int(_hard * 1000))
            except Exception:  # noqa: BLE001
                pass
        elif hard_left > _FOLDER_REMAINING_EPS:
            # 硬顶段也按 200ms 轮询：生产常见的"2 条在 3s 才到"若只等 refresh
            # future，会拖到 producer 4s 收口；轮询后新增即走。
            while not refresh.done() and _spent < _hard - _FOLDER_REMAINING_EPS:
                _slice = min(_poll, _hard - _spent)
                try:
                    await asyncio.wait_for(asyncio.shield(refresh), timeout=_slice)
                except asyncio.TimeoutError:
                    pass
                except Exception:  # noqa: BLE001
                    break
                _spent += _slice
                _cnt = int(read_count())
                if (growth_floor is not None and _cnt >= int(growth_floor)
                        and _cnt > _entered_n):
                    return _exit(True, "grew")
                if _cnt >= int(_FOLDER_WALL_FULL_LINES):
                    break
            if (not refresh.done()
                    and int(read_count()) < int(_FOLDER_WALL_FULL_LINES)
                    and _spent >= _hard - _FOLDER_REMAINING_EPS):
                _reason = "hard_cap"
                _log.warning("folder wall hard cap reached guid=%s lines=%s hard_ms=%s",
                             parent, int(read_count()), int(_hard * 1000))
    return _exit(bool(not refresh.done()), _reason)


async def _vod_line_folder(parent: str, body: dict, client, request=None) -> JSONResponse:
    """二级线路海报墙：整片/整剧按线路直接播放，不展示每集。

    文件夹打开必须快速返回：已有绑定立即出线路；未绑定只给极短等待，后台单飞继续
    绑定，下一次轮询/重进即可显示完整线路，避免二级菜单卡 8 秒。
    """
    # 只用 monotonic：测试用 SimpleNamespace 替身冻结 app.time，未提供 perf_counter。
    _wall_t0 = _clock.monotonic()
    _wall_stopped = False  # 乙：本代软超时计满，墙停在 LKG（不再等、不再举牌）
    # 手动刷新只 bypass 缓存并 join/启动新代；保留 LKG，失败时不得清空可用线路。
    _force = str(body.get("refresh") or body.get("force") or "") in ("1", "true", "yes")
    # 用户下拉/客户端自动刷新也会带 refresh=1：旧实现直接跳过缓存、等满整轮全源
    # 聚合（生产近 6h 的 path=full 均值 3438ms，多半就是这一下）。有新鲜快照时
    # 先出快照 + 后台真刷新，让「刷新」变成「立刻看到墙、几秒后自己变新」。
    # 同片 20s 内只快出一次：紧接着的补拉请求会走正常等待并 join 在途任务，
    # 这样既不会把旧墙钉死，也不需要客户端改协议。
    if _force and _wall_force_instant_ok(parent):
        _wcf = _wall_cache_get(parent)
        if _wcf and not _wall_cache_superseded(parent, _wcf):
            _wlf = _dedupe_wall_rows(list(_wcf.get("list") or []))
            _wtf = len(_wlf)
            if _wtf >= 1:
                _psf, _stf, _enf = _page_args(body, _wtf)
                _wrf = clientmod.normalize_cards(_wlf[_stf:_enf], client)
                _register_wall_rows(_wrf)
                _wall_speed_kick_cached(parent, request)
                _wall_force_instant_mark(parent)
                try:
                    _start_folder_bind(parent, force=True)
                except Exception:  # noqa: BLE001
                    pass
                _log.info("wall_force_instant guid=%s rows=%s total_ms=%s",
                          parent, len(_wrf),
                          int((_clock.monotonic() - _wall_t0) * 1000))
                return JSONResponse({"code": 0, "msg": "", "data": {
                    "mdb_name": f"{_wcf.get('title') or '线路'} · {_wtf}条线路",
                    "mdb_category": _wcf.get("category") or "Movie",
                    "top_dir": "", "dir": parent, "total": _wtf,
                    "list": _wrf, "jump_list": None, "partial": True}},
                    headers=_folder_response_headers(parent, _wtf))
    if not _force:
        _wc = _wall_cache_get(parent)
        if _wc and _wall_cache_superseded(parent, _wc):
            # 新提交给本片补进了线路（TVBox 源晚到/缺年份归并）：旧墙不完整，
            # 走下面的重投影路径；partial 时不落新缓存，等收口那轮再写。
            _wc_lines = _wc.get("lines")
            _log.info("wall cache stale guid=%s cached_lines=%s now_lines=%s",
                      parent, _wc_lines,
                      len((store.get_title_by_guid(parent) or {}).get("lines")
                          or {}))
            _wc = None
        if _wc:
            _wl = _dedupe_wall_rows(list(_wc.get("list") or []))
            _wt = len(_wl)
            _ps, _st, _en = _page_args(body, _wt)
            _wr = clientmod.normalize_cards(_wl[_st:_en], client)
            _register_wall_rows(_wr)
            _wall_speed_kick_cached(parent, request)
            _log.info("needs_full reason=disk_cache cool=0 real=%s rows=%s "
                      "last=ok ttl=%s left=0 guid=%s", _wt, len(_wr),
                      int(_FOLDERS_WALL_TTL * 1000), parent)
            return JSONResponse({"code": 0, "msg": "", "data": {
                "mdb_name": f"{_wc.get('title') or '线路'} · {_wt}条线路",
                "mdb_category": _wc.get("category") or "Movie",
                "top_dir": "", "dir": parent, "total": _wt,
                "list": _wr, "jump_list": None, "partial": False}},
                headers=_folder_response_headers(parent, _wt))
    brief = store.get_title_by_guid(parent)
    _brief_from_catalog = False
    if not brief and not _force:
        # 独立库（红果 Web 容器等）/已缓存 brief 纯本地命中：跳过 CMS 全网搜索
        # （冷开 4s 预算的主要来源），墙直接带源线路出卡。
        brief = catalog.find_brief_by_guid(parent)
        _brief_from_catalog = bool(brief)
    if not brief:
        brief = await ensure_folder_bound(parent, force=_force)
        if not brief:
            _CHART_FAILED_TS.pop(parent, None)
            _CHART_FAIL_LEVEL.pop(parent, None)
        if not brief:
            # 净盘-only 片 CMS 无源、绑定必空：仅 folders.json 真实片名快照兜底出墙，
            # 保证小雅/网盘手动卡可渲染（重启后 titles 重建不缺入口）。
            # 不用 chart/catalog 提示：搜索过但全源空（DONE-empty）的 guid 也有
            # chart 提示，若据此出墙会破坏「空墙=complete、不再重查」契约。
            _rec = _folders_state_load().get(str(parent)) or {}
            _has_manual = (parent in _XIAOYA_MAN_EPS
                           or any(r[0] == parent
                                  for r in _PANSOU_MEDIA_MAP.values()))
            if _rec.get("title") and _has_manual:
                brief = {"guid": parent, "title": str(_rec["title"]),
                         "year": str(_rec.get("year") or "")}
    title = (brief or chart_cache.get_guid(parent) or
             catalog.find_brief_by_guid(parent) or {}).get("title", "")
    if not brief:
        # 冷片已在前台 4 秒内 join 本片任务；此处绝不二次串行等待完整搜索。
        # 不塞占位卡，客户端可重试，后台 producer 完成后落库。
        return JSONResponse({"code": 0, "msg": "", "data": {
            "mdb_name": title or "线路", "mdb_category": "Movie", "top_dir": "",
            "dir": parent, "total": 0, "list": [], "jump_list": None,
            "partial": True}},
            headers=_folder_response_headers(parent, 0))
    index = _vod_resume_index(brief)
    lines = store.target_lines({"online_guid": parent, "index": index})
    # 独立源片（红果 Web 容器等）只有一条源线，永远凑不满 CMS 补线阈值：
    # 缓存命中即视为完整墙，跳过为凑线数白等的分档预算（冷开 4~10s 来源）。
    _wall_local_complete = catalog.standalone_brief(parent) is not None
    if not lines and (brief or {}).get("lines"):
        # 独立库（红果 Web 容器等）brief 只在 catalog 缓存、未入 store：
        # 直接用 brief 线路出墙，避免为 CMS 里根本不存在的片名白等满分档预算
        # （冷开 3~7s 的来源）。播放仍按线路名走该源解析，不依赖 store 登记。
        for _ln, _eps in (brief.get("lines") or {}).items():
            if str(_ln).startswith("xiaoya::"):
                continue
            _eps = _eps if isinstance(_eps, list) else []
            if index >= len(_eps):
                continue
            _e = _eps[index] or {}
            _url = _e.get("url") or ""
            if not _url:
                continue
            lines.append({
                "line": _ln, "url": _url,
                "m3u8": bool(re.search(r"\.m3u8(\?|$)", _url, re.I)),
                "redirect": bool(_e.get("redirect")),
                "resolve": bool(_e.get("resolve")),
                "xsrc": bool(_e.get("xsrc")),
            })
        if lines:
            _FOLDER_SOURCE_SEEN[parent] = _FOLDER_SOURCE_HASH
            _wall_local_complete = True
    # 小雅静态索引预检与补线等待并行：原先在墙组好后串行跑一次 1s 预检，
    # 冷墙实测多花 0.7s（cc0df3e2：bind 3.636s → 响应 4.348s）。补线期间
    # 索引查询本身不依赖线路结果，先起任务，出墙时直接取结果即可。
    _xiaoya_pre = None
    _xiaoya_ready = bool(brief) and _xiaoya_available() \
        and not _xiaoya_negative_active(parent)
    if _xiaoya_ready:
        try:
            _xiaoya_pre = asyncio.create_task(_xiaoya_title_available(brief))
        except Exception:  # noqa: BLE001
            _xiaoya_pre = None
    # 已绑定影片正常秒回；仅源版本过期或显式刷新时，在 4 秒总预算内 join 本片补全。
    # 注意：下列变量在 try 内赋值，但日志在 try 外使用；任何 try 内异常都会让它们
    # 未绑定（DP 10:45 抓到的 500）。先给默认值，异常路径只能"退化"不能 500。
    _wall_reason = "none"
    _wall_cool_ok = False
    _wall_real = len(lines)
    _wall_waited = False
    _wall_quick = False
    _wall_phase = ""
    try:
        # 源配置真的变了（且此前已有墙）时，旧 LKG 可能已经把被删/被换的
        # 资源站线路带进播放器；这一代必须等新源收口再出墙。进程刚重启时
        # _FOLDER_SOURCE_SEEN 本来就是空的，不能把它误判成"源刚变更"。
        _wall_had_seen = bool(_FOLDER_SOURCE_SEEN)
        _wall_source_changed = bool(_folder_sources_changed() and _wall_had_seen)
        source_stale = _FOLDER_SOURCE_SEEN.get(parent) != _FOLDER_SOURCE_HASH
        # W2（beta.5）：先判要不要聚合，避免每条都白起一次 bind（≥4 条应零聚合）。
        _wall_real = len(lines)
        _wall_inflight_task = _FOLDER_FULL_TASKS.get(parent)
        _wall_inflight = (_wall_inflight_task is not None
                          and not _wall_inflight_task.done())
        # 在途任务已经跑了多久：跑够 _FOLDER_WALL_QUICK_AGE 后即使只有 1 条
        # 也应先出墙，不能让用户每次轮询都重新等满 4s。
        _wall_inflight_age = 0.0
        if _wall_inflight:
            _wall_started = _FOLDER_FULL_START.get(parent)
            if _wall_started is not None:
                _wall_inflight_age = max(
                    0.0, _clock.monotonic() - float(_wall_started))
        _wall_cool_ok = _wall_cooldown_ok(parent, _FOLDER_SOURCE_HASH)
        # 乙：本代计满后不再发起新的 full refresh（架构 11:50）——只复用 LKG +
        # partial=true；否则 bind_gen 会 4→5→6 继续涨、上游照样被打。
        _wall_gen_now = int(_FOLDER_BIND_GEN.get(parent, 0))
        _wall_soft_key_now = _wall_soft_key(parent)
        _wall_soft_full = _wall_soft_used(parent) >= int(_FOLDER_WALL_SOFT_MAX)
        if _wall_soft_full and not _force:
            _park_ts = float(_FOLDER_SOFT_PARK_TS.get(_wall_soft_key_now, 0.0) or 0.0)
            # 没有停车时间戳（进程内第一次看到"已满"）必须直接停：否则 0 会被
            # 当成 1970 年，`now-0 >= 600` 恒真 ⇒ 立刻放行 ⇒ 乙一次也不生效
            # （p0 `test_budget_exhausted` 实测 dt=2.02s 拦下了这个错）。
            if _park_ts > 0.0 and (_clock.monotonic() - _park_ts) >= float(
                    _FOLDER_WALL_SOFT_PARK_TTL):
                # 停车到期：清零后放行一次自动尝试；仍不足会重新累计再停。
                _wall_soft_reset(parent, "park_ttl")
                _wall_soft_full = False
                _log.info("wall_soft_park_expired ttl=%s guid=%s",
                          int(float(_FOLDER_WALL_SOFT_PARK_TTL)), parent)
        # `_force`（用户下拉/点刷新）永不被计数挡住——那是用户唯一的自救手段；
        # 自动路径才受"计满 3 次"约束。_force 那轮也不计数（不算自动重试额度）。
        # 已有 2 条以上真实线路、但本代还没 complete：先秒回 LKG，让用户立刻看墙，
        # 后台继续补全；客户端凭 partial=true 自动补拉。线路墙是展示层，播放仍按
        # 固定手动选线，不改变 242 的选线/竞速/清单语义。
        _wall_phase = ""
        try:
            _wall_phase = str((store.folder_phase_revision(parent) or ("", 0))[0] or "")
        except Exception:  # noqa: BLE001
            _wall_phase = ""
        # 只要不是用户强制刷新、已有 2 条以上真实线路，且本片还在补全/源版本
        # 已过期/停在 provisional，就先秒回 LKG；4 条以上也照样秒回（否则后台
        # 还在跑时热墙也要白等 2.4s）。stale 不能挡：进程重启后所有片都会被判
        # stale，挡掉等于每次重启后首进都强等 4–7s（2026-12-06 实测 6.9/9.8s）。
        # complete 同样不能挡：源版本过期但本代已全源收口（哪怕只有 2–3 条）时
        # 再进等待只会重扫同一批源并白等 2–4s（实测 2607ms/3 行），此时应秒回
        # LKG 并在后台 force 刷新，新源到齐后由下一次请求自然替换。
        _wall_quick = bool(not _force and not _wall_source_changed and (
            (_wall_real >= 2
             and (source_stale or _wall_inflight
                  or _wall_phase == "provisional")
             and (_wall_real >= int(_FOLDER_WALL_FULL_LINES)
                  or _wall_phase == "provisional"
                  or (_wall_phase == "complete" and _wall_real >= 3)))
            # 2026-12-16：complete 相位但只有 1 条真线、后台在途补全时，
            # 旧条件要求 real>=2 → 用户白等满 4~6s。已跑过 QUICK_AGE 就直接
            # 用已到线路出墙（partial=true），客户端自动补拉新增线。
            or (_wall_real >= 1 and _wall_inflight
                and _wall_inflight_age >= float(_FOLDER_WALL_QUICK_AGE))
            # 无在途任务但已有真线：立即回 LKG 并后台 force 补全。这是冷开
            # 最新鲜的路径——用户不必为"可能多出的几条线"白等 4s；本轮先
            # 看到已有线路，下一次轮询/自动补拉自然拿到新增线路。
            or (_wall_real >= 1 and not _wall_inflight)
            # 分页 brief 的已知线数就是"已到线路"：本片还没入 store、线路
            # 只存在于分页 catalog brief 里时（海量库翻页刚拿到的 1 条），
            # 点开立刻出墙，不再为在途聚合白等 1.6~4s。后台仍在补全，下一
            # 轮请求/自动补拉会带上新增线路。
            or (_wall_real >= 1 and _brief_from_catalog)))
        needs_full = bool((not _wall_quick) and (_force or not _wall_soft_full)
                          and not _wall_local_complete
                          and (source_stale or _wall_inflight
                               or (_wall_real < int(_FOLDER_WALL_FULL_LINES)
                                   and _wall_cool_ok)))
        if _wall_quick and not _wall_inflight and _wall_cool_ok:
            # 无在途任务时必须真的补全：普通 _start_folder_bind 对已有 title
            # 会直接返回已 resolved 的旧任务，force 才会重新扇出（仅后台，不阻塞
            # 本次响应；单飞表保证同片只有一轮）。
            try:
                _start_folder_bind(parent, force=True)
            except Exception:  # noqa: BLE001
                pass
        _wall_reason = ("quick" if _wall_quick else
                        "force" if _force else "stale" if source_stale
                        else "inflight" if _wall_inflight else "short")
        refresh = _start_folder_bind(parent, force=_force) if needs_full else None
        if needs_full:
            refresh = _FOLDER_FULL_TASKS.get(parent) or refresh
        _wall_stopped = bool(_wall_soft_full and not needs_full and not _force)
        if _wall_stopped:
            _FOLDER_SOFT_PARK_TS[_wall_soft_key_now] = _clock.monotonic()
        if _wall_stopped:
            # 乙：计满后不再进分档等待——多等 3.5s 拿到的内容与立刻返回完全一样，
            # 还少了"还在加载"的提示；立刻给 LKG + partial=true 才是诚实收敛。
            _log.info("wall_wait_exit=budget_exhausted at_ms=%s soft_used_total=%s "
                      "max=%s reason=%s guid=%s hash=%s caller=route bind_gen=%s "
                      "parked=1 real=%s",
                      int((_clock.monotonic() - _wall_t0) * 1000),
                      _wall_soft_used(parent),
                      int(_FOLDER_WALL_SOFT_MAX),
                      _wall_reason, parent,
                      str(_FOLDER_SOURCE_HASH or "")[:8], _wall_gen_now,
                      len(lines))
        _wall_waited = bool(needs_full and refresh is not None and not _wall_stopped)
        if _wall_waited:
            def _wall_read_lines() -> int:
                nonlocal brief, index, lines
                _b = store.get_title_by_guid(parent)
                if _b:
                    brief = _b
                    index = _vod_resume_index(_b)
                    lines = store.target_lines({"online_guid": parent, "index": index})
                return len(lines)

            _wall_exit = "done"
            # 计数在 helper 内部（no_growth / hard_cap 出口）加，并按
            # (guid, source_hash, bind_gen) 幂等：路由与 `_job` 谁先进都只算一次。
            _wall_pending, _wall_exit = await _wall_tiered_wait(
                refresh, _wall_t0, _wall_read_lines, _wall_real, parent,
                _wall_gen_now, caller="route", count=not _force,
                elapsed=_clock.monotonic() - _wall_t0,
                growth_floor=None if _force else 1)
            refreshed = store.get_title_by_guid(parent)
            if refreshed:
                brief = refreshed
                index = _vod_resume_index(brief)
                lines = store.target_lines({"online_guid": parent, "index": index})
            _log.info("folder response after full refresh guid=%s lines=%s done=%s "
                      "tier1_ms=%s hard_ms=%s", parent, len(lines),
                      bool(refresh.done()),
                      int(float(_FOLDER_WALL_TIER1_WAIT) * 1000),
                      int(float(_FOLDER_WALL_HARD_WAIT) * 1000))
    except Exception:  # noqa: BLE001
        pass
    # 同一资源站常有“解析线 + m3u8直放线”两种技术线路。二级海报墙按来源聚合，
    # 每个来源只展示一张卡，优先 m3u8/直放线；解析线仍可进入播放后的线路菜单。
    source_rows: dict[str, dict] = {}
    _wall_bind_ms = int((_clock.monotonic() - _wall_t0) * 1000)
    _line_alias = _folder_source_alias()
    _alias_of = dict((brief or {}).get("alias_of") or {})

    def _wall_provider(value: str) -> str:
        # 同一 owner 的 legacy 显示名前缀线与新 id 前缀线只出一张卡；
        # store 里两条线都保留，老 guid 仍可播放（不销毁身份）。
        # 权威表是 store 写的 ``alias_of``（写入时已判定前缀 != canonical owner），
        # 比在投影现场反推 owner 更可靠；未入账的线再走配置别名兜底。
        owner = _alias_of.get(value)
        if owner:
            return str(owner)
        return _folder_line_owner(value, _line_alias) or \
            str(value).split("::", 1)[0]

    for t in lines:
        line = t.get("line")
        if not line:
            continue
        provider = _wall_provider(line)
        old = source_rows.get(provider)
        if old is None:
            source_rows[provider] = t
            continue
        old_direct = bool(old.get("m3u8") or not old.get("resolve"))
        new_direct = bool(t.get("m3u8") or not t.get("resolve"))
        if new_direct and not old_direct:
            source_rows[provider] = t
    _wall_og = str((brief or {}).get("guid") or parent)
    ordered_targets = sorted(
        source_rows.values(),
        key=lambda t: (_wall_line_speed_key(_wall_og, str(t.get("line") or "")),
                       -providers.source_priority(
                           {"id": _wall_provider(str(t.get("line") or ""))},
                           config.get().get("source_priority") or {}),
                       str(t.get("line") or "")))
    _wall_speed_task = _wall_speed_probe_kick(
        parent, index, brief, lines, request)
    _tail_rows: list[dict] = []
    # 弹幕烧录版（预生成 HLS）：独立手动线，只在这部片已经生成过时出现。
    # 不参与竞速、不改默认线；点击即播服务端烧好的文件（iOS 等无弹幕渲染层
    # 的客户端也能看到弹幕）。
    try:
        _bog = str(brief.get("guid") or parent)
        _burn_series = dm_burn.series_for(_bog)
        if _burn_series:
            _burn_base = (await _self_tcp_base()).rstrip("/")
            for _bs in _burn_series:
                _bsk = str(_bs["series_key"])
                _beps = _bs.get("episodes") or {}
                _bidx = int(index) if int(index) in _beps else int(_bs["first_index"])
                _BURN_URL[(_bsk, _bidx)] = (
                    _burn_base + dm_burn.playlist_rel(_bsk, _bidx))
                _tail_rows.append(_vod_line_card(
                    brief, dm_burn.line_name(_bsk), _bidx, parent))
    except Exception as _be:  # noqa: BLE001
        _log.warning("burn rows failed: %s", _be)
    # 小雅固定手动卡：仅当小雅索引确有同名同年资源时才展示，避免用户点进
    # 一张必然 404 的幻影卡。已绑定过的片直接出卡；否则做一次 1s 短预检，
    # 不取详情、不探测文件，点击后的 direct 起播仍走原有绑定链路。
    _wall_xiaoya_ms = 0
    _xiaoya_show = False
    _xy_pending = None
    if _xiaoya_ready:
        _wall_t_xy = _clock.monotonic()
        _xiaoya_show = bool((_XIAOYA_MAN_EPS.get(parent) or (0, []))[1])
        if not _xiaoya_show:
            try:
                _xy_task = _xiaoya_pre
                if _xy_task is None:
                    _xy_task = asyncio.create_task(
                        _xiaoya_title_available(brief))
                _xy_wait = _xiaoya_wall_wait_sec()
                if "FNM_XIAOYA_WALL_WAIT" not in os.environ:
                    _xy_wait = _wall_wait_remaining(_wall_t0, _xy_wait, bool(ordered_targets))
                _xy_done, _xy_left = await asyncio.wait({_xy_task}, timeout=_xy_wait)
                if _xy_task in _xy_done:
                    if not _xy_task.cancelled():
                        _xiaoya_show = bool(_xy_task.result())
                else:
                    # 预检继续在后台跑完并缓存；本次墙不为此再等待。
                    _xy_pending = _xy_task
            except Exception:  # noqa: BLE001
                _xiaoya_show = False
        _wall_xiaoya_ms = int((_clock.monotonic() - _wall_t_xy) * 1000)
    if _xiaoya_show:
        _xiaoya_manual_target(parent, index)  # 登记虚拟 media/video guid 反查
        _tail_rows.append(_vod_line_card(brief, XIAOYA_LINE, index, parent))
    # 网盘高清手动线作为独立来源卡追加在末尾（仅完整版且 PanSou 可用）。
    pansou_card = _vod_pansou_card(brief, index, parent)
    if pansou_card is not None:
        _tail_rows.append(pansou_card)
    # T4 源手动卡：出墙绝不等外网搜索（可能几秒到几十秒），这一轮只排后台
    # 探测，命中结论下一轮请求才出卡；命中时顺手丢掉旧墙快照，免得等 6h TTL。
    try:
        _t4_wall_parent = parent
        t4_wall.kick(_t4_wall_probe_client(), config, store, brief,
                     _t4_wall_ensure_detail,
                     on_match=lambda: _wall_cache_forget(_t4_wall_parent))
        for _t4_info in t4_wall.matches(brief.get("guid") or parent):
            _t4_row = _t4_wall_card(brief, _t4_info, index, parent)
            if _t4_row is not None:
                _tail_rows.append(_t4_row)
    except Exception as _t4e:  # noqa: BLE001
        _log.warning("t4 wall rows failed: %s", _t4e)
    # 不同 owner 可能共用同一个显示名（如 s360 与 custom_ba10… 都叫「360资源」）：
    # 已按源优先级排序，保留第一个（优先级高的），同名卡只出一张。
    _wall_t_sp = _clock.monotonic()
    await _wall_speed_wait(_wall_speed_task, started=_wall_t0)
    _wall_speed_ms = int((_clock.monotonic() - _wall_t_sp) * 1000)
    if _xy_pending is not None:
        # 放在最后一次等待后注册，避免先失效、后写入缺卡的快照。
        _xy_pending.add_done_callback(lambda t: _wall_xiaoya_done(t, parent))
    # 首次出墙只等很短窗口（_WALL_SPEED_WAIT）：先排已有速度证据的线，
    # 未测完的线后台补齐；稳定排序保留源优先级兜底。
    ordered_targets = sorted(
        [t for t in ordered_targets if t.get("line")],
        key=lambda t: _wall_line_speed_key(
            _wall_og, str(t.get("line") or "")))
    global _WALL_BASE_ROW
    _wall_base_row = None
    try:
        _wall_base_row = inj.detail_item(brief)
    except Exception:  # noqa: BLE001
        _wall_base_row = None
    _WALL_BASE_ROW = _wall_base_row
    try:
        rows = [_vod_line_card(brief, t["line"], index, parent)
                for t in ordered_targets] + _tail_rows
    finally:
        _WALL_BASE_ROW = None
    rows = _dedupe_wall_rows(rows)
    # 全部线路排序、按源去重后才分页；total 始终是完整线路数，不是当前页条数。
    total = len(rows)
    _rows_full = list(rows)
    _page_size, _start, _end = _page_args(body, total)
    rows = rows[_start:_end]
    rows = clientmod.normalize_cards(rows, client)
    # 电视剧线路墙仍归入 TV，保证客户端加载剧集模型与选集入口。
    mdb_category = "TV" if inj.is_tv(brief) else "Movie"
    # C3：本代若由早返回提交，路由要能自证——否则判据只能在 journal 里事后
    # grep（架构 2026-11-27） 。键与 `_FOLDER_EARLY_SRC` 完全同源（含 bind_gen），
    # 新一代未提交时天然取不到，不会把上一代的时刻串到这一代。
    _early_rec = _FOLDER_EARLY_SRC.get(
        (parent, _FOLDER_SOURCE_HASH, int(_FOLDER_BIND_GEN.get(parent, 0))))
    _early_ms = (_early_rec or {}).get("early_ms") \
        if isinstance(_early_rec, dict) else None
    _log.info("needs_full reason=%s cool=%s real=%s rows=%s last=%s ttl=%s left=%s "
              "guid=%s", _wall_reason, int(_wall_cool_ok), _wall_real, total,
              "ok" if _wall_cool_ok else "zero_row",
              int(_FOLDER_WALL_FORCE_TTL_OK * 1000),
              _wall_cooldown_left(parent), parent)
    _wall_total_ms = int((_clock.monotonic() - _wall_t0) * 1000)
    _wall_rows_ms = max(0, _wall_total_ms - _wall_bind_ms
                        - _wall_xiaoya_ms - _wall_speed_ms)
    _wb_fmt = ("wall_budget fast=%s slow=%s total_ms=%s guid=%s bind_ms=%s rows=%s "
               "lines=%s total=%s early=- lines_at_commit=- path=route "
               "xiaoya_ms=%s speed_ms=%s build_ms=%s")
    _wb_args = [int(_FOLDER_FAST_SOFT * 1000), int(_FOLDER_BIND_WAIT * 1000),
                _wall_total_ms, parent,
                _wall_bind_ms, len(rows), _wall_real, total,
                _wall_xiaoya_ms, _wall_speed_ms, _wall_rows_ms]
    # C3：route 行一律不带 `early_ms=`——一名一值，早提交遥测只出现在
    # `path=full` 的那一条 `_job` 行上（架构 2026-11-27：头与 journal 必须
    # 同一次 bind 唯一对齐，多一条同名字段会把"唯一性"判据破坏掉）。
    _log.info(_wb_fmt, *_wb_args)
    _resp_headers = _folder_response_headers(parent, total)
    if _early_ms is not None:
        _resp_headers = dict(_resp_headers)
        _resp_headers["X-Fnmedia-Folder-Early-Ms"] = str(int(_early_ms))
    # W2：本次响应是否"仍有源在跑"。前端据此决定是否自动补拉，用户不需要手动下拉。
    # partial 语义 = "本次响应不完整"（真实线 < 4），与"是否还在等"解耦：
    # 源确实只有 2 条（S3 源不足）也必须是 True，否则前端会把缺线当完整墙。
    # partial 语义 = (真实线 < 4) 且"仍有源未终态"：settled 的 2 条卡是完整响应
    # （只是小），报 true 会让客户端永远等下去。
    # partial 三分支（架构终裁 11:03，冻结用例 `test_settled_two_lines_is_not_partial`
    # 已钉死"真终态 2 条 = 完整响应、partial 必须 False"）：
    #   ①走过等待且 real<4 ⇒ true（这次真没等到）
    #   ②停车（计满直接回 LKG）⇒ true，且**必须显式写**（缺键 ≠ false）
    #   ③真终态收口且 real<4 ⇒ false（完整但小）
    # "还会不会自动补"不进响应体，只进日志（计满那行由 `budget_exhausted`
    # 独家回答，其它行不带同类字段）。
    _short = len(lines) < int(_FOLDER_WALL_FULL_LINES)
    _wall_partial = bool(_short and (_wall_waited or _wall_stopped
                                     or (_wall_quick
                                         and (_wall_phase != "complete"
                                              or _wall_inflight)))) \
        or ((str(parent), str(_FOLDER_SOURCE_HASH)) in _FOLDER_NO_MATCH)
    if not _wall_partial:
        _wall_cache_put(parent, str(brief.get("title") or title or ""),
                        total, _rows_full, mdb_category, lines=len(lines))
    return JSONResponse({"code": 0, "msg": "", "data": {
        "mdb_name": f"{brief.get('title', '')} · {total}条线路",
        "mdb_category": mdb_category, "top_dir": "", "dir": parent,
        "total": total, "list": rows, "jump_list": None,
        "partial": _wall_partial}},
        headers=_resp_headers)


def _item_list_guids(body: dict) -> tuple[str, str]:
    """归一化各端 item/list 的库根/父目录 guid。

    飞牛 Web、App、TV 的字段名并不统一：老请求带 ancestor_guid + parent_guid，
    新版客户端有的只带 parent_guid，有的把库 guid 放在 guid / lib_guid 里。
    这里只在值确实能反查到虚拟库时补 ancestor，避免把普通影片 guid 当成库根。
    """
    aguid = str(body.get("ancestor_guid") or "").strip()
    parent = str(body.get("parent_guid") or "").strip()
    hint = str(body.get("lib_guid") or body.get("library_guid")
               or body.get("guid") or "").strip()
    if hint and _vkey_for_guid(hint):
        if not aguid:
            aguid = hint
        if not parent:
            parent = hint
    # 只带 parent_guid 的客户端：若 parent 本身就是虚拟库，补 ancestor，
    # 独立库（黄果/红果）、T4、加固专区等按 ancestor 判定的分支才不会落回官方。
    if parent and not aguid and _vkey_for_guid(parent):
        aguid = parent
    return aguid, parent


@app.post("/v/api/v1/item/list")
async def item_list(request: Request):
    raw = await request.body()
    try:
        body = json.loads(raw or b"{}")
    except Exception:
        body = {}
    aguid, parent = _item_list_guids(body)
    client = _client_of(request)

    # 子账号无权限 / 被隐藏的虚拟库：直接透传官方（官方不认识该 guid → 库不存在）
    if not parent:
        parent = aguid
    return await _item_list_impl(request, body, aguid, client, parent)


async def _item_list_impl(request: Request, body: dict, aguid, client, parent):
    # 子账号无权限 / 被隐藏的虚拟库：直接透传官方（官方不认识该 guid → 库不存在）
    if any(g and not _viewer_can_open_lib(request, g) for g in (aguid, parent)):
        return await forward_upstream(request)
    if aguid == T4_LIB_GUID or parent == T4_LIB_GUID or _t4_node(parent):
        node = _t4_node(parent)
        # 库根直进但没有任何启用的 T4 源（如唯一源被删除）：返回空列表 200，不实例化
        # 任何 T4 运行时；子节点若存在仍按其源处理。
        if node is None and not _t4_sources():
            return JSONResponse({"code": 0, "msg": "", "data": {
                "mdb_name": T4_LIB_TITLE, "mdb_category": "Mix", "top_dir": "",
                "dir": T4_LIB_TITLE, "jump_list": [], "total": 0, "list": []}})
        started = _clock.monotonic()
        try:
            if node and node["kind"] == "title":
                await asyncio.wait_for(_get_t4_service().ensure_detail(
                    ext_client(request), node["target_guid"]), timeout=35)
            data = await asyncio.wait_for(
                _get_t4_browser().listing(ext_client(request), parent or T4_LIB_GUID, body),
                timeout=35)
        except asyncio.TimeoutError:
            _log.warning(
                "T4 browse timeout source=%s node=%s kind=%s page=%s elapsed_ms=%d",
                (node or {}).get("source_id", ""), parent,
                (node or {}).get("kind", "root"), body.get("page", 1),
                int((_clock.monotonic() - started) * 1000))
            return JSONResponse({"code": -1, "msg": "T4 浏览超时，请稍后重新进入",
                                 "data": None}, status_code=504)
        except t4.T4Error as exc:
            _log.warning("T4 browse failed: %s", exc)
            return JSONResponse({"code": -1, "msg": str(exc), "data": None},
                                status_code=502)
        data["list"] = clientmod.normalize_cards(
            [_apply_marks(row) for row in data["list"]], client)
        return JSONResponse({"code": 0, "msg": "", "data": data})

    # —— TVBox 加固源专区库 ——

    # —— 🛡加固影视：OK影视 式目录树（源→分类→无限海报墙），只读后台缓存，即时返回 ——

    # —— 小雅分类媒体库 ——

    # —— TVBox 式二级线路海报墙：一级影片文件夹，二级固定线路 VOD 卡 ——
    folder_og = _parse_line_folder_guid(parent)
    if folder_og:
        return await _vod_line_folder(folder_og, body, client, request)

    # —— 单源独立媒体库：该源四类交错成一条最近更新流 ——
    sscope = standalone_source_of(aguid) if aguid else None
    if sscope is not None and \
            any(s["id"] == sscope for s in standalone_sources_active()):
        src = next((s for s in config.all_sources() if s["id"] == sscope), {})
        lib_name = standalone_lib_name(src)
        if not catalog.standalone_available(sscope):
            # 请求路径自愈：只补这一个源的路由（不触发全量探测），30 秒
            # 节流，避免源站故障时每次点击都重复联网。本次仍返回空，
            # 建好后下一次进入即正常。
            _now_heal = _clock.monotonic()
            if _now_heal - _SCOPE_HEAL_TS.get(sscope, 0.0) >= 30.0:
                _SCOPE_HEAL_TS[sscope] = _now_heal

                async def _heal_scope(_sid=sscope):
                    try:
                        await asyncio.wait_for(
                            catalog.refresh_scope_routes(_sid), timeout=20)
                        await catalog.warm_standalone(_sid)
                    except Exception:
                        pass
                _bg_task(_heal_scope())
            if catalog.routes_stale() and not catalog._refreshing:
                _bg_task(
                    catalog.refresh_routes(config.enabled_sources()))
            return JSONResponse({"code": 0, "msg": "", "data": {
                "mdb_name": lib_name, "mdb_category": "Mix", "top_dir": "",
                "dir": "", "total": 0, "list": [], "jump_list": None}})
        page = max(1, int(body.get("page") or body.get("page_index") or 1))
        page_size = max(1, min(int(body.get("page_size") or 22), 100))
        offset = int(body["offset"]) if body.get("offset") is not None \
            else (page - 1) * page_size
        briefs, total = await catalog.standalone_window(sscope, offset, page_size)
        # 缺封面卡片就地重刮（#147）：每页最多 4 条、1.2s 预算。
        try:
            if any(not str(b.get("poster") or "").strip() for b in briefs):
                catalog.schedule_heal(briefs, limit=4)
        except Exception:  # noqa: BLE001
            pass
        rows = []
        for b in briefs:
            row = inj.search_item(b)
            row["title"] = (b.get("title") or "") + (
                f" ·{b['remarks']}" if b.get("remarks") else "")
            row["ancestor_guid"] = aguid
            row["ancestor_name"] = lib_name
            row["ancestor_category"] = "Mix"
            row["video_guid"] = video_guid(b["guid"])
            _apply_marks(row)
            rows.append(_vod_directory_card(row))
        rows = clientmod.normalize_cards(rows, client)
        if offset == 0:
            _bg_task(warm_catalog_briefs_bg(briefs[:18]))
            # 独立库首屏只预绑前 2 部（原先 8 部）：8 路全源聚合并发会把事件
            # 循环占满，反而拖慢首屏与用户最先点的那张卡（实测预绑定补轮被
            # 推迟 1.4s）。单飞复用保证点进只 join 同一任务。
            _wall_warm_enqueue(briefs, 2)
        return JSONResponse({"code": 0, "msg": "", "data": {
            "mdb_name": lib_name, "mdb_category": "Mix", "top_dir": "",
            "dir": "", "total": total, "list": rows, "jump_list": None}})

    # —— 海量分类片库：按资源站分类深翻，前端无限滚动逐页请求 ——
    # App/TV 目录导航可能只带 parent_guid：两者任一命中库 guid 即进入本分支。
    # L24：parent 优先于 ancestor——官方目录浏览下钻时 ancestor_guid 仍是库根，
    # 若按 ancestor 判定会把「进入细分类」误判成库根，再回 27 张分类卡（无限套娃）。
    _fguid = parent or aguid
    ccat = CATALOG_GUID_CAT.get(_fguid)
    _fine = fine_lib_key(_fguid) if ccat is None else None
    _all = False
    if _fine and _fine.startswith("__all__:"):
        # 「全部资源」入口：回到该大类的平铺资源列表（不再套分类卡）。
        ccat = _fine[len("__all__:"):]
        _fine = None
        _all = True
    elif _fine:
        ccat = _fine
    if ccat is not None:
        mdb_name = (catalogmod.catalog.fine_title(ccat) if _fine
                    else catalogmod.catalog_title(ccat))
        mdb_cat = catalogmod.catalog_mdb(
            catalogmod.catalog.fine_coarse(ccat) if _fine else ccat)
        if not catalog_enabled() or not catalog.available(ccat):
            return JSONResponse({"code": 0, "msg": "", "data": {
                "mdb_name": mdb_name, "mdb_category": mdb_cat, "top_dir": "",
                "dir": "", "total": 0, "list": [], "jump_list": None}})

        # 路由表过期则后台重建（不阻塞）
        if catalog.routes_stale() and not catalog._refreshing:
            _bg_task(catalog.refresh_routes(config.enabled_sources()))
        page = int(body.get("page") or body.get("p") or body.get("page_index")
                   or body.get("pn") or 1)
        page = max(1, page)
        page_size = int(body.get("page_size") or 22)
        page_size = max(1, min(page_size, 100))
        offset = int(body["offset"]) if body.get("offset") is not None \
            else (page - 1) * page_size
        total = catalog.total(ccat)
        offset = max(0, min(offset, total))
        # 库根一级目录：只展示分类卡（沿用既有产品决定：分类在库内二级目录，
        # Web 与 App 同形状，一级不平铺资源）。分类卡数量只影响本页 total。
        _fc_cards = []
        if not _fine and not _all and offset == 0:
            try:
                _fc_cards = _fine_category_cards(
                    ccat, client, _fguid, mdb_name) or []
            except Exception:  # noqa: BLE001
                _fc_cards = []
        _is_mob = bool(getattr(client, "is_mobile", False))
        _mob_fine = _is_mob and bool(_fine) and not _all
        # #127：Android App 对 type=Directory 节点**不做滚动翻页**（实测只发
        # page1，之后永不发 page2）。这类节点必须“一屏给足”：首屏直接给
        # _BIG 条（内存快照零等待 + 后台补），下拉刷新（再次 page=1）换下一批。
        _BIG = 300
        _MOBILE_MIN = 40      # 低于这个数至少要等到有得看
        _MOBILE_WAIT = 1.5    # 首屏最多等多久（秒）
        briefs: list = []
        _batch_start = 0
        if _mob_fine:
            if offset == 0:
                _batch_start = _mobile_batch_begin(request, ccat)
                briefs = catalog.peek_window(ccat, _batch_start, _BIG)
                if len(briefs) < _BIG:
                    # 不在请求线程里同步跨源抓 300 条（会超时）：先排后台
                    # 补数，再轮询内存，最多等 _MOBILE_WAIT 秒。
                    catalog.prefetch_to(ccat, _batch_start + _BIG)
                    _deadline = time.monotonic() + _MOBILE_WAIT
                    _last_n, _last_ts = len(briefs), time.monotonic()
                    while time.monotonic() < _deadline:
                        await asyncio.sleep(0.15)
                        briefs = catalog.peek_window(ccat, _batch_start, _BIG)
                        if len(briefs) >= _BIG:
                            break
                        if len(briefs) > _last_n:
                            _last_n, _last_ts = len(briefs), time.monotonic()
                        elif len(briefs) >= _MOBILE_MIN and \
                                time.monotonic() - _last_ts > 0.6:
                            # 源站已无更多（或到底），别干等
                            break
                if not briefs and _batch_start > 0:
                    # 已翻到尾部：回到第一批
                    _batch_start = 0
                    briefs = catalog.peek_window(ccat, 0, _BIG)
                _mobile_batch_commit(request, ccat, _batch_start, len(briefs))
            else:
                # 显式翻页（非 App 客户端）按原语义取，跳过已给过的大首窗
                _film_off = max(offset, _BIG)
                briefs = await catalog.get_window(ccat, _film_off, page_size)
        else:
            briefs = await catalog.get_window(ccat, offset, page_size)
        # 后台把下一批备好：滑完本批下拉刷新即秒开。
        try:
            if _mob_fine:
                catalog.prefetch_to(ccat, _batch_start + _BIG * 2)
            elif not _is_mob:
                catalog.prefetch_to(ccat, offset + page_size * 2)
        except Exception:  # noqa: BLE001
            pass
        # 缺封面卡片就地重刮（#147）：只挑本页极少量空封面卡，1.6s 预算。
        try:
            if any(not str(b.get("poster") or "").strip() for b in briefs):
                catalog.schedule_heal(briefs, limit=6)
        except Exception:  # noqa: BLE001
            pass
        rows = _catalog_filter([_catalog_card(b, ccat) for b in briefs], body)
        rows = clientmod.normalize_cards(rows, client)
        if _fc_cards and offset == 0:
            # 一级目录纯分类：分类就绪后不再平铺未分类资源尾段。
            rows = _fc_cards
            total = len(_fc_cards)

        # 翻页即预热：任何一页都预绑定本页前几张线路卡（深翻也能秒开墙）。
        # 队列串行 + 负缓存，避免快速连翻时把聚合线程占满。
        _wall_warm_enqueue(briefs, _WALL_WARM_PER_PAGE)
        if offset == 0:
            _bg_task(warm_catalog_briefs_bg(briefs[:18]))
            # 下一页在首屏渲染后延迟单页预热：滚到第二屏不再等一整轮跨源翻页。
            if int(total) > int(page_size):
                try:
                    _bg_task(_prefetch_catalog_page2(ccat))
                except Exception:  # noqa: BLE001
                    pass
        return JSONResponse({"code": 0, "msg": "", "data": {
            "mdb_name": mdb_name, "mdb_category": mdb_cat, "top_dir": "",
            "dir": "", "total": total, "list": rows,
            "jump_list": None}})

    _hg = parent or aguid  # L24：parent 优先，防下钻时 ancestor 库根覆盖细分类
    _hot_all = fine_lib_key(_hg) or ""
    cat = CHART_GUID_CAT.get(_hg)
    if cat is None and _hot_all.startswith("__all__:"):
        cat = _hot_all[len("__all__:"):]
    if cat is None:
        # 兼容旧的“最近更新”热门库 guid（单库/剧集库）→ 榜单剧集库
        cat = "tv" if _hg in (HOT_LEGACY_GUID, HOT_LIB_GUIDS.get("tv")) else \
            HOT_GUID_CAT.get(_hg)
    if cat is None:
        return await forward_upstream(request)
    mdb_name = chartmod.chart_cat_title(cat)
    mdb_cat = chartmod.chart_cat_mdb(cat)
    if not charts_enabled():
        return JSONResponse({"code": 0, "msg": "", "data": {
            "mdb_name": mdb_name, "mdb_category": mdb_cat, "top_dir": "",
            "dir": "", "total": 0, "list": [], "jump_list": None,
        }})
    # 榜单只读、秒开；缓存过期时后台补刷（stale-while-revalidate），不阻塞本次响应。
    interval = max(1800, int(config.get().get("hot_refresh_interval", 6 * 3600)))
    try:
        if chart_cache.stale(interval) and not chart_cache._refreshing:
            _bg_task(chart_cache.refresh(force=True))
    except Exception:
        pass
    # 部分客户端在库根也把 parent_guid 填成库 guid；_chart_rows_all 把
    # 非空 parent 当作“已下钻”并返回空。这里已确认是热门库根，清掉 parent
    # 再取榜单，避免热门四库在 App/TV 根目录显示为空。
    all_rows = _chart_rows_all({**body, "parent_guid": ""}, cat)
    page_size, start, end = _page_args(body, len(all_rows))
    # 榜单库只有 140~160 条，安卓端一次给完最省事：一次 200 条（不足就全给）。
    # 榜单是本地缓存不联网，给 200 条几乎不增加耗时，反而减少 App 反复
    # 请求 page2/3；Web/TV 仍按自己的 page_size 分页（#127）。
    if getattr(client, "is_mobile", False):
        end = min(len(all_rows), start + max(page_size, 200))
    out_rows = all_rows[start:end]
    out_rows = clientmod.normalize_cards(out_rows, client)
    # 热门四库直接平铺榜单影片（不再插影视分类目录）；分类目录只保留在
    # 海量四库（见上面 catalog 分支），两类库的浏览模型互不影响。
    # 浏览海报墙不启动搜源/播放预热；仅显式详情或播放请求按需 join 本片任务。
    _payload = {"code": 0, "msg": "", "data": {
        "mdb_name": mdb_name,
        "mdb_category": mdb_cat,
        "top_dir": "",
        "dir": "",
        "total": len(all_rows),
        "list": out_rows,
        "jump_list": None,
    }}
    return JSONResponse(_payload)


async def _search_online_fast(q: str, request: Request):
    """在线搜索（6s 窗口 + 超时 4s 重试）；任何失败都降级为空结果。"""
    try:
        return await asyncio.wait_for(
            online_search(q, src_client(request), fast_only=True), timeout=6.0)
    except asyncio.TimeoutError:
        # 偶发慢源/直连抖动会撞上 6s 外窗，旧实现直接当“零结果”并造成
        # 后续播放绑定也失败。只在超时时快速重试一次；正常空结果不重试。
        _log.info("online search timeout, retry once: %s", q)
        try:
            return await asyncio.wait_for(
                online_search(q, src_client(request), fast_only=True), timeout=4.0)
        except Exception:
            return []
    except Exception:
        return []


async def _drop_search_task(task) -> None:
    if task is None:
        return
    if not task.done():
        task.cancel()
    try:
        await task
    except (asyncio.CancelledError, Exception):
        pass


@app.get("/v/api/v1/search/list")
async def search_list(request: Request):
    # 官方库转发与在线片库检索彼此独立：先发在线 task，再等本地转发，两段
    # 重叠执行。旧实现串行等待，最坏 6s + 4s 全部叠加在首屏搜索上。
    q = re.sub(r"\s+", " ", request.query_params.get("q", "")).strip()
    _viewer = fnusers.resolve(request)
    online_task = None
    if q and _should_online(q) and vlibs.account_online_allowed(_viewer):
        online_task = asyncio.create_task(_search_online_fast(q, request))
    try:
        local = await forward_upstream(request)
    except BaseException:
        await _drop_search_task(online_task)
        raise
    try:
        import json
        data = json.loads(local.body)
    except Exception:
        await _drop_search_task(online_task)
        return local
    if not isinstance(data, dict):
        await _drop_search_task(online_task)
        return local
    items = data.get("data")
    if not isinstance(items, list):
        items = []
    online = []
    online_result = await online_task if online_task is not None else None
    search_meta: dict = {}
    search_cache_control = ""
    if isinstance(online_result, dict):
        online = list(online_result.get("items") or [])
        search_meta = {key: online_result.get(key) for key in (
            "complete", "partial", "final", "completed_sources",
            "pending_sources", "pending_count", "failed_sources",
            "source_epoch", "search_id", "refetch")}
        search_cache_control = str(online_result.get("cache_control") or "no-store")
    else:
        # Compatibility for extensions/tests which still provide a plain list.
        online = list(online_result or [])
    # 在线片库更齐全，默认把在线结果排到前面；可在管理页关闭
    if online:
        online = clientmod.normalize_cards(online, _client_of(request))
    if config.get().get("online_first", True):
        data["data"] = online + items
    else:
        data["data"] = items + online
    if search_meta:
        data["fnmedia_search"] = search_meta
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if search_cache_control:
        headers["Cache-Control"] = search_cache_control
        headers["X-FnMedia-Search-Id"] = str(search_meta.get("search_id") or "")
    return JSONResponse(data, status_code=200, headers=headers)


# ------------------------------------------------------------- 详情 / 播放

async def _load_t4_detail(guid: str, request: Request):
    ep = store.get_episode(guid)
    if ep:
        guid = ep["online_guid"]
    if not store.get_title_by_guid(guid):
        meta = store.get_season(guid)
        if meta:
            guid = meta["online_guid"]
    # 无启用的 T4 源时：绝不实例化 T4 服务（CMS 共存契约），直接返回 None 走常规路径
    if not _t4_sources():
        return None
    try:
        await _get_t4_service().ensure_detail(ext_client(request), guid)
    except t4.T4Error as exc:
        _log.warning("T4 detail %s: %s", guid, exc)
        return JSONResponse({"code": -1, "msg": str(exc), "data": None},
                            status_code=502)
    return None


def _t4_media_url(request: Request, mg: str, **params) -> str:
    # Native STRM players consume this URL without the browser's origin resolution.
    scheme = request.headers.get("x-forwarded-proto", "").split(",")[0].strip()
    if scheme not in ("http", "https"):
        scheme = request.url.scheme
    host = request.headers.get("x-forwarded-host", "").split(",")[0].strip()
    host = host or request.url.netloc
    return urllib.parse.urlunsplit((
        scheme, host, f"{ONLINE_PREFIX}/{mg}/t4",
        urllib.parse.urlencode(params), ""))


async def _t4_play_response(mg: str, target: dict, body: dict, request: Request):
    try:
        result = await _get_t4_service().resolve(ext_client(request), target)
        await _get_t4_media().identify(ext_client(request), result)
        if result.wrapper == "DASH":
            raise t4.T4Error("当前飞牛适配尚未验证 DASH/双轨播放，未改写为 HLS")
    except t4.T4Error as exc:
        _log.warning("T4 play %s: %s", mg, exc)
        return JSONResponse({"code": -1, "msg": str(exc), "data": None},
                            status_code=502)
    # Headers stay server-side; unsigned public results need no extra media hop.
    if result.wrapper == "HLS":
        session = _get_t4_service().create_session(mg, target)
        link = _t4_media_url(request, mg, session=session)
    else:
        link = _t4_media_url(request, mg, line=target["line"]) \
            if result.needs_proxy else result.url
    _log.info("T4 handoff media=%s client=%s wrapper=%s delivery=%s absolute=%s",
              mg, _client_of(request).label, result.wrapper,
              "server" if result.needs_proxy else "direct",
              bool(urllib.parse.urlsplit(link).netloc))
    return JSONResponse({"code": 0, "msg": "", "data": {
        "audio_guid": "", "audio_index": -1, "hls_time": 6,
        "is_subtitle_external": 0, "media_guid": mg, "play_link": link,
        "subtitle_guid": "", "subtitle_index": -1, "subtitle_link": "",
        "video_guid": body.get("video_guid", vg_for(mg)), "video_index": 0,
        "wrapper": result.wrapper, "non_fatal_errno": None, "video_encoder": "",
        "not_supported_resolution": "", "supported_highest_resolution": ""}})


@app.api_route(f"{ONLINE_PREFIX}/{{mg}}/t4", methods=["GET", "HEAD"])
async def t4_range(mg: str, request: Request):
    target = store.resolve_media_guid(mg)
    if not target or not target.get("t4"):
        return Response("not found", status_code=404)
    if request.query_params.get("session"):
        target = _get_t4_service().session_target(mg, request.query_params["session"])
        if target is None:
            return Response("播放会话已过期，请重新播放", status_code=410)
    try:
        target = _t4_selected_target(mg, target, request.query_params, request)
    except t4.T4Error as exc:
        return Response(str(exc), status_code=400)
    try:
        result = await _get_t4_service().resolve(ext_client(request), target)
        await _get_t4_media().identify(ext_client(request), result)
        if result.wrapper == "DASH":
            raise t4.T4Error("当前飞牛适配尚未验证 DASH/双轨播放")
    except t4.T4Error as exc:
        return Response(str(exc), status_code=502)
    response = await _get_t4_media().deliver(ext_client(request), result.url, result, request)
    if response.status_code >= 400:
        _get_t4_service().invalidate_playback(target)
    return response


@app.api_route("/v/media/t4-resource/{token}", methods=["GET", "HEAD"])
async def t4_resource(token: str, request: Request):
    # T4 媒体运行时尚未创建（未启用/未播放过）：任何资源 token 都视为已过期，不实例化
    if t4_media is None:
        return Response("T4 session expired", status_code=410)
    return await t4_media.resource_response(ext_client(request), token, request)


@app.get("/v/api/v1/item/{guid}")
async def item_detail(guid: str, request: Request):
    if _parse_line_item_guid(guid):
        fixed_detail = _vod_line_detail(guid, _client_of(request))
        if fixed_detail is not None:
            return fixed_detail
    if _parse_line_season_guid(guid):
        season_detail = _vod_line_season_detail(guid, _client_of(request))
        if season_detail is not None:
            return season_detail
    if _parse_line_folder_guid(guid):
        # 详情请求与安卓的 item/list 几乎并发（间隔仅 ~0.3s）。这里只【非阻塞触发】
        # 绑定任务（经 _FOLDER_BIND_FUT 单飞），绝不 await——否则详情响应被搜索拖慢
        # 0.9~5s，而安卓要等详情返回才渲染页面，用户会先看到整页“无数据”。
        # 详情秒回渲染页面骨架，真正的线路数据由并发的 item/list 在等待窗口内等出。
        _folder_og = _parse_line_folder_guid(guid)
        if _folder_og and not store.get_title_by_guid(_folder_og):
            prefetch_folder_binding(_folder_og)
        folder_detail = _vod_folder_detail(guid, _client_of(request))
        if folder_detail is not None:
            return folder_detail
    if guid == T4_LIB_GUID or _t4_node(guid):
        if not _viewer_can_open_lib(request, guid):
            return JSONResponse({"code": -6, "msg": "此媒体库不存在", "data": None})
        # 直进 T4 库 guid 却无启用的 T4 源：库不存在，绝不实例化 T4 运行时（共存契约）
        if guid == T4_LIB_GUID and not _t4_sources():
            return JSONResponse({"code": -6, "msg": "T4 library unavailable",
                                 "data": None})
        if guid == T4_LIB_GUID:
            data = inj._base_item(guid=guid, type="MediaDB", title=T4_LIB_TITLE,
                                  ancestor_guid="", ancestor_name="", ancestor_category="",
                                  can_play=0, play_item_guid="", play_error="", logic_type=0)
        else:
            node = _t4_node(guid)
            try:
                _get_t4_browser().source(node["source_id"])
            except t4.T4Error as exc:
                return JSONResponse({"code": -1, "msg": str(exc), "data": None},
                                    status_code=502)
            data = _get_t4_browser().card(guid)
        return JSONResponse({"code": 0, "msg": "", "data":
                             clientmod.normalize_detail(data, _client_of(request))})
    error = await _load_t4_detail(guid, request)
    if error is not None:
        return error
    client = _client_of(request)
    # 单源独立媒体库根节点
    sscope = standalone_source_of(guid)
    if sscope is not None and \
            any(s["id"] == sscope for s in standalone_sources_active()):
        src = next((s for s in config.all_sources() if s["id"] == sscope), {})
        _pool = list(catalogmod.CATALOG_CATEGORIES)
        if features.ADULT and src.get("adult"):
            _pool = _pool + [(catalogmod.ADULT_CAT, "", "")]
        n = sum(catalog.total(c, sscope) for c, _, _ in _pool)
        data = inj._base_item(
            guid=guid, type="MediaDB", title=standalone_lib_name(src),
            can_play=1, number_of_episodes=n, local_number_of_episodes=n,
            ancestor_guid="", ancestor_name="", ancestor_category="",
            poster="", logic_type=0)
        data["play_item_guid"] = ""
        data["play_error"] = ""
        return JSONResponse({"code": 0, "msg": "", "data": data})
    # TVBox 加固源专区库根节点
    # 小雅分类库：库根节点 + 影片详情
    # 库内分类目录 / 「全部资源」入口的根节点（App 进入目录会请求 item/<guid>）。
    _fk = fine_lib_key(guid)
    if _fk:
        _is_all = _fk.startswith("__all__:")
        _cc = _fk[len("__all__:"):] if _is_all else _fk
        _n = catalog.total(_cc)
        # Web folder 页按 item.type 判定页面形状：MediaDB 会被当库根路由回退
        # 首页（点分类跳首页的真因）。目录入口与资源目录卡同形状 Directory。
        _coarse = _cc if _is_all else catalogmod.catalog.fine_coarse(_fk)
        _libg = CATALOG_LIB_GUIDS.get(_coarse, "")
        data = inj._base_item(
            guid=guid, type="Directory",
            title="全部资源" if _is_all else catalogmod.catalog.fine_title(_fk),
            can_play=0, number_of_episodes=_n, local_number_of_episodes=_n,
            ancestor_guid=_libg, ancestor_name=catalogmod.catalog_title(_coarse),
            ancestor_category=catalogmod.catalog_mdb(_coarse),
            parent_guid=_libg, parent_title=catalogmod.catalog_title(_coarse),
            poster="", logic_type=0)
        data["play_item_guid"] = ""
        data["play_error"] = ""
        return JSONResponse({"code": 0, "msg": "",
                             "data": clientmod.normalize_detail(data, client)})
    # 海量库根节点
    if guid in CATALOG_GUID_CAT:
        ccat = CATALOG_GUID_CAT[guid]
        n = catalog.total(ccat)
        data = inj._base_item(
            guid=guid, type="MediaDB", title=catalogmod.catalog_title(ccat),
            can_play=1, number_of_episodes=n, local_number_of_episodes=n,
            ancestor_guid="", ancestor_name="", ancestor_category="",
            poster="", logic_type=0)
        data["play_item_guid"] = ""
        data["play_error"] = ""
        return JSONResponse({"code": 0, "msg": "", "data": data})
    # 榜单虚拟媒体库根节点（进入媒体库时前端会请求 item/<库guid>）。
    # 必须在透传前拦截，否则官方后端返回 -6，页面提示「此媒体库不存在」。
    if guid in CHART_GUID_CAT or is_hot_guid(guid):
        cat = CHART_GUID_CAT.get(guid) or \
            HOT_GUID_CAT.get(guid) or ("tv" if guid == HOT_LEGACY_GUID else "movie")
        n = len(chart_cache.items(cat))
        data = inj._base_item(
            guid=guid, type="MediaDB", title=chartmod.chart_cat_title(cat),
            can_play=1, number_of_episodes=n, local_number_of_episodes=n,
            ancestor_guid="", ancestor_name="", ancestor_category="",
            poster="", logic_type=0)
        data["play_item_guid"] = ""
        data["play_error"] = ""
        return JSONResponse({"code": 0, "msg": "", "data": data})
    # 榜单条目：按需用片名搜源解析；成功后复用标准详情，失败返回“暂无片源”。
    if chart_cache.is_chart_guid(guid):
        meta = chart_cache.get_guid(guid) or {}
        bound = store.get_title_by_guid(guid)
        # 只有“快源+全源均无源(dead)”才在冷却内跳过；快源未命中/匹配中仍尝试，
        # 保证热门片进详情页时后台尽快完成绑定。
        if bound is None and _chart_cooldown_left(guid) <= 0:
            # 详情接口也不能把用户卡在海报墙：后台搜源 + 极短窗口，超时先返回
            # 可播骨架（play/info/stream/preset 会在播放页内继续等待同一任务）。
            fut = start_resolve_chart(guid)
            _PENDING_MEDIA_CHART[media_guid(guid)] = guid
            if fut is not None:
                try:
                    await asyncio.wait_for(asyncio.shield(fut), timeout=0.12)
                except asyncio.TimeoutError:
                    pass
            bound = store.get_title_by_guid(guid)
        if bound is not None:
            data = inj.detail_item(bound)
            _apply_marks(data)
            # 用榜单的优质海报/评分/简介覆盖资源站元数据；若 TMDB 已提供真实
            # 横版 backdrop，则不再用竖版榜单海报覆盖横幅（海报 posters 仍优先榜单）。
            _has_tmdb_backdrop = False
            try:
                import tmdb
                _tm0 = tmdb.enrich(bound) if tmdb.enabled() else None
                _has_tmdb_backdrop = bool(_tm0 and _tm0.get("backdrop"))
            except Exception:
                pass
            if meta.get("cover"):
                for k in (("posters",) if _has_tmdb_backdrop
                          else ("backdrops", "posters")):
                    if data.get(k):
                        data[k] = inj._poster(meta["cover"])
            if meta.get("rating"):
                data["vote_average"] = str(meta["rating"])
            if meta.get("desc") and not data.get("overview"):
                data["overview"] = meta["desc"]
            return JSONResponse({"code": 0, "msg": "",
                                 "data": clientmod.normalize_detail(data, client)})
        cat = meta.get("cat", "tv")
        # 只有“快源+全源均无源(dead)”才对详情标记失败；快源未命中仍可进播放页占位。
        failed = _CHART_FAIL_LEVEL.get(guid) == "dead" \
            and _chart_cooldown_left(guid) > 0
        data = inj._base_item(
            guid=guid,
            type="Movie" if cat == "movie" else "TV",
            title=meta.get("title", ""), can_play=0 if failed else 1,
            ancestor_guid=CHART_LIB_GUIDS.get(cat, ""),
            ancestor_name=chartmod.chart_cat_title(cat),
            ancestor_category=chartmod.chart_cat_mdb(cat),
            poster=meta.get("cover", ""), logic_type=0)
        # 匹配中：标记可播，让前端能立刻进入播放页；真正失败在播放页内给出提示。
        data["play_item_guid"] = guid if not failed else ""
        if failed:
            data["play_error"] = "暂无在线片源"
            data["overview"] = (meta.get("desc") or
                                "暂未在内置资源站找到可播片源，可过段时间再试，或用顶部搜索同名资源。")
        else:
            data["play_error"] = ""
            data["overview"] = meta.get("desc") or data.get("overview", "")
        data["vote_average"] = str(meta.get("rating") or "0")
        data["release_date"] = meta.get("year") or ""
        data["air_date"] = meta.get("year") or ""
        _apply_marks(data)
        return JSONResponse({"code": 0, "msg": "",
                             "data": clientmod.normalize_detail(data, client)})
    # 伪造的 Season / Episode 节点
    if store.get_episode(guid):
        ep = store.get_episode(guid)
        data = inj.episode_item(ep)
        _apply_marks(data)
        return JSONResponse({"code": 0, "msg": "",
                             "data": clientmod.normalize_detail(data, client)})
    season = store.get_season(guid)
    if season:
        tv = season["online_guid"]
        brief = store.get_title_by_guid(tv) or _play_brief(tv)
        data = inj.season_item(brief, dict(season, guid=guid))
        return JSONResponse({"code": 0, "msg": "",
                             "data": clientmod.normalize_detail(data, client)})
    brief = store.get_title_by_guid(guid)
    catalog_fallback = False
    if not brief:
        # 独立库/榜单列表卡由 catalog brief 直接造卡，从未进 store；红果等库片
        # 既非 chart guid 也无 folder 前缀 → 官方后端不认识（code=5000）。这里
        # 纯本地零网络兜底：落库 + 构造详情，并【非阻塞】触发线路墙绑定，
        # 绝不 await 搜索拖慢详情；找不到才走官方透传。
        cb = _remember_catalog_brief(guid)
        if not cb:
            return await forward_upstream(request)
        catalog_fallback = True
        brief = store.get_title_by_guid(guid) or cb
        try:
            _start_folder_bind(guid)
        except Exception:  # noqa: BLE001
            pass
    # store 里的 brief 往往来自搜索聚合、不带库归属；补齐后详情页才能按
    # 「热门四库/海量四库优先豆瓣图」取封面（纯本地反查，零网络，只补展示
    # 身份字段，不改 guid/线路/播放链）。
    if brief and not (brief.get("chart") or brief.get("catalog_scope")):
        try:
            _inherit_lib_identity(guid, brief)
        except Exception:  # noqa: BLE001
            pass
    # 缺封面自愈（#147）：详情页刷新时就地重刮一次；仍受 30 分钟负缓存
    # 与 1.2s 预算约束，慢源拖不住详情首屏。
    if brief and not str(brief.get("poster") or "").strip() \
            and brief.get("catalog_source") and brief.get("online_id"):
        try:
            catalog.schedule_heal([brief], limit=1)
        except Exception:  # noqa: BLE001
            pass
    data = inj.detail_item(brief)
    if catalog_fallback and not (brief.get("lines") or {}):
        # 冷片：目录命中但尚无线路，诚实告知不可播，绑定完成后再刷新。
        data["can_play"] = 0
        data["play_item_guid"] = ""
        data["play_error"] = "暂无在线片源"
    _apply_marks(data)
    return JSONResponse({"code": 0, "msg": "",
                         "data": clientmod.normalize_detail(data, client)})


@app.get("/v/api/v1/season/list/{guid}")
async def season_list_route(guid: str, request: Request):
    # TVBox 二级线路文件夹（fnmedia-line-folder:...）：它是「按线路聚合」的目录，
    # 不是原生季。官方后端不认识该 guid，透传会 invalid sign → 客户端「加载失败」。
    # 本地返回单个合成季卡（原生 CMS 包装形状），让客户端继续用 episode/list 渲染集。
    if _parse_line_folder_guid(guid):
        _og = _parse_line_folder_guid(guid)
        _brief = store.get_title_by_guid(_og)
        _title = (_brief or chart_cache.get_guid(_og) or
                  catalog.find_brief_by_guid(_og) or {}).get("title", "")
        _sg = _line_season_guid(_og, "", 1)
        rows = [inj._base_item(
            guid=_sg, type="Season", title="第1季",
            parent_guid=_line_item_guid(_og, "", 0) if _brief else guid,
            parent_title=_title, tv_title=_title,
            ancestor_guid=_line_folder_guid(_og), ancestor_name=_title,
            ancestor_category="TV" if (_brief and inj.is_tv(_brief)) else "Movie",
            season_number=1,
            number_of_episodes=_line_episode_count(_og, "") if _brief else 0,
            can_play=None, poster="")]
        return JSONResponse({"code": 0, "msg": "",
                             "data": clientmod.normalize_cards(rows, _client_of(request))})
    error = await _load_t4_detail(guid, request)
    if error is not None:
        return error
    parsed_line = _parse_line_item_guid(guid) or _parse_line_season_guid(guid)
    fixed_line = parsed_line[1] if parsed_line else None
    fixed_season = parsed_line[2] if parsed_line else 1
    if parsed_line:
        guid = parsed_line[0]
    brief = _play_brief(guid)
    # 基础季 guid（season_guid(og) 的 md5）是本地身份，官方后端不认识：透传会
    # invalid sign → Web 播放页 404 → 3 秒后自动回首页（GitHub #140）。反查出
    # 影片后本地出季卡，Web/App 的选集链不再落到官方后端。
    if not brief:
        _season = store.get_season(guid)
        if _season:
            guid = _season.get("online_guid") or guid
            fixed_season = int(_season.get("season") or fixed_season or 1)
            brief = _play_brief(guid)
    _tv_ok = bool(brief and inj.is_tv(brief))
    if not brief or not _tv_ok:
        return await forward_upstream(request)
    client = _client_of(request)
    rows = inj.season_list(brief)
    if fixed_line:
        for row in rows:
            try:
                sn = int(row.get("season_number") or fixed_season or 1)
            except (TypeError, ValueError):
                sn = 1
            row["guid"] = _line_season_guid(guid, fixed_line, sn)
            row["parent_guid"] = _line_item_guid(guid, fixed_line, 0)
            # 季卡自报季号：集卡/播放页都以它做「第 N 季/第 N 集」高亮，
            # 基础数据缺 season 时（store 里记 0）曾出现季卡说第 1 季、集卡说
            # 「特别内容」的错位，Web 选集高亮因此对不上当前集。
            row["season_number"] = sn
    # 固定线路季卡集数报真实集数：App 选集入口以季卡集数>0 判定是否拉
    # episode/list；报 0/null 时 App 不拉集列表→右下无选集（真机实测：CMS 基础
    # 路径报真实集数有选集，固定线路报 0 无选集）。小雅用绑定网盘集数兜底。
    if fixed_line and rows:
        _real_n = _line_episode_count(guid, fixed_line)
        if _real_n:
            for row in rows:
                row["number_of_episodes"] = _real_n
    # 飞牛 Web 对 can_play=null / 集数 0 的“合成包装季”不渲染选集入口（拉完
    # season/list 后不再请求 episode/list），表现为剧集不显示、无法切集；而 App/TV
    # 依赖原生 CMS 包装形状（null/0，由其自行统计），给真实集数反而隐藏集列表。
    # 故仅对 Web 端把季卡补成可播放 + 真实集数，纯展示层差异，不改任何播放/选线策略。
    if client.kind == clientmod.WEB:
        for row in rows:
            row["can_play"] = 1
            if not row.get("number_of_episodes"):
                if fixed_line:
                    row["number_of_episodes"] = _line_episode_count(guid, fixed_line)
                else:
                    try:
                        row["number_of_episodes"] = len(
                            store.tv_episode_guids(guid, regular_only=True))
                    except Exception:
                        pass
                # 从未播放过的本地剧集没有集索引：用 brief 首线的集数兜底，
                # 否则季卡集数=0，Web 播放页不渲染选集（只剩空播放器）。
                if not row.get("number_of_episodes") and brief:
                    try:
                        row["number_of_episodes"] = len(
                            _brief_line_episodes(brief, store.best_line(guid)))
                    except Exception:
                        pass
    return JSONResponse({"code": 0, "msg": "",
                         "data": clientmod.normalize_cards(rows, client)})


@app.get("/v/api/v1/episode/list/{guid}")
async def episode_list_route(guid: str, request: Request):
    # guid 可能是伪造的 season guid、固定线路卡/线路季 guid，也可能是 tv guid
    parsed_item = _parse_line_item_parts(guid)
    parsed_season = _parse_line_season_guid(guid)
    parsed_line = (parsed_item[:3] if parsed_item else parsed_season)
    fixed_line = parsed_line[1] if parsed_line else None
    _force_bound = False
    if not fixed_line:
        # App 选集菜单用基础季 guid（md5）拉集列表，不带线路；若该影片刚以
        # 指定线路播放过，把集列表锁回该线路，否则点任意集会落回 CMS 竞速。
        for _og, _ln in list(_FIXED_LINE_CTX.items()):
            for _sn in (1, 2, 3, 4):
                if season_guid(_og, _sn) == guid:
                    fixed_line, fixed_season, _force_bound = _ln, _sn, True
                    guid = _og
                    break
            if fixed_line:
                break
    fixed_season = (parsed_item[3] if parsed_item and parsed_item[3]
                    else parsed_season[2] if parsed_season else None)
    if parsed_line:
        guid = parsed_line[0]
    season = store.get_season(guid)
    tv = season["online_guid"] if season else None
    if not tv:
        brief = _play_brief(guid)
        _tv_ok = bool(brief and inj.is_tv(brief))
        if brief and _tv_ok:
            tv = guid
    if not tv:
        return await forward_upstream(request)
    error = await _load_t4_detail(tv, request)
    if error is not None:
        return error
    client = _client_of(request)
    season_number = season["season"] if season else fixed_season
    # titles.json 可能被 4MB 裁剪淘汰净盘-only 剧的 brief；用 _play_brief 兜底
    # （catalog/chart/folders 快照），否则 episode_list 拿空 brief 出 0 集→无选集。
    rows = inj.episode_list(_play_brief(tv), season_number)
    # 小雅/净盘-only 剧的 brief 可能无 CMS lines（titles 裁剪或纯网盘绑定），
    # inj.episode_list 出 0 集→App 无选集。改用已绑定的网盘真实集列表兜底，
    # 集号/季号以绑定文件为准；下方 fixed_line 循环再统一换成带线路 guid。
    if fixed_line and _is_xiaoya_line_name(fixed_line) and (not rows or _force_bound):
        _bound = (_XIAOYA_MAN_EPS.get(tv) or (0, []))[1]
        rows = []
        for i, e in enumerate(_bound):
            sn = int(e.get("season") or 1)
            if season_number and sn != int(season_number):
                continue
            eg = _xiaoya_episode_guid(tv, i, sn)
            rows.append(inj._base_item(
                guid=eg, type="Episode",
                title=e.get("ep_title") or e.get("title") or f"第{i+1}集",
                parent_guid=season_guid(tv, sn),
                parent_title=inj.season_title(sn),
                tv_title=(_play_brief(tv).get("title") or ""),
                season_number=sn,
                episode_number=int(e.get("number") or (i + 1)),
                number_of_seasons=1, can_play=1, poster="",
                media_guid=ep_media_guid(eg), video_guid=ep_video_guid(eg),
                audio_guid="", subtitle_guid=""))
            rows[-1]["_fnm_ep_idx"] = i
    if fixed_line:
        line_season = _line_season_guid(tv, fixed_line, season_number or 1)
        for _i, row in enumerate(rows):
            ep_g = row.get("guid")
            if ep_g:
                # 集 index 必须与 media_guid/选集枚举序一致：episode_number-1
                # 在非常规集号（特别篇/跳号）或多季过滤后会错位播错集。
                ep_index = row.pop("_fnm_ep_idx", _i)
                if _is_xiaoya_line_name(fixed_line):
                    row["guid"] = _line_item_guid(
                        tv, fixed_line, ep_index, int(season_number or 1),
                        episode=True)
                    # episode/list 直接消费 media_guid 时也必须可冷启动反查；
                    # 用 inj 返回的真实集 guid，避免多季/非常规集号再猜一次。
                    _xiaoya_register_media(tv, ep_index, int(season_number or 1), ep_g)
                else:
                    # 集卡必须带 episode 标记：item/<guid> 要回 Episode 形状，
                    # 否则 Web 集页类型守卫把用户 replace 回首页（#140）。
                    row["guid"] = _line_item_guid(
                        tv, fixed_line, ep_index, int(season_number or 1),
                        episode=True)
                row["media_guid"] = ep_media_guid(ep_g, fixed_line)
                row["video_guid"] = ep_video_guid(ep_g, fixed_line)
                row["parent_guid"] = line_season
                # 集卡季号与季卡（season_number or 1）对齐，避免播放页
                # 「第 N 季」显示成「特别内容」。
                row["season_number"] = int(season_number or 1)
    return JSONResponse({"code": 0, "msg": "",
                         "data": clientmod.normalize_cards(rows, client)})


@app.get("/v/api/v1/stream/list/{guid}")
async def stream_list(guid: str, request: Request):
    return await _stream_list_impl(guid, request)


@app.post("/v/api/v1/stream/list")
async def stream_list_post(request: Request):
    try:
        body = await request.json()
    except Exception:
        body = {}
    guid = str(body.get("guid") or body.get("item_guid") or "")
    if not guid:
        return await forward_upstream(request)
    return await _stream_list_impl(guid, request)


def _relay_absolute_ts_on() -> bool:
    """iOS relay 是否保留源绝对时间轴（进度条显示全片位置）。

    默认开启；FNMEDIA_RELAY_ABSOLUTE_TS=0 可回退到旧的零基时间轴。"""
    try:
        return str(os.environ.get("FNMEDIA_RELAY_ABSOLUTE_TS", "1")).strip() != "0"
    except Exception:  # noqa: BLE001
        return True


def _relay_job_media_end(j: dict) -> float:
    """只返回实际Cluster索引到的时间，绝不用资料duration虚构覆盖范围。"""
    end = float(j.get("media_end") or 0)
    if (j.get("proc") is not None and j["proc"].returncode == 0
            and not j.get("index_finalized") and _relay_has_media(j)):
        _mkv_update_index(j)
        end = float(j.get("media_end") or 0)
    return end


def _relay_covering_job(target: dict, resume: int) -> dict | None:
    """仅复用已索引覆盖新续播点的同集同线任务，不凭空承诺未下载区域。"""
    if resume <= 0:
        return None
    base_key = _relay_key(dict(target, _relay_start=0))
    candidates = []
    for j in _RELAY_JOBS.values():
        if j.get("base_key") != base_key:
            continue
        start = int(j.get("start") or 0)
        if start > resume:
            continue
        active_index = bool(j.get("cues"))
        completed_index = (j.get("proc") is not None
                           and j["proc"].returncode == 0 and _relay_has_media(j))
        end = _relay_job_media_end(j)
        if (active_index or completed_index) and start <= resume <= end:
            candidates.append((start, end, j))
    if not candidates:
        return None
    # 优先离续播点最近的较早任务，减少播放器的向后seek距离。
    return max(candidates, key=lambda row: (row[0], row[1]))[2]


def _ios_relay_job_for(target: dict, request: Request = None) -> tuple[dict, int, str]:
    """返回实际job、resume和资源key；别名与full回退共享同一URL代际。"""
    resume = int(target.get("_relay_start") or 0)
    if not resume and request is not None:
        resume = _ios_resume_seconds(target, request)
    resume_key = _relay_key(dict(target, _relay_start=resume))
    full_key = _RELAY_RESUME_FALLBACK.get(resume_key)
    if full_key:
        return _RELAY_JOBS.get(full_key) or {}, 0, full_key
    alias = _RELAY_REUSE_ALIAS.get(resume_key)
    if alias:
        actual_key, actual_start = alias
        actual_full = _RELAY_RESUME_FALLBACK.get(actual_key)
        if actual_full:
            return _RELAY_JOBS.get(actual_full) or {}, 0, actual_full
        return _RELAY_JOBS.get(actual_key) or {}, actual_start, actual_key
    exact = _RELAY_JOBS.get(resume_key)
    if exact is not None:
        return exact, resume, resume_key
    covering = _relay_covering_job(target, resume)
    if covering is not None:
        actual_start = int(covering.get("start") or 0)
        _RELAY_REUSE_ALIAS[resume_key] = (covering["key"], actual_start)
        return covering, actual_start, covering["key"]
    return {}, resume, resume_key


def _relay_url_identity(mg: str, line: object, index: object,
                        start: object, season: object = None) -> str:
    """代际账本的键只由 relay URL 的 query 身份决定，与解析出的 target 无关。
    mint 与 play 都从这里派生，故"同一 URL 同一代际"是构造性事实。"""
    raw = "|".join([str(mg or ""), str(line or ""), str(int(index or 0)),
                    "start:%d" % int(start or 0), "season:%d" % int(season or 0)])
    return "url:" + hashlib.md5(raw.encode()).hexdigest()


def _relay_reserve_generation(identity: str, alias_key: str = "") -> str:
    """按 URL 身份预留代际；alias_key（旧 _relay_key）保留同值，兼容进程内预热。"""
    generation = (_RELAY_RESERVED_GENERATION.get(identity)
                  or (_RELAY_RESERVED_GENERATION.get(alias_key) if alias_key else "")
                  or os.urandom(8).hex())
    _RELAY_RESERVED_GENERATION[identity] = generation
    if alias_key:
        _RELAY_RESERVED_GENERATION[alias_key] = generation
    return generation


def _ios_relay_url_identity(target: dict, request: Request = None,
                            identity_of=None) -> tuple[int, str]:
    """把fncache资源代际放进URL；job尚未创建时预留，创建后保持不变。
    identity_of(resume) 只接受 URL 身份；缺省时退回 _relay_key（旧行为）。"""
    j, resume, key = _ios_relay_job_for(target, request)
    generation = str(j.get("generation") or "")
    identity = identity_of(resume) if callable(identity_of) else ""
    if not generation and identity:
        # mint 与 play 的 resume 来源不同会派生不同 key；按 URL 身份找到在跑 job，
        # 直接复用它的代际，绝不另发新号（否则同一链接必 410）。
        live = _RELAY_JOBS.get(_RELAY_JOB_IDENTITY.get(identity, ""))
        if live is not None:
            generation = str(live.get("generation") or "")
    if not generation:
        if identity:
            generation = _relay_reserve_generation(identity, alias_key=key)
        else:
            generation = _relay_reserve_generation(key)
    elif identity:
        # 预热任务创建 job 时 target 还没有 URL 身份（_relay_gid 只在 play 路由塞），
        # job 自带一个号。这里把身份绑到该 job：play 按身份找回在跑 job 并复用代际，
        # 而不是往预留表里塞号（预留被消费后旧链接必 410，既有 13 例明确禁止）。
        _relay_bind_identity(identity, str(j.get("key") or key))
    return resume, generation


def _relay_timeline_start(j: dict) -> float:
    """零基MKV的实际源起点；输入-ss可能落在请求点之前的关键帧。"""
    if not j or not j.get("zero_based"):
        return 0.0
    try:
        return max(0.0, float(j.get("timeline_start", j.get("start")) or 0))
    except (TypeError, ValueError, OverflowError):
        return max(0.0, float(j.get("start") or 0))


def _ios_relay_duration(target: dict | None, brief: dict,
                        request: Request = None) -> int:
    """返回实际MKV时间轴时长；零基续播片段只包含全片的剩余部分。"""
    timeline_start = 0.0
    if target:
        try:
            j, resume, _key = _ios_relay_job_for(target, request)
            timeline_start = (_relay_timeline_start(j) if j.get("zero_based")
                              else (float(resume) if not j else 0.0))
            if target.get("t4"):
                timeline_start = 0  # T4仍播放自己的全时间轴HLS会话。
            if (j.get("duration_source") != "brief"
                    and float(j.get("duration") or 0) > 0):
                return int(round(max(0.0, float(j["duration"]) - timeline_start)))
            playlist_duration = _relay_duration_fallback(target)
            if playlist_duration > 0:
                return int(round(max(0.0, playlist_duration - timeline_start)))
        except Exception:  # noqa: BLE001
            pass
    runtime = (brief or {}).get("runtime")
    try:
        base = int(float(runtime) * 60) if runtime else 0
        return int(round(max(0.0, base - timeline_start)))
    except (TypeError, ValueError):
        return 0


def _ios_zero_timeline_play_info(info: dict, target: dict,
                                 request: Request) -> dict:
    """把全片历史进度转换为实际零基MKV的播放位置与剩余时间轴。"""
    if not info or _client_of(request).kind != clientmod.IOS or not target:
        return info
    try:
        if not _guess_wrapper(target)[1] or target.get("t4"):
            # T4 play/play使用自己的HLS会话，不经过MKV relay，保持全片历史语义。
            return info
        j, resume, _key = _ios_relay_job_for(target, request)
        start = (_relay_timeline_start(j) if j.get("zero_based")
                 else (float(resume) if not j else 0.0))
        item = info.get("item") if isinstance(info.get("item"), dict) else {}
        global_ts = int(float(info.get("ts") or item.get("watched_ts")
                              or item.get("ts") or 0))
        relative_ts = max(0, int(round(global_ts - start)))
        info["ts"] = relative_ts
        if item:
            item["ts"] = relative_ts
            item["watched_ts"] = relative_ts
            duration = _ios_relay_duration(
                target, {"runtime": item.get("runtime")}, request)
            if duration > 0:
                item["duration"] = duration
                item["runtime"] = max(1, int(duration / 60))
    except Exception:
        _log.info("iOS zero-based play/info mapping failed", exc_info=True)
    return info


def _apply_ios_relay_metadata(sl: dict, brief: dict, target: dict = None,
                              request: Request = None):
    """把 HLS 虚拟流统一描述为 relay 实际交付的 MKV 文件。

    duration 优先取当前 line/index 的真实媒体清单或 relay 探测结果，size 仅用于
    客户端判可播和稳定 Range 估算，绝不参与时间轴换算。两个 stream 入口必须共用
    同一 duration/size 规则。
    """
    duration = _ios_relay_duration(target, brief, request)
    relay_job, resume, _key = (_ios_relay_job_for(target, request)
                               if target else ({}, 0, ""))
    videos = sl.get("video_streams") or []
    for v in videos:
        v["wrapper"] = "MKV"
        if duration:
            v["duration"] = duration
        if not v.get("duration"):
            v["duration"] = 5400
    estimated_duration = (videos[0].get("duration") if videos else 0) or 5400
    # 零基duration已经是remaining，不能再减一次resume；旧绝对时间轴job才需要扣start。
    estimated_size = int(relay_job.get("size_est") or 0)
    if not estimated_size:
        size_duration = (estimated_duration
                         if not (target and target.get("t4")) and
                         (not relay_job or relay_job.get("zero_based"))
                         else max(0, estimated_duration - resume))
        estimated_size = int(size_duration * 4_000_000 / 8)
    for f in sl.get("files") or []:
        file_name = (brief.get("title") or "video").replace("/", "_") + ".mkv"
        parent = str(f.get("path") or "在线/video.m3u8").rsplit("/", 1)[0]
        f["file_name"] = file_name
        # iOS 按 file_stream.path 建缓存/识别实际交付格式；不能只改展示文件名，
        # 否则 wrapper/file_name 都是 MKV，path 却仍把播放器导向 HLS。
        f["path"] = parent + "/" + file_name
        if not f.get("size"):
            f["size"] = estimated_size


async def _stream_list_impl(guid: str, request: Request):
    error = await _load_t4_detail(guid, request)
    if error is not None:
        return error
    # TVBox 固定线路卡：按 guid 中携带的影片/线路/集序号返回流容器。
    fixed = _fixed_media_target(guid, request)
    if fixed is not None:
        try:
            request.state.live_line = str(fixed.get("line") or "")
        except Exception:  # noqa: BLE001
            pass
    if _fixed_line_rejected(guid, request, fixed):
        return _fixed_line_error_response(request.query_params.get("line", ""))
    if fixed is not None:
        brief = _play_brief(fixed["online_guid"])
        try:
            request.state.live_title = str(
                brief.get("ep_title") or brief.get("title") or "")
        except Exception:  # noqa: BLE001
            pass
        ep_guids = store.tv_episode_guids(fixed["online_guid"], regular_only=True) \
            if inj.is_tv(brief) else []
        ep = store.get_episode(ep_guids[fixed["index"]]) if ep_guids and fixed["index"] < len(ep_guids) else None
        if ep is not None:
            sl = inj.episode_stream_list(ep)
        else:
            # brief 可能来自目录墙兜底（titles.json 已裁剪），inj.stream_list 需要
            # guid；缺 guid 时补固定卡 online_guid，绝不抛 KeyError 500 让 App 回退竞速。
            sl = inj.stream_list(brief if brief.get("guid")
                                 else {**brief, "guid": fixed["online_guid"]})
        target = fixed
        # 所有固定线路的流容器都必须与 _vod_play_info 使用同一组带线路
        # media/video guid。旧实现仅 PanSou 特判，普通 CMS 仍回基础影片 guid，
        # 播放器匹配不到当前流时可能把其它质量项（含网盘）误标为当前线路。
        _p_og = fixed.get("online_guid", "")
        _p_idx = int(fixed.get("index", 0) or 0)
        _p_line = fixed.get("line", "")
        if _is_pansou_line_name(_p_line):
            # PanSou 是虚拟手动线，需登记哈希 guid 反查以触发搜索/转存。
            _pansou_register_media(_p_og, _p_idx)
        _p_eg = fixed.get("ep_guid") or episode_guid(_p_og, "", _p_idx)
        _p_mg = ep_media_guid(_p_eg, _p_line)
        _p_vg = ep_video_guid(_p_eg, _p_line)
        for _f in sl.get("files") or []:
            _f["guid"] = _p_mg
        for _v in sl.get("video_streams") or []:
            _v["guid"] = _p_vg
            _v["media_guid"] = _p_mg
        if _is_xiaoya_line_name(_p_line):
            # 小雅是直连文件（MP4/MKV），绝非 HLS。必须返回直连文件元数据（真实
            # wrapper/size/扩展名、play_link 指向 /direct），否则播放器按 CMS 的
            # HLS(.m3u8) 元数据去解析直连文件字节，Web/App 均「播放出错」。
            # 与分类库 _xlib_stream_payload 同构。
            _xy_title = brief.get("title", "") or "小雅资源"
            _xy_ext, _xy_wrap, _xy_size = _xiaoya_file_meta(fixed)
            _xy_fname = _xy_title + _xy_ext
            _xy_dur = 0
            if brief.get("runtime"):
                try:
                    _xy_dur = int(float(brief["runtime"]) * 60)
                except (TypeError, ValueError):
                    pass
            _xy_res = "2160p" if ("2160" in _xy_title or "4K" in _xy_title.upper()) else "1080p"
            _xy_q = urllib.parse.urlencode({
                "line": _p_line, "index": _p_idx,
                "season": int(fixed.get("season", 1) or 1)})
            sl = {
                "files": [{
                    "guid": _p_mg, "path": f"网盘/{_xy_fname}", "file_name": _xy_fname,
                    "size": _xy_size, "timestamp": 0, "type": 1, "sort_num": 0, "can_play": 1,
                    "play_error": "", "create_time": 0, "update_time": 0,
                    "parent_fv_guid": "", "progress_thumb_hash_dir": "",
                }],
                "video_streams": [{
                    "media_guid": _p_mg, "title": "", "guid": _p_vg,
                    "resolution_type": _xy_res, "color_range_type": "SDR",
                    "codec_name": "hevc", "codec_type": "video", "color_range": "tv",
                    "profile": "High", "index": 0, "width": 0, "height": 0,
                    "coded_width": 0, "coded_height": 0, "display_aspect_ratio": "16:9",
                    "pix_fmt": "yuv420p", "level": "40", "color_space": "",
                    "color_transfers": "", "color_primaries": "", "duration": _xy_dur,
                    "dv_profile": 0, "refs": 1, "r_frame_rate": "24 fps",
                    "avg_frame_rate": "24 fps", "bits_per_raw_sample": "8", "bps": 0,
                    "progressive": 1, "bit_depth": 8, "wrapper": _xy_wrap,
                    "create_time": 0, "update_time": 0, "rotation": 0, "ext1": 0,
                    "is_bluray": False,
                }],
                "audio_streams": [], "subtitle_streams": [],
                "play_link": f"{ONLINE_PREFIX}/{_p_mg}/direct?{_xy_q}",
                "qualities": [], "cloud_storage_info": None,
            }
            _xy_ready, _xy_meta, _xy_compat = await _xiaoya_prepare(fixed, request)
            _xiaoya_stream_contract(sl, _xy_ready, _xy_meta, _xy_compat, _p_mg)
            if (_client_of(request).kind == clientmod.IOS
                    and _xy_compat.get("mode") in ("audio", "video")):
                _relay_spawn_background(_xy_ready, request)
    else:
        ep = store.get_episode(guid)
        target = None
    if fixed is not None:
        pass
    elif ep:
        sl = inj.episode_stream_list(ep)
        target = store.get_episode_target(guid)
    else:
        brief = store.get_title_by_guid(guid)
        if not brief and chart_cache.is_chart_guid(guid):
            # 仅“快源+全源均无源(dead)”冷却内才透传官方后端；匹配中/快源未命中
            # 一律返回占位骨架，保证能进播放页并随后台绑定自动恢复。
            if _CHART_FAIL_LEVEL.get(guid) == "dead" \
                    and _chart_cooldown_left(guid) > 0:
                return await forward_upstream(request)
            # 打开详情/线路菜单也不能同步等搜源：启动后台匹配并立即返回占位线路，
            # 真正播放时 play/info/preset 会等待同一单飞任务。
            start_resolve_chart(guid)
            _PENDING_MEDIA_CHART[media_guid(guid)] = guid
            return JSONResponse({"code": 0, "msg": "",
                                 "data": _instant_stream_payload(media_guid(guid))})
        if not brief:
            brief = _play_brief(guid)
        if not brief:
            return await forward_upstream(request)
        sl = inj.stream_list(brief if brief.get("guid") else
                             {**brief, "guid": guid})
        if inj.is_tv(brief):
            # 标题播放键实际播放智能续播集，线路菜单也以该集为准
            egs = store.tv_episode_guids(guid, regular_only=True)
            if egs:
                resume_guid, _ = history.resume_episode(egs)
                target = store.get_episode_target(resume_guid)
        else:
            target = store.resolve_media_guid(media_guid(guid))
    if target and target.get("_xiaoya_manual"):
        target, _meta, _compat = await _xiaoya_prepare(target, request)
        _mg = (sl.get("video_streams") or [{}])[0].get("media_guid") or guid
        _xiaoya_stream_contract(sl, target, _meta, _compat, _mg)
        if _compat.get("mode") in ("audio", "video") \
                and _client_of(request).kind == clientmod.IOS:
            # 不兼容媒体必须走转码 relay：stream 阶段就预热 ffmpeg 索引，
            # 否则 media/range 首次请求才冷启动，起播多等 1~3 秒。
            try:
                _relay_spawn_background(target, request)
            except Exception:  # noqa: BLE001
                pass
        if _client_of(request).kind == clientmod.IOS and _compat.get("mode") in ("audio", "video"):
            _relay_spawn_background(target, request)
    quals = _qualities(target) if target else []
    if target and target.get("t4"):
        # Menus never start a media probe. Reuse an exact episode/line result.
        playback = _get_t4_service().cached_playback(target)
        metadata = _get_t4_media().metadata.cached(playback) if playback else None
        t4_metadata.apply(sl, playback.wrapper if playback else "", metadata)
    if quals:
        sl["video_streams"][0]["resolution_type"] = quals[0]["resolution"]
        sl["video_streams"][0]["bps"] = quals[0]["bitrate"]
        sl["qualities"] = quals
        sl["cloud_storage_info"] = None
    # 打开详情/线路菜单即后台预热默认线路播放列表（单飞，真正取 main 时并入）。
    # PanSou 是虚拟手动线，只在用户真正播放时才搜索转存，菜单阶段绝不预热。
    if target and not target.get("_pansou_manual") \
            and not target.get("_xiaoya_manual") \
            and not _is_pansou_line_name(target.get("line", "")) \
            and not _is_xiaoya_line_name(target.get("line", "")):
        try:
            _mg = (sl.get("video_streams") or [{}])[0].get("media_guid")
            if _mg:
                _warm_playlist(_mg, target, request)
        except Exception:
            pass
    if target is not None:
        try:
            request.state.live_line = str(target.get("line") or "")
            request.state.live_title = str(
                target.get("ep_title") or target.get("title") or "")
        except Exception:  # noqa: BLE001
            pass
        # 固定线路卡的入参 guid 是页面条目 fnmedia-line-item:...，不是播放
        # 媒体 guid。play_link 必须与 files/video_streams/play/info 使用同一个
        # 带线路 media guid，否则 iOS 在 stream 后因身份不匹配而不请求媒体地址。
        await _apply_hongguo_wrapper(target, request)
        _link_mg = _attach_stream_play_link(guid, sl, target, request, fixed)
        if _link_mg and _client_of(request).kind == clientmod.IOS \
                and _guess_wrapper(target)[1] \
                and not _is_xiaoya_line_name(target.get("line", "")):
            # iOS fncache relay：stream/list 与 stream POST 共用同一 MKV 元数据。
            _tb = store.get_title_by_guid(target.get("online_guid", "")) or {}
            _apply_ios_relay_metadata(sl, _tb, target, request)
            try:
                _relay_spawn_background(target, request)
            except Exception:  # noqa: BLE001
                pass
    return JSONResponse({"code": 0, "msg": "", "data": sl})


# ------------------------------------------------------- 收藏 / 已看（本地接管）

def _online_card_meta(guid: str) -> dict | None:
    """把一个在线 guid 解析成可用于收藏夹展示的元信息（不做网络请求）。"""
    brief = store.get_title_by_guid(guid)
    if brief:
        return {
            "title": inj._f(brief, "title"),
            "type": inj.fnos_type(brief),
            "poster": inj._f(brief, "poster"),
            "year": inj._f(brief, "year"),
            "remarks": inj._f(brief, "remarks"),
        }
    ep = store.get_episode(guid)
    if ep:
        return {"title": ep.get("ep_title") or "episode", "type": "Episode",
                "poster": "", "year": ""}
    meta = chart_cache.get_guid(guid) or {}
    if meta:
        return {"title": meta.get("title", ""),
                "type": "Movie" if meta.get("cat") == "movie" else "TV",
                "poster": meta.get("cover", ""), "year": meta.get("year", ""),
                "remarks": ""}
    return None


def _normalize_history_guid(guid: str) -> str:
    """把带线路身份的复合 guid 归一化为基础影片/集 guid，保证历史、收藏、已看
    都按原片身份记录，不按资源站拆分；非复合 guid 原样返回。"""
    if not isinstance(guid, str):
        return guid or ""
    parsed = _parse_line_item_guid(guid)
    if parsed:
        og, _line, index = parsed
        brief = store.get_title_by_guid(og)
        if brief and inj.is_tv(brief):
            return episode_guid(og, "", index)
        return og
    season = _parse_line_season_guid(guid)
    if season:
        return season_guid(season[0], season[2])
    return guid


def _is_online_item_guid(guid: str) -> bool:
    if not guid:
        return False
    if _parse_line_item_guid(guid) or _parse_line_season_guid(guid):
        return True
    if (guid in CATALOG_GUID_CAT or guid in CHART_GUID_CAT or is_hot_guid(guid)
            or standalone_source_of(guid) is not None):
        return False  # 媒体库根节点不可收藏
    if store.get_title_by_guid(guid) or store.get_episode(guid):
        return True
    if chart_cache.is_chart_guid(guid):
        return True
    return False


def _apply_marks(row: dict) -> dict:
    g = row.get("guid", "")
    if marks.is_favorite(g):
        row["is_favorite"] = 1
    if marks.is_watched(g):
        row["watched"] = 1
        row["is_watched"] = 1
        ts = marks.watched_ts(g)
        if ts:
            row["watched_ts"] = int(ts)
    return row


def _mark_extra(guid: str) -> dict:
    meta = _online_card_meta(guid) or {}
    return {
        "title": meta.get("title", ""), "type": meta.get("type", ""),
        "poster": meta.get("poster", ""), "year": meta.get("year", ""),
        "remarks": meta.get("remarks", ""),
    }


@app.put("/v/api/v1/item/favorite")
async def item_favorite_add(request: Request):
    try:
        body = json.loads(await request.body() or b"{}")
    except Exception:
        body = {}
    guid = (body.get("guid") or body.get("item_guid") or "").strip()
    if not _is_online_item_guid(guid):
        return await forward_upstream(request)
    base = _normalize_history_guid(guid)
    marks.add_favorite(base, _mark_extra(base))
    return JSONResponse({"code": 0, "msg": "", "data": {"guid": base}})


@app.delete("/v/api/v1/item/favorite")
async def item_favorite_del(request: Request):
    try:
        body = json.loads(await request.body() or b"{}")
    except Exception:
        body = {}
    guid = (body.get("guid") or body.get("item_guid") or "").strip()
    if not _is_online_item_guid(guid):
        return await forward_upstream(request)
    marks.remove_favorite(_normalize_history_guid(guid))
    return JSONResponse({"code": 0, "msg": "", "data": {"guid": guid}})


@app.post("/v/api/v1/item/watched")
async def item_watched_set(request: Request):
    try:
        body = json.loads(await request.body() or b"{}")
    except Exception:
        body = {}
    guid = (body.get("guid") or body.get("item_guid") or "").strip()
    # 允许显式取消（watched=0/is_watched=0）
    want = body.get("watched", body.get("is_watched", 1))
    try:
        want = int(want)
    except (TypeError, ValueError):
        want = 1
    if not _is_online_item_guid(guid):
        return await forward_upstream(request)
    base = _normalize_history_guid(guid)
    if want == 0:
        marks.remove_watched(base)
    else:
        marks.set_watched(base, _mark_extra(base))
    return JSONResponse({"code": 0, "msg": "", "data": {"guid": base}})


@app.delete("/v/api/v1/item/watched")
async def item_watched_del(request: Request):
    try:
        body = json.loads(await request.body() or b"{}")
    except Exception:
        body = {}
    guid = (body.get("guid") or body.get("item_guid") or "").strip()
    if not _is_online_item_guid(guid):
        return await forward_upstream(request)
    marks.remove_watched(_normalize_history_guid(guid))
    return JSONResponse({"code": 0, "msg": "", "data": {"guid": guid}})


def _favorite_card(rec: dict) -> dict | None:
    guid = rec.get("guid", "")
    brief = store.get_title_by_guid(guid)
    if brief:
        row = inj.search_item(brief)
        row["title"] = inj._f(brief, "title") + (
            f" ·{inj._f(brief, 'remarks')}" if inj._f(brief, "remarks") else "")
    elif chart_cache.is_chart_guid(guid):
        meta = chart_cache.get_guid(guid) or {}
        if not meta:
            return None
        row = chart_card(meta)
    else:
        return None  # 剧集子节点 / 已失效条目暂不在收藏夹展示
    _apply_marks(row)
    return row


@app.post("/v/api/v1/favorite/list")
async def favorite_list(request: Request):
    """收藏夹：合并官方本地收藏与本插件在线收藏，统一分页。"""
    try:
        body = json.loads(await request.body() or b"{}")
    except Exception:
        body = {}
    local = await forward_upstream(request)
    try:
        ldata = json.loads(local.body)
    except Exception:
        return local
    if not isinstance(ldata, dict):
        return local
    ldata.setdefault("data", {})
    if not isinstance(ldata["data"], dict):
        return local

    ftype = str(body.get("type") or "all")
    cards: list[dict] = []
    for rec in marks.favorite_records():
        row = _favorite_card(rec)
        if not row:
            continue
        if ftype in ("movie", "tv", "video", "other", "live"):
            t = (row.get("type") or "").lower()
            ok = (ftype == "movie" and t == "movie") or \
                 (ftype == "tv" and t in ("tv", "mix")) or \
                 (ftype in ("video", "other") and t not in ("movie", "tv", "mix"))
            if not ok:
                continue
        cards.append(row)

    official = (ldata["data"].get("list") or [])
    cards = clientmod.normalize_cards(cards, _client_of(request))
    merged = cards + list(official)
    page = max(1, int(body.get("page") or 1))
    page_size = max(1, int(body.get("page_size") or len(merged) or 50))
    start = (page - 1) * page_size
    ldata["data"]["total"] = len(merged)
    ldata["data"]["list"] = merged[start:start + page_size]
    ldata["code"] = 0
    ldata["msg"] = ""
    return JSONResponse(ldata)


def _ensure_resume_duration(info: dict) -> dict:
    """防止飞牛起播定位把有效 ts 钳成 0。

    飞牛 Web 起播用 ``e.ts > item.duration ? item.duration : e.ts`` 定位；
    在线片 item.duration 默认为 0（真实时长在 streamData 就绪后才覆盖），
    会把任何 ts>0 钳成 0，导致从头播放。这里在 duration=0 且有 ts 时给一个
    仅用于起播定位的兜底值，真实 video_stream.duration 随后仍会覆盖它。
    """
    try:
        ts = int(float(info.get("ts") or 0))
        item = info.get("item")
        if isinstance(item, dict) and ts > 0:
            dur = int(float(item.get("duration") or 0))
            if dur <= ts:
                # 留出余量，避免边界相等仍被判定 ts > duration
                item["duration"] = ts + 60
            # Web 读外层 ts；App/TV（Flutter）严格模型读 item.ts / item.watched_ts。
            # 三处续播点必须一致，否则移动端拿到 item.ts=0 会从头播放。
            item["ts"] = ts
            item["watched_ts"] = ts
            _dur = int(float(item.get("duration") or 0))
            if _dur > 0:
                item["runtime"] = max(1, int(_dur / 60))
    except (TypeError, ValueError):
        pass
    return info


def _online_play_info(guid: str, request: Request) -> dict | None:
    """对已绑定的在线标题（brief）构造原生播放 info。

    返回 None 表示该 guid 不属于在线标题（调用方应继续走榜单/上游分支）。
    与资源浏览页 open 深链共用，保证 /video 用的 guid 与播放器一致。
    """
    # 与 play/info 路由一致：先看该 guid 是否已是某个（动态解析出的）可播集
    ep = store.get_episode(guid)
    if ep:
        info = inj.episode_play_info(ep)
        rec0 = history.get(guid)
        if rec0:
            info["ts"] = rec0.get("ts", 0)
        return _ensure_resume_duration(info)
    brief = store.get_title_by_guid(guid)
    # store 缓存淘汰兜底：用历史快照重建（续播不再依赖易失的搜索缓存）
    snap_rec = history.get(guid)
    if not brief and snap_rec:
        brief, snap_ep = _history_from_snapshot(snap_rec)
        if brief is not None:
            info = (inj.episode_play_info(snap_ep) if snap_ep
                    else inj.play_info(brief))
            info["ts"] = snap_rec.get("ts", 0)
            return _ensure_resume_duration(info)
    if not brief:
        return None
    rec = history.get(guid)
    # 播放器常以影片级 online_guid 请求，但进度记在各集 guid 下。先找该剧名下
    # 最近交互的集级记录，用它的快照恢复到具体集与 ts（覆盖 store 剧集结构缺失
    # 或只有影片级旧记录的情况）。T4 剧集有独立的 resume 语义，跳过此兜底。
    if brief.get("locator", {}).get("kind") != "t4":
        latest_ep_rec = history.latest_episode_record(guid)
        # 最近一集已看完时不能优先停在其结尾；必须落入下面的
        # resume_episode，由全集历史统一选择下一集并从 0 秒起播。
        if latest_ep_rec and not history._finished(latest_ep_rec):
            _sb, _se = _history_from_snapshot(latest_ep_rec)
            if _se is not None:
                info = inj.episode_play_info(_se)
                info["ts"] = latest_ep_rec.get("ts", 0)
                return _ensure_resume_duration(info)
    if inj.is_tv(brief):
        ep_guids = store.tv_episode_guids(guid, regular_only=True)
        if ep_guids:
            # T4 远程剧集采用“回看最近交互”语义；普通 CMS 保持按集序续播
            t4_rewatch = brief.get("locator", {}).get("kind") == "t4"
            target_eg, resume_ts = history.resume_episode(
                ep_guids, latest_interaction=t4_rewatch)
            if target_eg:
                ep = store.get_episode(target_eg)
                if ep:
                    info = inj.episode_play_info(ep)
                    info["ts"] = resume_ts
                    return _ensure_resume_duration(info)
    info = inj.play_info(brief)
    if rec:
        info["ts"] = rec.get("ts", 0)
    return _ensure_resume_duration(info)


def _vod_play_info_from_snapshot(og: str, line: str, index: int,
                                 client, request: Request = None,
                                 season: int = 1) -> JSONResponse | None:
    """store 淘汰后，用历史快照为固定线路卡重建 play/info。

    快照按基础集 guid 存了当前集线路；这里尊重请求里显式的 line/index，
    只借快照里的 brief 元数据与 ts，不回注 store，避免污染完整缓存。
    """
    try:
        is_xiaoya = _is_xiaoya_line_name(line)
        fixed_season = max(1, int(season or 1)) if is_xiaoya else 1
        eg = (_xiaoya_episode_guid(og, index, fixed_season)
              if is_xiaoya else episode_guid(og, "", index))
        # 显式集与历史记录必须严格对应：其他集/影片级快照只能补元数据，
        # 绝不能把它的 ts 套到本集，否则手动下一集会从上一集结尾起播。
        same_ep_rec = history.get(eg)
        rec = same_ep_rec or history.get(og) or history.latest_episode_record(og)
        if not rec:
            return None
        brief, snap_ep = _history_from_snapshot(rec)
        if not brief or not snap_ep:
            return None
        snap_ep = dict(snap_ep)
        snap_ep["index"] = index
        snap_ep["episode_number"] = index + 1
        snap_ep["ep_title"] = f"第{index + 1}集"
        snap_ep["ep_guid"] = eg
        snap_ep["season"] = (fixed_season if is_xiaoya else
                             snap_ep.get("season") or 1)
        snap_ep["season_guid"] = season_guid(og, int(snap_ep.get("season") or 1))
        # 能从快照重建出 snap_ep（带集序号）即按剧集 Episode 处理；不能依赖
        # is_tv(brief)，因为快照只含当前集线路，_ep_count 会把连载剧误判成电影。
        if snap_ep.get("index") is not None:
            info = inj.episode_play_info(snap_ep)
            info["type"] = "Episode"
            info["guid"] = eg
            info["media_guid"] = ep_media_guid(eg, line)
            info["video_guid"] = ep_video_guid(eg, line)
            witem = info.get("item") or {}
            witem["guid"] = _line_item_guid(
                og, line, index, fixed_season if is_xiaoya else None)
            witem["parent_guid"] = _line_season_guid(
                og, line, int(snap_ep.get("season") or 1))
            witem["media_guid"] = ep_media_guid(eg, line)
            witem["video_guid"] = ep_video_guid(eg, line)
            # Web 与主分支同契约：outer guid/parent 也带固定线路身份，否则
            # /video/<outer guid> 再进 play/info 会丢线路、outer parent 拉
            # season/list 会落官方后端（invalid sign）→ 前端回首页。
            if getattr(client, "kind", "") == clientmod.WEB:
                _wsn = int(snap_ep.get("season") or 1)
                info["guid"] = witem["guid"]
                info["parent_guid"] = _line_season_guid(og, line, _wsn)
                info["type"] = "Episode"
                witem["season_number"] = _wsn
                witem["episode_number"] = index + 1
                witem["ancestor_guid"] = og
            info["ts"] = int((same_ep_rec or {}).get("ts", 0) or 0)
        else:
            info = inj.play_info(brief)
            info["media_guid"] = ep_media_guid(og, line)
            info["video_guid"] = ep_video_guid(og, line)
            info["ts"] = rec.get("ts", 0)
        _ensure_resume_duration(info)
        if request is not None:
            target = store.resolve_episode(og, line, index)
            if target is None and snap_ep:
                target = dict(snap_ep, online_guid=og, ep_guid=eg,
                              line=line, index=index, kind="episode")
            _ios_zero_timeline_play_info(info, target, request)
        return JSONResponse({"code": 0, "msg": "", "data":
                             clientmod.normalize_detail(info, client)})
    except Exception:
        _log.info("fixed-line snapshot fallback failed", exc_info=True)
        return None


def _vod_play_info(guid: str, client, request: Request = None) -> JSONResponse | None:
    parts = _parse_line_item_parts(guid)
    if not parts:
        return None
    og, line, index, fixed_season = parts
    fixed_season = fixed_season or 1
    _FIXED_LINE_CTX[og] = line
    # store.titles 可能滞后/被裁剪（红果 resolver 的 brief 只在 catalog 内存）：
    # 与 episode_list 同源兜底，否则固定线路 play/info 落快照→未播集 None→透传官方。
    brief = store.get_title_by_guid(og) or _play_brief(og) or None
    if not brief:
        return _vod_play_info_from_snapshot(
            og, line, index, client, request, fixed_season)
    is_pansou = _is_pansou_line_name(line)
    is_xiaoya = _is_xiaoya_line_name(line)
    # 弹幕烧录版：清单由本进程生成（已烧进弹幕的 HLS），不解析资源站、不竞速。
    # 与网盘/小雅手动线同构：target 里已带 url/m3u8，本函数只负责套原生 play/info。
    is_burn = dm_burn.is_line(line)
    if not is_burn and request is not None:
        # play/play 只带媒体哈希：反查出烧录 line 时同样要按烧录线处理。
        _rl = _line_media_ref(str(guid))
        if _rl and dm_burn.is_line(_rl[1]):
            line = _rl[1]
            is_burn = True
    # 必须尊重请求中显式编码的集 index：线路卡已用 _vod_resume_index 生成默认
    # 续播卡，而 episode/list 的每一集与原生自动连播的“下一集”都有明确 guid。
    # 不能再拿 latest_episode_record 覆盖它，否则手动选集和连播都会退回最近观看集。
    if is_pansou:
        # PanSou 虚拟手动线不在 store，用其专用 target，不做普通集解析。
        target = _pansou_manual_target(index)
        # 登记 media/video guid 反查，使随后 play/play、media/range、preset/main
        # 能锁定本网盘线（否则透传官方 invalid sign，触发链不启动）。
        _pansou_register_media(og, index)
    elif is_xiaoya:
        target = _xiaoya_manual_target(og, index, fixed_season)
    elif is_burn:
        target = _fixed_media_target(guid, request)
        if not target:
            return _fixed_line_error_response(line)
    else:
        target = store.resolve_episode(og, line, index)
        if not target:
            # 红果 resolver 等固定 CMS 线路：集只存在于 brief.lines（store.episodes
            # 未登记）→resolve_episode 空→此前直接落快照→未播集无快照→None→透传
            # 官方 501/invalid sign→Web 首点「播放出错」、自动下一集拿不到 play/info。
            # 用 brief 线路集列表重建 target（与 episode_list 同源同序）继续本分支。
            _ln = _brief_line_episodes(brief, line)
            if 0 <= index < len(_ln):
                _e = _ln[index] or {}
                _u = str(_e.get("url") or "")
                target = {"url": _u, "headers": _e.get("headers") or {},
                          "line": line, "index": index, "total": len(_ln),
                          "ep_title": _e.get("title") or _e.get("ep_title")
                          or f"第{index + 1}集",
                          "m3u8": bool(_e.get("m3u8")) or _u.endswith(".m3u8"),
                          "direct": bool(_e.get("direct"))}
        if not target:
            return _vod_play_info_from_snapshot(
                og, line, index, client, request, fixed_season)
    is_tv = inj.is_tv(brief)
    eg = (_xiaoya_episode_guid(og, index, fixed_season)
          if is_tv and is_xiaoya else episode_guid(og, "", index))
    base_guid = eg if is_tv else og
    if is_tv:
        ep = store.get_episode(eg)
        if not ep and is_xiaoya:
            # 净盘集不在 store.episodes：用已绑定网盘集合成 Episode，避免落回
            # 历史快照（未播过的集无快照→返回 None→透传官方→App 回退竞速）。
            _bnd = (_XIAOYA_MAN_EPS.get(og) or (0, []))[1]
            _pk = _xiaoya_pick_episode(_bnd, og, index, fixed_season) if _bnd else None
            if _pk:
                ep = {"ep_guid": eg, "online_guid": og, "index": index,
                      "season": fixed_season, "episode_number": index + 1,
                      "ep_title": _pk.get("ep_title") or f"第{index + 1}集",
                      "season_guid": _line_season_guid(og, line, fixed_season)}
        if not ep and is_burn:
            # 烧录集只存在于磁盘（meta.json），不进 store.episodes：用 meta 合成
            # Episode，否则会落快照分支→video_streams 空→客户端 410「线路缺少分集」。
            ep = {"ep_guid": eg, "online_guid": og, "index": index,
                  "season": int(target.get("season") or fixed_season or 1),
                  "episode_number": index + 1,
                  "ep_title": f"第{index + 1}集",
                  "season_guid": _line_season_guid(og, line, fixed_season)}
        if not ep and not is_xiaoya and not is_pansou:
            # 固定 CMS 线路（红果 resolver 等）的集可能只存在于 brief.lines 而
            # 未登记 store.episodes：store.get_episode 空→历史快照又无未播集记录
            # →返回 None→透传官方 invalid sign→Web 首点「播放出错」、自动下一集
            # 拿不到下一集 play/info。用 brief 线路集列表合成 Episode（与
            # episode_list 同源同序），集号/季号以 brief 为准。
            _lines = _brief_line_episodes(brief, line)
            if 0 <= index < len(_lines):
                _e = _lines[index] or {}
                _sn = int(_e.get("season") or 1)
                ep = {"ep_guid": eg, "online_guid": og, "index": index,
                      "season": _sn,
                      "episode_number": int(_e.get("episode_number") or index + 1),
                      "ep_title": _e.get("ep_title") or f"第{index + 1}集",
                      "season_guid": season_guid(og, _sn)}
        if not ep:
            return _vod_play_info_from_snapshot(
                og, line, index, client, request, fixed_season)
        # 真实片长（已缓存清单 EXTINF 和）覆盖 ts+60 兜底，恢复 Web 连播判定。
        _rd = _cached_playlist_duration(og, line, index)
        if _rd > 0:
            ep["duration"] = _rd
        # 飞牛 Web 只在 play/info 为 Episode 形状（type=Episode、parent 指向季、
        # 带 season/episode 序号）时渲染「选集」入口；TV/detail 形状会被当成独立影片而
        # 不显示选集。故 Web 多集内容复用 episode_play_info 的原生形状（与播放历史入口
        # 完全一致，该入口实测有选集），仅把 media/video guid 换成带线路版本锁定本线路。
        # App/TV 仍走下方 TV 模型，保持其原生选集/右下角集数契约不变。
        if client.kind == clientmod.WEB and not is_pansou:
            info = inj.episode_play_info(ep)
            # Web 自动连播需要真实集数（>1 才渲染选集/连播）；此前 outer 缺
            # number_of_episodes（None）→ Web 当单集→播完不自动下一集。
            _ln_count = len(_brief_line_episodes(brief, line))
            if _ln_count > 1:
                info["number_of_episodes"] = _ln_count
            info["media_guid"] = ep_media_guid(eg, line)
            info["video_guid"] = ep_video_guid(eg, line)
            # Episode item 默认用基础 ep guid（不带线路），Web 点选集时会透传官方后端
            # 而失败；改成带固定线路身份的 line-item/line-season guid 与其带线路 media
            # guid，使选集链全程锁定本线路（复用已验证的 episode_list_route 固定线路链）。
            _wseason = int(fixed_season or ep.get("season") or 1)
            _wli = _line_item_guid(
                og, line, index, fixed_season if is_xiaoya else None)
            _wlseason = _line_season_guid(og, line, _wseason)
            _witem = info.get("item") or {}
            _witem["guid"] = _wli
            _witem["parent_guid"] = _wlseason
            _witem["media_guid"] = ep_media_guid(eg, line)
            _witem["video_guid"] = ep_video_guid(eg, line)
            # Web 播放页用 outer guid 做 /video/<guid> 路由与再次 play/info，
            # 用 outer parent_guid 拉季/选集；仍给基础集/基础季 guid 时会
            # ①失去所选线路（play/info/click 回落到 CMS 竞速）
            # ②/season/list/<基础季 md5> 落到官方后端→invalid sign→前端 404/回首页。
            # 与 App 分支一致：outer 也换成带线路身份，item 与 outer 指向同一季。
            info["guid"] = _wli
            info["parent_guid"] = _wlseason
            info["type"] = "Episode"
            _witem["season_number"] = _wseason
            _witem["episode_number"] = index + 1
            _witem["ancestor_guid"] = og
            # 显式选集只继承同一集的进度；og 是整部剧的旧记录，不能回退。
            _rec = history.get(eg)
            if _rec:
                info["ts"] = _rec.get("ts", 0)
            _ensure_resume_duration(info)
            return JSONResponse({"code": 0, "msg": "", "data":
                                 clientmod.normalize_detail(info, client)})
        info = inj.episode_play_info(ep)
    else:
        info = inj.play_info(brief)
    # App/TV 起播后会拿 play/info 返回的 item.play_item_guid/guid 再次请求
    # play/info 与 stream。若这里给基础集 guid（不带线路），App 下一步就解析回
    # CMS 通用 mg（真机 trace：item_guid=基础eg→stream mg=CMS），指定线路被丢弃。
    # 故对外 guid/play_item_guid 必须用带线路身份的 line-item guid（与 WEB 分支
    # 同构），使 item→play/info→stream→media/range 全程锁定本线路；历史/ts 仍按
    # 基础集 guid 读取，TV 选集模型(parent_guid=og)不变。
    _li_guid = _line_item_guid(og, line, index,
                               fixed_season if is_xiaoya else None)
    info["guid"] = _li_guid
    # 真机对照：官方基础路径（有选集）play/info 返回 type=Episode；固定线路此前
    # 返回 TV 导致 App 不渲染选集菜单。故剧集统一用 Episode 形状（与官方/快照
    # 分支同构），parent 指向 line-season 使选集锁本线路。
    info["type"] = "Episode" if is_tv else "Movie"
    info["media_guid"] = ep_media_guid(eg, line)
    info["video_guid"] = ep_video_guid(eg, line)
    item = inj.detail_item(brief)
    if is_pansou:
        ep_count = len(store.tv_episode_guids(og, regular_only=True)) if is_tv else 0
        source_label = PANSOU_LABEL
    else:
        # 按具体线路统计集数，解析线为 0 时回退全局集索引（见 _line_episode_count）
        ep_count = _line_episode_count(og, line) if is_tv else 0
        source_label = _provider_display(line.split('::', 1)[0])
    # App/TV 选集契约（与 season/list、inject.season_item 的原生 CMS 包装一致）：
    # 移动端靠 number_of_episodes=0/null 自行经 episode/list 统计并渲染「选集」；
    # 给真实集数反而隐藏选集入口。parent_guid 必须指向带线路身份的 line-season，
    # 使 App 拉选集时沿固定线路分支取集（小雅/网盘/CMS 固定线），不串回基础 CMS。
    # episode_number/season_number 给出当前集，供播放页显示「第 N 集」并与
    # episode/list 行 guid 匹配高亮；历史/ts 仍按基础集 guid 读取（下方不变）。
    _tv_season = int(fixed_season or 1)
    _cur_ep = (index + 1) if is_tv else 0
    item.update({
        "guid": _li_guid,
        "type": "Episode" if is_tv else "Movie",
        "can_play": 1,
        "play_item_guid": _li_guid,
        # item 级 media/video 也必须带线路：App 选集/连播会直接消费 item.media_guid，
        # 基础 eg mg 会落回 store 解析→CMS 竞速线。
        "media_guid": ep_media_guid(eg, line),
        "video_guid": ep_video_guid(eg, line),
        "parent_guid": (_line_season_guid(og, line, _tv_season)
                        if is_tv else og),
        "ancestor_guid": og if is_tv else "",
        "parent_title": (inj.season_title(_tv_season) if is_tv
                         else brief.get("title", "")),
        "tv_title": brief.get("title", "") if is_tv else "",
        "number_of_episodes": 0 if is_tv else ep_count,
        "number_of_seasons": 1 if is_tv else 0,
        "local_number_of_episodes": 0,
        "local_number_of_seasons": 0,
        "season_number": _tv_season if is_tv else 0,
        "episode_number": _cur_ep,
        "overview": f"来源：{source_label}\n"
                    f"指定线路直接播放，不自动竞速。\n\n{brief.get('overview') or ''}",
    })
    info["item"] = item
    rec = history.get(base_guid)
    if rec:
        info["ts"] = rec.get("ts", 0)
    # 净盘剧 brief 无 runtime 时 item.duration=0，_ensure_resume_duration 会把它
    # 抬到 ts+60，导致播到真实片尾仍「差 60 秒」→App 判定未播完→不自动下一集。
    # 用 relay 任务实测全片时长回填真实 duration（播放中/播完时任务必在）。
    if is_tv and is_xiaoya:
        try:
            _rj, _rs, _rk = _ios_relay_job_for(target, request)
            _rd = float((_rj or {}).get("duration") or 0)
            if _rd <= 0:
                # 源探测失败时 job.duration=0；落盘 MKV 收尾后自带真实 Duration，
                # 本地 ffprobe 毫秒级可读，供片尾判定/自动连播使用。
                _mp = (_rj or {}).get("path") or ""
                if _mp and os.path.exists(_mp):
                    _pr = subprocess.run(
                        ["ffprobe", "-v", "error", "-show_entries",
                         "format=duration", "-of", "json", _mp],
                        capture_output=True, text=True, timeout=5)
                    _rd = float((json.loads(_pr.stdout or "{}")
                                 .get("format") or {}).get("duration") or 0)
            if _rd <= 0:
                # 起播瞬间 MKV 仍在增长（ffprobe 无时长）：读绑定/优选阶段已完成
                # 的源探测缓存，保证首帧 item.duration 就是真实片长。
                try:
                    _rd = _xiaoya_cached_duration(target)
                except Exception:
                    pass
            if _rd > 0:
                item["duration"] = int(_rd)
                item["runtime"] = max(1, int(_rd / 60))
        except Exception:
            pass
    _ensure_resume_duration(info)
    # App/TV（Flutter 严格模型）起播定位读 item.watched_ts / runtime，而 Web 读
    # 外层 ts。TV 模型若只给外层 ts、item.watched_ts=0/runtime=0，移动端会从头播。
    # 这里把同一份续播点与时长同步到移动端字段，单位与 Web 保持秒/分钟一致。
    _resume_ts = int(info.get("ts") or 0)
    if _resume_ts > 0:
        item["watched_ts"] = _resume_ts
        item["ts"] = _resume_ts
        _item_dur = int(float(item.get("duration") or 0))
        if _item_dur > 0:
            item["runtime"] = max(1, int(_item_dur / 60))
    if request is not None:
        _ios_zero_timeline_play_info(info, target, request)
        # 社区新版：播放页一打开就启动当前线单飞；函数自身限制为 iOS/HLS。
        _ios_prepare_playlist(ep_media_guid(eg, line), target, request)
    return JSONResponse({"code": 0, "msg": "", "data":
                         clientmod.normalize_detail(info, client)})


@app.post("/v/api/v1/play/info")
async def play_info(request: Request):
    import json
    body = json.loads(await request.body() or b"{}")
    guid = body.get("item_guid", "")
    try:
        _li = _parse_line_item_guid(str(guid or ""))
        if _li:
            request.state.live_line = str(_li[1] or "")
        _tgt = store.resolve_media_guid(str(guid or "")) if guid else None
        if _tgt:
            request.state.live_line = str(_tgt.get("line") or "")
            request.state.live_title = str(
                _tgt.get("ep_title") or _tgt.get("title") or "")
    except Exception:  # noqa: BLE001
        pass
    client = _client_of(request)
    # TVBox 二级线路文件夹（fnmedia-line-folder:...）：play/info 对该目录 guid
    # 官方后端不认识（透传 invalid sign → 客户端「加载失败」）。本地返回原生
    # play/info 外层结构（含嵌套 item），不能只返回 item 详情对象。
    if _parse_line_folder_guid(guid):
        _fd = _vod_folder_play_info(guid, client)
        if _fd is not None:
            return _fd
    if _parse_line_item_guid(guid):
        fixed_info = _vod_play_info(guid, client, request)
        if fixed_info is not None:
            return fixed_info
    error = await _load_t4_detail(guid, request)
    if error is not None:
        return error


    def _prewarm_from_info(info: dict):
        """仅 iOS 当前线按需预热；Web/TV 仍保持 v0.2.42 的详情页零预热。"""
        if client.kind != clientmod.IOS:
            return
        try:
            mg = str(info.get("media_guid") or "")
            target = _pick_episode(mg, request) if mg else None
            if target:
                _ios_zero_timeline_play_info(info, target, request)
                _ios_prepare_playlist(mg, target, request)
                # iOS 走 MKV relay：详情页即启动 ffmpeg remux，把转封装等待前移到
                # 用户浏览详情阶段，掩盖首次 Range 的起播延迟（单飞，不重复启动）。
                if _guess_wrapper(target)[1]:
                    _relay_spawn_background(target, request)
        except Exception:
            _log.debug("iOS play/info relay prewarm failed", exc_info=True)

    ep = store.get_episode(guid)
    rec = history.get(guid)
    if ep:
        info = inj.episode_play_info(ep)
        if rec:
            info["ts"] = rec.get("ts", 0)
        _prewarm_from_info(info)
        _ensure_resume_duration(info)
        return JSONResponse({"code": 0, "msg": "",
                             "data": clientmod.normalize_detail(info, client)})
    brief = store.get_title_by_guid(guid)
    if not brief:
        # 冷启动时独立库卡片还没进 store：有界等待 catalog 预热，避免透传官方
        # 后返回 Auth Failed。正常运行期 _cold_start_catalog_brief 立即返回 None。
        brief = await _cold_start_catalog_brief(guid)
        if brief:
            brief = store.get_title_by_guid(guid) or brief
    if brief and chart_cache.is_chart_guid(guid) \
            and not _chart_binding_matches(guid, brief):
        _drop_chart_binding(guid)
        brief = None
    if not brief and chart_cache.is_chart_guid(guid):
        # 网页端必须先拿到 play/info 才会跳转播放页。这里不能长时间等待全网搜源，
        # 否则用户会停在海报墙；先触发解析并给极短窗口，超时立即返回可播骨架，
        # 后续进入播放页后的 stream/play 接口再等待同一个单飞任务完成。
        fut = start_resolve_chart(guid)
        if fut is not None:
            try:
                await asyncio.wait_for(asyncio.shield(fut), timeout=0.12)
            except asyncio.TimeoutError:
                pass
        brief = store.get_title_by_guid(guid)
        if brief is None:
            meta = chart_cache.get_guid(guid) or {}
            cat = meta.get("cat", "tv")
            typ = "Movie" if cat == "movie" else "TV"
            _PENDING_MEDIA_CHART[media_guid(guid)] = guid
            if len(_PENDING_MEDIA_CHART) > 1000:
                for _k in list(_PENDING_MEDIA_CHART)[:500]:
                    _PENDING_MEDIA_CHART.pop(_k, None)
            info = {
                "grand_guid": "", "guid": guid, "parent_guid": "",
                "play_config": None, "ts": 0, "type": typ,
                "video_guid": video_guid(guid),
                "audio_guid": "", "subtitle_guid": "",
                "media_guid": media_guid(guid),
                "item": {
                    "guid": guid, "type": typ, "title": meta.get("title", ""),
                    "can_play": 1, "play_error": "",
                    "season_number": 0 if typ == "Movie" else 1,
                    "episode_number": 0, "parent_guid": "",
                    "posters": inj._poster(meta.get("cover", "")) if meta.get("cover") else "",
                    "backdrops": inj._poster(meta.get("cover", "")) if meta.get("cover") else "",
                    "number_of_episodes": 1, "number_of_seasons": 1 if typ == "TV" else 0,
                },
                "direct_link_audio_index": -1,
            }
            return JSONResponse({"code": 0, "msg": "",
                                 "data": clientmod.normalize_detail(info, client)})
    if not brief:
        return await forward_upstream(request)
    info = _online_play_info(guid, request)
    if info is None:
        return await forward_upstream(request)
    _prewarm_from_info(info)
    return JSONResponse({"code": 0, "msg": "",
                         "data": clientmod.normalize_detail(info, client)})


@app.post("/v/api/v1/play/setConfigByItem")
async def play_set_config_by_item(request: Request):
    """飞牛原生跳片头/片尾配置；同时接受通用 opening/middle/ending 标记。

    body 直接是配置对象（不是 {data:{...}} 包装），与官方 Web 调用一致。
    线路季 guid 先归一化为基础季身份，保证换线后仍共享同一份标记。
    """
    try:
        body = await request.json()
    except Exception:
        body = {}
    guid = _normalize_history_guid(str(body.get("guid") or body.get("parent_guid") or ""))
    if not guid:
        return JSONResponse({"code": 400, "msg": "缺少 guid", "data": None},
                            status_code=400)
    import skip_marks as _sm
    try:
        _sm.set_mark(guid, body)
    except ValueError as exc:
        return JSONResponse({"code": 400, "msg": str(exc), "data": None},
                            status_code=400)
    return JSONResponse({"code": 0, "msg": "", "data": {
        "guid": guid, "play_config": _sm.play_config(guid)}})


@app.get("/v/api/ext/skip-marks")
async def ext_skip_marks_get(request: Request):
    import skip_marks as _sm
    guid = _normalize_history_guid(request.query_params.get("guid") or "")
    if not guid:
        return JSONResponse({"code": 400, "msg": "缺少 guid", "data": None},
                            status_code=400)
    return JSONResponse({"code": 0, "msg": "", "data": {
        "guid": guid, "mark": _sm.get(guid), "play_config": _sm.play_config(guid)}})


@app.delete("/v/api/ext/skip-marks")
async def ext_skip_marks_delete(request: Request):
    import skip_marks as _sm
    guid = _normalize_history_guid(request.query_params.get("guid") or "")
    if not guid:
        return JSONResponse({"code": 400, "msg": "缺少 guid", "data": None},
                            status_code=400)
    _sm.delete(guid)
    return JSONResponse({"code": 0, "msg": "", "data": True})


def _line_choices(target: dict, *, include_pansou: bool = True) -> list[dict]:
    """该播放目标可切换的线路：按资源站去重（同一站直链优先于 share 页），
    当前播放线路排第一；T4 保持稳定菜单顺序，防止切线后序号漂移。

    include_pansou=True 时在末尾全局追加一条“网盘高清（PanSou）”手动线（完整版且
    可用时）。该线不在 store、不进搜索、不参与测速，仅供用户手动切到后触发转存。"""
    raw = store.target_lines(target)
    if target.get("t4"):
        # Stable menu indices even when a session has selected another line.
        return [{**choice, "label": choice["line"]} for choice in raw]
    cur = target.get("line")
    # 当前线路置顶，其余直链在前、可解析页在后
    raw.sort(key=lambda t: (t["line"] != cur, not t["m3u8"]
                            and not re.search(r"\.mp4(\?|$)", t["url"], re.I),
                            t.get("resolve", False)))
    out, seen_provider, seen_name = [], set(), set()
    for t in raw:
        if t.get("line") == PANSOU_LINE:
            continue
        provider = t["line"].split("::", 1)[0]
        name = _provider_display(provider)
        if provider in seen_provider:
            continue
        # 极端情况下不同 provider 映射到同名，加序号区分
        if name in seen_name:
            k = 2
            while f"{name}{k}" in seen_name:
                k += 1
            name = f"{name}{k}"
        seen_provider.add(provider)
        seen_name.add(name)
        out.append({**t, "label": name})
    # 全局追加网盘高清手动线（始终最后，且永不作为默认/竞速对象）
    if include_pansou and _pansou_available():
        try:
            _idx = int(target.get("index", 0) or 0)
        except Exception:
            _idx = 0
        out.append({**_pansou_manual_target(_idx), "label": PANSOU_LABEL})
    # 固定小雅卡的播放页保留当前线高亮。普通自动播放菜单不注入该虚拟线，
    # 避免 App 跨片残留码率把它当默认；统一从二级线路墙明确点选。
    if include_pansou and _xiaoya_available() and target.get("online_guid") \
            and _is_xiaoya_line_name(target.get("line", "")):
        out.append({**_xiaoya_manual_target(
            target["online_guid"], int(target.get("index", 0) or 0)),
            "label": XIAOYA_LABEL})
    # 保持当前线路第一
    out.sort(key=lambda t: t["line"] != cur)
    return out


# 线路码率编码：用 9000 万段的稳定整数，避免与真实码率（通常<3000万）冲突。
# 旧方案按线路在菜单里的【位置序号】编码，每部片线路数不同→同一 bitrate 跨片映射
# 到不同线，客户端记住 bitrate 后在新片高亮/选错。改为按【线路名稳定哈希】：同一条
# 物理线路（如 baofeng::bfzym3u8）在任何片里 bitrate 恒定，跨片记忆不再错位。
_LINE_BR_BASE = 90_000_000
_LINE_BR_STEP = 10_001          # 旧位置编码步长（兼容解码用）
_LINE_BR_HASH_SPAN = 800_000    # 哈希段宽度，避开旧段且 < 9100 万


def _line_hash_code(line: str) -> int:
    """线路名 → 稳定哈希码（同线恒定，跨片一致）。"""
    return int(hashlib.md5(str(line).encode("utf-8")).hexdigest()[:8], 16) % _LINE_BR_HASH_SPAN


def _line_bitrate(line: str, lines: list[str] | None = None) -> int:
    # 按线路名稳定哈希编码：同一条物理线路在任何片里 bitrate 恒定，跨片记忆不错位。
    # lines 参数保留以兼容旧调用签名（新编码不再依赖位置）。
    try:
        return _LINE_BR_BASE + 100_020 + _line_hash_code(line)
    except Exception:
        return _LINE_BR_BASE


def _line_of_bitrate(br, lines: list[str]) -> str | None:
    try:
        b = int(br or 0)
    except (TypeError, ValueError):
        return None
    if not (_LINE_BR_BASE <= b < 91_000_000):
        return None
    # 1) 新哈希编码：按线路名匹配（跨片稳定）
    if b >= _LINE_BR_BASE + 100_020:
        h = b - (_LINE_BR_BASE + 100_020)
        for ln in lines:
            if _line_hash_code(ln) == h:
                return ln
        return None  # 该片无此线路，交由上层回落默认，绝不瞎选
    # 2) 旧位置编码兼容（老客户端/升级前记住的 bitrate）
    idx = (b - _LINE_BR_BASE) // _LINE_BR_STEP
    if 0 <= idx < len(lines):
        return lines[idx]
    return None


# —— 播放码率偏好（播放设置：自动 / 优先低码率 / 优先高码率 + 码率上限）——
# 估算只依据线路备注/名称里的清晰度标记，纯本地判断、不发网络请求，不拖慢秒播。
_BITRATE_HINTS = (
    (re.compile(r"(?<!\d)2160(?!\d)|(?<!\d)4k(?!\d)|uhd", re.I), 15000),
    (re.compile(r"(?<!\d)1080(?!\d)", re.I), 6000),
    (re.compile(r"(?<!\d)720(?!\d)", re.I), 3000),
    (re.compile(r"(?<!\d)(?:576|540|480)(?!\d)", re.I), 1600),
    (re.compile(r"(?<!\d)360(?!\d)", re.I), 900),
)


def _play_bitrate_mode() -> str:
    """auto=跟随最快线/默认顺序；low=优先低码率线；high=优先高码率线。"""
    try:
        mode = str(config.get().get("play_bitrate_mode") or "auto").strip().lower()
    except Exception:  # noqa: BLE001
        return "auto"
    return mode if mode in ("low", "high") else "auto"


_BITRATE_CAP_MIN_KBPS = 600


def _normalize_bitrate_cap(value) -> int:
    """码率上限归一（kbps，0=不限；<100 视为 Mbps 自动 ×1000）。"""
    try:
        cap = int(float(value))
    except (TypeError, ValueError):
        return 0
    if cap <= 0:
        return 0
    if cap < 100:
        cap *= 1000
    return max(_BITRATE_CAP_MIN_KBPS, min(60000, cap))


def _play_bitrate_cap() -> int:
    """码率上限（kbps，0=不限）。只剔除备注明确高于上限的线，未知码率不误伤。"""
    try:
        return _normalize_bitrate_cap(
            config.get().get("play_bitrate_cap_kbps") or 0)
    except Exception:  # noqa: BLE001
        return 0


def _est_bitrate_kbps(t: dict) -> int:
    """按线路备注/名称里的清晰度标记估算码率（kbps）；无标记返回 0（未知）。"""
    if not isinstance(t, dict):
        return 0
    parts = [str(t.get(k) or "") for k in
             ("remarks", "label", "ep_title", "title", "name")]
    line = str(t.get("line") or "")
    if "::" in line:
        parts.append(line.split("::", 1)[1])
    text = " ".join(parts)
    for pat, kbps in _BITRATE_HINTS:
        if pat.search(text):
            return kbps
    return 0


def _bitrate_sort_key(t: dict, mode: str) -> tuple:
    """低码率模式低→高、高码率模式高→低；无标记的线一律排在已知码率之后。"""
    br = _est_bitrate_kbps(t)
    if not br:
        return (1, 0)
    return (0, br if mode == "low" else -br)


def _bitrate_cap_filter(cands: list[dict]) -> list[dict]:
    cap = _play_bitrate_cap()
    if cap <= 0 or not cands:
        return cands
    kept = [c for c in cands if (_est_bitrate_kbps(c) or 0) <= cap]
    if kept:
        return kept
    low = min(cands, key=lambda c: _est_bitrate_kbps(c) or 10 ** 9)
    try:
        _log.warning("码率上限 %skbps 剔除全部候选，保留最低码率线 %s",
                     cap, str(low.get("line") or ""))
    except Exception:  # noqa: BLE001
        pass
    return [low]


def _qualities(target: dict) -> list[dict]:
    """把每条播放线路表达成播放器「清晰度」菜单里的一个可选项。"""
    lines = _line_choices(target)
    # 旧线路墙卡从 catalog brief 恢复出的线路可能不在当前 store 的 target_lines
    # 里：必须把实际播放线补进菜单，否则菜单/高亮显示另一条线而分片来自这条线。
    _cur = str(target.get("line") or "")
    if _cur and not any(str(t.get("line") or "") == _cur for t in lines):
        lines = [{"line": _cur, "url": str(target.get("url") or ""),
                  "m3u8": bool(target.get("m3u8")),
                  "label": str(target.get("label") or "")}] + lines
    # 全局追加网盘线后，只要总选项≥2 就给菜单（含“只有一条 CMS + 网盘”的情况）。
    if len(lines) < 2:
        return []
    # 播放设置选了低/高码率：正在播的线仍置首，其余按码率排序，网盘手切线永远最后。
    _bw_mode = _play_bitrate_mode()
    if _bw_mode != "auto":
        _head = [t for t in lines if str(t.get("line") or "") == _cur]
        _rest = [t for t in lines if str(t.get("line") or "") != _cur]
        _rest.sort(key=lambda t: (1 if (t.get("_pansou_manual")
                                        or _is_pansou_line_name(str(t.get("line") or "")))
                                  else 0,
                                  _bitrate_sort_key(t, _bw_mode)))
        lines = _head + _rest
    out = []
    for t in lines:
        out.append({
            "resolution": t.get("label") or _friendly_line(t["line"]),
            "bitrate": _line_bitrate(t["line"]),
            "progressive": True,
            "is_m3u8": False,  # 置 False 才不会被菜单项置灰
        })
    return out


def _t4_selected_target(mg: str, target: dict, selection, request: Request) -> dict:
    """Use the same episode/line identity for stream, play and native Range."""
    choices = _line_choices(target)
    names = [choice["line"] for choice in choices]
    line = selection.get("line")
    index = selection.get("direct_link_quality_index")
    if not line and index is not None:
        try:
            number = int(index)
        except (TypeError, ValueError):
            raise t4.T4Error("T4 线路序号无效，请重新选择线路") from None
        if not 0 <= number < len(names):
            raise t4.T4Error("T4 线路序号已失效，请重新打开详情")
        line = names[number]
    if not line:
        line = _line_of_bitrate(selection.get("bitrate"), names)
    if not line:
        link = selection.get("playlink") or request.headers.get("Play-Link", "")
        try:
            parsed = urllib.parse.urlsplit(link)
        except ValueError:
            raise t4.T4Error("播放地址格式无效，请重新播放") from None
        # Read only our own media selector, never fetch a client-supplied URL.
        if parsed.path == f"{ONLINE_PREFIX}/{mg}/t4":
            params = urllib.parse.parse_qs(parsed.query)
            line = params.get("line", [None])[0]
            session = params.get("session", [""])[0]
            if not line and session:
                target = _get_t4_service().session_target(mg, session)
                if target is None:
                    raise t4.T4Error("播放会话已过期，请重新播放")
        elif parsed.path.startswith(f"{ONLINE_PREFIX}/"):
            raise t4.T4Error("播放地址与当前分集不一致，请重新选择分集")
        elif link:
            line = _get_t4_service().cached_line_for_url(target, link)
    if not line:
        return target
    if line not in names:
        raise t4.T4Error("T4 线路已失效或缺少该分集，请重新打开详情")
    return next(choice for choice in choices if choice["line"] == line)


@app.post("/v/api/v1/stream")
async def stream_post(request: Request):
    import json
    body = json.loads(await request.body() or b"{}")
    mg = body.get("media_guid", "")
    target = _fixed_media_target(
        mg, request, body.get("line"), body.get("index")) or store.resolve_media_guid(mg)
    if _fixed_line_rejected(mg, request, target, body.get("line"), body.get("index")):
        return _fixed_line_error_response(body.get("line") or request.query_params.get("line", ""))
    if not target and chart_guid_by_media(mg):
        # 网页播放器会在进入播放页前连续请求 stream；这里必须瞬时返回，不能等待搜源，
        # 否则三个请求串起来仍会把用户留在海报墙。真实匹配推迟到播放器请求 preset。
        start_resolve_chart(chart_guid_by_media(mg))
        return _instant_stream_response(mg)
    if not target:
        return await forward_upstream(request)
    if target.get("t4"):
        started = _clock.monotonic()
        _log.info("T4 stream start media=%s client=%s",
                  mg, _client_of(request).label)
        menu_target = target
        choices = _line_choices(target)
        try:
            target = _t4_selected_target(mg, target, body, request)
        except t4.T4Error as exc:
            _log.warning("T4 stream failed media=%s client=%s stage=selection",
                         mg, _client_of(request).label)
            return JSONResponse({"code": -1, "msg": str(exc), "data": None},
                                status_code=400)
        try:
            playback = await _get_t4_service().resolve(ext_client(request), target)
            await _get_t4_media().identify(ext_client(request), playback)
            if playback.wrapper == "DASH":
                raise t4.T4Error("当前飞牛适配尚未验证 DASH/双轨播放")
        except t4.T4Error as exc:
            _log.warning("T4 stream failed media=%s client=%s stage=resolve elapsed_ms=%d",
                         mg, _client_of(request).label,
                         int((_clock.monotonic() - started) * 1000))
            return JSONResponse({"code": -1, "msg": str(exc), "data": None},
                                status_code=502)
        if target.get("kind") == "episode":
            sl = inj.episode_stream_list(target)
        else:
            # T4 影片也可能不在 store（独立库/目录墙），用 _play_brief 兜底；
            # 仍拿不到就沿用固定线路身份，绝不把 None 传进 stream_list。
            brief = _play_brief(target["online_guid"])
            if not brief or not brief.get("guid"):
                brief = {"guid": target["online_guid"],
                         "title": target.get("title") or ""}
            sl = inj.stream_list(brief)
        metadata = await _get_t4_media().metadata.for_playback(
            ext_client(request), playback,
            wait=max(0.0, T4_STREAM_READY_BUDGET - (_clock.monotonic() - started)))
        t4_metadata.apply(sl, playback.wrapper, metadata)
        f, v = sl["files"][0], sl["video_streams"][0]
        if not f["size"]:
            f["size"] = playback.size
        qualities = _qualities(menu_target)
        names = [choice["line"] for choice in choices]
        if len(choices) > 1:
            # These codes select sources in the official quality menu, not encoders.
            v.update(resolution_type=target.get("label") or target["line"],
                     bps=_line_bitrate(target["line"], names))
        else:
            # Native players also require a ready original-quality entry for one source.
            qualities = [{
                "resolution": v["resolution_type"] or "原画",
                "bitrate": v["bps"],
                "progressive": True,
                "is_m3u8": False,
            }]
        data = {"file_stream": f, "video_stream": v, "audio_streams": sl["audio_streams"],
                "subtitle_streams": [], "qualities": qualities, "cloud_storage_info": None}
        if playback.wrapper != "HLS":
            # trim.media 0.9.8 uses 9001 for remote raw-file/STRM delivery.
            # This is a response contract only; no STRM file or DB row is created.
            raw = [{
                **quality,
                "url": _t4_media_url(request, mg, line=choice["line"]),
            } for choice, quality in zip(choices, qualities)]
            data.update(cloud_storage_info={"cloud_storage_type": 9001},
                        direct_link_qualities=raw)
        _log.info("T4 stream media=%s client=%s wrapper=%s delivery=%s lines=%d "
                  "qualities=%d audio=%d elapsed_ms=%d",
                  mg, _client_of(request).label, playback.wrapper,
                  "server" if playback.needs_proxy else "direct", len(choices),
                  len(qualities), len(sl["audio_streams"]),
                  int((_clock.monotonic() - started) * 1000))
        return JSONResponse({"code": 0, "msg": "", "data": data})
    playlist_meta = await _ios_stream_playlist_meta(mg, target, request)
    if target.get("kind") == "episode":
        sl = inj.episode_stream_list(target)
    else:
        # 独立库（月色视频等）影片不在 store，brief 只能来自 catalog 缓存。
        # 拿不到就回 line_not_ready（410）让播放器切线路，绝不让 None 触发 500。
        brief = _play_brief(target["online_guid"])
        if not brief or not brief.get("guid"):
            return _play_link_gone()
        sl = inj.stream_list(brief)
    f = sl["files"][0]
    v = sl["video_streams"][0]
    if playlist_meta.get("duration"):
        v["duration"] = playlist_meta["duration"]
    # stream 回传的 media/video guid 必须与 play/info（及请求 mg）一致，否则 iOS
    # 检测到流 guid 与 play/info 不匹配就不发起 media/range 取流（一直加载不出画）。
    f["guid"] = mg
    v["media_guid"] = mg
    _eg = target.get("ep_guid")
    # 固定线路电影的 ep_guid 为空，但 play/info 同样使用 episode_guid(og, "", index)
    # 派生带线路 media/video guid。不能只对剧集识别线路 media_guid，否则电影在
    # stream 阶段退化成基础 video_guid，iOS 会因与 play/info 不匹配而停取流。
    _line_eg = _eg or episode_guid(target["online_guid"], "",
                                   int(target.get("index", 0) or 0))
    if mg == ep_media_guid(_line_eg, target["line"]):
        v["guid"] = ep_video_guid(_line_eg, target["line"])
    elif _eg:
        v["guid"] = ep_video_guid(_eg, "")
    else:
        v["guid"] = video_guid(target["online_guid"])
    if _is_xiaoya_line_name(target.get("line", "")):
        # 真实绑定、媒体探测和固定线身份统一在prepare处理；不在路由重复搜索。
        target, _meta, _compat = await _xiaoya_prepare(target, request)
        _xiaoya_stream_contract(sl, target, _meta, _compat, mg)
        v = sl["video_streams"][0]
        if _compat.get("mode") in ("audio", "video") \
                and _client_of(request).kind == clientmod.IOS:
            try:
                _relay_spawn_background(target, request)
            except Exception:  # noqa: BLE001
                pass
    elif _client_of(request).kind == clientmod.IOS and _guess_wrapper(target)[1]:
        # iOS HLS(fncache) 零分片坏路径 → 渐进式 MKV relay。镜像本地契约：
        # wrapper MKV + 非零 duration/size + .mkv path；预热 remux 掩盖起播延迟。
        _b = store.get_title_by_guid(target["online_guid"]) or {}
        _apply_ios_relay_metadata(sl, _b, target, request)
        try:
            _relay_spawn_background(target, request)
        except Exception:  # noqa: BLE001
            pass
    quals = _qualities(target)
    if quals:
        # 高亮必须与【实际播放线路 target.line】一致，不能盲目标第一条，
        # 否则 auto 竞速/冠军线与菜单首项不同时客户端会高亮错误线路。
        cur = next((q for q in quals
                    if _line_of_bitrate(q["bitrate"],
                                        [c["line"] for c in _line_choices(target)])
                    == target.get("line")), None)
        if cur is None:
            cur = next((q for q in quals
                        if q["resolution"] == (target.get("label")
                                               or _friendly_line(target["line"]))),
                       quals[0])
        v["resolution_type"] = cur["resolution"]
        v["bps"] = cur["bitrate"]
    await _apply_hongguo_wrapper(target, request)
    return JSONResponse({"code": 0, "msg": "", "data": {
        "file_stream": f, "video_stream": v,
        "audio_streams": sl.get("audio_streams", []), "subtitle_streams": [],
        "qualities": quals, "cloud_storage_info": None,
        "play_link": _stream_play_link(target, mg, request)}})


@app.api_route("/v/api/v1/media/range/{mg}", methods=["GET", "HEAD"])
async def media_range(mg: str, request: Request):
    """App（Flutter 原生播放器）不走 /play/play，而是直接 GET /media/range/<mg>。

    官方后端对我们的虚拟 mg 无本地文件记录，会返回 403（App 提示“文件权限不足”）。
    T4 直接流式交付，保留 Range 和线路选择；CMS 引导到既有代理（302）。
    非在线 mg 原样流式透传官方。
    """
    target = (_CATALOG_MEDIA_TARGETS.get(mg)
              or _fixed_media_target(mg, request)
              or store.resolve_media_guid(mg))
    if target is not None and target.get("_catalog_recovered"):
        target = dict(target)
    if _fixed_line_rejected(mg, request, target):
        return _fixed_line_error_response(request.query_params.get("line", ""))
    chart_g = "" if target else chart_guid_by_media(mg)
    if not target and chart_g:
        # 无论匹配中、快源未命中还是已确认无源，都【绝不返回 503】（会弹“播放出错”）：
        # 一律 302 到占位 preset，由其后台绑定/轮询自愈；已过 dead 冷却则顺带重试。
        _dead = _CHART_FAIL_LEVEL.get(chart_g) == "dead"
        if not _dead or _chart_cooldown_left(chart_g) <= 0:
            start_resolve_chart(chart_g)
        # iOS 1.13 不跟随 master variant：准备中的榜单片也直接交给 main 的
        # phwait 占位媒体清单，由既有短分片轮询等待绑定完成。
        params = {"index": "0"}
        if _client_of(request).kind == clientmod.IOS:
            params.update({"from": "mr", "phwait": "1"})
        return RedirectResponse(
            f"{ONLINE_PREFIX}/{mg}/preset.m3u8?{urllib.parse.urlencode(params)}",
            status_code=302)
    if not target:
        # 本地真实媒体字节（Flutter 原生播放器 Range 请求）：必须流式透传，
        # 不能整包缓冲几 GB 的影片，否则打满内存/swap 拖死整机。
        return await forward_upstream_streaming(request)
    if target.get("t4"):
        return await t4_range(mg, request)
    # 同样【不在此同步解析】（会卡 App 起播、像点了没反应）：先瞬时 302 到对应代理，
    # 由 preset/main、direct 内部在播放加载阶段解析，并有双向 302 兜底。
    _wrapper, is_hls = _guess_wrapper(target)
    # auto=1：这是“播放器自动起播”（非用户手动切线），main 见到它即按冠军线/竞速
    # 选本片实测最快的源秒播，四端（Web/iOS/Android/TV）行为统一；URL 仍带默认线
    # 名是为了在无更快预测时回落到它。用户从线路菜单手切的请求不带 auto=1，
    # 严格尊重所选线。
    params = {"line": target["line"], "index": target["index"]}
    # 小雅手动卡是用户明确点选，绝不能带 auto=1 被竞速改回普通 CMS 线。
    if not target.get("_fixed_line") and not target.get("_xiaoya_manual"):
        params["auto"] = "1"
    q = urllib.parse.urlencode(params)
    if is_hls:
        # 普通库片：后台按片名补齐全网同名 CMS 线路（非阻塞），让线路菜单和热门库
        # 一样完整、名称规范；本次仍用记录内既有线路秒播。
        try:
            _og = target.get("online_guid")
            if _og and not chart_cache.is_chart_guid(_og):
                start_fill_lines(_og)
        except Exception:
            pass
        # 与 play/play 一致：后台立刻【并发预热全部普通 CMS 线路】。App 经 302 到
        # preset 后会串行预取每条变体的 main，这里从 stream（App 最早必经）就并发
        # 建热所有廉价 m3u8 清单，等它串行拉到时逐条命中，避免慢线(2.5~6s/条)串行
        # 累计成“加载半天”。网盘/加固等贵线不预热。
        try:
            _tgts = [t for t in store.target_lines(target)[:_PREWARM_MAX]
                     if not t.get("_pansou_manual") and not t.get("xsrc")
                     and not any(t.get(k) for k in ("catvod", "drpy", "guard"))
                     and (t.get("m3u8") or
                          re.search(r"\.m3u8(\?|$)", str(t.get("url") or ""), re.I))]
            if _tgts:
                _warm_preset_lines(mg, _tgts, request)
            else:
                _warm_playlist(mg, target, request)
        except Exception:
            pass
        # iOS 1.13 的 HLS(fncache) 是零分片坏路径（issue#98 官方已知）；真机唯一
        # 验证可播的是渐进式文件，故 iOS+HLS 302 到 /relay（ffmpeg remux MKV，
        # 文件式 Range 可 seek）。Web/TV 仍 preset master 选线菜单。
        if _client_of(request).kind == clientmod.IOS:
            # 必须与 play/info、play/play、relay 使用同一套剧集身份解析。
            # 直接用 store 的标题级记录会在换集/媒体重定向后丢失当前集续播点，
            # 额外启动一路从 0 秒下载的 ffmpeg，与正确的 resume 任务争抢带宽。
            resume_target = _pick_episode(mg, request) or target
            resume_target = dict(
                resume_target,
                _relay_start=_ios_resume_seconds(resume_target, request))
            resume, generation = _ios_relay_url_identity(
                resume_target, request,
                identity_of=lambda r: _relay_url_identity(
                    mg, params.get("line", ""), params.get("index", 0),
                    r, params.get("season")))
            # start与generation共同固定fncache资源；重建后旧偏移不能进入新MKV。
            params["start"] = resume
            params["g"] = generation
            q = urllib.parse.urlencode(params)
            # media_range是fncache携带App会话令牌的请求；在此绑定会话→(mg,代际)，
            # 使退出时play/record能凭同一令牌取回权威续播坐标（relay字节请求不带令牌）。
            _bind_ios_relay_session(mg, generation, request)
            return RedirectResponse(f"{ONLINE_PREFIX}/{mg}/relay?{q}",
                                    status_code=302)
        return RedirectResponse(f"{ONLINE_PREFIX}/{mg}/preset.m3u8?{q}",
                                status_code=302)
    return RedirectResponse(f"{ONLINE_PREFIX}/{mg}/direct?{q}", status_code=302)


# FNM_WORK_DIR：只读安装位下把可写产物落工作目录，避免装到只读卷即不可用。
_RELAY_DIR = (os.path.join(os.environ["FNM_WORK_DIR"], "relay")
              if os.environ.get("FNM_WORK_DIR")
              else os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "state", "relay"))
# 磁盘水位与孤儿宽限：按字节上限淘汰空闲成品，运行中/在播永不淘汰。
_RELAY_MAX_BYTES = int(os.environ.get("FNM_RELAY_MAX_BYTES") or (9 * 1024 ** 3))
_RELAY_ORPHAN_GRACE_S = float(os.environ.get("FNM_RELAY_ORPHAN_GRACE_S") or 600.0)
# 首轮限速：单次清理最多淘汰这么多文件/字节，多轮收敛，避免 25GB 一次性删除卡 IO。
_RELAY_EVICT_MAX_FILES = int(os.environ.get("FNM_RELAY_EVICT_MAX_FILES") or 20)
_RELAY_EVICT_MAX_BYTES = int(os.environ.get("FNM_RELAY_EVICT_MAX_BYTES") or (2 * 1024 ** 3))
_RELAY_SEEK_METRICS = {"relay_seek_ok": 0, "relay_seek_waited_ok": 0,
                       "relay_seek_wait_503": 0,
                       "relay_seek_unsatisfiable_416": 0}
_RELAY_SEEK_WAIT = 1.2  # 播放路径等待窗口：覆盖一两次刷盘，绝不挂分钟级
_RELAY_PROBE_WAIT = 10.0  # 探针（bytes=0-1）沿用旧的行为预算，语义不变
_RELAY_RETRY_AFTER = "2"  # 503 建议重试间隔：不猜码率，固定 2s
_RELAY_FULL_OPEN_WAIT = 12.0  # ffmpeg 需先取到输入清单才会建输出文件；冷清单 3~8s
_RELAY_FIRST_RANGE_WAIT = _RELAY_FULL_OPEN_WAIT  # 首个正式 Range 与 full GET 共用冷启动窗口
_RELAY_PAD_MAX = 4 * 1024 * 1024  # 估值超出实测这么多就不再补 Void，直接收敛
_RELAY_JOBS: dict = {}
# Guard 订阅站点后台探测（解除 fnOS 网关 30s 对 home/search/category 探测的限制）。
_GUARD_IMPORT_JOBS: dict = {}
# 失败的 resume key → full key。映射在进程生命周期内固定；即使 full 文件因空闲
# 被清理，后续同URL也只能重建full，绝不能重新spawn suffix导致字节资源切换。
_RELAY_RESUME_FALLBACK: dict[str, str] = {}
# requested start对应的较早覆盖任务：进程生命周期内固定，防止旧URL换资源。
_RELAY_REUSE_ALIAS: dict[str, tuple[str, int]] = {}
# 尚无job时由play_link预留代际，创建job时消费；重建必须换新URL使fncache废弃旧偏移。
_RELAY_RESERVED_GENERATION: dict[str, str] = {}
_RELAY_JOB_IDENTITY: dict[str, str] = {}
_RELAY_IDENTITY_MAX = 4096
# D 批：已死代际的墓碑。键是 URL 身份（url:<md5>），值是死时的代际与原因，
# 让"job 已死"的旧 URL 得到可解释的 502，而不是被当成 rotation 契约回 410。
_RELAY_DEAD_GENERATIONS: dict[str, dict] = {}
_RELAY_DEAD_TOMB_MAX = 512
_RELAY_DEAD_TOMB_TTL = 600.0
_RELAY_DEAD_TAIL = 400


def _relay_bind_identity(identity: str, key: str) -> None:
    """URL 身份 → job key：插入序保留，超过上限淘汰最旧。空值 no-op。"""
    if not identity or not key:
        return
    _RELAY_JOB_IDENTITY[identity] = key
    while len(_RELAY_JOB_IDENTITY) > _RELAY_IDENTITY_MAX:
        try:
            _RELAY_JOB_IDENTITY.pop(next(iter(_RELAY_JOB_IDENTITY)))
        except (StopIteration, KeyError):
            break


def _relay_unbind_key(key: str) -> None:
    """job 消失时同步清掉指向它的身份；空 key 是 no-op。"""
    if not key:
        return
    for _identity, _key in [kv for kv in _RELAY_JOB_IDENTITY.items() if kv[1] == key]:
        _RELAY_JOB_IDENTITY.pop(_identity, None)


def _relay_dead_prune(now: float | None = None) -> None:
    """墓碑有界：先按 TTL，再按插入序淘汰最旧。只在写入路径调用；
    读路径（_relay_dead_probe）刻意不按 TTL 删，见那里的说明。"""
    now = time.time() if now is None else now
    for _identity, _row in list(_RELAY_DEAD_GENERATIONS.items()):
        try:
            age = now - float(_row.get("at") or 0)
        except (TypeError, ValueError):
            age = _RELAY_DEAD_TOMB_TTL + 1
        if age > _RELAY_DEAD_TOMB_TTL:
            _RELAY_DEAD_GENERATIONS.pop(_identity, None)
    while len(_RELAY_DEAD_GENERATIONS) > _RELAY_DEAD_TOMB_MAX:
        try:
            _RELAY_DEAD_GENERATIONS.pop(next(iter(_RELAY_DEAD_GENERATIONS)))
        except (StopIteration, KeyError):
            break


def _relay_dead_note(identity: str, generation: str, reason: str,
                     stderr_tail: str = "") -> None:
    """登记一次死亡。同一身份后到的死代际覆盖先前条目（旧墓碑不得挡住新死代）。"""
    if not identity or not generation:
        return
    _RELAY_DEAD_GENERATIONS.pop(identity, None)
    _RELAY_DEAD_GENERATIONS[identity] = {
        "generation": str(generation),
        "reason": str(reason or "remux_failed"),
        "stderr_tail": str(stderr_tail or "")[-_RELAY_DEAD_TAIL:],
        "at": time.time(),
    }
    _relay_dead_prune()


def _relay_dead_clear(identity: str) -> None:
    """新一代成功起播时必须清墓碑，否则该身份会永久 502。"""
    if identity:
        _RELAY_DEAD_GENERATIONS.pop(identity, None)


def _relay_dead_probe(identity: str, generation: str) -> dict | None:
    """只对"同一身份 + 同一代际"返回墓碑；别的代际仍走 rotation 的 410。"""
    if not identity or not generation:
        return None
    # 读路径不按 TTL 删：TTL 只在写入时清旧条（内存由 512 上限兜底），否则
    # 一次"很久以前死掉的代际"会因时间流逝被静默丢成 410，正是 D 要修的症状。
    row = _RELAY_DEAD_GENERATIONS.get(identity)
    if row and str(row.get("generation") or "") == str(generation):
        return row
    return None
# 同一relay URL已公布的HTTP总字节数只可增加，不能因完成或TTL重建而缩小。
_RELAY_PUBLISHED_TOTAL: dict[str, int] = {}
_RELAY_LOCK = asyncio.Lock()
# R1：交不出可解析身份的播放链接时按原因计数（进程内累计，重启归零）。
# R1：播放链接可下发的 error_code 单源清单（文档/测试/代码都从这里派生）。
PLAY_LINK_ERROR_CODES = frozenset({"media_guid_unavailable", "line_not_ready"})


def _play_link_error(code: str) -> str:
    """错误码只能取 PLAY_LINK_ERROR_CODES 里的值，防止文档与代码漂移。"""
    if code not in PLAY_LINK_ERROR_CODES:
        raise ValueError(f"未知 play_link error_code: {code}")
    return code


_RELAY_LINK_MISS: dict[str, int] = {}


def _relay_link_resolve_miss(reason: str) -> None:
    """记录"解析不到就不下发"的打点；只保留稳定的 error_code 枚举值。"""
    key = str(reason or "unknown")
    _RELAY_LINK_MISS[key] = _RELAY_LINK_MISS.get(key, 0) + 1
_RELAY_MAX_JOBS = 3  # 软上限：优先淘汰已完成任务，不能因此杀掉仍在生成的 ffmpeg。
_RELAY_HARD_MAX_JOBS = 6
_RELAY_TTL = 120.0
# 已完成文件没有进程开销，保留更长的暂停/续播窗口；运行中的 ffmpeg 不按此 TTL 删除。
_RELAY_FILE_TTL = 30 * 60.0
_RELAY_RANGE_MAX = 4 * 1024 * 1024  # 单次同步读取上限，避免开放区间吃光内存。
_RELAY_INDEX_SPACE = 1024 * 1024
_RELAY_INDEX_SCAN_MAX = 8 * 1024 * 1024


def _ios_resume_seconds(target: dict, request: Request = None) -> int:
    """解析当前集的有效续播点；显式 start=0 必须能覆盖旧历史。"""
    explicit = request.query_params.get("start") if request is not None else None
    ts = 0.0
    rec = None
    try:
        if explicit is not None:
            ts = float(explicit)
        else:
            og = str(target.get("online_guid") or "")
            index = int(target.get("index") or 0)
            eg = str(target.get("ep_guid") or "")
            rec = history.get(eg) if eg else None
            if not rec and og:
                # query 覆盖 line/index 时 target 可能没有 ep_guid；集 guid 本身不绑线，
                # 可由 og/index 确定性恢复，绝不能借用其它集的进度。
                rec = history.get(episode_guid(og, "", index))
            if not rec and og and target.get("kind") == "title":
                rec = history.get(og)
            if not rec and og:
                latest = history.latest_episode_record(og)
                snap = (latest or {}).get("snapshot") or {}
                if latest and snap.get("_ep_index") == index:
                    rec = latest
            ts = float((rec or {}).get("ts") or 0)
    except (TypeError, ValueError, OverflowError):
        return 0
    if not math.isfinite(ts) or ts <= 0:
        return 0
    # 只读现有清单/历史时长，不为续播额外联网；仅真正越过片尾才从头处理。
    try:
        duration = _relay_duration_fallback(target)
        if duration <= 0:
            # 冷缓存没有EXTINF时，历史已上报片长仍是防止-ss越过片尾的重要上限。
            duration = int(float((rec or {}).get("duration") or 0))
        # 冷缓存预热与热清单响应必须得到同一个续播点。只要 ts 尚未越过
        # 片尾，即使已到 95% 之后也不能把预热 start 突然改回 0，否则真正
        # 的 relay 请求会重新从全片开头下载。整数时长允许 ts 等于其上限。
        if duration > 0 and ts > duration:
            return 0
        if explicit is not None and duration > 0:
            ts = min(ts, float(duration))
    except Exception:  # noqa: BLE001
        pass
    return max(0, int(ts))


def _relay_key(target: dict) -> str:
    start = int(target.get("_relay_start") or 0)
    compat = target.get("_xiaoya_compat") or {}
    mode = str(compat.get("mode") or "direct")
    # native签名会刷新，资源身份必须用native路径而非短期URL；转码模式也隔离缓存。
    source = target.get("_xiaoya_path") or target.get("online_guid")
    raw = (f"{source}|{target.get('line')}|{target.get('index')}|resume:{start}"
           f"|compat:{mode}|audio:{compat.get('selected_audio_index', -1)}")
    return hashlib.md5(raw.encode()).hexdigest()


def _relay_publish_total(j: dict) -> None:
    """固定URL的字节总长估值；TTL重建只能沿用或向上修正。"""
    key = j.get("key")
    if not key:
        return
    known = _RELAY_PUBLISHED_TOTAL.get(key, 0)
    if known > 0:
        j["published_total"] = known
        j["size_est"] = known
        return
    total = int(j.get("published_total") or j.get("size_est") or 0)
    j["published_total"] = total
    if total > 0:
        _RELAY_PUBLISHED_TOTAL[key] = total


def _relay_produced(j: dict) -> int:
    """已产出字节的**唯一**来源：只读磁盘大小。

    绝不能拿 published_total/size_est 冒充已产出——那是给 Content-Range 的分母
    估值；把估值当产出会产生"206 但 body 为空"的假成功，也会让 seek 判据失真。
    """
    try:
        return os.path.getsize(str(j.get("path") or ""))
    except OSError:
        return 0


def _relay_seek_metric(name: str) -> None:
    if name in _RELAY_SEEK_METRICS:
        _RELAY_SEEK_METRICS[name] += 1


def _relay_active_paths() -> set[str]:
    """在播/运行中的文件路径：只读内存表，任何水位淘汰都必须跳过它们。"""
    active: set[str] = set()
    for j in list(_RELAY_JOBS.values()):
        if not j:
            continue
        if j.get("active", 0) > 0 or (j.get("proc") is not None
                                      and j["proc"].returncode is None):
            path = str(j.get("path") or "")
            if path:
                active.add(path)
    return active


def _relay_scan_disk() -> list[tuple[str, int, float]]:
    """(path, bytes, mtime) 列表；只认本目录的 .mkv，不递归、不跟随链接。"""
    out: list[tuple[str, int, float]] = []
    try:
        entries = os.listdir(_RELAY_DIR)
    except OSError:
        return out
    for name in entries:
        if not name.endswith(".mkv"):
            continue
        path = os.path.join(_RELAY_DIR, name)
        try:
            st = os.stat(path)
        except OSError:
            continue
        if not stat_module.S_ISREG(st.st_mode):
            continue
        out.append((path, int(st.st_size), float(st.st_mtime)))
    return out


def _relay_legacy_dir() -> str:
    """旧版固定路径：升级后这套逻辑仍要能看见历史 25GB，否则永不回收。"""
    return os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "state", "relay")


def _relay_scan_dirs() -> list[tuple[str, str, list[tuple[str, int, float]]]]:
    """[(label, dir, files)]；label 让日志能分清 legacy/work 两处。"""
    legacy = _relay_legacy_dir()
    dirs = [("legacy", legacy)]
    if os.path.abspath(_RELAY_DIR) != os.path.abspath(legacy):
        dirs.append(("work", _RELAY_DIR))
    out = []
    for label, path in dirs:
        out.append((label, path, _relay_scan_disk_at(path)))
    return out


def _relay_scan_disk_at(path: str) -> list[tuple[str, int, float]]:
    files: list[tuple[str, int, float]] = []
    try:
        entries = os.listdir(path)
    except OSError:
        return files
    for name in entries:
        if not name.endswith(".mkv"):
            continue
        full = os.path.join(path, name)
        try:
            st = os.stat(full)
        except OSError:
            continue
        if not stat_module.S_ISREG(st.st_mode):
            continue
        files.append((full, int(st.st_size), float(st.st_mtime)))
    return files


def _relay_dir_writable(path: str) -> bool:
    try:
        return os.access(path, os.W_OK)
    except OSError:
        return False


def _relay_max_bytes() -> int:
    """水位在调用时读环境变量：运维可热调，测试也能注入而不必重启进程。"""
    raw = os.environ.get("FNM_RELAY_MAX_BYTES")
    if not raw:
        return _RELAY_MAX_BYTES
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return _RELAY_MAX_BYTES


def _relay_orphan_grace() -> float:
    raw = os.environ.get("FNM_RELAY_ORPHAN_GRACE_S")
    if not raw:
        return float(_RELAY_ORPHAN_GRACE_S)
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return float(_RELAY_ORPHAN_GRACE_S)


def _relay_dir() -> str:
    """relay 目录解析：FNM_WORK_DIR 优先，装到位只读时绝不就地写。

    返回路径不负责建目录（调用方按需 makedirs）；只读安装位上回退由
    FNM_WORK_DIR 提供，缺省时保持旧路径并打可判读日志，不静默吞掉。
    """
    work = os.environ.get("FNM_WORK_DIR")
    if work:
        return os.path.join(work, "relay")
    legacy = _relay_legacy_dir()
    if not _relay_dir_writable(legacy):
        _log.warning("iOS relay dir path=legacy skipped=readonly; "
                     "设置为 FNM_WORK_DIR 才能写入")
    return legacy


def _relay_sweep_orphans(directory: str, keep: set[str] | None = None) -> dict:
    """启动/周期孤儿清扫：宽限外的 .mkv 全删，宽限内与 active 保持。

    只清 relay 目录内的普通 .mkv；不递归、不跟随链接、不删正在生成的任务。
    """
    keep_set = set(keep or ()) | _relay_active_paths()
    now = time.time()
    grace = _relay_orphan_grace()
    files = 0
    freed = 0
    for full, size, mtime in _relay_scan_disk_at(directory):
        if full in keep_set:
            continue
        if now - mtime <= grace:
            continue
        try:
            os.remove(full)
        except OSError:
            continue
        files += 1
        freed += size
        _job_key = _relay_path_key(full)
        if _job_key:
            _relay_unbind_key(_job_key)
            _RELAY_JOBS.pop(_job_key, None)
    if files:
        _log.info("iOS relay orphan swept path=%s files=%d bytes=%d grace=%.0f",
                  directory, files, freed, grace)
    return {"files": files, "bytes": freed}


def _relay_sweep_all(keep: set[str]) -> dict:
    """启动/周期清扫：legacy + work 两处，宽限保护 + 每轮限量 + 轮数上限。"""
    total_files = 0
    total_bytes = 0
    rounds = 0
    for label, path, _files in _relay_scan_dirs():
        if not _relay_dir_writable(path):
            _log.info("iOS relay sweep path=%s skipped=readonly", label)
            continue
        got = _relay_sweep_orphans(path, keep)
        total_files += got["files"]
        total_bytes += got["bytes"]
        while rounds < 20:
            rounds += 1
            before = sum(size for _f, size, _m in _relay_scan_disk_at(path))
            if before <= _relay_max_bytes():
                break
            moved = _relay_enforce_quota(path, keep)
            if not moved["files"]:
                break
            total_files += moved["files"]
            total_bytes += moved["bytes"]
    if total_files:
        _log.info("iOS relay swept_total files=%d bytes=%d rounds=%d",
                  total_files, total_bytes, rounds)
    incomplete = False
    total_now = sum(size for _l, _p, fs in _relay_scan_dirs()
                    for _f, size, _m in fs)
    if total_now > _relay_max_bytes():
        incomplete = True
        _log.warning("WARN relay_sweep_incomplete bytes=%d limit=%d rounds=%d",
                     total_now, _relay_max_bytes(), rounds)
    return {"files": total_files, "bytes": total_bytes, "rounds": rounds,
            "incomplete": incomplete}


def _relay_enforce_quota(directory: str, keep: set[str] | None = None) -> dict:
    """按字节水位淘汰单个目录：mtime LRU，跳过 active/运行中，单轮限量。"""
    limit = _relay_max_bytes()
    keep_set = set(keep or ()) | _relay_active_paths()
    rows = _relay_scan_disk_at(directory)
    total = sum(size for _f, size, _m in rows)
    files = 0
    freed = 0
    for _mtime, full, size in sorted((m, f, sz) for f, sz, m in rows):
        if total - freed <= limit:
            break
        if full in keep_set:
            continue
        if files >= _RELAY_EVICT_MAX_FILES \
                or freed + size > _RELAY_EVICT_MAX_BYTES:
            break
        try:
            os.remove(full)
        except OSError:
            continue
        files += 1
        freed += size
        _job_key = _relay_path_key(full)
        if _job_key:
            _relay_unbind_key(_job_key)
            _RELAY_JOBS.pop(_job_key, None)
    if files:
        _log.info("iOS relay capacity evict path=%s files=%d bytes=%d now=%d limit=%d",
                  directory, files, freed, total - freed, limit)
    return {"files": files, "bytes": freed}


def _relay_enforce_capacity(keep: set[str]) -> tuple[int, int]:
    """全局水位：两个目录分别按 LRU 淘汰，返回 (files, bytes)。"""
    files = 0
    freed = 0
    for _label, path, _fs in _relay_scan_dirs():
        if not _relay_dir_writable(path):
            continue
        got = _relay_enforce_quota(path, keep)
        files += got["files"]
        freed += got["bytes"]
    return files, freed


def _relay_path_key(path: str) -> str:
    """反查 job key（仅用于淘汰后同步内存表，找不到返回空串）。"""
    for key, job in list(_RELAY_JOBS.items()):
        if str(job.get("path") or "") == path:
            return key
    return ""


def _relay_storage_status() -> dict:
    items = [row for _l, _p, fs in _relay_scan_dirs() for row in fs]
    return {"files": len(items), "bytes": sum(s for _p, s, _m in items),
            "limit_bytes": _relay_max_bytes(),
            "orphan_grace_s": _relay_orphan_grace()}


def _relay_kill(j: dict):
    p = j.get("proc")
    if p is not None and p.returncode is None:
        try:
            p.kill()
        except Exception:  # noqa: BLE001
            pass


def _relay_drop(key: str):
    j = _RELAY_JOBS.get(key)
    dying = None
    if j is not None:
        proc = j.get("proc")
        rc = getattr(proc, "returncode", None)
        failed = bool(j.get("error")) or (rc is not None and rc != 0)
        if failed and j.get("generation"):
            tail = j.get("stderr_tail") or b""
            if isinstance(tail, (bytes, bytearray)):
                try:
                    tail = tail.decode("utf-8", "replace")
                except Exception:  # noqa: BLE001
                    tail = ""
            dying = (str(j.get("generation")), str(j.get("reason") or j.get("error") or "remux_failed"), str(tail or ""))
        ident = [i for i, k in _RELAY_JOB_IDENTITY.items() if k == key]
    else:
        ident = []
    if dying is not None:
        # 先写墓碑、再解绑：反过来的话，两步之间到达的 play 会看不到墓碑而落到
        # "随机新代际 → 410"，正是 D 要堵的窗口。
        for _identity in ident:
            _relay_dead_note(_identity, dying[0], dying[1], dying[2])
    j = _RELAY_JOBS.pop(key, None)
    _relay_unbind_key(key)
    if not j:
        return
    # cancel不会终止已交给to_thread的索引写。与线程共用index_lock，等待
    # 在途写结束后再删文件；随后旧线程即使醒来，也会因job已出表而拒绝写入。
    lock = j.get("index_lock") or threading.Lock()
    with lock:
        _relay_kill(j)
        task = j.get("index_task")
        if task is not None and not task.done():
            task.cancel()
        try:
            os.remove(j["path"])
        except OSError:
            pass


def _relay_cleanup():
    now = time.time()
    for k, j in list(_RELAY_JOBS.items()):
        # 没有HTTP请求不代表客户端已经不需要文件：fncache可能暂停取流后继续从
        # 大偏移读取。运行中的ffmpeg一旦杀掉，同一路径只能重新生成并造成长等待；
        # 让它完成，随后仅按更长的已完成文件保留期回收磁盘。
        if j.get("active", 0) > 0 or j["proc"].returncode is None:
            continue
        if now - j["ts"] <= _RELAY_FILE_TTL:
            continue
        _relay_drop(k)
    keep = _relay_active_paths()
    _relay_sweep_all(keep)
    _relay_enforce_capacity(keep)


def _relay_only_shared_probe(j: dict) -> bool:
    """仅交付过两种资源共同的EBML魔数时，才可同URL透明切到full。"""
    return j.get("delivered", 0) <= j.get("compatible_delivered", 0)


def _relay_dead_clear_job(j: dict) -> None:
    """首个真实字节交付后清墓碑：只有这件事能证明代际是活的。"""
    key = str(j.get("key") or "")
    if not key:
        return
    for identity, bound_key in list(_RELAY_JOB_IDENTITY.items()):
        if bound_key == key:
            _relay_dead_clear(identity)


def _relay_reuse(key: str):
    """在 _RELAY_LOCK 内复用健康任务；失败任务立即删除以便重建。"""
    j = _RELAY_JOBS.get(key)
    if j is None:
        return None
    rc = j["proc"].returncode
    if rc is None or (rc == 0 and time.time() - j["ts"] < _RELAY_FILE_TTL):
        j["ts"] = time.time()
        _relay_publish_total(j)
        return j
    _relay_drop(key)
    return None


class _RelayManualPending(Exception):
    """占位线路（pansou/xiaoya manual）尚未解析出真实媒体地址。"""

    def __init__(self, kind: str, state: str, payload: dict | None = None):
        super().__init__("relay input unresolved %s %s" % (kind, state))
        self.kind = str(kind)
        self.state = str(state)
        self.payload = dict(payload or {})


_RELAY_MANUAL_POLL = 0.2


def _relay_input_wait() -> float:
    """占位线路等待解析的有界预算（秒）；调用期读环境，便于运维/用例收紧。"""
    try:
        return max(0.0, float(os.environ.get("FNM_RELAY_INPUT_WAIT") or 8.0))
    except (TypeError, ValueError):
        return 8.0


_XIAOYA_UNVERIFIED_REASONS = frozenset({
    "probe_unavailable", "not_found", "bind_timeout",
    "search_or_detail_error", "invalid_file_or_episode", "disabled",
})


def _relay_sentinel_kind(target: dict) -> str:
    """识别手动占位线路：这类 target 的 url 只是占位符，绝不能交给 ffmpeg。"""
    tgt = target or {}
    url = str(tgt.get("url") or "")
    if tgt.get("_pansou_manual") or url.startswith("pansou://"):
        return "pansou"
    if tgt.get("_xiaoya_manual") or url.startswith("xiaoya://"):
        comp = tgt.get("_xiaoya_compat") or {}
        if (url.startswith(("http://", "https://", "xiaoya-native:"))
                and tgt.get("_xiaoya_path")
                and comp.get("mode") in {"direct", "audio", "video"}
                and comp.get("reason") not in _XIAOYA_UNVERIFIED_REASONS
                and tgt.get("_xiaoya_error") not in _XIAOYA_UNVERIFIED_REASONS):
            return ""
        return "xiaoya"
    return ""


def _relay_pending_headers() -> dict:
    return {"Cache-Control": "no-store", "Retry-After": "2",
            "X-Fnmedia-Relay-Pending": "1"}


async def _relay_resolve_manual(mg: str, target: dict) -> dict:
    """路由侧解析：占位线路在事件循环内有界等待，成功返回合并后的 target。

    pansou 的搜索/转存任务必须在运行中的事件循环里调度（触发函数内部 create_task），
    所以这里不能用 to_thread；等待用 asyncio.sleep，不阻塞其它请求。
    """
    kind = _relay_sentinel_kind(target)
    if not kind:
        return target
    if kind == "xiaoya":
        _comp = (target or {}).get("_xiaoya_compat") or {}
        _reason = str(_comp.get("reason")
                      or (target or {}).get("_xiaoya_error")
                      or "invalid_file_or_episode")
        if _reason not in _XIAOYA_UNVERIFIED_REASONS:
            _reason = "invalid_file_or_episode"
        _log.info("relay xiaoya unverified reason=%s line=%s", _reason,
                  str((target or {}).get("line") or ""))
        raise _RelayManualPending(
            kind, _reason, {"status": 404, "reason": _reason})
    _mg = str(mg or "")
    budget = _relay_input_wait()
    deadline = _clock.monotonic() + budget
    state = _pansou_manual_state(_mg)
    if state == "dead":
        raise _RelayManualPending("pansou", "pansou_dead",
                                  {"status": 404, "reason": "pansou_dead"})
    if state == "need_login":
        raise _RelayManualPending("pansou", "pansou_need_login",
                                  {"status": 404, "reason": "pansou_need_login"})
    title = ""
    try:
        og = str(target.get("online_guid") or "")
        title = str((store.get_title_by_guid(og) or {}).get("title") or "")
    except Exception:  # noqa: BLE001
        title = ""
    if not state:
        _pansou_manual_arm(_mg, title, int(target.get("index") or 0))
    _pansou_manual_kick(_mg)
    while True:
        snap = _PANSOU_MAN_SNAP.get(_mg) or {}
        state = _pansou_manual_state(_mg)
        if snap.get("url") and state == "ready":
            merged = dict(target)
            merged.update({k: v for k, v in snap.items() if v not in (None, "")})
            merged["url"] = str(snap["url"])
            scheme = ("http" if str(merged.get("url") or "").startswith(("http://", "https://"))
                      else "file")
            _log.info("relay input resolved line=%s kind=%s",
                      str(merged.get("line") or ""), scheme)
            return merged
        if state == "dead":
            _log.info("relay input pansou dead mg=%s err=%s",
                      _mg, _PANSOU_MAN_ERR.get(_mg, ""))
            raise _RelayManualPending("pansou", "pansou_dead",
                                      {"status": 404, "reason": "pansou_dead"})
        if state == "need_login":
            raise _RelayManualPending("pansou", "pansou_need_login",
                                      {"status": 404, "reason": "pansou_need_login"})
        if _clock.monotonic() >= deadline:
            raise _RelayManualPending("pansou", "pending",
                                      {"status": 503, "retry_after": "2",
                                       "headers": _relay_pending_headers()})
        await asyncio.sleep(min(_RELAY_MANUAL_POLL, 0.05))


def _relay_manual_pending_response(pend: "_RelayManualPending",
                                   line: str = "", wait_ms: int = 0) -> Response:
    """pending → 503+Retry-After+Pending 头；明确失败 → 404+reason；都不带哨兵。"""
    payload = dict(pend.payload or {})
    reason = str(payload.get("reason") or pend.state or "pending")
    status = int(payload.get("status") or 503)
    if status == 503:
        reason = "pending"
    _log.info("relay input unresolved line=%s reason=%s wait_ms=%d",
              str(line or ""), reason, int(wait_ms))
    if status == 503:
        headers = dict(payload.get("headers") or _relay_pending_headers())
        headers.setdefault("Cache-Control", "no-store")
        headers.setdefault("Retry-After", "2")
        headers.setdefault("X-Fnmedia-Relay-Pending", "1")
        return Response("线路正在解析，请稍后重试", status_code=503, headers=headers)
    headers = {"Cache-Control": "no-store",
               "X-Fnmedia-Relay-Manual": "%s:%s" % (pend.kind, reason)}
    return JSONResponse({"code": 404, "error_code": _play_link_error("line_not_ready"),
                         "reason": reason, "msg": "线路暂无可用资源"},
                        status_code=404, headers=headers)


def _relay_input_args(target: dict) -> list[str]:
    """ffmpeg/ffprobe 共用输入 UA/鉴权头。

    普通 CMS 延续真机验证过的“不额外带 Referer”策略；需解析/专有源显式声明的
    Referer 则是播放契约的一部分，必须与 Cookie/Authorization 一起传到分片和密钥。
    """
    if target.get("_xiaoya_manual") and target.get("_xiaoya_ffmpeg_args"):
        args = [str(value) for value in target["_xiaoya_ffmpeg_args"]]
    else:
        raw = target.get("headers") or {}
        headers = {str(k).lower(): str(v) for k, v in raw.items()}
        ua = headers.get("user-agent") or "Mozilla/5.0"
        args = ["-user_agent", ua.replace("\r", " ").replace("\n", " ")]
        full = bool(target.get("_relay_full_headers") or target.get("xsrc")
                    or any(target.get(k) for k in ("catvod", "drpy", "guard", "spider_src")))
        names = ["cookie", "origin", "authorization"] + (["referer"] if full else [])
        labels = {"cookie": "Cookie", "origin": "Origin",
                  "authorization": "Authorization", "referer": "Referer"}
        lines = []
        for name in names:
            value = headers.get(name, "")
            if value:
                value = value.replace("\r", " ").replace("\n", " ")
                lines.append(f"{labels[name]}: {value}\r\n")
        if lines:
            args += ["-headers", "".join(lines)]
    # 生产 args 只有编码/头参数，永不携带输入标记或占位地址；出现即契约被破坏。
    # 静默清洗会留下悬空 `-i`（ffmpeg 会吞下一个 token），头值里的 protocol 哨兵
    # 更会被 ffmpeg 当 URL 打开，所以一律中止而不是过滤。
    # 头值也要扫：未进入 args 的头同样可能被上游污染，透传出去就会被当 URL 打开。
    scan = list(args)
    if not target.get("_xiaoya_manual"):
        scan += [str(v) for v in (target.get("headers") or {}).values()]
    for arg in scan:
        if arg in ("-i", "-input"):
            raise _RelayManualPending(_relay_sentinel_kind(target) or "xiaoya", "invalid_input_args")
        if "pansou://" in arg or "xiaoya://" in arg:
            raise _RelayManualPending(_relay_sentinel_kind(target) or "xiaoya", "invalid_input_args")
    return args


def _relay_codec_args(target: dict) -> list[str]:
    """按需兼容输出；原CMS保持-c copy，小雅不全局重编码。"""
    compat = target.get("_xiaoya_compat") or {}
    mode = compat.get("mode", "direct")
    if mode not in ("audio", "video"):
        return ["-c", "copy"]
    audio = int(compat.get("selected_audio_index", -1) or -1)
    args = ["-map", "0:v:0"]
    args += ["-map", f"0:{audio}?"] if audio >= 0 else ["-map", "0:a:0?"]
    if mode == "video":
        # 全局relay硬上限约束任务数；视频线程也有界，不无条件启动4K重编码。
        args += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
                 "-pix_fmt", "yuv420p", "-threads", "2"]
    else:
        args += ["-c:v", "copy"]
    args += ["-c:a", "aac", "-b:a", "192k", "-ac", "2"]
    return args


def _ebml_next(buf: bytes, offset: int, limit: int):
    """读取一个 EBML 元素边界；未知大小只允许由调用方限定在已知父元素内。"""
    start = offset
    if offset >= limit:
        return None
    first = buf[offset]
    mask, id_len = 0x80, 1
    while id_len <= 4 and not (first & mask):
        mask >>= 1
        id_len += 1
    if id_len > 4 or offset + id_len >= limit:
        return None
    element_id = int.from_bytes(buf[offset:offset + id_len], "big")
    offset += id_len
    first = buf[offset]
    mask, size_len = 0x80, 1
    while size_len <= 8 and not (first & mask):
        mask >>= 1
        size_len += 1
    if size_len > 8 or offset + size_len > limit:
        return None
    size = first & (mask - 1)
    for value in buf[offset + 1:offset + size_len]:
        size = (size << 8) | value
    data_start = offset + size_len
    end = limit if size == (1 << (7 * size_len)) - 1 else data_start + size
    if end > limit:
        return None
    return element_id, start, data_start, end


def _ebml_file_next(src, offset: int, limit: int):
    """只读文件中的EBML头，声明长度可大于当前文件，不读媒体payload。"""
    start = offset
    if offset >= limit:
        return None
    src.seek(offset)
    head = src.read(12)
    if len(head) < 2:
        return None
    first = head[0]
    mask, id_len = 0x80, 1
    while id_len <= 4 and not (first & mask):
        mask >>= 1
        id_len += 1
    if id_len > 4 or id_len >= len(head):
        return None
    element_id = int.from_bytes(head[:id_len], "big")
    pos = id_len
    first = head[pos]
    mask, size_len = 0x80, 1
    while size_len <= 8 and not (first & mask):
        mask >>= 1
        size_len += 1
    if size_len > 8 or pos + size_len > len(head):
        return None
    size = first & (mask - 1)
    for value in head[pos + 1:pos + size_len]:
        size = (size << 8) | value
    data_start = start + pos + size_len
    unknown = size == (1 << (7 * size_len)) - 1
    end = limit if unknown else data_start + size
    return element_id, start, data_start, end, not unknown


def _ebml_encode_uint(value: int) -> bytes:
    value = int(value)
    if value < 0:
        raise ValueError("EBML uint cannot be negative")
    return value.to_bytes(max(1, (value.bit_length() + 7) // 8), "big")


def _ebml_encode_size(size: int, width: int = 0) -> bytes:
    """EBML VINT size；全1保留给unknown size，不能用作普通元素长度。"""
    for n in range(max(1, int(width)), 9):
        if size < (1 << (7 * n)) - 1:
            return (size | (1 << (7 * n))).to_bytes(n, "big")
    raise ValueError("EBML size is too large")


def _ebml_encode_element(element_id: int, payload: bytes,
                         size_width: int = 0) -> bytes:
    return (_ebml_encode_uint(element_id)
            + _ebml_encode_size(len(payload), size_width) + payload)


def _mkv_index_header(buf: bytes, file_size: int) -> dict | None:
    """定位预留Void、首个Cluster、视频轨及TimecodeScale。"""
    ebml = _ebml_next(buf, 0, min(len(buf), file_size))
    if not ebml or ebml[0] != 0x1A45DFA3:
        return None
    seg = _ebml_next(buf, ebml[3], file_size)
    if not seg or seg[0] != 0x18538067:
        return None
    segment_data = seg[2]
    pos = segment_data
    reserve = None
    first_cluster = None
    video_track = 1
    scale = 1_000_000
    while pos < len(buf):
        item = _ebml_next(buf, pos, len(buf))
        if not item:
            break
        eid, start, data_start, end = item
        if eid == 0x1F43B675:
            first_cluster = start
            break
        if eid == 0xEC and end - start >= 4096 and reserve is None:
            reserve = (start, end)
        elif eid == 0x1549A966:  # Info
            child = data_start
            while child < end:
                part = _ebml_next(buf, child, end)
                if not part:
                    break
                cid, _cs, ds, ce = part
                if cid == 0x2AD7B1:
                    scale = int.from_bytes(buf[ds:ce], "big") or scale
                child = ce
        elif eid == 0x1654AE6B:  # Tracks
            child = data_start
            while child < end:
                entry = _ebml_next(buf, child, end)
                if not entry:
                    break
                eid2, _es, ds2, ee = entry
                if eid2 == 0xAE:
                    number, track_type = 0, 0
                    field = ds2
                    while field < ee:
                        part = _ebml_next(buf, field, ee)
                        if not part:
                            break
                        fid, _fs, ds3, fe = part
                        if fid == 0xD7:
                            number = int.from_bytes(buf[ds3:fe], "big")
                        elif fid == 0x83:
                            track_type = int.from_bytes(buf[ds3:fe], "big")
                        field = fe
                    if track_type == 1 and number:
                        video_track = number
                child = ee
        pos = end
    if reserve is None:
        return None
    return {"segment_data": segment_data, "index_start": reserve[0],
            "index_end": reserve[1], "first_cluster": first_cluster or reserve[1],
            "track": video_track, "scale": scale}


def _mkv_index_payload(segment_data: int, index_start: int, capacity: int,
                       cues: list[tuple[int, int]], track: int) -> bytes:
    """生成预留区前缀；剩余Void只写头，payload可保留旧字节。"""
    cue_points = []
    for cue_time, cluster_pos in cues:
        tracks = (_ebml_encode_element(0xF7, _ebml_encode_uint(track))
                  + _ebml_encode_element(0xF1, _ebml_encode_uint(cluster_pos)))
        cue_points.append(_ebml_encode_element(
            0xBB, _ebml_encode_element(0xB3, _ebml_encode_uint(cue_time))
            + _ebml_encode_element(0xB7, tracks)))
    cues_payload = b"".join(cue_points)

    def build(seek_width: int) -> tuple[bytes, bytes]:
        # SeekPosition的值长度会影响SeekHead自身长度，迭代到稳定。
        cues_pos = index_start + 32 - segment_data
        seek_head = b""
        for _ in range(4):
            seek = (_ebml_encode_element(0x53AB, b"\x1c\x53\xbb\x6b")
                    + _ebml_encode_element(0x53AC, _ebml_encode_uint(cues_pos)))
            seek_head = _ebml_encode_element(
                0x114D9B74, _ebml_encode_element(0x4DBB, seek), seek_width)
            actual = index_start + len(seek_head) - segment_data
            if actual == cues_pos:
                break
            cues_pos = actual
        return seek_head, _ebml_encode_element(0x1C53BB6B, cues_payload)

    # SeekHead优先用2字节size，给“只剩1字节无法构成Void”的情况留1字节余量。
    for width in (2, 1):
        seek_head, cues_el = build(width)
        remaining = capacity - len(seek_head) - len(cues_el)
        if remaining < 0 or remaining == 1:
            continue
        void_header = b""
        if remaining:
            for n in range(1, 9):
                void_size = remaining - 1 - n
                if void_size < 0:
                    continue
                try:
                    size = _ebml_encode_size(void_size, n)
                except ValueError:
                    continue
                if len(size) == n:
                    void_header = _ebml_encode_uint(0xEC) + size
                    break
            if not void_header:
                continue
        return seek_head + cues_el + void_header
    raise ValueError("MKV cue index exceeds reserved space")


def _wait_process_stopped(pid: int, timeout: float = 0.1) -> bool:
    """等待SIGSTOP真正生效；只有stopped状态才保证没有进行中的文件write。"""
    deadline = _clock.monotonic() + timeout
    while _clock.monotonic() < deadline:
        try:
            with open(f"/proc/{pid}/stat", "rb") as src:
                stat = src.read()
            state = stat[stat.rfind(b")") + 2:stat.rfind(b")") + 3]
            if state in (b"T", b"t"):
                return True
            if state in (b"Z", b"X", b"x"):
                return False
        except OSError:
            return False
        time.sleep(0.001)
    return False


def _mkv_write_active_index(j: dict, payload: bytes) -> bool:
    """等待producer真实停止后校验并写活动索引，闭合跨进程check-write竞态。"""
    proc = j["proc"]
    pid = getattr(proc, "pid", None)
    if proc.returncode is not None or not pid:
        return False
    try:
        os.kill(pid, signal.SIGSTOP)
    except (ProcessLookupError, PermissionError, OSError):
        return False
    try:
        if not _wait_process_stopped(pid) or proc.returncode is not None:
            return False
        with open(j["path"], "r+b", buffering=0) as out:
            out.seek(int(j["index_start"]))
            previous = j.get("index_written")
            if previous:
                # 只能在上次自己写入的前缀上更新；若ffmpeg已写最终Cues立即放弃。
                if out.read(len(previous)) != previous:
                    return False
            elif out.read(1) != b"\xec":
                return False
            out.seek(int(j["index_start"]))
            if out.write(payload) != len(payload):
                raise OSError("short MKV index write")
        j["index_written"] = payload
        return True
    finally:
        try:
            os.kill(pid, signal.SIGCONT)
        except (ProcessLookupError, PermissionError, OSError):
            pass


def _mkv_read_final_index(j: dict) -> bool:
    """完成后只读取ffmpeg最终Cues和实际媒体覆盖，绝不写文件。"""
    try:
        size = os.path.getsize(j["path"])
        with open(j["path"], "rb") as src:
            head = src.read(min(size, 2 * 1024 * 1024))
        layout = _mkv_index_header(head, size)
        if not layout:
            return False
        j.update(layout)
        segment_data = int(layout["segment_data"])
        first_cluster = int(layout["first_cluster"])
        track = int(layout.get("track") or 1)
        cues = []
        pos = segment_data
        while pos < first_cluster:
            item = _ebml_next(head, pos, first_cluster)
            if not item:
                break
            eid, _start, data_start, end = item
            if eid != 0x1C53BB6B:
                pos = end
                continue
            child = data_start
            while child < end:
                point = _ebml_next(head, child, end)
                if not point:
                    break
                pid, _ps, pds, pe = point
                if pid == 0xBB:
                    field = pds
                    cue_time = None
                    cue_pos = None
                    while field < pe:
                        part = _ebml_next(head, field, pe)
                        if not part:
                            break
                        fid, _fs, fds, fe = part
                        if fid == 0xB3:
                            cue_time = int.from_bytes(head[fds:fe], "big")
                        elif fid == 0xB7:
                            tp = fds
                            cue_track = None
                            while tp < fe:
                                tf = _ebml_next(head, tp, fe)
                                if not tf:
                                    break
                                tid, _ts, tds, te = tf
                                if tid == 0xF7:
                                    cue_track = int.from_bytes(head[tds:te], "big")
                                elif tid == 0xF1:
                                    cue_pos = int.from_bytes(head[tds:te], "big")
                                tp = te
                            if cue_track not in (None, track):
                                cue_pos = None
                        field = fe
                    if cue_time is not None and cue_pos is not None:
                        cues.append((cue_time, cue_pos))
                child = pe
            pos = end
        if cues:
            j["cues"] = sorted(set(cues))
            scale = int(layout.get("scale") or 1_000_000)
            relative_end = max(t for t, _p in cues) * scale / 1_000_000_000
            j["media_end"] = (relative_end + _relay_timeline_start(j)
                              if j.get("zero_based") else relative_end)
        j["index_finalized"] = True
        return bool(j.get("cues"))
    except (OSError, ValueError, OverflowError, IndexError):
        return False


def _mkv_simpleblock_keyframe(src, data_start: int, end: int, track: int) -> bool:
    """SimpleBlock的track number + flags；仅视频关键帧允许进入Cues。"""
    src.seek(data_start)
    raw = src.read(min(16, end - data_start))
    if len(raw) < 4:
        return False
    first = raw[0]
    mask, length = 0x80, 1
    while length <= 8 and not (first & mask):
        mask >>= 1
        length += 1
    if length > 8 or len(raw) < length + 3:
        return False
    number = first & (mask - 1)
    for value in raw[1:length]:
        number = (number << 8) | value
    return number == track and bool(raw[length + 2] & 0x80)


def _mkv_update_active_index_locked(j: dict) -> bool:
    """调用方已持index_lock；逐个头扫描，cluster payload再大也不进内存。"""
    try:
        size = os.path.getsize(j["path"])
        with open(j["path"], "rb") as src:
            if not j.get("index_scan"):
                head = src.read(min(size, 2 * 1024 * 1024))
                layout = _mkv_index_header(head, size)
                if not layout:
                    return False
                j.update(layout)
                j["index_scan"] = layout["first_cluster"]
            scan = int(j["index_scan"])
            cues = []
            pos = scan
            while pos < size:
                item = _ebml_file_next(src, pos, size)
                if not item:
                    break
                eid, start, data_start, end, known_size = item
                # known-size且end==size的最后一个Cluster已完整落盘，可以立即索引；
                # unknown-size末尾或声明长度超过当前文件才需要等待更多字节。
                if end > size or (end == size and not known_size):
                    break
                if eid == 0x1F43B675:
                    child = data_start
                    cue_time = None
                    keyframe = False
                    while child < end:
                        part = _ebml_file_next(src, child, end)
                        if not part:
                            break
                        cid, _cs, ds, ce, _known = part
                        if cid == 0xE7:
                            src.seek(ds)
                            raw = src.read(ce - ds)
                            if len(raw) != ce - ds:
                                break
                            cue_time = int.from_bytes(raw, "big")
                        elif cid == 0xA3:
                            keyframe = _mkv_simpleblock_keyframe(
                                src, ds, ce, int(j.get("track") or 1))
                        if cue_time is not None and keyframe:
                            break
                        child = ce
                    if cue_time is not None and keyframe:
                        cues.append((cue_time, start - int(j["segment_data"])))
                pos = end
        if not cues:
            # 没有关键帧的Cluster可以安全跳过；有待写Cues时则必须先写成功。
            j["index_scan"] = pos
            return False
        merged = list(j.get("cues") or []) + cues
        payload = _mkv_index_payload(
            int(j["segment_data"]), int(j["index_start"]),
            int(j["index_end"]) - int(j["index_start"]),
            merged, int(j.get("track") or 1))
        if not _mkv_write_active_index(j, payload):
            # SIGSTOP超时、ffmpeg收尾等瞬时失败不得提交扫描游标；
            # 下次从旧位置重扫，避免已发现Cues永久丢失。
            return False
        j["index_scan"] = pos
        j["cues"] = merged
        scale = int(j.get("scale") or 1_000_000)
        relative_end = max(t for t, _p in cues) * scale / 1_000_000_000
        media_end = (relative_end + _relay_timeline_start(j)
                     if j.get("zero_based") else relative_end)
        j["media_end"] = max(float(j.get("media_end") or 0), media_end)
        return True
    except (OSError, ValueError, OverflowError, IndexError):
        return False


def _mkv_update_index(j: dict) -> bool:
    """活动中安全写索引；ffmpeg完成后只采用其最终Cues。"""
    lock = j.setdefault("index_lock", threading.Lock())
    with lock:
        key = j.get("key")
        if j.get("index_task") is not None and key and _RELAY_JOBS.get(key) is not j:
            # drop已淘汰此job：取消to_thread的await并不会终止已运行线程，
            # 绝不能让旧worker打开并写入同路径的新job文件。
            return False
        proc = j["proc"]
        if proc.returncode not in (None, 0) or j.get("index_full"):
            return bool(j.get("cues"))
        if j.get("index_finalized"):
            return bool(j.get("cues"))
        if proc.returncode == 0:
            return _mkv_read_final_index(j)
        result = _mkv_update_active_index_locked(j)
        if proc.returncode == 0:
            return _mkv_read_final_index(j)
        return result


def _mkv_has_media_cluster(path: str) -> bool:
    """完成的 MKV 必须有 Segment→Cluster；非空 EBML/Tracks 头不等于有媒体。

    只逐个读取 EBML 头并跳过 payload，不能用固定前缀判断：1MiB 的
    reserve_index_space 会把首个 Cluster 推到边界后，已知 Segment 总长
    也可能远大于当前可读前缀。
    """
    try:
        with open(path, "rb") as src:
            limit = os.fstat(src.fileno()).st_size
            offset = 0
            while offset < limit:
                element = _ebml_file_next(src, offset, limit)
                if element is None:
                    return False
                eid, _start, data_start, end, _known = element
                if eid == 0x18538067:
                    offset = data_start
                    break
                offset = end
            else:
                return False
            while offset < limit:
                element = _ebml_file_next(src, offset, limit)
                if element is None:
                    return False
                eid, _start, _data_start, end, _known = element
                if eid == 0x1F43B675:
                    return True
                offset = end
    except (OSError, ValueError, TypeError):
        pass
    return False


def _mkv_segment_layout(path: str, actual: int) -> tuple | None:
    """返回Segment的size字段位置；只读EBML头，不加载媒体payload。"""
    try:
        with open(path, "rb") as src:
            offset = 0
            while offset < actual:
                element = _ebml_file_next(src, offset, actual)
                if element is None:
                    return None
                eid, start, data_start, end, known = element
                if eid == 0x18538067:
                    src.seek(start)
                    head = src.read(max(1, data_start - start))
                    if not head:
                        return None
                    id_width, mask = 1, 0x80
                    while id_width < 4 and not head[0] & mask:
                        id_width += 1
                        mask >>= 1
                    size_offset = start + id_width
                    width = data_start - size_offset
                    if width < 1 or width > 8:
                        return None
                    return start, data_start, end, known, size_offset, width
                if end <= offset:
                    return None
                offset = end
    except (OSError, ValueError, TypeError):
        return None
    return None


def _relay_finalize_file_size(j: dict) -> bool:
    """用合法MKV Void兑现已公布总长，并同步known-size Segment边界。"""
    if j["proc"].returncode != 0:
        return False
    lock = j.setdefault("index_lock", threading.Lock())
    with lock:
        key = j.get("key")
        if (key and j.get("index_task") is not None
                and _RELAY_JOBS.get(key) is not j):
            return False  # 旧to_thread不得给同路径的新任务补尾
        try:
            path = j["path"]
            actual = os.path.getsize(path)
            total = max(actual, int(j.get("published_total")
                                    or j.get("size_est") or 0))
            if total - actual > _RELAY_PAD_MAX:
                # 估值远大于实测：不补几十/几百MB 的 Void，把总长收敛到真实大小。
                j["published_total"] = actual
                j["size_est"] = actual
                if key:
                    _RELAY_PUBLISHED_TOTAL[key] = actual
                j["size_finalized"] = True
                _log.info("iOS relay final size converged file=%s bytes=%d",
                          os.path.basename(path), actual)
                return True
            if total - actual == 1:
                # 最短EBML元素是2字节；唯一无法精确填充的gap向上修正1字节。
                total = actual + 2
            j["published_total"] = total
            j["size_est"] = total
            if key:
                _RELAY_PUBLISHED_TOTAL[key] = max(
                    total, _RELAY_PUBLISHED_TOTAL.get(key, 0))
            if j.get("size_finalized") and actual == total:
                return True
            if not _mkv_has_media_cluster(path):
                return False
            gap = total - actual
            segment = _mkv_segment_layout(path, actual) if gap > 0 else None
            encoded_segment_size = None
            if gap > 0:
                if segment is None:
                    return False
                _start, data_start, end, known, size_offset, width = segment
                if known:
                    if end != actual:
                        return False  # 不猜测非生产布局，避免把Void放到Segment之外。
                    encoded_segment_size = _ebml_encode_size(total - data_start, width)
                    if encoded_segment_size is None or len(encoded_segment_size) != width:
                        return False  # 新长度若需更宽VINT，绝不能覆盖首个payload字节。
            if gap > 0:
                with open(path, "r+b", buffering=0) as out:
                    out.seek(actual)
                    void_width = gap - 1 if gap < 9 else 8
                    payload = gap - 1 - void_width
                    out.write(b"\xec" + _ebml_encode_size(payload, void_width))
                    if payload > 0:
                        # Void内容由空洞提供，读取仍全为零；不为估值误差实写数百MB。
                        out.seek(payload - 1, 1)
                        out.write(b"\0")
                    if encoded_segment_size is not None:
                        out.seek(size_offset)
                        out.write(encoded_segment_size)
                _log.info("iOS relay final size file=%s bytes=%s total=%s padding=%s",
                          os.path.basename(path), actual, total, gap)
            j["size_finalized"] = True
            return True
        except (OSError, ValueError, TypeError, OverflowError):
            return False


def _mkv_write_duration(path: str, seconds: float) -> bool:
    """在 ffmpeg 预留的 Info/Void 中原位写入 Duration，绝不改变文件长度。

    ffmpeg 通常只在 remux 完成时把 11 字节 Void 改为 Duration。只接受严格的
    Segment→Info 结构、8 字节 double 和恰好等长的 Void；任何不兼容都安全跳过。
    """
    try:
        seconds = float(seconds)
        if not math.isfinite(seconds) or seconds <= 0:
            return False
        with open(path, "rb") as src:
            buf = src.read(1024 * 1024)
        limit = len(buf)
        offset, segment = 0, None
        while offset < limit:
            element = _ebml_next(buf, offset, limit)
            if element is None:
                return False
            eid, _start, data_start, end = element
            if eid == 0x18538067:  # Segment
                segment = (data_start, end)
                break
            offset = end
        if segment is None:
            return False
        offset, segment_end = segment
        info = None
        while offset < segment_end:
            element = _ebml_next(buf, offset, segment_end)
            if element is None:
                return False
            eid, _start, data_start, end = element
            if eid == 0x1549A966:  # Info
                info = (data_start, end)
                break
            if eid == 0x1F43B675:  # Cluster：Info 已不会再出现
                return False
            offset = end
        if info is None:
            return False
        offset, info_end = info
        scale, duration_element, void_element = 1_000_000, None, None
        while offset < info_end:
            element = _ebml_next(buf, offset, info_end)
            if element is None:
                return False
            eid, start, data_start, end = element
            if eid == 0x2AD7B1 and 0 < end - data_start <= 8:  # TimecodeScale
                scale = int.from_bytes(buf[data_start:end], "big")
            elif eid == 0x4489 and end - data_start == 8:  # Duration
                duration_element = element
            elif eid == 0xEC and end - start == 11:  # ffmpeg 的 Duration 占位 Void
                void_element = element
            offset = end
        if scale <= 0:
            return False
        ticks = seconds * 1_000_000_000 / scale
        if not math.isfinite(ticks) or ticks <= 0:
            return False
        payload = struct.pack(">d", ticks)
        if duration_element is not None:
            _eid, _start, data_start, end = duration_element
            current = struct.unpack(">d", buf[data_start:end])[0]
            if math.isfinite(current) and current > 0:
                return True
            write_at, old, new = data_start, buf[data_start:end], payload
        elif void_element is not None:
            _eid, start, _data_start, end = void_element
            write_at, old = start, buf[start:end]
            new = b"\x44\x89\x88" + payload
        else:
            return False
        with open(path, "r+b", buffering=0) as out:
            out.seek(write_at)
            if out.read(len(old)) != old:
                return False
            out.seek(write_at)
            return out.write(new) == len(new)
    except (OSError, OverflowError, ValueError, struct.error):
        return False


def _relay_write_duration(j: dict):
    if (j.get("duration_header") or j["proc"].returncode is not None
            or float(j.get("duration") or 0) <= 0):
        return
    if j.get("zero_based") and not j.get("origin_resolved"):
        # 真实关键帧原点未确定前绝不提交请求点Duration，避免worker先写1353、
        # probe晚到1417.6后旧值无法改写的竞态（STALE_DURATION）。
        return
    start = _relay_timeline_start(j)
    timeline_duration = max(0.0, float(j["duration"]) - start)
    if timeline_duration > 0 and _mkv_write_duration(j["path"], timeline_duration):
        j["duration_header"] = True


async def _relay_refresh_index(j: dict, force: bool = False):
    """限频在后台线程更新活动索引，避免Range读路径同步扫描大文件。"""
    if j["proc"].returncode not in (None, 0) or j.get("index_finalized"):
        return
    now = _clock.monotonic()
    if not force and now - float(j.get("index_refresh") or 0) < 1.0:
        return
    j["index_refresh"] = now
    await asyncio.to_thread(_mkv_update_index, j)


async def _relay_index_worker(j: dict):
    """由媒体生产任务持续更新索引，绝不依赖客户端继续发Range请求。

    客户端在EOF等待或取消请求后，ffmpeg仍会继续产出；若只由HTTP路径刷新，
    Cues会永久停在最后一次请求的位置，播放器便一直等不到可seek的新索引。
    """
    try:
        while True:
            try:
                if os.path.getsize(j["path"]) >= 4096:
                    _relay_write_duration(j)
            except OSError:
                pass
            if j["proc"].returncode == 0:
                await asyncio.to_thread(_relay_finalize_file_size, j)
            await _relay_refresh_index(j)
            if j["proc"].returncode is not None:
                # 正常完成时只读采用ffmpeg最终Cues；失败则立即退出，绝不补写。
                await _relay_refresh_index(j, force=True)
                return
            await asyncio.sleep(0.5)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        _log.exception("iOS relay index worker failed file=%s",
                       os.path.basename(j.get("path", "")))


_RELAY_STDERR_TAIL = 400


async def _relay_drain_stderr_fd(fd: int, job: dict) -> None:
    """从自有 stderr 管道 fd 收集末段。

    不走 asyncio 子进程的读管道：那条管道在关环竞态下会让
    `loop.subprocess_exec` 卡在 `_wait()`（CPython 3.11），而这里只需一个线程读完。
    """

    def _tail() -> None:
        tail = bytearray()
        try:
            while True:
                try:
                    chunk = os.read(fd, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                tail += chunk
                if len(tail) > _RELAY_STDERR_TAIL:
                    del tail[:len(tail) - _RELAY_STDERR_TAIL]
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
            job["stderr_tail"] = bytes(tail[-_RELAY_STDERR_TAIL:])

    try:
        await asyncio.to_thread(_tail)
    except Exception:  # noqa: BLE001
        pass


def _relay_spawn_background(target: dict, request: Request = None):
    """后台预热：直接排 task（保持与旧调用同一调度形态），仅用回调吞占位线异常。

    2026-11-27 事故：pansou 占位线预热让 _RelayManualPending 从无人 await 的
    task 抛出（journal: future: <Task ... exception=_RelayManualPending>）。
    这里不改 task 创建时机，只在 done 回调里记账；503/404 只在请求上下文映射。"""
    task = asyncio.create_task(_ensure_relay_job(target, request))
    key = _relay_key(target)

    def _mark(kind: str, exc: BaseException) -> None:
        # 失败壳必须落到 job 上再解绑/移除：只记日志等于没修——
        # 下一次请求会复用它（永久 502）或永远等它（无限 503）。
        j = _RELAY_JOBS.get(key)
        if j is not None:
            j["error"] = kind
            j["reason"] = str(exc)
            j["error_at"] = time.time()
        _relay_unbind_key(key)
        _RELAY_JOBS.pop(key, None)

    def _settle(t: "asyncio.Task") -> None:
        try:
            exc = t.exception()
        except asyncio.CancelledError:
            return
        if isinstance(exc, _RelayManualPending):
            _log.info("relay bg job unresolved kind=%s reason=%s line=%s job=%s",
                      exc.kind, exc.state, str(target.get("line") or ""), key)
            _mark("pending", exc)
        elif exc is not None:
            _log.warning("relay bg job failed job=%s line=%s reason=%r", key,
                         str(target.get("line") or ""), exc)
            _mark("failed", exc)

    task.add_done_callback(_settle)
    return task


async def _ensure_relay_job(target: dict, request: Request = None) -> dict:
    """单飞启动/复用渐进MKV；小雅兼容任务复用同一Range/索引/代际管线。"""
    generation_identity = str(target.get("_relay_gid") or "")
    sentinel = _relay_sentinel_kind(target)
    if target.get("_xiaoya_manual"):
        target, _meta, _compat = await _xiaoya_prepare(target, request)
        # prepare 之后必须重判：旧 sentinel 是占位期的结论，留着会把已解析的
        # target 永久钉成 pending（今天 App 小雅转码线必 404 的第二道闸）。
        sentinel = _relay_sentinel_kind(target)
        if sentinel:
            # 兜底：任何调用方都别把占位地址交给 ffmpeg（占位是菜单/二维码用的）。
            raise _RelayManualPending(sentinel, "pending")
        if _compat.get("mode", "direct") not in ("audio", "video"):
            raise ValueError("小雅该客户端无需兼容转码，应走原画direct")
    elif _relay_sentinel_kind(target):
        raise _RelayManualPending(_relay_sentinel_kind(target), "pending")
    resume = int(target.get("_relay_start") or 0)
    if (not target.get("_relay_start") and request is not None
            and _client_of(request).kind == clientmod.IOS):
        resume = _ios_resume_seconds(target, request)
    target = dict(target, _relay_start=resume)
    key = _relay_key(target)
    requested_key = key
    full_key = _RELAY_RESUME_FALLBACK.get(requested_key)
    if full_key:
        # 映射不随文件TTL失效：full被清理后也只能在同URL下重建full。
        resume = 0
        target = dict(target, _relay_start=0)
        key = full_key
    else:
        alias = _RELAY_REUSE_ALIAS.get(requested_key)
        if alias:
            key, resume = alias
            target = dict(target, _relay_start=resume)
            alias_full = _RELAY_RESUME_FALLBACK.get(key)
            if alias_full:
                resume = 0
                target = dict(target, _relay_start=0)
                key = alias_full

    def reuse_identity():
        # mint 期预热创建的 job 没有 URL 身份；mint 已把身份绑到该 job，
        # 这里按身份取回，保证 play 的 g 与在跑 job 的代际一致（否则必 410）。
        # 只复用"活着且没标错"的 job：一次 ffmpeg 失败后若继续返回坏 job，
        # 同一 URL 会永久 502 且用户无法重试（解绑后落回 spawn 老路）。
        if not generation_identity:
            return None
        ident_key = _RELAY_JOB_IDENTITY.get(generation_identity, "")
        if not ident_key:
            return None
        bound = _RELAY_JOBS.get(ident_key)
        if bound is None or bound.get("error"):
            _relay_unbind_key(ident_key)
            return None
        _RELAY_REUSE_ALIAS[requested_key] = (ident_key, int(bound.get("start") or 0))
        return _relay_reuse(ident_key)

    def reuse_covering():
        if resume <= 0:
            return None
        covering = _relay_covering_job(target, resume)
        if covering is not None:
            _RELAY_REUSE_ALIAS[requested_key] = (
                covering["key"], int(covering.get("start") or 0))
        return covering

    def fallback_to_full(failed_key: str):
        nonlocal target, key, resume
        _relay_drop(failed_key)
        resume = 0
        target = dict(target, _relay_start=0)
        key = _relay_key(target)
        _RELAY_RESUME_FALLBACK[failed_key] = key

    needs_resolve = any(target.get(k) for k in
                        ("resolve", "redirect", "xsrc", "catvod", "drpy", "guard", "spider_src"))
    if request is not None and needs_resolve:
        # 每个 Range 都会经过这里：健康任务直接复用，不能重复解析分享页/专有源。
        async with _RELAY_LOCK:
            failed = _RELAY_JOBS.get(key)
            if resume and failed and failed["proc"].returncode not in (None, 0):
                if not _relay_only_shared_probe(failed):
                    # 客户端已按suffix偏移取过不兼容字节，同URL绝不能换成full。
                    return failed
                fallback_to_full(key)
            _relay_cleanup()
            j = _relay_reuse(key)
            if j is not None:
                return j
            covering = reuse_covering()
            if covering is not None:
                return covering
            j = reuse_identity()
            if j is not None:
                return j
        # 只在真正需要解析的后台任务里联网；普通 CMS 直链没有额外起播探测。
        target = dict(target, _relay_full_headers=True)
        target = await _resolve_if_needed(target, request) or target
        target = dict(target, _relay_start=resume)
    if not target.get("url"):
        raise ValueError("relay 未解析出媒体地址")
    # stream/list、stream、play/play 会连续预热同一目标；锁内二次检查，避免多个
    # 调用都在登记任务前 await spawn，进而重复启动 ffmpeg 写同一路径。
    async with _RELAY_LOCK:
        failed = _RELAY_JOBS.get(key)
        if resume and failed and failed["proc"].returncode not in (None, 0):
            if not _relay_only_shared_probe(failed):
                # 已交付不兼容suffix后只允许读同一文件或报可重试错误。
                return failed
            fallback_to_full(key)
        _relay_cleanup()
        j = _relay_reuse(key)
        if j is not None:
            return j
        covering = reuse_covering()
        if covering is not None:
            return covering
        j = reuse_identity()
        if j is not None:
            return j
        while len(_RELAY_JOBS) >= _RELAY_MAX_JOBS:
            # 软上限只淘汰已完成且空闲的文件；达到硬上限前允许正在生成的任务
            # 暂时超额，避免第四个请求把前三路ffmpeg杀掉后迫使客户端重新下载。
            completed = [k for k, old in _RELAY_JOBS.items()
                         if old.get("active", 0) <= 0
                         and old["proc"].returncode is not None]
            if completed:
                ok = min(completed, key=lambda k: _RELAY_JOBS[k]["ts"])
            elif len(_RELAY_JOBS) < _RELAY_HARD_MAX_JOBS:
                break
            else:
                ok = min(_RELAY_JOBS, key=lambda k: _RELAY_JOBS[k]["ts"])
            _relay_drop(ok)
        os.makedirs(_RELAY_DIR, exist_ok=True)
        path = os.path.join(_RELAY_DIR, key + ".mkv")
        # 重启后内存job为空，但同key旧文件可能仍在磁盘。若等ffmpeg自己
        # 打开并截断，首个Range会先读到旧大小/旧Cues，随后字节又变成新资源。
        # 在单飞锁内先解除目录项：旧fd继续读旧inode，新请求只能等待新文件。
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        except OSError as exc:
            _log.error("iOS relay stale file unlink failed path=%s error=%r", path, exc)
            raise
        cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
               "-probesize", "2000000", "-analyzeduration", "2000000"]
        # 官方本地播放契约：MKV + application/octet-stream + File-Size + 数字Content-Range，
        # iOS 可直接播 MKV（本地库实证），无需 MP4/faststart。remux 为 matroska。
        # -y 覆盖服务重启后留下的同 key 文件，避免 ffmpeg 等待交互而直接退出。
        cmd += _relay_input_args(target)
        _abs_ts = _relay_absolute_ts_on()
        if resume:
            # HLS 输入 seek 直接跳到对应分片，避免从 0 顺序下载整部片。
            cmd += ["-ss", str(resume)]
            if _abs_ts:
                # 保留源绝对时间戳：MKV 时间轴从 resume 起，播放器进度条
                # 显示全片位置（如 58:51/94:00），而不是 0:00/剩余。
                cmd += ["-copyts"]
        cmd += ["-i", target["url"], *_relay_codec_args(target)]
        if resume and not _abs_ts:
            # 旧零基时间轴：输入仍跳到全片resume，输出从0开始。
            cmd += ["-avoid_negative_ts", "make_zero"]
        cmd += ["-reserve_index_space", str(_RELAY_INDEX_SPACE),
                "-cluster_time_limit", "1000", "-cluster_size_limit", "262144",
                "-flush_packets", "1", "-f", "matroska", path]
        _err_r, _err_w = os.pipe()
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=_err_w)
        except BaseException:
            for _fd in (_err_r, _err_w):
                try:
                    os.close(_fd)
                except OSError:
                    pass
            raise
        try:
            os.close(_err_w)
        except OSError:
            pass
        cached_duration = _relay_duration_fallback(target)
        remaining = max(0, cached_duration - resume)
        generation = _RELAY_RESERVED_GENERATION.pop(generation_identity, None) if generation_identity else None
        generation = generation or _RELAY_RESERVED_GENERATION.pop(key, None) or os.urandom(8).hex()
        for _alias in [k for k, v in _RELAY_RESERVED_GENERATION.items()
                       if v == generation]:
            _RELAY_RESERVED_GENERATION.pop(_alias, None)
        j = {"proc": proc, "path": path, "ts": time.time(), "key": key,
             "generation": generation,
             "base_key": _relay_key(dict(target, _relay_start=0)),
             "start": resume, "requested_start": int(target.get("_relay_start") or 0),
             "zero_based": bool(resume) and not _abs_ts,
             "timeline_start": 0.0 if _abs_ts else float(resume),
             "origin_resolved": not bool(resume),
             "duration": cached_duration,
             "duration_source": "playlist" if cached_duration else "",
             "size_est": int(remaining * 4_000_000 / 8),
             "duration_header": False, "active": 0, "delivered": 0,
             "compatible_delivered": 0, "has_media": None,
             "media_end": float(resume), "cues": [], "index_scan": 0,
             "index_refresh": 0.0, "index_full": False,
             "index_lock": threading.Lock()}
        j["stderr_tail"] = b""
        j["stderr_task"] = None
        _RELAY_JOBS[key] = j
        if generation_identity:
            # 墓碑只在“这一代真的起播成功”时清；建 job 对象时清会把刚写下的
            # 死代际抹掉，重放就落回 410（D 的第二层洞）。
            _relay_bind_identity(generation_identity, key)
        j["stderr_fd"] = _err_r
        try:
            j["stderr_task"] = asyncio.create_task(_relay_drain_stderr_fd(_err_r, j))
        except Exception:  # noqa: BLE001
            try:
                os.close(_err_r)
            except OSError:
                pass
            j["stderr_tail"] = b""
            j["stderr_task"] = None
        j["index_task"] = asyncio.create_task(_relay_index_worker(j))
        if resume:
            _log.info("iOS resume relay start=%ss path=%s", resume, os.path.basename(path))
        try:
            _bg_task(_relay_probe_meta(j, target))
        except Exception:  # noqa: BLE001
            pass
        _relay_publish_total(j)
        return j


def _relay_duration_fallback(target: dict) -> int:
    """优先使用真实文件时长；HLS再读已缓存EXTINF，不发起额外网络请求。"""
    if target.get("_xiaoya_manual"):
        info = _XIAOYA_MEDIA_INFO.get(str(target.get("_xiaoya_path") or ""))
        if info:
            return int(float(info[0].get("duration") or 0))
    try:
        hit = _PLAYLIST_CACHE.get(_playlist_cache_key(target))
        body = hit[1] if hit else None
        if body and isinstance(body, str):
            return int(sum(float(x) for x in
                           re.findall(r"#EXTINF:([\d.]+)", body)))
    except Exception:  # noqa: BLE001
        pass
    return 0


async def _relay_probe_meta(j: dict, target: dict):
    """探测真实时长；HLS 清单的 format.bit_rate 不是媒体码率，绝不用于估算。"""
    p = None
    try:
        probe_args = ["ffprobe", "-v", "error", *_relay_input_args(target)]
        requested = int(j.get("start") or 0)
        if j.get("zero_based") and requested > 0:
            # 输入-ss会退到请求点前的关键帧。用同一demuxer读取实际首包，
            # 建立零基MKV→全片的真实坐标原点，避免进度/索引整体漂移。
            probe_args += ["-select_streams", "v:0", "-read_intervals",
                           f"{requested}%+#1",
                           "-show_entries", "format=duration:packet=pts_time,flags"]
        else:
            probe_args += ["-show_entries", "format=duration,bit_rate"]
        probe_args += ["-of", "json", "-i", target["url"]]
        p = await asyncio.create_subprocess_exec(
            *probe_args, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL)
        out, _ = await asyncio.wait_for(p.communicate(), 15)
        payload = json.loads(out) or {}
        d = payload.get("format", {})
        dur = float(d.get("duration") or 0)
        if j.get("zero_based") and requested > 0:
            packets = payload.get("packets") or []
            if packets:
                actual = float(packets[0].get("pts_time") or 0)
                if math.isfinite(actual) and actual >= 0:
                    if abs(actual - _relay_timeline_start(j)) > 0.001:
                        # 允许下一次worker用真实remaining覆盖先前请求点的Duration。
                        j["duration_header"] = False
                    j["timeline_start"] = actual
        if dur > 0:
            duration = int(round(dur))
            j["duration"] = duration
            j["duration_source"] = "ffprobe"
            j["size_est"] = int(max(0.0, duration - _relay_timeline_start(j))
                                * 4_000_000 / 8)
    except Exception:  # noqa: BLE001
        pass
    finally:
        # wait_for 超时只取消 communicate，不会自动结束 ffprobe；必须主动 kill。
        if p is not None and p.returncode is None:
            try:
                p.kill()
            except Exception:  # noqa: BLE001
                pass
    if not j.get("duration"):
        fb = _relay_duration_fallback(target)
        if fb > 0:
            j["duration"] = fb
            j["duration_source"] = "playlist"
            j["size_est"] = int(max(0.0, fb - _relay_timeline_start(j))
                                * 4_000_000 / 8)
    # probe无论成功/超时/失败都已给出当前最优原点；此后原点不再变化，
    # 允许worker提交Duration。失败时退回请求点原点，与旧兜底行为一致。
    j["origin_resolved"] = True


async def _relay_wait_size(j: dict, n: int, timeout: float,
                           wait_index: bool = False) -> int:
    loop = asyncio.get_event_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        if j["proc"].returncode == 0 and not j.get("size_finalized"):
            await asyncio.to_thread(_relay_finalize_file_size, j)
        sz = _relay_produced(j)
        if sz >= 4096:
            task = j.get("index_task")
            if task is None or task.done():
                # 仅兼容测试/异常退出的worker；正常生产job由后台worker推进。
                _relay_write_duration(j)
                await _relay_refresh_index(j)
        # 首个正式 Range 若抢在第一条Cue之前返回，AVPlayer会把资源缓存成
        # “无索引文件”，之后即使活动文件补了Cues也不会再发起有效定位。
        index_pending = (wait_index and j["proc"].returncode is None
                         and not j.get("cues"))
        if (sz >= n and not index_pending) or j["proc"].returncode is not None:
            return sz
        await asyncio.sleep(0.15)
    return _relay_produced(j)


def _relay_has_media(j: dict) -> bool:
    """只缓存已完成任务的Cluster检测；增长中的文件不能提前判定为无媒体。"""
    if j["proc"].returncode is None:
        return True
    if j.get("has_media") is None:
        j["has_media"] = _mkv_has_media_cluster(j["path"])
    return bool(j["has_media"])


async def _relay_wait_done(j: dict, timeout: float) -> bool:
    loop = asyncio.get_event_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        if j["proc"].returncode is not None:
            return True
        await asyncio.sleep(0.3)
    return j["proc"].returncode is not None


@app.get(f"{ONLINE_PREFIX}/{{mg}}/relay")
async def ios_relay(mg: str, request: Request):
    """iOS 1.13 fncache：文件式可 seek relay。ffmpeg remux HLS→临时 MKV，以
    Content-Length/Range 服务，支持进度/续播/拖动；预热掩盖起播延迟。仅 iOS。"""
    # 与 main/preset 共用选线：play/play 写入 URL 的显式 line 必须覆盖默认线，
    # 固定线路 guid 仍由 _pick_episode 优先解析，不在这里重新竞速。
    target = _pick_episode(mg, request)
    # 选线阶段可能已带身份标注（如测试/内部调用直接给 url:<md5>）；保留它作为
    # 墓碑查表的第二个候选，避免"标注与 query 派生值不同"时查不到死代际。
    _pick_gid = str((target or {}).get("_relay_gid") or "")
    relay_gid = ""
    if request is not None:  # R1 用例会以 None 直接调路由（无 HTTP 上下文）
        relay_gid = _relay_url_identity(
            mg, request.query_params.get("line", ""),
            request.query_params.get("index", 0),
            request.query_params.get("start", 0),
            request.query_params.get("season", 0))
    if target:
        target = dict(target, _relay_gid=relay_gid)
    if not target or not target.get("url"):
        # R1：行级 guid（fnmedia-line-item:…）本来就不是 relay 的合法身份，
        # 只有 media 级 guid 才能解析出播放目标；两者给不同枚举便于客户端区分。
        # 枚举只保留两个：media_guid_unavailable / line_not_ready。
        # 行级 guid 不单独识别（不给 _pick_episode 加行级分支），统一按未就绪。
        _relay_link_resolve_miss("line_not_ready")
        _log.info("ios relay link resolve miss mg=%s", str(mg)[:18])
        return JSONResponse({"code": 404, "error_code": _play_link_error("line_not_ready"),
                             "msg": "线路未就绪，请重新打开线路列表"},
                            status_code=404,
                            headers={"Cache-Control": "no-store"})
    # D：死代际的重放必须在**建 job 之前**就被墓碑拦住，否则每次重放都会先
    # spawn 一个 ffmpeg 再判死——垃圾文件越堆越多，比原来的 410 更糟。
    if request is not None:
        _early_g = str(request.query_params.get("g") or "")
        if _early_g:
            for _early_ident in (relay_gid, _pick_gid,
                                 str((target or {}).get("_relay_gid") or "")):
                _early_tomb = (_relay_dead_probe(_early_ident, _early_g)
                               if _early_ident else None)
                if _early_tomb is not None:
                    _log.info("iOS relay dead generation replay ident=%s reason=%s",
                              _early_ident[:16], _early_tomb.get("reason"))
                    _early_body = json.dumps({
                        "code": 502,
                        "error": "媒体任务已失败，请重新进入播放",
                        "reason": str(_early_tomb.get("reason") or "remux_failed"),
                        "generation": str(_early_tomb.get("generation") or ""),
                    }, ensure_ascii=False)[:600]
                    return Response(_early_body, status_code=502,
                                    media_type="application/json",
                                    headers={"Cache-Control": "no-store",
                                             "x-fnmedia-relay-dead": "1",
                                             "X-Fnmedia-Relay-Produced": "0"})
    _input_line = str((target or {}).get("line") or "")
    _input_started = time.time()
    try:
        if target.get("_xiaoya_manual"):
            target, _meta, _compat = await asyncio.wait_for(
                _xiaoya_prepare(target, request), timeout=_relay_input_wait())
        target = await asyncio.wait_for(
            _relay_resolve_manual(mg, target), timeout=_relay_input_wait())
        j = await _ensure_relay_job(target, request)
    except (asyncio.TimeoutError, TimeoutError):
        return _relay_manual_pending_response(
            _RelayManualPending("manual", "pending"), _input_line,
            int((time.time() - _input_started) * 1000))
    except _RelayManualPending as pend:
        return _relay_manual_pending_response(
            pend, _input_line, int((time.time() - _input_started) * 1000))
    except Exception as exc:  # noqa: BLE001
        _log.warning("ios relay spawn failed: %r", exc)
        return Response("relay 不可用", status_code=502)
    j.setdefault("key", _relay_key(dict(target or {},
                                       _relay_start=int(j.get("start") or 0))))
    j["mg"] = str(mg)  # 服务端权威归属：会话坐标解析不得跨媒体串用代际。
    _relay_publish_total(j)
    path = j["path"]

    def _stale_job() -> bool:
        key = j.get("key")
        return bool(key and j.get("index_task") is not None
                    and _RELAY_JOBS.get(key) is not j)

    def _stale_response():
        return Response("媒体任务已更新，请重试", status_code=503,
                        headers={"Cache-Control": "no-store", "Retry-After": "1"})

    if _stale_job():
        return _stale_response()

    def _redirect_to_job(job: dict):
        _bind_ios_relay_play_context(mg, job, request)
        query = urllib.parse.urlencode({
            "line": target.get("line", ""), "index": target.get("index", 0),
            "start": int(job.get("start") or 0),
            "g": str(job.get("generation") or ""),
        })
        return RedirectResponse(
            url=f"{ONLINE_PREFIX}/{mg}/relay?{query}", status_code=302,
            headers={"Cache-Control": "no-store", "Connection": "close"},
        )

    job_generation = str(j.get("generation") or "")
    requested_generation = request.query_params.get("g") or ""
    if job_generation and requested_generation != job_generation:
        # 只有明确的full/覆盖复用别名可换URL；同key旧代际仍必须410。
        requested_key = _relay_key(dict(
            target, _relay_start=_ios_resume_seconds(target, request)))
        fallback_key = _RELAY_RESUME_FALLBACK.get(requested_key)
        covering = _RELAY_REUSE_ALIAS.get(requested_key)
        if fallback_key == j.get("key") or (
                covering and covering[0] == j.get("key")):
            return _redirect_to_job(j)
        # D：job 已死的旧代际要给出可解释的 502（原因 + stderr 摘要），
        # 不能与 rotation 契约的 410 混在一起；rotation 仍走下面的 410。
        _dead_idents = [_relay_url_identity(
            mg, request.query_params.get("line", ""),
            request.query_params.get("index", 0),
            request.query_params.get("start", 0),
            request.query_params.get("season", 0)),
            _pick_gid, str(j.get("_relay_gid") or "")]
        _tomb = None
        for _dead_ident in _dead_idents:
            _tomb = _relay_dead_probe(_dead_ident, requested_generation)
            if _tomb is not None:
                break
        if _tomb is not None:
            try:
                _dead_produced = os.path.getsize(path)
            except OSError:
                _dead_produced = 0
            _dead_body = json.dumps({
                "code": 502,
                "error": "媒体任务已失败，请重新进入播放",
                "reason": str(_tomb.get("reason") or "remux_failed"),
                "generation": str(_tomb.get("generation") or ""),
                "stderr_tail": str(_tomb.get("stderr_tail") or "")[-_RELAY_DEAD_TAIL:],
            }, ensure_ascii=False)[:600]
            _log.info("iOS relay dead generation file=%s reason=%s",
                      os.path.basename(path), _tomb.get("reason"))
            return Response(_dead_body, status_code=502, media_type="application/json",
                            headers={"Cache-Control": "no-store",
                                     "x-fnmedia-relay-dead": "1",
                                     "X-Fnmedia-Relay-Produced": str(_dead_produced)})
        # 旧fncache的高Range不得落到重建后的新资源；新播放链接会携带新代际。
        _log.info("iOS relay stale generation file=%s", os.path.basename(path))
        return Response("媒体资源已更新，请重新进入播放", status_code=410,
                        headers={"Cache-Control": "no-store"})
    if j["proc"].returncode == 0:
        # 不能让fncache继续等待估值中永远不存在的字节；补齐后再处理Range/416。
        await asyncio.to_thread(_relay_finalize_file_size, j)
        if _stale_job():
            return _stale_response()
    _bind_ios_relay_play_context(mg, j, request)
    H = {"Accept-Ranges": "bytes", "Cache-Control": "no-store",
         "Access-Control-Allow-Origin": "*"}
    rng = request.headers.get("range")
    if rng:
        # 访问日志只记录请求完成状态；这里保留拖动/停顿发生前的最后一个真实
        # 字节位置，才能区分客户端未发新请求与服务端尚未生成目标数据。
        try:
            _range_size = os.path.getsize(path)
        except OSError:
            _range_size = 0
        _log.info(
            "iOS relay Range begin file=%s request=%s size=%s cues=%s media_end=%.3f",
            os.path.basename(path), rng, _range_size, len(j.get("cues") or []),
            float(j.get("media_end") or 0))
    # 总字节数只能向上修正；完成或TTL重建都不能让同一URL的已公布总长缩小。
    if j.get("start") and rng and not j.get("range_trace"):
        j["range_trace"] = True
        _log.info("iOS resume Range start=%ss request=%s file=%s",
                  j["start"], rng, os.path.basename(path))

    def _total(sz: int, minimum: int = 0) -> int:
        key = j["key"]
        published = int(j.get("published_total")
                        or _RELAY_PUBLISHED_TOTAL.get(key, 0) or 0)
        candidate = published or int(j.get("size_est") or 0)
        # 实际文件超过估值时必须上调；估值高于最终文件时则保持首次承诺的总长。
        candidate = max(candidate, sz)
        if j["proc"].returncode is None:
            candidate = max(candidate, minimum)
        if candidate > published:
            j["published_total"] = candidate
            j["size_est"] = candidate
            _RELAY_PUBLISHED_TOTAL[key] = max(
                candidate, _RELAY_PUBLISHED_TOTAL.get(key, 0))
        return candidate

    def _hdr(total: int, produced: int | None = None):
        h = {**H, "File-Size": str(total)}
        if produced is not None:
            h["X-Fnmedia-Relay-Produced"] = str(produced)
        if not j.get("size_finalized"):
            # 未定稿前总长只能算估值，必须让客户端知道；定稿后这个头消失。
            h["X-Fnmedia-Relay-Size-Estimated"] = "1"
        return h

    async def _retry_full_without_media():
        """空/header-only suffix在未交付不兼容字节时，固定回退到full资源。"""
        if (not j.get("start") or not _relay_only_shared_probe(j)
                or request.scope.get("_relay_full_retried")):
            return None
        request.scope["_relay_full_retried"] = True
        failed_key = j.get("key") or _relay_key(
            dict(target, _relay_start=int(j["start"])))
        full_key = _relay_key(dict(target, _relay_start=0))
        async with _RELAY_LOCK:
            if _RELAY_JOBS.get(failed_key) is j:
                _relay_drop(failed_key)
            _RELAY_RESUME_FALLBACK[failed_key] = full_key
        full = await _ensure_relay_job(target, request)
        return _redirect_to_job(full)

    if rng:
        suffix = re.fullmatch(r"bytes=-(\d+)", rng.strip())
        if suffix:
            count = int(suffix.group(1))
            try:
                current = os.path.getsize(path)
            except OSError:
                current = 0
            if count <= 0 or (j["proc"].returncode is not None and current == 0):
                return Response(b"", status_code=416,
                                headers={**H, "Content-Range": f"bytes */{_total(current)}"})
            if j["proc"].returncode is None:
                # 增长中文件没有固定尾部，不能伪装成200全量响应。
                # 这条分支必须留日志：#123 的 iOS 只有 503 没有原因时无法判断是
                # 尾读（MKV 索引）还是上游没跟上。
                _log.info("iOS relay tail not ready file=%s size=%s request=%s",
                          os.path.basename(path), current, rng)
                return Response("媒体尚未完成，暂不能读取尾部", status_code=503,
                                headers={"Cache-Control": "no-store", "Retry-After": "1"})
            rng = f"bytes={max(0, current - count)}-{current - 1}"
        m = re.fullmatch(r"bytes=(\d+)-(\d*)", rng.strip())
        if m:
            s = int(m.group(1))
            e = int(m.group(2)) if m.group(2) else None
            if e is not None and e < s:
                try:
                    cur = os.path.getsize(path)
                except OSError:
                    cur = 0
                return Response(b"", status_code=416,
                                headers={**H, "Content-Range": f"bytes */{_total(cur)}"})
            probe = (s == 0 and (e is None or e <= 1))
            # 先判后等：produced 是唯一"已产出"口径，published/size_est 只作分母估值。
            produced = _relay_produced(j)
            published = int(j.get("published_total")
                            or _RELAY_PUBLISHED_TOTAL.get(j.get("key") or "", 0)
                            or j.get("size_est") or 0)
            if (s > max(published, produced)
                    and j["proc"].returncode is None
                    and not j.get("size_finalized")):
                # ③ 越过"仍在产出"的已公布末端：立即 416、零等待（拖动误触不能挂 60s）。
                # 已 finalize 的 job 末端是已知的，走下面 legacy 分支给出精确分母。
                _relay_seek_metric("relay_seek_unsatisfiable_416")
                return Response(b"", status_code=416,
                                media_type="application/octet-stream",
                                headers={**H, "Content-Range": "bytes */*",
                                         "Cache-Control": "no-store",
                                         "X-Fnmedia-Relay-Produced": str(produced)})
            # issue #162/#165：iOS 首个正式 Range（如 bytes=0-65535）与 full GET 一样
            # 要等 ffmpeg 冷启动建文件/刷出首条 Cue；只等 _RELAY_SEEK_WAIT(1.2s)
            # 会在清单/首片尚未到时提前 503，播放器要重试数次才能起播。
            # 续播任务冷启动（j.start>0）也尚未交付任何字节，同样需要冷启动窗口；
            # 已有交付数据后的拖动/seek 仍走短窗口。
            initial_open = (s == 0 and not probe and not j.get("delivered"))
            wait_sec = (_RELAY_PROBE_WAIT if probe else
                        (_RELAY_FIRST_RANGE_WAIT if initial_open else _RELAY_SEEK_WAIT))
            sz = await _relay_wait_size(
                j, s + 1, wait_sec,
                wait_index=(s == 0 and not probe))
            produced = _relay_produced(j)
            if _stale_job():
                return _stale_response()
            rc = j["proc"].returncode
            if s == 0 and not probe and j.get("cues") and not j.get("initial_index_logged"):
                j["initial_index_logged"] = True
                _log.info("iOS relay initial index ready file=%s cues=%s size=%s",
                          os.path.basename(path), len(j["cues"]), sz)
            if rc == 0 and j.get("start") and not _relay_has_media(j):
                retry = await _retry_full_without_media()
                if retry is not None:
                    return retry
                # 已交付过不兼容suffix字节时保持资源一致，明确告知从头重开。
                total = _total(sz)
                return Response("续播位置没有媒体数据，请从头播放", status_code=416,
                                media_type="application/octet-stream",
                                headers={**_hdr(total), "Content-Range": f"bytes */{total}"})
            if produced <= s and rc is None:
                # ② 已产出但还没到请求点：有界等待后仍不够就 503 + Retry-After，
                #    客户端重试同一偏移；绝不返回 206 空 body，也不伪装成 416。
                _relay_seek_metric("relay_seek_wait_503")
                _log.info(
                    "iOS relay range not ready file=%s request=%s produced=%s "
                    "published=%s rc=%s cues=%s", os.path.basename(path), rng,
                    produced, published, j["proc"].returncode,
                    len(j.get("cues") or []))
                return Response("媒体尚未生成到请求位置", status_code=503,
                                media_type="application/octet-stream",
                                headers={**H, "Retry-After": _RELAY_RETRY_AFTER,
                                         "X-Fnmedia-Relay-Produced": str(produced)})
            if sz <= s:
                if rc is not None:
                    if rc != 0:
                        task = j.get("stderr_task")
                        if task is not None and not task.done():
                            try:
                                await asyncio.wait_for(asyncio.shield(task), 1.0)
                            except Exception:  # noqa: BLE001 — drain 失败不得改判 502
                                if task.done():
                                    task.exception()
                        _dead_tail = (j.get("stderr_tail") or b"")[-_RELAY_STDERR_TAIL:].decode(
                            "utf-8", "replace")
                        _log.warning(
                            "iOS relay remux failed rc=%s file=%s stderr=%s",
                            rc, os.path.basename(path), _dead_tail)
                        # D：真失败当场落墓碑并清 job，之后的重放由墓碑给出可解释 502
                        # （否则 job 带 error 留在表里，重放落到 stale→410，D 等于没生效）。
                        _dead_key = j.get("key") or ""
                        _dead_generation = str(j.get("generation") or "")
                        # 墓碑键必须与探测侧同源：优先用 URL 身份（现算，与请求的 g 同源），
                        # 反查只作兜底；否则会出现“墓碑写了但查不到”的第三种假象。
                        _dead_ident = str(j.get("_relay_gid") or "")
                        if not _dead_ident:
                            _dead_ident = next(
                                (i for i, k in _RELAY_JOB_IDENTITY.items()
                                 if k == _dead_key), "")
                        if _dead_ident and _dead_key:
                            _relay_bind_identity(_dead_ident, _dead_key)
                        j["error"] = j.get("error") or "remux_failed"
                        j["reason"] = str(j.get("reason") or "remux_failed")
                        async with _RELAY_LOCK:
                            _relay_drop(_dead_key)
                        _dead_body = json.dumps({
                            "code": 502,
                            "error": "媒体任务已失败，请重新进入播放",
                            "reason": "remux_failed",
                            "generation": _dead_generation,
                        }, ensure_ascii=False)[:600]
                        return Response(_dead_body, status_code=502,
                                        media_type="application/json",
                                        headers={"Cache-Control": "no-store",
                                                 "x-fnmedia-relay-dead": "1",
                                                 "X-Fnmedia-Relay-Produced": str(sz)})
                    total = _total(sz)
                    return Response(b"", status_code=416, media_type="application/octet-stream",
                                    headers={**_hdr(total), "Content-Range": f"bytes */{total}"})
                if probe:
                    # 下载尚未产出时只给首探测返回 EBML 魔数，保持 iOS 不起播即 416
                    # 的兼容行为；其它 Range 必须继续等待或以可重试错误结束。
                    n = (e + 1) if e is not None else 2
                    total = _total(sz, n)
                    return Response(b"\x1a\x45\xdf\xa3"[:n], status_code=206,
                                    media_type="application/octet-stream",
                                    headers={**_hdr(total),
                                             "Content-Range": f"bytes 0-{n-1}/{total}"})
                _log.info(
                    "iOS relay Range not ready file=%s request=%s size=%s rc=%s "
                    "cues=%s media_end=%.3f", os.path.basename(path), rng, sz, rc,
                    len(j.get("cues") or []), float(j.get("media_end") or 0))
                return Response("媒体尚未生成到请求位置", status_code=503,
                                headers={"Cache-Control": "no-store", "Retry-After": "1"})
            produced = _relay_produced(j)
            produced_end = produced - 1
            requested_end = e if e is not None else max(produced_end, sz - 1)
            end = min(requested_end, produced_end)
            if e is None:
                end = min(end, s + _RELAY_RANGE_MAX - 1)
            with open(path, "rb") as f:
                f.seek(s)
                data = f.read(end - s + 1)
            if len(data) != end - s + 1:
                return Response("媒体读取竞态，请重试", status_code=503,
                                headers={"Cache-Control": "no-store", "Retry-After": "1"})
            # 读取期间文件仍可能增长；以实际返回区间的末端为总长的最低合法值。
            if not data:
                return Response("媒体读取竞态，请重试", status_code=503,
                                headers={"Cache-Control": "no-store", "Retry-After": "1"})
            _relay_dead_clear_job(j)
            actual_end = s + len(data) - 1
            total = _total(sz, actual_end + 1)
            j["delivered"] = j.get("delivered", 0) + len(data)
            if s == 0 and len(data) <= 4 and data == b"\x1a\x45\xdf\xa3"[:len(data)]:
                # 两种MKV共享的EBML魔数不算不兼容suffix负载。
                j["compatible_delivered"] = j.get("compatible_delivered", 0) + len(data)
            _relay_seek_metric("relay_seek_ok")
            return Response(data, status_code=206,
                            media_type="application/octet-stream",
                            headers={**_hdr(total, produced),
                                     "Content-Range": f"bytes {s}-{actual_end}/{total}",
                                     "Content-Length": str(len(data))})

    if j["proc"].returncode == 0 and j.get("start") and not _relay_has_media(j):
        retry = await _retry_full_without_media()
        if retry is not None:
            return retry
        if _stale_job():
            return _stale_response()
        total = _total(os.path.getsize(path))
        return Response("续播位置没有媒体数据，请从头播放", status_code=416,
                        media_type="application/octet-stream",
                        headers={**_hdr(total), "Content-Range": f"bytes */{total}"})

    # full响应必须在返回前绑定原inode；首次迭代才open会把同路径新job误发给旧客户端。
    # ffmpeg 刚开始 remux 时输出文件可能还没创建（父进程已启动子进程），
    # iOS 首个整包 GET 会撞上这个短窗口拿 503 被判播放出错；有界等文件出现，
    # 任务已退出则立即返回 503。
    stream_file = None
    try:
        stream_file = open(path, "rb")
    except OSError:
        open_deadline = time.monotonic() + _RELAY_FULL_OPEN_WAIT
        while (stream_file is None and j["proc"].returncode is None
               and time.monotonic() < open_deadline):
            await asyncio.sleep(0.05)
            try:
                stream_file = open(path, "rb")
            except OSError:
                continue
    if stream_file is None:
        _open_rc = j["proc"].returncode
        if _open_rc not in (None, 0):
            task = j.get("stderr_task")
            if task is not None and not task.done():
                try:
                    await asyncio.wait_for(asyncio.shield(task), 1.0)
                except Exception:  # noqa: BLE001 — drain 失败不得改判 502
                    if task.done():
                        task.exception()
            _dead_tail = (j.get("stderr_tail") or b"")[-_RELAY_STDERR_TAIL:].decode(
                "utf-8", "replace")
            _log.warning(
                "iOS relay remux failed rc=%s file=%s stderr=%s",
                _open_rc, os.path.basename(path), _dead_tail)
            _dead_key = j.get("key") or ""
            _dead_generation = str(j.get("generation") or "")
            _dead_ident = str(j.get("_relay_gid") or "")
            if not _dead_ident:
                _dead_ident = next(
                    (i for i, k in _RELAY_JOB_IDENTITY.items()
                     if k == _dead_key), "")
            if _dead_ident and _dead_key:
                _relay_bind_identity(_dead_ident, _dead_key)
            j["error"] = j.get("error") or "remux_failed"
            j["reason"] = str(j.get("reason") or "remux_failed")
            async with _RELAY_LOCK:
                _relay_drop(_dead_key)
            _dead_body = json.dumps({
                "code": 502,
                "error": "媒体任务已失败，请重新进入播放",
                "reason": "remux_failed",
                "generation": _dead_generation,
            }, ensure_ascii=False)[:600]
            return Response(_dead_body, status_code=502,
                            media_type="application/json",
                            headers={"Cache-Control": "no-store",
                                     "x-fnmedia-relay-dead": "1",
                                     "X-Fnmedia-Relay-Produced": "0"})
        return Response("relay 文件暂不可用", status_code=503,
                        headers={**H, "Retry-After": "1"})
    if _stale_job():
        stream_file.close()
        return _stale_response()
    j["active"] = j.get("active", 0) + 1
    stream_state = {"finished": False}

    def _finish_stream():
        if stream_state["finished"]:
            return
        stream_state["finished"] = True
        stream_file.close()
        j["active"] = max(0, j.get("active", 1) - 1)
        j["ts"] = time.time()

    async def pump():
        try:
            with stream_file as f:
                while True:
                    chunk = f.read(65536)
                    if chunk:
                        # 连续响应也是活动引用，不能只靠创建时间判断 TTL。
                        j["ts"] = time.time()
                        j["delivered"] = j.get("delivered", 0) + len(chunk)
                        task = j.get("index_task")
                        if task is None or task.done():
                            await _relay_refresh_index(j)
                        yield chunk
                        continue
                    if j["proc"].returncode is not None:
                        if j["proc"].returncode == 0:
                            # 完成可能发生在两次read之间；先定稿，再读新补出的Void。
                            finalized = await asyncio.to_thread(_relay_finalize_file_size, j)
                            # 旧流可能已出表、path已删除或换成新job；只能检查当前fd，
                            # 绝不能把同路径新inode的大小与旧fd偏移混合。
                            try:
                                fd_size = os.fstat(f.fileno()).st_size
                            except OSError:
                                break
                            if fd_size > f.tell():
                                continue
                            if not finalized:
                                break  # 被淘汰的旧流安全收尾，不能操作新job的路径。
                        break
                    await asyncio.sleep(0.2)
        finally:
            _finish_stream()

    try:
        current_size = os.fstat(stream_file.fileno()).st_size
    except OSError:
        current_size = 0
    from starlette.background import BackgroundTask
    return StreamingResponse(pump(), media_type="application/octet-stream",
                             headers={**H, "File-Size": str(_total(current_size))},
                             background=BackgroundTask(_finish_stream))


def _guess_wrapper(target: dict) -> tuple[str, bool]:
    """不发起任何网络请求，预判该线路该用 HLS 还是 MP4 包装。
    返回 (wrapper, is_hls)。预判可能失误：main/direct 入口在真正解析后会做
    双向 302 兜底，所以这里宁可默认 HLS（绝大多数资源是 m3u8）。"""
    # 小雅虚拟占位尚未带文件扩展名，但它始终走原画 direct，不可误入 HLS/preset。
    if target.get("_xiaoya_manual"):
        return _xiaoya_file_meta(target)[1], False
    url = (target.get("url") or "")
    path = url.split("?", 1)[0].lower()
    # 裸 mp4 直链（非跳转/解析页）才直接判 MP4
    if not target.get("redirect") and not target.get("resolve") \
            and re.search(r"\.mp4$", path):
        return "MP4", False
    # 红果 resolver 的 /play/*.m3u8 可能是 MP4 直出（video/mp4 + ftyp），也可能是
    # 真实 HLS，取决于容器版本/缓存状态。由调用方在返回 play_link 前探测一次并写入
    # _direct_mp4，这里只读结果；未探测时默认 HLS（main 会在实为 MP4 时 302 /direct）。
    if _is_hongguo_line(target):
        return ("MP4", False) if target.get("_direct_mp4") else ("HLS", True)
    # 跳转页 / 分享解析页 / 普通直链默认 HLS；解析后若实为 mp4，main 会 302 到 direct
    return "HLS", True


def _absolute_media_url(request: Request, path: str) -> str:
    """按当前请求或可信反代头生成新 iOS Alamofire 可解析的绝对地址。"""
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
    if not host:
        return path
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme or "http"
    proto = proto.split(",", 1)[0].strip().lower()
    if proto not in ("http", "https"):
        proto = request.url.scheme or "http"
    return f"{proto}://{host}{path}"


def _stream_link_media_guid(guid: str, sl: dict, request: Request = None,
                            fixed: dict | None = None) -> str:
    """play_link 的身份：iOS relay 必须用 media 级 guid。

    固定线路卡的入参 guid 是页面条目 ``fnmedia-line-item:...``，只要不是 media
    级，``ios_relay``→``_pick_episode`` 就解析不到 target，客户端在 stream 之后
    紧接的一次 GET 必然 404（真机表现为点开即黑屏）。iOS 1.13+ 直接 GET 这个
    ``play_link`` 起播，因此这里与 ``play/play`` 统一身份：有 media guid 就用它。
    """
    vs_mg = ((sl.get("video_streams") or [{}])[0] or {}).get("media_guid")
    if fixed is not None or (vs_mg and request is not None
                             and _client_of(request).kind == clientmod.IOS):
        # 固定线/iOS 只能下发 media 级身份：取不到就返回空串让调用方
        # 不下发链接（4xx + error_code），绝不退回行级 guid 制造必然 404。
        return str(vs_mg or "")
    return guid


def _attach_stream_play_link(guid: str, sl: dict, target: dict, request: Request = None,
                             fixed: dict | None = None) -> str:
    """给线路卡挂 play_link（R1）：身份取不到就不下发链接。

    返回实际用于铸造的 media 级身份；空串表示前置判断已挡住，调用方不得
    再拼 URL（错误码走 PLAY_LINK_ERROR_CODES）。
    """
    # catalog 恢复的旧固定卡：media guid 是旧线路哈希、store 已无该线路条目，
    # 直接下发固定卡身份，preset/main 会走 _fixed_media_target 的 catalog 恢复。
    link_mg = (guid if target.get("_catalog_recovered")
               else _stream_link_media_guid(guid, sl, request, fixed))
    if not link_mg:
        _relay_link_resolve_miss("media_guid_unavailable")
        sl["play_link"] = ""
        sl["play_error"] = "线路缺少可播放的媒体标识"
        sl["error_code"] = _play_link_error("media_guid_unavailable")
        return ""
    link = _stream_play_link(target, link_mg, request)
    if not link:
        # 运行期数据条件（target 解析不到）：不下发链接，但必须给可读原因。
        _relay_link_resolve_miss("line_not_ready")
        sl["play_link"] = ""
        sl["play_error"] = "线路暂不可解析"
        sl["error_code"] = _play_link_error("line_not_ready")
        return link_mg
    sl["play_link"] = link
    return link_mg


def _stream_play_link(target: dict, mg: str, request: Request = None) -> str:
    """新版飞牛 App（1.13+）起播读 stream/play-info 的 play_link，不再调 media/range。
    iOS HLS 给 /relay（渐进式 MKV）、Web/TV HLS 给 preset.m3u8、直连文件给 /direct；
    固定线路不带 auto（不竞速）。iOS 与官方 play/play 一样返回相对路径复用当前会话。"""
    if not target:
        # 解析不到 target 就不下发链接（冻结 QA 契约：返回空串、不得让调用方 500）。
        return ""
    if not mg:
        # 身份必须非空：空 mg 会拼出 /v/media/online//relay 这种畸形 URL。
        # 请求路径必须先判空再调用；漏判属程序错误，这里直接炸出来。
        raise ValueError("play_link 身份必须非空")
    params = {"line": target.get("line", ""), "index": int(target.get("index", 0) or 0)}
    if _is_xiaoya_line_name(target.get("line", "")):
        params["season"] = int(target.get("season", 1) or 1)
    # 小雅手动卡是用户明确点选，绝不能带 auto=1 被竞速改回普通 CMS 线。
    if not target.get("_fixed_line") and not target.get("_xiaoya_manual"):
        params["auto"] = "1"
    _w, is_hls = _guess_wrapper(target)
    _ios = request is not None and _client_of(request).kind == clientmod.IOS
    if (_ios and target.get("_xiaoya_manual")
            and (target.get("_xiaoya_compat") or {}).get("mode") in ("audio", "video")):
        is_hls = True  # 仅iOS按需兼容文件复用relay；原画仍走既有direct。
    if is_hls and _ios:
        resume_target = dict(
            target, _relay_start=_ios_resume_seconds(target, request))
        resume, generation = _ios_relay_url_identity(
            resume_target, request,
            identity_of=lambda r: _relay_url_identity(
                mg, params.get("line", ""), params.get("index", 0),
                r, params.get("season")))
        params["start"] = resume  # start=0同样是不可变资源身份的一部分。
        params["g"] = generation
        # 1.13+可能纯走play-info/stream取play_link而不经media_range；在此同样绑定
        # 会话令牌，保证退出时play/record能取回续播坐标（覆盖审查观察A）。
        _bind_ios_relay_session(mg, generation, request)
    q = urllib.parse.urlencode(params)
    if is_hls and _ios:
        # iOS 1.13 的 HLS(fncache) 是零分片坏路径（issue#98 官方已知；resolver 能播
        # 实为 MP4）。真机唯一验证可播的是渐进式文件，故 iOS HLS 走 /relay MKV。
        ep = "relay?"
    elif is_hls:
        ep = "preset.m3u8?"
    else:
        ep = "direct?"
    path = f"{ONLINE_PREFIX}/{mg}/" + ep + q
    # iOS relay 与官方 play/play 一致返回相对路径，复用 App 当前服务器会话；
    # 绝对 http://nas.local 地址曾在 fncache 取流前报 HTTP Error。
    if request is not None and not (is_hls and _ios):
        return _absolute_media_url(request, path)
    return path


def _play_link_gone() -> JSONResponse:
    """我们的链接解析不到时的统一 4xx：机器可读枚举 + 可读 reason。"""
    return JSONResponse({"code": -1, "msg": "线路已失效或缺少该分集",
                         "reason": "line_not_ready", "data": None,
                         "error_code": _play_link_error("line_not_ready")},
                        status_code=410,
                        headers={"Cache-Control": "no-store"})


def _wants_abs_play_link(request: Request) -> bool:
    """鸿蒙影视客户端不会把相对 play_link 补成完整地址，故对其返回绝对地址。"""
    try:
        return _client_of(request).kind == clientmod.HARMONY
    except Exception:  # noqa: BLE001
        return False


def _play_link_for(request: Request, path: str) -> str:
    """鸿蒙补绝对地址，其余维持相对路径。"""
    if request is not None and path.startswith("/") and _wants_abs_play_link(request):
        return _absolute_media_url(request, path)
    return path


@app.post("/v/api/v1/play/play")
async def play_play(request: Request):
    import json
    body = json.loads(await request.body() or b"{}")
    mg = body.get("media_guid", "")
    base_target = _fixed_media_target(
        mg, request, body.get("line"), body.get("index")) or store.resolve_media_guid(mg)
    try:
        request.state.live_line = str(
            body.get("line") or (base_target or {}).get("line") or "")
        request.state.live_title = str(
            (base_target or {}).get("ep_title")
            or (base_target or {}).get("title") or "")
    except Exception:  # noqa: BLE001
        pass
    if _fixed_line_rejected(mg, request, base_target, body.get("line"), body.get("index")):
        return _fixed_line_error_response(body.get("line") or request.query_params.get("line", ""))
    if not base_target and chart_guid_by_media(mg):
        # 未绑定榜单片：play/play 也立即返回占位 HLS，播放器先进入加载页；
        # preset/main 请求时再等待后台匹配，避免 play/info+stream+play 串行等待。
        start_resolve_chart(chart_guid_by_media(mg))
        return _instant_play_response(mg, body.get("video_guid", ""))
    if not base_target:
        # 我们的 guid 解析不到 = 链接已失效（4xx + 枚举），不把官方
        # "200 + Auth Failed" 透传给客户端；官方 guid 未知则照旧 forward。
        if store.media_guid_known(mg):
            _relay_link_resolve_miss("line_not_ready")
            return _play_link_gone()
        # 官方 guid 仍要 forward；官方信封总带 code（成功=0），所以按**值**判：
        # 只有明确非 0 才转 4xx，解析失败/无 code 一律放行，放行路径不计数。
        resp = await forward_upstream(request)
        if resp.status_code == 200:
            try:
                payload = json.loads(bytes(resp.body) or b"{}")
            except Exception:  # noqa: BLE001
                payload = None
            if isinstance(payload, dict) and payload.get("code") not in (0, None):
                _relay_link_resolve_miss("line_not_ready")
                return _play_link_gone()
        return resp
    if base_target.get("t4"):
        try:
            target = _t4_selected_target(mg, base_target, body, request)
        except t4.T4Error as exc:
            return JSONResponse({"code": -1, "msg": str(exc), "data": None},
                                status_code=400)
        return await _t4_play_response(mg, target, body, request)
    # 播放器「清晰度/线路」菜单切换时会带我们编码的 bitrate，据此选线路
    choices = _line_choices(base_target)
    chosen_line = None
    if base_target.get("_fixed_line"):
        chosen_line = base_target.get("line")
    elif len(choices) > 1:
        chosen_line = _line_of_bitrate(body.get("bitrate"), [t["line"] for t in choices])
    if chosen_line:
        try:
            request.state.live_line = str(chosen_line)
            _remember_line_pick(mg, str(chosen_line))
        except Exception:  # noqa: BLE001
            pass
    # 二级线路海报墙的固定网盘卡属于用户明确点选：直接登记手切意图并 arm，
    # 否则会被下方“网盘永不作跨片默认”的 user_pick 守卫拦截。
    if base_target.get("_fixed_line") and chosen_line == PANSOU_LINE:
        _pansou_mark_user_pick(mg)
        try:
            _pidx0 = int(base_target.get("index", 0) or 0)
            _t0 = base_target.get("title") or base_target.get("ep_title") or ""
            if not _t0:
                _og0 = base_target.get("online_guid") or store.online_guid_by_media(mg)
                _rec0 = _play_brief(_og0) if _og0 else None
                _t0 = (_rec0 or {}).get("title") or ""
            if _t0:
                _pansou_manual_arm(mg, _t0, _pidx0)
        except Exception:
            pass
    # 普通菜单不注入小雅；若客户端残留旧码率，固定卡之外一律回落默认线。
    if chosen_line == XIAOYA_LINE and not base_target.get("_fixed_line") \
            and not _pansou_is_user_pick(mg):
        chosen_line = None
    # 网盘线永不作跨片默认：App 会记住上一部选的 bitrate 并带到新视频，而 PanSou
    # 在每部片菜单都存在，导致换新片仍默认网盘。真正手切网盘必先请求
    # preset?line=PanSou（已对该 mg 登记 user_pick）；无此意图的 bitrate 命中一律回落。
    if chosen_line == PANSOU_LINE and not _pansou_is_user_pick(mg):
        chosen_line = None
    # 用户在 App 清晰度/线路菜单手选“网盘高清（PanSou）”：播放地址直挂 PanSou 占位
    # preset（取 main 先待命，播放器拉占位分片时才搜索转存）；不预热、不参与测速。
    if chosen_line == PANSOU_LINE:
        _pansou_mark_user_pick(mg)
        _pidx = int(base_target.get("index", 0) or 0)
        # App 手切网盘：此刻能拿到片名，直接 arm（带标题）。否则后面 main 在影片未
        # 绑定/重启后反查不到片名，网盘搜索会因空关键词 0 结果而无法转存。
        try:
            _t0 = base_target.get("title") or base_target.get("ep_title") or ""
            if not _t0:
                _og0 = base_target.get("online_guid") or store.online_guid_by_media(mg)
                _rec0 = _play_brief(_og0) if _og0 else None
                _t0 = (_rec0 or {}).get("title") or ""
            if _t0:
                _pansou_manual_arm(mg, _t0, _pidx)
        except Exception:
            pass
        _pq = urllib.parse.urlencode({"line": PANSOU_LINE, "index": _pidx})
        # 转存异步，这里即触发，不再依赖 HLS 占位分片 kick。
        try:
            _pansou_manual_kick(mg)
        except Exception:
            pass
        # 封装按客户端区分：
        # - Web：hls.js 播不了直链 MP4，wrapper=MP4 走 /direct 原生播放。
        # - iOS/TV/Android：原生播放器可播 HLS，且 HLS 占位→就绪转正链可靠；
        #   /direct 超时回的 HLS 占位原生 MP4 播放器不跟随（会播放失败），故走
        #   wrapper=HLS + preset，转存慢时占位等待、就绪自动转正。
        # 网盘原画（MP4/MKV/H.265）一律按直连视频播放：Web xgplayer 与 iOS/TV 原生
        # 播放器均支持 HEVC/MKV 解码，wrapper=MP4 + /direct 就绪后 302 原画直链。
        # 不能走 HLS 管道——HLS 播放器拿到 MKV 直链会报 http error。慢转存由 /direct
        # 的 retry 重定向兜底（直连播放器不跟 HLS 占位）。
        _pl = f"{ONLINE_PREFIX}/{mg}/direct?{_pq}"
        _wr = "MP4"
        return JSONResponse({"code": 0, "msg": "", "data": {
            "audio_guid": "", "audio_index": -1, "hls_time": 6,
            "is_subtitle_external": 0, "media_guid": mg,
            "play_link": _pl,
            "subtitle_guid": "", "subtitle_index": -1,
            "subtitle_link": "", "video_guid": body.get("video_guid", vg_for(mg)),
            "video_index": 0, "wrapper": _wr,
            "non_fatal_errno": None, "video_encoder": "",
            "not_supported_resolution": "", "supported_highest_resolution": ""}})
    if chosen_line == XIAOYA_LINE:
        # 原画 MP4/MKV 走 direct；搜索、剧集定位和签名 /d 均在播放器取流时执行。
        _xidx = int(base_target.get("index", 0) or 0)
        base_target, _xmeta, _xcompat = await _xiaoya_prepare(base_target, request)
        _xsl = {"files": [{}], "video_streams": [{}]}
        _xiaoya_stream_contract(_xsl, base_target, _xmeta, _xcompat, mg)
        _xa = (_xsl.get("audio_streams") or [{}])[0]
        _xwrap = _xsl["video_streams"][0].get("wrapper") or _xiaoya_file_meta(base_target)[1]
        _xpl = _stream_play_link(base_target, mg, request)
        if _xcompat.get("mode", "direct") != "direct" and _client_of(request).kind == clientmod.IOS:
            _relay_spawn_background(base_target, request)
        return JSONResponse({"code": 0, "msg": "", "data": {
            "audio_guid": _xa.get("guid", ""), "audio_index": _xa.get("index", -1),
            "hls_time": 6, "is_subtitle_external": 0, "media_guid": mg,
            "play_link": _xpl,
            "subtitle_guid": "", "subtitle_index": -1,
            "subtitle_link": "", "video_guid": body.get("video_guid", vg_for(mg)),
            "video_index": 0, "wrapper": _xwrap, "non_fatal_errno": None,
            "video_encoder": "", "not_supported_resolution": "",
            "supported_highest_resolution": ""}})
    if chosen_line and chosen_line != base_target.get("line"):
        if base_target.get("kind") == "episode" and base_target.get("ep_guid"):
            target = store.get_episode_target(base_target["ep_guid"], chosen_line) or base_target
        else:
            target = store.resolve_episode(
                base_target["online_guid"], chosen_line,
                int(base_target.get("index", 0) or 0))
            if target:
                target = dict(target, online_guid=base_target["online_guid"],
                              ep_guid="", kind="title")
            else:
                target = base_target
    else:
        target = base_target
    # 起播体验：此处【不再同步解析】播放页/302/专有解码（慢源要 1~3 秒，会把用户
    # 卡在海报墙像“点了没反应”）。先瞬时返回播放地址让播放器立刻进入加载页转圈，
    # 真正的解析延迟到播放器内部取 main.m3u8 / direct 时再做（那里本就有加载指示）。
    await _apply_hongguo_wrapper(target, request)
    wrapper, is_hls = _guess_wrapper(target)
    use_ios_relay = is_hls and _client_of(request).kind == clientmod.IOS
    # 固定线路卡等价于用户手动选线：不带 auto=1，禁止被自动选优覆盖。
    params = {"line": target["line"], "index": target["index"]}
    # 小雅手动卡是用户明确点选，绝不能带 auto=1 被竞速改回普通 CMS 线。
    if not target.get("_fixed_line") and not target.get("_xiaoya_manual"):
        params["auto"] = "1"
    q = urllib.parse.urlencode(params)
    if is_hls:
        if use_ios_relay:
            # iOS HLS(fncache) 零分片坏路径 → 渐进式 MKV relay（真机唯一可播）。
            resume_target = dict(
                target, _relay_start=_ios_resume_seconds(target, request))
            resume, generation = _ios_relay_url_identity(
                resume_target, request,
                identity_of=lambda r: _relay_url_identity(
                    mg, params.get("line", ""), params.get("index", 0),
                    r, params.get("season")))
            params["start"] = resume
            params["g"] = generation
            q = urllib.parse.urlencode(params)
            play_link = _play_link_for(request, f"{ONLINE_PREFIX}/{mg}/relay?{q}")
            # play_play body/头携带App会话令牌；与media_range互为兜底绑定会话上下文。
            _bind_ios_relay_session(mg, generation, request,
                                    session=str(body.get("play_link") or ""))
            # 预热：提前 remux 首段掩盖起播延迟（有界后台任务，TTL 自动清理）。
            try:
                _relay_spawn_background(target, request)
            except Exception:  # noqa: BLE001
                pass
        else:
            play_link = _play_link_for(request, f"{ONLINE_PREFIX}/{mg}/preset.m3u8?{q}")
        # 后台立刻预热全部普通线路（含解析 + 播放列表），播放器取 main 时大概率已就绪
        try:
            _tgts = [t for t in store.target_lines(target)[:_PREWARM_MAX]
                     if not t.get("_pansou_manual") and not t.get("xsrc")
                     and not any(t.get(k) for k in ("catvod", "drpy", "guard"))
                     and (t.get("m3u8") or
                          re.search(r"\.m3u8(\?|$)", str(t.get("url") or ""), re.I))]
            if _tgts:
                _warm_preset_lines(mg, _tgts, request)
            else:
                _warm_playlist(mg, target, request)
        except Exception:
            pass
    else:
        play_link = _play_link_for(request, f"{ONLINE_PREFIX}/{mg}/direct?{q}")
    # 官方 iOS play/play 返回相对路径；真机使用绝对 http://nas.local 地址时曾在
    # fncache 发起 media/range 之前报 HTTP Error。相对路径复用 App 当前服务器会话。
    return JSONResponse({"code": 0, "msg": "", "data": {
        "audio_guid": "", "audio_index": -1, "hls_time": 6,
        "is_subtitle_external": 0, "media_guid": mg,
        "play_link": play_link, "subtitle_guid": "", "subtitle_index": -1,
        "subtitle_link": "", "video_guid": body.get("video_guid", vg_for(mg)),
        "video_index": 0, "wrapper": "MKV" if use_ios_relay else wrapper,
        "non_fatal_errno": None, "video_encoder": "",
        "not_supported_resolution": "", "supported_highest_resolution": ""}})


def _direct_to_placeholder(mg: str, request: Request) -> RedirectResponse:
    """直链(mp4)取流失败：302 回占位 master，播放器不弹错、线路菜单可手动切换。
    带 ph=1，preset 见此标记直接回占位（不再给同一条坏线，避免重定向环）。"""
    didx = int(request.query_params.get("index", 0) or 0)
    return RedirectResponse(
        f"{ONLINE_PREFIX}/{mg}/preset.m3u8?index={didx}&ph=1", status_code=302,
        headers={"Cache-Control": "no-store", "X-fnmedia-Placeholder": "1"})


async def _await_pansou_target(mg: str, request: Request,
                               timeout: float = 30.0) -> dict | None:
    """等待 PanSou 转存就绪，返回可播 target；超时/失败/待登录返回 None。

    网盘原画走 /direct 原生播放（wrapper=MP4），没有 HLS 占位分片 kick，转存
    已在 play/play 触发；这里兜底确保启动并轮询快照就绪。lite 无网盘线不会走到。"""
    try:
        _pansou_manual_kick(mg)
    except Exception:  # noqa: BLE001
        pass
    deadline = time.time() + timeout
    while time.time() < deadline:
        st = _pansou_manual_state(mg)
        if st == "ready":
            snap = _PANSOU_MAN_SNAP.get(mg)
            if snap:
                return dict(snap, index=int(
                    request.query_params.get("index", 0) or 0))
            return None
        if st in ("dead", "need_login"):
            return None
        await asyncio.sleep(0.5)
    return None


@app.api_route(f"{ONLINE_PREFIX}/{{mg}}/direct", methods=["GET", "HEAD"])
async def direct_proxy(mg: str, request: Request):
    """mp4 等非 HLS 直链代理：同源、带 Range 支持（播放器 seek）。"""
    failed_g = await _await_pending_chart(mg)
    # PanSou 虚拟手动线不在 store：等转存就绪。原画 MP4 → 302 原画端点（原生 video
    # 跟随 302 播放、pan/play 自带 Range）；转码 HLS → 回 preset 走 HLS 管道。
    _fx_pan = _fixed_media_target(mg, request)
    if _fx_pan and _fx_pan.get("_pansou_manual"):
        _retry = int(request.query_params.get("retry", 0) or 0)
        # 重试跳缩短单跳等待：6 跳×30s=180s 重定向链远超播放器耐心（审计 P2）；
        # 首跳 30s、后续每跳 8s，总预算 ≤70s，且每跳都远小于 Lavf 30s 超时。
        _pt = await _await_pansou_target(
            mg, request, timeout=30.0 if _retry == 0 else 8.0)
        if _pt is None:
            # 慢转存：直连播放器(wrapper=MP4)不跟 HLS 占位，改为带 retry 参数重定向
            # 回 /direct 继续等，就绪即 302 原画；dead/need_login 或超重试上限才回占位。
            _st = _pansou_manual_state(mg)
            if _retry < 5 and _st not in ("dead", "need_login"):
                _q = urllib.parse.urlencode({
                    "line": PANSOU_LINE,
                    "index": int(request.query_params.get("index", 0) or 0),
                    "retry": _retry + 1})
                return RedirectResponse(f"{ONLINE_PREFIX}/{mg}/direct?{_q}",
                                        status_code=302,
                                        headers={"Cache-Control": "no-store"})
            return _direct_to_placeholder(mg, request)
        if _pt.get("m3u8"):
            _q = urllib.parse.urlencode({"line": PANSOU_LINE,
                                         "index": _pt.get("index", 0)})
            return RedirectResponse(f"{ONLINE_PREFIX}/{mg}/preset.m3u8?{_q}",
                                    status_code=302,
                                    headers={"Cache-Control": "no-store"})
        # MP4 原画：阿里/UC 的下载直链是限时签名、免 Cookie，直接 302 到该直链，
        # 客户端直连网盘 CDN，免 NAS 中转（家宽上传带宽瓶颈）。夸克播放直链需
        # Cookie、大文件下载受限，回退 /pan/play 由 NAS 注入 Cookie 中转。
        return RedirectResponse(_pt["url"], status_code=302,
                                headers={"Cache-Control": "no-store"})
    target = store.resolve_media_guid(mg)
    if not target:
        # 未绑定/无源：302 到占位 master（HLS），保持播放器存活、菜单可切，不报硬错误
        didx = int(request.query_params.get("index", 0) or 0)
        return RedirectResponse(
            f"{ONLINE_PREFIX}/{mg}/preset.m3u8?index={didx}", status_code=302,
            headers={"Cache-Control": "no-store", "X-fnmedia-Placeholder": "1"})
    # direct 的 query 会显式带线路（HLS 预判为 MP4 时回跳而来）；必须解析该线路，
    # 不能沿用默认线路，否则可能拿到另一资源站的 HLS 而再次弹回，形成重定向环。
    qline = request.query_params.get("line")
    if qline and qline != target.get("line"):
        if target.get("kind") == "episode" and target.get("ep_guid"):
            switched = store.get_episode_target(target["ep_guid"], qline)
        else:
            switched = store.resolve_episode(
                target["online_guid"], qline, int(target.get("index", 0) or 0))
        if switched:
            target = switched
    # 线路健康探测 + 自动换线（直链/小雅等非 HLS 线路）
    request.state._play_mg = mg
    if _autofail_on():
        target = await _ensure_playable(target, request)
    else:
        await _resolve_if_needed(target, request)
    src_url = target["url"]
    if re.search(r"\.m3u8(\?|$)", src_url, re.I) and not _is_hongguo_line(target):
        # 源是 HLS 却走到直链（MP4 预判失误）：带线路/集序重定向到 preset。
        # 红果 resolver 的 .m3u8 是伪 HLS（真实 MP4），必须继续按直链流式输出。
        # 固定线路不带 auto=1，避免 preset/main 把点选线换成冠军线。
        _q_params = {"line": target["line"], "index": target.get("index", 0)}
        if not target.get("_fixed_line"):
            _q_params["auto"] = "1"
        q = urllib.parse.urlencode(_q_params)
        return RedirectResponse(f"{ONLINE_PREFIX}/{mg}/preset.m3u8?{q}",
                                status_code=302)
    # 网盘原画直出 mp4：src 是本服务根相对地址，经回环自调用（注入网盘 Cookie）
    src_url = _self_url(src_url)
    fwd = dict(target.get("headers") or {})
    if request.headers.get("range"):
        fwd["Range"] = request.headers["range"]
    try:
        _cli = _self_or(ext_client(request), request, src_url)
        req = _cli.build_request("GET", src_url, headers=fwd)
        r = await _cli.send(req, stream=True)
    except Exception as exc:
        # 直链连接失败：记忆坏线并自动换线重试一次
        if _autofail_on():
            _mark_line_bad(target)
            alt = await _find_playable(target, request, skip_current=True)
            if alt is not None:
                _log.info("直链失败，自动换线 %s -> %s", target.get("line"),
                          alt.get("line"))
                if _client_direct_only(alt):
                    return RedirectResponse(alt["url"], status_code=302,
                                            headers={"Cache-Control": "no-store"})
                if re.search(r"\.m3u8(\?|$)", alt["url"], re.I):
                    q = urllib.parse.urlencode({"line": alt["line"],
                                                "index": alt.get("index", 0)})
                    return RedirectResponse(
                        f"{ONLINE_PREFIX}/{mg}/preset.m3u8?{q}", status_code=302)
                target = alt
                fwd = dict(target.get("headers") or {})
                if request.headers.get("range"):
                    fwd["Range"] = request.headers["range"]
                try:
                    req = ext_client(request).build_request(
                        "GET", target["url"], headers=fwd)
                    r = await ext_client(request).send(req, stream=True)
                except Exception as exc2:
                    return _direct_to_placeholder(mg, request)
            else:
                return _direct_to_placeholder(mg, request)
        else:
            return _direct_to_placeholder(mg, request)
    # 上游明确 4xx/5xx（文件被删/鉴权失败）：记忆坏线，换线重定向重试
    if r.status_code >= 400 and _autofail_on():
        await r.aclose()
        _mark_line_bad(target)
        alt = await _find_playable(target, request, skip_current=True)
        if alt is not None:
            _log.info("直链 HTTP%s，自动换线 -> %s", r.status_code, alt.get("line"))
            if _client_direct_only(alt):
                return RedirectResponse(alt["url"], status_code=302,
                                        headers={"Cache-Control": "no-store"})
            if re.search(r"\.m3u8(\?|$)", alt["url"], re.I):
                q = urllib.parse.urlencode({"line": alt["line"],
                                            "index": alt.get("index", 0)})
                return RedirectResponse(
                    f"{ONLINE_PREFIX}/{mg}/preset.m3u8?{q}", status_code=302)
        return _direct_to_placeholder(mg, request)
    h = _safe_response_headers(r.headers, {"content-security-policy"})
    h["Access-Control-Allow-Origin"] = "*"

    async def pump():
        try:
            async for chunk in r.aiter_raw():
                yield chunk
        finally:
            await r.aclose()

    return StreamingResponse(pump(), status_code=r.status_code, headers=h,
                             media_type=r.headers.get("content-type", "video/mp4"))


def vg_for(mg: str) -> str:
    t = store.resolve_media_guid(mg)
    if not t:
        return ""
    if t.get("kind") == "episode":
        return ep_video_guid(t["ep_guid"])
    return video_guid(t["online_guid"])


@app.post("/v/api/v1/person/list/{guid}")
async def person_list(guid: str, request: Request):
    """在线影片的演职员卡（飞牛独立接口，不是详情 overview 文本）。

    仅热门/海量库读取 TMDB 缓存演员表；未命中先回空列表，enrich 后台补齐后
    客户端下一次进入详情即显示。自定义/单源库与本地库绝不触发 TMDB 请求。
    """
    # 二级线路墙使用复合 guid；演员接口必须归一到原影片 guid 再查库。
    base_guid = _parse_line_folder_guid(guid)
    if base_guid is None:
        _li = _parse_line_item_guid(guid)
        base_guid = _li[0] if _li else None
    if base_guid is None:
        _ls = _parse_line_season_guid(guid)
        base_guid = _ls[0] if _ls else guid
    brief = None
    ep = store.get_episode(base_guid)
    if ep:
        brief = store.get_title_by_guid(ep.get("online_guid", ""))
    if brief is None:
        brief = store.get_title_by_guid(base_guid)
    # 榜单未绑定时也可按榜单标题/年份富化，无需先搜到 CMS 播放源。
    if brief is None and chart_cache.is_chart_guid(base_guid):
        meta = chart_cache.get_guid(base_guid) or {}
        brief = {"guid": base_guid, "title": meta.get("title", ""),
                 "year": meta.get("year", ""),
                 "type_name": "电影" if meta.get("cat") == "movie" else "电视剧",
                 "chart": meta}
    # 海量/自定义目录冷片：仅在本地目录缓存反查；enrich 会按 scope 再过滤。
    if brief is None:
        try:
            brief = catalog.find_brief_by_guid(base_guid)
        except Exception:
            brief = None
    if brief is None:
        try:
            brief = catalog.identity_of_guid(base_guid)
        except Exception:
            brief = None
    # store/目录缓存已淘汰时，历史快照仍保留 catalog_scope/chart 身份，可继续
    # 为热门/海量历史片提供演员表；自定义库仍由 enrich 白名单排除。
    if brief is None:
        try:
            brief = history.get_snapshot(base_guid)
        except Exception:
            brief = None
    if not brief:
        if base_guid != guid:
            # 服务重启/冷片首次进入时，person/list 可能先于详情绑定到达；
            # 复用现有非阻塞绑定，下一次进入或轮询即可拿到库身份与演员。
            try:
                prefetch_folder_binding(base_guid)
            except Exception:
                pass
            return JSONResponse({"code": 0, "msg": "", "data": {
                "total": 0, "list": []}})
        return await forward_upstream(request)
    # 旧绑定缺库身份时纯本地补齐，保证历史热门/海量片仍在识别范围内。
    try:
        brief = dict(brief)
        if not (brief.get("chart") or brief.get("catalog_scope")):
            _inherit_lib_identity(base_guid, brief)
    except Exception:
        pass
    try:
        import tmdb
        meta = tmdb.enrich(brief) if tmdb.enabled() else None
    except Exception:
        meta = None
    people = []
    for idx, c in enumerate((meta or {}).get("cast") or []):
        name = str(c.get("name") or "").strip()
        if not name:
            continue
        pid = c.get("id")
        _source = str(c.get("source") or "tmdb")
        person_guid = f"{_source}-person-{pid}" if pid else \
            f"{_source}-person-" + hashlib.md5(name.encode("utf-8")).hexdigest()
        profile = inj._poster(c.get("profile") or "")
        people.append({
            "guid": person_guid,
            "person_guid": person_guid,
            "name": name,
            "original_name": c.get("original_name") or name,
            "profile_path": profile,
            "role": c.get("character") or "",
            "job": "Actor",
            "order": idx,
            "is_favorite": 0,
        })
    return JSONResponse({"code": 0, "msg": "", "data": {
        "total": len(people), "list": people}})


# iOS零基relay的播放坐标上下文；只保留少量元数据，任务淘汰后仍可收尾上报。
_RELAY_PLAY_CONTEXT: dict[tuple[str, str], dict] = {}
# App播放会话令牌→(media_guid,资源代际)。在携带会话令牌的入口(media_range/play_play)
# 绑定；relay字节请求不带令牌，只刷新media上下文。record凭会话令牌+代际匹配取权威坐标，
# 既修复“relay无令牌导致session上下文缺失”，又保留旧会话迟到record的拒绝边界。
_RELAY_PLAY_SESSION: dict[tuple[str, str], tuple[str, str]] = {}


def _ios_relay_session_generation(mg: str, session: str, user: str) -> str:
    """会话→资源代际。registry以带令牌入口的user建键；心跳record的play_link可能
    直接是relay URL，其query自带g=，同样可解析。两者都要求mg一致。"""
    session = str(session or "").strip()
    if not mg or not session:
        return ""
    reg = _RELAY_PLAY_SESSION.get((str(user or ""), session))
    if reg and reg[0] == str(mg):
        return str(reg[1] or "")
    try:
        if "://" in session:
            parsed = urllib.parse.urlparse(session)
            path, query = parsed.path, parsed.query
        else:
            path, _, query = session.partition("?")
        if path != f"{ONLINE_PREFIX}/{mg}/relay":
            return ""
        return str(urllib.parse.parse_qs(query).get("g", [""])[0] or "")
    except ValueError:
        return ""


def _ios_relay_session_context(mg: str, session: str, user: str):
    """relay字节请求不带App令牌，其media上下文键的user与record不同；改按代际从
    进程内权威job取坐标，与请求用户无关。job已淘汰则返回None（保守拒绝）。"""
    gen = _ios_relay_session_generation(mg, session, user)
    if not gen:
        return None
    for j in list(_RELAY_JOBS.values()):
        if str(j.get("generation") or "") != gen:
            continue
        if str(j.get("mg") or "") != str(mg):
            continue  # 代际碰撞/伪造URL不得跨媒体取坐标。
        return {
            "key": str(j.get("key") or ""),
            "start": int(j.get("start") or 0),
            "timeline_start": _relay_timeline_start(j),
            "source_duration": float(j.get("duration") or 0),
            "generation": gen,
            "zero_based": bool(j.get("zero_based")),
            "updated": time.time(),
        }
    return None


def _bind_ios_relay_session(mg: str, generation: str, request: Request,
                            session: str = ""):
    if not mg or _client_of(request).kind != clientmod.IOS:
        return
    try:
        user = str(histmod.current_user() or "")
        session = str(session or request.headers.get("play-link") or "").strip()
        if not session:
            return
        key = (user, session)
        _RELAY_PLAY_SESSION.pop(key, None)
        _RELAY_PLAY_SESSION[key] = (str(mg), str(generation or ""))
        while len(_RELAY_PLAY_SESSION) > 256:
            _RELAY_PLAY_SESSION.pop(next(iter(_RELAY_PLAY_SESSION)))
        _log.info("iOS relay session bound mg=%s g=%s session=%s",
                  str(mg)[:8], str(generation)[:8], session[:8])
    except Exception:
        _log.debug("iOS relay session bind failed", exc_info=True)


def _bind_ios_relay_play_context(mg: str, j: dict, request: Request):
    if not mg or not j or _client_of(request).kind != clientmod.IOS:
        return
    try:
        user = str(histmod.current_user() or "")
        session = str(request.headers.get("play-link") or "").strip()
        ctx = {
            "key": str(j.get("key") or ""),
            "start": int(j.get("start") or 0),
            "timeline_start": _relay_timeline_start(j),
            "source_duration": float(j.get("duration") or 0),
            "generation": str(j.get("generation") or ""),
            "zero_based": bool(j.get("zero_based")),
            "updated": time.time(),
        }
        # play/record的play_link与relay的play-link是同一播放会话UUID。
        # 会话键防止旧Range覆盖新播放；media键仅供缺少会话ID的旧客户端兼容。
        keys = [(user, "media:" + str(mg))]
        if session:
            keys.insert(0, (user, "session:" + session))
        for key in keys:
            _RELAY_PLAY_CONTEXT.pop(key, None)
            _RELAY_PLAY_CONTEXT[key] = dict(ctx)
        while len(_RELAY_PLAY_CONTEXT) > 256:
            _RELAY_PLAY_CONTEXT.pop(next(iter(_RELAY_PLAY_CONTEXT)))
    except Exception:
        _log.debug("iOS relay play context bind failed", exc_info=True)


def _ios_relay_history_body(body: dict, request: Request) -> tuple[dict, bool]:
    """相对播放时间转回全片历史；零基上下文缺失时绝不写坏续播点。"""
    if _client_of(request).kind != clientmod.IOS:
        return body, True
    mg = str(body.get("media_guid") or "")
    if not mg:
        return body, True
    try:
        user = str(histmod.current_user() or "")
        session = str(body.get("play_link") or request.headers.get("play-link") or "").strip()
        media_key = (user, "media:" + mg)
        media_ctx = _RELAY_PLAY_CONTEXT.get(media_key)
        ctx = (_RELAY_PLAY_CONTEXT.get((user, "session:" + session))
               if session else media_ctx)
        if ctx is None and session:
            # 字节请求的media上下文键user与record不同；按代际从权威job取坐标。
            ctx = _ios_relay_session_context(mg, session, user)
        if ctx is None and session and media_ctx is not None:
            # 兼容：media上下文代际与会话登记一致时才取作旁证，
            # 防止旧会话迟到record套用新全片会话的start。
            reg = _RELAY_PLAY_SESSION.get((user, session))
            if reg and reg[0] == mg and reg[1] == str(media_ctx.get("generation") or ""):
                ctx = media_ctx
        if ctx is None:
            # 盘搜例外：native HLS（seg 代理透传网盘 m3u8）与 /pan/play mp4 透传
            # 的时间轴是全局的，不是零基 remux；snap ready 即证明源已解析。
            # 真 remux 的盘搜 relay 会话带 ctx.zero_based，走下面原有映射分支。
            _ps_target = _pick_episode(mg, request)
            if (_ps_target or {}).get("line") == PANSOU_LINE \
                    and _PANSOU_MAN_SNAP.get(mg):
                return body, True
            # 会话能解析出代际但job已淘汰：无法证明坐标，保守拒绝，
            # 避免把相对ts当全局写入。
            if session and _ios_relay_session_generation(mg, session, user):
                _log.info("iOS play/record skipped with evicted relay job "
                          "mg=%s session=%s", str(mg)[:8], session[:8])
                return body, False
            # 有会话ID时绝不回退到“最后一次relay”的start；media_ctx只用于
            # 判断该资源是否必须保守跳过。T4自己的HLS会话不做零基映射。
            target = _pick_episode(mg, request)
            if target and target.get("t4") and media_ctx is None:
                return body, True
            if target and target.get("t4") and session:
                # 当前target是T4不能证明这条迟到record属于T4。仅在该play_link
                # 对应仍有效的T4 session时保留全局历史，否则按淘汰relay拒绝。
                t4_session = session
                if "://" in session or session.startswith("/"):
                    try:
                        parsed = urllib.parse.urlparse(session)
                        t4_session = (urllib.parse.parse_qs(parsed.query).get("session", [""])[0]
                                      if parsed.path == f"{ONLINE_PREFIX}/{mg}/t4" else "")
                    except ValueError:
                        t4_session = ""
                if t4_session and _get_t4_service().session_target(mg, t4_session) is not None:
                    return body, True
            if media_ctx is not None:
                if session:
                    # 旧零基会话被淘汰后，不能用同媒体的新全片会话证明ts是全局时间。
                    _log.info("iOS play/record skipped with evicted session context "
                              "mg=%s session=%s media_g=%s", str(mg)[:8],
                              session[:8], str(media_ctx.get("generation") or "")[:8])
                    return body, False
                if media_ctx.get("zero_based"):
                    _log.info("iOS zero-based play/record skipped without session context")
                    return body, False
                return body, True
            if target and _guess_wrapper(target)[1]:
                _log.info("iOS zero-based play/record skipped without relay context")
                return body, False
            return body, True
        if not ctx.get("zero_based"):
            return body, True
        mapped = dict(body)
        relative = max(0, int(float(body.get("ts") or 0)))
        reset_to_zero = bool(body.get("reset")) and relative == 0
        timeline_start = float(ctx.get("timeline_start", ctx.get("start")) or 0)
        mapped["ts"] = (0 if reset_to_zero
                        else int(round(timeline_start + relative)))
        duration = float(ctx.get("source_duration") or 0)
        current = _RELAY_JOBS.get(str(ctx.get("key") or ""))
        if current is not None:
            duration = float(current.get("duration") or duration)
        if duration > 0:
            mapped["duration"] = int(round(duration))
        return mapped, True
    except Exception:
        _log.info("iOS zero-based play/record mapping failed", exc_info=True)
        return body, False


# 弹幕浮层用：最近一次在线播放的进度快照（进程内，重启即失；浮层只关心"现在在放什么"）
_DM_NOW: dict = {}


_DM_WARM: dict[str, float] = {}
# 弹幕库确实没有这部片时，30 分钟内直接回提示，不再每次等 5–10 秒去搜。
_DM_NODATA: dict[str, float] = {}
_DM_NODATA_TTL = 1800


def _dm_warm(title: str, season: int, episode: int) -> None:
    """播放开始就预热该片弹幕（后台任务，不占用起播路径）。

    作用：用户打开字幕菜单时 ASS 往往已经生成好，避免“等 1–7 秒才出弹幕”；
    同一片名 10 分钟内只预热一次，失败静默。
    """
    if not title:
        return
    key = f"{title}|{season}|{episode}"
    now = time.time()
    if now - float(_DM_WARM.get(key) or 0) < 600:
        return
    _DM_WARM[key] = now
    if len(_DM_WARM) > 500:
        _DM_WARM.clear()
        _DM_WARM[key] = now
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    async def _run() -> None:
        try:
            await danmaku.for_title(title, season, episode)
        except Exception:  # noqa: BLE001
            pass

    try:
        loop.create_task(_run())
    except Exception:  # noqa: BLE001
        pass


def _dm_capture_play(ig: str, body: dict, line: str = "") -> None:
    """记录当前播放片名/季集/进度，供 /v/api/ext/danmaku/now 给浮层取用。"""
    try:
        title, season, ep = "", 0, 0
        e = store.get_episode(ig)
        brief = None
        if e:
            brief = store.get_title_by_guid(e.get("online_guid", ""))
            ep = int(e.get("index") or 0) + 1
        if brief is None:
            brief = store.get_title_by_guid(ig)
        if brief:
            title = str(brief.get("title") or brief.get("tv_title") or "")
            season = int(brief.get("season_number") or 0)
        if not title:
            return
        if brief and _dm_rec_is_movie(brief):
            season, ep = 0, 0
        try:
            if config.get().get("danmaku_native_sub", True):
                _dm_warm(title, season, ep)
        except Exception:  # noqa: BLE001
            pass
        _DM_NOW.update({
            "title": title, "season": season, "episode": ep,
            "ts": float(body.get("ts") or 0),
            "duration": int(float(body.get("duration") or 0)),
            "guid": ig, "media_guid": str(body.get("media_guid") or ""),
            "line": str(line or ""),
            "at": time.time(),
        })
    except Exception:  # noqa: BLE001  进度快照失败不得影响播放记录
        pass


@app.get("/v/api/ext/danmaku/now")
async def ext_danmaku_now(request: Request):
    """浮层拉取的"当前播放"：片名/季集/进度（分段请求与 play/record 都会刷新 at）。"""
    d = dict(_DM_NOW)
    now = time.time()
    if d:
        age = now - float(d.get("at") or 0)
        playing = age < 22
        d["age"] = round(age, 2)
        d["position"] = round(float(d.get("ts") or 0) + (age if playing else 0), 2)
        d["playing"] = playing
    return JSONResponse({"code": 0, "msg": "", "data": d, "server_time": now})


def _burn_resolve(body: dict | None) -> dict | None:
    """把「当前播放/手动指定」解析成烧录所需的影片身份与取源地址。"""
    body = dict(body or {})
    if not body:
        body = dict(_DM_NOW)
    guid = str(body.get("guid") or body.get("item_guid")
               or body.get("media_guid") or "")
    if not guid:
        return None
    line = str(body.get("line") or "")
    season = max(0, int(body.get("season") or 0))
    index = body.get("index")
    try:
        index = int(index) if index is not None else None
    except (TypeError, ValueError):
        index = None
    og = ""
    parts = _parse_line_item_parts(guid)
    if parts:
        og, line0, pidx, pseason = parts
        line = line or line0
        if index is None:
            index = pidx
        if pseason:
            season = season or max(0, int(pseason) - 1)
    if not og:
        ep = store.get_episode(guid)
        if ep:
            og = str(ep.get("online_guid") or "")
            if index is None:
                index = int(ep.get("index") or 0)
        if not og:
            og = str(store.online_guid_by_media(guid) or "")
        if not og:
            t = store.get_title_by_guid(guid)
            if t:
                og = str(t.get("guid") or "")
        if not og:
            og = str(_history_og_by_media(guid) or "")
    if not og:
        return None
    brief = store.get_title_by_guid(og) or catalog.find_brief_by_guid(og) or {}
    title = str(brief.get("title") or body.get("title") or "")
    if not title:
        return None
    is_tv = bool(inj.is_tv(brief))
    if index is None:
        index = 0
    season = int(season or brief.get("season_number") or 0)
    if not line:
        try:
            line = (_line_pick_of(str(body.get("media_guid") or ""),
                                  str(body.get("video_guid") or ""))
                    or store.best_line(og) or "")
        except Exception:  # noqa: BLE001
            line = ""
    if not line:
        return None
    episode = int(body.get("episode") or 0) or (int(index) + 1 if is_tv else 0)
    # 取源必须用「线路锁定的 media_guid」：/v/media/online/<guid>/main.m3u8 只认
    # ep_media_guid(集 guid, line)，裸集 guid/影片 guid 会 404。
    if is_tv:
        basic = ep_media_guid(episode_guid(og, "", int(index)), line)
    else:
        basic = ep_media_guid(og, line)
    return {"og": og, "title": title, "season": season, "episode": episode,
            "index": int(index), "line": line, "basic": basic, "is_tv": is_tv}


@app.post("/v/api/ext/danmaku/burn/start")
async def ext_danmaku_burn_start(request: Request):
    """为当前播放（或手动指定）生成「弹幕版」HLS：后台单并发，不阻塞播放。"""
    if not (danmaku.enabled() or danmaku._external() or danmaku.running()):
        return JSONResponse({"code": 1, "msg": "弹幕组件未启用，无法生成弹幕版"},
                            status_code=400)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    if not isinstance(body, dict):
        body = {}
    info = _burn_resolve(body)
    if not info:
        return JSONResponse(
            {"code": 1, "msg": "解析不到正在播放的影片（请先播放一集，或手动指定）"},
            status_code=400)
    if dm_burn.is_line(info["line"]) or info["line"].startswith(
            ("builtin-pansou::",)):
        return JSONResponse({"code": 1, "msg": "请选择普通资源站线路再生成"},
                            status_code=400)
    base = (await _self_tcp_base()).rstrip("/")
    src = (f"{base}/v/media/online/{info['basic']}/main.m3u8"
           f"?line={urllib.parse.quote(info['line'], safe='')}&index={int(info['index'])}")
    try:
        _dur = float(body.get("duration") or body.get("total_ts")
                     or (_DM_NOW.get("duration") or 0) or 0)
    except (TypeError, ValueError):
        _dur = 0.0
    job = await dm_burn.start(og=info["og"], title=info["title"],
                              season=int(info["season"]),
                              episode=int(info["episode"]),
                              index=int(info["index"]), src_url=src,
                              duration=_dur)
    return JSONResponse({"code": 0, "msg": "", "data": job})


@app.get("/v/api/ext/danmaku/burn/status")
async def ext_danmaku_burn_status():
    rows = dm_burn.jobs()
    return JSONResponse({"code": 0, "msg": "", "data": {
        "jobs": rows,
        "running": next((r["key"] for r in rows if r.get("state") == "running"), ""),
        "count": len(rows),
    }})


@app.get("/v/api/ext/danmaku/burn/cache")
async def ext_danmaku_burn_cache():
    return JSONResponse({"code": 0, "msg": "", "data": dm_burn.cache_stats()})


@app.post("/v/api/ext/danmaku/burn/cache/clean")
async def ext_danmaku_burn_cache_clean():
    return JSONResponse({"code": 0, "msg": "", "data": dm_burn.clean_cache()})


@app.get("/v/danmaku/burn/{skey}/{index}/{name}")
async def danmaku_burn_file(skey: str, index: int, name: str):
    """烧录产物：只读已生成完成的集，视频分片按 HLS 常规播放。"""
    p = dm_burn.file_path(skey, index, name)
    if p is None:
        return JSONResponse({"code": 404, "msg": "not found"}, status_code=404)
    media = ("application/vnd.apple.mpegurl" if name.endswith(".m3u8")
             else "video/mp2t" if name.endswith(".ts") else "application/octet-stream")
    return FileResponse(p, media_type=media,
                        headers={"Cache-Control": "public, max-age=3600"})


@app.post("/v/api/v1/play/record")
async def play_record(request: Request):
    import json
    try:
        body = json.loads(await request.body() or b"{}")
    except Exception:
        body = {}
    body, record_progress = _ios_relay_history_body(body, request)
    if not record_progress:
        return JSONResponse({"code": 0, "msg": "", "data": True})
    ig = body.get("item_guid", "")
    # 本次播放实际线路：固定线卡 guid 自带线路；普通播放靠 play/play 的手切记录。
    _rec_line = (_guid_line(ig)
                 or _guid_line(body.get("media_guid", ""))
                 or _line_pick_of(body.get("media_guid", ""),
                                  body.get("video_guid", "")))
    if _parse_line_item_guid(ig) or _parse_line_season_guid(ig):
        # 固定线路卡上报：归一化为原影片/基础集 guid 再记录，保证续播身份统一、
        # 不按资源站拆分；media/video guid 保留线路信息仅作参考，不参与历史键。
        body["item_guid"] = _normalize_history_guid(ig)
        history.record(body, snapshot=_history_snapshot(ig, body["item_guid"]),
                       line=_rec_line)
        _dm_capture_play(body["item_guid"], body, _rec_line)
        return JSONResponse({"code": 0, "msg": "", "data": True})
    if store.get_title_by_guid(ig) or store.get_episode(ig):
        # 记录在线播放进度到本地（继续观看），不上报官方库
        history.record(body, snapshot=_history_snapshot(ig, ig, line=_rec_line),
                       line=_rec_line)
        _dm_capture_play(ig, body, _rec_line)
        return JSONResponse({"code": 0, "msg": "", "data": True})
    # store 缓存可能已淘汰该片，但 history 里已有该 guid（含快照）：进度仍应更新，
    # 不能因此 forward 到官方（否则在线片的续播点会丢失、从头播放）。
    if history.get(ig):
        prev_snap = history.get_snapshot(ig)
        history.record(body, snapshot=prev_snap, line=_rec_line)
        _dm_capture_play(ig, body, _rec_line)
        return JSONResponse({"code": 0, "msg": "", "data": True})
    return await forward_upstream(request)


def _history_snapshot(raw_guid: str, norm_guid: str, line: str = "") -> dict | None:
    """为一次播放记录构造精简 brief 快照（离线容错，任何异常返回 None）。

    store 缓存可能已淘汰该片；快照让续播不依赖 store 是否仍保留。剧集按归一化
    后的集 guid 提取当前集线路条目，电影存首条可播线路。
    """
    try:
        import history as _hmod
        brief = None
        ep = store.get_episode(norm_guid)
        if ep:
            brief = store.get_title_by_guid(ep.get("online_guid", ""))
        if brief is None:
            brief = store.get_title_by_guid(norm_guid)
        if brief is None:
            # 复合线路卡：解析出原影片 guid 再试
            parsed = _parse_line_item_guid(raw_guid)
            if parsed:
                brief = store.get_title_by_guid(parsed[0])
                if brief is None and ep is None:
                    ep = store.get_episode(norm_guid) or None
        if brief is None:
            return None
        return _hmod.build_snapshot(brief, norm_guid, ep,
                                    line=line or _guid_line(raw_guid))
    except Exception:  # noqa: BLE001  快照失败不得影响进度记录主流程
        return None


def _history_from_snapshot(rec: dict):
    """store 缓存淘汰后，用历史快照重建 (brief, ep)。

    返回 (brief, ep_or_None)；快照缺失/无效返回 (None, None)。
    剧集快照的 lines 只含当前集条目，据此构造最小 ep 供 history_item/play_info 复用。
    """
    try:
        snap = rec.get("snapshot")
        if not isinstance(snap, dict) or not snap.get("guid"):
            return None, None
        brief = dict(snap)
        ig = rec.get("item_guid", "")
        # 集序号：真实 ep guid 是 hash 无法反解，依赖快照写入时存的 _ep_index
        ep_idx = snap.get("_ep_index")
        if ep_idx is None and isinstance(ig, str) and ig.startswith("ep:"):
            try:
                ep_idx = int(ig.rsplit(":", 1)[-1])
            except ValueError:
                ep_idx = None
        ep = None
        if ep_idx is not None:
            try:
                ep_idx = int(ep_idx)
            except (TypeError, ValueError):
                ep_idx = None
        if ep_idx is not None:
            lines = brief.get("lines") or {}
            default_line = next(iter(lines), "")
            ep = {
                "ep_guid": snap.get("_ep_guid") or ig,
                "online_guid": brief["guid"],
                "index": ep_idx,
                "episode_number": ep_idx + 1,
                "season": 1,
                "season_guid": season_guid(brief["guid"]),
                "title": brief.get("title", ""),
                "default_line": default_line,
                "lines": list(lines.keys()),
                "ep_title": (lines.get(default_line) or [{}])[0].get("title", "")
                if default_line else "",
                "line": default_line,
            }
        # 注意：不把精简快照回注 store 主缓存。快照每条线路只含当前集，回注会
        # 覆盖 store 里可能存在的完整 brief（导致 is_tv 误判、ep_guid 对不上）。
        # 快照仅在本次请求内用于构造 play/info 卡片，store 仍由搜索链路自行维护。
        return brief, ep
    except Exception:  # noqa: BLE001
        return None, None


def _history_del_targets(raw_ids) -> tuple[list[str], list[str]]:
    """把客户端提交的删除 guid 展开成候选历史键与所属剧集 guid（合并自 1.4.116）。

    客户端「播放记录」按剧折叠成一张卡，卡片 guid 可能是集 guid（hash，无法反解）、
    线路复合 guid、季 guid 或影片 guid；升级后 store 索引为空，只能靠 history.json
    里真实存在的键判断归属。
    """
    keys: list[str] = []
    shows: list[str] = []

    def _add(lst: list[str], v) -> None:
        if isinstance(v, str) and v and v not in lst:
            lst.append(v)

    for g in raw_ids:
        if not isinstance(g, str) or not g:
            continue
        _add(keys, g)
        _add(keys, _normalize_history_guid(g))
        parsed = _parse_line_item_guid(g)
        if parsed:
            og, _line, idx = parsed
            _add(keys, og)
            _add(keys, episode_guid(og, "", idx))
            _add(shows, og)
        season = _parse_line_season_guid(g)
        if season:
            _add(keys, season_guid(season[0], season[2]))
            _add(shows, season[0])
    return keys, shows


@app.delete("/v/api/v1/play/record")
async def play_record_delete(request: Request):
    import json
    ids = []
    try:
        body = await request.body()
        if body:
            j = json.loads(body)
            if isinstance(j, dict):
                g = j.get("item_guid") or j.get("guid")
                ids = g if isinstance(g, list) else ([g] if g else [])
            elif isinstance(j, list):
                ids = [x.get("item_guid") if isinstance(x, dict) else x for x in j]
    except Exception:
        ids = []
    raw_ids = [g for g in ids if isinstance(g, str) and g]
    # 在线历史卡片的 item_guid 是扩展自造的 32 位 hex（不是 fnmedia-line-item:*
    # 复合前缀），store 内存缓存淘汰 / 服务重启 / 升级后，前缀解析和
    # get_title_by_guid 都不再命中。官方主服务也没有这个 item，继续转发只会让
    # 官方按 item_guid 查库失败并永久保留卡片。只要当前账号 history 里还有这条
    # 记录，它就是扩展自己的历史，直接删除，优先于 forward_upstream。
    keys, shows = _history_del_targets(raw_ids)
    history_ids = [k for k in keys if history.get(k)]
    for g in raw_ids:
        # 按剧折叠删除时提交的可能只是剧集 guid，记录键却是各集 hash guid。
        if g not in shows and history.has_show(g):
            shows.append(g)
    if history_ids or shows:
        history.delete(history_ids, shows=shows or None)
        return JSONResponse({"code": 0, "msg": "", "data": True})
    ids = [_normalize_history_guid(g) for g in raw_ids
           if (_parse_line_item_guid(g) or _parse_line_season_guid(g)
               or store.get_title_by_guid(g) or store.get_episode(g))]
    if ids:
        history.delete(ids)
        return JSONResponse({"code": 0, "msg": "", "data": True})
    return await forward_upstream(request)


@app.get("/v/api/v1/play/list")
async def play_list(request: Request):
    upstream = await forward_upstream(request)
    try:
        import json
        data = json.loads(upstream.body)
    except Exception:
        return upstream
    local_items = data.get("data") if isinstance(data, dict) else None
    if not isinstance(local_items, list):
        local_items = []

    online_items = []
    # 同一部剧的多集只展示最近在看的那一集（issue #20）：以剧集 online_guid 折叠，
    # 无 ep 信息的标题按自身 guid 独立成卡。
    best_by_show: dict[str, tuple[float, dict]] = {}
    standalone = []
    for rec in history.all():
        ig = rec.get("item_guid", "")
        ep = store.get_episode(ig)
        brief = store.get_title_by_guid(ig)
        if ep:
            brief = store.get_title_by_guid(ep["online_guid"])
        if not brief:
            # store 缓存已淘汰：用历史快照重建，使「继续播放」不丢失
            brief, snap_ep = _history_from_snapshot(rec)
            if snap_ep and not ep:
                ep = snap_ep
        if not brief:
            continue  # 既无缓存也无快照（旧记录），无法展示
        show = ep.get("online_guid") if ep else brief.get("guid") or ig
        up = float(rec.get("updated_at", 0) or 0)
        card = inj.history_item(brief, rec, ep)
        card["_show"] = show
        # 同一部剧可能同时有影片级记录和各集记录：集级（快照带 _ep_index）才是
        # 真实续播点，优先于影片级；同级再按最近交互时间。
        is_ep_rec = isinstance(rec.get("snapshot"), dict) and \
            rec["snapshot"].get("_ep_index") is not None
        rank = (1 if is_ep_rec else 0, up)
        if show:
            prev = best_by_show.get(show)
            if prev is None or rank >= prev[0]:
                best_by_show[show] = (rank, card)
        else:
            standalone.append(card)
    online_items = [c for _, c in best_by_show.values()] + standalone

    # 在线历史按最近播放排序，置顶；按剧/标题 guid 与官方去重
    online_items.sort(key=lambda x: x.get("_updated_at", 0), reverse=True)
    online_guids = {x.get("guid") for x in online_items} | \
        {x.get("_show") for x in online_items if x.get("_show")}
    local_only = [x for x in local_items if x.get("guid") not in online_guids]
    # 剥掉私有字段
    for o in online_items:
        o.pop("_online", None)
        o.pop("_updated_at", None)
        o.pop("_year", None)
        o.pop("_show", None)
    online_items = clientmod.normalize_cards(online_items, _client_of(request))
    return JSONResponse({"code": 0, "msg": "", "data": online_items + local_only},
        headers={"Content-Type": "application/json; charset=utf-8"})


# 在线 RPC 不交给官方文件任务；T4 HLS 切线更新独立播放会话。
@app.post("/v/api/v1/media/p")
async def media_p(request: Request):
    import json
    try:
        body = json.loads(await request.body() or b"{}")
    except Exception:
        body = {}
    link = body.get("playLink", "")
    try:
        parsed = urllib.parse.urlsplit(link) if isinstance(link, str) else None
    except ValueError:
        parsed = None
    online = bool(parsed and parsed.path.startswith(ONLINE_PREFIX + "/"))
    if online:
        parts = parsed.path.removeprefix(ONLINE_PREFIX + "/").split("/")
        session = urllib.parse.parse_qs(parsed.query).get("session", [""])[0]
        if len(parts) == 2 and parts[1] == "t4" and session:
            mg = parts[0]
            target = _get_t4_service().session_target(mg, session)
            if target is None:
                return JSONResponse({"code": -1, "msg": "播放会话已过期，请重新播放",
                                     "data": {"result": "fail"}}, status_code=410)
            if body.get("req") == "media.resetQuality":
                try:
                    quality = body.get("quality") or {}
                    names = [choice["line"] for choice in _line_choices(target)]
                    line = _line_of_bitrate(quality.get("bitrate"), names)
                    if line is None:
                        raise t4.T4Error("请选择 T4 源线路，不支持服务端转码清晰度")
                    target = _t4_selected_target(mg, target, {"line": line}, request)
                    playback = await _get_t4_service().resolve(ext_client(request), target)
                    await _get_t4_media().identify(ext_client(request), playback)
                    if playback.wrapper != "HLS":
                        raise t4.T4Error("线路媒体格式不同，请重新进入播放")
                    _get_t4_service().set_session_target(mg, session, target)
                except t4.T4Error as exc:
                    return JSONResponse({"code": -1, "msg": str(exc),
                                         "data": {"result": "fail"}}, status_code=502)
            elif body.get("req") == "media.quit":
                _get_t4_service().close_session(mg, session)
    if isinstance(link, str) and link and (
            online or _get_t4_service().owns_playback_url(link)):
        return JSONResponse({"code": 0, "msg": "",
                             "data": {"reqid": body.get("reqid", ""), "result": "succ"}})
    return await forward_upstream(request)


# ------------------------------------------------------------- HLS 代理

def _line_key_match(want: str, got: str) -> bool:
    """判断请求线路名与实际选中线路是否同一条（兼容 源前缀::显示名 与裸显示名）。"""
    if not want or not got:
        return False
    if want == got:
        return True
    def disp(k: str) -> str:
        return k.split("::", 1)[1] if "::" in k else k
    return disp(want) == disp(got)


def _pick_episode(mg: str, request: Request) -> dict | None:
    # 固定线路卡：优先按 guid 中携带的影片/线路/集序号直接解析，禁止自动选优。
    fixed = _fixed_media_target(mg, request)
    if fixed is not None:
        return fixed
    _alias = _CATALOG_MEDIA_TARGETS.get(mg)
    if _alias is not None:
        return dict(_alias)
    # mg 本身是 chart guid（媒体库直进）：绑定记录挂在其确定性 media guid 上，
    # 先按 media guid 取集；取不到再落入下面的常规解析（兼容旧记录/回源）。
    if mg and chart_cache.is_chart_guid(mg) and not store.resolve_media_guid(mg):
        _t = _pick_episode(media_guid(mg), request)
        if _t:
            return _t
    # 全网回源别名：内置线路全死、已按片名找到别的可播记录时，原 mg 改指新记录
    alt_og = _MEDIA_REDIRECT.get(mg)
    if alt_og:
        try:
            index = int(request.query_params.get("index", "0"))
        except ValueError:
            index = 0
        r = store.resolve_episode(alt_og, request.query_params.get("line"), index)
        if r:
            if index > 0 or r.get("ep_guid"):
                return dict(r, online_guid=alt_og, kind="episode",
                            ep_guid=r.get("ep_guid")
                            or store.episode_guid_at(alt_og, index))
            return dict(r, online_guid=alt_og, kind="title")
    # 优先：mg 已绑定具体某集（TV 选集）或标题第一集
    target = store.resolve_media_guid(mg)
    if target:
        base_og = target.get("online_guid", "")
        base_index = int(target.get("index", 0) or 0)
        # query 可显式覆盖集序/线路（master 变体、STRM/调试用）
        if request.query_params.get("index") is not None or request.query_params.get("line"):
            try:
                idx = int(request.query_params.get("index", target.get("index", 0)))
            except ValueError:
                idx = target.get("index", 0)
            want_line = request.query_params.get("line")
            r = store.resolve_episode(
                target["online_guid"], want_line, idx)
            # 用户显式选的线路不在本条同名记录里（同名多记录、各挂部分线路）：
            # 回退到含该线路、线路最全的同名聚合记录，避免静默放第一条死链。
            if r and want_line and not _line_key_match(want_line, r.get("line", "")):
                alt_og = store.find_title_with_line(
                    target.get("title", ""), want_line)
                if alt_og and alt_og != target["online_guid"]:
                    ar = store.resolve_episode(alt_og, want_line, idx)
                    if ar:
                        r = ar
                        target = dict(target, online_guid=alt_og)
            if r:
                new_index = int(r.get("index", idx) or 0)
                new_eg = target.get("ep_guid", "")
                if new_index != base_index or target["online_guid"] != base_og:
                    # 换集/换聚合记录后不能沿用旧集ep_guid，否则续播历史会借错集。
                    new_eg = (r.get("ep_guid") or store.episode_guid_at(
                        target["online_guid"], new_index))
                new_kind = ("episode" if new_index != base_index
                            or target["online_guid"] != base_og else target.get("kind"))
                return dict(r, online_guid=target["online_guid"],
                            ep_guid=new_eg, kind=new_kind)
        return target
    # 兼容：未在索引中的旧 mg，退回标题解析；也支持秒进时登记的待绑定榜单片
    og = _MEDIA_REDIRECT.get(mg) or store.online_guid_by_media(mg) \
        or _PENDING_MEDIA_CHART.get(mg)
    if not og:
        return None
    try:
        index = int(request.query_params.get("index", "0"))
    except ValueError:
        index = 0
    return store.resolve_episode(og, request.query_params.get("line"), index)


def _client_direct_only(t: dict) -> bool:
    """该已解析目标必须让客户端直连 302（网盘 /d 直链等），不能走本代理抓流。

    特性中立：不直接引用私有模块名，公开构建同样成立。判定依据是解析阶段对
    “客户端直连”类型打的标记。"""
    return bool(t.get("client_direct"))


def _dodge_known_bad(picked: dict, request: Request) -> dict:
    """零成本换线：当前线在坏线记忆/源级熔断中、且用户没有显式指定该线时，换到健康候选。
    让“退出重放”不再黏在上一次切坏的线路上（不发起任何探测网络请求）。"""
    if not picked or not _autofail_on():
        return picked

    def _is_bad(p: dict) -> bool:
        if _line_is_bad(p):
            return True
        # 源级取流熔断（整站取流域名不可达）：同样零成本跳过
        try:
            sk = sourcehealth.source_key_of(p.get("line"), p)
            return bool(sk) and sourcehealth.is_dead(sk)
        except Exception:
            return False

    if not _is_bad(picked):
        return picked
    # 用户在播放器里明确选了这条坏线（query 带 line）则尊重其选择，交给探测逻辑
    if request.query_params.get("line"):
        return picked
    for c in _episode_candidates(picked):
        if not _is_bad(c):
            _log.info("跳过已知坏线/熔断源 %s -> %s", picked.get("line"), c.get("line"))
            return c
    return picked


async def _await_pending_chart(mg: str) -> str:
    """若该 media 属于秒进播放页、尚未绑定完成的榜单片，等待其后台绑定结束。"""
    og = _PENDING_MEDIA_CHART.get(mg) or store.online_guid_by_media(mg)
    if og and chart_cache.is_chart_guid(og):
        existing = store.get_title_by_guid(og)
        if existing and not _chart_binding_matches(og, existing):
            _drop_chart_binding(og)
        if not store.resolve_media_guid(mg):
            await resolve_chart(og)
            return og if not store.resolve_media_guid(mg) else ""
    return ""


def _burn_seg_name(url: str) -> str:
    try:
        return urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1]
    except Exception:  # noqa: BLE001
        return ""


def _burn_local_path(name_or_url: str) -> str:
    """烧录清单/分片 URL → 本机路径前缀（/v/danmaku/burn/<skey>/<idx>/<name>）。"""
    try:
        path = urllib.parse.urlsplit(name_or_url).path
    except Exception:  # noqa: BLE001
        return ""
    if not path.startswith("/v/danmaku/burn/"):
        return ""
    return path


def _rewrite_burn_playlist(text: str, mg: str, skey: str, index: int,
                           base: str) -> str:
    """把烧录清单里的相对分片改成 /seg?u=<b64 本机烧录地址>，播放器只认本进程。"""
    out = []
    for line in text.splitlines():
        t = line.strip()
        if not t or t.startswith("#"):
            out.append(line)
            continue
        if t.startswith("/v/danmaku/burn/"):
            name = t.rsplit("/", 1)[-1]
        else:
            name = t.split("?", 1)[0].rsplit("/", 1)[-1]
        if not name:
            out.append(line)
            continue
        absolute = f"{base.rsplit('/', 1)[0]}/{name}"
        out.append(_seg_url(mg, absolute))
    return "\n".join(out) + ("\n" if text.endswith("\n") else "")


def _seg_url(mg: str, absolute: str, qs: str = "") -> str:
    suffix = f"&{qs}" if qs else ""
    return f"{ONLINE_PREFIX}/{mg}/seg?u={b64e(absolute)}{suffix}"


# 混合直连：按源站 host 记忆“裸连（不带 Referer/UA）是否可播”，避免每条线重复探测。
# 值为 (时间戳, 是否可直连)；TTL 由 config.direct_play_probe_ttl 控制。
_DIRECT_HOST_CACHE: dict[str, tuple[float, bool]] = {}


def _direct_play_on() -> bool:
    try:
        return bool(config.get().get("direct_play_enabled", False))
    except Exception:
        return False


async def _direct_eligible(client: httpx.AsyncClient, url: str) -> bool:
    """探测某分片 URL 在播放端裸连（无自定义头）下是否可直连。

    只做一次轻量 GET 读 2KB 即停；同 host 结果按 TTL 记忆。任何异常/非 2xx 都
    判定不可直连，调用方自动回退中转，绝不影响可播性。"""
    if not _direct_play_on() or not url:
        return False
    host = urllib.parse.urlsplit(url).netloc.lower()
    if not host:
        return False
    try:
        ttl = float(config.get().get("direct_play_probe_ttl", 1800) or 1800)
    except (TypeError, ValueError):
        ttl = 1800.0
    now = time.time()
    hit = _DIRECT_HOST_CACHE.get(host)
    if hit and now - hit[0] < ttl:
        return hit[1]
    ok = False
    if not bool(config.get().get("direct_play_probe", True)):
        # 关闭探测=乐观直连（仍由失败回退兜底）
        ok = True
    else:
        try:
            # 探测会阻塞清单返回，直接叠加到首帧耗时：3.5s 足够判断常见 CDN，
            # 超时即判不可直连、回退中转（1.4.116 收紧，原为 8s）。
            async with client.stream("GET", url, headers={},
                                     timeout=httpx.Timeout(3.5)) as rr:
                if rr.status_code in (200, 206):
                    async for _ in rr.aiter_bytes(2048):
                        break
                    ok = True
        except Exception:
            ok = False
    _DIRECT_HOST_CACHE[host] = (now, ok)
    if len(_DIRECT_HOST_CACHE) > 512:
        for old in list(_DIRECT_HOST_CACHE)[:256]:
            _DIRECT_HOST_CACHE.pop(old, None)
    return ok





if not features.CATVOD:
    # 公开构建剥离小雅实现后，共享分支仍需有符号定义；关闭特性时不会进入这些分支。
    _XIAOYA_MEDIA_INFO = {}
    _XIAOYA_MAN_FUT = {}
    _XIAOYA_MAN_TASK = {}
    _XIAOYA_MAN_WAITERS = {}

    async def _xiaoya_prepare(target: dict, request: Request = None):
        return target, {}, {"mode": "direct", "selected_audio_index": 0,
                            "audio_index": 0, "reason": "catvod-disabled"}

    def _xiaoya_stream_contract(sl: dict, target: dict, meta: dict,
                                compat: dict, mg: str = "") -> dict:
        return sl


# ---------------- 心魔/TVBox 配置源：播放解析（纯 Python，无安卓依赖） ----------------
def _xinmo_source_for(picked: dict) -> dict | None:
    """根据剧集 play_from（"xinmo-xxx:线路"）找到对应心魔配置源。"""
    pf = str(picked.get("play_from") or "")
    sid = pf.split(":", 1)[0] if ":" in pf else pf
    for s in config.all_sources():
        if s.get("xinmo") and s.get("id") == sid:
            return s
    return None


async def _resolve_xinmo(picked: dict) -> bool:
    """按心魔配置规则解析播放页，嗅探出真实媒体地址后交给原有直链/HLS 代理流程。"""
    vid = str(picked.get("url") or "")
    if not vid:
        return False
    source = _xinmo_source_for(picked)
    if not source:
        return False
    try:
        import xinmo
        cfg = providers._xinmo_cfg(source)
        if not cfg:
            return False
        pf = str(picked.get("play_from") or "")
        flag = pf.split(":", 1)[1] if ":" in pf else ""
        res = await asyncio.wait_for(
            asyncio.to_thread(xinmo.play, cfg, flag, vid), timeout=20)
        url = str((res or {}).get("url") or "")
        if not url:
            return False
        picked["url"] = url
        picked["xinmo"] = False
        h = res.get("header")
        headers = json.loads(h) if isinstance(h, str) and h else (h or {})
        picked["headers"] = headers or {"User-Agent": providers._XINMO_UA}
        path = url.split("?", 1)[0].lower()
        picked["m3u8"] = path.endswith(".m3u8")
        return True
    except Exception:
        return False






# —— 多网盘识别注册表 ———————————————————————————————————————————————
# “网盘资源”的判定：播放地址/线路名/影片名里出现某家网盘的分享链接，或四盘
# 聚合源的中转占位（Seedhub/盘搜类）。纯通用识别（仅 re），公开/私有构建都需要，
# 因此必须放在 PRIVATE 块之外：lite 包的播放排序也会调用 _pan_match。
# 分享链接常带 ?pwd= 提取码；正则必须把 query 一起收进 match.group(0)，
# 否则 _resolve_guard_pan 只拿到截断到 ? 前的 URL，提取码会丢。
_PAN_URL_TAIL = r"(?:\?[^\s\"'<>]*)?"
_PAN_PROVIDERS = [
    {"key": "quark", "name": "夸克网盘", "playable": True,
     "patterns": [r"pan\.quark\.cn/s/[A-Za-z0-9]+" + _PAN_URL_TAIL,
                  r"drive\.quark\.cn/[^\s\"']*" + _PAN_URL_TAIL]},
    {"key": "uc", "name": "UC网盘", "playable": True,
     "patterns": [r"(?:pan|drive)\.uc\.cn/s/[A-Za-z0-9]+" + _PAN_URL_TAIL,
                  r"drive\.uc\.cn/[^\s\"']*" + _PAN_URL_TAIL]},
    {"key": "ali", "name": "阿里云盘", "playable": True,
     "patterns": [r"(?:alipan|aliyundrive)\.com/s/[A-Za-z0-9]+" + _PAN_URL_TAIL,
                  r"www\.alipan\.com/s/[A-Za-z0-9]+" + _PAN_URL_TAIL]},
    {"key": "baidu", "name": "百度网盘", "playable": True,
     "patterns": [r"pan\.baidu\.com/s/[A-Za-z0-9_%-]+" + _PAN_URL_TAIL]},
    {"key": "xunlei", "name": "迅雷云盘", "playable": True,
     "patterns": [r"pan\.xunlei\.com/s/[A-Za-z0-9_-]+" + _PAN_URL_TAIL,
                  r"pan\.xunlei\.com/share/[^\s\"'<>]*" + _PAN_URL_TAIL]},
    {"key": "p115", "name": "115网盘", "playable": False,
     "patterns": [r"115\.com/s/[A-Za-z0-9]+" + _PAN_URL_TAIL]},
    {"key": "tianyi", "name": "天翼云盘", "playable": False,
     "patterns": [r"cloud\.189\.cn/[^\s\"'<>]*" + _PAN_URL_TAIL,
                  r"(?:cloud|pan)\.189\.cn/[^\s\"'<>]*" + _PAN_URL_TAIL]},
    {"key": "yidong", "name": "移动云盘", "playable": False,
     "patterns": [r"yun\.139\.com/[^\s\"'<>]*" + _PAN_URL_TAIL]},
]
for _pv in _PAN_PROVIDERS:
    _pv["re"] = re.compile("|".join(_pv["patterns"]), re.I)

# 四盘聚合源（Seedhub 等）的中转占位：redirect_to=pan_id_<id>，最终由其 302
# 解出真实夸克链接（前置 Cloudflare 时解不开则回退）。
_PAN_LINKSTART_RE = re.compile(r"link_start/[^\s\"']*redirect_to=pan_id_(\d+)")


def _pan_match(text: str):
    """在一段文本（播放地址/线路名/影片名）里识别网盘分享，返回 provider 或 None。"""
    if not text:
        return None
    s = str(text)
    for pv in _PAN_PROVIDERS:
        if pv["re"].search(s):
            return pv
    return None


# ===== 手动 PanSou 线：lite 安全兜底 =====
# 真实实现（搜索/转存状态机）在下方 GUARD 私有特性块内，公开 lite 构建整块剥离。
# 但共享的播放/选线代码仍会引用下列名字；此处给恒假/空操作定义，保证 lite 不产生
# NameError、也绝不会出现网盘线。full 版加载时块内真实定义会覆盖这些兜底。
PANSOU_LINE = "builtin-pansou::PanSou网盘高清"
_XIAOYA_PLAY_WAIT = 8.0  # 小雅手切线路现场绑定等待（秒）
_SCOPE_HEAL_TS: dict[str, float] = {}  # 单源路由自愈节流时间戳
PANSOU_LABEL = "🎞️网盘高清（PanSou）"
XIAOYA_LINE = "builtin-xiaoya::小雅资源"
XIAOYA_LABEL = "小雅资源"
_XIAOYA_MEDIA_MAP: dict[str, tuple] = {}
_XIAOYA_MAN_EPS: dict[str, tuple[float, list[dict]]] = {}
# 冷启动恢复：小雅 media/video guid 是哈希（不可反解），重启后内存映射清空会让
# App 复用缓存 media_guid 直接取 media/range|direct 时反查不到 → 落兜底透传官方
# 报 403/404「无法播放」。落盘映射并在启动时回填，使重启后旧 guid 仍可恢复播放。
# b7：状态目录可注入，与 store.py 同口径（`FNM_STATE_DIR` 只作覆盖，默认仍是
# repo/state）。原先硬编码导致跑测试会写真实 state/，gate 的
# test_wrote_install_state 因此必然红。
_XIAOYA_MEDIA_STATE = Path(
    os.environ.get("FNM_STATE_DIR")
    or (Path(__file__).resolve().parent.parent / "state")
) / "xiaoya_media.json"
_XIAOYA_MEDIA_LOCK = threading.Lock()
_XIAOYA_MEDIA_TIMER: threading.Timer | None = None


def _xiaoya_load_media_map() -> None:
    if not features.CATVOD:
        return
    try:
        j = json.loads(_XIAOYA_MEDIA_STATE.read_text(encoding="utf-8"))
        rows = []
        for mg, ref in (j.get("map") or {}).items():
            if isinstance(ref, (list, tuple)) and len(ref) in (2, 3):
                item = (str(ref[0]), int(ref[1]))
                rows.append((str(mg), item if len(ref) == 2 else item + (int(ref[2]),)))
        # 旧版本只有 map，没有 bindings；保持兼容。新版本保存成功绑定的
        # native URL/大小/季集，重启后即使 store brief 尚未恢复也可直接取流。
        bindings = []
        for og, episodes in (j.get("bindings") or {}).items():
            if not isinstance(episodes, list) or not episodes:
                continue
            clean = [dict(row) for row in episodes
                     if isinstance(row, dict) and
                     str(row.get("url") or "").startswith("xiaoya-native:")]
            if clean:
                bindings.append((str(og), clean))
        with _XIAOYA_MEDIA_LOCK:
            _XIAOYA_MEDIA_MAP.update(rows)
            for og, episodes in bindings:
                _XIAOYA_MAN_EPS[og] = (time.time(), episodes)
    except Exception:  # noqa: BLE001
        pass


def _xiaoya_flush_media_map() -> None:
    global _XIAOYA_MEDIA_TIMER
    # 同一锁覆盖快照和替换，避免 timer/关闭路径并发写入旧快照。
    with _XIAOYA_MEDIA_LOCK:
        _XIAOYA_MEDIA_TIMER = None
        try:
            _XIAOYA_MEDIA_STATE.parent.mkdir(parents=True, exist_ok=True)
            tmp = _XIAOYA_MEDIA_STATE.with_suffix(".tmp")
            bindings = {}
            for og, cached in _XIAOYA_MAN_EPS.items():
                if not isinstance(cached, (list, tuple)) or len(cached) != 2:
                    continue
                episodes = cached[1]
                if not episodes:
                    continue  # 负缓存不落盘，避免临时故障变成重启后的长期不可播。
                clean = [dict(row) for row in episodes
                         if isinstance(row, dict) and
                         str(row.get("url") or "").startswith("xiaoya-native:")]
                if clean:
                    bindings[str(og)] = clean
            tmp.write_text(json.dumps({"map": dict(_XIAOYA_MEDIA_MAP),
                                       "bindings": bindings}, ensure_ascii=False),
                           encoding="utf-8")
            os.replace(tmp, _XIAOYA_MEDIA_STATE)
        except Exception:  # noqa: BLE001
            pass


def _xiaoya_close_media_map() -> None:
    """服务退出时取消防抖并同步写入，不能丢最后一批媒体 guid。"""
    global _XIAOYA_MEDIA_TIMER
    with _XIAOYA_MEDIA_LOCK:
        timer = _XIAOYA_MEDIA_TIMER
        _XIAOYA_MEDIA_TIMER = None
    if timer is not None:
        timer.cancel()
    _xiaoya_flush_media_map()


def _xiaoya_schedule_media_save() -> None:
    """新增 guid 登记后延迟合并落盘（浏览整季会连续登记，避免逐条写盘）。"""
    global _XIAOYA_MEDIA_TIMER
    if not features.CATVOD:
        return
    with _XIAOYA_MEDIA_LOCK:
        if _XIAOYA_MEDIA_TIMER is not None:
            return
        _XIAOYA_MEDIA_TIMER = threading.Timer(2.0, _xiaoya_flush_media_map)
        _XIAOYA_MEDIA_TIMER.daemon = True
        _XIAOYA_MEDIA_TIMER.start()


_xiaoya_load_media_map()


def _is_xiaoya_line_name(line: str) -> bool:
    return bool(line) and str(line).startswith("builtin-xiaoya::")


if not features.CATVOD:
    def _xiaoya_available() -> bool:
        return False


    def _xiaoya_negative_active(og: str) -> bool:
        return False


    def _xiaoya_wall_wait_sec() -> float:
        return 0.0


    async def _xiaoya_title_available(brief: dict) -> bool:
        return False


    def _xiaoya_manual_target(og: str, index: int = 0, season: int = 1) -> dict:
        return {}


    async def _ensure_xiaoya_manual(og: str, index: int = 0, season: int = 1):
        return None


    def _xiaoya_episode_guid(og: str, index: int = 0, season: int = 1) -> str:
        return episode_guid(og, "", max(0, int(index or 0)))


    def _xiaoya_register_media(og: str, index: int = 0, season: int = 1,
                               ep_guid: str = "") -> tuple[str, str, str]:
        return "", "", ""


    def _xiaoya_file_meta(target: dict):
        return ".mp4", "MP4", 0


def _is_pansou_line_name(line: str) -> bool:
    # lite 恒无网盘线：只有内置 pansou 名才认
    try:
        return bool(line) and str(line).startswith("builtin-pansou::")
    except Exception:
        return False


def _pansou_available() -> bool:
    return False


def _pansou_manual_target(index: int = 0) -> dict:  # lite 不会走到（菜单不追加）
    return {}


def _pansou_manual_state(mg: str) -> str:
    return ""


def _pansou_manual_arm(mg: str, title: str, index: int = 0) -> None:
    return None


def _pansou_manual_kick(mg: str) -> None:
    return None


def _pansou_mark_user_pick(mg: str) -> None:
    return None


def _pansou_is_user_pick(mg: str) -> bool:
    return False


def _pansou_dead_msg_active(mg: str) -> bool:
    # lite 恒无网盘线：无 dead 提示窗口。
    return False


def _pansou_dead_cms_target(mg: str, request) -> dict | None:
    # lite 恒无网盘线：无 dead 回退。
    return None


async def _pansou_login_qr_png(mg: str):
    # lite 恒无网盘模块：返回 None，占位路由回退普通占位分片。
    return None


_PANSOU_MAN_SNAP: dict[str, dict] = {}





# ===== 播放线路健康探测与自动换线 =====
# 问题背景：用户手动切到某条坏线（文件已删/网盘无此集/源站失效）后，插件只是把该线
# 302/下发，从不校验死活，播放器一直报错；坏线也不会被记忆，退出重放仍黏在该线。
# 方案：①坏线短时记忆 ②起播/取流前并行探测同集各候选线路，自动切到首个可用线路。
_LINE_BAD_TTL = 300.0          # 坏线记忆 5 分钟（签名时效内，避免长期误判偶发抖动）
_LINE_BAD: dict[str, float] = {}
_PROBE_TIMEOUT = 8.0
_PROBE_MAX_CANDIDATES = 8     # 最多探测候选线路数（控制起播开销）
_PROBE_RANGE = "bytes=0-2047"


async def _read_probe_head(response: httpx.Response) -> bytes:
    """部分源忽略 Range，返回 200 和整片。验活只需要前 2 KiB。"""
    if response.status_code != 200:
        return await response.aread()
    async for block in response.aiter_bytes(chunk_size=2048):
        return block
    return b""


def _line_bad_key(picked: dict) -> str:
    return f'{picked.get("online_guid", "")}|{picked.get("line", "")}|{int(picked.get("index", 0) or 0)}'


def _mark_line_bad(picked: dict) -> None:
    if not picked or not picked.get("line"):
        return
    _LINE_BAD[_line_bad_key(picked)] = time.time()
    if len(_LINE_BAD) > 1000:
        for k in list(_LINE_BAD)[:500]:
            _LINE_BAD.pop(k, None)


def _line_is_bad(picked: dict) -> bool:
    ts = _LINE_BAD.get(_line_bad_key(picked))
    if ts is None:
        return False
    if time.time() - ts >= _LINE_BAD_TTL:
        _LINE_BAD.pop(_line_bad_key(picked), None)
        return False
    return True


def _autofail_on() -> bool:
    try:
        return bool(config.get().get("line_autofail", True))
    except Exception:
        return True


def _episode_candidates(picked: dict, include_current: bool = True) -> list[dict]:
    """枚举该集在各线路下的可播目标（按 store 默认顺序：默认线在前）。
    直接复用索引，不发起任何网络请求。"""
    og = picked.get("online_guid", "")
    idx = int(picked.get("index", 0) or 0)
    cur_line = picked.get("line")
    brief = store.get_title_by_guid(og) if og else None
    if not brief:
        return []
    default = store.best_line(og)
    ordered = ([default] if default else []) + \
              [ln for ln in brief.get("lines", {}) if ln != default]
    out: list[dict] = []
    seen = set()
    for ln in ordered:
        if not include_current and ln == cur_line:
            continue
        eps = store._direct_eps(brief, ln)
        if idx >= len(eps):
            continue  # 该线路没有这一集（如小雅仅 1 集），直接排除
        t = store.resolve_episode(og, ln, idx)
        if not t or not t.get("url"):
            continue
        t = dict(t, ep_guid=picked.get("ep_guid", ""),
                 kind=picked.get("kind", "title"))
        if t["url"] in seen:
            continue
        seen.add(t["url"])
        out.append(t)
    return out


def _ordered_candidates(picked: dict) -> list[dict]:
    """候选排序：当前线置顶，已知坏线沉底。"""
    cands = _episode_candidates(picked)
    cur = picked.get("line")

    def rank(t: dict) -> tuple:
        sk = sourcehealth.source_key_of(t.get("line"), t)
        # 当前线置顶 → 坏线/死源沉底 → 按源健康画像（成功率/延迟）排序
        return (t["line"] != cur,
                _line_is_bad(t),
                sourcehealth.weight(sk) if sk else (1, 5.0, 1.0))

    cands.sort(key=rank)
    return cands


async def _latency_from_playlist(body: str, cand: dict,
                                 request: Request) -> float | None:
    """从改写后的播放列表取首个分片，经本代理实测其完整下载耗时。"""
    try:
        first = next((ln.strip() for ln in body.splitlines()
                      if ln.strip() and not ln.lstrip().startswith("#")), "")
        if not first:
            return None
        url = _self_url(first) if first.startswith("/") else first
        return await _first_seg_download_latency(
            _self_or(src_client(request), request, url), url, cand.get("headers")
            or {"User-Agent": "Mozilla/5.0"})
    except Exception:
        return None


# 有界流式测速：读到 _PROBE_SPEED_BYTES 或超过窗口即停，把探测流量压在很小的量级，
# 避免海报翻页/点击竞速整段下载抢占 NAS 上行拖慢真实播放。同时记录这段的【吞吐】，
# 因为只比首块延迟会把“首字节快、但持续吞吐只有 ~200KB/s（边看边卡）”的慢 CDN
# 误选为最快；评分对低于流畅码率的吞吐追加惩罚。
_PROBE_SPEED_BYTES = 393216     # 目标读取 384KB（约半秒流畅码率的数据量）
_PROBE_SPEED_WINDOW = 2.0       # 最长只在分片上花 2s（读不够也停）
_PROBE_SPEED_FLOOR = 700 * 1024  # 流畅码率阈值 700KB/s；低于它按缺口折算惩罚


async def _first_seg_speed(
        cli, seg_url: str, headers: dict, timeout: float = None
        ) -> tuple[float, int, float] | None:
    """有界流式测首个分片，返回 (评分秒数, 读到字节, 吞吐B/s)。

    优先发 Range 只取 384KB；对忽略 Range 强制回整段(~1MB)的加密流，流式读到
    目标字节或 2s 即主动关闭（不下整段）。评分 = 实测耗时 + 吞吐不足惩罚：
    既能识破慢 CDN，又不让探测下载压垮上行。失败/空体返回 None。"""
    timeout = timeout or _PROBE_SPEED_WINDOW
    t = time.time()
    ttfb = None
    try:
        h = dict(headers or {})
        h["Range"] = f"bytes=0-{_PROBE_SPEED_BYTES - 1}"
        req = cli.build_request("GET", seg_url, headers=h)
        r = await cli.send(req, follow_redirects=True)
        try:
            if r.status_code >= 400:
                return None
            got = 0
            try:
                async with asyncio.timeout(timeout):
                    async for chunk in r.aiter_bytes():
                        if ttfb is None:
                            ttfb = time.time() - t
                        got += len(chunk)
                        if got >= _PROBE_SPEED_BYTES:
                            break
            except Exception:
                pass
            # 错误页/空体判死
            if got <= 0:
                return None
        finally:
            try:
                await r.aclose()
            except Exception:
                pass
        elapsed = max(time.time() - t, 1e-3)
        ttfb = ttfb or elapsed
        rate = got / elapsed
        # 评分以【首字节】为主（决定秒播）；只有吞吐低于流畅码率时才加一个小幅惩罚
        # （决定会不会边看边卡），封顶 1.2s 避免淹没 TTFB 的主导地位。
        penalty = 0.0
        if rate < _PROBE_SPEED_FLOOR:
            penalty = min(1.2, (_PROBE_SPEED_FLOOR - rate) /
                          max(_PROBE_SPEED_FLOOR, 1) * 1.2)
        return ttfb + penalty, got, rate
    except Exception:
        return None


async def _first_seg_download_latency(
        cli, seg_url: str, headers: dict, timeout: float = None) -> float | None:
    """兼容封装：只返回评分秒数。"""
    m = await _first_seg_speed(cli, seg_url, headers, timeout)
    return m[0] if m else None


# 仅同一轮竞速可移交原始 VOD 文本。分片、直播和未验活清单不进入这里。
_RACE_VOD = ContextVar("race_vod", default=None)


async def _probe_latency_raw(cand: dict, request: Request,
                             build_hls: bool = False,
                             measure_seg: bool = False) -> float | None:
    """探测一条线路该集是否可播，并返回“起播延迟”（秒，越小越快）。

    会就地解析（专有源/跳转/分享，与真实播放同一套逻辑）。失败/文件不存在返回 None。
    build_hls=True 时，HLS 线路顺手构建改写后的播放列表并填缓存（main 取流零额外抓取）；
    竞速阶段传 False，只做轻量验活（抓原始清单，不改写），选出胜者后再构建。
    measure_seg=True（竞速/海报预测）时，即使清单已缓存也实测首分片完整下载耗时，
    避免加密慢流“首字节 0s”式误判。"""
    t0 = time.time()
    try:
        await _resolve_if_needed(cand, request)
        raw_url = cand.get("url", "")
        if not raw_url:
            return None
        # Guard DASH is already wrapped to a local HLS remux URL. Probe that
        # endpoint directly (it waits for ffmpeg's first segment) instead of
        # feeding the local playlist through the normal HLS rewrite path.
        if cand.get("_guard_dash"):
            probe = _GUARD_DASH_PROBE
            if probe is None:
                _log.warning("Guard DASH 预热钩子未注册")
                return None
            try:
                await probe(str(cand.get("_guard_dash_key") or ""))
            except Exception as exc:  # noqa: BLE001
                _log.warning("Guard DASH 转封装不可用: %s", str(exc)[:200])
                return None
            return time.time() - t0
        # 网盘转存后是本服务根相对地址（/v/api/ext/pan/play?fid=…），经回环自调用
        url = _self_url(raw_url)
        headers = cand.get("headers") or {"User-Agent": "Mozilla/5.0"}
        cli = _self_or(src_client(request), request, url)

        # 非 HLS（网盘 /d 直链、mp4 等）：Range GET 探测
        is_m3u8 = bool(cand.get("m3u8")) or bool(
            re.search(r"\.m3u8(\?|$)", url.split("?", 1)[0], re.I))
        # 网盘播放代理按 fid 实时换链：转码档返回清单、原画直出 mp4，URL 无后缀，
        # 直接交给播放列表构建（build_hls）或轻量抓清单判定，避免误走 Range 探测。
        is_pan_proxy = "/v/api/ext/pan/" in url
        if not is_m3u8 and not is_pan_proxy:
            try:
                req = cli.build_request(
                    "GET", url, headers={**headers, "Range": _PROBE_RANGE})
                r = await cli.send(req, stream=True, follow_redirects=True)
                try:
                    status = r.status_code
                    ctype = (r.headers.get("content-type") or "").lower()
                    body = b""
                    try:
                        body = await _read_probe_head(r)
                    except Exception:
                        pass
                finally:
                    try:
                        await r.aclose()
                    except Exception:
                        pass
            except Exception:
                return None
            if status >= 400:
                return None
            # 小雅/AList 对“目录或不存在文件”回 200 + JSON 错误（假活），判死
            if "json" in ctype or body[:1] in (b"{", b"["):
                return None
            return time.time() - t0

        # HLS
        key = _playlist_cache_key(cand)
        cached = _PLAYLIST_CACHE.get(key)
        if cached:
            # 健康探测不吃过期缓存：冠军宽限期内仅完整清单可复用，否则
            # 过期分片 URL 403 会被误判死线并留下孤儿冠军键。
            _c_age = time.time() - cached[0]
            _c_ok = (_c_age < _PLAYLIST_TTL) or (
                key in _CHAMPION_KEYS and _c_age < _PLAYLIST_STALE
                and "#EXT-X-ENDLIST" in (cached[1] or ""))
            if not _c_ok:
                cached = None
        if cached:
            body = cached[1]
            if body is not _NOT_HLS and \
                    not await _verify_rewritten_first_seg(body, request, cand):
                _PLAYLIST_CACHE.pop(key, None)
                _CHAMPION_KEYS.discard(key)
                return None
            if measure_seg and body is not _NOT_HLS:
                seg_lat = await _latency_from_playlist(body, cand, request)
                if seg_lat is not None:
                    return seg_lat
            return time.time() - t0
        if build_hls:
            mg = getattr(request.state, "_play_mg", "") if hasattr(request, "state") else ""
            if mg:
                body = await _get_playlist_cached(mg, cand, request)
                if body is None:
                    return None
                if body is not _NOT_HLS and \
                        not await _verify_rewritten_first_seg(body, request, cand):
                    _PLAYLIST_CACHE.pop(key, None)
                    return None
                return time.time() - t0
        # 轻量验活：抓原始清单（跟随嵌套 master），不做分片改写
        text, _cur = await _fetch_playlist(request, url, headers)
        if text is None or not _is_media_playlist(text):
            return None
        # 分片级验活：部分加固源（海绵/糯米的 yximgs PNG 伪装流等）清单能下、
        # 但所有分片在源站 404（清单活、分片死）。只验清单会误判可播，起播即报错。
        # 取首个分片 Range 2KB 复核：4xx/5xx 或空体即判死，触发自动换线。
        try:
            first_seg = next(
                (ln.strip() for ln in text.splitlines()
                 if ln.strip() and not ln.lstrip().startswith("#")), "")
            if first_seg:
                seg_url = urllib.parse.urljoin(_cur, first_seg)
                if measure_seg:
                    # 竞速/预测：完整下载首分片测真实取流耗时（加密流忽略 Range）
                    seg_lat = await _first_seg_download_latency(cli, seg_url, headers)
                    if seg_lat is None:
                        return None
                    return seg_lat
                sreq = cli.build_request(
                    "GET", seg_url, headers={**headers, "Range": _PROBE_RANGE})
                sr = await cli.send(sreq, stream=True, follow_redirects=True)
                try:
                    if sr.status_code >= 400:
                        _log.info("线路首分片%d判死: %s 《%s》%s",
                                  sr.status_code, cand.get("line"),
                                  cand.get("title"),
                                  urllib.parse.urlsplit(seg_url).netloc)
                        return None
                    head = b""
                    try:
                        head = await _read_probe_head(sr)
                    except Exception:
                        pass
                    # 源站对失效分片常回 200/404 + XML/HTML 错误页（非媒体）
                    if not head or head[:1] in (b"<", b"{", b"["):
                        return None
                finally:
                    try:
                        await sr.aclose()
                    except Exception:
                        pass
        except Exception:
            return None
        elapsed = time.time() - t0
        snapshots = _RACE_VOD.get()
        if (snapshots is not None and first_seg and not is_pan_proxy
                and len(snapshots) < 12 and len(text) <= 512 * 1024
                and "#EXT-X-ENDLIST" in text and cand.get("headers")):
            snapshots[id(cand)] = (url, dict(headers), text, _cur)
        return elapsed
    except Exception:
        return None


def _note_line_latency(cand: dict, lat: float | None) -> None:
    """把一次真实探测的起播延迟登记到本片线路速度记忆（线路墙角标读它）。

    只记录，不参与选线、竞速或清单构建；失败/无延迟不记。"""
    if lat is None or not isinstance(cand, dict):
        return
    og = cand.get("online_guid") or cand.get("og") or ""
    line = cand.get("line") or ""
    if not og or not line:
        return
    try:
        linepredict.record_line_latency(
            str(og), int(cand.get("index", 0) or 0), str(line), float(lat))
    except Exception:
        pass


async def _probe_latency(cand: dict, request: Request,
                         build_hls: bool = False,
                         measure_seg: bool = False) -> float | None:
    """探测某条线路该集是否可播（见 _probe_latency_raw）。

    外层只做一件事：把成功探测的延迟登记进线路速度记忆，供线路墙角标展示，
    不改变探测本身的行为与预取方式。"""
    lat = await _probe_latency_raw(cand, request,
                                   build_hls=build_hls,
                                   measure_seg=measure_seg)
    if lat is not None:
        _note_line_latency(cand, lat)
    return lat


async def _probe_target(cand: dict, request: Request) -> bool:
    """探测某条线路是否可播（HLS 顺带构建播放列表缓存）。布尔版，供故障切换复用。"""
    lat = await _probe_latency(cand, request, build_hls=True)
    sk = sourcehealth.source_key_of(cand.get("line"), cand)
    if sk:
        sourcehealth.record(sk, lat is not None, lat or 0.0)
    return lat is not None


# 首分片验活的短期正缓存：真实分片 URL -> 验活时间。签名 URL 会变，自然按新
# URL 重新验活。避免正常播放每次取清单都探测上游。
_SEG_OK_CACHE: dict[str, float] = {}
_SEG_OK_TTL = 180.0


async def _verify_rewritten_first_seg(body: str, request: Request,
                                      picked: dict | None = None) -> bool:
    """对已改写的清单做首分片验活：解码 /seg?u= 里的真实上游地址，直接 Range 探测。
    识别“清单活、分片 404/错误页”的死链（如某源 yximgs CDN 删流）。不在进程内
    回环请求自身（会受 worker 并发影响而误判）。探测异常不轻易判死，避免误伤。"""
    # 本次请求的竞速阶段已对该线做过 Range 分片头验活：直接放行，不重复探测，
    # 复刻 0.2.17“验活只做一次”，省掉建清单后的又一次串行往返。
    try:
        _verified = getattr(request.state, "_race_verified", None)
        if _verified and picked and picked.get("line") in _verified:
            return True
    except Exception:
        pass
    try:
        first = next((ln.strip() for ln in body.splitlines()
                      if ln.strip() and not ln.lstrip().startswith("#")), "")
        if not first or first.startswith("hls?"):
            return True  # 紧凑分片/无分片信息：交由实际分片端点处理，不预判
        qs = urllib.parse.urlparse(first if first.startswith("http")
                                   else _self_url(first)).query
        u = urllib.parse.parse_qs(qs).get("u", [""])[0]
        if not u:
            return True
        real = b64d(u)
        now = time.time()
        if _SEG_OK_CACHE.get(real) and now - _SEG_OK_CACHE[real] < _SEG_OK_TTL:
            return True
        headers = dict((picked or {}).get("headers") or
                       {"User-Agent": "Mozilla/5.0"})
        headers["Range"] = _PROBE_RANGE
        cli = ext_client(request)
        req = cli.build_request("GET", real, headers=headers)
        r = await cli.send(req, stream=True, follow_redirects=True)
        try:
            if r.status_code >= 400:
                return False
            b = b""
            try:
                b = await _read_probe_head(r)
            except Exception:
                return True  # 读体失败不判死
            if not b or b[:1] in (b"<", b"{", b"["):
                return False
        finally:
            try:
                await r.aclose()
            except Exception:
                pass
        _SEG_OK_CACHE[real] = now
        if len(_SEG_OK_CACHE) > 1500:
            for old in list(_SEG_OK_CACHE)[:700]:
                _SEG_OK_CACHE.pop(old, None)
        return True
    except Exception:
        return True  # 探测本身异常：保守放行，避免误伤好线


async def _find_playable(picked: dict, request: Request,
                         skip_current: bool = False) -> dict | None:
    """并行探测候选线路，返回（按优先级排序后的）首个可用目标（故障切换用）。"""
    cands = _ordered_candidates(picked)
    if skip_current:
        cands = [c for c in cands if c["line"] != picked.get("line")]
    if not cands:
        return None
    fresh = [c for c in cands if not _line_is_bad(c)] or cands
    fresh = fresh[:_PROBE_MAX_CANDIDATES]
    for i in range(0, len(fresh), 3):
        batch = fresh[i:i + 3]
        results = await asyncio.gather(
            *[_probe_target(c, request) for c in batch])
        for cand, ok in zip(batch, results):
            if ok:
                return cand
    return None


# 内置线路全死后，按片名全网回源找到的可播记录：原 media_guid -> 真实可播 og。
# 让播放器后续仍用原 mg 请求时能命中新记录（跨同名记录播放）。
_MEDIA_REDIRECT: dict[str, str] = {}
_RESURRECT_FAIL: dict[str, float] = {}
_RESURRECT_FAIL_TTL = 10 * 60
_RESURRECT_FUT: dict[str, asyncio.Future] = {}  # 规范化片名 -> 后台回源任务（单飞）


async def _http_head_ok(url: str, headers: dict) -> bool:
    """不依赖 request 的首片段验活：Range 取 2KB，4xx/错误页/空体判死。"""
    try:
        cli = _self_or(app.state.ext, None, url)
        req = cli.build_request(
            "GET", url, headers={**headers, "Range": _PROBE_RANGE})
        r = await cli.send(req, follow_redirects=True)
        try:
            if r.status_code >= 400:
                return False
            b = b""
            try:
                b = await r.aread()
            except Exception:
                pass
            return bool(b) and b[:1] not in (b"<", b"{", b"[")
        finally:
            try:
                await r.aclose()
            except Exception:
                pass
    except Exception:
        return False


async def _resurrect_start(picked: dict, mg: str) -> str:
    """启动（或复用）按片名的后台回源任务。返回 'running' / 'ok' / 'fail'。"""
    title = (picked.get("title") or "").strip()
    nkey = re.sub(r"[\s\W_]+", "", title.lower())
    if not nkey:
        return "fail"
    if mg and mg in _MEDIA_REDIRECT:
        return "ok"
    if time.time() - _RESURRECT_FAIL.get(nkey, 0) < _RESURRECT_FAIL_TTL:
        return "fail"
    fut = _RESURRECT_FUT.get(nkey)
    if fut is None:
        fut = asyncio.ensure_future(_resurrect_worker(picked, mg, nkey))
        _RESURRECT_FUT[nkey] = fut

        def _drop(_f, k=nkey):
            _RESURRECT_FUT.pop(k, None)
        fut.add_done_callback(_drop)
    if fut.done() and not fut.cancelled():
        return "ok" if fut.result() else "fail"
    return "running"


async def _resurrect_worker(picked: dict, mg: str, nkey: str) -> bool:
    """后台按片名找真正能播的同名记录。两阶段：秒回直链源 → 加固源。"""
    title = (picked.get("title") or "").strip()
    want_idx = int(picked.get("index", 0) or 0)

    def match(b):
        return re.sub(r"[\s\W_]+", "", (b.get("title") or "").lower()) == nkey

    async def evaluate(briefs, direct_only):
        for b in briefs:
            if not match(b):
                continue
            og = b.get("guid")
            if not og:
                continue
            for ln, eps in (b.get("lines") or {}).items():
                if not eps:
                    continue
                ep = store.resolve_episode(og, ln, want_idx)
                if not ep or not ep.get("url"):
                    continue
                cand = dict(ep)
                if direct_only and not re.search(
                        r"\.(m3u8|mp4)(\?|$)", cand["url"], re.I):
                    continue
                # 解析到真实地址（加固源 detail+play），再验首片段
                try:
                    tgt = dict(cand, online_guid=og, kind="title")
                    await _resolve_if_needed(tgt, None)
                    if not tgt.get("url") or tgt.get("guard"):
                        continue
                    hdrs = tgt.get("headers") or {"User-Agent": "Mozilla/5.0"}
                    real = _self_url(tgt["url"])
                    is_hls = bool(tgt.get("m3u8")) or bool(
                        re.search(r"\.m3u8(\?|$)", real.split("?", 1)[0], re.I))
                    seg_url = real
                    if is_hls:
                        cur, seg_url = real, ""
                        for _d in range(3):  # 跟随嵌套 master 取首个分片
                            rr = await _self_or(app.state.ext, None, cur).get(
                                cur, headers=hdrs, timeout=15,
                                follow_redirects=True)
                            txt = rr.text
                            sl = [x.strip() for x in txt.splitlines()
                                  if x.strip() and not x.lstrip().startswith("#")]
                            if not sl:
                                break
                            if _is_media_playlist(txt):
                                seg_url = urllib.parse.urljoin(cur, sl[0])
                                break
                            cur = urllib.parse.urljoin(cur, sl[0])
                        if not seg_url:
                            continue
                    if not await _http_head_ok(seg_url, hdrs):
                        continue
                except Exception:
                    continue
                # 命中：记录可播 og，并补一条可解析线路到该 og（_pick_episode 用）
                if mg:
                    _MEDIA_REDIRECT[mg] = og
                _log.info("内置线路全死，全网回源《%s》-> %s", title, ln)
                return True
        return False

    try:
        briefs = await asyncio.wait_for(
            _aggregate_briefs(title, maxn=10, fast_only=True), timeout=20)
        if await evaluate(briefs, True):
            return True
    except Exception:
        pass
    try:
        briefs = await asyncio.wait_for(
            _aggregate_briefs(title, maxn=10), timeout=30)
        if await evaluate(briefs, False):
            return True
    except Exception:
        pass
    _RESURRECT_FAIL[nkey] = time.time()
    return False



# ===== 完全自动选最快线 =====
_LINE_FAST_TTL = 3600.0         # 本片最快线记忆 1 小时：重播/续播直接复用、免竞速；
                                # 期间该线若取流失败会被标记坏线，remembered 自动失效并换线
_LINE_FAST: dict[str, tuple[float, str]] = {}   # 集 key -> (ts, line)
# 固化 0.2.42 最优基准：竞速并发 4（与已验证最快版本一致）
_RACE_CONCURRENCY = 4


def _episode_key(picked: dict) -> str:
    return f'{picked.get("online_guid", "")}|{int(picked.get("index", 0) or 0)}'


def _remember_fast(picked: dict, line: str, latency: float | None = None) -> None:
    if not line:
        return
    _LINE_FAST[_episode_key(picked)] = (time.time(), line)
    if len(_LINE_FAST) > 1000:
        for k in list(_LINE_FAST)[:500]:
            _LINE_FAST.pop(k, None)
    # 同步给本片预测缓存（海报预热 / 菜单置顶 / 角标共用）
    try:
        linepredict.remember(
            _episode_key(picked), line,
            float(latency) if latency is not None else 0.0)
    except Exception:
        pass


def remembered_fast_line(picked: dict) -> str | None:
    """该集上一次竞速/预热选出的最快线（未过期、且当前未被标记为坏线）。

    优先读 per-title 竞速记忆；没有时回落到海报预热的预测缓存 linepredict。"""
    key = _episode_key(picked)
    rec = _LINE_FAST.get(key)
    if rec:
        ts, line = rec
        if time.time() - ts >= _LINE_FAST_TTL:
            _LINE_FAST.pop(key, None)
        else:
            if _line_is_bad({**picked, "line": line}):
                _LINE_FAST.pop(key, None)
            else:
                return line
    # 海报预热已预测出本片最快线：直接采用（其自身有 30 分钟 TTL）
    pf = linepredict.fastest(key)
    if pf and not _line_is_bad({**picked, "line": pf}):
        _LINE_FAST[key] = (time.time(), pf)
        return pf
    return None


def _fastest_on() -> bool:
    try:
        return bool(config.get().get("line_fastest", False))
    except Exception:
        return False


def _predict_order_lines(cands: list[dict], picked: dict) -> list[dict]:
    """把【本片预热预测】出的最快线提到最前（稳定排序，其余保持原序）。

    不再使用全局源测速排名：源级速度代表不了本片分片 CDN。只有对这部片真实探测
    过的最快线（linepredict）才有置顶资格；未预热的影片不做任何猜测性重排。"""
    fast = linepredict.fastest(_episode_key(picked))
    if not fast:
        return cands
    return sorted(cands, key=lambda c: c.get("line") != fast)


def _race_candidates(picked: dict) -> list[dict]:
    """竞速候选：预测/默认线最前；其余名额优先【直链 m3u8】且【跨资源站取样】，
    坏线排除（除非全坏）。

    关键：不能只取清单前 n 条——实测同一片前 4~6 条可能恰好是此刻 ~2.4s 的慢/死线
    （优酷/暴风/非凡），而 10~500ms 的快线（量子/极速/新狼）排在第 7 条之后，旧逻辑
    根本不让它们进竞速，预算耗尽后回占位。跨源取样 + 直链优先保证快线一定有机会起跑。"""
    allc = _episode_candidates(picked)
    # 码率上限：只剔除备注明确超过上限的线（未知码率保留，避免误伤）。
    allc = _bitrate_cap_filter(allc)
    default = store.best_line(picked.get("online_guid", ""))
    fast = remembered_fast_line(picked)
    allc = [c for c in allc if not _line_is_bad(c)] or allc
    try:
        n = int(config.get().get("line_fastest_max", 8))
    except Exception:
        n = 8
    n = max(2, n)
    ordered = _predict_order_lines(allc, picked)

    def _is_direct(c: dict) -> bool:
        return bool(c.get("direct") or c.get("m3u8")) or bool(
            re.search(r"\.m3u8(\?|$)", str(c.get("url") or ""), re.I))

    def _prov(c: dict) -> str:
        return str(c.get("line", "")).split("::", 1)[0]

    def _src_dead(c: dict) -> bool:
        # 源级取流熔断：某资源站取流域名整片不可达时（搜索域可能仍正常），
        # 其所有线路在竞速里沉底，避免每部片都先撞长超时再换线（复刻 0.2.17 稳定性）。
        try:
            sk = sourcehealth.source_key_of(c.get("line"), c)
            return bool(sk) and sourcehealth.is_dead(sk)
        except Exception:
            return False

    def rank(c: dict) -> tuple:
        return (_src_dead(c),
                c["line"] != fast if fast else True,
                c["line"] != default if default else True)

    # 预测线 + 默认线强制保留在最前（但若其源已熔断则不强制置顶，交给死源沉底）
    pinned = sorted(
        [c for c in ordered if ((fast and c["line"] == fast)
          or (default and c["line"] == default)) and not _src_dead(c)],
        key=rank)
    pinned_keys = {id(c) for c in pinned}
    rest = [c for c in ordered if id(c) not in pinned_keys]
    # 剩余名额：健康源在前、直链优先、每源只取一条，尽量覆盖更多源；名额富余再补其余。
    # 关键：熔断源只沉底、绝不排除——健康候选不足 n 时用它们补足，保证竞速总有候选，
    # 避免“源被熔断→候选只剩 1 条且恰好是死链→起播直接失败”。
    picked_list = list(pinned)
    seen = {_prov(c) for c in picked_list}
    rest.sort(key=lambda c: (_src_dead(c), not _is_direct(c)))
    for prefer_direct in (True, False):
        for c in rest:
            if len(picked_list) >= n:
                break
            if id(c) in {id(x) for x in picked_list}:
                continue
            if prefer_direct and not _is_direct(c):
                continue
            prov = _prov(c)
            if prov in seen and prefer_direct:
                continue
            seen.add(prov)
            picked_list.append(c)
    return picked_list[:n]


async def _race_fastest(picked: dict, request: Request) -> dict | None:
    snapshots = {}
    token = _RACE_VOD.set(snapshots)
    try:
        return await _race_and_build(picked, request)
    finally:
        snapshots.clear()
        _RACE_VOD.reset(token)


async def _race_and_build(picked: dict, request: Request) -> dict | None:
    """并行竞速探测候选线路，选首字节延迟最低者（默认高质量线给小幅领先优势）。

    返回胜出的已解析目标（HLS 胜者会再构建播放列表缓存）；全部失败返回 None。"""
    cands = _race_candidates(picked)
    if not cands:
        return None
    default = store.best_line(picked.get("online_guid", ""))
    try:
        # 复刻 v0.2.17：单条探活预算 4s，gather 等全部候选跑完再选最快，不做“总预算
        # 提前截断”。0.2.17 实测秒播且稳——慢/死线各占自己的 4s，快线几十毫秒即返回，
        # 竞速结束后胜者【当场把播放清单建好】，main 紧接着命中缓存一次出真片。
        timeout = float(config.get().get("line_fastest_timeout", 4.0))
        prefer = float(config.get().get("line_fastest_prefer", 0.25))
    except Exception:
        timeout, prefer = 4.0, 0.25
    sem = asyncio.Semaphore(_RACE_CONCURRENCY)

    async def run(cand: dict):
        async with sem:
            # 复刻 v0.2.17：起播竞速只做轻量验活（抓清单 + 2KB 分片头），
            # 不下载 384KB 测吞吐——多候选在慢网下整段探测会把竞速拖到数秒，
            # 这正是新版起播比 0.2.17 慢的根因。吞吐惩罚仅用于海报预热阶段。
            lat = await asyncio.wait_for(
                _probe_latency(cand, request, build_hls=False, measure_seg=False),
                timeout=timeout)
        return cand, lat

    # gather 等全部候选（各自有 4s 上限），用 return_exceptions 吞掉慢/死线异常，
    # 不再到点 cancel——这正是 v0.2.17 “一次竞速选全、胜者当场建清单”的秒播关键。
    results = await asyncio.gather(*[run(c) for c in cands],
                                   return_exceptions=True)
    ok = [r for r in results
          if isinstance(r, tuple) and r[1] is not None]
    for c, _ in ok:
        _LINE_BAD.pop(_line_bad_key(c), None)  # 探活成功，清掉可能的旧坏线标记
    if not ok:
        for c in cands:
            _mark_line_bad(c)
        return None

    def eff(item):
        c, lat = item
        return lat - (prefer if default and c["line"] == default else 0.0)

    winner, wlat = min(ok, key=eff)
    _remember_fast(picked, winner["line"], wlat)
    # 竞速阶段已对所有成功候选做过 Range 2KB 分片头验活（轻量探测），登记到请求级
    # 标记，后续 _verify_rewritten_first_seg 对这些线直接放行，避免重复一次串行 Range
    # 往返（复刻 0.2.17：验活只做一次，不在建清单后再探一遍）。
    try:
        verified = getattr(request.state, "_race_verified", None)
        if verified is None:
            verified = set()
            request.state._race_verified = verified
        for c, _lat in ok:
            if c.get("line"):
                verified.add(c["line"])
    except Exception:
        pass
    # 胜者若是 HLS，构建改写后的播放列表供 main 直接取用；标记为冠军清单，
    # 与海报预建一样享 15min stale 保鲜（下次点同片即使过 120s 也秒回旧清单）。
    if re.search(r"\.m3u8(\?|$)", winner.get("url", "").split("?", 1)[0], re.I):
        mg = getattr(request.state, "_play_mg", "") if hasattr(request, "state") else ""
        if mg:
            await _get_playlist_cached(mg, winner, request, champion=True)
    _log.info("线路竞速: 《%s》%s 选中 %s (%.2fs, %d 候选)",
              picked.get("title"), picked.get("ep_title") or "",
              winner.get("line"), wlat, len(ok))
    return winner


# ===== 海报阶段本片线路轻量预热（linepredict）=====
# 注意：海报探测必须用【独立】信号量，绝不能与播放清单预热(_prewarm_sem)共用——
# 海报预热每部片会长时间(≤3.6s)占许可，翻页时几十部在途会把播放预热饿死，
# 导致 iOS 起播前串行抓到的各线路清单全是冷的、各撞 ~2.4s 预算回占位（不秒播）。
_POSTER_PROBE_SEM: asyncio.Semaphore | None = None


def _poster_probe_sem() -> asyncio.Semaphore:
    global _POSTER_PROBE_SEM
    if _POSTER_PROBE_SEM is None:
        _POSTER_PROBE_SEM = asyncio.Semaphore(3)   # 同时最多 3 部片在探测，避免压源站
    return _POSTER_PROBE_SEM


class _ProbeReq:
    """无用户请求时的轻量垫片：probe/fetch 只用 request.app.state 上的客户端。"""
    class _State:
        pass

    def __init__(self, mg: str = ""):
        self.app = type("A", (), {"state": app.state})()
        self.state = type("S", (), {"_play_mg": mg})()


def schedule_prewarm_title(og: str, index: int = 0) -> None:
    """v0.2.42 按需模式：不为海报/搜索列表后台预热线路。"""
    return None


_FOLDER_WARM_RETRIES: set[str] = set()

# —— 分页预绑定（深翻预热） ——
# 前端没有滚动事件，分页请求本身就是滚动信号：返回第 N 页时把该页前几张卡
# 的线路墙放进后台队列，用户停留 1~2s 点进即可命中墙快照（实测 0.01~0.18s）。
_WALL_WARM_NEG: dict[str, float] = {}
_WALL_WARM_NEG_TTL = 900.0
_WALL_WARM_SEEN: dict[str, float] = {}
_WALL_WARM_SEEN_MAX = 300
_WALL_WARM_PER_PAGE = 4
_WALL_WARM_QUEUE: list[str] = []
_WALL_WARM_MAXQ = 24
_WALL_WARM_TASK = None
_WALL_WARM_WAIT = 6.0


def _wall_warm_enqueue(briefs, limit: int = _WALL_WARM_PER_PAGE) -> int:
    """把本页前 limit 条的线路墙放进后台队列（翻页即预热）。

    队列串行消费（_start_folder_bind 自带单飞），上限 24，0 线进 15 分钟
    负缓存，避免反复探死片把源拖慢。
    """
    global _WALL_WARM_TASK
    now = time.monotonic()
    n = 0
    for b in briefs or ():
        if n >= max(0, int(limit)):
            break
        g = str((b or {}).get("guid") or "")
        if not g or g.startswith("fnmedia-line-folder:"):
            continue
        if g in _WALL_WARM_QUEUE or len(_WALL_WARM_QUEUE) >= _WALL_WARM_MAXQ:
            continue
        ts = _WALL_WARM_SEEN.get(g)
        if ts and (now - ts) < 3600.0:
            continue
        neg = _WALL_WARM_NEG.get(g)
        if neg and (now - neg) < _WALL_WARM_NEG_TTL:
            continue
        _WALL_WARM_SEEN[g] = now
        if len(_WALL_WARM_SEEN) > _WALL_WARM_SEEN_MAX:
            try:
                _WALL_WARM_SEEN.pop(next(iter(_WALL_WARM_SEEN)))
            except StopIteration:
                pass
        _WALL_WARM_QUEUE.append(g)
        n += 1
    if _WALL_WARM_QUEUE and (_WALL_WARM_TASK is None
                             or _WALL_WARM_TASK.done()):
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None:
            _WALL_WARM_TASK = loop.create_task(_wall_warm_worker())
    return n


async def _wall_warm_worker() -> None:
    """单条串行预热：不新增并发，不抢首屏与播放的聚合线程。"""
    global _WALL_WARM_TASK
    try:
        while _WALL_WARM_QUEUE:
            g = _WALL_WARM_QUEUE.pop(0)
            try:
                cur = store.get_title_by_guid(g)
                if len(((cur or {}).get("lines") or {})) > 0:
                    continue
                fut = _start_folder_bind(g)
                if fut is not None:
                    try:
                        await asyncio.wait_for(asyncio.shield(fut),
                                               timeout=_WALL_WARM_WAIT)
                    except Exception:  # noqa: BLE001
                        pass
                await asyncio.sleep(0.2)
                cur = store.get_title_by_guid(g)
                if len(((cur or {}).get("lines") or {})) == 0:
                    _WALL_WARM_NEG[g] = time.monotonic()
                    _log.info("wall warm empty guid=%s", g)
            except Exception:  # noqa: BLE001
                pass
    finally:
        _WALL_WARM_TASK = None


async def _warm_folder_bind_retry(guid: str, fut) -> None:
    """预绑定首轮常在 1.6s 到点只提交 provisional（实测 2 条），等这轮落地后
    再 force 补一轮完整聚合；否则非 force 的 _start_folder_bind 会直接返回
    已有 title，补轮等于空转，用户停留 6s 点进仍要等 4s（实测 4475ms）。

    只对后台预绑定做一次、单飞表 + _FOLDER_WARM_RETRIES 去重；用户点进时由
    路由 join 同一个任务，不会重复扇出。
    """
    try:
        await asyncio.shield(fut)
    except Exception:  # noqa: BLE001
        pass
    try:
        await asyncio.sleep(0.3)
        cur = store.get_title_by_guid(guid)
        lines_now = len(((cur or {}).get("lines") or {}))
        phase_now = ""
        try:
            phase_now = str((store.folder_phase_revision(guid) or ("", 0))[0] or "")
        except Exception:  # noqa: BLE001
            phase_now = ""
        # 首轮已经 complete（哪怕只有 3 条）说明全源已收口，再 force 只会重扫
        # 同一批源、拿回同样 3 条，还会让用户点进时白等这 4s（实测 2607ms 3 行）。
        if lines_now >= int(_FOLDER_WALL_FULL_LINES) or phase_now == "complete":
            return
        again = _start_folder_bind(guid, force=True)
        if again is not None:
            await asyncio.shield(again)
    except Exception:  # noqa: BLE001
        pass
    finally:
        _FOLDER_WARM_RETRIES.discard(guid)


async def _prefetch_catalog_page2(cat: str) -> None:
    """首屏响应后延迟预取下一页，避开与首屏线路预绑定同时抢源。"""
    try:
        await asyncio.sleep(1.0)
        await catalog.get_page(cat, 2)
    except Exception:  # noqa: BLE001
        pass


def _warm_visible_folder_binds(briefs: list, limit: int = 2) -> None:
    """分类页首屏：只对前几张线路卡做有界预绑定，给点击留搜索提前量。

    预绑定仍走单飞表，用户在预热完成前点进只会 join 同一任务，不会重复扇出；
    已绑定/空墙 DONE 的卡会被 `_start_folder_bind` 立即短路。
    """
    n = 0
    for b in briefs or ():
        if n >= max(0, int(limit)):
            break
        # 这里必须用目录 brief 的原始 og guid，不能要求已带 folder 前缀：
        # 分类窗口里的 brief 是资源站原始 guid，folder 前缀是 _vod_directory_card
        # 渲染时才加的；按前缀过滤会让预绑定永远 0 次（实测）。
        g = str((b or {}).get("guid") or "")
        if not g or g.startswith("fnmedia-line-folder:"):
            continue
        n += 1
        try:
            fut = _start_folder_bind(g)
            # 冷片首轮 3s 预算经常只拿到 0 条；后台再补一轮，用户停留几秒后
            # 点进就是热墙。同一 guid 只允许一个补轮，避免刷新页面反复扇出。
            if (fut is not None and not fut.done()
                    and g not in _FOLDER_WARM_RETRIES):
                _FOLDER_WARM_RETRIES.add(g)
                _bg_task(_warm_folder_bind_retry(g, fut))
        except Exception:  # noqa: BLE001
            _FOLDER_WARM_RETRIES.discard(g)


def _warm_catalog_store(briefs: list) -> list:
    """线程池内执行：只做 SQLite 查重/落库，绝不碰事件循环。

    首屏 18 条目录片逐条 get_title_by_guid + remember_merged，在库大/写锁
    争用时同步执行会把事件循环卡住数秒（实测首次进入分类 3.8~15.3s，
    之后命中 store 才变 20ms）。"""
    if not briefs or not bool(config.get().get("linepredict_enabled", True)):
        return []
    # 批量大小由调用方控制（首屏渲染/后台全量预热各自分批），这里不再硬截断
    items = []
    known = []
    for b in briefs:
        g = b.get("guid")
        if not g or store.get_title_by_guid(g):
            if g:
                known.append(b)
            continue
        items.append(b)
    if items:
        try:
            store.remember_merged(items)
        except Exception:
            pass
    return items or known


def _warm_catalog_after(items: list) -> None:
    """回到事件循环后再做轻量预热/补线调度。"""
    for b in items:
        g = b.get("guid")
        if not g:
            continue
        try:
            # 浏览期批量补线默认关闭（避免首屏 18 部片排队跨源搜索拖慢二级菜单）；
            # 起播路径仍会单独补当前影片，线路菜单完整性不受影响。
            if bool(config.get().get("browse_fill_lines_enabled", False)):
                start_fill_lines(g)        # 后台补齐全网同名 CMS 线路
        except Exception:
            pass
        schedule_prewarm_title(g, 0)   # 用目录片既有线路先预热，补全后再自然更新


def warm_catalog_briefs(briefs: list) -> None:
    """海量(catalog)库首屏：把目录片并入 store，再预热线路（同步兼容入口）。

    渲染路径请用 warm_catalog_briefs_bg，避免 SQLite 落库阻塞事件循环。"""
    try:
        _warm_catalog_after(_warm_catalog_store(briefs))
    except Exception:
        pass


async def warm_catalog_briefs_bg(briefs: list) -> None:
    """后台预热：SQLite 查重/落库放进线程池，响应先返回。"""
    try:
        items = await asyncio.to_thread(_warm_catalog_store, briefs)
        _warm_catalog_after(items)
    except Exception:
        pass


async def startup_prewarm_hot() -> None:
    """重启后的轻量启动任务（按需模式，不做全量预热）。

    历史教训：全量后台预热（逐片 resolve / 无界翻页拉取）会长期抢占事件循环与
    HTTP 连接池，把海报回源从亚秒拖到几十秒、并引发媒体库加载慢/网络错误。
    现仅在启动后刷新【海量库内存路由】（轻量、必要，决定海量库能否出卡片）；
    所有影片级的探活/建清单一律改为按需：用户浏览到哪、schedule_prewarm_title
    预热到哪，点击时现场竞速，不产生常驻后台重任务。
    """
    try:
        await asyncio.sleep(8)
        if not bool(config.get().get("linepredict_enabled", True)):
            return
        try:
            if catalog.routes_stale():
                await asyncio.wait_for(
                    catalog.refresh_routes(config.enabled_sources()), timeout=90)
                _log.info("startup catalog routes refreshed (on-demand mode)")
            # 预热海量库各分类首页到 dense 缓存：TV/盒子/安卓启动会并发拉取多个媒体库，
            # 未预热时每个 catalog 首页（客户端首屏 page_size=72，约 4 个 CMS 分页）都要
            # 现场跨源深翻（实测 0.9~3.9s），与二级目录冷片搜索争抢事件循环/连接池，把
            # folder 搜索从亚秒拖到 1.5s+ 触发安卓占位。预热 80 条覆盖首屏，库根命中内存。
            async def _warm_one(cat):
                try:
                    if catalog.available(cat):
                        await catalog.get_window(cat, 0, 80)
                except Exception:
                    pass

            try:
                await asyncio.wait_for(
                    asyncio.gather(*[_warm_one(c)
                                     for c, _t, _ in catalogmod.CATALOG_CATEGORIES]),
                    timeout=30)
                _log.info("startup catalog home prewarmed")
            except Exception:
                _log.info("startup catalog home prewarm partial", exc_info=True)
            # 预热 standalone 独立源库首屏窗口：这些库根首次打开要跨四类深翻
            # （1~5s），与二级目录冷片搜索争抢连接池。预热后命中短时缓存，秒回。
            async def _warm_standalone(sid):
                try:
                    # 路由缺失时先单源轻量补建（catalog_routes.json 丢失/换机
                    # 后重启的常见形态），否则独立库会一直空且不报错。
                    await catalog.warm_standalone(sid)
                    if catalog.standalone_available(sid):
                        await catalog.standalone_window(sid, 0, 72, with_details=False)
                except Exception:
                    pass
            try:
                await asyncio.wait_for(
                    asyncio.gather(*[_warm_standalone(s["id"])
                                     for s in standalone_sources_active()]),
                    timeout=30)
                _log.info("startup standalone home prewarmed")
            except Exception:
                _log.info("startup standalone prewarm partial", exc_info=True)
            # 细分类首屏补齐：只补 dense 里还没有首屏的分类（已有快照直接跳过），
            # 每个分类最多 22 条。用户点一级分类目录时不再现场跨源深翻 3~5s。
            # 有界任务：sem=6、总预算 120s，不做影片级/全量预热。
            if catalog_enabled():
                try:
                    await asyncio.wait_for(
                        catalog._prewarm_fine(include_standalone=False,
                                              depth=22),
                        timeout=120)
                    _log.info("startup catalog fine prewarmed")
                except Exception:
                    _log.info("startup catalog fine prewarm partial",
                              exc_info=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.info("startup catalog routes warm skipped", exc_info=True)
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.info("startup prewarm skipped", exc_info=True)


async def _prewarm_title_task(og: str, index: int, ekey: str) -> None:
    try:
        try:
            n = max(1, int(config.get().get("linepredict_max_lines", 2) or 2))
        except Exception:
            n = 2
        # 构造一个 picked 壳以复用 target_lines / 候选逻辑
        picked = {"online_guid": og, "index": int(index or 0),
                  "title": (store.get_title_by_guid(og) or {}).get("title", "")}
        targets = store.target_lines(picked)
        # 只预热普通廉价 CMS 直链：排除网盘手动线/加固/爬虫/drpy/小雅/需按需解析的线
        def _cheap(t: dict) -> bool:
            if t.get("_pansou_manual") or t.get("line") == PANSOU_LINE:
                return False
            if t.get("xsrc") or t.get("guard") or t.get("drpy") or t.get("catvod") \
                    or t.get("spider_src") or t.get("xinmo") \
                    or t.get("resolve") or t.get("redirect"):
                return False
            return bool(t.get("m3u8")) or bool(
                re.search(r"\.m3u8(\?|$)", str(t.get("url") or ""), re.I))
        cheap = [t for t in targets if _cheap(t)]
        # 跨源取候选：每个资源站只取它的第一条廉价线，避免同一源的两条线占满探测名额、
        # 漏掉排序靠后但对本片更快的源（实测极速线排第 10，取前 3 条会完全漏探）。
        # 预算内尽量多覆盖不同源（上限 max_lines+2），仍只打廉价 m3u8、总量很小。
        seen_prov: set[str] = set()
        cands = []
        for t in cheap:
            prov = str(t.get("line", "")).split("::", 1)[0]
            if prov in seen_prov:
                continue
            seen_prov.add(prov)
            cands.append(t)
            if len(cands) >= max(n, 5):
                break
        if not cands:
            return
        # 探速阶段不需要落播放清单缓存；选出冠军后再用带 mg 的垫片把冠军清单建好
        req = _ProbeReq("")
        best = None
        async with _poster_probe_sem():
            async def one(c):
                try:
                    # 后台预热不挡首屏，给比播放竞速更宽的预算以提高命中率
                    lat = await asyncio.wait_for(
                        _probe_latency(c, req, build_hls=False,
                                       measure_seg=True), timeout=2.4)
                    return c, lat
                except Exception:
                    return c, None
            res = await asyncio.gather(*[one(c) for c in cands])
        # 回写源级健康画像：预热阶段的探测成败累积进 sourcehealth，取流整站不可达
        # （搜索域正常但播放 CDN 挂）时能在起播前就熔断、零成本跳过，复刻 0.2.17
        # “快源优先、不被死源拖尾”的稳定性。
        for c, lat in res:
            try:
                sk = sourcehealth.source_key_of(c.get("line"), c)
                if sk:
                    sourcehealth.record(sk, lat is not None, lat or 0.0)
            except Exception:
                pass
        for c, lat in res:
            if lat is not None and (best is None or lat < best[1]):
                best = (c, lat)
        # 只把“够快”的候选记为冠军：否则唯一可探源很慢（实测有 25s）时也会被钉死
        # 成首选，点击即卡/失败。慢于阈值不记预测，让起播时现场竞速在多条线里挑快的。
        if best is not None and best[1] < linepredict.SLOW_SEC:
            linepredict.remember(ekey, best[0]["line"], best[1])
            # 预建冠军线播放清单：点击时 main 直接命中缓存，零上游抓取 = 真秒播。
            # 失败静默（点击竞速仍会兜底）。用独立短预算，避免占住海报探测信号量。
            try:
                build_req = _ProbeReq(og)
                bc = dict(best[0])
                bc["online_guid"] = og
                bc["index"] = int(index or 0)
                await asyncio.wait_for(
                    _get_playlist_cached(og, bc, build_req, champion=True),
                    timeout=5.0)
            except Exception:
                pass
            _log.debug("海报预热: 《%s》选中 %s (%.2fs, %d 候选)",
                       picked.get("title"), best[0].get("line"), best[1], len(cands))
        else:
            _log.debug("海报预热: 《%s》未得到可用线 (%d 候选)",
                       picked.get("title"), len(cands))
    except Exception as e:
        _log.debug("海报预热异常 %s: %r", og, e)
    finally:
        linepredict.clear_inflight(ekey)


async def _try_guard_fallback(picked: dict):
    """块外安全包装：完整版把加固源作为在线播放兜底线路；lite 包剥离了该实现，
    globals 里不存在时返回 None（绝不 NameError）。"""
    fn = globals().get("_guard_playback_fallback")
    if fn is None:
        return None
    try:
        return await fn(picked)
    except Exception:  # noqa: BLE001
        return None


async def _ensure_playable(picked: dict, request: Request,
                           auto: bool = False) -> dict:
    """取流前确保目标可播。

    - auto=True（播放器自动起播，非用户手动切线）且开启最快线：并行竞速选最快线。
    - 否则（用户手动选了某条线）：先探当前线，失败才记忆坏线并故障切换到首个可用线。
    - 以上常规(CMS)线路都拿不到时，若开启「加固源兜底」，用片名在加固源元搜索救活。
    返回应播放的 picked（可能已换成另一线路）。"""
    if not picked or not picked.get("online_guid"):
        return picked
    if picked.get("_fixed_line"):
        # 固定线路卡是用户在线路墙明确点选的身份：线路/集号必须与播放页高亮一致。
        # 这条线探测失败时只标记坏线并让本次请求报错，绝不静默换到同片其它线路——
        # 换线后播放器仍显示原点选线，分片却来自另一条线，正是“显示与播放不一致”。
        if await _probe_target(picked, request):
            return picked
        _mark_line_bad(picked)
        _log.warning("固定线路不可用，保持所选线不自动换线: %s 《%s》%s",
                     picked.get("line"), picked.get("title"),
                     picked.get("ep_title"))
        return picked
    if auto and _autofail_on() and _fastest_on():
        # ① 该片预热/竞速记忆的最快线：直接复用、零测速（冠军清单已在海报阶段预建）。
        #    即使是慢档也直放——它已是这片当时实测最快的线，且该线首个分片若是慢 CDN，
        #    点击时再跑 2s 竞速只会让用户白等（实测慢档线首片常很快，慢在预热瞬时）。
        #    慢档预测会在下次浏览时后台重探纠正；真正播不动由下面故障切换兜底。
        rf = remembered_fast_line(picked)
        if rf:
            reuse = next((c for c in _episode_candidates(picked)
                          if c.get("line") == rf and not _line_is_bad(c)), None)
            if reuse is not None:
                return reuse
        # ② 首次播放该片：仍做一次本片多线竞速（2s 预算），但候选顺序按全局测速排名
        #    优化——不能无条件直接用全局最快源：源测速用固定样例，代表不了每部片各自的
        #    分片 CDN（实测全局最快的量子在《黑球》首片 2.6s，而暴风只要 0.27s）。
        winner = await _race_fastest(picked, request)
        if winner is not None:
            return winner
        # 竞速全失败：退回常规故障切换（探当前线/换线），其后仍失败再加固兜底
    if not _autofail_on():
        await _resolve_if_needed(picked, request)
        if await _probe_target(picked, request):
            return picked
        return await _try_guard_fallback(picked) or picked
    cur_bad = _line_is_bad(picked)
    if not cur_bad:
        if await _probe_target(picked, request):
            return picked
        _mark_line_bad(picked)
        _log.warning("线路不可用，自动换线: %s 《%s》%s",
                     picked.get("line"), picked.get("title"),
                     picked.get("ep_title"))
    good = await _find_playable(picked, request, skip_current=True)
    if good is not None:
        _log.info("自动切换到可用线路: %s -> %s", picked.get("line"), good.get("line"))
        return good
    # 所有普通线路都失败：加固源作为最后一条播放线路兜底（仅 full、运行时就绪）
    return await _try_guard_fallback(picked) or picked


async def _resolve_if_needed(picked: dict, request: Request) -> dict:
    """把播放页(/share/<id>)或 302 跳转地址解析成真实媒体地址（原地更新）。"""
    if not picked:
        return picked
    elif picked and picked.get("xinmo"):
        await _resolve_xinmo(picked)
    if picked and picked.get("redirect"):
        real = await providers.resolve_redirect(
            src_client(request), picked["url"],
            (picked.get("headers") or {}).get("Referer", ""))
        if real:
            picked["url"] = real
            picked["redirect"] = False
            picked["m3u8"] = bool(re.search(r"\.m3u8(\?|$)", real, re.I))
    if picked and picked.get("resolve"):
        real = await providers.resolve_share(
            src_client(request), picked["url"],
            (picked.get("headers") or {}).get("Referer", ""))
        if real:
            picked["url"] = real
            picked["resolve"] = False
    return picked


# ===== 起播速度优化：播放列表短时缓存/预热 =====
# 说明：分辨率（清晰度）探测模块已整体搁置（ffprobe/额外分片占用资源、慢源下不稳定），
# preset 线路菜单只显示线路名、不再追加分辨率；quality.py 仅保留 PNG 伪装分片解包用途。
# 后续有更优的识别方案再行接入。


# 改写后的媒体播放列表短时内存缓存，避免同一集起播/重试反复抓上游。
# 上游地址带时效签名，TTL 取短；只缓存成功结果。
_PLAYLIST_CACHE: dict[str, tuple[float, str]] = {}
_PLAYLIST_TTL = 120.0
# 冠军清单（海报阶段为本片最快线预建）的键集合：享受更长的“保鲜宽限期”。线路预测
# 有效 30 分钟，普通清单 120s 就过期会导致用户浏览后几分钟再点仍冷抓占位；冠军清单在
# 宽限期内即便过期也先回旧清单秒播、后台静默重建（stale-while-revalidate），分片真死
# 仍由首片验活+自动换线兜底。普通清单不受影响。
_CHAMPION_KEYS: set[str] = set()
_PLAYLIST_STALE = 15 * 60.0
# 上游（红果 resolver 等）会先回只含首片的渐进清单、随后才补全 VOD 全片。
# 若把无 ENDLIST 的残清单按 120s 缓存，播放器会拿着 1 片窗口停摆到过期——
# 表现为「点播放直接出错 / 加载很久才继续」。残清单只给 2s 保鲜，逼播放器重拉转正。
_PLAYLIST_PARTIAL_TTL = 2.0


def _playlist_cache_put(key: str, body: str, champion: bool = False) -> None:
    if "#EXT-X-ENDLIST" in body:
        # 保留已扫描出的分片序号：刷新得到的通常仍是同一份点播清单，序号一致；
        # 删除投影只发生在读取时，缓存 body 本身始终是原始清单，不会重复切除。
        _PLAYLIST_CACHE[key] = (time.time(), body)
        if champion:
            _CHAMPION_KEYS.add(key)
            if len(_CHAMPION_KEYS) > 200:
                # 冠军键兜底有界：缓存未超 600 时也要清过期冠军。
                _now = time.time()
                for k in list(_CHAMPION_KEYS):
                    ent = _PLAYLIST_CACHE.get(k)
                    if ent is None or (_now - ent[0]) > _PLAYLIST_STALE:
                        _PLAYLIST_CACHE.pop(k, None)
                        _CHAMPION_KEYS.discard(k)
    else:
        _PLAYLIST_CACHE[key] = (time.time() - _PLAYLIST_TTL
                                + _PLAYLIST_PARTIAL_TTL, body)
        _CHAMPION_KEYS.discard(key)

# 单飞：同一「集+线路」只允许一次在途抓取，预热与真正取 main 共用同一个 Future
_PLAYLIST_FUT: dict[str, asyncio.Future] = {}
# main 整条“解析+换线+建清单”的在途服务任务（mg|line|index -> Future）：慢源首个
# 请求只等到预算，超时回占位但后台任务继续跑完并写播放列表缓存，后续轮询直接命中。
_MAIN_SERVE_FUT: dict[str, asyncio.Future] = {}
# 仅【慢源】（加固/爬虫/drpy/专有解码/小雅，常需十几秒解析）才用短预算先占位；普通
# CMS 直链不用预算、直接等出正片（恢复秒播），只在真正抓不到时才回占位。
try:
    _MAIN_SLOW_BUDGET = float(config.get().get("main_ready_budget", 2.4))
except Exception:
    _MAIN_SLOW_BUDGET = 2.4
_MAIN_SLOW_BUDGET = min(max(_MAIN_SLOW_BUDGET, 0.8), 2.8)
# 社区新版 iOS media/range 专用的真实清单就绪预算；超时只返回占位，
# 不取消 _get_playlist_cached 的共享单飞任务。
_IOS_READY_BUDGET = 2.2


def _is_slow_line(p: dict) -> bool:
    """是否为解析很慢的非标准源（加固/爬虫/drpy/专有解码/小雅），需先占位后台自愈。
    普通 CMS 直链（暴风/量子等 m3u8）返回 False，走直接秒播。"""
    if not isinstance(p, dict):
        return False
    if p.get("guard") or p.get("spider_src") or p.get("drpy") \
            or p.get("catvod") or p.get("pyspider") or p.get("xinmo"):
        return True
    if p.get("xsrc"):
        return True
    ln = str(p.get("line") or "")
    return ln.startswith(("guard-", "spider-", "drpy-", "pyspider-", "xinmo-"))

def _is_pyspider_line(p: dict) -> bool:
    """这条播放目标是 Python 蜘蛛源吗（line 前缀 / 显式标记）。"""
    if not isinstance(p, dict):
        return False
    if p.get("pyspider"):
        return True
    return str(p.get("line") or "").startswith("pyspider-")



if not features.PYSPIDER:
    async def _resolve_pyspider_line(p: dict, timeout: float = 25.0) -> bool:
        """公开构建不含 Python 蜘蛛；不会出现该线，直接视为已就绪。"""
        return True


_PY_LINE_WAIT: dict[tuple[str, str], int] = {}


def _brief_line_episodes(brief: dict, line: str) -> list:
    """brief.lines 的键可能带源前缀（custom_xxx::<展示名>），按别名匹配。"""
    lines = (brief or {}).get("lines") or {}
    if line in lines:
        return lines[line] or []
    for k, v in lines.items():
        if str(k).split("::")[-1] == line:
            return v or []
    return []


def _is_hongguo_line(p: dict) -> bool:
    """红果容器 resolver 线。它本质是普通 CMS（同步真清单秒播），不能归入慢源
    占位通道：App/TV 原生播放器不解占位自愈 HLS，会拿占位转圈不出画。
    上游偶发数十秒 5xx 时用 503+Retry-After 让客户端重试（而非 502 锁死）。"""
    if not isinstance(p, dict):
        return False
    # 只用 resolver 技术路径识别，不硬编码展示名（展示名归源配置所有）。
    return "hongguo_web" in str(p.get("url") or "") \
        or "hongguo_web" in str(p.get("api") or "")


# 红果 Web 端是否走内核转码（H.264 分片 HLS）。
# 现状：飞牛 Web 播放器是 hls.js 管线，只吃 HLS 清单——拿到 /direct 的直链 MP4
# 会反复重试后报「直接播放出错」（2026-12-09 实测日志：main.m3u8 → 302 /direct
# → 206，播放器 4 秒内重试 3 次后失败）；何况红果整库是 HEVC，浏览器多数无硬解。
# 所以 Web 默认走转码 HLS（静态 VOD 清单 + 分片按需转码，可拖动、可续播），
# App/TV/iOS/鸿蒙原生播放器能解 HEVC 直链，保持直出（零 CPU、起播最快）。
# 想强行让 Web 直出（例如浏览器自带 HEVC 硬解且播放器支持 MP4）：环境变量
# FNM_HONGGUO_WEB_DIRECT=1 / 配置项 hongguo_web_direct=true / 地址带 ?mode=mp4。
_HONGGUO_HLS_ENV = "FNM_HONGGUO_WEB_HLS"
_HONGGUO_DIRECT_ENV = "FNM_HONGGUO_WEB_DIRECT"
_HONGGUO_HLS_ON = ("1", "true", "yes", "on")


def _hongguo_hls_mode(request: Request) -> bool:
    """红果是否走转码 HLS：默认所有客户端都走，直出需显式开关。

    2026-12-09 实测：Web 是 hls.js 管线，直链 MP4 会重试后报错；飞牛 App 的播放器
    跟着 preset.m3u8 → main.m3u8 → 302 /direct 拿到 HEVC MP4 后同样播不出（日志里
    同一 URL 连取四次）。红果整库都是 HEVC，索性默认全员 HLS（内核按 2 秒/片按需
    转 H.264），只有明确知道客户端能解 HEVC 时才用 `?mode=mp4` /
    `FNM_HONGGUO_WEB_DIRECT=1` / 配置项 `hongguo_web_direct` 切直出。
    """
    try:
        q = request.query_params
        mode = str(q.get("mode") or "").strip().lower()
        if mode in ("hls", "tc") or mode == "mp4" or mode == "direct" \
                or str(q.get("hls") or "").strip().lower() in _HONGGUO_HLS_ON:
            return mode != "mp4" and mode != "direct"
        # 显式关掉转码优先于打开（同一台机器两个开关都写时，直出更安全：
        # 用户明确说“别转码”，就不要再占用 CPU）。
        if str(os.environ.get(_HONGGUO_DIRECT_ENV) or "").strip().lower() in _HONGGUO_HLS_ON:
            return False
        if str(os.environ.get(_HONGGUO_HLS_ENV) or "").strip().lower() in _HONGGUO_HLS_ON:
            return True
        cfg = config.get() or {}
        if cfg.get("hongguo_web_direct"):
            return False
        if cfg.get("hongguo_web_hls"):
            return True
        return True
    except Exception:  # noqa: BLE001  客户端识别失败时按浏览器兜底（转码更不容易播不出）
        try:
            return "mozilla" in str(request.headers.get("user-agent") or "").lower()
        except Exception:  # noqa: BLE001
            return True


def _hongguo_url_with_mode(url: str) -> str:
    """给红果 resolver 播放地址补 mode=hls（幂等）。"""
    raw = str(url or "")
    if raw == "" or "mode=hls" in raw:
        return raw
    try:
        parts = urllib.parse.urlsplit(raw)
        q = urllib.parse.parse_qs(parts.query, keep_blank_values=True)
        q["mode"] = ["hls"]
        return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path,
                                        urllib.parse.urlencode(q, doseq=True),
                                        parts.fragment))
    except Exception:  # noqa: BLE001  解析失败就原样返回
        return raw


async def _hongguo_url_is_direct_mp4(request: Request, url: str,
                                     headers: dict) -> bool:
    """红果 resolver 的 /play/<id>/<n>.m3u8 实际返回 MP4 字节。

    后缀是 .m3u8，但上游 Content-Type 为 video/mp4（或 ftyp 魔数），不能按
    HLS 清单处理，否则首片校验失败后 main 回 503，整条红果线永远播不出来。
    只对红果线做一次 Range 探测，普通源完全不受影响。
    """
    try:
        r = await ext_get_retry(request, url, {**headers, "Range": "bytes=0-2047"},
                                tries=1, timeout=6.0)
        ctype = str(r.headers.get("content-type") or "").lower()
        body = bytes(getattr(r, "content", b"") or b"")
        if "video/mp4" in ctype:
            return True
        return len(body) >= 12 and body[4:8] == b"ftyp"
    except Exception:  # noqa: BLE001  探测失败按 HLS 原流程，不能误伤真实清单
        return False


def _hongguo_probe_key(target: dict) -> str:
    # 同一集在 Web（转码 HLS）与原生端（直出 MP4）之间探测结果相反，
    # 缓存键必须带模式，否则一端把另一端带沟里（Web 黑屏）。
    return "%s|%s|%s|%s" % (target.get("online_guid") or target.get("url") or "",
                            target.get("line") or "",
                            int(target.get("index", 0) or 0),
                            "hls" if target.get("_hongguo_mode_hls") else "mp4")


async def _apply_hongguo_wrapper(target: dict, request: Request) -> None:
    """返回 play_link 前探测红果上游究竟是 MP4 还是 HLS，写入 _direct_mp4。

    容器 v0.14.29 的 /play/*.m3u8 返回 MP4，v0.14.30 起同一地址可能返回真实 HLS，
    且首次播放后还会切换；写死 wrapper 会让 hls.js 拿到 MP4（或让原生播放器拿到
    HLS）。只对红果线做一次本地 Range 探测（2KB），不进入普通源起播路径。
    """
    if not isinstance(target, dict) or not _is_hongguo_line(target):
        return
    if "_direct_mp4" in target:
        return
    if _hongguo_hls_mode(request):
        # Web：内核直出 HEVC 浏览器解不了，改请求转码清单，wrapper 走 HLS。
        target["_hongguo_mode_hls"] = True
        target["url"] = _hongguo_url_with_mode(target.get("url") or "")
        target["_direct_mp4"] = False
        _HONGGUO_PROBES[_hongguo_probe_key(target)] = (False, time.time())
        return
    key = _hongguo_probe_key(target)
    hit = _HONGGUO_PROBES.get(key)
    if hit and time.time() - hit[1] < _HONGGUO_PROBE_TTL:
        target["_direct_mp4"] = hit[0]
        return
    try:
        # 红果 target 的 url 就是 resolver 的 /play 地址；绝不在起播响应里做
        # _resolve_if_needed（冷启动可能等上游 10s），只做一次 2KB Range 探测。
        direct = await _hongguo_url_is_direct_mp4(
            request, _self_url(target.get("url") or ""),
            target.get("headers") or {})
    except Exception:  # noqa: BLE001  探测失败交回 main/direct 双向兜底
        direct = False
    target["_direct_mp4"] = direct
    _HONGGUO_PROBES[key] = (direct, time.time())
    if len(_HONGGUO_PROBES) > 512:
        for old in sorted(_HONGGUO_PROBES, key=lambda k: _HONGGUO_PROBES[k][1])[:256]:
            _HONGGUO_PROBES.pop(old, None)

# 紧凑分片注册表：夸克/UC 转码 HLS 的签名分片 URL 极长（~600 字符，base64 后近千），
# 一部 90 分钟的片子上千分片会撑出 1MB+ 的清单，且每个分片 URL 超长，经外网网关
# （Lucky/nginx/fngateway）容易被长度/缓冲限制拦掉，播放器拿到清单却拉不到分片。
# 故把「清单ID + 序号 → 真实分片URL」留在服务端，清单里只给短 URL（~60 字符）。
# 红果上游类型探测结果：同一片/线/集在 play/info、stream/list、play/play 间共享，
# 避免每次请求都等 resolver 生成首份清单；TTL 很短，容器切换 MP4/HLS 后可自愈。
_HONGGUO_PROBES: dict[str, tuple[bool, float]] = {}
_HONGGUO_PROBE_TTL = 30.0
_HLS_REG: dict[str, tuple[float, list[str]]] = {}
_HLS_REG_TTL = 3 * 3600.0
_HLS_LONG_URL = 320          # 分片 URL 超过该长度即走紧凑注册表
_HLS_REG_MAX = 4000


def _hls_reg_put(urls: list[str]) -> str:
    import secrets
    rid = secrets.token_hex(6)
    _HLS_REG[rid] = (time.time(), urls)
    if len(_HLS_REG) > _HLS_REG_MAX:
        for old in sorted(_HLS_REG, key=lambda k: _HLS_REG[k][0])[:len(_HLS_REG) - _HLS_REG_MAX]:
            _HLS_REG.pop(old, None)
    return rid


def _hls_reg_get(rid: str, i: int) -> str:
    ent = _HLS_REG.get(rid)
    if not ent:
        return ""
    ts, urls = ent
    if time.time() - ts > _HLS_REG_TTL:
        _HLS_REG.pop(rid, None)
        return ""
    return urls[i] if 0 <= i < len(urls) else ""

# 哨兵：该线路解析后实为 mp4 直链（非 HLS），调用方应 302 到 direct
_NOT_HLS = object()


def _playlist_cache_key(picked: dict) -> str:
    return f'{picked.get("online_guid","")}|{picked.get("line","")}|{int(picked.get("index",0) or 0)}'


def _cached_playlist_duration(og: str, line: str, index: int) -> float:
    """已缓存清单的 EXTINF 总和=真实片长。在线片 brief 无 runtime 时，
    _ensure_resume_duration 会把 duration 抬到 ts+60（恒>ts）→ Web 判「未播完」
    →不自动下一集。用真实片长覆盖该兜底，恢复连播判定。仅读缓存，不抓上游。"""
    hit = _PLAYLIST_CACHE.get(f"{og}|{line}|{int(index or 0)}")
    if not hit or not hit[1]:
        return 0.0
    total = 0.0
    for ln in hit[1].splitlines():
        if ln.startswith("#EXTINF:"):
            try:
                total += float(ln.split(":", 1)[1].split(",", 1)[0])
            except (ValueError, IndexError):
                pass
    return total


def _custom_hls_skip_ranges(picked: dict) -> list[tuple[float, float]] | None:
    """仅用户显式开启的 middle 清单跳过；默认 None，保持既有播放语义。"""
    og = picked.get("online_guid")
    if not og or picked.get("t4"):
        return None
    import skip_marks as _sm
    return _sm.hls_ranges(season_guid(og, int(picked.get("season") or 1)))


# 播放器手切清晰度只调 play/play，不会重新拉 play/info，界面上的「视频质量」
# 会停留在进入播放页时的首项（通常是默认 CMS 线）。按 media guid 记住用户真正
# 选中的线路，后续 play/info、stream/play-info 把该线置首并高亮，保证显示名
# 与实际取流线路一致。纯展示状态，不参与选线、测速与竞速。
_PLAY_LINE_PICK: dict[str, tuple[float, str]] = {}
_PLAY_LINE_PICK_TTL = 3600.0
_PLAY_LINE_PICK_MAX = 4000


def _remember_line_pick(mg: str, line: str) -> None:
    """登记一次「用户实际播放的线路」：mg 为 media guid。"""
    mg, line = str(mg or ""), str(line or "")
    if not mg or not line:
        return
    now = time.time()
    _PLAY_LINE_PICK[mg] = (now, line)
    if len(_PLAY_LINE_PICK) > _PLAY_LINE_PICK_MAX:
        stale = [k for k, (ts, _) in list(_PLAY_LINE_PICK.items())
                 if now - ts > _PLAY_LINE_PICK_TTL]
        for k in stale[:max(1, len(_PLAY_LINE_PICK) // 4)]:
            _PLAY_LINE_PICK.pop(k, None)


def _line_pick_of(*mgs: str) -> str:
    """取该 media guid 最近一次实际播放线路；过期即失效。"""
    now = time.time()
    for mg in mgs:
        key = str(mg or "")
        if not key:
            continue
        hit = _PLAY_LINE_PICK.get(key)
        if not hit:
            continue
        ts, line = hit
        if now - ts > _PLAY_LINE_PICK_TTL:
            _PLAY_LINE_PICK.pop(key, None)
            continue
        return line
    return ""


def _guid_line(raw_guid: str) -> str:
    """从带线路身份的 guid（line-item / line-season）解析线路名，解析不出返回 ""。"""
    g = str(raw_guid or "")
    if not g:
        return ""
    try:
        parts = _parse_line_item_parts(g)
        if parts:
            return str(parts[1] or "")
        season = _parse_line_season_guid(g)
        if season:
            return str(season[1] or "")
    except Exception:  # noqa: BLE001
        pass
    return ""


def _source_head_trim(picked: dict) -> int:
    """当前线路所属资源站的片头裁剪秒数（0=不裁）。

    命中顺序：源 id → 线路裸名 → 源显示名，均取自 config.hls_head_trim。
    适用于广告直接烧进正片开头的源（如速播），与分片结构型广告规则无关。
    """
    try:
        line = str(picked.get("line") or "")
        sid = line.split("::", 1)[0] if "::" in line else ""
        lname = line.split("::", 1)[1] if "::" in line else line
        name = _provider_display(sid) if sid else ""
        hit = int(config.head_trim_seconds(sid, line, lname, name))
        if hit:
            return hit
        # 兜底：线路名格式不一（无 "::" 前缀、独立库自造名等），按配置 key 在
        # 线路名中的最长包含匹配命中，避免漏裁。
        cands = [line, str(picked.get("play_from") or ""),
                 str(picked.get("provider") or ""),
                 str(picked.get("source") or "")]
        best_key, best_len = "", 0
        for k in (config.head_trim_map() or {}):
            if len(k) < 4:
                continue
            if any(k in c for c in cands if c) and len(k) > best_len:
                best_key, best_len = k, len(k)
        if best_key:
            return int(config.head_trim_seconds(best_key))
        return 0
    except Exception:
        return 0


def _inject_hls_start(body: str, picked: dict) -> str:
    """给点播清单注入 #EXT-X-START，让原生 HLS 播放器（App/TV）从续播点起播。

    Web 的 hls.js 用 JS startPosition 定位，但 Flutter 原生播放器（ExoPlayer/
    AVPlayer）不读 JS，只认 HLS 标准的 EXT-X-START。本地文件靠 Range seek 续播
    正常，在线 HLS 没有该标签就会从头播。仅对带 ENDLIST 的点播 VOD 注入，直播
    不加；同一清单只注入一次。失败原样返回，不影响播放。
    """
    try:
        if not body or "#EXT-X-START" in body or "#EXT-X-ENDLIST" not in body:
            return body
        eg = picked.get("ep_guid")
        if not eg:
            return body
        rec = history.get(eg)
        ts = int(float((rec or {}).get("ts") or 0))
        if ts <= 0:
            return body
        # PRECISE=YES 要求精确从该偏移起播；TIME-OFFSET 为正表示距片头秒数
        tag = f"#EXT-X-START:TIME-OFFSET={ts},PRECISE=YES\n"
        lines = body.split("\n")
        # 插在 #EXTM3U 之后、其它标签之前（HLS 规范允许在媒体清单任意位置）
        if lines and lines[0].strip() == "#EXTM3U":
            return "\n".join([lines[0], tag.rstrip("\n")] + lines[1:])
        return tag + body
    except Exception:  # noqa: BLE001  注入失败不得影响清单可用性
        return body


# ---- 烧录广告后台切片扫描（不进入起播关键路径） -------------------------
# 起播只读进程内缓存；首次播放后后台用 Range 读分片头做 SPS 指纹判定，
# 判定结果下次请求同一清单时直接切掉，避免为去广告增加首片等待。
_AD_SCAN_TASKS: set[asyncio.Task] = set()
_AD_SCAN_SEM: asyncio.Semaphore | None = None
# 清单缓存键 -> (要切除的媒体序号, 记录时间)。清单命中缓存时按序号零网络切除，
# 不重新抓上游、不比对 URL（缓存里的分片地址已被改写成代理地址）。
_AD_DROP_IDX: dict[str, tuple[frozenset[int], float]] = {}
_AD_DROP_IDX_TTL = 21600.0
_AD_DROP_IDX_LIMIT = 1024


def _ad_scan_sem() -> asyncio.Semaphore:
    global _AD_SCAN_SEM
    if _AD_SCAN_SEM is None:
        _AD_SCAN_SEM = asyncio.Semaphore(1)
    return _AD_SCAN_SEM


async def _ad_scan_job(text: str, media_url: str,
                       headers: dict | None,
                       cache_key: str | None = None) -> None:
    import adfilter as _adf
    if not _adf.sps_enabled():
        return
    scan_report: dict = {"done": False}
    try:
        async with _ad_scan_sem():
            if not _adf.sps_scan_needed(media_url):
                return
            limits = httpx.Limits(max_connections=4, max_keepalive_connections=2)
            async with httpx.AsyncClient(verify=False, trust_env=False,
                                        timeout=8, limits=limits) as cli:
                async def fetch_head(url: str, limit: int, timeout: float):
                    req_headers = dict(headers or {})
                    req_headers["Range"] = f"bytes=0-{max(1, int(limit)) - 1}"
                    try:
                        async with cli.stream("GET", url, headers=req_headers,
                                             timeout=timeout) as r:
                            if r.status_code not in (200, 206):
                                return None
                            buf = bytearray()
                            async for chunk in r.aiter_bytes(65536):
                                buf.extend(chunk)
                                if len(buf) >= limit:
                                    break
                            return bytes(buf[:limit])
                    except Exception:
                        return None
                await _adf.filter_hls_async(
                    text, media_url, fetch_head, report=scan_report)
            drops = _adf.sps_cached_drops(media_url)
            if drops and cache_key:
                urls = _adf.segment_urls(text, media_url)
                idx = frozenset(i for i, u in enumerate(urls) if u in drops)
                if idx:
                    if len(_AD_DROP_IDX) >= _AD_DROP_IDX_LIMIT:
                        _AD_DROP_IDX.pop(next(iter(_AD_DROP_IDX)), None)
                    _AD_DROP_IDX[cache_key] = (idx, time.time())
    except Exception:
        _log.info("ad sps background scan failed", exc_info=True)
    finally:
        try:
            if _adf.sps_scan_needed(media_url):
                if scan_report.get("done"):
                    _adf.sps_mark_scanned(media_url)
                else:
                    # 反盗链/超时/样本不足不是“没有广告”，5 分钟后再试，
                    # 不能一次失败就锁 6 小时不再扫描。
                    _adf.sps_mark_retry(media_url)
        except Exception:
            pass


def _schedule_ad_scan(text: str, media_url: str,
                      headers: dict | None,
                      cache_key: str | None = None) -> None:
    import adfilter as _adf
    if not text or "#EXT-X-ENDLIST" not in text:
        return
    if not media_url or not _adf.sps_enabled():
        return
    try:
        if not _adf.sps_scan_needed(media_url):
            return
        loop = asyncio.get_running_loop()
    except Exception:
        return
    task = loop.create_task(_ad_scan_job(text, media_url, headers, cache_key))
    _AD_SCAN_TASKS.add(task)
    task.add_done_callback(_AD_SCAN_TASKS.discard)


def _apply_cached_ad_drops(key: str, body: str) -> str:
    """清单命中缓存时套用后台扫描出的广告分片序号（纯内存，无网络）。"""
    ent = _AD_DROP_IDX.get(key)
    if not ent or not body:
        return body
    idx, ts = ent
    if time.time() - ts > _AD_DROP_IDX_TTL:
        _AD_DROP_IDX.pop(key, None)
        return body
    try:
        import adfilter as _adf
        body, _n = _adf.drop_segment_indexes(body, idx)
        return body
    except Exception:
        return body


async def _build_playlist_body(mg: str, picked: dict, request: Request):
    """抓取该线路的上游媒体列表，并把分片改写为经本代理的绝对地址。
    返回 (body_text, base_url)；失败返回 (None, None)。"""
    headers = picked.get("headers") or {}
    was_redirect = bool(picked.get("redirect"))
    # 烧录版：清单就在本机磁盘上，直接读，绝不回环 HTTP 抓自己。
    if picked.get("_burn_manual") or dm_burn.is_line(str(picked.get("line") or "")):
        try:
            _bsk = dm_burn.key_of_line(str(picked.get("line") or ""))
            _bidx = int(picked.get("index") or 0)
            _btxt = dm_burn.read_playlist(_bsk, _bidx)
            if _btxt is None:
                return None, None
            return _rewrite_burn_playlist(_btxt, mg, _bsk, _bidx,
                                          _burn_media_url(_bsk, _bidx)), \
                _burn_media_url(_bsk, _bidx)
        except Exception:  # noqa: BLE001
            _log.info("burn playlist read failed", exc_info=True)
            return None, None
    await _resolve_if_needed(picked, request)
    src_url = _self_url(picked["url"])
    # 红果 resolver 的 .m3u8 是伪 HLS：实测返回 video/mp4 + ftyp。先探测一次，
    # 是直出 MP4 就交调用方 302 /direct，绝不能进入清单/首片校验（必失败）。
    if _is_hongguo_line(picked) and _hongguo_hls_mode(request):
        # Web 走转码 HLS：这里是真清单，继续往下走清单构建，不能判伪 HLS。
        picked["_hongguo_mode_hls"] = True
        picked["url"] = _hongguo_url_with_mode(picked.get("url") or "")
        picked["_direct_mp4"] = False
        src_url = _self_url(picked["url"])
    elif _is_hongguo_line(picked):
        picked["_direct_mp4"] = await _hongguo_url_is_direct_mp4(
            request, src_url, headers)
        if len(_HONGGUO_PROBES) < 2048:
            _HONGGUO_PROBES[_hongguo_probe_key(picked)] = (
                bool(picked["_direct_mp4"]), time.time())
        if picked["_direct_mp4"]:
            return _NOT_HLS, None
    text = cur = None

    # 普通在线线路（公开版唯一路径）：解析后若其实是 mp4 直链（wrapper 预判为 HLS 时
    # 的兜底），交由调用方 302；否则抓取上游媒体列表。
    if not re.search(r"\.m3u8(\?|$)", src_url, re.I) \
            and re.search(r"\.mp4(\?|$)", src_url, re.I):
        return _NOT_HLS, None
    # 网盘转码档已在上面的 pan 分支抓好绝对化清单，勿再回环抓取覆盖
    if text is None:
        snapshots = _RACE_VOD.get()
        verified = snapshots.pop(id(picked), None) if snapshots else None
        if verified and verified[0] == src_url and verified[1] == headers:
            text, cur = verified[2:]
        else:
            text, cur = await _fetch_playlist(request, src_url, headers)
    # 跳转型源站极慢且间歇抖动：解析后的真实地址抓取失败时，对原始跳转地址
    # 强制重新解析一次再抓，避免整列表 502。
    if text is None and was_redirect:
        from store import store as _store
        og = picked.get("online_guid")
        raw = _store.get_title_by_guid(og) if og else None
        jump = None
        if raw:
            for _ln, eps in (raw.get("lines") or {}).items():
                for e in eps:
                    if e.get("redirect"):
                        jump = e.get("url")
                        break
                if jump:
                    break
        if jump:
            fresh = await providers.resolve_redirect(
                src_client(request), jump, (headers or {}).get("Referer", ""))
            if fresh:
                text, cur = await _fetch_playlist(request, fresh, headers)
                if text is not None:
                    picked["url"] = fresh
    if text is None:
        return None, None

    # v0.2.42：清单去广告只跑本地规则，不在起播关键路径读取分片 SPS 指纹。
    try:
        import adfilter as _adfilter
        _ranges = _custom_hls_skip_ranges(picked)
        _head_trim = _source_head_trim(picked)
        if _head_trim:
            # 片头内嵌推广（速播等）：按累计 EXTINF 裁掉开头 N 秒分片
            _ranges = list(_ranges or []) + [(0.0, float(_head_trim))]
        if _ranges or _adfilter.enabled():
            text, _ad_removed = _adfilter.filter_hls(
                text, cur or src_url,
                skip_ranges=_ranges or None)
            if text and _adfilter.sps_enabled():
                _schedule_ad_scan(text, cur or src_url, headers,
                                  _playlist_cache_key(picked))
    except Exception:
        _log.info("hls adfilter failed", exc_info=True)

    sel_qs = ""
    if picked.get("line"):
        sel_qs = f'line={urllib.parse.quote(picked["line"])}&index={picked["index"]}'

    # AES-128 加密 HLS：部分移动/TV 原生播放器拉到密钥后无法正确解密（报 http error）。
    # 在服务端取一次密钥，改写每个分片的 IV/密钥参数，由 /seg 统一解密后回传纯 TS，
    # 并从输出列表删除 EXT-X-KEY，彻底规避端侧 AES 兼容差异。
    decrypt_key: bytes | None = None
    explicit_iv: bytes | None = None
    key_marker = next((ln for ln in text.splitlines()
                       if ln.strip().startswith("#EXT-X-KEY")
                       and "METHOD=AES-128" in ln), "")
    if key_marker:
        try:
            import quality as _quality
            parsed = await _quality._parse_hls_key(
                src_client(request), text, cur, headers)
            if parsed:
                decrypt_key, explicit_iv = parsed
        except Exception:
            decrypt_key = None

    media_seq = 0
    mm = re.search(r"#EXT-X-MEDIA-SEQUENCE:\s*(\d+)", text)
    if mm:
        media_seq = int(mm.group(1))
    seg_index = 0
    out_lines = []

    # 先收集所有分片绝对地址（与下方输出顺序一致：URI 标签按出现序，分片行按出现序）
    seg_urls: list[str] = []
    for raw0 in text.splitlines():
        ln0 = raw0.strip()
        if ln0.startswith("#"):
            if ln0.startswith("#EXT-X-MAP") or ln0.startswith("#EXT-X-KEY"):
                m0 = re.search(r'URI="([^"]+)"', ln0, re.I)
                if m0:
                    seg_urls.append(urllib.parse.urljoin(cur, m0.group(1)))
        elif ln0:
            seg_urls.append(urllib.parse.urljoin(cur, ln0))
    # 任一地址过长即整表走紧凑注册表（同表统一，避免混用）
    use_compact = any(len(u) > _HLS_LONG_URL for u in seg_urls)
    compact_rid = _hls_reg_put(seg_urls) if use_compact else ""

    # 混合直连：仅普通 CMS 的无加密、无广告、非紧凑 HLS 才考虑让播放端直连源站分片；
    # AES 解密(decrypt_key)/去广告命中/紧凑表/网盘/解析/加固/T4 等特殊线一律保持中转。
    direct_segments = False
    direct_segment_urls: list[str] = []
    if _direct_play_on() and not use_compact and decrypt_key is None \
            and not _ad_removed and seg_urls and not any(
                picked.get(k) for k in ("pan", "xsrc", "catvod",
                                        "guard", "drpy", "t4")):
        try:
            if await _direct_eligible(src_client(request), seg_urls[0]):
                direct_segments = True
                direct_segment_urls = seg_urls
                _log.info("直连生效 media=%s line=%s host=%s",
                          mg, picked.get("line", ""),
                          urllib.parse.urlsplit(seg_urls[0]).netloc)
        except Exception:
            direct_segments = False

    def seg_decrypt_qs() -> str:
        iv = explicit_iv if explicit_iv is not None else (
            (media_seq + seg_index).to_bytes(16, "big"))
        return f"dec=1&k={b64e(decrypt_key.hex())}&iv={b64e(iv.hex())}"

    compact_i = 0
    # 直连模式下按出现顺序消费已绝对化的源站地址（与 seg_urls 收集顺序一致）。
    direct_iter = iter(direct_segment_urls) if direct_segments else None
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("#EXT-X-KEY") and decrypt_key is not None:
            # 服务端已解密：客户端无需也不能再拿到密钥标签
            continue
        if line.startswith("#EXT-X-MAP") or \
                (line.startswith("#EXT-X-KEY") and 'URI="' in line):
            def repl(m):
                nonlocal compact_i
                uri = m.group(1)
                if direct_iter is not None:
                    src_abs = next(direct_iter, None)
                    if src_abs:
                        return f'URI="{src_abs}"'
                if compact_rid:
                    ref = f"hls?r={compact_rid}&i={compact_i}"
                else:
                    ref = _seg_url(mg, urllib.parse.urljoin(cur, uri), sel_qs)
                compact_i += 1
                return f'URI="{ref}"'
            raw = re.sub(r'URI="([^"]+)"', repl, line, flags=re.I)
            out_lines.append(raw)
        elif line.startswith("#") or not line:
            out_lines.append(raw)
        else:
            if direct_iter is not None:
                src_abs = next(direct_iter, None)
                if src_abs:
                    out_lines.append(src_abs)
                    seg_index += 1
                    continue
            if compact_rid:
                out_lines.append(
                    f"hls?r={compact_rid}&i={compact_i}")
                compact_i += 1
            else:
                if decrypt_key is not None:
                    parts = [p for p in (sel_qs, seg_decrypt_qs()) if p]
                    extra = "&".join(parts)
                else:
                    extra = sel_qs
                out_lines.append(_seg_url(mg, urllib.parse.urljoin(cur, line), extra))
            seg_index += 1
    _body = "\n".join(out_lines) + "\n"
    return _inject_hls_start(_body, picked), cur


async def _get_playlist_cached(mg: str, picked: dict, request: Request,
                               *, champion: bool = False):
    """取改写后的播放列表（内存缓存 + 单飞）。返回文本或 None。
    若该集/线路已有在途抓取（点击时预热启动），直接等同一个结果，不重复请求上游。

    champion=True：这是海报阶段预建的本片冠军清单。登记进 _CHAMPION_KEYS 享长保鲜：
    超过普通 TTL 但仍在 _PLAYLIST_STALE 宽限期内时，立即返回旧清单并后台静默重建
    （stale-while-revalidate），保证用户在 30 分钟预测有效期内点开都秒播。"""
    key = _playlist_cache_key(picked)
    if champion:
        _CHAMPION_KEYS.add(key)
    now = time.time()
    hit = _PLAYLIST_CACHE.get(key)
    if hit:
        age = now - hit[0]
        if age < _PLAYLIST_TTL:
            # 缓存里始终保留原始清单：后台扫描出的分片序号按原始序号计算，
            # 若把切除后的 body 写回缓存，下次命中会按同一个序号再切一遍，
            # 删掉完全不同的分片（重复请求必现）。这里只做无状态投影。
            return _apply_cached_ad_drops(key, hit[1])
        # 冠军清单过期但仍在宽限期：回旧清单秒播，后台静默重建（单飞、非阻塞）
        if key in _CHAMPION_KEYS and age < _PLAYLIST_STALE \
                and key not in _PLAYLIST_REBUILD \
                and "#EXT-X-ENDLIST" in (hit[1] or ""):
            _refresh_playlist(key, mg, picked, request)
            body = _apply_cached_ad_drops(key, hit[1])
            if body and _playlist_has_segment(body):
                return body
    fut = _PLAYLIST_FUT.get(key)
    if fut is None:
        fut = asyncio.get_event_loop().create_future()
        _PLAYLIST_FUT[key] = fut

        async def produce():
            try:
                body, _base = await _build_playlist_body(mg, picked, request)
                if body is not None and body is not _NOT_HLS:
                    _playlist_cache_put(key, body, champion)
                    if len(_PLAYLIST_CACHE) > 600:
                        # 先全量清过期冠军（与插入序无关，否则排在尾部的过期
                        # 冠军永远轮不到淘汰→_CHAMPION_KEYS 无界增长），
                        # 再按插入序淘汰普通条目到 450。
                        _now = time.time()
                        for k in list(_CHAMPION_KEYS):
                            ent = _PLAYLIST_CACHE.get(k)
                            if ent is None or (_now - ent[0]) > _PLAYLIST_STALE:
                                _PLAYLIST_CACHE.pop(k, None)
                                _CHAMPION_KEYS.discard(k)
                        for k in list(_PLAYLIST_CACHE):
                            if k not in _CHAMPION_KEYS:
                                _PLAYLIST_CACHE.pop(k, None)
                            if len(_PLAYLIST_CACHE) <= 450:
                                break
                if not fut.done():
                    fut.set_result(body)
            except Exception as exc:
                if not fut.done():
                    fut.set_result(None)
                _log.info("playlist build failed: %s", exc)
            finally:
                _PLAYLIST_FUT.pop(key, None)

        _bg_task(produce())
    return await fut


# 红果 resolver 渐进清单补全 job：首请求常只回 1 片无 ENDLIST（实测 11s 残清单、
# 16s 才补全），Web 播放器拿残清单即报「播放出错」。后台轮询至全清单落冠军缓存，
# Web 侧先回直播式占位，hls.js 周期重拉 main 时无缝转正（盘搜 Web 同机制已真机验证）。
_HG_FULL_JOBS: dict[str, asyncio.Task] = {}


def _hg_full_job(mg: str, picked: dict, request: Request) -> None:
    key = _playlist_cache_key(picked)
    if key in _HG_FULL_JOBS:
        return
    # 有界并发：每个 job 最长 40×0.7s≈28s 轮询上游，无上限时批量点开红果
    # 会叠出几十条并发 resolver 请求（审计 P2）。
    if len(_HG_FULL_JOBS) >= 8:
        return

    async def _do():
        try:
            for _ in range(40):
                await asyncio.sleep(0.7)
                body, _b = await _build_playlist_body(mg, picked, request)
                if body and body is not _NOT_HLS \
                        and "#EXT-X-ENDLIST" in body:
                    _playlist_cache_put(key, body, True)
                    return
        except Exception as _exc:
            _log.info("hg full job %s failed: %r", mg, _exc)
        finally:
            _HG_FULL_JOBS.pop(key, None)
    try:
        _HG_FULL_JOBS[key] = asyncio.create_task(_do())
    except RuntimeError:
        pass


# 冠军清单过期后的后台重建任务（单飞，与首请求路径的 _PLAYLIST_FUT 分开）
_PLAYLIST_REBUILD: dict[str, asyncio.Task] = {}


def _refresh_playlist(key: str, mg: str, picked: dict, request: Request) -> None:
    if key in _PLAYLIST_REBUILD:
        return
    async def _do():
        try:
            body, _base = await _build_playlist_body(mg, picked, request)
            # 重建只接受完整清单：残清单落缓存会把冠军降级（partial 写侧
            # discard 冠军键），反而让秒播退化为 2s 残清单轮询。保留旧冠军。
            if body is not None and body is not _NOT_HLS \
                    and _playlist_has_segment(body) \
                    and "#EXT-X-ENDLIST" in body:
                _playlist_cache_put(key, body, True)
        except Exception:
            pass
        finally:
            _PLAYLIST_REBUILD.pop(key, None)
    try:
        _PLAYLIST_REBUILD[key] = asyncio.create_task(_do())
    except RuntimeError:
        pass


def _warm_playlist(mg: str, picked: dict, request: Request) -> None:
    """点击播放时后台预热默认线路播放列表（单飞，真正取 main 时并入同一任务）。"""
    if picked.get("t4"):
        return
    key = _playlist_cache_key(picked)
    hit = _PLAYLIST_CACHE.get(key)
    if hit and time.time() - hit[0] < _PLAYLIST_TTL:
        return
    if key in _PLAYLIST_FUT:
        return  # 已在途
    _bg_task(_get_playlist_cached(mg, picked, request))


def _ios_prepare_playlist(mg: str, target: dict, request: Request) -> bool:
    """社区新版策略：详情/取流只启动当前线单飞，不增加候选、不等待。"""
    if _client_of(request).kind != clientmod.IOS or not target or target.get("t4"):
        return False
    if target.get("_pansou_manual") or target.get("_xiaoya_manual") \
            or _is_pansou_line_name(target.get("line", "")) \
            or _is_xiaoya_line_name(target.get("line", "")):
        return False
    _wrapper, is_hls = _guess_wrapper(target)
    if not is_hls:
        return False
    try:
        _warm_playlist(mg, target, request)
        return True
    except Exception as exc:
        _log.debug("iOS playlist prewarm failed: %s", exc)
        return False


async def _ios_stream_playlist_meta(mg: str, target: dict, request: Request) -> dict:
    """只读已就绪的共享清单；pending/失败立即返回，绝不在 stream 等待上游。

    与社区 get_playlist_meta 一致。2.2s 就绪窗口只存在于
    iOS media/range → preset(from=mr) → main(ph=1)。
    """
    if not _ios_prepare_playlist(mg, target, request):
        return {}
    key = _playlist_cache_key(target)
    now = time.time()
    body = None
    hit = _PLAYLIST_CACHE.get(key)
    if hit and now - hit[0] < _PLAYLIST_TTL:
        body = hit[1]
    else:
        # _PLAYLIST_FUT 直接保存 asyncio.Future，不是 (timestamp, future)。
        fut = _PLAYLIST_FUT.get(key)
        if fut is not None and fut.done() and not fut.cancelled():
            try:
                body = fut.result()
            except Exception:
                body = None
    if isinstance(body, (bytes, bytearray)):
        text = bytes(body).decode("utf-8-sig", "replace")
    elif isinstance(body, str):
        text = body
    else:
        return {}
    if not _playlist_has_segment(text):
        return {}
    duration = int(sum(float(v) for v in
                       re.findall(r"#EXTINF:([\d.]+)", text)))
    return {"duration": max(1, duration)} if duration > 0 else {}


# preset 菜单预热线：飞牛播放器拿到多线路 master 后，会在【起播前】对每条变体串行预取
# 一次 main（冷清单每条要真打上游 150~300ms，20 条串行累计 4~25s，表现为“起播慢”，
# 实测 play/play 到首个分片被拖到 4.7s）。preset 返回前并发后台预热所有普通 CMS 线
# （单飞、有缓存即跳过），播放器随后逐条预取 main 时直接命中内存缓存，把串行等待摊平
# 成一次并发耗时。【起播线（第一个变体）不限并发、最先预热】，保证它在播放器第一次取
# main 前尽量就绪；其余菜单变体限并发预热，避免一次压垮源站。网盘/加固/爬虫/小雅等需
# 按需解析的贵线不预热（只有用户手切才解析）。
_PREWARM_MAX = 24
_PREWARM_SEM: "asyncio.Semaphore | None" = None


def _prewarm_sem() -> "asyncio.Semaphore":
    global _PREWARM_SEM
    if _PREWARM_SEM is None:
        # App/Flutter 会串行预取 master 里每条变体的 main，一部片可达 ~18 条线；
        # 并发过小会让排后面的慢线在播放器拉到时还没建完（实测 6 并发时末位慢线
        # 仍冷抓 2s+）。清单抓取本身很轻，放宽到 12 让全线路在 App 跳转窗口内建热。
        _PREWARM_SEM = asyncio.Semaphore(12)
    return _PREWARM_SEM


def _warm_preset_lines(mg: str, targets: list[dict], request: Request) -> None:
    """v0.2.42 按需模式：不在后台为所有线路预建清单。"""
    return None


def _ios_playlist_absolute_uris(body: bytes, request: Request) -> bytes:
    """仅 iOS：把清单内本代理的分片/变体/URI 属性改写成当前外部 origin 的绝对地址。

    新版 fncache 会把清单缓存到本地（文件或本地代理）再交给 AVPlayer，根相对
    `/v/media/online/seg/...` 随之失去远端 HTTP base，被解析成本地路径，于是一个
    分片都不发（实测 preset 200 后零 seg）。社区 fork 也曾用绝对地址修此问题
    （6d792c3），后因丢端口回退相对——但回退重新引入了该 bug。这里用请求自身的
    Host/X-Forwarded-Proto（含端口）生成绝对地址，保留短 .ts 路径不变。
    共享缓存仍是规范根相对正文；已有绝对源站 URL 与非 HTTP scheme 不动。
    """
    try:
        text = body.decode("utf-8")
    except Exception:
        return body
    if not text.lstrip("\ufeff").startswith("#EXTM3U"):
        return body
    base = _absolute_media_url(request, request.url.path)
    if "://" not in base:
        return body

    def _abs(u: str) -> str:
        if u.startswith("/") and "://" not in u and u.startswith(ONLINE_PREFIX):
            return urllib.parse.urljoin(base, u)
        return u

    out = []
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            new = _abs(stripped)
            if new != stripped:
                line = line.replace(stripped, new, 1)
        elif 'URI="' in line:
            line = re.sub(r'URI="([^"]+)"',
                          lambda m: 'URI="' + _abs(m.group(1)) + '"', line)
        out.append(line)
    return "".join(out).encode("utf-8")


def _seg_remember_dec(item: dict) -> None:
    """把清单里的加密参数按上游 URL 记下来，供下一片接力预取复用。"""
    try:
        segprefetch.remember_dec(item.get("u") or "", item.get("dec"))
    except Exception:
        pass


def _kick_first_seg(request: Request, item: dict) -> None:
    """首片预取：从清单请求里还原 mg/线路参数，后台先拉首片。"""
    try:
        path = request.url.path or ""
        root = ONLINE_PREFIX + "/"
        if not path.startswith(root):
            return
        mg = path[len(root):].split("/", 1)[0]
        if not mg or mg.startswith("pan-"):
            return
        picked = _pick_episode(mg, request)
        hdrs = dict((picked or {}).get("headers") or {})
        for _k in ("Range", "range"):
            hdrs.pop(_k, None)
        _seg_kick_prefetch(request, item.get("u") or "", hdrs, item.get("dec"))
        _seg_remember_dec(item)
    except Exception:
        pass


def _m3u8_resp(body, request: Request, headers: dict = None) -> Response:
    """返回完整 HLS 文本清单；Range 探测不能切成不可解析的字节片段。"""
    if isinstance(body, str):
        body = body.encode("utf-8")
    # 登记清单里的分片先后顺序，供 hls_seg 只预取紧跟当前播放位置的下一片（#159）。
    # 解析失败不影响清单本身，绝不让增量逻辑影响播放主路径。
    try:
        _items = _seg_items(body)
        segprefetch.register_chain([it["u"] for it in _items])
        if _items:
            # 清单里每一片自带 dec/k/iv：全部登记，接力预取才能按下一片自己的
            # 参数解密（否则会用错 iv 解出垃圾，等于白拉一次）。
            for _it in _items:
                _seg_remember_dec(_it)
            # 清单刚生成就预取首片：播放器拿到清单后通常还要 0.1~0.3s 才请求首片，
            # 这段空窗足够把首片开端拉起来；预取只写内存缓存，不影响清单响应本身。
            _kick_first_seg(request, _items[0])
    except Exception:
        pass
    is_ios = _client_of(request).kind == clientmod.IOS
    if is_ios:
        # 新版 fncache 对长查询分片处理不稳。共享缓存仍保存规范长 URL，
        # 仅把发往 iOS 的响应副本改成本服务短 .ts 路径。
        root = ONLINE_PREFIX + "/"
        path = request.url.path
        if path.startswith(root):
            mg = path[len(root):].split("/", 1)[0]
            if mg:
                # RFC 8216 要求每一行（包括最后一行）以换行结束。
                # 新版 iOS 可能整份拒绝缺少末尾换行的清单，Android通常容忍。
                if (body.startswith((b"#EXTM3U", b"\xef\xbb\xbf#EXTM3U"))
                        and not body.endswith((b"\n", b"\r"))):
                    body += b"\n"
                body = hls_short.shorten_playlist(body, mg, ONLINE_PREFIX)
                # 短 .ts 仍是根相对；fncache 本地缓存会使其失去远端 base。
                # 进一步改写成外部绝对地址，AVPlayer 才会真正发起分片请求。
                body = _ios_playlist_absolute_uris(body, request)
    h = {"Access-Control-Allow-Origin": "*"}
    if headers:
        h.update(headers)
    if is_ios:
        # 社区新版 iOS 适配：no-cache 仍允许 fncache 存储并反复取回清单；
        # 禁止存储并关闭该清单连接，避免复用播放前的缓存状态。
        h["Cache-Control"] = "no-store"
        h["Connection"] = "close"
    # m3u8 是播放指令而非可随机读取的媒体字节。即使 fncache 发 Range，也必须
    # 返回完整 200；二进制 seg/direct/relay 的 Range 由各自响应单独处理。
    for key in list(h):
        if key.lower() in ("content-length", "content-range", "accept-ranges"):
            h.pop(key)
    h["Content-Length"] = str(len(body))
    return Response(body, status_code=200,
                    media_type="application/vnd.apple.mpegurl", headers=h)


# ===== 小雅 Web 端 HLS 转码管道 =====
# 浏览器不支持 Matroska 容器，也不支持 AC3/EAC3/DTS 与 10bit 视频。Web 端命中
# 这些条件时，play_link 指向本管道：master 输出 VOD 清单，分片按需 ffmpeg 转码
# 为独立可解码的 fMP4（6s/片），落盘缓存后按字节服务，拖动进度条只转对应分片。
_XYHLS_SEG = 6.0
# 单次 ffmpeg 的超时上限：模块级常量，测试可 patch 成 0.2s 验证重试与 503。
_XYHLS_FFMPEG_TIMEOUT = 120.0
_XYHLS_SLOTS = asyncio.Semaphore(2)
_XYHLS_LOCKS: dict[str, asyncio.Lock] = {}
_XYHLS_DIR = os.path.join(os.path.dirname(_RELAY_DIR), "xyhls")


_XYHLS_TARGETS: dict[str, tuple[float, dict, dict, dict]] = {}
_XYHLS_READY = False


async def _xyhls_spawn(*args, **kwargs):
    """spawn 缝：生产直连 create_subprocess_exec，测试替换这里注入假进程。

    只在函数体内动态取 asyncio.create_subprocess_exec，不写模块级别名，
    否则现有测试对 asyncio.create_subprocess_exec 的 patch 会失效。
    """
    return await asyncio.create_subprocess_exec(*args, **kwargs)


def _xyhls_boot() -> None:
    """首次使用时清空分片目录：重启后旧分片对应的源可能已失效，且避免磁盘堆积。"""
    global _XYHLS_READY
    if _XYHLS_READY:
        return
    _XYHLS_READY = True
    try:
        if os.path.isdir(_XYHLS_DIR):
            for name in os.listdir(_XYHLS_DIR):
                try:
                    os.remove(os.path.join(_XYHLS_DIR, name))
                except OSError:
                    pass
    except OSError:
        pass


async def _xyhls_prepare(mg: str, request: Request):
    """解析并缓存播放目标：分片请求每 6s 一次，绝不能每次都 ffprobe。"""
    _xyhls_boot()
    key = "|".join((mg, request.query_params.get("line", ""),
                    request.query_params.get("index", "0"),
                    request.query_params.get("season", "1")))
    hit = _XYHLS_TARGETS.get(key)
    if hit and time.time() - hit[0] < 300:
        return hit[1], hit[2], hit[3]
    picked = _pick_episode(mg, request)
    if not picked:
        return None, {}, {}
    target, meta, compat = await _xiaoya_prepare(picked, request)
    if not target.get("_xiaoya_path"):
        return None, meta, compat
    _XYHLS_TARGETS[key] = (time.time(), target, meta, compat)
    if len(_XYHLS_TARGETS) > 64:
        for old_key in list(_XYHLS_TARGETS)[:16]:
            _XYHLS_TARGETS.pop(old_key, None)
    return target, meta, compat


def _xyhls_query(target: dict) -> str:
    return urllib.parse.urlencode({
        "line": target.get("line", ""),
        "index": int(target.get("index", 0) or 0),
        "season": int(target.get("season", 1) or 1)})


@app.api_route(f"{ONLINE_PREFIX}/{{mg}}/xyhls/master.m3u8", methods=["GET", "HEAD"])
async def xyhls_master(mg: str, request: Request):
    target, meta, _compat = await _xyhls_prepare(mg, request)
    if not target:
        return Response("not found", status_code=404,
                        headers={"Cache-Control": "no-store"})
    duration = int(float(meta.get("duration") or 0) or 0)
    if not duration:
        brief = store.get_title_by_guid(target.get("online_guid", "")) or {}
        try:
            duration = int(float(brief.get("runtime") or 0) * 60)
        except (TypeError, ValueError):
            duration = 0
    if duration <= 0:
        # 时长未知时不能瞎猜分片数：让播放器稍后重拉（探测通常几秒内完成）。
        return Response("duration unknown", status_code=503,
                        headers={"Retry-After": "5", "Cache-Control": "no-store"})
    count = max(1, int(math.ceil(duration / _XYHLS_SEG)))
    q = _xyhls_query(target)
    lines = ["#EXTM3U", "#EXT-X-VERSION:3",
             f"#EXT-X-TARGETDURATION:{int(math.ceil(_XYHLS_SEG))}",
             "#EXT-X-MEDIA-SEQUENCE:0", "#EXT-X-PLAYLIST-TYPE:VOD",
             "#EXT-X-INDEPENDENT-SEGMENTS"]
    for i in range(count):
        # 每个 TS 分片都是独立 ffmpeg -ss/-t 编码，PTS 会从同一基准重新开始。
        # 955 段的长 VOD 清单若没有任何 discontinuity，hls.js 会把后续分片压到
        # 同一时间轴，MSE 缓冲区卡在 6s（Web 小雅《疯狂的麦克斯2》实测）。
        # 分片间明确声明时间轴不连续，hls.js 才会逐段推进；首个分片前不加。
        if i:
            lines.append("#EXT-X-DISCONTINUITY")
        lines.append(f"#EXTINF:{_XYHLS_SEG:.3f},")
        lines.append(f"seg_{i}.ts?{q}")
    lines.append("#EXT-X-ENDLIST")
    return Response("\n".join(lines) + "\n",
                    media_type="application/vnd.apple.mpegurl",
                    headers={"Cache-Control": "no-store"})


@app.api_route(f"{ONLINE_PREFIX}/{{mg}}/xyhls/seg_{{n}}.ts", methods=["GET", "HEAD"])
async def xyhls_segment(mg: str, n: int, request: Request):
    target, _meta, compat = await _xyhls_prepare(mg, request)
    if not target:
        return Response("not found", status_code=404,
                        headers={"Cache-Control": "no-store"})
    path = target["_xiaoya_path"]
    mode = str(compat.get("mode") or "video")
    ai = int(compat.get("selected_audio_index", -1) or -1)
    key = hashlib.md5(f"{path}|{n}|{mode}|{ai}".encode()).hexdigest()
    os.makedirs(_XYHLS_DIR, exist_ok=True)
    out = os.path.join(_XYHLS_DIR, key + ".ts")
    if os.path.exists(out) and os.path.getsize(out) > 0:
        return FileResponse(out, media_type="video/mp2t",
                            headers={"Cache-Control": "public, max-age=3600"})
    async with _XYHLS_LOCKS.setdefault(key, asyncio.Lock()), _XYHLS_SLOTS:
        if os.path.exists(out) and os.path.getsize(out) > 0:
            return FileResponse(out, media_type="video/mp2t",
                                headers={"Cache-Control": "public, max-age=3600"})
        try:
            import xiaoya_media
            url, in_args = await xiaoya_media.resolve_input(path)
        except Exception as exc:  # noqa: BLE001
            # 502 只在"我们拿不出来"时出现；暂时性失败用 503 让播放器退避重试，
            # 否则 hls.js 会把一次抖动当死链、静默黑屏（网页端"播放失败"根因）。
            _log.warning("xyhls seg fail n=%s reason=resolve err=%r stderr_tail=%r",
                         n, type(exc).__name__, "")
            return Response("source unavailable", status_code=503,
                            headers={"Retry-After": "2",
                                     "Cache-Control": "no-store"})
        ss = n * _XYHLS_SEG
        fd, tmp = tempfile.mkstemp(prefix=key + ".", suffix=".tmp.ts", dir=_XYHLS_DIR)
        os.close(fd)
        cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
               "-ss", f"{ss:.3f}", "-t", f"{_XYHLS_SEG:.3f}"]
        cmd += in_args
        cmd += ["-i", url, "-map", "0:v:0"]
        # 分片必须独立可解码：统一重编码，避免 -c copy 从非关键帧起切导致花屏。
        # Web 端屏幕尺寸有限，>1080p 源等比缩到 1080p，显著降低转码压力。
        cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
                "-pix_fmt", "yuv420p", "-threads", "2",
                "-vf", "scale='min(1920,iw)':-2"]
        cmd += ["-map", f"0:{ai}?" if ai >= 0 else "0:a:0?",
                "-c:a", "aac", "-b:a", "192k", "-ac", "2"]
        # MPEG-TS 分片：hls.js 与浏览器原生 HLS 均原生支持，无需 EXT-X-MAP
        # 初始化段（fMP4 缺 init 段时 hls.js 会直接报错无法起播）。
        cmd += ["-f", "mpegts", tmp]

        async def _build(attempt: int) -> tuple[bool, str]:
            """跑一次 ffmpeg 并校验 TS 头。返回 (ok, stderr 尾)。绝不抛到路由外。"""
            proc = None
            err = ""
            try:
                proc = await _xyhls_spawn(
                    *cmd, stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.PIPE)
                # 只用 wait()+并发 drain stderr（不用 communicate()）：
                # 超时判定只需要"进程结束"，而 stderr 末段由独立 task 收，
                # 这样既有 stderr_tail 可诊断，也不要求替身实现 communicate()。
                _stream = None
                if getattr(proc, "stderr", None) is not None:
                    _stream = asyncio.create_task(proc.stderr.read())
                try:
                    await asyncio.wait_for(
                        proc.wait(), timeout=_XYHLS_FFMPEG_TIMEOUT)
                    if _stream is not None:
                        _err = await _stream
                        err = (_err or b"").decode("utf-8", "replace")[-400:]
                finally:
                    if _stream is not None and not _stream.done():
                        _stream.cancel()
                        await asyncio.gather(_stream, return_exceptions=True)
            except asyncio.CancelledError:
                if proc is not None and proc.returncode is None:
                    try:
                        proc.kill()
                    except (ProcessLookupError, OSError):
                        pass
                if proc is not None:
                    await asyncio.gather(proc.wait(), return_exceptions=True)
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            except asyncio.TimeoutError:
                # 超时是"可重试失败"，不能和 spawn 失败共用 reason（原来会记成
                # reason=spawn，把"跑太久"误报成"起不来"）。
                err = f"TimeoutError: >_XYHLS_FFMPEG_TIMEOUT={_XYHLS_FFMPEG_TIMEOUT}"[-400:]
                if proc is not None and proc.returncode is None:
                    try:
                        proc.kill()
                    except (ProcessLookupError, OSError):
                        pass
                if proc is not None:
                    await asyncio.gather(proc.wait(), return_exceptions=True)
                _log.warning(
                    "xyhls seg fail n=%s attempt=%s reason=timeout err=%r",
                    n, attempt, err)
                return False, err
            except Exception as exc:  # noqa: BLE001
                err = f"{type(exc).__name__}: {exc}"[-400:]
                if proc is not None and proc.returncode is None:
                    try:
                        proc.kill()
                    except (ProcessLookupError, OSError):
                        pass
                if proc is not None:
                    await asyncio.gather(proc.wait(), return_exceptions=True)
                _log.warning(
                    "xyhls seg fail n=%s attempt=%s reason=spawn err=%r",
                    n, attempt, err)
                return False, err
            ok = False
            try:
                if proc.returncode == 0 and os.path.getsize(tmp) >= 188:
                    with open(tmp, "rb") as fh:
                        head = fh.read(376)
                    ok = (head[:1] == b"\x47" and
                          (len(head) < 376 or head[188:189] == b"\x47"))
            except OSError:
                ok = False
            if not ok:
                _log.warning(
                    "xyhls seg fail n=%s attempt=%s reason=bad_ts rc=%s "
                    "size=%s stderr_tail=%r",
                    n, attempt, proc.returncode,
                    (os.path.getsize(tmp) if os.path.exists(tmp) else -1),
                    err)
            return ok, err

        # 重试一次：转码失败多为读取抖动（115 环回 CONNECT 的 RST、源站瞬时 5xx），
        # 一次重试就能把大部分抖动吃掉；两次都失败才对外报错，且用 503 + Retry-After
        # 让播放器退避重试，而不是把 502 当死链静默黑屏。
        ok, err = await _build(1)
        if not ok:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            # attempt 2 复用同一个 tmp：ffmpeg 带 -y 会重建它，失败时下面统一删除。
            # 重试前重新换链：抖动通常换一个 CDN IP 就好，重放同一条 URL 无效。
            try:
                import xiaoya_media
                url, in_args = await xiaoya_media.resolve_input(path)
                cmd = cmd[:cmd.index("-i") + 1] + [url] + cmd[cmd.index("-i") + 2:]
            except Exception as exc:  # noqa: BLE001
                # 换链失败不换回旧 URL 也能跑到 _build(2)，但必须留痕：
                # 否则"重试了还是失败"在日志里看起来像"根本没换链"。
                _log.warning("xyhls retry relink failed err=%r", exc)
            ok, err = await _build(2)
        if not ok:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            return Response("segment failed", status_code=503,
                            headers={"Retry-After": "2",
                                     "Cache-Control": "no-store"})
        try:
            os.replace(tmp, out)
        except OSError as exc:  # noqa: BLE001
            _log.warning("xyhls seg fail n=%s reason=replace err=%r stderr_tail=%r",
                         n, type(exc).__name__, err)
            try:
                os.unlink(tmp)
            except OSError:
                pass
            return Response("segment failed", status_code=503,
                            headers={"Retry-After": "2",
                                     "Cache-Control": "no-store"})
    return FileResponse(out, media_type="video/mp2t",
                        headers={"Cache-Control": "public, max-age=3600"})


@app.api_route(f"{ONLINE_PREFIX}/{{mg}}/preset.m3u8", methods=["GET", "HEAD"])
async def hls_preset(mg: str, request: Request):
    _pl = request.query_params.get("line")
    idx0 = int(request.query_params.get("index", 0) or 0)
    # 用户手切网盘线的意图必须【最先】登记：影片此刻可能尚未绑定，下面
    # _pick_episode 为空会直接回占位 master 提前返回；若标记放在那之后，首次进
    # 播放页就会漏登记，导致 main 误判“非手切”回落 CMS、网盘线永远 arm 不起来。
    if _pl == PANSOU_LINE:
        _pansou_mark_user_pick(mg)
    # 完整复刻社区 v0.0.2.16 的 iOS media/range 入口：preset 只是稳定 URL，
    # 实际请求必须改写成 main + ph=1，启用 2.2s 就绪预算；慢源先回可轮询的
    # 占位媒体清单，后台同一单飞继续抓取。只转发原 query 会漏掉这套恢复机制。
    if (_client_of(request).kind == clientmod.IOS
            and request.query_params.get("from") == "mr"):
        scope = dict(request.scope)
        scope["path"] = f"{ONLINE_PREFIX}/{mg}/main.m3u8"
        main_query = {"line": _pl or "", "index": str(idx0), "ph": "1"}
        for key in ("start", "phwait"):
            value = request.query_params.get(key)
            if value:
                main_query[key] = value
        scope["query_string"] = urllib.parse.urlencode(main_query).encode()
        return await hls_main(mg, Request(scope))
    # direct/mp4 取流失败回跳入口：直接给占位 master，不再枚举可能同样失效的线路
    if request.query_params.get("ph") == "1":
        return _placeholder_master_response(idx0, mg, request)
    # 榜单片可能尚未绑定：确保后台绑定任务已启动，但 preset【绝不长时间等待】
    #（搜索最坏 25s，会先撞上客户端~3s 首字节超时，导致连占位都拿不到）。仅极短
    # 等一下，未就绪立刻回占位 master，由 main(phwait) 继续等待并自动切正片。
    _cg = chart_guid_by_media(mg)
    if _cg and not store.resolve_media_guid(mg):
        start_resolve_chart(_cg)
    picked = _pick_episode(mg, request)
    if not picked:
        return _placeholder_master_response(idx0, mg, request)
    # 起播即跳过已知坏线（用户显式选线除外）
    picked = _dodge_known_bad(picked, request)
    # 注意：此处不 await _resolve_if_needed —— preset 只输出线路变体菜单，
    # 播放页/跳转/专有解码延迟到该线路被选中取 main 时再做，避免拖慢首屏。
    # play/play 选定线路后会带 line/index；此时只输出该线路，避免与清晰度菜单重复
    explicit_line = request.query_params.get("line")
    # 普通库片（非榜单、非手动选线）：后台按片名补齐全网同名 CMS 线路，使线路菜单
    # 与热门库一样完整、名称规范。非阻塞，本次先用既有线路秒播，下次取菜单即完整。
    if not explicit_line:
        try:
            _og = picked.get("online_guid") or store.online_guid_by_media(mg)
            if _og:
                start_fill_lines(_og)
        except Exception:
            pass
    # 用户手动指定 PanSou 高清线：只输出这一条（真正搜索+转存延迟到拉占位分片时）。
    if explicit_line == PANSOU_LINE:
        # 意图已在函数入口（picked 早退之前）登记；此处直接输出网盘单变体。
        targets = [_pansou_manual_target(
            int(request.query_params.get("index", 0) or 0))]
    elif explicit_line:
        # _pick_episode 已按 line/index 解析出该线路完整 target（含
        # redirect/resolve/xsrc 标志）。App/Flutter 起播的 302 总会带显式 line，
        # 若只回这一条，播放器线路菜单就只有当前线、也没有网盘高清线。因此枚举该
        # 片全部 CMS 线路（选中线置顶），与不带 line 时一致；真正解析仍推迟到取
        # 该线 main 时。
        all_t = [t for t in store.target_lines(picked)
                 if t.get("line") != explicit_line]
        targets = [picked] + all_t
    else:
        targets = store.target_lines(picked)
    # 菜单末尾【全局】追加一条“网盘高清（PanSou）”手动线（完整版且启用时）。
    # 任何起播入口（App/Flutter 带显式 line、网页不带 line）都要加，保证所有线路菜单
    # 都能看到它。它不进全局搜索、不参与测速、不自动触发，只有用户手动切到它才转存。
    if not any(t.get("_pansou_manual") for t in targets) and _pansou_available():
        targets.append(_pansou_manual_target(int(picked.get("index", 0) or 0)))
    # 起播速度优先：preset 只枚举候选线路，不在关键路径解析播放页/302/专有解码，
    # 那些动作延迟到该线路真正被选中取 main 时才做。
    hls_targets = []
    # 任何可按需解析的专有直链（小雅网盘 / JS / 加固等）都要进菜单，死活在 main 探测
    _SPECIAL = ("catv" + "od", "dr" + "py", "gu" + "ard")

    def _need_resolve(t: dict) -> bool:
        return bool(t.get("xsrc")) or any(t.get(k) for k in _SPECIAL)

    # 显式指定线路（App/Flutter 经 stream 302 起播）：master 只输出【该选中线】单变体
    # （网盘手切线另加），复刻 v0.2.17。否则 iOS 原生播放器会按 master 里的变体顺序
    # 串行预取每一条 main.m3u8，慢线(2.5~6s/条)累计成“加载半天”。App 的线路切换菜单
    # 来自 stream/play 的 qualities，用户切线时会带新 line 重新请求，不依赖这里多变体；
    # 其余线路仍由下方 _warm_preset_lines 在后台并发建热，切线时命中缓存。
    _explicit_all = targets
    # 自动起播标记：stream 302 / play_link 会带 auto=1（即使同时带默认 line）。
    _auto_start = request.query_params.get("auto") == "1"
    if explicit_line and explicit_line != PANSOU_LINE:
        if _auto_start and _fastest_on() and not picked.get("_fixed_line"):
            # 四端统一“起播瞬间走本片最快线”：单变体优先选海报预热/竞速冠军线
            # （已预建清单→秒播）；无冠军时回落到 302 给的默认线。仍只输出单变体，
            # 避免 iOS/TV 串行预取所有变体。
            # 竞速关闭时必须尊重显式 line：否则点固定线路卡会拿到旧冠军线清单，
            # 画面/分片来自另一条线，而线路菜单仍高亮点选的那条。
            _fast = remembered_fast_line(picked)
            _sel = None
            if _fast:
                _sel = next((t for t in targets if t.get("line") == _fast
                             and not _line_is_bad(t)), None)
            if _sel is None:
                _sel = next((t for t in targets if t.get("line") == explicit_line),
                            picked)
        else:
            _sel = next((t for t in targets if t.get("line") == explicit_line), picked)
        targets = [_sel]
    for t in targets:
        if t.get("m3u8") or re.search(r"\.(m3u8|mp4)(\?|$)", t.get("url", ""), re.I) \
                or t.get("resolve") or t.get("redirect") or _need_resolve(t):
            hls_targets.append(t)
    if not hls_targets:
        return _placeholder_master_response(idx0, mg, request)
    # 显式线单变体时，仍在后台并发预热该片全部普通 CMS 线（供线路菜单切线秒切），
    # 但不把它们写进本次 master，避免播放器串行预取拖慢首帧。
    if explicit_line and explicit_line != PANSOU_LINE:
        _warm_all = []
        for t in _explicit_all:
            if (t.get("m3u8") or re.search(r"\.m3u8(\?|$)", str(t.get("url") or ""), re.I)) \
                    and not t.get("_pansou_manual") and not t.get("xsrc") \
                    and not any(t.get(k) for k in _SPECIAL) \
                    and t.get("line") != explicit_line:
                _warm_all.append(t)
        if _warm_all:
            _warm_preset_lines(mg, _warm_all[:_PREWARM_MAX], request)

    # 分辨率探测模块已搁置：线路菜单只显示线路名，不追加分辨率标签。
    idx = int(picked.get("index", 0) or 0)

    # 自动起播：无 line（网页）或带 auto=1（App/TV/iOS 的 302/play_link）。
    # 用户从线路菜单手切（有 line 且无 auto=1）不算自动，严格尊重所选线。
    auto_mode = (_fastest_on() and not picked.get("_fixed_line")
                 and ((not explicit_line) or _auto_start))

    def _is_manual_pansou(t: dict) -> bool:
        return bool(t.get("_pansou_manual")) or t.get("line") == PANSOU_LINE

    # 只按【本片预测/竞速出的最快线】置顶；没有本片数据时保持来源顺序，绝不拿全局
    # 源排名做猜测性重排（源级速度代表不了本片分片 CDN）。
    if auto_mode:
        fast = remembered_fast_line(picked)

        def _auto_key(t):
            return 0 if (fast and t["line"] == fast) else 1
        hls_targets.sort(key=_auto_key)
    else:
        # 手动/菜单模式：网盘直链原画排在在线线之前
        hls_targets.sort(key=lambda t: (
            0 if _pan_match(str(t.get("url") or "")) else 1))
    # 无论如何：手动 PanSou 高清线永远排最后，且不作为自动首选（默认不触发搜索）
    hls_targets.sort(key=lambda t: 1 if _is_manual_pansou(t) else 0)

    def variant_uri(t: dict, is_auto_first: bool = False) -> str:
        q = {"index": idx, "line": t["line"]}
        # 手动 PanSou 线即使排首位也绝不带 auto=1（它必须由用户主动选择才触发搜索）
        if is_auto_first and not _is_manual_pansou(t):
            q["auto"] = "1"
        # 保持 v1.1.0 已验证的 master 相对变体契约，由播放器基于 preset URL
        # 解析到同目录 main；不要再按客户端改写成另一种路径形状。
        return "main.m3u8?" + urllib.parse.urlencode(q)

    # 起播前并发后台预热最可能起播的若干普通 CMS 线，摊平播放器对各变体串行预取
    # main 的累计冷抓耗时（实测无预热时 20 条串行 4s+，是“起播慢”的主因）。
    _warm_preset_lines(mg, hls_targets, request)

    if len(hls_targets) == 1:
        # 单线路：同样带 NAME，飞牛播放器才会在“线路”菜单里显示这一条；否则菜单为空。
        _only = hls_targets[0]
        _oname = _line_display_name(_only).replace('"', '')
        master = ("#EXTM3U\n#EXT-X-VERSION:3\n"
                  f'#EXT-X-STREAM-INF:BANDWIDTH=2000000,PROGRAM-ID=1,NAME="{_oname}"\n'
                  f"{variant_uri(_only, auto_mode)}\n")
    else:
        # 多线路：无 RESOLUTION 的变体，飞牛 HLS 播放器呈现为可切换「线路」
        out = ["#EXTM3U", "#EXT-X-VERSION:3"]
        # PanSou 变体给极低码率（自适应码率不会自动选它，只能靠用户按名称手动切）；
        # 普通 CMS 线给递增码率并避开 1，二者不冲突。
        for i, t in enumerate(hls_targets):
            name = _line_display_name(t)
            if _is_manual_pansou(t):
                bw = 1
            else:
                bw = 1_000_000 + i * 100_000
            # NAME 供支持的播放器显示线路名；BANDWIDTH 差异化避免变体被合并
            out.append(f'#EXT-X-STREAM-INF:BANDWIDTH={bw},'
                       f'PROGRAM-ID=1,NAME="{name}"')
            # 仅首个（自动起播）变体带 auto=1
            out.append(variant_uri(t, auto_mode and i == 0))
        master = "\n".join(out) + "\n"
    return _m3u8_resp(master, request)


_PROVIDER_CN = {
    "baofeng": "暴风", "ffzy": "非凡", "lzi": "量子", "wujin": "无尽",
    "youku": "优酷", "guangsu": "光速", "ruyi": "如意", "jisu": "极速",
    "xinlang": "新狼", "dytt": "电影天堂", "s360": "360",
    "builtin-xiaoya": XIAOYA_LABEL,
    "danmaku-burn": "弹幕版",
}
_GROUP_CN = {"m3u8": "主线路", "yun": "云播", "ff": "非凡", "uk": "优酷",
             "gs": "光速", "bf": "暴风", "lz": "量子"}


def _provider_display(provider: str) -> str:
    """资源站 id → 播放器里显示的名字。

    优先用 line_names 里配置的线路别名（仅影响播放器线路菜单显示名，不改变
    资源站名称与媒体库标题），其次用用户在资源站里设置的名称（自定义源 id
    形如 custom_xxxx，否则会直接露出技术 id，见 issue #6），再回退内置中文名表，
    最后才用原始 id。"""
    try:
        alias = (config.get().get("line_names") or {}).get(provider)
        if isinstance(alias, str) and alias.strip():
            return alias.strip()
    except Exception:
        pass
    try:
        s = next((x for x in config.all_sources() if x.get("id") == provider), None)
        if s and str(s.get("name") or "").strip():
            return str(s["name"]).strip()
    except Exception:
        pass
    return _PROVIDER_CN.get(provider, provider)


def _friendly_line(key: str) -> str:
    """把 'provider::组名' 转成好认的线路名，如 baofeng::bfzym3u8 -> 暴风。"""
    provider, _, group = key.partition("::")
    pcn = _provider_display(provider)
    if not group:
        return pcn
    if group in _GROUP_CN:
        return f"{pcn}·{_GROUP_CN[group]}"
    # guard-/spider-/drpy- 等技术源：组名常是中文（如 🐻剧圈┃多线），取 ┃| 前可读部分
    if re.match(r"(guard|spider|drpy)-", provider, re.I):
        nice = re.sub(r"[┃|].*$", "", group).strip()
        nice = re.sub(r"^[\s\U0001F000-\U0001FAFF☀-➿]+", "", nice)
        if nice and not re.fullmatch(r"[A-Za-z0-9_-]+", nice):
            return nice
    stem = group
    for suf in ("zym3u8", "m3u8", "yun"):
        if stem.endswith(suf):
            stem = stem[:-len(suf)]
            break
    stem = stem.upper() if stem.isascii() and stem else ""
    return f"{pcn}·{stem}" if stem else pcn


def _line_display_name(t: dict) -> str:
    """播放器线路菜单显示名：网盘线路加 ☁网盘名 前缀，便于区分高质量网盘资源。

    网盘线的来源多为 guard-Xxx 这类技术源名，直接展示不友好；改用线路组名里
    的中文可读部分（去掉 ┃多线 等装饰与 emoji 源前缀）。"""
    line = t.get("line", "")
    url = str(t.get("url") or "")
    if t.get("_pansou_manual") or line == PANSOU_LINE:
        return PANSOU_LABEL
    pv = _pan_match(url) if url else None
    if pv is not None:
        tag = pv.get("name", "网盘").replace("网盘", "")
        group = line.split("::", 1)[1] if "::" in line else ""
        nice = re.sub(r"[┃|].*$", "", group).strip(" 🐌🍓🐻🍉🛡️")
        # 去掉常见纯英文技术源尾巴
        nice = re.sub(r"(guard-|spider-|drpy-)", "", nice, flags=re.I).strip()
        return f"☁{tag} {nice}".strip() if nice else f"☁{tag} 网盘"
    return _friendly_line(line)


def _is_media_playlist(text: str) -> bool:
    return "#EXTINF" in text or "#EXT-X-TARGETDURATION" in text


def _playlist_has_segment(text: str) -> bool:
    """改写后的媒体清单是否真的含至少一条可播分片/子清单 URI。

    上游冷启动可能回 200 但体为空、只有 #EXT 头、是 JSON 错误页或广告过滤后
    不剩任何分片——这种“200 空清单”会让播放器无分片可拉、直接判播放失败。"""
    if not text or not _is_media_playlist(text):
        return False
    for raw in text.splitlines():
        s = raw.strip()
        if s and not s.startswith("#"):
            return True
    return False


def _first_variant(text: str, base: str) -> str | None:
    """从 master 播放列表里取第一个变体（子 m3u8）的绝对地址。"""
    uri = None
    for raw in text.splitlines():
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        uri = s
        break
    if not uri:
        return None
    return urllib.parse.urljoin(base, uri)


async def _fetch_playlist(request: Request, url: str, headers: dict,
                          tries: int = 3, timeout: float = 15.0):
    """抓取并跟随嵌套 master，返回最终媒体列表文本与其基准 URL。失败返回 (None,url)。"""
    # 网盘播放代理首次需转存+实时换链，给更宽裕的超时
    if "/v/api/ext/pan/" in url and timeout <= 15.0:
        timeout = 45.0
    cur, text = url, None
    for _ in range(4):
        try:
            r = await ext_get_retry(request, cur, headers, tries=tries, timeout=15.0)
        except Exception:
            return None, cur
        if r.status_code != 200:
            return None, cur
        text = r.text
        if _is_media_playlist(text):
            break
        nxt = _first_variant(text, cur)
        if not nxt or nxt == cur:
            break
        cur = nxt
    return text, cur


def _cached_sibling_playlist(picked: dict, *, prefer: str | None = None):
    """同片同集已预建好的【真实】播放清单（不现场抓上游）。

    自动起播时，点击 URL 携带的 auto=1 线可能与后台补线后重新选出的冠军线名字不一致
    （catalog 片目录首屏用不带源前缀的线名，补线聚合后变成 源::线），导致按精确键
    取清单 miss、白等 2.4s 冷抓甚至回占位。这里允许在【同一片同一集】范围内复用任一
    仍新鲜、确有分片的清单先秒播，线路菜单里各线仍可手动切。prefer 给定时优先它。
    仅用于 auto 起播，不影响用户显式选线。"""
    og = picked.get("online_guid", "")
    idx = int(picked.get("index", 0) or 0)
    if not og:
        return None
    now = time.time()
    prefix = f"{og}|"
    suffix = f"|{idx}"
    best = None
    pref = None
    for key, (ts, body) in list(_PLAYLIST_CACHE.items()):
        if not key.startswith(prefix) or not key.endswith(suffix):
            continue
        if now - ts >= _PLAYLIST_TTL:
            continue
        if body is None or body is _NOT_HLS or not _playlist_has_segment(body):
            continue
        if "_placeholder/" in body[:400]:
            continue
        line = key[len(prefix):-len(suffix)] if len(key) > len(prefix) + len(suffix) else ""
        if prefer and line == prefer:
            pref = body
        elif best is None:
            best = body
    return pref if pref is not None else best


@app.get(f"{ONLINE_PREFIX}/{{mg}}/main.m3u8")
async def hls_main(mg: str, request: Request):
    # 冷起播逐阶段打点：只在总耗时 >= 800ms 时落一行，冷 main 的耗时分布靠它取证。
    _t0 = time.time()
    resp = await _hls_main_impl(mg, request)
    _ms = int((time.time() - _t0) * 1000)
    if _ms >= 800:
        _marks = getattr(request.state, "_main_marks", None) or []
        _log.info("main slow mg=%s ms=%d status=%s line=%s phases=%s",
                  mg, _ms, getattr(resp, "status_code", 0),
                  (getattr(request.state, "_play_line", "") or ""),
                  " ".join("%s=%d" % (n, v) for n, v in _marks) or "-")
    return resp


async def _hls_main_impl(mg: str, request: Request):
    phwait = request.query_params.get("phwait") == "1"
    picked = None
    _req_t0 = time.time()
    _marks: list = []
    setattr(request.state, "_main_marks", _marks)

    def _mark(name: str) -> None:
        try:
            _marks.append((name, int((time.time() - _req_t0) * 1000)))
        except Exception:
            pass
    # 首次 main 的总预算（低于客户端 ~3s 起播超时）：榜单【绑定等待】也必须算进这个
    # 总预算，否则冷榜单片“绑定等待 + 抓清单”两段叠加会顶过 3s（实测 3.3~3.6s），
    # 客户端在首个 main 返回前就判超时；海量库已绑定无此段故秒播。绑定没完成先回
    # 直播式占位（200），后台单飞继续绑定，播放器按短占位分片快速重拉 main 即转正。
    def _budget_left(floor: float = 0.6) -> float:
        return max(floor, _MAIN_SLOW_BUDGET - (time.time() - _req_t0))

    # 占位自修复通道：preset 尚未拿到任何线路时让播放器进入占位，本端点负责等待
    # 后台绑定/找线；期间一律回占位 HLS（200），绝不返回 4xx/5xx 锁死菜单。
    if phwait:
        # 网盘线 dead：先在播放画面烧字提示"网盘分享已失效，已切换在线线路"数秒，
        # 窗口过后放行下方正常选线回退在线 CMS——明确告知而非静默回退。
        if _pansou_dead_msg_active(mg):
            return _placeholder_playlist_response(mg, request=request)
        # 网盘 dead 提示窗口过后：按底层影片 og 回退在线 CMS（绕过死的网盘 target），
        # 实现"已切换在线线路"。picked 置为 CMS 目标后，下方 _pick_episode 不再覆盖。
        _cms_fb = _pansou_dead_cms_target(mg, request)
        if _cms_fb is not None:
            picked = _cms_fb
            request.state._failover_picked = picked
            request.state._play_mg = mg
        og = chart_guid_by_media(mg)
        # mg 本身是 chart guid（媒体库直进）时，绑定记录挂在其 media guid 上
        mg_eff = media_guid(og) if (og and og == mg) else mg
        already = store.resolve_media_guid(mg) or (
            og and og == mg and store.resolve_media_guid(mg_eff))
        if og and not already:
            # 播放页即时绑定：不限流（信号量只限制浏览预取）。冷却已过即重新解析：
            # 快源未命中 45s 后可重试（慢源可能已就绪），dead(全无源) 10 分钟后再试。
            force = _chart_cooldown_left(og) <= 0
            start_resolve_chart(og, force=force)
            # 复刻 v0.2.17：普通榜单片这里【同步等绑定完成】（其内部聚合有 25s 上限，
            # 外层用 8s 硬顶仅防永久挂死），不再用 2.4s 提前回占位——绑定后紧接着的
            # 竞速+建清单一次返回真片，正是 0.2.17 秒播体验的来源。
            try:
                await asyncio.wait_for(resolve_chart(og, force=force), timeout=8.0)
            except Exception:
                pass
        if not (_pick_episode(mg, request)
                or (og == mg and _pick_episode(mg_eff, request))):
            # 非榜单片也给一次后台按片名找线机会（由 preset/点击侧已触发则复用）。
            # 始终回【直播式】占位（无 ENDLIST，播放器持续重拉不报错）。
            return _placeholder_playlist_response(mg, request=request)
        # 已绑定：落入正常流程（继续按下面的 query 决定线路；phwait 不指定具体线，
        # 走默认/竞速），播放真实清单。

    explicit_line = request.query_params.get("line")

    # ===== 手切网盘线：即便该片尚未绑定任何 CMS 线路（picked 为空）也要能 arm =====
    # 网盘线不依赖 CMS 绑定（自己按片名搜索+转存）。此前这里先做 _pick_episode 为空就
    # 提前回占位，导致未绑定时网盘意图虽在 preset 登记了、main 却永远 arm 不起来。
    if explicit_line == PANSOU_LINE and _pansou_is_user_pick(mg):
        _base = store.resolve_media_guid(mg)
        _ttitle = ((_base or {}).get("title") or (_base or {}).get("ep_title")
                   or _title_for_media(mg))
        # 标题库/绑定里都还拿不到片名（刚搜索、尚未点进详情绑定，或重启后纯 mg）：
        # 无法按片名搜网盘，先回占位；播放器随后的 play/play（App，带绑定）或重拉
        # main（绑定完成后）会带片名重新 arm。绝不拿空关键词去搜。
        _pidx = int(request.query_params.get(
            "index", (_base or {}).get("index", 0)) or 0)
        if _pansou_manual_state(mg) != "ready":
            if _ttitle:
                _pansou_manual_arm(mg, _ttitle, _pidx)
            return _placeholder_playlist_response(mg, request=request)
        _snap = _PANSOU_MAN_SNAP.get(mg)
        if _snap:
            picked = dict(_snap, index=_pidx)
            request.state._failover_picked = picked
            request.state._play_mg = mg

    failed_g = await _await_pending_chart(mg)
    if not picked:
        picked = _pick_episode(mg, request)
    if picked:
        setattr(request.state, "_play_line", str(picked.get("line") or ""))
        _mark("picked")
    if not picked:
        # v0.2.42：普通 main 不再用无限占位掩盖“未找到片源”；
        # 只有显式 phwait 的准备通道保留占位。
        if failed_g:
            return Response("暂无可用在线片源", status_code=503)
        return Response("not found", status_code=404)

    # 线路健康探测 + 自动选最快线
    explicit_line = request.query_params.get("line")
    # v0.2.42：只有网页自动起播（无显式 line）才竞速；App/iOS 经 media_range
    # 带来默认 line + auto=1 时直接用该线，不再为每条候选等待 gather 完成。
    auto_play = request.query_params.get("auto") == "1" and not explicit_line
    request.state._play_mg = mg  # 供探测复用播放列表构建、填充缓存

    # ===== 手动 PanSou 高清线：必须有真实手切意图才搜索/转存 =====
    # PanSou 变体 BANDWIDTH=1 最低，自适应码率不会选它；但播放器【打开线路菜单】或
    # 【上一部选过网盘、切下一部时残留 line】也会直接请求网盘 main。这些都不是手切：
    # 只有经 preset?line=PanSou（web/TV 菜单手点）或 play/play 网盘 bitrate（App）置过
    # 意图才算。无意图时【绝不 arm/转存】，直接回落该片默认最快 CMS 线，保证网盘永不作
    # 默认、永不拖慢换片起播。
    if explicit_line == PANSOU_LINE and not _pansou_is_user_pick(mg):
        base0 = store.resolve_media_guid(mg)
        if base0:
            try:
                didx0 = int(request.query_params.get(
                    "index", base0.get("index", 0)) or 0)
            except ValueError:
                didx0 = int(base0.get("index", 0) or 0)
            def_line0 = store.best_line(base0["online_guid"])
            if def_line0 and def_line0 != PANSOU_LINE:
                rt0 = store.resolve_episode(base0["online_guid"], def_line0, didx0)
                if rt0:
                    picked = dict(rt0, online_guid=base0["online_guid"],
                                  kind=base0.get("kind", "title"))
                    explicit_line = picked.get("line")
                    auto_play = True

    if explicit_line == PANSOU_LINE or (
            phwait and _pansou_is_user_pick(mg)
            and _pansou_manual_state(mg) != "dead"):
        # phwait 转正通道：/direct 等转存超时回占位后，播放器重拉 main 不带 line
        # 参数，也要能接住就绪的网盘转存（就绪即播，不浪费已成功的转存）。dead 由
        # 上方 phwait 的提示/CMS 回退处理，这里不重复接管。
        base = store.resolve_media_guid(mg)
        title = (base or {}).get("title") or (base or {}).get("ep_title") or ""
        pidx = int(request.query_params.get("index", (base or {}).get("index", 0)) or 0)
        st = _pansou_manual_state(mg)
        if st != "ready":
            # 仅待命、记录片名，绝不在这里搜索/转存（main 会被菜单预取）。
            # 真正触发发生在用户切到该线、播放器拉占位分片时（placeholder kick）。
            _pansou_manual_arm(mg, title, pidx)
            return _placeholder_playlist_response(mg, request=request)
        snap = _PANSOU_MAN_SNAP.get(mg)
        if not snap:
            return _placeholder_playlist_response(mg, request=request)
        picked = dict(snap, index=pidx)
        request.state._failover_picked = picked
        request.state._play_mg = mg
        # 走正常管道：回环抓取（转码档会把夸克 CDN 分片改写成经本代理 /seg，
        # 自动注入 Cookie；裸连 CDN 会 412）。若解析为 mp4 原画(_NOT_HLS)再 302。
        # 新转存的大文件夸克首次生成转码清单可能很慢（>10s），绝不能让 main 一直挂着
        # 顶过客户端~3s 超时：给 2.4s 预算，超时先回占位，并后台继续建清单，下次轮询秒回。
        async def _build_pan():
            try:
                return await _get_playlist_cached(mg, picked, request)
            except Exception:
                return None
        try:
            body = await asyncio.wait_for(
                asyncio.shield(_build_pan()), timeout=_MAIN_SLOW_BUDGET)
        except asyncio.TimeoutError:
            return _placeholder_playlist_response(mg, request=request)
        if body and (body is _NOT_HLS or _playlist_has_segment(body)):
            if body is _NOT_HLS:
                # 网盘直链 MP4：走 /direct 取新鲜签名直链 302（阿里/UC 免 NAS 中转），
                # 而非 picked 的中转端点；此时转存已就绪，/direct 即 302，不会循环。
                _dqp = urllib.parse.urlencode({"line": PANSOU_LINE, "index": pidx})
                return RedirectResponse(f"{ONLINE_PREFIX}/{mg}/direct?{_dqp}",
                                        status_code=302,
                                        headers={"Cache-Control": "no-store"})
            return _m3u8_resp(body, request, {"Cache-Control": "no-cache"})
        # 抓取瞬间失败/空清单：回占位等下次轮询，不弹错误锁菜单
        return _placeholder_playlist_response(mg, request=request)

    # 起播即跳过已知坏线（用户显式选线除外），避免无谓探测延迟
    picked = _dodge_known_bad(picked, request)

    # 社区 v0.0.2.16 的 iOS from=mr 完整路径：只给真实清单 2.2s 就绪预算。
    # stream/list、stream 和 media/range 已启动的同一 _PLAYLIST_FUT 会被复用；
    # 超时绝不取消它，而是返回占位媒体清单，让 fncache/播放器继续轮询。
    if (request.query_params.get("ph") == "1"
            and _client_of(request).kind == clientmod.IOS):
        _warm_playlist(mg, picked, request)
        try:
            body = await asyncio.wait_for(
                asyncio.shield(_get_playlist_cached(mg, picked, request)),
                timeout=_IOS_READY_BUDGET)
        except asyncio.TimeoutError:
            return _placeholder_playlist_response(mg, request=request)
        except Exception:
            body = None
        if (body is not None and body is not _NOT_HLS
                and _playlist_has_segment(body)):
            return _m3u8_resp(body, request, {"Cache-Control": "no-cache"})

    async def _serve_normal(_p: dict):
        _mark("serve")
        # 【自动起播秒播快路径】auto 起播时，先看本片本片是否已有预建好的真实清单：
        # 优先用预测/竞速冠军线；键错位（补线改名）时退而复用同片任一新鲜清单，直接秒播，
        # 不做任何上游竞速/抓取。用户显式选线(auto_play=False)绝不走这里。
        # 【播放中静默换更快线】auto 起播且当前线真实播放持续慢、同片另一条线
        # 明显更快（seg 端点实时分片测速判定）：播放器周期重拉 main 时直接返回更快线
        # 已建好的清单，不打断当前播放、只让后续分片走快线；带冷却防抖。手动选线不走。
        if auto_play and _fastest_on() and not _p.get("_fixed_line") \
                and not _is_slow_line(_p):
            try:
                _faster = linepredict.pick_faster_line(
                    _p.get("online_guid", ""), int(_p.get("index", 0) or 0),
                    _p.get("line", ""))
                if _faster and _faster != _p.get("line"):
                    _fp = next((c for c in _episode_candidates(_p)
                                if c.get("line") == _faster and not _line_is_bad(c)
                                and not _is_pansou_line_name(_faster)), None)
                    if _fp is not None:
                        _fbc = _PLAYLIST_CACHE.get(_playlist_cache_key(_fp))
                        if (_fbc and _fbc[1] and _fbc[1] is not _NOT_HLS
                                and _playlist_has_segment(_fbc[1])
                                and "_placeholder/" not in _fbc[1][:400]):
                            _log.info("播放中检测到慢线，静默切换 %s -> %s",
                                      _p.get("line"), _faster)
                            return _m3u8_resp(_fbc[1], request,
                                              {"Cache-Control": "no-cache"})
            except Exception:
                pass
        if auto_play and _fastest_on() and not _p.get("_fixed_line"):
            _fast = remembered_fast_line(_p)
            _ready = _cached_sibling_playlist(_p, prefer=_fast)
            if _ready is not None:
                return _m3u8_resp(_ready, request, {"Cache-Control": "no-cache"})
        # 线路健康探测 + 自动选最快线（含为胜者建清单，可能耗时）：必须在总预算内，
        # 否则自动竞速慢源时首个 main 仍可能超过客户端~3s 超时。
        if _autofail_on():
            _p = await _ensure_playable(_p, request, auto=auto_play)
            _mark("probe")
            # 若自动换到了别的线路，后续 _pick_episode 仍按 query 的旧线解析；用换好的目标
            request.state._failover_picked = _p

        # Python 蜘蛛线：url 只是站点 vid，必须先解析成真实直链再抓清单，
        # 否则 Web 播放器只会拿到占位分片无限转圈（占位自愈只该用于后台解析中的线）。
        if not await _resolve_pyspider_line(_p):
            _mark_line_bad(_p)
            if _p.get("_fixed_line"):
                return Response("该线路暂不可用（Python 源解析失败）", status_code=503,
                                headers={"Retry-After": "3",
                                         "Access-Control-Allow-Origin": "*"})
            return Response("fetch fail upstream", status_code=502)
        _PY_LINE_WAIT.pop((mg, str(_p.get("line") or "")), None)
        body = await _get_playlist_cached(mg, _p, request)
        _mark("playlist")
        if body is not None and body is not _NOT_HLS and not _playlist_has_segment(body):
            # 200 空/畸形清单（上游冷返回、广告过滤后无分片等）：等同抓流失败处理，
            # 避免播放器拿到无分片清单直接判“播放失败”。
            _log.info("清单无分片，按抓流失败处理: %s", _p.get("line"))
            body = None
        if body is None:
            # 当前线抓取失败：记忆并自动换一条已探测可用的线路重试一次。
            # 固定线路卡绝不换线：否则画面来自另一条线，线路菜单却仍高亮点选线。
            if _autofail_on() and not _p.get("_fixed_line"):
                _mark_line_bad(_p)
                alt = await _find_playable(_p, request, skip_current=True)
                if alt is not None:
                    _log.info("播放列表抓取失败，自动换线 %s -> %s",
                              _p.get("line"), alt.get("line"))
                    _p = alt
                    request.state._failover_picked = alt
                    body = await _get_playlist_cached(mg, _p, request)
        if body is None and _p.get("pan_error"):
            # 网盘线路无法转存（后台未登录该网盘 / 该家尚未适配）：把真实原因交给
            # 播放器，而不是回占位分片让用户无限转圈，也不是含糊的“线路不可用”。
            _log.info("网盘线路播放失败 line=%s err=%s",
                      _p.get("line"), _p.get("pan_error"))
            return Response(f"该线路是网盘资源：{_p['pan_error']}",
                            status_code=503,
                            headers={"Retry-After": "5",
                                     "Access-Control-Allow-Origin": "*"})
        if body is None:
            # v0.2.42：普通 CMS 抓流失败直接报错，不返回假 HLS 造成无限占位；
            if _is_pyspider_line(_p):
                # 蜘蛛线直链抓不到（CDN 拒绝/超时）：明确失败或换线，绝不再回占位
                # 让播放器无限转圈。固定线遵守「不静默换线」，直接报错给用户看。
                _log.info("Python 蜘蛛线直链不可用: %s", _p.get("line"))
                _mark_line_bad(_p)
                if _p.get("_fixed_line"):
                    return Response("该线路暂不可用（Python 源直链抓取失败）",
                                    status_code=503,
                                    headers={"Retry-After": "5",
                                             "Access-Control-Allow-Origin": "*"})
                # 是否换线仍交给 v0.2.42 的 _autofail_on 语义，不在这里另开一套。
                if _autofail_on():
                    alt = await _find_playable(_p, request, skip_current=True)
                    if alt is not None:
                        _p = alt
                        request.state._failover_picked = alt
                        body = await _get_playlist_cached(mg, _p, request)
                if body is None:
                    return Response("fetch fail upstream", status_code=502)
            # 加固/爬虫等慢源仍保留占位自愈通道。
            if _is_slow_line(_p):
                return _placeholder_playlist_response(mg, request=request)
            if _is_hongguo_line(_p):
                # 上游瞬时 5xx：可重试而非锁死（App/Web 均按 Retry-After 重拉）。
                return Response("红果上游暂不可用，重试中", status_code=503,
                                headers={"Retry-After": "2",
                                         "Access-Control-Allow-Origin": "*"})
            return Response("fetch fail upstream", status_code=502)
        if body is _NOT_HLS:
            # 预判为 HLS、解析后实为 mp4：302 到直链代理（direct 复用已解析结果）
            q = urllib.parse.urlencode({"line": _p["line"], "index": _p["index"]})
            return RedirectResponse(f"{ONLINE_PREFIX}/{mg}/direct?{q}", status_code=302)
        # 清单活、分片死（如某源 CDN 删流）：验首片失败则标坏线 + 后台按片名全网回源。
        if _autofail_on() and not await _verify_rewritten_first_seg(body, request, _p):
            _mark_line_bad(_p)
            if _p.get("_fixed_line"):
                _log.warning("固定线路首分片不可用，保持所选线不自动换线: %s",
                             _p.get("line"))
                return Response("该线路分片暂不可用", status_code=503,
                                headers={"Retry-After": "3",
                                         "Access-Control-Allow-Origin": "*"})
            status = await _resurrect_start(_p, mg)
            if status == "ok":
                alt = _pick_episode(mg, request)
                if alt:
                    body2 = await _get_playlist_cached(mg, alt, request)
                    if body2 and body2 is not _NOT_HLS \
                            and _playlist_has_segment(body2):
                        return _m3u8_resp(body2, request, {"Cache-Control": "no-cache"})
            if status == "fail":
                if _is_hongguo_line(_p):
                    return Response("红果上游暂不可用，重试中", status_code=503,
                                    headers={"Retry-After": "2",
                                             "Access-Control-Allow-Origin": "*"})
                return Response("暂无可播线路（该源分片已失效，且未找到其他可用源）",
                                status_code=502)
            if _is_slow_line(_p):
                return _placeholder_playlist_response(mg, request=request)
            # v0.2.42 running：让客户端 3 秒后重试，不返回占位视频。
            return Response("正在为你寻找可用线路…", status_code=503,
                            headers={"Retry-After": "3",
                                     "Access-Control-Allow-Origin": "*"})
        _sk = sourcehealth.source_key_of(_p.get("line"), _p)
        if _sk:
            sourcehealth.record(_sk, True)
        if (_client_of(request).label == "Web"
                and "#EXT-X-ENDLIST" not in (body or "")
                and _is_hongguo_line(_p)):
            # Web 不容忍渐进残清单：先回直播式占位（播放器周期重拉不报错），
            # 后台 job 补全后下一次 main 命中全清单转正。App 路径维持现状。
            _hg_full_job(mg, _p, request)
            return _placeholder_playlist_response(mg, request=request)
        return _m3u8_resp(body, request, {"Cache-Control": "no-cache"})

    # 起播策略（复刻 v0.2.17 的秒播语义）：
    #  - 普通 CMS 直链：【同步等到真清单】，竞速 gather 各候选(单条≤4s)、胜者当场建清单，
    #    main 一次返回正片，尽量不提前回占位（这正是 0.2.17 “快且稳”的关键）。给 8s 宽
    #    预算：覆盖一轮竞速+建清单，仅在极端卡死时才兜底占位，避免早期 3.5s 截断导致大量
    #    本可一次出片的请求退化为“占位→轮询”，引入额外往返与不稳定。
    #  - 仅加固/爬虫/drpy/专有解码/小雅这类十几秒的慢源：短预算到点先回占位、后台自愈，
    #    播放器周期重拉转正片（全功能版相对公开 0.2.17 必须保留的兜底）。
    slow_source = _is_slow_line(picked)
    if not slow_source:
        # v0.2.42：普通 CMS 每次 main 独立执行。不要在外层再做单飞合并，
        # 否则前一次探测卡住时，后续重试全部挂在同一个 _serve_normal 上。
        return await _serve_normal(picked)
    # 仅慢源保留单飞与短预算自愈，避免后台重复启动昂贵转存/爬虫任务。
    bk = f"{mg}|{picked.get('line')}|{picked.get('index', 0)}"
    fut = _MAIN_SERVE_FUT.get(bk)
    if fut is None:
        fut = asyncio.ensure_future(_serve_normal(picked))
        _MAIN_SERVE_FUT[bk] = fut
        fut.add_done_callback(lambda _f: _MAIN_SERVE_FUT.pop(bk, None))
    try:
        return await asyncio.wait_for(asyncio.shield(fut),
                                      timeout=_budget_left(floor=0.2))
    except asyncio.TimeoutError:
        return _placeholder_playlist_response(mg, request=request)


def _cors_preflight() -> Response:
    """播放路径的 CORS 预检：移动/TV 等跨域客户端在拉 m3u8/seg/key 前可能先发
    OPTIONS。必须由本服务直接应答标准 CORS 头，不能兜底透传给官方后端（后者不带
    CORS 头，会导致客户端判定跨域失败、报 http error）。"""
    return Response(status_code=204, headers={
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
        "Access-Control-Allow-Headers": "*",
        "Access-Control-Max-Age": "3600",
        "Content-Length": "0",
    })


@app.options(f"{ONLINE_PREFIX}/{{rest:path}}")
async def hls_cors_preflight(rest: str):
    return _cors_preflight()


# ---- 线路未就绪占位视频（保持播放器存活、线路菜单可切，不弹“播放出错”）----
_PH_DIR = Path(__file__).resolve().parent / "assets" / "placeholder"
_PH_SEG_TS = "_placeholder/placeholder.ts"
_PH_SEG_DUR = 2.0
_PH_WIN = 3  # 直播式滑动窗口分片数（3×2s≈6s：缩短冷片占位后的转正重拉间隔）


def _placeholder_playlist_response(mg: str = "", live: bool = True,
                                   request: Request = None) -> Response:
    """返回循环提示 HLS（HTTP 200）。飞牛对 4xx/5xx 清单会弹“播放出错”并锁死
    线路菜单；200 的有效 HLS 让播放器停在提示画面、菜单仍可切换。

    用直播式滑动窗口（无 ENDLIST、带 MEDIA-SEQUENCE）：客户端只预取窗口内少数分片
    并周期性重拉 main，后台转存/搜索完成后下一次轮询即可自动切回正片。分片用相对
    路径，相对 /{mg}/main.m3u8 解析为 /{mg}/_placeholder/placeholder.ts。"""
    seq = int(time.time() // int(_PH_SEG_DUR))
    lines = ["#EXTM3U", "#EXT-X-VERSION:3",
             f"#EXT-X-TARGETDURATION:{int(_PH_SEG_DUR)}",
             f"#EXT-X-MEDIA-SEQUENCE:{seq}",
             "#EXT-X-DISCONTINUITY-SEQUENCE:0"]
    for i in range(_PH_WIN):
        lines.append(f"#EXTINF:{_PH_SEG_DUR:.3f},")
        lines.append(f"{_PH_SEG_TS}?n={seq + i}")
    body = "\n".join(lines) + "\n"
    headers = {"Cache-Control": "no-store",
               "Access-Control-Allow-Origin": "*",
               "X-fnmedia-Placeholder": "1"}
    if request is not None:
        # iOS 占位清单同样走统一出口：no-store + Connection close + 末尾换行。
        return _m3u8_resp(body.encode("utf-8"), request, headers)
    return Response(content=body, media_type="application/vnd.apple.mpegurl",
                    headers=headers)


def _placeholder_master_response(idx: int = 0, mg: str = "",
                                 request: Request = None) -> Response:
    """线路未就绪时的【master】占位。返回单变体，其 main 带 phwait=1，
    hls_main 见到该标记会持续返回占位媒体清单（不挑线路、不报 4xx/5xx），后台绑定/
    找线完成后由后续正常请求自动切回正片。保证任何情况下播放器都不弹“播放出错”、
    线路菜单不被锁死。变体与真实 master 一样使用 v1.1.0 的相对路径；
    带 request 时统一返回完整清单，忽略 fncache 的 Range 探测。"""
    q = urllib.parse.urlencode({"index": idx, "phwait": "1"})
    body = ("#EXTM3U\n#EXT-X-VERSION:3\n"
            '#EXT-X-STREAM-INF:BANDWIDTH=1000000,PROGRAM-ID=1,NAME="正在准备线路…"\n'
            f"main.m3u8?{q}\n")
    response = Response(content=body, media_type="application/vnd.apple.mpegurl",
                        headers={"Cache-Control": "no-store",
                                 "Access-Control-Allow-Origin": "*",
                                 "X-fnmedia-Placeholder": "1"})
    if request is not None:
        return _m3u8_resp(response.body, request, dict(response.headers))
    return response


def _segment_response_headers(request: Request, headers, drop=None) -> dict:
    """iOS 分片按社区已验证契约收敛响应头，其它端保持原有透传。"""
    if _client_of(request).kind != clientmod.IOS:
        return _safe_response_headers(headers, drop)
    blocked = {str(k).lower() for k in (drop or set())}
    out = {}
    for name in ("content-type", "content-range", "accept-ranges", "etag"):
        if name not in blocked and headers.get(name):
            out[name] = headers[name]
    out["Access-Control-Allow-Origin"] = "*"
    out["Cache-Control"] = "public, max-age=3600"
    # 新版 iOS mediaserverd 长时间占用分片连接；与社区修复一致，用完即关。
    out["Connection"] = "close"
    return out


# ===== 分片单步预取（#159）：只预取紧跟当前播放位置的下一片 =====
# 约束：内存态、短 TTL、单次取用；失败只记日志，绝不影响当前分片回源路径。
_SEG_PREFETCH_SEM = None  # type: ignore[assignment]
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _seg_prefetch_slots() -> asyncio.Semaphore:
    """预取并发上限（默认 2，可用 FNM_SEG_PREFETCH_CONCURRENCY 调，夹在 1..4）。"""
    global _SEG_PREFETCH_SEM
    if _SEG_PREFETCH_SEM is None:
        try:
            _n = int(os.environ.get("FNM_SEG_PREFETCH_CONCURRENCY", "2") or 2)
        except Exception:
            _n = 2
        _SEG_PREFETCH_SEM = asyncio.Semaphore(max(1, min(4, _n)))
    return _SEG_PREFETCH_SEM


def _seg_src_of(uri: str) -> str:
    """把清单里的一行还原成上游分片 URL（兼容长查询与 iOS 短 .ts 两种形态）。"""
    try:
        parts = urllib.parse.urlsplit(uri)
    except ValueError:
        return ""
    path = parts.path or ""
    qs = urllib.parse.parse_qs(parts.query or "")
    if path.endswith("/seg") and qs.get("u"):
        try:
            return b64d(qs["u"][0])
        except Exception:
            return ""
    if path.endswith(".ts") and "/seg/" in path:
        sid = path.rsplit("/", 1)[-1][:-3]
        hit = hls_short.get_segment(sid)
        if hit:
            try:
                q2 = urllib.parse.parse_qs(hit[2] or "")
            except Exception:
                q2 = {}
            if q2.get("u"):
                try:
                    return b64d(q2["u"][0])
                except Exception:
                    return ""
    return ""


def _seg_chain_urls(body) -> list:
    """按播放顺序抽出清单里的上游分片 URL；非分片行（#EXT 等）跳过。"""
    return [it["u"] for it in _seg_items(body)]


def _seg_items(body) -> list:
    """按播放顺序抽出分片信息：{'u': 上游 URL, 'dec': 加密参数或 None}。

    预取加密分片需要 k/iv，而播放器请求里才带这些参数；清单每一行本身带着完整
    查询串，所以这里一并解析出来，供「清单生成即预取首片」直接使用。
    """
    if not body:
        return []
    try:
        text = (body.decode("utf-8", "ignore") if isinstance(body, (bytes, bytearray))
                else str(body))
    except Exception:
        return []
    out = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        src = _seg_src_of(s)
        if src:
            out.append({"u": src, "dec": _seg_dec_of(s)})
    return out


def _seg_dec_of(uri: str) -> dict | None:
    """从清单行解析 AES-128 参数（dec/k/iv）；明文分片返回 None。"""
    try:
        parts = urllib.parse.urlsplit(uri)
        qs = urllib.parse.parse_qs(parts.query or "")
        if not qs.get("u") and parts.path.endswith(".ts") and "/seg/" in parts.path:
            sid = parts.path.rsplit("/", 1)[-1][:-3]
            hit = hls_short.get_segment(sid)
            if hit:
                qs = urllib.parse.parse_qs(hit[2] or "")
        if (qs.get("dec") or [""])[0] != "1":
            return None
        k = (qs.get("k") or [""])[0]
        iv = (qs.get("iv") or [""])[0]
        if not k or not iv:
            return None
        return {"dec": "1", "k": k, "iv": iv}
    except Exception:
        return None


def _seg_prefetch_response(request: Request, hit) -> Response:
    """用预取字节直接应答：不再回源，头按各端既有契约收敛。"""
    status, src_headers, body = hit
    hs = _segment_response_headers(request, src_headers or {})
    hs.pop("content-length", None)
    if not any(str(k).lower() == "content-type" for k in hs):
        hs["Content-Type"] = "video/mp2t"
    hs["Content-Length"] = str(len(body))
    return Response(content=body, status_code=int(status or 200), headers=hs)


async def _seg_prefetch_task(request: Request, url: str, headers: dict,
                             dec: dict | None = None) -> None:
    """后台拉下一片进内存。所有异常吞掉：预取只是加速，失败等于没做。"""
    try:
        async with _seg_prefetch_slots():
            r = await ext_get_retry(request, url, dict(headers or {}), tries=2,
                                    timeout=15.0)
            try:
                if r.status_code != 200:
                    return
                enc = (r.headers.get("content-encoding") or "identity").lower()
                if enc not in ("", "identity"):
                    return
                body = r.content
            finally:
                await r.aclose()
            _dec = dec or segprefetch.dec_of(url)
            if _dec is None and request.query_params.get("dec") == "1":
                # 只有「播放器要的正是这一片」时才敢用请求里的 k/iv；接力的下一片
                # 必须用它自己登记的参数，否则 iv 不匹配解出垃圾。
                try:
                    _req_src = b64d(request.query_params.get("u", ""))
                except Exception:
                    _req_src = ""
                if _req_src == url:
                    _dec = {"dec": "1",
                            "k": request.query_params.get("k", ""),
                            "iv": request.query_params.get("iv", "")}
            if _dec is None and request.query_params.get("dec") == "1":
                # 加密会话但拿不到这一片自己的 k/iv：宁可不预取，也不能把密文当
                # 明文塞进缓存（命中时会放出无法解码的字节）。
                return
            if _dec:
                # 加密 HLS：只缓存解密后的明文 TS，命中路径与普通分片完全一致。
                try:
                    key = bytes.fromhex(b64d(_dec.get("k", "")))
                    iv = bytes.fromhex(b64d(_dec.get("iv", "")))
                    if len(key) != 16 or len(iv) != 16:
                        return
                    import quality as _quality
                    plain = await _quality._aes_cbc_decrypt(body, key, iv)
                except Exception:
                    return
                if not plain or len(plain) < 188 or plain[0] != 0x47:
                    return
                plain = _quality._repair_pmt_pid(plain)
                body = plain
                hdrs = {"content-type": "video/mp2t",
                        "cache-control": "public, max-age=3600"}
            else:
                hdrs = _safe_response_headers(r.headers, {"content-security-policy"})
                if body[:8] == _PNG_MAGIC:
                    try:
                        import quality as _quality
                        body, _suffix = _quality._unwrap_segment(body)
                    except Exception:
                        return
                    hdrs["content-type"] = "video/mp2t"
            if not body:
                return
            segprefetch.put(url, 200, hdrs, body)
            segprefetch.mark_prefetched()
    except Exception as exc:  # noqa: BLE001
        _log.debug("seg prefetch skip %s %s", type(exc).__name__, url[:80])
    finally:
        segprefetch.end(url)


def _seg_kick_prefetch(request: Request, url: str, headers: dict,
                       dec: dict | None = None) -> None:
    """登记并启动一次预取；同一分片同时只允许一次在飞。"""
    if not url or not segprefetch.try_begin(url):
        return
    try:
        _bg_task(_seg_prefetch_task(request, url, headers, dec))
    except Exception:
        segprefetch.end(url)


def _seg_relay_next(mg: str, request: Request, src_url: str) -> None:
    """命中预取后继续接力预取下一片，避免「命中/回源」交替。"""
    try:
        _pn = None if mg.startswith("pan-") else _pick_episode(mg, request)
        _hn = dict((_pn or {}).get("headers") or {})
        for _k in ("Range", "range"):
            _hn.pop(_k, None)
        _nxt = segprefetch.next_of(src_url)
        if _nxt:
            # 加密参数按「下一片自己的 URL」取：k/iv 每片不同，复用当前片的会解错。
            _seg_kick_prefetch(request, _nxt, _hn, segprefetch.dec_of(_nxt))
    except Exception:
        pass


def _placeholder_ts_response(request: Request = None) -> Response:
    p = _PH_DIR / "placeholder.ts"
    if not p.exists():
        return Response("not found", status_code=404)
    headers = {"Cache-Control": "public, max-age=86400",
               "Access-Control-Allow-Origin": "*"}
    if request is not None and _client_of(request).kind == clientmod.IOS:
        headers["Connection"] = "close"
    return FileResponse(p, media_type="video/mp2t", headers=headers)


@app.get(f"{ONLINE_PREFIX}/{{mg}}/_placeholder/placeholder.ts")
async def placeholder_ts(mg: str, request: Request):
    # 占位分片被播放器拉取：只有该 mg 已为【网盘线待命/进行中】时才触发搜索+转存。
    # 普通慢线/未绑定也用同一个占位分片，但它们从不 arm 网盘状态，故不会误触发。
    # PanSou 变体 BANDWIDTH=1，自适应码率不会选它，能走到这里拉分片即用户手切网盘线。
    try:
        _st = _pansou_manual_state(mg)
        if _st == "need_login":
            # 网盘未登录：直接在播放画面里出登录二维码（烧进 TS 分片）。
            # kick 负责在扫码成功后自动恢复转存；二维码生成失败则回退普通占位。
            _pansou_manual_kick(mg)
            qr = await _pansou_login_qr_png(mg)
            if qr is not None:
                _png, _name = qr
                ts_bytes = await panqr.build_login_ts_async(
                    _png, f"{_name}登录", "请用对应网盘 App 扫码，登录后自动播放")
                if ts_bytes:
                    return Response(content=ts_bytes, media_type="video/mp2t",
                                    headers={"Cache-Control": "no-store",
                                             "Access-Control-Allow-Origin": "*",
                                             "X-fnmedia-PanLogin": "1"})
        elif _st == "dead":
            # 网盘分享失效：直接在播放画面烧字提示，明确告知而非静默回退。
            # phwait 侧 _pansou_dead_msg_active 控制提示窗口，窗口过后自动切在线线。
            _pansou_manual_kick(mg)
            ts_bytes = await panqr.build_message_ts_async(
                "网盘分享已失效", "已切换在线线路")
            if ts_bytes:
                return Response(content=ts_bytes, media_type="video/mp2t",
                                headers={"Cache-Control": "no-store",
                                         "Access-Control-Allow-Origin": "*",
                                         "X-fnmedia-PanDead": "1"})
        elif _st in ("armed", "pending", "ready"):
            _pansou_manual_kick(mg)
    except Exception:
        pass
    return _placeholder_ts_response(request)


@app.get(f"{ONLINE_PREFIX}/{{mg}}/seg")
async def hls_seg(mg: str, request: Request):
    u = request.query_params.get("u", "")
    if not u:
        return Response("bad u", status_code=400)
    try:
        src_url = b64d(u)
    except Exception:
        return Response("bad u", status_code=400)
    # 控制字符/空白/不可打印一律 400，且必须在 urlsplit 之前：这是 header 注入面
    #（分片 URL 会进上游请求），不能先出站再失败。
    if any((c in "\r\n\t ") or (not c.isprintable()) for c in src_url):
        return Response("bad u", status_code=400)
    _blp = _burn_local_path(src_url)
    if _blp:
        try:
            _bparts = _blp[len("/v/danmaku/burn/"):].split("/")
            _bsk, _bidx, _bname = _bparts[0], int(_bparts[1]), _bparts[2]
            _bp = dm_burn.seg_path(_bsk, _bidx, _bname)
            if _bp is None:
                return Response("not found", status_code=404)
            return FileResponse(str(_bp), media_type="video/mp2t",
                                headers={"Cache-Control": "public, max-age=3600",
                                         "Access-Control-Allow-Origin": "*"})
        except Exception:  # noqa: BLE001
            return Response("bad u", status_code=400)
    try:
        _scheme = urllib.parse.urlsplit(src_url).scheme.lower()
    except ValueError:
        return Response("bad u", status_code=400)
    if _scheme not in ("http", "https"):
        # ftp/file/data 之类属"参数坏"（400）；http 属"认得出但不许"（403，见下）。
        return Response("bad u", status_code=400)
    # pan 播放占位 mg（pan-{provider}-{fid}）不是真媒体：chart 等待与分集解析对它
    # 毫无意义，且属于不可控外部查询 ⇒ 直接跳过，picked=None，Cookie 靠 host 注入。
    _is_pan_seg = mg.startswith("pan-")
    # 预取命中：直接应答，不回源。只覆盖普通 GET 分片；Range / AES 解密 / 网盘线已排除。
    _want_prefetch = bool(
        segprefetch.ENABLED and not _is_pan_seg
        and request.method == "GET"
        and "range" not in request.headers
    )
    if _want_prefetch:
        _hit = segprefetch.take(src_url)
        if _hit is not None:
            # 命中也要接力预取下一片，否则「命中/回源」交替，每隔一片仍要等源站。
            _seg_relay_next(mg, request, src_url)
            return _seg_prefetch_response(request, _hit)
        # 播放器要的这一片正在后台预取：等它一小会儿，而不是再拉一模一样的第二份
        # （同一源站上重复拉流会把带宽减半）。等不到就照原路径回源，绝不卡播放。
        if segprefetch.inflight(src_url):
            try:
                if await segprefetch.wait_result(src_url, 1.2):
                    _hit2 = segprefetch.take(src_url)
                    if _hit2 is not None:
                        _seg_relay_next(mg, request, src_url)
                        return _seg_prefetch_response(request, _hit2)
            except Exception:
                pass
    if _is_pan_seg:
        picked = None
    else:
        await _await_pending_chart(mg)
        picked = _pick_episode(mg, request)
    headers = picked["headers"] if picked else {}
    # 透传 Range（播放器 seek）
    fwd = dict(headers)
    # 域名解析为通用逻辑（公开版也需要，用于下方网盘 Cookie 判定），不放进私有块，
    # 否则剥离 GUARD 块后下方 _host 引用会 NameError。
    _host = urllib.parse.urlsplit(src_url).netloc.lower()
    # pan 播放占位 mg（pan-{provider}-{fid}）：分片 URL 由调用方随清单给出，
    # 所以这里把可出网域收窄到该 provider 自家 CDN；不命中直接 403，零出站。
    # 非 pan- 前缀的 mg 一行不动（其它所有源的 /seg 行为零变化）。
    if mg.startswith("pan-"):
        _pseg = mg.split("-", 2)
        _pv = _pseg[1] if len(_pseg) > 1 else ""
        _allow = {
            "quark": ("quark.cn",),
            "uc": ("uc.cn",),
            "ali": ("alipan.com", "aliyundrive.com"),
            "baidu": ("baidu.com", "baidupcs.com"),
            "xunlei": ("xunlei.com", "xunlei.cn", "thunderurl.com"),
        }.get(_pv)

        def _cdn_ok(h: str, suf: str) -> bool:
            return h == suf or h.endswith("." + suf)

        # host 必须取 hostname（netloc 会带 userinfo@ 与 :port），并去掉尾点：
        # https://drive.quark.cn@evil.example/ 与 drive.quark.cn. 都是绕过写法。
        _us = urllib.parse.urlsplit(src_url)
        _seg_host = (_us.hostname or "").lower().rstrip(".")
        try:
            _seg_port = _us.port
        except ValueError:
            # urlsplit().port 对 ":abc" 之类会抛 ValueError，没 catch 就是 500。
            _log.warning("pan seg reject mg=%s reason=bad_port", mg)
            return Response("bad seg target", status_code=403)
        if (not _allow
                or _us.scheme.lower() != "https"
                or "@" in (_us.netloc or "")
                or _seg_port not in (None, 443)
                or not any(_cdn_ok(_seg_host, _s) for _s in _allow)):
            _log.warning("pan seg reject mg=%s host=%s", mg, _host)
            return Response("bad seg target", status_code=403)
        # 白名单判的是归一化 hostname，Cookie 注入也必须用同一个值：否则
        # https://drive.quark.cn./x.ts 过闸却匹配不上 _host，上游 412（必死 URL）。
        _host = _seg_host
    # 加密 HLS 由本服务解密：不能按密文转发任意字节 Range，需完整拉取后回传纯 TS。
    if request.query_params.get("dec") == "1":
        fwd.pop("Range", None)
    if "range" in request.headers and request.query_params.get("dec") != "1":
        fwd["Range"] = request.headers["range"]
    if _client_of(request).kind == clientmod.IOS and request.query_params.get("dec") != "1":
        # fncache 会带条件请求；与社区 proxy_media 一致，仅 iOS 补传这两个头。
        for name in ("if-range", "if-none-match"):
            if request.headers.get(name):
                fwd[name] = request.headers[name]
    is_decrypt = request.query_params.get("dec") == "1"
    _need_pan_cookie = _host.endswith("drive.quark.cn") or _host.endswith(".quark.cn") \
        or _host.endswith(".uc.cn") or _host.endswith(".baidu.com") \
        or _host.endswith(".baidupcs.com")
    _stream_transport = not is_decrypt and not _need_pan_cookie
    try:
        # 普通分片从 TCP 响应开始就是流式，不能再经 client.get() 预读整段。
        # AES/网盘 Cookie 路径维持原整段重试语义。
        # pan 分片必须不跟 302：app.state.ext 是 follow_redirects=True，CDN 一个
        # 302 就能把 NAS 带出白名单，而 Cookie 是我们显式塞进 headers 的（不经过
        # cookie jar，跨域是否被剥不能赌）。其它源的调用保持 None（沿用现状）。
        _fr = False if _is_pan_seg else None
        if _stream_transport:
            r = await ext_get_stream_retry(request, src_url, fwd, tries=4,
                                           timeout=30.0, follow_redirects=_fr)
        else:
            r = await ext_get_retry(request, src_url, fwd, tries=4, timeout=30.0,
                                    follow_redirects=_fr)
    except Exception as exc:
        _log.warning("seg fetch fail %s %s", type(exc).__name__,
                     urllib.parse.urlsplit(src_url).netloc)
        return Response(f"seg fail {type(exc).__name__}", status_code=502)

    # 只预取紧跟当前播放位置的下一片，且放在当前分片回源成功之后：
    # 起播首个字节的关键路径上绝不与预取抢连接（v0.2.42 秒播底线）。
    if _want_prefetch and r is not None and r.status_code in (200, 206):
        try:
            _nxt = segprefetch.next_of(src_url)
            if _nxt:
                _fwd_next = {k: v for k, v in fwd.items()
                             if str(k).lower() != "range"}
                _seg_kick_prefetch(request, _nxt, _fwd_next,
                                   segprefetch.dec_of(_nxt))
        except Exception:
            pass

    # pan 分片的上游 3xx：既不跟随（上面已关），也不许把外部 Location 透给播放器。
    # 必须在读 body 之前判，否则流式响应已建立、还得手动 aclose。
    if _is_pan_seg and 300 <= r.status_code < 400:
        try:
            await r.aclose()
        except Exception:
            pass
        _log.warning("pan seg cdn_redirect host=%s status=%s",
                     urllib.parse.urlsplit(src_url).netloc, r.status_code)
        return Response("seg redirected", status_code=502,
                        headers={"X-Fnmedia-Relay": "none"})
    # 流式快路径：普通、无需服务端处理的分片【边收边发】，首字节不再等整段下完。
    # PNG 伪装分片在生成器里读首块嗅探，发现 PNG 头则转缓冲剥壳；非 identity
    # 编码先由 httpx 读完整并解码，避免 raw 流与响应头编码语义冲突。
    _content_encoding = (r.headers.get("content-encoding") or "identity").lower()
    _can_stream = (_stream_transport and r.status_code in (200, 206)
                   and _content_encoding in ("", "identity")
                   and hasattr(r, "aiter_raw"))
    _presniff = None
    _presniff_body = None
    _presniff_unwrapped = False
    if _can_stream and _client_of(request).kind == clientmod.IOS:
        # 响应头必须在首字节前确定：iOS 先嗅探首块，PNG 则收齐剥壳后按新实体
        # 返回；普通 TS 保留上游 Range/ETag/Content-Length 并继续流式发送。
        ait = r.aiter_raw(64 * 1024)
        # 首块可能不足 8 字节（小分片/网络碎块）：攒够魔数长度再判，
        # 否则 PNG 伪装流漏判按 TS 透传→花屏（审计 P2）。
        first = b""
        try:
            while len(first) < 8:
                first += await ait.__anext__()
        except StopAsyncIteration:
            pass
        if first[:8] == b"\x89PNG\r\n\x1a\n":
            chunks = [first]
            async for rest in ait:
                chunks.append(rest)
            raw = b"".join(chunks)
            await r.aclose()
            try:
                import quality as _q
                payload, _ = _q._unwrap_segment(raw)
                if payload is not None:
                    _presniff_body = payload
                    _presniff_unwrapped = True
            except Exception:
                pass
            if _presniff_body is None:
                _presniff_body = raw
            _can_stream = False
        else:
            _presniff = (ait, first)
    if not _can_stream and _stream_transport and _presniff_body is None:
        try:
            await r.aread()
        finally:
            await r.aclose()
    if _can_stream:
        # 播放中实时分片测速上下文（用于持续慢源静默换线）
        _tog = (picked.get("online_guid", "") if picked else "") or \
            store.online_guid_by_media(mg)
        _tidx = int((picked or {}).get("index", request.query_params.get("index", 0)) or 0)
        _tline = request.query_params.get("line") or \
            ((picked or {}).get("line", ""))
        _t0 = _clock.monotonic()

        async def _stream_seg():
            buf = b""
            sniffed = False
            nbytes = 0
            ait = _presniff[0] if _presniff is not None else r.aiter_raw(64 * 1024)
            try:
                if _presniff is not None:
                    first = _presniff[1]
                    sniffed = True
                    nbytes = len(first)
                    if first:
                        yield first
                async for chunk in ait:
                    nbytes += len(chunk)
                    if not sniffed:
                        sniffed = True
                        buf += chunk
                        if buf[:8] == b"\x89PNG\r\n\x1a\n":
                            # PNG 伪装分片：收齐后剥壳再发，退出流式改缓冲路径
                            async for rest in ait:
                                nbytes += len(rest)
                                buf += rest
                            try:
                                import quality as _q
                                payload, _ = _q._unwrap_segment(buf)
                                buf = payload if payload is not None else buf
                            except Exception:
                                pass
                            yield buf
                            return
                        if buf:
                            yield buf
                            buf = b""
                        continue
                    yield chunk
            finally:
                try:
                    await r.aclose()
                except Exception:
                    pass
                # 仅记录实际播放吞吐用于诊断，不参与自动选线或固定线切换。
                if _tog and _tline and not _is_pansou_line_name(_tline):
                    try:
                        linepredict.record_seg(
                            _tog, _tidx, _tline, _clock.monotonic() - _t0,
                            nbytes=nbytes)
                    except Exception:
                        pass

        hs = _segment_response_headers(request, r.headers, {"content-security-policy"})
        hs["Access-Control-Allow-Origin"] = "*"
        if _client_of(request).kind == clientmod.IOS:
            # 已完成首块嗅探且不会变换字节，可安全保留上游实体长度。
            if r.headers.get("content-length"):
                hs["Content-Length"] = r.headers["content-length"]
        else:
            hs.pop("content-length", None)  # 旧 PNG 嗅探路径可能改变长度
        # 上游已给 content-type（httpx 归一为小写）时不能再 setdefault 出同名
        # 第二个头：Starlette 会把两个头都发出去，客户端看到
        # "video/mp4, video/mp2t" 这种非法值（严格播放器直接判 http error）。
        # 红果换核后分片是 fMP4，上游是 video/mp4，正好该保留它。
        if not any(_k.lower() == "content-type" for _k in hs):
            hs["Content-Type"] = "video/mp2t"
        if r.status_code in _RETRY_STATUS:
            _log.warning("seg upstream %s %s", r.status_code,
                         urllib.parse.urlsplit(src_url).netloc)
        if _is_pan_seg:
            # 分片由本机带 Cookie 中转（浏览器带不了），Reason 只打在清单上。
            hs["X-Fnmedia-Relay"] = "fallback"
        return StreamingResponse(_stream_seg(),
                                 status_code=r.status_code, headers=hs)

    body = _presniff_body if _presniff_body is not None else r.content
    # 服务端解密 AES-128 HLS 分片：m3u8 已移除 EXT-X-KEY，这里把密文 TS 解成纯 TS，
    # 并强制按完整 200 内容返回（密文 206 不能直接解密/拼接）。
    decrypt_resp_status = r.status_code
    if request.query_params.get("dec") == "1":
        try:
            import quality as _quality
            key = bytes.fromhex(b64d(request.query_params.get("k", "")))
            ivhex = b64d(request.query_params.get("iv", ""))
            iv = bytes.fromhex(ivhex)
            if len(key) == 16 and len(iv) == 16:
                dec = await _quality._aes_cbc_decrypt(body, key, iv)
                if dec and len(dec) >= 188 and dec[0] == 0x47:
                    dec = _quality._repair_pmt_pid(dec)
                    body = dec
                    decrypt_resp_status = 200
        except Exception as exc:
            _log.warning("seg decrypt fail: %s", type(exc).__name__)
    ctype = "video/mp2t" if _presniff_unwrapped else r.headers.get("content-type", "")
    unwrapped = _presniff_unwrapped
    # 部分源把真实 TS 分片伪装成「1×1 PNG 头 + TS」。剥掉 PNG 外壳
    # 还原成纯 TS，飞牛播放器才能正常解码（通用兼容，对所有源生效）
    if body[:8] == b"\x89PNG\r\n\x1a\n":
        try:
            import quality
            payload, _ = quality._unwrap_segment(body)
            if payload is not body:
                body = payload
                ctype = "video/mp2t"
                unwrapped = True
        except Exception:
            pass
    drop = {"content-security-policy"}
    if request.query_params.get("dec") == "1":
        # 已在服务端解密并返回完整纯 TS：旧的 Range/content-range 必须移除，
        # 否则严格客户端会因 200 + Content-Range/Accept-Ranges 语义矛盾拒绝该分片。
        drop.update({"content-range", "accept-ranges"})
        if _client_of(request).kind == clientmod.IOS:
            drop.add("etag")
    if unwrapped:
        drop.add("content-type")
        if _client_of(request).kind == clientmod.IOS:
            # PNG 剥壳后字节与上游 ETag/Range 不再对应，必须按新的完整实体返回。
            drop.update({"etag", "content-range", "accept-ranges"})
            decrypt_resp_status = 200
    h = _segment_response_headers(request, r.headers, drop)
    h["Access-Control-Allow-Origin"] = "*"
    h["Content-Length"] = str(len(body))
    if unwrapped or "content-type" not in {k.lower() for k in h}:
        h["Content-Type"] = ctype or "video/mp2t"
    if r.status_code in _RETRY_STATUS:
        _log.warning("seg upstream %s %s", r.status_code,
                     urllib.parse.urlsplit(src_url).netloc)
    if _is_pan_seg:
        h["X-Fnmedia-Relay"] = "fallback"
    return Response(content=body, status_code=decrypt_resp_status, headers=h)


@app.get(f"{ONLINE_PREFIX}/{{mg}}/hls")
async def hls_compact(mg: str, request: Request):
    """紧凑分片：清单只带 r=<注册表ID>&i=<序号>，真实 CDN（夸克/UC 等）地址留
    在服务端。用于签名分片超长、清单过大的转码 HLS，规避外网网关 URL/体积限制。"""
    rid = request.query_params.get("r", "")
    try:
        idx = int(request.query_params.get("i", "0"))
    except ValueError:
        idx = 0
    src_url = _hls_reg_get(rid, idx)
    if not src_url:
        return Response("expired", status_code=410)
    fwd: dict = {}
    # 网盘 CDN 分片必须带登录 Cookie（裸取 412），按域名兜底注入
    if request.headers.get("range"):
        fwd["Range"] = request.headers["range"]
    if _client_of(request).kind == clientmod.IOS:
        for name in ("if-range", "if-none-match"):
            if request.headers.get(name):
                fwd[name] = request.headers[name]
    try:
        r = await ext_get_retry(request, src_url, fwd, tries=4, timeout=30.0)
    except Exception as exc:  # noqa: BLE001
        _log.warning("hls compact seg fail %s", type(exc).__name__)
        return Response("seg fail", status_code=502)
    body = r.content
    ctype = r.headers.get("content-type", "")
    unwrapped = False
    if body[:8] == b"\x89PNG\r\n\x1a\n":
        try:
            import quality
            payload, _ = quality._unwrap_segment(body)
            if payload is not body:
                body, ctype = payload, "video/mp2t"
                unwrapped = True
        except Exception:
            pass
    drop = {"content-security-policy"}
    response_status = r.status_code
    if unwrapped:
        # 剥壳后是全新实体：上游 206 的 Content-Range/ETag 描述的是剥壳前
        # 字节，保留会让任何客户端（不止 iOS）按错误分母拖动/校验（审计 P2）。
        drop.update({"etag", "content-range", "accept-ranges"})
        response_status = 200
    h = _segment_response_headers(request, r.headers, drop)
    h["Access-Control-Allow-Origin"] = "*"
    h["Content-Length"] = str(len(body))
    # 同名头只留一个（大小写不同也会被 Starlette 各发一遍，客户端读到
    # "video/mp4, video/mp2t" 这种非法值判 http error）；红果 fMP4 分片上游
    # 给的是 video/mp4，必须保留上游值而不是硬塞 mp2t。
    if not any(_k.lower() == "content-type" for _k in h):
        h["Content-Type"] = ctype or "video/mp2t"
    return Response(content=body, status_code=response_status, headers=h)


async def _serve_hls_short(mg: str | None, sid: str, request: Request):
    """从短 ID 恢复原端点；旧路径额外校验其中的 media guid。"""
    hit = hls_short.get_segment(sid)
    if (not hit or (mg is not None and hit[0] != mg)
            or hit[1] not in ("seg", "hls")):
        return Response("expired", status_code=404,
                        headers={"Cache-Control": "no-store"})
    mapped_mg, kind, query = hit
    endpoint = "seg" if kind == "seg" else "hls"
    path = f"{ONLINE_PREFIX}/{mapped_mg}/{endpoint}"
    scope = dict(request.scope)
    scope["path"] = path
    scope["raw_path"] = path.encode("utf-8")
    scope["query_string"] = query.encode("utf-8")
    scope["path_params"] = {"mg": mapped_mg}
    # 保留中间件写入的播放上下文，同时让 URL/query 按原分片解析。
    state = getattr(request.state, "_state", None)
    if state is not None:
        scope["state"] = state
    forwarded = Request(scope, receive=request.receive)
    if kind == "seg":
        return await hls_seg(mapped_mg, forwarded)
    return await hls_compact(mapped_mg, forwarded)


@app.get(f"{ONLINE_PREFIX}/seg/{{sid}}.ts")
async def hls_short_seg_root(sid: str, request: Request):
    """社区新版 iOS 契约：目标 guid 仅保存在服务端短 ID 映射中。"""
    return await _serve_hls_short(None, sid, request)


@app.get(f"{ONLINE_PREFIX}/{{mg}}/seg/{{sid}}.ts")
async def hls_short_seg(mg: str, sid: str, request: Request):
    """兼容本轮改动前已经下发的带 guid 短链。"""
    return await _serve_hls_short(mg, sid, request)


# ------------------------------------------------------------- 海报代理

def _decode_tok(tok: str) -> str:
    tok = tok.split(".", 1)[0]
    return b64d(tok)


def _decode_poster_tok(tok: str) -> tuple[str, str, int | None, int | None]:
    """解码海报 token，返回 (图床URL, 网盘名, 健康等级, 速度档)。

    兼容旧版纯 URL token 与 JSON{u,p,h,s} token。横幅裁切不走 token，
    由海报路径的 ?crop=16x9 查询参数在 _serve_online_poster 处理，保持
    图片路径仍是客户端可直接加载的普通 base64 token。"""
    raw = _decode_tok(tok)
    pan_label, grade, speed = "", None, None
    url = raw
    if raw[:1] in ("{", "["):
        try:
            j = json.loads(raw)
            if isinstance(j, dict):
                url = j.get("u", "")
                pan_label = str(j.get("p", "") or "")
                if j.get("h") is not None:
                    grade = int(j["h"])
                if j.get("s") is not None:
                    speed = int(j["s"])
        except Exception:
            url = raw
    return url, pan_label, grade, speed


# 字节 novel-pic 图床：红果 human/comic/ai 分类回的是 reading-sign.fqnovelpic.com
# 签名 HEIC 封面（带 x-expires/x-signature）——Web 端无法渲染 HEIC，签名到期还会
# 403。同一 novel-pic id 搬到 novel.byteimg.com 主机 + ~tplv-shrink 即得无签名、
# 永久有效的 JPEG（实测 p3/p6 可用、p9 403；直接改 fqnovelpic 后缀为 .jpeg 会 403，
# 因签名绑定 .heic 路径）。short 分类本就是 byteimg JPEG，不受影响。
_FQNOVEL_PIC_RE = re.compile(
    r"^https?://[^/]*fqnovelpic\.com/novel-pic/([0-9A-Za-z]+)")


def _normalize_poster_url(url: str) -> str:
    """海报回源前的图床 URL 规范化：改签名 HEIC、豆瓣中图降为小图。

    1. 签名 HEIC 的 novel-pic 封面改写为无签名 byteimg JPEG；
    2. 豆瓣 m_ratio_poster（540x799，单张约 108KB）改为同图床的
       s_ratio_poster（270x399，单张约 25KB）。海报墙卡片宽度通常不超过
       270 CSS px，用 270px 源图足够，且少传 75% 字节；图片内容仍由豆瓣
       原始图床提供，不是服务端缓存或二次转码。

    在海报回源前调用，故已缓存 brief（token 内仍是旧 URL）也立即生效，
    无需等页缓存过期，且对 Web/iOS/TV 统一。"""
    if not url:
        return url
    if "fqnovelpic.com" in url:
        m = _FQNOVEL_PIC_RE.match(url)
        if m:
            return (f"https://p3-novel.byteimg.com/novel-pic/{m.group(1)}"
                    "~tplv-shrink:640:0.image")
    if "/m_ratio_poster/" in url:
        host = urllib.parse.urlsplit(url).netloc.lower()
        if host.endswith("doubanio.com"):
            return url.replace("/m_ratio_poster/", "/s_ratio_poster/", 1)
    return url


# 红果/图床会签发带过期时间的封面地址（auth_key=<unix>-...）。数据快照
# 一旦超过有效期，地址必然失效；继续回源只会卡在 DNS/TLS 超时（实测 7.7s）
# 后拿到一段 JSON 错误，再回退占位图。这里在回源前直接识别无效地址，
# 立即返回占位图，避免坏封面拖慢整面海报墙。仅影响海报展示，不涉及播放。
_AUTH_KEY_EXP_RE = re.compile(r"^(\d{9,13})(?:-|$)")


def _poster_url_unusable(url: str, depth: int = 0) -> bool:
    if not url or depth > 3:
        return False
    try:
        parts = urllib.parse.urlsplit(url)
    except Exception:
        return False
    query = urllib.parse.parse_qs(parts.query)
    # 图床代理包装：/img/<site>?u=<原图地址> 或 ?url=<原图地址>。
    # 原图只剩域名根（没有路径/查询）时是源站占位符，回源没有意义。
    for key in ("u", "url"):
        vals = query.get(key) or []
        if vals and vals[0].startswith(("http://", "https://")):
            inner = vals[0]
            try:
                inner_parts = urllib.parse.urlsplit(inner)
            except Exception:
                continue
            if inner_parts.path in ("", "/") and not inner_parts.query:
                return True
            if _poster_url_unusable(inner, depth + 1):
                return True
    for key in ("auth_key", "auth-key"):
        vals = query.get(key) or []
        if vals:
            m = _AUTH_KEY_EXP_RE.match(vals[0])
            if m and int(m.group(1)) < time.time() - 60:
                return True
    return False


def _poster_tok_meta(tok: str) -> tuple[str, str]:
    """从 JSON 海报 token 里取片名/年份（旧 token 没有则空）。"""
    try:
        raw = _decode_tok(tok)
        if raw[:1] == "{":
            j = json.loads(raw)
            if isinstance(j, dict):
                return str(j.get("t") or ""), str(j.get("y") or "")
    except Exception:  # noqa: BLE001
        pass
    return "", ""


def _poster_fallback(title: str = "", year: str = "") -> Response:
    # 优先回本地渲染的片名海报（JPEG，300x450）：豆瓣/源站图床被限流时，
    # 整墙也不会出现「空卡 / 万用占位」（svg 在部分客户端不渲染）。
    if (title or "").strip():
        try:
            import titleposter
            body = titleposter.render(str(title).strip()[:60], str(year or "")[:4])
            # 与 SVG 占位一致的短 TTL：图床恢复后浏览器很快能换回真海报，
            # 不会把「片名兜底」在客户端钉住一周。
            return Response(content=body, media_type="image/jpeg",
                            headers={"Cache-Control": "max-age=3600"})
        except Exception:  # noqa: BLE001
            pass
    svg = """<svg xmlns="http://www.w3.org/2000/svg" width="300" height="450" viewBox="0 0 300 450">
  <defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">
    <stop offset="0" stop-color="#1f6feb"/><stop offset="1" stop-color="#7c3aed"/>
  </linearGradient></defs>
  <rect width="300" height="450" fill="url(#g)"/>
  <circle cx="150" cy="180" r="58" fill="rgba(255,255,255,.18)"/>
  <polygon points="132,145 132,215 192,180" fill="#fff" opacity=".92"/>
  <text x="150" y="285" text-anchor="middle" fill="#fff" font-family="sans-serif"
    font-size="26" font-weight="700">在线影视</text>
  <text x="150" y="322" text-anchor="middle" fill="rgba(255,255,255,.72)"
    font-family="sans-serif" font-size="15">fnmedia-ext</text>
</svg>"""
    return Response(svg, media_type="image/svg+xml; charset=utf-8",
                    headers={"Cache-Control": "max-age=3600"})



_POSTER_NETWORK_ERRORS = (
    httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout,
    httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError,
    httpx.PoolTimeout,
)

# 海报回源总预算：实测海报墙请求 p90≈6.9s、尾部 15–17s（慢/死图床），
# 每次还可能在重试里再耗一轮。给单次回源一个 3s 读超时预算，再加 3.5s
# 总闸，超预算立刻回片名占位图（浏览器 1h 后自动重试），整墙不再被个别
# 慢/死图床拖到十几秒。只影响海报展示，不涉及清单/分片/播放。
_POSTER_CONNECT_TIMEOUT = float(os.environ.get("FNM_POSTER_CONNECT_TIMEOUT", "1.8") or 1.8)
_POSTER_READ_TIMEOUT = float(os.environ.get("FNM_POSTER_READ_TIMEOUT", "3") or 3)
_POSTER_TIMEOUT = httpx.Timeout(connect=_POSTER_CONNECT_TIMEOUT,
                                read=_POSTER_READ_TIMEOUT,
                                write=2.0, pool=1.5)
_POSTER_TOTAL_TIMEOUT = float(os.environ.get("FNM_POSTER_TOTAL_TIMEOUT", "3.5") or 3.5)
# 读超时（服务端慢）不再重试：预算已经花掉，重试只会让整墙更慢。
_POSTER_RETRY_ERRORS = (
    httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadError,
    httpx.WriteError, httpx.RemoteProtocolError, httpx.PoolTimeout,
)
_POSTER_RETRY_TIMEOUT = 1.8

# 海报回源并发上限：豆瓣图床对「同一 IP 同时几十条连接」会丢弃 SYN，
# 表现为整墙 ConnectTimeout 并被死图床负缓存放大。限到小并发，宁可单张慢一点，
# 也不要把图床打挂（只影响展示层，不碰播放/清单）。
_POSTER_SEM = asyncio.Semaphore(int(os.environ.get("FNM_POSTER_CONCURRENCY", "6") or 6))
# 非豆瓣图床单独限流：慢源站/死源占住自己的几路就够，不能把 6 路豆瓣
# 并发一起吃掉（客户端同一域名连接数有限，服务端也必须尽快吐结果）。
_POSTER_OTHER_SEM = asyncio.Semaphore(
    int(os.environ.get("FNM_POSTER_OTHER_CONCURRENCY", "3") or 3))


def _poster_sem_for(host: str) -> asyncio.Semaphore:
    h = (host or "").lower()
    if h.endswith("doubanio.com") or h.endswith("douban.com") or \
            h.endswith("doubanio.viki.moe"):
        return _POSTER_SEM
    return _POSTER_OTHER_SEM

# 死图床短 TTL 负缓存：单张图连续「连接级」失败（ConnectTimeout/ConnectError 等）
# 达到阈值后，该主机在 TTL 内直接回占位图，不再每张都等 connect 4s + 重试 3.5s。
# 实测 empimage.slcache.com / img3.doubanio.com 挂掉时，整面海报墙每张要烧 7~8s
# 连接预算，还会挤占海报探测并发。只跳过「回源这个动作」：不缓存图片本体、
# 不加 ETag/304、命中后浏览器仍按 max-age 强缓存，图床恢复后窗口一过自动重试。
# 只统计连接级错误；ReadTimeout 走独立的慢图床负缓存（见下），避免单张图
# 偶发慢就按整站连接失败处理，但连续多张都读超时也会短暂跳过该图床。
_POSTER_HOST_FAIL_TTL = float(os.environ.get("FNM_POSTER_HOST_FAIL_TTL", "90") or 90)
_POSTER_HOST_FAIL_MIN = int(os.environ.get("FNM_POSTER_HOST_FAIL_MIN", "3") or 3)
_POSTER_HOST_FAIL: dict[str, tuple[float, int]] = {}
_POSTER_SLOW_TTL = float(os.environ.get("FNM_POSTER_SLOW_TTL", "60") or 60)
_POSTER_SLOW_MIN = int(os.environ.get("FNM_POSTER_SLOW_MIN", "3") or 3)
_POSTER_SLOW_FAIL: dict[str, tuple[float, int]] = {}


def _poster_host_dead(host: str) -> bool:
    rec = _POSTER_HOST_FAIL.get(host)
    if not rec:
        return False
    ts, fails = rec
    if fails < _POSTER_HOST_FAIL_MIN:
        return False
    return (time.time() - ts) < _POSTER_HOST_FAIL_TTL


def _poster_host_failed(host: str) -> None:
    if not host:
        return
    now = time.time()
    ts, fails = _POSTER_HOST_FAIL.get(host) or (0.0, 0)
    if now - ts > _POSTER_HOST_FAIL_TTL:
        fails = 0            # 窗口外的旧失败不累计
    _POSTER_HOST_FAIL[host] = (now, fails + 1)
    if len(_POSTER_HOST_FAIL) > 512:
        # 只保留最近 256 条，字典不随访问过的图床数量无界增长
        drop = sorted(_POSTER_HOST_FAIL.items(), key=lambda kv: kv[1][0])
        for key, _rec in drop[:len(drop) - 256]:
            _POSTER_HOST_FAIL.pop(key, None)


def _poster_host_ok(host: str) -> None:
    if host:
        _POSTER_HOST_FAIL.pop(host, None)


def _poster_slow_dead(host: str) -> bool:
    rec = _POSTER_SLOW_FAIL.get(host)
    if not rec:
        return False
    ts, fails = rec
    if fails < _POSTER_SLOW_MIN:
        return False
    return (time.time() - ts) < _POSTER_SLOW_TTL


def _poster_slow_failed(host: str) -> None:
    if not host:
        return
    now = time.time()
    ts, fails = _POSTER_SLOW_FAIL.get(host) or (0.0, 0)
    if now - ts > _POSTER_SLOW_TTL:
        fails = 0
    _POSTER_SLOW_FAIL[host] = (now, fails + 1)
    if len(_POSTER_SLOW_FAIL) > 512:
        drop = sorted(_POSTER_SLOW_FAIL.items(), key=lambda kv: kv[1][0])
        for key, _rec in drop[:len(drop) - 256]:
            _POSTER_SLOW_FAIL.pop(key, None)


def _poster_slow_ok(host: str) -> None:
    if host:
        _POSTER_SLOW_FAIL.pop(host, None)


async def _poster_fetch(request: Request, url: str, headers: dict,
                        host: str):
    """海报回源带一次短重试：直连出现连接级异常时，用全新短生命周期客户端再取一次，
    避免偶发 ConnectTimeout/ReadError 直接把整面海报墙变成占位图。正常 HTTP 错误不重试。"""
    r = None
    try:
        r = await _poster_http(request).get(url, headers=headers,
                                            timeout=_POSTER_TIMEOUT)
        if r.status_code == 200:
            return r
        if host != "image.tmdb.org":
            return r
    except _POSTER_NETWORK_ERRORS as first:
        if isinstance(first, httpx.ReadTimeout) or not isinstance(first, _POSTER_RETRY_ERRORS):
            # 读超时说明图床本身慢/已死，预算已花掉：直接回占位，别再等一轮。
            raise
        _log.info("poster retry host=%s err=%s", host, type(first).__name__)
        try:
            # netutil 复用既有“直连失败按主机自动切代理”能力；未配置代理时
            # 也相当于一条全新直连，能避开失效连接/连接池中的异常连接。
            async with netutil.async_client(timeout=_POSTER_RETRY_TIMEOUT) as cli:
                r = await cli.get(url, headers=headers)
                if r.status_code == 200 or host != "image.tmdb.org":
                    return r
        except Exception:
            if host != "image.tmdb.org":
                raise first
    # TMDB 官方图床直连被 DNS/路由阻断时，复用用户已配置的持久代理；
    # 目标仍是 image.tmdb.org 原始 URL，不改图床、不用第三方镜像。
    if host == "image.tmdb.org":
        try:
            px = str(config.get().get("tmdb_proxy")
                     or config.get().get("source_proxy")
                     or config.get().get("update_proxy") or "").strip()
            if px:
                async with httpx.AsyncClient(proxy=px, trust_env=False,
                                             timeout=_POSTER_RETRY_TIMEOUT) as cli:
                    return await cli.get(url, headers=headers)
        except Exception:
            pass
    # 非 TMDB 图床保持原回退语义；TMDB 所有通道失败时让调用方回占位。
    if r is not None:
        return r
    raise RuntimeError("poster fetch failed")


async def _serve_online_poster(tok_path: str, request: Request) -> Response:
    # 兼容 /online/<token>.jpg 与官方图片前缀 /v/api/v1/sys/img/online/<token>.jpg
    # 机制对齐 v0.2.42：纯透传 + 浏览器 max-age 强缓存，服务端不做任何内存/磁盘缓存，
    # 事件循环零额外缓存逻辑，海报墙瞬载。
    tok_path = tok_path.lstrip("/")
    meta_title, meta_year = _poster_tok_meta(tok_path)
    marker = "online/"
    if marker in tok_path:
        tok_path = tok_path.split(marker, 1)[1]
    try:
        u, pan_label, health_grade, _speed_grade = _decode_poster_tok(tok_path)
    except Exception:
        return _poster_fallback(meta_title, meta_year)
    # 播放历史横幅：?crop=16x9 时中心裁切成 16:9（在线源只有竖幅封面）。
    want_landscape = request.query_params.get("crop", "") in ("16x9", "1", "landscape")
    if not u.startswith("http"):
        return _poster_fallback(meta_title, meta_year)
    # 签名 HEIC 封面（红果 human/comic/ai）→ 无签名 byteimg JPEG，Web 可渲染且不过期。
    u = _normalize_poster_url(u)
    # 已过期的签名地址 / 只剩域名根的占位封面：立即占位，不等回源超时。
    if _poster_url_unusable(u):
        return _poster_fallback(meta_title, meta_year)
    want_badge = bool(pan_label) or health_grade is not None
    headers = {"User-Agent": "Mozilla/5.0"}
    host = urllib.parse.urlsplit(u).netloc.lower()
    # 豆瓣图床需要带豆瓣 Referer，否则可能 403
    if host.endswith("doubanio.com") or host.endswith("douban.com") or \
            host.endswith("doubanio.viki.moe"):
        headers["Referer"] = "https://movie.douban.com/"
    # 刚连续连不上/连续超时的图床：直接占位，把连接/重试预算还给整墙。
    if _poster_host_dead(host) or _poster_slow_dead(host):
        return _poster_fallback(meta_title, meta_year)
    try:
        async with _poster_sem_for(host):
            r = await asyncio.wait_for(
                _poster_fetch(request, u, headers, host),
                timeout=_POSTER_TOTAL_TIMEOUT)
        ctype = (r.headers.get("content-type") or "").lower()
        if r.status_code != 200 or not r.content:
            return _poster_fallback(meta_title, meta_year)
        # 部分图床给 webp/jpg 标成 application/octet-stream，按魔数嗅探真实类型
        sniff = ""
        head = r.content[:12]
        if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
            sniff = "image/webp"
        elif head[:8] == b"\x89PNG\r\n\x1a\n":
            sniff = "image/png"
        elif head[:3] == b"\xff\xd8\xff":
            sniff = "image/jpeg"
        elif head[:6] in (b"GIF87a", b"GIF89a"):
            sniff = "image/gif"
        if not (ctype.startswith("image/") or sniff):
            return _poster_fallback(meta_title, meta_year)
        ctype = ctype if ctype.startswith("image/") else sniff
        _poster_host_ok(host)
        _poster_slow_ok(host)
    except Exception as exc:
        # 诊断海报回源异常：原实现直接吞异常回占位，无法区分连接超时、读超时、
        # 连接池耗尽或证书问题。只记录类型与摘要，不改变原有回退行为。
        _log.info("poster upstream failed host=%s err=%s: %s",
                  host, type(exc).__name__, str(exc)[:180])
        # 只有连接级失败才算「图床挂了」；读超时/总闸超时记入独立的慢图床
        # 负缓存：单张慢不立刻判死，连续几张都超时才短暂跳过。
        if isinstance(exc, (httpx.ConnectTimeout, httpx.ConnectError,
                            httpx.PoolTimeout, httpx.RemoteProtocolError)):
            _poster_host_failed(host)
        elif isinstance(exc, (httpx.ReadTimeout, asyncio.TimeoutError,
                              TimeoutError)):
            _poster_slow_failed(host)
        return _poster_fallback(meta_title, meta_year)

    # 角标（网盘资源 / 源健康点）与横幅裁切（播放历史 backdrop）一次完成：
    # 先裁 16:9 再画角标，避免右下健康点被裁掉；只用独立有界线程池，不占
    # asyncio 默认池（httpx 的 DNS/连接在同一个池里，整墙并发会拖慢回源）。
    out_bytes, out_type = r.content, (ctype or "image/jpeg")
    if (want_badge or want_landscape) and "gif" not in out_type:
        try:
            import posterbadge
            if posterbadge.available():
                decorated = await posterbadge.decorate_async(
                    r.content,
                    pan_label if want_badge else "",
                    health_grade if want_badge else None,
                    (16 / 9) if want_landscape else None)
                if decorated:
                    out_bytes, out_type = decorated, "image/jpeg"
        except Exception:  # noqa: BLE001
            pass
    return Response(content=out_bytes, status_code=200,
                    media_type=out_type,
                    headers={"Cache-Control": "max-age=86400",
                             "Access-Control-Allow-Origin": "*"})


@app.get("/online/{tok_path:path}")
async def online_poster_short(tok_path: str, request: Request):
    return await _serve_online_poster(tok_path, request)


@app.get("/v/api/v1/sys/img/online/{tok_path:path}")
async def online_poster(tok_path: str, request: Request):
    return await _serve_online_poster(tok_path, request)


@app.get("/_ext/healthz")
async def healthz():
    return {"ok": True, "service": "fnmedia-ext", "upstream": _up_status()}


def _up_status() -> str:
    return "unknown"


# ------------------------------------------------------------- 管理 API

@app.get("/v/api/ext/whoami")
async def ext_whoami(request: Request):
    """回显当前请求被判定为哪种客户端，供在出问题的设备上打开管理台自检。

    同时带只读登录态（known/is_admin/name，不含 token），供管理页登录桥轮询：
    应用中心 iframe 的浏览器可能只登录了 fnOS shell 而未同域登录影视 Web，
    此时 ext 写操作会被管理员鉴权拒绝（403），UI 据此引导同域登录。"""
    cl = _client_of(request)
    try:
        u = fnusers.resolve(request)
    except Exception:
        u = {}
    return {"code": 0, "msg": "", "data": {
        "kind": cl.kind, "label": cl.label, "is_tv": cl.is_tv,
        "is_mobile": cl.is_mobile, "is_web": cl.is_web,
        "strict_card": cl.strict_card,
        "ua": request.headers.get("user-agent", ""),
        "known": bool(u.get("known")),
        "is_admin": bool(u.get("is_admin")),
        "name": str(u.get("name") or u.get("username") or "")}}


@app.get("/v/api/ext/live")
async def ext_live(request: Request):
    """实时播放诊断：各端最近请求、当前播放会话、转发来源与错误。"""
    return {"code": 0, "msg": "", "data": livemod.snapshot()}


@app.post("/v/api/ext/live/clear")
async def ext_live_clear(request: Request):
    livemod.reset()
    return {"code": 0, "msg": "", "data": True}


@app.get("/v/api/ext/titles-cache")
async def ext_titles_cache(request: Request):
    """在线资源缓存 titles.json 的条数/字节（管理页性能卡，issue #42）。
    文件超过配置字节上限时，顺手调度一次后台裁剪落盘（重启后打开管理页即自动瘦身）。"""
    try:
        p = store._state
        size = p.stat().st_size if p.exists() else 0
    except Exception:
        size = 0
    with store._lock:
        entries = len(store._titles)
        dirty = bool(store._dirty)
    try:
        import store as _storemod
        _, max_bytes, _ = _storemod._cache_cfg()
        if max_bytes > 0 and size > max_bytes and not dirty:
            with store._lock:
                store._dirty = True
            store._schedule_flush()
    except Exception:
        pass
    return {"code": 0, "entries": entries, "bytes": size, "dirty": dirty}


@app.post("/v/api/ext/titles-cache/clear")
async def ext_titles_cache_clear(request: Request):
    """清空在线资源缓存并重启服务（慢盘用户搜索退化时一键回到冷态，issue #42）。"""
    try:
        store.close()
        with store._lock:
            store._titles, store._orig = {}, {}
            store._ep_index, store._media_index = {}, {}
            store._dirty = False
        try:
            store._state.unlink(missing_ok=True)
        except Exception:
            pass
    except Exception as exc:
        return {"code": 5000, "msg": f"清空失败：{exc}"}

    def _restart():
        import os
        time.sleep(1.2)
        os.system("systemctl restart fnmedia-ext >/dev/null 2>&1 &")

    threading.Thread(target=_restart, daemon=True).start()
    return {"code": 0, "msg": "已清空，服务重启中"}


def _cache_sizes() -> dict:
    """各类可清缓存的体积/条数（管理页缓存管理卡）。"""
    out = {}
    try:
        p = store._state
        out["titles"] = {"bytes": p.stat().st_size if p.exists() else 0,
                         "entries": len(store._titles), "label": "在线资源缓存"}
    except Exception:
        out["titles"] = {"bytes": 0, "entries": 0, "label": "在线资源缓存"}
    try:
        cp = chartmod.STATE
        out["charts"] = {"bytes": cp.stat().st_size if cp.exists() else 0,
                         "label": "热门榜单缓存"}
    except Exception:
        out["charts"] = {"bytes": 0, "label": "热门榜单缓存"}
    with catalog._lock:
        out["catalog"] = {"routes": len(catalog._routes),
                          "pages": len(catalog._page_cache),
                          "label": "海量库分类/分页缓存"}
    try:
        out["search"] = {"entries": len(_search_cache), "label": "搜索结果内存缓存"}
    except Exception:
        out["search"] = {"entries": 0, "label": "搜索结果内存缓存"}
    try:
        out["health"] = {"entries": len(sourcehealth.snapshot())
                         if hasattr(sourcehealth, "snapshot") else 0,
                         "label": "源健康画像"}
    except Exception:
        out["health"] = {"entries": 0, "label": "源健康画像"}
    return out


@app.get("/v/api/ext/cache")
async def ext_cache_status(request: Request):
    return {"code": 0, "data": _cache_sizes()}


@app.post("/v/api/ext/cache/clear")
async def ext_cache_clear(request: Request):
    """一键清除指定缓存。targets: search/charts/catalog/titles/health 的子集；
    省略或 ["all"] 清前四项（health 默认保留，避免冷启动选源退化）。"""
    body = await request.json()
    targets = body.get("targets")
    if not targets or targets == ["all"]:
        targets = ["search", "charts", "catalog", "titles"]
    targets = {str(t) for t in targets}
    done, need_restart = [], False
    if "search" in targets:
        _search_cache.clear(); _AGG_CACHE.clear(); done.append("search")
    if "charts" in targets:
        try:
            chart_cache.reset(); done.append("charts")
        except Exception:
            pass
    if "catalog" in targets:
        try:
            catalog.reset(); done.append("catalog")
            _schedule_routes_refresh()
        except Exception:
            pass
    if "health" in targets:
        try:
            sourcehealth.reset(); done.append("health")
        except Exception:
            pass
    if "titles" in targets:
        need_restart = True
        done.append("titles")

        def _clear_titles_restart():
            import os
            try:
                store.close()
                with store._lock:
                    store._titles, store._orig = {}, {}
                    store._ep_index, store._media_index = {}, {}
                    store._dirty = False
                store._state.unlink(missing_ok=True)
            except Exception:
                pass
            time.sleep(1.0)
            os.system("systemctl restart fnmedia-ext >/dev/null 2>&1 &")

        threading.Thread(target=_clear_titles_restart, daemon=True).start()
    return {"code": 0, "data": {"cleared": done, "restart": need_restart},
            "msg": "已清除：" + "、".join(done) + ("，服务重启中" if need_restart else "")}


def _schedule_takeover_disable() -> None:
    """在独立 systemd 单元中停服，避免本进程随请求一起被终止。"""
    import shutil
    import subprocess

    if not shutil.which("systemd-run") or not shutil.which("systemctl"):
        raise RuntimeError("当前系统不支持 systemd 服务管理")
    cmd = [
        "systemd-run", "--no-block", "--unit", "fnmedia-ext-disable", "--collect",
        "--description", "fnmedia-ext disable takeover",
        "--property=Type=oneshot", "/bin/sh", "-c",
        "sleep 2 && exec systemctl disable --now fnmedia-ext.service",
    ]
    subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=10)


@app.post("/v/api/ext/takeover/disable")
async def ext_takeover_disable(request: Request):
    """显式关闭接管；supervise 退出时负责恢复官方 socket。"""
    try:
        body = await request.json()
    except Exception:
        body = {}
    if request.headers.get("x-fnmedia-admin") != "1" or body.get("confirm") is not True:
        return JSONResponse({"ok": False, "code": 403,
                             "msg": "需要在管理页显式确认后才能关闭接管"},
                            status_code=403)
    try:
        await asyncio.to_thread(_schedule_takeover_disable)
    except Exception as exc:
        return JSONResponse({"ok": False, "code": 503,
                             "msg": f"调度关闭接管失败：{exc}"},
                            status_code=503)
    return {"ok": True, "accepted": True, "restore": "app_center"}


_STATUS_SECRET_KEYS = {
    "admin_token", "subscription_proxy", "source_proxy", "update_proxy",
    "tmdb_api_key", "pansou_url", "lib_acl",
}
_STATUS_SOURCE_KEYS = {
    "id", "name", "kind", "enabled", "searchable", "standalone",
    "loose_filter", "adult", "timeout", "disabled", "remarks",
    # 能力布尔（非秘密）：管理台据此显示 Guard/DRPY/Python 标记与类型筛选。
    "guard", "guard_native", "drpy", "spider_src", "pyspider",
    # Guard 登录入口绑定：站点类名与独立登录 profile 都不是秘密，
    # 管理台据此把“登录”放到对应资源站行内。
    "guard_api", "guard_login_profile", "guard_login_url", "guard_plain",
    # 来源追溯（非秘密）：是否内置、由哪类订阅派生、jar 文件名与规则形态。
    "builtin", "remote_drpy", "guard_subscription", "guard_jar_name", "shape",
    # 不可用状态与具体原因（不含路径/密钥），管理台据此精确提示。
    "runtime_unavailable", "runtime_reason",
}


def _public_url_hint(value) -> str:
    """订阅地址只回显 scheme+host+path，丢弃 query/userinfo，避免 token 入库回显。"""
    try:
        parts = urllib.parse.urlsplit(str(value or ""))
    except Exception:  # noqa: BLE001
        return ""
    if not parts.netloc:
        return ""
    netloc = parts.netloc.rsplit("@", 1)[-1]
    return f"{parts.scheme}://{netloc}{parts.path}"[:300]


def _guard_jar_hints() -> dict:
    """订阅 jar 索引 -> 来源线索；旧数据没有 guard_subscription_url 时按 jar 反查。"""
    try:
        # 动态导入：公开构建会剥离 guard_native_installer.py，静态 import 语句
        # 会触发发布面 needle 门禁；此处缺失时按既有 fail-open 返回空线索。
        installer = importlib.import_module("guard_native_installer")
        jars = installer.list_subscription_jars()
    except Exception:  # noqa: BLE001 - 引擎未装/索引损坏都不该拖垮状态接口
        return {}
    hints = {}
    for entry in jars:
        if not isinstance(entry, dict):
            continue
        url = str(entry.get("url") or "")
        name = str(entry.get("name") or "")
        sha = str(entry.get("sha256") or "")
        value = {"url": url, "name": name}
        for key in (Path(str(entry.get("path") or "")).name, sha, sha + ".jar", name):
            if key:
                hints.setdefault(key, value)
    return hints


def _jar_hint_for(source: dict, hints: dict) -> dict:
    jar = str(source.get("guard_jar") or "")
    if not jar:
        return {}
    names = [Path(jar).name, Path(jar).stem, str(source.get("guard_jar_name") or "")]
    for name in names:
        if name and name in hints:
            return hints[name]
    return {}


def _status_config_dto(cfg: dict, jar_hints: dict | None = None) -> dict:
    """递归白名单管理状态；秘密只回has_*，任何嵌套源配置都不原样回显。"""
    out = {}
    for key, value in (cfg or {}).items():
        if key == "sources" and isinstance(value, list):
            rows = []
            for source in value:
                if not isinstance(source, dict):
                    continue
                row = {k: source.get(k) for k in _STATUS_SOURCE_KEYS if k in source}
                hint = (source.get("guard_subscription_url")
                        or source.get("py_subscription_url")
                        or source.get("subscription"))
                if not hint and jar_hints:
                    jar_meta = _jar_hint_for(source, jar_hints)
                    hint = jar_meta.get("url", "")
                    if hint:
                        row["subscription_hint_from"] = "jar"
                        if not row.get("guard_jar_name") and jar_meta.get("name"):
                            row["guard_jar_name"] = jar_meta["name"]
                if hint:
                    row["subscription_hint"] = _public_url_hint(hint)
                for secret_key, secret_value in source.items():
                    lk = str(secret_key).lower()
                    if (lk in {"api", "ext", "cookie", "token", "key", "secret",
                               "password", "proxy", "headers"}
                            or lk.endswith(("_key", "_token", "_cookie", "_secret",
                                            "_password", "_proxy"))):
                        row[f"has_{secret_key}"] = bool(secret_value)
                rows.append(row)
            out[key] = rows
        elif key == "danmaku_api_base":
            # 外部实例地址可能含内网地址或凭据，status 只回布尔；地址由
            # /v/api/ext/danmaku/status 单独提供（管理台自己用）。
            out["danmaku_external"] = bool(str(value or "").strip())
        elif key in _STATUS_SECRET_KEYS:
            out[f"has_{key}"] = bool(value)
        elif key in getattr(cfgmod, "DEFAULTS", {}):
            # DEFAULTS是顶层公开键白名单；未知嵌套配置默认不公开。
            out[key] = value
    return out


# 管理台扩展接口不再要求同域登录管理员：该页面本身只在 fnOS 应用内提供，
# 继续叠加账号库鉴权会让未登录影视 Web 的管理页无法保存任何设置。播放器接口
# 仍走各自的用户身份/权限逻辑，不受影响。


@app.middleware("http")
async def _status_no_store(request: Request, call_next):
    """status 是实时运行态，任何中间缓存都可能给出过期线路判断。"""
    response = await call_next(request)
    if request.url.path.rstrip("/") == "/v/api/ext/status":
        response.headers["Cache-Control"] = "no-store"
    return response


# --------------------------------------------------------------- 问题反馈池
# 管理页首页实时展示 GitHub 反馈池。公开 API 未认证限额 60 次/小时，
# 因此服务端缓存 90 秒，管理页每 60 秒轮询只会命中缓存；拉取失败时
# 回退上一次成功结果并标记 stale，避免反馈卡整块消失。
_FEEDBACK_POOL_ISSUE = 131
_FEEDBACK_SUBMIT_API = ("https://api.github.com/repos/yujian0815/"
                        "fnmedia-ext/issues")
_FEEDBACK_API = ("https://api.github.com/repos/yujian0815/fnmedia-ext/"
                 "issues?state=all&labels=feedback&per_page=20"
                 "&sort=updated&direction=desc")
_FEEDBACK_TTL = 90.0
_FEEDBACK_CACHE: dict = {"at": 0.0, "issues": [], "error": ""}
_FEEDBACK_LOCK = asyncio.Lock()
_FEEDBACK_REFRESH_TASK = None
_FEEDBACK_TOKEN_CACHE: dict = {"token": "", "at": 0.0}
_FEEDBACK_TOKEN_TTL = 1800.0
_FEEDBACK_TOKEN_FILE = Path(__file__).resolve().parents[1] / "state" / "github_feedback_token"
_FEEDBACK_SUBMIT_LOCK = asyncio.Lock()
_FEEDBACK_SUBMIT_LAST: dict[str, float] = {}
_FEEDBACK_SUBMIT_INTERVAL = 30.0


def _feedback_read_token_file(path: Path) -> str:
    try:
        if path.is_file():
            tok = path.read_text(encoding="utf-8").strip()
            if len(tok) > 20 and not any(c.isspace() for c in tok):
                return tok
    except OSError:
        pass
    return ""


def _feedback_parse_hosts(raw: str) -> str:
    for line in raw.splitlines():
        key, _, val = line.strip().partition(":")
        if key in ("oauth_token", "token") and val.strip():
            tok = val.strip().strip('"').strip("'")
            if len(tok) > 20 and not any(c.isspace() for c in tok):
                return tok
    return ""


def _feedback_gh_hosts_token() -> str:
    paths = []
    cfg = os.environ.get("GH_CONFIG_DIR")
    if cfg:
        paths.append(Path(cfg) / "hosts.yml")
    paths.append(Path.home() / ".config" / "gh" / "hosts.yml")
    for path in paths:
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError:
            continue
        tok = _feedback_parse_hosts(raw)
        if tok:
            return tok
    return ""


def _feedback_token() -> str:
    """GitHub token（只读用途）。未配置时回退匿名 API（共享 IP 易触发限流）。"""
    cached = _FEEDBACK_TOKEN_CACHE
    now = time.time()
    if cached["token"] and now - cached["at"] < _FEEDBACK_TOKEN_TTL:
        return cached["token"]
    cached.update(token="", at=0.0)
    tok = (os.environ.get("FNM_GITHUB_TOKEN")
           or os.environ.get("GITHUB_TOKEN")
           or os.environ.get("GH_TOKEN") or "").strip()
    if not tok:
        tok = _feedback_read_token_file(_FEEDBACK_TOKEN_FILE)
    if not tok:
        tok = _feedback_gh_hosts_token()
    if tok and not any(c.isspace() for c in tok):
        cached.update(token=tok, at=now)
        return tok
    return ""


def _feedback_api_call(token: str) -> list[dict]:
    cmd = ["curl", "-4", "-sS", "--connect-timeout", "3", "--max-time", "7",
           "-H", "Accept: application/vnd.github+json",
           "-H", "User-Agent: fnmedia-ext-admin"]
    cfg = None
    if token:
        cmd += ["--config", "-"]
        cfg = f'header = "Authorization: Bearer {token}"\n'
    cmd.append(_FEEDBACK_API)
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=9,
                          check=False, input=cfg)
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or "curl failed").strip()[:200])
    try:
        data = json.loads(proc.stdout)
    except ValueError as exc:
        raise RuntimeError(f"feedback api returned invalid json: {exc}") from exc
    if not isinstance(data, list):
        msg = ""
        if isinstance(data, dict):
            msg = str(data.get("message") or "")
        raise RuntimeError(f"feedback api returned non-list: {msg[:160]}")
    return data


def _feedback_fetch_sync() -> list[dict]:
    """用 curl -4 拉取反馈 Issue 列表（Python TLS 在本机 IPv6 下易超时）。

    优先带 GitHub token，避免共享出口 IP 的匿名 60 次/小时限流；token
    通过 curl 标准输入配置传入，不出现在进程 argv / 日志中。
    """
    token = _feedback_token()
    try:
        data = _feedback_api_call(token)
    except RuntimeError as exc:
        if token and "Bad credentials" in str(exc):
            _FEEDBACK_TOKEN_CACHE.update(token="", at=0.0)
            data = _feedback_api_call("")
        else:
            raise
    out = []
    for it in data:
        if not isinstance(it, dict) or it.get("pull_request"):
            continue
        try:
            num = int(it.get("number") or 0)
        except (TypeError, ValueError):
            continue
        if num <= 0 or num == _FEEDBACK_POOL_ISSUE:
            continue
        labels = [str(x.get("name")) for x in (it.get("labels") or [])
                  if isinstance(x, dict) and x.get("name")]
        user = it.get("user") if isinstance(it.get("user"), dict) else {}
        out.append({
            "number": num,
            "title": str(it.get("title") or "")[:200],
            "state": str(it.get("state") or "open"),
            "comments": int(it.get("comments") or 0),
            "user": str(user.get("login") or ""),
            "labels": labels,
            "updated_at": str(it.get("updated_at") or ""),
            "html_url": str(it.get("html_url") or ""),
        })
    return out


def _feedback_create_issue_sync(title: str, body: str) -> dict:
    """通过 GitHub REST 创建反馈 Issue。

    token 走 curl 标准输入配置，正文走临时文件，二者都不进入 argv。
    """
    token = _feedback_token()
    if not token:
        raise RuntimeError("管理端未配置 GitHub 写入令牌，暂时无法提交")
    payload = {"title": title, "body": body, "labels": ["feedback"]}
    tmp_path = ""
    try:
        with tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", suffix=".json", prefix="fnmedia-feedback-",
                delete=False) as fh:
            fh.write(json.dumps(payload, ensure_ascii=False))
            tmp_path = fh.name
        cmd = ["curl", "-4", "-sS", "--connect-timeout", "3",
               "--max-time", "12", "-X", "POST",
               "-H", "Accept: application/vnd.github+json",
               "-H", "Content-Type: application/json",
               "-H", "User-Agent: fnmedia-ext-admin",
               "--config", "-", "--data-binary", "@" + tmp_path,
               _FEEDBACK_SUBMIT_API]
        cfg = f'header = "Authorization: Bearer {token}"\n'
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15,
                              check=False, input=cfg)
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or "curl failed").strip()[:200])
        try:
            data = json.loads(proc.stdout)
        except ValueError as exc:
            raise RuntimeError(f"GitHub 返回了无效响应：{exc}") from exc
        if not isinstance(data, dict):
            raise RuntimeError("GitHub 返回了无效响应")
        html_url = str(data.get("html_url") or "")
        try:
            num = int(data.get("number") or 0)
        except (TypeError, ValueError):
            num = 0
        if num > 0 and html_url:
            return {"number": num, "url": html_url}
        msg = str(data.get("message") or "").strip()
        if "Bad credentials" in msg:
            _FEEDBACK_TOKEN_CACHE.update(token="", at=0.0)
            msg = "GitHub 令牌无效或已过期"
        elif "not accessible" in msg or "Resource not accessible" in msg:
            msg = "GitHub 令牌没有创建 Issue 权限"
        elif not msg:
            msg = "GitHub 未返回 Issue 地址"
        raise RuntimeError(msg[:200])
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


# 处理完成后我们只在 Issue 上打 ack 标签、不关闭 Issue（关闭由反馈人自己决定），
# 因此只按 state 判待处理会把已处理的问题永远显示成「待处理」。
_FEEDBACK_HANDLED_LABELS = {"主理鱼:已处理", "主理鱼-已处理", "已处理", "handled"}


def _feedback_handled(issue: dict) -> bool:
    if str(issue.get("state") or "") == "closed":
        return True
    for name in issue.get("labels") or []:
        if str(name).strip() in _FEEDBACK_HANDLED_LABELS:
            return True
    return False


def _feedback_payload(issues: list[dict], fetched_at: float,
                      stale: bool) -> dict:
    issues = [dict(x, handled=_feedback_handled(x)) for x in issues]
    pending = sum(1 for x in issues if not x["handled"])
    return {"code": 0, "msg": "", "data": {
        "issues": issues, "fetched_at": fetched_at, "pending": pending,
        "stale": bool(stale), "pool": (
            "https://github.com/yujian0815/fnmedia-ext/issues/"
            f"{_FEEDBACK_POOL_ISSUE}")}}


async def _feedback_refresh_bg() -> None:
    """后台刷新反馈池；旧缓存先返回，避免管理页首页被 GitHub 网络拖住。"""
    global _FEEDBACK_REFRESH_TASK
    cached = _FEEDBACK_CACHE
    try:
        async with _FEEDBACK_LOCK:
            if cached["at"] and time.time() - cached["at"] < _FEEDBACK_TTL:
                return
            try:
                issues = await asyncio.wait_for(
                    asyncio.to_thread(_feedback_fetch_sync), timeout=12)
            except Exception as exc:  # noqa: BLE001
                cached["error"] = f"{type(exc).__name__}: {str(exc)[:160]}"
                return
            cached.update(at=time.time(), issues=issues, error="")
    finally:
        _FEEDBACK_REFRESH_TASK = None


def _feedback_kick_refresh() -> None:
    global _FEEDBACK_REFRESH_TASK
    if _FEEDBACK_REFRESH_TASK is None or _FEEDBACK_REFRESH_TASK.done():
        _FEEDBACK_REFRESH_TASK = asyncio.create_task(_feedback_refresh_bg())


@app.get("/v/api/ext/feedback/list")
async def ext_feedback_list(request: Request):
    force = request.query_params.get("force") in ("1", "true", "yes")
    cached = _FEEDBACK_CACHE
    now = time.time()
    if not force and cached["at"]:
        if now - cached["at"] < _FEEDBACK_TTL:
            return _feedback_payload(cached["issues"], cached["at"], False)
        # stale-while-revalidate：先给上次结果，后台再拉，首页不被网络阻塞。
        _feedback_kick_refresh()
        return _feedback_payload(cached["issues"], cached["at"],
                                 bool(cached["error"]))
    async with _FEEDBACK_LOCK:
        now = time.time()
        if not force and cached["at"] and now - cached["at"] < _FEEDBACK_TTL:
            return _feedback_payload(cached["issues"], cached["at"], False)
        try:
            issues = await asyncio.wait_for(
                asyncio.to_thread(_feedback_fetch_sync), timeout=12)
        except Exception as exc:  # noqa: BLE001
            cached["error"] = f"{type(exc).__name__}: {str(exc)[:160]}"
            if cached["at"]:
                return _feedback_payload(cached["issues"], cached["at"], True)
            return {"code": 1, "msg": "反馈池暂时不可达",
                    "data": {"issues": [], "fetched_at": 0.0, "pending": 0,
                             "stale": True,
                             "pool": ("https://github.com/yujian0815/"
                                      f"fnmedia-ext/issues/"
                                      f"{_FEEDBACK_POOL_ISSUE}")}}
        cached.update(at=time.time(), issues=issues, error="")
        return _feedback_payload(issues, cached["at"], False)


@app.post("/v/api/ext/feedback/submit")
async def ext_feedback_submit(request: Request):
    """管理台直接提交反馈，由服务端创建 GitHub Issue（管理页不跳转 GitHub）。"""
    try:
        length = int(request.headers.get("content-length") or 0)
    except ValueError:
        length = 0
    if length > 20000:
        return {"code": 1, "msg": "反馈内容过长"}
    try:
        raw = await request.json()
    except Exception:  # noqa: BLE001
        return {"code": 1, "msg": "请求格式不正确"}
    if not isinstance(raw, dict):
        return {"code": 1, "msg": "请求格式不正确"}
    title = " ".join(str(raw.get("title") or "").split()).strip()
    detail = str(raw.get("body") or "").strip()
    kind = str(raw.get("kind") or "").strip()[:40]
    if len(title) < 4:
        return {"code": 1, "msg": "请填写至少 4 个字的标题"}
    if len(title) > 100:
        title = title[:100]
    if len(detail) < 10:
        return {"code": 1, "msg": "请填写至少 10 个字的详细描述"}
    if len(detail) > 6000:
        return {"code": 1, "msg": "详细描述最多 6000 字"}

    client = (request.client.host if request.client else "unknown")[:64]
    now = time.time()
    async with _FEEDBACK_SUBMIT_LOCK:
        last = _FEEDBACK_SUBMIT_LAST.get(client, 0.0)
        if now - last < _FEEDBACK_SUBMIT_INTERVAL:
            wait = int(_FEEDBACK_SUBMIT_INTERVAL - (now - last)) + 1
            return {"code": 1, "msg": f"提交太频繁，请 {wait} 秒后再试"}
        _FEEDBACK_SUBMIT_LAST[client] = now
        if len(_FEEDBACK_SUBMIT_LAST) > 512:
            for key, ts in list(_FEEDBACK_SUBMIT_LAST.items()):
                if now - ts > 3600:
                    _FEEDBACK_SUBMIT_LAST.pop(key, None)

    meta = ("\n\n---\n**管理台自动附加**\n"
            f"- 类型：{kind or '未选择'}\n"
            f"- 服务版本：v{updater.current_version()}\n"
            f"- 提交时间：{time.strftime('%Y-%m-%d %H:%M:%S')}\n"
            "- 来源：管理后台首页")
    body = detail + meta
    try:
        created = await asyncio.wait_for(
            asyncio.to_thread(_feedback_create_issue_sync,
                              "[管理台] " + title, body), timeout=18)
    except Exception as exc:  # noqa: BLE001
        async with _FEEDBACK_SUBMIT_LOCK:
            if _FEEDBACK_SUBMIT_LAST.get(client) == now:
                _FEEDBACK_SUBMIT_LAST.pop(client, None)
        msg = str(exc) or type(exc).__name__
        if "timed out" in msg.lower() or "timeout" in msg.lower():
            msg = "GitHub 暂时不可达，请稍后重试"
        return {"code": 1, "msg": msg[:200]}

    # 直接并入缓存，前端刷新时无需再等 GitHub；下一轮轮询会自然校正。
    issue = {
        "number": created["number"],
        "title": "[管理台] " + title,
        "state": "open",
        "comments": 0,
        "user": "",
        "labels": ["feedback"],
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "html_url": created["url"],
    }
    cached = _FEEDBACK_CACHE
    cached["issues"] = [issue] + [
        x for x in (cached.get("issues") or [])
        if x.get("number") != issue["number"]]
    cached["at"] = time.time()
    cached["error"] = ""
    return {"code": 0, "msg": "", "data": created}


@app.get("/v/api/ext/status")
async def ext_status(request: Request):
    overrides = config.get().get("source_priority") or {}
    priorities = {s["id"]: providers.source_priority(s, overrides)
                  for s in config.all_sources()}
    payload = {"ok": True,
               "takeover_active": True,
               "version": updater.current_version(),
               "config": _status_config_dto(config.get(), _guard_jar_hints()),
               "source_priority": priorities,
               "cached_titles": len(store._titles),
               "folder_title_noise_match": _folder_noise_hits(),
               "relay_link_resolve_miss": dict(_RELAY_LINK_MISS),
               **{k: int(v) for k, v in _RELAY_SEEK_METRICS.items()},
               "relay_storage": _relay_storage_status(),
               "relay_dead_tombstones": len(_RELAY_DEAD_GENERATIONS),
               "hot": hot_cache.status(),
               "charts": chart_cache.status(),
               "catalog": catalog.status(),
               "catalog_diag": _catalog_diag()}
    return payload


# --------------------------------------------------------------- 版本更新
@app.get("/v/api/ext/update/check")
async def ext_update_check(request: Request):
    force = request.query_params.get("force") in ("1", "true", "yes")
    return await updater.check(force=force)


@app.get("/v/api/ext/update/status")
async def ext_update_status(request: Request):
    return updater.status()


@app.post("/v/api/ext/update/channel")
async def ext_update_channel(request: Request):
    """切换更新通道（stable=正式版 / beta=含预发布）并立即按新通道重新检查。
    Moo 商店始终只推正式版；beta 通道由本更新器直连 GitHub Release 提供。"""
    try:
        body = await request.json()
    except Exception:
        body = {}
    ch = str(body.get("channel", "")).strip().lower()
    if ch not in ("stable", "beta"):
        return JSONResponse({"code": 400, "msg": "channel 须为 stable 或 beta"},
                            status_code=400)
    if config.get().get("update_channel") != ch:
        config.save({"update_channel": ch})
    return await updater.check(force=True)


@app.get("/v/api/ext/tmdb/test")
async def ext_tmdb_test(request: Request):
    """测试 TMDB 连接与 key 有效性（官方 API 搜索一部已知影片）。"""
    import tmdb
    if not tmdb._key():
        return {"code": 1, "msg": "未配置 TMDB API Key"}
    res = await asyncio.to_thread(tmdb._get, "/search/movie",
                                  {"query": "Inception"})
    if res and res.get("results"):
        return {"code": 0, "msg": "TMDB 连接正常",
                "enabled": tmdb.enabled()}
    return {"code": 1, "msg": "TMDB 连接失败或 Key 无效"}


@app.get("/v/api/ext/douban/test")
async def ext_douban_test(request: Request):
    """测试豆瓣移动公开接口（免 Key，仅官方 subject_suggest）。

    结论要能区分「网络不可达 / HTTP 错误 / 200 空结果（限流）」：豆瓣被限流时
    仍回 200 + 空数组，旧实现一律报「豆瓣连接失败」，用户无法判断是网络还是
    被限流，也无从得知插件会自动暂停重试（#157）。
    """
    import douban

    info = await asyncio.to_thread(douban.probe)
    ok = bool(info.get("ok"))
    why = str(info.get("reason") or "")
    rows = int(info.get("rows") or 0)
    ms = int(info.get("elapsed_ms") or 0)
    if ok:
        msg = "豆瓣连接正常（免 Key，%d 条，%dms）" % (rows, ms)
        if info.get("detail"):
            msg += "（%s）" % info["detail"]
    elif why == "empty":
        left = int(info.get("cooldown_left") or 0)
        msg = ("豆瓣接口可达，但返回 0 条结果（%dms）——本机 IP 被限流/软封禁时就是这样；"
               "%s" % (ms, ("已自动暂停 %d 秒后重试。" % left) if left
                       else "连续空结果会自动暂停 5 分钟再试，封面会先回落到源图或片名海报。"))
    elif why == "http":
        msg = "豆瓣接口返回 HTTP %d（%s）" % (
            int(info.get("status") or 0), info.get("error") or "非 200")
    else:
        msg = "豆瓣接口不可达：%s" % (info.get("error") or "DNS/网络/代理问题")
    on = douban.enabled()
    if not on:
        msg += "（注意：元数据设置里豆瓣未启用或 TMDB 总开关关闭，插件不会用豆瓣数据）"
    return {"code": 0 if ok else 1, "msg": msg, "enabled": on, "data": info}


@app.post("/v/api/ext/update/now")
async def ext_update_now(request: Request):
    # 仅管理台显式触发；下载校验后交给 fnOS 应用中心正规升级（会短暂重启服务）。
    # 该动作具备系统级副作用，要求显式确认 + 自定义头（跨站简单请求无法携带，
    # 起到 CSRF 防护作用）；只读的检查/状态接口不加此限制。
    try:
        body = await request.json()
    except Exception:
        body = {}
    if request.headers.get("x-fnmedia-admin") != "1" or body.get("confirm") is not True:
        return JSONResponse({"code": 403,
                             "msg": "需要在管理页显式确认后才能执行更新"},
                            status_code=403)
    return await updater.start_update()


@app.post("/v/api/ext/source/priority")
async def ext_source_priority(request: Request):
    body = await request.json()
    mapping = body.get("priority") if isinstance(body.get("priority"), dict) else body
    ok, msg = config.set_source_priority(mapping if isinstance(mapping, dict) else {})
    if "prefer_quality_source" in body:
        config.save({"prefer_quality_source": bool(body["prefer_quality_source"])})
    return {"code": 0 if ok else 400, "msg": msg,
            "data": {"source_priority": config.source_priorities()}}


def _virtual_lib_list() -> list[dict]:
    """供管理台展示的虚拟媒体库清单（榜单/海量/单源/加固/网盘），含显隐与排序。"""
    out = []
    out.append({"guid": T4_LIB_GUID, "key": "t4", "title": T4_LIB_TITLE,
                "kind": "t4", "group": "t4", "group_on": bool(_t4_sources()),
                "count": len(_t4_sources())})
    # 榜单四库
    for cat, title, _c in chartmod.CHART_CATEGORIES:
        out.append({"guid": CHART_LIB_GUIDS[cat],
                    "key": vlibs.make_key(vlibs.K_CHART, cat),
                    "title": title, "kind": "chart", "group": "hot",
                    "group_on": charts_enabled(),
                    "count": len(chart_cache.items(cat))})
    # 海量四库
    for cat, title, _c in catalogmod.CATALOG_CATEGORIES:
        out.append({"guid": CATALOG_LIB_GUIDS[cat],
                    "key": vlibs.make_key(vlibs.K_CATALOG, cat),
                    "title": title, "kind": "catalog", "group": "catalog",
                    "group_on": catalog_enabled() and catalog.available(cat),
                    "count": catalog.total(cat) if catalog.available(cat) else 0})
    # 单源独立库
    for s in standalone_sources_active():
        out.append({"guid": standalone_lib_guid(s["id"]),
                    "key": vlibs.make_key(vlibs.K_STANDALONE, s["id"]),
                    "title": standalone_lib_name(s), "kind": "standalone",
                    "group_on": True, "source": s["id"],
                    "count": 0})

    hidden = vlibs.hidden_libs()
    pinned = config.pinned_lib_guids()
    order = vlibs.lib_order()
    for d in out:
        d["hidden"] = d["key"] in hidden
        d["pinned"] = d["guid"] in pinned
        try:
            d["order"] = order.index(d["key"])
        except ValueError:
            d["order"] = -1
    # 默认顺序输出（管理端可据 order 自行排）
    return out


@app.get("/v/api/ext/libs")
async def ext_libs(request: Request):
    return {"code": 0, "msg": "", "data": {
        "hot_enabled": charts_enabled(),
        "catalog_enabled": catalog_enabled(),
        "placement": vlibs.lib_placement_default(),
        "anchor": vlibs.lib_anchor(),
        "order": vlibs.lib_order(),
        "libs": _virtual_lib_list()}}


@app.post("/v/api/ext/catalog/refresh")
async def ext_catalog_refresh(request: Request):
    """手动重建海量四库分类路由（后台执行，不阻塞请求）。"""
    if getattr(catalog, "_refreshing", False):
        return {"code": 0, "msg": "正在建库", "data": _catalog_diag()}
    _log.info("catalog manual refresh: %s", _catalog_diag()["reason"] or "routes ok")
    _bg_task(catalog.refresh_routes(config.enabled_sources()))
    return {"code": 0, "msg": "", "data": _catalog_diag()}


@app.post("/v/api/ext/lib/visibility")
async def ext_lib_visibility(request: Request):
    """单库显示开关：{key, hidden:true|false}"""
    body = await request.json()
    key = str(body.get("key") or "").strip()
    if not key:
        return JSONResponse({"code": 400, "msg": "缺少 key", "data": None})
    hidden = bool(body.get("hidden"))
    vlibs.set_hidden(key, hidden)
    # 立即失效首屏计数（下一轮轮询按新的显隐重建），再后台补一次数据。
    _reset_mediadb_sum_cache()
    _schedule_lib_refresh(key)
    return {"code": 0, "msg": "",
            "data": {"hidden": sorted(vlibs.hidden_libs())}}


@app.post("/v/api/ext/lib/order")
async def ext_lib_order(request: Request):
    """调整虚拟库顺序与相对本地库位置。

    入参：{order:[key...], placement:"front"|"back"}（均可选）
    """
    body = await request.json()
    if isinstance(body.get("order"), list):
        vlibs.set_order([str(x) for x in body["order"]])
    placement = str(body.get("placement") or "").strip()
    if placement in ("front", "back", "after"):
        patch = {"lib_placement": placement}
        if "anchor" in body:
            patch["lib_anchor"] = str(body.get("anchor") or "")[:120]
        config.save(patch)
    return {"code": 0, "msg": "", "data": {
        "order": vlibs.lib_order(),
        "placement": vlibs.lib_placement_default(),
        "anchor": vlibs.lib_anchor()}}


@app.get("/v/api/ext/local-libs")
async def ext_local_libs(request: Request):
    """飞牛本地媒体库清单（复用当前浏览器登录态向官方查询），供排序锚点选择。"""
    try:
        up = await forward_upstream(request)
        payload = await _json_from_upstream(up)
        rows = (payload or {}).get("data")
        virt = _all_virtual_guids()
        out = []
        if isinstance(rows, list):
            for d in rows:
                if d.get("guid") in virt:
                    continue
                out.append({"guid": d.get("guid"), "title": d.get("title") or ""})
        return {"code": 0, "msg": "", "data": out}
    except Exception as exc:
        return {"code": 0, "msg": "", "data": [], "note": str(exc)[:120]}


def _all_virtual_guids() -> set:
    g = set(CHART_LIB_GUIDS.values()) | set(CATALOG_LIB_GUIDS.values()) | \
        {standalone_lib_guid(s["id"]) for s in config.all_sources()}
    return g


# ------------------------------------------------------------ 子账号授权
@app.get("/v/api/ext/accounts")
async def ext_accounts(request: Request):
    """列出飞牛影视账号及其库授权，供管理页配置。"""
    users = fnusers.list_users()
    acl = vlibs._acl()
    for u in users:
        u["acl"] = acl.get(u["guid"])  # None=默认；[]=全禁
    return {"code": 0, "msg": "", "data": {
        "users": users,
        "default_visible": bool(config.get().get("acl_default_visible", True)),
        "default_online": bool(config.get().get("acl_default_online", True)),
        "libs": [{"key": d["key"], "title": d["title"]}
                 for d in _virtual_lib_list()]}}


@app.post("/v/api/ext/account/acl")
async def ext_account_acl(request: Request):
    """设置账号授权：{guid, allow:[key...含可选 __online__]|null, default_visible?, default_online?}"""
    body = await request.json()
    guid = str(body.get("guid") or "").strip()
    if guid:
        allow = body.get("allow")
        if allow is None:
            vlibs.set_account_acl(guid, None)
        elif isinstance(allow, list):
            vlibs.set_account_acl(guid, [str(x) for x in allow])
        else:
            return JSONResponse({"code": 400, "msg": "allow 须为数组或 null",
                                 "data": None})
    patch = {}
    if "default_visible" in body:
        patch["acl_default_visible"] = bool(body["default_visible"])
    if "default_online" in body:
        patch["acl_default_online"] = bool(body["default_online"])
    if patch:
        config.save(patch)
    return {"code": 0, "msg": "", "data": {"acl": vlibs._acl()}}


@app.post("/v/api/ext/lib/pin")
async def ext_lib_pin(request: Request):
    body = await request.json()
    guid = str(body.get("guid") or "")
    on = bool(body.get("pinned"))
    ok, msg = config.set_lib_pinned(guid, on)
    return {"code": 0 if ok else 400, "msg": msg,
            "data": {"pinned_libs": sorted(config.pinned_lib_guids())}}


@app.post("/v/api/ext/hot/refresh")
async def ext_hot_refresh(request: Request):
    await chart_cache.refresh(force=True)
    try:
        if catalog.routes_stale():
            await asyncio.wait_for(
                catalog.refresh_routes(config.enabled_sources()), timeout=90)
    except Exception:
        pass
    return {"code": 0, "msg": "", "data": chart_cache.status()}


@app.get("/v/api/ext/online")
async def ext_online(q: str = "", limit: int = 200):
    items = []
    for g, b in store._titles.items():
        items.append({
            "guid": g, "title": b.get("title"), "year": b.get("year"),
            "area": b.get("area"), "remarks": b.get("remarks"),
            "score": b.get("score"), "provider": b.get("online_id", "").split(":")[0],
            "episodes": sum(len(e) for e in b.get("lines", {}).values()),
            "poster": b.get("poster"),
        })
    items.sort(key=lambda x: x.get("year") or "", reverse=True)
    if q:
        items = [x for x in items if q.lower() in (x["title"] or "").lower()]
    return {"code": 0, "data": items[:limit]}


@app.post("/v/api/ext/config")
async def ext_set_config(request: Request):
    body = await request.json()
    allowed = {
        "max_per_keyword", "filter_junk", "junk_keywords", "online_first",
        "hot_library_enabled", "hot_library_title", "hot_limit",
        "hot_per_source", "hot_pages_per_source", "hot_refresh_interval",
        "titles_cache_max_entries", "titles_cache_max_mb",
        "titles_flush_debounce",
        "catalog_library_enabled",
        "catalog_ethics_enabled",
        "t4_library_enabled",
        "prefer_quality_source",
        "auto_best_source",
        "line_fastest", "line_fastest_max", "line_fastest_timeout",
        "line_fastest_prefer", "line_fastest_budget", "main_ready_budget",
        "line_autofail",
        "browse_fill_lines_enabled",
        "prewarm_mode",
        "direct_play_enabled", "direct_play_probe",
        "pan_cache_cleanup_enabled", "pan_cache_ttl_hours",
        "pan_cache_cleanup_interval_hours",
        "update_proxy", "update_channel",
        "tmdb_enabled", "tmdb_api_key", "tmdb_libs", "douban_enabled",
        "tmdb_proxy",
        # 1.4.6 合并上游后新增的配置项
        "play_bitrate_mode", "play_bitrate_cap_kbps",
        "line_names", "standalone_fixed_total",
        "search_line_wall", "search_indie_libs",
        "danmaku_enabled", "danmaku_autostart", "danmaku_port", "danmaku_api_base",
        "danmaku_native_sub", "danmaku_sub_offset",
    }
    patch = {k: v for k, v in body.items() if k in allowed}
    if "danmaku_port" in patch:
        try:
            patch["danmaku_port"] = max(1024, min(65535, int(float(patch["danmaku_port"]))))
        except (TypeError, ValueError):
            patch.pop("danmaku_port", None)
    if "danmaku_api_base" in patch:
        _dmv = str(patch.get("danmaku_api_base") or "").strip().rstrip("/")
        if _dmv and not (_dmv.startswith("http://") or _dmv.startswith("https://")):
            return JSONResponse({"code": 400, "msg": "外部实例地址需以 http:// 或 https:// 开头",
                                 "data": None})
        patch["danmaku_api_base"] = _dmv[:300]
    for _dmk in ("danmaku_enabled", "danmaku_autostart", "danmaku_native_sub"):
        if _dmk in patch:
            patch[_dmk] = bool(patch[_dmk])
    if "danmaku_sub_offset" in patch:
        try:
            patch["danmaku_sub_offset"] = max(-600, min(600, int(float(patch["danmaku_sub_offset"]))))
        except (TypeError, ValueError):
            patch.pop("danmaku_sub_offset", None)
    if "prewarm_mode" in patch:
        # 只允许两种预热方式，非法值回退默认 realtime（方案A）
        patch["prewarm_mode"] = "persist" if str(patch["prewarm_mode"]) == "persist" else "realtime"
    if "hot_library_title" in patch:
        patch["hot_library_title"] = str(patch["hot_library_title"]).strip()[:20] or HOT_DEFAULT_TITLE
    if "hot_limit" in patch:
        patch["hot_limit"] = max(60, min(800, int(patch["hot_limit"])))
    if "hot_per_source" in patch:
        patch["hot_per_source"] = max(20, min(240, int(patch["hot_per_source"])))
    if "hot_pages_per_source" in patch:
        patch["hot_pages_per_source"] = max(1, min(10, int(patch["hot_pages_per_source"])))
    if "hot_refresh_interval" in patch:
        patch["hot_refresh_interval"] = max(1 * 3600, min(24 * 3600,
                                                          int(patch["hot_refresh_interval"])))
    # issue #42：titles.json 缓存策略钳制（非法输入忽略该项）
    try:
        if "titles_cache_max_entries" in patch:
            patch["titles_cache_max_entries"] = max(
                100, min(20000, int(patch["titles_cache_max_entries"])))
        if "titles_cache_max_mb" in patch:
            patch["titles_cache_max_mb"] = max(
                0, min(512, float(patch["titles_cache_max_mb"])))
        if "titles_flush_debounce" in patch:
            patch["titles_flush_debounce"] = max(
                0, min(120, float(patch["titles_flush_debounce"])))
    except (TypeError, ValueError):
        for k in ("titles_cache_max_entries", "titles_cache_max_mb",
                  "titles_flush_debounce"):
            patch.pop(k, None)
    # 秘密字段write-only：空/缺省保持，显式clear才删除，响应永不回显原值。
    clear_secrets = {str(v) for v in (body.get("clear_secrets") or [])}
    for secret_key in ("update_proxy", "tmdb_api_key"):
        if body.get(f"clear_{secret_key}") is True or secret_key in clear_secrets:
            patch[secret_key] = ""
        elif not str(patch.get(secret_key) or "").strip():
            patch.pop(secret_key, None)
    if "update_proxy" in patch:
        pu = str(patch["update_proxy"]).strip()[:300]
        if pu and not re.match(r"^(https?|socks5h?)://", pu):
            return JSONResponse({"code": 400, "msg": "更新代理地址无效"}, status_code=400)
        patch["update_proxy"] = pu
    if "tmdb_proxy" in patch:
        # TMDB 专用代理（api.themoviedb.org / image.tmdb.org）；空=直连。
        tp = str(patch["tmdb_proxy"]).strip()[:300]
        if tp and not re.match(r"^(https?|socks5h?)://", tp):
            return JSONResponse({"code": 400, "msg": "TMDB 代理地址无效"},
                                status_code=400)
        patch["tmdb_proxy"] = tp
    if "update_channel" in patch:
        ch = str(patch["update_channel"]).strip().lower()
        if ch in ("stable", "beta"):
            patch["update_channel"] = ch
        else:
            patch.pop("update_channel", None)
    if "tmdb_enabled" in patch:
        patch["tmdb_enabled"] = bool(patch["tmdb_enabled"])
    if "douban_enabled" in patch:
        patch["douban_enabled"] = bool(patch["douban_enabled"])
    if "tmdb_api_key" in patch:
        tk = str(patch["tmdb_api_key"]).strip()[:64]
        if tk and not re.match(r"^[0-9a-fA-F]{32}$", tk):
            return JSONResponse({"code": 400, "msg": "TMDB API Key 格式无效"}, status_code=400)
        patch["tmdb_api_key"] = tk
    if "tmdb_libs" in patch:
        # TMDB 识别库白名单：字符串数组（库类型或具体库键）；非法输入忽略该项。
        # 空数组合法=所有库都不识别；后期管理页按库开关写这里。
        vl = patch["tmdb_libs"]
        if isinstance(vl, list):
            patch["tmdb_libs"] = [str(x).strip()[:80] for x in vl
                                  if isinstance(x, str) and str(x).strip()][:200]
        else:
            patch.pop("tmdb_libs", None)
    if "pan_cache_ttl_hours" in patch:
        try:
            # 允许 1 小时 ~ 30 天
            patch["pan_cache_ttl_hours"] = max(
                1, min(720, int(float(patch["pan_cache_ttl_hours"]))))
        except (TypeError, ValueError):
            patch.pop("pan_cache_ttl_hours", None)
    if "pan_cache_cleanup_enabled" in patch:
        patch["pan_cache_cleanup_enabled"] = bool(
            patch["pan_cache_cleanup_enabled"])
    if "pan_cache_cleanup_interval_hours" in patch:
        try:
            # 定时清理间隔：1 小时 ~ 7 天
            patch["pan_cache_cleanup_interval_hours"] = max(
                1, min(168, int(float(patch["pan_cache_cleanup_interval_hours"]))))
        except (TypeError, ValueError):
            patch.pop("pan_cache_cleanup_interval_hours", None)
    for _bk in ("direct_play_enabled", "direct_play_probe",
                "browse_fill_lines_enabled",
                "search_line_wall", "search_indie_libs"):
        if _bk in patch:
            patch[_bk] = bool(patch[_bk])
    if "play_bitrate_mode" in patch:
        _pm = str(patch["play_bitrate_mode"] or "auto").strip().lower()
        patch["play_bitrate_mode"] = _pm if _pm in ("auto", "high", "low") else "auto"
    if "play_bitrate_cap_kbps" in patch:
        try:
            patch["play_bitrate_cap_kbps"] = max(
                0, min(100000, int(float(patch["play_bitrate_cap_kbps"]))))
        except (TypeError, ValueError):
            patch.pop("play_bitrate_cap_kbps", None)
    if "standalone_fixed_total" in patch:
        try:
            patch["standalone_fixed_total"] = max(
                0, min(20000, int(float(patch["standalone_fixed_total"]))))
        except (TypeError, ValueError):
            patch.pop("standalone_fixed_total", None)
    if "line_names" in patch:
        _ln = patch["line_names"]
        if isinstance(_ln, dict):
            patch["line_names"] = {str(k).strip()[:80]: str(v).strip()[:40]
                                   for k, v in _ln.items()
                                   if isinstance(k, str) and str(k).strip()
                                   and isinstance(v, str) and str(v).strip()}
        else:
            patch.pop("line_names", None)
    sources_changed = False
    if "sources" in body and isinstance(body["sources"], list):
        cur = {s["id"]: s for s in config.all_sources()}
        for ch in body["sources"]:
            sid = ch.get("id")
            if sid in cur:
                if isinstance(ch.get("enabled"), bool) and \
                        cur[sid].get("enabled") != ch["enabled"]:
                    cur[sid]["enabled"] = ch["enabled"]
                    sources_changed = True
                if isinstance(ch.get("standalone"), bool) and \
                        bool(cur[sid].get("standalone")) != ch["standalone"]:
                    cur[sid]["standalone"] = ch["standalone"] and cur[sid].get("kind") != "t4"
                    sources_changed = True
                if isinstance(ch.get("loose_filter"), bool):
                    cur[sid]["loose_filter"] = ch["loose_filter"]
                if isinstance(ch.get("adult"), bool) and ch["adult"]:
                    # 通道同步只能"保持"已有成人分类，不能把普通内容源变成成人源；
                    # 成人分类的唯一入口是管理端显式成人开关（见 config）。
                    cur[sid]["adult"] = bool(cur[sid].get("adult")) and \
                        bool(cur[sid].get("standalone"))
        patch["sources"] = list(cur.values())
    config.save(patch)
    _search_cache.clear(); _AGG_CACHE.clear()
    # 方案B 开关切换：即时启用/停用冠军线记忆持久化
    if "prewarm_mode" in patch:
        try:
            linepredict.set_persist(patch["prewarm_mode"] == "persist")
        except Exception:
            pass
    if sources_changed or "catalog_ethics_enabled" in patch:
        # 伦理片开关切换需重建细分类路由（开=纳入伦理片，关=移除）。
        _schedule_routes_refresh()
    return {"code": 0, "msg": "saved"}


@app.post("/v/api/ext/subscription-proxy")
async def ext_set_subscription_proxy(request: Request):
    """设置/清空「仅拉取订阅资源」的代理（订阅配置与 DRPY JavaScript 规则）。

    播放、搜索、CMS 探测不走此代理。body: {"proxy":"http://user:pass@host:port"或""}
    会即时保存并用该代理探测一次（拉一个轻量 URL），返回连通结果。
    """
    body = await request.json()
    raw_proxy = body.get("proxy")
    if body.get("clear") is not True and not str(raw_proxy or "").strip():
        return {"code": 0, "msg": "unchanged",
                "data": {"has_proxy": bool(config.get().get("subscription_proxy")), "mode": "on"}}
    px = "" if body.get("clear") is True else str(raw_proxy or "").strip()
    ok, msg = config.set_subscription_proxy(px)
    if not ok:
        return JSONResponse({"code": 400, "msg": msg}, status_code=400)
    # 实测连通：经该代理拉一个小资源（默认 GitHub generate_204），失败也保存但提示
    test_ok, test_msg = False, ""
    import subfetch
    if px:
        try:
            import httpx as _httpx
            with _httpx.Client(trust_env=False, verify=False, timeout=12,
                               **subfetch._proxy_kwargs(px)) as cli:
                rr = cli.get("https://www.gstatic.com/generate_204")
                test_ok = rr.status_code in (200, 204)
                test_msg = f"HTTP {rr.status_code}"
        except Exception as exc:  # noqa: BLE001
            test_msg = f"{type(exc).__name__}: {str(exc)[:100]}"
    return {"code": 0, "msg": "",
            "data": {"has_proxy": bool(subfetch.subscription_proxy()),
                     "test_ok": (True if not px else test_ok),
                     "test_msg": ("直连（未设置代理）" if not px else test_msg)}}


@app.post("/v/api/ext/source-proxy")
async def ext_set_source_proxy(request: Request):
    """设置/清空「访问资源站取源」专用代理（搜索/分类/测速/解析；视频流仍直连）。

    issue #30：部分运营商直连资源站超时/被墙。保存后即时用该代理对一个内置源做
    一次轻量测速，返回连通结果（失败也保存，由用户自行决定）。"""
    body = await request.json()
    raw_proxy = body.get("proxy")
    if body.get("clear") is not True and not str(raw_proxy or "").strip():
        return {"code": 0, "msg": "unchanged",
                "data": {"has_proxy": bool(config.get().get("source_proxy")),
                         "mode": config.source_proxy_mode()}}
    px = "" if body.get("clear") is True else str(raw_proxy or "").strip()
    ok, msg = config.set_source_proxy(px)
    if not ok:
        return JSONResponse({"code": 400, "msg": msg}, status_code=400)
    # 代理模式：off/on/auto（缺省保持不变）
    if body.get("mode") is not None:
        mok, mmsg = config.set_source_proxy_mode(str(body.get("mode")))
        if not mok:
            return JSONResponse({"code": 400, "msg": mmsg}, status_code=400)
    mode = config.source_proxy_mode()
    # 切换模式或改代理时，清空 auto 学习到的"需代理主机"，避免旧判断残留
    netutil.clear_proxy_hosts()
    test_ok, test_msg = False, ""
    if px:
        try:
            import time as _t
            src = next((s for s in config.enabled_sources()
                        if s.get("api", "").startswith("http")), None)
            api = (src or {}).get("api", "")
            t0 = _t.monotonic()
            async with netutil.async_client(timeout=10.0, px=px) as cli:
                rr = await cli.get(api, params={"ac": "list", "pg": 1},
                                   headers={"User-Agent": "Mozilla/5.0"})
            ms = int((_t.monotonic() - t0) * 1000)
            test_ok = rr.status_code == 200
            test_msg = f"{(src or {}).get('name', api[:30])} HTTP {rr.status_code} / {ms}ms"
        except Exception as exc:  # noqa: BLE001
            test_msg = f"{type(exc).__name__}: {str(exc)[:100]}"
    return {"code": 0, "msg": "",
            "data": {"has_proxy": bool(netutil.source_proxy()),
                     "mode": mode,
                     "test_ok": (True if not px else test_ok),
                     "test_msg": ("直连（未设置代理）" if not px else test_msg)}}


@app.post("/v/api/ext/junk-keywords")
async def ext_junk_keywords(request: Request):
    body = await request.json()
    if body.get("reset"):
        kws = config.reset_junk_keywords()
    else:
        kws = config.set_junk_keywords(body.get("keywords", []))
    _search_cache.clear(); _AGG_CACHE.clear()
    return {"code": 0, "msg": "saved", "data": {"junk_keywords": kws}}


def _schedule_routes_refresh():
    try:
        if not catalog._refreshing:
            _bg_task(catalog.refresh_routes(config.enabled_sources()))
    except Exception:
        pass


@app.post("/v/api/ext/source/add")
async def ext_source_add(request: Request):
    body = await request.json()
    # T4 选片源走自己的登记入口：字段（ext/method/searchable）与订阅导入的
    # type=4 站点一致，不能当普通 CMS 源处理。
    if str(body.get("kind") or "").strip().lower() == "t4":
        ok, info = config.add_t4_source(
            body.get("name", ""), body.get("api", ""), body.get("ext"),
            bool(body.get("enabled", True)), bool(body.get("searchable", True)),
            body.get("method", "GET"))
        if not ok:
            return JSONResponse({"code": 400, "msg": info}, status_code=400)
        _search_cache.clear(); _AGG_CACHE.clear()
        return {"code": 0, "msg": "added", "data": {"id": info}}
    ok, info = config.add_source(body.get("name", ""), body.get("api", ""),
                                 bool(body.get("enabled", True)),
                                 bool(body.get("standalone", False)))
    if not ok:
        return JSONResponse({"code": 400, "msg": info}, status_code=400)
    _search_cache.clear(); _AGG_CACHE.clear()
    # 普通 CMS 新增后必须立即重建海量库路由：此前只有独立库才刷新，用户
    # 加完资源站仍看到“建库中”，要等 6 小时或重启（issue #130）。
    if body.get("enabled", True):
        _schedule_routes_refresh()
    return {"code": 0, "msg": "added", "data": {"id": info}}


@app.post("/v/api/ext/source/update")
async def ext_source_update(request: Request):
    """编辑资源站名称 / 订阅(API)链接。自定义源可改链接（id 随地址哈希重建），
    内置源仅允许改名。改后清搜索缓存并刷新海量库路由。"""
    body = await request.json()
    sid = str(body.get("id", ""))
    cur = next((s for s in config.all_sources() if s["id"] == sid), None)
    if not cur:
        return JSONResponse({"code": 404, "msg": "源不存在"}, status_code=404)
    name = body.get("name") if body.get("name") is not None else None
    api = body.get("api") if body.get("api") is not None else None
    if api is not None and not str(api).strip():
        api = "" if body.get("clear_api") is True else None
    if cur.get("kind") == "t4":
        ok, info = config.update_t4_source(
            sid, name=name, api=api,
            ext=(body.get("ext") if body.get("ext") is not None else None),
            searchable=(bool(body["searchable"]) if "searchable" in body else None),
            method=(body.get("method") if "method" in body else None))
        if not ok:
            return JSONResponse({"code": 400, "msg": info}, status_code=400)
        _search_cache.clear(); _AGG_CACHE.clear()
        return {"code": 0, "msg": "ok", "data": {"id": info}}
    if api is not None and cur.get("guard"):
        return JSONResponse({"code": 400, "msg": "加固源订阅请在「TVBox 加固」页管理"},
                            status_code=400)
    try:
        ok, info = config.update_source(sid, name=name, api=api)
    except Exception as exc:
        return JSONResponse({"code": 500, "msg": str(exc)}, status_code=500)
    if not ok:
        return JSONResponse({"code": 400, "msg": info}, status_code=400)
    _search_cache.clear(); _AGG_CACHE.clear()
    _schedule_routes_refresh()
    return {"code": 0, "msg": "ok", "data": {"id": info}}


@app.post("/v/api/ext/source/standalone")
async def ext_source_standalone(request: Request):
    body = await request.json()
    sid = body.get("id", "")
    on = bool(body.get("standalone"))
    target = next((s for s in config.all_sources() if s["id"] == sid), None)
    ok, info = config.set_standalone(sid, on)
    if not ok:
        return JSONResponse({"code": 404, "msg": info}, status_code=404)
    _schedule_routes_refresh()
    return {"code": 0, "msg": "ok"}


@app.post("/v/api/ext/source/loose-filter")
async def ext_source_loose(request: Request):
    body = await request.json()
    sid = body.get("id", "")
    on = bool(body.get("loose_filter"))
    ok, info = config.set_loose_filter(sid, on)
    if not ok:
        return JSONResponse({"code": 404, "msg": info}, status_code=404)
    # 放宽规则变化要清掉该源作用域的页缓存，旧的过滤结果才不会残留
    try:
        with catalog._lock:
            stale = [k for k in catalog._page_cache if k[0] == sid]
        for k in stale:
            catalog._page_cache.pop(k, None)
            for buf in (catalog._dense, catalog._seen_guids,
                        catalog._scanned_page, catalog._dense_count):
                buf.pop(catalog._scope_key(sid, k[1]), None)
    except Exception:
        pass
    _schedule_routes_refresh()
    return {"code": 0, "msg": "ok"}




# ===== 通用驱动：口令解锁 + 远程拉取站点配置包（独立于红果）=====
def _driver_token(request: Request) -> str:
    """口令解锁后的会话令牌；管理接口只认请求头或 query 里的令牌。"""
    return str(request.headers.get("X-Driver-Token")
               or request.query_params.get("token") or "").strip()


def _driver_reply(exc) -> JSONResponse:
    status = int(getattr(exc, "status", 400) or 400)
    return JSONResponse({"code": status, "msg": str(exc)}, status_code=status)


async def _driver_body(request: Request) -> dict:
    try:
        body = await request.json()
    except Exception:
        return {}
    return body if isinstance(body, dict) else {}


def _driver_ip(request: Request) -> str:
    """限流按来源 IP 分桶；取反代头的最左值，取不到就用连接地址。"""
    raw = str(request.headers.get("X-Real-IP")
              or request.headers.get("X-Forwarded-For") or "").strip()
    if raw:
        return raw.split(",")[0].strip()[:64]
    client = getattr(request, "client", None)
    return str(getattr(client, "host", "") or "")[:64]


@app.get("/v/api/ext/driver/status")
async def ext_driver_status(request: Request):
    import driver_admin as _drv
    return {"code": 0, "msg": "", "data": _drv.status(_driver_token(request))}


@app.post("/v/api/ext/driver/unlock")
async def ext_driver_unlock(request: Request):
    import driver_admin as _drv
    body = await _driver_body(request)
    try:
        data = await netutil.run_blocking_source(
            lambda: _drv.unlock(str(body.get("pass") or ""),
                                 _driver_ip(request)))
    except _drv.DriverAdminError as exc:
        return _driver_reply(exc)
    return {"code": 0, "msg": "已解锁", "data": data}


@app.post("/v/api/ext/driver/lock")
async def ext_driver_lock(request: Request):
    import driver_admin as _drv
    return {"code": 0, "msg": "已锁定", "data": _drv.lock(_driver_token(request))}


@app.post("/v/api/ext/driver/pass")
async def ext_driver_pass(request: Request):
    import driver_admin as _drv
    body = await _driver_body(request)
    try:
        data = await netutil.run_blocking_source(
            lambda: _drv.set_pass(_driver_token(request),
                                  str(body.get("old") or ""),
                                  str(body.get("new") or ""),
                                  str(body.get("setup") or ""),
                                  _driver_ip(request)))
    except _drv.DriverAdminError as exc:
        return _driver_reply(exc)
    return {"code": 0, "msg": "口令已更新", "data": data}


@app.post("/v/api/ext/driver/config")
async def ext_driver_config(request: Request):
    import driver_admin as _drv
    body = await _driver_body(request)
    try:
        data = await netutil.run_blocking_source(
            lambda: _drv.save_config(_driver_token(request),
                                     str(body.get("engine_url") or ""),
                                     str(body.get("bundle_url") or ""),
                                     body.get("engine_token"),
                                     body.get("license_url")))
    except _drv.DriverAdminError as exc:
        return _driver_reply(exc)
    return {"code": 0, "msg": "已保存", "data": data}


@app.get("/v/api/ext/driver/cf")
async def ext_driver_cf_status(request: Request):
    import driver_admin as _drv
    try:
        data = await netutil.run_blocking_source(
            lambda: _drv.cf_status(_driver_token(request)))
    except _drv.DriverAdminError as exc:
        return _driver_reply(exc)
    return {"code": 0, "msg": "", "data": data}


@app.post("/v/api/ext/driver/cf")
async def ext_driver_cf_config(request: Request):
    import driver_admin as _drv
    body = await _driver_body(request)
    try:
        data = await netutil.run_blocking_source(
            lambda: _drv.cf_config(
                _driver_token(request),
                solver=(body.get("solver") if "solver" in body else None),
                proxy=(body.get("proxy") if "proxy" in body else None),
                clear=bool(body.get("clear"))))
    except _drv.DriverAdminError as exc:
        return _driver_reply(exc)
    return {"code": 0, "msg": "已保存", "data": data}


@app.post("/v/api/ext/driver/cf/test")
async def ext_driver_cf_test(request: Request):
    import driver_admin as _drv
    body = await _driver_body(request)
    try:
        data = await netutil.run_blocking_source(
            lambda: _drv.cf_test(_driver_token(request),
                                 str(body.get("url") or ""),
                                 timeout=body.get("timeout") or 120))
    except _drv.DriverAdminError as exc:
        return _driver_reply(exc)
    return {"code": 0, "msg": "解挑战成功", "data": data}

@app.post("/v/api/ext/driver/license/test")
async def ext_driver_license_test(request: Request):
    import driver_admin as _drv
    body = await _driver_body(request)
    try:
        data = await netutil.run_blocking_source(
            lambda: _drv.license_test(_driver_token(request),
                                      str(body.get("license_url") or "")))
    except _drv.DriverAdminError as exc:
        return _driver_reply(exc)
    return {"code": 0, "msg": "授权服务可用", "data": data}


@app.post("/v/api/ext/driver/enable")
async def ext_driver_enable(request: Request):
    import driver_admin as _drv
    body = await _driver_body(request)
    try:
        data = await netutil.run_blocking_source(
            lambda: _drv.enable(_driver_token(request),
                                str(body.get("pass") or ""),
                                str(body.get("engine_url") or ""),
                                str(body.get("bundle_url") or ""),
                                ip=_driver_ip(request)))
    except _drv.DriverAdminError as exc:
        return _driver_reply(exc)
    return {"code": 0, "msg": "驱动已启用", "data": data}


@app.post("/v/api/ext/driver/pull")
async def ext_driver_pull(request: Request):
    import driver_admin as _drv
    try:
        data = await netutil.run_blocking_source(
            lambda: _drv.pull(_driver_token(request)))
    except _drv.DriverAdminError as exc:
        return _driver_reply(exc)
    return {"code": 0, "msg": "已拉取配置包", "data": data}


@app.post("/v/api/ext/driver/disable")
async def ext_driver_disable(request: Request):
    import driver_admin as _drv
    try:
        data = await netutil.run_blocking_source(
            lambda: _drv.disable(_driver_token(request)))
    except _drv.DriverAdminError as exc:
        return _driver_reply(exc)
    return {"code": 0, "msg": "驱动已停用", "data": data}


@app.post("/v/api/ext/driver/site/detect")
async def ext_driver_site_detect(request: Request):
    import driver_admin as _drv
    body = await _driver_body(request)
    try:
        data = await netutil.run_blocking_source(
            lambda: _drv.site_detect(
                _driver_token(request), str(body.get("url") or ""),
                engine_url=str(body.get("engine_url") or ""),
                engine_token=(body.get("engine_token")
                              if "engine_token" in body else None)))
    except _drv.DriverAdminError as exc:
        return _driver_reply(exc)
    return {"code": 0, "msg": "探测完成", "data": data}


@app.post("/v/api/ext/driver/site/add")
async def ext_driver_site_add(request: Request):
    import driver_admin as _drv
    body = await _driver_body(request)
    try:
        data = await netutil.run_blocking_source(
            lambda: _drv.site_add(
                _driver_token(request), str(body.get("url") or ""),
                name=str(body.get("name") or ""),
                site_id=str(body.get("id") or body.get("site_id") or ""),
                engine_url=str(body.get("engine_url") or ""),
                engine_token=(body.get("engine_token")
                              if "engine_token" in body else None)))
    except _drv.DriverAdminError as exc:
        return _driver_reply(exc)
    return {"code": 0, "msg": "站点已添加", "data": data}


@app.post("/v/api/ext/driver/site/update")
async def ext_driver_site_update(request: Request):
    import driver_admin as _drv
    body = await _driver_body(request)
    enabled = body.get("enabled")
    try:
        data = await netutil.run_blocking_source(
            lambda: _drv.site_update(
                _driver_token(request),
                str(body.get("id") or body.get("site_id") or ""),
                name=(body.get("name") if "name" in body else None),
                enabled=(None if enabled is None else bool(enabled)),
                url=str(body.get("url") or ""),
                verify=bool(body.get("verify", True)),
                engine_url=str(body.get("engine_url") or ""),
                engine_token=(body.get("engine_token")
                              if "engine_token" in body else None)))
    except _drv.DriverAdminError as exc:
        return _driver_reply(exc)
    return {"code": 0, "msg": "站点已更新", "data": data}


@app.post("/v/api/ext/driver/site/remove")
async def ext_driver_site_remove(request: Request):
    import driver_admin as _drv
    body = await _driver_body(request)
    try:
        data = await netutil.run_blocking_source(
            lambda: _drv.site_remove(
                _driver_token(request),
                str(body.get("id") or body.get("site_id") or ""),
                engine_url=str(body.get("engine_url") or ""),
                engine_token=(body.get("engine_token")
                              if "engine_token" in body else None)))
    except _drv.DriverAdminError as exc:
        return _driver_reply(exc)
    return {"code": 0, "msg": "站点已删除", "data": data}


@app.post("/v/api/ext/driver/site/verify")
async def ext_driver_site_verify(request: Request):
    import driver_admin as _drv
    body = await _driver_body(request)
    try:
        data = await netutil.run_blocking_source(
            lambda: _drv.site_verify(
                _driver_token(request),
                str(body.get("id") or body.get("site_id") or ""),
                engine_url=str(body.get("engine_url") or ""),
                engine_token=(body.get("engine_token")
                              if "engine_token" in body else None)))
    except _drv.DriverAdminError as exc:
        return _driver_reply(exc)
    return {"code": 0, "msg": "站点已校验", "data": data}


@app.post("/v/api/ext/driver/site/auto")
async def ext_driver_site_auto(request: Request):
    """解析并接入（后台任务）：探测 + 接入/生成规则常超过网关 60 秒，先返回任务号。"""
    import driver_admin as _drv
    body = await _driver_body(request)
    try:
        data = await netutil.run_blocking_source(
            lambda: _drv.site_auto_start(
                _driver_token(request), str(body.get("url") or ""),
                name=str(body.get("name") or ""),
                site_id=str(body.get("id") or body.get("site_id") or ""),
                keyword=str(body.get("keyword") or ""),
                lua=str(body.get("lua") or body.get("lua_text") or ""),
                engine_url=str(body.get("engine_url") or ""),
                engine_token=(body.get("engine_token")
                              if "engine_token" in body else None)))
    except _drv.DriverAdminError as exc:
        return _driver_reply(exc)
    return {"code": 0, "msg": "解析已开始", "data": data}


@app.get("/v/api/ext/driver/site/auto/status")
async def ext_driver_site_auto_status(request: Request):
    """轮询后台解析任务：pending 期间返回耗时，完成后返回接入/生成规则的完整结果。"""
    import driver_admin as _drv
    try:
        data = await netutil.run_blocking_source(
            lambda: _drv.site_auto_status(_driver_token(request),
                                          request.query_params.get("job") or ""))
    except _drv.DriverAdminError as exc:
        return _driver_reply(exc)
    if data.get("ok") and not data.get("pending"):
        config.load()
        _search_cache.clear()
        _AGG_CACHE.clear()
    if data.get("pending"):
        msg = "正在解析"
    elif not data.get("ok"):
        msg = "解析未能完成"
    elif data.get("mode") == "js":
        msg = "已生成解析规则并接入"
    else:
        msg = "站点已接入并登记为 CMS 源"
    return {"code": 0, "msg": msg, "data": data}






@app.post("/v/api/ext/source/delete")
async def ext_source_delete(request: Request):
    body = await request.json()
    ok, info = config.remove_source(body.get("id", ""))
    if not ok:
        return JSONResponse({"code": 404, "msg": info}, status_code=404)
    _search_cache.clear(); _AGG_CACHE.clear()
    _schedule_routes_refresh()
    return {"code": 0, "msg": "deleted"}


@app.post("/v/api/ext/source/hide")
async def ext_source_hide(request: Request):
    body = await request.json()
    ok, info = config.hide_source(str(body.get("id") or ""))
    if not ok:
        return JSONResponse({"code": 404, "msg": info}, status_code=404)
    _search_cache.clear(); _AGG_CACHE.clear()
    _schedule_routes_refresh()
    return {"code": 0, "msg": "hidden"}


@app.post("/v/api/ext/source/restore")
async def ext_source_restore(request: Request):
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 - 旧版前端可能发空 body（恢复全部）
        body = {}
    sid = str((body or {}).get("id") or "")
    ok, info = config.restore_builtin(sid)
    if not ok:
        return JSONResponse({"code": 404, "msg": info}, status_code=404)
    _search_cache.clear(); _AGG_CACHE.clear()
    _schedule_routes_refresh()
    return {"code": 0, "msg": "restored"}


async def _probe_engine_source(src: dict, keyword: str = "庆余年",
                             timeout: float = 20.0) -> dict:
    """Probe one engine-backed source without leaving the management UI."""
    started = _clock.monotonic()

    def pack(ok: bool, count: int = 0, error: str = "", skipped: bool = False,
             **extra) -> dict:
        out = {"id": src.get("id"), "name": src.get("name", ""),
               "ok": bool(ok), "count": int(count or 0),
               "elapsed_ms": int((_clock.monotonic() - started) * 1000),
               "error": "" if ok else str(error or "探测失败")[:250],
               "enabled": bool(src.get("enabled")),
               "builtin": bool(src.get("builtin"))}
        if skipped:
            out["skipped"] = True
        out.update(extra)
        return out

    try:
        if src.get("guard_native"):
            import guard_native_engine as _engine
            api = str(src.get("guard_api") or "")
            kwargs = providers._guard_native_call_kwargs(src)
            # 首页可用即视为存活：不少站点搜索词缺失，但首页内容正常，
            # 只看关键词会把好源误判成坏源。首页为空时再退回关键词搜索。
            home_error = ""
            try:
                home = await _engine.invoke("home", api=api, timeout=timeout, **kwargs)
                rows = (home or {}).get("list") if isinstance(home, dict) else home
                if rows:
                    return pack(True, len(rows), source="home")
                classes = (home or {}).get("class") if isinstance(home, dict) else None
                tids = []
                if isinstance(classes, list):
                    for item in classes:
                        if not isinstance(item, dict):
                            continue
                        tid = str(item.get("type_id") or item.get("id") or "")
                        if tid and tid not in tids:
                            tids.append(tid)
                        if len(tids) >= 3:
                            break
                for tid in tids:
                    try:
                        cat = await _engine.invoke(
                            "category", api=api, tid=tid, pg="1", extend={},
                            timeout=timeout, **kwargs)
                    except Exception:  # noqa: BLE001
                        continue
                    rows = (cat or {}).get("list") if isinstance(cat, dict) else cat
                    if rows:
                        return pack(True, len(rows), source="category")
            except Exception as exc:  # noqa: BLE001
                home_error = f"{type(exc).__name__}: {exc}"
            if src.get("media_kind") == "live" or src.get("guard_searchable") is False:
                return pack(False, 0, home_error or "引擎已响应，但首页/分类无内容")
            try:
                result = await _engine.invoke(
                    "search", api=api, key=keyword, quick=True, timeout=timeout,
                    **kwargs)
                rows = (result or {}).get("list") if isinstance(result, dict) else result
                rows = rows if isinstance(rows, list) else []
            except Exception as exc:  # noqa: BLE001
                return pack(False, 0, f"{type(exc).__name__}: {exc}")
            if rows:
                return pack(True, len(rows), source="search")
            return pack(False, 0, home_error or "引擎已响应，但首页与关键词均无结果")
        if src.get("drpy"):
            import drpy as _drpy
            api = str(src.get("api") or "")
            key = api[len("drpy://sub/"):-3] if api.startswith("drpy://sub/") and api.endswith(".js") else ""
            key = key or str(src.get("drpy_key") or src.get("id") or "")
            rows = await asyncio.to_thread(
                _drpy.probe_remote_sources, keyword, 0, [key])
            one = rows[0] if rows else {}
            count = int(one.get("search_count") or one.get("home_classes") or 0)
            return pack(bool(one.get("alive")), count,
                        one.get("error") or "Node 实测首页/搜索均无内容")
        if src.get("pyspider"):
            rows = await providers.pyspider_search_source(None, src, keyword)
            return pack(bool(rows), len(rows or []),
                        "" if rows else "Python 蜘蛛未返回结果")
        if src.get("xinmo"):
            import xinmo as _xmod
            cfg = providers._xinmo_cfg(src)
            rows = []
            if cfg:
                try:
                    rows = await asyncio.to_thread(
                        _xmod.search, cfg, keyword, False, 1)
                except Exception:  # noqa: BLE001
                    rows = []
            return pack(bool(rows), len(rows or []),
                        "" if rows else "心魔配置解析无搜索结果")
        if src.get("kind") == "t4" or src.get("t4"):
            r = await providers.probe_source(
                str(src.get("api") or ""), keyword=keyword, timeout=timeout,
                source=src)
            return pack(bool(r.get("ok")), int(r.get("count") or 0),
                        r.get("error") or "")
        return pack(False, 0, "该类型暂不支持一键测活", skipped=True)
    except Exception as exc:  # noqa: BLE001
        return pack(False, 0, f"{type(exc).__name__}: {exc}")


@app.post("/v/api/ext/source/test-engine")
async def ext_source_test_engine(request: Request):
    """Unified health probe for Guard native, DRPY, Python and T4 sources."""
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    raw_ids = body.get("ids")
    wanted = {str(x) for x in raw_ids} if isinstance(raw_ids, list) else set()
    keyword = str(body.get("keyword") or "庆余年")[:40]
    sources = [s for s in config.all_sources()
               if (not wanted or str(s.get("id")) in wanted)
               and (s.get("guard_native") or s.get("drpy") or s.get("pyspider")
                    or s.get("xinmo") or s.get("kind") == "t4" or s.get("t4"))]
    sem = asyncio.Semaphore(3)

    async def one(s):
        async with sem:
            return await _probe_engine_source(s, keyword)

    results = await asyncio.gather(*[one(s) for s in sources],
                                   return_exceptions=True)
    return {"code": 0, "msg": "", "data": [r for r in results
                                            if isinstance(r, dict)]}


@app.post("/v/api/ext/source/test")
async def ext_source_test(request: Request):
    body = await request.json()
    api = (body.get("api") or "").strip()
    sid = body.get("id")
    src = next((s for s in config.all_sources() if s["id"] == sid), None)
    if not api and sid:
        if not src:
            return JSONResponse({"code": 404, "msg": "源不存在"}, status_code=404)
        api = src["api"]
    keyword = (body.get("keyword") or "庆余年").strip()
    if src and config._is_android_source(src):
        return {"code": 0, "msg": "", "data": {
            "ok": False, "skipped": True, "error": "安卓运行时已移除，该源不可测试"}}
    if src and src.get("drpy"):
        return {"code": 0, "msg": "", "data": {
            "ok": False, "skipped": True, "error": "DRPY 请在「订阅与 JS 源」使用批量探活"}}
    if src and src.get("pyspider"):
        return {"code": 0, "msg": "", "data": {
            "ok": False, "skipped": True,
            "error": "Python 蜘蛛在订阅导入时已探测，无需单独测速"}}
    if src and src.get("catvod"):
        return {"code": 0, "msg": "", "data": {
            "ok": False, "skipped": True, "error": "小雅请在「网盘与小雅」使用连接测试"}}
    result = await providers.probe_source(api, keyword=keyword, source=src)
    return {"code": 0, "msg": "", "data": result}


@app.post("/v/api/ext/source/test-all")
async def ext_source_test_all(request: Request):
    """并发探测全部源，返回 [{id,name,...result}]（对齐 v0.2.42 管理台）。"""
    sem = asyncio.Semaphore(4)  # 有界并发，避免一次性打爆多个源站

    async def one(s):
        async with sem:
            try:
                r = None
                if config._is_android_source(s):
                    r = {"ok": False, "skipped": True, "error": "安卓源不可用"}
                elif s.get("drpy"):
                    r = {"ok": False, "skipped": True, "error": "请使用 DRPY 批量探活"}
                elif s.get("catvod"):
                    r = {"ok": False, "skipped": True, "error": "请使用小雅连接测试"}
                elif s.get("pyspider"):
                    r = {"ok": False, "skipped": True,
                         "error": "Python 蜘蛛在订阅导入时已探测"}
                elif s.get("xinmo"):
                    r = {"ok": False, "skipped": True,
                         "error": "心魔配置源请在订阅导入时探测"}
                if r is None:
                    r = await providers.probe_source(
                        s["api"], keyword="庆余年", source=s)
                if not isinstance(r, dict):
                    r = {}
                r.update(id=s["id"], name=s["name"],
                         enabled=bool(s.get("enabled")),
                         builtin=bool(s.get("builtin")))
                return r
            except Exception:
                return {"id": s.get("id"), "name": s.get("name"),
                        "ok": False, "error": "探测异常",
                        "enabled": bool(s.get("enabled")),
                        "builtin": bool(s.get("builtin"))}
    results = await asyncio.gather(
        *[one(s) for s in config.all_sources()], return_exceptions=True)
    out = [r for r in results if isinstance(r, dict)]
    return {"code": 0, "msg": "", "data": out}


@app.post("/v/api/ext/source/health-check")
async def ext_source_health_check(request: Request):
    """用常见热门关键词批量检测纯 CMS 资源站有效性。

    任一热门词搜到结果即有效；全部搜不到才判失效，并把失效源写入源健康画像
    （record False 累积触发熔断），起播/竞速自动跳过。仅检测纯苹果 CMS 源，
    加固/爬虫/小雅等专有源不走此检测。"""
    try:
        body = await request.json()
    except Exception:
        body = {}
    # 限制并发，避免一次性打爆源站
    try:
        concurrency = max(1, min(8, int(body.get("concurrency") or 4)))
    except (TypeError, ValueError):
        concurrency = 4
    targets = [s for s in config.all_sources() if _is_pure_cms(s)]
    sem = asyncio.Semaphore(concurrency)

    async def one(s):
        async with sem:
            try:
                r = await providers.probe_source_alive(s)
            except Exception as exc:  # noqa: BLE001
                r = {"alive": False, "ok": False, "status": 0,
                     "elapsed_ms": 0, "count": 0, "sample": "",
                     "error": type(exc).__name__, "hit": "", "tried": []}
            sk = sourcehealth.source_key_of(s.get("id"), s) or s.get("id", "")
            # 回写源健康：仅明确的有效/失效才累计；可访问但无基准热门命中
            # （alive=None）不进入播放熔断，避免误伤小众正常源。
            if sk and r.get("alive") is not None:
                sourcehealth.record(sk, bool(r.get("alive")),
                                    (r.get("elapsed_ms") or 0) / 1000.0)
            return {
                "id": s.get("id"), "name": s.get("name", ""),
                "alive": bool(r.get("alive")), "hit": r.get("hit", ""),
                "tried": r.get("tried", []), "count": r.get("count", 0),
                "elapsed_ms": r.get("elapsed_ms", 0),
                "status": r.get("status", 0), "error": r.get("error", ""),
                "dead": sourcehealth.is_dead(sk) if sk else False,
            }

    results = await asyncio.gather(*[one(s) for s in targets])
    alive_n = sum(1 for r in results if r["alive"])
    return {"code": 0, "msg": "", "data": {
        "total": len(results), "alive": alive_n,
        "dead": len(results) - alive_n,
        "keywords": list(providers.PROBE_HOT_KEYWORDS),
        "results": results}}


@app.post("/v/api/ext/source/probe/start")
async def ext_source_probe_start(request: Request):
    """启动可取消的 CMS 源批量探活（默认并发 4，实时进度）。"""
    import source_probe as _probe
    try:
        body = await request.json()
    except Exception:
        body = {}
    try:
        concurrency = max(1, min(8, int(body.get("concurrency") or 4)))
    except (TypeError, ValueError):
        concurrency = 4
    targets = [s for s in config.all_sources() if _is_pure_cms(s)]
    return {"code": 0, "msg": "", "data": await _probe.start(
        targets, concurrency=concurrency)}


@app.get("/v/api/ext/source/probe/status")
async def ext_source_probe_status():
    import source_probe as _probe
    return {"code": 0, "msg": "", "data": _probe.status()}


@app.post("/v/api/ext/source/probe/cancel")
async def ext_source_probe_cancel():
    import source_probe as _probe
    return {"code": 0, "msg": "", "data": _probe.cancel()}


def _is_pure_cms(s: dict) -> bool:
    """纯苹果 CMS 源（非 jar 爬虫 / 加固 / 小雅 / dduo / DRPY / T4）。"""
    if s.get("guard") or s.get("spider_src") or s.get("catvod") \
            or s.get("xsrc") or s.get("drpy") or s.get("t4"):
        return False
    if str(s.get("id", "")).startswith(("spider-", "guard-", "drpy-", "t4-")):
        return False
    return bool(str(s.get("api", "")).startswith(("http://", "https://")))


@app.post("/v/api/ext/source/delete-dead")
async def ext_source_delete_dead(request: Request):
    """批量删除一键检测判为失效的纯 CMS 源。只接受显式 id 列表。"""
    try:
        body = await request.json()
    except Exception:
        body = {}
    raw_ids = body.get("ids")
    if not isinstance(raw_ids, list) or not raw_ids:
        return JSONResponse({"code": 400, "msg": "ids 必须是非空数组",
                             "data": None}, status_code=400)
    engine = bool(body.get("engine"))

    def _deletable(src: dict) -> bool:
        if engine:
            return bool(src.get("guard_native") or src.get("drpy")
                        or src.get("pyspider") or src.get("kind") == "t4"
                        or src.get("t4"))
        return _is_pure_cms(src)

    by_id = {str(s.get("id") or ""): s for s in config.all_sources()}
    removed: list[str] = []
    skipped: list[str] = []
    for value in raw_ids[:200]:
        sid = str(value or "").strip()
        src = by_id.get(sid)
        if not src or not _deletable(src):
            skipped.append(sid)
            continue
        if engine and src.get("drpy"):
            try:
                import drpy as _drpym
                api = str(src.get("api") or "")
                key = (api[len("drpy://sub/"):-3]
                       if api.startswith("drpy://sub/") and api.endswith(".js")
                       else str(src.get("drpy_key") or ""))
                if key:
                    await asyncio.to_thread(_drpym.remove_remote, key)
            except Exception:  # noqa: BLE001
                pass
        try:
            ok, _msg = config.remove_source(sid)
        except Exception:
            ok = False
        if ok:
            removed.append(sid)
        else:
            skipped.append(sid)
    if removed:
        try:
            _search_cache.clear(); _AGG_CACHE.clear()
        except Exception:
            pass
        _schedule_routes_refresh()
    return {"code": 0, "msg": "", "data": {
        "removed": len(removed), "removed_ids": removed,
        "skipped": skipped}}


@app.get("/v/api/ext/source/export")
async def ext_source_export():
    """导出纯 CMS 源为可移植 JSON（只含名称/接口/启用/独立库/非过滤等通用字段，
    不含 id/内置标记，便于跨设备导入；jar/加固/小雅等不属本页范围）。"""
    out = []
    for s in config.all_sources():
        if not _is_pure_cms(s):
            continue
        out.append({
            "name": s.get("name", ""),
            "api": s.get("api", ""),
            "enabled": bool(s.get("enabled", True)),
            "standalone": bool(s.get("standalone", False)),
            "loose_filter": bool(s.get("loose_filter", False)),
        })
    return {"code": 0, "msg": "", "data": {"version": 1, "sources": out}}


@app.post("/v/api/ext/source/import-file")
async def ext_source_import_file(request: Request):
    """从导出的 JSON（或含 sources 数组的兼容结构）批量导入纯 CMS 源。
    自动去重（按规范化 API），返回新增/跳过计数；jar/爬虫/加固条目忽略并计数。"""
    body = await request.json()
    raw = body.get("sources")
    if raw is None and isinstance(body.get("data"), dict):
        raw = body["data"].get("sources")
    if not isinstance(raw, list):
        return JSONResponse({"code": 400, "msg": "JSON 需含 sources 数组"},
                            status_code=400)
    added, skipped, noncms = 0, 0, 0
    for it in raw:
        if not isinstance(it, dict):
            continue
        api = str(it.get("api", "")).strip()
        name = str(it.get("name", "")).strip()
        if not api.startswith(("http://", "https://")):
            noncms += 1
            continue
        # 兼容 TVBox 形态：带 jar/csp/type!=0/1 的不当作纯 CMS
        if it.get("jar") or str(it.get("type", "")).strip() not in ("", "0", "1", 0, 1):
            noncms += 1
            continue
        ok, _info = config.add_source(
            name, api, bool(it.get("enabled", True)),
            bool(it.get("standalone", False)))
        if ok:
            added += 1
            if it.get("loose_filter"):
                try:
                    sid = config.make_custom_id(api)
                    config.save({sid: {"loose_filter": True}})
                except Exception:
                    pass
        else:
            skipped += 1
    _search_cache.clear(); _AGG_CACHE.clear()
    if added:
        _schedule_routes_refresh()
    return {"code": 0, "msg": "", "data": {"added": added, "skipped": skipped,
                                            "ignored_noncms": noncms}}



@app.post("/v/api/ext/source/import-tvbox")
async def ext_import_tvbox(request: Request):
    """导入 TVBox 配置中的 CMS 与远程 T4 源。

    入参：{url?} 或 {text?}，外加 standalone（可选）。对候选源做轻量探测，
    CMS 探测通过后导入；T4 只登记来源，不预运行插件。
    """
    import tvbox as tvboxmod
    body = await request.json()
    standalone = bool(body.get("standalone"))
    try:
        if body.get("url"):
            sites, _subs = await tvboxmod.load_remote(str(body["url"]).strip())
        elif body.get("text"):
            cfg = tvboxmod.parse_config_text(str(body["text"]))
            if not cfg:
                return JSONResponse({"code": 400, "msg": "无法解析配置（需为 JSON 或其 base64）"},
                                    status_code=400)
            sites = tvboxmod.extract_sites(cfg)
        else:
            return JSONResponse({"code": 400, "msg": "缺少 url 或 text"}, status_code=400)
    except Exception as exc:
        return JSONResponse({"code": 502, "msg": f"获取配置失败：{type(exc).__name__}"},
                            status_code=502)

    candidates: list[dict] = []
    t4_candidates: list[dict] = []
    seen_api: set[str] = set()
    skipped: list[str] = []
    for s in sites:
        status, norm = tvboxmod.classify_site(s)
        if status == "add_t4":
            t4_candidates.append(norm)
            continue
        if not norm:
            nm = str(s.get("name") or s.get("key") or s.get("api") or "未命名")
            if nm not in skipped:
                skipped.append(nm[:20])
            continue
        key = norm["api"].rstrip("/").lower()
        if key in seen_api:
            continue
        seen_api.add(key)
        candidates.append(norm)

    existing = {s.get("api", "").rstrip("/").lower() for s in config.all_sources()}
    added_names, dup = [], 0
    # 并发探测，最多导入 40 个可用源，避免一次性拉爆
    sem = asyncio.Semaphore(8)

    async def check(c):
        async with sem:
            try:
                probe = await asyncio.wait_for(
                    providers.probe_source(c["api"], timeout=8.0), timeout=10)
            except Exception:
                probe = {"ok": False}
            return c, probe

    checked = await asyncio.gather(*[check(c) for c in candidates[:60]])
    for c, probe in checked:
        key = c["api"].rstrip("/").lower()
        if key in existing:
            dup += 1
            continue
        if not probe.get("ok"):
            skipped.append(c["name"][:20])
            continue
        ok, info = config.add_source(c["name"], c["api"], True, standalone)
        if ok:
            added_names.append(c["name"])
            existing.add(key)
        else:
            dup += 1
        if len(added_names) >= 40:
            break
    t4_report = config.import_t4_sources(t4_candidates)
    if added_names or t4_report["added"]:
        _search_cache.clear(); _AGG_CACHE.clear()
        if standalone:
            _schedule_routes_refresh()
        else:
            # 新源加入后也刷新一次聚合路由，便于海量库覆盖
            _schedule_routes_refresh()
    return {"code": 0, "msg": "", "data": {
        "scanned": len(sites),
        "candidates": len(candidates),
        "added": len(added_names) + t4_report["added"],
        "added_names": added_names + t4_report["added_names"],
        "t4": t4_report,
        "duplicate": dup,
        "skipped": len(skipped),
        "skipped_detail": skipped[:40],
    }}


@app.post("/v/api/ext/source/import-subscription")
async def ext_import_subscription(request: Request):
    """统一导入 TVBox / 影视仓 / OK影视 订阅（一个入口，自动分类、导入即可用）。

    入参：{url?} 或 {text?}，可选 standalone（CMS 源是否同时作独立媒体库）
    与订阅刷新周期。旧客户端传入的 enable_guard 仅为兼容而忽略。

    一份订阅一次解析，按当前主线支持的运行时分流：
      - 标准苹果CMS（type 0/1）与 T4：按既有流程登记/探测；
      - 远程 DRPY JS：由本地 Node 运行时执行，不依赖安卓；
      - 订阅自带 JAR 的普通 csp 站点：由 Guard 原生引擎的 plain 模式在 JVM 上
        加载 DEX 转换后的蜘蛛，通过探测后登记启用；
      - 没有 jar 或引擎不可用的 csp：只报告，不启动未知运行时。
    """
    import tvbox as tvboxmod
    body = await request.json()
    _import_t0 = time.monotonic()
    standalone = bool(body.get("standalone"))

    try:
        if body.get("builtin"):
            # 内置推荐订阅（如一键导入饭太硬）：在 tvbox 内完成多镜像尝试与解密。
            _builtin = str(body["builtin"]).strip().lower()
            if _builtin == "fantaiying":
                raw_sites, _spider, _base, _used = await tvboxmod.load_fantaiying()
                _subs, _rules = 0, []
            elif _builtin in ("cat_lite", "catlite", "mao_lite"):
                # 内置轻量猫源：纯苹果CMS，无 jar/爬虫，零运行时，full/lite 通用。
                raw_sites, _spider, _base, _used = tvboxmod.load_cat_lite_sync()
                _subs, _rules = 0, []
            else:
                return JSONResponse({"code": 400, "msg": f"未知内置订阅：{_builtin}"},
                                    status_code=400)
        elif body.get("url"):
            raw_sites, _subs, _spider, _base, _rules = await tvboxmod.load_subscription_full(
                url=str(body["url"]).strip())
        elif body.get("text"):
            raw_sites, _subs, _spider, _base, _rules = await tvboxmod.load_subscription_full(
                text=str(body["text"]))
        else:
            return JSONResponse({"code": 400, "msg": "缺少 url 或 text"},
                                status_code=400)
    except Exception as exc:
        return JSONResponse({"code": 502,
                             "msg": f"获取/解析订阅失败：{type(exc).__name__}: {str(exc)[:200]}"},
                            status_code=502)

    # 合并订阅自带的 m3u8 去广告规则（TVBox/OK影视 Pro rules），去重持久化
    ad_rules_added = 0
    try:
        import adfilter as _adfilter
        ad_rules_added = _adfilter.merge_subscription_rules(_rules or [])
    except Exception:
        _log.info("merge ad rules failed", exc_info=True)

    groups = tvboxmod.classify_subscription(
        raw_sites, _spider, _base,
        native_apis={s.get("guard_api") for s in providers.DEFAULT_SOURCES
                     if s.get("guard_native") and s.get("guard_api")})

    # ---------- 跨订阅去重：只保留「之前没有的线路」 ----------
    # 用户诉求：同一个线路出现在两个订阅里时，后添加的订阅不应再登记一遍，
    # 手动更新时同样按线路去重。指纹 = 名称 + 地址/键（共用 jar 的 csp_/心魔
    # 源只按名称判重，避免同 jar 下几十个站点被误判成同一条线）。
    subscription = str(body.get("url") or body.get("builtin") or "").strip()
    if not subscription:
        subscription = hashlib.sha256(str(body.get("text") or "").encode()).hexdigest()
    import subscriptions as _submod
    _known_ids = {str(s.get("id") or "") for s in config.all_sources()}
    _dup_index = _submod.foreign_index(subscription, _known_ids)
    _sub_dups: list[dict] = []

    def _sub_dup(fmt: str, name: str, api: str = "", key: str = "") -> bool:
        """候选线路是否已被更早的订阅占用；是则记入快照并让调用方跳过。"""
        owner = _submod.dup_owner({"fmt": fmt, "name": name, "api": api,
                                   "key": key}, _dup_index)
        if not owner:
            return False
        line = _submod.dup_line({}, name, api, key, fmt)
        line["reason"] = "与订阅「%s」重复，已剔除" % (
            owner.get("name") or owner.get("url") or "其他订阅")
        line["dup_of"] = owner
        _sub_dups.append(line)
        return True

    _t4_all = []
    for _t in (groups.get("t4") or []):
        if not _sub_dup("t4", str(_t.get("name") or ""), str(_t.get("api") or "")):
            _t4_all.append(_t)
    groups["t4"] = _t4_all
    t4_report = config.import_t4_sources(_t4_all)
    cms_cands = [c for c in groups["cms"]
                 if not _sub_dup("cms", str(c.get("name") or ""),
                                 str(c.get("api") or ""))]
    guard_sites = [s for s in groups["guard"]
                   if not _sub_dup("guard", str(s.get("name") or ""),
                                   str(s.get("api") or s.get("spider") or ""),
                                   str(s.get("key") or ""))]
    csp_items = [c for c in groups.get("csp", [])
                 if not _sub_dup("csp", str(c.get("name") or ""),
                                 str(c.get("api") or c.get("spider") or ""),
                                 str(c.get("key") or ""))]
    drpy_items = [d for d in groups.get("drpy", [])
                  if not _sub_dup("drpy", str(d.get("name") or ""), "",
                                  str(d.get("key") or ""))]
    skipped = list(groups["skipped"])

    # ---------- 心魔/TVBox 配置源：原生解析器（不依赖安卓运行时） ----------
    # 订阅里大量 csp_ 站点的 ext 指向心魔格式 JSON，原先只能靠安卓运行时的 dex jar。
    # 每站要回源抓配置再实探分类页（94 站约 1 分钟），所以不占同步响应预算：
    # 候选先挑出来，交给后台 job（与 Guard 探测同一个 job）；有真实条目才登记启用，
    # 不是心魔配置的站再退回 plain 探测，绝不出现“已启用但搜不到”的假可用线路。
    subscription = str(body.get("url") or body.get("builtin") or "").strip()
    if not subscription:
        subscription = hashlib.sha256(str(body.get("text") or "").encode()).hexdigest()
    xinmo_report = None
    xinmo_cands, csp_items = providers.xinmo_split_sites(csp_items, _base)
    if xinmo_cands:
        xinmo_report = {"async": True, "candidates": len(xinmo_cands),
                        "added": 0, "updated": 0, "enabled_count": 0, "items": []}


    # 订阅自带 JAR 的普通 CatVod（csp_）源不再依赖安卓运行时：原生引擎的 plain
    # 模式把 jar 里的 classes.dex 转成 JVM 字节码后直接加载，探测通过即登记启用。
    # 没有 jar、或引擎未安装时仍然只报告，避免出现“已启用但无数据”的死源。
    _guard_ready = False
    if csp_items and features.GUARD:
        try:
            import guard_native_engine as _gne
            _guard_ready = bool(_gne.available())
        except Exception:
            _guard_ready = False
    if _guard_ready:
        _plain_csp, _csp_left = [], []
        for _it in csp_items:
            _jar = str(_it.get("jar") or _it.get("_site_jar") or "").strip()
            _api = str(_it.get("spider") or _it.get("api") or "").strip()
            if _jar and _api.startswith("csp_"):
                _plain_csp.append({**_it, "api": _api, "_site_jar": _jar})
            else:
                _csp_left.append(_it)
        if _plain_csp:
            csp_items = _csp_left
            guard_sites = list(guard_sites) + _plain_csp

    # ---------- 苹果 CMS：并发探测，通过即加入并启用 ----------
    existing = {s.get("api", "").rstrip("/").lower() for s in config.all_sources()}
    cms_added, cms_dup = [], 0
    cms_failed: list[str] = []
    sem = asyncio.Semaphore(8)

    async def _probe(c):
        async with sem:
            try:
                pr = await asyncio.wait_for(
                    providers.probe_source(c["api"], timeout=8.0), timeout=10)
            except Exception:
                pr = {"ok": False}
            return c, pr

    checked = await asyncio.gather(*[_probe(c) for c in cms_cands[:80]])
    for c, pr in checked:
        key = c["api"].rstrip("/").lower()
        if key in existing:
            cms_dup += 1
            continue
        if not pr.get("ok"):
            cms_failed.append(c["name"][:20])
            continue
        ok, _info = config.add_source(c["name"], c["api"], True, standalone)
        if ok:
            cms_added.append(c["name"])
            existing.add(key)
        else:
            cms_dup += 1
        if len(cms_added) >= 60:
            break
    for nm in cms_failed:
        tag = nm + "|探测不可达"
        if not any(x.get("name") == nm and x.get("reason") == "探测不可达"
                   for x in skipped):
            skipped.append({"name": nm, "reason": "探测不可达"})

    # ---------- 安卓依赖源：只报告，不接入 ----------
    # Guard 与普通 csp_ 都必须由 Android 执行。主线已移除该运行时，不能再把
    # 这些源登记成“已启用但无数据”的死源，也不能在导入/自动刷新时下载 jar。
    def _unsupported_android_report(items: list[dict]) -> dict | None:
        if not items:
            return None
        report_items = [{
            "key": str(s.get("key") or s.get("api") or ""),
            "name": str(s.get("name") or s.get("key") or "未命名"),
            "enabled": False,
            "reason": "主线已移除安卓运行时",
        } for s in items]
        return {"skipped_runtime": True, "added": 0, "updated": 0,
                "enabled_count": 0, "items": report_items}

    def _merge_import_reports(base: dict | None, xr: dict | None) -> dict | None:
        """把心魔源的导入结果并进 Guard/plain 报告，UI 只需轮询一个 job。"""
        if not xr:
            return base
        out = dict(base or {"skipped_runtime": False, "added": 0, "updated": 0,
                            "enabled_count": 0, "items": []})
        out["skipped_runtime"] = False
        for k in ("added", "updated", "enabled_count"):
            out[k] = int(out.get(k) or 0) + int(xr.get(k) or 0)
        out["items"] = ([dict(i, format="xinmo") for i in (xr.get("items") or [])]
                        + list(out.get("items") or []))
        return out

    guard_report = None
    guard_job = ""
    if guard_sites or xinmo_cands:
        if features.GUARD or xinmo_cands:
            # Guard sites may ship their own spider jar; download only when the
            # subscription declares one and the site's api ends in Guard.
            subscription = str(body.get("url") or body.get("builtin") or "").strip()
            if not subscription:
                subscription = hashlib.sha256(str(body.get("text") or "").encode()).hexdigest()
            if body.get("guard_async"):
                # 网关约 30s 就返回；探测放后台，UI 轮询，支持数百站点与更长超时。
                guard_job = hashlib.sha256(
                    (subscription + str(time.time_ns())).encode()).hexdigest()[:24]
                job = {"id": guard_job, "status": "running", "created": time.time(),
                       "finished": 0.0, "report": None, "error": ""}
                _GUARD_IMPORT_JOBS[guard_job] = job
                for stale in [k for k, v in _GUARD_IMPORT_JOBS.items()
                              if time.time() - v["created"] > 3600]:
                    _GUARD_IMPORT_JOBS.pop(stale, None)

                async def _run_guard_import(job=job, sites=list(guard_sites),
                                            sub=subscription,
                                            jar=str(groups.get("jar_url") or ""),
                                            xin=list(xinmo_cands)):
                    xr = None
                    if xin:
                        try:
                            xr = await providers.xinmo_import_sites(
                                xin, config, subscription=sub,
                                deadline_seconds=600)
                        except Exception as exc:  # noqa: BLE001
                            _log.warning("xinmo background import failed: %s", exc)
                            xr = None
                        if xr:
                            if xr.get("enabled_count"):
                                _search_cache.clear()
                                _AGG_CACHE.clear()
                                try:
                                    config.load()
                                except Exception:  # noqa: BLE001
                                    pass
                            if xr.get("not_xinmo"):
                                sites = list(sites) + list(xr["not_xinmo"])
                    try:
                        job["report"] = _merge_import_reports(
                            await providers.guard_native_import_sites(
                                sites, config, subscription=sub, jar_url=jar,
                                deadline_seconds=900), xr)
                        job["status"] = "done"
                    except Exception as exc:  # noqa: BLE001
                        _log.warning("guard async subscription import failed: %s", exc)
                        job["report"] = _merge_import_reports(
                            _unsupported_android_report(sites), xr)
                        job["status"] = "done"
                        job["error"] = str(exc)[:300]
                    finally:
                        job["finished"] = time.time()
                        # 后台探测完成后把结果并回订阅快照：否则管理页里
                        # Guard/心魔线路永远停留在「导入中」或干脆看不到。
                        try:
                            import subscriptions as _subsm
                            _items = list((job.get("report") or {}).get("items") or [])
                            if sub and _items and _subsm.get(sub):
                                _rec0 = _subsm.get(sub)
                                _by_fp = {}
                                for _old in (_rec0.get("lines") or []):
                                    _by_fp[str(_old.get("fp")
                                               or _subsm.line_fp(_old))] = _old
                                _srcs = {str(x.get("id") or ""): x
                                         for x in config.all_sources()}
                                for _it in _items:
                                    _line = {
                                        "name": _it.get("name"),
                                        "api": str(_it.get("api") or ""),
                                        "format": ("xinmo"
                                                   if _it.get("format") == "xinmo"
                                                   else "guard"),
                                        "status": ("enabled" if _it.get("enabled")
                                                   else "disabled"),
                                        "reason": str(_it.get("reason") or "")[:120],
                                        "source_id": str(_it.get("id") or ""),
                                        "key": str(_it.get("key") or ""),
                                        "jar": bool(_it.get("jar")),
                                    }
                                    _fp = _subsm.line_fp(_line)
                                    _line["fp"] = _fp
                                    _prev = _by_fp.get(_fp) or {}
                                    for _k in ("alive", "alive_at", "alive_note",
                                               "alive_ms"):
                                        if _k in _prev:
                                            _line[_k] = _prev[_k]
                                    _src = _srcs.get(_line["source_id"])
                                    _line["in_wall"] = bool(
                                        _src and _src.get("enabled")
                                        and not _src.get("runtime_unavailable"))
                                    _by_fp[_fp] = _line
                                _subsm.replace_lines(sub, list(_by_fp.values()))
                        except Exception as _exc:  # noqa: BLE001
                            _log.warning("guard import snapshot merge failed: %s", _exc)

                job["task"] = asyncio.create_task(_run_guard_import())
                guard_report = {"async": True, "job": guard_job, "items": []}
            else:
                if xinmo_cands:
                    try:
                        xinmo_report = await providers.xinmo_import_sites(
                            xinmo_cands, config, subscription=subscription,
                            deadline_seconds=120.0)
                        if xinmo_report.get("not_xinmo"):
                            guard_sites = list(guard_sites) + list(
                                xinmo_report["not_xinmo"])
                    except Exception as exc:  # noqa: BLE001
                        _log.warning("xinmo subscription import failed: %s", exc)
                        xinmo_report = None
                try:
                    guard_report = _merge_import_reports(
                        await providers.guard_native_import_sites(
                            guard_sites, config, subscription=subscription,
                            jar_url=str(groups.get("jar_url") or "")),
                        xinmo_report)
                except Exception as exc:  # noqa: BLE001
                    _log.warning("guard native subscription import failed: %s", exc)
                    guard_report = _merge_import_reports(
                        _unsupported_android_report(guard_sites), xinmo_report)
        else:
            guard_report = _unsupported_android_report(guard_sites)
    csp_report = _unsupported_android_report(csp_items)
    if guard_report and not guard_report.get("skipped_runtime"):
        runtime = {"feature": True, "ready": True, "engine": "guard-native",
                   "enabled_count": guard_report.get("enabled_count", 0)}
    else:
        runtime = ({"feature": False, "ready": False, "reason": "主线已移除安卓运行时"}
                   if guard_sites or csp_items else None)
    drpy_report = None

    if cms_added or t4_report["added"] or (drpy_report and drpy_report.get("added")):
        _search_cache.clear(); _AGG_CACHE.clear()
        _schedule_routes_refresh()

    # ---------- 线路快照：管理页按订阅展示「线路 + 格式 + 状态」 ----------
    _lines: list[dict] = []

    def _snap_line(name, api="", fmt="", status="disabled", reason="",
                   source_id="", key="", jar=False):
        _lines.append({"name": str(name or key or api or "未命名")[:80],
                       "api": str(api or ""), "format": fmt, "status": status,
                       "reason": str(reason or ""), "source_id": str(source_id or ""),
                       "key": str(key or ""), "jar": bool(jar)})

    _cms_added = set(cms_added)
    _cms_ids = {row["id"] for row in config.all_sources()}
    for _c in (cms_cands[:80] or []):
        _sid = config.make_custom_id(_c["api"])
        _st = ("enabled" if _c["name"] in _cms_added
               else "duplicate" if _sid in _cms_ids else "unreachable")
        _snap_line(_c.get("name"), _c.get("api"), "cms", _st,
                   "" if _st != "unreachable" else "探测不可达", _sid)
    try:
        import t4 as _t4mod
        _t4_added = set(t4_report.get("added_names") or [])
        for _t in (groups.get("t4") or []):
            _sid = _t4mod.source_id(_t.get("api", ""), _t.get("ext"))
            _snap_line(_t.get("name"), _t.get("api"), "t4",
                       "enabled" if _t.get("name") in _t4_added else "duplicate", "",
                       _sid)
    except Exception:
        pass
    for _it in ((guard_report or {}).get("items") or []):
        _snap_line(_it.get("name"), _it.get("api"), "guard",
                   "enabled" if _it.get("enabled") else "disabled",
                   _it.get("reason", ""), _it.get("id", ""), _it.get("key", ""),
                   bool(_it.get("jar")))
    for _it in ((drpy_report or {}).get("items") or []):
        _snap_line(_it.get("name"), "", "drpy",
                   "enabled" if _it.get("enabled") else "disabled",
                   "" if _it.get("script_ready") else "脚本未就绪",
                   _it.get("key", ""), _it.get("key", ""))
    for _it in ((xinmo_report or {}).get("items") or []):
        _snap_line(_it.get("name"), _it.get("api"), "xinmo",
                   "enabled" if _it.get("enabled") else "disabled",
                   _it.get("reason", ""), _it.get("id", ""), _it.get("key", ""))
    for _it in ((csp_report or {}).get("items") or []):
        _snap_line(_it.get("name"), _it.get("api"), "csp", "disabled",
                   _it.get("reason", ""), "", _it.get("key", ""))
    for _dl in _sub_dups:
        _lines.append(_dl)
    # 同一份订阅内部也可能重复（同一站点被同时登记成 guard 与 xinmo 等）：
    # 只保留最先出现的一条，其余标注重复，避免线路墙出现两条一模一样的线。
    import subscriptions as _submod
    _seen_fp: dict = {}
    for _ln in _lines:
        if str(_ln.get("status") or "") == "duplicate":
            continue
        _fp = str(_ln.get("fp") or _submod.line_fp(_ln))
        _ln["fp"] = _fp
        _owner = _seen_fp.get(_fp)
        if _owner is not None:
            _ln["status"] = "duplicate"
            _ln["reason"] = "本订阅内与「%s」重复，已剔除" % str(_owner)[:40]
            continue
        _seen_fp[_fp] = str(_ln.get("name") or "")
    # 兜底解析 source_id，并标出这条线路是否真的进了线路墙（enabled 且未被
    # 运行时标记停用）——用户此前完全看不到「有没有入墙」。
    _src_by_id = {str(s.get("id") or ""): s for s in config.all_sources()}
    for _ln in _lines:
        _src = _src_by_id.get(str(_ln.get("source_id") or ""))
        if _src is None and str(_ln.get("api") or "").startswith(("http://", "https://")):
            _src = _src_by_id.get(config.make_custom_id(str(_ln.get("api"))))
        if _src is None and _ln.get("name"):
            _src = next((s for s in _src_by_id.values()
                         if s.get("name") == _ln.get("name")), None)
        if _src is not None:
            _ln["source_id"] = str(_src.get("id") or _ln.get("source_id") or "")
            _ln["in_wall"] = bool(_src.get("enabled")
                                  and not _src.get("runtime_unavailable"))
            if not _ln["in_wall"]:
                _ln["reason"] = (_ln.get("reason")
                                 or str(_src.get("runtime_reason") or "已停用"))
        else:
            _ln["in_wall"] = False
    _kind = " ".join(f"{_k}:{sum(1 for x in _lines if x['format'] == _k)}"
                     for _k in ("cms", "t4", "guard", "drpy", "python", "xinmo", "csp")
                     if any(x["format"] == _k for x in _lines))

    sub_url = str(body.get("url") or "").strip()
    if sub_url:
        # 注意：_subs 在本函数里是订阅数量（int），不能被模块别名覆盖，
        # 否则响应里的 "subscriptions" 会变成模块对象 → 序列化 500。
        import subscriptions as _submod
        _submod.register(sub_url, name=str(body.get("name") or ""),
                         refresh_days=body.get("refresh_days", 1),
                         lines=_lines, kind=_kind)
        # 手动更新同样按线路去重：本次订阅里与更早订阅重复的既有源一并剔除，
        # 否则更新后老重复源仍留在线路墙上（用户明确要求每次更新都去重）。
        _rec_now = _submod.get(sub_url)
        if _rec_now:
            _kept: list[dict] = []
            _purged_n = 0
            for _ln in (_rec_now.get("lines") or []):
                if str(_ln.get("status") or "") == "duplicate":
                    _kept.append(_ln)
                    continue
                if _submod.dup_owner(_ln, _dup_index):
                    _purged_n += await _delete_sub_source(_ln)
                    continue
                _kept.append(_ln)
            if _purged_n or len(_kept) != len(_rec_now.get("lines") or []):
                _submod.replace_lines(sub_url, _kept)

    return {"code": 0, "msg": "", "data": {
        "scanned": len(raw_sites),
        "subscriptions": _subs,
        "t4": t4_report,
        "cms": {
            "candidates": len(cms_cands),
            "added": len(cms_added),
            "added_names": cms_added,
            "duplicate": cms_dup,
            "probe_truncated": max(0, len(cms_cands) - 80),
            "add_truncated": max(0, len(cms_cands) - 60),
        },
        "guard": guard_report,
        "guard_job": guard_job,
        "csp": csp_report,
        "xinmo": xinmo_report,
        "drpy": drpy_report,
        "runtime": runtime,
        "skipped": len(skipped),
        "skipped_detail": skipped[:60],
        "ad_rules_added": ad_rules_added,
    }}


def _sub_line_source(line: dict, srcs: list[dict] | None = None) -> dict | None:
    """把订阅快照里的一行解析回 config 源（用于入墙/启用/删除/探活）。"""
    srcs = config.all_sources() if srcs is None else srcs
    sid = str(line.get("source_id") or "")
    for s in srcs:
        if sid and str(s.get("id") or "") == sid:
            return s
    api = str(line.get("api") or "")
    if api.startswith(("http://", "https://")):
        cid = config.make_custom_id(api)
        for s in srcs:
            if str(s.get("id") or "") == cid:
                return s
    name = str(line.get("name") or "")
    return next((s for s in srcs if name and str(s.get("name") or "") == name), None)


def _sub_lines_view(rec: dict) -> dict:
    """订阅记录 + 每条线路的实时入墙状态（enabled/未启用/无对应源）。"""
    import subscriptions as _subs
    srcs = config.all_sources()
    out = dict(rec)
    lines = []
    dirty = False
    for raw in rec.get("lines") or []:
        line = dict(raw)
        if not line.get("fp"):
            line["fp"] = _subs.line_fp(line)
            dirty = True
        src = _sub_line_source(line, srcs)
        if src is not None:
            line["source_id"] = str(src.get("id") or line.get("source_id") or "")
            line["in_wall"] = bool(src.get("enabled")
                                   and not src.get("runtime_unavailable"))
            line["wall_reason"] = "" if line["in_wall"] else str(
                src.get("runtime_reason") or "已停用")
            line["owned"] = True
        else:
            line["in_wall"] = False
            line["owned"] = False
            # 源已经被删掉（导入后清理、规则下载失败、用户手动删源）：不能再显示成
            # 「可用」——那正是用户抱怨的「不知道到底有没有入线路墙」。
            # 只有「导入时可用、现在源不见了」才改判已移除；导入就失败的线路
            # 保留原始原因（未启用/不可达），用户才知道到底卡在哪一步。
            if str(line.get("status") or "") == "enabled":
                line["status"] = "removed"
                line["reason"] = (line.get("reason")
                                  or "线路已不在线路墙（源已删除）")
            line["wall_reason"] = ("重复已剔除"
                                   if line.get("status") == "duplicate"
                                   else "未登记为线路")
        lines.append(line)
    out["lines"] = lines
    if dirty:
        try:
            _subs.replace_lines(rec.get("url"), lines)
        except Exception:  # noqa: BLE001
            pass
    return out


@app.get("/v/api/ext/subscriptions")
async def ext_subscriptions_list():
    import subscriptions as _subs
    return {"code": 0, "msg": "", "data": [_sub_lines_view(r)
                                           for r in _subs.list_subscriptions()]}


async def _probe_sub_line(src: dict | None) -> dict:
    """用真实搜索探活一条订阅线路；空结果视为不可用（不猜站点存活）。"""
    if src is None:
        return {"alive": "missing", "ms": 0, "note": "没有对应的源"}
    probe = dict(src, enabled=True)
    t0 = _clock.monotonic()
    try:
        rows = await asyncio.wait_for(
            providers.search_all(providers.PROBE_HOT_KEYWORDS[0], [probe], 15.0),
            timeout=20)
        n = len(rows or [])
    except asyncio.TimeoutError:
        return {"alive": "dead", "ms": int((_clock.monotonic() - t0) * 1000),
                "note": "探活超时（20s）"}
    except Exception as exc:  # noqa: BLE001
        return {"alive": "dead", "ms": int((_clock.monotonic() - t0) * 1000),
                "note": f"探活失败：{type(exc).__name__}"}
    ms = int((_clock.monotonic() - t0) * 1000)
    if n <= 0:
        return {"alive": "dead", "ms": ms, "note": "搜索无结果（站点可能失效或改版）"}
    return {"alive": "ok", "ms": ms, "note": f"{n} 条结果"}


@app.post("/v/api/ext/subscriptions/probe")
async def ext_subscriptions_probe(request: Request):
    """按订阅探活其线路；结果写回快照，管理页直接显示存活状态。"""
    import subscriptions as _subs
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    url = str((body or {}).get("url") or "").strip()
    rec = _subs.get(url)
    if not rec:
        return JSONResponse({"code": 404, "msg": "订阅不存在", "data": None},
                            status_code=404)
    want = {str(x) for x in (body.get("fps") or [])}
    targets = [ln for ln in (rec.get("lines") or [])
               if str(ln.get("status") or "") != "duplicate"
               and (not want or str(ln.get("fp") or _subs.line_fp(ln)) in want)]
    srcs = config.all_sources()
    # 未导入的线路没有对应的源，探活没有意义（也避免 243 条里大半空转）。
    targets = [ln for ln in targets
               if _sub_line_source(ln, srcs) is not None]
    if not targets:
        return {"code": 0, "msg": "", "data": {"probed": 0, "alive": 0}}
    if not want and len(targets) > 6:
        # 「全部探活」可能上百条，逐条真实搜索会超过网关 30s：转后台 job，
        # 管理页轮询进度，避免请求被掐断后线路状态半新半旧。
        job = _SUB_PROBE_JOBS.get(url) or {}
        if job.get("status") == "running":
            return {"code": 0, "msg": "", "data": {
                "async": True, "job": url, "total": int(job.get("total") or 0),
                "running": True}}
        _SUB_PROBE_JOBS[url] = {"status": "queued", "total": len(targets),
                                "done": 0, "alive": 0, "started": time.time(),
                                "finished": 0.0, "error": "", "current": "",
                                "task": None}
        task = asyncio.create_task(_run_sub_probe(url, list(targets)))
        _SUB_PROBE_JOBS[url]["task"] = task
        return {"code": 0, "msg": "", "data": {
            "async": True, "job": url, "total": len(targets)}}
    sem = asyncio.Semaphore(4)
    srcs = config.all_sources()

    async def one(line: dict) -> dict:
        fp = str(line.get("fp") or _subs.line_fp(line))
        async with sem:
            res = await _probe_sub_line(_sub_line_source(line, srcs))
        _subs.set_line_state(url, fp, alive=res["alive"],
                             alive_at=int(time.time()),
                             alive_note=res.get("note", ""),
                             alive_ms=int(res.get("ms") or 0))
        return {"fp": fp, "name": line.get("name", ""), **res}

    results = await asyncio.gather(*[one(ln) for ln in targets])
    return {"code": 0, "msg": "", "data": {
        "probed": len(results),
        "alive": sum(1 for r in results if r["alive"] == "ok"),
        "results": results}}


_SUB_PROBE_JOBS: dict = {}


async def _run_sub_probe(url: str, targets: list[dict]) -> None:
    """后台逐条探活一个订阅，进度写 _SUB_PROBE_JOBS 供管理页轮询。"""
    import subscriptions as _subs
    job = _SUB_PROBE_JOBS.setdefault(url, {})
    job.update({"status": "running", "total": len(targets), "done": 0, "alive": 0,
                "started": time.time(), "finished": 0.0, "error": "",
                "current": ""})
    sem = asyncio.Semaphore(6)
    srcs = config.all_sources()

    async def one(line: dict) -> None:
        fp = str(line.get("fp") or _subs.line_fp(line))
        async with sem:
            job["current"] = str(line.get("name") or "")[:40]
            res = await _probe_sub_line(_sub_line_source(line, srcs))
        _subs.set_line_state(url, fp, alive=res["alive"],
                             alive_at=int(time.time()),
                             alive_note=res.get("note", ""),
                             alive_ms=int(res.get("ms") or 0))
        job["done"] = int(job.get("done") or 0) + 1
        if res["alive"] == "ok":
            job["alive"] = int(job.get("alive") or 0) + 1

    try:
        await asyncio.gather(*[one(ln) for ln in targets])
        job["status"] = "done"
    except Exception as exc:  # noqa: BLE001
        job["status"] = "done"
        job["error"] = f"{type(exc).__name__}: {exc}"[:200]
        _log.warning("subscription probe failed url=%s err=%s", url, exc)
    finally:
        job["current"] = ""
        job["finished"] = time.time()


@app.get("/v/api/ext/subscriptions/probe-status")
async def ext_subscriptions_probe_status(url: str = ""):
    job = _SUB_PROBE_JOBS.get(str(url or "").strip()) or {}
    if not job:
        return {"code": 0, "msg": "", "data": {"status": "none"}}
    return {"code": 0, "msg": "", "data": {
        k: job.get(k) for k in ("status", "total", "done", "alive", "started",
                                "finished", "error", "current")}}


async def _delete_sub_source(line: dict) -> int:
    """删除一条订阅线路对应的源（drpy/心魔同时清本地规则）。"""
    src = _sub_line_source(line)
    if src is None:
        return 0
    fmt = str(line.get("format") or "")
    if fmt == "drpy" or src.get("drpy"):
        try:
            import drpy as _drpym
            key = str(src.get("drpy_key") or line.get("source_id") or "")
            if key and _drpym.remove_remote(key):
                pass
        except Exception:  # noqa: BLE001
            pass
    if fmt == "xinmo" or src.get("xinmo"):
        try:
            import xinmo as _xmod
            key = str(src.get("xinmo_key") or "")
            if key:
                _xmod.drop(key)
        except Exception:  # noqa: BLE001
            pass
    ok, _msg = config.remove_source(str(src.get("id") or ""))
    return 1 if ok else 0


@app.post("/v/api/ext/subscriptions/line")
async def ext_subscriptions_line(request: Request):
    """订阅内单条线路操作：{url, fp, action: enable|disable|delete}。"""
    import subscriptions as _subs
    body = await request.json()
    url = str((body or {}).get("url") or "").strip()
    fp = str((body or {}).get("fp") or "")
    action = str((body or {}).get("action") or "").strip().lower()
    rec = _subs.get(url)
    if not rec:
        return JSONResponse({"code": 404, "msg": "订阅不存在", "data": None},
                            status_code=404)
    line = _subs.find_line(url, fp)
    if not line:
        return JSONResponse({"code": 404, "msg": "线路不存在", "data": None},
                            status_code=404)
    if action in ("enable", "disable"):
        src = _sub_line_source(line)
        if src is None:
            return JSONResponse({"code": 400, "msg": "该线路没有对应的源，请重新导入",
                                 "data": None}, status_code=400)
        ok, msg = config.set_source_enabled(str(src.get("id") or ""),
                                            action == "enable")
        if not ok:
            return JSONResponse({"code": 400, "msg": msg, "data": None},
                                status_code=400)
        _subs.set_line_state(url, fp,
                             status="enabled" if action == "enable" else "disabled",
                             reason="" if action == "enable" else "手动停用")
        _search_cache.clear(); _AGG_CACHE.clear()
        _schedule_routes_refresh()
        return {"code": 0, "msg": "ok", "data": {"url": url, "fp": fp,
                                                 "in_wall": action == "enable"}}
    if action == "delete":
        removed = await _delete_sub_source(line)
        rest = [ln for ln in (rec.get("lines") or [])
                if str(ln.get("fp") or _subs.line_fp(ln)) != fp]
        _subs.replace_lines(url, rest)
        if removed:
            _search_cache.clear(); _AGG_CACHE.clear()
            _schedule_routes_refresh()
        return {"code": 0, "msg": "", "data": {"removed": removed}}
    return JSONResponse({"code": 400, "msg": "未知 action", "data": None},
                        status_code=400)


@app.post("/v/api/ext/subscriptions/dedupe")
async def ext_subscriptions_dedupe(request: Request):
    """全库按线路去重：后添加的订阅里与更早订阅重复的线路连同源一起剔除。"""
    import subscriptions as _subs
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    known = {str(s.get("id") or "") for s in config.all_sources()}
    res = _subs.tidy_duplicates(known)
    removed = 0
    purged: list[str] = []
    for rec in _subs.list_subscriptions():
        keep, dropped = [], []
        for line in rec.get("lines") or []:
            if str(line.get("status") or "") == "duplicate":
                n = await _delete_sub_source(line)
                if n:
                    removed += n
                    purged.append(str(line.get("name") or line.get("key") or ""))
                continue
            keep.append(line)
        if len(keep) != len(rec.get("lines") or []):
            _subs.replace_lines(rec.get("url"), keep)
    if removed:
        _search_cache.clear(); _AGG_CACHE.clear()
        _schedule_routes_refresh()
    return {"code": 0, "msg": "", "data": {
        "marked": int(res.get("marked") or 0), "removed": removed,
        "purged": purged[:60]}}


@app.post("/v/api/ext/subscriptions/check")
async def ext_subscriptions_check(request: Request):
    """轻量检测订阅地址：只拉取/解析，不导入线路、不改订阅状态。"""
    import subscriptions as _subs
    import tvbox as _tvbox
    try:
        body = await request.json()
    except Exception:
        body = {}
    try:
        concurrency = max(1, min(6, int(body.get("concurrency") or 4)))
    except (TypeError, ValueError):
        concurrency = 4
    recs = _subs.list_subscriptions()
    sem = asyncio.Semaphore(concurrency)

    async def one(rec: dict) -> dict:
        url = str(rec.get("url") or "")
        started = _clock.monotonic()
        try:
            async with sem:
                sites, subs, _spider, _base, _rules = await asyncio.wait_for(
                    _tvbox.load_subscription_full(url=url), timeout=15)
            ok = bool(sites)
            return {"url": url, "name": rec.get("name", ""), "ok": ok,
                    "sites": len(sites), "subs": subs,
                    "elapsed_ms": int((_clock.monotonic() - started) * 1000),
                    "error": "" if ok else "订阅可访问但没有可用站点"}
        except asyncio.TimeoutError:
            error = "检测超时（15s）"
        except Exception as exc:  # noqa: BLE001
            error = str(exc)[:200]
        return {"url": url, "name": rec.get("name", ""), "ok": False,
                "sites": 0, "subs": 0,
                "elapsed_ms": int((_clock.monotonic() - started) * 1000),
                "error": error}

    results = await asyncio.gather(*[one(rec) for rec in recs])
    alive = sum(1 for r in results if r["ok"])
    return {"code": 0, "msg": "", "data": {
        "total": len(results), "alive": alive,
        "dead": len(results) - alive, "results": results}}


async def _remove_subscription_record(url: str, *, purge: bool = True) -> int:
    """删除一个订阅记录，按需清理其已导入线路，返回清理线路数。"""
    import subscriptions as _subs
    rec = _subs.get(url)
    if not rec:
        return 0
    removed_lines = 0
    if purge:
        for line in rec.get("lines") or []:
            fmt = str(line.get("format") or "")
            sid = str(line.get("source_id") or "")
            if fmt == "xinmo":
                try:
                    import xinmo as _xmod
                    src = next((x for x in config.all_sources()
                                if x.get("id") == sid), {})
                    key = str(src.get("xinmo_key") or "")
                    if key:
                        _xmod.drop(key)
                    if sid:
                        ok, _msg = config.remove_source(sid)
                        if ok:
                            removed_lines += 1
                except Exception:
                    pass
                continue
            if sid and fmt in ("cms", "t4", "guard"):
                try:
                    ok, _msg = config.remove_source(sid)
                    if ok:
                        removed_lines += 1
                except Exception:
                    pass
    _subs.remove(url)
    if removed_lines:
        try:
            _search_cache.clear(); _AGG_CACHE.clear()
        except Exception:
            pass
        _schedule_routes_refresh()
    return removed_lines


@app.post("/v/api/ext/subscriptions/prune")
async def ext_subscriptions_prune(request: Request):
    """批量删除指定订阅（用于一键检测后的失效清理）。"""
    import subscriptions as _subs
    try:
        body = await request.json()
    except Exception:
        body = {}
    urls = body.get("urls")
    if not isinstance(urls, list) or not urls:
        return JSONResponse({"code": 400, "msg": "urls 必须是非空数组",
                             "data": None}, status_code=400)
    purge = bool(body.get("purge", True))
    deleted: list[str] = []
    missing: list[str] = []
    removed_lines = 0
    for value in urls[:100]:
        url = str(value or "").strip()
        if not url:
            continue
        if not _subs.get(url):
            missing.append(url)
            continue
        removed_lines += await _remove_subscription_record(url, purge=purge)
        deleted.append(url)
    return {"code": 0, "msg": "", "data": {
        "deleted": len(deleted), "deleted_urls": deleted,
        "missing": missing, "removed_lines": removed_lines}}


@app.post("/v/api/ext/subscriptions/refresh-days")
async def ext_subscriptions_refresh_days(request: Request):
    import subscriptions as _subs
    body = await request.json()
    url = str(body.get("url") or "").strip()
    if not url:
        return JSONResponse({"code": 400, "msg": "缺少 url", "data": None},
                            status_code=400)
    return {"code": 0, "msg": "", "data": _subs.set_refresh_days(
        url, body.get("refresh_days", 0))}


@app.post("/v/api/ext/subscriptions/refresh")
async def ext_subscriptions_refresh_now(request: Request):
    import subscriptions as _subs
    try:
        body = await request.json()
    except Exception:
        body = {}
    one = str((body or {}).get("url") or "").strip()

    # 与后台调度共用同一导入路径；手动成功会清除失败暂停状态。
    async def _refresh(url: str):
        class _Req:
            async def json(self):
                return {"url": url}
        resp = await ext_import_subscription(_Req())
        if resp.get("code") != 0:
            raise RuntimeError(resp.get("msg") or "订阅刷新失败")
    if one:
        if not _subs.get(one):
            return JSONResponse({"code": 404, "msg": "订阅不存在", "data": None},
                                status_code=404)
        try:
            await _refresh(one)
        except Exception as exc:  # noqa: BLE001
            _subs.mark_failure(one, str(exc))
            return {"code": 502, "msg": f"刷新失败：{str(exc)[:200]}", "data": None}
        rec = _subs.get(one)
        return {"code": 0, "msg": "", "data": {"refreshed": 1,
                                               "subscription": _subs.get(one)}}
    return {"code": 0, "msg": "", "data": await _subs.refresh_due(_refresh)}


@app.post("/v/api/ext/subscriptions/update")
async def ext_subscriptions_update(request: Request):
    """修改订阅：{url, name?, refresh_days?, url_new?}。"""
    import subscriptions as _subs
    body = await request.json()
    url = str(body.get("url") or "").strip()
    if not _subs.get(url):
        return JSONResponse({"code": 404, "msg": "订阅不存在", "data": None},
                            status_code=404)
    try:
        rec = _subs.update(url, name=body.get("name"),
                           refresh_days=body.get("refresh_days"),
                           url_new=body.get("url_new"))
    except ValueError as exc:
        return JSONResponse({"code": 400, "msg": str(exc), "data": None},
                            status_code=400)
    return {"code": 0, "msg": "", "data": rec}


@app.post("/v/api/ext/subscriptions/delete")
async def ext_subscriptions_delete(request: Request):
    """删除订阅：{url, purge?}。purge=true 时同时移除该订阅已导入的线路。"""
    import subscriptions as _subs
    body = await request.json()
    url = str(body.get("url") or "").strip()
    rec = _subs.get(url)
    if not rec:
        return JSONResponse({"code": 404, "msg": "订阅不存在", "data": None},
                            status_code=404)
    removed_lines = await _remove_subscription_record(url, purge=bool(body.get("purge", True)))
    return {"code": 0, "msg": "", "data": {"url": url,
                                           "removed_lines": removed_lines}}


@app.get("/v/api/ext/adfilter/status")
async def ext_adfilter_status():
    """m3u8 去广告状态：总开关 + 动态检测 + 已合并的订阅规则组数/域名数。"""
    import adfilter as _adf
    st = _adf.stats()
    st["dynamic"] = _adf._dynamic_enabled()
    st["sps"] = _adf.sps_enabled()
    # 附带各规则组的名称/域名，便于管理页展示
    st["groups"] = [{"name": g.get("name", ""),
                     "hosts": g.get("hosts", []),
                     "regex": len(g.get("regex", []))}
                    for g in _adf._load_rules()]
    return {"code": 0, "msg": "", "data": st}


@app.post("/v/api/ext/adfilter/toggle")
async def ext_adfilter_toggle(request: Request):
    """开关 m3u8 去广告。body: {"enabled":bool} / {"dynamic":bool} / {"sps":bool}"""
    import adfilter as _adf
    body = await request.json()
    if "dynamic" in body:
        config.save({"ad_filter_dynamic": bool(body.get("dynamic"))})
    if "sps" in body:
        config.save({"ad_filter_sps": bool(body.get("sps"))})
        if not bool(body.get("sps")):
            _adf.reset_sps_cache()
    if "enabled" in body:
        _adf.set_enabled(bool(body.get("enabled")))
    return {"code": 0, "msg": "",
            "data": {"enabled": _adf.enabled(),
                     "dynamic": _adf._dynamic_enabled(),
                     "sps": _adf.sps_enabled()}}


@app.post("/v/api/ext/adfilter/rules")
async def ext_adfilter_replace_rules(request: Request):
    """整体替换去广告规则（高级）。body: {"rules":[{name,hosts[],regex[]}]}"""
    import adfilter as _adf
    body = await request.json()
    n = _adf.replace_rules(body.get("rules") or [])
    return {"code": 0, "msg": "", "data": {"groups": n}}


@app.get("/v/online-admin")
async def admin_page(request: Request):
    from admin_ui import ADMIN_HTML, ADMIN_HTML_GZ
    headers = {"Cache-Control": "no-store, no-cache, must-revalidate",
               "Pragma": "no-cache", "Expires": "0",
               "Vary": "Accept-Encoding"}
    _ae = request.headers.get("accept-encoding", "").lower()
    if ("gzip" in _ae
            and not re.search(r"gzip\s*;\s*q=0(?:\.0*)?", _ae)):
        headers["Content-Encoding"] = "gzip"
        return Response(ADMIN_HTML_GZ,
                        media_type="text/html; charset=utf-8",
                        headers=headers)
    return Response(
        ADMIN_HTML,
        media_type="text/html; charset=utf-8",
        headers=headers)


@app.get("/v/ext/alipay-qr")
async def alipay_qr():
    """关于页支付宝收款码（随包静态图，full/lite 通用）。"""
    qr = Path(__file__).resolve().parent / "assets" / "alipay.jpg"
    if not qr.exists():
        return JSONResponse({"code": 404, "msg": "no qr"}, status_code=404)
    return FileResponse(qr, media_type="image/jpeg",
                        headers={"Cache-Control": "public, max-age=86400"})


@app.get("/v/ext/wechat-qr")
async def wechat_qr():
    """关于页微信赞赏码（随包静态图，full/lite 通用）。"""
    qr = Path(__file__).resolve().parent / "assets" / "wechat-qr.jpg"
    if not qr.exists():
        return JSONResponse({"code": 404, "msg": "no qr"}, status_code=404)
    return FileResponse(qr, media_type="image/jpeg",
                        headers={"Cache-Control": "public, max-age=86400"})





if "_drpy" not in globals():
    class _NoDrpy:
        """公开构建不含 JS 引擎；调用方拿到明确错误而不是模块级 NameError。"""

        def __getattr__(self, name):
            def _missing(*_a, **_kw):
                raise RuntimeError("当前版本不含 JS 爬虫")
            return _missing

    _drpy = _NoDrpy()


# ---------------- 在线源健康画像（成功率/延迟，自动降权，通用能力） ----------------
@app.get("/v/api/ext/source-health")
async def source_health():
    snap = sourcehealth.snapshot()
    # 按健康等级、成功率、延迟排序输出，便于管理页展示
    rows = sorted(
        snap.values(),
        key=lambda s: (s.get("grade", 1),
                       -s.get("success_rate", 0),
                       s.get("avg_latency", 99)))
    return JSONResponse({"code": 0, "data": {"sources": rows}})


@app.post("/v/api/ext/source-health/reset")
async def source_health_reset(request: Request):
    try:
        body = await request.json()
    except Exception:
        body = {}
    sourcehealth.reset((body or {}).get("key"))
    return JSONResponse({"code": 0})


# ---------------- 本片线路预测（linepredict）：海报预热→本片最快线→秒播 ----------------
@app.get("/v/api/ext/linepredict")
async def linepredict_status():
    """返回当前已预测的本片最快线数与在途预热数（调试/管理页用）。"""
    return JSONResponse({"code": 0, "data": {
        "remembered": linepredict.count(),
        "inflight": linepredict.inflight_count(),
        "recent": [dict(r, title=(store.get_title_by_guid(r.get("og", "")) or {}
                                  ).get("title", r.get("og", "")[:12]))
                   for r in linepredict.snapshot(40)],
        "config": {
            "enabled": bool(config.get().get("linepredict_enabled", True)),
            "max_lines": int(config.get().get("linepredict_max_lines", 2) or 2),
            "ttl_min": int(config.get().get("linepredict_ttl_min", 30) or 30),
            "prewarm_mode": str(config.get().get("prewarm_mode", "realtime")),
            "chart_bindings": chartbind.bind_store.status()}}})


@app.post("/v/api/ext/linepredict/config")
async def linepredict_config(request: Request):
    body = await request.json()
    patch = {}
    if "enabled" in body:
        patch["linepredict_enabled"] = bool(body["enabled"])
    if "max_lines" in body:
        try:
            patch["linepredict_max_lines"] = min(3, max(1, int(body["max_lines"])))
        except (TypeError, ValueError):
            pass
    if patch:
        config.save(patch)
    return JSONResponse({"code": 0, "data": patch})


@app.post("/v/api/ext/linepredict/reset")
async def linepredict_reset():
    linepredict.reset()
    _LINE_FAST.clear()
    return JSONResponse({"code": 0})




# ------------------------------------------------------------- 客户端断开

# starlette 的 Request.body()/receive 在客户端中途断开（关页面、切集、断网、
# 播放器 seek 取消）时会抛 ClientDisconnect。没有人接管时它会一路穿过所有
# 中间件，被 uvicorn 打成整屏「Exception in ASGI application」traceback：
# 既刷爆日志，也把真正的 5xx 淹没。这里回 499（客户端已关闭请求），只覆盖
# 「请求体都没读完就断开」这一类，不影响任何正常响应。
@app.exception_handler(ClientDisconnect)
async def _client_disconnected(request: Request, exc: Exception):
    try:
        _log.info("client gone path=%s method=%s",
                  request.url.path, request.method)
    except Exception:
        pass
    return Response(status_code=499)


# ------------------------------------------------------------- 兜底透传

@app.api_route("/{full_path:path}",
               methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"])
async def catch_all(request: Request, full_path: str):
    # 本地视频/文件等大响应必须流式透传（不缓冲整文件），避免打满内存拖死系统；
    # 该函数内部对普通 JSON 自动回落到缓冲透传。
    return await forward_upstream_streaming(request)


# ===== 从 1.4.116 移植的功能路由 =====

@app.get("/v/api/ext/poster/title")
async def ext_title_poster(t: str = "", y: str = ""):
    """片名占位海报：TMDB 图床不可达时按片名渲染 JPEG（长缓存）。"""
    title = (t or "").strip()[:60]
    if not title:
        return Response(status_code=404)
    try:
        import titleposter
        body = titleposter.render(title, (y or "").strip()[:4])
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"code": -1, "msg": f"poster {type(exc).__name__}"},
                            status_code=500)
    return Response(content=body, media_type="image/jpeg",
                    headers={"Cache-Control": "public, max-age=604800"})

@app.get("/v/api/ext/bind-ready")
async def ext_bind_ready(request: Request):
    """概览「绑定就绪」：就绪时间与当前可播结论（只读，过期时顺手后台补抓）。"""
    cfg = config.get()
    if cfg.get("hot_library_enabled", True):
        # 打开概览发现热门资源过期/为空时自动补抓，不必等用户点按钮。
        hot_cache.maybe_refresh_in_background(
            store, min_age=max(1800, int(cfg.get("hot_refresh_interval",
                                                  6 * 3600))))
    return {"ok": True, "data": _bind_ready_snapshot()}

_DANMAKU_HLS_JS = Path(__file__).resolve().parent / "assets" / "hls" / "hls.min.js"


@app.get("/v/danmaku/play")
async def danmaku_play_page():
    """自带弹幕的 Web 播放页（hls.js + canvas 弹幕引擎）。

    不碰 fnOS 自带播放器：用户从管理台或影片链接带 guid 进来，这里复用同一套
    /v/media/online/<mg>/main.m3u8 取流，在画面上叠一层弹幕。
    """
    return HTMLResponse(danmaku_ui.PLAYER_HTML, headers={"Cache-Control": "no-store"})


@app.get("/v/danmaku/static/hls.min.js")
async def danmaku_hls_js():
    if not _DANMAKU_HLS_JS.exists():
        return JSONResponse({"code": 404, "msg": "hls.js 未内置"}, status_code=404)
    return FileResponse(_DANMAKU_HLS_JS, media_type="text/javascript",
                        headers={"Cache-Control": "public, max-age=604800"})


_DANMAKU_INJECT_JS = Path(__file__).resolve().parent / "assets" / "danmaku" / "inject.js"


@app.get("/v/danmaku/inject.js")
async def danmaku_inject_js():
    """Web 播放器弹幕层：由代理注入到 fnOS 影视页面，官方文件一个都不改。"""
    if not _DANMAKU_INJECT_JS.exists():
        return JSONResponse({"code": 404, "msg": "inject.js 缺失"}, status_code=404)
    return FileResponse(_DANMAKU_INJECT_JS, media_type="text/javascript",
                        headers={"Cache-Control": "no-cache"})


@app.api_route("/v/danmaku/api/v2/{path:path}", methods=["GET", "POST", "OPTIONS"])
async def danmaku_api_proxy(path: str, request: Request):
    """danmu_api 协议反代：TV / 手机 / iOS 把「弹幕接口」指向本服务即可。

    客户端只需一个能 POST /api/v2/match、GET /api/v2/comment/{id} 的地址；
    填 http://<NAS>:<端口>/v/danmaku 就会打到 /v/danmaku/api/v2/*，由这里转发到
    本机组件（127.0.0.1:<danmaku_port>）或用户填的外部实例，客户端不用直连 19321。
    """
    cors = {"Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type, Authorization"}
    if request.method == "OPTIONS":
        return Response(status_code=204, headers=cors)
    if not (danmaku.enabled() or danmaku._external()):
        return JSONResponse({"code": 503, "msg": "弹幕组件未启用：请在管理台「播放设置 → 弹幕」开启"},
                            status_code=503, headers=cors)
    base = (danmaku.base_url() or "").rstrip("/")
    if not base:
        return JSONResponse({"code": 503, "msg": "弹幕服务地址未就绪"}, status_code=503, headers=cors)
    url = f"{base}/api/v2/{path}"
    if request.url.query:
        url += "?" + request.url.query
    body = await request.body() if request.method != "GET" else None
    ctype = request.headers.get("content-type") or "application/json"
    try:
        # 弹幕上游是本机组件/内网实例：不读 HTTP(S)_PROXY 等环境变量，
        # 否则代理环境里 127.0.0.1 也会被绕出去（表现为 502）。
        async with httpx.AsyncClient(timeout=20.0, trust_env=False) as cli:
            up = await cli.request(request.method, url, content=body,
                                   headers={"Content-Type": ctype, "Accept": "application/json, text/xml, */*"})
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"code": 502, "msg": f"弹幕服务不可达：{type(exc).__name__}"},
                            status_code=502, headers=cors)
    content = up.content
    # FongMi / OK影视的「弹幕接口」：GET ?name=&episode= 返回 [{name,url}]，url 是
    # 该集的弹幕地址（{apiBase}/api/v2/comment/<id>?format=xml）。上游按它自己看到的
    # 请求地址拼（127.0.0.1:<端口>），手机/电视够不到；这里统一改写成经本服务反代的地址。
    if up.status_code == 200 and path.rstrip("/").endswith("fongmi/danmaku"):
        try:
            items = json.loads(content.decode("utf-8", "ignore") or "[]")
        except Exception:  # noqa: BLE001
            items = None
        if isinstance(items, list):
            host = request.headers.get("host") or request.url.netloc
            origin = f"{request.url.scheme}://{host}"
            for it in items:
                if not isinstance(it, dict):
                    continue
                raw = str(it.get("url") or "").strip()
                if not raw:
                    continue
                parts = urllib.parse.urlsplit(raw)
                it["url"] = f"{origin}/v/danmaku{parts.path}" + (
                    f"?{parts.query}" if parts.query else "")
            content = json.dumps(items, ensure_ascii=False).encode("utf-8")
            out = {"Content-Type": "application/json; charset=utf-8"}
            out.update(cors)
            return Response(content=content, status_code=200, headers=out)
    out = {"Content-Type": up.headers.get("content-type", "application/json")}
    out.update(cors)
    return Response(content=content, status_code=up.status_code, headers=out)


_DM_ASS_TTL = 6 * 3600


def _dm_sub_offset() -> float:
    """字幕轨弹幕的整体时间偏移（秒），用于对齐带前贴广告的片源。"""
    try:
        return float(config.get().get("danmaku_sub_offset") or 0)
    except (TypeError, ValueError, AttributeError):
        return 0.0


def _dm_ass_cache_path(title: str, season: int, episode: int, offset: float = 0.0):
    try:
        import hashlib
        import state_paths
        key = hashlib.sha1(f"{title}|{season}|{episode}|{offset:+.0f}".encode("utf-8")).hexdigest()[:20]
        d = Path(state_paths.data_dir("danmaku-ass"))   # data_dir 返回 str，已建好目录
        return d / f"{key}.ass"
    except Exception:  # noqa: BLE001
        return None


def _dm_ass_notice(title: str, offset: float = 0.0,
                   reason: str = "本片弹幕库暂无数据（换一部或稍后重试）") -> Response:
    """没有弹幕数据时返回一条可见提示，而不是空字幕文件。"""
    text = danmaku.ass_for([], offset=offset, title=title).rstrip("\n") + (
        "\nDialogue: 0,0:00:00.00,0:00:08.00,DM,,0,0,0,,"
        "{\\an8\\pos(960,72)\\c&H00FFFFFF&}" + reason + "\n")
    return Response(content=text, media_type="text/x-ass; charset=utf-8",
                    headers={"Content-Disposition": 'inline; filename="danmaku.ass"',
                             "Cache-Control": "no-store",
                             "Access-Control-Allow-Origin": "*"})


_DM_ASS_INFLIGHT: dict = {}
_DM_ASS_TIMEOUT = 9.0          # 单次生成最多等这么久，超时先给提示，后台继续生成
_DM_SLOW: dict = {}
_DM_SLOW_TTL = 120


async def _dm_ass_build(title: str, season: int, episode: int, offset: float,
                        cache) -> Response:
    res = await danmaku.for_title(title, season, episode)
    if not (res.get("items") or []):
        # 组件刚启动/缓存冷时首次抓评论可能超时：等一拍再试一次
        await asyncio.sleep(1.5)
        res = await danmaku.for_title(title, season, episode)
    if not (res.get("items") or []) and (season or episode):
        # 电影的季/集在不同接口里不一致（0/0、0/1、1/1），命中的那个可能没有评论；
        # 统一按「单集影片」再取一次，避免用户选中「弹幕」却是空字幕。
        alt = await danmaku.for_title(title, 0, 0)
        if alt.get("items"):
            res = alt
    elif not (res.get("items") or []):
        # 反向不一致：电影常被弹幕库登记成 S01E01（实测「可能的爱」只有 1/1 命中，
        # 播放器给 0/0），App 首次取字幕就会拿到空轨。对称补探 1/1 与 0/1 一次。
        for _alt_s, _alt_e in ((1, 1), (0, 1)):
            alt = await danmaku.for_title(title, _alt_s, _alt_e)
            if alt.get("items"):
                res = alt
                break
    try:
        _log.info("danmaku ass title=%s s=%s e=%s matched=%s reason=%s count=%s file=%s",
                  title, season, episode, res.get("matched"),
                  res.get("reason") or "", res.get("count"),
                  res.get("episode_id"))
    except Exception:  # noqa: BLE001
        pass
    if not (res.get("items") or []):
        # 弹幕库没有这部片的数据时，给用户一句明确提示（App 的字幕菜单里能直接看到），
        # 而不是一条什么都没有的空字幕让人以为功能坏了。不写正缓存，等数据上线会自动重取。
        if len(_DM_NODATA) > 500:
            _DM_NODATA.clear()
        _DM_NODATA[f"{title}|{season}|{episode}"] = time.time()
        return _dm_ass_notice(title, offset)
    text = danmaku.ass_for(res.get("items") or [], offset=offset,
                           title=f"{title} S{season:02d}E{episode:02d}"
                           if season and episode else title)
    if cache is not None and "Dialogue:" in text:
        try:
            tmp = cache.with_suffix(".tmp")
            tmp.write_text(text, encoding="utf-8")
            tmp.replace(cache)
        except Exception:  # noqa: BLE001
            pass
    return Response(
        content=text, media_type="text/x-ass; charset=utf-8",
        headers={"Content-Disposition": 'inline; filename="danmaku.ass"',
                 "Cache-Control": "no-store",
                 "Access-Control-Allow-Origin": "*"})


async def _dm_ass_response(title: str, season: int, episode: int) -> Response:
    """按片名+季集取弹幕，生成 ASS 字幕轨（滚动用 \\move）。

    同一片名并发生成只跑一次（App 会连开多个字幕请求），并且最多等
    `_DM_ASS_TIMEOUT` 秒：慢源超时先给「载入中」提示，后台继续生成落缓存，
    用户下次进/重开字幕就是完整弹幕，不会把播放页挂住。
    """
    offset = _dm_sub_offset()
    _nd_key = f"{title}|{season}|{episode}"
    _nd_at = float(_DM_NODATA.get(_nd_key) or 0)
    if _nd_at and time.time() - _nd_at < _DM_NODATA_TTL:
        return _dm_ass_notice(title, offset)
    cache = _dm_ass_cache_path(title, season, episode, offset)
    if cache is not None:
        try:
            if cache.stat().st_size > 64 and (time.time() - cache.stat().st_mtime) < _DM_ASS_TTL:
                return Response(content=cache.read_bytes(),
                                media_type="text/x-ass; charset=utf-8",
                                headers={"Content-Disposition": 'inline; filename="danmaku.ass"',
                                         "Cache-Control": "no-store",
                                         "Access-Control-Allow-Origin": "*"})
        except Exception:  # noqa: BLE001
            pass
    # 后台补完的缓存优先：之前超时给过「生成较慢」，但生成其实已完成时
    # 用户重开字幕应立即看到完整弹幕，而不是继续吃 120 秒的提示占位。
    _slow_at = float(_DM_SLOW.get(_nd_key) or 0)
    if _slow_at and time.time() - _slow_at < _DM_SLOW_TTL:
        return _dm_ass_notice(title, offset, reason="生成较慢，已在后台继续，稍后重开字幕即可")
    key = f"{title}|{season}|{episode}|{offset}"
    task = _DM_ASS_INFLIGHT.get(key)
    if task is None or task.done():
        task = asyncio.ensure_future(_dm_ass_build(title, season, episode, offset, cache))
        _DM_ASS_INFLIGHT[key] = task

        def _cleanup(t, _k=key):
            if _DM_ASS_INFLIGHT.get(_k) is t:
                _DM_ASS_INFLIGHT.pop(_k, None)

        task.add_done_callback(_cleanup)
    try:
        return await asyncio.wait_for(asyncio.shield(task), timeout=_DM_ASS_TIMEOUT)
    except asyncio.TimeoutError:
        if len(_DM_SLOW) > 500:
            _DM_SLOW.clear()
        _DM_SLOW[_nd_key] = time.time()
        return _dm_ass_notice(title, offset,
                              reason="生成较慢，已在后台继续，稍后重开字幕即可")
    except Exception:  # noqa: BLE001
        if len(_DM_NODATA) > 500:
            _DM_NODATA.clear()
        _DM_NODATA[_nd_key] = time.time()
        return _dm_ass_notice(title, offset)


@app.get("/v/api/v1/subtitle/dl/{guid}")
async def dm_subtitle_dl(guid: str, request: Request):
    """官方 App 拉外部字幕的入口：danmaku.* 走本地生成，其余按原样透传。"""
    if str(guid).startswith(_DM_SUB_PREFIX):
        parsed = _dm_sub_decode(guid)
        if not parsed:
            return JSONResponse({"code": -1, "msg": "bad danmaku guid", "data": None},
                                status_code=400)
        title, season, episode = parsed
        return await _dm_ass_response(title, season, episode)
    return await forward_upstream(request)


@app.get("/v/danmaku/ass")
async def dm_ass_manual(request: Request):
    """手动挂外挂字幕用：/v/danmaku/ass?title=庆余年&season=1&episode=1"""
    q = request.query_params
    title = str(q.get("title") or q.get("t") or "").strip()
    if not title:
        return JSONResponse({"code": -1, "msg": "缺少 title", "data": None},
                            status_code=400)
    def _i(name: str) -> int:
        try:
            return max(0, int(q.get(name) or 0))
        except (TypeError, ValueError):
            return 0
    return await _dm_ass_response(title, _i("season") or _i("s"), _i("episode") or _i("e"))


@app.get("/v/api/ext/danmaku/status")
async def ext_danmaku_status():
    """弹幕组件状态：是否安装/运行、外部实例地址、安装进度与日志尾巴。"""
    try:
        return {"code": 0, "msg": "", "data": danmaku.status()}
    except Exception as exc:  # noqa: BLE001
        return {"code": 500, "msg": f"{type(exc).__name__}: {exc}", "data": {}}


@app.post("/v/api/ext/danmaku/install")
async def ext_danmaku_install():
    """下载并安装 danmu_api 到 state/danmaku（用户显式触发，FPK 不含这些源码）。"""
    try:
        r = await danmaku.install()
        return {"code": r["code"], "msg": r["msg"], "data": r["data"]}
    except Exception as exc:  # noqa: BLE001
        return {"code": 500, "msg": f"{type(exc).__name__}: {exc}", "data": danmaku.status()}


@app.post("/v/api/ext/danmaku/uninstall")
async def ext_danmaku_uninstall():
    try:
        return {"code": 0, "msg": "", "data": danmaku.uninstall()["data"]}
    except Exception as exc:  # noqa: BLE001
        return {"code": 500, "msg": f"{type(exc).__name__}: {exc}", "data": {}}


@app.post("/v/api/ext/danmaku/start")
async def ext_danmaku_start():
    try:
        r = await asyncio.to_thread(danmaku.start)
        return {"code": r["code"], "msg": r["msg"], "data": r["data"]}
    except Exception as exc:  # noqa: BLE001
        return {"code": 500, "msg": f"{type(exc).__name__}: {exc}", "data": {}}


@app.post("/v/api/ext/danmaku/stop")
async def ext_danmaku_stop():
    try:
        r = await asyncio.to_thread(danmaku.stop)
        return {"code": 0, "msg": "", "data": r["data"]}
    except Exception as exc:  # noqa: BLE001
        return {"code": 500, "msg": f"{type(exc).__name__}: {exc}", "data": {}}


@app.post("/v/api/ext/danmaku/search")
async def ext_danmaku_search(request: Request):
    """按片名+季集匹配弹幕库。body: {"title","season","episode","refresh"}"""
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    title = str(body.get("title") or "").strip()
    if not title:
        return {"code": 400, "msg": "缺少片名", "data": {}}
    season = max(0, min(99, int(body.get("season") or 1)))
    episode = max(0, min(9999, int(body.get("episode") or 1)))
    data = await danmaku.match(title, season, episode, refresh=bool(body.get("refresh")))
    return {"code": 0, "msg": "", "data": data}


@app.post("/v/api/ext/danmaku/comments")
async def ext_danmaku_comments(request: Request):
    """取弹幕。body: {"episode_id"} 或 {"title","season","episode"}；失败返回空列表。"""
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    if body.get("episode_id"):
        data = await danmaku.comments(int(body["episode_id"]))
        return {"code": 0, "msg": "", "data": data}
    title = str(body.get("title") or "").strip()
    if not title:
        return {"code": 400, "msg": "缺少 episode_id 或片名", "data": {"count": 0, "items": []}}
    season = max(0, min(99, int(body.get("season") or 1)))
    episode = max(0, min(9999, int(body.get("episode") or 1)))
    data = await danmaku.for_title(title, season, episode, refresh=bool(body.get("refresh")))
    # 自带播放页按「有没有可用后端」展示弹幕：开关只控制 fnOS 自带播放器的注入，
    # 不该拦住用户主动打开的弹幕页。
    data = dict(data or {}, enabled=bool(danmaku.enabled() or danmaku._external() or danmaku.running()))
    return {"code": 0, "msg": "", "data": data}


@app.get("/v/api/ext/adfilter/head-trim")
async def ext_adfilter_head_trim_get():
    """片头裁剪配置：{源id或源名: 秒} + 可选源清单，供管理页逐源设置。"""
    cfg = config.head_trim_map()
    srcs = []
    try:
        for s in config.all_sources():
            srcs.append({"id": s.get("id", ""), "name": s.get("name", ""),
                         "enabled": bool(s.get("enabled")),
                         "trim": int(cfg.get(s.get("id", "")) or
                                     cfg.get(s.get("name", "")) or 0)})
    except Exception:
        pass
    return {"code": 0, "msg": "",
            "data": {"items": cfg, "sources": srcs,
                     "max": config.HEAD_TRIM_MAX}}

@app.post("/v/api/ext/adfilter/head-trim")
async def ext_adfilter_head_trim_set(request: Request):
    """保存片头裁剪。body: {"items":{"源id或源名":秒}}，秒=0 表示取消该源。"""
    body = await request.json()
    items = body.get("items") if isinstance(body.get("items"), dict) else {}
    clean = config.set_head_trim(items)
    return {"code": 0, "msg": "", "data": {"items": clean}}

@app.get("/v/api/ext/xlib/probe")
async def xlib_probe():
    """小雅 / G-Box 连接测试：登录 AList 并试列根目录，返回命中的影视大类。"""
    try:
        import xlib as _xl
        lib = _xl.library
        if not lib.available():
            return JSONResponse({"code": 503,
                                 "msg": "尚未配置小雅地址或密码",
                                 "data": None})
        client = await lib._client()
        try:
            token = await lib._token()
            items = await lib.list_dir(client, token, "/")
        finally:
            await client.aclose()
        names = {str(it.get("name") or "").strip("/") for it in items
                 if it.get("is_dir")}
        got = [c[3] for c in _xl.CATEGORIES if c[1].strip("/") in names]
        return JSONResponse({"code": 0, "msg": "",
                             "data": {"entries": len(items), "cats": got}})
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"code": 500, "msg": str(exc)[:200],
                             "data": None})

@app.post("/v/api/ext/xlib/reset")
async def xlib_reset():
    """重置小雅网盘线路：把内置 xiaoya 源恢复到资源站，并清空线路缓存。

    用户在小雅 Gbox 里配置好地址/密码后，如果误把资源站的「小雅网盘」
    删掉，小雅线路就不再出现。此接口只恢复 xiaoya 一个内置源（不清空
    其它被删的内置源记录），并丢弃 CDN 直链/绑定缓存，使下次播放重新
    搜索绑定。
    """
    if not features.CATVOD:
        return JSONResponse({"code": 404, "msg": "当前版本不含小雅模块",
                             "data": None}, status_code=404)
    ok, info = config.restore_source("xiaoya")
    if not ok:
        return JSONResponse({"code": 404, "msg": info, "data": None},
                            status_code=404)
    try:
        _XIAOYA_CDN_CACHE.clear()
        with _XIAOYA_MEDIA_LOCK:
            _XIAOYA_MEDIA_MAP.clear()
        _XIAOYA_MAN_EPS.clear()
        for _og, _fut in list(_XIAOYA_MAN_FUT.items()):
            if not _fut.done():
                _fut.cancel()
        _XIAOYA_MAN_FUT.clear()
        for _og, _task in list(_XIAOYA_MAN_TASK.items()):
            if not _task.done():
                _task.cancel()
        _XIAOYA_MAN_TASK.clear()
        _XIAOYA_MAN_WAITERS.clear()
        _xiaoya_flush_media_map()
    except Exception:  # noqa: BLE001
        pass
    _search_cache.clear()
    _AGG_CACHE.clear()
    _schedule_routes_refresh()
    available = _xiaoya_available()
    summary = ("已恢复小雅网盘线路" if available
               else "已恢复小雅网盘源，但尚未配置地址/密码，请填写后保存再测试")
    return {"code": 0, "msg": "", "data": {"available": available,
                                           "summary": summary}}

@app.post("/v/api/ext/drpy/probe-one")
async def drpy_probe_one(request: Request):
    """单个 JS 源即时探活，返回该源的失败原因（本地导入后立刻可见）。"""
    try:
        body = await request.json()
    except Exception:
        body = {}
    key = str(body.get("key") or "").strip()[:64]
    if not key:
        return JSONResponse({"code": 400, "msg": "缺少源标识", "data": None})
    kw = str(body.get("keyword") or "庆余年")[:20]
    try:
        row = await asyncio.to_thread(_drpy.probe_one, key, kw)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"code": 500, "msg": str(exc)[:300], "data": None})
    return JSONResponse({"code": 0, "msg": "", "data": row})

@app.get("/v/api/ext/indielib/list")
async def indielib_list():
    """JS 源 + Python 站源列表，以及已建立的独立库。"""
    try:
        sites = await asyncio.to_thread(_drpy.remote_status)
    except Exception:
        sites = []
    for _s in sites:
        _s["kind"] = "drpy"
    try:
        pys = await asyncio.to_thread(_indie_py_sources)
    except Exception:
        pys = []
    return JSONResponse({"code": 0, "msg": "", "data": {
        "sources": pys + sites, "libs": _indie_libs()}})

@app.post("/v/api/ext/indielib/classes")
async def indielib_classes(request: Request):
    """读取某个 JS / Py 源的分类表（用户勾选用）。"""
    try:
        body = await request.json()
    except Exception:
        body = {}
    key = str(body.get("key") or "").strip()[:64]
    kind = str(body.get("kind") or "drpy").strip().lower()
    if not key:
        return JSONResponse({"code": 400, "msg": "请选择源", "data": None})
    try:
        if kind == "py":
            classes = await asyncio.to_thread(_indie_py_classes, key)
        else:
            classes = await asyncio.to_thread(_drpy.source_classes, key)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"code": 500, "msg": str(exc)[:300], "data": None})
    if not classes:
        return JSONResponse({"code": 404, "msg": "该源未返回分类，可能规则失效",
                             "data": {"classes": []}})
    return JSONResponse({"code": 0, "msg": "", "data": {"classes": classes}})

@app.post("/v/api/ext/indielib/save")
async def indielib_save(request: Request):
    """为勾选的分类各建一张媒体库。body: {key, kind, name, items:[{type_id,name}]}"""
    try:
        body = await request.json()
    except Exception:
        body = {}
    key = str(body.get("key") or "").strip()[:64]
    kind = str(body.get("kind") or "drpy").strip().lower()
    is_py = kind == "py"
    src_name = str(body.get("name") or "").strip()[:40]
    ext = ""
    if key and not src_name:
        try:
            for _s in (_indie_py_sources() if is_py else _drpy.remote_status()) or []:
                if str(_s.get("key") or "") == key:
                    src_name = str(_s.get("name") or "")[:40]
                    break
        except Exception:
            pass
    if is_py and key:
        try:
            for _s in _indie_py_sources():
                if str(_s.get("key") or "") == key:
                    ext = str(_s.get("ext") or "")
                    break
        except Exception:
            pass
    items = body.get("items") or []
    if not key:
        return JSONResponse({"code": 400, "msg": "请选择源", "data": None})
    if not isinstance(items, list) or not items:
        return JSONResponse({"code": 400, "msg": "请至少选择一个分类", "data": None})
    api = ("py://" + key) if is_py else ("drpy://sub/" + key + ".js")
    created, failed = [], []
    for it in items[:40]:
        if not isinstance(it, dict):
            continue
        tid = str(it.get("type_id") or "").strip()
        cname = str(it.get("name") or tid).strip()[:30]
        if not tid:
            continue
        # 分类名已带源名（如“独播库·电影”）时不再重复拼接，避免
        # “独播库·独播库·电影”这种库名。
        if src_name and not cname.startswith(src_name):
            lib_name = src_name + "·" + cname
        else:
            lib_name = cname
        ok, sid = config.upsert_indie_source(key, tid, lib_name[:40], api,
                                            kind=kind, ext=ext)
        (created.append(sid) if ok else failed.append(tid))
    # 建库后后台立即建路由并预热首屏，避免用户进库看到空白等一分钟自愈
    async def _warm_new(sids: list[str]) -> None:
        for sid in sids:
            try:
                await catalog.refresh_scope_routes(sid)
                await catalog.warm_standalone(sid)
                _SCOPE_HEAL_TS.pop(sid, None)
            except Exception:
                pass
        try:
            await catalog.refresh_routes(config.enabled_sources())
        except Exception:
            pass
    try:
        asyncio.create_task(_warm_new(created))
    except Exception:
        pass
    return JSONResponse({"code": 0, "msg": "已创建 %d 个媒体库" % len(created),
                         "data": {"created": created, "failed": failed,
                                  "libs": _indie_libs()}})

@app.post("/v/api/ext/indielib/update")
async def indielib_update(request: Request):
    """修改独立库的库名与线路名。body: {id, name?, line_name?}

    - name：媒体库标题（影视端库名），同时作为线路名默认值；
    - line_name：播放器线路菜单里显示的线路名（不填/清空则回退库名）。"""
    try:
        body = await request.json()
    except Exception:
        body = {}
    sid = str(body.get("id") or "").strip()[:80]
    src = next((s for s in config.all_sources()
                if s["id"] == sid and s.get("indie_lib")), None)
    if not src:
        return JSONResponse({"code": 400, "msg": "独立库不存在", "data": None})
    old_name = str(src.get("name") or "")
    changed_name = False
    if "name" in (body or {}):
        nm = str(body.get("name") or "").strip()[:40]
        if not nm:
            return JSONResponse({"code": 400, "msg": "库名不能为空", "data": None})
        if nm != old_name:
            ok, msg = config.update_source(sid, name=nm)
            if not ok:
                return JSONResponse({"code": 400, "msg": msg, "data": None})
            changed_name = True
    if "line_name" in (body or {}):
        config.set_line_name(sid, str(body.get("line_name") or "").strip()[:40])
    if changed_name:
        # 库标题参与媒体库 mdb_name 与路由注入，改名后重建单源路由并刷新
        # 全局路由表，影视端下一次进入该库即看到新名字。
        async def _refresh() -> None:
            try:
                await catalog.refresh_scope_routes(sid)
            except Exception:
                pass
            try:
                await catalog.refresh_routes(config.enabled_sources())
            except Exception:
                pass
        try:
            asyncio.create_task(_refresh())
        except Exception:
            pass
    return JSONResponse({"code": 0, "msg": "已保存",
                         "data": {"libs": _indie_libs()}})

@app.post("/v/api/ext/indielib/delete")
async def indielib_delete(request: Request):
    try:
        body = await request.json()
    except Exception:
        body = {}
    sid = str(body.get("id") or "").strip()[:80]
    ok, msg = config.remove_indie_source(sid)
    if ok:
        try:
            asyncio.create_task(catalog.refresh_routes(config.enabled_sources()))
        except Exception:
            pass
    return JSONResponse({"code": 0 if ok else 400, "msg": msg,
                         "data": {"libs": _indie_libs()}})

@app.get("/v/api/ext/agglib/list")
async def agglib_list():
    return JSONResponse({"code": 0, "msg": "", "data": _agg_libs_payload()})

@app.post("/v/api/ext/agglib/save")
async def agglib_save(request: Request):
    """新建/修改聚合库：body {id?, name, members[]}。

    成员必须是已启用的独立库；至少两张。保存后清掉该成员集合的归并缓存，
    影视端下次进入聚合库即按新成员重新归并（成员各自的库不受任何影响）。
    """
    try:
        body = await request.json()
    except Exception:
        body = {}
    aid = str(body.get("id") or "").strip()[:40]
    name = str(body.get("name") or "").strip()
    members = body.get("members")
    if not isinstance(members, list):
        members = []
    old = config.agg_lib(aid) if aid else None
    ok, msg = config.upsert_agg_lib(name, members, aid)
    if not ok:
        return JSONResponse({"code": 400, "msg": msg, "data": None})
    new_id = msg if msg and msg != "ok" else aid
    # 成员集合变了：旧集合与新集合的归并流都要作废，避免翻页接错旧序列。
    for _mem in ((old or {}).get("members") or [], members):
        try:
            catalog.agg_reset([str(x) for x in (_mem or [])])
        except Exception:  # noqa: BLE001
            pass
    return JSONResponse({"code": 0, "msg": "已保存",
                         "data": dict(_agg_libs_payload(), id=new_id)})

@app.post("/v/api/ext/agglib/delete")
async def agglib_delete(request: Request):
    try:
        body = await request.json()
    except Exception:
        body = {}
    aid = str(body.get("id") or "").strip()[:40]
    old = config.agg_lib(aid)
    ok, msg = config.remove_agg_lib(aid)
    if ok and old:
        try:
            catalog.agg_reset(list(old.get("members") or []))
        except Exception:  # noqa: BLE001
            pass
    return JSONResponse({"code": 0 if ok else 400, "msg": msg,
                         "data": _agg_libs_payload()})

@app.get("/v/api/ext/pysource/list")
async def pysource_list():
    return JSONResponse({"code": 0, "msg": "", "data": {
        "available": _pyspider.available(),
        "python": _pyspider._python(),
        "scripts": await asyncio.to_thread(_pyspider.list_scripts),
        "sources": [{"id": s.get("id"), "name": s.get("name"),
                     "key": str(s.get("api") or "")[len("py://"):],
                     "enabled": bool(s.get("enabled"))}
                    for s in config.all_sources()
                    if s.get("pyspider") and not s.get("indie_lib")]}})

@app.post("/v/api/ext/pysource/import")
async def pysource_import(request: Request):
    """导入 Python 站源：body {text|url, name, enable}。内容哈希去重。"""
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"code": 400, "msg": "请求需为 JSON"}, status_code=400)
    text = body.get("text")
    url = str(body.get("url") or "").strip()
    name = str(body.get("name") or "").strip()[:60]
    if not isinstance(text, str) or not text.strip():
        if not url.startswith(("http://", "https://")):
            return JSONResponse({"code": 400, "msg": "需要脚本内容或 http(s) 脚本地址"},
                                status_code=400)
        try:
            import httpx as _hx
            async with _hx.AsyncClient(timeout=20, follow_redirects=True) as cli:
                r = await cli.get(url, headers={"User-Agent": "Mozilla/5.0"})
                if r.status_code != 200:
                    raise RuntimeError("HTTP %s" % r.status_code)
                text = r.text
        except Exception as exc:  # noqa: BLE001
            return JSONResponse({"code": 502, "msg": "下载脚本失败：%s" % str(exc)[:120]},
                                status_code=502)
    try:
        rec = await asyncio.to_thread(_pyspider.import_text, text, name, url or "local")
    except ValueError as exc:
        return JSONResponse({"code": 400, "msg": str(exc)}, status_code=400)
    except Exception:  # noqa: BLE001
        _log.info("Python 源导入失败", exc_info=True)
        return JSONResponse({"code": 500, "msg": "Python 源导入失败"}, status_code=500)
    sid = ""
    if body.get("enable", True):
        ok, msg = config.add_pysource(rec.get("name") or name, rec["key"], True,
                                      bool(body.get("standalone")))
        if ok:
            sid = msg
            config.load()
            _search_cache.clear(); _AGG_CACHE.clear()
            _auto_wire_after_import([sid])
    return JSONResponse({"code": 0, "msg": "", "data": {"script": rec, "id": sid}})

@app.post("/v/api/ext/pysource/add")
async def pysource_add(request: Request):
    """把已有脚本登记为源：body {key, name, enable, standalone}。"""
    try:
        body = await request.json()
    except Exception:
        body = {}
    key = str(body.get("key") or "").strip()
    if not _pyspider.script_path(key) or not os.path.isfile(_pyspider.script_path(key)):
        return JSONResponse({"code": 404, "msg": "脚本不存在", "data": None},
                            status_code=404)
    ok, msg = config.add_pysource(str(body.get("name") or ""), key,
                                  bool(body.get("enable", True)),
                                  bool(body.get("standalone")))
    if ok:
        config.load()
        _search_cache.clear(); _AGG_CACHE.clear()
        _auto_wire_after_import([msg])
    return JSONResponse({"code": 0 if ok else 400, "msg": msg,
                         "data": {"id": msg if ok else ""}})

@app.post("/v/api/ext/pysource/delete")
async def pysource_delete(request: Request):
    """删除源记录；body {id, script:true} 时连脚本文件一起删。"""
    try:
        body = await request.json()
    except Exception:
        body = {}
    sid = str(body.get("id") or "").strip()[:80]
    src = next((s for s in config.all_sources()
                if s.get("id") == sid and s.get("pyspider")), None)
    key = str(src.get("api") or "")[len("py://"):] if src else ""
    if not key:
        key = str(body.get("key") or "").strip()[:80]
    want_script = bool(body.get("script"))
    ok = config.remove_pysource(sid) if sid else False
    if ok:
        config.load()
        _search_cache.clear(); _AGG_CACHE.clear()
    if want_script and key:
        ok = bool(await asyncio.to_thread(_pyspider.delete_script, key)) or ok
    return JSONResponse({"code": 0 if ok else 404,
                         "msg": "" if ok else "源与脚本均不存在"})

@app.post("/v/api/ext/pysource/probe")
async def pysource_probe(request: Request):
    """探活：跑 home 取分类，再试一次搜索。body {key|id, keyword}。"""
    try:
        body = await request.json()
    except Exception:
        body = {}
    key = str(body.get("key") or "").strip()
    sid = str(body.get("id") or "").strip()
    if not key and sid:
        src = next((s for s in config.all_sources()
                    if s.get("id") == sid and s.get("pyspider")), None)
        key = str(src.get("api") or "")[len("py://"):] if src else ""
    spath = _pyspider.script_path(key)
    if not spath or not os.path.isfile(spath):
        return JSONResponse({"code": 404, "msg": "脚本不存在", "data": None},
                            status_code=404)
    try:
        res = await asyncio.to_thread(_pyspider.probe, spath,
                                      str(body.get("keyword") or ""))
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"code": 500, "msg": str(exc)[:200], "data": None})
    return JSONResponse({"code": 0, "msg": "", "data": res})



# ---------- 转码取源辅助（与生产 1.4.6 对齐，勿删） ----------
def _dur_text(sec) -> str:
    """把秒数格式化成“还需 X 秒 / X 分钟”的口径。"""
    try:
        s = int(sec)
    except Exception:
        return "计算中"
    if s < 0:
        return "计算中"
    if s < 90:
        return "%d 秒" % s
    return "%d 分钟" % max(1, int(round(s / 60.0)))

async def _ffmpeg_src(url: str) -> str:
    """本服务根相对地址转成 ffmpeg 可访问的回环地址；外站地址原样返回。"""
    if not isinstance(url, str) or not url.startswith("/"):
        return url
    return (await _self_tcp_base()).rstrip("/") + url

async def _self_tcp_base() -> str:
    """返回 ffmpeg 可达的本服务 TCP 基址（UDS 部署时惰性启动回环桥）。"""
    if not _SELF_UDS:
        return SELF_BASE.rstrip("/")
    base = str(_SELF_BRIDGE.get("base") or "")
    if base:
        return base
    if not os.path.exists(SELF_SOCK):
        return SELF_BASE.rstrip("/")
    srv = await asyncio.start_server(_self_bridge_conn, "127.0.0.1", 0,
                                     backlog=64)
    port = int(srv.sockets[0].getsockname()[1])
    _SELF_BRIDGE["srv"] = srv
    base = f"http://127.0.0.1:{port}"
    _SELF_BRIDGE["base"] = base
    _log.info("自调用回环桥已启动 %s -> %s", base, SELF_SOCK)
    return base

async def _self_bridge_conn(reader: asyncio.StreamReader,
                            writer: asyncio.StreamWriter) -> None:
    try:
        ur, uw = await asyncio.open_unix_connection(SELF_SOCK)
    except Exception:  # noqa: BLE001
        try:
            writer.close()
        except Exception:  # noqa: BLE001
            pass
        return
    await asyncio.gather(_self_bridge_pipe(reader, uw),
                         _self_bridge_pipe(ur, writer))

def _xiaoya_target_path(target: dict) -> str:
    """小雅线路目标 -> 服务端取流用的 AList 路径；非小雅返回空串。

    小雅必须由服务端请求 /d 并转发字节，任何 302 到 CDN 的做法都会让客户端
    因出口 IP/签名不匹配而 403。"""
    if not target:
        return ""
    line = str(target.get("line") or "")
    pf = str(target.get("play_from") or "")
    if not (_is_xiaoya_line_name(line) or pf.split(":", 1)[0] == "xiaoya"
            or target.get("_xiaoya_manual")):
        return ""
    return _xiaoya_url_path(str(target.get("url") or ""))

def _xiaoya_url_path(url: str) -> str:
    """把 xiaoya-native:/b64: 或小雅 /d/<path>?sign= 还原为 AList 原始路径。"""
    raw = str(url or "")
    if not raw:
        return ""
    try:
        import catvod as _cv
    except Exception:  # noqa: BLE001
        return ""
    if raw.startswith(_cv.NATIVE_PREFIX):
        try:
            return _cv.native_path(raw)
        except Exception:  # noqa: BLE001
            return ""
    try:
        sp = urllib.parse.urlsplit(raw)
    except Exception:  # noqa: BLE001
        return ""
    path = urllib.parse.unquote(sp.path or "")
    if not path.startswith("/d/"):
        return ""
    srv = ""
    try:
        srv = str(_cv.XIAOYA.get("server") or "")
    except Exception:  # noqa: BLE001
        srv = ""
    if srv:
        try:
            srv_host = (urllib.parse.urlsplit(srv).hostname or "").lower()
        except Exception:  # noqa: BLE001
            srv_host = ""
        if srv_host and (sp.hostname or "").lower() != srv_host:
            return ""
    return path[2:]

def _auto_wire_after_import(sids) -> None:
    """导入源后自动接线，目标：导入即用，不需要再手工“修复/重进”。

    顺序很关键：先按库重建单源路由并预热首屏（refresh_routes 会替换路由表），
    再刷新一次全量路由，确保源在聚合/搜索里也立刻可见。
    """
    ids = [str(s) for s in (sids or []) if s]
    if not ids:
        return

    async def _run() -> None:
        for sid in ids:
            try:
                src = next((s for s in config.all_sources() if s.get("id") == sid), None)
                if not src or not src.get("enabled") or not src.get("standalone"):
                    continue
                if await catalog.refresh_scope_routes(sid):
                    try:
                        await catalog.warm_standalone(sid)
                    except Exception:
                        pass
                _SCOPE_HEAL_TS.pop(sid, None)
            except Exception:
                _log.info("auto wire source failed sid=%s", sid, exc_info=True)
        try:
            await catalog.refresh_routes(config.enabled_sources())
        except Exception:
            _log.info("auto wire routes refresh failed", exc_info=True)

    try:
        asyncio.create_task(_run())
    except Exception:
        pass


def _bind_ready_snapshot() -> dict:
    """「绑定就绪」快照：各类内容的最近就绪时间 + 现在能不能播。

    就绪＝该内容源已完成抓取/线路绑定，客户端点开即出可播卡；缓存有效期内的
    旧数据照常可播，过期只触发后台刷新、不会中断播放。
    """
    now = time.time()
    cfg = config.get()
    ttl = max(1800, int(cfg.get("hot_refresh_interval", 6 * 3600)))
    ch = chart_cache.status()
    ht = hot_cache.status()
    ca = catalog.status()
    cats = ca.get("categories") or {}
    cat_ok = sum(1 for v in cats.values() if (v or {}).get("routes"))
    cat_total = len(cats)

    preds = linepredict.snapshot(limit=200)
    # 「线路绑定池」实际由三份记忆构成：海报/按需预测(linepredict)、起播竞速(_LINE_FAST)、
    # 用户实际选线(_PLAY_LINE_PICK)。只统计 linepredict 时，按需模式下它几乎恒为 0，
    # 概览便永久显示「待预热」——这是统计口径问题，不是功能异常。
    pred_n = linepredict.count()
    race_n = len(_LINE_FAST)
    pick_n = len(_PLAY_LINE_PICK)
    bind_n = pred_n + race_n + pick_n
    _ages = [float(p.get("age") or 0) for p in preds]
    try:
        if _LINE_FAST:
            _ages.append(max(0.0, now - max(float(ts) for ts, _ln in _LINE_FAST.values())))
        if _PLAY_LINE_PICK:
            _ages.append(max(0.0, now - max(float(ts) for ts, _ln in _PLAY_LINE_PICK.values())))
    except Exception:
        pass
    bind_at = int(now - min(_ages)) if _ages else 0

    def _row(key, label, ready_at, refreshing, detail, ok,
             enabled=True, life=0, lazy=False, cold=False):
        ready_at = int(ready_at or 0)
        if not enabled:
            state = "off"
        elif refreshing and (ok or not ready_at):
            state = "refreshing"
        elif ready_at and ok:
            state = "ready"
        elif lazy:
            state = "lazy"
        elif cold:
            # 冷启动/内存为空：不影响播放，只是还没有可复用的最快线记忆。
            state = "cold"
        else:
            state = "empty"
        return {"key": key, "label": label, "ready_at": ready_at,
                "age": (int(max(0, now - ready_at)) if ready_at else -1),
                "state": state, "refreshing": bool(refreshing),
                "detail": detail, "ttl": int(life or 0),
                "next_refresh_at": (ready_at + int(life)) if (ready_at and life) else 0}

    hot_detail = "%s 条 · 源 %s/%s" % (
        ht.get("count", 0), ht.get("provider_ok", 0), ht.get("total_sources", 0))
    if not ht.get("count") and ht.get("refreshing"):
        hot_detail += " · 首次抓取中"
    elif not ht.get("count") and ht.get("last_error"):
        hot_detail += " · " + str(ht.get("last_error"))[:40]

    ch_counts = [int(v or 0) for v in (ch.get("counts") or {}).values()]
    cat_ref = ca.get("refresh") or {}
    cat_enabled = bool(cfg.get("catalog_library_enabled", True))
    cat_building = bool(cat_enabled and cat_ref.get("refreshing"))
    if cat_enabled and cat_building:
        cat_detail = "建库中 %d%% · %s %d/%d · 已用 %d 秒 · 预计还需 %s" % (
            int(cat_ref.get("pct") or 0), cat_ref.get("phase_label") or "建库",
            int(cat_ref.get("done") or 0), int(cat_ref.get("total") or 0),
            int(cat_ref.get("elapsed") or 0), _dur_text(cat_ref.get("eta")))
    elif cat_enabled and cat_ref.get("error"):
        cat_detail = "上次建库未完成：%s · 可点「刷新数据」重建" % (
            str(cat_ref.get("error"))[:40])
    else:
        cat_detail = "分类就绪 %d/%d · 未访问的分类进入时自动建路由" % (
            cat_ok, cat_total)
        if cat_ref.get("last_duration"):
            cat_detail += " · 上次建库耗时 %d 秒" % int(cat_ref["last_duration"])
    items = [
        # 绑定池只是“最快线记忆”，为空时播放会现竞速，绝不代表不能播。
        _row("bind", "线路绑定池", bind_at, False,
             ("已绑定 %d 部影片的最快线 · 预测 %d / 竞速 %d / 选线 %d"
              % (bind_n, pred_n, race_n, pick_n))
             if bind_n else "暂无记忆",
             bind_n > 0, True, int(linepredict._TTL), lazy=not bind_n),
        _row("charts", "热门榜单（四库）", ch.get("updated_at"),
             ch.get("refreshing"),
             "影/剧/漫/综 %s 条 · 源 %s/%s"
             % ("/".join(str(v) for v in ch_counts) or "0",
                ch.get("provider_ok", 0), ch.get("provider_total", 0)),
             sum(ch_counts) > 0, bool(cfg.get("hot_library_enabled", True)), ttl),
        _row("hot", "热门资源", ht.get("updated_at"), ht.get("refreshing"),
             hot_detail,
             bool(ht.get("count")), bool(ht.get("enabled", True)), ttl),
        _row("catalog", "聚合目录", ca.get("updated_at"), cat_building,
             cat_detail, cat_ok > 0, cat_enabled, 0,
             lazy=True),
    ]

    core = [i for i in items
            if i["key"] != "bind" and i["state"] not in ("off", "lazy")]
    live_n = sum(1 for i in core if i["state"] in ("ready", "refreshing"))
    if not core:
        verdict, text = "ready", "内容源均已关闭，播放时走实时搜索解析"
    elif live_n == len(core):
        verdict, text = "ready", "现在可以播放：内容源均已就绪"
    elif live_n:
        verdict, text = "partial", "部分内容可能暂时无法播放"
    else:
        verdict, text = "down", "现在暂时不可播放：内容源尚未就绪"
    catalog_build = {
        "enabled": cat_enabled,
        "refreshing": cat_building,
        "phase": cat_ref.get("phase") or "",
        "phase_label": cat_ref.get("phase_label") or "",
        "pct": int(cat_ref.get("pct") or 0),
        "done": int(cat_ref.get("done") or 0),
        "total": int(cat_ref.get("total") or 0),
        "elapsed": int(cat_ref.get("elapsed") or 0),
        "eta": int(cat_ref.get("eta") if cat_ref.get("eta") is not None else -1),
        "last_finished_at": int(cat_ref.get("last_finished_at") or 0),
        "last_duration": int(cat_ref.get("last_duration") or 0),
        "ok_cats": int(cat_ok), "cat_total": int(cat_total),
        "error": str(cat_ref.get("error") or ""),
        "updated_at": int(ca.get("updated_at") or 0),
    }
    return {"now": int(now), "verdict": verdict, "text": text,
            "ready": verdict == "ready", "refresh_ttl": ttl,
            "items": items, "catalog_build": catalog_build}


_XIAOYA_CDN_CACHE: dict = {}


async def _self_bridge_pipe(reader: asyncio.StreamReader,
                            writer: asyncio.StreamWriter) -> None:
    try:
        while True:
            chunk = await reader.read(65536)
            if not chunk:
                break
            writer.write(chunk)
            await writer.drain()
    except Exception:  # noqa: BLE001
        pass
    finally:
        try:
            writer.close()
        except Exception:  # noqa: BLE001
            pass


# ===== 1.4.116 功能的嵌套 helper（去缩进上提） =====

def _indie_py_sources() -> list[dict]:
    """可建库的 Python 站源（排除已建出的独立库记录本身）。"""
    out = []
    for s in config.all_sources():
        if not s.get("pyspider") or s.get("indie_lib"):
            continue
        api = str(s.get("api") or "")
        if not api.startswith("py://"):
            continue
        key = api[len("py://"):]
        sp = _pyspider.script_path(key)
        out.append({"key": key, "id": s.get("id"), "kind": "py",
                    "name": s.get("name") or key,
                    "enabled": bool(s.get("enabled")),
                    "script_ready": os.path.exists(sp) and os.path.getsize(sp) > 0,
                    "ext": str(s.get("ext") or ""), "source": "file"})
    return out

def _indie_libs() -> list[dict]:
    out = []
    for s in config.all_sources():
        if not s.get("indie_lib"):
            continue
        _ln = ((config.get().get("line_names") or {}).get(s["id"]) or "")
        out.append({"id": s["id"], "name": s.get("name") or s["id"],
                    "line_name": _ln,
                    "source_key": s.get("indie_key") or "",
                    "kind": "py" if s.get("pyspider") else "drpy",
                    "type_id": s.get("indie_type_id") or "",
                    "enabled": bool(s.get("enabled")),
                    "guid": standalone_lib_guid(s["id"])})
    return out

def _agg_libs_payload() -> dict:
    names = {s["id"]: standalone_lib_name(s) for s in config.all_sources()}
    libs = []
    for lib in config.agg_libs():
        mem = [m for m in (lib.get("members") or [])]
        libs.append({
            "id": lib["id"], "name": lib.get("name") or lib["id"],
            "members": mem,
            "member_names": [names.get(m, m) for m in mem],
            "guid": agg_lib_guid(lib["id"]),
        })
    return {"libs": libs, "members": _agg_member_options()}

def _indie_py_classes(key: str) -> list[dict]:
    """Python 站源分类表：与建库路由同一口径（drpy.home → classes_from_home）。"""
    sp = _pyspider.script_path(key)
    if not (os.path.exists(sp) and os.path.getsize(sp) > 0):
        return []
    ext = ""
    for s in config.all_sources():
        if (s.get("pyspider") and not s.get("indie_lib")
                and str(s.get("api") or "") == "py://" + key):
            ext = str(s.get("ext") or "")
            break
    home_resp = _drpy.home({"pyscript": sp, "ext": ext}) or {}
    return [{"type_id": c["type_id"], "name": c["type_name"],
             "filters": c.get("filters") or []}
            for c in _drpy.classes_from_home(home_resp)]


def agg_lib_guid(aid: str) -> str:
    return hashlib.md5((_AGG_PREFIX + str(aid or "")).encode()).hexdigest()


_AGG_PREFIX = "fnmedia-agglib:"


def _agg_member_options() -> list[dict]:
    """可作为聚合成员的库：所有已启用的独立库（含 JS/Py 分类库与 CMS 资源库）。"""
    return [{"id": s["id"], "name": standalone_lib_name(s),
             "guid": standalone_lib_guid(s["id"]),
             "kind": "py" if s.get("pyspider") else
                     ("cms" if not s.get("indie_lib") else "drpy"),
             "enabled": bool(s.get("enabled"))}
            for s in standalone_sources_active()]


@app.get("/v/api/v1/sys/img/v/api/ext/poster/title")
async def ext_title_poster_sysimg(t: str = "", y: str = ""):
    """客户端会把相对海报路径拼到 /v/api/v1/sys/img/ 前缀再请求。"""
    return await ext_title_poster(t, y)


@app.get("/v/api/v1/sys/img/v/api/v1/sys/img/online/{tok_path:path}")
async def online_poster_sysimg_double(tok_path: str, request: Request):
    """同样的二次拼接：安卓/iOS 原生客户端把海报路径再套一层 /v/api/v1/sys/img/。

    1.4.20 把海报改成 /v/api/v1/sys/img/online/<tok>.jpg（Web 需要 /v 前缀才躲过
    前置 nginx），原生客户端拼接后变成 …/sys/img/v/api/v1/sys/img/online/<tok>.jpg，
    未命中路由 → 首页封面全空。这里补一条等价别名，语义与原路由一致。
    """
    return await _serve_online_poster(tok_path, request)


# 通配兜底路由 `/ {full_path:path}` 必须排在所有显式路由之后：FastAPI 按注册
# 顺序匹配，兜底若先注册会吞掉其后追加的路由（115/光鸭/Python 源/独立库等）。
_tail_route = next((r for r in app.router.routes
                    if getattr(r, "path", "") == "/{full_path:path}"), None)
if _tail_route is not None:
    try:
        app.router.routes.remove(_tail_route)
        app.router.routes.append(_tail_route)
    except ValueError:
        pass
