"""管理页反馈池接口：过滤采集池/PR、缓存与失败回退。"""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import app as appmod


def _issue(number, state="open", user="reporter", comments=0):
    return {"number": number, "title": f"问题 {number}", "state": state,
            "comments": comments, "updated_at": "2026-12-08T10:00:00Z",
            "html_url": f"https://github.com/yujian0815/fnmedia-ext/issues/{number}",
            "user": {"login": user}, "labels": [{"name": "feedback"}]}


class FeedbackHandledStateTests(unittest.TestCase):
    def test_ack_label_marks_issue_handled_while_still_open(self):
        issue = {**_issue(135), "labels": ["feedback", "主理鱼:已处理"]}
        self.assertTrue(appmod._feedback_handled(issue))
        payload = appmod._feedback_payload([issue, _issue(136)], 1.0, False)
        self.assertEqual(payload["data"]["pending"], 1)
        self.assertEqual([x["handled"] for x in payload["data"]["issues"]],
                         [True, False])

    def test_closed_issue_is_handled(self):
        self.assertTrue(appmod._feedback_handled(_issue(9, state="closed")))

    def test_plain_feedback_issue_stays_pending(self):
        self.assertFalse(appmod._feedback_handled(_issue(7)))


class FeedbackPoolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=appmod.app),
            base_url="https://media.example.com")
        self.addAsyncCleanup(self.client.aclose)
        appmod._FEEDBACK_CACHE.update(at=0.0, issues=[], error="")
        appmod._FEEDBACK_REFRESH_TASK = None
        appmod._FEEDBACK_SUBMIT_LAST.clear()
        token_patcher = patch.object(appmod, "_feedback_token", return_value="")
        token_patcher.start()
        self.addCleanup(token_patcher.stop)

    async def test_filters_pool_issue_and_pull_requests(self):
        sample = [_issue(131), _issue(7), _issue(8, state="closed"),
                  {**_issue(9), "pull_request": {"url": "x"}}]
        proc = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=json.dumps(sample), stderr="")
        with patch.object(appmod.subprocess, "run", return_value=proc):
            response = await self.client.get("/v/api/ext/feedback/list")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["code"], 0)
        data = payload["data"]
        self.assertEqual([x["number"] for x in data["issues"]], [7, 8])
        self.assertEqual(data["pending"], 1)
        self.assertFalse(data["stale"])
        self.assertIn("issues/131", data["pool"])

    async def test_token_passed_on_stdin_not_argv(self):
        sample = [_issue(7)]
        proc = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=json.dumps(sample), stderr="")
        token = "ghs_testtoken_1234567890"
        with patch.object(appmod, "_feedback_token", return_value=token), \
                patch.object(appmod.subprocess, "run", return_value=proc) as run:
            response = await self.client.get("/v/api/ext/feedback/list")
        self.assertEqual(response.status_code, 200)
        self.assertEqual([x["number"] for x in response.json()["data"]["issues"]],
                         [7])
        kwargs = run.call_args.kwargs
        self.assertIn("Authorization: Bearer " + token, kwargs["input"])
        self.assertNotIn(token, " ".join(run.call_args.args[0]))

    async def test_failure_returns_stale_cache(self):
        appmod._FEEDBACK_CACHE.update(
            at=time.time() - 300, issues=[_issue(12)], error="")
        with patch.object(appmod, "_feedback_fetch_sync",
                          side_effect=RuntimeError("offline")):
            response = await self.client.get(
                "/v/api/ext/feedback/list?force=1")
        payload = response.json()
        self.assertEqual(payload["code"], 0)
        self.assertTrue(payload["data"]["stale"])
        self.assertEqual(payload["data"]["issues"][0]["number"], 12)

    async def test_expired_cache_returns_old_then_refreshes(self):
        appmod._FEEDBACK_CACHE.update(
            at=time.time() - 300, issues=[_issue(12)], error="")
        with patch.object(appmod, "_feedback_fetch_sync",
                          return_value=[_issue(13)]) as fetch:
            response = await self.client.get("/v/api/ext/feedback/list")
            payload = response.json()
            self.assertEqual(payload["code"], 0)
            self.assertFalse(payload["data"]["stale"])
            self.assertEqual([x["number"] for x in payload["data"]["issues"]],
                             [12])
            for _ in range(50):
                if appmod._FEEDBACK_CACHE["issues"][0]["number"] == 13:
                    break
                await asyncio.sleep(0.01)
        self.assertTrue(fetch.called)
        self.assertEqual(appmod._FEEDBACK_CACHE["issues"][0]["number"], 13)

    async def test_failure_without_cache_returns_error(self):
        with patch.object(appmod, "_feedback_fetch_sync",
                          side_effect=RuntimeError("offline")):
            response = await self.client.get("/v/api/ext/feedback/list")
        payload = response.json()
        self.assertEqual(payload["code"], 1)
        self.assertEqual(payload["data"]["issues"], [])
        self.assertTrue(payload["data"]["stale"])

    async def test_submit_creates_issue_without_leaking_token(self):
        token = "ghp_" + "a" * 36
        seen = {}
        proc = subprocess.CompletedProcess(
            args=[], returncode=0, stderr="",
            stdout=json.dumps({"number": 132,
                               "html_url": "https://github.com/yujian0815/fnmedia-ext/issues/132"}))

        def fake_run(cmd, **kwargs):
            seen["argv"] = " ".join(str(x) for x in cmd)
            seen["cfg"] = kwargs.get("input", "")
            data_arg = cmd[cmd.index("--data-binary") + 1]
            self.assertTrue(data_arg.startswith("@"))
            path = data_arg[1:]
            seen["path"] = path
            seen["payload"] = json.loads(Path(path).read_text(encoding="utf-8"))
            return proc

        with patch.object(appmod, "_feedback_token", return_value=token), \
                patch.object(appmod.subprocess, "run", side_effect=fake_run):
            response = await self.client.post(
                "/v/api/ext/feedback/submit",
                json={"title": "播放失败：测试", "body": "打开影片后一直黑屏，请协助定位。",
                      "kind": "播放失败"})
        payload = response.json()
        self.assertEqual(payload["code"], 0)
        self.assertEqual(payload["data"]["number"], 132)
        self.assertEqual(seen["payload"]["labels"], ["feedback"])
        self.assertEqual(seen["payload"]["title"], "[管理台] 播放失败：测试")
        self.assertIn("管理台自动附加", seen["payload"]["body"])
        self.assertIn("播放失败", seen["payload"]["body"])
        self.assertIn("Authorization: Bearer " + token, seen["cfg"])
        self.assertNotIn(token, seen["argv"])
        self.assertNotIn("播放失败", seen["argv"])
        self.assertFalse(Path(seen["path"]).exists())
        self.assertEqual(appmod._FEEDBACK_CACHE["issues"][0]["number"], 132)

    async def test_submit_rejects_short_input(self):
        with patch.object(appmod.subprocess, "run") as run:
            response = await self.client.post(
                "/v/api/ext/feedback/submit",
                json={"title": "短", "body": "太短"})
        payload = response.json()
        self.assertEqual(payload["code"], 1)
        self.assertIn("标题", payload["msg"])
        self.assertFalse(run.called)

    async def test_submit_maps_github_permission_error(self):
        token = "ghp_" + "b" * 36
        proc = subprocess.CompletedProcess(
            args=[], returncode=0, stderr="",
            stdout=json.dumps({"message": "Resource not accessible by personal access token"}))
        with patch.object(appmod, "_feedback_token", return_value=token), \
                patch.object(appmod.subprocess, "run", return_value=proc):
            response = await self.client.post(
                "/v/api/ext/feedback/submit",
                json={"title": "媒体库加载失败", "body": "十个库都显示加载失败，请检查。"})
        payload = response.json()
        self.assertEqual(payload["code"], 1)
        self.assertIn("没有创建 Issue 权限", payload["msg"])
        self.assertNotIn(token, payload["msg"])

    async def test_submit_rate_limited(self):
        proc = subprocess.CompletedProcess(
            args=[], returncode=0, stderr="",
            stdout=json.dumps({"number": 133,
                               "html_url": "https://github.com/yujian0815/fnmedia-ext/issues/133"}))
        with patch.object(appmod, "_feedback_token", return_value="ghp_" + "c" * 36), \
                patch.object(appmod.subprocess, "run", return_value=proc) as run:
            first = await self.client.post(
                "/v/api/ext/feedback/submit",
                json={"title": "管理页卡顿", "body": "打开管理页后滚动明显掉帧。"})
            second = await self.client.post(
                "/v/api/ext/feedback/submit",
                json={"title": "管理页卡顿", "body": "打开管理页后滚动明显掉帧。"})
        self.assertEqual(first.json()["code"], 0)
        self.assertEqual(second.json()["code"], 1)
        self.assertIn("太频繁", second.json()["msg"])
        self.assertEqual(run.call_count, 1)


if __name__ == "__main__":
    unittest.main()
