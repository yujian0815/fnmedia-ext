#!/usr/bin/env python3
"""心魔(XBPQ)配置格式的原生解析器（不依赖安卓运行时）。

订阅里大量 csp_ 站点把 ext 指向“心魔”格式的 JSON 配置：中文键 + "左标记&&右标记"
的切页规则。这类站点原本要靠安卓 JVM 跑自带的 dex jar，本站 mainline 已移除安卓
运行时，XBPQ 在 dex 转换后列表恒为空（见 CHANGELOG 1.4.10）。本模块用纯 Python
按配置里的规则直接抓 HTML 解析，得到首页/分类/搜索/详情/播放地址。

配置样例（截断）::

    {"站名": "冷曦影视", "主页url": "https://www.lenxitv.cc",
     "分类": "电影$movie#剧集$tv#",
     "分类url": "https://www.lenxitv.cc/t/{cateId}-{catePg}.html",
     "数组": "<li class=\"fed-list-item&&</li>",
     "标题": "a>&&</a>", "链接": "href=\"&&\"",
     "图片": "data-original=\"&&\"",
     "搜索模式": "0", "搜索后缀": "/v/",
     "线路数组": "fed-col-md2\">&&</li>", "线路标题": "\">&&</a>",
     "播放数组": "播放集数&&</div>", "播放链接": "href=\"&&\"",
     "嗅探词": ".m3u8#.mp4#", "直接播放": "1"}

规则语法：
  左标记&&右标记      取两标记之间的文本；左标记可空表示从头，右标记可空表示到结尾。
  规则后缀 [不包含:a#b] / [包含:a#b] / [替换:a=>b] 用于过滤或替换结果。
  先按左标记首次出现切；若切出的文本仍含 HTML 标签（典型 "a>&&</a>"），
  自动改用“右锚定”（先找右标记，再向左找最近的左标记）。
"""
from __future__ import annotations

import base64
import hashlib
import html as _html
import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from urllib.parse import quote, urljoin, urlsplit

import httpx

import features

_log = logging.getLogger("fnmedia")

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
_TIMEOUT = float(os.environ.get("FNM_XINMO_TIMEOUT", "12") or 12)
_EE = "&&"

_LOCK = threading.RLock()


def available() -> bool:
    return bool(getattr(features, "XINMO", True))


# --------------------------------------------------------------------------- 存储

def _state_dir() -> Path:
    # 与 config.json 同目录：服务的工作目录不固定（supervise 在 repo/proxy），
    # 用相对路径会把配置写到 proxy/xinmo/sites，既污染部署物又被产物门禁拦下。
    try:
        import config as _cfgmod
        base = Path(_cfgmod._STATE).parent
    except Exception:
        base = Path(os.environ.get("FNM_STATE_DIR", "."))
    d = base / "xinmo" / "sites"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _reg_path() -> Path:
    return _state_dir().parent / "sites.json"


def _key_for(cfg: dict, hint: str = "") -> str:
    raw = (str(cfg.get("主页url") or "") + "|" + str(cfg.get("站名") or hint)).strip()
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def _read_reg() -> dict:
    try:
        return json.loads(_reg_path().read_text("utf-8"))
    except Exception:
        return {}


def _write_reg(reg: dict) -> None:
    p = _reg_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(reg, ensure_ascii=False, indent=1), "utf-8")
    os.replace(tmp, p)


def is_config(obj) -> bool:
    """判断一个 JSON 是否是心魔配置（有 站名/主页url 且至少一条中文切页规则）。"""
    if not isinstance(obj, dict):
        return False
    if not obj.get("主页url"):
        return False
    keys = ("数组", "分类url", "链接", "搜索url", "播放数组")
    return any(k in obj for k in keys)


