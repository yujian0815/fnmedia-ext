#!/usr/bin/env python3
"""把在线资源（OnlineTitle 或持久化 brief dict）伪造成飞牛影视 item 结构。"""
from __future__ import annotations

import base64 as _b64
import hashlib as _hashlib
import hmac as _hmac
import os as _os
import re as _re
import urllib.parse

import providers
import skip_marks as _skip_marks
import t4
from store import (make_guid, media_guid, video_guid,
                   season_guid, episode_guid, ep_media_guid, ep_video_guid,
                   title_season_number)


# 海报统一走 /v 前缀：飞牛前置网关只把 /v/* 转给本插件，裸 /online/* 会被
# 影视 Web 自己的 nginx 接管并返回 404（实测公网入口 404/4775B HTML），
# 卡片于是退化成「在线影视 fnmedia-ext」占位图。管理页早已改用同一前缀。
_IMG_BASE = "/v/api/v1/sys/img/online/"
_POSTER_SIGN_KEY = _os.urandom(32)


def _poster_token(payload) -> str:
    """base64 载荷 + HMAC 签名（<tok>.<sig>）；防止 /online/<tok>.jpg 被当作任意 URL 代理。"""
    if isinstance(payload, str):
        raw = payload
    else:
        import json as _json
        raw = _json.dumps(payload, ensure_ascii=False)
    tok = _b64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")
    sig = _hmac.new(_POSTER_SIGN_KEY, tok.encode("ascii"),
                    _hashlib.sha256).hexdigest()[:24]
    return f"{tok}.{sig}"


def _poster_path(payload) -> str:
    return f"{_IMG_BASE}{_poster_token(payload)}.jpg"


def poster_token_valid(tok_path: str) -> bool:
    p = str(tok_path or "").lstrip("/")
    if p.lower().endswith(".jpg"):
        p = p[:-4]
    if "." not in p:
        return False
    tok, sig = p.split(".", 1)
    if not tok or not sig:
        return False
    want = _hmac.new(_POSTER_SIGN_KEY, tok.encode("ascii", "ignore"),
                     _hashlib.sha256).hexdigest()[:24]
    return _hmac.compare_digest(sig.lower(), want)


def _poster(url: str) -> str:
    if not url:
        return ""
    if url.startswith("http"):
        return _poster_path(url)
    return url


def _poster_titled(url: str, title: str = "", year: str = "",
                   alt: str = "", crop: str = "") -> str:
    """普通海报 token，但把片名/年份一起编进去：图床拉不到时可回退成
    本地渲染的片名海报，而不是「在线影视」万用占位图（海报墙不再整片空卡）。

    没有源图 URL 但有片名时也生成仅含片名的 token：海报代理拿到空 URL
    会直接回本地渲染的片名 JPEG，详情页/线路卡/历史也不会退回紫色占位。"""
    url = str(url or "")
    title = str(title or "").strip()[:60]
    if url and not url.startswith("http"):
        return url
    if not url and not title:
        return ""
    if not title and not crop:
        return _poster(url)
    payload = {"u": url, "t": title, "y": str(year or "")[:4]}
    if alt and alt != url and str(alt).startswith("http"):
        payload["a"] = str(alt)  # 批4：高清图拉不到时回退源站封面
    if crop:
        # 横幅裁切写进 token：部分原生端（iOS）加载图片时会丢掉 URL 查询串，
        # 只靠 ?crop=16x9 会退化成原竖幅 poster。
        payload["c"] = str(crop)
    return _poster_path(payload)


def _hd_poster(path: str) -> str:
    if not path or not path.startswith(_IMG_BASE):
        return path
    return path + ("&hd=1" if "?" in path else "?hd=1")


def _backdrop(url: str, title: str = "", year: str = "") -> str:
    """播放历史/继续观看用的横幅图：复用海报 token（可带片名兜底）+ 裁切参数。

    在线资源只有竖幅封面，飞牛历史按横幅 backdrop 排版，直接用竖图会显示成
    竖幅。裁切同时写进 token（c=16x9）和查询串（?crop=16x9）：查询串供旧版
    海报代理/网页用，token 内标记保证 iOS 丢查询串时仍由代理中心裁成 16:9；
    竖幅 poster 仍走 _poster。
    """
    path = _poster_titled(url, title, year, crop="16x9")
    if not path or not path.startswith(_IMG_BASE):
        return path
    return f"{path}?crop=16x9"


def _poster_badged(url: str, pan_label: str = "",
                   health_grade: int | None = None,
                   speed_grade: int | None = None,
                   title: str = "", year: str = "") -> str:
    """带角标的海报：token 编码 JSON{u:图床, p:网盘名, h:健康等级, s:本片速度档}。

    无任何角标时退化为普通 _poster（保持与旧缓存/旧链接兼容）。"""
    if not url:
        return ""
    if not url.startswith("http"):
        return url
    if not pan_label and health_grade is None and speed_grade is None:
        return _poster_titled(url, title, year)
    import json as _json
    payload = {"u": url}
    if (title or "").strip():
        payload["t"] = str(title).strip()[:60]
    if str(year or "").strip():
        payload["y"] = str(year or "")[:4]
    if pan_label:
        payload["p"] = pan_label
    if health_grade is not None:
        payload["h"] = int(health_grade)
    if speed_grade is not None:
        payload["s"] = int(speed_grade)
    return _poster_path(payload)


# 单集作为 Movie 点开即播；多集作为 TV，配合 season/list、episode/list
# 伪造出原生选集 UI。苹果 CMS 的 type_name 用于修正“单集连载剧”等边界情况。
_TV_TYPE_WORDS = ("电视剧", "连续剧", "日剧", "韩剧", "美剧", "英剧", "泰剧",
                  "国剧", "日本剧", "韩国剧", "欧美剧", "海外剧", "港台剧", "港台",
                  "动漫", "番剧", "动画剧", "综艺")
