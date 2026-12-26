"""2c-D：上游失败导致 job 死亡的代际不得被误报 410。

契约（下一批落地，本文件是 RED 基线）：
- 记墓碑：job 死亡（`_relay_drop`/`_mark` 同点）时记 identity → {generation, reason, at}，
  有界（插入序淘汰）且不无限增长。
- 路由：play 的 `g` == 该死代际 → **502**，body 带 reason 与 stderr 摘要（≤400B），
  头带 `x-fnmedia-relay-dead: 1`；`g` 与墓碑不同 → 仍 **410**（换代契约不许破）。
"""
import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(os.environ.get("FNM_REPO_ROOT") or Path(__file__).resolve().parents[1])
for p in (ROOT / "proxy", ROOT / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import app as appmod  # noqa: E402
from starlette.requests import Request  # noqa: E402

DEAD_GEN = "deadbeefdeadbeef"
LIVE_GEN = "0011223344556677"


def _request(query: bytes) -> Request:
    return Request({"type": "http", "method": "GET", "path": "/relay",
                    "query_string": query, "headers": [(b"user-agent", b"iPhone")]})


def _target(tmp: str) -> dict:
    return {"url": "http://127.0.0.1:1/x.m3u8", "line": "custom_qa::m3u8",
            "index": 0, "_relay_start": 0, "_relay_gid": "url:qa",
            "path": os.path.join(tmp, LIVE_GEN + ".mkv")}


class RelayDeadTombstoneTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fnm-dead-")
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        # 墓碑表是**有状态**对象，且有界那格会插 513 条；不隔离的话上一格留下的
        # 墓碑会让 rotation 守卫格看到"命中墓碑 → 502"，把它变成跨用例污染型 flake。
        tables = [
            ("_RELAY_JOBS", appmod._RELAY_JOBS),
            ("_RELAY_RESERVED_GENERATION", appmod._RELAY_RESERVED_GENERATION),
            ("_RELAY_JOB_IDENTITY", appmod._RELAY_JOB_IDENTITY),
        ]
        dead = getattr(appmod, "_RELAY_DEAD_GENERATIONS", None)
        if isinstance(dead, dict):
            tables.append(("_RELAY_DEAD_GENERATIONS", dead))
            dead.clear()
        self._saved = {k: dict(v) for k, v in tables}
        self.addCleanup(self._restore)

    def _restore(self):
        for name, snap in self._saved.items():
            table = getattr(appmod, name)
            table.clear()
            table.update(snap)

    def _job(self, generation: str, *, error: str = "", reason: str = "") -> dict:
        path = os.path.join(self.tmp, generation + ".mkv")
        with open(path, "wb") as fh:
            fh.write(b"\x00" * 64)
        job = {"key": "k-" + generation, "path": path, "generation": generation,
               "proc": type("P", (), {"returncode": 1, "kill": lambda s: None})(),
               "ts": 1.0, "start": 0, "index_lock": __import__("threading").Lock()}
        if error:
            job["error"] = error
            job["reason"] = reason
        return job

    def test_dead_generation_returns_502_with_reason_and_header(self):
        """job 死于上游 5XX 后，同 URL（g=死代际）必须 502，不许 410。"""
        self.assertTrue(hasattr(appmod, "_RELAY_DEAD_GENERATIONS"),
                        "缺少墓碑表 _RELAY_DEAD_GENERATIONS：job 死亡时无处记账")
        appmod._RELAY_DEAD_GENERATIONS["url:qa"] = {
            "generation": DEAD_GEN, "reason": "ffmpeg rc=8: Server returned 5XX",
            "stderr_tail": "Error opening input: Server returned 5XX Server Error reply",
            "at": 1.0}
        job = self._job(LIVE_GEN)
        req = _request(b"line=custom_qa%3A%3Am3u8&index=0&start=0&g=" + DEAD_GEN.encode())
        with patch.object(appmod, "_pick_episode", return_value=_target(self.tmp)), \
                patch.object(appmod, "_ensure_relay_job",
                             new=__import__("unittest.mock", fromlist=["AsyncMock"]).AsyncMock(return_value=job)):
            resp = asyncio.run(appmod.ios_relay("mg-qa", req))
        body = resp.body.decode("utf-8", "replace")
        self.assertEqual(getattr(resp, "status_code", None), 502,
                         "死代际必须 502（外部失败），实际 %r body=%r" % (getattr(resp, "status_code", None), body[:120]))
        self.assertEqual(resp.headers.get("x-fnmedia-relay-dead"), "1",
                         "502 必须带 x-fnmedia-relay-dead: 1 便于客户端区分")
        self.assertIn("5XX", body, "502 body 必须带原因摘要")
        self.assertLessEqual(len(body), 600, "body 只放摘要，不得回灌全量 stderr")

    def test_dead_job_marked_failed_still_502(self):
        """`error="failed"` 的 job（进程失败但还在表里）同样不得 410。"""
        self.assertTrue(hasattr(appmod, "_RELAY_DEAD_GENERATIONS"),
                        "缺少墓碑表 _RELAY_DEAD_GENERATIONS")
        appmod._RELAY_DEAD_GENERATIONS["url:qa"] = {
            "generation": DEAD_GEN, "reason": "ffmpeg failed", "stderr_tail": "", "at": 1.0}
        job = self._job(LIVE_GEN, error="failed", reason="ffmpeg failed")
        req = _request(b"line=custom_qa%3A%3Am3u8&index=0&start=0&g=" + DEAD_GEN.encode())
        with patch.object(appmod, "_pick_episode", return_value=_target(self.tmp)), \
                patch.object(appmod, "_ensure_relay_job",
                             new=__import__("unittest.mock", fromlist=["AsyncMock"]).AsyncMock(return_value=job)):
            resp = asyncio.run(appmod.ios_relay("mg-qa", req))
        self.assertEqual(getattr(resp, "status_code", None), 502,
                         "job 已 failed 时同 URL 必须 502，实际 %r" % (getattr(resp, "status_code", None),))

    def test_rotation_contract_still_410(self):
        """反向守卫：真换代（无墓碑命中）后旧 URL 必须仍 410。"""
        job = self._job(LIVE_GEN)
        req = _request(b"line=custom_qa%3A%3Am3u8&index=0&start=0&g=" + DEAD_GEN.encode())
        with patch.object(appmod, "_pick_episode", return_value=_target(self.tmp)), \
                patch.object(appmod, "_ensure_relay_job",
                             new=__import__("unittest.mock", fromlist=["AsyncMock"]).AsyncMock(return_value=job)):
            resp = asyncio.run(appmod.ios_relay("mg-qa", req))
        self.assertEqual(getattr(resp, "status_code", None), 410,
                         "换代契约：无墓碑命中的旧代际仍必须 410，实际 %r" % (getattr(resp, "status_code", None),))


    # ---- 架构 11:27 追加两格：覆盖语义 + 有界淘汰 ----

    def _bound_drop(self, identity: str, key: str, generation: str) -> None:
        """按产品入口 `_relay_drop` 制造一次"job 死亡"，顺带应记墓碑。

        两条实现约束（架构 11:55 追加）在这里被钉住：
        1) **顺序**：先写墓碑、再解绑身份。反过来的话，解绑与记墓碑之间的 play
           请求会看不到墓碑，又落回"随机新代际 → 410"。这里在 `_relay_unbind_key`
           被调用的瞬间检查墓碑是否已存在。
        2) **键同源**：墓碑的 identity 必须是 `_relay_url_identity(...)` 的产物
           （`url:<md5>`），不许用 `_relay_key` 的 legacy 别名键。
        """
        job = self._job(generation)
        job["key"] = key
        appmod._RELAY_JOBS[key] = job
        appmod._RELAY_JOB_IDENTITY[identity] = key
        seen = {}
        orig_unbind = appmod._relay_unbind_key

        def _probe(bound_key):
            table = getattr(appmod, "_RELAY_DEAD_GENERATIONS", None) or {}
            seen["at_unbind"] = identity in table
            return orig_unbind(bound_key)

        with patch.object(appmod, "_relay_unbind_key", side_effect=_probe):
            appmod._relay_drop(key)
        self.assertTrue(seen.get("at_unbind"),
                        "顺序错误：解绑身份时墓碑尚未写入（必须先记墓碑、再解绑）")
        table = getattr(appmod, "_RELAY_DEAD_GENERATIONS", None) or {}
        self.assertIn(identity, table,
                      "墓碑必须按 URL 身份（url:<md5>）记账，实际 keys=%r" % (list(table)[:3],))

    def test_dead_tombstone_overwritten_by_newer_death(self):
        """同一 identity 后到的死代际必须覆盖先前条目：旧 g 不再命中墓碑。"""
        self.assertTrue(hasattr(appmod, "_RELAY_DEAD_GENERATIONS"),
                        "缺少墓碑表 _RELAY_DEAD_GENERATIONS")
        self._bound_drop("url:qa", "k-old", "oldgen0000000001")
        # 写入侧日志必须与重放命中侧同构（ident= 前 16 位），可脱离单测对账。
        ident = "url:" + "a" * 32
        with self.assertLogs("fnmedia", level="INFO") as captured:
            self._bound_drop(ident, "k-log", "genlog0000000001")
        rec = [ln for ln in captured.output
               if "iOS relay dead generation recorded" in ln]
        self.assertTrue(rec, "写墓碑成功必须打 recorded 行")
        self.assertIn("ident=" + ident[:16], rec[-1])
        self.assertNotIn(ident, rec[-1], "ident 只打前 16 位，与重放侧日志同构")
        self.assertIn("generation=genlog0000000001", rec[-1])
        self.assertIn("reason=remux_failed", rec[-1])
        self._bound_drop("url:qa", "k-new", "newgen0000000002")
        entry = appmod._RELAY_DEAD_GENERATIONS.get("url:qa") or {}
        self.assertEqual(entry.get("generation"), "newgen0000000002",
                         "同一 identity 必须被后到的死代际覆盖，实际 %r" % (entry.get("generation"),))
        # 旧 g 不再命中 → rotation 契约照旧 410
        live = self._job(LIVE_GEN)
        req_old = _request(b"line=custom_qa%3A%3Am3u8&index=0&start=0&g=oldgen0000000001")
        with patch.object(appmod, "_pick_episode", return_value=_target(self.tmp)), \
                patch.object(appmod, "_ensure_relay_job",
                             new=__import__("unittest.mock", fromlist=["AsyncMock"]).AsyncMock(return_value=live)):
            resp = asyncio.run(appmod.ios_relay("mg-qa", req_old))
        self.assertEqual(getattr(resp, "status_code", None), 410,
                         "旧死代已被覆盖，旧 g 必须回到 410，实际 %r" % (getattr(resp, "status_code", None),))

    def test_dead_tombstone_bounded_and_evicts_oldest(self):
        """墓碑有界：上限 512 条、插入序淘汰最旧。"""
        self.assertTrue(hasattr(appmod, "_RELAY_DEAD_GENERATIONS"),
                        "缺少墓碑表 _RELAY_DEAD_GENERATIONS")
        table = appmod._RELAY_DEAD_GENERATIONS
        table.clear()
        for i in range(513):
            # 真身份：用产品的 `_relay_url_identity` 算，别手搓 "url:qaNNN"，
            # 否则实现即使按 legacy key 记账也能过（失去证伪力）。
            ident = appmod._relay_url_identity(
                "mg-qa", "line%03d::m3u8" % i, i, 0)
            self._bound_drop(ident, "k-b%03d" % i, "gen%022d" % i)
        # 上限与 TTL 必须是模块级单源常量（写墓碑与查墓碑共用一份），
        # 否则调一处就语义分裂：一处 512、另一处别的数字，边界就没人说得清。
        self.assertEqual(getattr(appmod, "_RELAY_DEAD_TOMB_MAX", None), 512,
                         "缺少模块级单源常量 _RELAY_DEAD_TOMB_MAX = 512")
        self.assertEqual(getattr(appmod, "_RELAY_DEAD_TOMB_TTL", None), 600.0,
                         "缺少模块级单源常量 _RELAY_DEAD_TOMB_TTL = 600.0")
        self.assertLessEqual(len(table), appmod._RELAY_DEAD_TOMB_MAX,
                             "墓碑必须有界（%d），实际 %d 条"
                             % (appmod._RELAY_DEAD_TOMB_MAX, len(table)))
        first = appmod._relay_url_identity("mg-qa", "line000::m3u8", 0, 0)
        last = appmod._relay_url_identity("mg-qa", "line512::m3u8", 512, 0)
        self.assertNotIn(first, table, "插入序淘汰：最旧的一条必须被挤掉")
        self.assertIn(last, table, "最新一条必须保留")


    # ---- 第 6 格（架构 12:33 追加）：真实失败路径必须走到 drop/墓碑 ----
    #
    # 前 5 格都是"先把 job 标成 error 再 drop"或"直接塞墓碑"，验证的是 drop 会写墓碑、
    # 路由会读墓碑；它们**没有**覆盖"这次真实失败会不会走到 drop"。生产现场因此漏了
    # `app.py` 502 分支只返回、不标 error 也不 drop 的洞：墓碑从没被写，第二次请求
    # 便是新 job + 新代际 + 旧 g → 410。这一格走真实 `ios_relay` 请求，不预置 error。

    def _ffmpeg_dead_job(self, generation: str, key: str) -> dict:
        import threading
        path = os.path.join(self.tmp, key + ".mkv")
        with open(path, "wb") as fh:
            fh.write(b"")
        return {"key": key, "path": path, "generation": generation,
                "proc": type("P", (), {"returncode": 8, "kill": lambda s: None})(),
                "ts": 1.0, "start": 0, "index_lock": threading.Lock(),
                "stderr_tail": b"[in#0 @ 0x1] Error opening input: Server returned 5XX Server Error reply",
                "size_est": 0, "cues": [], "delivered": 0, "active": 0,
                "has_media": None, "media_end": 0.0, "timeline_start": 0.0,
                "index_scan": 0, "index_refresh": 0.0, "index_full": False}

    def test_real_remux_failure_records_tombstone_without_respawn(self):
        """真实 ffmpeg 失败（rc=8）必须落墓碑；同 URL 再打 502+头且不得 spawn。

        三件事按顺序断言（架构 12:33 定的契约）：
        ① 502 分支要标 `error="remux_failed"` 并落墓碑（不是只返回一句话）；
        ② 紧接着同一 URL（同 g、**同 Range**，唯一变量是时间）→ 502 + 头，且**不 spawn**；
        ③ 不带 `g` 的请求 → 不是墓碑 502（否则新链接会被旧墓碑误伤）。
        """
        self.assertTrue(hasattr(appmod, "_RELAY_DEAD_GENERATIONS"),
                        "缺少墓碑表 _RELAY_DEAD_GENERATIONS")
        line = "custom_qa::m3u8"
        ident = appmod._relay_url_identity("mg-qa", line, 0, 0)
        key = "k-remux"
        dead = self._ffmpeg_dead_job(LIVE_GEN, key)
        appmod._RELAY_JOBS[key] = dead
        appmod._RELAY_JOB_IDENTITY[ident] = key
        target = _target(self.tmp)
        target.update({"line": line, "_relay_gid": ident})

        def _range_req(extra: bytes = b"&g=" + LIVE_GEN.encode()):
            return Request({"type": "http", "method": "GET", "path": "/relay",
                            "query_string": b"line=custom_qa%3A%3Am3u8&index=0&start=0" + extra,
                            "headers": [(b"user-agent", b"iPhone"),
                                        (b"range", b"bytes=0-1023")]})

        with patch.object(appmod, "_pick_episode", return_value=target), \
                patch.object(appmod, "_ensure_relay_job",
                             new=__import__("unittest.mock", fromlist=["AsyncMock"]).AsyncMock(return_value=dead)):
            first = asyncio.run(appmod.ios_relay("mg-qa", _range_req()))
        self.assertEqual(getattr(first, "status_code", None), 502,
                         "ffmpeg rc=8 必须 502，实际 %r" % (getattr(first, "status_code", None),))
        self.assertEqual(str(dead.get("error") or ""), "remux_failed",
                         "502 分支必须把 job 标成 error=remux_failed（否则复用侧看不见死亡），实际 %r"
                         % (dead.get("error"),))
        entry = appmod._RELAY_DEAD_GENERATIONS.get(ident) or {}
        self.assertEqual(entry.get("generation"), LIVE_GEN,
                         "真实失败必须落墓碑（identity=%s），实际 keys=%r"
                         % (ident, list(appmod._RELAY_DEAD_GENERATIONS)[:3]))
        self.assertNotIn(key, appmod._RELAY_JOBS,
                         "落墓碑的同时必须把死 job 从表里摘掉（否则复用侧会复活它）")

        called = {"spawn": 0}

        async def _no_spawn(*a, **kw):
            called["spawn"] += 1
            raise AssertionError("命中墓碑后不得再 spawn")

        with patch.object(appmod, "_pick_episode", return_value=target), \
                patch.object(appmod, "_ensure_relay_job", new=_no_spawn):
            second = asyncio.run(appmod.ios_relay("mg-qa", _range_req()))
        self.assertEqual(called["spawn"], 0,
                         "墓碑是纯输入判定，必须早于 spawn（探针若在 spawn 之后，死 job 已被重建）")
        self.assertEqual(getattr(second, "status_code", None), 502,
                         "同 URL 再打必须 502（不是 410），实际 %r" % (getattr(second, "status_code", None),))
        self.assertEqual(second.headers.get("x-fnmedia-relay-dead"), "1",
                         "第二次 502 必须带 x-fnmedia-relay-dead: 1")

        live = self._job(LIVE_GEN)
        with patch.object(appmod, "_pick_episode", return_value=target), \
                patch.object(appmod, "_ensure_relay_job",
                             new=__import__("unittest.mock", fromlist=["AsyncMock"]).AsyncMock(return_value=live)):
            third = asyncio.run(appmod.ios_relay("mg-qa", _range_req(b"")))
        self.assertIsNone(third.headers.get("x-fnmedia-relay-dead"),
                          "不带 g 的请求不得查墓碑命中（新链接不能被旧墓碑拦成 502），"
                          "实际 status=%r hdr=%r"
                          % (getattr(third, "status_code", None),
                             third.headers.get("x-fnmedia-relay-dead")))


if __name__ == "__main__":
    unittest.main()
