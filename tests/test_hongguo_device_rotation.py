#!/usr/bin/env python3
"""红果内核播放设备身份轮换测试（空响应后下一次取流换新身份）。

不联网：用 node 加载 app-source.js，mock 设备注册、熔断、HTTP 与签名模块，
验证 /stream 直取路径遇到 HTTP 200 空响应后会清掉被拒身份，避免旧身份
在进程内永久复用、把后续取流全部拖进空响应/熔断。
"""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "proxy" / "assets" / "hongguo-web" / "core" / "server" / "src"
NODE = shutil.which("node")

NODE_SCRIPT = r"""
const path = require('path');
const ROOT = __SRC__;
const responses = __RESPONSES__;
const rotateAllowed = __ROTATE__;
const calls = [];
let replyIndex = 0;
const identity = { device_id: 'old-device', iid: 'old-iid', cdid: 'old-cdid' };
function stub(id, exports) {
  const p = path.join(ROOT, id);
  require.cache[require.resolve(p)] = { id: p, filename: p, loaded: true, exports };
}
stub('service/playback-device.js', {
  getPlaybackDevice: async () => identity,
  resetPlaybackDevice: async (id) => { calls.push(['reset', id]); },
});
stub('service/upstream-guard.js', {
  acquire: () => true,
  releaseProbe: () => {},
  reportOk: () => { calls.push(['ok']); },
  reportEmpty: () => { calls.push(['empty']); },
  shouldRotateDevice: (id) => { calls.push(['shouldRotateDevice', id]); return rotateAllowed; },
  warn: (msg) => { calls.push(['warn', msg]); },
  blockedMessage: () => 'blocked',
});
stub('util/http.js', {
  send: async (opts) => {
    const r = responses[Math.min(replyIndex++, responses.length - 1)];
    calls.push(['send', opts.method]);
    return {
      status: r.status === undefined ? 200 : r.status,
      header: () => (r.retryAfter === undefined ? null : r.retryAfter),
      text: () => r.text,
    };
  },
});
stub('core/pure-sign.js', {
  signPlaybackV5: (url, values) => ({ url: url + '?iid=' + values.iid, headers: {} }),
});
const AppSource = require(path.join(ROOT, 'service/app-source.js'));
AppSource.fetch('7716029213534325784', 'auto').then(
  () => { console.log(JSON.stringify({ ok: true, calls })); process.exit(0); },
  (e) => { console.log(JSON.stringify({ ok: false, code: e.code || '', message: e.message, calls })); process.exit(0); },
);
"""


def _run_fetch(responses: list[dict], rotate_allowed: bool = True) -> dict:
    script = (NODE_SCRIPT
              .replace("__SRC__", json.dumps(str(SRC)))
              .replace("__RESPONSES__", json.dumps(responses, ensure_ascii=False))
              .replace("__ROTATE__", "true" if rotate_allowed else "false"))
    tmp_root = ROOT / ".work" / "tmp"
    tmp_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="hg-device-rot-", dir=str(tmp_root)) as cwd:
        proc = subprocess.run([NODE, "-e", script], capture_output=True, text=True,
                              timeout=60, cwd=cwd)
    if proc.returncode != 0:
        raise AssertionError("node 执行失败: " + (proc.stderr or "")[-1000:])
    return json.loads(proc.stdout.strip().splitlines()[-1])


@unittest.skipUnless(NODE, "需要 node")
class DeviceRotationTests(unittest.TestCase):
    def test_empty_response_resets_rejected_device_and_warns(self):
        result = _run_fetch([{"text": ""}, {"text": ""}, {"text": ""}])
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "PLAYBACK_EMPTY_RESPONSE")
        calls = result["calls"]
        self.assertIn(["shouldRotateDevice", "old-device"], calls)
        self.assertEqual(calls.count(["reset", "old-device"]), 1)
        self.assertTrue(any(c[0] == "warn" and "重新注册匿名播放设备" in c[1] for c in calls))

    def test_rate_limited_rotation_does_not_reset_device(self):
        result = _run_fetch([{"text": ""}, {"text": ""}, {"text": ""}],
                            rotate_allowed=False)
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "PLAYBACK_EMPTY_RESPONSE")
        calls = result["calls"]
        self.assertIn(["shouldRotateDevice", "old-device"], calls)
        self.assertNotIn(["reset", "old-device"], calls)
        self.assertFalse(any(c[0] == "warn" for c in calls))

    def test_non_empty_business_error_does_not_rotate_device(self):
        result = _run_fetch([{"text": json.dumps({"code": 101113})}])
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "BUSINESS_REJECTED")
        calls = result["calls"]
        self.assertNotIn(["reset", "old-device"], calls)
        self.assertFalse(any(c[0] == "shouldRotateDevice" for c in calls))

    def test_http_error_does_not_rotate_device(self):
        result = _run_fetch([{"status": 500, "text": "boom"}])
        self.assertFalse(result["ok"])
        self.assertIn("HTTP 500", result["message"])
        calls = result["calls"]
        self.assertNotIn(["reset", "old-device"], calls)
        self.assertFalse(any(c[0] == "shouldRotateDevice" for c in calls))


if __name__ == "__main__":
    unittest.main()
