#!/usr/bin/env python3
"""资源站取源的共享低层工具（聚合搜索 / 分类深翻 / 测速探测 / CMS 详情）。

职责：
  - 读取用户为「访问资源站」单独配置的 HTTP(S)/SOCKS5 代理（issue #30）。
    部分运营商直连资源站超时或被墙，挂代理后搜索结果与速度显著改善。
  - 支持三种代理模式（source_proxy_mode）：
      * "off" ：一律直连，忽略已配置代理；
      * "on"  ：所有取源请求都走代理；
      * "auto"：默认直连；当某个资源站主机直连发生**连接级失败**（连接被重置、
                超时、DNS 失败、TLS 握手失败等，而非正常的 HTTP 4xx/5xx）时，
                自动对该主机改用代理重试，并在本进程内记住它，其余站点保持直连。
  - 统一构造 trust_env=False（不读系统 Clash 环境变量）的 httpx 客户端。

不含任何专有逻辑，可进入公开构建。媒体播放（m3u8 / 分片）默认不走此代理，
以免增加代理带宽压力；需要时调用方可显式传 proxy。
"""
from __future__ import annotations

import asyncio
import contextlib
import functools
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx


def tls_verify(default: bool = True) -> bool:
    """TLS 证书校验策略：默认校验；仅显式 FNM_TLS_INSECURE=1 时关闭。

    FNM_TLS_INSECURE 只作为坏证书/自签环境下的显式逃生阀，默认不得关闭。
    """
    raw = os.environ.get("FNM_TLS_INSECURE")
    if raw is not None and str(raw).strip() != "":
        return str(raw).strip().lower() not in ("1", "true", "yes", "on")
    return bool(default)


# 阻塞式源适配器（例如需要同步 HTTP/RPC 的源）不能占用 asyncio 默认线程池：
# 默认池还负责 httpx 的 DNS/连接等异步底层工作，一旦被慢源排队占满，海报、
# 搜索和播放都会表现为 ConnectTimeout。独立小池把慢源等待隔离在自身内部。
_BLOCKING_SOURCE_EXECUTOR = ThreadPoolExecutor(
    max_workers=4, thread_name_prefix="blocking-source")


_PLAYBACK_EXECUTOR = ThreadPoolExecutor(max_workers=3, thread_name_prefix="fnm-play")


# Python 3.10 兼容：asyncio.timeout / timeout_at 自 3.11 起才提供。3.10 下
# 超时需同时可被 except TimeoutError 与 except asyncio.TimeoutError 捕获
# （3.11 起两者已合并为同一个类）。
if hasattr(asyncio, "timeout"):
    timeout = asyncio.timeout
    timeout_at = asyncio.timeout_at
else:
    class _CompatTimeoutError(TimeoutError, asyncio.TimeoutError):
        pass

    @contextlib.asynccontextmanager
    async def timeout(delay):
        if delay is None:
            yield
            return
        loop = asyncio.get_running_loop()
        task = asyncio.current_task()
        if task is None:
            raise RuntimeError("timeout() must be used inside a task")
        expired = False

        def _on_timeout():
            nonlocal expired
            expired = True
            task.cancel()

        handle = loop.call_later(max(0.0, float(delay)), _on_timeout)
        try:
            yield
        except asyncio.CancelledError:
            if not expired:
                raise
            raise _CompatTimeoutError from None
        finally:
            handle.cancel()

    @contextlib.asynccontextmanager
    async def timeout_at(when):
        if when is None:
            yield
            return
        loop = asyncio.get_running_loop()
        task = asyncio.current_task()
        if task is None:
            raise RuntimeError("timeout_at() must be used inside a task")
        expired = False

        def _on_timeout():
            nonlocal expired
            expired = True
            task.cancel()

        handle = loop.call_at(float(when), _on_timeout)
        try:
            yield
        except asyncio.CancelledError:
            if not expired:
                raise
            raise _CompatTimeoutError from None
        finally:
            handle.cancel()


async def run_playback_source(func, *args):
    """Keep synchronous playback RPCs independent of search workers and DNS."""
    return await asyncio.get_running_loop().run_in_executor(
        _PLAYBACK_EXECUTOR, functools.partial(func, *args))


