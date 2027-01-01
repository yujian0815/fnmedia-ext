"""T4 源接入二级线路墙（手动卡，不改 CMS 播放路径）。

用户视角（反馈 #154）：管理台已经加了 T4 源，但普通影片的线路墙里看不到它，
只有「T4 选片」那本独立库能进。线路墙的行来自 store 里该片的 ``lines``，而 T4
是完全独立的一棵管线（搜索→detail→player），两者从不合并。

接入方式：不改 store 的 lines，也不动 CMS 播放/选线/竞速——只在确认该片确有
**同名同年** T4 资源时，额外追加一张手动卡，卡片身份直指 T4 自己的集卡
（``media_guid = ep_media_guid(eg, "")``）。store 的 T4 索引已把该 guid 映射到
``target(t4=True)``，于是 play/play 会零改动地落到 ``_t4_play_response``。

探测必须无感：出墙永远不等 T4（搜索/详情在外网可能要几秒到几十秒），第一次
请求只排一个后台任务，命中结论下一次刷新才出现；命中/未命中都进 LRU 缓存，
未命中 25 分钟、命中 6 小时，避免每次点开同一部片都去外网搜一遍。
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import OrderedDict

import t4

_log = logging.getLogger("fnmedia.t4.wall")

# 命中结论保留 6h（T4 片单变动慢）；未命中 25min，站点恢复后不用等太久。
_POS_TTL = 6 * 3600.0
_NEG_TTL = 25 * 60.0
_MAX_ENTRIES = 400
# 搜索/详情各自封顶：探测是后台任务，卡死也不能把并发槽占满。
_SEARCH_TIMEOUT = 8.0
_DETAIL_TIMEOUT = 12.0
# 卡片所在的伪线路名：只用来生成线路墙 item guid（每源一张、互不覆盖）。
_LINE_PREFIX = "builtin-t4::"

_MATCH: "OrderedDict[tuple[str, str], list]" = OrderedDict()
_INFLIGHT: set = set()
# 每源探测命中率计数（进程内）：probes/hits/misses/consecutive_misses。
# 连续未命中达到阈值的源不再出占位卡占格（真卡命中仍照常出现，
# 后台探测也不停），避免 5/5 占位 0 真卡的噪音墙。
_STATS: dict[str, dict] = {}
_PLACEHOLDER_SUPPRESS_MISSES = 5
_SLOTS: asyncio.Semaphore | None = None
_PUNCT = re.compile(r"[^0-9A-Za-z\u4e00-\u9fff]+")


def norm(value) -> str:
    """片名归一化：去掉标点/空白并统一大小写后做精确比较。

    线路墙与 T4 源的片名常差一个「·」或全角括号，包含式匹配又会把
    「庆余年」和「庆余年之风起沧州」混为一谈，所以这里只做严格相等。
    """
    return _PUNCT.sub("", str(value or "")).casefold()


def _year(value) -> str:
    m = re.search(r"(?:19|20)\d{2}", str(value or ""))
    return m.group(0) if m else ""


def line_name(source_id: str, source_name: str = "") -> str:
    """该 T4 源在线路墙上的伪线路名（只做身份编码，不对应任何 CMS 线路）。"""
    return f"{_LINE_PREFIX}{source_name or source_id}"


def sources(config) -> list[dict]:
    """已启用的 T4 源；总开关关掉时一个都不探。"""
    try:
        if not config.peek().get("t4_library_enabled", True):
            return []
        return [s for s in config.enabled_sources() if s.get("kind") == "t4"]
    except Exception:  # noqa: BLE001
        return []


def _slots() -> asyncio.Semaphore:
    global _SLOTS
    if _SLOTS is None:
        _SLOTS = asyncio.Semaphore(2)
    return _SLOTS


def _fresh(entry: list) -> bool:
    ttl = _POS_TTL if entry[1] else _NEG_TTL
    return time.monotonic() - float(entry[0]) <= ttl


def cached(og: str, sid: str):
    """(是否已有新鲜结论, info)。info 为 None 表示已确认该源没有这部片。"""
    key = (str(og), str(sid))
    entry = _MATCH.get(key)
    if not entry:
        return False, None
    if not _fresh(entry):
        _MATCH.pop(key, None)
        return False, None
    _MATCH.move_to_end(key)
    return True, entry[1]


def matches(og: str) -> list[dict]:
    """该片所有已命中的 T4 源结论（新到旧）。"""
    out: list[dict] = []
    for (key_og, _sid), entry in list(_MATCH.items()):
        if key_og != str(og) or not entry[1] or not _fresh(entry):
            continue
        out.append(dict(entry[1]))
    return out


def pending_sources(config, og: str) -> list[dict]:
    """尚无新鲜结论的启用 T4 源（探测在途或还没探）。

    首墙占位卡用：这些源可能有这部片也可能没有，结论出来前先让用户
    看到「该源正在探测」，而不是误以为线路不全。已有结论（命中出真卡、
    未命中不出卡）的源不在此列。"""
    out: list[dict] = []
    for source in sources(config):
        sid = str(source.get("id") or "")
        if sid and not cached(og, sid)[0] \
                and not placeholder_suppressed(sid):
            out.append(source)
    return out


def _remember(og: str, sid: str, info: dict | None) -> None:
    key = (str(og), str(sid))
    _MATCH[key] = [time.monotonic(), info]
    _MATCH.move_to_end(key)
    while len(_MATCH) > _MAX_ENTRIES:
        _MATCH.popitem(last=False)
    st = _STATS.setdefault(str(sid), {"probes": 0, "hits": 0, "misses": 0,
                                      "consecutive_misses": 0})
    st["probes"] += 1
    if info:
        st["hits"] += 1
        st["consecutive_misses"] = 0
    else:
        st["misses"] += 1
        st["consecutive_misses"] += 1


def stats() -> dict:
    """每源 T4 墙探测命中率快照（可观测性：占位抑制依据）。"""
    out = {}
    for sid, st in _STATS.items():
        probes = int(st.get("probes") or 0)
        out[sid] = {**st, "hit_rate": (round(st["hits"] / probes, 3)
                                       if probes else None)}
    return out


def placeholder_suppressed(sid: str) -> bool:
    """该源连续未命中过多：占位卡不再占格（探测/真卡不受影响）。"""
    st = _STATS.get(str(sid)) or {}
    return int(st.get("consecutive_misses") or 0) >= _PLACEHOLDER_SUPPRESS_MISSES


def reset() -> None:
    """清空进程内结论（测试/源配置变更后调用）。"""
    _MATCH.clear()
    _INFLIGHT.clear()
    _STATS.clear()


def kick(client, config, store, brief: dict, ensure_detail=None,
         on_match=None) -> bool:
    """为该片排一次后台 T4 探测；返回是否真的起了任务。

    绝不阻塞出墙：没有运行中的事件循环、没有 T4 源、已有新鲜结论时都直接返回
    False。``ensure_detail`` 由 app 注入（走 T4 服务既有的单飞锁/locator 校验），
    ``on_match`` 在新命中时回调，用来丢掉旧的墙快照。
    """
    og = str((brief or {}).get("guid") or "")
    title = str((brief or {}).get("title") or "").strip()
    if not og or not title or client is None:
        return False
    todo = []
    for source in sources(config):
        sid = str(source.get("id") or "")
        if not sid:
            continue
        if (og, sid) in _INFLIGHT or cached(og, sid)[0]:
            continue
        todo.append(source)
    if not todo:
        return False
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    try:
        loop.create_task(_probe(client, store, brief, todo, ensure_detail,
                                on_match))
    except Exception:  # noqa: BLE001
        return False
    return True


async def _probe(client, store, brief: dict, todo: list[dict],
                 ensure_detail, on_match) -> None:
    og = str((brief or {}).get("guid") or "")
    for source in todo:
        sid = str(source.get("id") or "")
        key = (og, sid)
        if not sid or key in _INFLIGHT or cached(og, sid)[0]:
            continue
        _INFLIGHT.add(key)
        info = None
        timed_out = False
        try:
            async with _slots():
                info = await _probe_one(client, store, brief, source,
                                        ensure_detail)
        except asyncio.CancelledError:
            _INFLIGHT.discard(key)
            raise
        except asyncio.TimeoutError:
            # A slow T4 source is not proof that it lacks the title. Keep it
            # pending and retry; caching a timeout as a 25m negative made
            # search line-wall cards vanish for slow sources (issue #192).
            timed_out = True
            _log.info("t4 wall probe %s/%s: timeout", source.get("name"),
                      brief.get("title"))
        except Exception as exc:  # noqa: BLE001
            _log.info("t4 wall probe %s/%s: %s", source.get("name"),
                      brief.get("title"), exc)
        finally:
            _INFLIGHT.discard(key)
        if timed_out:
            continue
        _remember(og, sid, info)
        if not info:
            continue
        _log.info("t4 wall match guid=%s source=%s t4=%s episodes=%s",
                  og, source.get("name"), info.get("guid"), info.get("episodes"))
        if on_match is not None:
            try:
                on_match()
            except Exception:  # noqa: BLE001
                pass


async def _probe_one(client, store, brief: dict, source: dict,
                     ensure_detail):
    """单源探测：严格同名（年份可缺，但明确冲突就放弃）→ 拉详情 → 复核。"""
    title = str(brief.get("title") or "").strip()
    want = _year(brief.get("year") or brief.get("release_date") or "")
    rows = await asyncio.wait_for(t4.search(client, source, title),
                                  _SEARCH_TIMEOUT) or []
    cand = _pick(rows, title, want)
    if cand is None:
        return None
    cand_year = _year(getattr(cand, "year", ""))
    if want and cand_year and cand_year != want:
        return None
    import store as storemod
    guid = str(storemod.make_guid(cand) or "")
    if not guid:
        return None
    existing = store.get_title_by_guid(guid)
    if not (existing and existing.get("lines")):
        # remember_titles 会整体替换同 guid 记录；已有 lines 时只能复用，
        # 否则会把用户已经加载过的详情冲掉。
        briefs = store.remember_titles([cand]) or []
        guid = str((briefs[0] or {}).get("guid") or guid) if briefs else guid
    if ensure_detail is not None:
        try:
            await asyncio.wait_for(ensure_detail(client, guid), _DETAIL_TIMEOUT)
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            # Do not turn a slow detail fetch into a cached negative match.
            raise
        except Exception as exc:  # noqa: BLE001
            _log.info("t4 wall detail %s: %s", guid, exc)
    loaded = store.get_title_by_guid(guid) or {}
    if not loaded.get("lines"):
        return None
    got_year = _year(loaded.get("year")) or cand_year
    if want and got_year and got_year != want:
        return None
    episodes = 0
    try:
        episodes = len(store.tv_episode_guids(guid, regular_only=True))
    except Exception:  # noqa: BLE001
        episodes = 0
    return {
        "guid": guid,
        "title": str(loaded.get("title") or title),
        "year": got_year or want,
        "source_id": str(source.get("id") or ""),
        "source_name": str(source.get("name") or ""),
        "episodes": episodes,
    }


def _pick(rows: list, title: str, want: str):
    key = norm(title)
    if not key:
        return None
    pool = [r for r in rows if norm(getattr(r, "title", "")) == key]
    if not pool:
        return None
    if want:
        same = [r for r in pool if _year(getattr(r, "year", "")) == want]
        if same:
            return same[0]
        # 年份明确不同的一律不要；缺年份的候选留给详情阶段复核。
        pool = [r for r in pool if not _year(getattr(r, "year", ""))]
        if not pool:
            return None
    return pool[0]
