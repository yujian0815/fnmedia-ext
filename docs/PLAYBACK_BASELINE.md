# 秒播基准方案（严格对齐 v0.2.42）

> **项目不可突破的永久底线：无论新增功能、性能优化、缺陷修复还是重构，都必须坚守 GitHub v0.2.42 的秒播策略。**
> 任何方案与该底线冲突时，先停下并征求用户，不能自行牺牲播放体验。
> 项目级强制规则同时固化在根目录 `AGENTS.md`；交付必须运行 `tests/test_playback_baseline_242.py` 与全量回归。

用户实测 v0.2.42 是秒播最快、海报墙瞬间加载的版本。全量后台预热与服务端磁盘
缓存都是负优化（抢占事件循环/连接池、引入协商往返与同步 IO），已全部移除。

## 一、海报机制（与 v0.2.42 完全一致）

- 纯同源透传：请求即回源图床，服务端【不做任何内存/磁盘缓存】；
- 仅响应 `Cache-Control: max-age=86400`，无 ETag、无 304 协商，浏览器有效期内零请求；
- 保留独立海报 HTTP 客户端（连接池与播放隔离），但不缓存内容；
- 豆瓣等图床按需带 Referer；Pillow 角标仅网盘少数图片触发。

## 二、播放清单缓存（仅内存，对齐 v0.2.42）

- `_PLAYLIST_CACHE` 内存缓存，TTL 120s，上限 600 条；冠军键享 15min stale 宽限；
- 无任何磁盘落盘，重启后靠现场竞速重建。

## 三、固化的竞速参数（DEFAULTS）

| 参数 | 值 |
|---|---|
| `line_fastest` | false（二级线路墙固定点选后默认关闭；管理台可开启）|
| `line_fastest_timeout` | 4.0s |
| `line_fastest_max` | 6 |
| `line_fastest_prefer` | 0.25 |
| `_RACE_CONCURRENCY` | 4 |
| 海报/搜索后台预热 | 已禁用（v0.2.42 按需模式）|

## 四、已移除的负优化（禁止恢复）

- 全量后台预热：`prewarm_hot_full` / `prewarm_catalog_full` 及任务；
- 海报磁盘缓存 `poster_cache.py`、冠军清单磁盘缓存 `champion_cache.py`；
- 海报 ETag/304/immutable 协商；
- 相关配置键已加入 config `_DEPRECATED`，老配置升级自动清除。

## 五、保留的按需能力（无后台常驻重任务）

- linepredict 仅记录真实播放竞速结果；海报/搜索列表不再触发 `schedule_prewarm_title`；
- `start_fill_lines` 仅做同名同年线路数据聚合（最多2并发），不得改变竞速/选线/清单/分片策略；`_prewarm_from_info` / `_warm_preset_lines` 仍保持 no-op，实际有界预热仅限第八节授权的 `_startup_*` 与下一集首片预取；
- T4 源、fnusers 子账号、chartbind 绑定：按需调用。
- TVBox 式二级线路目录只改变展示与入口：一级使用独立 `fnmedia-line-folder:` 目录 guid，不改变原影片 guid 的详情/播放/历史身份；二级按资源站聚合同源解析线/m3u8线，每来源一张卡并优先 m3u8/直放线；电影线路卡为 Movie/VOD，电视剧、动漫、综艺等多集内容统一保持 TV、真实季/集数，点击即播当前续播集；已绑定影片毫秒级返回，冷片首次进入在本次请求内等待绑定，禁止先返回空目录造成“无资源”误解；Season/Episode 使用带线路身份的 guid，每集绑定同一来源线路；固定线路 guid 保留原影片/集身份，play/play 与 media/range 不带 auto=1，禁止竞速和历史最优覆盖，播放记录不得按线路拆分。
- 播放进度/收藏/已看按基础影片/集身份记录：复合 guid `fnmedia-line-item:`/`fnmedia-line-season:` 经 `_normalize_history_guid` 归一化（多集→对应 `episode_guid`，电影→影片 guid）；复播用 `resume_episode` 精准定位到上次未看完的集与 ts，动漫/综艺/剧集共用同一多集续播语义。
- PanSou 网盘高清是虚拟手动线（不在 store、不进全局搜索、不参与测速、永不作默认）。完整版在二级线路墙末尾追加一张网盘卡；公开 lite 构建只保留恒返回 None 的 `_vod_pansou_card` 桩并整文件剥离 `pansou.py`，绝不出现网盘卡。点击网盘卡走 user_pick → arm → 搜索 → 转存原画；`_fixed_media_target` 对 `builtin-pansou::` 返回虚拟 target，stream/list 菜单阶段不预热网盘线。

