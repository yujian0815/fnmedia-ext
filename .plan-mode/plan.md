# beta.4 冻结与发布计划（QA 侧执行）

## 目标
在 **11:30 硬截止**前，把 beta.4 冻结件（修洗线 P0 + 早返回可观测）跑完五项验收，按"冻结→gate→部署→唯一 restart→三次冷开"出包；任一项不达即当日不出包，如实报数字，不调阈值。

## 前置状态（今晚已核，明早重取）
- 产品树 `/vol1/1000/Ai工作区/fnmedia-ext`：`app.py 32e94c1b…`/21884、`store.py b797a926…`、p0 测试 `5612c671…`/695 行/15 例、`VERSION 55c19604…`、`CHANGELOG 95c97b79…`、`tests/*.py=122`、`state/` 18 文件（`folders.json=44136fa3…`）。
- 台账 `a2381c43…`（58 checks / 58 ids），三副本：产品树 `.plan-mode/`、memory `.plan-mode/`、memory `.botharness/fnm-gate/`；**09:55 后只由 QA 一人写**。
- 回执脚本 `memory/.botharness/fnm-gate/freeze-0955.sh`（`52e8c3d2…`）已干跑：14 行插入、`pre_equal=0`、`cp_rc=0,0`、守卫与篡改拦停均验。

## 有序步骤（时间钉死）
1. **09:55 冻结回执**：跑 freeze-0955.sh → 写 `measured.phase2` → `final_sha` → `pre_cp_sha` 复查 → `cp` 三份 → 出唯一回执（首段 `R=`/`source=`）。
2. **10:00 基线**：重取 `state/` 18 文件逐文件 sha、六件锚点、`tests/*.py` 计数，记入 B1 首行。
3. **10:20–10:45 B1–B10**：五类 red-first 各一行 `FAIL:` 原文 + 所跑冻结件 sha；空快照真值表；C3 可达性；B10 农场同源锁。
4. **10:55 墙子集 53×3**、**11:00 农场全量**：`1215/36/0/skipped=0`，仓库 `state` 零写入（文件级清单 sha 跑前=跑后）。
5. **11:10 `make_freeze`**：`files_count=110`、`ADDED=2`（p0 + title_noise_2a）、`REMOVED=0`、`CHANGED=5`；现算比对预计算 `9788969c…`；`FROZEN_FILES=27` 不符即停。
6. **预演③ → gate → 部署 `--no-restart`**：冻结副本自带 `deploy-local.sh` 与预演②同结果；gate `rc=2` 绝不当通过；部署后 verify。
7. **唯一 restart → 三次冷开**：脚本化取响应头 `X-Fnmedia-Folder-Early-Ms` 与 journal `path=full early=1 early_ms=… bind_gen=…`，判 `≤1400`、逐字相等、同代、唯一性、`dt≤1400`；`bind_ms` 只记不判。
8. **发布**：贴包路径 + sha + 发版说明（只写"修洗线 P0 + 早返回可观测"，503/墙速不写"已修"）。

## 验收检查（可原样执行）
1. 回执契约：`R=/vol1/1000/Ai工作区/fnmedia-ext M=<memory> PARENT_SHA=a2381c43… bash .botharness/fnm-gate/freeze-0955.sh` → 期望 `preflight=ok`、`equal=1`、`cp_rc=0,0`、`copy_newer_than_source=1`、三份 sha 同值、三 `dev:ino` 互异、`checks=58 ids_uniq=58`。
2. 全量：农场内 `FNM_STATE_DIR=$(mktemp -d) PYTHONPATH=proxy:tests python -m unittest discover -s tests -t tests` → 期望 `Ran 1215`、`failures=36`、`errors=0`。
3. 墙子集×3：`-p 'test_folder_wall_*.py'` → 期望 `Ran 53`/`OK`，耗时波动不超 ±1s。
4. 仓库零写入：`find state -type f | sort` + 逐文件 sha 跑前/跑后 `diff` 为空。
5. 冻结件：`python tools/make_freeze.py` 后 `grep files_count MANIFEST.json` = 110，`sha256sum` 与预计算 `9788969c…` 比对，`FROZEN_FILES` 差集 = ADDED 2 / CHANGED 5 / REMOVED 0。
6. gate：`bash tools/run-gate.sh` → 期望 `rc=0`，`[gate] full:` 行 `failures=36`、`skipped=1`（无 `.git` 环境差异），`lock_busy` 上限 5 分钟。
7. 冷开：探针三次 → 至少一次满足"头存在且 ≤1400 + 同请求 `path=full early=1 early_ms=` 逐字相等 + `bind_gen=` 同代 + 该轮仅一条 + `dt≤1400`"。

## 风险与止损
- **台账分叉**（今晚已六次）：任何人写 → 09:55 三 sha 不等 → 停 B1、报三路径 sha+`stat`，不许用 mtime 兜。
- **农场写穿仓库**（`cp -a --link` 曾丢 `store.py`）：农场一律实体拷贝，跑前查 `stat -c '%i %h'`，`nlink>1` 拒跑。
- **state 污染**：三件（`douban_cache/history/xiaoya_media`）一出现即写脏 → 跑前留档、跑后按 `SHA256SUMS` 复原并逐行比对；`folders.json` 保持 `{}`。
- **长消息截断**：密排列只认 `end` + 接收方重算 `bytes`（canonical `bytes=362`），任一不过按"未读到"处理、不补数。
- **11:10 未冻结 / gate 未过 / 冷开不达**：当日不出包；冻结件留档，回滚锚现取（不套 beta.2 的 `9e9a4d66`）。
- **流程欠账**（写入发布记录，不追个人责）：今晚树内测试文件被改过 20:26:49→20:27:36；`.plan-mode/` 副本覆盖过一次旧 gate 记录 `6483c135…`（未跟踪、不可恢复）。