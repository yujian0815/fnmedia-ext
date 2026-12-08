"""issue #129 / #121 / #127 / #90 回归。

- #129 热门/海量动漫里的「里番（成人向）」二级分类必须能隐藏；
- #121 在线收藏按飞牛账号隔离 + 收藏卡数量由本地收藏补齐；
- #127 移动端细分类「一屏给足 + 下拉换批」的底层能力（peek/ensure/prefetch）
  与批次游标；Web/TV 行为不变；
- #90/#104 重启后 stale 路由里残留的成人分类不能再混入海量四库。
"""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import catalog as catalogmod  # noqa: E402
import history  # noqa: E402
import marks as marksmod  # noqa: E402


class AdultFineCategoryTests(unittest.TestCase):
    """#129 / #90：里番等成人二级分类一律按成人处理，不进海量四库。"""

    def test_lifan_detected_as_adult_and_never_classified(self):
        for name in ("里番", "里番（成人向）", "里番(成人向)", "无码", "無碼",
                     "工口", "成人向"):
            with self.subTest(name=name):
                self.assertTrue(catalogmod._is_adult_category(name))
                self.assertIsNone(catalogmod.classify_source_class(name, False))

    def test_anime_fine_category_lifan_hidden_from_aggregate(self):
        cat = catalogmod.catalog
        saved_routes = dict(cat._routes)
        saved_meta = dict(cat._fine_meta)
        try:
            cat._fine_meta = {"里番": {"title": "里番", "cat": "anime",
                                     "sources": 1}}
            cat._routes[cat._scope_key(catalogmod.AGG_SCOPE, "里番")] = [
                {"source_id": "s1", "type_id": 9, "type_name": "里番",
                 "pagecount": 3}]
            with patch.object(catalogmod, "_adult_on", return_value=False):
                self.assertEqual(cat._live_routes(catalogmod.AGG_SCOPE, "里番"), [])
            with patch.object(catalogmod, "_adult_on", return_value=True):
                self.assertTrue(cat._live_routes(catalogmod.AGG_SCOPE, "里番"))
        finally:
            cat._routes.clear()
            cat._routes.update(saved_routes)
            cat._fine_meta.clear()
            cat._fine_meta.update(saved_meta)

    def test_stale_adult_source_routes_dropped_from_aggregate(self):
        cat = catalogmod.catalog
        saved_routes = dict(cat._routes)
        try:
            cat._routes[cat._scope_key(catalogmod.AGG_SCOPE, "movie")] = [
                {"source_id": "normal", "type_id": 1, "type_name": "动作片",
                 "pagecount": 10},
                {"source_id": "adult-src", "type_id": 2, "type_name": "伦理",
                 "pagecount": 10},
                {"source_id": "drpy-src", "type_id": 3, "type_name": "福利",
                 "pagecount": 10},
            ]
            cat._source_flags.clear() if hasattr(cat, "_source_flags") else None
            with patch.object(cat, "_source_by_id",
                              side_effect=lambda sid: {
                                  "adult-src": {"adult": True},
                                  "drpy-src": {"drpy": True},
                              }.get(sid, {"adult": False, "drpy": False})):
                live = cat._live_routes(catalogmod.AGG_SCOPE, "movie")
            self.assertEqual([r["source_id"] for r in live], ["normal"])
        finally:
            cat._routes.clear()
            cat._routes.update(saved_routes)

    def test_standalone_scope_keeps_its_own_adult_source(self):
        """独立成人库（用户显式授权）自己的路由不能被聚合过滤规则误伤。"""
        cat = catalogmod.catalog
        saved_routes = dict(cat._routes)
        try:
            cat._routes[cat._scope_key("adult-standalone", "movie")] = [
                {"source_id": "adult-src", "type_id": 2, "type_name": "伦理",
                 "pagecount": 5}]
            with patch.object(cat, "_source_by_id",
                              return_value={"adult": True}):
                live = cat._live_routes("adult-standalone", "movie")
            self.assertEqual(len(live), 1)
        finally:
            cat._routes.clear()
            cat._routes.update(saved_routes)


