#!/usr/bin/env python3
"""订阅资源抓取的共享低层工具（仅服务 TVBox/订阅导入）。

唯一职责：
  - 读取用户为「拉取订阅资源」单独配置的 HTTP(S) 代理（订阅配置与 DRPY
    JavaScript 规则脚本）。播放、聚合搜索、CMS 探测等一律不用它，产品客户端始终
    trust_env=False 直连，避免误伤播放流量。
  - 统一构造带该代理（且仍 trust_env=False，不读系统 Clash 环境变量）的 httpx
    客户端；并提供 GitHub 原始域名的国内镜像候选，源站 NXDOMAIN/被墙时兜底。

此模块无任何专有逻辑，可进入公开构建（未配置代理时退化为直连）。
"""
from __future__ import annotations

from urllib.parse import urlparse

import httpx

import netutil

# 抓取订阅资源用的超时（多订阅与脚本下载可能较慢，给宽一些）
SUB_TIMEOUT = httpx.Timeout(25.0, connect=10.0)
_UA = "Mozilla/5.0 (Linux; Android 11) AppleWebKit/537.36"

# GitHub 原始 / 常见加速域名（这些域名在国内 NAS 上常 NXDOMAIN 或被墙）
_GH_HOSTS = ("raw.githubusercontent.com", "raw.kkgithub.com", "raw.bgithub.xyz",
             "raw.fastgit.org", "ghproxy.com")


