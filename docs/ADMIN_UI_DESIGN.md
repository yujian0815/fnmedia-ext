# 管理台视觉系统（v2 柔光玻璃 · v3 光的呼吸 · v6 换页语言）

管理台是单文件页面（`proxy/admin_ui.py` 的 `ADMIN_HTML`）。视觉层不再手写在这份字符串里，
而是由「令牌 + 设计层 + 动效层 + 注入器」组成，便于以后整体换肤：

| 组成 | 位置 | 作用 |
| --- | --- | --- |
| 令牌 `:root` | `admin_ui.py`（注入器整段替换） | 只有颜色/圆角/阴影/字体/玻璃参数，组件只读变量 |
| 设计层 v2 | `.uiux-build/fnadmin/theme.css` | 布局细节、玻璃卡片、字体排印、深色主题、外观切换器 |
| 动效层 v3 | `.uiux-build/fnadmin/v3.css` + `v3.js` | 交互光效与页面特效（见第 6 节），只做表现、不碰业务逻辑 |
| 注入器 | `.uiux-build/fnadmin/apply.py` → `apply_v3.py` | 幂等注入/更新上面三层，并统一文案 |

`.uiux-build/` 不进仓库，只是设计源；`admin_ui.py` 里的注入块有醒目的起止注释，
**手改会被下次注入覆盖**，要改样式请改 `theme.css` / `v3.css` 后重新注入。
两个注入器分工明确：`apply.py` 管 v2 令牌与设计层，`apply_v3.py` 只追加 v3 的两段，
**必须先 `apply.py` 再 `apply_v3.py`**，v3 的样式要压在设计层之后才能生效。

## 1. 令牌

- 底色 `--bg:#F6F1EA`（暖米白），侧栏与卡片是半透明玻璃：`--sidebar:rgba(255,255,255,.46)`、
  `--card:rgba(255,255,255,.60)`、`--raised:rgba(250,245,239,.72)`。
- 文字：`--text:#2B2724`、`--secondary:#4A433E`、`--muted:#6F6560`（均按 4.5:1 校过）。
- 主色鼠尾草绿 `--accent:#57725B`（白字压上去 5.3:1），点缀玫瑰金 `--rose:#B76E79`、
  `--rose-deep:#9A5B64`（文字可用）、`--gold:#C08A7E`（只做发丝线与描边，不做小字）。
- 语义色 `--ok:#4F7D5B`、`--warn:#8E6A2E`、`--err:#9E4646`。
- 字体：`--serif: 'Cormorant Garamond','Noto Serif SC','Songti SC',serif`（标题、栏目名、数字），
  `--sans: 'Lato','PingFang SC','Hiragino Sans GB','Microsoft YaHei',sans-serif`（正文、控件）。
  Cormorant 以 50 KB base64 内联，只覆盖拉丁字母；中文回落到系统宋体，不额外下载字体。

## 2. 外观模式（浅色 / 深色 / 跟随系统）

- 三态存在 `localStorage["fnmedia-theme"]`：`auto`（默认）/ `light` / `dark`；文档根节点写
  `data-theme="light|dark"` 与 `data-theme-mode`。
- `<head>` 里的首帧内联脚本先落 `data-theme`，避免刷新时先白后黑；`auto` 由
  `prefers-color-scheme` 决定，系统切换时只在 `auto` 下重绘（手动选择优先于系统）。
- 顶栏右侧的圆形按钮打开菜单（浅色 / 深色 / 跟随系统），支持点击外部、`Esc` 关闭；
  按钮 `aria-expanded`、菜单项 `aria-checked`，键盘 `↑↓/Home/End` 可操作；`aria-label` 会读成
  “外观模式：跟随系统 · 深色”这类描述。
- 深色主题不是反色：暖墨底 `#1A1716`、玻璃 `rgba(50,44,42,.72)`、文字 `#EFE7DF`，
  主色提亮为 `#A6C3A3`、玫瑰提亮为 `#D79AA2`，并声明 `color-scheme:dark` 让原生控件同样变暗。
- `meta[name=theme-color]` 随主题切换（`#F6F1EA` / `#1A1716`），移动端地址栏颜色一致。

## 3. 硬性约束

