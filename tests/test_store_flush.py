"""标题持久化快照与并发写入的交错回归。"""
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import store as storemod


class StoreFlushRaceTests(unittest.TestCase):
    def test_write_after_snapshot_is_not_cleared_by_older_flush(self):
        with tempfile.TemporaryDirectory(prefix="store-flush-") as folder:
            state = Path(folder) / "titles.json"
            with patch.object(storemod, "_STATE", state):
                store = storemod.Store()
                store._closing = True
                with patch.object(store, "_ensure_writer", lambda: None):
                    store.remember_merged([{
                        "guid": "old", "title": "旧片", "locator": {},
                        "lines": {"youku::m3u8": [{"title": "正片"}]},
                    }])
                    original_snapshot = store._snapshot_capped

                    def snapshot_then_new_write():
                        snapshot = original_snapshot()
                        # 模拟另一线程在快照之后、原子替换之前写入新线路。
                        with store._lock:
                            store._titles["new"] = {
                                "guid": "new", "title": "新片", "locator": {},
                                "lines": {"new-cms::m3u8": [{"title": "正片"}]},
                            }
                            store._orig["new"] = "new-id"
                            store._dirty = True
                        return snapshot

                    store._snapshot_capped = snapshot_then_new_write
                    self.assertTrue(store._flush_now())
                    self.assertTrue(store._dirty, "快照后的新写入不能被旧flush清脏")
                    store._snapshot_capped = original_snapshot
                    self.assertTrue(store._flush_now())
                    self.assertFalse(store._dirty)

            saved = json.loads(state.read_text(encoding="utf-8"))["titles"]
            self.assertIn("new-cms::m3u8", saved["new"]["lines"])
            self.assertEqual(saved["new"]["title"], "新片")

    def test_pinned_wall_title_survives_snapshot_byte_cap(self):
        with tempfile.TemporaryDirectory(prefix="store-pin-") as folder:
            state = Path(folder) / "titles.json"
            with patch.object(storemod, "_STATE", state):
                store = storemod.Store()
                store._titles["wall-pinned"] = {
                    "guid": "wall-pinned", "title": "墙片", "lines": {}}
                store._orig["wall-pinned"] = "id"
                for n in range(80):
                    g = f"normal-{n:03d}"
                    store._titles[g] = {
                        "guid": g, "title": "普通片" + "x" * 80,
                        "lines": {}}
                    store._orig[g] = "id"
                store.pin_titles(["wall-pinned"])
                with patch.object(storemod, "_cache_cfg",
                                  return_value=(100, 2000, 0.0)):
                    titles, orig = store._snapshot_capped()
                self.assertIn("wall-pinned", titles,
                              "线路墙引用的 brief 不能被字节裁剪淘汰")
                self.assertIn("wall-pinned", orig)
                self.assertLess(len(titles), 80,
                                "测试必须真正触发字节上限裁剪")

    def test_snapshot_exception_keeps_batch_retryable(self):
        with tempfile.TemporaryDirectory(prefix="store-snapshot-error-") as folder:
            state = Path(folder) / "titles.json"
            with patch.object(storemod, "_STATE", state):
                store = storemod.Store()
                store._closing = True
                with patch.object(store, "_ensure_writer", lambda: None):
                    store.remember_merged([{
                        "guid": "old", "title": "旧片", "locator": {},
                        "lines": {"youku::m3u8": [{"title": "正片"}]},
                    }])
                original_snapshot = store._snapshot_capped

                def broken_snapshot():
                    raise TypeError("Object of type set is not JSON serializable")

                store._snapshot_capped = broken_snapshot
                self.assertFalse(store._flush_now())
                self.assertTrue(store._dirty, "快照异常不能丢失待写入批次")
                store._snapshot_capped = original_snapshot
                self.assertTrue(store._flush_now())
                self.assertFalse(store._dirty)
            self.assertIn("old", json.loads(state.read_text(encoding="utf-8"))["titles"])

    def test_close_waits_for_inflight_flush_and_persists_latest_snapshot(self):
        with tempfile.TemporaryDirectory(prefix="store-close-race-") as folder:
            state = Path(folder) / "titles.json"
            with patch.object(storemod, "_STATE", state):
                store = storemod.Store()
                store._closing = True  # 防止本测试启动真实后台写线程
                with patch.object(store, "_ensure_writer", lambda: None):
                    store.remember_merged([{
                        "guid": "old", "title": "旧片", "locator": {},
                        "lines": {"youku::m3u8": [{"title": "正片"}]},
                    }])
                first_written = threading.Event()
                allow_replace = threading.Event()
                actual_replace = storemod.os.replace

                def controlled_replace(src, dst):
                    if threading.current_thread().name == "old-flush":
                        first_written.set()
                        self.assertTrue(allow_replace.wait(5), "旧flush替换必须可继续")
                    return actual_replace(src, dst)

                old_flush = threading.Thread(
                    target=store._flush_now, name="old-flush", daemon=True)
                with patch.object(storemod.os, "replace", side_effect=controlled_replace):
                    old_flush.start()
                    self.assertTrue(first_written.wait(5))
                    with patch.object(store, "_ensure_writer", lambda: None):
                        store.remember_merged([{
                            "guid": "new", "title": "新片", "locator": {},
                            "lines": {"new-cms::m3u8": [{"title": "正片"}]},
                        }])
                    closer = threading.Thread(target=store.close, daemon=True)
                    closer.start()
                    time.sleep(0.05)
                    # close不能越过旧flush写入相同.tmp；最终必须再写最新快照。
                    self.assertTrue(closer.is_alive())
                    allow_replace.set()
                    old_flush.join(5)
                    closer.join(5)
                self.assertFalse(old_flush.is_alive())
                self.assertFalse(closer.is_alive())
                self.assertFalse(store._dirty)
            saved = json.loads(state.read_text(encoding="utf-8"))["titles"]
            self.assertIn("old", saved)
            self.assertIn("new-cms::m3u8", saved["new"]["lines"])


if __name__ == "__main__":
    unittest.main()
