#!/usr/bin/env python3
"""hongguo-web 原生 systemd 运行模式（内核 1.4.x 时代）。

不再依赖 Docker，也不再需要 Python venv 与 ffmpeg：内核是零第三方依赖的
Node 服务（签名/CENC 解密/Range 全在进程内完成），插件只把
assets/hongguo-web/core 复制到 state/hongguo-native/app，用 systemd 拉起
`node server/src/main.js`。

对外契约由内核里的 compat.js 提供：/api/home|category|search|detail|play 映射
到内核的 /browse|/search|/episodes|/stream，resolver 驱动不需要改动。
"""
from __future__ import annotations

import json
import glob
import os
import re
import shutil
import socket
import subprocess
import time
from pathlib import Path

import httpx

RUNTIME_VERSION = "1.4.2+fnmedia.1"
UNIT_NAME = "hongguo-web.service"
PORT = int(os.environ.get("HONGGUO_NATIVE_PORT", "8787"))
# 内核 package.json 声明 engines.node >= 18；这里留一点余量要求 20+，
# 避免 fnOS 应用商店里过旧的 Node 跑起来缺 API 却只在运行期报错。
NODE_MIN = (20, 0)
# fnOS 的 Node 应用有两种包内布局（<包>/target/bin/node 与 <包>/bin/node），
# 新版又装在 /volN/@appcenter（用户实测 /vol3/@appcenter/nodejs_v24/bin/node，
# 见 #152/#148）；只扫 /var/apps/*/target/bin/node 会一个都找不到。
_NODE_TAILS = ("target/bin/node", "bin/node")
_NODE_ROOTS = ("/var/apps", "/vol*/@appcenter", "/vol*/@appdata")
_NODE_CACHE: dict[str, str] = {}
_STATE_ROOT = Path(os.environ.get("FNM_STATE_DIR")
                   or Path(__file__).resolve().parent.parent / "state")
RUNTIME_FILE = _STATE_ROOT / "hongguo-runtime.txt"
HOME = Path(os.environ.get("HONGGUO_NATIVE_HOME", str(_STATE_ROOT / "hongguo-native")))
APP = HOME / "app"
DATA = HOME / "data"
CACHE = DATA / "stream-cache"
DOWNLOAD = DATA / "download"
TC_CACHE = DATA / "tc-cache"
UNIT_PATH = Path(os.environ.get("HONGGUO_SYSTEMD_DIR", "/etc/systemd/system")) / UNIT_NAME
ASSET_DIR = Path(__file__).resolve().parent / "assets" / "hongguo-web"
CORE = ASSET_DIR / "core"
ASSET = CORE  # 兼容旧引用：现在资产是目录而不是 tar.gz
LICENSE = ASSET_DIR / "LICENSE"
LOG = HOME / "native.log"

# 内核入口与兼容层（install_runtime 会校验这两个文件，缺一不部署）。
ENTRY = Path("server") / "src" / "main.js"
COMPAT = Path("server") / "src" / "compat.js"
_SKIP_NAMES = {".git", "__pycache__", "node_modules", ".DS_Store", "stream-cache"}


def _run(args: list[str], *, timeout: int = 30, cwd: Path | None = None,
         env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, cwd=str(cwd) if cwd else None, env=env,
                          capture_output=True, text=True, timeout=timeout, check=False)


def _clean_env() -> dict[str, str]:
    """探针用干净环境：插件进程可能带着 LD_LIBRARY_PATH，会让缺库的 node 假通过。

    #152 用户机器上 /var/apps/nodejs_v26/target/bin/node 缺 libatomic.so.1：
    在插件环境里能跑（继承了动态库搜索路径），写进 systemd 单元就挂。
    """
    return {k: v for k, v in os.environ.items()
            if k not in ("LD_LIBRARY_PATH", "LD_PRELOAD", "NODE_OPTIONS")}


def _load_error(text: str) -> bool:
    return "error while loading shared libraries" in (text or "")