## 六、2026-11-07 对齐 GitHub v0.2.42 的主链路红线

1. App/iOS 的 `line + auto=1` 直接使用默认线，**不得强制竞速**；仅无显式 line 的网页自动起播才竞速。
2. 榜单绑定采用快源优先（8s 上限）、无可靠匹配再全源 25 秒兜底；完整同名优先，仅允许语言/清晰度后缀并校验年份，禁止任意片名包含（会把《突如其来》错绑为《突如其来的假期》）。快源优先只缩短绑定等待，不放宽匹配。
3. 普通 CMS `main.m3u8` 不得再套 8 秒占位，也不得用 `_MAIN_SERVE_FUT` 合并不同请求；真实清单失败按 242 返回 502/503。
4. 去广告只跑同步本地规则，禁止起播时读取分片 SPS 指纹。烧录广告允许在清单响应**之后**由单并发后台上限 6s 预算扫描分片头 SPS，结果只进进程内缓存；同一媒体清单再次请求时零网络套用缓存切掉广告分片。禁止把该扫描改为同步、进入起播关键路径或因此增加首片等待。
5. 不得恢复海报预热、全量预热或任何服务端海报/清单磁盘缓存；线路菜单按242规则按资源站去重，不为展示条数改成多线串行预取。
6. iOS 1.13 的 `media/range` 使用 `preset.m3u8?from=mr` 直接交付 main 媒体清单，不返回 master；仅发往 iOS 的清单副本把本代理分片缩短为社区同形的 `/v/media/online/seg/<id>.ts`（URL 不带 media guid），由短 ID 映射恢复原 guid/query 后复用原分片端点。旧 `/{mg}/seg/{sid}.ts` 仅作兼容别名并校验 guid。Web/TV 清单和选线语义不变，禁止借此恢复 MKV relay 或全量预热。
7. 固定线路电影与剧集的 `play/info`、`stream/list`、`stream` 必须返回一致的带线路 media/video guid；电影没有 `ep_guid` 时同样用 `episode_guid(online_guid, "", index)` 派生，不得回退基础 video guid。
8. iOS 清单使用 `Cache-Control: no-store` 与 `Connection: close`，避免 fncache 存储旧清单或复用播放前状态；非 iOS 保持原缓存/连接响应头。
9. iOS `stream` 必须复用 `stream/list` 已为当前线启动的 `_warm_playlist` 单飞任务，并等待同一 `_get_playlist_cached` 就绪后再返回；不得另建全线路预热或竞速。返回前用清单 EXTINF 总时长填充 `video_stream.duration`，使后续 preset/main 命中同一内存缓存。清单失败保留原 stream 响应，由既有 HLS 错误路径处理；TV/Web、T4、网盘和直连文件不得走这段等待。
10. iOS 媒体清单必须符合 RFC 8216 的行终止要求：包括最后的 `#EXT-X-ENDLIST` 或分片 URI 在内，最后一行也必须以 LF/CRLF 结束。缺少末尾换行时仅在 iOS 响应副本补一个 LF，不得改动非 iOS 清单字节；内容长度必须同步重算。
11. 固定线路卡的 `stream/list.play_link` 必须使用响应 `video_streams[].media_guid`，与 `files[].guid`、`video_streams[].guid` 及 `play/info` 的线路身份保持一致；不得把页面条目 `fnmedia-line-item:...` 直接拼进媒体 URL。普通条目的 play_link 生成路径保持不变。

## 七、回归验证

1. 216 项单测全过；2. 海报响应头仅 max-age、无 ETag；
3. 服务启动无逐片/无界后台任务，空闲 CPU 接近 0；
4. 实测 App 默认线起播从约 4.7s 降至 0.64s，二次起播毫秒级。

## 八、2026-12-18 用户明确授权（m57131）的极速起播增强

用户就「Guard 极速起播」报告明确回复「A」，授权按报告修改 v0.2.42 的竞速/详情预热/首片验活底线。以下有界增强已获授权；其余红线继续有效，任何进一步扩大仍需用户明确同意。