# 动漫类 type_name 关键词：命中且仅单集时按电影处理（动画电影/剧场版/番外）。
_ANIME_TYPE_WORDS = ("动漫", "番剧", "动画")
# 源站常把“纪录片”写成“记录片”（第 7 步目录/类型均有），港台写法还有
# 紀錄片/記錄片；只要命中就按单部电影处理，绝不能因为某条线路有 2 集而误判 TV。
_DOC_TYPE_WORDS = ("纪录片", "记录片", "紀錄片", "記錄片")
_MOVIE_TYPE_WORDS = ("电影", "影片", "剧情片", "动作片", "喜剧片", "爱情片", "科幻片",
                     "恐怖片") + _DOC_TYPE_WORDS



_REMARKS_EP_RE = _re.compile(
    r"(?:全|共|更新至|更新到|更至|连载至)?\s*第?\s*(\d{1,4})\s*集")
_YEAR_RE = _re.compile(r"^\s*((?:19|20)\d{2})(?:[-/年].*)?$")


def remarks_ep_count(b: dict) -> int:
    """从 remarks 提取集数（全46集/更新至第12集）。无匹配返回 0。

    源站字段错位时 type_name/year/score 可能全空、lines 未拉取，
    remarks 往往是唯一能证明“这是多集剧”的证据。
    """
    remarks = str((b or {}).get("remarks") or "")
    counts = [int(m) for m in _REMARKS_EP_RE.findall(remarks)]
    return max(counts, default=0)


def clean_year(value) -> str:
    """年份清洗：只接受 19xx/20xx 开头，其余（会员/空/错位）置空。"""
    m = _YEAR_RE.match(str(value or ""))
    return m.group(1) if m else ""


