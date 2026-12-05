# 管理台视觉系统 v2 · 柔光玻璃

管理台是单文件页面（`proxy/admin_ui.py` 的 `ADMIN_HTML`）。视觉层不再手写在这份字符串里，
而是由「令牌 + 设计层 + 注入器」三段组成，便于以后整体换肤：

| 组成 | 位置 | 作用 |
| --- | --- | --- |
| 令牌 `:root` | `admin_ui.py`（注入器整段替换） | 只有颜色/圆角/阴影/字体/玻璃参数，组件只读变量 |
| 设计层 | `.uiux-build/fnadmin/theme.css` | 布局细节、玻璃卡片、字体排印、动效、深色主题、外观切换器 |
| 注入器 | `.uiux-build/fnadmin/apply.py` | 幂等注入/更新上面两层，并统一文案 |

`.uiux-build/` 不进仓库，只是设计源；`admin_ui.py` 里的注入块有醒目的起止注释，
**手改会被下次注入覆盖**，要改样式请改 `theme.css` 后重新注入。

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
python3 .uiux-build/fnadmin/apply.py                      # 幂等注入，可反复运行
cp fnmedia-ext/proxy/admin_ui.py /vol2/@appcenter/fnmedia-ext/repo/proxy/admin_ui.py
systemctl restart fnmedia-ext.service
curl -s --unix-socket /vol2/@appcenter/fnmedia-ext/fnmedia-ext.sock http://localhost/v/online-admin | head -c 200
```

注入器每次都会：替换令牌块 → 重写设计层（含字体 `@font-face`、深色主题、切换器）→
重写外观脚本 → 统一文案。重复运行结果一致（幂等），所以改完 `theme.css` 直接重跑即可。

## 5. 验证清单

- `pytest tests/test_admin_ui_features.py tests/test_guard_admin_ui.py tests/test_playback_baseline_242.py`
- 浅色/深色各过一遍 11 个页面（概览、媒体库、网盘与小雅、资源站、订阅与解析、播放设置、
  搜索设置、网络与代理、访问与权限、数据与维护、关于与更新），确认无横向滚动、无被裁切标题。
- 信息架构：内容（媒体库 / 网盘与小雅）→ 片源与解析（资源站 / 订阅与解析）→ 播放与搜索 →
  系统（网络与代理 / 访问与权限 / 数据与维护 / 关于与更新）；元数据在媒体库、小雅开关在网盘与小雅、
  Guard 引擎在订阅与解析、子账号权限在访问与权限，资源站页只保留资源站列表/质量/健康。
- 切换器：手动三态各点一次 + 刷新保持 + 系统深浅切换时 `auto` 跟随。
- 播放策略：本设计层只改样式与文案，**不触碰播放线**；发布前仍按 `AGENTS.md` 跑全量回归。
