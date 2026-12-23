'use strict';
/**
 * FNM 兼容层 · 按需分段转码（compat transcode，静态 VOD 清单）。
 *
 * 背景：内核 1.4.x 直出的是片源原编码，红果整库基本只有 HEVC（bytevc1）。
 * 飞牛 Web 播放器（hls.js 管线）只吃 HLS 清单，既播不了直链 MP4，也播不了
 * HEVC：直接 302 到 /direct 会让播放器反复重试后报错。旧 0.14.33 是服务端
 * 整集 ffmpeg 转 H.264 HLS，所以 Web 一直能播，但「起播要等首片」而且清单是
 * EVENT 类型（没有 EXT-X-ENDLIST），播放器只能从头播、拖不动、续播标签也注入
 * 不进去。
 *
 * 这里改成「静态 VOD 清单 + 分片按需转码」：
 *  1. 先按整集时长生成一份**完整 VOD 清单**（全部 #EXTINF + #EXT-X-ENDLIST），
 *     播放器立刻拿到总长度，可任意拖动，app 侧也能正常注入 #EXT-X-START 续播；
 *  2. 某个分片被请求时，才起一个 ffmpeg 从该分片的起点开始顺序产出 TS 分片
 *     （-ss 输入定位 + segment muxer + -segment_start_number），已经产出的分片
 *     直接从磁盘服务，支持 Range；
 *  3. 顺序播放时同一个任务继续往下产，拖动到别处再按需起第二个任务（最多 2 个
 *     并发，空闲 90s 自杀，目录 30 分钟回收），NAS 上不会被转码占满；
 *  4. 时长优先用 /api/detail 带回来的集时长，缺失时用一次 ffprobe（读 moov，
 *     几百毫秒）兜底并缓存。
 *
 * 只用 mpegts 分片（每片自带 SPS/PPS，可独立解码 / 独立定位），不用 fMP4：
 * 独立起转的任务各有一份 init 段，fMP4 的 #EXT-X-MAP 对不上，会导致拖回来黑屏。
 */

