#!/usr/bin/env python3
"""片名占位海报：TMDB 图床在本网络基本不可达时，用片名渲染深色海报（Pillow）。

接口：render(title, year) -> JPEG bytes；带内存 LRU + 磁盘缓存，失败时退回纯色图。
"""
from __future__ import annotations
import state_paths

import hashlib
import io
import os
import re
import threading
from collections import OrderedDict

from PIL import Image, ImageDraw, ImageFilter, ImageFont

W, H = 300, 450

_FONT_CANDIDATES = (
    "/usr/share/fonts-droid-fallback/truetype/DroidSansFallback.ttf",
    "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
    "/usr/share/ghostscript/10.05.1/Resource/CIDFSubst/DroidSansFallback.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
)

# 深色配色（背景上、下）
_PALETTES = (
    ((30, 36, 56), (12, 14, 22)),
    ((38, 28, 50), (14, 11, 22)),
    ((20, 40, 44), (9, 16, 19)),
    ((46, 34, 28), (20, 14, 12)),
    ((24, 32, 48), (10, 13, 21)),
    ((34, 24, 34), (13, 10, 16)),
)

_CACHE_DIR = os.path.abspath(state_paths.state_path("title-posters"))
_MEM_MAX = 240
_mem: "OrderedDict[str, bytes]" = OrderedDict()
_lock = threading.Lock()
_font_lock = threading.Lock()
_fonts: dict[int, ImageFont.FreeTypeFont] = {}


def _font_path() -> str | None:
    for p in _FONT_CANDIDATES:
        if os.path.exists(p):
            return p
    return None


_DIR_MAX = 4000        # 磁盘兜底上限：超出后按 mtime 淘汰最旧的一批
_prune_tick = [0]


def _maybe_prune() -> None:
    """偶尔（每 200 次渲染）清理一次磁盘缓存，避免片名海报无限增长。"""
    _prune_tick[0] += 1
    if _prune_tick[0] % 200:
        return
    try:
        items = [(e.stat().st_mtime, e.path) for e in os.scandir(_CACHE_DIR)
                 if e.is_file() and e.name.endswith(".jpg")]
    except OSError:
        return
    if len(items) <= _DIR_MAX:
        return
    items.sort()
    for _, path in items[:len(items) - _DIR_MAX + 500]:
        try:
            os.remove(path)
        except OSError:
            pass


_FP = _font_path()


def available() -> bool:
    return _FP is not None


def _font(size: int):
    with _font_lock:
        f = _fonts.get(size)
        if f is None:
            f = ImageFont.truetype(_FP, size)
            _fonts[size] = f
    return f


def _bg(seed: int) -> Image.Image:
    top, bottom = _PALETTES[seed % len(_PALETTES)]
    im = Image.new("RGB", (W, H), bottom)
    d = ImageDraw.Draw(im)
    for y in range(H):
        r = y / float(H - 1)
        d.line([(0, y), (W, y)], fill=(
            int(top[0] + (bottom[0] - top[0]) * r),
            int(top[1] + (bottom[1] - top[1]) * r),
            int(top[2] + (bottom[2] - top[2]) * r)))
    # 柔光斑，避免整张纯色发闷
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    cx = 60 + (seed * 37) % 180
    gd.ellipse([cx - 110, 40 - 60, cx + 110, 40 + 160], fill=(255, 255, 255, 26))
    cy = 300 + (seed * 53) % 90
    gd.ellipse([W - 150, cy - 90, W + 90, cy + 110], fill=(255, 255, 255, 16))
    glow = glow.filter(ImageFilter.GaussianBlur(38))
    im = Image.alpha_composite(im.convert("RGBA"), glow).convert("RGB")
    return im


