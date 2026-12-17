# 红果短剧内核（hongguo-web 1.4.2）

本文只讲**红果站点是怎么跑起来的**，以及本轮把运行时从 0.14.33 换成 1.4.2 的边界。
播放主链路（选线/竞速/清单/分片/秒播）见 `docs/PLAYBACK_BASELINE.md`，本文任何改动都不得触碰那里的语义。

## 1. 组成

| 部分 | 位置 | 作用 |
|---|---|---|
| 内核源码 | `proxy/assets/hongguo-web/core/` | hongguo-web 1.4.2（MIT），纯 JS、零第三方依赖 |
| 兼容层 | `core/server/src/compat.js` | 把旧 `/api/*` 契约映射到内核接口（本轮新增） |
| 转码通道 | `core/server/src/compat-tc.js` | 默认走这里：静态 VOD 清单 + 单 ffmpeg 会话按需顺序产出 H.264（2 秒一段）；直出需显式开关 |
| 装机/单元 | `proxy/hongguo_native.py` | 复制内核到 `state/hongguo-native/app`、写 systemd 单元、健康检查 |
| 解析驱动 | `proxy/assets/hongguo-resolver/resolver/drivers/hongguo_web.py` | 以 `base=http://127.0.0.1:8787` 调 `/api/*`，`mode=hls` 透传给内核 |
| 站点登记 | `proxy/assets/hongguo-resolver/sites/hongguo_web.json` | `driver=hongguo_web`、`quality=auto` |

运行时只依赖宿主机 Node.js ≥ 20；**不需要 Python venv、不需要 ffmpeg、不需要容器**。

## 2. 数据流

**两条链路**（`_hongguo_hls_mode()`）：**默认全员走转码 HLS**（Web 的 hls.js 与 App 播放器拿到 HEVC 直链 MP4 都播不出，2026-12-09 两次真机反馈）；确认客户端能解 HEVC 时才用 `?mode=mp4` / `FNM_HONGGUO_WEB_DIRECT=1` 切直出 MP4。

Web（默认，浏览器 hls.js 只吃清单）：

```
播放器 → fnmedia CMS(/v/api/v1/play/play)
        → resolver /s/hongguo_web/play/<series>/<n>.m3u8?mode=hls
        → 驱动 /api/detail 取真实 vid、/api/play?mode=hls 取播放描述
        → compat 返回 /api/tc/<vid>/auto/index.m3u8?d=<时长>
        → compat-tc 直接给【静态 VOD 清单】：每片 2.000 秒、共 ceil(时长/2) 片、
          #EXT-X-INDEPENDENT-SEGMENTS、末尾 #EXT-X-ENDLIST（不声明 DISCONTINUITY）
        → app 抓清单，把分片改写成 /v/media/online/<mg>/seg?u=... 代理
        → 客户端请求第 i 片时才起 ffmpeg（-ss i*2 -t 2，QSV/VAAPI 优先，回退 libx264）
        → 单线程 2 路并发，产出后原子改名，同片命中缓存
```

App / TV（原生播放器能解 HEVC）：

```
resolver /s/hongguo_web/play/<series>/<n>.m3u8（不带 mode）
     → 驱动 /api/play → 内核 /stream?vid=&quality=
     → app 探测 Content-Type/ftyp → 302 /direct → 服务端带 Range 回源（206 + MP4）
```

为什么 Web 必须转码（2026-12-09 实测）：飞牛 Web 播放器是 hls.js 管线，把 `/direct` 的直链
MP4 喂给它，`main.m3u8 → 302 → /direct 206` 连试三次后报「直接播放出错」；而且红果整库实测
基本只有 HEVC（`codec=bytevc1`），浏览器多数无硬解。

为什么清单必须是静态 VOD（而不是 ffmpeg 边转边写的 EVENT）：EVENT 清单永远没有
`#EXT-X-ENDLIST`，播放器既不能拖，`_inject_hls_start()` 也拒绝注入 `#EXT-X-START`（续播失效）；
静态清单一次给出全部分片，索引 i 精确对应第 2i 秒，无累积漂移，任意位置都能按需转码。
实测（本机 QSV）：清单 2ms、首片 0.40s、之后每片约 0.25s（单会话连续产出）；浏览器里 hls.js
播放零错误、拖动到 100s（sn=50）即时出画。

产出器是「一个 ffmpeg 会话连续写分片」，不是「每片起一次 ffmpeg」。后者的实测症状就是
真机播放卡顿：每次独立编码都要重新探测/重播种，片与片的帧节奏不连续，播放器每 2 秒撞一次
断点。现在的规则：

