"""Normalize community CMS feed formats without changing standard rows."""

import html
import json
import re
from typing import Any

_ID = ("vod_id", "vodid", "id", "video_id", "vid", "aid", "ID", "movie_id")
_NAME = ("vod_name", "vodname", "name", "title", "video_name", "vod_title",
         "fileName", "film_name", "movie_name")
_PIC = ("vod_pic", "vodpic", "pic", "cover", "img", "image", "vod_pic_thumb",
        "thumbnail", "thumb", "poster", "pic_url", "cover_url")
_PLAY_URL = ("vod_play_url", "play_url", "playurl", "m3u8_url", "m3u8", "video_url",
             "url", "playUrl", "play_urls", "down_url", "play_addr", "playurls")
_PLAY_FROM = ("vod_play_from", "play_from", "playfrom", "from", "flag", "source",
              "play_source", "line", "play_froms")
_REMARK = ("vod_remarks", "remarks", "remark", "note", "sub_title", "subtitle",
           "status", "state", "msg_note")
_YEAR = ("vod_year", "year", "pubdate", "release_year", "publish_year")
_AREA = ("vod_area", "area", "region", "country", "lang")
_TYPE_NAME = ("type_name", "type", "typeName", "category", "cate_name", "class_name",
              "class", "cat_name")
_TYPE_ID = ("type_id", "typeid", "tid", "class_id", "category_id", "cid", "cat_id")
_CONTENT = ("vod_content", "content", "des", "description", "desc", "intro",
            "blurb", "summary", "vod_blurb", "plot")
_ACTOR = ("vod_actor", "actor", "actors", "stars", "cast", "vod_actors")
_DIRECTOR = ("vod_director", "director", "directors", "vod_directors")
_SCORE = ("vod_score", "score", "rating", "douban_score", "vote")
_TIME = ("vod_time", "time", "updated_at", "update_time", "pubdate", "last",
         "vod_time_add", "create_time")

_LIST_KEYS = ("list", "data", "videos", "items", "records", "rows", "result",
              "docs", "content", "vod_list", "videolist", "results", "info")
_CODE_OK = (1, "1", 200, "200", 0, "0", "ok", "success", True)


def pick(d: dict, names: tuple) -> Any:
    """按别名顺序取第一个非空值。"""
    if not isinstance(d, dict):
        return None
    for n in names:
        if n in d:
            v = d.get(n)
            if v not in (None, "", [], {}):
                return v
    return None


def _s(v) -> str:
    if v is None:
        return ""
    if isinstance(v, (list, tuple)):
        return "#".join(_s(x) for x in v if x not in (None, ""))
    if isinstance(v, dict):
        for k in ("url", "src", "path", "value"):
            if v.get(k):
                return _s(v.get(k))
        return ""
    return str(v).strip()


def _join_play(v) -> str:
    """播放地址可能是字符串、数组、或 {集数: url} 字典。"""
    if isinstance(v, dict):
        return "#".join(f"{k}${_s(x)}" for k, x in v.items() if _s(x))
    if isinstance(v, (list, tuple)):
        parts = []
        for i, x in enumerate(v, 1):
            t = _s(x)
            if not t:
                continue
            parts.append(t if "$" in t else f"第{i}集${t}")
        return "#".join(parts)
    return _s(v)


def as_list(payload) -> list:
    """在任意层级里找到"元素是 dict 的列表"。"""
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if not isinstance(payload, dict):
        return []
    # 优先常见键，再广度优先递归
    for k in _LIST_KEYS:
        v = payload.get(k)
        if isinstance(v, list) and v and isinstance(v[0], dict):
            return [x for x in v if isinstance(x, dict)]
    queue = [payload]
    seen = 0
    while queue and seen < 40:
        cur = queue.pop(0)
        seen += 1
        if isinstance(cur, dict):
            for v in cur.values():
                if isinstance(v, list) and v and isinstance(v[0], dict):
                    return [x for x in v if isinstance(x, dict)]
                if isinstance(v, dict):
                    queue.append(v)
    return []


def _unwrap(rec: dict) -> dict:
    """{vod:{...}} / {video:{...}} 这类包一层的记录展开。"""
    if not isinstance(rec, dict):
        return {}
    for k in ("vod", "video", "movie", "item", "data", "info"):
        v = rec.get(k)
        if isinstance(v, dict) and (pick(v, _NAME) or pick(v, _PLAY_URL)):
            merged = dict(rec)
            merged.update(v)
            return merged
    return rec


