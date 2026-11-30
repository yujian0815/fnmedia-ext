# -*- coding: utf-8 -*-
"""2a.2 回归：代际 revision 必须在提交前一刻决定，且 D5 无变化不取号。

事故：``_schedule_folder_full_fallback`` 在 await 聚合**之前**取号；等 2–30s
的全源聚合返回时，search-persist 已把计数推高 → ``stale_revision`` 拒绝 →
``accepted`` 恒 False → ``FULL_DONE`` 永不置位 → 线路墙永久 ``refreshing``。
"""

import asyncio
import re
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import app as appmod

APP_PY = Path(appmod.__file__).resolve()
CANON = "custom_2a2rev"
LINE = f"{CANON}::测试剧"


class _Cards(dict):
    """既当 mapping（`.get("final")`）又当卡列表（`list(briefs)`）。"""

    def __init__(self, cards, **meta):
        super().__init__(meta)
        self._cards = list(cards)

    def __iter__(self):
        return iter(self._cards)

    def __len__(self):
        return len(self._cards)


def _source() -> str:
    return (APP_PY.parent.parent / "proxy" / "app.py").read_text(encoding="utf-8")


class RevisionAllocationTests(unittest.TestCase):
    def test_revision_is_decided_after_aggregate_await(self):
        src = _source()
        start = src.index("def _schedule_folder_full_fallback")
        end = src.index("def _start_folder_bind", start)
        body = src[start:end]
        head = body.split("async def _job")[0]
        self.assertNotIn("_next_folder_revision()", head,
                         "await 之前不得取号：聚合期间 search-persist 会把号推高")
        # 锚点跟随重构（beta.3：`_aggregate_folder_briefs` 先 `create_task` 成
        # `agg`，真正等它在 `_finish()` 里的 `await asyncio.wait_for(shield(agg))`
        # / `await asyncio.shield(agg)`）。判据语义不变：**取号必须发生在聚合
        # 完成之后**，所以这里按"第一次 `await …shield(agg)` 的位置"取锚。
        # 架构 16:27 要求收窄：必须含 `shield(agg)` 字样，`[^\n]*\bagg\b` 太松
        # （一个无关的 agg 变量就能蒙过基线）。
        m_await = re.search(r"await\s+[^\n]*shield\(agg\)", body)
        self.assertIsNotNone(
            m_await, "找不到 `await …shield(agg)`：无法判定取号是否在聚合之后（拒绝空过）")
        alloc_at = body.index("_folder_next_revision(guid, phase, prepared)")
        self.assertLess(m_await.start(), alloc_at, "取号必须发生在聚合完成之后")

    def test_stale_revision_is_retried_once_with_fresh_number(self):
        guid = "folder-rev-retry-2a2"
        appmod._FOLDER_FULL_DONE.discard(guid)
        appmod._FOLDER_DONE_DEGRADED.discard(guid)
        appmod._FOLDER_FULL_FB.discard(guid)
        calls: list[int] = []

        async def _aggregate(_title, _maxn, **_kw):
            out = _kw.get("progress_out")
            if isinstance(out, dict):
                out["sources"] = {CANON: {"id": CANON}}
                out["source_status"] = {CANON: "success_rows"}
            appmod._FOLDER_REVISION += 7  # 模拟 search-persist 期间的合并
            cards = [{"title": "测试片", "year": "2026", "lines": {LINE: [{"name": "第1集", "url": "u"}]}}]
            return _Cards(cards, final=True, complete=True, failed_sources={})

        def _commit(_guid, _title, _year, _briefs, *, revision, **_kw):
            calls.append(revision)
            if len(calls) == 1:
                return {"accepted": False, "reason": "stale_revision",
                        "revision": revision}
            # beta.8：FULL_DONE 的判据改成"真落库行数 > 0"（`_can_lock`）。
            # 旧夹具用空 brief 代替提交，在新契约下等价于"0 行落库、不得锁卡"，
            # 与本用例要测的"换号重提"无关；这里给一行真实线路，保持单点测试。
            return {"accepted": True, "reason": "ok", "degraded": False,
                    "revision": revision,
                    "brief": {"lines": {LINE: [{"name": "第1集", "url": "u"}]}}}

        async def _run():
            with patch.object(appmod, "_aggregate_folder_briefs", _aggregate), \
                    patch.object(appmod, "_commit_folder_generation", _commit):
                task = appmod._schedule_folder_full_fallback(
                    guid, "测试片", "2026", force=True)
                self.assertIsNotNone(task)
                await task

        asyncio.run(_run())
        try:
            self.assertEqual(len(calls), 2, f"stale 后必须重提一次，实际 {calls}")
            self.assertLess(calls[0], calls[1], f"重提必须换新号，实际 {calls}")
            self.assertIn(guid, appmod._FOLDER_FULL_DONE,
                          "重提成功后必须置 FULL_DONE（墙停止 refreshing）")
        finally:
            appmod._FOLDER_FULL_DONE.discard(guid)
            appmod._FOLDER_DONE_DEGRADED.discard(guid)
            appmod._FOLDER_FULL_FB.discard(guid)


if __name__ == "__main__":
    unittest.main()
