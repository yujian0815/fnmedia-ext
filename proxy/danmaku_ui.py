"""弹幕播放页：内嵌 hls.js + 自研 canvas 弹幕引擎。

存在的理由：fnOS 自带播放器不注入弹幕，TV/手机端（FongMi 类）只能吃 danmu_api 协议。
所以这里给 Web 端一个自带弹幕的播放页，同时 app.py 另开 /v/danmaku/api/v2/* 反代，
让 TV/手机把「弹幕接口」直接指向本服务即可，不依赖局域网里能不能摸到 19321 端口。

页面只读参数：
  guid   必填，影片/集/线路卡 guid（play/info 的 item_guid）
  index  可选，集序号（缺省取 item.episode_number-1）
  line   可选，指定线路（手切后回填用）
"""

PLAYER_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>弹幕播放 · fnmedia</title>
<style>
:root{
  --bg:#0d0f0e; --panel:rgba(20,23,21,.86); --line:rgba(255,255,255,.10);
  --ink:#f2efe9; --dim:rgba(242,239,233,.62); --accent:#9dbb9f; --rose:#d79aa4;
  --ease:cubic-bezier(.22,1,.36,1);
}
*{box-sizing:border-box}
html,body{height:100%;margin:0;background:var(--bg);color:var(--ink);
  font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif}
#stage{position:fixed;inset:0;display:flex;align-items:center;justify-content:center;background:#000}
video{width:100%;height:100%;object-fit:contain;background:#000}
#dm{position:absolute;inset:0;pointer-events:none;width:100%;height:100%}
/* 顶栏 */
#top{position:fixed;left:0;right:0;top:0;display:flex;gap:14px;align-items:center;
  padding:14px clamp(14px,3vw,34px);z-index:20;pointer-events:none;
  background:linear-gradient(180deg,rgba(0,0,0,.62),rgba(0,0,0,0));transition:opacity .3s var(--ease)}
#top.hide{opacity:0}
#top .back{pointer-events:auto;display:inline-flex;align-items:center;gap:7px;height:34px;padding:0 12px;
  border-radius:999px;border:1px solid var(--line);background:rgba(0,0,0,.32);color:var(--ink);
  font-size:13px;text-decoration:none;backdrop-filter:blur(8px)}
#top .back:hover{background:rgba(255,255,255,.10)}
#title{font-family:"Cormorant Garamond",Georgia,serif;font-size:clamp(17px,2.2vw,24px);letter-spacing:.01em;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis;text-shadow:0 1px 12px rgba(0,0,0,.6)}
#meta{font-size:12px;color:var(--dim);white-space:nowrap}
#dmState{pointer-events:auto;margin-left:auto;font-size:12px;color:var(--dim);
  border:1px solid var(--line);border-radius:999px;padding:5px 11px;background:rgba(0,0,0,.3);backdrop-filter:blur(8px)}
/* 设置面板 */
#gear{position:fixed;right:clamp(12px,2vw,24px);bottom:clamp(64px,9vh,96px);z-index:22;
  width:42px;height:42px;border-radius:50%;border:1px solid var(--line);background:rgba(0,0,0,.42);
  color:var(--ink);font-size:17px;cursor:pointer;backdrop-filter:blur(10px);transition:transform .25s var(--ease)}
#gear:hover{transform:rotate(25deg)}
#panel{position:fixed;right:clamp(12px,2vw,24px);bottom:calc(clamp(64px,9vh,96px) + 52px);z-index:23;
  width:min(288px,86vw);padding:16px 16px 12px;border-radius:18px;border:1px solid var(--line);
  background:var(--panel);backdrop-filter:blur(16px) saturate(120%);box-shadow:0 18px 50px rgba(0,0,0,.45);
  opacity:0;transform:translateY(8px) scale(.985);pointer-events:none;transition:.28s var(--ease)}
