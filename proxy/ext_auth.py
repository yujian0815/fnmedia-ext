# -*- coding: utf-8 -*-
"""ext 管理接口统一鉴权（P0-1）与秘密文件权限（P0-2）。

背景：本服务只监听 Unix socket，网络请求经 fnOS 网关（nginx / 桌面
webui_gateway）转发进来，与本机进程直连 socket 在传输层不可区分。
因此判定分三层：

1. 本地直连放行：无转发头（X-Forwarded-*/X-Real-IP）、无 Origin/Referer；
   本地回环/TestClient 客户端，或携带 state/local-admin-token 的
   X-Fnmedia-Local 请求头（令牌文件 600，自调用客户端自动附带）。
   仅凭 Host（如 Host: localhost）不再放行——外部经反代伪造 Host 不能绕过。
   健康检查、自更新、自调用（fnmedia.self）与本机运维 curl 走这条路；
   浏览器/网关转发必然带真实 Host 或 Origin/Referer/转发头。
2. 已登录用户（known）：飞牛影视登录 token 能在官方账号库映射到用户
   （fnusers.resolve）。读接口至少 known；用户侧写接口（跳过标记删除、
   弹幕匹配/取词、反馈提交）known 即可。
3. 管理员（is_admin）：其余写接口与敏感读接口（状态/配置/订阅/网盘
   凭证/引擎等）统一要求管理员。媒体类 GET（海报、网盘播放、DASH
   分片、打赏码、whoami）保持开放，避免播放器 <img>/<video> 无
   Authorization 头时断流；它们不回显秘密。

CSRF：写接口若带 Origin/Referer，其 host 必须与 Host/X-Forwarded-Host
一致（X-Forwarded-Host 支持多级代理拼接的逗号列表）；Sec-Fetch-Site:
cross-site 直接拒绝。管理页自己的写请求带自定义头 X-Fnmedia-Admin: 1，
该头不能由跨站表单附带、跨站 fetch 也必须先通过预检，因此可作为不依赖
Origin/Host 同源判断的 CSRF 证明（手机 App WebView、FN Connect 等改写
Host 后仍可操作）。无 Origin/Referer 的原生客户端（显式 token 头）不受
CSRF 影响，放行到鉴权层。

回滚开关：config ``ext_auth_enabled``（默认 True）。关掉后恢复旧行为
（不鉴权），仅供锁死时本机改 state/config.json 自救。
"""
from __future__ import annotations

import hmac
import os
import re
import secrets
import urllib.parse
from pathlib import Path

# ---------------------------------------------------------------- 分类表

_EXT_PREFIXES = ("/v/api/ext/", "/v/ext/")

# 开放 GET：whoami（登录桥轮询）、图片/媒体流（播放器无 token 头）。
_OPEN_GET_EXACT = {
    "/v/api/ext/whoami",
    "/v/api/ext/poster/title",
    "/v/ext/alipay-qr",
    "/v/ext/wechat-qr",
    "/v/ext/xlib/play",
    "/v/ext/catvod/redirect",
}
_OPEN_GET_SUFFIX = ("/play",)          # /v/api/ext/pan/*/play 网盘播放流
_OPEN_GET_PREFIX = ("/v/api/ext/guard-native/dash/",)

# 用户侧写接口：known + CSRF 即可（非管理操作）。
_USER_WRITE = {
    ("DELETE", "/v/api/ext/skip-marks"),
    ("POST", "/v/api/ext/danmaku/comments"),
    ("POST", "/v/api/ext/danmaku/search"),
    ("POST", "/v/api/ext/feedback/submit"),
}

