/* fnmedia 弹幕注入层（Web 端「反渗透」方案）
 *
 * fnOS 影视 Web 前端的页面与脚本都由 nginx 转给 /var/run/trim_media.sock，也就是
 * 必经本进程。所以这里不必改 fnOS 的静态文件：
 *   1) 代理层在 HTML 响应里插入 <script src="/v/danmaku/inject.js" defer>；
 *   2) 本脚本在播放器页找到 <video>，按 URL 里的 guid 取片名/季/集，
 *      向本服务要弹幕，再叠一层 canvas（pointer-events:none）画在画面上。
 *
 * 约束：不改播放器 DOM、不拦事件、不改变选线/清单/分片；弹幕失败全部静默。
 * 只有管理台「播放设置 → 弹幕 → 在播放器中加载弹幕」为开时才工作。
 */
(function () {
  "use strict";
  if (window.__fnmediaDanmaku) return;
  window.__fnmediaDanmaku = true;

  var DEBUG = /(?:^|[?&])dmdebug=1(?:&|$)/.test(location.search);
  var ST = {
    video: null, layer: null, canvas: null, ctx: null,
    W: 0, H: 0, comments: [], idx: 0, active: [], lanes: [],
    lastT: -1, topLane: 0, raf: 0, ready: false, fetching: false,
    on: true, op: 0.88, fs: 22, speed: 1, offset: 0,
    guid: "", title: "", season: 1, episode: 1, mediaGuid: "", bound: false
  };

  function api(path, body, method) {
    method = method || (body ? "POST" : "GET");
    var opt = { method: method, headers: {} };
    if (body) { opt.headers["Content-Type"] = "application/json"; opt.body = JSON.stringify(body); }
    return fetch(path, opt).then(function (r) {
      return r.text().then(function (t) {
        var j = null; try { j = JSON.parse(t); } catch (e) {}
        if (!r.ok) throw new Error((j && (j.msg || j.message)) || ("HTTP " + r.status));
        return j || {};
      });
    });
  }

  /* 复用播放器页面已加载的官方请求客户端，拿到与播放器完全一致的 authx 签名。
   * 直接 fetch /v/api/v1/play/info 在飞牛 Web 0.9.9 会 200 + invalid sign，
   * 片名一直为空，弹幕注入就静默退出。这里从 /v/assets/*.js 里动态找导出
   * o.play.info 的模块，不硬编码带 hash 的文件名，也不复制签名算法。 */
  var officialApiPromise = null;

  function officialApi() {
    if (officialApiPromise) return officialApiPromise;
    var urls = Array.from(new Set(Array.from(
      document.querySelectorAll("script[src],link[rel=modulepreload][href]")
    ).map(function (el) { return el.src || el.href; }).filter(function (url) {
      return url.indexOf("/v/assets/") !== -1 && url.split("?")[0].endsWith(".js");
    })));
    officialApiPromise = (async function () {
      for (var i = 0; i < urls.length; i++) {
        try {
          var m = await import(urls[i]);
          if (m && m.o && m.o.play && typeof m.o.play.info === "function") return m.o;
        } catch (e) {}
      }
      throw new Error("official play api unavailable");
    })();
    return officialApiPromise;
  }

  function loadPlayInfo(guid) {
    return officialApi().then(function (client) {
      return client.play.info({ item_guid: guid });
    }).catch(function () {
      /* 老版本/非官方壳没有可复用的模块时保留原兜底；签名失败会静默。 */
      return api("/v/api/v1/play/info", { item_guid: guid });
    });
  }

  function guidFromLocation() {
    var m = /^\/v\/video\/([0-9A-Za-z:_-]+)/.exec(location.pathname);
    if (m) return decodeURIComponent(m[1]);
    var q = new URLSearchParams(location.search);
    return q.get("guid") || q.get("media_guid") || "";
  }

  function cssColor(n) {
    n = (n >>> 0) & 0xFFFFFF;
    var r = (n >> 16) & 255, g = (n >> 8) & 255, b = n & 255;
    if (r < 24 && g < 24 && b < 24) { r = g = b = 51; }
    return "rgb(" + r + "," + g + "," + b + ")";
  }

  function normalize(list) {
    var out = [];
    for (var i = 0; i < list.length; i++) {
      var c = list[i] || {};
      var text = String(c.text == null ? "" : c.text).replace(/\s+/g, " ").trim();
      if (!text) continue;
      var mode = Number(c.mode) || 1;
      if (mode !== 1 && mode !== 4 && mode !== 5) mode = 1;
      out.push({ t: Math.max(0, Number(c.time) || 0), m: mode,
                 c: Number.isFinite(Number(c.color)) ? Number(c.color) : 16777215, s: text });
    }
    out.sort(function (a, b) { return a.t - b.t; });
    return out;
  }

  function measure(text) {
    if (!ST.ctx) return 0;
    ST.ctx.font = "600 " + ST.fs + "px -apple-system,'PingFang SC','Microsoft YaHei',sans-serif";
    return ST.ctx.measureText(text).width;
  }

  function fullscreenEl() { return document.fullscreenElement || document.webkitFullscreenElement || null; }

  function ensureLayer() {
    if (!ST.video) return;
    var host = fullscreenEl() || document.body;
    if (!ST.layer) {
      var d = document.createElement("div");
      d.setAttribute("data-fnmedia-danmaku", "1");
      d.style.cssText = "position:fixed;left:0;top:0;width:0;height:0;overflow:hidden;" +
        "pointer-events:none;z-index:2147483000;contain:strict;";
      var c = document.createElement("canvas");
      c.style.cssText = "width:100%;height:100%;display:block;pointer-events:none;";
      d.appendChild(c);
      ST.layer = d; ST.canvas = c; ST.ctx = c.getContext("2d");
    }
    if (ST.layer.parentNode !== host) host.appendChild(ST.layer);
    fit();
  }

  function fit() {
    if (!ST.video || !ST.layer || !ST.ctx) return;
    var r = ST.video.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) { ST.layer.style.display = "none"; return; }
    ST.layer.style.display = "block";
    ST.layer.style.left = r.left + "px";
    ST.layer.style.top = r.top + "px";
    ST.layer.style.width = r.width + "px";
    ST.layer.style.height = r.height + "px";
    var dpr = Math.min(window.devicePixelRatio || 1, 2);
    var w = Math.max(1, Math.round(r.width * dpr)), h = Math.max(1, Math.round(r.height * dpr));
    if (ST.canvas.width !== w || ST.canvas.height !== h) {
      ST.canvas.width = w; ST.canvas.height = h;
      ST.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    }
    ST.W = r.width; ST.H = r.height;
    var lanes = Math.max(1, Math.floor((r.height * 0.72) / (ST.fs + 12)));
    if (lanes !== ST.lanes.length) {
      ST.lanes = [];
      for (var i = 0; i < lanes; i++) ST.lanes.push({ freeAt: 0 });
    }
  }

  function reset() {
    ST.idx = 0; ST.lastT = -1; ST.topLane = 0; ST.active = [];
    ST.lanes.forEach(function (l) { l.freeAt = 0; });
    if (ST.ctx) ST.ctx.clearRect(0, 0, ST.W, ST.H);
  }

  function pickLane(now) {
    var best = 0, bestFree = Infinity;
    for (var i = 0; i < ST.lanes.length; i++) {
      var l = ST.lanes[i];
      if (now >= l.freeAt) return i;
      if (l.freeAt < bestFree) { bestFree = l.freeAt; best = i; }
    }
    return best;
  }

  function push(c, now) {
    var w = measure(c.s);
    if (c.m === 1) {
      var lane = pickLane(now), l = ST.lanes[lane];
      var t0 = Math.max(now, l.freeAt), dur = 7000 / ST.speed;
      var vx = (ST.W + w) / dur;
      l.freeAt = t0 + (w / vx) + 160;
      ST.active.push({ k: 1, s: c.s, col: cssColor(c.c), w: w, lane: lane, t0: t0, dur: dur });
    } else {
      ST.active.push({ k: c.m, s: c.s, col: cssColor(c.c), w: w, lane: ST.topLane++ % 3,
                       t0: now, dur: 4200 / ST.speed });
    }
  }

  function draw(now) {
    if (!ST.ctx) return;
    var t = (ST.video.currentTime || 0) * 1000 - ST.offset * 1000;
    if (Math.abs(t - ST.lastT) > 1500) reset();
    ST.ctx.clearRect(0, 0, ST.W, ST.H);
    while (ST.idx < ST.comments.length && ST.comments[ST.idx].t <= t) push(ST.comments[ST.idx++], now);
    ST.active = ST.active.filter(function (a) { return now - a.t0 <= a.dur; });
    if (!ST.on) { ST.lastT = t; return; }
    var lineH = ST.fs + 12;
    ST.ctx.font = "600 " + ST.fs + "px -apple-system,'PingFang SC','Microsoft YaHei',sans-serif";
    ST.ctx.lineWidth = Math.max(2, ST.fs / 9);
    ST.ctx.strokeStyle = "rgba(0,0,0," + (0.58 * ST.op) + ")";
    ST.ctx.globalAlpha = ST.op;
    for (var i = 0; i < ST.active.length; i++) {
      var a = ST.active[i], age = now - a.t0;
      if (age < 0) continue;
      var x, y;
      if (a.k === 1) { x = ST.W - (age / a.dur) * (ST.W + a.w); y = lineH * (a.lane + 1) - 4; }
      else { x = (ST.W - a.w) / 2; y = a.k === 5 ? lineH * (a.lane + 1) - 4 : ST.H - lineH * (a.lane + 1); }
      ST.ctx.strokeText(a.s, x, y);
      ST.ctx.fillStyle = a.col;
      ST.ctx.fillText(a.s, x, y);
    }
    ST.ctx.globalAlpha = 1;
    ST.lastT = t;
  }

  function tick(now) {
    ST.raf = requestAnimationFrame(tick);
    fit();
    if (!ST.ready || !ST.video || ST.video.paused) return;
    draw(now);
  }

  function loadDanmaku() {
    if (!ST.title) return;
    ST.fetching = true;
    api("/v/api/ext/danmaku/comments",
        { title: ST.title, season: ST.season, episode: ST.episode })
      .then(function (r) {
        var d = (r && r.data) || {};
        ST.comments = normalize(d.items || d.comments || []);
        reset();
        ST.ready = true;
        if (DEBUG) console.log("[dm] loaded", ST.comments.length, "comments for", ST.title);
      })
      .catch(function (e) { if (DEBUG) console.warn("[dm] comments failed", e); })
      .then(function () { ST.fetching = false; });
  }

  function bindVideo(v) {
    if (ST.video === v) return;
    ST.video = v;
    ST.bound = true;
    reset();
    ensureLayer();
    var guid = guidFromLocation();
    if (!guid) return;
    ST.guid = guid;
    loadPlayInfo(guid).then(function (r) {
      var d = (r && r.data) || {}, it = d.item || {};
      ST.mediaGuid = d.media_guid || it.media_guid || guid;
      ST.title = it.tv_title || it.title || "";
      ST.season = it.season_number || 1;
      ST.episode = it.episode_number || 1;
      if (DEBUG) console.log("[dm] play/info", ST.title, ST.season, ST.episode);
      loadDanmaku();
    }).catch(function (e) { if (DEBUG) console.warn("[dm] play/info failed", e); });
  }

  function scan() {
    if (!ST.enabled) return;
    var v = document.querySelector("video");
    if (v && v !== ST.video) bindVideo(v);
    else if (ST.video && !document.contains(ST.video)) { ST.video = null; reset(); }
  }

  function boot() {
    api("/v/api/ext/danmaku/status").then(function (r) {
      var d = (r && r.data) || {};
      var on = !!(d.running || d.external);
      if (!on) { if (DEBUG) console.log("[dm] component off"); return; }
      ST.enabled = true;
      scan();
      setInterval(scan, 1200);          // SPA 换片/换播放器元素
      document.addEventListener("fullscreenchange", function () { setTimeout(fit, 60); });
      document.addEventListener("webkitfullscreenchange", function () { setTimeout(fit, 60); });
      window.addEventListener("resize", fit, { passive: true });
      document.addEventListener("keydown", function (e) {
        if (e.target && /INPUT|TEXTAREA/.test(e.target.tagName)) return;
        if (e.key === "d" || e.key === "D") {
          ST.on = !ST.on;
          if (!ST.on && ST.ctx) ST.ctx.clearRect(0, 0, ST.W, ST.H);
        }
      });
      tick(performance.now());
      if (DEBUG) {
        window.__fnmediaDanmakuState = ST;
        /* 自动化验证钩子：真实播放器里 video 没有 src 时不会走时钟，这里允许手动推进。 */
        window.__fnmediaDanmakuTest = {
          fit: fit,
          reset: reset,
          push: function (c) { push(c, performance.now()); },
          draw: function () { draw(performance.now()); },
          canvasPixels: function () {
            if (!ST.canvas) return 0;
            var d = ST.ctx.getImageData(0, 0, ST.canvas.width, ST.canvas.height).data;
            var n = 0;
            for (var i = 3; i < d.length; i += 4) if (d[i] > 0) n++;
            return n;
          }
        };
      }
    }).catch(function () { /* 静默 */ });
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot);
  else boot();
})();
