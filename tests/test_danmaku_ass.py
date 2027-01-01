"""弹幕 → ASS 字幕轨：给飞牛官方 App（Flutter + libass）用的契约测试。

官方 App 没有弹幕组件，但播放器的 libass 能渲染 ASS。这里校验生成器、
guid 编码、play/info 注入与 /v/api/v1/subtitle/dl/ 路由，不联网、不启动组件。
"""
from __future__ import annotations

import asyncio
import json
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from starlette.requests import Request
from starlette.responses import Response

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import app as appmod  # noqa: E402
import client as clientmod  # noqa: E402
import danmaku  # noqa: E402


ITEMS = [
    {"time": 1.0, "mode": 1, "color": 0xFFFFFF, "text": "滚动一条"},
    {"time": 2.0, "mode": 5, "color": 0xFF0000, "text": "顶部红字"},
    {"time": 3.0, "mode": 4, "color": 0x00FF00, "text": "底部的"},
]


class AssGeneratorTests(unittest.TestCase):
    def test_header_and_events(self):
        text = danmaku.ass_for(ITEMS, title="庆余年 S01E01")
        self.assertIn("PlayResX: 1920", text)
        self.assertIn("PlayResY: 1080", text)
        self.assertIn("Dialogue:", text)
        self.assertEqual(text.count("Dialogue:"), 3)
        # 滚动事件：\move；顶部：\an8；底部：\an2
        self.assertIn("\\move(", text)
        self.assertIn("\\an8", text)
        self.assertIn("\\an2", text)
        # RGB 0xFF0000 → ASS 的 BGR 顺序
        self.assertIn("\\c&H000000FF&", text)
        # 标题进注释，方便人肉核对
        self.assertIn("; 庆余年 S01E01", text)

    def test_cap_and_empty(self):
        many = [{"time": i, "mode": 1, "color": 0, "text": f"d{i}"}
                for i in range(danmaku.ASS_MAX + 50)]
        text = danmaku.ass_for(many)
        self.assertEqual(text.count("Dialogue:"), danmaku.ASS_MAX)
        self.assertEqual(danmaku.ass_for([]).count("Dialogue:"), 0)

    def test_text_is_escaped(self):
        text = danmaku.ass_for([{"time": 1, "mode": 1, "color": 0, "text": "a{b}c\\d"}])
        self.assertNotIn("a{b}c", text)
        self.assertIn("a(b)c", text)


class SubGuidTests(unittest.TestCase):
    def test_roundtrip_chinese(self):
        guid = appmod._dm_sub_guid("庆余年", 2, 3)
        self.assertTrue(guid.startswith(appmod._DM_SUB_PREFIX))
        self.assertEqual(appmod._dm_sub_decode(guid), ("庆余年", 2, 3))

    def test_bad_guid(self):
        self.assertIsNone(appmod._dm_sub_decode("danmaku.!!!"))

    def test_roundtrip_episode_title(self):
        guid = appmod._dm_sub_guid("现在就出发", 4, 3, "第3期上")
        self.assertEqual(appmod._dm_sub_decode(guid),
                         ("现在就出发", 4, 3, "第3期上"))


def _req(path: str = "/v/api/v1/play/info") -> Request:
    return Request({
        "type": "http", "method": "POST", "path": path, "raw_path": path.encode(),
        "query_string": b"", "scheme": "https",
        "headers": [(b"host", b"media.example.com")],
        "server": ("media.example.com", 443), "client": ("1.2.3.4", 1234),
    })


