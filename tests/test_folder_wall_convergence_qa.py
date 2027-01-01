"""线路墙收敛 / 线路单调 / 等待预算分层 回归（全离线、FakeClock、零真实网络）。

对应线上「永久 refreshing」热修（`_SEARCH_FULL_COMMIT_WAIT = 30.0`，app.py:3777；
budget 分层 app.py:4130-4132）的可复跑判据。三条契约各自独立失败：

A. 墙收敛：冷墙首轮允许 `X-Fnmedia-Folder-State: refreshing`，但 ≤6 轮轮询内必须
   进入 DONE / DONE-with-degraded（本夹具带常驻失败源 → 必须是后者）；超界失败时
   打印每轮 `(state, lines, elapsed)`。
B. 线路单调不减 + 红果本尊线在位：逐轮 lines 数不得减少；收敛后的最终轮必须能找到
   归属为「红果短剧(Web容器)」源、或显示名前缀为「红果短剧」的线路。禁止只断言总数 > 0。
C. 等待预算分层：`wait_complete=True` → budget 取 30s（`_SEARCH_FULL_COMMIT_WAIT`）；
   快路径 → budget 仍 ≤ 2s（`_SEARCH_FIRST_SCREEN_WAIT`）。用 sys.settrace 直接读
   `_aggregate_briefs` 帧内的 `budget/deadline`，不靠「跑得慢」间接推断。

运行：
    cd tests && PYTHONPATH=.. ../.botharness/fnmedia-test-audit/venv/bin/python -m unittest -v \
        test_folder_wall_convergence_qa
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import logging
import sys
import tempfile
import time as _time
from pathlib import Path
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "proxy"))

import app as appmod  # noqa: E402
import store as storemod  # noqa: E402

TITLE = "测试片"
YEAR = "2026"
WALL_GUID = "folder-wall-convergence-qa"
RED_SOURCE_ID = "custom_redguo_qa"
RED_SOURCE_NAME = "红果短剧(Web容器)"
RED_LINE = f"{RED_SOURCE_ID}::m3u8"
DEAD_SOURCE_ID = "guard_dead_qa"
MAX_ROUNDS = 6
FULL_COMMIT_BUDGET = 30.0
FIRST_SCREEN_BUDGET = 2.0
SAFE_CONFIG = {"max_per_keyword": 100, "prefer_quality_source": False,
               "auto_best_source": False, "source_priority": {},
               "direct_play_enabled": False}

# M2 注入点：置 False 即「提交层只读展示快照、丢 progress_out 的 sources」。
DELIVER_PROGRESS_OUT = True


def _source(sid: str, name: str = "") -> dict:
    return {"id": sid, "name": name or sid, "kind": "cms", "enabled": True,
            "api": f"https://{sid}.invalid/api"}


def _episodes() -> list[dict]:
    return [{"title": "第01集", "url": f"https://{RED_SOURCE_ID}.invalid/01.m3u8",
             "direct": True, "episode": 1}]


def _brief(*, with_lines: bool = True) -> dict:
    brief = {"guid": WALL_GUID, "title": TITLE, "year": YEAR,
             "type_name": "电视剧", "catalog_cat": "tv",
             "poster": "https://x.invalid/p.jpg"}
    if with_lines:
        brief["lines"] = {RED_LINE: _episodes()}
    return brief


class FakeClock:
    """每次 monotonic() 前进 step；只替换 appmod 的 time 引用，不污染 asyncio。"""

    def __init__(self, start: float = 1000.0, step: float = 0.5):
        self._now = start
        self._step = step

    def monotonic(self) -> float:
        self._now += self._step
        return self._now

    def advance(self, seconds: float) -> None:
        """显式推进假时钟，用于跨过 DONE-with-degraded 的退避窗口。"""
        self._now += float(seconds)

    def peek(self) -> float:
        """只读当前时刻，不推进时钟（避免读取本身跨过退避边界）。"""
        return self._now

    def __getattr__(self, name):
        return getattr(_time, name)


@contextmanager
def _isolated_store():
    with tempfile.TemporaryDirectory(prefix="fnmedia-wall-qa-") as temp:
        with patch.object(storemod, "_STATE", Path(temp) / "titles.json"):
            store = storemod.Store()
            store._closing = True
            with patch.object(store, "_ensure_writer", lambda: None), \
                    patch.object(appmod, "store", store), \
                    patch.object(appmod, "_inherit_lib_identity", lambda _g, _b: None):
                yield store


@contextmanager
def _producer_state(sources):
    """只隔离聚合/线路墙全局状态并冻结源集合；不替换生产提交逻辑。"""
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


class _WallAggregate:
    """两段式 producer 桩：首轮 provisional（带红果线），终轮 final（仅逐源事实）。

    终轮刻意不返回展示卡片（items=[]）：冷墙常见「资源站本轮没有该片」，已绑线路
    靠 LKG 保留；契约字段只能从 progress_out 交到提交层。
    """

    def __init__(self, sources):
        self.sources = sources
        self.calls = 0

    async def __call__(self, title, maxn, **kwargs):
        self.calls += 1
        box = kwargs.get("progress_out")
        if self.calls == 1:
            items = [_brief()]
            status = {RED_SOURCE_ID: "success_rows"}
            final = False
        else:
            items = []
            status = {RED_SOURCE_ID: "timeout", DEAD_SOURCE_ID: "error"}
            final = True
        if DELIVER_PROGRESS_OUT and box is not None:
            box["sources"] = {str(s["id"]): s for s in self.sources}
            box["source_status"] = dict(status)
        failed = {sid: st for sid, st in status.items()
                  if st in ("timeout", "error")}
        done = [sid for sid, st in status.items()
                if st in ("success_rows", "success_empty")]
        return appmod.SearchResult({
            "items": items, "final": final,
            "complete": final and not failed, "partial": not final,
            "failed_sources": failed, "pending_sources": [],
            "completed_sources": done, "source_status": dict(status),
        })


def _obs(store, clock, started):
    lines = dict((store.get_title_by_guid(WALL_GUID) or {}).get("lines") or {})
    headers = appmod._folder_response_headers(WALL_GUID, len(lines))
    return {"state": headers.get("X-Fnmedia-Folder-State") or "done",
            "lines": len(lines), "headers": headers,
            "elapsed": round(clock.monotonic() - started, 2)}


async def _drive_wall(testcase, store, clock, sources, *, rounds=MAX_ROUNDS,
                      stage=None):
    """模拟客户端轮询：每轮 join/start 一次全源补全任务，记录墙状态。"""
    records: list[dict] = []
    stage = stage or _WallAggregate(sources)
    started = clock.monotonic()
    with patch.object(appmod, "_aggregate_folder_briefs", stage):
        for n in range(1, rounds + 1):
            task = appmod._schedule_folder_full_fallback(WALL_GUID, TITLE, YEAR)
            if task is not None:
                await asyncio.wait_for(task, 5)
            records.append(dict(_obs(store, clock, started), round=n))
            if not records[-1]["headers"]:
                break
    testcase.assertTrue(records, "轮询记录为空：墙从未被驱动")
    return records


_GLOBALS = ("_FOLDER_CONT_TASKS", "_FOLDER_BIND_FUT", "_FOLDER_EARLY_SRC",
            "_FOLDER_BIND_GEN", "_FOLDER_FULL_DONE", "_FOLDER_DONE_DEGRADED",
            "_FOLDER_DEGRADED_RETRY", "_FOLDER_FULL_FB")


class _GlobalHygiene:
    """模块级全局的入口/出口闸（架构 16:36 / 言 16:41）。

    本文件的用例会驱动 `_job` 写 `_FOLDER_BIND_GEN`/`_FOLDER_EARLY_SRC`，早提交还会把
    `complete` 转后台续跑；结束时必须是**本格**收口，否则下一个文件（latency）的入口闸
    会红在 `setUp`，把"上一格没清"记成"下一格的锅"。
    """

    async def _settle(self, rounds=3):
        seen = set()
        for _ in range(rounds):
            tasks = [t for t in list(getattr(appmod, "_FOLDER_CONT_TASKS", ()) or ())
                     if not t.done()]
            fb = getattr(appmod, "_FOLDER_FULL_FB", None)
            if isinstance(fb, dict):
                tasks += [t for t in fb.values()
                          if isinstance(t, asyncio.Task) and not t.done()]
            tasks = [t for t in tasks if id(t) not in seen]
            if not tasks:
                await asyncio.sleep(0)
                continue
            seen.update(id(t) for t in tasks)
            try:
                await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=8)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass
            await asyncio.sleep(0)
        for t in list(getattr(appmod, "_FOLDER_CONT_TASKS", ()) or ()):
            if not t.done():
                t.cancel()
        await asyncio.sleep(0)

    def _assert_no_pending(self, where):
        for t in list(getattr(appmod, "_FOLDER_CONT_TASKS", ()) or ()):
            self.assertTrue(t.done(), "%s仍有未收口的后台任务（上一例泄漏）：%r" % (where, t))
        for guid, fut in list((getattr(appmod, "_FOLDER_BIND_FUT", {}) or {}).items()):
            self.assertTrue(getattr(fut, "done", lambda: True)(),
                            "%s仍有未完成的 bind future（guid=%s）：%r" % (where, guid, fut))
        gen = getattr(appmod, "_FOLDER_BIND_GEN", None)
        if gen is not None:
            self.assertLessEqual(len(gen), int(getattr(appmod, "_FOLDER_BIND_GEN_MAX", 256)),
                                 "%s `_FOLDER_BIND_GEN` 键数 %d 超上限（无界增长）"
                                 % (where, len(gen)))

    async def asyncSetUp(self):
        await super().asyncSetUp()
        # 判据按语义分（架构 08:50）：待办要空、计数表只查上限、按例状态做基线。
        self._assert_no_pending("进入用例前")
        self._early_src_baseline = dict(getattr(appmod, "_FOLDER_EARLY_SRC", {}) or {})

    async def asyncTearDown(self):
        await self._settle()
        src = getattr(appmod, "_FOLDER_EARLY_SRC", None)
        if isinstance(src, dict):
            src.clear()
            src.update(getattr(self, "_early_src_baseline", {}) or {})
        for name in ("_FOLDER_FULL_DONE", "_FOLDER_DONE_DEGRADED",
                     "_FOLDER_DEGRADED_RETRY", "_FOLDER_FULL_FB"):
            obj = getattr(appmod, name, None)
            if obj is not None and hasattr(obj, "clear"):
                obj.clear()
        await asyncio.sleep(0)
        self._assert_no_pending("tearDown 后")
        await super().asyncTearDown()


class WallConvergenceTests(_GlobalHygiene, unittest.IsolatedAsyncioTestCase):
    """A：冷墙必须在有限轮内停止 refreshing 并进入 DONE(-with-degraded)。"""

    async def test_wall_stops_refreshing_within_bounded_rounds(self):
        red = _source(RED_SOURCE_ID, RED_SOURCE_NAME)
        dead = _source(DEAD_SOURCE_ID)
        sources = [red, dead]
        clock = FakeClock()
        with _producer_state(sources), _isolated_store() as store, \
                patch.object(appmod, "_clock", clock):
            records = await _drive_wall(self, store, clock, sources)
            detail = "\n".join(
                f"  round={r['round']} state={r['state']} lines={r['lines']} "
                f"elapsed={r['elapsed']}s" for r in records)
            self.assertFalse(
                records[-1]["headers"],
                "A 契约未满足：墙在 {} 轮内仍返回 refreshing（应进入 DONE/"
                "DONE-with-degraded）：\n{}".format(MAX_ROUNDS, detail))
            self.assertIn(WALL_GUID, appmod._FOLDER_FULL_DONE,
                          "A 契约未满足：墙停止 refreshing 但未置 FULL_DONE：\n" + detail)
            self.assertIn(WALL_GUID, appmod._FOLDER_DONE_DEGRADED,
                          "A 契约未满足：存在常驻失败源，收敛必须是 "
                          "DONE-with-degraded：\n" + detail)
            self.assertLessEqual(len(records), MAX_ROUNDS)


class WallLineMonotonicTests(_GlobalHygiene, unittest.IsolatedAsyncioTestCase):
    """B：逐轮 lines 不减，且收敛后红果本尊线仍在位。"""

    async def test_lines_never_shrink_and_redguo_line_survives(self):
        red = _source(RED_SOURCE_ID, RED_SOURCE_NAME)
        dead = _source(DEAD_SOURCE_ID)
        sources = [red, dead]
        clock = FakeClock()
        with _producer_state(sources), _isolated_store() as store, \
                patch.object(appmod, "_clock", clock):
            records = await _drive_wall(self, store, clock, sources)
            counts = [r["lines"] for r in records]
            self.assertEqual(
                counts, sorted(counts),
                "B 契约未满足：轮询期间线路数减少（必须单调不减）：{}".format(counts))
            final_lines = dict(
                (store.get_title_by_guid(WALL_GUID) or {}).get("lines") or {})
            self.assertTrue(final_lines,
                            "B 契约未满足：收敛后墙里一条线路都没有")
            known = {RED_SOURCE_ID}
            owners = {line: appmod._folder_line_owner(line, None, known)
                      for line in final_lines}
            red_alias = appmod._folder_source_alias().get(RED_SOURCE_NAME)
            on_wall = [line for line, owner in owners.items()
                       if owner == RED_SOURCE_ID or owner == red_alias]
            display = [line for line in final_lines
                       if str(line).startswith(RED_SOURCE_NAME)]
            self.assertTrue(
                on_wall or display,
                "B 契约未满足：收敛后红果本尊线不在位（final lines={}，"
                "owner 解析={}）".format(sorted(final_lines), owners))
            self.assertEqual(counts[-1], len(final_lines))


class _BudgetCaptured(Exception):
    pass


class WaitBudgetLayeringTests(_GlobalHygiene, unittest.IsolatedAsyncioTestCase):
    """C：等待预算必须分层：全量补全 30s，快路径仍 ≤2s。"""

    async def _capture(self, clock, **kwargs):
        captured: dict = {}
        target = appmod._aggregate_briefs.__code__

        def tracer(frame, event, arg):
            if frame.f_code is target:
                if event == "line" and "deadline" in frame.f_locals:
                    captured["budget"] = frame.f_locals.get("budget")
                    captured["deadline"] = frame.f_locals["deadline"]
                    raise _BudgetCaptured()
                return tracer
            return None

        progress: dict = {}
        never = asyncio.get_event_loop().create_future()
        with patch.object(appmod, "_ensure_aggregate_task",
                          return_value=("k", never, progress)):
            coro = appmod._aggregate_briefs("测试片", 12, progress_out=progress,
                                            **kwargs)
            sys.settrace(tracer)
            try:
                with self.assertRaises(_BudgetCaptured):
                    await coro
            finally:
                sys.settrace(None)
                coro.close()
        return captured

    async def test_full_wait_uses_full_commit_budget(self):
        clock = FakeClock()
        with _producer_state([_source(RED_SOURCE_ID)]), \
                patch.object(appmod, "_clock", clock):
            captured = await self._capture(clock, wait_complete=True)
            self.assertAlmostEqual(
                captured["budget"], FULL_COMMIT_BUDGET, places=3,
                msg="C 契约未满足：wait_complete 的 budget 不是 30s（实得 "
                    f"{captured['budget']!r}）——目录全源补全只等到 10s/2s，"
                    "墙会卡在 producer 收尾前，复现永久 refreshing。")

    async def test_fast_path_budget_stays_short(self):
        clock = FakeClock()
        with _producer_state([_source(RED_SOURCE_ID)]), \
                patch.object(appmod, "_clock", clock):
            captured = await self._capture(clock, fast_only=True)
            self.assertLessEqual(
                captured["budget"], FIRST_SCREEN_BUDGET + 1e-6,
                msg="C 契约未满足：快路径 budget 被全量常量吃掉（实得 "
                    f"{captured['budget']!r}，上限 {FIRST_SCREEN_BUDGET}）")


DEAD_LINE = f"{DEAD_SOURCE_ID}::m3u8"
RECOVERED_LINE = f"{DEAD_SOURCE_ID}::m3u8#recovered"


class _LogCapture(logging.Handler):
    """捕获 store 模块日志里的矛盾原因（folder_status_contradiction:<source_id>）。"""

    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records: list[str] = []

    def emit(self, record):
        try:
            self.records.append(record.getMessage())
        except Exception:  # noqa: BLE001
            self.records.append(str(record.msg))

    def __enter__(self):
        # pytest 会把 root logger 提到 WARNING，INFO 级 folder merge 会在到达
        # handler 之前被过滤；显式放开本模块级别，unittest/pytest 两种跑法一致。
        self._old_level = storemod._log.level
        storemod._log.setLevel(logging.DEBUG)
        storemod._log.addHandler(self)
        return self

    def __exit__(self, *exc):
        storemod._log.removeHandler(self)
        storemod._log.setLevel(self._old_level)
        return False


class _MergeRecorder:
    """透传 spy：记录每次 merge 的 revision/phase/逐源状态/实际被删线路。

    `removed` 同时取 store 返回值（若未来提供）与前后 lines 差集，后者保证即使返回值
    不带 removed 也能审计「成功源线路绝不被删」这条契约。
    """

    def __init__(self, store):
        self.store = store
        self.calls: list[dict] = []

    @property
    def revisions(self) -> list[int]:
        return [c["revision"] for c in self.calls]

    @property
    def statuses(self) -> list[dict]:
        return [c["statuses"] for c in self.calls]

    def __enter__(self):
        original = self.store.merge_source_results

        def spy(*args, **kwargs):
            guid = args[0] if args else kwargs.get("guid")
            phase = args[2] if len(args) > 2 else kwargs.get("phase")
            revision = args[3] if len(args) > 3 else kwargs.get("revision")
            results = args[5] if len(args) > 5 else (kwargs.get("source_results") or {})
            statuses = {str(k): str((v or {}).get("status") or "")
                        for k, v in (results or {}).items()}
            before = set(((self.store.get_title_by_guid(guid) or {}).get("lines") or {}))
            out = original(*args, **kwargs)
            after = set(((self.store.get_title_by_guid(guid) or {}).get("lines") or {}))
            logged = out.get("removed") if isinstance(out, dict) else None
            self.calls.append({
                "revision": int(revision), "phase": str(phase),
                "statuses": statuses,
                "removed": sorted(before - after),
                "store_removed": list(logged or []),
                "lines_after": sorted(after),
                "reason": str(kwargs.get("reason") or ""),
                "store_degraded": bool((out or {}).get("degraded"))
                if isinstance(out, dict) else False,
                "store_reason": str((out or {}).get("reason") or "")
                if isinstance(out, dict) else "",
                # 契约账本：结构化的删除来源 + 截断标记（缺失即视为未实现该契约）。
                "removed_detail": list((out or {}).get("removed_detail") or [])
                if isinstance(out, dict) else [],
                "removed_truncated": bool((out or {}).get("removed_truncated"))
                if isinstance(out, dict) else False,
                # store 归一化后的逐源状态（degraded_empty 只在 store 内出现）。
                "normalized_statuses": {
                    str(k): str((v or {}).get("status") or "")
                    for k, v in ((out or {}).get("sources") or {}).items()}
                if isinstance(out, dict) else {},
            })
            return out

        self._patch = patch.object(self.store, "merge_source_results", side_effect=spy)
        self._patch.start()
        return self

    def __exit__(self, *exc):
        self._patch.stop()
        return False


class _RetryWallAggregate(_WallAggregate):
    """第 3 轮把此前失败的 DEAD 源从 error 改为 success_rows，带回一条新线。"""

    def __init__(self, sources):
        super().__init__(sources)
        self.retry_rounds = 0

    async def __call__(self, title, maxn, **kwargs):
        if self.calls < 2:
            return await super().__call__(title, maxn, **kwargs)
        self.calls += 1
        self.retry_rounds += 1
        status = {RED_SOURCE_ID: "success_rows", DEAD_SOURCE_ID: "success_rows"}
        box = kwargs.get("progress_out")
        if DELIVER_PROGRESS_OUT and box is not None:
            box["sources"] = {str(s["id"]): s for s in self.sources}
            box["source_status"] = dict(status)
        brief = _brief()
        brief["lines"] = {RED_LINE: _episodes(), RECOVERED_LINE: _episodes()}
        return appmod.SearchResult({
            "items": [brief], "final": True, "complete": True, "partial": False,
            "failed_sources": {}, "pending_sources": [],
            "completed_sources": [RED_SOURCE_ID, DEAD_SOURCE_ID],
            "source_status": dict(status),
        })


class DegradedRetryMergeTests(_GlobalHygiene, unittest.IsolatedAsyncioTestCase):
    """D：降级收敛后失败源重试成功 → 严格递增 revision、增量并线、退避窗口内零扇出。"""

    async def test_degraded_retry_merges_new_line_and_respects_backoff(self):
        red = _source(RED_SOURCE_ID, RED_SOURCE_NAME)
        dead = _source(DEAD_SOURCE_ID)
        sources = [red, dead]
        clock = FakeClock(step=0.01)   # 小步长：读时钟不得跨过 1s 退避窗口
        agg = _RetryWallAggregate(sources)
        with _producer_state(sources), _isolated_store() as store, \
                patch.object(appmod, "_clock", clock), \
                patch.object(appmod.providers, "search_all",
                             side_effect=AssertionError(
                                 "收敛/退避路径不得重新全源扇出到 search_all")):
            with _MergeRecorder(store) as spy, \
                    patch.object(appmod, "_aggregate_folder_briefs", agg):
                # 1) 收敛完成态：DEAD=error → FULL_DONE + DONE_DEGRADED，headers 已空
                records = await _drive_wall(self, store, clock, sources, stage=agg)
                self.assertFalse(records[-1]["headers"],
                                 "前置状态不是收敛完成态：{}".format(records))
                self.assertIn(WALL_GUID, appmod._FOLDER_FULL_DONE)
                self.assertIn(WALL_GUID, appmod._FOLDER_DONE_DEGRADED)
                # 3) 降级轮：健康源（红果）线路不得被清
                degraded_lines = dict(
                    (store.get_title_by_guid(WALL_GUID) or {}).get("lines") or {})
                self.assertIn(RED_LINE, degraded_lines,
                              "D③ 未满足：降级轮把健康源线路清掉了：{}".format(
                                  sorted(degraded_lines)))
                before = dict(degraded_lines)
                revs_before = list(spy.revisions)
                self.assertTrue(revs_before, "收敛阶段没有任何 merge 记录")
                rev_before = revs_before[-1]
                # 4) 从退避表推出应等待时长（不硬编码）
                retry_at, delay = appmod._FOLDER_DEGRADED_RETRY[
                    (WALL_GUID, appmod._FOLDER_SOURCE_HASH)]
                wait = retry_at - clock.peek()
                self.assertGreater(wait, 0.0, "收敛后没有 armed 的退避窗口")
                # ④ 窗口内触发：不得重新扇出、不得开新代际、不得回退 refreshing
                clock.advance(max(0.0, wait - 0.1))
                calls_before = agg.calls
                revs_count = len(spy.revisions)
                folder_rev = appmod._FOLDER_REVISION
                task = appmod._schedule_folder_full_fallback(WALL_GUID, TITLE, YEAR)
                self.assertIsNone(task,
                                  "退避窗口内仍创建了全源任务（重试退化成每轮全量重打）")
                self.assertEqual(agg.calls, calls_before,
                                 "退避窗口内仍触发了 producer 扇出")
                self.assertEqual(len(spy.revisions), revs_count,
                                 "退避窗口内仍发生了一次合并")
                self.assertEqual(appmod._FOLDER_REVISION, folder_rev,
                                 "退避窗口内仍开了新代际（revision 被无谓推进）")
                self.assertEqual(
                    appmod._folder_response_headers(WALL_GUID, len(before)), {},
                    "done 状态回退成 refreshing")
                # 5) 越过窗口后重试该源并并线
                clock.advance(wait + 2.0)
                task = appmod._schedule_folder_full_fallback(WALL_GUID, TITLE, YEAR)
                self.assertIsNotNone(task, "越过退避窗口后仍未重试")
                await asyncio.wait_for(task, 5)
                after = dict(
                    (store.get_title_by_guid(WALL_GUID) or {}).get("lines") or {})
                owners = {line: appmod._folder_line_owner(
                    line, None, {RED_SOURCE_ID, DEAD_SOURCE_ID}) for line in after}
                status_seq = [s.get(DEAD_SOURCE_ID) for s in spy.statuses]
                revs = list(spy.revisions)
                print("degraded-retry trace:", {
                    "revisions": revs,
                    "dead_status_seq": status_seq,
                    "degraded_lines": sorted(degraded_lines),
                    "final_lines": sorted(after),
                    "owners": owners,
                    "backoff_wait_s": round(wait, 3),
                    "backoff_delay_s": delay,
                })
                # ① 新线在最终 lines，owner 证明是该源的线
                self.assertIn(RECOVERED_LINE, after,
                              "D① 未满足：失败源重试成功的新线没进最终 lines")
                self.assertEqual(owners.get(RECOVERED_LINE), DEAD_SOURCE_ID,
                                 "D① 未满足：新线 owner 不是该源（无法证明增量并线）")
                self.assertIn(RED_LINE, after, "D 未满足：重试把原有红果线清掉了")
                self.assertGreaterEqual(len(after), len(before),
                                        "D 未满足：重试后 lines 数量减少")
                # ② revision 逐轮严格递增（不接受 sorted/去重这类软判据）
                for prev, cur in zip(revs, revs[1:]):
                    self.assertGreater(
                        cur, prev,
                        "D② 未满足：revision 非严格递增，实际序列={}".format(revs))
                # 该源状态 error → success_rows
                self.assertIn("error", status_seq,
                              "D 未满足：重试前该源不是 error 状态：{}".format(status_seq))
                self.assertEqual(status_seq[-1], "success_rows",
                                 "D 未满足：重试后该源状态没有变成 success_rows")
                # ④ removed 永不含成功源线路（逐次 merge 审计）
                for call in spy.calls:
                    success = {sid for sid, st in call["statuses"].items()
                               if st == "success_rows"}
                    for line in call["removed"]:
                        owner = appmod._folder_line_owner(
                            line, None, {RED_SOURCE_ID, DEAD_SOURCE_ID})
                        self.assertNotIn(
                            owner, success,
                            "D④ 未满足：revision={} 删掉了成功源的线路 {}"
                            "（owner={}，source_status={}，removed={}）".format(
                                call["revision"], line, owner,
                                call["statuses"], call["removed"]))
                # ③ 收敛后不回退 refreshing
                self.assertEqual(appmod._folder_response_headers(WALL_GUID, len(after)), {},
                                 "D③ 未满足：重试后墙回到 refreshing")

    # ---- 零行 success_rows（success_rows 但 rows==[]）三态契约 ----

    @staticmethod
    def _zero_row_script():
        return [
            ([_brief()], {RED_SOURCE_ID: "success_rows"}, False),   # provisional 有线
            ([], {RED_SOURCE_ID: "success_rows"}, False),           # provisional 零行
            ([], {RED_SOURCE_ID: "success_rows"}, True),            # complete 零行
        ]

    async def _run_zero_rows(self, store, clock, agg, rounds):
        snaps: list[dict] = []
        with patch.object(appmod, "_aggregate_folder_briefs", agg):
            for _ in range(rounds):
                task = appmod._schedule_folder_full_fallback(WALL_GUID, TITLE, YEAR)
                if task is not None:
                    await asyncio.wait_for(task, 5)
                snaps.append(dict(
                    (store.get_title_by_guid(WALL_GUID) or {}).get("lines") or {}))
        return snaps

    async def test_provisional_zero_row_keeps_line_and_marks_degraded_empty(self):
        sources = [_source(RED_SOURCE_ID, RED_SOURCE_NAME)]
        clock = FakeClock(step=0.01)
        agg = _RowScriptAggregate(sources, self._zero_row_script())
        with _producer_state(sources), _isolated_store() as store, \
                patch.object(appmod, "_clock", clock):
            with _MergeRecorder(store) as spy, _LogCapture() as logs:
                snaps = await self._run_zero_rows(store, clock, agg, rounds=2)
                lines = snaps[-1]
                provisional = [c for c in spy.calls if c["phase"] == "provisional"]
                call = provisional[-1]
                print("zero-row provisional trace:", {
                    "statuses": call["statuses"], "removed": call["removed"],
                    "removed_detail": call["removed_detail"],
                    "store_degraded": call["store_degraded"],
                    "lines": sorted(lines),
                    "contradiction_logs": [r for r in logs.records
                                           if "folder_status_contradiction" in r]})
                self.assertIn(RED_LINE, lines,
                              "零行 provisional 把该源已有线清掉了：{}".format(
                                  sorted(lines)))
                self.assertEqual(
                    call["statuses"].get(RED_SOURCE_ID), "degraded_empty",
                    "契约未满足：success_rows 且 rows=[] 的源状态必须精确等于新的第三态 "
                    "degraded_empty（不是 degraded/success_empty），实际 "
                    "source_status={}".format(call["statuses"]))
                self.assertEqual(
                    call["normalized_statuses"].get(RED_SOURCE_ID),
                    "degraded_empty",
                    "契约未满足：store 归一化后的逐源状态不是 degraded_empty，实际 "
                    "sources={}".format(call["normalized_statuses"]))
                self.assertTrue(
                    call["store_degraded"],
                    "契约未满足：零行成功源未置 degraded（merge 返回值 "
                    "degraded={}，sources={}）".format(
                        call["store_degraded"], call["normalized_statuses"]))
                contradiction = [r for r in logs.records
                                 if "folder_status_contradiction" in r
                                 and RED_SOURCE_ID in r]
                self.assertTrue(
                    contradiction,
                    "契约未满足：矛盾输入必须记固定枚举原因 "
                    "folder_status_contradiction 并带 source_id={}；实际日志={}。"
                    "实测 source_status={}".format(
                        RED_SOURCE_ID, logs.records[-6:], call["statuses"]))
                self.assertIn(
                    "folder_status_contradiction",
                    contradiction[-1],
                    "契约未满足：原因字符串必须精确是枚举 "
                    "folder_status_contradiction，实际={!r}".format(
                        contradiction[-1]))
                self.assertEqual(
                    call["removed_detail"], [],
                    "契约未满足：零行成功的 provisional 轮不得删除任何线路，"
                    "实际 removed_detail={}".format(call["removed_detail"]))

    async def test_complete_zero_row_never_clears_line(self):
        sources = [_source(RED_SOURCE_ID, RED_SOURCE_NAME)]
        clock = FakeClock(step=0.01)
        agg = _RowScriptAggregate(sources, self._zero_row_script())
        with _producer_state(sources), _isolated_store() as store, \
                patch.object(appmod, "_clock", clock):
            with _MergeRecorder(store) as spy:
                snaps = await self._run_zero_rows(store, clock, agg, rounds=3)
                lines = snaps[-1]
                complete = [c for c in spy.calls if c["phase"] == "complete"]
                call = complete[-1] if complete else spy.calls[-1]
                print("zero-row complete trace:", {
                    "statuses": call["statuses"], "removed": call["removed"],
                    "store_degraded": call["store_degraded"],
                    "lines": sorted(lines)})
                self.assertEqual(call["phase"], "complete",
                                 "第三轮没有进入 complete 提交：phase={}".format(
                                     call["phase"]))
                self.assertIn(
                    RED_LINE, lines,
                    "契约未满足：complete 轮 success_rows 且 rows=[] 时不得清线；"
                    "实际 lines={}，source_status={}，removed={}，"
                    "removed_detail={}".format(
                        sorted(lines), call["statuses"], call["removed"],
                        call["removed_detail"]))
                self.assertEqual(
                    call["removed_detail"], [],
                    "契约未满足：complete 轮零行成功源仍进 removed_detail，"
                    "实际={}".format(call["removed_detail"]))
                self.assertEqual(
                    call["normalized_statuses"].get(RED_SOURCE_ID),
                    "degraded_empty",
                    "契约未满足：complete 轮归一化状态不是 degraded_empty，实际 "
                    "sources={}".format(call["normalized_statuses"]))

    async def test_removed_only_for_disabled_or_real_success_empty(self):
        sources = [_source(RED_SOURCE_ID, RED_SOURCE_NAME)]
        clock = FakeClock(step=0.01)
        agg = _RowScriptAggregate(sources, self._zero_row_script())
        with _producer_state(sources), _isolated_store() as store, \
                patch.object(appmod, "_clock", clock):
            with _MergeRecorder(store) as spy:
                snaps = await self._run_zero_rows(store, clock, agg, rounds=3)
                trace = [{"revision": c["revision"], "phase": c["phase"],
                          "statuses": c["statuses"], "removed": c["removed"],
                          "reason": c["reason"]} for c in spy.calls]
                print("removed audit trace:", trace)
                offenders = [c for c in spy.calls
                             if c["removed"] or c["store_removed"]]
                self.assertEqual(
                    offenders, [],
                    "契约未满足：success_rows（含零行）的线永不得出现在 removed；"
                    "removed 只允许 disabled/显式删除/真实 success_empty 的 complete 轮。"
                    "实际={}".format(trace))
                allowed = set(storemod.STORE_REMOVE_REASONS)
                for call in spy.calls:
                    for row in call["removed_detail"]:
                        self.assertIsInstance(
                            row, dict,
                            "契约未满足：removed_detail 每项必须是结构化 dict，"
                            "实际={!r}".format(row))
                        missing = ({"line", "source_id", "phase", "status",
                                    "reason"} - set(row))
                        self.assertFalse(
                            missing,
                            "契约未满足：removed_detail 项缺少字段 {}，实际={}".format(
                                sorted(missing), row))
                        self.assertIn(
                            row["reason"], allowed,
                            "契约未满足：removed 来源 reason 越界（只允许 {}），"
                            "实际={}".format(sorted(allowed), row["reason"]))
                        self.assertEqual(
                            str(row["line"]), row["line"],
                            "契约未满足：removed_detail 的 line 必须是行名本身")
                    if call["removed"] or call["store_removed"]:
                        self.assertTrue(
                            call["reason"] or call["store_reason"],
                            "契约未满足：删除线路的 merge 必须带 reason，实际 reason 为空")
                    if call["removed_detail"] and call["phase"] != "complete":
                        self.assertTrue(
                            all(row["reason"] == "disabled"
                                for row in call["removed_detail"]),
                            "契约未满足：非 complete 轮只允许 disabled 删除，"
                            "实际={}".format(call["removed_detail"]))


    async def test_all_degraded_complete_is_terminal_done_with_degraded(self):
        """complete 轮全部源都是 degraded_empty：仍在位、终态、不得永远 refreshing。"""
        sources = [_source(RED_SOURCE_ID, RED_SOURCE_NAME),
                   _source(DEAD_SOURCE_ID)]

        class _AllDegradedAggregate:
            def __init__(self):
                self.calls = 0

            async def __call__(self, title, maxn, **kwargs):
                self.calls += 1
                box = kwargs.get("progress_out")
                status = {RED_SOURCE_ID: "success_rows",
                          DEAD_SOURCE_ID: "success_rows"}
                if DELIVER_PROGRESS_OUT and box is not None:
                    box["sources"] = {str(s["id"]): s for s in sources}
                    box["source_status"] = dict(status)
                final = self.calls >= 2
                items = [_brief()] if self.calls == 1 else []
                return appmod.SearchResult({
                    "items": items, "final": final,
                    "complete": final, "partial": not final,
                    "failed_sources": {}, "pending_sources": [],
                    "completed_sources": list(status), "source_status": dict(status),
                })

        clock = FakeClock(step=0.01)
        agg = _AllDegradedAggregate()
        with _producer_state(sources), _isolated_store() as store, \
                patch.object(appmod, "_clock", clock):
            with _MergeRecorder(store) as spy:
                states: list[dict] = []
                with patch.object(appmod, "_aggregate_folder_briefs", agg):
                    for _ in range(2):
                        task = appmod._schedule_folder_full_fallback(
                            WALL_GUID, TITLE, YEAR)
                        if task is not None:
                            await asyncio.wait_for(task, 5)
                        states.append(appmod._folder_response_headers(WALL_GUID, 0))
                lines = dict((store.get_title_by_guid(WALL_GUID) or {}).get("lines") or {})
                complete_calls = [c for c in spy.calls if c["phase"] == "complete"]
                call = complete_calls[-1] if complete_calls else spy.calls[-1]
                print("all-degraded complete trace:", {
                    "headers_seq": states,
                    "lines": sorted(lines),
                    "phase": call["phase"],
                    "statuses": call["statuses"],
                    "normalized": call["normalized_statuses"],
                    "removed_detail": call["removed_detail"],
                    "full_done": WALL_GUID in appmod._FOLDER_FULL_DONE,
                    "done_degraded": WALL_GUID in appmod._FOLDER_DONE_DEGRADED})
                self.assertEqual(
                    call["phase"], "complete",
                    "未进入 complete 提交：phase={}".format(call["phase"]))
                self.assertTrue(
                    call["removed_detail"] == [] and RED_LINE in lines,
                    "契约未满足：全源 degraded_empty 的 complete 轮把线路清掉了："
                    "lines={}，removed_detail={}".format(
                        sorted(lines), call["removed_detail"]))
                self.assertEqual(
                    states[-1], {},
                    "契约未满足：全源 degraded_empty 后墙仍返回 refreshing 头 "
                    "{!r}（应进入终态，refreshing 不得出现）".format(states[-1]))
                self.assertNotIn(
                    "refreshing", states[-1].get("X-Fnmedia-Folder-State", ""),
                    "契约未满足：终态仍标 refreshing：{!r}".format(states[-1]))
                self.assertTrue(
                    WALL_GUID in appmod._FOLDER_FULL_DONE,
                    "契约未满足：终态未登记 FULL_DONE：headers={!r}".format(
                        states[-1]))
                self.assertTrue(
                    WALL_GUID in appmod._FOLDER_DONE_DEGRADED,
                    "契约未满足：全源 degraded_empty 属 DONE-with-degraded，"
                    "WALL_GUID 必须同时在 _FOLDER_DONE_DEGRADED；实际 full_done={}，"
                    "done_degraded={}，normalized_status={}".format(
                        WALL_GUID in appmod._FOLDER_FULL_DONE,
                        WALL_GUID in appmod._FOLDER_DONE_DEGRADED,
                        call["normalized_statuses"]))


class _RowScriptAggregate:
    """按轮次脚本回放 producer：每轮 (items, status, final)，用于零行成功源契约。"""

    def __init__(self, sources, script):
        self.sources = list(sources)
        self.script = list(script)
        self.calls = 0

    async def __call__(self, title, maxn, **kwargs):
        idx = min(self.calls, len(self.script) - 1)
        self.calls += 1
        items, status, final = self.script[idx]
        box = kwargs.get("progress_out")
        if DELIVER_PROGRESS_OUT and box is not None:
            box["sources"] = {str(s["id"]): s for s in self.sources}
            box["source_status"] = dict(status)
        failed = {sid: st for sid, st in status.items()
                  if st in ("timeout", "error")}
        done = [sid for sid, st in status.items()
                if st in ("success_rows", "success_empty")]
        return appmod.SearchResult({
            "items": list(items), "final": final,
            "complete": final and not failed, "partial": not final,
            "failed_sources": failed, "pending_sources": [],
            "completed_sources": done, "source_status": dict(status),
        })


if __name__ == "__main__":
    unittest.main(verbosity=2)
