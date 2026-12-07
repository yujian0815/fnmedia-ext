# 影视弹幕（可选组件）

管理台「播放设置 → 弹幕」里的功能是**可选组件**：安装包本身不含弹幕服务，
用户点「安装组件」后才会把开源方案 [huangxd-/danmu_api](https://github.com/huangxd-/danmu_api)
下载到数据目录，并以 Node 子进程的方式运行；也可以完全不装，直接填一个现成的
danmu_api 地址（本机 Docker、另一台 NAS、朋友的实例都行）。

设计上只有一条铁律：**弹幕不进播放关键路径**。所有弹幕调用失败都会静默降级为
「没有弹幕」，不会影响起播、选线、清单或分片。

---

## 1. 为什么是可选组件

| 方案 | 优点 | 问题 |
| --- | --- | --- |
| 打包进 FPK | 开箱即用 | danmu_api 是 **AGPL-3.0**，随包分发会把整个 FPK 拖进 AGPL 义务；体积 +36MB |
| 纯自研抓取 | 无第三方依赖 | 要自己维护爱优腾芒哔的接口与反爬，长期不可控 |
| **可选组件（当前）** | 不污染安装包许可、默认关闭零开销、可换外部实例 | 需要用户点一次安装（约 40–90 秒） |

安装产物全部落在数据目录，卸载即删除：

```
<state>/danmaku/src/          danmu_api 源码 + node_modules（裁剪后约 36MB）
<state>/danmaku/.installed    安装标记（时间 / 来源 / node 路径）
<state>/danmaku/install.log   安装日志（管理页实时回显）
<state>/danmaku/server.log    运行日志
<state>/danmaku-cache/        匹配结果缓存（12 小时）
```

`public_strip` 不涉及本功能：`proxy/danmaku.py` 是我们自己的代码，仓库里没有任何
danmu_api 源码或 node_modules。

## 2. 环境要求

- 本机有 **Node 18+**（飞牛应用中心的 Node 应用即可，路径形如
  `/var/apps/nodejs_v24/target/bin/node`，程序会自动探测）。
- 安装时需要访问 `codeload.github.com` 与 npm registry；离线环境请直接用外部实例。
- 端口默认 `19321`（可在管理页改，1024–65535）。

## 3. 使用

### 3.1 本地组件

1. 播放设置 → 弹幕 → 点「安装组件」（首次约 40–90 秒，期间可继续操作其它页面）。
2. **装好即自动启动**；状态胶囊变「运行中」后直接用，外部地址保持为空即可——默认走
   本机 `http://127.0.0.1:<端口>`。若「随服务自动启动」被关掉，才需要手动点「启动」。
3. 勾选「在播放器中加载弹幕」（默认关，因为弹幕是可选观感项）。
4. 用「测试匹配」输入片名 + 季集，看到「命中：… · N 条」即通了。

### 3.2 外部实例

只有想复用别的机器上的实例时才填「外部实例地址」（如 `http://192.168.1.10:19321`）。
保存后状态显示「外部实例」，此时不会安装、不需要 Node、本机不起任何进程，安装按钮也会禁用。

### 3.3 客户端接入

- **FongMi 影视（TV / 手机）**：设置 → 弹幕 → 类型选 `fongmi`，地址填
  `http://<NAS 地址>:19321`，格式选 `JSON`。danmu_api 原生兼容该协议。
- **Web**：两种都行——① fnOS 影视原生播放器由本服务**自动注入**弹幕层（见第三节 1.1）；
  ② 也可直接用自带弹幕的独立播放页 `/v/danmaku/play`（见第三节 1.2）。

本管理台自己的接口（供后续播放页/脚本调用，均为 POST，失败返回空列表）：

| 接口 | 说明 |
| --- | --- |
| `GET  /v/api/ext/danmaku/status` | 安装/运行状态、进度、日志尾巴 |
| `POST /v/api/ext/danmaku/install` | 下载安装（幂等，已装直接返回） |
| `POST /v/api/ext/danmaku/start` / `stop` | 起停本地子进程 |
| `POST /v/api/ext/danmaku/uninstall` | 停止并删除源码与依赖 |
| `POST /v/api/ext/danmaku/search` | `{title,season,episode,refresh}` → 匹配结果 |
| `POST /v/api/ext/danmaku/comments` | `{episode_id}` 或 `{title,season,episode}` → `{count,items:[{time,mode,color,text}]}` |

配置项（`/v/api/ext/config`）：

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `danmaku_enabled` | `false` | 播放器是否加载弹幕 |
| `danmaku_autostart` | `true` | 服务启动时自动拉起本地组件 |
| `danmaku_port` | `19321` | 本地端口 |
| `danmaku_api_base` | `""` | 外部实例地址；非空时完全不使用本地组件 |

## 4. 数据来源与合规提示

- 弹幕内容来自 danmu_api 抓取的各平台**公开弹幕接口**（弹弹play 协议的聚合），
  版权归原平台与用户；本项目只做展示层的转发与缓存，不做二次分发。
- danmu_api 以 **AGPL-3.0** 授权。这里通过「用户按需下载」使用，不随安装包分发；
  如果你要把它打包进发行版，请先阅读其许可证义务。
- 弹幕是用户生成内容，可能包含剧透、广告或不适宜内容；默认关闭，请自行判断是否开启。

## 5. 故障排查

| 现象 | 处理 |
| --- | --- |
| 安装失败 `下载源码失败` | 本机到 GitHub 链路不稳，重试即可；或用外部实例 |
| 安装失败 `本机没有可用的 node/npm` | 在应用中心安装 Node 应用后重试 |
| 状态「已安装 · 未运行」 | 点启动；仍失败看 `server.log`（端口占用最常见） |
| 测试匹配一直「未命中」 | 该片在弹幕库没有条目；换个季集或换外部实例对比 |
| 弹幕条数为 0 | 该集没有弹幕；属正常，不影响播放 |

## 三、各端怎么看弹幕

服务端只提供「匹配 + 弹幕 JSON」，画面上的字由各端自己画。三条路：

### 1. Web：两条路

#### 1.1 fnOS 影视原生播放器（自动注入，推荐）

代理层在 `/v/*` 的 HTML 响应里补一个 `<script src="/v/danmaku/inject.js" defer>`，
脚本自己找到播放器的 `<video>`，按地址里的 guid 取片名/季/集，叠一层
`pointer-events:none` 的 canvas——**不改官方静态文件、不改播放器 DOM、不拦任何事件**。

- 只对 `text/html`、200、GET 的响应生效；`inject.js` 自己先问
  `/v/api/ext/danmaku/status`，组件没开就直接退出，页面与原来逐字节一致。
- 全屏时弹幕层会挂进 `document.fullscreenElement`，`d` 键开关弹幕。
- 失败全部静默（控制台可用 `?dmdebug=1` 看状态）。
- 代理注入逻辑在 `proxy/app.py` 的 `_dm_inject_html()`，测试见
  `tests/test_danmaku_inject.py`。

#### 1.2 自带弹幕的独立播放页

管理台「播放设置 → 弹幕 → 打开弹幕播放页」，或直接拼地址：

管理台「播放设置 → 弹幕 → 打开弹幕播放页」，或直接拼地址：

```
http://<NAS>:<端口>/v/danmaku/play?guid=<影片/集/线路卡 guid>
```

- 页面自己拉 `/v/media/online/<media_guid>/main.m3u8` 取流（和 Web 播放器同一条链路），
  叠一层 canvas 弹幕，支持开关（D）、透明度、字号、速度、±5s 偏移。
- 季/集从 `play/info` 读，匹配到的就是这一集对应的弹幕；点右上「⚙」调样式。
- 播放进度、选线、清晰度仍走既有接口，不改变播放策略。

### 2. TV / 手机 / iOS（FongMi / OK影视类客户端）：弹幕接口填 FongMi 地址

客户端设置里弹幕类型选 `fongmi`，**弹幕接口**必须填完整接口（不是 `/v/danmaku` 根路径）：

```
http://<NAS>:<端口>/v/danmaku/api/v2/fongmi/danmaku?name={name}&episode={episode}
```

（FongMi 5.x：设置 → 弹幕 → 弹幕接口；`{name}`/`{episode}` 是客户端占位符，
不替换也能用，它会让 POST 表单带上 `name`/`episode`。）

本服务的反代做过两件事：

1. 把请求转发到本机组件（`127.0.0.1:<danmaku_port>`）或外部实例，所以局域网里
   **不需要直连 19321**，也不用额外开端口；
2. 把组件返回的 `[{name,url}]` 里的 `url`（组件按自己看到的 `127.0.0.1:端口` 拼）
   **改写成当前请求的 Host**，指向 `/v/danmaku/api/v2/comment/<id>?format=xml`，
   手机/电视才能真正拉到弹幕 XML。

管理台「弹幕」卡片的「复制 FongMi / OK影视 弹幕接口」就是这一行（按当前访问地址生成）。

### 3. 飞牛官方影视 App（iOS / Android / TV 原生壳）：ASS 字幕轨

飞牛官方客户端是 Flutter + ijkplayer，渲染层里没有弹幕组件（`libapp.so` 内无 danmaku
相关字符串），也没有 WebView 可注入；但它静态链接了 **libass**（`libijkplayer.so` 内有
`ass_render_frame`、`IjkMediaPlayer_libAssRerender`、`FFP_MSG_LIBASS_RENDER_PREPARED`），
字幕层能完整渲染 ASS。于是本服务把弹幕**写成 ASS 字幕轨**随 `play/info` 下发：

- 管理台「弹幕」卡 → **官方 App 里以字幕轨显示弹幕**（`danmaku_native_sub`，默认开）；
- 服务在 `play/info`、`stream`、`stream/list` 的 `data` 里补：
  `subtitle_guid = danmaku.<base64url(片名,季,集)>`、`is_subtitle_external = 1`、
  `subtitle_link = http://<NAS>:<端口>/v/api/v1/subtitle/dl/danmaku...`，
  并在 `subtitle_streams` 数组里追加同名一条；
- **App 的字幕菜单读的是 `/v/api/v1/stream` 的响应**（不是 `play/info`），两处都补才算齐；
  片名从响应 `item`、线路卡 guid、`media_guid` 依次反查，取不到就不下发，避免空字幕轨；
- App 打开那集、播放起来后，字幕菜单里多一条「弹幕」，选中即显示滚动弹幕；
  `\move` 负责横移、`\an8`/`\an2` 负责顶部/底部固定，颜色按原始弹幕色下发；
- 第一次选「弹幕」约 1–7 秒（实时抓评论 + 生成 ASS ≤3000 条），之后同一片名+季集
  走磁盘缓存（`<state>/danmaku-ass/`，6 小时），再选是毫秒级；
- 片名带后缀（「…：谍影行动 粤语版」）时会按 原名 → 去语言后缀 → 去副标题 依次重试，
  **试到真正有评论的条目为止**：只命中同名剧集（有集数但 0 条评论）不会停在空字幕上；
- 网页端不注入这条字幕（网页有自己的 canvas 弹幕层），已存在官方字幕时也不覆盖。

补充说明（2026-12-07）：

- **单集影片统一按 `season=0/episode=0` 下发**：同一部电影在不同接口里季集不一致时，
  会生成多份 ASS，App 选中空的那份就表现为「没有弹幕」；
- **开播即预热**：`play/record` 收到进度后在后台预热当前片弹幕，打开字幕菜单时通常已就绪；
- **别名二次搜索**：中文片名在弹幕库查不到时，用豆瓣 suggest 给的原名/译名（如 `碟中谍8：最终清算 → Mission: Impossible - The Final Reckoning`）再搜一轮；别名缓存 30 天，只在前面的候选全部无评论时才联网，失败不影响主链路；
- **没有数据时给提示**：弹幕源查不到该片时，字幕内容是「本片弹幕库暂无数据（换一部或稍后重试）」，
  并在 30 分钟内直接返回该提示，不再每次都等 5–10 秒。

手动挂载（App 里「添加外挂字幕」填 URL，调试/兜底用）：

```
http://<NAS>:<端口>/v/danmaku/ass?title=庆余年&season=2&episode=1
```

返回标准 ASS（`text/x-ass`），管理台「复制弹幕字幕轨地址」按当前填写片名/季集生成。

> 该路径只改 `subtitle_*` 字段，不动清单/分片/选线；组件不可用或生成失败时
> 中间件直接放行原响应，播放行为与没有弹幕时完全一致。

实测（2026-12-07，FN_Media 1.12.2 / Android）：`/v/api/v1/stream` 响应带
`subtitle_streams=[{title:「弹幕」, codec_name:「ass」, is_external:1}]`，App 菜单出现
「弹幕」，选中后 libass 正常渲染多车道滚动弹幕；《使徒行者2：谍影行动》命中 62,498 条
评论、生成 3000 条事件；同一片名+季集第二次起走磁盘缓存（0.02s）。

> 反代接口在弹幕未启用时返回 `503` 并带提示，不会把客户端的播放打挂；
> `OPTIONS` 预检返回 `204` 且允许跨域，方便网页端直连。

## 四、弹幕烧录版（可选兜底：任何客户端都能看，含 iOS）

> 默认路线是「字幕轨弹幕」（第 3 节）：飞牛官方 App 选中「弹幕」字幕即可，零转码、零额外存储。
> 只有客户端连字幕轨都不支持（例如 iOS 系统播放器）时，才需要本节这种把弹幕烧进画面的兜底方案。

ASS 字幕轨依赖客户端播放器的字幕层（飞牛官方 App 有、iOS 系统播放器没有），独立播放页
和注入只覆盖 Web。要让**所有**客户端（官方 App、iOS、TV、第三方播放器）都看到弹幕，
最稳的办法是把弹幕直接烧进画面：服务端用 ffmpeg 的 `ass=` 滤镜，把同一条 ASS 叠加到
视频帧上，重新切一份 HLS。

烧录版是**独立的一条手动线**，不参与竞速、不改默认秒播：

- 线路墙（`fnmedia-line-folder:` 目录）末尾多一张「弹幕版｜<片名>」卡，点开就是烧录版；
- 默认线、竞速、清单/分片语义完全不变（AGENTS 第 3 节的展示层边界）；
- 首次点开前需要先生成（见下），没生成的集不会出现在卡里。

### 4.0 字幕轨弹幕的时间偏移

片源开头带广告/片头时，弹幕会和正片错位。管理台「播放设置 → 弹幕」里的
**弹幕时间偏移（秒）**（配置键 `danmaku_sub_offset`，范围 −600～600）用来对齐：
正数把弹幕整体延后，负数提前。只作用于字幕轨弹幕（以及烧录时用的 ASS），
改完重新进播放页即可生效；不同偏移各自缓存，互不覆盖。

### 4.1 生成

管理台「播放设置 → 弹幕」卡片底部「弹幕版（烧进画面）」段落：

1. 在飞牛影视里正常播放要做的这一集（浮层/服务端靠 `play/record` 知道当前片名、季、集）；
2. 点「生成弹幕版」，任务进入串行队列，进度（秒数/百分比、编码器）实时显示；
3. 完成后回到该片的线路墙，多出「弹幕版｜<片名>」卡。

也可直接调接口（`guid` 传任意集/线路卡 guid，或依赖当前播放快照）：

```
POST /v/api/ext/danmaku/burn/start
{"guid": "<item_guid>", "line": "<线路名>", "index": 0}

GET  /v/api/ext/danmaku/burn/status
```

生成顺序：`danmu_api` 取弹幕 → `danmaku.ass_for()` 写 `danmaku.ass` → ffmpeg 烧录 →
`index.m3u8 + segNNNN.ts`，只有全部成功才写 `meta.json.state="done"`（半成品不可播）。
文件落 `<state>/danmaku-burn/<series_key>/ep<index>/`，按片(季)分组，最多保留 8 部。

### 4.2 性能与体积（本机实测）

| 编码 | 速度 | CPU |
| --- | --- | --- |
| `h264_vaapi`（iGPU，`/dev/dri/renderD128`） | 约 **2.7× 实时** | 约 0.1 核 |
| `libx264 -preset veryfast -crf 23`（回退） | 约 1.5× 实时 | 约 3 核 |

1080p 输出约 **840MB/小时**；首次点开该集约 4 秒出首片（之后由播放器正常预缓冲）。
VAAPI 不可用时自动回退 `libx264`，功能不受影响。

### 4.3 播放链路

播放器拿到的仍是本进程的 `main.m3u8`：烧录清单与分片**直接从磁盘读**，既不走 CDN，
也不回环抓自己，因此断网/CDN 失效都不影响已生成的集。分片经 `/v/media/online/<mg>/seg?u=…`
返回，Range/缓存语义与普通线一致。

> 烧录版是「按集预生成」的方案：没生成过的集、或弹幕源匹配不到的片不会出卡。
> 想每次都实时烧录（起播 +4s、持续占 CPU）可以后续在设置里加实时模式，当前默认预生成。