- 同一 `vid+quality` 只有一个 `ffmpeg -ss <起始片>*2 -i <内核 /stream> -output_ts_offset <起始片*2>
  -f hls -hls_time 2 -start_number <起始片>` 会话，持续把 `seg_%05d.ts` 写到 `tc-cache`；
  `-output_ts_offset` 保证拖动重启后 PTS 仍接在绝对时间轴上（实测 seg40 = 81.400s），整条清单才是连续时间线；
  GOP 按**源帧率**算（`-g round(fps*2)`，25fps 的剧用 50、30fps 用 60）——写死 60 会让 25fps 的剧
  出现 2.4 秒关键帧间隔、切出 2.42s 分片而清单仍写 `#EXTINF:2.000`，播放器时间轴与媒体对不上、
  真机隔一会儿卡一下；
- 播放器按清单顺序取片，未产出的位置最多等 15 秒（落后超过 60 片或向后跳才会重启会话）；
  已产出位置用 `_worker.m3u8` 里的最大分片序号回填（`publishedMax`）——**不回填的话 curIdx 永远停在起点，
  播到第 30 片就会被误判成「跳转」而重启，用户看到的现象是每分钟卡一下**；
- 判「这一片写完了」看 `_worker.m3u8` 里是否已出现该分片名（hls muxer 写完一片才进清单），
  避免把半截 TS 发给播放器；
- 全局最多 2 个产出器，超了淘汰最久没被请求的那个；
- 清单被请求时顺手把第 0 片预热起来，冷启动那 1.4s 摊进播放器解析清单的空档；
- 任何等待超时都只让这一次请求 503，**绝不能让 Promise rejection 冒到进程级**——Node 24
  默认 `--unhandled-rejections=throw`，2026-12-09 就因为 `withKeyLock` 里对链尾 Promise 调了
  `.finally()`，一次分片超时把整个内核打挂、播放器连接被重置（已改成 `then(done, done)`）。

清单**不再声明 `#EXT-X-DISCONTINUITY`**（2026-12-09 真机反馈后修正）：分片由同一会话连续产出、
重启会话也用 `-output_ts_offset` 接回绝对时间轴，整条清单是一条连续时间线；一旦声明 discontinuity，
hls.js 会在每个 2 秒边界重置时间轴与解码器，真机表现就是周期性卡顿。

**强制任一侧的开关**（优先级从高到低，都是显式覆盖，缺省按客户端类型）：

| 方式 | 写法 | 效果 |
| --- | --- | --- |
| 环境变量 | `FNM_HONGGUO_WEB_DIRECT=1` | 全部直出（含 Web） |
| 环境变量 | `FNM_HONGGUO_WEB_HLS=1` | 全部转码（含 App/TV） |
| 配置项 | `"hongguo_web_direct": true` / `"hongguo_web_hls": true` | 同上，持久化到 `config.json` |
| 单次请求 | 播放地址 `?mode=mp4` / `?mode=hls` | 单个播放器/单次排障 |

「直出优先于转码」：两个开关同时写时按直出处理（用户明确说别转码时不要再占 CPU）。

## 3. 兼容层契约

`compat.js` 只在三个位置与内核交互：鉴权豁免判定、请求分发、健康信息。

| 旧接口 | 内核来源 | 关键字段 |
|---|---|---|
| `GET /api/home?page=` | `Client.browsePage('short_play',{sort:'hot_score'})` | `classes[]`、`items[{id,title,cover,remarks,tags,desc,score,heat}]`、`hasMore` |
| `GET /api/category?tid=&page=` | `browsePage` / `rankPage` | 同上，`tid` 支持 `short/new/comic/ai/rank_hot/rank_new/rank_recommend` |
| `GET /api/search?q=&page=` | `Client.searchPage` | 同上 |
| `GET /api/detail?id=` | `Client.getEpisodes` | `lines:[{flag:'hg',episodes[]}]`、`episodes[{id,name}]`（title 为空时补「第 N 集」） |
| `GET /api/play?flag=hg&id=<vid>` | `/stream` | `type:'native'`、`url:'/stream?vid=..&quality=..'`、`quality.options[auto,1080p,720p,540p]`、`hls:false` |
| `GET /api/play?...&mode=hls` | compat-tc | `type:'hls'`、`url:'/api/tc/<vid>/auto/index.m3u8?d=<时长>'`、`options[].transcode=true`、`codec:'h264'` |
| `GET /api/tc/<vid>/<q>/index.m3u8` | compat-tc | 静态 VOD 清单（2 秒/片、连续时间轴、`#EXT-X-ENDLIST`） |
| `GET /api/tc/<vid>/<q>/seg_XXXXX.ts` | compat-tc | 该片字节（支持 Range；未产出等待，超时 503 + `Retry-After`） |