1. **有界详情/线路墙首片预取**：只对 `_startup_direct` 为真的直连点播 HLS（HTTP(S)、去 query 后 `.m3u8`、非 T4、非 `xsrc/guard/drpy/catvod/spider_src/pyspider/xinmo/resolve/redirect/pan` 标记、非慢线/坏线、URL 不含 `/v/api/ext/`、headers 仅 Referer/User-Agent/Origin/Accept）在详情或线路墙探测时预取首个分片。每次最多选 2 条候选（`_startup_pair`）；原始媒体清单 5s 超时、并发 flight 最多 8、保留原文 ≤512KB；首个 TS 最多同时 2 个、每个 ≤3MB 且校验 188 字节 TS 同步字节；`segprefetch` 仅内存、最多 6 片/24MB、TTL 8s，成功的首片在 TTL 内供同 URL 命中。清单/首片均不落盘；不整体预热全部详情或线路，不改变 `start_fill_lines` 规则。
2. **有界竞速与就绪优先**：网页自动竞速最多选 2 条预热候选；一旦有候选完成分片级验活（`_startup_ready`），仅当默认线仍在竞速或预热候选仍未完成时给予不超过 0.25s 的有界宽限，随后立即结束其余探测。胜者优先选择已有完整首片的候选，其次按 `延迟 - 默认线领先 0.25s` 选最小；竞速成功候选的首片 Range 验活结果记为请求级已验，避免建清单后重复串行探测。iOS 显式 `line + auto=1` 仍直接使用指定默认线、不强制竞速；手动固定线路不自动竞速、不被历史最优覆盖。
3. **下一集预取**：当前集 `play/play` 或 `stream` 成功返回后，仅当当前内容为剧集（`is_tv`）、目标为同一 `online_guid + line` 且 `index+1` 精确匹配、目标满足 `_startup_direct` 时，在后台以单并发（Semaphore(1)）、同 key 45s 冷却预取下一集；清单 7s、首片 5s，要求 ENDLIST、媒体清单、无 `#EXT-X-KEY`/`#EXT-X-BYTERANGE`/`#EXT-X-MAP`、首片为 `.ts`；跳过 iOS；失败静默，不影响当前响应、播放记录、清单、选线或分片转发。
4. **线路墙动态状态（仅展示）**：`_line_wall_state` 优先级 `bad` → `ready`（已缓存首片且未超过 `segprefetch.CACHE_TTL`）→ `resolving`（解析中标记 25s）→ `playable`（300s 内验活成功）→ 空；徽标为 `🟢已就绪 · `、`🔵可播放 · `、`🟡解析中 · `、`🔴暂不可用 · `。仅用于卡片展示，不参与默认线、竞速或选线决策。
5. **播放期搜索降优先**：`live.is_playing()` 仅在最近 25s 内有 `hls/seg/media/direct` 成功拉流（status < 400）时返回真；播放中普通 CMS 搜索并发默认 24（`FNM_PLAYBACK_SEARCH_CONCURRENCY`），重源并发由 8 降为 2（`FNM_PLAYBACK_HEAVY_SEARCH_CONCURRENCY`），空闲恢复原并发；不改变搜索排序、结果与缓存语义，不新增常驻任务。
6. **全量媒体索引改增量**：`Store` 的 `remember_titles`/`remember_merged`/线路合并/`remember_detail`/`remove_title`/`remove_source`/`replace_t4_detail` 仅按变更标题（含 `_prune_memory_locked` 丢弃项）增量更新 `_ep_index`/`_media_index`/`_t4_episode_guids`/`_season_index`/`_t4_seasons`；`_load` 仍全量构建，索引脏时退回一次全量重建。
7. **自动起播与预热复用墙内已验证点播清单**：网页自动竞速（非固定手动线）且 `_STARTUP_PROBE` 为当前候选，或线路墙/点击后台预热构建清单（`_PREWARM_BUILD`）时，允许 `_startup_manifest` 复用 `_WALL_VOD` 中同一集、同一线路、时间戳 `< min(15, segprefetch.CACHE_TTL)`、ENDLIST 且无 KEY/BYTERANGE/MAP、首片为 `.ts` 的清单；不再要求首片整段缓存已就绪（`require_ready=False`），首片由播放器流式请求或后台预取。时间戳过期、请求头变化、加密/嵌套清单或首片非 `.ts` 时仍走原探测流程。`_build_playlist_body` 对无 KEY/MAP 的普通清单复用已解析分片地址并直接改写，短链、加密与紧凑地址保持原处理。iOS 显式线路、手动固定线与历史记录语义不变。

## 九、2026-12-18 用户进一步授权（m58950）的清单/预取策略增强

用户实测后明确选择「做第二种」，授权在第八节边界之外进一步调整预取与清单策略。以下增强在第八节基础上生效；其余红线继续有效，任何进一步扩大仍需用户明确同意。

