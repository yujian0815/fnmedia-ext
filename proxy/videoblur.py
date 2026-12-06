#!/usr/bin/env python3
"""播放链路「文字遮挡」：分片级 OCR 检测自定义文字 → 局部高斯模糊。

用途：部分资源站把推广文字（站点域名、棋牌/彩金广告等）直接烧进正片画面，
既不能按分片删除、也不适合整段裁剪。本模块对每个 HLS 分片抽 1 帧做 OCR，
命中用户自定义关键词后，只把文字所在的矩形区域模糊掉，其余画面与音频
保持原样。

工程约束（很重要）：
- 任何异常/超时都必须降级为「原样返回」，绝不影响播放；
- 只在用户显式启用、且当前源命中启用列表时进入该链路；
- 命中区域按「剧集目录」缓存，命中结果按「分片路径 + 区域 + 参数」磁盘缓存，
  重看/拖进度条时直接命中缓存，不再重复 OCR 与转码。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path

from config import config as _cfg

_LOG = logging.getLogger(__name__)

_STATE_DIR = Path(__file__).resolve().parent.parent / "state" / "textblur"
_REGION_TTL = 900.0      # 命中区域记忆时长（秒）
_MISS_TTL = 300.0        # 未命中记忆时长（秒），避免同集每片都重扫
_FFMPEG_TIMEOUT = 30.0
_FRAME_TIMEOUT = 20.0

_ENGINE = None
_ENGINE_LOCK = threading.Lock()
_ENGINE_ERR = ""
_SEM = None
_SEM_LOCK = threading.Lock()

_REGIONS: dict[str, dict] = {}
_REGIONS_LOCK = threading.Lock()

_PUT_COUNT = 0


# --------------------------------------------------------------------------
# 配置
# --------------------------------------------------------------------------
def settings() -> dict:
    try:
        st = _cfg.text_blur()
    except Exception:
        st = {}
    return st or {}


def keywords_of(st: dict | None = None) -> list[str]:
    st = st or settings()
    out: list[str] = []
    for k in (st.get("keywords") or []):
        k = _norm(k)
        if k:
            out.append(k)
    return out


def _title_source_id(guid: str) -> str:
    """按标题 guid 反查它来自哪个资源站（titles.json 里的 online_id 前缀）。

    播放目标的 line 字段是「线路组名」（如 subyun / dbku），并不含资源站 id，
    仅凭 line 无法判断用户勾选的是哪个源；标题记录里的 online_id 才是
    `<源id>:<vod_id>`，因此需要按 guid 回查一次。
    """
    if not guid:
        return ""
    try:
        import store as _store
        brief = _store.store.get_title_by_guid(str(guid)) or {}
        oid = str(brief.get("online_id") or "")
        if not oid and brief.get("provider"):
            return str(brief.get("provider"))
        return oid.split(":", 1)[0]
    except Exception:
        return ""


def _catalog_source_of(picked: dict) -> str:
    """独立库/媒体库直连播放时的来源 id。

    这类播放目标不经过搜索，store 里没有标题记录（_title_source_id 必然为空），
    但 catalog 的身份表里记着 `catalog_source`（建库时的真实资源站 id），
    按 online_guid / guid 反查一次即可恢复「按源启用」的判定。
    """
    for g in (picked.get("online_guid"), picked.get("guid"),
              picked.get("media_guid"), picked.get("mg")):
        if not g:
            continue
        try:
            import catalog as _catmod
            _cat = getattr(_catmod, "catalog", _catmod)
            brief = (_cat.identity_of_guid(str(g))
                     or _cat.find_brief_by_guid(str(g)) or {})
            sid = str((brief or {}).get("catalog_source") or "")
            if sid:
                return sid
        except Exception:
            continue
    return ""


def _known_source_ids() -> set[str]:
    """配置里全部资源站 id，用于判断当前线路来源是否「判得出来」。"""
    try:
        return {str(s.get("id") or "") for s in _cfg.all_sources() if s.get("id")}
    except Exception:
        return set()


def _source_keys(picked: dict, provider_name: str = "") -> list[str]:
    """当前线路可能对应的源标识（id / 线路名 / 显示名 / play_from / 标题来源）。"""
    keys: list[str] = []
    try:
        line = str(picked.get("line") or "")
        if "::" in line:
            sid, lname = line.split("::", 1)
            keys += [sid, lname, line]
        elif line:
            keys.append(line)
        for f in ("play_from", "provider", "source"):
            v = str(picked.get(f) or "")
            if v:
                keys.append(v)
        if provider_name:
            keys.append(provider_name)
        # 标题自身携带的来源 id（内存路径）
        oid = str(picked.get("online_id") or "")
        if oid:
            keys.append(oid.split(":", 1)[0])
        # 独立库/媒体库直连：catalog 身份表里的真实来源 id
        cs = _catalog_source_of(picked)
        if cs:
            keys.append(cs)
        # 回查标题记录（播放路径只有 online_guid）
        sid = _title_source_id(str(picked.get("online_guid") or ""))
        if sid:
            keys.append(sid)
    except Exception:
        pass
    return [k for k in dict.fromkeys(keys) if k]


def _host_key(url) -> str:
    """取域名的可比较部分（后两级），用于弱匹配资源站 API 域名。"""
    try:
        from urllib.parse import urlsplit
        host = (urlsplit(str(url or "")).hostname or "").lower()
        parts = [p for p in host.split(".") if p]
        if len(parts) >= 2:
            return ".".join(parts[-2:])
        return host
    except Exception:
        return ""


def _picked_hosts(picked: dict) -> set[str]:
    """播放目标可能暴露的资源站域名（分片实际地址 + 请求头 Referer/Origin）。"""
    out: set[str] = set()
    try:
        h = _host_key(picked.get("url"))
        if h:
            out.add(h)
        hdr = picked.get("headers") or {}
        if isinstance(hdr, dict):
            for name in ("Referer", "referer", "Origin", "origin"):
                h = _host_key(hdr.get(name))
                if h:
                    out.add(h)
    except Exception:
        pass
    return out


def _matched_by_host(picked: dict, srcs: list[str]) -> bool:
    """标题缓存已淘汰、无法按 online_id 判断来源时，用域名兜底匹配。"""
    hosts = _picked_hosts(picked or {})
    if not hosts:
        return False
    try:
        by_id = {str(s.get("id") or ""): s for s in _cfg.all_sources()}
    except Exception:
        return False
    for s in srcs:
        src = by_id.get(s)
        if not src:
            continue
        api_host = _host_key(src.get("api"))
        if api_host and api_host in hosts:
            return True
    return False


def active(picked: dict, provider_name: str = "") -> bool:
    """该分片是否应进入文字遮挡链路。"""
    try:
        st = settings()
        if not st.get("enabled"):
            return False
        if not keywords_of(st):
            return False
        raw_srcs = st.get("sources") or []
        if isinstance(raw_srcs, str):
            raw_srcs = [raw_srcs]
        srcs = [str(s).strip() for s in raw_srcs if str(s).strip()]
        if not srcs:
            return True  # 未指定源 = 全部源启用
        keys = _source_keys(picked or {}, provider_name)
        # 独立库/分类库（catalog_source 形如 indie-<js源key>-<分类hash>）是「按
        # JS 源分类建库」的媒体库，不是用户在「启用源」里勾得到的资源站；把它
        # 按白名单过滤掉就等于这些库永远不遮挡，用户表现为「勾不勾都一样没效果」。
        if any(str(k).lower().startswith("indie-") for k in keys):
            return True
        low_keys = [k.lower() for k in keys]
        for s in srcs:
            sl = s.lower()
            for k in low_keys:
                if k == sl or sl in k:
                    return True
                # 兼容 line 为裸线路名、key 更长的历史数据，避免短名误命中
                if len(k) >= 6 and k in sl:
                    return True
        # 标题缓存已淘汰时按资源站域名兜底，避免勾选源后整条链路失效
        if _matched_by_host(picked or {}, srcs):
            return True
        # 来源完全判不出来（独立库直连、标题记录已淘汰、线索全不命中任何已知源）：
        # 用户既然已启用关键词遮挡，就按「启用」处理，避免静默失效。
        known = _known_source_ids()
        if known and not (set(keys) & known):
            try:
                if st.get("fallback_unknown") is not False:
                    return True
            except Exception:
                return True
        # 勾选了源但当前标题来自其它源时一律不遮挡
        return False
    except Exception:
        return False


# --------------------------------------------------------------------------
# OCR 引擎
# --------------------------------------------------------------------------
def engine_available() -> tuple[bool, str]:
    global _ENGINE, _ENGINE_ERR
    if _ENGINE is not None:
        return True, ""
    if _ENGINE_ERR:
        return False, _ENGINE_ERR
    try:
        import rapidocr_onnxruntime  # noqa: F401
        return True, ""
    except Exception as exc:  # noqa: BLE001
        _ENGINE_ERR = f"{type(exc).__name__}: {exc}"
        return False, _ENGINE_ERR


def _engine():
    """进程内单例 OCR 引擎（首次调用约 1~2s 加载模型）。"""
    global _ENGINE, _ENGINE_ERR
    if _ENGINE is not None:
        return _ENGINE
    with _ENGINE_LOCK:
        if _ENGINE is not None:
            return _ENGINE
        try:
            from rapidocr_onnxruntime import RapidOCR
            _ENGINE = RapidOCR()
            _ENGINE_ERR = ""
        except Exception as exc:  # noqa: BLE001
            _ENGINE_ERR = f"{type(exc).__name__}: {exc}"
            _LOG.warning("videoblur: OCR 引擎不可用: %s", _ENGINE_ERR)
            raise
    return _ENGINE


def _sem():
    global _SEM
    if _SEM is None:
        with _SEM_LOCK:
            if _SEM is None:
                try:
                    n = int(settings().get("workers") or 2)
                except Exception:
                    n = 2
                _SEM = asyncio.Semaphore(max(1, min(4, n)))
    return _SEM


# --------------------------------------------------------------------------
# 工具
# --------------------------------------------------------------------------
def _norm(s: str) -> str:
    """关键词/识别文本归一化：去空白、小写、全角转半角。"""
    s = str(s or "")
    out = []
    for ch in s:
        o = ord(ch)
        if 0xFF01 <= o <= 0xFF5E:
            ch = chr(o - 0xFEE0)
        elif o == 0x3000:
            ch = " "
        if ch.isspace():
            continue
        out.append(ch.lower())
    return "".join(out)


def _ffmpeg() -> str:
    return os.environ.get("FFMPEG_BIN") or "ffmpeg"


def _state_dir() -> Path:
    d = Path(_STATE_DIR)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _episode_key(seg_url: str, st: dict) -> str:
    """以分片所在目录作为「集」的标识（同一集的分片共享检测结果）。"""
    try:
        path = urllib.parse.urlsplit(seg_url).path
    except Exception:
        path = seg_url
    d = path.rsplit("/", 1)[0]
    return hashlib.sha1(d.encode("utf-8", "ignore")).hexdigest()[:20]


def _seg_key(seg_url: str, regions: list, st: dict) -> str:
    try:
        p = urllib.parse.urlsplit(seg_url).path
    except Exception:
        p = seg_url
    blobs = json.dumps([p, regions, st.get("blur_power"), st.get("padding")],
                       ensure_ascii=False, sort_keys=True)
    return hashlib.sha1(blobs.encode("utf-8", "ignore")).hexdigest()


# --------------------------------------------------------------------------
# 区域检测
# --------------------------------------------------------------------------
_DETECT_FRAME_IDX = (8, 60, 150)


def _grab_frame(ts_path: str, out_png: str, width: int, idx: int = 8) -> bool:
    """抓分片里第 idx 帧（0 起），用于 OCR。"""
    vf = f"select=eq(n\\,{int(idx)}),scale={int(width)}:-2"
    cmd = [_ffmpeg(), "-hide_banner", "-loglevel", "error", "-y",
           "-i", ts_path, "-vf", vf, "-vsync", "0", "-frames:v", "1", out_png]
    try:
        subprocess.run(cmd, timeout=_FRAME_TIMEOUT, check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        return False
    return os.path.exists(out_png) and os.path.getsize(out_png) > 1024


def _merge_boxes(boxes: list[tuple[int, int, int, int]],
                 W: int, H: int) -> list[tuple[int, int, int, int]]:
    """把同一行/相邻的文字框合并成尽量少的矩形块（多行广告词并成一块）。"""
    if not boxes:
        return []
    items = sorted(boxes, key=lambda b: (b[1], b[0]))
    merged: list[list[float]] = [list(items[0])]
    for x, y, w, h in items[1:]:
        done = False
        for m in merged:
            mx, my, mw, mh = m
            # 只合并同一行的相邻文字框：垂直方向有明显重叠、水平间隙小于一行高。
            # 跨行不再合并，避免把多行广告并成一大块、连带把台词字幕罩住
            vo = max(0, min(my + mh, y + h) - max(my, y))
            hgap = max(0, max(mx, x) - min(mx + mw, x + w))
            if vo > 0.5 * min(mh, h) and hgap < 0.6 * max(mh, h):
                nx, ny = min(mx, x), min(my, y)
                m[0], m[1] = nx, ny
                m[2] = max(mx + mw, x + w) - nx
                m[3] = max(my + mh, y + h) - ny
                done = True
                break
        if not done:
            merged.append([x, y, w, h])
    # 过滤过小的框（噪点/误检），并按面积从大到小
    out = []
    for x, y, w, h in merged:
        if w < 0.02 * W or h < 0.012 * H:
            continue
        out.append((int(x), int(y), int(w), int(h)))
    out.sort(key=lambda b: b[2] * b[3], reverse=True)
    return out[:6]


def _detect_png(png: str, st: dict, kws: list[str], min_score: float) -> tuple[list[list[int]], bool]:
    """对单帧做 OCR，返回 (归一化区域, 是否命中)。"""
    eng = _engine()
    res, _ = eng(png)
    if not res:
        return [], False
    try:
        import cv2
        img = cv2.imread(png)
        H, W = img.shape[:2]
    except Exception:
        H, W = 720, 1280
    boxes = []
    for item in res:
        try:
            box, text, score = item
        except Exception:
            continue
        if float(score) < min_score:
            continue
        t = _norm(text)
        if not t or not any(k in t for k in kws):
            continue
        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        x0, y0 = int(min(xs)), int(min(ys))
        x1, y1 = int(max(xs)), int(max(ys))
        if x1 - x0 < 8 or y1 - y0 < 8:
            continue
        boxes.append((x0, y0, x1 - x0, y1 - y0))
    if not boxes:
        return [], False
    merged = _merge_boxes(boxes, W, H)
    if not merged:
        return [], False
    try:
        pad = int(st.get("padding") or 120)
    except Exception:
        pad = 120
    norm_regions = []
    for x, y, w, h in merged:
        # 只做很小的外扩：横向少量，纵向几乎不扩，避免把紧邻的台词字幕一起罩住
        px = int(pad * W / 10000)
        py = max(2, int(pad * H / 10000 * 0.2))
        x = max(0, x - px)
        y = max(0, y - py)
        w = min(W - x, w + 2 * px)
        h = min(H - y, h + 2 * py)
        if w <= 0 or h <= 0:
            continue
        norm_regions.append([
            int(round(x * 10000 / W)), int(round(y * 10000 / H)),
            int(round(w * 10000 / W)), int(round(h * 10000 / H)),
        ])
    return norm_regions, bool(norm_regions)


def _detect_regions(body: bytes, st: dict,
                    frames: int | None = None) -> tuple[list[list[int]], bool]:
    """返回 (归一化区域列表[0..10000], 是否命中)。异常时返回 ([], False)。

    逐帧识别，任意一帧命中关键词即视为命中（用该帧区域），全部帧干净才判定
    广告结束——避免单帧正好处于文字滚动空档而提前解除遮挡。
    """
    kws = keywords_of(st)
    if not kws:
        return [], False
    try:
        min_score = float(st.get("min_score") or 0.5)
    except Exception:
        min_score = 0.5
    try:
        width = int(st.get("detect_width") or 720)
    except Exception:
        width = 720
    width = max(320, min(1280, width))
    try:
        want = int(frames if frames is not None
                   else (st.get("detect_frames") or 3))
    except Exception:
        want = 3
    idxs = _DETECT_FRAME_IDX[:max(1, min(len(_DETECT_FRAME_IDX), want))]
    tmpdir = tempfile.mkdtemp(dir=str(_state_dir()), prefix="d_")
    try:
        ts = os.path.join(tmpdir, "s.ts")
        with open(ts, "wb") as f:
            f.write(body)
        for i, idx in enumerate(idxs):
            png = os.path.join(tmpdir, "f_%02d.png" % i)
            if not _grab_frame(ts, png, width, idx):
                continue
            try:
                regions, hit = _detect_png(png, st, kws, min_score)
            except Exception as exc:  # noqa: BLE001
                _LOG.warning("videoblur detect frame fail: %s: %s",
                             type(exc).__name__, exc)
                continue
            if hit:
                return regions, True
        return [], False
    except Exception as exc:  # noqa: BLE001
        _LOG.warning("videoblur detect fail: %s: %s", type(exc).__name__, exc)
        return [], False
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _regions_for(epkey: str, seg_index: int | None) -> tuple[list[list[int]] | None, bool, bool]:
    """返回 (区域, 是否命中, 是否需要重新检测)。

    - 命中段：仅同片重试/小幅回退沿用区域；只要正常往前播，就逐片复检，
      关键词广告一消失当片立即解除遮挡，不再整集沿用；
    - 未命中段：常规每 detect_every 片复检一次；但广告刚结束的一段时间内
      逐片盯，广告再次出现能立刻恢复遮挡；
    - 分片序号解析不出来时一律重新检测，保证不误遮。
    """
    with _REGIONS_LOCK:
        rec = _REGIONS.get(epkey)
    if not rec:
        return None, False, True
    ttl = _REGION_TTL if rec.get("hit") else _MISS_TTL
    if time.time() - float(rec.get("ts") or 0) > ttl:
        return None, False, True
    regions = list(rec.get("regions") or [])
    hit = bool(rec.get("hit"))
    check = rec.get("check")
    if seg_index is None or check is None:
        return regions, hit, True
    gap = int(seg_index) - int(check)
    if hit:
        # 只对同片重复请求和回退拖动沿用；往前播必须复检，广告结束即解除
        if -3 <= gap <= 0:
            return regions, True, False
    else:
        try:
            every = int(settings().get("detect_every") or 3)
        except Exception:
            every = 3
        every = max(1, min(10, every))
        try:
            after = float(settings().get("hit_watch_seconds") or 180)
        except Exception:
            after = 180.0
        last_hit = float(rec.get("last_hit_ts") or 0)
        if last_hit and after > 0 and time.time() - last_hit <= after:
            every = 1  # 广告刚结束的窗口内逐片复查，广告回来立即恢复遮挡
        if -1 <= gap < every:
            return [], False, False
    return regions, hit, True


def _store_regions(epkey: str, regions: list[list[int]], hit: bool,
                   seg_index: int | None = None) -> None:
    now = time.time()
    with _REGIONS_LOCK:
        prev = _REGIONS.get(epkey) or {}
        rec = {"ts": now, "regions": regions, "hit": hit, "check": seg_index}
        if hit:
            # 记录最近一次命中时间，供“广告结束后的高频复查窗口”使用
            rec["last_hit_ts"] = now
        elif prev.get("last_hit_ts"):
            rec["last_hit_ts"] = prev["last_hit_ts"]
        _REGIONS[epkey] = rec
        if len(_REGIONS) > 400:  # 简单上限，避免长期运行内存增长
            for k in list(_REGIONS)[:100]:
                _REGIONS.pop(k, None)


def _seg_index(seg_url: str) -> int | None:
    """从分片文件名里取序号（plist12.ts / seg-12.ts / 003.ts 都能识别）。"""
    try:
        name = urllib.parse.urlsplit(seg_url).path.rsplit("/", 1)[-1]
    except Exception:
        return None
    m = re.search(r"(\d+)", name)
    if not m:
        return None
    try:
        return int(m.group(1))
    except Exception:
        return None


# --------------------------------------------------------------------------
# 模糊转码
# --------------------------------------------------------------------------
def _build_filter(regions: list[list[int]], W: int, H: int, power: int) -> str:
    """按归一化区域构造 filter_complex（多区域链式 overlay）。"""
    parts = []
    boxes = []
    for nx, ny, nw, nh in regions:
        x = int(nx * W / 10000) & ~1
        y = int(ny * H / 10000) & ~1
        w = int(nw * W / 10000) & ~1
        h = int(nh * H / 10000) & ~1
        x = max(0, min(x, W - 2))
        y = max(0, min(y, H - 2))
        w = max(16, min(w, W - x))
        h = max(16, min(h, H - y))
        boxes.append((x, y, w, h))
    if not boxes:
        return ""
    cur = "[0:v]"
    r = max(4, min(24, int(power) or 12))
    # boxblur 的半径不是随便填的，超过区域尺寸会直接 EINVAL 让整片转码失败：
    #   - luma_radius / alpha_radius（未显式指定时默认沿用 luma）<= min(w,h)/2
    #   - chroma_radius <= 12，且 <= min(w,h)/4（色度平面是半尺寸）
    # 广告条通常很扁（高 40~60px），按固定 24 必炸，这里按每个区域实测尺寸收敛。
    for i, (x, y, w, h) in enumerate(boxes):
        last = i == len(boxes) - 1
        # 每级链路使用互不相同的 label：旧代码把 overlay 的输出重新命名为上一级
        # split 的 [s{i}]，ffmpeg 8 会把这种同名出入参当成环、滤波图刚起来就
        # EOF，编码器拿不到任何一帧（rc=234 / "Could not open encoder before EOF"）。
        outl = "[vout]" if last else f"[ov{i}]"
        rr = max(2, min(r, min(w, h) // 2 - 1))
        cr = max(1, min(12, rr // 2, max(1, min(w, h) // 4 - 1)))
        # 半径被区域尺寸压小时用更高的 pass 次数补偿模糊强度
        rp = 2 if rr >= r else 3
        parts.append(f"{cur}split=2[base{i}][blur{i}]")
        parts.append(f"[blur{i}]crop={w}:{h}:{x}:{y},"
                     f"boxblur={rr}:{rp}:{cr}:1[bb{i}]")
        parts.append(f"[base{i}][bb{i}]overlay={x}:{y}{outl}")
        cur = outl
    return ";".join(parts)


def _probe_size(ts_path: str) -> tuple[int, int]:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height", "-of", "csv=p=0", ts_path],
            capture_output=True, text=True, timeout=15).stdout.strip()
        m = re.search(r"(\d{2,5})\s*,\s*(\d{2,5})", out)
        if m:
            return int(m.group(1)), int(m.group(2))
    except Exception:
        pass
    return 0, 0


def _blur_ts(body: bytes, regions: list[list[int]], st: dict) -> bytes | None:
    tmpdir = tempfile.mkdtemp(dir=str(_state_dir()), prefix="b_")
    try:
        src = os.path.join(tmpdir, "in.ts")
        dst = os.path.join(tmpdir, "out.ts")
        with open(src, "wb") as f:
            f.write(body)
        W, H = _probe_size(src)
        if not W or not H:
            return None
        try:
            power = int(st.get("blur_power") or 12)
        except Exception:
            power = 12
        fc = _build_filter(regions, W, H, power)
        if not fc:
            return None
        cmd = [_ffmpeg(), "-hide_banner", "-loglevel", "error", "-y", "-i", src,
               "-filter_complex", fc, "-map", "[vout]", "-map", "0:a?",
               "-c:v", "libx264", "-preset", "ultrafast", "-crf", "30",
               "-x264-params", "rc-lookahead=0:sync-lookahead=0:bframes=0",
               "-c:a", "copy", "-copyts", "-muxdelay", "0", "-muxpreload", "0",
               "-f", "mpegts", dst]
        t0 = time.monotonic()
        proc = subprocess.run(cmd, timeout=_FFMPEG_TIMEOUT,
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        if proc.returncode != 0 or not os.path.exists(dst):
            _LOG.warning("videoblur ffmpeg fail rc=%s %s", proc.returncode,
                         (proc.stderr or b"")[-200:])
            return None
        data = Path(dst).read_bytes()
        if len(data) < 1024 or data[0] != 0x47:
            return None
        _LOG.info("videoblur: %dx%d %d regions %.2fs in=%dB out=%dB",
                  W, H, len(regions), time.monotonic() - t0, len(body), len(data))
        return data
    except Exception as exc:  # noqa: BLE001
        _LOG.warning("videoblur transcode fail: %s: %s", type(exc).__name__, exc)
        return None
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


# --------------------------------------------------------------------------
# 磁盘缓存
# --------------------------------------------------------------------------
def _cache_path(key: str) -> Path:
    d = _state_dir() / "seg"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{key}.ts"


def _cache_get(key: str) -> bytes | None:
    p = _cache_path(key)
    try:
        if p.exists():
            data = p.read_bytes()
            if len(data) > 1024 and data[0] == 0x47:
                try:
                    os.utime(p, None)
                except Exception:
                    pass
                return data
    except Exception:
        pass
    return None


def _cache_put(key: str, data: bytes) -> None:
    global _PUT_COUNT
    p = _cache_path(key)
    try:
        tmp = p.with_suffix(".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, p)
    except Exception:
        return
    _PUT_COUNT += 1
    if _PUT_COUNT % 20 == 1:
        try:
            _evict()
        except Exception:
            pass


def _cache_max_bytes(st: dict | None = None) -> int:
    st = st or settings()
    try:
        mb = int(st.get("cache_mb") or 1024)
    except Exception:
        mb = 1024
    return max(0, min(20480, mb)) * 1024 * 1024


def _evict() -> None:
    limit = _cache_max_bytes()
    if limit <= 0:
        return
    d = _state_dir() / "seg"
    if not d.exists():
        return
    files = []
    total = 0
    for p in d.glob("*.ts"):
        try:
            s = p.stat()
        except Exception:
            continue
        files.append((s.st_mtime, s.st_size, p))
        total += s.st_size
    if total <= limit:
        return
    files.sort()
    for _, size, p in files:
        if total <= limit:
            break
        try:
            p.unlink()
            total -= size
        except Exception:
            pass


def cache_stats() -> dict:
    d = _state_dir() / "seg"
    n = 0
    size = 0
    if d.exists():
        for p in d.glob("*.ts"):
            try:
                n += 1
                size += p.stat().st_size
            except Exception:
                pass
    return {"files": n, "bytes": size}


def clear_cache() -> int:
    d = _state_dir() / "seg"
    n = 0
    if d.exists():
        for p in d.glob("*"):
            try:
                p.unlink()
                n += 1
            except Exception:
                pass
    with _REGIONS_LOCK:
        _REGIONS.clear()
    return n


# --------------------------------------------------------------------------
# 对外入口
# --------------------------------------------------------------------------
async def maybe_blur(body: bytes, seg_url: str, picked: dict,
                     provider_name: str = "") -> bytes | None:
    """命中则返回处理后的 TS 字节；未启用/未命中/失败均返回 None（原样直通）。"""
    try:
        st = settings()
        if not st.get("enabled") or not keywords_of(st):
            return None
        if not active(picked or {}, provider_name):
            return None
        ok, _err = engine_available()
        if not ok:
            return None
        if not body or body[0] != 0x47 or len(body) < 2048:
            return None
        epkey = _episode_key(seg_url, st)
        _idx = _seg_index(seg_url)
        regions, hit, need_detect = _regions_for(epkey, _idx)
        if need_detect:
            # 广告刚结束的复查窗口内多帧确认，避免单帧漏检提前解除遮挡；
            # 常规巡检单帧即可，省 OCR 时间
            want = 1
            try:
                watch = float(st.get("hit_watch_seconds") or 180)
            except Exception:
                watch = 180.0
            with _REGIONS_LOCK:
                _rec = dict(_REGIONS.get(epkey) or {})
            _lh = float(_rec.get("last_hit_ts") or 0)
            if _lh and watch > 0 and time.time() - _lh <= watch:
                try:
                    want = int(st.get("detect_frames") or 3)
                except Exception:
                    want = 3
            async with _sem():
                regions, hit = await asyncio.to_thread(
                    _detect_regions, body, st, want)
            _store_regions(epkey, regions or [], hit, _idx)
        if not hit or not regions:
            return None
        key = _seg_key(seg_url, regions, st)
        cached = _cache_get(key)
        if cached is not None:
            return cached
        async with _sem():
            out = await asyncio.to_thread(_blur_ts, body, regions, st)
        if out:
            _cache_put(key, out)
        return out
    except Exception as exc:  # noqa: BLE001
        _LOG.warning("videoblur skip: %s: %s", type(exc).__name__, exc)
        return None
