#!/usr/bin/env python3
"""红果内核兼容层（compat.js）契约测试。

不起网络、不碰上游：用 node 直接调用 compat.js 导出的纯函数，断言旧 /api/*
契约的字段形状没被改坏（resolver 驱动与 App 都依赖这些字段）。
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
COMPAT = ROOT / "proxy" / "assets" / "hongguo-web" / "core" / "server" / "src" / "compat.js"

NODE = shutil.which("node")


def _run_node(script: str) -> dict:
    # cwd 必须临时目录：内核的 keystore 按相对路径写 server/config/apikeys.json，
    # 在仓库根跑 node 会留下 workspace 垃圾并污染后续测试。
    with tempfile.TemporaryDirectory() as cwd:
        proc = subprocess.run([NODE, "-e", script], capture_output=True, text=True,
                              timeout=60, cwd=cwd)
    if proc.returncode != 0:
        raise AssertionError("node 执行失败: " + (proc.stderr or "")[-500:])
    return json.loads(proc.stdout)


TC_SRC = ROOT / "proxy" / "assets" / "hongguo-web" / "core" / "server" / "src" / "compat-tc.js"


class TranscodeSourceGuards(unittest.TestCase):
    """转码器的几个「真机踩过」的约束，用源码守卫固定住（跑真转码太重）。"""

    def setUp(self):
        self.text = TC_SRC.read_text(encoding="utf-8")

    def test_gop_follows_source_fps(self):
        # 25fps 的剧写死 -g 60 会切成 2.4s 分片，清单却写 EXTINF 2.000，真机周期性卡顿。
        self.assertIn("probeFps", self.text)
        self.assertIn("videoArgs(enc, gop)", self.text)
        self.assertNotIn("'-g', '60'", self.text)

    def test_fps_and_duration_probes_are_async(self):
        # 这两个探测请求的是本进程自己的 /stream：用 spawnSync 会把事件循环卡死，
        # 只能等到超时（曾导致帧率恒为 30、清单退化成兜底 600s）。
        self.assertIn("await probeFps(vid)", self.text)
        self.assertIn("await ensureDuration(vid)", self.text)
        self.assertNotIn("spawnSync(FFPROBE, ['-show_entries', 'format=duration'", self.text)

    def test_segments_carry_absolute_timestamps(self):
        # 拖动重启会话后 PTS 要接回绝对时间轴，清单才能是一条连续时间线。
        self.assertIn("'-output_ts_offset'", self.text)
        self.assertNotIn("#EXT-X-DISCONTINUITY'", self.text)

    def test_timeout_keeps_live_transcode_worker(self):
        # 慢 NAS 上首片可能超过 45s；超时只能让本次请求 503，不能杀掉仍在
        # 正常推进的转码进程，否则重试会反复从整集下载/解密重新开始。
        self.assertIn("HONGGUO_TC_WAIT_MS", self.text)
        self.assertIn("Number(process.env.HONGGUO_TC_WAIT_MS) || 45000", self.text)
        self.assertIn("if (workerAlive(w))", self.text)
        self.assertIn("保留转码继续等待", self.text)


@unittest.skipUnless(NODE, "需要 node")
class TranscodeTimeoutBehaviorTests(unittest.TestCase):
    def test_slow_first_segment_does_not_restart_worker(self):
        base = ROOT / ".work" / "tmp"
        base.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="hg-tc-wait-", dir=str(base)) as tmp:
            tmpdir = Path(tmp)
            fake = tmpdir / "fake-ffmpeg.sh"
            fake.write_text("""#!/bin/sh
segpat=""
out=""
start=0
prev=""
for a in "$@"; do
  if [ "$prev" = "-hls_segment_filename" ]; then segpat="$a"; fi
  if [ "$prev" = "-start_number" ]; then start="$a"; fi
  case "$a" in *_worker.m3u8) out="$a";; esac
  prev="$a"
done
sleep 0.8
idx=$(printf "%05d" "$start")
seg=$(printf "%s" "$segpat" | sed "s/%05d/$idx/")
printf "fake-ts" > "$seg"
{ echo '#EXTM3U'; echo '#EXTINF:2.000,'; echo "seg_${idx}.ts"; } > "$out"
sleep 0.4
""", encoding="utf-8")
            fake.chmod(0o755)
            script = """
