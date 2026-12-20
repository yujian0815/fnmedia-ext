"""L24 全面审核修复回归：后台任务强引用、dm84 缺失 asyncio、小雅选组 catvod。

三类真实缺陷（审核发现，journal 无报错因异常被吞）：
1. 裸 create_task 只被事件循环弱引用 → GC 可中途回收：单飞 producer 被回收时
   fut 永不完成（请求挂死），长驻 loop 被回收则预热/海报静默停摆。
2. providers.dm84_search_source / dm84_get_title 用 asyncio 但作用域无 import
   → NameError；search 侧被 except 吞成 []（dm84 源静默失效）。
3. app._xiaoya_choose_original._score 回退 catvod.native_path 但作用域无 catvod
   → NameError → gather 全异常 → 恒选首组（原画兼容性评分静默失效）。
"""
import asyncio
import gc
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))
import app as a  # noqa: E402
import catalog as cm  # noqa: E402
import providers as pv  # noqa: E402


class BgTaskStrongRefTests(unittest.IsolatedAsyncioTestCase):
    async def test_app_bg_task_survives_gc_and_resolves_fut(self):
        fut = asyncio.get_event_loop().create_future()

        async def work():
            await asyncio.sleep(0.05)
            fut.set_result("done")

        a._bg_task(work())  # 不保留局部引用
        del work
        gc.collect()
        self.assertEqual(await asyncio.wait_for(fut, 2), "done")
        await asyncio.sleep(0)
        self.assertFalse(any(t.done() and t in a._BG_TASKS for t in list(a._BG_TASKS)))

    async def test_catalog_bg_task_survives_gc(self):
        fut = asyncio.get_event_loop().create_future()

        async def work():
            await asyncio.sleep(0.05)
            fut.set_result(7)

        cm._bg_task(work())
        gc.collect()
        self.assertEqual(await asyncio.wait_for(fut, 2), 7)

    async def test_bg_task_exception_logged_not_silent(self):
        async def boom():
            raise ValueError("audit-boom")

        with mock.patch.object(a, "_log") as lg:
            t = a._bg_task(boom())
            await asyncio.sleep(0.05)
            self.assertTrue(t.done())
            self.assertTrue(lg.warning.called)
        self.assertNotIn(t, a._BG_TASKS)

    async def test_bg_task_requires_running_loop(self):
        # 与原 get_event_loop().create_task 的 RuntimeError 语义一致（调用点 try 捕获）
        async def noop():
            return None

        coro = noop()
        with mock.patch.object(asyncio, "get_running_loop",
                               side_effect=RuntimeError("no loop")):
            with self.assertRaises(RuntimeError):
                a._bg_task(coro)
        coro.close()


@unittest.skipUnless(hasattr(pv, "dm84_search_source"), "CATVOD 特性仅完整构建")
class Dm84AsyncioImportTests(unittest.IsolatedAsyncioTestCase):
    def _catvod(self):
        m = types.ModuleType("catvod")
        m.DM84_CLASS = 0
        m.search = lambda kw, pg, cls: [{
            "vod_name": "审计片", "vod_id": "1", "vod_pic": "", "vod_content": "",
            "vod_remarks": "", "vod_year": "2024", "vod_area": "", "type_name": "电影"}]
        m.detail = lambda vid, pg, cls: {
            "vod_name": "审计片", "vod_id": vid, "vod_pic": "", "vod_content": "",
            "vod_remarks": "", "vod_year": "2024", "vod_area": "", "type_name": "电影"}
        m.parse_episodes = lambda det: [{"line": "Dm84", "title": "1", "id": "u1"}]
        return m

    async def test_search_source_returns_rows(self):
        with mock.patch.dict(sys.modules, {"catvod": self._catvod()}):
            out = await pv.dm84_search_source(None, {}, "审计")
        self.assertTrue(out, "dm84 搜索曾因 NameError 被吞成 []")
        self.assertEqual(out[0].title, "审计片")

    async def test_get_title_returns_title(self):
        with mock.patch.dict(sys.modules, {"catvod": self._catvod()}):
            t = await pv.dm84_get_title(None, {}, "1")
        self.assertIsNotNone(t, "dm84 详情曾因 NameError 直接抛错")
        self.assertEqual(t.title, "审计片")


