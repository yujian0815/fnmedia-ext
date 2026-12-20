"""可移植性预检 QA（P1 intent 记录 / P2 dry-run==execute / P3 FNM_SOCK_DIR）。

独立于 tests/test_portability_qa.py 的只读验收脚本：
* 只读生产源码，绝不修改 proxy/ 或既有测试；
* 全部破坏性动作走 PATH 前置的假 systemctl / systemd-run（仅记录 argv 与时间戳），
  假二进制只执行产品自己拼出的延迟命令，其中的 systemctl 仍是假二进制；
* 沙盒 = tempfile 目录里的整树副本，state/、socket、HOME、TMPDIR 全部指向沙盒；
* 不触网、不碰 docker、不调用真实 systemd；生产目录零写入。

断言分组：
  P1  intent 先落盘再执行、原子写、并发读完整、成功清除+审计、作用域、字段最小化、
      中途未完成可见、反向不误报、位置不在 tmpfs、expected 枚举与文案派生、映射表穷尽性、
      schema_version 前向拒绝、未完成不锁死、旧→新单次原子替换、一 key 一文件、文件名净化、
      精确清除与可读告警
  P2  preview/dry-run 返回的目标与真实执行逐字一致（含 FNM_SERVICE_NAME 派生）
  P3  socket 路径同源于 FNM_SOCK_DIR；只读目录确定性回退 + warning
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PROXY = REPO / "proxy"
PYBIN = sys.executable
DRIVER_TIMEOUT = 90


def setUpModule():
    if os.environ.get("FNM_RUN_PORTABILITY_QA") != "1":
        raise unittest.SkipTest(
            "portability QA 是尚在实现的 RED 规格，默认跳过；设置 FNM_RUN_PORTABILITY_QA=1 运行")

INTENT_FIELDS = {"action", "target_unit", "target_path", "requested_at", "actor"}
INTENT_OPTIONAL = {"expected", "version"}
EXPECTED_ENUM = {"service_disabled", "install_path_intact", "rollback_image_id"}
SECRET_RX = re.compile(r"(token|sig=|X-Amz|expires=|secret|api[_-]?key|password)", re.I)

# --------------------------------------------------------------------------- 源码索引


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
    """轻量 AST 索引：预切行缓存，避免 get_source_segment 在大文件上退化。"""

    def __init__(self, proxy: Path) -> None:
        self.proxy = proxy
        self.strings: list[dict] = []
        self.os_system: list[tuple[str, int, str, str]] = []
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
            docs = _docstring_ids(tree)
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

            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    self.funcs[(rel, node.name)] = (node.lineno, node.end_lineno or node.lineno)
                elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                    if id(node) in docs:
                        continue
                    self.strings.append({"file": rel, "line": node.lineno,
                                         "value": node.value, "func": func_of(node)})
                elif isinstance(node, ast.Call):
                    fn = node.func
                    if isinstance(fn, ast.Attribute) and fn.attr in ("system", "popen") \
                            and isinstance(fn.value, ast.Name) and fn.value.id == "os":
                        self.os_system.append((rel, node.lineno, func_of(node),
                                               self._slice(lines, node, 200)))

    def func_source(self, rel: str, name: str) -> tuple[int, str]:
        rng = self.funcs.get((rel, name))
        if not rng:
            return 0, ""
        lines = self._src.get(rel)
        if lines is None:
            path = self.proxy.parent / rel
            lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
            self._src[rel] = lines
        start, end = rng
        return start, "\n".join(lines[start - 1:end])

    def mention(self, needle: str) -> list[dict]:
        return [r for r in self.strings if needle in r["value"]]


_INDEX = _Index(PROXY)

# --------------------------------------------------------------------------- 假二进制

_FAKE_SYSTEMCTL = """#!{py}
import json, os, sys, time
rec = {{"bin": "systemctl", "argv": sys.argv[1:], "ts_ns": time.time_ns()}}
with open(os.environ["FAKE_CALL_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps(rec) + "\\n")
raise SystemExit(0)
"""

_FAKE_SYSTEMD_RUN = """#!{py}
import json, os, subprocess, sys, time
argv = sys.argv[1:]
rec = {{"bin": "systemd-run", "argv": argv, "ts_ns": time.time_ns()}}
with open(os.environ["FAKE_CALL_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps(rec) + "\\n")
if os.environ.get("FAKE_MARKER"):
    open(os.environ["FAKE_MARKER"], "w", encoding="utf-8").write("called")
if os.environ.get("FAKE_RUN_BODY") == "1" and "/bin/sh" in argv:
    if os.environ.get("FAKE_SLOW_BODY") == "1":
        time.sleep(5.0)
    idx = argv.index("/bin/sh")
    env = dict(os.environ)
    rc = subprocess.run(argv[idx:], env=env).returncode
    with open(os.environ["FAKE_CALL_LOG"], "a", encoding="utf-8") as fh:
        fh.write(json.dumps({{"bin": "unit-body-exit", "rc": rc,
                              "ts_ns": time.time_ns()}}) + "\\n")
raise SystemExit(0)
"""

_FAKE_SLEEP = """#!{py}
raise SystemExit(0)
"""

_DRIVER_SRC = r'''
import asyncio, json, os, re, sys, traceback
from pathlib import Path

SPEC = json.loads(sys.argv[1])
sys.path.insert(0, SPEC["proxy"])
OUT = {"action": SPEC.get("action"), "ok": False, "detail": []}

def emit(code=0):
    print("@@RESULT@@" + json.dumps(OUT, ensure_ascii=False))
    raise SystemExit(code)

def state_files():
    root = Path(SPEC["repo"]) / "state"
    out = []
    if root.is_dir():
        for p in sorted(root.rglob("*")):
            if p.is_file():
                try:
                    txt = p.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    txt = ""
                out.append({"name": p.name, "rel": str(p.relative_to(SPEC["repo"])),
                            "size": p.stat().st_size, "mtime_ns": p.stat().st_mtime_ns,
                            "text": txt[:4000]})
    OUT["state_files"] = out

try:
    import app
except Exception:
    traceback.print_exc()
    OUT["fatal"] = "import app failed"
    emit(3)

from fastapi.testclient import TestClient

def client():
    return TestClient(app.app, raise_server_exceptions=False)

try:
    action = OUT["action"]
    if action == "status":
        state_files()
        c = client()
        for path in SPEC.get("paths", ["/v/api/ext/status"]):
            r = c.get(path)
            OUT["detail"].append({"path": path, "status": r.status_code,
                                  "text": r.text[:2000]})
        OUT["ok"] = all(d["status"] == 200 for d in OUT["detail"])
    elif action == "schedule":
        state_files()
        OUT["before"] = [f["rel"] for f in OUT["state_files"]]
        try:
            app._schedule_takeover_disable()
            OUT["detail"].append({"ok": True})
        except Exception as exc:
            OUT["detail"].append({"ok": False, "error": type(exc).__name__, "msg": str(exc)})
        state_files()
        OUT["ok"] = True
    elif action == "preview":
        c = client()
        cand = []
        for route in app.app.routes:
            path = getattr(route, "path", "")
            methods = getattr(route, "methods", set()) or set()
            if "GET" not in methods:
                continue
            if re.search(r"(preview|dry|plan|takeover|uninstall|confirm|update)", path):
                cand.append(path)
        for path in sorted(set(cand)):
            try:
                r = c.get(path)
                body = r.text[:1500]
            except Exception as exc:
                body = f"EXC {type(exc).__name__}: {exc}"
                r = None
            OUT["detail"].append({"path": path,
                                  "status": getattr(r, "status_code", 0),
                                  "text": body})
        OUT["candidates"] = sorted(set(cand))
        OUT["ok"] = True
    elif action == "routes":
        state_files()
        rows = []
        for route in app.app.routes:
            rows.append({"path": getattr(route, "path", ""),
                         "methods": sorted(getattr(route, "methods", set()) or [])})
        OUT["routes"] = rows
        OUT["ok"] = True
    elif action == "imports":
        import fnmedia_authx, supervise, webui_gateway
        repo = Path(SPEC["repo"])
        OUT["modules"] = {
            "app": {"UPSTREAM_SOCK": str(getattr(app, "UPSTREAM_SOCK", "")),
                    "SELF_SOCK": str(getattr(app, "SELF_SOCK", ""))},
            "fnmedia_authx": {"UPSTREAM": str(fnmedia_authx.UPSTREAM),
                              "TARGET": str(fnmedia_authx.TARGET)},
            "supervise": {"TARGET": str(supervise.TARGET),
                          "UPSTREAM": str(supervise.UPSTREAM),
                          "STATE": str(supervise.STATE)},
            "webui_gateway": {"SOCK_NAME": str(webui_gateway.SOCK_NAME),
                              "gateway_socket_path": str(webui_gateway.gateway_socket_path(repo))},
        }
        OUT["ok"] = True
    elif action == "reload":
        state_files()
        c = client()
        r = c.get("/v/api/ext/status")
        OUT["detail"].append({"path": "/v/api/ext/status", "status": r.status_code,
                              "text": r.text[:2000]})
        OUT["ok"] = r.status_code == 200
    else:
        OUT["fatal"] = f"unknown action {action}"
        emit(4)
except Exception:
    traceback.print_exc()
    OUT["fatal"] = "driver exception"
    emit(5)

emit(0)
'''

import re as _re  # noqa: E402  （driver 内联脚本需要，置于模块级供 py_compile 检查）


# --------------------------------------------------------------------------- 沙盒


class _Sandbox:
    def __init__(self, *, service_name: str | None = None, sock_dir: Path | None = None,
                 sock_dir_writable: bool = True) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="fnm-preflight-"))
        self.repo = self.root / "repo"
        self.repo.mkdir()
        shutil.copytree(PROXY, self.repo / "proxy", symlinks=True,
                        ignore=shutil.ignore_patterns("__pycache__"))
        (self.repo / "state").mkdir()
        self.proxy_dir = self.repo / "proxy"
        self.fakebin = self.root / "fakebin"
        self.fakebin.mkdir()
        for name, body in (("systemctl", _FAKE_SYSTEMCTL), ("systemd-run", _FAKE_SYSTEMD_RUN),
                           ("sleep", _FAKE_SLEEP)):
            p = self.fakebin / name
            p.write_text(body.format(py=PYBIN), encoding="utf-8")
            p.chmod(0o755)
        self.run = self.root / "run"
        self.run.mkdir()
        self.sock = (sock_dir or (self.run / "sock"))
        self.sock.mkdir(parents=True, exist_ok=True)
        if not sock_dir_writable:
            self.sock.chmod(0o555)
        self.data = self.root / "data"
        self.data.mkdir()
        self.home = self.root / "home"
        self.home.mkdir()
        self.tmp = self.root / "tmp"
        self.tmp.mkdir()
        self.calls = self.run / "calls.jsonl"
        self.calls.write_text("", encoding="utf-8")
        self.marker = self.run / "systemd-run.marker"
        self.driver = self.root / "driver.py"
        self.driver.write_text(_DRIVER_SRC, encoding="utf-8")
        self.service_name = service_name

    def cleanup(self) -> None:
        try:
            if self.sock.is_dir():
                self.sock.chmod(0o755)
        except OSError:
            pass
        shutil.rmtree(self.root, ignore_errors=True)

    def env(self, *, run_body: bool = False, slow_body: bool = False) -> dict:
        env = {
            "PATH": str(self.fakebin),
            "HOME": str(self.home),
            "TMPDIR": str(self.tmp),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONIOENCODING": "utf-8",
            "FNM_SOCK_DIR": str(self.sock),
            "FAKE_CALL_LOG": str(self.calls),
            "FAKE_MARKER": str(self.marker),
            "FAKE_RUN_BODY": "1" if run_body else "0",
            "FAKE_SLOW_BODY": "1" if slow_body else "0",
        }
        if self.service_name:
            env["FNM_SERVICE_NAME"] = self.service_name
        return env

    def run_driver(self, spec: dict, *, run_body: bool = False, slow_body: bool = False,
                   timeout: int = DRIVER_TIMEOUT) -> dict:
        proc = subprocess.run(
            [PYBIN, str(self.driver),
             json.dumps({"proxy": str(self.proxy_dir), "repo": str(self.repo), **spec})],
            cwd=str(self.proxy_dir),
            env=self.env(run_body=run_body, slow_body=slow_body),
            capture_output=True, text=True, timeout=timeout,
        )
        payload = None
        for line in proc.stdout.splitlines():
            if line.startswith("@@RESULT@@"):
                payload = json.loads(line[len("@@RESULT@@"):])
        return {"rc": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr,
                "payload": payload}

    def run_driver_killed(self, spec: dict, *, after: float = 0.6) -> dict:
        """启动 driver 后在 after 秒 SIGKILL 整个进程组，模拟中途被杀。"""
        proc = subprocess.Popen(
            [PYBIN, str(self.driver),
             json.dumps({"proxy": str(self.proxy_dir), "repo": str(self.repo), **spec})],
            cwd=str(self.proxy_dir), env=self.env(run_body=True, slow_body=True),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            start_new_session=True,
        )
        deadline = time.time() + after
        while time.time() < deadline:
            if self.marker.exists():
                break
            time.sleep(0.02)
        killed = proc.poll() is None
        if killed:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except OSError:
                pass
        out, err = proc.communicate(timeout=15)
        return {"killed": killed, "rc": proc.returncode, "stdout": out, "stderr": err,
                "marker": self.marker.exists()}

    def records(self) -> list[dict]:
        out = []
        if self.calls.is_file():
            for line in self.calls.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line:
                    out.append(json.loads(line))
        return out

    def disables(self) -> list[dict]:
        return [r for r in self.records() if r.get("bin") == "systemctl"
                and "disable" in r.get("argv", [])]

    def intent_files(self) -> list[dict]:
        out = []
        for f in self._state_listing():
            try:
                data = json.loads(f["text"])
            except (json.JSONDecodeError, TypeError):
                continue
            if isinstance(data, dict) and "action" in data and (
                    "target_unit" in data or "target_path" in data):
                out.append({"file": f, "data": data})
        return out

    def _state_listing(self) -> list[dict]:
        root = self.repo / "state"
        out = []
        if not root.is_dir():
            return out
        for p in sorted(root.rglob("*")):
            if p.is_file():
                # 采样期间驱动端可能 write_text/os.replace/清理 .tmp：
                # read_text 与 stat 必须落进同一个 try，否则两次系统调用之间
                # 文件消失会抛 FileNotFoundError（本用例自身就是并发采样）。
                try:
                    text = p.read_text(encoding="utf-8", errors="replace")
                    st = p.stat()
                except OSError:
                    continue  # 这一轮样本作废，不把"看不到"当成"不是完整 JSON"
                out.append({"name": p.name, "path": p, "text": text,
                            "mtime_ns": st.st_mtime_ns})
        return out

    def unit_path(self) -> Path:
        return self.root / "units" / f"{self.service_name or 'fnmedia-ext'}.service"

    def matching_unit(self) -> str:
        entry = self.proxy_dir / "supervise.py"
        return ("[Unit]\nDescription=fnmedia-ext\n\n[Service]\n"
                f"WorkingDirectory={self.proxy_dir}\nExecStart={PYBIN} {entry}\n")

    def install_unit(self) -> None:
        self.unit_path().parent.mkdir(parents=True, exist_ok=True)
        self.unit_path().write_text(self.matching_unit(), encoding="utf-8")


class _Case(unittest.TestCase):
    @staticmethod
    def _status_blob(out: dict) -> str:
        """仅取 status 响应体/日志，不把 state 清单当作告警证据。"""
        payload = out.get("payload") or {}
        parts = [str(d.get("text", "")) for d in (payload.get("detail") or [])
                 if isinstance(d, dict)]
        return (out.get("stderr") or "") + "\n" + "\n".join(parts)

    def sandbox(self, **kwargs) -> _Sandbox:
        sb = _Sandbox(**kwargs)
        self.addCleanup(sb.cleanup)
        return sb


# --------------------------------------------------------------------------- P1 intent


class IntentRecordTests(_Case):
    def test_p1a_intent_written_before_execution(self) -> None:
        sb = self.sandbox(service_name="fnmedia-ext")
        sb.install_unit()
        out = sb.run_driver({"action": "schedule"}, run_body=True)
        self.assertEqual(out["rc"], 0, f"驱动失败：{out['stderr'][-1500:]}")
        records = sb.records()
        runs = [r for r in records if r.get("bin") == "systemd-run"]
        self.assertTrue(runs, f"未观察到 systemd-run：{records}")
        intents = sb.intent_files()
        violations = []
        if not intents:
            violations.append(
                "state/ 下没有 intent 记录（未实现先落盘再动手）；state 文件="
                + repr([f["name"] for f in sb._state_listing()]))
        else:
            data = intents[0]["data"]
            missing = sorted(INTENT_FIELDS - set(data))
            if missing:
                violations.append(f"intent 缺字段 {missing}：{data}")
            if intents[0]["file"]["mtime_ns"] > runs[0]["ts_ns"]:
                violations.append(
                    f"intent 晚于 systemd-run：intent_mtime_ns={intents[0]['file']['mtime_ns']}"
                    f" > run_ts_ns={runs[0]['ts_ns']}")
            for key in ("action", "target_unit", "target_path"):
                if key in data and not isinstance(data[key], str):
                    violations.append(f"intent.{key} 非字符串：{data[key]!r}")
        self.assertFalse(violations, "P1-a 破坏性动作前没有完整 intent：\n" + "\n".join(violations))

    def test_p1_atomic_write_tmp_replace(self) -> None:
        srcs = {f: (PROXY.parent / f).read_text(encoding="utf-8")
                for f in _INDEX._src if _INDEX._src[f]}
        impl = [f for f, txt in srcs.items()
                if _re.search(r"(requested_at|target_unit|schema_version)", txt)]
        violations = []
        if not impl:
            violations.append("全树未找到 intent 持久化字段（requested_at/target_unit/schema_version 命中 0）")
        else:
            for rel in impl:
                txt = srcs[rel]
                if "os.replace" not in txt and "os.rename" not in txt:
                    violations.append(f"{rel} 有 intent 但无 tmp+os.replace")
                for m in _re.finditer(r"open\(([^)\n]*intent[^)\n]*)\)", txt, re.I):
                    violations.append(f"{rel} 可能原地覆盖 intent：{m.group(0)[:120]}")
        self.assertFalse(violations, "P1 原子写不满足：\n" + "\n".join(violations))

    def test_p1_concurrent_reads_always_full_json(self) -> None:
        sb = self.sandbox()
        sb.install_unit()
        samples: list[tuple[str, bool]] = []
        proc = subprocess.Popen(
            [PYBIN, str(sb.driver),
             json.dumps({"proxy": str(sb.proxy_dir), "repo": str(sb.repo), "action": "schedule"})],
            cwd=str(sb.proxy_dir), env=sb.env(run_body=True),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.time() + 20
            while proc.poll() is None and time.time() < deadline:
                for f in sb._state_listing():
                    samples.append((f["name"], self._is_full_json(f["text"])))
                time.sleep(0.01)
        finally:
            proc.wait(timeout=30)
        bad = [s for s in samples if not s[1]]
        intent_samples = [s for s in samples
                          if re.search(r'"(requested_at|target_unit|schema_version)"', s[0] or "")
                          or re.search(r"intent", s[0] or "", re.I)]
        self.assertTrue(intent_samples,
                        f"未采到 intent 形状的记录（仅 {len(samples)} 个普通 state 样本），"
                        "无法证明并发读完整 JSON")
        self.assertFalse(bad, f"并发读出现半截 intent：{bad[:5]}")

    @staticmethod
    def _is_full_json(text: str) -> bool:
        try:
            json.loads(text)
            return True
        except (json.JSONDecodeError, TypeError):
            return False

    def test_p1b_success_clears_intent_and_audits(self) -> None:
        sb = self.sandbox()
        sb.install_unit()
        out = sb.run_driver({"action": "schedule"}, run_body=True)
        self.assertEqual(out["rc"], 0, f"驱动失败：{out['stderr'][-1500:]}")
        intents = sb.intent_files()
        left = [i for i in intents if i["data"].get("stage") not in ("done", "cleared")
                and not i["data"].get("finished_at")]
        violations = []
        if not intents:
            violations.append("没有 intent 记录，无法证明成功后被清除/标记完成")
        if left:
            violations.append(f"成功后仍残留未完成 intent：{[i['file']['name'] for i in left]}")
        audit = [f for f in sb._state_listing()
                 if _re.search(r"audit|journal|cleared|history", f["name"] + f["text"], re.I)]
        if not audit:
            violations.append("无清除审计条目（谁/何时/清除哪条 intent）")
        self.assertFalse(violations, "P1-b intent 生命周期不完整：\n" + "\n".join(violations))

    def test_p1c_interrupted_intent_visible_after_reload(self) -> None:
        sb = self.sandbox()
        sb.install_unit()
        killed = sb.run_driver_killed({"action": "schedule"}, after=0.8)
        self.assertTrue(killed["marker"], "未触发 systemd-run，无法模拟中途被杀")
        self.assertTrue(killed["killed"], "driver 未被杀（夹具问题）")
        out = sb.run_driver({"action": "reload"})
        self.assertEqual(out["rc"], 0, f"重载失败：{out['stderr'][-1500:]}")
        blob = self._status_blob(out)
        intents = sb.intent_files()
        violations = []
        if not intents:
            violations.append(
                "被中断的运行没有留下 intent（state 文件="
                + repr([f["name"] for f in sb._state_listing()]) + "）")
        if not _re.search(r"未完成|人工确认|人工检查|incomplete|pending", blob, re.I):
            violations.append("重载后 status/日志没有「上次操作未完成，请人工确认」提示")
        if not _re.search(r"systemd|unit|fnmedia", blob, re.I):
            violations.append("告警没有点名可执行检查项（unit/服务名）")
        for item in intents:
            data = item["data"]
            for key in ("target_unit", "target_path"):
                val = str(data.get(key) or "")
                if val and val not in blob:
                    violations.append(f"告警未输出可读 {key}={val}")
            exp = data.get("expected")
            if exp in EXPECTED_HINTS and not _re.search(EXPECTED_HINTS[exp], blob, re.I):
                violations.append(f"告警未由 expected={exp} 派生可执行检查项")
        self.assertFalse(violations, "P1-c 中断后不可见：\n" + "\n".join(violations))

    def test_p1d_normal_start_does_not_false_alarm(self) -> None:
        sb = self.sandbox()
        out = sb.run_driver({"action": "status", "paths": ["/v/api/ext/status"]})
        self.assertEqual(out["rc"], 0, f"驱动失败：{out['stderr'][-1500:]}")
        blob = self._status_blob(out)
        self.assertFalse(_re.search(r"未完成|人工确认|incomplete|pending", blob, re.I),
                         f"P1-d 正常启动误报未完成：{blob[-1200:]}")

    def test_p1_scope_isolation_stale_intent_no_alarm(self) -> None:
        sb = self.sandbox()
        (sb.repo / "state" / "intent.json").write_text(json.dumps({
            "action": "uninstall", "target_unit": "other.service",
            "target_path": "/opt/other", "requested_at": "2026-01-01T00:00:00Z",
            "actor": "qa", "expected": "install_path_intact"}), encoding="utf-8")
        out = sb.run_driver({"action": "status", "paths": ["/v/api/ext/status"]})
        blob = self._status_blob(out)
        self.assertFalse(_re.search(r"未完成|人工确认", blob, re.I),
                         f"P1 陈旧无关 intent 让正常启动误告警：{blob[-1200:]}")

    def test_p1_field_minimization_and_expected_enum(self) -> None:
        sb = self.sandbox()
        sb.install_unit()
        sb.run_driver({"action": "schedule"}, run_body=True)
        intents = sb.intent_files()
        violations = []
        if not intents:
            violations.append("无 intent 记录，无法校验字段最小化与 expected 枚举")
        for item in intents:
            data = item["data"]
            extra = set(data) - INTENT_FIELDS - INTENT_OPTIONAL
            if extra:
                violations.append(f"intent 出现未允许字段 {sorted(extra)}：{item['file']['name']}")
            if "expected" not in data:
                violations.append(f"intent 缺 expected：{item['file']['name']}")
            elif data["expected"] not in EXPECTED_ENUM:
                violations.append(f"expected 不是受控枚举：{data['expected']!r}")
            if SECRET_RX.search(json.dumps(data, ensure_ascii=False)):
                violations.append(f"intent 含 secret/签名模式：{item['file']['name']}")
        self.assertFalse(violations, "P1 字段最小化/expected 不满足：\n" + "\n".join(violations))

    def test_p1_intent_location_not_tmpfs(self) -> None:
        sb = self.sandbox()
        sb.install_unit()
        sb.run_driver({"action": "schedule"}, run_body=True)
        intents = sb.intent_files()
        violations = []
        if not intents:
            violations.append("无 intent 记录，无法校验落盘位置")
        state_root = os.path.realpath(sb.repo / "state")
        forbidden = [os.path.realpath(sb.sock), "/run", "/tmp", "/dev/shm"]
        aux_dev: dict[str, int] = {}
        for probe in ("/dev/shm", "/run", str(sb.sock)):
            try:
                aux_dev[probe] = os.stat(probe).st_dev
            except OSError:
                continue
        for item in intents:
            try:
                dev = os.stat(item["file"]["path"]).st_dev
            except OSError:
                continue
            same = [p for p, d in aux_dev.items() if d == dev]
            if same:
                violations.append(f"intent 与 tmpfs 同 st_dev（辅助判据）：{same}")
        for item in intents:
            real = os.path.realpath(item["file"]["path"])
            if not real.startswith(state_root + os.sep):
                violations.append(f"intent 不在 state 根下：{real} state_root={state_root}")
            for bad in forbidden:
                if real == bad or real.startswith(bad.rstrip("/") + os.sep):
                    violations.append(f"intent 落在 tmpfs 路径 {bad}：{real}")
        impl = [r for r in _INDEX.strings
                if _re.search(r"intent", r["value"], re.I)
                and _re.search(r"/tmp|gettempdir|TemporaryDirectory", r["value"])]
        for r in impl:
            violations.append(f"{r['file']}:{r['line']} intent 路径使用临时目录：{r['value'][:120]}")
        self.assertFalse(violations, "P1 intent 位置不安全：\n" + "\n".join(violations))

    def test_p1_expected_unknown_degrades_safely(self) -> None:
        sb = self.sandbox()
        (sb.repo / "state" / "intent.json").write_text(json.dumps({
            "action": "takeover_disable", "target_unit": "fnmedia-ext.service",
            "target_path": str(sb.repo), "requested_at": "2026-01-01T00:00:00Z",
            "actor": "qa", "expected": "totally_unknown_enum"}), encoding="utf-8")
        out = sb.run_driver({"action": "status", "paths": ["/v/api/ext/status"]})
        self.assertEqual(out["rc"], 0, f"未知 expected 让服务异常：{out['stderr'][-1200:]}")
        blob = self._status_blob(out)
        self.assertTrue(_re.search(r"人工检查|人工确认", blob, re.I)
                        and "fnmedia-ext.service" in blob,
                        f"未知 expected 未退化为「请人工检查」并点名目标：{blob[-1200:]}")


# --------------------------------------------------------------------------- P2 dry-run


class DryRunEquivalenceTests(_Case):
    def _preview(self, sb: _Sandbox) -> dict:
        out = sb.run_driver({"action": "preview"})
        self.assertEqual(out["rc"], 0, f"预览驱动失败：{out['stderr'][-1500:]}")
        payload = out["payload"] or {}
        found = []
        for d in payload.get("detail", []):
            try:
                body = json.loads(d.get("text") or "{}")
            except json.JSONDecodeError:
                continue
            if not isinstance(body, dict):
                continue
            flat = json.dumps(body, ensure_ascii=False)
            if re.search(r'"(unit|service_name|target_unit|target_path|repo|path)"', flat):
                found.append({"path": d["path"], "status": d["status"], "body": body})
        return {"candidates": payload.get("candidates", []), "found": found,
                "raw": payload.get("detail", [])}

    def test_p2a_preview_returns_derived_target(self) -> None:
        sb = self.sandbox(service_name="fnmedia-qa-svc")
        prev = self._preview(sb)
        violations = []
        if not prev["found"]:
            violations.append(
                "没有可预演/确认端点返回目标（候选=" + repr(prev["candidates"]) + "）；"
                "「缺少可预演目标」本身即缺陷")
        else:
            blob = json.dumps(prev["found"], ensure_ascii=False)
            if "fnmedia-qa-svc" not in blob:
                violations.append(f"预览未体现 FNM_SERVICE_NAME=fnmedia-qa-svc：{blob[:600]}")
            if "fnmedia-ext.service" in blob and "fnmedia-qa-svc" not in blob:
                violations.append(f"预览仍是默认 fnmedia-ext.service：{blob[:600]}")
        self.assertFalse(violations, "P2-a 预览目标不成立：\n" + "\n".join(violations))

    def test_p2b_preview_path_equals_repo_root(self) -> None:
        sb = self.sandbox(service_name="fnmedia-qa-svc")
        prev = self._preview(sb)
        violations = []
        if not prev["found"]:
            violations.append("无预览端点，无法证明安装路径等于实际 repo 根")
        else:
            hits = [d for d in prev["found"]
                    if f'"target_path"' in json.dumps(d["body"]) or '"repo"' in json.dumps(d["body"])]
            if not hits:
                violations.append(f"预览未返回安装路径：{json.dumps(prev['found'], ensure_ascii=False)[:600]}")
            blob = json.dumps(hits, ensure_ascii=False)
            real = str(sb.repo)
            if real not in blob and os.path.realpath(real) not in blob:
                violations.append(f"预览路径 != 沙盒 repo 根 {real}：{blob[:600]}")
        self.assertFalse(violations, "P2-b 预览路径不真实：\n" + "\n".join(violations))

    def test_p2c_dryrun_equals_execute(self) -> None:
        sb = self.sandbox(service_name="fnmedia-qa-svc")
        sb.install_unit()
        prev = self._preview(sb)
        out = sb.run_driver({"action": "schedule"}, run_body=True)
        self.assertEqual(out["rc"], 0, f"执行驱动失败：{out['stderr'][-1500:]}")
        runs = [r for r in sb.records() if r.get("bin") == "systemd-run"]
        violations = []
        if not prev["found"]:
            violations.append("无预览端点：dry-run == execute 不成立")
        if not runs:
            violations.append("未观察到真实 systemd-run，无法比对执行目标")
        if prev["found"] and runs:
            argv = runs[0]["argv"]
            unit = argv[argv.index("--unit") + 1] if "--unit" in argv else ""
            body = json.dumps(prev["found"], ensure_ascii=False)
            if unit and unit not in body:
                violations.append(f"预览不含实际 unit 名 {unit!r}：{body[:600]}")
            if "fnmedia-qa-svc" not in unit:
                violations.append(f"实际执行 unit 未含 qa-svc 派生：{unit!r}")
            prev_unit = re.search(r'"(?:unit|service_name|target_unit)"\s*:\s*"([^"]+)"', body)
            if prev_unit and prev_unit.group(1) != unit:
                violations.append(f"预览 unit={prev_unit.group(1)!r} != 执行 unit={unit!r}")
            prev_paths = re.findall(r'"(?:target_path|repo|path)"\s*:\s*"([^"]+)"', body)
            real_repo = os.path.realpath(str(sb.repo))
            if prev_paths:
                if not any(os.path.realpath(q) == real_repo for q in prev_paths):
                    violations.append(f"预览路径与执行 repo 根不一致：{prev_paths[:3]} != {real_repo}")
            else:
                violations.append("预览未返回安装路径，dry-run == execute 无法逐字比对")
            if "fnmedia-qa-svc" not in body:
                violations.append("预览目标未体现 FNM_SERVICE_NAME=fnmedia-qa-svc")
        self.assertFalse(violations, "P2-c dry-run 与 execute 不一致：\n" + "\n".join(violations))


# --------------------------------------------------------------------------- P3 socket


class SocketDirTests(_Case):
    def _imports(self, sb: _Sandbox) -> dict:
        out = sb.run_driver({"action": "imports"})
        return out

    def test_p3a_socket_paths_share_env_source(self) -> None:
        violations = []
        targets = [("proxy/fnmedia_authx.py", 26, "UPSTREAM"), ("proxy/fnmedia_authx.py", 27, "TARGET"),
                   ("proxy/supervise.py", 24, "TARGET"), ("proxy/supervise.py", 25, "UPSTREAM"),
                   ("proxy/supervise.py", 26, "STATE"), ("proxy/webui_gateway.py", 33, "/run/fnmedia-ext"),
                   ("proxy/app.py", 119, "UPSTREAM_SOCK"), ("proxy/app.py", 124, "SELF_SOCK")]
        for rel, line, label in targets:
            src = (PROXY.parent / rel).read_text(encoding="utf-8")
            seg = "\n".join(src.splitlines()[max(line - 3, 0):line + 1])
            if "FNM_SOCK_DIR" not in seg:
                violations.append(f"{rel}:{line} {label} 未同源 FNM_SOCK_DIR")
        self.assertFalse(violations, "P3-a socket 路径未同源：\n" + "\n".join(violations))

    def test_p3b_sock_dir_applied_to_all_modules(self) -> None:
        sb = self.sandbox()
        out = self._imports(sb)
        self.assertEqual(out["rc"], 0, f"导入失败：{out['stderr'][-1500:]}")
        mods = (out["payload"] or {}).get("modules") or {}
        want = str(sb.sock)
        violations = []
        for mod, vals in mods.items():
            for name, value in vals.items():
                if "SOCK_NAME" in name:
                    continue
                if not str(value).startswith(want):
                    violations.append(f"{mod}.{name}={value!r} 不在 FNM_SOCK_DIR={want}")
        self.assertFalse(violations, "P3-b FNM_SOCK_DIR 未生效：\n" + "\n".join(violations))

    def test_p3c_no_bare_run_literal(self) -> None:
        allow = {("proxy/webui_gateway.py", "/run/fnmedia-tap")}
        bad = []
        for r in _INDEX.strings:
            val = r["value"]
            if "/run/fnmedia-ext" in val and (r["file"], val) not in allow:
                bad.append(f"{r['file']}:{r['line']} {r['func']}(): {val[:80]}")
        self.assertFalse(bad, "P3-c 仍有裸 /run/fnmedia-ext 字面量：\n" + "\n".join(bad))

    def test_p3d_unwritable_sock_dir_falls_back_with_warning(self) -> None:
        sb = self.sandbox(sock_dir_writable=False)
        out = self._imports(sb)
        self.assertEqual(out["rc"], 0,
                         f"只读 FNM_SOCK_DIR 导致服务起不来（应回退）：{out['stderr'][-1500:]}")
        mods = (out["payload"] or {}).get("modules") or {}
        data_root = str(sb.repo)
        violations = []
        if not _re.search(r"FNM_SOCK_DIR|socket.*fallback|回退", out["stderr"] + out["stdout"], re.I):
            violations.append("只读 FNM_SOCK_DIR 没有 warning 日志")
        for mod, vals in mods.items():
            for name, value in vals.items():
                if "SOCK_NAME" in name:
                    continue
                if not str(value).startswith(data_root):
                    violations.append(f"{mod}.{name}={value!r} 未回退到数据目录 {data_root}")
        self.assertFalse(violations, "P3-d 只读兜底不成立：\n" + "\n".join(violations))


# --------------------------------------------------------------------------- P1 生命周期补充

EXPECTED_HINTS = {
    "service_disabled": r"systemd|disable|unit|服务",
    "install_path_intact": r"目录|路径|path|存在",
    "rollback_image_id": r"镜像|rollback|回滚|image",
}


class IntentLifecycleTests(_Case):
    """⑥⑦⑧⑨⑩⑪⑫⑬：映射表/版本兼容/锁死防护/原子替换/一 key 一文件/文件名净化/精确清除。"""

    @staticmethod
    def _hash_file(path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    @staticmethod
    def _dict_str(node: ast.AST | None) -> dict[str, str] | None:
        if not isinstance(node, ast.Dict):
            return None
        out: dict[str, str] = {}
        for k, v in zip(node.keys, node.values):
            if not (isinstance(k, ast.Constant) and isinstance(k.value, str)):
                return None
            if not (isinstance(v, ast.Constant) and isinstance(v.value, str)):
                return None
            out[k.value] = v.value
        return out

    @staticmethod
    def _str_values(node: ast.AST | None) -> set[str] | None:
        if isinstance(node, (ast.Set, ast.List, ast.Tuple)):
            out: set[str] = set()
            for el in node.elts:
                if not (isinstance(el, ast.Constant) and isinstance(el.value, str)):
                    return None
                out.add(el.value)
            return out
        return None

    @staticmethod
    def _assignments() -> list[tuple[str, str, ast.AST]]:
        rows: list[tuple[str, str, ast.AST]] = []
        for rel in ("proxy/app.py", "proxy/updater.py"):
            path = PROXY.parent / rel
            if not path.is_file():
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Assign):
                    for tgt in node.targets:
                        if isinstance(tgt, ast.Name):
                            rows.append((rel, tgt.id, node.value))
                elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                    rows.append((rel, node.target.id, node.value))
        return rows

    def test_p1_action_expected_mapping_exhaustive(self) -> None:
        """⑥⑧：单一映射表 + 与 ACTION 键集合相等（不手抄清单）。"""
        mapping: list[tuple[str, str, dict[str, str]]] = []
        actions: list[tuple[str, str, set[str]]] = []
        for rel, name, node in self._assignments():
            table = self._dict_str(node)
            if table and len(table) >= 2 and set(table.values()) <= EXPECTED_ENUM:
                mapping.append((rel, name, table))
            coll = self._str_values(node)
            if coll and re.match(r"^_?ACTIONS?$|^ACTION_[A-Z_]+$|^Action$", name) \
                    and not (set(coll) & EXPECTED_ENUM):
                actions.append((rel, name, coll))
        violations: list[str] = []
        if not mapping:
            violations.append("全树没有 action→expected 映射常量（⑥ 单一显式映射表缺失）")
        elif len(mapping) > 1:
            violations.append(f"映射表不唯一（疑似分散条件拼装）：{[m[1] for m in mapping]}")
        if not actions:
            violations.append("全树没有 ACTION 枚举/常量（⑧ 集合相等不可证，穷尽性缺依据）")
        else:
            act: set[str] = set()
            for _rel, name, coll in actions:
                act |= coll
            if mapping:
                table = mapping[0][2]
                if set(table) != act:
                    violations.append(
                        f"ACTION 键 != 映射表键：ACTION 有而表无 {sorted(act - set(table))}；"
                        f"表有而 ACTION 无 {sorted(set(table) - act)}")
                if table.get("uninstall") == "rollback_image_id":
                    violations.append("越界组合 uninstall+rollback_image_id 未被拒")
                if table.get("upgrade") == "service_disabled":
                    violations.append("越界组合 upgrade+service_disabled 未被拒")
            else:
                violations.append(f"ACTION 存在 {sorted(act)} 但无 expected 映射表")
        self.assertFalse(violations, "⑥⑧ action→expected 映射不成立：\n" + "\n".join(violations))

    def test_p1_schema_version_forward_compat(self) -> None:
        """⑦：含 schema_version；高版本拒绝自动处置；缺版本按最低版本+提示。"""
        sb = self.sandbox()
        rec = {"schema_version": 999, "action": "takeover_disable",
               "target_unit": "fnmedia-ext.service", "target_path": str(sb.repo),
               "requested_at": "2026-01-01T00:00:00Z", "actor": "qa",
               "expected": "service_disabled"}
        future = sb.repo / "state" / "intent-future.json"
        future.write_text(json.dumps(rec), encoding="utf-8")
        before = self._hash_file(future)
        out = sb.run_driver({"action": "reload"})
        blob = self._status_blob(out)
        violations: list[str] = []
        writer = [r for r in _INDEX.strings
                  if r["value"] in ("schema_version", "requested_at", "target_unit")]
        if not writer:
            violations.append("全树无 intent 写入字段（schema_version/requested_at/target_unit 命中 0）")
        if not future.exists():
            violations.append("高版本 intent 被自动清除（应保留原文）")
        elif self._hash_file(future) != before:
            violations.append("高版本 intent 被自动改写（应保留原文、仅提示）")
        if not re.search(r"schema[_ ]?version|版本", blob, re.I):
            violations.append("读取端未对更高 schema_version 给人工提示/拒绝自动处置")
        legacy = sb.repo / "state" / "intent-legacy.json"
        legacy.write_text(json.dumps({k: v for k, v in rec.items() if k != "schema_version"}),
                          encoding="utf-8")
        lbefore = self._hash_file(legacy)
        out2 = sb.run_driver({"action": "reload"})
        blob2 = self._status_blob(out2)
        if not legacy.exists() or self._hash_file(legacy) != lbefore:
            violations.append("缺 schema_version 的旧记录被静默丢弃/改写")
        if not re.search(r"schema[_ ]?version|版本|legacy|旧记录", blob2, re.I):
            violations.append("缺 schema_version 未记「按最低版本处理」提示")
        self.assertFalse(violations, "⑦ schema_version 前向兼容不成立：\n" + "\n".join(violations))

    def test_p1_pending_intent_requires_confirm(self) -> None:
        """⑨：存在未完成 intent 时新发起不得静默执行；取消保留、确认才继续。"""
        sb = self.sandbox(service_name="fnmedia-ext")
        sb.install_unit()
        pending = sb.repo / "state" / "intent-pending.json"
        pending.write_text(json.dumps({
            "action": "takeover_disable", "target_unit": "fnmedia-ext.service",
            "target_path": str(sb.repo), "requested_at": "2026-01-01T00:00:00Z",
            "actor": "qa", "expected": "service_disabled"}), encoding="utf-8")
        before = self._hash_file(pending)
        routes = sb.run_driver({"action": "routes"})
        names = [r["path"] for r in ((routes["payload"] or {}).get("routes") or [])]
        entry = [p for p in names
                 if re.search(r"(intent|confirm)", p, re.I)
                 or (re.search(r"(takeover|update|uninstall)", p, re.I)
                     and re.search(r"(cancel|ack|resume)", p, re.I))]
        out = sb.run_driver({"action": "schedule"}, run_body=True)
        blob = self._status_blob(out)
        disables = sb.disables()
        violations: list[str] = []
        if not entry:
            violations.append(f"无确认/取消入口（共 {len(names)} 条路由，无 confirm/cancel/intent 端点）")
        if disables:
            violations.append(f"未确认即执行：disable 调用 {len(disables)} 次（应 0 次，先展示再确认）")
        if not re.search(r"未完成|人工|确认|pending|intent", blob, re.I):
            violations.append("重复发起未展示既有未完成 intent")
        if not pending.exists():
            violations.append("旧 intent 被静默清除（取消路径应原样保留）")
        elif self._hash_file(pending) != before:
            violations.append("未确认却改写了旧 intent（应保留原样）")
        self.assertFalse(violations, "⑨ 未完成 intent 锁死防护不成立：\n" + "\n".join(violations))

    def test_p1_old_to_new_single_atomic_replace(self) -> None:
        """⑩：确认后 tmp+os.replace 一步覆盖；不得 clear+write。"""
        sb = self.sandbox(service_name="fnmedia-ext")
        sb.install_unit()
        old = sb.repo / "state" / "intent-same.json"
        old.write_text(json.dumps({
            "action": "takeover_disable", "target_unit": "fnmedia-ext.service",
            "target_path": str(sb.repo), "requested_at": "2026-01-01T00:00:00Z",
            "actor": "qa", "expected": "service_disabled"}), encoding="utf-8")
        before = self._hash_file(old)
        out = sb.run_driver({"action": "schedule"}, run_body=True)
        violations: list[str] = []
        if not [r for r in _INDEX.strings if r["value"] == "requested_at"]:
            violations.append("无 intent 写入实现（requested_at 命中 0），无旧→新替换路径")
        disables = sb.disables()
        if disables and old.exists() and self._hash_file(old) == before:
            violations.append(
                f"执行了 {len(disables)} 次 disable，但旧记录未经确认/原子替换（未读取 pending）")
        if not old.exists():
            violations.append("旧记录消失且未看到新记录（疑似先清后写/空窗）")
        impl = [txt for txt in _INDEX._src.values() if "requested_at" in "\n".join(txt)]
        if not impl:
            violations.append("无任何源码写入 requested_at 字段（替换语义不可证）")
        self.assertFalse(violations, "⑩ 旧→新原子替换不成立：\n" + "\n".join(violations))

    def test_p1_one_key_one_file(self) -> None:
        """⑪：不同 (action,target) 各自一文件；同 key 才替换。"""
        sb = self.sandbox()
        a = sb.repo / "state" / "intent-a.json"
        b = sb.repo / "state" / "intent-b.json"
        a.write_text(json.dumps({"action": "uninstall", "target_unit": "a.service",
                                 "target_path": "/opt/a", "requested_at": "2026-01-01T00:00:00Z",
                                 "actor": "qa", "expected": "install_path_intact"}),
                     encoding="utf-8")
        b.write_text(json.dumps({"action": "upgrade", "target_unit": "b.service",
                                 "target_path": "/opt/b", "requested_at": "2026-01-01T00:00:00Z",
                                 "actor": "qa", "expected": "rollback_image_id"}),
                     encoding="utf-8")
        violations: list[str] = []
        if not (a.exists() and b.exists()):
            violations.append("夹具无法建立两条独立记录")
        single = [r for r in _INDEX.strings if re.search(r"intent\.json|pending\.json$", r["value"])]
        if single:
            violations.append(f"出现单一全局 intent 文件名：{[(r['file'], r['line']) for r in single[:3]]}")
        writer = [r for r in _INDEX.strings if r["value"] in ("requested_at", "target_unit")]
        if not writer:
            violations.append("无按 (action,target) 派生文件名的写入实现（写入字段命中 0）")
        out = sb.run_driver({"action": "status"})
        blob = self._status_blob(out)
        if not re.search(r"a\.service|b\.service", blob):
            violations.append("状态端点未分别暴露两条 key 的独立告警（无 key 维度读取）")
        self.assertFalse(violations, "⑪ 一 key 一文件不成立：\n" + "\n".join(violations))

    def test_p1_filename_hash_and_traversal(self) -> None:
        """⑫：文件名由 key 稳定哈希派生；key 含 ../、绝对路径、超长时状态根外零写入。"""
        sb = self.sandbox(service_name="fnmedia-ext")
        sb.install_unit()
        root_before = sorted(str(p.relative_to(sb.root)) for p in sb.root.rglob("*"))
        out = sb.run_driver({"action": "schedule"}, run_body=True)
        root_after = sorted(str(p.relative_to(sb.root)) for p in sb.root.rglob("*"))
        violations: list[str] = []
        impl = [rel for rel, lines in _INDEX._src.items()
                if "hashlib" in "\n".join(lines) and "requested_at" in "\n".join(lines)]
        if not impl:
            violations.append("无「hash(key) 派生文件名」实现（hashlib+intent 字段同文件命中 0）")
        outside = [p for p in root_after if p not in root_before and not p.startswith("repo/state/")]
        outside = [p for p in outside
                   if not p.startswith(("run/", "fakebin/", "data/", "home/", "tmp/"))
                   and p not in ("run", "fakebin", "data", "home", "tmp")]
        if outside:
            violations.append(f"状态根外出现新写入：{outside[:5]}")
        inject = [p for p in [r["path"] for r in ((sb.run_driver({"action": "routes"})["payload"] or {})
                                                  .get("routes") or [])]
                  if re.search(r"(confirm|preview|intent)", p, re.I)]
        if not inject:
            violations.append("无接受 target/key 注入的入口，穿越用例不可注入（缺 preview/confirm）")
        if not re.search(r"\.\./|绝对路径|traversal|sanitize", out["stderr"], re.I) and not impl:
            violations.append("无穿越/净化处理痕迹")
        self.assertFalse(violations, "⑫ 文件名净化不成立：\n" + "\n".join(violations))

    def test_p1_clear_exact_hash_and_readable_warning(self) -> None:
        """⑬：清除按同 hash 派生、无通配删除；无关文件零扰动；告警含可读 unit/path。"""
        sb = self.sandbox(service_name="fnmedia-ext")
        sb.install_unit()
        unrelated = sb.repo / "state" / "unrelated.json"
        unrelated.write_text('{"hello": "world"}', encoding="utf-8")
        uh = self._hash_file(unrelated)
        um = unrelated.stat().st_mtime_ns
        pending = sb.repo / "state" / "intent-x.json"
        pending.write_text(json.dumps({
            "action": "takeover_disable", "target_unit": "fnmedia-ext.service",
            "target_path": str(sb.repo), "requested_at": "2026-01-01T00:00:00Z",
            "actor": "qa", "expected": "service_disabled"}), encoding="utf-8")
        killed = sb.run_driver_killed({"action": "schedule"}, after=0.8)
        self.assertTrue(killed["marker"], "未触发 systemd-run，无法取得中断窗口")
        out = sb.run_driver({"action": "reload"})
        blob = self._status_blob(out)
        violations: list[str] = []
        if not unrelated.exists() or self._hash_file(unrelated) != uh \
                or unrelated.stat().st_mtime_ns != um:
            violations.append("无关 state 文件被扰动（sha256/mtime_ns 变化）")
        clear_impl = [rel for rel, lines in _INDEX._src.items()
                      if re.search(r"(unlink|remove|rmtree|glob\()", "\n".join(lines))
                      and "requested_at" in "\n".join(lines)]
        if not clear_impl:
            violations.append("无清除实现（删除路径未与 hash 派生同源；无确认清除动作）")
        hits = [rel for rel, lines in _INDEX._src.items()
                if re.search(r"glob\(\s*[\"'][^\"']*\*[^\"']*[\"']", "\n".join(lines))
                and "requested_at" in "\n".join(lines)]
        if hits:
            violations.append(f"清除路径含通配删除：{hits[:3]}")
        for key, val in (("target_unit", "fnmedia-ext.service"), ("target_path", str(sb.repo))):
            if val not in blob:
                violations.append(f"告警/日志未输出可读 {key}={val}")
        self.assertFalse(violations, "⑬ 精确清除/可读告警不成立：\n" + "\n".join(violations))


if __name__ == "__main__":
    unittest.main(verbosity=2)
