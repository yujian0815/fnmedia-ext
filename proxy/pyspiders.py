#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Python 站源运行时（Python spider，与 drpy JS 源同构）。

设计要点：

* 用户脚本放 ``state/pyspider/scripts/<key>.py``（跨版本升级保留），只约定几个函数
  （home / category / detail / search / play），不需要处理异步、不用自己发请求；
  需要联网时用传进来的 ``ctx``（见 assets/pyspider/worker.py 文档）。
* 脚本在独立子进程里执行：内置函数白名单、import 白名单、内存/CPU/文件
  上限、调用超时即杀进程重启。脚本死循环不会拖垮主服务。
* 对外接口与 ``drpy`` 完全同构（home/category/detail/search/play），catalog、
  providers、app 里的 drpy 链路可以直接复用，只需 ``_drpy_site()`` 多返回
  一个 ``pyscript`` 字段。
* 想给脚本装第三方依赖时，把 ``FNM_PYSPIDER_PYTHON`` 指向一个独立 venv 的
  python，别污染主服务环境。
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import re
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import child_env

try:  # 跨进程串行化注册表写入
    import fcntl
except ImportError:  # pragma: no cover - 非 POSIX
    fcntl = None  # type: ignore[assignment]

_log = logging.getLogger("fnmedia")

_HERE = os.path.dirname(os.path.abspath(__file__))
_PY_DIR = os.path.join(_HERE, "assets", "pyspider")
_WORKER = os.path.join(_PY_DIR, "worker.py")
# 用户脚本与注册表放 state（跨版本升级保留）：应用中心升级会重建 repo，
# 旧版本写在 assets/pyspider/ 里的源会被清空。
def _data_root() -> str:
    try:
        import state_paths
        return state_paths.data_dir("pyspider")
    except Exception:  # pragma: no cover - 极端环境退回包内目录
        return _PY_DIR


_DATA_DIR = _data_root()
_SCRIPTS = os.path.join(_DATA_DIR, "scripts")
_REGISTRY = os.path.join(_DATA_DIR, "registry.json")

# 旧版（repo 内）位置，仅用于首次搬迁
_LEGACY_SCRIPTS = os.path.join(_PY_DIR, "scripts")
_LEGACY_REGISTRY = os.path.join(_PY_DIR, "registry.json")

MAX_SCRIPT_BYTES = 512 * 1024
DEFAULT_TIMEOUT = 20.0


def _python() -> str:
    cand = os.environ.get("FNM_PYSPIDER_PYTHON") or sys.executable or "python3"
    return cand


def available() -> bool:
    """运行时是否可用：worker 存在且解释器能起来。py 源不依赖 Node。"""
    if not os.path.isfile(_WORKER):
        return False
    try:
        r = subprocess.run([_python(), "-c", "print(1)"],
                           capture_output=True, timeout=10)
        return r.returncode == 0
    except Exception:
        return False


# ---------------- 脚本仓库 ----------------

def _ensure_dir() -> None:
    Path(_SCRIPTS).mkdir(parents=True, exist_ok=True)


def _write_path(key: str) -> str:
    """用户脚本的写入路径（state 内，跨升级保留）。"""
    return os.path.join(_SCRIPTS, key + ".py")


def _migrate_legacy() -> int:
    """把旧版写在 repo/assets/pyspider 里的源搬进 state，仅首次执行。

    state 里已有 registry.json 时视为权威数据，不再合并旧目录，避免用户
    删掉的源在升级后复活。升级脚本里另有一次兜底搬迁（升级前 repo 尚未重建）。
    """
    try:
        if os.path.abspath(_DATA_DIR) == os.path.abspath(_PY_DIR):
            return 0
        if os.path.isfile(_REGISTRY):
            return 0
        os.makedirs(_SCRIPTS, exist_ok=True)
        n = 0
        if os.path.isdir(_LEGACY_SCRIPTS):
            for name in os.listdir(_LEGACY_SCRIPTS):
                if not name.endswith(".py"):
                    continue
                src = os.path.join(_LEGACY_SCRIPTS, name)
                dst = os.path.join(_SCRIPTS, name)
                if os.path.isfile(src) and not os.path.exists(dst):
                    try:
                        shutil.copy2(src, dst)
                        n += 1
                    except OSError:
                        pass
        reg = {}
        try:
            reg = json.loads(Path(_LEGACY_REGISTRY).read_text(encoding="utf-8"))
            reg = reg if isinstance(reg, dict) else {}
        except Exception:
            reg = {}
        found = {}
        for name in sorted(os.listdir(_SCRIPTS)):
            if not name.endswith(".py"):
                continue
            key = name[:-3]
            rec = dict(reg.get(key) or {})
            rec.setdefault("key", key)
            rec.setdefault("name", "Python 源 " + key[-4:])
            rec.setdefault("source", "local")
            found[key] = rec
        if found:
            _write_registry(found)
        elif reg:
            _write_registry({k: dict(v or {}) for k, v in reg.items()})
        return n
    except Exception as exc:  # noqa: BLE001
        _log.warning("pyspider: 迁移历史 PY 源失败：%s", exc)
        return 0


