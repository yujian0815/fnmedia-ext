"""Identify the official trim.media socket listener.

Historically fnOS shipped trim.media as the native ``trim-media`` binary. Newer
fnOS builds (e.g. 1.2.1202) run the same service under Python, so the socket
peer's exe is ``/usr/bin/python3.11``. Keep the old native check, and accept a
Python process only when it carries the official app-center environment
(``TRIM_APPNAME=trim.media``) or its command line points at the trim.media
script/module (while explicitly rejecting our own fnmedia-ext uvicorn/tap
processes). Issue #195: rejecting the Python official service made the FPK
installation fail with exit code 2 before takeover.
"""
from __future__ import annotations

import os
from pathlib import Path

NATIVE_EXE = "trim-media"
OFFICIAL_APP = "trim.media"
_OWN_MARKERS = ("fnmedia-ext", "fnmedia_ext", "app:app", "uvicorn",
                "supervise.py", "tap.py", "/supervise.py", "/tap.py")
_MEDIA_MARKERS = ("trim.media", "trim_media", "trim-media")


def _read_bytes(path: str, limit: int) -> bytes:
    try:
        with open(path, "rb") as stream:
            return stream.read(limit)
    except OSError:
        return b""


def _cmdline(pid: int) -> list[str]:
    raw = _read_bytes(f"/proc/{int(pid)}/cmdline", 16 * 1024)
    return [part.decode("utf-8", "replace")
            for part in raw.split(b"\0") if part]


def _environ(pid: int) -> list[bytes]:
    raw = _read_bytes(f"/proc/{int(pid)}/environ", 128 * 1024)
    return [part for part in raw.split(b"\0") if part]


def _cgroup(pid: int) -> str:
    return _read_bytes(f"/proc/{int(pid)}/cgroup", 4096).decode(
        "utf-8", "replace")


def official_media(pid, exe) -> bool:
    """True when pid/exe is the official trim.media listener (native or Python)."""
    if not pid or not exe:
        return False
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    env = _environ(pid)
    if any(item == f"TRIM_APPNAME={OFFICIAL_APP}".encode()
           for item in env):
        return True
    name = Path(str(exe)).name
    if name == NATIVE_EXE:
        return True
    if not name.lower().startswith("python"):
        return False
    cmd = " ".join(_cmdline(pid)).lower()
    if not cmd or any(marker in cmd for marker in _OWN_MARKERS):
        return False
    if any(marker in cmd for marker in _MEDIA_MARKERS):
        return True
    # App-center launched services may use a wrapper path that does not repeat
    # trim.media in argv; their systemd cgroup still identifies the app.
    cg = _cgroup(pid).lower()
    return any(marker in cg for marker in
               ("trim_app_center", "trim.media", "trim-media", "trim_media"))


def describe(pid, exe) -> str:
    """Bounded diagnostic string without environment values or secrets."""
    cmd = _cmdline(pid) if pid else []
    return f"pid={pid} exe={exe} cmd={' '.join(cmd)[:240]}"
