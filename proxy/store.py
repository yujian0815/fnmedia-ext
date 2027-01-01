#!/usr/bin/env python3
"""在线资源会话存储（持久化）。

注入的 item guid 为 md5("on_<provider>_<vodid>")。标题/线路等播放所需数据
持久化到 state/titles.json，服务重启后历史搜索卡片仍可点击播放。
"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Optional

import providers
import t4

_GUID_PREFIX = "on"
_TTL = 24 * 3600
_MAX_TITLES = 4000
# 可选私有解码源（WASM 解码）依赖缺失时，app 层登记「需要隐藏的线路前缀」：
# 带着解不出来的线路进菜单，起播只会落到占位分片（黑屏循环），不如不展示。
LINE_SKIP_PREFIXES: tuple[str, ...] = ()
# 状态目录可注入：`FNM_STATE_DIR` 给测试/隔离部署指到 tmp，生产默认仍是
# repo/state。跑测试写真实 titles.json 会污染线上状态（qa-* 卡串味）。
# b7 口径：默认状态根必须由 `Path(__file__)` 推导（安装位相对），
# `FNM_STATE_DIR` 只作覆盖——别把默认值改成纯环境变量派生。
_STATE = Path(
    os.environ.get("FNM_STATE_DIR")
    or (Path(__file__).resolve().parent.parent / "state")
) / "titles.json"
_STATE_DIR = _STATE.parent
_FOLDER_PHASES = {"provisional", "refreshing", "complete"}
# degraded_empty：上游"报成功但给零行"（限流/空结果/抖动）或同代假空的归一化状态。
# 它必须与真实 success_empty 区分开：只有后者在 complete 轮才允许清掉本源线路，
# 前者一律保留 last-known-good，否则"线路数 4→3"会从另一个入口复发。
STATUS_SUCCESS_ROWS = "success_rows"
STATUS_SUCCESS_EMPTY = "success_empty"
STATUS_DEGRADED_EMPTY = "degraded_empty"
STATUS_DISABLED = "disabled"
STATUS_TIMEOUT = "timeout"
STATUS_ERROR = "error"
# 单源：常量是定义，集合由常量派生（elts 全为 ast.Name，不存在第二份定义）。
FOLDER_STATUS_VALUES = frozenset({
    STATUS_SUCCESS_ROWS, STATUS_SUCCESS_EMPTY, STATUS_DEGRADED_EMPTY,
    STATUS_TIMEOUT, STATUS_ERROR, STATUS_DISABLED,
})
STATUS_CONTRADICTION_REASON = "folder_status_contradiction"
# 线路被清除的来源枚举：只有这三种合法，出现第四种即视为契约破坏。
STATUS_REASON_DISABLED = "disabled"
STATUS_REASON_EXPLICIT_DELETE = "explicit_delete"
STATUS_REASON_COMPLETE_SUCCESS_EMPTY = "complete_success_empty"
# 单源：常量是定义，集合由常量派生。
STORE_REMOVE_REASONS = frozenset({
    STATUS_REASON_DISABLED,
    STATUS_REASON_EXPLICIT_DELETE,
    STATUS_REASON_COMPLETE_SUCCESS_EMPTY,
})
_REMOVE_DETAIL_MAX = 200
_SOURCE_STATUSES = FOLDER_STATUS_VALUES
_FOLDER_EMPTY_TTL = 120.0
_FOLDER_EMPTY_MAX = 2048
_log = logging.getLogger(__name__)


def _cache_cfg() -> tuple[int, int, float]:
    """读取 titles.json 缓存裁剪/落盘策略（条数上限、字节上限、防抖秒）。
    config 在函数内导入，避免与 config->providers 形成模块加载环。"""
    try:
        import config
        c = config.peek()
        max_n = int(c.get("titles_cache_max_entries", _MAX_TITLES))
        max_mb = float(c.get("titles_cache_max_mb", 4))
        debounce = float(c.get("titles_flush_debounce", 5))
    except Exception:
        max_n, max_mb, debounce = _MAX_TITLES, 4.0, 5.0
    return (max(100, max_n),
            max(0.0, max_mb) * 1024 * 1024,
            max(0.0, debounce))


_HLS_SUFFIX_RE = re.compile(r"\.m3u8(\?|$)", re.I)


def is_hls_url(url: str) -> bool:
    """判断播放地址是否应按 HLS 处理（后缀 .m3u8）。"""
    u = str(url or "")
    return bool(_HLS_SUFFIX_RE.search(u))


def _h(s: str) -> str:
    return hashlib.md5(s.encode()).hexdigest()


def make_guid(t: providers.OnlineTitle) -> str:
    return _h(f"{_GUID_PREFIX}_{t.provider}_{t.vod_id}")


def media_guid(online_guid: str) -> str:
    return _h("media:" + online_guid)


def video_guid(online_guid: str) -> str:
    return _h("video:" + online_guid)


def season_guid(online_guid: str, season: int = 1) -> str:
    return _h(f"season{season}:{online_guid}")


def episode_guid(online_guid: str, line: str = "", index: int = 0) -> str:
    """集 guid 不绑定线路（按集序号），以便多线路切换时同一集保持同一身份。"""
    return _h(f"ep:{online_guid}:{index}")


def ep_media_guid(ep_g: str, line: str = "") -> str:
    # 线路并入 media guid：同一集切换线路会得到不同 play 目标
    return _h("media:" + ep_g + (f":{line}" if line else ""))


def ep_video_guid(ep_g: str, line: str = "") -> str:
    return _h("video:" + ep_g + (f":{line}" if line else ""))


_CN_SEASON_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_CN_SEASON_UNITS = {"十": 10, "百": 100}
_TITLE_SEASON_RES = (
    re.compile(r"第\s*([0-9]{1,3}|[零〇一二两三四五六七八九十百]{1,8})\s*季"),
    re.compile(r"season\s*([0-9]{1,3})", re.I),
    re.compile(r"(?<![A-Za-z0-9])S(\d{1,2})(?![0-9])"),
)


def _cn_season_number(text: str) -> int:
    total = 0
    current = 0
    for ch in text:
        if ch in _CN_SEASON_DIGITS:
            current = _CN_SEASON_DIGITS[ch]
        elif ch in _CN_SEASON_UNITS:
            total += (current or 1) * _CN_SEASON_UNITS[ch]
            current = 0
        else:
            return 0
    return total + current


def title_season_number(title: str) -> int:
    """从片名解析季号（第 N 季 / Season N / SN），解析不到按第 1 季。

    普通 CMS 的集数据常把 season 写成 0/1，不能反映片名里的「第四季 / 第十季」。
    季号只由片名决定，保证 store 索引、季卡、集卡、固定线路播放页一致。"""
    text = str(title or "")
    for pat in _TITLE_SEASON_RES:
        m = pat.search(text)
        if not m:
            continue
        raw = m.group(1)
        num = int(raw) if raw.isdigit() else _cn_season_number(raw)
        if 1 <= num <= 999:
            return num
    return 1


def is_online_guid(guid: str) -> bool:
    return store.get_title_by_guid(guid) is not None


_UNSET = object()


class Store:
    def __init__(self, state_path: str | Path | None = None):
        self._lock = threading.RLock()
        self._titles: dict[str, dict] = {}
        self._orig: dict[str, str] = {}
        self._play: dict[str, dict] = {}
        self._detail_cache: dict[str, providers.OnlineTitle] = {}
        # 聚合代际是进程内并发护栏，不随 titles 持久化：重启后 revision 可重新从 0 分配。
        self._folder_states: dict[str, dict] = {}
        # 只有源明确 success_empty 才写负缓存；timeout/error 永远复用 last-known-good。
        self._folder_empty: dict[tuple[str, str, str], float] = {}
        self._dirty = False
        # —— 后台防抖落盘（issue #42：机械盘同步全量写 20+MB 会让搜索卡 10s）——
        self._dirty_at = 0.0
        self._writer_started = False
        self._writer: threading.Thread | None = None
        self._flush_lock = threading.Lock()
        self._closing = False
        self._state: Path = (Path(state_path) if state_path is not None
                             else _STATE)  # 缓存文件路径（实例级，可注入）
        self._ep_index: dict[str, dict] = {}   # episode guid -> 定位信息（含多线路）
        self._media_index: dict[str, str] = {} # media/video guid -> ("t:"|"e:") + JSON
        # 索引脏标记：写入 titles 后只标记、不立即全量重建（单次重建 100ms+，安卓并发
        # 打开多个冷片时反复重建会把 0.9s 搜索拖到 2s+）。读索引前经 _ensure_index 按需
        # 重建，把短时间内的多次写入合并为一次。
        self._index_dirty = True
        # 二级目录线路墙仍引用的 og：titles 缓存裁剪时优先保留，
        # 否则线路墙快照还在、store 里的 brief 却被淘汰，点线路会解析不到影片。
        self._pinned: set[str] = set()
        self._load()

    def _ensure_writer(self):
        """惰性启动后台写线程（daemon，仅一个）。"""
        if self._writer_started:
            return
        self._writer_started = True
        t = threading.Thread(target=self._flush_loop, name="titles-flush",
                             daemon=True)
        self._writer = t
        t.start()

    def _flush_loop(self):
        """防抖写：变脏后静默满 debounce 秒（期间新脏数据顺延、合并为一次写）
        再后台落盘；debounce=0 时尽快写。"""
        while not self._closing:
            time.sleep(0.25)
            try:
                with self._lock:
                    if not self._dirty:
                        continue
                    since = time.time() - self._dirty_at
                    _, _, debounce = _cache_cfg()
                if since < debounce:
                    continue
                self._flush_now()
            except Exception:
                pass

    def _schedule_flush(self):
        """标记脏并请求后台合并写；搜索热路径不做任何磁盘 IO。"""
        now = time.time()
        with self._lock:
            if not self._dirty:
                self._dirty_at = now
            self._dirty = True
        self._ensure_writer()

    def _load(self):
        try:
            j = json.loads(self._state.read_text(encoding="utf-8"))
            self._titles = j.get("titles", {})
            self._orig = j.get("orig", {})
        except Exception:
            self._titles, self._orig = {}, {}
        self._rebuild_index()
        self._index_dirty = False

    def _direct_eps(self, brief: dict, line: str) -> list[dict]:
        # 可直接播放，或可按需解析的播放页（/share/<id>）
        return [e for e in brief.get("lines", {}).get(line, [])
                if e.get("direct") or e.get("resolve") or e.get("t4")]

    def _t4_rows(self, brief: dict, default=_UNSET) -> list[dict]:
        rows = {}
        if default is _UNSET:
            default = self._best_line_of_brief(brief)
        lines = ([default] if default else []) + [
            ln for ln in brief.get("lines", {}) if ln != default]
        for line in lines:
            for key, ep in t4.playlist_entries(self._direct_eps(brief, line), line):
                row = rows.setdefault(key, {
                    "key": key, "title": t4.episode_menu_title(ep["title"], key), "per": {}})
                row["per"][line] = ep
        def order(row):
            key = row["key"]
            number = t4.episode_number(key)
            season = t4.episode_season(key)
            return (0 if number and season else 1, season, number, key)
        return sorted(rows.values(), key=order)

    def episode_guid_at(self, og: str, index: int) -> str:
        brief = self.get_title_by_guid(og) or {}
        if brief.get("locator", {}).get("kind") == "t4":
            guids = self._t4_episode_guids.get(og, [])
            if not 0 <= index < len(guids):
                return ""
            return guids[index]
        return episode_guid(og, "", index)

    @staticmethod
    def t4_episode_guid(og: str, key: str) -> str:
        return _h(f"t4ep:{og}:{key}")

    def _index_t4(self, g: str, brief: dict, ep_index: dict,
                  media_index: dict, t4_guids: dict, default_line=_UNSET):
        rows = self._t4_rows(brief, default=default_line)
        t4_guids[g] = []
        numbered = any(t4.episode_number(row["key"]) for row in rows)
        positions = {}
        for index, row in enumerate(rows):
            eg = _h(f"t4ep:{g}:{row['key']}")
            t4_guids[g].append(eg)
            per = row["per"]
            default = next(iter(per))
            season = t4.episode_season(row["key"]) if (
                t4.episode_number(row["key"]) or not numbered) else 0
            positions[season] = positions.get(season, 0) + 1
            ep_index[eg] = {
                "ep_guid": eg, "online_guid": g, "index": index, "season": season,
                "episode_number": t4.episode_number(row["key"]) or positions[season],
                "season_guid": season_guid(g, season), "title": brief.get("title", ""),
                "default_line": default, "lines": list(per), "_per": {
                    ln: dict(e, ep_title=e["title"]) for ln, e in per.items()},
                "ep_title": row["title"], "line": default, "t4": True,
                "episode_key": row["key"],
            }
            for line in [""] + list(per):
                meta = "e:" + json.dumps({"ep": eg, "line": line or default})
                media_index[ep_media_guid(eg, line)] = meta
                media_index[ep_video_guid(eg, line)] = meta

    def _ensure_index(self):
        """读索引前调用：仅在脏时重建，合并短时间内的多次写入。

        RLock 可重入，已持锁的写路径调用也安全；重建本身是纯内存操作。"""
        if not self._index_dirty:
            return
        with self._lock:
            if self._index_dirty:
                self._rebuild_index()
                self._index_dirty = False

    def _build_title_index(self, g: str, brief: dict, default_line=_UNSET):
        """只构建一个标题的 ep/media/t4 增量（不读取 self._titles，可用于旧快照反索引）。"""
        ep_index: dict[str, dict] = {}
        media_index: dict[str, str] = {}
        title_meta = "t:" + json.dumps({"og": g, "line": ""})
        media_index[media_guid(g)] = title_meta
        media_index[video_guid(g)] = title_meta
        t4_guids: dict[str, list[str]] | None = None
        if brief.get("locator", {}).get("kind") == "t4":
            t4_guids = {}
            self._index_t4(g, brief, ep_index, media_index, t4_guids,
                           default_line=default_line)
        else:
            default = (self._best_line_of_brief(brief)
                       if default_line is _UNSET else default_line)
            if default:
                line_names = list(brief.get("lines", {}).keys())
                season_no = title_season_number(brief.get("title", ""))
                sg = season_guid(g, season_no)
                # 以默认线路的集数为基准建立集身份，聚合各线路
                # Each line is filtered once per rebuild, not once per episode.
                by_line = {ln: self._direct_eps(brief, ln) for ln in line_names}
                for i, base_e in enumerate(by_line.get(default, ())):
                    eg = episode_guid(g, "", i)
                    per_line = {}
                    for ln, eps in by_line.items():
                        if i < len(eps):
                            e = eps[i]
                            per_line[ln] = {"url": e["url"],
                                            "headers": e.get("headers", {}),
                                            "ep_title": e.get("title", ""),
                                            "resolve": bool(e.get("resolve")),
                                            "redirect": bool(e.get("redirect")),
                                            "xsrc": bool(e.get("xsrc") or e.get("dduo")),
                                            "xinmo": bool(e.get("xinmo")),
                                            "play_from": e.get("play_from", "")}
                    ep_index[eg] = {
                        "ep_guid": eg, "online_guid": g, "index": i,
                        "season": season_no,
                        "season_guid": sg, "title": brief.get("title", ""),
                        "default_line": default, "lines": list(per_line.keys()),
                        "_per": per_line,
                        "ep_title": base_e.get("title", ""), "line": default,
                    }
                    # 每个有该集的线路都映射一个 media/video guid
                    for ln in per_line:
                        media_index[ep_media_guid(eg, ln)] = \
                            "e:" + json.dumps({"ep": eg, "line": ln})
                        media_index[ep_video_guid(eg, ln)] = \
                            "e:" + json.dumps({"ep": eg, "line": ln})
                    # 空线路=默认线路（兼容）
                    media_index[ep_media_guid(eg, "")] = \
                        "e:" + json.dumps({"ep": eg, "line": default})
                    media_index[ep_video_guid(eg, "")] = \
                        "e:" + json.dumps({"ep": eg, "line": default})
        season_index: dict[str, dict] = {}
        t4_seasons: dict[str, list[str]] = {}
        for key, guids in (t4_guids or {}).items():
            for eg in guids:
                ep = ep_index[eg]
                sg = ep["season_guid"]
                if sg not in season_index:
                    t4_seasons.setdefault(key, []).append(sg)
                season_index.setdefault(sg, {
                    "online_guid": key, "season": ep["season"], "episode_guids": [],
                })["episode_guids"].append(eg)
        return ep_index, media_index, t4_guids, season_index, t4_seasons

    def _rebuild_index(self):
        """重建 ep / media 反查索引（集身份与线路解耦，media guid 携带线路）。

        先建在局部字典里，最后一次性换入；否则重建期间读到的是半成品索引，
        会表现为 store 已识别 guid 却解析不到目标（重启后首次播放 410/透传）。
        """
        ep_index: dict[str, dict] = {}
        media_index: dict[str, str] = {}
        t4_guids: dict[str, list[str]] = {}
        season_index: dict[str, dict] = {}
        t4_seasons: dict[str, list[str]] = {}
        for g, brief in self._titles.items():
            ep_part, media_part, t4_part, season_part, t4_seasons_part = \
                self._build_title_index(g, brief, default_line=self.best_line(g))
            ep_index.update(ep_part)
            media_index.update(media_part)
            if t4_part is not None:
                t4_guids.update(t4_part)
            season_index.update(season_part)
            t4_seasons.update(t4_seasons_part)
        with self._lock:
            self._ep_index = ep_index
            self._media_index = media_index
            self._t4_episode_guids = t4_guids
            self._season_index = season_index
            self._t4_seasons = t4_seasons

    def _drop_title_index(self, g: str, brief: dict | None) -> None:
        """从当前索引移除一个标题的贡献（裁剪/删除用）。"""
        if not brief:
            return
        ep_part, media_part, t4_guids, season_part, _ = self._build_title_index(g, brief)
        for k in media_part:
            self._media_index.pop(k, None)
        for k in ep_part:
            self._ep_index.pop(k, None)
        if t4_guids is not None:
            self._t4_episode_guids.pop(g, None)
            self._t4_seasons.pop(g, None)
            for sg in season_part:
                self._season_index.pop(sg, None)

    def _update_title_index(self, g: str, old_brief: dict | None,
                            new_brief: dict | None) -> None:
        """对单个标题做增量索引更新；先加新条目再删旧条目，避免读者看到悬空映射。"""
        old_ep, old_media, old_t4, old_seasons, _ = (
            self._build_title_index(g, old_brief) if old_brief
            else ({}, {}, None, {}, {}))
        new_ep, new_media, new_t4, new_seasons, new_t4_seasons = (
            self._build_title_index(g, new_brief) if new_brief
            else ({}, {}, None, {}, {}))
        self._ep_index.update(new_ep)
        self._media_index.update(new_media)
        if old_t4 is not None or new_t4 is not None:
            for sg in old_seasons:
                if sg not in new_seasons:
                    self._season_index.pop(sg, None)
            if new_seasons:
                self._season_index.update(new_seasons)
            if new_t4 is not None:
                self._t4_episode_guids[g] = new_t4.get(g, [])
            else:
                self._t4_episode_guids.pop(g, None)
            if g in new_t4_seasons:
                self._t4_seasons[g] = new_t4_seasons[g]
            else:
                self._t4_seasons.pop(g, None)
        for k in old_media:
            if k not in new_media:
                self._media_index.pop(k, None)
        for k in old_ep:
            if k not in new_ep:
                self._ep_index.pop(k, None)

    def _apply_index_changes(self, changed: dict[str, dict | None]) -> None:
        """把一批标题的 old brief 应用到索引；索引若为脏态则退回一次全量重建。"""
        if self._index_dirty:
            self._rebuild_index()
            self._index_dirty = False
            return
        for g, old_brief in changed.items():
            self._update_title_index(g, old_brief, self._titles.get(g))

    def media_guid_known(self, mg: str) -> bool:
        """只判归属不打散解析：该 guid 是否由本插件生成（用于区分官方 guid）。"""
        if not mg:
            return False
        self._ensure_index()
        return mg in self._media_index

    def resolve_media_guid(self, mg: str) -> Optional[dict]:
        """media/video guid -> 可播放目标（含 url/line/index）。"""
        self._ensure_index()
        ref = self._media_index.get(mg)
        if not ref:
            return None
        kind, payload = ref[:1], ref[2:]
        try:
            meta = json.loads(payload)
        except Exception:
            return None
        if kind == "e":
            return self._ep_resolve(meta["ep"], meta.get("line"))
        r = self.resolve_episode(meta["og"], meta.get("line") or None)
        if not r:
            return None
        return dict(r, online_guid=meta["og"], ep_guid="", kind="title")

    def recover_fixed_line_target(self, mg: str, line: str | None = None,
                                  index: int | None = None) -> Optional[dict]:
        """从真实 media/video URL 哈希恢复经门禁确认的固定线目标。

        episode 哈希里经索引验证的线路本身就是固定线证据，因此 play/play 等没有
        query 的链路也不会落回竞速；title 哈希不含线路，必须另传显式有效 line。
        无效/已删除线路返回 None，由调用方走原有普通解析，绝不借 fallback 冒充固定线。
        """
        with self._lock:
            self._ensure_index()
            ref = self._media_index.get(mg)
            if not ref:
                return None
            kind, payload = ref[:1], ref[2:]
            try:
                meta = json.loads(payload)
                wanted_index = None if index is None else int(index)
            except (TypeError, ValueError, json.JSONDecodeError):
                return None
            explicit_line = bool(line)
            if kind == "e":
                ep_g = meta.get("ep") or ""
                ep = self._ep_index.get(ep_g)
                if ep is None:
                    return None
                if wanted_index is not None:
                    ep_g = self.episode_guid_at(ep["online_guid"], wanted_index)
                    if not ep_g or ep_g not in self._ep_index:
                        return None
                wanted_line = line if explicit_line else (meta.get("line") or None)
                if not wanted_line:
                    return None
                target = self._ep_resolve(ep_g, wanted_line)
                if not target or target.get("line") != wanted_line:
                    return None
                return dict(target, _fixed_line=True)
            if kind == "t" and explicit_line:
                target = self.resolve_episode(
                    meta["og"], line, 0 if wanted_index is None else wanted_index)
                if not target or target.get("line") != line:
                    return None
                return dict(target, online_guid=meta["og"], ep_guid="",
                            kind="title", _fixed_line=True)
            return None

    def get_episode_target(self, ep_g: str, line: str | None = None) -> Optional[dict]:
        """供播放层按指定线路解析某一集（line 非法时回退默认线路）。"""
        return self._ep_resolve(ep_g, line)

    def _ep_resolve(self, ep_g: str, line: str | None = None) -> Optional[dict]:
        self._ensure_index()
        ep = self._ep_index.get(ep_g)
        if not ep:
            return None
        ln = line if line in ep["_per"] else ep["default_line"]
        if ep.get("t4") and line and line not in ep["_per"]:
            return None
        one = ep["_per"][ln]
        return {
            "ep_guid": ep_g, "online_guid": ep["online_guid"], "line": ln,
            "index": ep["index"], "url": one["url"], "headers": one["headers"],
            "ep_title": one["ep_title"] or ep["ep_title"], "title": ep["title"],
            "resolve": one.get("resolve", False),
            "redirect": one.get("redirect", False),
            "xsrc": one.get("xsrc", False),
            "xinmo": bool(one.get("xinmo")),
            "play_from": one.get("play_from", ""),
            "t4": bool(one.get("t4")),
            "episode_key": one.get("episode_key", ""),
            "total": self.episode_count(ep["online_guid"]) if ep.get("t4") else
            len(self._direct_eps(self._titles[ep["online_guid"]], ln)),
            "season_guid": ep["season_guid"], "season": ep.get("season", 1),
            "episode_number": ep.get("episode_number", ep["index"] + 1), "kind": "episode",
        }

    def get_episode(self, ep_g: str) -> Optional[dict]:
        self._ensure_index()
        ep = self._ep_index.get(ep_g)
        if not ep:
            return None
        d = dict(ep)
        d.pop("_per", None)
        return d

    def tv_episode_guids(self, og: str, *, regular_only: bool = False) -> list[str]:
        """某 TV（默认线路）按顺序的全部集 guid（与 episode/list 一致）。"""
        self._ensure_index()
        line = self.best_line(og)
        if not line:
            return []
        if self._titles[og].get("locator", {}).get("kind") == "t4":
            guids = list(self._t4_episode_guids.get(og, []))
            regular = [eg for eg in guids if self._ep_index[eg]["season"] > 0]
            return regular if regular_only and regular else guids
        n = len(self._direct_eps(self._titles[og], line))
        return [episode_guid(og, "", i) for i in range(n)]

    def seasons(self, og: str) -> list[dict]:
        brief = self.get_title_by_guid(og) or {}
        if brief.get("locator", {}).get("kind") != "t4":
            sn = title_season_number(brief.get("title", ""))
            return [{"guid": season_guid(og, sn), "season": sn,
                     "episode_guids": self.tv_episode_guids(og)}]
        rows = [dict(self._season_index[sg], guid=sg)
                for sg in self._t4_seasons.get(og, [])]
        return sorted(rows, key=lambda row: (row["season"] == 0, row["season"]))

    def get_season(self, sg: str) -> Optional[dict]:
        self._ensure_index()
        meta = self._season_index.get(sg)
        if meta is not None:
            return dict(meta)
        with self._lock:
            titles_snap = list(self._titles.items())
        for g, brief in titles_snap:
            if brief.get("locator", {}).get("kind") == "t4":
                continue
            sn = title_season_number(brief.get("title", ""))
            # 兼容旧链接里的第 1 季 guid：片名第 4 季时仍映射到真实的第 4 季。
            if sg in (season_guid(g, sn), season_guid(g, 1)):
                return {"online_guid": g, "season": sn,
                        "episode_guids": self.tv_episode_guids(g)}
        return None

    def episode_lines(self, ep_g: str) -> list[str]:
        self._ensure_index()
        ep = self._ep_index.get(ep_g)
        return list(ep["_per"].keys()) if ep else []

    def target_lines(self, target: dict) -> list[dict]:
        """给定 resolve 出的播放目标，枚举该集（或电影正片）在各线路下的地址。
        返回 [{line,url,m3u8}]，默认线路排最前。"""
        og = target.get("online_guid")
        brief = self._titles.get(og)
        if not brief:
            return []
        if brief.get("locator", {}).get("kind") == "t4":
            eg = target.get("ep_guid") or self.episode_guid_at(
                og, int(target.get("index") or 0))
            return [dict(self._ep_resolve(eg, line), m3u8=False)
                    for line in self.episode_lines(eg)]
        idx = int(target.get("index", 0) or 0)
        default = self.best_line(og)
        out, seen_url = [], set()
        ordered = ([default] if default else []) + \
                  [ln for ln in brief.get("lines", {}) if ln != default]
        for ln in ordered:
            # 旧 xiaoya provider 的目录 vod_id 只是占位，唯一真实入口是
            # builtin-xiaoya 虚拟手动线；历史快照也不得进入菜单/竞速。
            # builtin-pansou / builtin-xiaoya 是手切线：不进线路枚举（手动线由
            # app.py 单独追加到菜单），避免被当成普通线参与竞速或作默认。
            if str(ln).startswith("xiaoya::") or str(ln).startswith("builtin-pansou::") \
                    or str(ln).startswith("builtin-xiaoya::"):
                continue
            if LINE_SKIP_PREFIXES and str(ln).startswith(LINE_SKIP_PREFIXES):
                continue
            eps = self._direct_eps(brief, ln)
            if idx >= len(eps):
                continue
            url = eps[idx]["url"]
            if url in seen_url:
                continue
            seen_url.add(url)
            out.append({"line": ln, "url": url,
                        "m3u8": is_hls_url(url),
                        "redirect": bool(eps[idx].get("redirect")),
                        "resolve": bool(eps[idx].get("resolve")),
                        "xsrc": bool(eps[idx].get("xsrc") or eps[idx].get("dduo")),
                        "xinmo": bool(eps[idx].get("xinmo")),
                        "play_from": eps[idx].get("play_from", ""),
                        "online_guid": og, "index": idx,
                        "headers": eps[idx].get("headers", {})})
        return out

    def title_lines(self, og: str) -> list[str]:
        """该标题有直链的线路名（按直链集数降序）。"""
        brief = self._titles.get(og)
        if not brief:
            return []
        out = [(ln, len(self._direct_eps(brief, ln)))
               for ln in brief.get("lines", {})]
        return [ln for ln, n in sorted(out, key=lambda x: -x[1]) if n > 0]

    def _prune_memory_locked(self, keep_guards: set):
        """内存软上限：条数远超配置上限时，丢最旧的非保护条目。
        磁盘裁剪只影响落盘快照；这个防止长跑进程内存与索引无界增长（issue #42）。"""
        max_n, _, _ = _cache_cfg()
        ceiling = int(max_n * 1.5)
        if len(self._titles) <= ceiling:
            return False
        keys = [k for k in self._titles.keys()
                if k not in keep_guards and k not in self._pinned]
        drop_n = len(self._titles) - max_n
        for k in keys[:max(0, drop_n)]:
            b = self._titles.pop(k, None)
            self._orig.pop(k, None)
            if b is not None and not self._index_dirty:
                self._drop_title_index(k, b)
        return True

    def pin_titles(self, guids) -> None:
        """标记仍被二级线路墙快照引用的 guid，缓存裁剪时优先保留。"""
        with self._lock:
            self._pinned.update(str(g) for g in guids if g)

    def unpin_titles(self, guids) -> None:
        """释放不再被线路墙引用的 guid。"""
        with self._lock:
            for g in guids or ():
                self._pinned.discard(str(g))

    def _snapshot_capped(self) -> tuple[dict, dict]:
        """在锁内按「条数上限 + 字节上限」裁剪出待落盘快照。
        只裁剪落盘内容，不动内存；按插入顺序丢最旧（dict 保序，最近搜索在后）。"""
        max_n, max_bytes, _ = _cache_cfg()
        pin = self._pinned
        g_items = list(self._titles.items())
        o_items = list(self._orig.items())
        # 1) 条数上限：仍被线路墙引用的 pinned 优先保留，剩余名额给最近的普通条目
        if len(g_items) > max_n:
            pinned_items = [(k, v) for k, v in g_items if k in pin][-max_n:]
            room = max_n - len(pinned_items)
            free_items = ([(k, v) for k, v in g_items if k not in pin][-room:]
                          if room > 0 else [])
            keep = {k for k, _ in pinned_items} | {k for k, _ in free_items}
            g_items = [(k, v) for k, v in g_items if k in keep]
            o_items = [(k, v) for k, v in o_items if k in keep]
        # 2) 字节上限（0=不限制）。逐条算【UTF-8 字节】长度（titles + 对应 orig；
        #    中文在磁盘上 3 字节/字，不能用字符 len 估算），从最旧丢到达标，留 2% 余量。
        #    丢弃顺序：先普通条目（最旧优先），再 pinned（最旧优先），保证线路墙片尽量留下。
        if max_bytes > 0:
            def _bsize(v) -> int:
                return len(json.dumps(v, ensure_ascii=False).encode("utf-8"))
            o_map = dict(o_items)
            budget = max_bytes * 0.92
            sizes = [_bsize(b) + _bsize(o_map.get(k, "")) for k, b in g_items]
            total = sum(sizes) + 256
            order = ([i for i, (k, _) in enumerate(g_items) if k not in pin] +
                     [i for i, (k, _) in enumerate(g_items) if k in pin])
            drop_set: set[int] = set()
            for i in order:
                if total <= budget:
                    break
                total -= sizes[i]
                drop_set.add(i)
            if drop_set:
                g_items = [x for i, x in enumerate(g_items) if i not in drop_set]
                keep = {k for k, _ in g_items}
                o_items = [(k, v) for k, v in o_items if k in keep]
        return dict(g_items), dict(o_items)

    def _flush_now(self) -> bool:
        """实际落盘：锁内取裁剪快照，锁外序列化+原子替换（写盘不阻塞搜索/读）。"""
        # 串行化“快照→临时文件→replace”，避免后台flush与close竞争同一.tmp。
        # 与标题读写锁分离，序列化和磁盘IO仍不阻塞搜索/读。
        with self._flush_lock:
            if not self._dirty:
                return False
            try:
                with self._lock:
                    if not self._dirty:
                        return False
                    # 先关闭本批次：快照之后的新写入必须重新标脏，不能被写完后盲清掉。
                    self._dirty = False
                    titles, orig = self._snapshot_capped()
                self._state.parent.mkdir(parents=True, exist_ok=True)
                data = json.dumps({"titles": titles, "orig": orig},
                                  ensure_ascii=False)
                tmp = self._state.with_suffix(".tmp")
                tmp.write_text(data, encoding="utf-8")
                try:
                    os.chmod(tmp, 0o600)  # titles 含网盘分享链接+提取码
                except OSError:
                    pass
                os.replace(tmp, self._state)
                return True
            except Exception:
                # 快照/序列化/写盘任一阶段失败都必须保留重试标记。
                with self._lock:
                    self._dirty = True
                return False

    def flush(self, wait: bool = True) -> bool:
        """对外的立即落盘（关闭进程时调用）。wait=True 时同步写完。"""
        with self._lock:
            if not self._dirty:
                return True
        if wait:
            return self._flush_now()
        self._ensure_writer()
        return True

    def close(self):
        """进程关闭：停掉防抖线程并尽力把最后一批脏数据写盘。"""
        self._closing = True
        writer = self._writer
        if writer and writer.is_alive() and writer is not threading.current_thread():
            # 先等在途后台批次退出，再以同一flush互斥锁做最后一次同步落盘。
            writer.join()
        try:
            self._flush_now()
        except Exception:
            pass

    def remember_titles(self, titles: list[providers.OnlineTitle]) -> list[dict]:
        import inject
        now = time.time()
        briefs = []
        changed: dict[str, dict | None] = {}
        with self._lock:
            for t in titles:
                g = make_guid(t)
                b = inject.brief_of(t)
                changed.setdefault(g, self._titles.get(g))
                self._titles[g] = b
                self._orig[g] = t.online_id
                self._detail_cache[t.online_id] = t
                briefs.append(b)
            self._play = {k: v for k, v in self._play.items() if now - v["ts"] < _TTL}
            self._prune_memory_locked({make_guid(t) for t in titles})
            self._dirty = True
            self._schedule_flush()
            # 索引按变更标题增量更新，不再整库重建（3468 标题全重建约 440s）。
            self._apply_index_changes(changed)
        return briefs

    def remember_merged(self, briefs: list[dict], *,
                        preserve_lines: bool = False) -> list[dict]:
        """保存跨源合并后的 brief（guid 已在 brief 内确定）。

        preserve_lines=True 时把线路当作增补摘要：旧线路保留，同线取更长
        的集列表；默认仍整块替换，供完整刷新时移除已下线的来源。
        """
        changed: dict[str, dict | None] = {}
        with self._lock:
            for b in briefs:
                old = self._titles.get(b["guid"])
                if b.get("locator", {}).get("kind") == "t4" and old and old.get("lines"):
                    # A search card must not erase loaded detail or historical episode IDs.
                    locator = dict(b["locator"], loaded_at=0)
                    b = dict(b, lines=old["lines"], locator=locator)
                # 聚合/补线 brief 只是"线路目录"级摘要：整包替换会把详情里的
                # 简介/演员/评分/海报以及 t4 已加载的 locator 冲掉（详情页简介
                # 变空、播放页元数据丢失）。改为在原记录上增量覆盖，空值不覆盖
                # 已有内容，只有线路这种真正要合并的字段才整块更新。
                if old is not None:
                    merged = dict(old)
                    for key, value in b.items():
                        if key == "lines":
                            if preserve_lines:
                                # 搜索/聚合摘要常只带当前线路的 1 集；不能覆盖
                                # 详情里多线路多集。旧线保留，同线取更长。
                                old_lines = merged.get("lines") or {}
                                new_lines = value if isinstance(value, dict) else {}
                                union = dict(old_lines) if isinstance(old_lines, dict) else {}
                                for ln, eps in new_lines.items():
                                    cur = union.get(ln)
                                    if not isinstance(cur, list) or (
                                            isinstance(eps, list)
                                            and len(eps) >= len(cur)):
                                        union[ln] = eps
                                merged[key] = union
                            else:
                                merged[key] = value
                            continue
                        if key == "locator" and merged.get("locator", {}).get(
                                "kind") == "t4":
                            # t4 详情定位信息由 t4 索引维护，聚合 brief 的
                            # locator 只是 CMS 来源标记，不能覆盖它。
                            continue
                        if value in (None, "", [], {}):
                            continue
                        merged[key] = value
                    merged["guid"] = b["guid"]
                    b = merged
                changed.setdefault(b["guid"], old)
                self._titles[b["guid"]] = b
                self._orig.setdefault(b["guid"], b.get("online_id", ""))
            self._prune_memory_locked({b["guid"] for b in briefs})
            self._dirty = True
            self._schedule_flush()
            self._apply_index_changes(changed)
        return briefs

    @staticmethod
    def _line_source_id(line: str) -> str:
        return str(line).split("::", 1)[0]

    def _folder_result(self, guid: str, state: dict, accepted: bool,
                       reason: str, before: int = 0, after: int = 0,
                       added: list[str] | None = None,
                       removed: list[str] | None = None,
                       *, removed_detail: list[dict] | None = None,
                       removed_truncated: bool = False,
                       contradictions: list[str] | None = None,
                       alias_of: dict[str, str] | None = None) -> dict:
        sources = copy.deepcopy(state.get("sources") or {})
        # degraded 必须包含 degraded_empty：上游"报成功但零行"同样是降级态，
        # 否则调用方会把它当健康 complete 处理，DONE-with-degraded 永远不成立。
        degraded = any(s.get("status") in {STATUS_TIMEOUT, STATUS_ERROR,
                                           STATUS_DEGRADED_EMPTY}
                       for s in sources.values())
        return {
            "accepted": accepted,
            # 提交结果自带代际账本，调用方/日志/验收无需再解析日志行。
            "before": int(before),
            "after": int(after),
            "added": sorted(added or []),
            "removed": sorted(removed or []),
            # 内部账本：每条被清线路的来源（disabled / explicit_delete /
            # complete_success_empty），调用方与门禁用它代替"从行名反推"。
            "removed_detail": list(removed_detail or []),
            "removed_truncated": bool(removed_truncated),
            # 内部字段：哪些源出现"报成功但零行"的自相矛盾，供调用方/门禁
            # 结构化断言，不必从日志文本里抠。
            "contradiction_sources": sorted(contradictions or []),
            "brief": self._titles.get(guid),
            "source_hash": state["source_hash"],
            "phase": state["phase"],
            "revision": state["revision"],
            "reason": reason,
            "degraded": degraded,
            "retry": degraded,
            "sources": sources,
            **({"alias_of": dict(alias_of)} if alias_of else {}),
        }

    @staticmethod
    def _folder_log(guid: str, source_hash: str, phase: str, revision: int,
                    before: int, after: int, added: list[str],
                    removed: list[str], reason: str,
                    removed_detail: list[dict] | None = None,
                    ctx: str = "") -> None:
        """打一条 `folder merge` 日志（只记键与数量，绝不打印播放 URL）。

        `removed_detail` 截前 4 条，带 owner 状态与 phase；`ctx` 标出提交路径。
        """
        # 只留前 4 条明细：事故复盘要 owner/status，不需要把上百行全打进 journal。
        limit = 4
        rows = list(removed_detail or [])[:limit]
        _log.info(
            "folder merge guid=%s source_hash=%s phase=%s revision=%d "
            "before=%d after=%d added=%s removed=%s reason=%s "
            "removed_detail=%s ctx=%s",
            guid, source_hash, phase, revision, before, after,
            added, removed, reason, rows, ctx)

    def _prune_folder_empty_locked(self, now: float) -> None:
        expired = [key for key, ts in self._folder_empty.items()
                   if now - ts >= _FOLDER_EMPTY_TTL]
        for key in expired:
            self._folder_empty.pop(key, None)
        overflow = len(self._folder_empty) - _FOLDER_EMPTY_MAX
        if overflow > 0:
            oldest = sorted(self._folder_empty, key=self._folder_empty.get)
            for key in oldest[:overflow]:
                self._folder_empty.pop(key, None)

    def folder_negative_hit(self, source_hash: str, source_id: str, title: str,
                            *, manual_refresh: bool = False) -> bool:
        """查询 success_empty 短 TTL 负缓存；手动刷新只绕过、不清空证据。"""
        if manual_refresh:
            return False
        key = (source_hash, source_id, title)
        with self._lock:
            now = time.monotonic()
            self._prune_folder_empty_locked(now)
            ts = self._folder_empty.get(key)
            return ts is not None and now - ts < _FOLDER_EMPTY_TTL

    def merge_source_results(self, guid: str, source_hash: str, phase: str,
                             revision: int, brief: dict | None = None,
                             source_results: dict[str, dict] | None = None,
                             reason: str = "",
                             line_owner_of: dict[str, str] | None = None) -> dict:
        """在 store 锁内按聚合代际合并各源结果，绝不整包覆盖并发结果。

        ``source_results[source_id]`` 必须携带独立 status；success_rows 的 lines
        也只能属于该 source_id。revision 由调用方在任务启动时单调分配，因而旧
        source_hash 的迟到任务即使后完成，也无法覆盖新一代 complete 结果。

        ``line_owner_of`` 把历史显示名前缀（如内置红果卡的
        ``红果短剧(Web容器)::``）映射到真正的源 id；归属判定统一走它，绝不靠
        "前缀是不是配置里的 id"猜，否则这些线会被误判成源已消失而清掉。
        """
        if not guid or not source_hash:
            raise ValueError("guid and source_hash are required")
        if phase not in _FOLDER_PHASES:
            raise ValueError(f"unknown folder phase: {phase}")
        if isinstance(revision, bool) or not isinstance(revision, int):
            raise TypeError("revision must be an int")
        alias = dict(line_owner_of or {})

        def _owner(line: str) -> str:
            prefix = self._line_source_id(line)
            return alias.get(prefix, prefix)

        results = copy.deepcopy(source_results or {})
        if not isinstance(results, dict):
            raise TypeError("source_results must be a dict")
        # 归一化只在这里做一次：上游"报成功但零行"不是"查到 0 条"，直接降级为
        # degraded_empty，绝不允许它进 success_empty 的"complete 清线"分支。
        for _sid, _result in results.items():
            if (isinstance(_result, dict)
                    and _result.get("status") == STATUS_SUCCESS_ROWS
                    and not (_result.get("lines") or {})):
                _result["status"] = STATUS_DEGRADED_EMPTY
                _result.pop("lines", None)
        metadata = copy.deepcopy(brief) if brief is not None else None
        if metadata is not None and not isinstance(metadata, dict):
            raise TypeError("brief must be a dict")
        for source_id, result in results.items():
            if not source_id or not isinstance(result, dict):
                raise ValueError("each source result needs a source_id and dict body")
            status = result.get("status")
            if status not in _SOURCE_STATUSES:
                raise ValueError(f"unknown source status: {status}")
            lines = result.get("lines") or {}
            if not isinstance(lines, dict):
                raise TypeError("source lines must be a dict")
            if status == STATUS_SUCCESS_ROWS:
                for line, episodes in lines.items():
                    if _owner(line) != source_id:
                        raise ValueError("source result line owner mismatch")
                    if not isinstance(episodes, list):
                        raise TypeError("source line episodes must be a list")

        with self._lock:
            current = self._folder_states.get(guid)
            old = self._titles.get(guid)
            before_lines = dict((old or {}).get("lines") or {})
            before = len(before_lines)
            reject = ""
            duplicate = False
            if current is not None:
                same_hash = current["source_hash"] == source_hash
                if same_hash and revision < current["revision"]:
                    reject = "stale_revision"
                elif not same_hash and revision <= current["revision"]:
                    reject = "stale_source_hash"
                elif (same_hash and revision == current["revision"]
                      and current["phase"] == "complete"):
                    if phase == "complete":
                        duplicate = True
                    else:
                        reject = "generation_complete"
            if reject:
                self._folder_log(guid, source_hash, phase, revision, before,
                                 before, [], [], reject)
                return self._folder_result(guid, current, False, reject)
            if duplicate:
                self._folder_log(guid, source_hash, phase, revision, before,
                                 before, [], [], "duplicate_complete")
                return self._folder_result(guid, current, True,
                                           "duplicate_complete")

            new_generation = (current is None or revision > current["revision"]
                              or current["source_hash"] != source_hash)
            sources = ({} if new_generation else
                       copy.deepcopy(current.get("sources") or {}))
            base = dict(old or {})
            if metadata is not None:
                for key, value in metadata.items():
                    if key in {"guid", "lines"}:
                        continue
                    # 聚合 brief 只是"线路目录"级的摘要：详情里的简介/演员/海报/
                    # 评分等富字段必须保留，不能被同名同年聚合的最小 brief 覆盖
                    # （否则详情页简介变空、播放页元数据丢失）。只在原记录缺该
                    # 字段时才用聚合值补齐。
                    if base.get(key) not in (None, "", [], {}):
                        continue
                    base[key] = value
            base["guid"] = guid
            lines = dict(before_lines)
            removed_detail: list[dict] = []
            contradictions: list[str] = []
            now = time.monotonic()
            self._prune_folder_empty_locked(now)
            title = str(base.get("title") or "")
            negative_key = (source_hash, "", title)

            for source_id, result in results.items():
                status = result["status"]
                negative_key = (source_hash, source_id, title)
                previous = sources.get(source_id) or {}
                previous_rows = (int(previous.get("line_count") or 0) > 0
                                 or previous.get("status") == STATUS_SUCCESS_ROWS
                                 or any(_owner(line) == source_id
                                        for line in lines))
                if (phase == "provisional" and status == STATUS_SUCCESS_EMPTY
                        and previous_rows):
                    # 同代 provisional 只增不减：上一轮该源有过线路，本轮
                    # success_empty 不得删线（多半是查询名带平台噪声导致的假空），
                    # 降级记为 degraded_empty 等 complete 的权威结论或退避重试。
                    owned_count = sum(_owner(line) == source_id
                                      for line in lines)
                    sources[source_id] = {
                        "status": STATUS_DEGRADED_EMPTY,
                        "degraded": True,
                        "retry": True,
                        "last_known_good": True,
                        "line_count": owned_count,
                    }
                    # 这里把 success_empty 抹平成 degraded_empty，必须留下可区分的
                    # 固定枚举原因（与零行 success_rows 同一条可观测契约），否则
                    # 事故复盘只能看到 degraded，分不清死源与撒谎。
                    contradictions.append(source_id)
                    continue
                if (phase == "provisional" and status == STATUS_DISABLED
                        and previous_rows):
                    # provisional 只增不减：本代无权威结论时的 disabled 是瞬时视图，
                    # 据此删线即 beta.3 洗线事故重演；降级 degraded_empty 保留 LKG。
                    owned_count = sum(_owner(line) == source_id
                                      for line in lines)
                    sources[source_id] = {
                        "status": STATUS_DEGRADED_EMPTY,
                        "degraded": True,
                        "retry": True,
                        "last_known_good": owned_count > 0,
                        "line_count": owned_count,
                    }
                    # 同理：provisional 的瞬时 disabled 被抹平成 degraded_empty，
                    # 也要留下固定枚举原因，便于复盘区分瞬时抖动与真禁用。
                    contradictions.append(source_id)
                    continue
                if status == STATUS_DEGRADED_EMPTY:
                    # 上游"报成功但零行"：保留 last-known-good，任何 phase 都不删线。
                    owned_count = sum(_owner(line) == source_id
                                      for line in lines)
                    sources[source_id] = {
                        "status": STATUS_DEGRADED_EMPTY,
                        "degraded": True,
                        "retry": True,
                        "last_known_good": owned_count > 0,
                        "line_count": owned_count,
                    }
                    contradictions.append(source_id)
                    continue
                if status in {STATUS_SUCCESS_EMPTY, STATUS_DISABLED}:
                    # 只允许本源的真实空结果/禁用替换本源，整次无匹配不清其它源。
                    # success_rows 只增量并入：旧线即使本次没回传也保留（线路数不得减少），
                    # 因此它永远不可能出现在 removed / removed_detail 里。
                    remove_reason = (STATUS_DISABLED if status == STATUS_DISABLED
                                     else STATUS_REASON_COMPLETE_SUCCESS_EMPTY)
                    for line in list(lines):
                        if _owner(line) == source_id:
                            lines.pop(line, None)
                            removed_detail.append({
                                "line": line,
                                "source_id": source_id,
                                "phase": phase,
                                "status": status,
                                "reason": remove_reason,
                            })
                # P0（beta.8）：上游对"终态但手里有行"（timeout/degraded_empty/
                # error）补了 result["lines"]；若这里仍只吃 SUCCESS_ROWS，那些行
                # 到消费端会被整批忽略、落库仍是 0（上游补丁单独落地等于空转）。
                # 行只来自本代快照 owned，不是 LKG，不会把上一代死线复活。
                if status == STATUS_SUCCESS_ROWS or (
                        result.get("lines")
                        and status in {STATUS_TIMEOUT, STATUS_DEGRADED_EMPTY,
                                       STATUS_ERROR}):
                    for line, episodes in (result.get("lines") or {}).items():
                        lines[line] = copy.deepcopy(episodes)
                    if status == STATUS_SUCCESS_ROWS:
                        self._folder_empty.pop(negative_key, None)
                elif status == STATUS_SUCCESS_EMPTY:
                    self._folder_empty[negative_key] = now
                    self._prune_folder_empty_locked(now)
                elif status == STATUS_DISABLED:
                    for key in list(self._folder_empty):
                        if key[1] == source_id:
                            self._folder_empty.pop(key, None)
                failed = status in {STATUS_TIMEOUT, STATUS_ERROR}
                owned_count = sum(_owner(line) == source_id
                                  for line in lines)
                sources[source_id] = {
                    "status": status,
                    "degraded": failed,
                    "retry": failed,
                    "last_known_good": failed and owned_count > 0,
                    "line_count": owned_count,
                }

            # 视图去重的别名账本：legacy 显示名前缀的线路不销毁身份（老 guid 仍
            # 可播放），只记它指向 canonical 源 id。投影层按 owner 聚合即可折叠成
            # 一张卡；本账本是权威旁证，供 _wall_provider 优先取用与诊断使用。
            # 结转：旧账本里"本轮 brief 不再携带的 legacy 线"必须保住；同一 line
            # 若本轮 owner 变了，用新值覆盖。账本只来自入参 line_owner_of 与旧记录，
            # store 不解析显示名到 canonical（那需要 config/别名表，属 app 层）。
            alias_of = dict((old or {}).get("alias_of") or {})
            ledger_lines = set(lines) | set(alias) \
                | set((metadata or {}).get("lines") or {})
            for line in ledger_lines:
                owner = _owner(line)
                if owner and self._line_source_id(line) != owner:
                    alias_of[line] = owner
            # 入参 owner 表里"旧记录中已存在的 line"的变更必须覆盖旧值：
            # 本轮 lines 可能只带 canonical 线，legacy 线的归属变化只能从这里看到。
            for _line, _owner_id in alias.items():
                if not _owner_id:
                    continue
                if _line in (base.get("lines") or {}) or _line in alias_of:
                    if self._line_source_id(_line) != _owner_id:
                        alias_of[_line] = _owner_id
            if alias_of:
                base["alias_of"] = alias_of
            else:
                base.pop("alias_of", None)
            state = {"source_hash": source_hash, "phase": phase,
                     "revision": revision, "sources": sources}
            # 空结果且没有卡片元数据时只记录代际，不制造会阻塞后续绑定的空标题。
            if old is not None or metadata is not None or lines:
                base["lines"] = lines
                self._titles[guid] = base
                self._orig.setdefault(guid, base.get("online_id", ""))
                self._prune_memory_locked({guid})
                self._dirty = True
                self._schedule_flush()
                self._apply_index_changes({guid: old})
            self._folder_states[guid] = state
            after = len(lines)
            added = sorted(set(lines) - set(before_lines))
            removed = sorted(set(before_lines) - set(lines))
            removed_detail.sort(key=lambda row: str(row.get("line") or ""))
            removed_truncated = len(removed_detail) > _REMOVE_DETAIL_MAX
            if removed_truncated:
                removed_detail = removed_detail[:_REMOVE_DETAIL_MAX]
            self._folder_log(guid, source_hash, phase, revision, before, after,
                             added, removed, reason,
                             removed_detail=removed_detail,
                             ctx=str(getattr(self, "_folder_log_ctx", "") or ""))
            if contradictions:
                # 状态被抹平是这两次事故的共同原因：矛盾输入必须留下可区分的
                # 固定枚举原因，而不是只写一个 "degraded" 让人分不清死源与撒谎。
                self._folder_log(
                    guid, source_hash, phase, revision, before, after, added,
                    removed,
                    f"{STATUS_CONTRADICTION_REASON}:{','.join(sorted(contradictions))}",
                    removed_detail=removed_detail,
                    ctx=str(getattr(self, "_folder_log_ctx", "") or ""))
            return self._folder_result(guid, state, True, reason,
                                       before, after, added, removed,
                                       removed_detail=removed_detail,
                                       removed_truncated=removed_truncated,
                                       contradictions=contradictions,
                                       alias_of=alias_of)

    def remove_title(self, guid: str) -> bool:
        """显式移除影片卡及其目录代际、负缓存和全部固定线媒体索引。"""
        with self._lock:
            old = self._titles.pop(guid, None)
            existed = old is not None or guid in self._orig or guid in self._folder_states
            self._orig.pop(guid, None)
            self._folder_states.pop(guid, None)
            title = str((old or {}).get("title") or "")
            if title:
                for key in list(self._folder_empty):
                    if key[2] == title:
                        self._folder_empty.pop(key, None)
            if old is not None:
                self._drop_title_index(guid, old)
            if existed:
                self._dirty = True
                self._schedule_flush()
            return existed

    def remove_source(self, source_id: str) -> int:
        """源被禁用/删除时清理其所有线路与固定线哈希，不动其它源 LKG。"""
        if not source_id:
            return 0
        changed = {}
        with self._lock:
            for guid, brief in self._titles.items():
                lines = dict(brief.get("lines") or {})
                kept = {line: episodes for line, episodes in lines.items()
                        if self._line_source_id(line) != source_id}
                if len(kept) == len(lines):
                    continue
                old_brief = dict(brief)
                brief["lines"] = kept
                changed[guid] = old_brief
            # timeout/error 源可能没有自有线路，仍须清掉 degraded/retry 状态。
            for state in self._folder_states.values():
                state.get("sources", {}).pop(source_id, None)
            for key in list(self._folder_empty):
                if key[1] == source_id:
                    self._folder_empty.pop(key, None)
            if changed:
                self._dirty = True
                self._schedule_flush()
                self._apply_index_changes(changed)
            return len(changed)

    def replace_t4_detail(self, guid: str, title: providers.OnlineTitle) -> dict:
        import inject
        with self._lock:
            old = self._titles.get(guid)
            brief = dict(inject.brief_of(title), guid=guid)
            self._titles[guid] = brief
            self._orig[guid] = title.online_id
            self._dirty = True
            self._schedule_flush()
            self._apply_index_changes({guid: old})
            return brief

    def folder_phase_revision(self, guid: str) -> tuple[str, int]:
        """(phase, revision)；没有记录时 ("", 0)。

        供提交方判断"这次 complete 是否与已提交的 completely 相同"：相同就复用
        当前号，让 duplicate_complete 分支接受，而不是把 revision 顶高制造假代际。
        """
        with self._lock:
            state = self._folder_states.get(guid) or {}
            return (str(state.get("phase") or ""),
                    int(state.get("revision") or 0))

    def get_title_by_guid(self, guid: str) -> Optional[dict]:
        with self._lock:
            return self._titles.get(guid)

    def find_title_with_line(self, title: str, line: str) -> Optional[str]:
        """同名标题常因不同搜索/聚合路径各存一条、且只挂部分线路。当播放页记录里
        没有用户所选线路时，按片名找到「包含该线路、线路最多」的另一条记录，返回其
        guid，避免静默退回第一条死链。"""
        if not title or not line:
            return None
        best, best_n = None, -1
        disp = line.split("::", 1)[1] if "::" in line else line
        with self._lock:
            for g, b in self._titles.items():
                if b.get("title") != title:
                    continue
                lines = b.get("lines") or {}
                hit = line in lines or any(
                    k == line or ("::" in k and k.split("::", 1)[1] == disp)
                    for k in lines)
                if hit and len(lines) > best_n:
                    best, best_n = g, len(lines)
        return best

    def provider_of(self, online_guid: str) -> str:
        """guid 对应标题所属资源源 id（来自 online_id "<provider>:<vod_id>"）。"""
        with self._lock:
            return (self._orig.get(online_guid, "") or "").split(":", 1)[0]

    def remember_detail(self, t: providers.OnlineTitle) -> str:
        import inject
        with self._lock:
            g = make_guid(t)
            old = self._titles.get(g)
            self._titles[g] = inject.brief_of(t)
            self._orig[g] = t.online_id
            self._detail_cache[t.online_id] = t
            self._prune_memory_locked({g})
            self._dirty = True
            self._schedule_flush()
            self._apply_index_changes({g: old})
        return g

    def get_detail(self, online_id: str) -> Optional[providers.OnlineTitle]:
        with self._lock:
            return self._detail_cache.get(online_id)

    def online_guid_by_media(self, mg: str) -> Optional[str]:
        # 标题级 media/video guid 已在 _media_index 里（t: 元数据），O(1) 反查；
        # 旧实现每次全表扫描 titles 并逐个算两遍 md5（4000 条实测约 6.9ms，
        # 且持锁、起播路径多次调用，官方/榜单 guid 的 miss 路径同样被拖）。
        # 集级 guid（e:）保持旧语义返回 None；索引由增量更新维护
        # （media_guid_known 同样只信索引），未命中即不在库。
        if not mg:
            return None
        self._ensure_index()
        ref = self._media_index.get(mg)
        if not ref or ref[:1] != "t":
            return None
        try:
            og = json.loads(ref[2:]).get("og")
        except Exception:
            return None
        return og if og and og in self._titles else None

    # ---- 季 / 集（原生 TV 选集）----
    @staticmethod
    def _playable(eps: list[dict]) -> list[dict]:
        return [e for e in eps if e.get("direct") or e.get("resolve") or e.get("t4")]

    def _best_line_of_brief(self, brief: dict) -> str | None:
        """不查 self._titles 的默认线计算（增量索引对旧快照反索引时也要正确）。"""
        # 直链线路优先于仅可解析的线路
        best, bestn, best_direct = None, -1, False
        for ln, eps in brief.get("lines", {}).items():
            if str(ln).startswith("xiaoya::") or str(ln).startswith("builtin-pansou::") \
                    or str(ln).startswith("builtin-xiaoya::"):
                continue  # 旧目录占位线与手切线永不作默认（见 target_lines）
            play = self._playable(eps)
            nd = sum(1 for e in play if e.get("direct"))
            if not play:
                continue
            direct = nd > 0
            if (direct != best_direct and direct) or \
               (direct == best_direct and len(play) > bestn):
                best, bestn, best_direct = ln, len(play), direct
        return best

    def best_line(self, guid: str) -> str | None:
        brief = self.get_title_by_guid(guid)
        if not brief:
            return None
        return self._best_line_of_brief(brief)

    def episode_count(self, guid: str, line: str | None = None) -> int:
        brief = self.get_title_by_guid(guid)
        if not brief:
            return 0
        if brief.get("locator", {}).get("kind") == "t4" and not line:
            self._ensure_index()
            return len(self._t4_episode_guids.get(guid, []))
        ln = line if line in brief.get("lines", {}) else self.best_line(guid)
        if not ln:
            return 0
        return len(self._playable(brief["lines"][ln]))

    def season_episode(self, season_g: str, index: int) -> Optional[dict]:
        """由伪造的 season guid 与集序号返回在线标题 guid / 线路 / 集。"""
        meta = self.get_season(season_g)
        if meta:
            guids = meta["episode_guids"]
            return self.get_episode_target(guids[index]) if 0 <= index < len(guids) else None
        for g in self._titles:
            sn = title_season_number(self._titles[g].get("title") or "")
            if season_g in (season_guid(g, sn), season_guid(g, 1)):
                ln = self.best_line(g)
                return self.resolve_episode(g, ln, index)
        return None

    def resolve_episode_guid(self, ep_g: str) -> Optional[dict]:
        """由伪造的 episode guid 反查真实播放地址。"""
        for g, brief in self._titles.items():
            for ln, eps in brief.get("lines", {}).items():
                dirs = [e for e in eps if e.get("direct")]
                for i, e in enumerate(dirs):
                    if episode_guid(g, ln, i) == ep_g:
                        return {"online_guid": g, "url": e["url"],
                                "headers": e.get("headers", {}), "line": ln,
                                "index": i, "total": len(dirs),
                                "ep_title": e["title"], "title": brief.get("title", "")}
        return None

    def list_episodes(self, guid: str, line: str | None = None) -> list[dict]:
        """返回某线路（或第一条可播线路）下所有可直放剧集。"""
        brief = self.get_title_by_guid(guid)
        if not brief:
            return []
        lines = brief.get("lines", {})
        name = line if line in lines else next(iter(lines), None)
        if name is None:
            return []
        return [dict(e, _line=name) for e in lines[name] if e.get("direct")]

    def resolve_episode(self, guid: str, line: str | None = None,
                        ep_index: int = 0) -> Optional[dict]:
        """解析出某一集的真实地址。返回 {url,headers,line,index,total,ep_title}。"""
        brief = self.get_title_by_guid(guid)
        if not brief:
            return None
        if brief.get("locator", {}).get("kind") == "t4":
            eg = self.episode_guid_at(guid, int(ep_index or 0))
            return self._ep_resolve(eg, line) if eg else None
        lines = brief.get("lines", {})
        if line and str(line).startswith("xiaoya::"):
            return None  # 旧占位线即使存在于历史快照也不可起播
        # 选线路：指定 > 第一条可播（直链优先，其次可解析页）
        name = None
        if line and line in lines and self._playable(lines[line]):
            name = line
        else:
            # 直链优先；旧 xiaoya 目录占位线不得作为兜底默认。
            for ln, eps in lines.items():
                if str(ln).startswith("xiaoya::"):
                    continue
                if any(e.get("direct") for e in eps):
                    name = ln
                    break
            if name is None:
                for ln, eps in lines.items():
                    if str(ln).startswith("xiaoya::"):
                        continue
                    if self._playable(eps):
                        name = ln
                        break
        if name is None:
            return None
        eps = self._playable(lines[name])
        if not eps:
            return None
        ep_index = max(0, min(int(ep_index or 0), len(eps) - 1))
        ep = eps[ep_index]
        return {"url": ep["url"], "headers": ep.get("headers", {}),
                "line": name, "index": ep_index, "total": len(eps),
                "resolve": bool(ep.get("resolve")),
                "redirect": bool(ep.get("redirect")),
                "xsrc": bool(ep.get("xsrc") or ep.get("dduo")),
                "xinmo": bool(ep.get("xinmo")),
                "play_from": ep.get("play_from", ""),
                "online_guid": guid,
                # 补 m3u8 标记：_episode_candidates 复用本结果，缺标记会让 .m3u8 直链
                # 在探测时被当成非 HLS 走 Range 分支、拿到清单文本误判死线（秒播退化根因）。
                "m3u8": is_hls_url(ep.get("url", "")),
                "ep_title": ep["title"], "title": brief.get("title", "")}

    def first_playable(self, guid: str) -> Optional[dict]:
        brief = self.get_title_by_guid(guid)
        if not brief:
            return None
        for line, eps in brief["lines"].items():
            for ep in eps:
                if ep.get("direct"):
                    return {"line": line, "ep": ep}
        return None

    def create_play(self, guid: str, line: str | None = None, ep_index: int = 0):
        brief = self.get_title_by_guid(guid)
        if not brief:
            return None
        lines = brief["lines"]
        name = line if line in lines else next(iter(lines), None)
        if name is None:
            return None
        eps = [e for e in lines[name] if e.get("direct")]
        if not eps:
            return None
        ep_index = max(0, min(ep_index, len(eps) - 1))
        ep = eps[ep_index]
        psid = uuid.uuid4().hex
        with self._lock:
            self._play[psid] = {
                "url": ep["url"], "headers": ep.get("headers", {}),
                "title": brief["title"], "ep": ep["title"], "ts": time.time()}
        return {"psid": psid, "line": name, "ep": ep, "index": ep_index,
                "total": len(eps)}

    def get_play(self, psid: str) -> Optional[dict]:
        with self._lock:
            return self._play.get(psid)


store = Store()