def import_configs(items: list[dict]) -> list[dict]:
    """把订阅里识别出的心魔配置落盘，返回可直接写进 config 的源定义。"""
    out: list[dict] = []
    with _LOCK:
        reg = _read_reg()
        for it in items or []:
            cfg = it.get("cfg") if isinstance(it, dict) else None
            if not isinstance(cfg, dict):
                continue
            name = str(cfg.get("站名") or it.get("name") or "").strip()
            if not name:
                continue
            key = _key_for(cfg, name)
            path = _state_dir() / (key + ".json")
            try:
                path.write_text(json.dumps(cfg, ensure_ascii=False, indent=1), "utf-8")
            except Exception:
                continue
            reg[key] = {"key": key, "name": name, "home": str(cfg.get("主页url") or ""),
                        "author": str(cfg.get("作者") or ""), "updated": int(time.time())}
            out.append({"id": "xinmo-" + key, "name": name, "api": "xinmo://" + key,
                        "type": 1, "ext": "", "xinmo": True, "xinmo_key": key,
                        "xinmo_name": name})
        if out:
            _write_reg(reg)
    return out


def site(key: str) -> dict | None:
    try:
        p = _state_dir() / (str(key) + ".json")
        return json.loads(p.read_text("utf-8"))
    except Exception:
        return None


def sites() -> list[dict]:
    reg = _read_reg()
    out = []
    for key, rec in sorted(reg.items(), key=lambda kv: str(kv[1].get("name") or "")):
        out.append({**rec, "key": key})
    return out


def drop(key: str) -> None:
    with _LOCK:
        reg = _read_reg()
        reg.pop(str(key), None)
        _write_reg(reg)
        try:
            (_state_dir() / (str(key) + ".json")).unlink()
        except Exception:
            pass


# --------------------------------------------------------------------------- 抓取

def fetch(url: str, *, referer: str = "", timeout: float | None = None) -> str:
    headers = {"User-Agent": _UA, "Accept-Language": "zh-CN,zh;q=0.9"}
    if referer:
        headers["Referer"] = referer
    if not url.startswith(("http://", "https://")):
        return ""
    try:
        with httpx.Client(headers=headers, timeout=timeout or _TIMEOUT,
                          follow_redirects=True, verify=False) as c:
            r = c.get(url)
    except Exception:
        # 站点 TLS 抖动/超时都是常态：解析器一律按"取不到内容"处理，不向上抛
        return ""
    if r.status_code >= 400:
        return ""
    text = r.text
    if not text or len(text) < 40:
        return ""
    return text


# --------------------------------------------------------------------------- 规则

class RuleError(ValueError):
    pass


_FILTER_RE = re.compile(r"\[(不包含|包含|替换|排除)\s*:([^\]]*)\]\s*$")
_LIST_SPLIT = re.compile(r"[#\n]")


def _parse_rule(raw) -> tuple[str, str, list[tuple[str, str]]]:
    s = str(raw or "")
    filters: list[tuple[str, str]] = []
    while True:
        m = _FILTER_RE.search(s)
        if not m:
            break
        filters.append((m.group(1), m.group(2)))
        s = s[:m.start()].rstrip()
    if _EE in s:
        left, right = s.split(_EE, 1)
    else:
        left, right = s, ""
    return left, right, filters


def _clean(val: str) -> str:
    if not val:
        return ""
    val = _html.unescape(val)
    if "<" in val:
        val = re.sub(r"<[^>]+>", " ", val)
    val = re.sub(r"\s+", " ", val).strip()
    return val


def _apply_filters(val: str, filters) -> str:
    for kind, arg in filters:
        if kind in ("不包含", "排除"):
            for bad in _LIST_SPLIT.split(arg):
                bad = bad.strip()
                if bad and bad in val:
                    return ""
        elif kind == "包含":
            need = [x.strip() for x in _LIST_SPLIT.split(arg) if x.strip()]
            if need and not all(n in val for n in need):
                return ""
        elif kind == "替换":
            for pair in _LIST_SPLIT.split(arg):
                if "=>" in pair:
                    a, b = pair.split("=>", 1)
                    val = val.replace(a, b)
    return val


def cut(text: str, rule) -> str:
    """按 “左&&右” 在 text 里切出第一段文本。"""
    if not text or rule is None:
        return ""
    left, right, filters = _parse_rule(rule)
    if not left and not right:
        return ""
    i = text.find(left) if left else 0
    if i < 0:
        return ""
    start = i + len(left)
    if right:
        j = text.find(right, start)
        if j < 0:
            return ""
    else:
        j = len(text)
    val = text[start:j]
    if "<" in val and left and right:
        j2 = text.find(right)
        if j2 > 0:
            i2 = text.rfind(left, 0, j2)
            if i2 >= 0:
                cand = text[i2 + len(left):j2]
                if cand.strip() and "<" not in cand:
                    val = cand
    return _apply_filters(_clean(val), filters)


