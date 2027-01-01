#!/usr/bin/env python3
"""HLS(m3u8) 广告分片过滤 —— 移植 TVBox / OK影视 Pro 的 `rules` 去广告机制。

两层数据来源：
1. 订阅自带规则：TVBox 配置顶层 ``rules: [{name, hosts:[], regex:[]}]``。导入订阅时
   由本模块合并持久化（去重），播放时按当前 m3u8 URL 的 host 命中对应规则。
2. 内置通用规则/启发式：不依赖订阅，按标准广告标记（SCTE-35 CUE/DATERANGE）、
   广告片段 URL 关键字（/ad/、/ads/、advert、sponsor、redtraffic、guanggao 等）
   以及可疑的极短分片做安全清理。

每条 ``regex`` 既可能是：
- 纯时长（如 ``5.480000``）：删除匹配该 EXTINF 时长的分片（TVBox 行为）；
- 含 ``#EXT...`` 的完整正则：直接在整段 m3u8 上做 DOTALL 替换。

安全原则：任何规则异常/结果明显损坏（剩余媒体分片为 0）时，回退原始列表，
绝不因为去广告导致无法播放。
"""
from __future__ import annotations
import state_paths

import asyncio
import json
import re
import threading
import time
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import config as _cfg

# ---- 持久化 --------------------------------------------------------------
_STATE_DIR = Path(state_paths.state_path())
_RULES_FILE = _STATE_DIR / "ad_rules.json"   # 订阅合并来的去广告规则
_ENABLE_KEY = "ad_filter_enabled"            # 总开关存 config.json

_lock = threading.RLock()

# ---- 内置启发式 ----------------------------------------------------------
# 广告分片 URL 关键字（小写子串）。命中 EXTINF 后的 URL 即删该分片。
_AD_URL_HINTS = (
    "/ad/", "/ads/", "/adjump", "/advert", "/advertisement", "/advideo",
    "sponsor", "redtraffic", "guanggao", "/gg/", "preroll", "/promo/",
    "adsegment", "/adevent", "/vast", "openx", "/insertad", "adservice",
)
# SCTE-35 / 标准广告插播标记
_CUE_OUT = ("#EXT-X-CUE-OUT", "#EXT-X-CUE-OUT-CONT", "#EXT-X-DATERANGE",
            "#EXT-X-SCTE35", "#EXT-OATCLS-SCTE35", "#EXT-X-CUE-SPAN")
_CUE_IN = ("#EXT-X-CUE-IN",)
_CUE_SKIP_TAGS = ("#EXT-X-ASSET", "#EXT-X-CUE", "#EXT-X-SCTE35",
                  "#EXT-OATCLS-SCTE35")
# 纯时长：匹配 5.480000 这类数字（允许整数/小数）
_PURE_DURATION = re.compile(r"^\d+(?:\.\d+)?$")
# EXTINF 时长
_EXTINF_DUR = re.compile(r"#EXTINF:([\d.]+)")


def enabled() -> bool:
    """总开关，默认开启；可在管理页关闭。"""
    try:
        return bool(_cfg.config.peek().get(_ENABLE_KEY, True))
    except Exception:
        return True


def set_enabled(on: bool) -> None:
    _cfg.config.save({_ENABLE_KEY: bool(on)})


def _load_rules() -> list[dict]:
    try:
        if _RULES_FILE.exists():
            r = json.loads(_RULES_FILE.read_text(encoding="utf-8"))
            return r if isinstance(r, list) else []
    except Exception:
        pass
    return []


