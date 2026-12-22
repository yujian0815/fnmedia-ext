#!/usr/bin/env python3
"""fnmedia-ext 运行配置（可热加载）。state/config.json。"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import threading
from pathlib import Path

import features
from providers import (BOOTSTRAP_SOURCES, DEFAULT_SOURCES,
                       RETIRED_BUILTIN_IDS)

_STATE = Path(__file__).resolve().parent.parent / "state" / "config.json"
_LOCK = threading.RLock()
_log = logging.getLogger("fnmedia.config")


def _atomic_write_json(path: Path, obj) -> None:
    """tmp+fsync+os.replace 原子写；唯一 tmp 名防并发/校验-执行竞态。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent),
                               prefix="." + path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, str(path))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise

# 噪音关键词：标题或备注命中则不注入（电影解说、预告、花絮、AI 漫剧等）
JUNK_KEYWORDS = [
    "电影解说", "影视解说", "解说", "预告片", "预告", "花絮", "抢先", "枪版",
    "AI漫剧", "漫剧", "动态漫画", "彩蛋", "删减", "片场", "开机", "特辑",
]

# 伦理/成人内容的标题、备注强特征词（仅在「过滤伦理分类」开关开启时生效）。
# 刻意不含"成人""伦理"这类会误伤正常片名的短词（如《成人礼》），
# 分类维度的判断交给 catalog._is_adult_category。
ETHIC_TITLE_KEYWORDS = (
    "伦理片", "伦理剧", "情色片", "三级片", "成人片", "成人影片", "成人视频",
    "A片", "无码", "有码", "素人妻", "女优", "换妻", "迷奸",
)

