"""批次 2a 契约 QA（relay 链接可解析 / iOS seek / 标题噪声 / store 合并 / 收纳 / D5-D6）。

只读、零真实网络、零真实 ffmpeg：store 用临时目录隔离，relay 用假 job，
所有 HTTP 在进程内直接调用 handler。RED 的用例给出 proxy/app.py 的当前行号。
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import re
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from starlette.requests import Request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "proxy"))

import app as appmod  # noqa: E402
import store as storemod  # noqa: E402

_HAS_HONGGUO_DEPLOY = importlib.util.find_spec("hongguo_deploy") is not None

APP_SRC = Path(appmod.__file__).read_text(encoding="utf-8")
IOS_UA = "1.12.2 (com.trim.media.ios; build:1122011; iOS 27.2) Flutter/3.11.5"
ANDROID_UA = "Dalvik/2.1.0 (Linux; U; Android 13; Pixel 7) okhttp/4.9.0"
GUID = "relay-folder-contract-og"
META = {"guid": GUID, "title": "测试片", "year": "2026", "type_name": "电视剧"}


def _line_of(needle: str, start: int = 0) -> int:
    idx = APP_SRC.find(needle, start)
    return 0 if idx < 0 else APP_SRC.count("\n", 0, idx) + 1


def _loc(needle: str) -> str:
    return f"proxy/app.py:{_line_of(needle)}"


STORE_SRC = Path(storemod.__file__).read_text(encoding="utf-8")


def _loc_store(needle: str) -> str:
    idx = STORE_SRC.find(needle)
    return f"proxy/store.py:{0 if idx < 0 else STORE_SRC.count(chr(10), 0, idx) + 1}"


def _func_body(name: str) -> tuple[str, int]:
    """取函数源码片段与起行（只按顶格 def/@app 切分，够定位用）。"""
    m = re.search(rf"^(?:async )?def {re.escape(name)}\(", APP_SRC, re.M)
    if not m:
        raise AssertionError(f"function not found: {name}")
    nxt = re.search(r"^(?:async )?def |^@app\.|^class ", APP_SRC[m.end():], re.M)
    end = m.end() + (nxt.start() if nxt else len(APP_SRC))
    return APP_SRC[m.start():end], _line_of(f"def {name}(")


def _request(path: str, *, query: str = "", ua: str = IOS_UA,
             headers: dict | None = None, method: str = "GET") -> Request:
    hdrs = [(b"user-agent", ua.encode())]
    for key, value in (headers or {}).items():
        hdrs.append((str(key).lower().encode(), str(value).encode()))
    return Request({
        "type": "http", "http_version": "1.1", "method": method, "scheme": "http",
        "path": path, "raw_path": path.encode(), "query_string": query.encode(),
        "root_path": "", "headers": hdrs, "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
    })


def _post_request(path: str, body: dict, *, ua: str = IOS_UA) -> Request:
    payload = json.dumps(body).encode()
    state = {"sent": False}

    async def receive():
        if not state["sent"]:
            state["sent"] = True
            return {"type": "http.request", "body": payload, "more_body": False}
        return {"type": "http.disconnect"}

    scope = _request(path, ua=ua, method="POST").scope
    return Request(scope, receive)


def _target() -> dict:
    return {"url": "https://cms.invalid/show/index.m3u8", "line": "custom_abc::m3u8",
            "index": 0, "online_guid": GUID, "title": "测试片", "kind": "title"}


def _lines(sid: str, marker: str = "01") -> dict:
    return {f"{sid}::m3u8": [{"title": f"第{marker}集", "direct": True,
                              "url": f"https://{sid}.invalid/{marker}.m3u8"}]}


class _Proc:
    def __init__(self, returncode=None):
        self.returncode = returncode


def _relay_job(tmp: str, *, size: int = 2048, size_est: int = 10_000_000,
               key: str = "qa-relay-key", rc=None) -> dict:
    path = Path(tmp) / f"{key}.mkv"
    body = b"\x1a\x45\xdf\xa3" + b"\x2a" * max(0, size - 4)
    path.write_bytes(body[:size].ljust(size, b"\x00"))
    return {"path": str(path), "proc": _Proc(rc), "start": 0, "key": key,
            "generation": "", "size_est": size_est, "cues": [], "ts": time.time(),
            "duration": 0}


@contextmanager
def _isolated_store():
    with tempfile.TemporaryDirectory(prefix="fnmedia-relayqa-") as temp:
        with patch.object(storemod, "_STATE", Path(temp) / "titles.json"):
            st = storemod.Store()
            st._closing = True
            with patch.object(st, "_ensure_writer", lambda: None), \
                    patch.object(appmod, "store", st), \
                    patch.object(appmod.history, "get", lambda *_a, **_k: None), \
                    patch.object(appmod.history, "latest_episode_record",
                                 lambda *_a, **_k: None):
                try:
                    yield st
                finally:
                    st.close()


def _mint(path: str) -> tuple[str, str]:
    """从 play_link 里取出 (mg, query)，模拟客户端立即取流。"""
    m = re.search(r"/v/media/online/([^/]+)/relay\?(.*)$", path)
    return (m.group(1), m.group(2)) if m else ("", "")


async def _get_relay(mg: str, query: str, job: dict, target: dict | None,
                     *, ua: str = IOS_UA, headers: dict | None = None,
                     real_pick: bool = False):
    """real_pick=True 走产品真实 _pick_episode，只把 media 解析表打进 store 桩。"""
    async def fake_ensure(_t, _r=None):
        return job

    def fake_pick(m, _r):
        return target if (target is not None and m == mg) else None

    ctx = [
        patch.object(appmod, "_ensure_relay_job", fake_ensure),
        patch.object(appmod, "_bind_ios_relay_play_context", lambda *_a, **_k: None),
    ]
    if real_pick:
        ctx += [
            patch.object(appmod.store, "resolve_media_guid",
                         lambda m: target if m == "mg-media" else None),
            patch.object(appmod, "_fixed_media_target", lambda *_a, **_k: None),
        ]
    else:
        ctx.append(patch.object(appmod, "_pick_episode", fake_pick))
    with ctx[0], ctx[1], ctx[2]:
        request = _request(f"/v/media/online/{mg}/relay", query=query,
                           ua=ua, headers=headers)
        return await appmod.ios_relay(mg, request)


class LinkResolvabilityTests(unittest.TestCase):
    """要求 1：下发的每个 play_link 必须能立即解析；解析不到 target 不得下发。"""

    def test_media_guid_relay_link_serves_bytes(self):
        minted = appmod._stream_play_link(_target(), "mg-media", _request("/x"))
        mg, query = _mint(minted)
        self.assertEqual(mg, "mg-media", f"铸造形态异常: {minted}")
        with tempfile.TemporaryDirectory() as tmp:
            job = _relay_job(tmp, key="qa-link-ok")
            resp = asyncio.run(_get_relay(
                mg, query + "&g=", job, _target(),
                headers={"range": "bytes=0-1"}))
            self.assertEqual(resp.status_code, 206, f"{_loc('def _stream_play_link')} 铸造的链接不可取流")
            self.assertTrue(resp.body.startswith(b"\x1aE"), resp.body[:8])

    def test_stream_list_item_guid_minted_link_is_unresolvable(self):
        """stream/list 的 play_link 身份：iOS 必须用 media 级 guid，且同一 UA 立即 206。"""
        item_guid = "fnmedia-line-item:qa-card"
        media_guid = "mg-media"
        sl = {"video_streams": [{"media_guid": media_guid}]}
        with patch.object(appmod, "_fixed_media_target", lambda *_a, **_k: None):
            derived = appmod._stream_link_media_guid(
                item_guid, sl, _request("/x"), None)
        loc = _loc("def _stream_link_media_guid")
        self.assertEqual(
            derived, media_guid,
            f"{loc} stream/list 对 iOS 未把入参 guid 归一到 media guid（得到 {derived!r}）；"
            "play_link 会立刻解析失败")
        minted = appmod._stream_play_link(_target(), derived, _request("/x"))
        mg, query = _mint(minted)
        with tempfile.TemporaryDirectory() as tmp:
            job = _relay_job(tmp, key="qa-link-item")
            resp = asyncio.run(_get_relay(
                mg, query, job, _target(), real_pick=True,
                headers={"range": "bytes=0-1"}))
        self.assertEqual(
            resp.status_code, 206,
            f"{loc} 下发的 play_link 同一 UA 立即取流得到 {resp.status_code}；要求 206")

    def test_minting_without_target_must_not_emit_link(self):
        """解析不到 target 时不得下发链接；调用方应收到 4xx/可读原因。"""
        for bad in (None, {}):
            try:
                link = appmod._stream_play_link(bad, "mg-x", _request("/x"))
            except Exception as exc:  # noqa: BLE001
                self.fail(
                    f"{_loc('def _stream_play_link')} 解析不到 target（{bad!r}）时抛 "
                    f"{type(exc).__name__}: {exc}；要求显式 4xx/可读原因，至少返回空串，"
                    "不得让调用方 500")
            self.assertEqual(
                link, "",
                f"{_loc('def _stream_play_link')} 解析不到 target 仍下发 {link!r}；"
                "要求：只允许 4xx + 可读原因，不得下发链接")


    def test_play_play_unresolvable_returns_client_error(self):
        async def fake_forward(_request):
            return appmod.JSONResponse(
                {"code": -2, "msg": "Auth Failed"}, status_code=200)

        req = _post_request("/v/api/v1/play/play", {"media_guid": "mg-unknown"})
        with patch.object(appmod.store, "resolve_media_guid", lambda _m: None), \
                patch.object(appmod, "_fixed_media_target", lambda *_a, **_k: None), \
                patch.object(appmod, "forward_upstream", fake_forward):
            resp = asyncio.run(appmod.play_play(req))
        self.assertGreaterEqual(
            resp.status_code, 400,
            f"{_loc('if not base_target:')} play/play 解析不到 target 时透传上游，"
            f"实测 {resp.status_code} {bytes(resp.body)[:60]!r}；要求 4xx + 可读原因")
        self.assertIn(b"reason", bytes(resp.body).lower())


class RelaySeekTests(unittest.TestCase):
    """要求 2：超出已产出区域的 seek 要快、不挂 60s；不声称完整总长。"""

    def test_seek_beyond_produced_region_returns_fast_error(self):
        async def scenario(job):
            return await asyncio.wait_for(
                _get_relay("mg-seek", "line=x&index=0", job, _target(),
                           headers={"range": "bytes=1000000-"}),
                timeout=2.0)

        with tempfile.TemporaryDirectory() as tmp:
            job = _relay_job(tmp, size=2048, key="qa-seek-beyond")
            started = time.monotonic()
            try:
                resp = asyncio.run(scenario(job))
            except asyncio.TimeoutError:
                self.fail(
                    f"{_loc('_relay_wait_size(')} 超出已产出区（请求 1000000，文件 2048）"
                    f" 阻塞 >2s 未返回；要求立即 4xx（416 或带 Retry-After）")
            elapsed = time.monotonic() - started
            status = resp.status_code
            retry = {k.lower(): v for k, v in resp.headers.items()}.get("retry-after")
            self.assertTrue(
                status in (400, 404, 409, 416) or (status == 503 and retry),
                f"{_loc('媒体尚未生成到请求位置')} 超区 seek 返回 "
                f"{status}（{elapsed*1000:.0f}ms，Retry-After={retry}）；要求 4xx 或不挂起")
            self.assertLess(elapsed, 1.5, f"超区 seek 耗时 {elapsed:.2f}s")

    def test_content_range_must_not_claim_complete_total(self):
        with tempfile.TemporaryDirectory() as tmp:
            job = _relay_job(tmp, size=2048, size_est=10_000_000, key="qa-est")
            job["cues"] = [b"idx"]
            resp = asyncio.run(_get_relay(
                "mg-est", "line=x&index=0", job, _target(),
                headers={"range": "bytes=0-1023"}))
        self.assertEqual(resp.status_code, 206, resp.body[:60])
        hdrs = {k.lower(): v for k, v in resp.headers.items()}
        content_range = hdrs.get("content-range", "")
        m = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", content_range)
        self.assertIsNotNone(m, content_range)
        start, end, total = (int(x) for x in m.groups())
        actual = 2048
        self.assertLessEqual(end, actual - 1, f"Content-Range {content_range} 含未产出字节")
        self.assertGreater(total, actual, "本用例要求 total 为估值，才能验证标记")
        self.assertEqual(
            hdrs.get("x-fnmedia-relay-size-estimated"), "1",
            f"{_loc('File-Size')} 响应把估值当完整总长 "
            f"（Content-Range={content_range}）却缺少 X-Fnmedia-Relay-Size-Estimated:1")

    def test_range_inside_produced_bytes_is_served(self):
        with tempfile.TemporaryDirectory() as tmp:
            job = _relay_job(tmp, size=2048, size_est=2048, key="qa-inside")
            job["cues"] = [b"idx"]
            resp = asyncio.run(_get_relay(
                "mg-inside", "line=x&index=0", job, _target(),
                headers={"range": "bytes=0-1023"}))
        self.assertEqual(resp.status_code, 206)
        self.assertEqual(len(resp.body), 1024)
        self.assertTrue(resp.body.startswith(b"\x1aE"))


class FolderTitleNoiseTests(unittest.TestCase):
    """要求 3：标题噪声只让匹配变好，不得把真名剥成有效变体。"""

    def _rank(self, title: str, brief_title: str, year: str = "") -> int:
        return appmod._folder_title_rank(
            title, year, {"title": brief_title, "year": year})

    def test_suffix_episode_count_noise_ranks_zero(self):
        self.assertEqual(self._rank("一道划痕，满城风雨 ·全51集", "一道划痕，满城风雨", "2026"),
                         0, f"{_loc('def _folder_strip_noise_suffix')} 未剥离 ·全51集")

    def test_prefix_and_suffix_noise_ranks_zero(self):
        self.assertEqual(self._rank("【在线】一道划痕，满城风雨·已完结", "一道划痕，满城风雨", "2026"),
                         0, f"{_loc('def _folder_title_variants')} 未同时剥离【在线】与·已完结")

    def test_clean_title_still_ranks_zero(self):
        self.assertEqual(self._rank("一道划痕，满城风雨", "一道划痕，满城风雨", "2026"), 0)

    def test_real_bracket_name_is_not_stripped(self):
        variants = appmod._folder_title_variants("【斗罗大陆】")
        self.assertNotIn(
            "斗罗大陆", variants,
            f"{_loc('_FOLDER_NOISE_TAGS')} 把真名【斗罗大陆】剥成有效变体 {variants}")
        alone = appmod._folder_title_variants("已完结")
        self.assertNotIn("", alone,
                         f"{_loc('def _folder_strip_noise_suffix')} 把「已完结」剥成空串变体")
        self.assertNotEqual(self._rank("已完结", "测试片", "2026"), 0,
                            f"{_loc('def _folder_title_rank')} 纯噪声名匹配了无关片名")

    def test_variant_compare_never_makes_match_worse(self):
        # 原串本身能匹配；任何剥离若有副作用也不得让结果变差（仍是 0）。
        self.assertEqual(self._rank("测试片·已完结", "测试片·已完结", "2026"), 0,
                         f"{_loc('def _folder_title_rank')} 变体比较把原本可匹配的组合变坏")


class StoreMergeContractTests(unittest.TestCase):
    """要求 4：provisional 只增不减在 store 锁内；complete 清理带审计；同代不复活 disabled。"""

    def test_provisional_concurrent_writers_keep_both_lines(self):
        with _isolated_store() as st:
            barrier = threading.Barrier(2)
            errors: list[BaseException] = []

            def writer(sid: str) -> None:
                try:
                    barrier.wait(timeout=5)
                    st.merge_source_results(
                        GUID, "hash-concurrent", "provisional", 3, dict(META),
                        {sid: {"status": "success_rows", "lines": _lines(sid)}},
                        reason=f"w-{sid}")
                except BaseException as exc:  # noqa: BLE001
                    errors.append(exc)

            threads = [threading.Thread(target=writer, args=(sid,))
                       for sid in ("alpha", "beta")]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)
            self.assertFalse(errors, errors)
            lines = (st.get_title_by_guid(GUID) or {}).get("lines") or {}
            missing = [f"{sid}::m3u8" for sid in ("alpha", "beta") if f"{sid}::m3u8" not in lines]
            self.assertFalse(
                missing,
                f"{_loc_store('with self._lock:')} 真并发下丢线 {missing}；"
                "要求 provisional 合并必须在 store 锁内只增不减")

    def test_complete_success_empty_clears_and_reports_removed(self):
        with _isolated_store() as st:
            st.merge_source_results(
                GUID, "hash-c0", "complete", 0, dict(META),
                {"alpha": {"status": "success_rows", "lines": _lines("alpha")},
                 "beta": {"status": "success_rows", "lines": _lines("beta")}},
                reason="seed")
            result = st.merge_source_results(
                GUID, "hash-c1", "complete", 1, dict(META),
                {"alpha": {"status": "success_empty"}}, reason="qa-empty")
            lines = (st.get_title_by_guid(GUID) or {}).get("lines") or {}
            self.assertNotIn("alpha::m3u8", lines, "complete 的 success_empty 未清本源线")
            self.assertIn("beta::m3u8", lines, "complete 的 success_empty 误删其它源")
            for field in ("before", "after", "removed", "reason"):
                self.assertIn(
                    field, result,
                    f"{_loc_store('def _folder_result')} 合并结果缺 {field!r}（要求带 before/after/removed/reason；"
                    f"当前只有日志 {_loc_store('def _folder_log')} 有）。实际键={sorted(result)}")

    def test_same_generation_does_not_resurrect_disabled(self):
        with _isolated_store() as st:
            st.merge_source_results(
                GUID, "hash-r0", "complete", 0, dict(META),
                {"alpha": {"status": "success_rows", "lines": _lines("alpha")}},
                reason="seed")
            st.merge_source_results(
                GUID, "hash-r1", "complete", 1, dict(META),
                {"alpha": {"status": "disabled"}}, reason="disable")
            after_disable = (st.get_title_by_guid(GUID) or {}).get("lines") or {}
            self.assertNotIn("alpha::m3u8", after_disable)
            st.merge_source_results(
                GUID, "hash-r1", "provisional", 1, dict(META),
                {"alpha": {"status": "success_rows", "lines": _lines("alpha", "09")}},
                reason="late-provisional")
            final = (st.get_title_by_guid(GUID) or {}).get("lines") or {}
            self.assertNotIn(
                "alpha::m3u8", final,
                f"{_loc_store('generation_complete')} "
                "同代 provisional 复活了已 disabled 的源")


class FolderCommitContractTests(unittest.TestCase):
    """D5/D6：快照契约与墓碑归属。"""

    def test_d5_commit_consumes_producer_sources(self):
        """D5：逐源结果必须来自 producer 的 sources/source_status，不再从展示快照找 "sources"。"""
        brief = {"title": "测试片", "year": "2026", "lines": _lines("custom_alpha")}
        sources = {"custom_alpha": {"id": "custom_alpha", "kind": "cms", "status": "success_rows"}}
        source_status = {"custom_alpha": "success_rows"}
        captured: dict = {}

        def fake_merge(*args, **kwargs):
            captured["source_results"] = kwargs.get("source_results")
            if captured["source_results"] is None and len(args) > 5:
                captured["source_results"] = args[5]
            return {"accepted": True}

        with _isolated_store() as st:
            with patch.object(st, "merge_source_results", side_effect=fake_merge), \
                    patch.object(appmod.config, "enabled_sources",
                                 lambda: [{"id": "custom_alpha"}]), \
                    patch.object(appmod, "_inherit_lib_identity", lambda *_a: None):
                appmod._commit_folder_generation(
                    GUID, "测试片", "2026", [brief],
                    sources=sources, source_status=source_status,
                    source_hash="hash-d5", phase="complete", revision=1,
                    reason="qa-d5")
        results = captured.get("source_results") or {}
        ok = [sid for sid, res in results.items()
              if res.get("status") == "success_rows" and res.get("lines")]
        wiring_progress = 'progress_out["sources"] =' in APP_SRC
        callers = APP_SRC.count('sources=progress.get("sources") or {}')
        loc_commit = _loc("def _commit_folder_generation")
        loc_progress = _loc('progress_out["sources"] =')
        loc_call = _loc('sources=progress.get("sources") or {}')
        self.assertTrue(
            ok and wiring_progress and callers >= 2,
            f"{loc_commit} 逐源结果未从 producer sources 透传：success_rows={ok}, "
            f"producer 写回={wiring_progress}（{loc_progress}）, "
            f"显式调用点={callers}（要求≥2，{loc_call}）")


    @unittest.skipUnless(_HAS_HONGGUO_DEPLOY, "红果内核仅完整构建")
    def test_d6_builtin_hongguo_display_line_not_tombstoned(self):
        """本格主体：内置红果展示行不被墓碑化。相位/状态拆两半支（同骨架，只差两处）：
        半支 A（原场景）= provisional + ``custom_dead: success_rows``（未 settled）
            → 一条线都不许被清：红果展示行在、custom_dead 的线也未被墓碑化；
        半支 B = complete + settled + ``custom_dead: disabled``
            → 展示行仍在、custom_dead 线按合法禁用清理。
        """
        hg_line = "红果短剧(Web容器)"
        dead_line = "custom_dead::m3u8"
        alias = appmod._folder_source_alias()
        hg_sid = alias.get(hg_line) or ""
        self.assertTrue(hg_sid, f"{_loc('def _folder_source_alias')} 别名表未把内置显示名映射到源 id")

        def _commit(phase, source_status):
            with _isolated_store() as st:
                st.merge_source_results(
                    GUID, "hash-d6-0", "complete", 0, dict(META),
                    {hg_line: {"status": "success_rows",
                               "lines": {hg_line: [{"title": "第01集", "direct": True,
                                                    "url": "https://hg.invalid/1.m3u8"}]}},
                     "custom_dead": {"status": "success_rows",
                                     "lines": {dead_line: [{"title": "第01集", "direct": True,
                                                            "url": "https://dead.invalid/1.m3u8"}]}}},
                    reason="seed")
                brief = {"title": "测试片", "year": "2026", "lines": _lines("custom_live")}
                sources = {"custom_live": {"id": "custom_live", "kind": "cms"}}
                with patch.object(appmod.config, "enabled_sources",
                                  lambda: [{"id": "custom_live"}, {"id": hg_sid}]), \
                        patch.object(appmod, "_inherit_lib_identity", lambda *_a: None):
                    appmod._commit_folder_generation(
                        GUID, "测试片", "2026", [brief],
                        sources=sources, source_status=source_status,
                        source_hash="hash-d6-1", phase=phase, revision=1,
                        reason="qa-d6")
                return (st.get_title_by_guid(GUID) or {}).get("lines") or {}

        # 半支 A（原场景）：未 settled 的 provisional，一条线都不许被清
        lines_a = _commit("provisional", {"custom_live": "success_rows"})
        self.assertIn(hg_line, lines_a,
                      f"{_loc('def _folder_source_alias')} provisional 下红果展示行被删；现存线={sorted(lines_a)}")
        self.assertIn(dead_line, lines_a,
                      f"{_loc('enabled_ids =')} provisional 且 custom_dead 未 settled 时其线被墓碑化；现存线={sorted(lines_a)}")
        # 半支 B：合法禁用（complete + settled disabled）→ 展示行仍在、custom_dead 被清
        lines_b = _commit("complete", {"custom_live": "success_rows", "custom_dead": "disabled"})
        self.assertIn(hg_line, lines_b,
                      f"{_loc('def _folder_source_alias')} complete 下红果展示行被删；现存线={sorted(lines_b)}")
        self.assertNotIn(dead_line, lines_b,
                         f"{_loc('enabled_ids =')} 确实被禁用的 custom_dead 线必须被清掉（防整体关闭墓碑骗绿）")


    def test_relay_has_watermark_and_eviction(self):
        for name in ("_RELAY_MAX_JOBS", "_RELAY_HARD_MAX_JOBS", "_RELAY_TTL", "_RELAY_FILE_TTL"):
            self.assertTrue(hasattr(appmod, name), f"缺少水位常量 {name}")
        body, _line = _func_body("_relay_cleanup")
        self.assertIn("_relay_drop", body, "缺少淘汰动作")
        spawn, _line2 = _func_body("_ensure_relay_job")
        self.assertIn("while len(_RELAY_JOBS) >= _RELAY_MAX_JOBS", spawn,
                      "缺少超水位淘汰循环")

    def test_relay_dir_honors_work_dir_override(self):
        line = _loc("_RELAY_DIR = os.path.join(")
        has_env = re.search(r"_RELAY_DIR\s*=\s*[^\n]*FNM_WORK_DIR", APP_SRC)
        self.assertTrue(
            bool(has_env),
            f"{line} state/relay 硬编码在安装位（__file__/state/relay），无 FNM_WORK_DIR 兜底；"
            "只读安装位下 os.makedirs 失败即整条 relay 不可用。要求：落 FNM_WORK_DIR 或可配置工作目录分支")


if __name__ == "__main__":
    unittest.main(verbosity=2)


# =====================================================================
# 契约层追加（m03371 / m03378）：枚举单源 / 不泄漏 / removed_detail 有界
# 现有 2a 用例一字未改，本节只追加。
# =====================================================================
import ast  # noqa: E402  （追加节自用；不影响既有用例）
import io  # noqa: E402
import tokenize  # noqa: E402

def _bulk_lines(sid: str, count: int) -> dict[str, list[dict]]:
    return {f"{sid}::ep{i:04d}.m3u8": [
        {"title": f"第{i}集", "direct": True, "url": f"https://{sid}.invalid/{i}.m3u8"}]
        for i in range(count)}


def _walk(obj, path="$"):
    """深遍历 JSON：产出 (key路径, key, value) 与字符串值。"""
    if isinstance(obj, dict):
        for key, value in obj.items():
            yield ("key", f"{path}.{key}", str(key), value)
            yield from _walk(value, f"{path}.{key}")
    elif isinstance(obj, (list, tuple)):
        for i, value in enumerate(obj):
            yield from _walk(value, f"{path}[{i}]")
    elif isinstance(obj, str):
        yield ("value", path, None, obj)


def _json_of(resp) -> object:
    body = bytes(getattr(resp, "body", b"") or b"")
    return json.loads(body.decode("utf-8"))


_CONTRACT_KEYS = {"status", "reason", "phase", "removed_detail",
                  "contradiction_sources", "source_status"}


def _is_contract_literal(node, parents, members) -> bool:
    """只把"状态/原因位置的裸字符串"判为契约字面量，避免误伤网络 error 文案。

    判据（任一）：直接参与 ast.Compare；是 dict 键 status/reason/phase/... 的值；
    是 status=/reason= 关键字实参；赋给名字含 status/reason 的目标；
    是 removed_detail 行字典里 reason/status 键的值。
    """
    par = parents.get(id(node))
    seen = 0
    while par is not None and seen < 4:
        if isinstance(par, ast.Compare):
            return True
        if isinstance(par, ast.Dict):
            for key, value in zip(par.keys, par.values):
                if value is node and isinstance(key, ast.Constant) \
                        and key.value in _CONTRACT_KEYS:
                    return True
            return False
        if isinstance(par, ast.keyword):
            return (par.arg in ("status", "reason", "phase")
                    and node in (par.value,))
        if isinstance(par, ast.Assign):
            for target in par.targets:
                name = ""
                if isinstance(target, ast.Name):
                    name = target.id
                elif isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name):
                    name = target.value.id
                if any(tok in name for tok in ("status", "reason", "phase")):
                    return True
            return False
        if isinstance(par, (ast.Return, ast.IfExp, ast.BoolOp, ast.Tuple, ast.List)):
            return False
        par = parents.get(id(par))
        seen += 1
    return False


class EnumSingleSourceContractTests(unittest.TestCase):
    """A1/A2：枚举字面量单源（store.py 严格；store.py 之外作用域化）。

    A1（store.py 内部，严格）：除两类定义处外，任何 `ast.Constant(str)` 等于成员
    字面量即违规——(1) 两组 `frozenset(...)` 的**元素**（AST 是 `Call.args[0].elts`，
    不是赋值节点的 `.elts`）；(2) 模块级 `STATUS_*` / `_SOURCE_STATUSES` 常量赋值的
    右值。
    A2（store.py 之外，作用域化）：只收 status 上下文——`ast.Compare` 一侧
    `Name|Attribute|Subscript` 末段为 `status` 的常量、`ast.Dict` 中 key 为
    `status|reason` 的值节点。排除 `proxy/_vendor/**` 与
    `proxy/assets/hongguo-resolver/**`：前者是第三方 vendored 库、后者是独立
    resolver 进程（自带一套上游协议语义），与扩展状态机不是同一契约域。
    """

    EXPECTED_REMOVE = {"disabled", "explicit_delete", "complete_success_empty"}
    EXPECTED_STATUS = {"success_rows", "success_empty", "degraded_empty",
                       "timeout", "error", "disabled"}
    ENUMS = {"STORE_REMOVE_REASONS": EXPECTED_REMOVE,
             "FOLDER_STATUS_VALUES": EXPECTED_STATUS}
    STORE_SKIP_PREFIX = ("proxy/_vendor/", "proxy/assets/hongguo-resolver/")

    @classmethod
    def _enum_consumer_files(cls):
        """A2 扫描域：`proxy/app.py` + 显式引用枚举常量的模块。

        不收 provider 模块（providers/panali/catvod/drpy/guard*/spiders 等）：
        它们源码里的 `{"status": "error"}` 是**上游协议字段**（如 panali 鉴权结果），
        与 folder 状态枚举不是同一契约域，收进来只会产生与 folder 语义无关的噪声红。
        `_vendor/**`（第三方 vendored 库）与 `assets/hongguo-resolver/**`（独立
        resolver 进程，自带协议）同样排除。判据：源码出现
        `FOLDER_STATUS_VALUES` / `STORE_REMOVE_REASONS` / `STATUS_*` /
        `REMOVE_REASON_*` 标识符。
        """
        import re
        root = ROOT / "proxy"
        pattern = re.compile(
            r"\b(FOLDER_STATUS_VALUES|STORE_REMOVE_REASONS|STATUS_[A-Z_]+|"
            r"REMOVE_REASON_[A-Z_]+)\b")
        out = []
        for path in sorted(root.rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            if "__pycache__" in path.parts:
                continue
            if rel.startswith(("proxy/_vendor/", "proxy/assets/hongguo-resolver/")):
                continue
            if rel == "proxy/app.py":
                out.append(path)
                continue
            if pattern.search(path.read_text(encoding="utf-8", errors="ignore")):
                out.append(path)
        return out

    @staticmethod
    def _files(skip_store: bool):
        root = ROOT / "proxy"
        out = []
        for path in sorted(root.rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            if "__pycache__" in path.parts:
                continue
            if rel.startswith(("proxy/_vendor/", "proxy/assets/hongguo-resolver/")):
                continue
            if skip_store and rel == "proxy/store.py":
                continue
            out.append(path)
        return out

    @classmethod
    def _enum_defs(cls):
        """返回 {name: (lineno, allowed_nodes, members)}，allowed 只含定义处节点。"""
        store = ROOT / "proxy" / "store.py"
        tree = ast.parse(store.read_text(encoding="utf-8"))
        found: dict[str, tuple[int, set, set]] = {}
        for node in tree.body:
            if not isinstance(node, ast.Assign):
                continue
            for target in node.targets:
                if not (isinstance(target, ast.Name) and target.id in cls.ENUMS):
                    continue
                call = node.value
                elts: list = []
                if (isinstance(call, ast.Call) and call.args
                        and isinstance(call.args[0], (ast.Set, ast.List, ast.Tuple))):
                    elts = list(call.args[0].elts)
                consts = {}
                for other in tree.body:
                    if (isinstance(other, ast.Assign) and len(other.targets) == 1
                            and isinstance(other.targets[0], ast.Name)
                            and isinstance(other.value, ast.Constant)):
                        consts[other.targets[0].id] = other.value.value
                values: set = set()
                for elt in elts:
                    if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                        values.add(elt.value)
                    elif isinstance(elt, ast.Name) and isinstance(
                            consts.get(elt.id), str):
                        values.add(consts[elt.id])
                found[target.id] = (
                    node.lineno,
                    {(e.lineno, e.col_offset) for e in elts
                     if isinstance(e, ast.Constant)},
                    values,
                )
        return found

    @classmethod
    def _store_allowed_nodes(cls, tree) -> set:
        """store.py 的合法字面量位置：frozenset 元素 + STATUS_* / _SOURCE_STATUSES 右值。"""
        allowed: set = set()
        for node in tree.body:
            if (isinstance(node, ast.Assign) and len(node.targets) == 1
                    and isinstance(node.targets[0], ast.Name)):
                name = node.targets[0].id
                if name.startswith("STATUS_") or name == "_SOURCE_STATUSES":
                    for sub in ast.walk(node.value):
                        if isinstance(sub, ast.Constant):
                            allowed.add((sub.lineno, sub.col_offset))
                call = node.value
                if (isinstance(call, ast.Call) and call.args
                        and isinstance(call.args[0], (ast.Set, ast.List, ast.Tuple))):
                    for elt in call.args[0].elts:
                        for sub in ast.walk(elt):
                            if isinstance(sub, ast.Constant):
                                allowed.add((sub.lineno, sub.col_offset))
        return allowed

    @staticmethod
    def _last_name(node) -> str:
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            return node.attr
        if isinstance(node, ast.Subscript):
            return EnumSingleSourceContractTests._last_name(node.value)
        return ""

    @classmethod
    def _status_context_constants(cls, tree, members):
        hits: list[ast.Constant] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Compare):
                ops = [node.left] + list(node.comparators)
                if any(cls._last_name(op).endswith("status") for op in ops):
                    for op in ops:
                        # `status in {"success_rows", ...}`：成员在 Set 元素里，
                        # 不是在 Compare 的操作数上，必须下钻一层。
                        for sub in ast.walk(op):
                            if (isinstance(sub, ast.Constant)
                                    and isinstance(sub.value, str)
                                    and sub.value in members):
                                hits.append(sub)
            elif isinstance(node, ast.Dict):
                for key, value in zip(node.keys, node.values):
                    if (isinstance(key, ast.Constant)
                            and key.value in ("status", "reason")
                            and isinstance(value, ast.Constant)
                            and isinstance(value.value, str)
                            and value.value in members):
                        hits.append(value)
        return hits

    def test_a1_store_literals_only_at_status_constants(self):
        """A1：store.py 内除模块级 STATUS_* 右值外零成员字面量（目标 0）。

        AST 坑 1：`FOLDER_STATUS_VALUES = frozenset({...})` 的元素在
        `Call.args[0].elts`（Set 节点），不是赋值节点的 `.elts` —— 按赋值节点取会
        算出"没有元素"的假 0。
        AST 坑 2：唯一定义处是模块级 `STATUS_* = "字面量"` 的右值；frozenset 必须
        由这些常量派生，不能自己再写一遍字面量。否则同一成员存在两份定义，
        后加的成员只出现在一处时会静默漏判（历史上按"任何 Constant"扫会得到 21 处
        假数，正是因为把 frozenset 里的定义也算了进去）。
        """
        store_path = ROOT / "proxy" / "store.py"
        tree = ast.parse(store_path.read_text(encoding="utf-8"))
        defs = self._enum_defs()
        missing = [name for name in self.ENUMS if name not in defs]
        self.assertFalse(
            missing,
            "proxy/store.py 缺少契约枚举定义 {}（要求模块级 "
            "STORE_REMOVE_REASONS / FOLDER_STATUS_VALUES = frozenset({{...}})）".format(
                missing))
        members: set = set()
        for _line, _nodes, vals in defs.values():
            members |= vals

        # 结构断言：frozenset 的 elts 必须全部是 Name（由 STATUS_* 派生）。
        element_names: list = []
        element_constants: list = []
        for node in tree.body:
            if not (isinstance(node, ast.Assign) and len(node.targets) == 1
                    and isinstance(node.targets[0], ast.Name)
                    and node.targets[0].id == "FOLDER_STATUS_VALUES"):
                continue
            call = node.value
            self.assertIsInstance(
                call, ast.Call,
                "契约破坏（A1）：FOLDER_STATUS_VALUES 不是 frozenset(...) 调用")
            self.assertTrue(
                call.args and isinstance(call.args[0], ast.Set),
                "契约破坏（A1）：FOLDER_STATUS_VALUES 不是 frozenset({{...}}) 字面集合")
            for elt in call.args[0].elts:
                if isinstance(elt, ast.Name):
                    element_names.append(elt.id)
                elif isinstance(elt, ast.Constant):
                    element_constants.append(f"store.py:{elt.lineno} {elt.value!r}")
        self.assertFalse(
            element_constants,
            "契约破坏（A1）：FOLDER_STATUS_VALUES 的元素必须是 ast.Name（由 STATUS_* "
            "常量派生），出现字面量 {} 即等于第二份定义；应改为 STATUS_* 常量".format(
                element_constants))
        self.assertTrue(
            element_names,
            "契约破坏（A1）：FOLDER_STATUS_VALUES 没有任何元素（解析路径见 "
            "Call.args[0].elts）")

        # 唯一定义处：模块级名字以 `STATUS_` 开头的赋值右值（含
        # STATUS_SUCCESS_*/STATUS_DISABLED/STATUS_REASON_* 等）；集合必须由这些
        # 常量派生。reason 常量已并入 STATUS_ 前缀，不再有 REMOVE_REASON_*。
        allowed: set = set()
        status_names: list[str] = []
        for node in tree.body:
            if (isinstance(node, ast.Assign) and len(node.targets) == 1
                    and isinstance(node.targets[0], ast.Name)
                    and node.targets[0].id.startswith("STATUS_")):
                status_names.append(node.targets[0].id)
                if isinstance(node.value, ast.Constant):
                    allowed.add((node.value.lineno, node.value.col_offset))
        offenders: list[str] = []
        for node in ast.walk(tree):
            if (isinstance(node, ast.Constant)
                    and isinstance(node.value, str)
                    and node.value in members
                    and (node.lineno, node.col_offset) not in allowed):
                offenders.append(f"proxy/store.py:{node.lineno} {node.value!r}")
        offenders.sort(key=lambda item: int(item.split(":")[1].split()[0]))
        self.assertFalse(
            offenders,
            "契约破坏（A1）：store.py 内成员字面量出现在 STATUS_* 定义右值之外 "
            "{} 处（唯一合法处：模块级名字以 STATUS_ 开头的赋值右值；"
            "实际已定义 {}）；"
            "违例：{}".format(len(offenders), status_names, offenders))
        self.assertEqual(
            set(defs["FOLDER_STATUS_VALUES"][2]), self.EXPECTED_STATUS,
            "契约未满足：FOLDER_STATUS_VALUES 元素集合与预期不符（防删成员仍绿）："
            "实际={}".format(sorted(defs["FOLDER_STATUS_VALUES"][2])))
        self.assertEqual(
            set(defs["STORE_REMOVE_REASONS"][2]), self.EXPECTED_REMOVE,
            "契约未满足：STORE_REMOVE_REASONS 元素集合与预期不符：实际={}".format(
                sorted(defs["STORE_REMOVE_REASONS"][2])))

    def test_a2_outside_store_only_status_context(self):
        """A2：store.py 之外只在 status 上下文计数（目标 0，命中全列）。"""
        defs = self._enum_defs()
        members: set = set()
        for _line, _nodes, vals in defs.values():
            members |= vals
        offenders: list[str] = []
        for path in self._enum_consumer_files():
            rel = path.relative_to(ROOT).as_posix()
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"))
            except SyntaxError:  # pragma: no cover
                continue
            for node in self._status_context_constants(tree, members):
                offenders.append(f"{rel}:{node.lineno} {node.value!r}")
        self.assertFalse(
            offenders,
            "契约破坏（A2）：store.py 之外 status/reason 上下文出现裸枚举字面量 "
            "（要求走 FOLDER_STATUS_VALUES / STORE_REMOVE_REASONS 或 STATUS_* 常量；"
            "若架构选 D 方案则此处降为 WARN，但本用例按\"目标 0\"实现）。"
            "命中 {} 处：{}".format(len(offenders), offenders))

class StoreRemoveReasonRuntimeTests(unittest.TestCase):
    """B1/B2：写侧覆盖与派生一致性（removed_detail[].reason）。"""

    @staticmethod
    def _seed(st, sid: str = "custom_reason") -> None:
        st.merge_source_results(
            GUID, "hash-reason-0", "complete", 0, dict(META),
            {sid: {"status": "success_rows", "lines": _lines(sid)}},
            reason="seed")

    def test_b1_remove_reasons_cover_enum_exactly(self):
        """B1 层 1（运行时）：merge 矩阵的删除原因集合必须精确等于可达二员。

        期望集合 = {STATUS_REASON_DISABLED, STATUS_REASON_COMPLETE_SUCCESS_EMPTY}，
        恰好两个，多一个少一个都红。若将来 `explicit_delete` 真被写入路径产出，
        本用例会立刻变红，从而逼着契约同步（把新成员纳入期望集合并补矩阵轮次）
        ——这是期望行为，不是回归。
        """
        sid = "custom_reason"
        rounds = []
        for label, status in (("disabled", "disabled"),
                              ("success_empty", "success_empty")):
            with _isolated_store() as st:
                self._seed(st, sid)
                rounds.append((label, st.merge_source_results(
                    GUID, f"hash-reason-{label}", "complete", 1, dict(META),
                    {sid: {"status": status}}, reason=f"qa-{label}")))
        reasons = []
        for label, result in rounds:
            rows = result.get("removed_detail") or []
            self.assertTrue(
                rows,
                "契约未满足：{} 轮的删除未产生 removed_detail（{}）".format(
                    label, _loc_store("def _folder_result")))
            for row in rows:
                self.assertIn(
                    str(row.get("reason") or ""),
                    set(storemod.STORE_REMOVE_REASONS),
                    "契约未满足：{} 轮 removed_detail.reason 越出枚举，行={}".format(
                        label, row))
            reasons.extend(str(row.get("reason") or "") for row in rows)
        expected = {storemod.STATUS_REASON_DISABLED,
                    storemod.STATUS_REASON_COMPLETE_SUCCESS_EMPTY}
        self.assertEqual(
            set(reasons), expected,
            "契约未满足（B1 层1）：两轮 merge 产出的删除原因集合必须精确等于 {!r}，"
            "实际={!r}（多={} 少={}）。枚举定义于 {}；若 explicit_delete 已可达，"
            "请同步期望集合并补一轮矩阵。".format(
                sorted(expected), sorted(set(reasons)),
                sorted(set(reasons) - expected), sorted(expected - set(reasons)),
                _loc_store("STORE_REMOVE_REASONS = frozenset")))

    def test_b1_layer2_structural_reason_single_source(self):
        """B1 层 2（结构性）：集合元素全为 Name；reason 字面量在 store.py 之外 0 命中。"""
        store_tree = ast.parse(
            (ROOT / "proxy" / "store.py").read_text(encoding="utf-8"))
        elt_count = 0
        for node in store_tree.body:
            if not (isinstance(node, ast.Assign) and len(node.targets) == 1
                    and isinstance(node.targets[0], ast.Name)
                    and node.targets[0].id == "STORE_REMOVE_REASONS"):
                continue
            call = node.value
            self.assertIsInstance(
                call, ast.Call,
                "契约破坏（B1 层2）：STORE_REMOVE_REASONS 不是 frozenset(...) 调用")
            self.assertTrue(
                call.args and isinstance(call.args[0], ast.Set),
                "契约破坏（B1 层2）：STORE_REMOVE_REASONS 不是 frozenset({...})")
            for elt in call.args[0].elts:
                elt_count += 1
                if isinstance(elt, ast.Constant):
                    self.fail(
                        "契约破坏（B1 层2）：STORE_REMOVE_REASONS 的 elts 必须全为 "
                        "ast.Name（由 STATUS_REASON_* 派生），出现字面量 "
                        "store.py:{} {!r}".format(elt.lineno, elt.value))
        self.assertTrue(
            elt_count,
            "契约破坏（B1 层2）：STORE_REMOVE_REASONS 没有任何元素（解析路径见 "
            "Call.args[0].elts）")

        # `disabled` 是通用词（源禁用标志、UI 禁用态都叫 disabled），store.py 外
        # 大量命中全是别的语义，故不纳入本断言；reason 的覆盖由层 1 集合相等负责。
        # 这里只查两个独有词：explicit_delete / complete_success_empty。
        reason_values = {storemod.STATUS_REASON_EXPLICIT_DELETE,
                         storemod.STATUS_REASON_COMPLETE_SUCCESS_EMPTY}
        offenders = []
        root = ROOT / "proxy"
        for path in sorted(root.rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            if "__pycache__" in path.parts or rel == "proxy/store.py":
                continue
            if rel.startswith(("proxy/_vendor/", "proxy/assets/hongguo-resolver/")):
                continue
            src = path.read_text(encoding="utf-8", errors="ignore")
            try:
                tokens = list(tokenize.generate_tokens(io.StringIO(src).readline))
            except (tokenize.TokenError, IndentationError):
                continue
            for tok in tokens:
                if tok.type != tokenize.STRING:
                    continue
                try:
                    value = ast.literal_eval(tok.string)
                except (ValueError, SyntaxError):
                    continue
                if value in reason_values:
                    offenders.append("{}:{} {!r}".format(rel, tok.start[0], value))
        self.assertFalse(
            offenders,
            "契约破坏（B1 层2）：独有 reason 字面量（explicit_delete / "
            "complete_success_empty，disabled 为通用词不纳入）在 store.py 之外出现 "
            "{} 处（要求全部走常量；注释不计，字符串字面量计）。命中：{}".format(
                len(offenders), offenders[:20]))

    def test_b2_removed_reason_is_derived_from_status(self):
        """派生一致性：disabled→disabled、success_empty→complete_success_empty。"""
        sid = "custom_derive"
        with _isolated_store() as st:
            self._seed(st, sid)
            res = st.merge_source_results(
                GUID, "hash-derive-1", "complete", 1, dict(META),
                {sid: {"status": "success_empty"}}, reason="qa-derive-empty")
            empty_reasons = {str(row.get("reason") or "")
                             for row in (res.get("removed_detail") or [])}
            self.assertEqual(
                empty_reasons, {"complete_success_empty"},
                "契约未满足（B2）：status=success_empty 的删除 reason 必须派生为 "
                "complete_success_empty，实际={}".format(sorted(empty_reasons)))
        with _isolated_store() as st:
            self._seed(st, sid)
            res = st.merge_source_results(
                GUID, "hash-derive-2", "complete", 1, dict(META),
                {sid: {"status": "disabled"}}, reason="qa-derive-disabled")
            disabled_reasons = {str(row.get("reason") or "")
                                for row in (res.get("removed_detail") or [])}
            self.assertEqual(
                disabled_reasons, {"disabled"},
                "契约未满足（B2）：status=disabled 的删除 reason 必须派生为 "
                "disabled，实际={}".format(sorted(disabled_reasons)))


class ContractNoLeakTests(unittest.TestCase):
    """B'：内部账本不得泄漏到三个真实端点的 JSON；并单独反证内部确实有账本。"""

    BANNED_KEYS = {"removed_detail", "source_status", "degraded_empty",
                   "removed_truncated", "contradiction_sources"}
    BANNED_VALUES = {"folder_status_contradiction", "disabled",
                     "explicit_delete", "complete_success_empty"}

    async def _seed(self, st):
        st.merge_source_results(
            GUID, "hash-leak-0", "complete", 0, dict(META),
            {"custom_leak": {"status": "success_rows",
                             "lines": _lines("custom_leak")},
             "custom_gone": {"status": "success_rows",
                             "lines": _lines("custom_gone")}},
            reason="seed")
        st.merge_source_results(
            GUID, "hash-leak-1", "complete", 1, dict(META),
            {"custom_leak": {"status": "success_rows",
                             "lines": _lines("custom_leak")},
             "custom_gone": {"status": "disabled"}},
            reason="seed-disabled")

    def _responses(self):
        with _isolated_store() as st:
            asyncio.run(self._seed(st))
            out: dict[str, object] = {}
            with patch.object(appmod.config, "enabled_sources",
                              lambda: [{"id": "custom_leak"}]), \
                    patch.object(appmod, "_warm_playlist",
                                 lambda *_a, **_k: None), \
                    patch.object(appmod, "_relay_spawn_background",
                                 lambda *_a, **_k: None):

                async def _bounded(coro, name):
                    try:
                        return await asyncio.wait_for(coro, 5)
                    except asyncio.TimeoutError:
                        self.fail(
                            f"{name} 5s 未返回（夹具无法在离线拿到 JSON，"
                            "不把超时算作契约失败，请先修夹具）")

                item = asyncio.run(_bounded(appmod.item_detail(
                    GUID, _request(f"/v/api/v1/item/{GUID}")), "item_detail"))
                out["item_detail"] = _json_of(item)
                client = appmod._client_of(_request("/x"))
                folder = asyncio.run(_bounded(
                    appmod._vod_line_folder(GUID, {}, client), "folder_list"))
                out["folder_list"] = _json_of(folder)
                streams = asyncio.run(_bounded(appmod.stream_list(
                    GUID, _request(f"/v/api/v1/stream/list/{GUID}")),
                    "stream_list"))
                out["stream_list"] = _json_of(streams)
        return out

    def test_internal_ledger_keys_never_leak(self):
        responses = self._responses()
        offenders: list[str] = []
        for endpoint, payload in responses.items():
            for kind, path, key, value in _walk(payload):
                if kind == "key" and key in self.BANNED_KEYS:
                    offenders.append(f"{endpoint}{path} 出现内部键 {key!r}")
                if kind == "value" and value in self.BANNED_VALUES:
                    offenders.append(f"{endpoint}{path} 出现内部枚举值 {value!r}")
        self.assertFalse(
            offenders,
            "契约破坏：内部账本泄漏到客户端 JSON。端点={}。命中：{}".format(
                sorted(responses), offenders[:20]))

    def test_contradiction_sources_exact_three_way(self):
        sid = "custom_contract_zr"
        with _isolated_store() as st:
            st.merge_source_results(
                GUID, "hash-zr-0", "complete", 0, dict(META),
                {sid: {"status": "success_rows", "lines": _lines(sid)}},
                reason="seed")
            result = st.merge_source_results(
                GUID, "hash-zr-1", "provisional", 1, dict(META),
                {sid: {"status": "success_rows", "lines": {}}},
                reason="qa-zero-row")
            lines_after = dict(
                (st.get_title_by_guid(GUID) or {}).get("lines") or {})
        self.assertEqual(
            result.get("contradiction_sources"), [sid],
            "契约未满足：零行 success_rows 源的 contradiction_sources 必须精确等于 "
            "[{!r}]，实际={!r}".format(sid, result.get("contradiction_sources")))
        status = ((result.get("sources") or {}).get(sid) or {}).get("status")
        self.assertEqual(
            status, "degraded_empty",
            "契约未满足：零行 success_rows 源的状态必须归一为 degraded_empty，"
            "实际={!r}".format(status))
        self.assertEqual(
            result.get("removed"), [],
            "契约未满足：零行 success_rows 源不得删除任何线，实际 removed={!r}".format(
                result.get("removed")))
        self.assertIn(
            f"{sid}::m3u8", lines_after,
            "契约未满足：零行 success_rows 轮把该源已有线清掉了，实际 lines={}".format(
                sorted(lines_after)))

    def test_contradiction_sources_key_exists_and_empty_without_conflict(self):
        sid = "custom_contract_ok"
        with _isolated_store() as st:
            result = st.merge_source_results(
                GUID, "hash-ok-0", "complete", 0, dict(META),
                {sid: {"status": "success_rows", "lines": _lines(sid)}},
                reason="qa-ok")
        self.assertIn(
            "contradiction_sources", result,
            "契约未满足：无矛盾场景下 contradiction_sources 键也必须在且等于 []"
            "（不许缺键）；实际键={}".format(sorted(result)))
        self.assertEqual(
            result.get("contradiction_sources"), [],
            "契约未满足：无矛盾场景 contradiction_sources 必须等于 []，实际={!r}".format(
                result.get("contradiction_sources")))

    def test_contradiction_sources_occurs_once_in_proxy(self):
        hits: list[str] = []
        for path in sorted((ROOT / "proxy").rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            if "__pycache__" in path.parts or rel.startswith(
                    ("proxy/_vendor/", "proxy/assets/hongguo-resolver/")):
                continue
            for lineno, line in enumerate(
                    path.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
                if "contradiction_sources" in line:
                    hits.append(f"{rel}:{lineno}")
        self.assertEqual(
            len(hits), 1,
            "契约未满足：contradiction_sources 只允许出现在 _folder_result 返回里"
            "（全仓 1 处）；实际 {} 处：{}".format(len(hits), hits[:10]))

    def test_merge_result_does_have_removed_detail(self):
        with _isolated_store() as st:
            st.merge_source_results(
                GUID, "hash-leak-cp-0", "complete", 0, dict(META),
                {"custom_keep": {"status": "success_rows",
                                 "lines": _lines("custom_keep")},
                 "custom_drop": {"status": "success_rows",
                                 "lines": _lines("custom_drop")}},
                reason="seed")
            result = st.merge_source_results(
                GUID, "hash-leak-cp-1", "complete", 1, dict(META),
                {"custom_keep": {"status": "success_rows",
                                 "lines": _lines("custom_keep")},
                 "custom_drop": {"status": "disabled"}},
                reason="seed-disabled")
        self.assertIsInstance(result, dict, "merge_source_results 返回值不是 dict")
        self.assertIn(
            "removed_detail", result,
            "契约未满足：merge_source_results 返回值缺 removed_detail；"
            "实际键={}（{}）".format(sorted(result), _loc_store("def _folder_result")))
        self.assertIsInstance(
            result.get("removed_detail"), list,
            "契约未满足：removed_detail 不是 list，实际={!r}".format(
                result.get("removed_detail")))
        self.assertEqual(
            len(result["removed_detail"]), 1,
            "契约未满足：仍被禁用的线路必须进 removed_detail，实际={}".format(
                result["removed_detail"]))
        row = result["removed_detail"][0]
        self.assertEqual(
            row.get("reason"), "disabled",
            "契约未满足：disabled 源删除的 reason 必须精确是 disabled，实际={}".format(row))
        self.assertEqual(
            row.get("source_id"), "custom_drop",
            "契约未满足：removed_detail 必须带 source_id，实际={}".format(row))


class RemovedDetailBoundTests(unittest.TestCase):
    """C：removed_detail 有界 200；200 不截断、250 截断且 removed 总数精确。"""

    def _merge_removals(self, count: int) -> dict:
        sid = "custom_bulk"
        with _isolated_store() as st:
            st.merge_source_results(
                GUID, f"hash-bound-{count}-0", "complete", 0, dict(META),
                {sid: {"status": "success_rows",
                       "lines": _bulk_lines(sid, count)}},
                reason="seed")
            return st.merge_source_results(
                GUID, f"hash-bound-{count}-1", "complete", 1, dict(META),
                {sid: {"status": "success_empty"}}, reason="qa-bound")

    def test_removed_detail_is_bounded_200_and_keeps_lowest_lines(self):
        result = self._merge_removals(250)
        detail = result.get("removed_detail")
        self.assertIn("removed_detail", result,
                      "removed_detail 缺失（{}）".format(
                          _loc_store("def _folder_result")))
        self.assertEqual(
            len(detail), 200,
            "契约未满足：250 条删除必须把 removed_detail 截到 200，实际 {} 条".format(
                len(detail)))
        self.assertIs(
            result.get("removed_truncated"), True,
            "契约未满足：250 条删除必须置 removed_truncated=True，实际 {!r}".format(
                result.get("removed_truncated")))
        self.assertEqual(
            len(result.get("removed") or []), 250,
            "契约未满足：removed 总数必须仍是精确 250，实际 {}".format(
                len(result.get("removed") or [])))
        expected = sorted(_bulk_lines("custom_bulk", 250))[:200]
        actual = [str(row.get("line")) for row in detail]
        self.assertEqual(
            actual, expected,
            "契约未满足：removed_detail 必须是按 line 升序的前 200 条；"
            "首={!r} 尾={!r}".format(actual[:1], actual[-1:]))

    def test_removed_detail_at_cap_is_not_truncated(self):
        result = self._merge_removals(200)
        detail = result.get("removed_detail")
        self.assertEqual(
            len(detail), 200,
            "契约未满足：200 条删除恰好在上界，不得再截断，实际 {} 条".format(
                len(detail)))
        self.assertIs(
            result.get("removed_truncated"), False,
            "契约未满足：200 条删除必须 removed_truncated=False，实际 {!r}".format(
                result.get("removed_truncated")))
        self.assertEqual(
            len(result.get("removed") or []), 200,
            "契约未满足：removed 总数必须仍是精确 200，实际 {}".format(
                len(result.get("removed") or [])))
