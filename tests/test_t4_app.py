"""Exercise real FastAPI routes with in-process T4/official/media fixtures."""
from __future__ import annotations

import asyncio
import importlib
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import app as appmod
import config as configmod
try:  # 公开构建剥离 Guard 原生引擎，仅保留降级路径
    guard_native_engine = importlib.import_module("guard_native_engine")
    guard_native_installer = importlib.import_module("guard_native_installer")
except ModuleNotFoundError:
    guard_native_engine = None
    guard_native_installer = None
import history as histmod
import fnusers
import providers
import store as storemod
import t4_media
import t4_service
import t4_wall
import tmdb as tmdbmod

_HAS_GUARD = guard_native_engine is not None and guard_native_installer is not None


API = "http://t4.test/api/demo?token=fixture"
MEDIA_BYTES = b"\x00\x00\x00\x18ftypisom" + (bytes(range(256)) * 4)[12:]


class BytesStream(httpx.AsyncByteStream):
    def __init__(self, data):
        self.data = data

    async def __aiter__(self):
        yield self.data


class AppTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        for module, filename in [(configmod, "config"), (storemod, "titles"),
                                 (histmod, "history")]:
            item = patch.object(module, "_STATE", Path(temp.name) / (filename + ".json"))
            item.start()
            self.addCleanup(item.stop)
        self.config = configmod.Config()
        self.config.save({"sources": [], "removed_ids": [s["id"] for s in providers.DEFAULT_SOURCES]})
        self.store = storemod.Store()
        self.addCleanup(self.store.close)
        self.history = histmod.History()
        self.calls = []
        self.local_play_items = []
        self.protected = False
        self.changed = False
        self.parse = 0
        self.wrapper = "mp4"
        for module, name, value in [
            (appmod, "config", self.config), (appmod, "store", self.store),
            (appmod, "history", self.history), (storemod, "store", self.store),
            (appmod, "t4_service", t4_service.T4Service(self.store, self.config)),
            (appmod, "t4_media", t4_media.T4Media()),
            (appmod, "_schedule_routes_refresh", lambda: None),
            # 历史卡会强制富化 TMDB/豆瓣；单测关闭，避免真实网络与写安装位缓存。
            (tmdbmod, "enabled", lambda: False),
        ]:
            item = patch.object(module, name, value)
            item.start()
            self.addCleanup(item.stop)
        async def clear_aggregate_state():
            tasks = list(appmod._AGG_INFLIGHT.values())
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            appmod._AGG_INFLIGHT.clear()
            appmod._AGG_PROGRESS.clear()
            appmod._AGG_CACHE.clear()

        await clear_aggregate_state()
        self.addAsyncCleanup(clear_aggregate_state)
        appmod._search_cache.clear()
        appmod._search_inflight.clear()
        item = patch.object(appmod.vlibs, "config", self.config)
        item.start()
        self.addCleanup(item.stop)
        self.network = httpx.AsyncClient(transport=httpx.MockTransport(self.handle),
                                        follow_redirects=True)
        self.addAsyncCleanup(self.network.aclose)
        appmod.app.state.ext = self.network
        appmod.app.state.up = self.network
        self.addAsyncCleanup(appmod.t4_media.metadata.close)
        # 管理台写操作不再依赖同域登录管理员，无需替换鉴权桩。
        # Do not run lifespan: it starts production workers and config polling.
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=appmod.app),
                                        base_url="http://fnmedia.test")
        self.addAsyncCleanup(self.client.aclose)
        constructor = httpx.AsyncClient

        def network_client(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(self.handle)
            return constructor(*args, **kwargs)

        item = patch("providers.httpx.AsyncClient", side_effect=network_client)
        item.start()
        self.addCleanup(item.stop)
        await self.import_source()

    def handle(self, request):
        self.calls.append(request)
        if request.url.host == "localhost":
            if (request.method == "GET"
                    and request.url.path == "/v/api/v1/play/list"):
                return httpx.Response(200, json={
                    "code": 0, "data": list(self.local_play_items)})
            return httpx.Response(200, json={"code": 0, "data": []})
        if request.url.host == "media.test":
            if request.url.path == "/share/abc":
                return httpx.Response(
                    200,
                    text=('<html><script>var player_aaaa='
                          '{"url":"https://media.test/share-media.m3u8"};'
                          '</script></html>'),
                    headers={"Content-Type": "text/html"})
            if self.protected:
                self.assertEqual(request.headers["Cookie"], "fixture-secret")
            if request.url.path.endswith(".m3u8"):
                return httpx.Response(200, text=(
                    '#EXTM3U\n#EXT-X-VERSION:4\n#EXT-X-TARGETDURATION:6\n'
                    '#EXT-X-MAP:URI="clip.mp4",BYTERANGE="16@0"\n'
                    '#EXTINF:6,\n#EXT-X-BYTERANGE:16@16\nclip.mp4\n'
                    '#EXTINF:6,\n#EXT-X-BYTERANGE:16\nclip.mp4\n#EXT-X-ENDLIST\n'),
                    headers={"Content-Type": "application/octet-stream"})
            data = MEDIA_BYTES
            if self.wrapper == "mkv":
                data = b"\x1a\x45\xdf\xa3\x80matroska" + data[13:]
            start, end = 0, len(data) - 1
            status = 200
            if "range" in request.headers:
                span = request.headers["range"].removeprefix("bytes=").split("-")
                start, end = int(span[0]), min(int(span[1]), len(data) - 1)
                status = 206
            return httpx.Response(status, stream=BytesStream(
                b"" if request.method == "HEAD" else data[start:end + 1]),
                                  headers={"Content-Type": "video/mp4", "Content-Length": str(end - start + 1),
                                           "Accept-Ranges": "bytes",
                                           "Content-Range": f"bytes {start}-{end}/{len(data)}"})
        self.assertEqual(request.url.host, "t4.test")
        self.assertEqual(request.url.params["token"], "fixture")
        params = request.url.params
        if "wd" in params:
            return httpx.Response(200, json={"list": [
                {"vod_id": "movie-1", "vod_name": "测试剧", "type_name": "电视剧",
                 "vod_pic": "https://img.test/poster.jpg"}]})
        if "ids" in params:
            self.assertEqual(params["ids"], "movie-1")
            if hasattr(self, "detail_override"):
                return httpx.Response(200, json={"list": [self.detail_override]})
            return httpx.Response(200, json={"list": [{
                "vod_id": "movie-1", "vod_name": "测试剧", "type_name": "电视剧",
                "vod_play_from": "A$$$B",
                "vod_play_url": ("第01集$a1#第02集$a2$$$第02集$b2#第01集$b1" if not self.changed else
                                 "第02集$a2-new#第01集$a1-new$$$第01集$b1-new#第02集$b2-new")
            }]})
        if "play" in params:
            if params.get("flag") == "dytt":
                return httpx.Response(200, json={
                    "url": "https://media.test/share/abc",
                    "parse": 0, "jx": 0})
            # Plain CMS-style T4 endpoints do not implement ?play= when the
            # episode URL is already a direct media URL; return an unrelated
            # list (no play payload) so the adapter falls back to the URL.
            if str(params["play"]).startswith(("http://", "https://")):
                return httpx.Response(200, json={"list": []})
            return httpx.Response(200, json={
                "url": f"https://media.test/{params['play']}.{self.wrapper}",
                "parse": self.parse,
                "header": {"Cookie": "fixture-secret"} if self.protected else {}})
        return httpx.Response(200, json={"class": [], "list": []})

    async def import_source(self):
        response = await self.client.post("/v/api/ext/source/import-subscription",
                                          json={"text": json.dumps({"sites": [
                                              {"type": 4, "key": "demo", "name": "Test T4", "api": API},
                                              {"type": 3, "name": "Push", "api": "csp_Push"}]})})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["data"]["t4"]["candidates"], 1)

    async def search(self):
        response = await self.client.get("/v/api/v1/search/list", params={"q": "测试剧"})
        self.assertEqual(response.status_code, 200)
        rows = response.json()["data"]
        self.assertEqual(len(rows), 1)
        return rows[0]["guid"]

    async def load_episode(self):
        guid = await self.search()
        response = await self.client.get(f"/v/api/v1/item/{guid}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["data"]["type"], "TV")
        seasons = (await self.client.get(f"/v/api/v1/season/list/{guid}")).json()["data"]
        episodes = (await self.client.get(f"/v/api/v1/episode/list/{seasons[0]['guid']}")).json()["data"]
        return guid, next(e["guid"] for e in episodes if e["title"] == "第02集")

    async def test_search_detail_selection_and_public_direct(self):
        await self.search()
        self.assertFalse(any("ids" in r.url.params or "play" in r.url.params for r in self.calls))
        _, eg = await self.load_episode()
        self.assertEqual(len([r for r in self.calls if "ids" in r.url.params]), 1)
        self.assertFalse(any("play" in r.url.params for r in self.calls))
        info = (await self.client.post("/v/api/v1/play/info", json={"item_guid": eg})).json()["data"]
        stream = (await self.client.get(f"/v/api/v1/stream/list/{eg}")).json()["data"]
        self.assertEqual(len(stream["qualities"]), 2)
        self.assertFalse(any("play" in r.url.params for r in self.calls))
        response = await self.client.post("/v/api/v1/play/play", json={
            "media_guid": info["media_guid"], "bitrate": stream["qualities"][1]["bitrate"]})
        data = response.json()["data"]
        self.assertEqual(response.status_code, 200)
        self.assertEqual(data["play_link"], "https://media.test/b2.mp4")
        self.assertEqual(data["wrapper"], "MP4")
        media_calls = [r for r in self.calls if r.url.host == "media.test"]
        self.assertEqual(len(media_calls), 1)
        self.assertEqual(media_calls[0].headers["Range"], "bytes=0-4095")
        local = await self.client.get("/v/api/v1/item/official-guid")
        self.assertEqual(local.json(), {"code": 0, "data": []})

    async def test_direct_media_url_in_t4_play_id_skips_play_endpoint(self):
        self.detail_override = {
            "vod_id": "movie-1", "vod_name": "测试剧", "type_name": "电视剧",
            "vod_play_from": "sdm3u8",
            "vod_play_url": "第02集$https://media.test/direct.m3u8",
        }
        _, eg = await self.load_episode()
        info = (await self.client.post("/v/api/v1/play/info", json={"item_guid": eg})).json()["data"]
        response = await self.client.post("/v/api/v1/play/play", json={
            "media_guid": info["media_guid"]})
        data = response.json()["data"]
        self.assertEqual(response.status_code, 200)
        self.assertEqual(data["wrapper"], "HLS")
        self.assertTrue(data["play_link"].startswith("/v/media/online/"))
        # The adapter probes ?play= first but this fixture ignores it for direct
        # URLs, so playback must still fetch the original direct URL.
        self.assertTrue(any(r.url.host == "t4.test" and "play" in r.url.params
                            for r in self.calls))
        handoff = await self.client.get(data["play_link"])
        self.assertEqual(handoff.status_code, 200)
        self.assertIn("/v/media/t4-resource/", handoff.text)
        media_calls = [r for r in self.calls if r.url.host == "media.test"]
        self.assertTrue(media_calls)
        self.assertEqual(media_calls[-1].url.path, "/direct.m3u8")
        # Plain AppleCMS ?play= fallback now carries a browser UA, so the
        # segment CDN requests go through our proxy instead of raw redirects.
        self.assertTrue(all(r.headers["user-agent"].startswith("Mozilla/5.0")
                            for r in media_calls))

    async def test_t4_share_page_play_and_media_range(self):
        self.detail_override = {
            "vod_id": "movie-1", "vod_name": "测试剧", "type_name": "电视剧",
            "vod_play_from": "dytt",
            "vod_play_url": ("第01集$https://media.test/share/abc#"
                             "第02集$https://media.test/share/abc"),
        }
        _, eg = await self.load_episode()
        info = (await self.client.post("/v/api/v1/play/info",
                                       json={"item_guid": eg})).json()["data"]
        response = await self.client.post("/v/api/v1/play/play",
                                          json={"media_guid": info["media_guid"]})
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()["data"]
        self.assertEqual(data["wrapper"], "HLS")
        handoff = await self.client.get(data["play_link"])
        self.assertEqual(handoff.status_code, 200, handoff.text)
        self.assertIn("/v/media/t4-resource/", handoff.text)
        ranged = await self.client.get(
            f"/v/api/v1/media/range/{info['media_guid']}",
            headers={"Range": "bytes=0-1023"})
        self.assertEqual(ranged.status_code, 200, ranged.text[:300])
        self.assertIn("#EXTM3U", ranged.text)

    async def test_pending_t4_detail_is_answered_locally(self):
        guid = await self.search()
        pending = f"{appmod._T4_PENDING_PREFIX}{guid}:t4_missing"
        with patch.object(appmod.store, "get_title_by_guid",
                          return_value={"guid": guid, "title": "测试剧",
                                        "type": "TV", "year": "2026"}):
            response = await self.client.get(f"/v/api/v1/item/{pending}")
        self.assertEqual(response.status_code, 200)
        data = response.json()["data"]
        self.assertEqual(data["can_play"], 0)
        self.assertEqual(data["play_item_guid"], "")
        self.assertIn("探测中", data["title"])

    async def test_t4_wall_line_item_resolves_t4_episode(self):
        t4_guid = await self.search()
        detail = await self.client.get(f"/v/api/v1/item/{t4_guid}")
        self.assertEqual(detail.status_code, 200)
        source = next(s for s in self.config.enabled_sources()
                      if s.get("kind") == "t4")
        info = {"guid": t4_guid, "source_id": source["id"],
                "source_name": source.get("name") or "云霄T4"}
        t4_wall._remember("cms-1", source["id"], info)
        line = t4_wall.line_name(source["id"], info["source_name"])
        guid = appmod._line_item_guid("cms-1", line, 0)
        try:
            response = await self.client.post("/v/api/v1/play/info",
                                              json={"item_guid": guid})
            self.assertEqual(response.status_code, 200)
            data = response.json()["data"]
            self.assertEqual(data["type"], "Episode")
            mg = data["media_guid"]
            self.assertTrue(mg)
            stream = await self.client.get(f"/v/api/v1/stream/list/{guid}")
            self.assertEqual(stream.status_code, 200)
            self.assertIn("video_streams", stream.json()["data"])
            played = await self.client.post("/v/api/v1/play/play",
                                            json={"media_guid": mg})
            self.assertEqual(played.status_code, 200)
            self.assertIn("play_link", played.json()["data"])
        finally:
            t4_wall.reset()

    async def test_t4_wall_line_resolves_without_inmemory_match(self):
        t4_guid = await self.search()
        detail = await self.client.get(f"/v/api/v1/item/{t4_guid}")
        self.assertEqual(detail.status_code, 200)
        source = next(s for s in self.config.enabled_sources()
                      if s.get("kind") == "t4")
        self.store.remember_merged([{
            "guid": "cms-1", "title": "测试剧", "year": "2026",
            "type_name": "电视剧", "type": "TV", "lines": {},
        }])
        t4_wall.reset()
        line = t4_wall.line_name(source["id"], source.get("name") or "云霄T4")
        guid = appmod._line_item_guid("cms-1", line, 0)
        try:
            response = await self.client.post("/v/api/v1/play/info",
                                              json={"item_guid": guid})
            self.assertEqual(response.status_code, 200, response.text)
            stream = await self.client.get(f"/v/api/v1/stream/list/{guid}")
            self.assertEqual(stream.status_code, 200, stream.text)
        finally:
            t4_wall.reset()

    async def test_history_isolated_per_fnos_login_account(self):
        """同一在线集在两个飞牛账号下进度与继续观看列表必须完全隔离。"""
        _, eg = await self.load_episode()
        mg = storemod.ep_media_guid(eg)

        def resolve_user(request):
            token = request.headers.get("authorization", "")
            if token == "alice-token":
                return {"known": True, "guid": "alice", "name": "Alice", "is_admin": False}
            if token == "bob-token":
                return {"known": True, "guid": "bob", "name": "Bob", "is_admin": False}
            return {"known": False, "guid": "", "name": "", "is_admin": False}

        with patch.object(appmod.fnusers, "resolve", side_effect=resolve_user):
            await self.client.post("/v/api/v1/play/record", json={
                "item_guid": eg, "media_guid": mg, "ts": 120, "duration": 3600},
                headers={"Authorization": "alice-token"})
            await self.client.post("/v/api/v1/play/record", json={
                "item_guid": eg, "media_guid": mg, "ts": 480, "duration": 3600},
                headers={"Authorization": "bob-token"})
            # 再次上报不能串到另一个账号，也不会覆盖其它账号进度。
            await self.client.post("/v/api/v1/play/record", json={
                "item_guid": eg, "media_guid": mg, "ts": 180, "duration": 3600},
                headers={"Authorization": "alice-token"})
            alice_list = (await self.client.get(
                "/v/api/v1/play/list", headers={"Authorization": "alice-token"})).json()["data"]
            bob_list = (await self.client.get(
                "/v/api/v1/play/list", headers={"Authorization": "bob-token"})).json()["data"]

        self.assertEqual(self.history.get(eg, user="alice")["ts"], 180)
        self.assertEqual(self.history.get(eg, user="bob")["ts"], 480)
        self.assertEqual(len(alice_list), 1)
        self.assertEqual(len(bob_list), 1)
        self.assertEqual(alice_list[0]["ts"], 180)
        self.assertEqual(bob_list[0]["ts"], 480)
        self.assertNotEqual(alice_list[0]["ts"], bob_list[0]["ts"])
        self.assertEqual(self.history.get(eg, user="unknown"), None)

    async def test_delete_orphan_online_history_without_store_brief(self):
        """store 缓存淘汰后，注入的在线历史仍必须能从继续观看删除。

        在线卡片 item_guid 是 inject.history_item 用 brief["guid"] 自造的 32 位
        hex，不是 fnmedia-line-item:* 复合 GUID。缓存淘汰/重启后 store 查不到，
        旧逻辑会把 DELETE 转发给官方主服务，官方没有该 item，卡片永远删不掉。
        """
        orphan = "f8c599dadd950b6c1ae87250112a014d"
        snapshot = {"guid": orphan, "title": "孤儿在线片", "year": "2020",
                    "type_name": "电影", "poster": "", "lines": {}}
        self.history.record({"item_guid": orphan, "media_guid": "a" * 32,
                             "ts": 30, "duration": 3600}, snapshot=snapshot)
        self.assertIsNone(self.store.get_title_by_guid(orphan))
        listed = (await self.client.get("/v/api/v1/play/list")).json()["data"]
        self.assertEqual([row["guid"] for row in listed], [orphan])

        mark = len(self.calls)
        response = await self.client.request("DELETE", "/v/api/v1/play/record",
                                             json={"item_guid": orphan})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["data"], True)
        self.assertIsNone(self.history.get(orphan))
        self.assertEqual([c for c in self.calls[mark:] if c.method == "DELETE"], [])

        listed = (await self.client.get("/v/api/v1/play/list")).json()["data"]
        self.assertEqual(listed, [])

    async def test_delete_unknown_guid_still_forwarded_to_official(self):
        """没有本地历史的未知 GUID（本地媒体库/官方记录）仍按原逻辑转发。"""
        mark = len(self.calls)
        response = await self.client.request("DELETE", "/v/api/v1/play/record",
                                             json={"item_guid": "official-item"})
        self.assertEqual(response.status_code, 200)
        forwarded = [c for c in self.calls[mark:]
                     if c.method == "DELETE" and c.url.host == "localhost"]
        self.assertEqual(len(forwarded), 1)

    async def test_delete_orphan_history_only_current_account(self):
        """孤儿在线历史按飞牛账号隔离，删除当前账号不能误删别人的记录。"""
        orphan = "b" * 32
        snapshot = {"guid": orphan, "title": "共享在线片", "year": "2024",
                    "type_name": "电影", "poster": "", "lines": {}}
        self.history.record({"item_guid": orphan, "ts": 10, "duration": 100},
                            user="alice", snapshot=snapshot)
        self.history.record({"item_guid": orphan, "ts": 20, "duration": 100},
                            user="bob", snapshot=snapshot)

        def resolve_user(request):
            token = request.headers.get("authorization", "")
            if token == "alice-token":
                return {"known": True, "guid": "alice", "name": "Alice", "is_admin": False}
            if token == "bob-token":
                return {"known": True, "guid": "bob", "name": "Bob", "is_admin": False}
            return {"known": False, "guid": "", "name": "", "is_admin": False}

        with patch.object(appmod.fnusers, "resolve", side_effect=resolve_user):
            response = await self.client.request(
                "DELETE", "/v/api/v1/play/record", json={"item_guid": orphan},
                headers={"Authorization": "alice-token"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["data"], True)
        self.assertIsNone(self.history.get(orphan, user="alice"))
        self.assertIsNotNone(self.history.get(orphan, user="bob"))

    async def test_play_list_cache_reuses_and_follows_history_revision(self):
        """继续观看卡片应缓存；历史变更（revision 前进）后必须重建，不能吐旧进度。"""
        orphan = "c" * 32
        snapshot = {"guid": orphan, "title": "缓存验证片", "year": "2024",
                    "type_name": "电影", "poster": "", "lines": {}}
        self.history.record({"item_guid": orphan, "ts": 30, "duration": 3600},
                            user="alice", snapshot=snapshot)
        headers = {"Authorization": "alice-token",
                   "User-Agent": "1.12.2 (com.trim.media.ios; build:1122011; iOS 27.2)"}

        def resolve_user(_request):
            return {"known": True, "guid": "alice", "name": "Alice", "is_admin": False}

        with patch.object(appmod.fnusers, "resolve", side_effect=resolve_user), \
                patch.object(appmod, "_build_play_online_cards",
                             wraps=appmod._build_play_online_cards) as build:
            first = (await self.client.get("/v/api/v1/play/list",
                                           headers=headers)).json()["data"]
            second = (await self.client.get("/v/api/v1/play/list",
                                            headers=headers)).json()["data"]
            self.assertEqual(first[0]["ts"], 30)
            self.assertEqual(second[0]["ts"], 30)
            self.assertEqual(build.call_count, 1)

            # 不经过 /play/record 直接写 history（如 iOS relay / 历史继承）也必须失效。
            self.history.record({"item_guid": orphan, "ts": 90,
                                 "duration": 3600}, user="alice", snapshot=snapshot)
            third = (await self.client.get("/v/api/v1/play/list",
                                           headers=headers)).json()["data"]
            self.assertEqual(third[0]["ts"], 90)
            self.assertEqual(build.call_count, 2)

            # 别的账号写历史不应让当前账号的缓存失效（revision 按账号隔离）。
            self.history.record({"item_guid": orphan, "ts": 45,
                                 "duration": 3600}, user="bob", snapshot=snapshot)
            fourth = (await self.client.get("/v/api/v1/play/list",
                                            headers=headers)).json()["data"]
            self.assertEqual(fourth[0]["ts"], 90)
            self.assertEqual(build.call_count, 2)

            # iOS relay 等走 set_position 的写入同样必须让缓存失效并重建。
            self.history.set_position(orphan, 120, 3600, user="alice")
            fifth = (await self.client.get("/v/api/v1/play/list",
                                           headers=headers)).json()["data"]
            self.assertEqual(fifth[0]["ts"], 120)
            self.assertEqual(build.call_count, 3)

    async def test_play_record_invalidates_cache_and_refreshes_in_background(self):
        orphan = "d" * 32
        snapshot = {"guid": orphan, "title": "记录刷新片", "year": "2024",
                    "type_name": "电影", "poster": "", "lines": {}}
        self.history.record({"item_guid": orphan, "ts": 10, "duration": 3600},
                            user="alice", snapshot=snapshot)
        headers = {"Authorization": "alice-token"}

        def resolve_user(_request):
            return {"known": True, "guid": "alice", "name": "Alice", "is_admin": False}

        with patch.object(appmod.fnusers, "resolve", side_effect=resolve_user), \
                patch.object(appmod, "_schedule_play_cards_refresh",
                             wraps=appmod._schedule_play_cards_refresh) as schedule:
            listed = (await self.client.get("/v/api/v1/play/list",
                                            headers=headers)).json()["data"]
            self.assertEqual(listed[0]["ts"], 10)
            key = (id(self.history), "alice")
            self.assertIn(key, appmod._PLAY_CARDS_CACHE)

            recorded = await self.client.post(
                "/v/api/v1/play/record",
                json={"item_guid": orphan, "ts": 60, "duration": 3600},
                headers=headers)
            self.assertEqual(recorded.status_code, 200)
            # 写入口必须淘汰旧缓存并后台重建；等重建完成后再读应拿到新进度。
            schedule.assert_called_once_with("alice")
            task = appmod._PLAY_CARDS_INFLIGHT.get(key)
            if task is not None:
                await task
            listed = (await self.client.get("/v/api/v1/play/list",
                                            headers=headers)).json()["data"]
            self.assertEqual(listed[0]["ts"], 60)

    async def test_play_list_cache_normalizes_per_client_without_leaking_types(self):
        orphan = "e" * 32
        snapshot = {"guid": orphan, "title": "评分缓存片", "year": "2024",
                    "type_name": "电影", "score": "8.5", "poster": "", "lines": {}}
        self.history.record({"item_guid": orphan, "ts": 20, "duration": 3600},
                            user="alice", snapshot=snapshot)

        def resolve_user(_request):
            return {"known": True, "guid": "alice", "name": "Alice", "is_admin": False}

        ios_headers = {"Authorization": "alice-token",
                       "User-Agent": "1.12.2 (com.trim.media.ios; build:1122011; iOS 27.2)"}
        web_headers = {"Authorization": "alice-token", "User-Agent": "trimemedia-web"}
        with patch.object(appmod.fnusers, "resolve", side_effect=resolve_user), \
                patch.object(appmod, "_build_play_online_cards",
                             wraps=appmod._build_play_online_cards) as build:
            ios_rows = (await self.client.get("/v/api/v1/play/list",
                                              headers=ios_headers)).json()["data"]
            web_rows = (await self.client.get("/v/api/v1/play/list",
                                              headers=web_headers)).json()["data"]
            self.assertEqual(ios_rows[0]["guid"], orphan)
            self.assertEqual(web_rows[0]["guid"], orphan)
            self.assertIsInstance(ios_rows[0]["vote_average"], str)
            self.assertNotIsInstance(web_rows[0]["vote_average"], str)
            # 缓存存的是规整前卡片，跨端复用不应重复构建或把 iOS 的字符串评分泄给 Web。
            self.assertEqual(build.call_count, 1)

    async def test_play_list_merges_official_local_items_by_recent_play(self):
        """本地媒体历史不能全部排到在线卡片后面（刚看的本地片要能被看到）。"""
        online = "f" * 32
        snapshot = {"guid": online, "title": "在线历史片", "year": "2024",
                    "type_name": "电影", "poster": "", "lines": {}}
        self.history.record({"item_guid": online, "ts": 30,
                             "duration": 3600}, user="alice",
                            snapshot=snapshot)
        self.history._users["alice"][online]["updated_at"] = 1000.0
        self.local_play_items = [
            {"guid": "local-new", "title": "本地新片", "type": "Movie",
             "ts": 30, "duration": 3600},
            {"guid": online, "title": "重复在线片", "type": "Movie",
             "ts": 40, "duration": 3600},
            {"guid": "local-old", "title": "本地旧片", "type": "Movie",
             "ts": 40, "duration": 3600},
        ]

        def resolve_user(_request):
            return {"known": True, "guid": "alice", "name": "Alice",
                    "is_admin": False}

        with patch.object(appmod.fnusers, "resolve", side_effect=resolve_user), \
                patch.object(appmod.fnusers, "play_times",
                             return_value={"local-new": 2000.0,
                                           "local-old": 500.0}) as times:
            rows = (await self.client.get(
                "/v/api/v1/play/list",
                headers={"Authorization": "alice-token"})).json()["data"]
        self.assertEqual([r["guid"] for r in rows],
                         ["local-new", online, "local-old"])
        self.assertNotIn("_updated_at", rows[1])
        times.assert_called_once_with("alice")

    async def test_play_list_keeps_legacy_order_when_local_times_unavailable(self):
        online = "1" * 32
        snapshot = {"guid": online, "title": "在线回退片", "year": "2024",
                    "type_name": "电影", "poster": "", "lines": {}}
        self.history.record({"item_guid": online, "ts": 30,
                             "duration": 3600}, user="alice",
                            snapshot=snapshot)
        self.local_play_items = [
            {"guid": "local-a", "title": "本地 A", "type": "Movie",
             "ts": 10, "duration": 100},
            {"guid": "local-b", "title": "本地 B", "type": "Movie",
             "ts": 20, "duration": 100},
        ]

        def resolve_user(_request):
            return {"known": True, "guid": "alice", "name": "Alice",
                    "is_admin": False}

        with patch.object(appmod.fnusers, "resolve", side_effect=resolve_user), \
                patch.object(appmod.fnusers, "play_times", return_value={}):
            rows = (await self.client.get(
                "/v/api/v1/play/list",
                headers={"Authorization": "alice-token"})).json()["data"]
        self.assertEqual([r["guid"] for r in rows],
                         [online, "local-a", "local-b"])
        self.assertNotIn("_updated_at", rows[0])

    async def test_play_list_sorts_folded_show_by_latest_history_record(self):
        """同一部剧有旧集记录和更新的影片级记录时，按最新交互时间排序。"""
        show = "a" * 32
        episode = "b" * 32
        middle = "c" * 32
        ep_snapshot = {
            "guid": show, "title": "折叠时间片", "year": "2024",
            "type_name": "电视剧", "poster": "",
            "lines": {"line-a": [{"title": "第1集", "url": "x"}]},
            "_ep_index": 0, "_ep_guid": episode,
        }
        show_snapshot = {
            "guid": show, "title": "折叠时间片", "year": "2024",
            "type_name": "电视剧", "poster": "",
            "lines": {"line-a": [{"title": "第1集", "url": "x"}]},
        }
        middle_snapshot = {
            "guid": middle, "title": "中间时间片", "year": "2024",
            "type_name": "电影", "poster": "", "lines": {},
        }
        self.history.record({"item_guid": episode, "ts": 20, "duration": 100},
                            user="alice", snapshot=ep_snapshot)
        self.history.record({"item_guid": show, "ts": 50, "duration": 100},
                            user="alice", snapshot=show_snapshot)
        self.history.record({"item_guid": middle, "ts": 30, "duration": 100},
                            user="alice", snapshot=middle_snapshot)
        self.history._users["alice"][episode]["updated_at"] = 1000.0
        self.history._users["alice"][show]["updated_at"] = 3000.0
        self.history._users["alice"][middle]["updated_at"] = 2000.0

        def resolve_user(_request):
            return {"known": True, "guid": "alice", "name": "Alice",
                    "is_admin": False}

        with patch.object(appmod.fnusers, "resolve", side_effect=resolve_user), \
                patch.object(appmod.fnusers, "play_times", return_value={}):
            response = await self.client.get(
                "/v/api/v1/play/list",
                headers={"Authorization": "alice-token"})
        self.assertEqual(response.headers.get("cache-control"), "no-store")
        rows = response.json()["data"]
        # 展示的仍是集级续播点，但排序取该剧最新记录的时间，应在中间时间片前。
        self.assertEqual([r["guid"] for r in rows], [episode, middle])
        self.assertEqual(rows[0]["ts"], 20)
        self.assertEqual(rows[0]["type"], "Episode")

    async def test_app_range_header_and_first_middle_last(self):
        self.protected = True
        _, eg = await self.load_episode()
        mg = storemod.ep_media_guid(eg)
        for start, end in [(0, 15), (504, 519), (1008, 1023)]:
            with self.subTest(start=start):
                response = await self.client.get(f"/v/api/v1/media/range/{mg}",
                                                  headers={"Range": f"bytes={start}-{end}"},
                                                  follow_redirects=True)
                self.assertEqual(response.status_code, 206)
                self.assertEqual(response.headers["content-range"], f"bytes {start}-{end}/1024")
                self.assertEqual(len(response.content), 16)
                self.assertNotIn("fixture-secret", str(response.headers))
        response = await self.client.head(f"/v/api/v1/media/range/{mg}", follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"")
        self.assertEqual(response.headers["content-length"], "1024")

    async def test_history_restart_reloads_ids_and_does_not_switch_episode(self):
        _, eg = await self.load_episode()
        mg = storemod.ep_media_guid(eg)
        await self.client.post("/v/api/v1/play/record", json={
            "item_guid": eg, "media_guid": mg, "ts": 123, "duration": 3600})
        self.history.flush()
        self.store.flush()
        self.changed = True
        restored = storemod.Store()
        self.addCleanup(restored.close)
        history = histmod.History()
        with patch.object(appmod, "store", restored), patch.object(storemod, "store", restored), \
                patch.object(appmod, "history", history), \
                patch.object(appmod, "t4_service", t4_service.T4Service(restored, self.config)):
            response = await self.client.post("/v/api/v1/play/info", json={"item_guid": eg})
            self.assertEqual(response.json()["data"]["ts"], 123)
            response = await self.client.post("/v/api/v1/play/play", json={"media_guid": mg})
        self.assertEqual(response.json()["data"]["play_link"], "https://media.test/a2-new.mp4")

    async def test_explicit_unsupported_parse_and_dash(self):
        _, eg = await self.load_episode()
        mg = storemod.ep_media_guid(eg)
        self.parse = 1
        response = await self.client.post("/v/api/v1/play/play", json={"media_guid": mg})
        self.assertEqual(response.status_code, 502)
        self.assertIn("解析", response.json()["msg"])
        self.parse, self.wrapper = 0, "mpd"
        response = await self.client.post("/v/api/v1/play/play", json={"media_guid": mg})
        self.assertEqual(response.status_code, 502)
        self.assertIn("DASH", response.json()["msg"])

    async def test_t4_stream_metadata_uses_native_raw_contract(self):
        _, eg = await self.load_episode()
        menu = (await self.client.get(f"/v/api/v1/stream/list/{eg}")).json()["data"]
        self.assertEqual(menu["video_streams"][0]["wrapper"], "")
        self.assertEqual(menu["video_streams"][0]["codec_name"], "")
        self.assertFalse(any("play" in r.url.params for r in self.calls))
        mg = storemod.ep_media_guid(eg)
        for wrapper in ("mp4", "mkv"):
            self.wrapper = wrapper
            appmod.t4_service._playbacks.clear()
            response = await self.client.post("/v/api/v1/stream", json={"media_guid": mg})
            data = response.json()["data"]
            self.assertEqual(data["video_stream"]["wrapper"], wrapper.upper())
            self.assertEqual(data["video_stream"]["codec_name"], "")
            self.assertEqual(data["cloud_storage_info"]["cloud_storage_type"], 9001)
            self.assertEqual(len(data["direct_link_qualities"]), 2)
            self.assertTrue(all(not q["is_m3u8"] for q in data["direct_link_qualities"]))
            self.assertTrue(all(q["url"].startswith("http://fnmedia.test/v/media/online/")
                                for q in data["direct_link_qualities"]))
            self.assertTrue(data["file_stream"]["file_name"].endswith("." + wrapper))

    async def test_native_strm_urls_are_absolute_and_preserve_proxy_origin_and_headers(self):
        self.protected = True
        _, eg = await self.load_episode()
        mg = storemod.ep_media_guid(eg)
        profiles = ("trimemedia-web", "com.trim.tv", "Dalvik/2.1.0 Android",
                    "com.trim.media.ios")
        origins = (
            ({}, "http://fnmedia.test"),
            ({"X-Forwarded-Proto": "https", "X-Forwarded-Host": "public.test:15666"},
             "https://public.test:15666"),
            ({"X-Forwarded-Proto": "https", "Host": "public.test:15666"},
             "https://public.test:15666"),
            ({"X-Forwarded-Proto": "https, http",
              "X-Forwarded-Host": "[2001:db8::1]:15666, upstream.test"},
             "https://[2001:db8::1]:15666"),
        )
        for ua in profiles:
            for headers, origin in origins:
                with self.subTest(ua=ua, origin=origin):
                    headers = dict(headers, **{"User-Agent": ua})
                    response = await self.client.post("/v/api/v1/stream",
                        json={"media_guid": mg}, headers=headers)
                    links = response.json()["data"]["direct_link_qualities"]
                    self.assertEqual(len(links), 2)
                    for quality in links:
                        self.assertTrue(quality["url"].startswith(
                            f"{origin}/v/media/online/{mg}/t4?"))
                        self.assertNotIn("fixture-secret", quality["url"])
                        response = await self.client.get(quality["url"],
                            headers={"Range": "bytes=504-519"}, follow_redirects=True)
                        self.assertEqual(response.status_code, 206)
                        self.assertEqual(response.content, MEDIA_BYTES[504:520])
                    played = await self.client.post("/v/api/v1/play/play",
                        json={"media_guid": mg}, headers=headers)
                    # Normal play/play links are relative for App/Web/TV
                    # (only Harmony gets an absolute URL); T4 must match so
                    # iOS does not reject an absolute http:// host before
                    # issuing media/range.
                    self.assertTrue(played.json()["data"]["play_link"].startswith(
                        f"/v/media/online/{mg}/"))

    async def test_t4_hls_stream_stays_manifest_delivery(self):
        self.wrapper = "m3u8"
        _, eg = await self.load_episode()
        response = await self.client.post("/v/api/v1/stream", json={
            "media_guid": storemod.ep_media_guid(eg)})
        data = response.json()["data"]
        self.assertEqual(data["video_stream"]["wrapper"], "HLS")
        self.assertIsNone(data["cloud_storage_info"])
        self.assertNotIn("direct_link_qualities", data)
        self.assertIn(f"/v/media/online/{storemod.ep_media_guid(eg)}/t4.m3u8?session=",
                      data["play_link"])

    async def test_single_line_stream_is_ready_for_every_client_and_container(self):
        self.protected = True
        self.detail_override = {
            "vod_id": "movie-1", "vod_name": "测试剧", "type_name": "电视剧",
            "vod_play_from": "A", "vod_play_url": "第01集$a1#第02集$a2"}
        _, eg = await self.load_episode()
        mg = storemod.ep_media_guid(eg)
        metadata = {"size": 12345, "video": {
            "codec_name": "hevc", "resolution_type": "4K", "bps": 9208081},
            "audio": []}
        for wrapper in ("mp4", "mkv", "m3u8"):
            self.wrapper = wrapper
            appmod.t4_service._playbacks.clear()
            for ua in ("com.trim.media.ios", "com.trim.tv",
                       "Dalvik/2.1.0 Android", "trimemedia-web"):
                with self.subTest(wrapper=wrapper, ua=ua), patch.object(
                        appmod.t4_media.metadata, "probe", return_value=metadata):
                    response = await self.client.post("/v/api/v1/stream",
                        json={"media_guid": mg}, headers={"User-Agent": ua})
                    self.assertEqual(response.status_code, 200)
                    data = response.json()["data"]
                    self.assertEqual(len(data["qualities"]), 1)
                    quality = data["qualities"][0]
                    self.assertEqual(quality["resolution"],
                                     "原画" if wrapper == "m3u8" else "4K")
                    self.assertEqual(quality["bitrate"], data["video_stream"]["bps"])
                    self.assertTrue(quality["progressive"])
                    if wrapper != "m3u8":
                        direct = data["direct_link_qualities"][0]
                        self.assertEqual({k: direct[k] for k in quality}, quality)
                        response = await self.client.get(direct["url"],
                            headers={"Range": "bytes=0-15"}, follow_redirects=True)
                        self.assertEqual(response.status_code, 206)

    async def test_slow_optional_metadata_cannot_hold_native_stream_response(self):
        self.protected = True
        self.detail_override = {
            "vod_id": "movie-1", "vod_name": "测试剧", "type_name": "电视剧",
            "vod_play_from": "A", "vod_play_url": "第01集$a1#第02集$a2"}
        _, eg = await self.load_episode()
        mg = storemod.ep_media_guid(eg)
        unblock = asyncio.Event()

        async def slow(*_):
            await unblock.wait()
            return {}

        with patch.object(appmod, "T4_STREAM_READY_BUDGET", 0.02), \
                patch.object(appmod.t4_media.metadata, "probe",
                             new=AsyncMock(side_effect=slow)) as probe:
            with self.assertLogs("fnmedia", level="INFO") as logs:
                response = await asyncio.wait_for(self.client.post("/v/api/v1/stream",
                    json={"media_guid": mg}, headers={"User-Agent": "com.trim.media.ios"}),
                    timeout=0.5)
            data = response.json()["data"]
            self.assertEqual(data["video_stream"]["codec_name"], "")
            self.assertEqual(data["file_stream"]["size"], len(MEDIA_BYTES))
            self.assertEqual(len(data["qualities"]), 1)
            self.assertEqual(len(appmod.t4_media.metadata._pending), 1)
            self.assertTrue(any("elapsed_ms=" in row for row in logs.output))
            await self.client.post("/v/api/v1/stream", json={"media_guid": mg})
            probe.assert_awaited_once()
            response = await self.client.get(data["direct_link_qualities"][0]["url"],
                headers={"Range": "bytes=0-15"}, follow_redirects=True)
            self.assertEqual(response.status_code, 206)
            unblock.set()
            await appmod.t4_media.metadata.close()

    async def test_multiseason_first_middle_last_switch_next_and_resume_profiles(self):
        self.detail_override = {
            "vod_id": "movie-1", "vod_name": "测试剧", "type_name": "电视剧",
            "vod_play_from": "A$$$B",
            "vod_play_url": (
                "S01E03(3 GB)$a3#S01E01(1 GB)$a1#S01E02(2 GB)$a2#"
                "S02E01(1 GB)$a21#S02E02(2 GB)$a22$$$"
                "第1集$b1#第3集$b3#S02E01$b21#S02E02$b22"),
        }
        guid = await self.search()
        for ua in ("trimemedia-web", "com.trim.tv", "Dalvik/2.1.0 Android",
                   "com.trim.media.ios"):
            with self.subTest(ua=ua):
                self.client.headers["User-Agent"] = ua
                seasons = (await self.client.get(f"/v/api/v1/season/list/{guid}")).json()["data"]
                self.assertEqual([s["season_number"] for s in seasons], [1, 2])
                self.assertEqual([s["number_of_episodes"] for s in seasons], [3, 2])
                for season in seasons:
                    detail = (await self.client.get(f"/v/api/v1/item/{season['guid']}")).json()["data"]
                    self.assertEqual(detail["season_number"], season["season_number"])
                    episodes = (await self.client.get(
                        f"/v/api/v1/episode/list/{season['guid']}")).json()["data"]
                    for i, ep in enumerate(episodes):
                        self.assertEqual(ep["episode_number"], i + 1)
                        info = (await self.client.post("/v/api/v1/play/info", json={
                            "item_guid": ep["guid"]})).json()["data"]
                        self.assertEqual(info["item"]["season_number"], season["season_number"])
                        mg = info["media_guid"]
                        stream = (await self.client.get(
                            f"/v/api/v1/stream/list/{ep['guid']}")).json()["data"]
                        choices = stream.get("qualities") or [{"resolution": "A", "bitrate": 90000000}]
                        self.assertEqual(len(choices), 1 if (
                            season["season_number"] == 1 and i == 1) else 2)
                        for quality in choices:
                            body = {"media_guid": mg, "bitrate": quality["bitrate"]}
                            played = (await self.client.post("/v/api/v1/play/play", json=body)).json()
                            prefix = "a" if quality["resolution"] == "A" else "b"
                            number = str(i + 1) if season["season_number"] == 1 else f"2{i + 1}"
                            self.assertEqual(played["data"]["play_link"],
                                             f"https://media.test/{prefix}{number}.mp4")
                # Completing an episode selects its actual successor, across a season boundary.
                s1 = (await self.client.get(
                    f"/v/api/v1/episode/list/{seasons[0]['guid']}")).json()["data"]
                s2 = (await self.client.get(
                    f"/v/api/v1/episode/list/{seasons[1]['guid']}")).json()["data"]
                self.history.delete([row["item_guid"] for row in self.history.all()])
                await self.client.post("/v/api/v1/play/record", json={
                    "item_guid": s1[-1]["guid"], "ts": 990, "duration": 1000})
                info = (await self.client.post("/v/api/v1/play/info",
                                               json={"item_guid": guid})).json()["data"]
                self.assertEqual(info["guid"], s2[0]["guid"])
                self.assertEqual(info["ts"], 0)

    async def test_resume_latest_rewatched_episode_not_highest_episode_number(self):
        guid, second = await self.load_episode()
        first = self.store.tv_episode_guids(guid)[0]
        for ep, ts, updated in ((second, 300, 100), (first, 120, 200)):
            with patch("history.time.time", return_value=updated):
                await self.client.post("/v/api/v1/play/record", json={
                    "item_guid": ep, "ts": ts, "duration": 3600})
        data = (await self.client.post("/v/api/v1/play/info",
                                       json={"item_guid": guid})).json()["data"]
        self.assertEqual((data["guid"], data["ts"]), (first, 120))

    async def test_import_legacy_entry_and_source_test(self):
        response = await self.client.post("/v/api/ext/source/import-tvbox", json={
            "text": json.dumps({"sites": [{"type": 4, "name": "Other T4",
                                          "api": API + "&site=other"}]})})
        self.assertEqual(response.json()["data"]["t4"]["added"], 1)
        source = next(s for s in self.config.all_sources() if s.get("kind") == "t4")
        response = await self.client.post("/v/api/ext/source/test", json={"id": source["id"]})
        self.assertTrue(response.json()["data"]["ok"])
        self.assertFalse(any("wd" in r.url.params for r in self.calls))

    async def test_status_and_admin_entry(self):
        response = await self.client.get("/v/api/ext/status")
        self.assertEqual(response.status_code, 200)
        response = await self.client.get(
            "/v/online-admin", headers={"Accept-Encoding": "identity"})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("content-encoding",
                         {k.lower() for k in response.headers})
        # 管理页回归 v0.2.42 版本，断言其稳定包含的 TVBox 功能文字
        self.assertIn("TVBox", response.text)
        # 490KB 单文件 HTML 仅在客户端接受 gzip 时压缩返回
        response = await self.client.get(
            "/v/online-admin", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers.get("content-encoding"), "gzip")
        self.assertIn("TVBox", response.text)

    async def test_season_episode_and_play_info_retain_title_metadata_all_clients(self):
        self.detail_override = {
            "vod_id": "movie-1", "vod_name": "测试剧", "type_name": "电视剧",
            "vod_year": "2024", "vod_content": "原有简介", "vod_actor": "原有主演",
            "vod_director": "原有导演", "vod_area": "中国大陆", "vod_score": "8.5",
            "vod_play_from": "A", "vod_play_url": "第01集$a1#第02集$a2"}
        guid, eg = await self.load_episode()
        season = self.store.get_episode(eg)["season_guid"]
        for ua in ("trimemedia-web", "com.trim.tv", "Dalvik/2.1.0 Android",
                   "com.trim.media.ios"):
            self.client.headers["User-Agent"] = ua
            for item in (eg, season):
                data = (await self.client.get(f"/v/api/v1/item/{item}")).json()["data"]
                self.assertIn("原有简介", data["overview"])
                self.assertIn("原有主演", data["overview"])
                self.assertTrue(data["posters"].startswith("/v/api/v1/sys/img/online/"))
                self.assertEqual(data["vote_average"],
                                 8.5 if ua == "trimemedia-web" else "8.5")
                self.assertTrue(data["release_date"].startswith("2024"))
            info = (await self.client.post("/v/api/v1/play/info",
                                           json={"item_guid": eg})).json()["data"]
            self.assertIn("原有导演", info["item"]["overview"])
            self.assertEqual(info["item"]["tv_title"], "测试剧")
        # A sparse subsequent detail must not erase good metadata from the same ID.
        self.detail_override = {
            "vod_id": "movie-1", "vod_name": "测试剧", "vod_play_from": "A",
            "vod_play_url": "第01集$a1#第02集$a2"}
        await appmod.t4_service.ensure_detail(self.network, guid, force=True)
        self.assertEqual(self.store.get_title_by_guid(guid)["actor"], "原有主演")

    async def test_stream_exposes_exact_metadata_without_fabricating_defaults(self):
        _, eg = await self.load_episode()
        mg = storemod.ep_media_guid(eg)
        before = (await self.client.get(f"/v/api/v1/stream/list/{eg}")).json()["data"]
        self.assertEqual(before["video_streams"][0]["bit_depth"], 0)
        self.assertEqual(before["video_streams"][0]["color_range_type"], "")
        metadata = {"size": 12345678, "video": {"codec_name": "hevc", "profile": "Main",
                    "width": 3840, "height": 2024, "duration": 2860.698, "bps": 4588470},
                    "audio": [{"index": 1, "codec_name": "aac", "channels": 2}]}
        with patch.object(appmod.t4_media.metadata, "probe", return_value=metadata):
            data = (await self.client.post("/v/api/v1/stream",
                                           json={"media_guid": mg})).json()["data"]
        self.assertEqual(data["file_stream"]["size"], metadata["size"])
        self.assertEqual(data["video_stream"]["codec_name"], "hevc")
        self.assertEqual(data["video_stream"]["width"], 3840)
        self.assertEqual(data["audio_streams"][0]["codec_name"], "aac")
        # Inspection remains network/container-only; no transcoded delivery.
        self.assertEqual(data["cloud_storage_info"]["cloud_storage_type"], 9001)
        self.assertNotIn("ffmpeg", str(data))

    async def test_cms_search_and_play_regression(self):
        self.config.save({"sources": [{
            "id": "cms", "name": "Fixture CMS", "api": "https://cms.test/provide/vod/at/json",
            "enabled": True}]})
        title = providers._map_vod({
            "vod_id": "1", "vod_name": "测试电影", "type_name": "电影",
            "vod_play_from": "A", "vod_play_url": "正片$https://media.test/movie.mp4"},
            self.config.all_sources()[0])
        # 1.4.78 默认 search_line_wall=true：搜索卡先切成「文件夹 → 线路墙」形态。
        with patch.object(providers, "search_all", return_value=[title]):
            response = await self.client.get("/v/api/v1/search/list", params={"q": "测试电影"})
        card = response.json()["data"][0]
        self.assertEqual(card["type"], "Directory")
        response = await self.client.get(f"/v/api/v1/item/{card['guid']}")
        self.assertEqual(response.json()["data"]["type"], "Directory")
        # 回滚契约：关掉开关后卡片直接可播并带集数聚合，item/play 全链路照旧。
        # 缓存键含形态开关，切换立即生效、无需手动清缓存。
        self.config.save({"search_line_wall": False})
        with patch.object(providers, "search_all", return_value=[title]):
            response = await self.client.get("/v/api/v1/search/list", params={"q": "测试电影"})
        guid = response.json()["data"][0]["guid"]
        response = await self.client.get(f"/v/api/v1/item/{guid}")
        self.assertEqual(response.json()["data"]["type"], "Movie")
        response = await self.client.post("/v/api/v1/play/info", json={"item_guid": guid})
        info = response.json()["data"]
        response = await self.client.post("/v/api/v1/play/play", json={
            "media_guid": info["media_guid"]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["data"]["wrapper"], "MP4")
        self.assertIn("/direct?", response.json()["data"]["play_link"])

    async def test_chart_search_does_not_bind_lazy_t4_cards(self):
        with patch.object(providers, "search_all", return_value=[]) as search:
            briefs = await appmod._aggregate_briefs("测试剧", include_t4=False)
            # An empty CMS-only view may return immediately, but it still owns the
            # same producer; join it before the patch scope ends.
            task = appmod._AGG_INFLIGHT.get(appmod._aggregate_key("测试剧"))
            if task is not None:
                await asyncio.shield(task)
        # One producer per (query, source epoch) may serve both global search
        # and chart callers.  The chart filter applies to returned cards, not
        # to a second, differently-shaped upstream fan-out.
        self.assertTrue(any(s.get("kind") == "t4" for s in search.call_args.args[1]))
        self.assertFalse(any(b.get("type") == "t4" for b in briefs))

    async def test_all_client_profiles(self):
        for ua in ("trimemedia-web", "1.4.2 (com.trim.tv; Android 35) okHttp/4.9.0",
                   "Dalvik/2.1.0 Android", "1.12.2 (com.trim.media.ios) Flutter/3.11"):
            with self.subTest(ua=ua):
                self.client.headers["User-Agent"] = ua
                _, eg = await self.load_episode()
                response = await self.client.post("/v/api/v1/play/info", json={"item_guid": eg})
                info = response.json()["data"]
                self.assertEqual(response.status_code, 200)
                response = await self.client.post("/v/api/v1/play/play", json={
                    "media_guid": info["media_guid"]})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["data"]["wrapper"], "MP4")

    async def test_native_range_retains_each_official_line_selector(self):
        self.protected = True
        _, eg = await self.load_episode()
        mg = storemod.ep_media_guid(eg)
        link = f"/v/media/online/{mg}/t4?line=B"
        for ua in ("com.trim.tv", "Dalvik/2.1.0 Android", "com.trim.media.ios"):
            for query, headers in [
                ({"direct_link_quality_index": "1"}, {}),
                ({"bitrate": "90010001"}, {}),
                ({"playlink": link}, {}),
                ({}, {"Play-Link": link}),
                ({"line": "B"}, {}),
            ]:
                with self.subTest(ua=ua, query=query, headers=headers):
                    self.client.headers["User-Agent"] = ua
                    appmod.t4_service._playbacks.clear()
                    response = await self.client.get(
                        f"/v/api/v1/media/range/{mg}", params=query,
                        headers={"Range": "bytes=32-47", **headers},
                        follow_redirects=True)
                    self.assertEqual(response.status_code, 206)
                    self.assertEqual(response.history, [])
                    self.assertEqual(response.content, MEDIA_BYTES[32:48])
                    played = [r for r in self.calls if "play" in r.url.params][-1]
                    self.assertEqual(played.url.params["play"], "b2")
                    self.assertEqual(played.url.params["flag"], "B")

    async def test_cms_stream_aggregates_lines_and_highlights_current(self):
        """聚合线路按资源站去重且完整，当前播放线的回显码率与菜单高亮一致。"""
        target = {"online_guid": "cms-show", "kind": "episode", "index": 0,
                  "line": "lzi::lzm3u8", "title": "聚合测试"}
        raw = [
            {"line": "baofeng::bfzym3u8", "m3u8": True,
             "url": "https://b.test/1.m3u8"},
            {"line": "lzi::lzm3u8", "m3u8": True,
             "url": "https://a.test/1.m3u8"},
            {"line": "youku::ukm3u8", "m3u8": True,
             "url": "https://c.test/1.m3u8"},
            {"line": "lzi::liangzi", "m3u8": False, "resolve": True,
             "url": "https://a.test/share/1"},
        ]
        with patch.object(appmod.store, "resolve_media_guid", return_value=target), \
                patch.object(appmod.store, "target_lines", return_value=raw), \
                patch.object(appmod, "_pansou_available", return_value=False), \
                patch.object(appmod.inj, "episode_stream_list", return_value={
                    "files": [{}], "video_streams": [{}], "audio_streams": []}):
            data = (await self.client.post("/v/api/v1/stream", json={
                "media_guid": "cms-media"})).json()["data"]
            lines = [c["line"] for c in appmod._line_choices(target)]
            expected_qualities = appmod._qualities(target)
        self.assertEqual(lines, ["lzi::lzm3u8", "baofeng::bfzym3u8", "youku::ukm3u8"])
        self.assertEqual(len(data["qualities"]), 3)
        self.assertEqual({q["resolution"] for q in data["qualities"]},
                         {q["resolution"] for q in expected_qualities})
        current = next(q for q in data["qualities"]
                       if q["bitrate"] == appmod._line_bitrate(target["line"]))
        self.assertEqual(data["video_stream"]["bps"], current["bitrate"])
        self.assertEqual(data["video_stream"]["resolution_type"], current["resolution"])
        # 任意一条聚合线的哈希编码都可稳定反解，跨片不会发生高亮错位。
        for line in lines:
            self.assertEqual(appmod._line_of_bitrate(
                appmod._line_bitrate(line), lines), line)

    async def test_stream_and_play_use_same_selected_t4_line(self):
        _, eg = await self.load_episode()
        mg = storemod.ep_media_guid(eg)
        # 新编码：bitrate 按线路名稳定哈希（跨片恒定），不再依赖菜单位置序号
        target = storemod.store.resolve_media_guid(mg)
        names = [c["line"] for c in appmod._line_choices(target)]
        line_b = next(n for n in names if n.endswith("B") or n == "B") if \
            any(n.endswith("B") or n == "B" for n in names) else names[-1]
        bitrate_b = appmod._line_bitrate(line_b)
        # 哈希编码在任意菜单里都能稳定解回同一条线
        self.assertEqual(appmod._line_of_bitrate(bitrate_b, names), line_b)
        response = await self.client.post("/v/api/v1/stream", json={
            "media_guid": mg, "bitrate": bitrate_b})
        self.assertEqual(response.status_code, 200)
        played = [r for r in self.calls if "play" in r.url.params][-1]
        self.assertEqual(played.url.params["play"], "b2")
        data = response.json()["data"]
        self.assertEqual(data["video_stream"]["resolution_type"], "B")
        # 回显 bps 必须与清晰度菜单里该线路的 bitrate 一致（客户端据此正确高亮）
        menu_bps = {q["resolution"]: q["bitrate"] for q in data["qualities"]}
        self.assertEqual(data["video_stream"]["bps"], menu_bps["B"])
        response = await self.client.post("/v/api/v1/play/play", json={
            "media_guid": mg, "bitrate": bitrate_b})
        self.assertEqual(response.json()["data"]["play_link"], "https://media.test/b2.mp4")

    async def test_invalid_t4_line_does_not_silently_play_default(self):
        _, eg = await self.load_episode()
        mg = storemod.ep_media_guid(eg)
        for path, query in [
            (f"/v/api/v1/media/range/{mg}", {"direct_link_quality_index": "99"}),
            (f"/v/api/v1/media/range/{mg}", {"direct_link_quality_index": "-1"}),
            (f"/v/api/v1/media/range/{mg}", {"direct_link_quality_index": "bad"}),
            (f"/v/media/online/{mg}/t4", {"line": "missing"}),
        ]:
            with self.subTest(query=query):
                response = await self.client.get(path, params=query, follow_redirects=True)
                self.assertEqual(response.status_code, 400)
        self.assertFalse(any("play" in r.url.params for r in self.calls))

    async def test_native_range_does_not_follow_an_unowned_playlink(self):
        _, eg = await self.load_episode()
        mg = storemod.ep_media_guid(eg)
        response = await self.client.get(f"/v/api/v1/media/range/{mg}",
                                         params={"playlink": "https://unowned.test/video.mp4"},
                                         follow_redirects=False)
        self.assertNotIn("unowned.test", response.headers.get("location", ""))

    async def test_native_public_playlink_keeps_line_and_control_rpc(self):
        _, eg = await self.load_episode()
        mg = storemod.ep_media_guid(eg)
        response = await self.client.post("/v/api/v1/play/play", json={
            "media_guid": mg, "bitrate": 90010001})
        link = response.json()["data"]["play_link"]
        self.assertEqual(link, "https://media.test/b2.mp4")
        self.assertEqual(len([r for r in self.calls if r.url.host == "media.test"]), 1)
        self.calls.clear()
        response = await self.client.get(f"/v/api/v1/media/range/{mg}",
                                         params={"playlink": link})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["location"], link)
        response = await self.client.post("/v/api/v1/media/p", json={
            "playLink": link, "reqid": "fixture", "method": "checkPlayLink"})
        self.assertEqual(response.json()["data"], {"reqid": "fixture", "result": "succ"})
        response = await self.client.post("/v/api/v1/media/p", json={
            "playLink": "https://unowned.test/video.mp4", "reqid": "unknown"})
        self.assertEqual(response.json(), {"code": 0, "data": []})
        self.assertFalse(any(r.url.host == "media.test" for r in self.calls))

    async def test_t4_range_rejects_playlink_for_another_episode(self):
        _, eg = await self.load_episode()
        mg = storemod.ep_media_guid(eg)
        response = await self.client.get(f"/v/api/v1/media/range/{mg}",
                                         params={"playlink": "/v/media/online/other/t4?line=B"})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(any("play" in r.url.params for r in self.calls))

    async def test_hls_quality_rpc_switches_only_its_playback_session(self):
        self.wrapper, self.protected = "m3u8", True
        _, eg = await self.load_episode()
        mg = storemod.ep_media_guid(eg)
        first = (await self.client.post("/v/api/v1/play/play", json={
            "media_guid": mg})).json()["data"]["play_link"]
        second = (await self.client.post("/v/api/v1/play/play", json={
            "media_guid": mg})).json()["data"]["play_link"]
        self.assertNotEqual(first, second)
        response = await self.client.post("/v/api/v1/media/p", json={
            "req": "media.resetQuality", "reqid": "switch-b", "playLink": first,
            "quality": {"resolution": "B", "bitrate": 90010001}})
        self.assertEqual(response.json()["data"]["result"], "succ")
        for link, expected in ((first, "b2"), (second, "a2")):
            self.calls.clear()
            response = await self.client.get(link)
            self.assertEqual(response.status_code, 200)
            media = [r for r in self.calls if r.url.host == "media.test"][-1]
            self.assertEqual(media.url.path, f"/{expected}.m3u8")
        self.calls.clear()
        response = await self.client.get(f"/v/api/v1/media/range/{mg}",
                                         headers={"Play-Link": first},
                                         follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([r for r in self.calls if r.url.host == "media.test"][-1].url.path,
                         "/b2.m3u8")
        # Switching back uses the same menu codes after selecting B.
        response = await self.client.post("/v/api/v1/media/p", json={
            "req": "media.resetQuality", "playLink": first,
            "quality": {"resolution": "A", "bitrate": 90000000}})
        self.assertEqual(response.json()["data"]["result"], "succ")
        self.calls.clear()
        await self.client.get(first)
        self.assertEqual([r for r in self.calls if r.url.host == "media.test"][-1].url.path,
                         "/a2.m3u8")

    async def test_public_hls_session_redirects_without_proxying_media(self):
        self.wrapper = "m3u8"
        _, eg = await self.load_episode()
        response = await self.client.post("/v/api/v1/play/play", json={
            "media_guid": storemod.ep_media_guid(eg)})
        self.assertEqual(len([r for r in self.calls if r.url.host == "media.test"]), 1)
        self.calls.clear()
        response = await self.client.get(response.json()["data"]["play_link"])
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["location"], "https://media.test/a2.m3u8")
        self.assertFalse(any(r.url.host == "media.test" for r in self.calls))

    async def test_hls_session_format_change_is_not_reported_as_success(self):
        self.wrapper = "m3u8"
        _, eg = await self.load_episode()
        response = await self.client.post("/v/api/v1/play/play", json={
            "media_guid": storemod.ep_media_guid(eg)})
        link = response.json()["data"]["play_link"]
        self.wrapper = "mp4"
        response = await self.client.post("/v/api/v1/media/p", json={
            "req": "media.resetQuality", "playLink": link,
            "quality": {"resolution": "B", "bitrate": 90010001}})
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["data"]["result"], "fail")

    async def test_hls_quality_rpc_rejects_unknown_transcoding_quality(self):
        self.wrapper = "m3u8"
        _, eg = await self.load_episode()
        response = await self.client.post("/v/api/v1/play/play", json={
            "media_guid": storemod.ep_media_guid(eg)})
        link = response.json()["data"]["play_link"]
        response = await self.client.post("/v/api/v1/media/p", json={
            "req": "media.resetQuality", "playLink": link,
            "quality": {"resolution": "720p", "bitrate": 2000000}})
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["data"]["result"], "fail")

    async def test_hls_quit_reclaims_session_without_affecting_other_player(self):
        self.wrapper = "m3u8"
        _, eg = await self.load_episode()
        mg = storemod.ep_media_guid(eg)
        first = (await self.client.post("/v/api/v1/play/play", json={
            "media_guid": mg})).json()["data"]["play_link"]
        second = (await self.client.post("/v/api/v1/play/play", json={
            "media_guid": mg})).json()["data"]["play_link"]
        response = await self.client.post("/v/api/v1/media/p", json={
            "req": "media.quit", "playLink": first})
        self.assertEqual(response.json()["data"]["result"], "succ")
        self.assertEqual(len(appmod.t4_service._sessions), 1)
        response = await self.client.get(first)
        self.assertEqual(response.status_code, 410)
        response = await self.client.get(second)
        self.assertEqual(response.status_code, 302)

    async def test_access_log_names_client_without_signed_playlink(self):
        with self.assertLogs(appmod._log, level="INFO") as captured:
            await self.client.get("/v/api/v1/media/range/unknown", params={
                "playlink": "https://media.test/v.mp4?secret=private-signed-value"},
                headers={"User-Agent": "com.trim.media.ios"})
        output = "\n".join(captured.output)
        self.assertIn("client=iOS", output)
        self.assertNotIn("private-signed-value", output)
        self.assertNotIn("media.test", output)
        self.assertNotIn("private-signed-value", json.dumps(appmod.livemod.snapshot()))

    async def test_each_client_hls_byteranges_and_resume_contract(self):
        self.wrapper, self.protected = "m3u8", True
        for ua in ("trimemedia-web", "com.trim.tv", "Dalvik/2.1.0 Android",
                   "com.trim.media.ios"):
            with self.subTest(ua=ua):
                self.client.headers["User-Agent"] = ua
                guid, eg = await self.load_episode()
                mg = storemod.ep_media_guid(eg)
                info = (await self.client.post("/v/api/v1/play/info", json={
                    "item_guid": eg})).json()["data"]
                self.assertEqual(info["media_guid"], mg)
                # media/range now redirects T4 HLS to a real .m3u8 URL
                # (like normal CMS HLS), so follow the redirect here.
                head = await self.client.head(f"/v/api/v1/media/range/{mg}",
                                              follow_redirects=True)
                self.assertEqual(head.status_code, 200)
                self.assertEqual(head.headers["content-type"], "application/vnd.apple.mpegurl")
                self.assertNotIn("content-length", head.headers)
                response = await self.client.get(f"/v/api/v1/media/range/{mg}",
                                                 follow_redirects=True)
                self.assertEqual(response.status_code, 200)
                lines = response.text.splitlines()
                uris = [line for line in lines if line and not line.startswith("#")]
                self.assertEqual(uris[0], uris[1])
                for start, end in ((16, 31), (32, 47)):
                    part = await self.client.get(uris[0], headers={
                        "Range": f"bytes={start}-{end}"})
                    self.assertEqual(part.status_code, 206)
                    self.assertEqual(part.content, MEDIA_BYTES[start:end+1])
                await self.client.post("/v/api/v1/play/record", json={
                    "item_guid": eg, "media_guid": mg, "ts": 123, "duration": 3600})
                history = (await self.client.get("/v/api/v1/play/list")).json()["data"]
                self.assertEqual(history[0]["guid"], eg)
                info = (await self.client.post("/v/api/v1/play/info", json={
                    "item_guid": guid})).json()["data"]
                self.assertEqual(info["guid"], eg)
                self.assertEqual(info["ts"], 123)


    async def test_hide_and_restore_single_builtin_source(self):
        # 公开构建不含私有内置源（DEFAULT_SOURCES 为空），改用内置引导源覆盖同一路径。
        pool = list(providers.DEFAULT_SOURCES) or list(providers.BOOTSTRAP_SOURCES)
        self.assertTrue(pool, "至少应有一个内置源或引导源")
        target = dict(pool[0])
        target.update(builtin=True, enabled=True)
        others = [s["id"] for s in pool if s["id"] != target["id"]]
        self.config.save({"sources": [target], "removed_ids": others})
        r = await self.client.post("/v/api/ext/source/hide", json={"id": target["id"]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["code"], 0)
        self.assertEqual([s["id"] for s in self.config.all_sources()], [])
        self.assertIn(target["id"], self.config.get()["removed_ids"])
        r = await self.client.post("/v/api/ext/source/restore",
                                   json={"id": target["id"]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertNotIn(target["id"], self.config.get()["removed_ids"])
        self.assertIn(target["id"], [s["id"] for s in self.config.all_sources()])
        self.assertNotIn(others[0], [s["id"] for s in self.config.all_sources()])

    async def test_hide_rejects_custom_source(self):
        self.config.save({"sources": [{"id": "custom_x", "name": "自定义",
                                       "api": "https://x.example/api.php",
                                       "enabled": True, "builtin": False}],
                          "removed_ids": []})
        r = await self.client.post("/v/api/ext/source/hide", json={"id": "custom_x"})
        self.assertEqual(r.status_code, 404)
        self.assertIn("自定义源", r.json()["msg"])

    @unittest.skipUnless(_HAS_GUARD, "GUARD 特性仅完整构建")
    async def test_guard_status_reports_origin_without_subscription_secret(self):
        row = {"id": "guard-native-sub-test", "api": "guard-native://sub-test",
               "name": "测试 Guard 源", "guard_native": True, "guard_api": "csp_Test",
               "guard_subscription": True, "guard_plain": True, "enabled": True,
               "guard_subscription_url": "https://user:pw@sub.example/tv.json?token=secret",
               "guard_subscription_key": "site-secret", "xsrc": True, "builtin": False}
        self.config.save({"sources": [row],
                          "removed_ids": ["guard-native-old"]})
        r = await self.client.get("/v/api/ext/guard-native/status")
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()["data"]
        got = next(x for x in data["guard_sources"] if x["id"] == row["id"])
        self.assertEqual(got["subscription_url"], "https://sub.example/tv.json")
        self.assertTrue(got["subscription_key_set"])
        self.assertNotIn("secret", r.text)
        self.assertNotIn("pw@", r.text)
        self.assertIn("csp_Test", data["supported_apis"])
        self.assertNotIn("adapters", data)
        self.assertNotIn("hidden_adapters", data)

    @unittest.skipUnless(_HAS_GUARD, "GUARD 特性仅完整构建")
    async def test_guard_status_derives_legacy_jar_origin(self):
        sha = "a" * 64
        row = {"id": "guard-native-sub-legacy", "name": "老订阅源",
               "guard_native": True, "guard_api": "csp_Legacy",
               "guard_subscription": True, "guard_plain": True,
               "guard_jar": f"/state/guard-engine/subs/{sha}.jar",
               "enabled": True, "builtin": False}
        self.config.save({"sources": [row], "removed_ids": []})
        jar = {"sha256": sha, "name": "老订阅.jar", "exists": True,
               "path": f"/state/guard-engine/subs/{sha}.jar",
               "url": "https://user:pw@jar.example/spider.jar?token=secret"}
        with patch.object(guard_native_installer, "list_subscription_jars",
                          return_value=[jar]):
            r = await self.client.get("/v/api/ext/guard-native/status")
            self.assertEqual(r.status_code, 200, r.text)
            got = next(x for x in r.json()["data"]["guard_sources"]
                       if x["id"] == row["id"])
            self.assertEqual(got["subscription_url"], "https://jar.example/spider.jar")
            self.assertEqual(got["subscription_url_from"], "jar")
            self.assertEqual(got["jar_name"], "老订阅.jar")
            self.assertNotIn("secret", r.text)
            self.assertNotIn("pw@", r.text)
            s = await self.client.get("/v/api/ext/status")
            cfg_row = next(x for x in s.json()["config"]["sources"]
                           if x["id"] == row["id"])
            self.assertEqual(cfg_row["subscription_hint"], "https://jar.example/spider.jar")
            self.assertEqual(cfg_row["subscription_hint_from"], "jar")

    @unittest.skipUnless(_HAS_GUARD, "GUARD 特性仅完整构建")
    async def test_guard_admin_search_passes_subscription_jar_runtime(self):
        row = {"id": "guard-native-sub-hs", "name": "花生", "guard_native": True,
               "guard_api": "csp_Huashu", "guard_subscription": True,
               "guard_plain": True, "enabled": True, "builtin": False,
               "guard_jar": "/tmp/sub/huashu.jar"}
        self.config.save({"sources": [row], "removed_ids": []})
        seen = {}

        async def fake_invoke(method, **kwargs):
            seen.update(kwargs)
            return {"list": []}

        with patch.object(guard_native_engine, "invoke", side_effect=fake_invoke):
            r = await self.client.get("/v/api/ext/guard-native/search",
                                      params={"api": "csp_Huashu", "q": "测试"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["code"], 0)
        self.assertEqual(seen.get("jar"), "/tmp/sub/huashu.jar")
        self.assertTrue(seen.get("plain"))
        self.assertEqual(seen.get("key"), "测试")

    async def test_source_restore_accepts_empty_body(self):
        r = await self.client.post("/v/api/ext/source/restore")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["code"], 0)


class PlayTimesDbTests(unittest.TestCase):
    def test_play_times_reads_official_update_time(self):
        with tempfile.TemporaryDirectory() as d:
            db = Path(d) / "trimmedia.db"
            c = sqlite3.connect(db)
            c.execute("CREATE TABLE item_user_play "
                      "(item_guid TEXT, user_guid TEXT, update_time INTEGER)")
            c.executemany("INSERT INTO item_user_play VALUES (?,?,?)", [
                ("g1", "alice", 1700000000123),
                ("g2", "alice", 0),
                ("g3", "bob", 1700000000999),
            ])
            c.commit()
            c.close()
            with patch.object(fnusers, "_db_dir", return_value=d):
                self.assertEqual(fnusers.play_times("alice"),
                                 {"g1": 1700000000.123})
                self.assertEqual(fnusers.play_times("bob"),
                                 {"g3": 1700000000.999})
                self.assertEqual(fnusers.play_times(""), {})


if __name__ == "__main__":
    unittest.main()