DEFAULTS = {
    "sources": [dict(s) for s in DEFAULT_SOURCES],
    # 被删除的内置源 id（自定义源删除时直接从 sources 移除）
    "removed_ids": [],
    "max_per_keyword": 12,
    "filter_junk": True,
    "junk_keywords": JUNK_KEYWORDS,
    # 过滤伦理/成人分类：分类名命中伦理类词，或标题/备注命中伦理强特征词，
    # 搜索与聚合结果一律不注入（永不放开的是 _REDLINE_KW 红线词）。
    "filter_ethic": True,
    # 在线资源前排展示（在线片库更齐全，默认前排）
    "online_first": True,
    # 播放线路健康探测与自动换线：当前线路解析失败/文件不存在时，自动探测同集其他
    # 线路并切到首个可用线路；坏线短时记忆，起播自动跳过（关闭则保持纯手动选线）
    "line_autofail": True,
    # 完全自动选最快线：起播时并行竞速探测前若干条候选线路，选首字节延迟最低的线；
    # 最快线短时记忆，同一集后续/重放稳定用它（手动在播放器切线仍被尊重）。
    # 二级线路墙已改为用户固定点选线路，默认关闭竞速，避免覆盖用户选中的线路；
    # 需要自动择优时可在管理台重新开启。
    "line_fastest": False,
    # 自动选最快线时最多参与竞速的候选线路数（控制起播开销）
    "line_fastest_max": 6,
    # 竞速超时预算（秒）：单条候选线探活上限。固化 0.2.42 最优基准=4.0s，
    # gather 等全部候选、各自 4s 上限，轻量验活正常几百毫秒返回即胜出。
    "line_fastest_timeout": 4.0,
    # 默认线（高质量源）领先优势（秒）：它在该优势内返回就算赢，避免无谓抖动
    "line_fastest_prefer": 0.25,
    # —— 播放码率偏好（播放设置）——
    # auto=跟随最快线/默认顺序；low=优先低码率线路（省流量、小盒子/弱网）；
    # high=优先高码率线路（画质优先）。估算依据线路备注/名称里的清晰度标记
    # （2160p/1080p/720p/480p），不额外探测、不影响秒播。
    "play_bitrate_mode": "auto",
    # 码率上限（kbps，0=不限）：只剔除备注明确高于上限的线路，无标记的线不误伤。
    "play_bitrate_cap_kbps": 0,
    # —— 本片线路预测（linepredict）：浏览海报时对首屏影片的少数候选线做轻量探活，
    # 预测出本片最快线并记忆，点播放零竞速秒播；取代旧的全局源测速 speedbench ——
    # 是否在海报/搜索列表阶段对可见影片做轻量预热
    "linepredict_enabled": True,
    # 浏览海量/独立库首屏时是否后台按片名全网补线。默认关闭：首屏一次对多达 18 部片
    # 排队跨源搜索（信号量仅 2、单任务最长 12s），会持续抢占事件循环与连接池，把同时
    # 进入的二级线路墙 item/list 拖到数秒。关闭后只在用户真正起播时补当前这一部，
    # 线路菜单完整性不变（起播路径仍会触发 start_fill_lines），浏览/二级菜单更快。
    "browse_fill_lines_enabled": False,
    # 每张海报最多探测的候选线数（只探最可能起播的前几条，避免压源站）
    "linepredict_max_lines": 3,
    # 预热/冠军线记忆时长（分钟）。2026-12-22 阈值调优 30→60 与竞速
    # 记忆 _LINE_FAST_TTL 对齐，且此前该键从未真正注入 linepredict，
    # 现已接线（旧存档的 30 会迁移到 60，见 load 迁移）。
    "linepredict_ttl_min": 60,
    # 冠军线记忆落盘持久化（重启恢复未过期记忆）。此前仅 prewarm_mode=
    # persist 时开启；现默认开（文件格式不变、过期自动丢弃），
    # prewarm_mode=persist 仍同时开启。
    "linepredict_persist": True,
    # 线路墙真实播放吞吐证据窗（分钟，只影响墙展示排序；竞速/切线
    # 仍只认 180s 新鲜吞吐）。
    "wall_rate_evidence_ttl_min": 30,
    # —— 排序阈值（2026-12-22 调优，模拟选型见 threshold_sim）——
    # preset=legacy 一键回滚全部旧值（dead5/cool180/min6/deg0.6/
    # slow12、冠军 TTL 30min、持久化仅 prewarm persist、墙证据 180s）。
    "ranking_thresholds_preset": "tuned",
    "health_dead_fails": 3,          # 连续失败熔断次数（旧 5）
    "health_dead_cooldown_sec": 120,  # 熔断冷却秒（旧 180）
    "health_min_samples": 4,         # 判级最小样本（旧 6）
    "health_degraded_fail_rate": 0.5,  # 失败率判差线（旧 0.6）
    "health_slow_latency_sec": 4.0,  # 平均延迟判慢线（旧 12）
    # 启动预热方式：realtime=重启后后台逐部搜源绑定（方案A，默认）；
    # persist=热门片绑定结果落盘，重启直接恢复线路、少重新搜源（方案B）
    "prewarm_mode": "realtime",
    # 线路墙非直放线有界预解析（2026-12-22 用户授权，第十一节）：墙前最多
    # 2 张解析/跳转/心魔卡后台预解析并缓存真实地址，点开复用；网盘永不
    # 预解析（不预转存）。默认开：公开解析线只是无登录态的页面抓取，有界
    # 并发/超时/冷却且失败静默；私有线须注册无副作用解析器才参与。
    # 环境变量 FNM_DISABLE_PRERESOLVE=1 可一票关闭。
    "wall_preresolve_enabled": True,
    # —— 冷墙预算（2026-12-22 调优，模拟选型见 fnmedia-bench/wall_budget_sim）——
    # preset=legacy 一键回滚旧值（poll 0.2s、quick_age 0.9s，其余同 tuned）。
    # 模拟结论：非 force 已是首线即出（growth_floor=1），hard/tier1/full
    # 改动收益小且伤完整度，保持不变；只把轮询量化 0.2→0.1s（首线出墙
    # 平均少等约 50ms）、已有 1 线的 quick_age 0.9→0.6s（少等 0.3s，
    # 代价是首墙线数略少，后台补全不变）。真实分布需生产 wall_budget
    # 日志校准，全部可热调。
    "wall_budget_preset": "tuned",
    "wall_bind_wait_sec": 1.6,       # 快源绑定前台预算
    "wall_fast_soft_sec": 1.2,       # 快源聚合软超时
    "wall_tier1_wait_sec": 2.0,      # 分档等待档 1
    "wall_hard_wait_sec": 4.0,       # 分档等待硬顶
    "wall_poll_sec": 0.1,            # 等待轮询切片（旧 0.2）
    "wall_full_lines": 4,            # 凑满即出墙的线数
    "wall_quick_age_sec": 0.6,       # 已有 1 线先出墙等待（旧 0.9）
    "line_fill_concurrency": 8,      # 后台补线并发（NAS 弱 CPU 不再抬高）
    # 搜索/目录取源跨请求连接池复用（2026-12-22）：按代理/超时/verify
    # 指纹分池，冷搜索省每源 TLS 握手；关闭即回每次新建 client。
    "search_client_pool_enabled": True,
    # —— T4 首墙占位卡（2026-12-22 用户授权，第十四节）——
    # T4 探测未出结论时首墙先出「探测中」占位卡（不可播、不进墙快照），
    # 后台命中后丢旧快照、下次刷新出真卡；关掉即回旧行为（首墙无 T4 卡）。
    "t4_wall_placeholder_enabled": True,
    # —— 墙缓存落盘降压（2026-12-22，第十四节）——
    # trailing 防抖：连续更新合并，静默 delay 秒后写；max_delay 封顶崩溃
    # 丢快照窗口。旧值 delay=0.4 非 trailing。压缩：gzip level1 写同一
    # line_folders.json（魔数嗅探兼容旧明文），关掉即回明文 JSON。
    "wall_cache_write_delay_sec": 2.0,
    "wall_cache_write_max_delay_sec": 10.0,
    "wall_cache_compress_enabled": True,
    # 网盘转存缓存自动清理：开启后按“最后一次播放时间”清理插件转存目录中超时的
    # 视频，防止网盘容量被不断转存占满。默认保留 6 小时；后台每 6 小时定时清理，
    # 覆盖夸克/UC/阿里每个网盘（只清插件转存并登记过的文件，不碰用户其它文件）。
    "pan_cache_cleanup_enabled": True,
    "pan_cache_ttl_hours": 6,
    "pan_cache_cleanup_interval_hours": 6,
    # 虚拟“热门榜单”四库媒体库（豆瓣真实周榜/标签榜）
    "hot_library_enabled": True,
    # 虚拟“海量分类”四库媒体库（苹果 CMS 分类深翻）。与热门榜单相互独立开关。
    "catalog_library_enabled": True,
    # 伦理片一级分类展示开关：默认关；管理台显式打开后一级目录才出现伦理片分类。
    # 硬红线（涉未成年/非自愿）不受此开关影响，永久屏蔽。
    "catalog_ethics_enabled": False,
    # T4 远程订阅源的「T4 选片」聚合库（云端插件按需浏览/播放，非 CMS 深翻）
    "t4_library_enabled": True,
    # 历史 Guard 配置仅保留用于旧配置迁移；主线无安卓，三类入口一律停用。
    "guard_zone_enabled": False,
    "guard_native_enabled": False,
    "guard_playback_fallback": False,
    # 置顶的虚拟媒体库 guid 集合（打开=在飞牛影视媒体库列表置顶，关闭=普通顺序）。
    "pinned_libs": [],
    # —— 虚拟媒体库显示开关 / 排序 / 子账号授权（稳定“库键”，见 vlibs.py）——
    # 管理员手动隐藏、不在飞牛影视显示的库键集合
    "lib_hidden": [],
    # 虚拟库自定义相对顺序（库键数组；未列出的库按默认顺序追加）
    "lib_order": [],
    # 播放器线路显示别名：provider/source id -> 显示名（只影响线路菜单，不改库名）
    "line_names": {},
    # 虚拟库整体相对本地库的位置：front=本地库之前（默认）/ back=本地库之后 /
    # after=插到 anchor 指定的某个本地库之后
    "lib_placement": "front",
    # placement=after 时锚定的本地媒体库 guid
    "lib_anchor": "",
    # 子账号库授权：user_guid -> 允许观看的库键列表。键不存在=该账号未单独配置
    # （按 acl_default 处理）；空列表=一个虚拟库都看不到。
    "lib_acl": {},
    # 未单独配置的账号默认是否可见虚拟库：True=全部可见（默认，不影响老用户）
    "acl_default_visible": True,
    # 未单独配置的账号是否可用“在线搜索/在线片源”：True=可用（默认）
    "acl_default_online": True,
    "hot_library_title": "🌐在线热门",
    "hot_limit": 300,          # 四库合计保留条数上限
    "hot_per_source": 120,    # 每个资源站最多抓取的可播条目
    "hot_pages_per_source": 6,  # 每个资源站翻“最近更新”的页数（每页约20条）
    "hot_refresh_interval": 6 * 3600,
    # —— 海报预热（按需，不做全量后台预热）——
    # 仅在用户实际浏览海报/搜索列表时由 schedule_prewarm_title 触发轻量探活，
    # 不做无界后台拉取，避免抢占事件循环与连接池拖慢海报墙和媒体库。
    # —— 在线资源会话缓存 state/titles.json（issue #42：搜索越用越慢）——
    # 该文件每次合并搜索结果都会落盘；机械盘/ARM 盒子写几十 MB 要数秒，直接拖慢搜索。
    # 故同时给出「条数上限」和「字节上限」双重裁剪，并把落盘改为后台防抖异步写。
    "titles_cache_max_entries": 4000,   # 最多保留多少条标题（超出丢最旧）
    "titles_cache_max_mb": 4,          # 落盘文件 MB 硬上限（超出按最旧裁剪；0=不按字节限）
    "titles_flush_debounce": 5,        # 落盘防抖秒数：脏后最多等这么久合并写一次（0=立即）
    # 源质量优先级：source_id -> 权重（越高越优先）。未列出的源取内省默认（见
    # providers.source_priority）。热门榜单点击搜源时按 (优先级, 直链数) 排序。
    "source_priority": {},
    # 热门资源解析是否优先高质量源（关闭则只按可播直链数）
    "prefer_quality_source": True,
    # 自动优选（issue #4）：在源质量权重基础上，叠加实测健康度（死亡/高失败率/
    # 慢的源排后），让能连通、延迟低的源默认排到更前。默认开启；关掉则只看质量权重。
    "auto_best_source": True,
    "admin_token": "",
    # 仅用于「拉取订阅资源」的可选 HTTP(S) 代理（订阅配置与 DRPY JavaScript 规则）。
    # 播放、聚合搜索、CMS 探测等一律不走此代理（产品客户端保持 trust_env=False 直连）。
    # 形如 http://user:pass@host:port ；留空表示直连。
    "subscription_proxy": "",
    # 仅用于「访问资源站取源」（聚合搜索 / 分类深翻 / 测速探测 / CMS 详情）的可选
    # HTTP(S) 代理。部分运营商直连资源站超时/被墙，挂代理可显著改善搜索结果与速度
    # （issue #30）。播放、m3u8/分片等媒体流默认仍直连，不增加代理带宽压力。
    # 形如 http://user:pass@host:port ；留空=直连。
    "source_proxy": "",
    # 资源站代理模式："off"=一律直连（忽略已配置代理）；"on"=所有取源都走代理；
    # "auto"=默认直连，仅当某个资源站直连发生连接级失败（重置/超时/DNS等）时，
    # 自动对该站切换到已配置代理重试，其余站点保持直连（推荐）。
    "source_proxy_mode": "auto",
    # 检查/下载插件更新安装包时可选的 HTTP(S) 代理（仅更新用途）。
    # 留空则回退 subscription_proxy，再不行直连。仅存于本机 state，不随包分发。
    "update_proxy": "",
    # 插件更新通道：stable=仅正式版（与 Moo 商店一致）；beta=正式+预发布（尝鲜）。
    # 仅影响本插件内置更新器（直连 GitHub Release）；Moo 商店始终只推正式版。
    "update_channel": "stable",
    # TMDB 元数据富化：简介/类型/评分/剧照/演员表 + 官方图床海报加速 + 历史横幅。
    # API key 仅存本机 state，不入包、不上传；留空则回退资源站数据。
    "tmdb_enabled": True,
    "tmdb_api_key": "",
    # TMDB 专用代理（可选）：仅用于 api.themoviedb.org 与 image.tmdb.org。
    # 留空=直连，直连失败仍会回退资源站/更新代理；填了则优先走该代理。
    "tmdb_proxy": "",
    # 豆瓣移动 API 主源（免 Key）：详情/演员/剧照优先走豆瓣，TMDB 补横幅与兜底。
    "douban_enabled": True,
    # TMDB 识别范围（媒体库白名单）：默认只识别热门四库(chart)+海量四库(catalog)，
    # 单源独立/自定义等其它库先排除；元素可为库类型或具体库键(chart:movie 等)，
    # 后期管理页按库开关直接写此配置。空数组=所有库都不识别。
    "tmdb_libs": ["chart", "catalog"],
    # 单源独立媒体库固定条数：库卡片显示的数量与库内实际可翻条数统一为该值，
    # 滑到底即自然结束；0 = 不限制（沿用各分类真实尾页估算）。
    "standalone_fixed_total": 240,
    # 搜索结果交互：默认关闭，搜索结果保持「一张卡带集数聚合、点开直接播最优线」的
    # 开发版主线形态；开启后与首页一致，点卡片先进该片线路墙再选线路播放。
    # 首页/媒体库交互：True=点影片先进二级线路墙，由用户选线路播放（默认）；
    # False=跳过线路墙，直接把当前最优线路作为可播卡下发。
    "home_line_wall": True,
    "search_line_wall": False,
    # 聚合搜索是否覆盖独立库源（JS/Py 按分类建的库、CMS 资源库）。开启后这些库
    # 收录的片也能在全网搜索里搜到；同一 JS/Py 源只跑一次，不重复扇出。
    "search_indie_libs": True,
    # 弹幕（可选组件）：danmu_api 不随 FPK 分发。安装后由本服务拉起 Node 子进程，
    # 本地代理其接口；也可只填「外部实例地址」直接使用现成的 danmu_api。
    # 弹幕只在播放器里额外拉一次接口，失败一律静默，不参与播放策略。
    "danmaku_enabled": False,
    "danmaku_autostart": True,
    # 官方 App（Flutter + libass）没有弹幕层，但字幕层能渲染 ASS：
    # 把弹幕生成 ASS 字幕轨塞进 play/info，App 里就能看到滚动弹幕。
    "danmaku_native_sub": True,
    # 片源开头带广告/片头时，字幕轨弹幕整体平移（秒），正值延后、负值提前。
    "danmaku_sub_offset": 0,
    "danmaku_port": 19321,
    "danmaku_api_base": "",
    # 聚合媒体库：把多张独立库合并成一张库（同片只出一张海报，二级目录里按来源
    # 列出各成员库的线路）。成员各自独立库不受影响，删除聚合并行不影响成员。
    "agg_libs": [],
    # m3u8 流层去广告总开关（TVBox/OK影视 Pro rules 引擎 + 通用启发式）。
    "ad_filter_enabled": True,
    # 播放时动态检测（无订阅 rules 时，按 DISCONTINUITY 分段+时长/CDN/位置识别广告段）。
    "ad_filter_dynamic": True,
    # 分片编码参数(SPS)指纹去广告：识别"重新编码拼接、无任何结构特征"的广告。
    # 只读分片头 4~32KB，按块时长加权投票 + 多重守卫，判定不确定时绝不删。
    "ad_filter_sps": True,
    # HLS 片头内嵌推广裁剪（秒），按源精确指定：{"custom_xxx": 20, "源名": 20}。
    # 只作用于该源播放的在线 HLS 清单，按累计 EXTINF 删掉开头 N 秒的分片；
    # 0/未配置 = 不裁剪。适用于广告直接烧进正片开头、无独立分片特征的源（如速播）。
    "hls_head_trim": {},
    # 播放画面「文字遮挡」：对分片抽帧 OCR，命中自定义关键词就把该文字所在的
    # 小块区域模糊掉（不删分片、不裁剪时长）。适用于推广文字直接烧进正片画面、
    # 无法按分片结构识别的源。sources 为空 = 对所有源生效；否则按源 id/线路名/
    # 源显示名包含匹配启用。需要本机安装 OCR 组件（rapidocr + onnxruntime），
    # 缺失时该功能自动不可用、播放不受影响。
    "text_blur": {
        "enabled": False,
        "keywords": ["新葡京", "澳门", "棋牌", "彩票", "真人娱乐", "赞助发布",
                     "89320", "40086"],
        "sources": [],
        "detect_width": 720,
        "padding": 120,
        "blur_power": 12,
        "min_score": 0.5,
        "workers": 2,
        "cache_mb": 1024,
        "detect_every": 3,
        "hit_watch_seconds": 180,
        "detect_frames": 3,
        # 来源判不出来（独立库直连/标题记录已淘汰）时是否仍按启用处理
        "fallback_unknown": True,
    },
    # —— 混合直连（播放端直连源站，视频分片不经过 NAS 中转）——
    # 总开关，默认关闭：关闭时完全保持 v0.2.42 全量中转行为。开启后仅对【探测确认
    # 可裸连】的普通 HLS 直放线，把 m3u8 内分片地址改写为源站绝对 URL 让播放器直连；
    # AES 加密、去广告命中、解析(share)线、网盘/加固/T4 等特殊线一律自动回退中转。
    "direct_play_enabled": False,
    # 仅当线路首个分片在不带 Referer/UA 时仍返回 2xx/206 才允许直连（探测结果按源
    # 域名+线路短期记忆，避免每次起播都探测）。
    "direct_play_probe": True,
    # 直连资格探测结果的内存记忆时长（秒）；失败域名在此时长内直接回退中转。
    "direct_play_probe_ttl": 30 * 60,
    # —— 以下键合并自上游 1.4.116（管理台/播放展示层增强，不改变播放策略）——
    # 过滤伦理/成人分类：分类名命中伦理类词，或标题/备注命中伦理强特征词，
    # 搜索与聚合结果一律不注入（永不放开的是 _REDLINE_KW 红线词）。
    "filter_ethic": True,
    # 服务端转码总开关：仅对浏览器无法直放的编码（HEVC/AV1/10bit 等）按需转码；
    # 可直放的 H.264 保持 -c:v copy 不重编码，绝不影响秒播。
    "web_transcode": True,
    # 播放码率偏好：auto=不限（默认）/ high=优先高码率线路（按备注清晰度标记估算）
    "play_bitrate_mode": "auto",
    # 码率上限（kbps，0=不限）：只剔除备注明确高于上限的线路，无标记的线不误伤。
    "play_bitrate_cap_kbps": 0,
    # 只作用于该源播放的在线 HLS 清单，按累计 EXTINF 删掉开头 N 秒的分片；
    # 0/未配置 = 不裁剪。适用于广告直接烧进正片开头、无独立分片特征的源。
    "hls_head_trim": {},
    # 播放画面「文字遮挡」：对分片抽帧 OCR，命中自定义关键词就把该文字所在的
    # 小块区域模糊掉（不删分片、不裁剪时长）。需要本机安装 OCR 组件
    # （rapidocr + onnxruntime），缺失时该功能自动不可用、播放不受影响。
    "text_blur": {
        "enabled": False,
        "keywords": ["新葡京", "澳门", "棋牌", "彩票", "真人娱乐", "赞助发布",
                     "威尼斯", "太阳城", "立即注册", "官方网址"],
        "sources": [],
    },
    # 播放器线路显示别名：provider/source id -> 显示名（只影响线路菜单，不改库名）
    "line_names": {},
    # 单源独立媒体库固定条数：库卡片显示的数量与库内实际可翻条数统一为该值，
    # 滑到底即自然结束；0 = 不限制（沿用各分类真实尾页估算）。
    "standalone_fixed_total": 240,
    # 搜索结果交互：默认关闭，搜索结果保持「一张卡带集数聚合、点开直接播最优线」的
    # 开发版主线形态；开启后与首页一致，点卡片先进该片线路墙再选线路播放。
    "search_line_wall": False,
    # 聚合搜索是否覆盖独立库源（JS/Py 按分类建的库、CMS 资源库）。开启后这些库
    # 收录的片也能在全网搜索里搜到；同一 JS/Py 源只跑一次，不重复扇出。
    "search_indie_libs": True,
    # 聚合媒体库：把多张独立库合并成一张库（同片只出一张海报，二级目录里按来源
    # 列出各成员库的线路）。成员各自独立库不受影响，删除聚合不影响成员。
    "agg_libs": [],
}