def cut_all(text: str, rule) -> list[str]:
    left, right, filters = _parse_rule(rule)
    if not left:
        return []
    out, pos = [], 0
    while True:
        i = text.find(left, pos)
        if i < 0:
            break
        start = i + len(left)
        j = text.find(right, start) if right else -1
        if j < 0:
            if right:
                break
            j = len(text)
        val = _apply_filters(_clean(text[start:j]), filters)
        if val:
            out.append(val)
        pos = max(j + len(right), start)
    return out


def _blocks(page: str, rule) -> list[str]:
    """按数组规则切块：每块 = 左标记到右标记（含右标记）的片段。"""
    left, right, _f = _parse_rule(rule)
    if not left:
        return []
    out, pos = [], 0
    while True:
        i = page.find(left, pos)
        if i < 0:
            break
        j = page.find(right, i + len(left)) if right else -1
        end = (j + len(right)) if j >= 0 else len(page)
        out.append(page[i:end])
        pos = max(end, i + len(left))
    return out


def _anchor_blocks(page: str, link_rule) -> list[str]:
    """无数组规则时的兜底：以链接规则命中处所在的 <a ...>…</a> 为一个条目块。"""
    left, right, _f = _parse_rule(link_rule)
    if not left:
        return []
    out, pos = [], 0
    while True:
        i = page.find(left, pos)
        if i < 0:
            break
        j = page.find(right, i + len(left)) if right else -1
        if j < 0:
            pos = i + len(left)
            continue
        j += len(right)
        a = page.rfind("<a", max(0, i - 1200), i)
        start = a if a >= 0 else i
        e = page.find("</a>", j)
        end = (e + 4) if e >= 0 else min(len(page), j + 200)
        out.append(page[start:end])
        pos = max(end, j)
    return out


_TEXT_NODE = re.compile(r">([^<>]{2,80})<")
_BAD_TITLE = re.compile(r"^[\s\d.+\-/]+$")


def _default_title(chunk: str) -> str:
    m = re.search(r'class="[^"]*(?:title|name)[^"]*"[^>]*>([^<]{1,80})<', chunk)
    if m and m.group(1).strip():
        return _clean(m.group(1))
    m = re.search(r'<a[^>]*title="([^"]{2,80})"', chunk)
    if m and m.group(1).strip():
        return _clean(m.group(1))
    best = ""
    for m in _TEXT_NODE.finditer(chunk):
        t = _clean(m.group(1))
        if not t or _BAD_TITLE.match(t):
            continue
        if t in ("首页", "HD", "HD国语", "HD中字", "更新至", "详情", "播放"):
            continue
        if len(t) > len(best):
            best = t
    return best


_JUNK_PATH = re.compile(
    r"\.(?:jpe?g|png|gif|webp|bmp|svg|ico|css|js|woff2?|ttf|eot)(?:[?#]|$)|/skin/|/static/",
    re.I)


def _usable_link(u: str) -> bool:
    """集链接必须是可抓取的页面：图片/样式/脚本地址不是剧集（部分配置的
    播放链接规则会把封面图、模板 JS 也切进来）。"""
    if not u.startswith(("http://", "https://")):
        return False
    return not _JUNK_PATH.search(u.split("?", 1)[0])


def _abs(base: str, href: str) -> str:
    href = (href or "").strip()
    if not href or href.startswith(("javascript:", "#")):
        return ""
    if href.startswith("//"):
        return "https:" + href
    return urljoin(base, href)


# --------------------------------------------------------------------------- 列表

def _item_rules(cfg: dict, *, search: bool = False) -> dict:
    if search:
        return {
            "arr": cfg.get("搜索数组") or cfg.get("数组") or "",
            "title": cfg.get("搜索标题") or cfg.get("标题") or "",
            "pic": cfg.get("搜索图片") or cfg.get("图片") or "",
            "link": cfg.get("搜索链接") or cfg.get("链接") or "",
            "sub": cfg.get("搜索副标题") or cfg.get("副标题") or "",
        }
    return {
        "arr": cfg.get("数组") or "",
        "title": cfg.get("标题") or "",
        "pic": cfg.get("图片") or "",
        "link": cfg.get("链接") or "",
        "sub": cfg.get("副标题") or "",
    }