class FavoriteAccountIsolationTests(unittest.TestCase):
    """#121：在线收藏 / 已看按飞牛账号隔离，旧全局记录仍可见。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "marks.json"
        patcher = patch.object(marksmod, "_STATE", self.state)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.m = marksmod.Marks()
        self.addCleanup(self._reset_user)

    @staticmethod
    def _reset_user():
        history.set_current_user("")

    def test_favorites_isolated_between_accounts(self):
        history.set_current_user("user-a")
        self.m.add_favorite("g-1", {"title": "影片一"})
        self.m.set_watched("g-2")
        history.set_current_user("user-b")
        self.assertFalse(self.m.is_favorite("g-1"))
        self.assertFalse(self.m.is_watched("g-2"))
        self.assertEqual(self.m.favorite_records(), [])
        self.m.add_favorite("g-3")
        self.assertEqual({r["guid"] for r in self.m.favorite_records()}, {"g-3"})
        history.set_current_user("user-a")
        self.assertEqual({r["guid"] for r in self.m.favorite_records()}, {"g-1"})
        self.assertTrue(self.m.is_watched("g-2"))

    def test_remove_only_affects_current_account(self):
        history.set_current_user("user-a")
        self.m.add_favorite("g-1")
        history.set_current_user("user-b")
        self.m.add_favorite("g-1")
        self.assertTrue(self.m.remove_favorite("g-1"))
        self.assertFalse(self.m.is_favorite("g-1"))
        history.set_current_user("user-a")
        self.assertTrue(self.m.is_favorite("g-1"))

    def test_legacy_global_records_visible_to_everyone(self):
        self.state.write_text(json.dumps({
            "favorites": {"legacy-g": {"guid": "legacy-g", "ts": 1}},
            "watched": {"legacy-w": {"guid": "legacy-w", "ts": 1}},
        }, ensure_ascii=False))
        m = marksmod.Marks()
        for owner in ("user-a", "user-b", ""):
            history.set_current_user(owner)
            self.assertTrue(m.is_favorite("legacy-g"))
            self.assertTrue(m.is_watched("legacy-w"))

    def test_persisted_owner_and_reload(self):
        history.set_current_user("user-a")
        self.m.add_favorite("g-1")
        raw = json.loads(self.state.read_text())
        self.assertEqual(raw["favorites"]["user-a\x00g-1"]["owner"], "user-a")
        m2 = marksmod.Marks()
        history.set_current_user("user-b")
        self.assertFalse(m2.is_favorite("g-1"))


class MobileBatchTests(unittest.TestCase):
    """#127：移动端细分类一屏给足 + 下拉换批。"""

    def setUp(self):
        self.cat = catalogmod.catalog
        self.scope = catalogmod.AGG_SCOPE
        self.catkey = "mobile-test-cat"
        self.sk = self.cat._scope_key(self.scope, self.catkey)
        self.cat._dense[self.sk] = [{"guid": f"g{i}"} for i in range(500)]
        self.cat._scanned_page.pop(self.sk, None)

    def tearDown(self):
        self.cat._dense.pop(self.sk, None)
        self.cat._extend_locks.pop(self.sk, None)
        self.cat._dense_stall.pop(self.sk, None)
        self.cat._prefetch_pending.pop(self.sk, None)

    def test_peek_window_is_pure_memory(self):
        with patch.object(self.cat, "_extend_dense",
                          AsyncMock(side_effect=AssertionError("no fetch"))):
            got = self.cat.peek_window(self.catkey, 0, 300)
        self.assertEqual(len(got), 300)
        self.assertEqual(got[0]["guid"], "g0")
        self.assertEqual(self.cat.peek_window(self.catkey, 300, 300)[0]["guid"],
                         "g300")

    def test_ensure_dense_serialized_and_capped(self):
        self.cat._dense[self.sk] = []
        calls = []

        async def fake_extend(scope, cat, need):
            calls.append(need)
            rows = self.cat._dense[self.sk]
            while len(rows) < need:
                rows.append({"guid": f"x{len(rows)}"})
            return len(rows)

        with patch.object(self.cat, "_extend_dense", fake_extend):
            async def run():
                return await asyncio.gather(
                    self.cat.ensure_dense(self.catkey, 120, self.scope),
                    self.cat.ensure_dense(self.catkey, 120, self.scope),
                    self.cat.ensure_dense(self.catkey, 200, self.scope))
            results = asyncio.run(run())
        self.assertEqual(results, [120, 120, 200])
        # 串行化后不会三次都真抓：第二次调用命中二次检查直接返回
        self.assertEqual(calls, [120, 200])

    def test_stall_cooldown_stops_repeated_fetch(self):
        self.cat._dense[self.sk] = []
        calls = []

        async def stuck(scope, cat, need):
            calls.append(need)
            return 0

        with patch.object(self.cat, "_extend_dense", stuck):
            async def run():
                await self.cat.ensure_dense(self.catkey, 100, self.scope)
                await self.cat.ensure_dense(self.catkey, 100, self.scope)
            asyncio.run(run())
        self.assertEqual(len(calls), 1)


class MobileBatchCursorTests(unittest.TestCase):
    """批次游标：同设备同分类 5 分钟内 page=1 推下一批，超时重新开始。"""

    def setUp(self):
        import app as appmod
        self.app = appmod
        appmod._MOBILE_BATCH.clear()
        self.addCleanup(appmod._MOBILE_BATCH.clear)

    @staticmethod
    def _req(ip="10.0.0.2", ua="Dalvik/2.1.0"):
        class _C:
            host = ip

        class _R:
            client = _C()
            headers = {"user-agent": ua}
        return _R()

    def test_batch_advances_within_window(self):
        req = self._req()
        self.assertEqual(self.app._mobile_batch_begin(req, "动作片"), 0)
        self.app._mobile_batch_commit(req, "动作片", 0, 300)
        self.assertEqual(self.app._mobile_batch_begin(req, "动作片"), 300)
        self.app._mobile_batch_commit(req, "动作片", 300, 200)
        self.assertEqual(self.app._mobile_batch_begin(req, "动作片"), 500)

    def test_other_device_or_category_starts_from_zero(self):
        req = self._req()
        self.app._mobile_batch_commit(req, "动作片", 0, 300)
        self.assertEqual(self.app._mobile_batch_begin(
            self._req(ip="10.0.0.3"), "动作片"), 0)
        self.assertEqual(self.app._mobile_batch_begin(req, "喜剧片"), 0)

    def test_window_expires(self):
        req = self._req()
        self.app._mobile_batch_commit(req, "动作片", 0, 300)
        key = self.app._mb_key(req, "动作片")
        self.app._MOBILE_BATCH[key]["ts"] -= self.app._MOBILE_BATCH_RESET + 1
        self.assertEqual(self.app._mobile_batch_begin(req, "动作片"), 0)


if __name__ == "__main__":
    unittest.main()
