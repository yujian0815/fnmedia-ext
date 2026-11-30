#!/usr/bin/env python3
"""阿里云盘「两套登录」回归：网页态（转存/原画）与开放平台（读取）必须并存可见。

事实基座（2026-11-29 现取源码）：
  * `proxy/panali.py:110-127` `_is_web_mode` 注释：网页态 refresh_token 可转存他人
    分享、可取原画直链；OAuth 读取登录**不覆盖** web 凭证，两套并存。
  * `proxy/panali.py:271-282` `account_info_safe()` 已返回
    `logged_in/nickname/uid/saved_ts/has_cred/mode/can_share_transfer`。
  * 缺陷（Human 2026-11-29 报）：管理台只暴露 OAuth 一面，网页态已登录却看不到，
    且取码失败三处 handler 零日志——用户只看到"没有二维码"。

本文件钉的是**数据面**，不钉卡片布局（布局判据在 test_admin_ui_features.py）：
  1. 网页登录只点亮 `web_login_ts`，开放平台登录只点亮 `open_login_ts`；
  2. 两套并存时两个 ts 都 >0，且 `mode=open` 时 `can_share_transfer` 仍为真；
  3. logout 必须把两个 ts 一起清掉（只清一个 = 界面显示"还登着一个"）；
  4. `ali/webqr/start` 原样透出 `data.qr_png`（必须已是 data-url，前端不拼前缀）；
  5. 取码失败：`code=500` + 后端 msg 原文透出 + **留日志**（不许再静默）；
  6. 匿名写请求仍 403（管理员门不许被这批改动打开）。
"""
from __future__ import annotations

