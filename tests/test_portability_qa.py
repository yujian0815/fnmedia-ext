#!/usr/bin/env python3
"""可移植性 / 破坏性操作 QA（只读门禁，不触碰生产部署）。

覆盖三层：
  L1 静态守卫 A1–A4：安装位硬编码、socket 路径、服务字面量/os.system、默认地址可覆盖与降级
  干净环境仿真 B5–B7：临时目录整树拷贝 import + 最小请求、零配置无重试风暴、状态根随安装位置自动创建
  破坏性操作 U1–U8：takeover/disable 归属校验、幂等/并发、延迟动作复检、升级失败回滚、titles-cache 重启

纪律：
  * 只读生产树；所有可写操作都在 tempfile 沙盒内的整树拷贝中进行。
  * 绝不调用真实 systemctl / systemd-run / docker：PATH 只暴露沙盒内假二进制；假 systemd-run 只记录
    argv，仅在 FAKE_RUN_UNIT_BODY=1 时用 /bin/sh 执行「产品自己拼出的延迟命令」，其中的 systemctl
    仍是假二进制。延迟体里含 sleep 2，因此相关用例真实等待 2 秒边界（product 用 shell sleep，无法注入时钟）。
  * 不可注入的产品缺陷标 RED 并给出 file:line，不用 monkeypatch 制造通过。
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PROXY = REPO / "proxy"
PYBIN = sys.executable
DRIVER_TIMEOUT = 90.0


def setUpModule():
    if os.environ.get("FNM_RUN_PORTABILITY_QA") != "1":
        raise unittest.SkipTest(
            "portability QA 是尚在实现的 RED 规格，默认跳过；设置 FNM_RUN_PORTABILITY_QA=1 运行")

# --------------------------------------------------------------------------- 静态索引


def _docstring_ids(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = getattr(node, "body", [])
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
                    and isinstance(body[0].value.value, str):
                ids.add(id(body[0].value))
    return ids


class _Index:
    """AST 索引：字符串常量（含 f-string 片段）、os.system、shell=True、函数行号段。

    不使用 ast.get_source_segment：它每次调用都会把整个文件重新 splitlines，
    app.py 的巨型 HTML 模板会让它退化成分钟级。这里改用已切好的行缓存 + 行号切片。
    """

    def __init__(self, proxy: Path):
        self.proxy = proxy
        self.records: list[dict] = []
        self.os_system: list[tuple[str, int, str, str]] = []
        self.shell_true: list[tuple[str, int, str]] = []
        self.funcs: dict[tuple[str, str], tuple[int, int]] = {}
        self._src: dict[str, list[str]] = {}
        self.parse_errors: list[str] = []
        self._scan()

    def _files(self):
        for path in sorted(self.proxy.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            yield path

    @staticmethod
    def _slice(lines: list[str], node: ast.AST, limit: int | None = None) -> str:
        start = max(getattr(node, "lineno", 1) - 1, 0)
        end = min(getattr(node, "end_lineno", None) or start + 1, len(lines))
        text = "\n".join(lines[start:end])
        return text if limit is None else text[:limit]

    def _scan(self) -> None:
        for path in self._files():
            rel = path.relative_to(self.proxy.parent).as_posix()
            try:
                src = path.read_text(encoding="utf-8")
                tree = ast.parse(src, filename=str(path))
            except (SyntaxError, UnicodeDecodeError) as exc:
                self.parse_errors.append(f"{rel}: {type(exc).__name__}: {exc}")
                continue
            lines = src.splitlines()
            self._src[rel] = lines
            docstrings = _docstring_ids(tree)
            parents: dict[ast.AST, ast.AST] = {}
            for node in ast.walk(tree):
                for child in ast.iter_child_nodes(node):
                    parents[child] = node

            def func_of(node: ast.AST) -> str:
                cur = parents.get(node)
                while cur is not None:
                    if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        return cur.name
                    cur = parents.get(cur)
                return "<module>"

            stmt_cache: dict[int, str] = {}

            def stmt_text(node: ast.AST) -> str:
                cur: ast.AST | None = node
                while cur is not None and not isinstance(cur, ast.stmt):
                    cur = parents.get(cur)
                if cur is None:
                    return ""
                key = id(cur)
                if key not in stmt_cache:
                    stmt_cache[key] = self._slice(lines, cur, 4000)
                return stmt_cache[key]

            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    self.funcs[(rel, node.name)] = (node.lineno, node.end_lineno or node.lineno)
                elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                    if id(node) in docstrings:
                        continue
                    self.records.append({"file": rel, "line": node.lineno, "value": node.value,
                                         "func": func_of(node), "stmt": stmt_text(node)})
                elif isinstance(node, ast.Call):
                    fn = node.func
                    if isinstance(fn, ast.Attribute) and fn.attr in ("system", "popen") \
                            and isinstance(fn.value, ast.Name) and fn.value.id == "os":
                        self.os_system.append((rel, node.lineno, func_of(node),
                                               self._slice(lines, node, 200)))
                    if isinstance(fn, ast.Attribute) and fn.attr in (
                            "run", "Popen", "call", "check_call", "check_output"):
                        for kw in node.keywords:
                            if kw.arg == "shell" and isinstance(kw.value, ast.Constant) \
                                    and kw.value.value is True:
                                self.shell_true.append((rel, node.lineno, func_of(node)))

    def matching(self, pattern: str) -> list[dict]:
        rx = re.compile(pattern)
        return [r for r in self.records if rx.search(r["value"])]

    def func_source(self, file: str, name: str) -> tuple[int, str]:
        rng = self.funcs.get((file, name))
        if not rng:
            return 0, ""
        lines = self._src.get(file)
        if lines is None:
            path = self.proxy.parent / file
            lines = (path.read_text(encoding="utf-8").splitlines() if path.is_file() else [])
            self._src[file] = lines
        start, end = rng
        return start, "\n".join(lines[start - 1:end])


_INDEX = _Index(PROXY)


def _line_of(segment: str, func_lineno: int, needle: str) -> int:
    idx = segment.find(needle)
    if idx < 0 or not func_lineno:
        return func_lineno
    return func_lineno + segment[:idx].count("\n")


# --------------------------------------------------------------------------- 白名单

# A1：安装位硬编码。只允许「只读探测官方安装位」与「env 可覆盖的开发机默认值」。
_A1_ALLOW = {
    ("proxy/fnusers.py", "/usr/local/apps/@appdata/trim.media/database"):
        "官方账号库候选目录，仅 os.path.isfile(trimmedia.db) 探测，只读兼容",
    ("proxy/fnusers.py", "/vol2/@appdata/trim.media/database"):
        "官方账号库候选目录（多卷兜底），只读探测",
    ("proxy/fnusers.py", "/vol1/@appdata/trim.media/database"):
        "官方账号库候选目录（多卷兜底），只读探测",
    ("proxy/hongguo_deploy.py", "/vol1/1000/Ai工作区/media-resolver"):
        "media-resolver 开发机默认安装位，可由 MEDIA_RESOLVER_HOME 覆盖",
}

# A2：socket 字面量。env 型必须能在同一语句看到 env 读取；其余必须显式列入白名单。
_A2_ALLOW = {
    ("proxy/app.py", "/var/run/trim_media_upstream.sock"):
        {"kind": "env", "env": "FNMEDIA_UPSTREAM_SOCK", "why": "上游 socket 可 env 覆盖"},
    ("proxy/app.py", "/var/run/trim_media.sock"):
        {"kind": "env", "env": "FNM_SELF_SOCK", "why": "自调用 socket 可 env 覆盖"},
    ("proxy/tap.py", "/var/run/trim_media.sock"):
        {"kind": "whitelist", "why": "离线抓包调试工具，非安装/运行必需"},
    ("proxy/tap.py", "/var/run/trim_media_upstream.sock"):
        {"kind": "whitelist", "why": "离线抓包调试工具，非安装/运行必需"},
    ("proxy/tap.py", "/run/fnmedia-tap"):
        {"kind": "whitelist", "why": "离线抓包调试工具私有暂存目录"},
    ("proxy/webui_gateway.py", "/var/run/trim_media.sock"):
        {"kind": "argv", "why": "管理页网关联调脚本，upstream 由 argv[1] 覆盖"},
}

# A3：服务控制字面量。仅允许可选第三方组件（红果 resolver / docker）管理主服务以外的单元。
_A3_ALLOW = {
    ("proxy/hongguo_deploy.py", "systemctl"):
        "可选红果 resolver/docker 组件管理，主服务不依赖该路径",
    ("proxy/hongguo_deploy.py", "systemd-run"):
        "可选红果组件瞬态单元，主服务不依赖",
}

# A4：默认地址。kind=env 需同语句 env 读取；kind=config 为配置项默认值；
# whitelist 为公共/回环兜底地址。failsoft 指向必须出现 timeout+except 的函数。
_A4_ALLOW = {
    ("proxy/config.py", "http://127.0.0.1:8080"):
        {"kind": "config", "why": "PanSou 默认关闭，URL/超时可配置",
         "failsoft": ("proxy/pansou.py", "search")},
    ("proxy/hongguo_deploy.py", "http://127.0.0.1:18821"):
        {"kind": "env", "env": "HONGGUO_RESOLVER_API", "why": "红果 resolver 地址可 env 覆盖"},
    ("proxy/hongguo_deploy.py", "http://127.0.0.1:8787"):
        {"kind": "whitelist", "why": "本机 resolver 健康检查回环地址",
         "failsoft": ("proxy/hongguo_deploy.py", "_health")},
    ("proxy/guard.py", "http://127.0.0.1:9100"):
        {"kind": "env", "env": "FNM_GUARD_RUNNER_URL", "why": "加固 runner 地址可 env 覆盖"},
    ("proxy/assets/hongguo-resolver/server.py", "http://127.0.0.1:18821"):
        {"kind": "env", "env": "MR_PUBLIC_BASE", "why": "resolver 对外基址可 env 覆盖"},
    ("proxy/xlib.py", "https://223.5.5.5/resolve"):
        {"kind": "whitelist", "why": "115 CDN 真实 IP 的公共 DoH 解析服务（非部署地址）",
         "failsoft": ("proxy/xlib.py", "_real_ips")},
    ("proxy/xlib.py", "http://172.17.0.11:"):
        {"kind": "whitelist", "why": "docker 默认网桥兜底候选，前面已有 docker inspect/宿主候选"},
    ("proxy/panali.py", "https://127.0.0.1"):
        {"kind": "whitelist", "why": "阿里云盘 OAuth 回调占位地址，平台要求，非本地依赖"},
    ("proxy/app.py", "http://localhost"):
        {"kind": "whitelist", "why": "官方后端 unix socket 的传输基址（Host: localhost），非 TCP 依赖"},
    ("proxy/xiaoya_media.py", "http://127.0.0.1:"):
        {"kind": "whitelist", "why": "ffmpeg 本地输入代理，端口由 server_address 动态分配"},
    ("proxy/hongguo_deploy.py", "http://192.168.31.168"):
        {"kind": "whitelist", "why": "仅用于迁移比对的历史旧值（LEGACY_RESOLVER_API），不发起请求"},
}

_A1_RX = r"^/(?:vol1|vol2|usr/local/apps)(?:/|$)"
_A2_RX = r"/var/run/trim_media[\w.-]*\.sock|/run/fnmedia-ext(?:/|$)"
_A4_RX = r"https?://(?:127\.0\.0\.1|localhost|0\.0\.0\.0|172\.17\.\d+\.\d+|192\.168\.\d+\.\d+|223\.5\.5\.5)(?::|/|$)"

# --------------------------------------------------------------------------- 沙盒

_FAKE_SYSTEMCTL = """#!{py}
import json, os, sys
line = json.dumps(["systemctl"] + sys.argv[1:])
with open(os.environ["FAKE_CALL_LOG"], "a", encoding="utf-8") as fh:
    fh.write(line + "\\n")
