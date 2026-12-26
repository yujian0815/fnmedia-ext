#!/usr/bin/env python3
"""在线播放进度（继续观看）。state/history.json。

记录由前端高频 POST /play/record 驱动，内存更新 + 限频落盘；
GET /play/list 时与官方本地历史合并，让在线条目出现在「继续观看」。

多用户（issue #5）：在线历史按飞牛账号分区，避免一人看片全家共享进度。
当前账号通过 ``set_current_user``（每个请求由中间件按 token 解析后设置）传递；
未识别身份（本地/无 token/解析失败）落到全局分区 ""，行为与旧版一致。
升级时旧的全局记录会在某个已识别账号首次访问时被其「继承」一次，之后各账号独立。
"""
from __future__ import annotations

import contextvars
import json
import threading
import time
from itertools import islice
from pathlib import Path

import state_paths

# 状态目录可注入（FNM_STATE_DIR），跑测试/预览不写安装位 state。
_STATE = Path(state_paths.data_dir()) / "history.json"
_LOCK = threading.RLock()
_FLUSH_INTERVAL = 3.0
_MAX = 500

# 历史快照（brief snapshot）相关上限。
# store 的 titles 是易失搜索缓存（受字节上限裁剪、随搜索轮换），播放进度需要的
# 影片信息可能已被淘汰，导致「继续播放」找不到落点而从头开始。record 时把重建
# 播放所需的最小 brief 快照一并存入 history，使续播不再依赖 store 是否仍保留该片。
_SNAPSHOT_KEYS = (
    "guid", "online_id", "title", "type_name", "year", "poster", "overview",
    "remarks", "score", "actor", "director", "area", "locator",
    "catalog_cat", "catalog_scope", "catalog_source",
    # 榜单绑定身份（小 dict）：历史横幅按库识别（TMDB 等）需要库归属
    "chart", "douban_id",
)
# 单条快照（含剧集被播放那一集的线路信息）的软上限，超出则不存 lines（只留元信息）。
_SNAPSHOT_MAX_BYTES = 64 * 1024
# 每条历史只快照这一集的线路条目，避免把几百集的整剧 lines 全量塞进 history。
_SNAPSHOT_EP_LINES = 6


# 每个请求设置的当前飞牛账号 guid；"" = 未识别，使用全局分区
_current_user: "contextvars.ContextVar[str]" = contextvars.ContextVar(
    "fnmedia_history_user", default="")
_current_admin: "contextvars.ContextVar[bool]" = contextvars.ContextVar(
    "fnmedia_history_admin", default=False)


def set_current_user(guid: str | None, is_admin: bool = False):
    """设置当前请求的账号分区，返回 (user_token, admin_token) 以便 reset。"""
    return (_current_user.set(str(guid or "")),
            _current_admin.set(bool(is_admin)))


def reset_current_user(tokens) -> None:
    try:
        _current_admin.reset(tokens[1])
        _current_user.reset(tokens[0])
    except (ValueError, LookupError, IndexError, TypeError):
        pass


def current_user() -> str:
    return _current_user.get() or ""


def _ep_index_from_guid(item_guid: str) -> int | None:
    """从【明文】集 guid（ep:<online_guid>:<index>）解析集序号。

    注意：真实落库的 episode guid 是对该明文做 md5 后的 32 位 hash，无法反解，
    因此剧集场景应优先用显式传入的 ep 元数据，此函数仅兼容明文形态/测试。
    """
    if not isinstance(item_guid, str) or not item_guid.startswith("ep:"):
        return None
    try:
        idx = int(item_guid.rsplit(":", 1)[-1])
        return idx if idx >= 0 else None
    except (ValueError, IndexError):
        return None


