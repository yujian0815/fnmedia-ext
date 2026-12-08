"""item/list 各端字段兼容：guid / lib_guid / parent-only 都要能回到库根。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import app as appmod


class ItemListGuidCompatTest(unittest.TestCase):
    def test_guid_only_is_treated_as_library_root(self):
        with patch.object(appmod, "_vkey_for_guid", return_value="fine:hot-movie"):
            aguid, parent = appmod._item_list_guids({"guid": "lib-hot"})
        self.assertEqual((aguid, parent), ("lib-hot", "lib-hot"))

    def test_lib_guid_only_is_treated_as_library_root(self):
        with patch.object(appmod, "_vkey_for_guid", return_value="standalone:hongguo"):
            aguid, parent = appmod._item_list_guids({"lib_guid": "lib-hongguo"})
        self.assertEqual((aguid, parent), ("lib-hongguo", "lib-hongguo"))

    def test_parent_only_virtual_library_backfills_ancestor(self):
        with patch.object(appmod, "_vkey_for_guid", return_value="standalone:hongguo"):
            aguid, parent = appmod._item_list_guids({"parent_guid": "lib-hongguo"})
        self.assertEqual((aguid, parent), ("lib-hongguo", "lib-hongguo"))

    def test_parent_only_plain_folder_keeps_empty_ancestor(self):
        with patch.object(appmod, "_vkey_for_guid", return_value=None):
            aguid, parent = appmod._item_list_guids({"parent_guid": "fnmedia-line-folder:x"})
        self.assertEqual((aguid, parent), ("", "fnmedia-line-folder:x"))

    def test_plain_video_guid_is_not_a_library(self):
        with patch.object(appmod, "_vkey_for_guid", return_value=None):
            aguid, parent = appmod._item_list_guids({"guid": "video-guid"})
        self.assertEqual((aguid, parent), ("", ""))

    def test_ancestor_and_parent_are_preserved(self):
        with patch.object(appmod, "_vkey_for_guid", return_value="fine:hot-movie"):
            aguid, parent = appmod._item_list_guids(
                {"ancestor_guid": "lib", "parent_guid": "folder"})
        self.assertEqual((aguid, parent), ("lib", "folder"))


if __name__ == "__main__":
    unittest.main()
