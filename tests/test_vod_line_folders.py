"""TVBox 式二级线路海报墙与固定线路 VOD 播放。"""
from __future__ import annotations

import asyncio
import base64
import json
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from starlette.requests import Request

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import app as appmod
import client as clientmod
from store import episode_guid, ep_media_guid

_HAS_PANSOU = getattr(appmod.features, "GUARD", False)


def brief(tv=False):
    lines = {
        "baofeng::bfzym3u8": [{"title": "第01集" if tv else "正片",
                                "url": "https://baofeng.test/v.m3u8", "direct": True}],
        "lzi::lzm3u8": [{"title": "第01集" if tv else "正片",
                          "url": "https://lzi.test/v.m3u8", "direct": True}],
    }
    return {"guid": "og", "title": "蜘蛛侠：崭新之日", "year": "2026",
            "type_name": "电视剧" if tv else "电影", "poster": "https://img.test/p.jpg",
            "overview": "测试简介", "lines": lines}


def target(line="baofeng::bfzym3u8", index=0):
    return {"url": "https://baofeng.test/v.m3u8", "headers": {},
            "line": line, "index": index, "total": 1,
            "ep_title": "第01集", "m3u8": True}


def aggregate_result(items, *, final=True, complete=True):
    sources = {}
    for item in items:
        for line in (item.get("lines") or {}):
            sid = str(line).split("::", 1)[0]
            sources[sid] = {"id": sid, "kind": "cms"}
    return appmod.SearchResult({
        "items": items, "final": final, "complete": complete,
        "sources": sources,
        "source_status": {sid: "success_rows" for sid in sources},
        "completed_sources": list(sources), "pending_sources": [],
        "failed_sources": {}, "source_epoch": appmod._AGG_SOURCE_EPOCH,
        "search_id": "legacy-test", "refetch": not complete,
    })


def multi_episode_brief(ep_count=8):
    def ep(i):
        return {"title": f"第{i+1:02d}集", "url": f"https://lzi.test/v{i}.m3u8",
                "direct": True}
    return {"guid": "og", "title": "多集内容", "year": "2026",
            "type_name": "日韩动漫", "poster": "https://img.test/p.jpg",
            "overview": "", "lines": {"lzi::lzm3u8": [ep(i) for i in range(ep_count)]}}


class VodResumeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.brief = multi_episode_brief(8)

    def tearDown(self):
        guids = [episode_guid("og", "", i) for i in range(8)]
        appmod.history.delete(guids + ["og"])

    def test_resume_index_and_play_info_locate_exact_episode_and_ts(self):
        all_eg = [episode_guid("og", "", i) for i in range(8)]
        for i in range(3):
            appmod.history.set_position(all_eg[i], 1000, 1000)
        appmod.history.set_position(all_eg[3], 600, 1200)
        with patch.object(appmod.store, "get_title_by_guid", return_value=self.brief), \
                patch.object(appmod.store, "tv_episode_guids", return_value=all_eg), \
                patch.object(appmod.store, "get_episode",
                             side_effect=lambda g: {
                                 "index": all_eg.index(g), "ep_guid": g,
                                 "online_guid": "og", "season_guid": "season",
                                 "title": self.brief["title"],
                                 "ep_title": f"第{all_eg.index(g)+1}集"}
                             if g in all_eg else None), \
                patch.object(appmod.store, "resolve_episode",
                             side_effect=lambda og, line, idx: target(line, idx)), \
                patch.object(appmod.store, "list_episodes",
                             side_effect=lambda og, line=None: self.brief["lines"][line]):
            idx = appmod._vod_resume_index(self.brief)
            self.assertEqual(idx, 3)
            line_guid = appmod._line_item_guid("og", "lzi::lzm3u8", idx)
            response = appmod._vod_play_info(
                line_guid, clientmod.Client(kind="web"))
        data = json.loads(response.body)["data"]
        self.assertEqual(
            data["guid"],
            appmod._line_item_guid("og", "lzi::lzm3u8", 3, episode=True))
        self.assertEqual(data["ts"], 600)
        # Web 端多集内容为 Episode 形状（显示选集入口）；续播定位不受影响
        self.assertEqual(data["type"], "Episode")

    def test_ios_tv_model_carries_watched_ts_and_runtime_for_resume(self):
        # App/TV（Flutter）固定线路走 Episode 形状（与官方基础路径同构以渲染
        # 选集），起播定位读 item.watched_ts/runtime；若这两个字段为 0 而只有
        # 外层 ts，移动端会从头播放。
        all_eg = [episode_guid("og", "", i) for i in range(8)]
        appmod.history.set_position(all_eg[4], 2130, 2830)
        with patch.object(appmod.store, "get_title_by_guid", return_value=self.brief), \
                patch.object(appmod.store, "tv_episode_guids", return_value=all_eg), \
                patch.object(appmod.store, "get_episode",
                             side_effect=lambda g: {
                                 "index": all_eg.index(g), "ep_guid": g,
                                 "online_guid": "og", "season_guid": "season",
                                 "title": self.brief["title"],
                                 "ep_title": f"第{all_eg.index(g)+1}集"}
                             if g in all_eg else None), \
                patch.object(appmod.store, "resolve_episode",
                             side_effect=lambda og, line, idx: target(line, idx)), \
                patch.object(appmod.store, "list_episodes",
                             side_effect=lambda og, line=None: self.brief["lines"][line]):
            line_guid = appmod._line_item_guid("og", "lzi::lzm3u8", 4)
            response = appmod._vod_play_info(
                line_guid, clientmod.Client(kind="ios"))
        data = json.loads(response.body)["data"]
        item = data["item"]
        self.assertEqual(data["type"], "Episode")
        self.assertEqual(data["ts"], 2130)
        # Flutter 定位字段必须带续播点（秒）与非零时长（分钟）
        self.assertEqual(item["watched_ts"], 2130)
        self.assertEqual(item["ts"], 2130)
        self.assertGreater(item["duration"], 2130)
        self.assertGreaterEqual(item["runtime"], 1)

    def test_explicit_episode_guid_is_not_overridden_by_latest_snapshot(self):
        # 原生自动连播会请求“下一集”的 line-item guid；即使最近观看记录停在第2集，
        # 也不能把显式第6集再改回第2集，否则连播/手动选集都会错集。
        all_eg = [episode_guid("og", "", i) for i in range(8)]
        appmod.history.record({"item_guid": all_eg[1], "ts": 500}, snapshot={
            "guid": "og", "title": self.brief["title"], "type_name": self.brief["type_name"],
            "_ep_index": 1, "_ep_guid": all_eg[1], "lines": {}})
        with patch.object(appmod.store, "get_title_by_guid", return_value=self.brief), \
                patch.object(appmod.store, "get_episode",
                             side_effect=lambda g: {
                                 "index": all_eg.index(g), "ep_guid": g,
                                 "online_guid": "og", "season_guid": "season",
                                 "title": self.brief["title"],
                                 "ep_title": f"第{all_eg.index(g)+1}集"}
                             if g in all_eg else None), \
                patch.object(appmod.store, "resolve_episode",
                             side_effect=lambda og, line, idx: target(line, idx)), \
                patch.object(appmod.store, "list_episodes",
                             side_effect=lambda og, line=None: self.brief["lines"][line]):
            line_guid = appmod._line_item_guid("og", "lzi::lzm3u8", 5)
            response = appmod._vod_play_info(
                line_guid, clientmod.Client(kind="web"))
        data = json.loads(response.body)["data"]
        # Web 的 outer guid 也必须是带线路身份的 line-item：/video/<outer guid>
        # 会再次 play/info，回基础集 guid 会丢线路（且 outer parent 落官方后端）。
        self.assertEqual(data["guid"],
                         appmod._line_item_guid("og", "lzi::lzm3u8", 5, episode=True))
        self.assertEqual(data["item"]["episode_number"], 6)
        # outer 与 item 必须指向同一 line-season：前端拿 outer parent_guid 拉
        # season/list，回基础季 md5 会落官方后端（invalid sign）→ 回首页。
        self.assertEqual(data["guid"], data["item"]["guid"])
        self.assertEqual(
            data["parent_guid"],
            appmod._line_season_guid("og", "lzi::lzm3u8", 1))
        self.assertEqual(data["parent_guid"], data["item"]["parent_guid"])
        self.assertEqual(data["item"]["season_number"], 1)

    def test_finished_previous_episode_resume_targets_next_at_zero(self):
        # 自动连播/从整部剧恢复时，上一集达到95%后应定位下一集且 ts=0。
        all_eg = [episode_guid("og", "", i) for i in range(8)]
        appmod.history.set_position(all_eg[0], 950, 1000)
        target_eg, resume_ts = appmod.history.resume_episode(all_eg)
        self.assertEqual(target_eg, all_eg[1])
        self.assertEqual(resume_ts, 0)

    def test_finished_latest_snapshot_does_not_block_global_next_episode(self):
        # 普通CMS/T4之外的全局入口也不能把已看完的最近快照当作续播目标。
        all_eg = [episode_guid("og", "", i) for i in range(8)]
        appmod.history.record({"item_guid": all_eg[0], "ts": 950,
                               "duration": 1000}, snapshot={
            "guid": "og", "title": self.brief["title"],
            "type_name": self.brief["type_name"], "_ep_index": 0,
            "_ep_guid": all_eg[0], "lines": {}})
        with patch.object(appmod.store, "get_title_by_guid", return_value=self.brief), \
                patch.object(appmod.store, "tv_episode_guids", return_value=all_eg), \
                patch.object(appmod.store, "get_episode",
                             side_effect=lambda g: {
                                 "index": all_eg.index(g), "ep_guid": g,
                                 "online_guid": "og", "season_guid": "season",
                                 "title": self.brief["title"],
                                 "ep_title": f"第{all_eg.index(g)+1}集"}
                             if g in all_eg else None):
            info = appmod._online_play_info("og", MagicMock())
        self.assertEqual(info["guid"], all_eg[1])
        self.assertEqual(info["ts"], 0)
        self.assertEqual((info.get("item") or {}).get("episode_number"), 2)

    def test_explicit_next_episode_ignores_series_level_progress(self):
        # 显式下一集只能继承本集自己的记录，不能把影片级旧进度套到新集。
        all_eg = [episode_guid("og", "", i) for i in range(8)]
        appmod.history.set_position("og", 950, 1000)
        with patch.object(appmod.store, "get_title_by_guid", return_value=self.brief), \
                patch.object(appmod.store, "get_episode",
                             side_effect=lambda g: {
                                 "index": all_eg.index(g), "ep_guid": g,
                                 "online_guid": "og", "season_guid": "season",
                                 "title": self.brief["title"],
                                 "ep_title": f"第{all_eg.index(g)+1}集"}
                             if g in all_eg else None), \
                patch.object(appmod.store, "resolve_episode",
                             side_effect=lambda og, line, idx: target(line, idx)), \
                patch.object(appmod.store, "list_episodes",
                             side_effect=lambda og, line=None: self.brief["lines"][line]):
            response = appmod._vod_play_info(
                appmod._line_item_guid("og", "lzi::lzm3u8", 5),
                clientmod.Client(kind="web"))
        data = json.loads(response.body)["data"]
        # Web 的 outer guid 也必须是带线路身份的 line-item：/video/<outer guid>
        # 会再次 play/info，回基础集 guid 会丢线路（且 outer parent 落官方后端）。
        self.assertEqual(data["guid"],
                         appmod._line_item_guid("og", "lzi::lzm3u8", 5, episode=True))
        self.assertEqual(data["item"]["episode_number"], 6)
        self.assertEqual(data["ts"], 0)

    def test_explicit_next_episode_snapshot_fallback_starts_at_zero(self):
        # store 淘汰后也不能把上一集快照的 ts 带给显式下一集。
        all_eg = [episode_guid("og", "", i) for i in range(8)]
        appmod.history.record({"item_guid": all_eg[1], "ts": 950,
                               "duration": 1000}, snapshot={
            "guid": "og", "title": self.brief["title"],
            "type_name": self.brief["type_name"], "_ep_index": 1,
            "_ep_guid": all_eg[1],
            "lines": {"lzi::lzm3u8": [{"title": "第02集",
                        "url": "https://cdn.test/v2.m3u8", "direct": True,
                        "headers": {}, "redirect": False}]}})
        with patch.object(appmod.store, "get_title_by_guid", return_value=None), \
                patch.object(appmod.store, "resolve_episode", return_value=None), \
                patch.object(appmod.store, "get_episode", return_value=None):
            response = appmod._vod_play_info(
                appmod._line_item_guid("og", "lzi::lzm3u8", 5),
                clientmod.Client(kind="web"))
        data = json.loads(response.body)["data"]
        # Web 的 outer guid 也必须是带线路身份的 line-item：/video/<outer guid>
        # 会再次 play/info，回基础集 guid 会丢线路（且 outer parent 落官方后端）。
        self.assertEqual(data["guid"],
                         appmod._line_item_guid("og", "lzi::lzm3u8", 5, episode=True))
        self.assertEqual(data["item"]["episode_number"], 6)
        self.assertEqual(data["ts"], 0)

    def test_fixed_line_play_info_survives_store_eviction_via_snapshot(self):
        # 复现真实故障：store 已淘汰该片，真机仍持复合 line-item guid 重进。
        # 必须靠历史快照恢复正确的集与 ts，而不是返回 None 导致从头播放。
        all_eg = [episode_guid("og", "", i) for i in range(8)]
        appmod.history.record({"item_guid": all_eg[4], "ts": 1243}, snapshot={
            "guid": "og", "title": self.brief["title"],
            "type_name": self.brief["type_name"], "_ep_index": 4,
            "_ep_guid": all_eg[4],
            "lines": {"lzi::lzm3u8": [{"title": "第05集",
                        "url": "https://cdn.test/v5.m3u8", "direct": True,
                        "headers": {}, "redirect": False}]}})
        line_guid = appmod._line_item_guid("og", "lzi::lzm3u8", 4)
        with patch.object(appmod.store, "get_title_by_guid", return_value=None), \
                patch.object(appmod.store, "resolve_episode", return_value=None), \
                patch.object(appmod.store, "get_episode", return_value=None):
            response = appmod._vod_play_info(
                line_guid, clientmod.Client(kind="android"))
        self.assertIsNotNone(response)
        data = json.loads(response.body)["data"]
        self.assertEqual(
            data["guid"],
            appmod._line_item_guid("og", "lzi::lzm3u8", 4, episode=True))
        self.assertEqual(data["guid"], (data.get("item") or {}).get("guid"))
        self.assertEqual((data.get("item") or {}).get("play_item_guid"),
                         data["guid"])
        self.assertEqual(data["parent_guid"],
                         appmod._line_season_guid("og", "lzi::lzm3u8", 1))
        self.assertEqual(data["ts"], 1243)
        self.assertEqual((data.get("item") or {}).get("episode_number"), 5)

    def test_resume_duration_prevents_client_ts_clamp_to_zero(self):
        # 飞牛 Web 起播用 e.ts > item.duration ? item.duration : e.ts 定位；
        # item.duration=0 会把任何 ts>0 钳成 0 导致从头播放。
        all_eg = [episode_guid("og", "", i) for i in range(8)]
        appmod.history.record({"item_guid": all_eg[4], "ts": 1834,
                                "duration": 0}, snapshot={
            "guid": "og", "title": self.brief["title"],
            "type_name": self.brief["type_name"], "_ep_index": 4,
            "_ep_guid": all_eg[4],
            "lines": {"lzi::lzm3u8": [{"title": "第05集",
                        "url": "https://cdn.test/v5.m3u8", "direct": True,
                        "headers": {}, "redirect": False}]}})
        with patch.object(appmod.store, "get_title_by_guid", return_value=None), \
                patch.object(appmod.store, "resolve_episode", return_value=None), \
                patch.object(appmod.store, "get_episode", return_value=None):
            info = appmod._online_play_info(all_eg[4], MagicMock())
        self.assertEqual(info["ts"], 1834)
        self.assertGreaterEqual((info.get("item") or {}).get("duration"), 1834)

    def test_ensure_resume_duration_helper(self):
        # ts>0 且 duration=0 时，兜底 duration 必须大于 ts，避免客户端钳成 0
        info = {"ts": 1834, "item": {"duration": 0}}
        out = appmod._ensure_resume_duration(info)
        self.assertGreater(out["item"]["duration"], 1834)
        # duration 已足够大时不改写
        info2 = {"ts": 100, "item": {"duration": 2830}}
        out2 = appmod._ensure_resume_duration(info2)
        self.assertEqual(out2["item"]["duration"], 2830)
        # ts=0 时不强制写入 duration
        info3 = {"ts": 0, "item": {"duration": 0}}
        out3 = appmod._ensure_resume_duration(info3)
        self.assertEqual(out3["item"]["duration"], 0)

    def test_history_guid_normalization_collapses_line_identity(self):
        with patch.object(appmod.store, "get_title_by_guid", return_value=self.brief):
            line_guid = appmod._line_item_guid("og", "lzi::lzm3u8", 3)
            normalized = appmod._normalize_history_guid(line_guid)
        self.assertEqual(normalized, episode_guid("og", "", 3))
        movie_guid = appmod._line_item_guid("movie-og", "lzi::lzm3u8", 0)
        with patch.object(appmod.store, "get_title_by_guid", return_value=None):
            self.assertEqual(appmod._normalize_history_guid(movie_guid), "movie-og")
        self.assertTrue(appmod._is_online_item_guid(line_guid))

    def test_anime_variety_and_tv_all_classify_as_multi_episode(self):
        for type_name in ("国产剧", "日韩动漫", "港台综艺", "欧美综艺", "日本动画番剧"):
            b = dict(self.brief, type_name=type_name)
            self.assertTrue(appmod.inj.is_tv(b), type_name)

    def test_history_normalization_uses_play_brief_for_evicted_chart_title(self):
        with patch.object(appmod.store, "get_title_by_guid", return_value=None), \
                patch.object(appmod, "_play_brief",
                             return_value={"guid": "chart-og", "title": "今天是太阳雨",
                                           "year": "2026"}), \
                patch.object(appmod.chart_cache, "get_guid",
                             return_value={"cat": "tv", "title": "今天是太阳雨"}):
            line_guid = appmod._line_item_guid(
                "chart-og", "lzi::lzm3u8", 2, episode=True)
            self.assertEqual(appmod._normalize_history_guid(line_guid),
                             episode_guid("chart-og", "", 2))
        with patch.object(appmod.store, "get_title_by_guid", return_value=None), \
                patch.object(appmod, "_play_brief",
                             return_value={"guid": "chart-movie", "title": "电影",
                                           "year": "2026"}), \
                patch.object(appmod.chart_cache, "get_guid",
                             return_value={"cat": "movie", "title": "电影"}):
            movie_guid = appmod._line_item_guid(
                "chart-movie", "lzi::lzm3u8", 0)
            self.assertEqual(appmod._normalize_history_guid(movie_guid),
                             "chart-movie")

    def test_history_snapshot_synthesizes_episode_when_store_evicted(self):
        raw = appmod._line_item_guid(
            "chart-og", "lzi::lzm3u8", 4, episode=True)
        norm = episode_guid("chart-og", "", 4)
        with patch.object(appmod.store, "get_episode", return_value=None), \
                patch.object(appmod.store, "get_title_by_guid", return_value=None), \
                patch.object(appmod, "_play_brief",
                             return_value={"guid": "chart-og", "title": "今天是太阳雨",
                                           "year": "2026"}), \
                patch.object(appmod.chart_cache, "get_guid",
                             return_value={"cat": "tv", "title": "今天是太阳雨"}):
            snap = appmod._history_snapshot(raw, norm, line="lzi::lzm3u8")
        self.assertIsNotNone(snap)
        self.assertEqual(snap.get("guid"), "chart-og")
        self.assertEqual(snap.get("_ep_index"), 4)
        self.assertEqual(snap.get("_ep_guid"), norm)
        self.assertEqual(snap.get("_line"), "lzi::lzm3u8")

    async def test_fixed_line_play_record_accepts_episode_suffixed_guid(self):
        # 固定线路 play/info 对外 guid 与 episode/list 行一致（5 段带 |ep）后，
        # 客户端上报 play/record 也必须能归一化回基础集身份并保留集级快照。
        b = multi_episode_brief(8)
        eg = episode_guid("og", "", 3)
        raw = appmod._line_item_guid("og", "lzi::lzm3u8", 3, episode=True)
        payload = json.dumps({
            "item_guid": raw,
            "media_guid": ep_media_guid(eg, "lzi::lzm3u8"),
            "ts": 900, "duration": 1000,
        }).encode()
        sent = False

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": payload,
                        "more_body": False}
            return {"type": "http.disconnect"}

        req = Request({
            "type": "http", "method": "POST",
            "path": "/v/api/v1/play/record", "query_string": b"",
            "headers": [
                (b"user-agent",
                 b"1.13.2 (com.trim.media; build:1132012; Android 16) Flutter/3.11.5"),
                (b"content-type", b"application/json"),
            ],
        }, receive)
        captured = {}

        def fake_record(body, snapshot=None, line=""):
            captured["body"] = body
            captured["snapshot"] = snapshot

        ep = {"ep_guid": eg, "online_guid": "og", "season_guid": "season-og",
              "index": 3, "season": 1, "title": b["title"], "ep_title": "第04集"}
        with patch.object(appmod.store, "get_title_by_guid",
                          side_effect=lambda g: b if g == "og" else None), \
                patch.object(appmod.store, "get_episode",
                             side_effect=lambda g: ep if g == eg else None), \
                patch.object(appmod.history, "record", side_effect=fake_record):
            resp = await appmod.play_record(req)
        self.assertEqual(json.loads(resp.body)["code"], 0)
        self.assertEqual(captured["body"]["item_guid"], eg)
        snap = captured["snapshot"]
        self.assertIsNotNone(snap)
        self.assertEqual(snap.get("guid"), "og")
        self.assertEqual(snap.get("_ep_index"), 3)
        self.assertEqual(snap.get("_ep_guid"), eg)
        self.assertEqual(snap.get("_line"), "lzi::lzm3u8")

    def test_fixed_line_movie_guid_has_no_episode_suffix(self):
        b = brief(tv=False)
        eg = episode_guid("og", "", 0)
        ep = {"ep_guid": eg, "online_guid": "og", "season_guid": "season-og",
              "index": 0, "season": 1, "title": b["title"], "ep_title": "正片"}
        with patch.object(appmod.store, "get_title_by_guid", return_value=b), \
                patch.object(appmod.store, "resolve_episode", return_value=target("lzi::lzm3u8")), \
                patch.object(appmod.store, "get_episode", return_value=ep):
            resp = appmod._vod_play_info(
                appmod._line_item_guid("og", "lzi::lzm3u8", 0),
                clientmod.Client(kind="android"))
        data = json.loads(resp.body)["data"]
        expected = appmod._line_item_guid("og", "lzi::lzm3u8", 0)
        self.assertEqual(data["type"], "Movie")
        self.assertEqual(data["guid"], expected)
        self.assertFalse(appmod._line_item_is_episode(data["guid"]))
        self.assertEqual(data["item"]["guid"], expected)


