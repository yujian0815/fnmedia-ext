#!/usr/bin/env python3
"""客户端画像（client profile）：从 User-Agent 准确识别请求来自哪种飞牛端。

为什么需要它：
  飞牛影视在不同端用不同的 JSON 模型反序列化我们注入的虚拟条目，严格度差异极大：
    * TV/盒子（Flutter，UA 含 com.trim.tv，okHttp 栈）最严格——卡片字段必须是它
      真实本地库字段集合的子集，status 必须是数字枚举串、日期必须 yyyy-MM-dd，
      多余字段或形态不符会让整页 fromJson 失败（整库“加载失败/无法播放”）。
    * iOS（com.trim.media.ios，Flutter/Alamofire）与 TV 同为 Flutter 严格模型：
      genres 必须是整型 ID、status 数字串、日期 yyyy-MM-dd；下发字符串标签/
      「在线」status/年份日期会整页 fromJson 失败（2026-12-23 iOS 真机实证：
      热门电影「网络异常」、搜索无结果，服务端均 HTTP 200 且有数据）。
    * Android 手机端（Dalvik/okhttp、Dart）与 iOS/TV 同为 Flutter 严格模型
      （2026-12-23 MuMu 安卓模拟器实证：热门电影「无数据」计数 0、搜索无
      结果，服务端 HTTP 200 且有数据；当时 Android 仍下发 float
      vote_average、字符串 genres、「豆瓣热榜」status、纯年份日期）。
    * 鸿蒙端同为 Flutter 客户端，按严格模型处理。
    * Web（trimemedia-web）最宽松。

本模块只做“识别 + 规整动作开关”，不发网络请求、无副作用，便于在每个出口统一调用。

真实 UA 样本（取自 trim 媒体 nginx 访问日志，2026-10）：
  TV   : "1.4.2 (com.trim.tv; build:14209; Android 35) okHttp/4.9.0"
  iOS  : "1.12.2 (com.trim.media.ios; build:1122011; iOS 27.2) Flutter/3.11.5"
         "Runner/1.12.2 (com.trim.media.ios; ...) Alamofire/5.11.2"
  安卓 : "Dalvik/2.1.0 (Linux; U; Android 15; V2203A ...)"  /  "okhttp/4.12.0"
  通用 : "Dart/3.11 (dart:io)"
  Web  : 资产标识 "trimemedia-web"（浏览器导航器 UA，通常不含 trim 字样）
"""
from __future__ import annotations

import re

from dataclasses import dataclass
from functools import lru_cache
from datetime import date, datetime

# 端类别常量
TV = "tv"            # 电视 / 盒子（Flutter，严格模型）
ANDROID = "android"  # 安卓手机 / 平板原生
IOS = "ios"          # iPhone / iPad
HARMONY = "harmony"  # 鸿蒙（HarmonyOS NEXT）影视客户端 com.trim.media.ohar
WEB = "web"          # 网页版
UNKNOWN = "unknown"  # 其它 / 未能识别（按宽松处理，避免误伤）


@dataclass(frozen=True)
class Client:
    kind: str = UNKNOWN
    ua: str = ""
    is_tv: bool = False
    is_mobile: bool = False
    is_web: bool = False
    strict_card: bool = False  # 是否需要“严格卡片字段集合 + status 数字串 + 完整日期”

    @property
    def label(self) -> str:
        return {TV: "TV", ANDROID: "Android", IOS: "iOS", HARMONY: "鸿蒙",
                WEB: "Web", UNKNOWN: "?"}.get(self.kind, "?")