def _lib_dirs(node: str) -> list[str]:
    """Node 应用包自带的动态库目录（部分包把 libatomic 之类放在包内）。"""
    pkg = os.path.dirname(os.path.dirname(os.path.realpath(node)))
    out: list[str] = []
    for cand in (os.path.join(pkg, "lib"), os.path.join(pkg, "target", "lib"),
                 os.path.join(os.path.dirname(pkg), "lib")):
        if not os.path.isdir(cand) or cand in out:
            continue
        try:
            names = os.listdir(cand)
        except OSError:
            continue
        if any(n.startswith("lib") and ".so" in n for n in names):
            out.append(cand)
    return out


def _node_candidates() -> list[str]:
    """枚举本机所有 Node 可执行文件（按真实路径去重）。

    PATH 上的 node 常是系统自带旧版，而应用中心装的 22/24/26 在别的目录，
    所以调用方必须按版本挑，不能「which 到就用」。
    """
    found: dict[str, str] = {}
    which = shutil.which("node")
    if which:
        found[os.path.realpath(which)] = which
    for root in _NODE_ROOTS:
        for pkg in sorted(glob.glob(os.path.join(root, "*"))):
            for tail in _NODE_TAILS:
                cand = os.path.join(pkg, tail)
                if os.path.isfile(cand) and os.access(cand, os.X_OK):
                    found.setdefault(os.path.realpath(cand), cand)
    return list(found.values())


def _probe(cand: str) -> tuple[str, str, str]:
    """探测一个 node 是否真的可执行：返回 (版本行, 需要追加的动态库路径, 失败原因)。

    先用干净环境跑一遍；报「error while loading shared libraries」时再带上包内
    lib 目录试一次——成功了就说明这只 node 需要包内动态库，也把路径记下来写进
    systemd 单元（#152 用户机器缺 libatomic.so.1）。
    """
    text = _binary_version(cand, "--version")
    if text and not _load_error(text) and _version_tuple(text) > (0, 0, 0):
        return text, "", ""
    if not _load_error(text):
        return text, "", ""
    dirs = _lib_dirs(cand)
    if not dirs:
        return "", "", text
    env = _clean_env()
    env["LD_LIBRARY_PATH"] = os.pathsep.join(dirs)
    retry = _binary_version(cand, "--version", env=env)
    if retry and not _load_error(retry) and _version_tuple(retry) > (0, 0, 0):
        return retry, env["LD_LIBRARY_PATH"], ""
    return "", "", text


def _node() -> str:
    """返回最合适的 Node：优先 >= NODE_MIN，其次版本最高；能跑的优先。

    只看 PATH 会选中系统 v18（fnOS 自带），把已装好的 22/24/26 判成「版本过低」
    ——这就是 #152 红果原生内核部署不上的原因。还必须真跑一遍 --version：
    v26 那只在部分机器缺 libatomic.so.1，写进单元后起不来。
    """
    explicit = os.environ.get("HONGGUO_NODE")
    if explicit:
        return explicit
    cached = _NODE_CACHE.get("path")
    if cached is not None:
        return cached
    best, best_ver, best_lib, best_text = "", (0, 0, 0), "", ""
    fallback, fallback_ver, fallback_lib, fallback_text = "", (0, 0, 0), "", ""
    errors: dict[str, str] = {}
    for cand in _node_candidates():
        text, lib, err = _probe(cand)
        if err:
            errors[cand] = err
        ver = _version_tuple(text)
        if not text:
            continue
        if ver >= NODE_MIN:
            if ver > best_ver:
                best, best_ver, best_lib, best_text = cand, ver, lib, text
        elif ver > fallback_ver:
            fallback, fallback_ver, fallback_lib, fallback_text = cand, ver, lib, text
    chosen = best or fallback
    _NODE_CACHE["path"] = chosen
    _NODE_CACHE["lib"] = best_lib if best else fallback_lib
    _NODE_CACHE["version"] = (best_text if best else fallback_text) if chosen else ""
    if not chosen and errors:
        # 全部 node 都跑不起来时，把第一条真实原因带出去，用户能直接照做。
        _NODE_CACHE["error"] = sorted(errors.items())[0][1]
    return chosen


def _python() -> str:
    """仅用于状态展示；新内核不再依赖 Python。"""
    return os.environ.get("HONGGUO_PYTHON") or shutil.which("python3") or ""


def _ffmpeg() -> str:
    """仅用于状态展示；新内核不做转码，不需要 ffmpeg。"""
    return os.environ.get("HONGGUO_FFMPEG") or shutil.which("ffmpeg") or ""


