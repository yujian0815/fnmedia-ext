#!/usr/bin/env python3
"""在线条目的本地收藏 / 已看标记。state/marks.json。

官方后端不认识虚拟在线 guid：PUT /item/favorite 返回 -6、POST /item/watched
返回 -1。我们在本地接管这两类标记（卸载即清、零数据库污染），并在
item/list、item/{guid}、favorite/list 中回填，使收藏夹和「已看」筛选可用。

按飞牛账号隔离（issue #121）：同一台 NAS 上多个账号的收藏/已看互不可见。
- 分区键复用 history 的请求级账号上下文（app 中间件已为 /item/*、/play/*、
  /favorite/* 设置），无账号识别时落到全局分区 ""，行为与旧版一致；
- 旧 state 里没有 owner 字段的记录视为全局记录，所有账号仍可见（不丢历史
  收藏）；新写入一定带 owner，删除只删当前账号那一条。
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

_STATE = Path(__file__).resolve().parent.parent / "state" / "marks.json"
_LOCK = threading.RLock()
_MAX = 5000
_SEP = "\x00"  # 复合键分隔符：owner + SEP + guid；纯 guid 键 = 旧版全局记录


def _current_owner() -> str:
    """当前请求的飞牛账号 guid；识别不出时返回 ""（全局分区）。"""
    try:
        import history
        return history.current_user() or ""
    except Exception:
        return ""


def _split(key: str) -> tuple[str, str]:
    if _SEP in key:
        owner, guid = key.split(_SEP, 1)
        return owner, guid
    return "", key


class Marks:
    def __init__(self):
        self._fav: dict[str, dict] = {}
        self._watched: dict[str, dict] = {}
        self._load()

    def _load(self):
        try:
            j = json.loads(_STATE.read_text())
            self._fav = dict(j.get("favorites", {}) or {})
            self._watched = dict(j.get("watched", {}) or {})
        except Exception:
            self._fav, self._watched = {}, {}

    def _persist_locked(self):
        try:
            _STATE.parent.mkdir(parents=True, exist_ok=True)
            fav = self._fav
            wat = self._watched
            if len(fav) > _MAX:
                keep = sorted(fav.items(), key=lambda kv: kv[1].get("ts", 0),
                              reverse=True)[:_MAX]
                fav = dict(keep)
                self._fav = fav
            if len(wat) > _MAX:
                keep = sorted(wat.items(), key=lambda kv: kv[1].get("ts", 0),
                              reverse=True)[:_MAX]
                wat = dict(keep)
                self._watched = wat
            tmp = _STATE.with_suffix(".tmp")
            tmp.write_text(json.dumps(
                {"favorites": fav, "watched": wat}, ensure_ascii=False))
            tmp.replace(_STATE)
        except Exception:
            pass

    # ---- 分区读取 ----
    @staticmethod
    def _visible(rec: dict, owner: str) -> bool:
        """记录对当前账号可见：本账号写入，或旧版无 owner 的全局记录。"""
        o = rec.get("owner")
        return (not o) or o == owner

    def _pick(self, store_map: dict, guid: str, owner: str) -> dict | None:
        """优先当前账号的那条，其次旧版全局那条（不改动旧记录）。"""
        rec = store_map.get(f"{owner}{_SEP}{guid}" if owner else guid)
        if rec:
            return rec
        rec = store_map.get(guid)
        if rec and self._visible(rec, owner):
            return rec
        return None

    # ---- 收藏 ----
    def add_favorite(self, guid: str, extra: dict | None = None) -> bool:
        if not guid:
            return False
        owner = _current_owner()
        key = f"{owner}{_SEP}{guid}" if owner else guid
        with _LOCK:
            if self._pick(self._fav, guid, owner):
                return True
            rec = {"guid": guid, "ts": time.time()}
            if owner:
                rec["owner"] = owner
            if extra:
                for k in ("title", "type", "poster", "year", "remarks",
                          "ancestor_guid", "ancestor_name"):
                    if extra.get(k) not in (None, ""):
                        rec[k] = extra[k]
            self._fav[key] = rec
            self._persist_locked()
            return True

    def remove_favorite(self, guid: str) -> bool:
        if not guid:
            return False
        owner = _current_owner()
        with _LOCK:
            hit = self._pick(self._fav, guid, owner)
            if not hit:
                return False
            for k, rec in list(self._fav.items()):
                if rec is hit:
                    self._fav.pop(k, None)
                    break
            self._persist_locked()
            return True

    def is_favorite(self, guid: str) -> bool:
        if not guid:
            return False
        owner = _current_owner()
        with _LOCK:
            return self._pick(self._fav, guid, owner) is not None

    def favorite_guids(self) -> set[str]:
        owner = _current_owner()
        with _LOCK:
            return {r.get("guid") or _split(k)[1]
                    for k, r in self._fav.items() if self._visible(r, owner)}

    def favorite_records(self) -> list[dict]:
        owner = _current_owner()
        with _LOCK:
            recs = [dict(r) for k, r in self._fav.items()
                    if self._visible(r, owner)]
        return sorted(recs, key=lambda r: r.get("ts", 0), reverse=True)

    # ---- 已看 ----
    def set_watched(self, guid: str, extra: dict | None = None) -> bool:
        if not guid:
            return False
        owner = _current_owner()
        key = f"{owner}{_SEP}{guid}" if owner else guid
        with _LOCK:
            rec = self._pick(self._watched, guid, owner)
            if rec is None:
                rec = {"guid": guid}
                if owner:
                    rec["owner"] = owner
                self._watched[key] = rec
            # 旧版全局记录被当前账号更新时保持原有键与身份：不把别人的收藏
            # 偷偷转成自己，只刷新元信息与时间戳。
            rec["ts"] = time.time()
            if extra:
                for k in ("title", "type", "poster", "year", "remarks",
                          "ancestor_guid", "ancestor_name"):
                    if extra.get(k) not in (None, ""):
                        rec[k] = extra[k]
            self._persist_locked()
            return True

    def remove_watched(self, guid: str) -> bool:
        if not guid:
            return False
        owner = _current_owner()
        with _LOCK:
            hit = self._pick(self._watched, guid, owner)
            if not hit:
                return False
            for k, rec in list(self._watched.items()):
                if rec is hit:
                    self._watched.pop(k, None)
                    break
            self._persist_locked()
            return True

    def is_watched(self, guid: str) -> bool:
        if not guid:
            return False
        owner = _current_owner()
        with _LOCK:
            return self._pick(self._watched, guid, owner) is not None

    def watched_ts(self, guid: str) -> int:
        owner = _current_owner()
        with _LOCK:
            r = self._pick(self._watched, guid, owner)
            return int(r.get("ts", 0)) if r else 0

    def watched_guids(self) -> set[str]:
        owner = _current_owner()
        with _LOCK:
            return {r.get("guid") or _split(k)[1]
                    for k, r in self._watched.items() if self._visible(r, owner)}

    def remember_meta(self, guid: str, meta: dict):
        """列表渲染时顺手补充元信息，供收藏夹在条目未被 store 记住时兜底。"""
        if not guid or not meta:
            return
        with _LOCK:
            changed = False
            for store_map in (self._fav, self._watched):
                rec = store_map.get(guid)
                if not rec:
                    continue
                for k in ("title", "type", "poster", "year", "remarks",
                          "ancestor_guid", "ancestor_name"):
                    v = meta.get(k)
                    if v not in (None, "") and not rec.get(k):
                        rec[k] = v
                        changed = True
            if changed:
                self._persist_locked()


marks = Marks()
