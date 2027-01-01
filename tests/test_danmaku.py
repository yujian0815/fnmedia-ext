"""弹幕可选组件（danmaku.py）单元测试。

不联网、不起 Node：外部依赖（HTTP 客户端、进程、安装）全部用 monkeypatch 替换，
只验证归一化、缓存、降级与配置接线这些我们自己写的逻辑。
"""
from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import config  # noqa: E402
import danmaku  # noqa: E402


@pytest.fixture(autouse=True)
def _isolated_cache(monkeypatch, tmp_path):
    """缓存目录指到临时目录：绝不能让测试写进真实 state/。"""
    monkeypatch.setattr(danmaku, "_cache_dir", lambda: tmp_path / "danmaku-cache")
    (tmp_path / "danmaku-cache").mkdir(exist_ok=True)
    danmaku._MEM.clear()
    yield
    danmaku._MEM.clear()


def test_not_installed_status_and_graceful_degrade(monkeypatch, tmp_path):
    monkeypatch.setattr(danmaku, "installed", lambda: False)
    monkeypatch.setattr(danmaku, "_external", lambda: False)
    st = danmaku.status()
    assert st["installed"] is False and st["running"] is False
    # 未安装时匹配直接降级，不抛异常、不阻塞
    m = asyncio.run(danmaku.match("庆余年", 2, 1))
    assert m["matched"] is False and m["episode_id"] == 0
    assert m["reason"] in ("service_unavailable", "no_match")


def test_file_name_formats():
    assert danmaku._file_name("庆余年", 2, 1) == "庆余年 S02E01"
    assert danmaku._file_name("庆余年", 0, 3) == "庆余年 E03"
    assert danmaku._file_name(" 庆余年 ", 0, 0) == "庆余年"


def test_external_base_overrides_local_port(monkeypatch):
    monkeypatch.setattr(config.config, "peek", lambda: {
        "danmaku_api_base": "http://10.0.0.5:9000/", "danmaku_port": 19321})
    assert danmaku.base_url() == "http://10.0.0.5:9000"
    monkeypatch.setattr(config.config, "peek", lambda: {"danmaku_api_base": "",
                                                       "danmaku_port": 20001})
    assert danmaku.base_url() == "http://127.0.0.1:20001"


def test_match_parses_and_caches(monkeypatch):
    monkeypatch.setattr(danmaku, "_external", lambda: True)
    monkeypatch.setattr(danmaku, "ensure_running", _always_true)
    calls = []

    async def fake_post(path, body, timeout=20.0):
        calls.append((path, body))
        return {"isMatched": True, "matches": [{
            "episodeId": 10168, "animeTitle": "庆余年 第二季", "episodeTitle": "第1集"}]}

    async def no_search(path, params=None, timeout=40.0):
        raise RuntimeError("search down")

    monkeypatch.setattr(danmaku, "_get", no_search)
    monkeypatch.setattr(danmaku, "_post", fake_post)
    m1 = asyncio.run(danmaku.match("庆余年", 2, 1))
    assert m1["matched"] is True and m1["episode_id"] == 10168
    assert calls[0][0] == "/api/v2/match" and calls[0][1]["fileName"] == "庆余年 S02E01"
    m2 = asyncio.run(danmaku.match("庆余年", 2, 1))  # 第二次命中磁盘缓存，不再请求
    assert m2.get("cached") is True and len(calls) == 1
    assert asyncio.run(danmaku.match("庆余年", 2, 1, refresh=True))["matched"] is True
    assert len(calls) == 2


