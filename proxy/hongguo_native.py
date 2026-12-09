#!/usr/bin/env python3
"""hongguo-web 原生 systemd 运行模式。

不再依赖 Docker：运行时从插件资产解包到 state/hongguo-native/app，Node 直接
执行 server/index.mjs；Python SDK 依赖装在独立 venv，ffmpeg 使用宿主机。
数据、日志与 Docker 模式的命名卷隔离，切换回来不会互相污染。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import tarfile
import time
from pathlib import Path

import httpx

RUNTIME_VERSION = "0.14.33"
UNIT_NAME = "hongguo-web.service"
PORT = int(os.environ.get("HONGGUO_NATIVE_PORT", "8787"))
NODE_MIN = (22, 13)
_STATE_ROOT = Path(os.environ.get("FNM_STATE_DIR")
                   or Path(__file__).resolve().parent.parent / "state")
HOME = Path(os.environ.get("HONGGUO_NATIVE_HOME", str(_STATE_ROOT / "hongguo-native")))
APP = HOME / "app"
DATA = HOME / "data"
VENV = HOME / "venv"
UNIT_PATH = Path(os.environ.get("HONGGUO_SYSTEMD_DIR", "/etc/systemd/system")) / UNIT_NAME
ASSET = Path(__file__).resolve().parent / "assets" / "hongguo-web" / "runtime.tar.gz"
LICENSE = Path(__file__).resolve().parent / "assets" / "hongguo-web" / "LICENSE"
LOG = HOME / "native.log"
PY_DEPS = ("unicorn", "Crypto", "requests")
PIP_INDEX = os.environ.get("HONGGUO_PIP_INDEX", "https://pypi.tuna.tsinghua.edu.cn/simple")


def _run(args: list[str], *, timeout: int = 30, cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, cwd=str(cwd) if cwd else None,
                          capture_output=True, text=True, timeout=timeout, check=False)


def _node() -> str:
    explicit = os.environ.get("HONGGUO_NODE")
    if explicit:
        return explicit
    found = shutil.which("node")
    if found:
        return found
    # 服务由 systemd 拉起时 PATH 通常不含 fnOS 的 Node 安装目录，按版本倒序兜底。
    for candidate in sorted(Path("/var/apps").glob("nodejs_*/target/bin/node"), reverse=True):
        if os.access(candidate, os.X_OK):
            return str(candidate)
    return ""


def _python() -> str:
    return os.environ.get("HONGGUO_PYTHON") or shutil.which("python3") or ""


def _ffmpeg() -> str:
    return os.environ.get("HONGGUO_FFMPEG") or shutil.which("ffmpeg") or ""


def _version_tuple(text: str) -> tuple[int, int, int]:
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", text or "")
    if not m:
        return (0, 0, 0)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))


def _binary_version(binary: str, *args: str) -> str:
    if not binary:
        return ""
    try:
        r = _run([binary, *args], timeout=10)
        return (r.stdout or r.stderr or "").splitlines()[0].strip()
    except Exception:
        return ""


def _venv_python() -> Path:
    return VENV / "bin" / "python"


def _have_py_deps() -> bool:
    py = _venv_python()
    if not py.is_file():
        return False
    try:
        return _run([str(py), "-c", "import " + ",".join(PY_DEPS)], timeout=15).returncode == 0
    except Exception:
        return False


def preflight() -> dict:
    node = _node()
    python = _python()
    node_version = _binary_version(node, "--version")
    python_version = _binary_version(python, "--version")
    ffmpeg = _ffmpeg()
    ffmpeg_version = _binary_version(ffmpeg, "-version")
    base = {"native": True, "node": bool(node), "node_version": node_version,
            "python": bool(python), "python_version": python_version,
            "ffmpeg": bool(ffmpeg), "ffmpeg_version": ffmpeg_version,
            "home": str(HOME), "asset": ASSET.is_file()}
    if not ASSET.is_file():
        return {"ok": False, "stage": "asset_missing",
                "message": "插件包缺少红果原生运行时资产，请重新安装完整版。", **base}
    if not node:
        return {"ok": False, "stage": "node_missing",
                "message": "未检测到 Node.js。原生模式需要 Node.js 22.13 或更高版本；请安装后重试，或切回 Docker 模式。", **base}
    if _version_tuple(node_version) < NODE_MIN:
        return {"ok": False, "stage": "node_too_old",
                "message": f"Node.js 版本过低（{node_version or '未知'}），原生模式需要 22.13+。", **base}
    if not python:
        return {"ok": False, "stage": "python_missing",
                "message": "未检测到 python3。原生模式需要 Python 3.10+ 来运行红果 SDK。", **base}
    if _version_tuple(python_version) < (3, 10, 0):
        return {"ok": False, "stage": "python_too_old",
                "message": f"Python 版本过低（{python_version or '未知'}），需要 3.10+。", **base}
    if not ffmpeg:
        base["warning"] = "未检测到 ffmpeg：官方 VVC/HEVC 档位将无法转码，不影响 360P–720P H.264 播放。"
    return {"ok": True, "stage": "ready",
            "message": "Node.js、Python 与运行时资产就绪" + ("" if ffmpeg else "（ffmpeg 缺失，转码不可用）"),
            **base}


def _safe_extract(archive: Path, target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    root = target.resolve()
    with tarfile.open(archive, "r:gz") as tf:
        members = tf.getmembers()
        for member in members:
            name = Path(member.name)
            if name.is_absolute() or ".." in name.parts:
                raise RuntimeError("运行时资产包含非法路径")
            if member.issym() or member.islnk():
                link = Path(member.linkname)
                if link.is_absolute():
                    raise RuntimeError("运行时资产包含绝对符号链接")
                resolved = (target / name.parent / link).resolve()
                if root not in resolved.parents and resolved != root:
                    raise RuntimeError("运行时资产符号链接越界")
        if hasattr(tarfile, "data_filter"):
            tf.extractall(target, filter="data")
        else:
            tf.extractall(target)


def install_runtime() -> None:
    if not ASSET.is_file():
        raise RuntimeError("插件包缺少红果原生运行时资产")
    HOME.mkdir(parents=True, exist_ok=True)
    staging = HOME / ".app-staging"
    if staging.exists():
        shutil.rmtree(staging)
    _safe_extract(ASSET, staging)
    if not (staging / "server" / "index.mjs").is_file():
        shutil.rmtree(staging, ignore_errors=True)
        raise RuntimeError("红果原生运行时资产不完整（缺少 server/index.mjs）")
    old = HOME / ".app-old"
    if old.exists():
        shutil.rmtree(old, ignore_errors=True)
    if APP.exists():
        APP.rename(old)
    staging.rename(APP)
    shutil.rmtree(old, ignore_errors=True)
    DATA.mkdir(parents=True, exist_ok=True)
    (DATA / "sdk-cache").mkdir(parents=True, exist_ok=True)


def _port_busy() -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.4)
            return sock.connect_ex(("127.0.0.1", PORT)) == 0
    except Exception:
        return False


def ensure_venv(log=None) -> None:
    py = _venv_python()
    if not py.is_file():
        base = _python()
        if not base:
            raise RuntimeError("未检测到 python3，无法创建红果 SDK 运行环境")
        r = _run([base, "-m", "venv", str(VENV)], timeout=180)
        if r.returncode != 0:
            raise RuntimeError("创建 Python venv 失败：" + (r.stderr or r.stdout or "")[-200:])
    if _have_py_deps():
        return
    base_args = [str(py), "-m", "pip", "install", "--disable-pip-version-check",
                 "--no-input", "--timeout", "30", "--retries", "2"]
    attempts = []
    if PIP_INDEX:
        attempts.append(base_args + ["-i", PIP_INDEX, "unicorn", "pycryptodome", "requests"])
    attempts.append(base_args + ["unicorn", "pycryptodome", "requests"])
    last = None
    for args in attempts:
        r = _run(args, timeout=300)
        if log is not None:
            log.write((r.stdout or "") + (r.stderr or ""))
            log.flush()
        last = r
        if r.returncode == 0 and _have_py_deps():
            return
    detail = ((last.stderr or last.stdout or "")[-300:] if last is not None else "")
    raise RuntimeError("安装红果 Python SDK 依赖失败（unicorn/pycryptodome/requests）：" + detail)


def _unit_text() -> str:
    node = _node()
    ffmpeg = _ffmpeg()
    env = [
        "Environment=NODE_ENV=production",
        f"Environment=PORT={PORT}",
        "Environment=HOST=127.0.0.1",
        f"Environment=DATA_DIR={DATA}",
        f"Environment=SOURCES_DIR={APP / 'sources' / 'builtin'}",
        f"Environment=HONGGUO_PYTHON={_venv_python()}",
        "Environment=PLAYBACK_MONITOR=1",
        "Environment=SOURCE_AUTO_UPDATE=0",
    ]
    if ffmpeg:
        env.append(f"Environment=FFMPEG_PATH={ffmpeg}")
    return (
        "[Unit]\nDescription=fnmedia Hongguo Web (native, no Docker)\n"
        "After=network-online.target\nWants=network-online.target\n\n"
        "[Service]\nType=simple\n"
        f"WorkingDirectory={APP}\n"
        + "\n".join(env) + "\n"
        f"ExecStart={node} {APP / 'server' / 'index.mjs'}\n"
        "Restart=always\nRestartSec=3\n"
        "MemoryMax=768M\nNoNewPrivileges=true\nPrivateTmp=true\n\n"
        "[Install]\nWantedBy=multi-user.target\n"
    )


def _systemctl(*args: str, timeout: int = 45) -> subprocess.CompletedProcess:
    return _run(["systemctl", *args], timeout=timeout)


def write_unit() -> None:
    UNIT_PATH.parent.mkdir(parents=True, exist_ok=True)
    UNIT_PATH.write_text(_unit_text(), encoding="utf-8")
    r = _systemctl("daemon-reload")
    if r.returncode != 0:
        raise RuntimeError("systemctl daemon-reload 失败：" + (r.stderr or "")[-200:])


def health(timeout: float = 3.0) -> tuple[bool, str, dict]:
    try:
        params = {}
        token = os.environ.get("HONGGUO_TOKEN", "")
        if token:
            params["at"] = token
        r = httpx.get(f"http://127.0.0.1:{PORT}/health", params=params,
                      timeout=timeout, trust_env=False)
        data = r.json()
        if r.status_code == 200 and data.get("ok"):
            return True, f"HTTP 200 · v{data.get('version') or '未知'}", data
        return False, f"HTTP {r.status_code}", {}
    except Exception as exc:
        return False, f"{type(exc).__name__}: {str(exc)[:100]}", {}


def _wait_health(timeout: float = 60.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        ok, _msg, _data = health()
        if ok:
            return
        time.sleep(1)
    tail = ""
    try:
        r = _run(["journalctl", "-u", UNIT_NAME, "-n", "20", "--no-pager"], timeout=10)
        tail = (r.stdout or "")[-500:]
    except Exception:
        pass
    raise RuntimeError("原生红果服务健康检查超时" + (f"：{tail}" if tail else ""))


def _docker_data_dir() -> Path | None:
    r = _run(["docker", "volume", "inspect", "hongguo-web_hongguo-data",
              "-f", "{{.Mountpoint}}"], timeout=10)
    if r.returncode != 0:
        return None
    raw = (r.stdout or "").strip()
    return Path(raw) if raw and Path(raw).is_dir() else None


def migrate_docker_data() -> dict:
    """首次切原生时，把 Docker 卷里的配置/设备/数据库/SDK 缓存搬过来，避免丢登录态。"""
    marker = DATA / "sources-state.json"
    if marker.exists():
        return {"ok": True, "skipped": "already_initialized"}
    src = _docker_data_dir()
    if src is None:
        return {"ok": True, "skipped": "no_docker_volume"}
    DATA.mkdir(parents=True, exist_ok=True)
    copied: list[str] = []
    for path in src.glob("hongguo.db*"):
        dest = DATA / path.name
        if not dest.exists():
            shutil.copy2(path, dest)
            copied.append(path.name)
    for name in ("config.json", "sources-state.json", "device.json"):
        path = src / name
        if path.is_file() and not (DATA / name).exists():
            shutil.copy2(path, DATA / name)
            copied.append(name)
    sdk = src / "sdk-cache"
    if sdk.is_dir():
        shutil.copytree(sdk, DATA / "sdk-cache", dirs_exist_ok=True)
        copied.append("sdk-cache/")
    return {"ok": True, "from": str(src), "copied": copied}


def deploy(log=None) -> dict:
    pre = preflight()
    if not pre["ok"]:
        raise RuntimeError(pre["message"])
    if not status().get("running") and _port_busy():
        raise RuntimeError("端口 8787 已被占用（通常是 Docker 版红果）。请先停止旧容器后再部署原生模式。")
    HOME.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8") as fp:
        fp.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] deploy native {RUNTIME_VERSION}\n")
    install_runtime()
    ensure_venv(log)
    write_unit()
    for args in (("enable", UNIT_NAME), ("restart", UNIT_NAME)):
        r = _systemctl(*args)
        if r.returncode != 0:
            raise RuntimeError("启动原生红果服务失败：" + (r.stderr or "")[-200:])
    _wait_health(60)
    return status()


def repair() -> dict:
    if not APP.is_dir() or not (APP / "server" / "index.mjs").is_file():
        return deploy()
    ensure_venv()
    write_unit()
    ok, _msg, _data = health()
    if not ok:
        r = _systemctl("restart", UNIT_NAME)
        if r.returncode != 0:
            raise RuntimeError("重启原生红果服务失败：" + (r.stderr or "")[-200:])
    else:
        _systemctl("restart", UNIT_NAME)
    _wait_health(45)
    return status()


def status() -> dict:
    exists = UNIT_PATH.is_file()
    active = "unknown"
    if exists:
        r = _systemctl("is-active", UNIT_NAME, timeout=8)
        active = (r.stdout or "").strip() or "inactive"
    running = active == "active"
    healthy, message, data = health() if running else (False, "原生服务未运行", {})
    return {
        "native": True,
        "exists": exists,
        "running": running,
        "healthy": healthy,
        "status": (f"原生 {active}" + (f" · v{data.get('version')}" if data.get("version") else ""))
                  if exists else "未部署",
        "unit": str(UNIT_PATH),
        "version": str(data.get("version") or RUNTIME_VERSION),
        "health_message": message,
        "home": str(HOME),
    }


def stop() -> None:
    _systemctl("stop", UNIT_NAME)
