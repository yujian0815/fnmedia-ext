#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""海报角标合成：在海报图上叠加「网盘资源 ☁️」与「源健康点」角标。

飞牛原生媒体库海报墙不接受自定义 UI 标记，唯一能被用户直接看到的途径就是把角标
烧进海报图片本身。这里用 Pillow 合成：
  - 左上：网盘资源徽标（☁ + 网盘名，金底）；
  - 右上：健康点（绿/黄/红 = 该资源当前最优线路的健康画像）；
合成结果按 (图片字节哈希, 角标参数) 做内存 LRU 缓存，海报请求高频、绝大多数命中缓存，
PIL 只在首张合成时跑一次。通用能力（不含任何私有源信息），公开构建保留。
"""
from __future__ import annotations

import asyncio
import atexit
import functools
import hashlib
import io
import threading
from concurrent.futures import ThreadPoolExecutor

try:
    from PIL import Image, ImageDraw, ImageFont
except Exception:  # noqa: BLE001
    Image = None  # type: ignore

_CACHE: dict[tuple, bytes] = {}
_CACHE_MAX = 400
_LOCK = threading.Lock()
# 海报装饰（解码/裁切/绘制/重编码）是 CPU 阻塞任务。绝不能占用 asyncio 默认
# 线程池：那个池同时承担 httpx 的 DNS/连接工作，整面海报墙并发烧角标时会反把
# 回源请求拖成排队，表现为“海报越刷越慢”。这里用独立小池。海报墙一次会并发
# 十几张角标图，2 路会排到 4s 以上；4 路在 20 核机器上 CPU 占用可忽略，墙明显更快。
_DECOR_EXECUTOR = ThreadPoolExecutor(max_workers=4,
                                     thread_name_prefix="poster-decor")
atexit.register(_DECOR_EXECUTOR.shutdown, wait=False)

# 海报墙卡片实际显示宽度约 300px，4K 客户端也远小于 640px。角标只需在这个
# 尺寸下清晰，没必要对 1000–2000px 原图做全尺寸解码、绘制和重编码：那会把
# 每张图的 CPU 与输出字节放大 4–10 倍。先让 JPEG draft 按 DCT 降采样，再在
# 必要时 thumbnail 到 640px 上限，最后才裁切/画角标。
_MAX_SIDE = 640


def _open_rgb(data: bytes):
    """解码为 RGB，并把最长边限制在 _MAX_SIDE，避免全尺寸装饰开销。"""
    im = Image.open(io.BytesIO(data))
    try:
        w, h = im.size
        if max(w, h) > _MAX_SIDE:
            # draft 只对 JPEG 有效，但没有副作用；让解码器直接按 1/2、1/4…
            # 缩放，省掉整张原图的解码与内存拷贝。
            im.draft("RGB", (_MAX_SIDE, _MAX_SIDE))
    except Exception:  # noqa: BLE001
        pass
    im = im.convert("RGB")
    if max(im.size) > _MAX_SIDE:
        im.thumbnail((_MAX_SIDE, _MAX_SIDE), Image.LANCZOS)
    return im


def _digest(data: bytes) -> bytes:
    """内容摘要作缓存键：避免内置 hash 的 64 位碰撞把 A 海报当 B 返回。"""
    return hashlib.blake2b(data, digest_size=8).digest()

# 健康等级 -> (圆点色, 中文)
_HEALTH_COLOR = {
    0: ((74, 222, 128), "优"),    # 健康 绿
    1: ((250, 204, 21), "健"),    # 慢 黄
    2: ((251, 146, 60), "差"),    # 高失败率 橙
    3: ((248, 113, 113), "死"),   # 死亡冷却 红
}
_PAN_GOLD = (218, 165, 32)


def _font(size: int):
    for path in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
    ):
        try:
            return ImageFont.truetype(path, size)
        except Exception:  # noqa: BLE001
            continue
    return ImageFont.load_default()


def _cjk_font(size: int):
    for path in (
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
        "/usr/share/fonts/truetype/arphic/uming.ttc",
    ):
        try:
            return ImageFont.truetype(path, size)
        except Exception:  # noqa: BLE001
            continue
    return _font(size)


def available() -> bool:
    return Image is not None


# 横幅（backdrop）裁切结果缓存：key=(比例, 图片内容摘要)，value 为 JPEG。
_LANDSCAPE_CACHE: dict[tuple, bytes] = {}
_LANDSCAPE_CACHE_MAX = 400


def _cache_put(cache: dict, key, data: bytes, max_items: int) -> None:
    with _LOCK:
        if len(cache) >= max_items:
            for k in list(cache)[:max_items // 4]:
                cache.pop(k, None)
        cache[key] = data


def _center_crop(im, ratio: float):
    """中心裁切到目标宽高比；已符合或参数非法时原样返回。"""
    try:
        ratio = float(ratio)
    except (TypeError, ValueError):
        return im
    if ratio <= 0:
        return im
    w, h = im.size
    if not w or not h:
        return im
    target_h = int(round(w / ratio))
    if target_h < h:
        top = (h - target_h) // 2
        return im.crop((0, top, w, top + target_h))
    if target_h > h:
        target_w = int(round(h * ratio))
        if target_w < w:
            left = (w - target_w) // 2
            return im.crop((left, 0, left + target_w, h))
    return im


def _encode_jpeg(im) -> bytes:
    out = io.BytesIO()
    im.save(out, format="JPEG", quality=88)
    return out.getvalue()


def landscape(poster_bytes: bytes, ratio: float = 16 / 9) -> bytes | None:
    """把任意比例海报中心裁切为横幅（默认 16:9），返回 JPEG 字节。

    在线资源只有竖幅封面，而飞牛「播放历史/继续观看」按横幅 backdrop 排版：
    直接塞竖图会被按竖幅渲染。这里做中心裁切（保留画面中部主体），结果按图片
    字节哈希做 LRU 缓存，历史刷新高频、绝大多数命中，PIL 只在首张跑一次。
    已经是横幅（宽≥高）的图原样转存，不做放大。无法处理时返回 None 回退原图。
    """
    if Image is None or not poster_bytes:
        return None
    try:
        ratio = float(ratio)
    except (TypeError, ValueError):
        ratio = 16 / 9
    cache_key = (round(ratio, 4), _digest(poster_bytes))
    with _LOCK:
        hit = _LANDSCAPE_CACHE.get(cache_key)
        if hit is not None:
            return hit
    try:
        im = _open_rgb(poster_bytes)
    except Exception:  # noqa: BLE001
        return None
    data = _encode_jpeg(_center_crop(im, ratio))
    _cache_put(_LANDSCAPE_CACHE, cache_key, data, _LANDSCAPE_CACHE_MAX)
    return data


def decorate(poster_bytes: bytes, pan_label: str = "",
             health_grade: int | None = None,
             crop: float | None = None) -> bytes | None:
    """一次解码完成「中心裁切 + 角标合成 + 编码」，返回 JPEG 字节。

    crop 为 None 时保持原比例；给出比例（如 16/9）时先裁切再画角标，保证右下
    健康点落在最终画面内——旧实现先烧角标再由 landscape() 裁切，横裁会把点切掉。
    无角标且无裁切时直接返回原字节，避免无意义的重编码。
    """
    if Image is None or not poster_bytes:
        return None
    if not pan_label and health_grade is None and crop is None:
        return poster_bytes
    crop_key = None
    if crop is not None:
        try:
            crop = float(crop)
        except (TypeError, ValueError):
            crop = None
        else:
            crop_key = round(crop, 4)
    cache_key = (_digest(poster_bytes), pan_label, health_grade, crop_key)
    with _LOCK:
        hit = _CACHE.get(cache_key)
        if hit is not None:
            return hit
    try:
        im = _open_rgb(poster_bytes)
    except Exception:  # noqa: BLE001
        return None
    if crop_key is not None:
        im = _center_crop(im, crop_key)
    w, h = im.size
    draw = ImageDraw.Draw(im, "RGBA")
    scale = max(1.0, w / 300.0)  # 以 300px 宽海报为基准缩放角标

    def _round_rect(xy, radius, fill):
        draw.rounded_rectangle(xy, radius=radius, fill=fill)

    # —— 左上：网盘徽标 ——
    if pan_label:
        text = "☁ " + pan_label
        fs = int(20 * scale)
        f = _cjk_font(fs)
        try:
            tb = draw.textbbox((0, 0), text, font=f)
            tw, th = tb[2] - tb[0], tb[3] - tb[1]
        except Exception:  # noqa: BLE001
            tw, th = int(len(text) * fs * 0.7), fs
        pad = int(7 * scale)
        x0, y0 = int(8 * scale), int(8 * scale)
        x1, y1 = x0 + tw + pad * 2, y0 + th + pad * 2
        _round_rect((x0, y0, x1, y1), int(7 * scale),
                    _PAN_GOLD + (235,))
        draw.text((x0 + pad, y0 + pad - int(2 * scale)), text,
                  fill=(20, 16, 4, 255), font=f)

    # —— 右下角：速度/健康点（1快绿 / 2中黄 / 3慢橙 / 0优绿）——
    if health_grade is not None and health_grade in _HEALTH_COLOR:
        color, _cn = _HEALTH_COLOR[health_grade]
        r = int(11 * scale)
        m = int(12 * scale)
        cx, cy = w - m - r, h - m - r
        draw.ellipse((cx - r, cy - r, cx + r, cy + r),
                     fill=color + (235,), outline=(0, 0, 0, 160),
                     width=max(1, int(2 * scale)))

    data = _encode_jpeg(im)
    _cache_put(_CACHE, cache_key, data, _CACHE_MAX)
    return data


def badge(poster_bytes: bytes, pan_label: str = "",
          health_grade: int | None = None) -> bytes | None:
    """只烧角标、不改比例（兼容旧调用）。"""
    return decorate(poster_bytes, pan_label, health_grade, None)


async def decorate_async(poster_bytes: bytes, pan_label: str = "",
                         health_grade: int | None = None,
                         crop: float | None = None) -> bytes | None:
    """在独立有界线程池执行 decorate，不占 asyncio 默认池（httpx 回源在用）。"""
    loop = asyncio.get_running_loop()
    fn = functools.partial(decorate, poster_bytes, pan_label, health_grade, crop)
    return await loop.run_in_executor(_DECOR_EXECUTOR, fn)
