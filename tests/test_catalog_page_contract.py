"""回归：分类页取页签名与首屏快照节流状态的初始化。

两个缺陷都只在“真正翻页”时暴露，且异常会被上层吞成空页：
1. _load_page() 以 fill=... 调 _fetch_category_page()，函数却没有该参数；
2. _save_pages_state() 依赖 self._pages_saved，但只在 reset() 里赋值。
"""

import sys
import unittest
from pathlib import Path

from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import catalog

SOURCE = {"id": "contract-fixture", "api": "https://cms.test/at/xmlsea"}


class CatalogPageContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_fetch_category_page_accepts_fill_flag(self):
        feed = {"list": [{"vod_id": "7", "vod_name": "Example"}],
                "pagecount": 9}
        with patch.object(catalog.providers, "cms_feed",
                          AsyncMock(return_value=feed)) as feed_mock:
            rows, pages = await catalog._fetch_category_page(
                None, SOURCE, "6", 2, fill=True)
        self.assertEqual(pages, 9)
        self.assertEqual(rows[0]["vod_id"], "7")
        self.assertEqual(feed_mock.await_args.args[2]["pg"], 2)

    def test_pages_snapshot_throttle_is_initialized(self):
        library = catalog.Catalog()
        self.assertEqual(library._pages_saved, 0.0)
        # 空缓存时应在写盘前直接返回；缺属性时这里会 AttributeError
        library._save_pages_state(force=True)


if __name__ == "__main__":
    unittest.main()
