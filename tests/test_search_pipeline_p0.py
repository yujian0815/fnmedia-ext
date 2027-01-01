"""P0 search-pipeline contracts, with no real network or disk-store writes."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))
import app as appmod
import providers
import sourcehealth


def _source(sid: str, *, heavy: bool = False) -> dict:
    return {
        "id": sid,
        "name": sid,
        "kind": "t4" if heavy else "cms",
        "api": f"https://{sid}.invalid",
        "enabled": True,
        "flags": {"heavy": True, "slow": True} if heavy else {},
    }


def _title(source: dict, suffix: str, *, name: str = "Movie",
           year: str = "2024", episodes: int = 1):
    play_url = "#".join(
        f"第{i + 1}集$https://media.invalid/{suffix}/{i + 1}.mp4"
        for i in range(episodes)
    )
    return providers._map_vod({
        "vod_id": suffix,
        "vod_name": name,
        "vod_year": year,
        "vod_play_from": "线路A",
        "vod_play_url": play_url,
    }, source)


class _NullAsyncClient:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False


@contextmanager
def _aggregate_state(sources: list[dict], *, final_wait: float = 0.06):
    cache, inflight, progress, partial = {}, {}, {}, {}
    search_cache = {}
    safe_config = {
        "max_per_keyword": 100,
        "prefer_quality_source": False,
        "auto_best_source": False,
        "source_priority": {},
    }
    with patch.object(appmod, "_AGG_CACHE", cache), \
            patch.object(appmod, "_AGG_INFLIGHT", inflight), \
            patch.object(appmod, "_AGG_PROGRESS", progress), \
            patch.object(appmod, "_AGG_PARTIAL", partial), \
            patch.object(appmod, "_search_cache", search_cache), \
            patch.object(appmod, "_AGG_SOURCE_EPOCH", 0), \
            patch.object(appmod, "_FOLDER_SOURCE_HASH", ""), \
            patch.object(appmod, "_FOLDER_FULL_DONE", set()), \
            patch.object(appmod, "_FOLDER_SOURCE_SEEN", {}), \
            patch.object(appmod, "_SEARCH_FINAL_WAIT", final_wait), \
            patch.object(appmod, "_SEARCH_FULL_WAIT", final_wait), \
            patch.object(appmod, "_SEARCH_FIRST_SCREEN_WAIT", final_wait), \
            patch.object(appmod.config, "enabled_sources", return_value=sources), \
            patch.object(appmod.config, "peek", return_value=safe_config), \
            patch.object(appmod.config, "is_junk", return_value=False), \
            patch.object(appmod.store, "remember_merged", side_effect=lambda rows: rows), \
            patch.object(providers.netutil, "async_client",
                         side_effect=lambda *_a, **_kw: _NullAsyncClient()):
        yield SimpleNamespace(cache=cache, inflight=inflight, progress=progress,
                              partial=partial, search_cache=search_cache)


class AggregateTaskTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancelled_caller_second_call_joins_same_producer(self):
        sources = [_source("alpha"), _source("beta")]
        release, started = asyncio.Event(), asyncio.Event()
        calls = []

        async def search(_client, source, _keyword, **_kwargs):
            calls.append(source["id"])
            if len(calls) == 2:
                started.set()
            await release.wait()
            return []

        self.addCleanup(release.set)
        with _aggregate_state(sources) as state, \
                patch.object(providers, "search_source", side_effect=search):
            original_ensure = appmod._ensure_aggregate_task
            joined = asyncio.Event()
            producers = []

            def tracked_ensure(*args, **kwargs):
                result = original_ensure(*args, **kwargs)
                producers.append(result[1])
                if len(producers) == 2:
                    joined.set()
                return result

            with patch.object(appmod, "_ensure_aggregate_task",
                              side_effect=tracked_ensure):
                first = asyncio.create_task(appmod._aggregate_briefs(
                    "  Same   Query ", fast_only=True, soft_timeout=5.0))
                await asyncio.wait_for(started.wait(), 1.0)
                key = appmod._aggregate_key("same query", "fast")
                producer = state.inflight[key]
                with self.assertRaises((TimeoutError, asyncio.TimeoutError)):
                    await asyncio.wait_for(first, timeout=0.01)
                self.assertFalse(producer.done())
                self.assertFalse(producer.cancelled())

                second = asyncio.create_task(appmod._aggregate_briefs(
                    "same query", fast_only=True, soft_timeout=5.0))
                await asyncio.wait_for(joined.wait(), 1.0)
                self.assertEqual(len(producers), 2)
                self.assertTrue(all(task is producer for task in producers))
                self.assertIs(state.inflight[key], producer)
                self.assertEqual(sorted(calls), ["alpha", "beta"])
                release.set()
                result = await asyncio.wait_for(second, 1.0)

        self.assertTrue(result["final"])
        self.assertTrue(result["complete"])
        self.assertEqual(result["cache_control"], "public, max-age=120")
        self.assertEqual(sorted(calls), ["alpha", "beta"])
        self.assertIn(key, state.cache)

    async def test_twenty_normalized_callers_have_one_fanout(self):
        release, started, all_joined = asyncio.Event(), asyncio.Event(), asyncio.Event()
        calls, producers = [], []

        async def search(_client, source, _keyword, **_kwargs):
            calls.append(source["id"])
            started.set()
            await release.wait()
            return []

        self.addCleanup(release.set)
        with _aggregate_state([_source("only")]) as state, \
                patch.object(providers, "search_source", side_effect=search):
            original_ensure = appmod._ensure_aggregate_task

            def tracked_ensure(*args, **kwargs):
                result = original_ensure(*args, **kwargs)
                producers.append(result[1])
                if len(producers) == 20:
                    all_joined.set()
                return result

            # 20 个调用方逐个入场本身可能占满 2s 首屏预算（全量套件负载高时
            # 实测偶发 complete=false）；本用例只验证单飞扇出，不验证首屏时延，
            # 放宽预算避免把调度抖动误判成聚合回归。
            with patch.object(appmod, "_SEARCH_FIRST_SCREEN_WAIT", 10.0), \
                    patch.object(appmod, "_ensure_aggregate_task",
                                 side_effect=tracked_ensure):
                variants = [
                    "Same Query" if i % 3 == 0 else
                    "  same   query  " if i % 3 == 1 else "SAME QUERY"
                    for i in range(20)
                ]
                callers = [asyncio.create_task(appmod._aggregate_briefs(
                    text, fast_only=True, soft_timeout=5.0)) for text in variants]
                await asyncio.wait_for(all_joined.wait(), 1.0)
                await asyncio.wait_for(started.wait(), 1.0)
                self.assertEqual(calls, ["only"])
                self.assertEqual(len({id(task) for task in producers}), 1)
                self.assertEqual(len(state.inflight), 1)
                release.set()
                results = await asyncio.wait_for(asyncio.gather(*callers), 1.0)

        self.assertEqual(len(results), 20)
        self.assertTrue(all(item["complete"] for item in results))
        self.assertEqual(len({item["source_epoch"] for item in results}), 1)
        self.assertEqual(calls, ["only"])
        self.assertEqual(len(state.cache), 1)

    async def test_result_count_does_not_cancel_producer_and_partial_is_not_cached(self):
        sources = [_source("fast"), _source("slow", heavy=True)]
        slow_started, slow_cancelled = asyncio.Event(), asyncio.Event()
        seen_kwargs = {}

        async def search(_client, source, _keyword, **_kwargs):
            if source["id"] == "fast":
                return [_title(source, str(i), name=f"Bulk {i}") for i in range(25)]
            slow_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                slow_cancelled.set()
            return []

        original_search_all = providers.search_all

        async def tracked_search_all(*args, **kwargs):
            seen_kwargs.update(kwargs)
            return await original_search_all(*args, **kwargs)

        appmod._AGG_CACHE.clear()
        appmod._AGG_PARTIAL.clear()
        appmod._AGG_INFLIGHT.clear()
        appmod._AGG_PROGRESS.clear()
        self.addCleanup(appmod._AGG_CACHE.clear)
        self.addCleanup(appmod._AGG_PARTIAL.clear)
        self.addCleanup(appmod._AGG_INFLIGHT.clear)
        self.addCleanup(appmod._AGG_PROGRESS.clear)
        with _aggregate_state(sources, final_wait=0.5) as state, \
                patch.object(providers, "search_source", side_effect=search), \
                patch.object(providers, "search_all", side_effect=tracked_search_all):
            loop = asyncio.get_running_loop()
            started_at = loop.time()
            key, producer, progress = appmod._ensure_aggregate_task("Bulk")
            # 先确认慢源真的被派发出去（有人被挂住），再等生产者收尾；
            # 否则"慢源没被派发"与"预算到点"会混淆成同一个失败。
            await asyncio.wait_for(slow_started.wait(), 5.0)
            # 慢源永不返回：生产者必须靠预算收尾，而不是等它。上限放到 5s 只为
            # 在慢机器上不误判；"没等慢源"由 slow_cancelled + 未超时共同证明。
            await asyncio.wait_for(asyncio.shield(producer), 5.0)
            elapsed = loop.time() - started_at
            # A non-wait-full caller reads the final partial generation without
            # starting another producer or cancelling the one which just ended.
            result = await appmod._aggregate_briefs(
                "Bulk", fast_only=True, soft_timeout=0.1)

        self.assertLess(elapsed, 5.0)
        self.assertEqual(seen_kwargs["budget"], 0.5)
        self.assertEqual(seen_kwargs["early_min_wait"], 0.5)
        self.assertEqual(seen_kwargs["early_min_results"], 10 ** 9)
        self.assertTrue(slow_started.is_set())
        self.assertTrue(slow_cancelled.is_set())
        self.assertEqual(len(progress["results"]["fast"]), 25)
        # `final`/`failed_sources` 是**当次视图**的时序派生字段：这次实时读取会
        # 为 fast 作用域起一个新的 producer，拿到的是新视图，不能拿来断言
        # “刚收尾那一代”的终态。那一代的终态由下面 full 快照断言。
        # A source that never answers keeps the view partial: the fast scope is
        # only authoritative (and cacheable) once every source it fanned out to
        # has answered or failed.  A first screen never blocks on it.
        self.assertFalse(result["complete"])
        self.assertTrue(result["partial"])
        self.assertEqual(result["cache_control"], "no-store")
        # 实时读取拿到的是**新视图**：slow 属 full 作用域，不出现在 fast-only 视图的
        # failed_sources 里；slow 超时由下面的 full 快照断言，不在这里重复。
        # ... while the full-scope generation stays partial and never enters the
        # 120s authoritative cache (its own key is separate from the fast one).
        full = appmod._aggregate_snapshot(
            "Bulk", key, progress, maxn=None, fast_only=False, include_t4=True)
        self.assertTrue(full["final"])
        self.assertFalse(full["complete"])
        self.assertTrue(full["partial"])
        self.assertNotIn(key, state.cache)
        # the slow/heavy source is only visible in the full scope, and its
        # partial generation is what must not be cached authoritatively
        self.assertEqual(full["failed_sources"], {"slow": "timeout"})
        self.assertEqual(full["source_status"], {
            "fast": "success_rows", "slow": "timeout"})
        self.assertEqual(full["cache_control"], "no-store")
        # Neither scope is authoritative while a source hangs, so no 120s entry
        # exists for either key - a partial generation must never be cached.
        self.assertEqual(state.cache, {})

    async def test_search_waits_late_grace_for_missing_exact_title(self):
        """首屏没有目标片名时，多等一小段让慢源结果并入同一次搜索。"""
        sources = [_source("fast"), _source("slow", heavy=True)]

        async def search(_client, source, _keyword, **_kwargs):
            if source["id"] == "fast":
                return [_title(source, "other", name="Other")]
            await asyncio.sleep(0.2)
            return [_title(source, "target", name="Target Show")]

        with _aggregate_state(sources, final_wait=0.6) as _state, \
                patch.object(appmod, "_SEARCH_FIRST_SCREEN_WAIT", 0.05), \
                patch.object(appmod, "_SEARCH_LATE_GRACE", 0.5), \
                patch.object(providers, "search_source", side_effect=search):
            loop = asyncio.get_running_loop()
            started = loop.time()
            result = await appmod.online_search("Target Show", None)
            elapsed = loop.time() - started

        self.assertGreaterEqual(elapsed, 0.1)
        self.assertTrue(any("Target Show" in str(item.get("title") or "")
                            for item in result["items"]))

    async def test_search_skips_late_grace_when_title_already_covered(self):
        """宽词结果片名里已包含目标词时，不再为慢源多等。"""
        sources = [_source("fast"), _source("slow", heavy=True)]

        async def search(_client, source, _keyword, **_kwargs):
            if source["id"] == "fast":
                return [_title(source, "target", name="Target Show")]
            await asyncio.sleep(0.5)
            return [_title(source, "late", name="Late Result")]

        with _aggregate_state(sources, final_wait=0.6) as _state, \
                patch.object(appmod, "_SEARCH_FIRST_SCREEN_WAIT", 0.05), \
                patch.object(appmod, "_SEARCH_LATE_GRACE", 0.5), \
                patch.object(providers, "search_source", side_effect=search):
            loop = asyncio.get_running_loop()
            started = loop.time()
            result = await appmod.online_search("Target", None)
            elapsed = loop.time() - started

        self.assertLess(elapsed, 0.3)
        self.assertTrue(any("Target Show" in str(item.get("title") or "")
                            for item in result["items"]))

    async def test_online_search_caches_partial_and_complete_payload(self):
        partial = appmod.SearchResult({
            "items": [], "complete": False, "partial": True, "final": True,
            "cache_control": "no-store",
        })
        complete = appmod.SearchResult({
            "items": [], "complete": True, "partial": False, "final": True,
            "cache_control": "public, max-age=120",
        })
        with _aggregate_state([_source("only")]) as state, \
                patch.object(appmod, "_aggregate_briefs", side_effect=[partial, complete]) as aggregate:
            first = await appmod.online_search("Partial", None)
            self.assertEqual(first["cache_control"], "no-store")
            # 1.4.78 结果级缓存：partial 首屏也短 TTL 缓存，重复搜索
            # 稳定加速；producer 收口后命中判定自动换新快照。
            self.assertEqual(len(state.search_cache), 1)
            again = await appmod.online_search("Partial", None)
            self.assertEqual(again, first)
            self.assertEqual(aggregate.await_count, 1)
            second = await appmod.online_search("Complete", None)
            self.assertEqual(second["cache_control"], "public, max-age=120")
            self.assertEqual(len(state.search_cache), 2)
            third = await appmod.online_search("Complete", None)
            self.assertEqual(third, second)
            self.assertEqual(aggregate.await_count, 2)

    async def test_different_query_years_do_not_share_producer(self):
        calls = []

        async def search(_client, _source, keyword, **_kwargs):
            calls.append(keyword)
            return []

        with _aggregate_state([_source("only")]) as state, \
                patch.object(providers, "search_source", side_effect=search):
            old, new = await asyncio.wait_for(asyncio.gather(
                appmod._aggregate_briefs("Movie 2023", wait_complete=True),
                appmod._aggregate_briefs("Movie 2024", wait_complete=True)), 1.0)

        self.assertEqual(sorted(calls), ["Movie 2023", "Movie 2024"])
        self.assertEqual(len(state.cache), 2)
        self.assertEqual(old["source_epoch"], new["source_epoch"])
        self.assertTrue(old["complete"] and new["complete"])


class SearchFirstScreenBudgetConfigTests(unittest.TestCase):
    def test_budget_is_env_tunable_with_zero_change_default(self):
        src = Path(appmod.__file__).read_text(encoding="utf-8")
        self.assertIn("FNM_SEARCH_FIRST_SCREEN_WAIT", src)
        self.assertIn("min(6.0, max(0.2, float(", src)
        self.assertEqual(appmod._SEARCH_FIRST_SCREEN_WAIT, 2.0)


class ProviderIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def test_fast_source_schedules_while_all_eight_heavy_slots_are_blocked(self):
        heavy_sources = [_source(f"heavy-{i}", heavy=True) for i in range(10)]
        fast_source = _source("fast")
        heavy_started, fast_started, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        heavy_calls = []

        async def search(_client, source, _keyword, **_kwargs):
            if source["id"] == "fast":
                fast_started.set()
                return []
            heavy_calls.append(source["id"])
            if len(heavy_calls) == 8:
                heavy_started.set()
            await release.wait()
            return []

        progress = {}
        with patch.object(providers, "search_source", side_effect=search), \
                patch.object(providers.netutil, "async_client",
                             side_effect=lambda *_a, **_kw: _NullAsyncClient()):
            task = asyncio.create_task(providers.search_all(
                "Isolation", heavy_sources + [fast_source], progress=progress))
            try:
                await asyncio.wait_for(heavy_started.wait(), 1.0)
                self.assertEqual(len(heavy_calls), 8)
                await asyncio.wait_for(fast_started.wait(), 1.0)
                self.assertEqual(len(heavy_calls), 8)
            finally:
                release.set()
                result = await asyncio.wait_for(task, 1.0)

        self.assertEqual(result, [])
        self.assertEqual(len(heavy_calls), 10)
        self.assertEqual(progress["pending_sources"], [])
        self.assertEqual(progress["failed_sources"], {})
        self.assertEqual(set(progress["completed_sources"]),
                         {source["id"] for source in heavy_sources + [fast_source]})
        self.assertEqual(progress["source_status"]["fast"], "success_empty")


class RelevanceTests(unittest.IsolatedAsyncioTestCase):
    def test_badges_only_computed_for_returned_cards(self):
        low, high = _source("low"), _source("high")
        keep = _title(low, "keep", name="Keep", year="2024")
        drop = _title(high, "drop", name="Drop", year="2024")
        with patch.object(appmod.config, "peek", return_value={
                "prefer_quality_source": False, "auto_best_source": False,
                "source_priority": {}, "max_per_keyword": 1}), \
                patch.object(appmod, "_brief_line_flags",
                             return_value=("", None, set())) as flags:
            out = appmod._briefs_from_titles([keep, drop], "Keep", 1,
                                             [low, high], persist=False)
        self.assertEqual([item["title"] for item in out], ["Keep"])
        self.assertEqual(flags.call_count, 1)

    async def test_exact_year_then_exact_title_then_fuzzy_precedes_quality_and_maxn(self):
        low, high = _source("low"), _source("high")
        exact_year = _title(low, "exact-year", name="Target", year="2024", episodes=1)
        exact_other_year = _title(high, "exact-other", name="Target", year="2023", episodes=5)
        fuzzy = _title(high, "fuzzy", name="Target Remake", year="2024", episodes=5)

        def priority(source, _overrides):
            return 0 if source["id"] == "low" else 100

        def health(source_key, _now):
            return (0, 10.0, 1) if source_key.startswith("low:") else (10, 0.01, 0)

        with patch.object(appmod.config, "peek", return_value={
                "prefer_quality_source": True, "auto_best_source": True,
                "source_priority": {"high": 100, "low": 0}}), \
                patch.object(providers, "source_priority", side_effect=priority), \
                patch.object(sourcehealth, "weight", side_effect=health), \
                patch.object(appmod, "_brief_line_flags", return_value=("", None, set())):
            ordered = appmod._briefs_from_titles(
                [fuzzy, exact_other_year, exact_year], "Target 2024", 3,
                [low, high], persist=False)
            limited = appmod._briefs_from_titles(
                [fuzzy, exact_other_year, exact_year], "Target 2024", 2,
                [low, high], persist=False)

        self.assertEqual([(item["title"], item["year"]) for item in ordered], [
            ("Target", "2024"), ("Target", "2023"), ("Target Remake", "2024")])
        self.assertEqual([(item["title"], item["year"]) for item in limited], [
            ("Target", "2024"), ("Target", "2023")])


class YearlessLineMergeTests(unittest.TestCase):
    """加固/爬虫源缺年份时，线路必须并进唯一版本的正片卡（线路墙缺 TVBox 线）。"""

    def _briefs(self, titles, *, maxn=12, sources=None):
        with patch.object(appmod.config, "peek", return_value={
                "max_per_keyword": 12, "prefer_quality_source": False,
                "auto_best_source": False, "source_priority": {}}), \
                patch.object(appmod, "_brief_line_flags",
                             return_value=("", None, set())):
            return appmod._briefs_from_titles(
                titles, "泥面人", maxn, sources or [], persist=False)

    @staticmethod
    def _lines_of(briefs, title, year):
        for brief in briefs:
            if brief.get("title") == title and str(brief.get("year") or "") == year:
                return set((brief.get("lines") or {}).keys())
        return None

    def test_yearless_guard_lines_join_unique_year_card(self):
        cms, guard = _source("cms"), _source("guard", heavy=True)
        titles = [
            _title(cms, "cms-2026", name="泥面人", year="2026", episodes=2),
            _title(guard, "guard-noyear", name="泥面人", year="", episodes=2),
        ]
        briefs = self._briefs(titles)
        self.assertEqual(len(briefs), 1, [(b.get("title"), b.get("year")) for b in briefs])
        self.assertEqual(self._lines_of(briefs, "泥面人", "2026"),
                         {"cms::线路A", "guard::线路A"})

    def test_pseudo_year_merges_into_unique_year_card(self):
        cms, guard = _source("cms"), _source("guard", heavy=True)
        titles = [
            _title(cms, "cms-2026", name="泥面人", year="2026", episodes=2),
            _title(guard, "guard-latest", name="泥面人", year="最新", episodes=2),
        ]
        briefs = self._briefs(titles)
        self.assertEqual(len(briefs), 1, [(b.get("title"), b.get("year")) for b in briefs])
        self.assertIn("guard::线路A", self._lines_of(briefs, "泥面人", "2026"))

    def test_yearless_merge_survives_maxn_truncation(self):
        cms, guard, other = _source("cms"), _source("guard", heavy=True), _source("other")
        titles = [
            _title(cms, "cms-2026", name="泥面人", year="2026", episodes=1),
            _title(guard, "guard-noyear", name="泥面人", year="", episodes=1),
            _title(other, "other-2024", name="泥面人外传", year="2024", episodes=3),
        ]
        briefs = self._briefs(titles, maxn=2)
        self.assertIn("guard::线路A", self._lines_of(briefs, "泥面人", "2026"))

    def test_two_real_years_never_absorb_yearless(self):
        cms, guard = _source("cms"), _source("guard", heavy=True)
        titles = [
            _title(cms, "cms-2026", name="泥面人", year="2026", episodes=1),
            _title(cms, "cms-2019", name="泥面人", year="2019", episodes=1),
            _title(guard, "guard-noyear", name="泥面人", year="", episodes=1),
        ]
        briefs = self._briefs(titles)
        self.assertNotIn("guard::线路A", self._lines_of(briefs, "泥面人", "2026") or set())
        self.assertNotIn("guard::线路A", self._lines_of(briefs, "泥面人", "2019") or set())
        self.assertIn("guard::线路A", self._lines_of(briefs, "泥面人", "") or set())


if __name__ == "__main__":
    unittest.main()