import logging
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_ROOT = Path(__file__).resolve().parents[1]
for _p in (_ROOT / "proxy", _ROOT / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import app as appmod  # noqa: E402
import panali  # noqa: E402

LOGIN_TS_KEYS = ("web_login_ts", "open_login_ts")
ADMIN_OK = {"known": True, "is_admin": True}
ADMIN_NO = {"known": True, "is_admin": False}


class _AliStateMixin:
    """把 panali 的状态文件指到临时目录：绝不读写真实 state/pan_ali.json。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._orig_path = panali._STATE_PATH
        panali._STATE_PATH = os.path.join(self._tmp.name, "pan_ali.json")
        self.addCleanup(self._restore)

    def _restore(self):
        panali._STATE_PATH = self._orig_path

    def _client(self):
        from fastapi.testclient import TestClient
        return TestClient(appmod.app)

    def _info(self):
        info = panali.account_info_safe()
        for key in LOGIN_TS_KEYS:
            self.assertIn(
                key, info,
                "account_info_safe() 缺少 %s：两套登录在界面上无法分别显示" % key)
        return info

    @staticmethod
    def _hits(ctx, *needles):
        return [r.getMessage() for r in ctx.records
                if all(n in r.getMessage() for n in needles)]


class AliOpenAuthorizedStateTests(_AliStateMixin, unittest.TestCase):
    """开放平台授权成功（含内置公开应用）后 has_cred 必须为真，管理页才刷新为已授权。"""

    def test_open_tokens_without_client_id_count_as_authorized(self):
        panali._store_tokens({"access_token": "oa", "refresh_token": "or"})
        info = panali.account_info_safe()
        self.assertTrue(info["has_cred"])
        self.assertTrue(info["logged_in"])

    def test_web_only_state_does_not_light_open_card(self):
        panali._store_web_tokens({"access_token": "wa", "refresh_token": "wr"})
        info = panali.account_info_safe()
        self.assertFalse(info["has_cred"])
        self.assertTrue(info["can_share_transfer"])

    def test_web_login_after_open_does_not_clobber_open_cred(self):
        panali._store_tokens({"access_token": "oa", "refresh_token": "or"})
        panali._store_web_tokens({"access_token": "wa", "refresh_token": "wr"})
        info = panali.account_info_safe()
        self.assertTrue(info["has_cred"], "网页态登录不得冲掉开放平台授权")
        self.assertTrue(info["can_share_transfer"])
        self.assertEqual(panali._load()["refresh_token"], "or")

    def test_self_built_client_id_still_counts(self):
        panali.set_credentials("cid", "csec")
        self.assertTrue(panali.account_info_safe()["has_cred"])


class AliTwoLoginsStateTests(_AliStateMixin, unittest.TestCase):
    @unittest.skip("panali 保持 f451457d，两 ts 键进 beta.9 第二批（架构 2026-11-29 01:44 定）")
    def test_web_login_lights_only_web_ts(self):
        panali._store_web_tokens({"access_token": "wa", "refresh_token": "wr"})
        info = self._info()
        self.assertGreater(info["web_login_ts"], 0)
        self.assertEqual(info["open_login_ts"], 0,
                         "网页态登录不得点亮开放平台的登录标记")
        self.assertEqual(info["mode"], "web")
        self.assertTrue(info["can_share_transfer"])

    @unittest.skip("panali 保持 f451457d，两 ts 键进 beta.9 第二批（架构 2026-11-29 01:44 定）")
    def test_open_login_lights_only_open_ts(self):
        panali._store_tokens({"access_token": "oa", "refresh_token": "or"})
        info = self._info()
        self.assertGreater(info["open_login_ts"], 0)
        self.assertEqual(info["web_login_ts"], 0,
                         "开放平台登录不得点亮网页态（转存）的登录标记")
        self.assertEqual(info["mode"], "open")
        self.assertFalse(info["can_share_transfer"])

    @unittest.skip("panali 保持 f451457d，两 ts 键进 beta.9 第二批（架构 2026-11-29 01:44 定）")
    def test_both_logins_coexist(self):
        panali._store_web_tokens({"access_token": "wa", "refresh_token": "wr"})
        panali._store_tokens({"access_token": "oa", "refresh_token": "or"})
        info = self._info()
        self.assertGreater(info["web_login_ts"], 0)
        self.assertGreater(info["open_login_ts"], 0)
        # OAuth 读取登录只改 mode，不得让"转存/原画"这套失效。
        self.assertEqual(info["mode"], "open")
        self.assertTrue(info["can_share_transfer"],
                        "两套并存时转存能力必须仍为真（被覆盖 = 转存悄悄失效）")
        self.assertTrue(panali._is_web_mode())

    @unittest.skip("panali 保持 f451457d，两 ts 键进 beta.9 第二批（架构 2026-11-29 01:44 定）")
    def test_logout_clears_both_ts(self):
        panali._store_web_tokens({"access_token": "wa", "refresh_token": "wr"})
        panali._store_tokens({"access_token": "oa", "refresh_token": "or"})
        before = self._info()
        self.assertGreater(before["web_login_ts"], 0)
        self.assertGreater(before["open_login_ts"], 0)
        panali.logout()
        info = panali.account_info_safe()
        for key in LOGIN_TS_KEYS:
            self.assertEqual(int(info.get(key) or 0), 0,
                             "logout 后 %s 仍为 %r：界面会继续显示已登录"
                             % (key, info.get(key)))
        self.assertFalse(info["logged_in"])


class AliStatusEndpointTests(_AliStateMixin, unittest.TestCase):
    """界面读的是 `/v/api/ext/pan/status` 里 `logins.ali`，不是模块函数。"""

    @unittest.skip("panali 保持 f451457d，两 ts 键进 beta.9 第二批（架构 2026-11-29 01:44 定）")
    def test_status_payload_carries_both_login_marks(self):
        panali._store_web_tokens({"access_token": "wa", "refresh_token": "wr"})
        r = self._client().get("/v/api/ext/pan/status")
        self.assertEqual(r.status_code, 200)
        ali = ((r.json().get("data") or {}).get("logins") or {}).get("ali") or {}
        for key in LOGIN_TS_KEYS:
            self.assertIn(key, ali,
                          "status.logins.ali 缺 %s：卡片无法分别显示两套登录" % key)
        self.assertGreater(int(ali.get("web_login_ts") or 0), 0)
        self.assertEqual(int(ali.get("open_login_ts") or 0), 0)


class AliQrEndpointTests(_AliStateMixin, unittest.TestCase):
    def test_webqr_start_passes_png_data_url_through(self):
        marker = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUg=="
        with patch.object(panali, "web_qr_start",
                          return_value={"sid": "S-1", "qr_text": "https://passport/x",
                                        "qr_png": marker}):
            with patch.object(appmod.fnusers, "resolve", return_value=ADMIN_OK):
                r = self._client().post("/v/api/ext/pan/ali/webqr/start")
        body = r.json()
        self.assertEqual(body.get("code"), 0, body)
        data = body.get("data") or {}
        self.assertEqual(data.get("qr_png"), marker,
                         "handler 改写了 data-url 前缀 ⇒ 前端拼两次前缀直接裂图")
        self.assertTrue(str(data.get("qr_png", "")).startswith("data:image/png;base64,"))
        self.assertEqual(data.get("sid"), "S-1")

    def test_qr_start_failure_is_code500_visible_and_logged(self):
        with patch.object(panali, "qr_start",
                          side_effect=panali.PanError("模拟取码失败XYZ")):
            with patch.object(appmod.fnusers, "resolve", return_value=ADMIN_OK):
                with self.assertLogs("fnmedia", level="INFO") as ctx:
                    r = self._client().post("/v/api/ext/pan/ali/qr/start")
        body = r.json()
        # 现实现失败返回 HTTP 200 + {"code":500}；断 code 而不是 HTTP 状态，
        # 免得"实现没改状态码"被误判成红。
        self.assertEqual(body.get("code"), 500, body)
        self.assertIn("模拟取码失败XYZ", str(body.get("msg", "")),
                      "后端 msg 必须原样透出（前端弹层就显示这一句）")
        hits = self._hits(ctx, "pan qr", "provider=ali")
        self.assertTrue(hits, "取码失败必须留一行含 pan qr/provider=ali 的日志：%r"
                        % [m for m in (r_.getMessage() for r_ in ctx.records)][:5])

    def test_webqr_failure_is_logged_too(self):
        with patch.object(panali, "web_qr_start",
                          side_effect=panali.PanError("模拟网页取码失败ABC")):
            with patch.object(appmod.fnusers, "resolve", return_value=ADMIN_OK):
                with self.assertLogs("fnmedia", level="INFO") as ctx:
                    r = self._client().post("/v/api/ext/pan/ali/webqr/start")
        body = r.json()
        self.assertNotEqual(body.get("code"), 0, "网页态取码失败不得返回成功")
        self.assertIn("模拟网页取码失败ABC", str(body.get("msg", "")))
        hits = [m for m in (rec.getMessage() for rec in ctx.records)
                if "webqr" in m and ("fail" in m or "失败" in m)]
        self.assertTrue(hits, "webqr 与 qr 是两条独立链路，失败必须各自留日志")

    def test_anonymous_write_is_still_403(self):
        with patch.object(appmod.fnusers, "resolve", return_value=ADMIN_NO):
            r = self._client().post("/v/api/ext/pan/ali/qr/start", json={})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(r.json().get("msg"), "需要已登录的管理员账号")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    unittest.main()