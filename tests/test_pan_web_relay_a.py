"""beta.8 P0：Web + 夸克/UC 的出链语义（1a 普通文件中转 + 1b(A) 清单改写）。

事故形状（2026-11-28 beta.7 线上）：
  Web + 夸克 ⇒ `_pan_stream` 在清单分支之前就 502 `needs_cookie`；
  即便放过去，清单只绝对化到 `drive.quark.cn`，浏览器裸取 412。

本文件钉死的契约：
  1. Web + 夸克**普通文件** ⇒ `206` + `X-Fnmedia-Relay: fallback`
     + `X-Fnmedia-Relay-Reason: needs_cookie`，日志带真实上游状态；
  2. Web + 夸克 **m3u8** ⇒ `200` + `#EXTM3U`，body 里**不得**留任何
     CDN 绝对地址（分片/密钥全改写回本机 `/seg`），`mg=pan-<provider>-<fid>`；
  3. m3u8 取不到或改写失败 ⇒ `502` + `Relay: none` + `hls_manifest_failed`，
     **绝不落到字节中转**（"清单直吐"是看起来有响应、实际不可播的假绿形态）;
  4. `/seg` 只放行 `pan-` 前缀占位 mg 声明的 provider 自家 CDN，其余 403 且零出站；
     `b64d` 解不出/控制字符 ⇒ 400；非 `pan-` 前缀的 mg 行为零变化。

红先基准 = 线上 beta.7 字节（`proxy/app.py` sha 前缀 `faab4641`，22329 行）。
"""
from __future__ import annotations

import re
import sys
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

