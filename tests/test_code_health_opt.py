"""代码健康与热路径优化回归：缓存/单次解码/线程池/配置读取。"""
import asyncio
import json
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import app as appmod
import inject
import posterstore
import titleposter


class PosterHotPathTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        appmod._decode_tok.cache_clear()
        appmod._poster_tok_json.cache_clear()

    def test_poster_token_is_decoded_once_for_all_fields(self):
        tok = inject._poster_token({
            "u": "https://img.test/a.jpg", "p": "quark", "h": 1, "s": 2,
            "c": "16x9", "a": "https://img.test/alt.jpg",
            "t": "测试片", "y": "2026",
        })
        with patch.object(appmod, "b64d", wraps=appmod.b64d) as decoded:
            meta = appmod._poster_tok_meta(tok)
            crop = appmod._poster_tok_crop(tok)
            alt = appmod._poster_tok_alt(tok)
            parsed = appmod._decode_poster_tok(tok)
        self.assertEqual(meta, ("测试片", "2026"))
        self.assertEqual(crop, "16x9")
        self.assertEqual(alt, "https://img.test/alt.jpg")
        self.assertEqual(parsed[0], "https://img.test/a.jpg")
        self.assertEqual(parsed[1], "quark")
        self.assertEqual(decoded.call_count, 1,
                         "同一海报 token 在请求内应只解码一次")

    async def test_poster_fallback_renders_off_event_loop(self):
        loop_thread = threading.get_ident()
        seen = []

        def fake_render(title, year):
            seen.append(threading.get_ident())
            return b"\xff\xd8\xff\xe0placeholder"

        with patch.object(titleposter, "render", fake_render):
            resp = await appmod._poster_fallback_async("测试片", "2026")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.body, b"\xff\xd8\xff\xe0placeholder")
        self.assertTrue(seen)
        self.assertNotEqual(seen[0], loop_thread,
                            "Pillow 渲染不应阻塞事件循环线程")

    def test_supplied_etag_is_reused(self):
        st = posterstore.PosterStore(None)
        try:
            with patch.object(posterstore, "_etag",
                              side_effect=AssertionError("重复计算 etag")):
                st.schedule_put("k", "image/jpeg", b"data", etag='"known"')
            self.assertEqual(st.memory_get("k")[2], '"known"')
        finally:
            st.close()


class ConfigReadHotPathTests(unittest.TestCase):
    def test_flag_helpers_use_peek_not_deep_copy(self):
        fake = {"hot_library_enabled": False,
                "catalog_library_enabled": False}
        with patch.object(appmod.config, "peek", return_value=fake), \
                patch.object(appmod.config, "get",
                             side_effect=AssertionError("热路径不应深拷贝配置")):
            self.assertFalse(appmod.charts_enabled())
            self.assertFalse(appmod.catalog_enabled())


if __name__ == "__main__":
    unittest.main()
