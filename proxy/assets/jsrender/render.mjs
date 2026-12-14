import { spawn } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

// 无头 Chromium + CDP 的最小渲染器：给不支持 JS 的解析路径提供「执行完 JS 后的 DOM」。
// 只用 Node 内置能力（node >= 22 自带全局 WebSocket），不依赖 playwright/puppeteer。
//
// 进程卫生（2026-12-12）：chromium 必须独立进程组启动，退出时按「进程组」回收，
// 否则只杀主进程会留下 zygote/gpu/renderer 孤儿（每个几百 MB，长期堆积会把
// 整机内存吃满、触发 swap，表现为海报/搜索/播放全面变慢）；超时被 kill 时
// 也要靠 SIGTERM/SIGINT/exit 钩子兜底清理 profile 目录。
const url = process.argv[2];
const waitMs = parseInt(process.argv[3] || '2500', 10);
const CHROME = process.env.FNM_JS_CHROME || '/root/.cache/ms-playwright/chromium-1228/chrome-linux64/chrome';
const UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36';
// profile 目录一律落在工作区（禁止占系统盘 /tmp），根目录由 Python 侧传入。
const PROF_ROOT = process.env.FNM_JS_PROFILE_ROOT || path.join(process.cwd(), '.work', 'tmp', 'jsrender');

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function readPort(prof, deadline) {
  return new Promise((resolve, reject) => {
    const tick = () => {
      try {
        const txt = fs.readFileSync(path.join(prof, 'DevToolsActivePort'), 'utf8').trim().split('\n');
        if (txt[0]) return resolve(parseInt(txt[0], 10));
      } catch {}
      if (Date.now() > deadline) return reject(new Error('chrome devtools port timeout'));
      setTimeout(tick, 60);
    };
    tick();
  });
}

let prof = '';
let chrome = null;
let cleaned = false;

function cleanup() {
  if (cleaned) return;
  cleaned = true;
  try { chrome && process.kill(-chrome.pid, 'SIGKILL'); } catch {}
  try { chrome && chrome.kill('SIGKILL'); } catch {}
  if (prof) { try { fs.rmSync(prof, { recursive: true, force: true }); } catch {} }
}

for (const sig of ['SIGTERM', 'SIGINT', 'SIGHUP']) {
  process.on(sig, () => { cleanup(); process.exit(1); });
}
process.on('exit', cleanup);

async function main() {
  try { fs.mkdirSync(PROF_ROOT, { recursive: true }); } catch {}
  prof = fs.mkdtempSync(path.join(PROF_ROOT, 'run-'));
  const args = [
    '--headless=new', '--no-sandbox', '--disable-gpu', '--disable-dev-shm-usage',
    '--remote-debugging-port=0', '--user-data-dir=' + prof,
    '--window-size=1280,2000', '--disable-background-networking', 'about:blank'
  ];
  if (process.env.FNM_JS_IGNORE_CERT !== '0') args.splice(1, 0, '--ignore-certificate-errors');
  // 代理：默认直连（系统代理变量已由 Python 侧摘除，这里再显式关掉 chrome 自己的探测）；
  // 需要走代理时用 FNM_JS_PROXY 指定，绝不隐式读取系统代理。
  if (process.env.FNM_JS_PROXY) args.splice(1, 0, '--proxy-server=' + process.env.FNM_JS_PROXY);
  else args.splice(1, 0, '--no-proxy-server');
  // detached=true → chromium 自成进程组，收尾可以用 killpg 一并回收它拉起的子进程。
  chrome = spawn(CHROME, args, { stdio: ['ignore', 'ignore', 'ignore'], detached: true });
  let ws = null;
  let messages = [];
  try {
    const port = await readPort(prof, Date.now() + 20000);
    const created = await (await fetch('http://127.0.0.1:' + port + '/json/new?' + encodeURIComponent(url), { method: 'PUT' })).json();
    ws = new WebSocket(created.webSocketDebuggerUrl);
    await new Promise((res, rej) => { ws.onopen = res; ws.onerror = () => rej(new Error('ws error')); });
    let id = 0;
    const pending = new Map();
    ws.onmessage = (ev) => {
      const msg = JSON.parse(ev.data);
      if (msg.id && pending.has(msg.id)) { pending.get(msg.id)(msg); pending.delete(msg.id); return; }
      if (msg.method === 'Network.loadingFailed' && messages.length < 4) {
        messages.push(String((msg.params && msg.params.errorText) || ''));
      }
    };
    const send = (method, params = {}) => new Promise((resolve) => {
      const mid = ++id;
      pending.set(mid, resolve);
      ws.send(JSON.stringify({ id: mid, method, params }));
    });
    await send('Page.enable');
    await send('Network.enable');
    await send('Emulation.setUserAgentOverride', { userAgent: UA, acceptLanguage: 'zh-CN,zh;q=0.9' });
    await send('Page.navigate', { url });
    await sleep(waitMs);
    const evaled = await send('Runtime.evaluate', {
      expression: 'document.documentElement.outerHTML', returnByValue: true
    });
    const html = (evaled.result && evaled.result.result && evaled.result.result.value) || '';
    const href = ((await send('Runtime.evaluate', { expression: 'location.href', returnByValue: true })).result || {}).result?.value || '';
    process.stdout.write(JSON.stringify({ ok: true, url: href, html, netErrors: messages, profile: prof }));
  } catch (err) {
    process.stdout.write(JSON.stringify({ ok: false, error: String((err && err.message) || err), netErrors: messages }));
  } finally {
    try { ws && ws.close(); } catch {}
    cleanup();
  }
}
main().then(() => process.exit(0));
