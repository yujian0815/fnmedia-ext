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
import threading
import time
from pathlib import Path
from typing import Any
from collections import OrderedDict

import httpx

import netutil
import providers
from store import make_guid

PAGE_SIZE = 20
# 每个大类最多可浏览的页数（页数×20=条数）。250 页 ≈ 5000 部。
MAX_PAGES = 250
CLASS_REFRESH = 6 * 3600
PAGE_TTL = 10 * 60
# 空页（多为慢源抖动超时）只短缓存，避免该页被长时间冻结
EMPTY_TTL = 15
# standalone 独立库窗口结果的短缓存：挡住客户端重复打开媒体库的重复深翻
STANDALONE_WINDOW_TTL = 60
HTTP_TIMEOUT = 12.0
# 元数据专用轻量身份索引（不含 lines/播放目标，不参与选线或播放绑定）。
IDENTITY_STATE = Path(__file__).resolve().parent.parent / "state" / "catalog_identity.json"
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
    "倫理片": "伦理片", "倫理": "伦理",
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
_TV_KW = ("电视", "连续剧", "剧集", "美剧", "英剧", "韩剧", "日剧", "泰剧",
          "国产剧", "港台剧", "海外剧", "番剧")
# 明确排除的脏类（理论/福利/资讯/解说/预告/体育/短剧等）
_EXCLUDE_KW = ("理论", "福利", "写真", "午夜", "解说", "预告",
               "花絮", "资讯", "新闻", "体育", "赛事", "短剧", "漫剧", "AI",
               "演员", "音乐", "MV")

