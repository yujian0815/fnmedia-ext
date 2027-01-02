/* fnmedia 弹幕注入层：独立 Canvas、完整设置面板、官方签名播放信息。\n   参考实现作者 CrazyForCry（issue #133，https://github.com/yujian0815/fnmedia-ext/issues/133）。 */
(function () {
  "use strict";
  if (window.__fnmediaDanmaku) return;
  window.__fnmediaDanmaku = true;

  var DEBUG = /(?:^|[?&])dmdebug=1(?:&|$)/.test(location.search);
  var STORAGE_KEY = "fnmedia-danmaku-settings-v1";
  var DEFAULT_SETTINGS = {
    area: 0.5, density: 1, limit: 30, op: 0.9, fs: 22, speed: 1,
    scroll: true, top: true, bottom: true, color: true,
    subtitleAvoid: true, stroke: true, mergeDuplicates: false,
    maxLength: 0, keywords: [], regex: "", offset: 0
  };
  var FILTER_KEYS = ["scroll", "top", "bottom", "mergeDuplicates", "maxLength", "keywords", "density"];

  function clamp(value, min, max) { return Math.min(max, Math.max(min, value)); }
  function allowed(value, values) { return values.indexOf(value) !== -1; }

  function sanitizeSettings(input) {
    var s = Object.assign({}, DEFAULT_SETTINGS);
    if (!input || typeof input !== "object" || Array.isArray(input)) return s;
    var area = Number(input.area), density = Number(input.density), limit = Number(input.limit);
    var op = Number(input.op), fs = Number(input.fs), speed = Number(input.speed);
    var maxLength = Number(input.maxLength), offset = Number(input.offset);
    if (allowed(area, [0.333, 0.5, 0.75, 1])) s.area = area;
    if (allowed(density, [0.25, 0.5, 0.75, 1])) s.density = density;
    if (allowed(limit, [0, 10, 20, 30, 50])) s.limit = limit;
    if (Number.isFinite(op)) s.op = clamp(Math.round(op * 20) / 20, 0.2, 1);
    if (Number.isFinite(fs)) s.fs = clamp(Math.round(fs), 12, 36);
    if (Number.isFinite(speed)) s.speed = clamp(Math.round(speed * 10) / 10, 0.5, 2);
    if (allowed(maxLength, [0, 50, 100, 200])) s.maxLength = maxLength;
    if (Number.isFinite(offset)) s.offset = clamp(Math.round(offset * 2) / 2, -30, 30);
    ["scroll", "top", "bottom", "color", "subtitleAvoid", "stroke", "mergeDuplicates"].forEach(function (key) {
      if (typeof input[key] === "boolean") s[key] = input[key];
    });
    if (Array.isArray(input.keywords)) {
      s.keywords = input.keywords.filter(function (x) { return typeof x === "string" && x.trim(); })
        .map(function (x) { return x.trim().slice(0, 80); }).slice(0, 30);
    }
    if (typeof input.regex === "string") s.regex = input.regex.slice(0, 200);
    return s;
  }

  function loadSettings() {
    try { return sanitizeSettings(JSON.parse(localStorage.getItem(STORAGE_KEY) || "null")); }
    catch (e) { return Object.assign({}, DEFAULT_SETTINGS); }
  }

  var ST = {
    video: null, layer: null, control: null, settingsControl: null, panel: null,
    canvas: null, ctx: null, W: 0, H: 0, usableH: 0,
    rawComments: [], comments: [], idx: 0, active: [], lanes: [], topLanes: [], bottomLanes: [],
    lastT: -1, raf: 0, ready: false, fetching: false, on: true,
    guid: "", title: "", season: 1, episode: 1, mediaGuid: "", bound: false,
    settings: loadSettings(), validRegex: null, regexError: "", panelOpen: false,
    layoutKey: "", rebuildCount: 0, lastRebuildMs: 0,
    dpr: 1, fitKey: "", lastFitCheck: 0, fitRaf: 0, sprites: new Map(), hadDrawn: false
  };
  try { if (ST.settings.regex) ST.validRegex = new RegExp(ST.settings.regex, "i"); }
  catch (e) { ST.settings.regex = ""; }

  function saveSettings() {
    try { localStorage.setItem(STORAGE_KEY, JSON.stringify(ST.settings)); } catch (e) {}
  }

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
    if (r < 24 && g < 24 && b < 24) r = g = b = 51;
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
      out.push({
        t: Math.max(0, Number(c.time) || 0) * 1000,
        m: mode,
        c: Number.isFinite(Number(c.color)) ? Number(c.color) : 16777215,
        s: text, base: text, n: 1
      });
    }
    out.sort(function (a, b) { return a.t - b.t; });
    return out;
  }

  function stableHash01(text) {
    var h = 2166136261;
    for (var i = 0; i < text.length; i++) h = Math.imul(h ^ text.charCodeAt(i), 16777619);
    return (h >>> 0) / 4294967296;
  }

  function rebuildComments() {
    var started = performance.now();
    var s = ST.settings, out = [], keywords = s.keywords.map(function (x) { return x.toLowerCase(); });
    for (var i = 0; i < ST.rawComments.length; i++) {
      var c = ST.rawComments[i];
      if ((c.m === 1 && !s.scroll) || (c.m === 5 && !s.top) || (c.m === 4 && !s.bottom)) continue;
      if (s.maxLength && c.base.length >= s.maxLength) continue;
      var lower = c.base.toLowerCase(), blocked = false;
      for (var k = 0; k < keywords.length; k++) {
        if (keywords[k] && lower.indexOf(keywords[k]) !== -1) { blocked = true; break; }
      }
      if (blocked || (ST.validRegex && ST.validRegex.test(c.base))) continue;
      if (s.mergeDuplicates && out.length) {
        var prev = null;
        for (var j = out.length - 1; j >= 0; j--) {
          if (c.t - out[j].t > 5000) break;
          if (out[j].base === c.base && out[j].m === c.m && out[j].c === c.c) {
            prev = out[j];
            break;
          }
        }
        if (prev) {
          prev.n += 1;
          prev.s = prev.base + " ×" + prev.n;
          continue;
        }
      }
      out.push({ t: c.t, m: c.m, c: c.c, s: c.s, base: c.base, n: c.n || 1 });
    }
    if (s.density < 1) {
      out = out.filter(function (c) {
        return stableHash01(c.base + "|" + c.t + "|" + c.m + "|" + c.c) < s.density;
      });
    }
    out.sort(function (a, b) { return a.t - b.t; });
    ST.comments = out;
    ST.rebuildCount += 1;
    ST.lastRebuildMs = performance.now() - started;
    seekToCurrentTime();
  }

  function setSetting(key, value) {
    if (!(key in DEFAULT_SETTINGS)) return false;
    if (key === "regex") {
      var text = String(value == null ? "" : value).slice(0, 200), compiled = null;
      try { if (text) compiled = new RegExp(text, "i"); }
      catch (e) {
        ST.regexError = "正则表达式无效：" + e.message;
        syncPanel();
        return false;
      }
      ST.settings.regex = text;
      ST.validRegex = compiled;
      ST.regexError = "";
      saveSettings();
      rebuildComments();
      syncPanel();
      return true;
    }
    var candidate = Object.assign({}, ST.settings);
    candidate[key] = value;
    ST.settings = sanitizeSettings(candidate);
    saveSettings();
    if (FILTER_KEYS.indexOf(key) !== -1) rebuildComments();
    else {
      fit();
      if (key === "offset") seekToCurrentTime();
    }
    syncPanel();
    return true;
  }

  function resetSettings() {
    ST.settings = Object.assign({}, DEFAULT_SETTINGS);
    ST.validRegex = null;
    ST.regexError = "";
    saveSettings();
    rebuildComments();
    fit();
    syncPanel();
  }

  function controlStyle() {
    return "position:fixed;width:76px;height:32px;padding:0;border:0;border-radius:16px;" +
      "color:#fff;font:600 13px/32px -apple-system,'PingFang SC',sans-serif;text-align:center;" +
      "cursor:pointer;pointer-events:auto;z-index:2147483001;box-shadow:0 2px 10px rgba(0,0,0,.28);";
  }

  function ensureSettingsUI() {
    if (!ST.settingsControl) {
      var b = document.createElement("button");
      b.type = "button";
      b.textContent = "弹幕设置";
      b.title = "弹幕设置（S）";
      b.setAttribute("data-fnmedia-danmaku-settings", "1");
      b.setAttribute("aria-expanded", "false");
      b.style.cssText = controlStyle() + "width:88px;background:rgba(60,60,60,.82);";
      b.addEventListener("click", function (e) {
        e.preventDefault(); e.stopPropagation(); togglePanel();
      });
      ST.settingsControl = b;
    }
    if (ST.panel) return;
    var p = document.createElement("div");
    p.setAttribute("data-fnmedia-danmaku-panel", "1");
    p.setAttribute("role", "dialog");
    p.setAttribute("aria-label", "弹幕设置");
    p.style.cssText = "position:fixed;display:none;width:300px;max-height:560px;overflow:auto;" +
      "padding:14px;border:1px solid rgba(255,255,255,.14);border-radius:12px;" +
      "background:rgba(22,22,24,.96);color:#fff;z-index:2147483002;pointer-events:auto;" +
      "font:13px/1.5 -apple-system,'PingFang SC',sans-serif;box-shadow:0 8px 30px rgba(0,0,0,.42);";
    p.innerHTML = `
      <style>
        [data-fnmedia-danmaku-panel] .dmp-head{display:flex;align-items:center;justify-content:space-between;margin-bottom:10px}
        [data-fnmedia-danmaku-panel] .dmp-title{font-size:16px;font-weight:700}
        [data-fnmedia-danmaku-panel] .dmp-section{padding:10px 0;border-top:1px solid rgba(255,255,255,.1)}
        [data-fnmedia-danmaku-panel] .dmp-section-title{margin-bottom:8px;color:#9fd3ff;font-weight:700}
        [data-fnmedia-danmaku-panel] .dmp-row{display:flex;align-items:center;justify-content:space-between;gap:10px;margin:7px 0}
        [data-fnmedia-danmaku-panel] label{flex:1}
        [data-fnmedia-danmaku-panel] select,[data-fnmedia-danmaku-panel] input[type=text],[data-fnmedia-danmaku-panel] input[type=number]{width:126px;padding:4px 6px;border:1px solid #555;border-radius:5px;background:#29292d;color:#fff}
        [data-fnmedia-danmaku-panel] input[type=range]{width:126px}
        [data-fnmedia-danmaku-panel] button{padding:4px 9px;border:0;border-radius:5px;background:#3b82c4;color:#fff;cursor:pointer}
        [data-fnmedia-danmaku-panel] .dmp-secondary{background:#555}
        [data-fnmedia-danmaku-panel] .dmp-danger{background:#8b4850}
        [data-fnmedia-danmaku-panel] .dmp-checks{display:grid;grid-template-columns:1fr 1fr;gap:6px}
        [data-fnmedia-danmaku-panel] .dmp-chip{display:inline-flex;align-items:center;gap:4px;margin:3px;padding:3px 6px;border-radius:10px;background:#444}
        [data-fnmedia-danmaku-panel] .dmp-chip button{padding:0 4px;background:transparent}
        [data-fnmedia-danmaku-panel] .dmp-error{margin-top:6px;color:#ff9b9b;white-space:normal}
        [data-fnmedia-danmaku-panel] .dmp-value{display:inline-block;min-width:40px;text-align:right;color:#bbb}
      </style>
      <div class="dmp-head"><span class="dmp-title">弹幕设置</span><button data-action="close" class="dmp-secondary">关闭</button></div>
      <div class="dmp-row"><label>启用弹幕</label><input type="checkbox" data-action="toggle-danmaku"></div>
      <div class="dmp-section"><div class="dmp-section-title">基础显示</div>
        <div class="dmp-row"><label>显示区域</label><select data-setting="area"><option value="0.333">1/3 屏</option><option value="0.5">1/2 屏</option><option value="0.75">3/4 屏</option><option value="1">全屏</option></select></div>
        <div class="dmp-row"><label>弹幕密度</label><select data-setting="density"><option value="0.25">25%</option><option value="0.5">50%</option><option value="0.75">75%</option><option value="1">100%</option></select></div>
        <div class="dmp-row"><label>同屏上限</label><select data-setting="limit"><option value="10">10 条</option><option value="20">20 条</option><option value="30">30 条</option><option value="50">50 条</option><option value="0">不限制</option></select></div>
        <div class="dmp-row"><label>透明度</label><input type="range" data-setting="op" min="0.2" max="1" step="0.05"><span class="dmp-value" data-value-for="op"></span></div>
        <div class="dmp-row"><label>字号</label><input type="range" data-setting="fs" min="12" max="36" step="1"><span class="dmp-value" data-value-for="fs"></span></div>
        <div class="dmp-row"><label>滚动速度</label><input type="range" data-setting="speed" min="0.5" max="2" step="0.1"><span class="dmp-value" data-value-for="speed"></span></div>
      </div>
      <div class="dmp-section"><div class="dmp-section-title">类型与样式</div><div class="dmp-checks">
        <label><input type="checkbox" data-setting="scroll"> 滚动弹幕</label>
        <label><input type="checkbox" data-setting="top"> 顶部弹幕</label>
        <label><input type="checkbox" data-setting="bottom"> 底部弹幕</label>
        <label><input type="checkbox" data-setting="color"> 彩色弹幕</label>
        <label><input type="checkbox" data-setting="subtitleAvoid"> 字幕避让</label>
        <label><input type="checkbox" data-setting="stroke"> 文字描边</label>
      </div></div>
      <div class="dmp-section"><div class="dmp-section-title">内容与过滤</div>
        <div class="dmp-row"><label>合并重复弹幕</label><input type="checkbox" data-setting="mergeDuplicates"></div>
        <div class="dmp-row"><label>超长过滤</label><select data-setting="maxLength"><option value="0">关闭</option><option value="50">50 字符</option><option value="100">100 字符</option><option value="200">200 字符</option></select></div>
        <div class="dmp-row"><label>关键词</label><input type="text" data-keyword-input placeholder="输入后添加"><button data-action="add-keyword">添加</button></div>
        <div data-keyword-list></div>
        <div class="dmp-row"><label>正则屏蔽</label><input type="text" data-regex-input placeholder="例如：广告|推广"></div>
        <div class="dmp-error" data-regex-error></div>
      </div>
      <div class="dmp-section"><div class="dmp-section-title">时间校准</div>
        <div class="dmp-row"><label>偏移（秒）</label><input type="range" data-setting="offset" min="-30" max="30" step="0.5"><span class="dmp-value" data-value-for="offset"></span></div>
        <div class="dmp-row"><button data-action="offset-minus" class="dmp-secondary">-0.5</button><button data-action="offset-reset" class="dmp-secondary">归零</button><button data-action="offset-plus" class="dmp-secondary">+0.5</button></div>
      </div>
      <div class="dmp-section"><button data-action="reset" class="dmp-danger">恢复默认设置</button></div>`;
    ST.panel = p;
    bindPanelEvents();
  }

  function formatSettingValue(key) {
    var value = ST.settings[key];
    if (key === "op") return Math.round(value * 100) + "%";
    if (key === "fs") return value + "px";
    if (key === "speed") return value.toFixed(1) + "×";
    if (key === "offset") return (value > 0 ? "+" : "") + value.toFixed(1) + "s";
    return String(value);
  }

  function syncPanel() {
    if (!ST.panel) return;
    Array.from(ST.panel.querySelectorAll("[data-setting]")).forEach(function (el) {
      var key = el.getAttribute("data-setting");
      if (el.type === "checkbox") el.checked = !!ST.settings[key];
      else if (document.activeElement !== el) el.value = ST.settings[key];
    });
    Array.from(ST.panel.querySelectorAll("[data-value-for]")).forEach(function (el) {
      el.textContent = formatSettingValue(el.getAttribute("data-value-for"));
    });
    var toggle = ST.panel.querySelector('[data-action="toggle-danmaku"]');
    if (toggle) toggle.checked = ST.on;
    var regexInput = ST.panel.querySelector("[data-regex-input]");
    if (regexInput && document.activeElement !== regexInput) regexInput.value = ST.settings.regex;
    var error = ST.panel.querySelector("[data-regex-error]");
    if (error) error.textContent = ST.regexError || "";
    var list = ST.panel.querySelector("[data-keyword-list]");
    if (list) {
      list.textContent = "";
      ST.settings.keywords.forEach(function (keyword, index) {
        var chip = document.createElement("span");
        chip.className = "dmp-chip";
        var text = document.createElement("span");
        text.textContent = keyword;
        var remove = document.createElement("button");
        remove.type = "button";
        remove.textContent = "×";
        remove.setAttribute("data-remove-keyword", index);
        chip.appendChild(text); chip.appendChild(remove); list.appendChild(chip);
      });
    }
  }

  function togglePanel(force) {
    if (!ST.panel) return;
    ST.panelOpen = typeof force === "boolean" ? force : !ST.panelOpen;
    ST.panel.style.display = ST.panelOpen ? "block" : "none";
    if (ST.settingsControl) ST.settingsControl.setAttribute("aria-expanded", ST.panelOpen ? "true" : "false");
    if (ST.panelOpen) syncPanel();
  }

  function addKeyword() {
    var input = ST.panel.querySelector("[data-keyword-input]");
    var keyword = input.value.trim();
    if (!keyword) return;
    if (ST.settings.keywords.indexOf(keyword) === -1) setSetting("keywords", ST.settings.keywords.concat(keyword));
    input.value = "";
  }

  function bindPanelEvents() {
    ST.panel.addEventListener("mousedown", function (e) { e.stopPropagation(); });
    ST.panel.addEventListener("click", function (e) { e.stopPropagation(); });
    ST.panel.addEventListener("input", function (e) {
      var el = e.target, key = el.getAttribute && el.getAttribute("data-setting");
      if (key && el.type === "range") setSetting(key, Number(el.value));
    });
    ST.panel.addEventListener("change", function (e) {
      var el = e.target, key = el.getAttribute && el.getAttribute("data-setting");
      if (key && el.type !== "range") setSetting(key, el.type === "checkbox" ? el.checked : Number(el.value));
      if (el.hasAttribute && el.hasAttribute("data-regex-input")) setSetting("regex", el.value);
    });
    ST.panel.addEventListener("click", function (e) {
      var el = e.target.closest("button");
      if (!el) return;
      var action = el.getAttribute("data-action");
      if (action === "close") togglePanel(false);
      else if (action === "add-keyword") addKeyword();
      else if (action === "reset") resetSettings();
      else if (action === "offset-minus") setSetting("offset", ST.settings.offset - 0.5);
      else if (action === "offset-plus") setSetting("offset", ST.settings.offset + 0.5);
      else if (action === "offset-reset") setSetting("offset", 0);
      else if (el.hasAttribute("data-remove-keyword")) {
        var keywords = ST.settings.keywords.slice();
        keywords.splice(Number(el.getAttribute("data-remove-keyword")), 1);
        setSetting("keywords", keywords);
      }
    });
    ST.panel.addEventListener("change", function (e) {
      if (e.target.getAttribute("data-action") === "toggle-danmaku") setDanmakuEnabled(e.target.checked);
    });
    ST.panel.addEventListener("keydown", function (e) {
      if (e.key === "Enter" && e.target.hasAttribute("data-keyword-input")) {
        e.preventDefault(); addKeyword();
      }
    });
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
    ensureSettingsUI();
    if (ST.layer.parentNode !== host) host.appendChild(ST.layer);
    if (ST.settingsControl.parentNode !== host) host.appendChild(ST.settingsControl);
    if (ST.panel.parentNode !== host) host.appendChild(ST.panel);
    setDanmakuEnabled(ST.on);
    syncPanel();
    scheduleFit();
  }

  function scheduleFit() {
    if (ST.fitRaf) return;
    ST.fitRaf = requestAnimationFrame(function () {
      ST.fitRaf = 0;
      fit();
    });
  }

  function fit() {
    if (!ST.video || !ST.layer || !ST.ctx) return;
    var r = ST.video.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) {
      ST.usableH = 0;
      if (ST.fitKey !== "hidden") {
        ST.fitKey = "hidden";
        ST.layer.style.display = "none";
        if (ST.settingsControl) ST.settingsControl.style.display = "none";
        if (ST.panel) ST.panel.style.display = "none";
      }
      return;
    }
    var pad = ST.settings.subtitleAvoid ? Math.max(r.height * 0.08, 32) : 0;
    var usableH = Math.max(0, r.height * ST.settings.area - pad);
    var dpr = Math.min(window.devicePixelRatio || 1, 1.5);
    var panelWidth = Math.min(300, r.width - 24);
    var key = [r.left, r.top, r.width, r.height, usableH, dpr,
               ST.settings.fs, ST.settings.area, ST.settings.subtitleAvoid ? 1 : 0,
               ST.settingsControl ? 1 : 0, ST.panel ? 1 : 0,
               window.innerHeight, ST.panelOpen ? 1 : 0].join("|");
    if (key === ST.fitKey) return;
    ST.fitKey = key;
    ST.usableH = usableH;
    ST.dpr = dpr;
    ST.layer.style.display = usableH < 48 ? "none" : "block";
    ST.layer.style.left = r.left + "px";
    ST.layer.style.top = r.top + "px";
    ST.layer.style.width = r.width + "px";
    ST.layer.style.height = r.height + "px";
    if (ST.settingsControl) {
      ST.settingsControl.style.display = "block";
      ST.settingsControl.style.left = Math.max(r.left + 12, r.right - 100) + "px";
      ST.settingsControl.style.top = Math.max(r.top + 12, r.bottom - 116) + "px";
    }
    if (ST.panel) {
      ST.panel.style.width = Math.max(100, panelWidth) + "px";
      ST.panel.style.left = Math.max(r.left + 12, r.right - panelWidth - 12) + "px";
      ST.panel.style.top = "auto";
      ST.panel.style.bottom = Math.max(12, window.innerHeight - r.bottom + 128) + "px";
      ST.panel.style.maxHeight = Math.max(120, r.height - 152) + "px";
      ST.panel.style.display = ST.panelOpen ? "block" : "none";
    }
    var w = Math.max(1, Math.round(r.width * dpr)), h = Math.max(1, Math.round(r.height * dpr));
    if (ST.canvas.width !== w || ST.canvas.height !== h) {
      ST.canvas.width = w; ST.canvas.height = h;
    }
    ST.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ST.W = r.width; ST.H = r.height;
    var layoutKey = [r.width, r.height, ST.settings.fs, ST.settings.area, ST.settings.subtitleAvoid].join("|");
    if (layoutKey !== ST.layoutKey) {
      ST.layoutKey = layoutKey;
      var count = Math.max(0, Math.floor(usableH / (ST.settings.fs + 12)));
      ST.lanes = []; ST.topLanes = []; ST.bottomLanes = [];
      for (var i = 0; i < count; i++) {
        ST.lanes.push({ freeAt: 0 });
        if (i < 3) { ST.topLanes.push({ freeAt: 0 }); ST.bottomLanes.push({ freeAt: 0 }); }
      }
      ST.active = [];
      ST.hadDrawn = false;
    }
  }

  function reset() {
    ST.idx = 0; ST.lastT = -1; ST.active = [];
    ST.lanes.forEach(function (l) { l.freeAt = 0; });
    ST.topLanes.forEach(function (l) { l.freeAt = 0; });
    ST.bottomLanes.forEach(function (l) { l.freeAt = 0; });
    ST.hadDrawn = false;
    if (ST.ctx) ST.ctx.clearRect(0, 0, ST.W, ST.H);
  }

  function videoTime() {
    return ST.video ? (ST.video.currentTime || 0) * 1000 - ST.settings.offset * 1000 : 0;
  }

  function seekToCurrentTime() {
    var t = videoTime(), low = 0, high = ST.comments.length;
    while (low < high) {
      var mid = (low + high) >> 1;
      if (ST.comments[mid].t < t) low = mid + 1;
      else high = mid;
    }
    ST.idx = low;
    ST.lastT = t;
    ST.active = [];
    ST.lanes.forEach(function (l) { l.freeAt = 0; });
    ST.topLanes.forEach(function (l) { l.freeAt = 0; });
    ST.bottomLanes.forEach(function (l) { l.freeAt = 0; });
    ST.hadDrawn = false;
    if (ST.ctx) ST.ctx.clearRect(0, 0, ST.W, ST.H);
  }

  function setDanmakuEnabled(on) {
    ST.on = !!on;
    if (!ST.on && ST.ctx) { ST.ctx.clearRect(0, 0, ST.W, ST.H); ST.hadDrawn = false; }
    if (ST.on && ST.ready) seekToCurrentTime();
    syncPanel();
  }

  function fontSpec() {
    return "600 " + ST.settings.fs + "px -apple-system,'PingFang SC','Microsoft YaHei',sans-serif";
  }

  function measure(text) {
    if (!ST.ctx) return 0;
    ST.ctx.font = fontSpec();
    return ST.ctx.measureText(text).width;
  }

  function spriteFor(text, color) {
    var fs = ST.settings.fs, dpr = ST.dpr || 1, stroke = !!ST.settings.stroke;
    var key = fs + "|" + dpr + "|" + (stroke ? 1 : 0) + "|" + color + "|" + text;
    var hit = ST.sprites.get(key);
    if (hit) {
      ST.sprites.delete(key); ST.sprites.set(key, hit);
      return hit;
    }
    ST.ctx.font = fontSpec();
    var tw = Math.ceil(ST.ctx.measureText(text).width);
    var pad = Math.ceil(fs * 0.3) + 2;
    var baseline = Math.ceil(fs * 1.15) + pad;
    var w = tw + pad * 2, h = Math.ceil(fs * 1.35) + pad * 2;
    var c = document.createElement("canvas");
    c.width = Math.max(1, Math.ceil(w * dpr));
    c.height = Math.max(1, Math.ceil(h * dpr));
    var x = c.getContext("2d");
    x.scale(dpr, dpr);
    x.font = fontSpec();
    x.textBaseline = "alphabetic";
    x.lineJoin = "round";
    x.lineWidth = Math.max(2, fs / 9);
    if (stroke) {
      x.strokeStyle = "rgba(0,0,0,0.58)";
      x.strokeText(text, pad, baseline);
    }
    x.fillStyle = color;
    x.fillText(text, pad, baseline);
    var sp = { canvas: c, w: w, h: h, tw: tw, pad: pad, baseline: baseline };
    ST.sprites.set(key, sp);
    while (ST.sprites.size > 800) {
      var first = ST.sprites.keys().next().value;
      ST.sprites.delete(first);
    }
    return sp;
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

  function pickFixedLane(lanes, now) {
    var best = 0;
    for (var i = 1; i < lanes.length; i++) if (lanes[i].freeAt < lanes[best].freeAt) best = i;
    return now >= lanes[best].freeAt ? best : -1;
  }

  function push(c, now) {
    if (ST.settings.limit && ST.active.length >= ST.settings.limit) return;
    var color = cssColor(ST.settings.color ? c.c : 16777215);
    var sp = spriteFor(c.s, color), w = sp.tw;
    if (c.m === 1) {
      if (!ST.lanes.length) return;
      var lane = pickLane(now), l = ST.lanes[lane];
      var t0 = Math.max(now, l.freeAt), dur = 7000 / ST.settings.speed;
      var vx = (ST.W + w) / dur;
      l.freeAt = t0 + (w / vx) + 160;
      ST.active.push({ k: 1, sp: sp, col: color, w: w, lane: lane, t0: t0, dur: dur });
    } else {
      var lanes = c.m === 5 ? ST.topLanes : ST.bottomLanes;
      if (!lanes.length) return;
      var fixedLane = pickFixedLane(lanes, now);
      if (fixedLane < 0) return;
      var fixedDuration = 4200 / ST.settings.speed;
      lanes[fixedLane].freeAt = now + fixedDuration;
      ST.active.push({ k: c.m, sp: sp, col: color, w: w, lane: fixedLane,
                       t0: now, dur: fixedDuration });
    }
  }

  function draw(now) {
    if (!ST.ctx || ST.usableH < 48) return;
    var t = videoTime();
    if (Math.abs(t - ST.lastT) > 1500) seekToCurrentTime();
    // 同一帧到期的弹幕分批入队：避免集中创建大量文本精灵造成一次性长卡顿
    var pushed = 0;
    while (ST.idx < ST.comments.length && ST.comments[ST.idx].t <= t && pushed < 8) {
      push(ST.comments[ST.idx++], now);
      pushed++;
    }
    // 原地压缩，避免每帧 filter 分配新数组
    var keep = 0;
    for (var i = 0; i < ST.active.length; i++) {
      var a0 = ST.active[i];
      if (now - a0.t0 <= a0.dur) ST.active[keep++] = a0;
    }
    ST.active.length = keep;
    if (!ST.active.length) {
      if (ST.hadDrawn) {
        ST.ctx.clearRect(0, 0, ST.W, ST.H);
        ST.hadDrawn = false;
      }
      ST.lastT = t;
      return;
    }
    ST.ctx.clearRect(0, 0, ST.W, ST.H);
    ST.hadDrawn = true;
    ST.ctx.globalAlpha = ST.settings.op;
    var lineH = ST.settings.fs + 12;
    for (var j = 0; j < ST.active.length; j++) {
      var a = ST.active[j], age = now - a.t0;
      if (age < 0) continue;
      var x, y;
      if (a.k === 1) {
        x = ST.W - (age / a.dur) * (ST.W + a.w);
        y = lineH * (a.lane + 1) - 4;
      } else {
        x = (ST.W - a.w) / 2;
        y = a.k === 5 ? lineH * (a.lane + 1) - 4 : ST.usableH - lineH * (a.lane + 1);
      }
      ST.ctx.drawImage(a.sp.canvas, x - a.sp.pad, y - a.sp.baseline, a.sp.w, a.sp.h);
    }
    ST.ctx.globalAlpha = 1;
    ST.lastT = t;
  }

  function tick(now) {
    ST.raf = requestAnimationFrame(tick);
    // 布局只在 resize/全屏/滚动事件及低频兜底时检查；绝不再每帧 getBoundingClientRect
    if (now - ST.lastFitCheck > 500) {
      ST.lastFitCheck = now;
      fit();
    }
    if (!ST.ready || !ST.video || ST.video.paused || !ST.on) return;
    draw(now);
  }

  function loadDanmaku() {
    if (!ST.title) return;
    ST.fetching = true;
    api("/v/api/ext/danmaku/comments", { title: ST.title, season: ST.season, episode: ST.episode })
      .then(function (r) {
        var d = (r && r.data) || {};
        ST.rawComments = normalize(d.items || d.comments || []);
        rebuildComments();
        ST.ready = true;
        if (DEBUG) console.log("[dm] loaded", ST.comments.length, "comments for", ST.title,
          "in", ST.lastRebuildMs.toFixed(1), "ms");
      })
      .catch(function (e) { if (DEBUG) console.warn("[dm] comments failed", e); })
      .then(function () { ST.fetching = false; });
  }

  function bindVideo(v) {
    if (ST.video === v) return;
    ST.video = v;
    ST.bound = true;
    ST.ready = false;
    ST.rawComments = [];
    ST.comments = [];
    ST.title = "";
    ST.hadDrawn = false;
    if (ST.ro) { try { ST.ro.disconnect(); } catch (e) {} ST.ro = null; }
    if (window.ResizeObserver) {
      ST.ro = new ResizeObserver(function () { scheduleFit(); });
      try { ST.ro.observe(v); } catch (e) {}
    }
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
    else if (ST.video && !document.contains(ST.video)) {
      ST.video = null;
      reset();
      if (ST.settingsControl) ST.settingsControl.style.display = "none";
      if (ST.panel) ST.panel.style.display = "none";
    }
  }

  function isTypingTarget(el) {
    return !!(el && (/INPUT|TEXTAREA|SELECT/.test(el.tagName) || el.isContentEditable));
  }

  function boot() {
    api("/v/api/ext/danmaku/status").then(function (r) {
      var d = (r && r.data) || {};
      var on = !!(d.running || d.external);
      if (!on) { if (DEBUG) console.log("[dm] component off"); return; }
      ST.enabled = true;
      scan();
      setInterval(scan, 1200);
      document.addEventListener("fullscreenchange", function () { setTimeout(ensureLayer, 60); });
      document.addEventListener("webkitfullscreenchange", function () { setTimeout(ensureLayer, 60); });
      window.addEventListener("resize", scheduleFit, { passive: true });
      window.addEventListener("scroll", scheduleFit, { passive: true, capture: true });
      document.addEventListener("mousedown", function (e) {
        if (!ST.panelOpen || !ST.panel) return;
        if (!ST.panel.contains(e.target) && !(ST.settingsControl && ST.settingsControl.contains(e.target))) togglePanel(false);
      });
      document.addEventListener("keydown", function (e) {
        if (e.key === "Escape" && ST.panelOpen) { togglePanel(false); return; }
        if (isTypingTarget(e.target)) return;
        if (e.key === "d" || e.key === "D") setDanmakuEnabled(!ST.on);
        else if (e.key === "s" || e.key === "S") {
          if (!ST.settingsControl) return;
          e.preventDefault();
          togglePanel();
        }
      });
      tick(performance.now());
      if (DEBUG) {
        window.__fnmediaDanmakuState = ST;
        window.__fnmediaDanmakuTest = {
          fit: fit,
          reset: reset,
          rebuild: rebuildComments,
          setSetting: setSetting,
          setComments: function (list) {
            ST.rawComments = normalize(list);
            ST.ready = true;
            rebuildComments();
          },
          push: function (c) { push(c, performance.now()); },
          draw: function () { draw(performance.now()); },
          metrics: function () {
            return {
              usableHeight: ST.usableH,
              rawCount: ST.rawComments.length,
              filteredCount: ST.comments.length,
              laneCount: ST.lanes.length,
              rebuildCount: ST.rebuildCount,
              lastRebuildMs: ST.lastRebuildMs,
              spriteCache: ST.sprites ? ST.sprites.size : 0
            };
          },
          canvasPixels: function () {
            if (!ST.canvas) return 0;
            var data = ST.ctx.getImageData(0, 0, ST.canvas.width, ST.canvas.height).data;
            var n = 0;
            for (var i = 3; i < data.length; i += 4) if (data[i] > 0) n++;
            return n;
          }
        };
      }
    }).catch(function () {});
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot);
  else boot();
})();

