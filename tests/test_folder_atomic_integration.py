"""Folder 搜索快照到 Store 原子代际提交的集成回归。"""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "proxy"))

import app as appmod
import store as storemod


def _line(source: str, number: int = 1) -> dict:
    return {f"{source}::m3u8": [{
        "title": f"第{number:02d}集", "url": f"https://{source}.test/v{number}.m3u8",
        "direct": True,
    }]}


def _brief(source: str, year: str = "2026", number: int = 1) -> dict:
    return {"title": "片", "year": year, "type_name": "电视剧",
            "lines": _line(source, number)}


class _ProducerStub:
    """模拟 producer：既返回快照，也按 D5 契约把 sources/source_status 交给提交层。

    真实 `_aggregate_briefs` 在返回前填充 `progress_out`；这里打桩绕过它，因此必须
    自己填，否则提交层只能看到空 sources（那是本批要修掉的旧缺陷形状）。
    """

    def __init__(self, result):
        self.result = result
        self.await_count = 0

    async def __call__(self, *args, **kwargs):
        self.await_count += 1
        box = kwargs.get("progress_out")
        if box is not None:
            snapshot = self.result
            box["sources"] = dict(snapshot.get("sources") or {})
            box["source_status"] = dict(snapshot.get("source_status") or {})
        return self.result


class FolderAtomicIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state_patch = patch.object(storemod, "_STATE", Path(self.temp.name) / "titles.json")
        self.state_patch.start()
        self.addCleanup(self.state_patch.stop)
        self.store = storemod.Store()
        self.store._closing = True
        self.writer_patch = patch.object(self.store, "_ensure_writer", lambda: None)
        self.writer_patch.start()
        self.addCleanup(self.writer_patch.stop)
        self.store_patch = patch.object(appmod, "store", self.store)
        self.store_patch.start()
        self.addCleanup(self.store_patch.stop)
        self.identity_patch = patch.object(appmod, "_inherit_lib_identity", lambda _g, _b: None)
        self.identity_patch.start()
        self.addCleanup(self.identity_patch.stop)
        self.addCleanup(self.store.close)

    @staticmethod
    def progress(statuses: dict[str, str]) -> dict:
        return {
            "sources": {source: {"id": source, "kind": "cms"} for source in statuses},
            "source_status": dict(statuses),
        }

    def commit(self, revision: int, briefs: list[dict], statuses: dict[str, str],
               phase: str = "provisional"):
        progress = self.progress(statuses)
        return appmod._commit_folder_generation(
            "og", "片", "", briefs,
            sources=progress["sources"],
            source_status=progress["source_status"],
            source_hash="hash-a", phase=phase, revision=revision,
            reason="integration-test")

    def test_provisional_complete_and_lkg_never_shrink_lines(self):
        first = self.commit(1, [_brief("alpha")], {"alpha": "success_rows", "beta": "pending"})
        self.assertTrue(first["accepted"])
        self.assertEqual(set(first["brief"]["lines"]), {"alpha::m3u8"})
        self.assertNotIn("beta", first["sources"])

        final = self.commit(2, [_brief("alpha"), _brief("beta")], {
            "alpha": "success_rows", "beta": "success_rows"}, phase="complete")
        self.assertTrue(final["accepted"])
        self.assertEqual(set(final["brief"]["lines"]), {"alpha::m3u8", "beta::m3u8"})
        late = self.commit(1, [_brief("alpha", number=9)], {"alpha": "success_rows"})
        self.assertFalse(late["accepted"])
        self.assertEqual(set(late["brief"]["lines"]), {"alpha::m3u8", "beta::m3u8"})

        degraded = self.commit(3, [_brief("beta", number=2)], {
            "alpha": "timeout", "beta": "success_rows"}, phase="complete")
        self.assertTrue(degraded["degraded"])
        self.assertTrue(degraded["retry"])
        self.assertEqual(degraded["brief"]["lines"]["alpha::m3u8"][0]["title"], "第01集")
        self.assertEqual(degraded["brief"]["lines"]["beta::m3u8"][0]["title"], "第02集")

    def test_pending_and_ambiguous_years_do_not_write_negative_or_empty_title(self):
        ambiguous = self.commit(1, [_brief("alpha", "2024"), _brief("beta", "2026")], {
            "alpha": "success_rows", "beta": "success_rows"})
        self.assertIsNone(ambiguous)
        self.assertIsNone(self.store.get_title_by_guid("og"))
        self.assertFalse(self.store.folder_negative_hit("hash-a", "alpha", "片"))

        pending = self.commit(2, [], {"alpha": "pending"})
        self.assertIsNone(pending)
        self.assertIsNone(self.store.get_title_by_guid("og"))

    def test_success_empty_is_scoped_to_one_source(self):
        self.commit(1, [_brief("alpha"), _brief("beta")], {
            "alpha": "success_rows", "beta": "success_rows"}, phase="complete")
        emptied = self.commit(2, [_brief("beta")], {
            "alpha": "success_empty", "beta": "success_rows"}, phase="complete")
        self.assertNotIn("alpha::m3u8", emptied["brief"]["lines"])
        self.assertIn("beta::m3u8", emptied["brief"]["lines"])
        self.assertTrue(self.store.folder_negative_hit("hash-a", "alpha", "片"))
        self.assertFalse(self.store.folder_negative_hit("hash-a", "beta", "片"))

    def test_disabled_and_deleted_sources_are_removed_but_manual_lines_survive(self):
        manual_x = {"xiaoya::小雅网盘": [{"title": "正片", "url": "xiaoya://manual"}]}
        manual_p = {"pansou::网盘": [{"title": "正片", "url": "pansou://manual"}]}
        seeded = self.commit(1, [
            _brief("alpha"), _brief("beta"),
            {"title": "片", "year": "2026", "lines": manual_x},
            {"title": "片", "year": "2026", "lines": manual_p},
        ], {"alpha": "success_rows", "beta": "success_rows",
            "xiaoya": "success_rows", "pansou": "success_rows"}, phase="complete")
        self.assertEqual(len(seeded["brief"]["lines"]), 4)

        # 禁用 beta：它不在当前enabled/progress中，也必须显式提交disabled。
        with patch.object(appmod.config, "enabled_sources", return_value=[{"id": "alpha"}]):
            disabled = self.commit(2, [_brief("alpha")], {"alpha": "success_rows"},
                                   phase="complete")
        self.assertNotIn("beta::m3u8", disabled["brief"]["lines"])
        self.assertIn("alpha::m3u8", disabled["brief"]["lines"])
        self.assertIn("xiaoya::小雅网盘", disabled["brief"]["lines"])
        self.assertIn("pansou::网盘", disabled["brief"]["lines"])

        # 删除最后普通CMS同样清理；两条手动线不属于搜索代际，必须保留。
        with patch.object(appmod.config, "enabled_sources", return_value=[]):
            deleted = self.commit(3, [], {}, phase="complete")
        self.assertNotIn("alpha::m3u8", deleted["brief"]["lines"])
        self.assertIn("xiaoya::小雅网盘", deleted["brief"]["lines"])
        self.assertIn("pansou::网盘", deleted["brief"]["lines"])

    def test_t4_failures_do_not_block_cms_view_completion(self):
        progress = {
            "sources": {"cms": {"id": "cms", "kind": "cms"},
                        "t4": {"id": "t4", "kind": "t4"}},
            "results": {"cms": [], "t4": []},
            "completed_sources": ["cms"],
            "pending_sources": ["t4"],
            "failed_sources": {"t4": "error"},
            "source_status": {"cms": "success_empty", "t4": "error"},
            "final": False,
        }
        view = appmod._aggregate_snapshot("片", ("片", 1), progress, maxn=12,
                                          fast_only=False, include_t4=False)
        self.assertTrue(view["final"])
        self.assertTrue(view["complete"])
        self.assertEqual(view["pending_sources"], [])
        self.assertEqual(view["failed_sources"], {})
        full = appmod._aggregate_snapshot("片", ("片", 1), progress, maxn=12,
                                          fast_only=False, include_t4=True)
        self.assertFalse(full["complete"])

    async def test_old_source_epoch_producer_never_persists(self):
        appmod._AGG_CACHE.clear()
        appmod._AGG_PARTIAL.clear()
        appmod._AGG_INFLIGHT.clear()
        appmod._AGG_PROGRESS.clear()
        started = asyncio.Event()
        release = asyncio.Event()

        async def search(*args, **kwargs):
            started.set()
            await release.wait()
            return []

        with patch.object(appmod.providers, "search_all", side_effect=search), \
                patch.object(appmod.store, "remember_merged") as persist:
            _key, task, _progress = appmod._ensure_aggregate_task("旧代")
            await started.wait()
            appmod._AGG_SOURCE_EPOCH += 1
            appmod._FOLDER_SOURCE_HASH = "new-source-hash"
            release.set()
            await task
        persist.assert_not_called()

    async def test_failed_final_uses_bounded_retry_and_keeps_lkg(self):
        self.commit(1, [_brief("cms")], {"cms": "success_rows"}, phase="complete")
        failed = appmod.SearchResult({
            "items": [], "final": True, "complete": False,
            "sources": {"cms": {"id": "cms", "kind": "cms"}},
            "source_status": {"cms": "timeout"},
            "completed_sources": [], "pending_sources": [],
            "failed_sources": {"cms": "timeout"},
        })
        with patch.object(appmod, "_aggregate_briefs", new=_ProducerStub(failed)) as search:
            first = appmod._schedule_folder_full_fallback("og", "片", "2026", force=True)
            self.assertIsNotNone(first)
            await first
            self.assertIn("cms::m3u8", self.store.get_title_by_guid("og")["lines"])
            second = appmod._schedule_folder_full_fallback("og", "片", "2026", force=True)
            if second is not None:  # pre-fix behavior: an immediate second full fan-out
                await second
            self.assertIsNone(second)
            self.assertEqual(search.await_count, 1)

    async def test_cold_wall_is_explicitly_refreshing_without_auto_repull(self):
        with patch.object(appmod.store, "get_title_by_guid", return_value=None), \
                patch.object(appmod, "ensure_folder_bound", new=AsyncMock(return_value=None)), \
                patch.object(appmod.chart_cache, "get_guid", return_value=None), \
                patch.object(appmod.catalog, "find_brief_by_guid", return_value=None), \
                patch.object(appmod, "_XIAOYA_MAN_EPS", {}), \
                patch.object(appmod, "_PANSOU_MEDIA_MAP", {}), \
                patch.object(appmod, "_vod_pansou_card", return_value=None), \
                patch.object(appmod, "_xiaoya_available", return_value=False):
            response = await appmod._vod_line_folder("og", {}, None)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers.get("x-fnmedia-folder-state"), "refreshing")
        self.assertEqual(response.headers.get("retry-after"), "1")
        self.assertEqual(response.headers.get("cache-control"), "no-store")
        payload = json.loads(response.body)
        self.assertEqual(payload["data"]["total"], 0)
        self.assertEqual(payload["data"]["list"], [])
    async def test_done_empty_wall_is_complete_and_never_requeries_same_epoch(self):
        guid = "empty-og"
        source = {"id": "cms", "kind": "cms", "api": "https://cms.invalid"}
        empty = appmod.SearchResult({
            "items": [], "final": True, "complete": True,
            "sources": {"cms": source}, "source_status": {"cms": "success_empty"},
            "completed_sources": ["cms"], "pending_sources": [], "failed_sources": {},
        })
        with patch.object(appmod, "_FOLDER_BIND_FUT", {}), \
                patch.object(appmod, "_FOLDER_FULL_FB", set()), \
                patch.object(appmod, "_FOLDER_FULL_TASKS", {}), \
                patch.object(appmod, "_FOLDER_FULL_TASK_SOURCES", {}), \
                patch.object(appmod, "_FOLDER_FULL_DONE", set()), \
                patch.object(appmod, "_FOLDER_SOURCE_SEEN", {}), \
                patch.object(appmod, "_FOLDER_DEGRADED_RETRY", {}), \
                patch.object(appmod, "_FOLDER_SOURCE_HASH", ""), \
                patch.object(appmod.config, "enabled_sources", return_value=[source]), \
                patch.object(appmod, "_folder_title_hint", return_value="片"), \
                patch.object(appmod.chart_cache, "get_guid",
                             return_value={"title": "片", "year": "2026"}), \
                patch.object(appmod, "_aggregate_briefs", new=_ProducerStub(empty)) as search:
            first_bind = appmod._start_folder_bind(guid)
            self.assertIsNone(await first_bind)
            for _ in range(20):
                if guid in appmod._FOLDER_FULL_DONE:
                    break
                await asyncio.sleep(0)
            self.assertIn(guid, appmod._FOLDER_FULL_DONE)
            self.assertIsNone(self.store.get_title_by_guid(guid))
            completed_calls = search.await_count
            responses = []
            for round_no in range(3):
                if round_no == 2:  # even an expired degraded backoff cannot revive a DONE empty wall
                    key = (guid, appmod._FOLDER_SOURCE_HASH)
                    appmod._FOLDER_DEGRADED_RETRY[key] = (__import__("time").monotonic() - 1, 1.0)
                responses.append(await appmod._vod_line_folder(guid, {}, None))
                for _ in range(4):
                    await asyncio.sleep(0)
            self.assertEqual(search.await_count, completed_calls)
            for response in responses:
                # Starlette always supplies entity headers; the contract under
                # test is the absence of folder refresh/retry/no-store headers.
                self.assertNotIn("x-fnmedia-folder-state", response.headers)
                self.assertNotIn("retry-after", response.headers)
                self.assertNotEqual(response.headers.get("cache-control"), "no-store")
                self.assertEqual(json.loads(response.body)["data"]["total"], 0)

    async def test_degraded_final_marks_done_and_retry_merges_new_line(self):
        guid = "deg-og"
        source = {"id": "cms", "kind": "cms", "api": "https://cms.invalid"}
        slow = {"id": "slow", "kind": "cms", "api": "https://slow.invalid"}
        failed = appmod.SearchResult({
            "items": [{"guid": guid, "title": "片", "year": "2026", "type_name": "电视剧",
                       "lines": _line("cms")}],
            "final": True, "complete": False,
            "sources": {"cms": source, "slow": slow},
            "source_status": {"cms": "success_rows", "slow": "timeout"},
            "completed_sources": ["cms"], "pending_sources": [],
            "failed_sources": {"slow": "timeout"},
        })
        healed = appmod.SearchResult({
            "items": [{"guid": guid, "title": "片", "year": "2026", "type_name": "电视剧",
                       "lines": {**_line("cms"), **_line("slow")}}],
            "final": True, "complete": True,
            "sources": {"cms": source, "slow": slow},
            "source_status": {"cms": "success_rows", "slow": "success_rows"},
            "completed_sources": ["cms", "slow"], "pending_sources": [],
            "failed_sources": {},
        })
        with patch.object(appmod, "_FOLDER_FULL_FB", set()), \
                patch.object(appmod, "_FOLDER_FULL_TASKS", {}), \
                patch.object(appmod, "_FOLDER_FULL_TASK_SOURCES", {}), \
                patch.object(appmod, "_FOLDER_FULL_DONE", set()) as done, \
                patch.object(appmod, "_FOLDER_DONE_DEGRADED", set()) as degraded, \
                patch.object(appmod, "_FOLDER_SOURCE_SEEN", {}), \
                patch.object(appmod, "_FOLDER_DEGRADED_RETRY", {}) as retry, \
                patch.object(appmod, "_AGG_CACHE", {}), \
                patch.object(appmod, "_AGG_PARTIAL", {}), \
                patch.object(appmod, "_AGG_INFLIGHT", {}), \
                patch.object(appmod, "_AGG_PROGRESS", {}), \
                patch.object(appmod.config, "enabled_sources",
                             return_value=[source, slow]), \
                patch.object(appmod, "_aggregate_briefs",
                             new=_ProducerStub(failed)) as search:
            task = appmod._schedule_folder_full_fallback(guid, "片", "2026", force=True)
            self.assertIsNotNone(task)
            await task
            self.assertIn(guid, done)
            # A permanently failing source must not leave the wall refreshing.
            self.assertIn(guid, degraded)
            self.assertEqual(search.await_count, 1)
            headers = appmod._folder_response_headers(guid, 1)
            self.assertNotIn("X-Fnmedia-Folder-State", headers)
            self.assertNotIn("Retry-After", headers)
            self.assertIn(f"cms::m3u8", self.store.get_title_by_guid(guid)["lines"])
            first_revision = self.store._folder_states[guid]["revision"]
            # Inside the backoff window there is no second full fan-out.
            self.assertIsNone(appmod._schedule_folder_full_fallback(
                guid, "片", "2026"))
            self.assertEqual(search.await_count, 1)
            # After the window the failed source is retried and its line merged in.
            key = (guid, appmod._FOLDER_SOURCE_HASH)
            retry[key] = (0.0, 1.0)
            search.result = healed
            retried = appmod._schedule_folder_full_fallback(guid, "片", "2026")
            self.assertIsNotNone(retried)
            await retried
            self.assertEqual(search.await_count, 2)
            lines = self.store.get_title_by_guid(guid)["lines"]
            self.assertIn("cms::m3u8", lines)
            self.assertIn("slow::m3u8", lines)
            self.assertGreater(self.store._folder_states[guid]["revision"],
                               first_revision)
            self.assertNotIn(guid, degraded)

    async def test_catalog_only_guid_opens_locally_and_plays(self):
        brief = {"guid": "cat-guid", "title": "红果库片", "year": "2026",
                 "type_name": "电影", "poster": "",
                 "lines": _line("hongguo")}
        started = []
        with patch.object(appmod.catalog, "find_brief_by_guid",
                          return_value=brief), \
                patch.object(appmod, "_start_folder_bind",
                             side_effect=lambda g: started.append(g)):
            response = await appmod.item_detail(
                "cat-guid", _request())
        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.body)
        self.assertEqual(payload["code"], 0)
        self.assertEqual(payload["data"]["title"], "红果库片")
        self.assertEqual(payload["data"]["can_play"], 1)
        self.assertEqual(started, ["cat-guid"])
        # The catalog brief is now in the store, so the play chain resolves it:
        # media/video hashes map back to the real line, not to official forward.
        self.assertIsNotNone(self.store.get_title_by_guid("cat-guid"))
        media = storemod.media_guid("cat-guid")
        target = self.store.resolve_media_guid(media)
        self.assertIsNotNone(target)
        self.assertEqual(target.get("line"), "hongguo::m3u8")
        self.assertTrue(target.get("url"))

    async def test_partial_search_generation_persists_cards_for_opening(self):
        source = {"id": "cms", "kind": "cms", "api": "https://cms.invalid"}
        progress = {
            "sources": {"cms": source},
            "source_status": {"cms": "success_rows"},
            "completed_sources": ["cms"], "pending_sources": [],
            "failed_sources": {"dead": "timeout"},
            "source_hash": appmod._FOLDER_SOURCE_HASH,
        }
        brief = {"guid": "search-g1", "title": "片", "year": "2026",
                 "type_name": "电影", "lines": _line("cms")}
        # A partial final (one permanently dead source) must still be openable.
        appmod._persist_search_briefs([brief], progress, complete=False)
        rec = self.store.get_title_by_guid("search-g1")
        self.assertIsNotNone(rec)
        self.assertIn("cms::m3u8", rec["lines"])
        response = await appmod.item_detail("search-g1", _request())
        payload = json.loads(response.body)
        self.assertEqual(payload["code"], 0)
        self.assertEqual(payload["data"]["can_play"], 1)
        self.assertEqual(payload["data"]["play_item_guid"], "search-g1")


def _request():
    from starlette.requests import Request
    return Request({"type": "http", "method": "GET", "path": "/v/api/v1/item/cat-guid",
                    "headers": [(b"user-agent", b"Dalvik/2.1.0")],
                    "query_string": b"", "server": ("fnmedia.test", 80),
                    "client": ("127.0.0.1", 1234), "scheme": "http"})


if __name__ == "__main__":
    unittest.main()