@lru_cache(maxsize=256)
def parse_user_agent(ua: str | None) -> Client:
    """把原始 User-Agent 解析成 Client。无法识别时按最宽松（UNKNOWN）处理，
    绝不为了“严格”而误伤未知客户端。

    UA 在一台设备上基本固定，而同一请求会多次判定客户端（中间件/规整/日志）；
    缓存解析结果可避免每个请求重复做十余次子串匹配。Client 是 frozen dataclass，
    共享缓存对象不会被调用方修改。
    """
    s = (ua or "").strip()
    low = s.lower()

    # 0) 鸿蒙（HarmonyOS NEXT）影视客户端：bundle 为 com.trim.media.ohar，UA 里
    # 系统段常是 Unknown，只剩 Flutter 栈，若不前置识别会落到通用 Flutter 分支被
    # 当成 Android。该端原生播放器不会补全相对 play_link，需要独立画像。
    if ("com.trim.media.ohar" in low or "openharmony" in low
            or "harmonyos" in low or re.search(r"\bohar\b", low)):
        return Client(HARMONY, s, is_mobile=True)

    # 1) TV/盒子：com.trim.tv 是 Android TV 可靠标识；FnTV/com.fn.tv 与 tvOS
    # 是 Apple TV 标识，必须先于 Alamofire/iOS 判定，否则整库 JSON 模型不匹配。
    if ("com.trim.tv" in low or "trim.tv" in low or "com.fn.tv" in low
            or "tvos" in low or low.startswith("fntv/")):
        return Client(TV, s, is_tv=True, strict_card=True)

    # 2) 浏览器 Web 必须先于移动系统线索判定：iPhone/iPad/Android 浏览器 UA
    #    同样含 iphone/ipad/android，但它们是 Web 播放器（走 preset/main HLS），
    #    不是原生 App。若误判 iOS，播放会被改道 MKV relay 转封装，Web 端
    #    直接「播放失败/未知错误」（2026-12-23 真机复测实证）。原生 App 的
    #    UA 不带 Mozilla/浏览器引擎标识（bundle/Alamofire/Dalvik/Dart），
    #    故以 Mozilla + 浏览器引擎为 Web 的可靠判据。
    if "trimemedia-web" in low or ("mozilla" in low and (
            "applewebkit" in low or "safari" in low or "chrome" in low
            or "firefox" in low or "edg/" in low)):
        return Client(WEB, s, is_web=True)

    # 3) iOS 原生：bundle 标识最可靠；再退到系统/网络栈线索（无浏览器标识时）。
    if ("com.trim.media.ios" in low or "com.trim.app.ios" in low
            or "iphone" in low or "ipad" in low
            or "alamofire" in low):
        # iOS 与 TV 同走严格卡片规整（白名单裁剪 + status/日期归一）：
        # 榜单卡 genres 字符串标签、status「豆瓣热榜/在线」、release_date
        # 纯年份都会让原生端整页解析失败。Web 不受影响。
        return Client(IOS, s, is_mobile=True)

    # 4) Android 手机/平板：Dalvik/ART 运行时 UA；裸 okhttp 多为安卓原生网络栈。
    #    注意：TV 的 UA 也含 okHttp，但已在第 1 步优先拦截，不会落到这里。
    #    Android 与 iOS/TV 同为 Flutter 严格模型，必须走严格卡片规整
    #    （2026-12-23 安卓模拟器实证，见模块 docstring）。
    if "dalvik" in low or "android" in low or low.startswith("okhttp"):
        return Client(ANDROID, s, is_mobile=True)

    # 5) Dart/Flutter 通用网络栈（未带 bundle 标识）：原生 Flutter 客户端，
    #    同样按严格模型处理。
    if "dart/" in low or "flutter/" in low:
        return Client(ANDROID, s, is_mobile=True)

    # 6) 明显是浏览器（Mozilla）但无 trim 标识：按 Web/宽松处理。
    if "mozilla" in low:
        return Client(WEB, s, is_web=True)

    return Client(UNKNOWN, s)


def mobile_lib_category(client: Client, category: str | None) -> str:
    """手机端虚拟库 category 呈现。

    2026-12-23 真机日志对比（1.4.85）：TV 打开热门电影（category=Movie）
    正常发库页 item/list 并显示 160 项；Android/iOS 手机端打开同一库时
    item/mdb/tag/list 均 HTTP 200，之后不再发库页 item/list，整页
    「网络异常」计数 0。而 category=Mix 的动漫新番/热门综艺，iOS 打开后
    正常发库页 item/list。手机端 Movie/TV 库页与 Mix 库页走不同页面逻辑，
    前者在虚拟库（无官方筛选维度/dir_list 为空）上断在发 item/list 之前。
    故手机端把虚拟库 category 一律呈现为 Mix（与卡片 ancestor_category
    一致），内容/分页不变；TV/Web 保持 Movie/TV 原样不回归。
    """
    cat = str(category or "")
    if getattr(client, "is_mobile", False) and cat in ("Movie", "TV"):
        return "Mix"
    return cat


def jump_list_for(client: Client):
    """item/list 信封 jump_list：官方形态为列表（Web 以 ?? [] 兜底、T4 下钻
    返回真实 trail 列表）。手机端严格模型对 null 整页解析失败的风险高于
    TV/Web，故手机端下发空数组，其余端保持既有 null 不回归。"""
    return [] if getattr(client, "is_mobile", False) else None


# --------------------------------------------------------------- 出口规整

