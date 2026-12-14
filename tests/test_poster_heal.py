"""缺封面自愈回归（#147）。

背景：列表页补详情是按页预算跑的，源站抖动会让这一页 vod_pic 永远空缺，
dense 缓存命中后不再补详情，用户刷新/重启都拿不到封面，只能清在线资源
缓存。catalog.heal_posters 在出页时挑极少量空封面卡重新问一次源站详情，
命中即写回 dense 与 store。这里锁住：补上、不重复问、有图不动、上限、
慢源超时不影响本页。
"""
import asyncio
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import catalog
import store as store_mod


def _brief(gid="g1", **kw):
    b = {"guid": gid, "title": "测试片", "year": 2024, "poster": "",
         "online_id": "vod1", "catalog_source": "src1", "catalog_cat": "movie"}
    b.update(kw)
    return b


class PosterHealTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        catalog._POSTER_HEAL_TS.clear()
        self.lib = catalog.Catalog()
        self.src = {"id": "src1", "name": "源1", "guard_native": True}
        self.calls = []

    def _fill_with(self, pic="https://img.example/p.jpg"):
        async def _fill(source, vods, limit):
            self.calls.append([v.get("vod_id") for v in vods])
            for v in vods:
                if pic:
                    v["vod_pic"] = pic
                v["vod_content"] = "简介补全"
        return _fill

    def _patches(self, filler):
        return [
            mock.patch.object(self.lib, "_source_by_id", return_value=self.src),
            mock.patch.object(catalog, "_is_tvbox_source", return_value=True),
            mock.patch.object(catalog, "_tvbox_fill_details", side_effect=filler),
            mock.patch.object(self.lib, "_schedule_dense_save"),
            mock.patch.object(store_mod.store, "remember_merged"),
        ]

    async def test_empty_poster_is_refilled_and_saved(self):
        # online_id 带「源id:」前缀，补详情必须只把源站 vod_id 交给源站。
        b = _brief(online_id="src1:vod1")
        ps = self._patches(self._fill_with())
        for p in ps:
            p.start()
        try:
            n = await self.lib.heal_posters([b])
        finally:
            for p in ps:
                p.stop()
        self.assertEqual(n, 1)
        self.assertEqual(self.calls, [["vod1"]])
        self.assertEqual(b["poster"], "https://img.example/p.jpg")
        self.assertEqual(b["overview"], "简介补全")

    async def test_same_guid_not_asked_twice_within_ttl(self):
        b1 = _brief("g1")
        ps = self._patches(self._fill_with())
        for p in ps:
            p.start()
        try:
            self.assertEqual(await self.lib.heal_posters([b1]), 1)
            self.assertEqual(await self.lib.heal_posters([_brief("g1")]), 0)
        finally:
            for p in ps:
                p.stop()
        self.assertEqual(len(self.calls), 1)

    async def test_brief_with_poster_is_untouched(self):
        b = _brief("g2", poster="https://img.example/old.jpg")
        ps = self._patches(self._fill_with())
        for p in ps:
            p.start()
        try:
            n = await self.lib.heal_posters([b])
        finally:
            for p in ps:
                p.stop()
        self.assertEqual(n, 0)
        self.assertEqual(self.calls, [])
        self.assertEqual(b["poster"], "https://img.example/old.jpg")

    async def test_limit_caps_how_many_cards_are_probed(self):
        rows = [_brief(f"g{i}") for i in range(6)]
        ps = self._patches(self._fill_with())
        for p in ps:
            p.start()
        try:
            n = await self.lib.heal_posters(rows, limit=2)
        finally:
            for p in ps:
                p.stop()
        self.assertEqual(n, 2)
        self.assertEqual(sum(len(c) for c in self.calls), 2)

    async def test_unknown_source_is_skipped_silently(self):
        ps = self._patches(self._fill_with())
        ps[0] = mock.patch.object(self.lib, "_source_by_id", return_value=None)
        for p in ps:
            p.start()
        try:
            n = await self.lib.heal_posters([_brief("g3")])
        finally:
            for p in ps:
                p.stop()
        self.assertEqual(n, 0)
        self.assertEqual(self.calls, [])

    async def test_slow_source_does_not_block_page(self):
        async def _slow(source, vods, limit):
            await asyncio.sleep(1.0)
            for v in vods:
                v["vod_pic"] = "https://img.example/slow.jpg"

        b = _brief("g4")
        ps = self._patches(_slow)
        for p in ps:
            p.start()
        try:
            n = await asyncio.wait_for(
                self.lib.heal_posters([b], budget=0.05), timeout=0.5)
        finally:
            for p in ps:
                p.stop()
        self.assertEqual(n, 0)
        self.assertEqual(b["poster"], "")