- 不用装饰性 emoji 当图标；图标一律内联 SVG（`function icon(name)`）。
- 不用 `transition: all`，动效必须写明属性。
- 玻璃面板上不允许低于 4.5:1 的小字；半透明背景要按实际合成色校对比度，不能只看十六进制。
- 动效一律在 `prefers-reduced-motion: reduce` 下退化为无动画，不能只是变快。
- 页面必须在 375 / 390 / 768 / 1440 宽度下无横向滚动；表格在窄屏折叠成卡片。

## 4. 改样式与部署

```bash
cd /vol1/1000/Ai工作区
python3 .uiux-build/fnadmin/apply.py                      # 幂等注入 v2（令牌/设计层/文案）
python3 .uiux-build/fnadmin/apply_v3.py                   # 幂等注入 v3（动效层），必须后跑
cp fnmedia-ext/proxy/admin_ui.py /vol2/@appcenter/fnmedia-ext/repo/proxy/admin_ui.py
systemctl restart fnmedia-ext.service
curl -s --unix-socket /vol2/@appcenter/fnmedia-ext/fnmedia-ext.sock http://localhost/v/online-admin | head -c 200
```

注入器每次都会：替换令牌块 → 重写设计层（含字体 `@font-face`、深色主题、切换器）→
重写外观脚本 → 统一文案。重复运行结果一致（幂等），所以改完 `theme.css` 直接重跑即可。
`apply_v3.py` 同理：按 `/* ===== 设计系统 v3 …` 的起止标记整段剔除后重写，
`admin_ui.py` 里「设计系统 v3」只应出现 4 次（CSS/JS 各两组标记），多于此说明重复注入了。

## 5. 验证清单

- `pytest tests/test_admin_ui_features.py tests/test_guard_admin_ui.py tests/test_playback_baseline_242.py`
- 浅色/深色各过一遍 11 个页面（概览、媒体库、网盘与小雅、资源站、订阅与解析、播放设置、
  搜索设置、网络与代理、访问与权限、数据与维护、关于与更新），确认无横向滚动、无被裁切标题。
- 信息架构：内容（媒体库 / 网盘与小雅）→ 片源与解析（资源站 / 订阅与解析）→ 播放与搜索 →
  系统（网络与代理 / 访问与权限 / 数据与维护 / 关于与更新）；元数据在媒体库、小雅开关在网盘与小雅、
  Guard 引擎在订阅与解析、子账号权限在访问与权限，资源站页只保留资源站列表/质量/健康。
- 切换器：手动三态各点一次 + 刷新保持 + 系统深浅切换时 `auto` 跟随。
- v3 动效：切页看导航光带是否跟着走（含短屏滚动后）、`Ctrl/⌘+K` 打开面板 `↑↓/Enter/Esc`、
  滚过 560px 出现回顶按钮、资源站表头「启用」不折行、空态诊断卡是否铺满卡片主体。
- 播放策略：本设计层只改样式与文案，**不触碰播放线**；发布前仍按 `AGENTS.md` 跑全量回归。

## 6. v3 · 光的呼吸（交互动效层）

v2 解决了「看起来像什么」，v3 只解决「动起来像什么」：全部是表现层增强，
不改 HTML 结构、不改业务函数体、不新增请求，所有钩子都在 v3.js 里用「包装 + 观察」实现。

