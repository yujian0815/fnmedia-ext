"""弹幕烧录（预生成 HLS）的契约测试。

烧录版是独立手动线 `danmaku-burn::<series_key>`：
- 只认 meta.state == "done" 的集，半成品不给播、不计数；
- 文件路由只允许该集目录下的普通文件名，挡住路径穿越；
- 线路墙出卡与固定线解析都按 (series_key, index) 对齐，未生成返回 None（410），
  绝不回落到竞速或默认线。
"""
from __future__ import annotations

import base64
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import app as appmod
import danmakuburn as dm_burn


def _line_item(og: str, line: str, index: int = 0) -> str:
    raw = f"{og}|{line}|{index}".encode("utf-8")
    return "fnmedia-line-item:" + base64.urlsafe_b64encode(raw).decode().rstrip("=")


class BurnModuleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        p = patch.object(dm_burn, "data_dir", lambda name: str(root / name))
        p.start()
        self.addCleanup(p.stop)

    def _make(self, skey: str, index: int, state: str = "done",
              og: str = "og-1", season: int = 0, title: str = "庆余年") -> Path:
        d = dm_burn.ep_dir(skey, index)
        d.mkdir(parents=True, exist_ok=True)
        (d / "index.m3u8").write_text("#EXTM3U\n#EXT-X-ENDLIST\n", "utf-8")
        (d / "seg0000.ts").write_bytes(b"\x47" * 188)
        (d / "meta.json").write_text(json.dumps({
            "state": state, "og": og, "season": season, "title": title,
            "episode": index + 1, "index": index,
        }), "utf-8")
        return d

    def test_line_name_roundtrip(self):
        skey = dm_burn.series_key("og-1", 0)
        line = dm_burn.line_name(skey)
        self.assertTrue(dm_burn.is_line(line))
        self.assertEqual(dm_burn.key_of_line(line), skey)
        self.assertFalse(dm_burn.is_line("ffzy::ffzym3u8"))

    def test_series_key_stable_and_season_scoped(self):
        self.assertEqual(dm_burn.series_key("og-1", 0), dm_burn.series_key("og-1", 0))
        self.assertNotEqual(dm_burn.series_key("og-1", 1),
                            dm_burn.series_key("og-1", 2))

    def test_file_path_rejects_traversal_and_missing(self):
        skey = dm_burn.series_key("og-1", 0)
        self._make(skey, 0)
        self.assertIsNotNone(dm_burn.file_path(skey, 0, "index.m3u8"))
        self.assertIsNone(dm_burn.file_path(skey, 0, "../meta.json"))
        self.assertIsNone(dm_burn.file_path(skey, 0, "nope.ts"))

    def test_episodes_ignore_unfinished(self):
        skey = dm_burn.series_key("og-1", 0)
        self._make(skey, 0)
        self._make(skey, 1, state="running")
        self.assertEqual(sorted(dm_burn.episodes(skey)), [0])
        self.assertEqual(dm_burn.episodes_count(skey), 1)

    def test_series_for_groups_by_og(self):
        skey = dm_burn.series_key("og-9", 1)
        self._make(skey, 2, og="og-9", season=1)
        rows = dm_burn.series_for("og-9")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["series_key"], skey)
        self.assertEqual(rows[0]["season"], 1)
        self.assertEqual(list(rows[0]["episodes"]), [2])
        self.assertEqual(dm_burn.series_for("other"), [])

    def test_cache_stats_and_clean_keeps_active_series(self):
        skey = dm_burn.series_key("og-1", 0)
        other = dm_burn.series_key("og-2", 0)
        self._make(skey, 0)
        self._make(skey, 1)
        self._make(other, 0)
        stats = dm_burn.cache_stats()
        self.assertEqual(stats["series"], 2)
        self.assertEqual(stats["episodes"], 3)
        self.assertGreater(stats["bytes"], 0)
        with patch.dict(dm_burn._JOBS, {
                "active": {"state": "running", "series_key": skey, "index": 1}},
                clear=True):
            out = dm_burn.clean_cache()
        self.assertEqual(out["kept_active"], 1)
        self.assertEqual(out["removed_series"], 1)
        self.assertGreater(out["bytes"], 0)
        self.assertTrue(dm_burn.ep_dir(skey, 0).is_dir())
        self.assertTrue(dm_burn.ep_dir(skey, 1).is_dir())
        self.assertFalse(dm_burn.ep_dir(other, 0).exists())