# 敏感读接口：GET 也要求管理员（回显配置/订阅/凭证状态/运行态）。
_ADMIN_GET_PREFIX = (
    "/v/api/ext/status", "/v/api/ext/stats", "/v/api/ext/logs",
    "/v/api/ext/live", "/v/api/ext/resources", "/v/api/ext/titles-cache",
    "/v/api/ext/cache", "/v/api/ext/update/", "/v/api/ext/tmdb/test",
    "/v/api/ext/douban/test", "/v/api/ext/libs", "/v/api/ext/local-libs",
    "/v/api/ext/accounts", "/v/api/ext/online", "/v/api/ext/driver/",
    "/v/api/ext/hongguo/", "/v/api/ext/source/export",
    "/v/api/ext/subscriptions", "/v/api/ext/adfilter/",
    "/v/api/ext/catvod/credentials", "/v/api/ext/drpy/status",
    "/v/api/ext/drpy/remote", "/v/api/ext/source-health",
    "/v/api/ext/linepredict", "/v/api/ext/guard/status",
    "/v/api/ext/guard/jar", "/v/api/ext/guard/gnstate",
    "/v/api/ext/guard/browse", "/v/api/ext/spider/",
    "/v/api/ext/live-tv/",
    "/v/api/ext/pansou/", "/v/api/ext/pan/status", "/v/api/ext/pan/page",
    "/v/api/ext/pan/list", "/v/api/ext/pan/uc/list",
    "/v/api/ext/pan/ali/list", "/v/api/ext/pan/baidu/list",
    "/v/api/ext/pan/xunlei/list", "/v/api/ext/pan/p115/list",
    "/v/api/ext/pan/guangya/list", "/v/api/ext/pan/cache",
    "/v/api/ext/pan/p115/clients", "/v/api/ext/sidecar/",
    "/v/api/ext/bind-ready", "/v/api/ext/danmaku/status",
    "/v/api/ext/danmaku/burn/cache", "/v/api/ext/feedback/list",
    "/v/api/ext/xlib/probe", "/v/api/ext/indielib/",
    "/v/api/ext/agglib/", "/v/api/ext/pysource/",
    "/v/api/ext/guard-native/status", "/v/api/ext/guard-native/jars",
    "/v/api/ext/guard-native/login-presets",
    "/v/api/ext/guard-native/import-status",
    "/v/api/ext/source/probe/status",
    "/v/api/ext/subscriptions/probe-status",
    "/v/api/ext/subscriptions/refresh-status",
    "/v/api/ext/driver/site/auto/status",
    # 引擎调试/浏览接口（管理页专用）：不能以「已登录非管理员」读源内容或触发探活；
    # 播放器真正需要的小雅跳转 (/v/ext/catvod/redirect, /v/ext/xlib/play) 与
    # guard-native DASH 仍由上方 open 规则先行放行。
    "/v/api/ext/catvod/", "/v/api/ext/drpy/",
    "/v/api/ext/guard/", "/v/api/ext/guard-native/",
)


def classify(method: str, path: str) -> str | None:
    """返回 None（非 ext 接口）/ open / known / admin。"""
    p = (path or "").rstrip("/") or "/"
    if not p.startswith(_EXT_PREFIXES) and p not in ("/v/api/ext", "/v/ext"):
        return None
    m = (method or "GET").upper()
    if m in ("GET", "HEAD"):
        if p in _OPEN_GET_EXACT or p.startswith(_OPEN_GET_PREFIX):
            return "open"
        if p.startswith("/v/api/ext/pan/") and p.endswith(_OPEN_GET_SUFFIX):
            return "open"
        if p.startswith(_ADMIN_GET_PREFIX):
            return "admin"
        return "known"
    if (m, p) in _USER_WRITE:
        return "known"
    return "admin"


# ---------------------------------------------------------------- 本地判定

_LOCAL_TOKEN = ""
_LOCAL_TOKEN_FILE = "local-admin-token"
_LOCAL_TOKEN_HEADER = "x-fnmedia-local"
_FORWARD_HEADERS = ("x-forwarded-for", "x-real-ip", "x-forwarded-host",
                    "x-fnmedia-via")


def _host_only(value: str) -> str:
    v = (value or "").strip().lower()
    if v.startswith("["):
        return v.split("]", 1)[0] + "]"
    return v.split(":", 1)[0]


_LOCAL_CLIENTS = {"127.0.0.1", "::1", "testclient"}


def local_token() -> str:
    """当前进程持有的本地直连令牌（启动时由 ensure_local_token 装载）。"""
    return _LOCAL_TOKEN


