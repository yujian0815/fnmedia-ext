"""2b 墙 revision D5（app 层，判据 = 取号次数，不是 store 的 duplicate 分支）。

契约（架构 2026-11-27 定稿）：
  D5a 本轮 `complete` 且内容（items/sources）与现态一字不变 → **不得调用**
      `_next_folder_revision()`，复用现 revision，且 `accepted=True`（墙要停 refreshing）；
  D5b 本轮 `provisional` 即使内容不变 → **必须取新号**（复用会撞 store 的
      `generation_complete` 拒绝，就是新回归）；
  D5c 内容变化（`complete`）→ 取新号且 revision 递增。

产品侧 D5 已在 `_folder_next_revision(guid, phase, prepared)` 落地：complete 且内容
签名与已提交一致时复用现号，provisional 与内容变化仍取新号（stale 时新号重提一次）。本文件只 patch 计数与 producer 出口，不 monkeypatch
`merge_source_results` 或状态机；驱动真实 `_schedule_folder_full_fallback`。
"""
from __future__ import annotations

import asyncio
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "proxy"))

import app as appmod  # noqa: E402
import store as storemod  # noqa: E402

APP_SRC = Path(appmod.__file__).read_text(encoding="utf-8")
GUID = "qa-d5-guid-00001"
TITLE = "QA D5 片"
CANON = "custom_0a98083b36"
LINE = f"{CANON}::红果短剧(Web容器)"
LINES = {LINE: [{"name": "第1集", "url": "https://x/1"}]}
SOURCES = {CANON: {"status": storemod.STATUS_SUCCESS_ROWS, "lines": LINES}}
CARDS = [{"title": TITLE, "year": "", "lines": LINES}]
STATUS = {CANON: storemod.STATUS_SUCCESS_ROWS}


def _line_of(needle: str) -> int:
    idx = APP_SRC.find(needle)
    return 0 if idx < 0 else APP_SRC.count("\n", 0, idx) + 1


class _Briefs(dict):
    """`_job` 既当 mapping 用（`.get("final")`）又当可迭代卡列表用（`list(briefs)`）。"""

    def __init__(self, cards, **meta):
        super().__init__(meta)
        self._cards = list(cards)

    def __iter__(self):
        return iter(self._cards)

    def __len__(self):
        return len(self._cards)


def _state_revision(guid: str) -> int | None:
    state = getattr(appmod.store, "_folder_states", {}).get(guid) or {}
    return state.get("revision")


async def _run_job(*, final: bool, cards, sources, source_status, hash_tag):
    async def fake_agg(_title, _maxn, **_kw):
        # producer 出口是提交层的唯一来源（D5 依赖这份真实快照做内容比对）。
        out = _kw.get("progress_out")
        if isinstance(out, dict):
            out["sources"] = dict(sources)
            out["source_status"] = dict(source_status)
        return _Briefs(cards, final=final, complete=final,
                       failed_sources={} if final else {"dead": "timeout"})

    calls = {"n": 0, "revs": []}
    real = appmod._next_folder_revision
    real_commit = appmod._commit_folder_generation

    def counting():
        calls["n"] += 1
        return real()

    def spying_commit(*a, **kw):
        calls["revs"].append(int(kw.get("revision") or 0))
        return real_commit(*a, **kw)

    with patch.object(appmod, "_aggregate_folder_briefs", fake_agg), \
            patch.object(appmod, "_next_folder_revision", counting), \
            patch.object(appmod, "_commit_folder_generation", spying_commit), \
            patch.object(appmod, "_folder_sources_changed", lambda: None), \
            patch.object(appmod, "_FOLDER_SOURCE_HASH", hash_tag):
        task = appmod._schedule_folder_full_fallback(GUID, TITLE, "", force=True)
        if task is None:
            return None, calls["n"], calls["revs"]
        await asyncio.wait_for(task, timeout=10)
    return GUID, calls["n"], calls["revs"]


