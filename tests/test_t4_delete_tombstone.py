"""删除用户订阅里的 T4 源后，订阅刷新/插件升级不应再把它导回来。"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "proxy"))

import adfilter  # noqa: E402
import app as appmod  # noqa: E402
import config as configmod  # noqa: E402
import subscriptions  # noqa: E402
import t4  # noqa: E402
import tvbox  # noqa: E402

API = "http://t4.test/api/demo?token=test"
SUB_URL = "http://sub.test/tv.json"
NAME = "无用T4"


class _Req:
    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(configmod, "_STATE", tmp_path / "config.json")
    monkeypatch.setattr(subscriptions, "_STATE", tmp_path / "subscriptions.json")
    monkeypatch.setattr(appmod, "_schedule_routes_refresh", lambda: None)
    monkeypatch.setattr(adfilter, "merge_subscription_rules", lambda rules: 0)
    cfg = configmod.Config()
    monkeypatch.setattr(appmod, "config", cfg)
    return cfg


def _t4_line(sid: str) -> dict:
    return {"name": NAME, "api": API, "format": "t4", "status": "enabled",
            "source_id": sid, "key": "", "jar": False}


def _raw_site() -> dict:
    return {"type": 4, "key": "useless", "name": NAME, "api": API, "ext": None}


def _refresh(url: str, monkeypatch, site: dict | None = None):
    raw = site or _raw_site()

    async def fake_load(*args, **kwargs):
        return ([raw], 0, "", "", [])
    monkeypatch.setattr(tvbox, "load_subscription_full", fake_load)
    return asyncio.run(appmod.ext_import_subscription(
        _Req({"url": url, "refresh_days": 1})))


def test_source_delete_then_refresh_does_not_resurrect_t4(tmp_path, monkeypatch):
    cfg = _isolate(tmp_path, monkeypatch)
    ok, sid = cfg.add_t4_source(NAME, API)
    assert ok
    subscriptions.register(SUB_URL, name="我的订阅", refresh_days=1,
                           lines=[_t4_line(sid)])
    fp = subscriptions.line_fp({"name": NAME, "api": API})

    out = asyncio.run(appmod.ext_source_delete(_Req({"id": sid})))
    assert out["code"] == 0
    assert all(s.get("id") != sid for s in cfg.all_sources())
    assert subscriptions.blocked_fps(SUB_URL) == {fp}

    res = _refresh(SUB_URL, monkeypatch)
    assert res["code"] == 0
    assert res["data"]["t4"]["added"] == 0
    assert all(s.get("id") != sid for s in cfg.all_sources())
    # register() 重建订阅快照时必须保留已删除指纹，否则下一次自动刷新会复活。
    assert subscriptions.blocked_fps(SUB_URL) == {fp}

    res2 = _refresh(SUB_URL, monkeypatch)
    assert res2["code"] == 0 and res2["data"]["t4"]["added"] == 0
    assert subscriptions.blocked_fps(SUB_URL) == {fp}


def test_subscription_line_delete_records_tombstone(tmp_path, monkeypatch):
    cfg = _isolate(tmp_path, monkeypatch)
    ok, sid = cfg.add_t4_source(NAME, API)
    assert ok
    line = _t4_line(sid)
    fp = subscriptions.line_fp({"name": NAME, "api": API})
    subscriptions.register(SUB_URL, name="我的订阅", refresh_days=1, lines=[line])

    out = asyncio.run(appmod.ext_subscriptions_line(
        _Req({"url": SUB_URL, "fp": fp, "action": "delete"})))
    assert out["code"] == 0
    assert out["data"]["removed"] == 1
    assert subscriptions.blocked_fps(SUB_URL) == {fp}
    assert subscriptions.find_line(SUB_URL, fp) == {}
    res = _refresh(SUB_URL, monkeypatch)
    assert res["code"] == 0 and res["data"]["t4"]["added"] == 0
    assert all(s.get("id") != sid for s in cfg.all_sources())


def test_engine_delete_dead_records_tombstone(tmp_path, monkeypatch):
    cfg = _isolate(tmp_path, monkeypatch)
    ok, sid = cfg.add_t4_source(NAME, API)
    assert ok
    subscriptions.register(SUB_URL, name="我的订阅", refresh_days=1,
                           lines=[_t4_line(sid)])
    fp = subscriptions.line_fp({"name": NAME, "api": API})
    out = asyncio.run(appmod.ext_source_delete_dead(
        _Req({"ids": [sid], "engine": True})))
    assert out["code"] == 0
    assert out["data"]["removed"] == 1
    assert subscriptions.blocked_fps(SUB_URL) == {fp}
    res = _refresh(SUB_URL, monkeypatch)
    assert res["code"] == 0 and res["data"]["t4"]["added"] == 0
    assert all(s.get("id") != sid for s in cfg.all_sources())


def test_refresh_migrates_previously_deleted_t4_to_tombstone(tmp_path, monkeypatch):
    """升级前已删除的 T4 没有墓碑；首次刷新应按快照缺失的源补记，不能复活。"""
    _isolate(tmp_path, monkeypatch)
    sid = t4.source_id(API, None)
    fp = subscriptions.line_fp({"name": NAME, "api": API})
    # 自动刷新后已存在的 T4 在线路快照里会被标成 duplicate，不能因此漏迁移。
    line = dict(_t4_line(sid), status="duplicate")
    subscriptions.register(SUB_URL, name="我的订阅", refresh_days=1,
                           lines=[line])

    res = _refresh(SUB_URL, monkeypatch)
    assert res["code"] == 0
    assert res["data"]["t4"]["added"] == 0
    assert subscriptions.blocked_fps(SUB_URL) == {fp}
    assert subscriptions.blocked_ids(SUB_URL) == {sid}

    res2 = _refresh(SUB_URL, monkeypatch)
    assert res2["code"] == 0 and res2["data"]["t4"]["added"] == 0


def test_cross_subscription_duplicate_line_not_tombstoned(tmp_path, monkeypatch):
    """跨订阅去重的线路归更早订阅所有，不应被当作用户删除而写墓碑。"""
    _isolate(tmp_path, monkeypatch)
    sid = t4.source_id(API, None)
    line = dict(_t4_line(sid), status="duplicate",
                dup_of={"url": "http://other.test/tv.json", "name": "其他订阅"},
                reason="与订阅「其他订阅」重复，已剔除")
    subscriptions.register(SUB_URL, name="我的订阅", refresh_days=1, lines=[line])

    res = _refresh(SUB_URL, monkeypatch)
    assert res["code"] == 0
    assert subscriptions.blocked_fps(SUB_URL) == set()
    assert subscriptions.blocked_ids(SUB_URL) == set()


def test_t4_source_id_tombstone_survives_line_rename(tmp_path, monkeypatch):
    cfg = _isolate(tmp_path, monkeypatch)
    ok, sid = cfg.add_t4_source(NAME, API)
    assert ok
    subscriptions.register(SUB_URL, name="我的订阅", refresh_days=1,
                           lines=[_t4_line(sid)])
    fp = subscriptions.line_fp({"name": NAME, "api": API})

    out = asyncio.run(appmod.ext_source_delete(_Req({"id": sid})))
    assert out["code"] == 0
    assert subscriptions.blocked_ids(SUB_URL) == {sid}

    renamed = dict(_raw_site(), name="改名后的T4")
    res = _refresh(SUB_URL, monkeypatch, site=renamed)
    assert res["code"] == 0 and res["data"]["t4"]["added"] == 0
    assert all(s.get("id") != sid for s in cfg.all_sources())
    # 指纹不同，但源 ID 命中墓碑时仍被拦住。
    assert subscriptions.blocked_fps(SUB_URL) == {fp}
