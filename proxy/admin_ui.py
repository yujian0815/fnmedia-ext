#!/usr/bin/env python3
"""飞牛影视·在线扩展 管理台（单文件 HTML，无外部依赖）。

布局对齐 fnmusic-ext 管理台：桌面左侧导航 + 移动端底部导航，多页卡片。
完整版专属区块用可剥离标记包裹，公开构建会被打包脚本整块移除。
"""

import gzip

ADMIN_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover"/>
<meta name="theme-color" id="themeColor" content="#F6F1EA"/>
<script>
/* 外观首帧引导：避免深色模式下白屏闪烁（与页面底部主题控制器同源） */
(function(){try{var m=localStorage.getItem("fnmedia-theme")||"auto";
var d=m==="dark"||(m==="auto"&&window.matchMedia&&window.matchMedia("(prefers-color-scheme: dark)").matches);
var r=document.documentElement;r.setAttribute("data-theme",d?"dark":"light");r.setAttribute("data-theme-mode",m);}catch(e){}})();
</script>

<title>fnmedia-ext 管理台</title>
<style>
:root{
  /* 设计令牌 · 单一事实源见 docs/DESIGN_SYSTEM.md */
  --bg:#F6F1EA;--bg-2:#FBF6F0;
  --sidebar:rgba(255,255,255,.46);--card:rgba(255,255,255,.60);--raised:rgba(250,245,239,.72);
  --text:#2B2724;--secondary:#4A433E;--muted:#6F6560;--line:rgba(90,72,66,.10);--border:rgba(90,72,66,.16);
  --accent:#57725B;--accent-strong:#4B6550;--accent-soft:#E9F0E4;
  --rose:#B76E79;--rose-deep:#9A5B64;--rose-soft:#F5E4E1;--gold:#C08A7E;
  --ok:#4F7D5B;--warn:#8E6A2E;--err:#9E4646;
  --radius:18px;
  --shadow:0 1px 2px rgba(90,72,66,.04),0 14px 32px -26px rgba(90,72,66,.40);
  --shadow-hover:0 2px 4px rgba(90,72,66,.05),0 22px 46px -28px rgba(90,72,66,.50);
  --ease:cubic-bezier(.22,1,.36,1);
  --serif:'Cormorant Garamond','Noto Serif SC','Songti SC','Source Han Serif SC','STSong','SimSun',Georgia,serif;
  --sans:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei","Noto Sans CJK SC","WenQuanYi Zen Hei",sans-serif;
  --glass:rgba(255,255,255,.62);--glass-strong:rgba(255,255,255,.82);--glass-line:rgba(255,255,255,.66);
}
*{box-sizing:border-box}
html,body{margin:0;padding:0;background:var(--bg);color:var(--text)}
body{font:14px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei","Noto Sans CJK SC","WenQuanYi Zen Hei",sans-serif;
  -webkit-font-smoothing:antialiased;text-rendering:optimizeLegibility}
button,input,textarea,select{font:inherit}
button:focus-visible,a:focus-visible,input:focus-visible,textarea:focus-visible,select:focus-visible,summary:focus-visible{
  outline:2px solid var(--accent);outline-offset:3px}
a{color:var(--accent)}
svg.icon{width:18px;height:18px;fill:none;stroke:currentColor;stroke-width:1.5;stroke-linecap:round;stroke-linejoin:round;flex:none;vertical-align:middle}
.layout{display:flex;min-height:100vh;min-height:100dvh}

/* 侧栏与桌面导航 */
.sidebar{width:248px;flex:none;padding:24px 16px 20px;background:var(--sidebar);border-right:1px solid var(--line);
  display:flex;flex-direction:column;gap:0;position:sticky;top:0;height:100vh;height:100dvh}
.brand{display:flex;align-items:center;gap:12px;padding:0 8px 24px;flex:none}
.brand-mark{width:36px;height:36px;border:1px solid rgba(139,75,22,.22);border-radius:10px;flex:none;
  display:grid;place-items:center;background:var(--accent-soft);color:var(--accent)}
.brand-mark svg.icon{width:20px;height:20px}
.brand-name{font-weight:600;font-size:17px;line-height:1.2}
.brand-sub{font-size:12px;color:var(--muted);margin-top:4px}
.nav{display:flex;flex-direction:column;gap:4px;flex:1 1 auto;min-height:0;
  overflow-y:auto;overscroll-behavior:contain;scrollbar-width:thin;padding-right:4px;margin-right:-4px}
.nav-group-label{font-size:12px;font-weight:400;letter-spacing:0;color:var(--muted);padding:20px 12px 8px}
.nav-group-label:first-child{padding-top:4px}
.nav-item{position:relative;text-align:left;padding:8px 12px;min-height:36px;border:1px solid transparent;border-radius:9px;
  background:transparent;color:var(--secondary);font-size:14px;cursor:pointer;display:flex;align-items:center;gap:10px;
  transition:background-color 160ms var(--ease),color 160ms var(--ease),border-color 160ms var(--ease)}
.nav-item svg.icon{color:var(--muted)}
.nav-item:hover{background:rgba(255,255,255,.52);color:var(--text)}
.nav-item.active{background:var(--accent-soft);border-color:rgba(139,75,22,.12);color:var(--accent);font-weight:500}
.nav-item.active svg.icon{color:var(--accent)}
.sidebar-foot{margin-top:auto;font-size:12px;color:var(--muted);padding:20px 10px 0;border-top:1px solid var(--line);flex:none}
.version{margin-top:6px;font-variant-numeric:tabular-nums}

/* 主区与页面层级 */
.main{flex:1;min-width:0;width:100%}
.topbar{height:64px;padding:0 32px;border-bottom:1px solid var(--line);display:flex;align-items:center;justify-content:space-between;
  color:var(--muted);font-size:13px;position:sticky;top:0;z-index:30;background:var(--bg)}
.breadcrumb{display:flex;align-items:center;gap:8px}.breadcrumb strong{color:var(--secondary);font-weight:500}
.local-label{display:flex;align-items:center;gap:8px}.local-label svg.icon{width:16px;height:16px}
.mobile-brand{display:none;align-items:center;gap:10px;font-size:15px;font-weight:600;color:var(--text)}
.mobile-brand .brand-mark{width:32px;height:32px;border-radius:8px}
.content{width:100%;max-width:1440px;margin:0 auto;padding:32px 32px 48px}
.page{display:none}.page.active{display:block;animation:fadeIn 300ms var(--ease)}
@keyframes fadeIn{from{opacity:0;transform:translateY(8px)}to{opacity:1;transform:none}}
h2.page-title{margin:0;font-size:32px;line-height:1.2;font-weight:500;letter-spacing:-.01em}
.page-desc{color:var(--secondary);font-size:14px;margin:8px 0 28px}
.play-tabs{display:flex;gap:8px;flex-wrap:wrap;margin:0 0 18px;padding:8px 0;position:sticky;top:64px;z-index:20;background:var(--bg);border-bottom:1px solid var(--line)}
.play-tabs button{border:1px solid var(--line);background:rgba(255,255,255,.48);color:var(--secondary);border-radius:999px;padding:7px 14px;font-size:12.5px;cursor:pointer;white-space:nowrap;transition:all .18s var(--ease)}
.play-tabs button:hover{border-color:var(--border);color:var(--text)}
.play-tabs button.on{background:var(--accent-soft);border-color:rgba(87,114,91,.35);color:var(--accent-strong);font-weight:600}
.play-panel{display:none}.play-panel.on{display:block}
.play-tabs-note{font-size:11.5px;color:var(--muted);margin:-8px 0 14px}
.play-quick{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:8px 0 14px;padding:10px 12px;border:1px solid var(--line);border-radius:12px;background:rgba(255,255,255,.35);font-size:12px;color:var(--secondary)}
.play-quick b{color:var(--text);font-weight:600}
@media(max-width:900px){.play-tabs{top:56px;overflow-x:auto;justify-content:flex-start;flex-wrap:nowrap}.play-tabs button{flex:0 0 auto}}
.page-head{display:flex;align-items:flex-end;justify-content:space-between;gap:24px;margin-bottom:28px}
.page-head .page-desc{margin-bottom:0}.page-meta{color:var(--muted);font-size:12px;white-space:nowrap;font-variant-numeric:tabular-nums}
.card{background:var(--card);border:1px solid var(--line);border-radius:var(--radius);padding:24px;margin-bottom:24px;box-shadow:var(--shadow)}
.card-title{font-weight:500;margin-bottom:4px;display:flex;align-items:center;gap:8px;flex-wrap:wrap;font-size:17px;line-height:1.4}
.card-sub{color:var(--muted);font-size:13px;margin:6px 0 16px}
.fb-list{display:flex;flex-direction:column;gap:8px;margin-top:14px}
.fb-item{display:flex;gap:10px;align-items:flex-start;padding:10px 12px;border:1px solid var(--line);border-radius:10px;color:var(--text);text-decoration:none;transition:border-color .16s var(--ease),background .16s var(--ease)}
.fb-item:hover{border-color:var(--accent);background:var(--raised)}
.fb-num{color:var(--muted);font-size:12px;font-variant-numeric:tabular-nums;padding-top:1px;flex:none}
.fb-main{flex:1;min-width:0;display:flex;flex-direction:column;gap:3px}
.fb-name{font-size:13px;line-height:1.45;overflow-wrap:anywhere}
.fb-sub{font-size:11px;color:var(--muted)}
.fb-state{flex:none;font-size:11px;padding:2px 7px;border-radius:999px;background:var(--raised);color:var(--muted)}
.fb-state.open{background:var(--accent-soft);color:var(--accent)}
.fb-empty{padding:12px;border:1px dashed var(--line);border-radius:10px;color:var(--muted);font-size:13px}
.fb-form{margin-top:14px;padding:14px;border:1px solid var(--line);border-radius:12px;background:var(--raised)}
.fb-form[hidden]{display:none}.fb-form .field{margin:0 0 10px}.fb-form textarea{min-height:112px}
.fb-form .row{margin-top:10px}
.hint{color:var(--muted);font-size:13px;margin:8px 0}.muted{color:var(--muted)}.sm{font-size:12px}
.stack{display:flex;flex-direction:column;gap:8px}.row{display:flex;flex-wrap:wrap;gap:12px;align-items:center}.mt{margin-top:12px}

/* 表单与按钮 */
input[type=text],input[type=number],input[type=password],textarea,select{
  background:var(--card);border:1px solid var(--border);border-radius:9px;color:var(--text);
  padding:8px 12px;min-height:40px;width:100%;font:inherit;min-width:0;
  transition:border-color 160ms var(--ease),box-shadow 160ms var(--ease),background-color 160ms var(--ease)}
input[type=number]{width:auto}textarea{resize:vertical;font-family:ui-monospace,"SFMono-Regular",Consolas,monospace;font-size:12px}
input:hover,textarea:hover,select:hover{border-color:rgba(33,31,27,.28)}
input:focus,textarea:focus,select:focus{outline:none;border-color:var(--accent);box-shadow:0 0 0 3px rgba(139,75,22,.12)}
input:disabled,textarea:disabled,select:disabled{background:var(--raised);color:var(--muted);cursor:not-allowed}
input[type=checkbox]{accent-color:var(--accent)}
label.field{display:block;margin:12px 0}label.field>span{display:block;color:var(--muted);font-size:12px;margin-bottom:4px}
.switch-row{display:flex;align-items:flex-start;gap:12px;padding:12px 0;cursor:pointer}
.switch-row input{width:17px;height:17px;margin-top:2px;accent-color:var(--accent);flex:none}
.switch-row .sub{display:block;font-size:13px;color:var(--muted);margin-top:2px}
.btn,main button,.main button,.modal button{
  display:inline-flex;align-items:center;justify-content:center;gap:8px;border:1px solid var(--border);
  background:var(--card);color:var(--secondary);border-radius:9px;padding:8px 16px;min-height:36px;cursor:pointer;
  font-family:inherit;font-size:13px;font-weight:500;line-height:1.2;white-space:nowrap;user-select:none;
  transition:background-color 160ms var(--ease),border-color 160ms var(--ease),color 160ms var(--ease),transform 120ms var(--ease)}
.btn:hover,main button:hover,.main button:hover,.modal button:hover{background:var(--raised);color:var(--text)}
.btn:active,main button:active,.main button:active,.modal button:active{transform:scale(.98)}
.btn:focus-visible,main button:focus-visible,.main button:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.btn.primary,button.primary{background:var(--accent);border-color:var(--accent);color:#fff}
.btn.primary:hover,button.primary:hover{background:#763d11;border-color:#763d11;color:#fff}
.btn.success,button.success{background:var(--ok);border-color:var(--ok);color:#fff}
.btn.success:hover,button.success:hover{background:#1f603f;border-color:#1f603f;color:#fff}
.btn.danger,button.danger{background:var(--card);border-color:rgba(182,64,64,.35);color:var(--err)}
.btn.danger:hover,button.danger:hover{background:#f8e9e6;border-color:rgba(182,64,64,.5);color:var(--err)}
.btn.warn,button.warn{background:var(--card);border-color:rgba(154,91,18,.35);color:var(--warn)}
.btn.warn:hover,button.warn:hover{background:#f6ead9;border-color:rgba(154,91,18,.5);color:var(--warn)}
.btn.ghost,button.ghost{border-color:transparent;color:var(--muted);background:transparent}
.btn.ghost:hover,button.ghost:hover{border-color:var(--line);color:var(--text);background:var(--raised)}
.small,.btn.small{padding:6px 12px;font-size:12px;min-height:32px;border-radius:8px}
.btn:disabled,button:disabled{opacity:.45;cursor:not-allowed;background:var(--raised);color:var(--muted);border-color:var(--line);transform:none}
button.primary:disabled{background:var(--accent);color:#fff;opacity:.45}
.btn-row{display:flex;gap:12px;align-items:center;margin:12px 0;flex-wrap:wrap}
label.btn,label.btn-sm{display:inline-flex;align-items:center;justify-content:center;gap:8px;border:1px solid var(--border);
  background:var(--card);color:var(--secondary);border-radius:9px;padding:8px 16px;min-height:36px;font-size:13px;cursor:pointer;white-space:nowrap;font-family:inherit}
label.btn-sm{padding:6px 12px;min-height:32px;font-size:12px;border-radius:8px}
label.btn:hover,label.btn-sm:hover{background:var(--raised);color:var(--text)}

/* 状态、徽标与诊断 */
.badge{font-size:12px;padding:2px 8px;border-radius:6px;background:var(--raised);color:var(--secondary);font-weight:400;font-variant-numeric:tabular-nums}
.dot{display:inline-flex;align-items:center;gap:8px;font-size:13px}
.dot::before{content:"";width:7px;height:7px;border-radius:50%;background:var(--muted);flex:none}
.dot.ok::before{background:var(--ok)}.dot.bad::before{background:var(--err)}.dot.wait::before{background:var(--warn)}
.pill{font-size:12px;padding:2px 8px;border-radius:6px;white-space:nowrap;border:1px solid var(--line);font-variant-numeric:tabular-nums}
.pill.on{color:var(--ok);background:#e9f2eb;border-color:rgba(38,115,77,.18)}
.pill.off{color:var(--muted);background:var(--raised);border-color:var(--line)}
.pill.warn{color:var(--warn);background:#f6ead9;border-color:rgba(154,91,18,.18)}
.netdisk-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:12px}
.sec-title{font-size:15px;font-weight:600;margin:22px 0 8px;letter-spacing:.01em}
.sec-title:first-of-type{margin-top:6px}
.chip{display:inline-flex;align-items:center;gap:4px;background:var(--raised);border:1px solid var(--line);color:var(--secondary);
  border-radius:6px;padding:2px 6px 2px 8px;font-size:12px;margin:2px}
.chip b{cursor:pointer;font-weight:500;color:var(--muted);padding:0 4px}.chip b:hover{color:var(--err)}
.tag{display:inline-block;font-size:11px;color:var(--secondary);background:var(--raised);border:1px solid var(--line);border-radius:5px;padding:0 5px;margin-left:6px}
.tag.amber,.tag.warn{color:var(--warn);background:#f6ead9}.tag.off{color:var(--muted);background:var(--raised)}
.subgrp{border:1px solid var(--line);border-radius:10px;padding:12px;margin:12px 0;background:var(--raised)}
.subgrp-t{font-size:13px;font-weight:500;margin-bottom:8px}.subrow{display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;font-size:13px;padding:4px 0}.subrow>span{min-width:0;overflow-wrap:anywhere}
.subrow.ok span:first-child{color:var(--ok)}.subrow.muted{color:var(--muted)}
.subgrp.android-dep{border-style:dashed;background:var(--raised)}.subgrp.android-dep .subgrp-t,.subrow.android-dep{color:var(--muted)}
.subrow.android-dep{opacity:.72}tr.android-dep{background:var(--raised);opacity:.68}

/* 资源站/订阅列表：工具条、分页、可折叠分组 */
.toolbar{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.toolbar input[type=text],.toolbar select{font-size:12px;padding:5px 9px;min-height:30px}
.toolbar input[type=text]{flex:1 1 190px;max-width:260px}
.toolbar select{width:auto;flex:0 0 auto}
.toolbar input[type=text]{width:auto}
.toolbar .grow{flex:1}
.pager{display:flex;align-items:center;justify-content:center;gap:10px;font-size:12px;color:var(--muted);padding:10px 0 0;flex-wrap:wrap}
.pager button{padding:4px 10px;font-size:12px}
.source-list-card table thead th{position:sticky;top:0;z-index:2;background:var(--card);box-shadow:0 1px 0 var(--line)}
.source-list-card td{padding:9px 8px}
.source-list-card .src-table-wrap{overflow:visible}
@media(max-width:1180px){.source-list-card .src-table-wrap{overflow-x:auto}}
details.subgrp{padding:0;background:var(--card)}
details.subgrp>summary{list-style:none;cursor:pointer;padding:12px;border-radius:10px}
details.subgrp>summary::-webkit-details-marker{display:none}
details.subgrp[open]>summary{border-bottom:1px solid var(--line);border-radius:10px 10px 0 0;background:var(--raised)}
details.subgrp .subbody{padding:10px 12px 12px}
.sub-chev{display:inline-block;width:6px;height:6px;border-right:1.5px solid var(--muted);border-bottom:1.5px solid var(--muted);transform:rotate(-45deg);transition:transform 160ms var(--ease);margin-right:8px}
details[open]>summary .sub-chev{transform:rotate(45deg)}
.linegrp{margin-top:8px;border:1px solid var(--line);border-radius:8px;padding:6px 10px;background:var(--card)}
.linegrp>summary{list-style:none;cursor:pointer;font-size:12px;color:var(--secondary);padding:2px 0}
.linegrp>summary::-webkit-details-marker{display:none}
.chip-row{display:flex;flex-wrap:wrap;gap:4px;margin-top:4px}
.chip-row .tag{margin-left:0}
.src-opts{display:flex;gap:8px;white-space:nowrap}.src-opts label{white-space:nowrap}
.line-list{max-height:300px;overflow:auto;margin-top:6px;padding-right:4px}
@media(max-width:760px){.toolbar input[type=text]{max-width:none;flex-basis:100%}}

/* 概览 */
.capability{display:grid;grid-template-columns:minmax(260px,1.2fr) minmax(460px,1.8fr);gap:24px;align-items:center}
.eyebrow{margin:0 0 8px;color:var(--muted);font-size:12px}.capability h2{margin:0;font-size:20px;line-height:1.3;font-weight:500}
.capability p{margin:8px 0 0;color:var(--secondary);font-size:13px;max-width:540px}
.capability-list{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));border-left:1px solid var(--line)}
.capability-item{padding:4px 20px;border-right:1px solid var(--line)}.capability-item:last-child{border-right:0}
.capability-item strong{display:block;font-size:14px;font-weight:500}.capability-item span{display:block;margin-top:4px;color:var(--muted);font-size:12px;white-space:nowrap}
.overview-grid{display:grid;grid-template-columns:minmax(0,1fr) 320px;gap:24px;align-items:stretch;margin-bottom:24px}
.diagnostic{padding:24px;min-width:0;margin-bottom:0}.card-head{display:flex;align-items:flex-start;justify-content:space-between;gap:16px}
.live-label{display:inline-flex;align-items:center;gap:8px;margin-left:12px;color:var(--ok);font-size:12px;font-weight:400;vertical-align:2px}
.card-actions{display:flex;align-items:center;gap:8px}
.icon-action{display:inline-flex;align-items:center;gap:8px;min-height:36px;padding:8px;color:var(--muted);font-size:13px;text-decoration:none;border-radius:8px;
  transition:background-color 160ms var(--ease),color 160ms var(--ease)}
.icon-action:hover{background:var(--raised);color:var(--text)}.icon-action svg.icon{width:16px;height:16px}
.now-playing{margin-top:20px;padding:20px;border:1px solid rgba(139,75,22,.12);border-radius:12px;background:var(--accent-soft)}
.now-top{display:flex;align-items:flex-start;justify-content:space-between;gap:16px}.now-label{color:var(--accent);font-size:12px}
.now-title{margin:4px 0 0;font-size:24px;line-height:1.25;font-weight:500}.now-meta{margin-top:6px;color:var(--secondary);font-size:13px}
.response{text-align:right;font-variant-numeric:tabular-nums}.response strong{display:block;color:var(--accent);font:500 28px/1.1 ui-monospace,"SFMono-Regular",Consolas,monospace}
.response span{display:block;margin-top:4px;color:var(--muted);font-size:12px}
.playback-chain{display:grid;grid-template-columns:repeat(5,1fr);margin-top:20px}.chain-step{position:relative;text-align:center;color:var(--muted);font-size:12px}
.chain-step::before{content:"";position:absolute;left:0;right:0;top:5px;height:1px;background:rgba(33,31,27,.15)}
.chain-step:first-child::before{left:50%}.chain-step:last-child::before{right:50%}
.chain-dot{position:relative;z-index:1;display:block;width:11px;height:11px;margin:0 auto 8px;border:2px solid var(--accent-soft);border-radius:50%;background:#aaa196;box-shadow:0 0 0 1px rgba(33,31,27,.12)}
.chain-step.done .chain-dot{background:var(--secondary)}.chain-step.current{color:var(--accent);font-weight:500}.chain-step.current .chain-dot{background:var(--accent);box-shadow:0 0 0 1px rgba(139,75,22,.2)}
.activity-table{width:100%;margin-top:20px;border-collapse:collapse;font-size:13px}
.activity-table th{padding:0 8px 12px;color:var(--muted);font-size:12px;font-weight:400;text-align:left;border-bottom:1px solid var(--line)}
.activity-table td{padding:12px 8px;border-bottom:1px solid var(--line);color:var(--secondary);white-space:nowrap}
.activity-table th:first-child,.activity-table td:first-child{padding-left:0}.activity-table th:last-child,.activity-table td:last-child{padding-right:0;text-align:right}
.activity-table .status-code{font:500 12px/1.4 ui-monospace,"SFMono-Regular",Consolas,monospace}.status-code.ok{color:var(--ok)}.status-code.bad{color:var(--err)}
.activity-table .content-cell{color:var(--text);max-width:180px;overflow:hidden;text-overflow:ellipsis}.event-device{display:block;color:var(--muted);font-size:11px}
.live-log-head{display:flex;align-items:flex-end;justify-content:space-between;gap:16px;margin-top:24px;padding-top:16px;border-top:1px solid var(--line)}
.live-log-title{font-size:14px;font-weight:500;color:var(--text)}.live-log-sub{margin-left:10px;color:var(--muted);font-size:12px}
.live-log{max-height:300px;overflow:auto;margin-top:12px;border:1px solid var(--line);border-radius:10px}
.live-log-table{margin-top:0;min-width:640px}.live-log-table th{position:sticky;top:0;z-index:1;background:var(--card)}
.live-log-table td{white-space:normal;vertical-align:top;word-break:break-word}.live-log-table td:first-child{white-space:nowrap;font-variant-numeric:tabular-nums}
.live-log-table .content-cell{max-width:360px;white-space:normal}
.diagnostic-foot{display:flex;align-items:center;justify-content:space-between;gap:16px;margin-top:20px;padding-top:16px;border-top:1px solid var(--line);color:var(--muted);font-size:12px}
.diagnostic-foot strong{color:var(--secondary);font-weight:500;font-variant-numeric:tabular-nums}
.device-details{margin-top:16px;color:var(--muted);font-size:12px}.device-details summary{cursor:pointer;color:var(--secondary);padding:8px 0}
.device-detail{padding:12px 0;border-top:1px solid var(--line);word-break:break-word}.device-detail strong{color:var(--secondary);font-weight:500}
.side-stack{display:grid;grid-template-rows:auto 1fr;gap:24px}.side-stack .card{margin-bottom:0}
.device-hero{display:flex;align-items:center;gap:12px;margin-top:20px;padding-bottom:20px;border-bottom:1px solid var(--line)}
.device-icon{width:40px;height:40px;border-radius:10px;background:var(--raised);color:var(--secondary);display:grid;place-items:center;flex:none}
.device-icon svg.icon{width:20px;height:20px}.device-name{font-size:15px;font-weight:500}.device-type{margin-top:4px;color:var(--muted);font-size:12px}
.detail-list{margin:16px 0 0}.detail-row{display:flex;align-items:center;justify-content:space-between;gap:16px;padding:8px 0;font-size:13px}
.detail-row dt{color:var(--muted)}.detail-row dd{margin:0;color:var(--secondary);text-align:right;font-variant-numeric:tabular-nums}
.ua-detail{margin-top:12px;color:var(--muted);font-size:11px;line-height:1.5;word-break:break-all}
.legend-card{display:flex;flex-direction:column}.origin-list{display:grid;gap:16px;margin-top:20px}
.origin-row{display:grid;grid-template-columns:12px minmax(0,1fr);gap:10px;align-items:start}.origin-mark{width:8px;height:8px;margin-top:6px;border-radius:50%;background:var(--accent)}
.origin-mark.hollow{background:transparent;border:1px solid var(--muted)}.origin-mark.neutral{background:#aaa398}
.origin-name{font-size:13px;color:var(--secondary)}.origin-desc{margin-top:2px;color:var(--muted);font-size:12px}.legend-note{margin:auto 0 0;padding-top:20px;color:var(--muted);font-size:12px}
.stat-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:16px}.stat{padding:20px 24px;min-height:128px;margin-bottom:0}
.stat-label{color:var(--muted);font-size:13px}.stat .n{margin-top:12px;font-size:32px;line-height:1;font-weight:500;font-variant-numeric:tabular-nums;letter-spacing:-.02em}
.stat-meta{margin-top:12px;color:var(--muted);font-size:12px;line-height:1.5;min-height:18px}.stats-note{grid-column:1/-1;margin:0}
.resource-grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:16px;margin-top:20px}
#resourceCard{margin-bottom:0}
.resource-item{padding:16px 18px;border:1px solid var(--line);border-radius:12px;background:var(--raised);min-width:0}
.resource-item .n{margin-top:10px;font-size:28px;line-height:1.1;font-weight:500;font-variant-numeric:tabular-nums;letter-spacing:-.02em}
.resource-item .stat-meta{margin-top:8px;min-height:0}
.resource-procs{margin-top:16px;font-size:12px;color:var(--muted)}
.resource-procs summary{cursor:pointer;color:var(--secondary);padding:4px 0;outline:none}
.resource-proc-list{display:grid;gap:6px;margin-top:8px}
.resource-proc-row{display:grid;grid-template-columns:minmax(0,1.4fr) 80px minmax(80px,.8fr);gap:10px;align-items:center;padding:7px 10px;border:1px solid var(--line);border-radius:8px;background:var(--card)}
.resource-proc-row strong{font-weight:500;color:var(--secondary);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:12px}
.resource-proc-row .pid{font-variant-numeric:tabular-nums;color:var(--muted)}
.resource-proc-row .rss{text-align:right;font-variant-numeric:tabular-nums;color:var(--secondary)}

/* 原有实时诊断与表格 */
.live-dev{border:1px solid var(--line);border-radius:10px;padding:12px;margin:12px 0;background:var(--raised)}
.live-rows{margin-top:8px;display:flex;flex-direction:column;gap:4px}.live-row{display:flex;align-items:center;gap:8px;font-size:12px;flex-wrap:wrap}
.live-row .muted{font-size:11px}.live-dev details{margin-top:8px}.diag{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:12px;margin:12px 0;font-size:13px}
table{width:100%;border-collapse:collapse;font-size:13px}th,td{text-align:left;padding:12px 8px;border-bottom:1px solid var(--line);vertical-align:middle}
th{color:var(--muted);font-weight:400;font-size:12px;letter-spacing:0;background:transparent}tbody tr{transition:background-color 140ms var(--ease)}
tbody tr:hover{background:var(--raised)}tr:last-child td{border-bottom:0}.meta{color:var(--muted);font-size:12px;word-break:break-all}
.src-detail>summary{cursor:pointer;list-style:none;font-weight:500;outline:none;border-radius:6px}.src-detail>summary::-webkit-details-marker{display:none}
.src-detail>summary::before{content:"";display:inline-block;width:6px;height:6px;margin-right:8px;border-right:1.5px solid var(--muted);border-bottom:1.5px solid var(--muted);transform:rotate(-45deg);transition:transform 160ms var(--ease)}
.src-detail[open]>summary::before{transform:rotate(45deg)}.src-detail>summary:hover{color:var(--accent)}
.src-detail .src-detail-body{margin:8px 0 2px 16px;padding:12px;background:var(--raised);border:1px solid var(--line);border-radius:8px}
.collapse-bar{display:flex;align-items:center;justify-content:center;gap:8px;cursor:pointer;user-select:none;font-size:12px;color:var(--muted);padding:12px 4px 4px;border-top:1px dashed var(--line);margin-top:12px}
.collapse-bar:hover{color:var(--accent)}.collapse-bar .chev{width:6px;height:6px;border-right:1.5px solid currentColor;border-bottom:1.5px solid currentColor;transform:rotate(45deg);transition:transform 160ms var(--ease)}
.collapse-bar.collapsed .chev{transform:rotate(225deg)}
.longbox{max-height:360px;overflow:auto;border:1px solid var(--line);border-radius:10px}.longbox.collapsed{max-height:172px}
.cache-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(190px,1fr));gap:12px;margin:12px 0}.cache-item{border:1px solid var(--line);border-radius:10px;padding:12px;background:var(--raised)}
.cache-item .cn{font-size:13px;font-weight:500}.cache-item .cv{font-size:12px;color:var(--muted);margin:4px 0 12px;word-break:break-all}
.modal-mask{position:fixed;inset:0;background:rgba(33,31,27,.45);display:none;align-items:center;justify-content:center;z-index:999;padding:20px}
.modal-mask.show{display:flex}.modal{background:var(--card);border-radius:16px;width:min(520px,94vw);max-height:88vh;overflow:auto;box-shadow:0 20px 48px rgba(33,31,27,.2);padding:24px}
.modal h3{margin:0 0 16px;font-size:17px;font-weight:500}.modal label.fld{display:block;font-size:12px;color:var(--muted);margin:12px 0 4px}.modal .modal-foot{display:flex;justify-content:flex-end;gap:8px;margin-top:20px}
.seg{display:inline-flex;border:1px solid var(--line);border-radius:10px;overflow:hidden;background:var(--raised);flex-wrap:wrap;max-width:100%}
.seg button{border:0!important;background:transparent!important;padding:8px 16px;font-size:13px;color:var(--muted)!important;border-radius:0!important;box-shadow:none!important}
.seg button.active{background:var(--card)!important;color:var(--accent)!important;font-weight:500;box-shadow:0 0 0 1px var(--line)!important}
.del{color:var(--err);background:transparent;border:0;cursor:pointer;font-size:13px;padding:4px 6px}.del:hover{background:#f8e9e6!important;color:var(--err)!important}
.st{font-size:12px;white-space:nowrap}.st.ok{color:var(--ok)}.st.bad{color:var(--err)}.st.wait{color:var(--muted)}

/* 媒体库、优先级、日志与提示 */
.lib-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:12px}.lib{display:flex;align-items:center;gap:12px;background:var(--raised);border:1px solid var(--line);border-radius:10px;padding:12px}
.lib .ic{color:var(--muted);display:grid;place-items:center}.lib .t{font-weight:500;font-size:14px}.lib .c{font-size:12px;color:var(--muted);font-variant-numeric:tabular-nums}
.lib .pin{display:inline-flex;align-items:center;gap:4px;font-size:12px;color:var(--muted);cursor:pointer;white-space:nowrap;padding:4px 8px;border-radius:6px;border:1px solid var(--line);background:var(--card)}
.lib .pin input{margin:0;accent-color:var(--accent)}.lib:has(.pin input:checked){border-color:rgba(139,75,22,.3);background:var(--accent-soft)}
.prio-input{width:76px}.prio-track{height:4px;background:var(--raised);border-radius:2px;overflow:hidden;margin-top:4px}.prio-bar{height:4px;border-radius:2px;background:var(--accent);margin:0}
pre.log{max-height:240px;overflow:auto;background:#211f1b;color:#e9e4dc;border-radius:8px;padding:12px;font-size:11px;line-height:1.5;margin:8px 0 0;white-space:pre-wrap}
#toast{position:fixed;left:50%;bottom:28px;transform:translateX(-50%) translateY(8px);background:var(--text);color:var(--card);padding:12px 20px;border-radius:9px;font-size:13px;opacity:0;
  box-shadow:0 8px 24px rgba(33,31,27,.16);transition:opacity 200ms var(--ease),transform 200ms var(--ease);pointer-events:none;z-index:1000;max-width:90vw}
#toast.show{opacity:1;transform:translateX(-50%) translateY(0)}#toast.ok{background:var(--ok)}#toast.fail{background:var(--err)}
.bottom-nav,.more-menu,.mobile-brand{display:none}

/* 平板 */
@media(max-width:1180px){
  .capability{grid-template-columns:1fr}.capability-list{border-left:0;border-top:1px solid var(--line);padding-top:16px}
  .overview-grid{grid-template-columns:1fr}.side-stack{grid-template-columns:1fr 1fr;grid-template-rows:auto}.stat-grid{grid-template-columns:repeat(2,minmax(0,1fr))}
  .diagnostic{margin-bottom:0}.overview-grid{margin-bottom:24px}
}
@media(max-width:900px){.content{padding:28px 24px 40px}.topbar{padding:0 24px}.capability-list{grid-template-columns:repeat(2,minmax(0,1fr));gap:16px}.capability-item{border-right:0}.card-head{display:block}.card-actions{margin-top:12px;flex-wrap:wrap}.icon-action{white-space:nowrap}}

/* 手机：独立顶部栏、底部五入口与更多面板 */
@media(max-width:760px){
  .layout{display:block;min-height:100dvh}.sidebar{display:none}.main{width:100%;min-height:100dvh}
  .topbar{height:56px;padding:0 16px}.breadcrumb{display:none}.mobile-brand{display:flex}.local-label{font-size:12px}
  .content{max-width:100%;padding:20px 16px calc(88px + env(safe-area-inset-bottom,0px))}
  h2.page-title{font-size:28px}.page-head{margin-bottom:20px}.page-meta{display:none}.page-desc{margin-bottom:20px}
  .card{padding:20px;margin-bottom:20px;border-radius:14px}.card-title{font-size:16px}.card-head{display:block}.card-actions{margin-top:8px}
  .capability{gap:20px}.capability-list{grid-template-columns:repeat(2,minmax(0,1fr));gap:16px 8px}.capability-item{padding:4px 12px}.capability-item span{white-space:normal}
  .overview-grid{gap:20px;margin-bottom:20px}.side-stack{grid-template-columns:1fr;gap:20px}.diagnostic{padding:20px}
  .now-playing{padding:16px}.now-title{font-size:22px}.chain-step{font-size:11px}.live-label{display:flex;margin:4px 0 0}
  .activity-table th:nth-child(2),.activity-table td:nth-child(2){display:none}.activity-table .content-cell{max-width:128px}
  .diagnostic-foot{display:block}.diagnostic-foot span{display:block;margin-top:4px}
  .stat-grid{grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}.stat{padding:16px;min-height:116px}.stat .n{font-size:28px}.stat-meta{font-size:11px}
  .resource-grid{grid-template-columns:1fr;gap:12px}.resource-proc-row{grid-template-columns:minmax(0,1fr) 60px 76px}
  .lib-grid{grid-template-columns:1fr}.cache-grid{grid-template-columns:1fr}
  input[type=text],input[type=number],input[type=password],textarea,select{font-size:16px}input[type=text],input[type=password],textarea,select{min-height:44px}input[type=number]{min-height:40px}
  main button:not(.small){min-height:42px}main button.small{min-height:36px}.btn-row{gap:8px}
  .row>input[type=text],.row>input[type=password]{flex:1 1 100%!important;max-width:none!important;min-width:0!important}
  #addGrid{grid-template-columns:1fr!important;gap:12px!important}#srcFilter{margin-left:0!important;max-width:100%!important;width:100%!important;order:10;font-size:16px!important}
  #tmdbKey{min-width:0!important;flex:1 1 100%!important}#libManage{max-height:420px!important}#libManage>div{flex-wrap:wrap}
  .card>table,.card>.stack table{display:block;overflow-x:auto;max-width:100%;white-space:nowrap}
  .activity-table{display:table!important;white-space:nowrap}.activity-table th,.activity-table td{white-space:nowrap}
  .source-list-card table thead{display:none}.source-list-card table tbody{display:grid;gap:12px}
  .source-list-card table tbody tr[data-id]{display:grid;grid-template-columns:28px minmax(0,1fr) auto auto;gap:8px;padding:12px;border:1px solid var(--line);border-radius:12px;background:var(--card)}
  .source-list-card table tbody tr[data-id] td{display:block;padding:0;border:0;white-space:normal!important}
  .source-list-card table tbody tr[data-id] td:nth-child(1){grid-column:1;grid-row:1;padding-top:4px}
  .source-list-card table tbody tr[data-id] td:nth-child(2){grid-column:1/5;grid-row:2;display:flex;flex-wrap:wrap;gap:8px}
  .source-list-card table tbody tr[data-id] td:nth-child(3){grid-column:2;grid-row:1;min-width:0}
  .source-list-card table tbody tr[data-id] td:nth-child(4){grid-column:1/3;grid-row:3;align-self:center}
  .source-list-card table tbody tr[data-id] td:nth-child(5){grid-column:3/5;grid-row:1;justify-self:end}
  .source-list-card table tbody tr[data-id] td:nth-child(6){grid-column:3;grid-row:3;justify-self:end}
  .source-list-card table tbody tr[data-id] td:nth-child(7){grid-column:4;grid-row:3;justify-self:end}
  .source-list-card table tbody tr:not([data-id]){display:block;text-align:center;padding:12px}.source-list-card table tbody tr:not([data-id]) td{display:block;border:0}
  .source-list-card td:nth-child(2) label{margin-left:0!important;font-size:12px!important}.source-list-card td[data-st]::before{content:"状态：";color:var(--muted);margin-right:4px}
  .source-list-card .src-detail>summary{overflow-wrap:anywhere}.source-list-card .src-detail .src-detail-body{min-width:0;margin-left:0}
  .longbox{max-height:56vh}.longbox.collapsed{max-height:240px}.modal{padding:20px;max-height:86dvh}
  .seg{display:flex}.seg button{flex:1;padding:8px 12px}
    #toast{bottom:calc(84px + env(safe-area-inset-bottom,0px));font-size:12px}
  .bottom-nav{display:flex;position:fixed;left:0;right:0;bottom:0;z-index:45;height:calc(64px + env(safe-area-inset-bottom,0px));box-sizing:border-box;align-items:stretch;
    background:var(--card);border-top:1px solid var(--line);padding:0 4px env(safe-area-inset-bottom,0px)}
  .bottom-nav .nav-item{flex:1;min-width:0;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:4px;height:64px;text-align:center;padding:8px 2px;font-size:11px;border:0;border-radius:0;background:transparent;white-space:nowrap}
  .bottom-nav .nav-item svg.icon{width:19px;height:19px}.bottom-nav .nav-item.active{background:transparent;color:var(--accent);font-weight:500}
  .bottom-nav .nav-item.active::before{content:"";position:absolute;top:0;width:28px;height:2px;background:var(--accent);border-radius:0 0 2px 2px}
  .more-menu{position:fixed;left:12px;right:12px;bottom:calc(76px + env(safe-area-inset-bottom,0px));z-index:46;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px;padding:12px;
    background:var(--card);border:1px solid var(--line);border-radius:14px;box-shadow:0 16px 40px rgba(33,31,27,.16);max-height:64dvh;overflow-y:auto}
  .more-menu.show{display:grid}.more-menu .nav-item{min-height:44px;font-size:13px;border:1px solid var(--line);background:var(--raised);padding:12px}
}
@media(max-width:380px){.content{padding-left:12px;padding-right:12px}.card{padding:16px}.diagnostic{padding:16px}.stat-grid{grid-template-columns:1fr}.capability-list{grid-template-columns:1fr}.activity-table th:nth-child(5),.activity-table td:nth-child(5){display:none}.local-label{display:none}}
@media(prefers-reduced-motion:reduce){*,*::before,*::after{animation:none!important;transition:none!important;scroll-behavior:auto!important}}


















/* ===== 设计系统 v2 · 柔光玻璃（由 .uiux-build/fnadmin/apply.py 注入，勿手改此处） ===== */
/* Cormorant Garamond 拉丁子集（自托管并内联，无外链；覆盖 400-600 字重） */
@font-face{font-family:'Cormorant Garamond';font-style:normal;font-weight:400 600;font-display:swap;src:url(data:font/woff2;base64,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) format('woff2');}
/* ============================================================
   fnmedia-ext 管理台 · 设计系统 v2「柔光玻璃」
   令牌见 :root；此处为组件层细化（与 docs/DESIGN_SYSTEM.md 同步维护）
   方向：粉彩 + 鼠尾草绿 + 玫瑰金 · 宁静优雅 · 玻璃拟态
   ============================================================ */
/*@FONT@*/

/* ---------- 1. 环境光与纸感底色 ---------- */
html{background:#F6F1EA}
body{
  font-family:var(--sans);
  background:
    radial-gradient(1200px 720px at 6% -12%,rgba(232,196,184,.52),transparent 62%),
    radial-gradient(1040px 660px at 98% 2%,rgba(175,195,169,.42),transparent 64%),
    radial-gradient(900px 620px at 62% 112%,rgba(192,138,126,.18),transparent 60%),
    linear-gradient(152deg,#FBF5EF 0%,#F7F0E9 40%,#EFF3EA 100%);
  background-attachment:fixed;
  background-repeat:no-repeat;
}
::selection{background:rgba(175,195,169,.5);color:var(--text)}
*{scrollbar-width:thin;scrollbar-color:rgba(90,72,66,.22) transparent}
::-webkit-scrollbar{width:9px;height:9px}
::-webkit-scrollbar-thumb{background:rgba(90,72,66,.18);border-radius:9px;border:2px solid transparent;background-clip:content-box}
::-webkit-scrollbar-thumb:hover{background:rgba(90,72,66,.3);background-clip:content-box}
::-webkit-scrollbar-track{background:transparent}

/* ---------- 2. 外壳 ---------- */
.sidebar{
  background:var(--sidebar);
  -webkit-backdrop-filter:blur(26px) saturate(1.14);
  backdrop-filter:blur(26px) saturate(1.14);
  border-right:1px solid var(--glass-line);
  box-shadow:1px 0 0 rgba(90,72,66,.045);
}
.brand{padding-bottom:22px}
.brand-mark{
  border:1px solid rgba(87,114,91,.20);border-radius:12px;color:var(--accent-strong);
  background:linear-gradient(142deg,rgba(233,240,228,.96),rgba(245,228,225,.88));
  box-shadow:0 1px 0 rgba(255,255,255,.8) inset;
}
.brand-name{font-family:var(--serif);font-size:20px;font-weight:500;letter-spacing:.01em;line-height:1.1}
.brand-sub{margin-top:5px;font-size:11px;letter-spacing:.14em;color:var(--muted)}
.nav-group-label{font-size:11px;letter-spacing:.16em;padding-top:18px;padding-bottom:7px}
.nav-item{
  min-height:38px;border-radius:11px;font-size:13.5px;letter-spacing:.01em;
  transition:background-color .2s var(--ease),color .2s var(--ease),border-color .2s var(--ease),transform .2s var(--ease);
}
.nav-item:hover{background:rgba(255,255,255,.55);color:var(--text)}
.nav-item:hover svg.icon{color:var(--secondary)}
.nav-item.active{
  background:rgba(255,255,255,.78);border-color:rgba(255,255,255,.9);
  color:var(--accent-strong);font-weight:500;
  box-shadow:0 1px 0 rgba(255,255,255,.9) inset,0 8px 20px -16px rgba(90,72,66,.55);
}
.nav-item.active svg.icon{color:var(--accent)}
.sidebar-foot{border-top:1px solid var(--line);font-size:11.5px;letter-spacing:.02em}
.topbar{
  height:66px;background:rgba(252,247,242,.72);
  -webkit-backdrop-filter:blur(20px) saturate(1.1);
  backdrop-filter:blur(20px) saturate(1.1);
  border-bottom:1px solid var(--glass-line);
  box-shadow:0 1px 0 rgba(255,255,255,.5) inset;
}
.breadcrumb{font-size:12.5px;letter-spacing:.02em}
.breadcrumb strong{color:var(--text);font-weight:500}
.local-label{letter-spacing:.02em}
.content{max-width:1400px;padding:36px 38px 56px}

/* ---------- 3. 标题与数字（衬线展示） ---------- */
h2.page-title{
  font-family:var(--serif);font-weight:500;font-size:40px;line-height:1.14;letter-spacing:-.004em;
  font-feature-settings:"lnum" 1,"kern" 1;
}
.page-desc{margin:10px 0 30px;color:var(--secondary);font-size:14px;line-height:1.75;max-width:74ch}
.page-head{margin-bottom:30px}
.page-head .page-desc{margin-bottom:0}
.page-meta{font-size:11.5px;letter-spacing:.04em}
.card-title{font-family:var(--serif);font-size:19px;font-weight:500;line-height:1.35;letter-spacing:.005em}
.card-sub{font-size:12.5px;line-height:1.7;color:var(--muted)}
.eyebrow{font-size:11px;letter-spacing:.18em;color:var(--muted)}
.now-title{font-family:var(--serif);font-size:27px;font-weight:500;letter-spacing:.004em;line-height:1.25}
.now-label{color:var(--rose-deep);font-size:11.5px;letter-spacing:.1em}
.modal h3{font-family:var(--serif);font-size:20px;font-weight:500}
.stat .n{font-family:var(--serif);font-size:44px;font-weight:500;line-height:1;letter-spacing:-.01em;font-feature-settings:"lnum" 1,"tnum" 1}
.stat-label{font-size:12.5px;letter-spacing:.03em}
.stat-meta{font-size:11.5px;line-height:1.6}
.response strong{font-family:var(--serif);font-size:32px;font-weight:500;font-feature-settings:"lnum" 1,"tnum" 1}
.capability h2{font-family:var(--serif);font-size:27px;font-weight:500;letter-spacing:.004em;line-height:1.25}
.capability p{line-height:1.75}
.capability-item strong{font-family:var(--serif);font-size:15.5px;font-weight:500;letter-spacing:.01em}
.capability-item span{letter-spacing:.02em}

/* ---------- 4. 卡片：玻璃表面 ---------- */
.card{
  background:var(--glass);
  -webkit-backdrop-filter:blur(22px) saturate(1.08);
  backdrop-filter:blur(22px) saturate(1.08);
  border:1px solid var(--glass-line);
  border-radius:var(--radius);
  box-shadow:var(--shadow),0 1px 0 rgba(255,255,255,.75) inset;
  transition:transform .4s var(--ease),box-shadow .4s var(--ease),border-color .3s var(--ease);
}
@media(hover:hover){
  .card:hover{transform:translate3d(0,-2px,0);box-shadow:var(--shadow-hover),0 1px 0 rgba(255,255,255,.8) inset;border-color:rgba(255,255,255,.85)}
}
.capability{
  background:linear-gradient(140deg,rgba(255,255,255,.72),rgba(246,240,233,.58) 55%,rgba(233,240,228,.5));
}
.capability-list{border-left:1px solid var(--line)}
.capability-item strong{color:var(--text)}
.now-playing{
  border:1px solid rgba(183,110,121,.22);
  background:linear-gradient(135deg,rgba(245,228,225,.72),rgba(233,240,228,.62));
  border-radius:14px;
  box-shadow:0 1px 0 rgba(255,255,255,.7) inset;
}
.chain-dot{border-color:rgba(255,255,255,.92);background:#C6BBB2;box-shadow:0 0 0 1px rgba(90,72,66,.10)}
.chain-step.done .chain-dot{background:var(--accent)}
.chain-step.current{color:var(--rose-deep)}
.chain-step.current .chain-dot{background:var(--rose);box-shadow:0 0 0 1px rgba(183,110,121,.28)}
.chain-step::before{background:rgba(90,72,66,.13)}
.origin-mark{background:var(--accent)}
.origin-mark.hollow{border-color:rgba(87,114,91,.55)}
.origin-mark.neutral{background:#BFB3A9}
.device-icon{background:rgba(233,240,228,.8);color:var(--accent-strong);border:1px solid rgba(87,114,91,.12)}
.stat{background:var(--glass)}
.stat .n{color:var(--text)}

/* ---------- 5. 按钮 / 输入 / 分段控件 ---------- */
.btn,.btn,main button,.main button,.modal button,label.btn,label.btn-sm{
  border-radius:11px;
  background:rgba(255,255,255,.68);
  border-color:var(--border);
  color:var(--secondary);
  box-shadow:0 1px 0 rgba(255,255,255,.8) inset,0 1px 2px rgba(90,72,66,.04);
  transition:background-color .2s var(--ease),border-color .2s var(--ease),color .2s var(--ease),transform .16s var(--ease),box-shadow .2s var(--ease);
}
main button:hover,.main button:hover,.modal button:hover,.btn:hover,label.btn:hover,label.btn-sm:hover{
  background:rgba(255,255,255,.94);border-color:rgba(90,72,66,.22);color:var(--text);
}
main button:active,.main button:active,.modal button:active,.btn:active{transform:scale(.985)}
.btn.primary,button.primary{
  background:linear-gradient(142deg,#5F7A63,#4E6A52);border-color:rgba(60,84,64,.55);color:#fff;
  box-shadow:0 1px 0 rgba(255,255,255,.18) inset,0 10px 22px -16px rgba(60,84,64,.9);
}
.btn.primary:hover,button.primary:hover{background:linear-gradient(142deg,#55704F,#445E49);border-color:rgba(50,72,54,.6);color:#fff}
.btn.success,button.success{background:var(--ok);border-color:rgba(60,100,72,.5);color:#fff}
.btn.success:hover,button.success:hover{background:#456D50;border-color:#456D50;color:#fff}
.btn.danger,button.danger{background:rgba(255,255,255,.66);border-color:rgba(158,70,70,.32);color:var(--err)}
.btn.danger:hover,button.danger:hover{background:rgba(245,228,225,.85);border-color:rgba(158,70,70,.5);color:var(--err)}
.btn.warn,button.warn{background:rgba(255,255,255,.66);border-color:rgba(142,106,46,.32);color:var(--warn)}
.btn.warn:hover,button.warn:hover{background:rgba(247,238,222,.9);border-color:rgba(142,106,46,.5);color:var(--warn)}
.btn.ghost,button.ghost{box-shadow:none;background:transparent;border-color:transparent;color:var(--muted)}
.btn.ghost:hover,button.ghost:hover{background:rgba(255,255,255,.6);border-color:var(--line);color:var(--text)}
.btn:disabled,button:disabled{background:rgba(246,241,235,.7);border-color:var(--line);color:var(--muted);box-shadow:none}
.btn.small,label.btn-sm{border-radius:9px}
input[type=text],input[type=number],input[type=password],textarea,select{
  border-radius:11px;border-color:var(--border);
  background:rgba(255,255,255,.74);
  box-shadow:0 1px 0 rgba(255,255,255,.7) inset;
  transition:border-color .2s var(--ease),box-shadow .2s var(--ease),background-color .2s var(--ease);
}
input[type=text]:hover,input[type=number]:hover,input[type=password]:hover,textarea:hover,select:hover{border-color:rgba(90,72,66,.30);background:rgba(255,255,255,.86)}
input[type=text]:focus,input[type=number]:focus,input[type=password]:focus,textarea:focus,select:focus{
  border-color:rgba(87,114,91,.55);box-shadow:0 0 0 3px rgba(87,114,91,.16);background:#fff;
}
button:focus-visible,a:focus-visible,input:focus-visible,textarea:focus-visible,select:focus-visible,summary:focus-visible{
  outline:2px solid rgba(87,114,91,.5);outline-offset:2px;
}
.seg{background:rgba(255,255,255,.5);border-radius:12px;border-color:var(--line)}
.seg button{border-radius:0!important;letter-spacing:.02em}
.seg button.active{background:#fff!important;color:var(--accent-strong)!important;box-shadow:0 0 0 1px rgba(255,255,255,.9),0 6px 14px -12px rgba(90,72,66,.6)!important}

/* ---------- 6. 徽标 / 状态 / 表格 ---------- */
.badge{background:rgba(183,110,121,.13);color:var(--rose-deep);border:1px solid rgba(183,110,121,.16);border-radius:7px}
.pill{border-radius:7px;letter-spacing:.02em}
.pill.on{color:#3F6A4C;background:rgba(79,125,91,.11);border-color:rgba(79,125,91,.22)}
.pill.off{color:var(--muted);background:rgba(246,241,235,.8);border-color:var(--line)}
.pill.warn{color:var(--warn);background:rgba(142,106,46,.10);border-color:rgba(142,106,46,.22)}
.tag{background:rgba(255,255,255,.6);border-color:var(--line);border-radius:6px;letter-spacing:.02em}
.tag.amber,.tag.warn{color:var(--warn);background:rgba(142,106,46,.10)}
.tag.off{color:var(--muted);background:rgba(246,241,235,.8)}
.chip{background:rgba(255,255,255,.6);border-radius:8px}
.dot::before{box-shadow:0 0 0 3px rgba(90,72,66,.06)}
.dot.ok::before{box-shadow:0 0 0 3px rgba(79,125,91,.14)}
.dot.bad::before{box-shadow:0 0 0 3px rgba(158,70,70,.14)}
.dot.wait::before{box-shadow:0 0 0 3px rgba(142,106,46,.14)}
.live-label{color:var(--ok);font-size:11.5px;letter-spacing:.06em}
th{font-size:11.5px;letter-spacing:.05em;font-weight:400}
th,td{padding:12px 10px}
tbody tr:hover{background:rgba(255,255,255,.55)}
tbody tr{transition:background-color .18s var(--ease)}
.activity-table th{letter-spacing:.05em}
.activity-table td{color:var(--secondary)}
.meta,.sm,.hint{letter-spacing:.01em}

/* ---------- 7. 折叠块 / 列表 / 日志 ---------- */
.subgrp{background:rgba(255,255,255,.42);border-color:var(--line);border-radius:12px}
details.subgrp>summary{border-radius:11px}
details.subgrp[open]>summary{background:rgba(233,240,228,.5);border-bottom-color:var(--line)}
.linegrp{background:rgba(255,255,255,.5);border-radius:10px;border-color:var(--line)}
.src-detail .src-detail-body{background:rgba(250,245,239,.75);border-color:var(--line);border-radius:10px}
.longbox{background:rgba(255,255,255,.42);border-color:var(--line);border-radius:12px}
.cache-item{background:rgba(255,255,255,.5);border-color:var(--line);border-radius:12px}
.lib{background:rgba(255,255,255,.55);border-color:var(--line);border-radius:12px}
.lib:has(.pin input:checked){border-color:rgba(87,114,91,.3);background:rgba(233,240,228,.66)}
.lib .pin{background:rgba(255,255,255,.7);border-color:var(--line);border-radius:8px}
.diag{background:rgba(255,255,255,.55);border-color:var(--line);border-radius:11px}
.live-dev{background:rgba(250,245,239,.66);border-color:var(--line);border-radius:11px}
.prio-track{background:rgba(90,72,66,.12)}
.prio-bar{background:linear-gradient(90deg,#7FA07F,var(--accent))}
.collapse-bar{border-top-color:rgba(90,72,66,.14)}
pre.log{background:#2B2724;color:#EDE4DA;border-radius:11px;box-shadow:0 12px 26px -22px rgba(43,39,36,.9) inset}
.src-opts label{letter-spacing:.01em}
.subgrp-t{font-size:12.5px;letter-spacing:.02em;color:var(--secondary)}

/* ---------- 8. 浮层：弹窗 / 提示 / 移动菜单 ---------- */
.modal-mask{background:rgba(43,39,36,.36);-webkit-backdrop-filter:blur(5px);backdrop-filter:blur(5px)}
.modal-mask.show{animation:maskIn .22s var(--ease) both}
.modal{
  background:var(--glass-strong);
  -webkit-backdrop-filter:blur(30px) saturate(1.15);
  backdrop-filter:blur(30px) saturate(1.15);
  border:1px solid rgba(255,255,255,.85);
  border-radius:22px;
  box-shadow:0 44px 90px -46px rgba(43,39,36,.55),0 1px 0 rgba(255,255,255,.9) inset;
  animation:modalIn .34s cubic-bezier(.34,1.2,.64,1) both;
}
@keyframes maskIn{from{opacity:0}to{opacity:1}}
@keyframes modalIn{from{opacity:0;transform:translate3d(0,10px,0) scale(.975)}to{opacity:1;transform:none}}
#toast{
  background:rgba(43,39,36,.94);color:#F6EFE7;border-radius:12px;font-size:12.5px;letter-spacing:.01em;
  -webkit-backdrop-filter:blur(12px);backdrop-filter:blur(12px);
  box-shadow:0 22px 44px -26px rgba(43,39,36,.8),0 1px 0 rgba(255,255,255,.12) inset;
  transition:opacity .24s var(--ease),transform .3s cubic-bezier(.34,1.3,.64,1);
}
#toast.ok{background:rgba(63,106,76,.96)}
#toast.fail{background:rgba(158,70,70,.96)}
.more-menu{
  background:var(--glass-strong);
  -webkit-backdrop-filter:blur(26px) saturate(1.12);
  backdrop-filter:blur(26px) saturate(1.12);
  border:1px solid rgba(255,255,255,.85);
  box-shadow:0 26px 56px -30px rgba(43,39,36,.55);
}
.bottom-nav{
  background:rgba(252,247,242,.88);
  -webkit-backdrop-filter:blur(22px) saturate(1.12);
  backdrop-filter:blur(22px) saturate(1.12);
  border-top:1px solid var(--glass-line);
}
.bottom-nav .nav-item.active::before{background:var(--rose);border-radius:0 0 3px 3px;width:22px}

/* ---------- 9. 动效：克制的层次出现 ---------- */
.page.active{animation:none}
.page.active > .page-head,
.page.active > .card,
.page.active > .overview-grid,
.page.active > .stat-grid,
.page.active > h2.page-title{
  animation:riseIn .52s var(--ease) both;
}
.page.active > :nth-child(1){animation-delay:0ms}
.page.active > :nth-child(2){animation-delay:45ms}
.page.active > :nth-child(3){animation-delay:90ms}
.page.active > :nth-child(4){animation-delay:130ms}
.page.active > :nth-child(5){animation-delay:165ms}
.page.active > :nth-child(6){animation-delay:195ms}
.page.active > :nth-child(7){animation-delay:220ms}
.page.active > :nth-child(n+8){animation-delay:240ms}
@keyframes riseIn{from{opacity:0;transform:translate3d(0,12px,0)}to{opacity:1;transform:none}}
.card-title svg.icon,.icon-action svg.icon{transition:transform .25s var(--ease),color .2s var(--ease)}
.icon-action:hover svg.icon{transform:translateY(-1px)}
.device-icon{transition:transform .3s var(--ease)}
.card:hover .device-icon{transform:translate3d(0,-1px,0) scale(1.03)}
@keyframes pulseSoft{0%,100%{opacity:1}50%{opacity:.55}}

/* ---------- 10. 响应式细化 ---------- */
@media(max-width:1180px){
  .content{padding:32px 30px 52px}
  .capability-list{border-left:0;border-top:1px solid var(--line)}
}
@media(max-width:900px){
  .content{padding:28px 24px 46px}
  .topbar{padding:0 24px}
  h2.page-title{font-size:34px}
}
@media(max-width:760px){
  html,body{background-attachment:scroll}
  .topbar{height:58px;background:rgba(252,247,242,.82)}
  .content{padding:22px 16px calc(92px + env(safe-area-inset-bottom,0px))}
  h2.page-title{font-size:30px;line-height:1.18}
  .page-desc{margin-bottom:22px;font-size:13px;line-height:1.7}
  .card{border-radius:16px;padding:18px;margin-bottom:18px}
  .card-title{font-size:17.5px}
  .stat .n{font-size:36px}
  .stat{padding:16px;border-radius:14px}
  .modal{border-radius:20px;padding:20px}
  .now-title{font-size:23px}
  #toast{border-radius:11px}
  .nav-item{min-height:44px}
}
@media(prefers-reduced-motion:reduce){
  .page.active > *,.modal,.modal-mask.show{animation:none!important}
  .card,.card:hover{transition:none!important;transform:none!important}
  .dot.ok::before{animation:none!important}
}

/* ============================================================
   11. 深色主题「夜色放映」·[data-theme="dark"]
   暖墨底 + 玫瑰金高光，夜间低眩光；正文对比≥7:1
   ============================================================ */
html[data-theme="dark"]{
  color-scheme:dark;
  --bg:#1A1716;--bg-2:#151313;
  --sidebar:rgba(30,26,25,.55);
  --card:rgba(50,44,42,.72);
  --raised:rgba(255,255,255,.055);
  --text:#EFE7DF;--secondary:#C9BEB5;--muted:#A39890;
  --line:rgba(255,255,255,.10);--border:rgba(255,255,255,.155);
  --accent:#A6C3A3;--accent-strong:#B7D0B3;--accent-soft:rgba(166,195,163,.14);
  --rose:#D79AA2;--rose-deep:#E7B4BA;--rose-soft:rgba(215,154,162,.14);--gold:#D0A095;
  --ok:#8CBE95;--warn:#D9B273;--err:#E49393;
  --shadow:0 1px 0 rgba(255,255,255,.04) inset,0 26px 56px -34px rgba(0,0,0,.85);
  --shadow-hover:0 1px 0 rgba(255,255,255,.06) inset,0 34px 66px -34px rgba(0,0,0,.9);
  --glass:rgba(50,44,42,.72);
  --glass-strong:rgba(48,42,40,.92);
  --glass-line:rgba(255,255,255,.10);
}
html[data-theme="dark"] body{
  background:
    radial-gradient(1200px 720px at 6% -12%,rgba(183,110,121,.20),transparent 62%),
    radial-gradient(1040px 660px at 98% 2%,rgba(140,172,140,.14),transparent 64%),
    radial-gradient(900px 620px at 60% 112%,rgba(192,138,126,.12),transparent 62%),
    linear-gradient(158deg,#1C1817 0%,#171515 46%,#141615 100%);
}
html[data-theme="dark"] ::selection{background:rgba(166,195,163,.28);color:#fff}
html[data-theme="dark"] .card{
  box-shadow:var(--shadow);
  border-color:rgba(255,255,255,.10);
}
html[data-theme="dark"] .card:hover{border-color:rgba(255,255,255,.16)}
html[data-theme="dark"] .topbar{background:rgba(24,21,20,.74);box-shadow:0 1px 0 rgba(255,255,255,.05) inset}
html[data-theme="dark"] .sidebar{background:var(--sidebar)}
html[data-theme="dark"] .brand-mark{
  background:linear-gradient(142deg,rgba(166,195,163,.16),rgba(215,154,162,.14));
  border-color:rgba(255,255,255,.14);
  box-shadow:0 1px 0 rgba(255,255,255,.06) inset;
}
html[data-theme="dark"] .nav-item:hover{background:rgba(255,255,255,.06);color:var(--text)}
html[data-theme="dark"] .nav-item.active{
  background:rgba(255,255,255,.09);border-color:rgba(255,255,255,.14);
  box-shadow:0 1px 0 rgba(255,255,255,.05) inset;
}
html[data-theme="dark"] .capability{
  background:linear-gradient(140deg,rgba(46,41,39,.8),rgba(38,34,33,.6) 55%,rgba(46,54,46,.5));
}
html[data-theme="dark"] .now-playing{
  border-color:rgba(215,154,162,.22);
  background:linear-gradient(135deg,rgba(74,48,50,.55),rgba(40,52,42,.5));
}
html[data-theme="dark"] .chain-dot{border-color:rgba(255,255,255,.18);background:#5B524C;box-shadow:0 0 0 1px rgba(0,0,0,.5)}
html[data-theme="dark"] .chain-step.done .chain-dot{background:var(--accent)}
html[data-theme="dark"] .chain-step.current .chain-dot{background:var(--rose)}
html[data-theme="dark"] .chain-step::before{background:rgba(255,255,255,.12)}
html[data-theme="dark"] .device-icon{background:rgba(166,195,163,.12);border-color:rgba(255,255,255,.08)}
html[data-theme="dark"] .origin-mark.neutral{background:#8A7F76}
html[data-theme="dark"] main button,html[data-theme="dark"] .main button,html[data-theme="dark"] .modal button,
html[data-theme="dark"] .btn,html[data-theme="dark"] label.btn,html[data-theme="dark"] label.btn-sm{
  background:rgba(255,255,255,.07);border-color:var(--border);color:var(--secondary);
  box-shadow:0 1px 0 rgba(255,255,255,.05) inset;
}
html[data-theme="dark"] main button:hover,html[data-theme="dark"] .main button:hover,html[data-theme="dark"] .modal button:hover,
html[data-theme="dark"] .btn:hover,html[data-theme="dark"] label.btn:hover{
  background:rgba(255,255,255,.12);border-color:rgba(255,255,255,.22);color:var(--text);
}
html[data-theme="dark"] .btn.primary,html[data-theme="dark"] button.primary{
  background:linear-gradient(142deg,#8FB58C,#7AA077);border-color:rgba(160,196,157,.5);color:#17201A;
  box-shadow:0 1px 0 rgba(255,255,255,.25) inset,0 12px 26px -18px rgba(0,0,0,.9);
}
html[data-theme="dark"] .btn.primary:hover,html[data-theme="dark"] button.primary:hover{background:linear-gradient(142deg,#9CC199,#86AC83);color:#16201A}
html[data-theme="dark"] .btn.success,html[data-theme="dark"] button.success{background:#6F9B78;border-color:rgba(160,196,157,.4);color:#101A13}
html[data-theme="dark"] .btn.success:hover,html[data-theme="dark"] button.success:hover{background:#7CAA85;border-color:rgba(160,196,157,.5);color:#101A13}
html[data-theme="dark"] .btn.danger,html[data-theme="dark"] button.danger{background:rgba(228,147,147,.10);border-color:rgba(228,147,147,.3);color:var(--err)}
html[data-theme="dark"] .btn.danger:hover,html[data-theme="dark"] button.danger:hover{background:rgba(228,147,147,.18);border-color:rgba(228,147,147,.45);color:#F3B4B4}
html[data-theme="dark"] .btn.warn:hover,html[data-theme="dark"] button.warn:hover{background:rgba(217,178,115,.18);border-color:rgba(217,178,115,.45);color:#EBC98F}
html[data-theme="dark"] .del:hover{background:rgba(228,147,147,.14);color:#F3B4B4}
html[data-theme="dark"] .pill.warn{background:rgba(217,178,115,.13);border-color:rgba(217,178,115,.28);color:var(--warn)}
html[data-theme="dark"] .tag.off{background:rgba(255,255,255,.05);color:var(--muted)}
html[data-theme="dark"] .st.ok,html[data-theme="dark"] .st.bad,html[data-theme="dark"] .st.wait{background:rgba(255,255,255,.05)}
html[data-theme="dark"] .btn.warn,html[data-theme="dark"] button.warn{background:rgba(217,178,115,.10);border-color:rgba(217,178,115,.3);color:var(--warn)}
html[data-theme="dark"] .btn.ghost,html[data-theme="dark"] button.ghost{background:transparent;color:var(--muted)}
html[data-theme="dark"] .btn.ghost:hover,html[data-theme="dark"] button.ghost:hover{background:rgba(255,255,255,.08);color:var(--text)}
html[data-theme="dark"] input[type=text],html[data-theme="dark"] input[type=number],html[data-theme="dark"] input[type=password],
html[data-theme="dark"] textarea,html[data-theme="dark"] select{
  background:rgba(255,255,255,.06);border-color:var(--border);color:var(--text);box-shadow:none;
}
html[data-theme="dark"] input[type=text]:hover,html[data-theme="dark"] input[type=number]:hover,html[data-theme="dark"] input[type=password]:hover,
html[data-theme="dark"] textarea:hover,html[data-theme="dark"] select:hover{background:rgba(255,255,255,.09);border-color:rgba(255,255,255,.22)}
html[data-theme="dark"] input[type=text]:focus,html[data-theme="dark"] input[type=number]:focus,html[data-theme="dark"] input[type=password]:focus,
html[data-theme="dark"] textarea:focus,html[data-theme="dark"] select:focus{
  border-color:rgba(166,195,163,.6);box-shadow:0 0 0 3px rgba(166,195,163,.16);background:rgba(255,255,255,.09);
}
html[data-theme="dark"] input:disabled,html[data-theme="dark"] textarea:disabled,html[data-theme="dark"] select:disabled{background:rgba(255,255,255,.03);color:var(--muted)}
html[data-theme="dark"] .seg{background:rgba(255,255,255,.05)}
html[data-theme="dark"] .seg button.active{background:rgba(255,255,255,.12)!important;color:var(--accent-strong)!important;box-shadow:0 0 0 1px rgba(255,255,255,.14)!important}
html[data-theme="dark"] .badge{background:rgba(215,154,162,.16);color:var(--rose-deep);border-color:rgba(215,154,162,.2)}
html[data-theme="dark"] .pill.on{color:var(--ok);background:rgba(140,190,149,.12);border-color:rgba(140,190,149,.24)}
html[data-theme="dark"] .pill.off{color:var(--muted);background:rgba(255,255,255,.05);border-color:var(--line)}
html[data-theme="dark"] .tag{background:rgba(255,255,255,.06);border-color:var(--line);color:var(--secondary)}
html[data-theme="dark"] .tag.amber,html[data-theme="dark"] .tag.warn{background:rgba(217,178,115,.12);color:var(--warn)}
html[data-theme="dark"] .chip{background:rgba(255,255,255,.06)}
html[data-theme="dark"] tbody tr:hover{background:rgba(255,255,255,.045)}
html[data-theme="dark"] th{border-bottom-color:var(--line)}
html[data-theme="dark"] .subgrp{background:rgba(255,255,255,.04)}
html[data-theme="dark"] details.subgrp[open]>summary{background:rgba(166,195,163,.10)}
html[data-theme="dark"] .linegrp,html[data-theme="dark"] .src-detail .src-detail-body,
html[data-theme="dark"] .longbox,html[data-theme="dark"] .cache-item,html[data-theme="dark"] .lib,
html[data-theme="dark"] .diag,html[data-theme="dark"] .live-dev{background:rgba(255,255,255,.045);border-color:var(--line)}
html[data-theme="dark"] .lib:has(.pin input:checked){background:rgba(166,195,163,.12);border-color:rgba(166,195,163,.3)}
html[data-theme="dark"] .lib .pin{background:rgba(255,255,255,.07);border-color:var(--line)}
html[data-theme="dark"] .prio-track{background:rgba(255,255,255,.09)}
html[data-theme="dark"] pre.log{background:#0E0C0C;color:#DCD2C8;box-shadow:0 0 0 1px rgba(255,255,255,.06)}
html[data-theme="dark"] .modal-mask{background:rgba(8,7,7,.55)}
html[data-theme="dark"] .modal{background:var(--glass-strong);border-color:rgba(255,255,255,.14);box-shadow:0 50px 100px -40px rgba(0,0,0,.95),0 1px 0 rgba(255,255,255,.07) inset}
html[data-theme="dark"] #toast{background:rgba(238,231,223,.96);color:#231F1D;box-shadow:0 22px 44px -26px rgba(0,0,0,.9)}
html[data-theme="dark"] #toast.ok{background:rgba(140,190,149,.96);color:#101A13}
html[data-theme="dark"] #toast.fail{background:rgba(228,147,147,.96);color:#231414}
html[data-theme="dark"] .more-menu{background:var(--glass-strong);border-color:rgba(255,255,255,.14)}
html[data-theme="dark"] .bottom-nav{background:rgba(26,23,22,.92);border-top-color:rgba(255,255,255,.10)}
html[data-theme="dark"] .bottom-nav .nav-item{border-color:var(--line);background:rgba(255,255,255,.05)}
html[data-theme="dark"] svg.icon{stroke-width:1.6}

/* ---------- 12. 外观切换（顶栏） ---------- */
.theme-wrap{position:relative;display:flex;align-items:center;margin-left:auto}
.theme-btn{
  width:34px;height:34px;padding:0;border-radius:11px;display:grid;place-items:center;cursor:pointer;
  background:rgba(255,255,255,.6);border:1px solid var(--border);color:var(--secondary);
  box-shadow:0 1px 0 rgba(255,255,255,.8) inset;
  transition:background-color .2s var(--ease),color .2s var(--ease),border-color .2s var(--ease),transform .2s var(--ease);
}
.theme-btn svg.icon{width:17px;height:17px;stroke-width:1.6}
.theme-btn:hover{background:rgba(255,255,255,.92);color:var(--text);border-color:rgba(90,72,66,.24)}
.theme-btn:active{transform:scale(.96)}
html[data-theme="dark"] .theme-btn{background:rgba(255,255,255,.08);border-color:var(--border);color:var(--secondary);box-shadow:0 1px 0 rgba(255,255,255,.05) inset}
html[data-theme="dark"] .theme-btn:hover{background:rgba(255,255,255,.14);color:var(--text)}
.theme-menu{
  position:absolute;top:calc(100% + 8px);right:0;z-index:70;min-width:156px;padding:6px;
  display:none;flex-direction:column;gap:2px;border-radius:14px;
  background:var(--glass-strong);
  -webkit-backdrop-filter:blur(24px) saturate(1.15);
  backdrop-filter:blur(24px) saturate(1.15);
  border:1px solid rgba(255,255,255,.85);
  box-shadow:0 26px 56px -28px rgba(43,39,36,.5);
  animation:menuIn .2s var(--ease) both;
}
.theme-menu.show{display:flex}
html[data-theme="dark"] .theme-menu{border-color:rgba(255,255,255,.14);box-shadow:0 30px 60px -28px rgba(0,0,0,.9)}
@keyframes menuIn{from{opacity:0;transform:translate3d(0,-4px,0)}to{opacity:1;transform:none}}
.theme-menu button{
  display:flex;align-items:center;gap:9px;width:100%;padding:8px 10px;min-height:34px;text-align:left;
  border:0;border-radius:9px;background:transparent;color:var(--secondary);font-size:13px;cursor:pointer;
  box-shadow:none!important;justify-content:flex-start;
}
.theme-menu button:hover{background:rgba(255,255,255,.66);color:var(--text)}
html[data-theme="dark"] .theme-menu button:hover{background:rgba(255,255,255,.10)}
.theme-menu button[aria-checked="true"]{color:var(--accent-strong);font-weight:500}
.theme-btn .ico{display:none}
.theme-btn .ico-auto{display:block}
html[data-theme-mode="auto"] .theme-btn .ico{display:none}
html[data-theme-mode="auto"] .theme-btn .ico-auto{display:block}
html[data-theme-mode="light"] .theme-btn .ico{display:none}
html[data-theme-mode="light"] .theme-btn .ico-light{display:block}
html[data-theme-mode="dark"] .theme-btn .ico{display:none}
html[data-theme-mode="dark"] .theme-btn .ico-dark{display:block}
.local-label{margin-left:14px}
.theme-wrap{margin-left:auto}
.theme-menu button svg.icon{width:15px;height:15px;stroke-width:1.6;color:var(--muted)}
.theme-menu button[aria-checked="true"] svg.icon{color:var(--accent)}
.theme-menu button[aria-checked="true"]::after{content:"✓";margin-left:auto;font-size:12px;color:var(--accent-strong)}
@media(max-width:760px){
  .theme-btn{width:32px;height:32px;border-radius:10px}
}

/* ---------- 13. 对比度修正（实测阈值 4.5:1，11–12px 小字） ---------- */
.badge{color:#8A4F58}
.tag.amber,.tag.warn{color:#7A5A24}
.pill.on{color:#3F6A4B}
.st.ok{color:#3F6A4B}
.st.warn{color:#7A5A24}
.st.bad{color:#944040}
.tag.off{color:var(--muted)}
html[data-theme="dark"] .badge{color:var(--rose-deep)}
html[data-theme="dark"] .tag.amber,html[data-theme="dark"] .tag.warn{color:#E3BE84}
html[data-theme="dark"] .pill.on,html[data-theme="dark"] .st.ok{color:#9FCDA8}
html[data-theme="dark"] .st.warn{color:#E3BE84}
html[data-theme="dark"] .st.bad{color:#EFA3A3}

/* ===== 设计系统 v2 结束 ===== */
/* ===== 设计系统 v3 · 光的呼吸（由 .uiux-build/fnadmin/apply_v3.py 注入，勿手改此处） ===== */
/* ---------- 0. 基础微调 ---------- */
/* 中文两字列（如「启用」）不再被 42px 列宽挤成两行 */
th{white-space:nowrap}

/* ---------- 1. 导航：一束光随当前页滑动 ---------- */
#nav{position:relative}
.nav-ind{
  position:absolute;left:0;right:4px;top:0;height:38px;border-radius:11px;pointer-events:none;z-index:0;opacity:0;
  background:rgba(255,255,255,.80);
  border:1px solid rgba(255,255,255,.92);
  box-shadow:0 1px 0 rgba(255,255,255,.95) inset,0 10px 22px -18px rgba(90,72,66,.62);
  transition:transform .44s cubic-bezier(.34,1.16,.64,1),height .44s cubic-bezier(.34,1.16,.64,1),opacity .32s var(--ease);
}
.nav-ind.on{opacity:1}
#nav .nav-item{z-index:1;background:transparent!important;border-color:transparent!important;box-shadow:none!important}
#nav .nav-item:hover{background:rgba(255,255,255,.44)!important}
#nav .nav-item.active{background:transparent!important;border-color:transparent!important;box-shadow:none!important;color:var(--accent-strong)}
html[data-theme="dark"] .nav-ind{
  background:rgba(255,255,255,.095);border-color:rgba(255,255,255,.14);
  box-shadow:0 1px 0 rgba(255,255,255,.05) inset,0 12px 26px -18px rgba(0,0,0,.95);
}
html[data-theme="dark"] #nav .nav-item:hover{background:rgba(255,255,255,.055)!important}

/* ---------- 2. 顶栏：滚动进度 + 请求进行中的流光 ---------- */
/* .topbar 本身已是 position:sticky（同时构成绝对定位的包含块），此处不要覆盖它 */
.topbar-progress{
  position:absolute;left:0;bottom:-1px;height:2px;width:calc(var(--sp,0) * 100%);pointer-events:none;z-index:2;
  border-radius:0 2px 2px 0;
  background:linear-gradient(90deg,rgba(87,114,91,.55),rgba(87,114,91,.9) 46%,rgba(183,110,121,.9));
  transition:width .12s linear,opacity .3s var(--ease);
}
.topbar.scrolled .topbar-progress{opacity:1}
.topbar.scrolled{box-shadow:0 1px 0 rgba(255,255,255,.5) inset,0 16px 30px -26px rgba(43,39,36,.55)}
html.is-loading .topbar-progress{
  width:100%;opacity:1;
  background:linear-gradient(90deg,transparent,rgba(87,114,91,.75) 32%,rgba(183,110,121,.92) 54%,transparent);
  background-size:240% 100%;
  animation:sweepLight 1.15s linear infinite;
  transition:none;
}
@keyframes sweepLight{from{background-position:130% 0}to{background-position:-130% 0}}

/* ---------- 3. 卡片聚光：指针处浮起一层柔光 ---------- */
@media (hover:hover) and (pointer:fine){
  .card{position:relative;z-index:0}
  .card::after{
    content:"";position:absolute;inset:0;border-radius:inherit;pointer-events:none;z-index:-1;opacity:0;
    background:radial-gradient(320px 320px at var(--mx,50%) var(--my,0%),rgba(255,255,255,.66),rgba(255,255,255,0) 66%);
    transition:opacity .45s var(--ease);
  }
  .card:hover::after{opacity:1}
  html[data-theme="dark"] .card::after{
    background:radial-gradient(300px 300px at var(--mx,50%) var(--my,0%),rgba(255,255,255,.075),rgba(255,255,255,0) 64%);
  }
}

/* ---------- 4. 表格：数据到位时逐行浮现（只动透明度，避免轮询闪烁） ---------- */
@keyframes rowWave{from{opacity:0}to{opacity:1}}
table.rows-in tbody tr{animation:rowWave .46s var(--ease) both}
table.rows-in tbody tr:nth-child(2){animation-delay:.028s}
table.rows-in tbody tr:nth-child(3){animation-delay:.056s}
table.rows-in tbody tr:nth-child(4){animation-delay:.084s}
table.rows-in tbody tr:nth-child(5){animation-delay:.112s}
table.rows-in tbody tr:nth-child(6){animation-delay:.14s}
table.rows-in tbody tr:nth-child(7){animation-delay:.168s}
table.rows-in tbody tr:nth-child(8){animation-delay:.196s}
table.rows-in tbody tr:nth-child(n+9){animation-delay:.22s}

/* 行动作按钮：平时收敛，指针进入行内再显形，减少表格噪点 */
@media (hover:hover) and (pointer:fine){
  #srcRows tr td button{opacity:.55;transition:opacity .2s var(--ease)}
  #srcRows tr:hover td button,#srcRows tr:focus-within td button{opacity:1}
}
html[data-theme="dark"] #srcRows tr td button{opacity:.5}

/* ---------- 5. 折叠详情：展开时轻轻落下 ---------- */
@keyframes revealY{from{opacity:0;transform:translate3d(0,-4px,0)}to{opacity:1;transform:none}}
.src-detail[open] > .src-detail-body{animation:revealY .28s var(--ease) both}
/* 展开时同行单元格贴顶，别让复选框和按钮吊在行中间 */
@supports selector(tr:has(details[open])){
  #srcRows tr:has(details[open]) > td{vertical-align:top}
  #srcRows tr:has(details[open]) > td > .src-opts,
  #srcRows tr:has(details[open]) > td > button{margin-top:6px}
}

/* ---------- 6. 实时心跳：呼吸光环 ---------- */
@keyframes haloPulse{
  0%,100%{box-shadow:0 0 0 3px rgba(79,125,91,.16)}
  50%{box-shadow:0 0 0 6px rgba(79,125,91,.05)}
}
.live-label .dot.ok::before{animation:haloPulse 2.6s var(--ease) infinite}

/* ---------- 7. 回到顶部 ---------- */
#backTop{
  position:fixed;right:26px;bottom:26px;z-index:44;width:38px;height:38px;border-radius:12px;
  display:grid;place-items:center;cursor:pointer;padding:0;
  color:var(--secondary);background:var(--glass-strong);border:1px solid rgba(255,255,255,.85);
  -webkit-backdrop-filter:blur(18px) saturate(1.1);backdrop-filter:blur(18px) saturate(1.1);
  box-shadow:0 18px 34px -24px rgba(43,39,36,.75),0 1px 0 rgba(255,255,255,.9) inset;
  opacity:0;transform:translate3d(0,10px,0) scale(.96);pointer-events:none;
  transition:opacity .28s var(--ease),transform .36s cubic-bezier(.34,1.2,.64,1),color .2s var(--ease),border-color .2s;
}
#backTop.on{opacity:1;transform:none;pointer-events:auto}
#backTop:hover{color:var(--accent);border-color:var(--border)}
#backTop svg.icon{width:16px;height:16px}
html[data-theme="dark"] #backTop{background:rgba(38,34,32,.86);border-color:rgba(255,255,255,.12);color:var(--secondary)}
@media (max-width:760px){
  #backTop{right:16px;bottom:calc(84px + env(safe-area-inset-bottom,0px));width:36px;height:36px;border-radius:11px}
}

/* ---------- 8. 命令面板（Ctrl / ⌘ + K） ---------- */
.cmd-hint{
  display:inline-flex;align-items:center;gap:6px;margin-left:12px;padding:2px 7px 2px 8px;
  border-radius:7px;border:1px solid var(--line);background:rgba(255,255,255,.5);
  color:var(--muted);font-size:11px;line-height:1.5;cursor:pointer;
  transition:color .2s var(--ease),background-color .2s var(--ease),border-color .2s var(--ease);
}
.cmd-hint:hover{color:var(--text);background:rgba(255,255,255,.86);border-color:var(--border)}
.cmd-hint kbd{font-family:var(--sans);font-size:10.5px;letter-spacing:.04em;color:inherit}
html[data-theme="dark"] .cmd-hint{background:rgba(255,255,255,.05);border-color:rgba(255,255,255,.1)}
html[data-theme="dark"] .cmd-hint:hover{background:rgba(255,255,255,.09);border-color:rgba(255,255,255,.18)}
@media (max-width:1000px){.cmd-hint{display:none}}

.cmdk-mask{
  position:fixed;inset:0;z-index:1250;display:none;align-items:flex-start;justify-content:center;padding:15vh 20px 24px;
  background:rgba(43,39,36,.26);
  -webkit-backdrop-filter:blur(6px);backdrop-filter:blur(6px);
}
.cmdk-mask.show{display:flex;animation:maskIn .2s var(--ease) both}
.cmdk{
  width:min(560px,100%);border-radius:18px;overflow:hidden;
  background:var(--glass-strong);border:1px solid rgba(255,255,255,.86);
  -webkit-backdrop-filter:blur(30px) saturate(1.15);backdrop-filter:blur(30px) saturate(1.15);
  box-shadow:0 46px 92px -48px rgba(43,39,36,.62),0 1px 0 rgba(255,255,255,.9) inset;
  animation:cmdkIn .3s cubic-bezier(.34,1.2,.64,1) both;
}
@keyframes cmdkIn{from{opacity:0;transform:translate3d(0,-8px,0) scale(.986)}to{opacity:1;transform:none}}
.cmdk-inp{display:flex;align-items:center;gap:10px;padding:14px 16px;border-bottom:1px solid var(--line)}
.cmdk-inp svg.icon{width:16px;height:16px;color:var(--muted);flex:none}
.cmdk-inp input{
  flex:1;min-width:0;border:0!important;background:transparent!important;box-shadow:none!important;
  padding:0;min-height:24px;font-size:15px;letter-spacing:.01em;color:var(--text);outline:none;
}
.cmdk-inp input::placeholder{color:var(--muted)}
.cmdk-list{max-height:min(52vh,420px);overflow-y:auto;padding:8px;overscroll-behavior:contain;scrollbar-width:thin;scrollbar-color:rgba(90,72,66,.22) transparent}
.cmdk-list::-webkit-scrollbar{width:8px}
.cmdk-list::-webkit-scrollbar-thumb{background:rgba(90,72,66,.18);border-radius:99px;border:2px solid transparent;background-clip:content-box}
.cmdk-item{
  display:flex;align-items:center;gap:11px;width:100%;padding:9px 11px;border:0;border-radius:10px;
  background:transparent;box-shadow:none!important;color:var(--secondary);font-size:13.5px;letter-spacing:.01em;
  text-align:left;cursor:pointer;transition:background-color .16s var(--ease),color .16s var(--ease);
}
.cmdk-item svg.icon{width:16px;height:16px;color:var(--muted);flex:none;transition:color .16s var(--ease)}
.cmdk-item .k-group{margin-left:auto;font-size:11px;color:var(--muted);letter-spacing:.1em}
.cmdk-item.on{background:var(--accent-soft);color:var(--accent-strong)}
.cmdk-item.on svg.icon{color:var(--accent)}
html[data-theme="dark"] .cmdk-item.on{background:rgba(166,195,163,.14);color:#DCEAD8}
html[data-theme="dark"] .cmdk-item.on svg.icon{color:#A6C3A3}
.cmdk-empty{padding:26px 20px;text-align:center;color:var(--muted);font-size:13px}
.cmdk-foot{display:flex;align-items:center;gap:16px;padding:9px 16px;border-top:1px solid var(--line);color:var(--muted);font-size:11.5px}
.cmdk-foot kbd{font-family:var(--sans);font-size:10.5px;padding:1px 5px;margin-right:4px;border:1px solid var(--line);border-radius:5px;background:var(--raised)}
html[data-theme="dark"] .cmdk-foot kbd{background:rgba(255,255,255,.06);border-color:rgba(255,255,255,.12)}
@media (max-width:520px){
  .cmdk-mask{padding:9vh 12px 16px}
  .cmdk-foot{display:none}
  .cmdk-list{max-height:min(62vh,460px)}
}

/* ---------- 9. 轻提示：图标 + 细进度条 ---------- */
#toast{display:flex;align-items:center;gap:10px;padding:11px 18px 12px 14px;overflow:hidden;max-width:min(92vw,460px)}
#toast .t-ico{
  width:17px;height:17px;flex:none;border-radius:50%;display:grid;place-items:center;
  border:1px solid currentColor;color:inherit;font-size:10.5px;line-height:1;font-weight:600;opacity:.82;
}
#toast .t-msg{min-width:0;line-height:1.45;overflow-wrap:anywhere}
#toast .t-bar{
  position:absolute;left:0;right:0;bottom:0;height:2px;transform-origin:left center;transform:scaleX(1);
  background:currentColor;opacity:.42;pointer-events:none;
}
#toast.show .t-bar{animation:toastBar 2.4s linear forwards}
@keyframes toastBar{from{transform:scaleX(1)}to{transform:scaleX(0)}}

/* ---------- 10. 按压反馈 ---------- */
main button:not(:disabled):not(.cmdk-item):active,
main .btn:active,
main label.btn:active{transform:translateY(1px) scale(.988)}

/* ---------- 11. 面包屑换页时换气 ---------- */
@keyframes swapIn{from{opacity:0;transform:translate3d(0,5px,0)}to{opacity:1;transform:none}}
.breadcrumb strong.swap{display:inline-block;animation:swapIn .34s var(--ease) both}

/* ---------- 12. 尊重「减少动态效果」 ---------- */
@media (prefers-reduced-motion:reduce){
  .nav-ind,.topbar-progress{transition:none!important}
  html.is-loading .topbar-progress{animation:none!important}
  table.rows-in tbody tr{animation:none!important}
  .src-detail[open] > .src-detail-body{animation:none!important}
  .live-label .dot.ok::before{animation:none!important}
  #toast.show .t-bar{animation:none!important;display:none}
  .breadcrumb strong.swap{animation:none!important}
  .cmdk-mask.show,.cmdk{animation:none!important}
  #backTop{transition:opacity .01s linear!important}
  main button:active,main .btn:active{transform:none!important}
}

/* ---------- 13. 空状态的留白不空落 ---------- */
/* 概览右栏两张卡把左栏撑高，无数据时左卡底部会空出一大片白。
   只在「暂无播放活动」这种空态下，让提示面板自己铺满卡片主体（内容居中），
   有数据时面板回到内容高度、列表照旧顶对齐。 */
.card.diagnostic{display:flex;flex-direction:column}
.card.diagnostic:has(> #liveDevices > .now-playing:only-child) > #liveDevices{flex:1;display:flex}
.card.diagnostic:has(> #liveDevices > .now-playing:only-child) > #liveDevices > .now-playing{flex:1;display:flex;flex-direction:column;justify-content:center}

/* 命令面板打开时锁住背后的滚动（补偿滚动条宽度，避免整页横跳） */
html.cmdk-open{overflow:hidden}
html.cmdk-open body{padding-right:var(--sbw,0px)}

/* ===== 设计系统 v3 结束 ===== */
/* ===== 设计系统 v4 · 对话层（由 .uiux-build/fnadmin/apply_v4.py 注入，勿手改此处） ===== */
/* ============ 设计系统 v4 · 对话层（动效确认窗） ============ */
/* 目标：替换浏览器原生 alert/confirm 的丑陋弹窗。遮罩毛玻璃、面板柔光入场、
   图标环按语义染色，Enter 确认 / Esc 取消 / 点遮罩取消，焦点圈定在面板内。 */

.ui-dlg-mask{
  position:fixed;inset:0;z-index:1400;display:flex;align-items:center;justify-content:center;
  padding:24px;background:rgba(38,32,27,.26);
  -webkit-backdrop-filter:blur(7px) saturate(118%);backdrop-filter:blur(7px) saturate(118%);
  opacity:0;pointer-events:none;transition:opacity .22s var(--ease);
}
.ui-dlg-mask.show{opacity:1;pointer-events:auto}
.ui-dlg-mask::before{
  content:"";position:absolute;inset:0;pointer-events:none;
  background:radial-gradient(620px 380px at 50% 32%,rgba(255,246,232,.30),transparent 70%);
}
.ui-dlg{
  position:relative;width:min(460px,100%);max-height:min(78vh,640px);overflow:auto;
  padding:26px 26px 20px;border-radius:24px;
  background:linear-gradient(178deg,rgba(255,255,255,.965),rgba(252,248,243,.945));
  border:1px solid rgba(255,255,255,.78);
  box-shadow:0 34px 80px -34px rgba(52,42,34,.46),0 10px 26px -18px rgba(52,42,34,.22),
             inset 0 1px 0 rgba(255,255,255,.85);
  transform:translateY(14px) scale(.955);opacity:0;
  transition:transform .38s cubic-bezier(.34,1.24,.64,1),opacity .3s var(--ease);
}
.ui-dlg-mask.show .ui-dlg{transform:translateY(0) scale(1);opacity:1}
/* 顶部一道极淡的走光，提示"窗口已就位" */
.ui-dlg::after{
  content:"";position:absolute;left:14%;right:14%;top:0;height:1px;border-radius:1px;
  background:linear-gradient(90deg,transparent,rgba(183,110,121,.5),transparent);
  opacity:.55;
}
.ui-dlg.closing{transform:translateY(6px) scale(.97);opacity:0;transition-duration:.16s}

.ui-dlg-head{display:flex;align-items:flex-start;gap:14px}
.ui-dlg-ico{
  flex:0 0 auto;width:42px;height:42px;border-radius:14px;display:grid;place-items:center;
  background:var(--accent-soft);color:var(--accent-strong);font-size:19px;font-weight:600;
  border:1px solid rgba(87,114,91,.16);box-shadow:inset 0 1px 0 rgba(255,255,255,.8);
}
.ui-dlg.kind-danger .ui-dlg-ico{background:var(--rose-soft);color:var(--rose-deep);border-color:rgba(183,110,121,.22)}
.ui-dlg.kind-warn .ui-dlg-ico{background:rgba(192,138,126,.16);color:var(--rose-deep);border-color:rgba(192,138,126,.26)}
.ui-dlg.kind-info .ui-dlg-ico{background:rgba(87,114,91,.12);color:var(--accent-strong)}
.ui-dlg-titles{min-width:0;flex:1}
.ui-dlg-title{
  margin:2px 0 0;font-family:var(--serif);font-size:21px;font-weight:600;letter-spacing:.2px;
  color:var(--text);line-height:1.25;
}
.ui-dlg-sub{margin:5px 0 0;font-size:12px;color:var(--muted);letter-spacing:.2px}
.ui-dlg-body{
  margin:16px 0 0;font-size:13.5px;line-height:1.78;color:var(--secondary);
  white-space:pre-line;word-break:break-word;
}
.ui-dlg-body:empty{display:none}
.ui-dlg-body b{color:var(--text);font-weight:600}
.ui-dlg-body code{
  font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px;
  background:rgba(90,72,66,.07);border-radius:5px;padding:1px 5px;
}
.ui-dlg-field{margin:16px 0 0}
.ui-dlg-field input{
  width:100%;padding:10px 13px;border-radius:12px;font-size:13.5px;
  border:1px solid var(--border);background:rgba(255,255,255,.85);color:var(--text);
  transition:border-color .18s,box-shadow .18s;
}
.ui-dlg-field input:focus{
  outline:none;border-color:rgba(87,114,91,.55);box-shadow:0 0 0 3px rgba(87,114,91,.14);
}
.ui-dlg-foot{display:flex;justify-content:flex-end;gap:10px;margin-top:22px}
.ui-dlg-btn{
  appearance:none;border:1px solid transparent;border-radius:13px;cursor:pointer;
  padding:9px 20px;font-size:13px;font-weight:600;letter-spacing:.3px;
  transition:transform .12s var(--ease),background .18s,border-color .18s,box-shadow .18s,color .18s;
}
.ui-dlg-btn:active{transform:translateY(1px) scale(.985)}
.ui-dlg-btn:focus-visible{outline:none;box-shadow:0 0 0 3px rgba(87,114,91,.22)}
.ui-dlg-btn.ghost{background:rgba(255,255,255,.6);border-color:var(--border);color:var(--secondary)}
.ui-dlg-btn.ghost:hover{background:rgba(255,255,255,.92);border-color:rgba(90,72,66,.26);color:var(--text)}
.ui-dlg-btn.primary{
  background:linear-gradient(168deg,var(--accent),var(--accent-strong));
  border-color:rgba(75,101,80,.5);color:#fff;
  box-shadow:0 8px 20px -12px rgba(87,114,91,.75),inset 0 1px 0 rgba(255,255,255,.22);
}
.ui-dlg-btn.primary:hover{filter:brightness(1.05)}
.ui-dlg-btn.danger{
  background:linear-gradient(168deg,#B46872,#9A4E58);border-color:rgba(154,78,88,.55);color:#fff;
  box-shadow:0 8px 20px -12px rgba(154,78,88,.8),inset 0 1px 0 rgba(255,255,255,.2);
}
.ui-dlg-btn.danger:hover{filter:brightness(1.05)}
.ui-dlg-btn[disabled]{opacity:.55;cursor:not-allowed}

/* 深色主题：面板转深、遮罩加深、按钮换低亮度玻璃 */
html[data-theme="dark"] .ui-dlg-mask{background:rgba(8,10,12,.52)}
html[data-theme="dark"] .ui-dlg{
  background:linear-gradient(178deg,rgba(38,42,44,.97),rgba(30,34,36,.965));
  border-color:rgba(255,255,255,.10);
  box-shadow:0 34px 80px -30px rgba(0,0,0,.72),inset 0 1px 0 rgba(255,255,255,.06);
}
html[data-theme="dark"] .ui-dlg-title{color:#EDEAE4}
html[data-theme="dark"] .ui-dlg-body{color:#C9C4BC}
html[data-theme="dark"] .ui-dlg-ico{background:rgba(183,208,179,.12);color:#B7D0B3;border-color:rgba(255,255,255,.10)}
html[data-theme="dark"] .ui-dlg.kind-danger .ui-dlg-ico{background:rgba(192,120,120,.16);color:#E2A6A6;border-color:rgba(255,255,255,.10)}
html[data-theme="dark"] .ui-dlg-btn.ghost{background:rgba(255,255,255,.06);border-color:rgba(255,255,255,.14);color:#D8D3CB}
html[data-theme="dark"] .ui-dlg-btn.ghost:hover{background:rgba(255,255,255,.12);color:#fff}
html[data-theme="dark"] .ui-dlg-field input{background:rgba(255,255,255,.06);border-color:rgba(255,255,255,.14);color:#EDEAE4}
html[data-theme="dark"] .ui-dlg-body code{background:rgba(255,255,255,.09);color:#E6E2DA}

/* 移动端：贴底更稳，按钮撑满 */
@media (max-width:520px){
  .ui-dlg-mask{align-items:flex-end;padding:0}
  .ui-dlg{
    width:100%;max-height:86vh;border-radius:22px 22px 0 0;padding:22px 20px calc(16px + env(safe-area-inset-bottom));
    transform:translateY(26px) scale(1);
  }
  .ui-dlg-mask.show .ui-dlg{transform:translateY(0)}
  .ui-dlg-foot{flex-direction:column-reverse;gap:8px}
  .ui-dlg-btn{width:100%;padding:12px 18px}
  .ui-dlg-title{font-size:19px}
}

@media (prefers-reduced-motion:reduce){
  .ui-dlg-mask,.ui-dlg{transition:none !important;animation:none !important}
  .ui-dlg-mask.show .ui-dlg{transform:none}
}
/* ===== 设计系统 v4 对话层结束 ===== */
/* ===== 设计系统 v5 · 过渡层（注入，勿手改此处） ===== */
/* ============ 设计系统 v5 · 过渡层（参考 osply.co 的切换与交互语言） ============
   只取"动作语言"，不取黑白视觉：
   1) 页面切换用整屏纸色幕帘 + 主色细边，擦除式上移（cubic-bezier(.87,0,.13,1)）；
   2) 页标题按字符分段，遮罩内上滑入场（power4.out）；
   3) 导航/按钮 hover 用自下而上的填充擦除（clip-path），与幕帘同族缓动；
   4) 首屏之外的卡片随滚动一次性揭幕，减少一次性全部入场的噪声。
   */

/* --- 切换幕帘 --- */
.pg-cover{position:fixed;left:0;top:0;width:100%;height:0;z-index:25;pointer-events:none;overflow:hidden;visibility:hidden}
.pg-cover__panel,.pg-cover__trail{
  position:absolute;inset:0;transform:translate3d(0,100%,0);will-change:transform;backface-visibility:hidden}
.pg-cover__panel{background:var(--bg);
  border-top:1px solid color-mix(in srgb,var(--accent) 34%,transparent);
  box-shadow:0 -26px 38px -26px rgba(43,39,36,.30)}
.pg-cover__panel::before{
  content:"";position:absolute;inset:0;
  background:radial-gradient(120% 60% at 50% 0%,rgba(255,255,255,.55),transparent 62%),
             radial-gradient(80% 50% at 20% 100%,var(--accent-soft),transparent 70%);
  opacity:.75}
.pg-cover__trail{background:color-mix(in srgb,var(--accent) 16%,transparent)}
.pg-cover__rule{
  position:absolute;left:0;right:0;bottom:0;height:1px;
  background:linear-gradient(90deg,transparent,color-mix(in srgb,var(--accent) 55%,transparent),transparent);
  opacity:.8}
[data-theme="dark"] .pg-cover__panel{background:#12100f}
[data-theme="dark"] .pg-cover__panel::before{opacity:.35}
[data-theme="dark"] .pg-cover__trail{background:rgba(255,255,255,.05)}

/* --- 标题分段遮罩入场 --- */
.page-title.split-ready{display:block}
.ln-mask{display:inline-block;overflow:hidden;vertical-align:top;line-height:1.15}
.ln{display:inline-block;will-change:transform,opacity}
.page-title .ln-mask+.ln-mask{margin-left:.02em}

/* --- 卡片滚动揭幕（首屏之外） --- */
.page.active .card.rev{animation:none;transform:translate3d(0,14px,0);
  transition:transform .86s cubic-bezier(.19,1,.22,1)}
.page.active .card.rev.in{transform:none}

/* --- 导航 hover：自下而上填充 --- */
.nav-item{overflow:hidden}
.nav-item::after{
  content:"";position:absolute;left:0;right:0;bottom:0;top:0;z-index:-1;
  background:linear-gradient(180deg,color-mix(in srgb,var(--accent) 13%,transparent),color-mix(in srgb,var(--accent) 6%,transparent));
  transform:scaleY(0);transform-origin:bottom center;
  transition:transform .42s cubic-bezier(.87,0,.13,1);border-radius:inherit;pointer-events:none}
@media (hover:hover) and (pointer:fine){
  .nav-item:hover::after{transform:scaleY(1)}
  .nav-item:hover{color:var(--text)}
}
.nav-item.active::after{transform:scaleY(0)}

/* --- 按钮 hover 的光带扫过 --- */
button.small,button.ghost,.small.ghost,.del{position:relative;overflow:hidden}
button.small::after,button.ghost::after,.del::after{
  content:"";position:absolute;top:0;bottom:0;left:-60%;width:45%;pointer-events:none;
  background:linear-gradient(100deg,transparent,rgba(255,255,255,.55),transparent);
  transform:translateX(-120%) skewX(-14deg);opacity:0}
@media (hover:hover) and (pointer:fine){
  button.small:hover::after,button.ghost:hover::after,.del:hover::after{
    opacity:1;transform:translateX(320%) skewX(-14deg);
    transition:transform .62s cubic-bezier(.19,1,.22,1),opacity .2s ease}
}

/* --- 详情折叠：展开时内容轻微上浮 --- */
.src-detail[open]>.src-detail-body{animation:revUp .3s cubic-bezier(.19,1,.22,1) both}
@keyframes revUp{from{opacity:.35;transform:translate3d(0,6px,0)}to{opacity:1;transform:none}}

@media (prefers-reduced-motion:reduce){
  .pg-cover{display:none}
  .page.active .card.rev{transform:none;transition:none}
  .nav-item::after,button.small::after,button.ghost::after,.del::after{display:none}
}

/* --- 版心宽度：正文与顶栏一起收在 1320px --- */
@media (min-width:901px){
  .content{max-width:1320px}
  .topbar{padding-left:max(38px,calc(50% - 622px));padding-right:max(38px,calc(50% - 622px))}
}
/* ===== 设计系统 v5 结束 ===== */
/* ===== 设计系统 v6 · 换页语言（注入，勿手改此处） ===== */
/* ===== 设计系统 v6 · 换页语言（View Transitions）与交互层 · 参照 osply.co ===== */
/* 生成器：.uiux-build/fnadmin/v6.css（改这里，不要改 admin_ui.py） */

/* ---------- 1. 原生 View Transitions：旧页上移压暗、新页自下浮入 ---------- */
@supports (view-transition-name: none){
  /* 外壳不参与换页动画：侧栏与顶栏各自成为命名快照组，静止 */
  .sidebar{view-transition-name:ui-rail}
  .topbar{view-transition-name:ui-bar}
  .bottom-nav{view-transition-name:ui-dock}
  ::view-transition-group(ui-rail),::view-transition-group(ui-bar),::view-transition-group(ui-dock){animation-duration:0s;z-index:60}
  ::view-transition-old(ui-rail),::view-transition-new(ui-rail),
  ::view-transition-old(ui-bar),::view-transition-new(ui-bar),
  ::view-transition-old(ui-dock),::view-transition-new(ui-dock){animation:none;mix-blend-mode:normal}

  ::view-transition-group(root){animation-duration:.62s;z-index:10}
  ::view-transition-old(root),::view-transition-new(root){
    mix-blend-mode:normal;animation-duration:.62s;
    animation-timing-function:cubic-bezier(.65,.05,0,1);animation-fill-mode:both;
  }
  ::view-transition-old(root){animation-name:ui-vt-out}
  ::view-transition-new(root){animation-name:ui-vt-in}

  @keyframes ui-vt-out{
    from{transform:translateY(0) scale(1);filter:brightness(1)}
    to{transform:translateY(-7%) scale(.994);filter:brightness(.82)}
  }
  @keyframes ui-vt-in{
    from{transform:translateY(5.5%);opacity:.45;filter:brightness(1.06)}
    to{transform:translateY(0);opacity:1;filter:brightness(1)}
  }
}

/* ---------- 2. 链接擦除填充（对应 osply 的 clip-path inset 擦除） ---------- */
.icon-action{
  position:relative;isolation:isolate;overflow:hidden;border-radius:10px;
  padding:5px 9px;margin-left:-9px;transition:color .38s cubic-bezier(.65,.05,0,1);
}
.icon-action::before{
  content:"";position:absolute;inset:0;z-index:-1;border-radius:inherit;
  background:linear-gradient(180deg,color-mix(in srgb,var(--accent) 14%,transparent),color-mix(in srgb,var(--accent) 20%,transparent));
  clip-path:inset(100% 0 0 0);
  transition:clip-path .46s cubic-bezier(.65,.05,0,1);
}
.icon-action:hover{color:var(--accent-strong)}
.icon-action:hover::before{clip-path:inset(0 0 0 0)}
.icon-action svg{transition:transform .46s cubic-bezier(.65,.05,0,1),opacity .3s}
.icon-action:hover svg{transform:translate(1px,-1px)}

/* 顶部面包屑与底部分段同样给一次自下而上的填充 */
.crumbs .crumb,.seg button{position:relative;isolation:isolate}
.crumbs .crumb::after{
  content:"";position:absolute;left:0;right:0;bottom:-3px;height:1px;background:var(--accent);
  transform:scaleX(0);transform-origin:left;transition:transform .42s cubic-bezier(.65,.05,0,1);
}
.crumbs .crumb:hover::after{transform:scaleX(1)}

/* ---------- 3. 环境光视差层（osply 的 scrub 视差语言） ---------- */
.ui-amb{
  position:fixed;inset:-10%;z-index:0;pointer-events:none;
  opacity:.55;will-change:transform;transition:opacity .6s ease;
}
.ui-amb i{
  position:absolute;display:block;border-radius:50%;filter:blur(60px);
  background:radial-gradient(circle at 38% 36%,rgba(232,196,184,.55),rgba(232,196,184,0) 68%);
}
.ui-amb i:nth-child(1){width:52vw;height:48vh;left:2%;top:6%}
.ui-amb i:nth-child(2){width:44vw;height:40vh;right:4%;top:2%;
  background:radial-gradient(circle at 60% 40%,rgba(175,195,169,.48),rgba(175,195,169,0) 68%)}
html[data-theme="dark"] .ui-amb{opacity:.34}
html[data-theme="dark"] .ui-amb i:nth-child(1){background:radial-gradient(circle at 38% 36%,rgba(140,92,84,.5),rgba(140,92,84,0) 68%)}
html[data-theme="dark"] .ui-amb i:nth-child(2){background:radial-gradient(circle at 60% 40%,rgba(88,120,94,.42),rgba(88,120,94,0) 68%)}

/* ---------- 4. 惯性滚动时给滚动容器一点"呼吸" ---------- */
html.ui-smooth{scroll-behavior:auto}

/* ---------- 5. 降级 ---------- */
@media (prefers-reduced-motion: reduce){
  ::view-transition-group(*),
  ::view-transition-old(*),
  ::view-transition-new(*){animation:none!important}
  .icon-action::before{transition:none}
  .ui-amb{display:none}
}
/* ===== 设计系统 v6 结束 ===== */

/* ===== 1.4.6 新能力卡（115/光鸭、转码、Python 源、聚合库） ===== */
.dm-api{display:block;margin:8px 0 0;padding:9px 12px;border-radius:12px;background:rgba(0,0,0,.045);font:12px/1.5 ui-monospace,SFMono-Regular,Menlo,monospace;color:var(--accent);word-break:break-all}
.dm-log{margin:12px 0 0;padding:10px 12px;max-height:180px;overflow:auto;border-radius:12px;background:rgba(0,0,0,.045);font-size:11.5px;line-height:1.55;color:var(--muted,#6b6560);white-space:pre-wrap;word-break:break-all}
.fx-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:10px 16px;align-items:end}
.fx-grid .field{margin:0}
.fx-chips{display:flex;flex-wrap:wrap;gap:8px}
.fx-chips label{display:inline-flex;align-items:center;gap:6px;padding:6px 10px;border:1px solid var(--line,#e6e0d8);border-radius:10px;background:rgba(255,255,255,.5);font-size:12px;cursor:pointer}
.fx-chips label.on{background:color-mix(in srgb,var(--accent) 12%,transparent);border-color:color-mix(in srgb,var(--accent) 40%,transparent)}
[data-theme="dark"] .fx-chips label{background:rgba(255,255,255,.06);border-color:rgba(255,255,255,.16)}
#v146PyText{width:100%;font-family:var(--mono,ui-monospace,monospace);font-size:12px;line-height:1.5;padding:10px 12px;border-radius:12px;border:1px solid var(--line,#e6e0d8);background:rgba(255,255,255,.55);resize:vertical}
[data-theme="dark"] #v146PyText{background:rgba(255,255,255,.05);border-color:rgba(255,255,255,.16);color:inherit}
@media (max-width:760px){#ltvGrid{grid-template-columns:1fr!important}}
</style>
</head>
<body>
<div class="layout">
  <aside class="sidebar">
    <div class="brand">
      <div class="brand-mark" aria-hidden="true"><svg class="icon" viewBox="0 0 24 24"><rect x="3" y="5" width="18" height="14" rx="2"/><path d="M7 5v14M17 5v14M3 9h4M3 15h4M17 9h4M17 15h4M10 10l5 2-5 2z"/></svg></div>
      <div><div class="brand-name">fnmedia-ext</div><div class="brand-sub">本地影视管理</div></div>
    </div>
    <nav class="nav" id="nav" aria-label="管理导航">
      <div class="nav-group-label">总览</div>
      <button class="nav-item active" data-page="overview"><svg class="icon" viewBox="0 0 24 24"><rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/></svg>概览</button>
      <div class="nav-group-label">内容</div>
      <button class="nav-item" data-page="library"><svg class="icon" viewBox="0 0 24 24"><rect x="4" y="5" width="16" height="14" rx="1"/><path d="M8 5v14M16 5v14M4 9h4M4 15h4M16 9h4M16 15h4"/></svg>媒体库</button>
      <button class="nav-item" data-page="livetv"><svg class="icon" viewBox="0 0 24 24"><rect x="3" y="5" width="18" height="13" rx="2"/><path d="m9 2 3 3 3-3M8 22h8"/><path d="m10 9 5 2.5-5 2.5z"/></svg>直播</button>
      <div class="nav-group-label">片源与解析</div>
      <button class="nav-item" data-page="sources"><svg class="icon" viewBox="0 0 24 24"><path d="M4 18a8 8 0 0 1 16 0M7 18a5 5 0 0 1 10 0M10 18a2 2 0 0 1 4 0M12 18v3"/></svg>CMS 源列表</button>
      <button class="nav-item" data-page="driver"><svg class="icon" viewBox="0 0 24 24"><circle cx="12" cy="12" r="3"/><path d="M12 3v3M12 18v3M4.2 7.2l2.1 2.1M17.7 14.7l2.1 2.1M3 12h3M18 12h3M4.2 16.8l2.1-2.1M17.7 9.3l2.1-2.1"/></svg>驱动</button>
      <button class="nav-item" data-page="dongpian"><svg class="icon" viewBox="0 0 24 24"><path d="m12 3 1.8 5.2L19 10l-5.2 1.8L12 17l-1.8-5.2L5 10l5.2-1.8z"/><path d="m19 16 .8 2.2L22 19l-2.2.8L19 22l-.8-2.2L16 19l2.2-.8z"/></svg>懂片帝</button>
      <div class="nav-group-label">播放与搜索</div>
      <button class="nav-item" data-page="playback"><svg class="icon" viewBox="0 0 24 24"><rect x="3" y="4" width="18" height="14" rx="2"/><path d="m10 9 5 3-5 3zM8 22h8"/></svg>播放设置</button>
      <button class="nav-item" data-page="search"><svg class="icon" viewBox="0 0 24 24"><circle cx="11" cy="11" r="7"/><path d="m20 20-4-4"/></svg>搜索设置</button>
      <div class="nav-group-label">系统</div>
      <button class="nav-item" data-page="resource"><svg class="icon" viewBox="0 0 24 24"><path d="M4 18V9M9 18V5M14 18v-7M19 18V3"/></svg>资源管理</button>
      <button class="nav-item" data-page="network"><svg class="icon" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3a15 15 0 0 1 0 18M12 3a15 15 0 0 0 0 18"/></svg>网络与代理</button>
      <button class="nav-item" data-page="access"><svg class="icon" viewBox="0 0 24 24"><circle cx="9" cy="8" r="3"/><path d="M3 20a6 6 0 0 1 12 0M16 5a3 3 0 0 1 0 6M18 20a5 5 0 0 0-2-4"/></svg>访问与权限</button>
      <button class="nav-item" data-page="data"><svg class="icon" viewBox="0 0 24 24"><ellipse cx="12" cy="5" rx="8" ry="3"/><path d="M4 5v7c0 1.7 3.6 3 8 3s8-1.3 8-3V5M4 12v7c0 1.7 3.6 3 8 3s8-1.3 8-3v-7"/></svg>数据与维护</button>
      <button class="nav-item" data-page="about"><svg class="icon" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M12 11v6M12 7h.01"/></svg>关于与更新</button>
    </nav>
    <div class="sidebar-foot">
      <span id="globalState" class="dot wait">检测中…</span>
      <div class="version" id="globalCache">完整版</div>
    </div>
  </aside>

  <main class="main">
    <header class="topbar">
      <div class="mobile-brand"><span class="brand-mark" aria-hidden="true"><svg class="icon" viewBox="0 0 24 24"><rect x="3" y="5" width="18" height="14" rx="2"/><path d="M7 5v14M17 5v14M3 9h4M3 15h4M17 9h4M17 15h4M10 10l5 2-5 2z"/></svg></span>fnmedia-ext</div>
      <div class="breadcrumb"><span>管理台</span><span>/</span><strong id="currentPageName">概览</strong></div>
      <div class="theme-wrap">
        <button class="theme-btn" id="themeBtn" type="button" aria-haspopup="true" aria-expanded="false" aria-label="外观模式">
          <svg class="icon ico ico-auto" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="8"/><path d="M12 4v16"/></svg>
          <svg class="icon ico ico-light" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg>
          <svg class="icon ico ico-dark" viewBox="0 0 24 24" aria-hidden="true"><path d="M20 14.5A8.5 8.5 0 1 1 9.5 4a7 7 0 0 0 10.5 10.5z"/></svg>
        </button>
        <div class="theme-menu" id="themeMenu" role="menu" aria-label="外观模式">
          <button type="button" role="menuitemradio" data-theme-mode="auto" aria-checked="true"><svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="8"/><path d="M12 4v16"/></svg>跟随系统</button>
          <button type="button" role="menuitemradio" data-theme-mode="light" aria-checked="false"><svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg>浅色</button>
          <button type="button" role="menuitemradio" data-theme-mode="dark" aria-checked="false"><svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M20 14.5A8.5 8.5 0 1 1 9.5 4a7 7 0 0 0 10.5 10.5z"/></svg>深色</button>
        </div>
      </div>
      <div class="local-label"><svg class="icon" viewBox="0 0 24 24"><rect x="3" y="4" width="18" height="14" rx="2"/><path d="M8 22h8M12 18v4"/></svg>本机 NAS</div>
    </header>
    <div class="content">

    <!-- ============ 概览 ============ -->
    <section class="page active" id="page-overview">
      <div class="page-head">
        <div><h2 class="page-title">运行概览</h2><p class="page-desc">管理在线片源、虚拟媒体库与各端播放状态</p></div>
        <div class="page-meta">本地数据 · 最近 30 分钟</div>
      </div>

      <div class="card capability">
        <div>
          <div class="eyebrow">当前能力</div>
          <h2>完整版运行引擎</h2>
          <p>自研解析引擎统一驱动苹果 CMS / T4 / DRPY 规则，在线内容注入飞牛原生搜索与媒体库，保留既有播放与多线路策略；Guard 原生适配层源随订阅启用，普通 csp_ 不再导入</p>
        </div>
        <div class="capability-list">
          <div class="capability-item"><strong>苹果 CMS / T4</strong><span>标准接口片源</span></div>
          <div class="capability-item"><strong>DRPY JS</strong><span>Node 规则运行</span></div>
          <div class="capability-item"><strong>虚拟媒体库</strong><span>榜单与海量片库</span></div>
          <div class="capability-item"><strong>网盘聚合</strong><span>转存与小雅片源</span></div>
        </div>
      </div>

      <div class="card" id="feedbackCard">
        <div class="card-head">
          <div>
            <div class="card-title">问题反馈<span class="live-label"><span class="dot ok" id="fbPulse"></span><span id="fbState">实时监控</span></span></div>
            <p class="card-sub">可直接在下方提交，无需跳转 GitHub；提交后会创建反馈 Issue，并在这里实时显示处理状态。</p>
          </div>
          <div class="card-actions">
            <a href="#" id="fbRefresh" class="icon-action">刷新</a>
          </div>
        </div>
        <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">
          <span class="muted sm">当前版本：<b id="fbVer">—</b><span id="fbEnv"></span></span>
          <button class="btn primary" id="fbNew" type="button">提交问题反馈</button>
          <button class="btn" id="fbCopy" type="button">复制诊断信息</button>
          <span class="hint" id="fbMsg"></span>
        </div>
        <div class="fb-form" id="fbForm" hidden>
          <div class="row">
            <label class="field" style="flex:0 0 160px;margin:0">
              <span>问题类型</span>
              <select id="fbKind">
                <option value="播放失败">播放失败</option>
                <option value="起播慢">起播慢</option>
                <option value="媒体库">媒体库</option>
                <option value="海报墙">海报墙</option>
                <option value="管理页">管理页</option>
                <option value="安装更新">安装更新</option>
                <option value="其他" selected>其他</option>
              </select>
            </label>
            <label class="field" style="flex:1 1 260px;margin:0;min-width:220px">
              <span>标题</span>
              <input type="text" id="fbTitle" maxlength="100" placeholder="一句话描述问题"/>
            </label>
          </div>
          <label class="field">
            <span>详细描述</span>
            <textarea id="fbBody" rows="5" maxlength="6000" placeholder="复现步骤、报错原文、影片/线路、设备与播放端；版本号会自动附加。"></textarea>
          </label>
          <div class="hint" id="fbFormMsg">提交后会创建 GitHub 反馈 Issue，处理结果会显示在下方列表；请勿粘贴账号、Cookie、令牌等敏感信息。</div>
          <div class="row" style="justify-content:flex-end">
            <button class="small" id="fbCancel" type="button">取消</button>
            <button class="primary small" id="fbSend" type="button">提交反馈</button>
          </div>
        </div>
        <div class="fb-list" id="fbList"><div class="muted sm">正在读取反馈池…</div></div>
        <div class="diagnostic-foot"><span id="fbMeta">等待首次同步</span><span id="fbCount"></span></div>
      </div>

      <div class="card" id="takeoverCard">
        <div class="card-title">插件接管</div>
        <p class="card-sub">控制扩展是否接管飞牛影视接口。关闭后会停止本服务并恢复官方接口，媒体库与播放不再经过扩展。</p>
        <label class="switch-row">
          <input type="checkbox" id="takeoverEnabled" checked onchange="toggleTakeover(this)"/>
          <span>接管飞牛影视接口
            <span class="sub" id="takeoverHint">关闭后管理页将不可用；如需恢复，请在飞牛应用中心重新启动插件。</span></span>
        </label>
      </div>

      <div class="overview-grid">
        <div class="card diagnostic">
          <div class="card-head">
            <div>
              <div class="card-title">实时播放诊断<span class="live-label"><span class="dot ok" id="livePulse"><span id="liveState">实时</span></span></span></div>
              <p class="card-sub">各端播放请求、当前在播与异常归因 · 每 3 秒刷新</p>
            </div>
            <div class="card-actions">
              <a href="#" id="liveCopy" class="icon-action"><svg class="icon" viewBox="0 0 24 24"><rect x="8" y="8" width="12" height="12" rx="2"/><path d="M16 8V6a2 2 0 0 0-2-2H6a2 2 0 0 0-2 2v8a2 2 0 0 0 2 2h2"/></svg>复制诊断</a>
              <a href="#" id="liveClear" class="icon-action"><svg class="icon" viewBox="0 0 24 24"><path d="M4 7h16M9 7V4h6v3M7 7l1 14h8l1-14M10 11v6M14 11v6"/></svg>清空</a>
            </div>
          </div>
          <div id="liveDiagnosis"></div>
          <div id="liveDevices"><div class="muted sm">正在读取最近播放活动…</div></div>
          <div id="liveLineLog"></div>
          <div class="diagnostic-foot" id="liveSummary"><span>最近 30 分钟</span><span>等待实时数据</span></div>
        </div>

        <div class="side-stack">
          <div class="card">
            <div class="card-title">本设备识别 <span class="badge" id="ovClientKind">-</span></div>
            <p class="card-sub">用于确认当前管理端的兼容模型</p>
            <div class="device-hero">
              <div class="device-icon"><svg class="icon" viewBox="0 0 24 24"><rect x="3" y="4" width="18" height="14" rx="2"/><path d="M8 22h8M12 18v4"/></svg></div>
              <div><div class="device-name" id="ovClient">读取中…</div><div class="device-type" id="ovClientModel">正在识别设备</div></div>
            </div>
            <dl class="detail-list">
              <div class="detail-row"><dt>字段模型</dt><dd id="ovClientStrict">—</dd></div>
              <div class="detail-row"><dt>播放路径</dt><dd>插件构造</dd></div>
              <div class="detail-row"><dt>访问位置</dt><dd>本机 NAS</dd></div>
            </dl>
            <div class="ua-detail" id="ovClientUa"></div>
          </div>

          <div class="card legend-card">
            <div class="card-title">请求来源</div>
            <p class="card-sub">快速区分插件与官方后端流量</p>
            <div class="origin-list">
              <div class="origin-row"><span class="origin-mark"></span><div><div class="origin-name">插件构造 <span class="muted sm">local</span></div><div class="origin-desc">由本地扩展生成响应</div></div></div>
              <div class="origin-row"><span class="origin-mark hollow"></span><div><div class="origin-name">合并官方 <span class="muted sm">mixed</span></div><div class="origin-desc">本地内容与官方数据合并</div></div></div>
              <div class="origin-row"><span class="origin-mark neutral"></span><div><div class="origin-name">透传官方 <span class="muted sm">upstream</span></div><div class="origin-desc">请求直接交由官方后端</div></div></div>
            </div>
            <p class="legend-note">4xx / 5xx 异常会显示原因与处理建议</p>
          </div>
        </div>
      </div>

      <div class="stat-grid">
        <div class="card stat"><div class="stat-label">启用资源站</div><div class="n" id="ovSrcN">-</div><div class="stat-meta" id="ovSrcMeta">正在读取配置</div></div>
        <div class="card stat"><div class="stat-label">已缓存在线条目</div><div class="n" id="ovCacheN">-</div><div class="stat-meta">本地在线内容索引</div></div>
        <div class="card stat"><div class="stat-label">热门榜单条目</div><div class="n" id="ovHotN">-</div><div class="stat-meta" id="ovHotBreakdown">电影 · 剧集 · 动漫 · 综艺</div></div>
        <div class="card stat"><div class="stat-label">海量库可用类目</div><div class="n" id="ovCatN">-</div><div class="stat-meta">电影 · 剧集 · 动漫 · 综艺</div></div>
        <div class="hint stats-note" id="ovHotMeta"></div>
      </div>
    </section>

    <!-- ============ 资源管理 ============ -->
    <section class="page" id="page-resource">
      <div class="page-head">
        <div><h2 class="page-title">资源管理</h2><p class="page-desc">查看插件服务进程组的 CPU、内存与进程占用；只读采样，不参与播放、选源或后台调度。</p></div>
        <div class="page-meta">实时采样 · 每 5 秒刷新</div>
      </div>
      <div class="card" id="resourceCard">
        <div class="card-head">
          <div>
            <div class="card-title">资源占用<span class="live-label"><span class="dot ok" id="resPulse"></span><span id="resState">实时</span></span></div>
            <p class="card-sub">插件服务进程组（接管守护、主应用、桌面网关及随附子进程）</p>
          </div>
          <div class="card-actions">
            <a href="#" id="resRefresh" class="icon-action">刷新</a>
          </div>
        </div>
        <div class="resource-grid">
          <div class="resource-item"><div class="stat-label">CPU 占用</div><div class="n" id="resCpu">—</div><div class="stat-meta" id="resCpuMeta">正在采样…</div></div>
          <div class="resource-item"><div class="stat-label">内存占用</div><div class="n" id="resMem">—</div><div class="stat-meta" id="resMemMeta">正在采样…</div></div>
          <div class="resource-item"><div class="stat-label">运行进程</div><div class="n" id="resProcs">—</div><div class="stat-meta" id="resProcMeta">正在采样…</div></div>
        </div>
        <details class="resource-procs" id="resProcBox" hidden>
          <summary>进程明细</summary>
          <div class="resource-proc-list" id="resProcList"></div>
        </details>
        <div class="diagnostic-foot"><span id="resSource">采样范围：插件服务进程组</span><span id="resUpdated">等待首次采样</span></div>
      </div>
      <p class="hint">CPU 百分比按整机核心数折算，并同时显示约占用核心数；内存同时显示进程 RSS 合计与 cgroup 计费（RSS 合计会重复计算共享内存页）。采样优先读取 systemd 专属 cgroup，无法确认时回退当前进程树，只读 /proc 与 cgroup 文件，不返回命令行参数。</p>
    </section>

    <!-- ============ 虚拟媒体库 ============ -->
    <section class="page" id="page-library">
      <h2 class="page-title">虚拟媒体库</h2>
      <p class="page-desc">插件在飞牛影视媒体库中虚拟出的内容。热门榜单与海量片库各自独立开关；每张库卡可单独「置顶」；影视元数据与显示排序也在本页维护。</p>


      <div class="card">
        <div class="card-title">热门资源</div>
        <p class="card-sub">海报 / 评分 / 排名来自豆瓣榜单，后台定时刷新、打开秒读缓存；
          点进某部片时才用片名实时搜索资源站解析播放。点击播放时<strong>优先高质量源</strong>。</p>
        <div class="lib-grid" id="hotLibs"></div>
        <label class="switch-row">
          <input type="checkbox" id="hotEnabled"/>
          <span>在飞牛影视媒体库显示热门四库
            <span class="sub">热门电影 · 热门剧集 · 动漫新番 · 热门综艺（独立开关，不影响海量四库）</span></span>
        </label>
        <label class="field" style="max-width:240px">
          <span>榜单自动刷新间隔（小时，1–24）</span>
          <input type="number" id="hotInterval" min="1" max="24"/>
        </label>
        <div class="hint" id="hotStatus">等待加载状态…</div>
        <div class="btn-row">
          <button class="primary small" onclick="saveHotCfg()">保存热门设置</button>
          <button class="small" onclick="refreshHot()">立即刷新榜单</button>
        </div>
      </div>

      <div class="card">
        <div class="card-title">海量片库</div>
        <p class="card-sub">直接按苹果 CMS 分类深翻资源站，跨源聚合成「海量片库」四库（电影 / 剧集 / 动漫 / 综艺），规则不变。</p>
        <div class="lib-grid" id="catLibs"></div>
        <label class="switch-row">
          <input type="checkbox" id="catEnabled"/>
          <span>在飞牛影视媒体库显示海量四库
            <span class="sub">海量电影 · 海量剧集 · 海量动漫 · 海量综艺（独立开关，不影响热门四库）</span></span>
        </label>
        <label class="switch-row">
          <input type="checkbox" id="catEthics"/>
          <span>在一级目录显示伦理片分类
            <span class="sub">默认关闭；打开后一级分类目录才出现「伦理片」。涉未成年/非自愿内容永久屏蔽，不受此开关影响</span></span>
        </label>
        <label class="field" style="max-width:240px">
          <span>单个独立库固定条数（0 = 不限制，最多 20000）</span>
          <input type="number" id="standaloneTotal" min="0" max="20000" step="20"/>
        </label>
        <div class="hint">独立库（自定义媒体库、红果短剧等）每张库卡显示的条数与可翻上限。填 0 表示不限制，按源站实际条目自然结束。</div>
        <div class="btn-row">
          <button class="primary small" onclick="saveCatCfg()">保存海量设置</button>
          <button class="small" onclick="rebuildCat()">立即重建海量库</button>
        </div>
        <div class="hint" id="catStatus">海量库在分类路由建立后自动出现；也可在「资源站」页把某个站单独生成一张媒体库卡片。</div>
      </div>

      <div class="card">
        <div class="card-title">T4 选片</div>
        <div class="lib-grid" id="t4Libs"></div>
        <label class="switch-row">
          <input type="checkbox" id="t4Enabled" onchange="saveT4Cfg()"/>
          <span>在飞牛影视媒体库显示 T4 选片</span>
        </label>
        <div class="hint" id="t4Hint" style="margin-top:8px">还没有 T4 源。</div>
        <div class="btn-row" style="margin-top:8px">
          <button class="small" onclick="openT4Edit('')">新增 T4 源</button>
          <button class="small ghost" onclick="switchPage('engine');setTimeout(()=>openT4Edit(''),80)">在引擎页管理</button>
        </div>
      </div>


      <div class="card">
        <div class="card-title">媒体库显示与排序</div>
        <p class="card-sub">勾选=在飞牛影视里显示；取消=隐藏（对所有账号不显示，可随时恢复）。
          ↑/↓ 调整虚拟媒体库之间的先后顺序；下方选择整体放在本地媒体库之前还是之后。</p>
        <div class="btn-row" style="margin-bottom:8px">
          <label class="field" style="max-width:260px"><span>虚拟媒体库整体位置</span>
            <select id="libPlacement" onchange="onPlacementChange()">
              <option value="front">放在本地媒体库之前</option>
              <option value="back">放在本地媒体库之后</option>
              <option value="after">插到指定本地库之后…</option>
            </select></label>
          <label class="field" id="anchorWrap" style="max-width:260px;display:none"><span>锚定的本地媒体库</span>
            <select id="libAnchor" onchange="savePlacement()"></select></label>
        </div>
        <div id="libManage" style="display:grid;gap:6px;max-height:340px;overflow:auto"></div>
      </div>


      <div class="card" id="tmdbCard">
        <div class="card-title">影视元数据（豆瓣 + TMDB）</div>
        <div class="stack sm">
          <p class="card-sub">豆瓣移动公开接口提供简介 / 类型 / 评分 / 演员头像与角色（免 Key、通常更快）；TMDB 补充横幅剧照与兜底。仅识别「热门四库」与「海量四库」，单源独立/自定义等其它媒体库暂不识别。后台异步缓存，不阻塞播放。</p>
          <div style="display:flex;align-items:center;gap:14px;flex-wrap:wrap">
            <label style="display:flex;align-items:center;gap:6px"><input type="checkbox" id="tmdbEnabled"> 启用元数据富化</label>
            <label style="display:flex;align-items:center;gap:6px"><input type="checkbox" id="doubanEnabled"> 豆瓣优先（详情/演员，免 Key）</label>
          </div>
          <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">
            <input type="text" id="tmdbProxy" autocomplete="off" placeholder="TMDB 专用代理（可选）：http://127.0.0.1:7890；留空=直连，失败回退资源站代理" style="flex:1;min-width:220px;padding:6px 8px;border-radius:6px;border:1px solid var(--border,#d0d7de);background:var(--bg,#fff);color:inherit">
          </div>
          <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">
            <input type="text" id="tmdbKey" autocomplete="off" placeholder="输入新 TMDB API Key；留空保持原配置" style="flex:1;min-width:220px;padding:6px 8px;border-radius:6px;border:1px solid var(--border,#d0d7de);background:var(--bg,#fff);color:inherit">
            <button class="btn primary" id="tmdbSave">保存</button>
            <button class="btn" id="tmdbClear">清空 Key</button>
            <button class="btn" id="tmdbTest">测试 TMDB</button>
            <button class="btn" id="doubanTest">测试豆瓣</button>
          </div>
          <div class="hint" id="tmdbStatus">API Key 仅存本机，不入包、不上传。可在 themoviedb.org/settings/api 免费申请。豆瓣触发限流时详情/演员/封面自动改走 TMDB。</div>
        </div>
      </div>

    </section>

    <!-- ============ 直播电视 ============ -->
    <section class="page" id="page-livetv">
      <h2 class="page-title">直播电视</h2>
      <p class="page-desc">直播与电影点播分开：这里支持添加 M3U/IPTV 源、使用已登记的 Python 直播源（如央视大全）和 DRPY 直播源（如虎牙/斗鱼），并在页内直接选频道播放。播放流经本机短时令牌代理，浏览器拿不到真实上游地址；不影响影视搜索与播放链路。</p>
      <div class="card">
        <div class="card-title">直播源 <span class="pill off" id="ltvPill">读取中</span></div>
        <p class="card-sub">IPTV/M3U 源保存到本机 state/live_tv.json；Python/DRPY 直播源从「CMS 源列表」里自动识别（名称含 直播/央视/卫视/IPTV 等，或 media_kind=live），只在本页提供频道，不再混入电影搜索。</p>
        <div class="row" style="flex-wrap:wrap;margin-top:8px">
          <input type="text" id="ltvName" maxlength="60" placeholder="源名称（如：我的 IPTV）" style="max-width:200px"/>
          <input type="text" id="ltvUrl" maxlength="2048" placeholder="M3U/IPTV 地址 http(s)://…" style="flex:2;min-width:240px"/>
          <button class="primary small" id="ltvAddBtn" onclick="liveTvAdd()">添加 / 更新 IPTV</button>
          <button class="small" onclick="liveTvReload()">刷新</button>
        </div>
        <div class="hint" id="ltvMsg"></div>
        <table>
          <thead><tr><th style="width:110px">类型</th><th>名称</th><th style="width:100px">状态</th><th style="width:190px">操作</th></tr></thead>
          <tbody id="ltvSources"><tr><td colspan="4" class="muted">读取中…</td></tr></tbody>
        </table>
      </div>
      <div class="card" id="ltvBrowseCard">
        <div class="card-title">频道与播放 <span class="pill off" id="ltvChPill">未选择直播源</span></div>
        <div class="row" style="flex-wrap:wrap;align-items:center;margin-top:8px">
          <select id="ltvGroup" onchange="liveTvGroup(this.value)" style="max-width:220px"><option value="">全部分组</option></select>
          <input type="text" id="ltvFilter" placeholder="搜索频道名称 / 分组" oninput="liveTvRenderChannels()" style="max-width:240px"/>
          <span class="hint" style="margin:0" id="ltvCount"></span>
        </div>
        <div id="ltvGrid" style="display:grid;grid-template-columns:minmax(0,1fr) minmax(300px,44%);gap:16px;align-items:start;margin-top:10px">
          <div style="min-width:0">
            <div id="ltvChannels" style="max-height:440px;overflow:auto;border:1px solid var(--line);border-radius:10px;padding:8px;display:flex;flex-wrap:wrap;gap:6px;align-content:flex-start">
              <span class="muted" style="padding:8px">请先选择左侧的直播源</span>
            </div>
          </div>
          <div style="min-width:0">
            <video id="ltvVideo" controls playsinline autoplay muted style="width:100%;aspect-ratio:16/9;background:#000;border-radius:10px;display:block"></video>
            <div class="hint" id="ltvNow" style="word-break:break-word">选择频道开始播放</div>
            <div class="btn-row" style="margin-top:6px">
              <button class="small" id="ltvRetryBtn" onclick="liveTvRetry()" disabled>重试上次频道</button>
              <button class="small" onclick="liveTvStop()">停止播放</button>
            </div>
            <div class="hint" id="ltvPlayMsg"></div>
            <div class="hint">提示：为兼容浏览器自动播放策略，频道默认静音起播，点播放器音量按钮即可开启声音。首次播放会先解析上游清单；如果提示清单不是 HLS 或超时，换一个频道或源再试。IPTV 地址可能含临时 token，请勿公开分享。</div>
          </div>
        </div>
      </div>
    </section>

    <!-- ============ 资源站 ============ -->
    <section class="page" id="page-sources">
      <h2 class="page-title">CMS 源列表</h2>
      <p class="page-desc">只呈现标准苹果 CMS 源与由 CMS 派生的独立媒体库；启用后进入聚合搜索与海量片库。源质量策略与源健康画像同在本页。</p>

      <div class="card source-list-card">
        <div class="card-title" style="flex-wrap:wrap;gap:8px">CMS 源列表 <span class="badge" id="srcCount"></span>
          <span class="grow" style="flex:1"></span>
          <input type="text" id="srcFilter" placeholder="搜索名称/ID/地址…" oninput="renderSources()"
                 style="max-width:220px;font-size:12px;padding:5px 9px"/>
          <button class="small" onclick="testAll()">全部测速</button>
          <button class="small" id="srcProbeBtn" onclick="sourceProbeStart()" title="用热门关键词检测纯 CMS 源，不改动启用状态">一键检测</button>
          <button class="small ghost" id="srcProbeCancelBtn" style="display:none" onclick="sourceProbeCancel()">中止</button>
        </div>
        <div class="toolbar" style="margin:10px 0 10px">
          <select id="srcStatus" onchange="renderSources()" aria-label="按启用状态筛选">
            <option value="all">全部状态</option><option value="on">已启用</option><option value="off">已停用</option>
          </select>
          <select id="srcKind" onchange="srcPage=1;renderSources()" aria-label="按 CMS 类型筛选">
            <option value="all">全部 CMS</option><option value="cms">普通 CMS</option><option value="standalone">独立媒体库</option>
          </select>
          <select id="srcPageSize" onchange="srcPage=1;renderSources()" aria-label="每页数量">
            <option value="20">每页 20</option><option value="50">每页 50</option><option value="100">每页 100</option><option value="0">全部</option>
          </select>
          <span class="grow"></span>
          <span class="muted sm" id="srcFiltered"></span>
          <button class="small danger" id="srcCleanBtn" onclick="cleanDeadSources()" disabled title="需要先完成一键检测">清除失效</button>
          <button class="small ghost" onclick="bulkEnable(true)">启用本页</button>
          <button class="small ghost" onclick="bulkEnable(false)">停用本页</button>
        </div>
        <div class="src-table-wrap">
        <table>
          <thead><tr><th style="width:42px">启用</th><th style="width:168px">选项</th><th>资源站</th>
            <th style="width:150px">连通性</th><th style="width:70px">测试</th><th style="width:44px"></th><th style="width:44px"></th></tr></thead>
          <tbody id="srcRows"><tr><td colspan="7" class="muted">加载中…</td></tr></tbody>
        </table>
        </div>
        <div id="srcProbeProgress" class="hint" style="display:none"></div>
        <div class="pager" id="srcPager"></div>
        <div class="row mt" style="display:grid;grid-template-columns:150px 1fr 90px auto;gap:10px" id="addGrid">
          <input type="text" id="addName" placeholder="名称（可选）"/>
          <input type="text" id="addApi" placeholder="苹果CMS JSON 接口，如 https://xxx.com/api.php/provide/vod/at/json"/>
          <label style="display:flex;align-items:center;gap:4px;font-size:12px;cursor:pointer">
            <input type="checkbox" id="addStandalone" style="width:15px;height:15px;accent-color:var(--accent)"/>独立库</label>
          <button class="primary small" style="justify-content:center" onclick="addSource()">添加</button>
        </div>
        <div class="btn-row" style="margin-top:10px">
          <button class="small ghost" onclick="restoreBuiltin()">恢复内置源</button>
          <button class="small" onclick="exportCmsSources()" title="导出当前纯 CMS 源为 JSON 备份">导出 CMS 源</button>
          <label class="btn-sm" style="border-color:var(--accent);background:var(--accent);color:#fff" title="从 JSON 文件导入 CMS 源，自动去重">
            导入 CMS 源<input type="file" id="cmsImportFile" accept=".json,application/json" style="display:none" onchange="importCmsFile(this)"/>
          </label>
        </div>
        <div class="hint">「独立库」= 该站单独生成一张媒体库卡片；「非过滤」= 不按标题/备注过滤解说/预告/花絮；
          删除内置源仅隐藏，可恢复。批量导入 TVBox 订阅请在「引擎管理」页顶部「订阅导入」完成。</div>
      </div>

      <div class="card">
        <div class="card-title">片源质量策略</div>
        <p class="card-sub">热门资源点击搜源时，按「源质量权重 → 可播直链数」排序，优先选择高质量源。</p>
        <label class="switch-row">
          <input type="checkbox" id="preferQ" checked/>
          <span>热门资源优先高质量源
            <span class="sub">关闭后只按可播直链总数选择来源</span></span>
        </label>
        <div class="btn-row"><button class="primary small" onclick="savePreferQ()">保存</button></div>
      </div>
      <div class="card">
        <div class="card-title" style="flex-wrap:wrap;gap:8px">各源质量权重 <span class="badge" id="prioCount"></span>
          <span class="grow" style="flex:1"></span>
          <input type="text" id="prioFilter" placeholder="搜索资源站…" oninput="renderQuality()"
                 style="max-width:180px;font-size:12px;padding:5px 9px"/>
          <button class="small ghost" id="prioShowAllBtn" onclick="togglePrioAll()">展开全部</button>
          <button class="small" onclick="resetPriority()">恢复默认权重</button>
        </div>
        <p class="card-sub">数值越大越优先（-100–100，留空/0 用内省默认）。历史 Guard/csp 仅只读展示，不参与有效源策略。</p>
        <table>
          <thead><tr><th>资源站</th><th style="width:120px">质量权重</th><th>相对优先级</th></tr></thead>
          <tbody id="prioRows"><tr><td colspan="3" class="muted">加载中…</td></tr></tbody>
        </table>
        <div class="btn-row"><button class="primary small" onclick="savePriority()">保存权重</button></div>
      </div>

      <div class="card">
        <div class="card-title">源健康画像
          <span class="hint" style="font-weight:400">按真实播放探测统计成功率/延迟，死源自动降权 15 分钟</span>
          <button class="small" style="margin-left:auto" onclick="loadHealth()">刷新</button>
        </div>
        <table>
          <thead><tr><th>源</th><th style="width:80px">样本</th>
            <th style="width:110px">成功率</th><th style="width:100px">平均延迟</th>
            <th style="width:90px">状态</th><th style="width:70px">操作</th></tr></thead>
          <tbody id="healthRows"><tr><td colspan="6" class="muted">播放几次后自动生成。</td></tr></tbody>
        </table>
      </div>

    </section>

    <!-- ============ 导入 TVBox 订阅（独立页） ============ -->
    <!-- 订阅导入与订阅源管理已并入「引擎管理」页，见 page-engine。 -->



    <!-- ============ 驱动（独立页） ============ -->
    <section class="page" id="page-driver">
      <h2 class="page-title">驱动</h2>
      <p class="page-desc">把独立解析引擎（黄果 dx150、苹果CMS 站点等）作为远程驱动接入：输入发行者提供的授权口令解锁本页，启用时从远程拉取驱动/站点配置包（JSON），校验通过后自动登记为 CMS 源。</p>

      <div class="card" id="driverGate">
        <div class="card-title">授权口令 <span class="pill off" id="driverGatePill">未解锁</span></div>
        <p class="card-sub" id="driverGateSub">安装远程解析驱动需要发行者签发的授权口令。口令由发行版内置的授权服务在本机校验：一次性口令，输入成功即作废，无法重复使用；吊销或过期即时生效。口令与授权服务地址都不在本页显示：口令只做校验、不保存明文，也不能在本页设置或修改。</p>
        <div class="row" id="driverUnlockRow" style="margin:8px 0">
          <input type="password" id="driverPass" autocomplete="off" placeholder="输入授权口令（授权码）" style="flex:1;min-width:200px"/>
          <button class="primary small" id="driverUnlockBtn" onclick="driverUnlock()">解锁</button>
        </div>
        <div class="hint" id="driverGateMsg">连续输错会被暂时锁定。没有口令时请向分享者索取。</div>
      </div>

      <div class="card" id="driverPanel" style="display:none">
        <div class="card-title">远程驱动 <span class="pill off" id="driverPill">未启用</span>
          <span class="muted sm" id="driverVersion" style="margin-left:auto"></span>
          <button class="small ghost" id="driverLockBtn" onclick="driverLock()" style="margin-left:8px">锁定</button></div>
        <p class="card-sub">引擎与授权服务由发行版内置并在本机直连，地址不在页面显示、也没有修改入口（避免地址被扫描利用）。配置包留空则使用引擎自带的 /admin/bundle.json；只接受 http(s)、不超过 2MB、且不含内网地址（引擎自身主机除外）。</p>
        <label class="field"><span>配置包地址（可选）</span>
          <input type="text" id="driverBundle" placeholder="留空 = 内置引擎地址 + /admin/bundle.json" autocomplete="off"/></label>
        <label class="field"><span>引擎管理令牌（可选）</span>
          <input type="password" id="driverEngineToken" placeholder="引擎设置了 HGE_ADMIN_TOKEN 时填写；留空保持不变" autocomplete="off"/></label>
        <div class="hint" id="driverTokenState">—</div>
        <div class="row" style="margin:0 0 8px;gap:8px;align-items:center">
          <button class="small ghost" id="driverLicenseTestBtn" onclick="driverLicenseTest()">测试授权服务</button>
          <span class="hint sm" id="driverLicenseState">—</span>
        </div>
        <div class="row" style="margin:8px 0">
          <button class="small" onclick="driverSaveCfg()">保存配置</button>
        </div>
        <div class="card" id="driverCfCard" style="margin-top:12px">
          <div class="card-title">Cloudflare 求解器（FlareSolverr） <span class="pill off" id="driverCfPill">未配置</span></div>
          <p class="card-sub">部分影视站点用 Cloudflare 挑战页挡住抓取。接入 FlareSolverr 后，引擎抓不到正文或抓到的是挑战页时会把页面交给它过一次验证（普通挑战可解，被 WAF 硬封的站点仍然不行，只会快速失败）。求解器与本机同网段时填它的 /v1 地址；解挑战需要走代理才能访问目标站点时再填代理。</p>
          <label class="field"><span>求解器地址</span>
            <input type="text" id="driverCfSolver" placeholder="如 http://192.168.31.168:8193/v1；留空 = 关闭兜底" autocomplete="off"/></label>
          <label class="field"><span>解挑战代理（可选）</span>
            <input type="text" id="driverCfProxy" placeholder="http://user:pass@host:port；留空 = 直连" autocomplete="off"/></label>
          <div class="row" style="margin:0 0 8px;gap:8px;align-items:center;flex-wrap:wrap">
            <button class="small" id="driverCfSaveBtn" onclick="driverCfSave()">保存求解器</button>
            <button class="small ghost" id="driverCfClearBtn" onclick="driverCfClear()">关闭兜底</button>
            <input type="text" id="driverCfTestUrl" placeholder="测试地址（留空用默认检测站）" style="flex:1;min-width:220px" autocomplete="off"/>
            <button class="small ghost" id="driverCfTestBtn" onclick="driverCfTest()">测试解挑战</button>
          </div>
          <div class="hint" id="driverCfState">—</div>
          <div class="hint sm" id="driverCfFile" style="word-break:break-all"></div>
        </div>
        <div class="subgrp">
          <div class="subrow"><span>上次拉取</span><span id="driverLastPull">尚未拉取</span></div>
          <div class="subrow"><span>站点 / 已登记源</span><span id="driverCounts">—</span></div>
          <div class="subrow"><span>最近错误</span><span id="driverError">—</span></div>
        </div>
        <div class="row" style="margin:10px 0;gap:8px;flex-wrap:wrap;align-items:center">
          <button class="primary small" id="driverEnableBtn" onclick="driverEnable()">启用并拉取</button>
          <button class="small" id="driverPullBtn" onclick="driverPull()">立即拉取</button>
          <button class="small ghost" id="driverDisableBtn" onclick="driverDisable()">停用</button>
        </div>
        <div class="hint" id="driverMsg"></div>
        <div class="subgrp" style="margin-top:12px">
          <div class="subrow"><span>站点管理</span><span class="hint sm">修改地址会重新探测并校验，校验不通过会自动停用</span></div>
          <div id="driverSites" style="margin-top:6px"></div>
        </div>
        <div class="card" id="driverParseCard" style="margin-top:12px">
          <div class="card-title">解析并接入站点 <span class="pill off" id="driverParsePill">未开始</span></div>
          <p class="card-sub">填一个影视网站主页，点一次就行：驱动先探测站点结构，苹果 CMS 接口 / 黄果 dx150 / lua 爬虫直接接入并校验（列表 / 详情 / 播放 / 清单）；普通影视网页自动生成 drpy / TVBox 解析规则，并自测「首页分类 + 搜索」。识别出来的站会立刻登记为源，可在「独立库」查看。</p>
          <div class="row" style="display:grid;grid-template-columns:1fr 150px 150px auto;gap:10px;align-items:center" id="driverAddRow">
            <input type="text" id="driverAddUrl" placeholder="影视网站地址，如 https://example.com/"/>
            <input type="text" id="driverAddName" placeholder="名称（可选）" autocomplete="off"/>
            <input type="text" id="driverAddId" placeholder="站点 id（可选）" autocomplete="off"/>
            <button class="primary small" id="driverParseBtn" style="justify-content:center" onclick="driverParseSite()">解析并接入</button>
          </div>
          <div class="row" style="gap:10px;align-items:center;margin-top:8px;flex-wrap:wrap">
            <input type="text" id="driverAddKeyword" placeholder="自测搜索词（默认 庆余年，仅普通网页规则用到）" autocomplete="off" style="min-width:260px"/>
          </div>
          <details style="margin-top:8px">
            <summary class="hint sm" style="cursor:pointer">没有可探测的接口？粘贴 lua 爬虫代码（TVBox 格式，可选）</summary>
            <textarea id="driverAddLua" rows="7" spellcheck="false" style="width:100%;margin-top:8px;font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12px" placeholder="只填这里也能接入：驱动把代码交给引擎落盘，校验列表 / 详情 / 播放清单后登记为源。站点地址可留空（脚本里硬编码了域名），也可以在上面填主页当地址提示。"></textarea>
            <div class="hint sm" style="margin-top:6px">脚本至少要实现 detailContent；没有 homeContent 时要填站点地址，分类从首页链接识别。</div>
          </details>
          <style>
            #driverSteps{margin-top:10px}
            .drv-card{border:1px solid var(--line,rgba(127,127,127,.28));border-radius:10px;padding:10px 12px;background:rgba(127,127,127,.06)}
            .drv-head{display:flex;align-items:center;gap:8px;font-size:13px;font-weight:600;margin-bottom:4px}
            .drv-badge{margin-left:auto;font-size:11px;font-weight:500;padding:1px 8px;border-radius:999px;background:rgba(127,127,127,.18);font-variant-numeric:tabular-nums}
            .drv-step{display:grid;grid-template-columns:16px 1fr auto;gap:8px;align-items:start;padding:5px 0 5px 0;font-size:13px;line-height:1.5;border-top:1px dashed rgba(127,127,127,.16)}
            .drv-step:first-of-type{border-top:none}
            .drv-ic{width:16px;height:16px;line-height:16px;text-align:center;border-radius:50%;font-size:11px;margin-top:2px;flex:none}
            .drv-step.ok .drv-ic{background:rgba(46,204,113,.18);color:#2ecc71}
            .drv-step.fail .drv-ic{background:rgba(231,76,60,.2);color:#e74c3c}
            .drv-step.wait .drv-ic{background:rgba(127,127,127,.16);position:relative}
            .drv-step.wait .drv-ic::after{content:"";position:absolute;inset:2px;border-radius:50%;border:2px solid rgba(127,127,127,.55);border-top-color:transparent;animation:drvspin .8s linear infinite}
            @keyframes drvspin{to{transform:rotate(360deg)}}
            .drv-step.wait .drv-name{opacity:.7}
            .drv-step.fail .drv-name{color:#e74c3c}
            .drv-detail{opacity:.72;font-size:12px;margin-top:1px;word-break:break-all}
            .drv-ms{font-size:11px;opacity:.6;font-variant-numeric:tabular-nums;margin-top:2px}
          </style>
          <div id="driverSteps" style="display:none"></div>
          <div class="hint" id="driverAddMsg">探测通常需要几十秒（首页 + 分类 + 详情 + 取流）；普通网页还会跑一次搜索自测。首次接入可能 1-3 分钟，请勿关闭页面。</div>
        </div>
        <div class="row" style="margin-top:8px;display:none;grid-template-columns:150px 1fr 1fr auto auto;gap:10px" id="driverEditRow">
          <input type="text" id="driverEditName" placeholder="名称" autocomplete="off"/>
          <input type="text" id="driverEditUrl" placeholder="新地址（留空不改）" autocomplete="off"/>
          <span class="hint" id="driverEditWho"></span>
          <button class="primary small" onclick="driverSiteSaveEdit()">保存修改</button>
          <button class="small ghost" onclick="driverSiteCancelEdit()">取消</button>
        </div>
      </div>

    </section>

    <!-- ============ 懂片帝（独立模块：官方账号 / AI 找片 / 独立媒体库） ============ -->
    <section class="page" id="page-dongpian">
      <h2 class="page-title">懂片帝</h2>
      <p class="page-desc">懂片帝独立模块：单独列出官方账号与额度、AI 找片入口，并可生成独立媒体库。片名搜索仍会进入飞牛原生搜索；独立库则可在飞牛影视媒体库中直接浏览懂片帝片库。</p>

      <div class="card" id="dpAccountCard">
        <div class="card-title">官方账号与额度 <span class="pill off" id="dpAuthPill">读取中</span></div>
        <p class="card-sub">匿名访客每天有免费词元额度；官方注册账号登录后使用账号额度（以官方接口实际显示为准）。密码只用于本次登录，不保存；本机只保存官方会话 Cookie。</p>
        <div class="subgrp">
          <div class="subrow"><span>当前身份</span><span id="dpIdentity">—</span></div>
          <div class="subrow"><span>今日词元</span><span id="dpQuota">—</span></div>
          <div class="subrow"><span>估算 AI 找片</span><span id="dpEstimate">—</span></div>
          <div class="subrow"><span>额度重置</span><span id="dpReset">—</span></div>
        </div>
        <div class="hint" id="dpAuthMsg">正在读取懂片帝账号状态…</div>
        <div id="dpLoginBox">
          <div class="row" style="gap:8px;flex-wrap:wrap;align-items:center;margin-top:8px">
            <button class="primary small" id="dpQrBtn" onclick="dpQrStart()">官方 APP 扫码登录</button>
            <span class="hint sm">用已登录懂片帝的 APP 或网页「扫一扫」，自动使用官方账号额度</span>
          </div>
          <div id="dpQrBox" style="display:none;text-align:center;margin-top:8px">
            <img id="dpQrImg" alt="官方登录二维码" style="width:200px;height:200px;border-radius:12px;background:#f6f3eb;border:1px solid var(--line)"/>
            <div class="hint sm" id="dpQrState" style="margin-top:6px">正在生成二维码…</div>
            <button class="small ghost" onclick="dpQrCancel()">取消扫码</button>
          </div>
          <div class="row" style="gap:8px;flex-wrap:wrap;align-items:center;margin-top:10px">
            <input type="text" id="dpAccount" placeholder="官方账号（手机号 / 邮箱 / 用户名）" autocomplete="username" style="flex:1;min-width:220px"/>
            <input type="password" id="dpPassword" placeholder="官方密码" autocomplete="current-password" style="flex:1;min-width:180px"/>
            <button class="primary small" id="dpLoginBtn" onclick="dpLogin()">登录官方账号</button>
          </div>
          <div class="hint sm">还没有账号？<a href="https://www.dongpian.ai/" target="_blank" rel="noopener">到官方站点注册</a>，或在本页直接注册；注册/登录后的官方额度（如 1000 次元，以官方为准）会在上方按官方接口显示。</div>
          <details id="dpRegBox" style="margin-top:8px" ontoggle="if(this.open)dpCaptchaRefresh()">
            <summary class="hint sm" style="cursor:pointer">注册官方账号</summary>
            <div style="margin-top:8px">
              <div class="row" style="gap:8px;flex-wrap:wrap;align-items:center">
                <input type="text" id="dpRegAccount" placeholder="注册账号（手机号 / 邮箱 / 用户名）" autocomplete="username" style="flex:1;min-width:200px"/>
                <input type="password" id="dpRegPassword" placeholder="设置密码（至少 8 位，以官方要求为准）" autocomplete="new-password" style="flex:1;min-width:180px"/>
                <input type="password" id="dpRegConfirm" placeholder="确认密码" autocomplete="new-password" style="flex:1;min-width:140px"/>
              </div>
              <div class="row" style="gap:8px;flex-wrap:wrap;align-items:center;margin-top:6px">
                <input type="text" id="dpRegInvite" placeholder="邀请码（选填）" autocomplete="off" style="flex:1;min-width:140px"/>
                <input type="text" id="dpRegCaptcha" placeholder="图形验证码" autocomplete="off" style="flex:1;min-width:140px"/>
                <button class="small ghost" onclick="dpCaptchaRefresh()">刷新验证码</button>
              </div>
              <div class="row" style="gap:8px;flex-wrap:wrap;align-items:center;margin-top:6px">
                <img id="dpRegCaptchaImg" alt="注册验证码" style="height:56px;width:160px;border-radius:8px;border:1px solid var(--line);background:var(--card);display:none"/>
                <button class="primary small" id="dpRegBtn" onclick="dpRegister()">注册官方账号</button>
                <span class="hint sm" id="dpRegMsg">注册请求会发送到懂片帝官方站点。</span>
              </div>
            </div>
          </details>
          <details style="margin-top:8px">
            <summary class="hint sm" style="cursor:pointer">登录不上？用官方 Cookie 导入</summary>
            <textarea id="dpCookie" rows="3" spellcheck="false" placeholder="ai_movie_session=..." style="width:100%;margin-top:6px;font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12px"></textarea>
            <div class="row" style="margin-top:6px"><button class="small ghost" onclick="dpImportCookie()">导入 Cookie</button><span class="hint sm">从已登录官方站点的浏览器复制，只保存会话值。</span></div>
          </details>
        </div>
        <div class="row" id="dpLogoutRow" style="display:none;margin-top:8px">
          <button class="small ghost" onclick="dpLogout()">退出官方账号</button>
        </div>
      </div>

      <div class="card" id="dpInviteCard">
        <div class="card-title">邀请奖励 <span class="pill off" id="dpInvitePill">读取中</span></div>
        <p class="card-sub">邀请好友注册 / 有效活跃可获得懂片帝官方词元奖励；登录后显示你的专属邀请码与进度（额度与规则以官方接口实际显示为准）。</p>
        <div class="subgrp">
          <div class="subrow"><span>邀请码</span><span id="dpInviteCode">—</span></div>
          <div class="subrow"><span>邀请链接</span><span id="dpInviteLink" style="word-break:break-all">—</span></div>
          <div class="subrow"><span>奖励规则</span><span id="dpInviteReward">—</span></div>
          <div class="subrow"><span>邀请进度</span><span id="dpInviteProgress">—</span></div>
        </div>
        <div class="row" style="gap:8px;flex-wrap:wrap;align-items:center;margin-top:8px">
          <button class="small ghost" onclick="loadDongpianInvite()">刷新邀请信息</button>
          <button class="small ghost" onclick="dpCopyInvite()">复制邀请链接</button>
          <span class="hint sm" id="dpInviteMsg">—</span>
        </div>
      </div>

      <div class="card" id="dpLibCard">
        <div class="card-title">独立媒体库 <span class="pill" id="dpLibPill">—</span></div>
        <p class="card-sub">把懂片帝单独列成飞牛影视媒体库里的一张库卡（不是泛搜里的一条线路）。库内片库浏览、片名搜索不消耗 AI 词元。</p>
        <div class="row" style="gap:8px;flex-wrap:wrap;align-items:center">
          <button class="small" id="dpLibBtn" onclick="dpToggleLibrary()">在飞牛影视显示懂片帝独立库</button>
          <span class="hint" id="dpLibMsg">—</span>
        </div>
      </div>

      <div class="card" id="dpAiCard">
        <div class="card-title">AI 找片 <span class="pill off" id="dpAiPill">空闲</span></div>
        <p class="card-sub">输入剧情或偏好，调用官方 AI 找片。AI 找片会消耗上方词元（实测一次最低约 1 万词元）；普通片名请用飞牛原生搜索或独立库，不扣 AI 词元。</p>
        <div class="row" style="gap:8px;flex-wrap:wrap;align-items:center">
          <input type="text" id="dpPrompt" placeholder="例如：找一部高智商悬疑反转电影" style="flex:1;min-width:260px" onkeydown="if(event.key==='Enter')dpAiSearch()"/>
          <button class="primary small" id="dpAiBtn" onclick="dpAiSearch()">AI 找片</button>
        </div>
        <div class="row" style="gap:6px;flex-wrap:wrap;margin-top:7px">
          <span class="hint sm">试试：</span>
          <button class="small ghost" onclick="dpAiExample('找一部高分恐怖片')">高分恐怖片</button>
          <button class="small ghost" onclick="dpAiExample('找一部高智商悬疑反转电影')">悬疑反转电影</button>
          <button class="small ghost" onclick="dpAiExample('主角穿越或重生逆袭的爽感短剧')">穿越重生短剧</button>
        </div>
        <div class="row" id="dpAiHistoryRow" style="display:none;gap:6px;flex-wrap:wrap;margin-top:6px">
          <span class="hint sm">最近：</span><span id="dpAiHistory" class="row" style="gap:6px;flex-wrap:wrap"></span>
          <button class="small ghost" onclick="dpAiHistoryClear()">清空</button>
        </div>
        <div class="hint" id="dpAiMsg">—</div>
        <div id="dpAiAnswer" class="hint" style="display:none;white-space:pre-wrap;line-height:1.6"></div>
        <div id="dpAiCards" class="dp-cards" style="margin-top:10px"></div>
      </div>

      <style>
        .dp-cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:10px}
        .dp-card{border:1px solid var(--line);border-radius:10px;overflow:hidden;background:rgba(127,127,127,.05);display:flex;flex-direction:column}
        .dp-card img{width:100%;aspect-ratio:2/3;object-fit:cover;background:rgba(127,127,127,.12);display:block}
        .dp-card .dp-t{padding:8px 9px 2px;font-size:12px;font-weight:600;line-height:1.35;word-break:break-word}
        .dp-card .dp-tag{display:inline-block;margin-right:4px;padding:1px 5px;border-radius:5px;background:var(--accent-soft);color:var(--accent-strong);font-size:10px;font-weight:700;vertical-align:1px;white-space:nowrap}
        .dp-card .dp-tag svg{width:12px;height:12px;vertical-align:-1px;stroke-width:1.8}
        .dp-card .dp-m{padding:0 9px 6px;font-size:11px;opacity:.65;word-break:break-word}
        .dp-card .dp-b{margin:auto 9px 9px;padding-top:4px}
      </style>
    </section>


    <!-- ============ 播放设置 ============ -->
    <section class="page" id="page-playback">
      <h2 class="page-title">播放设置</h2>
      <p class="page-desc">按标签切换：线路/直连、预加载缓存、高级、弹幕、去广告。仅管理播放链路，不改变订阅、源站或媒体库配置。</p>
      <div class="play-tabs" id="playTabs">
        <button type="button" class="on" data-tab="lines" onclick="playTab('lines')">线路与直连</button>
        <button type="button" data-tab="prefetch" onclick="playTab('prefetch')">预加载缓存</button>
        <button type="button" data-tab="advanced" onclick="playTab('advanced')">高级：画质/裁剪</button>
        <button type="button" data-tab="danmaku" onclick="playTab('danmaku')">弹幕</button>
        <button type="button" data-tab="ads" onclick="playTab('ads')">去广告</button>
      </div>
      <div class="play-tabs-note">常用功能在前三个标签；「画质」只影响线路菜单排序，不转码、不改变片源清晰度；「片头裁剪」只对指定源生效，默认 0，一般不用改。</div>
      <div class="card play-panel" id="v146PlayCard" data-play-panel="advanced">
        <div class="card-title">高级：线路排序 / 片头裁剪 / 显示名 <span class="pill off" id="v146PlayPill">读取中</span></div>
        <p class="card-sub">一般保持默认即可。码率偏好只影响播放器线路菜单的排序与上限过滤，不做转码、不改片源清晰度；片头裁剪只对指定源按秒裁掉开头，留 0 不裁，不修改源站文件；线路显示名只改菜单文字。</p>
        <div class="fx-grid">
          <label class="field"><span>线路排序偏好（按码率）</span>
            <select id="v146Brmode">
              <option value="auto">自动（按网络与片源）</option>
              <option value="high">优先高码率</option>
              <option value="low">优先低码率</option>
            </select></label>
          <label class="field"><span>线路码率上限（kbps，0 = 不限）</span>
            <input type="number" id="v146BrCap" min="0" max="100000" step="500" placeholder="0"/></label>
        </div>
        <div class="btn-row" style="margin-top:10px">
          <button class="primary small" onclick="v146PlaySave()">保存码率偏好</button>
          <span class="hint" id="v146PlayMsg"></span>
        </div>
        <div class="sec-title" style="margin-top:16px">片头裁剪（按源删除开头若干秒）</div>
        <p class="card-sub">只影响该源出流的清单起始时间；作用于播放当下，不改变源站文件。留 0 表示不裁。</p>
        <table>
          <thead><tr><th>源</th><th style="width:150px">裁剪秒数</th></tr></thead>
          <tbody id="v146TrimRows"><tr><td colspan="2" class="muted">读取中…</td></tr></tbody>
        </table>
        <div class="btn-row"><button class="small" onclick="v146TrimSave()">保存片头裁剪</button>
          <span class="hint" id="v146TrimMsg"></span></div>
        <div class="sec-title" style="margin-top:16px">线路显示名（可选）</div>
        <p class="card-sub">只改播放器线路菜单里显示的名字，不影响资源站名称与媒体库标题；留空用默认名。</p>
        <table>
          <thead><tr><th>资源站</th><th style="width:220px">显示名</th></tr></thead>
          <tbody id="v146AliasRows"><tr><td colspan="2" class="muted">读取中…</td></tr></tbody>
        </table>
        <div class="btn-row"><button class="small" onclick="v146AliasSave()">保存显示名</button>
          <span class="hint" id="v146AliasMsg"></span></div>
      </div>

      <div class="card play-panel" id="dmCard" data-play-panel="danmaku">
        <div class="card-title">弹幕 <span class="pill off" id="dmPill">读取中</span></div>
        <p class="card-sub">可选组件：danmu_api 不随本安装包分发，点「安装组件」会下载到数据目录、装好即自动启动，
          之后默认走本机 <code>127.0.0.1:端口</code>，<b>不需要填外部地址</b>；只有想复用别人/别的机器上的实例时才填。
          弹幕只多一次接口请求，失败全静默，不参与起播与选线。</p>
        <label class="switch-row"><input type="checkbox" id="dmEnabled"/>
          <span>在播放器中加载弹幕<span class="sub">关闭后播放器完全不请求弹幕接口</span></span></label>
        <div class="fx-grid">
          <label class="field"><span>外部实例地址（留空 = 用本地组件）</span>
            <input type="text" id="dmBase" placeholder="http://192.168.1.10:19321" spellcheck="false"/></label>
          <label class="field"><span>本地端口</span>
            <input type="number" id="dmPort" min="1024" max="65535" step="1"/></label>
        </div>
        <label class="switch-row"><input type="checkbox" id="dmAuto"/>
          <span>随服务自动启动<span class="sub">只在本地组件模式下生效；启动失败不影响播放</span></span></label>
        <label class="switch-row"><input type="checkbox" id="dmNativeSub"/>
          <span>官方 App 里以字幕轨显示弹幕<span class="tag">主方案</span>
            <span class="sub">飞牛影视 App（手机/平板/TV）没有弹幕层，但播放器带 libass：把弹幕生成 ASS 字幕轨
              随播放接口下发，播放中打开字幕菜单会多一条「弹幕」，选中即显示滚动弹幕（首次 1–7 秒，之后走缓存）。
              网页端不受影响。</span></span></label>
        <div class="fx-grid" style="margin-top:8px">
          <label class="field"><span>弹幕时间偏移（秒）</span>
            <input type="number" id="dmSubOffset" min="-600" max="600" step="1" value="0"/></label>
          <span class="hint">片源开头带广告/片头时用来对齐：正数＝弹幕整体延后，负数＝提前。只影响字幕轨弹幕。</span>
        </div>
        <div class="btn-row" style="margin-top:10px">
          <button class="primary small" onclick="dmSave()">保存设置</button>
          <button class="small" id="dmInstallBtn" onclick="dmInstall()">安装组件</button>
          <button class="small" onclick="dmStart()">启动</button>
          <button class="small" onclick="dmStop()">停止</button>
          <button class="small ghost" onclick="dmUninstall()">卸载</button>
          <span class="hint" id="dmMsg"></span>
        </div>
        <div class="sec-title" style="margin-top:16px">测试匹配</div>
        <div class="fx-grid">
          <label class="field"><span>片名</span><input type="text" id="dmTestTitle" placeholder="例如 庆余年"/></label>
          <label class="field"><span>季 / 集</span>
            <div style="display:flex;gap:8px;align-items:center">
              <input type="number" id="dmTestSeason" min="0" max="99" value="1" style="width:80px"/>
              <span class="muted">/</span>
              <input type="number" id="dmTestEpisode" min="0" max="9999" value="1" style="width:90px"/>
            </div></label>
        </div>
        <div class="btn-row"><button class="small" onclick="dmTest()">测试匹配</button>
          <span class="hint" id="dmTestMsg"></span></div>
        <div class="sec-title" style="margin-top:16px">各端播放</div>
        <p class="card-sub" style="margin-top:0">Web 用下面这个自带弹幕的播放页；TV / 手机 / iOS 把客户端里的
          <b>弹幕接口</b>填成对应地址即可（匹配与弹幕数据共用，客户端不用直连组件端口）。</p>
        <div class="btn-row">
          <button class="small" onclick="dmOpenPlayer()">打开弹幕播放页</button>
          <button class="small ghost" onclick="dmCopyApi()">复制客户端弹幕地址</button>
          <span class="hint" id="dmApiHint">播放页需要 guid，可从影片/线路卡链接里带过来</span>
        </div>
        <code class="dm-api" id="dmApiUrl"></code>
        <div class="btn-row" style="margin-top:10px">
          <button class="small ghost" onclick="dmCopyFongmi()">复制 FongMi / OK影视 弹幕接口</button>
          <span class="hint" id="dmFongmiHint">支持 {name}/{episode} 占位，客户端不要填成 /v/danmaku 根路径</span>
        </div>
        <code class="dm-api" id="dmFongmiUrl"></code>
        <div class="btn-row" style="margin-top:10px">
          <button class="small ghost" onclick="dmCopyAss()">复制弹幕字幕轨地址</button>
          <span class="hint" id="dmAssHint">给官方 App 手动挂「外挂字幕」用；App 内自动下发则不用填</span>
        </div>
        <code class="dm-api" id="dmAssUrl"></code>
        <div class="sec-title" style="margin-top:16px">弹幕版（可选兜底：烧进画面）</div>
        <p class="card-sub" style="margin-top:0">iOS 与系统播放器没有弹幕渲染层，只能把弹幕烧进画面。生成后这部片的
          线路墙会多一条 <b>弹幕版</b> 线路，点它播放即可；不影响默认秒播。后台单并发转码，
          1080p 约占 0.1～1 个核。</p>
        <div class="btn-row">
          <button class="small" onclick="dmBurnStart()">为当前播放生成弹幕版</button>
          <button class="small ghost" onclick="dmBurnRefresh(true)">刷新进度</button>
          <button class="small ghost" onclick="dmBurnClean()">清理烧录缓存</button>
          <span class="hint" id="dmBurnHint">先在任意客户端播放该片一集，再点生成</span>
        </div>
        <div class="hint" id="dmBurnCache" style="margin-top:6px">缓存统计中…</div>
        <pre class="dm-log" id="dmBurnLog" hidden></pre>
        <pre class="dm-log" id="dmLog" hidden></pre>
      </div>

      <div class="card play-panel on" id="playLineCard" data-play-panel="lines">
        <div class="card-title">线路与直连</div>
        <label class="switch-row"><input type="checkbox" id="lineFastest"/>
          <span>自动选最快线路<span class="sub">起播时并行测速、自动选首字节最快的线路；同一集短时间内固定用它</span></span></label>
        <label class="field" style="max-width:260px"><span>参与测速的线路数</span>
          <input type="number" id="fastestMax" min="2" max="12" style="width:100%"/></label>
        <label class="field" style="max-width:260px"><span>测速超时（秒）</span>
          <input type="number" id="fastestTimeout" min="1" max="10" step="0.5" style="width:100%"/></label>
        <label class="switch-row"><input type="checkbox" id="lineAutofail"/>
          <span>坏线自动切换<span class="sub">当前线路失效/文件不存在时自动换到可用线路，并短时跳过坏线（关闭则纯手动切线）</span></span></label>
        <label class="switch-row"><input type="checkbox" id="wallPreresolve"/>
          <span>线路墙预解析<span class="sub">出墙后对墙前最多 2 张非直放卡后台预解析，点开即播；网盘线永不预解析/不预转存</span></span></label>
        <label class="switch-row"><input type="checkbox" id="linepredict"/>
          <span>本片线路预测<span class="sub">浏览海报时轻量探活预测本片最快线，点播放零竞速；关闭只影响预热，不改选线</span></span></label>
        <label class="switch-row"><input type="checkbox" id="iosNextPreload"/>
          <span>iOS 下一集预加载<span class="sub">当前集播放稳定（转封装完成、CPU 回落）后，后台准备同剧同线下一集，最多 1 集、仅片长 >1 分钟；默认关闭，失败不影响当前播放，关闭即回原行为。低配 NAS 开启后可能增加 CPU/带宽占用，短剧/低配设备收益有限，建议按需开启。</span></span></label>
        <label class="switch-row"><input type="checkbox" id="directPlay"/>
          <span>混合直连（视频分片不经 NAS 中转）<span class="sub">仅对验证可裸连的普通 HLS 直放线生效，播放端直连源站分片以省 NAS 带宽/负载；加密、去广告、解析线、网盘等自动回退中转。默认关闭。直连分片不经过本机 /seg，预加载不会拦截、改写或强制切回 NAS；它只服务经 NAS 代理的分片。</span></span></label>
        <div class="btn-row"><button class="primary small" onclick="saveLines()">保存播放设置</button></div>
      </div>
      <div class="card play-panel" id="segCacheCard" data-play-panel="prefetch">
        <div class="card-title">预加载与缓存 <span class="pill on">推荐值已内置</span></div>
        <p class="card-sub">默认就是推荐配置：内存预取 3 片 / 并发 2 / 128MB / 120 秒；磁盘池 2GB / 24 小时；整集预加载开启。磁盘池命中或分片已缓存时由 NAS 直接下发。<b>直连播放</b>时视频分片由播放端直连源站，不经过本机 /seg，预加载不会拦截、改写或强制回中转到 NAS；只有回退到 NAS 中转的分片才会使用缓存池。</p>
        <div class="play-quick"><b>一键推荐</b><span>不确定怎么填就点右侧：恢复“内存 3 片 / 并发 2 / 128MB / 120s + 磁盘 2GB / 24h + 整集预加载”。</span><button type="button" class="small" onclick="segPresetFill();saveLines()">填入并保存推荐值</button><span class="hint" id="segPresetMsg"></span></div>
        <label class="switch-row"><input type="checkbox" id="segPrefetch"/>
          <span>分片并行预拉取（内存+磁盘缓存池）<span class="sub">播放 HLS 分片时，后台按清单顺序并行预取后续分片；内存池命中直接返回，开启磁盘池后命中也可由 NAS 本地磁盘下发。网盘线不参与，失败不影响当前分片。低配/带宽紧张可减少预取片数或关闭。</span></span></label>
        <label class="field" style="max-width:260px"><span>预取后续分片数（内存窗口，1-8）</span>
          <input type="number" id="segPrefetchAhead" min="1" max="8" style="width:100%"/></label>
        <label class="field" style="max-width:260px"><span>预取并发（1-8）</span>
          <input type="number" id="segPrefetchConcurrency" min="1" max="8" style="width:100%"/></label>
        <label class="field" style="max-width:260px"><span>内存缓存上限（MB，8-1024）</span>
          <input type="number" id="segPrefetchCacheMb" min="8" max="1024" style="width:100%"/></label>
        <label class="field" style="max-width:260px"><span>内存缓存有效期（秒，10-600）</span>
          <input type="number" id="segPrefetchTtl" min="10" max="600" style="width:100%"/></label>
        <label class="switch-row"><input type="checkbox" id="segPrefetchDisk"/>
          <span>NAS 磁盘分片缓存池<span class="sub">预取分片同时落盘到 state/seg-cache；播放器再次请求/源站卡顿时由 NAS 本地磁盘直接下发。默认开启；单测环境默认不落盘。</span></span></label>
        <label class="field" style="max-width:260px"><span>磁盘缓存上限（MB，64-8192）</span>
          <input type="number" id="segPrefetchDiskMb" min="64" max="8192" style="width:100%"/></label>
        <label class="field" style="max-width:260px"><span>磁盘缓存有效期（秒，60-604800）</span>
          <input type="number" id="segPrefetchDiskTtl" min="60" max="604800" style="width:100%"/></label>
        <label class="switch-row"><input type="checkbox" id="segPrefetchEpisode"/>
          <span>整集预加载<span class="sub">首次播放某个分片后，按清单顺序后台预取该集剩余分片进磁盘池（受磁盘上限/有效期约束）；需要磁盘池开启。会提前占用带宽和磁盘，按需开启。</span></span></label>
        <label class="field" style="max-width:260px"><span>整集预取上限（片，0=不限制）</span>
          <input type="number" id="segPrefetchEpisodeLimit" min="0" max="2000" style="width:100%"/></label>
        <div class="btn-row"><button class="primary small" onclick="saveLines()">保存播放设置</button><span class="hint">保存后立即生效；整集预加载只在源站带宽充足时建议开启。</span></div>
      </div>
      <div class="card play-panel" data-play-panel="ads">
        <div class="card-title">播放去广告（m3u8 流层）
          <label style="float:right;display:flex;align-items:center;gap:6px;font-size:12px;font-weight:400;cursor:pointer">
            <input type="checkbox" id="adfEnable" style="width:14px;height:14px;accent-color:var(--accent)" onchange="toggleAdfilter(this.checked)"/> 启用去广告</label></div>
        <p class="card-sub">播放时实时检测当前线路并去除广告，兼容 TVBox / OK影视 Pro：<strong>① 动态检测</strong>——按分片间断边界、切片时长模式、CDN 切换、片头/片中位置实时识别广告段（无需订阅自带规则）；<strong>② 订阅 rules</strong>——导入订阅时自动收录其去广告正则，按线路域名精准剥除；<strong>③ 选集过滤</strong>——剔除“关注公众号/加微信/下载APP”假选集。识别不确定或可能误伤时自动保留，不影响播放。</p>
        <div style="margin:6px 0">
          <label style="display:flex;align-items:center;gap:6px;font-size:13px;cursor:pointer">
            <input type="checkbox" id="adfDynamic" style="width:14px;height:14px;accent-color:var(--accent)" onchange="toggleAdfilterDynamic(this.checked)"/>
            播放时动态检测（识别订阅未提供规则的广告段）</label>
        </div>
        <div id="adfStatus" class="muted sm" style="margin-top:6px">正在加载去广告规则…</div>
      </div>
    </section>

    <!-- ============ 搜索设置 ============ -->
    <section class="page" id="page-search">
      <h2 class="page-title">搜索设置</h2>
      <p class="page-desc">控制聚合搜索的排序、在线注入条数与噪音词过滤；只影响搜索结果展示，不改变线路选择与播放策略。</p>
      <div class="card">
        <label class="switch-row"><input type="checkbox" id="onlineFirst"/>
          <span>在线资源结果前排展示<span class="sub">在线片库更齐全；关闭则本地优先</span></span></label>
        <label class="field" style="max-width:240px"><span>每个关键词最多注入条数</span>
          <input type="number" id="maxn" min="1" max="50" style="width:100%"/></label>
        <label class="switch-row"><input type="checkbox" id="searchWall"/>
          <span>搜索结果点开先看线路墙<span class="sub">默认开启：与首页一致，点搜索卡先按来源选线路再播放；关闭则恢复集数聚合、点开直接播最优线路</span></span></label>
        <label class="switch-row"><input type="checkbox" id="junk"/>
          <span>按关键词过滤噪音<span class="sub">标题或备注命中噪音词则不注入</span></span></label>
        <label class="field"><span>噪音关键词 <span id="kwN" class="muted"></span>
          <span style="float:right">
            <button class="small" type="button" onclick="resetKw()">恢复默认</button>
            <button class="small" type="button" onclick="toggleKwEdit()">批量编辑</button>
          </span></span>
          <div id="kwChips" style="display:flex;flex-wrap:wrap;gap:6px;margin-bottom:8px"></div>
          <div id="kwEdit" style="display:none;margin-bottom:8px">
            <textarea id="kwArea" rows="4" placeholder="每行一个，或逗号/顿号分隔，如：解说,预告片,花絮,枪版"></textarea>
            <button class="small" type="button" onclick="applyKwText()" style="margin-top:6px">应用文本</button>
          </div>
          <div class="row"><input type="text" id="kwAdd" placeholder="添加关键词后回车" style="flex:1"/>
            <button class="small" type="button" onclick="addKw()">添加</button></div>
        </label>
        <div class="btn-row"><button class="primary small" onclick="saveCfg()">保存设置</button></div>
      </div>

    </section>

    <!-- ============ 网络与代理 ============ -->
    <section class="page" id="page-network">
      <h2 class="page-title">网络与代理</h2>
      <p class="page-desc">三类代理分别服务订阅下载、资源站取源和版本更新，配置彼此独立；视频分片与播放策略不因此改变。</p>
      <div class="card">
        <div class="card-title">订阅抓取代理（可选）
          <label style="float:right;display:flex;align-items:center;gap:6px;font-size:12px;font-weight:400;cursor:pointer">
            <input type="checkbox" id="subProxyEnable" style="width:14px;height:14px;accent-color:var(--accent)" onchange="onSubProxyToggle()"/> 启用代理</label></div>
        <p class="card-sub">仅用于<strong>拉取订阅配置与 DRPY JavaScript 规则</strong>（GitHub 等被墙/解析失败时可走 Clash）。<strong>播放、搜索、CMS 探测一律不走此代理</strong>。形如 <code>http://用户:密码@主机:端口</code>，清空=直连。</p>
        <div class="row">
          <input type="text" id="subProxyUrl" placeholder="http://Clash:密码@192.168.x.x:7890" style="flex:2" disabled/>
          <button class="small" id="subProxySaveBtn" onclick="saveSubProxy(true)" disabled>保存并测试</button>
          <button class="small" id="subProxyClearBtn" onclick="clearSubProxy()" disabled>清空(直连)</button>
        </div>
        <div id="subProxyMsg" class="muted sm" style="margin-top:6px"></div>
      </div>
      <div class="card">
        <div class="card-title">资源站取源代理（可选 · 直连慢时）</div>
        <p class="card-sub">仅用于搜索、分类深翻、测速和播放地址解析；视频分片仍直连，不占代理带宽。留空即直连，不改变现有播放策略。</p>
        <div class="row">
          <label style="display:flex;align-items:center;gap:6px;font-size:13px;cursor:pointer">
            <input type="checkbox" id="srcProxyEnable" style="width:14px;height:14px;accent-color:var(--accent)" onchange="onSrcProxyToggle()"/> 已配置代理</label>
        </div>
        <div class="row">
          <input type="text" id="srcProxyUrl" placeholder="http://Clash:密码@192.168.x.x:7890" style="flex:2" disabled/>
          <button class="small primary" id="srcProxySaveBtn" onclick="saveSrcProxy(true)" disabled>保存并测速</button>
          <button class="small ghost danger" id="srcProxyClearBtn" onclick="clearSrcProxy()" disabled>清空</button>
        </div>
        <div class="seg" id="srcProxyMode" style="margin-top:10px" role="tablist">
          <button type="button" data-mode="auto" onclick="setSrcProxyMode('auto')">智能（推荐）</button>
          <button type="button" data-mode="on" onclick="setSrcProxyMode('on')">始终走代理</button>
          <button type="button" data-mode="off" onclick="setSrcProxyMode('off')">全部直连</button>
        </div>
        <div class="hint" id="srcProxyModeHint" style="margin-top:6px"></div>
        <div id="srcProxyMsg" class="muted sm" style="margin-top:6px"></div>
      </div>
      <div class="card">
        <div class="card-title">版本更新代理（可选）</div>
        <p class="card-sub">仅用于检查版本与下载统一安装包；仅本机保存、不随安装包分发，保存后回「关于与更新」重新检查生效。</p>
        <div class="row">
          <input id="updProxy" type="text" class="input" autocomplete="off" placeholder="输入新代理地址；留空保持原配置" style="flex:2;min-width:240px">
          <button class="small primary" id="updProxySave">保存代理</button>
          <button class="small" id="updProxyClear">清空(直连)</button>
        </div>
        <div id="updProxyMsg" class="hint">仅显示是否已配置，不回显代理地址或凭据。</div>
      </div>
    </section>

    <!-- ============ 访问与权限 ============ -->
    <section class="page" id="page-access">
      <h2 class="page-title">访问与权限</h2>
      <p class="page-desc">管理飞牛影视子账号可见的虚拟媒体库与在线搜索权限；默认策略作用于未单独授权的账号。</p>

      <div class="card">
        <div class="card-title">子账号观看权限</div>
        <p class="card-sub">飞牛影视支持多账号登录。可为孩子/家人账号单独勾选可见媒体库；未单独配置的账号按下方默认策略。
          被限制的账号搜索时只出本地结果，不会误点播在线片源；<b>各账号的在线播放记录与续播进度彼此隔离</b>。</p>
        <label class="switch-row">
          <input type="checkbox" id="aclDefaultVisible"/>
          <span>未配置的账号默认可见所有虚拟媒体库
            <span class="sub">关闭后，未单独授权的账号只能看到飞牛本地媒体库</span></span>
        </label>
        <label class="switch-row">
          <input type="checkbox" id="aclDefaultOnline"/>
          <span>未配置的账号默认可用在线搜索/在线片源</span>
        </label>
        <div class="btn-row">
          <button class="primary small" onclick="saveAclDefaults()">保存默认策略</button>
        </div>
        <div class="hint" style="margin:6px 0">开启「单独授权」后勾选该账号允许观看的媒体库；「在线搜索/片源」可独立控制：</div>
        <div id="aclBox" class="stack"></div>
      </div>
    </section>

    <!-- ============ 数据与维护 ============ -->
    <section class="page" id="page-data">
      <h2 class="page-title">数据与维护</h2>
      <p class="page-desc">查看在线条目缓存并维护搜索、榜单、分类与健康画像数据；缓存清理不改变源站或播放配置。</p>
      <div class="card">
        <div class="card-title">已缓存在线条目 <span class="badge" id="cacheN"></span></div>
        <div class="row"><input type="text" id="kw" placeholder="按标题过滤（在飞牛搜索过的会出现在这里）" style="flex:1"/>
          <button class="small" onclick="loadOnline()">刷新</button></div>
        <div class="longbox collapsed" id="onlineBox" style="margin-top:10px">
          <table>
            <thead><tr><th>标题</th><th style="width:100px">来源</th><th style="width:70px">集数</th></tr></thead>
            <tbody id="rows"><tr><td colspan="3" class="muted">加载中…</td></tr></tbody>
          </table>
        </div>
        <div class="collapse-bar collapsed" onclick="toggleBox('onlineBox',this)"><span class="chev" aria-hidden="true"></span><span>展开/收起</span></div>
      </div>

      <div class="card">
        <div class="card-title">运行缓存管理
          <span class="hint" style="font-weight:400">缓存异常或占用过大时清除，后续访问自动重建</span>
          <button class="small" style="margin-left:auto" onclick="loadCacheStatus()">刷新</button>
        </div>
        <div id="cacheGrid" class="cache-grid"><div class="muted sm">读取中…</div></div>
        <div class="btn-row">
          <button class="small danger" onclick="clearCaches(['search'])">仅清搜索缓存</button>
          <button class="small danger" onclick="clearCaches(['charts','catalog'])">清榜单+海量库</button>
          <button class="small danger" onclick="clearCaches(['search','charts','catalog'])">一键清运行缓存（不重启）</button>
          <button class="small danger" onclick="clearCaches(['health'])">重置源健康画像</button>
          <button class="small danger" onclick="clearCaches(['titles'])">清在线资源缓存（将重启）</button>
        </div>
      </div>
    </section>

    <!-- ============ 关于与更新 ============ -->
    <section class="page" id="page-about">
      <h2 class="page-title">关于与更新</h2>
      <p class="page-desc">版本更新、项目说明与免责声明。</p>
      <div class="card" id="donateCard" style="text-align:center">
        <div class="card-title" style="justify-content:center">支持项目</div>
        <p class="card-sub" style="max-width:560px;margin:0 auto 12px">
          本扩展<b>开源、免费、无广告</b>，所有功能都利用业余时间开发维护。
          如果它让你的飞牛影视更好用，你的一份打赏就是对作者最大的鼓励，
          也会让后续适配新设备、维护资源解析更有动力
        </p>
        <div style="display:flex;flex-wrap:wrap;gap:20px;justify-content:center;align-items:flex-start">
          <div style="display:inline-flex;flex-direction:column;align-items:center;gap:8px">
            <div style="padding:10px;border:1px solid var(--line);border-radius:12px;background:var(--card);display:flex;align-items:center;justify-content:center;height:260px">
              <img src="/v/ext/alipay-qr" alt="支付宝打赏码"
                   style="width:200px;height:240px;object-fit:contain;display:block;border-radius:6px"
                   onerror="this.style.display='none'"/>
            </div>
            <div class="muted sm" style="font-weight:600">支付宝扫码打赏</div>
          </div>
          <div style="display:inline-flex;flex-direction:column;align-items:center;gap:8px">
            <div style="padding:10px;border:1px solid var(--line);border-radius:12px;background:var(--card);display:flex;align-items:center;justify-content:center;height:260px">
              <img src="/v/ext/wechat-qr" alt="微信赞赏码"
                   style="width:176px;height:240px;object-fit:contain;display:block;border-radius:6px"
                   onerror="this.style.display='none'"/>
            </div>
            <div class="muted sm" style="font-weight:600">微信扫码赞赏</div>
          </div>
        </div>
        <div class="muted sm" style="margin-top:8px">金额随意，感谢支持</div>
      </div>

      <div class="card">
        <div class="card-title">fnmedia-ext · 飞牛影视在线扩展</div>
        <p class="card-sub">在原生搜索 / 媒体库注入在线影视并直接调用飞牛原生播放器播放。</p>
        <div class="stack sm muted">
          <div>· 热门资源：豆瓣真实榜单四库，点击搜源、优先高质量源播放。</div>
          <div>· 海量片库：苹果 CMS 分类深翻，跨源聚合成海量四库与单源独立库。</div>
        </div>
        <div class="hint" id="aboutEdition"></div>
      </div>

      <div class="card" id="updCard">
        <div class="card-title">版本更新</div>
        <div class="stack sm">
          <div class="muted">当前版本：<b id="updCur">…</b><span id="updEdition" class="muted"></span></div>
          <div class="muted" style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">更新通道：
            <select id="updChannel" style="padding:4px 8px;border-radius:6px;border:1px solid var(--border,#d0d7de);background:var(--bg,#fff);color:inherit">
              <option value="stable">正式版（稳定）</option>
              <option value="beta">Beta 版（尝鲜）</option>
            </select>
            <span class="hint" id="updChannelTip">Moo 商店只推正式版；Beta 经 GitHub 更新</span>
          </div>
          <div id="updBody" class="muted">正在检查更新…</div>
          <div id="updActions" style="display:none;gap:8px;flex-wrap:wrap;align-items:center">
            <button class="btn primary" id="updBtn">立即更新</button>
            <button class="btn" id="updRefresh">重新检查</button>
            <a class="btn" id="updLink" target="_blank" rel="noopener" style="text-decoration:none">查看 Release</a>
          </div>
          <div id="updProgress" class="hint" style="display:none"></div>
        </div>
      </div>

      <div class="card">
        <div class="card-title">免责声明与版权声明</div>
        <div class="stack sm muted" style="line-height:1.7">
          <div><b>1. 工具性质：</b>本扩展是<b>开源、免费</b>的技术研究与个人媒体库整理工具，仅在你自己的 NAS / 设备上本地运行。它是一个中立的“播放器 / 接口聚合”技术框架，本身<b>不提供、不存储、不上传、不分发、不转码</b>任何影视、图片、字幕、播放地址或资源站点信息，也<b>不内置任何资源数据库、订阅、站点地址或第三方执行脚本</b>。</div>
          <div><b>2. 源由你选择：</b>所有在线内容均来自你<b>自行添加或主动部署</b>的第三方接口、TVBox 订阅、DRPY JavaScript 规则或红果容器；内置红果仅提供部署入口，点击后才会下载镜像并启用。是否添加、添加什么、是否启用，完全由你决定并自行承担。Guard/普通 csp_ 等外部执行源不受支持。请仅使用你拥有合法授权或有权访问的内容与组件。</div>
          <div><b>3. 版权归原权利人：</b>第三方接口返回内容的版权归原权利人所有。本项目不依附、不代表任何内容提供方，不对任何第三方内容的合法性、准确性、可用性负责；如涉及版权问题，请联系内容实际提供方处理。</div>
          <div><b>4. 仅供学习交流：</b>本工具仅供学习、研究与个人合法播放自有或已获授权内容使用，<b>不得用于商业用途，不得下载、录制、再传播任何侵权内容</b>。请遵守你所在地的法律法规。</div>
          <div><b>5. 风险与责任：</b>第三方接口可能失效、变更或包含不当内容；使用过程中产生的流量、账号、费用与一切法律责任均由<b>使用者本人</b>承担，与本工具作者无关。请合法、自律使用，并妥善管理设备与访问权限，避免 18 周岁以下人员接触不适宜内容。</div>
          <div><b>6. 侵权处理：</b>如任何权利人认为本工具的某项技术实现涉及其合法权益，可通过项目仓库 Issue 联系作者，核实后将及时处理。</div>
        </div>
      </div>
    </section>
    </div>
  </main>
</div>

<div class="more-menu" id="moreNav">
  <button class="nav-item" data-page="livetv"><svg class="icon" viewBox="0 0 24 24"><rect x="3" y="5" width="18" height="13" rx="2"/><path d="m9 2 3 3 3-3M8 22h8"/><path d="m10 9 5 2.5-5 2.5z"/></svg>直播</button>
  <button class="nav-item" data-page="driver"><svg class="icon" viewBox="0 0 24 24"><circle cx="12" cy="12" r="3"/><path d="M12 3v3M12 18v3M4.2 7.2l2.1 2.1M17.7 14.7l2.1 2.1M3 12h3M18 12h3M4.2 16.8l2.1-2.1M17.7 9.3l2.1-2.1"/></svg>驱动</button>
      <button class="nav-item" data-page="dongpian"><svg class="icon" viewBox="0 0 24 24"><path d="m12 3 1.8 5.2L19 10l-5.2 1.8L12 17l-1.8-5.2L5 10l5.2-1.8z"/><path d="m19 16 .8 2.2L22 19l-2.2.8L19 22l-.8-2.2L16 19l2.2-.8z"/></svg>懂片帝</button>
  <button class="nav-item" data-page="search"><svg class="icon" viewBox="0 0 24 24"><circle cx="11" cy="11" r="7"/><path d="m20 20-4-4"/></svg>搜索设置</button>
  <button class="nav-item" data-page="resource"><svg class="icon" viewBox="0 0 24 24"><path d="M4 18V9M9 18V5M14 18v-7M19 18V3"/></svg>资源管理</button>
  <button class="nav-item" data-page="network"><svg class="icon" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3a15 15 0 0 1 0 18M12 3a15 15 0 0 0 0 18"/></svg>网络与代理</button>
  <button class="nav-item" data-page="access"><svg class="icon" viewBox="0 0 24 24"><circle cx="9" cy="8" r="3"/><path d="M3 20a6 6 0 0 1 12 0M16 5a3 3 0 0 1 0 6M18 20a5 5 0 0 0-2-4"/></svg>访问与权限</button>
  <button class="nav-item" data-page="data"><svg class="icon" viewBox="0 0 24 24"><ellipse cx="12" cy="5" rx="8" ry="3"/><path d="M4 5v7c0 1.7 3.6 3 8 3s8-1.3 8-3V5M4 12v7c0 1.7 3.6 3 8 3s8-1.3 8-3v-7"/></svg>数据与维护</button>
  <button class="nav-item" data-page="about"><svg class="icon" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M12 11v6M12 7h.01"/></svg>关于与更新</button>
</div>
<nav class="bottom-nav" id="bottomNav" aria-label="移动端管理导航">
  <button class="nav-item active" data-page="overview"><svg class="icon" viewBox="0 0 24 24"><rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/></svg>概览</button>
  <button class="nav-item" data-page="library"><svg class="icon" viewBox="0 0 24 24"><rect x="4" y="5" width="16" height="14" rx="1"/><path d="M8 5v14M16 5v14M4 9h4M4 15h4M16 9h4M16 15h4"/></svg>媒体库</button>
  <button class="nav-item" data-page="sources"><svg class="icon" viewBox="0 0 24 24"><path d="M4 18a8 8 0 0 1 16 0M7 18a5 5 0 0 1 10 0M10 18a2 2 0 0 1 4 0M12 18v3"/></svg>CMS 源</button>
  <button class="nav-item" data-page="playback"><svg class="icon" viewBox="0 0 24 24"><rect x="3" y="4" width="18" height="14" rx="2"/><path d="m10 9 5 3-5 3zM8 22h8"/></svg>播放</button>
  <button class="nav-item" id="moreNavBtn" onclick="toggleMoreNav()"><svg class="icon" viewBox="0 0 24 24"><circle cx="5" cy="12" r="1"/><circle cx="12" cy="12" r="1"/><circle cx="19" cy="12" r="1"/></svg>更多</button>
</nav>

<div id="toast"></div>
<div id="adminLoginBanner" style="display:none;position:fixed;top:0;left:0;right:0;z-index:99;
  background:#7a2e12;color:#ffe8d6;padding:10px 16px;align-items:center;gap:12px;justify-content:center;
  font-size:14px;box-shadow:0 2px 8px rgba(0,0,0,.4)">
  <span>本浏览器尚未登录飞牛影视（同域），管理操作被拒绝（403）。请先登录后自动重试。</span>
  <button onclick="openMediaLogin()" style="background:#ffb27a;color:#3a1608;border:0;border-radius:6px;
    padding:6px 14px;font-weight:700;cursor:pointer">登录飞牛影视</button>
</div>

<!-- 资源站编辑弹窗 -->
<div class="modal-mask" id="srcEditMask" onclick="if(event.target===this)closeSrcEdit()">
  <div class="modal">
    <h3>编辑资源站</h3>
    <input type="hidden" id="seId"/>
    <label class="fld">显示名称</label>
    <input type="text" id="seName" maxlength="40" placeholder="给这个资源站起个名字"/>
    <label class="fld">订阅 / 接口地址（苹果CMS JSON）</label>
    <input type="text" id="seApi" autocomplete="off" placeholder="留空保持原接口；输入新地址以替换"/>
    <div class="hint" id="seHint" style="margin-top:8px"></div>
    <div class="modal-foot">
      <button class="small" onclick="closeSrcEdit()">取消</button>
      <button class="primary small" onclick="saveSrcEdit()">保存</button>
    </div>
  </div>
</div>

<div class="modal-mask" id="t4EditMask" onclick="if(event.target===this)closeT4Edit()">
  <div class="modal">
    <h3 id="t4EditTitle">新增 T4 源</h3>
    <input type="hidden" id="t4EditId"/>
    <label class="fld">显示名称</label>
    <input type="text" id="t4EditName" maxlength="40" placeholder="给这个 T4 选片源起个名字"/>
    <label class="fld">T4 接口地址（CatVod type=4 站点）</label>
    <input type="text" id="t4EditApi" autocomplete="off" placeholder="https://…/api.php/provide/vod"/>
    <label class="fld">扩展 ext（可选，JSON 或纯文本）</label>
    <textarea id="t4EditExt" rows="3" placeholder="订阅里该站点的 ext；没有就留空"></textarea>
    <div class="btn-row" style="margin-top:8px;gap:14px;align-items:center">
      <label class="switch-row" style="width:auto"><input type="checkbox" id="t4EditSearch" checked/><span>参与全局搜索</span></label>
      <label class="switch-row" style="width:auto"><input type="checkbox" id="t4EditEnabled" checked/><span>立即启用</span></label>
      <label class="hint sm" style="margin:0">请求方式
        <select id="t4EditMethod" style="width:88px;font-size:12px;padding:4px 8px">
          <option value="GET">GET</option><option value="POST">POST</option>
        </select>
      </label>
    </div>
    <div class="hint" id="t4EditHint" style="margin-top:8px"></div>
    <div class="modal-foot">
      <button class="small" onclick="closeT4Edit()">取消</button>
      <button class="primary small" onclick="saveT4Edit()">保存</button>
    </div>
  </div>
</div>

<div class="modal-mask" id="panQrMask" onclick="if(event.target===this)closePanQr()">
  <div class="modal">
    <h3 id="panQrTitle">网盘登录</h3>
    <div class="hint" id="panQrHint"></div>
    <img id="panQrImg" alt="二维码" style="width:220px;height:220px;display:none;margin:14px auto;border-radius:10px;background:var(--card)"/>
    <div class="hint" id="panQrLog" style="min-height:20px"></div>
    <label class="fld" id="panQrCkLabel">或粘贴 Cookie 导入</label>
    <input type="text" id="panQrCookie" placeholder="浏览器登录网盘后复制 Cookie（含 __puus/__pus 等）" autocomplete="off"/>
    <div class="modal-foot">
      <button class="small" id="panQrSaveBtn" onclick="panCookieSave()">保存 Cookie</button>
      <button class="small" onclick="closePanQr()">关闭</button>
    </div>
  </div>
</div>

<!-- Guard 资源站登录弹窗：从具体资源站行打开，profile 固定绑定该站 -->
<div class="modal-mask" id="gnLoginMask" onclick="if(event.target===this)closeGuardLogin()">
  <div class="modal" style="width:min(760px,96vw)">
    <h3>登录资源站：<span id="gnLoginSite"></span></h3>
    <p class="muted sm" style="margin:2px 0 8px">登录页地址填该资源站的网页登录页；登录完成后点“保存 Cookie”，之后该站的 Guard 请求会自动带上登录态。</p>
    <div class="row">
      <input type="text" id="gnLoginUrl" style="flex:2;min-width:220px" placeholder="登录页 URL，如 https://site.com/login" aria-label="Guard 登录页 URL"/>
      <input type="text" id="gnLoginProfile" readonly style="max-width:180px" aria-label="Guard 登录 profile"/>
      <button class="primary small" id="gnLoginOpenBtn" onclick="gnLoginOpen()">打开登录页</button>
      <button class="small ghost" onclick="gnLoginSaveUrl()">保存登录页</button>
    </div>
    <div class="row" style="margin-top:6px">
      <input type="text" id="gnLoginText" style="flex:1;min-width:180px" autocomplete="off" spellcheck="false" placeholder="在此输入账号 / 密码 / 验证码，按 Enter 发送" aria-label="Guard 登录输入" onkeydown="if(event.key==='Enter'){event.preventDefault();gnLoginType();}"/>
      <button class="small" onclick="gnLoginType()">输入</button>
      <button class="small ghost" onclick="gnLoginKey('Enter')">回车</button>
      <button class="small ghost" onclick="gnLoginKey('Tab')">Tab</button>
      <button class="small ghost" onclick="gnLoginShot()">刷新截图</button>
      <button class="small" onclick="gnLoginCookies()">保存 Cookie</button>
    </div>
    <div class="hint" style="margin-top:4px">用法：① 打开登录页后，在截图中点一下账号/密码输入框；② 直接键入（会自动进入上方输入框），按 Enter 或点“输入”发送；③ 需要提交/下一步时点“回车”。发送后输入框会自动清空。</div>
    <div id="gnLoginMeta" class="hint">未打开登录会话。</div>
    <div id="gnLoginShotBox" style="display:none;margin-top:6px;border:1px solid var(--line);border-radius:8px;overflow:auto;max-height:480px;background:#111">
      <img id="gnLoginShot" alt="登录页面截图" style="display:block;width:100%;height:auto;cursor:crosshair" onclick="gnLoginClick(event)"/>
    </div>
    <div class="modal-foot">
      <button class="small" onclick="closeGuardLogin()">收起</button>
      <button class="small" onclick="gnLoginClose()">关闭浏览器会话</button>
    </div>
  </div>
</div>

<script>
const $=(id)=>document.getElementById(id);
const $$=(sel)=>Array.from(document.querySelectorAll(sel));
/* 管理页写请求统一附带自定义头：手机 App WebView/FN Connect 下反代可能改写
   Host 或带多级 X-Forwarded-Host，导致 Origin/Host 同源校验误拒；该头跨站表单
   无法附带、跨站 fetch 需预检（服务端不发放 CORS 许可），由服务端作为 CSRF 证明。 */
(function(){
  const nf=window.fetch&&window.fetch.bind(window);
  if(!nf)return;
  const safe={GET:1,HEAD:1,OPTIONS:1};
  function isExtApi(u){
    try{
      const x=new URL(String(u||""),location.href);
      if(x.origin!==location.origin)return false;
      return x.pathname==="/v/api/ext"||x.pathname.startsWith("/v/api/ext/")||
        x.pathname==="/v/ext"||x.pathname.startsWith("/v/ext/");
    }catch(_){return false;}
  }
  window.fetch=function(input,init){
    try{
      const u=typeof input==="string"?input:(input&&input.url)||"";
      const m=String((init&&init.method)||(input&&input.method)||"GET").toUpperCase();
      if(isExtApi(u)&&!safe[m]){
        const o=init?Object.assign({},init):{};
        const h=new Headers(o.headers||(input&&input.headers)||undefined);
        h.set("X-Fnmedia-Admin","1");
        o.headers=h;
        init=o;
      }
    }catch(_){}
    return nf(input,init);
  };
})();
const ICON_PATHS={
  movie:'<rect x="3" y="5" width="18" height="14" rx="2"/><path d="M7 5v14M17 5v14M3 9h4M3 15h4M17 9h4M17 15h4M10 10l5 2-5 2z"/>',
  tv:'<rect x="3" y="5" width="18" height="13" rx="2"/><path d="m9 2 3 3 3-3M8 22h8"/>',
  anime:'<rect x="4" y="4" width="16" height="16" rx="4"/><path d="M8 10h.01M16 10h.01M8 15c2 2 6 2 8 0"/>',
  variety:'<rect x="9" y="3" width="6" height="12" rx="3"/><path d="M5 11a7 7 0 0 0 14 0M12 18v3M8 21h8"/>',
  globe:'<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3a15 15 0 0 1 0 18M12 3a15 15 0 0 0 0 18"/>',
  source:'<path d="M4 18a8 8 0 0 1 16 0M7 18a5 5 0 0 1 10 0M10 18a2 2 0 0 1 4 0M12 18v3"/>',
  puzzle:'<path d="M8 3h3v3a2 2 0 1 0 4 0V3h3a2 2 0 0 1 2 2v4h-3a2 2 0 1 0 0 4h3v4a2 2 0 0 1-2 2h-4v-3a2 2 0 1 0-4 0v3H6a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h2z"/>',
  cloud:'<path d="M7 18a4 4 0 1 1 1-7.9A6 6 0 0 1 19 8a5 5 0 0 1 0 10H7z"/>',
  chart:'<path d="M4 20V10M10 20V4M16 20v-7M22 20H2"/>',
  folder:'<path d="M3 6a2 2 0 0 1 2-2h5l2 3h7a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/>',
  edit:'<path d="M12 20h9M16.5 3.5a2 2 0 0 1 3 3L8 18l-4 1 1-4z"/>',
  trash:'<path d="M4 7h16M9 7V4h6v3M7 7l1 14h8l1-14M10 11v6M14 11v6"/>'
};
function icon(name){return `<svg class="icon" viewBox="0 0 24 24" aria-hidden="true">${ICON_PATHS[name]||ICON_PATHS.folder}</svg>`;}
let CFG=null,KWS=[],STATUS=null,PRIO={};
const FEAT_DDUO=false,FEAT_ADULT=false;

function toast(m,kind){const t=$("toast");t.textContent=m;t.className="show "+(kind==="fail"?"fail":"ok");
  clearTimeout(window._tt);window._tt=setTimeout(()=>t.className="",2200);}
function esc(s){return String(s==null?"":s).replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));}
async function _jsonBody(r,p){
  let txt="";
  try{txt=await r.text();}catch(e){throw new Error("读取服务器响应失败，请稍后重试");}
  try{return JSON.parse(txt);}catch(e){
    const html=/^\s*</.test(txt)||String(r.headers.get("content-type")||"").toLowerCase().includes("html");
    if(html)throw new Error("请求超时或网关返回了非 JSON 响应（HTTP "+r.status+"），请稍后重试");
    throw new Error("服务器返回了非 JSON 响应（HTTP "+r.status+"）");
  }
}
async function jget(p){const r=await fetch(p);
  if(r.status===403){let j=null;try{j=JSON.parse(await r.text());}catch(e){}
    if(j&&String(j.msg||"").includes("管理员")){
      return await new Promise(res=>adminNeedLogin(()=>jget(p).then(res)));
    }
    throw new Error(p+" "+r.status);}
  if(!r.ok)throw new Error(p+" "+r.status);return _jsonBody(r,p);}
let _adminRetry=null,_adminPoll=null;
function openMediaLogin(){window.open("/v/","fnmedia_login");}
async function adminNeedLogin(retry){
  _adminRetry=retry||_adminRetry;
  const b=$("adminLoginBanner");if(b)b.style.display="flex";
  if(_adminPoll)return;
  let n=0;
  _adminPoll=setInterval(async()=>{
    n++;
    try{
      const w=await (await fetch("/v/api/ext/whoami")).json();
      const d=(w&&w.data)||{};
      if(d.known&&d.is_admin){
        clearInterval(_adminPoll);_adminPoll=null;
        const b2=$("adminLoginBanner");if(b2)b2.style.display="none";
        const r=_adminRetry;_adminRetry=null;
        if(r)r();
      }else if(d.known&&!d.is_admin){
        toast("当前登录账号非管理员，无法执行管理操作","fail");
      }
    }catch(e){}
    if(n>80&&_adminPoll){clearInterval(_adminPoll);_adminPoll=null;toast("登录等待超时，请重试","fail");}
  },1500);
}
async function jpost(p,b){const r=await fetch(p,{method:"POST",headers:{"Content-Type":"application/json"},
  body:JSON.stringify(b||{})});const j=await _jsonBody(r,p);
  if(j&&j.code===403&&String(j.msg||"").includes("管理员")){
    adminNeedLogin(()=>jpost(p,b).then(x=>{
      if(x&&x.code===0)toast("登录已恢复，操作成功");
      else toast((x&&x.msg)||"操作失败","fail");
    }));
  }
  return j;}
async function toggleTakeover(el){
  if(el.checked)return;
  if(!await uiConfirm({title:"确认恢复",body:"确定关闭插件接管吗？\n\n关闭后管理页将不可用，飞牛影视会恢复官方接口。如需恢复，请在飞牛应用中心重新启动插件。"})){
    el.checked=true;return;
  }
  el.disabled=true;
  try{
    const rr=await fetch("/v/api/ext/takeover/disable",{method:"POST",
      headers:{"Content-Type":"application/json","x-fnmedia-admin":"1"},
      body:JSON.stringify({confirm:true})});
    const r=await rr.json();
    if(r&&r.code===403&&String(r.msg||"").includes("管理员")){
      el.checked=true;el.disabled=false;adminNeedLogin(null);return;
    }
    if(!rr.ok||!r.ok)throw new Error(r.msg||("HTTP "+rr.status));
    $("takeoverHint").textContent="正在关闭接管并恢复官方接口，管理页即将不可用…";
    toast("关闭请求已受理");
  }catch(e){
    el.checked=true;el.disabled=false;
    await uiAlert({title:"提示",body:"关闭接管失败："+e.message});
  }
}

/* ---------- 直播电视（IPTV / Python 直播源） ---------- */
let LTV_SOURCES=[],LTV_CUR=null,LTV_GROUPS=[],LTV_CHANNELS=[],LTV_GROUP="",
  LTV_HLS=null,LTV_LAST=null,LTV_ACTIVE=null;
async function liveCall(p,body){
  const isGet=body===undefined;
  const url=isGet?(p+(p.includes("?")?"&":"?")+"_="+Date.now()):p;
  const opt=body!==undefined
    ?{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)}
    :{method:"GET"};
  opt.cache="no-store";
  let r;
  try{r=await fetch(url,opt);}catch(e){throw new Error("网络请求失败："+e.message);}
  let j=null;
  try{j=await _jsonBody(r,url);}catch(e){throw e;}
  if(r.status===403&&String((j&&j.msg)||"").includes("管理员")){
    return await new Promise((resolve,reject)=>{
      adminNeedLogin(()=>liveCall(p,body).then(resolve,reject));
    });
  }
  if(!r.ok||!j||j.code!==0)throw new Error((j&&j.msg)||("HTTP "+r.status));
  return j.data;
}
function liveTvNote(msg,isErr){
  const el=$("ltvMsg");if(!el)return;
  el.textContent=msg||"";el.style.color=isErr?"var(--err)":"var(--muted)";
}
function liveTvPill(id,text,on){const el=$(id);if(!el)return;el.textContent=text;el.className="pill "+(on?"on":"off");}
async function loadLiveTv(force){
  liveTvPill("ltvPill","读取中",false);
  try{
    const d=await liveCall("/v/api/ext/live-tv/sources");
    LTV_SOURCES=(d&&d.sources)||[];
    liveTvPill("ltvPill",LTV_SOURCES.length+" 个源",LTV_SOURCES.length>0);
    if(LTV_CUR&&!LTV_SOURCES.some(s=>s.id===LTV_CUR.id)){
      LTV_CUR=null;LTV_GROUPS=[];LTV_CHANNELS=[];liveTvStop();
    }
    renderLiveSources();
    if(LTV_CUR){
      await liveTvLoadChannels(!!force);
    }else{
      liveTvPill("ltvChPill","未选择直播源",false);
      liveTvNote(""+(LTV_SOURCES.length?"选择一个直播源后查看频道。":"还没有直播源：可添加 M3U/IPTV 地址，或在 CMS 源列表导入 Python 直播源。"));
      if(!LTV_SOURCES.length)renderLiveChannelsEmpty("请先添加或导入直播源");
    }
  }catch(e){
    liveTvPill("ltvPill","读取失败",false);
    const tb=$("ltvSources");
    if(tb)tb.innerHTML='<tr><td colspan="4" class="muted">读取直播源失败</td></tr>';
    liveTvNote(e.message||"读取直播源失败",true);
  }
}
function renderLiveSources(){
  const tb=$("ltvSources");if(!tb)return;
  if(!LTV_SOURCES.length){
    tb.innerHTML='<tr><td colspan="4" class="muted">还没有直播源。可以添加 M3U/IPTV 地址，或在「CMS 源列表」导入 Python 直播源。</td></tr>';
    return;
  }
  tb.innerHTML=LTV_SOURCES.map(s=>{
    const isPy=s.kind==="python"||s.kind==="py"||s.kind==="drpy";
    const kind=(s.kind==="python"||s.kind==="py")?"Python 直播源":(s.kind==="drpy"?"DRPY 直播源":"IPTV / M3U");
    let state,ops;
    if(isPy){
      if((s.kind==="python"||s.kind==="py")&&s.available===false){
        state='<span class="pill warn">脚本缺失</span>';
        ops='<button class="small" disabled title="脚本文件不存在或不可读，请重新导入该 Python 源">查看频道</button>';
      }else{
        state=s.enabled?'<span class="pill on">可用</span>':'<span class="pill off">点播已停用</span>';
        ops='<button class="small" onclick="liveTvPickSource(\''+esc(s.id)+'\')">查看频道</button>';
      }
    }else{
      state=s.enabled?'<span class="pill on">已启用</span>':'<span class="pill off">已停用</span>';
      ops='<button class="small" onclick="liveTvPickSource(\''+esc(s.id)+'\')">查看频道</button>'
        +'<button class="small" onclick="liveTvToggle(\''+esc(s.id)+'\','+(s.enabled?"false":"true")+')">'+(s.enabled?"停用":"启用")+'</button>'
        +'<button class="small danger" onclick="liveTvDelete(\''+esc(s.id)+'\')">删除</button>';
    }
    const active=LTV_CUR&&LTV_CUR.id===s.id?' style="background:var(--raised)"':"";
    return '<tr'+active+'><td><span class="tag">'+kind+'</span></td><td>'+esc(s.name)+'</td><td>'+state+'</td><td>'+ops+'</td></tr>';
  }).join("");
}
async function liveTvRefreshSources(){
  try{
    const d=await liveCall("/v/api/ext/live-tv/sources");
    LTV_SOURCES=(d&&d.sources)||[];
    renderLiveSources();
    liveTvPill("ltvPill",LTV_SOURCES.length+" 个源",LTV_SOURCES.length>0);
  }catch(_){}
}
async function liveTvPickSource(id){
  await liveTvRefreshSources();
  const src=LTV_SOURCES.find(s=>s.id===id);if(!src)return;
  if((src.kind==="python"||src.kind==="py")&&src.available===false){
    toast("脚本缺失：请重新导入该 Python 源或订阅后再试","fail");return;
  }
  if(LTV_CUR&&LTV_CUR.id!==src.id)liveTvStop();
  LTV_CUR=src;LTV_GROUP="";LTV_ACTIVE=null;
  renderLiveSources();
  liveTvLoadChannels(false).catch(()=>{});
  const card=$("ltvBrowseCard");
  if(card&&card.scrollIntoView)card.scrollIntoView({behavior:"smooth",block:"nearest"});
}
async function liveTvLoadChannels(force){
  if(!LTV_CUR){return;}
  liveTvPill("ltvChPill","读取频道中…",false);
  const chBox=$("ltvChannels");
  if(chBox)chBox.innerHTML='<span class="muted" style="padding:8px">读取频道中…</span>';
  try{
    const q="/v/api/ext/live-tv/channels?source="+encodeURIComponent(LTV_CUR.id)+(force?"&refresh=1":"");
    const d=await liveCall(q);
    LTV_GROUPS=(d&&d.groups)||[];
    LTV_CHANNELS=[];
    LTV_GROUPS.forEach(g=>{
      (g.channels||[]).forEach(c=>{
        LTV_CHANNELS.push({id:c.id,name:c.name,group:c.group||g.name,logo:c.logo||""});
      });
    });
    if(LTV_GROUP&&!LTV_GROUPS.some(g=>g.name===LTV_GROUP))LTV_GROUP="";
    const sel=$("ltvGroup");
    if(sel){
      sel.innerHTML='<option value="">全部分组 ('+LTV_CHANNELS.length+')</option>'
        +LTV_GROUPS.map(g=>'<option value="'+esc(g.name)+'">'+esc(g.name)+' ('+((g.channels||[]).length)+')</option>').join("");
      sel.value=LTV_GROUP;
    }
    liveTvPill("ltvChPill",LTV_CUR.name+" · "+LTV_CHANNELS.length+" 频道",LTV_CHANNELS.length>0);
    liveTvRenderChannels();
    if(force)toast("频道列表已刷新");
  }catch(e){
    LTV_GROUPS=[];LTV_CHANNELS=[];
    const sel=$("ltvGroup");if(sel)sel.innerHTML='<option value="">全部分组</option>';
    liveTvPill("ltvChPill","频道读取失败",false);
    renderLiveChannelsEmpty("频道读取失败："+(e.message||""));
    liveTvNote(e.message||"读取频道失败",true);
    liveTvRefreshSources();
  }
}
function renderLiveChannelsEmpty(msg){
  const box=$("ltvChannels");if(box)box.innerHTML='<span class="muted" style="padding:8px">'+esc(msg||"暂无频道")+'</span>';
  const cnt=$("ltvCount");if(cnt)cnt.textContent="";
}
function liveTvGroup(v){LTV_GROUP=v||"";liveTvRenderChannels();}
function liveTvRenderChannels(){
  const box=$("ltvChannels");if(!box)return;
  if(!LTV_CHANNELS.length){renderLiveChannelsEmpty(LTV_CUR?"该直播源没有可用频道":"请先选择直播源");return;}
  const q=String(($("ltvFilter")&&$("ltvFilter").value)||"").trim().toLowerCase();
  const rows=LTV_CHANNELS.filter(c=>{
    if(LTV_GROUP&&c.group!==LTV_GROUP)return false;
    if(q&&!((c.name+" "+c.group).toLowerCase().includes(q)))return false;
    return true;
  });
  const cnt=$("ltvCount");if(cnt)cnt.textContent=rows.length+" / "+LTV_CHANNELS.length+" 个频道";
  if(!rows.length){box.innerHTML='<span class="muted" style="padding:8px">没有匹配的频道</span>';return;}
  box.innerHTML=rows.map(c=>{
    const active=LTV_ACTIVE===c.id?" primary":"";
    return '<button class="small'+active+'" title="'+esc(c.group)+'" onclick="liveTvPlay(\''+esc(c.id)+'\')" style="max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">'+esc(c.name)+'</button>';
  }).join("");
}
async function liveTvAdd(){
  const nameIn=$("ltvName"),urlIn=$("ltvUrl");
  const name=String((nameIn&&nameIn.value)||"").trim();
  const url=String((urlIn&&urlIn.value)||"").trim();
  if(!url){toast("请输入 M3U/IPTV 地址","fail");return;}
  const btn=$("ltvAddBtn");if(btn)btn.disabled=true;
  liveTvNote("正在保存并读取频道…");
  try{
    const d=await liveCall("/v/api/ext/live-tv/sources",{name:name,url:url,enabled:true});
    LTV_SOURCES=(d&&d.sources)||[];
    liveTvPill("ltvPill",LTV_SOURCES.length+" 个源",LTV_SOURCES.length>0);
    renderLiveSources();
    if(urlIn)urlIn.value="";
    if(nameIn)nameIn.value="";
    const saved=d&&d.source;
    liveTvNote("已保存："+((saved&&saved.name)||name)+"，正在读取频道列表…");
    if(saved){LTV_CUR=saved;LTV_GROUP="";LTV_ACTIVE=null;renderLiveSources();await liveTvLoadChannels(true);}
    toast("直播源已保存");
  }catch(e){
    liveTvNote("保存失败："+(e.message||""),true);
    toast("保存失败","fail");
  }finally{if(btn)btn.disabled=false;}
}
async function liveTvToggle(id,on){
  const src=LTV_SOURCES.find(s=>s.id===id);if(!src)return;
  try{
    const d=await liveCall("/v/api/ext/live-tv/sources",{id:id,name:src.name,url:src.url,enabled:!!on});
    LTV_SOURCES=(d&&d.sources)||[];
    renderLiveSources();
    if(LTV_CUR&&LTV_CUR.id===id){
      LTV_CUR=LTV_SOURCES.find(s=>s.id===id)||LTV_CUR;
      if(!on)liveTvStop();
    }
    toast(on?"已启用":"已停用");
  }catch(e){toast(e.message||"操作失败","fail");}
}
async function liveTvDelete(id){
  const src=LTV_SOURCES.find(s=>s.id===id);if(!src)return;
  if(!await uiConfirm({title:"确认删除",body:"删除 IPTV 直播源「"+(src.name||id)+"」？\n\n只删除本机登记，不会改动上游 M3U 文件；当前播放会停止。",danger:true}))return;
  try{
    const d=await liveCall("/v/api/ext/live-tv/sources/delete",{id:id});
    LTV_SOURCES=(d&&d.sources)||[];
    if(LTV_CUR&&LTV_CUR.id===id){LTV_CUR=null;LTV_GROUPS=[];LTV_CHANNELS=[];LTV_ACTIVE=null;liveTvStop();}
    renderLiveSources();
    if(LTV_CUR){await liveTvLoadChannels(false);}
    else{
      liveTvPill("ltvChPill","未选择直播源",false);
      renderLiveChannelsEmpty("请选择直播源");
    }
    toast("已删除");
  }catch(e){toast(e.message||"删除失败","fail");}
}
async function liveTvReload(){
  liveTvNote("正在刷新…");
  try{
    await loadLiveTv(true);
    liveTvNote("");
    toast("已刷新");
  }catch(e){liveTvNote("刷新失败："+(e.message||""),true);}
}
function liveEnsureHls(){
  return new Promise((resolve,reject)=>{
    if(window.Hls)return resolve();
    const old=document.getElementById("ltvHlsScript");
    if(old){
      old.addEventListener("load",()=>resolve(),{once:true});
      old.addEventListener("error",()=>reject(new Error("hls.js 加载失败")),{once:true});
      return;
    }
    const el=document.createElement("script");
    el.id="ltvHlsScript";el.src="/v/danmaku/static/hls.min.js";
    el.onload=()=>resolve();
    el.onerror=()=>reject(new Error("hls.js 加载失败"));
    document.head.appendChild(el);
  });
}
function liveTvStop(){
  if(LTV_HLS){try{LTV_HLS.destroy();}catch(_){}LTV_HLS=null;}
  const v=$("ltvVideo");
  if(v){
    try{v.pause();}catch(_){}
    try{v.removeAttribute("src");v.load();}catch(_){}
  }
  const now=$("ltvNow");if(now)now.textContent=LTV_CUR?("已选择："+LTV_CUR.name+" · 选择频道开始播放"):"选择频道开始播放";
  const msg=$("ltvPlayMsg");if(msg)msg.textContent="";
}
async function liveTvPlay(id){
  if(!LTV_CUR)return;
  const ch=LTV_CHANNELS.find(c=>c.id===id);if(!ch)return;
  LTV_LAST=id;LTV_ACTIVE=id;LTV_GROUP=LTV_GROUP||"";
  liveTvRenderChannels();
  if($("ltvRetryBtn"))$("ltvRetryBtn").disabled=false;
  liveTvStop();
  LTV_ACTIVE=id;liveTvRenderChannels();
  if($("ltvNow"))$("ltvNow").textContent=LTV_CUR.name+" · "+ch.group+" · "+ch.name;
  if($("ltvPlayMsg"))$("ltvPlayMsg").textContent="正在解析播放地址…";
  try{
    const d=await liveCall("/v/api/ext/live-tv/play",{source:LTV_CUR.id,channel:id});
    const v=$("ltvVideo");if(!v)throw new Error("播放器元素缺失");
    if(d.kind==="direct"){
      v.src=d.url;
      try{await v.play();}catch(_){}
    }else{
      await liveEnsureHls();
      if(window.Hls&&Hls.isSupported()){
        LTV_HLS=new Hls({
          liveSyncDurationCount:3,liveMaxLatencyDurationCount:8,
          manifestLoadingTimeOut:15000,levelLoadingTimeOut:15000,
          fragLoadingTimeOut:25000
        });
        LTV_HLS.on(Hls.Events.ERROR,(evt,data)=>{
          if(!data||!data.fatal)return;
          const detail=String(data.details||data.type||"unknown");
          let tip="播放出错："+detail;
          if(detail==="manifestParsingError")tip="直播清单无效（源可能返回网页或错误页）";
          else if(detail==="manifestLoadError")tip="直播清单加载失败（源站/CORS/超时）";
          else if(detail==="fragLoadError")tip="直播分片加载失败（源站鉴权或超时）";
          if($("ltvPlayMsg"))$("ltvPlayMsg").textContent=tip;
          if(LTV_HLS){try{LTV_HLS.destroy();}catch(_){}LTV_HLS=null;}
        });
        LTV_HLS.loadSource(d.url);
        LTV_HLS.attachMedia(v);
      }else if(v.canPlayType("application/vnd.apple.mpegurl")){
        v.src=d.url;
        try{await v.play();}catch(_){}
      }else{
        throw new Error("当前浏览器不支持 HLS 播放");
      }
    }
    if($("ltvPlayMsg"))$("ltvPlayMsg").textContent="已连接；若画面未出现，稍等清单刷新或点重试。";
  }catch(e){
    if($("ltvPlayMsg"))$("ltvPlayMsg").textContent="播放失败："+(e.message||"解析失败");
    if(LTV_HLS){try{LTV_HLS.destroy();}catch(_){}LTV_HLS=null;}
  }
}
function liveTvRetry(){
  if(LTV_LAST){liveTvPlay(LTV_LAST);}
}

/* ---------- 页面切换 ---------- */
async function switchPage(page){
  if(page==="importsub")page="engine"; // 订阅入口已并入引擎管理
  $$(".page").forEach(el=>el.classList.toggle("active",el.id==="page-"+page));
  $$("[data-page]").forEach(el=>el.classList.toggle("active",el.dataset.page===page));
  const navItem=$$("#nav [data-page]").find(el=>el.dataset.page===page);
  if(navItem&&$("currentPageName"))$("currentPageName").textContent=navItem.textContent.trim();
  window.scrollTo(0,0);
  if(page!=="overview"){stopLivePoll();stopFeedbackPoll();}
  if(page!=="livetv"&&typeof liveTvStop==="function")liveTvStop();
  if(page!=="resource"){stopResourcePoll();}
  if(page==="overview"){renderOverview();startLivePoll();startFeedbackPoll();}
  if(page==="resource"){startResourcePoll();}
  if(page==="library"){
    loadLibs().then(()=>{
      renderLibrary();renderLibManage();
      if($("libPlacement")){
        $("libPlacement").value=LIBMETA.placement;
        $("anchorWrap").style.display=LIBMETA.placement==="after"?"":"none";
        if(LIBMETA.placement==="after")loadLocalLibs();
      }
    });
  }
  if(page==="livetv"){try{await loadLiveTv();}catch(e){console.error(e);}}
  if(page==="access"){try{await loadAccounts();}catch(e){}}
  if(page==="sources"){try{await refreshSources();}catch(e){}try{loadHealth();}catch(e){}try{renderQuality();}catch(e){}}
  if(page==="driver"){try{await loadDriverPage();}catch(e){}}
  if(page==="dongpian"){try{await loadDongpianPage();}catch(e){}}
  else if(typeof dpQrStop==="function"){dpQrStop();}
  if(page==="data"){try{loadCacheStatus();}catch(e){}try{loadOnline();}catch(e){}}
  if(page==="network"){try{if(typeof initSubProxy==="function")initSubProxy();}catch(e){}try{initSrcProxy();}catch(e){}renderUpdateProxyState(CFG||{});}
  if(page==="playback"){try{loadAdfilter();}catch(e){}}
  if(page==="about"){loadUpdate(false);}
  const more=$("moreNav"),moreBtn=$("moreNavBtn");
  if(more)more.classList.remove("show");
  if(moreBtn){moreBtn.classList.toggle("active",["engine","hongguo","pan","search","resource","network","access","data","about","dongpian","livetv"].includes(page));moreBtn.setAttribute("aria-expanded","false");}
}
function toggleMoreNav(){const m=$("moreNav");if(!m)return;const show=m.classList.toggle("show");const b=$("moreNavBtn");if(b)b.setAttribute("aria-expanded",show?"true":"false");}
$$("[data-page]").forEach(b=>b.addEventListener("click",()=>switchPage(b.dataset.page)));

/* ---------- 版本更新 ---------- */
let UPD_TIMER=null,UPD_FAILS=0;
function $u(id){return document.getElementById(id);}
function renderUpdateProxyState(c){
  const configured=!!(c&&c.has_update_proxy),inp=$u("updProxy"),clear=$u("updProxyClear");
  if(inp){inp.value="";inp.placeholder=configured?"已配置代理；输入新地址以替换（留空保持）":"输入新代理地址；留空保持直连";}
  if(clear)clear.disabled=!configured;
  const msg=$u("updProxyMsg");if(msg)msg.textContent=(configured?"已配置更新代理":"未配置更新代理，当前直连")+"；地址与凭据不回显。";
}
function renderTmdbKeyState(c){
  const configured=!!(c&&c.has_tmdb_api_key),inp=$u("tmdbKey"),clear=$u("tmdbClear");
  if(inp){inp.value="";inp.placeholder=configured?"已配置 Key；输入新 Key 以替换（留空保持）":"输入新 TMDB API Key；留空保持未配置";}
  if(clear)clear.disabled=!configured;
  const st=$u("tmdbStatus");if(st)st.textContent=(configured?"API Key 已配置":"API Key 未配置")+"；Key 不回显，留空保存不会清除。";
}
function updEdLabel(ed){return "统一版";}
async function loadUpdate(force){
  const rf=$u("updRefresh"),body=$u("updBody");
  if(force){
    if(rf){rf.disabled=true;rf.textContent="检查中…";}
    if(body)body.innerHTML='<span style="color:var(--ok,#16a34a)">正在向 GitHub 检查更新…</span>';
  }
  try{
    const r=await jget("/v/api/ext/update/check"+(force?"?force=1":""));
    renderUpdate(r);
    // issue #169：重新检测/刷新页面时如果服务端仍在 downloading/installing，
    // 必须恢复轮询，否则页面会永久停在旧的「等待执行结果确认」。
    if(["downloading","installing"].includes(r.status)){
      UPD_FAILS=0;
      if(!UPD_TIMER)UPD_TIMER=setTimeout(pollUpdate,800);
    }else if(UPD_TIMER){clearTimeout(UPD_TIMER);UPD_TIMER=null;}
    if(force){
      const u=r.update;
      if(r.status==="error")toast("检查失败："+(r.last_error||"无法访问 GitHub"),"fail");
      else if(u&&u.update_available)toast("发现新版本 v"+u.version);
      else toast("检查完成：已是最新版本"+(u&&u.version?" v"+u.version:""));
    }
  }catch(e){
    $u("updCur").textContent="—";
    body.innerHTML='<span style="color:var(--warn,#b45309)">检查更新失败：'+esc(e.message)+'（可能无法访问 GitHub）</span>';
    $u("updActions").style.display="flex";$u("updBtn").style.display="none";
    if(force)toast("检查更新失败："+e.message,"fail");
  }finally{
    if(rf){rf.disabled=false;rf.textContent="重新检查";}
  }
}
function renderUpdate(r){
  $u("updCur").textContent=r.current_version||"—";
  $u("updEdition").textContent=" · "+updEdLabel(r.edition);
  const chSel=$u("updChannel");
  if(chSel && r.channel){chSel.value=r.channel;}
  const u=r.update;
  const busy=["checking","downloading","installing"].includes(r.status);
  const body=$u("updBody"),actions=$u("updActions"),btn=$u("updBtn"),
        prog=$u("updProgress"),link=$u("updLink");
  if(link){if(u&&u.html_url){link.href=u.html_url;link.style.display="";}else{link.style.display="none";}}
  if(busy){
    body.innerHTML='<span style="color:var(--ok,#16a34a)">'+esc(r.progress||"处理中…")+'</span>';
    actions.style.display="flex";btn.style.display="none";
    prog.style.display="";prog.textContent="请稍候，安装完成后服务会自动重启，管理页稍后刷新即可。";
    return;
  }
  if(r.status==="done"){
    body.innerHTML='<span style="color:var(--ok,#16a34a)">已更新到 v'+esc(r.updated_version||"")+'，服务正在重启…请稍后刷新页面。</span>';
    actions.style.display="flex";btn.style.display="none";prog.style.display="none";return;
  }
  if(r.status==="error"){
    // 有可更新版本时也要把上次失败原因显示出来，否则重画「立即更新」按钮会把
    // 错误彻底藏掉，用户只能看到「下载完成后版本不变」（#136）。
    const retry=!!(u&&u.update_available);
    body.innerHTML='<span style="color:var(--warn,#b45309)">'+esc(r.last_error||"检查更新失败")+'</span>'
      +(retry?'<div class="hint sm" style="margin-top:4px">可点击下方按钮重新下载安装。</div>':"");
    actions.style.display="flex";prog.style.display="none";
    btn.style.display=retry?"":"none";btn.disabled=false;
    if(retry)btn.textContent="重试更新到 v"+u.version;
    return;
  }
  if(u && u.update_available){
    const edTip="（统一版）";
    const size=u.asset_size?` · ${(u.asset_size/1048576).toFixed(1)}MB`:"";
    body.innerHTML='<div><span style="color:var(--ok,#16a34a);font-weight:600">发现新版本 v'+esc(u.version)+edTip+'</span>'+size+'</div>'
      +'<div class="muted sm" style="white-space:pre-wrap;margin-top:6px;max-height:180px;overflow:auto">'+esc((u.notes||"").slice(0,1200))+'</div>';
    actions.style.display="flex";btn.style.display="";btn.disabled=false;btn.textContent="立即更新到 v"+u.version;
    prog.style.display="none";
  }else{
    const v=u&&u.version?("v"+u.version):"";
    const lc=r.last_check?(' · 上次检查 ' + new Date(r.last_check*1000).toLocaleString()):"";
    body.innerHTML='<span style="color:var(--muted,#666)">已是最新版本'+(v?"（GitHub 最新 "+v+"）":"")+'。</span>'
      +'<div class="hint sm" style="margin-top:4px">'+lc+'</div>';
    actions.style.display="flex";btn.style.display="none";prog.style.display="none";
  }
}
async function pollUpdate(){
  try{
    const r=await jget("/v/api/ext/update/status");
    UPD_FAILS=0;
    renderUpdate(r);
    if(["downloading","installing"].includes(r.status)){
      UPD_TIMER=setTimeout(pollUpdate,1500);
    }else{UPD_TIMER=null;}
  }catch(e){
    // 升级脚本会停服重启，轮询请求短暂失败是正常现象；继续重试直到服务恢复，
    // 而不是像旧实现那样静默退出，让页面永远停在上一帧进度。
    UPD_FAILS++;
    if(UPD_FAILS<=150){UPD_TIMER=setTimeout(pollUpdate,2000);}
    else{
      UPD_TIMER=null;
      const prog=$u("updProgress");
      if(prog)prog.textContent="等待服务重启超时，请刷新页面查看更新结果。";
    }
  }
}
document.addEventListener("DOMContentLoaded",()=>{
  const btn=document.getElementById("updBtn"),rf=document.getElementById("updRefresh");
  if(btn)btn.addEventListener("click",async()=>{
    if(!await uiConfirm({title:"确认更新",body:"将从 GitHub 下载统一安装包（自动校验 sha256），并通过飞牛应用中心覆盖安装。\n\n安装期间本服务会短暂停止并自动重启（约十几秒），播放记录与已导入源会保留。\n\n确定立即更新？"}))return;
    btn.disabled=true;btn.textContent="开始更新…";
    try{
      const rr=await fetch("/v/api/ext/update/now",{method:"POST",
        headers:{"Content-Type":"application/json","x-fnmedia-admin":"1"},
        body:JSON.stringify({confirm:true})});
      const r=await rr.json();
      if(r.code!==0){await uiAlert({title:"提示",body:r.msg||"更新启动失败"});btn.disabled=false;loadUpdate(true);return;}
      pollUpdate();
    }catch(e){await uiAlert({title:"提示",body:"更新启动失败："+e.message});btn.disabled=false;}
  });
  if(rf)rf.addEventListener("click",()=>loadUpdate(true));
  const chSel=document.getElementById("updChannel");
  if(chSel)chSel.addEventListener("change",async()=>{
    const ch=chSel.value;
    if(ch==="beta" && !await uiConfirm({title:"确认切换",body:"Beta 版为尝鲜预发布，可能不如正式版稳定。确定切换到 Beta 通道？"})){
      chSel.value="stable";return;
    }
    chSel.disabled=true;
    try{
      const r=await jpost("/v/api/ext/update/channel",{channel:ch});
      if(r&&r.code===0){renderUpdate(r);toast("已切换到"+(ch==="beta"?"Beta 版":"正式版")+"通道");}
      else{await uiAlert({title:"提示",body:"切换通道失败："+((r&&r.msg)||"未知错误")});loadUpdate(true);}
    }catch(e){await uiAlert({title:"提示",body:"切换通道失败："+e.message});}
    finally{chSel.disabled=false;}
  });
  const ps=document.getElementById("updProxySave");
  if(ps)ps.addEventListener("click",async()=>{
    const inp=document.getElementById("updProxy"),v=(inp.value||"").trim();
    if(v && !/^(https?|socks5h?):\/\//.test(v)){await uiAlert({title:"提示",body:"代理地址需以 http:// 或 https:// 或 socks5:// 开头"});return;}
    const body={};if(v)body.update_proxy=v;
    try{
      const r=await jpost("/v/api/ext/config",body);
      if(r&&r.code===0){if(CFG&&v)CFG.has_update_proxy=true;renderUpdateProxyState(CFG||{});ps.textContent="已保存 ✓";setTimeout(()=>ps.textContent="保存代理",1500);loadUpdate(true);}
      else{await uiAlert({title:"提示",body:"保存失败："+((r&&r.msg)||"未知错误")});}
    }catch(e){await uiAlert({title:"提示",body:"保存失败："+e.message});}
  });
  const pc=document.getElementById("updProxyClear");
  if(pc)pc.addEventListener("click",async()=>{
    if(!await uiConfirm({title:"确认清空",body:"确定清空更新代理并恢复直连？",danger:true}))return;
    try{
      const r=await jpost("/v/api/ext/config",{clear_update_proxy:true});
      if(r&&r.code===0){if(CFG)CFG.has_update_proxy=false;renderUpdateProxyState(CFG||{});toast("更新代理已清空");loadUpdate(true);}
      else{await uiAlert({title:"提示",body:"清空失败："+((r&&r.msg)||"未知错误")});}
    }catch(e){await uiAlert({title:"提示",body:"清空失败："+e.message});}
  });
  // 只读取 has_* 状态，秘密值绝不回填。
  (async()=>{try{
    const r=await jget("/v/api/ext/status"),c=r.config||{};
    renderUpdateProxyState(c);
    const en=document.getElementById("tmdbEnabled");
    if(en)en.checked=c.tmdb_enabled!==false;
    const db=document.getElementById("doubanEnabled");
    if(db)db.checked=c.douban_enabled!==false;
    const px=document.getElementById("tmdbProxy");
    if(px){px.value="";px.placeholder=c.has_tmdb_proxy?"TMDB 代理已设置（不回显）；输入新地址替换，留空保持不变":"TMDB 专用代理（可选）：http://127.0.0.1:7890；留空=直连，失败回退资源站代理";}
    renderTmdbKeyState(c);
  }catch(e){}})();
  const tmdbSave=document.getElementById("tmdbSave");
  if(tmdbSave)tmdbSave.addEventListener("click",async()=>{
    const en=document.getElementById("tmdbEnabled").checked;
    const db=document.getElementById("doubanEnabled").checked;
    const k=(document.getElementById("tmdbKey").value||"").trim();
    if(k && !/^[0-9a-fA-F]{32}$/.test(k)){await uiAlert({title:"提示",body:"TMDB API Key 应为 32 位十六进制字符"});return;}
    const body={tmdb_enabled:en,douban_enabled:db};const _px=(document.getElementById("tmdbProxy").value||"").trim();if(_px)body.tmdb_proxy=_px;if(k)body.tmdb_api_key=k;
    try{
      const r=await jpost("/v/api/ext/config",body);
      if(r&&r.code===0){if(CFG&&k)CFG.has_tmdb_api_key=true;renderTmdbKeyState(CFG||{});toast("TMDB 设置已保存");const st=document.getElementById("tmdbStatus");if(st)st.textContent=(k?"新 Key 已保存；":"设置已保存，原 Key 保持不变；")+"富化后台异步生效。";}
      else{await uiAlert({title:"提示",body:"保存失败："+((r&&r.msg)||"未知错误")});}
    }catch(e){await uiAlert({title:"提示",body:"保存失败："+e.message});}
  });
  const tmdbClear=document.getElementById("tmdbClear");
  if(tmdbClear)tmdbClear.addEventListener("click",async()=>{
    if(!await uiConfirm({title:"确认清空",body:"确定清空 TMDB API Key？",danger:true}))return;
    try{
      const r=await jpost("/v/api/ext/config",{clear_tmdb_api_key:true});
      if(r&&r.code===0){if(CFG)CFG.has_tmdb_api_key=false;renderTmdbKeyState(CFG||{});toast("TMDB API Key 已清空");}
      else{await uiAlert({title:"提示",body:"清空失败："+((r&&r.msg)||"未知错误")});}
    }catch(e){await uiAlert({title:"提示",body:"清空失败："+e.message});}
  });
  const tmdbTest=document.getElementById("tmdbTest");
  if(tmdbTest)tmdbTest.addEventListener("click",async()=>{
    const st=document.getElementById("tmdbStatus");
    if(st)st.textContent="正在测试 TMDB 连接…";
    try{
      const r=await jget("/v/api/ext/tmdb/test");
      if(st)st.textContent=(r&&r.code===0)?""+(r.msg||"TMDB 连接正常"):""+((r&&r.msg)||"连接失败");
    }catch(e){if(st)st.textContent="测试失败："+e.message;}
  });
  const doubanTest=document.getElementById("doubanTest");
  if(doubanTest)doubanTest.addEventListener("click",async()=>{
    const st=document.getElementById("tmdbStatus");
    if(st)st.textContent="正在测试豆瓣连接…";
    try{
      const r=await jget("/v/api/ext/douban/test");
      if(st)st.textContent=(r&&r.code===0)?""+(r.msg||"豆瓣连接正常"):""+((r&&r.msg)||"连接失败");
    }catch(e){if(st)st.textContent="测试失败："+e.message;}
  });
});

/* ---------- 概览 ---------- */
/* ---------- 本设备识别（自检） ---------- */
async function loadWhoami(){
  try{
    const r=await jget("/v/api/ext/whoami");const d=r.data||{};
    const kindMap={tv:"TV / 电视盒子",android:"Android 手机 / 平板",ios:"iPhone / iPad",web:"Web 浏览器",unknown:"未识别设备"};
    $("ovClientKind").textContent=d.label||"-";
    $("ovClient").textContent=kindMap[d.kind]||d.kind||"未知设备";
    $("ovClientModel").textContent=(d.is_mobile?"移动端":"桌面端")+(d.kind==="web"?" · 网页版":"");
    $("ovClientStrict").textContent=d.strict_card?"严格字段规整":"宽松字段";
    $("ovClientUa").textContent=d.ua||"";
  }catch(e){$("ovClient").textContent="识别失败";$("ovClientModel").textContent=String(e);}
}

/* ---------- 实时播放诊断 ---------- */
let LIVE_TIMER=null;
const LIVE_STAGE={library:"媒体库",browse:"片单",search:"搜索",detail:"详情",
  season:"季",episode:"选集",streams:"线路",play:"起播",media:"播放",
  hls:"清单",seg:"分片",direct:"直链",favorite:"收藏",history:"历史"};
const LIVE_ORIGIN={local:"插件构造",mixed:"合并官方",upstream:"透传官方",redirect:"重定向"};
function ago(a){return a<5?"刚刚":a<60?Math.floor(a)+"秒前":Math.floor(a/60)+"分前";}
function liveOrigin(o){return esc(LIVE_ORIGIN[o]||o||"未知");}
function liveLine(v){
  const s=String(v||"");if(!s)return "";
  if(/xiaoya/i.test(s))return "小雅资源";
  if(/pansou/i.test(s))return "PanSou";
  if(s.indexOf("builtin-")===0)return s.slice(8).split("::")[0];
  return s.length>36?s.slice(0,36)+"…":s;
}
function clockOf(ts){const d=new Date((ts||0)*1000);return isNaN(d.getTime())?"—":d.toLocaleTimeString("zh-CN",{hour12:false});}
let LIVE_SIG="",LIVE_RENDER_AT=0;
async function loadLive(force){
  if(!document.getElementById("liveDevices"))return;
  // 后台标签页/手机切后台时不再每轮拉 59KB 并重建整块 DOM，回来时补一次。
  if(!force&&document.visibilityState==="hidden")return;
  let d;
  try{d=(await jget("/v/api/ext/live")).data||{devices:[]};}
  catch(e){$("liveState").textContent="连接失败";$("livePulse").className="dot bad";return;}
  $("liveState").textContent="实时";$("livePulse").className="dot ok";
  LIVE_NOW=d.now||Date.now()/1000;
  // 数据未变时不重排活动表（现在时间仍在走），每 30s 强制刷新一次相对时间。
  const sig=JSON.stringify(d.devices||[]);
  if(!force&&sig===LIVE_SIG&&Date.now()-LIVE_RENDER_AT<30000)return;
  LIVE_SIG=sig;LIVE_RENDER_AT=Date.now();
  const devs=d.devices||[],summary=$("liveSummary");
  const reqN=devs.reduce((n,dv)=>n+(dv.reqs||0),0),errN=devs.reduce((n,dv)=>n+(dv.errors||0),0);
  if(summary)summary.innerHTML=`<span><strong>${devs.length} 台设备</strong> · <strong>${reqN} 次请求</strong></span><span>最近 30 分钟 · <strong>${errN} 次错误</strong></span>`;
  if(!devs.length){
    $("liveDevices").innerHTML='<div class="now-playing"><div class="now-label">最近 30 分钟</div><h3 class="now-title">暂无播放活动</h3><div class="now-meta">在电视、手机或网页播放一部影片后，这里会显示实时链路</div></div>';
    renderLineLog(null);renderDiagnosis(devs);return;
  }
  const focus=devs.find(dv=>dv.session)||devs[0],sess=focus.session||null;
  const latest=(focus.events||[])[0]||{},stage=(sess&&sess.stage)||latest.stage||"play";
  const title=(sess&&sess.title)||latest.title||"在线播放",latestStatus=latest.status||"—";
  const line=(sess&&sess.line)||latest.line||"";
  const stages=[["library","媒体库"],["detail","详情"],["streams","线路"],["play","起播"],["seg","分片"]];
  const stageIndex=st=>["seg","media","hls","direct"].includes(st)?4:(st==="play"?3:(st==="streams"?2:(["detail","season","episode","favorite","history"].includes(st)?1:0)));
  const current=stageIndex(stage);
  const chain=stages.map(([key,label],i)=>`<div class="chain-step ${i<current?"done":(i===current?"current":"")}"><span class="chain-dot"></span>${label}</div>`).join("");
  const statusClass=Number(latestStatus)>=400?"bad":"ok";
  const nowHtml=`<div class="now-playing"><div class="now-top"><div><div class="now-label">${sess?"当前播放":"最近活动"}</div><h3 class="now-title">${esc(title)}</h3>
    <div class="now-meta">${esc(focus.label||focus.kind||"设备")} · ${liveOrigin(latest.origin||"local")} · ${LIVE_STAGE[stage]||stage}${line?" · 线路 "+esc(liveLine(line)):""}${sess&&sess.error?" · 播放异常":""}</div></div>
    <div class="response"><strong class="status-code ${statusClass}">${esc(latestStatus)}</strong><span>最近响应</span></div></div>
    <div class="playback-chain" aria-label="当前播放链路">${chain}</div></div>`;
  const events=devs.flatMap(dv=>(dv.events||[]).map(e=>({...e,device:dv.label||dv.kind||"设备"})))
    .sort((a,b)=>(b.t||0)-(a.t||0)).slice(0,6);
  const rows=events.map(e=>{
    const bad=Number(e.status)>=400;
    return `<tr><td class="status-code ${bad?"bad":"ok"}">${esc(e.status||"—")}</td><td>${liveOrigin(e.origin)}</td><td>${LIVE_STAGE[e.stage]||esc(e.stage||"—")}</td>
      <td class="content-cell">${esc(e.title||"在线播放")}<span class="event-device">${esc(e.device)}</span></td><td>${ago(LIVE_NOW-(e.t||LIVE_NOW))}</td></tr>`;
  }).join("");
  const table=`<table class="activity-table" aria-label="最近播放请求"><thead><tr><th>状态</th><th>来源</th><th>环节</th><th>内容</th><th>时间</th></tr></thead><tbody>${rows||'<tr><td colspan="5" class="muted">暂无请求记录</td></tr>'}</tbody></table>`;
  const details=devs.map(dv=>`<div class="device-detail"><strong>${esc(dv.label||dv.kind||"设备")}</strong> · ${esc(dv.ip||"未知地址")} · ${dv.reqs||0} 次请求 · ${dv.errors||0} 次错误<div class="ua-detail">${esc(dv.ua||"未知 UA")}</div></div>`).join("");
  $("liveDevices").innerHTML=nowHtml+table+`<details class="device-details"><summary>设备与 UA 详情</summary>${details}</details>`;
  renderLineLog(sess,title,focus);
  renderDiagnosis(devs);
}

function renderLineLog(sess,title){
  const box=$("liveLineLog");if(!box)return;
  const log=(sess&&sess.log)||[];
  if(!log.length){box.innerHTML="";return;}
  const rows=log.slice(-160).map(function(e){
    const bad=Number(e.status)>=400;
    const detail=[e.note,e.p].filter(Boolean).join(" · ");
    return "<tr><td>"+clockOf(e.t)+"</td><td class=\"status-code "+(bad?"bad":"ok")+"\">"+esc(e.status||"—")+"</td><td>"+esc(liveLine(e.line)||"—")+"</td><td>"+esc(LIVE_STAGE[e.stage]||e.stage||"—")+"</td><td>"+liveOrigin(e.origin)+"</td><td class=\"content-cell\">"+esc(detail||"—")+"</td></tr>";
  }).join("");
  box.innerHTML="<div class=\"live-log-head\"><div><span class=\"live-log-title\">当前播放线路日志</span><span class=\"live-log-sub\">"+esc(title||"")+" · "+esc(liveLine(sess.line)||"未识别线路")+"</span></div><span class=\"muted sm\">"+log.length+" 条 · 旧→新</span></div><div class=\"live-log\" id=\"liveLog\"><table class=\"activity-table live-log-table\"><thead><tr><th>时间</th><th>状态</th><th>线路</th><th>环节</th><th>来源</th><th>详情</th></tr></thead><tbody>"+rows+"</tbody></table></div>";
  const sc=$("liveLog");if(sc)sc.scrollTop=sc.scrollHeight;
}
/* ---------- 错误自动归因 ---------- */
let LIVE_DATA=[];let LIVE_NOW=0;
const STAGE_NAME={library:"媒体库",browse:"片单",search:"搜索",detail:"详情",
  season:"季",episode:"选集",streams:"线路",play:"起播",media:"播放",
  hls:"清单",seg:"分片",direct:"直链",favorite:"收藏",history:"历史"};
// 归因规则：按 阶段+状态+来源 推断根因与建议
function diagnoseDevice(dv){
  // 优先用当前播放会话的整段错误（不随每设备 60 条事件环形缓冲丢失），
  // 没有会话时再退回最近事件；两者都按时间正序分析。
  const sessErrs=(dv.session&&dv.session.errors)||[];
  const errs=sessErrs.length?sessErrs.slice():((dv.events||[]).filter(e=>e.err).reverse());
  if(!errs.length)return null;
  const byCode={};errs.forEach(e=>byCode[e.status]=(byCode[e.status]||0)+1);
  const first=errs[0]; // 时间最早的错误
  const last=errs[errs.length-1];
  let cause="",fix="",severity="warn";
  const st=last.status, stage=last.stage, origin=last.origin;
  if(st===403){
    if(["seg","hls","direct","media"].includes(stage)){cause="源站/CDN 鉴权拒绝（防盗链或链接过期）";fix="该资源站该线路受限，请切换其它线路或换源；属源站问题，非插件故障。";}
    else if(origin==="upstream"){cause="飞牛官方后端返回 403（权限/登录态）";fix="检查飞牛账号登录与媒体库访问权限。";}
    else{cause="请求被拒绝（403）";fix="重试或更换线路。";}
  }else if(st===404){
    if(["hls","seg","direct","media"].includes(stage)){cause="该线路解析不出可播地址（片源失效/无 HLS）";fix="播放源本身问题：请切换线路或换一个同名资源。";severity="src";}
    else if(stage==="detail"||stage==="browse"){cause="条目尚未解析出片源或已失效";fix="稍后重试，或用顶部搜索同名资源。";}
    else{cause="资源不存在（404）";fix="刷新或换源。";}
  }else if(st===502||st===504){
    cause=stage==="seg"?"分片上游抓取失败/超时":"插件向上游或资源站取数失败（502/504）";
    fix="资源站临时抖动，通常会自动重试；若反复出现请切换线路/源。";
  }else if(st===503){cause="暂无可播片源";fix="该条目暂未匹配到可播资源，稍后再试或搜索同名。";}
  else if(st===500){cause="服务端处理错误（500）";fix="请连同下方诊断信息反馈，多为某个异常响应头/数据形态，会持续完善兼容。";severity="err";}
  else if(st===499){cause="客户端主动取消请求（499），不是源站或插件报错",fix="常见于切集/退出播放/自动连播时旧请求被取消，可忽略；若同时出现真实播放失败，请重试并查看是否有 5xx 或 302/206 之外的错误。";}
  else if(origin==="upstream"&&st>=400){cause=`飞牛官方后端返回 ${st}`;fix="非插件注入路径，检查官方服务/网络。";}
  else{cause=`请求失败（HTTP ${st}，环节：${STAGE_NAME[stage]||stage}）`;fix="重试；如反复出现请复制诊断信息反馈。";}
  return {dv,cause,fix,severity,st,stage:STAGE_NAME[stage]||stage,
    line:last?last.line||"":"",at:last?ago(LIVE_NOW-last.t):"",count:errs.length,byCode};
}
function renderDiagnosis(devs){
  LIVE_DATA=devs;
  const box=$("liveDiagnosis");if(!box)return;
  const findings=devs.map(diagnoseDevice).filter(Boolean);
  if(!findings.length){box.innerHTML="";return;}
  box.innerHTML=findings.slice(0,3).map(f=>{
    const color=f.severity==="err"?"var(--err)":(f.severity==="src"?"var(--accent)":"var(--warn)");
    return `<div class="diag" style="border-left:2px solid ${color}">
      <div><b style="color:${color}">${esc(f.dv.label)}</b> · ${esc(f.stage)} · ${f.count} 次错误
        ${f.line?(" · 线路 "+esc(liveLine(f.line))):""}${f.dv.session&&f.dv.session.title?(" · "+esc(f.dv.session.title)):""}</div>
      <div class="sm" style="margin-top:4px"><b>归因：</b>${esc(f.cause)}</div>
      <div class="sm muted" style="margin-top:4px"><b>建议：</b>${esc(f.fix)}</div>
    </div>`;
  }).join("");
}
async function copyDiagnosis(){
  try{
    const devs=LIVE_DATA;
    const now=new Date();
    const lines=[];
    lines.push("fnmedia-ext 播放诊断 · "+now.toLocaleString());
    lines.push("服务: "+location.host+" · 设备数 "+devs.length);
    devs.forEach((dv,i)=>{
      lines.push("");
      lines.push(`[${i+1}] ${dv.label} · ${dv.ip} · 请求${dv.reqs} 错误${dv.errors} · 最近${ago(dv.ago)}`);
      lines.push("UA: "+dv.ua);
      if(dv.session)lines.push("当前: "+(dv.session.title||"")+" · 线路"+(dv.session.line?liveLine(dv.session.line):"未识别")+" · 环节"+(STAGE_NAME[dv.session.stage]||dv.session.stage)+(dv.session.error?(" · 异常 "+dv.session.error):" · 正常"));
      const f=diagnoseDevice(dv);
      if(f){lines.push("归因: "+f.cause);lines.push("建议: "+f.fix);}
      const log=(dv.session&&dv.session.log)||[];
      if(log.length){
        lines.push("当前线路日志（旧→新，共"+log.length+"条）:");
        log.slice(-120).forEach(e=>{
          const detail=String(e.p||"").replace(/[&<>]/g,"");
          lines.push(`  ${clockOf(e.t)} ${e.status} [${liveLine(e.line)||"-"}] ${STAGE_NAME[e.stage]||e.stage} ${detail} ${e.note||""}`);
        });
      }else{
        (dv.events||[]).slice(0,12).reverse().forEach(e=>{
          lines.push(`  ${e.status} [${e.origin}] ${STAGE_NAME[e.stage]||e.stage} ${String(e.p||"").replace(/[&<>]/g,"")} ${e.note||""}`);
        });
      }
      // 错误计数可能来自当前线路之外或更早的请求；只复制成功日志会让反馈缺失
      // 真正的错误明细（#143 诊断“错误11”但正文全是 200/206）。这里把会话错误与
      // 设备最近事件中的错误合并去重，排不进去时明确提示已被环形缓冲覆盖。
      const seenErr=new Set();
      const errRows=[];
      const addErr=(e)=>{
        if(!e)return;
        const key=[e.t,e.status,e.stage,e.p].join("|");
        if(seenErr.has(key))return;
        seenErr.add(key);errRows.push(e);
      };
      ((dv.session&&dv.session.errors)||[]).forEach(addErr);
      (dv.events||[]).filter(e=>e&&e.err).reverse().forEach(addErr);
      if(errRows.length){
        lines.push("错误记录（旧→新，共"+errRows.length+"条，累计错误"+dv.errors+"次）:");
        errRows.sort((a,b)=>Number(a.t||0)-Number(b.t||0)).slice(-40).forEach(e=>{
          const detail=String(e.p||"").replace(/[&<>]/g,"");
          lines.push(`  ${clockOf(e.t)} ${e.status} [${liveLine(e.line)||e.origin||"-"}] ${STAGE_NAME[e.stage]||e.stage} ${detail} ${e.note||""}`);
        });
      }else if(dv.errors){
        lines.push("错误记录：最近事件缓冲未保留错误明细（累计错误"+dv.errors+"次，可能已被环形缓冲覆盖）");
      }
    });
    const text=lines.join("\n");
    try{await navigator.clipboard.writeText(text);}
    catch(_){const ta=document.createElement("textarea");ta.value=text;document.body.appendChild(ta);ta.select();document.execCommand("copy");ta.remove();}
    toast("诊断信息已复制，可直接粘贴反馈");
  }catch(e){toast("复制失败："+e,"fail");}
}
function startLivePoll(){
  if(LIVE_TIMER)return;
  LIVE_TIMER=setInterval(()=>loadLive(false),5000);loadLive(false);
  if(!startLivePoll._vis){
    startLivePoll._vis=true;
    document.addEventListener("visibilitychange",()=>{
      if(document.visibilityState==="visible")loadLive(true);
    });
  }
}
function stopLivePoll(){if(LIVE_TIMER){clearInterval(LIVE_TIMER);LIVE_TIMER=null;}}

function renderOverview(){
  if(!STATUS)return;
  const c=STATUS.charts&&STATUS.charts.counts||{};
  const hotN=(c.movie||0)+(c.tv||0)+(c.anime||0)+(c.variety||0);
  $("ovSrcN").textContent=CFG.sources.filter(s=>s.enabled).length;
  $("ovSrcMeta").textContent=`共 ${CFG.sources.length} 个已配置`;
  $("ovCacheN").textContent=STATUS.cached_titles||0;
  $("ovHotN").textContent=hotN;
  $("ovHotBreakdown").textContent=`电影 ${c.movie||0} · 剧集 ${c.tv||0} · 动漫 ${c.anime||0} · 综艺 ${c.variety||0}`;
  const cats=(STATUS.catalog&&STATUS.catalog.categories)||{};
  $("ovCatN").textContent=Object.values(cats).filter(x=>x.routes>0).length+"/4";
  $("ovHotMeta").textContent=(STATUS.charts&&STATUS.charts.refreshing?"正在刷新榜单":"榜单最近刷新："+fmtTs(STATUS.charts&&STATUS.charts.updated_at))
    +` · 数据源 ${(STATUS.charts&&STATUS.charts.provider_ok)||0}/${(STATUS.charts&&STATUS.charts.provider_total)||0}`
    +(STATUS.charts&&STATUS.charts.last_error?(" · "+STATUS.charts.last_error):"");
}

/* ---------- 插件资源监控 ---------- */
function fmtResBytes(n){
  n=Number(n)||0;
  if(n>=1073741824)return (n/1073741824).toFixed(2)+" GB";
  if(n>=1048576)return (n/1048576).toFixed(1)+" MB";
  if(n>=1024)return (n/1024).toFixed(0)+" KB";
  return Math.round(n)+" B";
}
function fmtResPct(n){
  n=Number(n);
  if(!isFinite(n))return "—";
  if(n>0&&n<0.01)return "<0.01%";
  if(n<1)return n.toFixed(2)+"%";
  return n.toFixed(1)+"%";
}
function resSourceLabel(s){return s==="cgroup"?"cgroup 进程组":"进程树";}
let RES_TIMER=null;
function startResourcePoll(){
  if(RES_TIMER)return;
  RES_TIMER=setInterval(()=>loadResources(false),5000);loadResources(true);
  if(!startResourcePoll._vis){
    startResourcePoll._vis=true;
    document.addEventListener("visibilitychange",()=>{
      if(document.visibilityState==="visible"&&document.querySelector("#page-resource.active"))loadResources(true);
    });
  }
}
function stopResourcePoll(){if(RES_TIMER){clearInterval(RES_TIMER);RES_TIMER=null;}}
async function loadResources(force){
  if(!$("resCpu"))return;
  if(!force&&document.visibilityState==="hidden")return;
  try{
    const r=await jget("/v/api/ext/resources");
    if(!r||r.code!==0||!r.data)throw new Error((r&&r.msg)||"资源接口无数据");
    const d=r.data,cpu=d.cpu||{},mem=d.memory||{},host=d.host||{};
    $("resState").textContent="实时";$("resPulse").className="dot ok";
    const cores=Number(cpu.cores||0),hcores=Number(cpu.host_cores||host.cores||0);
    $("resCpu").textContent=fmtResPct(cpu.percent);
    $("resCpuMeta").textContent="≈"+(cores>0&&cores<0.01?"<0.01":cores.toFixed(2))+" 核 · "+(hcores||"?")+" 核主机"+(d.sample_seconds?(" · 采样窗口 "+Number(d.sample_seconds).toFixed(1)+"s"):"");
    $("resMem").textContent=fmtResBytes(mem.rss_bytes||0);
    let memMeta="RSS 合计 · 占主机 "+fmtResPct(mem.percent);
    if(mem.cgroup_current_bytes!=null){
      memMeta+=" · cgroup 计费 "+fmtResBytes(mem.cgroup_current_bytes);
      if(mem.cgroup_max_bytes)memMeta+=" / 上限 "+fmtResBytes(mem.cgroup_max_bytes);
    }
    $("resMemMeta").textContent=memMeta;
    $("resProcs").textContent=String(d.process_count||0);
    const roles={};(d.processes||[]).forEach(p=>{const k=p.role||"插件进程";roles[k]=(roles[k]||0)+1;});
    $("resProcMeta").textContent=resSourceLabel(d.source)+" · "+(Object.keys(roles).map(k=>k+(roles[k]>1?("×"+roles[k]):"")).join(" · ")||"—");
    $("resSource").textContent="采样范围："+resSourceLabel(d.source);
    $("resUpdated").textContent="更新于 "+new Date((d.sampled_at||Date.now()/1000)*1000).toLocaleTimeString("zh-CN",{hour12:false});
    const procs=(d.processes||[]).slice().sort((a,b)=>(b.rss_bytes||0)-(a.rss_bytes||0));
    const box=$("resProcBox"),list=$("resProcList");
    if(box&&list){
      box.hidden=!procs.length;
      list.innerHTML=procs.map(p=>`<div class="resource-proc-row"><strong>${esc(p.role||"插件进程")}<span class="muted sm"> ${esc(p.name||"")}</span></strong><span class="pid">PID ${esc(String(p.pid||""))}</span><span class="rss">${esc(fmtResBytes(p.rss_bytes||0))}</span></div>`).join("");
    }
  }catch(e){
    $("resState").textContent="不可用";$("resPulse").className="dot bad";
    $("resCpuMeta").textContent="采样失败："+String(e&&e.message||e);
    $("resUpdated").textContent="更新失败";
  }
}

/* ---------- 虚拟媒体库 ---------- */
let LIBS=[];
let LIBMETA={placement:"front",order:[],anchor:""};
let LOCALLIBS=[];
let ACCOUNTS=null;
async function loadLibs(){
  try{const r=await jget("/v/api/ext/libs");LIBS=((r.data&&r.data.libs)||[]).map(L=>Object.assign({},L,{group:libGroupOf(L)}));
    LIBMETA={placement:r.data&&r.data.placement||"front",order:(r.data&&r.data.order)||[],anchor:(r.data&&r.data.anchor)||""};
    if($("catEnabled"))$("catEnabled").checked=!!(r.data&&r.data.catalog_enabled);
  }catch(e){LIBS=[];}
}
function catKeyOf(title){
  if(/电影/.test(title))return "movie"; if(/剧/.test(title))return "tv";
  if(/动漫|番/.test(title))return "anime"; if(/综艺/.test(title))return "variety"; return "";
}
function libGroupOf(L){
  const g=(L&&L.group)||"",k=(L&&L.kind)||"",key=(L&&L.key)||"";
  if(g)return g;
  if(k==="chart"||key.indexOf("chart:")===0)return "hot";
  if(k==="catalog"||key.indexOf("catalog:")===0)return "catalog";
  return "";
}
function libCardHtml(L,ic){
  return `<div class="lib" data-g="${esc(L.guid)}"><div class="ic">${icon(ic)}</div>
    <div style="flex:1;min-width:0"><div class="t">${esc(L.title)}</div>
      <div class="c">${libGroupOf(L)==="hot"?(L.count+" 条"):(L.count?("路由 "+L.count):"建库中…")}</div></div>
    <label class="pin" title="在飞牛影视媒体库列表中置顶">
      <input type="checkbox" ${L.pinned?"checked":""} onchange="togglePin(this)" data-guid="${esc(L.guid)}"/>置顶</label>
  </div>`;
}
async function togglePin(el){
  const guid=(el&&el.dataset&&el.dataset.guid)||"";
  try{
    const r=await jpost("/v/api/ext/lib/pin",{guid,pinned:el.checked});
    if(r.code===0){toast(el.checked?"已置顶":"已取消置顶");LIBS.forEach(x=>{if(x.guid===guid)x.pinned=el.checked;});}
    else{el.checked=!el.checked;toast(r.msg||"设置失败","fail");}
  }catch(e){el.checked=!el.checked;toast("设置失败","fail");}
}
function orderedManageLibs(){
  const rest=LIBS.filter(L=>!(LIBMETA.order||[]).includes(L.key));
  const head=(LIBMETA.order||[]).map(k=>LIBS.find(L=>L.key===k)).filter(Boolean);
  return head.concat(rest);
}
function renderLibManage(){
  const box=$("libManage"); if(!box)return;
  const arr=orderedManageLibs();
  const kindIcon=L=>({chart:"chart",catalog:"globe",standalone:"source","guard-native":"folder",guard:"folder",xlib:"cloud",t4:"puzzle"}[L.kind]||"folder");
  box.innerHTML=arr.map((L,i)=>`
    <div style="display:flex;align-items:center;gap:8px;padding:6px 8px;border:1px solid var(--line);border-radius:8px">
      <span class="ic">${icon(kindIcon(L))}</span>
      <span style="flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(L.title)}</span>
      <button class="small" style="padding:2px 8px" ${i===0?"disabled":""} onclick="moveLib(this,-1)" data-key="${esc(L.key)}">上移</button>
      <button class="small" style="padding:2px 8px" ${i===arr.length-1?"disabled":""} onclick="moveLib(this,1)" data-key="${esc(L.key)}">下移</button>
      <label style="margin:0;font-size:12px;display:inline-flex;align-items:center;gap:4px" title="在飞牛影视中显示">
        <input type="checkbox" ${!L.hidden?"checked":""} onchange="toggleLibVisible(this)" data-key="${esc(L.key)}"/>显示</label>
    </div>`).join("");
}
async function moveLib(el,dir){
  const key=(el&&el.dataset&&el.dataset.key)||"";
  const arr=orderedManageLibs(),keys=arr.map(L=>L.key);
  const i=keys.indexOf(key),j=i+dir;
  if(i<0||j<0||j>=keys.length)return;
  [keys[i],keys[j]]=[keys[j],keys[i]];
  LIBMETA.order=keys;
  const r=await jpost("/v/api/ext/lib/order",{order:keys,placement:LIBMETA.placement});
  if(r.code===0){await loadLibs();renderLibrary();toast("顺序已保存");}else toast(r.msg||"排序保存失败","fail");
}
async function toggleLibVisible(el){
  const key=(el&&el.dataset&&el.dataset.key)||"";
  try{
    const r=await jpost("/v/api/ext/lib/visibility",{key,hidden:!el.checked});
    if(r.code===0){const L=LIBS.find(x=>x.key===key);if(L)L.hidden=!el.checked;
      await loadLibs();renderLibrary();
      toast(el.checked?"已设为显示":"已隐藏（所有账号不可见，后台刷新中）");}
    else{el.checked=!el.checked;toast(r.msg||"设置失败","fail");}
  }catch(e){el.checked=!el.checked;toast("设置失败","fail");}
}
async function loadLocalLibs(){
  try{const r=await jget("/v/api/ext/local-libs");LOCALLIBS=(r.data||[]);
    const sel=$("libAnchor"); if(!sel)return;
    const cur=LIBMETA.anchor;
    sel.innerHTML=LOCALLIBS.map(L=>`<option value="${L.guid}" ${L.guid===cur?"selected":""}>${esc(L.title||L.guid.slice(0,8))}</option>`).join("");
    if(cur&&!LOCALLIBS.some(L=>L.guid===cur))sel.insertAdjacentHTML("afterbegin",`<option value="${cur}" selected>${cur.slice(0,10)}（可能已失效）</option>`);
  }catch(e){}
}
function onPlacementChange(){
  const p=$("libPlacement").value;
  $("anchorWrap").style.display=p==="after"?"":"none";
  if(p==="after"){loadLocalLibs().then(savePlacement);}else{savePlacement();}
}
async function savePlacement(){
  const p=$("libPlacement").value; LIBMETA.placement=p;
  const body={placement:p,order:LIBMETA.order};
  if(p==="after")body.anchor=($("libAnchor")||{}).value||LIBMETA.anchor||"";
  const r=await jpost("/v/api/ext/lib/order",body);
  if(r.code===0){LIBMETA.anchor=body.anchor||"";
    toast(p==="front"?"虚拟库将排在本地库之前":(p==="back"?"虚拟库将排在本地库之后":"已插到指定本地库之后"));}
  else toast(r.msg||"位置保存失败","fail");
}
async function loadAccounts(){
  try{ACCOUNTS=await jget("/v/api/ext/accounts");}catch(e){ACCOUNTS=null;}
  renderAcl();
}
function renderAcl(){
  const box=$("aclBox"); if(!box)return;
  if(!ACCOUNTS||!ACCOUNTS.data){box.innerHTML='<div class="hint">账号信息加载失败，请稍后刷新。</div>';return;}
  const d=ACCOUNTS.data;
  $("aclDefaultVisible").checked=!!d.default_visible;
  $("aclDefaultOnline").checked=!!d.default_online;
  const libs=d.libs||[];
  box.innerHTML=(d.users||[]).map(u=>{
    const acl=u.acl,configured=Array.isArray(acl);
    const allow=configured?new Set(acl):null;
    const checks=libs.map(L=>{
      const on=allow?allow.has(L.key):true,dis=allow?"":"disabled";
      return `<label style="display:inline-flex;align-items:center;gap:4px;margin:2px 10px 2px 0;font-size:12px">
        <input type="checkbox" data-k="${esc(L.key)}" ${on?"checked":""} ${dis}/>${esc(L.title)}</label>`;
    }).join("");
    const onlineOn=allow?allow.has("__online__"):true;
    return `<div style="border:1px solid var(--line);border-radius:9px;padding:9px;margin:8px 0">
      <div style="display:flex;align-items:center;gap:10px;margin-bottom:4px;flex-wrap:wrap">
        <b>${esc(u.name)}${u.is_admin?' <span class="sub">（管理员始终全部可见）</span>':''}</b>
        <label style="margin-left:auto;font-size:12px"><input type="checkbox" ${configured?"checked":""} onchange="toggleAclMode(this)" data-guid="${esc(u.guid)}"/> 单独授权</label>
      </div>
      <div data-acl-libs="${esc(u.guid)}" ${configured?"":"style='opacity:.5'"}>
        <label style="display:inline-flex;align-items:center;gap:4px;margin:2px 10px 2px 0;font-size:12px">
          <input type="checkbox" data-k="__online__" ${onlineOn?"checked":""} ${configured?"":"disabled"}/>在线搜索/片源</label>
        ${checks}
      </div>
      <div class="btn-row" style="margin-top:6px">
        <button class="primary small" onclick="saveAcl(this)" data-guid="${esc(u.guid)}">保存该账号</button></div></div>`;
  }).join("") || '<div class="hint">未发现飞牛影视账号（在飞牛系统“用户管理”创建并用该账号登录影视后出现）。</div>';
}
function aclArea(guid){
  return Array.from(document.querySelectorAll("[data-acl-libs]"))
    .find(x=>x.getAttribute("data-acl-libs")===guid)||null;
}
function toggleAclMode(el){
  const guid=(el&&el.dataset&&el.dataset.guid)||"";
  const area=aclArea(guid);if(!area)return;
  area.querySelectorAll("input").forEach(cb=>{cb.disabled=!el.checked;});
  area.style.opacity=el.checked?"1":".5";
  if(!el.checked){saveAclRaw(guid,null);}
}
async function saveAcl(el){
  const guid=(el&&el.dataset&&el.dataset.guid)||"";
  const area=aclArea(guid);if(!area)return;
  const allow=Array.from(area.querySelectorAll("input:checked")).map(cb=>cb.getAttribute("data-k"));
  await saveAclRaw(guid,allow);
}
async function saveAclRaw(guid,allow){
  const r=await jpost("/v/api/ext/account/acl",{guid,allow});
  if(r.code===0){toast("账号授权已保存");await loadAccounts();}else toast(r.msg||"保存失败","fail");
}
async function saveAclDefaults(){
  const r=await jpost("/v/api/ext/account/acl",{
    default_visible:$("aclDefaultVisible").checked,
    default_online:$("aclDefaultOnline").checked});
  if(r.code===0){toast("默认策略已保存");await loadAccounts();}else toast(r.msg||"保存失败","fail");
}
function renderLibrary(){
  if(!STATUS){
    loadStatus().then(()=>{try{renderLibrary();}catch(e){}}).catch(()=>{});
    return;
  }
  $("hotEnabled").checked=CFG.hot_library_enabled!==false;
  if($("catEnabled"))$("catEnabled").checked=CFG.catalog_library_enabled!==false;
  if($("catEthics"))$("catEthics").checked=CFG.catalog_ethics_enabled===true;
  if($("t4Enabled"))$("t4Enabled").checked=CFG.t4_library_enabled!==false;
  const t4=LIBS.find(x=>x.kind==="t4");
  try{renderT4Hint();}catch(e){}
  if($("t4Libs"))$("t4Libs").innerHTML=t4?`<div class="lib"><div class="ic">${icon("puzzle")}</div><div><div class="t">${esc(t4.title)}</div><div class="c">${t4.count||0} 个插件</div></div></div>`:'<div class="hint">未配置 T4 源</div>';
  $("hotInterval").value=Math.round((CFG.hot_refresh_interval||21600)/3600);
  if($("standaloneTotal"))$("standaloneTotal").value=(CFG.standalone_fixed_total===undefined?240:CFG.standalone_fixed_total);
  const c=STATUS.charts&&STATUS.charts.counts||{};
  const cats=(STATUS.catalog&&STATUS.catalog.categories)||{};
  const hotIc={movie:"movie",tv:"tv",anime:"anime",variety:"variety"};
  if(LIBS.length){
    $("hotLibs").innerHTML=LIBS.filter(x=>libGroupOf(x)==="hot").map(L=>libCardHtml(L,hotIc[catKeyOf(L.title)]||"chart")).join("");
    $("catLibs").innerHTML=LIBS.filter(x=>libGroupOf(x)==="catalog").map(L=>libCardHtml(L,"globe")).join("");
  }else{
    $("hotLibs").innerHTML=[["movie","movie","热门电影",c.movie||0],["tv","tv","热门剧集",c.tv||0],["anime","anime","动漫新番",c.anime||0],["variety","variety","热门综艺",c.variety||0]]
        .map(([k,ic,t,n])=>`<div class="lib"><div class="ic">${icon(ic)}</div><div><div class="t">${t}</div><div class="c">${n} 条</div></div></div>`).join("");
    $("catLibs").innerHTML=[["movie","海量电影"],["tv","海量剧集"],["anime","海量动漫"],["variety","海量综艺"]]
      .map(([k,t])=>{const n=(cats[k]||{}).routes||0;
        return `<div class="lib"><div class="ic">${icon("globe")}</div><div><div class="t">${t}</div><div class="c">${n?("路由 "+n):"建库中…"}</div></div></div>`;}).join("");
  }
  if($("catStatus"))$("catStatus").textContent=catDiagText();
  $("hotStatus").textContent=(STATUS.charts&&STATUS.charts.refreshing?"正在后台刷新榜单…":"最近刷新："+fmtTs(STATUS.charts&&STATUS.charts.updated_at))
    +` · 数据源 ${(STATUS.charts&&STATUS.charts.provider_ok)||0}/${(STATUS.charts&&STATUS.charts.provider_total)||0}`
    +(STATUS.charts&&STATUS.charts.last_error?(" · "+STATUS.charts.last_error):"");
}
function catDiagText(){
  const d=(STATUS&&STATUS.catalog_diag)||{};
  if(d.reason)return d.reason;
  const n=d.routes||0;
  return n?("分类路由已建立 "+n+" 条"+(d.refreshing?"（正在刷新）":""))
          :"分类路由正在建立，稍后自动出现（可点「立即重建海量库」）";
}
async function rebuildCat(){
  try{
    const r=await jpost("/v/api/ext/catalog/refresh",{});
    toast(r.msg||"已开始重建海量库");
    setTimeout(async()=>{try{await loadStatus();await loadLibs();renderLibrary();}catch(e){}},4000);
  }catch(e){toast("重建失败","fail");}
}
function fmtTs(ts){if(!ts)return"尚未刷新";const d=new Date(ts*1000),p=n=>String(n).padStart(2,"0");
  return `${d.getFullYear()}-${p(d.getMonth()+1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;}
async function saveHotCfg(){
  const body={hot_library_enabled:$("hotEnabled").checked,
    hot_refresh_interval:Math.max(1,Math.min(24,parseInt($("hotInterval").value)||6))*3600};
  const r=await jpost("/v/api/ext/config",body);
  if(r.code===0){Object.assign(CFG,body);toast("热门设置已保存");await loadLibs();renderLibrary();}else toast(r.msg||"保存失败","fail");
}
async function saveCatCfg(){
  const body={catalog_library_enabled:$("catEnabled").checked,
    catalog_ethics_enabled:!!($("catEthics")&&$("catEthics").checked)};
  if($("standaloneTotal"))body.standalone_fixed_total=Math.max(0,Math.min(20000,parseInt($("standaloneTotal").value)||0));
  const r=await jpost("/v/api/ext/config",body);
  if(r.code===0){Object.assign(CFG,body);toast("海量四库设置已保存");await loadLibs();renderLibrary();}
  else toast(r.msg||"保存失败","fail");
}
async function saveT4Cfg(){
  const body={t4_library_enabled:$("t4Enabled").checked};
  const r=await jpost("/v/api/ext/config",body);
  if(r.code===0){Object.assign(CFG,body);toast("T4 选片设置已保存");await loadLibs();renderLibrary();}
  else toast(r.msg||"保存失败","fail");
}
async function refreshHot(){
  toast("开始刷新榜单…");
  const r=await jpost("/v/api/ext/hot/refresh",{});
  await loadStatus();await loadLibs();renderLibrary();
  toast(r.code===0?"榜单已刷新":(r.msg||"刷新失败"),r.code===0?"ok":"fail");
}

/* ---------- 片源质量 ---------- */
let _prioAll=false;
function renderQuality(){
  if(!STATUS)return;
  $("preferQ").checked=CFG.prefer_quality_source!==false;
  PRIO=STATUS.source_priority||{};
  const ov=CFG.source_priority||{};
  $("prioCount").textContent=Object.keys(ov).length+" 自定义";
  const q=($("prioFilter")?.value||"").trim().toLowerCase();
  const base=CFG.sources.filter(s=>!(s.runtime_unavailable||s.guard||s.guard_native||s.spider_src));
  const list=q?base.filter(s=>((s.name||"")+" "+s.id+(s.api||"")).toLowerCase().includes(q)):base;
  const CAP=12,shown=(_prioAll||q)?list:list.slice(0,CAP);
  const btn=$("prioShowAllBtn");
  if(btn){btn.style.display=(!q&&list.length>CAP)?"":"none";btn.textContent=_prioAll?"收起列表":("展开全部（"+(list.length-CAP)+"）");}
  const rows=shown.map(s=>{
    const eff=PRIO[s.id]||0,custom=ov[s.id];
    const w=Math.max(4,Math.min(100,(eff+20)));
    return '<tr data-id="'+s.id+'"><td><div style="font-weight:500">'+esc(s.name)+' '+(s.enabled?'':'<span class="muted sm">(停用)</span>')+'</div>'
      +'<div class="meta">'+esc(sourceSecretSummary(s))+'</div></td>'
      +'<td><input type="number" class="prio-input" min="-100" max="100" data-prio value="'+(custom!=null?custom:'')+'" placeholder="'+eff+'"/></td>'
      +'<td style="min-width:120px"><div class="prio-track"><div class="prio-bar" style="width:'+w+'%"></div></div>'
      +'<span class="muted sm">'+(custom!=null?("自定义 "+custom):("默认 "+eff))+'</span></td></tr>';
  }).join("");
  $("prioRows").innerHTML=rows||'<tr><td colspan="3" class="muted">暂无匹配的源</td></tr>';
  if(!q&&! _prioAll &&list.length>CAP)$("prioRows").innerHTML+='<tr><td colspan="3" class="muted sm" style="text-align:center">还有 '+(list.length-CAP)+' 个源未显示</td></tr>';
}
function togglePrioAll(){_prioAll=!_prioAll;renderQuality();}
function collectPriority(){
  const m=Object.assign({},CFG.source_priority||{});
  $$("[data-prio]").forEach(inp=>{
    const id=inp.closest("tr").dataset.id,v=inp.value.trim();
    if(v==="")delete m[id];else m[id]=parseInt(v)||0;});
  return m;
}
async function savePriority(){
  const r=await jpost("/v/api/ext/source/priority",{priority:collectPriority()});
  if(r.code===0){toast("权重已保存");await loadStatus();renderQuality();}else toast(r.msg||"保存失败","fail");
}
async function resetPriority(){
  const r=await jpost("/v/api/ext/source/priority",{priority:{}});
  if(r.code===0){toast("已恢复默认权重");await loadStatus();renderQuality();}else toast("失败","fail");
}
async function savePreferQ(){
  const r=await jpost("/v/api/ext/config",{prefer_quality_source:$("preferQ").checked});
  if(r.code===0){CFG.prefer_quality_source=$("preferQ").checked;toast("已保存");}else toast("失败","fail");
}


/* ---------- 资源站 ---------- */
function sourceSecretSummary(src){
  const states=[];
  if(typeof src.has_api==="boolean")states.push(src.has_api?"接口已配置":"接口未配置");
  if(src.has_ext)states.push("扩展参数已配置");
  return states.join(" · ")||"接口与密钥不回显";
}
let srcPage=1;
function srcKindOf(s){
  if(s.guard_native)return "guard-native";
  if(s.guard)return "guard";
  if(s.drpy||s.spider_src)return "drpy";
  if(s.pyspider)return "python";
  if(s.kind==="t4")return "t4";
  if(s.standalone)return "standalone";
  return "cms";
}
const SRC_KIND_LABEL={guard:"Guard","guard-native":"Guard 原生",drpy:"DRPY",python:"Python",t4:"T4",standalone:"媒体库"};
function srcOrigin(src){
  if(src.remote_drpy)return src.builtin?"内置 DRPY":"订阅导入 DRPY";
  if(src.builtin)return "内置源";
  if(src.guard_subscription)return src.guard_jar_name?("Guard 订阅 · "+src.guard_jar_name):"Guard 订阅";
  if(src.pyspider)return src.subscription_hint?"订阅导入 Python":"手动 Python";
  return "手动添加";
}
const CMS_KINDS=["cms","standalone"];
function isCmsSource(s){return CMS_KINDS.indexOf(srcKindOf(s))>=0;}
function srcFiltered(){
  const all=(CFG.sources||[]).filter(isCmsSource);
  const q=($("srcFilter")?.value||"").trim().toLowerCase();
  const st=$("srcStatus")?.value||"all";
  const kind=$("srcKind")?.value||"all";
  return all.filter(s=>{
    if(st==="on"&&!s.enabled)return false;
    if(st==="off"&&s.enabled)return false;
    if(kind!=="all"&&srcKindOf(s)!==kind)return false;
    if(q){const hay=((s.name||"")+" "+s.id+" "+(s.api||"")).toLowerCase();if(!hay.includes(q))return false;}
    return true;
  });
}
function srcPageSize(){const v=parseInt($("srcPageSize")?.value||"20",10);return isNaN(v)?20:v;}
function srcPageRows(){
  const filtered=srcFiltered(),size=srcPageSize();
  const pages=size>0?Math.max(1,Math.ceil(filtered.length/size)):1;
  if(srcPage>pages)srcPage=pages;if(srcPage<1)srcPage=1;
  const view=size>0?filtered.slice((srcPage-1)*size,srcPage*size):filtered;
  return {filtered,size,pages,view};
}
function renderSources(){
  if(!CFG)return;
  const all=(CFG.sources||[]).filter(isCmsSource);
  const {filtered,size,pages,view}=srcPageRows();
  $("srcCount").textContent=all.filter(x=>x.enabled).length+"/"+all.length+" 启用";
  const fc=$("srcFiltered");if(fc)fc.textContent=filtered.length===all.length?("共 "+all.length+" 个"):("筛选命中 "+filtered.length+" / "+all.length+" 个");
  const pager=$("srcPager");
  if(pager){
    if(size>0&&filtered.length>size){
      pager.innerHTML='<button class="small ghost" onclick="srcGo(-1)" '+(srcPage<=1?"disabled":"")+'>上一页</button>'
        +'<span>第 '+srcPage+' / '+pages+' 页 · 共 '+filtered.length+' 个</span>'
        +'<button class="small ghost" onclick="srcGo(1)" '+(srcPage>=pages?"disabled":"")+'>下一页</button>';
    }else pager.innerHTML='<span>共 '+filtered.length+' 个站点</span>';
  }
  if(!view.length){$("srcRows").innerHTML='<tr><td colspan="7" class="muted" style="text-align:center;padding:28px">没有匹配的 CMS 源，试试调整搜索或筛选'+SRC_ENGINE_HINT+'。</td></tr>';return;}
  $("srcRows").innerHTML=view.map(src=>{
    let extraCell="",extraTag="";
    const unavailable=srcUnavailableReason(src);
    if(unavailable)extraTag='<span class="tag off" title="'+esc(unavailable)+'">'+(src.guard_native?'Guard 原生不可用':'安卓源不可用')+'</span>'+extraTag;
    const kind=srcKindOf(src),kindTag=SRC_KIND_LABEL[kind]?'<span class="tag">'+SRC_KIND_LABEL[kind]+'</span>':"";
    return '<tr data-id="'+src.id+'" class="'+(unavailable?"android-dep":"")+'">'
      +'<td><input type="checkbox" class="en" '+(src.enabled?"checked":"")+' '+(unavailable?"disabled":"")+' style="accent-color:var(--accent);width:16px;height:16px"/></td>'
      +'<td><div class="src-opts">'
      +'<label title="把该资源站单独生成一张媒体库卡片" style="display:inline-flex;align-items:center;gap:2px;font-size:11px;cursor:pointer">'
      +'<input type="checkbox" class="sa" '+(src.standalone?"checked":"")+' '+((src.enabled&&!(FEAT_DDUO&&src.xsrc))?"":"disabled")+' style="width:15px;height:15px;accent-color:var(--accent)"/>库</label>'
      +'<label title="非过滤：独立库内不按标题/备注过滤解说/预告/花絮" style="display:inline-flex;align-items:center;gap:2px;font-size:11px;cursor:pointer;margin-left:4px">'
      +'<input type="checkbox" class="lf" '+(src.loose_filter?"checked":"")+' '+((src.enabled&&src.standalone&&!(FEAT_DDUO&&src.xsrc))?"":"disabled")+' style="width:15px;height:15px;accent-color:var(--warn)"/>非过滤</label>'
      +extraCell+'</div></td>'
      +'<td><details class="src-detail">'
      +'<summary>'+esc(src.name)+extraTag+kindTag+(src.builtin?'':'<span class="tag amber">自定义</span>')+(src.standalone&&kind!=="standalone"?'<span class="tag">媒体库</span>':'')+'</summary>'
      +'<div class="src-detail-body">'
      +'<div class="meta">'+esc(sourceSecretSummary(src))+'</div>'
      +'<div class="hint sm" style="margin:4px 0 0">来源：'+esc(srcOrigin(src))+(src.subscription_hint?' · '+esc(src.subscription_hint):"")+(src.shape?' · 规则形态 '+esc(src.shape):"")+'</div>'
      +'<div class="hint sm" style="margin:4px 0 0">源 ID：'+esc(src.id)+' · '+(unavailable?("已停用 · "+unavailable):(src.enabled?"已启用":"已停用"))+(src.standalone?" · 独立媒体库":"")+'</div>'
      +'</div></details></td>'
      +'<td class="st wait" data-st>'+(unavailable?"不可用":"未测")+'</td>'
      +'<td><button class="small" data-test '+(unavailable?"disabled":"")+'>测试</button>'
      +(src.guard_native?' <button class="small ghost" data-login title="登录该资源站并保存 Cookie" '+(unavailable?"disabled":"")+'>登录</button>':'')
      +'</td>'
      +'<td><button class="small ghost" data-edit title="编辑名称/订阅链接">'+icon("edit")+'</button></td>'
      +'<td><button class="del" data-del title="删除">'+icon("trash")+'</button></td>'
      +'</tr>';
  }).join("");
  $$("#srcRows tr[data-id]").forEach(tr=>{
    const id=tr.dataset.id;
    tr.querySelector(".en").addEventListener("change",()=>toggleEnable(id,tr.querySelector(".en").checked));
    const sa=tr.querySelector(".sa");sa.addEventListener("change",()=>toggleStandalone(id,sa.checked));
    const lf=tr.querySelector(".lf");if(lf)lf.addEventListener("change",()=>toggleLoose(id,lf.checked));
    tr.querySelector("[data-test]").addEventListener("click",()=>testOne(id,tr));
    const lg=tr.querySelector("[data-login]");if(lg)lg.addEventListener("click",()=>openGuardLogin(id));
    tr.querySelector("[data-edit]").addEventListener("click",()=>openSrcEdit(id));
    tr.querySelector("[data-del]").addEventListener("click",()=>delSource(id,srcName(id)));
  });
}
function srcGo(d){srcPage+=d;renderSources();}
var SRC_ENGINE_HINT="";

async function bulkEnable(on){
  const all=CFG.sources||[];
  const {view}=srcPageRows();
  const ids=new Set(view.filter(s=>!on||!srcUnavailableReason(s)).map(s=>s.id));
  if(!ids.size){toast("当前页没有可操作的资源站");return;}
  const sources=all.map(s=>({id:s.id,enabled:ids.has(s.id)?on:s.enabled}));
  const r=await jpost("/v/api/ext/config",{sources});
  if(r.code===0){all.forEach(s=>{if(ids.has(s.id))s.enabled=on;});toast(on?("已启用本页 "+ids.size+" 个"):("已停用本页 "+ids.size+" 个"));renderSources();}
  else toast(r.msg||"批量操作失败","fail");
}
async function refreshSources(){
  await loadStatus();
  renderSources();renderQuality();
  try{renderEngineSources();renderEngineStatus();renderT4Hint();}catch(e){}
}
function toggleBox(id,bar){const el=$(id);if(!el)return;el.classList.toggle("collapsed");if(bar)bar.classList.toggle("collapsed");}
function openSrcEdit(id){
  const s=CFG.sources.find(x=>x.id===id);if(!s)return;
  $("seId").value=id;$("seName").value=s.name||"";$("seApi").value="";
  const apiInp=$("seApi"),hint=$("seHint"),isGuard=!!(s.guard||s.guard_native);
  apiInp.disabled=isGuard||!!s.builtin;
  apiInp.placeholder=s.has_api?"接口已配置；留空保持，输入新地址以替换":"输入新接口地址";
  hint.textContent=isGuard?"该源仅可改显示名称；接口与密钥状态见源列表，秘密不回显。"
    :(s.builtin?"内置源仅可改显示名称；更换接口请删除后以自定义源重新添加。"
    :"自定义源可改名称与接口地址；留空保持原接口，输入新地址才会替换。改地址后源 ID 会重建，搜索缓存自动清空。");
  $("srcEditMask").classList.add("show");setTimeout(()=>$("seName").focus(),50);
}
function closeSrcEdit(){$("srcEditMask").classList.remove("show");}
function renderT4Hint(){
  const el=$("t4Hint");if(!el)return;
  const list=((CFG&&CFG.sources)||[]).filter(s=>srcKindOf(s)==="t4");
  const on=list.filter(s=>s.enabled).length;
  if(!list.length){
    el.innerHTML='还没有 T4 源。T4 是 CatVod 协议（type=4）站点，可在订阅导入时自动识别，'
      +'也可以点「新增 T4 源」单独添加接口地址与 ext。';
  }else el.textContent='已登记 '+list.length+' 个 T4 源，其中 '+on+' 个启用；禁用的源不会出现在「T4 选片」里。';
}
function openT4Edit(id){
  if(!CFG)return;
  const s=id?(CFG.sources||[]).find(x=>x.id===id):null;
  if(id&&!s)return;
  $("t4EditId").value=id||"";
  $("t4EditTitle").textContent=id?"编辑 T4 源":"新增 T4 源";
  $("t4EditName").value=s?(s.name||""):"";
  $("t4EditApi").value=s?(s.api||""):"";
  $("t4EditExt").value=(s&&s.ext)?String(s.ext):"";
  $("t4EditSearch").checked=s?!!s.searchable:true;
  $("t4EditMethod").value=(s&&String(s.method||"").toUpperCase()==="POST")?"POST":"GET";
  $("t4EditEnabled").checked=s?!!s.enabled:true;
  $("t4EditEnabled").disabled=!!s;
  $("t4EditHint").textContent=id
    ?"改接口或 ext 会按哈希重建源 ID，已打开的 T4 选片节点需要退出重进才会刷新。"
    :"订阅里 type=4 的站点会自动登记到引擎列表；这里用于单独添加。ext 一般可留空。";
  $("t4EditMask").classList.add("show");setTimeout(()=>$("t4EditName").focus(),50);
}
function closeT4Edit(){const m=$("t4EditMask");if(m)m.classList.remove("show");}
async function saveT4Edit(){
  if(!CFG)return;
  const id=$("t4EditId").value;
  const name=$("t4EditName").value.trim();
  const api=$("t4EditApi").value.trim();
  if(!api){toast("请填写 T4 接口地址","fail");return;}
  const body={name,api,ext:$("t4EditExt").value.trim(),
    searchable:$("t4EditSearch").checked,method:$("t4EditMethod").value};
  if(id)body.id=id;else{body.kind="t4";body.enabled=$("t4EditEnabled").checked;}
  const r=await jpost(id?"/v/api/ext/source/update":"/v/api/ext/source/add",body);
  if(r.code===0){
    toast(id?"已保存 T4 源":"已添加 T4 源");
    closeT4Edit();await refreshSources();
  }else toast(r.msg||"保存失败","fail");
}
document.addEventListener("keydown",e=>{
  if(e.key==="Escape"){const m=$("srcEditMask");if(m)m.classList.remove("show");const t4=$("t4EditMask");if(t4)t4.classList.remove("show");const g=$("gnLoginMask");if(g)g.classList.remove("show");return;}
  const g=$("gnLoginMask");if(!g||!g.classList.contains("show")||!GN_LOGIN.session)return;
  const tag=(e.target.tagName||"").toLowerCase();
  if(tag==="input"||tag==="textarea"||tag==="select"||tag==="button"||tag==="a"||e.target.isContentEditable)return;
  if(e.ctrlKey||e.metaKey||e.altKey)return;
  const t=$("gnLoginText");if(!t)return;
  if(e.key==="Enter"){e.preventDefault();gnLoginType();return;}
  if(e.key==="Backspace"){e.preventDefault();t.value=t.value.slice(0,-1);t.focus();return;}
  if(e.key.length===1){e.preventDefault();t.value+=e.key;t.focus();}
});
async function saveSrcEdit(){
  const id=$("seId").value,name=$("seName").value.trim(),api=$("seApi").value.trim();
  const s=CFG.sources.find(x=>x.id===id);if(!s)return;
  if(!name){toast("名称不能为空","fail");return;}
  if(!api&&!s.has_api){toast("新自定义源必须填写接口地址；已有源留空表示保持","fail");return;}
  const body={id,name};if(api&&!s.builtin&&!s.guard&&!s.guard_native)body.api=api;
  const r=await jpost("/v/api/ext/source/update",body);
  if(r.code===0){toast("已保存");closeSrcEdit();await loadStatus();renderSources();}
  else toast(r.msg||"保存失败","fail");
}
function srcName(id){const s=CFG.sources.find(x=>x.id===id);return s?s.name:id;}
async function toggleEnable(id,on){
  const target=CFG.sources.find(s=>s.id===id);
  const why=srcUnavailableReason(target);
  if(why){
    toast(why+"，该源不能启用","fail");renderSources();return;
  }
  const sources=CFG.sources.map(s=>({id:s.id,enabled:s.id===id?on:s.enabled}));
  const r=await jpost("/v/api/ext/config",{sources});
  if(r.code===0){CFG.sources.find(x=>x.id===id).enabled=on;
    $("srcCount").textContent=CFG.sources.filter(x=>x.enabled).length+"/"+CFG.sources.length+" 启用";toast(on?"已启用":"已停用");}
  else toast(r.msg||"保存失败","fail");
}
async function toggleStandalone(id,on){
  const r=await jpost("/v/api/ext/source/standalone",{id,standalone:on});
  if(r.code===0){const s=CFG.sources.find(x=>x.id===id);if(s){s.standalone=on;if(!on){s.loose_filter=false;s.adult=false;}}
    renderSources();toast(on?"已生成独立媒体库（后台建库中）":"已取消独立媒体库");}
  else{toast(r.msg||"操作失败","fail");renderSources();}
}
async function toggleLoose(id,on){
  const r=await jpost("/v/api/ext/source/loose-filter",{id,loose_filter:on});
  if(r.code===0){const s=CFG.sources.find(x=>x.id===id);if(s)s.loose_filter=on;renderSources();toast(on?"已开启非过滤":"已恢复严格过滤");}
  else{toast(r.msg||"操作失败","fail");renderSources();}
}
function setSt(tr,html,cls){const el=tr.querySelector("[data-st]");el.className="st "+cls;el.innerHTML=html;}
function srcUnavailableReason(src){
  const target=src;
  if(!target)return "";
  if(target.guard_native)return target.runtime_unavailable?(target.runtime_reason||"Guard 原生不可用"):"";
  if(target.runtime_unavailable||target.guard||target.spider_src)return target.runtime_reason||"主线已移除安卓运行时";
  return "";
}
function isAndroidSourceUi(s){return !!(s&&!s.guard_native&&(s.runtime_unavailable||s.guard||s.spider_src));}
async function testOne(id,tr){
  const src=CFG.sources.find(s=>s.id===id);
  const why=srcUnavailableReason(src);
  if(why){setSt(tr,"不可用","bad");tr.querySelector("[data-test]").disabled=true;return;}
  setSt(tr,"测试中…","wait");tr.querySelector("[data-test]").disabled=true;
  try{const r=await jpost("/v/api/ext/source/test",{id});const d=r.data;
    if(d.ok)setSt(tr,`✓ ${d.elapsed_ms}ms · ${d.count}条${d.direct?(' · '+d.direct+'直链'):''}`,"ok");
    else setSt(tr,"✕ "+(d.error||"失败")+(d.elapsed_ms?(" · "+d.elapsed_ms+"ms"):""),"bad");
  }catch(e){setSt(tr,"✕ "+e,"bad");}
  tr.querySelector("[data-test]").disabled=!!srcUnavailableReason(src);
}
async function testAll(){
  srcPage=1;renderSources();
  toast("正在按源类型测速…");
  $$("#srcRows [data-st]").forEach(el=>{el.className="st wait";el.textContent="等待分派…";});
  try{
    const r=await jpost("/v/api/ext/source/test-all",{});
    if(r.code!==0){toast(r.msg||"测速失败","fail");return;}
    (r.data||[]).forEach(d=>{const tr=$("srcRows").querySelector(`tr[data-id="${d.id}"]`);if(!tr)return;
      if(d.skipped)setSt(tr,esc(d.error||"请使用专用探活"),"wait");
      else if(d.ok)setSt(tr,`✓ ${d.elapsed_ms}ms · ${d.count}条${d.direct?(' · '+d.direct+'直链'):''}`,"ok");
      else setSt(tr,"✕ "+(d.error||"失败"),"bad");});
    toast("测速完成（扩展源已标注专用入口）");
  }catch(e){toast("测速失败："+e,"fail");}
}
let SRC_PROBE_TIMER=null,SRC_DEAD=[];
function updateSrcCleanBtn(){
  const btn=$("srcCleanBtn");if(!btn)return;
  btn.disabled=!SRC_DEAD.length;
  btn.textContent="清除失效"+(SRC_DEAD.length?" ("+SRC_DEAD.length+")":"");
}
async function sourceProbeStart(){
  try{
    SRC_DEAD=[];updateSrcCleanBtn();
    const r=await jpost("/v/api/ext/source/probe/start",{concurrency:4});
    if(r.code!==0){toast(r.msg||"启动检测失败","fail");return;}
    $("srcProbeCancelBtn").style.display="";$("srcProbeProgress").style.display="";
    if(SRC_PROBE_TIMER)clearInterval(SRC_PROBE_TIMER);
    SRC_PROBE_TIMER=setInterval(sourceProbePoll,700);await sourceProbePoll();
  }catch(e){toast("启动检测失败："+e.message,"fail");}
}
async function sourceProbePoll(){
  try{
    const r=await jget("/v/api/ext/source/probe/status"),d=r.data||{};
    $("srcProbeProgress").textContent=`检测 ${d.done||0}/${d.total||0} · 可用 ${d.alive_count||0} · ${d.running?"进行中":"已结束"}`;
    (d.results||[]).forEach(x=>{
      const tr=$("srcRows").querySelector(`tr[data-id="${x.id}"]`);if(!tr)return;
      if(x.alive)setSt(tr,`✓ ${x.elapsed_ms||0}ms · ${x.count||0}条 · ${x.hit||"命中"}`,"ok");
      else setSt(tr,"✕ "+(x.error||"失效"),"bad");
    });
    if(!d.running){
      if(SRC_PROBE_TIMER){clearInterval(SRC_PROBE_TIMER);SRC_PROBE_TIMER=null;}
      $("srcProbeCancelBtn").style.display="none";
      SRC_DEAD=(d.results||[]).filter(x=>!x.alive).map(x=>({id:x.id,name:x.name}));
      updateSrcCleanBtn();
      if(SRC_DEAD.length)$("srcProbeProgress").textContent+=` · 失效 ${SRC_DEAD.length} 个，可批量清除`;
    }
  }catch(e){/* 单次轮询失败下轮再试，不清空已保留结果 */}
}
async function sourceProbeCancel(){
  await jpost("/v/api/ext/source/probe/cancel",{});
  if(SRC_PROBE_TIMER){clearInterval(SRC_PROBE_TIMER);SRC_PROBE_TIMER=null;}
  $("srcProbeCancelBtn").style.display="none";
  $("srcProbeProgress").textContent="检测已中止，已完成结果保留";
}
async function cleanDeadSources(){
  if(!SRC_DEAD.length)return;
  const names=SRC_DEAD.map(x=>x.name||x.id).slice(0,8).join("、");
  if(!await uiConfirm({title:"确认删除",body:"清除 "+SRC_DEAD.length+" 个检测失效的 CMS 源？\n"+names+(SRC_DEAD.length>8?" 等":"")+"\n\n内置源删除后仅隐藏，可在「恢复内置源」找回。",danger:true}))return;
  const ids=SRC_DEAD.map(x=>x.id);
  const btn=$("srcCleanBtn");if(btn)btn.disabled=true;
  try{
    const r=await jpost("/v/api/ext/source/delete-dead",{ids});
    if(r.code!==0){toast(r.msg||"清除失败","fail");return;}
    const d=r.data||{};
    SRC_DEAD=[];updateSrcCleanBtn();
    $("srcProbeProgress").textContent="已清除 "+(d.removed||0)+" 个失效源"+(d.skipped&&d.skipped.length?(" · 跳过 "+d.skipped.length+" 个"):"");
    toast("已清除 "+(d.removed||0)+" 个失效源");
    await refreshSources();
  }catch(e){toast("清除失败："+e,"fail");}
  finally{updateSrcCleanBtn();}
}
/* ---------- 驱动（授权口令 + 远程拉取） ---------- */
const DRV_STORE_KEY="fnmedia-driver-token";
function _drvStoredToken(){try{return localStorage.getItem(DRV_STORE_KEY)||"";}catch(e){return "";}}
function _drvStoreToken(t){try{if(t)localStorage.setItem(DRV_STORE_KEY,t);else localStorage.removeItem(DRV_STORE_KEY);}catch(e){}}
let DRV_TOKEN=_drvStoredToken(),DRV_DATA={},DRV_EDIT="";
function _drvHeaders(extra){
  const h=Object.assign({},extra||{});
  if(DRV_TOKEN)h["X-Driver-Token"]=DRV_TOKEN;
  return h;
}
async function _drvPost(p,b){
  const r=await fetch(p,{method:"POST",headers:_drvHeaders({"Content-Type":"application/json"}),body:JSON.stringify(b||{})});
  let j=null;
  try{j=await r.json();}catch(e){throw new Error("HTTP "+r.status);}
  if(!r.ok||!j||j.code!==0)throw new Error((j&&j.msg)||("HTTP "+r.status));
  return (j&&j.data)||{};
}
async function _drvGet(p){
  const r=await fetch(p,{headers:_drvHeaders()});
  let j=null;
  try{j=await r.json();}catch(e){throw new Error("HTTP "+r.status);}
  if(!r.ok||!j||j.code!==0)throw new Error((j&&j.msg)||("HTTP "+r.status));
  return (j&&j.data)||{};
}
function _drvFmt(ts){return ts?new Date(ts*1000).toLocaleString():"—";}
function _drvSiteBtn(id,act,label,cls){
  return '<button class="small'+(cls?(" "+cls):"")+'" onclick="driverSiteAction(\''+esc(id)+'\',\''+act+'\')">'+label+'</button>';
}
function _drvRenderSites(rows){
  const box=$("driverSites");if(!box)return;
  rows=Array.isArray(rows)?rows:[];
  if(!rows.length){box.innerHTML='<div class="hint">暂无站点；启用驱动后会从配置包同步，也可以在下方直接添加。</div>';return;}
  let html='<table><thead><tr><th>站点</th><th>驱动</th><th>状态</th><th>媒体域白名单</th><th style="width:210px">操作</th></tr></thead><tbody>';
  rows.forEach(function(s){
    const on=s.enabled!==false;
    html+="<tr><td>"+esc(s.name||s.id)+'<div class="hint sm">'+esc(s.id)+"</div></td>"+
      "<td>"+esc(s.driver||"—")+"</td>"+
      "<td>"+(on?"启用":"停用")+(s.verified?" · 已验证":"")+"</td>"+
      '<td class="hint sm">'+esc((s.media_origin_suffixes||[]).join("、")||"—")+"</td>"+
      '<td><div class="row" style="gap:4px;flex-wrap:wrap">'+
        _drvSiteBtn(s.id,"verify","校验","ghost")+
        _drvSiteBtn(s.id,"toggle",on?"停用":"启用","ghost")+
        _drvSiteBtn(s.id,"edit","修改","ghost")+
        _drvSiteBtn(s.id,"remove","删除","ghost danger")+
      "</div></td></tr>";
  });
  html+="</tbody></table>";
  box.innerHTML=html;
}
function _drvRender(data){
  DRV_DATA=data||{};
  const sealed=data.sealed!==false,locked=data.locked!==false;
  const gate=$("driverGate"),panel=$("driverPanel"),row=$("driverUnlockRow");
  if(row)row.style.display=sealed?"":"none";
  const gp=$("driverGatePill");
  if(gp){gp.textContent=!sealed?"未配置":(locked?"未解锁":"已解锁");gp.className="pill "+((sealed&&!locked)?"on":"off");}
  if(!sealed&&$("driverGateMsg"))$("driverGateMsg").textContent="本版本未配置授权口令，驱动安装不可用。";
  if(locked){if(gate)gate.style.display="";if(panel)panel.style.display="none";return;}
  if(gate)gate.style.display="none";
  if(panel)panel.style.display="";
  if(typeof loadDriverCf==="function")loadDriverCf();
  // 地址不回显：状态接口也不再返回引擎/授权服务地址。
  if($("driverBundle"))$("driverBundle").value=data.bundle_url||"";
  if($("driverEngineToken"))$("driverEngineToken").value="";
  if($("driverTokenState"))$("driverTokenState").textContent=data.has_engine_token?"引擎管理令牌：已设置（留空保持不变）":"引擎管理令牌：未设置";
  if($("driverLicenseState")){
    $("driverLicenseState").textContent=data.has_license
      ?("授权服务：已内置并在本机直连"+(data.license_ok_at?("（最近校验 "+_drvFmt(data.license_ok_at)+"）"):"（尚未校验）"))
      :"授权服务：未内置";
  }
  const pill=$("driverPill");
  if(pill){pill.textContent=data.enabled?"已启用":"未启用";pill.className="pill "+(data.enabled?"on":"off");}
  if($("driverVersion"))$("driverVersion").textContent=data.version?("配置包 v"+data.version):"";
  if($("driverLastPull"))$("driverLastPull").textContent=data.last_pull_at?((data.last_pull_ok?"成功 · ":"失败 · ")+_drvFmt(data.last_pull_at)):"尚未拉取";
  if($("driverCounts"))$("driverCounts").textContent=(data.sites||[]).length+" 个站点 / "+(data.source_ids||[]).length+" 个已登记源";
  if($("driverError"))$("driverError").textContent=data.last_error||"—";
  _drvRenderSites(data.sites||[]);
}
async function loadDriverPage(){
  try{
    const qs=DRV_TOKEN?("?token="+encodeURIComponent(DRV_TOKEN)):"";
    const r=await jget("/v/api/ext/driver/status"+qs);
    const d=(r&&r.data)||{};
    if(DRV_TOKEN&&d.locked){
      DRV_TOKEN="";_drvStoreToken("");
      if($("driverGateMsg"))$("driverGateMsg").textContent="解锁状态已过期，请重新输入授权口令。";
    }
    _drvRender(d);
  }catch(e){
    if($("driverGateMsg"))$("driverGateMsg").textContent="读取驱动状态失败："+e.message;
  }
}
async function driverUnlock(){
  const pass=($("driverPass")&&$("driverPass").value)||"";
  if(!pass){toast("请输入授权口令","fail");return;}
  const btn=$("driverUnlockBtn");if(btn)btn.disabled=true;
  try{
    const d=await _drvPost("/v/api/ext/driver/unlock",{pass:pass});
    DRV_TOKEN=d.token||"";
    _drvStoreToken(DRV_TOKEN);
    if($("driverPass"))$("driverPass").value="";
    if($("driverGateMsg"))$("driverGateMsg").textContent="";
    _drvRender(d.status||{});
    toast("驱动管理已解锁");
  }catch(e){
    if($("driverGateMsg"))$("driverGateMsg").textContent=e.message;
    toast(e.message,"fail");
  }finally{if(btn)btn.disabled=false;}
}
async function driverLock(){
  const t=DRV_TOKEN;
  DRV_TOKEN="";_drvStoreToken("");
  try{if(t)await _drvPost("/v/api/ext/driver/lock",{});}catch(e){}
  if($("driverPass"))$("driverPass").value="";
  if($("driverGateMsg"))$("driverGateMsg").textContent="已锁定。下次进入需要重新输入授权口令。";
  await loadDriverPage();
  toast("已锁定");
}
async function driverSaveCfg(){
  try{
    const d=await _drvPost("/v/api/ext/driver/config",Object.assign({
      bundle_url:($("driverBundle")&&$("driverBundle").value.trim())||""},_drvEngineFields()));
    _drvRender((d&&d.status)||{});
    toast("配置已保存");
  }catch(e){toast(e.message,"fail");}
}
async function driverLicenseTest(){
  const btn=$("driverLicenseTestBtn");if(btn)btn.disabled=true;
  try{
    const d=await _drvPost("/v/api/ext/driver/license/test",Object.assign({},_drvEngineFields()));
    const h=(d&&d.health)||{};
    const txt="授权服务可用 · 版本 "+(h.version||"?")+" · 授权码 "+(h.codes!=null?h.codes:"?")+" 个"+
      (h.initialized===false?"（尚未设置管理员口令）":"");
    if($("driverLicenseState"))$("driverLicenseState").textContent=txt;
    toast("授权服务连接正常");
  }catch(e){
    if($("driverLicenseState"))$("driverLicenseState").textContent="连接失败："+e.message;
    toast(e.message,"fail");
  }finally{if(btn)btn.disabled=false;}
}

function _drvCfRender(cf){
  cf=cf||{};
  const on=!!cf.enabled;
  const pill=$("driverCfPill");
  if(pill){pill.textContent=on?"已启用":"未配置";pill.className="pill "+(on?"on":"off");}
  if($("driverCfSolver"))$("driverCfSolver").value=cf.solver||"";
  if($("driverCfProxy"))$("driverCfProxy").value=cf.proxy||"";
  if($("driverCfState")){
    if(!on)$("driverCfState").textContent="未配置求解器：Cloudflare 挑战页面仍会快速失败";
    else{
      const src={settings:"页面配置",env:"环境变量",default:"默认地址"}[cf.solver_source]||(cf.solver_source||"");
      $("driverCfState").textContent="求解器已接入（"+src+"）"+(cf.proxy?(" · 解挑战走代理 "+cf.proxy):" · 直连");
    }
  }
  if($("driverCfFile"))$("driverCfFile").textContent=cf.settings_file?("配置保存在引擎侧："+cf.settings_file):"";
}
async function loadDriverCf(){
  try{_drvCfRender(await _drvGet("/v/api/ext/driver/cf"));}
  catch(e){if($("driverCfState"))$("driverCfState").textContent="读取求解器状态失败："+e.message;}
}
async function driverCfSave(){
  const btn=$("driverCfSaveBtn");if(btn)btn.disabled=true;
  try{
    const d=await _drvPost("/v/api/ext/driver/cf",{
      solver:($("driverCfSolver")&&$("driverCfSolver").value.trim())||"",
      proxy:($("driverCfProxy")&&$("driverCfProxy").value.trim())||""});
    _drvCfRender(d);
    toast(d&&d.enabled?"求解器已接入":"求解器已关闭");
  }catch(e){toast(e.message,"fail");}
  finally{if(btn)btn.disabled=false;}
}
async function driverCfClear(){
  const btn=$("driverCfClearBtn");if(btn)btn.disabled=true;
  try{
    const d=await _drvPost("/v/api/ext/driver/cf",{clear:true});
    _drvCfRender(d);
    toast("已关闭 Cloudflare 兜底");
  }catch(e){toast(e.message,"fail");}
  finally{if(btn)btn.disabled=false;}
}
async function driverCfTest(){
  const btn=$("driverCfTestBtn");if(btn)btn.disabled=true;
  if($("driverCfState"))$("driverCfState").textContent="正在解挑战（首次可能要 1-2 分钟）…";
  try{
    const url=($("driverCfTestUrl")&&$("driverCfTestUrl").value.trim())||"";
    const d=await _drvPost("/v/api/ext/driver/cf/test",url?{url:url}:{});
    const txt="解挑战成功 · "+(((d&&d.ms)||0)/1000).toFixed(1)+"s · "+Math.round(((d&&d.bytes)||0)/1024)+"KB"+((d&&d.title)?(" · "+d.title):"");
    if($("driverCfState"))$("driverCfState").textContent=txt;
    toast("求解器可用");
  }catch(e){
    if($("driverCfState"))$("driverCfState").textContent="解挑战失败："+e.message;
    toast(e.message,"fail");
  }finally{if(btn)btn.disabled=false;}
}
async function driverEnable(){
  const btn=$("driverEnableBtn");if(btn)btn.disabled=true;
  try{
    const d=await _drvPost("/v/api/ext/driver/enable",Object.assign({
      bundle_url:($("driverBundle")&&$("driverBundle").value.trim())||""},_drvEngineFields()));
    const warn=((d&&d.warnings)||[]).join("；");
    if($("driverMsg"))$("driverMsg").textContent="已启用："+((d&&d.sites)||[]).length+" 个站点，登记 "+(d&&d.registered||0)+" 个片源"+(warn?("；"+warn):"");
    toast("驱动已启用并拉取配置");
    await loadDriverPage();
    try{if(typeof refreshSources==="function")await refreshSources();}catch(e){}
  }catch(e){
    if($("driverMsg"))$("driverMsg").textContent="启用失败："+e.message;
    toast(e.message,"fail");
  }finally{if(btn)btn.disabled=false;}
}
async function driverPull(){
  const btn=$("driverPullBtn");if(btn)btn.disabled=true;
  try{
    const d=await _drvPost("/v/api/ext/driver/pull",{});
    const warn=((d&&d.warnings)||[]).join("；");
    if($("driverMsg"))$("driverMsg").textContent="已拉取配置包："+((d&&d.sites)||[]).length+" 个站点，登记 "+(d&&d.registered||0)+" 个片源"+(warn?("；"+warn):"");
    toast("已拉取配置包");
    await loadDriverPage();
  }catch(e){
    if($("driverMsg"))$("driverMsg").textContent="拉取失败："+e.message;
    toast(e.message,"fail");
  }finally{if(btn)btn.disabled=false;}
}
async function driverDisable(){
  if(!await uiConfirm({title:"停用驱动",body:"停用只会把本驱动登记的片源设为停用，站点配置与授权口令校验都会保留，之后可以重新启用。"}))return;
  const btn=$("driverDisableBtn");if(btn)btn.disabled=true;
  try{
    const d=await _drvPost("/v/api/ext/driver/disable",{});
    if($("driverMsg"))$("driverMsg").textContent="已停用，停用片源 "+(d&&d.disabled||0)+" 个";
    toast("驱动已停用");
    await loadDriverPage();
    try{if(typeof refreshSources==="function")await refreshSources();}catch(e){}
  }catch(e){toast(e.message,"fail");}
  finally{if(btn)btn.disabled=false;}
}
function _drvEngineFields(){
  // 引擎地址与授权服务地址已内置，前端不再提交；这里只带可选的管理令牌。
  const out={};
  const tok=(($("driverEngineToken")||{}).value||"").trim();
  if(tok)out.engine_token=tok;
  return out;
}
function _drvSiteRow(id){
  const rows=(DRV_DATA&&DRV_DATA.sites)||[];
  for(let i=0;i<rows.length;i++){if(rows[i]&&rows[i].id===id)return rows[i];}
  return {};
}
async function _drvAfterSiteChange(msg){
  if($("driverEngineToken"))$("driverEngineToken").value="";
  if($("driverAddMsg"))$("driverAddMsg").textContent=msg;
  toast(msg);
  await loadDriverPage();
  try{if(typeof refreshSources==="function")await refreshSources();}catch(e){}
}
/* ---------- 解析/校验过程可视化 ---------- */
const DRV_DETECT_STAGES=["解析站点地址","抓取首页","发现接口候选","苹果CMS 接口","黄果 dx150 握手","网页结构解析","取流与清单","完成"];
const DRV_VERIFY_STAGES=["读取站点驱动","分类列表","首页条目","详情分集","播放取流","清单与媒体域"];
let DRV_STEP_TICK=null,DRV_STEP_T0=0;
function _drvStepsStop(){
  if(DRV_STEP_TICK){clearInterval(DRV_STEP_TICK);DRV_STEP_TICK=null;}
}
function _drvStepsRender(title,steps,pending,boxId){
  boxId=boxId||"driverSteps";
  const box=$(boxId);if(!box)return;
  steps=Array.isArray(steps)?steps:[];
  let okN=0,failN=0;
  const rows=[];
  steps.forEach(function(s,i){
    s=s||{};
    const wait=!!pending||s.wait===true;
    const ok=s.ok===true;
    if(!wait){if(ok)okN++;else failN++;}
    const ms=(s.ms!=null&&!wait)?(Math.max(1,Math.round(s.ms))+"ms"):"";
    rows.push('<div class="drv-step '+(wait?"wait":(ok?"ok":"fail"))+'"><span class="drv-ic">'+(wait?"":(ok?"✓":"✗"))+
      '</span><span class="drv-name">'+esc(String(s.name||s.step||("步骤 "+(i+1))))+
      (s.detail?'<div class="drv-detail">'+esc(String(s.detail))+'</div>':'')+'</span><span class="drv-ms">'+ms+'</span></div>');
  });
  let html='<div class="drv-card"><div class="drv-head"><span>'+esc(title)+'</span><span class="drv-badge">'+
    (pending?"进行中…":(okN+"/"+steps.length))+'</span></div>'+rows.join("");
  if(!pending)html+='<div class="hint sm" style="margin-top:6px">'+okN+' 步成功'+(failN?("，"+failN+" 步失败"):"")+'</div>';
  html+='</div>';
  box.innerHTML=html;box.style.display="block";
  if(pending){
    DRV_STEP_T0=Date.now();
    _drvStepsStop();
    DRV_STEP_TICK=setInterval(function(){
      const b=document.querySelector("#"+boxId+" .drv-badge");
      if(b)b.textContent="进行中… "+((Date.now()-DRV_STEP_T0)/1000).toFixed(1)+"s";
    },100);
  }else{_drvStepsStop();}
  return {ok:okN,fail:failN};
}
function _drvStepsSkeleton(title,stages,boxId){
  _drvStepsRender(title,(stages||[]).map(function(n){return {name:n,wait:true};}),true,boxId);
}
function _drvVerifyLines(v){
  const out=[];
  if(!v)return out;
  const s=v.sample||{};
  if(s.title)out.push("示例影片："+s.title);
  if(s.episodes)out.push("示例集数："+s.episodes);
  if(s.kind)out.push("播放类型："+(s.kind==="hls"?"HLS 清单":"直链"));
  const m=s.manifest||{};
  if(m&&m.lines)out.push("播放清单："+m.lines+" 行 / "+(m.segments||0)+" 个分片 / "+((m.hosts||[]).length)+" 个主机");
  if((v.policy_suffixes||[]).length)out.push("媒体域白名单："+v.policy_suffixes.join("、"));
  return out;
}
async function driverParseSite(){
  const url=(($("driverAddUrl")||{}).value||"").trim();
  const name=(($("driverAddName")||{}).value||"").trim();
  const id=(($("driverAddId")||{}).value||"").trim();
  const kw=(($("driverAddKeyword")||{}).value||"").trim();
  const lua=(($("driverAddLua")||{}).value||"");
  if(!url&&!lua.trim()){toast("请输入影视网站地址，或粘贴 lua 爬虫代码","fail");return;}
  const luaMode=!!lua.trim();
  if($("driverParsePill")){$("driverParsePill").textContent="解析中";$("driverParsePill").className="pill off";}
  if($("driverAddMsg"))$("driverAddMsg").textContent=luaMode?"正在接入 lua 爬虫：上传代码 → 引擎落盘 → 校验列表 / 详情 / 播放清单，首次可能 1-3 分钟，请勿关闭页面…":"正在解析站点：探测结构 → 识别类型 → 接入或生成规则 → 自测，首次可能 1-3 分钟，请勿关闭页面…";
  _drvStepsSkeleton("解析并接入：探测站点结构 → 识别类型 → 接入或生成规则 → 自测",DRV_DETECT_STAGES);
  const btn=$("driverParseBtn");if(btn)btn.disabled=true;
  try{
    // lua 代码单独走引擎 /admin/lua/add，url 只当站点地址提示（可空）。
    const body=Object.assign({url:url,name:name,id:id,keyword:kw,lua:lua},_drvEngineFields());
    // 解析在服务端后台跑：网关单请求约 60 秒就 504，这里只等任务号再轮询。
    const start=await _drvPost("/v/api/ext/driver/site/auto",body);
    const job=(start&&start.job)||"";
    if(!job)throw new Error("解析任务创建失败，请稍后重试");
    const begun=Date.now();
    let data=null;
    for(let i=0;i<300;i++){
      await new Promise(function(r){setTimeout(r,2000);});
      const st=await _drvGet("/v/api/ext/driver/site/auto/status?job="+encodeURIComponent(job));
      const cur=st||{};
      if(cur.pending){
        const sec=Math.max(1,Math.round((Date.now()-begun)/1000));
        if($("driverAddMsg"))$("driverAddMsg").textContent=luaMode?("正在接入 lua 爬虫（已 "+sec+" 秒）：引擎落盘并校验列表 / 详情 / 播放清单，首次可能 1-3 分钟，请勿关闭页面…"):("正在解析站点（已 "+sec+" 秒）：探测结构 → 识别类型 → 接入或生成规则 → 自测，首次可能 1-3 分钟，请勿关闭页面…");
        continue;
      }
      data=cur;
      break;
    }
    if(!data)throw new Error("解析超时，请稍后重试（服务端可能仍在执行，可查看站点列表）");
    const mode=String(data.mode||"");
    const ok=!!data.ok;
    const steps=Array.isArray(data.steps)?data.steps:[];
    const title=ok?(mode==="js"?"解析并接入：已生成解析规则":(mode==="lua"?"解析并接入：lua 爬虫已接入":"解析并接入：站点已接入")):"解析并接入失败";
    if(steps.length)_drvStepsRender(title,steps,false);
    else _drvStepsRender(title,[{name:ok?"已完成":"解析未完成",ok:ok,detail:String(data.error||"")}],false);
    if(!ok){
      if($("driverParsePill"))$("driverParsePill").textContent="未接入";
      if($("driverAddMsg"))$("driverAddMsg").textContent="解析失败："+(data.error||"未知原因");
      toast(data.error||"解析失败","fail");
      return;
    }
    if($("driverAddUrl"))$("driverAddUrl").value="";
    if($("driverAddName"))$("driverAddName").value="";
    if($("driverAddId"))$("driverAddId").value="";
    if($("driverAddLua"))$("driverAddLua").value="";
    const extra=[];
    if(mode==="js"){
      const probe=data.probe||{};
      if(data.script_size)extra.push("规则 "+data.script_size+" 字节");
      if(data.key)extra.push("规则编号 "+data.key);
      if(probe.home_classes)extra.push("首页分类 "+probe.home_classes+" 个");
      if(probe.search_count)extra.push("搜索命中 "+probe.search_count+" 条");
      if(data.play_hint)extra.push(data.play_hint);
    }else{
      Array.prototype.push.apply(extra,_drvVerifyLines(data.verify||{}));
    }
    if($("driverParsePill")){$("driverParsePill").textContent=(mode==="js"?"已生成规则":"已接入");$("driverParsePill").className="pill on";}
    const summary=(mode==="js"?"已生成解析规则并接入独立库":(mode==="lua"?"lua 爬虫已接入，已登记为源":"站点已接入，已登记为 CMS 源"))+(extra.length?("；"+extra.join("；")):"");
    await _drvAfterSiteChange(summary);
    try{if(typeof loadDrpyMgmt==="function")await loadDrpyMgmt();}catch(e){}
  }catch(e){
    if($("driverParsePill"))$("driverParsePill").textContent="未接入";
    _drvStepsRender("解析并接入失败",[{name:"解析未完成",ok:false,detail:e.message}],false);
    if($("driverAddMsg"))$("driverAddMsg").textContent="解析失败："+e.message;
    toast(e.message,"fail");
  }finally{if(btn)btn.disabled=false;}
}

async function driverSiteAction(id,act){
  if(act==="verify")return driverSiteVerify(id);
  if(act==="toggle")return driverSiteToggle(id);
  if(act==="edit")return driverSiteEdit(id);
  if(act==="remove")return driverSiteRemove(id);
}
async function driverSiteVerify(id){
  if($("driverMsg"))$("driverMsg").textContent="正在校验站点…";
  try{
    await _drvPost("/v/api/ext/driver/site/verify",Object.assign({id:id},_drvEngineFields()));
    await _drvAfterSiteChange("站点校验通过，白名单已刷新");
  }catch(e){
    if($("driverMsg"))$("driverMsg").textContent="校验失败："+e.message;
    toast(e.message,"fail");
    await loadDriverPage();
  }
}
async function driverSiteToggle(id){
  const s=_drvSiteRow(id),on=s.enabled!==false;
  try{
    await _drvPost("/v/api/ext/driver/site/update",Object.assign({id:id,enabled:!on},_drvEngineFields()));
    await _drvAfterSiteChange(on?"站点已停用，对应片源已停用":"站点已启用，对应片源已恢复");
  }catch(e){toast(e.message,"fail");}
}
function driverSiteEdit(id){
  const s=_drvSiteRow(id);DRV_EDIT=id;
  if($("driverEditName"))$("driverEditName").value=s.name||"";
  if($("driverEditUrl"))$("driverEditUrl").value="";
  if($("driverEditWho"))$("driverEditWho").textContent="正在修改："+(s.name||id);
  if($("driverEditRow"))$("driverEditRow").style.display="grid";
}
function driverSiteCancelEdit(){
  DRV_EDIT="";
  if($("driverEditRow"))$("driverEditRow").style.display="none";
}
async function driverSiteSaveEdit(){
  if(!DRV_EDIT)return;
  const name=(($("driverEditName")||{}).value||"").trim();
  const url=(($("driverEditUrl")||{}).value||"").trim();
  try{
    const body=Object.assign({id:DRV_EDIT,name:name,url:url,verify:true},_drvEngineFields());
    await _drvPost("/v/api/ext/driver/site/update",body);
    driverSiteCancelEdit();
    await _drvAfterSiteChange(url?"站点已更新并重新校验":"站点信息已更新");
  }catch(e){toast("更新失败："+e.message,"fail");}
}
async function driverSiteRemove(id){
  const s=_drvSiteRow(id),name=s.name||id;
  if(!await uiConfirm({title:"删除站点",body:"从引擎删除站点「"+name+"」？\n\n该站点的解析配置会被移除，它登记的 CMS 源也会从片源列表删除，正在使用该源的历史播放记录会保留。",danger:true}))return;
  try{
    await _drvPost("/v/api/ext/driver/site/remove",Object.assign({id:id},_drvEngineFields()));
    await _drvAfterSiteChange("站点已删除，对应片源已移除");
  }catch(e){toast(e.message,"fail");}
}

/* ============ 懂片帝独立模块 ============ */
let DP_STATUS = null;
function _dpFmt(n){return Number(n||0).toLocaleString();}
function _dpQuotaText(q){
  const remain=Number(q.remaining_tokens||0), limit=Number(q.limit_tokens||0);
  const used=Number(q.used_tokens||0), reserved=Number(q.reserved_tokens||0);
  return _dpFmt(remain)+" / "+_dpFmt(limit)+" 剩余（已用 "+_dpFmt(used)+(reserved?("，预留 "+_dpFmt(reserved)):"")+"）";
}
function _dpTimeText(value){
  if(!value)return "—";
  const d=new Date(value);
  return isNaN(d.getTime())?String(value):d.toLocaleString();
}
function dpRender(){
  const d=DP_STATUS||{}, src=d.source||{}, auth=d.auth||{}, q=auth.quota||{};
  const srcPill=$("dpLibPill"), libBtn=$("dpLibBtn"), libMsg=$("dpLibMsg");
  src.standalone = !!src.standalone;
  if(srcPill){
    srcPill.textContent=src.standalone?"已显示":"未显示";
    srcPill.className="pill "+(src.standalone?"on":"off");
  }
  if(libBtn){
    libBtn.textContent=src.standalone?"从飞牛影视移除独立库":"在飞牛影视显示懂片帝独立库";
    libBtn.disabled=!src.id;
  }
  if(libMsg){
    libMsg.textContent=src.id?(src.enabled?"源 "+src.name+" 已启用":"源 "+src.name+" 已停用"):"未找到懂片帝源；请先在「驱动」页拉取并启用";
  }
  const pill=$("dpAuthPill"), identity=$("dpIdentity"), quota=$("dpQuota");
  const estimate=$("dpEstimate"), reset=$("dpReset"), authMsg=$("dpAuthMsg");
  const loginBox=$("dpLoginBox"), logoutRow=$("dpLogoutRow");
  const engineOk=!!d.engine_ok, authOk=!!(auth&&auth.ok);
  if(!engineOk){
    if(pill){pill.textContent="引擎未连接";pill.className="pill off";}
    if(identity)identity.textContent="—";
    if(quota)quota.textContent="—";
    if(estimate)estimate.textContent="—";
    if(reset)reset.textContent="—";
    if(authMsg)authMsg.textContent="懂片帝引擎不可用："+(d.engine_error||"请检查引擎服务");
    if(loginBox)loginBox.style.display="";
    if(logoutRow)logoutRow.style.display="none";
    return;
  }
  const signed=authOk&&auth.authenticated;
  const guest=authOk&&auth.guest;
  if(pill){
    pill.textContent=signed?"官方账号":(guest?"访客免费额度":"未登录");
    pill.className="pill "+(signed?"on":"off");
  }
  const who=signed?(auth.display_name||"官方账号")+" · "+(auth.level_title||"账号")
          :(guest?(auth.display_name||"访客")+" · 访客（免费额度）":"未登录");
  if(identity)identity.textContent=who;
  if(quota)quota.textContent=_dpQuotaText(q);
  const remain=Number(q.remaining_tokens||0);
  if(estimate)estimate.textContent=Math.floor(remain/10000)+" 次（按每次 1 万词元估算；实际按官方计费）";
  if(reset)reset.textContent=_dpTimeText(q.reset_at);
  if(authMsg)authMsg.textContent=signed?"已登录官方账号，AI 找片使用账号额度。":(guest?"当前使用官方匿名访客会话；登录官方账号后切换为账号额度。":"尚未建立会话。");
  if(loginBox)loginBox.style.display=signed?"none":"";
  if(logoutRow)logoutRow.style.display=signed?"":"none";
}
let DP_INVITE_DATA={summary:{},progress:{}};
function _dpTokenText(n){
  n=Number(n||0);
  if(!n)return "0";
  if(n>=10000)return (Math.round(n/1000)/10)+" 万";
  return String(n);
}
function dpInviteRender(data){
  data=data||{};DP_INVITE_DATA=data;
  const s=data.summary||{},p=data.progress||{};
  const code=$("dpInviteCode"),link=$("dpInviteLink"),rew=$("dpInviteReward"),prog=$("dpInviteProgress"),pill=$("dpInvitePill"),msg=$("dpInviteMsg");
  const share=s.share_url||s.short_url||"";
  if(code)code.textContent=s.code?String(s.code):"登录后显示专属邀请码";
  if(link)link.textContent=share||"—";
  const rules=[];
  if(s.reward_per_invite_tokens)rules.push("有效邀请 "+_dpTokenText(s.reward_per_invite_tokens)+" 词元/人");
  if(s.registration_reward_tokens)rules.push("注册 "+_dpTokenText(s.registration_reward_tokens));
  if(s.link_open_reward_tokens)rules.push("链接打开 "+_dpTokenText(s.link_open_reward_tokens)+"/次"+(s.link_open_daily_limit?("（每日最多 "+s.link_open_daily_limit+" 次）"):""));
  if(s.required_active_days)rules.push("需活跃 "+s.required_active_days+" 天");
  if(rew)rew.textContent=rules.length?rules.join(" · "):"—";
  const bits=[];
  if(s.used_count!==undefined)bits.push("已邀请 "+(s.used_count||0));
  if(s.pending_count!==undefined)bits.push("待确认 "+(s.pending_count||0));
  if(s.qualified_count!==undefined)bits.push("有效 "+(s.qualified_count||0));
  if(s.daily_reward_count!==undefined)bits.push("今日奖励 "+(s.daily_reward_count||0));
  if(p.registration_count!==undefined)bits.push("注册 "+(p.registration_count||0));
  if(p.qualified_count!==undefined&&s.qualified_count===undefined)bits.push("有效 "+(p.qualified_count||0));
  if(prog)prog.textContent=bits.length?bits.join(" · "):(s.code?"暂无邀请记录":"登录后查看邀请进度");
  if(pill){const on=!!s.reward_eligible||!!s.code;pill.textContent=on?"可邀请":"访客";pill.className="pill "+(on?"on":"off");}
  if(msg)msg.textContent=s.requires_login_for_reward&&!s.code?"登录后领取专属邀请奖励。":"邀请规则以官方接口为准。";
}
async function loadDongpianInvite(){
  try{
    const r=await jget("/v/api/ext/dongpian/invite");
    if(!r||r.code!==0){return;}
    dpInviteRender(r.data||{});
  }catch(e){}
}
async function dpCopyInvite(){
  const s=(DP_INVITE_DATA&&DP_INVITE_DATA.summary)||{};
  const link=s.share_url||s.short_url||"";
  if(!link){toast("暂无邀请链接","fail");return;}
  try{await navigator.clipboard.writeText(link);toast("邀请链接已复制");}
  catch(e){toast("复制失败，请手动复制链接","fail");}
}
async function loadDongpianPage(){
  try{
    const r=await jget("/v/api/ext/dongpian/status");
    if(!r||r.code!==0){toast((r&&r.msg)||"读取懂片帝状态失败","fail");return;}
    DP_STATUS=r.data||{};
    dpRender();
    if(typeof dpAiHistoryRender==="function")dpAiHistoryRender();
    if(typeof loadDongpianInvite==="function")loadDongpianInvite();
  }catch(e){
    const msg=$("dpAuthMsg");if(msg)msg.textContent="读取懂片帝状态失败："+(e.message||e);
  }
}
let DP_QR_ID="",DP_QR_PROOF="",DP_QR_TIMER=null,DP_QR_BUSY=false,DP_CAPTCHA_ID="";
function dpQrStop(){
  if(DP_QR_TIMER){clearInterval(DP_QR_TIMER);DP_QR_TIMER=null;}
  DP_QR_ID="";DP_QR_PROOF="";DP_QR_BUSY=false;
}
async function dpQrStart(){
  dpQrStop();
  const box=$("dpQrBox"), img=$("dpQrImg"), st=$("dpQrState"), btn=$("dpQrBtn");
  if(box)box.style.display="none";
  if(st)st.textContent="正在生成二维码…";
  if(btn)btn.disabled=true;
  try{
    const r=await jpost("/v/api/ext/dongpian/qr/start",{});
    if(!r||r.code!==0){toast((r&&r.msg)||"二维码生成失败","fail");if(st)st.textContent=(r&&r.msg)||"二维码生成失败";return;}
    const d=r.data||{};
    DP_QR_ID=d.id||"";DP_QR_PROOF=d.proof||"";
    if(!DP_QR_ID||!DP_QR_PROOF){toast("二维码响应缺少 id/proof","fail");return;}
    if(img){img.src=d.qr_image||"";img.style.display=d.qr_image?"":"none";}
    if(st)st.textContent=d.qr_image?"请用官方 App 扫描二维码（2 分钟内有效）":"二维码图片未下发，可复制登录码："+(d.qr_text||"");
    if(box)box.style.display="";
    DP_QR_TIMER=setInterval(dpQrPoll,1500);
  }catch(e){toast("二维码生成失败："+(e.message||e),"fail");if(st)st.textContent="二维码生成失败";}
  finally{if(btn)btn.disabled=false;}
}
async function dpQrPoll(){
  if(!DP_QR_ID||DP_QR_BUSY)return;
  DP_QR_BUSY=true;
  const st=$("dpQrState");
  try{
    const r=await jpost("/v/api/ext/dongpian/qr/poll",{id:DP_QR_ID,proof:DP_QR_PROOF});
    if(!r||r.code!==0){if(st)st.textContent=(r&&r.msg)||"扫码状态读取失败";return;}
    const d=r.data||{};
    if(d.state==="signed_in"){
      dpQrStop();const box=$("dpQrBox");if(box)box.style.display="none";
      if(d.auth&&d.auth.authenticated){
        DP_STATUS=DP_STATUS||{};DP_STATUS.engine_ok=true;DP_STATUS.engine_error="";DP_STATUS.auth=d.auth;
        dpRender();toast("官方账号扫码登录成功");
      }else{
        if(st)st.textContent="扫码已确认，但账号会话尚未同步；请稍后重试或使用密码 / Cookie 登录";
        toast("扫码已确认，会话暂未同步","fail");
      }
    }else if(d.state==="scanned"){
      if(st)st.textContent="已扫码，请在官方 App 上确认登录";
    }else if(d.state==="denied"){
      dpQrStop();const box=$("dpQrBox");if(box)box.style.display="none";toast("已在官方 App 取消登录","fail");
    }else if(d.state==="expired"){
      dpQrStop();const box=$("dpQrBox");if(box)box.style.display="none";if(st)st.textContent="二维码已过期，请重新生成";toast("二维码已过期","fail");
    }else if(d.state==="account_changed"){
      dpQrStop();const box=$("dpQrBox");if(box)box.style.display="none";toast("当前账号已变更，请重新扫码","fail");
    }else if(st&&!st.textContent.includes("扫码")){
      st.textContent="等待扫码…";
    }
  }catch(e){if(st)st.textContent="连接中断，正在重试…";}
  finally{DP_QR_BUSY=false;}
}
async function dpQrCancel(){
  const id=DP_QR_ID,proof=DP_QR_PROOF;
  dpQrStop();
  const box=$("dpQrBox");if(box)box.style.display="none";
  if(id){try{await jpost("/v/api/ext/dongpian/qr/cancel",{id:id,proof:proof});}catch(e){}}
}
async function dpCaptchaRefresh(){
  const img=$("dpRegCaptchaImg"),msg=$("dpRegMsg");
  if(msg)msg.textContent="正在获取验证码…";
  DP_CAPTCHA_ID="";
  try{
    const r=await jpost("/v/api/ext/dongpian/captcha",{});
    if(!r||r.code!==0){if(msg)msg.textContent=(r&&r.msg)||"验证码获取失败";return;}
    const d=r.data||{};
    DP_CAPTCHA_ID=d.challenge_id||"";
    if(img&&d.image_data){img.src=d.image_data;img.style.display="";}
    if(msg)msg.textContent=DP_CAPTCHA_ID?"请输入图中字符后提交注册。":"验证码响应缺少 challenge_id";
  }catch(e){if(msg)msg.textContent="验证码获取失败："+(e.message||e);}
}
async function dpRegister(){
  const account=((($("dpRegAccount")||{}).value)||"").trim();
  const password=((($("dpRegPassword")||{}).value)||"");
  const confirm=((($("dpRegConfirm")||{}).value)||"");
  const invite=((($("dpRegInvite")||{}).value)||"").trim();
  const answer=((($("dpRegCaptcha")||{}).value)||"").trim();
  const msg=$("dpRegMsg"),btn=$("dpRegBtn");
  if(!account||!password){toast("请输入注册账号和密码","fail");return;}
  if(confirm!==password){toast("两次输入的密码不一致","fail");return;}
  if(!DP_CAPTCHA_ID){toast("请先刷新图形验证码","fail");return;}
  if(!answer){toast("请输入图形验证码","fail");return;}
  if(btn)btn.disabled=true;
  try{
    const r=await jpost("/v/api/ext/dongpian/register",{account:account,password:password,password_confirm:confirm,invite_code:invite,captcha_id:DP_CAPTCHA_ID,captcha_answer:answer});
    if(!r||r.code!==0){
      const m=(r&&r.msg)||"注册失败";
      if(msg)msg.textContent=m;toast(m,"fail");dpCaptchaRefresh();return;
    }
    const auth=r.data||{};
    if(auth&&auth.authenticated){
      DP_STATUS=DP_STATUS||{};DP_STATUS.engine_ok=true;DP_STATUS.engine_error="";DP_STATUS.auth=auth;
      dpRender();toast("官方账号注册成功，已登录");
    }else{
      if(msg)msg.textContent="注册成功，但账号会话尚未同步，请用密码登录。";toast("注册成功，请登录","fail");
    }
  }catch(e){const m="注册失败："+(e.message||e);if(msg)msg.textContent=m;toast(m,"fail");}
  finally{if(btn)btn.disabled=false;}
}
async function dpLogin(){
  const acc=(($("dpAccount")||{}).value||"").trim();
  const pw=(($("dpPassword")||{}).value||"");
  if(!acc||!pw){toast("请输入官方账号和密码","fail");return;}
  const btn=$("dpLoginBtn"); if(btn)btn.disabled=true;
  const msg=$("dpAuthMsg"); if(msg)msg.textContent="正在登录官方账号…";
  try{
    const r=await jpost("/v/api/ext/dongpian/login",{account:acc,password:pw});
    if(!r||r.code!==0){if(msg)msg.textContent=(r&&r.msg)||"登录失败";toast((r&&r.msg)||"登录失败","fail");return;}
    DP_STATUS=DP_STATUS||{}; DP_STATUS.engine_ok=true; DP_STATUS.engine_error=""; DP_STATUS.auth=r.data||{};
    if($("dpPassword"))$("dpPassword").value="";
    dpRender(); toast("已登录官方账号");
  }catch(e){if(msg)msg.textContent="登录失败："+(e.message||e);toast("登录失败","fail");}
  finally{if(btn)btn.disabled=false;}
}
async function dpImportCookie(){
  const raw=(($("dpCookie")||{}).value||"").trim();
  if(!raw){toast("请粘贴官方 Cookie 或 ai_movie_session 值","fail");return;}
  const msg=$("dpAuthMsg"); if(msg)msg.textContent="正在验证官方会话…";
  try{
    const r=await jpost("/v/api/ext/dongpian/cookie",{cookie:raw});
    if(!r||r.code!==0){if(msg)msg.textContent=(r&&r.msg)||"Cookie 导入失败";toast((r&&r.msg)||"Cookie 导入失败","fail");return;}
    DP_STATUS=DP_STATUS||{}; DP_STATUS.engine_ok=true; DP_STATUS.engine_error=""; DP_STATUS.auth=r.data||{};
    if($("dpCookie"))$("dpCookie").value="";
    dpRender(); toast("官方 Cookie 已导入");
  }catch(e){if(msg)msg.textContent="Cookie 导入失败："+(e.message||e);toast("Cookie 导入失败","fail");}
}
async function dpLogout(){
  if(!await uiConfirm({title:"退出官方账号",body:"退出后回到匿名访客会话，AI 找片将使用访客免费额度。继续？"}))return;
  const msg=$("dpAuthMsg"); if(msg)msg.textContent="正在退出…";
  try{
    const r=await jpost("/v/api/ext/dongpian/logout",{});
    if(!r||r.code!==0){if(msg)msg.textContent=(r&&r.msg)||"退出失败";toast((r&&r.msg)||"退出失败","fail");return;}
    DP_STATUS=DP_STATUS||{}; DP_STATUS.engine_ok=true; DP_STATUS.engine_error=""; DP_STATUS.auth=r.data||{};
    dpRender(); toast("已退出官方账号");
  }catch(e){if(msg)msg.textContent="退出失败："+(e.message||e);toast("退出失败","fail");}
}
async function dpToggleLibrary(){
  const src=(DP_STATUS||{}).source||{};
  if(!src.id){toast("未找到懂片帝源","fail");return;}
  const on=!src.standalone;
  const msg=$("dpLibMsg"); if(msg)msg.textContent=on?"正在生成独立媒体库…":"正在移除独立媒体库…";
  try{
    const r=await jpost("/v/api/ext/source/standalone",{id:src.id,standalone:on});
    if(!r||r.code!==0){if(msg)msg.textContent=(r&&r.msg)||"操作失败";toast((r&&r.msg)||"操作失败","fail");return;}
    await loadDongpianPage(); toast(on?"已开启懂片帝独立库":"已移除懂片帝独立库");
  }catch(e){if(msg)msg.textContent="操作失败："+(e.message||e);toast("操作失败","fail");}
}
function dpCopyTitle(btn){
  const title=(btn&&btn.dataset&&btn.dataset.title)||"";
  if(!title)return;
  const done=()=>toast("已复制片名，可去飞牛搜索");
  if(navigator.clipboard&&navigator.clipboard.writeText){
    navigator.clipboard.writeText(title).then(done).catch(()=>toast("复制失败","fail"));
  }else{toast("当前浏览器不支持剪贴板","fail");}
}
async function dpPlayLine(btn){
  const title=(btn&&btn.dataset&&btn.dataset.title)||"";
  const cardId=(btn&&btn.dataset&&btn.dataset.cardId)||"";
  if(!title&&!cardId){toast("缺少片名","fail");return;}
  const oldText=btn.textContent;
  btn.disabled=true; btn.textContent="准备播放…";
  try{
    const r=await jpost("/v/api/ext/dongpian/play",{title:title,card_id:cardId});
    if(!r||r.code!==0){toast((r&&r.msg)||"找不到懂片帝线路","fail");return;}
    const url=(r.data||{}).url;
    if(!url){toast("没有可播放的懂片帝线路","fail");return;}
    window.open(url,"_blank","noopener");
  }catch(e){toast("打开懂片帝线路失败："+(e.message||e),"fail");}
  finally{if(btn){btn.disabled=false;btn.textContent=oldText;}}
}
const DP_AI_HISTORY_KEY="fnmedia_dp_ai_history_v1";
function dpAiHistoryRead(){
  try{
    const raw=localStorage.getItem(DP_AI_HISTORY_KEY);
    const arr=JSON.parse(raw||"[]");
    return Array.isArray(arr)?arr.filter(function(x){return x&&x.q&&Array.isArray(x.cards);}):[];
  }catch(e){return [];}
}
function dpAiHistoryWrite(arr){
  try{localStorage.setItem(DP_AI_HISTORY_KEY,JSON.stringify((arr||[]).slice(0,5)));}catch(e){}
}
function dpAiHistoryRender(){
  const row=$("dpAiHistoryRow"), box=$("dpAiHistory");
  if(!row||!box)return;
  const arr=dpAiHistoryRead();
  if(!arr.length){row.style.display="none";box.innerHTML="";return;}
  row.style.display="";
  box.innerHTML=arr.map(function(h,i){
    return '<button class="small ghost" onclick="dpAiHistoryOpen('+i+')">'+esc(h.q)+'</button>';
  }).join("");
}
function dpAiHistorySave(q,d){
  const arr=dpAiHistoryRead().filter(function(x){return x.q!==q;});
  arr.unshift({q:q,answer:d.answer||"",cards:Array.isArray(d.cards)?d.cards:[],fallback:!!d.fallback,ts:Date.now()});
  dpAiHistoryWrite(arr);dpAiHistoryRender();
}
function dpAiHistoryClear(){
  try{localStorage.removeItem(DP_AI_HISTORY_KEY);}catch(e){}
  dpAiHistoryRender();
}
function dpAiRenderCards(cards){
  const box=$("dpAiCards");
  if(!box)return;
  cards=Array.isArray(cards)?cards:[];
  box.innerHTML=cards.map(function(c){
    const title=esc(c.title||"");
    const poster=esc(c.poster||"");
    const extra=c.extra||{};
    const kind=extra.content_kind||"";
    const kindLabel=({movie:"电影",series:"剧集",anime:"动漫",variety:"综艺",short_drama:"短剧"})[kind]||"";
    const eps=Number(extra.total_episodes||0);
    const lineBits=["懂片帝线路"];
    if(kindLabel)lineBits.push(kindLabel);
    if(eps>0)lineBits.push(kind==="movie"?"1 集":("共 "+eps+" 集"));
    const lineText=lineBits.join(" · ");
    const meta=[c.type_name,c.year||extra.year,c.remarks].filter(Boolean).map(esc).join(" · ");
    return '<div class="dp-card">'+(poster?'<img loading="lazy" src="'+poster+'" alt="" onerror="this.style.display=\'none\'">':'')+'<div class="dp-t"><span class="dp-tag" title="懂片帝" aria-label="懂片帝">'+icon('movie')+'</span>'+title+'</div><div class="dp-m"><b>'+esc(lineText)+'</b></div>'+(meta?'<div class="dp-m">'+meta+'</div>':'')+'<div class="dp-b" style="display:flex;gap:6px;flex-wrap:wrap"><button class="primary small" data-title="'+title+'" data-card-id="'+esc(c.id||"")+'" onclick="dpPlayLine(this)">播放懂片帝线路</button><button class="small ghost" data-title="'+title+'" onclick="dpCopyTitle(this)">复制片名</button></div></div>';
  }).join("") || '<div class="hint">没有足够匹配的结果，换个描述试试。</div>';
}
function dpAiHistoryOpen(i){
  const arr=dpAiHistoryRead(), h=arr[i];
  if(!h)return;
  const msgs=$("dpAiMsg"), ans=$("dpAiAnswer"), pill=$("dpAiPill");
  if(msgs)msgs.textContent="历史结果（未重新消耗 AI 词元） · 找到 "+h.cards.length+" 部";
  if(ans){ans.style.display=h.answer?"":"none";ans.textContent=h.answer||"";}
  dpAiRenderCards(h.cards);
  if(pill){pill.textContent="历史";pill.className="pill off";}
  const q=$("dpPrompt");if(q)q.value=h.q;
}
function dpAiExample(q){
  const el=$("dpPrompt");if(el)el.value=q;
  dpAiSearch();
}
async function dpAiSearch(){
  const q=(($("dpPrompt")||{}).value||"").trim();
  if(!q){toast("请输入找片描述","fail");return;}
  const btn=$("dpAiBtn"), pill=$("dpAiPill"), msg=$("dpAiMsg");
  const box=$("dpAiCards"), ans=$("dpAiAnswer");
  if(btn)btn.disabled=true; if(pill){pill.textContent="找片中…";pill.className="pill wait";}
  if(msg)msg.textContent="正在调用懂片帝 AI 找片（可能需要几秒）…";
  if(ans){ans.style.display="none";ans.textContent="";}
  if(box)box.innerHTML="";
  try{
    const r=await jget("/v/api/ext/dongpian/ai?q="+encodeURIComponent(q));
    if(!r||r.code!==0){if(msg)msg.textContent=(r&&r.msg)||"AI 找片失败";if(pill){pill.textContent="失败";pill.className="pill off";}toast((r&&r.msg)||"AI 找片失败","fail");return;}
    const d=r.data||{}, cards=Array.isArray(d.cards)?d.cards:[];
    if(msg)msg.textContent=(d.fallback?"AI 未返回片库卡，已切换目录快搜；":"")+(cards.length?("找到 "+cards.length+" 部（懂片帝线路、集数已显示），可复制片名去飞牛搜索，或在懂片帝独立库中观看。"):"没有足够匹配的结果，换个描述试试。");
    if(ans&&d.answer){ans.style.display="";ans.textContent=d.answer;}
    dpAiRenderCards(cards);
    dpAiHistorySave(q,d);
    if(pill){pill.textContent=d.fallback?"已回退":"完成";pill.className="pill "+(d.fallback?"off":"on");}
    loadDongpianPage().catch(function(){});
  }catch(e){
    if(msg)msg.textContent="AI 找片失败："+(e.message||e);
    if(pill){pill.textContent="失败";pill.className="pill off";}
    toast("AI 找片失败","fail");
  }finally{if(btn)btn.disabled=false;}
}


async function loadHealth(){
  const box=$("healthRows");if(!box)return;box.innerHTML='<tr><td colspan="6" class="muted">加载中…</td></tr>';
  try{
    const r=await (await fetch("/v/api/ext/source-health")).json();
    const rows=(r.data&&r.data.sources)||[];
    if(!rows.length){box.innerHTML='<tr><td colspan="6" class="muted">还没有数据，正常播放几次后会自动统计。</td></tr>';return;}
    const G=["健康","慢","高失败率","冷却中"];
    const GC=["ok","wait","bad","bad"];
    box.innerHTML=rows.map(s=>{
      const pct=Math.round((s.success_rate||0)*100);
      return `<tr><td>${esc(s.key)}</td><td>${s.samples}</td>
        <td>${pct}%</td><td>${(s.avg_latency||0).toFixed(1)}s</td>
        <td class="st ${GC[s.grade]||''}">${G[s.grade]||""}</td>
        <td><button class="small" data-health-key="${esc(s.key)}">清零</button></td></tr>`;
    }).join("");
    $$("#healthRows [data-health-key]").forEach(btn=>btn.addEventListener("click",()=>resetHealth(btn.dataset.healthKey)));
  }catch(e){box.innerHTML='<tr><td colspan="6" class="muted">读取失败</td></tr>';}
}
async function resetHealth(key){
  await jpost("/v/api/ext/source-health/reset",{key});loadHealth();
}
async function addSource(){
  const name=$("addName").value.trim(),api=$("addApi").value.trim(),standalone=$("addStandalone").checked;
  if(!api){toast("请填写接口地址","fail");return;}
  const r=await jpost("/v/api/ext/source/add",{name,api,standalone});
  if(r.code===0){toast("已添加");$("addName").value="";$("addApi").value="";$("addStandalone").checked=false;
    await refreshSources();const tr=$("srcRows").querySelector(`tr[data-id="${r.data.id}"]`);if(tr&&!standalone)testOne(r.data.id,tr);}
  else toast(r.msg||"添加失败","fail");
}
// ---------- 订阅抓取代理（仅拉订阅与 DRPY 脚本，不影响播放） ----------
function initSubProxy(){
  const configured=!!(CFG&&CFG.has_subscription_proxy);
  const en=$("subProxyEnable"),inp=$("subProxyUrl"),sb=$("subProxySaveBtn"),cb=$("subProxyClearBtn"),msg=$("subProxyMsg");
  if(!en)return;
  inp.value="";inp.placeholder=configured?"已配置代理；输入新地址以替换":"输入新代理地址";
  en.checked=configured;
  inp.disabled=!en.checked;sb.disabled=!en.checked;cb.disabled=!configured;
  msg.textContent=configured?"当前经代理拉取订阅资源；地址与凭据不回显":"当前直连（未设代理）";
  msg.style.color="";
}
function onSubProxyToggle(){
  const en=$("subProxyEnable"),inp=$("subProxyUrl"),sb=$("subProxySaveBtn");
  inp.disabled=!en.checked;sb.disabled=!en.checked;
  if(en.checked)inp.focus();
}
async function saveSubProxy(test){
  const inp=$("subProxyUrl"),msg=$("subProxyMsg");
  const proxy=inp.value.trim();
  if(!proxy){toast("请填写代理地址，或点清空直连","fail");return;}
  msg.textContent="保存并测试连通性…";msg.style.color="";
  try{
    const r=await jpost("/v/api/ext/subscription-proxy",{proxy});
    if(r.code!==0){msg.textContent="未保存："+(r.msg||"格式错误");msg.style.color="var(--danger)";return;}
    const d=r.data||{};
    if(CFG)CFG.has_subscription_proxy=d.has_proxy!==false;
    inp.value="";$("subProxyEnable").checked=true;
    if(test){
      msg.textContent=d.test_ok?("✓ 已保存，代理连通（"+(d.test_msg||"")+"），仅作用于订阅资源抓取")
                               :("已保存，但代理测试失败："+(d.test_msg||""));
      msg.style.color=d.test_ok?"var(--ok,#3a9)":"var(--warn,#d59a2b)";
    }else{msg.textContent="已保存";}
    $("subProxyClearBtn").disabled=false;
    toast("代理已保存");
  }catch(e){msg.textContent="请求失败："+String(e);msg.style.color="var(--danger)";}
}
async function clearSubProxy(){
  if(!await uiConfirm({title:"确认清空",body:"清空订阅代理、改为直连？",danger:true}))return;
  const r=await jpost("/v/api/ext/subscription-proxy",{clear:true});
  if(r.code===0){if(CFG)CFG.has_subscription_proxy=false;$("subProxyUrl").value="";$("subProxyEnable").checked=false;
    $("subProxyUrl").disabled=true;$("subProxySaveBtn").disabled=true;$("subProxyClearBtn").disabled=true;
    $("subProxyMsg").textContent="已清空，当前直连";$("subProxyMsg").style.color="";toast("已切回直连");}
  else toast(r.msg||"失败","fail");
}
async function loadAdfilter(){
  const box=$("adfStatus"), cb=$("adfEnable");
  try{
    const r=await jget("/v/api/ext/adfilter/status");
    if(r.code!==0){box.textContent="去广告状态读取失败";return;}
    const d=r.data||{};
    if(cb)cb.checked=!!d.enabled;
    const dyn=$("adfDynamic"); if(dyn)dyn.checked=d.dynamic!==false;
    let h="";
    if(d.enabled) h+='<span style="color:var(--ok,#3a9)">● 已启用</span>　';
    else h+='<span class="muted">○ 已关闭</span>　';
    h+="已收录订阅规则 <b>"+(d.rule_groups||0)+"</b> 组 / 域名 "+(d.hosts||[]).length
       +" 个 / 规则 "+(d.regex_count||0)+" 条";
    if((d.groups||[]).length){
      h+='<div class="muted sm" style="margin-top:6px">覆盖域名：'
        +d.groups.map(g=>esc((g.name||"")+"("+(g.hosts||[]).join(",")+")")).slice(0,12).join("、")
        +(d.groups.length>12?" 等":"")+'</div>';
    }else{
      h+='<div class="muted sm" style="margin-top:6px">尚无订阅自带规则；仍会通用清理标准广告标记。导入带 rules 的订阅后自动收录。</div>';
    }
    box.innerHTML=h;
  }catch(e){box.textContent="去广告状态读取失败："+esc(String(e));}
}
async function toggleAdfilter(on){
  try{
    const r=await jpost("/v/api/ext/adfilter/toggle",{enabled:!!on});
    if(r.code===0){toast(on?"已开启播放去广告":"已关闭播放去广告");loadAdfilter();}
    else{toast(r.msg||"操作失败","fail");}
  }catch(e){toast(String(e),"fail");}
}
async function toggleAdfilterDynamic(on){
  try{
    const r=await jpost("/v/api/ext/adfilter/toggle",{dynamic:!!on});
    if(r.code===0){toast(on?"已开启播放时动态检测":"已关闭动态检测");loadAdfilter();}
    else toast(r.msg||"操作失败","fail");
  }catch(e){toast(String(e),"fail");}
}
const SUB_FMT={cms:"苹果CMS",t4:"T4",guard:"Guard/csp",drpy:"DRPY JS",csp:"csp(dex)",python:"Python"};
const SUB_ST={enabled:"可用",disabled:"未启用",duplicate:"已存在",unreachable:"不可达",removed:"源已移除"};
let _SUBS=[],_SUB_CHECK={};
let _SUB_OWNED=new Set();
function subOwnedIds(){const m=new Set();_SUBS.forEach(r=>(r.lines||[]).forEach(x=>{if(x.source_id)m.add(String(x.source_id));}));return m;}
function isSubOwned(id){return !!id&&_SUB_OWNED.has(String(id));}
function subLineRows(recIdx,lines){
  return (lines||[]).map(x=>{
    const fp=x.fp||"";
    const wall=x.in_wall?'<span class="tag">已入墙</span>':'<span class="tag off" title="'+esc(x.wall_reason||"未进入线路墙")+'">未入墙</span>';
    const alive=x.alive==="ok"?'<span class="tag" title="'+esc(x.alive_note||"")+'">存活</span>'
      :x.alive==="dead"?'<span class="tag off" title="'+esc(x.alive_note||"")+'">不可用</span>'
      :x.alive==="missing"?'<span class="tag off">无源</span>'
      :((x.status==="disabled"||x.status==="unreachable"||x.status==="removed")?'<span class="tag off">未导入</span>'
        :'<span class="tag ghost">未测活</span>');
    const st=x.status==="enabled"?"tag":"tag warn";
    return '<div class="subrow"><span>'+esc(x.name||x.key||x.api||"")+'</span>'+alive+wall
      +'<span class="'+st+'">'+esc(SUB_ST[x.status]||x.status||"")+'</span>'
      +(x.reason?'<span class="muted sm">'+esc(x.reason)+'</span>':'')
      +(x.api?'<span class="muted sm" style="max-width:220px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">'+esc(x.api)+'</span>':'')
      +'<span style="margin-left:auto;display:flex;gap:4px">'
      +(x.status!=="duplicate"?'<button class="small ghost" data-line-act data-sub="'+recIdx+'" data-fp="'+esc(fp)+'" data-act="probe">探活</button>':'')
      +(x.owned&&!x.in_wall?'<button class="small" data-line-act data-sub="'+recIdx+'" data-fp="'+esc(fp)+'" data-act="enable">入墙</button>':'')
      +(x.owned&&x.in_wall?'<button class="small ghost" data-line-act data-sub="'+recIdx+'" data-fp="'+esc(fp)+'" data-act="disable">停用</button>':'')
      +(x.status!=="duplicate"?'<button class="small danger" data-line-act data-sub="'+recIdx+'" data-fp="'+esc(fp)+'" data-act="delete">剔除</button>':'')
      +'</span></div>';
  }).join("");
}
function subDeadList(){return _SUBS.filter(r=>_SUB_CHECK[r.url]&&!_SUB_CHECK[r.url].ok);}
function updateSubCheckBtns(){
  const btn=$("subPruneBtn");if(!btn)return;
  const n=subDeadList().length;
  btn.disabled=!n;btn.textContent="清除失效"+(n?" ("+n+")":"");
}
async function checkSubs(){
  if(!_SUBS.length){toast("还没有订阅可检测","fail");return;}
  const btn=$("subCheckBtn"),msg=$("subCheckMsg");
  if(btn){btn.disabled=true;btn.textContent="检测中…";}
  if(msg){msg.style.display="";msg.textContent="正在检测 "+_SUBS.length+" 个订阅地址（只读取，不导入线路）…";}
  try{
    const r=await jpost("/v/api/ext/subscriptions/check",{concurrency:4});
    if(r.code!==0){toast(r.msg||"检测失败","fail");return;}
    const d=r.data||{};
    _SUB_CHECK={};
    (d.results||[]).forEach(x=>{if(x.url)_SUB_CHECK[x.url]=x;});
    renderSubMgmt();updateSubCheckBtns();
    const dead=subDeadList();
    if(msg)msg.textContent="检测完成：可用 "+(d.alive||0)+"/"+(d.total||0)+"，失效 "+dead.length+" 个"+(dead.length?"（可点「清除失效」批量删除）":"");
    toast("订阅检测完成：可用 "+(d.alive||0)+"，失效 "+dead.length);
  }catch(e){toast("检测失败："+e,"fail");if(msg)msg.textContent="检测失败："+e;}
  finally{if(btn){btn.disabled=false;btn.textContent="一键检测";}updateSubCheckBtns();}
}
async function pruneDeadSubs(){
  const dead=subDeadList();
  if(!dead.length)return;
  const names=dead.map(r=>r.name||r.url).slice(0,6).join("、");
  if(!await uiConfirm({title:"确认删除",body:"删除 "+dead.length+" 个检测失效的订阅？\n"+names+(dead.length>6?" 等":"")+"\n\n同时移除这些订阅已导入的线路。",danger:true}))return;
  const btn=$("subPruneBtn");if(btn)btn.disabled=true;
  try{
    const r=await jpost("/v/api/ext/subscriptions/prune",{urls:dead.map(r=>r.url),purge:true});
    if(r.code!==0){toast(r.msg||"清除失败","fail");return;}
    const d=r.data||{};
    dead.forEach(r=>{delete _SUB_CHECK[r.url];});
    toast("已清除 "+(d.deleted||0)+" 个失效订阅，移除线路 "+(d.removed_lines||0)+" 条");
    await Promise.all([loadSubMgmt(),refreshSources()]);try{await loadDrpyMgmt();}catch(e){}
    const msg=$("subCheckMsg");if(msg){msg.style.display="";msg.textContent="已清除 "+(d.deleted||0)+" 个失效订阅";}
  }catch(e){toast("清除失败："+e,"fail");}
  finally{updateSubCheckBtns();}
}
async function loadSubPanState(){
  const el=$("subPanState");if(!el)return;
  const fallback={quark:"夸克",uc:"UC",ali:"阿里云盘",baidu:"百度",xunlei:"迅雷",p115:"115",guangya:"光鸭",tianyi:"天翼"};
  try{
    const r=await jget("/v/api/ext/pan/status");const d=r.data||{};
    if(d.supported===false){el.textContent="当前构建不含网盘登录能力：TVBox 网盘源无法复用统一登录态。";return;}
    const logins=d.logins||{};
    const names={};(d.providers||[]).forEach(p=>{if(p&&p.key)names[p.key]=p.name||fallback[p.key]||p.key;});
    const on=Object.keys(logins).filter(k=>logins[k]&&logins[k].logged_in).map(k=>names[k]||fallback[k]||k);
    el.innerHTML=on.length
      ? "网盘统一登录态：<b>"+on.map(esc).join("、")+"</b> 已登录；TVBox/Guard 网盘源导入与播放会直接复用这些登录信息，订阅里的旧 Cookie 不会落库。"
      : "网盘统一登录态：均未登录。TVBox/Guard 网盘源会复用「网盘管理」的登录信息；请先在「网盘管理」登录对应网盘，再导入/启用这些源。";
  }catch(e){el.textContent="网盘登录态读取失败（不影响其它源导入）";}
}
async function loadSubMgmt(){
  const box=$("subMgmt");if(!box)return;
  loadSubPanState();
  try{
    const r=await jget("/v/api/ext/subscriptions");
    if(r.code!==0){box.innerHTML='<div class="hint">加载失败：'+esc(r.msg||"")+'</div>';return;}
    _SUBS=(r.data||[]).slice().sort((a,b)=>String(a.name||a.url).localeCompare(String(b.name||b.url)));
    _SUB_OWNED=subOwnedIds();
    renderSubMgmt();
  }catch(e){box.innerHTML='<div class="hint" style="color:var(--danger)">加载出错：'+esc(String(e))+'</div>';}
}
function subMgFilters(){
  return {q:($("subMgFilter")?.value||"").trim().toLowerCase(),
          fmt:$("subMgFmt")?.value||"all",
          onlyOk:!!$("subMgOk")?.checked,
          onlyBad:!!$("subMgBad")?.checked};
}
function subPickFmt(fmt){
  const sel=$("subMgFmt");if(sel)sel.value=fmt;renderSubMgmt();
}
function renderSubTypeBar(){
  const bar=$("subTypeBar");if(!bar)return;
  const counts={};_SUBS.forEach(rec=>(rec.lines||[]).forEach(x=>{const k=x.format||"other";counts[k]=(counts[k]||0)+1;}));
  const total=Object.values(counts).reduce((a,b)=>a+b,0);
  const cur=$("subMgFmt")?.value||"all";
  const defs=[["all","全部 "+total],["cms","苹果CMS"],["t4","T4"],["guard","Guard"],["drpy","DRPY"],["python","Python"],["csp","csp"]];
  bar.innerHTML=defs.filter(d=>d[0]==="all"||counts[d[0]]).map(d=>{
    const n=d[0]==="all"?total:counts[d[0]];
    return '<button class="small'+(cur===d[0]?' primary':'')+'" onclick="subPickFmt(\''+d[0]+'\')">'+d[1]+' '+n+'</button>';
  }).join("");
}
function fmtCounts(lines){
  const m={};lines.forEach(x=>{const k=x.format||"other";m[k]=(m[k]||0)+1;});return m;
}
function renderSubMgmt(){
  const box=$("subMgmt");if(!box)return;
  renderSubTypeBar();
  const {q,fmt,onlyOk,onlyBad}=subMgFilters();
  const active=!!(q||fmt!=="all"||onlyOk||onlyBad);
  if(!_SUBS.length){box.innerHTML='<div class="muted sm">还没有导入过订阅。在上方按 URL 或粘贴配置导入后，这里会出现订阅及其线路清单。</div>';$("subMgCount").textContent="";updateSubCheckBtns();return;}
  const totalLines=_SUBS.reduce((n,r)=>n+((r.lines||[]).length),0);
  const totalOk=_SUBS.reduce((n,r)=>n+((r.lines||[]).filter(x=>x.status==="enabled").length),0);
  $("subMgCount").textContent=_SUBS.length+" 个订阅 · "+totalOk+"/"+totalLines+" 线路可用";
  let h="";
  _SUBS.forEach((rec,i)=>{
    const allLines=rec.lines||[];
    const lines=allLines.filter(x=>{
      if(fmt!=="all"&&x.format!==fmt)return false;
      if(onlyOk&&x.status!=="enabled")return false;
      if(onlyBad&&x.status==="enabled")return false;
      if(q){const hay=((x.name||"")+" "+(x.key||"")+" "+(x.api||"")+" "+(x.reason||"")+" "+(SUB_FMT[x.format]||"csp")).toLowerCase();if(!hay.includes(q))return false;}
      return true;
    });
    if(active&&!lines.length&&!(q&&((rec.name||"")+" "+rec.url).toLowerCase().includes(q)))return;
    const ok=allLines.filter(x=>x.status==="enabled").length;
    const ts=rec.last_sync?new Date(rec.last_sync*1000).toLocaleString():"从未同步";
    const counts=fmtCounts(allLines);
    const chips=Object.keys(counts).map(k=>'<span class="tag">'+(SUB_FMT[k]||k)+' '+counts[k]+'</span>').join("");
    const chk=_SUB_CHECK[rec.url];
    const chkTag=chk?(chk.ok?'<span class="tag" title="订阅地址可读取且解析出站点">检测可用</span>':'<span class="tag off" title="'+esc(chk.error||"检测失效")+'">检测失效</span>'):"";
    h+='<details class="subgrp" data-sub="'+i+'" '+(active?"open":"")+'>'
      +'<summary><span class="sub-chev"></span><b>'+esc(rec.name||"未命名订阅")+'</b> '
      +'<span class="tag">'+allLines.length+' 条线路 · 可用 '+ok+'</span>'+chkTag
      +(rec.last_error?'<span class="tag warn" title="'+esc(rec.last_error)+'">异常</span>':'')
      +(rec.fail_streak?('<span class="tag off">连失 '+rec.fail_streak+'</span>'):'')
      +'<span class="muted sm" style="margin-left:8px">'+esc(rec.url)+'</span>'
      +'<span class="chip-row">'+chips+'</span></summary>'
      +'<div class="subbody">'
      +'<div class="row" style="margin:6px 0;gap:6px;flex-wrap:wrap">'
      +'<input type="text" id="submName'+i+'" value="'+esc(rec.name||"")+'" placeholder="订阅名称" style="flex:1;min-width:130px"/>'
      +'<input type="number" id="submDays'+i+'" value="'+(rec.refresh_days||0)+'" min="0" max="365" title="0=纯手动；1–365 天" style="width:70px"/>'
      +'<button class="small" onclick="subSave('+i+')">保存</button>'
      +'<button class="small" onclick="subRefresh('+i+')">立即更新</button>'
      +'<button class="small ghost" title="逐条探测该订阅的线路是否真能出结果" onclick="subProbe('+i+')">全部探活</button>'
      +'<button class="small ghost" title="把与更早订阅重复的线路标为已存在并剔除" onclick="subDedupe()">一键去重</button>'
      +'<button class="small danger" onclick="subDelete('+i+')">删除</button></div>'
      +'<div class="muted sm">上次同步 '+esc(ts)
      +(active&&lines.length!==allLines.length?('　筛选命中 '+lines.length+' / '+allLines.length):'')+'</div>'
      +(chk&&!chk.ok?'<div class="hint" style="color:var(--danger)">检测失败：'+esc(chk.error||"订阅不可用")+'（'+esc(String(chk.elapsed_ms||0))+'ms）</div>':'')
      +(chk&&chk.ok?'<div class="hint">检测通过：解析出 '+esc(String(chk.sites||0))+' 个站点'+(chk.subs?(' · 含 '+esc(String(chk.subs))+' 个子订阅'):'')+'（'+esc(String(chk.elapsed_ms||0))+'ms）</div>':'');
    if(lines.length){
      const groups={};
      lines.forEach(x=>{const k=x.format||"other";(groups[k]=groups[k]||[]).push(x);});
      Object.keys(groups).forEach(k=>{
        const g=groups[k],gok=g.filter(x=>x.status==="enabled").length,gwall=g.filter(x=>x.in_wall).length;
        h+='<details class="linegrp" '+(active?"open":"")+'><summary>格式：'+(SUB_FMT[k]||k)+' · '+g.length+' 条（可用 '+gok+' · 入墙 '+gwall+'）</summary><div class="line-list">';
        h+=subLineRows(i,g);
        h+='</div></details>';
      });
    }else{
      h+='<div class="muted sm">没有匹配的线路。</div>';
    }
    h+='</div></details>';
  });
  box.innerHTML=h||'<div class="muted sm">没有匹配的订阅，清空搜索试试。</div>';
  box.querySelectorAll("[data-line-act]").forEach(el=>{el.addEventListener("click",()=>subLineActEl(el));});
  updateSubToggleAll();updateSubCheckBtns();
}
function toggleAllSubs(){
  const box=$("subMgmt");if(!box)return;
  const ds=[...box.querySelectorAll("details.subgrp")];
  if(!ds.length)return;
  const open=ds.some(d=>!d.open);
  ds.forEach(d=>{d.open=open;d.querySelectorAll("details.linegrp").forEach(g=>{g.open=open;});});
  updateSubToggleAll();
}
function updateSubToggleAll(){
  const btn=$("subMgToggleAll"),box=$("subMgmt");if(!btn||!box)return;
  const ds=[...box.querySelectorAll("details.subgrp")];
  btn.textContent=ds.length&&ds.some(d=>!d.open)?"全部展开":"全部收起";
}
async function subSave(i){
  const rec=_SUBS[i];if(!rec)return;
  const name=($("submName"+i)?.value||"").trim();
  const days=parseInt(($("submDays"+i)?.value||"0"),10)||0;
  try{
    const r=await jpost("/v/api/ext/subscriptions/update",{url:rec.url,name:name,refresh_days:days});
    if(r.code===0){toast("订阅已保存");loadSubMgmt();}else toast(r.msg||"保存失败","fail");
  }catch(e){toast(String(e),"fail");}
}
async function subRefresh(i){
  const rec=_SUBS[i];if(!rec)return;
  toast("正在更新订阅并探测线路…");
  try{
    const r=await jpost("/v/api/ext/subscriptions/refresh",{url:rec.url});
    if(r.code!==0){toast(r.msg||"更新失败","fail");return;}
    const d=r.data||{};
    if(d.async){
      const started=Date.now();
      let st=null;
      for(let n=0;n<450;n++){
        await new Promise(res=>setTimeout(res,2000));
        try{
          const s=await jget("/v/api/ext/subscriptions/refresh-status?url="+encodeURIComponent(rec.url));
          st=s.data||{};
        }catch(e){continue;}
        if(st.status==="running"||st.status==="queued"){
          const cnt=$("subMgCount");
          if(cnt)cnt.textContent="更新中…已等待 "+Math.round((Date.now()-started)/1000)+"s";
          continue;
        }
        break;
      }
      if(!st||st.status!=="done"){toast("订阅仍在后台更新，请稍后刷新查看","fail");return;}
      if(st.error){toast("更新失败："+st.error,"fail");await loadSubMgmt();return;}
    }
    delete _SUB_CHECK[rec.url];toast("订阅已更新");await Promise.all([loadSubMgmt(),refreshSources()]);try{await loadDrpyMgmt();}catch(e){}
  }catch(e){toast(String(e),"fail");}
}
async function subDelete(i){
  const rec=_SUBS[i];if(!rec)return;
  if(!await uiConfirm({title:"确认删除",body:"删除订阅「"+(rec.name||rec.url)+"」？将同时移除该订阅已导入的线路。",danger:true}))return;
  try{
    const r=await jpost("/v/api/ext/subscriptions/delete",{url:rec.url,purge:true});
    if(r.code===0){delete _SUB_CHECK[rec.url];toast("订阅已删除");await Promise.all([loadSubMgmt(),refreshSources()]);try{await loadDrpyMgmt();}catch(e){}}
    else toast(r.msg||"删除失败","fail");
  }catch(e){toast(String(e),"fail");}
}
async function subLineActEl(el){
  const i=parseInt(el.dataset.sub||"0",10),rec=_SUBS[i];if(!rec)return;
  const fp=el.dataset.fp||"",act=el.dataset.act||"";
  if(act==="probe"){await subProbe(i,fp?[fp]:undefined);return;}
  if(act==="delete"&&!await uiConfirm({title:"确认剔除",body:"把这条件路从订阅「"+(rec.name||rec.url)+"」和线路墙里移除？",danger:true}))return;
  try{
    const r=await jpost("/v/api/ext/subscriptions/line",{url:rec.url,fp:fp,action:act});
    if(r.code===0){toast(act==="delete"?"已剔除该线路":(act==="enable"?"已加入线路墙":"已停用"));await loadSubMgmt();refreshSources().catch(()=>{});}
    else toast(r.msg||"操作失败","fail");
  }catch(e){toast(String(e),"fail");}
}
async function subProbe(i,fps){
  const rec=_SUBS[i];if(!rec)return;
  try{
    const r=await jpost("/v/api/ext/subscriptions/probe",{url:rec.url,fps:fps||undefined});
    if(r.code!==0){toast(r.msg||"探活失败","fail");return;}
    const d=r.data||{};
    if(d.async){
      toast("已开始探活 "+(d.total||0)+" 条线路，完成后自动刷新");
      for(let n=0;n<600;n++){
        await new Promise(res=>setTimeout(res,2000));
        const s=await jget("/v/api/ext/subscriptions/probe-status?url="+encodeURIComponent(rec.url));
        const st=s.data||{};
        if(st.status==="running"||st.status==="queued"){
          const cnt=$("subMgCount");
          if(cnt)cnt.textContent="探活中 "+(st.done||0)+"/"+(st.total||0)+" · 存活 "+(st.alive||0);
          continue;
        }
        break;
      }
      await loadSubMgmt();refreshSources().catch(()=>{});
      return;
    }
    toast("探活完成：存活 "+(d.alive||0)+" / 探测 "+(d.probed||0));
    await loadSubMgmt();
  }catch(e){toast(String(e),"fail");}
}
async function subDedupe(){
  toast("正在按线路去重…");
  try{
    const r=await jpost("/v/api/ext/subscriptions/dedupe",{});
    if(r.code===0){const d=r.data||{};toast("去重完成：标记重复 "+(d.marked||0)+" 条，剔除源 "+(d.purged||0)+" 个");await loadSubMgmt();refreshSources().catch(()=>{});}
    else toast(r.msg||"去重失败","fail");
  }catch(e){toast(String(e),"fail");}
}
function subJumpImport(){
  const card=$("subImportCard");if(!card)return;
  card.scrollIntoView({behavior:"smooth",block:"center"});
  const u=$("subUrl");
  if(u&&window.matchMedia&&window.matchMedia("(min-width:761px)").matches)setTimeout(()=>{try{u.focus({preventScroll:true});}catch(err){}},350);
}
async function importSubscription(kind){
  const standalone=$("subStandalone").checked;
  const payload={standalone:standalone};
  payload.refresh_days=parseInt(($("subRefreshDays")?.value||"1"),10)||0;
  if(kind==="url"){
    payload.url=$("subUrl").value.trim();
    if(!payload.url){toast("请填写订阅 URL","fail");return;}
  }
  else{payload.text=$("subText").value.trim();if(!payload.text){toast("请粘贴配置 JSON","fail");return;}}
  // Guard 站点探测可能冷启多个 JVM，统一走后台上报，避免网关 30s 超时中断。
  payload.guard_async=true;
  const out=$("subResult");out.innerHTML='<div class="muted sm">正在解析订阅并探测源，请稍候…</div>';
  try{
    const r=await jpost("/v/api/ext/source/import-subscription",payload);
    if(r.code!==0){out.innerHTML='<div class="hint" style="color:var(--danger)">导入失败：'+esc(r.msg||"")+'</div>';return;}
    let d=r.data||{};
    renderSubResult(d);
    if(d.guard&&d.guard.async&&d.guard.job){
      out.insertAdjacentHTML("beforeend",'<div class="hint sm" id="subGuardWait">订阅已解析，Guard 站点正在后台探测…</div>');
      d.guard=await gnWaitGuardImport(d.guard.job,$("subGuardWait"));
      renderSubResult(d);
    }
    toast("导入完成");
    try{loadAdfilter();}catch(e){}
    try{await refreshSources();}catch(e){}
    try{await loadDrpyMgmt();}catch(e){}
    try{await loadSubMgmt();}catch(e){}
  }catch(e){out.innerHTML='<div class="hint" style="color:var(--danger)">导入出错：'+esc(String(e))+'</div>';}
}
function renderAndroidSubGroup(icon,title,rep,native){
  if(!rep)return "";
  const items=rep.items||[];
  if(!items.length&&!rep.error)return "";
  const okN=items.filter(x=>x.enabled).length;
  let h='<details class="subgrp android-dep"><summary class="subgrp-t" style="cursor:pointer">'
    +icon+' '+title+'　'+items.length+' 个 '+(native
      ?'<span class="tag">已启用 '+okN+'</span>'
      :'<span class="tag off">主线无安卓 · 不导入</span>')+'</summary>';
  if(rep.error)h+='<div class="hint" style="color:var(--danger)">'+esc(rep.error)+'</div>';
  else if(native)h+='<div class="muted sm" style="padding:4px 2px">通过原生探测的站点已登记为固定线路，统一在上方「引擎源列表」管理；其余项保留原因。</div>';
  else h+='<div class="muted sm" style="padding:4px 2px">这些源仅作识别报告，未写入源列表，不计入可用数量；CMS/T4/DRPY 仍按正常流程导入。</div>';
  items.slice(0,60).forEach(it=>{
    const tag=native?(it.enabled?'<span class="tag">已启用</span>':'<span class="tag off" title="'+esc(it.reason||"")+'">未启用</span>'):'<span class="tag off">未导入</span>';
    h+='<div class="subrow android-dep"><span>'+esc(it.name||it.key)+(it.reason?' <span class="muted sm">'+esc(it.reason)+'</span>':'')+'</span>'+tag+'</div>';
  });
  if(items.length>60)h+='<div class="muted sm" style="padding:4px 2px">其余 '+(items.length-60)+' 个同类源同样未导入。</div>';
  return h+'</details>';
}
function renderSubResult(d){
  const cms=d.cms||{},skips=d.skipped_detail||[];
  let h="";
  // 汇总：新增 CMS/T4 与 DRPY 当前就绪分开计数，避免把旧更新项误称“新增”。
  const cmsOk=cms.added||0, t4=d.t4||{}, t4Ok=t4.added||0, dr=d.drpy||{};
  const drOk=(dr.items||[]).filter(x=>x.enabled).length;
  const guardItems=(d.guard&&d.guard.items)||[], cspN=((d.csp&&d.csp.items)||[]).length;
  const guardOk=guardItems.filter(x=>x.enabled).length;
  h+='<div style="margin:8px 0;font-weight:600">共扫描 '+(d.scanned||0)+' 个站点'
    +(d.subscriptions?('（含 '+d.subscriptions+' 个子订阅）'):'')+'，CMS/T4 新增 <b style="color:var(--ok,#3a9)">'+(cmsOk+t4Ok)+'</b> 个，DRPY 当前就绪 <b style="color:var(--ok,#3a9)">'+drOk+'</b> 个。'
    +(guardItems.length?'<span class="muted" style="font-weight:400">Guard 原生已启用 '+guardOk+' / '+guardItems.length+' 个。</span>':'')
    +(cspN?'<span class="muted" style="font-weight:400">另有 '+cspN+' 个 csp 安卓依赖源未导入。</span>':'')+'</div>';
  // 苹果CMS
  if(cms.candidates||cms.added||cms.duplicate){
    h+='<div class="subgrp"><div class="subgrp-t">苹果CMS影视站　新增 '+cmsOk+' · 已存在 '+(cms.duplicate||0)+'</div>';
    (cms.added_names||[]).forEach(n=>{h+='<div class="subrow ok"><span>＋ '+esc(n)+'</span><span class="tag">已启用</span></div>';});
    h+='</div>';
  }
  // T4 选片源
  if(t4.candidates||t4.added||t4.duplicate){
    h+='<div class="subgrp"><div class="subgrp-t">T4 选片源　新增 '+t4Ok+' · 已存在 '+(t4.duplicate||0)+'</div>';
    (t4.added_names||[]).forEach(n=>{h+='<div class="subrow ok"><span>＋ '+esc(n)+'</span><span class="tag">已启用</span></div>';});
    h+='</div>';
  }
  // 远程 DRPY
  if(dr && dr.skipped_build){
    h+='<div class="hint" style="margin:10px 0">订阅中含远程 JS 爬虫，但当前为公开构建（无 Node 运行时），已跳过。</div>';
  } else if(dr && (dr.items||[]).length){
    h+='<div class="subgrp"><div class="subgrp-t">远程 JS 爬虫（DRPY）　就绪并启用 '+drOk+' / '+dr.items.length+'</div>';
    dr.items.forEach(it=>{
      const state=it.enabled?'<span class="tag">已启用</span>'
        :'<span class="tag warn">脚本未就绪</span>';
      h+='<div class="subrow"><span>'+esc(it.name||it.key)+'</span>'+state+'</div>';
    });
    h+='<div class="muted sm" style="padding:4px 2px">脚本若 401/下载失败，可在下方「已导入的远程 JS 爬虫」处重试。</div></div>';
  }
  if(dr && dr.error){h+='<div class="hint" style="color:var(--danger)">远程JS导入失败：'+esc(dr.error)+'</div>';}
  h+=renderAndroidSubGroup('','Guard 加固源',d.guard,true);
  h+=renderAndroidSubGroup('','普通 csp_ 爬虫',d.csp,false);
  // 跳过
  if(skips.length){
    h+='<details class="subgrp" style="margin-top:8px"><summary class="subgrp-t" style="cursor:pointer">跳过 '+ (d.skipped||skips.length) +' 个（网盘/直播/无法识别/探测失败）</summary>';
    const by={};skips.forEach(s=>{const r=s.reason||"其他";(by[r]=by[r]||[]).push(s.name);});
    Object.keys(by).forEach(r=>{h+='<div class="subrow muted"><span>'+esc(by[r].slice(0,10).join("、"))+(by[r].length>10?" 等":"")+'</span><span class="tag">'+esc(r)+'</span></div>';});
    h+='</details>';
  }
  $("subResult").innerHTML=h;
}
// ---------- 已导入普通爬虫源管理 ----------
async function delSource(id,name){
  const src=(CFG.sources||[]).find(s=>s.id===id)||{};
  if(src.builtin){
    if(!await uiConfirm({title:"确认隐藏",body:"「"+name+"」是内置源。隐藏后不再参与搜索/播放，但随时可在本页「恢复内置源」找回。确定隐藏？"}))return;
    const r=await jpost("/v/api/ext/source/hide",{id});
    if(r.code===0){toast("已隐藏内置源");await refreshSources();}else toast(r.msg||"隐藏失败","fail");
    return;
  }
  if(!await uiConfirm({title:"确认删除",body:"确定删除资源站「"+name+"」？该源及其配置会被移除。",danger:true}))return;
  const r=await jpost("/v/api/ext/source/delete",{id});
  if(r.code===0){toast("已删除");await refreshSources();}else toast(r.msg||"删除失败","fail");
}
async function restoreBuiltin(){
  const r=await jpost("/v/api/ext/source/restore",{});
  if(r.code===0){toast("已恢复内置源");await refreshSources();}else toast("失败","fail");
}

/* ---------- CMS 源导入 / 导出 ---------- */
function exportCmsSources(){
  try{
    // Keep the click inside the user gesture and let the browser handle the
    // attachment URL directly. An async fetch + blob download is rejected by
    // mobile WebViews (issue #194 "下载失败").
    const a=document.createElement("a");
    a.href="/v/api/ext/source/export?download=1";
    a.download="fnmedia-cms-sources.json";
    document.body.appendChild(a);a.click();
    setTimeout(()=>a.remove(),1000);
    toast("已开始下载 CMS 源（仅含当前列表可见的手动 CMS 源）");
  }catch(e){toast("导出失败："+e.message,"fail");}
}
async function importCmsFile(input){
  const f=input.files&&input.files[0];if(!f)return;
  try{
    const text=await f.text();let data;
    try{data=JSON.parse(text);}catch(_){toast("文件不是合法 JSON","fail");input.value="";return;}
    const body=Array.isArray(data)?{sources:data}:data;
    const r=await jpost("/v/api/ext/source/import-file",body);
    if(r.code===0){const d=r.data||{};
      toast(`导入完成：新增 ${d.added}，已存在跳过 ${d.skipped}，忽略非CMS ${d.ignored_noncms}`);
      await loadStatus();renderSources();
    }else toast(r.msg||"导入失败","fail");
  }catch(e){toast("导入失败："+e.message,"fail");}
  finally{input.value="";}
}

/* ---------- 搜索设置 / 噪音词 / 缓存 ---------- */
async function loadCacheStatus(){
  const box=$("cacheGrid");if(!box)return;
  try{
    const r=await jget("/v/api/ext/cache"),d=r.data||{};
    const fmtB=n=>n>=1048576?(n/1048576).toFixed(2)+" MB":(n>=1024?(n/1024).toFixed(1)+" KB":n+" B");
    const items=[
      ["titles","在线资源缓存",d.titles&&(fmtB(d.titles.bytes)+" · "+d.titles.entries+" 条"),"清后将重启服务"],
      ["charts","热门榜单缓存",d.charts&&fmtB(d.charts.bytes),"后台自动重抓"],
      ["catalog","海量库分类/分页",d.catalog&&(d.catalog.routes+" 路由 · "+d.catalog.pages+" 分页"),"下次浏览重建"],
      ["search","搜索结果内存缓存",d.search&&(d.search.entries+" 条"),"即时清空不重启"],
      ["health","源健康画像",d.health&&(d.health.entries+" 源"),"清空后重新画像"],
    ];
    box.innerHTML=items.map(([k,label,val,note])=>`<div class="cache-item">
      <div class="cn">${label}</div><div class="cv">${val||"-"}<br><span style="opacity:.7">${note}</span></div>
      <button class="small danger" style="width:100%" onclick="clearCaches(this)" data-key="${esc(k)}">清除</button></div>`).join("");
  }catch(e){box.innerHTML='<div class="muted sm">读取失败</div>';}
}
async function clearCaches(targets){
  if(targets&&targets.dataset)targets=[targets.dataset.key];
  const labels={titles:"在线资源缓存（会重启服务）",charts:"热门榜单",catalog:"海量库",search:"搜索缓存",health:"源健康画像"};
  const names=targets.map(t=>labels[t]||t).join("、");
  if(!await uiConfirm({title:"确认清空",body:"确定清除："+names+" ？",danger:true}))return;
  const r=await jpost("/v/api/ext/cache/clear",{targets});
  if(r.code===0){toast(r.msg||"已清除");
    if((r.data||{}).restart)setTimeout(()=>location.reload(),1800);
    else setTimeout(loadCacheStatus,600);
  }else toast(r.msg||"清除失败","fail");
}
function renderKw(){
  $("kwN").textContent="（共 "+KWS.length+" 个）";
  $("kwChips").innerHTML=KWS.map((k,i)=>`<span class="chip">${esc(k)}<b data-i="${i}" title="删除">×</b></span>`).join("");
  $("kwChips").querySelectorAll("b").forEach(b=>b.onclick=()=>{KWS.splice(+b.dataset.i,1);saveKw();});
}
async function saveKw(){
  const r=await jpost("/v/api/ext/junk-keywords",{keywords:KWS});
  if(r.code===0){KWS=r.data.junk_keywords;CFG.junk_keywords=KWS.slice();renderKw();toast("关键词已保存");}
  else toast(r.msg||"保存失败","fail");
}
async function addKw(){
  const v=$("kwAdd").value.trim();if(!v)return;
  v.split(/[,，、\s]+/).filter(Boolean).forEach(k=>{if(!KWS.includes(k))KWS.push(k);});
  $("kwAdd").value="";await saveKw();
}
function toggleKwEdit(){const box=$("kwEdit");const show=box.style.display==="none";
  box.style.display=show?"block":"none";if(show)$("kwArea").value=KWS.join("\n");}
async function applyKwText(){
  KWS=$("kwArea").value.split(/[,，、\n\r;；\s]+/).map(s=>s.trim()).filter(Boolean).filter((k,i,a)=>a.indexOf(k)===i);
  $("kwEdit").style.display="none";await saveKw();
}
async function resetKw(){
  if(!await uiConfirm({title:"确认恢复",body:"恢复为默认关键词列表？"}))return;
  const r=await jpost("/v/api/ext/junk-keywords",{reset:true});
  if(r.code===0){KWS=r.data.junk_keywords;CFG.junk_keywords=KWS.slice();renderKw();$("kwEdit").style.display="none";toast("已恢复默认");}
  else toast("失败","fail");
}
async function saveCfg(){
  const body={max_per_keyword:parseInt($("maxn").value)||12,filter_junk:$("junk").checked,online_first:$("onlineFirst").checked,search_line_wall:$("searchWall").checked};
  const r=await jpost("/v/api/ext/config",body);
  if(r.code===0){toast("已保存");Object.assign(CFG,body);}else toast("保存失败 "+r.msg,"fail");
}
function playTab(name){
  const page=document.getElementById("page-playback"); if(!page) return;
  page.querySelectorAll(".play-panel").forEach(el=>el.classList.toggle("on", el.getAttribute("data-play-panel")===name));
  page.querySelectorAll("#playTabs [data-tab]").forEach(el=>el.classList.toggle("on", el.getAttribute("data-tab")===name));
  try{page.scrollIntoView({behavior:"smooth",block:"start"});}catch(e){}
}
window.playTab=playTab;
function segPresetFill(){
  const set=(id,v)=>{const el=document.getElementById(id); if(el) el.value=v;};
  const chk=(id,v)=>{const el=document.getElementById(id); if(el) el.checked=!!v;};
  chk("segPrefetch",true); set("segPrefetchAhead",3); set("segPrefetchConcurrency",2);
  set("segPrefetchCacheMb",128); set("segPrefetchTtl",120);
  chk("segPrefetchDisk",true); set("segPrefetchDiskMb",2048); set("segPrefetchDiskTtl",86400);
  chk("segPrefetchEpisode",true); set("segPrefetchEpisodeLimit",0);
  const msg=document.getElementById("segPresetMsg"); if(msg) msg.textContent="已填入推荐值并保存";
  if(typeof toast==="function") toast("已填入推荐预加载值");
}
window.segPresetFill=segPresetFill;
async function saveLines(){
  const body={line_fastest:$("lineFastest").checked,
    line_fastest_max:Math.max(2,Math.min(12,parseInt($("fastestMax").value)||6)),
    line_fastest_timeout:Math.max(1,Math.min(10,parseFloat($("fastestTimeout").value)||4)),
    line_autofail:$("lineAutofail").checked,
    wall_preresolve_enabled:$("wallPreresolve").checked,
    linepredict_enabled:$("linepredict").checked,
    ios_next_preload_enabled:$("iosNextPreload").checked,
    seg_prefetch_enabled:$("segPrefetch").checked,
    seg_prefetch_ahead:Math.max(1,Math.min(8,parseInt($("segPrefetchAhead").value)||3)),
    seg_prefetch_concurrency:Math.max(1,Math.min(8,parseInt($("segPrefetchConcurrency").value)||2)),
    seg_prefetch_cache_mb:Math.max(8,Math.min(1024,parseInt($("segPrefetchCacheMb").value)||128)),
    seg_prefetch_cache_ttl_sec:Math.max(10,Math.min(600,parseFloat($("segPrefetchTtl").value)||120)),
    seg_prefetch_disk_enabled:$("segPrefetchDisk").checked,
    seg_prefetch_disk_mb:Math.max(64,Math.min(8192,parseInt($("segPrefetchDiskMb").value)||2048)),
    seg_prefetch_disk_ttl_sec:Math.max(60,Math.min(604800,parseFloat($("segPrefetchDiskTtl").value)||86400)),
    seg_prefetch_episode_enabled:$("segPrefetchEpisode").checked,
    seg_prefetch_episode_limit:Math.max(0,Math.min(2000,parseInt($("segPrefetchEpisodeLimit").value)||0)),
    direct_play_enabled:$("directPlay").checked};
  const r=await jpost("/v/api/ext/config",body);
  if(r.code===0){toast("已保存");Object.assign(CFG,body);}else toast("保存失败 "+r.msg,"fail");
}
async function loadOnline(){
  const kw=$("kw").value.trim();
  const r=await jget("/v/api/ext/online?limit=500"+(kw?("&q="+encodeURIComponent(kw)):""));
  const list=r.data||[];$("cacheN").textContent=list.length;
  const tb=$("rows");
  if(!list.length){tb.innerHTML='<tr><td colspan="3" class="muted">暂无，先去飞牛搜索任意中文片名</td></tr>';return;}
  tb.innerHTML=list.map(x=>`<tr><td><div style="font-weight:500">${esc(x.title)}</div>
    <div class="meta">${esc(x.year||"")} ${esc(x.area||"")} · ${esc(x.remarks||"")}</div></td>
    <td>${esc(x.provider)}</td><td>${x.episodes}</td></tr>`).join("");
}

/* ---------- 网盘账号原生卡片（夸克 / UC / 阿里 / 百度 / 迅雷，替代内嵌 iframe） ---------- */
const PAN_META={quark:{name:"夸克网盘",tip:"用夸克网盘 App「扫一扫」；若跳到下载页请改用 Cookie 导入"},
                uc:{name:"UC 网盘",tip:"用 UC 网盘 App 扫码并在手机上确认"},
                aliWeb:{name:"阿里云盘 · 网页态",tip:"网页态凭据管「转存他人分享 + 取原画直链」：用阿里云盘 App 扫码并在手机上确认"},
                aliOpen:{name:"阿里云盘 · 开放平台",tip:"开放平台 OAuth 管「读取/管理自己盘」：用阿里云盘 App 扫码授权"},
                baidu:{name:"百度网盘",tip:"粘贴 pan.baidu.com 的 Cookie（至少包含 BDUSS、STOKEN）；登录后可转存分享并原画播放"},
                xunlei:{name:"迅雷云盘",tip:"用迅雷 App「扫一扫」并在手机上确认；也可粘贴 refresh_token 导入"},
                p115:{name:"115 网盘",tip:"用 115 App 扫码（可在登录窗切换网页端/电视端/小程序）；登录后可转存分享并原画播放"},
                guangya:{name:"光鸭云盘",tip:"用光鸭 App 扫码或设备码授权；登录后转存分享原画播放"}};
const PAN_ROUTE={quark:"",uc:"uc/",aliWeb:"ali/",aliOpen:"ali/",baidu:"baidu/",xunlei:"xunlei/",p115:"p115/",guangya:"guangya/"};
let PAN_STATUS=null,PAN_CUR="quark",PAN_TIMER=null,PAN_LAST=null,PAN_DEADLINE=0;
const panApi=(k)=>{const r=PAN_ROUTE[k];return r===undefined?"":("/v/api/ext/pan/"+r);};
const panIsAliWeb=(k)=>k==="aliWeb";
const panStartUrl=(k)=>panIsAliWeb(k)?"/v/api/ext/pan/ali/webqr/start":panApi(k)+"qr/start";
const panPollUrl=(k)=>panIsAliWeb(k)?"/v/api/ext/pan/ali/webqr/poll":panApi(k)+"qr/poll";
function panFmtSize(n){n=Number(n)||0;if(!n)return"0";if(n>=1073741824)return(n/1073741824).toFixed(2)+" GB";if(n>=1048576)return(n/1048576).toFixed(1)+" MB";return(n/1024).toFixed(0)+" KB";}
function panFmtAge(s){s=Number(s)||0;if(s<=0)return"刚写入";if(s<3600)return Math.round(s/60)+" 分钟前";if(s<86400)return Math.round(s/3600)+" 小时前";return Math.round(s/86400)+" 天前";}
function panRenderCards(){
  const logins=(PAN_STATUS&&PAN_STATUS.logins)||{};
  const ali=logins.ali||{};
  const aliTs=ali.saved_ts?(" · 登录于 "+new Date(ali.saved_ts*1000).toLocaleString()):"";
  Object.keys(PAN_META).forEach(k=>{
    const card=$("panCard-"+k);if(!card)return;
    if(k==="aliWeb"){
      const ok=!!ali.can_share_transfer;
      card.innerHTML='<div class="card-title">'+PAN_META[k].name+' <span class="pill '+(ok?"on":"off")+'">'+(ok?"已登录":"未登录")+'</span></div>'
        +'<p class="card-sub">'+(ok?esc(ali.nickname||ali.uid||"已授权"):"未登录")+(ok?aliTs:"")+'</p>'
        +'<p class="card-sub">网页态凭据负责「转存他人分享 + 取原画直链」；与开放平台凭据并存、互不覆盖。</p>'
        +'<div class="btn-row"><button class="primary small" onclick="panOpen(\'aliWeb\')">'+(ok?"网页态·重新扫码":"网页扫码")+'</button>'
        +'<button class="small" onclick="panLogout(\'aliWeb\')" '+(ok?"":"disabled")+'>退出登录</button></div>';
      return;
    }
    if(k==="aliOpen"){
      const ok=!!ali.has_cred;
      card.innerHTML='<div class="card-title">'+PAN_META[k].name+' <span class="pill '+(ok?"on":"off")+'">'+(ok?"已授权":"未授权")+'</span></div>'
        +'<p class="card-sub">'+(ok?esc(ali.nickname||ali.uid||"已授权"):"未授权")+'</p>'
        +'<p class="card-sub">开放平台 OAuth 负责「读取/管理自己盘」；自有应用可填 client_id/secret。</p>'
        +'<div class="btn-row"><button class="primary small" onclick="panOpen(\'aliOpen\')">'+(ok?"开放平台·重新授权":"扫码授权")+'</button>'
        +'<button class="small" onclick="panLogout(\'aliOpen\')" '+(ok?"":"disabled")+'>退出登录</button></div>'
        +'<label class="fld">自有应用 client_id（可选，不填用内置公开应用）</label>'
        +'<input type="text" id="aliOpenCid" placeholder="open.alipan.com 创建网页应用后获得" autocomplete="off"/>'
        +'<label class="fld">client_secret</label>'
        +'<input type="text" id="aliOpenCsec" placeholder="自建应用才有" autocomplete="off"/>'
        +'<div class="btn-row"><button class="small" onclick="panCredSave()">保存应用凭据</button></div>'
        +'<div class="hint" id="aliOpenLog" style="min-height:18px"></div>';
      return;
    }
    const info=logins[k]||{};const ok=!!info.logged_in;
    const acct=ok?esc(info.nickname||info.uid||"已授权")
      :(k==="baidu"?"未登录，请用 Cookie 登录"
        :(k==="xunlei"?"未登录，扫码或粘贴 refresh_token"
          :"未登录，扫码或用 Cookie 导入"));
    const ts=info.saved_ts?(" · 登录于 "+new Date(info.saved_ts*1000).toLocaleString()):"";
    const ckOnly=(k==="baidu");
    card.innerHTML='<div class="card-title">'+PAN_META[k].name+' <span class="pill '+(ok?"on":"off")+'">'+(ok?"已登录":"未登录")+'</span></div>'
      +'<p class="card-sub">'+acct+ts+'</p>'
      +'<div class="btn-row">'
      +'<button class="primary small" onclick="panOpen(\''+k+'\')">'+(ckOnly?(ok?"更新 Cookie":"Cookie 登录"):(ok?"重新扫码":"扫码登录"))+'</button>'
      +'<button class="small" onclick="panLogout(\''+k+'\')" '+(ok?"":"disabled")+'>退出登录</button>'
      +'</div>';
  });
}
async function panLoadStatus(){
  try{const r=await jget("/v/api/ext/pan/status");PAN_STATUS=(r.data||{});}catch(e){PAN_STATUS={};}
  panRenderCards();
}
async function panOpen(k){
  PAN_CUR=k;PAN_LAST=null;PAN_DEADLINE=0;
  const web=panIsAliWeb(k),baidu=(k==="baidu"),xunlei=(k==="xunlei");
  $("panQrTitle").textContent=PAN_META[k].name+" · "+(baidu?"Cookie 登录":(web?"网页扫码":"扫码授权"));
  $("panQrHint").textContent=PAN_META[k].tip;
  $("panQrLog").textContent=baidu?"请粘贴 Cookie 后点「保存 Cookie」":"正在生成二维码…";
  $("panQrImg").style.display="none";$("panQrImg").removeAttribute("src");
  $("panQrCookie").value="";
  const showCookie=(k==="quark"||k==="uc"||web||baidu||xunlei);
  const ck=$("panQrCookie"),ckl=$("panQrCkLabel"),save=$("panQrSaveBtn");
  if(ck)ck.style.display=showCookie?"":"none";
  if(ckl){ckl.style.display=showCookie?"":"none";ckl.textContent=baidu?"粘贴百度网盘 Cookie（至少含 BDUSS、STOKEN）":(xunlei?"或粘贴迅雷 refresh_token 导入":(web?"或粘贴网页态 refresh_token":"或粘贴 Cookie 导入"));}
  if(save){save.style.display=showCookie?"":"none";save.textContent=baidu?"保存 Cookie":(xunlei?"保存 refresh_token":(web?"保存 refresh_token":"保存 Cookie"));}
  $("panQrMask").classList.add("show");
  clearInterval(PAN_TIMER);
  if(baidu)return;
  try{
    const j=await jpost(panStartUrl(k),{});
    if(j.code!==0){$("panQrLog").textContent="生成失败（code="+j.code+"）："+(j.msg||"未知错误");return;}
    PAN_LAST=j.data||{};
    if(PAN_LAST.qr_png){$("panQrImg").src=PAN_LAST.qr_png;$("panQrImg").style.display="block";$("panQrLog").textContent="请用手机扫码确认";}
    else if(PAN_LAST.qr_text){$("panQrLog").innerHTML='二维码图片未下发，可复制链接在手机浏览器打开：<br><span class="mono">'+esc(PAN_LAST.qr_text)+'</span>';}
    else{$("panQrLog").textContent="未拿到二维码（响应缺少 qr_png / qr_text）";return;}
    PAN_DEADLINE=Date.now()+120000;
    PAN_TIMER=setInterval(panPollOnce,2500);
  }catch(e){$("panQrLog").textContent="生成失败："+(e&&e.message||e);}
}
async function panPollOnce(){
  if(!PAN_LAST)return;
  if(PAN_DEADLINE&&Date.now()>PAN_DEADLINE){clearInterval(PAN_TIMER);PAN_TIMER=null;$("panQrLog").textContent="二维码已超过 120 秒未确认，请重新点一次";return;}
  try{
    const web=panIsAliWeb(PAN_CUR);
    const p=await jpost(panPollUrl(PAN_CUR),web?{}:PAN_LAST);
    const pd=p.data||{};const st=pd.status;
    if(st==="success"){clearInterval(PAN_TIMER);PAN_TIMER=null;$("panQrLog").textContent="登录成功 ✓ "+(pd.nickname||"");toast(PAN_META[PAN_CUR].name+(web?" 转存凭据已保存":" 已授权"));panLoadStatus();setTimeout(closePanQr,900);}
    else if(st==="scanned"){$("panQrLog").textContent="已扫码，请在手机上确认…";}
    else if(st==="expired"){clearInterval(PAN_TIMER);PAN_TIMER=null;$("panQrLog").textContent="二维码已过期，请重新点一次";}
    else if(st==="error"){clearInterval(PAN_TIMER);PAN_TIMER=null;$("panQrLog").textContent="失败（code="+(p.code||0)+"）："+(pd.msg||p.msg||"扫码异常");}
  }catch(e){}
}
function closePanQr(){clearInterval(PAN_TIMER);PAN_TIMER=null;const m=$("panQrMask");if(m)m.classList.remove("show");}
async function panCredSave(){
  const cid=($("aliOpenCid")||{}).value||"",csec=($("aliOpenCsec")||{}).value||"";
  const cid2=cid.trim(),csec2=csec.trim();
  const log=$("aliOpenLog");
  if(!cid2||!csec2){if(log)log.textContent="应用凭据需要 client_id 与 client_secret 同时填写（不填则用内置公开应用，不需要保存）";return;}
  if(log)log.textContent="保存中…";
  try{const r=await jpost("/v/api/ext/pan/ali/cred",{client_id:cid2,client_secret:csec2});
    if(log)log.textContent=r.code===0?"应用凭据已保存 ✓":("保存失败（code="+r.code+"）："+(r.msg||""));
    if(r.code===0)panLoadStatus();
  }catch(e){if(log)log.textContent="保存失败："+(e&&e.message||e);}
}
async function panCookieSave(){
  const ck=$("panQrCookie").value.trim();
  const web=panIsAliWeb(PAN_CUR),xunlei=(PAN_CUR==="xunlei"),baidu=(PAN_CUR==="baidu");
  if(!ck){$("panQrLog").textContent=(web||xunlei)?"请先粘贴 refresh_token":(baidu?"请先粘贴百度网盘 Cookie":"请先粘贴 Cookie");return;}
  $("panQrLog").textContent="校验中…";
  try{
    const r=await jpost(web?"/v/api/ext/pan/ali/webtoken":panApi(PAN_CUR)+"cookie",web?{token:ck}:{cookie:ck});
    if(r.code===0){$("panQrLog").textContent="保存成功 ✓ "+((r.data||{}).nickname||"");toast(PAN_META[PAN_CUR].name+((web||xunlei)?" refresh_token 已保存":" 凭据已保存"));$("panQrCookie").value="";panLoadStatus();setTimeout(closePanQr,900);}
    else $("panQrLog").textContent="失败（code="+r.code+"）："+(r.msg||"凭据无效");
  }catch(e){$("panQrLog").textContent="失败："+(e&&e.message||e);}
}
async function panLogout(k){
  // 两张阿里卡共用服务端 key=ali；但 PAN_ROUTE 里没有 "ali" 这个键，
  // 走 panApi("ali") 会得到 "" ⇒ 打到夸克的 /pan/logout。这里显式拼基址。
  const base=(k==="aliWeb"||k==="aliOpen")?"/v/api/ext/pan/ali/":panApi(k);
  if(!await uiConfirm({title:"确认退出",body:"确认退出 "+PAN_META[k].name+" 登录？退出后该网盘线路会提示未授权。",danger:true}))return;
  try{const r=await jpost(base+"logout",{});toast(r.code===0?"已退出 "+PAN_META[k].name:"退出失败："+(r.msg||""));}catch(e){toast("退出失败","fail");}
  panLoadStatus();
}
async function panLoadCache(){
  const rows=$("panCacheRows"),hint=$("panCacheHint"),pill=$("panCachePill");
  if(!rows)return;
  try{
    const r=await jget("/v/api/ext/pan/cache");const d=r.data||{};
    const caches=d.caches||{};const names={quark:"夸克",uc:"UC",ali:"阿里云盘"};
    const keys=Object.keys(caches);
    if(!keys.length){rows.innerHTML='<tr><td colspan="4" class="muted">当前网盘模块未提供缓存账本</td></tr>';}
    else{
      rows.innerHTML=keys.map(k=>{const c=caches[k]||{};
        if(c.error)return '<tr><td>'+esc(names[k]||k)+'</td><td colspan="3" class="muted">读取失败：'+esc(c.error)+'</td></tr>';
        return '<tr><td>'+esc(names[k]||k)+'</td><td>'+(Number(c.count)||0)+'</td><td>'+panFmtSize(c.size)+'</td><td>'+panFmtAge(c.oldest_age)+'</td></tr>';
      }).join("");
    }
    const total=keys.reduce((a,k)=>a+(Number((caches[k]||{}).count)||0),0);
    if(pill){pill.textContent=total+" 条";pill.className="pill "+(total?"warn":"off");}
    if(hint)hint.textContent="自动清理："+(d.cleanup_enabled?"开启":"关闭")+" · 保留 "+(d.ttl_hours||"-")+" 小时 · 每 "+(d.interval_hours||"-")+" 小时检查一次";
  }catch(e){
    if(rows)rows.innerHTML='<tr><td colspan="4" class="muted">读取失败：'+esc(String((e&&e.message)||e))+'</td></tr>';
  }
}
async function panCleanCache(){
  if(!await uiConfirm({title:"确认删除",body:"清理过期转存缓存？只删除我们缓存的转存文件，不影响网盘里你自己的文件。",danger:true}))return;
  try{const r=await jpost("/v/api/ext/pan/cache/clean",{});
    toast(r.code===0?"缓存清理已执行":"清理失败："+(r.msg||""));
  }catch(e){toast("清理失败","fail");}
  panLoadCache();
}

/* ---------- PanSou 盘搜（二级线路墙网盘高清来源） ---------- */
let PS_HAS_URL=false;
function renderPansouUrlState(){
  const inp=$("psUrl"),clear=$("psClearUrl"),state=$("psUrlState");
  if(!inp)return;
  inp.value="";inp.placeholder=PS_HAS_URL?"已配置服务地址；输入新地址以替换（留空保持）":"输入新服务地址；留空保持未配置";
  if(clear)clear.disabled=!PS_HAS_URL;
  if(state)state.textContent=(PS_HAS_URL?"PanSou 地址已配置":"PanSou 地址未配置")+"；地址与凭据不回显。";
}
async function loadPansou(){
  const card=$("pansouCard");
  if(!card)return;
  try{
    const r=await jget("/v/api/ext/pansou/config");
    const d=r.data||{};
    if(d.supported===false){card.style.display="none";return;}
    card.style.display="";
    $("psEnabled").checked=!!d.enabled;
    PS_HAS_URL=!!d.has_url;renderPansouUrlState();
    const types=(d.cloud_types||"quark,uc,aliyun,115,guangya").split(",").map(x=>x.trim()).filter(Boolean);
    $$(".ps-cloud").forEach(cb=>{cb.checked=types.includes(cb.value);});
    // 网盘登录态提示：三家全未登录时高亮，引导去下方扫码登录
    const login=d.pan_logged_in||{};
    const nameMap={quark:"夸克",uc:"UC",ali:"阿里云盘",p115:"115",guangya:"光鸭"};
    const stateTxt=Object.keys(nameMap).map(k=>`${nameMap[k]}:${login[k]?"已登录":"未登录"}`).join("　");
    const stateEl=$("psLoginState");if(stateEl)stateEl.textContent=stateTxt;
    const anyLogin=Object.values(login).some(Boolean);
    const warn=$("psLoginWarn");if(warn)warn.style.display=anyLogin?"none":"block";
  }catch(e){console.error("loadPansou",e);}
}
async function savePansou(){
  const msg=$("psMsg");
  try{
    const cloud=$$(".ps-cloud").filter(cb=>cb.checked).map(cb=>cb.value);
    if(!cloud.length){msg.textContent="至少选择一种可原画网盘";msg.style.color="var(--err)";return;}
    const url=$("psUrl").value.trim(),body={enabled:$("psEnabled").checked,cloud_types:cloud.join(",")};
    if(url)body.url=url;
    const r=await jpost("/v/api/ext/pansou/config",body);
    if(r.code===0){const d=r.data||{};if(typeof d.has_url==="boolean")PS_HAS_URL=d.has_url;else if(url)PS_HAS_URL=true;
      renderPansouUrlState();msg.textContent=url?"已保存新地址与配置":"已保存，原地址保持不变";msg.style.color="var(--ok)";toast("PanSou 配置已保存");}
    else{msg.textContent=r.msg||"保存失败";msg.style.color="var(--err)";}
  }catch(e){msg.textContent="请求失败："+e;msg.style.color="var(--err)";}
}
async function clearPansouUrl(){
  if(!await uiConfirm({title:"确认清空",body:"确定清空 PanSou 服务地址？清空前请确认不再需要该线路。",danger:true}))return;
  const msg=$("psMsg");
  try{
    const r=await jpost("/v/api/ext/pansou/config",{clear_url:true});
    if(r.code===0){PS_HAS_URL=false;renderPansouUrlState();msg.textContent="PanSou 地址已清空";msg.style.color="var(--ok)";}
    else{msg.textContent=r.msg||"清空失败";msg.style.color="var(--err)";}
  }catch(e){msg.textContent="请求失败："+e;msg.style.color="var(--err)";}
}
async function testPansou(){
  const msg=$("psMsg");
  try{
    msg.textContent="测试中…";msg.style.color="var(--muted,#6b7280)";
    const url=$("psUrl").value.trim(),body={};if(url)body.url=url;
    const r=await jpost("/v/api/ext/pansou/test",body);
    const d=r.data||{};
    if(r.code===0&&d.ok){msg.textContent="连接成功（搜索 total="+d.total+"）";msg.style.color="var(--ok)";}
    else{msg.textContent=r.msg||"连接失败";msg.style.color="var(--err)";}
  }catch(e){msg.textContent="请求失败："+e;msg.style.color="var(--err)";}
}


/* ---------- 资源站取源代理（搜索/分类/测速，视频流仍直连） ---------- */
function initSrcProxy(){
  const configured=!!(CFG&&CFG.has_source_proxy);
  const en=$("srcProxyEnable"),inp=$("srcProxyUrl"),sb=$("srcProxySaveBtn"),cb=$("srcProxyClearBtn"),msg=$("srcProxyMsg");
  if(!en)return;
  inp.value="";inp.placeholder=configured?"已配置代理；输入新地址以替换":"输入新代理地址";
  en.checked=configured;inp.disabled=!en.checked;sb.disabled=!en.checked;cb.disabled=!configured;
  msg.textContent=configured?"取源请求按下方模式决定是否经代理；地址与凭据不回显，视频流仍直连":"当前未设代理（全部直连）";
  msg.style.color="";renderSrcProxyMode();
}
const SRC_MODE_HINT={
  auto:"智能：默认直连；只有直连失败的资源站自动切代理，其它站保持直连。",
  on:"始终走代理：所有资源站搜索/分类/测速/解析都经代理，视频流仍直连。",
  off:"全部直连：忽略已配置的代理地址。"
};
function renderSrcProxyMode(){
  const mode=(CFG&&CFG.source_proxy_mode)||"auto",seg=$("srcProxyMode"),hint=$("srcProxyModeHint");
  if(!seg)return;
  seg.querySelectorAll("button").forEach(b=>b.classList.toggle("active",b.dataset.mode===mode));
  if(hint)hint.textContent=SRC_MODE_HINT[mode]||SRC_MODE_HINT.auto;
}
async function setSrcProxyMode(mode){
  const inp=$("srcProxyUrl"),proxy=inp.value.trim(),body={mode};
  if(proxy)body.proxy=proxy;
  const r=await jpost("/v/api/ext/source-proxy",body);
  if(r.code===0){const d=r.data||{};CFG.source_proxy_mode=d.mode||mode;
    if(typeof d.has_proxy==="boolean")CFG.has_source_proxy=d.has_proxy;else if(proxy)CFG.has_source_proxy=true;
    if(proxy)inp.value="";renderSrcProxyMode();
    toast({auto:"已切换为智能模式",on:"已切换为始终走代理",off:"已切换为全部直连"}[mode]);
  }else toast(r.msg||"切换失败","fail");
}
function onSrcProxyToggle(){
  const en=$("srcProxyEnable"),inp=$("srcProxyUrl"),sb=$("srcProxySaveBtn");
  inp.disabled=!en.checked;sb.disabled=!en.checked;if(en.checked)inp.focus();
}
async function saveSrcProxy(test){
  const inp=$("srcProxyUrl"),msg=$("srcProxyMsg"),proxy=inp.value.trim();
  if(!proxy){toast("请填写代理地址，或点清空直连","fail");return;}
  msg.textContent="保存并测试资源站连通性…";msg.style.color="";
  try{
    const mode=(CFG&&CFG.source_proxy_mode)||"auto";
    const r=await jpost("/v/api/ext/source-proxy",{proxy,mode});
    if(r.code!==0){msg.textContent="未保存："+(r.msg||"格式错误");msg.style.color="var(--err)";return;}
    const d=r.data||{};
    CFG.has_source_proxy=d.has_proxy!==false;CFG.source_proxy_mode=d.mode||mode;
    inp.value="";$("srcProxyEnable").checked=true;renderSrcProxyMode();
    if(test){msg.textContent=d.test_ok?("✓ 已保存，经代理测速成功（"+(d.test_msg||"")+"）")
      :("已保存，但经代理测速失败："+(d.test_msg||"可稍后在资源站页测速"));
      msg.style.color=d.test_ok?"var(--ok)":"var(--warn)";
    }else msg.textContent="已保存";
    $("srcProxyClearBtn").disabled=false;toast("源代理已保存");
  }catch(e){msg.textContent="请求失败："+String(e);msg.style.color="var(--err)";}
}
async function clearSrcProxy(){
  if(!await uiConfirm({title:"确认清空",body:"清空资源站代理地址并全部直连？",danger:true}))return;
  const r=await jpost("/v/api/ext/source-proxy",{clear:true,mode:"off"});
  if(r.code===0){CFG.has_source_proxy=false;CFG.source_proxy_mode="off";
    $("srcProxyUrl").value="";$("srcProxyEnable").checked=false;
    $("srcProxyUrl").disabled=true;$("srcProxySaveBtn").disabled=true;$("srcProxyClearBtn").disabled=true;
    renderSrcProxyMode();$("srcProxyMsg").textContent="已清空，当前直连";toast("已清空代理");
  }else toast(r.msg||"失败","fail");
}

/* ---------- 问题反馈 ---------- */
function feedbackText(){
  const ver=(STATUS&&STATUS.version)||"未知";
  const ua=navigator.userAgent||"";
  const lines=[
    "版本："+ver,
    "页面："+(location&&location.href||""),
    "UA："+ua,
    "语言："+(navigator.language||""),
    "平台："+(navigator.platform||""),
    "时间："+new Date().toISOString(),
  ];
  return lines.join("\n");
}
let FB_TIMER=null,FB_LAST=null;
function fbWhen(s){
  if(!s)return "—";
  const d=new Date(s);
  if(isNaN(d.getTime()))return s;
  return d.toLocaleString("zh-CN",{month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit"});
}
function renderFeedback(d){
  const list=$("fbList");if(!list)return;
  const issues=Array.isArray(d.issues)?d.issues:[];
  list.textContent="";
  if(!issues.length){
    const empty=document.createElement("div");
    empty.className="fb-empty";
    empty.textContent=(d.stale?"反馈池暂时不可达，稍后自动重试。":"反馈池暂无新问题，提交后会在这里实时出现。");
    list.appendChild(empty);
  }else{
    issues.forEach(it=>{
      const a=document.createElement("a");
      a.className="fb-item";a.href=it.html_url||"#";a.target="_blank";a.rel="noopener";
      const num=document.createElement("span");num.className="fb-num";num.textContent="#"+it.number;
      const main=document.createElement("span");main.className="fb-main";
      const name=document.createElement("span");name.className="fb-name";name.textContent=it.title||"(无标题)";
      const bits=["#"+(it.number||"")];
      if(it.user)bits[0]=it.user+" · "+bits[0];
      bits.push(fbWhen(it.updated_at));
      if(it.comments)bits.push(it.comments+" 条回复");
      const sub=document.createElement("span");sub.className="fb-sub";sub.textContent=bits.join(" · ");
      main.appendChild(name);main.appendChild(sub);
      const st=document.createElement("span");
      st.className="fb-state"+(it.handled?"":" open");
      st.textContent=it.state==="closed"?"已修复":(it.handled?"已处理":"待处理");
      a.appendChild(num);a.appendChild(main);a.appendChild(st);
      list.appendChild(a);
    });
  }
  const meta=$("fbMeta");
  if(meta)meta.textContent=d.fetched_at?("更新于 "+new Date(d.fetched_at*1000).toLocaleTimeString("zh-CN")):"等待首次同步";
  const cnt=$("fbCount");
  if(cnt){
    const done=issues.filter(x=>x.handled).length;
    cnt.textContent="待处理 "+(d.pending||0)+" · 已处理 "+done;
  }
  const st=$("fbState");if(st)st.textContent=d.stale?"缓存":"实时监控";
  const msg=$("fbMsg");
  if(msg)msg.textContent=d.stale?"反馈池暂时不可达，显示上次结果":"";
}
async function loadFeedback(force){
  if(!force){
    if(document.visibilityState==="hidden")return;
    const ov=$("page-overview");if(ov&&!ov.classList.contains("active"))return;
  }
  try{
    const r=await jget("/v/api/ext/feedback/list"+(force?"?force=1":""));
    if(r&&r.code===0&&r.data){FB_LAST=r.data;renderFeedback(r.data);}
    else if(FB_LAST)renderFeedback(Object.assign({},FB_LAST,{stale:true}));
    else renderFeedback({issues:[],stale:true,fetched_at:0});
  }catch(e){
    if(FB_LAST)renderFeedback(Object.assign({},FB_LAST,{stale:true}));
    else renderFeedback({issues:[],stale:true,fetched_at:0});
  }
}
function startFeedbackPoll(){
  if(FB_TIMER)return;
  FB_TIMER=setInterval(()=>loadFeedback(false),60000);
  loadFeedback(false);
  if(!startFeedbackPoll._vis){
    startFeedbackPoll._vis=true;
    document.addEventListener("visibilitychange",()=>{
      if(document.visibilityState==="visible")loadFeedback(false);
    });
  }
}
function stopFeedbackPoll(){if(FB_TIMER){clearInterval(FB_TIMER);FB_TIMER=null;}}
function fbToggleForm(show){
  const f=$("fbForm");if(!f)return;
  f.hidden=!show;
  if(show){
    const t=$("fbTitle");if(t){t.value="";t.focus();}
    const b=$("fbBody");if(b)b.value="";
    const m=$("fbFormMsg");if(m)m.textContent="提交后会创建 GitHub 反馈 Issue，处理结果会显示在下方列表；请勿粘贴账号、Cookie、令牌等敏感信息。";
    f.scrollIntoView({block:"nearest",behavior:"smooth"});
  }
}
async function submitFeedback(){
  const title=($("fbTitle")&&$("fbTitle").value||"").trim();
  const body=($("fbBody")&&$("fbBody").value||"").trim();
  const kind=($("fbKind")&&$("fbKind").value)||"其他";
  const msg=$("fbFormMsg");
  if(title.length<4){if(msg)msg.textContent="请填写至少 4 个字的标题";return;}
  if(body.length<10){if(msg)msg.textContent="请填写至少 10 个字的详细描述";return;}
  const btn=$("fbSend");
  if(btn){btn.disabled=true;btn.textContent="提交中…";}
  try{
    const r=await jpost("/v/api/ext/feedback/submit",{title,body,kind});
    if(r&&r.code===0&&r.data){
      fbToggleForm(false);
      await loadFeedback(false);
      const box=$("fbMsg");
      if(box)box.textContent="已提交 #"+r.data.number+"，处理进度会显示在下方";
      toast("反馈已提交");
    }else if(msg){
      msg.textContent=(r&&r.msg)||"提交失败，请稍后重试";
    }
  }catch(_){
    if(msg)msg.textContent="提交失败，请稍后重试";
  }finally{
    if(btn){btn.disabled=false;btn.textContent="提交反馈";}
  }
}
function initFeedback(){
  const ver=$("fbVer");if(ver)ver.textContent="v"+((STATUS&&STATUS.version)||"—");
  const env=$("fbEnv");if(env)env.textContent=(navigator.platform?(" · "+navigator.platform):"");
  const btn=$("fbCopy");
  if(btn&&!btn._wired){
    btn._wired=true;
    btn.addEventListener("click",async e=>{
      e.preventDefault();
      const text=feedbackText();
      try{
        if(navigator.clipboard&&navigator.clipboard.writeText){
          await navigator.clipboard.writeText(text);
        }else{
          const ta=document.createElement("textarea");ta.value=text;
          ta.style.position="fixed";ta.style.opacity="0";
          document.body.appendChild(ta);ta.select();
          document.execCommand("copy");ta.remove();
        }
        $("fbMsg").textContent="已复制，粘贴到反馈正文即可";
      }catch(_){
        $("fbMsg").textContent="复制失败，请手动复制版本号";
      }
      setTimeout(()=>{const m=$("fbMsg");if(m)m.textContent="";},4000);
    });
  }
  const rf=$("fbRefresh");
  if(rf&&!rf._wired){
    rf._wired=true;
    rf.addEventListener("click",e=>{e.preventDefault();loadFeedback(true);});
  }
  const nw=$("fbNew");
  if(nw&&!nw._wired){
    nw._wired=true;
    nw.addEventListener("click",e=>{e.preventDefault();fbToggleForm($("fbForm").hidden);});
  }
  const cancel=$("fbCancel");
  if(cancel&&!cancel._wired){
    cancel._wired=true;
    cancel.addEventListener("click",e=>{e.preventDefault();fbToggleForm(false);});
  }
  const send=$("fbSend");
  if(send&&!send._wired){
    send._wired=true;
    send.addEventListener("click",e=>{e.preventDefault();submitFeedback();});
  }
}

/* ---------- 初始化 ---------- */
function scrubStatusSecrets(cfg){
  if(!cfg)return cfg;
  ["tmdb_api_key","subscription_proxy","source_proxy","update_proxy"].forEach(k=>{delete cfg[k];});
  (cfg.sources||[]).forEach(src=>{
    ["api","ext"].forEach(k=>{delete src[k];});
  });
  return cfg;
}
async function loadStatus(){
  STATUS=await jget("/v/api/ext/status");
  CFG=scrubStatusSecrets(STATUS.config||{});
  PRIO=STATUS.source_priority||{};
  if($("takeoverEnabled")&&!$("takeoverEnabled").disabled)
    $("takeoverEnabled").checked=STATUS.takeover_active!==false;
}
async function init(){
  // 各初始化步骤独立容错：单个模块/元素缺失或接口异常只在控制台记录，
  // 不再让整个 init reject 导致管理页黑屏（重启窗口/精简构建尤其容易触发）。
  const safe=async(fn)=>{try{await fn();}catch(e){console.error(e);}};
  try{await loadStatus();}catch(e){console.error("loadStatus",e);}
  if(!CFG){
    const gs=$("globalState");if(gs){gs.textContent="状态接口未就绪，正在重试…";gs.className="dot bad";}
    setTimeout(()=>location.reload(),1500);return;
  }
  try{
    KWS=Array.isArray(CFG.junk_keywords)?CFG.junk_keywords.slice():[];
    $("maxn").value=CFG.max_per_keyword;
    $("junk").checked=CFG.filter_junk;
    $("onlineFirst").checked=CFG.online_first!==false;
    $("searchWall").checked=CFG.search_line_wall===true;
    $("lineFastest").checked=CFG.line_fastest!==false;
    $("lineAutofail").checked=CFG.line_autofail!==false;
    if($("directPlay"))$("directPlay").checked=CFG.direct_play_enabled===true;
    if($("wallPreresolve"))$("wallPreresolve").checked=CFG.wall_preresolve_enabled!==false;
    if($("linepredict"))$("linepredict").checked=CFG.linepredict_enabled!==false;
    if($("iosNextPreload"))$("iosNextPreload").checked=CFG.ios_next_preload_enabled===true;
    if($("segPrefetch"))$("segPrefetch").checked=CFG.seg_prefetch_enabled!==false;
    if($("segPrefetchAhead"))$("segPrefetchAhead").value=CFG.seg_prefetch_ahead||3;
    if($("segPrefetchConcurrency"))$("segPrefetchConcurrency").value=CFG.seg_prefetch_concurrency||2;
    if($("segPrefetchCacheMb"))$("segPrefetchCacheMb").value=CFG.seg_prefetch_cache_mb||128;
    if($("segPrefetchTtl"))$("segPrefetchTtl").value=CFG.seg_prefetch_cache_ttl_sec||120;
    if($("segPrefetchDisk"))$("segPrefetchDisk").checked=CFG.seg_prefetch_disk_enabled!==false;
    if($("segPrefetchDiskMb"))$("segPrefetchDiskMb").value=CFG.seg_prefetch_disk_mb||2048;
    if($("segPrefetchDiskTtl"))$("segPrefetchDiskTtl").value=CFG.seg_prefetch_disk_ttl_sec||86400;
    if($("segPrefetchEpisode"))$("segPrefetchEpisode").checked=CFG.seg_prefetch_episode_enabled!==false;
    if($("segPrefetchEpisodeLimit"))$("segPrefetchEpisodeLimit").value=CFG.seg_prefetch_episode_limit||0;
    $("fastestMax").value=CFG.line_fastest_max||6;
    $("fastestTimeout").value=CFG.line_fastest_timeout||4;
    renderKw();
  }catch(e){console.error("search form",e);}
  // 首屏只做概览必需的初始化：数据/源/网盘等页面在 switchPage 时再加载，
  // 避免管理页刚打开就并发拉 6 个接口、重建隐藏表格拖慢首屏操作。
  safe(initSrcProxy);
  try{
    const gs=$("globalState");gs.textContent="服务运行正常";gs.className="dot ok";if($("globalCache"))$("globalCache").textContent="完整版 · 已缓存 "+STATUS.cached_titles+" 条";
    const ed=$("aboutEdition");if(ed)ed.textContent="完整版 · 自研解析引擎，在飞牛原生搜索与媒体库中注入在线影视";
  }catch(e){console.error("status bar",e);}
  safe(renderOverview);
  safe(loadWhoami);
  safe(initFeedback);
  safe(startFeedbackPoll);
  safe(startLivePoll);
}
$("liveClear").addEventListener("click",async e=>{e.preventDefault();
  try{await fetch("/v/api/ext/live/clear",{method:"POST"});await loadLive(true);toast("已清空实时记录");}catch(_){}});
$("liveCopy").addEventListener("click",e=>{e.preventDefault();copyDiagnosis();});
const _resRefresh=$("resRefresh");
if(_resRefresh)_resRefresh.addEventListener("click",e=>{e.preventDefault();loadResources(true);});
$("kwAdd").addEventListener("keydown",e=>{if(e.key==="Enter"){e.preventDefault();addKw();}});
$("kw").addEventListener("input",()=>{clearTimeout(window._t);window._t=setTimeout(loadOnline,250);});
// [theme-js] 由 apply.py 维护，可整块替换
/* ---------- 外观：浅色 / 深色 / 跟随系统 ---------- */
const THEME_KEY="fnmedia-theme";
const themeMQ=window.matchMedia?window.matchMedia("(prefers-color-scheme: dark)"):null;
function themeMode(){try{return localStorage.getItem(THEME_KEY)||"auto";}catch(_){return "auto";}}
function themeResolve(m){return (m==="dark"||(m==="auto"&&!!(themeMQ&&themeMQ.matches)))?"dark":"light";}
function paintTheme(mode){
  mode=(mode==="light"||mode==="dark")?mode:"auto";
  const res=themeResolve(mode),root=document.documentElement;
  root.setAttribute("data-theme",res);
  root.setAttribute("data-theme-mode",mode);
  const meta=document.getElementById("themeColor");
  if(meta)meta.setAttribute("content",res==="dark"?"#1A1716":"#F6F1EA");
  const btn=document.getElementById("themeBtn");
  if(btn)btn.setAttribute("aria-label","外观模式："+(mode==="auto"?"跟随系统 · ":"")+(res==="dark"?"深色":"浅色"));
  document.querySelectorAll("#themeMenu [data-theme-mode]").forEach(el=>{
    el.setAttribute("aria-checked",el.getAttribute("data-theme-mode")===mode?"true":"false");
  });
}
function setThemeMode(mode){
  try{localStorage.setItem(THEME_KEY,mode);}catch(_){}
  paintTheme(mode);
}
function closeThemeMenu(){
  const m=$("themeMenu"),b=$("themeBtn");
  if(m)m.classList.remove("show");
  if(b)b.setAttribute("aria-expanded","false");
}
function initTheme(){
  paintTheme(themeMode());
  const btn=$("themeBtn"),menu=$("themeMenu");
  if(btn&&menu){
    btn.addEventListener("click",e=>{
      e.stopPropagation();
      const open=menu.classList.toggle("show");
      btn.setAttribute("aria-expanded",open?"true":"false");
    });
    menu.addEventListener("click",e=>{
      const it=e.target.closest("[data-theme-mode]");
      if(!it)return;
      setThemeMode(it.getAttribute("data-theme-mode"));
      closeThemeMenu();
    });
    document.addEventListener("click",e=>{if(!e.target.closest(".theme-wrap"))closeThemeMenu();});
    document.addEventListener("keydown",e=>{if(e.key==="Escape")closeThemeMenu();});
    // 键盘：↑↓ 在菜单内移动，Home/End 跳首尾
    menu.addEventListener("keydown",e=>{
      const items=[...menu.querySelectorAll("[data-theme-mode]")];
      if(!items.length)return;
      const i=items.indexOf(document.activeElement);
      if(e.key==="ArrowDown"||e.key==="ArrowUp"){
        e.preventDefault();
        items[(i+(e.key==="ArrowDown"?1:-1)+items.length)%items.length].focus();
      }else if(e.key==="Home"||e.key==="End"){
        e.preventDefault();
        items[e.key==="Home"?0:items.length-1].focus();
      }
    });
    btn.addEventListener("keydown",e=>{
      if(e.key==="ArrowDown"){
        e.preventDefault();
        if(!menu.classList.contains("show")){menu.classList.add("show");btn.setAttribute("aria-expanded","true");}
        const cur=menu.querySelector('[aria-checked="true"]')||menu.querySelector("[data-theme-mode]");
        if(cur)cur.focus();
      }
    });
  }
  if(themeMQ){
    const onChange=()=>{if(themeMode()==="auto")paintTheme("auto");};
    if(themeMQ.addEventListener)themeMQ.addEventListener("change",onChange);
    else if(themeMQ.addListener)themeMQ.addListener(onChange);
  }
}
initTheme();

// [/theme-js]
init().catch(e=>{const gs=$("globalState");gs.textContent="未接管/接口不可用";gs.className="dot bad";console.error(e);});
</script>
<script>
</script>
<script>
</script>
<script>
</script>
<script>
</script>
<script>
</script>
<script>
</script>
<script>
</script>
<script>
</script>
<script>
</script>
<script>
</script>
<script>
</script>
<script>
</script>
<script>
</script>
<script>
</script>
<script>
</script>




<script>
</script>
<script>
</script>

<script>
</script>





<script>
/* ===== 设计系统 v3 · 行为层（由 .uiux-build/fnadmin/apply_v3.py 注入，勿手改此处） ===== */
;(function(){
"use strict";
var RM=false,FINE=false;
try{RM=window.matchMedia("(prefers-reduced-motion: reduce)").matches;}catch(e){}
try{FINE=window.matchMedia("(hover: hover) and (pointer: fine)").matches;}catch(e){}
function q(s,r){return (r||document).querySelector(s);}
function qa(s,r){return Array.prototype.slice.call((r||document).querySelectorAll(s));}
var NAV=q("#nav"),TOPBAR=q(".topbar");

/* ---------- 1. 导航滑动高光 ---------- */
var pill=null;
function ensurePill(){
  if(!NAV)return null;
  if(!pill){pill=document.createElement("div");pill.className="nav-ind";pill.setAttribute("aria-hidden","true");NAV.insertBefore(pill,NAV.firstChild);}
  return pill;
}
function movePill(){
  var p=ensurePill();if(!p)return;
  var act=NAV.querySelector(".nav-item.active");
  if(!act||!act.offsetHeight||!NAV.getBoundingClientRect().width){p.classList.remove("on");return;}
  p.style.height=act.offsetHeight+"px";
  p.style.transform="translate3d(0,"+act.offsetTop+"px,0)";
  p.classList.add("on");
}

/* ---------- 2. 顶栏滚动进度 + 回到顶部 ---------- */
var prog=null,backBtn=null,ticking=false;
function ensureChrome(){
  if(TOPBAR&&!prog){prog=document.createElement("i");prog.className="topbar-progress";prog.setAttribute("aria-hidden","true");TOPBAR.appendChild(prog);}
  if(!backBtn){
    backBtn=document.createElement("button");
    backBtn.id="backTop";backBtn.type="button";backBtn.setAttribute("aria-label","回到顶部");backBtn.title="回到顶部";
    backBtn.innerHTML='<svg class="icon" viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M12 19V5M6 11l6-6 6 6"/></svg>';
    backBtn.addEventListener("click",function(){window.scrollTo({top:0,behavior:RM?"auto":"smooth"});});
    document.body.appendChild(backBtn);
  }
}
function onScroll(){
  if(ticking)return;ticking=true;
  requestAnimationFrame(function(){
    ticking=false;
    var y=window.scrollY||document.documentElement.scrollTop||0;
    var max=(document.documentElement.scrollHeight||0)-window.innerHeight;
    var p=max>4?Math.min(1,Math.max(0,y/max)):0;
    if(TOPBAR){TOPBAR.style.setProperty("--sp",p.toFixed(4));TOPBAR.classList.toggle("scrolled",y>6);}
    if(backBtn)backBtn.classList.toggle("on",y>560);
  });
}

/* ---------- 3. 请求进行中：顶栏流光 ---------- */
function hookFetch(){
  var orig=window.fetch;
  if(typeof orig!=="function"||orig.__ui3)return;
  var pending=0;
  var wrapped=function(){
    pending++;
    document.documentElement.classList.add("is-loading");
    var p;
    try{p=orig.apply(this,arguments);}
    catch(err){if(--pending<=0)document.documentElement.classList.remove("is-loading");throw err;}
    return Promise.resolve(p).then(function(r){
      if(--pending<=0)document.documentElement.classList.remove("is-loading");
      return r;
    },function(err){
      if(--pending<=0)document.documentElement.classList.remove("is-loading");
      throw err;
    });
  };
  wrapped.__ui3=true;
  window.fetch=wrapped;
}

/* ---------- 4. 卡片聚光跟随指针 ---------- */
function hookSpotlight(){
  if(RM||!FINE)return;
  var raf=0,target=null,x=0,y=0;
  document.addEventListener("pointermove",function(e){
    var t=e.target&&e.target.closest?e.target.closest(".card"):null;
    if(!t)return;
    target=t;x=e.clientX;y=e.clientY;
    if(raf)return;
    raf=requestAnimationFrame(function(){
      raf=0;
      if(!target)return;
      var r=target.getBoundingClientRect();
      target.style.setProperty("--mx",(x-r.left).toFixed(0)+"px");
      target.style.setProperty("--my",(y-r.top).toFixed(0)+"px");
    });
  },{passive:true});
}

/* ---------- 5. 数字滚动 / 行波 / 换页过渡 ---------- */
var NF=null;
try{NF=new Intl.NumberFormat("zh-CN");}catch(e){NF=null;}
function countUp(el){
  if(!el||RM||el.__cu)return;
  var raw=(el.textContent||"").trim();
  var m=raw.match(/^([\d,]+)$/);
  if(!m)return;
  var target=parseInt(m[1].replace(/,/g,""),10);
  if(!isFinite(target)||target<1)return;
  if(el.__cuVal===target)return;
  el.__cuVal=target;el.__cu=true;
  var dur=target>999?820:620,t0=performance.now();
  function fmt(n){return NF?NF.format(n):String(n);}
  function draw(now){
    var k=Math.min(1,(now-t0)/dur),e=1-Math.pow(1-k,3);
    el.textContent=fmt(Math.round(target*e));
    if(k<1)requestAnimationFrame(draw);
    else{el.textContent=fmt(target);el.__cu=false;}
  }
  requestAnimationFrame(draw);
}
function countScan(){
  if(RM)return;
  qa(".stat .n").forEach(countUp);
  qa(".response strong").forEach(countUp);
}
function waveRows(){
  var page=q(".page.active");
  if(!page)return;
  var tables=qa("table",page);
  tables.forEach(function(t){
    var n=t.tBodies&&t.tBodies[0]?t.tBodies[0].rows.length:0;
    if(!n||n>40)return;
    t.classList.remove("rows-in");
    void t.offsetWidth;
    t.classList.add("rows-in");
  });
  setTimeout(function(){qa("table.rows-in").forEach(function(t){t.classList.remove("rows-in");});},1500);
}
function keepActiveVisible(){
  /* 导航栏自身可滚动：短屏下把当前项滑回可视区，别让光带停在不该停的地方 */
  var nav=q("#nav"),act=document.querySelector("#nav .nav-item.active");
  if(!nav||!act)return;
  var t=act.offsetTop,h=act.offsetHeight,vh=nav.clientHeight;
  if(t>=nav.scrollTop&&t+h<=nav.scrollTop+vh)return;
  nav.scrollTop=Math.max(0,t-(vh-h)/2);
}
function onPageEnter(page){
  movePill();keepActiveVisible();
  var cp=q("#currentPageName");
  if(cp){cp.classList.remove("swap");void cp.offsetWidth;cp.classList.add("swap");}
  setTimeout(countScan,120);
  setTimeout(countScan,620);
  setTimeout(countScan,1400);
  setTimeout(waveRows,50);
}
function hookSwitchPage(){
  var orig=window.switchPage;
  if(typeof orig!=="function"||orig.__ui3)return;
  var wrapped=function(page){
    var out;
    try{out=orig.apply(this,arguments);}
    finally{onPageEnter(arguments[0]);}
    return out;
  };
  wrapped.__ui3=true;
  window.switchPage=wrapped;
}

/* ---------- 6. 命令面板 ---------- */
var ALIAS={
  overview:"gaigai gai gailan home zonglan",
  library:"meitiku mtk library tuku",
  sources:"ziyuanzhan zyz source cms yuanyuan",
  playback:"bofang bf playback play",
  importsub:"dingyue dy jiexi importsub",
  search:"sousuo ss search",
  network:"wangluo wl network proxy daili",
  access:"fangwen fw access quanxian",
  data:"shuju sj data weihu",
  about:"guanyu gy about banben version"
};
var cmdkMask=null,cmdkInput=null,cmdkList=null,cmdkSel=0,cmdkRows=[];
function buildIndex(){
  var out=[],group="";
  if(!NAV)return out;
  qa(".nav-group-label,.nav-item",NAV).forEach(function(el){
    if(el.classList.contains("nav-group-label")){group=(el.textContent||"").trim();return;}
    var page=el.getAttribute("data-page");
    if(!page)return;
    if(getComputedStyle(el).display==="none")return;
    var ic=el.querySelector("svg");
    out.push({page:page,label:(el.textContent||"").trim(),group:group,icon:ic?ic.outerHTML:""});
  });
  return out;
}
function ensureCmdk(){
  if(cmdkMask)return;
  cmdkMask=document.createElement("div");
  cmdkMask.className="cmdk-mask";
  cmdkMask.innerHTML='<div class="cmdk" role="dialog" aria-modal="true" aria-label="快速跳转">'
    +'<div class="cmdk-inp"><svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" aria-hidden="true"><circle cx="11" cy="11" r="6"/><path d="m16 16 4 4"/></svg>'
    +'<input id="cmdkInput" type="text" autocomplete="off" spellcheck="false" placeholder="跳转到页面…"/></div>'
    +'<div class="cmdk-list" id="cmdkList" role="listbox" aria-label="页面"></div>'
    +'<div class="cmdk-foot"><span><kbd>↑</kbd><kbd>↓</kbd>选择</span><span><kbd>Enter</kbd>前往</span><span><kbd>Esc</kbd>关闭</span></div></div>';
  document.body.appendChild(cmdkMask);
  cmdkInput=q("#cmdkInput");cmdkList=q("#cmdkList");
  cmdkMask.addEventListener("click",function(e){if(e.target===cmdkMask)closeCmdk();});
  cmdkInput.addEventListener("input",function(){renderCmdk(cmdkInput.value);});
  cmdkList.addEventListener("click",function(e){
    var it=e.target.closest(".cmdk-item");
    if(it)goCmdk(Number(it.getAttribute("data-i")));
  });
}
function renderCmdk(kw){
  var all=buildIndex(),needle=(kw||"").trim().toLowerCase();
  cmdkRows=all.filter(function(it){
    if(!needle)return true;
    var hay=(it.label+" "+it.page+" "+(ALIAS[it.page]||"")).toLowerCase();
    return hay.indexOf(needle)>=0;
  });
  if(cmdkSel>=cmdkRows.length)cmdkSel=Math.max(0,cmdkRows.length-1);
  if(!cmdkRows.length){
    cmdkList.innerHTML='<div class="cmdk-empty">没有匹配的页面</div>';
    return;
  }
  cmdkList.innerHTML=cmdkRows.map(function(it,i){
    return '<button type="button" class="cmdk-item'+(i===cmdkSel?" on":"")+'" data-i="'+i+'" role="option" aria-selected="'+(i===cmdkSel)+'">'
      +(it.icon||"")+'<span>'+it.label+'</span><span class="k-group">'+it.group+'</span></button>';
  }).join("");
  var cur=cmdkList.querySelector(".cmdk-item.on");
  if(cur&&cur.scrollIntoView)cur.scrollIntoView({block:"nearest"});
}
var cmdkBack=null;
function openCmdk(){
  ensureCmdk();
  cmdkSel=0;
  cmdkBack=document.activeElement;
  cmdkMask.classList.add("show");
  document.documentElement.classList.add("cmdk-open");
  var sbw=window.innerWidth-document.documentElement.clientWidth;
  document.documentElement.style.setProperty("--sbw",(sbw>0?sbw:0)+"px");
  cmdkInput.value="";
  renderCmdk("");
  setTimeout(function(){try{cmdkInput.focus();}catch(e){}},30);
}
function closeCmdk(){
  if(!cmdkMask)return;
  cmdkMask.classList.remove("show");
  document.documentElement.classList.remove("cmdk-open");
  var back=cmdkBack;
  cmdkBack=null;
  if(back&&back.focus&&back!==document.body&&document.contains(back)){try{back.focus();}catch(e){}}
}
function moveCmdk(d){
  if(!cmdkRows.length)return;
  cmdkSel=(cmdkSel+d+cmdkRows.length)%cmdkRows.length;
  qa(".cmdk-item",cmdkList).forEach(function(el,i){
    var on=i===cmdkSel;
    el.classList.toggle("on",on);
    el.setAttribute("aria-selected",on?"true":"false");
    if(on&&el.scrollIntoView)el.scrollIntoView({block:"nearest"});
  });
}
function keepFocusInCmdk(e){
  /* 面板声明为 aria-modal，Tab 不应把焦点带回背后的页面 */
  if(!cmdkMask)return;
  var f=qa("input,button,[tabindex]:not([tabindex='-1'])",cmdkMask).filter(function(el){return el.offsetParent!==null||el===cmdkInput;});
  if(!f.length)return;
  var first=f[0],last=f[f.length-1],cur=document.activeElement;
  if(e.shiftKey&&(cur===first||!cmdkMask.contains(cur))){e.preventDefault();last.focus();}
  else if(!e.shiftKey&&cur===last){e.preventDefault();first.focus();}
}
function goCmdk(i){
  var it=cmdkRows[i];
  if(!it)return;
  closeCmdk();
  if(typeof window.switchPage==="function")window.switchPage(it.page);
}
function hookKeys(){
  document.addEventListener("keydown",function(e){
    var k=(e.key||"").toLowerCase();
    if((e.ctrlKey||e.metaKey)&&k==="k"){
      e.preventDefault();
      if(cmdkMask&&cmdkMask.classList.contains("show"))closeCmdk();else openCmdk();
      return;
    }
    if(k==="escape"){
      if(cmdkMask&&cmdkMask.classList.contains("show")){closeCmdk();return;}
      var more=q("#moreNav");
      if(more&&more.classList.contains("show")){
        more.classList.remove("show");
        var mb=q("#moreNavBtn");
        if(mb){mb.classList.remove("active");mb.setAttribute("aria-expanded","false");}
      }
      return;
    }
    if(!cmdkMask||!cmdkMask.classList.contains("show"))return;
    if(k==="arrowdown"){e.preventDefault();moveCmdk(1);}
    else if(k==="arrowup"){e.preventDefault();moveCmdk(-1);}
    else if(k==="enter"){e.preventDefault();goCmdk(cmdkSel);}
    else if(k==="tab"){keepFocusInCmdk(e);}
  });
}
function hookHint(){
  var bc=q(".breadcrumb");
  if(!bc||q(".cmd-hint",bc))return;
  var btn=document.createElement("button");
  btn.type="button";
  btn.className="cmd-hint";
  btn.title="快速跳转（Ctrl / ⌘ + K）";
  btn.setAttribute("aria-label","快速跳转页面");
  btn.innerHTML='<svg class="icon" viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><path d="m21 21-4.3-4.3M11 18a7 7 0 1 1 0-14 7 7 0 0 1 0 14z"/></svg><kbd>Ctrl K</kbd>';
  btn.addEventListener("click",openCmdk);
  bc.appendChild(btn);
}

/* ---------- 7. 轻提示：图标 + 进度条 ---------- */
function hookToast(){
  var orig=window.toast;
  if(typeof orig!=="function"||orig.__ui3)return;
  var wrapped=function(m,kind){
    var t=q("#toast");
    if(!t){return orig.apply(this,arguments);}
    var ok=kind!=="fail";
    t.setAttribute("role","status");
    t.innerHTML='<span class="t-ico" aria-hidden="true">'+(ok?"✓":"!")+'</span><span class="t-msg"></span><span class="t-bar" aria-hidden="true"></span>';
    var msg=t.querySelector(".t-msg");
    if(msg)msg.textContent=String(m==null?"":m);
    t.className="show "+(ok?"ok":"fail");
    clearTimeout(window._tt);
    window._tt=setTimeout(function(){t.className="";},2400);
  };
  wrapped.__ui3=true;
  window.toast=wrapped;
}

/* ---------- 8. 启动 ---------- */
function boot(){
  ensureChrome();
  ensurePill();
  movePill();
  hookFetch();
  hookSpotlight();
  hookKeys();
  hookHint();
  hookToast();
  hookSwitchPage();
  window.addEventListener("scroll",onScroll,{passive:true});
  window.addEventListener("resize",function(){onScroll();movePill();},{passive:true});
  if(window.matchMedia){
    try{window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change",function(){setTimeout(movePill,60);});}catch(e){}
  }
  onScroll();
  setTimeout(movePill,400);
  setTimeout(movePill,1200);
  setTimeout(countScan,500);
  setTimeout(waveRows,420);
}
if(document.readyState==="loading")document.addEventListener("DOMContentLoaded",boot);
else boot();
})();
/* ===== 设计系统 v3 行为层结束 ===== */
</script>
<script>
/* ===== 设计系统 v4 · 行为层（由 .uiux-build/fnadmin/apply_v4.py 注入，勿手改此处） ===== */
/* ===== 设计系统 v4 · 对话层（动效确认窗，替代原生 alert/confirm） ===== */
(function(){
  "use strict";
  let mask=null,panel=null,icoEl=null,titleEl=null,subEl=null,bodyEl=null,fieldEl=null,inputEl=null,
      okBtn=null,cancelBtn=null,resolver=null,lastFocus=null,opened=false;

  function h(tag,cls,html){const el=document.createElement(tag);if(cls)el.className=cls;if(html!=null)el.innerHTML=html;return el;}

  function ensure(){
    if(mask)return;
    mask=h("div","ui-dlg-mask");
    mask.setAttribute("aria-hidden","true");
    panel=h("div","ui-dlg");
    panel.setAttribute("role","dialog");
    panel.setAttribute("aria-modal","true");
    panel.setAttribute("aria-labelledby","uiDlgTitle");

    const head=h("div","ui-dlg-head");
    icoEl=h("div","ui-dlg-ico");
    const titles=h("div","ui-dlg-titles");
    titleEl=h("h3","ui-dlg-title","");
    titleEl.id="uiDlgTitle";
    subEl=h("p","ui-dlg-sub","");
    titles.appendChild(titleEl);titles.appendChild(subEl);
    head.appendChild(icoEl);head.appendChild(titles);
    panel.appendChild(head);

    bodyEl=h("div","ui-dlg-body","");
    panel.appendChild(bodyEl);

    fieldEl=h("div","ui-dlg-field");
    inputEl=h("input");
    inputEl.type="text";
    inputEl.autocomplete="off";
    fieldEl.appendChild(inputEl);
    panel.appendChild(fieldEl);

    const foot=h("div","ui-dlg-foot");
    cancelBtn=h("button","ui-dlg-btn ghost","取消");
    cancelBtn.type="button";
    okBtn=h("button","ui-dlg-btn primary","确定");
    okBtn.type="button";
    foot.appendChild(cancelBtn);foot.appendChild(okBtn);
    panel.appendChild(foot);

    mask.appendChild(panel);
    document.body.appendChild(mask);

    mask.addEventListener("mousedown",e=>{if(e.target===mask)close(false);});
    cancelBtn.addEventListener("click",()=>close(false));
    okBtn.addEventListener("click",()=>close(true));
    mask.addEventListener("keydown",onKey,true);
  }

  function onKey(e){
    if(!opened)return;
    if(e.key==="Escape"){e.preventDefault();e.stopPropagation();close(false);return;}
    if(e.key==="Enter"){
      if(e.target===inputEl){e.preventDefault();close(true);return;}
      if(e.target&&/^(TEXTAREA|SELECT)$/.test(e.target.tagName))return;
      e.preventDefault();close(true);return;
    }
    if(e.key==="Tab"){
      const items=[cancelBtn,okBtn].filter(b=>b&&!b.disabled&&b.offsetParent!==null);
      if(!items.length)return;
      const first=items[0],last=items[items.length-1];
      if(e.shiftKey&&document.activeElement===first){e.preventDefault();last.focus();}
      else if(!e.shiftKey&&document.activeElement===last){e.preventDefault();first.focus();}
      return;
    }
  }

  function clearTimer(){if(mask&&mask._t){clearTimeout(mask._t);mask._t=null;}}

  function close(ok){
    if(!opened)return;
    opened=false;
    clearTimer();
    const val=ok&&inputEl&&fieldEl.style.display!=="none"?inputEl.value:null;
    mask.classList.add("closing");
    panel.classList.add("closing");
    const done=()=>{
      if(opened)return;            // 已经开了新窗口：别把新窗口的 show 撤掉
      mask.classList.remove("show","closing");
      mask.setAttribute("aria-hidden","true");
      panel.classList.remove("closing");
      if(lastFocus&&typeof lastFocus.focus==="function"){try{lastFocus.focus();}catch(e){}}
      lastFocus=null;
    };
    clearTimeout(close._t);
    close._t=setTimeout(done,170);
    const r=resolver;resolver=null;
    if(r)r(ok?(val===null?true:val):(val===null?false:null));
  }

  function open(opts){
    ensure();
    opts=opts||{};
    // 上一个还没答完的窗口：按取消结算，避免 Promise 悬挂
    if(opened){close(false);}
    clearTimeout(close._t);        // 取消上一窗口的延迟清理
    clearTimer();

    const kind=opts.danger?"danger":(opts.kind||"ask");
    panel.className="ui-dlg"+(kind==="danger"?" kind-danger":kind==="warn"?" kind-warn":kind==="info"?" kind-info":"");
    const iconMap={danger:"!",warn:"!",info:"i",ask:"?"};
    icoEl.textContent=opts.icon||iconMap[kind]||"?";
    titleEl.textContent=opts.title||"";
    titleEl.style.display=opts.title?"":"none";
    subEl.textContent=opts.sub||"";
    subEl.style.display=opts.sub?"":"none";
    if(opts.html!=null)bodyEl.innerHTML=opts.html;
    else bodyEl.textContent=opts.body==null?"":String(opts.body);
    bodyEl.style.display=(opts.html!=null||opts.body)?"":"none";

    const hasInput=!!opts.input;
    fieldEl.style.display=hasInput?"":"none";
    if(hasInput){
      inputEl.value=opts.value==null?"":String(opts.value);
      inputEl.placeholder=opts.placeholder||"";
      inputEl.type=opts.password?"password":"text";
    }

    cancelBtn.style.display=opts.cancel===false?"none":"";
    cancelBtn.textContent=opts.cancelText||"取消";
    okBtn.textContent=opts.okText||"确定";
    okBtn.className="ui-dlg-btn "+(opts.danger?"danger":"primary");
    okBtn.disabled=!!opts.okDisabled;

    lastFocus=document.activeElement;
    mask.setAttribute("aria-hidden","false");
    mask.classList.add("show");
    opened=true;
    if(typeof opts.onOpen==="function"){
      try{opts.onOpen({panel,bodyEl,okBtn,cancelBtn});}catch(e){}
    }

    return new Promise(res=>{
      resolver=res;
      requestAnimationFrame(()=>{
        if(hasInput)inputEl.focus();
        else okBtn.focus({preventScroll:true});
      });
    });
  }

  window.uiConfirm=function(opts){
    if(typeof opts==="string")opts={body:opts};
    opts=Object.assign({},opts);
    if(opts.cancel===undefined)opts.cancel=true;
    return open(opts).then(v=>v===true);
  };
  window.uiAlert=function(opts){
    if(typeof opts==="string")opts={body:opts};
    opts=Object.assign({},opts);
    opts.cancel=false;
    if(!opts.title)opts.title="提示";
    if(!opts.kind)opts.kind="info";
    return open(opts).then(()=>undefined);
  };
  window.uiPrompt=function(opts){
    if(typeof opts==="string")opts={body:opts,value:""};
    opts=Object.assign({input:true},opts);
    return open(opts).then(v=>(typeof v==="string"?v:null));
  };
  window.uiDialogClose=function(){close(false);};
})();
/* ===== 设计系统 v4 行为层结束 ===== */
</script>
<!-- ===== 设计系统 v5 · 行为层（注入） ===== -->
<script>
/* ===== 设计系统 v5 · 过渡层（页面切换幕帘 + 标题分段入场 + 滚动揭幕） ===== */
(function(){
  "use strict";
  var reduce=false;
  try{reduce=matchMedia("(prefers-reduced-motion: reduce)").matches;}catch(e){}
  var EASE_MASK="cubic-bezier(.87,0,.13,1)";
  var EASE_OUT="cubic-bezier(.19,1,.22,1)";
  var cover=null,panel=null,trail=null,busy=false;
  var VT_OK=!!document.startViewTransition && !reduce;

  function build(){
    if(cover)return cover;
    cover=document.createElement("div");
    cover.className="pg-cover";
    cover.setAttribute("aria-hidden","true");
    trail=document.createElement("div");trail.className="pg-cover__trail";
    panel=document.createElement("div");panel.className="pg-cover__panel";
    var rule=document.createElement("div");rule.className="pg-cover__rule";
    panel.appendChild(rule);
    cover.appendChild(trail);cover.appendChild(panel);
    panel.style.transform="translate3d(0,100%,0)";
    trail.style.transform="translate3d(0,100%,0)";
    document.body.appendChild(cover);
    return cover;
  }

  function animate(el,from,to,dur,delay){
    var a=el.animate([{transform:"translate3d(0,"+from+"%,0)"},{transform:"translate3d(0,"+to+"%,0)"}],
      {duration:dur,delay:delay||0,easing:EASE_MASK,fill:"both"});
    return a.finished.then(function(){a.cancel();el.style.transform="translate3d(0,"+to+"%,0)";});
  }
  function coverRect(){
    var tb=document.querySelector(".topbar");
    var main=document.querySelector(".main")||document.body;
    var mr=main.getBoundingClientRect();
    var top=0;
    if(tb){var tr=tb.getBoundingClientRect();top=Math.round(tr.bottom);}
    var left=Math.round(mr.left),w=Math.max(0,Math.round(mr.width));
    var h=Math.max(0,Math.round(window.innerHeight-top));
    return {left:left,top:top,width:w,height:h};
  }
  function syncRect(){
    build();
    var r=coverRect();
    cover.style.left=r.left+"px";cover.style.top=r.top+"px";
    cover.style.width=r.width+"px";cover.style.height=r.height+"px";
    cover.style.visibility="visible";
    return r;
  }
  function curtainIn(){
    syncRect();
    panel.style.transform="translate3d(0,100%,0)";trail.style.transform="translate3d(0,100%,0)";
    return Promise.all([animate(panel,100,0,330,0),animate(trail,100,0,430,90)]);
  }
  function curtainOut(){
    return Promise.all([animate(panel,0,-100,470,0),animate(trail,0,-100,520,70)]).then(function(){
      panel.style.transform="translate3d(0,100%,0)";trail.style.transform="translate3d(0,100%,0)";
      cover.style.visibility="hidden";
    });
  }

  /* 标题按字符拆进遮罩 */
  function splitTitle(el){
    if(!el||el.dataset.split)return el?el.querySelectorAll(".ln"):[];
    var text=(el.textContent||"").trim();
    if(!text)return [];
    el.textContent="";
    var frag=document.createDocumentFragment();
    for(var i=0;i<text.length;i++){
      var ch=text[i];
      if(ch===" "){frag.appendChild(document.createTextNode(" "));continue;}
      var mask=document.createElement("span");mask.className="ln-mask";
      var inner=document.createElement("span");inner.className="ln";inner.textContent=ch;
      mask.appendChild(inner);frag.appendChild(mask);
    }
    el.appendChild(frag);el.dataset.split="1";el.classList.add("split-ready");
    return el.querySelectorAll(".ln");
  }
  function revealTitle(page){
    var sec=document.querySelector("#page-"+page);if(!sec||reduce)return;
    var title=sec.querySelector("h2.page-title");
    var chars=splitTitle(title);
    if(!chars.length)return;
    for(var i=0;i<chars.length;i++){
      chars[i].style.opacity="0";
      chars[i].style.transform="translate3d(0,110%,0)";
    }
    /* 按视觉行分组，还原 osply 的 lines + stagger .08 节奏 */
    var lineTop=[],lineOf=[],seen={};
    for(var li=0;li<chars.length;li++){
      var t=Math.round(chars[li].getBoundingClientRect().top);
      if(seen[t]===undefined){seen[t]=lineTop.length;lineTop.push(t);}
      lineOf[li]=seen[t];
    }
    requestAnimationFrame(function(){
      var perLine={};
      for(var i=0;i<chars.length;i++){
        var ln=lineOf[i];
        perLine[ln]=(perLine[ln]||0);
        var idxInLine=perLine[ln]++;
        var delay=ln*90+idxInLine*16;
        var a=chars[i].animate(
          [{opacity:0,transform:"translate3d(0,110%,0)"},{opacity:1,transform:"translate3d(0,0,0)"}],
          {duration:680,delay:delay,easing:EASE_OUT,fill:"both"});
        a.onfinish=(function(el){return function(){el.style.opacity="1";el.style.transform="none";};})(chars[i]);
      }
    });
  }

  /* 首屏之外的卡片：滚动一次性揭幕 */
  var io=null;
  function prepReveal(page){
    var sec=document.querySelector("#page-"+page);if(!sec)return;
    var cards=[].slice.call(sec.querySelectorAll(".card"));
    cards.forEach(function(card,idx){
      if(idx<2)return;
      card.classList.add("rev");
      if(!io&&"IntersectionObserver" in window){
        io=new IntersectionObserver(function(entries){
          entries.forEach(function(en){
            if(en.isIntersecting){en.target.classList.add("in");io.unobserve(en.target);}
          });
        },{rootMargin:"0px 0px -2% 0px",threshold:0.01});
      }
      if(io)io.observe(card);else card.classList.add("in");
    });
    /* 已经在上方被忽略的卡片补一次 in，避免隐藏页残留 0 透明度 */
    setTimeout(function(){cards.forEach(function(card){
      if(card.classList.contains("rev")&&!card.classList.contains("in")){
        var r=card.getBoundingClientRect();
        if(r.top<window.innerHeight*0.92)card.classList.add("in");
      }
    });},600);
  }

  function pageOf(){
    var act=document.querySelector(".page.active");
    return act?act.id.replace(/^page-/,""):"";
  }

  function wrapSwitch(){
    if(typeof window.switchPage!=="function"||window.switchPage.__v5)return;
    var inner=window.switchPage;
    var wrapped=async function(page){
      var cur=pageOf();
      if(page===cur||busy)return inner.apply(this,arguments);
      if(reduce||VT_OK){var r0=await inner.call(this,page);revealTitle(page);prepReveal(page);return r0;}
      busy=true;
      try{
        await curtainIn();
        var out=inner.call(this,page);
        await Promise.race([out,new Promise(function(res){setTimeout(res,300);})]);
        revealTitle(page);
        prepReveal(page);
        curtainOut();
        busy=false;
        return out;
      }catch(e){busy=false;throw e;}
    };
    wrapped.__v5=true;
    window.switchPage=wrapped;
  }

  function boot(){
    wrapSwitch();
    addEventListener("resize",function(){if(cover&&cover.style.visibility==="visible")syncRect();});
    var p=pageOf();
    if(p){revealTitle(p);prepReveal(p);}
  }
  if(document.readyState==="loading")document.addEventListener("DOMContentLoaded",boot);
  else boot();
})();
/* ===== 设计系统 v5 行为层结束 ===== */
</script>
<!-- ===== 设计系统 v5 行为层结束 ===== -->
<!-- ===== 设计系统 v6 · 行为层（注入） ===== -->
<script>
/* ===== 设计系统 v6 · 换页语言与交互层（参照 osply.co 的动效语言） ===== */
(function(){
  "use strict";
  var reduce=false,hoverFine=false;
  try{reduce=matchMedia("(prefers-reduced-motion: reduce)").matches;}catch(e){}
  try{hoverFine=matchMedia("(hover:hover) and (pointer:fine)").matches;}catch(e){}
  /* 管理页 DOM 很大（5k+ 节点、超长表格），原生 View Transition 每次切页都要
     重拍整页快照；实测单次切换会阻塞合成 4s（无 longtask，纯栅格化），
     用户在管理台表现为“点版块很久没反应”。这里停用原生快照，保留 v5 的
     轻量标题/卡片入场，切页回到 30ms 级。 */
  var VT_OK=false;
  var EASE="cubic-bezier(.65,.05,0,1)";

  /* ---------- 1. 换页：原生 View Transitions（外壳静止、内容换页） ---------- */
  function wrapSwitch(){
    if(typeof window.switchPage!=="function"||window.switchPage.__v6)return;
    var inner=window.switchPage;
    var wrapped=function(page){
      if(!VT_OK)return inner.apply(this,arguments);
      var arg=arguments;
      try{
        var t=document.startViewTransition(function(){
          var out=inner.apply(window,arg);
          /* 让"新页"快照在 DOM 结构出现后立刻取，数据再慢慢填 */
          return new Promise(function(res){
            requestAnimationFrame(function(){requestAnimationFrame(function(){res();});});
          }).then(function(){ return out && out.then ? out.catch(function(){}) : undefined; });
        });
        if(t && t.finished && t.finished.catch)t.finished.catch(function(){});
        return t.updateCallbackDone;
      }catch(e){
        return inner.apply(this,arguments);
      }
    };
    wrapped.__v6=true;
    window.switchPage=wrapped;
  }

  /* ---------- 2. 环境光视差（轻量 scrub，对应 osply 的滚动联动） ---------- */
  var amb=null,ambA=null,ambB=null;
  function buildAmb(){
    if(amb||reduce)return;
    amb=document.createElement("div");
    amb.className="ui-amb";amb.setAttribute("aria-hidden","true");
    ambA=document.createElement("i");ambB=document.createElement("i");
    amb.appendChild(ambA);amb.appendChild(ambB);
    document.body.appendChild(amb);
  }
  var lastY=0,ticking=false;
  function onScrollFx(){
    if(ticking)return;ticking=true;
    requestAnimationFrame(function(){
      ticking=false;
      var y=window.scrollY||document.documentElement.scrollTop||0;
      if(Math.abs(y-lastY)<1)return;
      lastY=y;
      if(amb&&(hoverFine||UI6_FORCE)){
        var a=Math.min(y*0.055,90), b=Math.min(y*0.032,64);
        ambA.style.transform="translate3d(0,"+a.toFixed(1)+"px,0)";
        ambB.style.transform="translate3d(0,"+b.toFixed(1)+"px,0)";
      }
    });
  }

  /* ---------- 3. 惯性滚动（对应 osply 的 Lenis，仅精细指针设备） ---------- */
  var UI6_FORCE=!!window.__ui6force;   /* 仅用于无头环境自检，正常访问不会置位 */
  var smoothOn=(hoverFine||UI6_FORCE)&&!reduce;
  var cur=0,target=0,raf=0,animating=false,animTimer=0,selfScroll=false;
  var origTo=window.scrollTo.bind(window);
  function maxScroll(){return Math.max(0,document.documentElement.scrollHeight-window.innerHeight);}
  function paint(){
    selfScroll=true;
    try{origTo(0,cur);}catch(e){}
    selfScroll=false;
  }
  function step(){
    raf=0;
    var m=maxScroll();
    target=Math.max(0,Math.min(target,m));
    var d=target-cur;
    if(Math.abs(d)<0.6){cur=target;paint();animating=false;return;}
    cur+=d*0.16;
    animating=true;
    paint();
    raf=requestAnimationFrame(step);
  }
  function scrollableAncestor(el){
    while(el&&el!==document.body&&el!==document.documentElement){
      var st=getComputedStyle(el);
      if(/(auto|scroll|overlay)/.test(st.overflowY)&&el.scrollHeight>el.clientHeight+2)return el;
      el=el.parentElement;
    }
    return null;
  }
  function onWheel(e){
    if(!smoothOn||e.ctrlKey||selfScroll)return;
    if(document.documentElement.classList.contains("vt-run"))return;
    if(document.querySelector(".ui-dlg-mask.show"))return;
    if(scrollableAncestor(e.target))return;
    if(e.deltaMode===1)return;
    e.preventDefault();
    if(!animating){cur=window.scrollY||0;target=cur;}
    target+=e.deltaY*(e.deltaMode===2?window.innerHeight:1);
    if(!raf)raf=requestAnimationFrame(step);
    animating=true;
    clearTimeout(animTimer);
    animTimer=setTimeout(function(){animating=false;},200);
  }
  function hookScrollApis(){
    window.scrollTo=function(a,b){
      var y=(a&&typeof a==="object")?(a.top||0):(b||0);
      if(raf){cancelAnimationFrame(raf);raf=0;}
      cur=target=Math.max(0,Math.min(y,maxScroll()));
      selfScroll=true;
      try{origTo(a&&typeof a==="object"?a:y);}catch(e){}
      selfScroll=false;
      animating=false;
      return undefined;
    };
    var origInto=Element.prototype.scrollIntoView;
    Element.prototype.scrollIntoView=function(){
      var r=origInto.apply(this,arguments);
      setTimeout(function(){if(!raf){cur=target=window.scrollY||0;}},80);
      return r;
    };
  }
  function syncScroll(){
    if(animating||selfScroll||raf)return;
    cur=target=window.scrollY||0;
  }
  function boot(){
    wrapSwitch();
    buildAmb();
    if(smoothOn){
      document.documentElement.classList.add("ui-smooth");
      hookScrollApis();
      addEventListener("wheel",onWheel,{passive:false});
      addEventListener("scroll",syncScroll,{passive:true});
    }
    addEventListener("scroll",onScrollFx,{passive:true});
    onScrollFx();
  }
  if(document.readyState==="loading")document.addEventListener("DOMContentLoaded",boot);
  else boot();
})();
/* ===== 设计系统 v6 行为层结束 ===== */
</script>
<!-- ===== 设计系统 v6 行为层结束 ===== -->

<script>
/* ===== 1.4.6 管理台新能力（115/光鸭、转码与画面、Python 源、聚合库） ===== */
(function(){
  const API="/v/api/ext/";
  const $=id=>document.getElementById(id);
  const cfg=()=> (window.CFG||{});
  async function refetchCfg(){
    try{const st=await jget("/v/api/ext/status");
      if(st&&st.config){window.CFG=window.CFG||{};Object.assign(window.CFG,st.config);}
    }catch(e){}
  }

  /* ---- 播放页：转码与画面 ---- */
  async function playLoad(){
    if(!$("v146PlayCard"))return;
    await refetchCfg();
    const c=cfg();
    $("v146Brmode").value=c.play_bitrate_mode||"auto";
    $("v146BrCap").value=Number(c.play_bitrate_cap_kbps||0);
    $("v146PlayPill").className="pill on";$("v146PlayPill").textContent="已载入";
    v146TrimLoad();
    v146AliasLoad(c);
  }
  function v146AliasLoad(c){
    const rows=$("v146AliasRows");if(!rows)return;
    const names=c.line_names||{};
    const list=(c.sources||[]).filter(s=>s.enabled!==false).slice(0,200);
    if(!list.length){rows.innerHTML='<tr><td colspan="2" class="muted">暂无启用中的源</td></tr>';return;}
    rows.innerHTML=list.map(s=>'<tr><td>'+esc(s.name||s.id)+' <span class="muted sm">'+esc(s.id||"")+'</span></td>'
      +'<td><input type="text" maxlength="20" data-alias="'+esc(s.id||"")+'" placeholder="' + esc(s.name||s.id) + '" value="'+esc(names[s.id]||"")+'" style="width:180px"/></td></tr>').join("");
  }
  window.v146AliasSave=async function(){
    const rows=$("v146AliasRows");const msg=$("v146AliasMsg");
    const names={};rows.querySelectorAll("input[data-alias]").forEach(inp=>{
      const v=(inp.value||"").trim();if(v)names[inp.getAttribute("data-alias")]=v;
    });
    msg.textContent="保存中…";
    try{const r=await jpost(API+"config",{line_names:names});
      msg.textContent=r.code===0?"已保存 ✓":"保存失败："+(r.msg||("code="+r.code));
      if(r.code===0)toast("线路显示名已保存");
    }catch(e){msg.textContent="保存失败："+(e&&e.message||e);}
  };
  window.v146PlaySave=async function(){
    const msg=$("v146PlayMsg");msg.textContent="保存中…";
    try{
      const r=await jpost(API+"config",{
        play_bitrate_mode:$("v146Brmode").value,
        play_bitrate_cap_kbps:Number($("v146BrCap").value||0),
      });
      if(r.code===0){msg.textContent="已保存 ✓";toast("码率偏好已保存");await playLoad();}
      else msg.textContent="保存失败（code="+r.code+"）："+(r.msg||"");
    }catch(e){msg.textContent="保存失败："+(e&&e.message||e);}
  };
  let TRIM={};
  async function v146TrimLoad(){
    const rows=$("v146TrimRows");if(!rows)return;
    try{
      const r=await jget(API+"adfilter/head-trim");const d=r.data||{};
      TRIM=d.trims||{};
      const list=(d.sources||[]).filter(s=>s.enabled!==false).slice(0,200);
      if(!list.length){rows.innerHTML='<tr><td colspan="2" class="muted">暂无启用中的源</td></tr>';return;}
      rows.innerHTML=list.map(s=>'<tr><td>'+esc(s.name||s.id)+' <span class="muted sm">'+esc(s.id||"")+'</span></td>'
        +'<td><input type="number" min="0" max="300" step="1" data-trim="'+esc(s.id||s.name)+'" value="'+Number(TRIM[s.id]||0)+'" style="width:90px"/></td></tr>').join("");
    }catch(e){rows.innerHTML='<tr><td colspan="2" class="muted">读取失败</td></tr>';}
  }
  window.v146TrimSave=async function(){
    const rows=$("v146TrimRows");const msg=$("v146TrimMsg");
    const items={};rows.querySelectorAll("input[data-trim]").forEach(inp=>{
      const v=Number(inp.value||0);if(v>0)items[inp.getAttribute("data-trim")]=v;
    });
    msg.textContent="保存中…";
    try{const r=await jpost(API+"adfilter/head-trim",{items});
      msg.textContent=r.code===0?"已保存 ✓":"保存失败："+(r.msg||("code="+r.code));
      if(r.code===0)toast("片头裁剪已保存");
    }catch(e){msg.textContent="保存失败："+(e&&e.message||e);}
  };

  /* ---- CMS 源页：Python 源 ---- */
  async function pyLoad(){
    if(!$("v146PyCard"))return;
    const rows=$("v146PyRows"),pill=$("v146PyPill");
    try{
      const r=await jget(API+"pysource/list");const d=r.data||{};
      pill.className="pill "+(d.available?"on":"off");
      pill.textContent=d.available?"运行时可用":"运行时不可用";
      const srcs=(d.sources||[]);
      if(!srcs.length){rows.innerHTML='<tr><td colspan="4" class="muted">还没有 Python 站源</td></tr>';return;}
      rows.innerHTML=srcs.map(s=>'<tr><td>'+esc(s.name||"—")+'</td><td class="mono sm">'+esc(s.id||s.key||"")+'</td>'
        +'<td><span class="pill '+(s.enabled?"on":"off")+'">'+(s.enabled?"启用":"停用")+'</span></td>'
        +'<td><button class="small" onclick="v146PyProbe(\''+esc(s.id||s.key||"")+'\')">测试</button> '
        +'<button class="del small" onclick="v146PyDel(\''+esc(s.id||s.key||"")+'\')">删除</button></td></tr>').join("");
    }catch(e){rows.innerHTML='<tr><td colspan="4" class="muted">读取失败</td></tr>';}
  }
  window.v146PyProbe=async function(id){
    const el=$("v146PyMsg");el.textContent="测试中…";
    const kw=(($("v146PyKeyword")&&$("v146PyKeyword").value)||"").trim()||"庆余年";
    try{const r=await jpost(API+"pysource/probe",{id,keyword:kw});const d=r.data||{};
      const homeOk=r.code===0&&d.ok!==false;
      const k=d.keyword||kw;
      let text;
      if(r.code!==0)text="失败："+(r.msg||"");
      else if(!homeOk)text="首页失败："+(d.error||"无内容");
      else if(d.search_ok===false)text="首页可用；搜索“"+k+"”失败："+(d.search_error||d.error||"未知错误");
      else if(d.search_ok===true)text="首页可用"+(d.classes?("（"+d.classes+" 个分类）"):"")+"；搜索“"+k+"” "+(d.search||0)+" 条";
      else text="首页可用；搜索未测试";
      el.textContent=text;
      const ok=homeOk&&d.search_ok!==false;
      toast(ok?(d.search_ok===true&&!(d.search>0)?"源可用（该关键词无结果）":"源可用"):"源不可用",ok?"ok":"fail");
    }catch(e){el.textContent="失败："+(e&&e.message||e);}
  };
  window.v146PyDel=async function(id){
    if(!await uiConfirm({title:"确认删除",body:"删除该 Python 源记录？脚本文件保留（可在 state/pyspider/scripts/ 找到）。",danger:true}))return;
    try{const r=await jpost(API+"pysource/delete",{id});
      toast(r.code===0?"已删除":"删除失败："+(r.msg||""));pyLoad();
    }catch(e){toast("删除失败","fail");}
  };
  window.v146PyImportUrl=async function(){
    const msg=$("v146PyMsg"),url=$("v146PyUrl").value.trim(),name=$("v146PyName").value.trim();
    if(!/^https?:\/\//.test(url)){msg.textContent="请填写 http(s) 脚本地址";return;}
    msg.textContent="导入中…";
    try{const r=await jpost(API+"pysource/import",{url,name});
      msg.textContent=r.code===0?"导入成功 ✓":("导入失败："+(r.msg||""));
      if(r.code===0){$("v146PyUrl").value="";$("v146PyName").value="";toast("Python 源已导入");pyLoad();}
    }catch(e){msg.textContent="导入失败："+(e&&e.message||e);}
  };
  window.v146PyImportText=async function(){
    const msg=$("v146PyMsg"),text=$("v146PyText").value.trim(),name=$("v146PyName").value.trim();
    if(!text){msg.textContent="请先粘贴脚本内容";return;}
    msg.textContent="导入中…";
    try{const r=await jpost(API+"pysource/import",{text,name});
      msg.textContent=r.code===0?"导入成功 ✓":("导入失败："+(r.msg||""));
      if(r.code===0){$("v146PyText").value="";$("v146PyName").value="";toast("Python 源已导入");pyLoad();}
    }catch(e){msg.textContent="导入失败："+(e&&e.message||e);}
  };

  /* ---- 媒体库页：聚合库 ---- */
  let AGG={members:[],libs:[]};
  async function aggLoad(){
    if(!$("v146AggCard"))return;
    const box=$("v146AggMembers"),rows=$("v146AggRows"),pill=$("v146AggPill");
    try{
      const r=await jget(API+"agglib/list");const d=r.data||{};
      AGG.members=d.members||[];AGG.libs=d.libs||[];
      pill.className="pill "+(AGG.libs.length?"on":"off");
      pill.textContent=AGG.libs.length?(AGG.libs.length+" 个"):"未建库";
      rows.innerHTML=AGG.libs.length?AGG.libs.map(l=>'<tr><td>'+esc(l.name||l.id)+'</td>'
        +'<td class="sm">'+esc((l.member_names||[]).join("、"))+'</td>'
        +'<td><button class="del small" onclick="v146AggDel(\''+esc(l.id)+'\')">删除</button></td></tr>').join("")
        :'<tr><td colspan="3" class="muted">还没有聚合库</td></tr>';
      box.innerHTML=AGG.members.length?AGG.members.map(m=>'<label id="agm-'+esc(m.id)+'" class="'+(m.enabled?"on":"")+'">'
        +'<input type="checkbox" value="'+esc(m.id)+'" '+(m.enabled?"":"disabled")+'/>'+esc(m.name||m.id)+'</label>').join("")
        :'<span class="muted sm">还没有可用的独立库成员</span>';
    }catch(e){rows.innerHTML='<tr><td colspan="3" class="muted">读取失败</td></tr>';}
  }
  window.v146AggSave=async function(){
    const msg=$("v146AggMsg"),name=$("v146AggName").value.trim();
    const members=[...$("v146AggMembers").querySelectorAll("input:checked")].map(i=>i.value);
    if(members.length<2){msg.textContent="至少选择两张库";return;}
    msg.textContent="保存中…";
    try{const r=await jpost(API+"agglib/save",{name:name||("聚合库 "+(AGG.libs.length+1)),members});
      msg.textContent=r.code===0?"已保存 ✓":("保存失败："+(r.msg||""));
      if(r.code===0){$("v146AggName").value="";toast("聚合库已保存");aggLoad();}
    }catch(e){msg.textContent="保存失败："+(e&&e.message||e);}
  };
  window.v146AggDel=async function(id){
    if(!await uiConfirm({title:"确认删除",body:"删除该聚合库？成员各自独立库不受影响。",danger:true}))return;
    try{const r=await jpost(API+"agglib/delete",{id});toast(r.code===0?"已删除":"删除失败");aggLoad();}catch(e){}
  };

  /* ---- 播放页：弹幕可选组件 ---- */
  async function dmLoad(){
    if(!$("dmCard"))return;
    await refetchCfg();
    const c=cfg();
    $("dmEnabled").checked=c.danmaku_enabled===true;
    $("dmAuto").checked=c.danmaku_autostart!==false;
    const ns=$("dmNativeSub"); if(ns)ns.checked=c.danmaku_native_sub!==false;
    const so=$("dmSubOffset"); if(so)so.value=Number(c.danmaku_sub_offset||0);
    $("dmPort").value=Number(c.danmaku_port||19321);
    /* 外部地址由 danmaku/status 单独回填（status 白名单只回布尔，避免泄露地址） */
    const api=$("dmApiUrl"); if(api){ api.textContent=dmApiUrl(); }
    const fm=$("dmFongmiUrl"); if(fm){ fm.textContent=dmFongmiUrl(); }
    const au=$("dmAssUrl"); if(au){ au.textContent=dmAssUrl(); }
    dmRefresh();
    dmBurnRefresh();
    dmBurnCacheRefresh();
  }
  let dmTimer=0;
  async function dmRefresh(){
    try{
      const r=await jget("/v/api/ext/danmaku/status");
      const d=(r&&r.data)||{};
      const pill=$("dmPill");
      let txt="未安装",cls="off";
      if(d.external){txt="外部实例";cls="on";}
      else if(d.running){txt="运行中";cls="on";}
      else if(d.installed){txt="已安装 · 未运行";}
      if(pill){pill.textContent=txt;pill.className="pill "+cls;}
      const log=$("dmLog");
      if(log){log.hidden=!d.log;log.textContent=d.log||"";}
      const base=$("dmBase");
      if(base&&document.activeElement!==base)base.value=d.api_base||"";
      const p=(d.progress||{});const btn=$("dmInstallBtn");const msg=$("dmMsg");
      if(btn)btn.disabled=!!p.running||!!d.external;
      if(p.running){if(msg)msg.textContent="安装中："+(p.phase||"");clearTimeout(dmTimer);dmTimer=setTimeout(dmRefresh,1500);}
      else if(p.error&&msg)msg.textContent="安装失败："+p.error;
    }catch(e){}
  }
  window.dmApiUrl=function(){ return location.origin+"/v/danmaku"; };
  window.dmFongmiUrl=function(){ return location.origin+"/v/danmaku/api/v2/fongmi/danmaku?name={name}&episode={episode}"; };
  window.dmAssUrl=function(){
    const t=(($("dmTestTitle")&&$("dmTestTitle").value)||"").trim()||"{片名}";
    const s=(($("dmTestSeason")&&$("dmTestSeason").value)||"1");
    const e=(($("dmTestEpisode")&&$("dmTestEpisode").value)||"1");
    return location.origin+"/v/danmaku/ass?title="+encodeURIComponent(t)+"&season="+s+"&episode="+e;
  };
  window.dmCopyAss=async function(){
    const u=dmAssUrl();
    const ok=await dmClip(u);
    const hint=$("dmAssHint");
    if(hint)hint.textContent=ok?("已复制："+u):("复制失败，请手动选中下面地址");
    toast(ok?"弹幕字幕轨地址已复制":"复制失败");
  };
  window.dmClip=async function(text){
    try{ if(navigator.clipboard&&navigator.clipboard.writeText){ await navigator.clipboard.writeText(text); return true; } }catch(e){}
    try{ const ta=document.createElement("textarea"); ta.value=text; ta.style.position="fixed"; ta.style.opacity="0";
      document.body.appendChild(ta); ta.select(); const ok=document.execCommand("copy"); ta.remove(); return ok; }catch(e){ return false; }
  };
  window.dmCopyApi=async function(){
    const u=dmApiUrl();
    const ok=await dmClip(u);
    const hint=$("dmApiHint");
    if(hint)hint.textContent=ok?("已复制："+u):("复制失败，请手动选中下面地址");
    toast(ok?"弹幕接口地址已复制":"复制失败");
  };
  window.dmCopyFongmi=async function(){
    const u=dmFongmiUrl();
    const ok=await dmClip(u);
    const hint=$("dmFongmiHint");
    if(hint)hint.textContent=ok?("已复制："+u):("复制失败，请手动选中下面地址");
    toast(ok?"FongMi 弹幕接口已复制":"复制失败");
  };
  window.dmBurnTimer=0;
  window.dmBurnPaint=function(rows){
    const box=$("dmBurnLog"); if(!box)return;
    if(!rows||!rows.length){box.hidden=true;box.textContent="";return;}
    box.hidden=false;
    box.textContent=rows.slice(0,8).map(function(j){
      const st={queued:"排队",running:"生成中",done:"完成",error:"失败"}[j.state]||j.state;
      let tail="";
      if(j.state==="running"){
        tail="  "+(j.progress?((j.progress*100).toFixed(0)+"%"):"")+
          "  已转 "+((j.seconds||0).toFixed(0))+"s"+(j.encoder?("  "+j.encoder):"");
      }else if(j.state==="done"){
        tail="  "+(j.comments||0)+" 条弹幕 · "+(j.segments||0)+" 个分片";
      }else if(j.state==="error"){
        tail="  "+(j.error||"");
      }
      return (j.title||"")+"  第"+(j.episode||1)+"集  "+st+tail;
    }).join("\n");
  };
  window.dmBurnRefresh=async function(manual){
    try{
      const r=await fetch(API+"danmaku/burn/status",{cache:"no-store"});
      const j=await r.json(); const d=(j&&j.data)||{};
      dmBurnPaint(d.jobs||[]);
      const busy=(d.jobs||[]).some(function(x){return x.state==="running"||x.state==="queued";});
      clearTimeout(dmBurnTimer);
      if(busy)dmBurnTimer=setTimeout(function(){dmBurnRefresh();},2500);
    }catch(e){
      if(manual){const h=$("dmBurnHint");if(h)h.textContent="读取进度失败："+((e&&e.message)||e);}
    }
  };
  window.dmBurnCacheRefresh=async function(){
    const el=$("dmBurnCache"); if(!el)return;
    try{
      const r=await fetch(API+"danmaku/burn/cache",{cache:"no-store"});
      const j=await r.json(); const d=(j&&j.data)||{};
      const n=Number(d.bytes)||0;
      const txt=n>=1073741824?(n/1073741824).toFixed(2)+" GB":
        (n>=1048576?(n/1048576).toFixed(1)+" MB":
          (n>=1024?(n/1024).toFixed(0)+" KB":n+" B"));
      el.textContent=n?("烧录缓存 "+txt+" · "+(d.series||0)+" 部 / "+(d.episodes||0)+" 集"):"无烧录缓存";
    }catch(e){el.textContent="读取缓存统计失败";}
  };
  window.dmBurnClean=async function(){
    if(!await uiConfirm({title:"清理烧录缓存",body:"删除所有已生成的弹幕版视频，不影响源视频、播放记录和线路。正在生成/排队的任务会保留。",danger:true}))return;
    try{
      const r=await jpost("/v/api/ext/danmaku/burn/cache/clean",{});
      if(r.code!==0){toast(r.msg||"清理失败","fail");return;}
      const d=r.data||{};
      toast("已清理 "+(d.removed_series||0)+" 部 · "+Math.round((d.bytes||0)/1048576)+" MB");
      dmBurnCacheRefresh();
    }catch(e){toast("清理失败","fail");}
  };
  window.dmBurnStart=async function(){
    const h=$("dmBurnHint");
    if(h)h.textContent="提交中…";
    try{
      const r=await jpost("/v/api/ext/danmaku/burn/start",{});
      if(r.code!==0){if(h)h.textContent=(r.msg||("失败 code="+r.code));toast("生成失败","fail");return;}
      const j=(r&&r.data)||{};
      if(h)h.textContent="已入队："+(j.title||"")+" 第"+(j.episode||1)+
        "集；完成后该片线路墙会多一条「弹幕版」";
      toast("已开始生成弹幕版");
      dmBurnRefresh(true);
    }catch(e){if(h)h.textContent="生成失败："+((e&&e.message)||e);}
  };
  window.dmOpenPlayer=async function(){
    const u=await uiPrompt({title:"打开弹幕播放页",
      body:"可粘贴影片 / 集 / 线路卡的 guid；留空则打开后手动输入。",
      placeholder:"guid", okText:"打开"});
    if(u===null||u===false)return;
    const q=u.trim(); const url="/v/danmaku/play"+(q?("?guid="+encodeURIComponent(q)):"");
    window.open(url,"_blank","noopener");
  };
  window.dmSave=async function(){
    const msg=$("dmMsg");if(msg)msg.textContent="保存中…";
    try{
      const r=await jpost(API+"config",{
        danmaku_enabled:$("dmEnabled").checked,
        danmaku_autostart:$("dmAuto").checked,
        danmaku_port:Number($("dmPort").value||19321),
        danmaku_api_base:($("dmBase").value||"").trim(),
        danmaku_native_sub:$("dmNativeSub").checked,
        danmaku_sub_offset:parseInt($("dmSubOffset").value||"0",10)||0,
      });
      if(r.code===0){if(msg)msg.textContent="已保存 ✓";toast("弹幕设置已保存");await dmLoad();}
      else if(msg)msg.textContent="保存失败（code="+r.code+"）："+(r.msg||"");
    }catch(e){if(msg)msg.textContent="保存失败："+(e&&e.message||e);}
  };
  window.dmInstall=async function(){
    const msg=$("dmMsg");if(msg)msg.textContent="开始安装（首次约需 1~3 分钟）…";
    try{const r=await jpost("/v/api/ext/danmaku/install",{});
      const d=(r&&r.data)||{};
      if(msg)msg.textContent=r.code===0
        ?(d.running?"安装完成，已自动启动 ✓（无需填外部地址）":"安装完成，点「启动」即可使用 ✓")
        :"安装失败："+(r.msg||("code="+r.code));
      if(r.code===0)toast("弹幕组件已就绪");
      dmRefresh();
    }catch(e){if(msg)msg.textContent="安装失败："+(e&&e.message||e);}
  };
  window.dmStart=async function(){
    const msg=$("dmMsg");if(msg)msg.textContent="启动中…";
    try{const r=await jpost("/v/api/ext/danmaku/start",{});
      if(msg)msg.textContent=r.code===0?"已启动 ✓":"启动失败："+(r.msg||("code="+r.code));
      dmRefresh();
    }catch(e){if(msg)msg.textContent="启动失败："+(e&&e.message||e);}
  };
  window.dmStop=async function(){
    try{await jpost("/v/api/ext/danmaku/stop",{});toast("已停止");dmRefresh();}catch(e){}
  };
  window.dmUninstall=async function(){
    const ok=await uiConfirm({title:"卸载弹幕组件",body:"会删除已下载的 danmu_api 源码与依赖（数据目录内），弹幕随即停用。",danger:true});
    if(!ok)return;
    try{await jpost("/v/api/ext/danmaku/uninstall",{});toast("已卸载");dmRefresh();}catch(e){}
  };
  window.dmTest=async function(){
    const title=($("dmTestTitle").value||"").trim();const msg=$("dmTestMsg");
    if(!title){if(msg)msg.textContent="先填片名";return;}
    if(msg)msg.textContent="匹配中…";
    try{
      const r=await jpost("/v/api/ext/danmaku/search",{title,
        season:Number($("dmTestSeason").value||1),episode:Number($("dmTestEpisode").value||1)});
      const d=(r&&r.data)||{};
      if(!d.matched){if(msg)msg.textContent="未命中（"+(d.reason||"no_match")+"）";return;}
      const c=await jpost("/v/api/ext/danmaku/comments",{episode_id:d.episode_id});
      const n=((c&&c.data&&c.data.count)||0);
      if(msg)msg.textContent="命中："+(d.anime_title||"")+" · "+(d.episode_title||"")+" · "+n+" 条";
    }catch(e){if(msg)msg.textContent="测试失败："+(e&&e.message||e);}
  };

  /* ---- 页面进入钩子 ----
     导航按钮调用的是模块内的 switchPage，window.switchPage 只是导出别名，
     包装 window 上的函数无法拦到点击；这里用 MutationObserver 直接盯 .page.active，
     无论从导航、底栏、更多菜单还是外部调用进入都能触发。 */
  const HOOK={playback:()=>{playLoad();dmLoad();},sources:pyLoad,library:aggLoad};
  let lastActive="";
  function onPageActive(id){
    const page=String(id||"").replace(/^page-/,"");
    if(!page||page===lastActive)return;
    lastActive=page;
    const fn=HOOK[page];
    if(fn)setTimeout(()=>{try{fn();}catch(e){}},240);
  }
  const obs=new MutationObserver(muts=>{
    for(const m of muts){
      const el=m.target;
      if(el.classList&&el.classList.contains("page")&&el.classList.contains("active")){
        onPageActive(el.id);break;
      }
    }
  });
  document.querySelectorAll(".page").forEach(el=>obs.observe(el,{attributes:true,attributeFilter:["class"]}));
  window.v146LoadAll=async function(){await playLoad();await pyLoad();await aggLoad();if(typeof dmLoad==="function")await dmLoad();};
  /* 首屏就是目标页（刷新/深链）时没有 class 变化，补一次进入钩子。 */
  setTimeout(()=>{
    const cur=document.querySelector(".page.active");
    if(cur)onPageActive(cur.id);
  },300);
})();
</script>
</body>
</html>
"""

# 管理页是单文件内联 HTML（约 490KB），启动时预压缩一次；
# 仅对接受 gzip 的客户端返回，避免每次请求重复压缩。
ADMIN_HTML_GZ = gzip.compress(ADMIN_HTML.encode("utf-8"), 6)
