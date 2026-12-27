"""播放历史卡片按横幅（backdrop）模型展示的契约。"""
from __future__ import annotations

import base64
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit, parse_qs

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import inject
import tmdb

POSTER_URL = "https://img.example.com/cover.jpg"
IMG = "/v/api/v1/sys/img/online/"


def _tok_payload(path: str) -> dict:
    base = path.split("?", 1)[0]
    assert base.startswith(IMG), base
    raw = base[len(IMG):].split(".", 1)[0]
    raw += "=" * (-len(raw) % 4)
    return json.loads(base64.urlsafe_b64decode(raw).decode("utf-8"))


class HistoryBackdropTests(unittest.TestCase):
    def setUp(self):
        # 历史卡富化只读缓存 + 后台补齐；单测不触发真实网络/落盘。
        p = patch.object(tmdb, "enabled", return_value=False)
        p.start()
        self.addCleanup(p.stop)

    def _brief(self, **over):
        b = {
            "guid": "g1", "title": "测试剧", "year": "2025",
            "poster": POSTER_URL,
            "type_name": "国产剧", "score": "8.0", "lines": {},
        }
        b.update(over)
        return b

    def test_movie_history_backdrop_uses_crop_query_on_titled_token(self):
        brief = self._brief(type_name="剧情片")
        card = inject.history_item(brief, {"ts": 100, "duration": 1000,
                                           "updated_at": 1.0})
        self.assertEqual(card["type"], "Movie")
        # 三个图片字段统一为 16:9 裁切横图（不同端取图字段不一致）
        for key in ("poster", "posters", "backdrops"):
            q = parse_qs(urlsplit(card[key]).query)
            self.assertEqual(q.get("crop"), ["16x9"], key)
        self.assertEqual(card["poster"], card["backdrops"])
        # token 携带片名/年份：图床失败时海报代理回本地片名 JPEG，而不是
        # 「在线影视 fnmedia-ext」紫色占位图。
        payload = _tok_payload(card["backdrops"])
        self.assertEqual(payload["u"], POSTER_URL)
        self.assertEqual(payload["t"], "测试剧")
        self.assertEqual(payload["y"], "2025")
        # 裁切也写进 token：iOS 丢查询串时仍按 16:9 裁切
        self.assertEqual(payload["c"], "16x9")

    def test_episode_history_backdrop_uses_crop_query(self):
        brief = self._brief()
        ep = {"ep_guid": "ep1", "online_guid": "g1", "index": 2,
              "season": 1, "episode_number": 3, "ep_title": "第3集"}
        card = inject.history_item(brief, {"ts": 0, "duration": 0,
                                           "updated_at": 1.0}, ep)
        self.assertEqual(card["type"], "Episode")
        for key in ("poster", "posters", "backdrops"):
            q = parse_qs(urlsplit(card[key]).query)
            self.assertEqual(q.get("crop"), ["16x9"], key)
        self.assertTrue(card["backdrops"].startswith(IMG))
        payload = _tok_payload(card["backdrops"])
        self.assertEqual(payload["t"], "测试剧")
        self.assertEqual(payload["c"], "16x9")

    def test_history_without_cover_uses_title_only_token(self):
        brief = self._brief(type_name="剧情片", poster="")
        card = inject.history_item(brief, {"ts": 0, "duration": 0,
                                           "updated_at": 1.0})
        payload = _tok_payload(card["backdrops"])
        self.assertEqual(payload["u"], "")
        self.assertEqual(payload["t"], "测试剧")
        self.assertEqual(payload["y"], "2025")
        self.assertEqual(payload["c"], "16x9")

    def test_history_out_of_whitelist_still_fetches_tmdb_backdrop(self):
        # 网盘/订阅源/独立库的历史不在热门/海量四库白名单内，也必须有 TMDB/豆瓣图。
        brief = self._brief(type_name="剧情片")  # 无 chart/catalog_scope
        self.assertFalse(tmdb.lib_allowed(brief))
        url = "https://image.tmdb.org/t/p/w1280/backdrop.jpg"
        with patch.object(tmdb, "enabled", return_value=True), \
                patch.object(tmdb, "enrich", return_value={"backdrop": url}) as enrich:
            card = inject.history_item(brief, {"ts": 1, "duration": 100})
        enrich.assert_called_once_with(brief, force=True)
        expected = inject._poster_titled(url, "测试剧", "2025")
        self.assertEqual(card["poster"], expected)
        self.assertEqual(card["backdrops"], expected)

    def test_history_uses_tmdb_or_douban_poster_cropped_when_no_backdrop(self):
        brief = self._brief(type_name="剧情片")
        poster = "https://img9.doubanio.com/view/photo/l/public/p1.jpg"
        with patch.object(tmdb, "enabled", return_value=True), \
                patch.object(tmdb, "enrich", return_value={"poster": poster}):
            card = inject.history_item(brief, {"ts": 1, "duration": 100})
        self.assertEqual(card["backdrops"], inject._backdrop(poster, "测试剧", "2025"))
        self.assertEqual(_tok_payload(card["backdrops"])["u"], poster)


if __name__ == "__main__":
    unittest.main()