class StampTests(unittest.IsolatedAsyncioTestCase):
    def _cfg(self):
        return {"danmaku_native_sub": True}

    async def test_stamp_sets_subtitle_fields(self):
        obj = {"code": 0, "data": {"guid": "g", "item": {
            "tv_title": "庆余年", "season_number": 2, "episode_number": 3}}}
        with patch.object(appmod.config, "peek", lambda: self._cfg()), \
             patch.object(appmod, "_client_of",
                          lambda r: type("C", (), {"kind": clientmod.IOS})()):
            self.assertTrue(appmod._dm_stamp_payload(obj, _req()))
        data = obj["data"]
        self.assertTrue(data["subtitle_guid"].startswith("danmaku."))
        # 官方 App 的字幕菜单读数组，不能只给顶层字段
        streams = data.get("subtitle_streams")
        self.assertIsInstance(streams, list)
        self.assertEqual(len(streams), 1)
        self.assertEqual(streams[0]["guid"], data["subtitle_guid"])
        self.assertEqual(streams[0]["link"], data["subtitle_link"])
        self.assertEqual(streams[0]["is_external"], 1)
        self.assertEqual(streams[0]["codec_name"], "ass")
        self.assertEqual(data["is_subtitle_external"], 1)
        self.assertTrue(data["subtitle_link"].startswith(
            "https://media.example.com/v/api/v1/subtitle/dl/danmaku."))

    async def test_stamp_uses_display_episode_title(self):
        # 综艺显示集号「第3期上」优先于播放列表内部序号 E25
        obj = {"code": 0, "data": {"guid": "line-item-g", "item": {
            "tv_title": "现在就出发", "season_number": 4, "episode_number": 25}}}
        with patch.object(appmod.config, "peek", lambda: self._cfg()), \
             patch.object(appmod, "_client_of",
                          lambda r: type("C", (), {"kind": clientmod.IOS})()), \
             patch.object(appmod, "_parse_line_item_parts",
                          lambda g: ("og-1", "ln-1", 24, 4) if g else None), \
             patch.object(appmod, "_dm_ep_title_for", lambda og, ln, idx: "第3期上"):
            self.assertTrue(appmod._dm_stamp_payload(obj, _req()))
        self.assertEqual(appmod._dm_sub_decode(obj["data"]["subtitle_guid"]),
                         ("现在就出发", 4, 3, "第3期上"))

    async def test_web_client_menu_only_not_autoselected(self):
        # 批3：Web 只挂字幕菜单轨、不设 subtitle_guid 自动选中
        # （默认走 canvas 弹幕层，避免双份弹幕）。
        obj = {"code": 0, "data": {"item": {"title": "x"}}}
        with patch.object(appmod.config, "peek", lambda: self._cfg()), \
             patch.object(appmod, "_client_of",
                          lambda r: type("C", (), {"kind": clientmod.WEB})()):
            self.assertTrue(appmod._dm_stamp_payload(obj, _req()))
        self.assertNotIn("subtitle_guid", obj["data"])
        self.assertEqual(len(obj["data"]["subtitle_streams"]), 1)

    async def test_switch_off(self):
        obj = {"code": 0, "data": {"item": {"title": "x"}}}
        with patch.object(appmod.config, "peek",
                          lambda: {"danmaku_native_sub": False}), \
             patch.object(appmod, "_client_of",
                          lambda r: type("C", (), {"kind": clientmod.IOS})()):
            self.assertFalse(appmod._dm_stamp_payload(obj, _req()))

    async def test_existing_subtitle_kept(self):
        obj = {"code": 0, "data": {"item": {"title": "x"}, "subtitle_guid": "real"}}
        with patch.object(appmod.config, "peek", lambda: self._cfg()), \
             patch.object(appmod, "_client_of",
                          lambda r: type("C", (), {"kind": clientmod.IOS})()):
            self.assertFalse(appmod._dm_stamp_payload(obj, _req()))
        self.assertEqual(obj["data"]["subtitle_guid"], "real")

    async def test_middleware_rewrites_json(self):
        obj = {"code": 0, "data": {"item": {"tv_title": "庆余年",
                                            "season_number": 1, "episode_number": 1}}}

        async def call_next(_request):
            return Response(content=json.dumps(obj, ensure_ascii=False),
                            media_type="application/json")

        req = _req()
        with patch.object(appmod, "_dm_sub_on", lambda: True), \
             patch.object(appmod.config, "peek", lambda: self._cfg()), \
             patch.object(appmod, "_client_of",
                          lambda r: type("C", (), {"kind": clientmod.ANDROID})()):
            resp = await appmod._dm_subtitle_mw(req, call_next)
        body = json.loads(await _read(resp))
        self.assertTrue(body["data"]["subtitle_guid"].startswith("danmaku."))
        self.assertEqual(int(resp.headers["content-length"]), len(await _read(resp)))


