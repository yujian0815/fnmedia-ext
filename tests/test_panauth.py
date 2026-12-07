import json
import unittest
from unittest import mock

import panauth


class FakePan:
    def __init__(self, info=None, cookie="", token=""):
        self.info = info or {"logged_in": True}
        self.cookie = cookie
        self._token = token

    def account_info_safe(self):
        return dict(self.info)

    def auth_cookie_or_raise(self):
        return self.cookie

    def _load(self):
        return {"refresh_token": "refresh-1"}

    def access_token(self, force=False):
        return self._token

    def _access_token(self, force_refresh=False):
        return self._token

    def _cookie_of(self, st=None):
        return self.cookie


class PanauthTests(unittest.TestCase):
    def setUp(self):
        panauth.invalidate()

    def tearDown(self):
        panauth.invalidate()

    def test_provider_detection(self):
        cases = (("csp_QuarkShare", "", "quark"),
                 ("", "阿里云盘", "ali"),
                 ("csp_UC", "", "uc"),
                 ("", "百度网盘", "baidu"),
                 ("csp_Xunlei", "", "xunlei"),
                 ("", "115网盘", "115"),
                 ("", "光鸭云盘", "guangya"),
                 ("https://example.com/api", "普通站", ""))
        for api, name, want in cases:
            self.assertEqual(panauth.provider_for(api, name), want, (api, name))
        self.assertEqual(panauth.provider_for("", "", '{"cookie":"quark=1"}'), "quark")

    def test_merge_ext_replaces_cookie_and_keeps_config(self):
        fake = FakePan(cookie="quark=NEW")
        with mock.patch.object(panauth, "_module", return_value=fake):
            out = panauth.merge_ext("quark", json.dumps(
                {"siteUrl": "https://pan.quark.cn", "cookie": "quark=OLD"}))
        data = json.loads(out)
        self.assertEqual(data["siteUrl"], "https://pan.quark.cn")
        self.assertEqual(data["cookie"], "quark=NEW")

    def test_merge_ext_empty_and_plain_cookie(self):
        fake = FakePan(cookie="quark=NEW")
        with mock.patch.object(panauth, "_module", return_value=fake):
            self.assertEqual(panauth.merge_ext("quark", ""), "quark=NEW")
            self.assertEqual(panauth.merge_ext("quark", "quark=OLD"), "quark=NEW")
            self.assertEqual(panauth.merge_ext("quark", "https://x.test/a"),
                             "https://x.test/a")

    def test_merge_ext_adds_cookie_when_dict_has_no_auth(self):
        fake = FakePan(cookie="quark=NEW")
        with mock.patch.object(panauth, "_module", return_value=fake):
            out = panauth.merge_ext("quark", '{"siteUrl":"x"}')
        self.assertEqual(json.loads(out), {"siteUrl": "x", "cookie": "quark=NEW"})

    def test_scrub_ext_removes_credentials_keeps_config(self):
        self.assertEqual(panauth.scrub_ext(
            {"siteUrl": "https://pan.quark.cn", "cookie": "quark=OLD",
             "token": "t", "Authorization": "Bearer x"}),
            {"siteUrl": "https://pan.quark.cn"})
        self.assertEqual(panauth.scrub_ext('{"siteUrl":"x","cookie":"quark=OLD"}'),
                         '{"siteUrl":"x"}')
        self.assertEqual(panauth.scrub_ext("quark=OLD; foo=bar"), "")
        self.assertEqual(panauth.scrub_ext({"siteUrl": "https://x"}), {"siteUrl": "https://x"})

    def test_credential_cache_stops_after_logout(self):
        fake = FakePan(cookie="quark=NEW")
        calls = {"n": 0}
        def cookie():
            calls["n"] += 1
            return fake.cookie
        fake.auth_cookie_or_raise = cookie
        with mock.patch.object(panauth, "_module", return_value=fake):
            self.assertEqual(panauth.credential("quark").get("cookie"), "quark=NEW")
            self.assertEqual(panauth.credential("quark").get("cookie"), "quark=NEW")
            self.assertEqual(calls["n"], 1, "登录态未变时应命中短期缓存")
            fake.info = {"logged_in": False}
            self.assertEqual(panauth.credential("quark"), {})
            self.assertEqual(panauth.merge_ext("quark", '{"cookie":"OLD"}'),
                             '{"cookie":"OLD"}')

    def test_unlogged_and_unknown_provider(self):
        with mock.patch.object(panauth, "_module",
                               return_value=FakePan(info={"logged_in": False})):
            self.assertFalse(panauth.available("quark"))
        self.assertFalse(panauth.available("nope"))
        with mock.patch.object(panauth, "_module", return_value=None):
            self.assertEqual(panauth.merge_ext("quark", '{"cookie":"OLD"}'),
                             '{"cookie":"OLD"}')


if __name__ == "__main__":
    unittest.main()