def _version_tuple(text: str) -> tuple[int, int, int]:
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", text or "")
    if not m:
        return (0, 0, 0)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))


def _binary_version(binary: str, *args: str, env: dict[str, str] | None = None) -> str:
    if not binary:
        return ""
    try:
        r = _run([binary, *args], timeout=10, env=env if env is not None else _clean_env())
        return (r.stdout or r.stderr or "").splitlines()[0].strip()
    except Exception:
        return ""


def preflight() -> dict:
    node = _node()
    node_version = _NODE_CACHE.get("version") or _binary_version(node, "--version")
    base = {"native": True, "node": bool(node), "node_version": node_version,
            "node_path": node, "node_lib_path": _NODE_CACHE.get("lib") or "",
            "python": bool(_python()), "ffmpeg": bool(_ffmpeg()),
            "home": str(HOME), "asset": CORE.is_dir(),
            "core_version": RUNTIME_VERSION}
    if not CORE.is_dir():
        return {"ok": False, "stage": "asset_missing",
                "message": "插件包缺少红果内核源码（assets/hongguo-web/core），请重新安装完整版。", **base}
    if not (CORE / ENTRY).is_file() or not (CORE / COMPAT).is_file():
        return {"ok": False, "stage": "asset_incomplete",
                "message": "插件内置红果内核不完整（缺少 server/src/main.js 或 compat.js）。"
                           "通常是手动替换或删改了 proxy/assets/hongguo-web/core；"
                           "请不要手动替换插件文件，升级/重装完整版 FPK 后可恢复并再点「一键修复」。", **base}
    if not node:
        detail = _NODE_CACHE.get("error") or ""
        if detail:
            return {"ok": False, "stage": "node_unusable",
                    "message": f"已找到 Node 但无法执行：{detail}。"
                               "多为 Node 运行库缺失（例如 libatomic.so.1）；"
                               "可在 fnOS 应用中心安装 Node 20/22/24/26 后用"
                               "「重新部署」再试，或切回 Docker 模式。", **base}
        return {"ok": False, "stage": "node_missing",
                "message": "未检测到 Node.js。原生模式需要 Node.js 20 或更高版本；"
                           "可在 fnOS 应用中心安装 Node 20/22/24/26 后重试，"
                           "或切回 Docker 模式。", **base}
    if _version_tuple(node_version) < NODE_MIN:
        return {"ok": False, "stage": "node_too_old",
                "message": f"Node.js 版本过低（{node_version or '未知'}，{node}）。"
                           "原生模式需要 20+；请在 fnOS 应用中心安装 Node 20/22/24/26 "
                           "后重试（会同时识别 <包>/bin/node 与 "
                           "<包>/target/bin/node 两种布局）。", **base}
    return {"ok": True, "stage": "ready",
            "message": f"Node.js 与红果内核 {RUNTIME_VERSION} 就绪（无需 Python/ffmpeg）",
            **base}


def _copy_core(target: Path) -> None:
    """把内核源码复制到 target（不跟随 stream-cache 之类的运行期目录）。"""
    def ignore(_dir: str, names: list[str]) -> set[str]:
        return {n for n in names if n in _SKIP_NAMES}

    shutil.copytree(CORE, target, ignore=ignore, symlinks=True)


def install_runtime() -> None:
    if not CORE.is_dir():
        raise RuntimeError("插件包缺少红果内核源码（assets/hongguo-web/core）")
    if not (CORE / ENTRY).is_file() or not (CORE / COMPAT).is_file():
        raise RuntimeError("红果内核不完整（缺少 server/src/main.js 或 compat.js）")
    HOME.mkdir(parents=True, exist_ok=True)
    staging = HOME / ".app-staging"
    if staging.exists():
        shutil.rmtree(staging)
    _copy_core(staging)
    if not (staging / ENTRY).is_file():
        shutil.rmtree(staging, ignore_errors=True)
        raise RuntimeError("红果内核安装不完整（缺少 server/src/main.js）")
    # 内核把本地链路密钥/admin 口令写在 server/config/apikeys.json；
    # 升级时把旧文件带过去，避免每次部署都换一把 key（resolver 走回环免 key，
    # 但管理页手工调用仍会用到它）。
    old_keys = APP / "server" / "config" / "apikeys.json"
    if old_keys.is_file():
        (staging / "server" / "config").mkdir(parents=True, exist_ok=True)
        shutil.copy2(old_keys, staging / "server" / "config" / "apikeys.json")
    old = HOME / ".app-old"
    if old.exists():
        shutil.rmtree(old, ignore_errors=True)
    if APP.exists():
        APP.rename(old)
    staging.rename(APP)
    shutil.rmtree(old, ignore_errors=True)
    for d in (DATA, CACHE, DOWNLOAD):
        d.mkdir(parents=True, exist_ok=True)


