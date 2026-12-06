# -*- coding: utf-8 -*-
"""示例 Python 站源：标准 JSON 采集站（ffzy 接口）。

在管理页「Python 站源」里导入本文件即可试用。
约定：
  - 顶层可写常量；按需导出 home / category / detail / search / play 五个函数。
  - 每个函数第一个参数是 ctx，提供 ctx.get / ctx.post / ctx.join / ctx.decode。
  - 返回值与 drpy 一致：home 返回 {"class":[...]}，category/search 返回
    {"list":[...], "pagecount":n, "total":n}，detail 返回 {"list":[...]}，
    play 返回 {"url":"...", "header":{...}}。
  - 运行时是独立子进程：不允许 import os / subprocess / socket，
    单次调用默认 20s 超时，超时后进程被杀并自动重建。
"""

API = "https://api.ffzyapi.com/api.php/provide/vod/"

def _map(j, full=False):
    out = []
    for v in (j.get("list") or []):
        item = {
            "vod_id": str(v.get("vod_id")),
            "vod_name": v.get("vod_name") or "",
            "vod_pic": v.get("vod_pic") or "",
            "vod_remarks": v.get("vod_remarks") or "",
            "vod_year": str(v.get("vod_year") or ""),
            "type_name": v.get("type_name") or "",
        }
        if full:
            item["vod_play_from"] = v.get("vod_play_from") or ""
            item["vod_play_url"] = v.get("vod_play_url") or ""
            item["vod_content"] = v.get("vod_content") or ""
        out.append(item)
    return out

def home(ctx):
    j = ctx.get(API, params={"ac": "list"}).json()
    return {"class": [{"type_id": str(c.get("type_id")),
                       "type_name": c.get("type_name")}
                      for c in (j.get("class") or [])]}

def category(ctx, tid, pg, quick, extend):
    j = ctx.get(API, params={"ac": "detail", "t": tid, "pg": pg}).json()
    return {"list": _map(j), "pagecount": int(j.get("pagecount") or 1),
            "total": int(j.get("total") or 0)}

def detail(ctx, ids):
    j = ctx.get(API, params={"ac": "detail", "ids": ",".join(ids)}).json()
    return {"list": _map(j, full=True)}

def search(ctx, wd, quick, pg):
    j = ctx.get(API, params={"ac": "detail", "wd": wd, "pg": pg}).json()
    return {"list": _map(j)}

def play(ctx, flag, vid):
    j = ctx.get(API, params={"ac": "detail", "ids": vid}).json()
    lst = j.get("list") or []
    if not lst:
        return {"url": ""}
    v = lst[0]
    froms = (v.get("vod_play_from") or "").split("$$$")
    urls = (v.get("vod_play_url") or "").split("$$$")
    idx = froms.index(flag) if flag in froms else 0
    seg = urls[idx] if idx < len(urls) else ""
    first = seg.split("#")[0]
    url = first.split("$", 1)[1] if "$" in first else first
    return {"url": url, "header": {"Referer": API}}
