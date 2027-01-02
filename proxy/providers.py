#!/usr/bin/env python3
"""在线资源 provider：苹果 CMS V10 标准 JSON 接口（ac=detail）。

资源站返回的播放地址有两种：
  - 直链：http(s)://....m3u8 / .mp4
  - 中转页（/share/<id> 等）：需要解析，PoC 阶段标记为需解析、先跳过
provider 只负责"搜索→条目→播放 URL 列表"，不做转码。
"""
from __future__ import annotations
import state_paths

import asyncio
import contextlib
import html
import json
import logging
import os as _os
from pathlib import Path
import re
import time
import urllib.parse
from dataclasses import dataclass, field

import httpx

import cmscompat
import features
import netutil
import panauth

_log = logging.getLogger("fnmedia")

_LIVE_SOURCE_NAME_RE = re.compile(
    r"(直播|电台|广播|iptv|卫视|央视|体育直播)", re.I)


def is_live_source(source: dict) -> bool:
    """直播源只有频道目录，不应进入电影/电视剧 VOD 搜索与线路墙。"""
    if str((source or {}).get("media_kind") or "").strip().lower() == "live":
        return True
    return bool(_LIVE_SOURCE_NAME_RE.search(
        str((source or {}).get("name") or "")))


# 2026-10-17 国内直连实测（搜索+m3u8 直链可达性）。403/404 多为走 Clash 代理所致。
DEFAULT_SOURCES: list[dict] = []
# v1.4.54：不再预置下列苹果CMS采集站。资源站默认留空，由用户在管理页
# 「资源站」自行添加；旧版本写进 state/config.json 的同名内置记录（builtin=True）
# 在加载时丢弃，用户自行添加的同名自定义源（builtin=False）保留不动。
RETIRED_BUILTIN_IDS = (
    "baofeng", "ffzy", "lzi", "wujin", "youku", "guangsu",
    "ruyi", "jisu", "xinlang", "dytt", "s360",
)

# issue #130：全新安装不再内置任何 CMS，用户又没有手动加源时，海量库
# 没有可用路由，客户端只看到“建库中”。这里放两条 2026-12 实测可用的
# 公共苹果CMS 作为“空白配置引导源”：只在配置里一个普通 CMS 都没有时
# 注入，已有资源站（含小雅/Guard/自定义源）的用户不受影响；用户删除后
# 记入 removed_ids，不再复活。
BOOTSTRAP_SOURCES: list[dict] = [
    {"id": "guangsu", "name": "光速资源",
     "api": "https://api.guangsuapi.com/api.php/provide/vod/at/json",
     "enabled": True, "builtin": True},
    {"id": "s360", "name": "360资源",
     "api": "https://360zy.com/api.php/provide/vod/at/json",
     "enabled": True, "builtin": True},
]



# 源质量默认权重（越高越优先；未列出取 0）。基于国内直连可达性、直链率与片单质量
# 的经验初值，用户可在管理页「片源质量」整体覆盖（存 config.source_priority）。
# 标准 CMS 站按口碑分档；新增自定义源默认 0。
DEFAULT_PRIORITY: dict[str, int] = {
    "baofeng": 40, "ffzy": 45, "guangsu": 40, "jisu": 38, "xinlang": 36,
    "lzi": 30, "youku": 28, "dytt": 30, "wujin": 20, "ruyi": 20, "s360": 20,
    "xiaoya": 55,
}


def default_source_priority(source: dict) -> int:
    sid = source.get("id", "")
    return DEFAULT_PRIORITY.get(sid, 0)


def source_priority(source: dict, overrides: dict | None = None) -> int:
    """源的有效质量权重：用户覆盖优先，否则内省默认。公开/私有构建通用，
    不能放进 PRIVATE 剥离块（管理页与播放排序在 lite 包也会调用）。"""
    sid = source.get("id", "")
    if overrides and sid in overrides:
        try:
            return int(overrides[sid])
        except (TypeError, ValueError):
            pass
    return default_source_priority(source)


_EXT_PATH_RE = re.compile(r"^(\.{1,2}/|/)[^\s]*$|^[^\s:]+\.json$", re.I)


def _subscription_ext_url(ext: str, base: str) -> str:
    """TVBox 订阅里的 ext 可能是一个相对站点配置路径（如 ./XBPQ/熊猫影视.json）。"""
    value = str(ext or "").strip()
    if not value or not str(base or "").startswith(("http://", "https://")):
        return ""
    if value.startswith(("{", "[", "http://", "https://")):
        return ""
    return urllib.parse.urljoin(base, value) if _EXT_PATH_RE.match(value) else ""


async def _fetch_subscription_ext(url: str) -> str:
    async with httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=8.0),
                                 follow_redirects=True,
                                 headers={"User-Agent": "okhttp/3.15"}) as client:
        response = await client.get(url)
        response.raise_for_status()
        if len(response.content) > 262144:
            raise ValueError("外部配置超过 256KB")
        return response.text



HTTP_TIMEOUT = 12.0
# 加固（真机）搜索单源硬超时：聚合搜索要 gather 全部源，真机卡顿不能拖垮整体。
# 取较短值让慢加固源快速失败，纯 CMS 源通常 5s 内返回，不影响热榜片起播。
GUARD_SEARCH_TIMEOUT = 8.0
# 普通 csp spider jar / drpy 真机源同样走 redroid，to_thread 本身无超时；
# 几十源抢 3 台设备时单源可能长时间不返回，必须给硬超时，否则 gather 永久挂住。
SPIDER_SEARCH_TIMEOUT = 8.0
DRPY_SEARCH_TIMEOUT = 8.0
_DIRECT_RE = re.compile(r"^https?://", re.I)
_MEDIA_RE = re.compile(r"\.(m3u8|mp4|flv|mkv|ts)(\?|$)", re.I)
# 可由自有账号转存原画播放的网盘分享链接（夸克 / UC）。
_PAN_SHARE_RE = re.compile(
    r"https?://(?:pan\.quark\.cn/s/|(?:pan|drive)\.uc\.cn/s/)[A-Za-z0-9]+", re.I)


@dataclass
class Episode:
    title: str
    url: str
    direct: bool          # True=可直接播放的媒体地址
    resolve: bool = False  # True=播放页，需 resolve_share 解析
    headers: dict = field(default_factory=dict)
    # True=该地址是一次 302 跳转，Location 才是真实媒体（如苹果CMS ac=videodiag）
    redirect: bool = False
    # 非标准源标记：url 为加密 token，播放前需在专属适配层解码；
    # play_from 是该集所属线路标识，解码必须一并上送（公开构建下恒为 False）
    xsrc: bool = False
    play_from: str = ""
    # 心魔/TVBox 配置源：url 为该集播放页，播放前由 xinmo 原生解析器解出媒体
    xinmo: bool = False
    # 远程 T4 订阅源：云端按需解析播放；episode_key 为云端集标识
    t4: bool = False
    episode_key: str = ""
    # 小雅 native 文件的可选集身份；普通 CMS 保持默认 0，不改变其协议。
    season: int = 0
    number: int = 0


@dataclass
class OnlineTitle:
    provider: str
    vod_id: str
    title: str
    type_name: str
    year: str
    area: str
    updated: str
    remarks: str
    score: str
    poster: str
    overview: str
    actor: str
    director: str
    sources: dict          # {播放线路名: [Episode,...]}
    locator: dict = field(default_factory=dict)

    @property
    def online_id(self) -> str:
        return f"{self.provider}:{self.vod_id}"


