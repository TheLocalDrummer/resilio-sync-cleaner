"""Builds a small fake Resilio setup and checks the scan and report against known numbers."""
import json
import os
import sqlite3
import struct
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import resilio_clean as rc  # noqa: E402

NOW = time.time()
DAY = 86400
SECRET = b"TOPSECRETFOLDERKEY"


def benc(v):
    if isinstance(v, int):
        return b"i%de" % v
    if isinstance(v, bytes):
        return b"%d:%s" % (len(v), v)
    if isinstance(v, str):
        return benc(v.encode())
    if isinstance(v, list):
        return b"l" + b"".join(benc(x) for x in v) + b"e"
    return b"d" + b"".join(benc(k) + benc(x) for k, x in v.items()) + b"e"


def sfe(state, kind, changed, size=None, h=None):
    out = b"1SFE\x00" + bytes([2, 2, state, 2, 4, kind]) + bytes([5, 3]) + struct.pack("<q", int(changed))
    if size is not None:
        out += bytes([5, 6]) + struct.pack("<q", size)
    if h:
        out += bytes([1, 7]) + struct.pack("<I", len(h)) + h
    out += bytes([4, 0x0a]) + struct.pack("<I", 0o644)
    nested = b"1SFE\x00" + bytes([1, 1]) + struct.pack("<I", 1) + b"x"
    return out + bytes([1, 0x20]) + struct.pack("<I", len(nested)) + nested


H = {n: bytes([n]) * 20 for n in range(1, 8)}


def build(root, peer_sync_age_days=1, unsynced=0):
    storage, synced = os.path.join(root, "storage"), os.path.join(root, "synced")
    os.makedirs(os.path.join(storage, "sync-v1.0-1.backup"))
    os.makedirs(os.path.join(synced, ".sync"))
    share = "ABCDEF.1"
    sync = {"folders": [{
        "path": synced, "service_folder": 0,
        "key": {"secret": SECRET},
        "fc": {"db_name": share + ".db", "db_locate_in_prefs_folder": 0, "prefs_folder_name": ".sync"},
        "peers": [{"name": "PeerA", "last_sync_completed": int(NOW - peer_sync_age_days * DAY), "last_seen": int(NOW)},
                  {"name": "PeerB", "last_sync_completed": int(NOW), "last_seen": int(NOW)}],
        "size": {"unsyncedSizeOnPeer_files": unsynced, "unsyncedSizeOnPeer_size": unsynced * 100},
        "last_sync_completed": int(NOW - 3600),
    }, {"license": SECRET}]}
    with open(os.path.join(storage, "sync.dat"), "wb") as fh:
        fh.write(benc(sync))
    with open(os.path.join(storage, "settings.dat"), "wb") as fh:
        fh.write(benc({"v": 0x03010002}))

    def put(name, size, age_days=0):
        p = os.path.join(storage, name)
        with open(p, "wb") as fh:
            fh.write(b"x" * size)
        t = NOW - age_days * DAY
        os.utime(p, (t, t))

    put("sync-v1.0-1.backup/old.db", 1000)
    put("sync.log.1.zip", 200)
    put("sync.log", 50)
    put("crash.dmp", 300)
    put(share + ".availability", 400)
    put("ORPHAN.2.db", 500)

    with open(os.path.join(synced, "a.txt"), "w") as fh:
        fh.write("hello")
    stale = os.path.join(synced, ".sync", "AA" * 20 + ".!sync")
    live = os.path.join(synced, ".sync", "07" * 20 + ".!sync")
    fresh = os.path.join(synced, ".sync", "BB" * 20 + ".!sync")
    for p, age in ((stale, 30), (live, 30), (fresh, 1)):
        with open(p, "wb") as fh:
            fh.write(b"p" * 10)
        os.utime(p, (NOW - age * DAY, NOW - age * DAY))

    f = sqlite3.connect(os.path.join(storage, share + ".files.db"))
    f.execute("CREATE TABLE files(path TEXT NOT NULL PRIMARY KEY, data BLOB NOT NULL) WITHOUT ROWID")
    f.executemany("insert into files values(?,?)", [
        ("a.txt", sfe(1, 1, NOW - 10 * DAY, 5, H[1])),               # live, on disk
        ("gone.txt", sfe(1, 1, NOW - 10 * DAY, 5, H[1])),            # live row, missing on disk
        ("dir", sfe(1, 2, NOW - 10 * DAY)),                          # live folder row, missing on disk
        ("old/deleted1.txt", sfe(2, 1, NOW - 400 * DAY, 7, H[2])),   # removable
        ("old/deleted2.txt", sfe(2, 1, NOW - 200 * DAY, 7, H[3])),   # removable
        ("new/deleted3.txt", sfe(2, 1, NOW - 5 * DAY, 7, H[4])),     # too new
        ("new/shared.txt", sfe(2, 1, NOW - 300 * DAY, 5, H[1])),     # removable; hash still used by a.txt
    ])
    f.commit()
    f.close()
    d = sqlite3.connect(os.path.join(storage, share + ".db"))
    d.execute("CREATE TABLE deleted_files2(path BLOB NOT NULL PRIMARY KEY, hash BLOB NOT NULL, data BLOB NOT NULL) WITHOUT ROWID")
    d.execute("CREATE TABLE meta(hash BLOB NOT NULL PRIMARY KEY, data BLOB NOT NULL)")
    d.execute("CREATE TABLE partial_meta(path BLOB NOT NULL PRIMARY KEY, data BLOB NOT NULL)")
    d.executemany("insert into meta values(?,?)", [(H[n], b"m" * 80) for n in (1, 2, 3, 4, 5, 6)])  # 5, 6 unreferenced
    d.execute("insert into partial_meta values(?,?)", (H[7], b"x"))
    d.commit()
    d.close()
    return storage, synced