_REG_LOCK = threading.Lock()


@contextlib.contextmanager
def _reg_lock():
    """注册表读改写串行锁（线程锁 + 文件锁），防止并发导入互相覆盖。"""
    _ensure_dir()
    with _REG_LOCK:
        fh = None
        try:
            fh = open(os.path.join(_DATA_DIR, ".registry.lock"), "a+")
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            except Exception:
                pass
            yield
        finally:
            if fh is not None:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except Exception:
                    pass
                fh.close()


def _read_registry() -> dict:
    """读取注册表；主文件损坏时回退 .bak，避免被当成空表后整体覆盖。"""
    for path in (Path(_REGISTRY), Path(_REGISTRY + ".bak")):
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(data, dict):
            if path.name.endswith(".bak"):
                _log.warning("pyspider 注册表损坏，已从 %s 恢复", path.name)
            return data
    return {}


def _write_registry(reg: dict) -> None:
    """原子写入注册表，并保留上一份完整副本为 .bak。"""
    _ensure_dir()
    target = Path(_REGISTRY)
    tmp = Path(_REGISTRY + ".tmp")
    tmp.write_text(json.dumps(reg, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(target)
    try:
        # 备份本次成功写入的完整内容，损坏时回退到这里不会少条目
        shutil.copy2(str(target), str(target) + ".bak")
    except Exception:
        pass


def script_path(key: str) -> str:
    """key -> 脚本绝对路径（不校验存在性；调用方通常紧接着会执行它）。"""
    key = str(key or "").strip()
    if not key or not key.replace("-", "").replace("_", "").isalnum():
        return ""
    path = os.path.join(_SCRIPTS, key + ".py")
    if os.path.isfile(path):
        return path
    legacy = os.path.join(_LEGACY_SCRIPTS, key + ".py")
    if os.path.isfile(legacy):
        return legacy
    return path


def list_scripts() -> list[dict]:
    reg = _read_registry()
    out = []
    for key, rec in reg.items():
        rec = dict(rec or {})
        rec["key"] = key
        rec["ready"] = os.path.isfile(script_path(key))
        out.append(rec)
    out.sort(key=lambda r: str(r.get("name") or ""))
    return out


def validate_text(text: str) -> str:
    """静态校验脚本：能编译、体积合理、至少实现 home 或 category。"""
    if not isinstance(text, str) or not text.strip():
        raise ValueError("脚本内容为空")
    if len(text.encode("utf-8")) > MAX_SCRIPT_BYTES:
        raise ValueError("脚本不能超过 %d KB" % (MAX_SCRIPT_BYTES // 1024))
    try:
        compile(text, "<pysite>", "exec")
    except SyntaxError as exc:
        raise ValueError("脚本语法错误：第 %s 行 %s" % (exc.lineno, exc.msg))
    has_fn = ("def home(" in text or "def category(" in text
              or "def search(" in text or "def detail(" in text)
    # TVBox 架构：class Spider(Spider) + homeContent/categoryContent/...
    has_tvbox = bool(re.search(r"class\s+\w*Spider\w*\s*[\(:]", text)
                     or "homeContent" in text or "categoryContent" in text
                     or "searchContent" in text or "detailContent" in text)
    if not (has_fn or has_tvbox):
        raise ValueError("脚本需实现 home(ctx)/category(...) 或 TVBox 的 "
                         "class Spider（homeContent/categoryContent/...）")
    return text


def import_text(text: str, name: str = "", source: str = "") -> dict:
    with _reg_lock():
        return _import_text(text, name, source)


def _import_text(text: str, name: str = "", source: str = "") -> dict:
    text = validate_text(text)
    _ensure_dir()
    key = "p" + hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]
    spath = _write_path(key)
    Path(spath).write_text(text, encoding="utf-8")
    reg = _read_registry()
    old = reg.get(key) or {}
    rec = {
        "key": key,
        "name": (name or "").strip() or old.get("name") or ("Python 源 " + key[-4:]),
        "source": (source or "").strip() or old.get("source") or "local",
        "created": old.get("created") or time.strftime("%Y-%m-%d %H:%M:%S"),
        "updated": time.strftime("%Y-%m-%d %H:%M:%S"),
        "bytes": len(text.encode("utf-8")),
    }
    reg[key] = rec
    _write_registry(reg)
    return rec


def import_file(path: str, name: str = "", source: str = "") -> dict:
    with open(path, "r", encoding="utf-8", errors="strict") as fh:
        return import_text(fh.read(), name=name, source=source)


def delete_script(key: str) -> bool:
    with _reg_lock():
        return _delete_script(key)


def _delete_script(key: str) -> bool:
    key = str(key or "").strip()
    reg = _read_registry()
    if key not in reg:
        return False
    reg.pop(key, None)
    _write_registry(reg)
    try:
        os.remove(_write_path(key))
    except FileNotFoundError:
        pass
    except Exception as exc:  # noqa: BLE001
        _log.warning("pyspider: 删除脚本失败 %s", exc)
    return True


def rename_script(key: str, name: str) -> bool:
    with _reg_lock():
        return _rename_script(key, name)


def _rename_script(key: str, name: str) -> bool:
    reg = _read_registry()
    if key not in reg:
        return False
    reg[key]["name"] = str(name or "").strip() or reg[key].get("name")
    reg[key]["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
    _write_registry(reg)
    return True


# ---------------- 子进程运行时 ----------------

def _limits():  # pragma: no cover - 在子进程 fork 前执行
    try:
        import resource
        mem = 768 * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (mem, mem))
        resource.setrlimit(resource.RLIMIT_CPU, (300, 300))
        # 站源脚本不该写大文件：超过 4MB 直接 SIGXFSZ
        resource.setrlimit(resource.RLIMIT_FSIZE, (4 * 1024 * 1024,) * 2)
    except Exception:
        pass


class _Worker:
    """单 worker：JSONL 串行，超时则杀掉重建。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._proc = None
        self._q: queue.Queue | None = None
        self._seq = 0
        self._last = 0.0

    def _start(self):
        if self._proc and self._proc.poll() is None:
            return
        env = child_env.minimal_env(extra={
            "PYTHONIOENCODING": "utf-8",
            "PYTHONDONTWRITEBYTECODE": "1",
        })
        self._proc = subprocess.Popen(
            [_python(), "-u", _WORKER],
            cwd=_PY_DIR, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, bufsize=1,
            env=env, preexec_fn=_limits if os.name == "posix" else None)
        self._q = queue.Queue()
        proc = self._proc
        threading.Thread(target=self._pump, args=(proc,),
                         name="pyspider-reader", daemon=True).start()
        self._last = time.time()

    def _pump(self, proc):
        try:
            for line in proc.stdout:
                self._q.put(line)
        except Exception:
            pass
        finally:
            try:
                self._q.put(None)
            except Exception:
                pass

    def call(self, payload: dict, timeout: float = DEFAULT_TIMEOUT):
        with self._lock:
            self._start()
            self._seq += 1
            payload = {"id": str(self._seq), **payload}
            try:
                self._proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
                self._proc.stdin.flush()
            except Exception:
                self.stop()
                raise RuntimeError("pyspider worker 无法写入")
            try:
                line = self._q.get(timeout=float(timeout))
            except queue.Empty:
                self.stop()
                raise TimeoutError("脚本执行超时（%.0fs）" % timeout)
            if line is None:
                self.stop()
                raise RuntimeError("pyspider worker 已退出")
            try:
                resp = json.loads(line)
            except Exception:
                self.stop()
                raise RuntimeError("pyspider 响应无法解析")
            if "error" in resp:
                raise RuntimeError(str(resp["error"])[:400])
            self._last = time.time()
            return resp.get("result")

    def stop(self):
        proc, self._proc = self._proc, None
        if not proc:
            return
        try:
            proc.stdin.close()
        except Exception:
            pass
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=3)
            except Exception:
                pass

    def alive(self) -> bool:
        return bool(self._proc) and self._proc.poll() is None

    def idle_for(self) -> float:
        return time.time() - self._last


class _Pool:
    def __init__(self, size: int = 2, idle_ttl: float = 600.0):
        self._all = [_Worker() for _ in range(max(1, int(size)))]
        self._idle: queue.LifoQueue = queue.LifoQueue()
        for w in self._all:
            self._idle.put(w)
        self._ttl = float(idle_ttl)
        threading.Thread(target=self._reap, name="pyspider-reaper",
                         daemon=True).start()

    def _reap(self):
        while True:
            time.sleep(60)
            for w in list(self._all):
                if w.alive() and w.idle_for() > self._ttl:
                    try:
                        w.stop()
                    except Exception:
                        pass

    def call(self, payload: dict, timeout: float = DEFAULT_TIMEOUT):
        w = self._idle.get()
        try:
            return w.call(payload, timeout)
        finally:
            self._idle.put(w)

    def stop(self):
        for w in self._all:
            try:
                w.stop()
            except Exception:
                pass


_pool = _Pool(int(os.environ.get("FNM_PYSPIDER_POOL") or 2),
              float(os.environ.get("FNM_PYSPIDER_IDLE_TTL") or 600))


def _call(script: str, method: str, args: list | None = None,
          timeout: float = DEFAULT_TIMEOUT, ext: str = ""):
    if not script or not os.path.isfile(script):
        raise RuntimeError("Python 源脚本缺失")
    return _pool.call({"script": script, "method": method,
                       "args": list(args or []), "ext": str(ext or "")}, timeout)


# ---------------- 高层接口（与 drpy 同构） ----------------

def home(script: str, timeout: float = DEFAULT_TIMEOUT) -> dict:
    res = _call(script, "home", [], timeout)
    return res if isinstance(res, dict) else {}


def home_vod(script: str, timeout: float = DEFAULT_TIMEOUT) -> dict:
    res = _call(script, "home_vod", [], timeout)
    return res if isinstance(res, dict) else {}


def category(script: str, tid, pg=1, extend: dict | None = None,
             timeout: float = DEFAULT_TIMEOUT) -> dict:
    page = int(pg) if str(pg).isdigit() else 1
    res = _call(script, "category", [tid, page, False, extend or {}], timeout)
    return res if isinstance(res, dict) else {}


def detail(script: str, vid, timeout: float = DEFAULT_TIMEOUT) -> dict:
    res = _call(script, "detail", [[str(vid)]], timeout)
    if isinstance(res, dict):
        lst = res.get("list") or []
        if lst and isinstance(lst[0], dict):
            return lst[0]
        return res
    return {}


def search(script: str, keyword: str, quick: bool = False, pg=1,
           timeout: float = DEFAULT_TIMEOUT) -> list:
    page = int(pg) if str(pg).isdigit() else 1
    res = _call(script, "search", [keyword, bool(quick), page], timeout)
    if isinstance(res, dict):
        return res.get("list") or []
    return res if isinstance(res, list) else []


def play(script: str, flag: str, vid, timeout: float = DEFAULT_TIMEOUT) -> dict:
    res = _call(script, "play", [flag or "", str(vid)], timeout)
    if isinstance(res, dict):
        return res
    return {"url": str(res or "")}


def probe(script: str, keyword: str = "", timeout: float = DEFAULT_TIMEOUT) -> dict:
    """探活：优先跑 home，拿到分类数；再试一次搜索。返回给管理页用。"""
    keyword = str(keyword or "").strip()
    out = {"ok": False, "classes": 0, "search": 0, "error": "",
           "keyword": keyword, "search_ok": None}
    try:
        h = home(script, timeout)
        cls = h.get("class") or []
        out["classes"] = len(cls) if isinstance(cls, list) else 0
        out["ok"] = bool(out["classes"])
        out["sample"] = [str((c or {}).get("type_name") or "")
                         for c in (cls or [])[:8] if isinstance(c, dict)]
    except Exception as exc:  # noqa: BLE001
        out["error"] = str(exc)[:200]
        return out
    if keyword:
        try:
            out["search"] = len(search(script, keyword, False, 1, timeout))
            out["search_ok"] = True
        except Exception as exc:  # noqa: BLE001
            out["search_ok"] = False
            out["search_error"] = str(exc)[:200]
            out["error"] = out["search_error"]
    return out


def shutdown():
    try:
        _pool.stop()
    except Exception:
        pass


# 用户 PY 源改为持久化目录（state/pyspider）后，首次启动把旧版 repo 内遗留的
# 脚本与注册表搬进来，保证升级后源列表不丢。
_migrate_legacy()
