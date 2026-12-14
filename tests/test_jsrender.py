"""jsrender：能力探测、必要判定、渲染调用与缓存、失败降级。"""
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))
os.environ.setdefault("FNM_STATE_DIR", "/tmp/fnm-test-state-a")

import jsrender  # noqa: E402


class NeedsRenderTests(unittest.TestCase):
    def test_empty_or_short_page(self):
        self.assertTrue(jsrender.needs_render(""))
        self.assertTrue(jsrender.needs_render("<html><body></body></html>"))

    def test_redirect_and_loading_markers(self):
        for page in ("<html>Redirecting...</html>",
                     "<html><script>window.location='/x'</script></html>",
                     "<html><body>系统提示......</body></html>",
                     "<html><noscript>please enable javascript</noscript></html>"):
            self.assertTrue(jsrender.needs_render(page), page)

    def test_real_page_not_rendered(self):
        page = "<html><body>" + "".join(
            '<a href="/v/%d.html" title="影片%d">影片%d</a>' % (i, i, i)
            for i in range(120)) + "</body></html>"
        self.assertFalse(jsrender.needs_render(page))


class RenderCallTests(unittest.TestCase):
    def test_unavailable_returns_empty(self):
        with mock.patch.object(jsrender, "node_binary", return_value=""), \
                mock.patch.object(jsrender, "chrome_binary", return_value=""):
            self.assertEqual(jsrender.render("https://site.test/a"), "")
            self.assertFalse(jsrender.available())

    def test_render_parses_cdp_json_and_caches(self):
        out = json.dumps({"ok": True, "url": "https://site.test/a", "html": "<html>ok</html>"})
        fake = mock.Mock(pid=999999, poll=lambda: 0)
        fake.communicate.return_value = (out, "")
        with mock.patch.object(jsrender, "node_binary", return_value="/usr/bin/node"), \
                mock.patch.object(jsrender, "chrome_binary", return_value="/usr/bin/chrome"), \
                mock.patch.object(jsrender, "_SCRIPT", Path("/tmp/render.mjs")), \
                mock.patch.object(Path, "is_file", return_value=True), \
                mock.patch("subprocess.Popen", return_value=fake) as popen:
            jsrender._CACHE.clear()
            self.assertEqual(jsrender.render("https://site.test/a"), "<html>ok</html>")
            self.assertEqual(jsrender.render("https://site.test/a"), "<html>ok</html>")
        self.assertEqual(popen.call_count, 1, "同一地址应命中缓存，只渲染一次")
        self.assertTrue(popen.call_args.kwargs.get("start_new_session"),
                        "node/chromium 必须独立进程组启动，超时才能整组回收")

    def test_chrome_error_page_counts_as_failure(self):
        out = json.dumps({"ok": True, "url": "chrome-error://chromewebdata/", "html": "<html></html>"})
        fake = mock.Mock(pid=999998, poll=lambda: 0)
        fake.communicate.return_value = (out, "")
        with mock.patch.object(jsrender, "node_binary", return_value="/usr/bin/node"), \
                mock.patch.object(jsrender, "chrome_binary", return_value="/usr/bin/chrome"), \
                mock.patch.object(jsrender, "_SCRIPT", Path("/tmp/render.mjs")), \
                mock.patch.object(Path, "is_file", return_value=True), \
                mock.patch("subprocess.Popen", return_value=fake):
            jsrender._CACHE.clear()
            self.assertEqual(jsrender.render("https://site.test/b"), "")

    def test_script_crash_returns_empty(self):
        with mock.patch.object(jsrender, "node_binary", return_value="/usr/bin/node"), \
                mock.patch.object(jsrender, "chrome_binary", return_value="/usr/bin/chrome"), \
                mock.patch.object(jsrender, "_SCRIPT", Path("/tmp/render.mjs")), \
                mock.patch.object(Path, "is_file", return_value=True), \
                mock.patch("subprocess.Popen", side_effect=OSError("boom")):
            jsrender._CACHE.clear()
            self.assertEqual(jsrender.render("https://site.test/c"), "")

    def test_status_reports_missing_binary(self):
        with mock.patch.object(jsrender, "node_binary", return_value=""), \
                mock.patch.object(jsrender, "chrome_binary", return_value="/usr/bin/chrome"):
            st = jsrender.status()
        self.assertFalse(st["available"])
        self.assertEqual(st["chrome"], "/usr/bin/chrome")


if __name__ == "__main__":
    unittest.main()
