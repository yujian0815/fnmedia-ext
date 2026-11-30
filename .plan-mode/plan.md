# 红果 Web 首播出错修复 + 遗留项攻克（beta.26 / 1.4.2 候选）

## A. 红果 Web 首次播放出错（点重试才好）— 根因已实测
- 实测：冷片第一次 `main.m3u8` **11.05s** 返回**渐进残清单（1 片、无 ENDLIST）**；约 16.7s 后 resolver 才补全 31 片+ENDLIST。Web 播放器拿到残清单即报错；重试命中全清单正常。App 容忍残清单故无问题。
- 修复（仅 Web 客户端路径，App 不变）：复用盘搜已真机验证的「占位 live → 就绪转全清单」机制：
  1. `proxy/app.py` 新增 `_HG_PLAY_JOB`（mg→single-flight task）：后台每 700ms 拉 resolver 清单直至 `#EXT-X-ENDLIST` 或 30s，成功经 `_playlist_cache_put(key, body, champion=True)` 落缓存。
  2. `hls_main` 红果分支：缓存全清单→直接回；残清单且 client=Web→启动 job 并回**占位 live master**（现有 placeholder.ts 循环分片路由，generic 服务不依赖盘搜 state）；hls.js live 轮询下次 main 命中全清单即无缝转正（与盘搜 Web 出画同机制）。
  3. 残清单且非 Web→维持现状（App 已验证）。
- 回归：tests 新增「Web 残清单→占位 master+job 启动」「job 完成后 main 回全清单」「App 残清单路径不变」。
- 真机验收：Web 冷片首点直接出画不报错；App 复点不变。

## B. 遗留项攻克（docs/KNOWN_ISSUES.md）
- **L1 小雅转码输入 CONNECT TLS 泵重置（P1）**：relay 的 ffmpeg 输入改经**环回 HTTP→httpx 桥**（保留 SNI/Host、支持 Range），替代 CONNECT 隧道；桥实现放 `proxy/xiaoya_media.py`（复用 `_patched_media_client`），ffmpeg 输入 url 指向 127.0.0.1 桥端口。回归：桥 Range 透传/重置重试；真机：需转码小雅版 relay 起播成功。
- **L4 公开 strip 未授权 needle（P2）**：101 项未授权 needle 逐类处置——属公开功能的登记放行、属私有的补剥离标记；目标 `public_strip.py` 未授权=0 且残留扫描通过。
- **L5 工作区未提交（P2）**：私有 main 提交当前全部工作区变更（保留他会话 WIP 原样，不删不改），push 私有远端；HEAD 脱离 dcc88e6。
- **L6 部署硬门禁外部注入（P2）**：publish 脚本产出 `.work/deploy-gate.json`（FNM_FROZEN_DIR/期望 sha），deploy-local.sh 默认读取该 manifest，无需外部会话注入；保留显式 env 覆盖。
- **L7 brief 兜底覆盖面（P2）**：审计其余 `store.get_title_by_guid` 播放/详情调用点，统一改 `_play_brief`（含 catalog/独立库缓存），补回归。
- **L3 全量 44F+5E（P1）**：属他会话在途 WIP（portability/guard/relay_b10），不删不改其代码；状态改 `upstream-wip` 并记录基线对照法（零新增即门禁），本版本不承诺清零。
- **L8 官方更新顶掉接管（P2）**：核实 updater 与 takeover 开关联动；若接管开启时官方更新仍会覆盖安装位，加部署 pin 校验+告警日志；状态按核实结果 fixed/monitor。
- **L9 Guard/Chromium 环境（P3）**：NAS 无头 Chromium 依赖缺失属环境约束，状态 `wontfix-env` 留决策依据（Guard Webview 探针在 CI/有头环境跑）。

## C. 验证与发布
- focused（xiaoya/pansou/hongguo/baseline242/public-strip）→ 全量基线零新增 → 公开 strip 未授权=0 + 编译 → 部署(.work/backups) → 真机探针+用户 Web/App 复验 → beta.26 自动发布(notes=修复bug)+路径/sha256 → KNOWN_ISSUES 状态更新。
  - 命令：`PYTHON=/vol2/@appcenter/fnmedia-ext/repo/.venv/bin/python bash tools/test-workspace.sh -m unittest discover -s tests -p 'test_*.py' 2>&1 | grep -E "^Ran |^FAILED|^OK"`
- 不动 v0.2.42 秒播基线、鉴权、夸克 Cookie 硬约束（L2 wontfix）。

## 风险
- 占位 live→VOD 切换依赖 hls.js 轮询（盘搜 Web 已真机验证同机制）；若 Web 仍报错，回退方案=main 内部持有≤6s 轮询 resolver（首点总耗时≈17s，需用户接受度确认）。
- 环回桥只绑 127.0.0.1、仅服务小雅 CDN host 白名单，不扩大攻击面。
- L5 提交包含他会话 WIP：只 commit 不修改内容，发布剥离门禁保证公开线不受影响。