def run(root, storage, *extra):
    out = os.path.join(root, "out")
    code = rc.main(["run", "--storage", storage, "--backup-root", out, "--no-process-control", "--report-only",
                    *extra])
    runs = sorted(os.listdir(out)) if os.path.isdir(out) else []
    rep = None
    if runs:
        with open(os.path.join(out, runs[-1], "report.json")) as fh:
            rep = json.load(fh)
    return code, rep, os.path.join(out, runs[-1]) if runs else None


class ScanTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.realpath(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def cats(self, rep):
        return {c["id"]: c for c in rep["categories"]}

    def test_counts(self):
        storage, synced = build(self.root)
        code, rep, run_dir = run(self.root, storage)
        self.assertEqual(code, 0)
        self.assertEqual(rep["resilio_version"], "3.1.2")
        c = self.cats(rep)
        self.assertEqual((c["upgrade_backups"]["items"], c["upgrade_backups"]["bytes"]), (1, 1000))
        self.assertEqual((c["rotated_logs"]["items"], c["rotated_logs"]["bytes"]), (1, 200))
        self.assertEqual((c["crash_dumps"]["items"], c["crash_dumps"]["bytes"]), (1, 300))
        self.assertNotIn("availability_cache", c)  # saved by Resilio at every clean quit; not waste
        self.assertEqual((c["unreferenced_db_sets"]["items"], c["unreferenced_db_sets"]["bytes"]), (1, 500))
        self.assertEqual(c["partial_downloads"]["items"], 1)  # stale only: one is in partial_meta, one is fresh
        self.assertEqual(c["unreferenced_meta"]["items"], 2)
        self.assertEqual(c["unreferenced_meta"]["bytes"], 200)
        self.assertEqual(c["old_tombstones"]["items"], 3)
        self.assertEqual(c["unreferenced_meta"]["status"], "ready")            # tier 2 was tested on 3.1.2
        self.assertEqual(c["old_tombstones"]["status"], "ready")               # and so was tier 3

        fr = rep["folders"][0]
        self.assertEqual(fr["files"]["alive"], 3)
        self.assertEqual(fr["files"]["tombstones"], 4)
        self.assertEqual(fr["files"]["alive_missing_on_disk"], 2)
        self.assertEqual(fr["meta"]["rows"], {"alive": 1, "removable_tombstones": 2, "kept_tombstones": 1,
                                              "unreferenced": 2})
        self.assertEqual(fr["tombstones"]["decisions"], {"removable": 3, "kept: newer than 180 days": 1})
        self.assertEqual(fr["partials"], {"in_folder": 3, "listed_in_partial_meta": 1, "partial_meta_rows": 1,
                                          "leftover": 1})
        self.assertTrue(all(ch["ok"] for ch in fr["checks"]), fr["checks"])

        with open(os.path.join(run_dir, "manifest", "meta.csv")) as fh:
            rows = fh.read().splitlines()
        self.assertEqual(len(rows), 1 + 4)  # header + 2 unreferenced + 2 removable-tombstone-only
        with open(os.path.join(run_dir, "manifest", "tombstones.csv")) as fh:
            self.assertEqual(len(fh.read().splitlines()), 1 + 4)
        self.assertFalse(os.path.exists(os.path.join(run_dir, "tmp")))

    def test_waits_for_a_quiet_index_before_quitting(self):
        storage, _synced = build(self.root) if hasattr(self, "root") else build(self.tmp.name)
        wal = os.path.join(storage, "ABCDEF.1.files.db-wal")
        with open(wal, "wb") as fh:
            fh.write(b"x")
        slept = []

        def fake_sleep(sec):            # after the first wait, pretend the last write was long ago
            slept.append(sec)
            old = time.time() - 3600
            for n in os.listdir(storage):
                os.utime(os.path.join(storage, n), (old, old))

        self.assertTrue(rc.wait_until_idle(storage, quiet=60, limit=300, sleep=fake_sleep))
        self.assertEqual(len(slept), 1)
        os.utime(wal, None)             # busy and it stays busy: gives up after the limit, says so
        self.assertFalse(rc.wait_until_idle(storage, quiet=60, limit=10, sleep=lambda sec: os.utime(wal, None)))

    def test_nothing_is_changed_and_no_secrets(self):
        storage, synced = build(self.root)

        def snapshot():
            out = {}
            for base in (storage, synced):
                for r, _d, files in os.walk(base):
                    for f in files:
                        p = os.path.join(r, f)
                        st = os.stat(p)
                        out[p] = (st.st_size, st.st_mtime_ns)
            return out

        before = snapshot()
        code, rep, run_dir = run(self.root, storage)
        self.assertEqual(snapshot(), before)
        for r, _d, files in os.walk(run_dir):
            for f in files:
                with open(os.path.join(r, f), "rb") as fh:
                    self.assertNotIn(SECRET, fh.read(), f)

    def test_peer_behind_keeps_rows(self):
        storage, _ = build(self.root, peer_sync_age_days=250)
        code, rep, _ = run(self.root, storage)
        d = rep["folders"][0]["tombstones"]["decisions"]
        # only the 400- and 300-day-old deletions predate PeerA's last sync (250 days ago, minus the margin)
        self.assertEqual(d, {"removable": 2, "kept: PeerA has not synced since": 1, "kept: newer than 180 days": 1})

    def test_waiting_files_are_reported(self):
        storage, _ = build(self.root, unsynced=12)
        code, rep, _ = run(self.root, storage)
        # files waiting to upload say nothing about old deletions, so they no longer hold rows back
        self.assertEqual(rep["folders"][0]["tombstones"]["decisions"], {"removable": 3, "kept: newer than 180 days": 1})
        with open(os.path.join(_, "report.txt")) as fh:
            txt = fh.read()
        self.assertIn("SYNC WAS IN PROGRESS: 12 files", txt)
        self.assertIn("Folder last fully synced:", txt)

    def test_undecodable_record_fails_check(self):
        storage, _ = build(self.root)
        f = sqlite3.connect(os.path.join(storage, "ABCDEF.1.files.db"))
        f.execute("insert into files values('weird', ?)", (b"1SFE\x00\x09\x09junk",))
        f.commit()
        f.close()
        code, rep, _ = run(self.root, storage)
        bad = [c for c in rep["folders"][0]["checks"] if not c["ok"]]
        self.assertEqual([c["name"] for c in bad], ["every index record decodes"])

    def test_live_hash_missing_from_meta_blocks_tier2(self):
        storage, _ = build(self.root)
        d = sqlite3.connect(os.path.join(storage, "ABCDEF.1.db"))
        d.execute("delete from meta where hash=?", (H[1],))
        d.commit()
        d.close()
        code, rep, _ = run(self.root, storage)
        bad = [c for c in rep["folders"][0]["checks"] if not c["ok"]]
        self.assertEqual([(c["name"], c["blocks"]) for c in bad], [("content hash is the key into meta", [2])])

    def test_pending_wal_is_read_from_a_copy(self):
        storage, _ = build(self.root)
        db = os.path.join(storage, "ABCDEF.1.files.db")
        keep = sqlite3.connect(db)
        keep.execute("pragma journal_mode=wal")
        keep.execute("insert into files values('late.txt', ?)", (sfe(1, 1, NOW, 5, H[1]),))
        keep.commit()  # stays in the WAL while this connection is open
        other = sqlite3.connect(db)
        other.execute("select count(*) from files").fetchone()
        self.assertGreater(os.path.getsize(db + "-wal"), 0)
        size_before = os.path.getsize(db)
        code, rep, _ = run(self.root, storage)
        self.assertEqual(rep["folders"][0]["files"]["alive"], 4)  # the row in the WAL was seen
        self.assertEqual(os.path.getsize(db), size_before)        # and the original was not checkpointed
        self.assertTrue(rep["folders"][0]["notes"])
        keep.close()
        other.close()

    def test_windows_extended_folder_paths_are_made_plain(self):
        self.assertEqual(rc.plain_path("\\\\?\\E:\\synced"), "E:\\synced")
        self.assertEqual(rc.plain_path("\\\\?\\UNC\\nas\\share\\x"), "\\\\nas\\share\\x")
        self.assertEqual(rc.plain_path("/Users/me/synced"), "/Users/me/synced")
        self.assertEqual(rc.plain_path("C:\\Users\\Me\\x"), "C:\\Users\\Me\\x")

    def test_windows_style_index_paths(self):
        storage, _ = build(self.root)
        f = sqlite3.connect(os.path.join(storage, "ABCDEF.1.files.db"))
        f.execute("delete from files")
        f.executemany("insert into files values(?,?)", [
            ("a.txt", sfe(1, 1, NOW - 10 * DAY, 5, H[1])),
            ("docs\\old\\x.txt", sfe(2, 1, NOW - 400 * DAY, 7, H[2])),
            ("docs\\y.txt", sfe(2, 1, NOW - 300 * DAY, 7, H[3])),
            ("pics\\z.txt", sfe(2, 1, NOW - 300 * DAY, 7, H[4])),
        ])
        f.commit()
        f.close()
        with mock.patch.object(rc, "INDEX_SEP", "\\"):
            code, rep, _ = run(self.root, storage)
        t = rep["folders"][0]["tombstones"]
        self.assertEqual({k: v[0] for k, v in t["by_top"].items()}, {"docs": 2, "pics": 1})

    def test_sqlite_temp_files_are_found_when_old(self):
        storage, _ = build(self.root)
        for name, age in (("etilqs_OLDxxxxxxxxxx", 30), ("etilqs_NEWxxxxxxxxxx", 0)):
            p = os.path.join(storage, name)
            with open(p, "wb") as fh:
                fh.write(b"t" * 70)
            os.utime(p, (NOW - age * DAY, NOW - age * DAY))
        code, rep, _ = run(self.root, storage)
        c = self.cats(rep)["sqlite_temp"]
        self.assertEqual((c["items"], c["bytes"], c["status"]), (1, 70, "ready"))

    def test_backup_root_inside_synced_folder_is_refused(self):
        storage, synced = build(self.root)
        code = rc.main(["run", "--storage", storage, "--backup-root", os.path.join(synced, "bk"),
                        "--no-process-control"])
        self.assertEqual(code, 2)
        self.assertFalse(os.path.exists(os.path.join(synced, "bk")))


class DeviceNameTest(unittest.TestCase):
    """A file in the Archive named like a Windows device (NUL, CON...) used to stop the scan on Windows."""

    def test_names_windows_reserves(self):
        for rel in ("nul", "NUL", "docs/nul.txt", "a\\Con", "x/COM1.log", "lpt9", "aux "):
            self.assertTrue(rc.device_name(rel), rel)
        for rel in ("null", "console.txt", "docs/nul1", "com10", "annul/file"):
            self.assertFalse(rc.device_name(rel), rel)

    def test_archive_scan_survives_such_a_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = os.path.realpath(tmp)
            root = os.path.join(tmp, "synced")
            arch = os.path.join(root, ".sync", "Archive")
            os.makedirs(os.path.join(arch, "docs"))
            for rel in ("ok.txt", os.path.join("docs", "nul")):
                with open(rc.extended_path(os.path.join(arch, rel)), "wb") as fh:   # extended: a real file on Windows
                    fh.write(b"x" * 10)
                os.utime(rc.extended_path(os.path.join(arch, rel)), (time.time() - 40 * 86400,) * 2)
            con = sqlite3.connect(":memory:")
            con.execute("create table deleted_files2(path, hash, data)")
            try:
                summary, prunable, _keys = rc.scan_archive(os.path.join(root, ".sync"), root, con, 14, time.time())
            finally:
                con.close()
                if rc.SYS == "Windows":    # the ordinary cleanup cannot remove a file called nul
                    os.remove(rc.extended_path(os.path.join(arch, "docs", "nul")))
            self.assertEqual((summary["files"], summary["bytes"]), (2, 20))
            offered = sorted(rel for _p, rel, _s in prunable["deleted"])
            if rc.SYS == "Windows":
                self.assertEqual(summary["reserved"], 1)
                self.assertEqual(offered, ["ok.txt"])             # the device-named file is never offered
            else:
                self.assertEqual(summary["reserved"], 0)
                self.assertEqual(offered, [os.path.join("docs", "nul"), "ok.txt"])


if __name__ == "__main__":
    unittest.main()