async def _read(resp) -> bytes:
    if getattr(resp, "body_iterator", None) is None:
        return bytes(getattr(resp, "body", b"") or b"")
    chunks = []
    async for c in resp.body_iterator:
        chunks.append(c if isinstance(c, bytes) else c.encode())
    return b"".join(chunks)


class StreamStampTests(unittest.IsolatedAsyncioTestCase):
    """stream 响应也要挂字幕：官方 App 的字幕菜单读的就是它。"""

    def _cfg(self):
        return {"danmaku_native_sub": True}

    async def test_stamp_from_media_guid_hint(self):
        obj = {"code": 0, "data": {"file_stream": {"path": "/x.m3u8"},
                                   "subtitle_streams": []}}
        target = {"kind": "episode", "online_guid": "og-1", "index": 3, "season": 2}
        with patch.object(appmod.config, "peek", lambda: self._cfg()), \
             patch.object(appmod, "_client_of",
                          lambda r: type("C", (), {"kind": clientmod.ANDROID})()), \
             patch.object(appmod, "_fixed_media_target", lambda mg: target), \
             patch.object(appmod.store, "get_title_by_guid",
                          lambda g: {"title": "某剧", "season": 2}):
            self.assertTrue(appmod._dm_stamp_payload(obj, _req("/v/api/v1/stream"),
                                                     "media-guid"))
        guid = obj["data"]["subtitle_guid"]
        self.assertEqual(appmod._dm_sub_decode(guid), ("某剧", 2, 4))

    async def test_stamp_movie_hint_has_no_episode(self):
        obj = {"code": 0, "data": {"subtitle_streams": []}}
        target = {"kind": "movie", "online_guid": "og-2", "index": 0, "season": 0}
        with patch.object(appmod.config, "peek", lambda: self._cfg()), \
             patch.object(appmod, "_client_of",
                          lambda r: type("C", (), {"kind": clientmod.ANDROID})()), \
             patch.object(appmod, "_fixed_media_target", lambda mg: target), \
             patch.object(appmod.store, "get_title_by_guid",
                          lambda g: {"title": "某电影"}):
            self.assertTrue(appmod._dm_stamp_payload(obj, _req("/v/api/v1/stream"),
                                                     "media-guid"))
        self.assertEqual(appmod._dm_sub_decode(obj["data"]["subtitle_guid"]),
                         ("某电影", 0, 0))

    async def test_unknown_media_guid_is_not_stamped(self):
        obj = {"code": 0, "data": {"subtitle_streams": []}}
        with patch.object(appmod.config, "peek", lambda: self._cfg()), \
             patch.object(appmod, "_client_of",
                          lambda r: type("C", (), {"kind": clientmod.ANDROID})()), \
             patch.object(appmod, "_fixed_media_target", lambda mg: None), \
             patch.object(appmod.store, "resolve_media_guid", lambda mg: None):
            self.assertFalse(appmod._dm_stamp_payload(obj, _req("/v/api/v1/stream"),
                                                      "unknown"))
        self.assertNotIn("subtitle_guid", obj["data"])

    async def test_middleware_reads_stream_body(self):
        obj = {"code": 0, "data": {"subtitle_streams": [],
                                   "file_stream": {"path": "/x.m3u8"}}}
        seen = {}

        async def call_next(_request):
            return Response(content=json.dumps(obj, ensure_ascii=False),
                            media_type="application/json")

        req = _req("/v/api/v1/stream")
        req._body = json.dumps({"media_guid": "mg-9"}).encode()

        def fake_target(mg):
            seen["mg"] = mg
            return {"kind": "episode", "online_guid": "og-9", "index": 0, "season": 1}

        with patch.object(appmod, "_dm_sub_on", lambda: True), \
             patch.object(appmod.config, "peek", lambda: self._cfg()), \
             patch.object(appmod, "_client_of",
                          lambda r: type("C", (), {"kind": clientmod.ANDROID})()), \
             patch.object(appmod, "_fixed_media_target", fake_target), \
             patch.object(appmod.store, "get_title_by_guid",
                          lambda g: {"title": "流测试", "season": 1}):
            resp = await appmod._dm_subtitle_mw(req, call_next)
        body = json.loads(await _read(resp))
        self.assertEqual(seen.get("mg"), "mg-9")
        self.assertEqual(int(resp.headers["content-length"]), len(await _read(resp)))
        self.assertEqual(appmod._dm_sub_decode(body["data"]["subtitle_guid"]),
                         ("流测试", 1, 1))


