# Web 首页「网络异常」根因定位与修复（beta.17 后）

## 目标
Web 打开飞牛影视不再报「网络异常，请检查后重试」；App 已正常（beta.17 真机确认）。不破坏 App/播放基线。

## 已知证据
- journal 16:29:38 Web home：mediadb/list 200(14ms) + 8×item/list 200(4–19ms)，无 HTTP 非 200 → 错误来自 **HTTP 200 但 body code≠0** 或 Web 端解析异常。
- Web UA 探针：home code0/17 库；8 虚拟库根与独立库根均 code0（含福利/红果/黄果）；root(空 guid) code5000 属官方 invalid sign（Web 不会发空 guid）。
- 差异面：Web 与 App 走同一响应但 normalize_cards(client) 不同；beta.14 起库根含 Directory 分类卡（Web 海报墙库可能不接受 can_play=0 目录卡）。

## 有序步骤
1. 加**临时 Web-only body-code trace**：middleware 对 client=Web 且 path 前缀 /v/api/v1/ 的 JSON 响应记录 path+code+total（不记敏感 body）；仅读响应字节后原样回放。部署后请用户刷新一次 Web 首页取证。
   - 命令：`journalctl -u fnmedia-ext.service --since "-3min" --no-pager -o cat | grep "webtrace"`
2. 依 trace 定位 code≠0/形状异常的具体路由与 guid；只修该分支（候选：normalize_cards Web 形状、Directory 卡字段、mediadb inject 顺序/隐藏库、forward 头保留）。
3. 移除临时 trace；补回归（Web UA 该路由 code0 + 卡片键集断言）。
4. focused → 全量基线 44F+5E 零新增 → 公开 strip+编译 → 热修部署(.work/backups) → beta 自动发布(notes=修复bug) → 贴路径+sha256。
   - 命令：`PYTHON=/vol2/@appcenter/fnmedia-ext/repo/.venv/bin/python bash tools/test-workspace.sh -m unittest discover -s tests -p 'test_*.py' 2>&1 | grep -E "^Ran |^FAILED|^OK"`
5. 真机复验 Web 首页 + 库内分类 + 自动下一集；更新 docs/KNOWN_ISSUES.md。

## 验收检查
- `systemctl is-active fnmedia-ext.service`=active；workspace 与部署 app.py sha256 同值。
- trace 中 Web home 全链路 code=0；用户刷新无 toast。
- 全量 `Ran 1370 … failures=44, errors=5`（零新增）；公开 strip 残留扫描通过+py_compile OK。

## 风险
- trace 只读响应字节须保证流式响应不被破坏（仅对 JSON 小响应启用，其余跳过）。
- 不 weakening 鉴权/不删他会话 WIP；普通 CMS v0.2.42 秒播基线不动。
- 冷启动路由重建窗口（~40s）探针须 sleep≥45s；手工探针 FNM_STATE_DIR 隔离。
- 若 trace 显示错误来自官方转发路由（sign/头），修 forward 头保留而非改官方契约。