1. **线路墙前两张直放卡预热**：线路墙当前页返回前，仅对前两张满足 `_startup_direct` 的直放卡后台调用单飞 `_warm_playlist`（清单 120s 内存缓存）；同 key 20s 冷却、缓存新鲜或已在途时跳过，冷却不滑向后续卡片；每张清单构建完成且首片未就绪/未在途时后台预取首个 TS（沿用 6 片/24MB/8s 缓存与 ≤3MB 校验）；iOS 跳过首片预热，不落盘、不无界。
2. **目标线路点击预热**：Web `play/play` 对目标线路始终调用单飞 `_warm_playlist`（此前 `_tgts` 非空时只走 no-op 的 `_warm_preset_lines`，目标实际未预热）；其余线路预取策略不变，仍不新增候选、不串行预取多条 `main`。
3. **首片 join 短等待并让路**：`hls_seg` 遇到同一分片预取在途时只等 `_SEG_PREFETCH_JOIN_WAIT`（默认 0.4s，可由 `FNM_SEG_PREFETCH_JOIN_WAIT` 调至 0.05–2.0s）；超时即取消后台整段预取（`_seg_cancel_prefetch`，由任务 `finally: segprefetch.end` 释放单飞）并回到原有流式回源，不再等慢 CDN 整段下载完。
4. **保持不变**：全量/无界预热、海报/清单磁盘缓存、普通 CMS 长占位、串行多条 `main`、起播同步 SPS、iOS 显式线路竞速、固定手动线/历史记录语义改变仍被禁止。

交付验证除第 4/7 节外，还应明确报告上述增强带来的播放策略差异与 Web/iOS 真机/生产实测结果。

## Web 自动竞速候选排序（2026-12-18）

仅在已开启最快线并进入 Web 自动竞速后，对非固定的剩余名额使用本地证据。保留默认线、历史最快线、码率过滤、坏线与熔断规则、跨源取样、原竞速上限及两个预取名额。排序不会发起新请求。选中候选后仍需按原流程验活。

对合格的直连点播线，优先使用仍有首片的同集、同地址、同请求头清单；其次是本集实测 10 毫秒至 1.5 秒的线路。没有证据、疑似缓存瞬时命中和普通速度保持原序。达到 3 秒的慢线降低优先级。源样本达到判级最小样本（默认 4 次，见第十二节）、最近 30 分钟有记录且累计成功率低于失败率判差线（默认 50%）时排在慢线之后。快慢组内按 250 毫秒分档，档内优先同集近期分片吞吐较高的线路。阈值用于候选排序，不能判定播放失败。

设置环境变量 FNM_DISABLE_ADAPTIVE_RACE=1 可恢复此前的候选排序。不会变更管理页的最快线路开关。

## 十、2026-12-19 用户明确授权（m59952）的全面性能重构

用户明确表示现有播放策略不满意、起播不够快，授权「打破底线」对海报墙加载→线路墙加载→起播全链路做全面重构，以使用体验为第一优先。以下有界实现是此前「海报纯透传/无服务端缓存」「禁止海报或清单磁盘缓存」「禁止预热」等条文的明确例外；未列出的既有底线继续有效。

