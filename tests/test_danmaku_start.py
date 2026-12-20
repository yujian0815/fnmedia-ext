"""弹幕组件启动诊断（#148：管理页只显示「进程已退出，见 server.log」）。

用户看不到真实原因，我们也没法判断是 node 版本、端口占用还是源码崩了。
这里锁住：选 node 要挑版本够的（含 fnOS 各卷 @appcenter 下装的 node）、失败要
把 server.log 尾巴带出来、端口被别的程序占时要说清楚（不能把别人的服务当成
本插件已就绪）。

用 unittest.TestCase 而不是裸函数：门禁跑的是 `python -m unittest discover`，
裸 pytest 函数在门禁里根本不会被执行。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import danmaku  # noqa: E402


class DanmakuStartTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._patchers = [
            mock.patch.object(danmaku, "_PROC", None),
            mock.patch.object(danmaku, "_external", lambda: False),
            mock.patch.object(danmaku, "installed", lambda: True),
            mock.patch.object(danmaku, "root", lambda: self.root),
            mock.patch.object(danmaku, "_port", lambda: 19321),
        ]
        for p in self._patchers:
            p.start()
        danmaku._NODE_VER_CACHE.clear()

    def tearDown(self):
        for p in reversed(self._patchers):
            p.stop()
        danmaku._NODE_VER_CACHE.clear()
        self._tmp.cleanup()

    def test_node_bin_picks_newest_usable(self):
        with mock.patch.object(danmaku, "_node_paths",
                               lambda: ["/usr/bin/node",
                                        "/var/apps/nodejs_v24/target/bin/node"]), \
                mock.patch.object(danmaku, "node_version",
                                  lambda p: (18, 20, 4) if p == "/usr/bin/node"
                                  else (22, 23, 1)):
            self.assertEqual(danmaku.node_bin(),
                             "/var/apps/nodejs_v24/target/bin/node")
            self.assertTrue(danmaku.node_ok())

    def test_node_bin_reports_highest_when_all_too_old(self):
        with mock.patch.object(danmaku, "_node_paths",
                               lambda: ["/usr/bin/node", "/opt/node18/bin/node"]), \
                mock.patch.object(danmaku, "node_version",
                                  lambda p: (16, 20, 0) if p == "/usr/bin/node"
                                  else (18, 19, 1)):
            self.assertEqual(danmaku.node_bin(), "/opt/node18/bin/node")
            self.assertFalse(danmaku.node_ok())

    def test_start_rejects_old_node_with_actionable_message(self):
        called = []
        with mock.patch.object(danmaku, "node_bin", lambda: "/usr/bin/node"), \
                mock.patch.object(danmaku, "node_version", lambda p: (18, 20, 4)), \
                mock.patch.object(danmaku.subprocess, "Popen",
                                  lambda *a, **k: called.append(a)):
            r = danmaku.start()
        self.assertEqual(r["code"], 500)
        self.assertIn("18.20.4", r["msg"])
        self.assertIn("20.19", r["msg"])
        self.assertEqual(called, [])

    def test_start_reports_port_taken_by_other_program(self):
        with mock.patch.object(danmaku, "node_bin", lambda: "/usr/bin/node"), \
                mock.patch.object(danmaku, "node_version", lambda p: (22, 23, 1)), \
                mock.patch.object(danmaku, "_tcp_ok", lambda port, timeout=0.6: True), \
                mock.patch.object(danmaku, "_looks_like_danmu",
                                  lambda timeout=1.5: False):
            r = danmaku.start()
        self.assertEqual(r["code"], 500)
        self.assertIn("19321", r["msg"])
        self.assertIn("占用", r["msg"])

    def test_start_adopts_instance_left_by_previous_run(self):
        """插件重启不带走子进程：端口上是 danmu_api 就该复用，而不是报启动失败。"""
        started = []
        with mock.patch.object(danmaku, "node_bin", lambda: "/usr/bin/node"), \
                mock.patch.object(danmaku, "node_version", lambda p: (22, 23, 1)), \
                mock.patch.object(danmaku, "_tcp_ok", lambda port, timeout=0.6: True), \
                mock.patch.object(danmaku, "_looks_like_danmu",
                                  lambda timeout=1.5: True), \
                mock.patch.object(danmaku.subprocess, "Popen",
                                  lambda *a, **k: started.append(a)):
            r = danmaku.start()
        self.assertEqual(r["code"], 0)
        self.assertIn("复用", r["msg"])
        self.assertEqual(started, [])

    def test_start_failure_includes_server_log_tail(self):
        class _DeadProc:
            def __init__(self, *a, **k):
                self.returncode = 1

            def poll(self):
                return 1

            def terminate(self):
                pass

            def wait(self, timeout=None):
                return 1

            def kill(self):
                pass

        (self.root / "server.log").write_text(
            "[esm-shim] Environment: Node 18.0.0\n"
            "Error: Cannot find module 'dan-any-ext-ass'\n"
            "    at Module._resolveFilename (node:internal/modules/cjs/loader:1)\n",
            encoding="utf-8")
        with mock.patch.object(danmaku, "node_bin", lambda: "/usr/bin/node"), \
                mock.patch.object(danmaku, "node_version", lambda p: (22, 23, 1)), \
                mock.patch.object(danmaku, "_tcp_ok", lambda port, timeout=0.6: False), \
                mock.patch.object(danmaku.subprocess, "Popen", _DeadProc):
            r = danmaku.start()
        self.assertEqual(r["code"], 500)
        self.assertIn("exit 1", r["msg"])
        self.assertIn("Cannot find module 'dan-any-ext-ass'", r["msg"])
        self.assertIsNone(danmaku._PROC)   # 失败后不留死进程，用户可以直接重试

    def test_status_exposes_node_version_for_ui(self):
        with mock.patch.object(danmaku, "node_bin", lambda: "/usr/bin/node"), \
                mock.patch.object(danmaku, "node_version", lambda p: (22, 23, 1)):
            st = danmaku.status()
        self.assertEqual(st["node_version"], "22.23.1")
        self.assertTrue(st["node_ok"])

    @unittest.skipUnless(os.name == "posix", "node 扫描路径按 fnOS/Linux 布局")
    def test_node_paths_scans_any_app_package(self):
        """#148 用户的 /vol3 上根本没有 nodejs_* 目录（应用包目录名不保证带前缀）。

        所以按「任意应用包下的 target/bin/node」扫；版本过滤在后面兜底。"""
        for pkg in ("nodejs_v26", "NodeJS_v24", "node-22"):
            fake = self.root / pkg / "target" / "bin" / "node"
            fake.parent.mkdir(parents=True)
            fake.write_text("#!/bin/sh\n", encoding="utf-8")
        pat = str(self.root / "*" / "target" / "bin" / "node")
        paths = danmaku._node_paths((pat,))
        for pkg in ("nodejs_v26", "NodeJS_v24", "node-22"):
            self.assertIn(str(self.root / pkg / "target" / "bin" / "node"), paths)
        self.assertEqual(len(paths), len(set(paths)))
        ac = [g for g in danmaku._NODE_GLOBS if g.startswith("vol*/@appcenter/")]
        self.assertEqual(len(ac), 2)          # target/bin/node 与 bin/node 两种包内布局
        self.assertTrue(all("*" in g for g in ac))

    @unittest.skipUnless(os.name == "posix", "node 扫描路径按 fnOS/Linux 布局")
    def test_node_paths_covers_package_without_target_dir(self):
        """#148 用户实测是 /vol3/@appcenter/nodejs_v24/bin/node —— 没有 target 这一层。

        旧 glob 只认 */target/bin/node，于是他装的 v22/24/26 全被漏掉。"""
        fake = self.root / "nodejs_v24" / "bin" / "node"
        fake.parent.mkdir(parents=True)
        fake.write_text("#!/bin/sh\n", encoding="utf-8")
        pat = str(self.root / "*" / "bin" / "node")
        self.assertIn(str(fake), danmaku._node_paths((pat,)))

    @unittest.skipUnless(os.name == "posix", "node 扫描路径按 fnOS/Linux 布局")
    def test_node_paths_dedupes_same_file_via_volume_paths(self):
        fake = self.root / "nodejs_v22" / "target" / "bin" / "node"
        fake.parent.mkdir(parents=True)
        fake.write_text("#!/bin/sh\n", encoding="utf-8")
        pat = str(self.root / "nodejs_*" / "target" / "bin" / "node")
        paths = danmaku._node_paths((pat, pat))
        self.assertEqual(paths.count(str(fake)), 1)

    def test_npm_bin_sits_next_to_selected_node(self):
        node = self.root / "node"
        npm = self.root / "npm"
        node.write_text("", encoding="utf-8")
        npm.write_text("", encoding="utf-8")
        with mock.patch.object(danmaku, "node_bin", lambda: str(node)):
            self.assertEqual(danmaku.npm_bin(), str(npm))


if __name__ == "__main__":
    unittest.main()