raise SystemExit(0)
"""

_FAKE_SYSTEMD_RUN = """#!{py}
import json, os, subprocess, sys
argv = sys.argv[1:]
record = ["systemd-run"] + argv
with open(os.environ["FAKE_CALL_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps(record) + "\\n")
if os.environ.get("FAKE_RUN_UNIT_BODY") == "1" and "/bin/sh" in argv:
    idx = argv.index("/bin/sh")
    body = argv[idx:]
    env = dict(os.environ)
    rc = subprocess.run(body, env=env).returncode
    with open(os.environ["FAKE_CALL_LOG"], "a", encoding="utf-8") as fh:
        fh.write(json.dumps(["unit-body-exit", rc]) + "\\n")
raise SystemExit(0)
"""

_FAKE_SLEEP = """#!{py}
import sys
raise SystemExit(0)
"""

_DRIVER_SRC = r'''
import asyncio, json, os, sys, threading, time, traceback

SPEC = json.loads(sys.argv[1])
sys.path.insert(0, SPEC["proxy"])
result = {"action": SPEC.get("action"), "ok": False, "detail": []}

def emit(code=0):
    print("@@RESULT@@" + json.dumps(result, ensure_ascii=False))
    raise SystemExit(code)

try:
    import app
except Exception:
    traceback.print_exc()
    result["fatal"] = "import app failed"
    emit(3)

from fastapi import Request


def make_request(body, headers):
    raw = json.dumps(body).encode("utf-8")
    state = {"sent": False}

    async def receive():
        if not state["sent"]:
            state["sent"] = True
            return {"type": "http.request", "body": raw, "more_body": False}
        return {"type": "http.disconnect"}

    path = SPEC.get("path", "/v/api/ext/takeover/disable")
    hdrs = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    hdrs.append((b"content-type", b"application/json"))
    scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
             "http_version": "1.1", "method": "POST", "scheme": "http",
             "path": path, "raw_path": path.encode(), "query_string": b"",
             "root_path": "", "headers": hdrs, "client": ("127.0.0.1", 12345),
             "server": ("testserver", 80), "state": {}}
    return Request(scope, receive)


def call_schedule():
    try:
        app._schedule_takeover_disable()
        return {"ok": True}
    except Exception as exc:
        return {"ok": False, "error": type(exc).__name__, "msg": str(exc)}


async def call_handler():
    req = make_request({"confirm": True}, {"x-fnmedia-admin": "1"})
    try:
        resp = await app.ext_takeover_disable(req)
    except Exception as exc:
        return {"ok": False, "error": type(exc).__name__, "msg": str(exc)}
    if hasattr(resp, "status_code"):
        body = getattr(resp, "body", b"") or b""
        try:
            parsed = json.loads(body.decode())
        except Exception:
            parsed = body.decode("utf-8", "replace")[:200]
        return {"ok": True, "status": resp.status_code, "body": parsed}
    return {"ok": True, "status": 200, "body": resp}


action = SPEC["action"]
try:
    if action == "status":
        from fastapi.testclient import TestClient
        client = TestClient(app.app)
        for path in SPEC["paths"]:
            t0 = time.time()
            r = client.get(path)
            payload = None
            if r.headers.get("content-type", "").startswith("application/json"):
                try:
                    payload = r.json()
                except Exception:
                    payload = None
            result["detail"].append({"path": path, "status": r.status_code,
                                     "elapsed": round(time.time() - t0, 4),
                                     "ok": bool(payload.get("ok")) if isinstance(payload, dict) else None})
        result["ok"] = all(d["status"] == 200 for d in result["detail"])
    elif action == "schedule":
        n = int(SPEC.get("n", 1))
        concurrent = bool(SPEC.get("concurrent", False))
        swap = SPEC.get("swap")
        if concurrent:
            out = []
            threads = [threading.Thread(target=lambda: out.append(call_schedule())) for _ in range(n)]
            for t in threads:
                t.start()
            if swap:
                time.sleep(float(swap.get("delay", 0.4)))
                os.replace(swap["new"], swap["target"])
            for t in threads:
                t.join()
            result["detail"] = out
        else:
            for i in range(n):
                if swap and i == 0:
                    box = []
                    t = threading.Thread(target=lambda: box.append(call_schedule()))
                    t.start()
                    time.sleep(float(swap.get("delay", 0.4)))
                    os.replace(swap["new"], swap["target"])
                    t.join()
                    result["detail"].append(box[0])
                else:
                    result["detail"].append(call_schedule())
        result["ok"] = True  # 被测函数失败也由 detail 承载，驱动本身不算崩溃
    elif action == "handler":
        n = int(SPEC.get("n", 1))
        concurrent = bool(SPEC.get("concurrent", False))

        async def main():
            if concurrent:
                return await asyncio.gather(*[call_handler() for _ in range(n)])
            out = []
            for _ in range(n):
                out.append(await call_handler())
            return out

        result["detail"] = asyncio.run(main())
        result["ok"] = True
    else:
        result["fatal"] = "unknown action"
except Exception:
    traceback.print_exc()
    result["fatal"] = "driver crashed"
emit(0 if result.get("ok") else 1)
'''


class _Sandbox:
    def __init__(self, *, unit_content: str | None = None):
        self.root = Path(tempfile.mkdtemp(prefix="fnm-portability-"))
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.proxy_dir = self.repo / "proxy"
        shutil.copytree(PROXY, self.proxy_dir,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        version = REPO / "VERSION"
        if version.is_file():
            shutil.copy2(version, self.repo / "VERSION")
        self.home = self.root / "home"
        self.home.mkdir()
        self.run = self.root / "run"
        self.run.mkdir()
        self.tmp = self.root / "tmp"
        self.tmp.mkdir()
        self.state = self.repo / "state"
        self.calls = self.root / "calls.log"
        self.calls.write_text("", encoding="utf-8")
        self.fakebin = self.root / "fakebin"
        self.fakebin.mkdir()
        self.emptybin = self.root / "emptybin"
        self.emptybin.mkdir()
        for name, body in (("systemctl", _FAKE_SYSTEMCTL), ("systemd-run", _FAKE_SYSTEMD_RUN),
                           ("sleep", _FAKE_SLEEP)):
            target = self.fakebin / name
            target.write_text(body.format(py=PYBIN), encoding="utf-8")
            target.chmod(0o755)
        self.unit_dir = self.root / "systemd"
        self.unit_dir.mkdir()
        self.unit_path = self.unit_dir / "fnmedia-ext.service"
        if unit_content is not None:
            self.unit_path.write_text(unit_content, encoding="utf-8")
        self.driver = self.root / "driver.py"
        self.driver.write_text(_DRIVER_SRC, encoding="utf-8")

    def cleanup(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def env(self, *, use_fakebin: bool = True, run_unit_body: bool = False,
            service_name: str | None = None) -> dict:
        env = {
            "PATH": str(self.fakebin if use_fakebin else self.emptybin),
            "HOME": str(self.home),
            "TMPDIR": str(self.tmp),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONIOENCODING": "utf-8",
            "FNM_SELF_SOCK": str(self.run / "self.sock"),
            "FNMEDIA_UPSTREAM_SOCK": str(self.run / "upstream.sock"),
            "FAKE_CALL_LOG": str(self.calls),
            "FAKE_RUN_UNIT_BODY": "1" if run_unit_body else "0",
        }
        if service_name is not None:
            env["FNM_SERVICE_NAME"] = service_name
        return env

    def run_driver(self, spec: dict, *, use_fakebin: bool = True,
                   run_unit_body: bool = False, service_name: str | None = None) -> dict:
        proc = subprocess.run(
            [PYBIN, str(self.driver),
             json.dumps({"proxy": str(self.proxy_dir), "repo": str(self.repo), **spec})],
            cwd=str(self.proxy_dir),
            env=self.env(use_fakebin=use_fakebin, run_unit_body=run_unit_body,
                         service_name=service_name),
            capture_output=True, text=True, timeout=DRIVER_TIMEOUT,
        )
        payload = None
        for line in proc.stdout.splitlines():
            if line.startswith("@@RESULT@@"):
                payload = json.loads(line[len("@@RESULT@@"):])
        return {"rc": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr,
                "payload": payload}

    def records(self) -> list[list[str]]:
        out = []
        for line in self.calls.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                out.append(["<unparsed>", line])
        return out

    def disables(self) -> list[list[str]]:
        return [r for r in self.records()
                if r and r[0] == "systemctl" and len(r) > 1 and r[1] == "disable"]

    def snapshot(self) -> dict[str, str]:
        snap = {}
        for path in sorted(self.root.rglob("*")):
            if path == self.calls:
                continue
            if path.is_file():
                try:
                    snap[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
                except OSError:
                    snap[str(path)] = "<unreadable>"
        return snap


class _SandboxCase(unittest.TestCase):
    unit_content = None

    def setUp(self) -> None:
        self.sb = _Sandbox(unit_content=self.unit_content)
        self.addCleanup(self.sb.cleanup)


# --------------------------------------------------------------------------- L1 静态守卫


class StaticPortabilityGuardTests(unittest.TestCase):
    def test_a1_no_hardcoded_install_roots(self) -> None:
        violations = []
        for hit in _INDEX.matching(_A1_RX):
            if (hit["file"], hit["value"]) in _A1_ALLOW:
                continue
            violations.append(
                f"{hit['file']}:{hit['line']} 硬编码安装位 {hit['value']!r}"
                f"（函数 {hit['func']}）")
        self.assertFalse(violations, "A1 安装位硬编码（换安装目录即失效）：\n" + "\n".join(violations))

    def test_a2_socket_paths_env_or_whitelisted(self) -> None:
        violations = []
        for hit in _INDEX.matching(_A2_RX):
            key = (hit["file"], hit["value"])
            allow = _A2_ALLOW.get(key)
            if allow is None:
                violations.append(
                    f"{hit['file']}:{hit['line']} 硬编码 socket {hit['value']!r}"
                    f"（函数 {hit['func']}，无 env/argv 覆盖）")
                continue
            if allow["kind"] == "env" and allow["env"] not in hit["stmt"]:
                violations.append(
                    f"{hit['file']}:{hit['line']} 白名单声明 env {allow['env']} 但同一语句未见读取")
        self.assertFalse(violations, "A2 socket 路径不可配置：\n" + "\n".join(violations))

    def test_a3_no_os_system_and_service_literals(self) -> None:
        violations = []
        for rel, line, func, seg in _INDEX.os_system:
            violations.append(f"{rel}:{line} os.system（函数 {func}）：{seg.strip()[:120]}")
        for rel, line, func in _INDEX.shell_true:
            violations.append(f"{rel}:{line} subprocess shell=True（函数 {func}）")
        for hit in _INDEX.records:
            for token in ("systemctl", "systemd-run", "fnmedia-ext.service"):
                if token not in hit["value"]:
                    continue
                if (hit["file"], token) in _A3_ALLOW:
                    continue
                violations.append(
                    f"{hit['file']}:{hit['line']} 裸服务字面量 {token!r}"
                    f"（函数 {hit['func']}）；应由 FNM_SERVICE_NAME 派生")
                break
        self.assertFalse(violations, "A3 服务控制硬编码/os.system：\n" + "\n".join(violations))

    def test_a4_default_addresses_overridable_and_failsoft(self) -> None:
        violations = []
        for hit in _INDEX.matching(_A4_RX):
            allow = None
            for (rel, frag), spec in _A4_ALLOW.items():
                if rel == hit["file"] and frag in hit["value"]:
                    allow = spec
                    break
            if allow is None:
                violations.append(
                    f"{hit['file']}:{hit['line']} 默认地址 {hit['value']!r}"
                    f"（函数 {hit['func']}）无 env/config 覆盖且未白名单")
                continue
            if allow["kind"] == "env" and allow["env"] not in hit["stmt"]:
                violations.append(
                    f"{hit['file']}:{hit['line']} 白名单声明 env {allow['env']} 但同一语句未见读取")
            if allow.get("failsoft"):
                rel, func = allow["failsoft"]
                lineno, seg = _INDEX.func_source(rel, func)
                if not seg:
                    violations.append(f"A4 白名单引用的函数不存在：{rel}:{func}")
                elif "timeout" not in seg or "except" not in seg:
                    violations.append(
                        f"{rel}:{lineno} {func}() 缺少 timeout/except 降级（{hit['file']}:{hit['line']} 默认地址）")
        self.assertFalse(violations, "A4 默认地址不可覆盖或缺降级：\n" + "\n".join(violations))


# --------------------------------------------------------------------------- B 干净环境仿真


class CleanEnvironmentInstallTests(unittest.TestCase):
    def setUp(self) -> None:
        self.sb = _Sandbox()
        self.addCleanup(self.sb.cleanup)

    def test_b5_isolated_copy_imports_and_serves_min_request(self) -> None:
        out = self.sb.run_driver({"action": "status", "paths": ["/v/api/ext/status"]})
        self.assertIn("@@RESULT@@", out["stdout"], f"驱动未产出结果 rc={out['rc']} stderr={out['stderr'][-1500:]}")
        payload = out["payload"] or {}
        self.assertEqual(out["rc"], 0, f"沙盒内 import/最小请求失败：{out['stderr'][-1500:]}")
        self.assertTrue(payload.get("detail"), "无请求结果")
        first = payload["detail"][0]
        self.assertEqual(first["status"], 200, f"/v/api/ext/status 返回 {first['status']}")
        self.assertTrue(first["ok"], "响应缺少 ok=true")
        self.assertNotIn("Traceback", out["stderr"], "沙盒运行出现异常栈")
        self.assertTrue((self.sb.state / "config.json").is_file(),
                        "安装位同级 state/ 未自动创建（state/config.json 缺失）")
        self.assertNotIn(str(REPO), out["stdout"] + out["stderr"],
                         "沙盒运行引用了生产安装路径（说明仍依赖 /vol1 安装位）")

    def test_b6_zero_config_no_retry_storm(self) -> None:
        self.assertFalse((self.sb.state / "config.json").exists(), "fixture 应为零配置（无 state/config.json）")
        started = time.time()
        out = self.sb.run_driver({"action": "status", "paths": [
            "/v/api/ext/status", "/v/api/ext/cache", "/v/api/ext/status"]})
        elapsed = time.time() - started
        payload = out["payload"] or {}
        self.assertEqual(out["rc"], 0, f"零配置运行失败：{out['stderr'][-1500:]}")
        statuses = [d["status"] for d in payload.get("detail", [])]
        self.assertEqual(statuses, [200, 200, 200], f"零配置路由状态异常：{statuses}")
        self.assertLess(elapsed, 15.0, f"零配置下最小请求耗时过长（疑似重试风暴）：{elapsed:.1f}s")
        self.assertNotIn("ERROR", out["stderr"], "零配置运行出现 ERROR 日志")
        route_hits = (out["stdout"] + out["stderr"]).count("GET /v/api/ext/")
        self.assertEqual(route_hits, 3, f"内部重试/重复请求：路由日志 {route_hits} 条，请求 3 条")
        self.assertTrue((self.sb.state / "config.json").is_file(), "零配置未落默认配置（state/config.json）")

    def test_b7_state_roots_follow_install_location(self) -> None:
        modules = {
            "proxy/config.py": "_STATE",
            "proxy/store.py": "_STATE",
            "proxy/charts.py": "STATE",
            "proxy/history.py": "_STATE",
            "proxy/chartbind.py": "STATE",
            "proxy/catalog.py": "IDENTITY_STATE",
            "proxy/adfilter.py": "_STATE_DIR",
        }
        violations = []
        for rel, name in modules.items():
            src = (REPO / rel).read_text(encoding="utf-8")
            hit = None
            for node in ast.parse(src).body:
                targets = []
                if isinstance(node, ast.Assign):
                    targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
                elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                    targets = [node.target.id]
                if name in targets:
                    hit = ast.get_source_segment(src, node) or ""
                    break
            if not hit:
                violations.append(f"{rel} 未找到 {name} 定义")
            elif "Path(__file__)" not in hit:
                violations.append(f"{rel} {name} 未使用 Path(__file__)（安装位相对）：{hit[:120]}")
        self.assertFalse(violations, "B7 状态根未随安装位置：\n" + "\n".join(violations))
        out = self.sb.run_driver({"action": "status", "paths": ["/v/api/ext/status"]})
        self.assertEqual(out["rc"], 0, f"沙盒运行失败：{out['stderr'][-1200:]}")
        cfg = self.sb.state / "config.json"
        self.assertTrue(cfg.is_file(), "运行后未在安装位同级创建 state/config.json")
        real = Path(os.path.realpath(cfg))
        self.assertTrue(str(real).startswith(str(self.sb.root)),
                        f"状态文件落在沙盒外：{real}")


# --------------------------------------------------------------------------- U 破坏性操作

_FOREIGN_UNIT = textwrap.dedent("""\
    [Unit]
    Description=other app

    [Service]
    WorkingDirectory=/opt/other/app
    ExecStart=/opt/other/app/bin/python serve.py
    """)

_MATCHING_UNIT_TMPL = """\
[Unit]
Description=fnmedia-ext

[Service]
WorkingDirectory={workdir}
ExecStart={py} {entry}
"""


class _DestructiveCase(_SandboxCase):
    unit_content = None

    def matching_unit(self) -> str:
        return _MATCHING_UNIT_TMPL.format(workdir=self.sb.proxy_dir, py=PYBIN,
                                          entry=self.sb.proxy_dir / "supervise.py")

    def install_unit(self, content: str) -> None:
        self.sb.unit_path.write_text(content, encoding="utf-8")


class TakeoverDisableTests(_DestructiveCase):
    def test_u1_refuses_without_unit_file(self) -> None:
        before = self.sb.snapshot()
        out = self.sb.run_driver({"action": "schedule", "n": 1}, run_unit_body=True)
        records = self.sb.records()
        after = self.sb.snapshot()
        self.assertEqual(out["rc"], 0, f"驱动失败：{out['stderr'][-1200:]}")
        self.assertFalse(self.sb.unit_path.exists(), "fixture 不应存在 unit 文件")
        self.assertEqual(self.sb.disables(), [],
                         f"U1 无 unit 文件仍调度 disable：{records}")
        self.assertEqual([r for r in records if r[0] == "systemd-run"], [],
                         f"U1 未做归属校验就调用 systemd-run：{records}")
        self.assertEqual(before, after, "U1 副作用：沙盒状态文件被修改")

    def test_u2_refuses_foreign_execstart(self) -> None:
        self.install_unit(_FOREIGN_UNIT)
        before = self.sb.snapshot()
        out = self.sb.run_driver({"action": "schedule", "n": 1}, run_unit_body=True)
        records = self.sb.records()
        self.assertEqual(out["rc"], 0, f"驱动失败：{out['stderr'][-1200:]}")
        self.assertEqual(self.sb.disables(), [],
                         f"U2 unit 指向别的应用仍调度 disable：{records}")
        self.assertEqual(before, self.sb.snapshot(), "U2 副作用：沙盒状态文件被修改")

    def test_u3_matching_target_disable_once_and_idempotent(self) -> None:
        self.install_unit(self.matching_unit())
        out = self.sb.run_driver({"action": "schedule", "n": 2}, run_unit_body=True)
        records = self.sb.records()
        disables = self.sb.disables()
        self.assertEqual(out["rc"], 0, f"驱动失败：{out['stderr'][-1200:]}")
        self.assertEqual(len(disables), 1,
                         f"U3 目标匹配应恰好一次 disable --now，实际 {len(disables)} 次：{records}")
        if disables:
            self.assertEqual(disables[0][1:], ["disable", "--now", "fnmedia-ext.service"],
                             f"U3 disable 参数不符合契约：{disables[0]}")
        self.assertEqual([r for r in records if r[0] == "systemctl" and "is-enabled" in r],
                         [], f"U3 未见 is-enabled 幂等查询：{records}")

    def test_u4_upgrade_failure_rolls_back_code(self) -> None:
        lineno, seg = _INDEX.func_source("proxy/updater.py", "_write_upgrade_script")
        self.assertTrue(seg, "未找到 _write_upgrade_script")
        restore_tokens = ("trap ", "rollback", "cp -a \"$BK", "mv \"$ROOT", "restore_code")
        missing = [t for t in restore_tokens if t not in seg]
        self.assertFalse(
            missing,
            f"U4 升级失败无代码回滚（{_line_of(seg, lineno, 'fail()')} 附近 fail() 只写 FAIL marker）：" +
            f"缺少 {missing}；stop 在 updater.py:{_line_of(seg, lineno, 'systemctl stop')}")
        fail_idx = seg.find("fail()")
        self.assertGreaterEqual(fail_idx, 0, "U4 未找到 fail()")
        fail_body = seg[fail_idx:fail_idx + 400]
        self.assertTrue(any(t in fail_body for t in ("tar xzf", "cp -a", "mv ")),
                        f"U4 fail() 未恢复上一版代码：{fail_body[:200]}")

    def test_u5_missing_systemctl_returns_503(self) -> None:
        out = self.sb.run_driver({"action": "schedule", "n": 1}, use_fakebin=False)
        self.assertIn("@@RESULT@@", out["stdout"],
                      f"驱动未产出结果 rc={out['rc']} stderr={out['stderr'][-800:]}")
        payload = out["payload"] or {}
        detail = (payload.get("detail") or [{}])[0]
        self.assertFalse(detail.get("ok"), f"U5 无 systemctl 时不应成功：{detail}")
        self.assertEqual(detail.get("error"), "RuntimeError", f"U5 异常类型异常：{detail}")
        self.assertIn("systemd", str(detail.get("msg", "")), f"U5 错误不可诊断：{detail}")
        self.assertEqual(self.sb.disables(), [], "U5 无 systemctl 却产生 disable 记录")
        handler = self.sb.run_driver({"action": "handler", "n": 1}, use_fakebin=False)
        hdetail = ((handler["payload"] or {}).get("detail") or [{}])[0]
        self.assertEqual(hdetail.get("status"), 503, f"U5 handler 未返回 503：{hdetail}")

    def test_u6_no_os_system_in_service_control(self) -> None:
        self.assertFalse(
            _INDEX.os_system,
            "U6 服务控制仍用 os.system（结果被丢弃、无法诊断）：\n" +
            "\n".join(f"{rel}:{ln} {fn}(): {seg.strip()[:120]}"
                      for rel, ln, fn, seg in _INDEX.os_system))
        self.assertFalse(
            _INDEX.shell_true,
            "U6 出现 shell=True：\n" +
            "\n".join(f"{rel}:{ln} {fn}()" for rel, ln, fn in _INDEX.shell_true))


class TakeoverDelayGuardTests(_DestructiveCase):
    def test_u7a_identity_snapshot_carried_and_rechecked(self) -> None:
        self.install_unit(self.matching_unit())
        st = self.sb.unit_path.stat()
        foreign = self.sb.root / "unit-foreign.service"
        foreign.write_text(_FOREIGN_UNIT, encoding="utf-8")
        out = self.sb.run_driver(
            {"action": "schedule", "n": 1,
             "swap": {"target": str(self.sb.unit_path), "new": str(foreign), "delay": 0.4}},
            run_unit_body=True, service_name="fnmedia-qa-svc")
        records = self.sb.records()
        argv = next((r for r in records if r and r[0] == "systemd-run"), [])
        joined = " ".join(argv)
        self.assertEqual(out["rc"], 0, f"驱动失败：{out['stderr'][-1200:]}")
        violations = []
        for label, token in (
                ("unit 路径", str(self.sb.unit_path)),
                ("inode", str(st.st_ino)),
                ("size", str(st.st_size)),
                ("mtime_ns", str(st.st_mtime_ns)),
                ("安装根", str(self.sb.repo)),
                ("FNM_SERVICE_NAME", "fnmedia-qa-svc")):
            if token not in joined:
                violations.append(f"延迟命令未携带请求时身份快照：{label}")
        if self.sb.disables():
            violations.append(f"窗口内 unit 被替换成别的应用后仍执行 disable：{self.sb.disables()}")
        if not [r for r in records if r[0] == "systemctl" and "is-enabled" in r]:
            violations.append("延迟体内无任何复检调用（无 is-enabled/is-active）")
        if "/bin/sh" in argv:
            violations.append("延迟命令仍用 /bin/sh -c 拼串（不可复检/不可审计）")
        _lineno, seg = _INDEX.func_source("proxy/app.py", "_schedule_takeover_disable")
        if not re.search(r"st_(?:ino|mtime_ns)", seg):
            violations.append("延迟实现未用 inode/mtime_ns 做比对（仅路径或秒级 mtime 不足）")
        self.assertFalse(violations, "U7-a 延迟动作没有守卫复检：\n" + "\n".join(violations))

    def test_u7a_control_quiet_window_executes_once(self) -> None:
        quiet = _Sandbox(unit_content=self.matching_unit())
        self.addCleanup(quiet.cleanup)
        good = quiet.run_driver({"action": "schedule", "n": 1}, run_unit_body=True)
        self.assertEqual(good["rc"], 0, f"U7-a 正对照驱动失败：{good['stderr'][-800:]}")
        disables = quiet.disables()
        self.assertEqual(len(disables), 1,
                         f"U7-a 未修改 unit 时 disable 应恰好执行一次，实际 {len(disables)}：{quiet.records()}")
        self.assertEqual(disables[0][1:], ["disable", "--now", "fnmedia-ext.service"],
                         f"U7-a 正对照 disable 参数异常：{disables[0]}")

    def test_u7b_abort_visible_and_nonzero(self) -> None:
        lineno, seg = _INDEX.func_source("proxy/app.py", "_schedule_takeover_disable")
        self.assertTrue(seg, "未找到 _schedule_takeover_disable")
        missing = [label for label, token in (
            ("stage=aborted", "aborted"),
            ("error=owner_mismatch", "owner_mismatch"),
            ("finished_at", "finished_at"),
        ) if token not in seg]
        self.assertFalse(
            missing,
            f"U7-b 中止不可见（app.py:{lineno} _schedule_takeover_disable 无任务记录）：缺 {missing}")
        self.assertNotIn("exit 0", seg, "U7-b 中止分支不得 exit 0 静默")
        self.assertTrue("exit 1" in seg or "sys.exit" in seg or "raise " in seg,
                        f"U7-b 中止分支没有非零码/异常：app.py:{lineno}")

    def test_u7c_unit_name_derived_and_no_bare_literal(self) -> None:
        self.install_unit(self.matching_unit())
        out = self.sb.run_driver({"action": "schedule", "n": 1},
                                 service_name="fnmedia-qa-svc")
        records = self.sb.records()
        argv = next((r for r in records if r and r[0] == "systemd-run"), [])
        unit = ""
        if "--unit" in argv:
            unit = argv[argv.index("--unit") + 1]
        self.assertEqual(out["rc"], 0, f"驱动失败：{out['stderr'][-1200:]}")
        self.assertIn("fnmedia-qa-svc", unit,
                      f"U7-c --unit 未由 FNM_SERVICE_NAME 派生：unit={unit!r} argv={argv[:6]}")
        self.assertNotIn("fnmedia-ext.service", " ".join(argv),
                         "U7-c 执行体仍含裸 fnmedia-ext.service 字面量")
        self.assertNotIn("/bin/sh", argv, "U7-c 仍用 /bin/sh -c 拼串")


class TakeoverConcurrencyTests(_DestructiveCase):
    def test_u8a_concurrent_disable_single_busy(self) -> None:
        self.install_unit(self.matching_unit())
        out = self.sb.run_driver({"action": "handler", "n": 2, "concurrent": True},
                                 run_unit_body=True)
        detail = ((out["payload"] or {}).get("detail") or [])
        disables = self.sb.disables()
        self.assertEqual(out["rc"], 0, f"驱动失败：{out['stderr'][-1200:]}")
        self.assertEqual(len(detail), 2, f"并发请求结果数异常：{detail}")
        busy = [d for d in detail
                if d.get("status") in (409, 423) or (isinstance(d.get("body"), dict)
                                                     and d["body"].get("code") in (409, 423))]
        self.assertEqual(len(disables), 1,
                         f"U8-a 并发两次调度了 {len(disables)} 次 disable：{self.sb.records()}")
        self.assertEqual(len(busy), 1,
                         f"U8-a 第二个请求未返回 busy JSON：{detail}")

    def test_u8b_second_click_idempotent(self) -> None:
        self.install_unit(self.matching_unit())
        out = self.sb.run_driver({"action": "handler", "n": 2}, run_unit_body=True)
        detail = ((out["payload"] or {}).get("detail") or [])
        disables = self.sb.disables()
        self.assertEqual(out["rc"], 0, f"驱动失败：{out['stderr'][-1200:]}")
        self.assertEqual(len(disables), 1,
                         f"U8-b 成功后再点一次又触发 disable（共 {len(disables)} 次）：{self.sb.records()}")
        second = detail[1] if len(detail) > 1 else {}
        body = second.get("body") if isinstance(second.get("body"), dict) else {}
        self.assertTrue(body.get("already") is True or "未运行" in str(body.get("msg", "")),
                        f"U8-b 第二次点击未声明「未运行且未 enable」幂等：{second}")

    def test_u8c_delay_unit_name_unique(self) -> None:
        self.install_unit(self.matching_unit())
        out = self.sb.run_driver({"action": "schedule", "n": 1}, service_name="fnmedia-qa-svc")
        records = self.sb.records()
        argv = next((r for r in records if r and r[0] == "systemd-run"), [])
        unit = argv[argv.index("--unit") + 1] if "--unit" in argv else ""
        self.assertEqual(out["rc"], 0, f"驱动失败：{out['stderr'][-1200:]}")
        self.assertNotEqual(unit, "fnmedia-ext-disable",
                            f"U8-c 瞬态单元名固定为 {unit!r}，同机双安装会冲突")
        self.assertIn("fnmedia-qa-svc", unit,
                      f"U8-c 单元名未带服务名派生后缀：{unit!r}")

    def test_u8d_titles_restart_no_os_system_nor_false_claim(self) -> None:
        violations = []
        for rel, func in (("proxy/app.py", "ext_titles_cache_clear"),
                          ("proxy/app.py", "_clear_titles_restart")):
            lineno, seg = _INDEX.func_source(rel, func)
            if not seg:
                continue
            if "os.system(" in seg:
                violations.append(
                    f"{rel}:{_line_of(seg, lineno, 'os.system(')} {func}() 用 os.system 且丢弃结果")
            if ">/dev/null" in seg:
                violations.append(
                    f"{rel}:{_line_of(seg, lineno, '>/dev/null')} {func}() 重定向吞掉重启错误")
            for claim in ("服务重启中", "已重启"):
                if claim in seg:
                    violations.append(
                        f"{rel}:{_line_of(seg, lineno, claim)} {func}() 返回未验证的「{claim}」语义")
            if not any(k in seg for k in ("restart_state", "restart_requested", "result")):
                violations.append(
                    f"{rel}:{lineno} {func}() 未把重启结果写入状态字段，接口无法自证")
        self.assertFalse(violations, "U8-d titles 清理重启不可观测：\n" + "\n".join(violations))


if __name__ == "__main__":
    unittest.main(verbosity=2)