class NoopRevisionAppLayerTests(unittest.TestCase):
    def setUp(self):
        # 使用隔离的临时 store，避免历史 QA 数据污染“内容未变”判据。
        self._tmpdir = tempfile.TemporaryDirectory(prefix="fnm-noop-rev-")
        self._store = storemod.Store(Path(self._tmpdir.name) / "store.json")
        self._patchers = [
            patch.object(appmod, "store", self._store),
        ]
        for name in ("_FOLDER_FULL_DONE", "_FOLDER_DONE_DEGRADED", "_FOLDER_FULL_FB"):
            self._patchers.append(patch.object(appmod, name, set()))
        for name in ("_FOLDER_FULL_TASKS", "_FOLDER_FULL_TASK_SOURCES",
                     "_FOLDER_DEGRADED_RETRY"):
            self._patchers.append(patch.object(appmod, name, {}))
        for p in self._patchers:
            p.start()

    def tearDown(self):
        for p in reversed(self._patchers):
            p.stop()
        try:
            self._store.close()
        finally:
            self._tmpdir.cleanup()

    def test_noop_complete_reuses_revision_delta0(self):
        _g1, alloc1, revs1 = asyncio.run(_run_job(
            final=True, cards=CARDS, sources=SOURCES, source_status=STATUS,
            hash_tag="hash-d5"))
        self.assertGreaterEqual(alloc1, 1, f"前置失败：首轮应取号，实得 {alloc1}")
        first_rev = revs1[-1] if revs1 else None
        self.assertIsNotNone(first_rev, "前置失败：首轮没有走到提交层")
        # 第二轮：内容一字不变
        _g2, alloc2, revs2 = asyncio.run(_run_job(
            final=True, cards=CARDS, sources=SOURCES, source_status=STATUS,
            hash_tag="hash-d5"))
        second_rev = revs2[-1] if revs2 else None
        self.assertEqual(
            alloc2, 0,
            f"proxy/app.py:{_line_of('_folder_next_revision(guid, phase, prepared)')} "
            f"内容未变的 complete 仍取了 {alloc2} 次号；want=0 got={alloc2} "
            f"(提交 revision {first_rev} -> {second_rev})")
        self.assertEqual(
            second_rev, first_rev,
            f"proxy/app.py:{_line_of('_folder_next_revision(guid, phase, prepared)')} "
            f"no-op 轮应复用同一 revision；want={first_rev} got={second_rev}")

    def test_provisional_never_reuses_revision(self):
        _a, _n1, revs1 = asyncio.run(_run_job(
            final=True, cards=CARDS, sources=SOURCES, source_status=STATUS,
            hash_tag="hash-d5b"))
        base_rev = revs1[-1] if revs1 else None
        self.assertIsNotNone(base_rev, "前置失败：首轮没有走到提交层")
        _b, alloc3, revs3 = asyncio.run(_run_job(
            final=False, cards=CARDS, sources=SOURCES, source_status=STATUS,
            hash_tag="hash-d5b"))
        prov_rev = revs3[-1] if revs3 else None
        self.assertGreaterEqual(
            alloc3, 1,
            f"proxy/app.py:{_line_of('_folder_next_revision(guid, phase, prepared)')} "
            f"provisional 必须取新号；want>=1 got={alloc3}")
        self.assertGreater(
            prov_rev or 0, base_rev or 0,
            f"proxy/app.py:{_line_of('_folder_next_revision(guid, phase, prepared)')} "
            f"provisional 复用旧号会撞 store 的 generation_complete 拒绝；"
            f"want>{base_rev} got={prov_rev}")

    def test_changed_content_complete_takes_new_revision(self):
        # 内容指纹取自合并后的 bound lines（不是 sources 的行），故用第二张卡
        # 换掉线路键来制造"内容变化"；source_hash 保持不变，才是同一代的真变化。
        _c, _nc, revs1 = asyncio.run(_run_job(
            final=True, cards=CARDS, sources=SOURCES, source_status=STATUS,
            hash_tag="hash-d5c"))
        base_rev = revs1[-1] if revs1 else None
        self.assertIsNotNone(base_rev, "前置失败：首轮没有走到提交层")
        new_line = LINE + "#v2"
        changed_cards = [{"title": TITLE, "year": "",
                          "lines": {new_line: [{"name": "第2集", "url": "https://x/2"}]}}]
        _d, alloc, revs2 = asyncio.run(_run_job(
            final=True, cards=changed_cards, sources=SOURCES, source_status=STATUS,
            hash_tag="hash-d5c"))
        new_rev = revs2[-1] if revs2 else None
        self.assertGreaterEqual(
            alloc, 1,
            f"proxy/app.py:{_line_of('_folder_next_revision(guid, phase, prepared)')} "
            f"内容变化时必须取新号；want>=1 got={alloc}")
        self.assertGreater(new_rev or 0, base_rev or 0,
                           f"内容变化后 revision 未递增；want>{base_rev} got={new_rev}")


if __name__ == "__main__":
    unittest.main(verbosity=2)