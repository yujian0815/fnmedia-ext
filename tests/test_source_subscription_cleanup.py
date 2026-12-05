"""CMS 源/订阅源一键检测后的批量清理路由（离线）。"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "proxy"))

import app as appmod  # noqa: E402
import subscriptions  # noqa: E402
import tvbox  # noqa: E402


class _Req:
    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


class _FakeConfig:
    def __init__(self, sources):
        self.sources = list(sources)

    def all_sources(self):
        return list(self.sources)

    def remove_source(self, sid):
        found = next((s for s in self.sources if s.get("id") == sid), None)
        if found is None:
            return False, "missing"
        self.sources = [s for s in self.sources if s.get("id") != sid]
        return True, "ok"


def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(subscriptions, "_STATE", tmp_path / "subscriptions.json")
    monkeypatch.setattr(appmod, "_schedule_routes_refresh", lambda: None)


def test_delete_dead_cms_only_accepts_pure_cms(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    fake = _FakeConfig([
        {"id": "cms-a", "name": "A", "api": "https://a.example/api.php", "enabled": True},
        {"id": "guard-x", "name": "G", "api": "guard://X", "guard": True},
    ])
    monkeypatch.setattr(appmod, "config", fake)
    out = asyncio.run(appmod.ext_source_delete_dead(
        _Req({"ids": ["cms-a", "guard-x", "missing"]})))
    assert out["code"] == 0
    data = out["data"]
    assert data["removed"] == 1
    assert data["removed_ids"] == ["cms-a"]
    assert set(data["skipped"]) == {"guard-x", "missing"}
    assert [s["id"] for s in fake.sources] == ["guard-x"]


def test_delete_dead_requires_ids(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    out = asyncio.run(appmod.ext_source_delete_dead(_Req({})))
    assert getattr(out, "status_code", None) == 400


def test_subscription_check_marks_valid_and_dead(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    subscriptions.register("http://ok.example/tv", name="ok")
    subscriptions.register("http://dead.example/tv", name="dead")

    async def fake_loader(url=None, text=None):
        if "dead" in str(url):
            raise RuntimeError("订阅根地址拉取失败：timeout")
        return [{"name": "A", "api": "https://a.example"}], 2, "", url, []

    monkeypatch.setattr(tvbox, "load_subscription_full", fake_loader)
    out = asyncio.run(appmod.ext_subscriptions_check(_Req({})))
    assert out["code"] == 0
    data = out["data"]
    assert data["total"] == 2 and data["alive"] == 1 and data["dead"] == 1
    by_url = {r["url"]: r for r in data["results"]}
    assert by_url["http://ok.example/tv"]["ok"] is True
    assert by_url["http://ok.example/tv"]["sites"] == 1
    assert by_url["http://dead.example/tv"]["ok"] is False
    assert "timeout" in by_url["http://dead.example/tv"]["error"]
    # 检测只读：订阅记录和线路不受影响。
    assert subscriptions.get("http://dead.example/tv")["name"] == "dead"


def test_subscription_prune_deletes_and_purges_lines(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    subscriptions.register("http://dead.example/tv", name="dead", lines=[
        {"format": "cms", "source_id": "cms-a"},
        {"format": "cms", "source_id": "cms-b"},
    ])
    fake = _FakeConfig([
        {"id": "cms-a", "name": "A", "api": "https://a.example"},
        {"id": "cms-b", "name": "B", "api": "https://b.example"},
    ])
    monkeypatch.setattr(appmod, "config", fake)
    out = asyncio.run(appmod.ext_subscriptions_prune(
        _Req({"urls": ["http://dead.example/tv", "http://missing/tv"], "purge": True})))
    assert out["code"] == 0
    data = out["data"]
    assert data["deleted"] == 1 and data["deleted_urls"] == ["http://dead.example/tv"]
    assert data["missing"] == ["http://missing/tv"]
    assert data["removed_lines"] == 2
    assert subscriptions.get("http://dead.example/tv") == {}
    assert fake.sources == []


def test_admin_ui_exposes_cleanup_controls():
    src = (ROOT / "proxy" / "admin_ui.py").read_text(encoding="utf-8")
    for token in ('id="srcCleanBtn"', "function cleanDeadSources(",
                  'id="subCheckBtn"', 'id="subPruneBtn"',
                  "function checkSubs(", "function pruneDeadSubs(",
                  "/v/api/ext/source/delete-dead",
                  "/v/api/ext/subscriptions/check",
                  "/v/api/ext/subscriptions/prune"):
        assert token in src, token