def norm_record(rec: dict) -> dict:
    """把单条记录归一成苹果CMS vod_* 字段。已合规的记录会被原样保留。"""
    if not isinstance(rec, dict):
        return {}
    r = _unwrap(rec)
    out = dict(r)  # 保留原始字段，避免丢信息（如 vod_pic_slide 等）
    mapping = (
        ("vod_id", _ID), ("vod_name", _NAME), ("vod_pic", _PIC),
        ("vod_play_from", _PLAY_FROM), ("vod_remarks", _REMARK),
        ("vod_year", _YEAR), ("vod_area", _AREA), ("type_name", _TYPE_NAME),
        ("type_id", _TYPE_ID), ("vod_content", _CONTENT), ("vod_actor", _ACTOR),
        ("vod_director", _DIRECTOR), ("vod_score", _SCORE), ("vod_time", _TIME),
    )
    for key, names in mapping:
        if out.get(key) in (None, "", [], {}):
            v = pick(r, names)
            if v not in (None, "", [], {}):
                out[key] = v
    play = pick(r, _PLAY_URL)
    if play:
        out["vod_play_url"] = _join_play(play)
        if re.match(r"^https?://", out["vod_play_url"], re.I) and "$" not in out["vod_play_url"]:
            out["vod_play_url"] = "第1集$" + out["vod_play_url"]
    if out.get("vod_play_from") in (None, ""):
        out["vod_play_from"] = "line1"
    # 类型/年份/评分统一成字符串，和苹果CMS行为一致
    for k in ("vod_id", "type_id", "vod_year", "vod_score", "type_name",
              "vod_remarks", "vod_time", "vod_area"):
        if out.get(k) not in (None, "") and not isinstance(out.get(k), str):
            out[k] = str(out[k])
    return out


def _int(v) -> int:
    try:
        return int(str(v).strip())
    except Exception:
        return 0


_TVBOX_MARKER_KEYS = ("spider", "wallpaper", "parses", "rules", "doh", "ads",
                     "ijk", "flags", "hosts", "proxy")


def looks_like_tvbox_config(payload) -> bool:
    """识别 TVBox / FongMi 订阅配置，避免把 sites/lives 当成影片列表。

    订阅配置顶层通常是 ``sites``（站点，含 key/name/type/api）或 ``lives``
    （直播源），并伴随 spider/parses/rules 等配置键；它没有苹果 CMS 的
    list/class 结构。宽松的 norm_payload 会从任意层级找 dict 列表，如果不先
    排除，就会把整份订阅的站点数当成“影片条数”返回（issue #185）。
    """
    if not isinstance(payload, dict):
        return False
    # 顶层已经是标准/常见 CMS 结构时优先按 CMS 处理，避免误伤碰巧含 sites 的源。
    if any(isinstance(payload.get(k), list) for k in _LIST_KEYS) \
            or isinstance(payload.get("class"), list):
        return False
    sites = payload.get("sites")
    lives = payload.get("lives")
    site_rows = [x for x in sites if isinstance(x, dict)] if isinstance(sites, list) else []
    live_rows = [x for x in lives if isinstance(x, dict)] if isinstance(lives, list) else []
    # 订阅站点行的稳定特征：api + key/type；普通 CMS 影片项不会有这两者组合。
    if any("api" in x and ("key" in x or "type" in x) for x in site_rows):
        return True
    marker = any(k in payload for k in _TVBOX_MARKER_KEYS)
    if live_rows and any("url" in x for x in live_rows) and marker:
        return True
    return False


