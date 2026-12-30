#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""驱动注册表：协议名 -> 实现类。

新增一种站点协议只需实现同一套接口，并在 _BUILTIN 里登记一行：

  protocol = "xxx"
  categories()                -> list[Category]
  home(page)                  -> Page
  category(cat_id, page)      -> Page
  search(keyword, page)       -> Page
  detail(media_id)            -> MediaDetail（episodes[*].play_ref 可为集号或直链）
  resolve_stream(media_id, play_ref) -> {"manifest", "kind", "headers"}
  decode_poster(raw)          -> (bytes, mime)

可选类属性：
  stream_suffix        播放地址后缀（默认 .m3u8）
  poster_needs_proxy   海报是否必须经引擎代理（防盗链/加密封面）
  media_cross_origin   是否允许密钥/分片与清单不同源
  media_origin_suffixes 允许的媒体域族（DNS 标签边界）
  auto_policy          由探测/校验阶段自动学习媒体域族（苹果CMS 类站点）
"""
from __future__ import annotations

import importlib

from ..errors import DriverError

_BUILTIN = {
    "dongpian": ("hgengine.drivers.dongpian", "DongpianSite"),
}

#: 站点配置里常见别名 -> 规范协议名
_ALIAS = {
    "dp": "dongpian", "dongpiandi": "dongpian", "懂片帝": "dongpian",
}

_CACHE: dict = {}


def normalize(name: str) -> str:
    key = str(name or "").strip().lower()
    return _ALIAS.get(key, key)


def get_driver(name: str):
    key = normalize(name)
    if key in _CACHE:
        return _CACHE[key]
    spec = _BUILTIN.get(key)
    if not spec:
        raise DriverError("未知驱动协议: %s（可用: %s）" % (name, ", ".join(available())))
    module = importlib.import_module(spec[0])
    cls = getattr(module, spec[1])
    _CACHE[key] = cls
    return cls


def build_site(site_id: str, conf: dict):
    """按 conf['driver'] 构造站点实例（不经过 SiteRegistry，供探测/校验用）。"""
    return get_driver(conf.get("driver"))(site_id, conf)


def available() -> list[str]:
    return sorted(_BUILTIN)


def protocols() -> dict:
    return {name: "%s.%s" % spec for name, spec in sorted(_BUILTIN.items())}
