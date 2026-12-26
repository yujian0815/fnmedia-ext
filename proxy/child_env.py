# -*- coding: utf-8 -*-
"""第三方运行时子进程的环境隔离（最小化，不是完整沙箱）。

订阅来源的 JS/Python/Jar 脚本与扩展同用户运行，无法仅靠进程环境获得
容器级隔离（见 issue #171）；但至少不应把扩展进程里的管理令牌、Cookie、
API Key 等无关环境变量直接暴露给脚本。需要完整隔离时仍应使用独立容器/
命名空间，本模块只负责最小权限环境与代理注入边界。
"""
from __future__ import annotations

import os
import re

# 运行脚本真正需要的通用环境；PATH 用于查子命令，证书变量用于 HTTPS。
_MINIMAL_KEYS = (
    "PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TZ",
    "TMPDIR", "TMP", "TEMP",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE", "NODE_EXTRA_CA_CERTS", "LD_LIBRARY_PATH",
)
_PROXY_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")
_SENSITIVE_KEY = re.compile(
    r"(?i)(TOKEN|SECRET|PASSWORD|PASSWD|COOKIE|CREDENTIAL|AUTHORIZATION|"
    r"API[_-]?KEY|ACCESS[_-]?KEY|PRIVATE[_-]?KEY|SESSION[_-]?ID)"
)


def minimal_env(extra: dict | None = None, temp_dir: str = "") -> dict:
    """只保留运行所需通用变量，再合并显式传入的变量（如 DRPY 代理）。"""
    env = {k: os.environ[k] for k in _MINIMAL_KEYS if k in os.environ}
    if temp_dir:
        env["TMPDIR"] = env["TMP"] = env["TEMP"] = str(temp_dir)
    if extra:
        env.update({str(k): str(v) for k, v in extra.items() if v is not None})
    return env


def scrubbed_env(extra: dict | None = None, drop_proxy: bool = False) -> dict:
    """保留运行时可能依赖的环境，但剔除凭据类变量（JVM/Chromium 等兼容兜底）。

    某些运行时（Guard JVM、CatVod、Chromium）依赖较多宿主环境，直接套用
    最小白名单可能影响兼容性；这里只剔除明确像凭据的键，并允许调用方按
    需去掉代理变量。
    """
    env = {k: v for k, v in os.environ.items() if not _SENSITIVE_KEY.search(k)}
    if drop_proxy:
        env = {k: v for k, v in env.items()
               if k.upper() not in _PROXY_KEYS}
    if extra:
        env.update({str(k): str(v) for k, v in extra.items() if v is not None})
    return env