#panel.on{opacity:1;transform:none;pointer-events:auto}
#srcBtn{pointer-events:auto;display:none;align-items:center;height:30px;padding:0 11px;border-radius:999px;
  border:1px solid var(--line);background:rgba(0,0,0,.3);color:var(--dim);font-size:12px;cursor:pointer;
  backdrop-filter:blur(8px)}
#srcBtn.on{display:inline-flex}
#srcPanel{position:fixed;right:clamp(12px,2vw,24px);top:64px;z-index:24;width:min(300px,86vw);
  max-height:min(70vh,560px);overflow:auto;padding:14px 12px 10px;border-radius:16px;border:1px solid var(--line);
  background:var(--panel);backdrop-filter:blur(16px) saturate(120%);box-shadow:0 18px 50px rgba(0,0,0,.45);
  opacity:0;transform:translateY(-6px) scale(.985);pointer-events:none;transition:.24s var(--ease)}
#srcPanel.on{opacity:1;transform:none;pointer-events:auto}
#srcPanel h4{margin:0 6px 8px;font-size:11px;letter-spacing:.12em;color:var(--dim);font-weight:600}
.src-group{margin:8px 6px 5px;font-size:11px;color:var(--dim);letter-spacing:.06em}
.src-item{display:block;width:100%;text-align:left;padding:8px 10px;margin:3px 0;border-radius:9px;
  border:1px solid transparent;background:transparent;color:var(--ink);font-size:12.5px;cursor:pointer}
