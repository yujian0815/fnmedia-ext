import importlib.util
import os
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "clean_work_tmp", ROOT / "tools" / "clean-work-tmp.py")
MOD = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(MOD)


class CleanWorkTmpTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory(prefix="fnm-clean-")
        self.root = Path(self._tmp.name)
        self.now = time.time()

    def tearDown(self):
        self._tmp.cleanup()

    def _dir(self, name, age_days):
        path = self.root / name
        path.mkdir()
        (path / "payload.bin").write_bytes(b"x" * 8)
        stamp = self.now - age_days * 86400
        os.utime(path, (stamp, stamp))
        return path

    def test_only_old_generated_copies_are_candidates(self):
        old_public = self._dir("xiaoya-final-public", 3)
        old_pubcheck = self._dir("pubcheck-final", 3)
        old_strip = self._dir("fnmedia-strip.abc", 3)
        fresh_public = self._dir("web-final-public", 0.2)
        keep_old = self._dir("hongguo-native-test", 30)
        keep_new = self._dir("release-stage-147", 0.2)
        self._dir("state", 300)

        found = MOD.collect_candidates(self.root, days=2, now=self.now)
        self.assertEqual(
            {p.name for p in found},
            {old_public.name, old_pubcheck.name, old_strip.name})
        self.assertNotIn(fresh_public, found)
        self.assertNotIn(keep_old, found)
        self.assertNotIn(keep_new, found)

    def test_dry_run_keeps_everything_and_apply_deletes(self):
        victim = self._dir("catalog-speed-public", 5)
        keeper = self._dir("worktree", 5)
        self.assertEqual(MOD.main(["--root", str(self.root), "--days", "2"]), 0)
        self.assertTrue(victim.is_dir())
        self.assertTrue(keeper.is_dir())

        self.assertEqual(
            MOD.main(["--root", str(self.root), "--days", "2", "--apply", "--quiet"]), 0)
        self.assertFalse(victim.exists())
        self.assertTrue(keeper.is_dir())

    def test_symlink_and_missing_root_are_ignored(self):
        real = self._dir("real-public", 5)
        link = self.root / "link-public"
        link.symlink_to(real)
        found = MOD.collect_candidates(self.root, days=2, now=self.now)
        self.assertEqual([p.name for p in found], ["real-public"])
        self.assertEqual(MOD.main(["--root", str(self.root / "missing"), "--quiet"]), 0)


if __name__ == "__main__":
    unittest.main()
