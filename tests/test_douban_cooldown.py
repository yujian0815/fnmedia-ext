"""豆瓣限流熔断：连续空结果短暂停手，避免越撞越久。"""

import sys
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "proxy"))

import douban  # noqa: E402


class _Client:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _hit(*_a, **_kw):
    return [{"id": "1", "title": "流浪地球", "year": "2019"}]


class CooldownTests(unittest.TestCase):
    brief = {"title": "流浪地球", "year": "2019"}

    def setUp(self):
        self.patches = [
            mock.patch.object(douban, "_EMPTY_STREAK", [0]),
            mock.patch.object(douban, "_COOLDOWN_UNTIL", [0.0]),
            mock.patch.object(douban, "_new_client", lambda proxy="": _Client()),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def test_empty_streak_opens_cooldown_and_stops_network(self):
        calls = []

        def fake_get(client, url, referer):
            calls.append(url)
            return []

        with mock.patch.object(douban, "_get", fake_get):
            for _ in range(douban._EMPTY_TRIP):
                self.assertIsNone(douban._fetch(self.brief))
        self.assertEqual(len(calls), douban._EMPTY_TRIP)
        self.assertGreater(douban._COOLDOWN_UNTIL[0], time.time())
        boom = mock.Mock(side_effect=AssertionError("熔断期间不应再请求豆瓣"))
        with mock.patch.object(douban, "_get", boom):
            self.assertIsNone(douban._fetch(self.brief))
        self.assertEqual(boom.call_count, 0)

    def test_hit_resets_streak(self):
        get_ctx = mock.patch.object(douban, "_get", _hit)
        id_ctx = mock.patch.object(douban, "_fetch_by_id", lambda c, d: {"poster": "p"})
        with get_ctx, id_ctx:
            self.assertEqual(douban._fetch(self.brief), {"poster": "p"})
        self.assertEqual(douban._EMPTY_STREAK[0], 0)

    def test_cooldown_expires(self):
        douban._COOLDOWN_UNTIL[0] = time.time() - 1
        calls = []

        def fake_get(client, url, referer):
            calls.append(url)
            return []

        with mock.patch.object(douban, "_get", fake_get):
            self.assertIsNone(douban._fetch(self.brief))
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
