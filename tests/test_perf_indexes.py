#!/usr/bin/env python3
"""性能优化回归：linepredict 索引 / store media 反查 / sourcehealth 均值 /
pan115 并行转存。语义必须与优化前一致，只改查找与串行等待。"""
import os
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "proxy"))

import linepredict
import pan115
import sourcehealth
import store as storemod


class LinepredictIndexTest(unittest.TestCase):
    def setUp(self):
        linepredict.reset()

    def tearDown(self):
        linepredict.reset()

    def test_title_line_speed_cross_episode(self):
        linepredict.record_seg("og1", 0, "src::a", 1.0, nbytes=1_000_000)
        linepredict.record_seg("og1", 1, "src::a", 0.5, nbytes=2_000_000)
        linepredict.record_seg("og1", 0, "src::b", 0.5, nbytes=9_000_000)
        linepredict.record_seg("og2", 0, "src::a", 0.5, nbytes=9_000_000)
        kind, val = linepredict.title_line_speed("og1", "src::a")
        self.assertEqual(kind, "rate")
        self.assertEqual(val, 4_000_000)  # 跨集取 max 中位吞吐
        self.assertIsNone(linepredict.title_line_speed("og1", "src::zzz"))

    def test_title_line_speed_latency_fallback(self):
        linepredict.record_line_latency("og1", 0, "src::a", 2.0)
        linepredict.record_line_latency("og1", 3, "src::a", 0.7)
        self.assertEqual(linepredict.title_line_speed("og1", "src::a"),
                         ("latency", 0.7))

    def test_eviction_keeps_index_consistent(self):
        old_max = linepredict._SEG_MAX
        try:
            linepredict._SEG_MAX = 5
            for i in range(20):
                linepredict.record_seg(f"og{i}", 0, "src::a", 0.5,
                                       nbytes=1_000_000)
            self.assertLessEqual(len(linepredict._SEG_RATE), 5)
            # 被淘汰的查不到，保留的查得到，索引无悬空
            self.assertIsNone(linepredict.title_line_speed("og0", "src::a"))
            self.assertIsNotNone(
                linepredict.title_line_speed("og19", "src::a"))
            for group, keys in linepredict._SEG_RATE_IDX.items():
                for k in keys:
                    self.assertIn(k, linepredict._SEG_RATE)
        finally:
            linepredict._SEG_MAX = old_max

    def test_pick_faster_line_same_episode_only(self):
        for _ in range(4):
            linepredict.record_seg("og1", 0, "src::slow", 3.0)
            linepredict.record_seg("og1", 0, "src::fast", 0.5)
            linepredict.record_seg("og1", 1, "src::other-ep", 0.1)
        self.assertEqual(
            linepredict.pick_faster_line("og1", 0, "src::slow"), "src::fast")


class StoreMediaReverseTest(unittest.TestCase):
    def _store(self, n=50):
        s = storemod.Store.__new__(storemod.Store)
        s._lock = threading.RLock()
        s._titles, s._orig, s._pinned = {}, {}, set()
        s._ep_index, s._media_index = {}, {}
        s._t4_episode_guids, s._season_index, s._t4_seasons = {}, {}, {}
        s._index_dirty, s._detail_cache = False, {}
        for i in range(n):
            g = storemod._h(f"on_src_{i}")
            s._titles[g] = {"title": f"片{i}", "lines": {
                "src::m3u8": [{"title": "第1集", "direct": True,
                               "url": "https://x.invalid/a.m3u8",
                               "headers": {}}]}}
        s._rebuild_index()
        return s

    def test_title_media_and_video_guid(self):
        s = self._store()
        g = list(s._titles)[-1]
        self.assertEqual(s.online_guid_by_media(storemod.media_guid(g)), g)
        self.assertEqual(s.online_guid_by_media(storemod.video_guid(g)), g)

    def test_episode_guid_and_miss_return_none(self):
        s = self._store()
        g = list(s._titles)[0]
        eg = storemod.episode_guid(g, "", 0)
        self.assertIsNone(
            s.online_guid_by_media(storemod.ep_media_guid(eg, "src::m3u8")))
        self.assertIsNone(s.online_guid_by_media("0" * 32))
        self.assertIsNone(s.online_guid_by_media(""))


class SourcehealthAvgTest(unittest.TestCase):
    def setUp(self):
        sourcehealth.reset("demo-avg")

    def tearDown(self):
        sourcehealth.reset("demo-avg")

    def test_avg_only_over_latency_samples(self):
        for _ in range(5):
            sourcehealth.record("demo-avg", True, 2.0)
        for _ in range(5):
            sourcehealth.record("demo-avg", False, 0.0)
        st = sourcehealth.stats("demo-avg")
        self.assertEqual(st["avg_latency"], 2.0)
        self.assertEqual(st["samples"], 10)


class Pan115ParallelTest(unittest.TestCase):
    def test_resolve_share_parallel_and_order(self):
        calls = []
        lock = threading.Lock()

        def fake_snap(cookie, share, code, cid=""):
            with lock:
                calls.append(("snap", cid))
            time.sleep(0.1)
            if not cid:
                return {"state": True, "data": {"share_title": "剧", "list": [
                    {"n": f"子{i}", "t": "0", "cid": str(i)}
                    for i in range(6)]}}
            return {"state": True, "data": {"list": [
                {"n": f"E{cid}.mp4", "fid": f"f{cid}", "s": 1, "pc": "pc"}]}}

        class FakeClient:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def post(self, *a, **k):
                with lock:
                    calls.append(("receive", k["data"]["file_id"]))
                time.sleep(0.1)

        orig = (pan115._cookie_of, pan115._snap_list, pan115._ensure_save_dir,
                pan115._client, pan115._wait_files)
        try:
            pan115._cookie_of = lambda: "UID=1; CID=2; SEID=3"
            pan115._snap_list = fake_snap
            pan115._ensure_save_dir = lambda cookie: "999"
            pan115._client = lambda cookie="": FakeClient()
            pan115._wait_files = lambda cookie, cid, names: {
                n: {"n": n, "pc": "pc1", "s": 1} for n in names}
            t0 = time.perf_counter()
            out = pan115.resolve_share("https://115.com/s/abc123?password=xy")
            dt = time.perf_counter() - t0
        finally:
            (pan115._cookie_of, pan115._snap_list, pan115._ensure_save_dir,
             pan115._client, pan115._wait_files) = orig
        # 串行需 13×0.1=1.3s；并行后约 3 轮 RTT
        self.assertLess(dt, 0.8)
        self.assertEqual([i["name"] for i in out["items"]],
                         [f"E{i}.mp4" for i in range(6)])


if __name__ == "__main__":
    unittest.main()