def _parse_play(vod_play_from: str, vod_play_note: str, vod_play_url: str,
                referer: str) -> dict:
    """把苹果 CMS 的 from/note/url 解析成 {线路: [Episode]}。"""
    froms = (vod_play_from or "").split("$$$")
    notes = (vod_play_note or "").split("$$$")
    groups = (vod_play_url or "").split("$$$")
    out: dict[str, list[Episode]] = {}
    for i, raw_group in enumerate(groups):
        line = froms[i] if i < len(froms) and froms[i] else f"线路{i+1}"
        eps = []
        for item in raw_group.split("#"):
            item = item.strip()
            if "$" not in item:
                continue
            name, url = item.split("$", 1)
            url = url.strip()
            # 旧式苹果 CMS XML（海洋/赞片等）会在地址后再挂一段 `$线路标识`，
            # 形如「第1集$https://x/a.m3u8$wjm3u8」；这里裁掉非地址尾巴，
            # 否则会把 `...m3u8$wjm3u8` 当成整条 URL，既判不出直链也播不了。
            if "$" in url:
                head = url.split("$", 1)[0].strip()
                if _DIRECT_RE.match(head) or head.startswith(("/", "./", "../")):
                    url = head
            if not _DIRECT_RE.match(url):
                continue
            ep_name = name.strip() or f"第{len(eps)+1}集"
            # 选集层去广告：跳过“关注公众号/加微信/加群/下载APP”等引流假选集
            try:
                import adfilter as _adf
                if _adf.is_ad_episode(ep_name):
                    continue
            except Exception:
                pass
            direct = bool(_MEDIA_RE.search(url))
            # /share/<id> 等播放页：非直链但可按需解析出媒体地址
            resolvable = (not direct) and bool(
                re.search(r"/(share|play|player)/[A-Za-z0-9]+", url))
            # ac=videodiag 等：请求该地址会 302 到真实 m3u8/mp4
            redirect_ep = bool(re.search(r"[?&]ac=videodiag\b", url, re.I))
            eps.append(Episode(
                title=ep_name,
                url=url,
                direct=direct or redirect_ep,  # 视为可播，播放时跟随 302
                resolve=resolvable,
                redirect=redirect_ep,
                headers={"Referer": referer, "User-Agent": "Mozilla/5.0"},
            ))
        if eps:
            out[line] = eps
    return out


def sanitize_xml(text: str) -> str:
    """清洗不合法的 XML，避免 ElementTree 直接抛错。

    常见问题：采集站输出的简介里带裸 `&nbsp;`、多余的 `&#x` 实体、BOM 前缀。
    """
    s = (text or "").strip().lstrip("\ufeff")
    # HTML 命名实体（&nbsp; 等）不是合法 XML 实体，先还原成字符；
    # 再把仍然裸露的 & 转义，避免 ElementTree 解析失败。
    s = html.unescape(s)
    return re.sub(r"&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)", "&amp;", s)


def _xml_text(elem) -> str:
    """取 XML 元素文本（自动解 CDATA），无则空串。"""
    if elem is None:
        return ""
    return (elem.text or "").strip()


def parse_cms_xml(text: str) -> dict | None:
    """把苹果 CMS 的 at/xml 响应（RSS）转成与 at/json 等价的 dict：
    {code:1, list:[ {vod_id, vod_name, vod_play_from, vod_play_url, ...} ]}。

    XML 用 <video> 元素、子标签名（id/name/pic/year/...、<dl><dd flag>），
    JSON 用 vod_ 前缀字段；这里统一映射，后续 _map_vod 无需区分格式。"""
    if not text or not text.lstrip().startswith("<") or "<!doctype" in text.lower():
        return None
    try:
        import xml.etree.ElementTree as ET
        root = ET.fromstring(text)
    except Exception:
        return None
    classes = [
        {"type_id": ty.get("id"), "type_name": _xml_text(ty), "type_pid": ty.get("pid", "0")}
        for ty in root.findall(".//class/ty") if ty.get("id") and _xml_text(ty)
    ]
    # 根可能是 <rss>，列表在其下 <list>；也兼容直接 <list>
    list_node = root.find(".//list")
    if list_node is None:
        list_node = root if root.tag.lower() == "list" else None
    if list_node is None:
        return {"code": 1, "list": [], "class": classes} if classes else None

    # <list page="1" pagecount="6320" recordcount="126399">：XML 源的分页信息
    # 只在属性里，不带出来的话 catalog 会以为只有一页，独立库深翻就断在第一页。
    def _attr_int(name):
        try:
            return int(str(list_node.get(name) or "0").strip())
        except Exception:
            return 0

    def child(video, name):
        el = video.find(name)
        return _xml_text(el) if el is not None else ""

    out = []
    for video in list_node.findall("video"):
        # 播放源：<dl><dd flag="m3u8"><![CDATA[ 第1集$url#第2集$url ]]></dd>
        froms, groups = [], []
        for dd in video.findall(".//dl/dd"):
            flag = (dd.get("flag") or "").strip() or f"line{len(froms)+1}"
            play = _xml_text(dd)
            if not play:
                continue
            froms.append(flag)
            groups.append("#".join(
                re.sub(r"(https?://[^$]+)\$[\w.-]+$", r"\1", entry)
                for entry in play.split("#")
            ))
        vod = {
            "vod_id": child(video, "id"),
            "vod_name": child(video, "name"),
            "type_name": child(video, "type"),
            "type_id": child(video, "tid"),
            "vod_year": child(video, "year"),
            "vod_area": child(video, "lang") or child(video, "area"),
            "vod_time": child(video, "last"),
            "vod_remarks": child(video, "note"),
            "vod_score": child(video, "score"),
            "vod_pic": child(video, "pic"),
            "vod_content": child(video, "des") or child(video, "content")
                           or child(video, "blurb"),
            "vod_actor": child(video, "actor"),
            "vod_director": child(video, "director"),
            "vod_play_from": "$$$".join(froms),
            "vod_play_note": "",
            "vod_play_url": "$$$".join(groups),
        }
        out.append(vod)
    return {"code": 1, "list": out, "class": classes,
            "pagecount": list_node.get("pagecount"), "page": list_node.get("page"),
            "total": list_node.get("recordcount")}


def _cms_response(response) -> dict | None:
    try:
        raw = response.json()
    except (AttributeError, ValueError):
        text = cmscompat.decode_body(response).lstrip("\ufeff")
        return parse_cms_xml(text) or cmscompat.normalize_text(text)
    if isinstance(raw, dict) and raw.get("code") in (1, "1"):
        rows = raw.get("list")
        if isinstance(rows, list) and all(
                isinstance(row, dict) and row.get("vod_id") is not None and "vod_name" in row
                for row in rows):
            return raw
        if rows is None and isinstance(raw.get("class"), list):
            return raw
    result = cmscompat.norm_payload(raw)
    classes = cmscompat.find_classes(raw)
    if classes:
        return {**(result or {"code": 1, "list": []}), "class": classes}
    return result


async def cms_feed(client: httpx.AsyncClient, url: str, params: dict,
                   timeout: float) -> dict | None:
    """Try the normal request first and a bounded alternate CMS action second."""
    headers = {"User-Agent": "Mozilla/5.0"}
    query = httpx.URL(url).params

    async with netutil.timeout(timeout):
        response = await client.get(url, params=query.merge(params) if query else params,
                                    headers=headers, timeout=timeout)
        if response.status_code == 405:
            response = await client.post(url, data=params, headers=headers, timeout=timeout)
        if response.status_code != 200:
            raise RuntimeError(f"http_{response.status_code}")
        result = _cms_response(response)
        if result is not None or params.get("ac") != "detail":
            return result
        alternate = {**params, "ac": "videolist"}
        response = await client.get(
            url, params=query.merge(alternate) if query else alternate,
            headers=headers, timeout=timeout)
        return _cms_response(response) if response.status_code == 200 else None


async def cms_detail(client: httpx.AsyncClient, source: dict, vod_id: str,
                     timeout: float) -> dict | None:
    result = await cms_feed(client, source["api"], {"ac": "detail", "ids": vod_id}, timeout)
    return next((row for row in (result or {}).get("list", [])
                 if isinstance(row, dict) and str(row.get("vod_id")) == vod_id), None)


# ---- 苹果CMS10 参数风格自适应 -------------------------------------------
# 老版/魔改站列表接口用 ac=detail&t=<分类>&pg=<页>，苹果CMS10 标准则是
# ac=videolist（ac=detail 在 V10 只接受 ids，传 t/pg 多返回空列表）。
# 这里按“站”记住可用的 ac 取值：首次按 detail 试，失败自动切 videolist 并缓存，
# 避免每页都探测两次，也避免破坏已在用 detail 的V8/魔改源。
_CMS_AC_STYLE: dict[str, str] = {}


