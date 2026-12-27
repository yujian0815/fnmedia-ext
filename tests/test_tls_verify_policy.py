"""TLS 校验策略：官方网盘/订阅拉取/播放链路默认校验证书，显式 env 才能关闭。"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import netutil


class TlsVerifyPolicyTests(unittest.TestCase):
    def test_default_is_verify_on(self):
        env = dict(os.environ)
        env.pop("FNM_TLS_INSECURE", None)
        with patch.dict(os.environ, env, clear=True):
            self.assertTrue(netutil.tls_verify())

    def test_explicit_insecure_env_is_required_to_disable(self):
        with patch.dict(os.environ, {"FNM_TLS_INSECURE": "1"}, clear=True):
            self.assertFalse(netutil.tls_verify())
        for off in ("0", "false", "no", ""):
            with patch.dict(os.environ, {"FNM_TLS_INSECURE": off}, clear=True):
                self.assertTrue(netutil.tls_verify(), off)

    def test_subscription_clients_use_tls_policy(self):
        import subfetch
        seen = {}

        class FakeClient:
            def __init__(self, *a, **kw):
                seen.update(kw)

        with patch.object(subfetch.httpx, "Client", FakeClient):
            subfetch.sub_client()
        self.assertIs(seen.get("verify"), True)


if __name__ == "__main__":
    unittest.main()
