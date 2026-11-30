# 红果一键部署全链路复查与补修（beta.24）

## 复查结论（已实测）
- 部署/健康：diagnose 五步全 ok（Docker/容器 Up healthy/健康 v0.14.26/解析就绪/播放自检 ok）；update_available=False（当前 digest==latest）✔
- 媒体库展示：mediadb/list 含「📡红果短剧(Web容器)」；库根 item/list 10 行 0.03s；folder 二级墙 3 线卡（红果/小雅/PanSou）✔
- 播放入口：stream/list code0，play_link=preset?line=红果…，files=第7集.m3u8 ✔
- **缺陷 G1**：`play/info` 对红果线路卡 guid 回 **5000**（透传官方 invalid sign）→ Web 详情/选集/自动连播断链。根因：`_play_brief(og)` 只拿到 folders 快照 {guid,title,year}（lines 空）；`catalog.find_brief_by_guid`(catalog.py:664) 只扫 `_dense/_page_cache`，**不扫 `_standalone_cache`**（独立库窗口缓存），红果 brief 恰在其中 → 合成 Episode 分支跳过 → ep=None → 5000。episode/list 同源受影响。

## 改动
1. `proxy/catalog.py find_brief_by_guid`：追加扫描 `_standalone_cache` 的 briefs（与 _dense 同逻辑，纯本地零网络）。
2. 回归 tests/test_catalog_fine_categories.py：`test_find_brief_covers_standalone_cache`（种子 _standalone_cache 后 find 命中含 lines）；tests/test_vod_line_folders.py 增红果形状用例：brief 仅 folders 快照 + standalone cache 有 lines 时 play/info type=Episode、episode/list 非空（mock catalog）。
3. focused → 全量基线 44F+5E 零新增 → 公开 strip+编译 → 部署(.work/backups) → 真机探针：play/info(红果线路卡) code0 type=Episode duration>0；episode/list n≈78；stream/list→preset→main 含 ENDLIST；首分片 206。
4. beta.24 自动发布(notes=修复bug)+路径/sha256；KNOWN_ISSUES L21；请用户 Web/App 各点一部红果剧确认详情/选集/连播。
   - 命令：`PYTHON=/vol2/@appcenter/fnmedia-ext/repo/.venv/bin/python bash tools/test-workspace.sh -m unittest discover -s tests -p 'test_*.py' 2>&1 | grep -E "^Ran |^FAILED|^OK"`

## 验收
- play/info 红果线路卡 code0 + Episode + duration>0；episode/list 集数≈源集数；自动下一集 guid 链锁红果线。
- 部署/健康/更新链路保持全绿；库展示与播放入口不变。
- 全量零新增；公开编译 OK；workspace==部署哈希；服务 active。

## 风险
- _standalone_cache 为短 TTL 缓存：过期后 find  miss 回退 folders 快照（现状），不新增网络请求；播放链路按需解析不变。
- 不动 v0.2.42 秒播基线/鉴权/他会话 WIP；构建临时全在 .work。