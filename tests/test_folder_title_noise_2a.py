"""批 2a：线路墙目录卡名噪声归一与同代 provisional 只增不减。

覆盖两条已定口径：
1. 目录卡名带「【在线】」「·全51集」类平台噪声时，用变体比较取最小 rank（只变好、
   不变坏），并计数命中；`_norm_title` 不动。
2. `store.merge_source_results` 在 provisional 阶段不得用 success_empty 删掉上一轮
   该源已有的线路，降级记 `degraded_empty`；complete 才是权威结论。
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "proxy"))

import app  # noqa: E402
import store as storemod  # noqa: E402


def episode(source: str, number: int = 1) -> dict:
    return {"title": f"第{number:02d}集",
            "url": f"https://{source}.test/v{number}.m3u8",
            "direct": True}


def brief(guid: str = "og") -> dict:
    return {"guid": guid, "title": f"测试片-{guid}", "year": "2026",
            "type_name": "电视剧", "lines": {}}


def rows(source: str) -> dict:
    return {f"{source}::m3u8": [episode(source)]}


class FolderTitleNoiseTests(unittest.TestCase):
    def test_suffix_noise_ranks_as_same_title(self):
        cases = [
            ("一道划痕，满城风雨 ·全51集", "一道划痕，满城风雨"),
            ("错失的遗憾 ·全80集", "错失的遗憾"),
            ("错失的遗憾 ·已完结", "错失的遗憾"),
            ("错失的遗憾 ·更新至12集", "错失的遗憾"),
        ]
        for title, name in cases:
            with self.subTest(title=title):
                self.assertEqual(
                    app._folder_title_rank(title, "", {"title": name}), 0)

    def test_prefix_tag_and_both_noises(self):
        self.assertEqual(
            app._folder_title_rank("【在线】错失的遗憾 ·已完结", "",
                                   {"title": "错失的遗憾"}), 0)
        self.assertEqual(
            app._folder_title_variants("【在线】错失的遗憾 ·已完结"),
            ["【在线】错失的遗憾 ·已完结", "错失的遗憾 ·已完结",
             "【在线】错失的遗憾", "错失的遗憾"])

    def test_clean_title_behaviour_unchanged(self):
        self.assertEqual(
            app._folder_title_rank("一道划痕，满城风雨", "",
                                   {"title": "一道划痕，满城风雨"}), 0)
        # 语言后缀归一后与正片同名，rank 从旧口径的 1 收紧为 0（更精确）。
        self.assertEqual(
            app._folder_title_rank("美人余", "", {"title": "美人余粤语"}), 0)
        self.assertEqual(
            app._folder_title_rank("一道划痕，满城风雨", "",
                                   {"title": "另一部片"}), 99)

    def test_over_strip_guards(self):
        # 非白名单标签不剥；无分隔符的后缀不剥；剥完不足两个汉字不剥。
        self.assertEqual(app._folder_title_variants("【斗罗大陆】"), ["【斗罗大陆】"])
        self.assertEqual(app._folder_title_variants("满城风雨全51集"),
                         ["满城风雨全51集"])
        self.assertEqual(app._folder_title_variants("已完结"), ["已完结"])
        self.assertEqual(app._folder_title_rank("已完结", "", {"title": "完结"}), 99)

    def test_noise_match_counter_increments_only_on_stripped_variant(self):
        before = app._folder_noise_hits()
        app._folder_title_rank("一道划痕，满城风雨 ·全51集", "",
                               {"title": "一道划痕，满城风雨"})
        after = app._folder_noise_hits()
        self.assertEqual(after, before + 1)
        # 干净片名命中不计数。
        app._folder_title_rank("一道划痕，满城风雨", "",
                               {"title": "一道划痕，满城风雨"})
        self.assertEqual(app._folder_noise_hits(), after)


class FolderQueryFallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_stripped_query_used_first_and_falls_back_to_raw(self):
        calls: list[str] = []

        async def fake_aggregate(keyword, maxn=None, **kwargs):
            calls.append(keyword)
            return [] if len(calls) == 1 else [{"guid": "og"}]

        with patch.object(app, "_aggregate_briefs", fake_aggregate):
            result = await app._aggregate_folder_briefs(
                "一道划痕，满城风雨 ·全51集", 20)
        self.assertEqual(calls, ["一道划痕，满城风雨", "一道划痕，满城风雨 ·全51集"])
        self.assertEqual(result, [{"guid": "og"}])

    async def test_stripped_query_hit_skips_raw_retry(self):
        calls: list[str] = []

        async def fake_aggregate(keyword, maxn=None, **kwargs):
            calls.append(keyword)
            return [{"guid": "og"}]

        with patch.object(app, "_aggregate_briefs", fake_aggregate):
            result = await app._aggregate_folder_briefs("错失的遗憾 ·全80集", 20)
        self.assertEqual(calls, ["错失的遗憾"])
        self.assertEqual(len(result), 1)

    async def test_clean_title_uses_raw_query_once(self):
        calls: list[str] = []

        async def fake_aggregate(keyword, maxn=None, **kwargs):
            calls.append(keyword)
            return [{"guid": "og"}]

        with patch.object(app, "_aggregate_briefs", fake_aggregate):
            await app._aggregate_folder_briefs("一道划痕，满城风雨", 20)
        self.assertEqual(calls, ["一道划痕，满城风雨"])


class ProvisionalMonotonicTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        state = Path(self.temp.name) / "titles.json"
        self.state_patch = patch.object(storemod, "_STATE", state)
        self.state_patch.start()
        self.addCleanup(self.state_patch.stop)
        self.store = storemod.Store()
        self.store._closing = True
        self.writer_patch = patch.object(self.store, "_ensure_writer", lambda: None)
        self.writer_patch.start()
        self.addCleanup(self.writer_patch.stop)
        self.addCleanup(self.store.close)

    def merge(self, revision: int, results: dict, *, phase: str = "provisional"):
        return self.store.merge_source_results(
            "og", "hash-a", phase, revision, brief("og"), results,
            reason="test-2a")

    def test_provisional_empty_keeps_previous_lines(self):
        first = self.merge(1, {"alpha": {"status": "success_rows",
                                         "lines": rows("alpha")}})
        self.assertTrue(first["accepted"])
        empty = self.merge(2, {"alpha": {"status": "success_empty"}})
        self.assertTrue(empty["accepted"])
        self.assertEqual(set(empty["brief"]["lines"]), {"alpha::m3u8"})
        status = empty["sources"]["alpha"]
        self.assertEqual(status["status"], "degraded_empty")
        self.assertTrue(status["degraded"])
        self.assertEqual(status["line_count"], 1)

    def test_provisional_timeout_keeps_previous_lines(self):
        self.merge(1, {"alpha": {"status": "success_rows", "lines": rows("alpha")}})
        timed = self.merge(2, {"alpha": {"status": "timeout"}})
        self.assertEqual(set(timed["brief"]["lines"]), {"alpha::m3u8"})

    def test_complete_empty_is_authoritative(self):
        self.merge(1, {"alpha": {"status": "success_rows", "lines": rows("alpha")}})
        final = self.merge(2, {"alpha": {"status": "success_empty"}},
                           phase="complete")
        self.assertTrue(final["accepted"])
        self.assertEqual(final["brief"]["lines"], {})
        self.assertEqual(final["sources"]["alpha"]["status"], "success_empty")

    def test_disabled_in_provisional_keeps_lines_and_complete_clears(self):
        """`provisional` 阶段 disabled **不得**删线；`complete`+settled 必须删线。

        **废止说明（P0 之后）**：本用例原为 `test_disabled_still_clears_in_provisional`，
        断言 `provisional + disabled` 也删线 —— 那正是 beta.3 P0「空壳提交把用户线路洗掉」
        的行为本身（`proxy/app.py:2725-2742` 墓碑注入无阶段门槛 + store 的 `disabled`
        分支无 phase 判断），依据 `P0-EXEC known_boundary` 与架构 17:53 裁定废止该旧契约。

        before: `cleared = merge(2, {"alpha": {"status": "disabled"}})` →
                `assertEqual(cleared["brief"]["lines"], {})`
        after : `provisional` → 行保留；`complete`+settled → 行清空（成对结构，缺一半即假绿）
        """
        self.merge(1, {"alpha": {"status": "success_rows", "lines": rows("alpha")}})
        held = self.merge(2, {"alpha": {"status": "disabled"}})
        self.assertEqual(set(held["brief"]["lines"]), {"alpha::m3u8"},
                         "provisional 阶段 disabled 必须保留上一代线路（P0 契约）")
        cleared = self.merge(3, {"alpha": {"status": "disabled"}}, phase="complete")
        self.assertEqual(cleared["brief"]["lines"], {},
                         "complete + settled 的 disabled 必须清线，否则死线永远删不掉")


if __name__ == "__main__":
    unittest.main()