def cms_style_key(api: str) -> str:
    """同站不同格式变体（/at/json、/at/xml、/at/xmlsea、裸 provide/vod）共用一份
    风格缓存。海洋CMS/赞片CMS 的 /at/xmlsea/ 与 /at/xml/ 都是 RSS 输出，归一到同
    一个 key，才能共用 ac 风格与 GET/POST 偏好。"""
    s = re.split(r"[?#]", api or "", maxsplit=1)[0].lower()
    s = re.sub(r"/at/(json|xml|xmlsea)/?$", "", s)
    return s.rstrip("/")


# 部分站（如 api.wujinapi.me）的 WAF 只放行 POST 表单，GET 一旦带 wd 就整条 403，
# 连 ac=list 空查询也会被拦。这里按站点记住"必须 POST"，避免每次请求先撞一次 403。
_CMS_POST_STYLE: dict[str, bool] = {}


async def cms_request(client: httpx.AsyncClient, api: str, params: dict,
                      timeout: float = HTTP_TIMEOUT):
    """苹果CMS接口请求：默认 GET；403/405 等被 WAF 挡下时改用 POST 表单重试，
    并按站点记住结果。返回 httpx.Response，调用方自行判 status。"""
    key = cms_style_key(api)
    headers = {"User-Agent": "Mozilla/5.0"}
    if _CMS_POST_STYLE.get(key):
        return await client.post(api, data=params, headers=headers, timeout=timeout)
    r = await client.get(api, params=params, headers=headers, timeout=timeout)
    if r.status_code in (400, 403, 405, 406, 429) or r.status_code >= 500:
        try:
            r2 = await client.post(api, data=params, headers=headers, timeout=timeout)
            if r2.status_code == 200 and len(r2.text or "") > 20:
                _CMS_POST_STYLE[key] = True
                return r2
        except Exception:
            pass
    return r


async def cms_text(client: httpx.AsyncClient, api: str, params: dict,
                   timeout: float = HTTP_TIMEOUT) -> str:
    """取采集接口原始响应文本（分类表 ac=list 等非 list 结构场景用）。

    统一走 cmscompat.decode_body：兼容不带 charset 的 GBK/GB2312 站点。
    """
    try:
        r = await cms_request(client, api, params, timeout=timeout)
        return cmscompat.decode_body(r) if r.status_code == 200 else ""
    except Exception:
        return ""


def _cms_decode(api: str, text: str) -> dict | None:
    """解析采集响应：苹果CMS JSON / XML(RSS) / 其他 CMS 结构自动归一。"""
    if not text:
        return None
    low = (api or "").lower()
    is_xml_style = _is_xml_api(api) or "at=xml" in low or text.lstrip().startswith("<")
    if is_xml_style:
        j = parse_cms_xml(text)
        if j and j.get("list"):
            return j
        # 非苹果CMS 的 RSS 2.0（<channel><item>）
        j2 = cmscompat.normalize_text(text)
        if j2:
            return j2
        return j
    try:
        j = json.loads(text.lstrip("\ufeff"))
    except Exception:
        j = None
    if isinstance(j, dict):
        lst = j.get("list")
        if isinstance(lst, list):
            # 标准苹果CMS：list 已是 vod_*；其他 CMS 可能是 video 字段，归一一次
            if lst and isinstance(lst[0], dict) \
                    and not cmscompat.pick(lst[0], cmscompat._NAME):
                return cmscompat.norm_payload(j) or j
            # 结构已合规，但 code 可能是 200/缺失/字符串，统一归一成 1，
            # 避免下游按 code==1 判定时把正常源当成无 list 结构。
            if j.get("code") not in (1, "1"):
                j = dict(j)
                j["code"] = 1
            return j
        # 结构不是 {list:[...]}：尝试从 data/items/records 等层级找列表
        norm = cmscompat.norm_payload(j)
        if norm and norm.get("list") is not None:
            return norm
        return j
    return cmscompat.normalize_text(text)


def _cms_has_list(j: dict | None) -> bool:
    if not isinstance(j, dict):
        return False
    lst = j.get("list")
    return bool(lst) and isinstance(lst, list)


def _cms_empty_ok(j: dict | None) -> bool:
    """合法但无结果的采集响应（用于区分"源挂了"与"这个词没有"）。"""
    return bool(isinstance(j, dict) and isinstance(j.get("list"), list))


async def cms_list(client: httpx.AsyncClient, api: str, extra: dict,
                   timeout: float = HTTP_TIMEOUT,
                   action: str = "list") -> dict | None:
    """取采集列表。

    action=list  分类深翻（extra 里带 t / pg）
    action=search 关键词搜索（extra 里带 wd）

    除苹果CMS10(detail/videolist) 外，按 cmscompat 的策略表兼容其他 CMS 的
    分页参数（pg/page）、搜索参数（wd/keyword/k/name/search），并把响应统一
    归一成 {code:1,page,pagecount,list:[vod_*]}。
    """
    key = cms_style_key(api)
    tried = 0
    empty_hit = None
    for st in cmscompat.strategies(api, "search" if action == "search" else "list"):
        # 已确认 ac 风格的站，第一次就用对的，避免每页多打两次
        if tried >= 6:
            break
        tried += 1
        params = dict(extra)
        if st.get("ac"):
            params["ac"] = st["ac"]
        # extra 里的分页/搜索键名按策略重写
        if action == "search":
            wd = extra.get("wd") or extra.get("keyword") or extra.get("k") or ""
            for k in ("wd", "keyword", "k", "name", "search"):
                params.pop(k, None)
            if wd:
                params[st["search_key"]] = wd
        else:
            pg = extra.get("pg") or extra.get("page") or 1
            params.pop("pg", None); params.pop("page", None)
            params[st["page_key"]] = pg
        try:
            r = await cms_request(client, api, params, timeout=timeout)
            if r.status_code != 200:
                continue
            text = cmscompat.decode_body(r)
            j = _cms_decode(api, text)
        except Exception:
            continue
        if _cms_has_list(j):
            _CMS_AC_STYLE[key] = st["ac"] or "none"
            cmscompat.remember(api, ac=st["ac"] or "none",
                               page_key=st["page_key"], search_key=st["search_key"])
            return j
        if _cms_empty_ok(j):
            # 结构正确但没结果：记住这个可用策略，继续试别的方法确认不是
            # ac/参数选错（苹果CMS10 的 ac=detail 搜索会返回合法空列表）
            cmscompat.remember(api, ac=st["ac"] or "none",
                               page_key=st["page_key"], search_key=st["search_key"])
            empty_hit = empty_hit or j
            if tried >= 3:
                break
    return empty_hit


async def fill_play_details(client: httpx.AsyncClient, api: str, vods: list[dict],
                            limit: int = 20,
                            timeout: float = HTTP_TIMEOUT) -> None:
    """列表页不带播放地址的 CMS，按 ids 拉一次详情补齐 vod_play_url。

    很多非苹果CMS站（自研 JSON、部分海洋CMS皮肤）列表只给元数据，详情接口才有
    播放地址；不补会导致卡片建出来点开无线路。
    """
    need = [v for v in vods
            if isinstance(v, dict) and not str(v.get("vod_play_url") or "").strip()
            and str(v.get("vod_id") or "").strip()]
    if not need:
        return
    ids = ",".join(str(v["vod_id"]) for v in need[:limit])
    for st in cmscompat.strategies(api, "detail")[:4]:
        params = {"ac": st["ac"]} if st.get("ac") else {}
        params[st["ids_key"]] = ids
        try:
            r = await cms_request(client, api, params, timeout=timeout)
            if r.status_code != 200:
                continue
            j = _cms_decode(api, cmscompat.decode_body(r))
        except Exception:
            continue
        lst = (j or {}).get("list") or []
        if not isinstance(lst, list) or not lst:
            continue
        patch = {str(x.get("vod_id")): x for x in lst if isinstance(x, dict)}
        for v in need:
            hit = patch.get(str(v.get("vod_id")))
            if hit and str(hit.get("vod_play_url") or "").strip():
                v["vod_play_url"] = hit["vod_play_url"]
                if hit.get("vod_play_from"):
                    v["vod_play_from"] = hit["vod_play_from"]
        cmscompat.remember(api, ids_key=st["ids_key"])
        return


