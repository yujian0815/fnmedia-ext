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

    def test_web_home_injects_fine_libs(self):
        import asyncio
        from starlette.responses import JSONResponse

        async def fake_fwd(request):
            return JSONResponse({"code": 0, "data": []})
        with mock.patch.object(appmod, "forward_upstream", fake_fwd), \
                mock.patch.object(appmod, "any_virtual_lib_enabled", lambda: True), \
                mock.patch.object(appmod, "catalog_enabled", lambda: True), \
                mock.patch.object(appmod, "charts_enabled", lambda: False), \
                mock.patch.object(appmod, "standalone_sources_active", lambda: []), \
                mock.patch.object(appmod, "_t4_sources", lambda: []):
            resp = asyncio.run(appmod.mediadb_list(
                self._req("Mozilla/5.0 (Windows NT 10.0) Chrome/158.0.0.0")))
        dbs = json.loads(resp.body)["data"]
        guid = appmod.fine_lib_guid("动作片")
        hit = [d for d in dbs if d.get("guid") == guid]
        self.assertEqual(len(hit), 1)
        self.assertEqual(hit[0]["title"], "动作片")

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

    def test_app_root_pure_categories_web_keeps_resources(self):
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
        self.assertEqual([r["guid"] for r in web_rows],
                         ["fnmedia-line-folder:res-1"])
