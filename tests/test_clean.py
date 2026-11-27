"""Tier 1 cleanup on the fake setup from test_scan: move to backup, verify, restore, purge, delete."""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_scan import build, rc  # noqa: E402

DEFAULTS_THEN_YES = ["", "", "", "", "", "y"]  # 5 category questions (defaults), then the final go-ahead


def tree(base):
    out = {}
    for r, _d, files in os.walk(base):
        for f in files:
            p = os.path.join(r, f)
            out[os.path.relpath(p, base)] = os.path.getsize(p)
    return out


class CleanTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.realpath(self.tmp.name)
        self.storage, self.synced = build(self.root)
        self.out = os.path.join(self.root, "out")

    def tearDown(self):
        self.tmp.cleanup()

    def go(self, answers, *extra):
        if isinstance(answers, list):
            answers = answers + [""] * 4  # later prompts (database tiers) get an empty reply: skip
        with mock.patch("builtins.input", side_effect=answers):
            code = rc.main(["run", "--storage", self.storage, "--backup-root", self.out, "--no-process-control",
                            *extra])
        run_dir = os.path.join(self.out, sorted(os.listdir(self.out))[-1])
        state = None
        if os.path.exists(os.path.join(run_dir, "cleanup.json")):
            with open(os.path.join(run_dir, "cleanup.json")) as fh:
                state = json.load(fh)
        return code, run_dir, state

    def test_usage_before_and_after_is_reported(self):
        import io
        from contextlib import redirect_stdout
        code, run_dir, state = self.go(DEFAULTS_THEN_YES)
        o = state["outcome"]
        self.assertLess(o["storage_bytes_after"], o["storage_bytes_before"])
        self.assertGreater(o["backup_bytes"], 0)
        with open(os.path.join(run_dir, "report.txt"), encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn("Current usage:", text)
        self.assertIn("in Resilio's storage folder", text)
        self.assertIn(f"reduced to {rc.human(o['storage_bytes_after'])}", text)
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc.main(["report", run_dir])
        self.assertIn("NOW, COMPARED WITH THIS RUN'S SCAN", buf.getvalue())
        self.assertIn(f"{rc.human(o['storage_bytes_after'])} now", buf.getvalue())
        self.assertEqual(rc.main(["report", os.path.join(self.out, "no-such-run")]), 2)   # a clear message, no traceback
        self.assertEqual(rc.running_for(120), " (running for 2 min)")
        self.assertEqual(rc.running_for(7200), " (running for 2.0 h)")

    def test_move_restore_purge(self):
        before_storage, before_synced = tree(self.storage), tree(self.synced)
        code, run_dir, state = self.go(DEFAULTS_THEN_YES)
        self.assertEqual(code, 0)
        self.assertEqual(state["problems"], [])
        self.assertEqual(sorted((r["category"], r["status"]) for r in state["items"]),
                         [("crash_dumps", "moved"), ("partial_downloads", "moved"), ("rotated_logs", "moved"),
                          ("upgrade_backups", "moved")])
        now = tree(self.storage)
        for gone in ("sync-v1.0-1.backup/old.db", "sync.log.1.zip", "crash.dmp"):
            self.assertNotIn(gone, now)
        for kept in ("sync.log", "ORPHAN.2.db", "sync.dat", "settings.dat", "ABCDEF.1.db", "ABCDEF.1.files.db",
                     "ABCDEF.1.availability"):
            self.assertEqual(now[kept], before_storage[kept])
        left = sorted(n for n in os.listdir(os.path.join(self.synced, ".sync")))
        self.assertEqual(left, sorted(["07" * 20 + ".!sync", "BB" * 20 + ".!sync"]))  # in-progress and fresh stay
        self.assertEqual(sum(tree(os.path.join(run_dir, "backup")).values()), 1000 + 200 + 300 + 10)
        with open(os.path.join(run_dir, "report.txt")) as fh:
            self.assertIn("Verified: every chosen item is gone", fh.read())

        self.assertEqual(rc.main(["restore", run_dir, "--no-process-control"]), 0)
        self.assertEqual(tree(self.storage), before_storage)
        self.assertEqual(tree(self.synced), before_synced)
        self.assertEqual(rc.main(["restore", run_dir, "--no-process-control"]), 2)  # nothing left to restore

        code, run_dir, state = self.go(DEFAULTS_THEN_YES)
        with mock.patch("builtins.input", side_effect=["n"]):
            rc.main(["purge", run_dir])
        self.assertTrue(os.path.isdir(os.path.join(run_dir, "backup")))
        with mock.patch("builtins.input", side_effect=["y"]):
            self.assertEqual(rc.main(["purge", run_dir]), 0)
        self.assertFalse(os.path.exists(os.path.join(run_dir, "backup")))
        self.assertEqual(rc.main(["restore", run_dir, "--no-process-control"]), 2)

    def test_declining_changes_nothing(self):
        before = (tree(self.storage), tree(self.synced))
        for answers in (["", "", "", "", "", "n"], ["n"] * 5, EOFError):  # no at the end, no to all, no input
            code, run_dir, state = self.go(answers)
            self.assertEqual(code, 0)
            self.assertIsNone(state)
            self.assertEqual((tree(self.storage), tree(self.synced)), before)

    def test_item_lists_are_pruned(self):
        def lists(run_dir):
            m = os.path.join(run_dir, "manifest")
            return sorted(os.listdir(m)) if os.path.isdir(m) else None

        code, run_dir, state = self.go(["n"] * 5)                       # asked, removed nothing
        self.assertIsNone(lists(run_dir))
        self.assertTrue(os.path.isfile(os.path.join(run_dir, "report.txt")))
        self.assertTrue(os.path.isfile(os.path.join(run_dir, "report.json")))
        code, run_dir, state = self.go(["n"] * 5, "--keep-lists")       # asked to keep them
        self.assertEqual(lists(run_dir), ["files.csv", "meta.csv", "tombstones.csv"])
        code, run_dir, state = self.go([], "--report-only")             # a report to read later
        self.assertEqual(lists(run_dir), ["files.csv", "meta.csv", "tombstones.csv"])
        code, run_dir, state = self.go(["n"] * 5 + ["synced", "synced"], "--allow-untested")  # tiers 2 and 3
        self.assertEqual(lists(run_dir), ["meta.csv", "tombstones.csv"])
        code, run_dir, state = self.go(DEFAULTS_THEN_YES)               # removed files only
        self.assertEqual(lists(run_dir), ["files.csv"])

    def test_choose_one_category(self):
        code, run_dir, state = self.go(["n", "y", "n", "n", "n", "y"])
        self.assertEqual([(r["category"], r["status"]) for r in state["items"]], [("rotated_logs", "moved")])
        self.assertTrue(os.path.isdir(os.path.join(self.storage, "sync-v1.0-1.backup")))

    def test_optional_category_and_no_backup(self):
        code, run_dir, state = self.go(["y", "y", "y", "y", "y", "y"], "--no-backup")
        self.assertEqual({r["status"] for r in state["items"]}, {"deleted"})
        self.assertFalse(os.path.exists(os.path.join(run_dir, "backup")))
        self.assertNotIn("ORPHAN.2.db", tree(self.storage))
        self.assertIn("ABCDEF.1.db", tree(self.storage))
        self.assertEqual(rc.main(["restore", run_dir, "--no-process-control"]), 2)

    def test_failed_verification_puts_everything_back(self):
        before = (tree(self.storage), tree(self.synced))
        real = rc.snapshot
        calls = []

        def flaky(dirs, exclude):
            calls.append(1)
            out = real(dirs, exclude)
            if len(calls) == 2:  # the "after" snapshot: pretend an unselected file changed
                out[os.path.join(self.storage, "sync.dat")] = (1, 1)
            return out

        with mock.patch.object(rc, "snapshot", flaky):
            code, run_dir, state = self.go(DEFAULTS_THEN_YES)
        self.assertTrue(any("not selected" in p for p in state["problems"]))
        self.assertEqual({r["status"] for r in state["items"]}, {"restored"})
        self.assertEqual((tree(self.storage), tree(self.synced)), before)

    def test_items_are_rechecked_before_removal(self):
        prefs = [os.path.join(self.synced, ".sync")]
        ok = rc.item_still_valid
        self.assertTrue(ok("upgrade_backups", os.path.join(self.storage, "sync-v1.0-1.backup"), self.storage, prefs))
        self.assertFalse(ok("upgrade_backups", os.path.join(self.storage, "sync.dat"), self.storage, prefs))
        self.assertFalse(ok("crash_dumps", os.path.join(self.synced, "a.txt"), self.storage, prefs))
        self.assertFalse(ok("rotated_logs", os.path.join(self.storage, "sync.log"), self.storage, prefs))
        self.assertFalse(ok("unreferenced_db_sets", os.path.join(self.storage, "nope.db"), self.storage, prefs))
        link = os.path.join(self.storage, "sync-v9.backup")
        try:
            os.symlink(self.synced, link)
        except (OSError, NotImplementedError):  # Windows without the privilege to make symlinks
            link = None
        if link:
            self.assertFalse(ok("upgrade_backups", link, self.storage, prefs))
        self.assertFalse(ok("partial_downloads", os.path.join(self.synced, "a.txt"), self.storage, prefs))

    def test_move_never_overwrites(self):
        a, b = os.path.join(self.root, "a"), os.path.join(self.root, "b")
        for p in (a, b):
            with open(p, "w") as fh:
                fh.write(p)
        with self.assertRaises(OSError):
            rc.move_item(a, b)
        self.assertTrue(os.path.exists(a))


if __name__ == "__main__":
    unittest.main()
