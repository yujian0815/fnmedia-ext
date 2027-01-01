"""搜索结果确定性（GitHub #142）：
同一关键词连续搜索时，首屏 2s 只等到部分源，晚到的源会让条目数时多时少。
这里覆盖：相关度分档、只增不减的并集、确定性排序、以及 15 分钟窗口外重置。
"""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import app as appmod


def _brief(guid: str, title: str, lines: int = 1, year: str = "") -> dict:
    return {"guid": guid, "title": title, "year": year,
            "lines": {f"src{i}::line": [{"url": "x"} for _ in range(lines)]
                      for i in range(1)}}


class SearchRelTests(unittest.TestCase):
    def test_exact_same_year_is_top(self):
        self.assertEqual(appmod._search_rel("火旺", "2026", "火旺 2026"), 3)

    def test_exact_title(self):
        self.assertEqual(appmod._search_rel("火旺", "", "火旺"), 2)

    def test_contains(self):
        self.assertEqual(appmod._search_rel("火旺 第一季", "", "火旺"), 1)

    def test_unrelated(self):
        self.assertEqual(appmod._search_rel("卫斯理", "", "火旺"), 0)

    def test_empty_keyword_keeps_everything(self):
        self.assertEqual(appmod._search_rel("任意", "", "  "), 1)


class SearchUnionTests(SearchRelTests):
    def test_union_keeps_both_and_dedupes(self):
        a = _brief("g1", "火旺")
        b = _brief("g2", "火旺 第一季")
        merged = appmod._search_union([a], [a, b])
        self.assertEqual([x["guid"] for x in merged], ["g1", "g2"])

    def test_richer_lines_win(self):
        merged = appmod._search_union([_brief("g1", "火旺", lines=1)],
                                      [_brief("g1", "火旺", lines=3)])
        self.assertEqual(len(merged), 1)
        self.assertEqual(len(merged[0]["lines"]), 1)

    def test_older_is_kept_when_newer_is_thinner(self):
        merged = appmod._search_union([_brief("g1", "火旺", lines=3)],
                                      [_brief("g1", "火旺", lines=1)])
        self.assertEqual(len(merged), 1)

    def test_guidless_briefs_are_ignored(self):
        merged = appmod._search_union([], [{"title": "无 guid"}])
        self.assertEqual(merged, [])


class SearchOrderTests(SearchRelTests):
    def test_relevance_then_lines(self):
        rows = appmod._search_order([
            _brief("g3", "卫斯理"),                 # 无关
            _brief("g1", "火旺 第一季", lines=1),    # 包含
            _brief("g2", "火旺", lines=5),          # 同名
        ], "火旺")
        self.assertEqual([r["guid"] for r in rows], ["g2", "g1"])

    def test_unrelated_dropped_only_when_something_matches(self):
        rows = appmod._search_order([_brief("g1", "火旺"), _brief("g2", "卫斯理")],
                                    "火旺")
        self.assertEqual([r["guid"] for r in rows], ["g1"])
        rows = appmod._search_order([_brief("g2", "卫斯理")], "火旺")
        self.assertEqual([r["guid"] for r in rows], ["g2"])

    def test_order_is_deterministic_for_equal_rank(self):
        rows1 = appmod._search_order([_brief("g2", "火旺 第二季"),
                                      _brief("g1", "火旺 第一季")], "火旺")
        rows2 = appmod._search_order([_brief("g1", "火旺 第一季"),
                                      _brief("g2", "火旺 第二季")], "火旺")
        self.assertEqual([r["guid"] for r in rows1], [r["guid"] for r in rows2])

    def test_prompt_keeps_semantic_results_without_title_match(self):
        semantic = _brief("g1", "王牌对王牌")
        semantic["locator"] = {"semantic": True}
        unrelated = _brief("g2", "完全无关的片")
        rows = appmod._search_order(
            [semantic, unrelated], "找一部高智商悬疑反转电影")
        self.assertEqual([r["guid"] for r in rows], ["g1"])

    def test_ai_semantic_card_gets_dongpian_prefix(self):
        brief = _brief("g1", "测试片")
        brief["_ai_search"] = True
        card = appmod._search_result_card(dict(brief))
        self.assertTrue(card["title"].startswith("【在线】【懂片帝】"))

    def test_title_search_drops_semantic_results_when_title_matches(self):
        semantic = _brief("g1", "王牌对王牌")
        semantic["locator"] = {"semantic": True}
        exact = _brief("g2", "火旺")
        rows = appmod._search_order([semantic, exact], "火旺")
        self.assertEqual([r["guid"] for r in rows], ["g2"])