class AssCacheTests(unittest.IsolatedAsyncioTestCase):
    async def test_second_call_hits_disk_cache(self):
        import tempfile
        calls = {"n": 0}

        async def fake_for_title(title, season, episode):
            calls["n"] += 1
            return {"items": [{"time": 1, "mode": 1, "color": 0xFFFFFF,
                               "text": "缓存弹幕"}], "matched": True, "count": 1,
                    "episode_id": 1}

        with tempfile.TemporaryDirectory() as td:
            cache = Path(td) / "x.ass"
            with patch.object(appmod, "danmaku") as dm, \
                 patch.object(appmod, "_dm_ass_cache_path", lambda t, s, e, o=0: cache):
                dm.for_title = fake_for_title
                dm.ass_for = danmaku.ass_for
                first = await appmod._dm_ass_response("某剧", 1, 1)
                second = await appmod._dm_ass_response("某剧", 1, 1)
        self.assertEqual(calls["n"], 1)               # 第二次没再打组件
        self.assertIn(b"Dialogue:", await _read(first))
        self.assertIn(b"Dialogue:", await _read(second))

    async def test_empty_result_is_not_cached(self):
        import tempfile

        async def fake_for_title(title, season, episode):
            return {"items": [], "matched": False, "count": 0, "episode_id": None}

        with tempfile.TemporaryDirectory() as td:
            cache = Path(td) / "y.ass"
            with patch.object(appmod, "danmaku") as dm, \
                 patch.object(appmod, "_dm_ass_cache_path", lambda t, s, e, o=0: cache):
                dm.for_title = fake_for_title
                dm.ass_for = danmaku.ass_for
                await appmod._dm_ass_response("空剧", 1, 1)
            self.assertFalse(cache.exists())


class AssRouteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=appmod.app),
            base_url="http://media.example.com")
        self.addAsyncCleanup(self.client.aclose)

    async def test_subtitle_dl_generates_ass(self):
        guid = appmod._dm_sub_guid("庆余年", 1, 2)

        async def fake_for_title(title, season=1, episode=1, refresh=False):
            self.assertEqual((title, season, episode), ("庆余年", 1, 2))
            return {"matched": True, "items": ITEMS}

        with patch.object(appmod.danmaku, "for_title", fake_for_title):
            r = await self.client.get(f"/v/api/v1/subtitle/dl/{guid}")
        self.assertEqual(r.status_code, 200)
        self.assertIn("x-ass", (r.headers.get("content-type") or ""))
        self.assertIn("Dialogue:", r.text)
        self.assertIn("danmaku.ass", (r.headers.get("content-disposition") or ""))

    async def test_bad_danmaku_guid_400(self):
        r = await self.client.get("/v/api/v1/subtitle/dl/danmaku.!!!")
        self.assertEqual(r.status_code, 400)

    async def test_other_guid_forwards_upstream(self):
        async def fake_forward(_request):
            return Response(content=b"official-sub", media_type="text/x-ass")

        with patch.object(appmod, "forward_upstream", fake_forward):
            r = await self.client.get("/v/api/v1/subtitle/dl/abc123")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.text, "official-sub")

    async def test_manual_route_needs_title(self):
        r = await self.client.get("/v/danmaku/ass")
        self.assertEqual(r.status_code, 400)

    async def test_manual_route_ok(self):
        async def fake_for_title(title, season=1, episode=1, refresh=False):
            return {"matched": True, "items": ITEMS}
        with patch.object(appmod.danmaku, "for_title", fake_for_title):
            r = await self.client.get("/v/danmaku/ass?title=庆余年&season=1&episode=2")
        self.assertEqual(r.status_code, 200)
        self.assertIn("\\move(", r.text)


class AssCachePathTests(unittest.TestCase):
    def test_cache_path_is_usable(self):
        import tempfile
        import state_paths
        with tempfile.TemporaryDirectory() as td, \
             patch.object(state_paths, "data_dir", lambda *a, **k: td):
            p = appmod._dm_ass_cache_path("某剧", 1, 2)
        self.assertIsNotNone(p)
        self.assertEqual(p.suffix, ".ass")
        self.assertEqual(str(p.parent), td)


class AssOffsetTests(unittest.TestCase):
    """字幕轨弹幕的整体时间偏移：片源带前贴广告时用来对齐。"""

    def test_offset_shifts_dialogue_start(self):
        import danmaku
        base = danmaku.ass_for(ITEMS)
        shifted = danmaku.ass_for(ITEMS, offset=30)
        self.assertNotEqual(base, shifted)
        first_line = [ln for ln in shifted.splitlines() if ln.startswith("Dialogue:")][0]
        # 原先第一条时间轴在 1.0s 左右，偏移 30s 后必须明显更晚
        parts = first_line.split(",")
        self.assertIn("0:00:", parts[1])

    def test_negative_offset_drops_too_early(self):
        import danmaku
        items = [{"time": 1.0, "text": "太早了", "mode": 1, "color": 0xFFFFFF}]
        out = danmaku.ass_for(items, offset=-30)
        self.assertNotIn("太早了", out)

    def test_cache_path_differs_by_offset(self):
        import tempfile
        import state_paths
        with tempfile.TemporaryDirectory() as td, \
             patch.object(state_paths, "data_dir", lambda *a, **k: td):
            a = appmod._dm_ass_cache_path("某剧", 1, 2, 0)
            b = appmod._dm_ass_cache_path("某剧", 1, 2, 30)
        self.assertNotEqual(a, b)



class AssOffsetConfigTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # 配置落盘必须隔离：模块级 _STATE 指向 repo/state/config.json，
        # 直接 save() 会改写工作树状态，被门禁的零污染守卫判为测试污染。
        import tempfile
        import config as configmod
        temp = tempfile.TemporaryDirectory()
        self.addAsyncCleanup(temp.cleanup)
        patcher = patch.object(configmod, "_STATE", Path(temp.name) / "config.json")
        patcher.start()
        appmod.config.load()

        async def _restore_cfg():
            # 先恢复真实 _STATE 再重新载入，否则会把临时配置留在模块级单例里，
            # 影响后续用例（曾导致 test_danmaku_burn 判定「弹幕组件未启用」）。
            patcher.stop()
            appmod.config.load()

        self.addAsyncCleanup(_restore_cfg)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=appmod.app),
            base_url="http://media.example.com")
        self.addAsyncCleanup(self.client.aclose)

    async def test_config_clamps_offset(self):
        r = await self.client.post("/v/api/ext/config",
                                   json={"danmaku_sub_offset": 9999})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(appmod.config.get().get("danmaku_sub_offset"), 600)
        r = await self.client.post("/v/api/ext/config",
                                   json={"danmaku_sub_offset": "-9999"})
        self.assertEqual(appmod.config.get().get("danmaku_sub_offset"), -600)
        appmod.config.save({"danmaku_sub_offset": 0})