1. **海报服务端内存+磁盘缓存与 ETag/304**：`proxy/posterstore.py` 提供内存 LRU（800 项/64MB）与磁盘缓存（`state_paths.data_dir('poster-cache')`，6000 文件/640MB，独立 2 线程 `poster-store` 池，索引 2s 防抖原子写）。海报路由先查缓存并返回 `Cache-Control: public, max-age=604800, stale-while-revalidate=86400`、`ETag`，`If-None-Match` 命中回 304；同 key 并发单飞合并；缓存不可用或异常时回退原透传路径。URL 规范化、去重、图床死/慢判定、角标/横幅装饰与失败占位语义保持不变；unittest 与探针默认关闭缓存（`FNM_FORCE_POSTER_CACHE` 可强制开启）。
2. **海报按 host 隔离并发与列表页有界预热**：图床请求改为全局并发上限 16（`FNM_POSTER_GLOBAL_CONCURRENCY`）+ 每 host 4（`FNM_POSTER_HOST_CONCURRENCY`），替代此前非豆瓣图床共用 3 许可；列表接口（mediadb/list、item/list 与热门榜单）响应后后台预取首屏最多 30 张海报（`_POSTER_WARM_SEM` 并发 3、同 key 去重、不阻塞响应、失败静默）。搜索预热仍关闭。
3. **线路墙内存快照与防抖写盘**：`_wall_cache_load/put/forget` 改为进程内内存快照 + 0.4s 防抖原子写回 `line_folders.json`（TTL 6h/最多 500 条不变，测试路径同步写保持确定性）；命中磁盘缓存可免去每次整份 JSON 读解析与重复重投影。
4. **线路墙测速后原地重排/追加**：线路速度探测完成后不再丢弃墙缓存（`_wall_cache_forget`），改为 `_wall_cache_reorder` 按 `_wall_line_speed_key` 原地重排并刷新角标，`_wall_cache_append_xiaoya` 原地追加小雅卡；避免“测速→丢缓存→下次重新投影→小雅超时→再丢缓存”的循环。
5. **墙前最多 4 张直放卡清单/首片预热**：`_WALL_PREWARM_MAX` 由 2 提高为 4；对当前页前四张直放卡（http(s) `.m3u8`、无 skip flags、非 t4/xiaoya/pansou、非坏线）后台单飞预热清单与首片，保留 20s 冷却、缓存/在途跳过、iOS 跳过首片预取与 `_startup_direct` 的首片校验守卫。
6. **已预热/在途清单跳过重复探活**：`_serve_normal` 对满足 `_startup_direct` 且 `_PLAYLIST_CACHE` 有新鲜含分片清单或 `_PLAYLIST_FUT` 在途的目标，跳过 `_ensure_playable` 的重复上游探活，直接复用单飞清单；无缓存、过期、非直放线、固定手动线失败报错与后续换线/占位/502/503 语义不变。
8. **复播/清单命中仍预取首片（2026-12-19 续作，仍属第十节范围）**：`_warm_playlist` 在新鲜 `_PLAYLIST_CACHE` 命中或同 key `_PLAYLIST_FUT` 在途时，网页侧仍调用既有 `_kick_first_seg_for_picked` 预取首片；普通 `_run` 原有的 kick 幂等，iOS 保持跳过，不扩大预热数量、不增加等待、不改选线/清单构建。
9. **单线冷开先出墙（2026-12-19 续作，仍属第十节范围）**：线路墙非强制刷新、已有至少 1 条真线且全源补全在途时，单次请求最多额外等待 `_FOLDER_WALL_QUICK_AGE`（默认 0.9s）即返回现有线路并标 `partial=true`，后台补全继续；无真线、源配置真正变更、强制刷新仍按原分档/硬顶预算等待。不改为显示更多线路而串行预取 `main`。
10. **保持不变**：清单仍无磁盘缓存；iOS 显式线路语义、普通 CMS 不作 8 秒占位、不串行预取多条 `main`、搜索预热关闭、不跑起播同步 SPS、不改变固定手动线与历史记录语义。
11. **首片验活单飞与预热首片并行（2026-12-19 续作，仍属第十节范围）**：同一真实分片 URL 的首片 2KB Range 验活按 `_SEG_VERIFY_TASKS` 单飞共享；`_kick_first_seg_for_picked` 开始首片整段预取后同时启动或加入该验活任务（此前首片在途时直接跳过验活），`_verify_rewritten_first_seg` 优先 join 已有任务；验活在首片预取在途时让 Range 与整片预取竞速，整片先到即判活成功。`_SEG_OK_CACHE` 180s 正缓存、失败判死换线、异常保守放行语义不变；不新增预热候选、不扩大预热数量、不改变固定手动线/历史记录与 iOS 显式语义。

隔离 A/B（同状态数据，新代码 vs v1.4.58，6 并发墙+2 片播放+2 张海报）：线路墙 6 并发命中由 840–850ms 降至 67–147ms（约 6–7 倍）；海报第二次命中等效请求由 961ms 降至 7–26ms（约 37 倍以上，ETag 304 单测通过）；墙后约 2.5s 起播首个可播时间由 0.2–3.4s 降至 0.14–0.33s（上游首片本身慢的线路仍受上游限制）。

## 十一、2026-12-22 用户明确授权的非直放线有界预解析

用户在超界提案中明确选择「继续做非直放线预解析」。以下有界实现是第八/九/十节「预热仅限直放卡」边界的明确例外；其余红线继续有效，进一步扩大仍需用户明确同意。