class BurnPlaybackTests(unittest.TestCase):
    def test_rewrite_burn_playlist_makes_segments_local(self):
        skey = "abc123"
        text = ("#EXTM3U\n#EXT-X-TARGETDURATION:4\n"
                "#EXTINF:4.0,\nseg0000.ts\n#EXTINF:4.0,\nseg0001.ts\n"
                "#EXT-X-ENDLIST\n")
        out = appmod._rewrite_burn_playlist(
            text, "mg-1", skey, 0,
            f"http://fnmedia.self/v/danmaku/burn/{skey}/0/index.m3u8")
        lines = [line for line in out.splitlines() if line and not line.startswith("#")]
        self.assertEqual(len(lines), 2)
        for line, name in zip(lines, ("seg0000.ts", "seg0001.ts")):
            self.assertIn("/v/media/online/mg-1/seg?u=", line)
            raw = line.split("u=", 1)[1].split("&", 1)[0]
            decoded = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode()
            self.assertTrue(decoded.endswith(f"/v/danmaku/burn/{skey}/0/{name}"))
            self.assertIn("&s=", line)

    def test_burn_local_path_only_accepts_burn_prefix(self):
        self.assertTrue(appmod._burn_local_path(
            "http://x/v/danmaku/burn/abc/0/seg0000.ts").startswith("/v/danmaku/burn/"))
        self.assertEqual(appmod._burn_local_path("http://x/v/media/online/a/seg"), "")


class BurnResolveTests(unittest.TestCase):
    def test_resolve_uses_line_locked_media_guid(self):
        from store import ep_media_guid, episode_guid
        line = "youku::ukyun"
        li = _line_item("og-tv-1", line, 0)
        with patch.object(appmod.store, "get_title_by_guid",
                          return_value={"guid": "og-tv-1",
                                        "title": "名侦探学院 第十季",
                                        "type_name": "综艺",
                                        "number_of_episodes": 8,
                                        "lines": {"youku::ukyun": [
                                            {"name": f"第{i}期", "url": "x"}
                                            for i in range(1, 9)]}}):
            got = appmod._burn_resolve({"guid": li, "line": line, "index": 0})
        self.assertIsNotNone(got)
        # /v/media/online/<guid>/main.m3u8 只认 ep_media_guid(集 guid, line)，
        # 裸集 guid 会 404（生产实测踩过）。
        self.assertEqual(got["basic"],
                         ep_media_guid(episode_guid("og-tv-1", "", 0), line))

    def test_resolve_movie_uses_line_locked_guid(self):
        from store import ep_media_guid
        line = "jlm3u8"
        li = _line_item("og-movie-1", line, 0)
        with patch.object(appmod.store, "get_title_by_guid",
                          return_value={"guid": "og-movie-1",
                                        "title": "亚兹拉尔",
                                        "type_name": "电影"}):
            got = appmod._burn_resolve({"guid": li, "line": line, "index": 0})
        self.assertIsNotNone(got)
        self.assertEqual(got["basic"], ep_media_guid("og-movie-1", line))


class BurnRouteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        p = patch.object(dm_burn, "data_dir", lambda name: str(root / name))
        p.start()
        self.addCleanup(p.stop)
        appmod._BURN_URL.clear()
        self.addCleanup(appmod._BURN_URL.clear)
        self.skey = dm_burn.series_key("og-1", 0)
        d = dm_burn.ep_dir(self.skey, 0)
        d.mkdir(parents=True, exist_ok=True)
        (d / "index.m3u8").write_text("#EXTM3U\n#EXT-X-ENDLIST\n", "utf-8")
        (d / "meta.json").write_text(json.dumps({
            "state": "done", "og": "og-1", "season": 0, "title": "庆余年",
            "episode": 1, "index": 0}), "utf-8")
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=appmod.app),
            base_url="http://media.example.com")
        self.addAsyncCleanup(self.client.aclose)

    async def test_playlist_served(self):
        r = await self.client.get(dm_burn.playlist_rel(self.skey, 0))
        self.assertEqual(r.status_code, 200)
        self.assertIn("#EXTM3U", r.text)
        self.assertIn("mpegurl", r.headers.get("content-type", ""))

    async def test_missing_episode_404(self):
        r = await self.client.get(dm_burn.playlist_rel(self.skey, 5))
        self.assertEqual(r.status_code, 404)

    async def test_status_endpoint(self):
        r = await self.client.get("/v/api/ext/danmaku/burn/status")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["code"], 0)
        self.assertIn("jobs", body["data"])

    async def test_cache_endpoint_and_clean(self):
        r = await self.client.get("/v/api/ext/danmaku/burn/cache")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["code"], 0)
        self.assertGreaterEqual(body["data"]["series"], 1)
        self.assertGreater(body["data"]["bytes"], 0)

        r = await self.client.post("/v/api/ext/danmaku/burn/cache/clean", json={})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["code"], 0)
        self.assertEqual(body["data"]["removed_series"], 1)
        self.assertFalse(dm_burn.ep_dir(self.skey, 0).exists())

    async def test_start_without_playing_is_rejected(self):
        appmod._DM_NOW.clear()
        with patch.object(appmod.danmaku, "enabled", return_value=True):
            r = await self.client.post("/v/api/ext/danmaku/burn/start", json={})
        self.assertEqual(r.status_code, 400)
        self.assertIn("解析不到", r.json()["msg"])

    async def test_fixed_target_uses_burn_playlist(self):
        line = dm_burn.line_name(self.skey)
        with patch.object(appmod.store, "recover_fixed_line_target",
                          return_value=None), \
                patch.object(appmod.store, "get_title_by_guid",
                             return_value={"guid": "og-1", "title": "庆余年",
                                           "type_name": "电影"}):
            target = appmod._fixed_media_target(_line_item("og-1", line, 0))
        self.assertIsNotNone(target)
        self.assertTrue(target.get("_fixed_line"))
        self.assertEqual(target.get("line"), line)
        self.assertIn(f"/v/danmaku/burn/{self.skey}/0/index.m3u8", target["url"])

    async def test_segment_served_from_disk(self):
        d = dm_burn.ep_dir(self.skey, 0)
        (d / "seg0000.ts").write_bytes(b"\x47" * 376)
        label = ("http://media.example.com"
                 f"/v/danmaku/burn/{self.skey}/0/seg0000.ts")
        query = appmod._seg_url("mg-1", label).split("?", 1)[1]
        r = await self.client.get(f"/v/media/online/mg-1/seg?{query}")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.content, b"\x47" * 376)
        self.assertIn("mp2t", r.headers.get("content-type", ""))

    async def test_media_guid_reverse_lookup_hits_burn_line(self):
        line = dm_burn.line_name(self.skey)
        appmod._register_line_media("mg-burn-1", "og-1", line, 0)
        with patch.object(appmod.store, "get_title_by_guid",
                          return_value={"guid": "og-1", "title": "庆余年",
                                        "type_name": "电影"}):
            target = appmod._fixed_media_target("mg-burn-1")
        self.assertIsNotNone(target)
        self.assertEqual(target.get("line"), line)
        self.assertTrue(target.get("_burn_manual"))

    async def test_fixed_target_refuses_unfinished(self):
        line = dm_burn.line_name(self.skey)
        with patch.object(appmod.store, "recover_fixed_line_target",
                          return_value=None), \
                patch.object(dm_burn, "read_meta",
                             return_value={"state": "running"}):
            target = appmod._fixed_media_target(_line_item("og-1", line, 0))
        self.assertIsNone(target)


if __name__ == "__main__":
    unittest.main()