class MovieStampTests(unittest.IsolatedAsyncioTestCase):
    """单集影片的季/集在不同接口里不一致，必须统一成 0/0，否则会生成空字幕。"""

    def _cfg(self):
        return {"danmaku_native_sub": True}

    async def test_movie_rec_forces_zero_season_episode(self):
        rec = {"title": "侦战", "type_name": "电影",
               "lines": {"jlm3u8": [{"name": "正片"}]}}
        obj = {"code": 0, "data": {"guid": "g", "media_guid": "mg1",
                                   "item": {"tv_title": "侦战", "type": "Episode",
                                            "season_number": 1, "episode_number": 1}}}
        with patch.object(appmod.config, "peek", lambda: self._cfg()), \
             patch.object(appmod, "_client_of",
                          lambda r: type("C", (), {"kind": clientmod.ANDROID})()), \
             patch.object(appmod.store, "get_title_by_guid", lambda g: rec):
            self.assertTrue(appmod._dm_stamp_payload(obj, _req(), guid_hint="og1"))
        self.assertEqual(appmod._dm_sub_decode(obj["data"]["subtitle_guid"]),
                         ("侦战", 0, 0))

    async def test_tv_rec_keeps_season_episode(self):
        rec = {"title": "庆余年", "type_name": "电视剧",
               "lines": {"youku": [{"name": "第1集"}, {"name": "第2集"}]}}
        obj = {"code": 0, "data": {"guid": "g", "item": {
            "tv_title": "庆余年", "season_number": 2, "episode_number": 4}}}
        with patch.object(appmod.config, "peek", lambda: self._cfg()), \
             patch.object(appmod, "_client_of",
                          lambda r: type("C", (), {"kind": clientmod.ANDROID})()), \
             patch.object(appmod.store, "get_title_by_guid", lambda g: rec):
            self.assertTrue(appmod._dm_stamp_payload(obj, _req()))
        self.assertEqual(appmod._dm_sub_decode(obj["data"]["subtitle_guid"]),
                         ("庆余年", 2, 4))


class AssMovieFallbackTests(unittest.IsolatedAsyncioTestCase):
    """季集变体取不到评论时，ASS 生成要回退到单集影片（0/0）。"""

    async def test_season_variant_empty_falls_back_to_zero(self):
        seen = []

        async def fake_for_title(title, season=1, episode=1, refresh=False):
            seen.append((season, episode))
            items = ITEMS if (season, episode) == (0, 0) else []
            return {"matched": bool(items), "items": items}

        import tempfile
        import state_paths
        with tempfile.TemporaryDirectory() as td, \
             patch.object(state_paths, "data_dir", lambda *a, **k: td), \
             patch.object(appmod.danmaku, "for_title", fake_for_title):
            r = await appmod._dm_ass_response("侦战", 1, 1)
        self.assertEqual(r.status_code, 200)
        self.assertIn("Dialogue:", r.body.decode("utf-8"))
        self.assertIn((0, 0), seen)


