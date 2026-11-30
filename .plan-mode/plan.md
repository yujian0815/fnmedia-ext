# 在线媒体库分类目录收尾与真机验收（beta.16 后）

## 目标
库→分类→资源→线路墙 四级目录在 App/Web 真机可用：库根只陈列分类目录+「全部资源」；分类内有影片；伦理片开关默认关。beta.16 已发布（sha 13d02870…），剩余为真机验收与条件性补修。

## 有序步骤
1. 真机取证：读 journal 自 beta.16 部署（16:04）起的 App/Web item/list、mediadb/list、play/info 请求与状态；确认库根目录卡、分类有资源、无 -6/5000/网络异常。
   - 命令：`journalctl -u fnmedia-ext.service --since "16:04" --no-pager -o cat | grep -E "item/list|mediadb|play/info" | grep -vE "\-> 200" | tail -20`
2. 若 App 仍「分类无影片」：抓该次 item/list 的 body（parent/ancestor/page）与响应 code/total，定位缺失分支只补该分支；不重构。
   - 验收：同 body 重放 code 0 且 rows>0；focused 相关模块 OK。
3. 若 Web 播完不自动下一集：抓边界 main?index=N+1 与 play/info 响应；对照已验证字段（type=Episode、number_of_episodes、真实 duration）只补缺者。
   - 验收：边界请求 200 且下一集 play/info code 0；回归 tests.test_vod_line_folders + tests.test_playback_baseline_242 OK。
4. 任何代码改动后：focused → 全量对比基线 44F+5E 零新增 → 公开 strip 残留扫描+编译 → 热修部署（.work/backups 备份）→ beta 自动发布（VERSION/CHANGELOG/notes=修复bug/publish-public.sh --release --prerelease）→ 贴包路径+sha256。
   - 命令：`PYTHON=/vol2/@appcenter/fnmedia-ext/repo/.venv/bin/python bash tools/test-workspace.sh -m unittest discover -s tests -p 'test_*.py' 2>&1 | grep -E "^Ran |^FAILED|^OK"`
5. 更新 docs/KNOWN_ISSUES.md 真机证据；监控 job 收尾。

## 验收检查（精确命令）
- `systemctl is-active fnmedia-ext.service` = active；`sha256sum proxy/app.py /vol2/@appcenter/fnmedia-ext/repo/proxy/app.py` 同值。
- 全量 `Ran 1370 … FAILED (failures=44, errors=5, skipped=6)`（零新增）。
- 公开：`python tools/public_strip.py <copy>` 残留扫描通过 + `python -m py_compile <copy>/proxy/app.py`。
- 真机：App 库根=分类目录卡；分类 rows>0；「全部」rows>0；Web 边界自动下一集。

## 风险
- 探针须 sleep≥45s 等 catalog refresh（restart 后路由重建约 40s），否则误判空。
- 手工探针一律 FNM_STATE_DIR 隔离或只读 unix-socket，不写安装位 state/。
- 不删他会话 WIP；普通 CMS v0.2.42 秒播基线不动；硬红线不受伦理开关影响。
- 构建/临时全在 .work；beta 说明只写「修复bug」。