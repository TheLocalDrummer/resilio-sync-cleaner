"""Drives the window version on the fake setup, without a person: scan, tick rows, clean, undo, purge."""
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_scan import build, rc, H  # noqa: E402

try:
    import tkinter as tk
    import resilio_clean_gui as gui
    ROOT = tk.Tk()  # one root for the whole module: creating several in one process can hang on macOS
    ROOT.withdraw()
    HAVE_TK = True
except Exception:  # no Tk, or no display
    HAVE_TK = False


@unittest.skipUnless(HAVE_TK, "Tkinter or a display is not available")
class GuiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root_dir = os.path.realpath(self.tmp.name)
        self.storage, self.synced = build(self.root_dir)
        for name in ("ABCDEF.1.db", "ABCDEF.1.files.db"):
            con = sqlite3.connect(os.path.join(self.storage, name))
            con.execute("pragma journal_mode=wal")
            con.close()
        self.out = os.path.join(self.root_dir, "out")
        self.tk = ROOT
        self.app = gui.App(self.tk, storage=self.storage, backup_root=self.out, no_process_control=True,
                           allow_untested=True)

    def tearDown(self):
        self.pump(lambda: not self.app.busy)
        self.app.shutdown()
        self.tmp.cleanup()

    def pump(self, until, timeout=20):
        end = time.time() + timeout
        while time.time() < end:
            self.tk.update()
            if until():
                return
            time.sleep(0.02)
        self.fail(f"timed out; screen={self.app.screen} error={self.app.last_error}")

    def scan(self):
        self.app.start_scan()
        self.pump(lambda: self.app.screen in ("report", "failed"))
        self.assertEqual(self.app.screen, "report", self.app.last_error)

    def rows(self):
        return {(r["kind"], r["ref"] if isinstance(r["ref"], str) else None): (iid, r)
                for iid, r in self.app.rows.items()}

    def hashes(self):
        con = sqlite3.connect(os.path.join(self.storage, "ABCDEF.1.db"))
        try:
            return {bytes(r[0]) for r in con.execute("select hash from meta")}
        finally:
            con.close()

    def paths(self):
        con = sqlite3.connect(os.path.join(self.storage, "ABCDEF.1.files.db"))
        try:
            return sorted(r[0] for r in con.execute("select path from files"))
        finally:
            con.close()

    def test_start_screen_lists_the_folder_and_peers(self):
        self.assertEqual(self.app.screen, "start")
        self.assertEqual(list(self.app.folder_vars), [self.synced])

    def test_report_rows_and_defaults(self):
        self.scan()
        rows = self.rows()
        self.assertTrue(rows[("files", "upgrade_backups")][1]["checked"])        # on by default
        self.assertFalse(rows[("files", "unreferenced_db_sets")][1]["checked"])  # off by default
        self.assertFalse(rows[("meta", None)][1]["checked"])                     # database tiers are never pre-ticked
        self.assertFalse(rows[("rows", None)][1]["checked"])
        self.assertIn("WHAT COULD BE CLEANED", self.app.report_text)
        self.assertEqual(sorted(self.app.sections), ["database"])              # no Archive in this setup
        sec = self.app.sections["database"]
        self.assertIn("cleanups available", sec["summary"].cget("text"))
        self.assertEqual(sec["button"].cget("text"), "Show cleanups")           # the button says what it opens
        self.assertFalse(sec["open"])                                            # closed until asked for
        sec["toggle"]()
        self.assertTrue(sec["open"])
        self.app.toggle(rows[("meta", None)][0])
        self.assertTrue(self.app.rows[rows[("meta", None)][0]]["checked"])

    def test_every_option_and_row_has_a_tooltip(self):
        start = {tip.text for tip in self.app.tips}
        for key in ("folder", "reports", "days", "scan", "storage", "advanced", "check"):
            self.assertIn(gui.TIPS[key], start, key)
        self.assertNotIn(gui.TIPS["runs"], start)                 # nothing has been cleaned yet, so nothing to undo
        self.assertEqual(self.app.advanced.winfo_manager(), "")    # the options start out of sight
        self.app.toggle_advanced()
        self.assertEqual(self.app.advanced.winfo_manager(), "pack")
        self.app.toggle_advanced()
        self.assertEqual(self.app.advanced.winfo_manager(), "")
        self.assertNotIn("untested", gui.TIPS)          # no "experimental" option any more
        self.scan()
        texts = {tip.text for tip in self.app.tips}
        for key in ("tile_storage", "tile_avail", "tile_ticked", "tile_memory", "upgrade_backups", "rotated_logs",
                    "crash_dumps", "partial_downloads", "unreferenced_db_sets", "meta", "rows", "full_report",
                    "lists", "nothing", "clean"):
            self.assertIn(gui.TIPS[key], texts, key)
        tip = next(tp for tp in self.app.tips if tp.text == gui.TIPS["rows"])
        tip.show(at=(100, 100))
        self.tk.update()
        self.assertIsNotNone(tip.win)
        # placement: below the pointer, and always inside the tool's own window
        root = self.tk
        left, top = root.winfo_rootx(), root.winfo_rooty()
        right, bottom = left + root.winfo_width(), top + root.winfo_height()
        tip._pointer = (left + 300, top + 200)
        self.assertEqual(tip._place(None, 200, 60), (left + 314, top + 218))
        tip._pointer = (right + 500, top + 200)            # pointer reported far to the right
        self.assertEqual(tip._place(None, 200, 60)[0], right - 208)
        tip._pointer = (-1, -1)                            # a nonsense position: stay inside the window
        x, y = tip._place(None, 200, 60)
        self.assertTrue(left + 8 <= x <= right and top + 8 <= y <= bottom, (x, y))
        tip._pointer = (left + 300, bottom - 20)           # no room below: above the pointer
        self.assertLess(tip._place(None, 200, 60)[1], bottom - 20)
        self.app.show_runs()          # leaving the screen closes any open bubble
        self.assertIsNone(tip.win)
        self.assertIn(gui.TIPS["purge"], {tp.text for tp in self.app.tips})

    def test_check_from_the_window(self):
        self.assertIn(gui.TIPS["check"], {tip.text for tip in self.app.tips})
        before = self.paths()
        with mock.patch.object(gui.messagebox, "askyesnocancel", return_value=None):
            self.app.start_check()                       # cancelled: nothing starts
        self.assertEqual(self.app.screen, "start")
        with mock.patch.object(gui.messagebox, "askyesnocancel", return_value=False):
            self.app.start_check()                       # copies only
            self.pump(lambda: self.app.screen in ("check", "failed"))
        self.assertEqual(self.app.screen, "check", self.app.last_error)
        self.assertIn("then undoing it: passed (3 rows", self.app.check_text)
        self.assertTrue(self.app.session.check_passed)
        self.assertEqual(self.paths(), before)
        self.app.show_start()
        with mock.patch.object(gui.messagebox, "askyesnocancel", return_value=True):
            self.app.start_check()                       # with the small real test
            self.pump(lambda: self.app.screen in ("check", "failed"))
        self.assertIn("Small real write test: PASSED", self.app.check_text)
        self.assertEqual(self.paths(), ["a.txt", "dir", "gone.txt", "new/deleted3.txt"])

    def shown(self):
        out = []

        def walk(w):
            for child in w.winfo_children():
                try:
                    out.append(str(child.cget("text")))
                except tk.TclError:
                    pass
                walk(child)

        walk(self.app.body)
        return " | ".join(out)

    def test_check_result_is_a_short_plain_summary(self):
        with mock.patch.object(gui.messagebox, "askyesnocancel", return_value=False):
            self.app.start_check()
            self.pump(lambda: self.app.screen in ("check", "failed"))
        points = self.app.session.check_points
        self.assertEqual([ok for ok, _t in points], [True, True, True, None])   # the real test was not run
        shown = self.shown()
        self.assertIn("worked on a private copy", shown)
        self.assertIn("What to do next", shown)
        self.assertIn("Show details", shown)                 # the technical text is there, but folded away
        self.assertIn("SAFETY CHECK", self.app.check_text)

    def test_a_scan_can_be_cancelled_and_changes_nothing(self):
        before = sorted(os.listdir(self.storage))
        self.app.start_scan()
        self.assertIn(gui.TIPS["cancel"], {tip.text for tip in self.app.tips})
        self.app.request_cancel()
        self.pump(lambda: self.app.screen in ("report", "failed") and not self.app.busy)
        self.assertEqual(self.app.screen, "failed")
        self.assertTrue(self.app.cancelled)
        self.assertIsNone(self.app.cancel_btn)
        self.assertEqual(sorted(os.listdir(self.storage)), before)
        self.app.show_start()
        self.scan()                                          # and the next scan is not affected

    def test_progress_screen_counts_the_work(self):
        self.app.start_scan()
        self.assertEqual(self.app.ticker.cget("text"), "")       # nothing has been done yet
        self.pump(lambda: self.app.screen in ("report", "failed"))
        line = gui.ticker_text(gui.rc.TALLY)
        self.assertRegex(line, r"\d+ files? checked  ·  \d+ database records read")
        self.assertNotIn("moved", line)                          # a count that has not started is not shown
        tally = gui.rc.Tally()
        tally.doing = "compacting the database"
        tally.counts.update(files_moved=1, records_removed=48112, bytes_copied=3 * 1000 ** 3)
        self.assertEqual(gui.ticker_text(tally),
                         "Compacting the database…  ·  1 file moved  ·  48,112 records removed  ·  3.0 GB copied")
        self.app.show_start()
        self.app.show_progress("Again")
        self.assertEqual(gui.ticker_text(gui.rc.TALLY), "")      # each job starts from zero

    def test_past_cleanups_say_what_was_removed_and_whether_it_can_be_undone(self):
        self.scan()
        with mock.patch.object(gui.messagebox, "askyesno", return_value=True):
            self.app.clean_selected()
            self.pump(lambda: self.app.screen in ("done", "failed"))
            shown = self.shown()
            self.assertIn("Files", shown)                        # grouped the way the review screen is
            self.assertIn("Undo this cleanup…", shown)
            run = os.path.basename(self.app.session.run_dir)
            self.app.show_runs()
            self.assertEqual(self.app.runs_tree.item(run, "values")[0], "4 files")
            self.assertEqual(self.app.runs_tree.item(run, "values")[2], "Yes")
            self.app.purge_run(self.app.session.run_dir)
        self.assertEqual(self.app.runs_tree.item(run, "values")[2], "No, the space was freed")

    def test_safety_test_is_offered_on_the_review_screen_for_an_unproven_format(self):
        import struct
        self.app.shutdown()
        con = sqlite3.connect(os.path.join(self.storage, "ABCDEF.1.files.db"))
        data = bytes(con.execute("select data from files where path='a.txt'").fetchone()[0])
        con.execute("update files set data=? where path='a.txt'",
                    (data.replace(bytes([5, 6]) + struct.pack("<q", 5), bytes([4, 6]) + struct.pack("<I", 5)),))
        con.commit()
        con.close()
        self.app = gui.App(self.tk, storage=self.storage, backup_root=self.out, no_process_control=True)
        self.scan()
        self.assertIn(gui.TIPS["safety_test"], {tip.text for tip in self.app.tips})   # the button is there
        self.assertFalse(any(r["kind"] == "rows" and r["ok"] for r in self.app.rows.values()))
        with mock.patch.object(gui.messagebox, "askyesno", return_value=True), \
                mock.patch.object(gui.messagebox, "showinfo") as info:
            self.app.run_inline_test()
            self.pump(lambda: self.app.screen in ("report", "failed") and not self.app.busy)
        self.assertEqual(self.app.screen, "report", self.app.last_error)
        self.assertIn("Small real write test: PASSED", self.app.check_text)
        self.assertIn("Passed", info.call_args[0][1])

    def test_the_two_extra_cleanups_and_the_options_have_explanations(self):
        start = {tip.text for tip in self.app.tips}
        for key in ("archive_days", "rehearse"):
            self.assertIn(gui.TIPS[key], start, key)
        self.assertFalse(self.app._options().no_rehearsal)
        self.app.rehearse_var.set(False)
        self.assertTrue(self.app._options().no_rehearsal)
        self.assertEqual(self.app._options().archive_older_than, rc.ARCHIVE_MIN_AGE_DAYS)

    def test_no_reminder_when_only_files_were_cleaned(self):
        self.scan()
        with mock.patch.object(gui.messagebox, "askyesno", return_value=True):
            self.app.clean_selected()
            self.pump(lambda: self.app.screen in ("done", "failed"))
        self.assertEqual(self.app.others, [])

    def test_finish_without_cleaning_changes_nothing(self):
        self.scan()
        before = sorted(os.listdir(self.storage))
        self.app.finish_without_cleaning()
        self.pump(lambda: self.app.screen == "done")
        self.assertEqual(sorted(os.listdir(self.storage)), before)
        self.assertIsNone(self.app.session.state)

    def test_clean_everything_then_undo_then_purge(self):
        self.scan()
        rows = self.rows()
        self.app.toggle(rows[("meta", None)][0], True)
        self.app.toggle(rows[("rows", None)][0], True)
        with mock.patch.object(gui.messagebox, "askyesno", return_value=True), \
             mock.patch.object(gui.simpledialog, "askstring", return_value="synced"), \
             mock.patch.object(gui.messagebox, "showinfo"):
            self.app.clean_selected()
            self.pump(lambda: self.app.screen in ("done", "failed"))
        self.assertEqual(self.app.screen, "done", self.app.last_error)

        def texts(w, out):
            for child in w.winfo_children():
                try:
                    out.append(str(child.cget("text")))
                except tk.TclError:
                    pass
                texts(child, out)
            return out

        shown = " | ".join(texts(self.app.body, []))
        self.assertIn("PeerA, PeerB still have the deleted-file records", shown)  # the reminder on the Finished screen
        self.assertIn("Resilio's storage folder was", shown)
        self.assertIn("reduced to", shown)
        state = self.app.session.state
        self.assertEqual({r["status"] for r in state["items"]}, {"moved"})
        self.assertEqual([(r["table"], r["rows"], r["status"]) for r in state["db"]],
                         [("meta", 2, "removed"), ("files", 3, "removed"), ("meta", 2, "removed")])
        self.assertEqual(self.hashes(), {H[1], H[4]})
        self.assertEqual(self.paths(), ["a.txt", "dir", "gone.txt", "new/deleted3.txt"])
        self.assertFalse(os.path.exists(os.path.join(self.storage, "crash.dmp")))

        run_dir = self.app.session.run_dir
        self.assertEqual([r["name"] for r in self.app.list_runs()], [os.path.basename(run_dir)])
        self.assertGreater(self.app.list_runs()[0]["disk"], 0)       # storage size at that run's scan
        self.app.show_start()
        self.assertIn(gui.TIPS["runs"], {tp.text for tp in self.app.tips})   # now there is a past cleanup to go back to
        self.app.show_runs()
        self.assertEqual(self.app.runs_tree.selection(), (os.path.basename(run_dir),))   # the newest is already selected
        with mock.patch.object(gui.messagebox, "showinfo") as info:
            self.app.came_back_run(run_dir)
        self.assertIn("None. 3 deleted files", info.call_args[0][1])
        self.app.show_runs()
        self.assertIn(gui.TIPS["came_back"], {tp.text for tp in self.app.tips})
        self.assertIn("Now: Resilio's storage folder is", self.app.now_text)
        self.assertIn("Resilio is not running", self.app.now_text)
        with mock.patch.object(gui.messagebox, "askyesno", return_value=True):
            self.app.restore_run(run_dir)
            self.pump(lambda: self.app.screen == "done")
        self.assertIsNone(self.app.last_error)
        self.assertEqual(len(self.hashes()), 6)
        self.assertEqual(len(self.paths()), 7)
        self.assertTrue(os.path.exists(os.path.join(self.storage, "crash.dmp")))

    def test_wrong_folder_name_removes_nothing(self):
        self.scan()
        rows = self.rows()
        for iid, r in self.app.rows.items():
            self.app.toggle(iid, r["kind"] == "meta")
        with mock.patch.object(gui.simpledialog, "askstring", return_value="nope"), \
             mock.patch.object(gui.messagebox, "showinfo") as info:
            self.app.clean_selected()
        self.assertEqual(self.app.screen, "report")
        self.assertTrue(info.called)
        self.assertEqual(len(self.hashes()), 6)
        self.assertIsNotNone(rows)

    def test_declining_the_file_question_removes_nothing(self):
        self.scan()
        with mock.patch.object(gui.messagebox, "askyesno", return_value=False):
            self.app.clean_selected()
        self.assertEqual(self.app.screen, "report")
        self.assertTrue(os.path.exists(os.path.join(self.storage, "crash.dmp")))

    def test_purge_from_earlier_runs(self):
        self.scan()
        with mock.patch.object(gui.messagebox, "askyesno", return_value=True):
            self.app.clean_selected()  # default ticks: the four file categories
            self.pump(lambda: self.app.screen in ("done", "failed"))
            run_dir = self.app.session.run_dir
            self.assertTrue(os.path.isdir(os.path.join(run_dir, "backup")))
            self.app.purge_run(run_dir)
        self.assertFalse(os.path.exists(os.path.join(run_dir, "backup")))
        self.assertEqual(self.app.screen, "runs")
        self.assertEqual(self.app.list_runs()[0]["files"], 0)

    def test_tier3_warning_text_reaches_the_dialog(self):
        self.scan()
        for iid, r in self.app.rows.items():
            self.app.toggle(iid, r["kind"] == "rows")
        with mock.patch.object(gui.simpledialog, "askstring", return_value=None) as asked, \
             mock.patch.object(gui.messagebox, "showinfo"):
            self.app.clean_selected()
        text = asked.call_args[0][1]
        self.assertIn("THIS ONLY LASTS IF EVERY DEVICE IS CLEANED", text)
        self.assertIn("PeerA, PeerB", text)
        self.assertEqual(len(self.paths()), 7)


if __name__ == "__main__":
    unittest.main()
