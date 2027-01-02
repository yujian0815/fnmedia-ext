#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""懂片帝（dongpian.ai）驱动：AI 找片站点的搜索 / 目录 / 播放接口。

站点配置示例（sites/dongpian.json）::

    {"id": "dongpian", "driver": "dongpian",
     "base": "https://www.dongpian.ai", "prefer": "hls"}

接口来自 MyDouyin 内置 dongpian 插件的公开网页 API（Apache-2.0 参考实现）：
  GET  /v1/browse/catalog?q=&page=&limit=&query_mode=fast_v3&search_fields=all
  GET  /v1/catalog/{variant_id}/detail
  GET  /v1/catalog/{variant_id}/episodes?limit=&offset=&fallback=default
  GET  /v1/playback/resolve/{episode_token}?view=compact
  POST /v1/playback/resolve-line?view=compact  {"ticket": "..."}

签名：canonical = METHOD\\n<path?query>\\n<timestamp-ms>\\n<nonce>，
x-ai-movie-signature = HMAC-SHA256(secret, canonical)。默认 secret 失效
（401 invalid_request_signature）时从站点首页的 JS bundle 里重新抓取。

线路策略（站点配置可覆盖）：
  prefer = "hls"      默认。尽量选 HLS 线（fnmedia Web 的 hls.js 不播渐进 MP4），
                      优先 prefer_providers，再官方 ticket（权重降序），最后直连线；
                      找不到 HLS 才回退 MP4。
  prefer = "official" 官方 ticket 优先（MyDouyin 默认，App/TV 质量优先）。
  prefer = "direct"   直连 m3u8 优先。
  avoid_4k = true     默认跳过 4K 线（HEVC/带宽，Web 兼容性差）；设 false 放开。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .. import imgdecode
from ..errors import DriverError
from ..models import Category, Episode, MediaCard, MediaDetail, Page
from ..urlutil import ascii_url

DEFAULT_BASE = "https://www.dongpian.ai"
DEFAULT_SITE_HOST = "www.dongpian.ai"
DEFAULT_SECRET = "8b9a908a05eac640e1ee06f52acaa741bfe4ba9e004eeffdbeb635e532e06666"
SESSION_COOKIE_NAME = "ai_movie_session"
CLIENT_NAME = "movie-search-frontend"
CLIENT_VERSION = "1.0.0"
PROTOCOL_VERSION = "2026-07-05.library-v2.playback-v1"
AI_MODEL = "yingji/movie-agent"
DEFAULT_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

EPISODE_BATCH = 48
EPISODE_CACHE_TTL = 300.0
MAX_EPISODES = 2000
LINE_CACHE_TTL = 180.0
TICKET_CACHE_TTL = 45.0
RESOLVE_COOLDOWN_SEC = 60.0
RATE_LIMIT_RETRIES = 2
RATE_LIMIT_DELAY = 0.6

KIND_LABELS = {
    "movie": "电影",
    "series": "剧集",
    "anime": "动漫",
    "variety": "综艺",
    "short_drama": "短剧",
}
DEFAULT_CATEGORIES = (
    ("movie", "电影"),
    ("series", "剧集"),
    ("anime", "动漫"),
    ("variety", "综艺"),
    ("short_drama", "短剧"),
)

_HEX_SECRET_RE = re.compile(r'["\']([0-9a-f]{64,68})["\']')
_BUNDLE_JS_RES = (
    re.compile(r'(?:src|href)=["\']([^"\']*movie-card-runtime-[^"\']*\.js[^"\']*)["\']', re.I),
    re.compile(r'(?:src|href)=["\']([^"\']*assets/[^"\']+\.js[^"\']*)["\']', re.I),
)
_EPISODES_RE = re.compile(r"(\d+)\s*集")
_STRONG_PROMPT_CUES = ("找", "推荐", "类似", "想看", "有没有", "适合", "求", "一部",
                       "主角", "剧情", "穿越", "重生", "逆袭", "复仇", "打脸", "修仙",
                       "仙侠", "赘婿", "神医", "战神", "甜宠", "虐恋", "高分", "好看",
                       "爽", "爽感", "治愈", "悬疑", "反转", "高智商", "烧脑", "搞笑",
                       "帮我", "来点", "有什么", "哪些")
_GENRE_PROMPT_CUES = ("电影", "电视剧", "短剧", "网剧", "动漫", "动画", "番剧", "国漫",
                      "日漫", "综艺", "纪录片", "韩剧", "美剧", "日剧", "港片", "年代", "犯罪", "刑侦",
                      "科幻", "恐怖", "惊悚", "古装", "奇幻", "动作", "喜剧", "爱情",
                      "战争", "灾难", "冒险", "武侠", "家庭", "音乐", "歌舞")
_GENRE_SUFFIXES = ("片", "剧", "电影", "电视剧", "短剧", "动漫", "综艺", "纪录片")
_SEASON_MARK_RE = re.compile(
    r"第\s*[0-9一二三四五六七八九十]+\s*[季集]|\bseason\s*\d+\b|\bs\d{1,2}(?:e\d{1,2})?\b",
    re.IGNORECASE)

_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_SYSTEM_OPENER = urllib.request.build_opener()


def _session_path(site_id: str) -> Path:
    """会话 cookie 只落本机状态目录，不写回站点配置或日志。"""
    root = (os.environ.get("HGE_SESSION_DIR", "").strip()
            or os.environ.get("HGE_STATE_DIR", "").strip())
    base = Path(root) if root else Path(__file__).resolve().parents[2] / ".state"
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", site_id or "site")
    return base / f"dongpian-session-{safe}.json"


def _is_all_repeat_hex(text: str) -> bool:
    return not text or all(ch == text[0] for ch in text)


def extract_hmac_secret_from_bundle(js: str) -> str:
    """与 MyDouyin 插件一致：在运行时 bundle 里找 x-ai-movie-signature 附近的 secret。"""
    if not js:
        return ""
    idx = js.find("x-ai-movie-signature")
    if idx >= 0:
        chunk = js[max(0, idx - 512): min(len(js), idx + 1024)]
        match = _HEX_SECRET_RE.search(chunk)
        if match and not _is_all_repeat_hex(match.group(1)):
            return match.group(1)
    for match in _HEX_SECRET_RE.finditer(js):
        if not _is_all_repeat_hex(match.group(1)):
            return match.group(1)
    return ""


def _text(value) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value).strip()
    return ""


def _first(*values) -> str:
    for value in values:
        got = _text(value)
        if got:
            return got
    return ""


def _int(value, default: int = 0) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


_KIND_TERMS = (
    ("short_drama", ("短剧", "爽剧", "微短剧")),
    ("movie", ("电影", "影片", "大片", "院线")),
    ("series", ("电视剧", "剧集", "连续剧", "美剧", "韩剧", "日剧", "港剧", "台剧", "国产剧", "网剧")),
    ("anime", ("动漫", "动画", "番剧", "国漫", "日漫")),
    ("variety", ("综艺", "真人秀")),
    ("documentary", ("纪录片",)),
)
_HARD_INTENT_TERMS = (
    "穿越", "重生", "逆袭", "复仇", "打脸", "修仙", "仙侠", "赘婿", "神医", "战神",
    "甜宠", "虐恋", "悬疑", "反转", "高智商", "烧脑", "犯罪", "刑侦", "科幻", "恐怖",
    "惊悚", "奇幻", "古装", "动作", "喜剧", "爱情", "战争", "灾难", "冒险", "武侠",
    "青春", "校园", "职场", "家庭", "音乐", "歌舞", "动画", "动漫", "综艺", "纪录片",
    "真人秀",
)
_SOFT_INTENT_TERMS = (
    "高分", "好看", "精彩", "爽感", "爽", "治愈", "轻松", "搞笑", "感动", "深刻",
    "经典", "热门", "冷门", "新片", "大片", "主角", "故事", "剧情", "紧凑",
)
_INTENT_SYNONYMS = (
    ("搞笑", "喜剧"),
    ("爽感", "爽"),
    ("高智商", "悬疑"),
    ("烧脑", "悬疑"),
)
_NEGATION_CUES = ("不要", "不想看", "不想要", "别看", "不要看", "排除", "避开",
                  "拒绝", "除了", "不含")
_YEAR_TOKEN_RE = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")
_DECADE_RE = re.compile(r"(?<!\d)(\d{2})\s*年代")
_ANSWER_BOOK_RE = re.compile(r"《([^》]{1,120})》")
_NO_MATCH_RE = re.compile(
    r"没有找到|未找到|没有足够|暂无|无匹配|没有合适|找不到|没有符合|无法找到")
_TITLE_STRIP_RE = re.compile(r"[\s·:：,，.。!！?？、\-—_/\\()（）《》]+")


