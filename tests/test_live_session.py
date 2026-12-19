"""实时播放诊断：按线路保留整段播放会话日志。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import live


UA = "Mozilla/5.0 trimemedia-web/1.0"


class LiveSessionLineTests(unittest.TestCase):
    def setUp(self):
        live.reset()

    def tearDown(self):
        live.reset()

    def _rec(self, title, line, stage="seg", status=200, path="/v/media/x"):
        live.record(UA, "10.0.0.8", "GET", path, "", status, "local",
                    title=title, stage=stage, note="", line=line)

    def test_same_title_and_line_accumulates_full_session_log(self):
        self._rec("疯狂麦克斯2", "builtin-xiaoya::小雅资源")
        self._rec("疯狂麦克斯2", "builtin-xiaoya::小雅资源", status=404, path="/seg_2")
        self._rec("疯狂麦克斯2", "builtin-xiaoya::小雅资源", path="/seg_3")
        devs = live.snapshot()["devices"]
        self.assertEqual(len(devs), 1)
        sess = devs[0]["session"]
        self.assertIsNotNone(sess)
        self.assertEqual(sess["line"], "builtin-xiaoya::小雅资源")
        self.assertEqual(len(sess["log"]), 3)
        self.assertEqual([e["status"] for e in sess["log"]], [200, 404, 200])
        # 成功后只清除当前异常，错误历史仍保留给归因。
        self.assertNotIn("error", sess)
        self.assertEqual(len(sess["errors"]), 1)

    def test_switching_line_resets_session_log(self):
        self._rec("蜘蛛侠", "src-a")
        self._rec("蜘蛛侠", "src-a", status=500)
        self._rec("蜘蛛侠", "src-b")
        sess = live.snapshot()["devices"][0]["session"]
        self.assertEqual(sess["line"], "src-b")
        self.assertEqual(len(sess["log"]), 1)
        self.assertEqual(len(sess["errors"]), 0)
        self.assertEqual(sess["log"][0]["line"], "src-b")

    def test_switching_title_resets_session_log(self):
        self._rec("影片A", "src-a")
        self._rec("影片B", "src-a")
        sess = live.snapshot()["devices"][0]["session"]
        self.assertEqual(sess["title"], "影片B")
        self.assertEqual(len(sess["log"]), 1)

    def test_request_without_title_or_line_appends_to_current_session(self):
        self._rec("影片A", "src-a")
        self._rec("", "", stage="seg", path="/seg_9")
        sess = live.snapshot()["devices"][0]["session"]
        self.assertEqual(sess["title"], "影片A")
        self.assertEqual(len(sess["log"]), 2)
        self.assertEqual(sess["log"][-1]["p"], "/seg_9")

    def test_event_line_is_carried_without_starting_session_for_browse(self):
        self._rec("", "src-a", stage="browse", path="/v/api/v1/item/list")
        dev = live.snapshot()["devices"][0]
        self.assertIsNone(dev["session"])
        self.assertEqual(dev["events"][0]["line"], "src-a")
