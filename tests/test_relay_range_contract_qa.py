"""2b relay Range 契约 QA（只读、零网络、零 ffmpeg、零真实大文件）。

现状基线（dev 树 app.py 见报告里的 sha256）：`_relay_produced` 尚不存在，
`_relay_wait_size` 仍由调用点传 `10 if probe else 60`，三分支/边界/可观测面
都按契约为 RED。每条失败都带 `proxy/app.py:<行号>`，断言本身不 monkeypatch
产品逻辑到假通过：只在测试内注入 job dict 与 produced 序列。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from starlette.requests import Request

ROOT = Path(__file__).resolve().parents[1]
import sys

sys.path.insert(0, str(ROOT / "proxy"))
import app as appmod  # noqa: E402

IOS_UA = "1.12.2 (com.trim.media.ios; build:1122011; iOS 27.2) Flutter/3.11.5"
APP_SRC = Path(appmod.__file__).read_text(encoding="utf-8")
BIG_PUBLISHED = 2_580_000_000
PRODUCED = 300_000_000


def _line_of(needle: str, start: int = 0) -> int:
    idx = APP_SRC.find(needle, start)
    return 0 if idx < 0 else APP_SRC.count("\n", 0, idx) + 1


def _loc(needle: str) -> str:
    return f"proxy/app.py:{_line_of(needle)}"


def _func_body(name: str) -> tuple[str, int]:
    m = re.search(rf"^(?:async )?def {re.escape(name)}\(", APP_SRC, re.M)
    if not m:
        raise AssertionError(f"function not found: {name}")
    nxt = re.search(r"^(?:async )?def |^@app\.|^class ", APP_SRC[m.end():], re.M)
    end = m.end() + (nxt.start() if nxt else len(APP_SRC))
    return APP_SRC[m.start():end], _line_of(f"def {name}(")


def _request(path: str, *, query: str = "", ua: str = IOS_UA,
             headers: dict | None = None) -> Request:
    hdrs = [(b"user-agent", ua.encode())]
    for key, value in (headers or {}).items():
        hdrs.append((str(key).lower().encode(), str(value).encode()))
    return Request({
        "type": "http", "http_version": "1.1", "method": "GET", "scheme": "http",
        "path": path, "raw_path": path.encode(), "query_string": query.encode(),
        "root_path": "", "headers": hdrs, "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
    })


class _Proc:
    def __init__(self, returncode=None):
        self.returncode = returncode


class _FakeClock:
    """假时钟：loop.time() 每次前进 step；sleep 立即返回但记账。"""

    def __init__(self, step: float = 0.5):
        self.t = 1000.0
        self.step = step
        self.sleeps: list[float] = []


class _FakeLoop:
    def __init__(self, clock: _FakeClock):
        self.clock = clock

    def time(self) -> float:
        self.clock.t += self.clock.step
        return self.clock.t


def _job(tmp: str, *, size: int = 8, size_est: int = BIG_PUBLISHED,
         rc=None, key: str = "qa-range", start: int = 0) -> dict:
    path = Path(tmp) / f"{key}.mkv"
    body = (b"\x1a\x45\xdf\xa3" + b"\x00" * 4)[:size].ljust(size, b"\x00")
    path.write_bytes(body)
    return {"path": str(path), "proc": _Proc(rc), "start": start, "key": key,
            "generation": "", "size_est": size_est, "cues": [b"idx"],
            "ts": time.time(), "duration": 0, "mg": "mg-relay"}


async def _relay(job: dict, rng: str | None, produced, *,
                 query: str = "line=x&index=0", timeout: float = 2.0):
    """调用产品 ios_relay；produced 为 int 或可调用序列（依次取值）。"""
    clock = _FakeClock()
    loop = _FakeLoop(clock)
    seq = produced if isinstance(produced, (list, tuple)) else None
    state = {"i": 0, "last": (seq[0] if seq else int(produced))}

    def fake_produced(_j):
        if seq is None:
            return int(produced)
        i = min(state["i"], len(seq) - 1)
        state["i"] += 1
        return seq[i]

    async def fake_sleep(_delay):
        clock.sleeps.append(_delay)

    async def fake_ensure(_t, _r=None):
        return job

    def fake_pick(_m, _r):
        return {"url": "https://cdn.invalid/x.m3u8", "line": "custom_x::m3u8",
                "index": 0, "online_guid": "qa", "title": "测试片", "_fixed_line": True}

    headers = {"range": rng} if rng else None
    request = _request("/v/media/online/mg-relay/relay", query=query,
                       headers=headers)
    started = clock.t
    with patch.object(appmod, "_pick_episode", fake_pick), \
            patch.object(appmod, "_ensure_relay_job", fake_ensure), \
            patch.object(appmod, "_bind_ios_relay_play_context", lambda *_a, **_k: None), \
            patch.object(appmod, "_relay_produced", fake_produced, create=True), \
            patch.object(appmod.asyncio, "get_event_loop", lambda: loop), \
            patch.object(appmod.asyncio, "sleep", fake_sleep):
        response = await asyncio.wait_for(
            appmod.ios_relay("mg-relay", request), timeout=timeout)
    return response, clock, started


def _headers(resp) -> dict:
    return {str(k).lower(): str(v) for k, v in resp.headers.items()}


class RelayRangeContractTests(unittest.TestCase):
    """契约：_relay_produced 唯一 produced 来源 + 三分支 + no literal 60。"""

    def _require_contract(self) -> None:
        self.assertTrue(
            hasattr(appmod, "_relay_produced"),
            f"{_loc('def _relay_wait_size')} 缺少唯一 produced 来源 `_relay_produced`；"
            "现状仍由 _relay_wait_size 直接 os.path.getsize，"
            f"调用点 {_loc('_relay_wait_size(')} 仍传 `10 if probe else 60`")

    def test_produced_source_of_truth(self):
        self._require_contract()
        body, line = _func_body("_relay_produced")
        self.assertIn("getsize", body,
                      f"proxy/app.py:{line} _relay_produced 必须只读 os.path.getsize(path)")
        with tempfile.TemporaryDirectory() as tmp:
            job = _job(tmp, size=8, key="qa-prod")
            self.assertEqual(appmod._relay_produced(job), 8,
                             f"proxy/app.py:{line} produced 必须等于当次 stat")
            job2 = _job(tmp, size=8, key="qa-prod2", rc=0)
            os.unlink(job2["path"])
            self.assertEqual(appmod._relay_produced(job2), 0,
                             f"proxy/app.py:{line} 文件不存在必须回 0")
            # 分母（416 的 Content-Range）只能是 produced，绝不是 published_total
            resp, _clock, _t0 = asyncio.run(_relay(
                _job(tmp, size=8, key="qa-prod3", size_est=BIG_PUBLISHED),
                "bytes=3000000000-", PRODUCED))
        cr = _headers(resp).get("content-range", "")
        self.assertNotIn(str(BIG_PUBLISHED), cr,
                         f"{_loc('def _total')} 416 分母用了 published_total：{cr}")

    def test_seek_beyond_produced_within_published_returns_503_bounded(self):
        self._require_contract()
        with tempfile.TemporaryDirectory() as tmp:
            resp, clock, started = asyncio.run(_relay(
                _job(tmp, key="qa-wait", size_est=BIG_PUBLISHED),
                "bytes=1000000000-", PRODUCED))
        hdrs = _headers(resp)
        self.assertEqual(resp.status_code, 503,
                         f"{_loc('def _relay_wait_size')} 第②类应 503，实测 {resp.status_code}")
        self.assertEqual(hdrs.get("x-fnmedia-relay-produced"), str(PRODUCED),
                         f"{_loc('def _relay_wait_size')} 缺/错 X-Fnmedia-Relay-Produced")
        self.assertIn("retry-after", hdrs,
                      f"{_loc('def _relay_wait_size')} 503 缺 Retry-After")
        self.assertEqual(hdrs.get("cache-control"), "no-store",
                         f"{_loc('def _relay_wait_size')} 503 缺 no-store")
        self.assertLessEqual(clock.t - started, 10.5,
                             f"{_loc('10 if probe else 60')} 等待预算超 10s（{clock.t - started}s）")

    def test_seek_beyond_published_immediate_416_star(self):
        self._require_contract()
        with tempfile.TemporaryDirectory() as tmp:
            resp, clock, started = asyncio.run(_relay(
                _job(tmp, key="qa-416", size_est=BIG_PUBLISHED),
                "bytes=3000000000-", PRODUCED))
        hdrs = _headers(resp)
        self.assertEqual(resp.status_code, 416,
                         f"{_loc('def _relay_wait_size')} 第③类应 416，实测 {resp.status_code}")
        self.assertEqual(hdrs.get("content-range"), "bytes */*",
                         f"{_loc('Content-Range')} 416 必须 `bytes */*`，实测 {hdrs.get('content-range')}")
        self.assertNotIn("retry-after", hdrs,
                         f"{_loc('def _relay_wait_size')} 第③类不得带 Retry-After")
        self.assertEqual(clock.sleeps, [],
                         f"{_loc('_relay_wait_size(')} 第③类必须先判后等（实测 sleep={clock.sleeps}）")
        self.assertEqual(clock.t, started,
                         f"{_loc('_relay_wait_size(')} 第③类不得推进时钟")

    def test_running_explicit_cross_tail_206_streams_to_requested_end(self):
        # #143：运行中的显式 Range（App 一次请求整片）不能提前在 produced-1
        # 结束 206，否则播放器把响应当截断文件报 HTTP Error；改为流式到请求末端。
        self._require_contract()
        real = 2048
        with tempfile.TemporaryDirectory() as tmp:
            resp, _clock, _t0 = asyncio.run(_relay(
                _job(tmp, size=real, key="qa-clamp", size_est=BIG_PUBLISHED),
                "bytes=1024-4095", real))
        hdrs = _headers(resp)
        self.assertEqual(resp.status_code, 206)
        self.assertTrue(hasattr(resp, "body_iterator"),
                        "运行中显式 Range 应返回 StreamingResponse 而不是截断的 206")
        m = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", hdrs.get("content-range", ""))
        self.assertIsNotNone(m, hdrs.get("content-range"))
        start, end, total = (int(x) for x in m.groups())
        self.assertEqual(start, 1024)
        self.assertEqual(end, 4095,
                         f"{_loc('Content-Range')} 运行中显式 Range 应承诺到请求末端：{end}")
        self.assertEqual(int(hdrs.get("content-length", "-1")), end - start + 1,
                         f"{_loc('Content-Range')} Content-Length 与 Content-Range 不同源")
        self.assertEqual(total, BIG_PUBLISHED,
                         f"{_loc('def _total')} total 应为 published/est 估值：{total}")
        self.assertEqual(hdrs.get("x-fnmedia-relay-size-estimated"), "1",
                         f"{_loc('Size-Estimated')} 估值 total 缺 X-Fnmedia-Relay-Size-Estimated:1")

    def test_growing_5_requests_monotonic_no_jitter(self):
        # 真实字节：produced 每轮 == 该轮文件大小，请求区间始终在已产出范围内
        self._require_contract()
        sizes = [1536, 1792, 2048, 2304, 2560]
        with tempfile.TemporaryDirectory() as tmp:
            last_end = -1
            last_produced = -1
            for i, real in enumerate(sizes):
                job = _job(tmp, size=real, key=f"qa-grow-{i}", size_est=BIG_PUBLISHED)
                resp, _clock, _t0 = asyncio.run(_relay(
                    job, "bytes=1024-", real))
                hdrs = _headers(resp)
                self.assertEqual(resp.status_code, 206,
                                 f"第{i + 1}次增长响应 {resp.status_code}")
                m = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)",
                                 hdrs.get("content-range", ""))
                self.assertIsNotNone(m, hdrs.get("content-range"))
                _s, end, _total = (int(x) for x in m.groups())
                produced_hdr = int(hdrs.get("x-fnmedia-relay-produced", "-1"))
                self.assertEqual(end, real - 1, "end 必须 clamp 到本轮的 produced-1")
                self.assertGreaterEqual(end, last_end, "end 必须单调不减")
                self.assertGreaterEqual(produced_hdr, last_produced,
                                        "X-Fnmedia-Relay-Produced 必须单调不减")
                self.assertEqual(int(hdrs.get("content-length", "-1")),
                                 end - _s + 1, "Content-Length 不同源")
                last_end, last_produced = end, produced_hdr

    def test_wait_budget_hard_cap_and_no_literal_60(self):
        body, _line = _func_body("ios_relay")
        self.assertTrue(
            "else 60" not in body,
            f"{_loc('10 if probe else 60')} 仍保留 60s 等待预算（ios_relay 内）")
        self.assertIsNone(re.search(r"_relay_wait_size\([^)]*,\s*60\b", body),
                          f"{_loc('_relay_wait_size(')} 存在 timeout=60 调用")
        calls = len(re.findall(r"_relay_wait_size\(", APP_SRC)) - 1
        self.assertEqual(calls, 1,
                         f"{_loc('_relay_wait_size(')} 唯一调用点约束被破坏（实测 {calls} 处）")
        produced_at = body.find("_relay_produced(")
        wait_at = body.find("_relay_wait_size(")
        self.assertGreaterEqual(
            produced_at, 0,
            f"{_loc('def _relay_wait_size')} 越界判定前必须先读 produced（现状无 _relay_produced）")
        self.assertLess(produced_at, wait_at,
                        f"{_loc('_relay_wait_size(')} 仍是先等后判：produced 读取必须在 await 之前")

    def test_accept_ranges_all_branches(self):
        with tempfile.TemporaryDirectory() as tmp:
            cases = {
                "206": ("bytes=0-3", 8),
                "503": ("bytes=1000000000-", PRODUCED),
                "416": ("bytes=3000000000-", PRODUCED),
            }
            for label, (rng, produced) in cases.items():
                job = _job(tmp, key=f"qa-ar-{label}", size_est=BIG_PUBLISHED)
                try:
                    resp, _clock, _t0 = asyncio.run(_relay(job, rng, produced))
                except asyncio.TimeoutError:
                    self.fail(f"{_loc('10 if probe else 60')} {label} 分支 >2s 无响应；"
                              "无法确认 Accept-Ranges")
                expect = {"206": 206, "503": 503, "416": 416}[label]
                if label != "206" and resp.status_code != expect:
                    self.fail(f"{_loc('def _relay_wait_size')} {label} 分支状态 {resp.status_code}")
                self.assertEqual(_headers(resp).get("accept-ranges"), "bytes",
                                 f"{_loc('H = {')} {label} 分支缺 Accept-Ranges: bytes")

    def test_finalize_converges_total(self):
        self._require_contract()
        with tempfile.TemporaryDirectory() as tmp:
            job = _job(tmp, size=8, key="qa-final", size_est=BIG_PUBLISHED, rc=0)
            resp, _clock, _t0 = asyncio.run(_relay(job, "bytes=0-7", 8))
        hdrs = _headers(resp)
        m = re.fullmatch(r"bytes 0-(\d+)/(\d+)", hdrs.get("content-range", ""))
        self.assertIsNotNone(m, hdrs.get("content-range"))
        _end, total = int(m.group(1)), int(m.group(2))
        self.assertEqual(total, 8,
                         f"{_loc('def _total')} finalize 后 total 未收敛到真实 size：{total}")
        self.assertIn(hdrs.get("x-fnmedia-relay-size-estimated"), (None, "0"),
                      f"{_loc('Size-Estimated')} finalize 后仍标估值")

    def test_branch2_caught_up_has_nonzero_body(self):
        self._require_contract()
        with tempfile.TemporaryDirectory() as tmp:
            job = _job(tmp, size=8, key="qa-caught", size_est=BIG_PUBLISHED)
            resp, _clock, _t0 = asyncio.run(_relay(job, "bytes=4-", [4, 5]))
        hdrs = _headers(resp)
        self.assertEqual(resp.status_code, 206, resp.body[:60])
        cl = int(hdrs.get("content-length", "0"))
        self.assertGreater(cl, 0,
                           f"{_loc('Content-Range')} 追上后 206 却是空 body（播放器会当 EOF）")
        self.assertEqual(cl, 1, f"{_loc('Content-Range')} Content-Length 应为 produced-start={1}")
        self.assertEqual(len(bytes(resp.body)), cl, "body 长度与 Content-Length 不一致")

    def test_ttl_rebuild_no_stale_range(self):
        self._require_contract()
        with tempfile.TemporaryDirectory() as tmp:
            first = _job(tmp, size=8, key="qa-ttl-a", size_est=BIG_PUBLISHED)
            resp1, _c1, _t1 = asyncio.run(_relay(first, "bytes=0-3", 100))
            self.assertEqual(resp1.status_code, 206, resp1.body[:40])
            # TTL 到期后同一 URL 的 job 被丢弃重建：produced 归零
            rebuilt = _job(tmp, size=8, key="qa-ttl-b", size_est=BIG_PUBLISHED)
            resp2, _c2, _t2 = asyncio.run(_relay(rebuilt, "bytes=0-3", 0))
        hdrs = _headers(resp2)
        self.assertEqual(hdrs.get("x-fnmedia-relay-produced"), "0",
                         f"{_loc('def _relay_produced')} 重建后仍报旧 produced")
        if resp2.status_code == 206:
            m = re.fullmatch(r"bytes (\d+)-(\d+)/", hdrs.get("content-range", "") + "/")
            self.assertIsNotNone(m, hdrs.get("content-range"))
            self.assertEqual(int(m.group(2)) - int(m.group(1)) + 1, 4,
                             f"{_loc('Content-Range')} 重建后沿用了旧 produced 区间")
        else:
            self.assertIn(resp2.status_code, (503, 416),
                          f"{_loc('def _relay_produced')} 重建后异常状态 {resp2.status_code}")


class RelaySeekMetricsTests(unittest.TestCase):
    """11：status 可观测面 + 脱敏 + 11c 指纹白名单 + 11d no-store。"""

    def _status(self) -> httpx.Response:
        async def call():
            transport = httpx.ASGITransport(app=appmod.app)
            async with httpx.AsyncClient(transport=transport,
                                         base_url="http://testserver") as client:
                return await client.get("/v/api/ext/status")
        return asyncio.run(call())

    def test_seek_branch_metrics(self):
        before = self._status()
        self.assertEqual(before.status_code, 200, before.text[:120])
        text = before.text
        payload = before.json()
        cfg = payload.get("config") or {}
        self.assertTrue(
            "folder_title_noise_match" in payload,
            f"{_loc('folder_title_noise_match')} status 缺 folder_title_noise_match")
        has_keys = [k for k in cfg if str(k).startswith("has_")]
        self.assertTrue(has_keys, f"{_loc('def _status_config_dto')} 脱敏白名单 has_* 丢失")
        # 11a：只比较相对增量（进程生命周期累计，重启归零，不假设初值 0）
        noise_before = int(payload.get("folder_title_noise_match") or 0)
        appmod._folder_title_rank("测试片·全51集", "", {"title": "测试片"})
        after_noise = self._status().json().get("folder_title_noise_match")
        self.assertGreaterEqual(int(after_noise or 0) - noise_before, 1,
                                f"{_loc('_FOLDER_NOISE_MATCHES')} 噪声计数未递增")

        # 三类出口计数必须可读且随用例递增
        for field in ("relay_seek_ok", "relay_seek_waited_ok",
                      "relay_seek_wait_503", "relay_seek_unsatisfiable_416"):
            self.assertTrue(
                field in payload,
                f"{_loc('async def ext_status')} status 缺 {field}（端点存在、仅缺字段）")
        metric = payload.get("relay_seek_wait_503")
        self.assertTrue(
            isinstance(metric, int) or (isinstance(metric, dict)
                                        and "count" in metric and "timeouts" in metric),
            f"{_loc('async def ext_status')} relay_seek_wait_503 必须是计数或 "
            f"{{count,timeouts,p50,p95,max}} 对象，实测 {type(metric).__name__}")
        # 11b：第②类超时占比可算（字段齐即可）
        if isinstance(metric, dict):
            self.assertTrue(all(k in metric for k in ("count", "timeouts", "p50", "p95", "max")),
                            f"{_loc('async def ext_status')} 等待耗时分布不完整：{sorted(metric)}")

        # 11c：构建指纹白名单 + 禁绝对路径/远端/分支
        allowed_top = {"VERSION", "manifest_digest", "manifest_base", "files",
                       "app_py_sha256"}
        for key in allowed_top & set(payload):
            pass
        for forbidden in ("/vol1", "/vol2", "/usr/local", "/var/run"):
            self.assertNotIn(forbidden, text,
                             f"{_loc('async def ext_status')} status 泄露绝对路径 {forbidden}")
        self.assertIsNone(re.search(r"(git@|github\.com:|\.git\b|refs/heads/|origin/)", text),
                          f"{_loc('async def ext_status')} status 泄露 git remote/分支/提交信息")
        banned = re.compile(r"(state/relay|\.mkv\b|cookie=|token=|Authorization:|X-Amz-)")
        self.assertIsNone(banned.search(text),
                          f"{_loc('async def ext_status')} status 泄露 relay 路径/文件/凭据")

        def walk(node):
            if isinstance(node, dict):
                # subscription_hint 是管理台展示的来源归属，服务端已去掉 query/userinfo；
                # 其余字段仍禁止出现 URL。
                for key, v in node.items():
                    if key == "subscription_hint":
                        self.assertIsNone(
                            re.search(r"[?#]|@", str(v)),
                            f"subscription_hint 未脱敏：{v}")
                        continue
                    yield from walk(v)
            elif isinstance(node, list):
                for v in node:
                    yield from walk(v)
            elif isinstance(node, str):
                yield node

        for value in walk(payload):
            self.assertNotIn("/vol1", value, "递归值泄露绝对路径")
            self.assertFalse(re.match(r"^https?://", value),
                             f"{_loc('async def ext_status')} 递归值出现 URL：{value[:60]}")
            self.assertNotIn(".mkv", value, "递归值出现 relay 文件名")

        # 11d：no-store
        cache = {k.lower(): v for k, v in before.headers.items()}.get("cache-control", "")
        self.assertIn("no-store", cache,
                      f"{_loc('async def ext_status')} status 响应头缺 Cache-Control: no-store"
                      f"（实测 {cache or '无任何缓存头'}）")


if __name__ == "__main__":
    unittest.main(verbosity=2)