def _map_vod(v: dict, source: dict) -> OnlineTitle | None:
    v = cmscompat.norm_record(v)
    sources = _parse_play(v.get("vod_play_from", ""), v.get("vod_play_note", ""),
                          v.get("vod_play_url", ""), _site_root(source["api"]))
    return OnlineTitle(
        provider=source["id"],
        vod_id=str(v.get("vod_id")),
        title=v.get("vod_name", "").strip(),
        type_name=v.get("type_name", ""),
        year=str(v.get("vod_year", "") or ""),
        area=v.get("vod_area", "") or "",
        updated=str(v.get("vod_time", "") or v.get("vod_time_add", "") or ""),
        remarks=v.get("vod_remarks", "") or "",
        score=str(v.get("vod_score", "") or ""),
        poster=v.get("vod_pic", "") or "",
        overview=(v.get("vod_content") or v.get("vod_blurb") or "").strip(),
        actor=v.get("vod_actor", "") or "",
        director=v.get("vod_director", "") or "",
        sources=sources,
    )


def _site_root(api: str) -> str:
    p = urllib.parse.urlparse(api)
    return f"{p.scheme}://{p.netloc}/"


def _is_semantic_source(source: dict) -> bool:
    """懂片帝等语义搜索源：结果按描述召回，标题可能不包含原查询。"""
    if source.get("semantic") or source.get("semantic_search"):
        return True
    api = str(source.get("api") or "").lower()
    if "/s/dongpian/" in api:
        return True
    return "懂片帝" in str(source.get("name") or "")


def is_semantic_source(source: dict) -> bool:
    """公开判断：该源是否按描述语义召回（供搜索快路径筛选）。"""
    return _is_semantic_source(source)


async def search_source(client: httpx.AsyncClient, source: dict,
                        keyword: str, *, _raise: bool = False,
                        timeout: float | None = None) -> list[OnlineTitle]:
    if source.get("kind") == "t4":
        import logging
        import t4
        try:
            return await t4.search(client, source, keyword)
        except t4.T4Error as exc:
            logging.getLogger("fnmedia").warning("T4 search %s: %s", source["id"], exc)
            if _raise:
                raise
            return []
    params = {"ac": "detail", "wd": keyword}
    try:
        j = await cms_feed(client, source["api"], params,
                           HTTP_TIMEOUT if timeout is None else timeout)
    except Exception:
        if _raise:
            raise
        return []
    if not isinstance(j, dict) or j.get("code") not in (1, "1"):
        if _raise:
            raise RuntimeError("invalid_response")
        return []
    rows = j.get("list") or []
    if not any(str(v.get("vod_play_url") or "").strip()
               for v in rows if isinstance(v, dict)):
        try:
            await fill_play_details(client, source["api"], rows)
        except Exception:
            pass
    out = []
    semantic = _is_semantic_source(source)
    for v in j.get("list", []) or []:
        try:
            t = _map_vod(v, source)
        except Exception:
            continue
        if t and t.title:
            if semantic:
                t.locator["semantic"] = True
            out.append(t)
    return out


# 非直链页面里内嵌媒体地址的解析规则
_EMBED_URL_RES = [
    re.compile(r"""(?:const|let|var)\s+url\s*=\s*["']([^"']+)["']""", re.I),
    re.compile(r"""["']url["']\s*:\s*["']([^"']+)["']""", re.I),
    re.compile(r"""(https?://[^"'\s<>]+?\.m3u8[^"'\s<>]*)""", re.I),
]
_resolve_cache: dict[str, tuple[float, str]] = {}
_RESOLVE_TTL = 30 * 60


async def resolve_redirect(client: httpx.AsyncClient, jump_url: str,
                           referer: str = "") -> str | None:
    """跟随一次 302 跳转（ac=videodiag 等），返回 Location 指向的真实媒体地址。

    部分私有源该接口极慢且间歇抖动（同一地址有时 1s、有时 16~19s 超时），
    只试一次会在播放中途偶发解析失败导致整个 m3u8 502。这里放宽超时并做
    退避重试，成功后缓存较长时间，保证一次会话内地址稳定。
    """
    import asyncio as _aio
    import time as _t
    jump_url = jump_url.strip()
    hit = _resolve_cache.get(jump_url)
    if hit and _t.time() - hit[0] < _RESOLVE_TTL:
        return hit[1]
    headers = {"User-Agent": "Mozilla/5.0"}
    if referer:
        headers["Referer"] = referer
    found = None
    for attempt, tmo in enumerate((20.0, 16.0, 12.0)):
        try:
            r = await client.get(jump_url, headers=headers, timeout=tmo,
                                 follow_redirects=False)
            loc = r.headers.get("location") or ""
            if loc and _MEDIA_RE.search(loc):
                found = urllib.parse.urljoin(jump_url, loc)
                break
        except Exception:
            found = None
        if attempt < 2:
            await _aio.sleep(0.3 * (2 ** attempt))
    if found:
        _resolve_cache[jump_url] = (_t.time(), found)
        if len(_resolve_cache) > 2000:
            for k in list(_resolve_cache)[:1000]:
                _resolve_cache.pop(k, None)
    return found


async def resolve_share(client: httpx.AsyncClient, page_url: str,
                        referer: str = "") -> str | None:
    """把 /share/<id> 等播放页解析成真实媒体地址（按需、带缓存）。"""
    import time as _t
    page_url = page_url.strip()
    hit = _resolve_cache.get(page_url)
    if hit and _t.time() - hit[0] < _RESOLVE_TTL:
        return hit[1]
    headers = {"User-Agent": "Mozilla/5.0"}
    if referer:
        headers["Referer"] = referer
    # 优先用强化嗅探引擎（player_aaaa / iframe 递归 / 转义解码 / base64），
    # 它是纯 HTTP 解析，可替代部分原本要靠加固爬虫或 WebView 的网页源。
    try:
        import sniff as _sniff
        found = await _sniff.sniff(client, page_url, referer)
        if found:
            return found
    except Exception:
        pass
    try:
        r = await client.get(page_url, headers=headers, timeout=10,
                             follow_redirects=True)
        if r.status_code != 200:
            return None
        html = r.text
    except Exception:
        return None
    found = None
    for rx in _EMBED_URL_RES:
        m = rx.search(html)
        if m:
            cand = m.group(1)
            # 必须像媒体地址（.m3u8/.mp4 或相对媒体路径）
            if _MEDIA_RE.search(cand) or re.search(r"/\d{6,}/[^\"']+\.(m3u8|mp4)", cand):
                found = urllib.parse.urljoin(str(r.url), cand)
                break
    if found:
        _resolve_cache[page_url] = (_t.time(), found)
        if len(_resolve_cache) > 2000:
            for k in list(_resolve_cache)[:1000]:
                _resolve_cache.pop(k, None)
    return found


async def _probe_sniff(client: httpx.AsyncClient, api: str,
                       params: dict | None = None) -> dict:
    """探测失败时采样一次原始响应，用于区分超时、HTTP 错误、HTML/WAF 页与格式不支持。"""
    out = {"status": 0, "ctype": "", "snippet": "", "url": api}
    tries = [params or {"ac": "videolist"}, {"wd": "庆余年"}]
    for p in tries:
        try:
            r = await cms_request(client, api, p, timeout=6.0)
        except Exception as exc:
            out["error"] = type(exc).__name__
            continue
        out["status"] = r.status_code
        out["url"] = str(r.url)
        out["ctype"] = (r.headers.get("content-type") or "").split(";")[0].strip().lower()
        try:
            t = cmscompat.decode_body(r)
        except Exception:
            t = r.text or ""
        out["snippet"] = " ".join((t or "").split())[:200]
        if out["status"] == 200 and out["snippet"]:
            return out
    return out