# 成人分类必须先于普通“XX片”归类判断。普通源直接排除；显式授权的
# 独立源可进入 ADULT_CAT，但任何情况下都不能泄漏进跨源海量四库。
_ADULT_CATEGORY_KW = (
    "伦理", "倫理", "情色", "情慾", "色情", "成人", "三级", "限制级", "风月", "福利",
    "写真", "午夜", "性爱", "性交", "女优", "乱伦", "熟女", "少妇",
    "人妻", "强奸", "迷奸", "偷拍", "淫", "巨乳", "探花", "调教",
    "车震", "近亲", "鬼父",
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

try:
    import features
except Exception:  # 兜底：独立运行/剥离异常时按公开（关闭）处理
    features = None


def _ethics_on() -> bool:
    """伦理片一级分类展示开关（管理台显式开启才可见；默认关）。硬红线不受其影响。"""
    try:
        from config import config
        return bool(config.get().get("catalog_ethics_enabled", False))
    except Exception:
        return False


def _adult_on() -> bool:
    return bool(getattr(features, "ADULT", False))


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


async def _fetch_class_list(client: httpx.AsyncClient, source: dict) -> list[dict]:
    data = await providers.cms_feed(client, _cms_listing_url(source), {"ac": "list"}, HTTP_TIMEOUT)
    classes = (data or {}).get("class")
    return classes if isinstance(classes, list) else []


async def _fetch_category_page(client: httpx.AsyncClient, source: dict,
                               type_id, page: int,
                               timeout: float = HTTP_TIMEOUT) -> tuple[list, int]:
    """Fetch a lightweight list page and its advertised page count."""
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
        self._fine_empty: dict[str, int] = {}
        # "scope:cat" -> [ {source_id, type_id, type_name, pagecount?} ]（首选在最前）
        # scope 为 AGG_SCOPE（跨源聚合）或某个 source_id（单源独立媒体库）。
        self._routes: dict[str, list[dict]] = {}
        self._updated = 0.0
        self._refreshing = False
        # key = (scope, cat, page)
        self._page_cache: dict[tuple, tuple[float, list[dict]]] = {}
        self._inflight: dict[tuple, asyncio.Future] = {}
        # "scope:cat" -> 去重缓冲（资源站分页会重复个别 vod）
        self._seen_guids: dict[str, set[str]] = {}
        self._dense: dict[str, list[dict]] = {}
        self._scanned_page: dict[str, int] = {}
        self._dense_count: dict[str, int] = {}
        # (sid, cat) -> [备用叶子 route...]（首选分类探测失败时 rescue 得到）
        self._fallbacks: dict[tuple[str, str], list[dict]] = {}
        # standalone 独立库窗口的短时结果缓存：key=(scope, offset, limit)，
        # 避免客户端重复打开同一媒体库时每次都跨四类重新深翻（实测 1~5s），
        # 同时与 folder 冷片搜索争抢事件循环/连接池。短 TTL 兼顾“最近更新”新鲜度。
        self._standalone_cache: dict[tuple, tuple[float, list, int]] = {}
        self._identity: "OrderedDict[str, dict]" = OrderedDict()
        self._identity_dirty = False
        self._identity_saved = 0.0
        # 快照加载必须在全部缓冲字典初始化之后：此前放在 __init__ 前段，
        # setdefault 触发 AttributeError 被静默吞掉，快照从未生效。
        self._load_fine_meta()
        self._load_dense()
        self._load_identity()

    def _load_identity(self) -> None:
        try:
            j = json.loads(IDENTITY_STATE.read_text())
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
            IDENTITY_STATE.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = _tf.mkstemp(dir=str(IDENTITY_STATE.parent),
                                  prefix=".catalog_identity.", suffix=".tmp")
            try:
                with _os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump({"items": rows}, f, ensure_ascii=False,
                              separators=(",", ":"))
                    f.flush()
                    _os.fsync(f.fileno())
                _os.replace(tmp, str(IDENTITY_STATE))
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
            self._scanned_page.clear()
            self._dense_count.clear()
            self._fallbacks.clear()
            self._standalone_cache.clear()
            self._identity.clear()
            self._identity_dirty = False
            try:
                IDENTITY_STATE.unlink(missing_ok=True)
            except Exception:
                pass

    @staticmethod
    def _scope_key(scope: str, cat: str) -> str:
        return f"{scope}:{cat}"

    def standalone_scopes(self) -> list[str]:
        """当前需要独立成库的源 id（来源配置中的 standalone 标记）。"""
        try:
            from config import config
            return [s["id"] for s in config.all_sources() if s.get("standalone")]
        except Exception:
            return []

    # -------------------------------------------------- 分类表 / 路由
    async def refresh_routes(self, sources: list[dict]) -> dict[str, Any]:
        # T4 浏览不是 CMS 深翻，绝不预展开云插件
        sources = [s for s in sources if s.get("kind") != "t4"]
        if self._refreshing:
            return self.status()
        self._refreshing = True
        try:
            async with netutil.async_client(verify=False, timeout=HTTP_TIMEOUT) as client:
                await asyncio.gather(
                    *[self._load_source_classes(client, s) for s in sources],
                    return_exceptions=True)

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

            async with netutil.async_client(verify=False, timeout=HTTP_TIMEOUT) as client:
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
                first = await asyncio.gather(
                    *[probe_one(sid, cat, all_by_cat[(sid, cat)][0])
                      for sid, cat in order],
                    return_exceptions=True)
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
                await asyncio.gather(*[rescue(s, c) for s, c in missing],
                                     return_exceptions=True)

            def routes_for_scope(scope: str) -> dict[str, list[dict]]:
                out: dict[str, list[dict]] = {}
                # 扩展分类只可能出现在单源作用域（该源显式授权），永不进聚合
                cats = CATS if (scope == AGG_SCOPE or not _adult_on()) else CATS + [ADULT_CAT]
                for cat in cats:
                    if scope == AGG_SCOPE:
                        # 扩展源只进自己的独立库。即使它提供普通分类，也绝不
                        # 参与跨源聚合，避免授权范围从独立库扩大到海量四库。
                        rs = [probed[(cat, sid)] for (c2, sid) in probed
                              if c2 == cat and not (
                                  self._source_by_id(sid) or {}).get("adult")]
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
            with self._lock:
                self._fine_dead.clear()
                self._fine_empty.clear()
                self._fine_meta = fine_meta
                # 清理已不再需要的作用域缓冲
                valid_keys = set(new_routes.keys())
                self._routes = new_routes
                for d in (self._seen_guids, self._dense, self._scanned_page):
                    for k in list(d.keys()):
                        if k not in valid_keys:
                            d.pop(k, None)
                self._updated = time.time()
            # 快照必须在路由提交之后落盘（否则冷启动 routes 为空→beta.17 式空壳），
            # 但磁盘 IO 移到锁外：_save_fine_meta 内部自取锁内快照，不阻塞事件循环。
            self._save_fine_meta()
            try:
                _bg_task(self._prewarm_fine())
            except Exception:
                pass
            warm_scopes = [sid for sid in self.standalone_scopes()
                           if any(self.available(c, sid) for c in
                                  (CATS + ([ADULT_CAT] if _adult_on() else [])))]
            for sid in warm_scopes:
                _bg_task(self.warm_standalone(sid))
        finally:
            self._refreshing = False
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
        if not norm:
            # 常规四类全空（红果短剧源特征）：独立库扩展类兜底建路由。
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

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "updated_at": int(self._updated),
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
            if scope == AGG_SCOPE and cat in self._fine_dead:
                return False
            return bool(self._routes.get(self._scope_key(scope, cat)))

    def _note_fine_result(self, cat: str, briefs: list) -> None:
        """首页连续两次为空才隐藏该细分类：一次慢源抖动不误删目录。

        恢复规则同样保守：任何一次非空首页都会清空计数并复活分类。
        """
        if cat not in self._fine_meta:
            return
        changed = False
        with self._lock:
            routes = self._routes.get(self._scope_key(AGG_SCOPE, cat)) or []
            # 首页已经过 4+4 条路由竞速与两轮回退，仍为空基本等同于该入口
            # 当前无内容；一次即隐藏，避免目录里长期留着点开必空的卡片。
            # 恢复：任何一次非空首页立即复活，分类路由刷新（6h）也会清空 dead。
            strikes = 1
            if briefs:
                self._fine_empty.pop(cat, None)
                if cat in self._fine_dead:
                    self._fine_dead.discard(cat)
                    changed = True
            else:
                n = self._fine_empty.get(cat, 0) + 1
                self._fine_empty[cat] = n
                if n >= strikes and cat not in self._fine_dead:
                    self._fine_dead.add(cat)
                    changed = True
        if changed:
            try:
                import asyncio
                _bg_task(asyncio.to_thread(self._save_fine_meta))
            except Exception:
                pass

    def fine_categories(self) -> list[dict]:
        """一级细分类目录（跨源归一）：key/title/粗类/源数/估算总量，按粗类序+总量降序。"""
        with self._lock:
            out = []
            for fk, m in self._fine_meta.items():
                if fk in self._fine_dead:
                    continue
                if not self._routes.get(self._scope_key(AGG_SCOPE, fk)):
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

    def pagecount(self, cat: str, scope: str = AGG_SCOPE) -> int:
        with self._lock:
            routes = self._routes.get(self._scope_key(scope, cat)) or []
            if not routes:
                return 0
            return min(int(routes[0].get("pagecount") or 0), MAX_PAGES)

    def total(self, cat: str, scope: str = AGG_SCOPE) -> int:
        # 用规范源页数估算 total；最后一页条数未知，前端以空页自然停止。
        return self.pagecount(cat, scope) * PAGE_SIZE

    def routes_stale(self) -> bool:
        return (not self._updated) or (time.time() - self._updated) >= CLASS_REFRESH

    # -------------------------------------------------- 页级抓取
    async def _extend_dense(self, scope: str, cat: str, need_count: int) -> int:
        """顺序翻页直到去重后的累计条目数达到 need_count（或翻到该源末页）。"""
        sk = self._scope_key(scope, cat)
        pc = self.pagecount(cat, scope)
        seen = self._seen_guids.setdefault(sk, set())
        dense = self._dense.setdefault(sk, [])
        pg = self._scanned_page.get(sk, 0) + 1
        empty_streak = 0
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
        try:
            asyncio.get_event_loop().call_later(2.0, self._save_dense)
        except Exception:
            pass
        return len(dense)

    async def get_window(self, cat: str, offset: int, limit: int,
                         scope: str = AGG_SCOPE) -> list[dict]:
        """按“去重后的全局偏移”取一窗 brief，自动顺序跨 CMS 页，密集无重复。"""
        offset = max(0, int(offset))
        limit = max(1, min(int(limit), 100))
        sk = self._scope_key(scope, cat)
        dense = self._dense.setdefault(sk, [])
        if len(dense) < offset + limit:
            await self._extend_dense(scope, cat, offset + limit)
        try:
            _bg_task(
                asyncio.to_thread(self._save_identity))
        except Exception:
            pass
        return dense[offset:offset + limit]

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
                    if not fut.done():
                        fut.set_result(briefs)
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
                routes = {k: list(v) for k, v in self._routes.items()
                          if k.startswith(AGG_SCOPE + ":")}
            path = self._fine_meta_path()
            _os.makedirs(_os.path.dirname(path), exist_ok=True)
            fd, tmp = _tf.mkstemp(dir=_os.path.dirname(path), suffix=".tmp")
            try:
                with _os.fdopen(fd, "w", encoding="utf-8") as f:
                    _json.dump({"meta": meta, "routes": routes,
                                "dead": dead},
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
                    dead = data.get("dead")
                    if isinstance(dead, list):
                        self._fine_dead = {
                            alias.get(str(k), str(k)) for k in dead
                            if alias.get(str(k), str(k)) not in _FINE_PARENT_NAMES}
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

    def _save_dense(self) -> None:
        """密集缓冲快照（每类前200条）：冷重启首窗/深页秒回，不必等跨源翻页。

        L23：深度 44→200（约前9页）。扫描本就翻到该深度（_extend_dense），
        快照只是把已抓到的行落盘，不新增任何上游请求；有界、非无界预热。"""
        import json as _json
        import os as _os
        import tempfile as _tf
        try:
            with self._lock:
                snap = {k: v[:200] for k, v in list(self._dense.items())[:120] if v}
                cur = dict(self._scanned_page)
            path = self._dense_path()
            _os.makedirs(_os.path.dirname(path), exist_ok=True)
            fd, tmp = _tf.mkstemp(dir=_os.path.dirname(path), suffix=".tmp")
            try:
                with _os.fdopen(fd, "w", encoding="utf-8") as f:
                    _json.dump({"dense": snap, "scanned": cur}, f,
                               ensure_ascii=False)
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

    def _load_dense(self) -> None:
        import json as _json
        try:
            with open(self._dense_path(), encoding="utf-8") as f:
                data = _json.load(f)
            dense = data.get("dense") or {}
            scanned = data.get("scanned") or {}
            for k, v in dense.items():
                if not isinstance(v, list) or not v:
                    continue
                self._dense[k] = v
                self._dense_count[k] = len(v)
                self._seen_guids[k] = {b.get("guid") for b in v
                                       if b.get("guid")}
                self._scanned_page[k] = int(scanned.get(k) or 1)
        except Exception:
            pass

    async def _prewarm_fine(self) -> None:
        """路由提交后后台预热：只为多源分类取首页，点到分类时不至于空白。

        单源/冷门分类不做全量预热——62 个细分类逐窗预热会与真实列表/搜索
        长时间抢源（用户反馈的“加载慢”），单源分类等用户点开时按需取页。
        """
        sem = asyncio.Semaphore(6)

        async def one(cat):
            async with sem:
                try:
                    await self.get_page(cat, 1)
                except Exception:
                    pass
        # 单源分类（26 个）没有并发兜底，最易出现“空目录”，一并轻量预热：
        # 首页空时会被标记隐藏，目录刷新后不再显示空白入口。多源分类仍只在
        # ≥3 源时预热，避免 62 个分类全量抢源拖慢真实列表/搜索。
        cats = [f["key"] for f in self.fine_categories()
                if int(f.get("sources") or 0) >= 3
                or int(f.get("sources") or 0) in (1, 2)] + list(CATS)
        await asyncio.gather(*[one(c) for c in cats], return_exceptions=True)

        async def one_lib(scope):
            async with sem:
                try:
                    await self.standalone_window(scope, 0, 22, with_details=False)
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

    def cached_page_posters(self, cat: str, n: int = 8,
                            scope: str = AGG_SCOPE) -> list[str]:
        """纯本地、零网络：从已缓存的首页/密集列表取海报，供媒体库卡片秒回。"""
        out: list[str] = []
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
                p = b.get("poster") or ""
                if p and p not in seen:
                    seen.add(p)
                    out.append(p)
                    if len(out) >= n:
                        break
        return out

    def _briefs_from_vods(self, vods: list, source: dict, route: dict,
                          scope: str, cat: str) -> list[dict]:
        from config import config as _cfg
        # 聚合兜底：旧路由缓存、配置变更或异常源数据都不能把扩展来源/
        # 成人分类带进海量四库。独立源仍按自身授权和分类规则处理。
        _eth = (cat == "伦理片" and _ethics_on())
        if scope == AGG_SCOPE and (
                source.get("adult")
                or (_is_adult_category(route.get("type_name")) and not _eth)):
            return []
        briefs = []
        for v in vods:
            try:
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
            if not playable and (scope == AGG_SCOPE or not v.get("vod_id")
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

    async def _load_page(self, scope: str, cat: str, page: int) -> list[dict]:
        from store import store
        with self._lock:
            routes = list(self._routes.get(self._scope_key(scope, cat)) or [])
        if scope == AGG_SCOPE:
            # 首轮取最深的 4 条；全部无有效片时再向后取 4 条。单批空页常是
            # 某源该分类下线/抖动，直接返回空会让分类看起来“没有内容”。
            waves = [routes[:4], routes[4:8]]
            routes = waves[0]
        else:
            waves = None
        if not routes:
            return []

        async def fetch_one(client, route, timeout):
            source = self._source_by_id(route["source_id"])
            if not source:
                return None
            try:
                vods, pc = await _fetch_category_page(
                    client, source, route["type_id"], page, timeout=timeout)
            except Exception:
                return None
            if not vods:
                return None
            return source, route, vods

        # 单源独立库：把该类下全部叶子的同一页并发抓取后“合并去重”，
        # 而不是竞速只取一个——慢/不稳的私有源单页常超时，合并所有叶子
        # 才能保证条目完整。首轮给较长超时，全空再重试两轮。
        if scope != AGG_SCOPE and len(routes) > 1:
            sem = asyncio.Semaphore(10)

            async def once(timeout):
                async with netutil.async_client(verify=False, timeout=HTTP_TIMEOUT) as client:
                    async def bound(r):
                        async with sem:
                            return await fetch_one(client, r, timeout)
                    # 预初始化：任务被取消（CancelledError）时 results 也已定义，
                    # 避免 UnboundLocalError 导致后台预热 Future 异常未回收。
                    results: list = []
                    results = await asyncio.gather(
                        *[bound(r) for r in routes],
                        return_exceptions=True)
                merged: list[dict] = []
                seen_g: set[str] = set()
                for res in results:
                    if not isinstance(res, tuple):
                        continue
                    source, route, vods = res
                    for b in self._briefs_from_vods(vods, source, route, scope, cat):
                        g = b.get("guid")
                        if g and g not in seen_g:
                            seen_g.add(g)
                            merged.append(b)
                return merged

            for attempt, tmo in enumerate((16.0, 10.0, 8.0)):
                briefs = await once(tmo)
                if briefs:
                    store.remember_merged([b for b in briefs if b.get("lines")])
                    return briefs
            return []

        # 跨源聚合：并发竞速（旧实现串行回退，首个源超时 12s 才换源，导致 TV 端
        # 首屏 item/list 卡 4~6s 触发“加载失败”）。所有源同时发，最快返回有效
        # 列表者胜出并取消其余；单飞去重由上层 _inflight/_page_cache 保证。
        async with netutil.async_client(verify=False,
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
                            store.remember_merged([b for b in briefs if b.get("lines")])
                            return briefs
                finally:
                    for t in tasks:
                        if not t.done():
                            t.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
        return []

    async def warm_standalone(self, scope: str):
        """建库后后台预热独立库各分类首页，缓解慢源首屏空白。"""
        try:
            src = self._source_by_id(scope)
            pool = CATS + [ADULT_CAT] if (_adult_on() and src and src.get("adult")) else CATS
            await asyncio.gather(
                *[self.get_page(c, 1, scope) for c in pool
                  if self.available(c, scope)],
                return_exceptions=True)
        except Exception:
            pass

    async def _source_cat_window(self, scope: str, cat: str,
                                 offset: int, limit: int) -> list[dict]:
        """单源某类窗口：每页 = 该类下全部叶子同页合并去重（首页约数百条）。

        顺序取合并大页直到攒够 offset+limit；容忍慢源偶发的整页空（重试到
        连续 3 个空页才认为到底），避免一次抖动就把分页永久截断。
        """
        out: list[dict] = []
        seen: set[str] = set()
        pg = 1
        empty_streak = 0
        while len(out) < offset + limit and pg <= MAX_PAGES and empty_streak < 3:
            rows = await self.get_page(cat, pg, scope)
            added = 0
            for b in rows:
                g = b.get("guid")
                if g and g not in seen:
                    seen.add(g); out.append(b); added += 1
            if added:
                empty_streak = 0
            else:
                empty_streak += 1
            pg += 1
        return out[offset:offset + limit]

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
            async with netutil.async_client(timeout=3.0) as client:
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
                    async with asyncio.timeout(3.0):
                        await asyncio.gather(*(load(brief) for brief in missing))
                except TimeoutError:
                    pass

        loaded = [ready[b["guid"]] for b in missing if b["guid"] in ready]
        if loaded:
            store.remember_merged(loaded)
        return [ready[b["guid"]] for b in window if b["guid"] in ready]

    # --------------------------------------- 单源独立库：跨四类交错窗口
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
        pool = CATS + [ADULT_CAT] if (_adult_on() and src and src.get("adult")) else CATS
        cats = [c for c in pool if self.available(c, scope)]
        if not cats:
            return [], 0
        end = offset + limit
        # 预初始化：任务取消时 results 仍已定义，避免 UnboundLocalError
        results: list = []
        results = await asyncio.gather(
            *[self._source_cat_window(scope, c, 0, end) for c in cats],
            return_exceptions=True)
        per: list[list[dict]] = []
        total = 0
        for c, r in zip(cats, results):
            per.append(r if isinstance(r, list) else [])
            if isinstance(r, list):
                total += self.total(c, scope)
        merged: list[dict] = []
        seen: set[str] = set()
        maxlen = max((len(x) for x in per), default=0)
        # 轮次交错：第 i 轮依次取每类第 i 条，近似源站“最近更新”混合排序
        for i in range(maxlen):
            for arr in per:
                if i < len(arr):
                    b = arr[i]
                    g = b.get("guid")
                    if g and g not in seen:
                        seen.add(g)
                        merged.append(b)
        window = merged[offset:offset + limit]
        # 写短时缓存（限制条目数，避免长会话下无限增长）
        with self._lock:
            self._standalone_cache[key] = (time.time(), list(window), total)
            if len(self._standalone_cache) > 256:
                for _k in list(self._standalone_cache)[:128]:
                    self._standalone_cache.pop(_k, None)
        return (await self._standalone_details(scope, window) if with_details else window), total

    def standalone_available(self, scope: str) -> bool:
        src = self._source_by_id(scope)
        pool = CATS + [ADULT_CAT] if (_adult_on() and src and src.get("adult")) else CATS
        return any(self.available(c, scope) for c in pool)


catalog = Catalog()


def flush() -> None:
    """模块级幂等 flush（app.py lifespan 调 getattr(catalog, 'flush', ...)）。"""
    try:
        catalog.flush()
    except Exception:
        pass
