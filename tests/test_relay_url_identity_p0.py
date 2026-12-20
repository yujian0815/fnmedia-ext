#!/usr/bin/env python3
"""P0 回归：iOS relay 代际必须由 URL 身份派生（mint 与 play 构造性同 key）。

事故（2a 起、2a.2 部署后暴露）：墙线路卡的 relay 恒 410。
mint 期 `_ios_relay_url_identity` 用 `_relay_key(stream target)` 预留代际，
play 期 `_ensure_relay_job(_pick_episode(...))` 用 `_relay_key(标题级 target)` 取，
两 key 不同（media guid vs 文件夹 guid）→ pop 取空 → 随机新代际 → 410。
"""
import asyncio
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from unittest.mock import AsyncMock, patch
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
for _p in (_ROOT / "proxy", _ROOT / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import app as appmod  # noqa: E402
from test_ios_relay import _Proc, _request  # noqa: E402


class RelayUrlIdentityTests(unittest.TestCase):
    """身份只吃 URL query：mg + line + index + start + season。"""

    SHAPES = (
        # (说明, mint 期 URL 参数, play 期 query)
        ("搜索item-media", {"line": "custom_0a98083b36::红果短剧(Web容器)",
                            "index": 0, "start": 0},
         {"line": "custom_0a98083b36::红果短剧(Web容器)", "index": "0", "start": "0"}),
        ("墙卡owner::name", {"line": "builtin-pansou::🎞️网盘高清(PanSou)",
                            "index": 3, "start": 41},
         {"line": "builtin-pansou::🎞️网盘高清(PanSou)", "index": "3", "start": "41"}),
        ("小雅builtin", {"line": "builtin-xiaoya", "index": 0, "start": 0,
                       "season": 2},
         {"line": "builtin-xiaoya", "index": "0", "start": "0", "season": "2"}),
    )

    def _identity(self, mg, params):
        return appmod._relay_url_identity(
            mg, params.get("line", ""), params.get("index", 0),
            params.get("start", 0), params.get("season", 0))

    def test_mint_and_play_identity_are_constructively_equal(self):
        for name, mint_params, play_query in self.SHAPES:
            with self.subTest(shape=name):
                mg = "4d9bfd4c92313a7591d4c2d90fa137f8"
                self.assertEqual(self._identity(mg, mint_params),
                                 self._identity(mg, play_query),
                                 f"{name}: mint 与 play 的 URL 身份必须相同")

    def test_identity_ignores_resolved_online_guid(self):
        """两个 target 的 online_guid 不同（media guid vs 文件夹 guid），mint 预留的键必须相同。

        事故形态：mint 期按 `_relay_key(解析出的 target)` 预留，play 期按另一个 target 取值。
        本用例穿过 `_ios_relay_url_identity` 的预留分支，断言预留键只由 URL 身份决定。
        """
        mg = "5da5c2d19afb235a9e8dcd607480f827"
        line = "custom_0a98083b36::红果短剧(Web容器)"
        ident = self._identity(mg, {"line": line, "index": 0, "start": 0})
        mint_target = {"online_guid": "5da5c2d19afb235a9e8dcd607480f827",
                       "line": line, "index": 0, "start": 0}
        play_target = {"online_guid": "4d9bfd4c92313a7591d4c2d90fa137f8",
                       "line": line, "index": 0}
        self.assertNotEqual(appmod._relay_key(mint_target),
                            appmod._relay_key(play_target),
                            "前提：两套 target 的 _relay_key 本来不同（事故根因）")
        for name, target in (("mint", mint_target), ("play", play_target)):
            appmod._RELAY_RESERVED_GENERATION.clear()
            with patch.object(appmod, "_ios_relay_job_for",
                              return_value=({}, 0, appmod._relay_key(target))):
                appmod._ios_relay_url_identity(
                    target, None, identity_of=lambda r: ident)
            self.assertIn(ident, appmod._RELAY_RESERVED_GENERATION,
                          f"{name}: 预留键必须是 URL 身份，而不是解析出的 online_guid")
        appmod._RELAY_RESERVED_GENERATION.clear()
        other = self._identity("4d9bfd4c92313a7591d4c2d90fa137f8",
                               {"line": line, "index": 0, "start": 0})
        self.assertNotEqual(ident, other, "身份必须吃 mg，不能是常量")

    def test_reserve_then_consume_leaves_no_residue(self):
        gid = self._identity("mg", {"line": "builtin-xiaoya", "index": 0,
                                    "start": 0})
        appmod._RELAY_RESERVED_GENERATION.pop(gid, None)
        gen = appmod._relay_reserve_generation(gid)
        self.assertEqual(gen, appmod._relay_reserve_generation(gid),
                         "同一 URL 重复预留必须幂等")
        self.assertIn(gid, appmod._RELAY_RESERVED_GENERATION)
        consumed = appmod._RELAY_RESERVED_GENERATION.pop(gid, None)
        self.assertEqual(consumed, gen, "播放期取到的代际必须与 mint 预留一致")
        self.assertNotIn(gid, appmod._RELAY_RESERVED_GENERATION,
                         "消费后不得残留（键泄漏）")

    def test_mint_reserves_url_identity_with_legacy_alias(self):
        mg = "4d9bfd4c92313a7591d4c2d90fa137f8"
        params = {"line": "custom_0a98083b36::红果短剧(Web容器)", "index": 0,
                  "start": 0}
        target = {"online_guid": "5da5c2d19afb235a9e8dcd607480f827",
                  "line": params["line"], "index": 0}
        for k in (appmod._relay_key(target), self._identity(mg, params)):
            appmod._RELAY_RESERVED_GENERATION.pop(k, None)
        appmod._ios_relay_url_identity(
            target, None, identity_of=lambda r: self._identity(mg, params))
        gid = self._identity(mg, params)
        self.assertIn(gid, appmod._RELAY_RESERVED_GENERATION,
                      "mint 期必须按 URL 身份预留")
        self.assertEqual(appmod._RELAY_RESERVED_GENERATION.get(appmod._relay_key(target)),
                         appmod._RELAY_RESERVED_GENERATION.get(gid),
                         "旧 _relay_key 只作同值别名，供进程内预热复用")

    def test_source_contract(self):
        src = Path(appmod.__file__).read_text(encoding="utf-8")
        fn = src[src.index("def _relay_url_identity("):
                 src.index("def _ios_relay_url_identity(")]
        self.assertIn("hashlib.md5", fn)
        for key in ('"start:%d"', '"season:%d"'):
            self.assertIn(key, fn, f"身份必须包含 {key}")
        self.assertEqual(src.count("identity_of=lambda r: _relay_url_identity("), 3,
                         "三处 mint（media_range/play_link/play_play）都必须走 URL 身份")
        start = src.index("async def ios_relay(mg")
        relay_route = src[start:src.index("async def ", start + 10)]
        self.assertIn("relay_gid = _relay_url_identity(", relay_route)
        self.assertIn("_relay_gid=relay_gid", relay_route)
        ensure = src[src.index("async def _ensure_relay_job("):
                     src.index("async def ", src.index("async def _ensure_relay_job(") + 10)]
        self.assertIn('generation_identity = str(target.get("_relay_gid") or "")', ensure)
        self.assertIn("_RELAY_RESERVED_GENERATION.pop(generation_identity, None)", ensure)




class RelayGenerationPlumbingTests(unittest.IsolatedAsyncioTestCase):
    """代际账本的"预留→消费"链路：play 路由按 query 派生，job 存在时不再预留。"""

    def setUp(self):
        appmod._RELAY_JOBS.clear()
        appmod._RELAY_RESERVED_GENERATION.clear()

    def tearDown(self):
        appmod._RELAY_JOBS.clear()
        appmod._RELAY_RESERVED_GENERATION.clear()

    async def test_play_route_derives_identity_from_query_only(self):
        mg = "4d9bfd4c92313a7591d4c2d90fa137f8"
        query = urllib.parse.urlencode({
            "line": "custom_0a98083b36::红果短剧(Web容器)", "index": 0,
            "start": 0}).encode()
        request = _request(query)
        seen = {}

        async def fake_ensure(target, req=None):
            seen["gid"] = target.get("_relay_gid")
            raise RuntimeError("stop-after-identity")

        target = {"url": "https://cdn.test/x.m3u8",
                  "line": "custom_0a98083b36::红果短剧(Web容器)", "index": 0}
        with patch.object(appmod, "_pick_episode", return_value=target), \
                patch.object(appmod, "_ensure_relay_job", new=fake_ensure):
            resp = await appmod.ios_relay(mg, request)
        self.assertEqual(resp.status_code, 502)  # 我们用异常在取证点停住
        expected = appmod._relay_url_identity(
            mg, "custom_0a98083b36::红果短剧(Web容器)", 0, 0, None)
        self.assertEqual(seen["gid"], expected,
                         "play 路由必须只用 query 参数派生代际身份")

    async def test_reservation_is_consumed_by_gid_without_leak(self):
        target = {"url": "https://cdn.test/x.m3u8", "online_guid": "media-guid",
                  "line": "builtin-xiaoya", "index": 0, "duration": 0}
        gid = appmod._relay_url_identity("mg", "builtin-xiaoya", 0, 0, None)
        gen = appmod._relay_reserve_generation(gid, alias_key=appmod._relay_key(target))
        target = dict(target, _relay_gid=gid)
        proc = _Proc()
        with patch.object(appmod.asyncio, "create_subprocess_exec",
                          new=AsyncMock(return_value=proc)), \
                patch.object(appmod, "_relay_index_worker", new=AsyncMock()), \
                patch.object(appmod, "_relay_probe_meta", new=AsyncMock()):
            job = await appmod._ensure_relay_job(target)
        self.assertEqual(job["generation"], gen,
                         "job 必须消费 mint 期按 URL 身份预留的代际")
        self.assertEqual(appmod._RELAY_RESERVED_GENERATION, {},
                         "消费后该 identity 与别名键都不得残留")

    async def test_existing_job_generation_is_reused_not_re_reserved(self):
        target = {"url": "https://cdn.test/x.m3u8", "online_guid": "media-guid",
                  "line": "builtin-xiaoya", "index": 0, "duration": 0}
        key = appmod._relay_key(dict(target, _relay_start=0))
        appmod._RELAY_JOBS[key] = {"generation": "g1", "key": key,
                                   "start": 0, "proc": _Proc(returncode=0)}
        gid = appmod._relay_url_identity("mg", "builtin-xiaoya", 0, 0, None)
        got = appmod._ios_relay_url_identity(
            target, None, identity_of=lambda r: gid)
        self.assertEqual(got[1], "g1", "job 已存在时必须复用其 generation")
        self.assertNotIn(gid, appmod._RELAY_RESERVED_GENERATION,
                         "不得为已存在的 job 新增预留（同一链接重进会 410）")


class RelayGenerationIdentityLedgerTests(unittest.IsolatedAsyncioTestCase):
    """代际复用/旋转 + 身份账本有界 + stderr 证据可靠（本轮 P0 追加四条）。

    契约：mint 与 play 的 `_relay_key` 不同（resume 来源不同），但同一 URL 身份
    必须命中同一个在跑 job 的代际；`_relay_drop` 之后必须旋转（旧 fncache 偏移
    不得落到新资源）；身份账本必须随 job 消失（drop/sweep/quota 三处）且有硬上限
    4096（插入序淘汰）；502 之前必须等 stderr drain 收尾，否则证据恒为空串。
    """

    LINE = "custom_0a98083b36::红果短剧(Web容器)"
    MG = "5da5c2d19afb235a9e8dcd607480f827"

    def setUp(self):
        appmod._RELAY_JOBS.clear()
        appmod._RELAY_RESERVED_GENERATION.clear()
        getattr(appmod, "_RELAY_JOB_IDENTITY", {}).clear()
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        appmod._RELAY_JOBS.clear()
        appmod._RELAY_RESERVED_GENERATION.clear()
        getattr(appmod, "_RELAY_JOB_IDENTITY", {}).clear()
        self.tmp.cleanup()

    def _target(self) -> dict:
        return {"url": "https://cdn.test/x.m3u8", "online_guid": self.MG,
                "line": self.LINE, "index": 0, "start": 0, "duration": 0}

    def _identity(self, start: int = 0) -> str:
        return appmod._relay_url_identity(self.MG, self.LINE, 0, start, None)

    def _mkjob(self, key: str, *, path: str, generation: str = "GEN-X",
               proc=None) -> dict:
        job = {"generation": generation, "key": key, "start": 0, "active": 0,
               "ts": time.time(), "delivered": 0, "has_media": None,
               "proc": proc if proc is not None else _Proc(returncode=0),
               "path": path}
        appmod._RELAY_JOBS[key] = job
        return job

    async def test_play_side_reuses_minted_job_by_url_identity(self):
        """同一 URL 的 play 请求必须复用 mint 期已建的 job，不得另起进程。

        事故形态（线上 410、2–3ms 即返回）：mint 用 resume=0 的 key 建 job 得到 g1；
        play 的 key 由 URL 的 `start` 派生 → 查不到 job → 另起一个 job 并现取随机号
        → 与 URL 里的 g1 不等 → 410。契约只能落在"按 URL 身份命中同一个 job"上，
        不能钉死某张内部表（预留表与身份→key 账本都能满足行为，钉表会把实现锁死）。
        """
        target = self._target()
        identity = self._identity()
        key = appmod._relay_key(dict(target, _relay_start=0))
        self._mkjob(key, path=os.path.join(self.tmp.name, "mint.mkv"),
                    generation="g1")
        _, generation = appmod._ios_relay_url_identity(
            target, None, identity_of=lambda r: identity)
        self.assertEqual(generation, "g1", "mint 期应直接复用已有 job 的代际")
        spawned = []

        async def _fake_exec(*args, **kwargs):
            spawned.append(args)
            raise AssertionError("play 侧不得为同一 URL 另起 ffmpeg（会得到新代际 → 410）")

        play_target = dict(target, _relay_start=10, _relay_gid=identity)
        with patch.object(appmod.asyncio, "create_subprocess_exec", _fake_exec):
            try:
                await appmod._ensure_relay_job(play_target)
            except appmod._RelayManualPending:
                pass
        self.assertEqual(spawned, [],
                         "play 侧必须按 URL 身份复用 mint 期 job；另起进程＝用户看到 410")

    def test_mint_reuses_inflight_job_generation_for_same_url_identity(self):
        self.assertTrue(
            hasattr(appmod, "_RELAY_JOB_IDENTITY"),
            "必须维护 URL 身份→在跑 job 的账本：mint 与 play 的 resume 来源不同，"
            "只按 _relay_key 查表会把在跑 job 误判为不存在，另发新号 → 410")
        identity = self._identity()
        key = "play-resume-derived-key"
        path = os.path.join(self.tmp.name, "inflight.mkv")
        with open(path, "wb") as f:
            f.write(b"x")
        self._mkjob(key, path=path, generation="GEN-INFLIGHT",
                    proc=_Proc(returncode=None))
        appmod._RELAY_JOB_IDENTITY[identity] = key
        with patch.object(appmod, "_ios_relay_job_for",
                          return_value=({}, 0, "mint-resume-derived-key")):
            _, generation = appmod._ios_relay_url_identity(
                self._target(), None, identity_of=lambda r: identity)
        self.assertEqual(generation, "GEN-INFLIGHT",
                         "同一 URL 身份必须复用正在跑的 job 代际，不能另发新号")
        self.assertNotIn(identity, appmod._RELAY_RESERVED_GENERATION,
                         "复用在跑 job 时不得再预留（预留被消费后旧链接仍 410）")

    def test_generation_rotates_after_job_drop(self):
        self.assertTrue(hasattr(appmod, "_RELAY_JOB_IDENTITY"),
                        "必须有 URL 身份→job 账本")
        identity = self._identity()
        key = "rotate-key"
        path = os.path.join(self.tmp.name, "rotate.mkv")
        with open(path, "wb") as f:
            f.write(b"x")
        self._mkjob(key, path=path, generation="GEN-OLD")
        appmod._RELAY_JOB_IDENTITY[identity] = key
        appmod._relay_drop(key)
        self.assertNotIn(identity, appmod._RELAY_JOB_IDENTITY,
                         "job 被丢弃后必须清掉指向它的身份，否则旧代际会被复用")
        with patch.object(appmod, "_ios_relay_job_for",
                          return_value=({}, 0, key)):
            _, generation = appmod._ios_relay_url_identity(
                self._target(), None, identity_of=lambda r: identity)
        self.assertNotEqual(generation, "GEN-OLD",
                            "重建必须旋转代际，否则旧 fncache 偏移会读到新资源")
        self.assertEqual(appmod._RELAY_RESERVED_GENERATION.get(identity),
                         generation)

    async def test_stderr_evidence_is_bounded_and_ready_before_502(self):
        self.assertTrue(
            hasattr(appmod, "_relay_drain_stderr_fd"),
            "502 的 stderr 证据必须由生产 drainer（自有 fd 管道）收集；"
            "只测一个生产不调用的兼容函数等于没测")
        limit = appmod._RELAY_STDERR_TAIL
        self.assertGreaterEqual(limit, 64)
        self.assertLessEqual(limit, 4096, "尾部缓冲必须有界（不超过 4KB）")

        read_fd, write_fd = os.pipe()
        writer_errors: list = []

        def _write_all() -> None:
            try:
                for chunk in (b"HEAD-MARKER" + b"A" * 5000,
                              b"-TAIL-MARKER" + b"Z" * 100):
                    view = memoryview(chunk)
                    while view:
                        view = view[os.write(write_fd, view):]
            except BaseException as exc:  # pragma: no cover - 失败时透传
                writer_errors.append(exc)
            finally:
                os.close(write_fd)

        # Windows 管道缓冲区约 4KB，必须在后台线程写入并与 drain 并发消费，
        # 否则同步写 5KB+ 会永久阻塞在 os.write。
        writer = threading.Thread(target=_write_all, daemon=True)
        writer.start()
        drained: dict = {}
        try:
            await appmod._relay_drain_stderr_fd(read_fd, drained)
        finally:
            writer.join(timeout=5)
        self.assertFalse(writer.is_alive(), "drain 超时：stderr 写入线程未结束")
        self.assertEqual(writer_errors, [], f"stderr 写入失败：{writer_errors}")
        kept = drained["stderr_tail"]
        tail = b"-TAIL-MARKER" + b"Z" * 100
        self.assertIsInstance(kept, bytes)
        self.assertLessEqual(len(kept), limit, "只允许保留末 %d 字节" % limit)
        self.assertTrue(kept.endswith(tail[-min(len(tail), limit):]),
                        "必须保留最后的 stderr 片段（rc 以外的原始错误只在这里）")
        self.assertNotIn(b"HEAD-MARKER", kept, "超限部分必须丢弃，不能无界增长")

        # 502 之前必须等 drain 收尾：进程刚退出时立刻读只会拿到空串。
        path = os.path.join(self.tmp.name, "fail.mkv")
        with open(path, "wb") as f:
            f.write(b"")
        job = {"proc": _Proc(returncode=1), "path": path, "ts": time.time(),
               "duration": 0, "size_est": 0, "active": 0, "stderr_tail": b""}

        async def _late_tail():
            await asyncio.sleep(0.3)
            job["stderr_tail"] = b"FFMPEG-ERR-MARKER: invalid data"

        task = asyncio.create_task(_late_tail())
        job["stderr_task"] = task
        request = _request()
        request.scope["headers"].append((b"range", b"bytes=0-1"))
        try:
            with patch.object(appmod, "_pick_episode",
                              return_value=self._target()), \
                    patch.object(appmod, "_ensure_relay_job",
                                 new=AsyncMock(return_value=job)):
                response = await appmod.ios_relay("mg", request)
            self.assertEqual(response.status_code, 502)
            self.assertIn(b"FFMPEG-ERR-MARKER", job["stderr_tail"],
                          "502 分支必须先等 stderr drain 收尾再读证据，否则部署一轮仍看不到原因")
            self.assertNotIn(b"FFMPEG-ERR-MARKER", response.body,
                             "stderr 原文绝不能进响应体")

            # drain 自身异常时也必须 502：把异常抛成 500 等于又一次"部署了看不到原因"。
            async def _boom():
                raise RuntimeError("drain exploded")

            boom_job = {"proc": _Proc(returncode=1), "path": path,
                        "ts": time.time(), "duration": 0, "size_est": 0,
                        "active": 0, "stderr_tail": b""}
            boom_task = asyncio.create_task(_boom())
            boom_job["stderr_task"] = boom_task
            request2 = _request()
            request2.scope["headers"].append((b"range", b"bytes=0-1"))
            try:
                with patch.object(appmod, "_pick_episode",
                                  return_value=self._target()), \
                        patch.object(appmod, "_ensure_relay_job",
                                     new=AsyncMock(return_value=boom_job)):
                    response2 = await appmod.ios_relay("mg", request2)
                self.assertEqual(response2.status_code, 502,
                                 "stderr drain 自身异常时不得把 500 抛给客户端")
            finally:
                if not boom_task.done():
                    boom_task.cancel()
                elif not boom_task.cancelled():
                    boom_task.exception()
        finally:
            if not task.done():
                task.cancel()

    async def test_identity_is_cleared_by_sweep_and_quota(self):
        self.assertTrue(
            hasattr(appmod, "_relay_unbind_key"),
            "身份账本必须随 job 消失：drop/sweep/quota 三条淘汰路径都要清，"
            "只清 drop 会让 sweep 掉的身份长期指向已删 job")
        source = Path(appmod.__file__).read_text(encoding="utf-8")
        self.assertGreaterEqual(
            source.count("_relay_unbind_key("), 4,
            "除定义外 _relay_drop / _relay_sweep_orphans / _relay_enforce_quota "
            "三条路径都必须调用")

        sweep_dir = os.path.join(self.tmp.name, "sweep")
        os.makedirs(sweep_dir)
        orphan = os.path.join(sweep_dir, "orphan.mkv")
        with open(orphan, "wb") as f:
            f.write(b"x" * 8)
        os.utime(orphan, (time.time() - 1000, time.time() - 1000))
        sweep_key = "sweep-key"
        self._mkjob(sweep_key, path=orphan, generation="GEN-SWEEP")
        appmod._RELAY_JOB_IDENTITY["url:sweep"] = sweep_key
        swept = appmod._relay_sweep_orphans(sweep_dir, keep=set())
        self.assertEqual(swept["files"], 1, "宽限外的孤儿必须被清扫")
        self.assertNotIn("url:sweep", appmod._RELAY_JOB_IDENTITY,
                         "sweep 删掉 job 后身份账本必须同步清除")
        self.assertNotIn(sweep_key, appmod._RELAY_JOBS)

        quota_dir = os.path.join(self.tmp.name, "quota")
        os.makedirs(quota_dir)
        for i in range(2):
            path = os.path.join(quota_dir, "q%d.mkv" % i)
            with open(path, "wb") as f:
                f.write(b"y" * 64)
            os.utime(path, (time.time() - 100 + i, time.time() - 100 + i))
            key = "quota-key-%d" % i
            self._mkjob(key, path=path, generation="GEN-Q%d" % i)
            appmod._RELAY_JOB_IDENTITY["url:q%d" % i] = key
        with patch.dict(os.environ, {"FNM_RELAY_MAX_BYTES": "8"}):
            evicted = appmod._relay_enforce_quota(quota_dir, keep=set())
        self.assertGreaterEqual(evicted["files"], 1, "超水位必须按 LRU 淘汰")
        for i in range(evicted["files"]):
            self.assertNotIn("url:q%d" % i, appmod._RELAY_JOB_IDENTITY,
                             "capacity 淘汰后身份账本必须同步清除")

    def test_identity_table_is_bounded(self):
        self.assertTrue(hasattr(appmod, "_relay_bind_identity"),
                        "身份表必须有硬上限，不能随 URL 无限增长（进程常驻内存）")
        self.assertEqual(appmod._RELAY_IDENTITY_MAX, 4096)
        source = Path(appmod.__file__).read_text(encoding="utf-8")
        self.assertGreaterEqual(source.count("_relay_bind_identity("), 2,
                                "定义之外，job 创建路径必须走同一个绑定函数")
        for i in range(4097):
            appmod._relay_bind_identity("url:%d" % i, "k%d" % i)
        ledger = appmod._RELAY_JOB_IDENTITY
        self.assertEqual(len(ledger), appmod._RELAY_IDENTITY_MAX)
        self.assertNotIn("url:0", ledger, "超出上限必须按插入序淘汰最旧的")
        self.assertIn("url:4096", ledger)


if __name__ == "__main__":
    unittest.main()