class AssMovieZeroVariantTests(unittest.IsolatedAsyncioTestCase):
    """电影播放器给 0/0，而弹幕库登记成 S01E01 时必须对称补探，否则首屏是空字幕。

    线上实测：「可能的爱」只有 (1,1) 有 1565 条，(0,0) 无数据；App 起播先按 0/0
    取字幕，于是只看到 8 秒「暂无数据」提示，弹幕看起来是"没加载/播一会就没了"。
    """

    async def test_zero_variant_empty_falls_back_to_one_one(self):
        seen = []

        async def fake_for_title(title, season=1, episode=1, refresh=False):
            seen.append((season, episode))
            items = ITEMS if (season, episode) == (1, 1) else []
            return {"matched": bool(items), "items": items}

        import tempfile
        import state_paths
        with tempfile.TemporaryDirectory() as td, \
             patch.object(state_paths, "data_dir", lambda *a, **k: td), \
             patch.object(appmod.danmaku, "for_title", fake_for_title):
            r = await appmod._dm_ass_response("可能的爱", 0, 0)
        body = r.body.decode("utf-8")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Dialogue:", body)
        self.assertNotIn("暂无数据", body)
        self.assertIn((1, 1), seen)


class NoDataNoticeTests(unittest.IsolatedAsyncioTestCase):
    """弹幕库没有该片数据时：返回可见提示，并做 30 分钟负缓存以免每次卡 5–10 秒。"""

    async def asyncSetUp(self):
        appmod._DM_NODATA.clear()

    async def test_notice_and_negative_cache(self):
        calls = []

        async def fake_for_title(title, season=1, episode=1, refresh=False):
            calls.append((title, season, episode))
            return {"matched": False, "items": [], "reason": "no_match"}

        import tempfile
        import state_paths
        with tempfile.TemporaryDirectory() as td, \
             patch.object(state_paths, "data_dir", lambda *a, **k: td), \
             patch.object(appmod.danmaku, "for_title", fake_for_title):
            r1 = await appmod._dm_ass_response("查无此片", 1, 1)
            n1 = len(calls)
            r2 = await appmod._dm_ass_response("查无此片", 1, 1)
        self.assertIn("暂无数据", r1.body.decode("utf-8"))
        self.assertIn("暂无数据", r2.body.decode("utf-8"))
        self.assertGreater(n1, 0)
        self.assertEqual(len(calls), n1)   # 第二次命中负缓存，不再打组件


class WarmUpTests(unittest.IsolatedAsyncioTestCase):
    """开始播放就后台预热弹幕：同一片名 10 分钟内只打一次，不阻塞调用方。"""

    async def test_capture_play_warms_once(self):
        import asyncio
        appmod._DM_WARM.clear()
        seen = []

        async def fake_for_title(title, season=1, episode=1, refresh=False):
            seen.append((title, season, episode))
            return {"matched": True, "items": ITEMS}

        rec = {"title": "捕风追影", "type_name": "电影",
               "lines": {"x": [{"name": "正片"}]}}
        with patch.object(appmod.config, "peek",
                          lambda: {"danmaku_native_sub": True}), \
             patch.object(appmod.store, "get_title_by_guid", lambda g: rec), \
             patch.object(appmod.store, "get_episode", lambda g: None), \
             patch.object(appmod.danmaku, "for_title", fake_for_title):
            appmod._dm_capture_play("guid-1", {"ts": 12, "duration": 600})
            appmod._dm_capture_play("guid-1", {"ts": 15, "duration": 600})
            await asyncio.sleep(0.05)
        self.assertEqual(seen, [("捕风追影", 0, 0)])

class PlayInfoWarmTests(unittest.TestCase):
    """play/info 解析出片名时就预热弹幕（不等 play/record）。"""

    def test_stamp_calls_warm(self):
        appmod._DM_WARM.clear()
        rec = {"title": "捕风追影", "type_name": "电影",
               "lines": {"x": [{"name": "正片"}]}}
        warmed = []
        req = SimpleNamespace(url=SimpleNamespace(path="/v/api/v1/play/info"),
                              headers={"user-agent": "okhttp/4.9.0 Android"},
                              method="POST", query_params={})
        obj = {"code": 0, "data": {"item": {"tv_title": "捕风追影",
                                            "season_number": 0,
                                            "episode_number": 0}}}
        with patch.object(appmod.config, "peek",
                          lambda: {"danmaku_native_sub": True}), \
             patch.object(appmod, "_client_of",
                          lambda r: SimpleNamespace(kind="ANDROID", label="Android")), \
             patch.object(appmod, "_dm_origin", lambda r: "http://x"), \
             patch.object(appmod, "_dm_rec_is_movie", lambda r: True), \
             patch.object(appmod, "_dm_warm",
                          lambda t, s, e: warmed.append((t, s, e))):
            ok = appmod._dm_stamp_payload(obj, req)
        self.assertTrue(ok)
        self.assertEqual(warmed, [("捕风追影", 0, 0)])