def build_snapshot(brief: dict, item_guid: str = "",
                   ep: dict | None = None, line: str = "") -> dict | None:
    """从 store 里的完整 brief 构造精简、可重建播放的历史快照。

    - 元信息字段直接保留（海报/标题/年份/locator 等，体积小）。
    - 剧集只保留「当前集」在各线路的播放条目（最多 N 条，为实播线路保留名额），不存整剧几百集，
      控制单条快照体积；电影保留其（通常单条）线路条目。
    - 集序号优先取 ep 元数据（真实 ep guid 是 hash 无法反解），其次解析明文 guid。
    - 超过软上限则丢弃 lines，只留元信息（续播时仍可重新搜索补线）。
    brief 为空/非 dict 返回 None。
    """
    if not isinstance(brief, dict) or not brief.get("guid"):
        return None
    snap: dict = {k: brief[k] for k in _SNAPSHOT_KEYS if k in brief}
    lines = brief.get("lines") or {}
    # 集序号：优先 ep 元数据；其次明文 guid；电影为 None
    ep_idx = None
    if isinstance(ep, dict) and ep.get("index") is not None:
        try:
            ep_idx = int(ep["index"])
        except (TypeError, ValueError):
            ep_idx = None
    if ep_idx is None:
        ep_idx = _ep_index_from_guid(item_guid)
    if ep_idx is not None:
        snap["_ep_index"] = ep_idx
        if isinstance(ep, dict):
            snap["_ep_guid"] = ep.get("ep_guid", item_guid)
    slim_lines: dict = {}
    original = None
    if isinstance(lines, dict):
        idx = 0 if ep_idx is None else ep_idx

        def entry(eps):
            if (isinstance(eps, list) and 0 <= idx < len(eps)
                    and isinstance(eps[idx], dict) and eps[idx]):
                return [dict(eps[idx])]
            return None

        for name, eps in islice(lines.items(), _SNAPSHOT_EP_LINES):
            if kept := entry(eps):
                slim_lines[name] = kept
        # Keep the displayed order. A late manual pick replaces only the last
        # backup, and only when this exact episode exists on that source.
        if isinstance(line, str) and line and line not in slim_lines:
            if played := entry(lines.get(line)):
                original = slim_lines.copy()
                if len(slim_lines) >= _SNAPSHOT_EP_LINES:
                    slim_lines.popitem()
                slim_lines[line] = played
    snap["lines"] = slim_lines
    # 记录用户当时实际播放的线路（含二级目录墙手切的固定线）。续播/选集时
    # 若该线仍存在就沿用它，避免被 best_line 重新选优跳到别的源。
    if line:
        snap["_line"] = str(line)

    def fits():
        return len(json.dumps(snap, ensure_ascii=False).encode("utf-8")) <= _SNAPSHOT_MAX_BYTES

    try:
        if not fits():
            # A large, newly included URL must not erase usable fallback lines.
            if original is not None:
                snap["lines"] = original
                if fits():
                    return snap
            snap["lines"] = {}
            snap["_slim"] = True
    except (TypeError, ValueError):
        return None
    return snap


