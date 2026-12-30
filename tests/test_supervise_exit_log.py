#!/usr/bin/env python3
"""Supervisor exit reasons must land in state/logs/app.log for GUI reports."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "proxy"))

import supervise


class SuperviseExitLogTests(unittest.TestCase):
    def test_exit_reason_appended_to_app_log(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(supervise, "PROXY", Path(td)):
                supervise.record_exit("uvicorn 异常退出 rc=-9")
            text = (Path(td) / "state" / "logs" / "app.log").read_text(
                encoding="utf-8")
        self.assertIn("[supervise] uvicorn 异常退出 rc=-9", text)


if __name__ == "__main__":
    unittest.main()
