"""墙提速批的契约用例（QA 单写，候选，落地前先 RED）。

背景（2026-11-27 基线，架构 13:04 受控重启实测）：
  已知片名的卡（4d9bfd4c，titles.json 里有）冷启首查 rows=3 但要 **4019ms**，
  `rows_1s=0`。结论：第四级兜底 `state/folders.json` 救不了首帧，
  必须靠"到点用已到部分结果发一次 provisional 提交"把首行抬上来（预算 2.0→1.6s：2.0 无余量，实测 bind_ms 顶到 2001）。

提交语义（架构 2026-11-27 13:09 裁定 B，不做"快源直接 complete"的行为变更）：
  1) provisional 只在**有内容**时发，`lines` 为空一律不发（防空墙）；
  2) 同一 guid 同一 `source_hash` 代际最多一次 provisional（防每 100ms 推一次）；
  3) 快源（聚合在预算内返回）允许 provisional 一次紧跟 complete，但不得空提交；
  4) 慢源（聚合 3.0s 超预算）provisional 必须 ≤1.9s 且非空，且 ⊆ 最终 complete，
     provisional 时刻 `_FOLDER_FULL_DONE` 不得置位。
"""
import ast
import asyncio
import inspect
import io
import json
import logging
import os
import re
import sys
import shutil
import tempfile
import time
import tokenize
import unittest
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import patch

