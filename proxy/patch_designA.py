# -*- coding: utf-8 -*-
"""把 admin_ui.py 的外壳/概览页改写为设计稿 A 版式。"""
import io, sys

P = 'admin_ui.py'
s = io.open(P, encoding='utf-8').read()
orig_len = len(s)

def rep(old, new, cnt=1, label=''):
    global s
    if s.count(old) < 1:
        print('MISS:', label or old[:60]); sys.exit(1)
    s = s.replace(old, new, cnt)

# ---------- 1. CSS ----------
css = io.open('_designA.css', encoding='utf-8').read()
rep('\n</style>', '\n' + css + '\n</style>', 1, 'css')

# ---------- 2. brand ----------
rep('''      <div class="brand-mark" aria-hidden="true"><svg class="icon" viewBox="0 0 24 24"><rect x="3" y="5" width="18" height="14" rx="2"/><path d="M7 5v14M17 5v14M3 9h4M3 15h4M17 9h4M17 15h4M10 10l5 2-5 2z"/></svg></div>
      <div><div class="brand-name">fnmedia-ext</div><div class="brand-sub">本地影视管理</div></div>''',
'''      <div class="brand-mark" aria-hidden="true"><svg class="icon" viewBox="0 0 24 24" style="fill:currentColor;stroke:none"><path d="M12 2.2 21.6 21l-9.6-4.6L2.4 21 12 2.2z"/></svg></div>
      <div><div class="brand-name">影视在线扩展</div><div class="brand-sub">FNMEDIA EXT</div></div>''', 1, 'brand')

# ---------- 3. nav groups: 总览 / 内容 / 系统 ----------
rep('      <div class="nav-group-label">片源</div>\n', '', 1, 'nav-label-src')
rep('      <div class="nav-group-label">播放与搜索</div>\n', '', 1, 'nav-label-play')
rep('      <div class="nav-group-label">系统</div>\n',
    '      <div class="nav-group-label">系统</div>\n', 1, 'nav-label-sys')

# ---------- 4. sidebar foot ----------
rep('''    <div class="sidebar-foot">
      <span id="globalState" class="dot wait">检测中…</span>
      <div class="version" id="globalCache">统一无安卓版</div>
    </div>''',
'''    <div class="sidebar-foot">
      <div class="foot-row">
        <span id="globalState" class="dot wait">检测中…</span>
        <button class="theme-toggle side" type="button" onclick="toggleTheme()" title="切换日间 / 夜间模式" aria-label="切换日间 / 夜间模式"><svg class="icon ico-sun" viewBox="0 0 24 24"><circle cx="12" cy="12" r="4.2"/><path d="M12 2.5v2.2M12 19.3v2.2M2.5 12h2.2M19.3 12h2.2M5.2 5.2l1.6 1.6M17.2 17.2l1.6 1.6M18.8 5.2l-1.6 1.6M6.8 17.2l-1.6 1.6"/></svg><svg class="icon ico-moon" viewBox="0 0 24 24"><path d="M20 14.5A8 8 0 0 1 9.5 4a8.5 8.5 0 1 0 10.5 10.5z"/></svg>夜间</button>
      </div>
      <div class="version" id="globalCache">v1.4.23</div>
    </div>''', 1, 'foot')

# ---------- 5. overview section ----------
a = s.find('    <section class="page active" id="page-overview">')
b = s.find('    <!-- ============ 虚拟媒体库 ============ -->')
if a < 0 or b < 0 or b < a:
    print('MISS: overview section'); sys.exit(1)
ov = io.open('_overview.html', encoding='utf-8').read()
s = s[:a] + ov + s[b:]

# ---------- 6. renderOverview JS ----------
js = io.open('_overview.js', encoding='utf-8').read()
a = s.find('function renderOverview(){')
b = s.find('/* ---------- 虚拟媒体库 ---------- */')
if a < 0 or b < 0 or b < a:
    print('MISS: renderOverview'); sys.exit(1)
s = s[:a] + js + s[b:]

# ---------- 7. overview polling ----------
rep('  if(page!=="overview")stopLivePoll();\n  if(page==="overview"){renderOverview();startLivePoll();}',
    '  if(page!=="overview"){stopLivePoll();stopOvPoll();}\n  if(page==="overview"){renderOverview();startLivePoll();startOvPoll();}',
    1, 'poll')

# ---------- 8. crumbs ----------
rep('const $=(id)=>document.getElementById(id);',
'''const OV_CRUMB_EN={overview:"Overview",library:"Library",sources:"Sources",indielib:"Libraries",
  importsub:"JS Sources",pan:"Pan Search",playback:"Playback",search:"Search",
  network:"Network",data:"Data",about:"About"};
function initCrumbs(){
  $$("#nav .nav-item").forEach(function(btn){
    var page=btn.dataset.page, sec=document.getElementById("page-"+page);
    if(!sec||sec.querySelector(".ah-crumb"))return;
    var head=sec.querySelector(".page-head"); if(!head)return;
    var crumb=document.createElement("div"); crumb.className="ah-crumb";
    crumb.innerHTML="<span>"+(OV_CRUMB_EN[page]||String(page||"").toUpperCase())+"</span><i>/</i><b>"+btn.textContent.trim()+"</b>";
    head.insertBefore(crumb,head.firstChild);
  });
}
const $=(id)=>document.getElementById(id);''', 1, 'crumbs')

# ---------- 9. 移除已删除元素的监听 ----------
rep('''$("liveClear").addEventListener("click",async e=>{e.preventDefault();
  try{await fetch("/v/api/ext/live/clear",{method:"POST"});await loadLive();toast("已清空实时记录");}catch(_){}});
$("liveCopy").addEventListener("click",e=>{e.preventDefault();copyDiagnosis();});''',
'''if($("liveClear"))$("liveClear").addEventListener("click",async e=>{e.preventDefault();
  try{await fetch("/v/api/ext/live/clear",{method:"POST"});toast("已清空实时记录");ovRefresh();}catch(_){}});
if($("liveCopy"))$("liveCopy").addEventListener("click",e=>{e.preventDefault();copyDiagnosis();});''', 1, 'live-listeners')

# ---------- 10. 版本号文案 ----------
rep('if($("globalCache"))$("globalCache").textContent="统一无安卓版 · 已缓存 "+STATUS.cached_titles+" 条";',
    'if($("globalCache"))$("globalCache").textContent="v1.4.23 · 已缓存 "+STATUS.cached_titles+" 条";', 1, 'ver-text')

# ---------- 11. init 末尾调用 initCrumbs ----------
rep('  safe(renderOverview);\n  safe(loadWhoami);',
    '  safe(initCrumbs);\n  safe(renderOverview);\n  safe(loadWhoami);', 1, 'init-crumbs')

io.open(P, 'w', encoding='utf-8').write(s)
print('ok', orig_len, '->', len(s))