# TV(Flutter) 列表模型真实接受的本地库卡片字段集合（白名单）。
# 多余字段（如 can_play/genres/poster_width/poster_height 等）或取值形态不符，
# 都可能导致整页 fromJson 失败。任何来源的列表卡片（榜单/海量/独立库/加固专区/搜索）
# 在 TV 端都统一过这一层，杜绝“某个出口漏规整 → TV 无法播放”。
TV_CARD_KEEP = (
    "guid", "video_guid", "lan", "imdb_id", "trim_id", "tv_title",
    "parent_guid", "parent_title", "title", "type", "poster",
    "posters", "backdrops", "poster_width", "poster_height", "genres",
    "is_favorite", "watched", "watched_ts", "vote_average", "media_stream",
    "release_date", "season_number", "episode_number", "air_date",
    "number_of_seasons", "number_of_episodes",
    "local_number_of_seasons", "local_number_of_episodes", "status",
    "overview", "ancestor_guid", "ancestor_name", "ancestor_category",
    "ts", "duration", "single_child_guid", "file_name", "path", "runtime",
    # TV 选集/Episode 节点额外需要的身份字段
    "media_guid", "audio_guid", "subtitle_guid", "is_watched", "logos",
    # 可播放判定必需：缺失会导致 TV/盒子把二级线路卡当不可播、整页“加载失败”
    "can_play", "play_item_guid", "play_error",
    # 季级片头/片尾配置（虚拟库集卡与 play/info 保持同一份标记）
    "play_config",
)


def _strict_date(v) -> str:
    """规整成 TV 严格模型能解析的 yyyy-MM-dd；无法识别一律返回空串。

    资源站常见脏值 '0'/''/'null'/纯年份/'yyyy-MM'，此前只补 4 位年份，'0' 原样
    下发会让 TV(Flutter) DateTime 解析抛异常，导致整页卡片空白。
    """
    s = str(v if v is not None else "").strip()
    if not s or s.lower() in ("0", "none", "null", "-", "nan"):
        return ""
    m = re.fullmatch(r"(\d{4})(?:-(\d{1,2})(?:-(\d{1,2}))?)?", s)
    try:
        if m:
            return date(int(m[1]), int(m[2] or 1), int(m[3] or 1)).isoformat()
        if re.match(r"^\d{4}-\d{2}-\d{2}[T ]", s):
            return datetime.fromisoformat(s.replace("Z", "+00:00")).date().isoformat()
    except (TypeError, ValueError):
        return ""
    return ""