def vote_average(value) -> float:
    """评分统一输出数值型；空/非法/非正数给 0.0，避免前端显示 NaN。"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return 0.0
    if v != v or v in (float("inf"), float("-inf")) or v <= 0:
        return 0.0
    return round(v, 1)


def media_type_name(primary: str, fallback: str = "") -> str:
    for value in (primary, fallback):
        if any(word in (value or "") for word in _MOVIE_TYPE_WORDS + _TV_TYPE_WORDS):
            return value
    return primary or fallback or ""


def is_tv(b: dict) -> bool:
    typ = (b.get("type_name") or "").strip()
    # 明确的电影类型（含动画电影、纪录片等）一律作为单部电影点开即播。
    # 苹果 CMS 一部电影在每条线路里也是 1 个“正片”条目，不能因此误判成 TV。
    if any(w in typ for w in _MOVIE_TYPE_WORDS):
        return False
    # remarks 明确多集（全46集/更新至12集）即判 TV：type_name 为空、
    # lines 未拉取时 ep_count=0 的兜底。全1集不触发，不误伤电影。
    if remarks_ep_count(b) > 1:
        return True
    # 动漫/综艺：多集才算连载剧集；单集番外/剧场版/动画电影按电影处理，
    # 否则单集动画电影会被当成 TV 的 Episode，播放历史里只能按竖幅展示。
    if "综艺" in typ and _ep_count(b) <= 1:
        return False
    if any(w in typ for w in _ANIME_TYPE_WORDS) and _ep_count(b) <= 1:
        return False
    if any(w in typ for w in _TV_TYPE_WORDS):
        if b.get("locator", {}).get("kind") == "t4" and not b.get("lines"):
            return True
        return _ep_count(b) > 0
    return _ep_count(b) > 1


def fnos_type(b: dict) -> str:
    return "TV" if is_tv(b) else "Movie"


# 在线热门细分类：movie / tv / anime / variety（按优先级判定）
_ANIME_WORDS = ("动漫", "番剧", "动画剧", "动画", "日本动漫", "日韩动漫",
                "国产动漫", "欧美动漫", "动漫片")
_VARIETY_WORDS = ("综艺", "真人秀")
_MOVIE_CAT_WORDS = ("电影", "影片", "剧情片", "动作片", "喜剧片", "爱情片",
                    "科幻片", "恐怖片", "动画电影") + _DOC_TYPE_WORDS


def hot_category(b: dict) -> str:
    """把在线条目归入 movie/tv/anime/variety 之一。"""
    typ = (b.get("type_name") or "").strip()
    if any(w in typ for w in _ANIME_WORDS):
        return "anime"
    if any(w in typ for w in _VARIETY_WORDS):
        return "variety"
    if any(w in typ for w in _MOVIE_CAT_WORDS):
        return "movie"
    # 其余（日剧/韩剧/海外剧/连续剧等，以及类型缺失）统一归入剧集库；
    # 不用“单集=电影”兜底，避免连载剧刚出第一集被错放进电影库。
    return "tv"


def brief_of(t: providers.OnlineTitle) -> dict:
    """OnlineTitle -> 可持久化的自包含 brief。"""
    return {
        "guid": make_guid(t),
        "online_id": t.online_id,
        "title": t.title,
        "type_name": t.type_name,
        "year": t.year,
        "poster": t.poster,
        "overview": t.overview,
        "remarks": t.remarks,
        "score": t.score,
        "actor": t.actor,
        "director": t.director,
        "area": t.area,
        "lines": {name: [e.__dict__ for e in eps] for name, eps in t.sources.items()},
        "locator": t.locator,
    }


def _f(b: dict, k, d=""):
    return b.get(k, d) or d


_TOTAL_EP_RE = _re.compile(r"(?:全|共)\s*(\d{1,4})\s*集")


def total_ep_count(b: dict) -> int:
    """remarks 明确总集数（全46集/共36集）；更新至 N 集不是总集数，返回 0。"""
    m = _TOTAL_EP_RE.search(str((b or {}).get("remarks") or ""))
    return int(m.group(1)) if m else 0


def _line_unique_ep_count(eps) -> int:
    """单线路去重集数：同集号/同集名重复条目只算一集（源站常把两季或
    预告+正片混排，裸 len 会把全46集报成 82 集）。无集号也无集名时
    退回条目数，不臆测。"""
    keys = set()
    for e in eps or []:
        if not isinstance(e, dict):
            continue
        num = e.get("episode_number") or e.get("number")
        title = str(e.get("ep_title") or e.get("title") or "").strip()
        if num:
            keys.add(("n", str(num)))
        elif title:
            keys.add(("t", title))
        else:
            return len(eps or [])
    return len(keys)


def display_ep_count(b: dict) -> int:
    """卡片/详情展示集数：单线去重最大值与 remarks 取一，互不矛盾。

    remarks 写明全 N 集时以 N 为准（线路里混入的重复/番外不再把集数
    撑大）；只有更新至 N 集时取 max(去重线路集数, N) 的连载口径。"""
    total = total_ep_count(b)
    if total > 0:
        return total
    lines = (b or {}).get("lines", {}) or {}
    line_max = max((_line_unique_ep_count(e) for e in lines.values()),
                   default=0)
    return max(line_max, remarks_ep_count(b), _ep_count(b) if not lines else 0)


def _ep_count(b: dict) -> int:
    if b.get("locator", {}).get("kind") == "t4":
        import store as _st
        if _st.store.get_title_by_guid(b["guid"]) is b:
            return _st.store.episode_count(b["guid"])
        keys = set()
        for line, eps in b.get("lines", {}).items():
            keys.update(key for key, ep in t4.playlist_entries(eps, line))
        return len(keys)
    # 同一部片的多条线路是平行资源（每线各含相同正片/集序列），不能把各线
    # 集数相加：否则单集电影有 N 条线路会被错算成 N 集、误判成连载剧。取单条
    # 线路的最大集数作为该片真实集数。
    lines = b.get("lines", {}) or {}
    return max((len(e) for e in lines.values()), default=0)


def _season_count(b: dict) -> int:
    if b.get("locator", {}).get("kind") == "t4":
        import store as _st
        return len(_st.store.seasons(b["guid"])) or 1
    return 1


ONLINE_TAG = "【在线】"

# app 层注入的角标提供者：brief -> (网盘名, 健康等级或None)。
# 避免 inject 反向依赖 app（循环导入）；未注入时不显示角标。
_badge_provider = None


def set_badge_provider(fn) -> None:
    global _badge_provider
    _badge_provider = fn


# app 层注入的死图床判定：host -> bool。卡片生成时就要避开已知失效的图床，
# 否则浏览器会对着一个必然 8s 超时的 URL 干等，海报墙整片空白。
_host_dead_provider = None


def set_host_dead_provider(fn) -> None:
    global _host_dead_provider
    _host_dead_provider = fn


def _host_of(url: str) -> str:
    try:
        return urllib.parse.urlsplit(url).netloc.lower()
    except Exception:  # noqa: BLE001
        return ""


# 豆瓣无封面时给的是这张灰色默认图（/f/frodo/…/movie_large.jpg），
# 它比资源站原图更差，必须当「没有封面」处理。
_DOUBAN_PLACEHOLDER_MARKS = ("/f/frodo/", "movie_large.jpg", "tv_large.jpg")


def _douban_cover_ok(url: str) -> bool:
    u = str(url or "")
    if not u.startswith("http"):
        return False
    return not any(m in u for m in _DOUBAN_PLACEHOLDER_MARKS)


def _lib_poster(b: dict) -> str:
    """热门四库/海量四库条目优先取豆瓣缓存封面。

    这两个库都是正式发行内容，豆瓣/TMDB 有收录；而源站图床平均 80KB、
    p50 1.5s、尾部 8s，还有整片死掉的图床。豆瓣图床走同一代理实测
    p50 0.22s、单张约 4KB，海报墙首屏直接受益。范围外（网剧/短剧/T4/
    网盘等）一律不查豆瓣，保持源站原图。
    """
    try:
        import tmdb
        if not tmdb.lib_allowed(b):
            return ""
    except Exception:  # noqa: BLE001
        return ""
    try:
        import douban
        blocked = bool(douban.blocked()) if hasattr(douban, "blocked") else False
    except Exception:  # noqa: BLE001
        douban, blocked = None, False
    if douban is not None and not blocked:
        try:
            hit = douban.lookup(b)
            if hit and _douban_cover_ok(hit.get("poster")):
                return str(hit["poster"])
            douban.prefetch(b)   # 异步补豆瓣，下一次加载即可换成真封面
        except Exception:  # noqa: BLE001
            pass
    # 豆瓣限流/未收录：改用 TMDB 缓存封面（只读缓存，未命中则后台补一次）。
    try:
        import tmdb
        p = tmdb.cached_poster(b)
        if p:
            return p
        tmdb.prefetch_brief(b)
    except Exception:  # noqa: BLE001
        pass
    return ""


def title_poster_path(title: str, year: str = "") -> str:
    """本地渲染的片名海报路径（/v/api/ext/poster/title），作为无封面卡片的兜底。

    很多 TVBox / 心魔 / 订阅源条目的 vod_pic 为空或指向已失效图床，海报墙
    会出现整块空卡。片名海报由插件本地渲染（Pillow），不依赖外网图床，
    保证「每张卡都有封面」；只影响展示，不涉及播放链路。"""
    t = (title or "").strip()
    if not t:
        return ""
    y = "".join(ch for ch in str(year or "") if ch.isdigit())[:4]
    # v=2：兜底海报版式改过（去掉写死的站名/校正年份），带版本号换 URL，
    # 否则浏览器会把旧图按 7 天强缓存继续显示。
    return "/v/api/ext/poster/title?" + urllib.parse.urlencode({"t": t, "y": y, "v": "2"})


def _cover(b: dict, url: str) -> str:
    """封面兜底：TMDB 图床在本网络基本不可达，改用豆瓣海报或片名海报。

    独播库一半条目的 vod_pic 指向 image.tmdb.org，回源失败会退成通用占位；
    这里把这类封面换成本地渲染的片名海报（/v/api/ext/poster/title），
    保证海报墙每张都有内容。非 TMDB 封面原样返回。
    """
    if not url or "image.tmdb.org" not in url:
        return url
    title = (_f(b, "title") or b.get("title") or "").strip()
    if not title:
        return url
    try:
        import douban
        hit = douban.lookup(b)
        if hit and _douban_cover_ok(hit.get("poster")):
            return hit["poster"]
        douban.prefetch(b)   # 异步补豆瓣，下一次加载即可换成真海报
    except Exception:  # noqa: BLE001
        pass
    return title_poster_path(title, _f(b, "year") or b.get("year") or "")


def preferred_cover(b: dict) -> str:
    """卡片应使用的封面 URL：**源站封面优先**，源站没有封面时才用豆瓣图。

    历史教训：1.4.21 起让列表卡优先豆瓣图，热门四库一屏 160 张全部改抓
    img1/2/3/9.doubanio.com。豆瓣图床对同 IP 高频请求会丢 SYN/限流，代理端
    138 张集体 ConnectTimeout → 整墙空卡。而源站封面此前一直是好的。因此
    列表卡恢复源站封面；豆瓣/TMDB 图只用于详情页（那里是单张，且用户明确
    要求）与「源站没图/图床已死」的兜底。"""
    cover = _f(b, "poster") or b.get("cover") or ""
    cover = _cover(b, cover)
    if cover.startswith("http"):
        return cover
    return _lib_poster(b) or cover


def _poster_for_brief(b: dict) -> str:
    """海报路径：只保留网盘资源 ☁ 角标。

    不再烧录源健康/测速圆点（逐张 Pillow 合成重编码会拖慢海报墙），速度由
    播放时自动竞速/线路预测体现。"""
    cover = preferred_cover(b)
    # 片名/年份进 token：图床被限流时 _serve_online_poster 能回本地片名海报，
    # 而不是整墙「在线影视」万用占位。
    _t = _f(b, "title") or b.get("title") or ""
    _y = _f(b, "year") or b.get("year") or ""
    if cover.startswith("http") and _host_dead_provider is not None:
        try:
            dead = bool(_host_dead_provider(_host_of(cover)))
        except Exception:  # noqa: BLE001
            dead = False
        if dead:
            # 已知死图床：先试豆瓣缓存里的封面（图小、走代理可达），
            # 再退本地片名海报，别把死 URL 发给浏览器。
            alt = _lib_poster(b)
            if alt:
                return _poster_titled(alt, _t, _y)
            return (title_poster_path(_f(b, "title") or b.get("title"),
                                      _f(b, "year") or b.get("year") or "")
                    or _poster(cover))
    if not cover.startswith("http"):
        # 无封面（TVBox/心魔源常见）：先用豆瓣缓存命中真海报，未命中则后台补抓，
        # 本次回退本地渲染的片名海报——既不留空卡，下次加载又能换成真海报。
        if not cover:
            try:
                import douban
                hit = douban.lookup(b)
                if hit and _douban_cover_ok(hit.get("poster")):
                    return _poster_titled(hit["poster"], _t, _y)
                douban.prefetch(b)
            except Exception:  # noqa: BLE001
                pass
        # 源站无图时的第二层兜底：若该片已在详情/TMDB 富化中缓存了海报，
        # 直接复用缓存（不发新请求、不扩大列表墙 TMDB 抓取范围），避免仍显示
        # 片名占位。未命中时继续本地片名海报；热门/海量四库的预取逻辑仍在
        # _lib_poster 内按原有白名单和既有预算执行。
        if not cover:
            try:
                import tmdb
                if tmdb.enabled():
                    _tp = tmdb.cached_poster(b)
                    if _tp:
                        return _poster_titled(_tp, _t, _y)
            except Exception:  # noqa: BLE001
                pass
        return (title_poster_path(_f(b, "title") or b.get("title"),
                                  _f(b, "year") or b.get("year") or "")
                or _poster(cover))
    pan = _f(b, "_pan")
    if not pan and _badge_provider is not None:
        try:
            flags = _badge_provider(b)
            pan = flags[0] if flags else ""
        except Exception:  # noqa: BLE001
            pan = ""
    if pan:
        return _poster_badged(cover, pan, None, None, _t, _y)
    return _poster_titled(cover, _t, _y)


def _detail_cover(b: dict, url: str) -> str:
    """详情页图源兜底：命中已知死图床时换豆瓣封面/片名海报，别让大图空转 8s。"""
    u = url or ""
    if not u.startswith("http") or _host_dead_provider is None:
        return u
    try:
        if not _host_dead_provider(_host_of(u)):
            return u
    except Exception:  # noqa: BLE001
        return u
    alt = _lib_poster(b)
    if alt:
        return alt
    return (title_poster_path(_f(b, "title") or b.get("title") or "",
                              _f(b, "year") or b.get("year") or "") or u)


def poster_for_chart_item(item: dict) -> str:
    """热门四库榜单卡海报：同样走四库优先豆瓣封面 + 死图床降级。

    榜单条目本身只带 cat/cover，没有 brief 的库身份字段；这里合成一个最小
    brief（chart 身份）复用到统一策略，避免榜单卡绕过图源规则。"""
    b = {
        "guid": item.get("guid") or "",
        "title": item.get("title") or "",
        "year": item.get("year") or "",
        "poster": item.get("cover") or "",
        "chart": {"cat": item.get("cat") or "tv"},
    }
    try:
        return _poster_for_brief(b)
    except Exception:  # noqa: BLE001
        return _poster(b["poster"])


def search_item(b: dict) -> dict:
    guid = b["guid"]
    title = _f(b, "title")
    remarks = _f(b, "remarks")
    year = clean_year(_f(b, "year"))
    area = _f(b, "area")
    typ = fnos_type(b)
    nep = display_ep_count(b)
    return {
        "guid": guid,
        # TV/盒子端列表模型要求 video_guid/path/runtime，缺失会整库“加载失败”
        "video_guid": video_guid(guid),
        "path": "",
        "runtime": 0,
        "lan": "zh-CN",
        "imdb_id": "",
        "trim_id": "",
        "tv_title": "",
        "parent_guid": "",
        "parent_title": "",
        # 标题前置【在线】标签，搜索结果里与本地资源直观区分
        "title": ONLINE_TAG + title + (f" ·{remarks}" if remarks else ""),
        "type": typ,
        "genres": [],
        "poster": _poster_for_brief(b),
        "poster_width": 0,
        "poster_height": 0,
        "is_favorite": 0,
        "watched": 0,
        "watched_ts": 0,
        "vote_average": vote_average(_f(b, "score")),
        "media_stream": {"resolutions": None, "audio_type": None, "color_range_type": None},
        "release_date": year,
        # 普通 CMS 的季号以片名为准（如「现在就出发 第四季」/「名侦探学院 第十季」）；
        # 源站 episode 上的 season 常是 0/1，会把第 N 季显示成第 1 季或特别内容。
        "season_number": (title_season_number(title)
                          if typ == "TV"
                          and b.get("locator", {}).get("kind") != "t4" else 0),
        "episode_number": 0,
        "air_date": year,
        "number_of_seasons": _season_count(b) if typ == "TV" else 0,
        "number_of_episodes": nep,
        "local_number_of_seasons": 0,
        "local_number_of_episodes": 0,
        "status": "在线",
        "overview": _f(b, "overview")[:500],
        "ancestor_guid": "",
        "ancestor_name": b.get("locator", {}).get("source_name") or
        (f"🌐在线·{year}·{area}" if area else "🌐在线资源"),
        "ancestor_category": typ,
        "ts": 0,
        "duration": 0,
        "single_child_guid": "",
        "file_name": "",
    }


def detail_item(b: dict) -> dict:
    # TMDB 富化：仅读缓存（命中才用），并后台异步补全，绝不阻塞详情返回。
    try:
        import tmdb
        # 批4：详情页单片强制富化（force），搜索/来源站进详情也能拿到
        # 豆瓣/TMDB 高清海报；仅读缓存+后台补齐，不阻塞详情返回。
        _tm = tmdb.enrich(b, force=True) if tmdb.enabled() else None
    except Exception:
        _tm = None
    guid = b["guid"]
    title = _f(b, "title")
    year = clean_year(_f(b, "year"))
    overview = (_tm.get("overview") if _tm else "") or _f(b, "overview")
    actor = _f(b, "actor")
    if _tm and _tm.get("cast"):
        actor = " / ".join(c.get("name", "") for c in _tm["cast"][:8]
                           if c.get("name"))
    director = (_tm.get("director") if _tm else "") or _f(b, "director")
    typ = fnos_type(b)
    nep = display_ep_count(b)
    # 飞牛详情模型的 genres 契约是整型类型 ID，豆瓣/TMDB 给的是名称字符串；
    # 直接下发会让 iOS/TV 整页 fromJson 失败（HTTP 200 也显示“无数据”）。
    # 在线虚拟库没有官方类型 ID，模型字段只保留合法整型；名称放简介中展示。
    _raw_genres = (_tm.get("genres") if _tm else []) or []
    _genre_ids = [g for g in _raw_genres
                  if isinstance(g, int) and not isinstance(g, bool)]
    _genre_names = [str(g).strip() for g in _raw_genres
                    if isinstance(g, str) and str(g).strip()]
    _genre_text = " / ".join(_genre_names[:6])
    ov = overview + (f"\n\n类型：{_genre_text}" if _genre_text else "") + \
        (f"\n\n主演：{actor}" if actor else "") + \
        (f"\n导演：{director}" if director else "")
    # 详情页图源与列表卡统一：热门四库/海量四库优先豆瓣/ TMDB 的正式海报，
    # 未命中再回资源站原图（preferred_cover 内含这条优先级与 TMDB 图床兜底）。
    _meta_poster = ((_tm.get("poster") if _tm else "") or "")
    if _meta_poster and not _douban_cover_ok(_meta_poster) \
            and "image.tmdb.org" not in _meta_poster:
        # 豆瓣无封面时的灰色默认图，当没有处理，继续用四库/源站策略。
        _meta_poster = ""
    _meta_backdrop = (_tm.get("backdrop") if _tm else "") or ""
    _pref_cover = preferred_cover(b)
    _poster_url = _detail_cover(b, _meta_poster or _pref_cover)
    _backdrop_url = _detail_cover(
        b, _meta_backdrop or _meta_poster or _pref_cover)
    _vote = vote_average(_tm.get("vote_average") if _tm else None) \
        or vote_average(_f(b, "score"))
    # duration 是客户端进度条的总时长（秒）。此前恒为 0，客户端只能回退到
    # 默认 60 秒，表现为“进度条只有 1 分钟”；有 TMDB 片长时按分钟折算填充。
    try:
        _runtime = int((_tm.get("runtime") if _tm else 0) or 0)
    except (TypeError, ValueError):
        _runtime = 0
    if not _runtime:
        try:
            _runtime = int(float(_f(b, "runtime") or 0))
        except (TypeError, ValueError):
            _runtime = 0
    return {
        "guid": guid,
        "imdb_id": "",
        "trim_id": "",
        "tv_title": "",
        "parent_title": "",
        "title": title,
        "logos": "",
        "original_title": (_tm.get("original_title") if _tm else "") or "",
        # 批4：详情大图带 hd=1，海报代理据此升级图床尺寸（豆瓣 l_ratio/
        # TMDB w780），不再把 270px 列表小图拉伸到详情头图；升级失败
        # 代理自动回退原图。列表卡不带 hd，保持小图秒开。
        # 不走 _cover：它会把 TMDB 高清图换成片名占位；TMDB 拉不到时
        # 由 token alt 回退源站封面（海报代理 hd 失败链）。
        "backdrops": _hd_poster(_poster_titled(_backdrop_url, title, year, alt=_pref_cover)),
        "posters": _hd_poster(_poster_titled(_poster_url, title, year, alt=_pref_cover)),
        "poster_width": 0,
        "poster_height": 0,
        "vote_average": _vote,
        "genres": _genre_ids,
        "content_ratings": "",
        "release_date": ((_tm.get("release_date") if _tm else "")
                         if _tm and clean_year(_tm.get("release_date"))
                         else year),
        "runtime": _runtime,
        "production_countries": [_f(b, "area")] if _f(b, "area") else [],
        "overview": ov,
        "is_favorite": 0,
        "is_watched": 0,
        "watched_ts": 0,
        "air_date": year,
        "season_number": (title_season_number(title)
                          if typ == "TV"
                          and b.get("locator", {}).get("kind") != "t4" else 0),
        "number_of_seasons": _season_count(b) if typ == "TV" else 0,
        "number_of_episodes": nep,
        "local_number_of_episodes": 0,
        "local_number_of_seasons": 0,
        # TV 也允许点播放键（play/info 会智能续播到该播的那集）
        "can_play": 1,
        "type": typ,
        "play_error": "",
        "parent_guid": "",
        "ancestor_guid": "",
        "ancestor_name": "🌐在线资源",
        "ancestor_category": typ,
        "play_item_guid": guid,
        "duration": _runtime * 60,
        "logic_type": 0,
        "status": "在线",
        "media_stream": {"resolutions": None, "audio_type": None, "color_range_type": None},
    }


def _base_item(**kw):
    d = {
        "guid": "", "lan": "zh-CN", "imdb_id": "", "trim_id": "", "tv_title": "",
        "parent_guid": "", "parent_title": "", "title": "", "type": "Episode",
        "poster": "", "poster_width": 0, "poster_height": 0, "is_favorite": 0,
        "watched": 0, "is_watched": 0, "watched_ts": 0, "vote_average": 0.0,
        "media_stream": {"resolutions": None, "audio_type": None, "color_range_type": None},
        "release_date": "", "season_number": 1, "episode_number": 0, "air_date": "",
        "number_of_seasons": 0, "number_of_episodes": 0,
        "local_number_of_seasons": 0, "local_number_of_episodes": 0,
        "status": "1", "ancestor_guid": "", "ancestor_name": "🌐在线资源",
        "ancestor_category": "TV", "ts": 0, "duration": 0,
        "single_child_guid": "", "file_name": "", "overview": "", "genres": [],
    }
    d.update(kw)
    # 官方库根 MediaDB 详情 season_number=0；_base_item 默认 1 会让严格端
    # 把库根当成剧集条目，虚拟库根统一与官方对齐。
    if d.get("type") == "MediaDB" and "season_number" not in kw:
        d["season_number"] = 0
    return d


def _series_metadata(b: dict) -> dict:
    detail = detail_item(b)
    result = {key: detail[key] for key in (
        "posters", "backdrops", "overview", "vote_average", "release_date",
        "air_date", "production_countries", "genres", "number_of_seasons")}
    result["poster"] = detail["posters"]
    return result


def episode_item(ep: dict, b: dict | None = None) -> dict:
    if b is None:
        import store as _st
        b = _st.store.get_title_by_guid(ep["online_guid"]) or {}
    eg = ep["ep_guid"]
    data = _base_item(
        guid=eg, type="Episode", title=ep.get("ep_title", ""),
        parent_guid=ep.get("season_guid", ""),
        parent_title=season_title(ep.get("season", 1)), tv_title=_f(b, "title"),
        season_number=ep.get("season", 1),
        episode_number=ep.get("episode_number", ep.get("index", 0) + 1),
        can_play=1, play_item_guid=eg, play_error="",
        duration=int(float(ep.get("duration") or 0)),
        media_guid=ep_media_guid(eg), video_guid=ep_video_guid(eg),
        audio_guid="", subtitle_guid="")
    # 仅 T4 真实剧集附加系列 metadata（含 posters/backdrops/简介）；普通 CMS 集卡保持精简
    if b and b.get("locator", {}).get("kind") == "t4":
        data.update(_series_metadata(b))
    # 已知真实片长带给 item：播放器靠它换算续播边界，0 会被判成从头播。
    try:
        _epd = int(ep.get("duration") or 0)
    except (TypeError, ValueError):
        _epd = 0
    if _epd > 0:
        data["duration"] = _epd
    return data


def season_item(b: dict, season: dict) -> dict:
    # 普通扁平 CMS 片的“季”是合成包装：集数由客户端从 episode/list 自行统计，
    # 这里必须报 0 + can_play=None 以保持原生 CMS 负载形状——若给真实集数或
    # can_play=1，部分端（飞牛 Web）会把包装季当真实季而隐藏集列表/选集入口。
    # 仅 T4 这类带真实季元数据的 locator 才在季卡上给实际集数。
    is_t4 = b.get("locator", {}).get("kind") == "t4"
    data = _base_item(
        guid=season["guid"], type="Season", title=season_title(season["season"]),
        parent_guid=b["guid"], parent_title=_f(b, "title"), tv_title=_f(b, "title"),
        season_number=season["season"], episode_number=0,
        number_of_episodes=len(season["episode_guids"]) if is_t4 else 0,
        can_play=None)
    data.update(_series_metadata(b))
    return data


def season_list(b: dict) -> list[dict]:
    """Build native seasons, retaining explicit T4 season identities."""
    import store as _st
    guid = b["guid"]
    return [season_item(b, season) for season in _st.store.seasons(guid)]


def season_title(number: int) -> str:
    return f"第 {number} 季" if number else "特别内容"


def episode_list(b: dict, season: int | None = None,
                 line: str | None = None) -> list[dict]:
    """伪造 GET /episode/list/:seasonGuid -> 每一集。"""
    import store as _st
    guid = b["guid"]
    is_t4 = b.get("locator", {}).get("kind") == "t4"
    # 固定线路选集必须取该线路自己的集列表（标题/顺序/集数与固定线路一致）；
    # 未指定或该线不在 brief 中时沿用默认最优线。
    if line and not is_t4 and line in (b.get("lines") or {}):
        use_line = line
    else:
        use_line = _st.store.best_line(guid)
    # 必须与 store._direct_eps 的过滤完全一致（direct 或可按需解析的 resolve 页），
    # 否则 episode/list 的第 i 张卡与 store 用同一 episode_guid(guid,"",i) 建立的
    # 集索引错位：点第 k 集播另一集，甚至 404。
    if is_t4:
        eps = [_st.store.get_episode(eg) for eg in _st.store.tv_episode_guids(guid)]
        eps = [e for e in eps if season is None or e["season"] == season]
    else:
        eps = [e for e in (b.get("lines") or {}).get(use_line, [])
               if e.get("direct") or e.get("resolve")]
    out = []
    season_count = _season_count(b)
    cms_season = None if is_t4 else title_season_number(_f(b, "title"))
    # 普通 CMS 剧集卡保持精简负载（不附 posters/backdrops/系列简介），与原 CMS 形状一致；
    # 仅 T4 真实剧集附加系列 metadata（季元数据需要）。
    metadata = _series_metadata(b) if is_t4 else None
    for i, e in enumerate(eps):
        eg = e.get("ep_guid") or _st.store.episode_guid_at(guid, i)
        if is_t4:
            sn = e.get("season", 1)
            ep_no = e.get("episode_number", i + 1)
        else:
            sn = cms_season
            ep_no = (e.get("episode_number") or e.get("number") or (i + 1))
            try:
                ep_no = int(ep_no)
            except (TypeError, ValueError):
                ep_no = i + 1
            if ep_no <= 0:
                ep_no = i + 1
        mark_guid = season_guid(guid, sn)
        _skip_marks.register_episode(eg, mark_guid)
        row = _base_item(
            guid=eg, type="Episode",
            title=e.get("ep_title") or e.get("title") or f"第{i+1}集",
            parent_guid=mark_guid, parent_title=season_title(sn),
            tv_title=_f(b, "title"), season_number=sn,
            episode_number=ep_no,
            number_of_seasons=season_count, can_play=1,
            poster=_poster_titled(_cover(b, _f(b, "poster")),
                                  _f(b, "title"), _f(b, "year")),
            media_guid=ep_media_guid(eg), video_guid=ep_video_guid(eg),
            audio_guid="", subtitle_guid="",
            play_config=_skip_marks.play_config(mark_guid))
        if metadata is not None:
            row.update(metadata)
        out.append(row)
    return out


def play_info(b: dict) -> dict:
    guid = b["guid"]
    typ = fnos_type(b)
    return {
        "grand_guid": "",
        "guid": guid,
        "parent_guid": "",
        "play_config": _skip_marks.play_config(guid),
        "ts": 0,
        "type": typ,
        "video_guid": video_guid(guid),
        "audio_guid": "",
        "subtitle_guid": "",
        "media_guid": media_guid(guid),
        "item": detail_item(b),
        "direct_link_audio_index": -1,
    }


def episode_play_info(ep: dict) -> dict:
    """对伪造 Episode 的 play/info：media/video guid 与该集绑定。"""
    eg = ep["ep_guid"]
    # 标记始终按基础季读取。部分固定线分支的 ep.season_guid 是线路季，
    # 不能直接拿它查存储，否则 setConfigByItem 已归一到基础季的配置会读成 0。
    mark_guid = ep.get("season_guid") or eg
    if mark_guid.startswith("fnmedia-line-season:") and ep.get("online_guid"):
        mark_guid = season_guid(ep["online_guid"], ep.get("season", 1))
    _skip_marks.register_episode(eg, mark_guid)
    return {
        "grand_guid": "",
        "guid": eg,
        "parent_guid": ep.get("season_guid", ""),
        "play_config": _skip_marks.play_config(mark_guid),
        "ts": 0,
        "type": "Episode",
        "video_guid": ep_video_guid(eg),
        "audio_guid": "",
        "subtitle_guid": "",
        "media_guid": ep_media_guid(eg),
        "item": episode_item(ep),
        "direct_link_audio_index": -1,
    }


def episode_stream_list(ep: dict) -> dict:
    eg = ep["ep_guid"]
    mg = ep_media_guid(eg)
    vg = ep_video_guid(eg)
    title = ep.get("ep_title", "episode")
    # 真实片长（relay 探测/缓存命中）下发到 video_stream：客户端进度条总量
    # 与续播定位都依赖它，缺省 0 会让进度条按默认 60s 显示。
    try:
        _dur = int(ep.get("duration") or 0)
    except (TypeError, ValueError):
        _dur = 0
    # 与单集相同的 file/video 结构，但 guid 绑定到该集
    return {
        "files": [{
            "guid": mg, "path": f"在线/{title}.m3u8", "file_name": title + ".m3u8",
            "size": 0, "timestamp": 0, "type": 1, "sort_num": 0, "can_play": 1,
            "play_error": "", "create_time": 0, "update_time": 0,
            "parent_fv_guid": "", "file_birth_time": 0, "progress_thumb_hash_dir": "",
        }],
        "video_streams": [{
            "media_guid": mg, "title": "", "guid": vg, "resolution_type": "1080p",
            "color_range_type": "SDR", "codec_name": "h264", "codec_type": "video",
            "color_range": "tv", "profile": "High", "index": 0, "width": 1920,
            "height": 1080, "coded_width": 0, "coded_height": 0,
            "display_aspect_ratio": "16:9", "pix_fmt": "yuv420p", "level": "40",
            "color_space": "", "color_transfer": "", "color_primaries": "",
            "duration": _dur, "dv_profile": 0, "refs": 1, "r_frame_rate": "25 fps",
            "avg_frame_rate": "25 fps", "bits_per_raw_sample": "8", "bps": 0,
            "progressive": 1, "bit_depth": 8, "wrapper": "HLS", "create_time": 0,
            "update_time": 0, "rotation": 0, "ext1": 0, "is_bluray": False,
        }],
        "audio_streams": [],
        "subtitle_streams": [],
    }


def stream_list(b: dict) -> dict:
    guid = b["guid"]
    mg = media_guid(guid)
    vg = video_guid(guid)
    title = _f(b, "title")
    return {
        "files": [{
            "guid": mg, "path": f"在线/{title}.m3u8", "file_name": title + ".m3u8",
            "size": 0, "timestamp": 0, "type": 1, "sort_num": 0, "can_play": 1,
            "play_error": "", "create_time": 0, "update_time": 0,
            "parent_fv_guid": "", "file_birth_time": 0, "progress_thumb_hash_dir": "",
        }],
        "video_streams": [{
            "media_guid": mg, "title": "", "guid": vg, "resolution_type": "1080p",
            "color_range_type": "SDR", "codec_name": "h264", "codec_type": "video",
            "color_range": "tv", "profile": "High", "index": 0, "width": 1920,
            "height": 1080, "coded_width": 0, "coded_height": 0,
            "display_aspect_ratio": "16:9", "pix_fmt": "yuv420p", "level": "40",
            "color_space": "", "color_transfer": "", "color_primaries": "",
            "duration": 0, "dv_profile": 0, "refs": 1, "r_frame_rate": "25 fps",
            "avg_frame_rate": "25 fps", "bits_per_raw_sample": "8", "bps": 0,
            "progressive": 1, "bit_depth": 8, "wrapper": "HLS", "create_time": 0,
            "update_time": 0, "rotation": 0, "ext1": 0, "is_bluray": False,
        }],
        "audio_streams": [],
        "subtitle_streams": [],
    }


def history_item(brief: dict, rec: dict, ep: dict | None = None) -> dict:
    """构造 GET /play/list 中的一条在线播放历史（含进度 ts/duration）。

    brief: 在线标题；ep: 若为剧集的某一集（store.get_episode 结果），
    rec: history.record（ts/duration/media_guid...）。
    """
    is_ep = bool(ep)
    title = _f(brief, "title")
    year = clean_year(_f(brief, "year"))
    if is_ep:
        item_guid = ep["ep_guid"]
        typ = "Episode"
        tv_title = title
        season_number = ep.get("season", 1)
        parent_title = season_title(season_number)
        episode_number = ep.get("episode_number", ep.get("index", 0) + 1)
        display = ep.get("ep_title") or f"第{episode_number}集"
    else:
        item_guid = brief["guid"]
        typ = "Movie"
        tv_title = parent_title = ""
        season_number = episode_number = 0
        display = title
    ts = int(rec.get("ts", 0) or 0)
    dur = int(rec.get("duration", 0) or 0)
    # 已看完（进度≥95%）则从0开始，不占继续观看
    if dur and ts >= dur * 0.95:
        ts = 0
    # 飞牛「继续观看/播放历史」按横幅排版，实际取图字段在不同端不一致，
    # 三个图片字段统一指向 16:9 横图，保证无论客户端读 poster/posters/backdrops
    # 都拿到横幅；竖幅封面仍保留在详情/海报墙。
    # 历史播放不受「热门/海量四库」白名单限制：用户从网盘/订阅源/独立库看过的
    # 片也要拉 TMDB/豆瓣图（force），否则只有源站竖图。只读缓存 + 后台补齐，
    # 不在请求线程发网络请求。
    # 优先 TMDB/豆瓣真实 16:9 backdrop；无 backdrop 用 TMDB/豆瓣正式海报裁切；
    # 都没有才回源站海报裁切。
    try:
        import tmdb
        _tm = tmdb.enrich(brief, force=True) if tmdb.enabled() else None
    except Exception:
        _tm = None
    if _tm and _tm.get("backdrop"):
        landscape = _poster_titled(_tm["backdrop"], title, year)
    else:
        _cover = (_tm or {}).get("poster") or _f(brief, "poster")
        landscape = _backdrop(_cover, title, year)
    return {
        "guid": item_guid,
        "lan": "zh-CN", "imdb_id": "",
        "tv_title": tv_title,
        "parent_guid": season_guid(brief["guid"], season_number) if is_ep else "",
        "parent_title": parent_title,
        "title": display,
        "type": typ,
        "poster": landscape,
        "posters": landscape,
        "backdrops": landscape,
        "poster_width": 0, "poster_height": 0,
        "runtime": int(dur / 60) if dur else 0,
        "is_favorite": 0, "watched": 0, "watched_ts": 0,
        "vote_average": vote_average(_f(brief, "score")),
        "media_stream": {"resolutions": None, "audio_type": None,
                         "color_range_type": None},
        "season_number": season_number,
        "episode_number": episode_number,
        "number_of_seasons": _season_count(brief) if is_tv(brief) else 0,
        "number_of_episodes": _ep_count(brief),
        "local_number_of_seasons": 0, "local_number_of_episodes": 0,
        "status": "在线",
        "ancestor_guid": "",
        "ancestor_name": "🌐在线资源",
        "ancestor_category": "TV" if is_tv(brief) else "Movie",
        "ts": ts,
        "duration": dur,
        "single_child_guid": "",
        "media_guid": rec.get("media_guid", "") or (
            ep_media_guid(item_guid) if is_ep else media_guid(item_guid)),
        "audio_guid": rec.get("audio_guid", "") or "",
        "video_guid": rec.get("video_guid", "") or (
            ep_video_guid(item_guid) if is_ep else video_guid(item_guid)),
        "subtitle_guid": rec.get("subtitle_guid", "") or "_no_display_",
        "file_name": "",
        # TV(Flutter) 列表模型要求 path，缺失会让整页“加载失败”（继续观看也是列表）
        "path": "",
        "_online": True,
        "_updated_at": rec.get("updated_at", 0),
        "_year": year,
    }
