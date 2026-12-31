#!/usr/bin/env python3
"""Event-loop stall dumps must land in app.log with disk info for issue #192."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "proxy"))

import app


class LoopStallWatchdogTests(unittest.TestCase):
    def test_dump_contains_stall_header_and_stacks(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "app.log"
            app.loop_stall_watchdog_dump(str(path), 21.5)
            text = path.read_text(encoding="utf-8")
        self.assertIn("event loop stall 21.5s", text)
        self.assertIn("thread stacks", text)
        self.assertIn("state disk free_mb=", text)


if __name__ == "__main__":
    unittest.main()
