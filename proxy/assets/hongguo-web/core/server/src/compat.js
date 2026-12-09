'use strict';
/**
 * FNM 兼容层（fnmedia-ext 适配）。
 *
 * 目的：内核（hongguo-web 1.4.x）的对外契约是 /search /browse /episodes /stream
 * 这类「内核自有」接口；飞牛影视插件 fnmedia-ext 的 red 果驱动按旧 /api/* 契约
 * （/api/home|category|search|detail|play）取数。这里做一层纯映射，不新增任何
 * 上游请求逻辑：目录、分集、取址、解密、Range 全部仍由内核完成。
 *
 * 约定：
 *  - 只在进程内被 server.js 调用，路径前缀固定 /api/；
 *  - 本机回环请求免 x-api-key（进程只监听 127.0.0.1，见 FNM-PATCH.md）；
 *  - 卡片字段沿用旧契约（id/title/cover/remarks/tags/desc/score/heat…），
 *    驱动侧 MediaCard 直接吃这套字段；
 *  - 详情把 episodes 扁平化给驱动，同时保留 lines（旧 UI 兼容）；
 *  - 播放返回 type=native + /stream 直链：内核直出解密后的 MP4，驱动按
 *    kind=file 由 resolver 302 到该地址，App 侧 /direct 取流，Range 可拖动。
 */

const Client = require('./service/client');
const Tc = require('./compat-tc');
const Res = require('./service/res');
const Json = require('./util/json');
const Log = require('./util/log');

/** 每页条数（沿用站点配置的 24）。 */
const PAGE_SIZE = 24;

/** 首页/分类缓存（列表变动慢，省上游请求，降低风控概率）。 */
const LIST_TTL_MS = 60 * 1000;

/** 分类 id 表：id 是稳定契约，name 可随内核能力调整。 */
const CLASSES = [
  { id: 'short', name: '短剧热播' },
  { id: 'new', name: '最新上线' },
  { id: 'comic', name: '漫剧' },
  { id: 'ai', name: 'AI 短剧' },
  { id: 'rank_hot', name: '漫剧热播榜' },
  { id: 'rank_new', name: '漫剧新剧榜' },
  { id: 'rank_recommend', name: '漫剧推荐榜' },
];

/**
 * 旧分类 id 的别名。
 *
 * 旧运行时（0.14.33）暴露过 human/rank_human/rank_comic/rank_ai；用户可能已经
 * 把它们存成了订阅/收藏，这里保留别名映射到等价的现有分类，避免死链。
 */
const CLASS_ALIAS = {
  human: 'short',
  rank_human: 'rank_hot',
  rank_comic: 'rank_recommend',
  rank_ai: 'ai',
};

const listCache = new Map();

/** 本机回环：兼容层与 /stream 免鉴权只对这几种地址成立。 */
function isLoopback(req) {
  const sock = req && req.socket;
  const addr = sock && sock.remoteAddress ? String(sock.remoteAddress) : '';
  return addr === '127.0.0.1' || addr === '::1' || addr === '::ffff:127.0.0.1';
}

/**
 * 该请求是否走「本机免鉴权」通道：回环地址 + (兼容层或取流)。
 *
 * 只放行真正需要的两个前缀，别的接口哪怕来自回环也照旧要 key，
 * 避免以后把服务绑到 0.0.0.0 时把整个 API 裸奔。
 */
function localExempt(req, pathname) {
  if (!isLoopback(req)) return false;
  return pathname === '/stream' || pathname.startsWith('/api/');
}

function pageOf(pageArg) {
  const n = parseInt(pageArg, 10);
  return n > 0 ? n : 1;
}

function cacheGet(key) {
  const hit = listCache.get(key);
  if (hit === undefined) return null;
  if (Date.now() - hit.at > LIST_TTL_MS) {
    listCache.delete(key);
    return null;
  }
  return hit.body;
}

function cachePut(key, body) {
  if (listCache.size > 64) listCache.clear();
  listCache.set(key, { at: Date.now(), body });
}

/** 内核列表项 → 旧契约卡片。 */
function toCard(it) {
  const o = Json.obj();
  o.id = Json.optStr(it.series_id, '');
  o.title = Json.optStr(it.title, '');
  o.cover = Json.optStr(it.cover, '');
  o.remarks = '';
  const cnt = Json.optLong(it.episode_cnt, 0);
  if (cnt > 0) o.remarks = cnt + '集';
  o.tags = Json.optArr(it.tags);
  o.year = '';
  o.area = '';
  o.desc = Json.optStr(it.abstract, '');
  o.score = Json.optStr(it.score, '');
  o.heat = Json.optStr(it.hot, '');
  o.bang = '';
  o.rank = 0;
  return o;
}

/** 内核一页（Page: items/hasMore/nextSkip）→ 旧契约一页。 */
function toPage(pg, page, tid) {
  const items = Json.optArr(pg && pg.items).map(toCard).filter((x) => x.id !== '');
  const body = Json.obj();
  body.source = 'hongguo';
  body.tid = tid;
  body.items = items;
  body.page = page;
  body.hasMore = !!(pg && pg.hasMore);
  body.total = items.length;
  return body;
}

