# 分类资源首屏提速（beta.22）

## 目标与实测基线
- 现状（unix-socket 实测）：未访问过的分类首窗 p1 **1.5–2.1s**（跨源竞速单页 + 22 条需串行翻 2 页），p2 0.8–1.4s；已访问 0.01s。
- 目标：重启后/首次点分类首屏 ≤0.3s（快照命中），后台预热完成后所有分类首屏 ≤0.1s；翻页 ≤0.5s。不改变去重/排序/红线/播放链路。

## 改动（proxy/catalog.py 为主）
1. **dense 快照持久化**：`state/catalog_dense.json` = {scope:cat: dense[:44]}；`_extend_dense` 成功后防抖落盘（复用 fine_meta 的 tmp+replace 模式）；`__init__` 加载种子 `_dense/_dense_count/_seen_guids/_scanned_page`（游标=快照页数），冷重启首窗直接命中。
2. **并行翻页**：`_extend_dense` 改为按批并发取 pg..pg+2（asyncio.gather + 单飞复用 get_page），按页序合并去重；保留 empty_streak≥3 停止语义（按批计）。
3. **后台预热**：refresh_routes 提交后 asyncio 任务以 Semaphore(4) 对每个 fine_categories + 4 粗类调 get_window(0,22)；失败静默、不阻塞响应；启动快照加载后也触发一次。
4. **响应去阻塞**：get_window 的 `_save_identity` 改 create_task(to_thread(...))，不在请求路径等磁盘。

## 回归与验证
- tests/test_catalog_fine_categories.py 新增：快照 roundtrip（dense/seen/游标恢复）、并行批合并与串行结果一致（mock get_page 固定页数据）、预热任务在 refresh 后被调度（mock create_task 计数）。
- focused → 全量基线 44F+5E 零新增 → 公开 strip+编译 → 部署(.work/backups) → 实测：重启后 5s 内未访问分类 p1 ≤0.3s；预热完成后全部 ≤0.1s；p2 ≤0.5s。
- beta.22 自动发布（notes=修复bug）+ 贴路径/sha256 + KNOWN_ISSUES L19。
  - 命令：`PYTHON=/vol2/@appcenter/fnmedia-ext/repo/.venv/bin/python bash tools/test-workspace.sh -m unittest discover -s tests -p 'test_*.py' 2>&1 | grep -E "^Ran |^FAILED|^OK"`

## 风险与边界
- 快照过期源：brief 仍可播（播放时按需解析），仅列表可能含已下线条目 → 与现有 PAGE_TTL 行为一致，不新增风险。
- 快照体积上限：仅存每类前 44 条、键数≤80，超界截断；写盘防抖 2s 避免频繁 IO。
- 并行翻页不放大源压力：批宽 3、预热并发 4，且 get_page 单飞/缓存复用。
- 不动 v0.2.42 秒播基线、鉴权、他会话 WIP；构建/临时全在 .work。