def _save_rules(rules: list[dict]) -> None:
    _STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = _RULES_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(rules, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    tmp.replace(_RULES_FILE)


def stats() -> dict:
    with _lock:
        rules = _load_rules()
    hosts = set()
    n_regex = 0
    for r in rules:
        hosts.update(r.get("hosts") or [])
        n_regex += len(r.get("regex") or [])
    return {"enabled": enabled(), "rule_groups": len(rules),
            "hosts": sorted(hosts), "regex_count": n_regex}


def _norm_group(g: dict) -> dict | None:
    if not isinstance(g, dict):
        return None
    hosts = [str(h).strip().lower() for h in (g.get("hosts") or []) if str(h).strip()]
    regex = [str(x) for x in (g.get("regex") or []) if str(x).strip()]
    name = str(g.get("name") or (hosts[0] if hosts else "")).strip()
    if not regex:
        return None
    return {"name": name, "hosts": hosts, "regex": regex}


def merge_subscription_rules(rules) -> int:
    """导入订阅时合并顶层 rules；按 (hosts集合, regex集合) 去重。返回新增组数。"""
    if not isinstance(rules, list):
        return 0
    with _lock:
        cur = _load_rules()

        def sig(g):
            return (tuple(sorted(g.get("hosts") or [])),
                    tuple(g.get("regex") or []))

        existing = {sig(g) for g in cur}
        added = 0
        for raw in rules:
            g = _norm_group(raw)
            if not g:
                continue
            s = sig(g)
            if s in existing:
                continue
            existing.add(s)
            cur.append(g)
            added += 1
        if added:
            _save_rules(cur)
        return added


def replace_rules(rules) -> int:
    """管理页整体替换（清洗非法项）。返回保留组数。"""
    out = []
    for raw in (rules if isinstance(rules, list) else []):
        g = _norm_group(raw)
        if g:
            out.append(g)
    with _lock:
        _save_rules(out)
    return len(out)


def _host_matches(hosts: list[str], media_url: str) -> bool:
    try:
        host = urlsplit(media_url).netloc.lower()
    except Exception:
        host = ""
    if not host:
        return False
    # 去掉端口
    host_no_port = host.split(":", 1)[0]
    labels = [p for p in host_no_port.split(".") if p]
    for raw in hosts:
        h = str(raw or "").strip().lower().lstrip(".")
        if not h:
            continue
        # 完整域名 / 域名后缀：vip.ffzy 命中 vip.ffzy.com
        if (host == h or host_no_port == h
                or host_no_port.endswith("." + h)
                or host_no_port.startswith(h + ".")):
            return True
        # 短域名片段按 DNS 标签边界匹配："c1" 只命中 c1.xxx，
        # 不再用裸子串把 pic1.mgzywpic.com 误判成暴风源（会触发
        # 该源的重正则，在长清单上灾难性回溯并卡死事件循环）。
        if "." not in h:
            for lab in labels:
                if lab == h:
                    return True
                if len(h) >= 3 and (lab.startswith(h) or lab.endswith(h)):
                    return True
                if h in lab.split("-"):
                    return True
    return False


def _rules_for(media_url: str) -> list[str]:
    pat: list[str] = []
    with _lock:
        for g in _load_rules():
            if _host_matches(g.get("hosts") or [], media_url):
                pat.extend(g.get("regex") or [])
    return pat


_LITERAL_RUN = re.compile(r"[A-Za-z0-9_]{4,}")


def _literal_anchors(pat: str) -> list[str]:
    """取规则里必然出现的字面量，用于替换前做 O(n) 预检。

    含分组/分支的规则直接返回空（无法证明字面量必然出现），保持原语义。
    暴风等源带 `#EXTINF.*?adjump.*?` 这条 DOTALL 规则，在 1700+ 分片的
    清单上若无 `adjump`，re.sub 会做指数级回溯，足以卡死整个事件循环；
    只要任一必然字面量不在文本里，这条规则就不可能命中，直接跳过。
    """
    if "|" in pat or "(" in pat:
        return []
    return _LITERAL_RUN.findall(pat)


def _apply_host_regex(text: str, patterns: list[str]) -> str:
    """对命中 host 的 TVBox 规则逐条 DOTALL 替换。"""
    for pat in patterns:
        pat = pat.strip()
        if not pat:
            continue
        anchors = _literal_anchors(pat)
        if anchors and any(a not in text for a in anchors):
            # 某个必然字面量不在清单里，re.sub 不可能命中；跳过可避免
            # 长清单上的指数级回溯（实测会永久占满事件循环）。
            continue
        try:
            if _PURE_DURATION.match(pat):
                # 删除“EXTINF 时长恰为该值”的分片（EXTINF 行 + 紧随的 URL 行）。
                text = _drop_segments_by_duration(text, {float(pat)})
            else:
                text = re.sub(pat, "", text, flags=re.S)
        except re.error:
            # 个别源的正则在 Python 引擎不兼容（如占有量词）：忽略该条，不影响其它
            continue
        except Exception:
            continue
    return text


def _drop_segments_by_duration(text: str, durations: set[float],
                               tol: float = 0.02) -> str:
    lines = text.splitlines()
    out: list[str] = []
    i = 0
    n = len(lines)
    while i < n:
        ln = lines[i]
        m = _EXTINF_DUR.search(ln)
        if m:
            try:
                d = float(m.group(1))
            except ValueError:
                d = -1.0
            hit = any(abs(d - x) <= tol for x in durations)
            if hit and i + 1 < n and not lines[i + 1].startswith("#"):
                i += 2  # 跳过 EXTINF + 分片URL
                continue
        out.append(ln)
        i += 1
    return "\n".join(out)


def _apply_heuristic(text: str) -> tuple[str, int]:
    """不依赖订阅规则的通用清理。返回 (新文本, 删除分片数)。"""
    lines = text.splitlines()
    out: list[str] = []
    i = 0
    n = len(lines)
    removed = 0
    in_cue = False

    def next_url_index(start: int) -> int:
        j = start
        while j < n and (lines[j].startswith("#") or not lines[j].strip()):
            j += 1
        return j

    while i < n:
        ln = lines[i]
        s = ln.strip()

        # SCTE-35 广告区间
        if any(s.startswith(t) for t in _CUE_OUT):
            in_cue = True
            i += 1
            continue
        if any(s.startswith(t) for t in _CUE_IN):
            in_cue = False
            i += 1
            continue
        if any(s.startswith(t) for t in _CUE_SKIP_TAGS):
            i += 1
            continue
        if in_cue:
            # 广告区间内吞掉 EXTINF+URL；但加密密钥与初始化 MAP 必须保留，
            # 否则删除广告后剩余正片无法解密/初始化（LibreTV 同样保留 KEY/MAP）。
            if s.startswith("#EXT-X-KEY") or s.startswith("#EXT-X-MAP"):
                out.append(ln)
                i += 1
                continue
            if s.startswith("#EXTINF"):
                removed += 1
                i += 2
                continue
            i += 1
            continue

        # 广告 URL 关键字：删 EXTINF+URL
        if s.startswith("#EXTINF"):
            j = next_url_index(i + 1)
            if j < n:
                url = lines[j].strip().lower()
                if any(k in url for k in _AD_URL_HINTS):
                    removed += 1
                    # 连带紧邻的 DISCONTINUITY 由后续孤立标签清理
                    i = j + 1
                    continue
        out.append(ln)
        i += 1

    # 清理因此产生的孤立/重复 DISCONTINUITY（成对的间断标记保留一个即可）
    cleaned: list[str] = []
    for ln in out:
        if ln.strip() == "#EXT-X-DISCONTINUITY":
            if cleaned and cleaned[-1].strip() == "#EXT-X-DISCONTINUITY":
                continue
        cleaned.append(ln)
    return "\n".join(cleaned), removed


def _segment_url_count(text: str) -> int:
    c = 0
    for ln in text.splitlines():
        s = ln.strip()
        if s and not s.startswith("#"):
            c += 1
    return c


# ---- 播放时动态检测（OK影视 Pro 式：当下分析分片序列识别广告段） ----------
def _dynamic_enabled() -> bool:
    try:
        return bool(_cfg.config.peek().get("ad_filter_dynamic", True))
    except Exception:
        return True


def _host_of(url: str) -> str:
    try:
        return urlsplit(url.strip()).netloc.lower().split(":", 1)[0]
    except Exception:
        return ""


def _ad_like_duration(total: float) -> bool:
    return 10.0 <= total <= 180.0


def _dir_prefix_of(url: str, base: str = "") -> str:
    """分片 URL 的目录指纹：优先“8 位日期段 + 紧随目录”，否则取路径前两级。

    传 base（当前 m3u8 地址）可把相对分片名解析成绝对路径，否则这类裸文件名
    无法判断目录，直接返回空串。
    """
    u = (url or "").strip()
    if not u:
        return ""
    if base and not u.startswith(("http://", "https://")):
        try:
            u = urljoin(base, u)
        except Exception:  # noqa: BLE001
            pass
    try:
        path = urlsplit(u).path
    except Exception:  # noqa: BLE001
        return ""
    parts = [x for x in path.split("/") if x]
    if len(parts) <= 1:      # 只有文件名，没有目录信息
        return ""
    for i, seg in enumerate(parts):
        if len(seg) == 8 and seg.isdigit():
            tail = parts[i + 1] if i + 1 < len(parts) else ""
            return "/" + "/".join(parts[:i + 1]) + ("/" + tail if tail else "")
    return "/" + "/".join(parts[:2])


def _median(values: list[int]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    return float(ordered[len(ordered) // 2])


def _lead_group_looks_routine(lead_size: int,
                               other_sizes: list[int]) -> bool:
    """片头组防误判（独立实现，思路对齐 LibreTV 的中位数保护）。

    采集站常把正片按固定块切分并在每个衔接处打 DISCONTINUITY，这种“片头组”
    与后续组的分片规模接近，是常规封装边界而非广告。若片头组分片数与后续各
    组中位数之差不超过 max(3, 中位数的一半)，判定为常规封装，不应删除。
    """
    if lead_size <= 0 or not other_sizes:
        return False
    median = _median(other_sizes)
    if median <= 0:
        return False
    return abs(lead_size - median) <= max(3.0, median * 0.5)


def _split_segments(lines: list[str]):
    """把 m3u8 行解析为 (segs[(dur,url)], blocks[[seg_idx...]])。
    块以 #EXT-X-DISCONTINUITY 为界。"""
    n = len(lines)
    segs: list[tuple[float, str]] = []
    blocks: list[list[int]] = [[]]
    i = 0
    while i < n:
        st = lines[i].strip()
        if st == "#EXT-X-DISCONTINUITY":
            if blocks[-1]:
                blocks.append([])
            i += 1
            continue
        if st.startswith("#EXTINF"):
            m = _EXTINF_DUR.search(st)
            dur = float(m.group(1)) if m else 0.0
            j = i + 1
            while j < n and (lines[j].strip().startswith("#") or not lines[j].strip()):
                j += 1
            url = lines[j].strip() if j < n else ""
            blocks[-1].append(len(segs))
            segs.append((dur, url))
            i = j + 1
            continue
        i += 1
    blocks = [b for b in blocks if b]
    return segs, blocks


def _url_island_key(url: str, mode: str) -> str:
    try:
        parts = urlsplit(url.strip())
    except Exception:
        return ""
    host = (parts.netloc or "").lower().split(":", 1)[0]
    path = parts.path or ""
    if mode == "host":
        return host
    if mode == "dir":
        return path.rsplit("/", 1)[0]
    if mode == "ext":
        return path.rsplit(".", 1)[-1].lower() if "." in path else ""
    return host


def _detect_island_segments(segs: list[tuple[float, str]],
                            blocks: list[list[int]] | None = None) -> set[int]:
    """识别“回到正文”的插播岛：正文宿主/目录 → 另一组连续分片 → 回到正文。

    只看结构，不读分片内容，因而零网络、可在起播清单里同步执行。要求岛内
    至少 2 片、4~120 秒、≥3/4 分片属于同一非正文键，且岛前后都回到正文
    （片头岛允许前方无正文）；尾部整体换 CDN 属正常容灾，不删。
    """
    n = len(segs)
    if n < 8:
        return set()
    total_dur = sum(max(0.0, d) for d, _ in segs) or 1.0
    drop: set[int] = set()
    for mode in ("host", "dir"):
        keys = [_url_island_key(u, mode) for _d, u in segs]
        tally: dict[str, int] = {}
        for k in keys:
            if k:
                tally[k] = tally.get(k, 0) + 1
        if not tally:
            continue
        dom, dom_n = max(tally.items(), key=lambda kv: kv[1])
        # 正文键覆盖率太低说明这本身是多 CDN 轮询，跳过该模式
        if dom_n / n < 0.5:
            continue
        i = 0
        while i < n:
            k = keys[i]
            if not k or k == dom:
                i += 1
                continue
            j = i
            while j < n and keys[j] == k:
                j += 1
            prev_ok = i == 0 or keys[i - 1] == dom
            next_ok = j >= n or keys[j] == dom
            # 只有“回到正文”的中间岛 / 片头岛可信；尾部换 CDN 不删
            # 必须“回到正文”才可信：尾部整段换 CDN 是容灾，不删。
            if not (j < n and next_ok and (prev_ok or i == 0)):
                i = j
                continue
            run = segs[i:j]
            rdur = sum(max(0.0, d) for d, _ in run)
            # 片头岛沿用中位数保护：片头块与后续块规模接近时属常规封装，
            # 不是广告（否则每个多段封装的剧集都会掉开头）。
            routine_lead = False
            if i == 0 and blocks:
                others = [len(b) for b in blocks if b and b[0] >= j]
                routine_lead = _lead_group_looks_routine(len(run), others)
            if (not routine_lead and 2 <= len(run) <= 20
                    and 4.0 <= rdur <= 120.0
                    and rdur / total_dur <= 0.25):
                drop.update(range(i, j))
            i = j
    # 总体护栏：一次最多删 20% 分片 / 25% 时长
    if not drop:
        return set()
    if len(drop) / n > 0.20:
        return set()
    drop_dur = sum(max(0.0, segs[i][0]) for i in drop)
    if drop_dur / total_dur > 0.25:
        return set()
    return drop


# ---- 结构启发式：编号/KEY 三明治、孤立短块、组合信号 -------------------
# 思路参考公开的 HLS 广告切片启发式（编号三明治、SSAI KEY 三明治、孤立短块
# 加佐证、多信号组合、30% 放弃阀、只删不改的安全器），全部为独立 Python 实现，
# 不复制任何第三方源码。所有判断只读播放列表文本，零网络、零分片探测。
_AD_STRONG_PATH_RE = re.compile(
    r"adjump|/ads?(/|_|\?|$)|/adv(/|_|\?|$)|/advert(?:ise|isement)?s?(/|_|\?|$)|"
    r"adcreative|adbridge|adsegment|adplayer|popunder|/adzone", re.I)
_AD_BLOCK_MAX_DURATION = 90.0
_AD_D_OTHER_MIN_DURATION = 30.0
_AD_D_MAX_SEGS = 6
_AD_D_MAX_DURATION = 45.0
_AD_T2_THRESHOLD = 1.5
_AD_T2_MIN_SIGNALS = 2


def _tail_index(uri: str) -> int | None:
    """文件名末尾数字（编号三明治用）；解析不了返回 None。"""
    try:
        name = uri.split("?", 1)[0].rsplit("/", 1)[-1]
    except Exception:
        return None
    m = re.search(r"(\d+)\.[^.]+$", name)
    return int(m.group(1)) if m else None


def _dir_of(uri: str) -> str:
    try:
        return uri.split("?", 1)[0].rsplit("/", 1)[0] + "/"
    except Exception:
        return ""


def _digit_pattern(uri: str) -> str:
    """文件名命名指纹：路径最后两段里的数字统一替换为 #。"""
    try:
        path = uri.split("?", 1)[0]
        parts = [p for p in path.split("/") if p]
        return re.sub(r"\d+", "#", "/".join(parts[-2:]))
    except Exception:
        return ""


def _has_fractional_duration(segs: list[dict], idxs: list[int]) -> bool:
    """是否存在帧率型非终止小数时长（如 4.866667），正片通常是整秒/短小数。"""
    for i in idxs:
        d = segs[i].get("dur") or 0.0
        if d > 0 and abs(d * 1000.0 - round(d * 1000.0)) > 1e-6:
            return True
    return False


def _mode_of(counter: dict) -> str:
    best, best_n = "", 0
    for k, v in counter.items():
        if v > best_n:
            best, best_n = k, v
    return best


def _parse_media_model(lines: list[str]) -> dict:
    """把媒体清单解析成带标签归属的模型：分片、DIS 分块、有效 KEY/MAP。

    与 _split_segments 的区别是保留每个分片前/后的标签，供“只删广告、保留
    正片 KEY/MAP”的重建使用。只处理媒体清单；master/BYTERANGE 由调用方跳过。
    """
    entries: list[dict] = []
    header: list[str] = []
    pending_tags: list[str] = []
    pending_disc = 0
    pending_dur = 0.0
    pending_extinf = ""
    active_key = ""
    active_key_uri = ""
    active_key_none = False
    active_map = ""
    has_endlist = False
    has_byterange = False
    seen_seg = False

    def key_state(line: str) -> None:
        nonlocal active_key, active_key_uri, active_key_none
        if re.search(r"METHOD=NONE", line, re.I):
            active_key_none = True
            active_key_uri = ""
        else:
            m = re.search(r'URI="([^"]+)"', line)
            active_key_none = False
            active_key_uri = m.group(1) if m else ""
        active_key = line

    i, n = 0, len(lines)
    while i < n:
        raw = lines[i]
        s = raw.strip()
        if not s:
            i += 1
            continue
        if s == "#EXT-X-DISCONTINUITY":
            pending_disc += 1
            i += 1
            continue
        if s.startswith("#EXT-X-ENDLIST"):
            has_endlist = True
        if s.startswith("#EXT-X-BYTERANGE"):
            has_byterange = True
        if s.startswith("#EXTINF"):
            m = _EXTINF_DUR.search(s)
            pending_dur = float(m.group(1)) if m else 0.0
            pending_extinf = raw
            j = i + 1
            post: list[str] = []
            while j < n and lines[j].strip().startswith("#"):
                ps = lines[j].strip()
                if ps.startswith("#EXT-X-BYTERANGE"):
                    has_byterange = True
                post.append(lines[j])
                j += 1
            uri = lines[j].strip() if j < n else ""
            entries.append({
                "idx": len(entries), "dur": pending_dur, "uri": uri,
                "extinf": pending_extinf, "tags": pending_tags[:],
                "post_tags": post, "disc": pending_disc,
                "key_line": active_key, "key_uri": active_key_uri,
                "key_none": active_key_none, "map_line": active_map,
                "host": _host_of(uri), "dir": _dir_of(uri),
                "pattern": _digit_pattern(uri),
            })
            seen_seg = True
            pending_tags = []
            pending_disc = 0
            pending_dur = 0.0
            pending_extinf = ""
            i = j + 1
            continue
        if s.startswith("#"):
            if s.startswith("#EXT-X-KEY"):
                key_state(raw)
            elif s.startswith("#EXT-X-MAP"):
                active_map = raw
            if seen_seg:
                pending_tags.append(raw)
            else:
                header.append(raw)
            i += 1
            continue
        # 没有 EXTINF 的裸 URI：master 变体行等，直接忽略
        i += 1

    blocks: list[dict] = []
    for e in entries:
        if not blocks or e["disc"] > 0:
            blocks.append({"idxs": [], "dur": 0.0})
        blocks[-1]["idxs"].append(e["idx"])
        blocks[-1]["dur"] += max(0.0, e["dur"])
    return {
        "entries": entries, "blocks": blocks, "header": header,
        "tail": pending_tags, "has_endlist": has_endlist,
        "has_byterange": has_byterange, "has_real_key": bool(active_key_uri),
    }


def _smart_rule_drops(model: dict) -> set[int]:
    """编号/KEY 三明治、孤立短块、组合信号。保守返回待删分片序号。"""
    entries = model.get("entries") or []
    blocks = model.get("blocks") or []
    if len(entries) < 8 or not blocks:
        return set()
    segs = entries
    drop: set[int] = set()

    # 规则 A：路径强关键词（兜底；_apply_heuristic 通常已先删掉）
    for e in entries:
        if _AD_STRONG_PATH_RE.search(e["uri"].split("?", 1)[0]):
            drop.add(e["idx"])

    # 规则 E：METHOD=NONE 区段夹在两个真 KEY 区段之间（标准 SSAI 广告插入）
    if any(e["key_none"] for e in entries) and any(e["key_uri"] for e in entries):
        i = 0
        while i < len(entries):
            if not entries[i]["key_none"]:
                i += 1
                continue
            j = i
            while j + 1 < len(entries) and entries[j + 1]["key_none"]:
                j += 1
            left = i > 0 and not entries[i - 1]["key_none"] and bool(entries[i - 1]["key_uri"])
            right = j + 1 < len(entries) and not entries[j + 1]["key_none"] and bool(entries[j + 1]["key_uri"])
            if left and right:
                drop.update(range(i, j + 1))
            i = j + 1

    # 规则 C：编号三明治。正片文件名严格 +1；夹在中间、编号跳号且 <90s 的块
    # 才删，命中一次后停止继续判 C，避免连锁误杀。
    first_idx = [_tail_index(entries[b["idxs"][0]]["uri"]) for b in blocks]
    last_idx = [_tail_index(entries[b["idxs"][-1]]["uri"]) for b in blocks]
    anchor = last_idx[0] if blocks else None
    b = 1
    while b < len(blocks):
        fi, la = first_idx[b], last_idx[b]
        if fi is None or la is None:
            anchor = None
            b += 1
            continue
        if anchor is not None and fi == anchor + 1:
            anchor = la
            b += 1
            continue
        nxt = first_idx[b + 1] if b + 1 < len(blocks) else None
        if (anchor is not None and nxt == anchor + 1
                and 0 < blocks[b]["dur"] < _AD_BLOCK_MAX_DURATION):
            drop.update(blocks[b]["idxs"])
            if b + 1 < len(blocks) and last_idx[b + 1] is not None:
                anchor = last_idx[b + 1]
            b += 2
            break
        anchor = la
        b += 1

    # 规则 D：被 DIS 包裹的孤立短块 + 至少一条佐证
    for bi, blk in enumerate(blocks):
        if bi <= 0 or bi >= len(blocks) - 1:
            continue
        if blk["idxs"][0] in drop or not (0 < blk["dur"] < _AD_D_MAX_DURATION):
            continue
        if len(blk["idxs"]) > _AD_D_MAX_SEGS:
            continue
        other_durs = sorted(ob["dur"] for ob in blocks if ob is not blk and ob["dur"] > 0)
        if not other_durs:
            continue
        other_med = other_durs[len(other_durs) // 2]
        if blk["dur"] > other_med * 0.6:
            continue
        if any(ob is not blk and ob["dur"] and ob["dur"] < _AD_D_OTHER_MIN_DURATION
               for ob in blocks):
            continue
        idxs = blk["idxs"]
        frac = _has_fractional_duration(segs, idxs)
        if frac:
            for ob in blocks:
                if ob is not blk and _has_fractional_duration(segs, ob["idxs"]):
                    frac = False
                    break
        uri_count: dict[str, int] = {}
        for e in entries:
            uri_count[e["uri"]] = uri_count.get(e["uri"], 0) + 1
        repeated = any(uri_count[segs[i]["uri"]] >= 2 for i in idxs)
        uniq = len({round(segs[i]["dur"] * 1000) for i in idxs})
        uniform = len(idxs) >= 3 and uniq <= max(1, len(idxs) // 3)
        if frac or repeated or uniform:
            drop.update(idxs)

    # 规则 Tier2：组合信号，至少 2 条且总分 >=1.5
    dir_count: dict[str, int] = {}
    host_count: dict[str, int] = {}
    pattern_count: dict[str, int] = {}
    uri_count = {}
    abs_n = 0
    for e in entries:
        dir_count[e["dir"]] = dir_count.get(e["dir"], 0) + 1
        if e["host"]:
            host_count[e["host"]] = host_count.get(e["host"], 0) + 1
            abs_n += 1
        pattern_count[e["pattern"]] = pattern_count.get(e["pattern"], 0) + 1
        uri_count[e["uri"]] = uri_count.get(e["uri"], 0) + 1
    maj_dir, maj_host, maj_pattern = _mode_of(dir_count), _mode_of(host_count), _mode_of(pattern_count)
    maj_abs = abs_n > len(entries) / 2
    total_dur = sum(max(0.0, e["dur"]) for e in entries) or 1.0
    for bi, blk in enumerate(blocks):
        idxs = blk["idxs"]
        if not idxs or any(i in drop for i in idxs):
            continue
        if not (0 < blk["dur"] < _AD_BLOCK_MAX_DURATION):
            continue
        if blk["dur"] >= total_dur * 0.5:
            continue
        # 组合信号只做“佐证”，必须先有一条内容型强证据（帧率小数、
        # 重复 URI、命名少数派、路径关键词）。仅 CDN/目录偏离 + 时长均匀
        # 也会命中正常内容的 CDN 容灾切块，绝不能单独据此删除。
        is_tail = bi == len(blocks) - 1
        uniq = len({round(segs[i]["dur"] * 1000) for i in idxs})
        repeated = any(uri_count[segs[i]["uri"]] >= 2 for i in idxs)
        frac = _has_fractional_duration(segs, idxs)
        if frac:
            for ob in blocks:
                if ob is not blk and _has_fractional_duration(segs, ob["idxs"]):
                    frac = False
                    break
        pattern_minority = bool(
            maj_pattern and segs[idxs[0]]["pattern"] != maj_pattern
            and len(idxs) <= pattern_count.get(maj_pattern, 0) * 0.3)
        path_hit = any(_AD_STRONG_PATH_RE.search(segs[i]["uri"].split("?", 1)[0])
                       for i in idxs)
        strong = bool(frac or repeated or pattern_minority or path_hit)
        if not strong:
            continue
        score = 0.0
        signals = 0
        if len(idxs) >= 3 and uniq <= max(1, len(idxs) // 3):
            score += 0.75
            signals += 1
        if repeated:
            score += 1.0
            signals += 1
        if frac:
            score += 0.75
            signals += 1
        if path_hit:
            score += 1.0
            signals += 1
        if pattern_minority:
            score += 0.5
            signals += 1
        dir_diff = bool(maj_dir) and all(segs[i]["dir"] != maj_dir for i in idxs)
        host_diff = bool(maj_host) and all(segs[i]["host"] and segs[i]["host"] != maj_host for i in idxs)
        if dir_diff:
            score += 1.0
            signals += 1
        if host_diff:
            score += 1.0
            signals += 1
        abs_all = all(bool(segs[i]["host"]) for i in idxs)
        if abs_all != maj_abs:
            score += 0.5
            signals += 1
        other_durs = sorted(ob["dur"] for ob in blocks if ob is not blk and ob["dur"] > 0)
        if other_durs and blk["dur"] < other_durs[len(other_durs) // 2] * 0.6:
            score += 1.0
            signals += 1
        if is_tail and not (frac or repeated or pattern_minority):
            continue
        if score >= _AD_T2_THRESHOLD and signals >= _AD_T2_MIN_SIGNALS:
            drop.update(idxs)
    return drop


def _rebuild_without_segments(lines: list[str], drop: set[int]) -> str:
    """按分片序号删除广告，并保留正片所需的 KEY/MAP；接缝只留一个 DIS。"""
    model = _parse_media_model(lines)
    entries = model["entries"]
    if not entries:
        return "\n".join(lines)
    out: list[str] = []
    last_key = ""
    last_map = ""

    for raw in model["header"]:
        s = raw.strip()
        if s == "#EXT-X-DISCONTINUITY":
            continue
        out.append(raw)
        if s.startswith("#EXT-X-KEY"):
            last_key = raw
        elif s.startswith("#EXT-X-MAP"):
            last_map = raw

    seam = False
    for e in entries:
        if e["idx"] in drop:
            seam = True
            continue
        if seam:
            out.append("#EXT-X-DISCONTINUITY")
            seam = False
        tags = list(e["tags"])
        # 正片需要但标签里没有的 KEY/MAP（例如广告段的 METHOD=NONE 被删后，
        # 后面的正片仍沿用上一个真密钥）主动补回，避免解密失败。
        if e["key_line"] and e["key_line"] != last_key and e["key_line"] not in tags:
            tags.insert(0, e["key_line"])
        if e["map_line"] and e["map_line"] != last_map and e["map_line"] not in tags:
            tags.insert(0, e["map_line"])
        for t in tags:
            out.append(t)
            ts = t.strip()
            if ts.startswith("#EXT-X-KEY"):
                last_key = t
            elif ts.startswith("#EXT-X-MAP"):
                last_map = t
        out.append(e["extinf"])
        out.extend(e["post_tags"])
        out.append(e["uri"])

    for raw in model["tail"]:
        if raw.strip() == "#EXT-X-DISCONTINUITY":
            if out and out[-1].strip() == "#EXT-X-DISCONTINUITY":
                continue
        out.append(raw)

    body = "\n".join(out)
    if lines and lines[-1].strip() == "":
        body += "\n"
    return body


def _sanitize_rebuilt(original: str, rebuilt: str, entries: list[dict],
                      drop: set[int]) -> str | None:
    """只删不改的安全器；任一断言失败返回 None，由调用方回退原文。"""
    rlines = rebuilt.splitlines()
    if not rlines or rlines[0].strip() != "#EXTM3U":
        return None
    if ("#EXT-X-ENDLIST" in original) != ("#EXT-X-ENDLIST" in rebuilt):
        return None
    if "#EXT-X-STREAM-INF" in rebuilt:
        return None
    if "#EXT-X-BYTERANGE" in rebuilt:
        return None
    expected = [e["uri"] for e in entries if e["idx"] not in drop]
    actual = [ln.strip() for ln in rlines if ln.strip() and not ln.strip().startswith("#")]
    if not expected or expected != actual:
        return None
    extinf_n = sum(1 for ln in rlines if ln.strip().startswith("#EXTINF"))
    if extinf_n != len(actual):
        return None
    for i in range(1, len(rlines)):
        if rlines[i].strip() == "#EXT-X-DISCONTINUITY" and rlines[i - 1].strip() == "#EXT-X-DISCONTINUITY":
            return None
    return rebuilt


def _detect_ad_blocks(text: str, base_url: str = "") -> tuple[str, int]:
    """播放当下按 DISCONTINUITY 分段、多信号评分识别广告段并删除。

    信号：片头/片中位置、分片时长模式异于正片主体、CDN 域名切换、广告典型
    时长、URL 广告关键字。需多信号叠加（或关键字强信号）才删，避免误伤。
    """
    lines = text.splitlines()
    segs, blocks = _split_segments(lines)
    if len(segs) < 8:
        return text, 0
    model = _parse_media_model(lines)
    smart_drop = _smart_rule_drops(model)
    # 放弃阀：结构信号一次删掉过多分片/时长时，宁可不动，避免整部正片被误伤。
    if smart_drop:
        total_dur = sum(max(0.0, e["dur"]) for e in model["entries"]) or 1.0
        drop_dur = sum(max(0.0, model["entries"][i]["dur"])
                       for i in smart_drop if 0 <= i < len(model["entries"]))
        if (len(smart_drop) > len(segs) * 0.30
                or drop_dur > total_dur * 0.25):
            smart_drop = set()
    island_drop = _detect_island_segments(segs, blocks)
    if len(blocks) < 2:
        drop = set(island_drop) | smart_drop
        if not drop:
            return text, 0
        new_text = _rebuild_without_segments(lines, drop)
        safe = _sanitize_rebuilt(text, new_text, model["entries"], drop)
        if safe is None or _segment_url_count(safe) == 0:
            return text, 0
        return safe, len(drop)

    main_blk = max(range(len(blocks)), key=lambda k: len(blocks[k]))
    main_durs = sorted(segs[idx][0] for idx in blocks[main_blk] if segs[idx][0] > 0)
    main_dur_med = main_durs[len(main_durs) // 2] if main_durs else 0.0
    main_hosts: dict[str, int] = {}
    for idx in blocks[main_blk]:
        h = _host_of(segs[idx][1])
        if h:
            main_hosts[h] = main_hosts.get(h, 0) + 1
    main_host = max(main_hosts, key=main_hosts.get) if main_hosts else ""
    # 主块分片目录指纹（多数票）：用于识别“同 CDN、仅上传目录切换”的插播广告。
    main_dirs: dict[str, int] = {}
    for idx in blocks[main_blk]:
        d = _dir_prefix_of(segs[idx][1], base_url)
        if d:
            main_dirs[d] = main_dirs.get(d, 0) + 1
    main_dir = max(main_dirs, key=main_dirs.get) if main_dirs else ""
    main_dir_share = (main_dirs.get(main_dir, 0) / sum(main_dirs.values())
                      if main_dirs and main_dir else 0.0)

    pre_duration = 0.0
    drop: set[int] = set()
    # 各分组分片数，用于片头组的常规封装防误判
    block_sizes = [len(b) for b in blocks]
    for k, blk in enumerate(blocks):
        if k == main_blk:
            pre_duration += sum(segs[idx][0] for idx in blk)
            continue
        total = sum(segs[idx][0] for idx in blk)
        durs = sorted(segs[idx][0] for idx in blk if segs[idx][0] > 0)
        med = durs[len(durs) // 2] if durs else 0.0
        hosts = {_host_of(segs[idx][1]) for idx in blk if _host_of(segs[idx][1])}
        url_blob = " ".join(segs[idx][1] for idx in blk).lower()

        # 片头组若与后续各分组的分片规模中位数接近，属于常规 DISCONTINUITY
        # 封装边界（采集站固定切块），不是广告，跳过启发式删除；URL 强信号除外。
        is_lead = pre_duration < 60.0 and k < main_blk
        has_kw = any(kw in url_blob for kw in _AD_URL_HINTS)
        # 目录切换：本块分片全部来自另一批上传目录，而主块稳定在同目录。
        blk_dirs = {_dir_prefix_of(segs[idx][1], base_url) for idx in blk}
        blk_dirs.discard("")
        dir_switch = bool(main_dir and main_dir_share >= 0.6
                          and len(blk_dirs) == 1 and main_dir not in blk_dirs
                          and total <= 300.0)
        if is_lead and not has_kw and not dir_switch:
            other_sizes = [sz for j, sz in enumerate(block_sizes)
                           if j != k and sz > 0]
            if _lead_group_looks_routine(len(blk), other_sizes):
                pre_duration += total
                continue

        score = 0
        if is_lead:
            score += 2            # 片头
        elif k != main_blk:
            score += 1            # 片中/片尾边界
        if dir_switch:
            score += 3            # 分片目录切换（强信号）
        if main_dur_med and med and med < main_dur_med * 0.75:
            score += 2            # 切片明显更小
        if durs and len({round(x, 3) for x in durs}) <= max(2, len(durs) // 3):
            score += 1            # 广告切片高度同构
        if main_host and hosts and main_host not in hosts:
            score += 2            # CDN 域名切换
        if _ad_like_duration(total):
            score += 1

        # 中/尾块只靠 CDN 切换 + 时长均匀很像正常内容的容灾切块，
        # 必须再有一条内容型证据；片头块可用“明显更短 + 换 CDN”判定。
        host_switch = bool(main_host and hosts and main_host not in hosts)
        if is_lead:
            # 片头广告：明显更短的分组 + 换 CDN，或强关键词；常规封装已被上面跳过。
            content_evidence = bool(
                has_kw
                or (host_switch and len(blk) <= max(1, block_sizes[main_blk] // 2)))
        else:
            # 片中/片尾的 CDN 容灾、码率切换都会造成 host/时长变化；只接受
            # 内容型强证据，避免把正常切块当广告删掉。
            frac = any(0 < d and abs(d * 1000.0 - round(d * 1000.0)) > 1e-6
                       for d in durs)
            repeated = len({segs[idx][1] for idx in blk}) < len(blk)
            content_evidence = bool(has_kw or frac or repeated)
        if content_evidence and (has_kw and _ad_like_duration(total) or score >= 4):
            drop.update(blk)
        pre_duration += total

    drop |= island_drop
    drop |= smart_drop
    if not drop:
        return text, 0
    new_text = _rebuild_without_segments(lines, drop)
    safe = _sanitize_rebuilt(text, new_text, model["entries"], drop)
    if safe is None or _segment_url_count(safe) == 0:
        return text, 0
    return safe + ("\n" if text.endswith("\n") else ""), len(drop)


def segment_urls(text: str, media_url: str) -> list[str]:
    """按播放顺序返回清单中的分片绝对地址（与 _drop_segment_urls 的判定一致）。"""
    urls: list[str] = []
    for ln in text.splitlines():
        s = ln.strip()
        if not s or s.startswith("#"):
            continue
        try:
            urls.append(urljoin(media_url, s))
        except Exception:
            urls.append(s)
    return urls


def drop_segment_indexes(text: str, indexes) -> tuple[str, int]:
    """按媒体序号删除 EXTINF+URI 对（用于清单已被改写为代理地址后的套用）。

    只按出现顺序计数，与 URL 无关；KEY/MAP/DISCONTINUITY 等标签保留。"""
    if not indexes:
        return text, 0
    want = set(indexes)
    out: list[str] = []
    idx = -1
    removed = 0
    for ln in text.splitlines():
        s = ln.strip()
        if s and not s.startswith("#"):
            idx += 1
            if idx in want:
                if out and out[-1].strip().upper().startswith("#EXTINF"):
                    out.pop()
                removed += 1
                continue
        out.append(ln)
    body = "\n".join(out)
    if text.endswith("\n"):
        body += "\n"
    return body, removed


def _drop_segment_urls(text: str, media_url: str,
                       drops: frozenset[str]) -> tuple[str, int]:
    """按绝对分片地址删除 EXTINF+URI 对；KEY/MAP 等标签保留。"""
    if not drops:
        return text, 0
    out: list[str] = []
    lines = text.splitlines()
    removed = 0
    i = 0
    while i < len(lines):
        ln = lines[i]
        if _EXTINF_DUR.search(ln) and i + 1 < len(lines):
            nxt = lines[i + 1].strip()
            if nxt and not nxt.startswith("#"):
                try:
                    absu = urljoin(media_url, nxt)
                except Exception:
                    absu = nxt
                if absu in drops:
                    removed += 1
                    i += 2
                    continue
        out.append(ln)
        i += 1
    return "\n".join(out), removed


def _drop_time_ranges(text: str, ranges: list[tuple[float, float]]) -> tuple[str, int]:
    """按播放时间轴删除显式 middle 区间；保留所有非媒体标签（含 KEY/MAP）。

    只有用户显式提供的 ranges 才会进入此函数。区间与分片有重叠即跳过该分片，
    累计 EXTINF 计算时间轴，不重排其它分片。
    """
    if not ranges:
        return text, 0
    out: list[str] = []
    lines = text.splitlines()
    cursor = 0.0
    removed = 0
    i = 0
    while i < len(lines):
        ln = lines[i]
        m = _EXTINF_DUR.search(ln)
        if not m:
            out.append(ln)
            i += 1
            continue
        try:
            dur = float(m.group(1))
        except ValueError:
            dur = 0.0
        start, end = cursor, cursor + max(0.0, dur)
        hit = any(start < r_end and end > r_start for r_start, r_end in ranges)
        if hit:
            removed += 1
            i += 1  # 丢弃 EXTINF 及其分片 URI；KEY/MAP 等全局标签必须保留
            while i < len(lines):
                st = lines[i].strip()
                if not st:
                    i += 1
                    continue
                if st.startswith("#EXT-X-KEY") or st.startswith("#EXT-X-MAP"):
                    out.append(lines[i])
                    i += 1
                    continue
                if st.startswith("#"):
                    i += 1      # 该分片的附属标签一并丢弃
                    continue
                i += 1          # 分片 URI
                break
        else:
            out.append(ln)
            i += 1
        cursor = end
    if removed:
        # 清单开头的 DISCONTINUITY 在裁掉片头后已无意义，去掉避免部分播放器闪断
        first_seg = next((k for k, ln in enumerate(out)
                          if ln.strip().startswith("#EXTINF")), None)
        if first_seg:
            out = [ln for k, ln in enumerate(out)
                   if not (k < first_seg
                           and ln.strip() == "#EXT-X-DISCONTINUITY")]
        # 删掉开头/中间分片后，首个保留分片的原始序号往后移 removed，
        # MEDIA-SEQUENCE 必须同步递增：隐式 IV 的 AES-128 清单按
        # (MEDIA-SEQUENCE + 分片序号) 推导 IV，序号错位会直接解密失败。
        for idx, ln in enumerate(out):
            m = re.match(r"^\s*#EXT-X-MEDIA-SEQUENCE:\s*(\d+)", ln)
            if m:
                out[idx] = f"#EXT-X-MEDIA-SEQUENCE:{int(m.group(1)) + removed}"
                break
    return "\n".join(out), removed


def filter_hls(text: str | None, media_url: str = "",
               use_heuristic: bool = True,
               skip_ranges: list[tuple[float, float]] | None = None) -> tuple[str, int]:
    """对一份 m3u8 文本去广告（同步、不探测分片）。

    返回 (过滤后文本, 删除的媒体分片数估计)。任何异常都回退原文。
    子清单（master，含 #EXT-X-STREAM-INF）不做分片处理。

    注意：识别"重新编码拼接、无任何结构特征"的广告需要读分片头 SPS，属于
    网络异步操作，由 ``filter_hls_async`` 完成；本函数只跑零网络的规则层。
    """
    if not text:
        return text or "", 0
    # 显式 skip_ranges（用户标记 / 按源片头裁剪）独立于去广告总开关：
    # 关掉启发式去广告不等于关掉用户自己要的片头裁剪。
    _on = enabled()
    if not _on and not skip_ranges:
        return text or "", 0
    try:
        original = text
        if "#EXT-X-STREAM-INF" in text:
            return text, 0  # 主清单不分片

        before = _segment_url_count(text)

        # 1) 订阅 host 规则（TVBox rules）
        if _on and media_url:
            patterns = _rules_for(media_url)
            if patterns:
                text = _apply_host_regex(text, patterns)

        # 2) 用户显式标记的 middle 跳过区间 / 按源片头裁剪（默认 None，零行为变更）
        if skip_ranges:
            text, _ = _drop_time_ranges(text, skip_ranges)

        # 3) 通用启发式（SCTE35/关键字）
        if use_heuristic and _on:
            text, removed_h = _apply_heuristic(text)
        else:
            removed_h = 0
        # 3) 播放时动态检测（无 rules 时按分段+时长+CDN 识别广告段）
        removed_dyn = 0
        if _on and _dynamic_enabled() and _segment_url_count(text) >= 8:
            text, removed_dyn = _detect_ad_blocks(text, media_url)

        # 4) 后台 SPS 已识别的烧录广告分片（只读缓存，零网络，不拖慢起播）
        if media_url:
            cached_drops = sps_cached_drops(media_url)
            if cached_drops:
                text, _ = _drop_segment_urls(text, media_url, cached_drops)

        after = _segment_url_count(text)
        # before/after 已包含启发式与动态检测删掉的全部媒体分片；再叠加 removed_h
        # 会把同一批分片重复计数，状态展示因此失真。
        removed = max(0, before - after)

        # 安全护栏：媒体分片被清空说明规则误伤，回退
        if before > 0 and _segment_url_count(text) == 0:
            return original, 0
        return text, removed
    except Exception:
        return original, 0


# ---- 分片编码参数(SPS)指纹层：识别"重新编码拼接"的无特征广告 ---------------
# 移植 MoonTV ad-filter/segment-media-probe（MIT）。只能由 filter_hls_async 调用。
_SPS_HEAD_BYTES = 4 * 1024          # 首轮只读 4KB（实测 SPS 在分片前 1.4KB 内）
_SPS_FALLBACK_BYTES = 32 * 1024     # 首轮没解析到再补读 32KB
_SPS_MAX_AD_BLOCK_SECONDS = 300.0   # 超过此时长的块更可能是正文，不参与
_SPS_MAX_BLOCKS = 120               # 块太多放弃探测，退化为结构判定
_SPS_MIN_CANDIDATES = 3             # 候选块太少不做统计
_SPS_CONCURRENCY = 12              # 探测并发
_SPS_BUDGET_SECONDS = 6.0          # 整轮探测总时间预算
_SPS_MIN_DOMINANT_RATIO = 0.75     # 正文指纹按【时长加权】至少占 75%
_SPS_MAX_REMOVED_RATIO = 0.5       # 最多剔除总时长的 50%
_SPS_WARMUP = 3                    # 前几块全失败（反盗链）就整体放弃
_SPS_SEGMENTS_PER_BLOCK = 2        # 每块最多探前几个分片
_SPS_CACHE_LIMIT = 2048
_SPS_CACHE_TTL = 3600.0            # 成功指纹缓存 1h
_SPS_DROP_CACHE_TTL = 21600.0      # 已识别广告分片缓存 6h
_SPS_RETRY_TTL = 300.0             # 扫描失败/样本不足 5 分钟后再试，避免误标已扫
_SPS_DROP_CACHE_LIMIT = 512
# 无 DISCONTINUITY 的单块清单：按分片指纹连续段定位烧录广告
_SPS_RUN_MIN_SEGMENTS = 10         # 少于该数不做逐分片扫描
_SPS_RUN_MAX_SEGMENTS = 300        # 太多放弃，控制后台请求量
_SPS_RUN_MIN_KNOWN = 0.6           # 至少 60% 分片读到指纹
_SPS_RUN_MIN_LEN = 2               # 连续异常至少 2 个分片，单分片多为场景切换
_SPS_RUN_MAX_SECONDS = 180.0       # 单段广告时长上限
_SPS_RUN_MAX_DUR_RATIO = 0.25      # 最多剔除总时长 25%
_SPS_RUN_MAX_SEG_RATIO = 0.3       # 最多剔除 30% 分片

# 进程内分片指纹缓存：url -> (profile, ts)
_sps_cache: dict[str, tuple[dict, float]] = {}
_sps_inflight: dict[str, "asyncio.Future"] = {}
_sps_cache_lock = threading.RLock()
# 后台扫描得到的广告分片：media_url -> (绝对分片URL集合, ts)。空集合表示已扫过无广告。
_sps_drop_cache: dict[str, tuple[frozenset[str], float]] = {}


def sps_enabled() -> bool:
    """SPS 编码指纹去广告开关，默认开启；可在管理页单独关闭。"""
    try:
        return bool(_cfg.config.peek().get("ad_filter_sps", True))
    except Exception:
        return True


def reset_sps_cache() -> None:
    with _sps_cache_lock:
        _sps_cache.clear()
        _sps_inflight.clear()
        _sps_drop_cache.clear()


def _sps_cache_get(url: str):
    with _sps_cache_lock:
        ent = _sps_cache.get(url)
        if not ent:
            return None
        prof, ts = ent
        if time.time() - ts > _SPS_CACHE_TTL:
            _sps_cache.pop(url, None)
            return None
        return prof


def _sps_cache_put(url: str, prof: dict) -> None:
    if not prof:
        return
    with _sps_cache_lock:
        if len(_sps_cache) >= _SPS_CACHE_LIMIT:
            _sps_cache.clear()
        _sps_cache[url] = (prof, time.time())


def sps_scan_needed(media_url: str) -> bool:
    """该媒体清单是否还需要后台 SPS 扫描（未扫过且未过期）。"""
    if not media_url or not sps_enabled():
        return False
    with _sps_cache_lock:
        ent = _sps_drop_cache.get(media_url)
        if not ent:
            return True
        _drops, expires_at = ent
        if time.time() >= expires_at:
            _sps_drop_cache.pop(media_url, None)
            return True
        return False


def sps_cached_drops(media_url: str) -> frozenset[str]:
    """读取后台扫描缓存；未扫描/过期返回空集合。"""
    if not media_url:
        return frozenset()
    with _sps_cache_lock:
        ent = _sps_drop_cache.get(media_url)
        if not ent:
            return frozenset()
        drops, expires_at = ent
        if time.time() >= expires_at:
            _sps_drop_cache.pop(media_url, None)
            return frozenset()
        return drops


def sps_mark_scanned(media_url: str, drops=None, ttl: float | None = None) -> None:
    """记录一次后台扫描结果；drops 为空表示已扫过但无广告。

    ttl 省略时按已识别结果缓存 6h；扫描失败/样本不足应传 _SPS_RETRY_TTL，
    让下一次播放更快重试，而不是把“没扫到”当成“没有广告”。
    """
    if not media_url:
        return
    life = _SPS_DROP_CACHE_TTL if ttl is None else max(1.0, float(ttl))
    with _sps_cache_lock:
        if len(_sps_drop_cache) >= _SPS_DROP_CACHE_LIMIT:
            _sps_drop_cache.clear()
        _sps_drop_cache[media_url] = (frozenset(drops or ()), time.time() + life)


def sps_mark_retry(media_url: str) -> None:
    """扫描失败/样本不足：短 TTL 内不重扫，过期后下一次播放再试。"""
    sps_mark_scanned(media_url, ttl=_SPS_RETRY_TTL)


def _analyze_blocks(text: str):
    """把点播 m3u8 切成 (tokens, blocks)。块以 #EXT-X-DISCONTINUITY 为界。

    tokens: [("plain", 原始行), ("seg", 原始行列表, block_id)]，用于无损重建。
    blocks: [{id, dur, uris:[绝对待解析的原始uri], n}]，仅含分片。
    直播/主清单返回 None。
    """
    if "#EXT-X-STREAM-INF" in text or "#EXT-X-ENDLIST" not in text:
        return None
    lines = text.splitlines()
    tokens: list = []
    blocks: dict[int, dict] = {}
    block_id = 0
    pending: list[str] = []

    def ensure(bid):
        b = blocks.get(bid)
        if b is None:
            b = {"id": bid, "dur": 0.0, "uris": [], "n": 0}
            blocks[bid] = b
        return b

    def flush():
        nonlocal pending
        if pending:
            tokens.append(("plain", list(pending)))
            pending = []

    pending_dur = 0.0
    for raw in lines:
        s = raw.strip()
        if not s:
            pending.append(raw)
            continue
        if s == "#EXT-X-DISCONTINUITY":
            flush()
            block_id += 1
            tokens.append(("plain", [raw]))
            continue
        if s.startswith("#"):
            if s.startswith("#EXTINF"):
                m = _EXTINF_DUR.search(s)
                pending_dur = float(m.group(1)) if m else 0.0
            pending.append(raw)
            continue
        # 分片 URL
        b = ensure(block_id)
        b["dur"] += pending_dur
        b["uris"].append(s)
        b["n"] += 1
        tokens.append(("seg", pending + [raw], block_id))
        pending = []
        pending_dur = 0.0
    flush()
    ordered = [blocks[k] for k in sorted(blocks) if blocks[k]["n"] > 0]
    return tokens, ordered


def _dominant_profile(weighted, min_ratio=_SPS_MIN_DOMINANT_RATIO):
    """对成功样本按【块时长】加权投票，返回加权占比≥min_ratio 的指纹，否则 None。

    weighted: [(profile, weight_seconds), ...]。按块时长而非块数加权——真实
    点播里正文是数十分钟的长块、广告是几十秒短块，即便广告块数多也压不过
    正文时长；遇到正文/广告等时长的畸形样本则因占比不足而放弃判定（不删）。
    """
    tally: dict[str, tuple[dict, float]] = {}
    total = 0.0
    for p, w in weighted:
        if not p or not (w and w > 0):
            continue
        try:
            import sps as _sps
            k = _sps.profile_key(p)
        except Exception:
            continue
        total += w
        if k in tally:
            prof, cur = tally[k]
            tally[k] = (prof, cur + w)
        else:
            tally[k] = (p, w)
    if not tally or total <= 0:
        return None
    _key, (prof, w) = max(tally.items(), key=lambda kv: kv[1][1])
    if w / total < min_ratio:
        return None
    return prof


def _rebuild_without_blocks(tokens, drop_ids: set, trailing_newline: bool) -> str:
    out: list[str] = []
    for tok in tokens:
        if tok[0] == "seg" and tok[2] in drop_ids:
            continue
        if tok[0] == "seg":
            out.extend(tok[1])
        else:
            out.extend(tok[1])
    # 清理孤立/重复/打头的 DISCONTINUITY
    cleaned: list[str] = []
    for ln in out:
        if ln.strip() == "#EXT-X-DISCONTINUITY":
            if not cleaned or cleaned[-1].strip() == "#EXT-X-DISCONTINUITY":
                continue
        cleaned.append(ln)
    while cleaned and cleaned[0].strip() == "#EXT-X-DISCONTINUITY":
        cleaned.pop(0)
    body = "\n".join(cleaned)
    return body + ("\n" if trailing_newline else "")


async def _probe_one(url, fetch_head, sem, deadline):
    """读一个分片的头并解析 SPS；任何失败/超时返回 None（不做判定）。

    成功结果按 url 缓存 TTL。单次探测独立执行（不做跨调用 in-flight 合并，
    避免共享 Future 在时间预算耗尽后被误复用）；同一份播放列表内一个 URL
    只会被取一次，缓存已足够去重。
    """
    cached = _sps_cache_get(url)
    if cached is not None:
        return cached
    try:
        async with sem:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            import sps as _sps
            prof = None
            first_head = await fetch_head(
                url, _SPS_HEAD_BYTES,
                timeout=min(4.0, max(0.5, remaining)))
            if first_head:
                prof = _sps.parse_media_profile_head(first_head)
            # 4KB 没解析到 SPS：补读 32KB 兜底（SPS 偶尔靠后）
            if prof is None and deadline - time.monotonic() > 0:
                more_head = await fetch_head(
                    url, _SPS_FALLBACK_BYTES,
                    timeout=min(4.0, max(0.5, deadline - time.monotonic())))
                if more_head:
                    prof = _sps.parse_media_profile_head(more_head)
            if prof:
                _sps_cache_put(url, prof)
            return prof
    except Exception:
        return None


async def _scan_segment_runs(text, media_url, fetch_head, sem, deadline):
    """单块（无 DISCONTINUITY）清单：按分片 SPS 连续段定位烧录广告。

    返回 (new_text|None, removed, status)：
      status="skip"  不适用（分片太少/太多/BYTERANGE）；
      status="retry" 样本不足或无法判定，交给调用方短 TTL 重试；
      status="done"  已判定（可能删了广告，也可能确认无广告，new_text=None）。
    只在后台扫描里调用，起播路径零网络。
    """
    try:
        import sps as _sps
    except Exception:
        return None, 0, "skip"
    try:
        model = _parse_media_model(text.splitlines())
    except Exception:
        return None, 0, "skip"
    entries = model.get("entries") or []
    if (model.get("has_byterange") or len(entries) < _SPS_RUN_MIN_SEGMENTS
            or len(entries) > _SPS_RUN_MAX_SEGMENTS):
        return None, 0, "skip"
    usable = [e for e in entries if e.get("uri") and e.get("dur", 0) > 0]
    if len(usable) < _SPS_RUN_MIN_SEGMENTS:
        return None, 0, "skip"

    async def probe(e):
        if time.monotonic() >= deadline:
            return None
        try:
            absu = urljoin(media_url, e["uri"])
        except Exception:
            return None
        return await _probe_one(absu, fetch_head, sem, deadline)

    results = await asyncio.gather(*[probe(e) for e in usable])
    got = [(e, p) for e, p in zip(usable, results) if p]
    need = max(8, int(len(usable) * _SPS_RUN_MIN_KNOWN + 0.999))
    if len(got) < need:
        return None, 0, "retry"
    dominant = _dominant_profile([(p, e["dur"]) for e, p in got])
    if not dominant:
        return None, 0, "retry"

    # 只在“读到指纹且不是正文指纹”的分片上找连续段；读不到的分片视为边界，
    # 不参与判定，避免把反盗链/超时误当成广告。
    prof_by_idx = {e["idx"]: p for e, p in got}
    drop: set[int] = set()
    i, n = 0, len(entries)
    while i < n:
        e = entries[i]
        p = prof_by_idx.get(e["idx"])
        if not p or _sps.same_profile(p, dominant):
            i += 1
            continue
        j = i
        while j < n:
            ej = entries[j]
            pj = prof_by_idx.get(ej["idx"])
            if not pj or _sps.same_profile(pj, dominant):
                break
            if j > i and ej["idx"] != entries[j - 1]["idx"] + 1:
                break
            j += 1
        run = entries[i:j]
        run_dur = sum(max(0.0, x.get("dur", 0.0)) for x in run)
        if (len(run) >= _SPS_RUN_MIN_LEN
                and run_dur <= _SPS_RUN_MAX_SECONDS):
            drop.update(x["idx"] for x in run)
        i = j if j > i else i + 1

    if not drop:
        sps_mark_scanned(media_url)
        return None, 0, "done"

    total_dur = sum(max(0.0, e.get("dur", 0.0)) for e in entries)
    drop_dur = sum(max(0.0, e.get("dur", 0.0)) for e in entries if e["idx"] in drop)
    drop_n = len(drop)
    # 删除光/超过 25% 时长/超过 30% 分片：不可信，放弃并记录重试，避免误伤正片
    if (drop_n >= len(entries)
            or (total_dur and drop_dur / total_dur > _SPS_RUN_MAX_DUR_RATIO)
            or drop_n / len(entries) > _SPS_RUN_MAX_SEG_RATIO):
        return None, 0, "retry"

    new_text = _rebuild_without_segments(text.splitlines(), drop)
    safe = _sanitize_rebuilt(text, new_text, entries, drop)
    if not safe:
        return None, 0, "retry"
    drop_urls = set()
    for e in entries:
        if e["idx"] not in drop:
            continue
        try:
            drop_urls.add(urljoin(media_url, e["uri"]))
        except Exception:
            continue
    sps_mark_scanned(media_url, drop_urls)
    return safe, drop_n, "done"


async def filter_hls_async(text, media_url, fetch_head, use_heuristic=True, report=None):
    """先跑零网络规则层，再用分片 SPS 指纹层补识别"无特征重编码广告"。

    fetch_head: async (absolute_segment_url, limit_bytes, timeout) -> bytes|None，
                由 app 提供（复用取源/防盗链头与直连策略，只 Range 读头）。
    返回 (text, removed)。探测失败/样本不足/占比不达标时只保留规则层结论。
    """
    # 规则层（同步）
    text, removed = filter_hls(text, media_url, use_heuristic=use_heuristic)

    def _done(flag: bool) -> None:
        if report is not None:
            report["done"] = bool(flag)

    if not text or not sps_enabled():
        _done(True)  # 关闭 SPS 或没有清单，无需再重试
        return text, removed
    try:
        import sps as _sps
        analyzed = _analyze_blocks(text)
        if not analyzed:
            _done(True)  # master/直播清单，不适用
            return text, removed
        tokens, blocks = analyzed
        sem = asyncio.Semaphore(_SPS_CONCURRENCY)
        deadline = time.monotonic() + _SPS_BUDGET_SECONDS

        # 无 DISCONTINUITY 的单块清单：广告与正文在同一块，只能逐分片找连续段。
        # 这是烧录广告最常见的无特征形态；块级扫描在这里天然失效。
        if len(blocks) == 1 and blocks[0]["n"] >= _SPS_RUN_MIN_SEGMENTS:
            seg_text, seg_n, status = await _scan_segment_runs(
                text, media_url, fetch_head, sem, deadline)
            if status == "done":
                _done(True)
                return (seg_text if seg_text is not None else text), removed + seg_n
            if status == "retry":
                _done(False)
                return text, removed
            # skip：分片结构不适合逐片扫描，继续走块级判定

        # 所有有分片的块都参与：正文是分钟级长块、广告是几十秒短块，
        # 靠【时长加权】投票 + 占比守卫区分，不按块时长排除（否则会把正文排除、
        # 反而让广告块成为投票多数）。
        candidates = [b for b in blocks if b["dur"] > 0]
        if not (_SPS_MIN_CANDIDATES <= len(candidates) <= _SPS_MAX_BLOCKS):
            _done(True)  # 块数不适合判定，不是“扫描失败”
            return text, removed

        async def probe_block(b):
            for uri in b["uris"][:_SPS_SEGMENTS_PER_BLOCK]:
                if time.monotonic() >= deadline:
                    return None
                try:
                    absu = urljoin(media_url, uri)
                except Exception:
                    continue
                p = await _probe_one(absu, fetch_head, sem, deadline)
                if p:
                    return (b, p)
            return None

        # warmup：前几块全失败（典型反盗链 403）就不铺开，避免刷请求
        warmup = await asyncio.gather(
            *[probe_block(b) for b in candidates[:_SPS_WARMUP]])
        if all(x is None for x in warmup):
            _done(False)
            return text, removed
        rest = []
        if len(candidates) > _SPS_WARMUP:
            rest = await asyncio.gather(
                *[probe_block(b) for b in candidates[_SPS_WARMUP:]])
        entries = [e for e in (*warmup, *rest) if e]

        # 覆盖率守卫：至少一半块（且≥3）读到指纹，否则不判
        need = max(3, (len(candidates) + 1) // 2)
        if len(entries) < need:
            _done(False)
            return text, removed

        dominant = _dominant_profile([(p, b["dur"]) for b, p in entries])
        if not dominant:
            _done(False)
            return text, removed

        drop: set[int] = set()
        for b, p in entries:
            if not _sps.same_profile(p, dominant):
                drop.add(b["id"])
        if not drop:
            sps_mark_scanned(media_url)
            _done(True)
            return text, removed

        total_dur = sum(b["dur"] for b in blocks)
        drop_dur = sum(b["dur"] for b in blocks if b["id"] in drop)
        total_n = sum(b["n"] for b in blocks)
        drop_n = sum(b["n"] for b in blocks if b["id"] in drop)
        # 守卫：删光 / 超过一半时长 / 超过一半分片 → 判定不可信，放弃
        if drop_n >= total_n or (total_dur and drop_dur / total_dur > _SPS_MAX_REMOVED_RATIO):
            _done(True)  # 判定可信但过于激进，缓存“不删”而非反复重扫
            return text, removed

        new_text = _rebuild_without_blocks(tokens, drop, text.endswith("\n"))
        if _segment_url_count(new_text) == 0:
            _done(True)
            return text, removed
        drop_urls: set[str] = set()
        for b in blocks:
            if b["id"] not in drop:
                continue
            for uri in b["uris"]:
                try:
                    drop_urls.add(urljoin(media_url, uri))
                except Exception:
                    continue
        sps_mark_scanned(media_url, drop_urls)
        _done(True)
        return new_text, removed + drop_n
    except Exception:
        _done(False)
        return text, removed


# ---- 选集列表层：去掉“关注公众号/加微信/加群”等假选集广告 ----------------
# 命中即视为广告选集（非正片）。仅作用于选集【名称】，不碰正片名。
_EP_AD_PATTERNS = (
    r"关注(?:公众号|微信|官方|公众|抖音|快手)",
    r"(?:官方)?公众号",
    r"加(?:微信|群|VX|vx|V信|企微|客服)",
    r"(?:添加|联系)(?:微信|客服|QQ|qq)",
    r"扫码(?:关注|领取|添加)",
    r"微信[:：]?\s*[A-Za-z0-9_\-]{4,}",
    r"(?:QQ|qq)群?\s*[:：]?\s*\d{5,}",
    r"(?:VX|vx|v信|薇信)\s*[:：]?\s*[A-Za-z0-9_\-]{4,}",
    r"领(?:取|红包)(?:福利|资源|大片|影视)",
    r"(?:永久|免费)(?:网址|地址|入口|官网|看片)",
    r"(?:更多|精彩)(?:资源|影片|大片)?(?:请|前往|访问|关注)",
    r"(?:复制|打开)(?:浏览器|链接).{0,12}(?:搜索|访问|打开|下载)",
    r"www\.[A-Za-z0-9.\-]+\.(?:com|net|cn|cc|xyz|top|vip|tv|me|app)",
    r"[A-Za-z0-9.\-]+\.(?:com|net|cn|cc|xyz|top|vip|tv)\s*$",
    r"下载\s*(?:APP|app|应用|客户端)",
    r"(?:广告|推广|宣发|引流)(?:位|片|视频|选集)?$",
    r"本(?:集|片|视频)由.{0,20}(?:赞助|提供|广告)",
)
_EP_AD_RE = [re.compile(p, re.I) for p in _EP_AD_PATTERNS]

# 白名单：选集名里出现这些正片信号时，即使含“加/关注”等也不轻易删（降低误伤）。
# 仅当名字里没有任何集数/正片结构，且明确命中强引流模式时才删。
_EP_REAL = re.compile(
    r"(?:第?\s*\d{1,4}\s*[集期话]|^\s*\d{1,4}\s*$|正片|预告|花絮|花絮|彩蛋|"
    r"HD|BD|TC|TS|清晰|国语|粤语|中英|字幕|线路|CD\d|完结|大结局|"
    r"上$|下$|中$|前$|后$)")


def is_ad_episode(name: str) -> bool:
    """选集名是否为引流广告（公众号/微信/加群/网址/下载APP 等）。"""
    if not enabled():
        return False
    n = (name or "").strip()
    if not n or len(n) > 60:
        return False
    if _EP_REAL.search(n):
        return False
    return any(rx.search(n) for rx in _EP_AD_RE)