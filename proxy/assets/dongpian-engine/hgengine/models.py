#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""中性数据模型：与具体站点协议解耦的卡片/详情/分页结构。"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Any


@dataclass
class Category:
    id: str
    name: str


@dataclass
class MediaCard:
    id: str
    title: str
    poster: str = ""
    remarks: str = ""
    score: str = ""
    type_name: str = ""
    intro: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Episode:
    title: str
    play_ref: str


@dataclass
class MediaDetail:
    id: str
    title: str
    poster: str = ""
    type_name: str = ""
    year: str = ""
    intro: str = ""
    score: str = ""
    actor: str = ""
    remarks: str = ""
    episodes: list[Episode] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class Page:
    items: list[MediaCard]
    page: int = 1
    pagecount: int = 1
    total: int = 0
    limit: int = 0

    def to_dict(self) -> dict:
        return {
            "list": [c.to_dict() for c in self.items],
            "page": self.page, "pagecount": self.pagecount,
            "total": self.total, "limit": self.limit,
        }