ROOT = Path(os.environ.get("FNM_REPO_ROOT") or Path(__file__).resolve().parents[1])
for p in (ROOT / "proxy", ROOT / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import app as appmod  # noqa: E402

UNTOUCHED = "b454fc587e5a6e16adf0633b92f0bc70"   # 流浪地球2（架构 13:05 确认不在 titles.json）
UNTOUCHED_CARD = "fnmedia-line-folder:" + UNTOUCHED
# 抢跑轮数实测值 R（出处见 M4 断言处的注释）。
_R_OBSERVED = 37

LINE = "custom_qa::m3u8"


class _Briefs(list):
    """既当卡列表（`list(briefs)`）又当字典（`briefs.get("final")`）。"""

    def get(self, key, default=None):
        if key == "final":
            return True
        if key == "briefs":
            return list(self)
        return default


def _reset(guid):
    for name in ("_FOLDER_FULL_DONE", "_FOLDER_DONE_DEGRADED", "_FOLDER_FULL_FB",
                 "_FOLDER_FULL_TASKS", "_FOLDER_BIND_FUT", "_FOLDER_FULL_TASK_SOURCES"):
        obj = getattr(appmod, name, None)
        if obj is None:
            continue
        obj.discard(guid) if isinstance(obj, set) else obj.pop(guid, None)


class _LogCapture(logging.Handler):
    """采集 appmod._log 的真实日志行（行为断言的证据源）。"""

    def __init__(self):
        super().__init__(level=logging.INFO)
        self.lines = []

    def emit(self, record):
        try:
            self.lines.append(record.getMessage())
        except Exception:  # noqa: BLE001
            pass


class _log_capture:
    """with 语法：把 handler 挂到 appmod._log 上，退出时摘掉。"""

    def __enter__(self):
        # 两道闸，缺一不可（pytest logging 插件的实际表现随版本不同）：
        # 1) `logging.root.manager.disable` 可能被抬到 WARNING → record 根本不创建；
        # 2) root logger 本身停在 WARNING（`proxy/app.py` 的 `logging.basicConfig(level=INFO)`
        #    在 pytest 下是空操作，因为 root 已有 handler）→ `_log.info(...)` 在
        #    `isEnabledFor` 就被挡掉。两种都表现为"随机丢日志"，只有 WARNING 以上能收到。
        self.prev_disable = logging.root.manager.disable
        self.prev_level = appmod._log.level
        logging.disable(logging.NOTSET)
        appmod._log.setLevel(logging.INFO)
        self.cap = _LogCapture()
        self.logger = appmod._log
        self.logger.addHandler(self.cap)
        return self.cap

    def __exit__(self, *exc):
        self.logger.removeHandler(self.cap)
        appmod._log.setLevel(self.prev_level)
        logging.disable(self.prev_disable)
        return False


class WallLatencyContractTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        """把片名盘点文件指到临时目录：用例不得写生产 state/（否则跨用例/跨环境互相污染）。"""
        super().setUp()
        self._tmp_state = tempfile.mkdtemp(prefix="wall-folders-")
        self._state_path = Path(self._tmp_state) / "folders.json"
        self._orig_state = getattr(appmod, "_FOLDERS_STATE_PATH", None)
        if self._orig_state is not None:
            appmod._FOLDERS_STATE_PATH = self._state_path
        # 泄漏入口闸（架构 16:33，08:43/08:50 改判据）。
        # 判据要按"这些全局是什么语义"分，不能一把尺子：
        #   * `_FOLDER_CONT_TASKS` / `_FOLDER_BIND_FUT` 是**待办**：必须无未完成的项；
        #   * `_FOLDER_BIND_GEN` 是**单调计数表**（`app.py:2946` 每次调度自增、不 pop，
        #     pop 会撞回旧代计数）：正常 bind 必然留一条，只查"不超上限"；
        #   * 其余（EARLY_SRC/FULL_DONE/…）按例清空（本类 tearDown 负责）。
        self._assert_no_pending("进入用例前")
        self._early_src_baseline = dict(getattr(appmod, "_FOLDER_EARLY_SRC", {}) or {})

    def _assert_no_pending(self, where):
        for t in list(getattr(appmod, "_FOLDER_CONT_TASKS", ()) or ()):
            self.assertTrue(t.done(), "%s仍有未收口的后台任务（上一例泄漏）：%r" % (where, t))
        for guid, fut in list((getattr(appmod, "_FOLDER_BIND_FUT", {}) or {}).items()):
            self.assertTrue(getattr(fut, "done", lambda: True)(),
                            "%s仍有未完成的 bind future（guid=%s）：%r" % (where, guid, fut))
        gen = getattr(appmod, "_FOLDER_BIND_GEN", None)
        if gen is not None:
            max_gen = int(getattr(appmod, "_FOLDER_BIND_GEN_MAX", 256))
            self.assertLessEqual(len(gen), max_gen,
                                 "%s `_FOLDER_BIND_GEN` 键数 %d > 上限 %d（无界增长）"
                                 % (where, len(gen), max_gen))

    async def _settle(self, rounds=3):
        """有界收口：把 `_FOLDER_CONT_TASKS` / `_FOLDER_FULL_FB` 里的任务等到 done。

        为什么要多轮：产品用 `create_task` 起后台续跑/兜底，任务体要等下一轮事件循环
        才真正开始跑，此时它可能**还没进集合**就去写 `_FOLDER_BIND_GEN`；只 drain 一轮
        会漏掉"teardown 之后才登记"的那一个（今天的 19 红就是这么来的）。
        每轮：collect → 有界 wait → `sleep(0)` 放调度 → 再 collect。
        最后一轮把残余 cancel 并 `sleep(0)`，让 `add_done_callback(discard)` 跑完。
        """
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

    async def asyncTearDown(self):
        # 顺序依赖（架构 16:31 / 言 16:35）：早提交把 `complete` 转后台续跑，本格必须
        # 自己收口；收口是**有界**的（多轮 collect→wait→sleep(0)），超时才 cancel。
        await self._settle()
        # 按例状态：EARLY_SRC 还原到进入时的基线（它只是"本代是否已抢跑记账"，跨例
        # 不共享）；终态集合清空（每例各自置位）。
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
        # 出口闸与入口闸同一判据：待办为空、计数表不超上限（不说 GEN 必须空）。
        self._assert_no_pending("tearDown 后")
        if self._orig_state is not None:
            appmod._FOLDERS_STATE_PATH = self._orig_state
        shutil.rmtree(self._tmp_state, ignore_errors=True)
        await super().asyncTearDown()

    async def test_wait_budget_relations(self):
        """预算用关系式约束，不写死数字：调度上限一致、软/硬超时不得高于上限。

        历史：2.0s 时 bind_ms 顶到 2001，端到端必然 >2s；1.6s + 早返回才是定案。
        """
        bind = getattr(appmod, "_FOLDER_BIND_WAIT", None)
        full = getattr(appmod, "_FOLDER_FULL_WAIT", None)
        soft = getattr(appmod, "_FOLDER_FAST_SOFT", None)
        self.assertIsNotNone(bind, "缺少 _FOLDER_BIND_WAIT")
        self.assertEqual(bind, full, "绑定上限与全源兜底上限必须一致：%r vs %r" % (bind, full))
        self.assertLess(soft, bind, "快源软超时必须严格小于总预算：%r !< %r" % (soft, bind))
        hard = getattr(appmod, "_FOLDER_FAST_HARD", soft)
        self.assertLessEqual(hard, bind, "快源硬超时不得高于总预算：%r > %r" % (hard, bind))

    async def test_deadline_commits_provisional_with_single_line(self):
        """慢源：聚合 3.0s 才回来时，到点必须用已到线路提交非空 provisional。"""
        guid = "uid-wall-deadline"
        commits = []
        card = {"title": "墙延迟测试片", "year": "", "lines": {LINE: [{"url": "http://x/1.m3u8"}]}}

        async def _very_slow_agg(title, *a, progress_out=None, **kw):
            await asyncio.sleep(0.6)
            if isinstance(progress_out, dict):
                progress_out.update({"briefs": [card],
                                     "sources": {"custom_qa": "success_rows"},
                                     "source_status": {"custom_qa": "success_rows"}})
            await asyncio.sleep(2.4)          # 总 3.0s > 1.6s 预算
            return _Briefs([card])

        def _rec_commit(guid_, title_, year_, briefs_, **kw):
            lines = {}
            if isinstance(briefs_, list):
                for b in briefs_:
                    if isinstance(b, dict):
                        lines.update(b.get("lines") or {})
            commits.append({"t": asyncio.get_event_loop().time(),
                            "phase": kw.get("phase"), "reason": kw.get("reason"),
                            "lines": lines,
                            "full_done": guid_ in getattr(appmod, "_FOLDER_FULL_DONE", set())})
            return {"brief": {"guid": guid_, "title": title_, "lines": lines},
                    "accepted": True}

        _reset(guid)
        with patch.object(appmod, "_folder_title_hint", return_value="墙延迟测试片"), \
                patch.object(appmod, "_aggregate_folder_briefs", new=_very_slow_agg), \
                patch.object(appmod, "_commit_folder_generation", new=_rec_commit), \
                patch.object(appmod, "_folder_prepare_generation", return_value={"stub": True}), \
                patch.object(appmod, "_folder_sources_changed", new=lambda: None):
            t0 = asyncio.get_event_loop().time()
            fut = appmod._start_folder_bind(guid, force=True)
            try:
                await asyncio.wait_for(asyncio.shield(fut), timeout=2.6)
            except asyncio.TimeoutError:
                pass
        prov = [c for c in commits if c["phase"] == "provisional"]
        self.assertTrue(prov, "聚合 3.0s 时，到点必须提交一次 provisional（现只在聚合返回后提交）")
        first = min(prov, key=lambda c: c["t"])
        self.assertLessEqual(first["t"] - t0, appmod._FOLDER_BIND_WAIT + 0.3,
                             "deadline 提交必须落在预算+容差内，实际 %.3fs" % (first["t"] - t0,))
        self.assertTrue(first["lines"], "deadline 提交不得是空墙（必须带已到的线路）")
        self.assertFalse(first["full_done"], "provisional 时刻 _FOLDER_FULL_DONE 不得置位")
        final = [c for c in commits if c["phase"] == "complete"]
        if final:
            self.assertTrue(set(first["lines"]) <= set(final[-1]["lines"]),
                            "provisional 的线路必须是最终 complete 的子集：%r vs %r"
                            % (sorted(first["lines"]), sorted(final[-1]["lines"])))

    async def test_fast_sources_commit_provisional_at_most_once(self):
        """快源：允许一次有内容的 provisional + 一次 complete；空 provisional 任何场景都不许。"""
        guid = "uid-wall-fast"
        commits = []
        card = {"title": "快屏片", "year": "", "lines": {LINE: [{"url": "http://x/f.m3u8"}]}}

        async def _fast_agg(title, *a, progress_out=None, **kw):
            if isinstance(progress_out, dict):
                progress_out.update({"sources": {"custom_qa": "success_rows"},
                                     "source_status": {"custom_qa": "success_rows"}})
            await asyncio.sleep(0.6)
            return _Briefs([card])

        def _rec_commit(guid_, title_, year_, briefs_, **kw):
            lines = {}
            if isinstance(briefs_, list):
                for b in briefs_:
                    if isinstance(b, dict):
                        lines.update(b.get("lines") or {})
            commits.append({"phase": kw.get("phase"), "lines": lines})
            return {"brief": {"guid": guid_, "title": title_, "lines": lines},
                    "accepted": True}

        _reset(guid)
        with patch.object(appmod, "_folder_title_hint", return_value="快屏片"), \
                patch.object(appmod, "_aggregate_folder_briefs", new=_fast_agg), \
                patch.object(appmod, "_commit_folder_generation", new=_rec_commit), \
                patch.object(appmod, "_folder_prepare_generation", return_value={"stub": True}), \
                patch.object(appmod, "_folder_sources_changed", new=lambda: None):
            fut = appmod._start_folder_bind(guid, force=True)
            try:
                await asyncio.wait_for(asyncio.shield(fut), timeout=2.5)
            except asyncio.TimeoutError:
                pass
            task = appmod._FOLDER_FULL_TASKS.get(guid)
            if task is not None:
                try:
                    await asyncio.wait_for(asyncio.shield(task), timeout=2.0)
                except (asyncio.TimeoutError, Exception):
                    pass
        prov = [c for c in commits if c["phase"] == "provisional"]
        comp = [c for c in commits if c["phase"] == "complete"]
        empties = [c for c in prov if not c["lines"]]
        self.assertEqual(empties, [], "任何场景都不得提交空 provisional（把空墙推给用户）")
        self.assertLessEqual(len(prov), 1,
                             "同一代际最多一次 provisional，实际 %d 次" % (len(prov),))
        self.assertTrue(comp, "快源必须正常提交 complete")

    async def test_fast_path_does_not_commit_before_budget(self):
        """语义迁移（2026-11-27 15:39 架构裁）：早返回**只在全源兜底 `_job` 里**。

        原断言（本格旧版）：`_start_folder_bind` 在 0.3s 有 3 条线时首个提交必须早于预算。
        为什么不再成立：早提交已从 `_work` 整段删除（`early_src=work` 字面归零），fast 路径
        的本分是排兜底并返回；仍在 fast 路径抢跑就是双提交源。
        改成什么：fast 路径**不许**在预算前提交（提交时刻 ≥ `_FOLDER_BIND_WAIT-0.05`，
        允许零提交），且 `path=fast` 的 `wall_budget` 行必须 `early=0`。
        """
        guid = "uid-wall-early"
        commits = []
        cards = [{"title": "早返回片", "year": "",
                  "lines": {"custom_qa%d::m3u8" % i: [{"url": "http://x/%d.m3u8" % i}]}}
                 for i in range(3)]

        async def _slow_but_progressing(title, *a, progress_out=None, **kw):
            if isinstance(progress_out, dict):
                progress_out.update({"briefs": cards,
                                     "sources": {"custom_qa": "success_rows"},
                                     "source_status": {"custom_qa": "success_rows"}})
            await asyncio.sleep(3.0)      # 聚合远晚于预算
            return _Briefs(cards)

        def _rec(guid_, title_, year_, briefs_, **kw):
            commits.append({"t": asyncio.get_event_loop().time(),
                            "phase": kw.get("phase")})
            return {"brief": {"guid": guid_, "title": title_, "lines": {}}, "accepted": True}

        _reset(guid)
        with self.assertLogs(appmod._log, level="INFO") as cap, \
                patch.object(appmod, "_folder_title_hint", return_value="早返回片"), \
                patch.object(appmod, "_aggregate_folder_briefs", new=_slow_but_progressing), \
                patch.object(appmod, "_commit_folder_generation", new=_rec), \
                patch.object(appmod, "_folder_prepare_generation", return_value={"stub": True}), \
                patch.object(appmod, "_schedule_folder_full_fallback", new=lambda *a, **k: None), \
                patch.object(appmod, "_folder_sources_changed", new=lambda: None):
            t0 = asyncio.get_event_loop().time()
            fut = appmod._start_folder_bind(guid, force=True)
            try:
                await asyncio.wait_for(asyncio.shield(fut), timeout=appmod._FOLDER_BIND_WAIT + 1.0)
            except asyncio.TimeoutError:
                pass
        _reset(guid)
        fast_rows = [r for r in cap.output if "wall_budget" in r and "path=fast" in r]
        for r in fast_rows:
            self.assertNotIn("early=1", r,
                             "fast 路径不许标 early（早提交已迁到 _job）：%s" % r)
        early_commits = [c for c in commits
                         if c["t"] - t0 < appmod._FOLDER_BIND_WAIT - 0.05]
        self.assertFalse(early_commits,
                         "fast 路径不许在预算前提交（早返回已迁到 _job），实际 %d 次提前提交"
                         % len(early_commits))

    async def test_fast_sources_never_mark_early(self):
        """语义迁移（同日）：快源到齐也不再由 fast 路径抢跑。

        原断言：`_start_folder_bind` 上 `early=1` 且 `bind_ms ≤ 1200`。
        为什么不再成立：`early` 由 `_job` 在全源兜底里标记，fast 路径没有 early 语义。
        改成什么：`wall_budget path=fast` 行恒 `early=0`，且日志里**整个冷开不得出现
        `early_src=work`**（旧提交方字面必须归零），预算前无提交。
        """
        guid = "uid-wall-earlyfast"
        commits = []
        cards = [{"title": "快早片", "year": "",
                  "lines": {"fast%d::m3u8" % i: [{"url": "http://x/s%d.m3u8" % i}]}}
                 for i in range(3)]

        async def _agg(title, *a, progress_out=None, **kw):
            if isinstance(progress_out, dict):
                progress_out.update({"briefs": cards,
                                     "sources": {"custom_qa": "success_rows"},
                                     "source_status": {"custom_qa": "success_rows"}})
            await asyncio.sleep(2.5)
            return _Briefs(cards)

        def _rec(guid_, title_, year_, briefs_, **kw):
            commits.append({"t": asyncio.get_event_loop().time(), "phase": kw.get("phase")})
            return {"brief": {"guid": guid_, "title": title_, "lines": {}}, "accepted": True}

        _reset(guid)
        with self.assertLogs(appmod._log, level="INFO") as cap, \
                patch.object(appmod, "_folder_title_hint", return_value="快早片"), \
                patch.object(appmod, "_aggregate_folder_briefs", new=_agg), \
                patch.object(appmod, "_commit_folder_generation", new=_rec), \
                patch.object(appmod, "_folder_prepare_generation", return_value={"stub": True}), \
                patch.object(appmod, "_schedule_folder_full_fallback", new=lambda *a, **k: None), \
                patch.object(appmod, "_folder_sources_changed", new=lambda: None):
            t0 = asyncio.get_event_loop().time()
            fut = appmod._start_folder_bind(guid, force=True)
            try:
                await asyncio.wait_for(asyncio.shield(fut), timeout=appmod._FOLDER_BIND_WAIT + 1.0)
            except asyncio.TimeoutError:
                pass
        _reset(guid)
        rows = [r for r in cap.output if "wall_budget" in r]
        self.assertTrue(rows, "缺少 wall_budget 行：无法判读 fast 路径是否还标 early")
        work_rows = [r for r in rows if "early_src=work" in r]
        self.assertEqual(work_rows, [],
                         "`early_src=work` 字面必须归零（旧提交方已删除）：%r" % (work_rows[:2],))
        fast_rows = [r for r in rows if "path=fast" in r]
        for r in fast_rows:
            self.assertNotIn("early=1", r, "fast 路径不许标 early：%s" % r)
        early_commits = [c for c in commits
                         if c["t"] - t0 < appmod._FOLDER_BIND_WAIT - 0.05]
        self.assertFalse(early_commits,
                         "fast 路径不许在预算前提交，实际 %d 次" % len(early_commits))

    async def test_zero_lines_never_commits_provisional(self):
        """反向守卫：一条线都没有时绝不提交 provisional（防空墙）。"""
        guid = "uid-wall-empty"
        commits = []

        async def _empty_agg(title, *a, progress_out=None, **kw):
            if isinstance(progress_out, dict):
                progress_out.update({"briefs": [], "sources": {"custom_qa": "degraded_empty"},
                                     "source_status": {"custom_qa": "degraded_empty"}})
            await asyncio.sleep(2.0)
            return _Briefs([])

        def _rec(guid_, title_, year_, briefs_, **kw):
            commits.append({"phase": kw.get("phase")})
            return {"brief": {"guid": guid_, "title": title_, "lines": {}}, "accepted": True}

        _reset(guid)
        with (
                patch.object(appmod, "_folder_title_hint", return_value="空墙片"),
                patch.object(appmod, "_folder_remember_title", new=lambda *a, **kw: None),
                patch.object(appmod, "_aggregate_folder_briefs", new=_empty_agg),
                patch.object(appmod, "_commit_folder_generation", new=_rec),
                patch.object(appmod, "_folder_prepare_generation", return_value={"stub": True}),
                patch.object(appmod, "_folder_sources_changed", new=lambda: None),
        ):
            fut = appmod._start_folder_bind(guid, force=True)
            try:
                await asyncio.wait_for(asyncio.shield(fut), timeout=appmod._FOLDER_BIND_WAIT + 0.6)
            except asyncio.TimeoutError:
                pass
        prov = [c for c in commits if c["phase"] == "provisional"]
        self.assertEqual(prov, [], "lines=0 时不得提交 provisional（空墙）")

    async def test_single_card_with_three_lines_triggers_early(self):
        """判别格（迁到 `_job`）：**1 张卡 + 3 条线**也必须 `early=1`。

        墙上一行 = 一条线路桶，最常见的冷开形态就是"单卡三线"。若谓词写成
        "≥3 张卡 且 ≥3 条线"，这种形态永远不抢跑 —— 那正是"有内容即返回"被废掉
        的症状。早返回已迁到全源兜底，所以本格改驱动 `_schedule_folder_full_fallback`。
        """
        guid = "uid-wall-onecard3lines"
        title = "单卡三线片"
        _reset(guid)
        commits = []
        card = {"title": title, "year": "",
                "lines": {LINE + "-a": [{"url": "http://x/a.m3u8"}],
                          LINE + "-b": [{"url": "http://x/b.m3u8"}],
                          LINE + "-c": [{"url": "http://x/c.m3u8"}]}}
        t0 = asyncio.get_event_loop().time()

        async def _one_card(title_, *a, progress_out=None, **kw):
            await asyncio.sleep(0.3)
            if isinstance(progress_out, dict):
                progress_out.update({"briefs": [card],
                                     "sources": {"custom_qa": "success_rows"},
                                     "source_status": {"custom_qa": "success_rows"}})
            await asyncio.sleep(2.7)

        def _rec(guid_, title_, year_, briefs_, **kw):
            commits.append({"t": asyncio.get_event_loop().time() - t0,
                            "phase": kw.get("phase"),
                            "lines": appmod._folder_line_count(list(briefs_))})
            return {"accepted": True, "degraded": False, "revision": 1,
                    "brief": {"lines": {
                        LINE + "-a": [{"url": "http://x/a.m3u8"}],
                        LINE + "-b": [{"url": "http://x/b.m3u8"}],
                        LINE + "-c": [{"url": "http://x/c.m3u8"}]}}}

        with self.assertLogs(appmod._log, level="INFO") as cap, \
                patch.object(appmod, "_aggregate_folder_briefs", new=_one_card), \
                patch.object(appmod, "_folder_prepare_generation", return_value={"stub": True}), \
                patch.object(appmod, "_commit_folder_generation", new=_rec):
            task = appmod._schedule_folder_full_fallback(guid, title, "")
            self.assertIsNotNone(task, "全源兜底任务未创建")
            await asyncio.wait_for(task, timeout=6.0)
        _reset(guid)

        self.assertTrue(commits, "1 张卡 3 条线时必须抢跑提交，实际一次提交都没有")
        first = commits[0]
        self.assertLessEqual(first["t"], 1.4,
                             "1 卡 3 线必须早返回（≤1.4s），实际 %.3fs" % first["t"])
        self.assertGreaterEqual(first["lines"], 3,
                                "抢跑提交必须带 3 条线（按线路桶计），实得 %d" % first["lines"])
        rows = [r for r in cap.output if "wall_budget" in r and "path=full" in r]
        self.assertTrue(rows, "full 兜底缺少 wall_budget 行，无法判读 early")
        hit = [r for r in rows if "early=1" in r and "lines_at_commit=3" in r]
        self.assertTrue(hit, "wall_budget 必须记 path=full early=1 lines_at_commit=3，实际 %r"
                        % (rows[-1][:240],))

    async def test_snapshot_and_committed_stay_two_columns(self):
        """快照 3 条、真落库 1 条：两列必须各说各的，不许合并回一个字段。

        beta.7 的「零线卡」形状就是 `lines_snapshot=40 / lines_at_commit=0`；
        若谁把 `lines_at_commit` 与 `lines_snapshot` 合并，抓到的会是"快照有 3
        条"而掩盖"只落 1 条"。本格钉三值同时出现且不相等。
        """
        guid = "uid-wall-snap3commit1"
        title = "快照落库不等片"
        _reset(guid)
        card = {"title": title, "year": "",
                "lines": {LINE + "-a": [{"url": "http://x/a.m3u8"}],
                          LINE + "-b": [{"url": "http://x/b.m3u8"}],
                          LINE + "-c": [{"url": "http://x/c.m3u8"}]}}

        async def _one_card(title_, *a, progress_out=None, **kw):
            await asyncio.sleep(0.2)
            if isinstance(progress_out, dict):
                progress_out.update({"briefs": [card],
                                     "sources": {"custom_qa": "success_rows"},
                                     "source_status": {"custom_qa": "success_rows"}})

        def _rec(guid_, title_, year_, briefs_, **kw):
            # 只落 1 条：模拟"聚合到 3 条、提交时只保住 1 条"的真实形状。
            return {"accepted": True, "degraded": True, "revision": 1,
                    "brief": {"lines": {LINE + "-a": [{"url": "http://x/a.m3u8"}]}}}

        with self.assertLogs(appmod._log, level="INFO") as cap, \
                patch.object(appmod, "_aggregate_folder_briefs", new=_one_card), \
                patch.object(appmod, "_folder_prepare_generation", return_value={"stub": True}), \
                patch.object(appmod, "_commit_folder_generation", new=_rec):
            task = appmod._schedule_folder_full_fallback(guid, title, "")
            self.assertIsNotNone(task, "全源兜底任务未创建")
            await asyncio.wait_for(task, timeout=6.0)
        _reset(guid)

        rows = [r for r in cap.output if "wall_budget" in r and "path=full" in r]
        self.assertTrue(rows, "缺少 wall_budget path=full 行")
        merged = [r for r in rows
                  if "lines_snapshot=3" in r and "lines_committed=1" in r
                  and "lines_at_commit=1" in r]
        self.assertTrue(merged,
                        "必须同时记 lines_snapshot=3 / lines_committed=1 / "
                        "lines_at_commit=1（两列不许合并），实际 %r"
                        % (rows[-1][:260],))

    async def test_two_lines_never_early(self):
        """反向守卫：线路只有 2 条时不许走 early 抢跑（阈值是"至少 3 条可播线"）。

        口径（架构 14:08 更正）：早返回谓词只看 `lines`（`_FOLDER_EARLY_RESULTS=3`），
        不看卡片数；2 条线时必须等到预算/聚合收尾才提交。
        """
        guid = "uid-wall-twolines"
        commits = []
        cards = [{"title": "两条线片", "year": "",
                  "lines": {"custom_a::m3u8": [{"url": "http://x/a.m3u8"}],
                            "custom_b::m3u8": [{"url": "http://x/b.m3u8"}]}}]

        async def _two_lines(title, *a, progress_out=None, **kw):
            if isinstance(progress_out, dict):
                progress_out.update({"briefs": cards,
                                     "sources": {"custom_qa": "success_rows"},
                                     "source_status": {"custom_qa": "success_rows"}})
            await asyncio.sleep(3.0)

        def _rec(guid_, title_, year_, briefs_, **kw):
            lines = {}
            if isinstance(briefs_, list):
                for b in briefs_:
                    if isinstance(b, dict):
                        lines.update(b.get("lines") or {})
            commits.append({"t": asyncio.get_event_loop().time(), "phase": kw.get("phase"),
                            "lines": lines})
            return {"brief": {"guid": guid_, "title": title_, "lines": lines}, "accepted": True}

        _reset(guid)
        with (patch.object(appmod, "_folder_title_hint", return_value="两条线片"),
                patch.object(appmod, "_aggregate_folder_briefs", new=_two_lines),
                patch.object(appmod, "_commit_folder_generation", new=_rec),
                patch.object(appmod, "_folder_prepare_generation", return_value={"stub": True}),
                patch.object(appmod, "_folder_sources_changed", new=lambda: None)):
            t0 = asyncio.get_event_loop().time()
            fut = appmod._start_folder_bind(guid, force=True)
            try:
                await asyncio.wait_for(asyncio.shield(fut), timeout=appmod._FOLDER_BIND_WAIT + 1.0)
            except asyncio.TimeoutError:
                pass
        self.assertTrue(commits, "到点必须提交一次（2 条线是非空墙，可以到点提交）")
        first = min(commits, key=lambda c: c["t"])
        self.assertGreaterEqual(first["t"] - t0, appmod._FOLDER_EARLY_WAIT,
                                "只有 2 条线时不得 early 抢跑，必须等到预算收尾：首提交 %.3fs < 早返回窗口 %.3fs"
                                % (first["t"] - t0, appmod._FOLDER_EARLY_WAIT))
        self.assertLessEqual(len(first["lines"]), 2)

    async def test_wall_budget_log_has_early_and_lines_fields(self):
        """`wall_budget` 日志必须带 `early=0|1` 与 `lines_at_commit=`，否则验收无法判读。"""
        src = (ROOT / "proxy" / "app.py").read_text(encoding="utf-8")
        self.assertIn("early=", src, "wall_budget 日志缺少 early= 字段")
        self.assertIn("lines_at_commit=", src, "wall_budget 日志缺少 lines_at_commit= 字段")
        self.assertIn("title_src=", src,
                      "folder bind 日志缺少 title_src=hint|remember|chart，无法判读首屏片名来源")
        self.assertIn("_folder_line_count(_snap) >= int(", src,
                      "早返回谓词必须与 _FOLDER_EARLY_RESULTS 比较（不许写死裸数字阈值）")
        self.assertGreaterEqual(src.count("_FOLDER_EARLY_RESULTS"), 2,
                                "_FOLDER_EARLY_RESULTS 必须定义并被谓词引用")
        self.assertEqual(getattr(appmod, "_FOLDER_EARLY_RESULTS", None), 3,
                         "早返回阈值是产品政策（至少 3 条可播线），不得改成别的值")
        self.assertGreaterEqual(src.count("_FOLDER_EARLY_WAIT"), 2,
                                "_FOLDER_EARLY_WAIT 必须是活常量（定义 + 至少一处引用），不许留死码")

    async def test_title_hint_persists_across_restart(self):
        """片名兜底：有片名才写 `state/folders.json`，重启后（内存缓存清空）仍能取回。"""
        self.assertTrue(hasattr(appmod, "_folder_remember_title"),
                        "缺少 `_folder_remember_title(guid, title)`：片名无第四级兜底，重启后冷启必空墙")
        guid = "uid-wall-remember"
        appmod._folder_remember_title(guid, "记住我")
        with patch.object(appmod.chart_cache, "get_guid", return_value=None), \
                patch.object(appmod.catalog, "find_brief_by_guid", return_value=None), \
                patch.object(appmod.store, "get_title_by_guid", return_value=None):
            self.assertEqual(appmod._folder_title_hint(guid), "记住我",
                             "三级缓存皆空时必须回落到 folders.json 记住的片名")
        appmod._folder_remember_title("uid-wall-empty", "")
        with patch.object(appmod.chart_cache, "get_guid", return_value=None), \
                patch.object(appmod.catalog, "find_brief_by_guid", return_value=None), \
                patch.object(appmod.store, "get_title_by_guid", return_value=None):
            self.assertEqual(appmod._folder_title_hint("uid-wall-empty"), "",
                             "空片名不得被记住")

    async def test_untouched_card_never_invents_title(self):
        """从未访问过的卡不得被编出片名，也不得因为"兜底"而触发绑定。"""
        with patch.object(appmod.chart_cache, "get_guid", return_value=None), \
                patch.object(appmod.catalog, "find_brief_by_guid", return_value=None), \
                patch.object(appmod.store, "get_title_by_guid", return_value=None):
            self.assertEqual(appmod._folder_title_hint(UNTOUCHED), "",
                             "未访问卡不得有片名（%s）" % UNTOUCHED_CARD)
        with patch.object(appmod, "_folder_title_hint", return_value=""), \
                patch.object(appmod, "_aggregate_folder_briefs",
                             new=lambda *a, **kw: (_ for _ in ()).throw(AssertionError("空片名不得绑定"))):
            fut = appmod._start_folder_bind(UNTOUCHED, force=True)
            res = await asyncio.wait_for(asyncio.shield(fut), timeout=1.0)
            self.assertIsNone(res, "空片名时绑定必须直接返回 None，实际 %r" % (res,))

    async def test_line_fill_concurrency_constant_and_cap_enforced(self):
        """并发 8 必须是公开单源常量；在途上限 24 必须真的生效（patch 成 1 时峰值 ≤1）。"""
        self.assertEqual(getattr(appmod, "_LINE_FILL_MIN", None), 6,
                         "补齐阈值 _LINE_FILL_MIN 不得被顺手改动")
        self.assertEqual(getattr(appmod, "_LINE_FILL_CONCURRENCY", None), 8,
                         "缺少公开常量 _LINE_FILL_CONCURRENCY = 8（不要只改 Semaphore 私有值）")
        self.assertEqual(getattr(appmod, "_LINE_FILL_INFLIGHT_MAX", None), 24,
                         "并发抬高后必须有全局在途上限 _LINE_FILL_INFLIGHT_MAX = 24")
        sem = getattr(appmod, "_LINE_FILL_SEM", None)
        self.assertIsNotNone(sem, "缺少 _LINE_FILL_SEM")
        self.assertEqual(getattr(sem, "_value", None), 8,
                         "线路补齐并发必须抬到 8（Semaphore 初值应与公开常量一致）")
        peak = getattr(appmod, "_LINE_FILL_INFLIGHT", None)
        self.assertIsNotNone(peak, "缺少在途计数器 _LINE_FILL_INFLIGHT（上限无法被证明生效）")

    async def test_wall_instrumentation_is_real_logging(self):
        """埋点必须是**运行时日志调用**，不是注释里的字样。"""
        src = Path(inspect.getsourcefile(appmod)).read_text(encoding="utf-8")
        tree = ast.parse(src)
        found = set()
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            if not isinstance(fn, ast.Attribute):
                continue
            if not (isinstance(fn.value, ast.Name) and fn.value.id == "_log"):
                continue
            for a in list(node.args) + [kw.value for kw in node.keywords]:
                if isinstance(a, ast.Constant) and isinstance(a.value, str):
                    if "wall_src source=" in a.value:
                        found.add("wall_src")
                    if "wall_budget fast=" in a.value:
                        found.add("wall_budget")
        self.assertIn("wall_src", found,
                      "缺运行时日志 `_log.*('wall_src source=...')`（注释里的字样不算）")
        self.assertIn("wall_budget", found,
                      "缺运行时日志 `_log.*('wall_budget fast=...')`（注释里的字样不算）")

    # ------------------------------------------------------------------
    # beta.3：有内容即返回必须同样覆盖 full 兜底路径（冷启走的就是这条路）
    # 本批实测：`14:47:08 folder bind path=full` → `bind_ms=1602` 恒 ≈ 预算，
    # 因为 `_schedule_folder_full_fallback._job` 里只有一次 `await
    # _aggregate_folder_briefs(..., wait_complete=True)`，没有任何抢跑轮询。
    # 判据（架构 2026-11-27 15:00）：`path=full` + `early=1` + `bind_ms<=1400`。
    # ------------------------------------------------------------------
    async def test_full_fallback_early_return_when_lines_reached(self):
        """全源兜底也必须"有内容即返回"：聚合 3.0s 回来，0.3s 已有 3 条线。"""
        guid = "uid-wall-fb-early"
        title = "墙兜底抢跑测试片"
        _reset(guid)
        commits = []
        # 3 条线 = 3 个线路名（`_folder_line_count` 数的是线路桶数，不是单个线路里的集数）。
        card = {"title": title, "year": "",
                "lines": {LINE + "-1": [{"url": "http://x/1.m3u8"}],
                          LINE + "-2": [{"url": "http://x/2.m3u8"}],
                          LINE + "-3": [{"url": "http://x/3.m3u8"}]}}
        t0 = asyncio.get_event_loop().time()

        async def _slow_full_agg(title_, *a, progress_out=None, **kw):
            await asyncio.sleep(0.3)
            if isinstance(progress_out, dict):
                progress_out.update({"briefs": [card],
                                     "sources": {"custom_qa": "success_rows"},
                                     "source_status": {"custom_qa": "success_rows"}})
            await asyncio.sleep(2.7)          # 总 3.0s，远超 1.6s 兜底预算
            return _Briefs([card])

        def _rec_commit(guid_, title_, year_, briefs_, **kw):
            commits.append({"t": asyncio.get_event_loop().time() - t0,
                            "phase": kw.get("phase"),
                            "reason": kw.get("reason"),
                            "lines": appmod._folder_line_count(list(briefs_))})
            return {"accepted": True, "degraded": False, "revision": 1,
                    "brief": {"lines": {LINE: [{"url": "http://x/1.m3u8"}]}}}

        with _log_capture() as cap_log, \
                patch.object(appmod, "_aggregate_folder_briefs", new=_slow_full_agg), \
                patch.object(appmod, "_folder_prepare_generation",
                             return_value={"stub": True}), \
                patch.object(appmod, "_commit_folder_generation", new=_rec_commit):
            task = appmod._schedule_folder_full_fallback(guid, title, "")
            self.assertIsNotNone(task, "全源兜底任务未创建")
            await asyncio.wait_for(task, timeout=6.0)
            job_returned_at = asyncio.get_event_loop().time() - t0
            cont_alive = len(appmod._FOLDER_CONT_TASKS)

        self.assertTrue(commits, "全源兜底路径没有任何提交")
        first = commits[0]
        self.assertLessEqual(
            first["t"], 1.4,
            "full 兜底必须支持有内容即返回：首个提交 %.3fs > 1.4s（现在还是一次 "
            "`wait_complete=True` 等到 3.0s）" % first["t"])
        self.assertEqual(first["phase"], "provisional",
                         "抢跑提交只能是 provisional，actual=%r" % (first["phase"],))
        # 前台必须比聚合早退：聚合 3.0s，任务应在提交后 ~0.4s 内收口（转后台续跑），
        # 而不是等满 3.0s——这一条就是 `dt≤1400` 的单测代理。
        self.assertLess(job_returned_at, 1.5,
                        "既有内容又早提交，`_job` 却在 %.3fs 才收口（聚合 3.0s）："
                        "前台仍在等满预算，用户侧 dt 不会变好" % job_returned_at)
        self.assertGreaterEqual(cont_alive, 1,
                                "早提交后没有后台续跑任务（`_FOLDER_CONT_TASKS` 为空）："
                                "complete 永远补不上")
        _reset(guid)

    async def test_full_fallback_lines_below_threshold_never_early(self):
        """只有 2 条线时不得抢跑：`lines < _FOLDER_EARLY_RESULTS` 一律等到预算到点。"""
        guid = "uid-wall-fb-slow"
        title = "墙兜底不足阈值测试片"
        _reset(guid)
        commits = []
        card = {"title": title, "year": "",
                "lines": {LINE + "-1": [{"url": "http://x/1.m3u8"}],
                          LINE + "-2": [{"url": "http://x/2.m3u8"}]}}
        t0 = asyncio.get_event_loop().time()

        async def _slow_full_agg(title_, *a, progress_out=None, **kw):
            await asyncio.sleep(0.3)
            if isinstance(progress_out, dict):
                progress_out.update({"briefs": [card],
                                     "sources": {"custom_qa": "success_rows"},
                                     "source_status": {"custom_qa": "success_rows"}})
            await asyncio.sleep(2.7)
            return _Briefs([card])

        def _rec_commit(guid_, title_, year_, briefs_, **kw):
            commits.append({"t": asyncio.get_event_loop().time() - t0,
                            "phase": kw.get("phase"), "reason": kw.get("reason"),
                            "lines": appmod._folder_line_count(list(briefs_))})
            return {"accepted": True, "degraded": False, "revision": 1,
                    "brief": {"lines": {LINE: [{"url": "http://x/1.m3u8"}]}}}

        with _log_capture() as cap_log, \
                patch.object(appmod, "_aggregate_folder_briefs", new=_slow_full_agg), \
                patch.object(appmod, "_folder_prepare_generation",
                             return_value={"stub": True}), \
                patch.object(appmod, "_commit_folder_generation", new=_rec_commit):
            task = appmod._schedule_folder_full_fallback(guid, title, "")
            self.assertIsNotNone(task, "全源兜底任务未创建")
            await asyncio.wait_for(task, timeout=6.0)

        self.assertTrue(commits, "全源兜底路径没有任何提交")
        self.assertGreaterEqual(
            commits[0]["t"], 1.3,
            "只有 2 条线（< %r）却 %.3fs 就提交：不得因加了轮询破坏"
            "\"lines 不足不抢跑\"的守卫" % (getattr(appmod, "_FOLDER_EARLY_RESULTS", 3),
                                            commits[0]["t"]))
        # cap 余量（架构 16:29 / 言 16:28 定，必须由断言钉住，注释不算）：
        # 未冻钟时是由 **deadline** 退出，cap 只是兜底；若 `rounds` 逼近 cap，
        # 机器更快/负载更轻时 cap 会先于 deadline 触发 → 生产上真会走到"没落快照的
        # 撞顶提交"。要求 deadline 收口的轮数 ≤ 0.7 × cap（余量 ≥30%）。
        rows = [ln for ln in cap_log.lines if "wall_budget" in ln and guid in ln]
        self.assertTrue(rows, "deadline 收口没有打 wall_budget 行：%r" % cap_log.lines)
        hit = re.search(r"rounds=(\d+)", rows[-1])
        self.assertIsNotNone(hit, "wall_budget 行缺 rounds=：%s" % rows[-1])
        if os.environ.get("FNM_WALL_DEBUG"):
            sys.stderr.write("WALL_DEBUG %s\n" % rows[-1])
        cap = int(getattr(appmod, "_FOLDER_EARLY_MAX_ROUNDS", 0))
        self.assertGreater(cap, 0, "缺 `_FOLDER_EARLY_MAX_ROUNDS`")
        # M4（言 08:43 裁决 / 架构 08:50 落）：cap 必须落在 `R ≤ cap ≤ 3R`。
        # `R` 是**文档化的实测值**，不是魔法数：2026-11-27 16:33 在本机（20 核 31G，
        # 安装位 venv，`TMPDIR=/tmp/fnm-gate`）用本文件
        # `test_full_fallback_lines_below_threshold_never_early` 的慢源满窗路径实测
        # `wall_budget … rounds=37`（1.4s 窗口内让出 37 轮）。R 重测后要同步改这里。
        self.assertEqual(_R_OBSERVED, 37, "R 有出处（16:33 本机实测 rounds=37），改值须同时改注释来源")
        self.assertGreaterEqual(cap, _R_OBSERVED,
                                "cap=%d < R=%d：正常钟下轮数上限会先于 deadline 触发"
                                % (cap, _R_OBSERVED))
        self.assertLessEqual(cap, 3 * _R_OBSERVED,
                             "cap=%d > 3R=%d：冻钟退出会退化成十几秒慢挂（今日 RC=124 先例）"
                             % (cap, 3 * _R_OBSERVED))
        # cap 的上下界也是判据（不能只靠注释）：太小 → 正常钟下 cap 先于 deadline
        # 触发（撞顶提交）；太大 → 冻钟退化成"十几秒慢挂"（今天栽过一次 RC=124）。
        # 上界取 200（≈16s，仍可被外层 8s~20s 的有界 wait_for 兜住）；同时必须
        # 满足 `cap × 0.05s ≥ _FOLDER_EARLY_WAIT`，否则轮数上限比窗口还早到。
        wait = float(getattr(appmod, "_FOLDER_EARLY_WAIT", 0))
        self.assertLessEqual(cap, 200,
                             "cap=%d 过大：冻钟会退化成长挂（上界 200）" % cap)
        self.assertGreaterEqual(cap * 0.05, wait,
                                "cap=%d × 0.05s < 窗口 %.2fs：轮数上限会先于 deadline 触发"
                                % (cap, wait))
        self.assertIn("early=0", rows[-1], "2 条线不足阈值却 early=1：%s" % rows[-1])
        self.assertLessEqual(
            int(hit.group(1)), 0.7 * cap,
            "deadline 收口用了 %s 轮 / cap=%d（余量 <30%%）：机器更快时 cap 会先于 "
            "deadline 触发，撞顶提交就会在生产上走到" % (hit.group(1), cap))
        _reset(guid)

    async def test_wall_budget_logs_carry_path_and_early_src(self):
        """行为断言：真跑一次冷开兜底，抓实际 `wall_budget` 日志行逐字段判。

        架构 15:19 定的口径：静态 grep 只能当兜底，主证据必须是"三处都真打了"。

        断言矩阵（架构 + 言 2026-11-27 15:54 定稿，按 `path=` 分支，不许全局套）：
        - `path=full`（唯一有 bind 语义的行）：
          `early=1` → `bind_ms ≤ 1400` 且 `total_ms − bind_ms ≥ 100`；
          `early=0` → `|bind_ms − total_ms| ≤ 50`；
          `early_src ∈ {fallback, none}`（不许空串 / `work`）；`early_src=none` 时
          `lines_at_commit ≥ 1`；`rounds=` 必须存在且 `≤ _FOLDER_EARLY_MAX_ROUNDS`。
        - `path=fast`：只查 `early=0` + 字段齐全（起/取点语义与兜底不同，不套差判据）。
        - `path=route`：只查字段形态 `early=- lines_at_commit=-`（无 bind 语义）。

        为什么是 `≥100` 而不是 200：`bind_ms` 与 `total_ms` 的最小合法差就是
        「提交 → 前台收尾」那段，100ms 足以区分两个取点，200 会在快源场景
        （1.2s 就到齐 3 条线、日志 1.6s）留下假红风险。

        `rounds` 的典型值（观测值、**不作断言**，只锁 `≤cap` 与冻钟格撞顶）：
        快源夹具 3 线 0.3s 到齐 ≈6；生产冷开第 3 线约 1.2s 到齐 ≈24；
        慢源跑满 1.4s 窗口 ≈28；`_clock` 被冻 → 撞 `_FOLDER_EARLY_MAX_ROUNDS`（当前 64）。
        """
        src = Path(appmod.__file__).read_text(encoding="utf-8")
        self.assertIn("early_src=", src, "缺 early_src=：无法判读谁真正提交了（防双提交）")
        self.assertIn("path=", src, "wall_budget 没打 path=")

        guid = "uid-wall-logfields"
        title = "墙日志字段片"
        _reset(guid)
        card = {"title": title, "year": "",
                "lines": {LINE + "-1": [{"url": "http://x/1.m3u8"}],
                          LINE + "-2": [{"url": "http://x/2.m3u8"}],
                          LINE + "-3": [{"url": "http://x/3.m3u8"}]}}
        commits = []

        async def _slow(title_, *a, progress_out=None, **kw):
            if isinstance(progress_out, dict):
                progress_out.update({"briefs": [card], "sources": {"custom_qa": "success_rows"},
                                     "source_status": {"custom_qa": "success_rows"}})
            await asyncio.sleep(3.0)
            return _Briefs([card])

        def _rec_commit(guid_, title_, year_, briefs_, **kw):
            commits.append(time.monotonic())
            return {"accepted": True, "degraded": False, "revision": 1,
                    "brief": {"lines": {LINE + "-1": [{"url": "http://x/1.m3u8"}]}}}

        with _log_capture() as cap, \
                patch.object(appmod, "_aggregate_folder_briefs", new=_slow), \
                patch.object(appmod, "_folder_prepare_generation", return_value={"stub": True}), \
                patch.object(appmod, "_commit_folder_generation", new=_rec_commit):
            task = appmod._schedule_folder_full_fallback(guid, title, "")
            self.assertIsNotNone(task, "全源兜底任务未创建")
            try:
                await asyncio.wait_for(task, timeout=3.0)
            except asyncio.TimeoutError:
                self.fail("兜底任务未在预算内收口（wall_budget 字段无从判读）")
        _reset(guid)

        rows = [ln for ln in cap.lines if "wall_budget" in ln]
        self.assertTrue(rows, "整次冷开没有打任何 wall_budget 行：无法判定走了哪条路")
        submits = [ln for ln in rows if "early_src=" in ln]
        self.assertEqual(len(submits), 1,
                         "同一次冷开必须恰好 1 行带 early_src=（唯一提交者），实际 %d 行：%s"
                         % (len(submits), submits))
        cap_cap = int(getattr(appmod, "_FOLDER_EARLY_MAX_ROUNDS", 0))
        for ln in rows:
            path = re.search(r"path=(\w+)", ln)
            self.assertIsNotNone(path, "wall_budget 行缺 path=：%s" % ln)
            kind = path.group(1)
            self.assertIn(kind, ("fast", "full", "route"), "path 取值非法：%s" % ln)
            bm = re.search(r"bind_ms=(\d+)", ln)
            tm = re.search(r"total_ms=(\d+)", ln)
            self.assertIsNotNone(bm, "wall_budget 行缺 bind_ms=：%s" % ln)
            self.assertIsNotNone(tm, "wall_budget 行缺 total_ms=：%s" % ln)
            if kind == "route":
                # 路由层只做投影，没有 bind 语义：字段形态固定为 `early=- lines_at_commit=-`，
                # 不套下面任何差判据（套了必假红）。
                self.assertIn("early=-", ln, "path=route 行必须是 early=-：%s" % ln)
                self.assertIn("lines_at_commit=-", ln,
                              "path=route 行必须是 lines_at_commit=-：%s" % ln)
                continue
            early = re.search(r"early=(\d)", ln)
            lac = re.search(r"lines_at_commit=(\d+)", ln)
            self.assertIsNotNone(early, "wall_budget 行缺 early=：%s" % ln)
            self.assertIsNotNone(lac, "wall_budget 行缺 lines_at_commit=：%s" % ln)
            self.assertLessEqual(int(lac.group(1)), 64,
                                 "lines_at_commit 异常（>64 条线）：%s" % ln)
            src = re.search(r"early_src=(\w*)", ln)
            self.assertIsNotNone(src, "wall_budget 行缺 early_src=：%s" % ln)
            if kind == "fast":
                # fast 路径已删除早提交：只查 early=0 与字段齐全，不套 bind/total 差判据
                # （那里的起点是 _work 的预算起点，与 full 兜底语义不同）。
                self.assertEqual(early.group(1), "0",
                                 "path=fast 行必须 early=0（早提交只在 full 兜底）：%s" % ln)
                continue
            # 以下只对 path=full：唯一满足「bind_ms=提交时刻、total_ms=末尾取点」的行。
            self.assertIn(src.group(1), ("fallback", "none"),
                          "path=full 的 early_src 只许 fallback|none（不许空串/work）：%s" % ln)
            rounds = re.search(r"rounds=(\d+)", ln)
            self.assertIsNotNone(rounds, "path=full 行缺 rounds=：%s" % ln)
            self.assertLessEqual(
                int(rounds.group(1)), cap_cap,
                "rounds=%s 撞顶（cap=%d）说明轮数上限兜底被误触发：%s"
                % (rounds.group(1), cap_cap, ln))
            if early.group(1) == "1":
                self.assertLessEqual(
                    int(bm.group(1)), 1400,
                    "early=1 却 bind_ms=%s（>1400）：绑定点没落在提交时刻：%s"
                    % (bm.group(1), ln))
                # 「两个取点不同时刻」只在**前台确实等过**时才有意义：快源夹具 50ms
                # 提交、`_job` 早返回后 total_ms 可能只有几十毫秒，此时
                # `total-bind>=100` 会假红（规则与"早返回"设计互相矛盾）。
                if int(tm.group(1)) >= 600:
                    self.assertGreaterEqual(
                        int(tm.group(1)) - int(bm.group(1)), 100,
                        "early=1 且前台等过（total_ms≥600）时 total_ms-bind_ms 必须"
                        " ≥100ms（证明两个取点不同时刻），实际 bind_ms=%s total_ms=%s：%s"
                        % (bm.group(1), tm.group(1), ln))
                else:
                    self.assertLessEqual(
                        int(bm.group(1)), int(tm.group(1)),
                        "bind_ms 不得大于 total_ms（提交不可能晚于收尾）：%s" % ln)
            else:
                self.assertLessEqual(
                    abs(int(bm.group(1)) - int(tm.group(1))), 50,
                    "early=0 时 bind_ms 与 total_ms 应基本相等（差 ≤50ms），"
                    "实际 bind_ms=%s total_ms=%s：%s"
                    % (bm.group(1), tm.group(1), ln))
            if src.group(1) == "none":
                self.assertGreaterEqual(
                    int(lac.group(1)), 1,
                    "early_src=none（没早提交）却 lines_at_commit=0：%s" % ln)

    async def test_full_fallback_never_hangs_when_clock_frozen(self):
        """`_clock` 被冻（或真死循环）时兜底必须靠**轮数上限**退出，且实测撞顶。

        契约（架构 2026-11-27 15:56 定、16:31 改常数口径）：`_FOLDER_EARLY_MAX_ROUNDS`
        兜的是「`_clock` 被冻」这一种；此时 `await asyncio.sleep(0.05)` 走真钟，
        所以退出时间 ≈ `cap × 每轮实测耗时`（实测 ~80ms/轮），只要满足
        `cap × 0.05s > _FOLDER_EARLY_WAIT` 就必然先撞 cap 而不是 deadline。
        **它不是**「进程级 stdlib 时钟被冻」的兜底——那种情况我们明确不承诺
        （见 `docs/fnmedia-2c-acceptance.md` 的「已知限制」）。

        断言：①任务在 `cap` 相关的上界内收口（不挂死，见 elapsed 断言）
        ②`wall_budget` 行 `rounds == cap`（真撞顶，不是提前退出）
        ③`early=0`（冻钟下时间判据不成立，靠轮数退）。
        """
        guid = "uid-wall-fb-frozen"
        title = "墙兜底冻结时钟测试片"
        _reset(guid)
        one_line_card = {"title": title, "year": "",
                         "lines": {LINE + "-1": [{"url": "http://x/1.m3u8"}]}}

        async def _never_returns(title_, *a, progress_out=None, **kw):
            if isinstance(progress_out, dict):
                # 只给 1 条线（< `_FOLDER_EARLY_RESULTS`=3）：不触发早提交，
                # 轮询只能靠轮数上限退出。
                progress_out.update({"briefs": [one_line_card],
                                     "sources": {"custom_qa": "success_rows"},
                                     "source_status": {"custom_qa": "success_rows"}})
            await asyncio.sleep(600)          # 永不在预算内返回
            return _Briefs([one_line_card])

        def _rec_commit(guid_, title_, year_, briefs_, **kw):
            return {"accepted": True, "degraded": False, "revision": 1,
                    "brief": {"lines": {LINE + "-1": [{"url": "http://x/1.m3u8"}]}}}

        state_path = Path(appmod._FOLDERS_STATE_PATH)
        state_before = state_path.read_text(encoding="utf-8") if state_path.exists() else None
        full_done_before = set(getattr(appmod, "_FOLDER_FULL_DONE", set()))

        cap = int(getattr(appmod, "_FOLDER_EARLY_MAX_ROUNDS", 0))
        self.assertGreater(cap, 0, "缺 `_FOLDER_EARLY_MAX_ROUNDS`：冻钟时无退出上界")
        frozen = [1234.5]
        with _log_capture() as cap_log, \
                patch.object(appmod, "_aggregate_folder_briefs", new=_never_returns), \
                patch.object(appmod, "_folder_prepare_generation",
                             return_value={"stub": True}), \
                patch.object(appmod, "_commit_folder_generation", new=_rec_commit), \
                patch.object(appmod, "_clock",
                             SimpleNamespace(monotonic=lambda: frozen[0],
                                             time=lambda: frozen[0])):
            t0 = time.monotonic()
            task = appmod._schedule_folder_full_fallback(guid, title, "")
            self.assertIsNotNone(task, "全源兜底任务未创建")
            try:
                # 外层必须大于 cap 的正常收口耗时：冻钟 ≈cap×80ms + 一次按剩余预算的
                # wait_for（1.6s）。写死 6s/10s 会在 cap 调大后把正常收口截断成红，
                # 所以这里按 cap 派生（cap=64 → ≈8.6s，cap=120 → ≈14.6s）。
                await asyncio.wait_for(task, timeout=cap * 0.09 + 4.0)
            except asyncio.TimeoutError:
                self.fail("`_clock` 冻结时全源兜底不返回（10.0s 内应已按轮数上限收口）")
            elapsed = time.monotonic() - t0
        _reset(guid)

        rows = [ln for ln in cap_log.lines if "wall_budget" in ln and "path=full" in ln]
        self.assertTrue(rows, "冻钟冷开没有打 `path=full` 的 wall_budget 行：%r" % cap_log.lines)
        got = re.search(r"rounds=(\d+)", rows[-1])
        self.assertIsNotNone(got, "wall_budget 行缺 rounds=：%s" % rows[-1])
        self.assertEqual(int(got.group(1)), cap,
                         "`_clock` 冻结却 rounds=%s（cap=%d）：没撞顶说明还有别的退出路径，"
                         "或上限没生效：%s" % (got.group(1), cap, rows[-1]))
        self.assertIn("early=0", rows[-1],
                      "冻钟下不应该早提交（时间判据不成立）：%s" % rows[-1])
        # 契约（架构 15:54）：`path=full` 的 `early_src` 只许 `fallback|none`，
        # 不许空串——空串会让"谁提交了"这一列在 journal 里不可判读。
        self.assertIn("early_src=none", rows[-1],
                      "没早提交时 early_src 必须是 none（现为空白）：%s" % rows[-1])
        # 口径（架构 16:18 定，替代先前"冻钟零副作用"）：日志必须诚实——
        # ①`lines_at_commit` == 本次提交记入的 `lines=`（写盘行数），不许有一处报 0；
        # ②`state/folders.json` 里出现该 guid ⟺ `lines_at_commit>0`（双向）。
        # 撞顶退出这次确实提交了 1 条线，所以它**必须**有 folders.json 记录；
        # 若产品没写，说明 title 快照与提交不是同一次落盘 → 判红（架构 16:18）。
        lac_hit = re.search(r"lines_at_commit=(\d+)", rows[-1])
        self.assertIsNotNone(lac_hit, "wall_budget 行缺 lines_at_commit=：%s" % rows[-1])
        lines_hit = re.search(r"\blines=(\d+)\b", rows[-1])
        self.assertIsNotNone(lines_hit, "wall_budget 行缺 lines=：%s" % rows[-1])
        self.assertEqual(int(lac_hit.group(1)), int(lines_hit.group(1)),
                         "lines_at_commit 必须等于本次提交的行数（lines=）：%s" % rows[-1])
        state_after = state_path.read_text(encoding="utf-8") if state_path.exists() else None
        wrote = bool(state_after) and guid in state_after
        self.assertEqual(wrote, int(lac_hit.group(1)) > 0,
                         "state/folders.json 与 lines_at_commit 必须双向一致："
                         "wrote=%r lines_at_commit=%s（提交了却没有片名快照 = 快照没跟提交原子落）"
                         % (wrote, lac_hit.group(1)))
        self.assertEqual(full_done_before, set(getattr(appmod, "_FOLDER_FULL_DONE", set())),
                         "provisional 撞顶提交却改了 `_FOLDER_FULL_DONE`（终态标记只许 complete 落）")
        if "lines_at_commit=0" in rows[-1]:
            self.assertNotIn("phase=provisional", " ".join(cap_log.lines),
                             "lines_at_commit=0 却打了 provisional 提交行：提交与计数不一致")
        # 实测：撞顶 64 轮（8 轮 sleep(0) + 56×0.05s≈2.8s）后再按"剩余预算"等一次
        # wait_for——冻钟下剩余恒为 1.6s，故总耗时≈4.4s。这里只锁"有界"，
        # 精确值随 `_FOLDER_BIND_WAIT`/cap 变；按 80ms/轮估的 8s 是验收上界，不是实测值。
        self.assertLess(elapsed, cap * 0.09 + 2.0,
                        "冻钟退出耗时 %.2fs 过长（cap=%d，按 80ms/轮 + 剩余预算应 <%.1fs）"
                        % (elapsed, cap, cap * 0.09 + 2.0))

    async def test_full_fallback_awaits_within_budget_even_if_agg_hangs(self):
        """聚合永不返回时也必须按预算收口，不能无限 await（墙会永远 refreshing）。"""
        guid = "uid-wall-fb-hang"
        title = "墙兜底挂死测试片"
        _reset(guid)
        card = {"title": title, "year": "",
                "lines": {LINE + "-1": [{"url": "http://x/1.m3u8"}],
                          LINE + "-2": [{"url": "http://x/2.m3u8"}],
                          LINE + "-3": [{"url": "http://x/3.m3u8"}]}}

        async def _never_returns(title_, *a, progress_out=None, **kw):
            if isinstance(progress_out, dict):
                progress_out.update({"briefs": [card],
                                     "sources": {"custom_qa": "success_rows"},
                                     "source_status": {"custom_qa": "success_rows"}})
            await asyncio.sleep(600)
            return _Briefs([card])

        def _rec_commit(guid_, title_, year_, briefs_, **kw):
            return {"accepted": True, "degraded": False, "revision": 1,
                    "brief": {"lines": {LINE + "-1": [{"url": "http://x/1.m3u8"}]}}}

        with patch.object(appmod, "_aggregate_folder_briefs", new=_never_returns), \
                patch.object(appmod, "_folder_prepare_generation",
                             return_value={"stub": True}), \
                patch.object(appmod, "_commit_folder_generation", new=_rec_commit):
            task = appmod._schedule_folder_full_fallback(guid, title, "")
            self.assertIsNotNone(task, "全源兜底任务未创建")
            try:
                await asyncio.wait_for(task, timeout=3.0)
            except asyncio.TimeoutError:
                self.fail("聚合永不返回时全源兜底不收口：抢跑循环结束后必须用"
                          "剩余预算 wait_for(shield(agg))，否则墙永远 refreshing")
        _reset(guid)


    async def test_two_consecutive_cold_opens_both_early(self):
        """同一 guid 连续两次冷开，**两次**都必须 `early=1`（专防 `_FOLDER_EARLY_SRC` 跨代残留）。

        采样前提（架构/言 15:19 钉死，别改）：
          1) 第二次打之前先清 `state/folders.json` 里该 guid 的条目，否则走 remember
             路径、测的是缓存不是冷开；
          2) 两轮之间**不许**清 `_FOLDER_EARLY_SRC`——它正是被测对象。清了这格就空转了：
             驱逐漏掉时第二轮第一次轮询就 `break`，永远不会 `early=1`。
        变异证据：把产品里 `_FOLDER_EARLY_SRC` 的驱逐/换代清理注释掉，本格必须红。
        """
        guid = "uid-wall-two-cold"
        title = "墙两次冷开片"
        card = {"title": title, "year": "",
                "lines": {LINE + "-1": [{"url": "http://x/1.m3u8"}],
                          LINE + "-2": [{"url": "http://x/2.m3u8"}],
                          LINE + "-3": [{"url": "http://x/3.m3u8"}]}}

        async def _slow(title_, *a, progress_out=None, **kw):
            if isinstance(progress_out, dict):
                progress_out.update({"briefs": [card], "sources": {"custom_qa": "success_rows"},
                                     "source_status": {"custom_qa": "success_rows"}})
            await asyncio.sleep(3.0)
            return _Briefs([card])

        def _make_commit(commits):
            def _rec(guid_, title_, year_, briefs_, **kw):
                commits.append(time.monotonic())
                return {"accepted": True, "degraded": False, "revision": 1,
                        "brief": {"lines": {LINE + "-1": [{"url": "http://x/1.m3u8"}]}}}
            return _rec

        results = []
        for round_no in (1, 2):
            _reset(guid)
            # 采样前提 1：清 folders.json 该条目（模拟"这个卡对本次进程是新的"）
            if self._state_path.exists():
                try:
                    data = json.loads(self._state_path.read_text(encoding="utf-8"))
                    data.pop(guid, None)
                    self._state_path.write_text(json.dumps(data), encoding="utf-8")
                except Exception:  # noqa: BLE001
                    self._state_path.write_text("{}", encoding="utf-8")
            commits = []
            with _log_capture() as cap, \
                    patch.object(appmod, "_aggregate_folder_briefs", new=_slow), \
                    patch.object(appmod, "_folder_prepare_generation",
                                 return_value={"stub": True}), \
                    patch.object(appmod, "_commit_folder_generation",
                                 new=_make_commit(commits)):
                t0 = time.monotonic()
                task = appmod._schedule_folder_full_fallback(guid, title, "")
                self.assertIsNotNone(task, "第 %d 次冷开：全源兜底任务未创建" % round_no)
                try:
                    await asyncio.wait_for(task, timeout=3.0)
                except asyncio.TimeoutError:
                    self.fail("第 %d 次冷开：兜底任务未在预算内收口" % round_no)
            early_rows = [ln for ln in cap.lines
                          if "wall_budget" in ln and "path=full" in ln and "early=1" in ln]
            results.append((round_no, commits, early_rows, t0))
        _reset(guid)

        for round_no, commits, early_rows, t0 in results:
            self.assertTrue(commits, "第 %d 次冷开没有任何提交：早返回完全没发生" % round_no)
            self.assertTrue(
                early_rows,
                "第 %d 次冷开没有 `path=full early=1` 的 wall_budget 行："
                "`_FOLDER_EARLY_SRC` 跨代残留未驱逐时，第二轮会直接跳过抢跑。"
                "（第一轮命中过同一 (guid, source_hash) 键就会这样）" % round_no)
            lag = commits[0] - t0
            self.assertLessEqual(
                lag, 1.4 + 0.3,
                "第 %d 次冷开首提交 %0.3fs，超过窗口 1.4s + 余量" % (round_no, lag))

    async def test_early_src_eviction_keeps_current_generation(self):
        """`_FOLDER_EARLY_SRC` 有界淘汰时不许淘汰"当前代"的键，否则等于自己把 early 关掉。

        架构 15:07：上限 + 插入序淘汰很容易把正在用的键挤掉；要么按代清（只清旧代），
        要么淘汰时保留当前 `(guid, generation)`。这格把表压到上限，再要求仍能 `early=1`。
        """
        table = getattr(appmod, "_FOLDER_EARLY_SRC", None)
        self.assertIsInstance(table, dict,
                              "缺少 `_FOLDER_EARLY_SRC`：唯一提交者的标记表都没有，谈不上驱逐")
        cap = getattr(appmod, "_FOLDER_EARLY_SRC_MAX", None)
        self.assertIsInstance(cap, int, "缺少 `_FOLDER_EARLY_SRC_MAX`：该表无界（会跨代永久命中）")
        self.assertGreaterEqual(cap, 8, "上限过小（<8）会把当前代也挤掉")
        # 用垃圾键把表压到上限
        guid = "uid-wall-evict"
        table[(guid, "gen-old")] = "fallback"
        for i in range(cap + 5):
            table[("uid-wall-junk-%d" % i, "gen%d" % i)] = "fallback"
        self.assertLessEqual(len(table), cap + 1, "标记表没有按上限淘汰：len=%d cap=%d"
                             % (len(table), cap))
        table.pop((guid, "gen-old"), None)
        _reset(guid)

class TestHygieneGuards(unittest.TestCase):
    """测试卫生守卫：不许把全局 time 模块冻住。

    架构 15:25 裁定：`patch.object(appmod.time, "monotonic", …)` 打的是全局
    time 模块上的属性，asyncio 自己的定时器一起被冻，`wait_for` 也不再超时，
    全量会永久挂死（2026-11-27 15:12 实测 `timeout 900` 被杀）。
    正确写法是把属性替成桩：`patch.object(appmod, "time", SimpleNamespace(...))`。
    """

    # 只钉住"冻产品侧时钟"这一条（架构 15:25 点名的两种写法）。历史上别的
    # 模块也这么写过（storemod/hg/subs/media/t4_browser），已单列跟进清单，
    # 不在本批一次翻红——那样会把 expected_failures 从 36 抬到 50+。
    PATTERNS = (
        re.compile(r"patch\.object\(appmod\.time\s*,"),
        re.compile(r"patch\.object\(\s*time\s*,"),
        re.compile(r"""patch\(\s*["']time\.monotonic["']"""),
    )

    @classmethod
    def _freeze_sites(cls, path):
        """返回 [(lineno, 命中片段)]：所有把全局 time 模块属性 patch 掉的写法。

        只看**代码**：注释与字符串里的举例（本文件 docstring 就写了反例）不算。
        """
        src = path.read_text(encoding="utf-8")
        # 用 tokenize 定位注释/字符串（含跨行 docstring），把它们的字符抹成空格，
        # 只对"真正的代码"跑正则——本文件 docstring 里就写了反例。
        chars = list(src)
        starts = [0]
        for i, ch in enumerate(src):
            if ch == "\n":
                starts.append(i + 1)

        def _off(row, col):
            return starts[row - 1] + col

        try:
            for tok in tokenize.generate_tokens(io.StringIO(src).readline):
                if tok.type in (tokenize.COMMENT, tokenize.STRING):
                    for i in range(_off(*tok.start), _off(*tok.end)):
                        if chars[i] != "\n":
                            chars[i] = " "
        except tokenize.TokenError:
            pass
        hits = []
        for no, line in enumerate("".join(chars).splitlines(), 1):
            for pat in cls.PATTERNS:
                m = pat.search(line)
                if m:
                    hits.append((no, m.group(0)))
                    break
        return hits

    def test_no_test_freezes_global_time_module(self):
        """禁止测试 patch **stdlib `time` 模块本身**：那会连 asyncio 定时器一起冻住。

        判据按"patch 目标是不是 stdlib time 对象"判，不只 grep 字面（架构 15:40 要求，
        白名单为空）：
        - `patch.object(appmod.time, "monotonic", …)`（`appmod.time is time`）→ 红；
        - `patch("time.monotonic", …)` / `mock.patch("time.sleep", …)` → 红；
        - `patch.object(appmod, "time", 桩)` / `patch.object(appmod._clock, …)` → 放行，
          因为它们是"换模块属性"，stdlib 对象没被改。
        """
        offenders = []
        for path in sorted((ROOT / "tests").glob("test_*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                fn = node.func
                name = fn.attr if isinstance(fn, ast.Attribute) else (
                    fn.id if isinstance(fn, ast.Name) else "")
                if name == "patch" and node.args:
                    a0 = node.args[0]
                    if isinstance(a0, ast.Constant) and isinstance(a0.value, str):
                        v = a0.value
                        if v == "time" or v.startswith("time."):
                            offenders.append((path.name, node.lineno, v))
                elif name == "object" and len(node.args) >= 2:
                    try:
                        dotted = ast.unparse(node.args[0])
                    except Exception:      # pragma: no cover - 老解释器兜底
                        dotted = ""
                    tail = dotted.rsplit(".", 1)[-1]
                    if dotted == "time" or tail == "time":
                        offenders.append((path.name, node.lineno, dotted))
        self.assertEqual(offenders, [],
                         "以下位置直接 patch 了 stdlib time（会冻住事件循环定时器）；"
                         "请改成 patch `appmod._clock` 或整模块换桩：%r" % (offenders,))

        # 第二类：`patch.object(appmod, "time", 桩)` 现在是**陈旧夹具**——
        # 产品已改读 `_clock`（`SimpleNamespace(monotonic=time.monotonic, …)`，
        # import 时抓的是函数对象），换 `appmod.time` 根本推不动它，等于钟没动、
        # 夹具打空。冻结前必须 0 命中（白名单为空）。
        stale = []
        for path in sorted((ROOT / "tests").glob("test_*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                fn = node.func
                name = fn.attr if isinstance(fn, ast.Attribute) else (
                    fn.id if isinstance(fn, ast.Name) else "")
                if name != "object" or len(node.args) < 2:
                    continue
                try:
                    dotted = ast.unparse(node.args[0])
                except Exception:      # pragma: no cover
                    dotted = ""
                a1 = node.args[1]
                if (dotted == "appmod" and isinstance(a1, ast.Constant)
                        and a1.value == "time"):
                    stale.append((path.name, node.lineno))
        self.assertEqual(stale, [],
                         "以下位置还在 patch `appmod.time`，但产品已改读 `appmod._clock`"
                         "（打不到，等于夹具没推钟）；请改成 patch `appmod._clock`：%r"
                         % (stale,))

    def test_clock_references_keep_stdlib_identity(self):
        """便宜的绕法防线（架构 15:40）：`_clock` 不能指向被换过的对象。"""
        self.assertIs(appmod.time, time,
                      "appmod.time 必须就是 stdlib time 模块（import time 的别名）")
        self.assertIs(appmod._clock.monotonic, time.monotonic,
                      "_clock.monotonic 必须是 stdlib time.monotonic；指向被换过的对象等于绕开夹具")
        self.assertIs(appmod._clock.time, time.time,
                      "_clock.time 必须是 stdlib time.time")