def _port_busy() -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.4)
            return sock.connect_ex(("127.0.0.1", PORT)) == 0
    except Exception:
        return False


def ensure_venv(log=None) -> None:  # pragma: no cover - 兼容旧调用点
    """保留空实现：内核 1.4.x 零第三方依赖，不再需要 Python venv。"""
    return None


def _unit_text() -> str:
    node = _node()
    env = [
        "Environment=NODE_ENV=production",
        f"Environment=PORT={PORT}",
        "Environment=BIND_HOST=127.0.0.1",
        f"Environment=HONGGUO_DATA_DIR={DATA}",
        f"Environment=HONGGUO_STREAM_CACHE={CACHE}",
        f"Environment=HONGGUO_DOWNLOAD_DIR={DOWNLOAD}",
        f"Environment=HONGGUO_TC_DIR={TC_CACHE}",
        "Environment=HONGGUO_CACHE_MAX_FILES=30",
        # 红果内核整集下载+解密+首片转码的等待上限；低配 NAS 冷启动需 30s+。
        "Environment=HONGGUO_TC_WAIT_MS=45000",
        "Environment=HG_OPEN_BROWSER=0",
    ]
    lib = _NODE_CACHE.get("lib") or ""
    if lib:
        # 这只 node 依赖包内动态库（如 libatomic.so.1），单元里补上搜索路径。
        env.append(f"Environment=LD_LIBRARY_PATH={lib}")
    return (
        "[Unit]\nDescription=fnmedia Hongguo Web core (native, no Docker)\n"
        "After=network-online.target\nWants=network-online.target\n\n"
        "[Service]\nType=simple\n"
        f"WorkingDirectory={APP}\n"
        + "\n".join(env) + "\n"
        f"ExecStartPre=/bin/mkdir -p {DATA} {CACHE} {DOWNLOAD} {TC_CACHE}\n"
        f"ExecStart={node} {APP / ENTRY}\n"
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
    """旧 Docker 数据（hongguo.db/device.json/sdk-cache）对内核 1.4.x 无意义。

    内核把设备身份保存在进程内存、缓存落在 HONGGUO_STREAM_CACHE，没有可迁移的
    登录态；这里保留空实现，兼容旧调用点与旧测试。
    """
    return {"ok": True, "skipped": "core_1_4_0_no_legacy_state"}


def deploy(log=None) -> dict:
    pre = preflight()
    if not pre["ok"]:
        raise RuntimeError(pre["message"])
    if not status().get("running") and _port_busy():
        raise RuntimeError("端口 8787 已被占用（通常是 Docker 版红果）。请先停止旧容器后再部署原生模式。")
    HOME.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8") as fp:
        fp.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] deploy native core {RUNTIME_VERSION}\n")
    install_runtime()
    write_unit()
    for args in (("enable", UNIT_NAME), ("restart", UNIT_NAME)):
        r = _systemctl(*args)
        if r.returncode != 0:
            raise RuntimeError("启动原生红果服务失败：" + (r.stderr or "")[-200:])
    _wait_health(60)
    return status()


def repair() -> dict:
    pre = preflight()
    if not pre["ok"]:
        raise RuntimeError(pre["message"])
    # APP 目录存在时不代表版本一致：升级插件内置内核后（或用户手动替换过 app
    # 丢了 compat.js），「一键修复」必须真正按内置 CORE 重装，而不是只重启旧进程。
    if (not APP.is_dir() or not (APP / ENTRY).is_file()
            or not (APP / COMPAT).is_file()
            or installed_version() != RUNTIME_VERSION
            or not _core_matches()):
        return deploy()
    write_unit()
    r = _systemctl("restart", UNIT_NAME)
    if r.returncode != 0:
        raise RuntimeError("重启原生红果服务失败：" + (r.stderr or "")[-200:])
    _wait_health(45)
    return status()