def _season_entries(wire: dict, default_variant: str = "") -> list[dict]:
    """从详情/列表的 seasons 或 variants 提取可播放季（供多季线路展示）。"""
    raw = wire.get("seasons") if isinstance(wire.get("seasons"), list) else []
    if not raw and isinstance(wire.get("variants"), list):
        raw = wire.get("variants")
    entries = []
    seen = set()
    order = 0
    for season in raw:
        if not isinstance(season, dict):
            continue
        vid = _first(season.get("variant_id"), season.get("id"), season.get("selected_variant_id"))
        if not vid or vid in seen:
            continue
        if season.get("has_playback") is False:
            continue
        count = _int(season.get("available_episode_count"), 0)
        if count <= 0:
            count = _int(season.get("episode_count"), 0)
        if count <= 0:
            continue
        label = _first(season.get("season_label"), season.get("title"))
        number = _int(season.get("season_number"), 0)
        if not label and number > 0:
            label = "第%d季" % number
        label = label or ("第%d季" % (len(entries) + 1))
        seen.add(vid)
        entries.append({"variant_id": vid, "label": label[:24],
                        "count": count, "order": number or len(entries) + 1,
                        "raw_order": order})
        order += 1
    entries.sort(key=lambda item: (item["order"], item["raw_order"]))
    for item in entries:
        item.pop("order", None)
        item.pop("raw_order", None)
    return entries


def _card_value(card, key, default=""):
    if isinstance(card, dict):
        return card.get(key, default)
    return getattr(card, key, default)


def _card_extra(card) -> dict:
    extra = _card_value(card, "extra", {})
    return extra if isinstance(extra, dict) else {}


def _term_negated(term: str, prompt: str) -> bool:
    """该词是否被最近一个否定短语修饰；遇到句读/「的」/转折/「想要」等边界截断。"""
    if not term:
        return False
    boundary = re.compile(
        r"[，,。；;!！?？\n]|的|但是|但|不过|然而|而是|并且|而且|(?<!不)要|(?<!不)想看")
    for match in re.finditer(re.escape(term), prompt):
        prefix = prompt[:match.start()]
        segment = boundary.split(prefix)[-1]
        if any(cue in segment for cue in _NEGATION_CUES):
            return True
    return False


def _prompt_years(prompt: str) -> set[int]:
    years: set[int] = set()
    for match in _YEAR_TOKEN_RE.finditer(prompt or ""):
        try:
            years.add(int(match.group(1)))
        except ValueError:
            pass
    for match in _DECADE_RE.finditer(prompt or ""):
        try:
            two = int(match.group(1))
        except ValueError:
            continue
        start = 1900 + two if two >= 30 else 2000 + two
        years.update(range(start, start + 10))
    now = time.localtime().tm_year
    if "今年" in prompt:
        years.add(now)
    if "去年" in prompt:
        years.add(now - 1)
    if "前年" in prompt:
        years.add(now - 2)
    if "明年" in prompt:
        years.add(now + 1)
    span_marks = ((1, "1", "一"), (2, "2", "二"), (3, "3", "三"), (5, "5", "五"))
    for span, digit, chinese in span_marks:
        if any(mark in prompt for mark in (
                "近%d年" % span, "最近%d年" % span,
                "近%s年" % chinese, "最近%s年" % chinese)):
            years.update(range(now - span + 1, now + 1))
    return years


def _prompt_intents(prompt: str):
    clean = _text(prompt)
    excluded = set()
    kinds = set()
    for kind, terms in _KIND_TERMS:
        for term in terms:
            if term not in clean:
                continue
            if _term_negated(term, clean):
                excluded.add(term)
            else:
                kinds.add(kind)
    if not kinds and clean.endswith("片") and "纪录片" not in clean:
        if not _term_negated("片", clean):
            kinds.add("movie")
    if not kinds and clean.endswith("剧") and clean not in (
            "喜剧", "悲剧", "歌剧", "音乐剧", "舞剧"):
        if not _term_negated("剧", clean):
            kinds.add("series")
    hard_set = {term for term in _HARD_INTENT_TERMS
                if term in clean and not _term_negated(term, clean)}
    for cue, canonical in _INTENT_SYNONYMS:
        if cue in clean:
            if _term_negated(cue, clean):
                excluded.add(canonical)
            else:
                hard_set.add(canonical)
    for term in _HARD_INTENT_TERMS:
        if term in clean and _term_negated(term, clean):
            excluded.add(term)
    hard = [term for term in _HARD_INTENT_TERMS
            if term in hard_set and term not in excluded]
    hard.extend(sorted(t for t in hard_set if t not in hard and t not in excluded))
    soft = [term for term in _SOFT_INTENT_TERMS if term in clean]
    return kinds, hard, soft, excluded, _prompt_years(clean)


def _kind_match(card, kinds: set) -> bool:
    if not kinds:
        return True
    kind = str(_card_extra(card).get("content_kind") or "").lower()
    type_name = str(_card_value(card, "type_name") or "")
    if "movie" in kinds and (kind == "movie" or "电影" in type_name):
        return True
    if "series" in kinds and (kind == "series" or "电视剧" in type_name or "剧集" in type_name):
        return True
    if "short_drama" in kinds and kind == "short_drama":
        return True
    if "anime" in kinds and (kind == "anime" or "动漫" in type_name or "动画" in type_name
                             or "番剧" in type_name or "国漫" in type_name or "日漫" in type_name):
        return True
    if "variety" in kinds and (kind == "variety" or "综艺" in type_name):
        return True
    if "documentary" in kinds and (kind == "documentary" or "纪录片" in type_name):
        return True
    return False


def _card_text(card) -> str:
    return " ".join(str(_card_value(card, key, "") or "") for key in
                    ("title", "type_name", "intro"))


def _card_year(card) -> int:
    value = _first(_card_value(card, "year", ""),
                   _card_extra(card).get("year"))
    match = re.search(r"(?:19|20)\d{2}", value)
    return _int(match.group(0), 0) if match else 0


def _card_matches_intents(card, intents) -> bool:
    kinds, hard, soft, excluded, years = intents
    text = _card_text(card)
    if excluded and any(term in text for term in excluded):
        return False
    if years and _card_year(card) not in years:
        return False
    if kinds and not _kind_match(card, kinds):
        return False
    if hard and not any(term in text for term in hard):
        return False
    return True


def _card_intent_score(card, intents) -> int:
    kinds, hard, soft, _excluded, _years = intents
    text = _card_text(card)
    score = sum(2 for term in hard if term in text)
    score += sum(1 for term in soft if term in text)
    if kinds and _kind_match(card, kinds):
        score += 1
    return score


def _filter_prompt_cards(prompt: str, cards, limit: int = 8) -> list:
    cards = list(cards or [])
    intents = _prompt_intents(prompt)
    kinds, hard, _soft, excluded, years = intents
    if not kinds and not hard and not excluded and not years:
        return cards[:limit]
    ranked = [(_card_intent_score(card, intents), i, card)
              for i, card in enumerate(cards)
              if _card_matches_intents(card, intents)]
    ranked.sort(key=lambda row: (-row[0], row[1]))
    return [row[2] for row in ranked[:limit]]


def _title_key(value) -> str:
    return _TITLE_STRIP_RE.sub("", str(value or "")).casefold()


def _answer_mentioned(cards: list, answer: str) -> list[int]:
    if not answer:
        return []
    found: list[int] = []
    for raw in _ANSWER_BOOK_RE.findall(answer):
        key = _title_key(raw)
        if not key:
            continue
        for index, card in enumerate(cards):
            card_key = _title_key(_card_value(card, "title"))
            if card_key and (card_key == key or card_key in key or key in card_key):
                if index not in found:
                    found.append(index)
                break
    if found:
        return found
    answer_key = _title_key(answer)
    for index, card in enumerate(cards):
        card_key = _title_key(_card_value(card, "title"))
        if len(card_key) >= 3 and card_key in answer_key:
            found.append(index)
    return found


def _rank_ai_cards(prompt: str, cards, answer: str = "", limit: int = 8) -> list:
    """AI 找片结果排序/过滤：优先保留回答中点名的作品，没有点名则按意图过滤。"""
    cards = list(cards or [])
    answer = str(answer or "")
    mentioned = _answer_mentioned(cards, answer)
    if mentioned:
        intents = _prompt_intents(prompt)
        years = intents[4]
        if years:
            mentioned = [index for index in mentioned
                         if _card_year(cards[index]) in years]
        if mentioned:
            return [cards[index] for index in mentioned]
    if answer and _NO_MATCH_RE.search(answer):
        return []
    return _filter_prompt_cards(prompt, cards, limit=limit)