class History:
    def __init__(self):
        # {user_guid: {item_guid: rec}}；"" 是全局分区（未识别身份 / 旧数据）
        self._users: dict[str, dict[str, dict]] = {}
        # 已从旧全局分区继承过历史的账号（持久化，避免每次重启重复继承）
        self._adopted: set[str] = set()
        self._last_flush = 0.0
        self._dirty = False
        # 每个账号的变更代数：/play/list 在线卡片缓存据此判断是否需要重建。
        # 按账号计数，别的账号写历史不会让当前账号的缓存平白失效。
        self._revisions: dict[str, int] = {}
        self._load()

    def _load(self):
        try:
            j = json.loads(_STATE.read_text())
        except Exception:
            j = {}
        if "users" in j and isinstance(j.get("users"), dict):
            self._users = {u: dict(v) for u, v in j["users"].items()
                           if isinstance(v, dict) and not u.startswith("__adopted_")}
            # 已继承标记单独恢复（持久化在顶层 adopted 列表）
            self._adopted = set(j.get("adopted", []) or [])
        else:
            # 旧版扁平结构 {"records": {...}} → 归入全局分区
            recs = j.get("records", {})
            self._users = {"": dict(recs) if isinstance(recs, dict) else {}}
            self._adopted = set()

    def _bucket(self, user: str | None = None) -> dict[str, dict]:
        u = current_user() if user is None else str(user or "")
        return self._users.setdefault(u, {})

    def revision(self, user: str | None = None) -> int:
        """某账号（或全部账号合计）的历史变更代数（线程安全；只读）。"""
        with _LOCK:
            if user is None:
                return sum(self._revisions.values())
            return self._revisions.get(str(user or ""), 0)

    def _bump_revision_locked(self, user: str) -> None:
        self._revisions[user] = self._revisions.get(user, 0) + 1

    def user_guids(self) -> list[str]:
        """有历史记录的账号列表（不含未识别身份的空分区）。"""
        with _LOCK:
            return [u for u, recs in self._users.items() if u and recs]

    def _flush_locked(self, force: bool = False):
        now = time.time()
        if not self._dirty:
            return
        if not force and now - self._last_flush < _FLUSH_INTERVAL:
            return
        try:
            _STATE.parent.mkdir(parents=True, exist_ok=True)
            users: dict[str, dict] = {}
            for u, recs in self._users.items():
                if not recs:
                    continue
                if len(recs) > _MAX:
                    keep = sorted(recs.values(),
                                  key=lambda r: r.get("updated_at", 0),
                                  reverse=True)[:_MAX]
                    recs = {r["item_guid"]: r for r in keep}
                    self._users[u] = recs
                users[u] = recs
            tmp = _STATE.with_suffix(".tmp")
            tmp.write_text(json.dumps(
                {"users": users, "adopted": sorted(self._adopted)},
                ensure_ascii=False))
            tmp.replace(_STATE)
            self._dirty = False
            self._last_flush = now
        except Exception:
            pass

    def flush(self):
        with _LOCK:
            self._flush_locked(force=True)

    def _adopt_global_if_needed(self, u: str, bucket: dict):
        """升级迁移：旧版历史是全家共享的全局记录。v0.2.48 起按账号隔离，
        只让管理员在其首次访问时把旧全局记录继承一次（管理员是原来的主要使用者），
        子账号从空白开始、不再互相串进度。"""
        if u and not bucket and _current_admin.get() and u not in self._adopted:
            g = self._users.get("", {})
            if g:
                bucket.update(json.loads(json.dumps(g)))
                self._adopted.add(u)
                self._dirty = True
                self._bump_revision_locked(u)

    def record(self, body: dict, user: str | None = None,
               snapshot: dict | None = None, line: str = "") -> bool:
        """处理一次 play/record 上报，返回是否为我们的在线条目。

        snapshot 为可选的精简 brief 快照（build_snapshot 产物），用于在 store
        缓存淘汰后仍能重建播放；仅在提供了有效快照时覆盖，避免旧快照被空值清掉。
        """
        ig = body.get("item_guid", "")
        if not ig:
            return False
        with _LOCK:
            u = current_user() if user is None else str(user or "")
            bucket = self._bucket(u)
            self._adopt_global_if_needed(u, bucket)
            prev = bucket.get(ig, {})
            ts = int(float(body.get("ts", 0) or 0))
            duration = int(float(body.get("duration", 0) or 0))
            _prev_ts = int(prev.get("ts", 0) or 0)
            # 有效新值覆盖：允许用户拖动回看（旧的 max() 会把进度永久钉在最大值，
            # 重看时播放器被 EXT-X-START 注入到片尾/越界点）。只挡三类无效上报：
            # 0~2 秒的起播初始化、超过已知时长的脏值。显式 reset 不受限。
            _new_ts = ts
            if _new_ts <= 0:
                _new_ts = _prev_ts
            elif duration > 0 and _new_ts > duration + 5:
                _new_ts = duration if _prev_ts <= duration else _prev_ts
            elif _new_ts <= 2 and _prev_ts > 30:
                _new_ts = _prev_ts
            rec = {
                "item_guid": ig,
                "media_guid": body.get("media_guid", prev.get("media_guid", "")),
                "video_guid": body.get("video_guid", prev.get("video_guid", "")),
                "audio_guid": body.get("audio_guid", prev.get("audio_guid", "")),
                "subtitle_guid": body.get("subtitle_guid",
                                          prev.get("subtitle_guid", "")),
                "resolution": body.get("resolution", prev.get("resolution", "")),
                "ts": _new_ts,
                "duration": duration or int(prev.get("duration", 0)),
                "updated_at": time.time(),
            }
            # 记住实际播放线路：显式入参 > 快照携带 > 上次记录（避免被空值清掉）。
            _ln = str(line or "").strip()
            if not _ln and isinstance(snapshot, dict):
                _ln = str(snapshot.get("_line") or "").strip()
            if not _ln:
                _ln = str(prev.get("line") or "").strip()
            if _ln:
                rec["line"] = _ln
            if prev.get("snapshot"):
                rec["snapshot"] = prev["snapshot"]
            if isinstance(snapshot, dict) and snapshot.get("guid"):
                rec["snapshot"] = snapshot
            # 显式重置（重新播放/从头播放）：无条件采用客户端上报值
            if body.get("reset") and ts >= 0:
                rec["ts"] = ts
            bucket[ig] = rec
            self._dirty = True
            self._bump_revision_locked(u)
            self._flush_locked()
        return True

    def get_snapshot(self, item_guid: str,
                     user: str | None = None) -> dict | None:
        """取某条历史的精简 brief 快照（不存在/无快照返回 None）。"""
        with _LOCK:
            u = current_user() if user is None else str(user or "")
            rec = self._users.get(u, {}).get(item_guid) or {}
            snap = rec.get("snapshot")
            return dict(snap) if isinstance(snap, dict) else None

    def line_of(self, online_guid: str, item_guid: str = "",
                user: str | None = None) -> str:
        """取用户在这部片上最近实际播放的线路名（无记录返回 ""）。

        优先级：指定集记录 → 该剧名下最近交互的集级记录（快照 guid 匹配）
        → 影片级记录。线上历史不含 line 的旧数据自然返回空，由调用方回落。
        """
        if not online_guid and not item_guid:
            return ""
        with _LOCK:
            u = current_user() if user is None else str(user or "")
            bucket = self._users.get(u, {})
            if item_guid:
                ln = str((bucket.get(item_guid) or {}).get("line") or "").strip()
                if ln:
                    return ln
            best_rec, best_ts = None, -1.0
            for rec in bucket.values():
                snap = rec.get("snapshot")
                snap_guid = snap.get("guid") if isinstance(snap, dict) else ""
                if snap_guid != online_guid and rec.get("item_guid") != online_guid:
                    continue
                ln = str(rec.get("line") or "").strip()
                if not ln:
                    continue
                ts = float(rec.get("updated_at", 0) or 0)
                if ts > best_ts:
                    best_rec, best_ts = ln, ts
            return best_rec or ""

    def latest_episode_record(self, online_guid: str,
                              user: str | None = None) -> dict | None:
        """给定影片级 online_guid，找该剧名下【最近交互的集级历史记录】。

        播放器点历史卡常以影片 guid 请求 play/info，而进度记在各集 guid 下。
        集记录的快照 snapshot.guid 等于 online_guid 且带 _ep_index；按 updated_at
        取最新一条，返回该集记录（含 ts/快照），无则 None。
        """
        if not online_guid:
            return None
        with _LOCK:
            u = current_user() if user is None else str(user or "")
            bucket = self._users.get(u, {})
            best = None
            for rec in bucket.values():
                snap = rec.get("snapshot")
                if not isinstance(snap, dict):
                    continue
                if snap.get("guid") != online_guid:
                    continue
                if snap.get("_ep_index") is None:
                    continue  # 只要集级记录，跳过影片级
                if best is None or rec.get("updated_at", 0) > best.get("updated_at", 0):
                    best = rec
            return dict(best) if best else None

    def set_position(self, item_guid: str, ts: int, duration: int = 0,
                     user: str | None = None):
        with _LOCK:
            u = current_user() if user is None else str(user or "")
            bucket = self._bucket(u)
            prev = bucket.get(item_guid, {})
            prev.update({"item_guid": item_guid, "ts": int(ts),
                         "updated_at": time.time()})
            if duration:
                prev["duration"] = int(duration)
            bucket[item_guid] = prev
            self._dirty = True
            self._bump_revision_locked(u)
            self._flush_locked(force=True)

    def get(self, item_guid: str, user: str | None = None) -> dict | None:
        with _LOCK:
            u = current_user() if user is None else str(user or "")
            bucket = self._users.get(u, {})
            if u:
                self._adopt_global_if_needed(u, self._bucket(u))
                bucket = self._users.get(u, {})
            return dict(bucket.get(item_guid) or {}) or None

    def all(self, user: str | None = None) -> list[dict]:
        with _LOCK:
            u = current_user() if user is None else str(user or "")
            if u:
                bucket = self._bucket(u)
                self._adopt_global_if_needed(u, bucket)
            else:
                bucket = self._users.get("", {})
            self._flush_locked(force=True)
            return [dict(r) for r in bucket.values()]

    def resume_episode(self, ep_guids: list[str],
                       user: str | None = None, *,
                       latest_interaction: bool = False) -> tuple[str | None, int]:
        """给定一部剧按顺序的全部集 guid，决定"该播哪一集"。

        - 从没看过 → 第一集（ts=0）
        - 有未看完的集（进度<95%）→ 默认按【集序】续播靠后的未看完集（CMS 原语义）；
          latest_interaction=True 时改为按【最近一次交互】选（T4 回看语义）。
        - 看过的都看完了 → 下一集（ts=0）；全看完 → 最后一集
        返回 (ep_guid 或 None 表示无记录, ts)。
        """
        with _LOCK:
            u = current_user() if user is None else str(user or "")
            if u:
                bucket = self._bucket(u)
                self._adopt_global_if_needed(u, bucket)
            else:
                bucket = self._users.get("", {})
            # 有序地只保留有记录的集
            watched = [(i, bucket[g]) for i, g in enumerate(ep_guids)
                       if g in bucket]
            if not watched:
                return (ep_guids[0] if ep_guids else None), 0
            # 回看较早一集时，也要恢复到最近一次交互的进度
            unfinished = [(i, r) for i, r in watched
                          if not self._finished(r)]
            if unfinished:
                # CMS 默认按集序续播；仅 T4 回看(latest_interaction)按最近交互时间。
                i, r = max(unfinished, key=lambda x: (
                    x[1].get("updated_at", 0) if latest_interaction else x[0]))
                return ep_guids[i], int(r.get("ts", 0) or 0)
            # 都看完了 → 下一集
            last_i = max(i for i, _ in watched)
            nxt = min(last_i + 1, len(ep_guids) - 1)
            return ep_guids[nxt], 0

    def has(self, item_guid: str, user: str | None = None) -> bool:
        """该 guid 是否存在于当前账号的本地历史（不依赖 store 易失缓存）。

        升级/重启后 store 的标题与剧集索引是空的，旧记录只能由 history.json
        本身证明归属；删除判断必须走这里，否则会把旧记录误当成官方条目转发
        上游，得到 403「没有访问权限」。
        """
        if not item_guid:
            return False
        with _LOCK:
            u = current_user() if user is None else str(user or "")
            if u:
                bucket = self._bucket(u)
                self._adopt_global_if_needed(u, bucket)
                bucket = self._users.get(u, {})
            else:
                bucket = self._users.get("", {})
            return item_guid in bucket

    @staticmethod
    def _finished(r: dict) -> bool:
        ts = int(r.get("ts", 0) or 0)
        dur = int(r.get("duration", 0) or 0)
        return bool(dur) and ts >= dur * 0.95

    def has_show(self, online_guid: str, user: str | None = None) -> bool:
        """该影片/剧集 guid 名下是否有历史记录（按快照 guid 匹配）。

        客户端「播放记录」按剧折叠，删除时可能提交剧集 guid 而非具体集的
        hash guid；升级后 store 已无索引，只能靠快照里的 guid 认领。
        """
        if not online_guid:
            return False
        with _LOCK:
            u = current_user() if user is None else str(user or "")
            if u:
                bucket = self._bucket(u)
                self._adopt_global_if_needed(u, bucket)
                bucket = self._users.get(u, {})
            else:
                bucket = self._users.get("", {})
            for g, rec in bucket.items():
                if g == online_guid:
                    return True
                snap = rec.get("snapshot")
                if isinstance(snap, dict) and snap.get("guid") == online_guid:
                    return True
            return False

    def delete(self, item_guids, user: str | None = None,
               shows=None) -> int:
        """删除历史记录。

        shows 为可选的剧集/影片 guid 集合：同一部剧可能有多集各自一条记录，
        而客户端「播放记录」按剧折叠成一张卡，只删卡片那一条会让其他集的记录
        立刻把卡片顶回来（看起来删不掉）。因此按剧删除时把该剧名下所有记录
        一并清掉。
        """
        ids = item_guids if isinstance(item_guids, (list, tuple)) else [item_guids]
        show_set = {str(s) for s in (shows or ()) if s}
        n = 0
        with _LOCK:
            u = current_user() if user is None else str(user or "")
            bucket = self._bucket(u)
            for g in ids:
                if g in bucket:
                    del bucket[g]
                    n += 1
            if show_set:
                for g, rec in list(bucket.items()):
                    snap = rec.get("snapshot")
                    sg = snap.get("guid") if isinstance(snap, dict) else ""
                    if (sg and sg in show_set) or g in show_set:
                        del bucket[g]
                        n += 1
            if n:
                self._dirty = True
                self._bump_revision_locked(u)
                self._flush_locked(force=True)
        return n


history = History()
