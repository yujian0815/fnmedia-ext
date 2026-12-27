"""Unix socket 监听文件权限：仅同组可读写，不给 world 权限。"""
from __future__ import annotations

import grp
import os
import stat


def secure_socket_perms(path, reference=None) -> None:
    """按被接管/上游 socket 收紧权限。

    reference 优先取上游 socket 的属组与 0660 以内的权限位；原权限为 0666
    时去掉 world 写/读位；参考不可用时回退到 www-data 组 + 0660。
    """
    st = None
    if reference is not None:
        if hasattr(reference, "st_mode"):
            st = reference
        else:
            try:
                st = os.stat(reference)
            except OSError:
                st = None
    mode = 0o660
    gid = None
    if st is not None:
        mode = (stat.S_IMODE(st.st_mode) & 0o660) or 0o660
        gid = st.st_gid
    else:
        try:
            gid = grp.getgrnam("www-data").gr_gid
        except KeyError:
            gid = None
    if gid is not None and hasattr(os, "chown"):
        try:
            os.chown(path, -1, gid)
        except OSError:
            pass
    os.chmod(path, int(mode))