def _strict_vote(v) -> str:
    """官方卡片契约 vote_average 是字符串（Web 端 schema: string, default "0"；
    1.4.74 及以前全部卡片亦为字符串）。1.4.76 为修 Web NaN 改成 float 后，
    iOS/TV Flutter 严格模型整页 fromJson 失败：热门库网络异常、搜索无结果，
    服务端却 HTTP 200 且有数据（2026-12-23 真机实证）。严格端一律回字符串，
    Web 保持 float 不受影响。"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return "0"
    if f != f or f in (float("inf"), float("-inf")) or f <= 0:
        return "0"
    return f"{f:.1f}"


def _strict_genres(v) -> list:
    """官方 genres 是整型 ID 数组；字符串标签（豆瓣 tags/类型名）必须剥离，
    但键本身要保留为空数组，缺键在严格模型里同样可能整页失败。"""
    if not isinstance(v, list):
        return []
    return [x for x in v if isinstance(x, int) and not isinstance(x, bool)]


def normalize_card(row: dict, client: Client) -> dict:
    """按端规整“媒体库/搜索列表卡片”。

    仅对 TV/iOS 严格模型做白名单裁剪 + 枚举/日期规整；其它端原样返回（它们更宽松，
    额外字段无害，裁剪反而会丢信息）。对单条与列表都安全（不修改入参）。
    """
    if not isinstance(row, dict):
        return row
    if getattr(client, "is_mobile", False):
        # 1.4.88 最后对照：手机端卡片整体回退 1.4.74 宽松形态（Jan 确认
        # 当时能用）。1.4.74 手机端不做白名单裁剪/枚举/日期规整，字段
        # 集合与类型原样下发；唯一与当前构造器的差异是 vote_average
        # 当时为字符串（1.4.76 改 float），故仅把评分回字符串，其余
        # genres/status/release_date 等一律按 1.4.74 原样。TV 严格
        # 规整与 Web float 均不变。
        if "vote_average" not in row:
            return row
        out = dict(row)
        out["vote_average"] = _strict_vote(row.get("vote_average"))
        return out
    if not client.strict_card:
        return row
    out = {k: row[k] for k in TV_CARD_KEEP if k in row}
    out["status"] = "1"
    out["vote_average"] = _strict_vote(row.get("vote_average"))
    out["genres"] = _strict_genres(row.get("genres"))
    # 官方 schema 中 posters/backdrops/poster_width/poster_height 为带默认值的
    # 必备键；榜单/搜索卡构造时只有 poster，严格端补齐同值/0，不缺键。
    out.setdefault("poster", "")
    out.setdefault("posters", out.get("poster") or "")
    out.setdefault("backdrops", out.get("poster") or "")
    out.setdefault("poster_width", 0)
    out.setdefault("poster_height", 0)
    # 仅在原卡确实带日期键时才输出（补成完整日期）；缺键给空串而非字符串 "None"，
    # 否则比缺键更易触发严格模型解析失败。
    if "release_date" in row:
        out["release_date"] = _strict_date(row.get("release_date"))
    else:
        out["release_date"] = ""
    if "air_date" in row:
        out["air_date"] = _strict_date(row.get("air_date"))
    else:
        out["air_date"] = ""
    # 列表模型必需的身份/占位键缺失时补齐，不依赖每个构造器自觉。
    out.setdefault("path", "")
    out.setdefault("runtime", 0)
    # 播放三要素补默认值：TV 严格模型需 can_play/play_item_guid/play_error 形态合法
    out.setdefault("play_error", "")
    if "can_play" not in out:
        out["can_play"] = 1 if out.get("play_item_guid") else None
    if not out.get("video_guid") and out.get("guid"):
        from store import video_guid as _vg
        out["video_guid"] = _vg(out["guid"])
    return out


def normalize_cards(rows, client: Client):
    """批量规整列表卡片；Web/未知端零拷贝原样返回，手机端仅评分回字符串。"""
    if not rows or not (client.strict_card or getattr(client, "is_mobile", False)):
        return rows
    return [normalize_card(r, client) for r in rows]


# 详情/播放 info 里需要补成完整日期的日期键（与列表模型同一种严格日期解析）。
_DATE_KEYS = ("release_date", "air_date")


def normalize_detail(obj, client: Client):
    """按端规整“详情/播放 info 单对象”。

    与列表卡不同：详情模型依赖 can_play/play_item_guid/play_error/posters 等大量字段
    才能进入播放页，故这里【绝不裁剪字段】，只把 TV 严格端会解析失败的形态归一：
      * 年份/日期/空值 -> 合法 yyyy-MM-dd 或空串，状态与列表枚举一致。
      * 递归处理内嵌的 item / Episode / Season 对象与列表。
    Web 原样返回；原生端（iOS/Android/TV/鸿蒙）只归一日期/status/vote/genres。
    返回新对象，不修改入参。
    """
    if not isinstance(obj, dict):
        return obj
    # 固定线路的标记按基础季 guid 持久化、换线共享；下发时则必须使用该播放项
    # 实际暴露的 line-season guid。否则当前集能按数值跳过，但客户端连播/重进时
    # 会按 parent_guid 查找，因 play_config.guid 不一致而显示为未设置。
    parent_guid = obj.get("parent_guid")
    play_config = obj.get("play_config")
    if parent_guid and isinstance(play_config, dict) \
            and play_config.get("guid") != parent_guid:
        obj = dict(obj)
        obj["play_config"] = dict(play_config, guid=parent_guid)
    if getattr(client, "is_mobile", False):
        # 1.4.88：手机端详情同列表卡回退 1.4.74 形态——不规整日期/
        # status/genres，仅 vote_average 回字符串（递归内嵌对象）。
        def _vote_only(o):
            if isinstance(o, dict):
                return {k: (_strict_vote(v) if k == "vote_average"
                            else _vote_only(v)) for k, v in o.items()}
            if isinstance(o, list):
                return [_vote_only(v) for v in o]
            return o
        return _vote_only(obj)
    if not client.strict_card:
        return obj

    def _norm(o):
        if isinstance(o, dict):
            x = {}
            for k, v in o.items():
                if k in _DATE_KEYS:
                    x[k] = _strict_date(v)
                elif k == "status":
                    x[k] = "1"
                elif k == "vote_average":
                    x[k] = _strict_vote(v)
                elif k == "genres":
                    x[k] = _strict_genres(v)
                else:
                    x[k] = _norm(v)
            return x
        if isinstance(o, list):
            return [_norm(v) for v in o]
        return o

    return _norm(obj)

