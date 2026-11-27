"""Tier 2 (unreferenced piece data) on the fake setup: gate, backup, removal, verify, restore, purge."""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_scan import build, rc, H  # noqa: E402

NO_FILES = ["n"] * 5  # decline every tier 1 category


class Tier2Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.realpath(self.tmp.name)
        self.storage, self.synced = build(self.root)
        self.db = os.path.join(self.storage, "ABCDEF.1.db")
        con = sqlite3.connect(self.db)
        con.execute("pragma journal_mode=wal")  # like Resilio's own databases
        con.close()
        self.out = os.path.join(self.root, "out")

    def tearDown(self):
        self.tmp.cleanup()

    def hashes(self):
        con = sqlite3.connect(self.db)
        try:
            return {bytes(r[0]) for r in con.execute("select hash from meta")}
        finally:
            con.close()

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

    def test_blocked_on_an_index_format_it_was_not_proven_on(self):
        with open(os.path.join(self.storage, "settings.dat"), "wb") as fh:
            fh.write(b"d1:vi%dee" % 0x03020000)  # the version number alone changes nothing
        code, run_dir, state = self.go(NO_FILES + ["synced"])
        self.assertEqual([(r["rows"], r["status"]) for r in state["db"]], [(2, "removed")])
        self.assertEqual(rc.main(["restore", run_dir, "--no-process-control"]), 0)
        d = sqlite3.connect(self.db)
        d.execute("alter table meta add column extra")   # a piece-data table this tool has never seen
        d.commit()
        d.close()
        code, run_dir, state = self.go(NO_FILES + ["synced"])
        self.assertIsNone(state)
        self.assertEqual(len(self.hashes()), 6)
        with open(os.path.join(run_dir, "report.txt")) as fh:
            text = fh.read()
        self.assertIn("NOT proven on this format, because:", text)
        self.assertIn("the table of piece data is laid out differently", text)

    def test_wrong_name_or_no_input_skips(self):
        for answers in (NO_FILES + ["sync"], NO_FILES + [""], NO_FILES + [EOFError]):
            code, run_dir, state = self.go(answers, "--allow-untested")
            self.assertIsNone(state)
            self.assertEqual(len(self.hashes()), 6)

    def test_remove_restore_purge(self):
        files_db = os.path.join(self.storage, "ABCDEF.1.files.db")
        files_before = (os.path.getsize(files_db), os.stat(files_db).st_mtime_ns)
        code, run_dir, state = self.go(NO_FILES + ["synced"], "--allow-untested")
        self.assertEqual(code, 0)
        rec = state["db"][0]
        self.assertEqual((rec["rows"], rec["status"], rec["problems"]), (2, "removed", []))
        self.assertEqual(self.hashes(), {H[1], H[2], H[3], H[4]})  # 5 and 6 were referenced by nothing
        self.assertEqual((os.path.getsize(files_db), os.stat(files_db).st_mtime_ns), files_before)
        self.assertFalse(os.path.exists(self.db + "-wal") and os.path.getsize(self.db + "-wal"))
        con = sqlite3.connect(self.db)
        self.assertEqual(con.execute("pragma journal_mode").fetchone()[0], "wal")
        self.assertEqual(con.execute("select count(*) from partial_meta").fetchone()[0], 1)
        con.close()
        bak = sqlite3.connect(rec["backup"])
        self.assertEqual({bytes(r[0]) for r in bak.execute("select hash from meta")}, {H[5], H[6]})
        bak.close()
        with open(os.path.join(run_dir, "report.txt")) as fh:
            self.assertIn("Verified: integrity check passed", fh.read())

        # a second scan finds nothing left to remove
        code, run2, _ = self.go(NO_FILES, "--allow-untested")
        with open(os.path.join(run2, "report.json")) as fh:
            rep = json.load(fh)
        self.assertEqual(rep["folders"][0]["meta"]["rows"].get("unreferenced", 0), 0)

        self.assertEqual(rc.main(["restore", run_dir, "--no-process-control"]), 0)
        self.assertEqual(len(self.hashes()), 6)
        self.assertEqual(rc.main(["restore", run_dir, "--no-process-control"]), 2)

    def test_restore_leaves_rows_resilio_rewrote(self):
        code, run_dir, state = self.go(NO_FILES + ["synced"], "--allow-untested")
        con = sqlite3.connect(self.db)
        con.execute("insert into meta values(?, ?)", (H[5], b"rewritten"))
        con.commit()
        con.close()
        self.assertEqual(rc.main(["restore", run_dir, "--no-process-control"]), 0)
        con = sqlite3.connect(self.db)
        self.assertEqual(con.execute("select data from meta where hash=?", (H[5],)).fetchone()[0], b"rewritten")
        self.assertEqual(con.execute("select count(*) from meta").fetchone()[0], 6)
        con.close()

    def test_failed_verification_puts_rows_back(self):
        real = rc.db_facts
        calls = []

        def drifting(con):
            calls.append(1)
            facts = real(con)
            if len(calls) == 2:
                facts["user_version"] = 99
            return facts

        with mock.patch.object(rc, "db_facts", drifting):   # without the rehearsal, which would catch it first
            code, run_dir, state = self.go(NO_FILES + ["synced"], "--allow-untested", "--no-rehearsal")
        rec = state["db"][0]
        self.assertEqual(rec["status"], "restored")
        self.assertTrue(any("user_version" in p for p in rec["problems"]))
        self.assertEqual(len(self.hashes()), 6)

    def test_piece_data_of_a_symlink_is_kept(self):
        # symlink rows keep their hash in field 19, not field 7 (seen on Resilio 2.7.3)
        import struct
        link = (b"1SFE\x00" + bytes([2, 2, 1, 2, 4, 3, 5, 3]) + struct.pack("<q", 1_700_000_000)
                + bytes([1, 19]) + struct.pack("<I", 20) + H[5])
        f = sqlite3.connect(os.path.join(self.storage, "ABCDEF.1.files.db"))
        f.execute("insert into files values(?,?)", ("link", link))
        f.commit()
        f.close()
        self.assertIn(H[5], self.hashes())
        code, run_dir, state = self.go(NO_FILES + ["synced"], "--allow-untested")
        self.assertEqual([(r["rows"], r["status"]) for r in state["db"]], [(1, "removed")])
        self.assertIn(H[5], self.hashes())      # the symlink's piece data stays
        self.assertNotIn(H[6], self.hashes())   # the truly unused row goes

    def test_a_failed_check_holds_back_only_that_folder(self):
        good = {"path": "/x/good", "meta": {"rows": {"unreferenced": 5}, "bytes": {"unreferenced": 500}},
                "_main_db": self.db, "blocked_tiers": {}}
        bad = {"path": "/x/bad", "meta": {"rows": {"unreferenced": 9}, "bytes": {"unreferenced": 900}},
               "_main_db": self.db, "blocked_tiers": {2: ["content hash is the key into meta failed"]}}
        rep = {"categories": [{"id": "unreferenced_meta", "items": 5, "status": "ready"}]}
        opts = rc.make_options()
        os.makedirs(self.out, exist_ok=True)
        blocked, options = rc.tier2_options(rep, [good, bad], opts, self.out)
        self.assertIsNone(blocked)
        self.assertEqual([(o["fr"]["path"], o["skip"]) for o in options],
                         [("/x/good", None),
                          ("/x/bad", "held back for this folder: content hash is the key into meta failed")])

    def test_only_folder_failing_its_check_blocks_the_tier(self):
        d = sqlite3.connect(self.db)
        d.execute("delete from meta where hash=?", (H[1],))  # the one live hash loses its piece data
        d.commit()
        d.close()
        # tier 2 is not offered, so the typed name answers the tier 3 question instead
        code, run_dir, state = self.go(NO_FILES + ["synced"], "--allow-untested")
        with open(os.path.join(run_dir, "report.json")) as fh:
            rep = json.load(fh)
        cat = next(c for c in rep["categories"] if c["id"] == "unreferenced_meta")
        self.assertEqual((cat["items"], cat["status"]), (0, "blocked: content hash is the key into meta failed"))
        # tier 3 still removes the deleted-file rows, but leaves this folder's piece data alone
        self.assertEqual([(r["table"], r["status"]) for r in state["db"]], [("files", "removed")])
        self.assertEqual(len(self.hashes()), 5)

    def test_pending_wal_blocks_tier2(self):
        keep = sqlite3.connect(self.db)
        keep.execute("insert into meta values(?, ?)", (bytes([9]) * 20, b"late"))
        keep.commit()
        other = sqlite3.connect(self.db)
        other.execute("select count(*) from meta").fetchone()
        self.assertGreater(os.path.getsize(self.db + "-wal"), 0)
        code, run_dir, state = self.go(NO_FILES + ["synced"], "--allow-untested")
        self.assertIsNone(state)
        keep.close()
        other.close()
        self.assertEqual(len(self.hashes()), 7)

    def test_files_and_database_in_one_run(self):
        code, run_dir, state = self.go(["", "", "", "", "", "y", "synced"], "--allow-untested")
        self.assertEqual({r["status"] for r in state["items"]}, {"moved"})
        self.assertEqual(state["db"][0]["status"], "removed")
        with mock.patch("builtins.input", side_effect=["y"]):
            self.assertEqual(rc.main(["purge", run_dir]), 0)
        with open(os.path.join(run_dir, "cleanup.json")) as fh:
            self.assertEqual(json.load(fh)["db"][0]["status"], "removed, backup purged")


if __name__ == "__main__":
    unittest.main()
