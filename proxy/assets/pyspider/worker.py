#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Python 站源运行时 worker（独立子进程，JSONL 协议）。

主进程（proxy/pyspiders.py）按需拉起本进程，通过 stdin/stdout 逐行收发：

    <- {"id":"1","script":"/abs/site.py","method":"home","args":[]}
    -> {"id":"1","result":{...}}          成功
    -> {"id":"1","error":"ValueError: x"} 失败

用户脚本约定的五个入口（签名固定，args 由主进程按序展开）：

    def home(ctx)                                  -> {"class":[{"type_id","type_name"}]}
    def home_vod(ctx)                              -> {"list":[{...}]}
    def category(ctx, tid, pg, quick, extend)      -> {"list":[{...}],"pagecount":N}
    def detail(ctx, ids)                           -> {"list":[{...,"vod_play_url","vod_play_from"}]}
    def search(ctx, wd, quick, pg)                 -> {"list":[{...}]}
    def play(ctx, flag, id)                        -> {"url":"...","header":{...}}

脚本能做的事被刻意收窄：内置函数白名单、import 白名单、进程级资源上限。
需要联网时用 ctx，不要自己 import socket / subprocess。
"""
from __future__ import annotations

import base64
import gzip
import http.cookiejar
import inspect
import json
import os
import sys
import traceback
import types
import urllib.error
import urllib.parse
import urllib.request
import zlib

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/122.0 Safari/537.36")

# 允许脚本导入的模块（根包名）。其它一律拒绝，避免误用 os/subprocess/socket。
_ALLOWED_MODULES = {
    "re", "json", "time", "math", "random", "string", "hashlib", "base64",
    "binascii", "hmac", "struct", "codecs", "textwrap", "itertools",
    "functools", "collections", "datetime", "typing", "uuid", "html",
    "html.parser", "urllib.parse", "urllib.request", "urllib.error",
    "lxml", "bs4",  # 部分 TVBox 源用它们解析 HTML；解释器没装时正常抛 ImportError
    # TVBox 单文件 py 源的常见 import（requests/base 仍由内置替身接管）：
    # sys/os/io 几乎每个源都会用；concurrent.futures 用于并发拉集；
    # Crypto(pycryptodome)/pyquery 是源作者常用的解密与 HTML 解析库，
    # 服务端 venv 已随包安装。subprocess/socket/ctypes 仍然禁止。
    "sys", "os", "io", "traceback", "copy", "decimal", "queue",
    "threading", "concurrent.futures", "urllib", "Crypto", "pyquery",
}


class Response:
    """ctx.get/post 的返回对象（尽量贴近 requests 的用法）。"""

    def __init__(self, url: str, status: int, headers: dict, content: bytes):
        self.url = url
        self.status = status
        self.status_code = status
        self.headers = headers
        self.content = content or b""

    @property
    def ok(self) -> bool:
        return 200 <= int(self.status or 0) < 400

    @property
    def text(self) -> str:
        return _decode(self.content, self.headers)

    @property
    def encoding(self) -> str:
        return _guess_charset(self.content, self.headers)

    def json(self):
        return json.loads(self.text)

    def __repr__(self) -> str:  # pragma: no cover
        return "<Response %s %s>" % (self.status, self.url)


def _guess_charset(content: bytes, headers: dict) -> str:
    ct = ""
    for k, v in (headers or {}).items():
        if str(k).lower() == "content-type":
            ct = str(v)
            break
    low = ct.lower()
    if "charset=" in low:
        return low.split("charset=", 1)[1].split(";")[0].strip() or "utf-8"
    head = (content or b"")[:2048].lower()
    for mark, enc in ((b'charset="gb', "gbk"), (b"charset=gb", "gbk"),
                      (b'charset="utf-8', "utf-8"), (b"charset=utf-8", "utf-8")):
        if mark in head:
            return enc
    return "utf-8"


def _decode(content: bytes, headers: dict) -> str:
    enc = _guess_charset(content, headers)
    for cand in (enc, "utf-8", "gbk", "gb18030", "latin-1"):
        try:
            return (content or b"").decode(cand, errors="strict")
        except Exception:
            continue
    return (content or b"").decode("utf-8", errors="replace")


_OPENER = urllib.request.build_opener(
    urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))


class Ctx:
    """传给用户脚本的上下文：HTTP 客户端 + 常用小工具。"""

    def __init__(self, method: str = ""):
        self.method = method
        self.ua_value = _UA
        self.timeout = 12.0

    # ---- HTTP ----
    def get(self, url, params=None, headers=None, timeout=None, **_kw):
        return self._request("GET", url, params=params, headers=headers,
                             timeout=timeout)

    def post(self, url, data=None, json=None, headers=None, timeout=None, **_kw):
        return self._request("POST", url, params=None, headers=headers,
                             timeout=timeout, data=data, json_body=json)

    def _request(self, method, url, params=None, headers=None, timeout=None,
                 data=None, json_body=None):
        url = str(url or "").strip()
        if not url:
            raise ValueError("URL 为空")
        if params:
            qs = urllib.parse.urlencode(params)
            url = url + ("&" if "?" in url else "?") + qs
        hdrs = {"User-Agent": self.ua_value, "Accept": "*/*",
                "Accept-Encoding": "gzip, deflate"}
        for k, v in (headers or {}).items():
            if v is not None:
                hdrs[str(k)] = str(v)
        body = None
        if json_body is not None:
            body = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        elif data is not None:
            if isinstance(data, dict):
                body = urllib.parse.urlencode(data).encode()
                hdrs.setdefault("Content-Type",
                                "application/x-www-form-urlencoded")
            elif isinstance(data, str):
                body = data.encode("utf-8")
            else:
                body = data
        req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
        try:
            resp = _OPENER.open(req, timeout=float(timeout or self.timeout))
            raw = resp.read()
            return Response(resp.geturl(), resp.status, dict(resp.headers),
                            _ungzip(raw, resp.headers))
        except urllib.error.HTTPError as exc:
            raw = b""
            try:
                raw = exc.read()
            except Exception:
                pass
            return Response(exc.geturl(), exc.code, dict(exc.headers or {}),
                            _ungzip(raw, exc.headers))

    # ---- 小工具 ----
    def join(self, base: str, href: str) -> str:
        try:
            return urllib.parse.urljoin(base or "", href or "")
        except Exception:
            return href or ""

    def decode(self, data) -> str:
        """把 bytes / 乱码 str 按 gbk、utf-8 依次尝试解出来。"""
        if isinstance(data, bytes):
            return _decode(data, {})
        return str(data or "")


def _ungzip(raw: bytes, headers) -> bytes:
    enc = ""
    try:
        for k, v in dict(headers or {}).items():
            if str(k).lower() == "content-encoding":
                enc = str(v).lower()
                break
    except Exception:
        enc = ""
    if "gzip" in enc:
        try:
            return gzip.decompress(raw)
        except Exception:
            return raw
    if "deflate" in enc:
        try:
            return zlib.decompress(raw)
        except zlib.error:
            try:
                return zlib.decompress(raw, -zlib.MAX_WBITS)
            except Exception:
                return raw
    return raw


# ---------------- TVBox Python 源兼容层 ----------------
#
# TVBox 的 Python 源是 class Spider（继承 base.spider.Spider），入口为
# init / homeContent / homeVideoContent / categoryContent / detailContent /
# searchContent / playerContent。这里提供最小的 base.spider 与 requests 替身，
# 并把它们桥接到本站源的 home/category/detail/search/play 语义上，让 TVBox
# 源导入后可以直接分类、搜索、详情与播放。


class _ReqResponse(Response):
    """requests.Response 的最小替身。"""

    def raise_for_status(self):
        if not self.ok:
            raise RuntimeError("HTTP %s" % self.status)

    def iter_content(self, chunk_size=8192, **_kw):
        step = int(chunk_size or 8192)
        for i in range(0, len(self.content), step):
            yield self.content[i:i + step]

    def close(self):
        pass

    @property
    def apparent_encoding(self):
        return self.encoding


class _Session:
    """requests.Session 的最小替身：保持 headers/params/timeout 的默认值。"""

    def __init__(self):
        self.headers = {}
        self.cookies = {}
        self.verify = True
        self.params = {}
        self.timeout = 12.0
        self.proxies = {}
        self.trust_env = False

    def _req(self, method, url, **kw):
        hdrs = dict(self.headers or {})
        hdrs.update(kw.pop("headers", None) or {})
        params = kw.pop("params", None)
        if params is None:
            params = self.params or None
        timeout = kw.pop("timeout", None) or self.timeout
        data = kw.pop("data", None)
        json_body = kw.pop("json", None)
        for drop in ("verify", "allow_redirects", "stream", "proxies",
                     "cert", "auth", "files", "hooks"):
            kw.pop(drop, None)
        c = Ctx()
        c.timeout = float(timeout or 12.0)
        if str(method).upper() == "POST":
            return c.post(url, data=data, json=json_body, headers=hdrs)
        return c.get(url, params=params, headers=hdrs, timeout=timeout)

    def get(self, url, **kw):
        return self._req("GET", url, **kw)

    def post(self, url, **kw):
        return self._req("POST", url, **kw)

    def request(self, method, url, **kw):
        return self._req(str(method).upper(), url, **kw)

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _RequestException(Exception):
    pass


class _SpiderBase:
    """base.spider.Spider 的最小替身，补齐 TVBox 源常用的自省方法。"""

    def __init__(self, *a, **kw):
        self.extend = ""
        self.ctx = Ctx()
        self.headers = {"User-Agent": _UA}
        self.session = _Session()

    # ---- 生命周期 ----
    def init(self, extend=""):
        self.extend = extend or ""

    def destroy(self):
        pass

    # ---- 入口（子类覆盖）----
    def homeContent(self, filter=False):
        return {}

    def homeVideoContent(self):
        return {}

    def categoryContent(self, tid, pg, filter=False, extend=None):
        return {}

    def detailContent(self, ids):
        return {}

    def searchContent(self, key, quick=False, pg="1"):
        return {}

    def playerContent(self, flag, id, vipFlags=None):
        return {}

    def localProxy(self, param):
        return None

    # ---- 常用工具 ----
    def fetch(self, url, headers=None, timeout=None, **kw):
        hdrs = dict(self.headers or {})
        hdrs.update(headers or {})
        r = self.ctx.get(url, headers=hdrs, timeout=timeout)
        if kw.get("binary"):
            return r.content
        return r.content if kw.get("to_bytes") else r.text

    def post(self, url, data=None, headers=None, timeout=None, **kw):
        hdrs = dict(self.headers or {})
        hdrs.update(headers or {})
        r = self.ctx.post(url, data=data, json=kw.get("json"),
                          headers=hdrs, timeout=timeout)
        return r.text

    def getProxyUrl(self, *a, **kw):
        return ""

    def get_headers(self):
        return dict(self.headers or {})

    def log(self, msg):
        try:
            print(str(msg))
        except Exception:
            pass

    def getName(self):
        return self.__class__.__name__

    def getDependence(self):
        return []

    def isVideoFormat(self, url):
        return False

    def manualVideoCheck(self):
        return False


_STUB_MODULES: dict = {}


def _stub_modules() -> dict:
    """构造并缓存 requests / base.spider 替身模块（同时登记到 sys.modules）。"""
    if _STUB_MODULES:
        return _STUB_MODULES

    req = types.ModuleType("requests")
    req.get = lambda url, **kw: _Session().get(url, **kw)
    req.post = lambda url, **kw: _Session().post(url, **kw)
    req.request = lambda method, url, **kw: _Session().request(method, url, **kw)
    req.Session = _Session
    req.session = _Session
    req.Response = _ReqResponse
    req.ConnectionError = _RequestException
    req.Timeout = _RequestException
    req.RequestException = _RequestException
    exc = types.ModuleType("requests.exceptions")
    exc.RequestException = _RequestException
    exc.HTTPError = _RequestException
    exc.ConnectionError = _RequestException
    exc.Timeout = _RequestException
    req.exceptions = exc
    pkg = types.ModuleType("requests.packages")
    u3 = types.ModuleType("urllib3")
    u3.disable_warnings = lambda *a, **k: None
    pkg.urllib3 = u3
    req.packages = pkg

    base = types.ModuleType("base")
    base.__path__ = []
    spider_mod = types.ModuleType("base.spider")
    spider_mod.Spider = _SpiderBase
    base.spider = spider_mod

    mods = {"requests": req, "base": base, "base.spider": spider_mod}
    for name, mod in mods.items():
        sys.modules[name] = mod
    _STUB_MODULES.update(mods)
    return _STUB_MODULES


_TV_MAP = {
    "home": "homeContent",
    "home_vod": "homeVideoContent",
    "category": "categoryContent",
    "detail": "detailContent",
    "search": "searchContent",
    "play": "playerContent",
}
_SPIDER_CACHE: dict[str, tuple] = {}


def _arg_count(fn) -> int:
    """数一下已绑定方法的位置参数个数；-1 表示无法判断（按最全的签名调用）。"""
    try:
        params = list(inspect.signature(fn).parameters.values())
    except Exception:
        return -1
    n = 0
    for p in params:
        if p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD):
            return -1
        n += 1
    return n


def _tv_instance(path: str, g: dict, ext: str):
    """取（并缓存）脚本里的 Spider 实例，调用一次 init(ext)。"""
    cls = g.get("Spider")
    if not isinstance(cls, type):
        return None
    mtime = os.stat(path).st_mtime
    key = (mtime, ext)
    hit = _SPIDER_CACHE.get(path)
    if hit and hit[0] == key:
        return hit[1]
    try:
        inst = cls()
    except TypeError:
        inst = cls(ext)
    if not hasattr(inst, "ctx") or inst.ctx is None:
        inst.ctx = Ctx()
    if not getattr(inst, "headers", None):
        inst.headers = {"User-Agent": _UA}
    init = getattr(inst, "init", None)
    if callable(init):
        try:
            init(ext or "")
        except TypeError:
            try:
                init()
            except Exception:
                pass
    _SPIDER_CACHE[path] = (key, inst)
    return inst


def _tv_json(res):
    if isinstance(res, (bytes, bytearray)):
        res = res.decode("utf-8", errors="ignore")
    if isinstance(res, str):
        s = res.strip()
        if not s:
            return {}
        try:
            return json.loads(s)
        except Exception:
            return {}
    return res


def _tv_vod(v: dict) -> dict:
    out = dict(v)
    for dst, srcs in (("vod_id", ("vod_id", "id", "vodId")),
                      ("vod_name", ("vod_name", "name", "title")),
                      ("vod_pic", ("vod_pic", "pic", "vodPic")),
                      ("vod_remarks", ("vod_remarks", "remarks", "note"))):
        if not out.get(dst):
            for s in srcs:
                if v.get(s) not in (None, ""):
                    out[dst] = v[s]
                    break
    out["vod_id"] = str(out.get("vod_id") or "")
    out["vod_name"] = str(out.get("vod_name") or "")
    return out


def _tv_play(res) -> dict:
    res = _tv_json(res)
    if isinstance(res, str):
        return {"url": res, "header": {}}
    if not isinstance(res, dict):
        return {"url": str(res or ""), "header": {}}
    url = res.get("url") or res.get("playUrl") or ""
    header = res.get("header") or res.get("headers") or {}
    if isinstance(header, str):
        try:
            header = json.loads(header)
        except Exception:
            header = {}
    # parse=1：url 是 base64 编码的 JSON（TVBox 约定），解出真实地址与 header
    if str(res.get("parse")) == "1" and url and "://" not in str(url):
        try:
            raw = base64.b64decode(str(url) + "===")
            j = json.loads(raw.decode("utf-8", errors="ignore"))
            if isinstance(j, dict) and j.get("url"):
                url = j["url"]
                header = j.get("header") or header or {}
        except Exception:
            pass
    if not url:
        for k in ("content", "play_url", "m3u8"):
            if res.get(k):
                url = res[k]
                break
    return {"url": str(url or ""), "header": header or {}}


def _tv_norm(method: str, res):
    if method == "play":
        return _tv_play(res)
    res = _tv_json(res)
    if isinstance(res, list):
        res = {"list": res}
    if not isinstance(res, dict):
        return {}
    if method == "home":
        cls = res.get("class") or res.get("classes") or []
        out = []
        for c in cls:
            if isinstance(c, (list, tuple)) and len(c) == 2:
                c = {"type_id": c[0], "type_name": c[1]}
            if not isinstance(c, dict):
                continue
            tid = c.get("type_id", c.get("tid", c.get("id")))
            tn = c.get("type_name", c.get("name", c.get("title")))
            if tid in (None, ""):
                continue
            out.append({"type_id": str(tid), "type_name": str(tn or tid)})
        out_d = {"class": out}
        if isinstance(res.get("filters"), dict):
            out_d["filters"] = res["filters"]
        return out_d
    lst = res.get("list") or res.get("data") or res.get("vod_list") or []
    if not isinstance(lst, list):
        lst = []
    out_d = {"list": [_tv_vod(v) for v in lst if isinstance(v, dict)]}
    if method in ("category", "search"):
        for k in ("page", "pagecount", "limit", "total"):
            if res.get(k) not in (None, ""):
                try:
                    out_d[k] = int(res[k])
                except Exception:
                    out_d[k] = res[k]
        out_d.setdefault("pagecount", 1)
    return out_d


def _tv_call(inst, method: str, args: list, ext: str = ""):
    name = _TV_MAP.get(method, "")
    fn = getattr(inst, name, None) if name else None
    if not callable(fn):
        raise RuntimeError("脚本未实现 %s(ctx, ...) / %s()" % (method, name or method))
    a = list(args or [])
    n = _arg_count(fn)
    if method == "home":
        res = fn() if n == 0 else fn(False)
    elif method == "home_vod":
        res = fn()
    elif method == "category":
        tid = a[0] if len(a) > 0 else ""
        pg = a[1] if len(a) > 1 else 1
        extend = a[3] if len(a) > 3 and isinstance(a[3], dict) else {}
        if n == 1:
            res = fn(tid)
        elif n == 2:
            res = fn(tid, pg)
        elif n == 3:
            res = fn(tid, pg, False)
        else:
            res = fn(tid, pg, False, extend)
    elif method == "detail":
        raw = a[0] if a else ""
        vid = str(raw[0]) if isinstance(raw, (list, tuple)) and raw else str(raw or "")
        res = fn([vid])
    elif method == "search":
        key = a[0] if a else ""
        quick = bool(a[1]) if len(a) > 1 else False
        pg = a[2] if len(a) > 2 else 1
        if n == 1:
            res = fn(key)
        elif n == 2:
            res = fn(key, quick)
        else:
            res = fn(key, quick, pg)
    else:  # play
        flag = a[0] if a else ""
        vid = a[1] if len(a) > 1 else ""
        if n == 1:
            res = fn(vid)
        elif n == 2:
            res = fn(flag, vid)
        else:
            res = fn(flag, vid, [])
    return _tv_norm(method, res)


# ---------------- 受限执行环境 ----------------

_SAFE_BUILTIN_NAMES = (
    "abs", "all", "any", "ascii", "bin", "bool", "bytearray", "bytes",
    "callable", "chr", "dict", "divmod", "enumerate", "filter", "float",
    "format", "frozenset", "getattr", "hasattr", "hash", "hex", "id", "int",
    "isinstance", "issubclass", "iter", "len", "list", "map", "max", "min",
    "next", "object", "oct", "ord", "pow", "print", "range", "repr",
    "reversed", "round", "set", "setattr", "slice", "sorted", "str", "sum",
    "tuple", "type", "zip", "True", "False", "None", "NotImplemented",
    "Ellipsis", "Exception", "ValueError", "TypeError", "KeyError",
    "IndexError", "RuntimeError", "StopIteration", "ZeroDivisionError",
    "AttributeError", "ImportError", "NotImplementedError", "ArithmeticError",
    "LookupError", "OSError", "UnicodeDecodeError", "UnicodeEncodeError",
    "StopAsyncIteration", "AssertionError", "classmethod", "staticmethod",
    "property", "super", "__build_class__", "vars", "globals", "locals",
    "dir", "hash", "memoryview",
)


def _make_import():
    import builtins as _bi
    real_import = _bi.__import__

    def _safe_import(name, globals=None, locals=None, fromlist=(), level=0):
        root = str(name or "").split(".")[0]
        full = str(name or "")
        # TVBox 源固定 import requests / from base.spider import Spider：
        # 换成进程内的最小替身，脚本代码一个字都不用改。
        if root in ("requests", "base"):
            stubs = _stub_modules()
            target = stubs.get(full) or stubs.get(root)
            if target is not None:
                return target
        if full in _ALLOWED_MODULES or root in _ALLOWED_MODULES:
            return real_import(name, globals, locals, fromlist, level)
        raise ImportError("脚本不允许导入模块: %s" % name)

    return _safe_import


def _safe_builtins() -> dict:
    import builtins as _bi
    src = vars(_bi)
    out = {}
    for name in _SAFE_BUILTIN_NAMES:
        if name in src:
            out[name] = src[name]
    out["__import__"] = _make_import()
    return out


_MOD_CACHE: dict[str, tuple] = {}


def _load_script(path: str) -> dict:
    st = os.stat(path)
    hit = _MOD_CACHE.get(path)
    if hit and hit[0] == st.st_mtime:
        return hit[1]
    with open(path, "r", encoding="utf-8") as fh:
        src = fh.read()
    code = compile(src, path, "exec")
    g = {"__name__": "pysite", "__file__": path,
         "__builtins__": _safe_builtins()}
    exec(code, g)  # noqa: S102 - 脚本本身就是被执行的规则
    _MOD_CACHE[path] = (st.st_mtime, g)
    return g


_METHODS = ("home", "home_vod", "category", "detail", "search", "play")


def _dispatch(req: dict):
    script = str(req.get("script") or "")
    method = str(req.get("method") or "")
    if not os.path.isfile(script):
        raise RuntimeError("脚本不存在: %s" % script)
    g = _load_script(script)
    args = req.get("args") or []
    if not isinstance(args, list):
        args = [args]
    ext = str(req.get("ext") or "")
    fn = g.get(method)
    if not callable(fn):
        alt = "homeVod" if method == "home_vod" else ""
        fn = g.get(alt) if alt else None
    if callable(fn):
        return fn(Ctx(method), *args)
    # 自定义入口缺失时，按 TVBox 的 Spider 类约定桥接调用
    inst = _tv_instance(script, g, ext)
    if inst is not None:
        return _tv_call(inst, method, args, ext)
    raise RuntimeError("脚本未实现 %s(ctx, ...)，也不是 TVBox 的 Spider 类源" % method)


def main() -> int:
    for raw in sys.stdin:
        raw = (raw or "").strip()
        if not raw:
            continue
        cid = ""
        try:
            req = json.loads(raw)
            cid = str(req.get("id") or "")
            out = {"id": cid, "result": _dispatch(req)}
        except Exception as exc:  # noqa: BLE001 - 任何异常都必须回传而不是退出
            out = {"id": cid, "error": "%s: %s" % (type(exc).__name__, exc)}
            try:
                traceback.print_exc(file=sys.stderr)
            except Exception:
                pass
        try:
            sys.stdout.write(json.dumps(out, ensure_ascii=False, default=str) + "\n")
            sys.stdout.flush()
        except Exception as exc:  # noqa: BLE001
            sys.stdout.write(json.dumps(
                {"id": cid, "error": "结果无法序列化: %s" % exc}) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