| # | 效果 | 实现要点 |
| --- | --- | --- |
| 1 | 侧栏导航光带 | `#nav` 内插 `.nav-ind`，JS 按 `offsetTop/offsetHeight` 定位，`translate3d` 0.44s 弹性；短屏滚动后仍对齐，并把当前项滑回可视区 |
| 2 | 顶栏滚动进度 | `.topbar` 的 `::after` 2px 渐变线，宽度 `calc(var(--sp) * 100%)`，`--sp` 由 rAF 节流的滚动回调写入；滚动后顶栏加深阴影 |
| 3 | 请求进行中的流光 | 包装 `window.fetch` 做在途计数，`html.is-loading` 时进度线变成 1.15s 循环扫光 |
| 4 | 卡片聚光 | `pointermove` + rAF 写 `--mx/--my`，`::after` 叠一层径向高光（`z-index:-1`，不挡点击） |
| 5 | 表格行波 | 切页时给表加 `table.rows-in`，`tbody tr` 前 9 行 28ms 递延淡入；行数 > 40 跳过，1.5s 后移除类，避免轮询表反复闪 |
| 6 | 折叠展开揭示 | `.src-detail[open] > .src-detail-body` 重播 `revealY`，同行单元格 `:has(details[open])` 贴顶 |
| 7 | 实时心跳 | 「实时」绿点 `::before` 2.8s 呼吸光环，只动 `box-shadow` |
| 8 | 回到顶部 | JS 建 `#backTop`，`scrollY > 560` 淡入，移动端让开底部导航 |
| 9 | 命令面板 | `Ctrl/⌘+K` 懒建 `.cmdk`，条目取自 `#nav [data-page]`（隐藏项自动跳过），支持中文/拼音过滤与 `↑↓/Enter/Esc`；面包屑右侧 `Ctrl K` 提示 |
| 10 | 提示条升级 | 包装 `window.toast`，改成 `✓/!` 图标 + 文案 + 2.4s 进度条，保留原 `role=status` 播报 |
| 11 | 按压反馈 | `main button:active` 轻压 1px，只对指针设备生效 |
| 12 | 面包屑换气 | 换页时当前页名重播 0.34s 上浮淡入 |
| 13 | 数字滚动 | 概览统计与响应码 620/820ms easeOutCubic 递增，`toLocaleString` 保留千分位 |
| 14 | 空态铺满 | 概览诊断卡被右栏撑高且无数据时，`.now-playing:only-child` 让提示面板铺满卡片主体并居中；有数据（面板 + 事件表）时规则自动失效 |

工程约束：

- 用 `:has()` 与 `:only-child` 做「只在特定状态下生效」的分支，避免改 JS 数据流。
- 所有动效属性显式声明，不用 `transition: all`；新增动效全部纳入 `prefers-reduced-motion: reduce` 覆盖块（`v3.css` 末尾）。
- 光效只加在 `@media (hover:hover) and (pointer:fine)` 分支（聚光、行内动作淡入），触屏零开销。
- 开关式状态（`is-loading`、`rows-in`、`.show`）都会自行清理，长期开着轮询的页面不会积累定时器。

实测（1440×900 与 390×844，浅色/深色）：

- 导航光带与当前项逐像素对齐（切页后 `delta = 0`），短屏 620px 滚动后仍对齐，当前项自动滑回视野。
- 进度线：`scrollY=700` 时 `--sp`≈0.78、线宽按比例增长；滚到底为 1。
- 命令面板：11 项、过滤「资源」剩 1 项、`Enter` 跳到资源站；`Esc` 关闭并还原滚动。
- 表头「启用」行高 42px 单行；行波第 2 行延迟 28ms；1.5s 后 `rows-in` 自动移除。
- 深色下光带为 `rgba(255,255,255,.094)`、当前项文字 `rgb(183,208,179)`。
- 11 个页面逐页切换：无横向滚动、`active` 与光带位置全部正确。

## 7. v4 动效对话框 + v5 · 翼幕（页面切换与过渡层）

### 7.1 v4：自定义对话框（替代原生 `alert/confirm/prompt`）

浏览器原生弹窗会打断页面节奏、无法与视觉系统统一，条目 4 的要求是「全局按钮的提示都不要用网页原生弹窗」。`v4.css` / `v4.js`（生成器在 `.uiux-build/fnadmin/`）提供 `uiConfirm` / `uiAlert` / `uiPrompt`，全部 Promise 化：

- 遮罩 `backdrop-filter: blur(7px) saturate(118%)`，面板 24px 圆角，入场 `translateY(14px) scale(.955) → 0`、380ms `cubic-bezier(.34,1.24,.64,1)`。
- 图标环按 `kind` 染色：`danger` 玫瑰、`warn` 琥珀、`info` 主色。
- 键盘：`Esc` 取消、`Enter` 确认、`Tab` 焦点圈定在面板内，关闭后把焦点还给触发元素；点遮罩等同取消。
- 业务代码改动很小：`confirm(...)` → `await uiConfirm({title, body, danger:true})`，`alert(...)` → `await uiAlert({title:"提示", body})`；含 `await` 的函数补 `async`。共迁移 24 处确认、15 处提示，页面里已无原生弹窗调用。
- 已知坑：关闭动画完成后再隐藏面板，若在 170ms 内被重新打开，旧定时器会把新面板 `remove .show`，因此 `close()` 完成时用 `opened` 标记跳过清理，`open()` 里清掉挂起的定时器。

