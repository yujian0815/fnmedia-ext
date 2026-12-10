"""无头 Chromium 渲染（可选能力）。

心魔/TVBox 配置里有一批站点是 JS 渲染或反爬跳转页：直接抓只能拿到空壳 HTML，
规则再准也切不出条目。这里用本机的 Node + Chromium（CDP 驱动，脚本见
assets/jsrender/render.mjs）把「执行完 JS 的 DOM」取回来，交给规则解析器。

设计约束：
- 纯可选：本机找不到 node 或 chromium 时 available() 为 False，调用方按普通抓取处理；
- 只在必要时用：needs_render() 判断是不是空壳/跳转页，正常页面永不启动浏览器；
- 有并发与超时上限：渲染在终端用户请求路径上不能拖慢搜索，失败一律返回空串。
"""
import glob
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

_LOCK = threading.RLock()
_CACHE: dict[str, tuple[float, str]] = {}
_CACHE_TTL = float(os.environ.get("FNM_JS_CACHE_TTL", "300") or 300)
_TIMEOUT = float(os.environ.get("FNM_JS_TIMEOUT", "25") or 25)
_WAIT_MS = int(os.environ.get("FNM_JS_WAIT_MS", "2500") or 2500)
_CONCURRENCY = max(1, int(os.environ.get("FNM_JS_CONCURRENCY", "2") or 2))
_SEM = threading.Semaphore(_CONCURRENCY)
_SCRIPT = Path(__file__).resolve().parent / "assets" / "jsrender" / "render.mjs"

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
            "concurrency": _CONCURRENCY, "wait_ms": _WAIT_MS}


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
    try:
        env = dict(os.environ)
        env["FNM_JS_CHROME"] = chrome
        proc = subprocess.run(
            [node, str(_SCRIPT), url, str(wait_ms or _WAIT_MS)],
            capture_output=True, text=True, timeout=timeout or _TIMEOUT, env=env,
            cwd=str(_SCRIPT.parent),
        )
        html = ""
        try:
            import json
            data = json.loads(proc.stdout or "{}")
            final = str(data.get("url") or "")
            if data.get("ok") and final and not final.startswith("chrome-error"):
                html = str(data.get("html") or "")
        except Exception:
            html = ""
    except Exception:
        html = ""
    finally:
        _SEM.release()
    with _LOCK:
        _CACHE[url] = (now, html)
        if len(_CACHE) > 256:
            for k in list(_CACHE)[:64]:
                _CACHE.pop(k, None)
    return html
