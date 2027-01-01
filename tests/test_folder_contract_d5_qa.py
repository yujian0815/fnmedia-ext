"""D5 回归：目录提交必须吃「producer 自己写的」逐源事实（真实 producer 路径）。

背景：批 2a 的修复点是 `_aggregate_briefs(..., progress_out=...)` 在 producer
返回前把 `progress["sources"]/["source_status"]` 写进 progress_out，调用方再把
它交给 `_commit_folder_generation(sources=...)`。如果测试在 `aggregate` 桩里手填
`sources`，就等于只断言「提交层拿到喂来的数据能工作」，产品侧不修也会绿。

本文件因此只 fake 网络边界 `providers.search_all`（零网络），保留：
  `_aggregate_sources` → `_ensure_aggregate_task.produce()` → `_commit_first_screen`
  → `progress_out` → `_schedule_folder_full_fallback._job` →
  `_commit_folder_generation` → `store.merge_source_results`
整条真实链路，断言 source_results 非空、带 success_rows/lines、accepted=True、
FULL_DONE 触发；禁用任何 helper 代填契约字段。
"""
from __future__ import annotations

from contextlib import contextmanager
import sys
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "proxy"))

import app as appmod  # noqa: E402
import providers  # noqa: E402
import store as storemod  # noqa: E402

TITLE = "测试片"
YEAR = "2026"
WALL_GUID = "folder-contract-d5-og"
SAFE_CONFIG = {"max_per_keyword": 100, "prefer_quality_source": False,
               "auto_best_source": False, "source_priority": {},
               "direct_play_enabled": False}


def _source(sid: str) -> dict:
    return {"id": sid, "name": sid, "kind": "cms", "enabled": True,
            "api": f"https://{sid}.invalid/api"}


def _title(source: dict, suffix: str = "01"):
    return providers._map_vod({
        "vod_id": suffix, "vod_name": TITLE, "vod_year": YEAR,
        "vod_play_from": "m3u8",
        "vod_play_url": f"第01集$https://{source['id']}.invalid/{suffix}.m3u8",
    }, source)


@contextmanager
def _isolated_store():
    with tempfile.TemporaryDirectory(prefix="fnmedia-d5-qa-") as temp:
        with patch.object(storemod, "_STATE", Path(temp) / "titles.json"):
            store = storemod.Store()
            store._closing = True
            with patch.object(store, "_ensure_writer", lambda: None), \
                    patch.object(appmod, "store", store), \
                    patch.object(appmod, "_inherit_lib_identity", lambda _g, _b: None):
                yield store


@contextmanager
def _producer_state(sources):
    """只隔离聚合/线路墙全局状态并冻结源集合；不替换生产代码。"""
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
    for item in active:
        item.start()
    try:
        yield
    finally:
        for item in reversed(active):
            item.stop()


class _MergeSpy:
    def __init__(self, store):
        self.store = store
        # 必须在 patch 之前抓住原始绑定方法，否则 self.store.<name> 就是 spy 自身。
        self.original = store.merge_source_results
        self.calls: list[dict] = []

    def __call__(self, guid, source_hash, phase, revision, brief=None,
                 source_results=None, reason="", line_owner_of=None):
        result = self.original(
            guid, source_hash, phase, revision, brief=brief,
            source_results=source_results, reason=reason,
            line_owner_of=line_owner_of)
        self.calls.append({"guid": guid, "phase": phase, "revision": revision,
                           "brief": brief, "result": result,
                           "source_results": source_results, "reason": reason})
        return result


