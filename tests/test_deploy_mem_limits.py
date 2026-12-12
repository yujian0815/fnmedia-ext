# -*- coding: utf-8 -*-
"""安装/升级路径必须带上内存上限与 malloc arena 收敛（否则新装机没有这两项）。"""
import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(*parts):
    with open(os.path.join(ROOT, *parts), "r", encoding="utf-8") as fh:
        return fh.read()


class ServiceTemplateTests(unittest.TestCase):
    def test_unit_template_caps_malloc_arenas(self):
        text = _read("deploy", "fnmedia-ext.service.in")
        self.assertIn("MALLOC_ARENA_MAX=2", text)
        self.assertIn("MALLOC_TRIM_THRESHOLD_=65536", text)

    def test_install_runs_memory_limits_script(self):
        text = _read("deploy", "install.sh")
        self.assertIn("tools/apply-mem-limits.sh", text)
        # 失败不能阻断安装
        self.assertIn('|| echo "[WARN] 内存上限设置失败', text)

    def test_uninstall_removes_memory_dropin(self):
        text = _read("deploy", "uninstall.sh")
        self.assertIn("60-memory.conf", text)


if __name__ == "__main__":
    unittest.main()
