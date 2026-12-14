"""一级细分类目录（源自带叶子分类跨源归一）回归。

L1 细分类 / L2 资源 / L3 线路墙：细分类复用海量库 (scope,cat) 路由/翻页/权限机制，
仅粒度变细；归一保守同义词；扩展授权源绝不进聚合。
"""
import json
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "proxy"))

import catalog as catalogmod  # noqa: E402
import vlibs  # noqa: E402
import app as appmod  # noqa: E402


class FineKeyTests(unittest.TestCase):
    def test_synonyms_conservative(self):
        self.assertEqual(catalogmod.fine_key("微短剧"), "短剧")
        self.assertEqual(catalogmod.fine_key("网剧"), "短剧")
        self.assertEqual(catalogmod.fine_key("国产电视剧"), "国产剧")
        self.assertEqual(catalogmod.fine_key("美剧"), "欧美剧")
        self.assertEqual(catalogmod.fine_key("韩剧"), "韩国剧")
        self.assertEqual(catalogmod.fine_key("大陆剧"), "国产剧")
        self.assertEqual(catalogmod.fine_key("倫理片"), "伦理片")
        self.assertEqual(catalogmod.fine_key("紀錄片"), "纪录片")
        # 非明确同义保留原名，空名返回空串
        self.assertEqual(catalogmod.fine_key("动画片"), "动画片")
        self.assertEqual(catalogmod.fine_key("  "), "")
        self.assertEqual(catalogmod.fine_key(None), "")


class FineCategoriesTests(unittest.TestCase):
    def setUp(self):
        self.cat = catalogmod.catalog
        self._saved_routes = dict(self.cat._routes)
        self._saved_meta = dict(self.cat._fine_meta)

    def tearDown(self):
        self.cat._routes.clear()
        self.cat._routes.update(self._saved_routes)
        self.cat._fine_meta.clear()
        self.cat._fine_meta.update(self._saved_meta)

    def test_fine_categories_sorted_and_browse_guid(self):
        key = catalogmod.AGG_SCOPE
        self.cat._routes[self.cat._scope_key(key, "短剧")] = [
            {"source_id": "s1", "type_id": 1, "type_name": "短剧",
             "pagecount": 100}]
        self.cat._routes[self.cat._scope_key(key, "国产剧")] = [
            {"source_id": "s1", "type_id": 2, "type_name": "国产剧",
             "pagecount": 50}]
        self.cat._fine_meta = {
            "短剧": {"title": "短剧", "cat": "tv", "sources": 1},
            "国产剧": {"title": "国产剧", "cat": "tv", "sources": 1},
        }
        cats = self.cat.fine_categories()
        self.assertEqual([c["key"] for c in cats], ["短剧", "国产剧"])
        self.assertTrue(self.cat.available("短剧"))
        self.assertEqual(self.cat.fine_coarse("短剧"), "tv")
        g = appmod.fine_lib_guid("短剧")
        self.assertEqual(appmod.fine_lib_key(g), "短剧")
        self.assertIsNone(appmod.fine_lib_key("e91dd7347a49dbd874fb8a0e78ad7ad7"))
        # 权限闸门继承海量库粗类键，不新开权限面
        self.assertEqual(vlibs.key_of_guid(g),
                         vlibs.make_key(vlibs.K_CATALOG, "tv"))

    def test_catalog_card_ancestor_for_fine_key(self):
        self.cat._fine_meta = {"短剧": {"title": "短剧", "cat": "tv",
                                       "sources": 1}}
        brief = {"guid": "og-x", "title": "某剧", "remarks": "",
                 "poster": "", "year": "2026", "type_name": "短剧"}
        row = appmod._catalog_card(brief, "短剧")
        self.assertEqual(row["ancestor_guid"], appmod.fine_lib_guid("短剧"))
        self.assertEqual(row["ancestor_name"], "短剧")


if __name__ == "__main__":
    unittest.main()