class D5ProducerContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_producer_feeds_sources_and_full_done(self):
        sources = [_source("alpha"), _source("heavy_live")]

        async def fake_search_all(keyword, srcs, *, budget=None,
                                  early_min_wait=None, early_min_results=0,
                                  progress=None):
            # 只替代网络：不写 progress 的逐源事实，让 produce() 自己落盘。
            return [_title(src) for src in srcs]

        with _isolated_store() as store, _producer_state(sources):
            spy = _MergeSpy(store)
            with patch.object(appmod.providers, "search_all", fake_search_all), \
                    patch.object(appmod.store, "merge_source_results", spy):
                await appmod._schedule_folder_full_fallback(
                    WALL_GUID, TITLE, YEAR)
                # patch 退出会还原被 patch 的全局容器，断言必须在块内取快照。
                calls = list(spy.calls)
                stored = store.get_title_by_guid(WALL_GUID) or {}
                full_done = WALL_GUID in appmod._FOLDER_FULL_DONE
                degraded = WALL_GUID in appmod._FOLDER_DONE_DEGRADED

        self.assertTrue(calls, "目录提交没有走到 store.merge_source_results")
        call = calls[-1]
        results = call["source_results"] or {}
        self.assertTrue(
            results,
            f"【D5 RED】proxy/app.py 提交层收到的 source_results 为空（键={sorted(results)}）；"
            "说明 producer 的 progress_out['sources'] 没有传到 _commit_folder_generation")
        statuses = {sid: (row or {}).get("status") for sid, row in results.items()}
        self.assertIn("success_rows", statuses.values(),
                      f"逐源事实里没有 success_rows：{statuses}")
        rows = {sid: row for sid, row in results.items()
                if (row or {}).get("status") == "success_rows"}
        self.assertTrue(rows, f"success_rows 行集合为空：{statuses}")
        self.assertIs((call["result"] or {}).get("accepted"), True,
                      f"提交未 accepted：{call['result']}")
        merged_lines = stored.get("lines") or {}
        self.assertIn("alpha::m3u8", merged_lines,
                      f"提交层没有把成功源线路并入 store：{sorted(merged_lines)}")
        self.assertIn("heavy_live::m3u8", merged_lines,
                      f"heavy 源线路未并入 store：{sorted(merged_lines)}")
        self.assertTrue(full_done, "全源终态后 FULL_DONE 未触发")
        self.assertFalse(degraded, "全源成功却被打成 degraded")

    async def test_producer_error_marks_degraded_from_own_facts(self):
        sources = [_source("alpha"), _source("heavy_live")]

        async def fake_search_all(keyword, srcs, *, budget=None,
                                  early_min_wait=None, early_min_results=0,
                                  progress=None):
            raise RuntimeError("simulated upstream failure")

        with _isolated_store() as store, _producer_state(sources):
            spy = _MergeSpy(store)
            with patch.object(appmod.providers, "search_all", fake_search_all), \
                    patch.object(appmod.store, "merge_source_results", spy):
                await appmod._schedule_folder_full_fallback(
                    WALL_GUID, TITLE, YEAR)
                calls = list(spy.calls)
                full_done = WALL_GUID in appmod._FOLDER_FULL_DONE
                degraded = WALL_GUID in appmod._FOLDER_DONE_DEGRADED

        self.assertTrue(calls, "producer 异常时目录提交没有落盘逐源事实")
        results = calls[-1]["source_results"] or {}
        self.assertTrue(results,
                        "【D5 RED】producer 异常路径 source_results 仍为空")
        statuses = {sid: (row or {}).get("status") for sid, row in results.items()}
        self.assertTrue(
            set(statuses.values()) and
            set(statuses.values()) <= {"error", "timeout"},
            f"producer 异常应收敛为 error/timeout，实测 {statuses}")
        self.assertTrue(degraded,
                        f"失败源未进入 DONE-with-degraded（statuses={statuses}）")
        # FULL_DONE 的语义是"本代全部源到达终态"，失败源同样是终态；
        # 收敛靠 DONE_DEGRADED 同时置位（响应头据此停止 refreshing）。
        self.assertTrue(full_done, "失败源也属终态，FULL_DONE 应置位")

    async def test_producer_direct_contract_without_commit(self):
        """producer 侧直证：不经过提交层，progress_out 自己就带齐逐源事实。

        必须用全量视图调用（fast_only=False、include_t4 默认 True、wait_complete
        =True）：``snap["final"]`` 是按视图内 ``allowed``（过滤后的源集合）推导的
        （app.py:4040-4041），只有全量视图下 ``allowed == set(sources)``，
        snap.final 才等价于全局 final；fast_only=True 会把 heavy 排出 allowed，
        出现"snap.final=True 但 heavy 未终态"的无理红。

        断言的比较对象是 ``progress_out`` 的键，不是 ``snap["source_status"]``：
        后者已被 allowed 过滤，永远只是子集，拿它比 sources 会恒假红。
        取快照要 ``dict(progress_out)``：producer 在返回前还会往原 dict 写 final/
        补 timeout，await 后直接读活 dict 会与快照视图不一致。
        """
        sources = [_source("alpha"), _source("heavy_live")]

        async def fake_search_all(keyword, srcs, *, budget=None,
                                  early_min_wait=None, early_min_results=0,
                                  progress=None):
            return [_title(src) for src in srcs]

        with _isolated_store(), _producer_state(sources):
            po: dict = {}
            with patch.object(appmod.providers, "search_all", fake_search_all):
                snap = await appmod._aggregate_briefs(
                    TITLE, fast_only=False, include_t4=True,
                    wait_complete=True, progress_out=po)
            out = dict(po)  # 快照，不读活的 progress_out
            out_sources = dict(out.get("sources") or {})
            out_status = dict(out.get("source_status") or {})
            snap_final = snap.get("final")
            items = list(snap.get("items") or [])

        self.assertTrue(out_sources,
                        "【D5 RED】progress_out['sources'] 为空：producer 没有交付逐源元数据")
        self.assertEqual(set(out_sources), {s["id"] for s in sources},
                         f"progress_out['sources'] 键集合不等：{sorted(out_sources)}")
        # 始终守住"没有凭空 id"；全量覆盖只在 final 态成立。
        self.assertLessEqual(
            set(out_status), set(out_sources),
            f"source_status 出现凭空 id：{sorted(set(out_status) - set(out_sources))}")
        self.assertIs(snap_final, True,
                      "全量视图 + wait_complete=True 必须走到 final，"
                      "否则全量覆盖分支不会执行")
        if snap_final is True:
            # 全量覆盖的依据 app.py:3881-3886 的 finally：pending 为空时按
            # settled = completed_sources | failed 反推未结源，对
            # progress["sources"] 里每个未结 id 补 timeout/error。
            self.assertEqual(
                set(out_status), set(out_sources),
                f"final 态仍有源没有终态：{sorted(set(out_sources) - set(out_status))}")
        self.assertLessEqual(
            set(out_status.values()),
            {"success_rows", "success_empty", "timeout", "error"},
            f"source_status 值域越界：{sorted(set(out_status.values()))}")
        self.assertGreater(len(items), 0,
                           "返回快照 items 为空，契约断言在空数据集上失去意义")


if __name__ == "__main__":
    unittest.main(verbosity=2)