_LIST_JUNK_TITLE = re.compile(
    r"var\s|function\s|=|登录|注册|首页|导航|影视大全|电影网|网盘|APP下载|客户端|返回顶部|更多",
    re.I)
_IMG_RE = re.compile(r"\.(?:jpe?g|png|gif|webp|bmp)(?:[?#]|$)", re.I)


def _valid_detail_url(u: str, base: str) -> bool:
    """列表条目必须是详情/播放页：导航链接（/dianshiju、首页）没有数字路径，
    图标/字体链接是静态资源，二者都不算条目。"""
    if not u.startswith(("http://", "https://")) or not _usable_link(u):
        return False
    if u.rstrip("/") == base.rstrip("/"):
        return False
    path = u.split("?", 1)[0].split("#", 1)[0]
    return bool(re.search(r"\d", path.rsplit("/", 1)[-1] or "")) or bool(
        re.search(r"/\d{2,}(?:[/.-]|$)", path))


def _valid_title(t: str) -> bool:
    t = (t or "").strip()
    if len(t) < 2 or len(t) > 40 or _BAD_TITLE.match(t):
        return False
    if t in _NAV_WORDS or _LIST_JUNK_TITLE.search(t):
        return False
    return "<" not in t and "www." not in t.lower()


def parse_list(page: str, cfg: dict, base: str, *, search: bool = False) -> list[dict]:
    rules = _item_rules(cfg, search=search)
    blocks = _blocks(page, rules["arr"]) if rules["arr"] else []
    fallback = not blocks
    if not blocks:
        blocks = _anchor_blocks(page, rules["link"] or 'href="&&"')
    cat_names = {c["type_name"] for c in _cats(cfg)}
    out, seen = [], set()
    for b in blocks:
        href = cut(b, rules["link"]) if rules["link"] else ""
        url = _abs(base, href)
        if not url or url in seen or not _valid_detail_url(url, base):
            continue
        seen.add(url)
        title = cut(b, rules["title"]) if rules["title"] else ""
        if not title:
            title = _default_title(b)
        if not _valid_title(title) or title in cat_names:
            continue
        pic = cut(b, rules["pic"]) if rules["pic"] else ""
        pic_url = _abs(base, pic) if pic else ""
        if pic_url and not _IMG_RE.search(pic_url):
            pic_url = ""
        sub = cut(b, rules["sub"]) if rules["sub"] else ""
        out.append({"vod_id": url, "vod_name": title,
                    "vod_pic": pic_url,
                    "vod_remarks": sub})
    # 数组规则没命中时只能靠链接兜底，导航页/登录页会切出一堆假条目；
    # 数量太少说明不是列表页，宁可返回空也不要污染搜索与影院。
    if fallback and len(out) < 5:
        return []
    return out


def _cats(cfg: dict) -> list[dict]:
    raw = str(cfg.get("分类") or "")
    out = []
    for part in raw.split("#"):
        part = part.strip()
        if not part:
            continue
        if "$" in part:
            name, tid = part.split("$", 1)
        else:
            name, tid = part, part
        name, tid = name.strip(), tid.strip()
        if name:
            out.append({"type_id": tid or name, "type_name": name})
    return out


_PH = re.compile(r"\{(cateId|catePg|area|by|class|year|lang|wd|keyword)\}")


def _fill(tpl: str, values: dict) -> str:
    def one(m):
        return str(values.get(m.group(1), ""))
    return _PH.sub(one, tpl)


def home(cfg: dict) -> dict:
    return {"class": _cats(cfg)}


def category(cfg: dict, tid: str, pg=1, extend: dict | None = None) -> list[dict]:
    tpl = str(cfg.get("分类url") or "")
    home_url = str(cfg.get("主页url") or "")
    if not tpl:
        return []
    values = {"cateId": tid, "catePg": pg or 1, "area": "", "by": "", "class": "",
              "year": "", "lang": "", "wd": "", "keyword": ""}
    for k, v in (extend or {}).items():
        values[str(k)] = v
    url = _fill(tpl, values)
    page = fetch(url, referer=home_url)
    if not page:
        return []
    return parse_list(page, cfg, url)


