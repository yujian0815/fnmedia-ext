"""固定线路由 media/video 真实 URL 哈希恢复的独立回归。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import store as storemod


def episode(source: str, number: int) -> dict:
    return {
        "title": f"第{number:02d}集",
        "url": f"https://{source}.test/{number}.m3u8?token=FIXED-SECRET",
        "direct": True,
    }


class StoreFixedLineRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state_patch = patch.object(
            storemod, "_STATE", Path(self.temp.name) / "titles.json")
        self.state_patch.start()
        self.addCleanup(self.state_patch.stop)
        self.store = storemod.Store()
        self.store._closing = True
        self.writer_patch = patch.object(self.store, "_ensure_writer", lambda: None)
        self.writer_patch.start()
        self.addCleanup(self.writer_patch.stop)
        self.addCleanup(self.store.close)
        self.lines = {
            source: [episode(source.split("::", 1)[0], number)
                     for number in range(1, 4)]
            for source in ("alpha::m3u8", "beta::m3u8")
        }
        self.store.remember_merged([{
            "guid": "og-fixed", "title": "固定线测试片", "year": "2026",
            "type_name": "电视剧", "direct": True, "lines": self.lines,
        }])
        self.ep_g = storemod.episode_guid("og-fixed", "", 0)

    def test_episode_media_and_video_hashes_are_fixed_without_query(self):
        for make_hash in (storemod.ep_media_guid, storemod.ep_video_guid):
            with self.subTest(hasher=make_hash.__name__):
                mg = make_hash(self.ep_g, "alpha::m3u8")
                target = self.store.recover_fixed_line_target(mg)
                self.assertIsNotNone(target)
                self.assertTrue(target["_fixed_line"])
                self.assertEqual(target["kind"], "episode")
                self.assertEqual(target["online_guid"], "og-fixed")
                self.assertEqual(target["line"], "alpha::m3u8")
                self.assertEqual(target["index"], 0)
                self.assertEqual(target["url"], self.lines["alpha::m3u8"][0]["url"])

                # 通用解析行为保持原样；只有固定线专用入口附门禁标记。
                ordinary = self.store.resolve_media_guid(mg)
                self.assertIsNotNone(ordinary)
                self.assertNotIn("_fixed_line", ordinary)

    def test_episode_explicit_valid_line_and_index_switch_without_fallback(self):
        mg = storemod.ep_media_guid(self.ep_g, "alpha::m3u8")
        switched = self.store.recover_fixed_line_target(
            mg, line="beta::m3u8", index=1)
        self.assertIsNotNone(switched)
        self.assertTrue(switched["_fixed_line"])
        self.assertEqual(switched["line"], "beta::m3u8")
        self.assertEqual(switched["index"], 1)
        self.assertEqual(switched["url"], self.lines["beta::m3u8"][1]["url"])

        mapped_index = self.store.recover_fixed_line_target(mg, index=2)
        self.assertIsNotNone(mapped_index)
        self.assertEqual(mapped_index["line"], "alpha::m3u8")
        self.assertEqual(mapped_index["index"], 2)
        self.assertEqual(mapped_index["url"], self.lines["alpha::m3u8"][2]["url"])

        # _ep_resolve 的普通行为会回退默认线；固定线恢复必须拒绝这种冒充。
        ordinary = self.store.get_episode_target(self.ep_g, "missing::m3u8")
        self.assertEqual(ordinary["line"], "alpha::m3u8")
        self.assertIsNone(self.store.recover_fixed_line_target(
            mg, line="missing::m3u8"))
        self.assertIsNone(self.store.recover_fixed_line_target(mg, index=99))

    def test_title_hashes_require_explicit_valid_line(self):
        for make_hash in (storemod.media_guid, storemod.video_guid):
            with self.subTest(hasher=make_hash.__name__):
                mg = make_hash("og-fixed")
                self.assertIsNone(self.store.recover_fixed_line_target(mg))
                target = self.store.recover_fixed_line_target(
                    mg, line="beta::m3u8", index=2)
                self.assertIsNotNone(target)
                self.assertTrue(target["_fixed_line"])
                self.assertEqual(target["kind"], "title")
                self.assertEqual(target["online_guid"], "og-fixed")
                self.assertEqual(target["line"], "beta::m3u8")
                self.assertEqual(target["index"], 2)
                self.assertEqual(target["url"], self.lines["beta::m3u8"][2]["url"])
                self.assertIsNone(self.store.recover_fixed_line_target(
                    mg, line="missing::m3u8"))

                ordinary = self.store.resolve_media_guid(mg)
                self.assertIsNotNone(ordinary)
                self.assertNotIn("_fixed_line", ordinary)

    def test_source_and_title_removal_invalidate_fixed_hashes(self):
        alpha_mg = storemod.ep_video_guid(self.ep_g, "alpha::m3u8")
        beta_mg = storemod.ep_video_guid(self.ep_g, "beta::m3u8")
        title_mg = storemod.video_guid("og-fixed")
        self.assertTrue(self.store.recover_fixed_line_target(alpha_mg)["_fixed_line"])
        self.assertEqual(self.store.remove_source("alpha"), 1)
        self.assertIsNone(self.store.recover_fixed_line_target(alpha_mg))
        self.assertIsNone(self.store.recover_fixed_line_target(
            title_mg, line="alpha::m3u8"))
        beta = self.store.recover_fixed_line_target(beta_mg)
        self.assertTrue(beta["_fixed_line"])
        self.assertEqual(beta["line"], "beta::m3u8")

        self.assertTrue(self.store.remove_title("og-fixed"))
        self.assertIsNone(self.store.recover_fixed_line_target(beta_mg))
        self.assertIsNone(self.store.recover_fixed_line_target(
            title_mg, line="beta::m3u8"))
        self.assertIsNone(self.store.recover_fixed_line_target("not-a-real-hash"))


if __name__ == "__main__":
    unittest.main()
