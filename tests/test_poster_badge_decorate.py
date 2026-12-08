"""posterbadge.decorate：裁切 + 角标一次完成，且不占用默认线程池。"""
from __future__ import annotations

import io
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import posterbadge
from PIL import Image


def _jpeg(w: int, h: int, color=(20, 20, 20)) -> bytes:
    im = Image.new("RGB", (w, h), color)
    buf = io.BytesIO()
    im.save(buf, format="JPEG")
    return buf.getvalue()


@unittest.skipUnless(posterbadge.available(), "Pillow 不可用")
class PosterDecorateTests(unittest.TestCase):
    def test_crop_then_badge_keeps_health_dot_inside(self):
        # 竖图先裁 16:9 再画右下健康点：旧实现先画后裁，点会被裁掉。
        out = posterbadge.decorate(_jpeg(300, 600), "", 0, 16 / 9)
        self.assertIsNotNone(out)
        with Image.open(io.BytesIO(out)) as im:
            w, h = im.size
            self.assertAlmostEqual(w / h, 16 / 9, places=2)
            # 健康点中心：r=11,m=12 => (w-23, h-23)
            px = im.convert("RGB").getpixel((w - 23, h - 23))
        self.assertGreater(px[1], 120, px)   # 绿色分量明显
        self.assertGreater(px[1], px[0], px)
        self.assertGreater(px[1], px[2], px)

    def test_no_decoration_returns_original_bytes(self):
        src = _jpeg(120, 180)
        self.assertIs(posterbadge.decorate(src), src)

    def test_same_content_hits_cache(self):
        src = _jpeg(240, 360)
        a = posterbadge.decorate(src, "夸克", 1, 16 / 9)
        b = posterbadge.decorate(src, "夸克", 1, 16 / 9)
        self.assertEqual(a, b)

    def test_large_image_badge_is_downscaled(self):
        out = posterbadge.decorate(_jpeg(1600, 2400), "夸克", 0, 16 / 9)
        self.assertIsNotNone(out)
        with Image.open(io.BytesIO(out)) as im:
            self.assertLessEqual(max(im.size), posterbadge._MAX_SIDE)
            self.assertAlmostEqual(im.width / im.height, 16 / 9, places=2)

    def test_invalid_bytes_return_none(self):
        self.assertIsNone(posterbadge.decorate(b"not-an-image", "夸克", 0, 16 / 9))

    def test_dedicated_executor_name(self):
        self.assertEqual(posterbadge._DECOR_EXECUTOR._thread_name_prefix,
                         "poster-decor")


class PosterDecorateAsyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_async_wrapper_returns_decorated_jpeg(self):
        src = _jpeg(200, 300)
        out = await posterbadge.decorate_async(src, "", 1, 16 / 9)
        self.assertIsNotNone(out)
        with Image.open(io.BytesIO(out)) as im:
            self.assertEqual(im.format, "JPEG")
            # 奇数高度只能取整，允许 1px 级比例误差。
            self.assertLess(abs(im.width / im.height - 16 / 9), 0.02)


if __name__ == "__main__":
    unittest.main()
