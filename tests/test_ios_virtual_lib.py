"""iOS 真机回归（1.4.82）：热门电影「网络异常」+ 搜索无结果。

根因两条（2026-12-23 iOS 真机日志 + UDS 复现）：
1. 打开虚拟库时 App 先调 tag/list(ancestor_guid=虚拟库guid)，旧实现透传
   官方，官方不认识虚拟 guid 回错误信封，iOS 整页「网络异常」且不再发
   item/list。虚拟库/line-folder 必须本地回空筛选条。
2. iOS 与 TV 同为 Flutter 严格列表模型，旧实现把 iOS 当宽松端：榜单卡
   genres 字符串标签、status「豆瓣热榜/在线」、release_date 纯年份下发后
   整页 fromJson 失败（HTTP 200 有数据，App 显示网络异常/搜索无结果）。
   iOS 必须走与 TV 相同的严格卡片规整；Web/Android 原样不变。
"""
from __future__ import annotations

import asyncio
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import app as appmod
import client
from fastapi.responses import JSONResponse
from starlette.requests import Request

IOS_UAS = (
    "1.12.2 (com.trim.media.ios; build:1122011; iOS 27.2) Flutter/3.11.5",
    "Runner/1.12.2 (com.trim.media.ios; build:1122011; iOS 27.2) "
    "Alamofire/5.11.2",
)
HOT_MOVIE_GUID = "0b10d767319eb8cab9d99373ede48d0a"


def _tag_list_endpoint():
    for route in appmod.app.routes:
        if getattr(route, "path", "") == "/v/api/v1/tag/list":
            return route.endpoint
    raise AssertionError("tag/list route not registered")


def _request(query: str, ua: str = "") -> Request:
    headers = [(b"user-agent", ua.encode())] if ua else []
    return Request({
        "type": "http", "method": "GET", "path": "/v/api/v1/tag/list",
        "query_string": query.encode(), "headers": headers,
    })


class IosLooseCard1474Tests(unittest.TestCase):
    def test_ios_native_uas_are_loose_like_1474(self):
        for ua in IOS_UAS:
            with self.subTest(ua=ua):
                profile = client.parse_user_agent(ua)
                self.assertEqual(profile.kind, client.IOS)
                self.assertTrue(profile.is_mobile)
                self.assertFalse(profile.strict_card)

    def test_hot_chart_card_normalized_for_ios(self):
        row = {
            "guid": "fnmedia-line-folder:abc", "type": "Directory",
            "title": "以他人之名", "status": "豆瓣热榜",
            "genres": ["A24", "纪录片", "连续上榜4周"],
            "release_date": "2026", "air_date": "2026",
            "poster": "/v/api/v1/sys/img/online/x.jpg",
            "poster_width": 0, "poster_height": 0,
            "vote_average": 8.4, "can_play": 0,
            "play_item_guid": "", "play_error": "",
            "ancestor_guid": HOT_MOVIE_GUID, "ancestor_category": "Mix",
        }
        for ua in IOS_UAS:
            card = client.normalize_card(dict(row), client.parse_user_agent(ua))
            # 1.4.88 回退 1.4.74 宽松形态：仅评分回字符串，其余原样。
            self.assertEqual(card["genres"], row["genres"])
            self.assertEqual(card["poster_width"], 0)
            self.assertEqual(card["vote_average"], "8.4")
            self.assertEqual(card["status"], "豆瓣热榜")
            self.assertEqual(card["release_date"], "2026")
            self.assertEqual(card["air_date"], "2026")
            self.assertEqual(card["type"], "Directory")
            self.assertEqual(card["guid"], row["guid"])

    def test_search_card_normalized_for_ios(self):
        row = {
            "guid": "fnmedia-line-folder:def", "type": "Directory",
            "title": "【在线】庆余年 ·全46集", "status": "在线",
            "genres": [], "release_date": "2019", "air_date": "2019",
            "vote_average": 0.0, "can_play": 0,
            "play_item_guid": "", "play_error": "",
        }
        card = client.normalize_card(
            dict(row), client.parse_user_agent(IOS_UAS[0]))
        self.assertEqual(card["status"], "在线")
        self.assertEqual(card["release_date"], "2019")
        self.assertEqual(card["genres"], [])
        self.assertEqual(card["vote_average"], "0")

    def test_web_unchanged_android_loose_1474(self):
        # Web 宽松原样；Android 1.4.88 回退 1.4.74 宽松形态。
        row = {"guid": "g", "status": "在线", "release_date": "2024",
               "genres": ["剧情"]}
        web = client.parse_user_agent(
            "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) "
            "AppleWebKit/605.1.15 Safari/604.1")
        self.assertFalse(web.strict_card)
        self.assertIs(client.normalize_card(row, web), row)
        android = client.parse_user_agent(
            "Dalvik/2.1.0 (Linux; U; Android 15; V2203A)")
        self.assertFalse(android.strict_card)
        card = client.normalize_card(dict(row), android)
        self.assertEqual(card["status"], "在线")
        self.assertEqual(card["release_date"], "2024")
        self.assertEqual(card["genres"], ["剧情"])


