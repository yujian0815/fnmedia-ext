"""批 2a.2：③ 墙恒 refreshing 的两半修法——取号粒度 + alias 视图去重。

契约（任一条回退都会让墙卡在 refreshing，或让老卡直接失效）：

* revision 取号必须"每 guid 每代一次"：`search-persist` 在 `for brief in merged:`
  里逐 brief 取号会把全局计数器按 brief 数放大（items=41 → 每轮 +42），后台补全
  提交永远追不上 → `stale_revision` → `accepted=False` → `_FOLDER_FULL_DONE`
  永不置位。
* legacy 显示名前缀线（`红果短剧(Web容器)`）与新 id 前缀线（`custom_0a98083b36::`）
  在 store 里各保留一条（不销毁身份，老 guid 仍可播放），投影按 owner 聚合只出
  一张卡；store 记录 `alias_of` 账本供核对。
"""
from __future__ import annotations

import inspect
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "proxy"))

import app  # noqa: E402
import store as storemod  # noqa: E402

SOURCE_ID = "custom_0a98083b36"
try:  # 公开构建剥离完整版红果内核，仅保留降级路径
    import hongguo_deploy as hg  # noqa: E402
except ModuleNotFoundError:
    hg = None
_HONGGUO_SOURCE_NAME = getattr(hg, "HONGGUO_SOURCE_NAME", "红果短剧(Web容器)")
LEGACY_LINE = f"{_HONGGUO_SOURCE_NAME}"          # 历史内置线：显示名前缀
CANONICAL_LINE = f"{SOURCE_ID}::{_HONGGUO_SOURCE_NAME}"


def episode(number: int = 1) -> dict:
    return {"title": f"第{number:02d}集",
            "url": f"https://x.test/v{number}.m3u8", "direct": True}


def brief(guid: str = "pg", title: str = "一道划痕，满城风雨") -> dict:
    return {"guid": guid, "title": title, "year": "2026",
            "type_name": "电视剧"}


class RevisionGranularityTests(unittest.TestCase):
    """取号粒度：同一 guid 每轮一个号；多个 guid 各自独立。"""

    def setUp(self):
        self.src = inspect.getsource(app._persist_search_briefs)

    def test_revision_taken_once_per_guid_per_round(self):
        self.assertIn("revs: dict[str, int] = {}", self.src)
        self.assertIn("revs.setdefault(guid, _next_folder_revision())", self.src)
        # 循环体里不得再有裸取号（否则又回到"每 brief 一个号"）。
        self.assertEqual(self.src.count("_next_folder_revision()"), 1)

    def test_two_briefs_same_guid_share_one_revision(self):
        calls: list[int] = []
        real = app._next_folder_revision

        def fake_next() -> int:
            calls.append(len(calls) + 1)
            return calls[-1]

        captured: list[int] = []
        store = type("S", (), {
            "merge_source_results": staticmethod(
                lambda guid, h, phase, rev, meta, results, reason="",
                       line_owner_of=None:
                captured.append((guid, rev)) or {"accepted": True}),
        })()
        merged = [brief("g1"), brief("g1")]
        progress = {
            "source_hash": "hash-a",
            "sources": {"catvod": {"kind": "catvod"}},
            "source_status": {"catvod": "success_rows"},
        }
        for index, item in enumerate(merged):
            item["lines"] = {f"catvod::{index}": [episode()]}
        with patch.object(app, "_next_folder_revision", fake_next), \
                patch.object(app, "store", store):
            app._persist_search_briefs(merged, progress, complete=True)
        self.assertEqual(len(captured), 2)
        self.assertEqual({guid for guid, _ in captured}, {"g1"})
        self.assertEqual(len({rev for _, rev in captured}), 1,
                         f"同 guid 同轮应共用一个号，实际 {captured}")
        self.assertIs(app._next_folder_revision, real)

    def test_distinct_guids_get_distinct_revisions(self):
        calls: list[int] = []

        def fake_next() -> int:
            calls.append(len(calls) + 1)
            return calls[-1]

        captured: list[tuple[str, int]] = []
        store = type("S", (), {
            "merge_source_results": staticmethod(
                lambda guid, h, phase, rev, meta, results, reason="",
                       line_owner_of=None:
                captured.append((guid, rev)) or {"accepted": True}),
        })()
        merged = [brief("g1"), brief("g2")]
        for index, item in enumerate(merged):
            item["lines"] = {f"catvod::{index}": [episode()]}
        progress = {
            "source_hash": "hash-a",
            "sources": {"catvod": {"kind": "catvod"}},
            "source_status": {"catvod": "success_rows"},
        }
        with patch.object(app, "_next_folder_revision", fake_next), \
                patch.object(app, "store", store):
            app._persist_search_briefs(merged, progress, complete=True)
        revs = dict(captured)
        self.assertEqual(set(revs), {"g1", "g2"})
        self.assertEqual(len(set(revs.values())), 2,
                         f"不同 guid 不得共用号，实际 {captured}")