# 已废弃、需从旧配置里清除的键（含曾引入后又移除的海报/冠军磁盘缓存）
_DEPRECATED = {
    "public_base", "strm_root",
    # 磁盘缓存已按 v0.2.42 机制移除（海报纯透传+浏览器强缓存，播放清单仅内存）
    "poster_disk_cache_enabled", "poster_cache_dir", "poster_disk_cache_max_mb",
    "poster_mem_cache_max", "poster_cache_ttl",
    "champion_cache_max_mb", "champion_cache_ttl",
    # 用户已明确撤回的试验功能：按需/短窗竞速、可见海报测速绑定
    "on_demand_race", "short_window_race", "poster_prewarm",
}
_BUILTIN_IDS = {s["id"] for s in DEFAULT_SOURCES}
# v1.4.54 起不再预置苹果CMS采集站。旧版本写进 state/config.json 的内置记录
# （builtin=True 且 id 在退休名单内）在加载时丢弃；用户自行添加的同名自定义
# 源（builtin=False）保留不动。
_RETIRED_BUILTIN_IDS = set(RETIRED_BUILTIN_IDS)
_BOOTSTRAP_BY_ID = {s["id"]: dict(s) for s in BOOTSTRAP_SOURCES}


def _is_plain_cms_source(source: dict) -> bool:
    """普通苹果 CMS 采集源（不含小雅/Guard/DRPY/T4/网盘等扩展源）。"""
    if not isinstance(source, dict):
        return False
    if source.get("xsrc") or source.get("catvod") or source.get("drpy"):
        return False
    if source.get("guard") or source.get("guard_native") or source.get("spider_src"):
        return False
    if source.get("kind") in ("t4", "py") or source.get("pyspider"):
        return False
    api = str(source.get("api") or "").strip().lower()
    return api.startswith(("http://", "https://"))