1. **墙前最多 2 张非直放卡预解析**：线路墙当前页返回后（不阻塞出墙），按墙序对最靠前的最多 2 张非直放卡后台预解析。全局并发上限 2、单卡总超时 10s、同 key 冷却 60s、单飞去重；已缓存/在途/冷却中的卡占用名额，不滑向后面的卡。失败/超时静默降级，点击走原解析流程。
2. **只缓存解析结果**：真实地址等白名单字段存内存（TTL 90s、上限 128 条、不落盘），点开时 `_resolve_if_needed` 同集同线同原始地址命中即复用。不改变选线/竞速/清单/分片语义，不预取首片，不改变固定手动线与历史记录语义。
3. **网盘红线不变**：网盘类（pan 标记、PanSou/小雅虚拟线、地址识别出的网盘分享链接）永不预解析、绝不预转存，stream/list 菜单阶段禁止预热网盘线的既有规则继续有效；T4 维持既有后台探测，不进预解析。
4. **私有线默认拒绝**：Guard/DRPY/CatVod/Python Spider 等私有线仅当私有模块以 `preresolve.register_resolver(kind, fn, side_effect_free=True)` 显式注册无副作用纯解析器（不转存、不登录、不写状态、可取消）后才参与；未注册永不预解析。
5. **开关**：配置 `wall_preresolve_enabled` 默认开（公开解析线为无登录态页面抓取，有界且失败静默）；环境变量 `FNM_DISABLE_PRERESOLVE=1` 一票关闭；unittest 默认关闭。

## 十二、2026-12-22 用户明确授权的排序阈值调优

用户在超界提案中明确选择「继续做排序阈值调优」。模拟选型（七类源站原型、20s 打点、6h，脚本 fnmedia-bench/threshold_sim.py）后只调判级/熔断/记忆门槛与墙证据窗，不改变选线/竞速/清单/分片语义与 v0.2.42 竞速参数；进一步扩大仍需用户明确同意。

1. **sourcehealth 新默认**：连续失败熔断 5→3 次、冷却 180→120s、判级最小样本 6→4、失败率判差 0.6→0.5、平均延迟判慢 12→4s。模拟：中位 4s 慢源判慢检出率 0.3%→100%（4 次打点）、死源检出 5→3 次打点、55% 失败率降级源检出 8→5 次、墙序 top4 坏线占比 1.9%→0.7%；抖动源误熔断时间占比 1.5%→2.4%，快源误判仍为 0。EWMA 方案实测墙序更差，未采用。全部阈值可经 config `health_*` 热调。
2. **冠军线记忆**：TTL 30→60 分钟（与竞速记忆 `_LINE_FAST_TTL` 对齐；模拟命中率 27%→51%、重竞速 15.3→12.3 次/20 次重访）；`linepredict_ttl_min` 此前从未生效，现真正注入，存档旧值 30 自动迁移到 60。落盘持久化默认开（`linepredict_persist`，文件格式不变、过期自动丢弃；`prewarm_mode=persist` 仍同时开启）。
3. **墙吞吐证据窗**：真实播放吞吐供线路墙展示排序的证据窗 180s→30 分钟（`wall_rate_evidence_ttl_min`，与本片实测延迟证据同窗）；播放竞速/静默切线仍只认 180s 新鲜吞吐，语义不变。
4. **一键回滚**：config `ranking_thresholds_preset="legacy"` 恢复全部旧值（dead5/cool180/min6/deg0.6/slow12、冠军 TTL 30min、持久化仅 prewarm persist、墙证据 180s），启动与改配置后即时生效。

## 十三、2026-12-22 用户明确授权的冷墙预算调优 + 搜索连接池化

用户在超界提案中明确选择「继续做冷墙预算/搜索连接池化」。模拟选型
（合成源站分布、24 源扇出，脚本 fnmedia-bench/wall_budget_sim.py；
本机无生产 wall_budget 日志，真实分布需生产日志校准）后只调等待
预算与取源连接复用，不改变选线/竞速/清单/分片语义与 v0.2.42
竞速参数；进一步扩大仍需用户明确同意。

1. **冷墙预算**：非 force 已是首线即出（growth_floor=1），模拟等待
   p50 约 0.4s；hard 4→3s 几乎不省等待且伤 force 完整度、full
   4→3 伤刷新完整度，均保持不变。只动两项：轮询切片
   `_FOLDER_WALL_POLL` 0.2→0.1s（首线量化等待平均少约 50ms）、
   已有 1 线的 `_FOLDER_WALL_QUICK_AGE` 0.9→0.6s（少等 0.3s，
   首墙线数略少、后台补全不变）。全部预算（bind/fast_soft/tier1/
   hard/poll/full_lines/quick_age/补线并发）可经 config `wall_*` /
   `line_fill_concurrency` 热调（带钳制与 tier1≤hard、fast_soft≤bind
   不变量）；补线并发维持 8（NAS 弱 CPU 不再抬高）。