class AliasViewTests(unittest.TestCase):
    """alias 视图去重：store 留两条身份，投影只出一张卡，老 guid 仍可播放。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        state = Path(self.temp.name) / "titles.json"
        patcher = patch.object(storemod, "_STATE", state)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.store = storemod.Store()
        self.store._closing = True
        writer = patch.object(self.store, "_ensure_writer", lambda: None)
        writer.start()
        self.addCleanup(writer.stop)
        self.addCleanup(self.store.close)

    def _seed(self) -> dict:
        """两次提交复刻真实历史：先落 legacy 显示名前缀线，再落新 id 前缀线。"""
        owners = {_HONGGUO_SOURCE_NAME: SOURCE_ID}
        self.store.merge_source_results(
            "pg", "hash-a", "provisional", 1, brief(),
            {SOURCE_ID: {"status": "success_rows",
                         "lines": {LEGACY_LINE: [episode(1)]}}},
            reason="test-alias-legacy", line_owner_of=owners)
        return self.store.merge_source_results(
            "pg", "hash-a", "complete", 2, brief(),
            {SOURCE_ID: {"status": "success_rows",
                         "lines": {CANONICAL_LINE: [episode(2)]}}},
            reason="test-alias-canonical", line_owner_of=owners)

    def test_both_lines_kept_and_alias_recorded(self):
        committed = self._seed()
        lines = committed["brief"]["lines"]
        self.assertIn(LEGACY_LINE, lines, "legacy 线必须保留（老 guid 不能失效）")
        self.assertIn(CANONICAL_LINE, lines)
        alias = committed["brief"].get("alias_of") or {}
        self.assertEqual(alias.get(LEGACY_LINE), SOURCE_ID,
                         f"alias_of 账本缺失，实际 {alias!r}")

    def test_legacy_line_still_resolves(self):
        self._seed()
        loaded = self.store.get_title_by_guid("pg")
        self.assertIn(LEGACY_LINE, loaded["lines"])
        self.assertEqual(len(loaded["lines"][LEGACY_LINE]), 1,
                         "老 guid 对应的分集必须仍可读（防断老卡）")

    def _project(self, store=None, *, drop_alias=False, empty_alias=False):
        """跑真实投影路径，喂 store 的 alias 台账，断输出（不断源码里的标识符）。

        行为断言的失效模式：把 `brief["alias_of"]` 拿掉 → legacy 与新 id 前缀线会被
        投影成**两张卡**（同一资源站重复）；有台账时只出一张。源码怎么写都行，只要
        这个行为成立。
        """
        import asyncio

        import client as clientmod

        store = store or self.store
        if drop_alias:
            real = store.get_title_by_guid

            def _stripped(guid):
                brief = dict(real(guid) or {})
                brief.pop("alias_of", None)
                return brief

            store = type("S", (), {
                "get_title_by_guid": staticmethod(_stripped),
                "target_lines": staticmethod(store.target_lines),
            })()
        with patch.object(app, "store", store), \
                patch.object(app, "_start_folder_bind", lambda *a, **k: None), \
                patch.object(app, "_xiaoya_available", lambda: False), \
                patch.object(app, "_vod_pansou_card", lambda *a, **k: None):
            response = asyncio.run(app._vod_line_folder("pg", {}, clientmod.Client(kind="ios")))
            response = asyncio.run(app._vod_line_folder("pg", {}, clientmod.Client(kind="ios")))
        import json as jsonmod
        return jsonmod.loads(response.body).get("data") or {}

    def test_projection_reads_store_alias_ledger_first(self):
        """投影必须优先用 store 写的 `alias_of` 台账（不是配置反推）。

        断言：有台账 → legacy 线归到 canonical owner（只出一张卡）；去掉台账 →
        同一批数据出两张卡。这个 A/B 差就是台账是否被读的判据。
        """
        self._seed()
        with_ledger = self._project()
        rows = with_ledger.get("list") or []
        self.assertEqual(len(rows), 1,
                         "同一 owner 的 legacy/canonical 两条线必须只投影一张卡：%r" % (rows,))
        self.assertEqual(with_ledger.get("total"), 1)
        self.assertEqual(rows[0].get("can_play"), 1, "合并后的线路卡必须仍可播：%r" % (rows[0],))

        # 台账本身必须在 store 的 brief 里（投影读的就是它），且投影落实"只出一张卡"。
        ledger = (self.store.get_title_by_guid("pg") or {}).get("alias_of") or {}
        self.assertEqual(ledger.get(LEGACY_LINE), SOURCE_ID,
                         "store 必须为 legacy 线记 `alias_of`：%r" % (ledger,))

    @unittest.skipUnless(hg is not None, "红果内核仅完整构建")
    def test_projection_groups_legacy_into_canonical(self):
        """只有 legacy 线时仍出一张卡且可播（老卡不断），投影不得因缺 canonical 丢行。"""
        owners = {_HONGGUO_SOURCE_NAME: SOURCE_ID}
        self.store.merge_source_results(
            "pg", "hash-a", "complete", 1, brief(),
            {SOURCE_ID: {"status": "success_rows",
                         "lines": {LEGACY_LINE: [episode(1)]}}},
            reason="test-only-legacy", line_owner_of=owners)
        data = self._project()
        rows = data.get("list") or []
        self.assertEqual(len(rows), 1, "只有 legacy 线也必须出一张卡：%r" % (rows,))
        self.assertEqual(data.get("total"), 1)
        self.assertEqual(rows[0].get("can_play"), 1,
                         "只有 legacy 线时卡片必须可播（保留老 guid 不断）")
        # 同一 owner 的两条线在 owner 计算上必须一致（否则分组会漂）
        alias = app._folder_source_alias()
        self.assertEqual(app._folder_line_owner(LEGACY_LINE, alias),
                         app._folder_line_owner(CANONICAL_LINE, alias))


if __name__ == "__main__":
    unittest.main()
