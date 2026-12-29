#!/usr/bin/env python3
"""Official trim.media listener recognition (native and newer Python service)."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import trimid


class TrimIdTests(unittest.TestCase):
    def test_native_trim_media_is_official(self):
        with patch.object(trimid, "_environ", return_value=[]):
            self.assertTrue(trimid.official_media(
                100, "/usr/local/apps/@appcenter/trim.media/trim-media"))

    def test_python_service_with_app_env_is_official(self):
        with patch.object(trimid, "_environ",
                          return_value=[b"TRIM_APPNAME=trim.media"]):
            self.assertTrue(trimid.official_media(
                101, "/usr/bin/python3.11"))

    def test_python_service_with_trim_media_cmdline_is_official(self):
        cmd = ["/usr/bin/python3.11",
               "/usr/local/apps/@appcenter/trim.media/service.py",
               "--port=8005"]
        with patch.object(trimid, "_environ", return_value=[]), \
                patch.object(trimid, "_cmdline", return_value=cmd):
            self.assertTrue(trimid.official_media(
                102, "/usr/bin/python3.11"))

    def test_own_plugin_python_process_is_not_official(self):
        cmd = ["/vol2/@appcenter/fnmedia-ext/repo/.venv/bin/python", "-m",
               "uvicorn", "app:app", "--app-dir",
               "/vol2/@appcenter/fnmedia-ext/repo/proxy"]
        with patch.object(trimid, "_environ", return_value=[]), \
                patch.object(trimid, "_cmdline", return_value=cmd):
            self.assertFalse(trimid.official_media(
                103, "/usr/bin/python3.11"))

    def test_unrelated_python_is_not_official(self):
        cmd = ["/usr/bin/python3.11", "-m", "http.server"]
        with patch.object(trimid, "_environ", return_value=[]), \
                patch.object(trimid, "_cmdline", return_value=cmd), \
                patch.object(trimid, "_cgroup", return_value=""):
            self.assertFalse(trimid.official_media(
                104, "/usr/bin/python3.11"))

    def test_python_service_in_trim_app_center_cgroup_is_official(self):
        cmd = ["/usr/bin/python3.11", "/opt/media/main.py"]
        cg = "0::/system.slice/trim_app_center.service"
        with patch.object(trimid, "_environ", return_value=[]), \
                patch.object(trimid, "_cmdline", return_value=cmd), \
                patch.object(trimid, "_cgroup", return_value=cg):
            self.assertTrue(trimid.official_media(
                105, "/usr/bin/python3.11"))


if __name__ == "__main__":
    unittest.main()