def _is_android_source(source: dict) -> bool:
    """历史 Guard/普通 csp 源判定；DRPY、T4、CMS 与网盘模块不受影响。"""
    # 自研 Unidbg sidecar 不依赖 Android/redroid，不能被旧安卓停用规则误伤。
    if source.get("guard_native"):
        return False
    sid = str(source.get("id") or "")
    api = str(source.get("api") or "")
    return bool(source.get("guard") or source.get("spider_src")
                or sid.startswith(("guard-", "spider-"))
                or api.startswith(("guard://", "csprun://")))




def _native_status_once(source, checker, statuses):
    # guard_native_source_status 只依赖本机引擎与 JAR 路径；不得跨加载或保存复用。
    if not source.get("guard_native"):
        return checker(source)
    jar = str(source.get("guard_jar") or "").strip()
    if jar not in statuses:
        statuses[jar] = checker(source)
    return statuses[jar]


def _normalize_no_android(cfg: dict, *, statuses=None) -> None:
    """在读取与每次持久化时统一停用旧安卓入口，不删除历史源记录。"""
    if statuses is None:
        statuses = {}
    cfg["guard_native_enabled"] = False
    cfg["guard_zone_enabled"] = False
    cfg["guard_playback_fallback"] = False
    import providers as _prov
    for source in cfg.get("sources") or []:
        # 自研 Guard 原生源与安卓运行时无关：按引擎/适配层/订阅 jar 的真实状态
        # 标注，避免继承旧版“主线已移除安卓运行时”的历史标记而被排除搜索。
        if source.get("guard_native"):
            # 公开构建会剥离 Guard 私有实现；旧状态里若仍带原生源，直接停用，
            # 不能因为缺少校验函数而让配置加载失败。
            checker = getattr(_prov, "guard_native_source_status", None)
            if checker is None:
                source["enabled"] = False
                source["runtime_unavailable"] = True
                source["runtime_reason"] = "当前构建不含 Guard 原生引擎"
                continue
            ready, reason = _native_status_once(source, checker, statuses)
            if ready:
                source.pop("runtime_unavailable", None)
                source.pop("runtime_reason", None)
            else:
                source["runtime_unavailable"] = True
                source["runtime_reason"] = reason
            continue
        if _is_android_source(source):
            source["enabled"] = False
            source["runtime_unavailable"] = True
            if source.get("legacy_guard_bridge_unavailable"):
                source["runtime_reason"] = "原生引擎暂无可用适配（站点可能已失效）"
            else:
                source["runtime_reason"] = "主线已移除安卓运行时"