类别别名保留旧 id（`human→short`、`rank_human→rank_hot`、`rank_comic→rank_recommend`、`rank_ai→ai`），老订阅不会死链。
`quality=auto` 必须存在且排第一：驱动按站点配置的 `quality` 挑 key。

## 4. 鉴权

- 内核自身：所有数据接口要 `x-api-key`（`/api-key`、`/health`、`/ui`、`/img` 除外），限流 60 次/分。
- 兼容层放行：**只对回环地址 + `/stream` 或 `/api/*`**，让解析器服务端直取，不把 `/browse`、`/rank` 等打开。

## 5. 磁盘与升级

- `state/hongguo-native/app`：内核本体（升级时整目录替换，但保留 `server/config/apikeys.json`，本机密钥与 device_id 不重置）。
- `state/hongguo-native/data/stream-cache`：解密后的 MP4 缓存，上限 30 个文件（`HONGGUO_CACHE_MAX_FILES`）。
- `state/hongguo-native/data/download`：手动下载目录。
- `state/hongguo-native/data/tc-cache`（`HONGGUO_TC_DIR` 可覆盖，缺省 `$TMPDIR/hg-tc`）：转码产出的
  H.264 TS 分片，30 分钟未访问即回收；每个 `vid+quality` 一个顺序产出会话（播放结束 90 秒无请求
  即自动退出），全局同时最多 2 个会话。
- systemd：`hongguo-web.service`，`ExecStart=node <app>/server/src/main.js`，`PORT=8787`、`HOST=127.0.0.1`、`MemoryMax=768M`。

## 6. 回滚

1. 停 `hongguo-web.service`。
2. `tar -xzf` 备份包（`state/hongguo-native` 整目录，含旧 0.14.33 的 app/venv/data）回原位置。
3. 恢复旧 `proxy/assets/hongguo-web/runtime.tar.gz` 与旧 `proxy/hongguo_native.py`。
4. 管理页「红果短剧」→ 修复/部署，或 `systemctl restart hongguo-web.service`。

管理页切「Docker 模式」也能回到旧镜像运行时（两边数据目录互不覆盖），但需要本机 docker。

## 7. 验证清单（每次动内核都要跑）

```bash
# 本地/生产：健康 + 契约 + 直出
curl -s http://127.0.0.1:8787/health
curl -s 'http://127.0.0.1:8787/api/home?page=1' | head -c 300
curl -s -o /dev/null -D - -H 'Range: bytes=0-2047' 'http://127.0.0.1:8787/stream?vid=<vid>&quality=auto'   # 期望 206 + video/mp4

# 解析链路（原生端：应 302 到 /stream?...）
curl -s -o /dev/null -D - 'http://127.0.0.1:18821/s/hongguo_web/play/<series_id>/1.m3u8'

# Web 转码链路（浏览器：应返回 #EXTM3U，静态 VOD、2 秒/片、ENDLIST）
curl -s 'http://127.0.0.1:18821/s/hongguo_web/play/<series_id>/1.m3u8?mode=hls' | head -8
curl -s 'http://127.0.0.1:18821/s/hongguo_web/play/<series_id>/1.m3u8?mode=hls' | grep -c '#EXT-X-DISCONTINUITY'   # 期望 0
curl -s -o /dev/null -D - 'http://127.0.0.1:8787/api/tc/<vid>/auto/index.m3u8'
curl -s -o /dev/null -D - 'http://127.0.0.1:8787/health'   # 期望 transcode.enabled=true、encoder=qsv|x264
```

```bash
.work/venv/bin/python -m pytest tests/test_hongguo_native.py tests/test_hongguo_core_compat.py tests/test_playback_baseline_242.py -q
```

## 8. 跟进上游（源失效了怎么办）

上游是单人维护的仓库，红果随时可能改签名 / 改接口 / 改 CDN，**跟进地址只有一个**：

| 用途 | 地址 |
|---|---|
| 仓库（代码、issue） | <https://github.com/sunnysky123/hongguo-web> |
| 发行包（7 平台 zip） | <https://github.com/sunnysky123/hongguo-web/releases> |
| 只订阅新版本（RSS） | <https://github.com/sunnysky123/hongguo-web/releases.atom> |
| 最新版查询（脚本用） | `https://api.github.com/repos/sunnysky123/hongguo-web/releases/latest` |
| 国内加速下载 | `https://ghfast.top/`、`https://gh-proxy.com/` 前缀 + 原下载地址 |

