"""无头 Chromium 渲染（可选能力）。

心魔/TVBox 配置里有一批站点是 JS 渲染或反爬跳转页：直接抓只能拿到空壳 HTML，
规则再准也切不出条目。这里用本机的 Node + Chromium（CDP 驱动，脚本见
assets/jsrender/render.mjs）把「执行完 JS 的 DOM」取回来，交给规则解析器。

设计约束：
- 纯可选：本机找不到 node 或 chromium 时 available() 为 False，调用方按普通抓取处理；
- 只在必要时用：needs_render() 判断是不是空壳/跳转页，正常页面永不启动浏览器；
- 有并发与超时上限：渲染在终端用户请求路径上不能拖慢搜索，失败一律返回空串；
- 进程卫生：chromium 独立进程组启动、超时按进程组回收、profile 落工作区并定期清扫。
"""
import glob
import os
import shutil
import signal
import subprocess
import threading
import time
import uuid
from pathlib import Path

_LOCK = threading.RLock()
_CACHE: dict[str, tuple[float, str]] = {}
_CACHE_TTL = float(os.environ.get("FNM_JS_CACHE_TTL", "300") or 300)
_TIMEOUT = float(os.environ.get("FNM_JS_TIMEOUT", "25") or 25)
_WAIT_MS = int(os.environ.get("FNM_JS_WAIT_MS", "2500") or 2500)
_CONCURRENCY = max(1, int(os.environ.get("FNM_JS_CONCURRENCY", "2") or 2))
_SEM = threading.Semaphore(_CONCURRENCY)
_SCRIPT = Path(__file__).resolve().parent / "assets" / "jsrender" / "render.mjs"

# —— profile 目录与孤儿进程回收 ——
# 渲染时 chromium 必须独立进程组启动并在超时/异常时按进程组回收，profile 目录
# 一律落在工作区（禁止占系统盘 /tmp）。历史上 subprocess.run 超时只杀掉 node 本身，
# chromium 的 zygote/gpu/renderer 子进程会被 rc 成孤儿并长期驻留（实测单个残留
# 2h24m、整机出现过百个 headless 进程），把 NAS 内存打到 swap，表现为海报/搜索/
# 播放整体变慢。所以这里做三件事：进程组回收、profile 目录清扫、孤儿进程回收。
_PROFILE_ROOT = Path(
    os.environ.get("FNM_JS_PROFILE_DIR")
    or (Path(__file__).resolve().parent.parent / ".work" / "tmp" / "jsrender"))
_PROFILE_TTL = float(os.environ.get("FNM_JS_PROFILE_TTL", "1800") or 1800)
_ORPHAN_TTL = float(os.environ.get("FNM_JS_ORPHAN_TTL", "300") or 300)
_REAP_EVERY = float(os.environ.get("FNM_JS_REAP_EVERY", "120") or 120)
_REAP_AT = [0.0]
_ACTIVE: set[int] = set()


def profile_root() -> Path:
    """渲染 profile 的根目录（默认 <repo>/.work/tmp/jsrender）。"""
    return _PROFILE_ROOT


def _proc_age(pid: int) -> float | None:
    """读 /proc/<pid>/stat 的 starttime 估算进程存活秒数。"""
    try:
        raw = Path("/proc/%d/stat" % int(pid)).read_text("utf-8", "replace")
        fields = raw.rsplit(")", 1)[1].split()
        start_ticks = float(fields[19])
        hz = float(os.sysconf("SC_CLK_TCK") or 100)
        up = float(Path("/proc/uptime").read_text().split()[0])
        return max(0.0, up - start_ticks / hz)
    except Exception:  # noqa: BLE001
        return None


def _kill_group(proc) -> None:
    """按进程组 SIGKILL：连 chromium 拉起的子进程一起收掉，绝不残留。"""
    try:
        os.killpg(os.getpgid(proc.pid), 9)
    except Exception:  # noqa: BLE001
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass
    try:
        proc.wait(timeout=5)
    except Exception:  # noqa: BLE001
        pass


def _terminate_group(proc, grace: float = 1.0) -> None:
    """先 SIGTERM 让 node 自行收掉 chromium 树，超时再按进程组强杀。

    直接 SIGKILL node 会让 render.mjs 的 finally/cleanup 永远没有机会执行，
    detached 启动的 chromium 因此逃逸成孤儿（实测每个约 100MB 常驻数小时）。
    """
    if proc is None:
        return
    try:
        if proc.poll() is not None:
            return
    except Exception:  # noqa: BLE001
        pass
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except Exception:  # noqa: BLE001
        try:
            proc.terminate()
        except Exception:  # noqa: BLE001
            pass
    try:
        proc.wait(timeout=max(0.05, float(grace)))
        return
    except Exception:  # noqa: BLE001
        pass
    _kill_group(proc)