const fs = require('node:fs');
const tc = require(%r);
(async () => {
  let first = null;
  try { await tc.startJob('vtest', 'auto', 0); }
  catch (e) { first = {status: e.status, message: e.message}; }
  const s1 = tc.stats();
  await new Promise((r) => setTimeout(r, 950));
  let second = null, secondErr = null;
  try { second = await tc.startJob('vtest', 'auto', 0); }
  catch (e) { secondErr = String((e && e.message) || e); }
  const s2 = tc.stats();
  console.log(JSON.stringify({first, s1, second, secondErr, s2,
    segExists: !!(second && fs.existsSync(second))}));
})();
""" % str(TC_SRC)
            env = os.environ.copy()
            env.update({
                "FFMPEG_PATH": str(fake),
                "FFPROBE_PATH": "/bin/false",
                "TRANSCODE_ENCODER": "x264",
                "HONGGUO_TC_DIR": str(tmpdir / "tc"),
                "HONGGUO_TC_WAIT_MS": "250",
            })
            proc = subprocess.run([NODE, "-e", script], capture_output=True,
                                  text=True, timeout=30, cwd=str(tmpdir), env=env)
            self.assertEqual(proc.returncode, 0, proc.stderr[-500:])
            # Log.warn 会先写 stdout，取最后一行 JSON。
            data = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(data["first"]["status"], 503)
        self.assertEqual(data["s1"]["started"], 1)
        self.assertEqual(data["s1"]["cancelled"], 0)
        self.assertIsNone(data["secondErr"])
        self.assertTrue(data["segExists"], "保留的 worker 应继续产出首片")
        self.assertEqual(data["s2"]["started"], 1, "重试必须复用原 worker，不能重启")
        self.assertEqual(data["s2"]["cancelled"], 0)


@unittest.skipUnless(NODE, "需要 node")
class CompatContractTests(unittest.TestCase):
    def test_asset_present(self):
        self.assertTrue(COMPAT.is_file(), "内核兼容层文件缺失")
        text = COMPAT.read_text(encoding="utf-8")
        for path in ("/api/home", "/api/category", "/api/search", "/api/detail", "/api/play"):
            self.assertIn(path, text)

    def test_card_keeps_legacy_fields(self):
        data = _run_node("""
const c = require(%r);
console.log(JSON.stringify(c.toCard({
  series_id: '7712756416481610777', title: '再婚关系', cover: 'https://x/1.jpg',
  episode_cnt: 69, tags: ['都市'], abstract: '简介', score: '8.2', hot: '1181万热度',
})));
""" % str(COMPAT))
        self.assertEqual(data["id"], "7712756416481610777")
        self.assertEqual(data["title"], "再婚关系")
        self.assertEqual(data["cover"], "https://x/1.jpg")
        self.assertEqual(data["remarks"], "69集")
        self.assertEqual(data["tags"], ["都市"])
        self.assertEqual(data["desc"], "简介")
        self.assertEqual(data["score"], "8.2")
        self.assertEqual(data["heat"], "1181万热度")
        # 驱动与 UI 都读这几项，缺了会渲染成 None
        for key in ("year", "area", "bang"):
            self.assertIn(key, data)

    def test_page_shape(self):
        data = _run_node("""
const c = require(%r);
console.log(JSON.stringify(c.toPage({
  items: [{series_id: 1, title: 'a'}, {series_id: '', title: 'skip'}], hasMore: true,
}, 2, 'short')));
""" % str(COMPAT))
        self.assertEqual(data["source"], "hongguo")
        self.assertEqual(data["tid"], "short")
        self.assertEqual(data["page"], 2)
        self.assertTrue(data["hasMore"])
        self.assertEqual(len(data["items"]), 1, "空 id 的条目应被过滤")
        self.assertEqual(data["items"][0]["id"], "1")

    def test_play_options_include_auto(self):
        data = _run_node("""
const c = require(%r);
(async () => { console.log(JSON.stringify(await c.apiPlay({id: '7712759328511364120'}))); })();
""" % str(COMPAT))
        self.assertEqual(data["type"], "native")
        self.assertTrue(data["url"].startswith("/stream?vid="))
        keys = [o["key"] for o in data["quality"]["options"]]
        # resolver 驱动按站点配置的 quality（默认 auto）挑 key，缺 auto 会播放失败
        self.assertIn("auto", keys)
        self.assertEqual(keys[0], "auto")
        self.assertIn("1080p", keys)
        self.assertIn("720p", keys)
        for opt in data["quality"]["options"]:
            self.assertTrue(opt["url"].startswith("/stream?vid="))
            self.assertFalse(opt["hls"], "内核直出 MP4，不能标成 HLS")

    def test_play_hls_mode_returns_transcode_options(self):
        # 浏览器等无 HEVC 解码的客户端：compat 要给 /api/tc 的 H.264 分片 HLS，
        # 而不是直出 MP4（否则网页黑屏）。
        data = _run_node("""
const c = require(%r);
(async () => { console.log(JSON.stringify(await c.apiPlay({id: '7712759328511364120', mode: 'hls'}))); })();
""" % str(COMPAT))
        self.assertEqual(data["type"], "hls")
        self.assertTrue(data["url"].startswith("/api/tc/7712759328511364120/"))
        self.assertTrue(data["url"].endswith("/index.m3u8"))
        self.assertEqual(data["contentType"], "application/vnd.apple.mpegurl")
        opts = data["quality"]["options"]
        self.assertEqual([o["key"] for o in opts], ["auto", "1080p", "720p", "540p"])
        for opt in opts:
            self.assertTrue(opt["hls"], "转码档必须标 HLS")
            self.assertTrue(opt["transcode"])
            self.assertTrue(opt["url"].startswith("/api/tc/"))
            self.assertEqual(opt["codec"], "h264")

    def test_hls_playlist_rewrite_uses_absolute_api_paths(self):
        # 内核产出的清单里是 init.mp4/seg_00000.m4s 相对名；必须改写成
        # /api/tc/<vid>/<q>/<name> 记名绝对路径，否则 hls.js 按目录解析会丢口令。
        data = _run_node("""
