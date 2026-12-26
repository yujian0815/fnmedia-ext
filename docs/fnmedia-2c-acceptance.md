# fnmedia 2c 验收记录（relay 哨兵 / 代际 / 墓碑）

本文件登记 2a.2 → 2c → D 批的验收口径与遗留事项，供合并时核对。
运行态数字以 `deploy-verify.json`（部署备份目录内）与 journal 为准，不在本文件重复贴表。

## D 批（死代际 410 → 502 墓碑）

- 验收依据：`tests/test_relay_dead_tombstone_qa.py`（6 例）+ 运行态五格。
- 运行态 D5 判定：由三条等价证据推得 —— ①单测断言墓碑键 == `_relay_url_identity(...)`；
  ②journal 出现 `iOS relay dead generation replay ident=url:<32hex>`（该行只在命中同一身份键时打印）；
  ③`relay_dead_tombstones` 从 0 变 ≥1。**不声称"写入行本身带 ident 日志"**。

## 发布后待办（均已收口；#1–#3 于 2026-12-26 完成，#4 已随墙提速批落地，均不改已签收行为）

1. **墓碑写入行补 `ident=` 日志**：`_relay_drop` 写墓碑成功后打一行
   `iOS relay dead generation recorded ident=%s generation=%s reason=%s`，
   让"写入"与"重放命中"两侧日志同构，可脱离单测直接对账（当前只有重放侧 `:10727` 有 `ident=`，
   写入侧 `:10998-11007` 无日志）。属日志文案补强，不改判据、不改响应。
   **完成（2026-12-26）**：`_relay_drop` 写墓碑后打 `iOS relay dead generation recorded ident=<前16位> generation=… reason=…`，与重放侧同构；回归见 `tests/test_relay_dead_tombstone_qa.py`。
2. `deploy-verify.json` 补 `already_current` / `files_copied` / `source_change_set` 三个字段
   （本次部署只能从 `files_count` 与 digest 反推是否 already-current）。
   **完成（2026-12-26）**：`tools/verify-deploy.py` 输出三字段（有前置清单时 bool/list，无前置清单为 null）；`VERIFY_DEPLOY_SHA` 同步；回归 `tests/test_release_tooling_evidence.py`。
3. `tools/` 侧加固：冻结保留 N 代（`prune-freezes.py` 待进 `attested_external[]` 并加内联锚）、
   `.release/test-venv` 解释器候选隔离（跑门禁会把 portability 变 15 红）。
   **完成（2026-12-26）**：新增 `tools/prune-freezes.py`（默认预演、`--apply` 才删、公告 frozen_dir 与最新 `--keep` 代保护、拒绝符号链接/越界），登记 `make_freeze.py` 的 `attested_external[]`，`publish-public.sh` 内联 `PRUNE_FREEZES_SHA` 校验后调用；`run-gate.sh` 解释器候选不含 `.release/test-venv`（已锁定回归）。
4. 冷启墙催生项（随墙提速批）：`state/folders.json` 片名兜底 +
   `_FOLDER_BIND_WAIT`/`_FOLDER_FULL_WAIT` 4.0→2.0 + 增量投影 + `_LINE_FILL_SEM` 2→8（全局在途 24）。
   **已落地（随墙提速批 2026-12）**：当前 `_FOLDER_BIND_WAIT=1.6`、`_LINE_FILL_SEM=8`，`state/folders.json` 片名兜底与增量投影在墙路由生效。
## M5：撤除 store 侧 `disabled` 相位门槛 → 契约前半支必红（2026-11-27 18:25–18:33）

**混合态定义（不是旧树）**：`proxy/app.py=2d271f94e43a5ae8…`（新）+ `proxy/store.py=e04ff2e052e48d16…`（旧，= `frozen-74c1a615` 的 store）。此态**不可**填入对照矩阵"旧树"列，单列一行。