class EthicsSwitchTests(unittest.TestCase):
    """伦理片一级分类：默认关；管理台开关打开才可见；硬红线任何开关恒丢。"""

    def _vods(self, title="某伦理片", type_name="伦理片", remarks=""):
        return [{"vod_id": "g1", "vod_name": title, "type_name": type_name,
                 "vod_remarks": remarks}]

    def _mapped(self, title="某伦理片", type_name="伦理片", remarks=""):
        from types import SimpleNamespace
        return SimpleNamespace(
            provider="s1", vod_id="g1", online_id="g1",
            guid="g1", title=title, type_name=type_name, remarks=remarks,
            poster="", year="2026", score=0, actor="", director="", area="",
            overview="",
            sources={"l": [SimpleNamespace(direct=True, resolve=False)]})

    def test_ethics_hidden_by_default_and_visible_when_on(self):
        cat = catalogmod.catalog
        src = {"id": "s1", "adult": False}
        route = {"source_id": "s1", "type_id": 9, "type_name": "伦理片"}
        with mock.patch.object(catalogmod, "_ethics_on",
                                        return_value=False), \
                mock.patch.object(
                    catalogmod.providers, "_map_vod",
                    return_value=self._mapped()):
            self.assertEqual(cat._briefs_from_vods(
                self._vods(), src, route, catalogmod.AGG_SCOPE, "伦理片"), [])
        with mock.patch.object(catalogmod, "_ethics_on",
                                        return_value=True), \
                mock.patch.object(
                    catalogmod.providers, "_map_vod",
                    return_value=self._mapped()):
            rows = cat._briefs_from_vods(
                self._vods(), src, route, catalogmod.AGG_SCOPE, "伦理片")
            self.assertEqual(len(rows), 1)

    def test_redline_dropped_even_when_ethics_on(self):
        cat = catalogmod.catalog
        src = {"id": "s1", "adult": False}
        route = {"source_id": "s1", "type_id": 9, "type_name": "伦理片"}
        with mock.patch.object(catalogmod, "_ethics_on",
                                        return_value=True), \
                mock.patch.object(
                    catalogmod.providers, "_map_vod",
                    return_value=self._mapped(title="换脸伦理片")):
            self.assertEqual(cat._briefs_from_vods(
                self._vods(title="换脸伦理片"), src, route,
                catalogmod.AGG_SCOPE, "伦理片"), [])

    def test_config_default_off_and_admin_toggle(self):
        import config as configmod
        self.assertIs(configmod.DEFAULTS.get("catalog_ethics_enabled"), False)
        import admin_ui
        html = admin_ui.ADMIN_HTML
        self.assertIn('id="catEthics"', html)
        self.assertIn("catalog_ethics_enabled", html)


if __name__ == "__main__":
    unittest.main()


class UserGetDataVirtualLibTests(unittest.TestCase):
    """Web 首页对每个库调 user/getData({key: 库guid})；虚拟库必须本地回 code0，
    否则官方 -6 → Web「网络异常」。真实库/未知 key 仍透传官方。"""

    def _call(self, body):
        import asyncio
        from starlette.requests import Request

        async def run():
            scope = {"type": "http", "method": "POST",
                     "path": "/v/api/v1/user/getData", "headers": [],
                     "query_string": b""}
            req = Request(scope)
            req._body = json.dumps(body).encode()
            return await appmod.user_get_data(req)
        return asyncio.run(run())

    def test_virtual_key_and_guid_answered_locally(self):
        for body in ({"key": appmod.CHART_LIB_GUIDS["movie"], "lan": "zh-CN"},
                     {"guid": appmod.CHART_LIB_GUIDS["movie"]},
                     {"key": appmod.fine_lib_guid("国产剧")},
                     {"key": appmod.CATALOG_LIB_GUIDS["movie"]}):
            resp = self._call(body)
            self.assertEqual(json.loads(resp.body)["code"], 0, body)

    def test_unknown_key_forwards_to_official(self):
        from unittest import mock
        sentinel = object()

        async def fake_fwd(request):
            return sentinel
        with mock.patch.object(appmod, "forward_upstream", fake_fwd):
            self.assertIs(self._call({"key": "some-real-local-guid"}), sentinel)
            self.assertIs(self._call({}), sentinel)