const t = require(%r);
const src = ['#EXTM3U', '#EXT-X-VERSION:7', '#EXT-X-TARGETDURATION:2',
  '#EXT-X-MAP:URI="init.mp4"', '#EXTINF:2.000000,', 'seg_00000.m4s',
  '#EXTINF:2.000000,', 'seg_00001.m4s', '#EXT-X-ENDLIST'].join('\\n') + '\\n';
console.log(JSON.stringify({out: t.rewritePlaylist(src, 'abc', 'auto'),
  root: t.TC_ROOT}));
""" % str(COMPAT.parent / "compat-tc.js"))
        out = data["out"]
        self.assertIn('#EXT-X-MAP:URI="/api/tc/abc/auto/init.mp4"', out)
        self.assertIn("/api/tc/abc/auto/seg_00000.m4s", out)
        self.assertIn("/api/tc/abc/auto/seg_00001.m4s", out)

    def test_vod_playlist_is_seekable(self):
        # 静态 VOD 清单：每片 2 秒、总片数由时长决定、整条清单是一条连续时间轴
        # （不能声明 DISCONTINUITY，否则播放器每个分片边界都会重置时间轴）
        # 末尾必须有 ENDLIST —— 没有 ENDLIST 时 #EXT-X-START 续播注入不进去。
        data = _run_node("""
const t = require(%r);
const txt = t.playlistText('abc', 'auto', 20);
const lines = txt.trim().split('\\n');
console.log(JSON.stringify({txt, lines: lines.length,
  disc: lines.filter(l => l === '#EXT-X-DISCONTINUITY').length,
  segs: lines.filter(l => l.indexOf('seg_') >= 0).length,
  infs: lines.filter(l => l.indexOf('#EXTINF') === 0)}));
""" % str(COMPAT.parent / "compat-tc.js"))
        txt = data["txt"]
        self.assertTrue(txt.startswith("#EXTM3U"))
        self.assertIn("#EXT-X-PLAYLIST-TYPE:VOD", txt)
        self.assertIn("#EXT-X-INDEPENDENT-SEGMENTS", txt)
        self.assertTrue(txt.rstrip().endswith("#EXT-X-ENDLIST"))
        self.assertEqual(data["segs"], 10)
        self.assertEqual(data["disc"], 0, "连续时间轴，不应再声明 DISCONTINUITY")
        self.assertEqual(len(data["infs"]), 10)
        self.assertIn("/api/tc/abc/auto/seg_00000.ts?d=20", txt)
        self.assertTrue(all(i == "#EXTINF:2.000," for i in data["infs"]))

    def test_classes_ids_stable(self):
        data = _run_node("""
const c = require(%r);
console.log(JSON.stringify({classes: c.CLASSES, alias: c.CLASS_ALIAS}));
""" % str(COMPAT))
        ids = [c["id"] for c in data["classes"]]
        self.assertIn("short", ids)
        self.assertIn("comic", ids)
        self.assertIn("ai", ids)
        # 旧分类 id 仍要能落到现有分类上，避免老订阅死链
        for legacy in ("human", "rank_human", "rank_comic", "rank_ai"):
            self.assertIn(legacy, data["alias"])
            self.assertIn(data["alias"][legacy], ids)

    def test_loopback_exemption_is_narrow(self):
        data = _run_node("""
const c = require(%r);
const req = {socket: {remoteAddress: '127.0.0.1'}};
const far = {socket: {remoteAddress: '192.168.1.9'}};
console.log(JSON.stringify({
  stream_local: c.localExempt(req, '/stream'),
  api_local: c.localExempt(req, '/api/home'),
  browse_local: c.localExempt(req, '/browse'),
  stream_far: c.localExempt(far, '/stream'),
}));
""" % str(COMPAT))
        self.assertTrue(data["stream_local"])
        self.assertTrue(data["api_local"])
        self.assertFalse(data["browse_local"], "免鉴权不能扩散到内核其它接口")
        self.assertFalse(data["stream_far"])


@unittest.skipUnless(NODE, "需要 node")
class CorePatchTests(unittest.TestCase):
    def test_server_mounts_compat_and_reports_version(self):
        text = (COMPAT.parent / "server.js").read_text(encoding="utf-8")
        self.assertIn("require('./compat')", text)
        self.assertIn("Compat.handle(", text)
        self.assertIn("Compat.localExempt(", text)
        self.assertIn("m.version = Config.version();", text)
        self.assertIn("m.transcode = Compat.transcodeStats();", text)

    def test_launcher_does_not_open_browser(self):
        cfg = json.loads((COMPAT.parent.parent / "config" / "config.json").read_text(encoding="utf-8"))
        self.assertFalse(cfg["launcher"]["open_browser"])


if __name__ == "__main__":
    unittest.main()
