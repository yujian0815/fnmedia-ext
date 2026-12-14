"""客户端中途断开不能打成 ASGI 崩溃（#147 排查时在生产日志发现）。

uvicorn 日志里出现过整屏「Exception in ASGI application」，
traceback 最内层是 starlette.requests.ClientDisconnect —— 客户端在请求体
没读完就断开（关页面、切集、播放器 seek 取消）时 request.body() 抛出的，
原本会穿过所有中间件被 uvicorn 当成服务端异常打印。这里锁住：它被注册成
499 处理器，不再刷崩溃日志。
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

from starlette.requests import ClientDisconnect

import app as appmod


class ClientDisconnectHandlerTests(unittest.IsolatedAsyncioTestCase):
    def _request(self):
        scope = {"type": "http", "method": "GET", "path": "/media/x.mp4",
                 "headers": [], "query_string": b""}
        from starlette.requests import Request
        return Request(scope)

    def test_handler_registered(self):
        self.assertIn(ClientDisconnect, appmod.app.exception_handlers)

    async def test_disconnect_maps_to_499(self):
        resp = await appmod._client_disconnected(self._request(), ClientDisconnect())
        self.assertEqual(resp.status_code, 499)


if __name__ == "__main__":
    unittest.main()