const { spawn, spawnSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const Config = require('./util/config');
const Log = require('./util/log');

const FFMPEG = process.env.FFMPEG_PATH || 'ffmpeg';
const FFPROBE = process.env.FFPROBE_PATH || 'ffprobe';
// 默认落在系统临时目录（fd 由 TTL 回收）；部署可用 HONGGUO_TC_DIR 指到数据盘。
const TC_ROOT = process.env.HONGGUO_TC_DIR || path.join(os.tmpdir(), 'hg-tc');
const SEG_SEC = 2;
const MAX_JOBS = 2;
// 慢机器（如 Celeron J3455）整集下载+解密+首片转码可能超过 15s；
// 可用 HONGGUO_TC_WAIT_MS 调整。默认 45s（上限 60s）：低配 NAS 上 3 分钟级
// 整集下载+解密+转码常要 30~50s，15s 会让每个新剧首片必 503（#143）。
const WAIT_SEG_MS = Math.max(100, Math.min(60000,
  Number(process.env.HONGGUO_TC_WAIT_MS) || 45000));
const IDLE_KILL_MS = 90 * 1000;
const TTL_MS = 30 * 60 * 1000;
const DEFAULT_DURATION = 600;
const SEG_NAME_RE = /^seg_(\d{5})\.ts$/;
const VAAPI_DEVICE = process.env.VAAPI_DEVICE || '/dev/dri/renderD128';

const durations = new Map();     // vid -> 秒
const fpsCache = new Map();      // vid -> 源帧率（用于算 GOP 长度）
const STATS = { started: 0, done: 0, failed: 0, cancelled: 0, encoder: '', lastError: '' };

const sleep = (ms) => new Promise((resolve) => { setTimeout(resolve, ms); });

// ---------------- 编码器探测 ----------------

let encCache = { at: 0, active: 'x264', reason: '' };

function ffmpegEncoders() {
  try {
    const r = spawnSync(FFMPEG, ['-hide_banner', '-encoders'], { timeout: 5000, encoding: 'utf8' });
    return String(r.stdout || '');
  } catch (e) {
    return '';
  }
}

function probeEncoder(name) {
  const encoders = ffmpegEncoders();
  if (encoders === '') return '未找到 ffmpeg';
  const codec = name === 'qsv' ? 'h264_qsv' : 'h264_vaapi';
  if (!new RegExp('(^|\\s)' + codec + '(\\s|$)', 'm').test(encoders)) return '当前 ffmpeg 未包含 ' + codec;
  if (process.platform === 'linux' && !fs.existsSync('/dev/dri')) return '未检测到 /dev/dri';
  if (name === 'vaapi' && !fs.existsSync(VAAPI_DEVICE)) return '未检测到 ' + VAAPI_DEVICE;
  const args = ['-hide_banner', '-v', 'error'];
  if (name === 'vaapi') args.push('-vaapi_device', VAAPI_DEVICE);
  args.push('-f', 'lavfi', '-i', 'testsrc=size=128x72:rate=5:duration=0.2');
  if (name === 'vaapi') args.push('-vf', 'format=nv12,hwupload', '-c:v', 'h264_vaapi', '-qp', '23');
  else args.push('-c:v', 'h264_qsv', '-global_quality', '23');
  args.push('-f', 'null', '-');
  try {
    const r = spawnSync(FFMPEG, args, { timeout: 20000, encoding: 'utf8' });
    if (r.status === 0) return '';
    return codec + ' 试编失败：' + String(r.stderr || '').split('\n')[0].slice(0, 160);
  } catch (e) {
    return codec + ' 试编失败：' + String((e && e.message) || e).slice(0, 160);
  }
}

/** 当前可用编码器：x264 / qsv / vaapi（探测结果缓存 60s，失败可自愈）。 */
function encoderInfo() {
  if (encCache.at !== 0 && Date.now() - encCache.at < 60 * 1000) return encCache;
  const configured = String(process.env.TRANSCODE_ENCODER || 'auto').toLowerCase();
  let active = 'x264';
  let reason = '';
  if (configured === 'qsv' || configured === 'auto') {
    const why = probeEncoder('qsv');
    if (why === '') active = 'qsv';
    else reason = why;
  }
  if (active === 'x264' && (configured === 'vaapi' || configured === 'auto')) {
    const why = probeEncoder('vaapi');
    if (why === '') active = 'vaapi';
    else if (reason === '') reason = why;
  }
  if (!['x264', 'qsv', 'vaapi', 'auto'].includes(configured)) reason = '未知 TRANSCODE_ENCODER=' + configured;
  encCache = { at: Date.now(), active, reason };
  STATS.encoder = active;
  return encCache;
}

function videoArgs(enc, gop) {
  // 硬编（QSV/VAAPI）不吃 -force_key_frames，所以只能靠定长 GOP 让 segment muxer
  // 在 2 秒处切。**GOP 必须按源帧率算**：红果有不少 25fps 的剧，写死 60 帧会变成
  // 2.4 秒一个关键帧，切出来的分片 2.42s 而清单仍写 #EXTINF:2.000，播放器时间轴
  // 与真实媒体对不上，真机就表现为隔一会儿卡一下。gop = round(fps * SEG_SEC)。
  const g = String(Math.max(SEG_SEC, Math.round(Number(gop) || 30 * SEG_SEC)));
  if (enc === 'qsv') {
    return ['-c:v', 'h264_qsv', '-global_quality', '24', '-preset', 'veryfast',
      '-forced_idr', '1', '-g', g];
  }
  if (enc === 'vaapi') {
    return ['-vaapi_device', VAAPI_DEVICE, '-vf', 'format=nv12,hwupload',
      '-c:v', 'h264_vaapi', '-qp', '24', '-g', g];
  }
  return ['-c:v', 'libx264', '-preset', 'veryfast', '-crf', '23', '-pix_fmt', 'yuv420p',
    '-force_key_frames', 'expr:gte(t,n_forced*' + SEG_SEC + ')'];
}

/**
 * 源帧率（30 或 25 居多）。gop = round(fps * SEG_SEC)，写死 60 帧会让 25fps 的剧
 * 变成 2.4 秒一个关键帧，切出来的分片 2.42s 而清单写 2.000，真机就隔一会儿卡一下。
 * 注意必须用**异步** spawn：同步 spawnSync 会把 Node 事件循环卡住，而这里探测的正是
 * 自己的 /stream（同一个进程），同步调用只会等到超时、永远拿不到帧率。
 */
function probeFps(vid) {
  const v = String(vid || '').trim();
  if (v === '') return Promise.resolve(30);
  const hit = fpsCache.get(v);
  if (hit) return Promise.resolve(hit);
  return new Promise((resolve) => {
    let done = false;
    const finish = (fps) => {
      if (done) return;
      done = true;
      let f = Number(fps);
      if (!Number.isFinite(f) || f < 5 || f > 120) f = 30;
      f = Math.round(f * 100) / 100;
      fpsCache.set(v, f);
      resolve(f);
    };
    let out = '';
    let child;
    try {
      child = spawn(FFPROBE, ['-v', 'error', '-select_streams', 'v:0',
        '-show_entries', 'stream=r_frame_rate', '-read_intervals', '%+2',
        '-of', 'default=nw=1:nk=1', streamUrl(v)], { stdio: ['ignore', 'pipe', 'ignore'] });
    } catch (e) { finish(30); return; }
    const timer = setTimeout(() => { try { child.kill('SIGKILL'); } catch (e) { /* ignore */ } finish(30); }, 4000);
    child.stdout.on('data', (c) => { out += c.toString(); });
    child.on('error', () => { clearTimeout(timer); finish(30); });
    child.on('exit', () => {
      clearTimeout(timer);
      const first = out.trim().split('\n')[0] || '';
      const m = /^(\d+)\/(\d+)$/.exec(first);
      if (m && Number(m[2]) > 0) finish(Number(m[1]) / Number(m[2]));
      else finish(first);
    });
  });
}

function corePort() {
  // Config.num 会按 ENV_OF 先读 PORT（systemd 单元里就是 PORT=8787），
  // 再回落到 server/config/config.json 的 api.port。
  const p = Number(Config.num('api.port', 8787));
  return Number.isFinite(p) && p > 0 ? Math.trunc(p) : 8787;
}

function streamUrl(vid) {
  return 'http://127.0.0.1:' + corePort() + '/stream?vid=' + encodeURIComponent(vid)
    + '&quality=auto';
}

// ---------------- 时长 ----------------

/** /api/detail 带回来的集时长（秒），命中就省掉 ffprobe。 */
function noteDuration(vid, seconds) {
  const v = String(vid || '').trim();
  const d = Number(seconds);
  if (v === '' || !Number.isFinite(d) || d <= 0) return;
  if (d > 24 * 3600) return;
  durations.set(v, d);
}

/**
 * 读整集时长（ffprobe 读 moov，几百毫秒）。**必须异步**：它请求的是本进程自己的
 * /stream，spawnSync 会把事件循环卡死，只能等到 10s 超时、永远拿不到时长
 * （之前清单因此退化成兜底 600s，播放器以为有 10 分钟，末尾取片全 503）。
 */
function probeDuration(vid) {
  const v = String(vid || '').trim();
  if (v === '') return Promise.resolve(0);
  return new Promise((resolve) => {
    let done = false;
    const finish = (d) => {
      if (done) return;
      done = true;
      const n = Number(d);
      resolve(Number.isFinite(n) && n > 0 && n < 24 * 3600 ? n : 0);
    };
    let out = '';
    let child;
    try {
      child = spawn(FFPROBE, ['-v', 'error', '-show_entries', 'format=duration',
        '-of', 'default=nw=1:nk=1', streamUrl(v)], { stdio: ['ignore', 'pipe', 'ignore'] });
    } catch (e) { finish(0); return; }
    const timer = setTimeout(() => { try { child.kill('SIGKILL'); } catch (e) { /* ignore */ } finish(0); }, 10000);
    child.stdout.on('data', (c) => { out += c.toString(); });
    child.on('error', () => { clearTimeout(timer); finish(0); });
    child.on('exit', () => { clearTimeout(timer); finish(String(out).trim()); });
  });
}

/** 只读缓存（同步，供 /api/play 等快速路径用；未知返回 0）。 */
function durationOf(vid) {
  const v = String(vid || '').trim();
  return durations.get(v) || 0;
}

/** 缓存没有就异步探测一次（清单总片数依赖它）。 */
async function ensureDuration(vid) {
  const v = String(vid || '').trim();
  const hit = durations.get(v);
  if (hit) return hit;
  const d = await probeDuration(v);
  if (d > 0) durations.set(v, d);
  return d;
}

// ---------------- 分片按需转码 ----------------

// 每个分片独立转码（-ss 精确定位 + -t 2 秒），产出即精确 2 秒，清单里的
// EXTINF 与真实时长一致，索引 i 就对应视频第 2i 秒，拖动不会累积漂移。
// 先写 .tmp 再原子改名：播放器永远拿不到写了一半的分片。



function segPath(vid, quality, idx) {
  const name = 'seg_' + String(idx).padStart(5, '0') + '.ts';
  return path.join(jobDir(vid, quality), name);
}

function jobDir(vid, quality) {
  return path.join(TC_ROOT, (String(vid) + '-' + String(quality)).replace(/[^0-9A-Za-z_-]/g, '_'));
}

function segNameRe() { return SEG_NAME_RE; }

/**
 * 顺序产出器：一次 ffmpeg 从 startIdx 起连续写 TS 分片（segment muxer）。
 *
 * 早期版本是「每个分片起一次 ffmpeg -ss/-t」，实测真机播放会卡顿：每次独立
 * 编码都要重新探测/重播种，分片之间的时间戳与帧节奏不连续，播放器每 2 秒就
 * 遇到一次断点。改成同一个 ffmpeg 会话连续产出——分片边界由 segment muxer 在
 * 关键帧处切，帧与帧之间完全连续；只有拖动到尚未产出的位置才重启一次。
 */
const workers = new Map();   // key -> { proc, startIdx, curIdx, dir, lastReq, pid }
const keyLocks = new Map();  // key -> Promise（串行化同一视频的启停）

function keyOf(vid, quality) { return String(vid) + '|' + String(quality); }

function segPathOf(dir, idx) {
  return path.join(dir, 'seg_' + String(idx).padStart(5, '0') + '.ts');
}

function segReady(file) {
  try {
    const st = fs.statSync(file);
    return st.size > 0;
  } catch (e) {
    return false;
  }
}

function killWorker(w, why) {
  if (!w) return;
  w.intentional = true;   // 主动停（拖动/淘汰/超时）不算失败
  workers.delete(w.key);
  try { w.proc.kill('SIGTERM'); } catch (e) { /* ignore */ }
  const t = setTimeout(() => { try { w.proc.kill('SIGKILL'); } catch (e) { /* ignore */ } }, 1500);
  if (t.unref) t.unref();
  STATS.cancelled += 1;
  if (why) Log.info && Log.info('[tc] 停止转码 ' + w.key + '：' + why);
}

function workerAlive(w) {
  return !!w && w.proc.exitCode === null && w.proc.signalCode === null;
}

async function startWorker(vid, quality, startIdx) {
  const key = keyOf(vid, quality);
  const gop = (await probeFps(vid)) * SEG_SEC;
  const dir = jobDir(vid, quality);
  fs.mkdirSync(dir, { recursive: true });
  // 清掉上一轮的清单，避免「新位置的分片名恰好和旧清单一模一样」时误判已产出
  try { fs.rmSync(path.join(dir, '_worker.m3u8'), { force: true }); } catch (e) { /* ignore */ }
  const enc = encoderInfo().active;
  const args = ['-hide_banner', '-v', 'error', '-nostdin',
    '-ss', String((startIdx * SEG_SEC).toFixed(3)),
    '-i', streamUrl(vid),
    '-map', '0:v:0', '-map', '0:a:0?',
    ...videoArgs(enc, gop),
    '-c:a', 'aac', '-b:a', '128k', '-ac', '2',
    '-max_muxing_queue_size', '1024',
    // 输出侧：把本段的时间轴接回绝对位置，重启会话（拖动）后 PTS 也保持单调，
    // 整条清单因此可以是一条连续时间线（不需要 EXT-X-DISCONTINUITY）。
    '-output_ts_offset', String((startIdx * SEG_SEC).toFixed(3)),
    '-f', 'hls',
    '-hls_time', String(SEG_SEC),
    '-hls_list_size', '0',
    '-hls_flags', 'independent_segments',
    '-hls_segment_type', 'mpegts',
    '-hls_segment_filename', path.join(dir, 'seg_%05d.ts'),
    '-start_number', String(startIdx),
    path.join(dir, '_worker.m3u8')];
  let proc;
  try {
    proc = spawn(FFMPEG, args, { stdio: ['ignore', 'ignore', 'pipe'] });
  } catch (e) {
    const err = new Error('转码进程启动失败：' + String((e && e.message) || e));
    err.status = 503;
    throw err;
  }
  const w = { key, proc, startIdx, curIdx: startIdx - 1, dir, lastReq: Date.now() };
  workers.set(key, w);
  STATS.started += 1;
  let stderr = '';
  proc.stderr.on('data', (c) => { stderr = (stderr + c.toString()).slice(-2000); });
  proc.on('exit', (code) => {
    if (workers.get(key) === w) workers.delete(key);
    if (code === 0) { STATS.done += 1; w.curIdx = Number.MAX_SAFE_INTEGER; return; }
    if (w.intentional) return;
    STATS.failed += 1;
    STATS.lastError = (stderr || ('ffmpeg 退出码 ' + code)).slice(-400);
    if (code !== null) Log.warn && Log.warn('[tc] 转码退出（' + code + '）：' + STATS.lastError);
  });
  return w;
}

/**
 * 分片「写完」的判据：ffmpeg 的 hls muxer 是「写完一片、才往自己清单里加一行」。
 * 只看文件存在会把正在写的半片发给播放器（TS 截断 → 播放器解码报错/卡顿），
 * 所以要求 _worker.m3u8 里已经出现该分片名。
 */
/** 读 worker 自己的清单，返回已完整产出的最大分片序号（-1 表示还没产出）。 */
function publishedMax(dir) {
  let text;
  try { text = fs.readFileSync(path.join(dir, '_worker.m3u8'), 'utf8'); } catch (e) { return -1; }
  let max = -1;
  const re = /seg_(\d{5})\.ts/g;
  let m;
  while ((m = re.exec(text)) !== null) {
    const v = parseInt(m[1], 10);
    if (v > max) max = v;
  }
  return max;
}

function segPublished(dir, idx) {
  const name = 'seg_' + String(idx).padStart(5, '0') + '.ts';
  try {
    const text = fs.readFileSync(path.join(dir, '_worker.m3u8'), 'utf8');
    return text.indexOf(name) !== -1;
  } catch (e) {
    return false;
  }
}

/** 等待 worker 产出到 idx。 */
async function waitForSeg(w, idx, timeoutMs) {
  const file = segPathOf(w.dir, idx);
  const deadline = Date.now() + timeoutMs;
  const track = () => {
    const pm = publishedMax(w.dir);
    if (pm > w.curIdx) w.curIdx = pm;
  };
  while (Date.now() < deadline) {
    track();
    if (segPublished(w.dir, idx) && segReady(file)) return true;
    if (!workerAlive(w)) return segPublished(w.dir, idx) && segReady(file);
    await sleep(60);
  }
  track();
  return segPublished(w.dir, idx) && segReady(file);
}

function withKeyLock(key, fn) {
  const prev = keyLocks.get(key) || Promise.resolve();
  const next = prev.then(fn, fn);
  // 注意：不能再对 next 调 .finally()——那会派生一个可能 reject 的新 Promise，
  // Node 24 默认 --unhandled-rejections=throw，分片一超时整个内核进程就被带崩
  // （2026-12-09 生产实测：seg 超时 → process exit 1 → 播放器连接被重置）。
  const done = () => { if (keyLocks.get(key) === next) keyLocks.delete(key); };
  next.then(done, done);
  keyLocks.set(key, next.catch(() => {}));
  return next;
}

/** 确保分片存在：命中磁盘直接返回；否则让顺序产出器产出（必要时重启到该位置）。 */
async function buildSegment(vid, quality, idx) {
  const dir = jobDir(vid, quality);
  const out = segPathOf(dir, idx);
  if (segReady(out)) return out;

  const key = keyOf(vid, quality);
  return withKeyLock(key, async () => {
    if (segReady(out)) return out;

    // 同时只养最多 MAX_JOBS 个产出器：超了就淘汰最久没被请求的那个
    if (workers.size >= MAX_JOBS && !workers.has(key)) {
      let victim = null;
      for (const w of workers.values()) {
        if (!victim || w.lastReq < victim.lastReq) victim = w;
      }
      if (victim) killWorker(victim, '并发上限，淘汰最久未用的任务');
    }

    let w = workers.get(key);
    const ahead = w ? idx - w.curIdx : Number.MAX_SAFE_INTEGER;
    // 已有产出器且目标没跑太远（<= 60 片 ≈ 120s）就等它顺序产出；
    // 否则（首次请求 / 大步前跳 / 向后跳）重启到目标位置。
    if (!w || !workerAlive(w) || ahead > 60 || idx < w.startIdx) {
      if (w) {
        Log.warn && Log.warn('[tc] 重启产出器 ' + key + ' idx=' + idx + ' start=' + w.startIdx
          + ' cur=' + w.curIdx + ' ahead=' + ahead + ' alive=' + workerAlive(w));
        killWorker(w, '请求位置跳转');
      }
      w = await startWorker(vid, quality, idx);
    }
    w.lastReq = Date.now();
    const ok = await waitForSeg(w, idx, WAIT_SEG_MS);
    if (!ok) {
      // 慢硬件上整集下载+解密+首片转码可能超过等待窗口。此时只让本次请求
      // 返回 503 让客户端稍后重试，不能杀掉仍在正常推进的转码进程：
      // 杀掉后下一次重试又要从 /stream 整集下载/解密重新开始，形成
      // 「一直超时、多试几次才成功」且 CPU 反复冲高的循环。
      if (workerAlive(w)) {
        Log.warn && Log.warn('[tc] 分片暂未产出，保留转码继续等待 ' + key
          + ' idx=' + idx + ' start=' + w.startIdx + ' cur=' + w.curIdx);
      } else {
        killWorker(w, '分片超时');
      }
      const err = new Error('转码分片超时，请稍后重试');
      err.status = 503;
      throw err;
    }
    return out;
  });
}

/** 把清单里的相对分片名改写成 /api/tc/<vid>/<q>/<name> 绝对路径（幂等）。 */
function rewritePlaylist(text, vid, quality) {
  const base = '/api/tc/' + encodeURIComponent(vid) + '/' + String(quality) + '/';
  return String(text || '').split('\n').map((line) => {
    const raw = line.trim();
    if (raw === '') return line;
    if (raw.charAt(0) === '#') {
      return line.replace(/URI="([^"]+)"/g, (m, uri) => {
        if (/^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(uri) || uri.charAt(0) === '/') return m;
        return 'URI="' + base + path.basename(uri) + '"';
      });
    }
    if (/^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(raw) || raw.charAt(0) === '/') return line;
    return base + path.basename(raw);
  }).join('\n');
}