class WebFineLibsAndPureRootTests(unittest.TestCase):
    """Web 分类以虚拟库进首页（不插 Directory 卡）；App 库根纯分类目录。"""

    def setUp(self):
        self.cat = catalogmod.catalog
        self._saved_routes = dict(self.cat._routes)
        self._saved_meta = dict(self.cat._fine_meta)
        self.cat._fine_meta = {"动作片": {"title": "动作片", "cat": "movie",
                                        "sources": 1}}
        self.cat._routes[self.cat._scope_key(catalogmod.AGG_SCOPE, "动作片")] = [
            {"source_id": "s1", "type_id": 1, "type_name": "动作片",
             "pagecount": 10}]

    def tearDown(self):
        self.cat._routes.clear()
        self.cat._routes.update(self._saved_routes)
        self.cat._fine_meta.clear()
        self.cat._fine_meta.update(self._saved_meta)

    def _req(self, ua):
        from starlette.requests import Request
        scope = {"type": "http", "method": "GET", "path": "/v/api/v1/mediadb/list",
                 "headers": [(b"user-agent", ua.encode())], "query_string": b""}
        return Request(scope)

    def test_web_lib_root_shows_category_cards_inside(self):
        # 分类在库内二级目录（与 App 同形状），不进侧边栏一级库列表。
        cards = appmod._fine_category_cards(
            "movie", appmod._client_of(self._req(
                "Mozilla/5.0 (Windows NT 10.0) Chrome/158.0.0.0")),
            appmod.CATALOG_LIB_GUIDS["movie"], "海量电影")
        self.assertTrue(cards)
        self.assertTrue(all(c["type"] == "Directory" for c in cards))
        self.assertTrue(all(c["guid"] == appmod.fine_lib_guid("动作片")
                            for c in cards if c["title"] == "动作片"))
        # 与 Web 已验证可解析的资源目录卡逐字段对齐（否则 Web 首页网络异常）
        for c in cards:
            self.assertEqual(c["status"], "在线")
            self.assertEqual(c["runtime"], 0)
            self.assertTrue(c["video_guid"])
            self.assertEqual(c["parent_guid"], "")
            self.assertNotIn("posters", c)

    def test_parent_placeholder_categories_dropped_on_load(self):
        import tempfile
        saved_meta = dict(self.cat._fine_meta)
        saved_routes = dict(self.cat._routes)
        try:
            with tempfile.TemporaryDirectory() as td:
                path = os.path.join(td, "fine_meta.json")
                with open(path, "w", encoding="utf-8") as f:
                    json.dump({
                        "meta": {"综艺片": {"title": "综艺片", "cat": "variety",
                                          "sources": 2},
                                 "动作片": {"title": "动作片", "cat": "movie",
                                          "sources": 3}},
                        "routes": {
                            "__agg__:综艺片": [{"source_id": "s1",
                                             "type_id": 9,
                                             "type_name": "综艺片"}],
                            "__agg__:动作片": [{"source_id": "s1",
                                             "type_id": 1,
                                             "type_name": "动作片"}],
                        },
                    }, f, ensure_ascii=False)
                with mock.patch.dict(os.environ, {"FNM_STATE_DIR": td}):
                    self.cat._fine_meta.clear()
                    self.cat._routes.clear()
                    self.cat._load_fine_meta()
                self.assertNotIn("综艺片", self.cat._fine_meta)
                self.assertNotIn("__agg__:综艺片", self.cat._routes)
                self.assertIn("动作片", self.cat._fine_meta)
                self.assertIn("__agg__:动作片", self.cat._routes)
        finally:
            self.cat._fine_meta = saved_meta
            self.cat._routes = saved_routes

    def test_fine_meta_snapshot_roundtrip(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {"FNM_STATE_DIR": td}):
                self.cat._save_fine_meta()
                saved_meta = dict(self.cat._fine_meta)
                saved_routes = dict(self.cat._routes)
                self.cat._fine_meta.clear()
                self.cat._routes.clear()
                self.cat._load_fine_meta()
                self.assertEqual(self.cat._fine_meta, saved_meta)
                self.assertEqual(
                    self.cat._routes.get(self.cat._scope_key(
                        catalogmod.AGG_SCOPE, "动作片")),
                    saved_routes[self.cat._scope_key(
                        catalogmod.AGG_SCOPE, "动作片")])

    def test_hot_lib_root_flat_without_category_cards(self):
        """热门四库直接平铺榜单影片；影视分类目录只属于海量四库。"""
        import asyncio
        from starlette.requests import Request

        hot_guid = appmod.CHART_LIB_GUIDS["movie"]
        rows = [{"guid": "hot-1", "title": "热门片一", "type": "Movie"},
                {"guid": "hot-2", "title": "热门片二", "type": "Movie"}]
        captured = {}

        def fake_rows(body, cat):
            captured.update(body)
            return list(rows)

        async def run():
            scope = {"type": "http", "method": "POST",
                     "path": "/v/api/v1/item/list", "headers": [],
                     "query_string": b""}
            req = Request(scope)
            req._body = json.dumps({
                "parent_guid": hot_guid, "ancestor_guid": hot_guid,
                "page": 1, "page_size": 6}).encode()
            return await appmod.item_list(req)

        with mock.patch.object(appmod, "charts_enabled", lambda: True), \
                mock.patch.object(appmod, "_chart_rows_all", fake_rows), \
                mock.patch.object(appmod.chart_cache, "stale",
                                  lambda interval: False), \
                mock.patch.object(appmod, "_fine_category_cards",
                                  side_effect=AssertionError(
                                      "hot lib must not render category cards")):
            resp = asyncio.run(run())
        data = json.loads(resp.body)["data"]
        self.assertEqual([r["guid"] for r in data["list"]],
                         ["hot-1", "hot-2"])
        self.assertEqual(data["total"], 2)
        # 库根即使把 parent_guid 填成库 guid，也必须按榜单平铺而不是空列表。
        self.assertEqual(captured.get("parent_guid"), "")

    def test_root_pure_categories_both_clients(self):
        import asyncio
        cards = [{"guid": "cat-a", "title": "动作片", "type": "Directory"},
                 {"guid": "cat-b", "title": "喜剧片", "type": "Directory"}]
        brief = {"guid": "res-1", "title": "资源一", "year": 2020,
                 "type_name": "电影", "vod_pic": ""}

        async def fake_window(cat, offset, size):
            return [brief]

        async def run(ua):
            from starlette.requests import Request
            scope = {"type": "http", "method": "POST",
                     "path": "/v/api/v1/item/list",
                     "headers": [(b"user-agent", ua.encode())],
                     "query_string": b""}
            req = Request(scope)
            req._body = json.dumps({
                "parent_guid": appmod.CATALOG_LIB_GUIDS["movie"],
                "ancestor_guid": appmod.CATALOG_LIB_GUIDS["movie"],
                "page": 1, "page_size": 6}).encode()
            return await appmod.item_list(req)

        with mock.patch.object(appmod, "_fine_category_cards",
                               lambda *a, **k: list(cards)), \
                mock.patch.object(catalogmod.catalog, "get_window",
                                  fake_window), \
                mock.patch.object(catalogmod.catalog, "total", lambda c: 100), \
                mock.patch.object(catalogmod.catalog, "available",
                                  lambda c: True), \
                mock.patch.object(appmod, "catalog_enabled", lambda: True):
            app_resp = asyncio.run(run("fnOS/1.0 Android/14"))
            web_resp = asyncio.run(run("Mozilla/5.0 Chrome/158.0.0.0"))
        app_rows = json.loads(app_resp.body)["data"]["list"]
        web_rows = json.loads(web_resp.body)["data"]["list"]
        self.assertEqual([r["guid"] for r in app_rows], ["cat-a", "cat-b"])
        # 用户要求：分类在库内二级目录，Web 与 App 同形状；一级不再平铺资源。
        self.assertEqual([r["guid"] for r in web_rows], ["cat-a", "cat-b"])