@unittest.skipUnless(_HAS_PANSOU, "PanSou 特性仅完整构建")
class VodPansouCardTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.b = brief(tv=True)
        # PanSou 卡片顺序单独验证；小雅固定卡由 test_xiaoya_manual_line 覆盖。
        xy_off = patch.object(appmod, "_xiaoya_available", return_value=False)
        xy_off.start()
        self.addCleanup(xy_off.stop)

    def test_pansou_card_only_when_available(self):
        # PanSou 不可用时不出网盘卡
        with patch.object(appmod, "_pansou_available", return_value=False):
            self.assertIsNone(appmod._vod_pansou_card(self.b, 0, "og"))
        # 可用时返回 TV 模型、固定网盘线路 guid
        with patch.object(appmod, "_pansou_available", return_value=True), \
                patch.object(appmod, "PANSOU_LINE", "builtin-pansou::PanSou网盘高清"), \
                patch.object(appmod, "PANSOU_LABEL", "🎞️网盘高清（PanSou）"), \
                patch.object(appmod.store, "tv_episode_guids", return_value=["ep1"]):
            card = appmod._vod_pansou_card(self.b, 0, "og")
        self.assertIsNotNone(card)
        self.assertEqual(card["type"], "TV")
        self.assertEqual(card["number_of_episodes"], 1)
        parsed = appmod._parse_line_item_guid(card["guid"])
        self.assertEqual(parsed[1], "builtin-pansou::PanSou网盘高清")

    def test_fixed_media_target_resolves_pansou_virtual_line(self):
        line_guid = appmod._line_item_guid(
            "og", "builtin-pansou::PanSou网盘高清", 0)
        with patch.object(appmod.store, "get_title_by_guid", return_value=self.b), \
                patch.object(appmod, "_is_pansou_line_name", return_value=True), \
                patch.object(appmod, "_pansou_manual_target",
                             return_value={"line": "builtin-pansou::PanSou网盘高清",
                                           "url": "pansou://manual",
                                           "_pansou_manual": True, "xsrc": True}):
            t = appmod._fixed_media_target(line_guid)
        self.assertTrue(t["_fixed_line"])
        self.assertTrue(t["_pansou_manual"])
        self.assertEqual(t["online_guid"], "og")

    def test_pansou_media_guid_reverse_lookup_unlocks_play_chain(self):
        # 回归：网盘虚拟线的 media/video guid 是哈希，play/play、media/range、
        # preset/main 都用它反查。修复前 _fixed_media_target 解析不出 → 透传官方
        # invalid sign，网盘「搜索→转存→原画」触发链整条不启动。登记反查映射后
        # 必须能还原网盘手动线目标。
        from store import episode_guid, ep_media_guid, ep_video_guid
        pl = "builtin-pansou::PanSou网盘高清"
        eg = episode_guid("og", "", 0)
        mg = ep_media_guid(eg, pl)
        vg = ep_video_guid(eg, pl)
        self.addCleanup(appmod._PANSOU_MEDIA_MAP.pop, mg, None)
        self.addCleanup(appmod._PANSOU_MEDIA_MAP.pop, vg, None)
        with patch.object(appmod, "_pansou_available", return_value=True), \
                patch.object(appmod, "PANSOU_LINE", pl), \
                patch.object(appmod.store, "get_title_by_guid", return_value=self.b), \
                patch.object(appmod, "_pansou_manual_target",
                             return_value={"line": pl, "url": "pansou://manual",
                                           "_pansou_manual": True, "xsrc": True}):
            # 未登记时解析不出（不误报其它 guid）
            appmod._PANSOU_MEDIA_MAP.pop(mg, None)
            self.assertIsNone(appmod._fixed_media_target(mg))
            # 登记后 media 与 video guid 都能还原网盘手动线
            appmod._pansou_register_media("og", 0)
            self.assertIn(mg, appmod._PANSOU_MEDIA_MAP)
            t = appmod._fixed_media_target(mg)
            self.assertIsNotNone(t)
            self.assertTrue(t["_fixed_line"])
            self.assertTrue(t["_pansou_manual"])
            self.assertEqual(t["online_guid"], "og")
            tv = appmod._fixed_media_target(vg)
            self.assertIsNotNone(tv)
            self.assertEqual(tv["online_guid"], "og")

    def test_pansou_register_noop_when_unavailable(self):
        # lite/未启用时登记为空操作，绝不出现网盘线
        from store import episode_guid, ep_media_guid
        pl = "builtin-pansou::PanSou网盘高清"
        mg = ep_media_guid(episode_guid("ogx", "", 0), pl)
        with patch.object(appmod, "_pansou_available", return_value=False), \
                patch.object(appmod, "PANSOU_LINE", pl):
            appmod._pansou_register_media("ogx", 0)
        self.assertNotIn(mg, appmod._PANSOU_MEDIA_MAP)

    async def test_stream_list_pansou_carries_line_media_guid(self):
        # 回归：Web 播放器用 stream/list 的 files[].guid 走 /stream→play/play。
        # 网盘卡必须返回网盘专属 media_guid；若沿用标题级 guid 会落入自动竞速，
        # 网盘被排除在竞速外永远选不中，回退 CMS（"选了网盘却在放 CMS"）。
        from starlette.requests import Request
        from store import episode_guid, ep_media_guid, ep_video_guid
        pl = "builtin-pansou::PanSou网盘高清"
        b = brief(tv=False)  # Movie
        og = b["guid"]
        eg = episode_guid(og, "", 0)
        p_mg = ep_media_guid(eg, pl)
        p_vg = ep_video_guid(eg, pl)
        line_guid = appmod._line_item_guid(og, pl, 0)
        req = Request({"type": "http", "method": "GET", "path": "/",
                       "query_string": b"", "headers": []})
        title_sl = {"files": [{"guid": "TITLE_MG"}],
                    "video_streams": [{"guid": "TITLE_VG",
                                       "media_guid": "TITLE_MG"}],
                    "qualities": []}
        with patch.object(appmod, "_load_t4_detail", return_value=None), \
                patch.object(appmod, "_pansou_available", return_value=True), \
                patch.object(appmod, "PANSOU_LINE", pl), \
                patch.object(appmod.store, "get_title_by_guid", return_value=b), \
                patch.object(appmod.inj, "is_tv", return_value=False), \
                patch.object(appmod.inj, "stream_list", return_value=title_sl), \
                patch.object(appmod, "_qualities", return_value=[]):
            resp = await appmod._stream_list_impl(line_guid, req)
        data = json.loads(resp.body)["data"]
        self.assertEqual(data["files"][0]["guid"], p_mg)
        self.assertEqual(data["video_streams"][0]["media_guid"], p_mg)
        self.assertEqual(data["video_streams"][0]["guid"], p_vg)

    def test_direct_route_bound_to_direct_proxy_not_placeholder(self):
        # 回归：@app.get(.../direct) 曾误挂在恒回占位的 _direct_to_placeholder 上，
        # 使真正的 direct_proxy 成死代码——网盘原画 MP4 及一切直链都恒回占位、播放失败。
        from starlette.routing import Route
        ep = None
        for r in appmod.app.routes:
            if isinstance(r, Route) and r.path.endswith("/{mg}/direct"):
                ep = r.endpoint
                break
        self.assertIsNotNone(ep, "/direct 路由未注册")
        self.assertEqual(ep.__name__, "direct_proxy")

    async def test_await_pansou_target_returns_ready_snapshot(self):
        # /direct 原生播放需等转存就绪后取快照；ready 时必须返回可播 target。
        from starlette.requests import Request
        req = Request({"type": "http", "method": "GET", "path": "/",
                       "query_string": b"index=0", "headers": []})
        snap = {"url": "/v/api/ext/pan/play?fid=X", "line": "builtin-pansou::PanSou网盘高清",
                "pan": True, "m3u8": False}
        with patch.object(appmod, "_pansou_manual_state", return_value="ready"), \
                patch.object(appmod, "_pansou_manual_kick", return_value=None), \
                patch.dict(appmod._PANSOU_MAN_SNAP, {"mgX": snap}, clear=False):
            got = await appmod._await_pansou_target("mgX", req, timeout=2.0)
        self.assertIsNotNone(got)
        self.assertEqual(got["url"], snap["url"])
        self.assertFalse(got["m3u8"])

    async def test_folder_appends_pansou_card_at_end(self):
        m3u8 = dict(target("lzi::lzm3u8"), resolve=False, m3u8=True)
        with patch.object(appmod.store, "get_title_by_guid", return_value=self.b), \
                patch.object(appmod, "_start_folder_bind", return_value=None), \
                patch.object(appmod.store, "target_lines", return_value=[m3u8]), \
                patch.object(appmod.store, "list_episodes", return_value=["ep1"]), \
                patch.object(appmod.history, "resume_episode",
                             return_value=(None, 0)), \
                patch.object(appmod, "_pansou_available", return_value=True), \
                patch.object(appmod, "PANSOU_LINE",
                             "builtin-pansou::PanSou网盘高清"), \
                patch.object(appmod, "PANSOU_LABEL", "🎞️网盘高清（PanSou）"), \
                patch.object(appmod.store, "tv_episode_guids", return_value=["ep1"]):
            resp = await appmod._vod_line_folder(
                "og", {}, clientmod.Client(kind="web"))
        data = json.loads(resp.body)["data"]
        # 一张 CMS 来源卡 + 一张网盘卡
        self.assertEqual(data["total"], 2)
        self.assertTrue(
            appmod._is_pansou_line_name(
                appmod._parse_line_item_guid(data["list"][-1]["guid"])[1]))


class VodLineFolderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # 本组既有断言针对 CMS/PanSou；显式关闭新增小雅卡，消除本机配置与测试顺序依赖。
        xy_off = patch.object(appmod, "_xiaoya_available", return_value=False)
        xy_off.start()
        self.addCleanup(xy_off.stop)
        appmod._FOLDER_BIND_FUT.clear()
        appmod._FOLDER_FULL_FB.clear()
        appmod._FOLDER_FULL_TASKS.clear()
        appmod._FOLDER_FULL_TASK_SOURCES.clear()
        appmod._FOLDER_FULL_DONE.clear()
        appmod._FOLDER_SOURCE_SEEN.clear()
        appmod._FOLDER_DEGRADED_RETRY.clear()

    def test_folder_detail_falls_back_to_play_brief_after_restart(self):
        # 重启后 titles.json 重建不含净盘-only 片：目录详情不得透传官方
        # invalid sign，须用 folders/catalog 快照兜底出 Directory。
        fg = appmod._line_folder_guid("og-netdisk")
        with patch.object(appmod.store, "get_title_by_guid", return_value=None), \
                patch.object(appmod.chart_cache, "get_guid", return_value=None), \
                patch.object(appmod, "_play_brief",
                             return_value={"guid": "og-netdisk",
                                           "title": "给阿嬷的情书", "year": "2026"}):
            resp = appmod._vod_folder_detail(fg, clientmod.Client(kind="android"))
        self.assertIsNotNone(resp)
        data = json.loads(resp.body)["data"]
        self.assertEqual(data["type"], "Directory")
        self.assertEqual(data["guid"], fg)

    async def test_xiaoya_card_auto_appended_when_title_present(self):
        # 对接保存且自检通过、小雅索引确有同名同年资源时，二级墙自动追加小雅卡；
        # 卡 guid 为带线路身份的 line-item。
        appmod._XIAOYA_MAN_EPS.pop("og", None)
        with patch.object(appmod, "_xiaoya_available", return_value=True), \
                patch.object(appmod, "_pansou_available", return_value=False), \
                patch.object(appmod, "_start_folder_bind", return_value=None), \
                patch.object(appmod, "_xiaoya_title_available",
                             new=AsyncMock(return_value=True)), \
                patch.object(appmod.store, "get_title_by_guid",
                             return_value=brief()):
            resp = await appmod._vod_line_folder(
                "og", {}, clientmod.Client(kind="android"))
        rows = json.loads(resp.body)["data"]["list"]
        xy = [r for r in rows
              if (appmod._parse_line_item_guid(r["guid"]) or (None, None))[1]
              == appmod.XIAOYA_LINE]
        self.assertEqual(len(xy), 1)

    async def test_xiaoya_card_hidden_when_title_absent(self):
        # 小雅索引没有该片时不出卡：用户不再看到一张点进去必然 404 的幻影线。
        appmod._XIAOYA_MAN_EPS.pop("og", None)
        with patch.object(appmod, "_xiaoya_available", return_value=True), \
                patch.object(appmod, "_pansou_available", return_value=False), \
                patch.object(appmod, "_start_folder_bind", return_value=None), \
                patch.object(appmod, "_xiaoya_title_available",
                             new=AsyncMock(return_value=False)), \
                patch.object(appmod.store, "get_title_by_guid",
                             return_value=brief()):
            resp = await appmod._vod_line_folder(
                "og", {}, clientmod.Client(kind="android"))
        rows = json.loads(resp.body)["data"]["list"]
        xy = [r for r in rows
              if (appmod._parse_line_item_guid(r["guid"]) or (None, None))[1]
              == appmod.XIAOYA_LINE]
        self.assertEqual(xy, [])

    def test_first_level_chart_is_directory(self):
        row = appmod.chart_card({"guid": "og", "cat": "movie", "title": "蜘蛛侠：崭新之日",
                                  "year": "2026", "rating": 8.0, "cover": "https://img.test/p.jpg",
                                  "tags": [], "desc": ""})
        self.assertEqual(row["type"], "Directory")
        self.assertEqual(row["can_play"], 0)

    def test_movie_filter_does_not_hide_directory(self):
        item = {"guid": "og", "cat": "movie", "title": "蜘蛛侠：崭新之日",
                "year": "2026", "rating": 8.0, "cover": "https://img.test/p.jpg",
                "tags": [], "desc": ""}
        with patch.object(appmod.chart_cache, "items", return_value=[item]):
            rows = appmod._chart_rows_all({"tags": {"type": ["Movie"]}}, "movie")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["type"], "Directory")

    def test_folder_guid_is_idempotent_and_detail_is_directory(self):
        self.assertEqual(appmod._line_folder_guid("og"),
                         appmod._line_folder_guid(appmod._line_folder_guid("og")))
        b = brief()
        folder_guid = appmod._line_folder_guid("og")
        with patch.object(appmod.store, "get_title_by_guid", return_value=b):
            response = appmod._vod_folder_detail(folder_guid, clientmod.Client(kind="web"))
        data = json.loads(response.body)["data"]
        self.assertEqual(data["guid"], folder_guid)
        self.assertEqual(data["type"], "Directory")
        self.assertEqual(data["can_play"], 0)
        self.assertEqual(data["play_item_guid"], "")
        # Directory 卡也必须含列表模型必填字段，否则 App/TV 进二级目录就渲染失败
        for k in ("video_guid", "poster", "path", "lan", "runtime",
                  "single_child_guid", "file_name", "ts", "watched"):
            self.assertIn(k, data, f"folder 详情卡缺列表必填字段 {k}")
        self.assertTrue(data["video_guid"])

    def test_folder_play_info_uses_playback_envelope_not_bare_detail(self):
        # 回归：folder 的 play/info 不能把 item 详情对象直接当作播放信息返回；
        # 客户端在进入线路列表前就会因缺 playback 外层字段而解析失败。
        folder_guid = appmod._line_folder_guid("og")
        with patch.object(appmod.store, "get_title_by_guid", return_value=brief(tv=True)):
            response = appmod._vod_folder_play_info(
                folder_guid, clientmod.Client(kind="ios"))
        data = json.loads(response.body)["data"]
        for key in ("grand_guid", "guid", "parent_guid", "play_config", "ts",
                    "type", "video_guid", "audio_guid", "subtitle_guid",
                    "media_guid", "item", "direct_link_audio_index"):
            self.assertIn(key, data, f"folder play/info 缺播放外层字段 {key}")
        self.assertEqual(data["guid"], folder_guid)
        self.assertEqual(data["type"], "Directory")
        self.assertTrue(data["media_guid"])
        self.assertEqual(data["item"]["guid"], folder_guid)
        self.assertEqual(data["item"]["type"], "Directory")
        self.assertEqual(data["item"]["can_play"], 0)

    def test_folder_play_info_also_works_before_binding(self):
        # 冷片尚未绑定时，chart 目录同样返回完整 play/info，不退回官方透传。
        folder_guid = appmod._line_folder_guid("og")
        chart = {"guid": "og", "cat": "tv", "title": "冷片", "year": "2026",
                 "rating": 0.0, "cover": "https://img.test/p.jpg",
                 "tags": ["律政", "连续上榜3周"], "desc": ""}
        with patch.object(appmod.store, "get_title_by_guid", return_value=None), \
                patch.object(appmod.chart_cache, "get_guid", return_value=chart):
            response = appmod._vod_folder_play_info(
                folder_guid, clientmod.Client(kind="android"))
            detail = appmod._vod_folder_detail(
                folder_guid, clientmod.Client(kind="android"))
        data = json.loads(response.body)["data"]
        self.assertEqual(data["type"], "Directory")
        self.assertIsInstance(data["item"], dict)
        self.assertEqual(data["item"]["title"], "冷片")
        self.assertTrue(data["video_guid"])
        # 冷片 chart 的文字标签不能进入原生 genres（数字 ID 列表）契约
        self.assertEqual(data["item"]["genres"], [])
        self.assertEqual(json.loads(detail.body)["data"]["genres"], [])

    @unittest.skipUnless(hasattr(appmod, "guard_native_tag_list"),
                         "GUARD 特性仅完整构建")
    async def test_folder_tag_list_is_local_empty_filter_not_upstream(self):
        # 回归：line-folder 的 tag/list 必须本地返回空筛选条，透传官方会让 TV/盒子
        # 因未知 guid 的异常响应而整页“加载失败”。
        folder_guid = appmod._line_folder_guid("og")
        qs = ("parent_guid=" + folder_guid + "&is_favorite=0").encode()
        request = Request({"type": "http", "method": "GET",
                            "path": "/v/api/v1/tag/list", "query_string": qs,
                            "headers": [(b"user-agent",
                                         b"1.4.2 (com.trim.tv) okHttp/4.9.0")],
                            "app": appmod.app})
        called = {"upstream": False}

        async def fake_upstream(_req):
            called["upstream"] = True
            raise AssertionError("line-folder 不应透传官方")

        with patch.object(appmod, "forward_upstream", side_effect=fake_upstream):
            resp = await appmod.guard_native_tag_list(request)
        data = json.loads(resp.body)
        self.assertEqual(data["code"], 0)
        self.assertEqual(data["data"]["genres"], [])
        self.assertFalse(called["upstream"])

    async def test_tv_folder_keeps_tv_model_and_episode_count(self):
        b = brief(tv=True)
        with patch.object(appmod, "_provider_display",
                          lambda p: "暴风资源" if p == "baofeng" else p), \
                patch.object(appmod.store, "get_title_by_guid", return_value=b), \
                patch.object(appmod, "_start_folder_bind", return_value=None), \
                patch.object(appmod.store, "target_lines", return_value=[
                    target("baofeng::bfzym3u8"), target("lzi::lzm3u8")]), \
                patch.object(appmod.store, "list_episodes", return_value=["ep1"]), \
                patch.object(appmod.history, "resume_episode", return_value=(None, 0)):
            response = await appmod._vod_line_folder("og", {}, clientmod.Client(kind="web"))
        data = json.loads(response.body)["data"]
        self.assertEqual(data["total"], 2)
        self.assertEqual(data["mdb_category"], "TV")
        self.assertTrue(all(row["type"] == "TV" for row in data["list"]))
        self.assertTrue(all(row["number_of_episodes"] == 1 for row in data["list"]))
        self.assertTrue(data["list"][0]["title"].startswith("暴风资源｜"))
        parsed = appmod._parse_line_item_guid(data["list"][0]["guid"])
        self.assertEqual(parsed, ("og", "baofeng::bfzym3u8", 0))
        self.assertEqual(data["list"][0]["parent_guid"], appmod._line_folder_guid("og"))
        self.assertEqual(data["list"][0]["ancestor_guid"], appmod._line_folder_guid("og"))
        # 列表模型必填字段（缺失会导致 TV/盒子整库“加载失败”、iOS 卡片不渲染）
        required = ("video_guid", "poster", "path", "lan", "runtime",
                    "single_child_guid", "file_name", "ts", "watched")
        for k in required:
            self.assertIn(k, data["list"][0], f"线路卡缺列表必填字段 {k}")
        self.assertTrue(data["list"][0]["video_guid"])

    async def test_folder_aggregates_technical_lines_by_source(self):
        b = brief(tv=True)
        m3u8_line = dict(target("dytt::dyttm3u8"), resolve=False, m3u8=True)
        resolve_line = dict(target("dytt::dytt"), resolve=True, m3u8=False)
        with patch.object(appmod.store, "get_title_by_guid", return_value=b), \
                patch.object(appmod, "_start_folder_bind", return_value=None), \
                patch.object(appmod.store, "target_lines", return_value=[
                    resolve_line, m3u8_line]), \
                patch.object(appmod.store, "list_episodes", return_value=["ep1"]), \
                patch.object(appmod.history, "resume_episode", return_value=(None, 0)):
            response = await appmod._vod_line_folder("og", {}, clientmod.Client(kind="web"))
        data = json.loads(response.body)["data"]
        self.assertEqual(data["total"], 1)
        self.assertEqual(
            appmod._parse_line_item_guid(data["list"][0]["guid"])[1], "dytt::dyttm3u8")

    async def test_folder_episode_count_uses_all_guids_not_only_direct(self):
        # 回归：选中解析线（list_episodes 因 direct=False 返回空）时，
        # 卡片集数仍须按 tv_episode_guids 的真实集数显示，不能变 0。
        b = brief(tv=True)
        with patch.object(appmod.store, "get_title_by_guid", return_value=b), \
                patch.object(appmod, "_start_folder_bind", return_value=None), \
                patch.object(appmod.store, "target_lines", return_value=[
                    target("lzi::lzm3u8")]), \
                patch.object(appmod.store, "list_episodes", return_value=[]), \
                patch.object(appmod.store, "tv_episode_guids",
                             return_value=["ep1", "ep2", "ep3"]), \
                patch.object(appmod.history, "resume_episode",
                             return_value=(None, 0)):
            response = await appmod._vod_line_folder(
                "og", {}, clientmod.Client(kind="web"))
        data = json.loads(response.body)["data"]
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["list"][0]["number_of_episodes"], 3)

    def test_fixed_media_target_uses_exact_line(self):
        b = brief()
        with patch.object(appmod.store, "get_title_by_guid", return_value=b), \
                patch.object(appmod.store, "resolve_episode", return_value=target()):
            result = appmod._fixed_media_target(appmod._line_item_guid("og", "baofeng::bfzym3u8", 0))
        self.assertEqual(result["line"], "baofeng::bfzym3u8")
        self.assertTrue(result["_fixed_line"])

    async def test_fixed_cms_play_info_synthesizes_episode_from_brief_lines(self):
        # 红果 resolver 等固定 CMS 线路：集只在 brief.lines、store.episodes 未登记。
        # store.get_episode 空时不得透传官方 invalid sign（Web 首点出错/不自动下一集），
        # 须用 brief 线路集列表合成 Episode（与 episode_list 同源同序）。
        b = brief(tv=True)
        eg = episode_guid("og", "", 0)
        with patch.object(appmod.store, "get_title_by_guid", return_value=b), \
                patch.object(appmod.store, "resolve_episode", return_value=target()), \
                patch.object(appmod.store, "tv_episode_guids", return_value=[eg]), \
                patch.object(appmod.store, "list_episodes", return_value=[target()]), \
                patch.object(appmod.store, "get_episode", return_value=None):
            resp = appmod._vod_play_info(
                appmod._line_item_guid("og", "lzi::lzm3u8", 0),
                clientmod.Client(kind="web"))
            data = json.loads(resp.body)["data"]
        self.assertEqual(data["type"], "Episode")
        self.assertEqual(data["item"]["type"], "Episode")
        self.assertEqual(data["item"]["media_guid"],
                         ep_media_guid(eg, "lzi::lzm3u8"))
        self.assertEqual(data["item"]["episode_number"], 1)

    async def test_vod_play_info_keeps_original_history_identity(self):
        b = brief(tv=True)
        eg = episode_guid("og", "", 0)
        ep = {"ep_guid": eg, "online_guid": "og", "season_guid": "season-og",
              "index": 0, "season": 1, "title": b["title"], "ep_title": "第01集"}
        with patch.object(appmod.store, "get_title_by_guid", return_value=b), \
                patch.object(appmod.store, "resolve_episode", return_value=target()), \
                patch.object(appmod.store, "tv_episode_guids", return_value=[eg]), \
                patch.object(appmod.store, "list_episodes", return_value=[target()]), \
                patch.object(appmod.store, "get_episode", return_value=ep):
            # App/TV 端保持 TV 模型（原生选集/右下角集数契约不变）
            app_resp = appmod._vod_play_info(
                appmod._line_item_guid("og", "lzi::lzm3u8", 0),
                clientmod.Client(kind="android"))
            app_data = json.loads(app_resp.body)["data"]
            self.assertEqual(app_data["type"], "Episode")
            self.assertEqual(app_data["item"]["type"], "Episode")
            # 对外 guid/play_item_guid 必须带线路身份：App 起播后会用它再次请求
            # play/info/stream，若给基础集 guid 会解析回 CMS 通用 mg 丢线路。
            # 历史/ts 仍按基础集 guid 读取（_vod_play_info 内部 history.get(base_guid)）。
            self.assertEqual(app_data["guid"],
                             appmod._line_item_guid("og", "lzi::lzm3u8", 0,
                                                    episode=True))
            self.assertEqual(app_data["guid"], app_data["item"]["guid"])
            self.assertEqual(app_data["item"]["play_item_guid"],
                             appmod._line_item_guid("og", "lzi::lzm3u8", 0,
                                                    episode=True))
            self.assertEqual(app_data["media_guid"],
                             ep_media_guid(eg, "lzi::lzm3u8"))
            # App/TV 固定线路与官方 CMS 基础路径一致：number_of_episodes 保持 0，
            # 由 episode/list 统计真实集数；parent 指向 line-season 使选集锁本线路。
            self.assertEqual(app_data["item"]["number_of_episodes"], 0)
            self.assertEqual(app_data["item"]["parent_guid"],
                             appmod._line_season_guid("og", "lzi::lzm3u8", 1))
            self.assertEqual(app_data["parent_guid"],
                             appmod._line_season_guid("og", "lzi::lzm3u8", 1))
            self.assertEqual(app_data["item"]["episode_number"], 1)

    async def test_web_vod_play_info_uses_episode_shape_with_line_scoped_guids(self):
        # 回归：Web 只在 play/info 为 Episode 形状时显示选集入口；二级线路墙此前返回
        # TV 形状导致无「选集」。修复后 Web 用 Episode 形状且 guid 全部带固定线路身份，
        # 使选集链锁定本线路（不竞速、不串线）。
        b = brief(tv=True)
        eg = episode_guid("og", "", 0)
        ep = {"ep_guid": eg, "online_guid": "og", "season_guid": "season-og",
              "index": 0, "season": 1, "title": b["title"], "ep_title": "第01集"}
        line_guid = appmod._line_item_guid("og", "lzi::lzm3u8", 0, episode=True)
        with patch.object(appmod.store, "get_title_by_guid", return_value=b), \
                patch.object(appmod.store, "resolve_episode", return_value=target()), \
                patch.object(appmod.store, "get_episode", return_value=ep):
            resp = appmod._vod_play_info(line_guid, clientmod.Client(kind="web"))
        data = json.loads(resp.body)["data"]
        # 顶层与 item 都是 Episode，触发 Web 选集入口
        self.assertEqual(data["type"], "Episode")
        self.assertEqual(data["item"]["type"], "Episode")
        # 选集链 guid 带固定线路身份（点选集走 line-item/line-season，不透传官方）
        self.assertEqual(data["item"]["guid"], line_guid)
        self.assertEqual(data["item"]["parent_guid"],
                         appmod._line_season_guid("og", "lzi::lzm3u8", 1))
        self.assertEqual(data["media_guid"], ep_media_guid(eg, "lzi::lzm3u8"))
        self.assertEqual(data["item"]["media_guid"],
                         ep_media_guid(eg, "lzi::lzm3u8"))
        # 带线路 media guid 能反查回固定线路 target（锁定线路、不竞速）
        def _resolve(og, line, index):
            return target(line or "lzi::lzm3u8", index)
        with patch.object(appmod.store, "get_title_by_guid", return_value=b), \
                patch.object(appmod.store, "resolve_episode", side_effect=_resolve):
            tgt = appmod._fixed_media_target(line_guid, None)
        self.assertEqual(tgt["line"], "lzi::lzm3u8")

    async def test_cold_folder_waits_for_binding_to_avoid_empty_page(self):
        b = brief()
        with patch.object(appmod, "store") as store_mock, \
                patch.object(appmod, "ensure_folder_bound",
                             new=AsyncMock(return_value=b)) as ensure, \
                patch.object(appmod, "_start_folder_bind", return_value=None), \
                patch.object(appmod, "_FOLDER_SOURCE_SEEN", {"chart-og": appmod._FOLDER_SOURCE_HASH}):
            store_mock.get_title_by_guid.return_value = None
            store_mock.target_lines.return_value = [target("lzi::lzm3u8")]
            response = await appmod._vod_line_folder(
                "chart-og", {}, clientmod.Client(kind="web"))
        data = json.loads(response.body)["data"]
        self.assertEqual(data["total"], 1)
        ensure.assert_awaited_once()

    async def test_cold_folder_invokes_ensure_bound_and_clears_cooldown(self):
        # 冷片进入二级目录：必须触发 ensure_folder_bound 主动搜索绑定；
        # 仍未绑定时清掉短冷却，避免重进被 45s 冷却挡住持续空目录。
        called = {}

        async def fake_ensure(guid, force=False):
            called["guid"] = guid
            called["force"] = force
            return None

        with patch.object(appmod, "store") as store_mock, \
                patch.object(appmod, "ensure_folder_bound", side_effect=fake_ensure), \
                patch.object(appmod, "_CHART_FAILED_TS", {"chart-og": 1.0}), \
                patch.object(appmod, "_CHART_FAIL_LEVEL", {"chart-og": ""}), \
                patch.object(appmod.chart_cache, "get_guid",
                             return_value={"title": "小城良方"}), \
                patch.object(appmod.catalog, "find_brief_by_guid", return_value=None):
            store_mock.get_title_by_guid.return_value = None
            response = await appmod._vod_line_folder(
                "chart-og", {}, clientmod.Client(kind="android"))
        data = json.loads(response.body)["data"]
        # 未命中返回空列表（total=0），客户端保持加载中并自动重试，后台绑定命中出线路
        self.assertEqual(data["total"], 0)
        self.assertEqual(data["list"], [])
        self.assertEqual(called["guid"], "chart-og")
        self.assertNotIn("chart-og", appmod._CHART_FAILED_TS)
        self.assertNotIn("chart-og", appmod._CHART_FAIL_LEVEL)

    async def test_cold_folder_wait_constants_within_client_timeout(self):
        # 冷片前台最多4秒，后台同一producer继续补全，不能恢复旧25/65秒阻塞。
        self.assertLessEqual(appmod._FOLDER_BIND_WAIT, 4.0)
        self.assertLessEqual(appmod._FOLDER_DETAIL_BIND_WAIT, 4.0)
        self.assertLess(appmod._FOLDER_FAST_SOFT, appmod._FOLDER_BIND_WAIT)
        self.assertLessEqual(appmod._FOLDER_FAST_HARD, appmod._FOLDER_BIND_WAIT)

    async def test_ensure_folder_bound_searches_by_title_and_binds_guid(self):
        # 未绑定冷片：按片名快速搜索，命中同名同年结果后把身份换成该 guid 落库。
        g = "cold-og"
        picked = {"guid": "other", "title": "冷片", "year": "2026",
                  "lines": {"lzi::lzm3u8": [{"url": "https://x/1.m3u8"}]}}

        async def fake_agg(title, maxn, **kw):
            return aggregate_result([picked])

        with patch.object(appmod, "store") as store_mock, \
                patch.object(appmod, "_folder_title_hint", return_value="冷片"), \
                patch.object(appmod, "_aggregate_briefs", side_effect=fake_agg), \
                patch.object(appmod, "_norm_title", side_effect=lambda s: s), \
                patch.object(appmod, "schedule_prewarm_title"), \
                patch.object(appmod.chart_cache, "get_guid",
                             return_value={"title": "冷片", "year": "2026"}), \
                patch.object(appmod.catalog, "find_brief_by_guid",
                             return_value={"year": "2026"}):
            store_mock.get_title_by_guid.return_value = None
            store_mock.merge_source_results.return_value = {
                "accepted": True, "brief": dict(picked, guid=g), "sources": {}}
            out = await appmod.ensure_folder_bound(g)
        self.assertIsNotNone(out)
        store_mock.merge_source_results.assert_called()
        bound = store_mock.merge_source_results.call_args.args[4]
        self.assertEqual(bound["guid"], g)  # 身份换成请求的 folder guid
        appmod._FOLDER_BIND_FUT.clear()

    async def test_ensure_folder_bound_returns_existing_without_search(self):
        # 已绑定直接返回，不触发任何搜索。
        existing = {"guid": "hot-og", "title": "热片", "lines": {}}
        with patch.object(appmod.store, "get_title_by_guid", return_value=existing), \
                patch.object(appmod, "_aggregate_briefs") as agg, \
                patch.object(appmod, "_folder_sources_changed", return_value=False), \
                patch.object(appmod, "_FOLDER_FULL_DONE", {"hot-og"}), \
                patch.object(appmod, "_FOLDER_SOURCE_SEEN",
                             {"hot-og": appmod._FOLDER_SOURCE_HASH}):
            out = await appmod.ensure_folder_bound("hot-og")
        self.assertIs(out, existing)
        agg.assert_not_called()

    async def test_full_folder_refresh_bypasses_partial_cache_and_keeps_strict_match(self):
        existing = {"guid": "og", "title": "测试片", "year": "2026",
                    "lines": {"old::m3u8": [{"title": "正片", "url": "https://old/v"}]}}
        matches = [
            {"title": "测试片", "year": "2026",
             "lines": {"custom_new::m3u8": [{"title": "正片", "url": "https://new/v"}]}},
            {"title": "测试片续集", "year": "2026",
             "lines": {"wrong::m3u8": [{"title": "错片", "url": "https://wrong/v"}]}},
            {"title": "测试片", "year": "2027",
             "lines": {"wrong_year::m3u8": [{"title": "错年份", "url": "https://wrong/y"}]}},
            {"title": "测试片2027", "year": "2026",
             "lines": {"wrong_suffix_year::m3u8": [{"title": "错后缀年份", "url": "https://wrong/sy"}]}},
        ]
        with patch.object(appmod, "_FOLDER_FULL_FB", set()), \
                patch.object(appmod, "_FOLDER_FULL_DONE", set()), \
                patch.object(appmod.store, "get_title_by_guid", return_value=existing), \
                patch.object(appmod.store, "merge_source_results") as merge, \
                patch.object(appmod, "_aggregate_briefs",
                             new=AsyncMock(return_value=aggregate_result(matches))) as aggregate:
            merge.return_value = {"accepted": True, "brief": {"lines": {}}, "sources": {}}
            task = appmod._schedule_folder_full_fallback("og", "测试片", "2026", force=True)
            self.assertIsNotNone(task)
            await task
        self.assertTrue(aggregate.await_args.kwargs["refresh"])
        bound = merge.call_args.args[4]
        self.assertIn("custom_new::m3u8", bound["lines"])
        self.assertNotIn("wrong::m3u8", bound["lines"])
        self.assertNotIn("wrong_year::m3u8", bound["lines"])
        self.assertNotIn("wrong_suffix_year::m3u8", bound["lines"])

    def test_title_suffix_year_is_checked_on_both_sides(self):
        self.assertEqual(appmod._folder_title_rank(
            "测试片2026", "", {"title": "测试片2027", "year": ""}), 99)
        self.assertEqual(appmod._folder_title_rank(
            "测试片", "2026", {"title": "测试片2027", "year": "2026"}), 99)
        # 没有任何年份信号的同名结果继续沿用既有兼容策略，避免误伤缺元数据CMS。
        self.assertEqual(appmod._folder_title_rank(
            "测试片", "2026", {"title": "测试片", "year": ""}), 0)

    async def test_full_refresh_reuses_the_same_inflight_task(self):
        existing = {"guid": "og", "title": "测试片", "year": "2026",
                    "lines": {"old::m3u8": [{"title": "正片", "url": "https://old/v"}]}}
        incoming = {"title": "测试片", "year": "2026",
                    "lines": {"new-cms::m3u8": [{"title": "正片", "url": "https://new/v"}]}}
        release = asyncio.Event()

        async def search(*args, **kwargs):
            await release.wait()
            return aggregate_result([incoming])

        with patch.object(appmod, "_FOLDER_FULL_FB", set()), \
                patch.object(appmod, "_FOLDER_FULL_TASKS", {}), \
                patch.object(appmod, "_FOLDER_FULL_DONE", set()), \
                patch.object(appmod.store, "get_title_by_guid", return_value=existing), \
                patch.object(appmod.store, "merge_source_results") as merge, \
                patch.object(appmod, "_aggregate_briefs", side_effect=search) as aggregate:
            merge.return_value = {"accepted": True, "brief": {"lines": {}}, "sources": {}}
            first = appmod._schedule_folder_full_fallback("og", "测试片", "2026")
            second = appmod._schedule_folder_full_fallback("og", "测试片", "2026")
            self.assertIsNotNone(first)
            self.assertIs(first, second)
            release.set()
            await asyncio.gather(first, second)
        self.assertEqual(aggregate.await_count, 1)
        self.assertIn("new-cms::m3u8", merge.call_args.args[4]["lines"])

    async def test_new_source_starts_new_refresh_without_reusing_old_generation(self):
        existing = {"guid": "og", "title": "测试片", "year": "2026", "lines": {}}
        old_result = {"title": "测试片", "year": "2026",
                      "lines": {"old::m3u8": [{"title": "正片", "url": "https://old/v"}]}}
        new_result = {"title": "测试片", "year": "2026",
                      "lines": {"new-cms::m3u8": [{"title": "正片", "url": "https://new/v"}]}}
        sources = [{"id": "old", "api": "https://old.test/api.php", "enabled": 1}]
        old_wait = asyncio.get_running_loop().create_future()
        new_wait = asyncio.get_running_loop().create_future()
        calls = 0

        async def search(*args, **kwargs):
            nonlocal calls
            calls += 1
            return await (old_wait if calls == 1 else new_wait)

        old_hash = appmod._FOLDER_SOURCE_HASH
        self.addCleanup(setattr, appmod, "_FOLDER_SOURCE_HASH", old_hash)
        with patch.object(appmod.config, "enabled_sources", side_effect=lambda: sources), \
                patch.object(appmod, "_FOLDER_FULL_FB", set()), \
                patch.object(appmod, "_FOLDER_FULL_TASKS", {}), \
                patch.object(appmod, "_FOLDER_FULL_TASK_SOURCES", {}), \
                patch.object(appmod, "_FOLDER_FULL_DONE", set()), \
                patch.object(appmod, "_FOLDER_SOURCE_SEEN", {}) as seen, \
                patch.object(appmod.store, "get_title_by_guid", return_value=existing), \
                patch.object(appmod.store, "merge_source_results") as merge, \
                patch.object(appmod, "_aggregate_briefs", side_effect=search) as aggregate:
            # beta.8 契约：0 行落库不锁卡，故这里给 1 行真实线路，
            # 让"新源换代必须锁到当前 source_hash"这条断言仍然成立；
            # "0 行不锁卡"由 test_zero_line_commit_does_not_lock_folder 钉住。
            merge.return_value = {
                "accepted": True, "sources": {},
                "brief": {"lines": {"new-cms::m3u8": [
                    {"title": "正片", "url": "https://new/v"}]}}}
            appmod._FOLDER_SOURCE_HASH = ""
            old_task = appmod._schedule_folder_full_fallback("og", "测试片", "2026")
            sources.append({"id": "new-cms", "api": "https://new.test/api.php", "enabled": 1})
            new_task = appmod._schedule_folder_full_fallback("og", "测试片", "2026")
            self.assertIsNot(old_task, new_task)
            current_hash = appmod._FOLDER_SOURCE_HASH
            new_wait.set_result(aggregate_result([new_result]))
            await new_task
            self.assertEqual(seen["og"], current_hash)
            old_wait.set_result(aggregate_result([old_result]))
            await old_task
            self.assertEqual(seen["og"], current_hash)
        self.assertEqual(aggregate.await_count, 2)
        self.assertEqual(merge.call_count, 2)
        self.assertTrue(all(call.kwargs["wait_complete"] for call in aggregate.await_args_list))

    async def test_zero_line_commit_does_not_lock_folder(self):
        """0 行落库不许锁卡（beta.8 P0：抓到又丢必须留待重试）。"""
        existing = {"guid": "og0", "title": "测试片", "year": "2026", "lines": {}}
        result = {"title": "测试片", "year": "2026",
                  "lines": {"new-cms::m3u8": [
                      {"title": "正片", "url": "https://new/v"}]}}
        sources = [{"id": "new-cms", "api": "https://new.test/api.php", "enabled": 1}]
        old_hash = appmod._FOLDER_SOURCE_HASH
        self.addCleanup(setattr, appmod, "_FOLDER_SOURCE_HASH", old_hash)
        with patch.object(appmod.config, "enabled_sources",
                          side_effect=lambda: sources), \
                patch.object(appmod, "_FOLDER_FULL_FB", set()), \
                patch.object(appmod, "_FOLDER_FULL_TASKS", {}), \
                patch.object(appmod, "_FOLDER_FULL_TASK_SOURCES", {}), \
                patch.object(appmod, "_FOLDER_FULL_DONE", set()) as done, \
                patch.object(appmod, "_FOLDER_SOURCE_SEEN", {}) as seen, \
                patch.object(appmod.store, "get_title_by_guid",
                             return_value=existing), \
                patch.object(appmod.store, "merge_source_results") as merge, \
                patch.object(appmod, "_aggregate_briefs",
                             return_value=aggregate_result([result])):
            merge.return_value = {"accepted": True, "brief": {"lines": {}},
                                  "sources": {}}
            appmod._FOLDER_SOURCE_HASH = ""
            await appmod._schedule_folder_full_fallback("og0", "测试片", "2026")
            self.assertNotIn("og0", seen)
            self.assertNotIn("og0", done)

    async def test_old_aggregate_cannot_overwrite_new_source_cache_or_future(self):
        sources = [{"id": "old", "api": "https://old.test/api.php", "enabled": 1}]
        old_wait = asyncio.get_running_loop().create_future()
        new_wait = asyncio.get_running_loop().create_future()
        started = asyncio.Event()
        calls = 0

        async def search(*args, **kwargs):
            nonlocal calls
            calls += 1
            started.set()
            return await (old_wait if calls == 1 else new_wait)

        old_hash = appmod._FOLDER_SOURCE_HASH
        self.addCleanup(setattr, appmod, "_FOLDER_SOURCE_HASH", old_hash)
        with patch.object(appmod.config, "enabled_sources", side_effect=lambda: sources), \
                patch.object(appmod, "_AGG_CACHE", {}) as cache, \
                patch.object(appmod, "_AGG_INFLIGHT", {}) as inflight, \
                patch.object(appmod, "_AGG_PROGRESS", {}), \
                patch.object(appmod.store, "remember_merged"), \
                patch.object(appmod.providers, "search_all", side_effect=search):
            appmod._FOLDER_SOURCE_HASH = ""
            old_task = asyncio.create_task(appmod._aggregate_briefs("测试片", wait_complete=True))
            await asyncio.wait_for(started.wait(), timeout=1)
            sources.append({"id": "new", "api": "https://new.test/api.php", "enabled": 1})
            appmod._folder_sources_changed()
            new_task = asyncio.create_task(appmod._aggregate_briefs("测试片", wait_complete=True))
            new_wait.set_result([])
            await new_task
            key = appmod._aggregate_key("测试片")
            marker = {"marker": "new-generation"}
            cache[key] = (time.monotonic(), marker)
            newer_future = asyncio.create_task(asyncio.sleep(60))
            inflight[key] = newer_future
            old_wait.set_result([])
            await old_task
            self.assertIs(cache[key][1], marker)
            self.assertIs(inflight[key], newer_future)
            newer_future.cancel()
            await asyncio.gather(newer_future, return_exceptions=True)

    async def test_refresh_failure_does_not_leak_future_exception(self):
        loop = asyncio.get_running_loop()
        previous_handler = loop.get_exception_handler()
        warnings = []
        loop.set_exception_handler(lambda _loop, context: warnings.append(context))
        self.addCleanup(loop.set_exception_handler, previous_handler)
        with patch.object(appmod.config, "enabled_sources",
                          return_value=[{"id": "cms", "api": "https://cms.test"}]), \
                patch.object(appmod, "_AGG_CACHE", {}), \
                patch.object(appmod, "_AGG_INFLIGHT", {}), \
                patch.object(appmod, "_AGG_PARTIAL", {}), \
                patch.object(appmod, "_AGG_PROGRESS", {}), \
                patch.object(appmod.providers, "search_all",
                             new=AsyncMock(side_effect=RuntimeError("boom"))):
            result = await appmod._aggregate_briefs("测试片", refresh=True)
            await asyncio.sleep(0)
        self.assertTrue(result.get("final"))
        self.assertFalse(result.get("complete"))
        self.assertIn("RuntimeError", result.get("producer_error", ""))
        self.assertEqual(warnings, [])

    async def test_first_old_folder_after_source_change_waits_for_new_lines(self):
        original = dict(brief())
        original["lines"] = {"old::m3u8": [{"title": "正片", "url": "https://old/v"}]}
        merged = dict(original)
        merged["lines"] = dict(original["lines"],
                               **{"new-cms::m3u8": [{"title": "正片", "url": "https://new/v"}]})
        current = {"brief": original}
        fut = asyncio.get_running_loop().create_future()

        async def finish():
            await asyncio.sleep(0.01)
            current["brief"] = merged
            fut.set_result(merged)

        def start(_guid, force=False):
            appmod._folder_sources_changed()
            return fut

        old_hash = appmod._FOLDER_SOURCE_HASH
        self.addCleanup(setattr, appmod, "_FOLDER_SOURCE_HASH", old_hash)
        pending = asyncio.create_task(finish())
        with patch.object(appmod, "_FOLDER_SOURCE_SEEN", {"og": "old-source"}), \
                patch.object(appmod.config, "enabled_sources",
                             return_value=[{"id": "new", "api": "https://new.test/api.php"}]), \
                patch.object(appmod.store, "get_title_by_guid",
                             side_effect=lambda _guid: current["brief"]), \
                patch.object(appmod.store, "target_lines",
                             side_effect=lambda _brief: [target(line) for line in current["brief"]["lines"]]), \
                patch.object(appmod, "_start_folder_bind", side_effect=start), \
                patch.object(appmod.chart_cache, "is_chart_guid", return_value=True), \
                patch.object(appmod, "_vod_resume_index", return_value=0), \
                patch.object(appmod, "_vod_pansou_card", return_value=None):
            appmod._FOLDER_SOURCE_HASH = "old-source"
            response = await appmod._vod_line_folder(
                "og", {}, clientmod.Client(kind="ios"))
        await pending
        self.assertTrue(fut.done())
        self.assertEqual(response.status_code, 200)
        self.assertIn("new-cms｜", response.body.decode())

    async def test_new_cms_revision_reopens_completed_folder_with_many_providers(self):
        old_hash = appmod._FOLDER_SOURCE_HASH
        self.addCleanup(setattr, appmod, "_FOLDER_SOURCE_HASH", old_hash)
        sources = [{"id": "old", "api": "https://old.test/api.php", "enabled": 1}]
        with patch.object(appmod.config, "enabled_sources", return_value=sources):
            appmod._FOLDER_SOURCE_HASH = ""
            self.assertTrue(appmod._folder_sources_changed())
            self.assertFalse(appmod._folder_sources_changed())
        existing = {"guid": "og", "title": "测试片", "year": "2026",
                    "lines": {f"old{i}::m3u8": [{"title": "正片", "url": f"https://old/{i}"}]
                              for i in range(7)}}
        added = sources + [{"id": "new-cms", "api": "https://new.test/api.php", "enabled": 1}]
        incoming = {"title": "测试片", "year": "2026",
                    "lines": {"new-cms::m3u8": [{"title": "正片", "url": "https://new/v"}]}}
        with patch.object(appmod.config, "enabled_sources", return_value=added), \
                patch.object(appmod, "_FOLDER_FULL_FB", set()), \
                patch.object(appmod, "_FOLDER_FULL_DONE", {"og"}), \
                patch.object(appmod, "_AGG_CACHE", {"partial": (1.0, [])}) as cache, \
                patch.object(appmod.store, "get_title_by_guid", return_value=existing), \
                patch.object(appmod.store, "merge_source_results") as merge, \
                patch.object(appmod, "_aggregate_briefs",
                             new=AsyncMock(return_value=aggregate_result([incoming]))) as aggregate:
            merge.return_value = {"accepted": True, "brief": dict(incoming, guid="og"),
                                  "sources": {}}
            task = appmod._start_folder_bind("og")
            self.assertFalse(task.done())
            await task
        self.assertFalse(cache)  # 新源版本使部分聚合缓存与旧完成标记失效。
        self.assertFalse(aggregate.await_args.kwargs["refresh"])
        self.assertTrue(all(call.kwargs["refresh"] is False
                            for call in aggregate.await_args_list))
        self.assertTrue(any("new-cms::m3u8" in call.args[4]["lines"]
                            for call in merge.call_args_list))
        # 第二部旧影片也不能被全局“配置已检查过”跳过；同一代仍join唯一producer。
        second = dict(existing, guid="og2")
        with patch.object(appmod.config, "enabled_sources", return_value=added), \
                patch.object(appmod.store, "get_title_by_guid", return_value=second), \
                patch.object(appmod.store, "merge_source_results") as second_merge, \
                patch.object(appmod, "_aggregate_briefs",
                             new=AsyncMock(return_value=aggregate_result([incoming]))) as second_aggregate:
            second_merge.return_value = {"accepted": True, "brief": dict(incoming, guid="og2"),
                                         "sources": {}}
            second_task = appmod._start_folder_bind("og2")
            self.assertFalse(second_task.done())
            await second_task
        self.assertFalse(second_aggregate.await_args.kwargs["refresh"])

    async def test_folder_waits_for_source_refresh_before_building_cards(self):
        original = dict(brief())
        original["lines"] = {"old::m3u8": [{"title": "正片", "url": "https://old/v"}]}
        merged = dict(original)
        merged["lines"] = dict(original["lines"],
                               **{"new-cms::m3u8": [{"title": "正片", "url": "https://new/v"}]})
        current = {"brief": original}
        fut = asyncio.get_running_loop().create_future()

        async def finish():
            await asyncio.sleep(0.01)
            current["brief"] = merged
            fut.set_result(merged)

        pending = asyncio.create_task(finish())
        old_hash = appmod._FOLDER_SOURCE_HASH
        self.addCleanup(setattr, appmod, "_FOLDER_SOURCE_HASH", old_hash)
        with patch.object(appmod, "_FOLDER_SOURCE_SEEN", {"og": "old-source"}), \
                patch.object(appmod.config, "enabled_sources",
                             return_value=[{"id": "new", "api": "https://new.test/api.php"}]), \
                patch.object(appmod.store, "get_title_by_guid",
                          side_effect=lambda _guid: current["brief"]), \
                patch.object(appmod.store, "target_lines",
                             side_effect=lambda _brief: [target(line) for line in current["brief"]["lines"]]), \
                patch.object(appmod, "_start_folder_bind", return_value=fut), \
                patch.object(appmod.chart_cache, "is_chart_guid", return_value=True), \
                patch.object(appmod, "_vod_resume_index", return_value=0), \
                patch.object(appmod, "_vod_pansou_card", return_value=None):
            appmod._FOLDER_SOURCE_HASH = "old-source"
            response = await appmod._vod_line_folder(
                "og", {}, clientmod.Client(kind="ios"))
        await pending
        data = json.loads(response.body)["data"]
        self.assertEqual(data["total"], 2)
        identities = []
        for row in data["list"]:
            identity = row["guid"].split(":", 1)[1]
            identities.append(base64.urlsafe_b64decode(
                identity + "=" * (-len(identity) % 4)).decode())
        self.assertTrue(any("new-cms::m3u8" in identity for identity in identities))

    async def test_cancelling_folder_request_does_not_cancel_shared_refresh(self):
        fut = asyncio.get_running_loop().create_future()
        # 有在途刷新且尚未跑够 LKG 年龄时，请求仍会 join 这份共享 future；
        # 取消请求只能取消等待者，不能取消共享刷新本身。
        appmod._FOLDER_FULL_TASKS["og"] = fut
        appmod._FOLDER_FULL_START["og"] = appmod._clock.monotonic()
        self.addCleanup(appmod._FOLDER_FULL_TASKS.pop, "og", None)
        self.addCleanup(appmod._FOLDER_FULL_START.pop, "og", None)
        with patch.object(appmod.store, "get_title_by_guid", return_value=brief()), \
                patch.object(appmod.store, "target_lines", return_value=[target()]), \
                patch.object(appmod, "_start_folder_bind", return_value=fut), \
                patch.object(appmod.chart_cache, "is_chart_guid", return_value=True), \
                patch.object(appmod, "_vod_resume_index", return_value=0), \
                patch.object(appmod, "_vod_pansou_card", return_value=None):
            pending = asyncio.create_task(appmod._vod_line_folder(
                "og", {}, clientmod.Client(kind="ios")))
            await asyncio.sleep(0)
            pending.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await pending
        self.assertFalse(fut.cancelled())
        self.assertFalse(fut.done())
        fut.set_result(brief())
        await asyncio.sleep(0)

    def test_folder_picker_accepts_year_language_suffix_rejects_contains(self):
        # 资源站常把片名写成《美人余2026》《璀璨之城粤语》，二级目录应能匹配；
        # 但《突如其来》绝不能误绑《突如其来的假期》。
        year_brief = {"title": "美人余2026", "year": "2026", "lines": {"a": [1]}}
        lang_brief = {"title": "璀璨之城粤语", "year": "2026", "lines": {"a": [1]}}
        wrong_brief = {"title": "突如其来的假期", "year": "", "lines": {"a": [1]}}
        self.assertIsNotNone(
            appmod._pick_folder_brief("美人余", "", [year_brief]))
        self.assertIsNotNone(
            appmod._pick_folder_brief("璀璨之城", "", [lang_brief]))
        self.assertIsNone(
            appmod._pick_folder_brief("突如其来", "", [wrong_brief]))

    async def test_ensure_folder_bound_fast_miss_schedules_full_fallback(self):
        # 快源短软超时未命中：本次返回 None，但调度后台全源兜底，刷新即有。
        g = "fast-miss-og"
        with patch.object(appmod, "_folder_title_hint", return_value="冷片"), \
                patch.object(appmod, "_aggregate_briefs",
                             new=AsyncMock(return_value=aggregate_result([]))), \
                patch.object(appmod, "_norm_title", side_effect=lambda s: s), \
                patch.object(appmod, "schedule_prewarm_title"), \
                patch.object(appmod.chart_cache, "get_guid",
                             return_value={"title": "冷片", "year": ""}), \
                patch.object(appmod.catalog, "find_brief_by_guid",
                             return_value=None), \
                patch.object(appmod, "_schedule_folder_full_fallback") as fb:
            store_mock = patch.object(appmod.store, "get_title_by_guid",
                                      return_value=None)
            store_mock.start()
            self.addCleanup(store_mock.stop)
            out = await appmod.ensure_folder_bound(g)
        self.assertIsNone(out)
        fb.assert_called_once()
        self.assertEqual(fb.call_args[0][0], g)
        appmod._FOLDER_BIND_FUT.clear()
        appmod._FOLDER_FULL_FB.clear()

    async def test_ensure_folder_bound_fast_miss_schedules_background_fallback(self):
        # 快源未命中：先在实时预算剩余窗口内补一次全源，仍无则调度后台全源兜底，
        # 全程受 _FOLDER_BIND_WAIT 总预算约束（不拖过客户端超时）；用户重进即有。
        g = "fast-miss-bg-og"
        agg_calls = []

        async def fake_agg(keyword, maxn, **kw):
            agg_calls.append(kw)
            return aggregate_result([])  # 同一producer最终无命中

        with patch.object(appmod, "_folder_title_hint", return_value="冷片"), \
                patch.object(appmod, "_aggregate_briefs", side_effect=fake_agg), \
                patch.object(appmod, "_norm_title", side_effect=lambda s: s), \
                patch.object(appmod, "schedule_prewarm_title"), \
                patch.object(appmod.chart_cache, "get_guid",
                             return_value={"title": "冷片", "year": ""}), \
                patch.object(appmod.catalog, "find_brief_by_guid",
                             return_value=None), \
                patch.object(appmod, "_schedule_folder_full_fallback") as fb, \
                patch.object(appmod.store, "get_title_by_guid", return_value=None), \
                patch.object(appmod.store, "remember_merged"):
            out = await appmod.ensure_folder_bound(g)
        self.assertIsNone(out)
        # 唯一producer完成即返回；后台full task继续join，不再实时二次扇出。
        self.assertEqual(len(agg_calls), 1)
        self.assertTrue(agg_calls[0].get("fast_only"))
        # 实时预算耗尽仍无，后台全源兜底被调度
        fb.assert_called_once()
        appmod._FOLDER_BIND_FUT.clear()

    async def test_fast_resolve_skips_full_fallback_when_fast_misses(self):
        # 快速模式（folder/预取）：快源未中不得再做 25s 全源兜底，避免单飞任务被
        # 长兜底占住、二级目录复用后拖到 App 网关超时。播放链路仍走常规（含兜底）。
        appmod._chart_resolving.clear()
        appmod._CHART_FULL_FALLBACK.clear()
        appmod._CHART_FAILED_TS.pop("chart-og", None)
        agg_calls = []

        async def fake_agg(title, maxn, **kw):
            agg_calls.append(kw)
            return []  # 快源无命中

        item = {"title": "冷片", "cat": "movie"}
        with patch.object(appmod, "store") as store_mock, \
                patch.object(appmod.chart_cache, "get_guid", return_value=item), \
                patch.object(appmod, "_aggregate_briefs", side_effect=fake_agg), \
                patch.object(appmod, "_best_chart_brief", return_value=None), \
                patch.object(appmod, "_schedule_full_fallback") as sched, \
                patch.object(appmod, "_chart_prefetch_sem",
                             return_value=__import__("asyncio").Semaphore(6)):
            store_mock.get_title_by_guid.return_value = None
            fut = appmod.start_resolve_chart(
                "chart-og", fast_soft_timeout=2.0, fast_skip_fallback=True)
            self.assertIsNotNone(fut)
            await fut
            sched.assert_called_once_with("chart-og")
        # 只调用一次快源聚合，没有第二次全源兜底
        self.assertEqual(len(agg_calls), 1)
        self.assertTrue(agg_calls[0].get("fast_only"))

    async def test_fast_miss_schedules_background_full_fallback(self):
        # 快速模式快源未中：不阻塞当前请求，但要调度后台完整绑定，刷新即可命中。
        appmod._chart_resolving.clear()
        appmod._CHART_FULL_FALLBACK.clear()
        appmod._CHART_FAILED_TS.pop("chart-og", None)
        scheduled = []

        def cap(guid):
            scheduled.append(guid)

        item = {"title": "冷片", "cat": "movie"}
        with patch.object(appmod, "store") as store_mock, \
                patch.object(appmod.chart_cache, "get_guid", return_value=item), \
                patch.object(appmod, "_aggregate_briefs",
                             new=AsyncMock(return_value=[])), \
                patch.object(appmod, "_best_chart_brief", return_value=None), \
                patch.object(appmod, "_schedule_full_fallback", side_effect=cap), \
                patch.object(appmod, "_chart_prefetch_sem",
                             return_value=__import__("asyncio").Semaphore(6)):
            store_mock.get_title_by_guid.return_value = None
            fut = appmod.start_resolve_chart(
                "chart-og", fast_soft_timeout=2.0, fast_skip_fallback=True)
            await fut
        self.assertEqual(scheduled, ["chart-og"])
        # 真实调度函数应可去重（同一 guid 不重复入队）
        # 去重靠 _CHART_FULL_FALLBACK 里先占位：任务一旦跑起来（resolve_chart 是 mock，
        # 立刻完成）占位就会被 finally 清掉，所以这里截住 _bg_task，只验证「只入队一次 +
        # 占位存在于在途期」，避免全量跑时的调度时序竞争。
        appmod._CHART_FULL_FALLBACK.clear()
        spawned = []
        with patch.object(appmod, "resolve_chart", new=AsyncMock()), \
                patch.object(appmod, "_bg_task",
                             side_effect=lambda coro: spawned.append(coro)):
            appmod._schedule_full_fallback("g1")
            appmod._schedule_full_fallback("g1")
        self.assertEqual(appmod._CHART_FULL_FALLBACK, {"g1"})
        self.assertEqual(len(spawned), 1)
        for coro in spawned:
            coro.close()
        appmod._CHART_FULL_FALLBACK.clear()

    async def test_fixed_line_tv_exposes_seasons_and_line_scoped_episodes(self):
        b = brief(tv=True)
        folder_guid = appmod._line_folder_guid("og")
        line_guid = appmod._line_item_guid("og", "lzi::lzm3u8", 0)
        season_guid = appmod._line_season_guid("og", "lzi::lzm3u8", 1)
        with patch.object(appmod.store, "get_title_by_guid", return_value=b), \
                patch.object(appmod.store, "get_season", return_value={
                    "online_guid": "og", "season": 1}), \
                patch.object(appmod.inj, "season_list", return_value=[{
                    "guid": season_guid, "type": "Season", "title": "第1季",
                    "parent_guid": "og"}]), \
                patch.object(appmod.inj, "episode_list", return_value=[{
                    "guid": "ep1", "type": "Episode", "title": "第01集",
                    "episode_number": 1, "media_guid": "old-media",
                    "video_guid": "old-video"}]), \
                patch.object(appmod, "_load_t4_detail", new=AsyncMock(return_value=None)):
            request = Request({"type": "http", "method": "GET",
                               "path": f"/v/api/v1/season/list/{line_guid}",
                               "query_string": b"", "headers": [], "app": appmod.app})
            seasons = json.loads((await appmod.season_list_route(line_guid, request)).body)["data"]
            episodes = json.loads((await appmod.episode_list_route(line_guid, request)).body)["data"]
        self.assertEqual(seasons[0]["guid"], season_guid)
        self.assertEqual(episodes[0]["parent_guid"], season_guid)
        # 集卡带 "|ep" 标记：Web 集页按 item.type 校验路由类型（#140）
        self.assertEqual(episodes[0]["guid"],
                         appmod._line_item_guid("og", "lzi::lzm3u8", 0, 1, True))
        self.assertTrue(appmod._line_item_is_episode(episodes[0]["guid"]))
        self.assertEqual(episodes[0]["media_guid"],
                         ep_media_guid("ep1", "lzi::lzm3u8"))

    def test_fixed_media_target_resolves_line_season_to_first_episode(self):
        # 回归：line-season guid 也须能解析为固定线路目标（第0集），
        # 否则播放页对季节点请求 stream/list 返回空，右下角集数/选集入口消失。
        b = brief(tv=True)
        season_guid = appmod._line_season_guid("og", "lzi::lzm3u8", 1)
        with patch.object(appmod.store, "get_title_by_guid", return_value=b), \
                patch.object(appmod.store, "resolve_episode",
                             return_value=target("lzi::lzm3u8")):
            t = appmod._fixed_media_target(season_guid, None)
        self.assertIsNotNone(t)
        self.assertEqual(t["line"], "lzi::lzm3u8")
        self.assertEqual(t["index"], 0)

    async def test_season_card_keeps_cms_wrapper_shape(self):
        # 普通 CMS 合成季卡必须保持 v1.0.0 负载形状：集数报 0、can_play=None，
        # 由客户端从 episode/list 自行统计；给真实集数/可播放会让飞牛 Web
        # 把包装季当真实季而隐藏集列表。
        b = brief(tv=True)
        season = {"guid": "season-1", "season": 1,
                  "episode_guids": ["e1", "e2", "e3"]}
        with patch.object(appmod.store, "get_title_by_guid", return_value=b):
            row = appmod.inj.season_item(b, season)
        self.assertEqual(row["type"], "Season")
        self.assertIsNone(row["can_play"])
        self.assertEqual(row["number_of_episodes"], 0)

    async def test_line_season_detail_reports_real_episode_count(self):
        # 回归：季卡详情必须给真实集数（普通 CMS 片此前被硬编码为 0，
        # 飞牛 Web 不会自行统计，导致季卡不显示集数聚合）。
        b = brief(tv=True)
        season_guid = appmod._line_season_guid("og", "lzi::lzm3u8", 1)
        season_row = {"guid": "season-og", "type": "Season",
                      "title": "第1季", "season_number": 1,
                      "number_of_episodes": 3, "parent_guid": "og"}
        with patch.object(appmod.store, "get_title_by_guid", return_value=b), \
                patch.object(appmod.inj, "is_tv", return_value=True), \
                patch.object(appmod.inj, "season_list", return_value=[season_row]):
            resp = appmod._vod_line_season_detail(
                season_guid, clientmod.Client(kind="web"))
        data = json.loads(resp.body)["data"]
        self.assertEqual(data["type"], "Season")
        self.assertEqual(data["number_of_episodes"], 3)
        self.assertEqual(data["guid"], season_guid)

    async def test_post_stream_list_supports_fixed_line_card(self):
        b = brief(tv=True)
        line_guid = appmod._line_item_guid("og", "lzi::lzm3u8", 0)
        ep = {"ep_guid": "ep1", "online_guid": "og", "season_guid": "season-og",
              "index": 0, "title": b["title"], "ep_title": "第01集"}

        async def receive():
            return {"type": "http.request", "body": json.dumps(
                {"guid": line_guid}).encode()}

        request = Request({"type": "http", "method": "POST",
                           "path": "/v/api/v1/stream/list", "query_string": b"",
                           "headers": [], "app": appmod.app}, receive)
        fixed_target = dict(target("lzi::lzm3u8"), online_guid="og",
                            ep_guid="ep1", kind="episode", _fixed_line=True)
        with patch.object(appmod, "_fixed_media_target", return_value=fixed_target), \
                patch.object(appmod.store, "get_title_by_guid", return_value=b), \
                patch.object(appmod.store, "tv_episode_guids", return_value=["ep1"]), \
                patch.object(appmod.store, "get_episode", return_value=ep), \
                patch.object(appmod.inj, "episode_stream_list", return_value={
                    "files": [{"guid": "file1", "can_play": 1}],
                    "video_streams": [{"media_guid": "media1"}],
                    "audio_streams": [], "subtitle_streams": []}), \
                patch.object(appmod, "_warm_playlist", new=MagicMock()):
            response = await appmod.stream_list_post(request)
        data = json.loads(response.body)["data"]
        self.assertEqual(response.status_code, 200)
        self.assertEqual(data["files"][0]["can_play"], 1)
        self.assertEqual(data["video_streams"][0]["media_guid"],
                         ep_media_guid("ep1", "lzi::lzm3u8"))

    async def test_stream_list_supports_fixed_line_card(self):
        b = brief(tv=True)
        line_guid = appmod._line_item_guid("og", "lzi::lzm3u8", 0)
        ep = {"ep_guid": "ep1", "online_guid": "og", "season_guid": "season-og",
              "index": 0, "title": b["title"], "ep_title": "第01集"}
        fixed_target = dict(target("lzi::lzm3u8"), online_guid="og",
                            ep_guid="ep1", kind="episode", _fixed_line=True)
        with patch.object(appmod, "_fixed_media_target", return_value=fixed_target), \
                patch.object(appmod.store, "get_title_by_guid", return_value=b), \
                patch.object(appmod.store, "tv_episode_guids", return_value=["ep1"]), \
                patch.object(appmod.store, "get_episode", return_value=ep), \
                patch.object(appmod.inj, "episode_stream_list", return_value={
                    "files": [{"guid": "file1", "can_play": 1}],
                    "video_streams": [{"media_guid": "media1"}],
                    "audio_streams": [], "subtitle_streams": []}), \
                patch.object(appmod, "_warm_playlist", new=MagicMock()):
            response = await appmod.stream_list(line_guid, Request(
                {"type": "http", "method": "GET", "path": "/v/api/v1/stream/list/x",
                 "query_string": b"", "headers": [], "app": appmod.app}))
        data = json.loads(response.body)["data"]
        self.assertEqual(data["files"][0]["can_play"], 1)
        self.assertEqual(data["video_streams"][0]["media_guid"],
                         ep_media_guid("ep1", "lzi::lzm3u8"))

    async def test_play_play_fixed_line_has_no_auto_and_ignores_other_bitrate(self):
        b = brief()
        guid = appmod._line_item_guid("og", "baofeng::bfzym3u8", 0)
        async def receive():
            return {"type": "http.request", "body": json.dumps(
                {"media_guid": guid, "bitrate": 1}).encode()}
        request = Request({"type": "http", "method": "POST", "path": "/v/api/v1/play/play",
                           "query_string": b"", "headers": [], "app": appmod.app}, receive)
        with patch.object(appmod.store, "get_title_by_guid", return_value=b), \
                patch.object(appmod.store, "resolve_episode", return_value=target()), \
                patch.object(appmod, "_line_choices", return_value=[target(), target("lzi::lzm3u8")]), \
                patch.object(appmod, "_guess_wrapper", return_value=("HLS", True)), \
                patch.object(appmod, "_warm_preset_lines"), \
                patch.object(appmod, "_warm_playlist", new=MagicMock()):
            response = await appmod.play_play(request)
        data = json.loads(response.body)["data"]
        self.assertIn("line=baofeng%3A%3Abfzym3u8", data["play_link"])
        self.assertNotIn("auto=1", data["play_link"])


    def _season_req(self, ua_kind):
        ua = {"web": "Mozilla/5.0 trimemedia-web Chrome",
              "android": "Dalvik/2.1.0 (Linux; U; Android 15; V2203A) okhttp/4.12"}[ua_kind]
        return Request({"type": "http", "method": "GET",
                        "path": "/v/api/v1/season/list/x",
                        "query_string": b"",
                        "headers": [(b"user-agent", ua.encode())],
                        "app": appmod.app})

    async def test_web_season_card_playable_with_real_count_android_keeps_wrapper(self):
        # 回归：飞牛 Web 不展开 can_play=null/集数0 的包装季，导致剧集不显示；
        # 真机实测 App 选集入口 likewise 以季卡集数>0 判定是否拉 episode/list
        # （CMS 基础路径报真实集数有选集、固定线路报 0 无选集），故 App 季卡也报
        # 真实集数；can_play 仍保持 App 包装 null（不使季卡本身可点播放）。
        b = brief(tv=True)
        line_guid = appmod._line_item_guid("og", "lzi::lzm3u8", 0)
        season_guid = appmod._line_season_guid("og", "lzi::lzm3u8", 1)
        def fresh_seasons(_brief=None):
            return [{"guid": season_guid, "type": "Season", "title": "第1季",
                     "can_play": None, "number_of_episodes": 0,
                     "parent_guid": "og"}]
        with patch.object(appmod, "_load_t4_detail", new=AsyncMock(return_value=None)), \
                patch.object(appmod.store, "get_title_by_guid", return_value=b), \
                patch.object(appmod.inj, "season_list", side_effect=fresh_seasons), \
                patch.object(appmod, "_line_episode_count", return_value=12):
            web = json.loads((await appmod.season_list_route(
                line_guid, self._season_req("web"))).body)["data"]
            android = json.loads((await appmod.season_list_route(
                line_guid, self._season_req("android"))).body)["data"]
        self.assertEqual(web[0]["can_play"], 1)
        self.assertEqual(web[0]["number_of_episodes"], 12)
        # App 端 can_play 保持包装 null，但集数报真实值以触发选集入口
        self.assertIsNone(android[0]["can_play"])
        self.assertEqual(android[0]["number_of_episodes"], 12)

    async def test_web_line_season_detail_playable(self):
        # line-season guid 的 item 详情在 Web 端同样要可播放、带真实集数。
        b = brief(tv=True)
        season_guid = appmod._line_season_guid("og", "lzi::lzm3u8", 1)
        with patch.object(appmod.store, "get_title_by_guid", return_value=b), \
                patch.object(appmod.inj, "is_tv", return_value=True), \
                patch.object(appmod.inj, "season_list", return_value=[{
                    "guid": "season-og", "type": "Season", "title": "第1季",
                    "season_number": 1, "can_play": None,
                    "number_of_episodes": 0, "parent_guid": "og"}]), \
                patch.object(appmod, "_line_episode_count", return_value=12):
            resp = appmod._vod_line_season_detail(
                season_guid, clientmod.Client(kind="web"))
        data = json.loads(resp.body)["data"]
        self.assertEqual(data["can_play"], 1)
        self.assertEqual(data["number_of_episodes"], 12)
        self.assertEqual(data["guid"], season_guid)


if __name__ == "__main__":
    unittest.main()