def test_match_prefers_search_episode(monkeypatch):
    """search/episodes 的 episodeId 才是能取到评论的那个，优先于 /match。"""
    monkeypatch.setattr(danmaku, "_external", lambda: True)
    monkeypatch.setattr(danmaku, "ensure_running", _always_true)
    seen = {}

    async def fake_get(path, params=None, timeout=40.0):
        seen["path"] = path
        return {"animes": [
            {"animeTitle": "庆余年 第一季(2019)【国产剧】from tencent",
             "episodes": [{"episodeId": 10002, "episodeTitle": "【qq】 庆余年 第1集 开局"},
                          {"episodeId": 10003, "episodeTitle": "【qq】 庆余年 第2集 进京"}]},
            {"animeTitle": "庆余年 第二季(2024)【国产剧】from tencent",
             "episodes": [{"episodeId": 10048, "episodeTitle": "【qq】 庆余年第二季 第1集 范闲死讯"},
                          {"episodeId": 10049, "episodeTitle": "【qq】 庆余年第二季 第2集 假死"}]},
            {"animeTitle": "庆余年第一季 特别版(2024)【电视剧】from 360",
             "episodes": [{"episodeId": 10121, "episodeTitle": "【qq】 第1集"}]},
        ]}

    async def no_post(path, body, timeout=20.0):
        raise AssertionError("不应回退到 /match")

    monkeypatch.setattr(danmaku, "_get", fake_get)
    monkeypatch.setattr(danmaku, "_post", no_post)
    m = asyncio.run(danmaku.match("庆余年", 2, 1, refresh=True))
    assert seen["path"] == "/api/v2/search/episodes"
    assert m["matched"] is True and m["episode_id"] == 10048
    assert "第二季" in m["anime_title"]


def test_match_no_match(monkeypatch):
    monkeypatch.setattr(danmaku, "_external", lambda: True)
    monkeypatch.setattr(danmaku, "ensure_running", _always_true)

    async def fake_post(path, body, timeout=20.0):
        return {"isMatched": False, "matches": []}

    monkeypatch.setattr(danmaku, "_post", fake_post)
    m = asyncio.run(danmaku.match("完全不存在的片名XYZ", 1, 1))
    assert m == {"matched": False, "reason": "no_match", "episode_id": 0,
                 "file": "完全不存在的片名XYZ S01E01"}


def test_comments_normalizes_and_rejects_garbage(monkeypatch):
    monkeypatch.setattr(danmaku, "_external", lambda: True)
    monkeypatch.setattr(danmaku, "ensure_running", _always_true)

    async def fake_get(path, params=None, timeout=40.0):
        assert path == "/api/v2/comment/10168"
        assert params["format"] == "json"
        return {"count": 4, "comments": [
            {"cid": 1, "p": "12.50,1,16777215,[qq]", "m": " 前排 "},
            {"cid": 2, "p": "0.00,4,16711680,[qq]", "m": "底部"},
            {"cid": 3, "p": "bad", "m": "坏行"},
            {"cid": 4, "p": "1.00,1,0,[qq]", "m": ""},
        ]}

    monkeypatch.setattr(danmaku, "_get", fake_get)
    c = asyncio.run(danmaku.comments(10168))
    assert c["count"] == 2
    assert c["items"][0] == {"time": 12.5, "mode": 1, "color": 16777215, "text": "前排"}
    assert c["items"][1]["mode"] == 4 and c["items"][1]["color"] == 16711680
    # 第二次走内存缓存，不再请求
    assert asyncio.run(danmaku.comments(10168))["count"] == 2


def test_for_title_miss_returns_empty(monkeypatch):
    monkeypatch.setattr(danmaku, "_external", lambda: True)
    monkeypatch.setattr(danmaku, "ensure_running", _always_true)

    async def fake_post(path, body, timeout=20.0):
        return {"isMatched": False, "matches": []}

    monkeypatch.setattr(danmaku, "_post", fake_post)
    r = asyncio.run(danmaku.for_title("无此片", 1, 1))
    assert r["matched"] is False and r["items"] == [] and r["count"] == 0


async def _always_true():
    return True


