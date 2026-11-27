"""Tier 3 (old deleted-file rows) on the fake setup: gate, peer rule, removal, restore, hold-restart wording."""
import io
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_scan import build, rc, H, NOW, DAY, sfe  # noqa: E402

SKIP = ["n"] * 5 + [""]  # decline every tier 1 category, skip tier 2


class Tier3Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.realpath(self.tmp.name)
        self.out = os.path.join(self.root, "out")

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, **kw):
        self.storage, self.synced = build(self.root, **kw)
        self.files_db = os.path.join(self.storage, "ABCDEF.1.files.db")
        self.db = os.path.join(self.storage, "ABCDEF.1.db")
        for p in (self.files_db, self.db):
            con = sqlite3.connect(p)
            con.execute("pragma journal_mode=wal")
            con.close()

    def paths(self):
        con = sqlite3.connect(self.files_db)
        try:
            return sorted(r[0] for r in con.execute("select path from files"))
        finally:
            con.close()

    def hashes(self):
        con = sqlite3.connect(self.db)
        try:
            return {bytes(r[0]) for r in con.execute("select hash from meta")}
        finally:
            con.close()

    def go(self, answers, *extra):
        if isinstance(answers, list):
            answers = answers + [""] * 4
        buf = io.StringIO()
        with mock.patch("builtins.input", side_effect=answers), redirect_stdout(buf):
            code = rc.main(["run", "--storage", self.storage, "--backup-root", self.out, "--no-process-control",
                            *extra])
        run_dir = os.path.join(self.out, sorted(os.listdir(self.out))[-1])
        state = None
        if os.path.exists(os.path.join(run_dir, "cleanup.json")):
            with open(os.path.join(run_dir, "cleanup.json")) as fh:
                state = json.load(fh)
        return code, run_dir, state, buf.getvalue()

    def test_not_offered_on_an_index_format_it_was_not_proven_on(self):
        import struct
        self.make()
        con = sqlite3.connect(self.files_db)
        data = bytes(con.execute("select data from files where path='a.txt'").fetchone()[0])
        odd = data.replace(bytes([5, 6]) + struct.pack("<q", 5), bytes([4, 6]) + struct.pack("<I", 5))
        self.assertNotEqual(odd, data)
        con.execute("update files set data=? where path='a.txt'", (odd,))   # the size is stored another way
        con.commit()
        con.close()
        code, run_dir, state, out = self.go(["n"] * 5 + ["synced"])   # tier 2 is not offered, so no question for it
        self.assertIsNone(state)
        self.assertIn("index format not proven for this cleanup", out)
        self.assertIn("the size of an entry (field 6) is stored as a 32-bit number, where the tool expects a 64-bit number", out)
        self.assertEqual(len(self.paths()), 7)
        # the check still tries it on a copy, and its real test may run on an unproven format
        code, check_dir, text = self.check("--write-test")
        self.assertIn("The index format here is NOT one this cleanup was proven on, because:", text)
        self.assertIn("Small real write test: PASSED", text)
        self.assertEqual(rc.main(["restore", check_dir, "--no-process-control"]), 0)
        # once the format has passed the real test on this machine, the cleanup is offered
        with open(os.path.join(run_dir, "report.json")) as fh:
            fp = json.load(fh)["folders"][0]["format"]["fingerprint"]
        rc.record_proven_here(self.out, fp, 3, "9.9.9")
        code, run_dir, state, out = self.go(["n"] * 5 + ["synced"])   # tier 2 is not offered, so no question for it
        self.assertEqual([(r["table"], r["rows"], r["status"]) for r in state["db"]][0], ("files", 3, "removed"))
        self.assertIn("proven on this machine by the small real write test", out)

    def test_a_crash_dump_written_at_the_quit_blocks_database_cleanup(self):
        self.make()
        s = rc.Session(rc.make_options(storage=self.storage, backup_root=self.out, no_process_control=True))
        s.stopped, s.resilio.stop_requested = True, time.time()
        with open(os.path.join(self.storage, "quit.dmp"), "wb") as fh:
            fh.write(b"x")
        buf = io.StringIO()
        with redirect_stdout(buf):
            text = s.scan()
        self.assertIn("WARNING: Resilio crashed while quitting", text)
        self.assertTrue(s.rep["crashed_on_quit"])
        self.assertIn("Resilio crashed while quitting", s.tier3_options()[0])

    def test_remove_and_restore(self):
        self.make()
        before_paths, before_hashes = self.paths(), self.hashes()
        code, run_dir, state, out = self.go(SKIP + ["synced"], "--allow-untested")
        self.assertEqual(code, 0)
        self.assertIn("THIS ONLY LASTS IF EVERY DEVICE IS CLEANED", out)
        self.assertIn("PeerA, PeerB", out)
        self.assertIn("clean these devices too before any Resilio starts: PeerA, PeerB", out)
        recs = state["db"]
        self.assertEqual([(r["table"], r["rows"], r["status"], r["problems"]) for r in recs],
                         [("files", 3, "removed", []), ("meta", 2, "removed", [])])
        # the three old deletions are gone; live rows and the 5-day-old deletion stay
        self.assertEqual(self.paths(), ["a.txt", "dir", "gone.txt", "new/deleted3.txt"])
        # piece data of removed rows goes too, except H1, which the live a.txt still uses
        self.assertEqual(self.hashes(), {H[1], H[4], H[5], H[6]})
        for p in (self.files_db, self.db):
            con = sqlite3.connect(p)
            self.assertEqual(con.execute("pragma journal_mode").fetchone()[0], "wal")
            self.assertEqual(con.execute("pragma integrity_check").fetchone()[0], "ok")
            con.close()
        self.assertEqual(rc.main(["restore", run_dir, "--no-process-control"]), 0)
        self.assertEqual((self.paths(), self.hashes()), (before_paths, before_hashes))

    def test_utf16_database_as_on_windows(self):
        # Resilio on Windows writes its index databases in UTF-16; the row keys must be matched in that encoding
        self.make()
        for p in (self.files_db, self.db):
            src = sqlite3.connect(p)
            ddl = [r[0] for r in src.execute("select sql from sqlite_master where sql is not null")]
            tables = [r[0] for r in src.execute("select name from sqlite_master where type='table'")]
            dump = {tb: src.execute(f"select * from {tb}").fetchall() for tb in tables}
            src.close()
            for ext in ("", "-wal", "-shm"):
                if os.path.exists(p + ext):
                    os.remove(p + ext)
            dst = sqlite3.connect(p)
            dst.execute("pragma encoding='UTF-16le'")
            for sql in ddl:
                dst.execute(sql)
            for tb, rows in dump.items():
                if rows:
                    dst.executemany(f"insert into {tb} values({','.join('?' * len(rows[0]))})", rows)
            dst.commit()
            self.assertEqual(dst.execute("pragma encoding").fetchone()[0], "UTF-16le")
            dst.execute("pragma journal_mode=wal")
            dst.close()
        before_paths, before_hashes = self.paths(), self.hashes()
        code, run_dir, state, out = self.go(SKIP + ["synced"], "--allow-untested")
        self.assertEqual([(r["table"], r["rows"], r["status"], r["problems"]) for r in state["db"]],
                         [("files", 3, "removed", []), ("meta", 2, "removed", [])])
        self.assertEqual(self.paths(), ["a.txt", "dir", "gone.txt", "new/deleted3.txt"])
        self.assertEqual(rc.main(["restore", run_dir, "--no-process-control"]), 0)
        self.assertEqual((self.paths(), self.hashes()), (before_paths, before_hashes))

    def check(self, *extra):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = rc.main(["check", "--storage", self.storage, "--backup-root", self.out, "--no-process-control",
                            *extra])
        return code, os.path.join(self.out, sorted(os.listdir(self.out))[-1]), buf.getvalue()

    def test_check_changes_nothing(self):
        self.make()
        before = (self.paths(), self.hashes())
        sizes = {n: os.path.getsize(os.path.join(self.storage, n)) for n in os.listdir(self.storage)
                 if os.path.isfile(os.path.join(self.storage, n))}
        code, run_dir, out = self.check()
        self.assertEqual(code, 0)
        self.assertEqual((self.paths(), self.hashes()), before)
        self.assertEqual(sizes, {n: os.path.getsize(os.path.join(self.storage, n)) for n in sizes})
        self.assertIn("Removing unused piece data on a copy, then undoing it: passed (2 rows", out)
        self.assertIn("Removing old deleted-file rows on a copy, then undoing it: passed (3 rows", out)
        self.assertIn("Old deleted-file rows: the mechanics work here.", out)
        self.assertIn("In a terminal, add --write-test.", out)
        with open(os.path.join(run_dir, "check.txt"), encoding="utf-8") as fh:
            self.assertNotIn(self.synced, fh.read())            # no paths in the shareable file
        self.assertFalse(os.path.exists(os.path.join(run_dir, "trial")))
        self.assertFalse(os.path.exists(os.path.join(run_dir, "cleanup.json")))
        self.assertTrue(os.path.exists(os.path.join(run_dir, "check.txt")))

    def test_check_write_test_removes_a_few_rows_and_can_be_undone(self):
        self.make()
        before = (self.paths(), self.hashes())
        code, run_dir, out = self.check("--write-test")
        self.assertIn("Small real write test: PASSED", out)
        self.assertIn("all 3 rows stayed removed", out)
        self.assertEqual(self.paths(), ["a.txt", "dir", "gone.txt", "new/deleted3.txt"])
        self.assertEqual(self.hashes(), before[1])              # the write test leaves piece data alone
        self.assertEqual(rc.main(["restore", run_dir, "--no-process-control"]), 0)
        self.assertEqual((self.paths(), self.hashes()), before)

    def test_check_reports_a_failed_trial(self):
        self.make()
        with mock.patch.object(rc, "restore_db", return_value=False):
            code, run_dir, out = self.check()
        self.assertIn("FAILED at undo", out)
        self.assertIn("DO NOT USE on this setup", out)

    def test_undo_refuses_when_resilio_left_unfinished_writes(self):
        self.make()
        code, run_dir, state, out = self.go(SKIP + ["synced"], "--allow-untested")
        with open(self.files_db + "-wal", "wb") as fh:      # as if Resilio had been killed mid-write
            fh.write(b"x" * 64)
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = rc.main(["restore", run_dir, "--no-process-control"])
        os.remove(self.files_db + "-wal")
        self.assertEqual(code, 1)
        self.assertIn("left unfinished writes on this database", buf.getvalue())
        self.assertEqual(self.paths(), ["a.txt", "dir", "gone.txt", "new/deleted3.txt"])   # nothing put back
        self.assertEqual(rc.main(["restore", run_dir, "--no-process-control"]), 0)         # works once it is clean
        self.assertEqual(len(self.paths()), 7)
        buf = io.StringIO()
        with redirect_stdout(buf), mock.patch("builtins.input", side_effect=["n"]):
            rc.main(["purge", run_dir])
        self.assertIn("everything in it was already put back", buf.getvalue())

    def test_row_sizes_follow_the_database_text_encoding(self):
        con = sqlite3.connect(":memory:")
        self.assertEqual(rc.text_codec(con), ("utf-8", "surrogateescape"))
        con.close()
        d = os.path.join(self.root, "u16.db")
        con = sqlite3.connect(d)
        con.execute("pragma encoding='UTF-16le'")
        con.execute("create table t(x)")
        self.assertEqual(rc.text_codec(con), ("utf-16-le", "surrogatepass"))
        con.close()
        self.assertEqual(len("old/deleted1.txt".encode(*("utf-16-le", "surrogatepass"))), 32)

    def test_deleted_folder_row_stays_while_anything_inside_it_remains(self):
        self.make()
        sep = rc.INDEX_SEP                                 # the index uses the running system's separator
        old = time.time() - 400 * 86400
        gone, inner, empty = "gone", sep.join(("gone", "inner")), sep.join(("gone", "empty"))
        tracked, was = sep.join((inner, "still-tracked")), sep.join((empty, "was.txt"))
        con = sqlite3.connect(self.files_db)
        con.executemany("insert into files values(?,?)", [
            (gone, sfe(2, 2, old)),       # deleted folder with a live entry inside: must stay
            (inner, sfe(2, 2, old)),      # deleted folder on the way to that entry: must stay
            (tracked, sfe(1, 2, old)),    # live entry
            (empty, sfe(2, 2, old)),      # deleted folder with nothing left inside: may go
            (was, sfe(2, 1, old, 3)),     # deleted file inside it: may go
        ])
        con.commit()
        con.close()
        code, run_dir, state, out = self.go(SKIP + ["synced"], "--allow-untested")
        left = self.paths()
        for must_stay in (gone, inner, tracked):
            self.assertIn(must_stay, left)
        for may_go in (empty, was):
            self.assertNotIn(may_go, left)
        self.assertIn("kept: entries inside this folder remain", out)

    def test_entries_resilio_cannot_load_are_offered_only_with_its_own_log_as_evidence(self):
        self.make()
        sep = rc.INDEX_SEP
        lost = sep.join(("lost", "child"))
        con = sqlite3.connect(self.files_db)
        con.execute("insert into files values(?,?)", (lost, sfe(1, 2, time.time() - 9 * 86400)))   # no row for "lost"
        con.commit()
        con.close()
        rc._FAILED_TO_INSERT.clear()
        code, run_dir, state, out = self.go(SKIP + ["", "synced"])
        self.assertIsNone(state)                               # an entry without a parent, but Resilio has not complained
        self.assertIn("Resilio's log names 0 of them as entries it could not load", out)
        with open(os.path.join(self.storage, "sync.log"), "a", encoding="utf-8") as fh:
            fh.write(f'[2026-01-01 10:00:00.000] FC[AB:CD]: Failed to insert entry "{lost}"\n')
        rc._FAILED_TO_INSERT.clear()
        code, run_dir, state, out = self.go(SKIP + ["", "synced"])
        self.assertEqual([(r["table"], r["rows"], r["status"], r["problems"]) for r in state["db"]],
                         [("files", 1, "removed", [])])
        self.assertNotIn(lost, self.paths())
        self.assertEqual(len(self.paths()), 7)                 # nothing else was touched
        self.assertEqual(rc.main(["restore", run_dir, "--no-process-control"]), 0)
        self.assertIn(lost, self.paths())

    def test_archive_is_cleaned_as_two_separate_things(self):
        self.make()
        archive = os.path.join(self.synced, ".sync", "Archive")
        os.makedirs(os.path.join(archive, "docs"))
        made = {}
        # a.txt still exists in the synced folder, so its archived copies are earlier versions;
        # gone.bin does not, so its archived copy is the last copy of a deleted file
        for rel, age in ((os.path.join("a.txt"), 20), (os.path.join("a.1.txt"), 25), (os.path.join("docs", "gone.bin"), 20),
                         (os.path.join("docs", "recent.bin"), 1)):
            made[rel] = os.path.join(archive, rel)
            with open(made[rel], "wb") as fh:
                fh.write(b"v" * 1000)
            os.utime(made[rel], (time.time() - age * 86400,) * 2)
        self.assertEqual(rc.archived_original(os.path.join("docs", "report.2.txt")),
                         [os.path.join("docs", "report.2.txt"), os.path.join("docs", "report.txt")])
        key = lambda rel: rel.encode()
        con = sqlite3.connect(self.db)
        con.executemany("insert into deleted_files2 values(?,?,?)",
                        [(key(rel), H[1], b"d") for rel in made] + [(key("vanished.bin"), H[3], b"d")])
        con.commit()
        con.close()

        def index_rows():
            c = sqlite3.connect(self.db)
            try:
                return sorted(bytes(r[0]) for r in c.execute("select path from deleted_files2"))
            finally:
                c.close()

        # only the earlier versions: tier 2 and 3 are skipped, no unloadable entries, then yes / no
        code, run_dir, state, out = self.go(SKIP + ["", "synced", ""])
        self.assertIn("Earlier versions of files you still have:", out)
        self.assertFalse(os.path.exists(made["a.txt"]) or os.path.exists(made["a.1.txt"]))
        self.assertTrue(os.path.exists(made[os.path.join("docs", "gone.bin")]))      # the deleted file's copy stays
        self.assertTrue(os.path.exists(made[os.path.join("docs", "recent.bin")]))    # too recent for either
        self.assertTrue(os.path.exists(os.path.join(self.synced, "a.txt")))          # the current file is untouched
        self.assertEqual(index_rows(), sorted([key(os.path.join("docs", "gone.bin")), key(os.path.join("docs", "recent.bin"))]))
        self.assertEqual(sorted(r["category"] for r in state["items"]), ["archive_revisions"] * 2)
        self.assertEqual(rc.main(["restore", run_dir, "--no-process-control"]), 0)
        self.assertEqual(len(index_rows()), 5)
        self.assertTrue(os.path.exists(made["a.txt"]))
        # only the copies of deleted files: no / yes
        code, run_dir, state, out = self.go(SKIP + ["", "", "synced"])
        self.assertFalse(os.path.exists(made[os.path.join("docs", "gone.bin")]))
        self.assertTrue(os.path.exists(made["a.txt"]) and os.path.exists(made["a.1.txt"]))
        self.assertEqual([r["category"] for r in state["items"]], ["archive_deleted"])
        self.assertEqual(rc.main(["restore", run_dir, "--no-process-control"]), 0)
        self.assertTrue(os.path.exists(made[os.path.join("docs", "gone.bin")]))

    def test_the_work_is_counted_as_it_happens(self):
        self.make()
        rc.TALLY.reset()
        code, run_dir, state, out = self.go(SKIP + ["synced"])
        counts = rc.TALLY.counts
        self.assertEqual(counts["records_removed"], 5)        # 3 file rows and 2 piece-data rows; rehearsals excluded
        self.assertGreaterEqual(counts["records_read"], 7)    # at least every row of the files table
        self.assertGreater(counts["files_checked"], 0)
        self.assertGreater(counts["bytes_copied"], 0)         # the copies the rehearsals ran on
        self.assertEqual(rc.TALLY.doing, "")                  # no step is left named once the work is over
        with rc.doing("waiting"):
            self.assertEqual(rc.TALLY.doing, "waiting")
        self.assertEqual(rc.TALLY.doing, "")

    def test_a_large_copy_is_counted_piece_by_piece(self):
        src, dst = os.path.join(self.root, "src"), os.path.join(self.root, "dst")
        with open(src, "wb") as fh:
            fh.write(b"x" * 2500)
        rc.TALLY.reset()
        seen = []
        with mock.patch.object(rc, "COPY_CHUNK", 1000), \
                mock.patch.object(rc.TALLY, "checkpoint", lambda: seen.append(rc.TALLY.counts["bytes_copied"])):
            rc.copy_file(src, dst, stat=True)
        self.assertEqual(seen, [1000, 2000, 2500])
        with open(dst, "rb") as fh:
            self.assertEqual(fh.read(), b"x" * 2500)
        self.assertEqual(int(os.path.getmtime(dst)), int(os.path.getmtime(src)))

    def test_each_database_cleanup_is_rehearsed_on_a_copy_first(self):
        self.make()
        code, run_dir, state, out = self.go(SKIP + ["synced"])
        self.assertIn("Rehearsal on a copy first (files table): passed (3 rows removed and put back)", out)
        self.assertFalse(os.path.exists(os.path.join(run_dir, "rehearsal")))     # the copy is gone afterwards
        self.assertEqual(state["db"][0]["status"], "removed")
        self.assertEqual(rc.main(["restore", run_dir, "--no-process-control"]), 0)
        # a rehearsal that goes wrong stops that folder's cleanup before the real database is touched
        with mock.patch.object(rc, "rehearse", return_value=(False, "FAILED at undo: test")):
            code, run_dir, state, out = self.go(SKIP + ["synced"])
        self.assertIn("the rehearsal on a copy went wrong", out)
        self.assertEqual(len(self.paths()), 7)
        self.assertEqual((state or {}).get("db", []), [])
        # and it can be skipped
        code, run_dir, state, out = self.go(SKIP + ["synced"], "--no-rehearsal")
        self.assertNotIn("Rehearsal", out)
        self.assertEqual(state["db"][0]["status"], "removed")

    def test_row_is_kept_when_something_is_at_its_path(self):
        self.make()
        os.makedirs(os.path.join(self.synced, "old"))
        with open(os.path.join(self.synced, "old", "deleted2.txt"), "w") as fh:   # on disk, though the index says deleted
            fh.write("still here")
        code, run_dir, state, out = self.go(SKIP + ["synced"], "--allow-untested")
        self.assertEqual([(r["table"], r["rows"]) for r in state["db"]][0], ("files", 2))
        self.assertIn("old/deleted2.txt", self.paths())
        self.assertIn("kept: something is at this path on disk", out)
        self.assertTrue(state["db"][0]["none_on_disk_at_removal"])
        self.assertEqual(rc.came_back(run_dir, state), (2, [], []))

    def test_files_that_came_back_are_reported(self):
        self.make()
        code, run_dir, state, out = self.go(SKIP + ["synced"], "--allow-untested")
        self.assertEqual(rc.came_back(run_dir, state)[:2], (3, []))
        os.makedirs(os.path.join(self.synced, "old"))
        with open(os.path.join(self.synced, "old", "deleted1.txt"), "w") as fh:   # a peer sent it back
            fh.write("again")
        checked, back, notes = rc.came_back(run_dir, state)
        self.assertEqual((checked, back), (3, [(self.synced, "old/deleted1.txt")]))
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc.main(["report", run_dir])
        self.assertIn("1 of 3 deleted files whose rows this run removed are on disk again", buf.getvalue())
        self.assertTrue(os.path.isfile(os.path.join(run_dir, "came-back.csv")))
        self.assertTrue(os.path.exists(os.path.join(self.synced, "old", "deleted1.txt")))   # never deleted by the tool
        os.remove(state["db"][0]["backup"])                 # backup freed: the saved list is used instead
        self.assertEqual(rc.came_back(run_dir, state)[1], [(self.synced, "old/deleted1.txt")])

    def test_ignore_list_suggestions(self):
        t = {"churn_names": {"node_modules": 5000, ".git": 40},
             "churn_dirs": [[["proj", "runs"], 3000], [["a", "node_modules"], 9000]]}
        counts = {("p", "web"): 1000, ("p", "web", ".next"): 950, ("p", "web", "src"): 50, ("p", "web", ".next", "cache"): 900,
                  ("p", "web", ".next", "cache", "a"): 300, ("p", "web", ".next", "cache", "b"): 300, ("q", "docs"): 10}
        self.assertEqual(rc.churn_hotspots(counts), [[["p", "web", ".next", "cache"], 900], [["q", "docs"], 10]])
        text = "\n".join(rc.ignore_suggestions(t, 10000))
        self.assertIn("5,000  (50%)  inside folders named node_modules", text)
        self.assertIn("        node_modules", text)
        self.assertIn(f"        {rc.INDEX_SEP}proj{rc.INDEX_SEP}runs", text)
        self.assertNotIn(".git", text)                      # too few rows to matter
        self.assertNotIn(f"a{rc.INDEX_SEP}node_modules", text)   # already covered by the name
        self.assertEqual(rc.ignore_suggestions({"churn_names": {}, "churn_dirs": []}, 10000), [])

    def test_rows_a_peer_has_not_synced_past_are_kept(self):
        self.make(peer_sync_age_days=250)  # PeerA last synced 250 days ago
        code, run_dir, state, out = self.go(SKIP + ["synced"], "--allow-untested")
        self.assertEqual(state["db"][0]["rows"], 2)  # only the 400- and 300-day-old deletions
        self.assertIn("old/deleted2.txt", self.paths())  # deleted 200 days ago: PeerA may not know
        self.assertIn("new/deleted3.txt", self.paths())

    def test_folder_without_peers(self):
        self.make()
        raw = open(os.path.join(self.storage, "sync.dat"), "rb").read()
        i = raw.index(b"5:peersl"); j = raw.index(b"4:sized", i)
        with open(os.path.join(self.storage, "sync.dat"), "wb") as fh:
            fh.write(raw[:i] + b"5:peersle" + raw[j:])
        code, run_dir, state, out = self.go(SKIP + ["synced"], "--allow-untested")
        self.assertIn("No other device is recorded for this folder", out)
        self.assertNotIn("THIS ONLY LASTS", out)
        self.assertEqual(state["db"][0]["rows"], 3)

    def test_wrong_name_skips(self):
        self.make()
        code, run_dir, state, out = self.go(SKIP + ["sync"], "--allow-untested")
        self.assertIsNone(state)
        self.assertEqual(len(self.paths()), 7)

    def test_live_row_is_never_removed(self):
        self.make()
        real = rc.scan_folder

        def tampered(folder, opts, tmp_dir, now, tw, mw):
            res = real(folder, opts, tmp_dir, now, tw, mw)
            res["_tomb_paths"].append("a.txt")  # pretend the scan wrongly listed a live file
            res["tombstones"]["decisions"]["removable"] += 1
            return res

        with mock.patch.object(rc, "scan_folder", tampered):   # the rehearsal catches it before the real database
            code, run_dir, state, out = self.go(SKIP + ["synced"], "--allow-untested")
        self.assertIn("the rehearsal on a copy went wrong (FAILED at removal: failed: 1 rows are not what the scan saw", out)
        self.assertEqual(len(self.paths()), 7)
        with mock.patch.object(rc, "scan_folder", tampered):   # and so does the real removal, without a rehearsal
            code, run_dir, state, out = self.go(SKIP + ["synced"], "--allow-untested", "--no-rehearsal")
        self.assertTrue(state["db"][0]["status"].startswith("failed: 1 rows are not what the scan saw"))
        self.assertEqual(len(self.paths()), 7)
        self.assertEqual(len(self.hashes()), 6)

    def test_non_utf8_path_round_trips(self):
        self.make()
        con = sqlite3.connect(self.files_db)
        con.execute("insert into files values(CAST(? AS TEXT), ?)", (b"old/bad\xff name.txt", sfe(2, 1, NOW - 500 * DAY, 3)))
        con.commit()
        con.close()
        code, run_dir, state, out = self.go(SKIP + ["synced"], "--allow-untested")
        self.assertEqual((state["db"][0]["rows"], state["db"][0]["status"]), (4, "removed"))
        self.assertEqual(len(self.paths()), 4)
        self.assertEqual(rc.main(["restore", run_dir, "--no-process-control"]), 0)
        con = sqlite3.connect(self.files_db)
        self.assertEqual(con.execute("select count(*) from files where CAST(path AS BLOB) = ?",
                                     (b"old/bad\xff name.txt",)).fetchone()[0], 1)
        con.close()

    def test_all_three_tiers_in_one_run(self):
        self.make()
        code, run_dir, state, out = self.go(["", "", "", "", "", "y", "synced", "synced"], "--allow-untested")
        self.assertEqual({r["status"] for r in state["items"]}, {"moved"})
        self.assertEqual([(r["table"], r["rows"], r["status"]) for r in state["db"]],
                         [("meta", 2, "removed"), ("files", 3, "removed"), ("meta", 2, "removed")])
        self.assertEqual(self.hashes(), {H[1], H[4]})
        self.assertEqual(rc.main(["restore", run_dir, "--no-process-control"]), 0)
        self.assertEqual(len(self.paths()), 7)
        self.assertEqual(len(self.hashes()), 6)


if __name__ == "__main__":
    unittest.main()