_SEARCH_PATTERNS = (
    "/index.php/vod/search.html?wd={kw}",
    "/vodsearch/{kw}----------{pg}---.html",
    "/search.php?searchword={kw}",
    "/search/{kw}/page/{pg}.html",
    "/search?wd={kw}",
)


def search(cfg: dict, keyword: str, quick: bool = False, pg=1) -> list[dict]:
    kw = str(keyword or "").strip()
    if not kw:
        return []
    home_url = str(cfg.get("主页url") or "")
    mode = str(cfg.get("搜索模式") or "1")
    url = ""
    tpl = str(cfg.get("搜索url") or "").strip()
    if tpl:
        url = _fill(tpl, {"wd": quote(kw), "keyword": quote(kw), "catePg": pg or 1,
                          "keyword": quote(kw), "cateId": "", "area": "", "by": "",
                          "class": "", "year": "", "lang": ""})
    elif mode == "0":
        suffix = str(cfg.get("搜索后缀") or "/search/")
        url = home_url.rstrip("/") + suffix + quote(kw)
    else:
        origin = "{0.scheme}://{0.netloc}".format(urlsplit(home_url))
        tried = []
        for pat in _SEARCH_PATTERNS:
            u = origin + pat.format(kw=quote(kw), pg=pg or 1)
            page = fetch(u, referer=home_url)
            if not page:
                continue
            items = parse_list(page, cfg, u, search=True)
            if items:
                return items
            tried.append(u)
        # 分类页兜底：部分站点把搜索词当分类页参数
        for tid in ("", "search"):
            _ = tid
        return []
    page = fetch(url, referer=home_url)
    if not page:
        return []
    items = parse_list(page, cfg, url, search=True)
    if not items and tpl:
        # 搜索模板返回空多为被拦截，退回 _SEARCH_PATTERNS 再试一次
        origin = "{0.scheme}://{0.netloc}".format(urlsplit(home_url))
        for pat in _SEARCH_PATTERNS:
            u = origin + pat.format(kw=quote(kw), pg=pg or 1)
            page2 = fetch(u, referer=home_url)
            if not page2:
                continue
            items = parse_list(page2, cfg, u, search=True)
            if items:
                break
    return items


# --------------------------------------------------------------------------- 详情

_DETAIL_FIELDS = {
    "vod_year": ("影片年代", "年代"),
    "vod_area": ("影片地区", "地区"),
    "vod_class": ("影片类型", "类型"),
    "vod_director": ("导演",),
    "vod_actor": ("主演",),
    "vod_content": ("简介",),
    "vod_pic": ("图片",),
    "vod_name": ("标题",),
}


def _detail_meta(page: str, cfg: dict) -> dict:
    meta = {}
    for field, keys in _DETAIL_FIELDS.items():
        for k in keys:
            rule = cfg.get(k)
            if not rule:
                continue
            val = cut(page, rule)
            if val:
                meta[field] = val
                break
    return meta


def _episode_chunks(cfg: dict, block: str, link_rule: str) -> list[str]:
    arr = str(cfg.get("播放列表") or "").strip()
    if arr:
        bl = _blocks(block, arr)
        if bl:
            return bl
    if link_rule:
        return _anchor_blocks(block, link_rule)
    return []


_NAV_WORDS = {"首页", "首页 ", "最新", "排行", "专题", "留言", "导航", "登录", "注册",
              "电影", "电视剧", "综艺", "动漫", "全部", "更多", "搜索"}


def detail_title(page: str, cfg: dict, meta: dict | None = None) -> str:
    """详情页标题：优先 h1（配置里的 标题 规则是给列表页用的），其次 <title>。"""
    m = re.search(r"<h1[^>]*>(.*?)</h1>", page, re.S)
    if m:
        t = _clean(re.sub(r"<[^>]+>", " ", m.group(1)))
        if t and t not in _NAV_WORDS and len(t) <= 80:
            return t
    cand = (meta or {}).get("vod_name") or ""
    if cand and cand not in _NAV_WORDS and "<" not in cand:
        return cand
    m = re.search(r"<title[^>]*>(.*?)</title>", page, re.S)
    if m:
        t = _clean(m.group(1))
        t = re.split(r"[-_|—]", t, 1)[0].strip() or t
        t = re.sub(r"(在线观看|免费观看|高清|全集|完整版|在线播放)", "", t).strip()
        if t:
            return t
    return cand