class CatalogDenseSpeedTests(unittest.TestCase):
    """分类首屏提速：dense 快照冷开秒回 + 并行批翻页去重一致。"""

    def setUp(self):
        self.cat = catalogmod.catalog
        self._saved = (dict(self.cat._dense), dict(self.cat._dense_count),
                       {k: set(v) for k, v in self.cat._seen_guids.items()},
                       dict(self.cat._scanned_page))

    def tearDown(self):
        d, dc, sg, sp = self._saved
        self.cat._dense.clear(); self.cat._dense.update(d)
        self.cat._dense_count.clear(); self.cat._dense_count.update(dc)
        self.cat._seen_guids.clear(); self.cat._seen_guids.update(sg)
        self.cat._scanned_page.clear(); self.cat._scanned_page.update(sp)

    def test_dense_snapshot_roundtrip(self):
        import tempfile
        sk = self.cat._scope_key(catalogmod.AGG_SCOPE, "动作片")
        briefs = [{"guid": f"g{i}", "title": f"t{i}"} for i in range(30)]
        self.cat._dense[sk] = briefs
        self.cat._dense_count[sk] = 30
        self.cat._seen_guids[sk] = {b["guid"] for b in briefs}
        self.cat._scanned_page[sk] = 2
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {"FNM_STATE_DIR": td}):
                self.cat._save_dense()
                self.cat._dense.clear()
                self.cat._dense_count.clear()
                self.cat._seen_guids.clear()
                self.cat._scanned_page.clear()
                self.cat._load_dense()
                self.assertEqual(self.cat._dense[sk], briefs)
                self.assertEqual(self.cat._scanned_page[sk], 2)
                self.assertEqual(len(self.cat._seen_guids[sk]), 30)

    def test_parallel_extend_dedup_like_serial(self):
        import asyncio
        sk = self.cat._scope_key(catalogmod.AGG_SCOPE, "动作片")
        self.cat._dense.pop(sk, None)
        self.cat._seen_guids.pop(sk, None)
        self.cat._scanned_page.pop(sk, None)
        self.cat._routes[sk] = [{"source_id": "s1", "type_id": 1,
                                 "type_name": "动作片", "pagecount": 5}]
        pages = {1: [{"guid": "a"}, {"guid": "b"}],
                 2: [{"guid": "b"}, {"guid": "c"}],
                 3: [{"guid": "d"}], 4: [], 5: []}

        async def fake_get_page(cat, page, scope=catalogmod.AGG_SCOPE):
            return pages.get(page, [])
        with mock.patch.object(self.cat, "get_page", fake_get_page):
            n = asyncio.run(self.cat._extend_dense(
                catalogmod.AGG_SCOPE, "动作片", 4))
        self.assertEqual(n, 4)
        self.assertEqual([b["guid"] for b in self.cat._dense[sk]],
                         ["a", "b", "c", "d"])

    def test_fresh_instance_loads_snapshots(self):
        import tempfile
        # 隔离：全局 catalog 可能已从真实 state 载入 dense 快照，先清空再断言
        self.cat._dense.clear()
        self.cat._dense_count.clear()
        self.cat._scanned_page.clear()
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {"FNM_STATE_DIR": td}):
                self.cat._dense[self.cat._scope_key(
                    catalogmod.AGG_SCOPE, "动作片")] = [{"guid": "x"}]
                self.cat._fine_meta = {"动作片": {"title": "动作片",
                                                "cat": "movie", "sources": 1}}
                self.cat._routes[self.cat._scope_key(
                    catalogmod.AGG_SCOPE, "动作片")] = [
                    {"source_id": "s1", "type_id": 1, "type_name": "动作片"}]
                self.cat._save_dense()
                self.cat._save_fine_meta()
                fresh = catalogmod.Catalog()
                self.assertEqual(len(fresh._dense), 1)
                self.assertEqual(len(fresh.fine_categories()), 1)

    def test_fine_item_detail_is_directory_for_web_folder_page(self):
        import asyncio
        from starlette.requests import Request
        self.cat._fine_meta = {"动作片": {"title": "动作片", "cat": "movie",
                                        "sources": 1}}
        g = appmod.fine_lib_guid("动作片")

        async def run(ua):
            scope = {"type": "http", "method": "GET", "path": f"/v/api/v1/item/{g}",
                     "headers": [(b"user-agent", ua.encode())], "query_string": b""}
            return await appmod.item_detail(g, Request(scope))
        for ua in ("Mozilla/5.0 (Windows NT 10.0) Chrome/158.0.0.0",
                   "fnOS/1.0 Android/14"):
            resp = asyncio.run(run(ua))
            d = json.loads(resp.body)["data"]
            self.assertEqual(d["type"], "Directory")
            self.assertEqual(d["parent_guid"], appmod.CATALOG_LIB_GUIDS["movie"])
            self.assertEqual(d["can_play"], 0)

    def test_standalone_brief_local_only(self):
        sk = ("custom_x", 0, 22)
        self.cat._standalone_cache[sk] = (
            __import__("time").time(), [{"guid": "hg-1", "title": "温夜潮湿"}], 1)
        try:
            self.assertEqual(self.cat.standalone_brief("hg-1")["title"],
                             "温夜潮湿")
            self.assertIsNone(self.cat.standalone_brief("not-there"))
        finally:
            self.cat._standalone_cache.pop(sk, None)


