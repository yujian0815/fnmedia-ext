"""Exercise normalized CMS feeds and deferred independent-library details."""

import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import catalog
import providers
import store

SOURCE = {"id": "compat-fixture", "api": "https://cms.test/at/xmlsea"}


class CmsCompatibilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_xml_class_and_pagination_use_same_endpoint(self):
        feed = b'<rss><class><ty id="6">Action</ty></class><list page="3" pagecount="9" recordcount="41"><video><id>18</id><name>Example</name><dl><dd flag="line">Episode$https://media.test/a.m3u8$line</dd></dl></video></list></rss>'
        paths = []

        def respond(request):
            paths.append(request.url.path)
            return httpx.Response(200, content=feed)

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            classes = await catalog._fetch_class_list(client, SOURCE)
            rows, pages = await catalog._fetch_category_page(client, SOURCE, "6", 3)
        self.assertEqual(classes, [{"type_id": "6", "type_name": "Action", "type_pid": "0"}])
        self.assertEqual(pages, 9)
        self.assertEqual(rows[0]["vod_play_url"], "Episode$https://media.test/a.m3u8")
        self.assertEqual(paths, ["/at/xmlsea", "/at/xmlsea"])

    async def test_nested_json_search_and_exact_detail(self):
        feed = b'{"code":200,"data":{"items":[{"id":"18","title":"\\u6d4b\\u8bd5","play_url":"https://media.test/a.m3u8"}]}}'
        async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda request: httpx.Response(200, content=feed))) as client:
            results = await providers.search_source(client, SOURCE, "example")
            wrong_id = await providers.cms_detail(client, SOURCE, "99", 3)
        self.assertEqual([title.title for title in results], ["测试"])
        self.assertIsNone(wrong_id)

    async def test_standard_json_keeps_existing_line_labels(self):
        raw = {"code": 1, "list": [{"vod_id": "18", "vod_name": "Example",
                                   "vod_play_from": "", "vod_play_url": "E$https://media.test/a.m3u8"}]}
        self.assertIs(providers._cms_response(type(
            "StandardResponse", (), {"json": lambda self: raw})()), raw)

    async def test_standalone_only_loads_the_visible_window_and_reuses_detail(self):
        library = catalog.Catalog()
        scope = SOURCE["id"]
        cat = catalog.CATS[0]
        route = {"source_id": scope, "type_name": ""}
        rows = library._briefs_from_vods(
            [{"vod_id": str(i), "vod_name": f"Example {i}"} for i in range(6)],
            SOURCE, route, scope, cat)
        self.assertEqual(len(rows), 6)
        self.assertTrue(all(not row["lines"] for row in rows))
        self.assertEqual(library._briefs_from_vods(
            [{"vod_id": "2", "vod_name": "Example 2"}], SOURCE, route, catalog.AGG_SCOPE, cat), [])
        indexed = {}

        async def detail(_client, _source, vod_id, _timeout):
            return {"vod_id": vod_id, "vod_name": f"Example {vod_id}",
                    "vod_play_from": "cms", "vod_play_url": "Episode$https://media.test/a.m3u8"}

        async def _window(_cat, _off, _per, _scope):
            return rows

        with patch.object(library, "_source_by_id", return_value=SOURCE), \
                patch.object(library, "available", side_effect=lambda value, _scope: value == cat), \
                patch.object(library, "get_window", new=_window), \
                patch.object(catalog, "_standalone_fixed_total", return_value=0), \
                patch.object(library, "_standalone_true_total", return_value=6), \
                patch.object(library, "total", return_value=6), \
                patch.object(store.store, "get_title_by_guid", side_effect=indexed.get), \
                patch.object(store.store, "remember_merged",
                             side_effect=lambda briefs, **kw: indexed.update({item["guid"]: item for item in briefs})), \
                patch.object(providers, "cms_detail", new=AsyncMock(side_effect=detail)) as fetch:
            await library.standalone_window(scope, 3, 2, with_details=False)
            fetch.assert_not_called()
            first, total = await library.standalone_window(scope, 3, 2)
            second, _ = await library.standalone_window(scope, 3, 2)
        self.assertEqual([call.args[2] for call in fetch.await_args_list], ["3", "4"])
        self.assertEqual(first, second)
        self.assertEqual(total, 6)
        self.assertTrue(all(item["lines"] for item in first))
