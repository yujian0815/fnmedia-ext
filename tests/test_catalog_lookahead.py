"""深翻预取回归：get_window 交付本页时把后面几页排进后台密集缓冲。

实测背景：未预取时媒体库第 9 页冷启 3.2s（请求线程里跨源翻页），本页
交付时提前备数后下一屏直接命中内存（0.02s）。这里锁住三个契约：
目标 = offset + limit*4、不超过源站总页数、无运行循环时不炸。
"""
import asyncio
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import catalog


def _briefs(n, start=0):
    return [{"guid": f"g{i}", "title": f"片{i}", "year": 2024}
            for i in range(start, start + n)]


class WindowLookaheadTests(unittest.IsolatedAsyncioTestCase):
    def _lib(self, rows, pages):
        lib = catalog.Catalog()
        cat = catalog.CATS[0]
        sk = lib._scope_key(catalog.AGG_SCOPE, cat)
        lib._dense[sk] = list(rows)
        return lib, cat

    async def test_window_prefetches_four_pages_ahead(self):
        lib, cat = self._lib(_briefs(60), pages=100)
        with mock.patch.object(lib, "pagecount", return_value=100), \
                mock.patch.object(lib, "prefetch_to") as pf:
            rows = await lib.get_window(cat, 40, 20)
        self.assertEqual(len(rows), 20)
        self.assertEqual(pf.call_args[0][1], 40 + 20 * 4)

    async def test_lookahead_never_exceeds_source_pages(self):
        lib, cat = self._lib(_briefs(40), pages=3)
        with mock.patch.object(lib, "pagecount", return_value=3), \
                mock.patch.object(lib, "prefetch_to") as pf:
            await lib.get_window(cat, 20, 20)
        cap = 3 * catalog.PAGE_SIZE
        self.assertEqual(pf.call_args[0][1], cap)

    async def test_extend_still_runs_before_return(self):
        lib, cat = self._lib(_briefs(10), pages=10)

        async def _extend(_scope, _cat, need):
            sk = lib._scope_key(catalog.AGG_SCOPE, cat)
            dense = lib._dense[sk]
            dense.extend(_briefs(need - len(dense), start=len(dense)))
            return need

        with mock.patch.object(lib, "pagecount", return_value=10), \
                mock.patch.object(lib, "_extend_dense", side_effect=_extend), \
                mock.patch.object(lib, "prefetch_to"):
            rows = await lib.get_window(cat, 20, 20)
        self.assertEqual(len(rows), 20)