def _probe_fail_hint(sn: dict, api: str) -> str:
    """把采样结果翻译成用户能看懂的一句话。"""
    st = sn.get("status") or 0
    ct = sn.get("ctype") or ""
    snip = sn.get("snippet") or ""
    if not st:
        if sn.get("error"):
            return f"接口请求失败（{sn['error']}），检查地址是否可访问"
        return "接口请求失败（超时或连接被拒绝）"
    if st != 200:
        if st in (401, 403):
            return f"接口返回 HTTP {st}（被拒绝访问），可能需要 UA/Cookie 或该站做了防盗链"
        if st == 404:
            return "接口返回 HTTP 404，采集地址不存在（检查路径是否写错）"
        if 300 <= st < 400:
            return f"接口返回 HTTP {st} 跳转，未能拿到采集数据"
        return f"接口返回 HTTP {st}，无法解析采集数据"
    if not snip:
        return "接口返回空内容（HTTP 200），确认该地址是否就是采集接口"
    low = snip.lower()
    if ("html" in ct or low.startswith("<!doctype") or low.startswith("<html")
            or "<body" in low or "<head" in low):
        return "接口返回的是网页而非采集数据（HTTP 200），可能被 WAF/验证页拦截，或该地址不是采集接口"
    if low.startswith("{") or low.startswith("["):
        return "接口返回了 JSON，但里面没有可识别的影片列表（检查 ac 参数或该词是否收录）"
    return f"接口返回的内容不是 JSON/XML 采集结构（HTTP 200，{ct or '未知类型'}）"


async def _tvbox_config_info(api: str, timeout: float = 8.0) -> dict:
    """探活失败时补一次 raw 读取，识别 TVBox/FongMi 订阅配置。"""
    try:
        async with netutil.async_client(timeout=timeout) as client:
            # 订阅地址按原样返回配置；不能传 params（否则会丢掉 text.php?hash=
            # 这类原有查询串），也不追加 ac=list，避免被站点路由拒绝。
            r = await client.get(api, headers={"User-Agent": "Mozilla/5.0"},
                                 timeout=timeout, follow_redirects=True)
            if getattr(r, "status_code", 0) != 200:
                return {}
            raw = r.json()
    except Exception:
        return {}
    if not cmscompat.looks_like_tvbox_config(raw):
        return {}
    sites = raw.get("sites") if isinstance(raw.get("sites"), list) else []
    lives = raw.get("lives") if isinstance(raw.get("lives"), list) else []
    return {"tvbox": True,
            "sites": sum(1 for x in sites if isinstance(x, dict)),
            "lives": sum(1 for x in lives if isinstance(x, dict))}


def _tvbox_config_error(info: dict) -> str:
    parts = []
    if info.get("sites"):
        parts.append(f"{info['sites']}个站点")
    if info.get("lives"):
        parts.append(f"{info['lives']}个直播")
    suffix = f"（{'/'.join(parts)}）" if parts else ""
    return (f"这是 TVBox 订阅配置{suffix}，不是苹果CMS采集接口；"
            "请到「引擎管理→订阅导入」导入，或改填其中的 CMS 接口（api.php/provide/vod）")


async def probe_source(api: str, keyword: str = "庆余年",
                       timeout: float = 8.0, source: dict | None = None) -> dict:
    """探测一个采集资源站是否可用。
    返回 {ok,status,elapsed_ms,count,sample,error}。"""
    api = (api or "").strip()
    if source and source.get("kind") == "t4":
        import t4
        async with httpx.AsyncClient(trust_env=False) as client:
            return await t4.probe(client, source, timeout)
    t0 = time.monotonic()
    if not api.startswith(("http://", "https://")):
        return {"ok": False, "status": 0, "elapsed_ms": 0, "count": 0,
                "sample": "", "error": "地址需以 http(s):// 开头"}
    sn: dict = {}
    try:
        async with netutil.async_client(timeout=timeout) as client:
            j = await cms_feed(client, api, {"ac": "detail", "wd": keyword}, timeout)
        ms = int((time.monotonic() - t0) * 1000)
    except Exception as exc:
        status = int(str(exc)[5:]) if re.fullmatch(r"http_\d{3}", str(exc)) else 0
        return {"ok": False, "status": status,
                "elapsed_ms": int((time.monotonic() - t0) * 1000),
                "count": 0, "sample": "", "error": f"HTTP {status}" if status else type(exc).__name__}
    # 判定只看「有没有列表结构」：海洋CMS/自研站常见 {code:200,list:[...]}。
    if not isinstance(j, dict):
        info = await _tvbox_config_info(api, timeout)
        if info.get("tvbox"):
            return {"ok": False, "status": 200,
                    "elapsed_ms": int((time.monotonic() - t0) * 1000),
                    "count": 0, "sample": "", "error": _tvbox_config_error(info)}
        return {"ok": False, "status": 200, "elapsed_ms": ms, "count": 0,
                "sample": "", "error": "无法识别的采集接口（无 list 结构）"}
    lst = j.get("list")
    if not isinstance(lst, list):
        info = await _tvbox_config_info(api, timeout)
        if info.get("tvbox"):
            return {"ok": False, "status": 200,
                    "elapsed_ms": int((time.monotonic() - t0) * 1000),
                    "count": 0, "sample": "", "error": _tvbox_config_error(info)}
        code = j.get("code", j.get("retcode", j.get("errno")))
        hint = f"（接口返回 code={code!r}）" if code is not None else ""
        return {"ok": False, "status": 200, "elapsed_ms": ms, "count": 0,
                "sample": "", "error": f"无法识别的采集接口（无 list 结构）{hint}"}
    lst = lst or []
    sample = ""
    direct = 0
    for v in lst:
        name = v.get("vod_name", "")
        play = v.get("vod_play_url", "") or ""
        if not sample and name:
            sample = name
        if _MEDIA_RE.search(play):
            direct += 1
    if not lst:
        # 接口合法但该词无结果，再试分类列表确认源活着
        try:
            async with netutil.async_client(timeout=timeout) as client:
                j2 = await cms_feed(client, api, {"ac": "list", "pg": 1}, timeout)
            if isinstance(j2, dict) and j2.get("code") in (1, "1"):
                return {"ok": True, "status": 200, "elapsed_ms": ms,
                        "count": 0, "sample": "",
                        "error": "接口正常（该词无结果）"}
        except Exception:
            pass
        return {"ok": False, "status": 200, "elapsed_ms": ms, "count": 0,
                "sample": "", "error": "无返回结果"}
    return {"ok": True, "status": 200, "elapsed_ms": ms,
            "count": len(lst), "direct": direct, "sample": sample, "error": ""}


# 资源站有效性检测专用的【常见热门】关键词。只选各大主流 CMS 基本都收录的长红
# 影视剧，避免用冷门片导致“源其实正常、只是没这部”的误判。任一关键词搜到即视为有效。
PROBE_HOT_KEYWORDS = ("庆余年", "狂飙", "流浪地球", "斗罗大陆", "琅琊榜")


async def probe_source_alive(source: dict, timeout: float = 8.0,
                             keywords=PROBE_HOT_KEYWORDS) -> dict:
    """用多个常见热门关键词检测资源站是否有效。

    依次尝试关键词，任一返回非空结果即判定有效（ok=True）并立即返回；全部关键词
    都搜不到才判定失效。这样不会因单个片名缺失而误伤正常源。返回与 probe_source
    兼容的结构，并额外带 tried（尝试过的词）与 hits（命中的词）。"""
    api = (source.get("api") or "").strip()
    t0 = time.monotonic()
    tried, hit = [], ""
    last = {"ok": False, "status": 0, "elapsed_ms": 0, "count": 0,
            "sample": "", "error": ""}
    for kw in keywords:
        tried.append(kw)
        r = await probe_source(api, keyword=kw, timeout=timeout, source=source)
        last = r
        if r.get("ok") and (r.get("count") or 0) > 0:
            hit = kw
            return {**r, "alive": True, "hit": hit, "tried": tried,
                    "elapsed_ms": int((time.monotonic() - t0) * 1000)}
    # 全部关键词都无结果：若接口仍能返回合法 CMS 结构，只说明没有这些热门片，
    # 不能据此把正常小众源熔断。用 alive=None 表示“可访问但无基准命中”。
    if last.get("ok"):
        return {**last, "alive": None, "reachable": True, "hit": "", "tried": tried,
                "reason": "接口正常但基准热门词无结果",
                "elapsed_ms": int((time.monotonic() - t0) * 1000)}
    return {**last, "alive": False, "hit": "", "tried": tried,
            "elapsed_ms": int((time.monotonic() - t0) * 1000)}












