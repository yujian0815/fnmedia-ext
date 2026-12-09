'use strict';
/**
 * 签名入口。
 *
 * 本文件曾手工移植 V3 六个签名头（x-gorgon / x-khronos / x-ladon / x-argus /
 * x-helios / x-medusa）的完整实现，现已整体删除：签名一律由 core/thl-sign.js
 * （vendor 便携签名器，GPL-3.0-only，源自 never88gone/THLRedGuo 官方数据源）
 * 产出，与官方 App 的字节封装一致。
 *
 * 保留的职责：
 *
 *   sign(url, body)     六头签名，直接转发 thl-sign（列表 / 搜索 / 详情等接口）
 *   branchOf(url, body) hashF13 分支判定；branch==1 上游不认（实测 110001），
 *                       调用方据此外抖动 _rticket 重签
 *   branchV5(query, body) V5 播放签名的分支判定（只接受 branch 0）
 *   signPlaybackV5()    V5 播放签名封装：query 编码 + _rticket 抖动 + 取三头
 *
 * 注意：签名对 query 字节级敏感，URL 必须与最终发出的请求完全一致
 * （签名只读 url 的 '?' 之后部分，因此调用方传入什么就签什么）。
 */
const crypto = require('crypto');
const Crypto = require('../util/crypto');
// 便携签名器（vendor，GPL-3.0-only）：所有签名头均由它产出。
const ThlSign = require('./thl-sign');

// SM3 由 Node 内置 crypto 提供（依赖 OpenSSL >= 1.1.1，Node >= 18 均满足）；
// 不可用时直接抛错，不做降级 —— branchV5 的分支判定依赖 SM3。
if (!crypto.getHashes().includes('sm3')) {
  throw new Error('当前 Node 运行时缺少 SM3 算法支持（需 OpenSSL >= 1.1.1），播放签名分支判定无法工作');
}

function md5(data) {
  return Crypto.md5(data);
}

function sm3(data) {
  return crypto.createHash('sm3').update(data).digest();
}

function le32(v) {
  const b = Buffer.alloc(4);
  b.writeInt32LE(v | 0, 0);
  return b;
}

/** getIv：按字节奇偶交替混合的 32 位状态机（分支判定的 IV 种子）。 */
function getIv(iv, data) {
  let value = iv;
  for (let i = 0; i < data.length; i++) {
    const d = data[i] & 0xff;
    if ((i & 1) === 0) {
      value = ((value >>> 4) ^ value ^ (value << 6) ^ d) | 0;
    } else {
      value = ~((value >>> 7) ^ value ^ (d | (value << 12)));
    }
  }
  return value;
}

function queryOf(url) {
  const i = url.indexOf('?');
  return i < 0 ? '' : url.substring(i + 1);
}

function paramOf(query, key, fallback) {
  for (const kv of query.split('&')) {
    const eq = kv.indexOf('=');
    if (eq <= 0) continue;
    if (kv.substring(0, eq) === key) {
      const v = kv.substring(eq + 1);
      if (v.length > 0) return v;
    }
  }
  return fallback;
}

// ==================== 六头签名入口 ====================

/**
 * 计算一组签名头（六个），全部由 thl-sign 便携签名器产出。
 *
 * @param {string} url  完整 URL（含 query），必须与最终请求一致
 * @param {Buffer|null} body 请求体字节；GET 传 null
 * @param {number} [khronos] 可选的秒级时间戳；缺省取当前时间
 * @returns {object} x-gorgon / x-khronos / x-ladon / x-argus / x-helios / x-medusa
 */
function sign(url, body, khronos) {
  const ts = (khronos === undefined || khronos === null)
    ? Math.floor(Date.now() / 1000) : khronos;
  // 便携签名器只读 device_id（格式 10~24 位、首位非 0），从最终 query 中取，
  // 与上游「签名只认本次请求的 query」的语义一致。
  const deviceId = paramOf(queryOf(url), 'device_id', '');
  if (!/^[1-9][0-9]{9,23}$/.test(deviceId)) {
    throw new Error('签名需要合法 device_id（10~24 位数字、首位非 0），'
      + '当前 query 中为 "' + deviceId + '"');
  }
  return ThlSign.sign(url, body, ts, { device_id: deviceId });
}

/**
 * hashF13 分支判定：branch 0 为主分支，1 不被服务端接受，2 为备用变体。
 * 与官方数据源取分支的方式一致（iv 低 4 位派生的三分支）。
 */
function branchOf(url, body, khronos) {
  const bodyMd5 = body != null && body.length > 0 ? md5(body) : Buffer.alloc(16);
  const q = sm3(Buffer.from(queryOf(url)));
  const iv = getIv(getIv(getIv(0x20230928, q), bodyMd5), le32(khronos | 0));
  const low = iv & 15;
  return low - (((low * 171) >> 9) * 3);
}

// ==================== V5 播放签名 ====================

/** v5 分支：iv 低 4 位等于 12 才算 branch 0（与 signPlayback 的选 ticket 逻辑一致）。 */
function branchV5(queryStr, body, khronos) {
  const bodyMd5 = body != null && body.length > 0 ? md5(body) : Buffer.alloc(16);
  const q = sm3(Buffer.from(queryStr));
  const iv = getIv(getIv(getIv(0x20230928, q), bodyMd5), le32(khronos | 0));
  return ((iv & 15) === 12) ? 0 : 1;
}

/** v5 query 编码：与参考实现的 URLEncoder 兜底一致（只额外转 !'()）。 */
function signV5Encode(value) {
  return encodeURIComponent(String(value))
    .replace(/[!'()]/g, (c) => '%' + c.charCodeAt(0).toString(16).toUpperCase());
}

function encodeV5Query(values) {
  const parts = [];
  for (const k of Object.keys(values)) {
    parts.push(signV5Encode(k) + '=' + signV5Encode(String(values[k])));
  }
  return parts.join('&');
}

/**
 * v5 播放签名：在 0..1023 内调整 _rticket 直到 branch 0，返回最终 URL 与签名头。
 * 对应 N3urda/hongguoTV Signer.signPlayback（mobileV5=true）。
 *
 * 三个头由 thl-sign.js（vendor 便携签名器）产出，必须来自同一条签名链；
 * x-gorgon / x-ladon / x-argus 上游不校验，不发送。
 *
 * @param {string} base 不含 query 的接口 URL
 * @param {object} values 有序 query 参数（不含 _rticket，本函数内部追加并抖动）
 * @param {Buffer|null} body 请求体字节（gzip 或明文，须与最终发送内容一致）
 * @param {number} now 毫秒时间戳
 * @returns {{url: string, headers: object}}
 */
function signPlaybackV5(base, values, body, now) {
  const ts = Math.floor(now / 1000);
  for (let offset = 0; offset <= 1023; offset++) {
    const ticket = now + offset;
    const query = encodeV5Query(Object.assign({}, values, { _rticket: String(ticket) }));
    if (branchV5(query, body, ts) !== 0) continue;
    const url = base + '?' + query;
    const all = ThlSign.sign(url, body, ts, values);
    const headers = {
      'x-khronos': all['x-khronos'],
      'x-helios': all['x-helios'],
      'x-medusa': all['x-medusa'],
    };
    if (body != null && body.length > 0) {
      headers['Content-Type'] = 'application/json; charset=utf-8';
      headers['x-ss-stub'] = md5(body).toString('hex').toUpperCase();
    }
    return { url, headers };
  }
  throw new Error('无法生成播放签名');
}

module.exports = {
  sign,
  branchOf,
  // v5 播放签名（供 app-source.js 取直链使用）
  signPlaybackV5,
};