def _kill_profile_tree(root) -> int:
    """强杀命令行带指定唯一 profile 根目录的所有进程（含其进程组）。

    只用于本次渲染独占的 ``run-<随机>`` 目录：绝不碰其它在途渲染。
    """
    marker = b"--user-data-dir=" + str(root).encode("utf-8", "replace")
    killed = 0
    try:
        pids = [int(p) for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        return 0
    groups: set[int] = set()
    own = os.getpid()
    for pid in pids:
        if pid == own:
            continue
        try:
            cmd = Path("/proc/%d/cmdline" % pid).read_bytes()
        except OSError:
            continue
        if marker not in cmd:
            continue
        killed += 1
        try:
            groups.add(os.getpgid(pid))
        except OSError:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
    try:
        own_group = os.getpgid(0)
    except OSError:
        own_group = -1
    for gid in groups:
        if gid <= 0 or gid == own_group:
            continue
        try:
            os.killpg(gid, signal.SIGKILL)
        except OSError:
            pass
    return killed


def sweep_profiles(max_age: float | None = None) -> int:
    """删掉超龄/无主的 profile 目录（异常退出会留下 run-xxxx）。"""
    root = profile_root()
    if not root.is_dir():
        return 0
    limit = float(_PROFILE_TTL if max_age is None else max_age)
    now = time.time()
    removed = 0
    try:
        entries = list(root.iterdir())
    except OSError:
        return 0
    for ent in entries:
        try:
            if not ent.is_dir():
                continue
            if now - ent.stat().st_mtime < limit:
                continue
            shutil.rmtree(ent, ignore_errors=True)
            removed += 1
        except OSError:
            continue
    return removed


def reap_orphans(older_than: float | None = None, *, force: bool = False) -> dict:
    """回收本模块遗留的 chromium 进程（按 profile 路径前缀识别）。

    只杀「命令行里带本模块 profile 根目录」且存活超过 older_than 秒的进程，
    在途渲染（< 25s）与本进程都不会被误杀。
    """
    now = time.time()
    if not force and now - _REAP_AT[0] < _REAP_EVERY:
        return {"killed": 0, "skipped": True}
    _REAP_AT[0] = now
    root = str(profile_root()).encode("utf-8", "replace")
    marker = b"--user-data-dir=" + root
    # 兼容旧版本落在系统盘 /tmp 的 profile（历史泄漏源），同样一并回收。
    legacy = b"--user-data-dir=/tmp/fnm-jsrender-"
    limit = float(_ORPHAN_TTL if older_than is None else older_than)
    killed = 0
    try:
        pids = [int(p) for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        return {"killed": 0, "skipped": False}
    for pid in pids:
        if pid in _ACTIVE or pid == os.getpid():
            continue
        try:
            cmd = Path("/proc/%d/cmdline" % pid).read_bytes()
        except OSError:
            continue
        if marker not in cmd and legacy not in cmd:
            continue
        age = _proc_age(pid)
        if age is None or age < limit:
            continue
        try:
            os.kill(pid, 9)
            killed += 1
        except OSError:
            continue
    return {"killed": killed, "skipped": False}

_NODE_CANDIDATES = (
    "/var/apps/nodejs_v24/target/bin/node",
    "/var/apps/nodejs_v22/target/bin/node",
    "/var/apps/nodejs/target/bin/node",
    "/usr/local/bin/node",
    "/usr/bin/node",
)
_NODE_GLOBS = ("/var/apps/nodejs*/target/bin/node", "/vol*/@appcenter/nodejs*/bin/node")
_CHROME_CANDIDATES = (
    "/usr/local/bin/chromium",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
)
_CHROME_GLOBS = (
    "/root/.cache/ms-playwright/chromium-*/chrome-linux64/chrome",
    "/root/.cache/ms-playwright/chromium-*/chrome-linux/chrome",
    "/root/.cache/ms-playwright/chromium_headless_shell-*/chrome-linux64/headless_shell",
    "/vol*/@appcenter/*/chrome",
)

_JS_MARKERS = (
    "redirecting", "window.location", "please enable javascript", "enable javascript",
    "请开启 javascript", "请开启javascript", "系统提示", "正在跳转", "正在加载",
    "loading...", "<noscript>",
)


def _first_existing(paths, patterns) -> str:
    for p in paths:
        if p and Path(p).is_file():
            return p
    for pat in patterns:
        for hit in sorted(glob.glob(pat), reverse=True):
            if Path(hit).is_file():
                return hit
    return ""


def node_binary() -> str:
    env = os.environ.get("FNM_JS_NODE", "").strip()
    if env and Path(env).is_file():
        return env
    which = shutil.which("node") or shutil.which("nodejs") or ""
    return which or _first_existing(_NODE_CANDIDATES, _NODE_GLOBS)


def chrome_binary() -> str:
    env = os.environ.get("FNM_JS_CHROME", "").strip()
    if env and Path(env).is_file():
        return env
    return _first_existing(_CHROME_CANDIDATES, _CHROME_GLOBS)


def available() -> bool:
    return bool(node_binary() and chrome_binary() and _SCRIPT.is_file())


def status() -> dict:
    node, chrome = node_binary(), chrome_binary()
    return {"available": bool(node and chrome and _SCRIPT.is_file()),
            "node": node, "chrome": chrome,
            "concurrency": _CONCURRENCY, "wait_ms": _WAIT_MS,
            "profile_root": str(profile_root())}


def needs_render(page: str) -> bool:
    """空壳 HTML / 反爬跳转页才值得开浏览器。"""
    if not page:
        return True
    low = page.lower()
    if any(m in low for m in _JS_MARKERS):
        return True
    return len(page) < 1500


def render(url: str, *, wait_ms: int | None = None, timeout: float | None = None) -> str:
    """返回执行完 JS 的 DOM；任何失败都返回空串（调用方继续用原始 HTML）。"""
    url = str(url or "").strip()
    if not url.startswith(("http://", "https://")):
        return ""
    now = time.time()
    with _LOCK:
        hit = _CACHE.get(url)
        if hit and now - hit[0] < _CACHE_TTL:
            return hit[1]
    node, chrome = node_binary(), chrome_binary()
    if not node or not chrome or not _SCRIPT.is_file():
        return ""
    if not _SEM.acquire(timeout=0.5):
        return ""
    proc = None
    run_root = None
    try:
        # 惰性回收：上一次异常退出留下的 chromium 与 profile 不能一直攒着。
        try:
            reap_orphans()
            sweep_profiles()
        except Exception:  # noqa: BLE001
            pass
        # Chromium 会读 HTTP(S)_PROXY/ALL_PROXY 环境变量；NAS 上常见的代理变量
        # 一旦是非 HTTP 代理或带非法端口，chrome 直接 ERR_INVALID_AUTH_CREDENTIALS，
        # 渲染结果永远是空串。这里默认把代理变量从子进程环境里摘掉、让 chrome 直连，
        # 用户确实要为渲染走代理时用 FNM_JS_PROXY 显式指定。
        env = {k: v for k, v in os.environ.items()
               if k.upper() not in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")}
        env["FNM_JS_CHROME"] = chrome
        # 每次渲染独占一个 profile 根：超时后可按该唯一路径精确清掉逃逸的
        # chromium 进程树，不影响其它并发渲染。
        run_root = profile_root() / ("run-" + uuid.uuid4().hex[:8])
        env["FNM_JS_PROFILE_ROOT"] = str(run_root)
        # start_new_session=True：node + chromium 进独立进程组，超时按组回收，
        # 不会再出现「只杀 node、chromium 子进程变孤儿」的内存泄漏。
        proc = subprocess.Popen(
            [node, str(_SCRIPT), url, str(wait_ms or _WAIT_MS)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env=env, cwd=str(_SCRIPT.parent), start_new_session=True)
        _ACTIVE.add(proc.pid)
        try:
            out, _err = proc.communicate(timeout=timeout or _TIMEOUT)
        except subprocess.TimeoutExpired:
            _terminate_group(proc)
            out = ""
        html = ""
        try:
            import json
            data = json.loads(out or "{}")
            final = str(data.get("url") or "")
            if data.get("ok") and final and not final.startswith("chrome-error"):
                html = str(data.get("html") or "")
        except Exception:  # noqa: BLE001
            html = ""
    except Exception:  # noqa: BLE001
        html = ""
    finally:
        if proc is not None:
            _ACTIVE.discard(proc.pid)
            try:
                if proc.poll() is None:
                    _terminate_group(proc)
            except Exception:  # noqa: BLE001
                pass
        if run_root is not None:
            try:
                _kill_profile_tree(run_root)
            except Exception:  # noqa: BLE001
                pass
            try:
                shutil.rmtree(run_root, ignore_errors=True)
            except Exception:  # noqa: BLE001
                pass
        _SEM.release()
    with _LOCK:
        _CACHE[url] = (now, html)
        if len(_CACHE) > 256:
            for k in list(_CACHE)[:64]:
                _CACHE.pop(k, None)
    return html
