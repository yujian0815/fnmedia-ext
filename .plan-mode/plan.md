# Web 视频分类 + 一级目录纯分类化（beta.19）

## 目标
- Web 端能看到视频分类（当前只有 App 有）；App/Web 的一级目录（库根）只陈列分类目录，不再平铺未分类原资源。
- 不 reintroduce Web 首页「网络异常」：Web 只使用已验证可解析的响应形状（mediadb 库条目 + search_item 资源卡），**不向 Web 列表插 Directory 卡**（beta.18 实证 Directory 卡致 Web 首页报错）。

## 设计（形状安全）
- **Web**：分类以「虚拟媒体库」形式出现在首页 mediadb/list（库条目形状已被 Web 正常渲染 beta.13–18）：每个细分类一个库（name=分类名，category=粗类），另加 4 个「全部资源」库（hot-all/catalog-all）；Web 首页不再列 4 个粗类根库。点分类库 → item/list 资源（search_item 形状，已验证）。
- **App**：mediadb/list 不变（8 粗库）；库根 item/list 只回分类目录卡 + 「全部资源」卡（Directory 形状 App 已验证），**删除其后平铺的资源/榜单尾段**；榜单内容移入「全部资源」入口（__all__ 路径已有）。
- 冷启动防空调：`catalog._fine_meta` 持久化快照 `state/fine_meta.json`（refresh 完成后落盘、启动加载），分类库/卡冷开即有，避免 beta.17 式空壳。

## 有序步骤
1. `proxy/vlibs.py`：细分类库键 `K_FINE` + `fine_guid/fine_key_of_guid`；`proxy/catalog.py`：`_fine_meta` 快照落盘/加载（refresh_routes 末尾写、构造时读）。
2. `proxy/app.py` mediadb/list 注入：Web → 细分类库 + 4 全部资源库（替换粗根）；App → 现状。item/list：fine 库 guid 走 `_catalog_browse(_fine=True)`（已有）；App 粗根删除平铺尾段（8045/8085 两处只留分类卡；hot 根 __all__ 分支保留榜单）。
3. 回归 `tests/test_catalog_fine_categories.py`：Web mediadb/list 含细分类库且无粗根、App 不变；App 粗根 rows 全 Directory；Web fine 库 item/list code0 且首卡 type∈{Movie,TV}；冷启动快照加载非空。
4. focused → 全量基线 44F+5E 零新增 → 公开 strip+编译 → 热修部署(.work/backups) → 真机探针（Web UA home/lib、App UA 库根）→ beta.19 自动发布(notes=修复bug) → 贴路径+sha256。
   - 命令：`PYTHON=/vol2/@appcenter/fnmedia-ext/repo/.venv/bin/python bash tools/test-workspace.sh -m unittest discover -s tests -p 'test_*.py' 2>&1 | grep -E "^Ran |^FAILED|^OK"`
5. 请用户各刷新一次 Web/App 确认分类可见且首页无报错；更新 docs/KNOWN_ISSUES.md（L17）。

## 验收检查
- Web home code0 且库列表含分类名（如「动作片」）；点入资源列表 code0 海报卡；无「网络异常」。
- App 库根 rows 全为目录卡（无未分类资源尾段）；「全部资源」入内仍有榜单/全量分页。
- 重启后 45s 内分类库/卡非空（快照生效）；全量 `failures=44, errors=5` 零新增；公开编译 OK。
- workspace 与部署 app.py sha256 同值；服务 active。

## 风险
- Web 首页库数量增多（~40–90）：按粗类分组命名「电影·动作片」缓解；若用户嫌多后续加管理台开关。
- 细分类库 guid 必须稳定（md5(finekey)）且被 _vkey_for_guid/getData/权限 ACL 识别，否则 Web getData -6 复发。
- 冷启动快照过期分类（源下线）→ 库点入空列表：browse 空时回 code0+空 list（Web 可接受），不报错。
- 不动播放链路/鉴权/他会话 WIP；普通 CMS v0.2.42 秒播基线不动。