def test_install_refuses_external_mode(monkeypatch):
    """填了外部实例就不该再装本地组件，避免装了闲置、端口白占。"""
    monkeypatch.setattr(danmaku, "_external", lambda: True)
    monkeypatch.setattr(danmaku, "installed", lambda: False)
    r = asyncio.run(danmaku.install())
    assert r["code"] == 400 and "外部实例" in r["msg"]


def test_install_autostarts_when_already_installed(monkeypatch):
    """已安装且自动启动开着：直接装=拉起，不需要再点启动，也不需要外部地址。"""
    monkeypatch.setattr(danmaku, "_external", lambda: False)
    monkeypatch.setattr(danmaku, "installed", lambda: True)
    monkeypatch.setattr(danmaku, "running", lambda: False)
    monkeypatch.setattr(danmaku, "_autostart_on", lambda: True)
    started = []
    monkeypatch.setattr(danmaku, "start", lambda: started.append(1) or {"code": 0})
    r = asyncio.run(danmaku.install())
    assert r["code"] == 0 and started == [1]


def test_config_defaults_and_whitelist():
    d = config.DEFAULTS
    assert d["danmaku_enabled"] is False        # 默认关闭：不装、不跑、不请求
    assert d["danmaku_autostart"] is True
    assert 1024 <= int(d["danmaku_port"]) <= 65535
    assert d["danmaku_api_base"] == ""
    src = (Path(__file__).resolve().parents[1] / "proxy" / "app.py").read_text(encoding="utf-8")
    for key in ("danmaku_enabled", "danmaku_autostart", "danmaku_port", "danmaku_api_base"):
        assert f'"{key}"' in src
    assert '"/v/api/ext/danmaku/status"' in src
    assert '"/v/api/ext/danmaku/search"' in src


def test_admin_ui_has_danmaku_card():
    import admin_ui
    html = admin_ui.ADMIN_HTML
    assert 'id="dmCard"' in html
    assert "window.dmTest" in html and "window.dmSave" in html
    # 弹幕只在播放器/播放设置页出现，且进入播放页会刷新状态
    assert "playback:()=>{playLoad();dmLoad();}" in html


def test_module_imports_without_network():
    """模块导入本身不得触网、不得起进程。"""
    assert danmaku.TARBALL_URL.startswith("https://codeload.github.com/")
    assert callable(danmaku.start) and callable(danmaku.stop)


def test_for_title_skips_candidate_without_comments(monkeypatch):
    """「…粤语版」先命中同名剧集（0 条评论）时，要继续试下一个候选。"""
    calls = []

    async def fake_get(path, params=None):
        calls.append(params.get("anime"))
        if params.get("anime").endswith("粤语版"):
            return {"animes": [{"animeTitle": "使徒行者2[粤语版]",
                                "episodes": [{"episodeId": 10070,
                                              "episodeTitle": "第1集"}]}]}
        return {"animes": [{"animeTitle": "使徒行者2：谍影行动",
                            "episodes": [{"episodeId": 10010,
                                          "episodeTitle": "正片"}]}]}

    async def fake_comments(eid):
        if int(eid) == 10010:
            return {"count": 2, "items": [{"time": 1, "mode": 1, "color": 0,
                                           "text": "hi"}]}
        return {"count": 0, "items": []}

    async def ok():
        return True

    monkeypatch.setattr(danmaku, "ensure_running", ok)
    monkeypatch.setattr(danmaku, "_get", fake_get)
    monkeypatch.setattr(danmaku, "comments", fake_comments)
    monkeypatch.setattr(danmaku, "_cache_read", lambda *a, **k: None)
    monkeypatch.setattr(danmaku, "_cache_write", lambda *a, **k: None)
    r = asyncio.run(danmaku.for_title("使徒行者2：谍影行动 粤语版", 1, 1))
    assert r["matched"] is True
    assert r["episode_id"] == 10010
    assert r["count"] == 2
    assert any(c.endswith("粤语版") for c in calls)
    assert len(calls) >= 2


