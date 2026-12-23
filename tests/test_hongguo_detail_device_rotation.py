#!/usr/bin/env python3
"""红果内核详情接口空 data 时轮换设备身份的回归测试。

2026-12-23 线上复现：旧 device_id 的 multi_video_detail/v1 恒定返回 HTTP 200 + 空 data，
搜索接口却仍正常；换一个新 device_id 后同一部剧立即返回 62 集。这里用 node 加载真实
client.js，mock HTTP 与签名，验证详情/批量详情在重试仍空后会轮换并持久化 device_id，
且 env 指定的身份不会被覆盖。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "proxy" / "assets" / "hongguo-web" / "core" / "server" / "src"
NODE = shutil.which("node")
OLD_ID = "1111111111111111"
SID = "7662389093166238782"
SID2 = "7662389093166238783"


NODE_SCRIPT = r"""
const path = require('path');
const SRC = process.env.HG_SRC;
const SID = '7662389093166238782';
const SID2 = '7662389093166238783';
const OLD_ID = '1111111111111111';
const MODE = process.env.HG_MODE || 'single';
const calls = [];
function reply(url) {
  const dev = new URL(url).searchParams.get('device_id') || '';
  calls.push(dev);
  if (dev === OLD_ID) return JSON.stringify({ code: 0, data: {} });
  const data = {};
  for (const sid of [SID, SID2]) {
    data[sid] = { video_data: { video_list: [{ vid_index: 1, vid: 'v1', title: '第1集', duration: 60 }] } };
  }
  return JSON.stringify({ code: 0, data });
}
const httpPath = require.resolve(path.join(SRC, 'util/http.js'));
require.cache[httpPath] = { id: httpPath, filename: httpPath, loaded: true, exports: {
  send: async (req) => ({ status: 200, text: () => reply(req.url) }),
} };
const signPath = require.resolve(path.join(SRC, 'core/pure-sign.js'));
require.cache[signPath] = { id: signPath, filename: signPath, loaded: true, exports: {
  branchOf: () => 0,
  sign: () => ({}),
} };
const client = require(path.join(SRC, 'service/client.js'));
(async () => {
  if (MODE === 'batch') {
    const [out, failed] = await client.getEpisodesBatch([SID, SID2], 20);
    console.log('RESULT:' + JSON.stringify({ mode: MODE, calls, outKeys: Object.keys(out || {}), failed }));
  } else if (MODE === 'env') {
    try {
      await client.getEpisodes(SID);
      console.log('RESULT:' + JSON.stringify({ mode: MODE, calls, ok: true }));
    } catch (e) {
      console.log('RESULT:' + JSON.stringify({ mode: MODE, calls, ok: false, error: e.message }));
    }
  } else {
    const r1 = await client.getEpisodes(SID);
    const r2 = await client.getEpisodes(SID2);
    console.log('RESULT:' + JSON.stringify({ mode: MODE, calls, eps1: r1.episodes.length, eps2: r2.episodes.length, identity: client.identity() }));
  }
})().catch((e) => {
  console.log('RESULT:' + JSON.stringify({ error: String((e && e.stack) || e) }));
  process.exit(0);
});
"""


def _run(mode: str, device_id_env: str | None = None) -> tuple[dict, dict]:
    tmp_root = ROOT / ".work" / "tmp"
    tmp_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="hg-detail-rot-", dir=str(tmp_root)) as cwd:
        cfg = Path(cwd) / "server" / "config"
        cfg.mkdir(parents=True)
        keys_file = cfg / "apikeys.json"
        keys_file.write_text(json.dumps({"keys": [], "device_id": OLD_ID}), encoding="utf-8")
        env = dict(os.environ)
        env.update({
            "HG_SRC": str(SRC),
            "HG_MODE": mode,
            "HG_THROTTLE_MS": "1",
            "HONGGUO_DATA_DIR": str(Path(cwd) / "data"),
        })
        for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
            env.pop(name, None)
        if device_id_env is not None:
            env["HONGGUO_DEVICE_ID"] = device_id_env
        else:
            env.pop("HONGGUO_DEVICE_ID", None)
        proc = subprocess.run([NODE, "-e", NODE_SCRIPT], capture_output=True, text=True,
                              timeout=60, cwd=cwd, env=env)
        if proc.returncode != 0:
            raise AssertionError("node 执行失败: " + (proc.stderr or "")[-1000:])
        line = next((x for x in proc.stdout.splitlines() if x.startswith("RESULT:")), "")
        if not line:
            raise AssertionError("node 未输出结果: " + (proc.stdout or "")[-1000:])
        stored = json.loads(keys_file.read_text(encoding="utf-8"))
        return json.loads(line[len("RESULT:"):]), stored


@unittest.skipUnless(NODE, "需要 node")
class DetailDeviceRotationTests(unittest.TestCase):
    def test_single_detail_rotates_device_id_after_empty_data(self):
        result, stored = _run("single")
        self.assertEqual(result["eps1"], 1)
        self.assertEqual(result["eps2"], 1)
        self.assertEqual(result["calls"], [OLD_ID, OLD_ID, stored["device_id"], stored["device_id"]])
        self.assertNotEqual(stored["device_id"], OLD_ID)
        self.assertEqual(result["identity"]["deviceId"], stored["device_id"])

    def test_batch_detail_rotates_device_id_after_empty_data(self):
        result, stored = _run("batch")
        self.assertEqual(result["calls"], [OLD_ID, OLD_ID, stored["device_id"]])
        self.assertEqual(sorted(result["outKeys"]), sorted([SID, SID2]))
        self.assertEqual(result["failed"], [])
        self.assertNotEqual(stored["device_id"], OLD_ID)

    def test_env_device_id_is_not_rotated(self):
        result, stored = _run("env", device_id_env=OLD_ID)
        self.assertFalse(result["ok"])
        self.assertIn("空 data", result["error"])
        self.assertEqual(result["calls"], [OLD_ID, OLD_ID, OLD_ID])
        self.assertEqual(stored["device_id"], OLD_ID)


if __name__ == "__main__":
    unittest.main()
