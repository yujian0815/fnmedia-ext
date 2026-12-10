"""订阅线路指纹、跨订阅去重与逐条状态管理回归。

管理页需要回答三个此前看不到的问题：这条线路有没有进线路墙、还能不能
用、属于哪个订阅。去重则要求「后添加的订阅让位给先添加的」，且同一个
jar 下的不同站点不能被误判成重复。
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import subscriptions


class _StateCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._state = Path(self._tmp.name) / "subscriptions.json"
        self._patch = patch.object(subscriptions, "_STATE", self._state)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()
        self._tmp.cleanup()


class LineFingerprintTests(_StateCase):
    def test_same_name_and_api_fingerprint_equal_ignoring_case_and_space(self):
        a = {"name": " 冷曦影视 ", "api": "https://a.example/api.php/provide/vod/"}
        b = {"name": "冷曦影视", "api": "https://A.example/api.php/provide/vod"}
        self.assertEqual(subscriptions.line_fp(a), subscriptions.line_fp(b))

    def test_shared_jar_sites_differ_by_name_only(self):
        # 同一份 HeChengChaXiu.jar 下几十个站点 api 完全相同，不能因此判重。
        a = {"name": "COKEMV", "api": "csp_XBPQ", "key": "csp_XBPQ"}
        b = {"name": "看了么", "api": "csp_XBPQ", "key": "csp_XBPQ"}
        self.assertNotEqual(subscriptions.line_fp(a), subscriptions.line_fp(b))
        same = {"name": "COKEMV", "api": "csp_XBPQ"}
        self.assertEqual(subscriptions.line_fp(a), subscriptions.line_fp(same))

    def test_prepare_lines_writes_fp_and_defaults(self):
        rec = subscriptions.register("http://sub/a", lines=[
            {"name": "A站", "api": "http://a/api"}], kind="cms:1")
        line = rec["lines"][0]
        self.assertTrue(line["fp"])
        self.assertEqual(line["status"], "disabled")
        self.assertTrue(rec["created"])

    def test_created_is_fixed_across_updates(self):
        # 不冻结全局 time 模块（团队守卫禁止测试改写 time.time），改为直接
        # 把记录里的 created 改成很久以前，再更新一次看它是否被覆盖。
        first = subscriptions.register("http://sub/a", lines=[])
        rec = subscriptions.get("http://sub/a")
        rec["created"] = 1234567890
        subscriptions._save({"http://sub/a": rec})
        second = subscriptions.register("http://sub/a", name="改名", lines=[])
        self.assertEqual(second["created"], 1234567890)
        self.assertEqual(first["url"], second["url"])


class ForeignIndexTests(_StateCase):
    def test_other_subscription_lines_are_foreign_but_own_are_not(self):
        subscriptions.register("http://sub/a", name="早订阅",
                               lines=[{"name": "冷曦", "api": "http://a/api"}])
        subscriptions.register("http://sub/b", name="晚订阅", lines=[])
        index = subscriptions.foreign_index("http://sub/b")
        self.assertEqual(len(index), 1)
        owner = next(iter(index.values()))
        self.assertEqual(owner["name"], "早订阅")
        self.assertEqual(subscriptions.foreign_index("http://sub/a"), {})

    def test_duplicate_rows_and_deleted_sources_are_skipped(self):
        subscriptions.register("http://sub/a", lines=[
            {"name": "已剔除", "api": "http://a/api", "status": "duplicate"},
            {"name": "残留", "api": "http://b/api", "source_id": "custom_gone"},
        ])
        subscriptions.register("http://sub/b", lines=[])
        # 不传 known_ids：残留快照行仍算占用（保守，避免误删他人线路）。
        index = subscriptions.foreign_index("http://sub/b")
        self.assertEqual(list(index), ["残留|http://b/api"])
        # 导入时传当前存在的源 id：源已删掉的残留行不再阻塞重新导入。
        self.assertEqual(subscriptions.foreign_index("http://sub/b", known_ids=set()), {})

    def test_dup_owner_and_dup_line(self):
        subscriptions.register("http://sub/a", name="早",
                               lines=[{"name": "冷曦", "api": "http://a/api"}])
        subscriptions.register("http://sub/b", lines=[])
        index = subscriptions.foreign_index("http://sub/b")
        line = {"name": "冷曦", "api": "http://a/api"}
        self.assertEqual(subscriptions.dup_owner(line, index)["name"], "早")
        dup = subscriptions.dup_line({}, "冷曦", "http://a/api", fmt="cms")
        self.assertEqual(dup["status"], "duplicate")
        self.assertEqual(subscriptions.dup_owner(dup, index)["name"], "早")


class TidyDuplicateTests(_StateCase):
    def test_later_subscription_line_is_marked_earlier_kept(self):
        subscriptions.register("http://sub/a", name="早", lines=[
            {"name": "冷曦", "api": "http://a/api"},
            {"name": "独有", "api": "http://only-a/api"}])
        subscriptions.register("http://sub/b", name="晚", lines=[
            {"name": "冷曦", "api": "http://a/api"},
            {"name": "独有B", "api": "http://only-b/api"}])
        res = subscriptions.tidy_duplicates()
        self.assertEqual(res["marked"], 1)
        early = {x["name"]: x for x in subscriptions.get("http://sub/a")["lines"]}
        late = {x["name"]: x for x in subscriptions.get("http://sub/b")["lines"]}
        self.assertEqual(early["冷曦"]["status"], "disabled")
        self.assertEqual(late["冷曦"]["status"], "duplicate")
        self.assertEqual(late["冷曦"]["dup_of"]["name"], "早")
        self.assertEqual(late["独有B"]["status"], "disabled")

    def test_second_run_marks_nothing_new(self):
        subscriptions.register("http://sub/a", lines=[{"name": "X", "api": "http://x"}])
        subscriptions.register("http://sub/b", lines=[{"name": "X", "api": "http://x"}])
        subscriptions.tidy_duplicates()
        self.assertEqual(subscriptions.tidy_duplicates()["marked"], 0)

    def test_missing_source_is_ignored_so_reimport_is_not_blocked(self):
        subscriptions.register("http://sub/a", lines=[
            {"name": "X", "api": "http://x", "source_id": "custom_gone"}])
        subscriptions.register("http://sub/b", lines=[{"name": "X", "api": "http://x"}])
        self.assertEqual(subscriptions.tidy_duplicates({"custom_other"})["marked"], 0)


class LineStateTests(_StateCase):
    def test_set_line_state_updates_only_matching_fp(self):
        rec = subscriptions.register("http://sub/a", lines=[
            {"name": "A", "api": "http://a"}, {"name": "B", "api": "http://b"}])
        fp = rec["lines"][0]["fp"]
        subscriptions.set_line_state("http://sub/a", fp, alive="ok",
                                     alive_note="12 条结果", alive_ms=900)
        got = subscriptions.find_line("http://sub/a", fp)
        self.assertEqual(got["alive"], "ok")
        other = subscriptions.find_line("http://sub/a", rec["lines"][1]["fp"])
        self.assertNotIn("alive", other)

    def test_replace_lines_keeps_other_record_fields(self):
        subscriptions.register("http://sub/a", name="名字", refresh_days=3,
                               lines=[{"name": "A", "api": "http://a"}])
        rec = subscriptions.replace_lines("http://sub/a",
                                          [{"name": "B", "api": "http://b"}])
        self.assertEqual(rec["name"], "名字")
        self.assertEqual(rec["refresh_days"], 3)
        self.assertEqual(len(rec["lines"]), 1)
        self.assertTrue(rec["lines"][0]["fp"])


if __name__ == "__main__":
    unittest.main()