def test_title_candidates_keep_subtitle_before_split():
    """「使徒行者2：谍影行动 粤语版」应先生成「使徒行者2：谍影行动」，而不是只留「使徒行者2」。"""
    cands = danmaku._title_candidates("使徒行者2：谍影行动 粤语版")
    assert cands[0] == "使徒行者2：谍影行动 粤语版"
    assert cands[1] == "使徒行者2：谍影行动"
    assert "使徒行者2" in cands


def test_aliases_parses_and_caches(monkeypatch, tmp_path):
    """豆瓣 suggest 的原名/译名会被收集并缓存，第二次不再联网。"""
    monkeypatch.setattr(danmaku, "_cache_dir", lambda: tmp_path)
    calls = {"n": 0}

    class FakeResp:
        def raise_for_status(self):
            pass

        def json(self):
            return [{"title": "碟中谍8：最终清算", "sub_title": "Mission: Impossible - The Final Reckoning"},
                    {"title": "碟中谍8", "sub_title": "碟中谍8"}]

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, params=None, headers=None):
            calls["n"] += 1
            return FakeResp()

    import httpx
    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)
    got = asyncio.run(danmaku.aliases("碟中谍8：最终清算"))
    assert "Mission: Impossible - The Final Reckoning" in got
    assert "碟中谍8：最终清算" not in got          # 与原名相同要剔除
    assert asyncio.run(danmaku.aliases("碟中谍8：最终清算")) == got
    assert calls["n"] == 1                        # 第二次走缓存


def test_for_title_uses_alias_when_candidates_empty(monkeypatch, tmp_path):
    """中文片名搜不到时，用别名（外文名）再搜一轮并拿到评论。"""
    monkeypatch.setattr(danmaku, "_external", lambda: True)
    monkeypatch.setattr(danmaku, "ensure_running", _always_true)
    monkeypatch.setattr(danmaku, "_cache_dir", lambda: tmp_path)

    async def fake_aliases(title):
        return ["Mission: Impossible - The Final Reckoning"]

    async def fake_get(path, params=None, timeout=40.0):
        anime = (params or {}).get("anime") or ""
        if anime.startswith("Mission"):
            return {"animes": [{"animeTitle": "碟中谍8：最终清算",
                                "episodes": [{"episodeId": 777, "episodeTitle": "第1集"}]}]}
        return {"animes": []}

    async def fake_comments(eid):
        if int(eid) == 777:
            return {"count": 2, "items": [{"time": 1.0, "text": "来了"}, {"time": 2.0, "text": "好看"}]}
        return {"count": 0, "items": []}

    async def no_post(path, body, timeout=20.0):
        raise AssertionError("别名已命中，不应回退 /match")

    monkeypatch.setattr(danmaku, "aliases", fake_aliases)
    monkeypatch.setattr(danmaku, "_get", fake_get)
    monkeypatch.setattr(danmaku, "_post", no_post)
    monkeypatch.setattr(danmaku, "comments", fake_comments)
    r = asyncio.run(danmaku.for_title("碟中谍8：最终清算", 0, 0, refresh=True))
    assert r["matched"] is True and r["episode_id"] == 777
    assert r["alias"] == "Mission: Impossible - The Final Reckoning"
    assert len(r["items"]) == 2


