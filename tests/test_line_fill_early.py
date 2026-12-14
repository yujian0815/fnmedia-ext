"""#146 补线：找到快源后继续补全源，且补线门槛/去重不打锁。

回归要点：
1. 同一影片在途只跑一个补线任务（起播/预设/刷新几乎同时触发时不再重复扇出）；
2. 被并发上限拒绝（skipped）不写 TTL——旧实现会把这部片锁死 10 分钟，表现
   就是「找到一个源后就不找了」；
3. 快源聚合没带来新线时追加一轮全源聚合（用户源以 TVBox/guard 为主时靠它
   才能把线路菜单补到多个源），全源轮同样只接受同名同年。
"""
from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import app as appmod  # noqa: E402


def _lines(names):
    return {f"{n}::x{i}": [
        {"title": "第01集", "url": f"https://x.test/{n}{i}.m3u8",
         "direct": True}] for i, n in enumerate(names)}


def _brief(title="测试片", year="2026", names=("alpha",)):
    return {"guid": "og1", "title": title, "year": year,
            "type_name": "电视剧", "lines": _lines(names)}


class _Base(unittest.TestCase):
    def setUp(self):
        appmod._LINE_FILL_TS.clear()
        appmod._LINE_FILL_RUNNING.clear()
        appmod._LINE_FILL_INFLIGHT = 0
        self._orig_max = appmod._LINE_FILL_MAX_INFLIGHT

    def tearDown(self):
        appmod._LINE_FILL_MAX_INFLIGHT = self._orig_max
        appmod._LINE_FILL_TS.clear()
        appmod._LINE_FILL_RUNNING.clear()
        appmod._LINE_FILL_INFLIGHT = 0


class FillDedupeTests(_Base):
    def test_inflight_dedupe_runs_one_task(self):
        calls = []
        gate = asyncio.Event()

        async def _work(og, cur):
            calls.append(og)
            await gate.wait()

        async def _main():
            with patch.object(appmod.store, "get_title_by_guid",
                              return_value=_brief()), \
                    patch.object(appmod, "_bg_task",
                                 side_effect=lambda coro: asyncio.ensure_future(coro)), \
                    patch.object(appmod, "_fill_lines_work", side_effect=_work):
                appmod.start_fill_lines("og1")
                appmod.start_fill_lines("og1")   # 起播 + 预设同时触发
                await asyncio.sleep(0)
                self.assertEqual(len(calls), 1)
                gate.set()
                await asyncio.sleep(0)
                await asyncio.sleep(0)
        asyncio.run(_main())
        self.assertEqual(calls, ["og1"])
        self.assertIn("og1", appmod._LINE_FILL_TS)   # 跑完才记 TTL

    def test_skipped_by_inflight_limit_does_not_lock_ttl(self):
        appmod._LINE_FILL_MAX_INFLIGHT = 0

        async def _main():
            with patch.object(appmod.store, "get_title_by_guid",
                              return_value=_brief()), \
                    patch.object(appmod, "_bg_task",
                                 side_effect=lambda coro: asyncio.ensure_future(coro)), \
                    patch.object(appmod, "_fill_lines_work",
                                 side_effect=AssertionError("不该执行")) as work:
                appmod.start_fill_lines("og1")
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                work.assert_not_called()
        asyncio.run(_main())
        self.assertNotIn("og1", appmod._LINE_FILL_TS)  # 允许下次触发再补
        self.assertFalse(appmod._LINE_FILL_RUNNING)

    def test_full_lines_skip_marks_ttl(self):
        async def _main():
            with patch.object(appmod.store, "get_title_by_guid",
                              return_value=_brief(names=("a", "b", "c", "d", "e", "f"))), \
                    patch.object(appmod, "_bg_task") as bg:
                appmod.start_fill_lines("og1")
                bg.assert_not_called()
        asyncio.run(_main())
        self.assertIn("og1", appmod._LINE_FILL_TS)


class FillFullRoundTests(_Base):
    """快源没补到线时，必须再跑一轮全源聚合（#146 的核心）。"""

    def setUp(self):
        super().setUp()
        appmod._LINE_FILL_TS.clear()

    def test_fast_round_adds_lines_skips_full_round(self):
        calls = []
        cur = _brief(names=("alpha",))

        async def _agg(keyword, maxn=None, fast_only=False, soft_timeout=None, **kw):
            calls.append(bool(fast_only))
            return [_brief(names=("alpha", "beta"))]

        async def _main():
            with patch.object(appmod, "_aggregate_briefs", side_effect=_agg), \
                    patch.object(appmod.store, "remember_merged") as rem, \
                    patch.object(appmod, "schedule_prewarm_title"):
                await appmod._fill_lines_work("og1", cur)
                merged = rem.call_args[0][0][0]
                self.assertEqual(len(merged["lines"]), 2)
        asyncio.run(_main())
        self.assertEqual(calls, [True])   # 快源已补齐，不再全源

    def test_empty_fast_round_falls_back_to_full_round(self):
        calls = []
        cur = _brief(names=("alpha",))
        guards = _brief(names=("alpha", "guard_a", "guard_b"))

        async def _agg(keyword, maxn=None, fast_only=False, soft_timeout=None, **kw):
            calls.append(bool(fast_only))
            if fast_only:
                return []            # 快源（CMS）没有这部片
            return [guards]          # 全源（TVBox/guard）有

        async def _main():
            with patch.object(appmod, "_aggregate_briefs", side_effect=_agg), \
                    patch.object(appmod.store, "remember_merged") as rem, \
                    patch.object(appmod, "schedule_prewarm_title"):
                await appmod._fill_lines_work("og1", cur)
                merged = rem.call_args[0][0][0]
                self.assertEqual(len(merged["lines"]), 3)
        asyncio.run(_main())
        self.assertEqual(calls, [True, False])   # 快源空 → 全源兜底

    def test_full_round_rejects_other_year(self):
        cur = _brief(names=("alpha",))
        other = _brief(title="测试片", year="1999", names=("alpha", "zzz"))

        async def _agg(keyword, maxn=None, fast_only=False, soft_timeout=None, **kw):
            return [] if fast_only else [other]

        async def _main():
            with patch.object(appmod, "_aggregate_briefs", side_effect=_agg), \
                    patch.object(appmod.store, "remember_merged") as rem, \
                    patch.object(appmod, "schedule_prewarm_title"):
                await appmod._fill_lines_work("og1", cur)
                rem.assert_not_called()   # 不同年份绝不并线
        asyncio.run(_main())


if __name__ == "__main__":
    unittest.main()
