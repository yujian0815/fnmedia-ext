#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""站点配置加载：sites/*.json 一份配置 = 一个站点，进程内缓存。"""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path

from .drivers import build_site, get_driver
from .errors import DriverError


def sites_dir() -> Path:
    env = os.environ.get("HGE_SITES", "").strip()
    if env:
        return Path(env)
    return Path(__file__).resolve().parent.parent / "sites"


class SiteRegistry:
    def __init__(self):
        self._lock = threading.Lock()
        self._confs: dict | None = None
        self._sites: dict = {}
        self._stamp = None

    @staticmethod
    def _dir_stamp():
        """站点目录快照（文件名 + mtime），用于免重启感知新增/修改/删除。"""
        directory = sites_dir()
        try:
            files = tuple(sorted((p.name, p.stat().st_mtime_ns)
                                 for p in directory.glob("*.json")
                                 if not p.name.startswith(".")))
            return (str(directory), directory.stat().st_mtime_ns, files)
        except OSError:
            return (str(directory), 0, ())

    def configs(self) -> dict:
        stamp = self._dir_stamp()
        if self._confs is not None and stamp == self._stamp:
            return self._confs
        confs = {}
        directory = sites_dir()
        if directory.is_dir():
            for fp in sorted(directory.glob("*.json")):
                if fp.name.startswith("."):
                    continue
                try:
                    conf = json.loads(fp.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if not isinstance(conf, dict):
                    continue
                sid = str(conf.get("id") or fp.stem)
                conf["_file"] = fp.name
                confs[sid] = conf
        self._confs = confs
        self._stamp = stamp
        self._sites.clear()
        return confs

    def list_sites(self, include_disabled: bool = False) -> list[dict]:
        out = []
        for sid, conf in self.configs().items():
            item = {"id": sid, "name": conf.get("name", sid),
                    "driver": conf.get("driver"),
                    "enabled": bool(conf.get("enabled", True)),
                    "verified": bool(conf.get("verified", False))}
            if conf.get("api"):
                item["api"] = conf["api"]
            if conf.get("bases"):
                item["bases"] = conf["bases"]
            out.append(item)
        if include_disabled:
            return out
        return [s for s in out if s["enabled"]]

    def get(self, site_id: str):
        with self._lock:
            # 先让 configs() 比对目录快照：站点 JSON 改过时它会清空实例缓存，
            confs = self.configs()
            cached = self._sites.get(site_id)
            if cached:
                return cached
            conf = confs.get(site_id)
            if not conf:
                raise DriverError("未知站点: %s" % site_id)
            if not conf.get("enabled", True):
                raise DriverError("站点已禁用: %s" % site_id)
            inst = build_site(site_id, conf)
            self._sites[site_id] = inst
            return inst

    def reload(self):
        with self._lock:
            self._confs = None
            self._sites.clear()
