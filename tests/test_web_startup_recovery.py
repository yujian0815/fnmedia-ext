"""Web startup regression cases with no network access."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from starlette.requests import Request
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))
import app
import store


class WebStartup(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.p = dict(online_guid="film", line="site::a", index=0,
                      url="https://test.invalid/a.m3u8", _fixed_line=True,
                      headers={"Referer": "https://test.invalid/"})
        self.req = Request(dict(type="http", path="/main.m3u8", method="GET",
                                query_string=b"", headers=[], app=app.app))

    def test_rebuild_filters_each_line_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = store.Store(Path(tmp) / "titles.json")
            ep = dict(title="episode", direct=True, url=self.p["url"])
            db._titles["film"] = dict(guid="film", lines={"a": [ep]*200, "b": [ep]*50})
            with patch.object(db, "_direct_eps", wraps=db._direct_eps) as direct:
                db._rebuild_index()
                self.assertEqual(direct.call_count, 2)
            self.assertEqual(len(db._ep_index), 200)
            self.assertNotIn("b", db._ep_index[store.episode_guid("film", "", 50)]["_per"])
            with patch.object(db, "best_line", return_value="removed"):
                db._rebuild_index()
                self.assertFalse(db._ep_index)

    def test_bad_fixed_line_loses_priority_for_this_episode_only(self):
        with patch.dict(app._LINE_BAD, clear=True), patch.object(app, "_wall_cache_forget") as forget, \
                patch.object(app.linepredict, "title_line_speed", return_value=("latency", .1)):
            app._mark_line_bad(self.p)
            forget.assert_called_once_with("film")
            self.assertEqual(app._wall_line_speed_key("film", "site::a", 0)[0], 4)
            self.assertEqual(app._wall_line_speed_key("film", "site::a", 1)[0], 1)

    async def test_empty_200_is_not_a_playlist(self):
        with patch.object(app, "ext_get_retry", AsyncMock(return_value=httpx.Response(200, content=b""))):
            text, _ = await app._fetch_playlist(self.req, self.p["url"], {})
            self.assertIsNone(text)

    async def test_empty_direct_response_cannot_win(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, content=b""))) as cli:
            with patch.object(app, "src_client", return_value=cli):
                self.assertIsNone(await app._probe_latency_raw(dict(self.p, url="https://test.invalid/a.mp4"),self.req))

    async def test_wall_to_player_one_use(self):
        vod = "#EXTM3U\n#EXT-X-TARGETDURATION:5\n#EXTINF:5,\na.ts\n#EXT-X-ENDLIST\n"
        p = self.p
        async def fake(c, *args, **kwargs):
            app._RACE_VOD.get()[id(c)] = (c["url"], c["headers"], vod, c["url"])
            return .1
        with patch.dict(app._WALL_VOD, clear=True), patch.object(app, "_probe_latency", fake), \
                patch.object(app, "_wall_cache_forget"), patch.object(app,"_fetch_playlist",AsyncMock(return_value=(None, ""))) as fetch:
            await app._wall_speed_probe_worker(("film",0),"film","film",self.req,[p])
            self.assertEqual(len(app._WALL_VOD),1)
            self.assertIsNone(app._wall_vod_key(p,p["url"],{"Cookie":"private"}))
            await app._build_playlist_body("m", dict(p,headers={"Referer":"other"}), self.req)
            self.assertEqual(fetch.await_count,1)
            body, _ = await app._build_playlist_body("m",p,self.req)
            self.assertIn("#EXTINF",body)
            self.assertFalse(app._WALL_VOD)
            self.assertEqual(fetch.await_count,1)