function playlistText(vid, quality, total) {
  const lines = [
    '#EXTM3U',
    '#EXT-X-VERSION:3',
    '#EXT-X-TARGETDURATION:' + String(SEG_SEC),
    '#EXT-X-MEDIA-SEQUENCE:0',
    '#EXT-X-PLAYLIST-TYPE:VOD',
    '#EXT-X-INDEPENDENT-SEGMENTS',
  ];
  const count = Math.max(1, Math.ceil(total / SEG_SEC));
  for (let i = 0; i < count; i += 1) {
    const last = Math.min(SEG_SEC, total - i * SEG_SEC);
    // 分片由同一个 ffmpeg 会话连续写出（PTS 实测 1.466/3.466/5.466… 每片精确 +2s），
    // 拖动重启会话时也用 -output_ts_offset 把 PTS 接回绝对时间轴。整条清单是一条
    // 连续时间线，**不能**声明 #EXT-X-DISCONTINUITY：那会让 hls.js 在每个 2 秒边界
    // 重置时间轴与解码器，真机表现就是周期性卡顿（2026-12-09 真机反馈确认）。
    lines.push('#EXTINF:' + last.toFixed(3) + ',');
    lines.push('/api/tc/' + encodeURIComponent(vid) + '/' + String(quality)
      + '/seg_' + String(i).padStart(5, '0') + '.ts?d=' + total);
  }
  lines.push('#EXT-X-ENDLIST');
  return lines.join('\n') + '\n';
}