### 7.2 v5：翼幕式页面切换

参考 osply.co 的动作语言（不搬其黑白视觉）：

| 效果 | 实现 |
| --- | --- |
| 切页幕帘 | `.pg-cover` 固定定位，但**只覆盖主体内容区**：`left/top = 侧栏右沿 / 顶栏下沿`，`width/height` 取 `.main` 与视口，顶栏与侧栏不参与动画；纸色面板 + 主色细边 + 上方柔和投影，进 330ms、退 470ms，`cubic-bezier(.87,0,.13,1)`，trail 层延迟 70–90ms 形成拖影 |
| 页标题入场 | `h2.page-title` 按字符拆成 `.ln-mask > .ln`，遮罩内 `translateY(110%) → 0`，42ms 步进、640ms、`cubic-bezier(.19,1,.22,1)` |
| 卡片滚动揭幕 | 首屏之外（第 3 张起）的 `.card` 交给 `IntersectionObserver`（`rootMargin: 0 0 -2% 0`、`threshold: .01`）一次性加 `.in`；**只动 `transform`，不动 `opacity`**，避免卡内文字先透明再变白 |
| 导航 hover | `.nav-item::after` 自下而上 `scaleY(0→1)` 填充（420ms 同族缓动），仅指针设备启用 |
| 按钮 hover | `.small/.ghost/.del::after` 光带斜向扫过，620ms |
| 折叠展开 | `.src-detail[open] > .src-detail-body` 重播 `revUp` 轻微上浮 |

工程约束：

- 三条注入链顺序固定：`apply.py`（v2 柔光玻璃）→ `apply_v3.py`（v3 光的呼吸）→ `apply_v4.py`（对话框）→ `apply_v5.py`（过渡层），各自幂等、只替换自己的标记块；**手工改 `admin_ui.py` 里被标记包裹的区块会在下次注入时被覆盖**。
- 幕帘矩形在每次切换前按 `.topbar` / `.main` 的 `getBoundingClientRect()` 重算，移动端（侧栏隐藏、顶栏 56px）自然贴合；`resize` 时若幕帘可见会同步重算。
- 切页与 `switchPage` 包装一样走 `busy` 闸门，连点导航不会叠幕帘。
- 版心：`@media (min-width:901px)` 下 `.content` 最大 1320px，顶栏左右内边距用 `max(38px, calc(50% - 622px))` 跟随同一版心，面包屑与卡片左沿对齐。
- 全部动效纳入 `prefers-reduced-motion: reduce`：幕帘直接 `display:none`，卡片不经动效。

### 7.3 实测（1440×900 / 1920×1080 / 390×844，浅色与深色）

- 1920×1080：`.content` 宽 1320px、左沿 419px，面包屑左沿 457px 与卡片左沿 457px 一致；顶栏 `padding-left` 自动变 209px。
- 幕帘矩形：桌面 `[248, 66, 1182, 834]`（侧栏右沿 248、顶栏下沿 66），移动端 `[0, 58, 390, 786]`；结束态 `visibility: hidden`、面板复位到 `translateY(100%)`。
- 滚动揭幕：卡片刻意在 `opacity: 1` 全程不变，滚动入视后 `transform: none`；超高卡片（1059px）用 `threshold .01` 也能正常触发。
- 深浅色幕帘底色分别为 `var(--bg)` 与 `#12100f`。


## 8. v6 · 换页语言（参照 osply.co 拆解）

参照站点 `https://www.osply.co/`（Webflow + GSAP 3.15 + Lenis），逐项拆出可迁移的动作语言，再按后台的约束重做，不搬它的黑白排版视觉。

### 8.1 osply 的原动作与我们对应的实现

