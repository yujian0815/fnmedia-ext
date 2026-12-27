"""Unix socket 权限回归：不能以 0666 world 可读写暴露 trim_media / 网关 socket。"""
from __future__ import annotations

import grp
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "proxy"))

import sockperm


class SocketPermTests(unittest.TestCase):
    def test_world_writable_reference_is_reduced_to_group_only(self):
        with tempfile.TemporaryDirectory() as td:
            ref = Path(td) / "ref"
            sock = Path(td) / "sock"
            ref.write_text("x")
            sock.write_text("x")
            os.chmod(ref, 0o666)
            os.chmod(sock, 0o666)
            sockperm.secure_socket_perms(sock, os.stat(ref))
            self.assertEqual(stat.S_IMODE(sock.stat().st_mode), 0o660)

    def test_reference_group_is_inherited(self):
        if os.geteuid() != 0:
            self.skipTest("chown requires root")
        try:
            gid = grp.getgrnam("www-data").gr_gid
        except KeyError:
            self.skipTest("no www-data group")
        with tempfile.TemporaryDirectory() as td:
            ref = Path(td) / "ref"
            sock = Path(td) / "sock"
            ref.write_text("x")
            sock.write_text("x")
            os.chown(ref, 0, gid)
            # 某些文件系统上 chown 会把权限收紧到 0600；先 chown 再 chmod 模拟真实上游 socket。
            os.chmod(ref, 0o660)
            sockperm.secure_socket_perms(sock, ref)
            st = sock.stat()
            self.assertEqual(stat.S_IMODE(st.st_mode), 0o660)
            self.assertEqual(st.st_gid, gid)

    def test_no_world_bits_without_reference(self):
        with tempfile.TemporaryDirectory() as td:
            sock = Path(td) / "sock"
            sock.write_text("x")
            os.chmod(sock, 0o666)
            sockperm.secure_socket_perms(sock)
            mode = stat.S_IMODE(sock.stat().st_mode)
            self.assertEqual(mode & 0o007, 0)
            self.assertTrue(mode & 0o600)

    def test_listener_entrypoints_no_longer_chmod_0666(self):
        for name in ("supervise.py", "webui_gateway.py", "tap.py"):
            src = (ROOT / "proxy" / name).read_text(encoding="utf-8")
            self.assertNotIn("0o666", src, name)
            self.assertIn("secure_socket_perms", src, name)


if __name__ == "__main__":
    unittest.main()