2. **一键回滚**：config `wall_budget_preset="legacy"` 恢复全部旧值
   （poll 0.2、quick_age 0.9，其余同 tuned），启动与改配置后即时生效。
3. **可观测性**：route 墙样本每满 50 个打一行 `wall_budget_summary`
   （total/bind/xiaoya/speed/build 的 p50/p90、线数均值、空墙率），
   上线后 grep 该行即可用真实分布校准预算。
4. **搜索连接池化**：providers 搜索与 catalog 分类/详情批量拉取改走
   `netutil.pooled_async_client`，按 timeout/follow_redirects/verify/
   代理模式+代理 URL 指纹分池跨请求复用（Limits 128 连接/32
   keepalive/30s 过期，池上限 16、引用计数、配置变更指纹失效、
   事件循环绑定、退出统一关闭）；构造失败或配置
   `search_client_pool_enabled=false` 降级回每次新建 client。
   单次搜索内本就共享 client，池化省的是跨搜索的每源 TCP+TLS
   握手（mock 口径：重复搜索墙钟约省一次握手时延、省 24 条连接）。
   探测（probe_source）不池化，避免污染源站延迟测量；unittest
   默认关闭池化（`FNM_CLIENT_POOL_IN_TESTS=1` 强制开）。

## 十四、2026-12-22 用户明确授权的 T4 首墙占位 + 墙缓存落盘降压

用户在超界提案中明确选择「继续做剩下的提案（T4首墙/墙缓存落盘）」。
只动 T4 卡展示时机与墙快照落盘方式，不改变选线/竞速/清单/分片语义
与 v0.2.42 竞速参数；进一步扩大仍需用户明确同意。

1. **T4 首墙占位卡**：T4 探测未出结论（在途或未探）时，首墙尾部先出
   每源一张「探测中」占位卡（can_play=0、无 media/video 身份、不登记
   固定线、不可播），出墙零新增等待；含占位时 partial=True 促客户端
   补拉，后台命中仍丢旧快照、下次刷新出真卡，未命中占位消失。占位卡
   绝不进墙快照落盘（put 剥离），也不阻止快照落盘。缓存命中路径同步
   排探测并投影 T4 尾行——此前命中直接返回从不 kick，重启后 T4 卡会
   缺席到快照 6h TTL。开关 `t4_wall_placeholder_enabled`（默认开，
   环境变量 `FNM_DISABLE_T4_PLACEHOLDER=1` 一票关），关掉即旧行为。
2. **墙缓存落盘降压**：防抖改 trailing（静默
   `wall_cache_write_delay_sec` 默认 2s 后合并写，自首脏起
   `wall_cache_write_max_delay_sec` 默认 10s 封顶，崩溃最多丢封顶窗口
   内的快照更新，快照可重建）；序列化改紧凑分隔符 + gzip level1
   （>64KB 才压）写同一 `line_folders.json`，魔数嗅探兼容旧明文，
   回滚写明文同路径可读；内容哈希未变跳过写盘。回滚：delay=0.4、
   `wall_cache_compress_enabled=false`（或环境变量
   `FNM_DISABLE_WALL_CACHE_GZIP=1`）。

## 十五、2026-12-26 用户授权的 iOS 下一集预加载（默认关闭，1.5.0）

用户要求继续优化并发布 1.5。iOS 现有 relay 播完自动下一集需重新等待转封装；
新增独立体验开关 `ios_next_preload_enabled`（管理台「播放设置 → iOS 下一集预加载」），
默认关闭，关闭时与 1.4.104 完全一致。仅允许以下有界行为，超出仍需用户明确同意：

1. **仅 iOS relay**：当前集 Range/完整 GET 实际出流后触发；probe Range（bytes 0-1）、
   错误/重定向/冷启动等待、play_info 详情浏览、stream 菜单不触发。
2. **当前集稳定后才启动**：首次出流后至少等 20s，且必须等当前集 relay 的 ffmpeg remux
   完成（CPU/带宽回落）、当前集片长 >60s；当前集 180s 内未完成、失败或已被切换则放弃。
3. **同剧同线下一集、最多 1 集**：只取 `index+1` 且线路相同的目标，不跨线路/跨剧；
   预加载阶段全局单飞（同一时刻最多 1 个下一集任务）；同一当前任务 120s 冷却；
   旧当前集任务在等待阶段会被新当前集替换，已进入 spawn 阶段则不强杀。
