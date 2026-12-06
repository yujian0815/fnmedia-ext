import unittest
from unittest.mock import patch

import pan


class ShareTreeTests(unittest.TestCase):
    def test_recursive_listing_finds_nested_episodes(self):
        tree = {
            "0": [
                {"dir": True, "fid": "a", "file_name": "合集"},
                {"dir": False, "fid": "v0", "file_name": "root.mp4"},
            ],
            "a": [
                {"dir": True, "fid": "b", "file_name": "4K"},
                {"dir": False, "fid": "v1", "file_name": "S01E01.mkv"},
            ],
            "b": [{"dir": False, "fid": "v2", "file_name": "S01E02.mkv"}],
        }

        def fake_detail(_client, _pwd_id, _stoken, fid="0"):
            return tree.get(fid, [])

        with patch.object(pan, "share_detail", side_effect=fake_detail):
            rows = pan._share_items(object(), "pwd", "token", tree["0"])

        names = [r["file_name"] for r in rows if not r.get("dir")]
        self.assertEqual(names, ["root.mp4", "S01E01.mkv", "S01E02.mkv"])

    def test_pick_share_videos_is_sorted_and_selects_one(self):
        vids = [{"file_name": "E03.mp4"}, {"file_name": "E01.mp4"},
                {"file_name": "E02.mp4"}]
        self.assertEqual(
            [v["file_name"] for v in pan._pick_share_videos(vids, None)],
            ["E01.mp4", "E02.mp4", "E03.mp4"])
        self.assertEqual(
            [v["file_name"] for v in pan._pick_share_videos(vids, 1)],
            ["E02.mp4"])
        self.assertEqual(
            [v["file_name"] for v in pan._pick_share_videos(vids, 99)],
            ["E03.mp4"])

    def test_recursive_listing_stops_at_item_cap(self):
        tree = {"0": [{"dir": True, "fid": "many", "file_name": "批量"}]}
        tree["many"] = [
            {"dir": False, "fid": f"v{i}", "file_name": f"{i}.mp4"}
            for i in range(10)
        ]

        def fake_detail(_client, _pwd_id, _stoken, fid="0"):
            return tree.get(fid, [])

        with patch.object(pan, "share_detail", side_effect=fake_detail), \
                patch.object(pan, "_SHARE_MAX_ITEMS", 5):
            rows = pan._share_items(object(), "pwd", "token", tree["0"])
        self.assertEqual(len(rows), 5)


if __name__ == "__main__":
    unittest.main()