def parse_detail(page: str, cfg: dict, url: str) -> dict:
    meta = _detail_meta(page, cfg)
    title = detail_title(page, cfg, meta)
    link_rule = str(cfg.get("播放链接") or 'href="&&"')
    ep_title_rule = str(cfg.get("播放标题") or "")

    line_blocks: list[tuple[str, str]] = []
    lrule = str(cfg.get("线路数组") or "").strip()
    if str(cfg.get("线路二次截取") or "").strip():
        page2 = cut(page, cfg.get("线路二次截取"))
        if page2:
            page = page2
    # 线路块：优先 播放数组（多数配置用它直接切线路），否则用 线路数组；
    # 两者都没有时整页当作单线路。
    blocks = _blocks(page, str(cfg.get("播放数组") or ""))
    if not blocks and lrule:
        blocks = _blocks(page, lrule)
    if blocks:
        ttl = str(cfg.get("线路标题") or "")
        labels = cut_all(page, ttl) if ttl else []
        # 线路标签（页头 tab）与线路内容块通常分处两地，数量一致才能按下标配对；
        # 数量不一致说明 tab 里混进了别处同名 li（如冷曦影视 66 vs 12），此时按序编号。
        paired = len(labels) == len(blocks)
        for idx, b in enumerate(blocks):
            label = labels[idx] if paired else ""
            if not label or label in _NAV_WORDS:
                label = "线路%d" % (idx + 1)
            line_blocks.append((label, b))
    else:
        line_blocks.append(("线路1", page))

    play_from, play_url = [], []
    for label, block in line_blocks:
        eps, seen = [], set()
        for chunk in _episode_chunks(cfg, block, link_rule):
            href = cut(chunk, link_rule)
            u = _abs(url, href)
            # 规则切到的第一个 href 可能是导航/封面，逐个候选里挑真正的集页面
            if not u or not _valid_detail_url(u, url):
                for cand in re.findall(r'href="([^"]{2,300})"', chunk):
                    cu = _abs(url, cand)
                    if _valid_detail_url(cu, url):
                        u = cu
                        break
            if not u or not _valid_detail_url(u, url) or u in seen or (u.rstrip("/") == url.rstrip("/")):
                continue
            seen.add(u)
            t = cut(chunk, ep_title_rule) if ep_title_rule else ""
            if not t:
                t = _default_title(chunk) or ("第%d集" % (len(eps) + 1))
            eps.append({"name": t[:40], "url": u})
        if not eps:
            continue
        # 同名线路去重（同一批集重复出现时只保留第一个）
        play_from.append(label)
        play_url.append(eps)
    if not play_from and _valid_detail_url(url, url):
        # 很多心魔站点的"详情"本身就是第一集播放页（/play/<id>），单集直出
        play_from.append("线路1")
        play_url.append([{"name": title or "正片", "url": url}])
    if not play_from:
        return {}
    seen_keys, uniq_from, uniq_url = set(), [], []
    for label, eps in zip(play_from, play_url):
        sig = (label, eps[0]["url"] if eps else "")
        if sig in seen_keys:
            continue
        seen_keys.add(sig)
        uniq_from.append(label)
        uniq_url.append("#".join("%s$%s" % (e["name"], e["url"]) for e in eps))
    return {
        "vod_id": url,
        "vod_name": title,
        "vod_pic": meta.get("vod_pic", ""),
        "vod_year": meta.get("vod_year", ""),
        "vod_area": meta.get("vod_area", ""),
        "vod_remarks": meta.get("vod_class", ""),
        "vod_actor": meta.get("vod_actor", ""),
        "vod_director": meta.get("vod_director", ""),
        "vod_content": meta.get("vod_content", ""),
        "vod_play_from": "$$$".join(uniq_from),
        "vod_play_url": "$$$".join(uniq_url),
    }


def detail(cfg: dict, vod_id: str) -> dict:
    url = str(vod_id or "").strip()
    if not url.startswith(("http://", "https://")):
        return {}
    page = fetch(url, referer=str(cfg.get("主页url") or ""))
    if not page:
        return {}
    return parse_detail(page, cfg, url)


# --------------------------------------------------------------------------- 播放

