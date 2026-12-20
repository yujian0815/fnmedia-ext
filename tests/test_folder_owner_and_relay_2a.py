"""批 2a：线路墙提交层拿得到逐源事实、内置显示名前缀线不被误删、iOS 链接身份统一。

三条契约（任一条回退都会让墙上出现"卡在、点开失效"或红果本尊线闪退）：

* D5 `_aggregate_briefs(..., progress_out=...)` 把 producer 的 `sources` /
  `source_status` 交给提交层；展示层 `SearchResult` 没有 `sources` 键，早先靠它
  取值导致 `success_rows` 永远缺失、`accepted`/`FULL_DONE` 不成立。
* D6 历史内置线的 key 前缀是显示名（如 `红果短剧(Web容器)::`），归属必须走
  `_folder_source_alias()`；否则墓碑把它当"源已消失"删掉，红果本尊线闪退。
  真正 disabled/删除的源仍必须清线。
* R1 iOS 1.13+ 直接 GET `stream/list` 下发的 `play_link`；行级 guid 无法被
  `_pick_episode` 解析 → 必然 404。relay 链接必须用 media 级 guid，与
  `play/play` 同一身份。
"""
from __future__ import annotations

import inspect
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "proxy"))

import app  # noqa: E402
import client as clientmod  # noqa: E402
import store as storemod  # noqa: E402

try:  # 公开构建剥离完整版红果内核，仅保留降级路径
    import hongguo_deploy as hg  # noqa: E402
except ModuleNotFoundError:
    hg = None
_HONGGUO_SOURCE_NAME = getattr(hg, "HONGGUO_SOURCE_NAME", "红果短剧(Web容器)")


def episode(number: int = 1, source: str = "x") -> dict:
    return {"title": f"第{number:02d}集",
            "url": f"https://{source}.test/v{number}.m3u8",
            "direct": True}


def folder_brief(guid: str, title: str, lines: dict) -> dict:
    return {"guid": guid, "title": title, "year": "2026",
            "type_name": "电视剧", "lines": lines}


class _FakeRequest:
    def __init__(self, ua: str):
        self.headers = {"user-agent": ua}


class ProgressOutTests(unittest.IsolatedAsyncioTestCase):
    """D5：提交层必须从 producer 侧拿到逐源事实。"""

    async def test_first_screen_copies_producer_sources(self):
        key = app._aggregate_key("d5 探针", "fast")
        progress = {"sources": {"alpha": {"kind": "catvod"}},
                    "source_status": {"alpha": "success_rows"}}
        app._AGG_CACHE[key] = (time.time(), progress)
        self.addCleanup(app._AGG_CACHE.pop, key, None)
        box: dict = {}
        await app._aggregate_briefs("d5 探针", 20, fast_only=True,
                                    progress_out=box)
        self.assertEqual(box["sources"], {"alpha": {"kind": "catvod"}})
        self.assertEqual(box["source_status"], {"alpha": "success_rows"})
        # 内部契约不得泄漏进响应对象。
        snapshot = app._aggregate_snapshot("d5 探针", key, progress,
                                           maxn=20, fast_only=True,
                                           include_t4=False)
        self.assertNotIn("sources", snapshot)

    def test_commit_signature_takes_sources_explicitly(self):
        params = inspect.signature(app._commit_folder_generation).parameters
        self.assertIn("sources", params)
        self.assertIn("source_status", params)
        self.assertEqual(params["sources"].kind,
                         inspect.Parameter.KEYWORD_ONLY)
        self.assertNotIn("progress", params)
        source = inspect.getsource(app._commit_folder_generation)
        self.assertNotIn('progress.get("sources")', source)
        self.assertIn("status_map = source_status or {}", source)


