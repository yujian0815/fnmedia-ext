"""线路墙/目录片名在 titles 裁剪时必须被 pin（重启后墙不再丢卡重搜）。"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(os.environ.get("FNM_REPO_ROOT") or Path(__file__).resolve().parents[1])
for p in (ROOT / "proxy", ROOT / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import app as appmod  # noqa: E402


class WallTitlePinTests(unittest.TestCase):
    def test_folders_state_load_pins_known_titles(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "folders.json"
            p.write_text(json.dumps({"ogA": {"title": "片A", "year": "2026",
                                              "at": 1.0}}), "utf-8")
            with patch.object(appmod, "_FOLDERS_STATE_PATH", p), \
                    patch.object(appmod, "_FOLDERS_STATE", {}), \
                    patch.object(appmod, "_FOLDERS_STATE_LOADED", False), \
                    patch.object(appmod.store, "pin_titles") as pin:
                appmod._folders_state_load()
                pin.assert_called_once_with(["ogA"])

    def test_folder_remember_pins_title(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "folders.json"
            with patch.object(appmod, "_FOLDERS_STATE_PATH", p), \
                    patch.object(appmod, "_FOLDERS_STATE", {}), \
                    patch.object(appmod, "_FOLDERS_STATE_LOADED", True), \
                    patch.object(appmod.store, "pin_titles") as pin:
                appmod._folder_remember_title("ogB", "片B", "2025")
                pin.assert_called_once_with(["ogB"])

    def test_wall_cache_put_pins_parent(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "line_folders.json"
            with patch.object(appmod, "_FOLDERS_WALL_PATH", p), \
                    patch.object(appmod, "_wall_cache_enabled", lambda: True), \
                    patch.object(appmod.store, "pin_titles") as pin:
                appmod._wall_cache_put("ogC", "片C", 1, [{"title": "卡"}],
                                       "Movie", lines=1)
                pin.assert_called_once_with(["ogC"])


if __name__ == "__main__":
    unittest.main()
