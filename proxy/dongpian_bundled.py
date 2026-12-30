#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""随 fnmedia-ext 分发的懂片帝解析引擎。

只启动懂片帝最小引擎包（dongpian 驱动 + CMS/HLS/账号接口），
与外部 hongguo-engine 完全解耦；监听本机回环随机/固定端口。
"""
from __future__ import annotations

import os
import sys
import threading
from pathlib import Path

_BASE = ""
_SERVER = None
_THREAD = None
_LOCK = threading.Lock()
PREFERRED_PORT = 18832


def _bundle_dir() -> Path:
    return Path(__file__).resolve().parent / "assets" / "dongpian-engine"


def _default_state_dir() -> Path:
    return Path(os.environ.get("FNM_STATE_DIR")
                or os.environ.get("FNM_DATA_DIR")
                or (Path(__file__).resolve().parent.parent / "state"))


def ensure_started(state_dir=None) -> str:
    """启动内置懂片帝引擎并返回 base URL；重复调用幂等。"""
    global _BASE, _SERVER, _THREAD
    with _LOCK:
        if _BASE and _SERVER is not None:
            return _BASE
        root = _bundle_dir()
        sites = root / "sites"
        if not (root / "hgengine" / "server.py").is_file() or not sites.is_dir():
            raise RuntimeError("内置懂片帝引擎文件缺失")
        state = Path(state_dir) if state_dir else _default_state_dir()
        session_dir = state / "dongpian-engine"
        session_dir.mkdir(parents=True, exist_ok=True)
        os.environ["HGE_SITES"] = str(sites)
        os.environ["HGE_SESSION_DIR"] = str(session_dir)
        os.environ.setdefault("HGE_STATE_DIR", str(session_dir))
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        import hgengine.server as engine_server
        server = None
        last_exc = None
        for port in (PREFERRED_PORT, 0):
            try:
                server = engine_server.build_server("127.0.0.1", int(port))
                break
            except OSError as exc:  # 端口被占用时换系统分配的回环端口
                last_exc = exc
        if server is None:
            raise RuntimeError("内置懂片帝引擎启动失败：%s" % last_exc)
        thread = threading.Thread(target=server.serve_forever,
                                  name="dongpian-bundled-engine", daemon=True)
        thread.start()
        _SERVER = server
        _THREAD = thread
        _BASE = "http://127.0.0.1:%d" % int(server.server_address[1])
        return _BASE


def base_url() -> str:
    return _BASE


def api_base() -> str:
    return _BASE


def cms_api() -> str:
    return (_BASE.rstrip("/") + "/s/dongpian/provide/vod/at/json") if _BASE else ""


def stop() -> None:
    global _BASE, _SERVER, _THREAD
    with _LOCK:
        server = _SERVER
        _BASE = ""
        _SERVER = None
        thread = _THREAD
        _THREAD = None
    if server is not None:
        try:
            server.shutdown()
        except Exception:  # noqa: BLE001
            pass
        try:
            server.server_close()
        except Exception:  # noqa: BLE001
            pass
    if thread is not None:
        try:
            thread.join(timeout=2.0)
        except Exception:  # noqa: BLE001
            pass
