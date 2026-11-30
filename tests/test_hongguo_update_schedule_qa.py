"""红果容器版本自动检查（6h 周期，只检查不升级）的契约用例。

背景：`check_update()` 与"发现新版本"的提醒字段都已存在（`hongguo_deploy.status()`
带 `update` 快照、管理页已有按钮/文案），缺的只是"没人点按钮就永远不检查"。
本批只加周期检查 + 日志 + snapshot 刷新，**不做自动升级**。

约定（架构 2026-11-27 14:00 口径）：
  1) 间隔读 `HONGGUO_UPDATE_CHECK_S`，默认 21600 秒，`<=0` 关闭（不创建任务）；
  2) 首查前 `sleep(min(120, interval))`，避免与启动预热抢网络；
  3) 每轮失败只一条 warning（不刷屏），明细由 `check_update` 自己落 `update-status.json`；
  4) 关停时 `cancel()` 之后必须 `await`（`suppress(CancelledError)`），否则退出后仍有轮次；
  5) 公开构建 strip 后 `hongguo_deploy` 可能不存在 → `except ImportError` 跳过，不许炸启动。

实现位置固定为 `app.py` 的 `lifespan`（任务挂在 `app.state.hongguo_update_task`）。
"""
import ast
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(os.environ.get("FNM_REPO_ROOT") or Path(__file__).resolve().parents[1])
APP = ROOT / "proxy" / "app.py"


def _lifespan_tree():
    tree = ast.parse(APP.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "lifespan":
            return node
    raise AssertionError("app.py 里找不到 async def lifespan(app: FastAPI)")


def _text(node):
    return ast.get_source_segment(APP.read_text(encoding="utf-8"), node) or ""


class HongguoUpdateScheduleTests(unittest.TestCase):
    def setUp(self):
        self.src = APP.read_text(encoding="utf-8")
        self.life = _lifespan_tree()

    def test_interval_defaults_to_six_hours_and_is_env_overridable(self):
        seg = _text(self.life)
        self.assertIn("HONGGUO_UPDATE_CHECK_S", seg,
                      "周期检查必须可通过 HONGGUO_UPDATE_CHECK_S 配置")
        self.assertIn("21600", seg, "默认间隔必须是 6 小时（21600s）")
        self.assertRegex(seg, r"except\s*\(TypeError,\s*ValueError\)",
                         "环境变量解析失败必须回落默认值，不得抛错")

    def test_non_positive_interval_disables_task(self):
        calls = [n for n in ast.walk(self.life)
                 if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                 and n.func.attr == "create_task"]
        guarded = [n for n in calls
                   if any(isinstance(p, ast.If) and "_hg_check_interval" in _text(p) for p in ast.walk(self.life)
                   if isinstance(p, ast.If) and n in list(ast.walk(p)))]
        self.assertTrue(calls, "lifespan 必须创建周期任务")
        self.assertTrue(guarded,
                        "create_task 必须在 `_hg_check_interval > 0` 分支内（<=0 关闭，不建任务）")
        self.assertIn("hongguo_update_task = None", _text(self.life),
                      "关闭分支必须显式把 app.state.hongguo_update_task 置 None")

    def test_import_guard_skips_on_stripped_build(self):
        seg = _text(self.life)
        self.assertIn("import hongguo_deploy", seg, "必须导入 hongguo_deploy")
        self.assertRegex(seg, r"except\s+ImportError", "公开构建缺模块时必须 except ImportError 跳过")
        imp = seg.index("except ImportError")
        task_call = seg.index("hongguo_update_task = asyncio.create_task")
        self.assertLess(imp, task_call, "导入保护必须早于建任务")

    def test_failure_logs_one_warning_per_round(self):
        warns = [n for n in ast.walk(self.life)
                 if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                 and n.func.attr == "warning"
                 and n.args and isinstance(n.args[0], ast.Constant)
                 and "hongguo update auto-check failed" in str(n.args[0].value)]
        self.assertEqual(len(warns), 1,
                         "每轮失败只许一条 warning（不刷屏），实得 %d 条" % len(warns))
        self.assertIn("CancelledError", _text(self.life),
                      "循环内必须把 CancelledError 与其他异常分开处理")

    def test_shutdown_cancels_and_awaits(self):
        seg = _text(self.life)
        self.assertIn("hongguo_update_task", seg)
        self.assertRegex(seg, r"\.cancel\(\)")
        self.assertRegex(seg, r"suppress\(asyncio\.CancelledError\)[\s\S]{0,120}await",
                         "cancel 之后必须 await 该任务（suppress CancelledError），否则退出后仍有轮次")
        self.assertIn("await _hg_update_task", seg, "必须 await 被取消的任务句柄")


if __name__ == "__main__":
    unittest.main()