/** 按分类 id 取一页：短剧/漫剧/AI 剧走筛选接口，榜单走 rank 接口。 */
async function loadCategory(tid, page) {
  const size = PAGE_SIZE;
  const skip = (page - 1) * size;
  switch (tid) {
    case 'new':
      return Client.browsePage('short_play', { sort: 'online_time', limit: size }, null, skip);
    case 'short':
      return Client.browsePage('short_play', { sort: 'hot_score', limit: size }, null, skip);
    case 'comic':
      return Client.browsePage('comic_series', { sort: 'hot_score', limit: size }, null, skip);
    case 'ai':
      return Client.browsePage('ai_series', { sort: 'hot_score', limit: size }, null, skip);
    case 'rank_hot':
      return Client.rankPage('hot', size, skip);
    case 'rank_new':
      return Client.rankPage('new', size, skip);
    case 'rank_recommend':
      return Client.rankPage('recommend', size, skip);
    default:
      return null;
  }
}

async function apiHome(q) {
  const page = pageOf(q.page);
  if (page === 1) {
    const hit = cacheGet('home:1');
    if (hit !== null) return hit;
  }
  const pg = await loadCategory('short', page);
  const body = toPage(pg, page, '');
  body.classes = CLASSES;
  body.kind = 'home';
  body.filters = [];
  if (page === 1) cachePut('home:1', body);
  return body;
}

async function apiCategory(q) {
  const raw = Json.optStr(q.tid, '');
  const tid = CLASS_ALIAS[raw] !== undefined ? CLASS_ALIAS[raw] : raw;
  const page = pageOf(q.page);
  const key = 'cat:' + tid + ':' + page;
  const hit = cacheGet(key);
  if (hit !== null) return hit;
  const pg = await loadCategory(tid, page);
  if (pg === null) {
    const body = Json.obj();
    body.source = 'hongguo';
    body.tid = raw;
    body.items = [];
    body.page = page;
    body.hasMore = false;
    body.total = 0;
    body.error = '未知分类: ' + raw;
    return body;
  }
  const body = toPage(pg, page, tid);
  body.classes = CLASSES;
  cachePut(key, body);
  return body;
}

async function apiSearch(q) {
  const kw = Json.optStr(q.q, '').trim();
  const page = pageOf(q.page);
  const body = Json.obj();
  body.source = 'hongguo';
  body.q = kw;
  body.page = page;
  if (kw === '') {
    body.items = [];
    body.hasMore = false;
    body.total = 0;
    return body;
  }
  const size = PAGE_SIZE;
  const pg = await Client.searchPage(kw, size, (page - 1) * size);
  const items = Json.optArr(pg.items).map(toCard).filter((x) => x.id !== '');
  body.items = items;
  body.hasMore = !!pg.hasMore;
  body.total = items.length;
  return body;
}

async function apiDetail(q) {
  const id = Json.optStr(q.id, '').trim();
  if (id === '') throw new Error('缺少 id');
  const m = await Client.getEpisodes(id);
  const meta = Json.optObj(m.meta) || Json.obj();
  const rawEps = Json.optArr(m.episodes);
  const episodes = [];
  const lines = [];
  for (let i = 0; i < rawEps.length; i++) {
    const e = Json.optObj(rawEps[i]);
    if (e === null) continue;
    const vid = Json.optStr(e.vid, '');
    if (vid === '') continue;
    const idx = Json.optLong(e.index, i + 1);
    const ep = Json.obj();
    ep.id = vid;
    ep.name = Json.optStr(e.title, '') !== '' ? Json.optStr(e.title, '') : ('第' + idx + '集');
    ep.index = idx;
    ep.duration = Json.optLong(e.duration, 0);
    // 集时长给转码清单用（静态 VOD 清单需要总时长），免得每次 ffprobe。
    if (ep.duration > 0) Tc.noteDuration(vid, ep.duration);
    episodes.push(ep);
  }
  if (episodes.length === 0) throw new Error('该剧没有可分集播放的内容');

  const body = Json.obj();
  body.source = 'hongguo';
  body.id = Json.optStr(meta.series_id, id);
  body.title = Json.optStr(meta.title, '');
  body.cover = Json.optStr(meta.cover, '');
  body.desc = Json.optStr(meta.abstract, '');
  const cnt = Json.optLong(meta.episode_cnt, episodes.length);
  body.remarks = '共 ' + (cnt > 0 ? cnt : episodes.length) + ' 集';
  body.tags = Json.optArr(meta.tags);
  body.seasons = [];
  body.episodes = episodes;
  const line = Json.obj();
  line.flag = 'hg';
  line.name = '红果（内核直出）';
  line.episodes = episodes;
  lines.push(line);
  body.lines = lines;
  return body;
}