.src-item:hover{background:rgba(255,255,255,.08)}
.src-item.active{border-color:rgba(157,187,159,.5);background:rgba(157,187,159,.15);color:#dff0e0}
#panel h4{margin:0 0 12px;font-size:12px;letter-spacing:.14em;text-transform:uppercase;color:var(--dim);font-weight:600}
.row{display:flex;align-items:center;gap:10px;margin:10px 0;font-size:13px}
.row label{flex:0 0 56px;color:var(--dim)}
.row input[type=range]{flex:1;accent-color:var(--accent)}
.row input[type=number]{width:64px;background:rgba(255,255,255,.06);border:1px solid var(--line);
  border-radius:8px;color:var(--ink);padding:4px 6px;font-size:12px}
.row .val{width:44px;text-align:right;color:var(--dim);font-variant-numeric:tabular-nums}
.switch{position:relative;width:42px;height:23px;border-radius:999px;background:rgba(255,255,255,.16);cursor:pointer;transition:.25s var(--ease)}
.switch::after{content:"";position:absolute;top:2px;left:2px;width:19px;height:19px;border-radius:50%;background:#fff;transition:.25s var(--ease)}
.switch.on{background:var(--accent)}
.switch.on::after{transform:translateX(19px)}
.panel-foot{margin-top:12px;padding-top:10px;border-top:1px solid var(--line);font-size:11px;color:var(--dim);line-height:1.6}
/* 无 guid / 出错时的卡片 */
#guide{position:fixed;inset:0;display:none;place-items:center;padding:24px;z-index:30;background:radial-gradient(60% 60% at 50% 40%,#1a201c,#0b0d0c)}
#guide.on{display:grid}
#guide .box{width:min(520px,92vw);padding:26px 26px 22px;border-radius:20px;border:1px solid var(--line);background:var(--panel);backdrop-filter:blur(14px)}
#guide h1{margin:0 0 8px;font-family:"Cormorant Garamond",Georgia,serif;font-weight:600;font-size:26px}
#guide p{margin:0 0 16px;color:var(--dim);font-size:13px;line-height:1.7}
#guide input{width:100%;padding:11px 12px;border-radius:10px;border:1px solid var(--line);background:rgba(255,255,255,.05);color:var(--ink);font-size:13px}
#guide .tip{margin-top:10px;font-size:12px;color:var(--dim)}
#guide .go{margin-top:14px;width:100%;height:42px;border-radius:11px;border:0;background:var(--accent);color:#10130f;font-size:14px;font-weight:600;cursor:pointer}
#err{position:fixed;left:50%;top:50%;transform:translate(-50%,-50%);z-index:25;display:none;
  padding:18px 20px;border-radius:14px;border:1px solid rgba(215,154,164,.35);background:rgba(40,20,24,.86);
  color:#f6e7e9;font-size:13px;line-height:1.7;max-width:min(520px,90vw);backdrop-filter:blur(10px)}
#err.on{display:block}
#err b{display:block;margin-bottom:6px;color:var(--rose)}
#toast{position:fixed;left:50%;bottom:76px;transform:translate(-50%,14px);z-index:26;padding:8px 14px;border-radius:999px;
  background:rgba(0,0,0,.66);border:1px solid var(--line);font-size:12.5px;opacity:0;transition:.3s var(--ease)}
#toast.on{opacity:1;transform:translate(-50%,0)}
@media (prefers-reduced-motion:reduce){*{transition:none!important;animation:none!important}}
@media (max-width:520px){
  #meta{display:none}
  #gear{bottom:52px}
  #panel{bottom:calc(52px + 48px)}
}
</style>
</head>
<body>
<div id="stage">
  <video id="v" playsinline crossorigin="anonymous" controls preload="metadata"></video>
  <canvas id="dm"></canvas>
</div>

<div id="top">
  <a class="back" href="javascript:history.length>1?history.back():void 0">← 返回</a>
  <div id="title">弹幕播放</div>
  <div id="meta"></div>
  <div id="dmState">弹幕 · 待加载</div>
  <button id="srcBtn" title="懂片帝内部换源">换源</button>
</div>

<button id="gear" title="弹幕设置">⚙</button>
<div id="panel">
  <h4>弹幕设置</h4>
  <div class="row"><label>显示</label><div id="swOn" class="switch on"></div><span style="color:var(--dim);font-size:12px">开关（D）</span></div>
  <div class="row"><label>透明度</label><input id="op" type="range" min="20" max="100" value="88"><span class="val" id="opv">88%</span></div>
  <div class="row"><label>字号</label><input id="fs" type="range" min="16" max="32" value="22"><span class="val" id="fsv">22</span></div>
  <div class="row"><label>速度</label><input id="sp" type="range" min="6" max="16" value="10"><span class="val" id="spv">1.0×</span></div>
  <div class="row"><label>偏移</label><input id="of" type="range" min="-50" max="50" value="0"><span class="val" id="ofv">0.0s</span></div>
  <div class="panel-foot">弹幕来自弹弹play 数据（经本机 danmu_api 组件）。设置只存本浏览器。</div>
</div>
<div id="srcPanel">
  <h4>懂片帝 · 换源</h4>
  <div id="srcList"></div>
  <div class="panel-foot">线路由懂片帝官方返回；切换会重载当前集，可能重新缓冲。</div>
</div>

<div id="guide"><div class="box">
  <h1>给这个页面一个 video guid</h1>
  <p>在管理台「播放设置 → 弹幕」里点「打开弹幕播放页」会自动带上 guid；
     也可以从影片/线路卡链接里复制 guid 粘进来。</p>
  <input id="gin" placeholder="例如 4fb7c264a505c351ccbcad76260f1c36 或 fnmedia-line-item:…">
  <button class="go" id="gobtn">开始播放</button>
  <div class="tip">TV / 手机端请看管理台同一张卡片里的「客户端弹幕地址」，填到客户端弹幕接口即可。</div>
</div></div>

<div id="err"><b>播放失败</b><span id="errText"></span></div>
<div id="toast"></div>

<script src="/v/danmaku/static/hls.min.js"></script>
<script>
(function(){
  "use strict";
  var $ = function(s){ return document.querySelector(s); };
  var qs = new URLSearchParams(location.search);
  var v = $("#v"), cv = $("#dm"), ctx = cv.getContext("2d");
  var stage = $("#stage");

  var S = {                                   // 弹幕渲染状态
    comments: [], idx: 0, dur: [4000, 8000, 4000],   // top/scroll/bottom 毫秒
    lanes: [], scrollLaneCount: 0, lastT: 0, raf: 0,
    on: true, op: 0.88, fs: 22, speed: 1, offset: 0, ready: false,
    active: [], topLane: 0, W: 0, H: 0,
    dpr: 1, sprites: new Map(), hadDrawn: false
  };
  var info = null, mediaGuid = "", epIndex = 0, dmTotal = 0;
  var dpLines = [], dpLine = (qs.get("dp_line") || ""), hlsInst = null;

  function toast(msg){
    var t = $("#toast"); t.textContent = msg; t.classList.add("on");
    clearTimeout(t._t); t._t = setTimeout(function(){ t.classList.remove("on"); }, 2200);
  }
  function showErr(msg){ $("#errText").textContent = msg; $("#err").classList.add("on"); }
  function hideErr(){ $("#err").classList.remove("on"); }

  function postJSON(url, body){
    return fetch(url, {method:"POST", headers:{"Content-Type":"application/json"},
      body:JSON.stringify(body||{})}).then(function(r){
      return r.text().then(function(t){
        var j = null; try{ j = JSON.parse(t); }catch(e){}
        if(!r.ok) throw new Error((j && (j.msg||j.message)) || ("HTTP "+r.status));
        return j || {};
      });
    });
  }

  /* ---------- 设置持久化 ---------- */
  try{
    var saved = JSON.parse(localStorage.getItem("dm.prefs")||"{}");
    if(saved && typeof saved === "object"){
      if(typeof saved.on === "boolean") S.on = saved.on;
      if(saved.op > 0) S.op = saved.op;
      if(saved.fs > 0) S.fs = saved.fs;
      if(saved.speed > 0) S.speed = saved.speed;
      if(typeof saved.offset === "number") S.offset = saved.offset;
    }
  }catch(e){}
  function savePrefs(){
    try{ localStorage.setItem("dm.prefs", JSON.stringify(
      {on:S.on, op:S.op, fs:S.fs, speed:S.speed, offset:S.offset})); }catch(e){}
  }

  /* ---------- 画布尺寸 ---------- */
  function fitCanvas(){
    var dpr = Math.min(window.devicePixelRatio || 1, 1.5);
    var r = stage.getBoundingClientRect();
    cv.width = Math.max(1, Math.round(r.width * dpr));
    cv.height = Math.max(1, Math.round(r.height * dpr));
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    S.dpr = dpr;
    S.W = r.width; S.H = r.height;
    S.scrollLaneCount = Math.max(1, Math.floor((r.height * 0.72) / (S.fs + 12)));
    S.lanes = [];
    for(var i=0;i<S.scrollLaneCount;i++) S.lanes.push({freeAt:0, lastRight:0});
  }

  /* ---------- 弹幕数据 ---------- */
  function normalize(list){
    var out = [];
    for(var i=0;i<list.length;i++){
      var c = list[i] || {};
      var text = String(c.text == null ? "" : c.text).replace(/\s+/g, " ").trim();
      if(!text) continue;
      var mode = Number(c.mode) || 1;
      if(mode === 6) mode = 1;                  // 逆向弹幕按普通滚动处理
      if(mode !== 1 && mode !== 4 && mode !== 5) mode = 1;
      out.push({t: Math.max(0, Number(c.time) || 0), m: mode,
                c: Number.isFinite(Number(c.color)) ? Number(c.color) : 16777215,
                s: text});
    }
    out.sort(function(a,b){ return a.t - b.t; });
    return out;
  }

  function cssColor(n){
    n = (n >>> 0) & 0xFFFFFF;
    var r = (n >> 16) & 255, g = (n >> 8) & 255, b = n & 255;
    // 纯黑加描边也看不清，抬到 #333
    if(r < 24 && g < 24 && b < 24){ r = g = b = 51; }
    return "rgb(" + r + "," + g + "," + b + ")";
  }

  function fontSpec(){
    return "600 " + S.fs + "px -apple-system,'PingFang SC','Microsoft YaHei',sans-serif";
  }

  function measure(text){
    ctx.font = fontSpec();
    return ctx.measureText(text).width;
  }

  function spriteFor(text, color){
    var dpr = S.dpr || 1;
    var key = S.fs + "|" + dpr + "|" + color + "|" + text;
    var hit = S.sprites.get(key);
    if(hit){ S.sprites.delete(key); S.sprites.set(key, hit); return hit; }
    ctx.font = fontSpec();
    var tw = Math.ceil(ctx.measureText(text).width);
    var pad = Math.ceil(S.fs * 0.3) + 2;
    var baseline = Math.ceil(S.fs * 1.15) + pad;
    var w = tw + pad * 2, h = Math.ceil(S.fs * 1.35) + pad * 2;
    var c = document.createElement("canvas");
    c.width = Math.max(1, Math.ceil(w * dpr));
    c.height = Math.max(1, Math.ceil(h * dpr));
    var x = c.getContext("2d");
    x.scale(dpr, dpr);
    x.font = fontSpec();
    x.textBaseline = "alphabetic";
    x.lineJoin = "round";
    x.lineWidth = Math.max(2, S.fs / 9);
    x.strokeStyle = "rgba(0,0,0,0.58)";
    x.strokeText(text, pad, baseline);
    x.fillStyle = color;
    x.fillText(text, pad, baseline);
    var sp = {canvas: c, w: w, h: h, pad: pad, baseline: baseline, tw: tw};
    S.sprites.set(key, sp);
    while(S.sprites.size > 800){ S.sprites.delete(S.sprites.keys().next().value); }
    return sp;
  }

  /* ---------- 主循环 ---------- */
  function pickLane(w, now){
    var best = 0, bestFree = Infinity;
    for(var i=0;i<S.lanes.length;i++){
      var l = S.lanes[i];
      if(now >= l.freeAt) return i;
      if(l.freeAt < bestFree){ bestFree = l.freeAt; best = i; }
    }
    return best;
  }

  function pushComment(c, now){
    var color = cssColor(c.c);
    var sp = spriteFor(c.s, color), w = sp.tw;
    if(c.m === 1){
      var lane = pickLane(w, now);
      var l = S.lanes[lane];
      var t0 = Math.max(now, l.freeAt);
      var dur = 7000 / S.speed;
      var vx = (S.W + w) / dur;
      l.freeAt = t0 + (w / vx) + 160;
      S.active.push({k:1, sp: sp, col: color, w: w, lane: lane, t0: t0, dur: dur});
    }else{
      S.active.push({k:c.m, sp: sp, col: color, w: w, lane:S.topLane++ % 3,
                     t0:now, dur:(c.m === 5 ? 4200 : 4200) / S.speed});
    }
  }

  function draw(now){
    var t = v.currentTime * 1000 - S.offset * 1000;
    if(Math.abs(t - S.lastT) > 1500){ reset(); }
    var pushed = 0;
    while(S.idx < S.comments.length && S.comments[S.idx].t <= t && pushed < 8){
      pushComment(S.comments[S.idx++], now);
      pushed++;
    }
    var keep = 0;
    for(var i=0;i<S.active.length;i++){
      var a0 = S.active[i];
      if(now - a0.t0 <= a0.dur) S.active[keep++] = a0;
    }
    S.active.length = keep;
    if(!S.active.length){
      if(S.hadDrawn){ ctx.clearRect(0, 0, S.W, S.H); S.hadDrawn = false; }
      S.lastT = t;
      return;
    }
    ctx.clearRect(0, 0, S.W, S.H);
    S.hadDrawn = true;
    ctx.globalAlpha = S.op;
    var lineH = S.fs + 12;
    for(var j=0;j<S.active.length;j++){
      var a = S.active[j];
      var age = now - a.t0;
      if(age < 0) continue;
      var x, y;
      if(a.k === 1){
        x = S.W - (age / a.dur) * (S.W + a.w);
        y = lineH * (a.lane + 1) - 4;
      }else{
        x = (S.W - a.w) / 2;
        y = a.k === 5 ? lineH * (a.lane + 1) - 4 : S.H - lineH * (a.lane + 1);
      }
      ctx.drawImage(a.sp.canvas, x - a.sp.pad, y - a.sp.baseline, a.sp.w, a.sp.h);
    }
    ctx.globalAlpha = 1;
    S.lastT = t;
  }

  function tick(now){
    S.raf = requestAnimationFrame(tick);
    if(!S.ready || v.paused || v.ended || !S.on) return;
    draw(now);
  }

  /* ---------- 播放 ---------- */
  function escHtml(s){
    return String(s == null ? "" : s).replace(/[&<>"']/g, function(c){
      return ({"&":"&amp;","<":"&lt;",">":"&gt;","\"":"&quot;","'":"&#39;"})[c];
    });
  }
  function playerSrc(){
    var src = "/v/media/online/" + encodeURIComponent(mediaGuid) + "/main.m3u8?index=" + epIndex;
    var line = qs.get("line"); if(line) src += "&line=" + encodeURIComponent(line);
    if(dpLine) src += "&dp_line=" + encodeURIComponent(dpLine);
    return src;
  }
  function renderDpLines(){
    var list = $("#srcList"); if(!list) return;
    list.innerHTML = "";
    function item(label, id, cls){
      var b = document.createElement("button");
      b.type = "button"; b.className = "src-item" + (cls ? " " + cls : "");
      b.textContent = label; b.dataset.line = id || "";
      b.addEventListener("click", function(){ switchDpLine(this.dataset.line || ""); });
      list.appendChild(b);
    }
    item("自动选择（引擎默认）", "", dpLine ? "" : "active");
    [["official", "官方线路"], ["ordinary", "普通线路"]].forEach(function(pair){
      var group = pair[0], rows = dpLines.filter(function(x){ return (x.group || "ordinary") === group; });
      if(!rows.length) return;
      var head = document.createElement("div"); head.className = "src-group";
      head.textContent = pair[1] + " · " + rows.length; list.appendChild(head);
      rows.forEach(function(x){
        item(String(x.label || x.provider_id || x.id), String(x.id || ""),
             dpLine && dpLine === String(x.id || "") ? "active" : "");
      });
    });
  }
  function loadDpLines(guid){
    var btn = $("#srcBtn"); if(!guid || !btn) return;
    fetch("/v/api/ext/dongpian/lines?item_guid=" + encodeURIComponent(guid) + "&index=" + epIndex)
      .then(function(r){ return r.json(); })
      .then(function(r){
        var d = (r && r.data) || {};
        dpLines = Array.isArray(d.lines) ? d.lines : [];
        if(!dpLines.length){ btn.style.display = "none"; return; }
        btn.style.display = "";
        btn.textContent = "换源 " + dpLines.length;
        renderDpLines();
      }).catch(function(){ btn.style.display = "none"; });
  }
  function switchDpLine(id){
    dpLine = id || "";
    try{ if(hlsInst){ hlsInst.destroy(); hlsInst = null; } }catch(e){}
    var t = (v && isFinite(v.currentTime)) ? v.currentTime : 0;
    playHls(playerSrc(), t > 3 ? t : 0);
    $("#srcPanel").classList.remove("on");
    renderDpLines();
    toast(dpLine ? "已切换懂片帝线路" : "已恢复自动选线");
  }
  function playHls(src, startTs){
    try{ if(hlsInst){ hlsInst.destroy(); hlsInst = null; } }catch(e){}
    var native = v.canPlayType("application/vnd.apple.mpegurl");
    function go(){
      v.play().catch(function(){ /* 自动播放被拦，等用户点 */ });
      if(startTs > 3){
        v.addEventListener("loadedmetadata", function once(){
          v.removeEventListener("loadedmetadata", once);
          if(isFinite(v.duration) && startTs < v.duration - 5){ v.currentTime = startTs; }
        });
      }
      S.ready = true;
      if(!S.raf) S.raf = requestAnimationFrame(tick);
    }
    if(window.Hls && Hls.isSupported()){
      var hls = new Hls({maxBufferLength: 30, enableWorker: true});
      hlsInst = hls;
      hls.on(Hls.Events.ERROR, function(_, d){
        if(d && d.fatal){
          if(d.type === Hls.ErrorTypes.NETWORK_ERROR){ showErr("清单/分片拉取失败：" + (d.details||"")); hls.startLoad(); }
          else if(d.type === Hls.ErrorTypes.MEDIA_ERROR){ hls.recoverMediaError(); }
          else { showErr("播放器错误：" + (d.details||"")); hls.destroy(); }
        }
      });
      hls.loadSource(src); hls.attachMedia(v); go();
    }else if(native){
      v.src = src; go();
    }else{
      showErr("这个浏览器既不支持原生 HLS，也没加载到 hls.js。");
    }
  }

  function loadDanmaku(){
    var title = (info && (info.tv_title || info.title)) || "";
    if(!title){ $("#dmState").textContent = "弹幕 · 无片名"; return; }
    var season = (info && info.season_number) || 1;
    var episode = (info && info.episode_number) || 1;
    if(info && (info.type === "Movie" || info.type === "movie")){ episode = 1; }
    $("#dmState").textContent = "弹幕 · 匹配中";
    postJSON("/v/api/ext/danmaku/comments", {title:title, season:season, episode:episode})
      .then(function(r){
        var d = (r && r.data) || {};
        if(d.enabled === false){ $("#dmState").textContent = "弹幕 · 未启用"; return; }
        if(!d.matched){ $("#dmState").textContent = "弹幕 · 未命中"; return; }
        S.comments = normalize(d.items || d.comments || []);   // for_title 返回 items，comments 端点返回 comments
        dmTotal = S.comments.length;
        reset();
        $("#dmState").textContent = "弹幕 · " + dmTotal + " 条";
        if(!dmTotal) toast("这一集还没有弹幕");
      })
      .catch(function(e){
        $("#dmState").textContent = "弹幕 · 失败";
        console.warn("danmaku", e);
      });
  }

  /* ---------- 启动 ---------- */
  function boot(guid){
    if(!guid){ $("#guide").classList.add("on"); return; }
    $("#guide").classList.remove("on");
    postJSON("/v/api/v1/play/info", {item_guid:guid}).then(function(r){
      var d = (r && r.data) || {};
      info = d.item || {};
      mediaGuid = d.media_guid || info.media_guid || guid;
      var ep = info.episode_number || 1;
      epIndex = qs.get("index") != null ? Math.max(0, parseInt(qs.get("index"), 10) || 0) : Math.max(0, ep - 1);
      var name = info.tv_title || info.title || "未知影片";
      document.title = name + " · 弹幕播放";
      $("#title").textContent = name;
      var bits = [];
      if(info.season_number > 1) bits.push("第 " + info.season_number + " 季");
      if(info.episode_number) bits.push("第 " + String(info.episode_number).padStart(2, "0") + " 集");
      if(info.release_date) bits.push(String(info.release_date).slice(0, 4));
      $("#meta").textContent = bits.join(" · ");
      playHls(playerSrc(), d.ts || 0);
      loadDanmaku();
      loadDpLines(guid);
      noteProgress(name, info);
    }).catch(function(e){
      showErr("拿不到播放信息：" + e.message + "（guid 可能不对，或该片没有可用线路）");
    });
  }

  // 顺手把「最近打开」写进管理台同源 localStorage，方便二次进入
  function noteProgress(name, it){
    try{
      var k = "dm.recent", arr = JSON.parse(localStorage.getItem(k) || "[]");
      arr = arr.filter(function(x){ return x.guid !== qs.get("guid"); });
      arr.unshift({guid:qs.get("guid"), name:name, ep:it.episode_number || 0, ts:Date.now()});
      localStorage.setItem(k, JSON.stringify(arr.slice(0, 12)));
    }catch(e){}
  }

  /* ---------- 交互 ---------- */
  function syncUI(){
    $("#swOn").classList.toggle("on", S.on);
    $("#op").value = Math.round(S.op * 100); $("#opv").textContent = Math.round(S.op * 100) + "%";
    $("#fs").value = S.fs; $("#fsv").textContent = S.fs;
    $("#sp").value = Math.round(S.speed * 10); $("#spv").textContent = S.speed.toFixed(1) + "×";
    $("#of").value = Math.round(S.offset * 10); $("#ofv").textContent = S.offset.toFixed(1) + "s";
  }

  $("#gear").addEventListener("click", function(){ $("#panel").classList.toggle("on"); });
  $("#srcBtn").addEventListener("click", function(){ $("#srcPanel").classList.toggle("on"); });
  $("#swOn").addEventListener("click", function(){
    S.on = !S.on; syncUI(); savePrefs();
    if(!S.on){ ctx.clearRect(0, 0, S.W, S.H); S.hadDrawn = false; }
    else { reset(); }
  });
  $("#op").addEventListener("input", function(){ S.op = this.value / 100; syncUI(); savePrefs(); });
  $("#fs").addEventListener("input", function(){ S.fs = +this.value; fitCanvas(); syncUI(); savePrefs(); });
  $("#sp").addEventListener("input", function(){ S.speed = this.value / 10; syncUI(); savePrefs(); });
  $("#of").addEventListener("input", function(){ S.offset = this.value / 10; syncUI(); savePrefs(); });

  document.addEventListener("keydown", function(e){
    if(e.target && /INPUT|TEXTAREA/.test(e.target.tagName)) return;
    if(e.key === "d" || e.key === "D"){ $("#swOn").click(); }
    if(e.key === " " && e.target === document.body){ e.preventDefault();
      v.paused ? v.play() : v.pause(); }
    if(e.key === "f" || e.key === "F"){
      if(document.fullscreenElement) document.exitFullscreen();
      else if(stage.requestFullscreen) stage.requestFullscreen();
    }
  });

  // 播放器控制条出现/隐藏时同步顶栏
  ["mousemove","touchstart"].forEach(function(ev){
    document.addEventListener(ev, function(){
      $("#top").classList.remove("hide");
      clearTimeout(window._tHide);
      window._tHide = setTimeout(function(){
        if(!v.paused) $("#top").classList.add("hide");
      }, 2600);
    }, {passive:true});
  });

  v.addEventListener("seeking", function(){ reset(); S.active = []; });
  v.addEventListener("ratechange", function(){ /* 弹幕跟随 currentTime，无需处理 */ });
  window.addEventListener("resize", fitCanvas);
  document.addEventListener("fullscreenchange", function(){ setTimeout(fitCanvas, 60); });

  $("#gobtn").addEventListener("click", function(){
    var g = ($("#gin").value || "").trim();
    if(!g) return;
    var u = new URL(location.href); u.searchParams.set("guid", g);
    location.href = u.toString();
  });

  S.active = [];
  fitCanvas(); syncUI();
  boot((qs.get("guid") || "").trim());
})();
</script>
</body>
</html>
"""
