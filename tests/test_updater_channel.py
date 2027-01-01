"""插件更新 stable/beta 双通道回归：版本比较与通道读取。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import updater


class VersionKeyTests(unittest.TestCase):
    def test_stable_newer_than_same_base_beta(self):
        # beta 切回正式通道时，同基础版本的正式版必须可被检测为更新
        self.assertTrue(updater.is_newer("1.1.0", "1.1.0-beta.5"))

    def test_beta_ordering(self):
        self.assertTrue(updater.is_newer("1.1.0-beta.6", "1.1.0-beta.5"))
        self.assertFalse(updater.is_newer("1.1.0-beta.5", "1.1.0-beta.6"))

    def test_higher_base_beta_newer_than_lower_stable(self):
        self.assertTrue(updater.is_newer("1.1.0-beta.5", "1.0.1"))

    def test_lower_stable_not_newer_than_beta(self):
        self.assertFalse(updater.is_newer("1.0.1", "1.1.0-beta.5"))

    def test_rc_between_beta_and_stable(self):
        self.assertTrue(updater.is_newer("1.1.0-rc.1", "1.1.0-beta.5"))
        self.assertTrue(updater.is_newer("1.1.0", "1.1.0-rc.1"))

    def test_v_prefix_tolerated(self):
        self.assertTrue(updater.is_newer("v1.2.0", "1.1.0"))


class ChannelTests(unittest.TestCase):
    def test_default_stable(self):
        with patch.object(updater._config, "config") as mc:
            mc.peek.return_value = {}
            self.assertEqual(updater._get_channel(), "stable")

    def test_beta(self):
        with patch.object(updater._config, "config") as mc:
            mc.peek.return_value = {"update_channel": "beta"}
            self.assertEqual(updater._get_channel(), "beta")

    def test_invalid_falls_back_stable(self):
        with patch.object(updater._config, "config") as mc:
            mc.peek.return_value = {"update_channel": "xxx"}
            self.assertEqual(updater._get_channel(), "stable")


class StableReleaseEndpointTests(unittest.TestCase):
    def _client(self, response):
        client = mock.MagicMock()
        client.__enter__.return_value.get.return_value = response
        return client

    def test_stable_uses_latest_endpoint_even_when_first_page_is_beta(self):
        response = mock.MagicMock(status_code=200)
        response.json.return_value = {
            "tag_name": "v2.0.0", "draft": False,
            "prerelease": False, "name": "v2.0.0"}
        client = self._client(response)
        with patch.object(updater, "_get_channel", return_value="stable"), \
                patch.object(updater, "_proxy_candidates", return_value=[None]), \
                patch.object(updater.httpx, "Client", return_value=client):
            got = updater._fetch_release_sync()
        self.assertEqual(got["tag_name"], "v2.0.0")
        # The code must hit /releases/latest for stable, not the 20-item list.
        called_url = client.__enter__.return_value.get.call_args[0][0]
        self.assertTrue(called_url.endswith("/releases/latest"))

    def test_stable_latest_404_is_not_reported_as_network_failure(self):
        response = mock.MagicMock(status_code=404)
        with patch.object(updater, "_get_channel", return_value="stable"), \
                patch.object(updater, "_proxy_candidates", return_value=[None]), \
                patch.object(updater.httpx, "Client", return_value=self._client(response)):
            with self.assertRaises(RuntimeError) as ctx:
                updater._fetch_release_sync()
        self.assertIn("暂无可用正式版 Release", str(ctx.exception))
        self.assertNotIn("网络通道均失败", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
