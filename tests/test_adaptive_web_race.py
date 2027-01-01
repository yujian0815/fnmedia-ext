import sys, time, unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch
from starlette.requests import Request

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))
import app


class AdaptiveWebRace(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.patch = stack.enter_context
        self.lines = [dict(online_guid="movie", line=k+"::hls", index=1,
                           url=f"https://{k}.invalid/list.m3u8", headers={"Origin":"https://player.invalid"})
                      for k in ("default","early","late","extra")]
        self.lat = {}
        self.rate = {}
        self.health = {}
        for cache in (app._WALL_VOD,app._NEXT_VOD,app._LINE_BAD):
            self.patch(patch.dict(cache,clear=True))
        for name in ("FNM_DISABLE_STARTUP_WARM","FNM_DISABLE_ADAPTIVE_RACE"):
            self.patch(patch.dict(app.os.environ,{name:""}))
        self.patch(patch.object(app.segprefetch,"ENABLED",True))
        self.patch(patch.object(app,"_episode_candidates",return_value=self.lines))
        self.patch(patch.object(app,"_bitrate_cap_filter",side_effect=lambda c:c))
        self.patch(patch.object(app,"remembered_fast_line",return_value=None))
        self.patch(patch.object(app.store,"best_line",return_value="default::hls"))
        self.patch(patch.object(app.config,"peek",return_value={"line_fastest_max":2}))
        self.patch(patch.object(app.sourcehealth,"is_dead",return_value=False))
        self.patch(patch.object(app.sourcehealth,"stats",side_effect=lambda k:self.health.get(k,{})))
        self.patch(patch.object(app.linepredict,"fastest",return_value=None))
        self.patch(patch.object(app.linepredict,"line_latency",side_effect=lambda g,i,l:self.lat.get((g,i,l))))
        self.patch(patch.object(app.linepredict,"throughput",side_effect=lambda g,i,l:self.rate.get(l)))

    def second(self):
        a,b=app._race_candidates(self.lines[0],adaptive=True)
        self.assertIs(a,self.lines[0])
        return b["line"]

    def test_no_data_other_episode_and_cache_hit_keep_baseline(self):
        self.lat["movie",0,"late::hls"]=.1
        self.lat["movie",1,"late::hls"]=.001
        self.assertEqual(self.second(),"early::hls")
        self.lat["movie",1,"early::hls"]=4
        self.assertEqual(self.second(),"late::hls")

    def test_fast_and_recent_throughput(self):
        self.lat["movie",1,"late::hls"]=.42
        self.assertEqual(self.second(),"late::hls")
        self.lat["movie",1,"early::hls"]=.31
        self.assertEqual(self.second(),"early::hls")
        self.rate["late::hls"]=2_000_000
        self.assertEqual(self.second(),"late::hls")
        self.assertIs(app._race_candidates(self.lines[0])[1],self.lines[1])

    def test_require_recent_and_sufficient_history(self):
        bad=dict(samples=1,success_rate=.1,last_fail=time.time())
        self.health["early"]=bad
        self.assertEqual(self.second(),"early::hls")
        bad["samples"]=30
        self.assertEqual(self.second(),"late::hls")
        bad["last_fail"]-=2000
        self.assertEqual(self.second(),"early::hls")

    def test_ready_first_fragment_uses_exact_identity(self):
        c=self.lines[-1]
        key=app._wall_vod_key(c,c["url"],c["headers"])
        app._WALL_VOD[key]=(app._clock.monotonic(),"#EXTM3U\n#EXTINF:6,\na.ts\n#EXT-X-ENDLIST",c["url"])
        self.patch(patch.object(app.segprefetch,"ready",return_value=True))
        self.assertEqual(self.second(),"extra::hls")
        c["headers"]={"Origin":"https://different.invalid"}
        self.assertEqual(self.second(),"early::hls")

    def test_manual_and_pinned_unchanged(self):
        self.lat["movie",1,"late::hls"]=.2
        fixed=dict(self.lines[0],_fixed_line=True)
        self.assertIs(app._race_candidates(fixed,adaptive=True)[1],self.lines[1])
        with patch.object(app,"remembered_fast_line",return_value="extra::hls"):
            self.assertEqual(app._race_candidates(self.lines[0],adaptive=True),[self.lines[3],self.lines[0]])

    async def test_web_only_and_rollback(self):
        for ua,off,want in [(b"Mozilla/5.0 Chrome/120.0","",True),
                            (b"Mozilla/5.0 Chrome/120.0","1",False),
                            (b"FNMobile/1 CFNetwork/1 Darwin/1","",False),(b"","",False)]:
            req=Request(dict(type="http",method="GET",path="/",headers=[(b"user-agent",ua)]))
            with patch.dict(app.os.environ,{"FNM_DISABLE_ADAPTIVE_RACE":off}), \
                    patch.object(app,"_race_candidates",return_value=[]) as choose:
                await app._race_fastest(self.lines[0],req)
                self.assertEqual(choose.call_args.kwargs["adaptive"],want,ua)