def _is_heavy_search_source(s: dict) -> bool:
    """是否为需要并发保护/专有调度的源：远程 T4 或加固/爬虫/drpy/小雅等私有专有源。

    普通苹果 CMS 直链源（纯 HTTP、无 jar/无真机）很轻，不该被并发上限拖累。"""
    if s.get("kind") == "t4":
        return True
    return bool(s.get("catvod") or s.get("drpy") or s.get("guard")
                or s.get("guard_native") or s.get("spider_src") or s.get("xsrc")
                or s.get("pyspider") or s.get("xinmo"))


def _search_progress_init(progress: dict | None, sources: list[dict]) -> None:
    """Initialise the optional, event-loop-local producer progress dictionary.

    The legacy return value of search_all stays a plain list.  Callers which expose
    partial/final search states pass ``progress`` and receive real per-source rows,
    errors and pending state without a second network fan-out.
    """
    if progress is None:
        return
    progress["results"] = {}
    progress["completed_sources"] = []
    progress["pending_sources"] = [str(s.get("id") or "") for s in sources]
    progress["failed_sources"] = {}
    progress["source_status"] = {}


def _search_progress_done(progress: dict | None, source: dict,
                          result: list | None = None, reason: str = "") -> None:
    if progress is None:
        return
    sid = str(source.get("id") or "")
    pending = progress.setdefault("pending_sources", [])
    completed = progress.setdefault("completed_sources", [])
    failed = progress.setdefault("failed_sources", {})
    status = progress.setdefault("source_status", {})
    if sid in completed or sid in failed:
        return
    if reason:
        failed[sid] = reason
        status[sid] = "timeout" if reason == "timeout" else "error"
    else:
        rows = list(result or [])
        progress.setdefault("results", {})[sid] = rows
        completed.append(sid)
        status[sid] = "success_rows" if rows else "success_empty"
    if sid in pending:
        pending.remove(sid)
    if status[sid] == "success_rows":
        for signal in progress.get("_first_row_waiters", ()):
            if not signal.done():
                signal.set_result(None)


_KW_PUNCT_RE = re.compile(r"[\s·・:：,，.。!！?？'’\"\-—_()（）\[\]【】]+")


def _early_hits(groups, keyword, need_hits: int = 3) -> bool:
    """早退前的相关性门槛：已完成结果里是否已有与关键词真正沾边的条目。

    无搜索能力的采集站会把"最新上架"整页当作结果返回（每源 20 条），只按条数
    早退时两个这样的源就能凑满阈值，把还在路上的真实命中源（dduo / drpy 订阅 /
    独播库）整体取消——这正是"搜索出来不全、明明有的片搜不到"的根因。
    """
    kw = _KW_PUNCT_RE.sub("", keyword or "")
    if not kw:
        return True
    kwset = set(kw)
    need = min(2, len(kwset))
    hits = 0
    for grp in groups:
        for t in (grp if isinstance(grp, list) else []):
            title = _KW_PUNCT_RE.sub("", getattr(t, "title", "") or "")
            if not title:
                continue
            if kw in title or title in kw or len(kwset & set(title)) >= need:
                hits += 1
                # 一条相关命中可能只是巧合（如短剧的「三国演义：乱世群雄」而
                # 多多/独播库的主结果仍在路上）；攒够 need_hits 条才允许早退。
                if hits >= need_hits:
                    return True
    return False


async def _search_cms(keyword: str, sources,
                            soft_timeout: float | None = None,
                            *, early_min_wait: float | None = None,
                            early_min_results: int | None = None,
                            progress: dict | None = None) -> list[OnlineTitle]:
    """纯普通 CMS 源：不限并发扇出（保留上游软超时），最大化搜索速度。

    与含 T4/真机源时的 Semaphore(8) 交错调度分开，避免几个慢 CMS 源占满槽位拖死其它源。

    够快即返回：快源先完成、累计结果达到阈值且过了最小等待后，立即取消仍在途的慢
    源，不必干等满 soft_timeout（实测个别源 7s+，会把整个搜索拖到 5s 多）。软超时仍
    作为兜底，保证慢词/冷门词能拿全结果。early_min_wait/results 可由交互入口（二级
    目录绑定）传入更激进的值以压进客户端加载窗口；不传则用全局搜索默认。"""
    import asyncio
    enabled = [s for s in sources if s.get("enabled")]
    _search_progress_init(progress, enabled)
    # 提前返回阈值：在线搜索最终去重后只取 max_per_keyword（默认12）组，原始结果
    # 达到该量级即足以铺满首屏，无需等满软超时被慢源拖尾。
    early_min_results = early_min_results if early_min_results is not None else 25
    # 至少等待这么久，避免快源结果太少时过早收手漏掉更多源
    early_min_wait = early_min_wait if early_min_wait is not None else 0.8
    async with netutil.pooled_async_client() as client:
        play_sem = None
        try:
            from live import is_playing as _live_playing
            if _live_playing():
                play_sem = asyncio.Semaphore(max(
                    4, int(_os.environ.get("FNM_PLAYBACK_SEARCH_CONCURRENCY", "24") or 24)))
        except Exception:  # noqa: BLE001
            play_sem = None

        async def one(source):
            if play_sem is None:
                return await _one_source(source)
            async with play_sem:
                return await _one_source(source)

        async def _one_source(source):
            try:
                if progress is None:
                    rows = await search_source(client, source, keyword)
                else:
                    rows = await search_source(client, source, keyword, _raise=True)
            except asyncio.CancelledError:
                raise
            except Exception:
                _search_progress_done(progress, source, reason="error")
                return []
            _search_progress_done(progress, source, result=rows)
            return rows

        tasks = [asyncio.create_task(one(s)) for s in enabled]
        by_task = {task: source for task, source in zip(tasks, enabled)}
        if not tasks:
            return []
        # 预初始化：搜索任务被取消（CancelledError）时 results 仍已定义，
        # 避免 UnboundLocalError 让后台搜索 Future 异常未回收、刷错误日志。
        results: list = []
        if soft_timeout is None:
            results = await asyncio.gather(*tasks, return_exceptions=True)
        else:
            per = max(0.5, soft_timeout - 0.3)
            collected: list = []
            pending = set(tasks)
            loop = asyncio.get_running_loop()
            deadline = loop.time() + per
            early_gate = loop.time() + min(early_min_wait, per)
            try:
                while pending and loop.time() < deadline:
                    wait_for = min(0.25, deadline - loop.time())
                    done, pending = await asyncio.wait(
                        pending, timeout=wait_for,
                        return_when=asyncio.FIRST_COMPLETED)
                    for t in done:
                        try:
                            r = t.result()
                            if isinstance(r, list):
                                collected.append(r)
                        except Exception:
                            pass
                    # 过了最小等待、结果已够多，且样本里确有相关命中：才提前收手。
                    # 只有凑数的"最新上架"页不算（否则会把在途的真实命中源取消）。
                    total = sum(len(x) for x in collected)
                    if (loop.time() >= early_gate and total >= early_min_results
                            and _early_hits(collected, keyword)):
                        break
            finally:
                for t in pending:
                    _search_progress_done(progress, by_task[t], reason="timeout")
                    t.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
            # 被取消/超时的任务若已产出也尽量回收
            for t in tasks:
                if t.done() and not t.cancelled() and t.exception() is None:
                    r = t.result()
                    if isinstance(r, list) and r not in collected:
                        collected.append(r)
            results = collected
    return [t for r in results if isinstance(r, list) for t in r]


