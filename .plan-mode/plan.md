# 红果播放闭环收尾（App 出画 / Web 自动连播）与 beta 发布

## 目标
红果指定线路：App/TV 点播放出画（不转圈）、Web 秒播且播完自动下一集。beta.12 已部署（hash dd727971）修复 App 占位回归与 Web 集数缺失；剩余为真机复验与（若 Web 仍不连播）时长/ended 契约补强。

## 前置状态（已实测）
- App 转圈根因=beta.10/11 把红果归入 `_is_slow_line`→main 回占位，原生播放器不解→已恢复普通 CMS 同步真清单；瞬时上游故障回 503+Retry-After:2。
- Web 连播：play/info 补 `number_of_episodes`（`_brief_line_episodes` 别名匹配，实测 78）。
- 残清单（无 ENDLIST）缓存 2s（`_playlist_cache_put`），冠军 SWR 加 ENDLIST 守卫。
- 全量 1364=44F+5E（beta.9 在途基线）零新增；公开 strip 通过；beta.12 sha 91c69b62…。

## 有序步骤
1. 真机复验取证：读 journal 确认 App main=200 真清单（无 x-fnmedia-placeholder）、Web 边界 `main?index=N+1` 200、play/record 落库。
   - `journalctl -u fnmedia-ext.service --since "-30min" --no-pager -o cat | grep -E "main.m3u8|/seg\?|play/record|placeholder" | tail -60`
2. 若 Web 仍不自动下一集：查 Web 连播触发契约（item.duration 真实值 / ended 事件 / single_child_guid），对照普通 CMS 多集剧的 play/info 形状差异；只补红果缺失字段，不改普通 CMS 基线。
   - 探针：POST /v/api/v1/play/info {item_guid=line-item} 对比 duration/number_of_episodes/item 字段。
3. 任何代码改动：focused → 全量对比 44F+5E 零新增 → 公开 strip+编译 → 热修部署（.work/backups）→ beta 自动发布（VERSION/CHANGELOG/notes=修复bug/publish-public.sh --release --prerelease）→ 贴包路径+sha256。
   - `PYTHON=/vol2/@appcenter/fnmedia-ext/repo/.venv/bin/python bash tools/test-workspace.sh -m unittest discover -s tests -p 'test_*.py' 2>&1 | grep -E "^Ran |^FAILED|^OK"`
4. 更新 docs/KNOWN_ISSUES.md L15 真机证据；监控 job 收尾。

## 验收检查（精确命令）
- `systemctl is-active fnmedia-ext.service`=active；`sha256sum proxy/app.py /vol2/@appcenter/fnmedia-ext/repo/proxy/app.py` 两值同。
- 全量 `Ran 1364 … FAILED (failures=44, errors=5, skipped=6)`（零新增）。
- 公开：`python tools/public_strip.py <copy>` 残留扫描通过 + `python -m py_compile <copy>/proxy/app.py`。
- 真机：App 出画；Web 播完自动下一集（用户确认）。

## 风险
- 上游红果 resolver 瞬时 5xx/渐进残清单属容器侧，插件只能缓解（503 重试+2s 残清单保鲜），不伪造成功。
- 普通 CMS v0.2.42 秒播/抓流失败 502 基线不得改；红果例外仅限 `_is_hongguo_line`（resolver 技术路径识别，不硬编码展示名）。
- 工作区含他会话在途 WIP：不删不改他人文件；发布沿用统一包门禁；构建/临时一律 .work；验收 FNM_STATE_DIR 隔离。
- 探针须 POST play/info（GET 是官方透传 501）；restart 后 store 重建须先 wall bind 再探 main，否则 404 假象。