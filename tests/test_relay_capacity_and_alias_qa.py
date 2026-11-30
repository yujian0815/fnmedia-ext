"""2b 容量水位 / 孤儿清扫 / 只读安装位 / alias_of 回填 契约 QA。

只读旁证：零网络、零 ffmpeg、零真实大文件（全部 tempfile 小文件）。
现状基线 = 部署树 `app.py=be54466d…`、`store.py=00bcd0d3…`：
  - 无 `FNM_RELAY_MAX_BYTES` / `FNM_RELAY_ORPHAN_GRACE_S` 任何读取（0 命中）；
  - `_relay_cleanup()`（`app.py:8806`）只遍历内存 `_RELAY_JOBS`，进程重启后字典清空,
    磁盘上历史 `.mkv` 成孤儿永不回收（现网 25GB / 66 文件即此）；
  - `_RELAY_DIR`（`app.py:8664`）= `<install>/state/relay` 硬编码，只读安装位直接炸；
  - `alias_of`（`store.py:940-948`）只遍历本次提交的 `lines`，旧记录永不回填。
每条 RED 带 `proxy/app.py:<行号>` 或 `proxy/store.py:<行号>`；断言不 monkeypatch
产品到假通过——只注入 job dict / 临时目录 / 环境变量。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "proxy"))

import app as appmod  # noqa: E402
import store as storemod  # noqa: E402

APP_SRC = Path(appmod.__file__).read_text(encoding="utf-8")
STORE_SRC = Path(storemod.__file__).read_text(encoding="utf-8")

GB = 1024 ** 3


def _line_of(src: str, needle: str) -> int:
    idx = src.find(needle)
    return 0 if idx < 0 else src.count("\n", 0, idx) + 1


def _loc_app(needle: str) -> str:
    return f"proxy/app.py:{_line_of(APP_SRC, needle)}"


def _loc_store(needle: str) -> str:
    return f"proxy/store.py:{_line_of(STORE_SRC, needle)}"


def _mk(path: Path, size: int) -> None:
    path.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * max(0, size - 4))


class RelayCapacityTests(unittest.TestCase):
    """FNM_RELAY_MAX_BYTES 水位淘汰：mtime LRU、不淘汰 active、日志带 count+bytes。"""

    def _sweep(self, directory: Path) -> None:
        """调用产品的"水位淘汰"入口；名字未定时按候选名依次尝试并给出可读失败。"""
        candidates = ("_relay_enforce_quota", "_relay_evict_over_quota",
                      "_relay_trim_quota", "_relay_quota_sweep")
        for name in candidates:
            fn = getattr(appmod, name, None)
            if fn is None:
                continue
            try:
                return fn(directory)
            except TypeError:
                return fn()
        self.fail(
            f"{_loc_app('_relay_cleanup')} 未实现字节水位淘汰："
            f"app.py 中不存在 {candidates} 任一入口，"
            f"`FNM_RELAY_MAX_BYTES` 读取命中 0 次"
            f"（grep -c FNM_RELAY_MAX_BYTES proxy/*.py = 0）")

    def test_quota_evicts_oldest_until_below_watermark(self):
        env = {"FNM_RELAY_MAX_BYTES": str(3 * 10 ** 6)}
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, env):
            d = Path(tmp)
            files = []
            for i in range(3):
                p = d / f"job{i}.mkv"
                _mk(p, 2 * 10 ** 6)
                os.utime(p, (time.time() - 100 + i, time.time() - 100 + i))
                files.append(p)
            self._sweep(d)
            total = sum(p.stat().st_size for p in files if p.exists())
            self.assertLessEqual(total, 3 * 10 ** 6,
                                 f"{_loc_app('def _relay_cleanup')} 淘汰后总量 {total} 仍超水位")
            self.assertFalse(files[0].exists(),
                             f"{_loc_app('def _relay_cleanup')} 未按 mtime LRU 淘汰最旧文件")
            self.assertTrue(files[2].exists(),
                            f"{_loc_app('def _relay_cleanup')} 误删最新文件")

    def test_quota_never_evicts_active_job(self):
        env = {"FNM_RELAY_MAX_BYTES": "1000"}
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, env):
            d = Path(tmp)
            old = d / "active.mkv"
            _mk(old, 5000)
            os.utime(old, (time.time() - 300, time.time() - 300))
            new = d / "idle.mkv"
            _mk(new, 5000)
            key = "active.mkv"
            job = {"path": str(old), "proc": type("P", (), {"returncode": None})(),
                   "start": time.time(), "key": old.stem, "generation": "",
                   "size_est": 0, "cues": [], "ts": time.time(), "duration": 0,
                   "mg": "mg"}
            with patch.dict(appmod._RELAY_JOBS, {key: job}, clear=False):
                self._sweep(d)
            self.assertTrue(old.exists(),
                            f"{_loc_app('def _relay_cleanup')} 淘汰了仍在生成的 job（active 保护缺失）")

    def test_quota_is_configurable_not_hardcoded(self):
        hits = len(re.findall(r"FNM_RELAY_MAX_BYTES", APP_SRC))
        self.assertGreater(
            hits, 0,
            f"{_loc_app('_RELAY_DIR')} 未读取 FNM_RELAY_MAX_BYTES（命中 {hits} 次）："
            f"`_RELAY_MAX_JOBS=3` 是任务数软上限，不是字节上限")


class RelayOrphanSweepTests(unittest.TestCase):
    """启动孤儿清扫：超宽限删、未超宽限留；只清 relay 目录内的 .mkv。"""

    def test_orphan_older_than_grace_is_removed(self):
        env = {"FNM_RELAY_ORPHAN_GRACE_S": "60"}
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, env):
            d = Path(tmp)
            p = d / "orphan-old.mkv"
            _mk(p, 1024)
            os.utime(p, (time.time() - 600, time.time() - 600))
            fn = getattr(appmod, "_relay_sweep_orphans", None)
            if fn is None:
                self.fail(
                    f"{_loc_app('def _relay_cleanup')} 未实现启动孤儿清扫："
                    f"app.py 无 `_relay_sweep_orphans`；`FNM_RELAY_ORPHAN_GRACE_S` 命中 0 次。"
                    f"现状 `_relay_cleanup` 只遍历内存 `_RELAY_JOBS`，重启后磁盘孤儿永不回收")
            fn(d)
            self.assertFalse(p.exists(),
                             f"{_loc_app('def _relay_cleanup')} 超宽限孤儿未被清")

    def test_orphan_within_grace_is_kept(self):
        env = {"FNM_RELAY_ORPHAN_GRACE_S": "3600"}
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, env):
            d = Path(tmp)
            p = d / "fresh.mkv"
            _mk(p, 1024)
            fn = getattr(appmod, "_relay_sweep_orphans", None)
            if fn is None:
                self.fail(f"{_loc_app('def _relay_cleanup')} 未实现启动孤儿清扫（同上）")
            fn(d)
            self.assertTrue(p.exists(),
                            f"{_loc_app('def _relay_cleanup')} 宽限内文件被误清")


class RelayDirPortabilityTests(unittest.TestCase):
    """只读安装位：relay 目录必须可被 FNM_WORK_DIR 覆盖，且不炸。"""

    def test_relay_dir_honors_work_dir_env(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict(os.environ, {"FNM_WORK_DIR": tmp}):
            resolved = None
            fn = getattr(appmod, "_relay_dir", None)
            if fn is not None:
                resolved = str(fn())
            self.assertIsNotNone(
                resolved,
                f"{_loc_app('_RELAY_DIR')} 目录硬编码 `<install>/state/relay`："
                f"只读安装位（fpk 安装到 /vol2/@appcenter）会直接 os.makedirs 失败")
            self.assertTrue(resolved.startswith(tmp),
                            f"{_loc_app('_RELAY_DIR')} 未落在 FNM_WORK_DIR：{resolved}")

    def test_relay_dir_falls_back_when_install_path_readonly(self):
        """注入 EROFS：不依赖宿主权限，任何机器都红，实现后才绿。

        现状 `proxy/app.py:8664 _RELAY_DIR = <install>/proxy/state/relay` 是模块级
        常量、构造期就 os.makedirs；这里把「写该路径」替换成 EROFS，断言解析结果
        回退到 FNM_WORK_DIR（并要求存在可调用的 `_relay_dir()`）。
        """
        import errno

        real_legacy = str(Path(appmod.__file__).resolve().parent / "state" / "relay")

        def _deny(path, *a, **kw):
            target = str(path)
            if target.startswith(real_legacy) or target.startswith(
                    str(Path(real_legacy).parent)):
                raise OSError(errno.EROFS, "Read-only file system", target)
            raise

        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict(os.environ, {"FNM_WORK_DIR": tmp}), \
                patch.object(os, "makedirs", _deny), \
                patch.object(os, "replace", _deny):
            fn = getattr(appmod, "_relay_dir", None)
            self.assertIsNotNone(
                fn,
                f"{_loc_app('_RELAY_DIR')} 未提供可覆盖的目录解析函数：只读安装位下"
                f"relay 完全不可用（应回退到 FNM_WORK_DIR 并打 path=legacy skipped=readonly）")
            resolved = str(fn())
            self.assertTrue(
                resolved.startswith(tmp),
                f"{_loc_app('_RELAY_DIR')} 只读安装位未回退到 FNM_WORK_DIR：{resolved}")


class AliasOfBackfillTests(unittest.TestCase):
    """alias_of 账本：遍历源必须是 `已有 lines ∪ 本次 lines`，旧记录要回填。"""

    LEGACY = "红果短剧(Web容器)"
    CANON = "custom_0a98083b36"
    GUID = "qa-alias-guid-0001"

    def _store(self, tmp: Path):
        return storemod.Store()  # 内存态：不落盘、不依赖安装位

    def test_alias_of_backfills_existing_legacy_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            st = self._store(Path(tmp))
            base_brief = {"title": "QA 片", "lines": {
                self.LEGACY: [{"name": "第1集", "url": "https://x/1"}],
                f"{self.CANON}::红果短剧(Web容器)": [{"name": "第1集", "url": "https://x/1"}],
            }}
            st.merge_source_results(
                self.GUID, "hash-a", "complete", 1, base_brief,
                {self.CANON: {"status": storemod.STATUS_SUCCESS_ROWS,
                              "lines": {f"{self.CANON}::红果短剧(Web容器)":
                                        [{"name": "第1集", "url": "https://x/1"}]}}},
                reason="qa-seed",
                line_owner_of={self.LEGACY: self.CANON})
            # 本次提交只带 canonical 线，legacy 只存在于 store 已有 lines
            rec = st.get_title_by_guid(self.GUID) or {}
            committed = st.merge_source_results(
                self.GUID, "hash-a", "complete", 2, None,
                {self.CANON: {"status": storemod.STATUS_SUCCESS_ROWS,
                              "lines": {f"{self.CANON}::红果短剧(Web容器)":
                                        [{"name": "第1集", "url": "https://x/1"}]}}},
                reason="qa-noop")
            got = (committed or rec).get("alias_of")
            self.assertTrue(
                got,
                f"{_loc_store('alias_of = {}')} alias_of 未回填：本次 brief 不含 legacy 线、"
                f"遍历源只有本次 lines，旧记录（{self.LEGACY}）永远拿不到账本条目；"
                f"现状 accepted={bool((committed or {}).get('accepted'))}")
            self.assertEqual(got.get(self.LEGACY), self.CANON,
                             f"{_loc_store('alias_of = {}')} 账本指向错误：{got}")

    def test_alias_of_absent_when_no_alias(self):
        with tempfile.TemporaryDirectory() as tmp:
            st = self._store(Path(tmp))
            brief = {"title": "QA 片2", "lines": {
                f"{self.CANON}::红果短剧(Web容器)": [{"name": "第1集", "url": "https://x/1"}],
            }}
            res = st.merge_source_results(
                "qa-alias-guid-0002", "hash-b", "complete", 1, brief,
                {self.CANON: {"status": storemod.STATUS_SUCCESS_ROWS,
                              "lines": {f"{self.CANON}::红果短剧(Web容器)":
                                        [{"name": "第1集", "url": "https://x/1"}]}}},
                reason="qa-seed")
            where = _loc_store('base.pop("alias_of"')
            self.assertNotIn("alias_of", res or {},
                             where + " 无别名时不应写 alias_of")

    OTHER = "custom_ffffffff01"

    def test_alias_of_survives_commit_without_legacy_in_brief(self):
        """结转式账本：本轮 brief 不带 legacy 线、也不传 owner，旧条目必须活下来。"""
        with tempfile.TemporaryDirectory() as tmp:
            st = self._store(Path(tmp))
            seed_brief = {"title": "QA 结转", "lines": {
                self.LEGACY: [{"name": "第1集", "url": "https://x/1"}],
                f"{self.CANON}::红果短剧(Web容器)": [{"name": "第1集", "url": "https://x/1"}],
            }}
            st.merge_source_results(
                self.GUID, "hash-seed", "complete", 1, seed_brief,
                {self.CANON: {"status": storemod.STATUS_SUCCESS_ROWS,
                              "lines": {f"{self.CANON}::红果短剧(Web容器)":
                                        [{"name": "第1集", "url": "https://x/1"}]}}},
                reason="qa-seed", line_owner_of={self.LEGACY: self.CANON})
            # 新代际：brief 只含 canonical 线，不传 line_owner_of
            res = st.merge_source_results(
                self.GUID, "hash-new-gen", "complete", 2, None,
                {self.CANON: {"status": storemod.STATUS_SUCCESS_ROWS,
                              "lines": {f"{self.CANON}::红果短剧(Web容器)":
                                        [{"name": "第1集", "url": "https://x/1"}]}}},
                reason="qa-carry")
            ledger = (res or {}).get("alias_of") or {}
            self.assertEqual(
                ledger.get(self.LEGACY), self.CANON,
                f"{_loc_store('alias_of = {}')} 结转失败：新代际后账本={ledger!r}，"
                f"应为 {{{self.LEGACY!r}: {self.CANON!r}}}（旧记录被覆盖/丢弃）")

    def test_alias_of_overwrites_when_owner_changes(self):
        """同一 line 的 owner 变了必须覆盖，不许两条或旧值残留。"""
        with tempfile.TemporaryDirectory() as tmp:
            st = self._store(Path(tmp))
            seed_brief = {"title": "QA 覆盖", "lines": {
                self.LEGACY: [{"name": "第1集", "url": "https://x/1"}],
                f"{self.CANON}::红果短剧(Web容器)": [{"name": "第1集", "url": "https://x/1"}],
            }}
            st.merge_source_results(
                self.GUID, "hash-seed2", "complete", 1, seed_brief,
                {self.CANON: {"status": storemod.STATUS_SUCCESS_ROWS,
                              "lines": {f"{self.CANON}::红果短剧(Web容器)":
                                        [{"name": "第1集", "url": "https://x/1"}]}}},
                reason="qa-seed2", line_owner_of={self.LEGACY: self.CANON})
            # 只改 owner 映射（lines 仍属 CANON，避免 store 的 owner 一致性校验先炸）
            res = st.merge_source_results(
                self.GUID, "hash-seed2b", "complete", 2, seed_brief,
                {self.CANON: {"status": storemod.STATUS_SUCCESS_ROWS,
                              "lines": {f"{self.CANON}::红果短剧(Web容器)":
                                        [{"name": "第1集", "url": "https://x/1"}]}}},
                reason="qa-overwrite", line_owner_of={self.LEGACY: self.OTHER})
            ledger = (res or {}).get("alias_of") or {}
            self.assertEqual(
                ledger.get(self.LEGACY), self.OTHER,
                f"{_loc_store('alias_of = {}')} owner 变更未覆盖：账本={ledger!r}，"
                f"期望 {self.LEGACY!r} -> {self.OTHER!r}（旧值 {self.CANON!r} 残留）")
            self.assertEqual(len(ledger), 1,
                             f"{_loc_store('alias_of = {}')} 账本出现多余条目：{ledger!r}")


if __name__ == "__main__":
    unittest.main(verbosity=2)