def subscription_proxy() -> str:
    """当前订阅资源代理 URL（空串=直连）。惰性读取 config，避免循环导入。"""
    try:
        import config
        return str(config.config.peek().get("subscription_proxy") or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def _proxy_kwargs(px: str) -> dict:
    """按运行时 httpx 版本返回代理关键字。

    httpx <0.26 的 Client/AsyncClient 只接受 proxies=，0.26+ 改用 proxy= 且
    proxies= 被移除。配置了代理时必须命中正确参数名，否则 TypeError 会让
    fetch_first 等低层抓取静默全失败（DRPY 规则脚本走这里）。
    """
    if not px:
        return {}
    try:
        httpx.Client(trust_env=False, proxy=px)
        return {"proxy": px}
    except TypeError:
        return {"proxies": px}


def sub_client() -> httpx.Client:
    """同步客户端：仅用于拉取订阅资源。trust_env=False（不读系统代理），
    但显式应用用户配置的订阅代理。"""
    return httpx.Client(trust_env=False, verify=netutil.tls_verify(),
                        follow_redirects=True,
                        timeout=SUB_TIMEOUT, **_proxy_kwargs(subscription_proxy()))


def async_sub_client() -> httpx.AsyncClient:
    px = subscription_proxy()
    return httpx.AsyncClient(trust_env=False, verify=netutil.tls_verify(),
                             follow_redirects=True,
                             timeout=SUB_TIMEOUT, **_proxy_kwargs(px))


_GH_HOSTS_PATH = tuple(h + "/" for h in
                        ("raw.githubusercontent.com", "raw.kkgithub.com",
                         "raw.bgithub.xyz", "raw.fastgit.org", "github.com"))

_GH_PROXY_PREFIXES = (
    "https://ghproxy.net/", "http://ghproxy.net/",
    "https://gh-proxy.com/", "http://gh-proxy.com/",
    "https://ghfast.top/", "http://ghfast.top/",
    "https://ghproxy.com/", "http://ghproxy.com/",
    "https://mirror.ghproxy.com/", "https://ghproxy.cc/",
)


def _unwrap_github_proxy(url: str) -> tuple[str, bool]:
    """把 ghproxy/ghfast 包裹的 GitHub URL 还原成 raw 直链。

    TVBox 订阅里的 JS 规则常写成
    https://ghproxy.net/https://raw.githubusercontent.com/...
    旧候选生成只认 raw 域名，ghproxy.net 超时后直接失败。
    """
    for prefix in _GH_PROXY_PREFIXES:
        if url.startswith(prefix):
            inner = url[len(prefix):].lstrip("/")
            if inner.startswith(("http://", "https://")):
                return inner, True
            if "/" in inner:
                # gh-proxy.com/raw.githubusercontent.com/owner/repo/... 这种写法
                # inner 已经带主机名，不能再补一次 raw.githubusercontent.com，
                # 否则镜像候选全是 raw.githubusercontent.com/raw.githubusercontent.com/…
                # 的死链，只能回落到原包裹站（实测每个源多等 40 秒以上）。
                if inner.startswith(_GH_HOSTS_PATH):
                    return "https://" + inner, True
                return "https://raw.githubusercontent.com/" + inner, True
    return url, False


def _github_parts(url: str) -> tuple[str, str, str, str] | None:
    """解析 raw / github blob / jsdelivr 形态为 (owner, repo, branch, rest)。"""
    p = urlparse(url)
    host = (p.netloc or "").lower()
    parts = [seg for seg in p.path.split("/") if seg]
    if host in _GH_HOSTS and len(parts) >= 4:
        if parts[2] == "refs" and len(parts) >= 6 and parts[3] == "heads":
            return parts[0], parts[1], parts[4], "/".join(parts[5:])
        return parts[0], parts[1], parts[2], "/".join(parts[3:])
    if host in ("github.com", "www.github.com") and len(parts) >= 5 and parts[2] in ("blob", "raw"):
        return parts[0], parts[1], parts[3], "/".join(parts[4:])
    if host in ("cdn.jsdelivr.net", "gcore.jsdelivr.net", "fastly.jsdelivr.net") and len(parts) >= 3 and parts[0] == "gh":
        repo_branch = parts[2].split("@", 1)
        if len(repo_branch) == 2:
            return parts[1], repo_branch[0], repo_branch[1], "/".join(parts[3:])
    return None

def github_mirror_candidates(url: str) -> list[str]:
    """GitHub 原始/加速域名资源 → 可用候选；非 GitHub 只返回原 URL。

    顺序按实测可用性排：先还原 raw 直链，再 jsDelivr/gcore（国内通常最快），
    最后才是 ghproxy/ghfast 等包裹站。包裹站自己是故障点，不能只返回它。
    """
    raw_url, wrapped = _unwrap_github_proxy(url)
    out: list[str] = [raw_url] if wrapped else [url]
    try:
        parsed = _github_parts(raw_url)
        if parsed:
            owner, repo, branch, rest = parsed
            raw = f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/{rest}"
            for c in (
                raw,
                f"https://cdn.jsdelivr.net/gh/{owner}/{repo}@{branch}/{rest}",
                f"https://gcore.jsdelivr.net/gh/{owner}/{repo}@{branch}/{rest}",
                f"https://gh-proxy.com/{raw}",
                f"https://ghfast.top/{raw}",
                f"https://ghproxy.net/{raw}",
                f"https://raw.gitmirror.com/{owner}/{repo}/{branch}/{rest}",
                f"https://raw.kkgithub.com/{owner}/{repo}/{branch}/{rest}",
                f"https://raw.bgithub.xyz/{owner}/{repo}/{branch}/{rest}",
            ):
                if c not in out:
                    out.append(c)
    except Exception:  # noqa: BLE001
        pass
    if wrapped and url not in out:
        out.append(url)
    return out

def fetch_first(urls, *, want_zip: bool = False, timeout: float | None = None,
                connect: float = 10.0):
    """用订阅代理按顺序尝试一组 URL。返回 (bytes, 命中URL)；全失败返回 (None, 错误)。

    want_zip=True 时额外校验 zip(jar/apk) 魔数 PK。
    """
    last = ""
    for u in urls:
        try:
            kw = ({} if timeout is None
                  else {"timeout": httpx.Timeout(timeout, connect=min(connect, timeout))})
            kw.update(_proxy_kwargs(subscription_proxy()))
            with httpx.Client(trust_env=False, verify=netutil.tls_verify(),
                              follow_redirects=True, **kw) as cli:
                r = cli.get(u, headers={"User-Agent": _UA})
                r.raise_for_status()
                blob = r.content
            if not blob:
                last = f"空响应 @ {u}"
                continue
            if want_zip and blob[:2] != b"PK":
                last = f"非有效 jar(zip) @ {u}"
                continue
            return blob, u
        except Exception as exc:  # noqa: BLE001
            last = f"{type(exc).__name__} @ {u}"
            continue
    return None, last