class CmsPosterHealTests(unittest.IsolatedAsyncioTestCase):
    """普通 CMS 源（custom_*）没有 vod_pic 时走详情接口补封面。

    生产 catalog_dense.json 里空封面的卡片大多来自 custom_* 源（列表行不带
    vod_pic），所以 CMS 分支必须能补，不能只覆盖 drpy/多多/TVBox。
    """

    def setUp(self):
        catalog._POSTER_HEAL_TS.clear()
        self.lib = catalog.Catalog()

    async def test_cms_detail_fills_missing_poster(self):
        src = {"id": "custom_1", "name": "CMS 源", "api": "https://cms.example/api"}
        b = _brief("g9", catalog_source="custom_1", online_id="custom_1:vod9")
        calls = []

        # timeout 无默认值：heal 少传参数（生产曾因此静默 TypeError、一张都补不上）
        # 这个用例会直接失败。
        async def _detail(client, source, vod_id, timeout):
            calls.append((vod_id, timeout))
            return {"vod_id": vod_id, "vod_pic": "https://img.example/cms.jpg",
                    "vod_content": "CMS 简介"}

        with mock.patch.object(self.lib, "_source_by_id", return_value=src), \
                mock.patch.object(catalog, "_is_tvbox_source", return_value=False), \
                mock.patch.object(catalog, "_is_dduo", return_value=False), \
                mock.patch("providers.cms_detail", side_effect=_detail), \
                mock.patch.object(self.lib, "_schedule_dense_save"):
            n = await self.lib.heal_posters([b])
        self.assertEqual(n, 1)
        self.assertEqual(calls, [("vod9", 8.0)])
        self.assertEqual(b["poster"], "https://img.example/cms.jpg")
        self.assertEqual(b["overview"], "CMS 简介")

    async def test_source_without_api_is_skipped(self):
        src = {"id": "weird", "name": "无接口源"}
        b = _brief("g10", catalog_source="weird")
        with mock.patch.object(self.lib, "_source_by_id", return_value=src), \
                mock.patch.object(catalog, "_is_tvbox_source", return_value=False), \
                mock.patch.object(catalog, "_is_dduo", return_value=False), \
                mock.patch("providers.cms_detail") as cd:
            n = await self.lib.heal_posters([b])
        self.assertEqual(n, 0)
        cd.assert_not_called()


class ScheduleHealTests(unittest.IsolatedAsyncioTestCase):
    """补封面必须走后台：源站详情 1.7–7.5s，同步等待只会白慢本页。"""

    def setUp(self):
        catalog._POSTER_HEAL_TS.clear()
        catalog._HEAL_TASK = None
        self.lib = catalog.Catalog()

    async def test_no_empty_poster_schedules_nothing(self):
        self.assertFalse(self.lib.schedule_heal(
            [_brief("g5", poster="https://img.example/ok.jpg")]))
        self.assertIsNone(catalog._HEAL_TASK)

    async def test_empty_poster_heals_in_background(self):
        called = []

        async def _job(briefs, limit, budget):
            called.append((len(briefs), limit, budget))

        with mock.patch.object(self.lib, "heal_posters", side_effect=_job):
            self.assertTrue(self.lib.schedule_heal([_brief("g6")], limit=2))
            self.assertIsNotNone(catalog._HEAL_TASK)
            await catalog._HEAL_TASK
        self.assertEqual(called, [(1, 2, 25.0)])
        self.assertIsNone(catalog._HEAL_TASK)

    async def test_single_flight(self):
        gate = asyncio.Event()

        async def _job(briefs, limit, budget):
            await gate.wait()

        with mock.patch.object(self.lib, "heal_posters", side_effect=_job):
            self.assertTrue(self.lib.schedule_heal([_brief("g7")]))
            task = catalog._HEAL_TASK
            self.assertFalse(self.lib.schedule_heal([_brief("g8")]))
            gate.set()
            await task
        self.assertIsNone(catalog._HEAL_TASK)


if __name__ == "__main__":
    unittest.main()