class VirtualTagListTests(unittest.TestCase):
    def _call(self, query, ua=""):
        endpoint = _tag_list_endpoint()
        upstream = AsyncMock(return_value=JSONResponse(
            {"code": -6, "msg": "此媒体库不存在", "data": None}))
        with patch.object(appmod, "forward_upstream", upstream):
            resp = asyncio.run(endpoint(_request(query, ua)))
        return resp, upstream

    def test_virtual_library_tag_list_phone_local_empty(self):
        # 1.4.90：手机端虚拟库也必须本地回 code0 空筛选条。1.4.89 把
        # 手机端回退官方透传后，15:26 iOS 真机打开热门电影（category
        # 已是 Mix）仍在 tag/list 收到官方错误信封后整页空白、不再发
        # item/list；1.4.86 已修正 category，但 1.4.87 的透传回退把它
        # 重新打破。虚拟库一律本地空筛选，真机才会继续请求 item/list。
        for ua in (IOS_UAS[0],
                   "1.13.0 (com.trim.media; Android 15) Flutter/3.11.5"):
            resp, upstream = self._call(
                f"ancestor_guid={HOT_MOVIE_GUID}&is_favorite=0&lan=zh-CN", ua)
            upstream.assert_not_called()
            payload = json.loads(resp.body)
            self.assertEqual(payload["code"], 0)
            self.assertEqual(payload["data"]["genres"], [])
            self.assertEqual(payload["data"]["locate"], [])

    def test_virtual_library_tag_list_tv_web_local_empty(self):
        for ua in ("1.5.2 (com.trim.tv; Android 35) okHttp/4.9.0",
                   "Mozilla/5.0 AppleWebKit/605.1.15 Safari/604.1"):
            resp, upstream = self._call(
                f"ancestor_guid={HOT_MOVIE_GUID}&is_favorite=0&lan=zh-CN", ua)
            upstream.assert_not_called()
            payload = json.loads(resp.body)
            self.assertEqual(payload["code"], 0)
            self.assertEqual(payload["data"]["genres"], [])
            self.assertEqual(payload["data"]["locate"], [])

    def test_line_folder_tag_list_is_local_empty(self):
        resp, upstream = self._call(
            "parent_guid=fnmedia-line-folder%3Aabc&is_favorite=0",
            "1.13.0 (com.trim.media; Android 15) Flutter/3.11.5")
        upstream.assert_not_called()
        self.assertEqual(json.loads(resp.body)["code"], 0)

    def test_real_library_tag_list_still_forwarded(self):
        resp, upstream = self._call(
            "ancestor_guid=0123456789abcdef0123456789abcdef&is_favorite=0")
        upstream.assert_called_once()
        self.assertEqual(json.loads(resp.body)["code"], -6)