function hlsOptions(vid) {
  const total = durationOf(vid);
  const qs = total > 0 ? ('?d=' + total) : '';
  const url = (q) => '/api/tc/' + encodeURIComponent(vid) + '/' + encodeURIComponent(q)
    + '/index.m3u8' + qs;
  const opt = (key, label, height) => ({
    key, label, height, codec: 'h264', transcode: true, hls: true, url: url(key),
  });
  return [
    opt('auto', '自动（最高）', 1080),
    opt('1080p', '1080P', 1080),
    opt('720p', '720P', 720),
    opt('540p', '540P', 540),
  ];
}

function sendText(res, status, text, extra) {
  const body = Buffer.from(String(text), 'utf8');
  const headers = {
    'Content-Type': 'application/vnd.apple.mpegurl; charset=utf-8',
    'Content-Length': String(body.length),
    'Cache-Control': 'no-store',
    'Access-Control-Allow-Origin': '*',
  };
  Object.assign(headers, extra || {});
  res.writeHead(status, headers);
  res.end(body);
}

function sendEmpty(res, status, extra) {
  const headers = { 'Content-Length': '0', 'Access-Control-Allow-Origin': '*' };
  Object.assign(headers, extra || {});
  res.writeHead(status, headers);
  res.end();
}

/** GET /api/tc/<vid>/<q>/index.m3u8[?d=秒]：静态 VOD 清单，立刻返回。 */
async function servePlaylist(req, res, vid, quality, qs) {
  let total = Number(qs && qs.d);
  if (!Number.isFinite(total) || total <= 0) total = durationOf(vid);
  // 时长未知时异步读一次（不能同步读，原因见 probeDuration 注释）；仍失败才兜底。
  if (!Number.isFinite(total) || total <= 0) total = await ensureDuration(vid);
  if (!Number.isFinite(total) || total <= 0) total = DEFAULT_DURATION;
  sendText(res, 200, playlistText(vid, quality, total), { 'X-Stream-Transcode': '1' });
  // 播放器拿到清单后会立刻要第 0 片；这里先把产出器起起来，把「冷启动 1.4s」
  // 摊到清单请求之后的空档里（失败无所谓，真正取片时会重试）。
  const first = segPathOf(jobDir(vid, quality), 0);
  if (!segReady(first) && !workers.has(keyOf(vid, quality))) {
    buildSegment(vid, quality, 0).catch(() => {});
  }
}

