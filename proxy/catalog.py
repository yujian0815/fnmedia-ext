#!/usr/bin/env python3
"""海量分类片库（方案 C）：直接按资源站苹果 CMS 分类深翻。

与豆瓣“热榜”（charts.py，精选 ~160 部、点击才搜源）不同，这里面向“无限浏览”：
- 启动/定时拉取各资源站的分类表 ac=list，把所有子分类按名称归并为
  movie / tv / anime / variety 四个标准大类；
- 每个大类选一个“规范源”（可深翻、页数多、稳定），浏览时按页直连
  ac=detail&t=<子类id>&pg=N，每页 20 条且自带播放地址，点开即可播，无需再搜索；
- 页级短 TTL 内存缓存 + 单 flight；规范源某页失败自动回退到备选源；
- 条目 guid 绑定 (源, vod_id)，brief 入库后复用既有详情/选集/播放/续播链。
"""
from __future__ import annotations

import asyncio


# 审核修复（L24）：后台任务强引用保活。裸 create_task 的任务只被事件循环弱引用，
# GC 可在途中回收 → 单飞 producer 被取消时 fut 永不完成、请求挂死；长驻 loop
# 被回收则预热/海报静默停摆。统一走强引用集合 + 完成回调（异常落日志，不再静默）。
_BG_TASKS: set = set()


def sweep_stale_tmp(max_age: float = 600.0) -> dict:
    """清扫 state 目录下写盘中断留下的 *.tmp 快照孤儿。

    重启/发布时 shutdown flush 可能正在写 80MB+ 的 dense/fine_meta 快照，
    被 SIGTERM 打断后 mkstemp 文件不会走到 unlink，逐次累积（实测 30 个
    211MB）。只删修改时间超过 max_age 秒的 *.tmp：正在写盘的临时文件
    mtime 是新的，不会被误删。返回 {removed, bytes, skipped}。
    """
    import glob as _glob
    import time as _time
    d = os.environ.get("FNM_STATE_DIR") or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "state")
    out = {"removed": 0, "bytes": 0, "skipped": 0}
    try:
        names = _glob.glob(os.path.join(d, "*.tmp"))
    except Exception:  # noqa: BLE001
        return out
    now = _time.time()
    for path in names:
        try:
            st = os.stat(path)
            if not os.path.isfile(path) or now - st.st_mtime < max_age:
                out["skipped"] += 1
                continue
            os.unlink(path)
            out["removed"] += 1
            out["bytes"] += int(st.st_size)
        except OSError:
            out["skipped"] += 1
    return out


def _bg_done(t) -> None:
    _BG_TASKS.discard(t)
    if not t.cancelled():
        exc = t.exception()
        if exc is not None:
            import logging
            logging.getLogger("fnmedia").warning("bg task failed: %r", exc)


def _bg_task(coro):
    t = asyncio.get_running_loop().create_task(coro)
    _BG_TASKS.add(t)
    t.add_done_callback(_bg_done)
    return t
import json
import logging
import os
import re
import threading
import time
import weakref
from pathlib import Path
from typing import Any
from collections import OrderedDict

import httpx

import cmscompat
import netutil
import providers
from store import make_guid

_log = logging.getLogger(__name__)

PAGE_SIZE = 20
# 每个大类最多可浏览的页数（页数×20=条数）。250 页 ≈ 5000 部。
MAX_PAGES = 250
CLASS_REFRESH = 6 * 3600
PAGE_TTL = 10 * 60
# 空页（多为慢源抖动超时）只短缓存，避免该页被长时间冻结
EMPTY_TTL = 15
# standalone 独立库窗口结果的短缓存：挡住客户端重复打开媒体库的重复深翻
# 端点实测（1.4.31）：翻页成本与“是否重抓源页”直接相关，5 分钟 TTL 在用户
# 来回切换媒体库/分类时几乎必然过期，每次都要重新深翻。提到 15 分钟，仍远
# 小于源站更新粒度，不会让“最近更新”变旧。
STANDALONE_WINDOW_TTL = 900
# 独立库首屏（offset=0）长缓存：首屏就是媒体库/海报墙的入口，必须秒开。
# 6 小时内直接回上次结果，新资源由 _standalone_probe_update 发现新 guid 后
# 主动清首屏缓存，因此不存在“缓存太旧看不到更新”的问题。
STANDALONE_FIRST_TTL = 6 * 3600
# _STANDALONE_HEAL_V1
# 独立库首屏窗口总预算：慢源（drpy 每页补详情）冷抓常超 8s，超时后用
# 已完成的分类部分返回，避免客户端 10s 超时后看到空库。
STANDALONE_WINDOW_TIMEOUT = 28.0
# 独立库预取：记录用户已请求到的最深偏移 + 在途预取目标，
# 用户翻到第 N 页时后台把 N+1、N+2 页也抓进缓存，滚动就不用再等冷抓。
_STANDALONE_USER_MAX: dict[str, int] = {}
_STANDALONE_PREF: set[tuple] = set()
# 独立库流更新探测：只重抓各类第 1 页，出现新 guid 才把新条目插到流头部。
# 这样页面永远先回上次结果（秒开），源站没更新就不动缓存。
_STANDALONE_PROBE: set[str] = set()
_STANDALONE_PROBE_GAP = 30 * 60
# 流状态跨重启保留 7 天：JS/PY 源建库成本高（深翻几十页），不能因为
# 6 小时过期就整库重抓。真正的新资源由 30 分钟一次的首页探测补进头部。
STANDALONE_STREAM_TTL = 7 * 24 * 3600
# 独立库单调追加流：按 scope 维护“电影/剧/动漫轮流”的有序列表，翻页只追加不重排，
# 保证第 N 页永远接着第 N-1 页，深翻也不会因补位而重复。
_STANDALONE_STREAM: dict[str, dict] = {}
# 独立库可稳定提供的深度上限：drpy 类源每页需逐条补详情，深翻成本线性
# 增长。对外 total 封顶，避免客户端无限下滑到抓不动的深页看到空白。
# 独立库总量上限：原为 88 → 1200，仍把万级片库截断成十几页。
# 端点实测（2026-11-27）：源站存量上万，这里放开到 4 类×250 页×20 条=20000，
# 与 MAX_PAGES 的物理上限对齐；真正到底由源站末页决定，不再人为截断。
STANDALONE_MAX = 20000
# —— 聚合媒体库（多张独立库合并成一张库）——
# 成员各自维护自己的独立库流；聚合库只做「按片名+年份去重」的归并视图，
# 因此成员的翻页进度互不干扰，删掉聚合库也不影响原独立库。
_AGG_STREAM: dict[str, dict] = {}
_AGG_STREAM_TTL = 6 * 3600
_AGG_CHUNK = 22          # 每成员每轮向后再取的条数（约一屏，减少首屏等待）
AGG_MAX_ITEMS = 4000     # 单聚合库内存条数上限


def _agg_norm_title(title: str) -> str:
    t = re.sub(r"[\s\-_:：·,，.。!！?？'\"“”‘’()（）\[\]【】]+", "",
               str(title or ""))
    t = re.sub(r"第[一二三四五六七八九十百零\d]+季$", "", t)
    return t.lower()


def agg_item_key(brief: dict) -> tuple:
    """聚合库去重键：规范化片名 + 年份（年份是不同版本的硬边界）。"""
    return (_agg_norm_title(brief.get("title")), str(brief.get("year") or ""))
HTTP_TIMEOUT = 12.0
# drpy(JS) 源列表页通常不带播放地址，建卡前需逐个补详情才能拿到剧集；
# 每页最多补多少条（独立库首页 22 条，四类交错后 20 条/类足够）。
DRPY_DETAIL_MAX = 20
# 带展示口径过滤（catalog_filter）的独立库：同页 48 条里会筛掉年份/
# 地区不符的条目，补详情的头部窗口要翻倍，过滤后仍能凑满一页 20 条。
DRPY_DETAIL_MAX_FILTERED = 48
DRPY_DETAIL_TTL = 1800
_drpy_detail_cache: dict[tuple[str, str], tuple[float, dict]] = {}

# 缺封面卡片的就地重刮（#147）：只对用户当前看得到的极少量卡片补一次，
# 30 分钟内同一部片不重复问源站；成功结果写回 dense 与 store。
_POSTER_HEAL_TS: dict[str, float] = {}
_POSTER_HEAL_TTL = 30 * 60.0
_POSTER_HEAL_MAX_TRACK = 4000
_HEAL_TASK = None
# 多多（dduo）详情缓存：1.4.31 起独立库翻页不再逐页补详情（一页 24 条 ×
# 每条 1 次详情，深翻 8 页就是 160 次请求，实测单页 15~34s），改成“只给最终
# 窗口的 22 条补线路”，命中缓存后重复翻页零请求。
_dduo_detail_cache: dict[tuple[str, str], tuple[float, dict]] = {}
# 多多“确认不可播”名单：(源, vod_id) -> 到期时间戳。详情+试解都拿不到可播线路
# 的条目会记进来，页级建卡时直接跳过，后续翻页/重进媒体库就不必再为这些片
# 反复请求详情、也不必靠窗口层踢出（踢出会让同一 offset 反复重抓，实测把
# 深翻拖到 8~9s）。线路不是永久固定，TTL 取 3 天，新上线线路能自动重试。
_dduo_dead: "dict[tuple[str, str], float]" = {}
_DDUO_DEAD_TTL = 3 * 86400.0


_dduo_probe_ok: "bool | None" = None


def _dduo_probe_ready() -> bool:
    """本机能否真的解码多多线路（依赖 wasmtime + dduo.wasm）。

    不能解码时“无白名单线路”不等于“不可播”，此时绝不能踢条目、更不能记死
    名单，否则轻量部署（未装 wasmtime）下整库会被判成空库。
    """
    global _dduo_probe_ok
    if _dduo_probe_ok is None:
        try:
            import dduo
            dduo.DduoWasm.get()
            _dduo_probe_ok = True
        except Exception:  # noqa: BLE001
            _dduo_probe_ok = False
    return bool(_dduo_probe_ok)


def _dduo_is_dead(sid: str, vid: str) -> bool:
    exp = _dduo_dead.get((sid, str(vid)))
    if not exp:
        return False
    if time.time() > exp:
        _dduo_dead.pop((sid, str(vid)), None)
        return False
    return True


def _dduo_mark_dead(sid: str, vid: str) -> None:
    _dduo_dead[(sid, str(vid))] = time.time() + _DDUO_DEAD_TTL
_DDUO_DETAIL_SEMS: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


def _dduo_sem() -> asyncio.Semaphore:
    """多多详情/解码的并发闸（按事件循环隔离）。

    asyncio.Semaphore 在首次 await 时绑定具体 loop；模块级单例在测试或多 loop
    场景下会报 "bound to a different event loop"。服务线上是单 loop，但单测、
    预热线程都会各自建 loop，因此按 loop 缓存。
    """
    loop = asyncio.get_running_loop()
    sem = _DDUO_DETAIL_SEMS.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(12)
        _DDUO_DETAIL_SEMS[loop] = sem
    return sem
# 元数据专用轻量身份索引（不含 lines/播放目标，不参与选线或播放绑定）。
IDENTITY_STATE = Path(os.environ.get("FNM_STATE_DIR")
                    or Path(__file__).resolve().parent.parent / "state") / "catalog_identity.json"
# 分类路由（源 -> 分类表 -> 路由）落盘：重启/升级后直接复用，避免每次启动都
# 向所有源重新拉一遍分类表（几十个源 × 分类接口），造成 NAS 无谓负载。
ROUTES_STATE = Path(os.environ.get("FNM_STATE_DIR")
                    or Path(__file__).resolve().parent.parent / "state") / "catalog_routes.json"
# 首屏条目快照：每个「作用域:大类」保留前若干条 brief。升级/重启后先回这份
# 旧列表（与热门四库读 hot.json/charts.json 一样），再由后台刷新覆盖，避免
# 升级后整库重建、客户端重新拉全量列表造成页面卡顿。
PAGES_STATE = Path(os.environ.get("FNM_STATE_DIR")
                    or Path(__file__).resolve().parent.parent / "state") / "catalog_pages.json"

# 常量在导入时定型；运行时若 FNM_STATE_DIR 变化（测试/预览隔离），
# 在常量未被 mock.patch 改写的前提下优先用环境变量目录。
_DEFAULT_STATE = {"catalog_identity.json": Path(IDENTITY_STATE),
                  "catalog_routes.json": Path(ROUTES_STATE),
                  "catalog_pages.json": Path(PAGES_STATE)}


def _state_file(const):
    env = os.environ.get("FNM_STATE_DIR")
    base = _DEFAULT_STATE.get(const.name)
    if env and base is not None and Path(const) == base:
        return Path(env) / const.name
    return Path(const)
PAGES_SNAP_MAX = 60          # 每类最多保留 3 页首屏条目
PAGES_SNAP_TTL = 6 * 3600    # 快照过期后仍可先回旧数据，由后台刷新
# 小内存适配：dense 快照/页缓存都是“可重建缓存”，按预算裁剪而不是无限增长。
# 1G 机器上历史 90MB+66MB 两份快照会把常驻内存顶到 650MB，必须设上限。
DENSE_SNAP_KEYS = 60         # 落盘最多保留多少个 (scope,cat) 窗口
DENSE_SNAP_ROWS = 200        # 每窗口最多保留多少条（沿用历史深度）
PAGES_SNAP_KEYS = 40         # 首屏快照最多保留多少窗口（仅 dense 未覆盖的）
PAGES_SNAP_ROWS = 30         # 首屏快照每窗口条数
PAGE_CACHE_MAX = 160         # 页级缓存条目上限（超出按时间淘汰）
_MB = 1024 * 1024


def _mem_budget_mb(key: str, default: int) -> int:
    """从 memguard 取预算；导入失败时退回保守默认值。"""
    try:
        import memguard
        val = memguard.budget(key, default)
        return int(val) if isinstance(val, int) and val > 0 else int(default)
    except Exception:
        return int(default)


def _brief_bytes(b: dict) -> int:
    """估算一条 brief 的 JSON 体量。

    不 dumps：dense 里动辄几千条、单条可达 1MB，逐条序列化会占满事件循环。
    实测 brief 体量 ≈ 固定头 + 每集 ~230B + 简介长度，误差对“按预算裁剪”
    足够（预算本身也是数量级）。
    """
    try:
        n = 700 + 2 * len(b.get("overview") or "")
        n += 2 * len(b.get("poster") or "") + 2 * len(b.get("actor") or "")
        total_eps = 0
        for _line, eps in (b.get("lines") or {}).items():
            try:
                total_eps += len(eps) if isinstance(eps, list) else 0
            except TypeError:
                pass
        return n + 230 * total_eps
    except Exception:
        return 1024
BOOT_TS = time.time()        # 进程启动时刻
BOOT_GRACE = 10 * 60         # 启动宽限期：期内不因路由过期在请求路径重建
_IDENTITY_KEYS = ("guid", "title", "year", "type_name", "poster", "overview",
                  "catalog_cat", "catalog_scope", "catalog_source")

# 大类 -> 展示名 / MediaDB category
CATALOG_CATEGORIES = [
    ("movie", "🎞海量电影", "Movie"),
    ("tv", "📺海量剧集", "TV"),
    ("anime", "🌸海量动漫", "Mix"),
    ("variety", "🎤海量综艺", "Mix"),
]

# 跨源聚合的“海量四库”使用的保留作用域 id；单源独立库作用域为其 source id。
AGG_SCOPE = "__agg__"
CATS = [c for c, _, _ in CATALOG_CATEGORIES]

# 跨源细分类归一（保守同义词表）：不同资源站对同一子分类叫法不同，
# 不归一会在一级目录碎成上百张卡。只合并明确同义者，其余保留原名。
_FINE_SYNONYMS = {
    "微短剧": "短剧", "网剧": "短剧",
    "国产电视剧": "国产剧", "内地剧": "国产剧", "大陆剧": "国产剧",
    "美剧": "欧美剧", "美国剧": "欧美剧", "欧美电视剧": "欧美剧",
    "韩剧": "韩国剧", "韩国电视剧": "韩国剧",
    "日剧": "日本剧", "日本电视剧": "日本剧",
    "港剧": "香港剧", "台剧": "台湾剧",
    "记录片": "纪录片", "紀錄片": "纪录片",
    # 部分源用繁体分类名，不归一会与简体分类并排出现两张空/重复卡
    "韓劇": "韩国剧", "日劇": "日本剧", "美劇": "欧美剧",
    "倫理片": "伦理片", "倫理": "伦理片",
    # 「伦理」与「伦理片」是同一批源里的两种叫法，不归一会并排出现两张卡，
    # 其中一张必空（线上「伦理」卡即如此）。
    "伦理": "伦理片",
}


# 资源站把“电影/综艺/动漫”父级也当叶子返回时的占位名：它们没有自己的
# 条目，做成细分类只会得到空目录（线上“综艺片/动漫片”即如此）。
_FINE_PARENT_NAMES = frozenset((
    "电影", "电影片", "电视剧", "电视", "连续剧", "综艺", "综艺片",
    "动漫", "动漫片", "动画", "全部", "其它", "其他",
))


def fine_key(name: str) -> str:
    """源自带叶子分类名 → 归一化细分类键（空名返回空串）。"""
    n = (name or "").strip()
    if not n:
        return ""
    return _FINE_SYNONYMS.get(n, n)

# 名称关键字（匹配 type_name 子串）。顺序：动漫/综艺优先于“电影/剧”判定。
_ANIME_KW = ("动漫", "动画", "番剧", "卡通")
_VARIETY_KW = ("综艺", "真人秀", "脱口秀", "娱乐")
# 电影：电影/影片/各类型“XX片”且非剧非动漫；剧：电视/连续剧/美剧/国产剧…
_MOVIE_KW = ("电影", "影片", "纪录片", "纪录")
_TV_KW = ("电视", "连续剧", "剧集", "陆剧", "港剧", "台剧", "美剧", "英剧", "韩剧", "日剧", "泰剧",
          "国产剧", "港台剧", "海外剧", "番剧",
          # 「X国剧 / X湾剧 / X港剧」这类写法（量子等站在用）
          "韩国剧", "日本剧", "台湾剧", "泰国剧", "香港剧", "欧美剧", "大陆剧")
# 苹果 CMS 的总类名：源同时给出细分类时只是聚合页，不单独建路由
_GENERIC_PARENT = {"电影片", "连续剧", "综艺片", "动漫片", "电视剧",
                   "纪录片", "电影", "剧集", "综艺", "动漫"}
# 明确排除的脏类（理论/福利/资讯/解说/预告/体育/短剧等）
_EXCLUDE_KW = ("理论", "福利", "写真", "午夜", "解说", "预告",
               "花絮", "资讯", "新闻", "体育", "赛事", "短剧", "漫剧", "AI",
               "演员", "音乐", "MV",
               # 海洋/赞片等站的噪音分类（公告/头条、球赛、演唱会、儿歌）
               "公告", "头条", "篮球", "足球", "演唱会", "儿歌")

# 成人分类必须先于普通“XX片”归类判断。普通源直接排除；显式授权的
# 独立源可进入 ADULT_CAT，但任何情况下都不能泄漏进跨源海量四库。
_ADULT_CATEGORY_KW = (
    "伦理", "倫理", "情色", "情慾", "色情", "成人", "三级", "限制级", "风月", "福利",
    "写真", "午夜", "性爱", "性交", "女优", "乱伦", "熟女", "少妇",
    "人妻", "强奸", "迷奸", "偷拍", "淫", "巨乳", "探花", "调教",
    "车震", "近亲", "鬼父",
    # 动漫侧成人标签：里番/无修正等源站分类此前不含任何关键词，
    # 会被 classify 归入「动漫」，再顺着细分类目录漏进「海量动漫」。
    "里番", "無修正", "无修正", "無碼", "无码", "工口", "触手", "觸手",
    "痴汉", "痴漢", "轮奸", "輪姦", "兽交", "獸交", "成人向",
)


def _is_adult_category(name: str) -> bool:
    n = (name or "").strip()
    return bool(n) and any(k in n for k in _ADULT_CATEGORY_KW)

# 硬红线：任何开关都不能放开。涉未成年人性化、非自愿（换脸/迷奸/强奸/偷拍等）。
# 同时作用于“分类名”和条目标题/备注，命中即丢弃，聚合库、独立库、搜索一律不收录。
_REDLINE_KW = (
    # 未成年人
    "萝莉", "童贞",
    # 非自愿 / 性暴力
    "换脸"
)
# 即便开启扩展分类，也仍按“非影视/中性噪音”排除的分类
_NEUTRAL_KW = ("解说", "预告", "花絮", "资讯", "新闻", "体育", "赛事",
               "演员", "音乐", "MV", "直播", "电台")

# 扩展分类使用的内部 cat id（不进入 CATS，故永不进入跨源聚合的四个海量库）
ADULT_CAT = "adult"
# 短剧/漫剧/AI剧/热播榜：同样只进「该源独立库」，不进跨源海量四库
SHORT_CAT = "short"
_SHORT_KW = ("短剧", "漫剧", "AI剧", "热播榜")

try:
    import features
except Exception:  # 兜底：独立运行/剥离异常时按公开（关闭）处理
    features = None


def _ethics_on() -> bool:
    """伦理片一级分类展示开关（管理台显式开启才可见；默认关）。硬红线不受其影响。"""
    try:
        from config import config
        return bool(config.peek().get("catalog_ethics_enabled", False))
    except Exception:
        return False


def _ethics_cat_allowed(name) -> bool:
    """该分类名是否属于「伦理片开关」放行范围：必须像伦理片，且不触硬红线。

    只有开关打开时返回 True；未成年/非自愿等硬红线分类永远返回 False。
    """
    text = str(name or "")
    if not text or not _ethics_on():
        return False
    return _is_adult_category(text) and not is_redline(text)


def _adult_on() -> bool:
    return bool(getattr(features, "ADULT", False))


def _standalone_fixed_total() -> int:
    """单源独立媒体库固定条数（0 = 不限制）。"""
    try:
        from config import config
        return max(0, int((config.peek() or {}).get("standalone_fixed_total") or 0))
    except Exception:  # noqa: BLE001
        return 0


def is_redline(*texts: str) -> bool:
    for t in texts:
        if not t:
            continue
        for k in _REDLINE_KW:
            if k and k in t:
                return True
    return False


def catalog_title(cat: str) -> str:
    for c, title, _ in CATALOG_CATEGORIES:
        if c == cat:
            return title
    return "🌐海量片库"


def catalog_mdb(cat: str) -> str:
    for c, _, mdb in CATALOG_CATEGORIES:
        if c == cat:
            return mdb
    return "Mix"


def classify(name: str) -> str | None:
    n = (name or "").strip()
    if not n or _is_adult_category(n) or any(k in n for k in _EXCLUDE_KW):
        return None
    if any(k in n for k in _ANIME_KW):
        return "anime"
    if any(k in n for k in _VARIETY_KW):
        return "variety"
    if any(k in n for k in _TV_KW):
        return "tv"
    # 不按「XX剧」兜底成聚合剧集：红果等独立库的“真人剧”必须留在该源
    # 独立库（_classes_sa），兜底会让它泄漏进聚合四库。
    if any(k in n for k in _MOVIE_KW):
        return "movie"
    # “动作片/喜剧片/剧情片/科幻片…”这类以“片”结尾的归入电影
    if n.endswith("片") and len(n) <= 4:
        return "movie"
    return None


def classify_standalone(name: str) -> str | None:
    """独立库扩展分类：红果等短剧源的类目（短剧/真人剧/漫剧/AI剧/榜单）不在
    常规四类关键词里，聚合建库按设计排除；但其独立媒体库必须能建路由，否则
    媒体库不显示、安全更新因建库等待必失败。红线/成人/中性噪音仍一律排除。"""
    n = (name or "").strip()
    if not n or is_redline(n) or _is_adult_category(n):
        return None
    if "漫" in n:
        return "anime"
    if any(k in n for k in ("短剧", "真人", "榜", "AI")):
        return "tv"
    return None


