import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))
import app
import config
import providers


class ColdChecks(unittest.TestCase):
    def test_jar_checked_once_per_pass_and_fresh_on_next_pass(self):
        sources = [dict(id=str(i), guard_native=True, guard_jar=jar, enabled=bool(i))
                   for i, jar in enumerate(["a", "a", "b"])]
        cfg = {"sources": sources}
        with patch.object(providers, "guard_native_source_status", create=True,
                          side_effect=[(True, ""), (False, "removed"),
                                       (False, "disabled"), (True, "")]) as check:
            config._normalize_no_android(cfg)
            self.assertEqual(check.call_count, 2)
            self.assertNotIn("runtime_unavailable", sources[0])
            self.assertEqual(sources[2]["runtime_reason"], "removed")
            config._normalize_no_android(cfg)
            self.assertEqual(check.call_count, 4)
            self.assertEqual([s.get("runtime_reason") for s in sources],
                             ["disabled", "disabled", None])
            self.assertEqual([s["enabled"] for s in sources], [False, True, True])

    def test_no_extra_checks_between_merge_and_normalize(self):
        source = dict(guard_native=True, guard_jar="a", enabled=True)
        statuses = {}
        with patch.object(providers, "guard_native_source_status", create=True,
                          return_value=(True, "")) as check:
            config._native_status_once(source, check, statuses)
            config._normalize_no_android({"sources": [source]}, statuses=statuses)
            check.assert_called_once()

    def test_trim_order_and_lazy_name(self):
        target = {"line":"abc::movie", "play_from":"otherchannel"}
        for trims, expected, count in [
            ({}, 0, 0), ({"abc": 1,"abc::movie": 2}, 1, 0),
            ({"abc::movie": 2,"movie": 3}, 2, 0),
            ({"movie": 3, "source": 4}, 3, 0), ({"source": 4}, 4, 1),
            ({"channel": 5, "otherchannel": 6}, 6, 1)]:
            with patch.object(app.config,"head_trim_map",return_value=trims) as get, \
                    patch.object(app,"_provider_display",return_value="source") as name:
                self.assertEqual(app._source_head_trim(target),expected)
                self.assertEqual(name.call_count,count)
                get.assert_called_once()