def _wrap(draw: ImageDraw.ImageDraw, text: str, font, max_w: int, max_lines: int) -> list[str]:
    lines: list[str] = []
    cur = ""
    for ch in text:
        if ch == "\n":
            lines.append(cur)
            cur = ""
            if len(lines) >= max_lines:
                break
            continue
        trial = cur + ch
        if draw.textlength(trial, font=font) <= max_w or not cur:
            cur = trial
        else:
            lines.append(cur)
            cur = ch
            if len(lines) >= max_lines:
                break
    if cur and len(lines) < max_lines:
        lines.append(cur)
    if not lines:
        return []
    # 超出行数则末行加省略号
    used = "".join(lines)
    if len(used) < len(text.replace("\n", "")):
        last = lines[-1]
        while last and draw.textlength(last + "…", font=font) > max_w:
            last = last[:-1]
        lines[-1] = (last or "") + "…"
    return lines


def _draw(title: str, year: str, seed: int) -> bytes:
    im = _bg(seed)
    d = ImageDraw.Draw(im)
    max_w = W - 56

    size = 34
    for cand in (34, 30, 26, 22):
        size = cand
        f = _font(cand)
        if d.textlength(title, font=f) <= max_w * 3:
            break

    font = _font(size)
    lines = _wrap(d, title, font, max_w, 3)
    lh = int(size * 1.32)
    total = lh * len(lines)
    top = int(H * 0.50 - total / 2)
    for i, ln in enumerate(lines):
        lw = d.textlength(ln, font=font)
        x = (W - lw) / 2
        y = top + i * lh
        d.text((x + 1, y + 1), ln, font=font, fill=(0, 0, 0))
        d.text((x, y), ln, font=font, fill=(246, 248, 255))

    # 顶部细线 + 底部年份（不再写死第三方站名，避免混淆资源来源）
    d.line([(W / 2 - 22, 44), (W / 2 + 22, 44)], fill=(255, 255, 255), width=2)
    if year:
        small = _font(13)
        fw = d.textlength(year, font=small)
        d.text(((W - fw) / 2, H - 46), year, font=small, fill=(154, 164, 187))

    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=84, optimize=True)
    return buf.getvalue()


def trim(level: int = 1) -> int:
    """memguard 回调：收缩标题海报内存缓存（磁盘缓存仍可命中，无功能损失）。"""
    target = max(16, _MEM_MAX // (4 if int(level) >= 2 else 2))
    dropped = 0
    with _lock:
        while len(_mem) > target:
            _mem.popitem(last=False)
            dropped += 1
    return dropped


def render(title: str, year: str = "") -> bytes:
    title = (title or "").strip()
    _y = "".join(ch for ch in str(year or "") if ch.isdigit())
    # 只认 19xx/20xx 四年份：客户端会把 "?w=400" 这类查询串误当 year 传进来
    year = _y[:4] if re.match(r"^(?:19|20)\d{2}$", _y[:4]) else ""
    # 版本盐：改过版式（例如去掉写死的站名）后旧磁盘缓存自然失效
    key = hashlib.md5(f"{title}|{year}|v2".encode("utf-8")).hexdigest()
    with _lock:
        hit = _mem.get(key)
        if hit is not None:
            _mem.move_to_end(key)
            return hit

    path = os.path.join(_CACHE_DIR, key + ".jpg")
    try:
        with open(path, "rb") as fp:
            body = fp.read()
        if body:
            with _lock:
                _mem[key] = body
                while len(_mem) > _MEM_MAX:
                    _mem.popitem(last=False)
            return body
    except OSError:
        pass

    if not _FP:
        raise RuntimeError("no font")
    seed = int(key[:6], 16)
    body = _draw(title, year, seed)

    try:
        os.makedirs(_CACHE_DIR, exist_ok=True)
        tmp = path + ".tmp%d-%d" % (os.getpid(), threading.get_ident())
        with open(tmp, "wb") as fp:
            fp.write(body)
        os.replace(tmp, path)
    except OSError:
        pass
    _maybe_prune()

    with _lock:
        _mem[key] = body
        while len(_mem) > _MEM_MAX:
            _mem.popitem(last=False)
    return body
