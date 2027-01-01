"""搜索→打开链 / 线路墙 DONE-with-degraded / 独立库 catalog 兜底 P0 回归。

确定性、零网络、零磁盘副作用：所有源都用脚本化 ``providers.search_all`` 夹具，
媒体清单与分片用可 patch 的 ``_fetch_playlist`` / ``ext_get_stream_retry`` 假上游。

覆盖契约（架构 A+B+D，m01653/m01698/m01719）：

A. producer 身份 = (归一化 query, source_epoch, scope)。``scope="fast"`` 剔除
   heavy/guard/guard_native（永久失败的 guard 不得阻塞全局搜索完成），
   ``scope="full"`` 仍全源扇出以绑定 heavy/guard 活源线路。
B. 成功源 brief 按 source_epoch 落库（partial 也落库 → 卡片可打开），但只有
   全源成功且仍属当前代际的最终态才进 120s 权威缓存；partial 一律 no-store+refetch。
D. 线路墙 FULL_DONE = 本代全部源到终态（成功/失败/超时）；失败→DONE-with-degraded
   停止 refreshing，指数退避窗口内禁止重复全源扇出，重试成功按 revision 增量并线，
   旧代际 persist 一律拒绝；timeout/error 只保 LKG，不删可用线路。
E. 独立库/榜单 catalog 卡片（从未进 store、无 folder 前缀的 plain guid）在
   item_detail 中走本地 catalog 兜底：纯本地零网络、非阻塞触发绑定、can_play 依
   lines 有无；catalog 未命中才官方透传（501/code=5000 保持原样）。

运行：
    .botharness/fnmedia-test-audit/venv/bin/python -m unittest -v \
        tests.test_search_open_chain_qa
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, contextmanager
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from starlette.requests import Request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "proxy"))

import app as appmod  # noqa: E402
import client as clientmod  # noqa: E402
import providers  # noqa: E402
import store as storemod  # noqa: E402

WEB_UA = "trimemedia-web/1.0"
ANDROID_UA = "Dalvik/2.1.0 (Linux; U; Android 14) okhttp/4.9.0"

SAFE_CONFIG = {"max_per_keyword": 100, "prefer_quality_source": False,
               "auto_best_source": False, "source_priority": {},
               "direct_play_enabled": False}

TITLE = "测试片"
YEAR = "2026"
WALL_GUID = "search-open-chain-wall-og"

M3U8 = ("#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:5\n"
        "#EXTINF:5.0,\nhttps://cdn.invalid/seg1.ts\n"
        "#EXTINF:5.0,\nhttps://cdn.invalid/seg2.ts\n#EXT-X-ENDLIST\n")


def _source(sid, *, kind="cms", **flags):
    source = {"id": sid, "name": sid, "kind": kind, "enabled": True,
              "api": f"https://{sid}.invalid/api"}
    source.update(flags)
    return source


def _lines(sid, marker="01"):
    line = f"{sid}::m3u8"
    return {line: [{"title": f"第{marker}集", "direct": True,
                    "url": f"https://{sid}.invalid/{marker}.m3u8"}]}


def _brief(sid, marker="01", *, title=TITLE):
    return {"title": title, "year": YEAR, "type_name": "电视剧",
            "lines": _lines(sid, marker)}


def _title(source, suffix):
    return providers._map_vod({
        "vod_id": suffix, "vod_name": TITLE, "vod_year": YEAR,
        "vod_play_from": "m3u8",
        "vod_play_url": f"第01集$https://{source['id']}.invalid/{suffix}.m3u8",
    }, source)


@contextmanager
def _isolated_store():
    """临时目录隔离 store 单例，绝不触碰真实缓存文件。"""
    with tempfile.TemporaryDirectory(prefix="fnmedia-search-chain-qa-") as temp:
        with patch.object(storemod, "_STATE", Path(temp) / "titles.json"):
            store = storemod.Store()
            store._closing = True
            with patch.object(store, "_ensure_writer", lambda: None), \
                    patch.object(appmod, "store", store), \
                    patch.object(appmod, "_inherit_lib_identity",
                                 lambda _g, _b: None):
                try:
                    yield store
                finally:
                    store.close()


class FakeClock:
    def __init__(self, now=1000.0):
        self.now = now

    def monotonic(self):
        return self.now

    def time(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@asynccontextmanager
async def _audit_tasks():
    """收尾派生任务；主断言失败时绝不掩盖原始异常。"""
    loop = asyncio.get_running_loop()
    before = set(asyncio.all_tasks())
    contexts = []
    previous = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: contexts.append(context))
    primary = None
    try:
        yield
    except BaseException as exc:  # noqa: BLE001
        primary = exc
        raise
    finally:
        await asyncio.sleep(0)
        current = asyncio.current_task()
        created = [t for t in asyncio.all_tasks()
                   if t not in before and t is not current]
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


@contextmanager
def _producer_state(sources, clock=None):
    """隔离所有聚合/线路墙/绑定全局状态，并冻结源集合（可在块内原地改）。"""
    fake_time = (SimpleNamespace(monotonic=clock.monotonic, time=clock.time)
                 if clock is not None else None)
    active = [
        patch.object(appmod, "_AGG_CACHE", {}),
        patch.object(appmod, "_AGG_INFLIGHT", {}),
        patch.object(appmod, "_AGG_PROGRESS", {}),
        patch.object(appmod, "_AGG_PARTIAL", {}),
        patch.object(appmod, "_AGG_SOURCE_EPOCH", 0),
        patch.object(appmod, "_FOLDER_SOURCE_HASH", ""),
        patch.object(appmod, "_FOLDER_FULL_DONE", set()),
        patch.object(appmod, "_FOLDER_DONE_DEGRADED", set()),
        patch.object(appmod, "_FOLDER_SOURCE_SEEN", {}),
        patch.object(appmod, "_FOLDER_DEGRADED_RETRY", {}),
        patch.object(appmod, "_FOLDER_FULL_FB", set()),
        patch.object(appmod, "_FOLDER_FULL_TASKS", {}),
        patch.object(appmod, "_FOLDER_FULL_TASK_SOURCES", {}),
        patch.object(appmod, "_FOLDER_BIND_FUT", {}),
        patch.object(appmod, "_FOLDER_REVISION", 0),
        patch.object(appmod.config, "enabled_sources",
                     side_effect=lambda: list(sources)),
        patch.object(appmod.config, "peek", return_value=SAFE_CONFIG),
        patch.object(appmod.config, "is_junk", return_value=False),
        patch.object(appmod, "_xiaoya_available", return_value=False),
        patch.object(appmod, "_pansou_available", return_value=False),
        patch.object(appmod.store, "remember_merged",
                     side_effect=lambda rows: rows),
    ]
    if fake_time is not None:
        active.append(patch.object(appmod, "_clock", fake_time))
        active.append(patch.object(storemod, "time", fake_time))
    for item in active:
        item.start()
    try:
        yield
    finally:
        for item in reversed(active):
            item.stop()


def _requests(path, *, body=None, ua=WEB_UA, query=b"", headers=None):
    scope = {"type": "http", "method": "POST" if body is not None else "GET",
             "path": path, "query_string": query, "scheme": "http",
             "server": ("internal", 80),
             "headers": [(b"user-agent", ua.encode()), (b"host", b"media.test")]
                        + list(headers or [])}
    payload = None
    if body is not None:
        payload = json.dumps(body).encode()
        scope["body"] = payload
    if payload is None:
        return Request(scope)

    delivered = {"done": False}

    async def receive():
        # play_info/play_play 走 await request.body()：必须给出真实 receive 通道。
        if not delivered["done"]:
            delivered["done"] = True
            return {"type": "http.request", "body": payload, "more_body": False}
        return {"type": "http.disconnect"}

    return Request(scope, receive=receive)


def _fill(progress, rows, status, returned):
    progress.update({
        "results": dict(rows),
        "completed_sources": [sid for sid, state in status.items()
                              if state in ("success_rows", "success_empty")],
        "pending_sources": [],
        "failed_sources": {sid: state for sid, state in status.items()
                           if state in ("timeout", "error")},
        "source_status": dict(status),
    })
    return returned


def _result(sources, items, status, *, final=True):
    failed = {sid: state for sid, state in status.items()
              if state in ("timeout", "error")}
    completed = [sid for sid, state in status.items()
                 if state in ("success_rows", "success_empty")]
    return appmod.SearchResult({
        "items": items, "final": final, "complete": final and not failed,
        "partial": bool(failed), "failed_sources": failed,
        "pending_sources": [], "completed_sources": completed,
        "sources": {str(s["id"]): s for s in sources},
        "source_status": dict(status),
    })


class _FakeUpstream:
    """流式分片上游：只实现 /seg 需要的 httpx 响应子集。"""

    def __init__(self, body, *, status=200, headers=None):
        self.status_code = status
        self.headers = headers or {
            "content-type": "video/mp2t",
            "content-length": str(len(body)),
        }
        self._body = body
        self.closed = False

    async def aiter_raw(self, _chunk=None):
        yield self._body

    async def aread(self):
        return self._body

    async def aclose(self):
        self.closed = True


async def _read_stream(response):
    chunks = []
    async for chunk in response.body_iterator:
        chunks.append(chunk if isinstance(chunk, bytes) else bytes(chunk))
    return b"".join(chunks)


class SearchProducerScopeTests(unittest.IsolatedAsyncioTestCase):
    """A/B：fast 与 full 两个 producer 的源集、完成度与落库语义。"""

    async def test_fast_scope_completes_and_opens_with_dead_guard_and_heavy(self):
        async with _audit_tasks():
            alpha = _source("alpha")
            heavy = _source("heavy_live", guard=True)
            guard = _source("guard_dead", guard_native=True)
            sources = [alpha, heavy, guard]
            seen = []

            async def search_all(_keyword, current, **kwargs):
                ids = [str(s["id"]) for s in current]
                seen.append(ids)
                progress = kwargs["progress"]
                row = _title(alpha, "fast")
                return _fill(progress, {"alpha": [row]},
                             {"alpha": "success_rows"}, [row])

            with _producer_state(sources), _isolated_store() as store, \
                    patch.object(appmod.providers, "search_all",
                                 side_effect=search_all):
                self.assertEqual(
                    [s["id"] for s in appmod._aggregate_sources()
                     if appmod._fast_source(s)], ["alpha"])
                result = await appmod._aggregate_briefs(
                    " 测试片 ", fast_only=True, include_t4=False,
                    wait_complete=False, soft_timeout=0.2)
                self.assertEqual(seen, [["alpha"]])
                self.assertTrue(result["final"])
                self.assertTrue(result["complete"])
                self.assertFalse(result["partial"])
                self.assertEqual(result["cache_control"], "public, max-age=120")
                self.assertFalse(result["refetch"])
                fast_key = appmod._aggregate_key(" 测试片 ", "fast")
                self.assertEqual(fast_key[2], "fast")
                self.assertEqual(fast_key[0], "测试片")
                self.assertIn(fast_key, appmod._AGG_CACHE)
                self.assertNotIn(fast_key, appmod._AGG_PARTIAL)

                items = list(result["items"])
                self.assertEqual(len(items), 1)
                guid = items[0]["guid"]
                stored = store.get_title_by_guid(guid)
                self.assertIsNotNone(stored)
                self.assertIn("alpha::m3u8", stored["lines"])

                boom = AsyncMock(side_effect=AssertionError("must not forward"))
                with patch.object(appmod, "forward_upstream", boom):
                    detail = await appmod.item_detail(
                        guid, _requests(f"/v/api/v1/item/get/{guid}",
                                        ua=ANDROID_UA))
                    play = await appmod.play_info(
                        _requests("/v/api/v1/play/info",
                                  body={"item_guid": guid}))
                self.assertEqual(detail.status_code, 200)
                self.assertEqual(json.loads(detail.body)["code"], 0)
                self.assertEqual(json.loads(play.body)["code"], 0)
                self.assertTrue(json.loads(play.body)["data"].get("media_guid"))
                boom.assert_not_called()

    async def test_full_scope_keeps_heavy_alive_and_epoch_change_invalidates(self):
        async with _audit_tasks():
            alpha = _source("alpha")
            heavy = _source("heavy_live", guard=True)
            sources = [alpha, heavy]

            async def search_all(_keyword, current, **kwargs):
                ids = {str(s["id"]) for s in current}
                progress = kwargs["progress"]
                pool = {"alpha": [_title(alpha, "full")],
                        "heavy_live": [_title(heavy, "heavy")]}
                rows = {sid: pool[sid] for sid in ids}
                return _fill(progress, rows,
                             {sid: "success_rows" for sid in ids},
                             [row for group in rows.values() for row in group])

            with _producer_state(sources), _isolated_store() as store, \
                    patch.object(appmod.providers, "search_all",
                                 side_effect=search_all):
                result = await appmod._aggregate_briefs(
                    "测试片", include_t4=False, wait_complete=True)
                self.assertTrue(result["complete"])
                guid = list(result["items"])[0]["guid"]
                lines = store.get_title_by_guid(guid)["lines"]
                self.assertIn("alpha::m3u8", lines)
                self.assertIn("heavy_live::m3u8", lines)
                full_key = appmod._aggregate_key("测试片", "full")
                self.assertIn(full_key, appmod._AGG_CACHE)
                before = dict(lines)

                sources.append(_source("gamma"))
                self.assertTrue(appmod._folder_sources_changed())
                self.assertNotEqual(appmod._aggregate_key("测试片", "full"),
                                    full_key)
                self.assertNotIn(full_key, appmod._AGG_CACHE)
                self.assertEqual(store.get_title_by_guid(guid)["lines"], before)

    async def test_partial_generation_is_never_authoritative_but_stays_openable(self):
        async with _audit_tasks():
            alpha = _source("alpha")
            guard = _source("guard_dead", guard_native=True)
            sources = [alpha, guard]

            async def search_all(_keyword, current, **kwargs):
                ids = {str(s["id"]) for s in current}
                progress = kwargs["progress"]
                row = _title(alpha, "partial")
                status = {sid: ("timeout" if sid == "guard_dead"
                                else "success_rows") for sid in ids}
                return _fill(progress, {"alpha": [row]}, status, [row])

            with _producer_state(sources), _isolated_store() as store, \
                    patch.object(appmod.providers, "search_all",
                                 side_effect=search_all):
                result = await appmod._aggregate_briefs(
                    "测试片", include_t4=False, wait_complete=True)
                self.assertTrue(result["final"])
                self.assertFalse(result["complete"])
                self.assertTrue(result["partial"])
                self.assertEqual(result["failed_sources"],
                                 {"guard_dead": "timeout"})
                self.assertEqual(result["cache_control"], "no-store")
                self.assertTrue(result["refetch"])
                full_key = appmod._aggregate_key("测试片", "full")
                self.assertNotIn(full_key, appmod._AGG_CACHE)
                self.assertIn(full_key, appmod._AGG_PARTIAL)

                guid = list(result["items"])[0]["guid"]
                self.assertIn("alpha::m3u8",
                              store.get_title_by_guid(guid)["lines"])
                self.assertNotIn(guid, appmod._FOLDER_FULL_DONE)
                self.assertNotIn(guid, appmod._FOLDER_DONE_DEGRADED)


class FolderDegradedWallTests(unittest.IsolatedAsyncioTestCase):
    """D：FULL_DONE / DONE-with-degraded 收敛、退避、增量并线与代际拒绝。"""

    async def test_wall_converges_degraded_then_retries_incrementally(self):
        async with _audit_tasks():
            clock = FakeClock()
            alpha = _source("alpha")
            heavy = _source("heavy_live", guard=True)
            guard = _source("guard_dead", guard_native=True)
            sources = [alpha, heavy, guard]
            calls = []

            async def aggregate(_title, _maxn, **kwargs):
                # v2：桩只补“producer 交付了逐源事实”这一层，folder 断言不变。
                out = kwargs.get("progress_out")
                if out is not None:
                    out["sources"] = {str(s["id"]): s for s in sources}
                calls.append(len(calls) + 1)
                if len(calls) == 1:
                    status = {"alpha": "success_rows",
                              "heavy_live": "success_rows",
                              "guard_dead": "timeout"}
                    if out is not None:
                        out["source_status"] = dict(status)
                    return _result(sources,
                                   [_brief("alpha", "02"),
                                    _brief("heavy_live")], status)
                status = {sid: "success_rows" for sid in
                          ("alpha", "heavy_live", "guard_dead")}
                if out is not None:
                    out["source_status"] = dict(status)
                return _result(sources,
                               [_brief("alpha", "03"),
                                _brief("heavy_live"),
                                _brief("guard_dead")], status)

            with _producer_state(sources, clock), _isolated_store() as store, \
                    patch.object(appmod, "_aggregate_briefs",
                                 side_effect=aggregate):
                task = appmod._schedule_folder_full_fallback(
                    WALL_GUID, TITLE, YEAR)
                self.assertIsNotNone(task)
                await asyncio.wait_for(task, 1)

                self.assertIn(WALL_GUID, appmod._FOLDER_FULL_DONE)
                self.assertIn(WALL_GUID, appmod._FOLDER_DONE_DEGRADED)
                self.assertEqual(appmod._folder_response_headers(WALL_GUID, 2), {})
                lines = store.get_title_by_guid(WALL_GUID)["lines"]
                self.assertIn("alpha::m3u8", lines)
                self.assertIn("heavy_live::m3u8", lines)
                self.assertNotIn("guard_dead::m3u8", lines)

                with patch.object(appmod, "_vod_line_card",
                                  side_effect=lambda b, ln, idx, p:
                                  {"type": "TV", "guid": "card"}):
                    wall = await appmod._vod_line_folder(
                        WALL_GUID, {}, clientmod.Client(kind="ios"))
                self.assertEqual(json.loads(wall.body)["data"]["total"], 2)
                self.assertNotIn("X-Fnmedia-Folder-State", wall.headers)
                self.assertNotIn("Retry-After", wall.headers)

                retry_key = (WALL_GUID, appmod._FOLDER_SOURCE_HASH)
                retry_at, delay = appmod._FOLDER_DEGRADED_RETRY[retry_key]
                self.assertGreaterEqual(delay, 1.0)
                self.assertGreater(retry_at, clock.now)
                revision_after_first = appmod._FOLDER_REVISION

                self.assertIsNone(appmod._schedule_folder_full_fallback(
                    WALL_GUID, TITLE, YEAR))
                self.assertEqual(len(calls), 1)

                clock.advance(3600)
                retry = appmod._schedule_folder_full_fallback(
                    WALL_GUID, TITLE, YEAR)
                self.assertIsNotNone(retry)
                await asyncio.wait_for(retry, 1)
                self.assertEqual(len(calls), 2)
                self.assertGreater(appmod._FOLDER_REVISION,
                                   revision_after_first)
                lines = store.get_title_by_guid(WALL_GUID)["lines"]
                self.assertIn("guard_dead::m3u8", lines)
                self.assertIn("alpha::m3u8", lines)
                self.assertEqual(lines["alpha::m3u8"][0]["title"], "第03集")
                self.assertIn(WALL_GUID, appmod._FOLDER_FULL_DONE)
                self.assertNotIn(WALL_GUID, appmod._FOLDER_DONE_DEGRADED)
                self.assertNotIn(retry_key, appmod._FOLDER_DEGRADED_RETRY)
                self.assertEqual(appmod._folder_response_headers(WALL_GUID, 3), {})

                sources.append(_source("delta"))
                self.assertTrue(appmod._folder_sources_changed())
                self.assertNotIn(WALL_GUID, appmod._FOLDER_FULL_DONE)
                self.assertNotIn(WALL_GUID, appmod._FOLDER_DONE_DEGRADED)
                self.assertFalse(appmod._FOLDER_DEGRADED_RETRY)
                headers = appmod._folder_response_headers(WALL_GUID, 3)
                self.assertEqual(headers.get("X-Fnmedia-Folder-State"),
                                 "refreshing")
                self.assertEqual(headers.get("Cache-Control"), "no-store")

                current_hash = appmod._FOLDER_SOURCE_HASH
                old = store.merge_source_results(
                    WALL_GUID, "hash-stale", "complete", 0,
                    {"guid": WALL_GUID, "title": TITLE, "year": YEAR},
                    {"alpha": {"status": "success_rows",
                               "lines": _lines("alpha", "99")}},
                    reason="qa-stale-generation")
                self.assertFalse(old["accepted"])
                before = dict(store.get_title_by_guid(WALL_GUID)["lines"])
                degraded = store.merge_source_results(
                    WALL_GUID, current_hash, "complete",
                    appmod._next_folder_revision(),
                    {"guid": WALL_GUID, "title": TITLE, "year": YEAR},
                    {"alpha": {"status": "timeout"}},
                    reason="qa-lkg-timeout")
                self.assertTrue(degraded["degraded"])
                self.assertEqual(store.get_title_by_guid(WALL_GUID)["lines"],
                                 before)

    async def test_search_persist_partial_keeps_folder_bound_heavy_lines(self):
        async with _audit_tasks():
            alpha = _source("alpha")
            heavy = _source("heavy_live", guard=True)
            sources = [alpha, heavy]

            async def aggregate(_title, _maxn, **kwargs):
                out = kwargs.get("progress_out")
                status = {sid: "success_rows" for sid in
                          ("alpha", "heavy_live")}
                if out is not None:
                    out["sources"] = {str(s["id"]): s for s in sources}
                    out["source_status"] = dict(status)
                return _result(sources,
                               [_brief("alpha"), _brief("heavy_live")],
                               status)

            with _producer_state(sources), _isolated_store() as store, \
                    patch.object(appmod, "_aggregate_briefs",
                                 side_effect=aggregate):
                await asyncio.wait_for(appmod._schedule_folder_full_fallback(
                    WALL_GUID, TITLE, YEAR), 1)
                self.assertIn("heavy_live::m3u8",
                              store.get_title_by_guid(WALL_GUID)["lines"])

                progress = {"sources": {str(alpha["id"]): alpha},
                            "source_status": {"alpha": "success_rows"},
                            "source_hash": appmod._FOLDER_SOURCE_HASH}
                search_brief = dict(_brief("alpha", "05"), guid=WALL_GUID)
                appmod._persist_search_briefs(
                    [search_brief], progress, complete=False)
                lines = store.get_title_by_guid(WALL_GUID)["lines"]
                self.assertIn("heavy_live::m3u8", lines)
                self.assertEqual(lines["alpha::m3u8"][0]["title"], "第05集")


class IndependentLibraryOpenTests(unittest.IsolatedAsyncioTestCase):
    """E：plain guid（红果等独立库/榜单卡）item_detail 本地 catalog 兜底。"""

    def _catalog_brief(self, guid, *, with_lines=True):
        brief = {"guid": guid, "title": TITLE, "year": YEAR,
                 "type_name": "电视剧", "catalog_cat": "tv",
                 "poster": "https://x.invalid/p.jpg"}
        if with_lines:
            brief["lines"] = _lines("hongguo")
        return brief

    async def test_catalog_hit_opens_locally_without_forward(self):
        guid = "4d9bfd4c92313a7591d4c2d90fa137f8"
        cb = self._catalog_brief(guid)
        boom = AsyncMock(side_effect=AssertionError("must not forward upstream"))
        with _producer_state([_source("hongguo", guard=True)]), \
                _isolated_store():
            with patch.object(appmod.catalog, "find_brief_by_guid",
                              return_value=cb), \
                    patch.object(appmod, "_start_folder_bind",
                                 return_value=object()) as bind, \
                    patch.object(appmod, "forward_upstream", boom):
                response = await appmod.item_detail(
                    guid, _requests(f"/v/api/v1/item/get/{guid}",
                                    ua=ANDROID_UA))
            self.assertEqual(json.loads(response.body)["code"], 0)
            data = json.loads(response.body)["data"]
            self.assertEqual(data["guid"], guid)
            self.assertEqual(data.get("title"), TITLE)
            self.assertEqual(data.get("can_play"), 1)
            bind.assert_called_once_with(guid)
            boom.assert_not_called()

    async def test_catalog_cold_card_is_honest_and_still_binds(self):
        guid = "cold-catalog-guid"
        cb = self._catalog_brief(guid, with_lines=False)
        with _producer_state([_source("hongguo", guard=True)]), \
                _isolated_store():
            with patch.object(appmod.catalog, "find_brief_by_guid",
                              return_value=cb), \
                    patch.object(appmod, "_start_folder_bind",
                                 return_value=object()) as bind, \
                    patch.object(appmod, "forward_upstream",
                                 AsyncMock(side_effect=AssertionError("forward"))):
                response = await appmod.item_detail(
                    guid, _requests(f"/v/api/v1/item/get/{guid}",
                                    ua=ANDROID_UA))
            data = json.loads(response.body)["data"]
            self.assertEqual(json.loads(response.body)["code"], 0)
            self.assertEqual(data.get("can_play"), 0)
            self.assertEqual(data.get("play_item_guid"), "")
            self.assertTrue(data.get("play_error"))
            bind.assert_called_once_with(guid)

    async def test_catalog_miss_keeps_transparent_upstream_passthrough(self):
        guid = "official-only-guid"
        forwarded = SimpleNamespace(status_code=501)
        forward = AsyncMock(return_value=forwarded)
        with _producer_state([_source("hongguo", guard=True)]), \
                _isolated_store():
            with patch.object(appmod.catalog, "find_brief_by_guid",
                              return_value=None), \
                    patch.object(appmod, "_start_folder_bind") as bind, \
                    patch.object(appmod, "forward_upstream", forward):
                response = await appmod.item_detail(
                    guid, _requests(f"/v/api/v1/item/get/{guid}",
                                    ua=ANDROID_UA))
            self.assertIs(response, forwarded)
            forward.assert_awaited_once()
            bind.assert_not_called()


class MediaByteChainTests(unittest.IsolatedAsyncioTestCase):
    """①：打开后清单改写 + /seg 分片按 Range 原字节中转（假上游真实字节）。"""

    def _picked(self):
        return {"url": "https://cdn.invalid/list.m3u8",
                "headers": {"Referer": "https://cdn.invalid"},
                "line": "alpha::m3u8", "index": 0, "online_guid": "og-qa",
                "m3u8": True}

    async def test_playlist_rewrites_to_proxy_segments(self):
        with patch.object(appmod, "_fetch_playlist",
                          new=AsyncMock(return_value=(
                              M3U8, "https://cdn.invalid/list.m3u8"))), \
                patch.object(appmod, "_resolve_if_needed", new=AsyncMock()), \
                patch.object(appmod, "_direct_eligible",
                             new=AsyncMock(return_value=False)), \
                patch.object(appmod.config, "peek", return_value=SAFE_CONFIG):
            body, _base = await appmod._build_playlist_body(
                "mg-qa", self._picked(),
                _requests("/v/media/online/mg-qa/main.m3u8",
                          query=b"index=0&line=alpha%3A%3Am3u8"))
        self.assertIn("/v/media/online/mg-qa/seg?u=", body)
        self.assertNotIn("https://cdn.invalid/seg1.ts", body)

    async def test_segment_relays_exact_bytes_with_range(self):
        payload = b"\x47" * 188 * 4 + b"\x00\x00\x01\xba"
        fake = _FakeUpstream(payload, status=206, headers={
            "content-type": "video/mp2t",
            "content-length": str(len(payload)),
            "content-range": f"bytes 0-{len(payload) - 1}/{len(payload)}",
        })
        captured = {}

        async def fake_get(request, url, headers, **kwargs):
            captured["url"] = url
            captured["headers"] = dict(headers)
            return fake

        src = "https://cdn.invalid/seg1.ts"
        with patch.object(appmod, "ext_get_stream_retry", new=fake_get), \
                patch.object(appmod, "_await_pending_chart", new=AsyncMock()), \
                patch.object(appmod, "_pick_episode",
                             return_value=self._picked()), \
                patch.object(appmod, "_xiaoya_available",
                             return_value=False):
            response = await appmod.hls_seg(
                "mg-qa", _requests(
                    "/v/media/online/mg-qa/seg",
                    query=appmod._seg_url(
                        "mg-qa", src, "index=0").split("?", 1)[1].encode(),
                    headers=[(b"range", b"bytes=0-1023")]))
        body = await _read_stream(response)
        self.assertEqual(body, payload)
        self.assertEqual(captured["url"], src)
        self.assertEqual(captured["headers"].get("Range"), "bytes=0-1023")
        self.assertTrue(fake.closed)


if __name__ == "__main__":
    unittest.main()
