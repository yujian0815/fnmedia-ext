import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))
import app as appmod


class DongpianNativeMenuTests(unittest.TestCase):
    def tearDown(self):
        appmod._DP_MENU_CACHE.pop("av_X|1", None)

    def _target(self):
        return {
            "online_guid": "og",
            "line": "src::懂片帝",
            "url": "http://127.0.0.1:18832/s/dongpian/play/av_X/1.m3u8",
            "m3u8": True, "index": 0,
        }

    def test_native_quality_menu_replaces_aggregate_with_internal_lines(self):
        appmod._DP_MENU_CACHE["av_X|1"] = (time.time(), {
            "default": "xinlang",
            "lines": [
                {"provider_id": "official-v", "label": "1080P-官方V",
                 "group": "official"},
                {"provider_id": "xinlang", "label": "新浪资源",
                 "group": "ordinary"},
            ],
        })
        target = self._target()
        with patch.object(appmod, "_pansou_available", return_value=False), \
                patch.object(appmod, "_xiaoya_available", return_value=False):
            choices = appmod._line_choices(target)
            self.assertEqual([c["label"] for c in choices],
                             ["src｜普通线路｜新浪资源",
                              "src｜官方线路｜1080P-官方V"])
            self.assertTrue(choices[0]["line"].endswith("@@dp=xinlang"))
            self.assertIn("dp_line=xinlang", choices[0]["url"])
            quals = appmod._qualities(target)
            self.assertEqual(quals[0]["resolution"],
                             "src｜普通线路｜新浪资源")

            chosen = appmod._dp_choice_target(target, choices[1]["line"])
            self.assertEqual(chosen["line"], target["line"])
            self.assertEqual(chosen["_dp_line"], "official-v")
            self.assertIn("dp_line=official-v", chosen["url"])


if __name__ == "__main__":
    unittest.main()