我们只 vendor 源码（`core/`），不随包分发上游的 232MB Node 运行时 zip；vendor 版本在
`proxy/hongguo_native.py` 的 `RUNTIME_VERSION`，升级时对齐它和 `core/package.json`。

**升级流程**（本地验证 → 生产）：

```bash
# 1) 拉新版源码（Linux-x64 zip 里 server/src 就是源码）
M=https://gh-proxy.com/; V=v1.4.2
curl -sL "${M}https://github.com/sunnysky123/hongguo-web/releases/download/${V}/hongguo-web-${V#v}-Linux-x64.zip" -o /tmp/up.zip
unzip -q /tmp/up.zip -d /tmp/up

# 2) 比对兼容层依赖：这些导出必须还在（compat.js 只用它们）
grep -n "browsePage\|rankPage\|searchPage\|getEpisodes\b" /tmp/up/server/src/service/client.js | tail -8

# 3) 覆盖 core/（保留 compat.js / compat-tc.js），再重打四处补丁 + config
#    - require('./compat') 与 auth 的 Compat.localExempt(...)
#    - 路由前 Compat.handle(...)
#    - /health 的 service/version/compat/transcode
#    - config.json launcher.open_browser=false
#    （补丁锚点见 git log，改动集中在 server/src/server.js）

# 4) 冒烟（见 §7），跑 pytest，再 deploy：管理页「红果短剧」→ 修复/部署
```

**源真挂了怎么办**：先从 `core/` 回滚到上一版（git 里有历史），再把 `RUNTIME_VERSION` 与
`core/package.json` 改回去重装；上游如果停更，`core/` 里的签名/解密实现仍可继续用，
失效点通常是 `service/app-source.js` 的取址域名与 `core/pure-sign.js` 的签名算法。

### 管理页「检查内核更新」（2026-12-09 起）

红果页只有一个入口：**检查内核更新**（`GET /v/api/ext/hongguo/kernel?refresh=1`）——点一次
显示本地内核、上游最新 tag 与发布时间，结论一行（已是最新 / 有新版 / 查询失败）。结果缓存
10 分钟（GitHub 未鉴权 60 次/小时），失败不缓存、可立刻重试；直连 `api.github.com` 失败时
依次尝试 `gh-proxy.com`、`ghfast.top` 前缀。

页面上**不放外链、不显示 release 更新内容**：需要看全文自己去 release 页，
`kernel_status()` 的 `notes` 字段仍然返回，只是界面不渲染。

设计上只读：不下载、不替换、不重启，升级仍走「一键修复 / 一键部署」；也不做后台轮询，
无请求时零网络开销。

「本地内核」读取实际安装的 `state/hongguo-native/app/package.json`（读不到时回退插件内置
`RUNTIME_VERSION`），因此手动替换过 app 目录时显示的是实际版本而不是内置常量；
响应同时返回 `bundled`（插件内置版本）。提示文案不再引导用户按 §8 手动改文件：
插件内置已包含上游版本时请点「一键修复」，上游领先插件时等插件升级，切勿手动替换
`proxy/assets/hongguo-web/core`（上游发行包不含 `compat.js`/`compat-tc.js`，替换会导致
`preflight` 报「内核不完整」且一键修复被拦截）。

「一键修复」在 `app/` 缺失、缺少 `compat.js` 或实际安装版本与插件内置版本不一致时，会按内置
`CORE` 重装（保留 `server/config/apikeys.json`）；只有版本与文件都一致时才仅重启服务。

## 9. 上游版本变动记录

| 版本 | 日期 | 变化 | 兼容层影响 |
|---|---|---|---|
| 1.4.2 | 2026-12-16 | 手机端播放器铺满整屏、选集/下载/其他季改底部抽屉；仅 `web/app.js`/`web/styles.css`/`package.json`/`README.md` 变更 | 无（`server/` 与 compat 层未变） |
| 1.4.1 | 2026-12-09 | 清理遗留：`pure-sign.js` 转发 `thl-sign.js`、删 `playback-sign.js` 与未用导出、`/health` 的 `probe` 改 `thl-sign` | 无（`Client` 导出未变） |
| 1.4.0 | 2026-12-03 | 修复剧集详情获取失败 | 无 |