def _core_matches() -> bool:
    """内置 CORE 与已安装 APP 的受管文件是否逐字节一致。

    仅用于判断「一键修复」/插件升级是否需要重装内核：运行期附加文件
    （apikeys.json、stream-cache 等）不在 CORE 里，不参与比较。
    """
    try:
        for dirpath, dirnames, filenames in os.walk(CORE):
            dirnames[:] = [d for d in dirnames if d not in _SKIP_NAMES]
            for name in filenames:
                if name in _SKIP_NAMES:
                    continue
                src = Path(dirpath) / name
                dst = APP / src.relative_to(CORE)
                if not dst.is_file() or src.read_bytes() != dst.read_bytes():
                    return False
    except OSError:
        return False
    return True


def auto_update_if_installed() -> dict:
    """插件安装/升级时把内置内核同步到已安装的原生服务并重启。

    只处理 systemd 单元已经存在的机器：没装过红果的用户不自动引入服务。
    保留 apikeys.json 与 data 目录，复用 repair() 的版本/内容差异判断；
    Docker 模式或已停用/禁用的单元不自动启动，避免与 Docker 版抢端口。
    """
    if not UNIT_PATH.is_file():
        return {"ok": True, "skipped": "native_not_installed",
                "message": "未安装原生红果服务，跳过内核同步"}
    mode = (os.environ.get("HONGGUO_RUNTIME", "") or "").strip().lower()
    if not mode:
        try:
            mode = RUNTIME_FILE.read_text(encoding="utf-8").strip().lower()
        except OSError:
            mode = ""
    if mode == "docker":
        return {"ok": True, "skipped": "docker_mode",
                "message": "当前使用 Docker 版红果，跳过原生内核同步"}
    active = (_systemctl("is-active", UNIT_NAME, timeout=8).stdout or "").strip()
    enabled = (_systemctl("is-enabled", UNIT_NAME, timeout=8).stdout or "").strip()
    if active != "active" and enabled not in ("enabled", "static", "indirect", "generated"):
        return {"ok": True, "skipped": "native_inactive",
                "message": "原生红果服务未启用，跳过内核同步"}
    rep = repair()
    return {"ok": True, "skipped": "", "updated": True,
            "message": f"红果原生内核已同步并重启（v{RUNTIME_VERSION}）",
            "status": rep}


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


# ---------------------------------------------------------------------------
# 上游跟进（hongguo-web 一旦改签名/接口，内核就得跟着升）
#
# 只做「查最新发行版 + 和本地比较」这一件事：不自动下载、不自动替换。真正升级
# 仍然走管理页「一键修复 / 一键部署」（install_runtime 会把 core/ 重新同步）。
# 结果缓存 10 分钟，避免管理页反复点击把 GitHub 未鉴权的 60 次/小时打满。
KERNEL_REPO = "sunnysky123/hongguo-web"
KERNEL_RELEASES_URL = "https://github.com/%s/releases" % KERNEL_REPO
KERNEL_ATOM_URL = "https://github.com/%s/releases.atom" % KERNEL_REPO
KERNEL_API = "https://api.github.com/repos/%s/releases/latest" % KERNEL_REPO
# 国内直连 api.github.com 时常超时；实测 gh-proxy 能代理 API 路径。
KERNEL_MIRRORS = ("https://gh-proxy.com/", "https://ghfast.top/")
KERNEL_CHECK_TTL = 600.0
_kernel_cache = {"ts": 0.0, "data": None}


def _version_tuple(text: str) -> tuple:
    """'v1.4.1' -> (1, 4, 1)；无法解析时返回空 tuple（按未知处理）。"""
    parts = re.findall(r"\d+", str(text or ""))[:3]
    try:
        return tuple(int(p) for p in parts)
    except ValueError:
        return ()


