"""Store 锁内聚合代际、源级降级与负缓存的确定性回归。"""
from __future__ import annotations

import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import store as storemod


def _time_stub(attr, **kw):
    """把模块的 `time` 换成"未覆盖属性透传、`attr` 换成 Mock"的桩。

    为什么：`patch.object(<mod>.time, "monotonic", …)` 改的是 **stdlib time 模块本身**
    （`<mod>.time is time`），会把 asyncio 的事件循环定时器一起冻住 —— 那是本批挂死的
    根因。换成"只替换模块属性"后，产品代码仍看到假时钟，但事件循环用真时钟。
    """
    import time as _real_time
    from types import SimpleNamespace as _NS
    from unittest.mock import Mock as _Mock
    stub = _NS(**{n: getattr(_real_time, n) for n in dir(_real_time)
                  if not n.startswith("_")})
    if "new" in kw:
        setattr(stub, attr, kw["new"])
    else:
        setattr(stub, attr, _Mock(**kw))
    return stub


def episode(source: str, number: int = 1) -> dict:
    return {
        "title": f"第{number:02d}集",
        "url": f"https://{source}.test/v{number}.m3u8?token=SECRET-{source}",
        "direct": True,
    }


def brief(guid: str = "og") -> dict:
    return {"guid": guid, "title": f"测试片-{guid}", "year": "2026",
            "type_name": "电视剧", "lines": {}}


def rows(source: str, number: int = 1) -> dict:
    return {f"{source}::m3u8": [episode(source, number)]}


class StoreAtomicGenerationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        state = Path(self.temp.name) / "titles.json"
        self.state_patch = patch.object(storemod, "_STATE", state)
        self.state_patch.start()
        self.addCleanup(self.state_patch.stop)
        self.store = storemod.Store()
        self.store._closing = True
        # 与既有 store 测试一致：测试只验证内存原子性，不启动后台 writer。
        self.writer_patch = patch.object(self.store, "_ensure_writer", lambda: None)
        self.writer_patch.start()
        self.addCleanup(self.writer_patch.stop)
        self.addCleanup(self.store.close)

    def merge(self, revision: int, results: dict, *, guid: str = "og",
              source_hash: str = "hash-a", phase: str = "provisional",
              reason: str = "deterministic-test"):
        return self.store.merge_source_results(
            guid, source_hash, phase, revision, brief(guid), results,
            reason=reason)

    def test_two_tasks_reach_barrier_and_union_inside_store(self):
        """两个真实线程同时提交不同源，最终 complete 不能丢先到线路。"""
        barrier = threading.Barrier(3)
        results = []
        errors = []

        def worker(source: str):
            try:
                barrier.wait(timeout=5)
                results.append(self.merge(7, {source: {
                    "status": "success_rows", "lines": rows(source)}}))
            except Exception as exc:  # noqa: BLE001 - 汇聚线程真实异常
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(source,), daemon=True)
                   for source in ("alpha", "beta")]
        for thread in threads:
            thread.start()
        barrier.wait(timeout=5)
        for thread in threads:
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive(), "提交线程必须结束而非死锁")
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        self.assertTrue(all(result["accepted"] for result in results))
        complete = self.merge(7, {}, phase="complete")
        self.assertTrue(complete["accepted"])
        self.assertEqual(complete["revision"], 7)
        self.assertEqual(set(complete["brief"]["lines"]),
                         {"alpha::m3u8", "beta::m3u8"})

        # complete 后同代迟到的 provisional/失败只能返回 LKG，不能缩线或改代际。
        late = self.merge(7, {"alpha": {"status": "success_empty"}})
        self.assertFalse(late["accepted"])
        self.assertEqual(late["reason"], "generation_complete")
        self.assertEqual(late["revision"], 7)
        self.assertEqual(set(late["brief"]["lines"]),
                         {"alpha::m3u8", "beta::m3u8"})
        late_error = self.merge(6, {"alpha": {"status": "error"}})
        self.assertFalse(late_error["accepted"])
        self.assertEqual(late_error["reason"], "stale_revision")
        self.assertEqual(set(late_error["brief"]["lines"]),
                         {"alpha::m3u8", "beta::m3u8"})

    def test_new_hash_and_revision_reject_late_old_generation(self):
        self.merge(1, {"old": {"status": "success_rows", "lines": rows("old")}},
                   phase="complete")
        current = self.merge(
            2, {"new": {"status": "success_rows", "lines": rows("new")}},
            source_hash="hash-b", phase="complete")
        self.assertTrue(current["accepted"])
        # 新源只能由新代结果加入；未报告失败的旧源仍作为 LKG。
        self.assertEqual(set(current["brief"]["lines"]),
                         {"old::m3u8", "new::m3u8"})
        stale = self.merge(
            1, {"old": {"status": "success_empty"}},
            source_hash="hash-a", phase="provisional")
        self.assertFalse(stale["accepted"])
        self.assertEqual(stale["reason"], "stale_source_hash")
        self.assertEqual(stale["source_hash"], "hash-b")
        self.assertEqual(stale["revision"], 2)
        self.assertEqual(set(stale["brief"]["lines"]),
                         {"old::m3u8", "new::m3u8"})

        final = self.merge(4, {
            "old": {"status": "success_rows", "lines": rows("old", 4)},
            "new": {"status": "success_rows", "lines": rows("new", 4)},
        }, source_hash="hash-b", phase="complete")
        self.assertTrue(final["accepted"])
        late_provisional = self.merge(3, {
            "new": {"status": "success_rows", "lines": rows("new", 3)},
        }, source_hash="hash-b")
        self.assertFalse(late_provisional["accepted"])
        self.assertEqual(late_provisional["revision"], 4)
        self.assertEqual(late_provisional["brief"]["lines"]["new::m3u8"][0]["title"],
                         "第04集")
        late_failure = self.merge(3, {"old": {"status": "timeout"}},
                                  source_hash="hash-b")
        self.assertFalse(late_failure["accepted"])
        self.assertEqual(late_failure["brief"]["lines"]["old::m3u8"][0]["title"],
                         "第04集")

    def test_source_status_lkg_empty_scope_and_negative_ttl(self):
        self.merge(1, {
            "alpha": {"status": "success_rows", "lines": rows("alpha")},
            "beta": {"status": "success_rows", "lines": rows("beta")},
        }, phase="complete")
        with patch.object(storemod, "time", _time_stub("monotonic", return_value=1000.0)):
            degraded = self.merge(2, {
                "alpha": {"status": "timeout"},
                "beta": {"status": "success_rows", "lines": rows("beta", 2)},
            }, phase="complete")
        self.assertTrue(degraded["degraded"])
        self.assertTrue(degraded["retry"])
        self.assertEqual(degraded["sources"]["alpha"]["status"], "timeout")
        self.assertTrue(degraded["sources"]["alpha"]["last_known_good"])
        self.assertEqual(degraded["brief"]["lines"]["alpha::m3u8"][0]["title"],
                         "第01集")
        self.assertEqual(degraded["brief"]["lines"]["beta::m3u8"][0]["title"],
                         "第02集")
        self.assertFalse(self.store.folder_negative_hit(
            "hash-a", "alpha", brief()["title"]))

        with patch.object(storemod, "time", _time_stub("monotonic", return_value=1010.0)):
            emptied = self.merge(3, {"alpha": {"status": "success_empty"}},
                                 phase="complete")
            self.assertNotIn("alpha::m3u8", emptied["brief"]["lines"])
            # “本次搜索无匹配”只清 alpha，绝不把 beta 推断为空。
            self.assertIn("beta::m3u8", emptied["brief"]["lines"])
            self.assertTrue(self.store.folder_negative_hit(
                "hash-a", "alpha", brief()["title"]))
            self.assertFalse(self.store.folder_negative_hit(
                "hash-a", "alpha", brief()["title"], manual_refresh=True))
            self.assertFalse(self.store.folder_negative_hit(
                "hash-b", "alpha", brief()["title"]))
            self.assertFalse(self.store.folder_negative_hit(
                "hash-a", "alpha", "另一部片"))
        with patch.object(storemod, "time", _time_stub("monotonic", return_value=1129.9)):
            self.assertTrue(self.store.folder_negative_hit(
                "hash-a", "alpha", brief()["title"]))
        with patch.object(storemod, "time", _time_stub("monotonic", return_value=1130.0)):
            self.assertFalse(self.store.folder_negative_hit(
                "hash-a", "alpha", brief()["title"]))

        with patch.object(storemod, "time", _time_stub("monotonic", return_value=1200.0)):
            recovered = self.merge(4, {
                "alpha": {"status": "success_rows", "lines": rows("alpha", 4)}})
            self.assertTrue(recovered["accepted"])
            self.assertFalse(self.store.folder_negative_hit(
                "hash-a", "alpha", brief()["title"]))
            failed = self.merge(5, {"alpha": {"status": "error"}})
            self.assertFalse(self.store.folder_negative_hit(
                "hash-a", "alpha", brief()["title"]))
            self.assertEqual(failed["brief"]["lines"]["alpha::m3u8"][0]["title"],
                             "第04集")

    def test_disabled_remove_source_and_remove_title_invalidate_indexes(self):
        for guid in ("g1", "g2"):
            self.merge(1, {
                "alpha": {"status": "success_rows", "lines": rows("alpha")},
                "beta": {"status": "success_rows", "lines": rows("beta")},
            }, guid=guid, phase="complete")
        # 本格主体是"索引失效 + disabled 删线"。beta.4 契约把相位拆两半支，
        # 两半支同一份夹具骨架、只差 phase/settled，**索引语义两半都断**：
        #   半支 A（provisional + disabled + previous_rows）→ 不删线，索引条目仍在；
        #   半支 B（complete + settled + disabled）→ 删线，removed_detail 逐条
        #   status=disabled，索引条目失效。
        alpha_ep1 = storemod.episode_guid("g1", "", 0)
        alpha_mg1 = storemod.ep_media_guid(alpha_ep1, "alpha::m3u8")
        held = self.merge(2, {"alpha": {"status": "disabled"}}, guid="g1")
        self.assertEqual(held.get("removed") or [], [],
                         f"provisional + disabled 不得删线（P0 契约）：{held.get('removed')}")
        self.assertIn("alpha::m3u8", held["brief"]["lines"],
                      "provisional 半支：alpha 线必须保留")
        self.assertIsNotNone(self.store.recover_fixed_line_target(alpha_mg1),
                             "provisional 半支：alpha 的索引条目必须仍在（未被失效）")
        cleared = self.merge(3, {"alpha": {"status": "disabled"}}, guid="g1",
                             phase="complete")
        self.assertNotIn("alpha::m3u8", cleared["brief"]["lines"],
                         "complete + settled + disabled 必须删线")
        self.assertIn("alpha::m3u8", cleared.get("removed") or [],
                      "removed 必须点名被删的 alpha 线")
        detail = cleared.get("removed_detail") or []
        self.assertTrue(detail and all(
            row.get("status") == storemod.STATUS_DISABLED for row in detail),
            f"removed_detail 必须逐条 status=disabled：{detail}")
        self.assertIsNone(self.store.recover_fixed_line_target(alpha_mg1),
                          "complete 半支：alpha 的索引条目必须已失效")
        self.assertIn("beta::m3u8", cleared["brief"]["lines"],
                      "无关源 beta 的线不得被牵连")
        self.assertIn("alpha::m3u8",
                      self.store.get_title_by_guid("g2")["lines"])
        degraded = self.merge(2, {"gamma": {"status": "timeout"}}, guid="g2")
        self.assertTrue(degraded["sources"]["gamma"]["retry"])
        self.assertEqual(self.store.remove_source("gamma"), 0)
        self.assertNotIn("gamma", self.store._folder_states["g2"]["sources"])
        self.assertEqual(self.store.remove_source("alpha"), 1)
        self.assertNotIn("alpha::m3u8",
                         self.store.get_title_by_guid("g2")["lines"])

        alpha_ep = storemod.episode_guid("g2", "", 0)
        alpha_mg = storemod.ep_media_guid(alpha_ep, "alpha::m3u8")
        beta_mg = storemod.ep_media_guid(alpha_ep, "beta::m3u8")
        self.assertIsNone(self.store.recover_fixed_line_target(alpha_mg))
        self.assertEqual(self.store.recover_fixed_line_target(beta_mg)["line"],
                         "beta::m3u8")
        self.assertTrue(self.store.remove_title("g2"))
        self.assertFalse(self.store.remove_title("g2"))
        self.assertIsNone(self.store.get_title_by_guid("g2"))
        self.assertNotIn("g2", self.store._orig)
        self.assertNotIn("g2", self.store._folder_states)
        self.assertIsNone(self.store.recover_fixed_line_target(beta_mg))

    def test_commit_log_has_generation_diff_but_never_signed_url(self):
        with self.assertLogs("store", level="INFO") as captured:
            self.merge(1, {"alpha": {"status": "success_rows",
                                     "lines": rows("alpha")}}, reason="first")
        text = "\n".join(captured.output)
        for fragment in ("guid=og", "source_hash=hash-a", "phase=provisional",
                         "revision=1", "before=0", "after=1",
                         "added=['alpha::m3u8']", "removed=[]", "reason=first"):
            self.assertIn(fragment, text)
        self.assertNotIn("SECRET-alpha", text)
        self.assertNotIn("https://alpha.test", text)

    def test_foreign_line_cannot_be_written_by_source(self):
        with self.assertRaisesRegex(ValueError, "line owner mismatch"):
            self.merge(1, {"alpha": {
                "status": "success_rows", "lines": rows("beta")}})
        self.assertIsNone(self.store.get_title_by_guid("og"))


    def test_rebuild_keeps_old_index_visible_until_swap(self):
        """重建期间读请求必须仍能解析旧索引，不能看到半成品。"""
        self.store._titles["og"] = {
            "guid": "og", "title": "测试片-og", "year": "2026",
            "type_name": "电视剧", "lines": rows("alpha", 2)}
        self.store._rebuild_index()
        eg = storemod.episode_guid("og", "", 0)
        self.assertIsNotNone(self.store.get_episode(eg))
        self.assertIsNotNone(self.store.resolve_media_guid(
            storemod.ep_media_guid(eg, "")))
        entered, release = threading.Event(), threading.Event()
        real_best = self.store.best_line

        def blocking_best(guid):
            entered.set()
            release.wait(3)
            return real_best(guid)

        with patch.object(self.store, "best_line", side_effect=blocking_best):
            worker = threading.Thread(target=self.store._rebuild_index,
                                      name="rebuild-slow")
            worker.start()
            try:
                self.assertTrue(entered.wait(3))
                self.assertIsNotNone(self.store.get_episode(eg))
                self.assertIsNotNone(self.store.resolve_media_guid(
                    storemod.ep_media_guid(eg, "")))
            finally:
                release.set()
                worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertIsNotNone(self.store.get_episode(eg))


if __name__ == "__main__":
    unittest.main()
