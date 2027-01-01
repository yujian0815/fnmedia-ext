"""Web startup isolation, scoped sharing and early winner regression tests."""
import asyncio
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from starlette.requests import Request
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))
import app
import segprefetch


class StartupPair(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.req = Request(dict(type="http", headers=[], method="GET", path="/", app=app.app))
        self.c = dict(online_guid="movie", index=0, line="cms::a",
                      url="https://a.invalid/list.m3u8", headers={"User-Agent":"test"})
        self.u = "https://a.invalid/a.ts"
        for obj in (app._STARTUP_FETCHES, segprefetch._cache, segprefetch._waiters,
                    app._LINE_BAD):
            ctx = patch.dict(obj, clear=True)
            ctx.start()
            self.addCleanup(ctx.stop)
        ctx = patch.object(segprefetch, "_startup_urls", set())
        ctx.start()
        self.addCleanup(ctx.stop)
        ctx = patch.object(segprefetch, "ENABLED", True)
        ctx.start()
        self.addCleanup(ctx.stop)

    async def test_two_direct_only(self):
        b = dict(self.c, line="second")
        c = dict(self.c, line="third")
        skip = [dict(self.c, headers={"Authorization": "x"}), dict(self.c, guard=True),
                dict(self.c, drpy=True), dict(self.c, t4=True), dict(self.c, pan=True)]
        self.assertEqual(app._startup_pair(skip+[self.c,b,c]), {id(self.c),id(b)})

    async def test_cancelled_wall_does_not_cancel_click(self):
        start, finish = asyncio.Event(), asyncio.Event()
        async def fetch(*args):
            start.set()
            await finish.wait()
            return ("#EXTM3U\n#EXTINF:3,\na.ts\n#EXT-X-ENDLIST",self.c["url"])
        async def load(c):
            return await app._startup_manifest(c, self.req, c["url"], c["headers"])
        with patch.object(app,"_fetch_playlist",AsyncMock(side_effect=fetch)) as get:
            token = app._STARTUP_PROBE.set(id(self.c))
            wall = asyncio.create_task(load(self.c))
            app._STARTUP_PROBE.reset(token)
            await asyncio.wait_for(start.wait(),1)
            wall.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await wall
            finish.set()
            result = await load(dict(self.c, _fixed_line=True))
            self.assertIn("#EXTINF",result[0])
            await load(dict(self.c))
            self.assertEqual(get.await_count,1)
            await load(dict(self.c, index=1))
            await load(dict(self.c, headers={"User-Agent":"other"}))
            self.assertEqual(get.await_count,3)

    async def test_first_real_ts_is_cached_once(self):
        data = (b"\x47"+bytes(187))*4
        calls = []
        def handle(req):
            calls.append(req)
            return httpx.Response(200,content=data)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as cli:
            self.assertTrue(await app._startup_ts(cli,self.u,{}))
            self.assertTrue(await app._startup_ts(cli,self.u,{}))
            self.assertFalse(segprefetch.try_begin(self.u))
            self.assertEqual(len(calls),1)
            self.assertEqual(segprefetch.take(self.u)[2],data)
            self.assertTrue(segprefetch.ready(self.u))
            self.assertEqual(segprefetch.take(self.u)[2],data)
            self.assertFalse(segprefetch.ready(self.u))

    async def test_empty_and_oversize_not_cached(self):
        for data in (b"",b"<html>",bytes(3*1024*1024+1)):
            async with httpx.AsyncClient(transport=httpx.MockTransport(
                    lambda req:httpx.Response(200,content=data))) as cli:
                self.assertFalse(await app._startup_ts(cli,self.u,{}))
                self.assertFalse(segprefetch.ready(self.u))
                self.assertFalse(segprefetch.inflight(self.u))

    async def test_slow_candidate_cancelled_without_bad_mark(self):
        stopped = asyncio.Event()
        slow = dict(self.c, line="slow", drpy=True)
        async def probe(c,req,warm):
            if c is slow:
                try:
                    await asyncio.Event().wait()
                finally:
                    stopped.set()
            return .05
        with (patch.object(app, "_race_candidates", return_value=[slow,self.c]),
              patch.object(app.store, "best_line", return_value=None),
              patch.object(app, "_remember_fast"),
              patch.object(app, "_startup_probe", probe)):
            winner = await asyncio.wait_for(app._race_fastest(self.c,self.req),.5)
        self.assertIs(winner,self.c)
        self.assertTrue(stopped.is_set())
        self.assertFalse(app._line_is_bad(slow))

    async def test_default_grace_and_manual_lock(self):
        alt = dict(self.c,line="other")
        async def probe(c,req,warm):
            if c is self.c:
                await asyncio.sleep(.015)
                return .02
            return .01
        with (patch.object(app, "_race_candidates", return_value=[alt,self.c]),
              patch.object(app.store,"best_line",return_value=self.c["line"]),
              patch.object(app.config,"peek",return_value={"line_fastest_prefer":.1}),
              patch.object(app,"_remember_fast"),patch.object(app,"_startup_probe",probe)):
            self.assertIs(await app._race_fastest(alt,self.req),self.c)
        locked=dict(alt,_fixed_line=True)
        with patch.object(app,"_race_fastest",AsyncMock()) as race, patch.object(app,"_probe_target",AsyncMock(return_value=True)):
            self.assertIs(await app._ensure_playable(locked,self.req,auto=True),locked)
            race.assert_not_awaited()

    async def test_playback_executor(self):
        name=await app.netutil.run_playback_source(lambda:threading.current_thread().name)
        self.assertTrue(name.startswith("fnm-play"))

    async def test_ready_ts_beats_header_only(self):
        alt = dict(self.c, line="header", drpy=True)
        async def probe(c, req, warm):
            if c is self.c:
                await asyncio.sleep(.01)
                req.state._startup_ready.add(id(c))
                return .02
            return .001
        with (patch.object(app, "_race_candidates", return_value=[alt, self.c]),
              patch.object(app.store, "best_line", return_value=None),
              patch.object(app.config, "peek", return_value={"line_fastest_prefer":.1}),
              patch.object(app, "_remember_fast"), patch.object(app, "_startup_probe", probe)):
            self.assertIs(await app._race_fastest(self.c, self.req), self.c)

    async def test_reuse_does_not_extend_ttl(self):
        with patch.object(segprefetch, "time") as local_time:
            clock = local_time.time
            clock.return_value = 100
            segprefetch.put(self.u, 200, {}, b"ts", startup=True)
            clock.return_value = 100 + segprefetch.CACHE_TTL - .1
            self.assertIsNotNone(segprefetch.take(self.u))
            clock.return_value += .2
            self.assertFalse(segprefetch.ready(self.u))
            self.assertIsNone(segprefetch.take(self.u))

    async def test_metadata_is_never_a_child_playlist(self):
        for body in (' {"serisesList":[]}', '\ufeff<html>#EXTINF</html>', '[]'):
            get = AsyncMock(return_value=httpx.Response(200, text=body))
            with patch.object(app, "ext_get_retry", get):
                text, _ = await app._fetch_playlist(self.req, self.c["url"], {})
                self.assertIsNone(text)
                self.assertEqual(self.req.state.invalid_manifest_url, self.c["url"])
                get.assert_awaited_once()

    async def test_partial_range_has_same_limit_as_full(self):
        class Long(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield bytes(3500)
                raise AssertionError("overread")
        r = httpx.Response(206, stream=Long())
        try:
            self.assertEqual(len(await app._read_probe_head(r)), 2048)
        finally:
            await r.aclose()

    async def test_short_drpy_metadata_is_scoped(self):
        class Short(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'{"showId":"xyz","serisesList":[]}'
                raise httpx.RemoteProtocolError("short response")
        def handle(req):
            return httpx.Response(206, headers={"content-type":"application/json"}, stream=Short())
        c = dict(self.c, line="drpy-sub-x::a", _fixed_line=True, url="https://a.invalid/v")
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as cli:
            with patch.object(app, "src_client", return_value=cli):
                self.assertIsNone(await app._probe_latency_raw(c, self.req))
        self.assertEqual(self.req.state._drpy_metadata_target, (app._line_bad_key(c), c["url"]))
        data = b'{"showId":"abc","seriesList":[]}'
        self.assertTrue(app._fixed_drpy_metadata(c, data))
        self.assertFalse(app._fixed_drpy_metadata(dict(c, _fixed_line=False), data))
        self.assertFalse(app._fixed_drpy_metadata(c, data[:-1]))
        self.assertFalse(app._fixed_drpy_metadata(c, b'{"showId":1,"seriesList":[],"url":"movie"}'))

    async def test_no_media_no_winner(self):
        m = "#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXT-X-ENDLIST"
        with patch.object(app, "_startup_manifest", AsyncMock(return_value=(m,self.u))), \
                patch.object(app, "src_client", return_value=None):
            self.assertIsNone(await app._probe_latency_raw(self.c, self.req))
        self.assertFalse(await app._verify_rewritten_first_seg(m, self.req, self.c))

    async def test_disguised_page_is_not_direct_media(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda r: httpx.Response(200, content=b"\xef\xbb\xbf  \n<html>"))) as cli:
            with patch.object(app, "src_client", return_value=cli):
                self.assertIsNone(await app._probe_latency_raw(dict(self.c,url=self.u), self.req))

    def test_first_uri_in_long_playlist(self):
        for sep in ("\r", "\n", "\r\n"):
            m = sep.join(["\ufeff#EXTM3U", "   #EXTINF:5", "", "  a.ts?x=1#x  ", "b.ts"] )
            self.assertEqual(app._first_playlist_uri(m), "a.ts?x=1#x")
        self.assertEqual(app._first_playlist_uri("seg?u=a\nseg?u=b"), "seg?u=a")

    async def test_late_first_ts_cancels_range_and_closes_response(self):
        started = asyncio.Event()
        closed = asyncio.Event()

        class Waiting(httpx.AsyncByteStream):
            async def __aiter__(self):
                started.set()
                await asyncio.Event().wait()
                yield b"unreachable"

            async def aclose(self):
                closed.set()

        async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda r: httpx.Response(206, stream=Waiting()))) as cli:
            req = cli.build_request("GET", self.u)
            self.assertTrue(segprefetch.try_begin(self.u))
            try:
                task = asyncio.create_task(app._check_while_prefetching(cli, req, self.u, 0))
                await asyncio.wait_for(started.wait(), 1)
                segprefetch.put(self.u, 200, {}, (b"\x47"+bytes(187))*4, startup=True)
                self.assertTrue(await asyncio.wait_for(task, 1))
                self.assertTrue(closed.is_set())
                self.assertTrue(segprefetch.ready(self.u))
                self.assertNotIn(self.u, segprefetch._waiters)
            finally:
                segprefetch.end(self.u)

    async def test_prefetch_miss_keeps_range_result(self):
        with patch.object(app.segprefetch, "wait_result", AsyncMock(return_value=False)):
            async with httpx.AsyncClient(transport=httpx.MockTransport(
                    lambda r: httpx.Response(404))) as cli:
                req = cli.build_request("GET", self.u)
                self.assertFalse(await app._check_while_prefetching(cli, req, self.u, 0))

    async def test_check_cancel_does_not_cancel_download(self):
        started = asyncio.Event()

        async def check(*args):
            started.set()
            await asyncio.Event().wait()

        self.assertTrue(segprefetch.try_begin(self.u))
        try:
            with patch.object(app, "_check_first_range", check):
                task = asyncio.create_task(app._check_while_prefetching(None, None, self.u, 0))
                await asyncio.wait_for(started.wait(), 1)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertTrue(segprefetch.inflight(self.u))
                self.assertNotIn(self.u, segprefetch._waiters)
        finally:
            segprefetch.end(self.u)

    def _seed_wall(self):
        vod = "#EXTM3U\n#EXTINF:6,\na.ts\n#EXT-X-ENDLIST\n"
        key = app._wall_vod_key(self.c, self.c["url"], self.c["headers"])
        app._WALL_VOD[key] = (app._clock.monotonic(), vod, self.c["url"])
        segprefetch.put(self.u, 200, {}, (b"\x47"+bytes(187))*4, startup=True)
        return key, vod

    async def test_race_reuses_wall_only_with_ready_ts(self):
        other = dict(self.c, line="other", url="https://b.invalid/list.m3u8")
        async def fetch(req, url, headers, *a, **kw):
            self.assertEqual(url, other["url"])
            return None, url
        # 不读取 shell 代理/NO_PROXY：畸形 no_proxy（如带 "[::1]"）会让
        # httpx 在构造阶段抛 InvalidURL，和本用例要验证的竞速语义无关。
        async with httpx.AsyncClient(trust_env=False) as cli:
            with (patch.dict(app._WALL_VOD, clear=True),
                  patch.dict(app._PLAYLIST_CACHE, clear=True),
                  patch.object(app, "_race_candidates", return_value=[self.c, other]),
                  patch.object(app, "_remember_fast"), patch.object(app, "_note_line_latency"),
                  patch.object(app.store, "best_line", return_value=None),
                  patch.object(app, "src_client", return_value=cli),
                  patch.object(app, "_fetch_playlist", side_effect=fetch) as get):
                key, _ = self._seed_wall()
                result = await app._race_fastest(self.c, self.req)
                self.assertIs(result, self.c)
                self.assertNotIn(self.c["url"], [call.args[1] for call in get.await_args_list])
                self.assertFalse(app._AUTO_STARTUP.get())
                self.assertIn(key, app._WALL_VOD)
                self.assertTrue(segprefetch.ready(self.u))

    async def test_wall_auto_isolation(self):
        with (patch.dict(app._WALL_VOD, clear=True),
              patch.object(app, "_fetch_playlist", AsyncMock(return_value=(None, "")))):
            key, vod = self._seed_wall()
            async def load(c):
                token = app._STARTUP_PROBE.set(id(c))
                try:
                    return (await app._startup_manifest(c, self.req, c["url"], c["headers"]))[0]
                finally:
                    app._STARTUP_PROBE.reset(token)
            self.assertIsNone(await load(self.c))
            auto = app._AUTO_STARTUP.set(True)
            try:
                self.assertEqual(await load(self.c), vod)
                for change in (dict(index=2), dict(line="other"), dict(online_guid="other"),
                               dict(headers={"Origin":"https://test.invalid"}),
                               dict(url=self.c["url"]+"?sig=changed"), dict(_fixed_line=True),
                               dict(headers={"Authorization":"example"}), dict(guard=True)):
                    self.assertIsNone(await load(dict(self.c, **change)))
                app._WALL_VOD[key] = (app._clock.monotonic()-20, vod, self.c["url"])
                self.assertIsNone(await load(self.c))
                self._seed_wall()
                segprefetch.take(self.u)
                segprefetch.take(self.u)
                # 自动起播复用墙内已验证清单不再依赖完整首片缓存；
                # 固定手动线仍不得走此复用（上面已校验）。
                self.assertEqual(await load(self.c), vod)
            finally:
                app._AUTO_STARTUP.reset(auto)

    def test_wall_auto_unsupported(self):
        with patch.dict(app._WALL_VOD, clear=True):
            key, vod = self._seed_wall()
            for tag in ("KEY", "MAP", "BYTERANGE", ""):
                text = vod.replace("#EXT-X-ENDLIST", "#EXT-X-"+tag+"\n#EXT-X-ENDLIST" if tag else "")
                app._WALL_VOD[key] = (app._clock.monotonic(), text, self.c["url"])
                self.assertIsNone(app._wall_startup_manifest(key))

    def test_plain_and_mixed_items_match_original(self):
        url = self.u+"?a=1&b=中文"
        for params in ("", "line=uk%3A%3Aa&index=0", "dec=1&k=x&iv=y",
                       "line=uk&index=0&dec=1&k=a&iv=b", "dec=0"):
            line = app._seg_url("movie", url, params)
            item = {"u":app._seg_src_of(line), "dec":app._seg_dec_of(line)}
            self.assertEqual(app._seg_items("#EXTM3U\n"+line+"\n"), [item])
        self.assertEqual(app._seg_items("/v/media/online/m/seg?u=Z"), [])

    async def test_relative_segments_keep_order(self):
        vod = "#EXTM3U\n#EXTINF:6,\na.ts\n#EXTINF:6,\nsub/b.ts?q=1\n#EXT-X-ENDLIST\n"
        with (patch.object(app, "_startup_manifest", AsyncMock(return_value=(vod,self.c["url"]))),
              patch.object(app,"_direct_play_on",return_value=False)):
            body, _ = await app._build_playlist_body("movie",self.c,self.req)
            self.assertEqual(app._seg_chain_urls(body), [self.u, "https://a.invalid/sub/b.ts?q=1"])

    async def test_next_manifest_handoff_after_flight(self):
        vod = "#EXTM3U\n#EXTINF:5,\na.ts\n#EXT-X-ENDLIST\n"
        async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda r: httpx.Response(200, content=(b"\x47"+bytes(187))*4))) as cli:
            with (patch.dict(app._NEXT_VOD, clear=True),
                  patch.dict(app._STARTUP_READY, clear=True),
                  patch.dict(app._LINE_VERIFIED, clear=True),
                  patch.object(app,"src_client",return_value=cli),
                  patch.object(app,"_fetch_playlist",AsyncMock(return_value=(vod,self.c["url"]))) as get):
                await app._next_episode_prefetch_task(self.c,self.req)
                app._STARTUP_FETCHES.clear()  # simulate the two-second handoff expiring
                self.assertEqual(len(app._NEXT_VOD), 1)
                async def click(**changes):
                    c = dict(self.c,_fixed_line=True)
                    c.update(changes)
                    return await app._startup_manifest(c,self.req,c["url"],c["headers"])
                self.assertEqual(await click(), (vod,self.c["url"]))
                await click(_fixed_line=False)
                self.assertEqual(get.await_count,1)
                await click(index=1)
                await click(line="another")
                await click(headers={"User-Agent":"different"})
                await click(url=self.c["url"]+"?renewed")
                self.assertEqual(get.await_count,5)
                segprefetch.take(self.u)
                segprefetch.take(self.u)
                await click()
                self.assertEqual(get.await_count,6)
                self.assertFalse(app._NEXT_VOD)

    async def test_next_manifest_no_unverified_or_live_hit(self):
        with (patch.dict(app._NEXT_VOD, clear=True),
              patch.object(app,"_startup_ts",AsyncMock(return_value=False)),
              patch.object(app,"src_client",return_value=None)):
            for extra in ("", "#EXT-X-ENDLIST", "#EXT-X-KEY:METHOD=AES-128\n#EXT-X-ENDLIST"):
                vod = "#EXTM3U\n#EXTINF:5,\na.ts\n"+extra
                with patch.object(app,"_startup_manifest",AsyncMock(return_value=(vod,self.u))):
                    await app._next_episode_prefetch_task(self.c,self.req)
                self.assertFalse(app._NEXT_VOD)