_ROOT = Path(__file__).resolve().parents[1]
for _p in (_ROOT / "proxy", _ROOT / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import httpx  # noqa: E402
from starlette.requests import Request  # noqa: E402

import app as appmod  # noqa: E402

_REAL_ASYNC_CLIENT = httpx.AsyncClient

_MANIFEST = (
    "#EXTM3U\n"
    "#EXT-X-VERSION:3\n"
    "#EXT-X-TARGETDURATION:6\n"
    "#EXT-X-KEY:METHOD=AES-128,URI=\"/key/k1.bin\"\n"
    "#EXTINF:6.000,\n"
    "seg_0.ts\n"
    "#EXTINF:6.000,\n"
    "https://drive.quark.cn/abs/seg_1.ts\n"
    "#EXT-X-ENDLIST\n"
)


def _b64(url: str) -> str:
    return appmod.b64e(url)


class _Upstream:
    """中转上游的假响应（206 + Range）。"""

    status_code = 206
    headers = {"content-type": "video/mp2t",
               "content-range": "bytes 0-1/9",
               "content-length": "2"}
    content = b"xx"

    async def aiter_raw(self, _n=None):
        yield b"xx"

    async def aread(self):
        return b"xx"

    async def aclose(self):
        return None


class _ManifestResp:
    def __init__(self, text, status=200):
        self.text = text
        self.status_code = status


@unittest.skipUnless(getattr(appmod, "_PAN_MODS", {}).get("quark") is not None,
                     "lite build without pan modules")
class _PanHarness(unittest.IsolatedAsyncioTestCase):
    """把 `_pan_stream` 的两类上游（m3u8 取清单 / 分片中转）分别打桩。"""

    def setUp(self):
        self.relay_calls = []      # [(method, url)]
        self.manifest_calls = []   # [url]
        self.relay_headers = []    # 每次中转收到的 headers
        self.manifest_status = 200
        self.manifest_text = _MANIFEST
        self.relay_resp = _Upstream()

    def _factory(self, **kw):
        # 中转 client 的特征是 follow_redirects=True；清单 client 是 timeout=40。
        if kw.get("follow_redirects"):
            outer = self

            class _RelayCli:
                def build_request(self, method, url, **k):
                    outer.relay_calls.append((method, str(url)))
                    outer.relay_headers.append(dict(k.get("headers") or {}))
                    return object()

                async def send(self, *a, **k):
                    return outer.relay_resp

                async def aclose(self):
                    return None

            return _RelayCli()
        if kw.get("timeout") == 40:
            outer = self

            class _ManifestCli:
                async def __aenter__(self):
                    return self

                async def __aexit__(self, *a):
                    return False

                async def get(self, url, **k):
                    outer.manifest_calls.append(str(url))
                    return _ManifestResp(outer.manifest_text,
                                         outer.manifest_status)

            return _ManifestCli()
        return _REAL_ASYNC_CLIENT(**kw)

    def _pan_mod(self, url, m3u8=False, cookie="ck=1"):
        mod = mock.MagicMock()
        mod.playable.return_value = {"url": url, "m3u8": m3u8}
        mod.auth_cookie_or_raise.return_value = cookie
        return mod

    async def _play(self, mod, path="/v/api/ext/pan/play?fid=FID1", web=True,
                    ua="Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120"):
        with mock.patch.object(appmod, "_pan_mod", lambda key: mod, create=True), \
                mock.patch.object(appmod, "_pan_web_like", lambda r: web,
                                  create=True), \
                mock.patch("httpx.AsyncClient", self._factory):
            transport = httpx.ASGITransport(app=appmod.app,
                                            raise_app_exceptions=False)
            async with _REAL_ASYNC_CLIENT(transport=transport,
                                          base_url="http://t") as c:
                return await c.get(path, headers={"User-Agent": ua,
                                                  "Range": "bytes=0-1"})

    # ---- 1a：普通文件 -------------------------------------------------
    async def test_web_quark_plain_file_relays_206_fallback(self):
        mod = self._pan_mod("https://x.invalid/q.mkv", m3u8=False)
        with self.assertLogs("fnmedia", level="INFO") as logs:
            r = await self._play(mod)
        joined = "\n".join(logs.output)
        self.assertEqual(r.status_code, 206,
                         f"Web+夸克普通文件必须 206 中转 body={len(r.content)}")
        self.assertEqual(r.headers.get("X-Fnmedia-Relay"), "fallback")
        self.assertEqual(r.headers.get("X-Fnmedia-Relay-Reason"),
                         "needs_cookie")
        self.assertIn("pan relay provider=quark", joined)
        self.assertIn("reason=needs_cookie", joined)
        self.assertIn("status=206", joined,
                      "中转日志必须带真实上游状态（不许提前写 206）")
        self.assertEqual(len(self.relay_calls), 1)
        self.assertEqual(self.relay_calls[0][1], "https://x.invalid/q.mkv")

    async def test_web_relay_failure_is_502_not_fake_206(self):
        """上游取不到字节 ⇒ 502，日志里的 status 必须是 502 不是 206。"""

        class _Boom(_Upstream):
            status_code = 502

        self.relay_resp = _Boom()
        mod = self._pan_mod("https://x.invalid/q.mkv", m3u8=False)
        with self.assertLogs("fnmedia", level="INFO") as logs:
            r = await self._play(mod)
        joined = "\n".join(logs.output)
        self.assertEqual(r.status_code, 502)
        self.assertIn("status=502", joined)

    # ---- 1b(A)：清单改写 ----------------------------------------------
    async def test_web_quark_m3u8_rewritten_to_local_seg(self):
        mod = self._pan_mod("https://drive.quark.cn/m/master.m3u8", m3u8=True)
        r = await self._play(mod)
        body = r.text
        self.assertEqual(r.status_code, 200,
                         f"Web+夸克 m3u8 必须 200 改写 body={body[:120]}")
        self.assertIn("#EXTM3U", body)
        self.assertNotIn("quark.cn", body,
                         "清单里不得留 CDN 绝对地址（浏览器裸取 412）")
        self.assertIn("/seg?u=", body)
        # mg 必须是 `pan-{provider}-{sha1(fid)[:16]}`：`/seg` 靠前缀选白名单，
        # 用 quote(fid) 时含 `/` 的 fid 会在路径解码后失配（404 而非降级）。
        self.assertRegex(body, r"pan-quark-[0-9a-f]{16}",
                         f"mg 形状不对（前缀或摘要）body={body[:200]}")
        self.assertIn("/pan-quark-", body,
                      "分片必须指回带 provider 的占位 mg")
        self.assertIn("#EXT-X-KEY", body,
                      "EXT-X-KEY 也要保留并改写")
        self.assertEqual(r.headers.get("X-Fnmedia-Relay"), "fallback")
        self.assertEqual(r.headers.get("X-Fnmedia-Relay-Reason"),
                         "needs_cookie")

    @unittest.skipIf(getattr(appmod, "_PAN_MODS", {}).get("baidu") is None,
                     "lite build without panbaidu")
    async def test_web_baidu_m3u8_rewritten_to_local_seg(self):
        self.manifest_text = (
            "#EXTM3U\n"
            "#EXT-X-KEY:METHOD=AES-128,URI=\"/key/k1.bin\"\n"
            "#EXTINF:6.000,\n"
            "seg_0.ts\n"
            "#EXTINF:6.000,\n"
            "https://d.pcs.baidu.com/abs/seg_1.ts\n"
            "#EXT-X-ENDLIST\n")
        mod = self._pan_mod("https://d.pcs.baidu.com/m/master.m3u8", m3u8=True)
        r = await self._play(mod, path="/v/api/ext/pan/baidu/play?fid=FID1")
        body = r.text
        self.assertEqual(r.status_code, 200, body[:200])
        self.assertNotIn("baidu.com", body)
        self.assertNotIn("baidupcs.com", body)
        self.assertIn("/seg?u=", body)
        self.assertRegex(body, r"pan-baidu-[0-9a-f]{16}")

    @unittest.skipIf(getattr(appmod, "_PAN_MODS", {}).get("xunlei") is None,
                     "lite build without panxunlei")
    async def test_web_xunlei_m3u8_rewritten_to_local_seg(self):
        self.manifest_text = (
            "#EXTM3U\n"
            "#EXTINF:6.000,\n"
            "https://vod-hls.xunlei.com/abs/seg_1.ts\n"
            "#EXT-X-ENDLIST\n")
        mod = self._pan_mod("https://vod-hls.xunlei.com/m/master.m3u8",
                            m3u8=True)
        r = await self._play(mod, path="/v/api/ext/pan/xunlei/play?fid=FID1")
        body = r.text
        self.assertEqual(r.status_code, 200, body[:200])
        self.assertNotIn("xunlei.com", body)
        self.assertIn("/seg?u=", body)
        self.assertRegex(body, r"pan-xunlei-[0-9a-f]{16}")

    async def test_web_m3u8_manifest_500_is_502_no_relay(self):
        self.manifest_status = 500
        mod = self._pan_mod("https://drive.quark.cn/m/master.m3u8", m3u8=True)
        r = await self._play(mod)
        self.assertEqual(r.status_code, 502,
                         "清单取不到不能落到字节中转")
        self.assertEqual(r.headers.get("X-Fnmedia-Relay"), "none")
        self.assertEqual(r.headers.get("X-Fnmedia-Relay-Reason"),
                         "hls_manifest_failed")
        self.assertEqual(self.relay_calls, [],
                         f"清单失败后不得再出网 relay={self.relay_calls}")

    async def test_web_m3u8_not_m3u8_body_is_502(self):
        self.manifest_text = "<html>not a playlist</html>"
        mod = self._pan_mod("https://drive.quark.cn/m/master.m3u8", m3u8=True)
        r = await self._play(mod)
        self.assertEqual(r.status_code, 502)
        self.assertEqual(r.headers.get("X-Fnmedia-Relay-Reason"),
                         "hls_manifest_failed")

    @unittest.skipIf(getattr(appmod, "_PAN_MODS", {}).get("baidu") is None,
                     "lite build without panbaidu")
    async def test_seg_baidu_allows_cdn_and_injects_login_cookie(self):
        with mock.patch("panbaidu.auth_cookie_or_raise",
                        return_value="BDUSS=ck", create=True):
            r, fetched = await self._seg(
                "pan-baidu-abc", "https://d.pcs.baidu.com/1.ts")
        self.assertEqual(r.status_code, 206, r.text[:120])
        self.assertEqual(fetched["headers"].get("Cookie"), "BDUSS=ck")

    @unittest.skipIf(getattr(appmod, "_PAN_MODS", {}).get("xunlei") is None,
                     "lite build without panxunlei")
    async def test_seg_xunlei_allows_cdn_and_injects_android_ua(self):
        with mock.patch("panxunlei.stream_headers",
                        return_value={"User-Agent": "XL-ANDROID"},
                        create=True):
            r, fetched = await self._seg(
                "pan-xunlei-abc", "https://vod-hls.xunlei.com/1.ts")
        self.assertEqual(r.status_code, 206, r.text[:120])
        self.assertEqual(fetched["headers"].get("User-Agent"), "XL-ANDROID")

    # ---- /seg 白名单 ---------------------------------------------------
    async def _seg(self, mg, url, cookie="ck=1", fetch=None, signed=False):
        fetched = {}

        async def _fake(request, url_, headers, **kw):
            fetched["url"] = url_
            fetched["headers"] = dict(headers)
            return _Upstream()

        _retry = _fake if fetch is None else fetch
        with mock.patch.object(appmod, "ext_get_retry", new=_retry), \
                mock.patch.object(appmod, "ext_get_stream_retry",
                                  new=_retry), \
                mock.patch("pan.auth_cookie_or_raise", return_value=cookie,
                           create=True), \
                mock.patch("panuc.auth_cookie_or_raise", return_value=cookie,
                           create=True):
            transport = httpx.ASGITransport(app=appmod.app,
                                            raise_app_exceptions=False)
            async with _REAL_ASYNC_CLIENT(transport=transport,
                                          base_url="http://t") as c:
                if signed:
                    query = appmod._seg_url(mg, url).split("?", 1)[1]
                    r = await c.get(
                        f"{appmod.ONLINE_PREFIX}/{mg}/seg?{query}")
                else:
                    r = await c.get(
                        f"{appmod.ONLINE_PREFIX}/{mg}/seg?u={_b64(url)}")
        return r, fetched

    async def test_pan_seg_quark_allowed_and_injects_cookie(self):
        r, fetched = await self._seg("pan-quark-FID1",
                                     "https://drive.quark.cn/x.ts")
        self.assertEqual(r.status_code, 206,
                         f"合法夸克分片必须 206 body={r.content[:80]}")
        self.assertEqual(fetched.get("headers", {}).get("Cookie"), "ck=1",
                         "上游必须真的收到网盘 Cookie")
        # 分片走中转就必须自报 fallback，否则播放器与日志都无法区分
        # "CDN 直连"与"NAS 代取"；Reason 只打清单，分片不得带。
        self.assertEqual(r.headers.get("X-Fnmedia-Relay"), "fallback",
                         f"pan 分片成功路径缺 fallback 头 headers="
                         f"{dict(r.headers)}")
        self.assertIsNone(r.headers.get("X-Fnmedia-Relay-Reason"),
                          "分片不得带 Relay-Reason（那是清单的字段）")

    async def test_pan_seg_upstream_302_is_502_without_location(self):
        """上游 302 绝不能透传、更不能被客户端跟跳带走 Cookie。

        `app.state.ext` 构造时就 `follow_redirects=True`，而 Cookie 是我们
        显式塞进 headers 的；一旦跟跳，NAS 会带着网盘 Cookie 出白名单。
        """
        calls = []

        class _Redirect(_Upstream):
            status_code = 302
            headers = {"location": "https://evil.example/steal"}

        fwd_flags = []

        async def _fetch(request, url_, headers, **kw):
            calls.append((url_, dict(headers)))
            fwd_flags.append(kw.get("follow_redirects"))
            return _Redirect()

        r, _ = await self._seg("pan-quark-FID1",
                               "https://drive.quark.cn/x.ts", fetch=_fetch)
        self.assertEqual(r.status_code, 502,
                         f"上游 3xx 必须转 502 got={r.status_code}")
        self.assertIsNone(r.headers.get("location"),
                          "不得把上游 Location 透给播放器")
        self.assertEqual(len(calls), 1,
                         f"302 之后不得再出站 calls={calls}")
        # 光有 handler 的 3xx 拦截不够：生产上 client 自己就会跟跳，
        # 必须显式把 follow_redirects 关掉（None 会沿用 app.state.ext 的 True）。
        self.assertEqual(fwd_flags, [False],
                         f"pan 分片必须显式 follow_redirects=False，实际 {fwd_flags}")

    async def _raw_seg(self, query: str):
        """原样打 `?u=`（不做 b64e），用于"参数坏"与状态码三分法。"""
        calls = []

        async def _boom(*a, **k):
            calls.append(a)
            raise AssertionError("参数坏/不许时不得出网")

        with mock.patch.object(appmod, "ext_get_retry", new=_boom), \
                mock.patch.object(appmod, "ext_get_stream_retry", new=_boom):
            transport = httpx.ASGITransport(app=appmod.app,
                                            raise_app_exceptions=False)
            async with _REAL_ASYNC_CLIENT(transport=transport,
                                          base_url="http://t") as c:
                r = await c.get(f"{appmod.ONLINE_PREFIX}/pan-quark-FID1/seg"
                                f"{query}")
        return r, calls

    async def test_pan_seg_control_chars_are_400_zero_egress(self):
        """`\\r\\n` 注入曾 fail-open 成 206 并真的出网（DP 第一轮实测）。"""
        r, calls = await self._raw_seg("?u=" + _b64(
            "https://drive.quark.cn/a.ts\r\nX-Evil: 1"))
        self.assertEqual(r.status_code, 400,
                         f"控制字符是坏参数，必须 400 got={r.status_code}")
        self.assertEqual(calls, [], "拒之前不得有任何出站请求")

    async def test_pan_seg_status_code_trilemma(self):
        """400＝参数坏 / 403＝认得出但不许，别被"顺手统一"。"""
        cases = [
            ("", 400, "无 u"),
            ("?u=!!!notb64!!!", 400, "非 b64"),
            ("?u=" + _b64("ftp://drive.quark.cn/a.ts"), 400, "非 http(s)"),
            ("?u=" + _b64("http://drive.quark.cn/a.ts"), 403, "http 明文"),
        ]
        for qs, want, why in cases:
            with self.subTest(why=why):
                r, calls = await self._raw_seg(qs)
                self.assertEqual(r.status_code, want,
                                 f"{why} 应为 {want} got={r.status_code}")
                # Relay 头只打在成功中转（fallback）与清单失败（none）上；
                # 参数坏/不许的 4xx 不带 Relay，别在这加。
                self.assertEqual(calls, [], f"{why} 不得出网")

    async def test_web_m3u8_third_party_key_kept_and_provider_rewritten(self):
        """自检闸必须是"前后对比"，不是全文黑名单。

        清单里合法的第三方 `EXT-X-KEY` 若被当成"未改写干净"而 502，
        播放器侧表现为整个 HLS 档不可播——正是本次要修的反面。
        """
        self.manifest_text = (
            "#EXTM3U\n"
            "#EXT-X-KEY:METHOD=AES-128,"
            "URI=\"https://third-party.example/key.bin\"\n"
            "#EXTINF:6.000,\n"
            "https://drive.quark.cn/abs/seg_0.ts\n"
            "#EXT-X-ENDLIST\n"
        )
        mod = self._pan_mod("https://drive.quark.cn/m/master.m3u8", m3u8=True)
        r = await self._play(mod)
        self.assertEqual(r.status_code, 200,
                         f"第三方 KEY 不得触发自检闸 body={r.content[:120]}")
        body = r.text
        self.assertIn('URI="https://third-party.example/key.bin"', body,
                      "第三方 CDN 的 KEY 必须原样保留")
        # 逐个解码 u=：改写后的每一个目标都必须在 /seg 白名单内。
        # 只看 base64 串是假判据（永远绿），必须解码后判 host。
        import base64 as _b64mod
        hosts = []
        for m in re.finditer(r"[?&]u=([A-Za-z0-9_\-=%]+)", body):
            raw = urllib.parse.unquote(m.group(1))
            try:
                u = _b64mod.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
            except Exception:
                u = b""
            hosts.append(urllib.parse.urlsplit(u.decode("utf-8", "ignore")).hostname or "")
        self.assertTrue(hosts, f"清单里必须出现 /seg?u= 改写：{body}")
        _sufs = (".quark.cn", "drive.quark.cn", ".uc.cn",
                 ".aliyundrive.com", ".alipan.com")
        bad = [h for h in hosts if not h.endswith(_sufs)]
        self.assertEqual(bad, [],
                         f"/seg 目标越出白名单会 403（必死 URL）hosts={hosts}")
        self.assertIn("drive.quark.cn", hosts,
                      f"本 provider 分片必须被改写成 u=：hosts={hosts}")
        self.assertNotIn("drive.quark.cn", body,
                         f"本 provider 的 CDN 绝对地址不得留在正文：{body}")

    async def test_web_m3u8_relative_only_segments_all_wrapped(self):
        """全相对分片清单：改写后每一非注释行都必须指向 /seg?u=。

        这条断的是"该包的全包了"，比"没有 provider 绝对地址"更本质：
        全相对清单若漏改写，输出里只剩 `seg2.ts`，不含任何 CDN 绝对地址，
        只查"没残留 CDN"会假绿，而浏览器会把它解析到 /pan/play 上播不了。
        """
        self.manifest_text = (
            "#EXTM3U\n"
            "#EXT-X-TARGETDURATION:6\n"
            "#EXTINF:6.000,\n"
            "seg2.ts\n"
            "#EXTINF:6.000,\n"
            "./sub/seg3.ts\n"
            "#EXT-X-ENDLIST\n"
        )
        mod = self._pan_mod("https://drive.quark.cn/m/master.m3u8", m3u8=True)
        r = await self._play(mod)
        self.assertEqual(r.status_code, 200, r.content[:120])
        body = r.text
        self.assertNotIn("seg2.ts", body,
                         f"相对分片必须被包进 /seg：{body}")
        self.assertNotIn("./sub/seg3.ts", body, f"带目录的相对分片同样：{body}")
        stray = [ln for ln in body.splitlines()
                 if ln.strip() and not ln.lstrip().startswith("#")
                 and "/seg?u=" not in ln]
        self.assertEqual(stray, [], f"每个非注释行都必须是 /seg?u=：{body}")

    async def test_web_m3u8_stray_relative_line_is_502(self):
        """闸必须自己抓住"漏包的相对行"——否则改写失效只能靠人眼。"""
        self.manifest_text = (
            "#EXTM3U\n"
            "#EXTINF:6.000,\n"
            "seg2.ts\n"
            "#EXT-X-ENDLIST\n"
        )
        mod = self._pan_mod("https://drive.quark.cn/m/master.m3u8", m3u8=True)

        def _broken(text, base_url, mg):
            # 模拟改写失效：原样返回（含相对行）
            return text if text.endswith("\n") else text + "\n"

        with mock.patch.object(appmod, "_pan_m3u8_rewrite", _broken):
            r = await self._play(mod)
        self.assertEqual(r.status_code, 502,
                         f"漏包的相对行必须 502 got={r.status_code}")
        self.assertEqual(r.headers.get("X-Fnmedia-Relay-Reason"),
                         "hls_manifest_failed")
        self.assertEqual(self.relay_calls, [], "闸拦下后不得再出网中转")

    async def test_web_m3u8_foreign_host_wrapped_is_502_by_decode_gate(self):
        """第二层闸（decode-host）必须有自己的红，不能只靠 stray 兜。

        自然输入下改写只包本 provider，所以这层没有天然可达样本；把
        `_pan_m3u8_own_host` 打成恒真即可造出"包了 foreign host"的输出：
        该行**含** `/seg?u=`（stray 不会红），只有解码校验能拦住。
        """
        self.manifest_text = (
            "#EXTM3U\n"
            "#EXTINF:6.000,\n"
            "https://drive.uc.cn/foreign.ts\n"
            "#EXT-X-ENDLIST\n"
        )
        mod = self._pan_mod("https://drive.quark.cn/m/master.m3u8", m3u8=True)
        with mock.patch.object(appmod, "_pan_m3u8_own_host",
                               lambda h, k: True), \
                self.assertLogs("fnmedia", level="INFO") as logs:
            r = await self._play(mod)
        joined = "\n".join(logs.output)
        self.assertEqual(r.status_code, 502,
                         f"包了 foreign host 必须被解码闸拦 got={r.status_code}")
        self.assertIn("reason_detail=cdn_url_left", joined,
                      f"必须红在 decode 层（不是 stray）：{joined}")
        self.assertNotIn("seg_not_wrapped", joined,
                         f"这格不该由 stray 兜（那说明闸层次混了）：{joined}")
        self.assertEqual(self.relay_calls, [], "闸拦下后零中转")

    async def test_pan_seg_rejects_foreign_host_zero_egress(self):
        calls = []

        async def _boom(*a, **k):
            calls.append(a)
            raise AssertionError("白名单不命中时不得出网")

        r, _ = await self._seg("pan-quark-FID1",
                               "https://evil.example/x.ts", fetch=_boom)
        self.assertEqual(r.status_code, 403,
                         f"非夸克域必须 403 body={r.content[:80]}")
        self.assertEqual(calls, [], "403 之前不得有任何出站请求")

    async def test_pan_seg_rejects_userinfo_and_unknown_provider(self):
        cases = [
            ("pan-quark-FID1", "https://drive.quark.cn@evil.example/x.ts"),
            ("pan-foo-FID1", "https://drive.quark.cn/x.ts"),
            ("pan-quark-FID1", "https://drive.quark.cn:8443/x.ts"),
            ("pan-quark-FID1", "http://drive.quark.cn/x.ts"),
        ]
        for mg, url in cases:
            with self.subTest(mg=mg, url=url):
                r, _ = await self._seg(mg, url)
                self.assertEqual(r.status_code, 403,
                                 f"应拒绝 {url} got={r.status_code}")

    async def test_pan_seg_trailing_dot_host_is_allowed(self):
        r, fetched = await self._seg("pan-quark-FID1",
                                     "https://drive.quark.cn./x.ts")
        self.assertEqual(r.status_code, 206,
                         f"尾点 host 规范化后应放行 got={r.status_code}")
        self.assertEqual(fetched.get("headers", {}).get("Cookie"), "ck=1")

    async def test_non_pan_mg_seg_requires_signed_url(self):
        """非 pan- 分片必须带服务器签名；签名合法时仍走原路径、不加 Relay 头。"""
        with mock.patch.object(appmod, "_await_pending_chart",
                               new=mock.AsyncMock(return_value="")), \
                mock.patch.object(appmod, "_pick_episode",
                                  return_value=None):
            r_unsigned, fetched_unsigned = await self._seg(
                "mgXYZ", "https://cdn.example.com/x.ts")
            self.assertEqual(r_unsigned.status_code, 403,
                             "未签名的非 pan- 分片必须被拒")
            self.assertNotIn("url", fetched_unsigned,
                             "未签名请求不得回源")
            r, fetched = await self._seg("mgXYZ",
                                         "https://cdn.example.com/x.ts",
                                         signed=True)
        self.assertEqual(r.status_code, 206)
        self.assertIn("url", fetched)
        self.assertNotIn("X-Fnmedia-Relay", r.headers,
                         "非 pan- 前缀不得被加 Relay 头")


if __name__ == "__main__":
    unittest.main()