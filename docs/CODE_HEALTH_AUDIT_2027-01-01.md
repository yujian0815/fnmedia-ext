# 代码健康与性能审计（2027-01-01，v2.0.1-beta.41）

本次在既有 beta.39 工作树上做增量审计与优化，不改动任何选线、竞速、清单、分片等播放策略（遵守 `AGENTS.md` 与 `docs/PLAYBACK_BASELINE.md`）。

## 审计方法

- 对 `proxy/` 全部模块做 AST 静态扫描：重复函数定义、重复路由、重复函数体、未使用导入、配置读取位置、async 函数内同步阻塞调用。
- 对比 `config.py::DEFAULTS`、`app.py`/各模块的配置回退默认值、`admin_ui.py` 表单键、环境变量默认值。
- 扫描状态目录路径，核对 `state_paths` 统一口径。
- 结合生产 24 小时请求日志（约 1100 条）与函数微基准定位热路径。
- 用 `tools/test-workspace.sh` 跑全量回归；测试状态使用独立 `FNM_STATE_DIR`。

## 已修复的问题

### 1. 热路径配置深拷贝（收益最大）

- **问题**：`config.Config.get()` 每次 `json.dumps/loads` 深拷贝 119 个配置键，实测约 **428µs/次**；item/list、搜索、选集广告过滤、海报等路径每请求多次调用。已有的只读快照 `peek()` 仅 **0.16µs**。
- **修复**：将 14 个模块、127 处只读配置读取改为 `peek()`；用 AST 复核 `peek()` 返回值无任何就地修改。测试桩同步更新。
- **额外发现**：`guard_native_deep` 读取了不存在的配置键（幽灵键），实际由 `_GN_DEEP_ENABLED` 常量硬关闭；已去掉无效配置读取并修正注释。

### 2. 配置回退默认值冲突

以下调用默认值与 `config.py::DEFAULTS` 不一致，已统一（生产配置已有键，不改变现有行为，只修复缺键/旧配置回退）：

| 键 | 旧回退 | 新回退（与 DEFAULTS 一致） |
|---|---:|---:|
| `guard_playback_fallback` | `True` | `False` |
| `line_fastest_max` | `8` | `6` |
| `linepredict_max_lines` | `2` | `3` |
| `pansou_url` | `""` | `http://127.0.0.1:8080` |
| `pansou_cloud_types` | `""` | `quark,uc,aliyun,115,guangya` |

### 3. 状态目录口径分裂

- **问题**：adfilter/chartbind/charts/config/guard/hot/linepredict/marks/skip_marks/subscriptions/t4_browser/titleposter/providers/pan 七模块等直接拼 `repo/state`，不识别 `FNM_STATE_DIR/FNM_DATA_DIR`；测试隔离时仍写入工作区 `state/`（实测 `linepredict_fast.json` 被写）。`xlib` 还写到 `proxy/state/xlib`，违反“禁止写 repo/proxy”的约定。
- **修复**：`state_paths` 增加 `state_path()`；上述模块改用它（生产不设环境变量，路径仍是 `repo/state`，无迁移/行为变化）。`xlib` 首次访问用 `state_paths.migrate_tree("xlib")` 迁旧目录。`guard_dash`/`guard_native_engine` 同步统一。
- **验证**：设置 `FNM_STATE_DIR` 后各模块状态路径均落在隔离目录；测试全过程不再改工作区 `state/`。

### 4. 海报热路径

- **token 重复解码**：同一海报 token 在一次请求里被 `_poster_tok_meta/_crop/_alt` 与 `_decode_poster_tok` 各解一次（4 次 base64/zlib+JSON）。新增 `_decode_tok`/`_poster_tok_json` 的 512 项 LRU，统一复用单次解码结果。
- **ETag 重复计算**：`_poster_build` 已算 blake2b，`schedule_put` 又算一遍。`PosterStore.schedule_put/put_memory` 支持复用调用方 etag。
- **Pillow 阻塞事件循环**：片名兜底海报 `titleposter.render`（读盘/模糊/JPEG 编码/扫描淘汰）原在事件循环同步执行。新增独立 2 线程 `_TITLE_POSTER_EXEC`，`_serve_online_poster` 全部改走 `_poster_fallback_async`；`ext_title_poster` 同样移出事件循环，未占用 asyncio 默认线程池。
- **线程安全**：`titleposter` 字体缓存加锁，磁盘临时文件名加入线程 id，避免双线程写同名 `.tmp` 竞态。