| osply 原动作 | 原参数 | 后台实现 | 落点 |
| --- | --- | --- | --- |
| 跨文档 View Transition：旧页上移压暗、新页自下浮入 | 1.2s，`cubic-bezier(.65,.05,0,1)`，old `translateY(-25%)` + `brightness(.35)` | 同文档 View Transitions，压到 0.62s，old `translateY(-7%) scale(.994)` + `brightness(.82)`，new 从 `translateY(5.5%)` + `opacity .45` | `v6.css` §1、`v6.js` `wrapSwitch()` |
| 固定外壳不参与换页 | 站点为多页导航，天然不动 | 侧栏/顶栏/底部导航各给 `view-transition-name`（`ui-rail`/`ui-bar`/`ui-dock`），快照组 `animation:none`，只有根快照动 | `v6.css` §1 |
| `data-split="heading"` 行级遮罩标题 | 1.2s、stagger .08、power4.out | 标题按字符拆遮罩，按视觉行分组，行间 90ms、行内 16ms，680ms `cubic-bezier(.19,1,.22,1)` | `v5.js` `revealTitle()` |
| `.background-link` 用 `clip-path: inset()` 自下而上擦除填充 | 0.6s power3.out | `.icon-action` 的 `::before` 渐变底 `inset(100% 0 0 0)` → `inset(0)`，460ms 同族贝塞尔；图标轻微右上位移 | `v6.css` §2 |
| 箭头 `yPercent 0→200` 循环 | 1s expo.out、repeatDelay 1 | 后台不需要常驻循环，改为 hover 时图标 1px 位移（避免长表格里持续闪动） | `v6.css` §2 |
| footer logo 高度随滚动 scrub | ScrollTrigger scrub | 环境光视差层 `.ui-amb`：两个柔光球按 `scrollY×0.055` / `×0.032` 位移 | `v6.js` `onScrollFx()` |
| Lenis 惯性滚动 | `lerp .1` | 自写 rAF 惯性：`lerp .16`、`wheel` 非 passive 拦截、跳过滚动祖先/打开对话框/换页瞬间 | `v6.js` §3 |
| 复制邮箱双层遮罩 600ms | `cubic-bezier(.87,0,.13,1)` | 已由 v5 幕帘承接（同为该曲线），v6 起仅作为 VT 不可用时的降级 | `v5.js` `curtainIn/Out` |

### 8.2 为什么不是照搬

- 站点是 Webflow 多页应用，换页动画走浏览器跨文档 VT；后台是单页切换，因此用同文档 `startViewTransition` 包住 `switchPage`，并在 DOM 结构就位后两帧即取"新页"快照，数据填充留在动画之后，避免长接口把过渡冻住。
- 它的 three.js 作品卡飞入依赖桌面 GPU 与 CDN，后台在 NAS 上跑、还要兼容移动端与老旧浏览器，直接放弃。
- 它 1.2s 的换页节奏对后台偏慢，收在 0.62s；标题/擦除仍保留同族缓动曲线，观感一致但操作不拖沓。

### 8.3 降级与实测

- `VT_OK = !!document.startViewTransition && !reduce`：不支持 VT 或开启减少动效时，`v5.js` 自动回退到幕帘方案；`v6.js` 直接透传原 `switchPage`。
- 惯性滚动只在 `(hover:hover) and (pointer:fine)` 且未开减少动效时启用；`window.__ui6force` 仅用于无头环境自检。
- 实测（headless Chrome 1440×900，模拟 hover/pointer 走 `__ui6force`）：滚轮 600px 时滚动值按 661→673→682→697→708→712→718→722 缓入到 732（页面最大 733），环境光层同步 `translate3d(0,40.3px,0)`；`.icon-action` hover 时 `::before` 的 `clip-path` 为 `inset(0px)`，移开后回到 `inset(99.4% 0 0 0)`。
- 换页后 13 个页面逐页巡检：`nav-ind` 与当前项 `top` 差 0px、标题 `opacity` 均为 1、`scrollWidth` 不超出视口；`::view-transition-group(ui-rail|ui-bar|ui-dock)` 的动画为 `none`。

## 9. v1.4.6 新能力卡（115 / 光鸭 / 转码 / Python 源 / 聚合库）

1.4.6 合并 1.4.116 后，管理台需要在**不改动既有视觉语言**的前提下承接一批新能力。做法是复用现有卡片/表格/表单组件，只补最小样式与页面进入钩子，没有引入新的布局体系。

### 9.1 落点

| 页面 | 新增卡片 | 接口 |
| --- | --- | --- |
| 网盘与小雅 | `#panCard-p115`、`#panCard-guangya`（复用既有扫码登录流程） | `POST /v/api/ext/pan/{p115,guangya}/qr/start|poll`、`/cookie`、`/logout`、`/list` |
| 播放设置 | `#v146PlayCard` 转码与画面处理（含按源片头裁剪表） | `POST /v/api/ext/config`、`GET/POST /v/api/ext/adfilter/head-trim` |
| CMS 源列表 | `#v146PyCard` Python 站源 | `GET /v/api/ext/pysource/list`、`POST /pysource/import|probe|delete` |
| 媒体库 | `#v146AggCard` 聚合库 | `GET /v/api/ext/agglib/list`、`POST /agglib/save|delete` |