def classify_source_class(name: str, adult_allowed: bool) -> str | None:
    """按源的扩展授权决定分类归属。

    - 命中硬红线（涉未成年/非自愿）一律返回 None，任何开关都不放行；
    - 短剧/漫剧/AI 剧/热播榜归入内部短剧分类，只进该源独立库（不进海量四库）；
    - 常规四类走 classify（其内部脏类/中性噪音仍排除）；
    - 仅当该源显式开启扩展分类(adult_allowed)、且为完整构建时，未归入常规
      四类、又不属于中性噪音/红线的分类，纳入内部扩展分类（只进该源独立库）。
    """
    n = (name or "").strip()
    if not n or is_redline(n):
        return None
    if _is_adult_category(n):
        return ADULT_CAT if adult_allowed and _adult_on() else None
    cat = classify(n)
    if cat:
        return cat
    # "短剧/漫剧/AI剧/热播榜"被 classify 的脏类关键词排除，但它们既不是红线
    # 也不是成人内容：此前只有显式开启扩展分类的源才勉强落进 ADULT_CAT，
    # 普通短剧源会整类丢弃，独立库只剩零星"真人剧"。
    if any(k in n for k in _SHORT_KW):
        return SHORT_CAT
    if not adult_allowed or not _adult_on():
        return None
    if any(k in n for k in _NEUTRAL_KW):
        return None
    # 其余扩展分类（公开构建下此分支不可达）
    return ADULT_CAT


def _cms_listing_url(source: dict) -> str:
    api = source["api"]
    base, separator, query = api.partition("?")
    if base.endswith("/at/json"):
        base = base.removesuffix("/at/json")
    return base + separator + query


# ---------------------------------------------------------------- TVBox 源
# 海量四库原先只认苹果CMS接口（ac=list / ac=detail），订阅导入的 TVBox 源
# （Guard csp、心魔 XBPQ 配置）因此永远建不出分类路由，表现为「开了开关、
# 影视里没有海量四库」。这里给两类源补上分类表与分类页：只处理已启用源、
# 严格超时、失败即当作没有该源（不重试、不阻塞其它源）。
TVBOX_ROUTE_TIMEOUT = 18.0     # 建库阶段单源分类表超时（后台任务，可稍长）
TVBOX_PAGE_TIMEOUT = 12.0      # 分类页单源超时
TVBOX_FILL_MAX = 4             # 首页头部最多补几条详情（拿线路）
TVBOX_FILL_TIMEOUT = 8.0
TVBOX_GUARD_BUDGET = 25.0      # 一轮建库里 csp 源分类表的总时限


def _is_xinmo_source(source: dict) -> bool:
    """心魔源：带 xinmo 标记，或 api 就是 xinmo://<key>（线上订阅源只有后者）。"""
    return bool(source.get("xinmo")) or str(
        source.get("api") or "").startswith("xinmo://")


def _is_guard_native_source(source: dict) -> bool:
    """csp 源：带 guard_native 标记，或 api 是 guard-native://<id>。"""
    return bool(source.get("guard_native")) or str(
        source.get("api") or "").startswith("guard-native://")


def _is_tvbox_source(source: dict) -> bool:
    return _is_xinmo_source(source) or _is_guard_native_source(source)


def _norm_tvbox_classes(items) -> list[dict]:
    """把 csp/心魔返回的分类表归一成苹果CMS的 {type_id,type_name,type_pid}。"""
    out: list[dict] = []
    seen: set[str] = set()
    for it in items if isinstance(items, list) else []:
        try:
            tid = it.get("type_id")
            if tid is None:
                tid = it.get("typeId")
            if tid is None:
                tid = it.get("id")
            name = str(it.get("type_name") or it.get("typeName")
                       or it.get("name") or "").strip()
            if tid is None or not name:
                continue
            key = str(tid)
            if key in seen:
                continue
            seen.add(key)
            out.append({"type_id": key, "type_name": name,
                        "type_pid": str(it.get("type_pid") or "0")})
        except Exception:
            continue
    return out


async def _tvbox_classes(source: dict) -> list[dict]:
    """TVBox 源的分类表：心魔走原生解析器，csp 走本地 Guard 引擎 home。"""
    import asyncio
    # 直播源只有频道目录，塞进影视库只会得到一堆「频道」，直接跳过。
    if str(source.get("media_kind") or "").lower() == "live":
        return []
    if _is_xinmo_source(source):
        import xinmo
        cfg = providers._xinmo_cfg(source)
        if not cfg:
            return []
        try:
            home = await asyncio.wait_for(
                asyncio.to_thread(xinmo.home, cfg), timeout=TVBOX_ROUTE_TIMEOUT)
        except Exception:
            return []
        return _norm_tvbox_classes((home or {}).get("class") or [])
    if _is_guard_native_source(source):
        try:
            import guard_native_engine as engine
            home = await engine.invoke(
                "home", api=str(source.get("guard_api") or ""),
                timeout=TVBOX_ROUTE_TIMEOUT,
                **providers._guard_native_call_kwargs(source))
        except Exception:
            return []
        return _norm_tvbox_classes((home or {}).get("class") or [])
    return []


def _xinmo_vod(row: dict) -> dict:
    """心魔列表行 → 苹果CMS 形态 vod（只保留建卡需要的字段）。"""
    return {"vod_id": str(row.get("vod_id") or ""),
            "vod_name": str(row.get("vod_name") or "").strip(),
            "vod_pic": str(row.get("vod_pic") or ""),
            "vod_remarks": str(row.get("vod_remarks") or "")}


def _guard_vod(row: dict) -> dict:
    return {"vod_id": str(row.get("vod_id") or ""),
            "vod_name": str(row.get("vod_name") or "").strip(),
            "vod_pic": str(row.get("vod_pic") or ""),
            "vod_year": str(row.get("vod_year") or ""),
            "vod_remarks": str(row.get("vod_remarks") or ""),
            "type_name": str(row.get("type_name") or "")}


async def _tvbox_page(source: dict, type_id, page: int,
                      timeout: float) -> tuple[list, int]:
    """TVBox 源的分类页：返回 (vods, pagecount)。

    心魔与 csp 的分类页通常不带播放线路（详情才有），这里只产「冷卡」，
    线路由详情页的线路墙绑定补齐；分页能力未知时用 page+1 增量翻页。
    """
    import asyncio
    page = max(1, int(page or 1))
    tmo = max(6.0, min(float(timeout or TVBOX_PAGE_TIMEOUT), TVBOX_PAGE_TIMEOUT))
    if _is_xinmo_source(source):
        import xinmo
        cfg = providers._xinmo_cfg(source)
        if not cfg:
            return ([], 0)
        try:
            got = await asyncio.wait_for(
                asyncio.to_thread(xinmo.probe_category, cfg, str(type_id), page),
                timeout=tmo)
        except Exception:
            return ([], 0)
        rows = (got or {}).get("rows") or []
        vods = [_xinmo_vod(r) for r in rows if r.get("vod_id")]
        return (vods, page + 1 if vods else 0)
    if _is_guard_native_source(source):
        try:
            import guard_native_engine as engine
            res = await engine.invoke(
                "category", api=str(source.get("guard_api") or ""),
                tid=str(type_id), pg=page, timeout=tmo,
                **providers._guard_native_call_kwargs(source))
        except Exception:
            return ([], 0)
        rows = (res or {}).get("list") if isinstance(res, dict) else res
        vods = [_guard_vod(r) for r in (rows or [])
                if isinstance(r, dict) and r.get("vod_id")]
        pc = 0
        try:
            pc = int((res or {}).get("pagecount") or 0)
        except Exception:
            pc = 0
        if pc <= 0 and vods:
            pc = page + 1
        return (vods, min(pc, MAX_PAGES))
    return ([], 0)


async def _tvbox_fill_details(source: dict, vods: list, limit: int) -> None:
    """给首页头部少量条目补详情（拿线路），失败静默跳过。"""
    import asyncio
    head = [v for v in vods[:max(0, int(limit))] if v.get("vod_id")]
    if not head:
        return
    sem = asyncio.Semaphore(2)

    async def one(v):
        async with sem:
            try:
                if _is_xinmo_source(source):
                    import xinmo
                    cfg = providers._xinmo_cfg(source)
                    if not cfg:
                        return None
                    return await asyncio.wait_for(
                        asyncio.to_thread(xinmo.detail, cfg, str(v.get("vod_id"))),
                        timeout=TVBOX_FILL_TIMEOUT)
                if _is_guard_native_source(source):
                    import guard_native_engine as engine
                    res = await engine.invoke(
                        "detail", api=str(source.get("guard_api") or ""),
                        ids=[str(v.get("vod_id"))], timeout=TVBOX_FILL_TIMEOUT,
                        **providers._guard_native_call_kwargs(source))
                    rows = (res or {}).get("list") or []
                    return rows[0] if rows else None
            except Exception:
                return None
            return None

    got = await asyncio.gather(*[one(v) for v in head])
    for v, det in zip(head, got):
        if not isinstance(det, dict):
            continue
        for k in ("vod_play_from", "vod_play_url", "vod_year", "vod_area",
                  "vod_remarks", "vod_pic", "vod_content"):
            if det.get(k) and not v.get(k):
                v[k] = det[k]


async def _fetch_class_list(client: httpx.AsyncClient, source: dict) -> list[dict]:
    if _is_tvbox_source(source):
        return await _tvbox_classes(source)
    data = await providers.cms_feed(client, _cms_listing_url(source), {"ac": "list"}, HTTP_TIMEOUT)
    classes = (data or {}).get("class")
    return classes if isinstance(classes, list) else []


async def _fetch_category_page(client: httpx.AsyncClient, source: dict,
                               type_id, page: int,
                               timeout: float = HTTP_TIMEOUT,
                               fill: bool = True) -> tuple[list, int]:
    """Fetch a lightweight list page and its advertised page count.

    ``fill`` 保留按页补详情的调用语义：详情补全由 ``_load_page`` 在合并去重
    后按需执行，这里只取列表。参数必须接受，否则调用方传 ``fill=False``
    会 TypeError；异常被 ``fetch_one`` 吞掉后所有分类页都会变空。
    """
    _ = fill
    if _is_tvbox_source(source):
        return await _tvbox_page(source, type_id, page, timeout)
    data = await providers.cms_feed(
        client, _cms_listing_url(source), {"ac": "detail", "t": type_id, "pg": page}, timeout)
    return (data.get("list") or [], int(data.get("pagecount") or 0)) if data else ([], 0)


