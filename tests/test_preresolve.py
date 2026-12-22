#!/usr/bin/env python3
"""非直放线有界预解析回归（第十一节授权）。

覆盖：有界（最多 2 张/并发上限）、超时静默、失败降级、缓存复用、
开关关闭零行为、网盘永不预解析（不预转存）、私有线默认拒绝与
注册无副作用解析器后参与、点击路径复用且未命中走原流程。
全部 mock，不打真实网络、不用真实账号。
"""
import asyncio
import os
import sys
import time
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "proxy"))

import preresolve  # noqa: E402


def _cand(line="src::解析线", url="https://share.example.com/v/1", **kw):
    d = {"line": line, "url": url, "online_guid": "og1", "index": 0}
    d.update(kw)
    return d


class ClassifyTest(unittest.TestCase):
    def setUp(self):
        preresolve.reset_for_tests()

    def tearDown(self):
        preresolve.reset_for_tests()

    def test_public_kinds(self):
        self.assertEqual(preresolve.classify(_cand(resolve=True)), "resolve")
        self.assertEqual(preresolve.classify(_cand(redirect=True)), "redirect")
        self.assertEqual(preresolve.classify(_cand(xinmo=True)), "xinmo")

    def test_direct_line_not_preresolved(self):
        self.assertIsNone(preresolve.classify(
            _cand(url="https://cdn.example.com/a.m3u8")))

    def test_pan_never(self):
        # 网盘红线：任何网盘形态都恒拒绝，绝不预转存/预检。
        self.assertIsNone(preresolve.classify(_cand(pan=True, resolve=True)))
        self.assertIsNone(preresolve.classify(
            _cand(line="builtin-pansou::PanSou网盘高清", resolve=True)))
        self.assertIsNone(preresolve.classify(
            _cand(line="xiaoya::小雅", resolve=True)))
        self.assertIsNone(preresolve.classify(_cand(t4=True, resolve=True)))

    def test_private_default_refused_until_registered(self):
        cand = _cand(guard=True)
        self.assertIsNone(preresolve.classify(cand))
        # 未声明无副作用 → 拒绝注册
        self.assertFalse(preresolve.register_resolver(
            "guard", AsyncMock(), side_effect_free=False))
        self.assertIsNone(preresolve.classify(cand))
        # 显式声明无副作用后才参与
        self.assertTrue(preresolve.register_resolver(
            "guard", AsyncMock(), side_effect_free=True))
        self.assertEqual(preresolve.classify(cand), "guard")


class ScheduleTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        os.environ["FNM_PRERESOLVE_IN_TESTS"] = "1"
        preresolve.reset_for_tests()

    def tearDown(self):
        os.environ.pop("FNM_PRERESOLVE_IN_TESTS", None)
        preresolve.reset_for_tests()

    async def _drain(self):
        for _ in range(100):
            if not preresolve._inflight:
                return
            await asyncio.sleep(0.01)

    async def test_bounded_to_two_cards(self):
        calls = []

        async def resolver(kind, cand):
            calls.append(cand["url"])
            return dict(cand, url="https://cdn.example.com/real.m3u8",
                        resolve=False)

        cands = [(f"og1|line{i}|0",
                  _cand(line=f"src::l{i}",
                        url=f"https://share.example.com/v/{i}",
                        resolve=True)) for i in range(5)]
        started = preresolve.schedule(cands, resolver)
        self.assertEqual(started, 2)
        await self._drain()
        self.assertEqual(len(calls), 2)
        self.assertEqual(preresolve.stats()["completed"], 2)

    async def test_cache_reuse_and_cooldown_no_slide(self):
        async def resolver(kind, cand):
            return dict(cand, url="https://cdn.example.com/real.m3u8",
                        resolve=False)

        cands = [("og1|a|0", _cand(url="https://share.example.com/a",
                                   resolve=True)),
                 ("og1|b|0", _cand(url="https://share.example.com/b",
                                   resolve=True)),
                 ("og1|c|0", _cand(url="https://share.example.com/c",
                                   resolve=True))]
        self.assertEqual(preresolve.schedule(cands, resolver), 2)
        await self._drain()
        # 第二面墙：前两张已缓存占用名额，不滑向第三张
        self.assertEqual(preresolve.schedule(cands, resolver), 0)
        # 点击复用
        picked = _cand(url="https://share.example.com/a", resolve=True)
        self.assertTrue(preresolve.apply_cached(picked, "og1|a|0"))
        self.assertEqual(picked["url"], "https://cdn.example.com/real.m3u8")
        self.assertFalse(picked["resolve"])
        # 原始地址不一致不复用
        other = _cand(url="https://share.example.com/zzz", resolve=True)
        self.assertFalse(preresolve.apply_cached(other, "og1|a|0"))

    async def test_timeout_silent_degrade(self):
        async def slow(kind, cand):
            await asyncio.sleep(5)
            return dict(cand, url="https://cdn.example.com/real.m3u8")

        with patch.object(preresolve, "TIMEOUT", 0.05):
            started = preresolve.schedule(
                [("og1|a|0", _cand(resolve=True))], slow)
            self.assertEqual(started, 1)
            await self._drain()
        self.assertEqual(preresolve.stats()["timeout"], 1)
        self.assertIsNone(preresolve.cache_get(
            "og1|a|0", "https://share.example.com/v/1"))

    async def test_failure_silent_degrade(self):
        async def boom(kind, cand):
            raise RuntimeError("upstream down")

        preresolve.schedule([("og1|a|0", _cand(resolve=True))], boom)
        await self._drain()
        self.assertEqual(preresolve.stats()["failed"], 1)
        self.assertEqual(preresolve.stats()["cache_size"], 0)

    async def test_switch_off_zero_behavior(self):
        calls = []

        async def resolver(kind, cand):
            calls.append(1)
            return dict(cand, url="https://cdn.example.com/real.m3u8")

        cands = [("og1|a|0", _cand(resolve=True))]
        self.assertEqual(
            preresolve.schedule(cands, resolver, config_enabled=False), 0)
        with patch.dict(os.environ, {"FNM_DISABLE_PRERESOLVE": "1"}):
            self.assertEqual(preresolve.schedule(cands, resolver), 0)
        await self._drain()
        self.assertEqual(calls, [])

    async def test_concurrency_bounded(self):
        running = 0
        peak = 0

        async def resolver(kind, cand):
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0.05)
            running -= 1
            return dict(cand, url="https://cdn.example.com/real.m3u8",
                        resolve=False)

        # 两面墙各 2 张同时调度，全局并发仍 ≤ MAX_CONCURRENT
        for w in range(2):
            cands = [(f"og{w}|l{i}|0",
                      _cand(url=f"https://share.example.com/{w}/{i}",
                            resolve=True)) for i in range(2)]
            preresolve.schedule(cands, resolver)
        await self._drain()
        self.assertLessEqual(peak, preresolve.MAX_CONCURRENT)