class Config:
    _is_android_source = staticmethod(_is_android_source)

    def __init__(self):
        self._cfg: dict = {}
        self._drpy_live: dict = {}
        self._mtime = 0
        self.load()




    def load(self):
        with _LOCK:
            statuses = {}
            try:
                j = json.loads(_STATE.read_text())
            except FileNotFoundError:
                j = {}
            except Exception as exc:
                # 损坏不静默清空：保留 .bak 供恢复 + 告警日志，再回退默认配置。
                j = {}
                try:
                    bak = _STATE.with_suffix(".json.corrupt.bak")
                    bak.write_bytes(_STATE.read_bytes())
                    _log.warning("config.json 损坏(%s)，已备份到 %s 并回退默认配置",
                                 exc, bak)
                except Exception:
                    _log.warning("config.json 损坏(%s)，回退默认配置（备份失败）", exc)
            cfg = json.loads(json.dumps(DEFAULTS))  # deep copy
            cfg.update(j)
            for k in list(cfg.keys()):
                if k in _DEPRECATED:
                    cfg.pop(k, None)
            removed = set(cfg.get("removed_ids", []))

            # 源列表：以内置为底（跳过被删除的），保留用户的启用/改名/改地址，
            # 再追加用户自定义源。
            saved = j.get("sources") if isinstance(j.get("sources"), list) else []
            saved_by_id = {s.get("id"): s for s in saved if isinstance(s, dict)}
            merged = []
            for s in DEFAULT_SOURCES:
                if s["id"] in removed:
                    continue
                cur = saved_by_id.get(s["id"], {})
                m = dict(s)
                m.update({k: cur[k] for k in ("enabled", "name", "api") if k in cur})
                m["builtin"] = True
                m["standalone"] = bool(cur.get("standalone", False))
                m["loose_filter"] = bool(cur.get("loose_filter", False))
                if isinstance(cur.get("catalog_filter"), dict):
                    m["catalog_filter"] = cur["catalog_filter"]
                merged.append(m)
            for sid, s in saved_by_id.items():
                if sid in _BUILTIN_IDS or sid in removed:
                    continue
                # 历史内置采集站：上游 1.4.116 起不再注册进默认底表，但用户
                # 已有配置里这些记录仍在用（如 暴风资源/非凡资源），直接丢弃
                # 会静默删源。因此这里保留既有记录，只禁止新装默认注册。
                m = {k: s.get(k) for k in ("id", "name", "api", "enabled")}
                m["enabled"] = bool(s.get("enabled", True))
                m["standalone"] = bool(s.get("standalone", False))
                # 独立库（按 JS 源分类生成的库，不作为可搜索资源站参与聚合）
                if s.get("indie_lib"):
                    m["indie_lib"] = True
                    m["indie_key"] = str(s.get("indie_key") or "")
                    m["indie_type_id"] = str(s.get("indie_type_id") or "")
                m["loose_filter"] = bool(s.get("loose_filter", False))
                if isinstance(s.get("catalog_filter"), dict):
                    m["catalog_filter"] = s["catalog_filter"]
                m["builtin"] = bool(s.get("builtin", False))
                # 心魔/TVBox 配置源：解析器需要的配置键必须随源一起透传，
                # 否则重启后源退化成 api=xinmo:// 的普通 CMS 源，既不算 xinmo
                # 也没法解析（配置在 state/xinmo/sites/<key>.json）。
                if s.get("xinmo"):
                    m["xinmo"] = True
                    m["xinmo_key"] = str(s.get("xinmo_key") or "")
                    m["xinmo_name"] = str(s.get("xinmo_name") or "")
                    if s.get("xinmo_subscription"):
                        m["xinmo_subscription"] = True
                        m["xinmo_subscription_url"] = str(
                            s.get("xinmo_subscription_url") or "")
                # T4 远程订阅源的透传字段；pyspider 标记 Python 站源
                for key in ("kind", "site_key", "ext", "searchable",
                            "filterable", "indexs", "method", "pyspider"):
                    if key in s:
                        m[key] = s[key]
                merged.append(m)
            # issue #130：全新安装/升级后如果一条普通 CMS 都没有，聚合海量库
            # 没有路由可建，管理台与客户端只能一直显示“建库中”。此时补两条
            # 实测可用的公共源作引导；已有任意普通 CMS 的用户不注入。
            if not any(_is_plain_cms_source(s) for s in merged):
                for _b in BOOTSTRAP_SOURCES:
                    _sid = _b["id"]
                    if _sid in removed or any(
                            s.get("id") == _sid for s in merged):
                        continue
                    _cur = saved_by_id.get(_sid, {})
                    _row = dict(_b)
                    _row.update({k: _cur[k] for k in ("enabled", "name", "api")
                                 if k in _cur})
                    _row["builtin"] = True
                    merged.append(_row)
            # 历史 Guard/普通 csp 记录保留但不再进入可用源集合；加载时不主动
            # 回写旧文件，后续正常保存配置会把统一的停用状态一并落盘。
            cfg["sources"] = merged
            _normalize_no_android(cfg, statuses=statuses)
            cfg["removed_ids"] = sorted(removed)
            # 旧版本（单库/小数量）保存过的热门参数自动升级到深度爬取规模；
            # 仅在检测到旧小值时迁移一次，用户之后自定义的大值不会被覆盖。
            migrated = False
            try:
                if int(cfg.get("hot_limit", 0)) <= 120 and int(DEFAULTS["hot_limit"]) > 120:
                    cfg["hot_limit"] = DEFAULTS["hot_limit"]; migrated = True
                if int(cfg.get("hot_per_source", 0)) <= 40:
                    cfg["hot_per_source"] = DEFAULTS["hot_per_source"]; migrated = True
                if not cfg.get("hot_pages_per_source"):
                    cfg["hot_pages_per_source"] = DEFAULTS["hot_pages_per_source"]; migrated = True
                # 竞速单条超时：实验期曾改为 2.5s，现固化回 0.2.42 最优基准 4.0s。
                # 仅把实验值 2.5 迁回，用户手动设过的其它值保留。
                try:
                    if abs(float(cfg.get("line_fastest_timeout", 0)) - 2.5) < 1e-9:
                        cfg["line_fastest_timeout"] = DEFAULTS["line_fastest_timeout"]; migrated = True
                except (TypeError, ValueError):
                    pass
                # linepredict_ttl_min 旧默认 30 此前从未生效（死配置），
                # 存档里的 30 不是用户意图，迁移到新默认 60；其它值保留。
                try:
                    if abs(float(cfg.get("linepredict_ttl_min", 0)) - 30) < 1e-9:
                        cfg["linepredict_ttl_min"] = DEFAULTS["linepredict_ttl_min"]; migrated = True
                except (TypeError, ValueError):
                    pass
            except (TypeError, ValueError):
                pass
            if migrated:
                j.update({k: cfg[k] for k in
                          ("hot_limit", "hot_per_source", "hot_pages_per_source",
                           "linepredict_ttl_min")})
                try:
                    _atomic_write_json(_STATE, j)
                except Exception:
                    pass
            if not cfg.get("admin_token"):
                import secrets
                cfg["admin_token"] = secrets.token_hex(8)
            self._cfg = cfg
            try:
                self._mtime = _STATE.stat().st_mtime
            except FileNotFoundError:
                self._mtime = 0
                # 首次安装（state/config.json 尚不存在）：把合并后的默认配置落盘一次。
                # 否则干净安装后 status/管理页等依赖“文件存在”的路径会异常（见 issue #39）。
                try:
                    self._persist(cfg)
                    self._mtime = _STATE.stat().st_mtime
                except Exception:
                    pass

    def maybe_reload(self):
        try:
            mt = _STATE.stat().st_mtime
        except FileNotFoundError:
            return
        if mt != self._mtime:
            self.load()

    def get(self):
        with _LOCK:
            return json.loads(json.dumps(self._cfg))

    def peek(self):
        """只读快照（不复制）：给每次映射都会调用的热路径读开关用。

        调用方不得修改返回值；需要改配置一律走 save()/get()。深拷贝整份
        配置在高频路径（每集选集的广告过滤）里会占满事件循环，实测
        is_ad_episode -> get() 的 JSON dumps/loads 是媒体库首屏卡顿主因。
        """
        with _LOCK:
            return self._cfg

    def enabled_sources(self):
        self.maybe_reload()
        with _LOCK:
            # 最后一道防线：即使调用方绕过 load/_persist 直接改内存，也绝不让
            # 已移除的安卓源重新进入搜索、 catalog 路由或播放候选。
            return [dict(s) for s in self._cfg["sources"]
                    if s.get("enabled") and not s.get("runtime_unavailable") and not _is_android_source(s)]

    def all_sources(self):
        self.maybe_reload()
        with _LOCK:
            return [dict(s) for s in self._cfg["sources"]]

    def save(self, patch: dict):
        with _LOCK:
            cfg = self.get()
            for k, v in patch.items():
                if k in cfg:
                    cfg[k] = v
            self._persist(cfg)

    def _persist(self, cfg: dict):
        _normalize_no_android(cfg)
        _atomic_write_json(_STATE, cfg)
        self._cfg = cfg
        self._mtime = _STATE.stat().st_mtime

    @staticmethod
    def make_custom_id(api: str) -> str:
        return "custom_" + hashlib.md5(api.strip().encode()).hexdigest()[:10]

    def add_source(self, name: str, api: str, enabled: bool = True,
                   standalone: bool = False,
                   cms_style: str = "auto") -> tuple[bool, str]:
        """新增采集源。

        cms_style 仅作提示，实际解析由 cmscompat 自动识别：
        auto / maccms10 / maccms8 / seacms / generic。
        """
        with _LOCK:
            cfg = self.get()
            api = normalize_cms_api((api or "").strip())
            name = (name or "").strip()
            if not api.startswith(("http://", "https://")):
                return False, "API 地址需以 http(s):// 开头"
            if not name:
                name = api.split("/")[2]
            sid = self.make_custom_id(api)
            norm = api.rstrip("/").lower()
            if any(s["id"] == sid or s.get("api", "").rstrip("/").lower() == norm
                   for s in cfg["sources"]):
                return False, "该资源站地址已存在"
            style = str(cms_style or "auto").strip().lower() or "auto"
            rec = {"id": sid, "name": name, "api": api,
                   "enabled": bool(enabled), "standalone": bool(standalone),
                   "builtin": False}
            if style != "auto":
                rec["cms_style"] = style
            cfg["sources"].append(rec)
            self._persist(cfg)
            return True, sid

    def source_priorities(self) -> dict:
        with _LOCK:
            return dict(self.get().get("source_priority") or {})

    def import_t4_sources(self, sources: list[dict]) -> dict:
        import t4
        with _LOCK:
            cfg = self.get()
            existing = {s["id"] for s in cfg["sources"]}
            added, duplicate = [], 0
            for source in sources:
                sid = t4.source_id(source["api"], source.get("ext"))
                if sid in existing:
                    duplicate += 1
                    continue
                cfg["sources"].append(dict(
                    source, id=sid, kind="t4", builtin=False, standalone=False))
                existing.add(sid)
                added.append(source["name"])
            if added:
                self._persist(cfg)
            return {"candidates": len(sources), "added": len(added),
                    "added_names": added, "duplicate": duplicate}

    def add_t4_source(self, name: str, api: str, ext=None,
                      enabled: bool = True, searchable: bool = True,
                      method: str = "GET") -> tuple[bool, str]:
        """手动登记一个 T4 选片源（等价于订阅里 type=4 的站点）。

        订阅导入时由 import_t4_sources 批量落库；这里给管理后台一个单独新增的
        入口，字段与 tvbox.classify_site 的 type=4 分支保持一致。
        """
        import t4
        api = (api or "").strip()
        name = (name or "").strip()
        if not api.startswith(("http://", "https://")):
            return False, "T4 接口地址需以 http(s):// 开头"
        ext_text = ext
        if isinstance(ext, (dict, list)):
            ext_text = json.dumps(ext, ensure_ascii=False)
        ext_text = str(ext_text or "").strip() or None
        if not name:
            name = api.split("/")[2] if "://" in api else "T4 源"
        sid = t4.source_id(api, ext_text)
        with _LOCK:
            cfg = self.get()
            # 同一接口 + 不同 ext 是两个合法源（订阅导入也按此去重），
            # 只有 id（api+ext 的哈希）相同才算重复。
            if any(s.get("id") == sid for s in cfg["sources"]):
                return False, "该 T4 来源已存在"
            rec = {"id": sid, "name": name[:40], "api": api, "kind": "t4",
                   "site_key": "", "ext": ext_text, "enabled": bool(enabled),
                   "searchable": bool(searchable), "filterable": False,
                   "indexs": True,
                   "method": "POST" if str(method).upper() == "POST" else "GET",
                   "raw_type": "4", "builtin": False, "standalone": False}
            cfg["sources"].append(rec)
            self._persist(cfg)
            return True, sid

    def update_t4_source(self, sid: str, name: str | None = None,
                         api: str | None = None, ext: str | None = None,
                         searchable: bool | None = None,
                         method: str | None = None) -> tuple[bool, str]:
        """编辑 T4 源的名称 / 接口 / ext / 是否参与搜索 / 请求方式。

        接口或 ext 变了就按 t4.source_id 重建 id（与订阅导入的算法一致）。
        """
        import t4
        with _LOCK:
            cfg = self.get()
            target = next((s for s in cfg["sources"] if s.get("id") == sid), None)
            if not target or target.get("kind") != "t4":
                return False, "T4 来源不存在"
            if target.get("builtin"):
                return False, "内置源不支持修改接口"
            newapi = target.get("api", "")
            newext = target.get("ext")
            if api is not None:
                newapi = str(api).strip()
                if not newapi.startswith(("http://", "https://")):
                    return False, "T4 接口地址需以 http(s):// 开头"
            if ext is not None:
                newext = str(ext).strip() or None
            newid = t4.source_id(newapi, newext)
            if newid != sid and any(s.get("id") == newid for s in cfg["sources"]):
                return False, "该 T4 接口/ext 组合已存在"
            if name is not None:
                nm = str(name).strip()
                if nm:
                    target["name"] = nm[:40]
            if searchable is not None:
                target["searchable"] = bool(searchable)
            if method is not None:
                target["method"] = "POST" if str(method).upper() == "POST" else "GET"
            target["api"] = newapi
            target["ext"] = newext
            target["id"] = newid
            self._persist(cfg)
            return True, newid

    def add_pysource(self, name: str, key: str, enabled: bool = True,
                     standalone: bool = False) -> tuple[bool, str]:
        """登记一个 Python 站源（脚本已在 state/pyspider/scripts 落盘）。

        api 用 py://<key> 标识；drpy=True 让 catalog/providers/app 里的 spider
        链路（分类/详情/播放）直接复用，不用到处加语言分支。
        """
        key = str(key or "").strip()
        name = (name or "").strip()
        if not key:
            return False, "缺少脚本 key"
        with _LOCK:
            cfg = self.get()
            sid = "py-" + key
            if any(s.get("id") == sid for s in cfg["sources"]):
                return True, sid  # 幂等：重复登记直接返回既有 id
            if not name:
                name = "Python 源 " + key[-4:]
            cfg["sources"].append({
                "id": sid, "name": name, "api": "py://" + key,
                "enabled": bool(enabled), "standalone": bool(standalone),
                "builtin": False, "drpy": True, "pyspider": True, "kind": "py",
            })
            self._persist(cfg)
            return True, sid

    def remove_pysource(self, sid: str) -> bool:
        """删除 Python 站源记录（脚本文件由 pyspiders 单独管理）。"""
        with _LOCK:
            cfg = self.get()
            before = len(cfg["sources"])
            cfg["sources"] = [s for s in cfg["sources"]
                              if not (s.get("id") == sid and s.get("pyspider"))]
            if len(cfg["sources"]) == before:
                return False
            self._persist(cfg)
            return True

    def set_source_priority(self, mapping: dict) -> tuple[bool, str]:
        """整体保存源优先级（id -> 整数权重），忽略未知源与非法值。"""
        with _LOCK:
            cfg = self.get()
            valid = {s["id"] for s in cfg["sources"]}
            out = {}
            for k, v in (mapping or {}).items():
                if k in valid:
                    try:
                        out[k] = max(-100, min(100, int(v)))
                    except (TypeError, ValueError):
                        continue
            cfg["source_priority"] = out
            self._persist(cfg)
            return True, "ok"

    def set_subscription_proxy(self, proxy_url: str) -> tuple[bool, str]:
        """保存「订阅资源抓取」专用代理（空串=直连）。仅用于订阅配置与 DRPY 脚本，
        不影响播放与搜索。仅接受 http(s)/socks5 URL 形态。"""
        from urllib.parse import urlparse
        p = (proxy_url or "").strip()
        if p:
            u = urlparse(p)
            if u.scheme not in ("http", "https", "socks5", "socks5h") or not u.hostname:
                return False, "代理地址格式应为 http://user:pass@host:port"
        with _LOCK:
            cfg = self.get()
            cfg["subscription_proxy"] = p
            self._persist(cfg)
            return True, "ok"

    def set_source_proxy(self, proxy_url: str) -> tuple[bool, str]:
        """保存「资源站取源」专用代理（空串=直连），issue #30。
        仅用于搜索/分类/探测/详情；不影响订阅抓取与媒体播放。"""
        from urllib.parse import urlparse
        p = (proxy_url or "").strip()
        if p:
            u = urlparse(p)
            if u.scheme not in ("http", "https", "socks5", "socks5h") or not u.hostname:
                return False, "代理地址格式应为 http://user:pass@host:port"
        with _LOCK:
            cfg = self.get()
            cfg["source_proxy"] = p
            self._persist(cfg)
            return True, "ok"

    def set_source_proxy_mode(self, mode: str) -> tuple[bool, str]:
        """设置资源站代理模式：off/on/auto。"""
        m = str(mode or "auto").strip().lower()
        if m not in ("off", "on", "auto"):
            return False, "模式须为 off/on/auto"
        with _LOCK:
            cfg = self.get()
            cfg["source_proxy_mode"] = m
            self._persist(cfg)
            return True, "ok"

    def source_proxy_mode(self) -> str:
        try:
            m = str(self.get().get("source_proxy_mode") or "auto").strip().lower()
            return m if m in ("off", "on", "auto") else "auto"
        except Exception:
            return "auto"

    def update_source(self, sid: str, name: str | None = None,
                      api: str | None = None,
                      cms_style: str | None = None) -> tuple[bool, str]:
        """编辑资源站的显示名称 / 订阅(API)链接。

        - 改名：任意源均可；空名回退为域名。
        - 改链接：仅自定义源（builtin=False）允许，内置源改链会破坏升级一致性，
          如需自定义请删除后按新地址添加。新地址须 http(s) 且不能与其它源重复。
        改 api 后该自定义源 id（由旧地址哈希生成）会一并重建为新地址的 id。"""
        with _LOCK:
            cfg = self.get()
            target = next((s for s in cfg["sources"] if s["id"] == sid), None)
            if not target:
                return False, "源不存在"
            if name is not None:
                nm = str(name).strip()[:40]
                if not nm:
                    api0 = str(target.get("api", ""))
                    nm = api0.split("/")[2] if "://" in api0 else str(target.get("name", "资源站"))
                target["name"] = nm
            if api is not None:
                newapi = normalize_cms_api(str(api).strip())
                if not newapi.startswith(("http://", "https://")):
                    return False, "API 地址需以 http(s):// 开头"
                if target.get("builtin"):
                    return False, "内置源不支持改链接，请删除后以自定义源重新添加"
                norm = newapi.rstrip("/").lower()
                if any(s["id"] != sid and
                       s.get("api", "").rstrip("/").lower() == norm
                       for s in cfg["sources"]):
                    return False, "该资源站地址已存在"
                new_id = self.make_custom_id(newapi)
                if any(s["id"] == new_id for s in cfg["sources"] if s["id"] != sid):
                    return False, "该资源站地址已存在"
                target["api"] = newapi
                target["id"] = new_id
                # 同步迁移该源的独立库/优先级等按 id 记录的配置
                pr = cfg.get("source_priority") or {}
                if sid in pr:
                    pr[new_id] = pr.pop(sid)
                sid = new_id
            if cms_style is not None:
                st = str(cms_style).strip().lower() or "auto"
                if st == "auto":
                    target.pop("cms_style", None)
                else:
                    target["cms_style"] = st
            self._persist(cfg)
            return True, sid

    def set_line_name(self, provider: str, alias: str) -> tuple[bool, str]:
        """设置/清除某资源站在播放器线路菜单里的显示别名（不改资源站名与库标题）。"""
        if not provider:
            return False, "缺少资源站"
        with _LOCK:
            cfg = self.get()
            names = cfg.get("line_names")
            if not isinstance(names, dict):
                names = {}
                cfg["line_names"] = names
            alias = str(alias or "").strip()[:40]
            if alias:
                names[provider] = alias
            else:
                names.pop(provider, None)
            self._persist(cfg)
            return True, "ok"

    def upsert_indie_source(self, indie_key: str, type_id: str,
                            name: str, api: str, kind: str = "drpy",
                            ext: str = "") -> tuple[bool, str]:
        """新增/更新一个独立库源（源的一个分类 = 一张媒体库）。

        id 由 (源类型, 源key, 分类id) 决定，重复勾选只更新名称与启用态，不重复建库。
        kind="py" 表示 Python 站源（api=py://<key>），路由/详情/播放仍复用
        drpy 链路（pyspider=True 让 providers._drpy_site 返回 pyscript）。
        """
        is_py = str(kind or "").lower() == "py"
        with _LOCK:
            cfg = self.get()
            sid = ("indie-py-" if is_py else "indie-") + indie_key + "-" + \
                hashlib.md5(str(type_id).encode()).hexdigest()[:8]
            target = next((s for s in cfg["sources"] if s["id"] == sid), None)
            patch = {"name": name, "api": api, "enabled": True,
                     "standalone": True, "builtin": False,
                     "drpy": True, "indie_lib": True,
                     "indie_key": indie_key, "indie_type_id": str(type_id)}
            if is_py:
                patch.update({"pyspider": True, "kind": "py",
                              "ext": str(ext or "")})
            else:
                patch.update({"xsrc": True})
            if target:
                target.update(patch)
            else:
                cfg["sources"].append(dict(patch, id=sid))
            self._persist(cfg)
            return True, sid

    def set_guard_login_url(self, sid: str, url: str | None) -> tuple[bool, str]:
        """Persist one Guard source's web login URL (empty clears it).

        The URL is shown in the per-site login dialog; it is not a credential.
        Only native Guard sources may carry it, so a stale normal source can
        never leak a login page into an unrelated playback request.
        """
        value = str(url or "").strip()
        if len(value) > 2048:
            return False, "登录页 URL 过长（上限 2048 字符）"
        if value and (not re.match(r"(?i)^https?://", value)
                      or any(ch.isspace() for ch in value)):
            return False, "登录页需为 http(s):// 开头的有效 URL"
        with _LOCK:
            cfg = self.get()
            target = next((s for s in cfg["sources"] if s["id"] == sid), None)
            if not target:
                return False, "源不存在"
            if not target.get("guard_native"):
                return False, "仅 Guard 资源站支持保存登录页"
            if value:
                target["guard_login_url"] = value
            else:
                target.pop("guard_login_url", None)
            self._persist(cfg)
            return True, "ok"

    def set_standalone(self, sid: str, on: bool) -> tuple[bool, str]:
        with _LOCK:
            cfg = self.get()
            target = next((s for s in cfg["sources"] if s["id"] == sid), None)
            if not target:
                return False, "源不存在"
            if target.get("kind") == "t4" and on:
                return False, "T4 来源统一显示在「T4 选片」，无需逐插件建立独立库"
            target["standalone"] = bool(on)
            self._persist(cfg)
            return True, "ok"

    def pinned_lib_guids(self) -> set:
        with _LOCK:
            try:
                return set(self.get().get("pinned_libs") or [])
            except TypeError:
                return set()

    def set_lib_pinned(self, guid: str, on: bool) -> tuple[bool, str]:
        """置顶/取消置顶某个虚拟媒体库（guid）。"""
        if not isinstance(guid, str) or not guid:
            return False, "guid 非法"
        with _LOCK:
            cfg = self.get()
            cur = [g for g in (cfg.get("pinned_libs") or []) if isinstance(g, str)]
            if on:
                if guid not in cur:
                    cur.append(guid)
            else:
                cur = [g for g in cur if g != guid]
            cfg["pinned_libs"] = cur
            self._persist(cfg)
            return True, "ok"

    def set_loose_filter(self, sid: str, on: bool) -> tuple[bool, str]:
        """放宽正片（标题/备注噪音）过滤；分类层面的红线不受影响。"""
        with _LOCK:
            cfg = self.get()
            target = next((s for s in cfg["sources"] if s["id"] == sid), None)
            if not target:
                return False, "源不存在"
            target["loose_filter"] = bool(on)
            self._persist(cfg)
            return True, "ok"


    def set_source_enabled(self, sid: str, on: bool) -> tuple[bool, str]:
        """启用/停用一个已存在的源（订阅内逐条管理用，不删除任何数据）。"""
        with _LOCK:
            cfg = self.get()
            target = next((s for s in cfg["sources"] if s["id"] == sid), None)
            if not target:
                return False, "源不存在"
            target["enabled"] = bool(on)
            if on:
                target.pop("runtime_unavailable", None)
                target.pop("runtime_reason", None)
            self._persist(cfg)
            return True, "ok"

    def remove_source(self, sid: str) -> tuple[bool, str]:
        with _LOCK:
            cfg = self.get()
            target = next((s for s in cfg["sources"] if s["id"] == sid), None)
            if not target:
                return False, "源不存在"
            if target.get("builtin"):
                # 内置源不物理删除，标记移除（可在重置时恢复）
                if sid not in cfg["removed_ids"]:
                    cfg["removed_ids"].append(sid)
            cfg["sources"] = [s for s in cfg["sources"] if s["id"] != sid]
            self._persist(cfg)
            return True, "ok"

    def hide_source(self, sid: str) -> tuple[bool, str]:
        """隐藏一个内置源（只写 removed_ids，不物理删除，可随时恢复）。"""
        with _LOCK:
            cfg = self.get()
            target = next((s for s in cfg["sources"] if s["id"] == sid), None)
            if not target:
                return False, "源不存在"
            if not target.get("builtin"):
                return False, "仅内置源支持隐藏；自定义源请直接删除"
            if sid not in cfg["removed_ids"]:
                cfg["removed_ids"].append(sid)
            cfg["sources"] = [s for s in cfg["sources"] if s["id"] != sid]
            self._persist(cfg)
            return True, "ok"

    def restore_builtin(self, sid: str = "") -> tuple[bool, str]:
        """恢复单个被隐藏的内置源；sid 为空时恢复全部内置源。"""
        with _LOCK:
            cfg = self.get()
            if sid:
                if sid not in cfg.get("removed_ids", []):
                    return False, "该源未被隐藏"
                cfg["removed_ids"] = [x for x in cfg["removed_ids"] if x != sid]
                # 引导源不在 DEFAULT_SOURCES 里，恢复时需要显式放回；否则另一条
                # 引导源还在时注入条件不成立，被隐藏的那条永远回不来。
                if sid in _BOOTSTRAP_BY_ID and not any(
                        s.get("id") == sid for s in cfg["sources"]):
                    cfg["sources"].append(dict(_BOOTSTRAP_BY_ID[sid],
                                               builtin=True))
            else:
                cfg["removed_ids"] = []
            self._persist(cfg)
            self.load()
            return True, "ok"

    @staticmethod
    def normalize_keywords(raw) -> list[str]:
        """把逗号/换行/空白分隔的输入清洗成去重关键词列表。"""
        if isinstance(raw, str):
            parts = re.split(r"[,，、\n\r;；\s]+", raw)
        elif isinstance(raw, (list, tuple)):
            parts = []
            for item in raw:
                parts.extend(re.split(r"[,，、\n\r;；\s]+", str(item)))
        else:
            return []
        out, seen = [], set()
        for p in parts:
            k = p.strip()
            if k and k not in seen and len(k) <= 30:
                seen.add(k)
                out.append(k)
        return out

    def set_junk_keywords(self, raw) -> list[str]:
        kws = self.normalize_keywords(raw)
        self.save({"junk_keywords": kws})
        return kws

    def reset_junk_keywords(self) -> list[str]:
        self.save({"junk_keywords": list(JUNK_KEYWORDS)})
        return list(JUNK_KEYWORDS)

    def is_junk(self, title: str, remarks: str = "") -> bool:
        if not self._cfg.get("filter_junk", True):
            return False
        kws = self._cfg.get("junk_keywords", JUNK_KEYWORDS)
        hay = f"{title} {remarks}"
        return any(k and k in hay for k in kws)

    # ---- HLS 片头裁剪（合并自上游 1.4.116）--------------------------------
    HEAD_TRIM_MAX = 300

    def head_trim_map(self) -> dict:
        """{源id 或 源名: 秒数}，非法项自动丢弃。"""
        try:
            self.maybe_reload()   # 管理页改完无需重启即生效
            raw = self.peek().get("hls_head_trim") or {}
        except Exception:
            return {}
        if not isinstance(raw, dict):
            return {}
        out: dict[str, int] = {}
        for k, v in raw.items():
            try:
                n = int(round(float(v)))
            except (TypeError, ValueError):
                continue
            if n <= 0 or not str(k or "").strip():
                continue
            out[str(k).strip()] = min(self.HEAD_TRIM_MAX, n)
        return out

    def head_trim_seconds(self, *keys: str) -> int:
        """按源 id / 源名依次查找片头裁剪秒数，命中即返回，未配置返回 0。"""
        m = self.head_trim_map()
        if not m:
            return 0
        for k in keys:
            if not k:
                continue
            v = m.get(str(k))
            if v:
                return int(v)
        return 0

    def set_head_trim(self, items: dict) -> dict:
        """整体替换片头裁剪配置：仅接受 0~300 的整数秒，0 表示删除该项。"""
        clean: dict[str, int] = {}
        if isinstance(items, dict):
            for k, v in items.items():
                key = str(k or "").strip()
                if not key:
                    continue
                try:
                    n = int(round(float(v)))
                except (TypeError, ValueError):
                    continue
                if n > 0:
                    clean[key] = min(self.HEAD_TRIM_MAX, n)
        self.save({"hls_head_trim": clean})
        return clean
    # ---------------------------------------------------------- 聚合媒体库
    def agg_libs(self) -> list[dict]:
        """全部聚合媒体库（多张独立库合并成一张库）。"""
        with _LOCK:
            libs = self.get().get("agg_libs")
            if not isinstance(libs, list):
                return []
            return [dict(x) for x in libs if isinstance(x, dict) and x.get("id")]

    def agg_lib(self, aid: str) -> dict | None:
        return next((dict(x) for x in self.agg_libs() if x.get("id") == aid), None)

    def upsert_agg_lib(self, name: str, members: list[str],
                       aid: str = "") -> tuple[bool, str]:
        """新建/更新聚合媒体库。

        成员必须是已存在的独立库源（standalone=True 的源，含 drpy/pyspider 分类库
        与 CMS 资源库）。至少两张库才有聚合意义，单库请直接用原独立库。
        """
        nm = str(name or "").strip()[:40]
        mem: list[str] = []
        for m in (members or []):
            m = str(m or "").strip()
            if m and m not in mem:
                mem.append(m)
        if not nm:
            return False, "请填写聚合库名称"
        if len(mem) < 2:
            return False, "至少选择两张媒体库"
        with _LOCK:
            cfg = self.get()
            cfg_sources = {s["id"]: s for s in cfg["sources"]}
            for m in mem:
                s = cfg_sources.get(m)
                if not s or not s.get("standalone"):
                    return False, f"成员库不存在或不是独立库：{m}"
            libs = cfg.get("agg_libs")
            if not isinstance(libs, list):
                libs = []
                cfg["agg_libs"] = libs
            target = next((x for x in libs if x.get("id") == aid), None) if aid else None
            if target is None:
                aid = str(aid or "").strip()
                if not aid or any(x.get("id") == aid for x in libs):
                    aid = "agg-" + hashlib.md5(
                        (nm + "|" + ",".join(sorted(mem))).encode()).hexdigest()[:10]
                libs.append({"id": aid, "name": nm, "members": mem})
            else:
                target.update({"name": nm, "members": mem})
            self._persist(cfg)
            return True, aid

    def remove_agg_lib(self, aid: str) -> tuple[bool, str]:
        with _LOCK:
            cfg = self.get()
            libs = cfg.get("agg_libs")
            if not isinstance(libs, list):
                return False, "聚合库不存在"
            keep = [x for x in libs if x.get("id") != aid]
            if len(keep) == len(libs):
                return False, "聚合库不存在"
            cfg["agg_libs"] = keep
            # 同步清掉该库的显隐/排序设置，避免残留库键
            key = "agg:" + str(aid)
            cfg["lib_hidden"] = [k for k in (cfg.get("lib_hidden") or []) if k != key]
            cfg["lib_order"] = [k for k in (cfg.get("lib_order") or []) if k != key]
            acl = cfg.get("lib_acl") or {}
            for u, keys in list(acl.items()):
                if isinstance(keys, list) and key in keys:
                    acl[u] = [k for k in keys if k != key]
            cfg["lib_acl"] = acl
            self._persist(cfg)
            return True, "ok"