def set_local_token(token: str) -> None:
    global _LOCAL_TOKEN
    _LOCAL_TOKEN = str(token or "")


def ensure_local_token(state_dir) -> str:
    """读取/生成 state/local-admin-token（600），供本机运维与自调用使用。"""
    global _LOCAL_TOKEN
    root = Path(state_dir)
    path = root / _LOCAL_TOKEN_FILE
    tok = ""
    try:
        tok = path.read_text(encoding="utf-8").strip()
    except OSError:
        tok = ""
    if len(tok) < 32:
        tok = secrets.token_urlsafe(32)
        try:
            root.mkdir(parents=True, exist_ok=True)
            tmp = root / ("." + _LOCAL_TOKEN_FILE + ".%d.tmp" % os.getpid())
            tmp.write_text(tok, encoding="utf-8")
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
            os.chmod(path, 0o600)
        except OSError:
            # 无法落盘时仍保留进程内令牌，服务重启前的本机自调用可继续。
            pass
    _LOCAL_TOKEN = tok
    return tok


def local_token_ok(headers) -> bool:
    try:
        got = (headers.get(_LOCAL_TOKEN_HEADER) or "").strip()
    except Exception:
        return False
    return bool(_LOCAL_TOKEN) and bool(got) and \
        hmac.compare_digest(got, _LOCAL_TOKEN)


def is_local_direct(headers, client: str | None = None) -> bool:
    """本机进程直连的特征判定（见模块 docstring 第 1 层）。

    生产形态只监听 UDS，uvicorn 给出的 scope client 为 None，无法靠
    来源地址区分本机/反代；因此 UDS 请求必须携带启动时生成的
    X-Fnmedia-Local 令牌。ASGI client 为回环/testclient 只出现在本机
    TCP 调试与测试传输层，同样视为本地。网关转发请求带转发头/via 标记，
    永不本地；Host 头不再作为本地信任依据。
    """
    try:
        get = headers.get
    except AttributeError:
        return False
    if any((get(h) or "").strip() for h in _FORWARD_HEADERS):
        return False
    if client and str(client).strip().lower() in _LOCAL_CLIENTS:
        return True
    if (get("origin") or "").strip() or (get("referer") or "").strip():
        return False
    return local_token_ok(headers)


def csrf_ok(headers) -> bool:
    """写接口 CSRF 校验：自定义管理头或 Origin/Referer 同源。"""
    try:
        get = headers.get
    except AttributeError:
        return False
    if (get("x-fnmedia-admin") or "").strip() == "1":
        return True
    if (get("sec-fetch-site") or "").strip().lower() == "cross-site":
        return False
    hosts = set()
    for value in (get("x-forwarded-host") or "").split(","):
        h = _host_only(value)
        if h:
            hosts.add(h)
    host = _host_only(get("host") or "")
    if host:
        hosts.add(host)
    for name in ("origin", "referer"):
        value = (get(name) or "").strip()
        if not value:
            continue
        try:
            origin_host = _host_only(urllib.parse.urlsplit(value).netloc)
        except Exception:
            return False
        if not origin_host or (hosts and origin_host not in hosts):
            return False
    return True


def origin_debug(headers) -> dict:
    """CSRF 拒绝日志的脱敏字段：只保留 host，不带 URL 路径/查询/凭据。"""
    def _val(name):
        try:
            return (headers.get(name) or "").strip()
        except Exception:
            return ""

    def _origin_host(value):
        if not value:
            return ""
        try:
            return _host_only(urllib.parse.urlsplit(value).netloc) or "null"
        except Exception:
            return "bad"

    return {
        "origin": _origin_host(_val("origin")),
        "referer": _origin_host(_val("referer")),
        "host": _host_only(_val("host")),
        "xfh": ",".join(p.strip() for p in _val("x-forwarded-host").split(",")
                         if p.strip())[:240],
        "sfs": _val("sec-fetch-site").lower()[:32],
        "admin": "1" if _val("x-fnmedia-admin") == "1" else "",
    }