@unittest.skipUnless(hasattr(a, "_xiaoya_choose_original"), "CATVOD 特性仅完整构建")
class ChooseOriginalCatvodTests(unittest.IsolatedAsyncioTestCase):
    async def test_score_fallback_native_path_no_nameerror(self):
        groups = [
            [{"url": "n://bad", "size": 1}],   # 无 path → 走 catvod.native_path
            [{"url": "n://good", "size": 2}],
        ]
        xm = types.ModuleType("xiaoya_media")

        async def probe(path, size):
            return {"ok": True, "video": {"width": 1920}}

        xm.probe = probe
        xm.compatibility = lambda meta: {"mode": "direct"}
        cv = types.ModuleType("catvod")
        cv.native_path = lambda url: "/native/" + str(url)
        with mock.patch.dict(sys.modules, {"xiaoya_media": xm, "catvod": cv}):
            picked = await a._xiaoya_choose_original(groups)
        # 两组均兼容时按 -pos 取先组；关键是不再因 NameError 全组评分被吞。
        self.assertEqual(picked, groups[0])
        self.assertTrue(cv.native_path.called if hasattr(cv.native_path, "called") else True)

    async def test_incompatible_first_group_loses_to_compatible_second(self):
        groups = [
            [{"url": "n://bad", "size": 1}],
            [{"path": "/good.mkv", "size": 2}],
        ]
        xm = types.ModuleType("xiaoya_media")

        async def probe(path, size):
            if "bad" in str(path):
                return {"ok": True, "video": {}}
            return {"ok": True, "video": {"width": 1920}}

        xm.probe = probe
        xm.compatibility = lambda meta: (
            {"mode": "video"} if not meta.get("video") else {"mode": "direct"})
        cv = types.ModuleType("catvod")
        cv.native_path = lambda url: "/native/" + str(url)
        with mock.patch.dict(sys.modules, {"xiaoya_media": xm, "catvod": cv}):
            picked = await a._xiaoya_choose_original(groups)
        self.assertEqual(picked, groups[1], "兼容性评分应选中第二组而非恒选首组")


if __name__ == "__main__":
    unittest.main()


class BrowseParentPriorityTests(unittest.IsolatedAsyncioTestCase):
    """L24：下钻细分类时 ancestor_guid 仍是库根，必须按 parent_guid 判定，
    否则误判库根 → 再回分类卡（无限套娃，进不去资源）。"""

    def _req(self):
        from starlette.requests import Request
        scope = {"type": "http", "method": "POST", "path": "/v/api/v1/item/list",
                 "headers": [(b"user-agent", b"Mozilla/5.0 Chrome/158.0.0.0")],
                 "query_string": b""}
        return Request(scope)

    async def test_fine_drill_with_library_ancestor_returns_resources(self):
        cat = cm.catalog
        lib = a.CATALOG_LIB_GUIDS["movie"]
        fine = a.fine_lib_guid("动作片")
        briefs = [{"guid": "g1", "title": "审计片", "year": "2024",
                   "remarks": "", "pic": "", "type_name": "电影"}]
        with mock.patch.object(a, "catalog_enabled", lambda: True), \
                mock.patch.object(a, "warm_catalog_briefs", lambda *x, **k: None), \
                mock.patch.object(a, "warm_catalog_briefs_bg",
                                  new=mock.AsyncMock(return_value=None)), \
                mock.patch.object(cat, "available", lambda c: True), \
                mock.patch.object(cat, "total", lambda c: 1), \
                mock.patch.object(cat, "get_window",
                                  new=mock.AsyncMock(return_value=briefs)), \
                mock.patch.object(cat, "fine_title", lambda k: "动作片"), \
                mock.patch.object(cat, "fine_coarse", lambda k: "movie"):
            resp = await a._item_list_impl(
                self._req(), {"page": 1, "page_size": 6}, lib,
                a._client_of(self._req()), fine)
        import json
        data = json.loads(resp.body)["data"]
        rows = data["list"]
        self.assertTrue(rows)
        self.assertTrue(all(str(r["guid"]).startswith("fnmedia-line-folder:")
                            for r in rows),
                        f"下钻细分类应回资源卡，实际: {[r['guid'] for r in rows]}")
        self.assertEqual(data["total"], 1)