class AssInflightTests(unittest.IsolatedAsyncioTestCase):
    """同一片名并发生成只跑一次；慢源超时先给提示，不挂住播放页。"""

    async def asyncSetUp(self):
        appmod._DM_ASS_INFLIGHT.clear()
        appmod._DM_NODATA.clear()
        appmod._DM_SLOW.clear()

    async def test_concurrent_requests_share_one_build(self):
        calls = []

        async def fake_for_title(title, season=1, episode=1, refresh=False):
            calls.append(1)
            await asyncio.sleep(0.15)
            return {"matched": True, "items": ITEMS}

        async def fake_cache(*a, **k):
            return None

        with patch.object(appmod.config, "peek", lambda: {}), \
             patch.object(appmod.danmaku, "for_title", fake_for_title), \
             patch.object(appmod, "_dm_ass_cache_path", fake_cache):
            r1, r2 = await asyncio.gather(
                appmod._dm_ass_response("捕风追影", 0, 0),
                appmod._dm_ass_response("捕风追影", 0, 0))
        self.assertEqual(len(calls), 1)
        self.assertIn(b"Dialogue:", bytes(r1.body))
        self.assertIn(b"Dialogue:", bytes(r2.body))

    async def test_timeout_returns_slow_notice_then_cached(self):
        async def slow_for_title(title, season=1, episode=1, refresh=False):
            await asyncio.sleep(0.6)
            return {"matched": True, "items": ITEMS}

        async def fake_cache(*a, **k):
            return None

        with patch.object(appmod.config, "peek", lambda: {}), \
             patch.object(appmod, "_DM_ASS_TIMEOUT", 0.05), \
             patch.object(appmod.danmaku, "for_title", slow_for_title), \
             patch.object(appmod, "_dm_ass_cache_path", fake_cache):
            r = await appmod._dm_ass_response("慢片", 1, 1)
            self.assertIn("生成较慢".encode(), bytes(r.body))
            t0 = time.time()
            r2 = await appmod._dm_ass_response("慢片", 1, 1)
            self.assertLess(time.time() - t0, 0.2)
            self.assertIn("生成较慢".encode(), bytes(r2.body))


class AssSlowThenCacheTests(unittest.IsolatedAsyncioTestCase):
    """超时给过「生成较慢」后，后台补完的缓存要能立刻生效。"""

    async def test_cache_wins_over_slow_marker(self, tmp=None):
        appmod._DM_ASS_INFLIGHT.clear()
        appmod._DM_NODATA.clear()
        appmod._DM_SLOW.clear()
        text = danmaku.ass_for(ITEMS, title="慢片")
        with patch.object(appmod.config, "peek", lambda: {}), \
             patch.object(appmod, "_dm_sub_offset", lambda: 0.0):
            cache = appmod._dm_ass_cache_path("慢片2", 0, 0, 0.0)
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(text, encoding="utf-8")
            appmod._DM_SLOW["慢片2|0|0"] = time.time()
            r = await appmod._dm_ass_response("慢片2", 0, 0)
        body = bytes(r.body)
        self.assertIn(b"Dialogue:", body)
        self.assertNotIn("生成较慢".encode(), body)
        appmod._DM_SLOW.clear()
