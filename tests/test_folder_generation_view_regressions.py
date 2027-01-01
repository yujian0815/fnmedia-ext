"""Folder generation/view P0 contracts; deterministic and network/disk isolated."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, contextmanager
import json
from pathlib import Path
import sys
import tempfile
import time as _stdlib_time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "proxy"))
import app as appmod
import client as clientmod
import providers
import store as storemod

GUID = "folder-generation-og"
SAFE_CONFIG = {"max_per_keyword": 100, "prefer_quality_source": False,
               "auto_best_source": False, "source_priority": {}}


def _source(sid, *, kind="cms", enabled=True):
    return {"id": sid, "name": sid, "kind": kind, "enabled": enabled,
            "api": f"https://{sid}.invalid/api"}


def _lines(sid, marker="01"):
    return {f"{sid}::m3u8": [{"title": f"第{marker}集", "direct": True,
            "url": f"https://{sid}.invalid/{marker}.m3u8"}]}


def _brief(sid, marker="01"):
    return {"title": "测试片", "year": "2026", "type_name": "电视剧",
            "lines": _lines(sid, marker)}


def _metadata():
    return {"guid": GUID, "title": "测试片", "year": "2026", "type_name": "电视剧"}


def _title(source, suffix):
    return providers._map_vod({
        "vod_id": suffix, "vod_name": "测试片", "vod_year": "2026",
        "vod_play_from": "m3u8",
        "vod_play_url": f"第01集$https://{source['id']}.invalid/{suffix}.m3u8",
    }, source)


def _result(sources, rows, failed=None):
    failed = failed or {}
    return appmod.SearchResult({
        "items": rows, "final": True, "complete": not failed,
        "partial": bool(failed), "failed_sources": failed, "pending_sources": [],
        "completed_sources": [s["id"] for s in sources if s["id"] not in failed],
        "sources": {s["id"]: s for s in sources},
        "source_status": {s["id"]: failed.get(s["id"], "success_rows" if any(
            f"{s['id']}::m3u8" in (b.get("lines") or {}) for b in rows)
            else "success_empty") for s in sources},
    })


def _deliver(result, kwargs):
    """按 D5 契约把 producer 的 sources/source_status 交给提交层（打桩时手填）。"""
    box = (kwargs or {}).get("progress_out")
    if box is not None and isinstance(result, dict):
        box["sources"] = dict(result.get("sources") or {})
        box["source_status"] = dict(result.get("source_status") or {})
    return result


@contextmanager
def _isolated_store():
    with tempfile.TemporaryDirectory(prefix="fnmedia-folder-pytest-") as temp:
        with patch.object(storemod, "_STATE", Path(temp) / "titles.json"):
            store = storemod.Store()
            store._closing = True
            with patch.object(store, "_ensure_writer", lambda: None), \
                    patch.object(appmod, "store", store), \
                    patch.object(appmod, "_inherit_lib_identity", lambda _g, _b: None):
                try:
                    yield store
                finally:
                    store.close()


def _seed(store, source_hash="hash-old", include_beta=True):
    results = {"alpha": {"status": "success_rows", "lines": _lines("alpha")},
               **({"beta": {"status": "success_rows", "lines": _lines("beta")}} if include_beta else {})}
    for line, url in ((appmod.XIAOYA_LINE, "xiaoya://manual"),
                      (appmod.PANSOU_LINE, "pansou://manual")):
        sid = line.split("::", 1)[0]
        results[sid] = {"status": "success_rows",
                        "lines": {line: [{"title": "正片", "url": url}]}}
    store.merge_source_results(GUID, source_hash, "complete", 0, _metadata(), results,
                               reason="test-seed")


@asynccontextmanager
async def _audit_tasks():
    """Retrieve/cancel leftovers; never hide the primary product assertion."""
    loop = asyncio.get_running_loop()
    before = set(asyncio.all_tasks())
    contexts = []
    previous = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: contexts.append(context))
    primary = None
    try:
        yield
    except BaseException as exc:
        primary = exc
        raise
    finally:
        await asyncio.sleep(0)
        current = asyncio.current_task()
        created = [t for t in asyncio.all_tasks() if t not in before and t is not current]
        pending = [t for t in created if not t.done()]
        for task in pending:
            task.cancel()
        if created:
            await asyncio.gather(*created, return_exceptions=True)
        await asyncio.sleep(0)
        loop.set_exception_handler(previous)
        if primary is None:
            assert not pending, f"leaked tasks: {pending!r}"
            assert not contexts, f"unhandled loop exceptions: {contexts!r}"


class FakeClock:
    def __init__(self, now=1000.0):
        self.now = now

    def monotonic(self):
        return self.now

    def time(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class FolderSourceGenerationTests(unittest.TestCase):
    def _remove(self, mode):
        with _isolated_store() as store:
            _seed(store)
            alpha, beta = _source("alpha"), _source("beta", enabled=False)
            configured = [alpha, beta] if mode == "disabled" else [alpha]
            progress = {"sources": {"alpha": alpha},
                        "source_status": {"alpha": "success_rows"}}
            with patch.object(appmod.config, "enabled_sources", return_value=[alpha]), \
                    patch.object(appmod.config, "peek",
                                 return_value=dict(SAFE_CONFIG, sources=configured)):
                committed = appmod._commit_folder_generation(
                    GUID, "测试片", "2026", [_brief("alpha")],
                    sources=progress["sources"],
                    source_status=progress["source_status"],
                    source_hash="hash-new", phase="complete", revision=1,
                    reason=f"source-{mode}")
            self.assertTrue(committed["accepted"])
            lines = store.get_title_by_guid(GUID)["lines"]
            self.assertNotIn("beta::m3u8", lines)
            self.assertIn("alpha::m3u8", lines)
            self.assertIn(appmod.XIAOYA_LINE, lines)
            self.assertIn(appmod.PANSOU_LINE, lines)
            late = store.merge_source_results(
                GUID, "hash-old", "complete", 0, _metadata(),
                {"beta": {"status": "success_rows", "lines": _lines("beta", "99")}},
                reason="late-old-beta")
            self.assertFalse(late["accepted"])
            self.assertNotIn("beta::m3u8", store.get_title_by_guid(GUID)["lines"])

    def test_new_generation_disabled_source_is_removed_and_manual_lines_survive(self):
        self._remove("disabled")

    def test_new_generation_deleted_source_is_removed_and_late_old_cannot_revive(self):
        self._remove("deleted")

    def test_added_source_does_not_drop_existing_valid_or_manual_lines(self):
        with _isolated_store() as store:
            _seed(store)
            sources = [_source("alpha"), _source("beta"), _source("gamma")]
            progress = {"sources": {"gamma": sources[2]},
                        "source_status": {"gamma": "success_rows"}}
            with patch.object(appmod.config, "enabled_sources", return_value=sources):
                committed = appmod._commit_folder_generation(
                    GUID, "测试片", "2026", [_brief("gamma")],
                    sources=progress["sources"],
                    source_status=progress["source_status"],
                    source_hash="hash-added", phase="complete", revision=1,
                    reason="source-added")
            self.assertTrue(committed["accepted"])
            lines = store.get_title_by_guid(GUID)["lines"]
            for line in ("alpha::m3u8", "beta::m3u8", "gamma::m3u8",
                         appmod.XIAOYA_LINE, appmod.PANSOU_LINE):
                self.assertIn(line, lines)

    def test_failed_and_no_match_final_results_never_delete_lkg(self):
        with _isolated_store() as store:
            _seed(store, "hash")
            before = dict(store.get_title_by_guid(GUID)["lines"])
            failed = store.merge_source_results(
                GUID, "hash", "complete", 1, None,
                {"alpha": {"status": "timeout"}}, reason="failed-final")
            self.assertTrue(failed["degraded"])
            self.assertEqual(store.get_title_by_guid(GUID)["lines"], before)
            no_match = store.merge_source_results(
                GUID, "hash", "complete", 2, None, {}, reason="no-match-final")
            self.assertTrue(no_match["accepted"])
            self.assertEqual(store.get_title_by_guid(GUID)["lines"], before)
            self.assertIn(appmod.XIAOYA_LINE, before)
            self.assertIn(appmod.PANSOU_LINE, before)


def test_folder_view_reuses_all_source_producer_and_ignores_unrelated_t4_failure():
    async def exercise():
        async with _audit_tasks():
            cms, t4 = _source("cms"), _source("t4", kind="t4")
            sources = [cms, t4]
            started, release = asyncio.Event(), asyncio.Event()
            calls = []

            async def search_all(_keyword, _sources, **kwargs):
                calls.append(1)
                progress = kwargs["progress"]
                progress.update({"results": {"cms": [_title(cms, "cms")], "t4": []},
                    "completed_sources": ["cms"], "pending_sources": [],
                    "failed_sources": {"t4": "timeout"},
                    "source_status": {"cms": "success_rows", "t4": "timeout"}})
                started.set()
                await release.wait()
                return progress["results"]["cms"]

            with patch.object(appmod, "_AGG_CACHE", {}), \
                    patch.object(appmod, "_AGG_INFLIGHT", {}) as inflight, \
                    patch.object(appmod, "_AGG_PROGRESS", {}), \
                    patch.object(appmod, "_AGG_PARTIAL", {}), \
                    patch.object(appmod, "_AGG_SOURCE_EPOCH", 0), \
                    patch.object(appmod, "_FOLDER_SOURCE_HASH", ""), \
                    patch.object(appmod, "_FOLDER_FULL_DONE", set()), \
                    patch.object(appmod, "_FOLDER_SOURCE_SEEN", {}), \
                    patch.object(appmod.config, "enabled_sources", return_value=sources), \
                    patch.object(appmod.config, "peek", return_value=SAFE_CONFIG), \
                    patch.object(appmod.config, "is_junk", return_value=False), \
                    patch.object(appmod.store, "remember_merged", side_effect=lambda rows: rows), \
                    patch.object(appmod.providers, "search_all", side_effect=search_all):
                folder = asyncio.create_task(appmod._aggregate_briefs(
                    "测试片", include_t4=False, wait_complete=True))
                full = asyncio.create_task(appmod._aggregate_briefs(
                    "测试片", include_t4=True, wait_complete=True))
                await asyncio.wait_for(started.wait(), 1)
                assert len(inflight) == 1
                release.set()
                folder_result, full_result = await asyncio.gather(folder, full)
            assert len(calls) == 1
            assert folder_result["final"] and folder_result["complete"]
            assert folder_result["failed_sources"] == {} and folder_result["items"]
            assert full_result["final"] and not full_result["complete"]
            assert full_result["failed_sources"] == {"t4": "timeout"}
    asyncio.run(exercise())


def _old_epoch_result_cannot_persist_or_overwrite_new_generation(outcome):
    async def exercise():
        async with _audit_tasks():
            old_source, new_source = _source("old"), _source("new")
            sources = [old_source]
            old_ready, old_release = asyncio.Event(), asyncio.Event()
            cache, inflight = {}, {}

            async def search_all(_keyword, current_sources, **kwargs):
                progress = kwargs["progress"]
                if current_sources[0]["id"] == "new":
                    row = _title(new_source, "new")
                    progress.update({"results": {"new": [row]}, "completed_sources": ["new"],
                        "pending_sources": [], "failed_sources": {},
                        "source_status": {"new": "success_rows"}})
                    return [row]
                row = _title(old_source, "old")
                progress.update({"results": {"old": []}, "completed_sources": [],
                                 "pending_sources": [], "failed_sources": {}})
                if outcome == "complete":
                    progress.update({"results": {"old": [row]}, "completed_sources": ["old"],
                        "source_status": {"old": "success_rows"}})
                    returned = [row]
                elif outcome == "failed":
                    progress.update({"failed_sources": {"old": "error"},
                                     "source_status": {"old": "error"}})
                    returned = []
                else:
                    progress.update({"completed_sources": ["old"],
                                     "source_status": {"old": "success_empty"}})
                    returned = []
                old_ready.set()  # result is ready, but finally/persist has not run
                await old_release.wait()
                return returned

            persisted = []
            with _isolated_store() as store, \
                    patch.object(appmod, "_AGG_CACHE", cache), \
                    patch.object(appmod, "_AGG_INFLIGHT", inflight), \
                    patch.object(appmod, "_AGG_PROGRESS", {}), \
                    patch.object(appmod, "_AGG_PARTIAL", {}), \
                    patch.object(appmod, "_AGG_SOURCE_EPOCH", 0), \
                    patch.object(appmod, "_FOLDER_SOURCE_HASH", ""), \
                    patch.object(appmod, "_FOLDER_FULL_DONE", set()), \
                    patch.object(appmod, "_FOLDER_DONE_DEGRADED", set()), \
                    patch.object(appmod, "_FOLDER_SOURCE_SEEN", {}), \
                    patch.object(appmod, "_FOLDER_DEGRADED_RETRY", {}), \
                    patch.object(appmod.config, "enabled_sources", side_effect=lambda: sources), \
                    patch.object(appmod.config, "peek", return_value=SAFE_CONFIG), \
                    patch.object(appmod.config, "is_junk", return_value=False), \
                    patch.object(store, "merge_source_results",
                                 side_effect=lambda *a, **kw: persisted.append((a, kw)) or {"accepted": True}), \
                    patch.object(appmod.providers, "search_all", side_effect=search_all):
                old_waiter = asyncio.create_task(appmod._aggregate_briefs(
                    "测试片", wait_complete=True))
                await asyncio.wait_for(old_ready.wait(), 1)
                sources[:] = [new_source]
                assert appmod._folder_sources_changed()
                assert (await appmod._aggregate_briefs("测试片", wait_complete=True))["complete"]
                new_key = appmod._aggregate_key("测试片")
                new_cache = cache[new_key]
                new_handle = asyncio.create_task(asyncio.Event().wait())
                inflight[new_key] = new_handle
                old_release.set()
                assert (await asyncio.wait_for(old_waiter, 1))["final"]
                # Only the new generation may commit; the old producer finishing
                # after the epoch bump must not write anything.
                assert len(persisted) == 1
                args, kwargs = persisted[0]
                assert set(args[5]) == {"new"}
                assert args[5]["new"]["status"] == "success_rows"
                assert set(args[5]["new"]["lines"]) == {"new::m3u8"}
                assert kwargs.get("reason") == "search-persist"
                assert cache[new_key] is new_cache and inflight[new_key] is new_handle
                inflight.pop(new_key, None)
                new_handle.cancel()
                await asyncio.gather(new_handle, return_exceptions=True)
    asyncio.run(exercise())


def test_old_epoch_result_cannot_persist_complete():
    _old_epoch_result_cannot_persist_or_overwrite_new_generation("complete")


def test_old_epoch_result_cannot_persist_failed():
    _old_epoch_result_cannot_persist_or_overwrite_new_generation("failed")


def test_old_epoch_result_cannot_persist_no_match():
    _old_epoch_result_cannot_persist_or_overwrite_new_generation("no-match")


class _StubClock:
    """只替换 monotonic/time，其余属性（sleep 等）透传真 stdlib time。

    为什么不能直接 `SimpleNamespace(monotonic=…, time=…)` 顶替整个 time 模块：
    `store._flush_loop` 等同步路径会调 `time.sleep`，缺属性会把后台线程打崩；
    而 `patch.object(appmod.time, …)` 冻的是 stdlib 对象本身，会把事件循环定时器一起冻住。
    这里是"换模块属性、不碰 stdlib"，且未覆盖的属性一律透传。
    """

    def __init__(self, clock):
        self._clock = clock

    def __getattr__(self, name):
        return getattr(_stdlib_time, name)

    def monotonic(self):
        return self._clock.monotonic()

    def time(self):
        return self._clock.time()


@contextmanager
def _folder_task_state(sources, clock):
    with patch.object(appmod, "_FOLDER_FULL_FB", set()), \
            patch.object(appmod, "_FOLDER_FULL_TASKS", {}), \
            patch.object(appmod, "_FOLDER_FULL_TASK_SOURCES", {}), \
            patch.object(appmod, "_FOLDER_FULL_DONE", set()) as done, \
            patch.object(appmod, "_FOLDER_DONE_DEGRADED", set()) as degraded, \
            patch.object(appmod, "_FOLDER_SOURCE_SEEN", {}), \
            patch.object(appmod, "_FOLDER_SOURCE_HASH", ""), \
            patch.object(appmod, "_FOLDER_DEGRADED_RETRY", {}) as retry, \
            patch.object(appmod, "_FOLDER_RETRY_MAX_SECONDS", 60.0), \
            patch.object(appmod, "_FOLDER_REVISION", 0), \
            patch.object(appmod, "_AGG_INFLIGHT", {}), \
            patch.object(appmod, "_AGG_CACHE", {}), \
            patch.object(appmod.config, "enabled_sources", side_effect=lambda: sources), \
            patch.object(appmod, "_clock", _StubClock(clock)), \
            patch.object(storemod, "time", _StubClock(clock)):
        yield SimpleNamespace(done=done, degraded=degraded, retry=retry)


@contextmanager
def _folder_task_state_loop_safe(sources, clock):
    """历史别名：与 `_folder_task_state` 同一实现（曾并存两版，旧版冻全局 time）。"""
    with _folder_task_state(sources, clock) as state:
        yield state


def test_failed_final_degrades_lkg_and_backoff_allows_one_successful_retry():
    async def exercise():
        async with _audit_tasks():
            clock, sources = FakeClock(), [_source("alpha"), _source("beta")]
            started, release = asyncio.Event(), asyncio.Event()
            calls, recovered = [], False
            with _isolated_store() as store:
                _seed(store)
                original_lines = dict(store.get_title_by_guid(GUID)["lines"])
                commits, original_merge = [], store.merge_source_results

                def tracked_merge(*args, **kwargs):
                    result = original_merge(*args, **kwargs)
                    commits.append(result)
                    return result

                async def aggregate(*_args, **_kwargs):
                    calls.append(1)
                    if len(calls) == 1:
                        started.set()
                        await release.wait()
                    return _deliver(
                        _result(sources, [_brief("alpha", "02")]) if recovered else
                        _result(sources, [], {"alpha": "timeout", "beta": "timeout"}),
                        _kwargs)

                with _folder_task_state(sources, clock) as state, \
                        patch.object(store, "merge_source_results", side_effect=tracked_merge), \
                        patch.object(appmod, "_aggregate_briefs", side_effect=aggregate):
                    concurrent = [appmod._schedule_folder_full_fallback(
                        GUID, "测试片", "2026") for _ in range(8)]
                    await asyncio.wait_for(started.wait(), 1)
                    assert len({id(task) for task in concurrent}) == 1 and len(calls) == 1
                    release.set()
                    await asyncio.gather(*concurrent)
                    assert commits[-1]["degraded"]
                    assert store.get_title_by_guid(GUID)["lines"] == original_lines
                    assert state.retry
                    for _ in range(3):
                        task = appmod._schedule_folder_full_fallback(GUID, "测试片", "2026")
                        if task is not None:
                            await task
                        assert store.get_title_by_guid(GUID)["lines"] == original_lines
                    recovered = True
                    clock.advance(3600)
                    retries = [appmod._schedule_folder_full_fallback(
                        GUID, "测试片", "2026") for _ in range(8)]
                    await asyncio.gather(*retries)
                    assert len(calls) == 2, f"unexpected full fan-outs: {len(calls)}"
                    assert not commits[-1]["degraded"] and GUID in state.done
                    assert not state.retry
                    lines = store.get_title_by_guid(GUID)["lines"]
                    assert lines["alpha::m3u8"][0]["title"] == "第02集"
                    assert appmod.XIAOYA_LINE in lines and appmod.PANSOU_LINE in lines
    asyncio.run(exercise())


def test_source_hash_change_bypasses_failed_generation_backoff():
    async def exercise():
        async with _audit_tasks():
            clock, sources, calls = FakeClock(), [_source("alpha")], []
            with _isolated_store() as store:
                _seed(store, include_beta=False)

                async def aggregate(*_args, **_kwargs):
                    calls.append(1)
                    return _deliver(
                        _result(sources, [], {"alpha": "timeout"}) if len(calls) == 1
                        else _result(sources, [_brief("alpha"), _brief("beta")]),
                        _kwargs)

                with _folder_task_state(sources, clock) as state, \
                        patch.object(appmod, "_aggregate_briefs", side_effect=aggregate):
                    await appmod._schedule_folder_full_fallback(GUID, "测试片", "2026")
                    assert state.retry
                    sources.append(_source("beta"))
                    await appmod._schedule_folder_full_fallback(GUID, "测试片", "2026")
                    assert len(calls) == 2 and GUID in state.done
                    lines = store.get_title_by_guid(GUID)["lines"]
                    assert "beta::m3u8" in lines
                    assert appmod.XIAOYA_LINE in lines and appmod.PANSOU_LINE in lines
    asyncio.run(exercise())


def test_failed_final_without_lkg_is_not_a_fake_success():
    async def exercise():
        async with _audit_tasks():
            clock, sources = FakeClock(), [_source("alpha")]
            with _isolated_store() as store, _folder_task_state(sources, clock) as state, \
                    patch.object(appmod, "_aggregate_briefs", new=AsyncMock(
                        side_effect=lambda *_a, **_k: _deliver(
                            _result(sources, [], {"alpha": "timeout"}), _k))):
                task = appmod._schedule_folder_full_fallback(GUID, "测试片", "2026")
                assert await task is None
                assert store.get_title_by_guid(GUID) is None
                # m02705: FULL_DONE means every source reached a terminal state.
                # A final with a permanently failing source stops the wall from
                # refreshing but stays DONE-with-degraded for bounded retries.
                assert GUID in state.done and GUID in state.degraded
                assert state.retry
    asyncio.run(exercise())


def _target(line):
    return {"line": line, "index": 0, "url": f"https://{line}.invalid/v.m3u8",
            "m3u8": True, "resolve": False, "headers": {}}


def _data(response):
    return json.loads(response.body)["data"]


def _card(_brief, line, *_args):
    return {"guid": line, "title": line}


def test_cold_refresh_headers_and_second_pull_observes_completed_task():
    async def exercise():
        async with _audit_tasks():
            current, release = {"brief": None}, asyncio.Event()
            complete = _metadata()
            complete["lines"] = _lines("alpha")
            done_state = set()
            done = asyncio.get_running_loop().create_future()

            async def finish_same_task():
                await release.wait()
                current["brief"] = complete
                done_state.add(GUID)
                done.set_result(complete)

            worker = asyncio.create_task(finish_same_task())
            with patch.object(appmod.store, "get_title_by_guid", side_effect=lambda _g: current["brief"]), \
                    patch.object(appmod.store, "target_lines", side_effect=lambda _b: [
                        _target(line) for line in (current["brief"] or {}).get("lines", {})]), \
                    patch.object(appmod, "ensure_folder_bound", new=AsyncMock(return_value=None)), \
                    patch.object(appmod, "_start_folder_bind", return_value=done), \
                    patch.object(appmod, "_folder_sources_changed", return_value=False), \
                    patch.object(appmod, "_FOLDER_SOURCE_HASH", "hash"), \
                    patch.object(appmod, "_FOLDER_SOURCE_SEEN", {GUID: "hash"}), \
                    patch.object(appmod, "_FOLDER_FULL_TASKS", {}), \
                    patch.object(appmod, "_FOLDER_DEGRADED_RETRY", {}), \
                    patch.object(appmod, "_FOLDER_FULL_DONE", done_state), \
                    patch.object(appmod, "_FOLDER_FULL_WAIT", 0), \
                    patch.object(appmod.chart_cache, "get_guid", return_value={"title": "测试片"}), \
                    patch.object(appmod.catalog, "find_brief_by_guid", return_value=None), \
                    patch.object(appmod, "_vod_resume_index", return_value=0), \
                    patch.object(appmod, "_xiaoya_available", return_value=False), \
                    patch.object(appmod, "_vod_pansou_card", return_value=None), \
                    patch.object(appmod, "_vod_line_card", side_effect=_card), \
                    patch.object(appmod.clientmod, "normalize_cards", side_effect=lambda rows, _c: rows):
                first = await appmod._vod_line_folder(GUID, {}, clientmod.Client(kind="ios"))
                assert _data(first)["total"] == 0 and _data(first)["list"] == []
                release.set()
                await worker
                second = await appmod._vod_line_folder(GUID, {}, clientmod.Client(kind="ios"))
            # Protocol/re-fetch only; no real-client automatic retry is claimed.
            # 架构确认：Folder-State 为逻辑简称，正式线协议仅 X-Fnmedia-Folder-State。
            # 首轮 2 FAIL 为 oracle 修正，不计产品 RED；不接受双头。
            assert first.headers["X-Fnmedia-Folder-State"] == "refreshing"
            assert first.headers["Retry-After"] == "1"
            assert "no-store" in first.headers["Cache-Control"]
            assert _data(second)["total"] == 1
            assert _data(second)["list"][0]["guid"] == "alpha::m3u8"
            assert "X-Fnmedia-Folder-State" not in second.headers
    asyncio.run(exercise())


def test_partial_lkg_response_is_refreshing_no_store_and_keeps_lines():
    async def exercise():
        async with _audit_tasks():
            brief = _metadata()
            brief["lines"] = _lines("alpha")
            pending = asyncio.get_running_loop().create_future()
            with patch.object(appmod.store, "get_title_by_guid", return_value=brief), \
                    patch.object(appmod.store, "target_lines", return_value=[_target("alpha::m3u8")]), \
                    patch.object(appmod, "_start_folder_bind", return_value=pending), \
                    patch.object(appmod, "_folder_sources_changed", return_value=False), \
                    patch.object(appmod, "_FOLDER_SOURCE_HASH", "new-hash"), \
                    patch.object(appmod, "_FOLDER_SOURCE_SEEN", {}), \
                    patch.object(appmod, "_FOLDER_FULL_TASKS", {GUID: pending}), \
                    patch.object(appmod, "_FOLDER_DEGRADED_RETRY", {}), \
                    patch.object(appmod, "_FOLDER_FULL_DONE", set()), \
                    patch.object(appmod, "_FOLDER_FULL_WAIT", 0), \
                    patch.object(appmod, "_vod_resume_index", return_value=0), \
                    patch.object(appmod, "_xiaoya_available", return_value=False), \
                    patch.object(appmod, "_vod_pansou_card", return_value=None), \
                    patch.object(appmod, "_vod_line_card", side_effect=_card), \
                    patch.object(appmod.clientmod, "normalize_cards", side_effect=lambda rows, _c: rows):
                response = await appmod._vod_line_folder(GUID, {}, clientmod.Client(kind="ios"))
                pending.set_result(brief)
            assert _data(response)["total"] == 1
            assert _data(response)["list"][0]["guid"] == "alpha::m3u8"
            assert response.headers["X-Fnmedia-Folder-State"] == "refreshing"
            assert response.headers["Retry-After"] == "1"
            assert "no-store" in response.headers["Cache-Control"]
    asyncio.run(exercise())


def test_complete_folder_paginates_after_global_sort_without_duplicates():
    async def exercise():
        async with _audit_tasks():
            brief = _metadata()
            brief["lines"] = {}
            for sid in ("low", "high", "mid"):
                brief["lines"].update(_lines(sid))
            immediate = asyncio.get_running_loop().create_future()
            immediate.set_result(brief)
            priorities = {"low": 1, "mid": 2, "high": 3}
            with patch.object(appmod.store, "get_title_by_guid", return_value=brief), \
                    patch.object(appmod.store, "target_lines", side_effect=lambda _b: [
                        _target(line) for line in brief["lines"]]), \
                    patch.object(appmod, "_start_folder_bind", return_value=immediate), \
                    patch.object(appmod, "_folder_sources_changed", return_value=False), \
                    patch.object(appmod, "_FOLDER_SOURCE_HASH", "hash"), \
                    patch.object(appmod, "_FOLDER_SOURCE_SEEN", {GUID: "hash"}), \
                    patch.object(appmod, "_FOLDER_FULL_TASKS", {}), \
                    patch.object(appmod, "_FOLDER_DEGRADED_RETRY", {}), \
                    patch.object(appmod, "_FOLDER_FULL_DONE", {GUID}), \
                    patch.object(appmod, "_vod_resume_index", return_value=0), \
                    patch.object(appmod, "_xiaoya_available", return_value=False), \
                    patch.object(appmod, "_vod_pansou_card", return_value=None), \
                    patch.object(appmod.providers, "source_priority", side_effect=lambda source, _o:
                                 priorities[source["id"]]), \
                    patch.object(appmod, "_vod_line_card", side_effect=_card), \
                    patch.object(appmod.clientmod, "normalize_cards", side_effect=lambda rows, _c: rows):
                first = await appmod._vod_line_folder(
                    GUID, {"page": 1, "page_size": 2}, clientmod.Client(kind="ios"))
                second = await appmod._vod_line_folder(
                    GUID, {"page": 2, "page_size": 2}, clientmod.Client(kind="ios"))
            one, two = _data(first), _data(second)
            assert one["total"] == two["total"] == 3
            ordered = [row["guid"] for row in one["list"] + two["list"]]
            assert ordered == ["high::m3u8", "mid::m3u8", "low::m3u8"]
            assert len(ordered) == len(set(ordered))
            assert "X-Fnmedia-Folder-State" not in first.headers
            assert "X-Fnmedia-Folder-State" not in second.headers
    asyncio.run(exercise())


def test_empty_done_folder_is_complete_and_does_not_requery_after_backoff():
    """A persisted, current-epoch empty DONE is final, not an endless refresh."""
    async def exercise():
        async with _audit_tasks():
            clock = FakeClock()
            sources = [_source("alpha"), _source("beta")]
            started = asyncio.Event()
            release = asyncio.Event()
            calls = []

            async def aggregate(*_args, **_kwargs):
                calls.append(list(sources))
                started.set()
                await release.wait()
                return _deliver(_result(sources, []), _kwargs)

            with _isolated_store() as store:
                # Bootstrap the title without a line so a legitimate all-empty
                # complete generation has metadata to persist against.
                store.merge_source_results(
                    GUID, "bootstrap", "provisional", 0, _metadata(), {},
                    reason="qa-empty-bootstrap",
                )
                with (
                    _folder_task_state_loop_safe(sources, clock) as state,
                    patch.object(appmod, "_aggregate_briefs", side_effect=aggregate),
                    patch.object(appmod, "_vod_resume_index", return_value=0),
                    patch.object(appmod, "_xiaoya_available", return_value=False),
                    patch.object(appmod, "_vod_pansou_card", return_value=None),
                ):
                    task = appmod._schedule_folder_full_fallback(
                        GUID, "同名片", "",
                    )
                    assert task is not None
                    await asyncio.wait_for(started.wait(), timeout=1)
                    assert len(calls) == 1
                    release.set()
                    await asyncio.wait_for(task, timeout=1)
                    assert store.get_title_by_guid(GUID) is not None
                    assert GUID in state.done
                    assert store._folder_states[GUID]["phase"] == "complete"
                    assert store._titles[GUID]["lines"] == {}

                    # Even an already-expired retry marker must not reopen a
                    # legitimate DONE generation or call either provider again.
                    state.retry[(GUID, appmod._FOLDER_SOURCE_HASH)] = (clock.now - 1.0, 1.0)
                    clock.advance(3600)
                    first = await asyncio.wait_for(
                        appmod._vod_line_folder(
                            GUID, {"page": 1, "page_size": 24, "offset": 0},
                            clientmod.Client(kind="ios"),
                        ), timeout=1,
                    )
                    second = await asyncio.wait_for(
                        appmod._vod_line_folder(
                            GUID, {"page": 1, "page_size": 24, "offset": 0},
                            clientmod.Client(kind="ios"),
                        ), timeout=1,
                    )
                    assert len(calls) == 1, calls
                    for response in (first, second):
                        envelope = json.loads(response.body)
                        assert envelope["code"] == 0
                        payload = envelope["data"]
                        assert payload["total"] == 0
                        assert payload["list"] == []
                        assert "X-Fnmedia-Folder-State" not in response.headers
                        assert "Retry-After" not in response.headers
                    assert len(calls) == 1
                    assert store._folder_states[GUID]["phase"] == "complete"

    asyncio.run(exercise())


def load_tests(loader, standard_tests, _pattern):
    """Expose the former pytest free functions to the stdlib full-suite runner."""
    suite = unittest.TestSuite(standard_tests)
    for name in (
        "test_folder_view_reuses_all_source_producer_and_ignores_unrelated_t4_failure",
        "test_failed_final_degrades_lkg_and_backoff_allows_one_successful_retry",
        "test_source_hash_change_bypasses_failed_generation_backoff",
        "test_failed_final_without_lkg_is_not_a_fake_success",
        "test_cold_refresh_headers_and_second_pull_observes_completed_task",
        "test_partial_lkg_response_is_refreshing_no_store_and_keeps_lines",
        "test_complete_folder_paginates_after_global_sort_without_duplicates",
        "test_empty_done_folder_is_complete_and_does_not_requery_after_backoff",
    ):
        suite.addTest(unittest.FunctionTestCase(globals()[name], description=name))
    for outcome in ("complete", "failed", "no-match"):
        def exercise(outcome=outcome):
            _old_epoch_result_cannot_persist_or_overwrite_new_generation(outcome)
        exercise.__name__ = f"test_old_epoch_result_cannot_persist_{outcome}"
        suite.addTest(unittest.FunctionTestCase(exercise, description=exercise.__name__))
    return suite
