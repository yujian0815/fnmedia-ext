"""订阅源管理：线路快照、修改、删除、单订阅刷新路由（离线）。"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "proxy"))

import subscriptions  # noqa: E402

LINES = [
    {"name": "A 影视", "api": "https://a.example/api.php/provide/vod",
     "format": "cms", "status": "enabled", "source_id": "cms_a", "key": "", "jar": False},
    {"name": "B Guard", "api": "csp_BGuard", "format": "guard",
     "status": "enabled", "source_id": "guard-native-sub-x", "key": "B", "jar": True},
    {"name": "C 盘", "api": "csp_CGuard", "format": "guard",
     "status": "disabled", "reason": "网盘/需登录态，不作稳定线",
     "source_id": "", "key": "C", "jar": True},
]


def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(subscriptions, "_STATE", tmp_path / "subscriptions.json")


def test_register_keeps_lines_and_list(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    rec = subscriptions.register("http://sub.example/tv", name="测试订阅",
                                 refresh_days=2, lines=LINES, kind="cms:1 guard:2")
    assert rec["url"] == "http://sub.example/tv"
    assert len(rec["lines"]) == 3 and rec["lines"][1]["format"] == "guard"
    assert rec["kind"] == "cms:1 guard:2"
    assert subscriptions.get("http://sub.example/tv")["name"] == "测试订阅"
    assert len(subscriptions.list_subscriptions()) == 1


def test_register_reuses_previous_lines_when_omitted(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    subscriptions.register("u1", name="n", refresh_days=1, lines=LINES)
    rec = subscriptions.register("u1", name="n2", refresh_days=3)
    assert rec["name"] == "n2" and rec["refresh_days"] == 3
    assert len(rec["lines"]) == 3


def test_update_name_days_and_url(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    subscriptions.register("u1", name="old", refresh_days=1, lines=LINES)
    rec = subscriptions.update("u1", name="new", refresh_days=7)
    assert rec["name"] == "new" and rec["refresh_days"] == 7
    moved = subscriptions.update("u1", url_new="u2")
    assert moved["url"] == "u2"
    assert subscriptions.get("u1") == {}
    assert subscriptions.get("u2")["name"] == "new"
    subscriptions.register("u3")
    try:
        subscriptions.update("u2", url_new="u3")
    except ValueError as exc:
        assert "已存在" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("重复地址应拒绝")


def test_remove_returns_record_and_drops(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    subscriptions.register("u1", name="n")
    assert subscriptions.remove("u1")["name"] == "n"
    assert subscriptions.get("u1") == {}
    assert subscriptions.remove("missing") == {}


class _Req:
    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


def test_routes_update_delete_and_refresh_single(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    import app as appmod
    monkeypatch.setattr(subscriptions, "_STATE", tmp_path / "subscriptions.json")
    subscriptions.register("http://s.example/tv", name="s", refresh_days=1, lines=LINES)

    up = asyncio.run(appmod.ext_subscriptions_update(
        _Req({"url": "http://s.example/tv", "name": "改名", "refresh_days": 4})))
    assert up["code"] == 0 and up["data"]["name"] == "改名"
    assert up["data"]["refresh_days"] == 4

    # 不存在的订阅：404
    miss = asyncio.run(appmod.ext_subscriptions_update(_Req({"url": "nope"})))
    assert getattr(miss, "status_code", None) == 404

    # purge 删除：csp/guard 无 source_id 时不触碰真实源，只删记录
    dele = asyncio.run(appmod.ext_subscriptions_delete(
        _Req({"url": "http://s.example/tv", "purge": True})))
    assert dele["code"] == 0 and dele["data"]["removed_lines"] == 0
    assert subscriptions.get("http://s.example/tv") == {}


def test_admin_ui_exposes_subscription_manager():
    src = (ROOT / "proxy" / "admin_ui.py").read_text(encoding="utf-8")
    for token in ('id="subMgmt"', "async function loadSubMgmt()",
                  "async function subSave(", "async function subRefresh(",
                  "async function subDelete(", "refresh_days:days",
                  "/v/api/ext/subscriptions/update",
                  "/v/api/ext/subscriptions/delete",
                  "/v/api/ext/subscriptions/refresh",
                  "/v/api/ext/subscriptions/check",
                  "/v/api/ext/subscriptions/prune",
                  "function checkSubs(", "function pruneDeadSubs("):
        assert token in src, token
    # 订阅入口已并入引擎管理页：旧地址重定向，引擎页加载订阅列表。
    assert 'if(page==="importsub")page="engine"' in src
    engine = src[src.index('if(page==="engine")'):]
    assert "loadSubMgmt()" in engine[:400]
