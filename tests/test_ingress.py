"""Public HTTPS ingress must preserve the existing virtual-library contract."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import app as appmod
import fnmedia_authx


class IngressTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.requests = []
        self.official_body = {"code": 0, "data": []}

        def official(request):
            self.requests.append(request)
            return httpx.Response(200, json=self.official_body)

        self.upstream = httpx.AsyncClient(transport=httpx.MockTransport(official))
        self.addAsyncCleanup(self.upstream.aclose)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=appmod.app),
            base_url="https://media.example.com")
        self.addAsyncCleanup(self.client.aclose)
        for name, value in (
            ("up_client", lambda request: self.upstream),
            ("charts_enabled", lambda: True),
            ("catalog_enabled", lambda: False),
            ("standalone_sources_active", lambda: []),
            # 0.2.68 之后新增的虚拟库类型（加固/小雅/T4）本用例不涉及，统一关闭，
            # 保证纯净环境下 mediadb/list 只返回热门 CHART 四库。
            ("guard_native_enabled", lambda: False),
            ("_t4_sources", lambda: []),
            ("guard_libs_active", lambda: []),
            ("_xlib_active_cats", lambda *a, **k: []),
            ("chart_cache", SimpleNamespace(items=lambda cat: [{"cover": ""}])),
        ):
            if not hasattr(appmod, name):
                continue
            item = patch.object(appmod, name, value)
            item.start()
            self.addCleanup(item.stop)

    async def test_https_and_client_profiles_keep_virtual_libraries(self):
        expected = set(appmod.CHART_LIB_GUIDS.values())
        for ua in ("trimemedia-web", "com.trim.tv", "Dalvik/2.1.0 Android",
                   "com.trim.media.ios"):
            with self.subTest(ua=ua):
                response = await self.client.get("/v/api/v1/mediadb/list", headers={
                    "User-Agent": ua, "X-Forwarded-Proto": "https",
                    "X-Forwarded-Host": "media.example.com"})
                self.assertEqual(response.status_code, 200)
                payload = response.json()
                self.assertEqual(payload["code"], 0)
                self.assertEqual({row["guid"] for row in payload["data"]}, expected)
                for row in payload["data"]:
                    # 官方媒体库条目必带 access_error；虚拟库缺键会让手机严格模型报网络异常
                    self.assertIs(row["access_error"], False)
                for guid in expected:
                    detail = await self.client.get("/v/api/v1/mdb/" + guid,
                                                   headers={"User-Agent": ua})
                    self.assertEqual(detail.json()["code"], 0)
                    self.assertEqual(detail.json()["data"]["guid"], guid)
                    self.assertIs(detail.json()["data"]["access_error"], False)
                    self.assertEqual(detail.json()["data"]["path_status"], [])

    async def test_mediadb_survives_official_invalid_sign(self):
        # 官方鉴权失败时，媒体库列表与计数都必须由插件兜底返回 code=0，
        # 否则客户端会一直重试并显示“在线媒体库加载不出片源”。
        self.official_body = {"code": 5000, "msg": "invalid sign", "data": None}
        expected = set(appmod.CHART_LIB_GUIDS.values())
        for method in ("get", "post"):
            with self.subTest(method=method, endpoint="list"):
                response = await getattr(self.client, method)(
                    "/v/api/v1/mediadb/list")
                self.assertEqual(response.status_code, 200)
                payload = response.json()
                self.assertEqual(payload["code"], 0)
                self.assertNotIn("message", payload)
                self.assertEqual({row["guid"] for row in payload["data"]}, expected)
            with self.subTest(method=method, endpoint="sum"):
                response = await getattr(self.client, method)(
                    "/v/api/v1/mediadb/sum")
                self.assertEqual(response.status_code, 200)
                payload = response.json()
                self.assertEqual(payload["code"], 0)
                self.assertEqual(payload["msg"], "")
                self.assertNotIn("message", payload)
                self.assertTrue(expected.issubset(set(payload["data"])))
                self.assertGreaterEqual(payload["data"]["total"], len(expected))

    async def test_mediadb_sum_uses_short_cache_for_official_payload(self):
        # 官方 sum 偶发 2~3s；首屏必须走短缓存，不能每次阻塞客户端。
        self.official_body = {"code": 0, "data": {"official": 1, "total": 1}}
        appmod._reset_mediadb_sum_cache()
        headers = {"Authorization": "cache-test-session"}
        totals = []
        for _ in range(3):
            response = await self.client.get("/v/api/v1/mediadb/sum",
                                             headers=headers)
            self.assertEqual(response.status_code, 200)
            payload = response.json()
            self.assertEqual(payload["code"], 0)
            self.assertEqual(payload["data"]["official"], 1)
            totals.append(payload["data"]["total"])
        # 官方只请求一次，后续命中缓存；total 不能每次重复累加。
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(len(set(totals)), 1)

    async def test_mediadb_sum_skips_hidden_libraries(self):
        # 关闭某张库后，sum 不能再上报它的计数；否则客户端按计数找卡片会落空。
        self.official_body = {"code": 0, "data": {"official": 1, "total": 1}}
        appmod._reset_mediadb_sum_cache()
        hidden = {"chart:movie"}
        with patch.object(appmod.vlibs, "is_hidden",
                          side_effect=lambda key: key in hidden):
            response = await self.client.get("/v/api/v1/mediadb/sum")
        payload = response.json()
        self.assertEqual(payload["code"], 0)
        self.assertNotIn(appmod.CHART_LIB_GUIDS["movie"], payload["data"])
        for cat in ("tv", "anime", "variety"):
            self.assertIn(appmod.CHART_LIB_GUIDS[cat], payload["data"])
        self.assertEqual(payload["data"]["total"], 4)

    async def test_lib_visibility_invalidates_sum_and_schedules_refresh(self):
        appmod._MEDIADB_SUM_CACHE["viewer"] = (1.0, {"code": 0, "data": {}})
        with patch.object(appmod.vlibs, "set_hidden") as set_hidden, \
                patch.object(appmod, "_schedule_lib_refresh") as schedule:
            response = await self.client.post(
                "/v/api/ext/lib/visibility",
                json={"key": "chart:movie", "hidden": True})
        self.assertEqual(response.json()["code"], 0)
        set_hidden.assert_called_once_with("chart:movie", True)
        schedule.assert_called_once_with("chart:movie")
        self.assertEqual(appmod._MEDIADB_SUM_CACHE, {})

    async def test_proxy_preserves_signature_path_query_and_authentication(self):
        path = "/v/api/v1/mediadb/list"
        params = {"type": "Movie", "page": 1}
        signature, query = fnmedia_authx.make_authx("GET", path, params=params)
        response = await self.client.get(path + "?" + query, headers={
            "authx": signature, "Authorization": "fixture-session",
            "X-Forwarded-Proto": "https", "Trim-Host": "media.example.com"})
        self.assertEqual(response.status_code, 200)
        forwarded = self.requests[-1]
        self.assertEqual(forwarded.url.path, path)
        self.assertEqual(forwarded.url.query.decode(), query)
        self.assertEqual(forwarded.headers["authx"], signature)
        self.assertEqual(forwarded.headers["Authorization"], "fixture-session")
        self.assertEqual(forwarded.headers["Trim-Host"], "media.example.com")


if __name__ == "__main__":
    unittest.main()