class BuiltinDisplayNameOwnerTests(unittest.TestCase):
    """D6：显示名前缀线的归属与墓碑。"""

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
        self.store_patch = patch.object(app, "store", self.store)
        self.store_patch.start()
        self.addCleanup(self.store_patch.stop)

    def test_display_name_prefixed_line_survives_tombstone(self):
        source_id = "custom_0a98083b36"
        line = f"{_HONGGUO_SOURCE_NAME}::m3u8"
        briefs = [folder_brief("pg", "一道划痕，满城风雨", {line: [episode()]})]
        with patch.object(app.config, "all_sources", lambda: []), \
                patch.object(app.config, "enabled_sources",
                             lambda: [{"id": source_id}]), \
                patch.object(app, "_folder_source_alias",
                             lambda: {_HONGGUO_SOURCE_NAME: source_id}):
            committed = app._commit_folder_generation(
                "pg", "一道划痕，满城风雨", "2026", briefs,
                sources={source_id: {"kind": "catvod"}},
                source_status={source_id: "success_rows"},
                source_hash="hash-a", phase="provisional", revision=1,
                reason="test-2a")
        self.assertIsNotNone(committed)
        self.assertIn(line, committed["brief"]["lines"])
        self.assertEqual(committed["sources"][source_id]["status"],
                         "success_rows")

    def test_disabled_source_still_clears_its_lines(self):
        """`provisional` 阶段 disabled **不删线**；`complete`+settled+disabled **必须删线**。

        **名集合约定**：方法名沿用改判前的 `test_disabled_source_still_clears_its_lines`
        （`tools/check_freeze.py` 规则 5：类/方法名集合不可增删，改名即视为增删用例）。
        原用例（本文件 `:122`）用 `phase="provisional"` + `source_status={}` + 空 config/alias
        （解析不出 owner，等同裸名路径）断言"线被清空" —— 这正是 beta.3 生产洗线的
        形态（P0-EXEC 记录的三卡：`phase=provisional before=2 after=0`）。依据架构 17:53
        与 18:07 裁定废止该旧契约；**夹具数据完全沿用原用例**（同 line、同 seed、同
        patch），只按 phase/status 分成两半，成对存在才算闭环。
        """
        line = "custom_dead::m3u8"
        seed = folder_brief("pg", "另一部片", {line: [episode()]})
        self.store.merge_source_results(
            "pg", "hash-a", "provisional", 1, seed,
            {"custom_dead": {"status": "success_rows",
                             "lines": {line: [episode()]}}},
            reason="seed")
        with patch.object(app.config, "all_sources", lambda: []), \
                patch.object(app.config, "enabled_sources", lambda: []), \
                patch.object(app, "_folder_source_alias", lambda: {}):
            # ① provisional + 未 settled（source_status 空）→ 一条线都不许删
            held = app._commit_folder_generation(
                "pg", "另一部片", "2026", [], sources={},
                source_status={}, source_hash="hash-a", phase="provisional",
                revision=2, reason="test-2a")
            self.assertIsNotNone(held)
            self.assertEqual(set(held["brief"]["lines"]), {line},
                             "provisional 阶段不得删除上一代线路（P0 契约）")
            # ② complete + settled(non-empty) → 墓碑注入并清线（死线要能清）
            cleared = app._commit_folder_generation(
                "pg", "另一部片", "2026", [], sources={},
                source_status={"custom_dead": {"status": "disabled"}},
                source_hash="hash-a", phase="complete",
                revision=3, reason="test-2a")
            self.assertIsNotNone(cleared)
            self.assertEqual(cleared["brief"]["lines"], {},
                             "complete + settled 的 disabled 必须清线")

    @unittest.skipUnless(hg is not None, "红果内核仅完整构建")
    def test_app_py_has_no_hongguo_display_name_literal(self):
        text = (ROOT / "proxy" / "app.py").read_text(encoding="utf-8")
        self.assertEqual(text.count("红果短剧(Web容器)"), 0)
        self.assertEqual(hg.HONGGUO_SOURCE_NAME, "红果短剧(Web容器)")
        self.assertIn("_hg.HONGGUO_SOURCE_NAME", text)

    def test_store_accepts_alias_owner_for_display_prefix(self):
        source_id = "custom_0a98083b36"
        line = f"{_HONGGUO_SOURCE_NAME}::m3u8"
        merged = self.store.merge_source_results(
            "pg", "hash-a", "provisional", 1,
            folder_brief("pg", "一道划痕，满城风雨", {line: [episode()]}),
            {source_id: {"status": "success_rows", "lines": {line: [episode()]}}},
            reason="test-2a",
            line_owner_of={_HONGGUO_SOURCE_NAME: source_id})
        self.assertTrue(merged["accepted"])
        self.assertIn(line, merged["brief"]["lines"])


class StreamLinkIdentityTests(unittest.TestCase):
    """R1：iOS relay 链接必须与 play/play 使用同一 media 级身份。"""

    def test_ios_uses_media_guid(self):
        sl = {"video_streams": [{"media_guid": "mg-1"}]}
        got = app._stream_link_media_guid(
            "fnmedia-line-item:abc", sl,
            _FakeRequest("com.trim.media.ios/1.13 (iPhone; iOS 17.0)"))
        self.assertEqual(got, "mg-1")

    def test_non_ios_keeps_line_guid(self):
        sl = {"video_streams": [{"media_guid": "mg-1"}]}
        got = app._stream_link_media_guid(
            "fnmedia-line-item:abc", sl,
            _FakeRequest("Mozilla/5.0 (Windows NT 10.0) Chrome/131"))
        self.assertEqual(got, "fnmedia-line-item:abc")

    def test_fixed_line_uses_media_guid_without_request(self):
        sl = {"video_streams": [{"media_guid": "mg-1"}]}
        self.assertEqual(
            app._stream_link_media_guid("item", sl, None, {"line": "x"}), "mg-1")

    def test_missing_media_guid_falls_back_to_input(self):
        self.assertEqual(
            app._stream_link_media_guid("item", {"video_streams": []}, None), "item")


if __name__ == "__main__":
    unittest.main()