_MEDIA_RE = re.compile(
    r"https?://[^\"'\\\s<>/]+/[^\"'\\\s<>]*?\.(?:m3u8|mp4|flv|mkv|avi|mov|ts|m4a)(?:\?[^\"'\\\s<>]*)?",
    re.I)
_IFRAME_RE = re.compile(r'<iframe[^>]+src\s*=\s*["\']([^"\']{8,600})["\']', re.I)
_URL_JSON_RE = re.compile(r'["\']url["\']\s*:\s*["\']([^"\']{8,400})["\']', re.I)
_PLAYER_RE = re.compile(r"player_aaaa\s*=\s*(\{.*?\})\s*</script>", re.S)


def _b64(s: str) -> str:
    try:
        pad = "=" * (-len(s) % 4)
        return base64.b64decode(s + pad).decode("utf-8", "ignore")
    except Exception:
        return ""


_PLAY_ATTR_RE = re.compile(r'data-(?:play|url|link|src)\s*=\s*"([^"]{8,4000})"')


def _decode_play_attr(val: str) -> str:
    """心魔模板把播放地址做 base64 混淆，前面垫若干字符（实际垫几位因模板而异）。"""
    val = (val or "").strip()
    if val.startswith(("http://", "https://")):
        return val
    for skip in range(0, 5):
        s = val[skip:]
        try:
            raw = base64.b64decode(s + "=" * (-len(s) % 4))
            txt = raw.decode("utf-8", "ignore")
        except Exception:
            continue
        m = _MEDIA_RE.search(txt)
        if m:
            return m.group(0)
    return ""


def _sniff_media(page: str, base: str, words: list[str]) -> str:
    for m in _PLAY_ATTR_RE.finditer(page):
        u = _decode_play_attr(m.group(1))
        if u:
            return u
    for u in _MEDIA_RE.findall(page):
        low = u.lower()
        if any(w and w.lower() in low for w in words):
            return _html.unescape(u)
    m = _PLAYER_RE.search(page)
    if m:
        try:
            obj = json.loads(m.group(1))
        except Exception:
            obj = {}
        u = str(obj.get("url") or "")
        enc = str(obj.get("encrypt") or "")
        if u and enc in ("1", "2"):
            u = _b64(u)
        if u.startswith("http"):
            return u
    for m in _URL_JSON_RE.finditer(page):
        u = _html.unescape(m.group(1)).replace("\\/", "/")
        if u.startswith("http") and any(w and w.lower() in u.lower() for w in words):
            return u
    m = _MEDIA_RE.search(page)
    if m:
        return _html.unescape(m.group(0))
    return ""


def _sniff_iframe(page: str, base: str, words: list[str]) -> str:
    for m in _IFRAME_RE.finditer(page):
        src = _abs(base, _html.unescape(m.group(1)))
        if not src.startswith("http") or not _usable_link(src):
            continue
        sub = fetch(src, referer=base)
        if not sub:
            continue
        u = _sniff_media(sub, src, words)
        if u and _MEDIA_RE.match(u):
            return u
    return ""


def play(cfg: dict, flag: str, vid: str) -> dict:
    url = str(vid or "").strip()
    if not url.startswith(("http://", "https://")):
        return {}
    words = [w.strip() for w in str(cfg.get("嗅探词") or ".m3u8#.mp4").split("#") if w.strip()]
    low = url.lower().split("?", 1)[0]
    if str(cfg.get("直接播放") or "") in ("1", "true", "是") and any(
            low.endswith(w.lower()) for w in words):
        return {"url": url, "header": {"User-Agent": _UA}, "parse": 0}
    try:
        page = fetch(url, referer=str(cfg.get("主页url") or ""))
    except Exception:
        return {}
    if not page:
        return {}
    if str(cfg.get("播放二次截取") or "").strip():
        page = cut(page, cfg.get("播放二次截取")) or page
    media = _sniff_media(page, url, words)
    if not media or not _MEDIA_RE.match(media):
        # 多数心魔模板的播放页只放一个播放器 iframe，真实地址在 iframe 页面里
        media = _sniff_iframe(page, url, words)
    if not media or not _MEDIA_RE.match(media):
        return {}
    hdr = {"User-Agent": _UA, "Referer": url}
    return {"url": media, "header": hdr, "parse": 0}
