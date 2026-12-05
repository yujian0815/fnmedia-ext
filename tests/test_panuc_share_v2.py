"""UC 分享目录接口兼容：v2 POST 信封 / stoken 轮换 / 老版 GET 回退（全部离线）。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import panuc


class _Client:
    def __init__(self):
        self.calls = []


class ShareDetailV2Tests(unittest.TestCase):
    def test_v2_post_body_and_detail_info_list(self):
        c = _Client()
        seen = {}

        def fake_api(client, method, url, **kw):
            seen.update({"method": method, "url": url, **kw})
            return {"data": {"detail_info": {"list": [{"fid": "f1"}]},
                             "token_info": {"stoken": "fresh"}}}

        with patch.object(panuc, "_api", side_effect=fake_api):
            rows, tok = panuc.share_detail_with_token(c, "pid", "old", "dir1")
        self.assertEqual(rows, [{"fid": "f1"}])
        self.assertEqual(tok, "fresh")
        self.assertEqual(seen["method"], "POST")
        self.assertIn("/sharepage/v2/detail", seen["url"])
        self.assertEqual(seen["json"]["pwd_id"], "pid")
        self.assertEqual(seen["json"]["pdir_fid"], "dir1")
        self.assertEqual(seen["json"]["stoken"], "old")

    def test_falls_back_to_legacy_get_detail(self):
        c = _Client()
        calls = []

        def fake_api(client, method, url, **kw):
            calls.append((method, url))
            if method == "POST":
                return {"data": {"detail_info": {"list": []}}}
            return {"data": {"list": [{"fid": "f2"}]}}

        with patch.object(panuc, "_api", side_effect=fake_api):
            rows, tok = panuc.share_detail_with_token(c, "pid", "old")
        self.assertEqual(rows, [{"fid": "f2"}])
        self.assertEqual(tok, "old")
        self.assertEqual([m for m, _ in calls], ["POST", "GET"])
        self.assertIn("/sharepage/detail", calls[1][1])

    def test_falls_back_when_v2_raises(self):
        c = _Client()

        def fake_api(client, method, url, **kw):
            if method == "POST":
                raise panuc.PanError("405")
            return {"data": {"list": [{"fid": "f3"}]}}

        with patch.object(panuc, "_api", side_effect=fake_api):
            rows, tok = panuc.share_detail_with_token(c, "pid", "old")
        self.assertEqual(rows, [{"fid": "f3"}])
        self.assertEqual(tok, "old")


if __name__ == "__main__":
    unittest.main()