class DongpianSite:
    """一个懂片帝站点（dongpian.ai 的 /v1 网页 API）。"""

    protocol = "dongpian"
    poster_needs_proxy = True
    #: 输出统一走 .m3u8 入口；MP4 由服务端 302 回退真实地址。
    stream_suffix = ".m3u8"
    #: 懂片帝的线路横跨字节、wikjdd 与多家第三方 CDN；默认放行，
    #: 精确域名由 sites/dongpian.json 的 media_origin_suffixes 与 verify 维护。
    media_cross_origin = True
    media_origin_suffixes = ()

    def __init__(self, site_id: str, conf: dict):
        self.site_id = site_id
        self.conf = conf
        self.name = conf.get("name", site_id)
        self.base = str(conf.get("base") or DEFAULT_BASE).rstrip("/")
        if not self.base.startswith(("http://", "https://")):
            raise DriverError("懂片帝站点缺少有效的 base 地址")
        self.site_host = str(conf.get("site_host") or DEFAULT_SITE_HOST)
        self.timeout = float(conf.get("timeout", 20))
        try:
            self.page_size = max(1, min(int(conf.get("page_size", 24)), 60))
        except (TypeError, ValueError):
            self.page_size = 24
        try:
            self.max_episodes = max(1, min(int(conf.get("max_episodes", MAX_EPISODES)),
                                              MAX_EPISODES))
        except (TypeError, ValueError):
            self.max_episodes = MAX_EPISODES
        self.user_agent = str(conf.get("user_agent") or DEFAULT_UA)
        self.secret = str(conf.get("secret") or DEFAULT_SECRET)
        self._session_lock = threading.Lock()
        self._session_path = _session_path(self.site_id)
        self._session = self._load_session()
        self._anonymous_id = str(self._session.get("anonymous_id") or "")
        self.cookie = str(conf.get("cookie") or self._session.get("cookie") or "").strip()
        self.prefer = str(conf.get("prefer") or "hls").strip().lower()
        self.avoid_4k = bool(conf.get("avoid_4k", True))
        self.prefer_providers = [
            str(x).strip().lower() for x in (conf.get("prefer_providers") or []) if str(x).strip()
        ]
        self.home_sort = str(conf.get("home_sort") or "trending")
        self.home_window = str(conf.get("home_window") or "week")
        self.max_ticket_tries = _int(conf.get("max_ticket_tries"), 3) or 3
        self.resolve_timeout = max(1.5, min(12.0, float(
            conf.get("resolve_timeout", 4.0) or 4.0)))
        self.rate_limit_retries = max(0, min(4, _int(
            conf.get("rate_limit_retries"), RATE_LIMIT_RETRIES)))
        self.rate_limit_delay = max(0.0, min(5.0, float(
            conf.get("rate_limit_delay", RATE_LIMIT_DELAY) or RATE_LIMIT_DELAY)))
        self.ai_timeout = float(conf.get("ai_timeout", 30))

        self._secret_lock = threading.Lock()
        self._ep_lock = threading.Lock()
        self._ep_cache: dict[str, tuple[float, list[Episode]]] = {}
        self._line_lock = threading.Lock()
        self._line_cache: dict[tuple[str, str], tuple[float, list[dict]]] = {}
        self._ticket_lock = threading.Lock()
        self._ticket_cache: dict[str, tuple[float, dict]] = {}
        self._resolve_blocked_until = 0.0
        self._ai_lock = threading.Lock()
        self._ai_cache: dict[str, tuple[float, dict]] = {}
        self._qr_lock = threading.Lock()
        self._qr: dict | None = None
        self._static_cats = [
            Category(str(c.get("id")), str(c.get("name") or c.get("id")))
            for c in (conf.get("categories") or []) if isinstance(c, dict) and c.get("id")
        ]

    # ---- 账号/会话 ----
    def _load_session(self) -> dict:
        try:
            data = json.loads(self._session_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:  # noqa: BLE001 - 缺失/损坏都按未登录处理
            return {}

    def _persist_session(self) -> None:
        with self._session_lock:
            try:
                self._session_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self._session_path.with_suffix(".tmp")
                tmp.write_text(json.dumps({
                    "cookie": self.cookie,
                    "anonymous_id": self._anonymous_id,
                    "updated_at": int(time.time()),
                }, ensure_ascii=False), encoding="utf-8")
                os.chmod(tmp, 0o600)
                os.replace(tmp, self._session_path)
                self._session = {"cookie": self.cookie,
                                 "anonymous_id": self._anonymous_id}
            except Exception:  # noqa: BLE001 - 会话落盘失败不影响本次请求
                pass

    def _set_cookie(self, cookie: str) -> None:
        cookie = (cookie or "").strip()
        if cookie:
            self.cookie = cookie
            self._persist_session()

    def _clear_cookie(self) -> None:
        self.cookie = ""
        self._persist_session()

    @staticmethod
    def _cookie_from_headers(response) -> str:
        try:
            values = response.headers.get_all("Set-Cookie") or []
        except Exception:  # noqa: BLE001
            return ""
        found = ""
        for raw in values:
            match = re.search(
                r"(?:^|[;,]\s*)%s=([^;,\s]+)" % re.escape(SESSION_COOKIE_NAME),
                str(raw or ""))
            if match:
                found = "%s=%s" % (SESSION_COOKIE_NAME, match.group(1))
        return found

    @staticmethod
    def _cookies_from_headers(response) -> dict:
        try:
            values = response.headers.get_all("Set-Cookie") or []
        except Exception:  # noqa: BLE001
            return {}
        out = {}
        for raw in values:
            first = str(raw or "").split(";", 1)[0].strip()
            if "=" not in first:
                continue
            name, value = first.split("=", 1)
            name = name.strip()
            if name:
                out[name] = value.strip()
        return out

    def _session_request(self, method: str, path: str, payload=None, *,
                         include_cookie: bool = True):
        """带签名的账号请求；捕获并持久化站点下发的会话 cookie。"""
        body = None
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"User-Agent": self.user_agent, "Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if include_cookie and self.cookie:
            headers["Cookie"] = self.cookie
        refreshed = False
        while True:
            request_headers = dict(headers)
            request_headers.update(self._sign_headers(
                method, path, self.secret, body is not None))
            response = self._open(method, self.base + path, request_headers,
                                  body, self.timeout)
            cookie = self._cookie_from_headers(response)
            status, raw = self._read_response(response)
            text = raw.decode("utf-8", "replace")
            if cookie:
                self._set_cookie(cookie)
            if (status == 401 and "invalid_request_signature" in text
                    and not refreshed):
                self._refresh_secret(self.secret)
                refreshed = True
                continue
            return status, raw, text

    @staticmethod
    def _json_text(raw: bytes) -> dict:
        try:
            data = json.loads(raw.decode("utf-8", "replace") or "{}")
        except Exception:  # noqa: BLE001
            return {}
        return data if isinstance(data, dict) else {}

    def _ensure_guest(self) -> None:
        self._anonymous_id = self._anonymous_id or ("web_" + secrets.token_hex(16))
        status, raw, text = self._session_request(
            "POST", "/v1/users/anonymous",
            {"anonymous_id": self._anonymous_id}, include_cookie=False)
        if status not in (200, 201, 204):
            raise DriverError("懂片帝创建访客会话失败："
                              + self._describe_error(status, text))
        data = self._json_text(raw)
        token = _first(data.get("session_token"), data.get("token"))
        if token and not self.cookie:
            self._set_cookie("%s=%s" % (SESSION_COOKIE_NAME, token))
        if not self.cookie:
            raise DriverError("懂片帝未返回访客会话")
        self._persist_session()

    def ensure_session(self) -> None:
        if not self.cookie:
            self._ensure_guest()

    def _me(self) -> dict:
        self.ensure_session()
        status, raw, text = self._session_request("GET", "/v1/users/me")
        if status == 401 and self.cookie:
            self._clear_cookie()
            self._ensure_guest()
            status, raw, text = self._session_request("GET", "/v1/users/me")
        if not (200 <= status < 300):
            raise DriverError("懂片帝账号状态读取失败："
                              + self._describe_error(status, text))
        return self._json_text(raw)

    def _quota(self) -> dict:
        status, raw, text = self._session_request(
            "GET", "/v1/users/me/quota?view=summary")
        if status == 401 and self.cookie:
            self._clear_cookie()
            self._ensure_guest()
            status, raw, text = self._session_request(
                "GET", "/v1/users/me/quota?view=summary")
        if not (200 <= status < 300):
            raise DriverError("懂片帝额度读取失败："
                              + self._describe_error(status, text))
        return self._json_text(raw)

    def auth_status(self) -> dict:
        me = self._me()
        quota = self._quota()
        authenticated = bool(me.get("authenticated"))
        return {
            "site": self.site_id,
            "authenticated": authenticated,
            "guest": not authenticated,
            "role": str(quota.get("role") or ("member" if authenticated else "guest")),
            "user_id": str(me.get("id") or quota.get("user_id") or ""),
            "display_name": str(me.get("display_name") or ""),
            "level": quota.get("level"),
            "level_title": str(quota.get("level_title") or ""),
            "quota": {key: quota.get(key) for key in (
                "used_tokens", "reserved_tokens", "base_limit_tokens",
                "bonus_tokens", "limit_tokens", "remaining_tokens",
                "reset_at", "usage_date", "role", "authenticated")},
        }

    def login(self, account: str, password: str) -> dict:
        account = _text(account)
        password = str(password or "")
        if not account or not password:
            raise DriverError("请输入懂片帝账号和密码")
        status, raw, text = self._session_request(
            "POST", "/v1/users/password/login",
            {"account": account, "password": password},
            include_cookie=False)
        if not (200 <= status < 300):
            raise DriverError("懂片帝登录失败："
                              + self._account_error(status, text))
        data = self._json_text(raw)
        token = _first(data.get("session_token"), data.get("token"))
        if token and not self.cookie:
            self._set_cookie("%s=%s" % (SESSION_COOKIE_NAME, token))
        if not self.cookie:
            raise DriverError("懂片帝登录成功但未收到会话")
        self._persist_session()
        return self.auth_status()

    def captcha(self) -> dict:
        status, raw, text = self._session_request(
            "POST", "/v1/users/captcha", {}, include_cookie=False)
        if not (200 <= status < 300):
            raise DriverError("懂片帝验证码获取失败："
                              + self._account_error(status, text))
        data = self._json_text(raw)
        challenge_id = _first(data.get("challenge_id"))
        image_svg = _first(data.get("image_svg"))
        if not challenge_id or not image_svg:
            raise DriverError("懂片帝验证码响应缺少 challenge_id/image_svg")
        return {"challenge_id": challenge_id, "image_svg": image_svg,
                "expires_at": _first(data.get("expires_at"))}

    def register(self, account: str, password: str, captcha_id: str,
                 captcha_answer: str, invite_code: str = "") -> dict:
        account = _text(account)
        password = str(password or "")
        challenge_id = _text(captcha_id)
        answer = _text(captcha_answer)
        invite = _text(invite_code)
        if not account or not password:
            raise DriverError("请输入官方注册账号和密码")
        if not challenge_id or not answer:
            raise DriverError("请填写官方验证码")
        payload = {
            "account": account, "password": password,
            "captcha": {"challenge_id": challenge_id, "answer": answer},
        }
        if invite:
            payload["invite_code"] = invite
        status, raw, text = self._session_request(
            "POST", "/v1/users/password/register", payload,
            include_cookie=False)
        if not (200 <= status < 300):
            raise DriverError("懂片帝注册失败："
                              + self._account_error(status, text))
        data = self._json_text(raw)
        token = _first(data.get("session_token"), data.get("token"))
        if token and not self.cookie:
            self._set_cookie("%s=%s" % (SESSION_COOKIE_NAME, token))
        if not self.cookie:
            raise DriverError("懂片帝注册成功但未收到会话，请用新账号登录")
        self._persist_session()
        return self.auth_status()

    def invite_summary(self) -> dict:
        status, raw, text = self._session_request(
            "GET", "/v1/users/me/invite")
        if not (200 <= status < 300):
            raise DriverError("懂片帝邀请信息获取失败："
                              + self._describe_error(status, text))
        return self._json_text(raw)

    def invite_progress(self) -> dict:
        status, raw, text = self._session_request(
            "GET", "/v1/users/me/invite/progress")
        if status in (401, 403):
            return {}
        if not (200 <= status < 300):
            raise DriverError("懂片帝邀请进度获取失败："
                              + self._describe_error(status, text))
        return self._json_text(raw)

    def import_cookie(self, raw: str) -> dict:
        raw = _text(raw)
        if raw.lower().startswith("cookie:"):
            raw = raw[7:].strip()
        if not raw or any(ch in raw for ch in "\r\n"):
            raise DriverError("Cookie 为空或包含换行")
        token = ""
        if raw.startswith(SESSION_COOKIE_NAME + "=") or ";" in raw:
            for part in raw.split(";"):
                part = part.strip()
                if part.startswith(SESSION_COOKIE_NAME + "="):
                    token = part.split("=", 1)[1].strip().strip('"\'')
                    break
        elif "=" not in raw:
            token = raw.strip().strip('"\'')
        if not token:
            raise DriverError("Cookie 中缺少 %s" % SESSION_COOKIE_NAME)
        self._set_cookie("%s=%s" % (SESSION_COOKIE_NAME, token))
        try:
            return self.auth_status()
        except DriverError:
            self._clear_cookie()
            raise

    def logout(self) -> dict:
        if self.cookie:
            try:
                self._session_request("POST", "/v1/users/logout", {})
            except DriverError:
                pass
        self._anonymous_id = ""
        self._clear_cookie()
        return self.auth_status()

    # ---- 官方 APP 扫码登录 ----
    def _qr_http(self, payload: dict, browser_cookie: str = ""):
        path = "/v1/users/qr-login"
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"User-Agent": self.user_agent, "Accept": "application/json",
                   "Content-Type": "application/json"}
        if browser_cookie:
            headers["Cookie"] = browser_cookie
        refreshed = False
        while True:
            request_headers = dict(headers)
            request_headers.update(self._sign_headers(
                "POST", path, self.secret, True))
            response = self._open("POST", self.base + path, request_headers,
                                  body, self.timeout)
            cookies = self._cookies_from_headers(response)
            status, raw = self._read_response(response)
            text = raw.decode("utf-8", "replace")
            if (status == 401 and "invalid_request_signature" in text
                    and not refreshed):
                self._refresh_secret(self.secret)
                refreshed = True
                continue
            return status, raw, text, cookies

    def qr_login_start(self) -> dict:
        status, raw, text, cookies = self._qr_http(
            {"action": "start", "clientType": "web"})
        if not (200 <= status < 300):
            raise DriverError("懂片帝扫码登录启动失败："
                              + self._describe_error(status, text))
        data = self._json_text(raw)
        qr_id = _first(data.get("id"))
        proof = _first(data.get("proof"))
        if not qr_id or not proof:
            raise DriverError("懂片帝二维码响应缺少 id/proof")
        ttl_ms = max(5000, _int(data.get("ttl"), 120000) or 120000)
        browser = cookies.get("ai_movie_browser") or ""
        cookie = ("ai_movie_browser=%s" % browser) if browser else ""
        if cookies.get(SESSION_COOKIE_NAME):
            self._set_cookie("%s=%s" % (SESSION_COOKIE_NAME,
                                        cookies[SESSION_COOKIE_NAME]))
        state = {"id": qr_id, "proof": proof, "cookie": cookie,
                 "expires": time.time() + ttl_ms / 1000.0}
        with self._qr_lock:
            self._qr = state
        return {"id": qr_id, "proof": proof, "ttl": ttl_ms,
                "qr_text": "aimovie:login:v1:" + qr_id,
                "expires_at": int(state["expires"])}

    def qr_login_poll(self, qr_id: str, proof: str) -> dict:
        qr_id = _text(qr_id)
        proof = _text(proof)
        with self._qr_lock:
            state = self._qr
        if not state or state.get("id") != qr_id or state.get("proof") != proof:
            raise DriverError("懂片帝扫码会话不存在或已失效")
        if time.time() > float(state.get("expires") or 0):
            with self._qr_lock:
                self._qr = None
            return {"state": "expired"}
        status, raw, text, cookies = self._qr_http(
            {"id": qr_id, "proof": proof, "action": "poll"},
            state.get("cookie") or "")
        if not (200 <= status < 300):
            raise DriverError("懂片帝扫码状态读取失败："
                              + self._describe_error(status, text))
        browser = cookies.get("ai_movie_browser")
        if browser:
            with self._qr_lock:
                if self._qr is state:
                    state["cookie"] = "ai_movie_browser=" + browser
        session = cookies.get(SESSION_COOKIE_NAME)
        if session:
            self._set_cookie("%s=%s" % (SESSION_COOKIE_NAME, session))
        data = self._json_text(raw)
        current = str(data.get("state") or "waiting")
        if current == "signed_in":
            with self._qr_lock:
                self._qr = None
            auth = None
            if self.cookie:
                try:
                    auth = self.auth_status()
                except DriverError:
                    auth = None
            return {"state": "signed_in",
                    "account_id": _first(data.get("accountId"),
                                         data.get("account_id")),
                    "auth": auth}
        if current in ("denied", "expired", "account_changed"):
            with self._qr_lock:
                self._qr = None
        return {"state": current}

    def qr_login_cancel(self, qr_id: str = "", proof: str = "") -> dict:
        with self._qr_lock:
            state = self._qr
        if state and (not qr_id or state.get("id") == _text(qr_id)):
            try:
                self._qr_http({"id": state["id"], "proof": state["proof"],
                               "action": "cancel"}, state.get("cookie") or "")
            except DriverError:
                pass
        with self._qr_lock:
            self._qr = None
        return {"state": "cancelled"}

    # ---- HTTP / 签名 ----
    def _sign_headers(self, method: str, path_query: str, secret: str,
                      has_body: bool) -> dict:
        parsed = urllib.parse.urlsplit(self.base + path_query)
        timestamp = str(int(time.time() * 1000))
        nonce = secrets.token_hex(16)
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        canonical = "%s\n%s\n%s\n%s" % (method.upper(), path, timestamp, nonce)
        signature = hmac.new(secret.encode("utf-8"), canonical.encode("utf-8"),
                             hashlib.sha256).hexdigest()
        headers = {
            "X-AI-Movie-Site-Host": self.site_host,
            "x-ai-movie-timestamp": timestamp,
            "x-ai-movie-nonce": nonce,
            "x-ai-movie-signature": signature,
            "x-ai-movie-client-name": CLIENT_NAME,
            "x-ai-movie-client-version": CLIENT_VERSION,
            "x-ai-movie-protocol-version": PROTOCOL_VERSION,
        }
        if has_body:
            headers["Content-Type"] = "application/json"
        return headers

    def _open(self, method: str, url: str, headers: dict, body: bytes | None,
              timeout: float):
        """直连优先、代理兜底；HTTPError 作为响应返回，交给调用方判断状态码。"""
        last = None
        for opener in (_DIRECT_OPENER, _SYSTEM_OPENER):
            request = urllib.request.Request(ascii_url(url), data=body,
                                             headers=dict(headers), method=method)
            try:
                return opener.open(request, timeout=timeout)
            except urllib.error.HTTPError as exc:
                return exc
            except Exception as exc:  # noqa: BLE001 - 网络层失败再换代理
                last = exc
        raise DriverError("懂片帝接口网络失败：%s" % type(last).__name__)

    @staticmethod
    def _read_response(response) -> tuple[int, bytes]:
        status = getattr(response, "status", None)
        if status is None:
            status = getattr(response, "code", 0)
        try:
            raw = response.read()
        finally:
            close = getattr(response, "close", None)
            if close:
                close()
        return int(status or 0), raw or b""

    def _http_text(self, url: str, accept: str = "text/html") -> tuple[int, str]:
        headers = {"User-Agent": self.user_agent, "Accept": accept}
        try:
            response = self._open("GET", url, headers, None, self.timeout)
            status, raw = self._read_response(response)
        except DriverError:
            raise
        return status, raw.decode("utf-8", "replace")

    def _fetch(self, method: str, path_query: str, payload=None, *,
               signed: bool = True, accept: str = "application/json",
               timeout: float | None = None):
        url = self.base + path_query
        body = None
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"User-Agent": self.user_agent, "Accept": accept}
        used_secret = ""
        refreshed = False
        gateway_retried = False
        rate_retries = 0
        while True:
            request_headers = dict(headers)
            if signed:
                used_secret = self.secret
                request_headers.update(self._sign_headers(method, path_query,
                                                           used_secret, body is not None))
                if self.cookie:
                    request_headers["Cookie"] = self.cookie
                request_headers["Accept"] = accept
            try:
                response = self._open(method, url, request_headers, body,
                                      timeout or self.timeout)
                status, raw = self._read_response(response)
            except DriverError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise DriverError("懂片帝接口请求失败：%s" % type(exc).__name__) from exc
            text = raw.decode("utf-8", "replace")
            if (signed and status == 401 and "invalid_request_signature" in text
                    and not refreshed):
                try:
                    self._refresh_secret(used_secret)
                except DriverError:
                    return status, raw, text
                refreshed = True
                continue
            if status in (502, 503, 504) and not gateway_retried:
                gateway_retried = True
                time.sleep(0.25)
                continue
            # 懂片帝上游对 resolve-line 等接口有短时限流（429）；连续多线路解析
            # 会快速触发。这里做有界退避重试，避免一次 429 直接让整次起播失败。
            if status == 429 and rate_retries < self.rate_limit_retries:
                rate_retries += 1
                time.sleep(self.rate_limit_delay * rate_retries)
                continue
            return status, raw, text

    def _refresh_secret(self, failed_secret: str) -> str:
        with self._secret_lock:
            if self.secret != failed_secret:
                return self.secret
            status, html = self._http_text(self.base + "/", "text/html")
            if status != 200:
                raise DriverError("懂片帝签名已失效，刷新首页失败 HTTP %d" % status)
            candidates: list[str] = []
            for pattern in _BUNDLE_JS_RES:
                for match in pattern.finditer(html):
                    ref = _text(match.group(1))
                    if not ref:
                        continue
                    url = urllib.parse.urljoin(self.base + "/", ref)
                    if url not in candidates:
                        candidates.append(url)
            for url in candidates[:6]:
                try:
                    js_status, js = self._http_text(url, "application/javascript")
                except DriverError:
                    continue
                if js_status != 200:
                    continue
                secret = extract_hmac_secret_from_bundle(js)
                if secret:
                    self.secret = secret
                    return secret
            raise DriverError("懂片帝签名已失效，且未能从站点 bundle 刷新 secret")

    @staticmethod
    def _account_error(status: int, text: str) -> str:
        message = ""
        try:
            payload = json.loads(text)
        except Exception:  # noqa: BLE001
            payload = None
        if isinstance(payload, dict):
            message = _first(payload.get("message"))
            if not message:
                error = payload.get("error")
                if isinstance(error, dict):
                    message = _first(error.get("message"), error.get("code"))
                elif isinstance(error, str) and error not in (
                        "request_error", "invalid_request_error"):
                    message = error.strip()
        if status == 401:
            return "账号或密码错误"
        return message or ("HTTP %d" % status)

    @staticmethod
    def _describe_error(status: int, text: str) -> str:
        message = ""
        try:
            payload = json.loads(text)
        except Exception:  # noqa: BLE001
            payload = None
        if isinstance(payload, dict):
            error = payload.get("error")
            if isinstance(error, dict):
                message = _first(error.get("message"), error.get("code"))
            elif isinstance(error, str):
                message = error.strip()
            if not message:
                message = _first(payload.get("message"))
        return "HTTP %d%s" % (status, (": " + message[:160]) if message else "")

    def _json(self, method: str, path_query: str, payload=None, *,
              accept: str = "application/json", timeout: float | None = None) -> dict:
        status, raw, text = self._fetch(method, path_query, payload, accept=accept,
                                        timeout=timeout)
        if status < 200 or status >= 300:
            raise DriverError("懂片帝接口 " + self._describe_error(status, text))
        stripped = text.strip()
        if not stripped:
            return {}
        try:
            data = json.loads(stripped)
        except ValueError as exc:
            raise DriverError("懂片帝接口返回非 JSON 数据") from exc
        if not isinstance(data, dict):
            raise DriverError("懂片帝接口返回结构异常")
        return data

    # ---- 映射 ----
    def _abs(self, url: str) -> str:
        url = _text(url)
        if not url:
            return ""
        return urllib.parse.urljoin(self.base + "/", url)

    def _episode_count_hint(self, wire: dict, variant_id: str = "") -> int:
        seasons = wire.get("seasons") or wire.get("variants") or []
        if isinstance(seasons, list):
            for season in seasons:
                if not isinstance(season, dict):
                    continue
                sid = _first(season.get("variant_id"), season.get("id"))
                if variant_id and sid and sid != variant_id:
                    continue
                count = _int(season.get("available_episode_count"))
                if count <= 0:
                    count = _int(season.get("episode_count"))
                if count > 0:
                    return count
        for key in ("current_episode_count", "available_episode_count", "episode_count",
                    "total_episode_count"):
            count = _int(wire.get(key))
            if count > 0:
                return count
        match = _EPISODES_RE.search(_first(wire.get("remarks"),
                                           wire.get("episode_progress_text")))
        if match:
            return _int(match.group(1))
        return 0

    def _card(self, wire: dict) -> MediaCard:
        if not isinstance(wire, dict):
            return MediaCard(id="", title="")
        variant_id = _first(wire.get("variant_id"), wire.get("selected_variant_id"),
                            wire.get("default_variant_id"), wire.get("id"))
        kind = _first(wire.get("content_kind"))
        genres = wire.get("genres") if isinstance(wire.get("genres"), list) else []
        type_name = "/".join(_text(g) for g in genres[:3] if _text(g))[:60]
        if not type_name:
            type_name = KIND_LABELS.get(kind, kind)
        count = self._episode_count_hint(wire, variant_id)
        extra = {"total_episodes": count} if count > 0 else {}
        seasons = _season_entries(wire, variant_id)
        if len(seasons) > 1:
            extra["seasons"] = seasons
        if kind:
            extra["content_kind"] = kind
        year = _first(wire.get("year"))
        if year:
            extra["year"] = year[:4]
        return MediaCard(
            id=variant_id,
            title=_first(wire.get("title")),
            poster=self._abs(_first(wire.get("poster_url"), wire.get("backdrop_url"),
                                     wire.get("carousel_url"))),
            remarks=_first(wire.get("remarks"), wire.get("episode_progress_text")),
            score=_first(wire.get("score"), wire.get("douban_score"), wire.get("rating")),
            type_name=type_name,
            intro=_first(wire.get("description"), wire.get("summary"))[:300],
            extra=extra,
        )

    def _to_page(self, raw: dict, page: int) -> Page:
        raw_cards = raw.get("cards") if isinstance(raw.get("cards"), list) else []
        cards = []
        for wire in raw_cards:
            card = self._card(wire)
            if card.id or card.title:
                cards.append(card)
        pagination = raw.get("pagination") if isinstance(raw.get("pagination"), dict) else {}
        current = _int(pagination.get("page") or raw.get("page"), page) or page
        has_more = pagination.get("has_more")
        if not isinstance(has_more, bool):
            has_more = bool(raw.get("has_more"))
        limit = _int(pagination.get("limit"), 0) or len(cards) or self.page_size
        total = _int(pagination.get("total"), 0) or _int(raw.get("total"), 0)
        if total <= 0:
            total = max(len(cards), current * limit)
        pagecount = current + 1 if has_more else max(1, current)
        return Page(items=cards, page=current, pagecount=pagecount,
                    total=total, limit=limit)

    def _browse(self, page: int, extra: dict | None = None) -> Page:
        page = max(1, _int(page, 1))
        params = {"page": page, "limit": self.page_size}
        if extra:
            for key, value in extra.items():
                if value is not None and str(value) != "":
                    params[key] = value
        return self._to_page(
            self._json("GET", "/v1/browse/catalog?" + urllib.parse.urlencode(params)),
            page,
        )

    # ---- 驱动接口 ----
    def categories(self) -> list[Category]:
        if self._static_cats:
            return list(self._static_cats)
        return [Category(cid, name) for cid, name in DEFAULT_CATEGORIES]

    def home(self, page: int = 1) -> Page:
        extra = {"sort": self.home_sort}
        if self.home_sort == "trending" and self.home_window:
            extra["window"] = self.home_window
        return self._browse(page, extra)

    def category(self, cat_id: str, page: int = 1) -> Page:
        cat_id = _text(cat_id)
        if not cat_id:
            return self.home(page)
        return self._browse(page, {"kind": cat_id, "sort": self.home_sort,
                                   "window": self.home_window if self.home_sort == "trending" else ""})

    def search(self, keyword: str, page: int = 1, *, _allow_ai: bool = True) -> Page:
        keyword = _text(keyword)
        if not keyword:
            return Page(items=[], page=1, pagecount=1, total=0, limit=self.page_size)
        # 实测：带 sort=trending&window=week 时接口会忽略 q，搜索只传 q 相关参数。
        page = max(1, _int(page, 1))
        params = {
            "page": page,
            "limit": self.page_size,
            "q": keyword,
            "search_fields": "all",
        }
        # 原生搜索页会把整句描述直接打进来：这时先走 fast_v3 语义召回（快、
        # 结果多但无 remarks）；片名类短查询先走默认富元数据（带 remarks/集数）。
        # 首轮为空时再用另一种补搜。这样飞牛原生搜索里整句和片名都能出结果。
        prompt_like = self._looks_like_prompt(keyword)
        first = dict(params)
        second = dict(params)
        if prompt_like:
            first["query_mode"] = "fast_v3"
        else:
            second["query_mode"] = "fast_v3"
        raw = self._json("GET", "/v1/browse/catalog?" + urllib.parse.urlencode(first))
        result = self._to_page(raw, page)
        if prompt_like:
            result.items = _filter_prompt_cards(keyword, result.items)
        if result.items:
            return result
        raw = self._json("GET", "/v1/browse/catalog?" + urllib.parse.urlencode(second))
        result = self._to_page(raw, page)
        if prompt_like:
            result.items = _filter_prompt_cards(keyword, result.items)
        if result.items or not prompt_like or not _allow_ai:
            return result
        # 目录检索没有符合意图的结果（例如「今年评分最高的科幻片」这类
        # 带年份/评价要求、目录里缺少的新片），再让 AI 端点兜底一次。
        try:
            ai = self.ai_search(keyword, enrich_episodes=True)
        except Exception:  # noqa: BLE001
            return result
        cards = []
        for wire in ai.get("cards") or []:
            if not isinstance(wire, dict):
                continue
            title = _text(wire.get("title"))
            if not title:
                continue
            extra = wire.get("extra") if isinstance(wire.get("extra"), dict) else {}
            cards.append(MediaCard(
                id=_text(wire.get("id")), title=title,
                poster=_text(wire.get("poster")),
                remarks=_text(wire.get("remarks")),
                score=_text(wire.get("score")),
                type_name=_text(wire.get("type_name")),
                intro=_text(wire.get("intro")), extra=dict(extra)))
        if cards:
            return Page(items=cards, page=1, pagecount=1,
                        total=len(cards), limit=max(1, len(cards)))
        return result

    @staticmethod
    def _looks_like_prompt(text: str) -> bool:
        clean = text.strip()
        if not clean:
            return False
        # 「洛基 第1季」「The Last of Us」这类带季/集标记的片名即使有空格，
        # 也必须走带 remarks/集数的富元数据检索，不能落到 fast_v3 只剩第1集。
        if _SEASON_MARK_RE.search(clean):
            return False
        if any(cue in clean for cue in _STRONG_PROMPT_CUES):
            return True
        hits = [cue for cue in _GENRE_PROMPT_CUES if cue in clean]
        if not hits:
            return False
        # 「恐怖游轮」「犯罪现场」是片名，不能因为含「恐怖/犯罪」就抢走全源搜索；
        # 明确是类型词（「恐怖片」「电影」）或同时带两个类型词时才走 AI 找片。
        if clean in _GENRE_PROMPT_CUES or clean.endswith(_GENRE_SUFFIXES):
            return True
        return len(hits) >= 2

    def _episodes(self, variant_id: str) -> list[Episode]:
        variant_id = _text(variant_id)
        if not variant_id:
            raise DriverError("懂片帝详情缺少 variant id")
        now = time.time()
        with self._ep_lock:
            hit = self._ep_cache.get(variant_id)
            if hit and now - hit[0] < EPISODE_CACHE_TTL:
                return list(hit[1])
        out: list[Episode] = []
        offset = 0
        while len(out) < self.max_episodes:
            params = {"limit": EPISODE_BATCH, "offset": offset, "fallback": "default"}
            raw = self._json(
                "GET",
                "/v1/catalog/%s/episodes?%s"
                % (urllib.parse.quote(variant_id, safe=""), urllib.parse.urlencode(params)),
            )
            batch = raw.get("episodes") if isinstance(raw.get("episodes"), list) else []
            for index, wire in enumerate(batch, len(out) + 1):
                if not isinstance(wire, dict):
                    continue
                token = _first(wire.get("token"), wire.get("id"))
                if not token:
                    continue
                title = _first(wire.get("title")) or ("第%d集" % (_int(wire.get("number"), index) or index))
                out.append(Episode(title=title, play_ref=token))
            pagination = (raw.get("episode_pagination")
                          if isinstance(raw.get("episode_pagination"), dict) else {})
            total = _int(pagination.get("total_count"), 0) or _int(
                raw.get("available_episode_count"), 0)
            offset += len(batch)
            has_more = pagination.get("has_more")
            if not isinstance(has_more, bool):
                has_more = bool(batch) and (total <= 0 or offset < total)
            if not batch or not has_more or (total > 0 and offset >= total):
                break
            if offset <= 0:
                break
        with self._ep_lock:
            self._ep_cache[variant_id] = (time.time(), list(out))
        return out

    def detail(self, media_id: str) -> MediaDetail:
        media_id = _text(media_id)
        if not media_id:
            raise DriverError("懂片帝详情缺少影片 id")
        raw = self._json("GET", "/v1/catalog/%s/detail"
                         % urllib.parse.quote(media_id, safe=""))
        card = self._card(raw)
        variant_id = _first(raw.get("variant_id"), raw.get("selected_variant_id"),
                            card.id, media_id)
        episodes = self._episodes(variant_id)
        if not episodes:
            variants = raw.get("variants") if isinstance(raw.get("variants"), list) else []
            for wire in variants[:2]:
                if not isinstance(wire, dict):
                    continue
                alt = _first(wire.get("variant_id"), wire.get("id"))
                if alt and alt != variant_id:
                    try:
                        episodes = self._episodes(alt)
                    except DriverError:
                        episodes = []
                    if episodes:
                        variant_id = alt
                        break
        episodes = episodes[:self.max_episodes]
        genres = raw.get("genres") if isinstance(raw.get("genres"), list) else []
        type_name = "/".join(_text(g) for g in genres[:3] if _text(g))[:60]
        if not type_name:
            type_name = KIND_LABELS.get(_first(raw.get("content_kind")), "")
        actor_list = raw.get("actors") if isinstance(raw.get("actors"), list) else []
        remarks = _first(raw.get("remarks"), raw.get("episode_progress_text"))
        if not remarks and episodes:
            remarks = "共%d集" % len(episodes)
        detail_extra = {"total_episodes": len(episodes),
                        "work_id": _first(raw.get("work_id")),
                        "content_kind": _first(raw.get("content_kind"))}
        seasons = _season_entries(raw, variant_id)
        if len(seasons) > 1:
            detail_extra["seasons"] = seasons
        return MediaDetail(
            id=variant_id or media_id,
            title=_first(raw.get("title"), card.title),
            poster=card.poster,
            type_name=type_name or card.type_name,
            year=_first(raw.get("year"))[:4],
            intro=_first(raw.get("description"), card.intro)[:500],
            score=card.score,
            actor=" / ".join(_text(a) for a in actor_list if _text(a))[:200],
            remarks=remarks,
            episodes=episodes,
            extra=detail_extra,
        )

    @staticmethod
    def _line(wire: dict) -> dict | None:
        if not isinstance(wire, dict):
            return None
        url = _first(wire.get("url"))
        if not url:
            return None
        url_kind = _first(wire.get("url_kind")).lower()
        resolve_required = (bool(wire.get("resolve_required")) or url.startswith("resolve://")
                            or url_kind in ("resolve_ticket", "resolve"))
        ticket = ""
        if resolve_required:
            ticket = url[len("resolve://"):] if url.startswith("resolve://") else url
        return {
            "id": _first(wire.get("id")),
            "provider_id": _first(wire.get("provider_id")).lower(),
            "label": _first(wire.get("label")),
            "url": url,
            "url_kind": url_kind,
            "resolve_required": resolve_required,
            "ticket": ticket,
            "preference_weight": _int(wire.get("preference_weight"), 0),
            "quality": _first(wire.get("quality")),
        }

    @staticmethod
    def _is_4k(line: dict) -> bool:
        quality = (line.get("quality") or "").upper()
        if quality == "4K":
            return True
        provider = (line.get("provider_id") or "").lower()
        if provider in ("bytevod-lv5", "bytevod-cloudflare-4k"):
            return True
        return "4K" in (line.get("label") or "").upper()

    @staticmethod
    def _is_hls(line: dict) -> bool:
        kind = (line.get("url_kind") or "").lower()
        if kind in ("m3u8", "hls"):
            return True
        path = urllib.parse.urlsplit(line.get("url") or "").path.lower()
        return path.endswith(".m3u8")

    def _resolve_ticket(self, line: dict) -> dict:
        ticket = _text(line.get("ticket") or line.get("url"))
        if ticket.startswith("resolve://"):
            ticket = ticket[len("resolve://"):]
        if not ticket:
            raise DriverError("懂片帝线路缺少 ticket")
        now = time.time()
        with self._ticket_lock:
            hit = self._ticket_cache.get(ticket)
            if hit and now - hit[0] < TICKET_CACHE_TTL:
                return dict(hit[1])
        # 上游 resolve-line 429 后进入冷却：后续请求直接走直连线，避免连续重试
        # 把限流窗口越拖越长，也让备用 HLS 线路尽快起播。
        if now < self._resolve_blocked_until:
            raise DriverError("懂片帝接口 HTTP 429: 请求过于频繁，请稍后再试（冷却中）")
        # 不把 ticket 写进异常信息（它是短时签名材料）。
        try:
            data = self._json("POST", "/v1/playback/resolve-line?view=compact",
                              {"ticket": ticket}, timeout=self.resolve_timeout)
        except DriverError as exc:
            if "429" in str(exc):
                self._resolve_blocked_until = time.time() + RESOLVE_COOLDOWN_SEC
            raise DriverError("懂片帝线路解析失败：%s" % exc) from exc
        wire = data.get("line") if isinstance(data.get("line"), dict) else data
        resolved = self._line(wire)
        if not resolved or not resolved.get("url", "").startswith(("http://", "https://")):
            raise DriverError("懂片帝线路解析结果缺少可播放地址")
        for key in ("provider_id", "label", "quality"):
            if not resolved.get(key) and line.get(key):
                resolved[key] = line[key]
        resolved["resolve_required"] = False
        self._resolve_blocked_until = 0.0
        with self._ticket_lock:
            self._ticket_cache[ticket] = (now, dict(resolved))
            while len(self._ticket_cache) > 256:
                self._ticket_cache.pop(next(iter(self._ticket_cache)))
        return resolved

    @staticmethod
    def _looks_blocked(exc: Exception) -> bool:
        message = str(exc).lower()
        markers = ("http 401", "http 402", "http 429", "http 403", "session",
                   "login", "quota", "登录", "额度", "token")
        return any(marker in message for marker in markers)

    def _select_line(self, lines: list[dict]) -> dict:
        _prefer_rank = {name: i for i, name in enumerate(self.prefer_providers)}
        preferred = [line for line in lines
                     if (line.get("provider_id") or "").lower() in _prefer_rank]
        # 配置里的 prefer_providers 是优先级顺序；不能按 playback 返回顺序挑，
        # 否则排在前面的慢 provider 会挡住后面仍健康的官方/直连线。
        preferred.sort(key=lambda line: _prefer_rank.get(
            (line.get("provider_id") or "").lower(), 999))
        preferred_ids = {(line.get("provider_id") or "").lower() for line in preferred}
        tickets = sorted((line for line in lines if line.get("resolve_required")
                          and line not in preferred),
                         key=lambda x: x.get("preference_weight", 0), reverse=True)
        directs = sorted((line for line in lines if not line.get("resolve_required")
                          and line not in preferred),
                         key=lambda x: x.get("preference_weight", 0), reverse=True)
        if self.prefer == "direct":
            order = sorted(preferred, key=lambda x: 0) + directs + tickets
        elif self.prefer == "official" or self.prefer == "auto":
            order = preferred + tickets + directs
        else:  # hls（默认）
            order = preferred + tickets + directs

        want_hls = self.prefer in ("hls", "direct")
        fallback: dict | None = None
        last_error: Exception | None = None
        ticket_tries = 0
        official_blocked = False
        for line in order:
            is_preferred = (line.get("provider_id") or "").lower() in preferred_ids
            if self.avoid_4k and not is_preferred and self._is_4k(line):
                continue
            candidate = line
            if line.get("resolve_required"):
                if official_blocked:
                    continue
                if (self.prefer in ("hls", "direct") and ticket_tries >= self.max_ticket_tries):
                    continue
                ticket_tries += 1
                try:
                    candidate = self._resolve_ticket(line)
                except DriverError as exc:
                    last_error = exc
                    if self._looks_blocked(exc):
                        official_blocked = True
                    continue
            if not str(candidate.get("url") or "").startswith(("http://", "https://")):
                continue
            hls = self._is_hls(candidate)
            if want_hls:
                if hls:
                    return candidate
                if fallback is None:
                    fallback = candidate
            else:
                return candidate
        if fallback is not None:
            return fallback
        if last_error is not None:
            raise last_error
        raise DriverError("懂片帝没有可用播放线路")

    def _play_token(self, media_id: str, play_ref: str) -> str:
        ref = urllib.parse.unquote(_text(play_ref))
        if not ref:
            raise DriverError("懂片帝缺少分集引用")
        if ref.isdigit():
            index = int(ref) - 1
            episodes = self._episodes(_text(media_id))
            if index < 0 or index >= len(episodes):
                raise DriverError("第%s集超出详情分集数（共%d集）" % (ref, len(episodes)))
            return episodes[index].play_ref
        return ref

    def _playback_lines(self, media_id: str, play_ref: str):
        key = (str(media_id or ""), str(play_ref or ""))
        now = time.time()
        with self._line_lock:
            hit = self._line_cache.get(key)
            if hit and now - hit[0] < LINE_CACHE_TTL:
                return [dict(x) for x in hit[1]]
        token = self._play_token(media_id, play_ref)
        raw = self._json("GET", "/v1/playback/resolve/%s?view=compact"
                         % urllib.parse.quote(token, safe=""))
        raw_lines = raw.get("line_options") if isinstance(raw.get("line_options"), list) else []
        if not raw_lines:
            raw_lines = raw.get("lines") if isinstance(raw.get("lines"), list) else []
        lines = [line for line in (self._line(x) for x in raw_lines) if line]
        if lines:
            with self._line_lock:
                self._line_cache[key] = (now, [dict(x) for x in lines])
                while len(self._line_cache) > 256:
                    self._line_cache.pop(next(iter(self._line_cache)))
        return lines

    @staticmethod
    def _line_group(line: dict) -> str:
        provider = (line.get("provider_id") or "").lower()
        label = str(line.get("label") or "")
        if provider.startswith(("official", "bytevod", "bytedance")):
            return "official"
        if any(word in label for word in ("官方", "专享", "海外", "腾讯视频")):
            return "official"
        return "ordinary"

    def _official_lines_for_card(self, card) -> list[dict]:
        """为标题搜索卡预取当前季的可播放官方线路（供原生线路墙展开）。"""
        try:
            episodes = self._episodes(card.id)
            if not episodes:
                return []
            lines = self._playback_lines(card.id, episodes[0].play_ref)
        except Exception:  # noqa: BLE001
            return []
        out = []
        for line in lines:
            pid = _first(line.get("provider_id"))
            if not pid:
                continue
            out.append({"provider_id": pid,
                        "label": _first(line.get("label"), pid),
                        "group": self._line_group(line)})
        return out

    def _attach_official_lines(self, result: Page, keyword: str) -> None:
        if not result.items:
            return
        want = _title_key(keyword)
        if not want:
            return
        target = next((card for card in result.items
                       if _title_key(card.title) == want), None)
        if target is None:
            return
        lines = self._official_lines_for_card(target)
        if len(lines) > 1:
            target.extra["official_lines"] = lines

    def _default_provider(self, lines: list[dict]) -> str:
        """与 _select_line 同一优先级，但不发起 ticket 解析；给播放页标记默认线。"""
        preferred = [line for line in lines
                     if (line.get("provider_id") or "").lower() in self.prefer_providers]
        if preferred:
            return str(preferred[0].get("provider_id") or "")
        tickets = sorted((line for line in lines if line.get("resolve_required")),
                         key=lambda x: x.get("preference_weight", 0), reverse=True)
        for line in tickets:
            if self.avoid_4k and self._is_4k(line):
                continue
            return str(line.get("provider_id") or "")
        directs = sorted((line for line in lines if not line.get("resolve_required")),
                         key=lambda x: x.get("preference_weight", 0), reverse=True)
        for line in directs:
            if self.avoid_4k and self._is_4k(line):
                continue
            return str(line.get("provider_id") or "")
        return str(lines[0].get("provider_id") or "") if lines else ""

    def line_options(self, media_id: str, play_ref: str) -> dict:
        """返回当前集官方全部线路（官方线路/普通线路），供播放界面换源。"""
        lines = self._playback_lines(media_id, play_ref)
        if not lines:
            raise DriverError("懂片帝未返回播放线路")
        out = []
        for line in lines:
            out.append({
                # 用 provider_id 作为换源键：同一 provider 在不同集/季的
                # playback id 可能变化，provider 才是稳定标识。
                "id": _first(line.get("provider_id"), line.get("id")),
                "provider_id": line.get("provider_id") or "",
                "label": _first(line.get("label"), line.get("provider_id")),
                "group": self._line_group(line),
                "quality": line.get("quality") or "",
                "resolve_required": bool(line.get("resolve_required")),
                "preference_weight": int(line.get("preference_weight") or 0),
                "selected": bool(line.get("selected")),
            })
        return {"lines": out, "official": sum(1 for x in out if x["group"] == "official"),
                "ordinary": sum(1 for x in out if x["group"] == "ordinary"),
                "default": self._default_provider(lines)}

    def fallback_streams(self, media_id: str, play_ref: str, *,
                         exclude: tuple[str, ...] = ()) -> list[dict]:
        """默认线路解析/清单失败时的直连 HLS 备选（不额外打 resolve-line）。

        直连线 URL 已随 playback/resolve 返回；按 preference_weight 排序，只取
        当前站点白名单内、可判为 HLS 的前 3 个不同 provider，避免 429 放大。
        """
        try:
            lines = self._playback_lines(media_id, play_ref)
        except Exception:  # noqa: BLE001
            return []
        skip = {str(x) for x in exclude if x}
        direct = [line for line in lines
                  if not line.get("resolve_required")
                  and str(line.get("provider_id") or "") not in skip
                  and self._is_hls(line)]
        direct.sort(key=lambda line: int(line.get("preference_weight") or 0),
                    reverse=True)
        out: list[dict] = []
        seen: set[str] = set()
        for line in direct:
            provider = str(line.get("provider_id") or "")
            url = str(line.get("url") or "")
            if not provider or provider in seen or not url.startswith(("http://", "https://")):
                continue
            seen.add(provider)
            out.append({
                "manifest": url,
                "kind": "hls",
                "headers": {"User-Agent": self.user_agent},
                "provider_id": provider,
            })
            if len(out) >= 3:
                break
        return out

    def resolve_stream(self, media_id: str, play_ref: str, *,
                       line_id: str = "") -> dict:
        lines = self._playback_lines(media_id, play_ref)
        if not lines:
            raise DriverError("懂片帝未返回播放线路")
        line_key = _text(line_id)
        if line_key:
            chosen = next((line for line in lines
                           if line_key in (line.get("id"), line.get("provider_id"))),
                          None)
            if chosen is None:
                raise DriverError("懂片帝线路不存在或已失效")
            if chosen.get("resolve_required"):
                chosen = self._resolve_ticket(chosen)
            url = str(chosen.get("url") or "")
            if not url.startswith(("http://", "https://")):
                raise DriverError("懂片帝所选线路没有可用播放地址")
        else:
            chosen = self._select_line(lines)
            url = str(chosen.get("url") or "")
        kind = "hls" if self._is_hls(chosen) else "file"
        headers = {"User-Agent": self.user_agent}
        return {"manifest": url, "kind": kind, "headers": headers}

    # ---- AI 找片（对话式，/v1/responses）----
    @staticmethod
    def _ai_text(data: dict) -> str:
        answer = _first(data.get("output_text"), data.get("answer"), data.get("summary"))
        if answer:
            return answer
        chunks: list[str] = []
        output = data.get("output") if isinstance(data.get("output"), list) else []
        for item in output:
            if not isinstance(item, dict):
                continue
            for part in item.get("content") or []:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    chunks.append(part["text"])
        return "".join(chunks).strip()

    @staticmethod
    def _ai_cards(data: dict) -> list[dict]:
        """收集 AI 结果里的卡片（movie/cards/results/output 工具结果，按厂商格式取）。"""
        raw: list[dict] = []
        seen: set[str] = set()

        def add_one(wire):
            if not isinstance(wire, dict):
                return
            key = _first(wire.get("variant_id"), wire.get("id"), wire.get("title"))
            if not key or key in seen:
                return
            seen.add(key)
            raw.append(wire)

        def add_blob(blob):
            if not isinstance(blob, dict):
                return
            add_one(blob.get("card"))
            for key in ("cards", "items", "results"):
                values = blob.get(key)
                if isinstance(values, list):
                    for value in values:
                        add_one(value)
            for group_key in ("resultGroups", "result_groups"):
                groups = blob.get(group_key)
                if isinstance(groups, list):
                    for group in groups:
                        if not isinstance(group, dict):
                            continue
                        for key in ("items", "cards"):
                            values = group.get(key)
                            if isinstance(values, list):
                                for value in values:
                                    add_one(value)

        add_blob(data)
        add_blob(data.get("movie"))
        output = data.get("output") if isinstance(data.get("output"), list) else []
        for item in output:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "movie_search_result":
                add_blob(item)
            add_blob(item)
        return raw

    def _ai_fallback(self, prompt: str) -> dict:
        try:
            page = self.search(prompt, _allow_ai=False)
        except DriverError:
            page = Page(items=[], page=1, pagecount=1, total=0, limit=self.page_size)
        answer = ("AI 智能找片暂不可用，已切换快速检索结果。"
                  if page.items else "未找到匹配的影视作品。")
        return {"answer": answer, "cards": [c.to_dict() for c in page.items[:24]],
                "fallback": True}

    def _enrich_card_episodes(self, cards: list[dict]) -> None:
        """补齐 AI/快搜卡片的集数：电影记 1 集；剧集/短剧按 episodes 接口统计。"""
        from concurrent.futures import ThreadPoolExecutor

        def one(card):
            if not isinstance(card, dict):
                return
            extra = card.get("extra")
            if not isinstance(extra, dict):
                extra = {}
            kind = _text(extra.get("content_kind"))
            if _int(extra.get("total_episodes"), 0) > 0:
                return
            if kind == "movie":
                extra["total_episodes"] = 1
                card["extra"] = extra
                return
            vid = _first(card.get("id"))
            if not vid:
                return
            try:
                episodes = self._episodes(vid)
            except Exception:  # noqa: BLE001 - 集数补齐不影响找片结果
                return
            if episodes:
                extra["total_episodes"] = len(episodes)
                card["extra"] = extra

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(one, cards))

    def ai_search(self, prompt: str, *, enrich_episodes: bool = False) -> dict:
        """AI 找片：非流式 /v1/responses，返回 {answer, cards, fallback}。"""
        clean = _text(prompt)[:1000]
        if not clean:
            raise DriverError("懂片帝 AI 找片需要搜索内容")
        cache_key = clean.casefold() + ("|episodes" if enrich_episodes else "")
        now = time.time()
        with self._ai_lock:
            hit = self._ai_cache.get(cache_key)
            if hit and now - hit[0] < (60 if hit[1].get("fallback") else 600):
                return dict(hit[1])
        try:
            try:
                self.ensure_session()
            except DriverError:
                # 会话服务异常时保留原有匿名 AI 请求的兜底行为。
                pass
            data = self._json(
                "POST",
                "/v1/responses",
                {"model": AI_MODEL, "input": clean, "stream": False,
                 "metadata": {"search_mode": "thinking"}},
                timeout=self.ai_timeout,
            )
            answer = self._ai_text(data)
            cards = [card for card in (self._card(x) for x in self._ai_cards(data))
                     if card.id or card.title]
            if not cards:
                # AI 只回一段“没找到”时也补目录快搜，避免模块/原生搜索看到 0 张卡。
                result = self._ai_fallback(clean)
                if answer:
                    result["answer"] = answer
            else:
                result = {"answer": answer,
                          "cards": _rank_ai_cards(
                              clean, [c.to_dict() for c in cards], answer),
                          "fallback": False}
        except DriverError:
            result = self._ai_fallback(clean)
        if result.get("fallback"):
            result["cards"] = _rank_ai_cards(
                clean, result.get("cards") or [], result.get("answer") or "")
        if enrich_episodes:
            cards = result.get("cards") or []
            if isinstance(cards, list):
                self._enrich_card_episodes(cards)
        with self._ai_lock:
            self._ai_cache[cache_key] = (time.time(), result)
            if len(self._ai_cache) > 64:
                oldest = min(self._ai_cache,
                             key=lambda k: self._ai_cache[k][0])
                self._ai_cache.pop(oldest, None)
        return dict(result)

    # ---- 海报 ----
    def image_headers(self) -> dict:
        return {"User-Agent": self.user_agent}

    def decode_poster(self, raw: bytes) -> tuple[bytes, str]:
        return raw, imgdecode.image_kind(raw or b"") or "image/jpeg"
