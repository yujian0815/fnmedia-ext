"""D5 真回归：真实 producer 必须把逐源事实交给提交层。

这里把桩打在 producer **下游**（`providers.search_source`，逐源取数的位置），
所以 `_aggregate_briefs` 本身是真的在跑。断言两件事：
1. `progress_out["sources"]`/`["source_status"]` 由 producer 自己写入（不是调用方手填）；
2. 提交层确实消费到这些逐源事实，而不是从展示层对象里猜。

因此该文件在“producer 不交付 sources”的代码上是 RED（旧代码连 `progress_out`
这个参数都没有），在修复后才是 GREEN——顺序证据由这一条保证。
"""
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


def _source(sid: str) -> dict:
    return {
        "id": sid,
        "name": sid,
        "kind": "cms",
        "api": f"https://{sid}.invalid",
        "enabled": True,
        "flags": {},
    }


def _title(source: dict, suffix: str, *, name: str = "D5 Movie",
           year: str = "2024"):
    play_url = f"第1集$https://media.invalid/{suffix}/1.mp4"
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
def _aggregate_state(sources: list[dict]):
    cache, inflight, progress, partial = {}, {}, {}, {}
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
            patch.object(appmod, "_search_cache", {}), \
            patch.object(appmod, "_AGG_SOURCE_EPOCH", 0), \
            patch.object(appmod, "_FOLDER_SOURCE_HASH", ""), \
            patch.object(appmod, "_FOLDER_FULL_DONE", set()), \
            patch.object(appmod, "_FOLDER_SOURCE_SEEN", {}), \
            patch.object(appmod, "_SEARCH_FINAL_WAIT", 0.5), \
            patch.object(appmod, "_SEARCH_FIRST_SCREEN_WAIT", 0.5), \
            patch.object(appmod.config, "enabled_sources", return_value=sources), \
            patch.object(appmod.config, "peek", return_value=safe_config), \
            patch.object(appmod.config, "is_junk", return_value=False), \
            patch.object(appmod.store, "remember_merged",
                         side_effect=lambda rows: rows), \
            patch.object(providers.netutil, "async_client",
                         side_effect=lambda *_a, **_kw: _NullAsyncClient()):
        yield SimpleNamespace(cache=cache, progress=progress)


class D5ProducerDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_producer_fills_progress_out_with_real_source_status(self):
        sources = [_source("alpha"), _source("beta")]
        calls = []

        async def search(_client, source, _keyword, **_kwargs):
            calls.append(source["id"])
            if source["id"] == "alpha":
                return [_title(source, "alpha-1")]
            return []

        box: dict = {}
        with _aggregate_state(sources), \
                patch.object(providers, "search_source", side_effect=search):
            result = await asyncio.wait_for(
                appmod._aggregate_briefs("D5 Movie", progress_out=box), 2.0)

        self.assertEqual(sorted(calls), ["alpha", "beta"])
        # 展示层对象不得携带内部逐源键。
        self.assertNotIn("sources", dict(result))
        # producer 自己交付：真实 source id + 真实终态。
        self.assertIn("sources", box,
                      "producer 未向 progress_out 交付逐源事实 sources")
        self.assertEqual(sorted(box["sources"]), ["alpha", "beta"])
        self.assertEqual(box["sources"]["alpha"]["id"], "alpha")
        # 终态由 producer 的逐源记账给出，而不是调用方或展示层补的。
        self.assertEqual(box["source_status"]["alpha"], "success_rows",
                         "producer 未交付 source_status 终态")
        self.assertEqual(box["source_status"]["beta"], "success_empty")

    async def test_commit_layer_consumes_delivered_source_facts(self):
        sources = [_source("alpha")]

        async def search(_client, source, _keyword, **_kwargs):
            return [_title(source, "alpha-1")]

        box: dict = {}
        captured: dict = {}

        def fake_merge(guid, source_hash, phase, revision, brief=None,
                       source_results=None, reason="", line_owner_of=None):
            captured.update(sources=source_results, phase=phase,
                            reason=reason, line_owner_of=line_owner_of)
            return {"accepted": True, "before": 0, "after": 0,
                    "added": [], "removed": []}

        with _aggregate_state(sources), \
                patch.object(providers, "search_source", side_effect=search), \
                patch.object(appmod.store, "merge_source_results",
                             side_effect=fake_merge), \
                patch.object(appmod, "_persist_search_briefs", lambda *a, **k: 0):
            await asyncio.wait_for(
                appmod._aggregate_briefs("D5 Movie", progress_out=box), 2.0)
            self.assertTrue(box.get("sources"))
            briefs = [{"guid": "g1", "title": "D5 Movie", "year": "2024",
                       "lines": {"alpha::m3u8": [
                           {"name": "第1集",
                            "url": "https://media.invalid/alpha-1/1.mp4"}]}}]
            appmod._commit_folder_generation(
                "g1", "D5 Movie", "2024", briefs,
                sources=box["sources"],
                source_status=box["source_status"],
                source_hash="hash-d5", phase="provisional", revision=1,
                reason="qa-d5")

        self.assertEqual(captured["reason"], "qa-d5")
        self.assertEqual(captured["phase"], "provisional")
        self.assertIn("alpha", captured["sources"])
        self.assertEqual(captured["sources"]["alpha"]["status"], "success_rows")
        self.assertIn("alpha::m3u8",
                      captured["sources"]["alpha"].get("lines") or {})
        self.assertIsInstance(captured["line_owner_of"], dict)


if __name__ == "__main__":
    unittest.main()