class AppIntegrationTest(unittest.IsolatedAsyncioTestCase):
    """点击路径：命中预解析缓存零网络；未命中走原解析流程。"""

    def setUp(self):
        os.environ["FNM_PRERESOLVE_IN_TESTS"] = "1"
        preresolve.reset_for_tests()
        import app as appmod
        self.appmod = appmod

    def tearDown(self):
        os.environ.pop("FNM_PRERESOLVE_IN_TESTS", None)
        preresolve.reset_for_tests()

    async def test_click_reuses_preresolved(self):
        preresolve.cache_put(
            "og1|src::解析线|0", "https://share.example.com/v/1",
            {"url": "https://cdn.example.com/real.m3u8", "resolve": False,
             "m3u8": True})
        picked = _cand(resolve=True)
        with patch.object(self.appmod.providers, "resolve_share",
                          new=AsyncMock()) as mock_share:
            out = await self.appmod._resolve_if_needed_inner(picked, None)
        mock_share.assert_not_called()
        self.assertEqual(out["url"], "https://cdn.example.com/real.m3u8")
        self.assertFalse(out["resolve"])

    async def test_click_miss_falls_back_to_original(self):
        picked = _cand(resolve=True)
        with patch.object(
                self.appmod.providers, "resolve_share",
                new=AsyncMock(return_value="https://cdn.example.com/x.m3u8")
        ) as mock_share, patch.object(
                self.appmod, "src_client", return_value=None):
            out = await self.appmod._resolve_if_needed_inner(picked, None)
        mock_share.assert_called_once()
        self.assertEqual(out["url"], "https://cdn.example.com/x.m3u8")

    async def test_wall_rows_pan_card_never_scheduled(self):
        # 墙上有网盘分享链接卡 + 解析卡：只调度解析卡，网盘卡零行为。
        rows = [{"guid": "x", "media_guid": "mg1"},
                {"guid": "y", "media_guid": "mg2"}]
        targets = {
            "panline": {"line": "panline",
                        "url": "https://pan.quark.cn/s/abc123",
                        "resolve": True},
            "resline": {"line": "resline",
                        "url": "https://share.example.com/v/9",
                        "resolve": True},
        }
        parts = {"x": ("og1", "panline", 0, None),
                 "y": ("og1", "resline", 0, None)}
        scheduled = []
        orig_schedule = preresolve.schedule

        def fake_schedule(candidates, resolver, **kw):
            scheduled.extend(candidates)
            return orig_schedule(candidates, resolver, **kw)

        with patch.object(self.appmod, "_parse_line_item_parts",
                          side_effect=lambda g: parts.get(g)), \
                patch.object(self.appmod.store, "resolve_episode",
                             side_effect=lambda og, line, idx:
                             dict(targets[line])), \
                patch.object(preresolve, "schedule", fake_schedule):
            self.appmod._wall_preresolve_rows(rows, object(), "og1", 0, "片")
            for _ in range(100):
                if not preresolve._inflight:
                    break
                await asyncio.sleep(0.01)
        self.assertEqual([c["line"] for _k, c in scheduled], ["resline"])


if __name__ == "__main__":
    unittest.main()