def authorize(method: str, path: str, headers, user: dict | None,
              enabled: bool = True,
              client: str | None = None) -> tuple[bool, int, str]:
    """统一判定。返回 (放行, HTTP 状态码, 拒绝原因)。

    拒绝文案含「管理员」/「登录」：管理台 jget/jpost 据此触发登录桥。
    """
    level = classify(method, path)
    if level is None or level == "open" or not enabled:
        return True, 200, ""
    if (method or "GET").upper() not in ("GET", "HEAD") \
            and not csrf_ok(headers):
        return False, 403, "跨站请求被拒绝（CSRF 防护），请在管理页内操作"
    if is_local_direct(headers, client):
        return True, 200, ""
    u = user or {}
    if level == "admin":
        if u.get("known") and u.get("is_admin"):
            return True, 200, ""
        if u.get("known"):
            return False, 403, "当前账号非管理员，无法执行管理操作"
        return False, 403, "需要管理员登录：请先在同域飞牛影视 Web 登录管理员账号"
    # known
    if u.get("known"):
        return True, 200, ""
    return False, 403, "需要登录：请先登录飞牛影视账号"


# ---------------------------------------------------------------- 秘密权限

# state 下含秘密/凭证/分享链接的文件（600）；目录本身 700。
SECRET_STATE_FILES = (
    "config.json", "titles.json", "subscriptions.json", "folders.json",
    "source_health.json", "history.json", "marks.json", "skip_marks.json",
    "pansou_media.json", "pan_guangya.json", "github_feedback_token",
    "engine-auth.json", "catvod.local.json", "local-admin-token",
)
_SECRET_NAME_RE = re.compile(
    r"(cookie|token|secret|credential|passwd|password|\.key$|\.pem$)",
    re.IGNORECASE)


def tighten_state_permissions(state_dir) -> dict:
    """启动/部署时收紧 state 权限，防升级还原后回退到宽权限。

    只动 state 目录本身（700）与已知秘密文件（600，含 *cookie*/*token*
    类命名）；其余缓存文件不动，避免误伤侧车进程。失败逐项忽略并计数。
    """
    root = Path(state_dir)
    done = {"dir": 0, "files": 0, "failed": 0}
    try:
        if root.is_dir():
            os.chmod(root, 0o700)
            done["dir"] = 1
    except OSError:
        done["failed"] += 1
    names = set(SECRET_STATE_FILES)
    try:
        for entry in root.iterdir():
            if entry.is_file() and _SECRET_NAME_RE.search(entry.name):
                names.add(entry.name)
    except OSError:
        pass
    for name in sorted(names):
        p = root / name
        try:
            if p.is_file():
                os.chmod(p, 0o600)
                done["files"] += 1
        except OSError:
            done["failed"] += 1
    return done


# ---------------------------------------------------------------- titles 剥离

_SHARE_SECRET_KEYS = {"pwd", "password", "passcode", "share_pwd",
                      "share_password", "extract_code", "extraction_code"}
_SHARE_SECRET_PARAMS = {"pwd", "passcode", "password"}


def strip_share_secrets(obj):
    """对外返回 titles/brief 前剥离网盘分享提取码类字段与 URL 参数。

    内部落盘保留原值（转存解析需要 pwd，靠文件 600+目录 700 保护）；
    任何对外接口下发前走这里。返回新对象，不改原数据。
    """
    if isinstance(obj, dict):
        return {k: strip_share_secrets(v) for k, v in obj.items()
                if str(k).lower() not in _SHARE_SECRET_KEYS}
    if isinstance(obj, (list, tuple)):
        return [strip_share_secrets(v) for v in obj]
    if isinstance(obj, str) and ("pwd=" in obj or "passcode=" in obj):
        try:
            parts = urllib.parse.urlsplit(obj)
            if parts.scheme in ("http", "https") and parts.netloc:
                qs = [(k, v) for k, v in
                      urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
                      if k.lower() not in _SHARE_SECRET_PARAMS]
                return urllib.parse.urlunsplit(
                    parts._replace(query=urllib.parse.urlencode(qs)))
        except Exception:
            return obj
    return obj