class SearchStableTests(SearchRelTests):
    def setUp(self):
        appmod._SEARCH_STABLE.clear()

    def tearDown(self):
        appmod._SEARCH_STABLE.clear()

    def test_second_generation_keeps_first_items(self):
        key = ("火旺", 7)
        first = appmod._search_stable_briefs(key, "火旺", [_brief("g1", "火旺")])
        self.assertEqual([r["guid"] for r in first], ["g1"])
        second = appmod._search_stable_briefs(
            key, "火旺", [_brief("g2", "火旺 第一季")])
        self.assertEqual([r["guid"] for r in second], ["g1", "g2"])
        third = appmod._search_stable_briefs(key, "火旺", [])
        self.assertEqual([r["guid"] for r in third], ["g1", "g2"])

    def test_expired_window_starts_fresh(self):
        key = ("火旺", 7)
        appmod._search_stable_briefs(key, "火旺", [_brief("g1", "火旺")])
        ts, rows = appmod._SEARCH_STABLE[key]
        appmod._SEARCH_STABLE[key] = (ts - appmod._SEARCH_STABLE_TTL - 1, rows)
        fresh = appmod._search_stable_briefs(key, "火旺", [_brief("g2", "火旺 第一季")])
        self.assertEqual([r["guid"] for r in fresh], ["g2"])

    def test_cache_is_bounded(self):
        for i in range(appmod._SEARCH_STABLE_MAX + 10):
            appmod._search_stable_briefs((f"q{i}", 1), f"q{i}", [])
        self.assertLessEqual(len(appmod._SEARCH_STABLE), appmod._SEARCH_STABLE_MAX)

class SemanticPromptTests(unittest.TestCase):
    def test_prompt_queries_are_detected(self):
        self.assertTrue(appmod._looks_like_prompt("找一部高智商悬疑反转电影"))
        self.assertTrue(appmod._looks_like_prompt("有没有好看的悬疑反转电影"))
        self.assertTrue(appmod._looks_like_prompt("主角穿越或重生逆袭的爽感短剧"))
        self.assertFalse(appmod._looks_like_prompt("新聊斋"))
        self.assertFalse(appmod._looks_like_prompt("爱情公寓"))
        self.assertFalse(appmod._looks_like_prompt("洛基 第1季"))
        self.assertFalse(appmod._looks_like_prompt("洛基 第一季"))
        self.assertFalse(appmod._looks_like_prompt("恐怖游轮"))
        self.assertFalse(appmod._looks_like_prompt("犯罪现场"))
        self.assertTrue(appmod._looks_like_prompt("恐怖片"))
        self.assertTrue(appmod._looks_like_prompt("电影"))
        self.assertTrue(appmod._looks_like_prompt("古装奇幻"))
        self.assertTrue(appmod._looks_like_prompt("搞笑"))
        self.assertTrue(appmod._looks_like_prompt("逆袭"))
        self.assertTrue(appmod._looks_like_prompt("高智商"))
        self.assertTrue(appmod._looks_like_prompt("动作片"))
        self.assertTrue(appmod._looks_like_prompt("国漫"))
        self.assertTrue(appmod._looks_like_prompt("90年代港片"))
        self.assertFalse(appmod._looks_like_prompt("爱情公寓"))

class PinyinInputTests(unittest.TestCase):
    def test_mixed_pinyin_tail_does_not_trigger_online_search(self):
        self.assertFalse(appmod._should_online("现在ji"))
        self.assertFalse(appmod._should_online("现在jiu'ch"))
        self.assertFalse(appmod._should_online("现在jiu'chu'f"))
        self.assertTrue(appmod._should_online("现在就出发"))
        self.assertTrue(appmod._should_online("现在就出发第四季"))
        self.assertTrue(appmod._should_online("X战警"))
        self.assertTrue(appmod._should_online("洛基 第1季"))


class SemanticOnlinePathTests(unittest.IsolatedAsyncioTestCase):
    async def test_prompt_semantic_search_returns_directory_cards(self):
        from unittest import mock
        brief = {"guid": "g1", "title": "伪装大师2:完美骗局",
                 "lines": {"s1::懂片帝": [{"url": "x"}]},
                 "locator": {"semantic": True}}
        with mock.patch.object(appmod.config, "enabled_sources",
                               return_value=[{"id": "s1", "enabled": True}]):
            with mock.patch.object(appmod.providers, "is_semantic_source",
                                   return_value=True):
                with mock.patch.object(appmod.providers, "search_source",
                                       new=mock.AsyncMock(return_value=[object()])):
                    with mock.patch.object(appmod, "_briefs_from_titles",
                                           return_value=[brief]):
                        with mock.patch.object(appmod, "_search_order",
                                               return_value=[brief]):
                            res = await appmod._online_semantic_search(
                                "找一部高智商悬疑反转电影", object())
        self.assertIsNotNone(res)
        item = res["items"][0]
        self.assertEqual(item["type"], "Directory")
        self.assertTrue(item["guid"].startswith("fnmedia-line-folder:"))

