#!/usr/bin/env python3
"""Capture the screens of the window version, for the README and for reviewing a change. macOS only.

    python3 dev/screenshots.py OUT_DIR [DEMO_DIR]

Builds a generated installation with realistic sizes in DEMO_DIR (default /Users/Shared/resilio-demo, which must
not exist yet and is removed afterwards), walks the window through the safety check, a scan, a cleanup and the
past-cleanups screen, and saves one PNG per screen. No real installation is touched. The program running this
script needs the Screen Recording permission.
"""
import hashlib
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from unittest import mock

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))
import tkinter as tk  # noqa: E402
from test_scan import DAY, NOW, build, sfe  # noqa: E402
import resilio_clean_gui as gui  # noqa: E402

TITLE_BAR = 28  # points above the window's content that belong to the window


def digest(*parts):
    return hashlib.sha1(repr(parts).encode()).digest()


def enlarge(storage):
    """Give the small test installation the proportions of a long-used one, without using real disk space."""
    for name, size in (("sync-v1.0-1.backup/old.db", 1_700_000_000), ("sync.log.1.zip", 84_000_000),
                       ("crash.dmp", 6_200_000), ("ORPHAN.2.db", 38_000_000), ("sync.log", 52_000_000)):
        os.truncate(os.path.join(storage, name), size)   # sparse: the size is reported, the blocks are not used
    files, meta = [], []
    for i in range(42_000):       # present files, each with its piece data
        h = digest("live", i)
        files.append((f"Photos/{2019 + i % 7}/IMG_{i:05d}.jpg", sfe(1, 1, NOW - (30 + i % 900) * DAY, 3_000_000, h)))
        meta.append((h, b"m" * 160))
    for i in range(61_000):       # deleted long ago, in folders that churn
        area = ("Projects/website/node_modules", "Projects/app/build", "Projects/app/.git/objects")[i % 3]
        h = digest("old", i)
        files.append((f"{area}/{i % 400:03d}/part{i:05d}", sfe(2, 1, NOW - (200 + i % 500) * DAY, 4_000, h)))
        meta.append((h, b"m" * 120))
    for i in range(9_000):        # deleted recently: kept
        files.append((f"Projects/app/build/tmp{i:05d}.o", sfe(2, 1, NOW - (i % 150) * DAY, 4_000, digest("new", i))))
    for i in range(48_000):       # piece data of earlier versions of changed files
        meta.append((digest("stale", i), b"m" * 1_500))
    con = sqlite3.connect(os.path.join(storage, "ABCDEF.1.files.db"))
    con.executemany("insert into files values(?,?)", files)
    con.commit()
    con.close()
    # previous versions in the folder's Archive, most of them old enough to be offered
    archive = os.path.join(os.path.dirname(storage), "synced", ".sync", "Archive", "Projects", "app")
    os.makedirs(archive)
    rows = []
    for i in range(180):
        name = f"export-{i:03d}.json"
        path = os.path.join(archive, name)
        with open(path, "wb"):
            pass
        os.truncate(path, 18_000_000)
        age = (3 + i % 26) * DAY
        os.utime(path, (NOW - age, NOW - age))
        rows.append((os.path.join("Projects", "app", name).encode(), digest("arch", i), b"d"))
        if i % 3:   # two in three are earlier versions of a file that is still there; the rest were deleted
            current = os.path.join(os.path.dirname(storage), "synced", "Projects", "app", name)
            os.makedirs(os.path.dirname(current), exist_ok=True)
            with open(current, "wb"):
                pass
    con = sqlite3.connect(os.path.join(storage, "ABCDEF.1.db"))
    con.executemany("insert or ignore into meta values(?,?)", meta)
    con.executemany("insert into deleted_files2 values(?,?,?)", rows)
    con.commit()
    con.close()


def main(argv):
    if len(argv) < 2 or sys.platform != "darwin":
        sys.exit(__doc__)
    out = argv[1]
    demo = os.path.abspath(argv[2] if len(argv) > 2 else "/Users/Shared/resilio-demo")
    if os.path.exists(demo):
        sys.exit(f"{demo} already exists. Remove it or name another folder.")
    os.makedirs(out, exist_ok=True)
    os.makedirs(demo)
    try:
        storage, _synced = build(demo)
        enlarge(storage)
        for name in ("ABCDEF.1.db", "ABCDEF.1.files.db"):
            con = sqlite3.connect(os.path.join(storage, name))
            con.execute("pragma journal_mode=wal")
            con.close()

        root = tk.Tk()
        root.geometry("+60+60")
        app = gui.App(root, storage=storage, backup_root=os.path.join(demo, "reports"), no_process_control=True)
        root.lift()
        root.attributes("-topmost", True)

        def pump(until=lambda: False, seconds=0.8):
            end = time.time() + seconds
            while time.time() < end:
                root.update()
                if until():
                    break
                time.sleep(0.02)
            for _ in range(15):
                root.update()
                time.sleep(0.02)

        def shot(name):
            pump()
            x, y, w, h = root.winfo_rootx(), root.winfo_rooty(), root.winfo_width(), root.winfo_height()
            subprocess.run(["screencapture", "-x", "-o", "-R", f"{x},{y - TITLE_BAR},{w},{h + TITLE_BAR}",
                            os.path.join(out, name + ".png")], check=True)
            print(name)

        shot("1-start")
        app.toggle_advanced()
        shot("1b-start-advanced")
        app.toggle_advanced()
        with mock.patch.object(gui.messagebox, "askyesnocancel", return_value=False):
            app.start_check()
            pump(lambda: app.screen in ("check", "failed"), 180)
        shot("5-check")
        app.show_start()
        app.start_scan()
        pump(lambda: app.screen in ("report", "failed"), 120)
        shot("2-review")
        for sec in app.sections.values():
            sec["toggle"](True)
        for iid in app.rows:
            app.toggle(iid, True)
        shot("2b-review-open")
        with mock.patch.object(gui.messagebox, "askyesno", return_value=True), \
                mock.patch.object(gui.simpledialog, "askstring", return_value="synced"), \
                mock.patch.object(gui.messagebox, "showinfo"):
            app.clean_selected()
            pump(lambda: app.screen in ("done", "failed"), 180)
        shot("3-finished")
        app.show_runs()
        shot("4-past-cleanups")
        root.destroy()
    finally:
        shutil.rmtree(demo, ignore_errors=True)


if __name__ == "__main__":
    main(sys.argv)