def test_for_title_stops_after_deadline(monkeypatch, tmp_path):
    """候选太多时不无限试：超过 6s 预算就带着空结果返回。"""
    monkeypatch.setattr(danmaku, "_external", lambda: True)
    monkeypatch.setattr(danmaku, "ensure_running", _always_true)
    monkeypatch.setattr(danmaku, "_cache_dir", lambda: tmp_path)
    tried = []

    async def fake_get(path, params=None, timeout=40.0):
        tried.append((params or {}).get("anime"))
        return {"animes": [{"animeTitle": "别的片", "episodes": [{"episodeId": 9, "episodeTitle": "第1集"}]}]}

    async def fake_comments(eid):
        return {"count": 0, "items": []}

    async def no_aliases(t):
        return []

    async def no_post(path, body, timeout=20.0):
        return {}

    clock = {"t": 0.0}
    real = danmaku.time.monotonic
    monkeypatch.setattr(danmaku.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(danmaku, "_get", fake_get)
    monkeypatch.setattr(danmaku, "comments", fake_comments)
    monkeypatch.setattr(danmaku, "aliases", no_aliases)
    monkeypatch.setattr(danmaku, "_post", no_post)

    async def run():
        # 每次取片名候选后把时钟推过 6s 预算
        task = asyncio.ensure_future(danmaku.for_title("甲：乙：丙：丁", 1, 1, refresh=True))
        return await task

    # 让 fake_get 推进时钟，模拟每个候选都很慢
    orig_get = fake_get

    async def slow_get(path, params=None, timeout=40.0):
        clock["t"] += 7.0
        return await orig_get(path, params, timeout)

    monkeypatch.setattr(danmaku, "_get", slow_get)
    r = asyncio.run(run())
    assert r["items"] == [] and len(tried) <= 2, tried
    monkeypatch.setattr(danmaku.time, "monotonic", real)


def test_pick_episode_uses_display_episode_title():
    """综艺按展示集号「第3期上」匹配，不能落到播放列表内部序号 E25。"""
    episodes = []
    for i in range(1, 26):
        episodes.append({"episodeId": 5000 + i, "episodeTitle": f"第{i}期"})
    episodes[2] = {"episodeId": 6003, "episodeTitle": "第3期上"}
    episodes[23] = {"episodeId": 6025, "episodeTitle": "第25期"}
    episodes.append({"episodeId": 6006, "episodeTitle": "第6期加更"})
    animes = [{"animeTitle": "现在就出发 第四季", "episodes": episodes}]
    got = danmaku._pick_episode(animes, "现在就出发", 4, 25, ep_title="第3期上")
    assert got and got["episode_id"] == 6003, got
    got_down = danmaku._pick_episode(animes, "现在就出发", 4, 25,
                                     ep_title="第3期下")
    assert got_down and got_down["episode_id"] != 6006


def test_part_marks_and_display_episode():
    assert danmaku._part_marks("第3期上") == {"上"}
    assert danmaku._part_marks("第3期下") == {"下"}
    assert danmaku._part_marks("第6期加更") == {"加更"}
    assert danmaku._part_marks("普通第3期") == set()


def test_match_display_episode_title_cache_separate(monkeypatch):
    monkeypatch.setattr(danmaku, "_external", lambda: True)
    monkeypatch.setattr(danmaku, "ensure_running", _always_true)
    calls = []

    async def fake_get(path, params=None, timeout=40.0):
        calls.append((params or {}).get("anime"))
        return {"animes": [{"animeTitle": "现在就出发 第四季", "episodes": [
            {"episodeId": 7001, "episodeTitle": "第3期上"},
            {"episodeId": 7002, "episodeTitle": "第3期下"},
            {"episodeId": 7025, "episodeTitle": "第25期"},
        ]}]}

    async def no_post(path, body, timeout=20.0):
        raise AssertionError("不应回退到 /match")

    monkeypatch.setattr(danmaku, "_get", fake_get)
    monkeypatch.setattr(danmaku, "_post", no_post)
    up = asyncio.run(danmaku.match("现在就出发", 4, 25, refresh=True, ep_title="第3期上"))
    down = asyncio.run(danmaku.match("现在就出发", 4, 25, refresh=True, ep_title="第3期下"))
    assert up["episode_id"] == 7001 and down["episode_id"] == 7002
    again = asyncio.run(danmaku.match("现在就出发", 4, 25, ep_title="第3期上"))
    assert again.get("cached") is True and again["episode_id"] == 7001
