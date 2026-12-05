"""xyhls 长 VOD 清单必须逐段声明 discontinuity。

现场（2026-12-05 Web 小雅《疯狂的麦克斯2》）：955 段、每段独立 ffmpeg -ss/-t
编码，清单没有任何 #EXT-X-DISCONTINUITY；hls.js 把后续分片压到同一时间轴，
MSE 缓冲始终只有 6s，播放几秒后永久 loading。加 discontinuity 后实测 60s
连续播放、seek 正常、零错误。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

_ROOT = Path(__file__).resolve().parents[1]
for _p in (_ROOT / "proxy", _ROOT / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import app as appmod  # noqa: E402


class XyhlsMasterDiscontinuityTests(unittest.IsolatedAsyncioTestCase):
    def _prepare(self, duration: int):
        target = {
            "_xiaoya_path": "/demo/video.mkv",
            "line": "builtin-xiaoya::小雅资源",
            "index": 0,
            "season": 1,
            "online_guid": "mg1",
        }
        return patch.object(
            appmod, "_xyhls_prepare",
            AsyncMock(return_value=(target, {"duration": duration}, {"mode": "video"})),
        )

    async def test_long_vod_marks_every_segment_boundary(self):
        with self._prepare(18):
            resp = await appmod.xyhls_master("mg1", object())
        self.assertEqual(resp.status_code, 200)
        lines = resp.body.decode().splitlines()
        seg_positions = [i for i, line in enumerate(lines) if line.startswith("seg_")]
        self.assertEqual(len(seg_positions), 3)
        self.assertEqual(lines.count("#EXT-X-DISCONTINUITY"), 2)
        for n, pos in enumerate(seg_positions):
            self.assertTrue(lines[pos - 1].startswith("#EXTINF:6.000,"))
            if n == 0:
                self.assertNotEqual(lines[pos - 2], "#EXT-X-DISCONTINUITY")
            else:
                self.assertEqual(lines[pos - 2], "#EXT-X-DISCONTINUITY")
        self.assertEqual(lines[-1], "#EXT-X-ENDLIST")

    async def test_single_segment_has_no_leading_discontinuity(self):
        with self._prepare(3):
            resp = await appmod.xyhls_master("mg1", object())
        self.assertEqual(resp.status_code, 200)
        lines = resp.body.decode().splitlines()
        self.assertEqual(lines.count("#EXT-X-DISCONTINUITY"), 0)
        self.assertEqual(len([line for line in lines if line.startswith("seg_")]), 1)


if __name__ == "__main__":
    unittest.main()