async def search_all(keyword: str, sources=None,
                     soft_timeout: float | None = None,
                     *, budget: float | None = None,
                     early_min_wait: float | None = None,
                     early_min_results: int | None = None,
                     progress: dict | None = None) -> list[OnlineTitle]:
    """搜索扇出：普通 CMS 与重源使用独立调度池。

    ``progress`` 是可选的生产者状态字典；旧调用方仍只接收标题列表。
    """
    import asyncio
    sources = DEFAULT_SOURCES if sources is None else sources
    enabled = [s for s in sources if s.get("enabled")]
    # 纯普通 CMS（无 T4、无加固/爬虫/drpy/小雅等需要真机保护的源）：不限并发扇出。
    if enabled and not any(_is_heavy_search_source(s) for s in enabled):
        _early = {}
        if early_min_wait is not None:
            _early["early_min_wait"] = early_min_wait
        if early_min_results is not None:
            _early["early_min_results"] = early_min_results
        if progress is not None:
            _early["progress"] = progress
        return await _search_cms(
            keyword, sources, soft_timeout if budget is None else budget, **_early)
    # Fast CMS tasks start immediately.  Only heavy sources consume the bounded
    # heavy semaphore, so a fleet of stuck devices cannot starve the fast pool.
    heavy_sem = asyncio.Semaphore(8)
    try:
        from live import is_playing as _live_playing
        if _live_playing():
            heavy_sem = asyncio.Semaphore(max(
                1, int(_os.environ.get("FNM_PLAYBACK_HEAVY_SEARCH_CONCURRENCY", "2") or 2)))
    except Exception:  # noqa: BLE001
        pass
    # drpy 只受本地/runner 的 Node 进程池容量约束：池满时排在信号量上，
    # 计时从拿到进程才开始，不会被墙预算提前判死（排队时间是测量出来的坑）。
    drpy_sem = None
    if features.DRPY:
        try:
            import drpy as _drpy_mod
            drpy_sem = asyncio.Semaphore(max(1, _drpy_mod.pool_size()))
        except Exception:  # noqa: BLE001
            drpy_sem = None
    _search_progress_init(progress, enabled)
    if budget is None:
        budget = soft_timeout
    async with netutil.pooled_async_client() as client:
        # 按 T4 交错顺序（远程 T4 不排在所有内置慢 CMS 之后）构造每源搜索协程，
        # 私有专有源走各自搜索分支；PanSou 不进全局搜索（仅播放菜单手动线）。
        async def _no_rows():
            return []

        def _coro_for(s):
            # 心魔配置源：纯 Python 规则解析，不占高权重引擎并发
            if s.get("xinmo"):
                return xinmo_search_source(client, s, keyword)
            if progress is None:
                return search_source(client, s, keyword)
            return search_source(client, s, keyword, _raise=True)

        _heavy_src_timeout = 10.0
        # TVBox/Guard 原生订阅源首次调用要拉起引擎并跑 Spider，冷启实测 2–15.5s；
        # 10s 上限会把「比特┃秒播」这类慢但可用的源整批判死，线路墙永远少它们。
        # 只放宽 Guard 原生，普通 CMS/其它重源维持 10s（首屏与播放不受影响）。
        _guard_src_timeout = 22.0

        async def one(source):
            heavy = _is_heavy_search_source(source)
            _timeout = (_guard_src_timeout if source.get("guard_native")
                        else _heavy_src_timeout)
            try:
                if source.get("drpy") and drpy_sem is not None:
                    async with drpy_sem:
                        rows = await asyncio.wait_for(
                            _coro_for(source), timeout=_timeout)
                elif heavy:
                    async with heavy_sem:
                        rows = await asyncio.wait_for(
                            _coro_for(source), timeout=_timeout)
                else:
                    rows = await _coro_for(source)
            except asyncio.CancelledError:
                raise
            except asyncio.TimeoutError:
                _search_progress_done(progress, source, reason="timeout")
                return []
            except Exception:
                _search_progress_done(progress, source, reason="error")
                return []
            _search_progress_done(progress, source, result=rows)
            return rows

        tasks = [asyncio.create_task(one(s)) for s in enabled]
        by_task = {task: source for task, source in zip(tasks, enabled)}
        # 预初始化：finally 与取消路径都会引用 results，避免 UnboundLocalError
        results: list = []
        try:
            if budget is None and soft_timeout is None:
                results = await asyncio.gather(*tasks, return_exceptions=True)
            else:
                # 有预算：到点即用已完成源结果，未完成任务取消（单慢源不拖垮全局）。
                wait_budget = budget if budget is not None else soft_timeout
                if tasks:
                    # 够快即返回：快源结果够多且过了最小等待就提前收手，避免个别
                    # 慢源（实测有 12s）把整个搜索拖满预算，与 _search_cms 同策略。
                    if early_min_results is None:
                        early_min_results = 25
                    if early_min_wait is None:
                        early_min_wait = 0.8
                    loop = asyncio.get_running_loop()
                    deadline = loop.time() + float(wait_budget)
                    early_gate = loop.time() + min(early_min_wait, float(wait_budget))
                    pending = set(tasks)
                    results = []
                    while pending and loop.time() < deadline:
                        done, pending = await asyncio.wait(
                            pending, timeout=min(0.25, deadline - loop.time()),
                            return_when=asyncio.FIRST_COMPLETED)
                        for t in done:
                            if not t.cancelled() and t.exception() is None:
                                results.append(t.result())
                        total = sum(len(x) for x in results if isinstance(x, list))
                        if (loop.time() >= early_gate and total >= early_min_results
                                and _early_hits(results, keyword)):
                            break
                else:
                    results = []
        finally:
            for task in tasks:
                if not task.done():
                    _search_progress_done(progress, by_task[task], reason="timeout")
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            # 取消后回收已产出的结果，避免丢失快源数据
            for task in tasks:
                if task.done() and not task.cancelled() and task.exception() is None:
                    r = task.result()
                    if isinstance(r, list) and r not in results:
                        results.append(r)
    titles: list[OnlineTitle] = []
    for r in results:
        if isinstance(r, list):
            titles.extend(r)
    return titles


def detail_source(source: dict, vod_id: str) -> OnlineTitle | None:
    """同步取详情（带缓存由调用方做）。"""
    return None


# ---------------- 心魔/TVBox 配置源（原生规则解析，不依赖安卓运行时） ----------------
# 订阅里大量 csp_ 站点把 ext 指向心魔格式的中文键 JSON：站点自带 dex jar 在主线不是
# 不可用，而是其列表依赖安卓运行时。这里用 xinmo 规则引擎直接抓 HTML，搜索/详情/播放
# 全部在 Python 侧完成；探测必须看到真实条目才登记，避免出现“已启用却搜不到”的死源。
XINMO_SEARCH_TIMEOUT = 12.0
_XINMO_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
             "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")


def _xinmo_key(source: dict) -> str:
    key = str(source.get("xinmo_key") or "")
    if key:
        return key
    api = str(source.get("api") or "")
    return api[len("xinmo://"):] if api.startswith("xinmo://") else ""


def _xinmo_cfg(source: dict) -> dict:
    import xinmo
    key = _xinmo_key(source)
    return (xinmo.site(key) or {}) if key else {}


def _xinmo_provider(source: dict) -> str:
    return str(source.get("id") or "xinmo")


def _xinmo_map_item(source: dict, vod: dict) -> OnlineTitle:
    return OnlineTitle(
        provider=_xinmo_provider(source),
        vod_id=str(vod.get("vod_id") or ""),
        title=str(vod.get("vod_name") or "").strip(),
        type_name=str(vod.get("type_name") or ""),
        year=str(vod.get("vod_year") or ""),
        area=str(vod.get("vod_area") or ""),
        updated="",
        remarks=str(vod.get("vod_remarks") or ""),
        score="",
        poster=str(vod.get("vod_pic") or ""),
        overview=str(vod.get("vod_content") or "").strip(),
        actor=str(vod.get("vod_actor") or ""),
        director=str(vod.get("vod_director") or ""),
        sources={},
    )