class VirtualLibraryCategoryTests(unittest.IsolatedAsyncioTestCase):
    """1.4.86：手机端虚拟库 category 呈现 Mix（真机 Mix 库可打开，Movie/TV 不发库页请求）。"""

    ROWS = [{
        "guid": "fnmedia-line-folder:abc", "type": "Directory",
        "title": "测试片", "status": "豆瓣热榜", "genres": ["A"],
        "release_date": "2026", "air_date": "2026",
        "poster": "/x.jpg", "poster_width": 0, "poster_height": 0,
        "vote_average": 8.4, "can_play": 0,
    }]

    async def _item_list(self, ua):
        with patch.object(appmod, "charts_enabled", lambda: True), \
                patch.object(appmod, "_chart_rows_all", lambda body, cat: self.ROWS), \
                patch.object(appmod.chart_cache, "stale", lambda interval: False), \
                patch.object(appmod, "_poster_warm_kick", lambda *a, **k: None):
            async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=appmod.app),
                    base_url="http://test") as client:
                resp = await client.post(
                    "/v/api/v1/item/list",
                    json={"ancestor_guid": HOT_MOVIE_GUID, "page": 1, "page_size": 22},
                    headers={"user-agent": ua})
        return resp

    async def test_mobile_virtual_library_category_is_mix(self):
        for ua in IOS_UAS + (
                "Dalvik/2.1.0 (Linux; U; Android 15; V2203A)",):
            with self.subTest(ua=ua):
                resp = await self._item_list(ua)
                self.assertEqual(resp.status_code, 200)
                data = resp.json()["data"]
                self.assertEqual(data["mdb_category"], "Mix")
                self.assertEqual(data["jump_list"], [])
                self.assertEqual(len(data["list"]), 1)

    async def test_tv_virtual_library_keeps_movie_category(self):
        resp = await self._item_list(
            "1.4.2 (com.trim.tv; build:14209; Android 35) okHttp/4.9.0")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()["data"]
        self.assertEqual(data["mdb_category"], "Movie")
        self.assertIsNone(data["jump_list"])


class VirtualLibraryOfficialSchemaTests(unittest.IsolatedAsyncioTestCase):
    """进入虚拟库时 item/mdb 缺官方必备字段会被手机严格模型整页判网络异常。

    2026-12-25 用真实签名直连官方上游对比：官方 mdb 带 access_error/path_status，
    官方 item 根节点带 is_watched；虚拟库此前均缺。补上后与官方形状对齐。
    """

    async def _get(self, path, ua=IOS_UAS[0]):
        with patch.object(appmod.chart_cache, "items", lambda cat: []):
            async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=appmod.app),
                    base_url="http://test") as client:
                return await client.get(path, headers={"user-agent": ua})

    async def test_hot_library_mdb_has_access_error_and_path_status(self):
        resp = await self._get("/v/api/v1/mdb/" + HOT_MOVIE_GUID)
        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        self.assertEqual(payload["code"], 0)
        data = payload["data"]
        self.assertIs(data["access_error"], False)
        self.assertEqual(data["path_status"], [])

    async def test_hot_library_item_root_has_is_watched(self):
        resp = await self._get("/v/api/v1/item/" + HOT_MOVIE_GUID +
                               "?guid=" + HOT_MOVIE_GUID + "&lan=zh-CN")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()["data"]
        self.assertEqual(data["type"], "MediaDB")
        self.assertEqual(data["is_watched"], 0)
        self.assertEqual(data["is_favorite"], 0)
        self.assertEqual(data["watched"], 0)
        self.assertEqual(data["season_number"], 0)

    async def test_base_item_detail_carries_is_watched(self):
        from inject import _base_item
        item = _base_item(guid="g", type="MediaDB", title="t", can_play=1)
        self.assertEqual(item["is_watched"], 0)


if __name__ == "__main__":
    unittest.main()
