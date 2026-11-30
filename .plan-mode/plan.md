# Web 点分类跳首页修复（beta.23）

## 根因（前端代码实证）
- Web 卡片点击：`isDirectory → /folder/<card guid>`（assets/74c9…js）。folder 页再取 `item/<guid>` 判定页面形状。
- 我们 `item/<fine guid>` 与 `item/<__all__ guid>` 回 **type=MediaDB**（app.py:8422 分支），Web folder 页不认 MediaDB → 路由回退首页（HZ/goBack 无匹配→Home）。App 按 guid 拉列表不依赖该 type，故 App 正常。
- 伴生现象：journal 19:53 一次 item/list 14.7s（冷缓冲深翻），快照/预热已覆盖大部分；本次一并确认 folder 页 body 变体耗时。

## 改动
1. `proxy/app.py` item 路由 fine/__all__ 分支：`type="Directory"`（与资源目录卡同形状），`parent_guid=ancestor_guid=粗类库 guid`（按 fine_coarse 映射 CHART/CATALOG），保留 title/number_of_episodes=total/can_play=0；MediaDB 形状仅保留给 mediadb 库根 guid。
2. 回归：tests/test_catalog_fine_categories.py 增 `test_fine_item_detail_is_directory_for_web_folder_page`（Web UA item/<fine> type=Directory、parent=粗库 guid；App UA 同形状不回归）。
3. focused → 全量基线 44F+5E 零新增 → 公开 strip+编译 → 部署(.work/backups) → 探针 Web UA `item/<fine>`+`item/list`(page_size 22/60/100) 全 code0 且 ≤0.5s → beta.23 自动发布(notes=修复bug)+路径/sha256 → KNOWN_ISSUES L20。
   - 命令：`PYTHON=/vol2/@appcenter/fnmedia-ext/repo/.venv/bin/python bash tools/test-workspace.sh -m unittest discover -s tests -p 'test_*.py' 2>&1 | grep -E "^Ran |^FAILED|^OK"`
4. 请用户 Web 点动作片确认进入分类资源页（不再跳首页）；App 复点确认不变。

## 验收
- Web UA item/<fine guid> code0 type=Directory；folder 页 item/list code0 资源卡；用户点击不再跳首页。
- App 库根/分类/资源/播放链路不变（focused+baseline242 通过）。
- 全量零新增；公开编译 OK；workspace==部署哈希；服务 active。

## 风险
- Directory item 的 parent 指向粗库 guid 后，Web 面包屑/返回应回库根（HZ libraryGuid 逻辑）；若 Web 仍异常，下一步按 folder 页实际请求 body 加针对性 trace（只读小 JSON）。
- 不动播放/鉴权/他会话 WIP；构建临时全在 .work。