class FineCategoryDeadBookkeepingTests(unittest.TestCase):
    """细分类「隐藏/复活」纪律：一次为空不许隐藏，重启不继承 dead。

    线上事故：源站抖动窗口里一次空首页就把全部细分类写进 dead 快照，卡片隐藏后
    再没人访问，永远等不到复活，一级目录的视频分类目录整批消失。
    """

    KEY = "动作片"

    def setUp(self):
        self.cat = catalogmod.catalog
        self._saved_routes = dict(self.cat._routes)
        self._saved_meta = dict(self.cat._fine_meta)
        self._saved_dead = set(self.cat._fine_dead)
        self._saved_dead_ts = dict(self.cat._fine_dead_ts)
        self._saved_empty = dict(self.cat._fine_empty)
        self.cat._fine_meta = {self.KEY: {"title": self.KEY, "cat": "movie",
                                         "sources": 1}}
        self.cat._routes[self.cat._scope_key(catalogmod.AGG_SCOPE, self.KEY)] = [
            {"source_id": "s1", "type_id": 1, "type_name": self.KEY,
             "pagecount": 10}]
        self.cat._fine_dead = set()
        self.cat._fine_dead_ts = {}
        self.cat._fine_empty = {}
        self.cat._fine_recheck_task = None

    def tearDown(self):
        self.cat._routes.clear()
        self.cat._routes.update(self._saved_routes)
        self.cat._fine_meta.clear()
        self.cat._fine_meta.update(self._saved_meta)
        self.cat._fine_dead = self._saved_dead
        self.cat._fine_dead_ts = self._saved_dead_ts
        self.cat._fine_empty = self._saved_empty

    def test_single_empty_page_keeps_category_visible(self):
        with mock.patch.object(self.cat, "_save_fine_meta"):
            self.cat._note_fine_result(self.KEY, [])
            self.cat._note_fine_result(self.KEY, [])
        self.assertTrue(self.cat.available(self.KEY))
        self.assertIn(self.KEY, [c["key"] for c in self.cat.fine_categories()])

    def test_three_consecutive_empty_pages_hide_category(self):
        with mock.patch.object(self.cat, "_save_fine_meta"):
            for _ in range(3):
                self.cat._note_fine_result(self.KEY, [])
        self.assertFalse(self.cat.available(self.KEY))
        self.assertNotIn(self.KEY, [c["key"] for c in self.cat.fine_categories()])

    def test_non_empty_page_revives_hidden_category(self):
        with mock.patch.object(self.cat, "_save_fine_meta"):
            for _ in range(3):
                self.cat._note_fine_result(self.KEY, [])
            self.assertFalse(self.cat.available(self.KEY))
            self.cat._note_fine_result(self.KEY, [{"guid": "x"}])
        self.assertTrue(self.cat.available(self.KEY))

    def test_all_routes_erroring_hides_category_immediately(self):
        import asyncio
        self.cat._routes[self.cat._scope_key(catalogmod.AGG_SCOPE, self.KEY)] = [
            {"source_id": "s1", "type_id": 1, "type_name": self.KEY},
            {"source_id": "s2", "type_id": 2, "type_name": self.KEY}]

        async def boom(*a, **kw):
            raise RuntimeError("engine NPE")
        with mock.patch.object(self.cat, "_source_by_id",
                               side_effect=lambda sid: {"id": sid}):
            with mock.patch.object(catalogmod, "_fetch_category_page", boom):
                with mock.patch.object(self.cat, "_save_fine_meta"):
                    out = asyncio.run(
                        self.cat._load_page(catalogmod.AGG_SCOPE, self.KEY, 1))
        self.assertEqual(out, [])
        self.assertIn(self.KEY, self.cat._fine_dead)
        self.assertFalse(self.cat.available(self.KEY))
        self.assertNotIn(self.KEY, [c["key"] for c in self.cat.fine_categories()])

    def test_deep_page_empty_does_not_hide_category(self):
        """翻到内容尽头的空页不判死：否则用户深翻会让整张分类卡消失。"""
        import asyncio

        async def empty(*a, **kw):
            return ([], 0)
        with mock.patch.object(self.cat, "_source_by_id",
                               side_effect=lambda sid: {"id": sid}):
            with mock.patch.object(catalogmod, "_fetch_category_page", empty):
                with mock.patch.object(self.cat, "_save_fine_meta"):
                    asyncio.run(self.cat._load_page(
                        catalogmod.AGG_SCOPE, self.KEY, 7))
        self.assertNotIn(self.KEY, self.cat._fine_dead)
        self.assertTrue(self.cat.available(self.KEY))

    def test_all_routes_empty_hides_category_immediately(self):
        """所有路由都返回空（源站没内容/被挡）时立刻隐藏，别让用户点进空白页。"""
        import asyncio

        async def empty(*a, **kw):
            return ([], 0)
        with mock.patch.object(self.cat, "_source_by_id",
                               side_effect=lambda sid: {"id": sid}):
            with mock.patch.object(catalogmod, "_fetch_category_page", empty):
                with mock.patch.object(self.cat, "_save_fine_meta"):
                    asyncio.run(self.cat._load_page(
                        catalogmod.AGG_SCOPE, self.KEY, 1))
        self.assertIn(self.KEY, self.cat._fine_dead)
        self.assertFalse(self.cat.available(self.KEY))
        self.assertNotIn(self.KEY, [c["key"] for c in self.cat.fine_categories()])

    def _expire_dead(self):
        import time as _time
        with mock.patch.object(self.cat, "_save_fine_meta"):
            for _ in range(3):
                self.cat._note_fine_result(self.KEY, [])
        self.cat._fine_dead_ts[self.KEY] = (
            _time.time() - self.cat._FINE_DEAD_RETRY - 1)

    def test_expired_dead_stays_hidden_until_recheck(self):
        """判死过期不等于放回目录：否则用户点进去仍是空白（卡片忽隐忽现）。"""
        self._expire_dead()
        self.assertFalse(self.cat.available(self.KEY))
        self.assertNotIn(self.KEY, [c["key"] for c in self.cat.fine_categories()])

    def test_expired_dead_recheck_revives_when_content(self):
        """后台复探拿到内容才复活并回到目录。"""
        import asyncio
        self._expire_dead()

        async def content(*a, **kw):
            return [{"guid": "x"}]

        async def run():
            with mock.patch.object(self.cat, "_load_page", content):
                self.assertEqual(self.cat.schedule_fine_recheck(2), 1)
                await self.cat._fine_recheck_task
        with mock.patch.object(self.cat, "_save_fine_meta"):
            asyncio.run(run())
        self.assertTrue(self.cat.available(self.KEY))
        self.assertIn(self.KEY, [c["key"] for c in self.cat.fine_categories()])

    def test_expired_dead_recheck_empty_rearms_window(self):
        """复探仍为空时续上判死窗口，避免每 30 分钟闪一次卡片。"""
        import asyncio
        import time as _time
        self._expire_dead()

        async def empty(*a, **kw):
            self.cat._note_fine_hard(self.KEY, "still empty")
            return []

        async def run():
            with mock.patch.object(self.cat, "_load_page", empty):
                self.assertEqual(self.cat.schedule_fine_recheck(2), 1)
                await self.cat._fine_recheck_task
        before = _time.time()
        with mock.patch.object(self.cat, "_save_fine_meta"):
            asyncio.run(run())
        self.assertFalse(self.cat.available(self.KEY))
        self.assertGreaterEqual(self.cat._fine_dead_ts[self.KEY], before)
        self.assertNotIn(self.KEY, [c["key"] for c in self.cat.fine_categories()])

    def test_persisted_dead_is_restored_within_window(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {"FNM_STATE_DIR": td}):
                with mock.patch.object(self.cat, "_save_fine_meta"):
                    for _ in range(3):
                        self.cat._note_fine_result(self.KEY, [])
                self.cat._save_fine_meta()
                self.cat._fine_dead = set()
                self.cat._fine_dead_ts = {}
                self.cat._load_fine_meta()
                self.assertIn(self.KEY, self.cat._fine_dead)
                self.assertFalse(self.cat.available(self.KEY))
                # 非空首页仍然能立刻复活
                with mock.patch.object(self.cat, "_save_fine_meta"):
                    self.cat._note_fine_result(self.KEY, [{"guid": "x"}])
                self.assertTrue(self.cat.available(self.KEY))

    def test_stale_persisted_dead_is_dropped_on_load(self):
        import json as _json
        import tempfile
        import time as _time
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "fine_meta.json")
            with mock.patch.dict(os.environ, {"FNM_STATE_DIR": td}):
                with open(path, "w", encoding="utf-8") as f:
                    _json.dump({"meta": {self.KEY: {"title": self.KEY,
                                                    "cat": "movie",
                                                    "sources": 1}},
                                "routes": {self.cat._scope_key(
                                    catalogmod.AGG_SCOPE, self.KEY): [
                                        {"source_id": "s1", "type_id": 1,
                                         "type_name": self.KEY}]},
                                "dead": [self.KEY],
                                "dead_ts": {self.KEY: _time.time() - 3 * 3600}},
                               f)
                self.cat._fine_dead = set()
                self.cat._fine_dead_ts = {}
                self.cat._load_fine_meta()
                self.assertNotIn(self.KEY, self.cat._fine_dead)
                self.assertTrue(self.cat.available(self.KEY))
