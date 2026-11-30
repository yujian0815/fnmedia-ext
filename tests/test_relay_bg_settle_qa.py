"""2c/B 契约：后台预热失败必须落地（job 移除 + 身份解绑），不得只记日志。

判据（对产品行为，不 pin 内部包装函数名）：
1) 预热链抛 `_RelayManualPending` 后，`_RELAY_JOBS` 里不得残留该 job，`_RELAY_JOB_IDENTITY`
   不得再指向它 —— 否则下一次请求会复用坏壳（永久 502）或永远等它（无限 503）。
2) 预热链抛普通异常同样必须落地。
3) 后台任务不得把异常逃逸到事件循环（无 "Task exception was never retrieved"）。
"""
import asyncio
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

_ROOT = Path(__file__).resolve().parents[1]
for _p in (_ROOT / "proxy", _ROOT / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import app as appmod  # noqa: E402


def _relay_key(target):
    return appmod._relay_key(target)


class RelayBackgroundSettleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.target = {"line": "custom_qa::m3u8", "url": "http://example.invalid/a.m3u8",
                       "title": "bg-settle-qa", "_relay_start": 0}
        self.key = _relay_key(self.target)
        self.identity = "url:" + "qa" * 16
        self._saved_jobs = dict(appmod._RELAY_JOBS)
        self._saved_ids = dict(appmod._RELAY_JOB_IDENTITY)
        appmod._RELAY_JOBS.pop(self.key, None)
        appmod._RELAY_JOB_IDENTITY.pop(self.identity, None)

    def tearDown(self):
        appmod._RELAY_JOBS.clear()
        appmod._RELAY_JOBS.update(self._saved_jobs)
        appmod._RELAY_JOB_IDENTITY.clear()
        appmod._RELAY_JOB_IDENTITY.update(self._saved_ids)

    def _seed(self):
        appmod._RELAY_JOBS[self.key] = {
            "generation": "g-shell", "key": self.key, "path": "/tmp/does-not-exist-qa.mkv",
            "start": 0, "ts": 0.0,
        }
        appmod._RELAY_JOB_IDENTITY[self.identity] = self.key

    async def _settle_then_check(self, exc):
        self._seed()
        loop = asyncio.get_running_loop()
        seen = []
        loop.set_exception_handler(lambda l, ctx: seen.append(ctx))

        async def boom(*a, **kw):
            raise exc

        with patch.object(appmod, "_ensure_relay_job", new=boom):
            appmod._relay_spawn_background(self.target)
            for _ in range(50):
                await asyncio.sleep(0.01)
                if self.key not in appmod._RELAY_JOBS:
                    break

        self.assertNotIn(self.key, appmod._RELAY_JOBS,
                         "预热失败后 job 必须被移除：留着坏壳会让同一 URL 永久 502 / 无限 503")
        bound = [k for k, v in appmod._RELAY_JOB_IDENTITY.items() if v == self.key]
        self.assertEqual(bound, [], f"预热失败后身份必须解绑，实际仍绑定 {bound}")
        self.assertEqual([c for c in seen if "exception was never retrieved" in str(c)],
                         [], "后台任务不得让异常逃逸出事件循环")

    async def test_pending_marks_job_and_unbinds(self):
        await self._settle_then_check(appmod._RelayManualPending("pansou", "pending"))

    async def test_generic_failure_marks_job_and_unbinds(self):
        await self._settle_then_check(RuntimeError("spawn exploded"))


if __name__ == "__main__":
    unittest.main()