async function apiPlay(q) {
  const vid = Json.optStr(q.id, '').trim();
  if (vid === '') throw new Error('缺少 id');
  const mode = Json.optStr(q.mode, '').trim().toLowerCase();
  const body = Json.obj();
  const quality = Json.obj();
  if (mode === 'hls' || mode === 'tc') {
    // 静态 VOD 清单要先知道整集时长。优先用 /api/detail 已经带回来的时长；
    // 没带的话用调用方给的剧 id（sid）拉一次分集表（内核有 6h 缓存，几百毫秒），
    // 避免退到 ffprobe 那种要 2 秒多的兜底。
    if (Tc.durationOf(vid) <= 0) {
      const sid = Json.optStr(q.sid, '').trim();
      if (sid !== '') {
        try {
          const m = await Client.getEpisodes(sid);
          const rawEps = Json.optArr(m.episodes);
          for (let i = 0; i < rawEps.length; i++) {
            const e = Json.optObj(rawEps[i]);
            if (e === null) continue;
            Tc.noteDuration(Json.optStr(e.vid, ''), Json.optLong(e.duration, 0));
          }
        } catch (e) { /* 拉不到就走 ffprobe 兜底 */ }
      }
    }
    // 浏览器 / 无 HEVC 解码的客户端：服务端 ffmpeg 转 H.264 分片 HLS。
    const options = Tc.hlsOptions(vid);
    body.type = 'hls';
    body.url = options[0].url;
    body.contentType = 'application/vnd.apple.mpegurl';
    quality.options = options;
    quality.note = '服务端 ffmpeg 转 H.264 分片 HLS（Web/无 HEVC 硬解的客户端用），可拖动';
    body.quality = quality;
    return body;
  }
  const url = (q) => '/stream?vid=' + encodeURIComponent(vid)
    + '&quality=' + encodeURIComponent(q);
  const options = [
    { key: 'auto', label: '自动（最高）', height: 0, codec: '', transcode: false, hls: false, url: url('auto') },
    { key: '1080p', label: '1080P', height: 1080, codec: '', transcode: false, hls: false, url: url('1080p') },
    { key: '720p', label: '720P', height: 720, codec: '', transcode: false, hls: false, url: url('720p') },
    { key: '540p', label: '540P', height: 540, codec: '', transcode: false, hls: false, url: url('540p') },
  ];
  body.type = 'native';
  body.url = options[0].url;
  body.contentType = 'video/mp4';
  quality.options = options;
  quality.note = '内核直出解密后的 MP4（H.264/HEVC 自适应），支持 Range 拖动';
  body.quality = quality;
  return body;
}

/**
 * 处理兼容层请求。
 *
 * @returns {Promise<boolean>} 是否已处理（true 时调用方直接 return）
 */
async function handle(req, res, method, pathname, q) {
  if (!pathname.startsWith('/api/')) return false;
  if (method !== 'GET' && method !== 'HEAD') {
    Res.fail(req, res, 405, '兼容层只读');
    return true;
  }
  if (pathname.startsWith('/api/tc/')) {
    // /api/tc/<vid>/<quality>/<index.m3u8|init.mp4|seg_XXXXX.m4s>
    const parts = pathname.slice('/api/tc/'.length).split('/');
    const vid = parts[0] ? decodeURIComponent(parts[0]) : '';
    const quality = parts[1] ? decodeURIComponent(parts[1]) : '';
    const name = parts[2] ? decodeURIComponent(parts[2]) : '';
    try {
      if (parts.length === 3 && name === 'index.m3u8') await Tc.servePlaylist(req, res, vid, quality, q);
      else if (parts.length === 3 && name !== '') await Tc.serveSegment(req, res, vid, quality, name);
      else Res.fail(req, res, 404, '未知转码接口 ' + pathname);
    } catch (e) {
      const msg = e && e.message ? e.message : String(e);
      Log.warn('兼容层转码失败 ' + pathname + '：' + msg);
      Res.fail(req, res, 502, msg);
    }
    return true;
  }
  try {
    let body = null;
    if (pathname === '/api/home') body = await apiHome(q);
    else if (pathname === '/api/category') body = await apiCategory(q);
    else if (pathname === '/api/search') body = await apiSearch(q);
    else if (pathname === '/api/detail') body = await apiDetail(q);
    else if (pathname === '/api/play') body = await apiPlay(q);
    else {
      Res.fail(req, res, 404, '未知兼容接口 ' + pathname);
      return true;
    }
    Res.json(req, res, 200, body);
  } catch (e) {
    const msg = e && e.message ? e.message : String(e);
    Log.warn('兼容层失败 ' + pathname + '：' + msg);
    Res.fail(req, res, 502, msg);
  }
  return true;
}

module.exports = {
  handle, isLoopback, localExempt, CLASSES, CLASS_ALIAS,
  // 纯函数导出：便于 tests/test_hongguo_core_compat.py 用 node 直接断言映射结果
  toCard, toPage, apiPlay,
  transcodeStats: () => Tc.stats(),
};