config = Config()


def normalize_cms_api(api: str) -> str:
    """规整苹果CMS采集地址，兼容苹果CMS10 的裸地址写法。

    支持并统一为可直接带 ac/t/pg 参数请求的形态：
      - https://x.com/api.php/provide/vod/            → 原样（补尾斜杠）
      - https://x.com/api.php/provide/vod             → 补尾斜杠
      - https://x.com/provide/vod/                    → 原样
      - https://x.com/api.php                          → /api.php/provide/vod/
      - https://x.com                                  → /api.php/provide/vod/
      - .../at/json 或 .../at/xml                      → 原样（保留格式声明）
    非苹果CMS形态（drpy/t4/其它聚合接口）原样返回，不做任何改写。
    """
    s = (api or "").strip()
    low = s.lower()
    if not low.startswith(("http://", "https://")):
        return s
    # 已带查询串的地址（如海洋CMS/自研接口 api.php?ac=list&t=1）原样保留：
    # 这类接口的路径本身就是采集入口，补 /provide/vod/ 会直接 404。
    if "?" in s:
        return s
    core, sep, query = s.partition("?")
    tail = (sep + query) if sep else ""
    m = re.match(r"^(https?://[^/]+)(/.*)?$", core, re.I)
    if not m:
        return s
    host, path = m.group(1), (m.group(2) or "")
    lowp = path.lower().rstrip("/")
    if "/provide/vod" in lowp:
        # PATH_INFO 形式的格式声明（/api.php/provide/vod/at/json）本身就是完整入口，
        # 补尾斜杠后部分站的 Nginx rewrite 会 404，这里原样保留。
        if re.search(r"/at/(json|xml|xmlsea)$", lowp):
            return core
        return core.rstrip("/") + "/" + tail
    if lowp in ("", "/api.php", "/api.php/provide", "/api.php/provide/vod"):
        return host + "/api.php/provide/vod/" + tail
    return s