4. **复用既有 relay 管线**：通过 `_ensure_relay_job` 以 `start=0` 准备下一集，复用既有
   选线结果、清单缓存、job 容量/清理与代际绑定；不新增选线、竞速、清单构建、首片验活、
   分片或客户端起播方式；不写播放进度/历史；T4/网盘/小雅/非 HLS 下一集跳过。
5. **失败静默**：解析/预加载异常仅 debug 日志；不影响当前播放、进度、选线与记录；
   回滚只需关闭 `ios_next_preload_enabled`（即时生效，无状态迁移）。

## 十六、2026-12-29 用户授权的分片并行预拉取 + 内存缓存池

用户明确要求增加分片并行预拉取、设立分片缓存池，并在播放时后台实时预拉取。
以下是有界实现，仅作用于 HLS 分片路径；当前分片回源、流式发送、AES 解密、
网盘分片与 iOS relay 渐进流不改，不预取完整清单、不落盘、不改选线/竞速/清单语义：

1. **顺序窗口**：按清单登记的上游分片顺序，从当前分片推导其后最多
   `seg_prefetch_ahead` 片（默认 3，1..8）；链尾、未知或过期即停止。
2. **并行预取**：窗口内各片分别单飞去重（同 URL 同时只预取一次），全局并发上限
   `seg_prefetch_concurrency`（默认 2，1..8）；只在当前分片已命中缓存或回源
   响应成功之后启动，不进入起播首字节同步关键路径。
3. **内存缓存池**：`segprefetch` 缓存默认 128MB / 64 片 / TTL 120s
   （`seg_prefetch_cache_mb` / `seg_prefetch_cache_ttl_sec` 可调，硬上限 1024MB/600s）；
   普通预取仍取后即删（点播首片保留一次重播），预取失败静默；缓存池注册
   memguard 裁剪回调，内存压力时先清过期再丢最旧一半/四分之三，不触碰在途任务、
   顺序表与加密参数表。
4. **策略不变**：预取仅加速后续分片请求，命中时仍按各端既有响应头契约返回；
   遇 Range 仍可命中缓存并切片 206；AES 片只缓存解密后的明文 TS；网盘分片
   永不预取；分片 URL 签名/白名单校验不变。
5. **开关与回滚**：`seg_prefetch_enabled` 默认开（管理台「播放设置」可关）；
   `FNM_SEG_PREFETCH=0` 一票关闭并清空缓存池；`seg_prefetch_ahead=1` 可回退为
   原先单步下一片语义，`seg_prefetch_cache_mb=24` / `seg_prefetch_cache_ttl_sec=8`
   可回到原缓存规模。

## 十七、2027-01-01 用户授权：NAS 磁盘分片缓存 + 整集预加载

用户要求继续开发「整集预加载 + NAS 磁盘分片缓存」，在第十六节内存池基础上新增有界实现：

1. **磁盘池**：`segprefetch` 增加 `state/seg-cache/` 落盘；默认开启，磁盘上限 2048MB、TTL 86400s
   （`seg_prefetch_disk_mb` / `seg_prefetch_disk_ttl_sec` 可调，生效范围 64-8192MB / 60-604800s）。
   预取分片（含 AES 解密后的明文 TS）写盘；`hls_seg` 内存未命中时查磁盘，命中仍按原有响应头/Range 契约直接返回；
   磁盘写失败、读失败、过期均静默回退原流式回源。
2. **整集预取**：`seg_prefetch_episode_enabled`（默认开，需磁盘池开启）在某个分片链首次点亮时，
   按清单顺序后台预取当前分片之后的整集剩余分片；`seg_prefetch_episode_limit` 默认 0=不限（硬上限 2000）。
   仍受 `seg_prefetch_concurrency`（默认 2）和磁盘容量/TTL 约束；同一分片链只发起一次，后续仍用 3 片窗口接力。
3. **不改变**：当前分片回源/流式发送、AES 解密、选线/竞速/清单、网盘分片、iOS relay、URL 签名校验不变；
   单测/PYTEST 环境默认不启用磁盘池（`FNM_SEG_DISK_FORCE=1` 可强制），避免污染 state。
4. **开关**：`seg_prefetch_disk_enabled`、`seg_prefetch_episode_enabled` 及管理台「播放设置」可即时关闭/调整；
   关闭磁盘池后不再读/写磁盘，已落盘文件保留到下一次清理/TTL。
5. **边界**：此节明确覆盖第十六节“不落盘”的条文；整集预取只作用于普通 HLS GET 分片，会提前占用源站/NAS 带宽与磁盘，
   由配置关闭；按用户要求默认开启。磁盘池不是全库缓存，容量满时按最旧写入淘汰。