class Catalog:
    def __init__(self):
        self._lock = threading.RLock()
        # source_id -> [ {type_id, type_name, type_pid, cat} ]
        self._classes: dict[str, list[dict]] = {}
        # 独立库扩展类（仅单源作用域使用，绝不进聚合）：常规四类全空的源才填。
        self._classes_sa: dict[str, list[dict]] = {}
        # 细分类键 -> {title, cat, sources}（一级分类目录元数据，refresh 时重建）
        self._fine_meta: dict[str, dict] = {}
        # 连续两次首页为空才判定“无效细分类”：单次抖动不隐藏，避免误杀。
        self._fine_dead: set[str] = set()
        # cat -> 判定为死的时刻：只用于重启后短时继承（_FINE_DEAD_KEEP 秒），
        # 超过窗口的分类重新给一次机会，避免一次抖动把目录永久藏掉。
        self._fine_dead_ts: dict[str, float] = {}
        self._fine_empty: dict[str, int] = {}
        # 判死过期的细分类后台复探任务（单飞，避免每次翻库都堆一批探测）。
        self._fine_recheck_task = None
        # "scope:cat" -> [ {source_id, type_id, type_name, pagecount?} ]（首选在最前）
        # scope 为 AGG_SCOPE（跨源聚合）或某个 source_id（单源独立媒体库）。
        self._routes: dict[str, list[dict]] = {}
        self._updated = 0.0
        self._refreshing = False
        # 建库（分类路由刷新）进度：供管理台概览显示“建到哪一步 / 还需多久”。
        # 阶段权重决定总体百分比：读取分类 0-18%、探测分类页 18-72%、
        # 补探慢源 72-90%、写入路由 90-100%。
        self._refresh_started = 0.0
        self._refresh_phase = ""
        self._refresh_done = 0
        self._refresh_total = 0
        self._refresh_ok_cats = 0
        self._refresh_last_end = 0.0
        self._refresh_last_secs = 0.0
        self._refresh_error = ""
        self._refresh_finished = False
        # key = (scope, cat, page)
        self._page_cache: dict[tuple, tuple[float, list[dict]]] = {}
        self._inflight: dict[tuple, asyncio.Future] = {}
        self._page_bg: set[tuple] = set()
        # "scope:cat" -> 去重缓冲（资源站分页会重复个别 vod）
        self._seen_guids: dict[str, set[str]] = {}
        self._dense: dict[str, list[dict]] = {}
        self._scanned_page: dict[str, int] = {}
        self._dense_count: dict[str, int] = {}
        # 小内存适配：dense 的用量估算 + LRU 顺序，超预算时整窗口淘汰。
        self._dense_bytes: dict[str, int] = {}
        self._dense_total = 0
        self._dense_lru: "OrderedDict[str, float]" = OrderedDict()
        # 页级缓存体量估算，避免 20 条/页 × 每页几百 KB 无限堆积。
        self._page_bytes = 0
        self._page_sizes: dict[tuple, int] = {}
        # "scope:cat" 已把源站分页翻到底（真实尾页）的标记；
        # 独立库用它判断“固定条数”是否该收敛为真实条数。
        self._dense_done: set[str] = set()
        # 移动端一次要 300 条：并发 _extend_dense 会互相踩 _scanned_page 游标，
        # 必须按 "scope:cat" 串行化（旧版踩踏表现为 dense 只补到几十条）。
        self._extend_locks: dict[str, asyncio.Lock] = {}
        # "scope:cat" -> (dense_len, ts)：上次补数无新增（源站到底），冷却 6h
        self._dense_stall: dict[str, tuple[int, float]] = {}
        # "scope:cat" -> 已在后台预取的目标条数（防重复排队）
        self._prefetch_pending: dict[str, int] = {}
        # _save_dense 节流时间戳：移动端密集缓冲变大后整包落盘很重，
        # 必须限频，否则每次翻页后 2s 都写几十 MB。
        self._dense_saved = 0.0
        # (sid, cat) -> [备用叶子 route...]（首选分类探测失败时 rescue 得到）
        self._fallbacks: dict[tuple[str, str], list[dict]] = {}
        # standalone 独立库窗口的短时结果缓存：key=(scope, offset, limit)，
        # 避免客户端重复打开同一媒体库时每次都跨四类重新深翻（实测 1~5s），
        # 同时与 folder 冷片搜索争抢事件循环/连接池。短 TTL 兼顾“最近更新”新鲜度。
        self._standalone_cache: dict[tuple, tuple[float, list, int]] = {}
        self._identity: "OrderedDict[str, dict]" = OrderedDict()
        self._identity_dirty = False
        self._identity_saved = 0.0
        # 首屏快照落盘节流时间戳；缺省必须在 __init__ 初始化，否则全新
        # 安装/升级后第一次 _save_pages_state 会 AttributeError 丢快照。
        self._pages_saved = 0.0
        # dense 快照落盘单飞：几十个分类同时补首屏时，避免每次补页都
        # 在主线程序列化/写 60MB+ 快照，把事件循环卡成数秒。
        self._dense_save_busy = False
        # 线路墙首屏原始快照（stream/list 复用，避免重复深翻）
        self._stream_raws: dict | None = None
        # 快照加载必须在全部缓冲字典初始化之后：此前放在 __init__ 前段，
        # setdefault 触发 AttributeError 被静默吞掉，快照从未生效。
        self._load_fine_meta()
        self._load_dense()
        self._load_identity()
        self._load_routes_state()
        self._load_pages_state()
        self._load_standalone_streams()

    def _load_routes_state(self) -> None:
        """恢复上次的分类表与路由，避免重启/升级后全量重拉源。"""
        try:
            raw = json.loads(_state_file(ROUTES_STATE).read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return
            updated = float(raw.get("updated") or 0)
            routes = raw.get("routes") or {}
            classes = raw.get("classes") or {}
            if not routes or not updated:
                return
            # 过期也不再丢弃：先沿用旧路由顶上，routes_stale() 仍为真，
            # 后台会刷新并合并覆盖。否则升级/重启后整库重新探测分类、重建
            # 路由，飞牛影视页面会长时间卡在加载中。
            with self._lock:
                self._classes = {str(k): v for k, v in classes.items()
                                 if isinstance(v, list) and v}
                self._routes = {str(k): v for k, v in routes.items()
                                if isinstance(v, list) and v}
                if any(self._routes.values()):
                    self._updated = updated
        except Exception:
            pass

    def _save_routes_state(self) -> None:
        try:
            with self._lock:
                if not any(self._routes.values()) or not self._updated:
                    return
                data = {"updated": float(self._updated),
                        "classes": self._classes, "routes": self._routes}
            _state_file(ROUTES_STATE).parent.mkdir(parents=True, exist_ok=True)
            tmp = _state_file(ROUTES_STATE).with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False,
                                      separators=(",", ":")), encoding="utf-8")
            tmp.replace(_state_file(ROUTES_STATE))
        except Exception:
            pass

    # -------------------------------------------------- 首屏条目快照
    @staticmethod
    def _split_scope_cat(sk: str) -> tuple[str, str]:
        """作用域 id 本身可能含冒号（如 builtin-xiaoya::小雅），只能按已知大类名
        从尾部匹配，不能 rsplit。"""
        for _c in CATS + [SHORT_CAT, ADULT_CAT]:
            if sk.endswith(":" + _c):
                return sk[:-len(_c) - 1], _c
        return "", ""

    def _seed_pages_from_dense(self) -> None:
        """首屏缓存直接引用 dense 头部，不再复制一份 brief。

        历史实现把 catalog_pages.json 整体解析后另存进 _page_cache，同一批
        brief 常驻两份（实测 66MB JSON → +186MB RSS），小内存机器直接爆。
        """
        ttl = float(PAGES_SNAP_TTL)
        with self._lock:
            for sk, rows in self._dense.items():
                if not rows:
                    continue
                scope, cat = self._split_scope_cat(sk)
                if not scope or not cat:
                    continue
                key = (scope, cat, 1)
                if key in self._page_cache:
                    continue
                head = rows[:PAGES_SNAP_MAX]
                self._page_cache[key] = (time.time(), head, ttl)
                self._note_page(key, head)

    def _load_pages_state(self) -> None:
        """启动回填 dense 未覆盖的首屏条目（体量受预算约束）。

        整份快照是一个大 JSON，解析期间会有数倍 RSS 峰值（历史 66MB → +186MB）。
        小内存机器上直接跳过：首屏会在首次浏览时按需重建，代价只是第一次稍慢，
        换来的是不会被一份缓存撑爆。
        """
        try:
            f = _state_file(PAGES_STATE)
            limit = max(self._page_budget() * 4, 8 * _MB)
            if f.stat().st_size > limit:
                return
            raw = json.loads(f.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return
            updated = float(raw.get("updated") or 0)
            pages = raw.get("pages") or {}
            if not isinstance(pages, dict) or not updated:
                return
            age = max(0.0, time.time() - updated)
            ttl = max(float(PAGE_TTL), float(PAGES_SNAP_TTL) - age)
            budget = self._page_budget()
            used = 0
            with self._lock:
                for sk, rows in pages.items():
                    if not isinstance(rows, list) or not rows:
                        continue
                    sk = str(sk)
                    if sk in self._dense:
                        # dense 快照已覆盖：直接引用，别再复制一份（内存翻倍主因）
                        continue
                    scope, cat = self._split_scope_cat(sk)
                    if not scope or not cat:
                        continue
                    briefs = [dict(b) for b in rows
                              if isinstance(b, dict) and b.get("guid")]
                    if not briefs:
                        continue
                    briefs = briefs[:PAGES_SNAP_ROWS]
                    cost = sum(_brief_bytes(b) for b in briefs)
                    if used + cost > budget:
                        break
                    used += cost
                    key = (scope, cat, 1)
                    self._page_cache[key] = (
                        time.time(), briefs, max(ttl, float(PAGES_SNAP_TTL)))
                    self._note_page(key, briefs)
            self._seed_pages_from_dense()
            self._trim_pages()
        except Exception:
            pass

    def _save_pages_state(self, force: bool = False) -> None:
        """把 dense 未覆盖的首屏条目原子落盘；节流写入，避免翻页频繁刷盘。

        dense 快照已经覆盖的窗口不再重复写：历史实现两份快照都存同一批 brief，
        升级后启动要解析 150MB+ JSON，小内存机器直接顶到 650MB。
        """
        with self._lock:
            if not force and time.monotonic() - self._pages_saved < 20:
                return
            pages: dict[str, list[dict]] = {}
            used = 0
            budget = self._page_budget()
            for (scope, cat, page), (_ts, briefs, _ttl) in list(self._page_cache.items()):
                if page != 1 or not briefs:
                    continue
                sk = self._scope_key(scope, cat)
                if sk in self._dense and self._dense.get(sk):
                    continue
                if len(pages) >= PAGES_SNAP_KEYS:
                    break
                rows = [dict(b) for b in briefs[:PAGES_SNAP_ROWS]]
                cost = sum(_brief_bytes(b) for b in rows)
                if used + cost > budget:
                    continue
                used += cost
                pages[sk] = rows
            if not pages:
                return
            self._pages_saved = time.monotonic()
        try:
            _state_file(PAGES_STATE).parent.mkdir(parents=True, exist_ok=True)
            tmp = _state_file(PAGES_STATE).with_suffix(".tmp")
            tmp.write_text(json.dumps({"updated": time.time(), "pages": pages},
                                      ensure_ascii=False, separators=(",", ":")),
                           encoding="utf-8")
            tmp.replace(_state_file(PAGES_STATE))
        except Exception:
            pass

    def _load_identity(self) -> None:
        try:
            j = json.loads(_state_file(IDENTITY_STATE).read_text())
            rows = j.get("items") if isinstance(j, dict) else None
            if isinstance(rows, dict):
                self._identity = OrderedDict(
                    (str(k), dict(v)) for k, v in rows.items()
                    if isinstance(v, dict) and v.get("guid"))
        except Exception:
            self._identity = OrderedDict()

    def _register_identity(self, briefs: list[dict]) -> None:
        """仅记录展示层身份，绝不保存/回放线路数据。"""
        if not briefs:
            return
        with self._lock:
            for b in briefs:
                if not b.get("guid") or not b.get("catalog_scope"):
                    continue
                slim = {k: b.get(k, "") for k in _IDENTITY_KEYS}
                self._identity[b["guid"]] = slim
                self._identity.move_to_end(b["guid"])
            self._identity_dirty = True
            # LRU 有界：超容量淘汰最久未用（读时 touch，见 identity_of_guid）
            while len(self._identity) > 30000:
                self._identity.popitem(last=False)

    def _save_identity(self, force: bool = False) -> None:
        with self._lock:
            if not self._identity_dirty:
                return
            if not force and time.monotonic() - self._identity_saved < 15:
                return
            rows = dict(self._identity)
            self._identity_dirty = False
            self._identity_saved = time.monotonic()
        import os as _os
        import tempfile as _tf
        try:
            _state_file(IDENTITY_STATE).parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = _tf.mkstemp(dir=str(_state_file(IDENTITY_STATE).parent),
                                  prefix=".catalog_identity.", suffix=".tmp")
            try:
                with _os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump({"items": rows}, f, ensure_ascii=False,
                              separators=(",", ":"))
                    f.flush()
                    _os.fsync(f.fileno())
                _os.replace(tmp, str(_state_file(IDENTITY_STATE)))
            except BaseException:
                try:
                    _os.unlink(tmp)
                except OSError:
                    pass
                raise
        except Exception:
            with self._lock:
                self._identity_dirty = True

    def identity_of_guid(self, guid: str) -> dict | None:
        """元数据专用身份反查（不含 lines）；播放绑定仍用 find_brief_by_guid。"""
        if not guid:
            return None
        with self._lock:
            row = self._identity.get(guid)
            if row is None:
                return None
            self._identity.move_to_end(guid)  # LRU touch-on-read
            return dict(row)

    def reset(self) -> None:
        """清空海量库分类路由/分页/聚合缓冲（管理页一键清缓存）。
        下次浏览海量库时重新探测分类并深翻。"""
        with self._lock:
            self._classes.clear()
            self._classes_sa.clear()
            self._fine_meta.clear()
            self._routes.clear()
            self._updated = 0.0
            self._page_cache.clear()
            self._inflight.clear()
            self._seen_guids.clear()
            self._dense.clear()
            self._dense_bytes.clear()
            self._dense_total = 0
            self._dense_lru.clear()
            self._scanned_page.clear()
            self._dense_count.clear()
            self._dense_done.clear()
            self._page_bytes = 0
            self._page_sizes.clear()
            self._fallbacks.clear()
            self._standalone_cache.clear()
            self._identity.clear()
            self._identity_dirty = False
            try:
                _state_file(IDENTITY_STATE).unlink(missing_ok=True)
            except Exception:
                pass
            try:
                _state_file(ROUTES_STATE).unlink(missing_ok=True)
            except Exception:
                pass
            try:
                _state_file(PAGES_STATE).unlink(missing_ok=True)
            except Exception:
                pass
            self._pages_saved = 0.0

    @staticmethod
    def _scope_key(scope: str, cat: str) -> str:
        return f"{scope}:{cat}"

    # -------------------------------------------------- 内存预算
    def _dense_budget(self, level: int = 1) -> int:
        mb = _mem_budget_mb("dense", 32)
        if int(level) >= 2:
            mb = max(8, int(mb * 0.6))
        return mb * _MB

    def _drop_dense_key(self, sk: str) -> None:
        """整窗口淘汰：不破坏偏移语义（部分截断会让分页错位）。"""
        rows = self._dense.pop(sk, None) or []
        self._dense_bytes.pop(sk, None)
        self._dense_lru.pop(sk, None)
        self._dense_count.pop(sk, None)
        self._seen_guids.pop(sk, None)
        self._scanned_page.pop(sk, None)
        self._dense_done.discard(sk)
        self._dense_stall.pop(sk, None)
        self._prefetch_pending.pop(sk, None)
        if rows:
            self._dense_total -= sum(_brief_bytes(b) for b in rows)
        if self._dense_total < 0:
            self._dense_total = 0

    def _trim_dense(self, keep: str | None = None, level: int = 1) -> int:
        """按预算淘汰最久未用的窗口（keep 为当前正在写的窗口，优先保留）。"""
        budget = self._dense_budget(level)
        dropped = 0
        with self._lock:
            guard = 0
            while self._dense_total > budget and guard < 1000:
                guard += 1
                victim = ""
                for sk in list(self._dense_lru):
                    if sk != keep:
                        victim = sk
                        break
                if not victim:
                    break
                self._drop_dense_key(victim)
                dropped += 1
        return dropped

    def _page_budget(self, level: int = 1) -> int:
        mb = _mem_budget_mb("page", 12)
        if int(level) >= 2:
            mb = max(4, int(mb * 0.6))
        return mb * _MB

    def _trim_pages(self, keep: tuple | None = None, level: int = 1) -> int:
        """页级缓存按条目数与体量双重淘汰（旧→新保留，正在写的页保护）。"""
        budget = self._page_budget(level)
        dropped = 0
        with self._lock:
            while (self._page_bytes > budget or len(self._page_cache) > PAGE_CACHE_MAX) \
                    and len(self._page_cache) > 1:
                oldest = ""
                for key, (_ts, _rows, _ttl) in list(self._page_cache.items()):
                    if key != keep:
                        oldest = key
                        break
                if not oldest:
                    break
                self._page_cache.pop(oldest, None)
                self._page_bytes -= self._page_sizes.pop(oldest, 0)
                dropped += 1
                if dropped > PAGE_CACHE_MAX * 2:
                    break
            if self._page_bytes < 0:
                self._page_bytes = 0
        return dropped

    def _note_page(self, key: tuple, rows: list[dict]) -> None:
        """登记页缓存体量（调用方需已持有 self._lock）。"""
        cost = sum(_brief_bytes(b) for b in rows)
        self._page_bytes += cost - self._page_sizes.get(key, 0)
        self._page_sizes[key] = cost

    def trim_memory(self, level: int = 1) -> dict:
        """memguard 回调：只裁可重建缓存，绝不触碰在途请求/播放清单。"""
        return {"dense": self._trim_dense(level=level),
                "pages": self._trim_pages(level=level),
                "dense_mb": round(self._dense_total / _MB, 1),
                "page_mb": round(self._page_bytes / _MB, 1)}

    def standalone_scopes(self) -> list[str]:
        """当前需要独立成库的源 id（来源配置中的 standalone 标记）。"""
        try:
            from config import config
            return [s["id"] for s in config.all_sources() if s.get("standalone")]
        except Exception:
            return []

    # -------------------------------------------------- 分类表 / 路由
    def has_classes(self, scope: str) -> bool:
        """该作用域是否已拿到分类表（用于判断独立库路由是否整库缺失）。"""
        with self._lock:
            return bool(self._classes.get(scope))

    async def refresh_scope_routes(self, scope: str) -> bool:
        """只重建单个独立库源的路由（自愈，不动聚合路由）。

        drpy/慢源在服务启动瞬间可能与 sidecar 冷启动竞争失败，导致该源
        分类表为空、独立库路由整库缺失且永不自愈（用户看到空库）。这里
        重新拉一次分类表并直接建路由，不依赖探测结果。
        """
        src = self._source_by_id(scope)
        if not src:
            return False
        try:
            async with netutil.pooled_async_client(verify=False,
                                            timeout=HTTP_TIMEOUT) as client:
                await self._load_source_classes(client, src)
        except Exception:
            return False
        with self._lock:
            # 红果这类“短剧/真人剧/漫剧/AI剧/热播榜”分类在常规四类关键词里
            # 全部落空，只会写进 _classes_sa；轻量自愈必须像 routes_for_scope
            # 一样合并两份分类，否则永远建不出路由、独立库一直空。
            classes = list(self._classes.get(scope) or [])
            classes += [cl for cl in (self._classes_sa.get(scope) or [])
                        if all(cl.get("type_id") != x.get("type_id")
                               for x in classes)]
            if not classes:
                return False
            cats = CATS + [SHORT_CAT] + ([ADULT_CAT] if _adult_on() else [])
            for cat in cats:
                pc = providers.dduo_pagecount() if _is_dduo(src) else MAX_PAGES
                rs = [{"source_id": scope,
                       "type_id": cl["type_id"],
                       "type_name": cl["type_name"],
                       "pagecount": pc}
                      for cl in classes if cl.get("cat") == cat]
                if rs:
                    self._routes[self._scope_key(scope, cat)] = rs
                else:
                    self._routes.pop(self._scope_key(scope, cat), None)
        self._save_routes_state()
        return True

    def invalidate_scope(self, scope: str) -> None:
        """清掉单个独立库源的窗口/分页/深度缓存，强制按新路由重取。

        源站或分类表修复后，旧的空窗口/空分页会按 TTL 继续命中；部署等待
        与手动修复都必须先调用它，不能拿缓存当“已建库”。
        """
        prefix = f"{scope}:"
        with self._lock:
            for key in list(self._routes):
                if key.startswith(prefix):
                    self._routes.pop(key, None)
            for key in list(self._page_cache):
                if key and key[0] == scope:
                    self._page_cache.pop(key, None)
                    self._page_bytes -= self._page_sizes.pop(key, 0)
            if self._page_bytes < 0:
                self._page_bytes = 0
            for key in list(self._dense):
                if key.startswith(prefix):
                    self._drop_dense_key(key)
            for key in list(self._standalone_cache):
                if key and key[0] == scope:
                    self._standalone_cache.pop(key, None)
            _STANDALONE_STREAM.pop(scope, None)

    async def refresh_routes(self, sources: list[dict]) -> dict[str, Any]:
        # T4 浏览不是 CMS 深翻，绝不预展开云插件
        sources = [s for s in sources if s.get("kind") != "t4"]
        if self._refreshing:
            return self.status()
        self._refreshing = True
        self._prog_reset(len(sources))
        try:
            async with netutil.pooled_async_client(verify=False, timeout=HTTP_TIMEOUT) as client:
                async def _class_one(s):
                    try:
                        await self._load_source_classes(client, s)
                    except Exception:
                        pass
                    finally:
                        self._prog_step()
                # csp 源要起 Guard 引擎（共享 JVM 并发位），先跑 CMS/心魔这类
                # 轻量源，再给 csp 单独一段总时限：超时即放弃这一轮，绝不把
                # 建库拖成无限期，也不和用户搜索抢满引擎并发。
                _fast = [s for s in sources if not _is_guard_native_source(s)]
                _slow = [s for s in sources if _is_guard_native_source(s)]
                await asyncio.gather(*[_class_one(s) for s in _fast])
                if _slow:
                    try:
                        await asyncio.wait_for(
                            asyncio.gather(*[_class_one(s) for s in _slow],
                                           return_exceptions=True),
                            timeout=TVBOX_GUARD_BUDGET)
                    except Exception:
                        pass

            # 每个源每类先探测一个代表性叶子；首选超时/空时，回退探测该类下
            # 其它叶子，选能连通且页数最多的（部分私有源个别分类响应很慢）。
            # all_by_cat[(sid,cat)] = [cl,...]，首个为首选。
            all_by_cat: dict[tuple[str, str], list[dict]] = {}
            order: list[tuple[str, str]] = []
            for sid, classes in self._classes.items():
                per_cat: dict[str, list[dict]] = {}
                for cl in classes:
                    cat = cl.get("cat")
                    if cat:
                        per_cat.setdefault(cat, []).append(cl)
                for cat, cls in per_cat.items():
                    key = (sid, cat)
                    all_by_cat[key] = cls
                    order.append(key)
            probed: dict[tuple[str, str], dict] = {}

            async with netutil.pooled_async_client(verify=False, timeout=HTTP_TIMEOUT) as client:
                async def probe_one(sid, cat, cl):
                    source = self._source_by_id(sid)
                    if not source:
                        return None
                    try:
                        _lst, pc = await _fetch_category_page(
                            client, source, cl["type_id"], 1)
                    except Exception:
                        return None
                    if not _lst:
                        return None
                    return {"source_id": sid, "type_id": cl["type_id"],
                            "type_name": cl["type_name"],
                            "pagecount": int(pc or 0)}

                # 第一轮：每个 (源,类) 只探首选
                self._prog_stage("probe", len(order))

                async def _probe_first(i: int, sid: str, cat: str):
                    try:
                        return i, await probe_one(sid, cat, all_by_cat[(sid, cat)][0])
                    except Exception:
                        return i, None
                    finally:
                        self._prog_step()

                got = await asyncio.gather(
                    *[_probe_first(i, sid, cat)
                      for i, (sid, cat) in enumerate(order)])
                first: list = [None] * len(order)
                for i, res in got:
                    first[i] = res
                missing: list[tuple[str, str]] = []
                for (sid, cat), res in zip(order, first):
                    if isinstance(res, dict):
                        probed[(cat, sid)] = res
                    else:
                        missing.append((sid, cat))

                # 第二轮：对首轮失败/空的(源,类)，并发尝试其余叶子，取页数最多者
                async def rescue(sid, cat):
                    cls = all_by_cat[(sid, cat)][1:9]  # 最多再试 8 个叶子
                    if not cls:
                        return
                    res = await asyncio.gather(
                        *[probe_one(sid, cat, cl) for cl in cls],
                        return_exceptions=True)
                    ok = [r for r in res if isinstance(r, dict)]
                    if ok:
                        ok.sort(key=lambda r: -(r.get("pagecount") or 0))
                        probed[(cat, sid)] = ok[0]
                        # 记录备用叶子，供翻页超时/空页时同类并发竞速回退
                        self._fallbacks[(sid, cat)] = ok[1:7]
                if missing:
                    self._prog_stage("rescue", len(missing))

                    async def _rescue_counted(sid, cat):
                        try:
                            await rescue(sid, cat)
                        finally:
                            self._prog_step()

                    await asyncio.gather(*[_rescue_counted(s, c)
                                           for s, c in missing])

            def routes_for_scope(scope: str) -> dict[str, list[dict]]:
                out: dict[str, list[dict]] = {}
                # 扩展分类只可能出现在单源作用域（该源显式授权），永不进聚合
                # 单源作用域额外收录「短剧类」（短剧/漫剧/AI 剧/热播榜），
                # 只在该源自己的独立库里出现，不参与跨源聚合。
                cats = (CATS if scope == AGG_SCOPE
                        else CATS + [SHORT_CAT]
                        + ([ADULT_CAT] if _adult_on() else []))
                for cat in cats:
                    if scope == AGG_SCOPE:
                        # 扩展源只进自己的独立库。即使它提供普通分类，也绝不
                        # 参与跨源聚合，避免授权范围从独立库扩大到海量四库。
                        # drpy 源（规则脚本）只在自身独立库出现：分类页需逐条补
                        # 详情、延迟高，混进海量四库会拖慢聚合页并抢占 sidecar。
                        rs = [probed[(cat, sid)] for (c2, sid) in probed
                              if c2 == cat and not (
                                  self._source_by_id(sid) or {}).get("adult")
                              and not (self._source_by_id(sid) or {}).get("drpy")]
                        rs.sort(key=lambda r: -(r.get("pagecount") or 0))
                        # 聚合：首选最深的源，并附带其余可深翻源做回退
                        out[cat] = rs
                    else:
                        # 单源独立库：不依赖建库探测是否成功——直接纳入该类下
                        # 全部叶子（探测到页数的排前面，未探测到的用 MAX_PAGES
                        # 兜底），取页时并发抓取合并、天然容错慢/超时叶子。
                        by_id = {}
                        seed = []
                        hit = probed.get((cat, scope))
                        if hit:
                            seed.append(hit)
                        seed.extend(self._fallbacks.get((scope, cat), []))
                        for r in seed:
                            by_id[r["type_id"]] = r
                        for cl in (self._classes.get(scope, [])
                                   + self._classes_sa.get(scope, [])):
                            if cl.get("cat") == cat and cl["type_id"] not in by_id:
                                by_id[cl["type_id"]] = {
                                    "source_id": scope,
                                    "type_id": cl["type_id"],
                                    "type_name": cl["type_name"],
                                    "pagecount": MAX_PAGES}
                        rs = list(by_id.values())
                        # 展示口径限定的叶子：例如独播库剧集只走「连续剧」
                        # 总类，避免陆剧/日韩/台泰四个叶子各翻一遍。
                        keep_ids = (_scope_filter(self._source_by_id(scope))
                                    .get("routes") or {}).get(cat)
                        if keep_ids:
                            keep = {str(x) for x in keep_ids}
                            rs = [r for r in rs
                                  if str(r.get("type_id")) in keep]
                        rs.sort(key=lambda r: -(r.get("pagecount") or 0))
                        out[cat] = rs
                return out

            new_routes: dict[str, list[dict]] = {}
            agg = routes_for_scope(AGG_SCOPE)
            for cat, rs in agg.items():
                new_routes[self._scope_key(AGG_SCOPE, cat)] = rs
            for sid in self.standalone_scopes():
                for cat, rs in routes_for_scope(sid).items():
                    if rs:
                        new_routes[self._scope_key(sid, cat)] = rs
            # 一级细分类目录：源自带叶子分类跨源归一聚合（复用已加载 _classes，
            # 不新增探测）。pagecount 沿用 coarse 探测结果（同 type_id），其余
            # MAX_PAGES 兜底；取页/翻页/缓存全部复用现有 (scope,cat) 机制。
            # 建库/探测阶段会产生大量临时对象；主动做一次内存检查，别等
            # 看门狗下一轮（10s）才裁剪缓存，降低刷新期间的瞬时峰值。
            try:
                import memguard as _memguard
                _memguard.check_now()
            except Exception:
                pass
            fine: dict[str, list[dict]] = {}
            fine_meta: dict[str, dict] = {}
            pc_by_tid = {(sid, str(r["type_id"])): int(r.get("pagecount") or 0)
                         for (c2, sid), r in probed.items()}
            for sid, classes in self._classes.items():
                if (self._source_by_id(sid) or {}).get("adult"):
                    continue  # 扩展授权源只进独立库，绝不进聚合细分类
                for cl in classes:
                    ccat = cl.get("cat")
                    if ccat not in CATS:
                        # 伦理片仅在管理台开关打开时进一级目录（归电影大类展示）。
                        if ccat != "ethics" or not _ethics_on():
                            continue
                        ccat = "movie"
                    fk = fine_key(cl.get("type_name"))
                    # 父级大类名（电影/连续剧/综艺/动漫）不是子分类，跳过，
                    # 否则库内会出现「电影」套「电影」的自指目录卡。
                    if not fk or fk in _FINE_PARENT_NAMES:
                        continue
                    meta = fine_meta.setdefault(
                        fk, {"title": cl["type_name"], "cat": ccat,
                             "sources": set()})
                    meta["sources"].add(sid)
                    rs = fine.setdefault(fk, [])
                    tid = str(cl["type_id"])
                    if any(r["source_id"] == sid and str(r["type_id"]) == tid
                           for r in rs):
                        continue
                    rs.append({"source_id": sid, "type_id": cl["type_id"],
                               "type_name": cl["type_name"],
                               "pagecount": pc_by_tid.get((sid, tid), MAX_PAGES)})
            ok_sources = {sid for (_c, sid), r in probed.items()
                          if int((r or {}).get("pagecount") or 0) > 0}
            for fk, rs in fine.items():
                rs.sort(key=lambda r: (
                    0 if r["source_id"] in ok_sources else 1,
                    -int(r.get("pagecount") or 0)))
                new_routes[self._scope_key(AGG_SCOPE, fk)] = rs
            for m in fine_meta.values():
                m["sources"] = len(m["sources"])
            if not fine and self._fine_meta:
                # 源全失败的一轮刷新不得抹掉既有分类/路由：保留上一份快照，
                # 否则冷启动或网络抖动时分类目录整段消失（beta.17 式空壳）。
                fine_meta = {k: dict(v) for k, v in self._fine_meta.items()}
                for k, v in self._routes.items():
                    if k.startswith(AGG_SCOPE + ":") and k not in new_routes:
                        new_routes[k] = v
            has_new_routes = any(new_routes.values())
            if not has_new_routes and any(self._routes.values()):
                # 完全没有新路由（源站全挂/无源）时保留上一份可用快照，
                # 不能把能播的旧目录清空。
                new_routes = dict(self._routes)
                fine_meta = {k: dict(v) for k, v in self._fine_meta.items()}
                has_new_routes = True
            with self._lock:
                self._fine_dead.clear()
                self._fine_dead_ts.clear()
                self._fine_empty.clear()
                self._fine_meta = fine_meta
                # 清理已不再需要的作用域缓冲
                valid_keys = set(new_routes.keys())
                self._routes = new_routes
                for d in (self._seen_guids, self._dense, self._scanned_page):
                    for k in list(d.keys()):
                        if k not in valid_keys:
                            d.pop(k, None)
                for k in list(self._dense_done):
                    if k not in valid_keys:
                        self._dense_done.discard(k)
                if has_new_routes:
                    self._updated = time.time()
            # 快照必须在路由提交之后落盘（否则冷启动 routes 为空→beta.17 式空壳），
            # 但磁盘 IO 移到锁外：_save_fine_meta 内部自取锁内快照，不阻塞事件循环。
            if has_new_routes:
                self._save_fine_meta()
            # 独立库路由（单源 scope）不写进 fine_meta（那里只存聚合细分类），
            # 必须随全量刷新一起落盘 catalog_routes.json；否则清缓存/换机后
            # 重启只剩聚合路由，所有 standalone 库根一律 total=0（黄果这类
            # 无人点“修复”的库会一直空）。_save_routes_state 内部自带锁快照。
            if has_new_routes:
                self._save_routes_state()
            # 路由已提交=建库成功：标记完成并清掉上一次残留的“超时/取消”错误，
            # 否则管理台即使 done=total 也一直显示“建库未完成”。
            if has_new_routes:
                self._prog_done_stage(
                    sum(1 for c in CATS
                        if self._routes.get(self._scope_key(AGG_SCOPE, c))))
                try:
                    _bg_task(self._prewarm_fine())
                except Exception:
                    pass
                warm_scopes = [sid for sid in self.standalone_scopes()
                               if any(self.available(c, sid)
                                      for c in self._standalone_pool(
                                          self._source_by_id(sid)))]
                for sid in warm_scopes:
                    _bg_task(self.warm_standalone(sid))
            else:
                # 无源/源全失败时不能显示“分类就绪 0/24”，否则用户只会看到
                # 永远建不完的库；明确提示添加/启用资源站，且不更新 _updated，
                # 下次启动/刷新会继续重试。
                self._prog_done_stage(0)
                self._prog_fail("未获取到可用分类：请添加或启用资源站")
        finally:
            with self._lock:
                self._refreshing = False
                if self._refresh_started:
                    _now = time.time()
                    if self._refresh_finished and not self._refresh_error:
                        self._refresh_last_secs = max(
                            0.0, _now - self._refresh_started)
                        self._refresh_last_end = _now
                    elif not self._refresh_error:
                        self._refresh_error = "建库未完成（超时或被取消）"
                self._refresh_phase = ""
        return self.status()

    async def _load_source_classes(self, client: httpx.AsyncClient, source: dict):
        failed = False
        try:
            cls = await _fetch_class_list(client, source)
        except Exception:
            cls = []
            failed = True
        # 只取叶子子类：苹果CMS 的父类（电影片/连续剧…）不聚合子类、只有零星条目，
        # 真正可深翻的是动作片/国产剧这类子分类。
        parent_ids = {str(x.get("type_id")) for x in cls}
        pids_with_child = {str(x.get("type_pid") or "0") for x in cls
                           if str(x.get("type_pid") or "0") not in ("", "0")}
        # XML 回退拿不到 type_id_1 时的兜底：源同时提供细分类时，总类
        # （电影片/连续剧/综艺片/动漫片）只是聚合页，不单独成路由。
        _names_by_cat: dict[str, list[str]] = {}
        for x in cls:
            _c = classify_source_class(str(x.get("type_name") or ""),
                                       bool(source.get("adult")))
            if _c and str(x.get("type_name") or "") not in _GENERIC_PARENT:
                _names_by_cat.setdefault(_c, []).append(str(x.get("type_name") or ""))
        norm = []
        adult_allowed = bool(source.get("adult"))
        for x in cls:
            try:
                tid = x.get("type_id")
                pid = str(x.get("type_pid") or "0")
                name = str(x.get("type_name") or "")
                cat = classify_source_class(name, adult_allowed)
                is_leaf = pid != "0" or str(tid) not in pids_with_child
                if tid is None or not is_leaf:
                    continue
                if cat == SHORT_CAT:
                    continue  # 短剧类只走 _classes_sa
                if cat is None:
                    # 伦理片：默认不入库；管理台开关打开后才进一级细分类目录。
                    # 硬红线（未成年/非自愿）任何开关都不放行。
                    if "伦理" in name and _is_adult_category(name) \
                            and not is_redline(name):
                        cat = "ethics"
                    else:
                        continue
                norm.append({"type_id": tid, "type_name": name,
                             "type_pid": pid, "cat": cat})
            except Exception:
                continue
        sa: list[dict] = []
        # 短剧/漫剧/AI剧/热播榜只属于该源独立库：即便 classify_source_class 因
        # 短剧关键词给了 SHORT_CAT，也要落到 _classes_sa（不进常规 _classes，
        # 否则聚合四库会泄漏）。常规四类全空时再按 classify_standalone 兜底。
        for x in cls:
            try:
                tid = x.get("type_id")
                pid = str(x.get("type_pid") or "0")
                name = str(x.get("type_name") or "")
                cat = classify_standalone(name)
                if tid is None or cat is None:
                    continue
                is_leaf = pid != "0" or str(tid) not in pids_with_child
                if not is_leaf:
                    continue
                sa.append({"type_id": tid, "type_name": name,
                           "type_pid": pid, "cat": cat})
            except Exception:
                continue
        with self._lock:
            sid = source["id"]
            # 单次列表抖动（异常/空返回）不得抹掉既有分类：保留旧快照，等下一轮
            # 成功刷新再覆盖。否则 sa-only 独立库源一次超时→_classes_sa=[]→
            # routes/dense 被清→6h 空库（AGG 空刷新守卫不覆盖 sid 键）。
            if (failed or not cls) and (self._classes.get(sid)
                                        or self._classes_sa.get(sid)):
                return
            self._classes[sid] = norm
            self._classes_sa[sid] = sa

    def _source_by_id(self, sid: str) -> dict | None:
        try:
            from config import config
            return next((s for s in config.all_sources() if s["id"] == sid), None)
        except Exception:
            return None

    def _live_routes(self, scope: str, cat: str) -> list[dict]:
        """读取路由时按【当前】配置做一次过滤（自愈，不等 6h 重建）。

        历史快照 routes.json/fine_meta.json 里可能残留「当时还没勾选 18+」
        的资源站路由，或残留成人分类（里番/伦理片）。重启后若路由仍在刷新
        周期内，旧实现会照单全收，表现为：把源改成独立库、关了扩展分类，
        海量四库仍然混进成人片，且要等一整轮重建才消失。
        这里在读取口统一裁决——成人源/drpy 源永不进跨源聚合，成人分类在
        开关关闭时整条路由不可见。写路径（refresh）逻辑保持不变。
        """
        with self._lock:
            routes = list(self._routes.get(self._scope_key(scope, cat)) or [])
        if scope != AGG_SCOPE or not routes:
            return routes
        if _is_adult_category(self._fine_title_locked(cat)) and not _adult_on():
            return []
        out = []
        for r in routes:
            src = self._source_by_id(r.get("source_id")) or {}
            if src.get("adult") or src.get("drpy"):
                continue
            out.append(r)
        return out

    def _fine_title_locked(self, cat: str) -> str:
        """分类显示名：细分类取元数据标题，粗分类直接就是名字（需在锁内调用）。"""
        if cat in CATS or cat in (SHORT_CAT, ADULT_CAT):
            return cat
        with self._lock:
            return (self._fine_meta.get(cat) or {}).get("title") or cat

    # ---- 建库进度（只读快照，供管理台展示“还需多久”） ----
    # 单次建库整体受调用侧 wait_for 的 90 秒硬超时约束，ETA 以此为上限。
    _REFRESH_BUDGET_SEC = 90
    _STAGES = {"classify": (0, 18, "读取分类"),
               "probe": (18, 72, "探测分类页"),
               "rescue": (72, 90, "补探慢源"),
               "save": (90, 100, "写入路由")}

    def _prog_reset(self, total: int) -> None:
        with self._lock:
            now = time.time()
            self._refresh_started = now
            self._refresh_phase = "classify"
            self._refresh_done = 0
            self._refresh_total = max(1, int(total))
            self._refresh_ok_cats = 0
            self._refresh_error = ""
            self._refresh_finished = False

    def _prog_stage(self, phase: str, total: int) -> None:
        with self._lock:
            self._refresh_phase = phase
            self._refresh_done = 0
            self._refresh_total = max(1, int(total))

    def _prog_step(self, n: int = 1) -> None:
        with self._lock:
            self._refresh_done = min(self._refresh_total,
                                     self._refresh_done + max(0, int(n)))

    def _prog_done_stage(self, ok_cats: int = 0) -> None:
        with self._lock:
            self._refresh_phase = "save"
            self._refresh_done = self._refresh_total = 1
            self._refresh_ok_cats = int(ok_cats)
            self._refresh_error = ""
            self._refresh_finished = True

    def _prog_fail(self, msg: str) -> None:
        with self._lock:
            self._refresh_error = str(msg)[:80]

    def refresh_progress(self) -> dict[str, Any]:
        """建库进度快照：百分比 + 预计剩余秒数（eta=-1 表示暂无法估算）。"""
        with self._lock:
            refreshing = bool(self._refreshing)
            phase = self._refresh_phase if refreshing else ""
            done, total = self._refresh_done, self._refresh_total
            started, last_end = self._refresh_started, self._refresh_last_end
            last_secs = self._refresh_last_secs
            ok_cats = self._refresh_ok_cats
            err = self._refresh_error
        now = time.time()
        lo, hi, label = self._STAGES.get(phase, (0, 0, ""))
        if refreshing and not phase:
            pct = 0
        elif refreshing:
            inner = (done / total) if total else 0.0
            pct = int(max(0, min(99, round(lo + (hi - lo) * inner))))
        else:
            pct = 100
        elapsed = int(max(0, now - started)) if (refreshing and started) else 0
        eta = -1
        if refreshing:
            if pct >= 8:
                eta = int(max(3, elapsed * (100 - pct) / max(1, pct)))
            elif last_secs:
                eta = int(max(3, last_secs - elapsed))
            else:
                # 首次建库没有历史样本：按 90 秒预算倒计时，避免一开始就“卡住”
                eta = int(max(3, self._REFRESH_BUDGET_SEC - elapsed))
            if last_secs:
                eta = min(eta, int(max(5, last_secs * 1.5)))
            # 建库整体受 90 秒硬超时约束（调用侧 wait_for），剩余时间不应超过它
            eta = min(eta, self._REFRESH_BUDGET_SEC)
        return {"refreshing": refreshing, "phase": phase,
                "phase_label": label, "done": int(done), "total": int(total),
                "pct": pct, "started_at": int(started or 0),
                "elapsed": elapsed, "eta": eta,
                "last_finished_at": int(last_end or 0),
                "last_duration": int(last_secs or 0),
                "ok_cats": int(ok_cats), "cat_total": len(CATALOG_CATEGORIES),
                "error": "" if refreshing else err}

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "updated_at": int(self._updated),
                "refresh": self.refresh_progress(),
                "categories": {
                    cat: {
                        "routes": len(self._routes.get(
                            self._scope_key(AGG_SCOPE, cat), [])),
                        "source": (self._routes.get(
                            self._scope_key(AGG_SCOPE, cat)) or [{}])[0].get("source_id", ""),
                        "type_name": (self._routes.get(
                            self._scope_key(AGG_SCOPE, cat)) or [{}])[0].get("type_name", ""),
                        "pagecount": min(int((self._routes.get(
                            self._scope_key(AGG_SCOPE, cat)) or [{}])[0]
                            .get("pagecount") or 0), MAX_PAGES),
                    } for cat, _, _ in CATALOG_CATEGORIES},
            }

    def available(self, cat: str, scope: str = AGG_SCOPE) -> bool:
        with self._lock:
            # 仍在 dead 里就不可用（判死过期不等于自动放出：先由后台复探确认
            # 真的拿到内容再复活，见 schedule_fine_recheck）。
            if scope == AGG_SCOPE and cat in self._fine_dead:
                return False
        return bool(self._live_routes(scope, cat))

    def _note_fine_result(self, cat: str, briefs: list) -> None:
        """首页连续三次为空才隐藏该细分类：一次慢源抖动不误删目录。

        恢复规则同样保守：任何一次非空首页都会清空计数并复活分类。此前这里是
        「一次为空即隐藏」，源站抖动/服务重启窗口会把整批分类写进 dead 快照，
        之后因为卡片已隐藏、再没人访问，永远等不到复活——线上表现为一级目录的
        视频分类目录整批消失。改成三次连续为空 + 重启不继承 dead 才安全。
        """
        if cat not in self._fine_meta:
            return
        changed = False
        with self._lock:
            routes = self._routes.get(self._scope_key(AGG_SCOPE, cat)) or []
            # 首页已经过 4+4 条路由竞速与两轮回退，仍为空基本等同于该入口
            # 当前无内容；但单次为空也可能只是源站抖动，故要求连续三次。
            # 恢复：任何一次非空首页立即复活，分类路由刷新（6h）也会清空 dead。
            strikes = 3
            if briefs:
                self._fine_empty.pop(cat, None)
                if cat in self._fine_dead:
                    self._fine_dead.discard(cat)
                    self._fine_dead_ts.pop(cat, None)
                    changed = True
            else:
                n = self._fine_empty.get(cat, 0) + 1
                self._fine_empty[cat] = n
                if n >= strikes and cat not in self._fine_dead:
                    self._fine_dead.add(cat)
                    self._fine_dead_ts[cat] = time.time()
                    changed = True
        if changed:
            self._persist_fine()

    def _persist_fine(self) -> None:
        """把 fine_meta 变更落盘：无事件循环时同步写，否则丢后台线程。"""
        # 没有运行中的事件循环时先建协程会得到 "never awaited" 警告，
        # 这里先探测 loop 再决定后台线程落盘还是同步落盘。
        try:
            import asyncio
            asyncio.get_running_loop()
        except RuntimeError:
            try:
                self._save_fine_meta()
            except Exception:
                pass
        else:
            try:
                _bg_task(asyncio.to_thread(self._save_fine_meta))
            except Exception:
                pass

    # 重启后继承「死分类」的时长：足够跨过一次重启/升级，又不至于让一次
    # 网络抖动永久藏掉目录；路由重建（6h 或手动重建）会无论时长一起清空。
    _FINE_DEAD_KEEP = 2 * 3600.0
    # 判死在内存里的有效期：过期的判死自动允许再探一次首页，避免「隐藏后
    # 再没人访问 → 永远等不到复活」。30 分钟足够挡掉源站抖动，又不至于让
    # 恢复的源长时间不可见。
    _FINE_DEAD_RETRY = 30 * 60.0

    def _fine_dead_active(self, cat: str) -> bool:
        """该细分类当前是否仍处于「判死」状态（超过重试窗口即视为可再探）。

        调用方须已持有 self._lock（本方法只读内存，不加锁）。
        """
        if cat not in self._fine_dead:
            return False
        ts = self._fine_dead_ts.get(cat)
        if not ts:
            return True
        return (time.time() - float(ts)) < self._FINE_DEAD_RETRY

    def _note_fine_hard(self, cat: str, reason: str = "") -> None:
        """整类路由全部抛异常时立刻隐藏，不必等连续三次空页。

        空页可能是源站“确实没有这个分类”，需要三次确认；而所有路由都
        exception 说明这些源此刻都不可用（引擎 NPE、站点挡 UA、超时），
        再让用户点进去看空白就没有意义。任何一次非空首页都会复活它。
        """
        if cat not in self._fine_meta:
            return
        with self._lock:
            # 已在 dead 里也要刷新时刻：判死过期后由后台复探再次确认「仍为空」
            # 时，必须把窗口续上，否则卡片会每 30 分钟闪一次。
            self._fine_dead.add(cat)
            self._fine_dead_ts[cat] = time.time()
            self._fine_empty.pop(cat, None)
        try:
            _log.info("fine category dead cat=%s reason=%s", cat, reason)
        except Exception:  # noqa: BLE001
            pass
        self._persist_fine()

    def schedule_fine_recheck(self, limit: int = 2) -> int:
        """对「判死已过期」的细分类后台各复探一次首页（有界、单飞、非阻塞）。

        判死过期后若直接把卡片放回目录，用户点进去可能仍是空白，表现为卡片
        忽隐忽现。这里先在后台探一次：拿到内容就复活并清掉首页空缓存，仍然
        为空就把判死窗口续上——目录里始终只有真正有内容的分类。
        """
        try:
            with self._lock:
                cands = [c for c in self._fine_dead
                         if c in self._fine_meta
                         and not self._fine_dead_active(c)]
        except Exception:  # noqa: BLE001
            return 0
        if not cands:
            return 0
        cur = self._fine_recheck_task
        if cur is not None and not cur.done():
            return 0
        cands = cands[:max(1, int(limit))]
        try:
            self._fine_recheck_task = _bg_task(self._fine_recheck_job(cands))
        except RuntimeError:  # 无运行循环（同步调用）：不探测
            return 0
        return len(cands)

    async def _fine_recheck_job(self, cats: list[str]) -> None:
        for cat in cats:
            try:
                briefs = await self._load_page(AGG_SCOPE, cat, 1)
                self._note_fine_result(cat, briefs)
                if briefs:
                    # 复活后清掉首页空快照，避免目录里已回来了、点进去仍空白。
                    with self._lock:
                        self._page_cache.pop((AGG_SCOPE, cat, 1), None)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                continue

    def fine_categories(self) -> list[dict]:
        """一级细分类目录（跨源归一）：key/title/粗类/源数/估算总量，按粗类序+总量降序。"""
        with self._lock:
            out = []
            for fk, m in self._fine_meta.items():
                if fk in self._fine_dead:
                    continue
                # 伦理片开关关闭后，历史快照里的韩国伦理/日本伦理等分类卡
                # 必须一起隐藏（否则关掉开关仍能看到空目录）。
                if m["cat"] == "movie" and _is_adult_category(m["title"]) \
                        and not _ethics_on():
                    continue
                if not self._live_routes(AGG_SCOPE, fk):
                    continue
                out.append({"key": fk, "title": m["title"], "cat": m["cat"],
                            "sources": m["sources"], "total": self.total(fk)})
            order = {c: i for i, c in enumerate(CATS)}
            out.sort(key=lambda d: (order.get(d["cat"], 9), -d["total"]))
            return out

    def fine_title(self, key: str) -> str:
        with self._lock:
            return (self._fine_meta.get(key) or {}).get("title") or key

    def fine_coarse(self, key: str) -> str:
        with self._lock:
            return (self._fine_meta.get(key) or {}).get("cat") or "movie"

    def find_brief_by_guid(self, guid: str) -> dict | None:
        """纯本地、零网络：在已缓存的密集列表/分页里按 guid 反查目录片 brief。

        供二级线路墙对“海量库冷片”（非 chart、尚未 remember 进 store）按需
        落库使用；找不到返回 None（调用方再走搜索绑定或返回空）。"""
        if not guid:
            return None
        with self._lock:
            for briefs in list(self._dense.values()):
                for b in briefs:
                    if b.get("guid") == guid:
                        return b
            for _ts, briefs, _ttl in list(self._page_cache.values()):
                for b in briefs:
                    if b.get("guid") == guid:
                        return b
            # 独立媒体库（红果 Web 容器等）窗口缓存：其 brief 带 lines/集列表，
            # 不扫这里会让 _play_brief 只剩 folders 快照（lines 空）→
            # play/info 合成 Episode 跳过 → 5000、选集/连播断链。
            for _ts, briefs, _tot in list(self._standalone_cache.values()):
                for b in briefs:
                    if b.get("guid") == guid:
                        return b
        return None

    def search_by_initials(self, prefix: str, limit: int = 12) -> list[dict]:
        """按中文片名拼音首字母前缀检索已缓存片库（TV 端首字母搜索）。"""
        key = str(prefix or "").strip().lower()
        if not re.fullmatch(r"[a-z]{2,12}", key):
            return []
        try:
            import pinyin_initials
        except Exception:
            return []
        with self._lock:
            rows: list[dict] = []
            for briefs in list(self._dense.values()):
                if isinstance(briefs, list):
                    rows.extend(briefs)
            for _ts, briefs, _ttl in list(self._page_cache.values()):
                if isinstance(briefs, list):
                    rows.extend(briefs)
            for _ts, briefs, _tot in list(self._standalone_cache.values()):
                if isinstance(briefs, list):
                    rows.extend(briefs)
        best: dict[str, tuple[str, dict]] = {}
        adult_off = not _adult_on()
        for b in rows:
            if not isinstance(b, dict):
                continue
            guid = str(b.get("guid") or "")
            title = str(b.get("title") or "")
            if not guid or not title or guid in best or not b.get("lines"):
                continue
            if is_redline(title, str(b.get("remarks") or "")):
                continue
            cat = str(b.get("catalog_cat") or b.get("type_name") or "")
            if adult_off and _is_adult_category(cat):
                continue
            ini = pinyin_initials.initials(title)
            if not ini or not ini.startswith(key):
                continue
            best[guid] = (ini, b)

        def _year(b: dict) -> int:
            m = re.match(r"(19|20)\d{2}", str(b.get("year") or ""))
            return int(m.group(0)) if m else 0

        ordered = sorted(best.values(), key=lambda pair: (
            0 if pair[0] == key else 1,
            -_year(pair[1]),
            len(str(pair[1].get("title") or "")),
            str(pair[1].get("title") or ""),
            str(pair[1].get("guid") or ""),
        ))
        n = max(1, int(limit or 12))
        return [dict(b) for _ini, b in ordered[:n]]

    def pagecount(self, cat: str, scope: str = AGG_SCOPE) -> int:
        routes = self._live_routes(scope, cat)
        if not routes:
            return 0
        return min(int(routes[0].get("pagecount") or 0), MAX_PAGES)

    def total(self, cat: str, scope: str = AGG_SCOPE) -> int:
        # 独立库：卡片/库根节点显示的总条数必须和库内真实可翻条数一致，
        # 不能拿固定条数或哨兵页数（250 页 × 20 条 = 5000）虚报。
        if scope != AGG_SCOPE:
            src = self._source_by_id(scope)
            pool = self._standalone_pool(src)
            cats = [c for c in self._filter_pool(scope, pool)
                    if self.available(c, scope)]
            if not cats or cat not in cats:
                return 0
            eff = self._standalone_eff_total(scope, cats)
            if not eff:
                return 0
            base, rem = divmod(int(eff), len(cats))
            return base + (1 if cats.index(cat) < rem else 0)
        # 用规范源页数估算 total；最后一页条数未知，前端以空页自然停止。
        return self.pagecount(cat, scope) * PAGE_SIZE

    def _standalone_eff_total(self, scope: str, cats: list[str]) -> int:
        """独立库对外总条数：固定条数是上限，永远不超过已确认的真实条数。

        注意：只有“确认翻到源站末页”（exhausted）时才允许收敛成真实条数。
        绝不能拿单次 pagecount 估算去压固定条数——源站 pagecount 会抖、
        分类可用数也会变，2 类×50页×20=2000、3 类=3000，用户看到的就是
        固定条数在 2000/3000 之间随机跳。
        """
        fixed = _standalone_fixed_total()
        if fixed:
            total = min(int(fixed), STANDALONE_MAX)
            st = _STANDALONE_STREAM.get(scope) or {}
            if st.get("exhausted") or not st.get("rot"):
                n = max(len(st.get("items") or []), int(st.get("n_hi") or 0))
                if n:
                    total = min(total, n)
            return int(total)
        cap = self._standalone_true_total(scope, cats)
        if cap is not None:
            return int(cap)
        return self._standalone_est_total(scope, cats)

    def _standalone_est_total(self, scope: str, cats: list[str]) -> int:
        """未确认到底时的保守估算：可信页数优先，否则“已抓条数 + 各类一页”。

        多多影视的 pagecount 是站点写死的 50，不是真实尾页，必须排除，
        否则会给出 50×20×类数 的假总数。
        """
        st = _STANDALONE_STREAM.get(scope) or {}
        items = max(len(st.get("items") or []), int(st.get("n_hi") or 0))
        src = self._source_by_id(scope) or {}
        if cats and not _is_dduo(src):
            pcs = [self.pagecount(c, scope) for c in cats]
            if all(0 < p < MAX_PAGES for p in pcs):
                return int(min(max(sum(pcs) * PAGE_SIZE, items), STANDALONE_MAX))
        rot = len(st.get("rot") or cats) or len(cats) or 1
        return int(min(max(items + rot * PAGE_SIZE, PAGE_SIZE), STANDALONE_MAX))

    def _cat_drained(self, scope: str, cat: str, cur: dict) -> bool:
        """该大类源站分页是否已翻到底，且交错流已把这批条目全部消费。"""
        sk = self._scope_key(scope, cat)
        if sk not in self._dense_done:
            return False
        return int((cur or {}).get(cat) or 0) >= len(self._dense.get(sk) or [])

    def _standalone_true_total(self, scope: str, cats: list[str],
                               st: dict | None = None) -> int | None:
        """独立库真实可翻条数；返回 None 表示无法判断（源站无可信页数）。

        固定条数只是“上限”，绝不能用来虚报：能确认到底给精确值，
        页数可信时给页数估算，两者都没有就返回 None，由调用方保留原值。
        """
        st = st if st is not None else _STANDALONE_STREAM.get(scope)
        if st and st.get("exhausted"):
            if st.get("items"):
                return len(st["items"])
            # 空库却被标成“到底”几乎都是抓取异常留下的死状态：不给 0，
            # 放行让 _standalone_extend 走自愈重试（否则窗口永远返回空页）。
        # 注意：这里曾按 idle（连续请求无新增）收敛成“已抓条数”，但用户反复
        # 打开同一页时并无抓取动作，也会被算成 idle，结果是设定的固定条数
        # （如 2000）被越压越小。现在只信“真的翻到末页”这一个依据。
        if not cats:
            return 0
        pcs = [self.pagecount(c, scope) for c in cats]
        trusted = [p for p in pcs if 0 < p < MAX_PAGES]
        if trusted and len(trusted) == len(pcs) \
                and not _is_dduo(self._source_by_id(scope) or {}):
            est = sum(trusted) * PAGE_SIZE
            if st and st.get("items"):
                est = max(est, len(st["items"]))
            # 源站 pagecount 会抖：同一库这次报 500 页、下次报 20 页，
            # 单次估算直接当总数会让媒体库数字忽大忽小、越打开越少。
            # 记住历史最高可信估算 cap_hi，只在“确认翻到底”时才允许下调
            # （enhausted 分支在上面已提前返回真实条数）。
            _st = st if st is not None else _STANDALONE_STREAM.get(scope)
            if _st is not None:
                hi = int(_st.get("cap_hi") or 0)
                if est >= hi:
                    _st["cap_hi"] = est
                else:
                    est = max(hi, len(_st.get("items") or []))
            return est
        if st and st.get("items") and all(
                self._cat_drained(scope, c, st.get("cur") or {}) for c in cats):
            return len(st["items"])
        return None

    def routes_stale(self, ignore_grace: bool = False) -> bool:
        if not self._updated:
            return True
        # 启动宽限期：升级/重启后即便路由已过期，也先让旧路由顶上，
        # 不在请求路径里触发全量重探，等后台定时任务接管。
        if (not ignore_grace and self._routes
                and time.time() - BOOT_TS < BOOT_GRACE):
            return False
        return (time.time() - self._updated) >= CLASS_REFRESH

    def has_routes(self) -> bool:
        """是否已有可用路由（升级/重启后从 state 恢复也算）。"""
        with self._lock:
            return bool(self._routes)

    # -------------------------------------------------- 页级抓取
    async def _extend_dense(self, scope: str, cat: str, need_count: int) -> int:
        """顺序翻页直到去重后的累计条目数达到 need_count（或翻到该源末页）。"""
        sk = self._scope_key(scope, cat)
        pc = self.pagecount(cat, scope)
        seen = self._seen_guids.setdefault(sk, set())
        dense = self._dense.setdefault(sk, [])
        # 旧版遗留的自愈：历史 state 里 `scanned` 可能被并发预取顶到末页，
        # 而 dense 只有几十/几百条。此时从 scanned+1 开始翻永远拿空页，
        # 必须按 dense 实际长度回退游标。
        _pg0 = int(self._scanned_page.get(sk, 0) or 0)
        if _pg0 and len(dense) < _pg0 * PAGE_SIZE * 0.5:
            _pg0 = max(0, len(dense) // max(1, PAGE_SIZE))
            self._scanned_page[sk] = _pg0
        pg = _pg0 + 1
        empty_streak = 0
        _before = len(dense)
        # 批宽3并发翻页（get_page 单飞/缓存复用）：22条首窗常需2页，
        # 串行两次跨源竞速=1.5~2s，并发后≈单页耗时。
        while len(dense) < need_count and pg <= pc:
            batch = list(range(pg, min(pg + 3, pc + 1)))
            pages = await asyncio.gather(
                *[self.get_page(cat, p, scope) for p in batch],
                return_exceptions=True)
            hole_pg = 0
            for p, rows in zip(batch, pages):
                if isinstance(rows, Exception):
                    rows = []
                if not rows:
                    # 批内空页/异常页：scanned 只推进到连续成功末页，且不再收
                    # 其后页的行——否则空洞被 scanned 标记跳过→永久缺页。
                    hole_pg = p
                    break
                for b in rows:
                    gid = b.get("guid")
                    if gid in seen:
                        continue
                    seen.add(gid); dense.append(b)
                self._scanned_page[sk] = p
            if hole_pg:
                # 从空洞页重试（空页短缓存 EMPTY_TTL，重试多为缓存命中）；
                # 连续 3 批空才停止，容忍慢源偶发抖动。
                empty_streak += 1
                if empty_streak >= 3:
                    break
                pg = hole_pg
                continue
            empty_streak = 0
            pg = batch[-1] + 1
        self._dense_count[sk] = len(dense)
        if len(dense) > _before:
            added = sum(_brief_bytes(b) for b in dense[_before:])
            self._dense_bytes[sk] = self._dense_bytes.get(sk, 0) + added
            self._dense_total += added
        self._dense_lru[sk] = time.monotonic()
        self._dense_lru.move_to_end(sk)
        self._trim_dense(keep=sk)
        self._schedule_dense_save()
        return len(dense)

    async def get_window(self, cat: str, offset: int, limit: int,
                         scope: str = AGG_SCOPE) -> list[dict]:
        """按“去重后的全局偏移”取一窗 brief，自动顺序跨 CMS 页，密集无重复。"""
        offset = max(0, int(offset))
        # 上限放到 300：移动端细分类首屏一次给一大窗（#127，App 不翻页），
        # 普通调用方仍按自己的 page_size（≤100）请求，行为不变。
        limit = max(1, min(int(limit), 300))
        sk = self._scope_key(scope, cat)
        dense = self._dense.setdefault(sk, [])
        if len(dense) < offset + limit:
            await self._extend_dense(scope, cat, offset + limit)
        if sk in self._dense_lru:
            self._dense_lru.move_to_end(sk)
        # 深翻预取：分页是「逐页往后滑」的，本页交付时就把后面几页备进密集
        # 缓冲，下一屏不必再在请求线程里跨源翻页（实测未预取时第 9 页冷启
        # 3.2s，预取命中后 0.02s）。目标按绝对条数去重，且不超过源站总页数，
        # 后台单飞、失败静默，不改变本页等待语义。
        try:
            _look = offset + limit * 4
            _cap = max(limit, int(self.pagecount(cat, scope)) * PAGE_SIZE)
            self.prefetch_to(cat, min(_look, _cap), scope)
        except Exception:  # noqa: BLE001
            pass
        try:
            _bg_task(
                asyncio.to_thread(self._save_identity))
        except Exception:
            pass
        return dense[offset:offset + limit]

    # -------------------------------------------------- 移动端大批量首屏
    # 安卓 App 对 type=Directory 节点只发 page1、永不发 page2（实测），
    # 所以分类页必须“一屏给足 + 下拉换下一批”。以下方法由 app.py 的
    # 移动端批次逻辑调用，不改变 Web/TV 既有的逐页行为。
    def peek_window(self, cat: str, offset: int, limit: int,
                    scope: str = AGG_SCOPE) -> list[dict]:
        """纯内存切片：不触发任何上游抓取，供移动端首屏零等待返回。"""
        offset = max(0, int(offset))
        limit = max(1, min(int(limit), 400))
        sk = self._scope_key(scope, cat)
        dense = self._dense.get(sk) or []
        if sk in self._dense_lru:
            self._dense_lru.move_to_end(sk)
        return dense[offset:offset + limit]

    async def ensure_dense(self, cat: str, need_count: int,
                           scope: str = AGG_SCOPE) -> int:
        """把去重密集缓冲补到 need_count 条（按 (scope,cat) 串行化）。

        并发调用会各自翻页并互相覆盖 `_scanned_page` 游标，这里加锁并二次
        检查；上次补数无新增（源站到底）则冷却 6 小时，避免每次空转到上限。
        """
        sk = self._scope_key(scope, cat)
        need_count = max(1, int(need_count))
        lock = self._extend_locks.get(sk)
        if lock is None:
            lock = asyncio.Lock()
            self._extend_locks[sk] = lock
        async with lock:
            dense = self._dense.get(sk) or []
            if len(dense) >= need_count:
                return len(dense)
            stall = self._dense_stall.get(sk)
            if stall and stall[0] <= len(dense) \
                    and (time.time() - stall[1]) < 6 * 3600:
                return len(dense)
            before = len(dense)
            try:
                n = await self._extend_dense(scope, cat, need_count)
            except Exception:
                n = len(self._dense.get(sk) or [])
            if n <= before:
                self._dense_stall[sk] = (n, time.time())
            else:
                self._dense_stall.pop(sk, None)
            return n

    def prefetch_to(self, cat: str, target: int,
                    scope: str = AGG_SCOPE) -> None:
        """后台把密集缓冲补到 target 条（非阻塞，失败静默）。

        用户滑完本批前把下一批备好，下拉刷新即秒开；同一 key 只排一个更大的
        目标，防止每次请求都堆一个后台任务抢源站。
        """
        try:
            sk = self._scope_key(scope, cat)
            target = max(1, int(target))
            if len(self._dense.get(sk) or []) >= target:
                return
            if int(self._prefetch_pending.get(sk) or 0) >= target:
                return
            self._prefetch_pending[sk] = target

            async def _run():
                try:
                    await self.ensure_dense(cat, target, scope)
                finally:
                    if self._prefetch_pending.get(sk) == target:
                        self._prefetch_pending.pop(sk, None)
            _bg_task(_run())
        except Exception:
            pass

    async def get_page(self, cat: str, page: int, scope: str = AGG_SCOPE) -> list[dict]:
        """取某作用域某大类第 page 页（1 起）的可播放 brief 列表（已入库）。"""
        page = max(1, int(page))
        if page > MAX_PAGES:
            return []
        key = (scope, cat, page)
        with self._lock:
            hit = self._page_cache.get(key)
            if hit:
                ts, data, ttl = hit
                if time.time() - ts < ttl:
                    return data
                if page == 1 and data:
                    # 首屏快照过期不阻塞：海报墙先回旧列表（内容仍在），
                    # 后台单飞刷新后再覆盖。否则每次缓存到期，第一次打开
                    # 媒体库都要同步深翻源站，表现为“海报墙又卡了”。
                    self._refresh_page_bg(scope, cat, page, key)
                    return data
                self._page_cache.pop(key, None)
            fut = self._inflight.get(key)
        if fut is None:
            fut = asyncio.get_event_loop().create_future()
            with self._lock:
                self._inflight[key] = fut

            async def work():
                try:
                    briefs = await self._load_page(scope, cat, page)
                    if scope == AGG_SCOPE and page == 1:
                        self._note_fine_result(cat, briefs)
                    with self._lock:
                        # 空结果只短缓存，避免慢源一次抖动把该页冻结 10 分钟
                        ttl = EMPTY_TTL if not briefs else PAGE_TTL
                        self._page_cache[key] = (time.time(), briefs, ttl)
                        self._note_page(key, briefs)
                        self._trim_pages(keep=key)
                    if not fut.done():
                        fut.set_result(briefs)
                    if page == 1 and briefs:
                        # 首屏抓完立即落盘：下次启动/升级直接回这份列表
                        asyncio.create_task(asyncio.to_thread(self._save_pages_state))
                except Exception:
                    if not fut.done():
                        fut.set_result([])
                finally:
                    with self._lock:
                        self._inflight.pop(key, None)

            _bg_task(work())
        return await fut

    def _fine_meta_path(self) -> str:
        import os
        d = os.environ.get("FNM_STATE_DIR") or os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "state")
        return os.path.join(d, "fine_meta.json")

    def _save_fine_meta(self) -> None:
        """分类元数据快照：重启冷开即有分类库/目录卡，避免空壳回退平铺。
        锁内取快照、锁外写盘：磁盘 IO 不阻塞事件循环/其它锁持有者。"""
        import json as _json
        import os as _os
        import tempfile as _tf
        try:
            with self._lock:
                meta = {k: dict(v) for k, v in self._fine_meta.items()}
                dead = sorted(self._fine_dead)
                dead_ts = {k: float(v) for k, v in self._fine_dead_ts.items()
                           if k in self._fine_dead}
                routes = {k: list(v) for k, v in self._routes.items()
                          if k.startswith(AGG_SCOPE + ":")}
            path = self._fine_meta_path()
            _os.makedirs(_os.path.dirname(path), exist_ok=True)
            fd, tmp = _tf.mkstemp(dir=_os.path.dirname(path), suffix=".tmp")
            try:
                with _os.fdopen(fd, "w", encoding="utf-8") as f:
                    _json.dump({"meta": meta, "routes": routes,
                                "dead": dead, "dead_ts": dead_ts},
                               f, ensure_ascii=False)
                    f.flush()
                    _os.fsync(f.fileno())
                _os.replace(tmp, path)
            except BaseException:
                try:
                    _os.unlink(tmp)
                except OSError:
                    pass
                raise
        except Exception:
            pass

    def _load_fine_meta(self) -> None:
        import json as _json
        try:
            with open(self._fine_meta_path(), encoding="utf-8") as f:
                data = _json.load(f)
            if isinstance(data, dict) and data:
                meta = data.get("meta")
                if isinstance(meta, dict) and meta:
                    # 旧快照按新同义词表再归一一遍：合并繁简/同义重复卡
                    # （倫理片→伦理片、日剧→日本剧），并剔除父级占位名。
                    alias: dict[str, str] = {}
                    fine_meta: dict[str, dict] = {}
                    for k, v in meta.items():
                        if not isinstance(v, dict):
                            continue
                        ck = fine_key(k) or k
                        if ck in _FINE_PARENT_NAMES:
                            continue
                        alias[k] = ck
                        if ck in fine_meta:
                            try:
                                fine_meta[ck]["sources"] = max(
                                    int(fine_meta[ck].get("sources") or 0),
                                    int(v.get("sources") or 0))
                            except Exception:
                                pass
                            continue
                        nv = dict(v)
                        if ck != k:
                            nv["title"] = ck
                        fine_meta[ck] = nv
                    self._fine_meta = fine_meta
                    # 只短时继承落盘的 dead：升级/重启十几秒内不要把用户刚确认
                    # 没内容的分类再放出来点一次；但超过 _FINE_DEAD_KEEP 就不再
                    # 继承——否则一次全网抖动会让目录永久消失（分类卡藏了没人
                    # 访问，永远等不到复活）。路由重建同样会清空。
                    _now = time.time()
                    _keep = {}
                    _raw_ts = data.get("dead_ts")
                    if isinstance(_raw_ts, dict):
                        for _k, _v in _raw_ts.items():
                            try:
                                _ts = float(_v)
                            except (TypeError, ValueError):
                                continue
                            if _now - _ts <= self._FINE_DEAD_KEEP:
                                _keep[_k] = _ts
                    else:
                        # 旧快照只有 dead 列表没有时间戳：当作刚刚判死处理，
                        # 保留一个窗口即可，不做无限期继承。
                        for _k in (data.get("dead") or []):
                            if isinstance(_k, str):
                                _keep[_k] = _now
                    self._fine_dead = {k for k in _keep if k in self._fine_meta}
                    self._fine_dead_ts = {k: v for k, v in _keep.items()
                                          if k in self._fine_dead}
                    routes = data.get("routes") or {}
                    for k, v in routes.items():
                        if not (isinstance(v, list) and v):
                            continue
                        nk = k
                        if ":" in k:
                            pfx, _, suf = k.rpartition(":")
                            if suf in _FINE_PARENT_NAMES:
                                continue
                            if suf in alias:
                                nk = f"{pfx}:{alias[suf]}"
                        bucket = self._routes.setdefault(nk, [])
                        for r in v:
                            if not isinstance(r, dict):
                                continue
                            if any(r.get("source_id") == x.get("source_id")
                                   and str(r.get("type_id")) == str(x.get("type_id"))
                                   for x in bucket):
                                continue
                            bucket.append(r)
                elif all(isinstance(v, dict) for v in data.values()):
                    self._fine_meta = dict(data)  # 旧格式兼容
        except Exception:
            pass

    def _dense_path(self) -> str:
        import os as _os
        d = _os.environ.get("FNM_STATE_DIR") or _os.path.join(
            _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))),
            "state")
        return _os.path.join(d, "catalog_dense.json")

    def _schedule_dense_save(self, delay: float = 2.0) -> None:
        """延迟把 dense 快照交给线程池落盘，绝不阻塞事件循环。

        翻页后每批都会触发一次落盘；整包快照写盘很重（移动端密集缓冲可到
        300 条/类），这里做 20s 节流：不足 20s 的下一次顺延到窗口结束，不丢弃
        （否则冷重启会丢掉最后一次翻页的成果）。
        """
        try:
            _since = time.monotonic() - self._dense_saved
            if _since < 20:
                delay = max(delay, 20 - _since)
            asyncio.get_running_loop().call_later(delay, self._launch_dense_save)
        except Exception:
            pass

    def _launch_dense_save(self) -> None:
        if self._dense_save_busy:
            return
        self._dense_save_busy = True
        self._dense_saved = time.monotonic()

        async def _run() -> None:
            try:
                await asyncio.to_thread(self._save_dense)
            finally:
                self._dense_save_busy = False
        try:
            asyncio.create_task(_run())
        except Exception:
            self._dense_save_busy = False

    def _save_dense(self) -> None:
        """密集缓冲快照（每类前 DENSE_SNAP_ROWS 条）：冷重启首窗秒回。

        格式改为 JSONL（首行 header，其后每行 [key, rows]）：
        - 落盘按 LRU 顺序、最常用的写最后，小内存机加载时只取预算内的尾部；
        - 不再把整库拼成一个 90MB 的 JSON 字符串，写盘/加载都是流式；
        - 条数与窗口数都有硬上限，文件不再无限膨胀。
        """
        import json as _json
        import os as _os
        import tempfile as _tf
        try:
            with self._lock:
                order = [k for k in self._dense_lru
                         if self._dense.get(k)]
                for k in self._dense:
                    if k not in order and self._dense.get(k):
                        order.append(k)
                order = order[-DENSE_SNAP_KEYS:]
                snap = [(k, self._dense[k][:DENSE_SNAP_ROWS]) for k in order]
                cur = dict(self._scanned_page)
            path = self._dense_path()
            _os.makedirs(_os.path.dirname(path), exist_ok=True)
            fd, tmp = _tf.mkstemp(dir=_os.path.dirname(path), suffix=".tmp")
            try:
                with _os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(_json.dumps({"updated": time.time(),
                                         "scanned": cur},
                                        ensure_ascii=False) + "\n")
                    for k, rows in snap:
                        f.write(_json.dumps([k, rows], ensure_ascii=False))
                        f.write("\n")
                    f.flush()
                    _os.fsync(f.fileno())
                _os.replace(tmp, path)
            except BaseException:
                try:
                    _os.unlink(tmp)
                except OSError:
                    pass
                raise
        except Exception:
            pass

    def flush(self) -> None:
        """幂等落盘（shutdown 调用）：立即写 identity/dense/fine_meta 快照，吞异常。"""
        try:
            self._save_identity(force=True)
        except Exception:
            pass
        try:
            self._save_dense()
        except Exception:
            pass
        try:
            self._save_fine_meta()
        except Exception:
            pass

    def _register_dense(self, k: str, rows: list[dict],
                        scanned: dict | None = None) -> None:
        if not isinstance(rows, list) or not rows:
            return
        keep = [b for b in rows if isinstance(b, dict) and b.get("guid")]
        if not keep:
            return
        self._dense[k] = keep
        self._dense_count[k] = len(keep)
        self._seen_guids[k] = {b.get("guid") for b in keep}
        self._scanned_page[k] = int((scanned or {}).get(k) or 1)
        cost = sum(_brief_bytes(b) for b in keep)
        self._dense_bytes[k] = cost
        self._dense_total += cost
        self._dense_lru[k] = time.monotonic()

    def _load_dense(self) -> None:
        """按内存预算加载 dense 快照（新格式 JSONL，旧格式仍可读）。"""
        import json as _json
        path = self._dense_path()
        budget = self._dense_budget()
        try:
            with open(path, "rb") as f:
                head = f.readline()
                if not head:
                    return
                is_jsonl = not head.lstrip().startswith(b"{") or b'"dense"' not in head
                if not is_jsonl:
                    # 旧整体 JSON：解析峰值可达文件体的 3 倍（90MB → 235MB RSS）。
                    # 超过预算就跳过，让下一次 _save_dense 写成有界 JSONL。
                    f.seek(0, 2)
                    if f.tell() > max(budget * 3, 8 * _MB):
                        return
                    f.seek(0)
                    data = _json.loads(f.read().decode("utf-8"))
                    dense = data.get("dense") or {}
                    scanned = data.get("scanned") or {}
                    for k, rows in dense.items():
                        self._register_dense(str(k), rows, scanned)
                    self._trim_dense(level=2)
                    return
                header = _json.loads(head.decode("utf-8"))
                scanned = header.get("scanned") or {}
                marks: list[tuple[int, int]] = []
                while True:
                    pos = f.tell()
                    line = f.readline()
                    if not line:
                        break
                    if line.strip():
                        marks.append((pos, len(line)))
                chosen: list[tuple[int, int]] = []
                used = 0
                for pos, size in reversed(marks):
                    if chosen and used + size > budget:
                        break
                    chosen.append((pos, size))
                    used += size
                for pos, _size in reversed(chosen):
                    f.seek(pos)
                    line = f.readline()
                    try:
                        k, rows = _json.loads(line.decode("utf-8"))
                    except Exception:
                        continue
                    self._register_dense(str(k), rows, scanned)
        except FileNotFoundError:
            return
        except Exception:
            pass

    async def _prewarm_fine(self, include_standalone: bool = True,
                            depth: int = 20) -> None:
        """路由提交/启动后后台预热：只为有缺口的分类取首屏，点开即秒回。

        只补 `_dense` 里还没有首屏的分类，不重复抓已有快照；每个分类最多
        取 `depth` 条（默认 20=一页），有界、非全量影片预热。单源/冷门分类
        也补一页，避免一级目录出现空白入口。
        """
        sem = asyncio.Semaphore(6)

        async def one(cat):
            async with sem:
                try:
                    sk = self._scope_key(AGG_SCOPE, cat)
                    with self._lock:
                        if len(self._dense.get(sk) or []) >= int(depth):
                            return
                    await self.get_window(cat, 0, max(1, int(depth)))
                except Exception:
                    pass
        # 单源分类（26 个）没有并发兜底，最易出现“空目录”，一并轻量预热：
        # 首页空时会被标记隐藏，目录刷新后不再显示空白入口。多源分类仍只在
        # ≥3 源时预热，避免 62 个分类全量抢源拖慢真实列表/搜索。
        cats = [f["key"] for f in self.fine_categories()
                if int(f.get("sources") or 0) >= 3
                or int(f.get("sources") or 0) in (1, 2)] + list(CATS)
        await asyncio.gather(*[one(c) for c in cats], return_exceptions=True)

        if not include_standalone:
            return

        async def one_lib(scope):
            async with sem:
                try:
                    # 用 warm_standalone：启动时路由可能尚未重建（独立库路由
                    # 是按需建立的），直接取窗口会空手而归，卡片就永远没封面。
                    await self.warm_standalone(scope)
                except Exception:
                    pass
        # 独立库（红果 Web 容器等）首屏冷翻 5s+：启动后台预热，用户开库即秒回。
        await asyncio.gather(*[one_lib(sc) for sc in self.standalone_scopes()],
                             return_exceptions=True)

    def standalone_brief(self, guid: str) -> dict | None:
        """仅独立库窗口缓存里的 brief（纯本地）：用于判定该片属独立源，
        线路墙不必为凑 CMS 线数白等分档预算。"""
        with self._lock:
            for _ts, briefs, _tot in list(self._standalone_cache.values()):
                for b in briefs:
                    if b.get("guid") == guid:
                        return b
        return None

    def cached_page_briefs(self, cat: str, n: int = 8,
                           scope: str = AGG_SCOPE) -> list[dict]:
        """纯本地、零网络：取已缓存条目本身（带标题/年份/图源）。

        供调用方按海报图源策略重新取图（四库优先豆瓣封面、死图床降级），
        避免媒体库封面墙绕过统一策略直接透传慢图床。"""
        out: list[dict] = []
        with self._lock:
            # 优先已翻好的去重密集列表（最新），其次首页缓存
            dense = self._dense.get(self._scope_key(scope, cat)) or []
            pool = list(dense)
            hit = self._page_cache.get((scope, cat, 1))
            if hit and time.time() - hit[0] < hit[2]:
                for b in hit[1]:
                    if b not in pool:
                        pool.append(b)
            seen = set()
            for b in pool:
                if scope == AGG_SCOPE and not self._cover_brief_safe(b):
                    continue
                p = b.get("poster") or ""
                if p and p not in seen:
                    seen.add(p)
                    out.append(b)
                    if len(out) >= n:
                        break
        return out

    def _cover_brief_safe(self, b: dict) -> bool:
        """Do not let adult/stale cache entries supply aggregate category
        covers. This is display-only: explicit adult/standalone libraries keep
        their own posters, while 海量电影/剧集/动漫/综艺 never show 18+ images."""
        if not isinstance(b, dict):
            return False
        if str(b.get("catalog_cat") or "") == ADULT_CAT:
            return False
        title = str(b.get("title") or "")
        if is_redline(title, str(b.get("remarks") or "")):
            return False
        for key in ("catalog_cat", "type_name", "title"):
            if _is_adult_category(str(b.get(key) or "")):
                return False
        try:
            src = self._source_by_id(str(b.get("catalog_source") or ""))
            if src and src.get("adult"):
                return False
        except Exception:  # noqa: BLE001
            pass
        return True

    def cached_page_posters(self, cat: str, n: int = 8,
                            scope: str = AGG_SCOPE) -> list[str]:
        """纯本地、零网络：从已缓存的首页/密集列表取海报，供媒体库卡片秒回。"""
        return [b.get("poster") or ""
                for b in self.cached_page_briefs(cat, n, scope)]

    def _scope_filtered(self, scope: str) -> bool:
        """该独立库是否配置了展示口径（catalog_filter）。"""
        return bool(_scope_filter(self._source_by_id(scope)))

    def _filter_pool(self, scope: str, pool: list[str]) -> list[str]:
        """按 catalog_filter.cats 收窄独立库展示的大类。"""
        _src = self._source_by_id(scope)
        allow = (_scope_filter(_src) or {}).get("cats")
        if not allow:
            return pool
        return [c for c in pool if c in allow]

    def standalone_poster_briefs(self, scope: str, n: int = 8) -> list[dict]:
        """纯本地、零网络：从独立库窗口/持久化流取 brief，供卡片海报做封面兜底。"""
        out: list[dict] = []
        seen: set[str] = set()
        with self._lock:
            pools = [list(v[1]) for k, v in sorted(
                self._standalone_cache.items(), key=lambda kv: kv[0][1])
                if k[0] == scope]
        if not pools:
            # 窗口缓存未命中（重启后首个请求/未预热）：直接读启动恢复的持久流，
            # 海报墙不再等逐库联网预热才出图。
            st = _STANDALONE_STREAM.get(scope) or {}
            if st.get("items"):
                pools = [list(st["items"][:60])]
        for pool in pools:
            for b in pool:
                key = b.get("guid") or (b.get("title") or "")
                if not key or key in seen:
                    continue
                if not (b.get("poster") or "").strip():
                    continue
                seen.add(key)
                out.append(b)
                if len(out) >= n:
                    return out
        return out

    def cached_standalone_posters(self, scope: str, n: int = 8) -> list[str]:
        """纯本地、零网络：从独立库窗口缓存取海报，供媒体库卡片秒回。

        独立库不走聚合 get_window，_dense 里没有它的条目；启动预热只填
        _standalone_cache，所以卡片海报必须从这里取。
        """
        out: list[str] = []
        with self._lock:
            pools = [list(v[1]) for k, v in sorted(
                self._standalone_cache.items(), key=lambda kv: kv[0][1])
                if k[0] == scope]
        if not pools:
            st = _STANDALONE_STREAM.get(scope) or {}
            if st.get("items"):
                pools = [list(st["items"][:60])]
        seen: set[str] = set()
        for pool in pools:
            for b in pool:
                p = (b.get("poster") or "").strip()
                if p and p not in seen:
                    seen.add(p)
                    out.append(p)
                    if len(out) >= n:
                        return out
        return out

    def _briefs_from_vods(self, vods: list, source: dict, route: dict,
                          scope: str, cat: str) -> list[dict]:
        from config import config as _cfg
        # 聚合兜底：旧路由缓存、配置变更或异常源数据都不能把扩展来源/
        # 成人分类带进海量四库。独立源仍按自身授权和分类规则处理。
        # 伦理片开关打开时，不止一级的「伦理片」，其下的韩国伦理/日本伦理/
        # 西方伦理等细分类也要放行；否则这些目录卡点进去永远为空（线上
        # 「开启伦理片后多出三个空影视库」）。硬红线分类仍一律不放行。
        _eth = (_ethics_on() and _ethics_cat_allowed(cat)) or \
            (_ethics_on() and _ethics_cat_allowed(route.get("type_name")))
        if scope == AGG_SCOPE and (
                source.get("adult")
                or (_is_adult_category(route.get("type_name")) and not _eth)):
            return []
        flt = _scope_filter(source) if scope != AGG_SCOPE else {}
        briefs = []
        for v in vods:
            try:
                if source.get("drpy"):
                    meta = drpy_vod_meta(v) if flt else {}
                    if flt and not _meta_pass(meta, cat, flt):
                        continue
                    # 把解析结果回写：brief 的年份/分类/地区才是准确值，
                    # 也让豆瓣按 title+year 能命中海报缓存。
                    if meta.get("year"):
                        v["vod_year"] = meta["year"]
                    if meta.get("cls"):
                        v["type_name"] = meta["cls"]
                    if meta.get("area") and not v.get("vod_area"):
                        v["vod_area"] = meta["area"]
                    t = providers.drpy_title_from_vod(source, v)
                elif _is_dduo(source):
                    if v.get("vod_id") and _dduo_is_dead(
                            str(source.get("id") or ""), v.get("vod_id")):
                        continue
                    t = providers.dduo_title_from_vod(source, v)
                    if t is None:
                        # 列表页没有 vod_play_url：先用轻量映射建卡（无线路），
                        # 线路由 standalone_window 的 _fill_dduo_lines 只给最终
                        # 窗口条目补，避免深翻时按页 ×24 条补详情。
                        t = providers._dduo_map_vod(v, source)
                elif _is_xinmo_source(source):
                    # 心魔列表页只有详情地址，线路在详情里；有 play 字段时转成
                    # 带 xinmo 播放标记的线路，否则先建冷卡（详情页补线）。
                    t = (providers.xinmo_title_from_vod(source, v)
                         if v.get("vod_play_url") else None) or \
                        providers._xinmo_map_item(source, v)
                elif _is_guard_native_source(source):
                    # csp 列表行同样没有线路；不带占位线路，避免播放器拿
                    # vod_id 当直链。线路由详情页 Guard detail + 线路墙补齐。
                    t = providers._guard_map_item(source, v)
                    t.sources = {}
                else:
                    t = providers._map_vod(v, source)
            except Exception:
                continue
            if not t or not t.title:
                continue
            # 硬红线：任何开关/任何库都不收录（标题/备注命中即丢弃）。
            if is_redline(t.title, t.remarks):
                continue
            if scope == AGG_SCOPE and _is_adult_category(t.type_name) \
                    and not _eth:
                continue
            playable = [e for line in t.sources.values() for e in line
                        if e.direct or e.resolve]
            # TVBox 源（csp/心魔）列表页天然没有线路，允许冷卡进库：点开详情
            # 会走线路墙绑定按片名补线，硬丢会让海量四库整页空白。
            if not playable and not _is_tvbox_source(source) and (
                    scope == AGG_SCOPE or not v.get("vod_id")
                    or v.get("vod_play_url")):
                continue
            # 硬红线（任何模式都不放行）：涉未成年/非自愿，标题或备注命中即丢。
            if is_redline(t.title, t.remarks):
                continue
            # 私有源放宽：单源作用域且该源开启 loose_filter 时，
            # 跳过标题/备注噪音过滤；硬红线与常规分类红线仍在。
            loose = (scope != AGG_SCOPE and bool(source.get("loose_filter")))
            if not loose and _cfg.is_junk(t.title, t.remarks):
                continue
            briefs.append({
                "guid": make_guid(t),
                "online_id": t.online_id, "title": t.title,
                "type_name": t.type_name, "year": t.year,
                "poster": t.poster, "overview": t.overview,
                "remarks": t.remarks, "score": t.score,
                "actor": t.actor, "director": t.director, "area": t.area,
                "lines": {name: [e.__dict__ for e in eps]
                          for name, eps in t.sources.items()},
                "catalog_cat": cat, "catalog_scope": scope,
                "catalog_source": route["source_id"],
            })
        self._register_identity(briefs)
        return briefs

    async def heal_posters(self, briefs: list[dict], limit: int = 6,
                           budget: float = 1.6) -> int:
        """给缺封面的可见卡片就地重刮海报（只补展示字段，不碰线路）。

        背景（#147）：列表页补详情是按页预算跑的，源站抖动/超时会让这一页的
        vod_pic 永远空缺；dense 缓存命中后不再补详情，于是「返回重进 / 下拉
        刷新 / 重启插件」都拿不到封面，只有清在线资源缓存才行。这里在出页时
        挑极少量（默认 6 条）空封面卡片重新问一次源站详情，命中就把海报写回
        dense 与 store 并落盘——用户刷新一次即可看到封面。30 分钟负缓存 +
        1.6s 预算，慢源拖不住本页响应。
        """
        now = time.monotonic()
        picked: list[dict] = []
        for b in briefs or []:
            if not isinstance(b, dict):
                continue
            if str(b.get("poster") or "").strip():
                continue
            gid = str(b.get("guid") or "")
            sid = str(b.get("catalog_source") or "")
            if not gid or not sid or not b.get("online_id"):
                continue
            ts = _POSTER_HEAL_TS.get(gid)
            if ts is not None and now - ts < _POSTER_HEAL_TTL:
                continue
            _POSTER_HEAL_TS[gid] = now
            picked.append(b)
            if len(picked) >= max(1, int(limit)):
                break
        if not picked:
            return 0
        if len(_POSTER_HEAL_TS) > _POSTER_HEAL_MAX_TRACK:
            for _k in sorted(_POSTER_HEAL_TS,
                             key=lambda x: _POSTER_HEAL_TS[x])[:-2000]:
                _POSTER_HEAL_TS.pop(_k, None)
        groups: dict[str, list[dict]] = {}
        for b in picked:
            groups.setdefault(str(b["catalog_source"]), []).append(b)

        fixed = 0

        def _apply(b: dict, v: dict) -> None:
            nonlocal fixed
            pic = str(v.get("vod_pic") or v.get("pic") or "").strip()
            if not pic:
                return
            b["poster"] = pic
            for src_k, dst_k in (("vod_content", "overview"),
                                 ("vod_remarks", "remarks"),
                                 ("vod_year", "year"),
                                 ("vod_area", "area"),
                                 ("vod_score", "score"),
                                 ("vod_actor", "actor"),
                                 ("vod_director", "director")):
                val = v.get(src_k)
                if val and not b.get(dst_k):
                    b[dst_k] = val
            fixed += 1
            try:
                # 只回写已入库的影片：纯目录卡的海报留在 dense 里即可，
                # 不能凭一张目录 brief 造出没有线路/标题的 store 残片。
                from store import store as _store
                if _store.get_title_by_guid(b["guid"]):
                    _store.remember_merged([{"guid": b["guid"],
                                             "poster": pic}])
            except Exception:  # noqa: BLE001
                pass

        def _vid(b: dict, sid: str) -> str:
            """online_id 形如「源id:源站vod_id」，补详情只要后半段。"""
            oid = str(b.get("online_id") or "")
            pre = sid + ":"
            return oid[len(pre):] if oid.startswith(pre) else oid

        async def one(sid: str, items: list[dict]) -> None:
            source = self._source_by_id(sid)
            if not source:
                return
            vods = [{"vod_id": _vid(b, sid),
                     "vod_name": str(b.get("title") or "")} for b in items]
            try:
                if _is_tvbox_source(source):
                    await _tvbox_fill_details(source, vods, len(vods))
                elif source.get("drpy"):
                    await _drpy_fill_details(source, vods, len(vods))
                elif _is_dduo(source):
                    await _dduo_fill_details(source, vods, len(vods))
                else:
                    # 普通 CMS 源（custom_*）：列表页自带的 vod_pic 缺失时直接
                    # 再问一次详情接口，只取展示字段。
                    if not source.get("api"):
                        return
                    import providers as _prov
                    async with netutil.pooled_async_client(
                            verify=False, timeout=8.0) as client:
                        dets = await asyncio.gather(*[
                            _prov.cms_detail(client, source, _vid(b, sid), 8.0)
                            for b in items], return_exceptions=True)
                    for b, det in zip(items, dets):
                        if isinstance(det, dict):
                            _apply(b, det)
                    return
            except Exception:  # noqa: BLE001
                return
            for b, v in zip(items, vods):
                _apply(b, v)

        try:
            await asyncio.wait_for(
                asyncio.gather(*[one(s, its) for s, its in groups.items()],
                               return_exceptions=True), timeout=budget)
        except asyncio.TimeoutError:
            pass
        except Exception:  # noqa: BLE001
            pass
        finally:
            if fixed:
                self._schedule_dense_save()
                _log.info("poster heal fixed=%d picked=%d", fixed, len(picked))
        return fixed

    def schedule_heal(self, briefs: list[dict], limit: int = 6) -> bool:
        """把缺封面的补刮丢到后台（不占用出页/详情响应时间）。

        源站详情实测 1.7–7.5s，同步等待只会让页面白白慢 1.6s 还补不到图。
        这里只在确有缺封面卡片时建一个后台任务，单飞、有界（默认 6 条）、
        结果写回 dense/store，用户下一次刷新即可见。
        """
        global _HEAL_TASK
        if _HEAL_TASK is not None and not _HEAL_TASK.done():
            return False
        need = [b for b in (briefs or [])
                if isinstance(b, dict)
                and not str(b.get("poster") or "").strip()
                and b.get("catalog_source") and b.get("online_id")
                and b.get("guid")]
        if not need:
            return False
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        _HEAL_TASK = loop.create_task(self._heal_job(need, limit))
        return True

    async def _heal_job(self, briefs: list[dict], limit: int) -> None:
        global _HEAL_TASK
        try:
            await self.heal_posters(briefs, limit=limit, budget=25.0)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            pass
        finally:
            _HEAL_TASK = None

    async def _load_page(self, scope: str, cat: str, page: int) -> list[dict]:
        from store import store
        routes = self._live_routes(scope, cat)
        if scope == AGG_SCOPE:
            # 首轮取最深的 4 条；全部无有效片时再向后取 4 条。单批空页常是
            # 某源该分类下线/抖动，直接返回空会让分类看起来“没有内容”。
            waves = [routes[:4], routes[4:8]]
            routes = waves[0]
        else:
            waves = None
        if not routes:
            return []

        # 聚合首页的抓取结果分布：只有"所有路由都抛异常"才立刻判死，
        # 空列表（源站确实没这个分类）仍走 _note_fine_result 的三次确认。
        agg_stat = {"n": 0, "err": 0, "empty": 0, "ok": 0}

        async def fetch_one(client, route, timeout, fill=True):
            source = self._source_by_id(route["source_id"])
            if not source:
                return None
            try:
                vods, pc = await _fetch_category_page(
                    client, source, route["type_id"], page, timeout=timeout,
                    fill=fill)
            except asyncio.CancelledError:
                raise
            except Exception:
                if scope == AGG_SCOPE:
                    agg_stat["n"] += 1
                    agg_stat["err"] += 1
                return None
            if scope == AGG_SCOPE:
                agg_stat["n"] += 1
                if vods:
                    agg_stat["ok"] += 1
                else:
                    agg_stat["empty"] += 1
            if not vods:
                return None
            return source, route, vods

        # 单源独立库：把该类下全部叶子的同一页并发抓取后“合并去重”，
        # 而不是竞速只取一个——慢/不稳的私有源单页常超时，合并所有叶子
        # 才能保证条目完整。首轮给较长超时，全空再重试两轮。
        if scope != AGG_SCOPE and (len(routes) > 1
                                   or self._scope_filtered(scope)):
            sem = asyncio.Semaphore(10)

            async def once(timeout):
                async with netutil.pooled_async_client(verify=False, timeout=HTTP_TIMEOUT) as client:
                    async def bound(r):
                        async with sem:
                            return await fetch_one(client, r, timeout, fill=False)
                    # 预初始化：任务被取消（CancelledError）时 results 也已定义，
                    # 避免 UnboundLocalError 导致后台预热 Future 异常未回收。
                    results: list = []
                    results = await asyncio.gather(
                        *[bound(r) for r in routes],
                        return_exceptions=True)
                # 先按源+路由合并原始 vod（去重），只给本页头部可能上榜的条目
                # 补详情：一页最终只要 PAGE_SIZE 条，逐叶子整页补会白跑几倍请求。
                raw: list[tuple] = []
                seen_v: set[tuple] = set()
                for res in results:
                    if not isinstance(res, tuple):
                        continue
                    source, route, vods = res
                    for v in vods:
                        vid = v.get("vod_id")
                        if not vid:
                            continue
                        vk = (source.get("id"), vid)
                        if vk in seen_v:
                            continue
                        seen_v.add(vk)
                        raw.append((source, route, v))
                # 详情补全只服务于“元数据过滤”（年份区间/国产剧地区）。
                # 展示口径只配了 cats/routes 时没有任何过滤诉求，逐条补详情
                # 反而让单页耗时从 2s 涨到 20s+，直接把窗口拖超时。
                _flt = _scope_filter(self._source_by_id(scope)) or {}
                _need_meta = bool(_flt.get("require_year") or _flt.get("cn_tv"))
                # drpy 规则源的分类/榜单列表页常只给 vod_id/名称/封面/备注，
                # 不带 vod_play_url；此时必须补详情拿线路，否则 _briefs_from_vods
                # 会以“无可播线路”把整页丢光，独立库直接变空库。
                # 只给第 1 页补详情：线路在点击详情时还会再解析一次，
                # 深页逐条补只会把整页拖成超时，反而让库看起来是空的。
                _need_play = page == 1 and any(
                    not (v.get("vod_play_url") or v.get("vod_play_from"))
                    for _s, _r, v in raw[:6])
                if not (_need_meta or _need_play):
                    _n = 0
                elif _need_meta and self._scope_filtered(scope):
                    _n = DRPY_DETAIL_MAX_FILTERED
                else:
                    _n = PAGE_SIZE
                head = raw[:_n]
                by_src: dict[str, tuple] = {}
                for source, route, v in head:
                    by_src.setdefault(source.get("id", ""),
                                      (source, []))[1].append(v)
                for source, vs in by_src.values():
                    if source.get("drpy"):
                        await _drpy_fill_details(source, vs, len(vs))
                    elif _is_dduo(source):
                        await _dduo_fill_details(source, vs, len(vs))
                    elif _is_tvbox_source(source):
                        await _tvbox_fill_details(source, vs, TVBOX_FILL_MAX)
                merged: list[dict] = []
                seen_g: set[str] = set()
                for source, route, v in raw:
                    for b in self._briefs_from_vods([v], source, route, scope, cat):
                        g = b.get("guid")
                        if g and g not in seen_g:
                            seen_g.add(g)
                            merged.append(b)
                return merged

            for attempt, tmo in enumerate((16.0, 10.0, 8.0)):
                briefs = await once(tmo)
                if briefs:
                    store.remember_merged(
                        [b for b in briefs if b.get("lines")],
                        preserve_lines=True)
                    return briefs
            return []

        # 跨源聚合：并发竞速（旧实现串行回退，首个源超时 12s 才换源，导致 TV 端
        # 首屏 item/list 卡 4~6s 触发“加载失败”）。所有源同时发，最快返回有效
        # 列表者胜出并取消其余；单飞去重由上层 _inflight/_page_cache 保证。
        # 单源独立库（dduo 这类私有源）：页级不补详情，只把列表条目带回来。
        # 一页 24 条 × 每条 1 次详情、深翻一页要翻 8 页源页 = 160 次详情请求，
        # 实测第 8 页 15s、第 20 页 34s；线路改由窗口层 _fill_brief_lines 只给
        # 最终展示的 22 条补，请求量降到 1/8。
        # drpy 规则源例外：它的分类/地区/年份元信息只能从详情里解析，页级补
        # 详情是必要的（否则海报卡元信息变差），因此仍保持 fill=True。
        _page_fill = scope == AGG_SCOPE or any(
            bool((self._source_by_id(r.get("source_id")) or {}).get("drpy"))
            for r in routes)
        async with netutil.pooled_async_client(verify=False,
                                        timeout=HTTP_TIMEOUT) as client:
            for wave in (waves or [routes]):
                tasks = [asyncio.ensure_future(fetch_one(client, r, HTTP_TIMEOUT))
                         for r in wave]
                try:
                    for fut in asyncio.as_completed(tasks):
                        try:
                            got = await fut
                        except Exception:
                            got = None
                        if not got:
                            continue
                        source, route, vods = got
                        briefs = self._briefs_from_vods(
                            vods, source, route, scope, cat)
                        if briefs:
                            store.remember_merged(
                                [b for b in briefs if b.get("lines")],
                                preserve_lines=True)
                            return briefs
                finally:
                    for t in tasks:
                        if not t.done():
                            t.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
        # 两轮都跑完仍无一条返回内容（抛异常或空列表）→ 立刻隐藏该分类卡：
        # 用户点进去只会看到空白。判死 30 分钟后自动重新探一次（_fine_dead_active），
        # 源站恢复/路由重建即可自动复活，不会永久消失。
        # 只在首页判死：深页空是「翻到内容尽头」，与分类是否有内容无关，
        # 拿它隐藏整张分类卡会让正常分类在用户深翻时突然消失。
        if (page == 1 and scope == AGG_SCOPE and agg_stat["n"]
                and agg_stat["ok"] == 0):
            self._note_fine_hard(
                cat, f"all {agg_stat['n']} routes empty/error "
                     f"err={agg_stat['err']} empty={agg_stat['empty']}")
        return []

    async def warm_standalone(self, scope: str):
        """建库后后台预热独立库各分类首页，缓解慢源首屏空白。

        启动/清缓存后 catalog_routes.json 可能缺失，独立库路由只剩聚合部分，
        standalone_available 为假——此时先做一次单源轻量建路由（只拉该源
        分类表，不探全量聚合），避免库根永远 total=0 且无人触发修复。
        """
        try:
            if not self.standalone_available(scope):
                try:
                    await asyncio.wait_for(
                        self.refresh_scope_routes(scope), timeout=20)
                except Exception:
                    return
            if not self.standalone_available(scope):
                return
            src = self._source_by_id(scope)
            pool = self._filter_pool(scope, self._standalone_pool(src))
            # 已有持久化交错流（JS/PY 源建过的库）时无需预热：窗口直接从流里
            # 切片返回，源站有没有更新交给后台首页探测，别在启动/建库后重抓。
            _st = _STANDALONE_STREAM.get(scope)
            if _st and _st.get("items"):
                return
            # 已有首屏缓存/快照的分类直接跳过：预热只补空缺，不重抓已有列表，
            # 避免刷新后整库重建把用户在看的页面拖卡。
            todo: list[str] = []
            with self._lock:
                for c in pool:
                    if not self.available(c, scope):
                        continue
                    hit = self._page_cache.get((scope, c, 1))
                    if hit and time.time() - hit[0] < hit[2]:
                        continue
                    if self._dense.get(self._scope_key(scope, c)):
                        continue
                    todo.append(c)
            if todo:
                await asyncio.gather(
                    *[self.get_page(c, 1, scope) for c in todo],
                    return_exceptions=True)
            # 媒体库卡片封面只读 _standalone_cache（纯本地）；get_page 不写它，
            # 所以预热最后必须补一次首屏窗口，否则重启后卡片始终空封面。
            try:
                await self.standalone_window(scope, 0, 22, with_details=False)
            except Exception:
                pass
        except Exception:
            pass

    async def _source_cat_window(self, scope: str, cat: str,
                                 offset: int, limit: int) -> list[dict]:
        """单源某类窗口：走增量密集游标（dense + scanned_page）。

        旧实现每取一窗都从第 1 页重扫到 offset+limit，深翻一页要重抓十几次
        源页（20~30s），一超时就整页空。get_window 复用已扫描游标与页缓存，
        顺序翻页只新增一页请求，深翻也不再回扫。
        """
        try:
            return await self.get_window(cat, offset, limit, scope)
        except Exception:  # noqa: BLE001
            return []

    async def _standalone_details(self, scope: str, window: list[dict]) -> list[dict]:
        """Fetch missing CMS detail only for the requested window."""
        from store import store

        source = self._source_by_id(scope)
        if not source or all(b.get("lines") for b in window):
            return [b for b in window if b.get("lines")]

        ready = {b["guid"]: b for b in window if b.get("lines")}
        missing = []
        for brief in window:
            if brief["guid"] in ready:
                continue
            cached = store.get_title_by_guid(brief["guid"])
            if cached and cached.get("lines") and cached.get("online_id") == brief.get("online_id"):
                ready[brief["guid"]] = cached
            else:
                missing.append(brief)

        if missing:
            limit = asyncio.Semaphore(6)
            async with netutil.pooled_async_client(timeout=3.0) as client:
                async def load(brief):
                    try:
                        vod_id = brief["online_id"].split(":", 1)[1]
                        async with limit:
                            detail = await providers.cms_detail(client, source, vod_id, 3.0)
                        if not detail or not detail.get("vod_play_url"):
                            return
                        cat = brief["catalog_cat"]
                        row = {"source_id": scope, "type_name": detail.get("type_name", "")}
                        loaded = self._briefs_from_vods([detail], source, row, scope, cat)
                        if loaded and loaded[0]["guid"] == brief["guid"]:
                            ready[brief["guid"]] = {
                                **brief, "lines": loaded[0]["lines"],
                            }
                    except (KeyError, IndexError, ValueError, RuntimeError, TimeoutError, httpx.HTTPError):
                        return

                try:
                    async with netutil.timeout(3.0):
                        await asyncio.gather(*(load(brief) for brief in missing))
                except TimeoutError:
                    pass

        loaded = [ready[b["guid"]] for b in missing if b["guid"] in ready]
        if loaded:
            store.remember_merged(loaded, preserve_lines=True)
        return [ready[b["guid"]] for b in window if b["guid"] in ready]

    # --------------------------------------- 单源独立库：跨四类交错窗口
    async def _fill_dduo_lines(self, source: dict, briefs: list[dict],
                               budget: float = 8.0) -> None:
        """给多多独立库窗口内缺线路的条目补详情（并发 8，按 (源, vod_id) 缓存）。

        budget 是本轮总预算：个别详情会挂满 12s 超时，一条慢请求就能把整窗拖到
        15s+。超预算的条目本轮直接放弃（不打 _line_miss，避免误踢），下次请求
        命中详情缓存后自然补齐。
        """
        import dduo
        todo: list[tuple[dict, str]] = []
        for b in briefs:
            if b.get("lines"):
                continue
            oid = str(b.get("online_id") or "")
            vid = oid.split(":", 1)[1] if ":" in oid else ""
            if vid:
                todo.append((b, vid))
        if not todo:
            return
        sid = source.get("id", "")

        async def one(client, b: dict, vid: str):
            if _dduo_is_dead(sid, vid):
                b["_line_miss"] = True
                return
            key = (sid, vid)
            hit = _dduo_detail_cache.get(key)
            det = hit[1] if hit and time.monotonic() - hit[0] < DRPY_DETAIL_TTL else None
            if det is None:
                async with _dduo_sem():
                    try:
                        det = await asyncio.wait_for(
                            dduo.get_detail(client, source, vid), timeout=5.0)
                    except Exception:
                        det = None
                if not isinstance(det, dict) or not det:
                    return
                _dduo_detail_cache[key] = (time.monotonic(), det)
            try:
                t = providers.dduo_title_from_vod(source, det)
            except Exception:
                return
            if not t or not t.sources:
                # 白名单外的新线路（实测新片常只挂 CO4K）：逐条线路拿首集试解
                # 一次，能解出来就说明网页端可播，补进线路表。未装 wasmtime 或
                # 解码接口失效时直接返回，行为等同原来的白名单逻辑。
                try:
                    t = await self._dduo_probe_lines(client, source, det)
                except Exception:
                    t = None
            if not t or not t.sources:
                # 确认无可解码线路：标记后由窗口层踢掉，并记 3 天死名单，
                # 之后页级就跳过，避免每次翻页都重新请求详情。
                # 超时/异常的条目不标记，避免误踢。
                b["_line_miss"] = True
                if _dduo_probe_ready():
                    # 只有“确认解码不可用”才会走到这里，记死名单才有意义。
                    _dduo_mark_dead(sid, vid)
                return
            b["lines"] = {name: [e.__dict__ for e in eps]
                          for name, eps in t.sources.items()}
            if t.poster and not (b.get("poster") or "").strip():
                b["poster"] = t.poster
            if t.remarks and not b.get("remarks"):
                b["remarks"] = t.remarks

        try:
            async with netutil.pooled_async_client(verify=False,
                                            timeout=HTTP_TIMEOUT) as client:
                tasks = [asyncio.create_task(one(client, b, vid))
                         for b, vid in todo]
                if not tasks:
                    return
                done, pending = await asyncio.wait(tasks, timeout=budget)
                for p in pending:
                    p.cancel()
        except Exception:  # noqa: BLE001
            pass

    async def _dduo_probe_lines(self, client, source: dict,
                                det: dict) -> "providers.OnlineTitle | None":
        """白名单外线路的兜底：每条线路拿首集试解一次，能解出就认为可播。

        站点新片常只挂 CO4K 这类白名单没收录的线路。硬编码白名单会把这些片子
        判成不可播（点开空卡），这里改用“实际解码结果”判定，只有真解不出
        （PLATFORM_NOT_ALLOWED / 接口异常）才放弃。未装 wasmtime 的环境直接
        返回 None，行为退回白名单。
        """
        import dduo
        try:
            dduo.DduoWasm.get()
        except Exception:  # noqa: BLE001
            return None
        t = providers._dduo_map_vod(det, source, det)
        if not t or not t.sources:
            return None
        keep: dict = {}

        async def try_line(k: str, eps: list):
            try:
                async with _dduo_sem():
                    url = await asyncio.wait_for(
                        dduo.decode_url(client, source, eps[0].url, k),
                        timeout=4.0)
            except Exception:  # noqa: BLE001
                return None
            return url

        names = [k for k in t.sources]
        res = await asyncio.gather(
            *[try_line(k, t.sources[k]) for k in names],
            return_exceptions=True)
        for k, url in zip(names, res):
            if isinstance(url, str) and url:
                keep[providers._DDUO_LINE_NAMES.get(k, k)] = t.sources[k]
        if not keep:
            return None
        t.sources = keep
        return t

    async def _fill_brief_lines(self, source: dict, briefs: list[dict]) -> None:
        """按需给交错流条目补真实播放线路。

        drpy 规则源 / dduo 私有源的分类、榜单列表页不带 vod_play_url，若不补，
        brief.lines 为空，客户端点开只能看到网盘兜底卡（不可播）。这里只补当前
        窗口内缺线路的条目，并把结果回写进交错流条目（同一 dict 引用），后续翻页
        与重启后直接命中，不会再重复请求详情。

        1.4.31：dduo 也从“页级逐条补”改为“窗口级补”——深翻时页级补详情是
        纯浪费（翻 8 页 = 160 次详情请求，实际只展示 22 条）。
        """
        if not source or not briefs:
            return
        if _is_dduo(source):
            await self._fill_dduo_lines(source, briefs)
            return
        if not source.get("drpy"):
            return
        import drpy
        site = providers._drpy_site(source)
        todo: list[tuple[dict, str]] = []
        for b in briefs:
            if b.get("lines"):
                continue
            oid = str(b.get("online_id") or "")
            vid = oid.split(":", 1)[1] if ":" in oid else ""
            if vid:
                todo.append((b, vid))
        if not todo:
            return

        async def one(b: dict, vid: str):
            key = (source.get("id", ""), vid)
            hit = _drpy_detail_cache.get(key)
            patch = hit[1] if hit and time.monotonic() - hit[0] < DRPY_DETAIL_TTL else None
            if patch is None:
                async with _DRPY_DETAIL_SEM:
                    try:
                        det = await asyncio.wait_for(
                            asyncio.to_thread(drpy.detail, site, vid), timeout=12)
                    except Exception:
                        det = None
                if not isinstance(det, dict) or not det.get("vod_play_url"):
                    return
                patch = {k: det[k] for k in ("vod_play_url", "vod_play_from",
                                             "vod_remarks", "vod_pic", "vod_year",
                                             "vod_area", "vod_content")
                         if det.get(k)}
                _drpy_detail_cache[key] = (time.monotonic(), patch)
            vod = {"vod_id": vid}
            vod.update(patch)
            try:
                t = providers.drpy_title_from_vod(source, vod)
            except Exception:
                return
            if not t.sources:
                return
            b["lines"] = {name: [e.__dict__ for e in eps]
                          for name, eps in t.sources.items()}
            if t.poster and not (b.get("poster") or "").strip():
                b["poster"] = t.poster
            if t.remarks and not b.get("remarks"):
                b["remarks"] = t.remarks

        await asyncio.gather(*[one(b, vid) for b, vid in todo],
                             return_exceptions=True)

    async def agg_window(self, members: list[str], offset: int,
                         limit: int) -> tuple[list[dict], int]:
        """聚合媒体库分页：成员独立库窗口 → 按片名+年份去重归并。

        分页稳定靠单调追加流：每轮向每个成员再取 _AGG_CHUNK 条，去重后追加到
        已确认序列末尾，第 N 页永远接着第 N-1 页。成员自身仍按各自独立库的
        轮次交错顺序供片，因此聚合库不会打乱原库的浏览顺序。
        """
        mem = [m for m in (members or []) if m]
        if not mem:
            return [], 0
        key = "agg::" + ",".join(sorted(mem))
        st = _AGG_STREAM.get(key)
        if st and time.time() - st["built"] > _AGG_STREAM_TTL:
            st = None
        if st is None:
            st = {"items": [], "seen": set(), "per": {}, "dead": set(),
                  "built": time.time(), "done": False, "empty_round": 0}
            _AGG_STREAM[key] = st
        need = int(offset) + int(limit)
        rounds = 0
        deadline = time.time() + 18.0
        while (not st["done"] and len(st["items"]) < need
               and rounds < 16 and time.time() < deadline):
            rounds += 1
            grew = False
            # 各成员并发取窗：串行会让首屏耗时按成员数累加（实测 3 张库串行
            # 首屏要 6s+），并发后只等最慢的那张。
            todo = [sid for sid in mem
                    if sid not in st["dead"] and len(st["items"]) < need]
            if not todo:
                break
            wins = await asyncio.gather(
                *[self._agg_member_page(sid, st) for sid in todo],
                return_exceptions=True)
            for sid, win in zip(todo, wins):
                if isinstance(win, Exception) or not win:
                    # 空窗可能是源站抖动（不是真的到底）：连续两轮才判死，
                    # 否则一次超时就会把该成员永久踢出聚合库。
                    if isinstance(win, Exception):
                        _log.debug("聚合库取窗失败 %s: %s", sid, win)
                    _tries = st.setdefault("tries", {})
                    _tries[sid] = int(_tries.get(sid, 0)) + 1
                    if _tries[sid] >= 2:
                        st["dead"].add(sid)
                    continue
                st.setdefault("tries", {})[sid] = 0
                st["per"][sid] = int(st["per"].get(sid, 0)) + len(win)
                for b in win:
                    k = agg_item_key(b)
                    if not k[0] or k in st["seen"]:
                        continue
                    st["seen"].add(k)
                    st["items"].append(b)
                    grew = True
                    if len(st["items"]) >= AGG_MAX_ITEMS:
                        st["done"] = True
                        break
            if not grew:
                st["empty_round"] += 1
                if st["empty_round"] >= 2 or len(st["dead"]) >= len(mem):
                    st["done"] = True
            else:
                st["empty_round"] = 0

        items = st["items"]
        total = len(items)
        if not st["done"]:
            # 未到底：给客户端一个“还能往后翻”的保守总数，滑到底会自动续取。
            total = max(len(items) + int(limit), int(offset) + int(limit))
        return [dict(b) for b in items[int(offset):int(offset) + int(limit)]], total

    async def _agg_member_page(self, sid: str, st: dict) -> list[dict]:
        """取单个成员库的一小段窗口（供聚合流并发调用）。"""
        off = int(st["per"].get(sid, 0))
        try:
            win, _tot = await asyncio.wait_for(
                self.standalone_window(sid, off, _AGG_CHUNK), timeout=14.0)
        except Exception:  # noqa: BLE001
            return []
        return [b for b in (win or []) if isinstance(b, dict)]

    @staticmethod
    def agg_total_cached(members: list[str]) -> int:
        """已预热归并流的条目数（只读缓存，绝不触发联网，供 mediadb/sum 用）。"""
        mem = [m for m in (members or []) if m]
        if not mem:
            return 0
        st = _AGG_STREAM.get("agg::" + ",".join(sorted(mem)))
        if not st:
            return 0
        if time.time() - st.get("built", 0) > _AGG_STREAM_TTL:
            return 0
        return len(st.get("items") or [])

    @staticmethod
    def agg_reset(members: list[str]) -> None:
        """成员变更/强制刷新时清掉归并流。"""
        key = "agg::" + ",".join(sorted([m for m in (members or []) if m]))
        _AGG_STREAM.pop(key, None)

    async def standalone_window(self, scope: str, offset: int,
                                limit: int, *, with_details: bool = True) -> tuple[list[dict], int]:
        """单源独立库：把该源的电影/剧/动漫/综艺按轮次交错成一条“最近更新”流。

        返回 (brief 列表, 估算 total)。四类各取 offset..offset+limit 的窗，
        再按排名轮次合并去重，最后按全局 offset 切片。
        结果按 (scope, offset, limit) 短时缓存，避免客户端重复打开媒体库时
        每次都跨四类重新深翻（实测 1~5s）并与二级目录搜索争抢连接池。
        """
        key = (scope, int(offset), int(limit))
        now = time.time()
        with self._lock:
            hit = self._standalone_cache.get(key)
        if hit and now - hit[0] < STANDALONE_WINDOW_TTL:
            window = list(hit[1])
            return (await self._standalone_details(scope, window) if with_details else window), hit[2]
        src = self._source_by_id(scope)
        pool = self._filter_pool(scope, self._standalone_pool(src))
        cats = [c for c in pool if self.available(c, scope)]
        if not cats:
            return [], 0
        fixed = _standalone_fixed_total()
        now = time.time()
        with self._lock:
            hit = self._standalone_cache.get(key)
            _hit_ttl = STANDALONE_FIRST_TTL if int(offset) == 0 \
                else STANDALONE_WINDOW_TTL
            if hit and now - hit[0] < _hit_ttl:
                # 缓存里存的是“当时估算的 total”。固定条数模式只认“确认到底”，
                # 不用单次 pagecount 估算压数字，避免 2000/3000 来回跳。
                _tot = hit[2]
                if fixed:
                    _tot = min(int(fixed), STANDALONE_MAX)
                    _st = _STANDALONE_STREAM.get(scope) or {}
                    if _st.get("exhausted") or not _st.get("rot"):
                        _n = len(_st.get("items") or [])
                        if _n:
                            _tot = min(_tot, _n)
                else:
                    _cap = self._standalone_true_total(scope, cats)
                    _st = _STANDALONE_STREAM.get(scope)
                    _n = len((_st or {}).get("items") or [])
                    _tot = int(_cap) if _cap is not None else max(_tot, _n)
                self._standalone_prefetch_next(scope, offset, limit)
                self._standalone_probe_update(scope, cats)
                return list(hit[1]), _tot
        if fixed:
            # 与 _standalone_eff_total 同一口径：只有确认到底才提前结束翻页，
            # 否则固定条数（如 3000）不能被单次 pagecount 估算压成 1200。
            _eff0 = min(int(fixed), STANDALONE_MAX)
            _st0 = _STANDALONE_STREAM.get(scope) or {}
            if _st0.get("exhausted") or not _st0.get("rot"):
                _n0 = len(_st0.get("items") or [])
                if _n0:
                    _eff0 = min(_eff0, _n0)
            if int(offset) >= _eff0:
                # 已翻完（固定上限或真实条数）：返回空窗，客户端按空页自然停止。
                return [], _eff0
        end = offset + limit
        if fixed:
            end = min(end, fixed)
        st = await self._standalone_extend(
            scope, cats, end, budget=22.0)
        if len(st["items"]) < end and st["rot"]:
            st = await self._standalone_extend(scope, cats, end, budget=10.0)
        window = st["items"][offset:end]
        if fixed:
            # 固定条数就是对外承诺的上限；只有“确认源站翻到底”才收敛成真实条数。
            # 单次 pagecount 估算/单页没抓满都不能压数字（源站抖动、分类可用数
            # 变化都会让 2000/3000 随机跳）。
            total = min(fixed, STANDALONE_MAX)
            if st.get("exhausted") or not st["rot"]:
                _n = max(len(st["items"]), int(st.get("n_hi") or 0))
                if _n:
                    total = min(total, _n)
        elif st["rot"]:
            # 与 total() 同一口径：确认到底/页数可信才用估算值，
            # 否则回退“已抓条数 + 各类一页”，不再出现 250×20=5000 的假总数。
            cap = self._standalone_true_total(scope, cats, st)
            total = int(cap) if cap is not None \
                else self._standalone_est_total(scope, cats)
            total = max(min(total, STANDALONE_MAX),
                        len(st["items"]), int(st.get("n_hi") or 0))
        else:
            # 各类都到底：以实际条数为准，不再给虚假的 1200
            total = max(len(st["items"]), int(st.get("n_hi") or 0))
        # 线路补全：只补本窗口缺线路的条目（同一 dict 引用，回写进交错流）
        try:
            await self._fill_brief_lines(src, window)
        except Exception:  # noqa: BLE001
            pass
        if _is_dduo(src):
            # 多多私有源：只有白名单线路（BBA/PAN1/NBY/qsvip）能在网页端解码。
            # 详情确认拿不到白名单线路的条目（新片常只挂 CO4K）点开必失败，
            # 踢出窗口并用后面的条目补满，保证“看得见的都能播”。最多补一轮；
            # 每轮只多抓一两页源站（单页约 0.5s），补线受 4.5s 预算约束。
            # 客户端按 page*page_size 固定推进 offset，窗口少给就会“跳片”，
            # 所以踢掉不可播条目后必须继续往后抓、补满到 limit（源到底除外）。
            _deadline = time.time() + 14.0
            _rounds = 4 if _dduo_probe_ready() else 0
            for _round in range(_rounds):
                _bad = [b.get("guid") for b in window
                        if b.get("_line_miss") or not b.get("lines")]
                if not _bad or time.time() > _deadline:
                    break
                _bad_set = {g for g in _bad if g}
                st["items"] = [b for b in st["items"]
                               if b.get("guid") not in _bad_set]
                if len(st["items"]) < end and st["rot"]:
                    _left = max(2.0, _deadline - time.time())
                    st = await self._standalone_extend(
                        scope, cats, end, budget=min(8.0, _left))
                window = st["items"][offset:end]
                if len(window) >= limit and not any(
                        not b.get("lines") for b in window):
                    break
                try:
                    await self._fill_brief_lines(src, window)
                except Exception:  # noqa: BLE001
                    pass
            for _b in st["items"]:
                _b.pop("_line_miss", None)
            # 两轮补满后还有个别条目没补到线路（详情超预算/源站抖动）：这类
            # 也不留给用户，确保点开的每一条都能播。窗口可能因此短于 limit，
            # 属预期（客户端会继续下翻）。
            if _dduo_probe_ready() and any(
                    not b.get("lines") for b in window):
                _win_g = {b.get("guid") for b in window}
                st["items"] = [b for b in st["items"]
                               if b.get("guid") not in _win_g
                               or b.get("lines")]
                window = st["items"][offset:end]
        # 海报预热：TMDB 图床不可达，提前把窗口内条目的豆瓣海报灌进缓存，
        # 海报墙第二轮起就是真海报（首轮仍有片名海报兜底，不会空图）。
        try:
            import douban
            if douban.enabled():
                for _b in window[:24]:
                    if "image.tmdb.org" in (_b.get("poster") or ""):
                        douban.prefetch(_b)
        except Exception:
            pass
        # 写短时缓存（限制条目数，避免长会话下无限增长）。
        # 空窗口不入缓存：慢源一次抓取超时不应把该分页冻结 5 分钟，
        # 否则用户滑到第二页会看到“空库”且刷新也无效。
        with self._lock:
            if window:
                self._standalone_cache[key] = (time.time(), list(window), total)
            if len(self._standalone_cache) > 256:
                for _k in list(self._standalone_cache)[:128]:
                    self._standalone_cache.pop(_k, None)
        return (await self._standalone_details(scope, window) if with_details else window), total

    def _stream_path(self) -> str:
        # 走 state_paths：与升级保留的 repo/state 同目录（旧数据可原地读取）
        try:
            import state_paths
            return os.path.join(state_paths.data_dir(), "standalone_stream.json")
        except Exception:  # noqa: BLE001
            return os.path.join(os.path.dirname(os.path.dirname(
                os.path.abspath(__file__))), "state", "standalone_stream.json")

    def _load_stream_raws(self) -> dict:
        """读取 state 里的全部库流槽（兼容旧版单库格式）。

        解析结果缓存在内存：保存时只改缓存再异步落盘，不再每次整份读盘。
        """
        if self._stream_raws is not None:
            return self._stream_raws
        try:
            with open(self._stream_path(), "r", encoding="utf-8") as f:
                raw = json.load(f)
        except Exception:  # noqa: BLE001
            self._stream_raws = {}
            return self._stream_raws
        if int(raw.get("v") or 0) >= 2 and isinstance(raw.get("scopes"), dict):
            self._stream_raws = dict(raw["scopes"])
        else:
            sc = raw.get("scope")
            self._stream_raws = {sc: raw} if sc else {}
        return self._stream_raws

    def _st_from_raw(self, raw: dict, cats: list[str]) -> dict | None:
        """把落盘的单库流还原成内存状态；cats 不一致/过期/损坏返回 None。"""
        try:
            if not isinstance(raw, dict) or not cats:
                return None
            if raw.get("cats") != list(cats):
                return None
            if time.time() - float(raw.get("built") or 0) >= STANDALONE_STREAM_TTL:
                return None
            items = [b for b in (raw.get("items") or []) if isinstance(b, dict)]
            # 空库也恢复状态：保留 cap_hi（历史可信估算）并让
            # _standalone_extend 的自愈分支把轮次补回来，避免重启后
            # 该库一直显示 0 条直到缓存过期。
            if not items and not raw.get("rot"):
                return None
            return {"items": items,
                    "seen": {b.get("guid") for b in items if b.get("guid")},
                    "cur": {c: int((raw.get("cur") or {}).get(c) or 0) for c in cats},
                    "rot": [c for c in (raw.get("rot") or cats) if c in cats],
                    "order": int(raw.get("order") or 0), "cats": list(cats),
                    "built": float(raw.get("built") or 0),
                    "exhausted": bool(raw.get("exhausted")),
                    "cap_hi": int(raw.get("cap_hi") or 0),
                    "n_hi": int(raw.get("n_hi") or 0),
                    "checked": float(raw.get("checked") or raw.get("built") or 0),
                    "idle": int(raw.get("idle") or 0)}
        except Exception:  # noqa: BLE001
            return None

    def _load_standalone_stream(self, scope: str, cats: list[str]) -> dict | None:
        return self._st_from_raw(self._load_stream_raws().get(scope), cats)

    def _load_standalone_streams(self) -> None:
        """启动即恢复所有独立库的持久化流，并回填首屏窗口缓存。

        否则重启/升级后 _standalone_cache 全空：媒体库接口取不到海报，
        海报墙要等逐库预热才有图，用户看到的就是“每次更新后海报墙又卡又空”。
        持久化的 items 本身已带前 600 条线路与海报，直接顶上即可。
        """
        try:
            raws = self._load_stream_raws()
            now = time.time()
            for scope, raw in list(raws.items()):
                cats = [c for c in ((raw or {}).get("cats") or []) if c]
                st = self._st_from_raw(raw, cats)
                if st is None:
                    continue
                scope = str(scope)
                _STANDALONE_STREAM[scope] = st
                items = st["items"]
                if not items:
                    continue
                total = max(len(items), int(st.get("n_hi") or 0))
                # 首屏 22 条先入短缓存：媒体库列表/独立库打开立即命中，
                # 不再走跨四类深翻与逐条补详情。
                with self._lock:
                    self._standalone_cache[(scope, 0, 22)] = (
                        now, list(items[:22]), total)
        except Exception:  # noqa: BLE001
            pass

    def standalone_stream_ready(self, scope: str) -> bool:
        """该库是否已有启动恢复/本次运行构建的交错流（供启动预热降载）。"""
        st = _STANDALONE_STREAM.get(scope)
        return bool(st and st.get("items"))

    def _save_standalone_stream(self, scope: str, st: dict,
                                force: bool = False) -> None:
        try:
            now = time.time()
            # “确认到底”是低频且关键的状态：即使还在 3 秒写入节流窗口内
            # 也必须落盘，否则重启后总数会退回虚高的固定条数。
            force = force or (bool(st.get("exhausted"))
                              and not st.get("_exh_saved"))
            if not force and now - float(st.get("saved") or 0) < 3:
                return
            st["saved"] = now
            if st.get("exhausted"):
                st["_exh_saved"] = True
            if not st.get("built"):
                st["built"] = now
            # 多库共存：JS/PY 源可能建了多张独立库，各自一条流；只写单槽会
            # 互相覆盖，导致除最后一个库外重启后都要重新拉取。
            raws = self._load_stream_raws()
            # 体积控制：条目全量保留（保证翻页连续、不漏片），但只有前 600 条
            # 保留剧集线路（每条可达十几 KB），其余落盘时剥掉 lines，由
            # _fill_brief_lines 在翻到时按需补回。
            _items = []
            for _i, _b in enumerate(st["items"][:STANDALONE_MAX]):
                if _i < 600 or not _b.get("lines"):
                    _items.append(_b)
                else:
                    _items.append({k: v for k, v in _b.items() if k != "lines"})
            raws[scope] = {
                "scope": scope, "built": st["built"], "cats": st["cats"],
                "items": _items, "cur": st["cur"],
                "rot": st["rot"], "order": st["order"],
                "exhausted": bool(st.get("exhausted")),
                "cap_hi": int(st.get("cap_hi") or 0),
                "n_hi": max(int(st.get("n_hi") or 0), len(st["items"])),
                "checked": float(st.get("checked") or st["built"]),
                "idle": int(st.get("idle") or 0)}
            # 只保留最近活跃的 6 个库，其余按 built 淘汰
            _keep = sorted(raws.items(),
                           key=lambda kv: float((kv[1] or {}).get("built") or 0)
                           )[-6:]
            data = {"v": 2, "scopes": {k: v for k, v in _keep}}
            self._stream_raws = dict(data["scopes"])
            self._stream_dirty = True
            # 落盘改后台线程：几 MB 的 JSON 序列化+写盘不能占着事件循环，
            # 否则独立库窗口构建完一保存，海报墙请求就被卡住。
            self._flush_stream_state()
        except Exception:  # noqa: BLE001
            pass

    def _flush_stream_state(self) -> None:
        """单飞异步写 standalone_stream.json；忙时置脏，写完再补一次。"""
        if not self._stream_save_lock.acquire(blocking=False):
            self._stream_dirty = True
            return
        self._stream_dirty = False
        data = {"v": 2, "scopes": dict(self._stream_raws or {})}
        path = self._stream_path()

        def _work():
            try:
                tmp = path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False)
                os.replace(tmp, path)
            except Exception:  # noqa: BLE001
                pass
            finally:
                self._stream_save_lock.release()
                if self._stream_dirty:
                    self._flush_stream_state()

        threading.Thread(target=_work, daemon=True, name="stream-save").start()

    def _standalone_stream_state(self, scope: str, cats: list[str]) -> dict:
        st = _STANDALONE_STREAM.get(scope)
        if st is None or st.get("cats") != list(cats):
            st = self._load_standalone_stream(scope, cats)
            if st is None:
                st = {"items": [], "seen": set(), "cur": {c: 0 for c in cats},
                      "rot": list(cats), "order": 0, "cats": list(cats),
                      "exhausted": False, "checked": 0.0, "idle": 0,
                      "n_hi": 0}
            _STANDALONE_STREAM[scope] = st
        return st

    async def _standalone_extend(self, scope: str, cats: list[str],
                                 need: int, budget: float | None = None) -> dict:
        """把交错流追加到 need 条：各类并行取窗，再按轮次交错追加（顺序单调稳定）。

        budget 是本次请求的总时间预算；深跳一次抓不完就返回已有部分（页短一点），
        由后续请求/预取继续补齐，避免一页等 60 秒。
        """
        st = self._standalone_stream_state(scope, cats)
        items, seen, cur, rot = st["items"], st["seen"], st["cur"], st["rot"]
        # 自愈：上一轮若因抓取异常把活跃类清空且条目为空，这里恢复轮次，
        # 否则该库会永久停在 0 条，直到服务重启或流缓存过期。
        if not rot and not items:
            st["rot"] = list(cats)
            st["cur"] = {c: 0 for c in cats}
            st["exhausted"] = False   # 否则总数永远是 0，窗口直接返回空页，救不回来
            st["idle"] = 0
            st.pop("stall", None)
            rot, cur = st["rot"], st["cur"]
        deadline = time.time() + float(budget or 60)
        start_len = len(items)
        # 本轮是否真的发起过抓取。用户反复打开同一页（条目已够本窗口）时
        # for 循环一次都不进，此时“没有新增”是正常的，不能当成“库到底了”
        # 去累计 idle、更不能把总数收敛成已抓条数（这就是设置 2000 条却
        # 越打开越少的原因）。
        attempted = False
        for _round in range(12):
            if len(items) >= need or not rot or len(items) >= STANDALONE_MAX:
                break
            remain = deadline - time.time()
            if remain <= 0.5:
                break
            per = max(6, (int(need) - len(items) + len(rot) - 1) // len(rot) + 6)
            attempted = True
            tasks = {c: asyncio.create_task(self.get_window(c, cur[c], per, scope))
                     for c in rot}
            _done, _pending = await asyncio.wait(
                set(tasks.values()), timeout=min(STANDALONE_WINDOW_TIMEOUT, remain))
            for _t in _pending:
                _t.cancel()
            bufs: dict[str, list[dict]] = {}
            _done_cats: set[str] = set()
            for c, t in tasks.items():
                if t in _done and not t.cancelled() and t.exception() is None \
                        and isinstance(t.result(), list):
                    bufs[c] = t.result()
                    _done_cats.add(c)
                else:
                    bufs[c] = []
            before = len(items)
            idx = {c: 0 for c in rot}
            added = {c: 0 for c in rot}
            while len(items) < need and len(items) < STANDALONE_MAX:
                moved = False
                for c in list(rot):
                    arr = bufs.get(c) or []
                    if idx[c] >= len(arr):
                        continue
                    b = arr[idx[c]]
                    idx[c] += 1
                    cur[c] += 1
                    moved = True
                    g = b.get("guid")
                    if g and g in seen:
                        continue
                    if g:
                        seen.add(g)
                    items.append(b)
                    added[c] = added.get(c, 0) + 1
                if not moved:
                    break
            # 只有“本次取窗成功却返回空”才算该类到底；超时/取消不算，
            # 免得把慢源误判成结束，也避免再 await 一次探针把请求拖到超时。
            # 另：源站分页实际是“同一页反复返回同一批条目”时（规则源常见），
            # 连续两轮零新增也判定到底，否则 total 会一直虚高、深翻永远空转。
            _stall = st.setdefault("stall", {})
            for c in list(rot):
                if c not in _done_cats:
                    continue
                if not bufs.get(c):
                    rot.remove(c)
                    _stall.pop(c, None)
                    continue
                if not added.get(c):
                    _stall[c] = int(_stall.get(c) or 0) + 1
                    if _stall[c] >= 6:
                        rot.remove(c)
                        _stall.pop(c, None)
                else:
                    _stall[c] = 0
            if len(items) == before:
                break
        # 到底判定：所有大类都被移出轮次（真翻到末页），或连续多次请求都没
        # 新增且每个大类都已翻完源站分页。只有确认到底才允许把“固定条数”
        # 收敛成真实条数，慢源一次超时不会被误判成库里只有几十条。
        st["grew"] = len(items) > start_len
        if not rot:
            st["exhausted"] = True
            st["idle"] = 0
        elif not attempted:
            # 本轮没有触发抓取（条目已够当前窗口）：状态保持原样。
            # 反复打开媒体库首页不应该被误判成“翻不到新条目”。
            pass
        elif len(items) <= start_len:
            st["idle"] = int(st.get("idle") or 0) + 1
            # 每个活跃大类都已翻到源站末页、且这轮没有任何新增：确认到底。
            if all(self._cat_drained(scope, c, cur) for c in rot):
                st["exhausted"] = True
        else:
            st["idle"] = 0
            st["exhausted"] = False
        st["n_hi"] = max(int(st.get("n_hi") or 0), len(items))
        self._save_standalone_stream(scope, st)
        return st

    def _standalone_probe_update(self, scope: str, cats: list[str]) -> None:
        """后台探测源站更新：只重抓各类第 1 页，有新 guid 才插到流头部。

        列表请求永远先回上次持久化的结果（秒开）；源站没更新就不动缓存，
        真正做到“只有资源更新时才更新”，而不是每次打开都重抓。
        """
        st = _STANDALONE_STREAM.get(scope)
        if st is None:
            return
        now = time.time()
        if not st.get("built"):
            st["checked"] = now
            return
        # 刚建/刚扩展完的流不探测：本次请求已经抓过源站首页。
        if now - float(st.get("built") or 0) < 60:
            return
        if now - float(st.get("checked") or st.get("built") or 0) \
                < _STANDALONE_PROBE_GAP:
            return
        if scope in _STANDALONE_PROBE:
            return
        _STANDALONE_PROBE.add(scope)

        async def _run():
            added = 0
            try:
                for c in [c for c in (st.get("rot") or cats) if c]:
                    try:
                        rows = await asyncio.wait_for(
                            self._load_page(scope, c, 1), timeout=12.0)
                    except Exception:  # noqa: BLE001
                        continue
                    if not rows:
                        continue
                    seen = st.setdefault("seen", set())
                    fresh = [b for b in rows
                             if b.get("guid") and b["guid"] not in seen]
                    if not fresh:
                        continue
                    for b in fresh:
                        seen.add(b["guid"])
                    st["items"][0:0] = fresh
                    added += len(fresh)
                st["checked"] = time.time()
                if added:
                    # 有更新才让窗口缓存失效，下一秒打开就是新资源
                    with self._lock:
                        for k in list(self._standalone_cache):
                            if k[0] == scope:
                                self._standalone_cache.pop(k, None)
                    _log.info("standalone probe scope=%s new=%d", scope, added)
                self._save_standalone_stream(scope, st, force=True)
            except Exception:  # noqa: BLE001
                pass
            finally:
                _STANDALONE_PROBE.discard(scope)

        asyncio.create_task(_run())

    def _standalone_prefetch_next(self, scope: str, offset, limit) -> None:
        """后台预取下一页（最多领先用户 2 页），让连续滚动命中缓存。"""
        try:
            offset = int(offset); limit = int(limit)
            if limit <= 0:
                return
            nxt = offset + limit
            _fx = _standalone_fixed_total()
            if _fx and nxt >= _fx:
                return
            if nxt > _STANDALONE_USER_MAX.get(scope, 0) + 3 * limit:
                return
            pkey = (scope, nxt, limit)
            if pkey in _STANDALONE_PREF:
                return
            with self._lock:
                hit = self._standalone_cache.get(pkey)
            if hit and time.time() - hit[0] < STANDALONE_WINDOW_TTL:
                return
            _STANDALONE_PREF.add(pkey)
            _log.debug("standalone prefetch scope=%s offset=%s", scope, nxt)

            async def _run():
                try:
                    await self.standalone_window(scope, nxt, limit, _prefetch=True)
                except Exception:  # noqa: BLE001
                    pass
                finally:
                    _STANDALONE_PREF.discard(pkey)

            asyncio.create_task(_run())
        except Exception:  # noqa: BLE001
            pass

    def _standalone_pool(self, src: dict | None) -> list[str]:
        """单源独立库参与交错的大类：常规四类 + 短剧类（有则收录）+ 授权成人类。

        短剧/漫剧/AI 剧/热播榜走 SHORT_CAT，只在本源独立库出现；它们不在
        CATS 里，因此永远不会被跨源「海量四库」收录。
        """
        pool = CATS + [SHORT_CAT]
        if _adult_on() and src and src.get("adult"):
            pool.append(ADULT_CAT)
        return pool

    def standalone_available(self, scope: str) -> bool:
        src = self._source_by_id(scope)
        pool = self._filter_pool(scope, self._standalone_pool(src))
        return any(self.available(c, scope) for c in pool)


catalog = Catalog()


def flush() -> None:
    """模块级幂等 flush（app.py lifespan 调 getattr(catalog, 'flush', ...)）。"""
    try:
        catalog.flush()
    except Exception:
        pass


def _scope_filter(source: dict | None) -> dict:
    """源级展示口径：catalog_filter 只作用于该源自己的独立库。"""
    if not isinstance(source, dict):
        return {}
    flt = source.get("catalog_filter")
    return flt if isinstance(flt, dict) else {}


def _meta_pass(meta: dict, cat: str, flt: dict) -> bool:
    """年份区间 + 国产剧地区判定；拿不到年份时按 require_year 决定去留。"""
    # 短剧/综艺不是用户要的“国产电视剧/电影/动漫”，陆剧分类首页常混入短剧。
    _cls = str(meta.get("cls") or "")
    if cat in CATS and any(_k in _cls for _k in ("短剧", "综艺")):
        return False
    year = str(meta.get("year") or "")
    if year.isdigit():
        ymin = int(flt.get("year_min") or 0)
        ymax = int(flt.get("year_max") or 9999)
        if not (ymin <= int(year) <= ymax):
            return False
    elif flt.get("require_year"):
        return False
    if cat == "tv" and flt.get("cn_tv"):
        blob = (meta.get("area") or "") + " " + (meta.get("cls") or "")
        if not any(k in blob for k in ("大陆", "中国", "内地", "国产", "陆剧")):
            return False
    return True


def _is_dduo(source) -> bool:
    """config.all_sources() 不保留 dduo 专有字段，故按固定源 id 兜底判定。"""
    if not isinstance(source, dict):
        return False
    return bool(source.get("dduo")) or str(source.get("id") or "") == "dduo"


def drpy_vod_meta(vod: dict) -> dict:
    """解析 drpy 详情里的 分类/地区/年份。

    独播库规则把详情页摘要行（分类：X 地区：Y 年份：Z）整段塞进 vod_year，
    直接当成年份展示会出现长文本、也让豆瓣按年份匹配全部落空，这里拆开。
    """
    if not isinstance(vod, dict):
        return {}
    txt = " ".join(str(vod.get(k) or "")
                   for k in ("vod_year", "vod_remarks", "vod_area"))
    out = {}
    cls = _meta_from_text(txt, "分类")
    area = _meta_from_text(txt, "地区")
    year = ""
    _ym = re.search(r"年份[:：]\s*(\d{4})", txt)
    if _ym:
        year = _ym.group(1)
    if not year.isdigit():
        m = re.search(r"(19|20)\d{2}", txt)
        year = m.group(0) if m else ""
    if cls:
        out["cls"] = cls
    if area:
        out["area"] = area
    if year:
        out["year"] = year[:4]
    return out


async def _drpy_fill_details(source: dict, vods: list, limit: int) -> None:
    """给 drpy 列表页条目补详情（取 vod_play_url），原地更新 vods。

    单条 6s 超时、按 (源, vod_id) 缓存 30 分钟；补失败或无剧集的条目保持
    无线路，由 _briefs_from_vods 丢弃，避免出现点开不能播的空卡。
    """
    import drpy
    todo = [v for v in vods[:limit] if isinstance(v, dict) and v.get("vod_id")]
    if not todo:
        return
    site = providers._drpy_site(source)

    async def one(v: dict):
        vid = str(v.get("vod_id") or "")
        key = (source.get("id", ""), vid)
        hit = _drpy_detail_cache.get(key)
        if hit and time.monotonic() - hit[0] < DRPY_DETAIL_TTL:
            v.update(hit[1])
            return
        async with _DRPY_DETAIL_SEM:
            try:
                det = await asyncio.wait_for(
                    asyncio.to_thread(drpy.detail, site, vid), timeout=12)
            except Exception:
                det = None
        if not isinstance(det, dict) or not det.get("vod_play_url"):
            return
        patch = {k: det[k] for k in ("vod_play_url", "vod_play_from", "vod_remarks",
                                     "vod_pic", "vod_year", "vod_area", "vod_content")
                 if det.get(k)}
        # 独播库规则会把详情摘要行（分类：X 地区：Y 年份：Z）同时写进 vod_year
        # 和 vod_remarks。若原样覆盖，海报卡备注就变成「分类：…」，看起来像分类
        # 目录；这里保留列表页的真实备注（如「更新至44集」），只让 vod_year
        # 继续供 drpy_vod_meta 解析分类/地区/年份。
        if _is_meta_blob(patch.get("vod_remarks")):
            patch.pop("vod_remarks", None)
        if _is_meta_blob(patch.get("vod_area")):
            patch.pop("vod_area", None)
        v.update(patch)
        _drpy_detail_cache[key] = (time.monotonic(), patch)

    await asyncio.gather(*[one(v) for v in todo], return_exceptions=True)


async def _dduo_fill_details(source: dict, vods: list, limit: int) -> None:
    """给多多列表页条目补详情（拿 vod_play_from/vod_play_url），原地更新 vods。"""
    import dduo
    todo = [v for v in vods[:limit] if isinstance(v, dict) and v.get("vod_id")]
    if not todo:
        return
    lim = asyncio.Semaphore(8)

    async def one(client, v):
        async with lim:
            try:
                det = await dduo.get_detail(client, source, str(v.get("vod_id")))
            except Exception:
                det = None
        if not isinstance(det, dict) or not det:
            return
        keep_rm = v.get("vod_remarks")
        v.update(det)
        if not v.get("vod_remarks") and keep_rm:
            v["vod_remarks"] = keep_rm

    try:
        async with netutil.pooled_async_client(verify=False, timeout=HTTP_TIMEOUT) as client:
            await asyncio.gather(*[one(client, v) for v in todo],
                                 return_exceptions=True)
    except Exception:
        return


_DRPY_DETAIL_SEM = asyncio.Semaphore(10)


def _meta_from_text(txt: str, key: str) -> str:
    """从「分类：陆剧地区：大陆年份：2026」这类拼接串里取字段。"""
    m = re.search(key + r"[:：]\s*(.+?)\s*(?=(?:分类|地区|年份|语言|备注)[:：]|$)", txt)
    return (m.group(1) or "").strip() if m else ""


def _is_meta_blob(txt) -> bool:
    """判断是否为独播库这类「分类：X地区：Y年份：Z」详情摘要串。"""
    return bool(_META_BLOB_RE.search(str(txt or "")))


_META_BLOB_RE = re.compile(r"(?:分类|地区|年份)[:：]")


# ---- 以下为 1.4.116 的独立库分类探测（合并自上游，2026-12-06）----
def _indie_cat(name: str, adult_allowed: bool = False) -> str | None:
    """独立库分类归属：用户在管理页显式勾选的分类不受"短剧/综艺"等排除词限制，
    但红线与成人分类仍然排除；无法归类时归入电影桶，避免整库因归类失败而空白。
    """
    n = (name or "").strip()
    if not n or is_redline(n) or _is_adult_category(n):
        return None
    return classify(n) or "movie"

async def _drpy_class_list(source: dict) -> list[dict]:
    """drpy(JS) 源分类表：走规则 home()，不受苹果 CMS ac=list 约束。"""
    import drpy
    try:
        home = await asyncio.wait_for(
            asyncio.to_thread(drpy.home, providers._drpy_site(source)), timeout=20)
    except Exception:
        return []
    # 探活与建库同一口径：class 为空时回退 filters 里的分类维度，
    # 否则 filter-only 源探活能过、独立库却因“没有分类”建不起来。
    return [{"type_id": c["type_id"], "type_name": c["type_name"], "type_pid": "0"}
            for c in drpy.classes_from_home(home)]

def _cms_base(api: str) -> str:
    """苹果 CMS 请求根地址。JSON 源沿用去 /at/json 的旧行为；XML 源保留原接口
    （XML 接口同样接受 ac 参数，去掉 /at/ 段在部分站会返回不同线路集合）。"""
    s = (api or "").split("?")[0]
    if "/at/xml" in s.lower():
        return s
    return s.split("/at/json")[0]

def _cms_json_api(api: str) -> str:
    """XML 源对应的 JSON 接口（探测分类时要用结构化 type_id_1 判断父子）。"""
    s = (api or "").split("?")[0]
    if "/at/xml" in s.lower():      # 含 /at/xml/ 与 /at/xmlsea/
        return re.sub(r"/at/(xml|xmlsea)/?$", "/at/json/", s, flags=re.I)
    return s

def _cms_payload(text: str) -> dict | None:
    """解析采集响应：苹果CMS JSON → XML(RSS) → 其他 CMS 结构归一。

    归一后统一为 {page, pagecount, total, list:[vod_*]}，分类深翻无需再区分站点。
    """
    if not text:
        return None
    if not text.lstrip().startswith("<"):
        try:
            j = json.loads(text.lstrip("\ufeff"))
            if isinstance(j, dict):
                if isinstance(j.get("list"), list):
                    return j
                norm = cmscompat.norm_payload(j)
                return norm or j
        except Exception:
            pass
    j = providers.parse_cms_xml(text)
    if not isinstance(j, dict):
        return cmscompat.normalize_text(text)
    m = re.search(r'pagecount\s*=\s*"(\d+)"', text)
    if m:
        j["pagecount"] = int(m.group(1))
    return j

def _parse_xml_class_list(text: str) -> list[dict]:
    """解析 at/xml 的 <class><ty id pid>名称</ty></class> 分类表。"""
    if not text or "<" not in text:
        return []
    try:
        import xml.etree.ElementTree as ET
        root = ET.fromstring(text)
    except Exception:
        return []
    out = []
    for node in root.iter():
        if (node.tag or "").lower() not in ("ty",):
            continue
        name = (node.text or "").strip()
        tid = node.get("id") or ""
        if not name or not tid:
            continue
        out.append({"type_id": tid, "type_name": name,
                    "type_pid": node.get("pid") or "0"})
    return out

# 分类探测缓存/预算：正结果 12 小时、负结果 10 分钟；最多 80 个分类、6 并发、30s。
_PROBE_MAX_TID = 80
_PROBE_TTL = 12 * 3600
_PROBE_CONCURRENCY = 6
_PROBE_BUDGET = 30.0
_PROBE_CACHE: dict[str, tuple[float, list[dict], bool]] = {}

async def _probe_classes(client: httpx.AsyncClient, source: dict) -> list[dict]:
    api = str(source.get("api") or "")
    hit = _PROBE_CACHE.get(api)
    if hit and time.time() - hit[0] < (_PROBE_TTL if hit[2] else 600):
        return list(hit[1])
    sem = asyncio.Semaphore(_PROBE_CONCURRENCY)

    async def _one(base: str, tid: int):
        async with sem:
            # 走 providers.cms_list：detail / videolist 自动切换（苹果CMS10 用 videolist）
            j = await providers.cms_list(client, base, {"t": tid, "pg": 1},
                                         timeout=min(HTTP_TIMEOUT, 6.0))
        lst = (j or {}).get("list") or []
        if not lst:
            return None
        v = lst[0]
        name = str(v.get("type_name") or "").strip()
        if not name:
            return None
        try:
            real = int(v.get("type_id") or tid)
        except Exception:
            real = tid
        pid = v.get("type_id_1")
        if pid in (None, ""):
            pid = v.get("type_1") or 0
        try:
            pid = int(pid or 0)
        except Exception:
            pid = 0
        return {"type_id": real, "type_name": name, "type_pid": str(pid)}

    async def _sweep(base: str) -> list[dict]:
        try:
            res = await asyncio.gather(
                *[_one(base, t) for t in range(1, _PROBE_MAX_TID + 1)])
        except Exception:
            return []
        out, seen = [], set()
        for x in res:
            if not x or x["type_id"] in seen:
                continue
            seen.add(x["type_id"])
            out.append(x)
        return out

    bases = [_cms_json_api(api)]
    raw = _cms_base(api)
    if raw not in bases:
        bases.append(raw)
    out: list[dict] = []
    for base in bases:
        try:
            out = await asyncio.wait_for(_sweep(base), timeout=_PROBE_BUDGET)
        except Exception:
            out = []
        if out:
            break
    if out:
        # 无父子信息（XML 回退）时只缓存 10 分钟，之后重试带 type_id_1 的 JSON 变体
        has_pid = any(str(x.get("type_pid") or "0") not in ("", "0") for x in out)
        _PROBE_CACHE[api] = (time.time(), out, has_pid)
    return out