def norm_payload(payload) -> dict | None:
    """任意采集响应 → {code:1, page, pagecount, total, list:[vod_*]}。

    无法识别出列表时返回 None，保证调用方可以明确区分"不支持"与"空结果"。
    """
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except Exception:
            return None
    if not isinstance(payload, dict):
        if isinstance(payload, list):
            return {"code": 1, "page": 1, "pagecount": 1, "total": len(payload),
                    "list": [norm_record(x) for x in payload if isinstance(x, dict)]}
        return None

    if looks_like_tvbox_config(payload):
        return None

    code = payload.get("code", payload.get("retcode", payload.get("errno", 1)))
    ok = code in _CODE_OK or str(code).lower() in ("ok", "success")
    lst = as_list(payload)
    if not ok:
        return None
    if not lst:
        # 合法但空结果：确认结构像采集接口才认
        has_shape = any(k in payload for k in _LIST_KEYS) or "class" in payload
        if not has_shape:
            return None

    page = _int(pick(payload, ("page", "current_page", "curr_page", "pageNum", "pageno")))
    pc = _int(pick(payload, ("pagecount", "page_count", "totalpage", "total_page",
                             "pages", "totalPages", "pagenum")))
    total = _int(pick(payload, ("total", "recordcount", "record_count", "count",
                                "total_count", "totalCount")))
    if not pc:
        size = _int(pick(payload, ("limit", "pagesize", "page_size", "size")))
        if total and size:
            pc = max(1, (total + size - 1) // size)
        elif lst:
            pc = 1
    return {"code": 1, "page": page or 1, "pagecount": pc or 1,
            "total": total, "list": [norm_record(x) for x in lst]}


# ---------------------------------------------------------------- 分类表

_CLASS_NAME = ("type_name", "name", "title", "class_name", "cate_name", "cat_name")
_CLASS_ID = ("type_id", "id", "tid", "class_id", "category_id", "cid", "cat_id")
_CLASS_PID = ("type_pid", "pid", "parent_id", "parentid", "parent", "p_id")


def find_classes(payload, *, _depth: int = 0) -> list[dict]:
    """从响应里提取分类表，兼容 class/classes/categories/data 多种包装。"""
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except Exception:
            return []
    if not isinstance(payload, dict) or _depth >= 8:
        return []
    cands = []
    for k in ("class", "classes", "categories", "category", "types", "type_list",
              "cate_list", "class_list"):
        v = payload.get(k)
        if isinstance(v, list):
            cands = v
            break
        if isinstance(v, dict):
            cands = [{"type_id": kk, "type_name": vv} if not isinstance(vv, dict)
                     else dict(vv, type_id=vv.get("type_id", kk))
                     for kk, vv in v.items()]
            break
    if not cands:
        for v in payload.values():
            if isinstance(v, dict):
                got = find_classes(v, _depth=_depth + 1)
                if got:
                    return got
        return []
    out, seen = [], set()
    for c in cands:
        if not isinstance(c, dict):
            continue
        name = _s(pick(c, _CLASS_NAME))
        cid = _s(pick(c, _CLASS_ID))
        if not name or not cid or cid in seen:
            continue
        seen.add(cid)
        out.append({"type_id": cid, "type_name": name,
                    "type_pid": _s(pick(c, _CLASS_PID)) or "0"})
    return out


# ---------------------------------------------------------------- 编码

def decode_body(resp) -> str:
    """按 header charset → utf-8 → gb18030 顺序解码，规避 GBK 站乱码。

    苹果CMS 的 XML/JSON 偶尔不带 charset，httpx 默认按 utf-8 解，遇到 GBK 会
    出现大量替换字符，导致 json.loads 失败、分类表整片丢失。
    """
    raw = getattr(resp, "content", b"") or b""
    if not raw:
        return getattr(resp, "text", "") or ""
    encs = []
    enc = (getattr(resp, "encoding", None) or "").lower()
    if enc:
        encs.append(enc)
    encs.extend(["utf-8", "gb18030"])
    for e in encs:
        try:
            txt = raw.decode(e, errors="strict")
        except Exception:
            continue
        # 头部常常先声明 charset，按声明解出来的文本一般无替换符
        return txt
    return raw.decode("utf-8", errors="replace")


_ITEM_TAG = re.compile(r"<item[\s>]", re.I)


def parse_rss_items(text: str) -> list[dict]:
    """解析 RSS 2.0（<channel><item>）为 vod_* 记录，用于非苹果CMS XML 源。"""
    if not text or not _ITEM_TAG.search(text) or "<!doctype" in text.lower():
        return []
    try:
        import xml.etree.ElementTree as ET
        s = text.strip().lstrip("\ufeff")
        # HTML 命名实体（&nbsp; 等）不是合法 XML 实体，先还原；再把裸 & 转义
        s = html.unescape(s)
        if "<!doctype" in s.lower():
            return []
        s = re.sub(r"&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)", "&amp;", s)
        root = ET.fromstring(s)
    except Exception:
        return []
    out = []
    for item in root.iter("item"):
        def g(tag):
            el = item.find(tag)
            return (el.text or "").strip() if el is not None and el.text else ""
        title = g("title")
        if not title:
            continue
        link = g("link")
        guid = g("guid") or link
        enc = item.find("enclosure")
        media = (enc.get("url") if enc is not None else "") or g("link")
        desc = g("description")
        out.append({
            "vod_id": guid or title, "vod_name": title, "vod_pic": "",
            "vod_play_from": "line1", "vod_play_url": f"第1集${media}" if media else "",
            "vod_remarks": "", "vod_content": desc, "vod_time": g("pubDate"),
            "type_name": g("category"),
        })
    return out


def is_rss(text: str) -> bool:
    return bool(text) and bool(_ITEM_TAG.search(text))


# ---------------------------------------------------------------- 集成入口

def normalize_text(text: str) -> dict | None:
    """把原始响应文本归一成苹果CMS payload（JSON / RSS 2.0 / 空壳）。"""
    if not text:
        return None
    s = text.strip().lstrip("\ufeff")
    if s.startswith("<"):
        items = parse_rss_items(s)
        if items:
            return {"code": 1, "page": 1, "pagecount": 1, "total": len(items),
                    "list": items}
        return None
    try:
        payload = json.loads(s)
    except Exception:
        # 少数站返回 JSONP：callback({...})
        m = re.match(r"^[\w$.\[\]]+\((.*)\)\s*;?$", s, re.S)
        if not m:
            return None
        try:
            payload = json.loads(m.group(1))
        except Exception:
            return None
    return norm_payload(payload)