### 5. 重复执行与重复代码

- **搜索排序重复**：`_search_stable_briefs` 内部已对 union 结果执行 `_search_order`，`online_search` 随后又排一次；删除第二次重复排序/去重。
- **死定义**：`app.py` 中旧 `_wall_cache_load` 被后定义覆盖（且不兼容 gzip/内存快照）；`hongguo_native.py` 中旧 `_version_tuple` 被后定义覆盖。两者均删除，只保留实际生效实现（行为不变）。
- **未使用导入**：清理 `app.py` 的 hotmod/marksmod/is_online_guid、panuc 的 uuid、pan115 的 random、panguangya 的 base64/httpx、providers 的 requests/`_json`。
- **硬编码路径**：`catalog._stream_path()` 异常兜底里的 `/vol3/@appcenter/...` 改为仓库相对路径。

### 6. 客户端画像缓存

`client.parse_user_agent` 增加 256 项 LRU（`Client` 为 frozen dataclass，可安全共享）；`_client_of` 增加 `request.state._client_profile` 请求级缓存。中间件、规整、日志对同一请求多次判定不再重复做 UA 子串匹配。

### 7. 网盘模块契约对齐

- `pan115` / `panguangya` 的缓存占位函数返回值改为与夸克/UC/阿里一致的 `{count,size,oldest_age}` 与 `{deleted,freed,reason}`，避免未来接入统一清理循环时把 dict 当 int。
- `panuc.cache_touch` 补上 10 分钟落盘限频，与 `pan.py`/`panali.py` 一致，减少播放过程中的无意义写盘。

## 审计发现但有意保留的项目

| 位置 | 现状 | 保留原因 |
|---|---|---|
| `app.py` 的 `_pansou_*`、`_vod_pansou_card`、`_xiaoya_*` 双实现 | 公开/lite 桩 + `PRIVATE` 块真实现 | `tools/public_strip.py` 的公开构建剥离机制依赖这些桩，删除会破坏 lite 包 |
| `pan.py` 与 `panuc.py` 大量同体（约 700 行） | 夸克/UC 规则引擎近似复制 | 涉及网盘凭证、风控与多套接口；需单独开重构批次做全量回归，本次不做高风险合并 |
| `_norm_title` / `_clean_title` / `_cn_season_number` 多份实现 | 语义各不相同（搜索、网盘标题、季号） | 同名不同义，合并会改变匹配行为；保留并在本记录标记 |
| `_bg_task/_bg_done` 四份 | app/catalog/hot/xlib 各自持有任务集合 | 行为一致但依赖各自模块状态；抽取公共模块需同步 packing/测试，收益低 |
| `providers.py`/`catalog.py` 无调用旧函数 | 1.4.116 合并遗留或待接线 | 可能为外部/后续接线 API，先不删除 |
| `transcode._ROOT` | 仍是 `proxy/state/transcode` 临时转码缓存 | 属于可丢弃临时文件，不是持久状态；不改路径避免转码期间旧任务失联 |

## 验证

- 全量测试：`Ran 3243 tests ... OK (skipped=9)`（新增 `tests/test_code_health_opt.py` 4 例；冻结件 `test_search_open_chain_qa.py` 未改动，检查 PASS）。
- 原先全量失败的 `test_beta` 是测试 mock 仍指向 `config.get`，已改为 `peek`； `test_entered_two_lines_waits_for_producer_twelve` 单独重跑与第二次全量均通过（第一次为并发计时抖动）。
- 未触碰播放策略：无 `main.m3u8/preset/seg`、选线、竞速、清单、首片验活、分片解密/转发的改动。
