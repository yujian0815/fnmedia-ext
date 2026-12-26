# -*- coding: utf-8 -*-
"""第三方运行时子进程环境最小化回归（#171 的部分缓解，不是容器级沙箱）。"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "proxy"))

import child_env  # noqa: E402


class ChildEnvTests(unittest.TestCase):
    def test_minimal_env_drops_credentials_and_ambient_proxy(self):
        full = {
            "PATH": "/usr/bin", "LANG": "C.UTF-8",
            "FNM_SECRET_TOKEN": "management-token",
            "TMDB_API_KEY": "tmdb-key",
            "DOUBAN_COOKIE": "login-cookie",
            "HTTP_PROXY": "http://user:pass@proxy:7893",
            "FNM_NORMAL_FLAG": "1",
        }
        with mock.patch.dict(os.environ, full, clear=True):
            env = child_env.minimal_env()
        self.assertEqual(env.get("PATH"), "/usr/bin")
        self.assertEqual(env.get("LANG"), "C.UTF-8")
        for key in ("FNM_SECRET_TOKEN", "TMDB_API_KEY", "DOUBAN_COOKIE",
                    "HTTP_PROXY", "FNM_NORMAL_FLAG"):
            self.assertNotIn(key, env)

    def test_minimal_env_explicit_extra_and_temp_dir(self):
        with mock.patch.dict(os.environ, {"PATH": "/bin", "FNM_SECRET": "x"}, clear=True):
            env = child_env.minimal_env(
                temp_dir="/work/tmp",
                extra={"NODE_USE_ENV_PROXY": "1", "HTTPS_PROXY": "http://p:1",
                       "SKIP_ME": None},
            )
        self.assertEqual(env["TMPDIR"], "/work/tmp")
        self.assertEqual(env["TMP"], "/work/tmp")
        self.assertEqual(env["HTTPS_PROXY"], "http://p:1")
        self.assertEqual(env["NODE_USE_ENV_PROXY"], "1")
        self.assertNotIn("SKIP_ME", env)
        self.assertNotIn("FNM_SECRET", env)

    def test_scrubbed_env_keeps_compat_env_but_drops_credentials(self):
        full = {
            "PATH": "/usr/bin", "FNM_NORMAL_FLAG": "1",
            "FNM_SECRET_TOKEN": "x", "GITHUB_TOKEN": "y",
            "API_KEY": "z", "PRIVATE_KEY": "p", "TMDB_API_KEY": "q",
            "HTTP_PROXY": "http://p:1", "HTTPS_PROXY": "http://p:2",
        }
        with mock.patch.dict(os.environ, full, clear=True):
            env = child_env.scrubbed_env()
            no_proxy = child_env.scrubbed_env(drop_proxy=True)
        self.assertEqual(env["PATH"], "/usr/bin")
        self.assertEqual(env["FNM_NORMAL_FLAG"], "1")
        self.assertNotIn("HTTP_PROXY", no_proxy)
        self.assertNotIn("HTTPS_PROXY", no_proxy)
        for key in ("FNM_SECRET_TOKEN", "GITHUB_TOKEN", "API_KEY",
                    "PRIVATE_KEY", "TMDB_API_KEY"):
            self.assertNotIn(key, env)
        self.assertEqual(no_proxy["PATH"], "/usr/bin")

    def test_scrubbed_env_extra_can_set_runtime_flags(self):
        with mock.patch.dict(os.environ, {"FNM_SECRET": "x"}, clear=True):
            env = child_env.scrubbed_env(extra={"FNM_JS_CHROME": "/opt/chrome"})
        self.assertEqual(env["FNM_JS_CHROME"], "/opt/chrome")
        self.assertNotIn("FNM_SECRET", env)

if __name__ == "__main__":
    unittest.main()