### 9.2 工程约束

- **页面进入钩子不能用 `window.switchPage` 包装**：导航按钮调用的是模块内的 `switchPage`，`window.switchPage` 只是导出别名；包装 window 上的函数拦不到点击（1.4.6 踩过）。改用 `MutationObserver` 观察 `.page.active` 的 class 变化，导航/底栏/更多菜单/外部调用都能触发。
- 卡片数据只在进入对应页面时拉取，延迟 240ms 让换页动画先跑完，避免接口慢时过渡被冻住。
- 所有保存都走 `uiConfirm`/`toast`（v4 对话层），不再出现原生 alert/confirm。
- 新增样式只在 `.fx-grid`（表单两列）/`.fx-chips`（成员多选）/`#v146PyText`（脚本文本域）三处，均复用既有 CSS 变量与深色主题覆盖。

### 9.3 后端契约

- `/v/api/ext/config` 白名单新增 `web_transcode`、`play_bitrate_mode`、`play_bitrate_cap_kbps`、`text_blur`、`line_names`、`standalone_fixed_total`、`search_line_wall`、`search_indie_libs`；校验失败返回 400 与中文原因。
- `/adfilter/head-trim` 用 `{items:{<源 id 或显示名>: <秒>}}` 覆盖式写入，`0` 表示删除该源规则；读取时返回 `{trims, sources}` 供表格回填。
- 115 扫码支持 `{"client":"web|tv|wxmini|alipaymini"}`，二维码图片由平台下发时原样透传（本地重画可能扫不出）；光鸭走设备码，`qr_text` 与 `user_code` 同时返回。
- Python 源导入支持 `{url}`、`{text}`、`{name}`，落盘到 `state/pyspider/scripts/<key>.py`；导入后立即出现在列表，删除只删注册记录、保留脚本文件。
- 聚合库要求成员 ≥2 且都是已启用的独立库，否则 400 并指明哪张库不合格。

### 9.4 实测

- 115 扫码：`POST /pan/p115/qr/start` 返回 `qr_text` 与 `qr_png`（官方图），管理台弹窗 220×220 正常显示。
- 光鸭：设备码接口返回 `user_code` 与授权链接；未扫码时 `logins.guangya.logged_in=false`。
- STRM：生成子系统（`#v146StrmCard`、`/v/api/ext/xlib/strm/*`、`xiaoya_strm_auto/dir`）已按需求整体移除；小雅播放直接走 alist 搜索链路，不再写 `.strm` 文件。
- Python 源：导入示例脚本后列表出现 1 条、`probe` 可跑，删除后列表回到空态（脚本保留）。
- 转码与画面：界面改码率上限 3000 → 保存 → `/v/api/ext/status` 读回 3000；片头裁剪表按启用源生成 17 行。
- 聚合库：成员为空时界面提示「还没有可用的独立库成员」，提交不足 2 张库时后端 400 并给出原因。
- 搜索结果线路墙开关（默认关）：勾选状态严格取自 `search_line_wall === true`，缺省渲染为不勾选；默认态保持开发版主线「搜索卡带集数聚合、点开直接播最优线」，勾选后才切成按来源选线路的目录形态，保存后 `/v/api/ext/status` 读回（`tests/test_t4_app.py` 两态都覆盖）。
- 线路显示名：播放设置页按启用源生成 17 行，填 `小雅影院` 保存后 `config.line_names.xiaoya` 落库、`_provider_display("xiaoya")` 即刻返回别名；清空保存即恢复默认名。

## 10. 弹幕可选组件（播放设置页）

### 10.1 界面

- `#dmCard`：状态胶囊（未安装 / 已安装·未运行 / 运行中 / 外部实例）、启用开关、外部实例地址、本地端口、自动启动开关、「官方 App 里以字幕轨显示弹幕」开关（`#dmNativeSub` ↔ `danmaku_native_sub`，默认开）。
- 按钮组：保存设置、安装组件（安装中禁用并 1.5s 轮询进度）、启动、停止、卸载（走 `uiConfirm` 危险确认）。
- 底部「测试匹配」：片名 + 季/集 → 命中标题、集标题与弹幕条数；`#dmLog` 折叠显示安装/运行日志尾巴（`.dm-log`，180px 滚动区）。