def xinmo_title_from_vod(source: dict, detail: dict) -> OnlineTitle | None:
    """把 xinmo.parse_detail 的 TVBox 形态详情转成带 xinmo 播放标记的 OnlineTitle。"""
    if not detail:
        return None
    prov = _xinmo_provider(source)
    lines = str(detail.get("vod_play_from") or "").split("$$$")
    blobs = str(detail.get("vod_play_url") or "").split("$$$")
    groups: dict[str, list] = {}
    for idx, blob in enumerate(blobs):
        label = (lines[idx].strip() if idx < len(lines) and lines[idx].strip()
                 else "线路%d" % (idx + 1))
        eps = []
        for part in [x for x in str(blob or "").split("#") if x.strip()]:
            name, _, page = part.partition("$")
            page = page.strip()
            if not page:
                continue
            eps.append(Episode(
                title=(name or "").strip() or ("第%d集" % (len(eps) + 1)),
                url=page, direct=True, headers={"User-Agent": _XINMO_UA},
                play_from=prov + ":" + label, xinmo=True))
        if eps:
            groups.setdefault(label, eps)
    if not groups:
        return None
    t = _xinmo_map_item(source, detail)
    t.sources = groups
    return t


async def xinmo_search_source(client, source: dict,
                              keyword: str) -> list[OnlineTitle]:
    import asyncio
    import xinmo
    cfg = _xinmo_cfg(source)
    if not cfg:
        return []
    try:
        rows = await asyncio.wait_for(
            asyncio.to_thread(xinmo.search, cfg, keyword, False, 1),
            timeout=XINMO_SEARCH_TIMEOUT)
    except Exception:
        return []
    rows = [r for r in (rows or []) if r.get("vod_id")][:10]
    if not rows:
        return []

    async def one(v: dict):
        try:
            det = await asyncio.wait_for(
                asyncio.to_thread(xinmo.detail, cfg, str(v.get("vod_id") or "")),
                timeout=10)
        except Exception:
            return None
        return xinmo_title_from_vod(source, det) if det else None

    got = await asyncio.gather(*[one(v) for v in rows])
    return [t for t in got if t and t.title and t.sources]


async def xinmo_get_title(client, source: dict, vod_id: str) -> OnlineTitle | None:
    import asyncio
    import xinmo
    cfg = _xinmo_cfg(source)
    if not cfg:
        return None
    try:
        det = await asyncio.to_thread(xinmo.detail, cfg, vod_id)
    except Exception:
        return None
    return xinmo_title_from_vod(source, det) if det else None


def xinmo_split_sites(items: list[dict], base: str) -> tuple[list[dict], list[dict]]:
    """把订阅 csp 项里 ext 指向 .json 的站点挑出来交心魔解析器判定。

    只有确认是心魔配置并真的解析出条目才会登记；其余原样退回原有 plain/guard
    流程，保证不会因为“看起来像配置”而让本来可用的 jar 源失去探测机会。"""
    cands, rest = [], []
    for it in items or []:
        raw_ext = str(it.get("ext") or "").strip()
        ext_url = _subscription_ext_url(raw_ext, base)
        # 订阅解析时 ext 可能已被归一化成绝对地址（./XBPQ/x.json -> https://.../x.json），
        # 这种同样要认，否则整批心魔配置会被漏掉。
        if not ext_url and raw_ext.startswith(("http://", "https://")):
            ext_url = raw_ext
        if ext_url and ext_url.split("?")[0].lower().endswith(".json"):
            cands.append(dict(it, _xinmo_ext_url=ext_url))
        else:
            rest.append(it)
    return cands, rest


async def xinmo_import_sites(items: list[dict], cfg, *, subscription: str = "",
                             deadline_seconds: float = 15.0) -> dict:
    """探测心魔配置源：能解析出条目的登记启用，其余如实报告原因。"""
    import asyncio
    import xinmo
    report = {"added": 0, "updated": 0, "enabled_count": 0, "items": [],
              "not_xinmo": []}
    if not items:
        return report
    deadline = time.monotonic() + max(2.0, float(deadline_seconds))
    sem = asyncio.Semaphore(16)

    async def one(it: dict) -> dict:
        name = str(it.get("name") or it.get("key") or "心魔源").strip()
        row = {"key": str(it.get("key") or ""), "name": name,
               "enabled": False, "reason": "", "_item": it}
        ext_url = str(it.get("_xinmo_ext_url") or "")
        if not ext_url:
            row["reason"] = "缺少心魔配置地址"
            row["_fallback"] = True
            return row
        async with sem:
            if time.monotonic() > deadline:
                row["reason"] = "导入预算耗尽，已交回原生探测"
                row["_fallback"] = True
                return row
            try:
                text = await asyncio.wait_for(_fetch_subscription_ext(ext_url), timeout=10)
                # 心魔/TVBox 配置里常有未转义的反斜杠（正则、Windows 路径），
                # 严格 JSON 会直接判死整站；load_config 会补转义后再试。
                obj = xinmo.load_config(text)
            except Exception as exc:  # noqa: BLE001
                row["reason"] = "配置获取失败：%s" % type(exc).__name__
                row["_fallback"] = True
                return row
            if not xinmo.is_config(obj):
                row["reason"] = "不是心魔配置格式（暂不支持其他配置格式）"
                return row
            try:
                cats = (xinmo.home(obj) or {}).get("class") or []
            except Exception:  # noqa: BLE001
                cats = []
            # 只看第一个分类会误杀「首类空、其它类有片」的站；同时把「超时」「页面
            # 抓不回来」「页面能抓但规则切不出条目」分开，给用户可执行的原因，
            # 而不是一律说「配置解析无条目」。
            tids = [str(c.get("type_id") or "") for c in cats][:3] or ["1"]
            probe = None
            page_len = 0
            timed_out = False
            rendered = False
            for tid in tids:
                try:
                    got = await asyncio.wait_for(
                        asyncio.to_thread(xinmo.probe_category, obj, tid, 1),
                        timeout=25)
                except asyncio.TimeoutError:
                    timed_out = True
                    continue
                except Exception:  # noqa: BLE001
                    continue
                if got.get("rendered"):
                    rendered = True
                if got.get("page_len"):
                    page_len = max(page_len, int(got.get("page_len") or 0))
                    probe = got
                if got.get("rows"):
                    probe = got
                    break
            rows = (probe or {}).get("rows") or []
            if not rows:
                if page_len and rendered:
                    row["reason"] = ("无头浏览器渲染后仍无条目"
                                     "（列表由接口异步加载或站点拦截了无头浏览器）")
                elif page_len:
                    row["reason"] = "配置规则与页面不匹配（页面里没有可切出的影片条目）"
                elif timed_out:
                    row["reason"] = "分类页 25s 内无响应（站点过慢或已失效）"
                else:
                    row["reason"] = "分类页抓不到（站点已失效或被反爬拦截）"
                return row
            try:
                saved = xinmo.import_configs([{"cfg": obj, "name": name}])[0]
                sid, existed = cfg.upsert_xinmo_source(
                    subscription, saved["xinmo_key"], saved, name)
            except Exception as exc:  # noqa: BLE001
                row["reason"] = "登记失败：%s" % type(exc).__name__
                return row
            if not sid:
                row["reason"] = "该来源已被移除，先在资源站页恢复"
                return row
            row.update(enabled=True, id=sid, api=saved.get("api", ""), reason="",
                       existed=bool(existed))
            return row

    rows = await asyncio.gather(*[one(it) for it in items])
    for r in rows:
        if r.get("_fallback"):
            report["not_xinmo"].append(r.get("_item") or {})
        out = {k: v for k, v in r.items()
               if k not in ("_item", "_fallback", "existed")}
        if r.get("enabled"):
            if r.get("existed"):
                report["updated"] += 1
            else:
                report["added"] += 1
            report["enabled_count"] += 1
        report["items"].append(out)
    return report


def _is_xml_api(api: str) -> bool:
    return "/at/xml" in (api or "").lower()
