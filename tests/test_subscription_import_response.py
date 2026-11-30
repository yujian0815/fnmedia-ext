"""订阅导入响应必须可 JSON 序列化：_subs 是订阅数量，不能被模块别名覆盖。

真实缺陷（审核发现）：ext_import_subscription 里 `import subscriptions as _subs`
把前面的订阅计数 int 覆盖成模块对象，响应 "subscriptions": <module> →
fastapi jsonable_encoder 抛 ValueError → 所有按 URL 导入都 500（副作用已生效）。
"""
import asyncio
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))
import app as a  # noqa: E402


class _Req:
    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


class SubscriptionImportResponseTests(unittest.IsolatedAsyncioTestCase):
    async def test_url_import_response_is_serializable(self):
        async def _load(url, *args, **kwargs):
            return [], 2, "", "", []

        with mock.patch("tvbox.load_subscription_full", side_effect=_load), \
                mock.patch("subscriptions.register") as reg, \
                mock.patch.object(a, "_schedule_routes_refresh", lambda: None):
            resp = await a.ext_import_subscription(_Req({"url": "http://127.0.0.1:1/sub.json"}))
        self.assertEqual(resp.get("code"), 0)
        self.assertEqual(resp["data"]["subscriptions"], 2)
        json.dumps(resp)  # 不抛即通过
        reg.assert_called_once()

    async def test_text_import_response_is_serializable(self):
        async def _load(text, *args, **kwargs):
            return [], 0, "", "", []

        with mock.patch("tvbox.load_subscription_full", side_effect=_load), \
                mock.patch.object(a, "_schedule_routes_refresh", lambda: None):
            resp = await a.ext_import_subscription(_Req({"text": "{\"sites\":[]}"}))
        self.assertEqual(resp.get("code"), 0)
        self.assertIsInstance(resp["data"]["subscriptions"], int)
        json.dumps(resp)


if __name__ == "__main__":
    unittest.main()
