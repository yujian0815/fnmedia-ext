# 飞牛影视 · 在线资源扩展 (fnmedia-ext)

[![Release](https://img.shields.io/github/v/release/yujian0815/fnmedia-ext?display_name=tag&sort=semver)](https://github.com/yujian0815/fnmedia-ext/releases)
[![License](https://img.shields.io/github/license/yujian0815/fnmedia-ext)](LICENSE)
[![fnOS](https://img.shields.io/badge/fnOS-1.2%2B-0b7285)](https://www.fnnas.com/)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776ab)](https://www.python.org/)

给飞牛影视（trim.media）增加一层**可逆的在线内容与解析能力**：在官方影视里直接发现豆瓣榜单、海量分类片库和订阅片源，用原生搜索聚合多个资源站，用飞牛自带播放器起播；同时提供网盘、小雅、TVBox 多运行时解析、二级线路墙、播放诊断和一套完整管理台。

它不是另一个播放器，也不修改官方二进制、nginx 或数据库。扩展通过 Unix Socket 原子接管官方影视接口，停用或卸载后立即还原。

> 本项目**不提供、不存储、不分发任何影视内容或播放地址，也不内置资源数据库**。所有在线内容来自使用者自行配置的第三方接口；请仅用于个人学习与合法观看自有 / 已授权内容。详见文末免责声明。

<p align="center">
  <img src="docs/images/readme-hero.png" alt="fnmedia-ext 功能总览：媒体库、多引擎解析、实时播放诊断" width="100%">
</p>

---

## 为什么是 fnmedia-ext

- **原生体验**：搜索、媒体库、详情、选集、继续观看都在飞牛影视内完成，不额外装播放器。
- **多引擎解析**：纯 CMS、T4、CatVod/JVM、Guard 原生、DRPY/Node、Python Spider 按源选择，尽量不依赖 Android 容器。
- **固定线路不竞速**：二级线路墙点选哪条就播哪条，选集和续播保持同一线路，不被历史最优线路覆盖。
- **可逆接管**：官方 socket 原子换名接管；服务异常时 fail-closed 还原，不破坏官方影视。
- **可观测**：管理台实时播放诊断按当前线路归集整段请求日志，定位哪条线路、哪一步失败。
- **播放基线不变**：以 GitHub v0.2.42 的秒播策略为永久基准，新增功能不改变默认选线、竞速、首片验活、清单与分片语义。

## 功能总览

| 模块 | 能力 |
|---|---|
| 内容发现 | 豆瓣热门四榜、资源站海量四库、T4 选片、小雅分类媒体库、豆瓣/TMDB 元数据、显示与排序 |
| 搜索聚合 | 原生搜索注入【在线】结果、在线前排、跨源聚合、噪音词过滤、片名归一、社区 CMS 兼容 |
| 订阅与解析 | TVBox / 影视仓 / OK影视 订阅导入、订阅源管理、Guard 原生、DRPY、Python Spider、CatVod |
| 网盘与小雅 | 小雅原生 AList 对接、PanSou 网盘高清、夸克/UC/阿里云盘登录与按需转存 |
| 播放 | 二级线路墙、固定线路、多线路切换、选集、续播、收藏/已看、流层去广告 |
| 管理台 | 13 个页面入口（概览/媒体库/网盘与小雅/CMS 源列表/引擎管理/驱动/红果/播放/搜索/网络/访问/数据/关于）、实时播放诊断、源健康画像、子账号观看权限、缓存与更新 |

## 内容库

### 豆瓣热门榜单

后台默认每 6 小时拉取豆瓣周榜与官方 tag 推荐，合成四个虚拟库：

- 🎬 热门电影
- 📺 热门剧集
- 🌸 动漫新番
- 🎤 热门综艺

榜单条目使用稳定的 chart guid，只负责展示；点进详情时才按片名实时聚合内置资源站，命中后挂上可播放 brief，复用既有详情、选集、多线路、续播和代理播放链。源站没有的条目返回「暂无在线片源」，不误导用户。

### 资源站海量分类

额外注入四个可无限滚动的海量库：

- 🎞 海量电影
- 📺 海量剧集
- 🌸 海量动漫
- 🎤 海量综艺

扩展拉取各资源站苹果 CMS 分类表，把子分类归并到四大类，剔除伦理/福利/解说/预告/体育/短剧等脏类；浏览时按页直连详情接口，点开即可播。服务端用全局偏移跨 CMS 页取窗、会话级 guid 去重和不足补页，保证滚动连续、每部片只出现一次。

### 更多内容入口

- **T4 选片**：按 T4 协议接入独立片库，支持分类、搜索、详情、季集与播放；与 CMS 结果共存，同名卡片按来源区分。T4 真机覆盖见 <code>docs/T4_ACCEPTANCE.md</code>。
- **小雅分类媒体库**：把 AList 小雅目录按分类映射成媒体库；开关在小雅对接页。
- **媒体库显示与排序**：控制首页卡片显示、顺序和分组，不改动底层数据。
- **影视元数据**：豆瓣 + TMDB 元数据补全；TMDB Key 在媒体库页配置，连接测试可区分无 Key/无权限/限流/空结果/网络代理失败；源站无封面时复用已缓存的 TMDB 海报，独立库不额外扩大 TMDB 预取。

## 搜索与片源

- 在官方搜索框输入中文片名，扩展聚合多个资源站的在线结果，带【在线】标记，默认排在最前。
- 片名归一化会剥离「国语 / 粤语 / 中字 / 4K / 蓝光 / 完整版」等尾部语言、画质与版本标记，减少同一部片被拆成多组；季集和剧场版等真实差异保留。
- 支持苹果 CMS V10 JSON 接口，也兼容常见社区 CMS 的字段别名与 GBK 响应，非常规源不需要先手工改格式。
- 资源站页支持搜索、按启用状态/类型筛选、分页、启用/停用本页、单源测试、全部测速、一键检测并批量清理失效源（内置源只隐藏，可恢复）。
- **片源质量策略**：按源配置质量权重、优先级和启用状态；折叠保存不会丢自定义权重。
- **源健康画像**：记录各源成功率、延迟和失败类型，配合数据页重置/清理。
- 可选订阅抓取代理、资源站取源代理和版本更新代理，分别用于订阅、取源和更新检查。

自定义源需为苹果 CMS V10 标准 JSON 接口，例如：

    https://example.com/api.php/provide/vod/at/json

搜索请求使用 <code>?ac=detail&wd=关键词</code>，返回 <code>{"code":1,"list":[...]}</code> 即被识别。

## 订阅与解析

### TVBox 订阅

订阅页支持 TVBox / 影视仓 / OK影视 常见订阅地址，兼容 JSON、JSONC、图片内嵌和 base64 订阅。导入时逐站解析并登记线路，记录每条订阅的来源、格式、状态和失败原因；可改名、改刷新天数、立即更新、删除单条订阅，并可选择连带移除该订阅导入的线路。

- 订阅源管理支持搜索、按格式筛选、仅看可用、一键展开和折叠分组。
- 一键检测只读校验订阅地址，按可用/失效标记，可批量删除失效订阅并清理其导入的线路。
- 订阅内线路按 CMS、T4、Guard、DRPY、Python 等类型分别处理，不把不可用类型伪装成可用。

### 多运行时

| 运行时 | 典型来源 | 说明 |
|---|---|---|
| 纯 CMS / T4 | 苹果 CMS JSON、T4 API | 直连解析，不依赖额外运行时 |
| CatVod / JVM | TVBox type=3 dex/jar | 本机 JVM 执行 |
| Guard 原生 | csp_*Guard、订阅自带 jar | 独立分发引擎；支持 DASH 转 HLS、交互登录 |
| DRPY / Node | drpy2 JS 站点 | 本机 Node 执行 |
| Python Spider | base.spider.Spider 脚本 | 隔离子进程执行，带兼容垫片 |
| 红果 Web 内核 | 红果短剧（hongguo-web 1.4.2+fnmedia.2） | systemd 直接运行 Node 内核；默认全员 2 秒/片按需转 H.264 HLS（可拖动、可续播），可选直出解密 MP4 |

- **Guard 原生**：仅当站点 api 为 <code>csp_*Guard</code> 且用户显式导入订阅时下载/校验 jar；逐站报告网盘/需登录态、无适配层、jar 校验失败、探测无内容等原因。支持订阅 jar 的列出、启用、移除，移除时同步停用绑定源。
- **Guard DASH**：源返回 DASH 清单时自动选最高分辨率，交本机 ffmpeg 以 <code>-c copy</code> 转封装为 HLS，不重编码；起播只等首个分片，普通 HLS/CMS 的选线、竞速、首片语义不变。
- **交互登录**：Guard 卡片可打开站点登录页，查看截图、坐标点击、输入账号/验证码/扫码后提交，保存 Cookie 并按域名注入该源后续请求。登录会话按 profile 复用，不把 Cookie 写到其他站点。
- **DRPY / Python**：远程 JS 与 <code>base.spider.Spider</code> 脚本经探测通过后才登记；缺第三方库、超时、无内容逐站报告，不因单站失败拖垮整次导入。
- **红果 Web 内核**：原生内核已换成 <a href="https://github.com/sunnysky123/hongguo-web">hongguo-web 1.4.2+fnmedia.2</a>（MIT，纯 JS、零第三方依赖），由 systemd 直接运行宿主 Node.js ≥ 20，不需要 Python venv、ffmpeg 或任何容器镜像；红果短剧的取流因此从「服务端 ffmpeg 转 HLS」变为「内核直出解密后的 MP4（H.264/HEVC）」，播放侧仍走既有 <code>/direct</code> 通道，起播、续播、线路墙与秒播基线不变。红果片源实测几乎全是 HEVC（<code>bytevc1</code>），而飞牛 Web 播放器是 hls.js 管线、只吃 HLS 清单（给它直链 MP4 会反复重试后报错），而飞牛 App 的播放器跟着 <code>preset.m3u8 → main.m3u8 → 302 /direct</code> 拿到 HEVC MP4 后同样播不出（日志里同一 URL 连取四次），所以<b>默认全员走转码 HLS</b>——内核 <code>compat-tc.js</code> 给一份静态 VOD 清单（2 秒/片、末尾 <code>#EXT-X-ENDLIST</code>、整条连续时间轴、不声明 <code>#EXT-X-DISCONTINUITY</code>），分片由同一个 <code>ffmpeg</code> 会话顺序产出（QSV/VAAPI 优先、失败回退 libx264，2 路并发、成片即缓存，拖动时用 <code>-output_ts_offset</code> 把 PTS 接回绝对时间轴；GOP 按源帧率算，25fps 的剧也不会切出 2.4 秒长分片）。实测生产走 App 真实链路顺序拉 60 片 4.9 秒、中位 17ms/片、0 次转码重启，25fps/30fps 分片都是 2.02~2.08s；hls.js 播放零错误、拖到 100 秒即时出画，续播的 <code>#EXT-X-START</code> 也能正常注入。确认客户端能解 HEVC 时可用 <code>FNM_HONGGUO_WEB_DIRECT=1</code> / <code>hongguo_web_direct</code> / <code>?mode=mp4</code> 切回直出（零 CPU、Range 可拖），<code>FNM_HONGGUO_WEB_HLS</code> / <code>hongguo_web_hls</code> / <code>?mode=hls</code> 则是显式打开转码。内核源码与许可证在 <code>proxy/assets/hongguo-web/core/</code>；兼容层 <code>core/server/src/compat.js</code> 把旧 <code>/api/*</code> 契约映射到新内核接口，驱动与调用方无需改动。管理页仍可切回 Docker 模式（旧 0.14.33 镜像），两边数据目录互不覆盖。

> Guard 原生引擎是独立分发组件，公开源码不包含其二进制；发布安装包通过远程清单按 SHA-256 校验安装。公开源码与完整 FPK 的能力集合不是同一概念，详见文末「已知限制」。

## 小雅与网盘

网盘与小雅页分为四段：接入配置、登录与账号、缓存与清理、小雅对接。

### 小雅

- 原生 AList 对接，不需要额外 Android 容器。
- 线路墙会先按片名/年份做一次小规模静态索引预检，**只有小雅确实有该片时才展示「小雅资源」线路卡**；无资源、超时或异常会短缓存，不再出现点了必失败的幻影卡。
- 已绑定剧集直接出卡；预检和绑定会先按原片名，再去掉「国语/粤语/4K」等尾缀重试；本地缺年份时仅在候选年份唯一时接受。
- 支持电影/剧集选集、302 直链和必要时的转码 relay；兼容版本走直链，只有确需转码的版本才进入 relay。

### 网盘

- 夸克、UC、阿里云盘（网页态）和阿里云盘（开放平台）四种登录入口；登录态、令牌和转存缓存保存在本机。
- **PanSou 网盘高清**作为虚拟手动线，只出现在二级线路墙末尾；不进入全局搜索、不参与测速、永不作默认线。
- 点击网盘卡走与播放页手切网盘一致的 user_pick → arm → 搜索 → 转存 → 原画链路；按需转存到使用者自己的网盘，用于当前播放。
- 不把在线片库落成 STRM 或媒体库；转存只发生在播放时，不改变官方媒体库数据。

## 二级线路墙与播放

- 一级使用独立 <code>fnmedia-line-folder:</code> 目录 guid，不改变原影片 guid 的详情、播放和历史身份。
- 二级按资源站聚合同源解析线/m3u8 线，每个来源只展示一张卡，优先 m3u8/直放线。
- 电影线路卡为 Movie/VOD；电视剧、动漫、综艺等多集内容统一保持 TV、季和真实集数；点击即播当前续播集。
- 固定线路的 play/play 与 media/range 不带 <code>auto=1</code>，不竞速、不被历史最优覆盖；探活失败只标记坏线并返回明确错误，不静默换线。
- 多线路聚合按片名规范化 + 年份归并，同一资源站各成一条线路；线路菜单按 v0.2.42 的资源站去重规则展示。
- 播放进度、收藏与已看按基础影片/集身份记录：<code>fnmedia-line-item:</code> / <code>fnmedia-line-season:</code> 复合 guid 会归一化，复播用 <code>resume_episode</code> 精准定位上次未看完的集与 ts；切换线路不丢进度。

## 实时播放诊断与流层去广告

### 实时播放诊断

管理台「概览」内置实时诊断：当前播放会话按线路归集整段请求日志，最多保留 400 条事件、40 条错误，显示当前线路并逐条列出时间、状态、线路、环节、来源和详情。

- 同一片同一线路累积；切线路或换片自动分段。
- 复制诊断会带线路和整段日志，便于反馈问题。
- 服务端只记录已有请求，不新增探测，不进入起播关键路径。

### 流层去广告

- 通过分片指纹与结构启发式识别烧录在视频流里的广告切片，按原始清单投影删除广告的 <code>EXTINF+URI</code>，保留 KEY/MAP。
- 扫描在后台执行，有并发和单轮预算；不进入起播关键路径，不新增 SPS/分片网络探测。
- 只修改清单，不重编码整片；可单独关闭。
- 正常内容的 CDN 容灾切块、连续编号、常规 DIS 封装边界有负向测试，不会因为相似结构被误删。

## 管理台

管理台是应用内 iframe（<code>/app/fnmedia-ext/</code>），旧的 <code>/v/online-admin</code> 仍保留。

<p align="center">
  <img src="docs/images/admin-library.png" alt="管理台虚拟媒体库页面" width="100%">
</p>
<p align="center"><sub>管理台 · 虚拟媒体库（浅色主题）</sub></p>

当前信息架构：

| 分组 | 页面 | 主要内容 |
|---|---|---|
| 总览 | 概览 | 插件接管状态、实时播放诊断、设备识别、请求来源、统计 |
| 内容 | 媒体库 | 热门资源、海量片库、T4 选片、显示与排序、影视元数据 |
| 内容 | 网盘与小雅 | PanSou、8 类网盘登录（夸克/UC/阿里网页态与开放平台/百度/迅雷/115/光鸭）、转存缓存、小雅分类库与小雅对接 |
| 片源与解析 | CMS 源列表 | 资源站列表、质量策略、质量权重、源健康画像 |
| 片源与解析 | 引擎管理 | TVBox 订阅导入、订阅源管理、Guard 原生与 jar 订阅、DRPY、Python Spider、T4 引擎状态 |
| 片源与解析 | 驱动 | 授权服务地址与解析引擎地址由发行版内置、只在本机直连，不在页面显示也没有修改入口（避免被公网扫描后遭到攻击）；输入发行者发放的授权码即可解锁（口令由授权服务在本机校验、可吊销/过期即时生效，页面不保存明文、不显示内置口令，也不能在本页设置/修改口令）、远程拉取驱动/站点配置包、登记 CMS 源；解锁后可在站点表里新增/修改/删除/校验站点（就是解析引擎的站点配置），新增前可先点「探测」只看识别结果（协议/模板/示例集数/清单可播）再决定是否添加，改地址会重新探测并校验，失败的站点自动停用 |
| 片源与解析 | 红果 | 红果短剧原生内核/Docker 运行方式、内置源部署、诊断与启停 |
| 播放与搜索 | 播放设置 | 播放线路、播放去广告 |
| 播放与搜索 | 搜索设置 | 在线优先、注入条数、噪音词 |
| 系统 | 网络与代理 | 订阅抓取代理、资源站取源代理、版本更新代理 |
| 系统 | 访问与权限 | 子账号默认观看权限、在线/媒体库开关 |
| 系统 | 数据与维护 | 在线缓存、运行缓存管理、健康画像重置 |
| 系统 | 关于与更新 | 支持项目、版本更新、免责声明 |

桌面端为侧栏 + 内容区，移动端为底部五栏 + 「更多」菜单；视觉系统 v2「柔光玻璃」支持浅色/深色/跟随系统。管理台只做展示与配置，不参与播放选线。

## 播放基线

**GitHub v0.2.42 的秒播策略是本项目的永久基准。** 后续新增功能、优化性能、修复缺陷和重构都不得牺牲、替换或变相改变这套体验：

- App/iOS 的显式 line + auto=1 起播方式；
- 网页自动起播与竞速触发条件；
- 默认线、竞速、故障切换、当前线路高亮与稳定码率映射；
- main/preset/seg 的同步等待、单变体、代理与错误返回语义；
- 清单构建、首片验活、分片解密、Range/流式转发；
- 海报默认透传 + 浏览器强缓存；2026-12-19 经用户明确授权增加服务端海报缓存/ETag/304（授权范围与回滚开关见 <code>docs/PLAYBACK_BASELINE.md</code> 第十节，其余既有约束继续有效）。

技术红线与回归入口：<code>docs/PLAYBACK_BASELINE.md</code>、<code>tests/test_playback_baseline_242.py</code>。

## 适配版本

| 项目 | 已验证 / 要求 |
|---|---|
| fnOS | **1.2.0 及以上**（FPK manifest 最低要求） |
| 官方影视应用 | **trim.media 0.9.8-1**（已实测；升级后接口变化可能需要适配） |
| 应用包平台 | <code>all</code>（核心 Python 功能跨架构；Guard 原生引擎/Chromium 依赖本机 x86_64 或 aarch64 运行时） |
| 安装方式 | fnOS 应用中心手动安装 FPK，可安装在 /vol1、/vol2 等数据卷 |
| 依赖 | 官方「影视 (trim.media)」必须保持安装并启用 |
| 网络 | 资源站访问默认直连（不读取代理环境变量）；需要时可在管理台配置取源代理 |
| 签名 | 自 1.4.2 起 Release 安装包使用 fnOS 开发者证书签名 |

> 扩展通过 Unix Socket 可逆接管官方影视接口，不改官方二进制、nginx 或数据库。未来若 fnOS / trim.media 升级后签名常量或接口结构变化，停用扩展会立即恢复官方服务，等待适配即可。

## 下载安装

1. 打开 [Releases](https://github.com/yujian0815/fnmedia-ext/releases)，下载最新的 <code>fnmedia-ext-&lt;version&gt;.fpk</code>。
2. 在 fnOS **应用中心 → 手动安装 FPK** 中选择该文件。
3. 选择应用安装所在存储卷，保持依赖应用 **影视 (trim.media)** 为运行状态。
4. 安装完成后启用「飞牛影视在线扩展」，桌面/应用内会出现 **影视在线扩展管理**。
5. 打开官方「影视」，搜索中文片名即可看到带【在线】标记的结果；也可以直接从注入的媒体库进入。

管理入口为应用内 iframe：<code>/app/fnmedia-ext/</code>；旧的直连路径 <code>/v/online-admin</code> 仍保留。卸载或停用扩展会自动把 <code>/var/run/trim_media.sock</code> 还原给官方影视服务。

升级前建议备份 <code>state/</code>（配置、标题缓存、播放记录、网盘登录态）；卸载时加 <code>--purge</code> 才会连运行配置一起删除。

## 工作原理

    浏览器 / 飞牛 App / iOS / TV
              │
              ▼
       nginx /v
              │
              ▼
    /var/run/trim_media.sock
              │
              ▼
       fnmedia-ext (FastAPI)
       ├─ 普通请求 ───────────────► 官方 trim.media（upstream socket）
       ├─ /search/list ───────────► 聚合在线结果 + 本地结果
       ├─ /item /season /episode /play /stream
       │                            └─ 媒体库 / 线路墙 / 固定线路 / 选集 / 续播
       ├─ /v/api/v1/mediadb|item ─► 豆瓣榜单 + 海量分类 + T4 + 小雅分类
       ├─ /v/media/online/* ──────► HLS / DASH / MP4 反向代理
       └─ /v/api/ext/* ───────────► 管理 API + 管理台

接管由 <code>supervise.py</code> 完成：先在私有暂存 socket 启动服务，校验监听者 exe，健康检查通过后用 <code>renameat2(NOREPLACE)</code> 原子换名；退出或崩溃时原子换回官方 socket（fail-closed）。官方服务本身不被修改。

运行数据保存在安装目录的 <code>state/</code>：

- <code>titles.json</code> / <code>catalog_identity.json</code>：在线标题、媒体与线路身份；
- <code>history.json</code>：在线播放进度、收藏与已看；
- <code>config.json</code> / 订阅与源配置：资源站、订阅、代理与开关；
- <code>guard-engine/</code>、<code>guard-native-runtime/</code>：Guard 引擎与登录 profile（完整包）；
- <code>charts.json</code>：豆瓣榜单缓存。

## 目录

    proxy/
      app.py                主代理：透传、搜索注入、播放伪造、媒体库、管理 API
      supervise.py          Unix Socket 原子接管与回滚
      admin_ui.py           单文件管理台（HTML/CSS/JS）
      providers.py          苹果 CMS 适配、探测与播放页解析
      cmscompat.py          社区 CMS 字段/GBK 兼容
      catalog.py            海量分类库与无限滚动取窗
      charts.py / vlibs.py  豆瓣榜单与虚拟媒体库
      subscriptions.py      TVBox 订阅导入、线路快照与管理
      tvbox.py              TVBox 订阅格式解析
      t4.py / t4_media.py   T4 协议与媒体交付
      store.py              标题/线路持久化、跨源聚合、反查索引
      inject.py             在线条目 → 飞牛 item/stream/play 结构
      history.py            播放进度、收藏、已看与合并
      live.py               实时播放会话与线路日志
      adfilter.py           流层广告识别与清单投影
      posterbadge.py        海报角标/横幅装饰（独立线程池）
      config.py             可热加载配置
    deploy/                 持久 systemd 单元与安装/卸载脚本
    packaging/fpk/          飞牛应用中心 FPK 打包与签名
    docs/                   播放基线、管理台设计、T4 协议与验收
    tests/                  单元、契约、播放基线与页面静态回归

完整包还包含 Guard、DRPY、Python Spider、CatVod、小雅媒体与网盘等运行时模块；这些模块在公开源码中按安全与授权边界裁剪。

## 从源码构建

普通用户建议直接下载 Release 的 FPK。开发者可从公开源码构建基础能力：

    git clone https://github.com/yujian0815/fnmedia-ext.git
    cd fnmedia-ext
    bash packaging/fpk/build.sh

产物在 <code>dist/fnmedia-ext-&lt;version&gt;.fpk</code>。构建脚本会按当前目录生成 FPK；需要完整能力时使用完整源码构建，公开源码构建出的能力集与 Release 完整包不同。

使用 fnOS 开发者证书签名：

需要 fnpack 1.3.3 或更新版本（旧版 1.2.3 不支持签名，会产出未签名包）；`packaging/fpk/build.sh` 会自动检测并下载 1.3.3。

    fnpack cert import -key developer.key -crt developer.crt
    chmod 700 ~/.config/fnpack ~/.config/fnpack/certificates
    chmod 600 ~/.config/fnpack/certificates/developer.key ~/.config/fnpack/certificates/developer.crt
    fnpack cert status
    bash packaging/fpk/build.sh

`fnpack cert status` 应显示 `Developer certificate is ready.`；若证书目录权限过宽（fnpack 会报 permissions are too broad）或证书异常，构建脚本会直接中止，不再静默产出未签名包。未导入证书时仍可用 `--nosign` 产出本地调试包。签名构建完成后脚本会自动调用 `packaging/fpk/verify-signature.py` 验证 RSA-SHA256 签名与逐文件哈希，验证失败则拒绝产出；也可手动运行 `python3 packaging/fpk/verify-signature.py dist/fnmedia-ext-<version>.fpk` 复核。开发者私钥请留在本机受限目录，不要提交到仓库或带入安装包。

签名后包内会生成 <code>META-INF/signature.json</code>、<code>checksums.json</code> 和 <code>developer.crt</code>；签名后不要再修改包内文件。

手工在开发机直装（不推荐用于生产 NAS）：

    python3 -m venv .venv
    .venv/bin/pip install -r requirements.txt
    sudo bash deploy/install.sh

还原 / 卸载：<code>sudo bash deploy/uninstall.sh</code>；加 <code>--purge</code> 连运行配置 <code>state/</code> 一起删，不影响官方数据。

### 测试

    python -m unittest discover -s tests -v
    python -m unittest tests.test_playback_baseline_242 -v

播放基线、公开剥离和页面静态回归是发布前必跑项；构建与测试临时文件请留在工作区，不要写系统盘 <code>/tmp</code>。

发布检查会生成 12-13 GiB 的 public/strip 整树副本。清理工具只匹配 <code>.work/tmp</code> 下超期的这类生成目录，默认预演、不碰运行态与备份：

    python3 tools/clean-work-tmp.py --days 7          # 预演
    python3 tools/clean-work-tmp.py --days 7 --apply  # 真删

<code>tools/run-gate.sh</code> 每次运行会自动清掉 7 天前的同类副本，避免临时目录再次膨胀。

## 已知限制

- **公开源码不是完整包**：为安全与授权边界，公开源码剥离 Guard 引擎、DRPY/Python Spider、CatVod、小雅真实媒体探测、网盘登录/转存、PanSou 等模块；Release FPK 才是统一完整包。公开源码能构建基础 CMS/媒体库/搜索/播放能力。
- **Guard 能力边界**：Android 可见 Activity UI 与系统 WebView 尚未实现；WebView JS 桥、<code>evaluateJavascript</code>、Cookie 同步和交互登录已支持。部分强反爬站点仍可能因登录态、验证码或私有协议不可用。
- **小雅转码**：确需转码的 DoVi / TrueHD 版本偶发 CDN CONNECT TLS 数据泵重置；兼容版本走 302 直链不受影响。项目持续跟进。
- **夸克 302**：夸克 CDN 强制 Cookie，客户端 302 无法携带，因此保留服务端中转；这是平台硬约束，不是可配置项。
- **红果低配缓冲与客户端缓存**：红果短剧依赖 NAS 实时转码/转封装，低配设备起播、拖动或连续播放时可能等待较久；`ios_next_preload_enabled` 默认关闭且只对长于 60 秒的当前集完成后有界预加载一集，不建议低配强行开启。若出现灰条长度异常或自动跳集，先清 App 缓存排除客户端缓存旧播放元数据/续播状态；服务端未截断片源。
- **T4 真机覆盖**：T4 协议、媒体交付和三端共存已有自动测试，但完整真机矩阵仍以 <code>docs/T4_ACCEPTANCE.md</code> 为准，未执行项不会伪装成通过。
- **源会失效**：在线源随时间变化，请用资源站页的测试、健康画像和一键清理维护；源站不可达与客户端不支持编码是两类问题。
- **第三方脚本运行时**：Guard、DRPY、Python Spider、CatVod 与 JS 渲染会在本机执行订阅/源提供的代码，与扩展同用户运行，目前不是容器级沙箱。2026-12-26 起已对子进程环境做最小化/凭据剔除、JS 渲染剥离环境代理；仍请只导入可信订阅与脚本，并限制 NAS 上该服务用户的文件与内网访问范围（容器/命名空间级隔离见 issue #171）。
- **管理台安全**：管理接口可修改配置、订阅、账号与登录态；写接口要求管理员登录态并校验 CSRF，但仍请只在可信内网使用，不要把管理入口直接暴露到公网。

## 问题反馈

遇到播放、媒体库、海报墙或管理页问题，请在管理台首页的「问题反馈」卡片直接填写并提交，不需要跳转 GitHub；版本号、问题类型和提交时间会自动附加，提交成功后可在同一卡片查看处理状态。也可以在 [问题反馈采集池](https://github.com/yujian0815/fnmedia-ext/issues/new?labels=feedback&template=feedback.yml) 提交，卡片会实时显示反馈池状态与最近问题。

提交前请先搜索现有 issue，并尽量写清版本、设备/播放端、复现步骤和报错原文；源站失效类问题也请说明具体影片与线路。

## 安全与隐私

- 配置、Cookie、网盘令牌、播放记录和缓存保存在本机安装目录的 <code>state/</code>，不上传项目服务器。
- 扩展本身不收集遥测；访问豆瓣、TMDB、资源站、网盘和订阅地址时，请求由你的 NAS 直接发往对应第三方。
- 管理台写操作和敏感读接口依赖影视 Web 的管理员登录态，并对写接口做 CSRF 校验；仍建议通过 fnOS 网关/内网访问，不要公网裸奔。
- 第三方接口的可用性、内容合法性和账号安全由使用者自行核实。

## 免责声明

本项目是开源免费的技术研究 / 个人媒体库工具，**本身不提供、不存储、不分发任何影视、图片或播放地址，也不内置资源数据库**；所有在线内容均来自互联网公开的第三方接口与公开榜单，版权归原权利人所有。本项目**不提供、不推荐、不解答任何资源站点的名称、地址或获取方法**，接口由使用者自行配置并自行核实合法性。仅供学习交流与个人合法观看自有 / 已授权内容，请勿商用或传播侵权内容；由此产生的法律责任由使用者自行承担。

## ☕ 为爱发电 · 欢迎打赏

本项目开源、免费、无广告，所有功能均利用业余时间开发与维护。如果它让你的飞牛影视更好用，欢迎扫码请作者喝杯咖啡——你的支持是持续适配新设备、维护源解析和修复问题的动力。

<p align="center">
  <img src="proxy/assets/alipay.jpg" alt="支付宝打赏收款码" width="220">
</p>

<p align="center">支付宝扫码，金额随意 ❤️ · 详见 <a href="DONATE.md">打赏说明</a></p>

打赏完全自愿，不影响任何功能使用，也不对应任何功能承诺或技术支持 SLA。

## 文档

- [更新日志](CHANGELOG.md)
- [播放基线](docs/PLAYBACK_BASELINE.md)
- [管理台视觉系统](docs/ADMIN_UI_DESIGN.md)
- [T4 协议](docs/T4_PROTOCOL.md)、[T4 验收清单](docs/T4_ACCEPTANCE.md)
- [T4 共存](docs/T4_COEXISTENCE.md)、[T4 系列](docs/T4_SERIES.md)