/** GET /api/tc/<vid>/<q>/seg_XXXXX.ts[?d=秒]：按需转码该分片，失败给 Retry-After。 */
async function serveSegment(req, res, vid, quality, name) {
  const m = SEG_NAME_RE.exec(String(name || ''));
  if (m === null) { sendEmpty(res, 404); return; }
  const idx = parseInt(m[1], 10);
  let file = null;
  try {
    file = await buildSegment(vid, quality, idx);
  } catch (e) {
    sendEmpty(res, (e && e.status) || 503, { 'Retry-After': '2' });
    return;
  }
  sendFile(req, res, file);
}

function sendFile(req, res, file) {
  let stat;
  try { stat = fs.statSync(file); } catch (e) { sendEmpty(res, 404); return; }
  const size = stat.size;
  const headers = {
    'Content-Type': 'video/mp2t',
    'Accept-Ranges': 'bytes',
    'Cache-Control': 'no-store',
    'Access-Control-Allow-Origin': '*',
  };
  const range = String((req && req.headers && req.headers.range) || '');
  const m = /^bytes=(\d*)-(\d*)$/.exec(range.trim());
  if (m !== null && (m[1] !== '' || m[2] !== '')) {
    let start = m[1] === '' ? 0 : parseInt(m[1], 10);
    let end = m[2] === '' ? size - 1 : parseInt(m[2], 10);
    if (!Number.isFinite(start) || start < 0) start = 0;
    if (!Number.isFinite(end) || end >= size) end = size - 1;
    if (start > end) {
      res.writeHead(416, { 'Content-Range': 'bytes */' + size, 'Content-Length': '0' });
      res.end();
      return;
    }
    headers['Content-Range'] = 'bytes ' + start + '-' + end + '/' + size;
    headers['Content-Length'] = String(end - start + 1);
    res.writeHead(206, headers);
    fs.createReadStream(file, { start, end }).pipe(res);
    return;
  }
  headers['Content-Length'] = String(size);
  res.writeHead(200, headers);
  fs.createReadStream(file).pipe(res);
}

function stats() {
  const enc = encoderInfo();
  return {
    enabled: true,
    encoder: enc.active,
    reason: enc.reason,
    active: workers.size,
    limit: MAX_JOBS,
    started: STATS.started,
    done: STATS.done,
    failed: STATS.failed,
    cancelled: STATS.cancelled,
    lastError: STATS.lastError,
  };
}

// ---------------- 回收 ----------------

function sweep() {
  const now = Date.now();
  let names = [];
  try { names = fs.readdirSync(TC_ROOT); } catch (e) { return; }
  for (const name of names) {
    const dir = path.join(TC_ROOT, name);
    try {
      const st = fs.statSync(dir);
      if (now - st.mtimeMs > TTL_MS) fs.rmSync(dir, { recursive: true, force: true });
    } catch (e) { /* ignore */ }
  }
}

const sweepTimer = setInterval(sweep, 60 * 1000);
if (sweepTimer.unref) sweepTimer.unref();

module.exports = {
  servePlaylist, serveSegment, hlsOptions, rewritePlaylist, noteDuration,
  durationOf, ensureDuration, stats, encoderInfo, startJob: buildSegment, segPath, TC_ROOT, SEG_SEC,
  playlistText,
};
