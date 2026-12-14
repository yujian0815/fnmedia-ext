"""TVBox 订阅源网盘线路复用后台已登录网盘（通用网盘桥）回归。

m44920：csp/心魔/drpy/蜘蛛等订阅里很多线路直接给网盘分享链接，播放时必须由后台
已登录的网盘账号转存成原画；未登录或该家未适配要给出可读原因，不能静默失败。
"""
from __future__ import annotations

import asyncio
import sys
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "proxy"))

import app as appmod  # noqa: E402

QUARK = "https://pan.quark.cn/s/0123456789abcdef"


class _FakeReq:
    """网盘桥不读 request 的字段；redirect/resolve 分支都不会触发。"""


@contextmanager
def _pan_env(mods, resolver):
    with patch.object(appmod, "_PAN_MODS", mods), \
            patch.object(appmod, "_resolve_guard_pan", resolver):
        yield


def _run(picked, mods, resolver):
    async def go():
        return await appmod._resolve_if_needed(picked, _FakeReq())
    with _pan_env(mods, resolver):
        return asyncio.run(go())


class GenericPanBridgeTests(unittest.TestCase):
    def test_non_guard_line_share_is_transferred(self):
        """心魔/drpy/CMS 线解析出夸克分享时，自动走已登录网盘转存原画。"""
        seen = {}

        async def fake_resolve(picked):
            seen["url"] = picked["url"]
            picked["url"] = "/v/api/ext/pan/play?fid=f1"
            picked["pan"] = True
            picked["pan_provider"] = "quark"
            return True

        picked = {"url": QUARK, "line": "xinmo::demo"}
        out = _run(picked, {"quark": object()}, fake_resolve)
        self.assertTrue(out.get("pan"))
        self.assertEqual(seen["url"], QUARK)
        self.assertNotIn("pan_error", out)
        self.assertEqual(out["url"], "/v/api/ext/pan/play?fid=f1")

    def test_linkstart_placeholder_is_transferred(self):
        """四盘中转占位（link_start/?redirect_to=pan_id_1）同样交给网盘桥。"""
        async def fake_resolve(picked):
            picked["pan"] = True
            return True

        picked = {"url": "https://x.example/link_start/abc?redirect_to=pan_id_1"}
        out = _run(picked, {"quark": object()}, fake_resolve)
        self.assertTrue(out.get("pan"))

    def test_unsupported_provider_reports_reason(self):
        """未适配的网盘家要把中文原因写进 pan_error（供播放器展示）。"""
        async def fake_resolve(picked):
            raise appmod._GuardPanUnsupported(
                "该资源来自「百度网盘」，目前仅夸克 / UC / 阿里 / 百度 / 迅雷已适配")

        picked = {"url": "https://pan.baidu.com/s/1AbCdEf"}
        out = _run(picked, {"quark": object()}, fake_resolve)
        self.assertFalse(out.get("pan"))
        self.assertIn("百度网盘", out.get("pan_error", ""))

    def test_missing_module_reports_reason(self):
        """lite 构建没有网盘模块时也要给出可读原因，而不是空失败。"""
        async def fake_resolve(picked):  # pragma: no cover - 不应被调用
            raise AssertionError("没有模块时不该调用转存")

        picked = {"url": QUARK}
        out = _run(picked, {"quark": None, "uc": None}, fake_resolve)
        self.assertIn("网盘", out.get("pan_error", ""))

    def test_regular_url_is_left_alone(self):
        """普通 http 线路不受影响（不误判、不额外请求）。"""
        async def fake_resolve(picked):  # pragma: no cover
            raise AssertionError("普通线路不该走网盘桥")

        picked = {"url": "https://cdn.example.com/a.m3u8", "m3u8": True}
        out = _run(picked, {"quark": object()}, fake_resolve)
        self.assertEqual(out["url"], "https://cdn.example.com/a.m3u8")
        self.assertNotIn("pan_error", out)

    def test_already_pan_target_is_not_re_resolved(self):
        """已经转存成功的网盘播放地址不能再被识别一次。"""
        async def fake_resolve(picked):  # pragma: no cover
            raise AssertionError("已转存过的地址不该再次转存")

        picked = {"url": "/v/api/ext/pan/play?fid=f1", "pan": True}
        out = _run(picked, {"quark": object()}, fake_resolve)
        self.assertTrue(out.get("pan"))
        self.assertNotIn("pan_error", out)


if __name__ == "__main__":
    unittest.main()
