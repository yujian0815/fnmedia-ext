"""beta.8 P0：xyhls 分片失败的归因必须可辨（timeout / spawn / bad_ts / relink）。

现场（2026-11-28 beta.7 Web《生化危机》）：
    seg_648 -> 502（1872ms），无任何日志；12 分钟后同段 200。
根因不是缺数据：ffmpeg 产物被判无效后**不重试、不记因、返回 502**，
hls.js 把 502 当死链直接放弃 ⇒ 用户看到"一直转圈然后播放失败"。

本文件钉死（都在 `proxy/app.py` 的 `xyhls_segment` / `_build`）：
  1. `asyncio.TimeoutError` 必须记 `reason=timeout`，**不许**混成 `reason=spawn`；
  2. spawn 真失败才记 `reason=spawn`；
  3. 重试前换链失败（`resolve_input` 第二次抛）必须留 `xyhls retry relink failed`，
     不许 `except Exception: pass` 静默；
  4. 两次都失败 ⇒ `503` + `Retry-After: 2`（可重试），不是 502。
"""
from __future__ import annotations

import os
import shutil
import sys
import time
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_ROOT = Path(__file__).resolve().parents[1]
for _p in (_ROOT / "proxy", _ROOT / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import app as appmod  # noqa: E402
import xiaoya_media  # noqa: E402


class _HangProc:
    """wait() 永远不返回 ⇒ 触发 wait_for 超时路径。

    实现只用 `wait()` + 并发 drain `stderr`（不用 `communicate()`），所以替身
    必须挂 `wait()`；挂 `communicate()` 会走成"没超时"的假路径。
    """

    returncode = None
    stderr = None

    async def wait(self):
        import asyncio
        # 真 subprocess 在 kill() 之后 wait() 立刻返回（收尸/释放 fd 必需），
        # 替身也必须这样，否则实现的 `await gather(proc.wait())` 会卡死 3600s。
        if self.returncode is not None:
            return self.returncode
        await asyncio.sleep(3600)
        return self.returncode

    def kill(self):
        self.returncode = -9


class _SpawnFail:
    returncode = None


class XyhlsFailureAttributionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.mkdtemp(prefix="fnm-xyhls-a-")
        self._saved_dir = getattr(appmod, "_XYHLS_DIR", None)
        # 直接取属性：常量若被改名/删除，这里当场炸，而不是静默 None
        # 让 tearDown 留下一个被 patch 的残留属性。
        self._saved_timeout = appmod._XYHLS_FFMPEG_TIMEOUT
        appmod._XYHLS_DIR = self._tmp
        self._target = {"_xiaoya_path": "/x/y.mkv", "online_guid": "mg1"}

    async def asyncTearDown(self):
        if self._saved_dir is not None:
            appmod._XYHLS_DIR = self._saved_dir
        if self._saved_timeout is not None:
            appmod._XYHLS_FFMPEG_TIMEOUT = self._saved_timeout
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _prepare(self, ok_url="https://cdn.example/x.mkv"):
        async def _prep(mg, request):
            return self._target, {"duration": 10}, {"mode": "video"}

        async def _resolve(_p):
            return ok_url, ["-user_agent", "UA"]

        return mock.patch.object(appmod, "_xyhls_prepare", _prep), \
            mock.patch.object(xiaoya_media, "resolve_input", _resolve)

    async def test_timeout_is_labelled_timeout_not_spawn(self):
        appmod._XYHLS_FFMPEG_TIMEOUT = 0.05

        async def _spawn(*a, **k):
            return _HangProc()

        p1, p2 = self._prepare()
        _t0 = time.monotonic()
        with p1, p2, \
                mock.patch.object(appmod, "_xyhls_spawn", _spawn), \
                self.assertLogs(appmod._log, level="INFO") as logs:
            resp = await appmod.xyhls_segment("mg1", 0, object())
        _elapsed = time.monotonic() - _t0
        joined = "\n".join(logs.output)
        self.assertEqual(resp.status_code, 503,
                         f"超时是暂时失败，必须 503 可重试，实际 {resp.status_code}")
        self.assertEqual(resp.headers.get("Retry-After"), "2")
        # 断"常量真的被读到"：若有人把 wait_for 里的 timeout 换成字面量
        # 120.0，替身睡 3600 仍会在 120s 后超时、仍打 reason=timeout，
        # 用例会"照样绿"，只是跑两分钟。时间断言才让这条死令牌现形。
        self.assertLess(_elapsed, 2.0,
                        f"0.05s 超时跑了 {_elapsed:.2f}s —— 常量没被读到")
        self.assertIn("reason=timeout", joined,
                      f"超时必须自报 timeout：{joined}")
        self.assertNotIn("reason=spawn", joined,
                         f"超时不得混成 spawn（错来源令牌）：{joined}")
        # 两次尝试各自留痕：第一次超时 → 换链 → 第二次超时 → 503。
        _timeouts = [ln for ln in logs.output if "reason=timeout" in ln]
        self.assertGreaterEqual(len(_timeouts), 2,
                                f"两次尝试都要记 timeout，实际 {len(_timeouts)} 行")

    async def test_spawn_error_is_labelled_spawn(self):
        async def _spawn(*a, **k):
            raise FileNotFoundError("ffmpeg not found")

        p1, p2 = self._prepare()
        with p1, p2, \
                mock.patch.object(appmod, "_xyhls_spawn", _spawn), \
                self.assertLogs(appmod._log, level="INFO") as logs:
            resp = await appmod.xyhls_segment("mg1", 0, object())
        joined = "\n".join(logs.output)
        self.assertEqual(resp.status_code, 503)
        self.assertIn("reason=spawn", joined, f"必须记 spawn：{joined}")
        self.assertNotIn("reason=timeout", joined)

    async def test_retry_second_attempt_can_succeed(self):
        """重试必须真的重试：第一次产物坏、第二次好 ⇒ 200 发布。

        死令牌形状：如果重试沿用了第一次的临时文件路径（cmd 末尾没换成新
        tmp），ffmpeg 会把产物写回已 unlink 的旧路径，新 tmp 永远 0 字节 ⇒
        第二次必然也判 bad_ts、留一个孤儿 tmp，而"两次都失败 ⇒ 503"照样绿。
        所以这里同时断：200、spawn 两次、目录里没有 *.tmp.ts。
        """
        counts = {"spawn": 0, "resolve": 0}

        class _Proc:
            returncode = 0
            stderr = None

            def __init__(self, path):
                self._path = path

            async def wait(self):
                if counts["spawn"] == 1:
                    with open(self._path, "wb") as fh:
                        fh.write(b"\x00" * 376)
                else:
                    with open(self._path, "wb") as fh:
                        fh.write(b"\x47" + b"\x00" * 187)
                return 0

            def kill(self):
                return None

        async def _spawn(*args, **kwargs):
            counts["spawn"] += 1
            return _Proc(args[-1])

        async def _resolve(_p):
            counts["resolve"] += 1
            return "https://cdn.example/x.mkv", ["-user_agent", "UA"]

        p1, _ = self._prepare()
        with p1, mock.patch.object(xiaoya_media, "resolve_input", _resolve), \
                mock.patch.object(appmod, "_xyhls_spawn", _spawn), \
                self.assertLogs(appmod._log, level="INFO") as logs:
            resp = await appmod.xyhls_segment("mg1", 0, object())
        joined = "\n".join(logs.output)
        self.assertEqual(resp.status_code, 200,
                         f"第二次成功必须发布 200，实际 {resp.status_code}")
        self.assertEqual(counts["spawn"], 2, f"必须恰好重试一次，实际 {counts['spawn']}")
        self.assertEqual(counts["resolve"], 2, "重试前必须重新换链")
        self.assertIn("reason=bad_ts", joined)
        _files = os.listdir(self._tmp)
        self.assertEqual([f for f in _files if f.endswith(".tmp.ts")], [],
                         f"成功发布后不得留半成品：{_files}")
        self.assertTrue([f for f in _files if f.endswith(".ts")
                         and not f.endswith(".tmp.ts")],
                        f"成功必须发布分片本体：{_files}")

    async def test_relink_failure_is_logged_and_still_503(self):
        class _Bad:
            returncode = 1

            class _Stderr:
                async def read(self):
                    return b"bad ts"

            stderr = _Stderr()

            async def wait(self):
                return 1

        calls = {"n": 0}

        async def _spawn(*a, **k):
            return _Bad()

        async def _resolve(_p):
            calls["n"] += 1
            if calls["n"] > 1:
                raise RuntimeError("115 reset on relink")
            return "https://cdn.example/x.mkv", ["-user_agent", "UA"]

        p1, _ = self._prepare()
        with p1, mock.patch.object(xiaoya_media, "resolve_input", _resolve), \
                mock.patch.object(appmod, "_xyhls_spawn", _spawn), \
                self.assertLogs(appmod._log, level="INFO") as logs:
            resp = await appmod.xyhls_segment("mg1", 0, object())
        joined = "\n".join(logs.output)
        self.assertEqual(resp.status_code, 503)
        self.assertIn("relink failed", joined,
                      f"换链失败必须留日志，不许 pass：{joined}")
        self.assertIn("reason=bad_ts", joined)
        # 两次都坏：两轮各留一条 fail，且不得留残件（重试复用同一个 tmp）。
        self.assertEqual(len([ln for ln in logs.output if "reason=bad_ts" in ln]), 2,
                         f"两次尝试都要记 bad_ts：{joined}")
        self.assertEqual([f for f in os.listdir(self._tmp) if f.endswith(".tmp.ts")], [],
                         "两次都失败也不许留临时文件")
        self.assertEqual(resp.headers.get("Retry-After"), "2")


if __name__ == "__main__":
    unittest.main()