### 10.2 工程约束

- 卡片属于仓库自有代码；danmu_api 源码**不随包**，由用户点安装后下载到 `<state>/danmaku/`（AGPL 合规，见 `docs/DANMAKU.md`）。
- 进入播放页时 `HOOK.playback` 同时执行 `playLoad()` 与 `dmLoad()`；弹幕接口 5 秒超时、失败静默，不阻塞页面其它数据。
- 所有按钮都走 `uiConfirm/uiAlert`，不出现原生弹窗。

### 10.3 后端契约

`GET /v/api/ext/danmaku/status`、`POST /v/api/ext/danmaku/{install,start,stop,uninstall,search,comments}`；配置键 `danmaku_enabled`（默认 false）/`danmaku_autostart`/`danmaku_port`（1024–65535 夹取）/`danmaku_api_base`（必须以 http(s):// 开头，≤300 字符）/`danmaku_native_sub`（默认 true，给官方 App 下发 ASS 字幕轨）。

官方 App 字幕轨：`_dm_subtitle_mw` 在 `play/info`、`stream`、`stream/list` 响应的 `data` 上补 `subtitle_guid`（`danmaku.<base64url>`）、`subtitle_link`（`/v/api/v1/subtitle/dl/…`）、`is_subtitle_external=1` 与 `subtitle_streams` 数组项（**App 的字幕菜单读 `/v/api/v1/stream`**）；片名从 `item`、线路卡 guid、`media_guid` 反查，取不到不下发；`danmaku.ass_for()` 生成 ASS（`\move` 滚动 / `\an8` `\an2` 固定），结果落 `<state>/danmaku-ass/` 缓存 6 小时。网页客户端不注入、已有官方字幕不覆盖。

### 10.4 实测（2026-12-06）

- 真实安装：下载 1.2MB 源码 + `npm install --omit=dev` + 裁剪 → **50.0s / 37.4MB**，`.installed` 落盘，`start` 后端口 19351 可连。
- 匹配与取弹幕：`庆余年 S02E01` → `episode_id=10168`，`【qq】 庆余年第二季 第1集 范闲死讯传遍全城`，**42,307 条**弹幕（4.19MB），归一化后 `{time,mode,color,text}`。
- 外部实例模式：管理台胶囊显示「外部实例」，测试匹配同一片返回同一集与 42,307 条。
- 未安装 + 关闭状态：所有接口返回空结果 / `installed:false`，播放链路零请求。
- 各端入口（10.5）：播放设置卡新增「打开弹幕播放页」（带 guid 新窗口打开 `/v/danmaku/play`）与「复制客户端弹幕地址」（`location.origin + /v/danmaku`），地址以只读等宽块展示；TV/手机把该地址填进客户端弹幕接口，走 `/v/danmaku/api/v2/*` 反代，不暴露组件端口。
- 弹幕播放页实测（预览 28801）：`play/info` → 标题「笑探太平镇 / 第 01 集」，hls.js 取到 `main.m3u8`（duration 1199s、readyState 4、无 video error），弹幕 2 条渲染上屏（canvas 非透明像素 1052）；`/v/danmaku/api/v2/match` POST 转发原 body、`comment/42?format=json` 保留 query、OPTIONS 204 带 CORS，未启用时 503 带提示。
- 安装即用（无外部地址）：隔离 state 下 `install` 50s 完成并**自动拉起**，`running=true`、`api_base=""`，直接 `match`/`comments` 命中同一集 42,307 条；外部实例模式下 `install` 返回 400「当前使用外部实例，无需安装」。
- ASS 字幕轨（10.6）：管理台勾选后 `/v/danmaku/ass?title=庆余年&season=2&episode=1` 返回 3000 条 `Dialogue`（`\move` 横移、`\an8/\an2` 固定、按 RGB 转 BGR 着色）；`play/info`（`fnmedia-line-folder:…`）返回 `subtitle_guid=danmaku.…`、`subtitle_link=…/v/api/v1/subtitle/dl/…`。截图 `fnmedia-ext/.work/ui-preview/dm-ass-card2.png`。