**实测（`FNM_STATE_DIR=/tmp/fnm-qa-state`、`TMPDIR=/tmp/fnm-gate`、安装位 venv、gate 跑法）**
```
test_folder_wall_p0_regression_qa.py   Ran 9   / FAILED (failures=1)
  FAIL test_provisional_never_removes_lines_even_when_disabled
test_folder_*.py                       Ran 118 / FAILED (failures=4)
  FAIL test_provisional_never_removes_lines_even_when_disabled
  FAIL test_disabled_source_keeps_in_provisional_and_clears_when_complete
  FAIL test_disabled_in_provisional_keeps_lines_and_complete_clears
  FAIL test_noop_complete_reuses_revision_delta0
```
失败原文（当时抓到的两条，逐字）：
```
AssertionError: Lists differ: ['alpha::m3u8'] != []
  (test_store_atomic_generations.py::test_disabled_remove_source_and_remove_title_invalidate_indexes，provisional 半支)
AssertionError: 'custom_dead::m3u8' not found in {'红果短剧(Web容器)': [...], 'custom_live::m3u8': [...]}
  : proxy/app.py:2685 provisional 且 custom_dead 未 settled 时其线被墓碑化
  (test_relay_and_folder_contract_qa.py::test_d6_builtin_hongguo_display_line_not_tombstoned，半支 A)
```
其余两格只记录了 `Ran` 与格名（重复运行会覆盖现场，未逐字留 `AssertionError` 文本）——**照实登记，不补写**。

**恢复即绿（dev 于 18:30:22 重做，`store.py=b797a9266cc8576a…`）**：`store_atomic` + `relay` + `p0_regression` + `noop_revision` 四文件联跑 `Ran 49 / FAILED (failures=1)`，唯一红仍是 B-2 `noop_complete_reuses_revision_delta0`（`revision 5 -> 6`）。

**M5 记账用法**：把 `store.py` 换回 `e04ff2e0…` 再跑上述两条命令，前三条必须重新红；不红 = 门槛被绕过，不许冻。

### 丢失件恢复尝试（`7e93723b7505016c78`，全部失败，原样记录）
```
git fsck --lost-found --dangling | grep blob          → 12 条 dangling blob，逐条内容无 `merge_source_results`
git cat-file --batch-all-objects（1997 blob 全量扫描）  → store_blobs = 0
blob 大小窗口 50–60 KB / 60–70 KB 内按 sha256 比对       → 无 7e93723b… 命中
/tmp/store*（4 份）                                      → 全为 e04ff2e052e48d16 / 无关文件，无门槛代码
```
结论：该内容从未进过对象库（只被 `cp` 覆盖，未 `git add`），不可恢复；现版本由开发重做。

## 补充证据包（2026-11-27 19:15，开发落盘）

原始读数与可选证伪命令集中在 `.botharness/evidence-b4/20261127-1915/`，四个文件 + `SHA256SUMS`：

| 文件 | 内容 |
|---|---|
| `git-recovery.txt` | `git log`/`git show HEAD:` 失败原文（该测试文件从未入 git）、`git fsck --lost-found --dangling` 计数、`stash` 与临时文件巡检——恢复路径的失败证据原样保留 |
| `matrix.md` | 2×2 矩阵（旧 proxy+旧 store / 旧 app+新 store / 新 app+旧 store / 新+新），八格的观测红绿与"哪一层修的"结论 |
| `mutations.txt` | M5（撤 `disabled` 相位门槛 → 4 红）、M6（`known_ids` 退回 → 裸 id 格必红、d6 因 `alias_hit` 不红）、分离证明（只撤日志改动 → `Ran 1210/36` 无新增红） |
| `baseline.txt` | p0 10 例落树后的复跑：`wall glob Ran 48 / OK`、全量 `Ran 1210 / failures=36 / errors=0`、跑前=跑后五项 sha |

两处口径更正（此前文档中的对应说法作废）：
1. **d6 不是 app 侧修的**：旧 app + 新 store 已绿，绿来自 `store.py` 的 `provisional + disabled` 相位门槛。
2. **B-2 不是产品缺陷**：复用的 `/tmp/fnm-qa-state` 持久化标题污染所致（只放 `titles.json` 复现、只放 `folders.json` 不红、干净 `mktemp -d` 下 `Ran 3 / OK`）；`_folder_next_revision` 不改，跑测卫生规则改为"一律 `FNM_STATE_DIR=$(mktemp -d)`"。
