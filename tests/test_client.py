"""Client response contracts; these are not native-device decoder tests."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import client


class ClientTests(unittest.TestCase):
    def test_tv_dates_are_calendar_valid_and_complete(self):
        tv = client.parse_user_agent("com.trim.tv")
        for value, expected in [
            (2024, "2024-01-01"), ("2024-2", "2024-02-01"),
            ("2024-02-29", "2024-02-29"),
            ("2024-02-29T12:30:00Z", "2024-02-29"),
            ("2023-02-29", ""), ("2024-04-31", ""), ("0000", ""),
            ("2024junk", ""), ("2024-02-29Tbad", ""), (None, ""),
        ]:
            with self.subTest(value=value):
                card = client.normalize_card({"guid": "test", "release_date": value}, tv)
                self.assertEqual(card["release_date"], expected)

    def test_tv_nested_detail_normalizes_numbers_nulls_and_status(self):
        original = {"status": "在线", "release_date": 2024,
                    "item": {"air_date": None, "status": "在线"},
                    "episodes": [{"air_date": "2023-02-29"}], "can_play": 1}
        result = client.normalize_detail(original, client.parse_user_agent("com.trim.tv"))
        self.assertEqual(result["status"], "1")
        self.assertEqual(result["release_date"], "2024-01-01")
        self.assertEqual(result["item"], {"air_date": "", "status": "1"})
        self.assertEqual(result["episodes"][0]["air_date"], "")
        self.assertEqual(result["can_play"], 1)
        self.assertEqual(original["release_date"], 2024)
        self.assertEqual(original["item"]["air_date"], None)

    def test_tv_strict_keeps_history_backdrop_fields(self):
        # 播放历史按横幅排版：backdrops/posters 必须在 TV 严格白名单中保留，
        # 否则历史卡只剩竖幅 poster，被客户端按竖幅渲染。
        tv = client.parse_user_agent("com.trim.tv")
        card = client.normalize_card({
            "guid": "g1", "type": "Movie", "status": "在线",
            "poster": "/online/p.jpg", "posters": "/online/p.jpg",
            "backdrops": "/online/p.jpg",
        }, tv)
        self.assertIn("backdrops", card)
        self.assertIn("posters", card)
        self.assertEqual(card["backdrops"], "/online/p.jpg")

    def test_tv_strict_keeps_playable_fields_for_line_cards(self):
        # 二级线路墙卡片必须保留 can_play/play_item_guid/play_error，否则 TV/盒子
        # 把卡片当不可播、整页“加载失败”（Web 非严格端原样返回，无此问题）。
        tv = client.parse_user_agent("com.trim.tv")
        row = {
            "guid": "fnmedia-line-item:abc", "type": "TV", "status": "在线",
            "can_play": 1, "play_item_guid": "fnmedia-line-item:abc",
            "play_error": "", "video_guid": "vg1", "poster": "/online/p.jpg",
        }
        card = client.normalize_card(row, tv)
        self.assertEqual(card["can_play"], 1)
        self.assertEqual(card["play_item_guid"], "fnmedia-line-item:abc")
        self.assertEqual(card["play_error"], "")
        self.assertEqual(card["status"], "1")

    def test_tv_strict_fills_play_defaults_when_missing(self):
        tv = client.parse_user_agent("com.trim.tv")
        card = client.normalize_card({"guid": "g1", "type": "Movie"}, tv)
        self.assertEqual(card["play_error"], "")
        self.assertIn("can_play", card)

    def test_tvos_fn_tv_is_strict_tv_not_ios(self):
        profile = client.parse_user_agent(
            "FnTV/1.5.5 (com.fn.tv; build:155017; tvOS 27.2.0) Alamofire/5.11.2")
        self.assertEqual(profile.kind, client.TV)
        self.assertTrue(profile.is_tv)
        self.assertTrue(profile.strict_card)
        card = client.normalize_card({"guid": "g", "status": "豆瓣热榜",
                                      "release_date": "2026"}, profile)
        self.assertEqual(card["status"], "1")
        self.assertEqual(card["release_date"], "2026-01-01")
        self.assertEqual(card["genres"], [])

    def test_ios_bundle_is_loose_like_1474(self):
        # 1.4.88 最后对照：手机端卡片整体回退 1.4.74 宽松形态（Jan 确认
        # 当时能用），不再走 TV 严格规整。
        profile = client.parse_user_agent("com.trim.media.ios Alamofire/5.11.2")
        self.assertEqual(profile.kind, client.IOS)
        self.assertFalse(profile.strict_card)

    def test_android_and_harmony_are_loose_like_1474(self):
        # 1.4.88：Android/鸿蒙同 iOS 回退 1.4.74 宽松形态——不裁剪、
        # genres/status/日期原样，仅 vote_average 回字符串。
        for ua, kind in (
            ("Dalvik/2.1.0 (Linux; U; Android 15; MuMu)", client.ANDROID),
            ("okhttp/4.12.0", client.ANDROID),
            ("Dart/3.11 (dart:io)", client.ANDROID),
            ("com.trim.media.ohar Flutter/3.11.5", client.HARMONY),
        ):
            with self.subTest(ua=ua):
                profile = client.parse_user_agent(ua)
                self.assertEqual(profile.kind, kind)
                self.assertFalse(profile.strict_card)
                card = client.normalize_card(
                    {"guid": "g", "title": "t", "vote_average": 8.4,
                     "genres": ["剧情"], "status": "豆瓣热榜",
                     "release_date": "2026", "poster": "/p.jpg",
                     "extra_1474": 1}, profile)
                self.assertEqual(card["vote_average"], "8.4")
                self.assertEqual(card["genres"], ["剧情"])
                self.assertEqual(card["status"], "豆瓣热榜")
                self.assertEqual(card["release_date"], "2026")
                self.assertEqual(card["extra_1474"], 1)
                self.assertNotIn("posters", card)

    def test_mobile_browser_is_web_not_native_app(self):
        # 移动浏览器 UA 含 iPhone/Android，但走 Web HLS 播放链；误判原生
        # iOS 会改道 MKV relay 转封装导致 Web 播放失败（2026-12-23 实证）。
        for ua in (
            "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) "
            "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 "
            "Mobile/15E148 Safari/604.1",
            "Mozilla/5.0 (iPad; CPU OS 18_0 like Mac OS X) "
            "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 "
            "Mobile/15E148 Safari/604.1",
            "Mozilla/5.0 (Linux; Android 15; V2203A) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0 Mobile Safari/537.36",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
        ):
            with self.subTest(ua=ua):
                profile = client.parse_user_agent(ua)
                self.assertEqual(profile.kind, client.WEB)
                self.assertTrue(profile.is_web)
                self.assertFalse(profile.is_mobile)

    def test_native_app_uas_unchanged(self):
        cases = [
            ("1.12.2 (com.trim.media.ios; build:1122011; iOS 27.2) "
             "Flutter/3.11.5", client.IOS),
            ("Runner/1.12.2 (com.trim.media.ios; build:1122011; iOS 27.2) "
             "Alamofire/5.11.2", client.IOS),
            # 新版 App 1.38.5 的 iOS bundle，仍为原生 iOS 客户端；
            # 旧规则只认 com.trim.media.ios，会把 Flutter UA 误判为 Android。
            ("1.38.5 (com.trim.app.ios; build:1385043; iOS 27.3.1) "
             "Flutter/3.11.5", client.IOS),
            ("Runner/1.38.5 (com.trim.app.ios; build:1385043; iOS 27.3.1) "
             "Alamofire/5.11.2", client.IOS),
            ("Dalvik/2.1.0 (Linux; U; Android 15; V2203A)", client.ANDROID),
            ("okhttp/4.12.0", client.ANDROID),
            ("1.4.2 (com.trim.tv; build:14209; Android 35) okHttp/4.9.0",
             client.TV),
        ]
        for ua, kind in cases:
            with self.subTest(ua=ua):
                self.assertEqual(client.parse_user_agent(ua).kind, kind)

    def test_vote_average_is_string_tv_strict_mobile_loose(self):
        # vote_average 字符串为 1.4.74/官方形态。TV 严格规整不变；手机端
        # 宽松形态仅评分回字符串，genres 等原样（1.4.88 对照）。
        tv = client.parse_user_agent("com.trim.tv")
        card = client.normalize_card(
            {"guid": "g", "vote_average": 8.4, "genres": ["剧情", 18],
             "poster": "/p.jpg"}, tv)
        self.assertEqual(card["vote_average"], "8.4")
        self.assertEqual(card["genres"], [18])
        self.assertEqual(card["posters"], "/p.jpg")
        self.assertEqual(card["poster_width"], 0)
        for ua in ("com.trim.media.ios Alamofire",
                   "Dalvik/2.1.0 (Linux; U; Android 15; MuMu)",
                   "Dart/3.11 (dart:io)", "com.trim.media.ohar"):
            profile = client.parse_user_agent(ua)
            card = client.normalize_card(
                {"guid": "g", "vote_average": 8.4, "genres": ["剧情", 18],
                 "poster": "/p.jpg"}, profile)
            self.assertEqual(card["vote_average"], "8.4")
            self.assertEqual(card["genres"], ["剧情", 18])
            self.assertNotIn("posters", card)
            detail = client.normalize_detail(
                {"vote_average": 0.0, "genres": ["剧情"], "status": "在线",
                 "release_date": "2026",
                 "item": {"vote_average": 7.9}}, profile)
            self.assertEqual(detail["vote_average"], "0")
            self.assertEqual(detail["genres"], ["剧情"])
            self.assertEqual(detail["status"], "在线")
            self.assertEqual(detail["release_date"], "2026")
            self.assertEqual(detail["item"]["vote_average"], "7.9")

    def test_mobile_virtual_lib_category_presented_as_mix(self):
        # 1.4.85 真机：TV 打开热门电影(Movie)正常；Android/iOS 手机端打开
        # 同库 item/mdb/tag/list 均 200 后不再发库页 item/list，整页网络
        # 异常；Mix 库（动漫/综艺）手机端正常发 item/list。手机端虚拟库
        # category 呈现为 Mix，TV/Web 不变。用真机真实 UA 复现。
        for ua in ("1.13.0 (com.trim.media; build:1130013; Android 15) "
                   "Flutter/3.11.5",
                   "1.13.1 (com.trim.media.ios; build:1131051; iOS 27.3) "
                   "Flutter/3.11.5",
                   "com.trim.media.ohar"):
            profile = client.parse_user_agent(ua)
            self.assertTrue(profile.is_mobile, ua)
            self.assertEqual(
                client.mobile_lib_category(profile, "Movie"), "Mix")
            self.assertEqual(
                client.mobile_lib_category(profile, "TV"), "Mix")
            self.assertEqual(
                client.mobile_lib_category(profile, "Mix"), "Mix")
            self.assertEqual(client.jump_list_for(profile), [])
        for ua in ("1.5.2 (com.trim.tv; build:15224; Android 35) "
                   "okHttp/4.9.0", "trimemedia-web"):
            profile = client.parse_user_agent(ua)
            self.assertEqual(
                client.mobile_lib_category(profile, "Movie"), "Movie")
            self.assertEqual(
                client.mobile_lib_category(profile, "TV"), "TV")
            self.assertIsNone(client.jump_list_for(profile))

    def test_nonstrict_responses_are_not_rewritten(self):
        row = {"release_date": "2024", "status": "在线", "can_play": 1}
        for ua in ("trimemedia-web", "unknown-client"):
            with self.subTest(ua=ua):
                profile = client.parse_user_agent(ua)
                self.assertIs(client.normalize_card(row, profile), row)
                self.assertIs(client.normalize_detail(row, profile), row)


if __name__ == "__main__":
    unittest.main()