def _fetch_latest_release(timeout: float = 6.0) -> tuple:
    """返回 (payload, endpoint, error)。payload 为 GitHub release JSON。"""
    last = ""
    for prefix in ("",) + KERNEL_MIRRORS:
        url = prefix + KERNEL_API
        try:
            resp = httpx.get(url, timeout=timeout, follow_redirects=True,
                             headers={"User-Agent": "fnmedia-ext/kernel-check",
                                      "Accept": "application/vnd.github+json"})
            if resp.status_code != 200:
                last = "HTTP %s" % resp.status_code
                continue
            data = resp.json()
            if isinstance(data, dict) and data.get("tag_name"):
                return data, (prefix or "direct"), ""
            last = "响应缺少 tag_name"
        except Exception as exc:  # 网络/JSON/证书
            last = "%s: %s" % (type(exc).__name__, exc)
    return None, "", last or "无法访问 GitHub"


def installed_version() -> str:
    """实际安装在 state/hongguo-native/app 的内核版本；读不到时回退内置版本。"""
    try:
        data = json.loads((APP / "package.json").read_text(encoding="utf-8"))
        version = str(data.get("version") or "").strip()
        if version:
            return version
    except Exception:  # noqa: BLE001 - 文件缺失/损坏都按未安装处理
        pass
    return RUNTIME_VERSION


def kernel_status(force: bool = False) -> dict:
    """查询上游最新内核版本并与本地比对（纯读取，不落地、不安装）。"""
    now = time.time()
    data = _kernel_cache.get("data")
    if data and not force and now - float(_kernel_cache.get("ts") or 0.0) < KERNEL_CHECK_TTL:
        return dict(data, cached=True)

    payload, endpoint, error = _fetch_latest_release()
    local_version = installed_version()
    out = {
        "local": local_version,
        "bundled": RUNTIME_VERSION,
        "latest": "",
        "published_at": "",
        "html_url": KERNEL_RELEASES_URL,
        "notes": "",
        "endpoint": endpoint,
        "cached": False,
        "checked_at": int(now),
        "repo": KERNEL_REPO,
    }
    if payload is None:
        out.update({"ok": False, "status": "unknown", "update_available": False,
                    "message": "查询上游失败（%s）；可直接打开发行页确认。" % error})
        # 失败不写缓存：下次点击立即重试
        return out

    tag = str(payload.get("tag_name") or "").strip()
    latest = tag[1:] if tag[:1] in ("v", "V") else tag
    body = str(payload.get("body") or "").strip()
    out.update({
        "ok": True,
        "latest": latest,
        "published_at": str(payload.get("published_at") or "")[:19].replace("T", " "),
        "html_url": str(payload.get("html_url") or KERNEL_RELEASES_URL),
        "notes": body[:600],
        "atom": KERNEL_ATOM_URL,
    })
    local_t, latest_t = _version_tuple(local_version), _version_tuple(latest)
    bundled_t = _version_tuple(RUNTIME_VERSION)
    if not latest_t:
        out.update({"status": "unknown", "update_available": False,
                    "message": "上游返回的版本号无法解析（%s）。" % tag})
    elif latest_t > local_t:
        if bundled_t >= latest_t and bundled_t > local_t:
            message = ("插件内置内核 v%s 已包含上游 v%s（本地 v%s）；"
                       "请点「一键修复」安装，不要手动替换插件文件。"
                       % (RUNTIME_VERSION, latest, local_version))
        else:
            message = ("上游有新版 v%s（本地 v%s，插件内置 v%s）；"
                       "当前插件尚未集成该版本，请等待插件发布新版后再点「一键修复」；"
                       "手动替换会被一键修复覆盖，且上游包缺少兼容补丁，不要手动替换插件文件。"
                       % (latest, local_version, RUNTIME_VERSION))
        out.update({"status": "new", "update_available": True,
                    "message": message})
    elif latest_t < local_t:
        out.update({"status": "ahead", "update_available": False,
                    "message": "本地 v%s 比上游 v%s 还新（可能是自编译版本）。"
                               % (local_version, latest)})
    else:
        suffix = ("" if bundled_t <= local_t else
                  "插件内置 v%s，可用「一键修复」对齐。" % RUNTIME_VERSION)
        out.update({"status": "same", "update_available": False,
                    "message": "已是最新（v%s）。%s" % (local_version, suffix)})
    _kernel_cache.update({"ts": now, "data": out})
    return out