async def run_blocking_source(func, *args):
    """在独立小线程池运行同步源适配器，避免饿死全局 asyncio 工作线程。"""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        _BLOCKING_SOURCE_EXECUTOR, functools.partial(func, *args))

try:
    from urllib.parse import urlsplit
except Exception:  # pragma: no cover
    urlsplit = None


# 连接级失败：这些异常意味着"根本没连上/被墙"，值得切换代理重试。
# HTTP 状态错误（4xx/5xx）不在其中——能连上只是业务/鉴权响应，换代理无意义。
_CONN_ERRORS = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.ReadTimeout,
    httpx.PoolTimeout,
    httpx.WriteTimeout,
    httpx.RemoteProtocolError,
    httpx.LocalProtocolError,
    httpx.ProxyError,
)

# auto 模式下"已确认需要代理"的主机集合，进程内共享（学习结果跨客户端复用）。
# 值为学习到的时间戳，用于定期复检（避免某站恢复直连后永远走代理）。
_proxy_hosts: dict[str, float] = {}
_LOCK = threading.RLock()
_RECHECK_SECONDS = 1800.0  # 已判定走代理的主机，30 分钟后允许再尝试一次直连


def source_proxy() -> str:
    """当前资源站代理 URL（空串=直连）。惰性读 config，避免循环导入。"""
    try:
        from config import config as _cfg
        return str(_cfg.get().get("source_proxy") or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def proxy_mode() -> str:
    """资源站代理模式：off / on / auto。"""
    try:
        from config import config as _cfg
        m = str(_cfg.source_proxy_mode() or "auto").strip().lower()
        return m if m in ("off", "on", "auto") else "auto"
    except Exception:  # noqa: BLE001
        return "auto"


def host_of(url: str | httpx.URL) -> str:
    try:
        u = url if isinstance(url, httpx.URL) else httpx.URL(url)
        return (u.host or "").lower()
    except Exception:  # noqa: BLE001
        try:
            return (urlsplit(str(url)).hostname or "").lower()
        except Exception:  # noqa: BLE001
            return ""


def host_needs_proxy(host: str) -> bool:
    """auto 模式学习结果：该主机是否已被判定为需要代理。"""
    if not host:
        return False
    with _LOCK:
        ts = _proxy_hosts.get(host)
        if ts is None:
            return False
        if time.time() - ts >= _RECHECK_SECONDS:
            # 到期复检：先摘除，给直连一次机会；仍失败会再次学习。
            _proxy_hosts.pop(host, None)
            return False
        return True


def mark_host_proxy(host: str) -> None:
    if host:
        with _LOCK:
            _proxy_hosts[host] = time.time()


def clear_proxy_hosts() -> None:
    """清空 auto 模式学习结果（管理页切换/排错用）。"""
    with _LOCK:
        _proxy_hosts.clear()


def _proxy_kwargs(px: str) -> dict:
    if not px:
        return {}
    # httpx >= 0.26 使用 proxy=；极旧版用 proxies=
    try:
        httpx.AsyncClient(proxy=px)
        return {"proxy": px}
    except TypeError:
        return {"proxies": px}


def _client_kwargs(timeout: float, follow_redirects: bool, verify: bool,
                   limits=None) -> dict:
    kw = {"follow_redirects": follow_redirects, "trust_env": False,
          "verify": verify, "timeout": timeout}
    if limits is not None:
        kw["limits"] = limits
    return kw


def async_client(*, timeout: float = 12.0, follow_redirects: bool = True,
                 verify: bool = True, px: str | None = None,
                 limits=None) -> httpx.AsyncClient:
    """构造访问资源站用的异步客户端。

    - px 显式给出（""或URL）时：按该值构造（兼容旧调用，不做自适应）；
    - px=None（默认）时：按配置的代理模式构造——off 直连、on 全走代理、
      auto 返回自适应客户端（直连失败按主机自动切代理）。
    """
    if px is not None:
        url = px.strip()
        return httpx.AsyncClient(
            **_client_kwargs(timeout, follow_redirects, verify, limits),
            **_proxy_kwargs(url))

    mode = proxy_mode()
    purl = source_proxy()
    if mode == "on" and purl:
        return httpx.AsyncClient(
            **_client_kwargs(timeout, follow_redirects, verify, limits),
            **_proxy_kwargs(purl))
    if mode != "auto" or not purl:
        # off，或 auto 但没配置代理：纯直连
        return httpx.AsyncClient(
            **_client_kwargs(timeout, follow_redirects, verify, limits))
    # auto 且已配置代理：自适应
    direct = httpx.AsyncClient(
        **_client_kwargs(timeout, follow_redirects, verify, limits))
    proxied = httpx.AsyncClient(
        **_client_kwargs(timeout, follow_redirects, verify, limits),
        **_proxy_kwargs(purl))
    return _AdaptiveAsyncClient(direct, proxied)


# ---------- 搜索/目录取源跨请求连接池（2026-12-22） ----------
# 此前每次搜索/分类拉取都新建 AsyncClient，冷搜索每源多一次 TCP+TLS
# 握手。pooled_async_client 按配置指纹（timeout/follow_redirects/
# verify/显式代理/代理模式+代理URL）分池复用底层 client（含 auto
# 自适应双 client）；配置变更 → 指纹变化 → 新池，旧池引用归零后关闭。
# 事件循环绑定：池键含 loop id，跨 loop 不复用（httpx 连接绑定 loop）。
# 失败降级：池化构造任何异常都回退普通 async_client，不改变搜索语义。
_POOL_LIMITS = None  # 惰性构造 httpx.Limits，避免导入期副作用
_POOLS: dict = {}
_POOLS_LOCK = threading.RLock()
_POOL_MAX = 16
_POOL_STATS = {"hits": 0, "misses": 0, "evicted": 0, "fallbacks": 0}


def _pool_enabled() -> bool:
    """总开关：环境变量一票关闭 > 配置开关 > unittest 默认关闭
    （避免用例间共享连接池互相污染；FNM_CLIENT_POOL_IN_TESTS=1 强制开）。"""
    if os.environ.get("FNM_DISABLE_CLIENT_POOL"):
        return False
    if "unittest" in sys.modules and \
            os.environ.get("FNM_CLIENT_POOL_IN_TESTS") != "1":
        return False
    try:
        from config import config as _cfg
        return bool(_cfg.get().get("search_client_pool_enabled", True))
    except Exception:  # noqa: BLE001
        return True


def _pool_limits():
    global _POOL_LIMITS
    if _POOL_LIMITS is None:
        _POOL_LIMITS = httpx.Limits(
            max_connections=128, max_keepalive_connections=32,
            keepalive_expiry=30.0)
    return _POOL_LIMITS


class _PoolEntry:
    __slots__ = ("client", "refs", "stale", "loop", "last_used")

    def __init__(self, client, loop):
        self.client = client
        self.refs = 0
        self.stale = False
        # 强引用 loop 本体：防 id 复用导致跨 loop 误命中已关闭 loop 的池。
        self.loop = loop
        self.last_used = time.monotonic()


class _PooledClient:
    """池化 client 的借用句柄：退出 with 只归还引用，不关闭底层连接。"""

    def __init__(self, entry: _PoolEntry):
        self._entry = entry
        self._released = False

    def __getattr__(self, name):
        return getattr(self._entry.client, name)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self._release()

    async def aclose(self) -> None:
        # 调用方按普通 client 语义 aclose 时只归还，不关池。
        await self._release()

    async def _release(self) -> None:
        if self._released:
            return
        self._released = True
        entry = self._entry
        close = False
        with _POOLS_LOCK:
            entry.refs = max(0, entry.refs - 1)
            entry.last_used = time.monotonic()
            if entry.stale and entry.refs == 0:
                close = True
                for k, v in list(_POOLS.items()):
                    if v is entry:
                        _POOLS.pop(k, None)
        if close:
            await _close_client(entry.client)


async def _close_client(client) -> None:
    try:
        await client.aclose()
    except Exception:  # noqa: BLE001
        pass


def _pool_fingerprint(timeout, follow_redirects, verify, px):
    if px is not None:
        proxy_part = ("px", px.strip())
    else:
        proxy_part = (proxy_mode(), source_proxy())
    return (float(timeout), bool(follow_redirects), bool(verify), proxy_part)


def pooled_async_client(*, timeout: float = 12.0,
                        follow_redirects: bool = True,
                        verify: bool = True, px: str | None = None):
    """跨请求复用的取源 client（搜索/分类/详情批量拉取用）。

    用法与 async_client 相同（async with ... as client），但退出时只
    归还引用。配置 search_client_pool_enabled=False 或构造失败时
    降级为普通 async_client。"""
    if not _pool_enabled():
        return async_client(timeout=timeout,
                            follow_redirects=follow_redirects,
                            verify=verify, px=px)
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return async_client(timeout=timeout,
                            follow_redirects=follow_redirects,
                            verify=verify, px=px)
    try:
        key = (id(loop), _pool_fingerprint(
            timeout, follow_redirects, verify, px))
        evict = []
        with _POOLS_LOCK:
            entry = _POOLS.get(key)
            if entry is not None and not entry.stale \
                    and entry.loop is loop and not loop.is_closed():
                entry.refs += 1
                entry.last_used = time.monotonic()
                _POOL_STATS["hits"] += 1
                return _PooledClient(entry)
            _POOL_STATS["misses"] += 1
            client = async_client(timeout=timeout,
                                  follow_redirects=follow_redirects,
                                  verify=verify, px=px,
                                  limits=_pool_limits())
            entry = _PoolEntry(client, loop)
            entry.refs = 1
            _POOLS[key] = entry
            # 有界：超限淘汰最久未用且无借用的池（有借用只标 stale）。
            while len(_POOLS) > _POOL_MAX:
                cand = min(
                    ((k, v) for k, v in _POOLS.items() if v is not entry),
                    key=lambda kv: kv[1].last_used, default=None)
                if cand is None:
                    break
                _POOLS.pop(cand[0], None)
                _POOL_STATS["evicted"] += 1
                if cand[1].refs == 0:
                    evict.append(cand[1].client)
                else:
                    cand[1].stale = True
        for c in evict:
            loop.create_task(_close_client(c))
        return _PooledClient(entry)
    except Exception:  # noqa: BLE001
        with _POOLS_LOCK:
            _POOL_STATS["fallbacks"] += 1
        return async_client(timeout=timeout,
                            follow_redirects=follow_redirects,
                            verify=verify, px=px)


def pool_stats() -> dict:
    with _POOLS_LOCK:
        return {**_POOL_STATS, "pools": len(_POOLS),
                "refs": sum(e.refs for e in _POOLS.values())}


async def aclose_pools() -> None:
    """关闭全部池化 client（进程退出/测试清理）。有借用的标 stale，
    归还时关闭；无借用的立即关闭。"""
    with _POOLS_LOCK:
        entries = list(_POOLS.values())
        _POOLS.clear()
    for e in entries:
        if e.refs == 0:
            await _close_client(e.client)
        else:
            e.stale = True


def sync_client(*, timeout: float = 12.0, follow_redirects: bool = True,
                verify: bool = True, px: str | None = None):
    """构造访问资源站用的同步客户端（测速/探测等同步场景）。

    auto 模式同样自适应：直连连接级失败时按主机自动切代理重试。
    """
    if px is not None:
        url = px.strip()
        return httpx.Client(**_client_kwargs(timeout, follow_redirects, verify),
                            **_proxy_kwargs(url))

    mode = proxy_mode()
    purl = source_proxy()
    if mode == "on" and purl:
        return httpx.Client(**_client_kwargs(timeout, follow_redirects, verify),
                            **_proxy_kwargs(purl))
    if mode != "auto" or not purl:
        return httpx.Client(**_client_kwargs(timeout, follow_redirects, verify))
    direct = httpx.Client(**_client_kwargs(timeout, follow_redirects, verify))
    proxied = httpx.Client(**_client_kwargs(timeout, follow_redirects, verify),
                           **_proxy_kwargs(purl))
    return _AdaptiveSyncClient(direct, proxied)


class _AdaptiveBase:
    """按主机在"直连/代理"两个底层客户端之间路由。

    - 已学习为需要代理的主机直接走代理；其余先走直连；
    - 直连抛出连接级异常时，学习该主机并用代理重试同一次请求；
    - 走代理请求需重新构造（httpx 的 Request 绑定在原 client 的 transport 上）。
    """

    def __init__(self, direct, proxied):
        self._direct = direct
        self._proxied = proxied
        self._closed = False

    @staticmethod
    def _host_of(request: httpx.Request) -> str:
        try:
            return (request.url.host or "").lower()
        except Exception:  # noqa: BLE001
            return ""

    def _is_conn_error(self, exc: BaseException) -> bool:
        if isinstance(exc, _CONN_ERRORS):
            # httpx 把 SSL/握手等包在 ConnectError 里；超时也算
            return True
        return False


class _AdaptiveAsyncClient(_AdaptiveBase):
    async def send(self, request: httpx.Request, *, stream: bool = False,
                   **kwargs) -> httpx.Response:
        host = self._host_of(request)
        use_proxy = bool(host) and host_needs_proxy(host)
        client = self._proxied if use_proxy else self._direct
        try:
            return await client.send(request, stream=stream, **kwargs)
        except Exception as exc:
            if use_proxy or stream or not self._is_conn_error(exc):
                raise
            # 直连连接级失败：学习该主机并改用代理重发同一次请求（重建请求对象，
            # 因为它绑定在原直连 transport 上）。
            mark_host_proxy(host)
            retry = self._rebuild(request)
            return await self._proxied.send(retry, stream=stream, **kwargs)

    @staticmethod
    def _rebuild(request: httpx.Request) -> httpx.Request:
        return httpx.Request(
            request.method, str(request.url),
            params=list(request.url.params.multi_items()),
            headers=request.headers.raw,
            content=request.content,
        )

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        for c in (self._direct, self._proxied):
            try:
                await c.aclose()
            except Exception:  # noqa: BLE001
                pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.aclose()

    # 便捷方法：build_request 委托直连 client 构造（send 时再按主机路由）。
    # 注意 timeout/extensions 属于 build_request（Request 级），不能传给 send。
    def build_request(self, *args, **kwargs) -> httpx.Request:
        return self._direct.build_request(*args, **kwargs)

    async def get(self, url, *, params=None, headers=None, timeout=None, **kw):
        req = self._direct.build_request(
            "GET", url, params=params, headers=headers, timeout=timeout)
        return await self.send(req)

    async def post(self, url, *, params=None, content=None, json=None,
                   headers=None, timeout=None, **kw):
        req = self._direct.build_request(
            "POST", url, params=params, content=content, json=json,
            headers=headers, timeout=timeout)
        return await self.send(req)


class _AdaptiveSyncClient(_AdaptiveBase):
    def send(self, request: httpx.Request, *, stream: bool = False, **kwargs):
        host = self._host_of(request)
        use_proxy = bool(host) and host_needs_proxy(host)
        client = self._proxied if use_proxy else self._direct
        try:
            return client.send(request, stream=stream, **kwargs)
        except Exception as exc:
            if use_proxy or stream or not self._is_conn_error(exc):
                raise
            mark_host_proxy(host)
            retry = httpx.Request(
                request.method, str(request.url),
                params=list(request.url.params.multi_items()),
                headers=request.headers.raw,
                content=request.content,
            )
            return self._proxied.send(retry, stream=stream, **kwargs)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for c in (self._direct, self._proxied):
            try:
                c.close()
            except Exception:  # noqa: BLE001
                pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def build_request(self, *args, **kwargs) -> httpx.Request:
        return self._direct.build_request(*args, **kwargs)

    def get(self, url, *, params=None, headers=None, timeout=None, **kw):
        req = self._direct.build_request("GET", url, params=params,
                                         headers=headers, timeout=timeout)
        return self.send(req)

    def post(self, url, *, params=None, content=None, json=None,
             headers=None, timeout=None, **kw):
        req = self._direct.build_request(
            "POST", url, params=params, content=content, json=json,
            headers=headers, timeout=timeout)
        return self.send(req)


def _strip_send_kw(kw: dict) -> dict:
    send_keys = {"extensions", "timeout"}
    return {k: v for k, v in kw.items() if k not in ("stream",) }


def _send_only_kw(kw: dict) -> dict:
    return {k: v for k, v in kw.items() if k in ("extensions", "timeout")}
