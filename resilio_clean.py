#!/usr/bin/env python3
"""Resilio Sync Cleaner: find and remove what Resilio Sync never tidies away.

Flow: stop -> scan -> check -> report -> prompt -> backup -> clean -> verify -> restart.
Cleanups: loose files in the storage folder; unused piece data (piece data no file row refers to); old
deleted-file rows, which only stay gone if every device syncing the folder is cleaned before Resilio starts again
on any; entries Resilio cannot load; and a folder's Archive, as earlier versions and as copies of deleted files.
In the code these are tiers 1 to 6; the user never sees those numbers.
Database cleanups are offered where the index has a format they were proven on, or with --allow-untested.
Standard library only; Python 3.8+.
"""
import argparse
import collections
import contextlib
import csv
import json
import os
import pathlib
import platform
import re
import shutil
import signal
import sqlite3
import struct
import subprocess
import sys
import time

VERSION = "0.2.0"
# Where each database cleanup has been run for real. The tool does not trust version numbers: it compares the
# format of each folder's index (below) with the formats these runs had.
SEEN_ON = {2: ["macOS, Resilio Sync 3.1.2", "Windows, Resilio Sync 2.7.3"],
           3: ["macOS, Resilio Sync 3.1.2", "Windows, Resilio Sync 2.7.3"]}
# What a cleanup relies on in an index. Anything else in it may differ without mattering.
RELIED_SQL = {"files": "CREATE TABLE files(path TEXT NOT NULL PRIMARY KEY, data BLOB NOT NULL) WITHOUT ROWID",
              "meta": "CREATE TABLE meta(hash BLOB NOT NULL PRIMARY KEY, data BLOB NOT NULL)"}
RELIED_FIELDS = {2: 2, 3: 5, 4: 2, 6: 5, 7: 1, 19: 1}   # record field -> how it is stored (type code)
RELIED_FIELD_NAMES = {2: "state", 3: "last change", 4: "kind", 6: "size", 7: "content hash", 19: "link hash"}
TYPE_NAMES = {1: "bytes", 2: "a one-byte number", 4: "a 32-bit number", 5: "a 64-bit number"}
PROVEN_ENCODINGS = {2: {"UTF-8", "UTF-16LE"}, 3: {"UTF-8", "UTF-16LE"}}   # text encoding of the databases, per cleanup
KNOWN_FIELDS = {2, 3, 4, 6, 7, 8, 9, 10, 11, 13, 14, 15, 16, 17, 18, 19, 21, 22, 29, 31, 32, 34, 36, 38, 41, 43, 44,
                46, 47, 48, 49, 50}
FORMAT_REASON = "index format not proven for this cleanup"
ROW_MEMORY_BYTES = 600       # measured on one Mac: about 550-650 bytes of Resilio memory per index row
KNOWN_TABLES = {
    "files": {"files"},
    "db": {"meta", "deleted_files2", "partial_meta"},
}
MEMORY_SETTLE = 1800        # Resilio peaks while loading its index; memory read sooner after a start is not comparable
IDLE_QUIET = 60              # Resilio must not have written to its index for this long before it is asked to quit
IDLE_WAIT = 300              # ... and the tool waits at most this long for that
ARCHIVE_MIN_AGE_DAYS = 14    # Resilio empties a folder's Archive itself after 30 days; this tool can do it sooner
MIN_UPTIME = 180             # don't ask Resilio to quit sooner than this after it started
PEER_MARGIN = 86400          # a peer must have synced this long after a deletion
PARTIAL_MIN_AGE = 7 * 86400  # leftover .!sync files younger than this are kept
AGE_BUCKETS = [(7, "<7d"), (30, "<30d"), (90, "<90d"), (365, "<1y")]
SYS = platform.system()
# Resilio stores index paths with the separator of the system it runs on: backslashes on Windows.
INDEX_SEP = "\\" if SYS == "Windows" else "/"
# Folder names that tools fill and empty constantly. Each file that comes and goes there leaves a deleted-file row.
CHURN_NAMES = {"node_modules", ".git", "__pycache__", ".venv", "venv", ".cache", ".pytest_cache", ".mypy_cache",
               ".ruff_cache", ".tox", ".gradle", ".next", ".nuxt", ".turbo", ".parcel-cache", "target", "build",
               "dist", "out", "tmp", "temp", ".tmp", "logs", "checkpoints", "wandb", ".ipynb_checkpoints",
               "DerivedData", ".idea", ".vs"}
MANUAL_QUIT_WAIT = 600       # seconds to wait for a person to quit Resilio when the tool cannot (Windows tray app)


class Abort(Exception):
    pass


class Tally:
    """Running counts of the work done so far, for a progress display.

    The thread doing the work adds to them; a display only reads. "doing" names a long single step (waiting for
    Resilio to close, compacting a database) during which the counts stand still. "checkpoint", when set, is
    called on every count and may raise to stop the work.
    """
    KINDS = ("files_checked", "records_read", "files_moved", "files_deleted", "records_removed", "bytes_copied",
             "db_steps")

    def __init__(self):
        self.checkpoint = None
        self.reset()

    def reset(self):
        self.counts = dict.fromkeys(self.KINDS, 0)
        self.doing = ""


TALLY = Tally()
DB_STEP = 20_000             # SQLite reports back after this many of its own steps while a statement runs
COPY_CHUNK = 4 * 1024 * 1024


def note(kind, n=1):
    TALLY.counts[kind] += n
    if TALLY.checkpoint:
        TALLY.checkpoint()


@contextlib.contextmanager
def doing(what):
    """Name the step under way for the progress display, for as long as the block runs."""
    before, TALLY.doing = TALLY.doing, what
    try:
        yield
    finally:
        TALLY.doing = before


def _db_step():
    TALLY.counts["db_steps"] += DB_STEP
    return 0


def copy_file(src, dst, stat=False):
    """Copy a file in pieces, counting the bytes, so a large copy shows as progress."""
    with open(src, "rb") as fin, open(dst, "wb") as fout:
        while True:
            chunk = fin.read(COPY_CHUNK)
            if not chunk:
                break
            fout.write(chunk)
            note("bytes_copied", len(chunk))
    if stat:
        shutil.copystat(src, dst)


# ---------------------------------------------------------------- decoding

def bdecode(b, i=0):
    c = b[i:i + 1]
    if c == b"i":
        j = b.index(b"e", i)
        return int(b[i + 1:j]), j + 1
    if c == b"l":
        i += 1
        out = []
        while b[i:i + 1] != b"e":
            v, i = bdecode(b, i)
            out.append(v)
        return out, i + 1
    if c == b"d":
        i += 1
        out = {}
        while b[i:i + 1] != b"e":
            k, i = bdecode(b, i)
            v, i = bdecode(b, i)
            out[k.decode("latin-1")] = v
        return out, i + 1
    j = b.index(b":", i)
    n = int(b[i:j])
    return b[j + 1:j + 1 + n], j + 1 + n


def load_bencoded(path):
    with open(path, "rb") as fh:
        raw = fh.read()
    try:
        return bdecode(raw)[0], raw
    except Exception as e:
        raise Abort(f"cannot parse {os.path.basename(path)}: {e.__class__.__name__}")


_U32 = struct.Struct("<I").unpack_from
_I64 = struct.Struct("<q").unpack_from


def sfe_fields(b):
    """Top-level fields of a 1SFE record as {tag: value}. Raises on anything unrecognised."""
    if b[:4] != b"1SFE" or b[4] != 0:
        raise ValueError("not a 1SFE v0 record")
    i, n, out = 5, len(b), {}
    while i < n:
        t, tag = b[i], b[i + 1]
        i += 2
        if t == 2:
            v = b[i]
            i += 1
        elif t == 4:
            v = _U32(b, i)[0]
            i += 4
        elif t == 5:
            v = _I64(b, i)[0]
            i += 8
        elif t == 1:
            ln = _U32(b, i)[0]
            i += 4
            v = b[i:i + ln]
            if len(v) != ln:
                raise ValueError("truncated field")
            i += ln
        else:
            raise ValueError(f"unknown field type {t}")
        out.setdefault(tag, v)
    return out


def sfe_layout(b):
    """The (tag, type) pairs of a 1SFE record's top-level fields, without reading the values."""
    i, n, out = 5, len(b), []
    while i < n:
        t, tag = b[i], b[i + 1]
        i += 2
        out.append((tag, t))
        if t == 2:
            i += 1
        elif t == 4:
            i += 4
        elif t == 5:
            i += 8
        elif t == 1:
            i += 4 + _U32(b, i)[0]
        else:
            raise ValueError(f"unknown field type {t}")
    return out


def text(v):
    return v.decode("utf-8", "surrogateescape") if isinstance(v, bytes) else v


# ---------------------------------------------------------------- helpers

def human(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1000


def churn_hotspots(counts, top=8):
    """The folders most deleted-file rows sit in, as [[path parts], rows].

    Starts from the biggest two-level folders and walks down while one subfolder holds most of the rows, so the
    result names the folder that actually churns (project/web/.next/cache) and not the whole project.
    """
    children = collections.defaultdict(list)
    for key, n in counts.items():
        if len(key) > 2:
            children[key[:-1]].append((n, key))
    out = []
    for key, n in sorted(((k, v) for k, v in counts.items() if len(k) == 2), key=lambda kv: -kv[1])[:top]:
        while children.get(key):
            best_n, best = max(children[key])
            if best_n < 0.7 * n:
                break
            key, n = best, best_n
        out.append([list(key), n])
    return out


KIND_NAMES = {"1": "files", "2": "folders", "3": "symlinks", "4": "empty files", "5": "other entries"}


def glance_lines(rep):
    """Report lines about Resilio as a whole: what fills its storage folder, its memory over time, crashes."""
    L = ["", "RESILIO AT A GLANCE"]
    parts = rep.get("storage_breakdown") or {}
    total = sum(parts.values())
    if total:
        L.append("  What fills the storage folder:")
        for kind, n in parts.items():
            if n >= total / 500:
                L.append(f"    {human(n):>10}  {100 * n / total:>3.0f}%  {kind}")
    sessions = rep.get("memory_history") or []
    if sessions:
        L.append("  Memory, as Resilio itself logged it (it uses more while loading after a start):")
        for se in sessions[-6:]:
            L.append(f"    started {time.strftime('%Y-%m-%d %H:%M', time.localtime(se['start']))}, ran {se['minutes']:>4} min:"
                     f"  peak {human(se['peak']):>9}, last reading {human(se['last']):>9}")
        long = [se for se in sessions if se["minutes"] >= MEMORY_SETTLE // 60]
        if long:
            L.append(f"    Settled level (last reading of runs over {MEMORY_SETTLE // 60} min): "
                     + ", ".join(human(se["last"]) for se in long[-4:]))
    else:
        L.append("  Memory history: Resilio's log has no memory readings to show.")
    dumps = rep.get("crash_dumps") or []
    L.append(f"  Crashes: {len(dumps)} crash dump(s) in the storage folder"
             + (": " + ", ".join(dumps[-6:]) if dumps else ". Dumps already cleaned up are not counted."))
    return L


def folder_stats_lines(fr):
    """Report lines about one folder's index: what it is made of, where live files are, growth, format."""
    f, L = fr["files"], []
    live, dead = f["alive"], f["tombstones"]
    if live:
        L.append(f"  Make-up: for every 100 entries Resilio tracks here, it also remembers {100 * dead / live:.0f} deleted ones.")
    for label, key in (("Tracked now", "live"), ("Remembered as deleted", "deleted")):
        k = fr.get("kinds", {}).get(key) or {}
        if k:
            L.append(f"    {label}: " + ", ".join(f"{n:,} {KIND_NAMES.get(kind, 'kind ' + kind)}"
                                                 for kind, n in sorted(k.items(), key=lambda kv: -kv[1])))
    top = fr.get("live_top") or {}
    if top and live:
        L.append("  Where the tracked entries are (top-level folders):")
        for name, n in list(top.items())[:8]:
            L.append(f"    {n:>10,}  {100 * n / live:>3.0f}%  {name}")
    months = fr.get("tombstones", {}).get("by_month") or {}
    if months:
        recent = list(months.items())[-12:]
        peak = max(n for _m, n in recent) or 1
        L.append("  Deletions still remembered, by month (how fast the index has been growing):")
        for month, n in recent:
            L.append(f"    {month}  {n:>9,}  {'#' * max(1, round(30 * n / peak))}")
        if len(months) > 12:
            L.append(f"    earlier  {sum(n for _m, n in list(months.items())[:-12]):>9,}")
        L.append("    Rows already removed, by a cleanup or by Resilio, are not in this count.")
    fmt = fr.get("format") or {}
    if fmt:
        free = fmt["files_db"]["free_bytes"] + fmt["main_db"]["free_bytes"]
        L.append(f"  Unused space inside the index databases: {human(free)}"
                 + (" (a rebuild would give it back)" if free > 10_000_000 else ""))
    return L


def format_lines(fr):
    """Report lines: is this folder's index in a format the database cleanups were proven on, and if not, why."""
    fmt = fr.get("format") or {}
    if "fingerprint" not in fmt:
        return []
    L = [f"  Index format {fmt['fingerprint']} (text stored as {fmt['files_db']['encoding']}):"]
    for tier, label in ((2, "removing unused piece data"), (3, "removing old deleted-file rows")):
        probs = fmt["problems"][str(tier)]
        if not probs:
            L.append(f"    {label}: proven on this format ({'; '.join(SEEN_ON[tier])})")
        elif tier in fmt.get("proven_here", []):
            L.append(f"    {label}: proven on this machine by the small real write test")
        else:
            L.append(f"    {label}: NOT proven on this format, because:")
            L += [f"      - {p}" for p in probs]
            L.append("      To prove it here, run the check with its small real test"
                     + (" (resilio-clean check --write-test)." if tier == 3
                        else "; that test covers deleted-file rows only, so this one also needs --allow-untested."))
    if fmt.get("new_fields"):
        L.append(f"    Entries carry fields this tool has not seen before ({', '.join(map(str, fmt['new_fields']))}). "
                 "They are ignored; any that point at piece data still count as a reference.")
    return L


def extra_cleanup_lines(fr):
    """Report lines about entries Resilio cannot load and about the folder's Archive."""
    L = []
    u = fr.get("unloadable") or {}
    if u.get("without_parent"):
        L.append(f"  Entries whose parent folder has no row: {u['without_parent']:,}. "
                 f"Resilio's log names {u['confirmed']:,} of them as entries it could not load.")
        if u["confirmed"]:
            L.append("    Resilio logs an error for each at every start and leaves it out. Removing their rows stops that.")
    a = fr.get("archive") or {}
    if a.get("files") or a.get("index_rows"):
        days = a["min_age_days"]
        L.append(f"  Archive: {a['files']:,} files, {human(a['bytes'])}. Resilio keeps the previous copy here when another "
                 "device changes or deletes a file, and empties it by itself after 30 days.")
        for kind, label in (("revisions", "Earlier versions of files you still have"),
                            ("deleted", "Copies of files that were deleted")):
            part = a[kind]
            L.append(f"    {label + ':':<42} {part['files']:>7,} files {human(part['bytes']):>10}   "
                     f"older than {days} days: {part['old_files']:,} files, {human(part['old_bytes'])}")
        if a.get("stale_rows"):
            L.append(f"    Index rows for files no longer in the Archive: {a['stale_rows']:,}")
        if a.get("reserved"):
            L.append(f"    Not offered: {a['reserved']:,} files whose names Windows reserves for devices (such as NUL). "
                     "This tool leaves those alone.")
    return L


def ignore_suggestions(t, total):
    """Report lines: which folders produce the deleted-file rows, and IgnoreList lines that would stop it."""
    names = {k: v for k, v in t.get("churn_names", {}).items() if v >= 100}
    dirs = [(parts, n) for parts, n in t.get("churn_dirs", []) if n >= 1000 and not any(c in names for c in parts)]
    if not total or not (names or dirs):
        return []
    L = ["  Where the deleted-file rows come from, and how to stop new ones:"]
    for name, n in names.items():
        L.append(f"    {n:>10,}  ({100 * n / total:.0f}%)  inside folders named {name}")
    for parts, n in dirs[:6]:
        L.append(f"    {n:>10,}  ({100 * n / total:.0f}%)  inside {INDEX_SEP.join(parts)}")
    L.append("    Files that come and go in these folders are what fills the index. If a folder here does not need")
    L.append("    to be synced, add its line below to .sync/IgnoreList in this synced folder, on every device.")
    L.append("    Resilio then stops tracking it: no new rows, and it is no longer synced. Leave out anything you")
    L.append("    do want synced. This tool does not edit that file. Candidate lines:")
    for name in names:
        L.append(f"        {name}")
    for parts, n in dirs[:6]:
        L.append(f"        {INDEX_SEP}{INDEX_SEP.join(parts)}")
    return L


def running_for(seconds):
    if seconds is None:
        return ""
    return f" (running for {seconds / 3600:.1f} h)" if seconds >= 5400 else f" (running for {max(1, round(seconds / 60))} min)"


def current_usage(storage, resilio=None):
    """What Resilio uses right now: {"disk", "memory", "uptime", "settled"}; None where unknown."""
    resilio = resilio or Resilio()
    pids = resilio.pids()
    up = resilio.uptime(pids[0]) if pids else None
    return {"disk": tree_size(storage) if os.path.isdir(storage) else None,
            "memory": resilio.rss_bytes() if pids else None, "uptime": up,
            "settled": bool(pids) and up is not None and up >= MEMORY_SETTLE}


def usage_now(rep, resilio=None, now=None):
    """Lines comparing disk and memory now with what the scan of a run saw."""
    L = []
    now = now or current_usage(rep["storage"], resilio)
    if now["disk"] is not None:
        L.append(f"  Disk:   {human(rep['storage_bytes'])} at the scan, {human(now['disk'])} now"
                 if now["disk"] != rep["storage_bytes"] else f"  Disk:   {human(now['disk'])}, unchanged since the scan")
    before = rep.get("resilio_rss_before")
    was = f"{human(before)} before" + running_for(rep.get("resilio_uptime_before")) if before else "not known before"
    if now["memory"] is None:
        L.append(f"  Memory: {was}; Resilio is not running now")
    else:
        L.append(f"  Memory: {was}, {human(now['memory'])} now" + running_for(now["uptime"]))
        if not now["settled"]:
            L.append(f"          Resilio uses extra memory while it loads. Compare again once it has run for "
                     f"{MEMORY_SETTLE // 60} minutes.")
    return L


def bucket(age_days):
    for limit, name in AGE_BUCKETS:
        if age_days < limit:
            return name
    return ">=1y"


def parse_days(s):
    m = re.fullmatch(r"(\d+)d?", s.strip())
    if not m:
        raise argparse.ArgumentTypeError("use a number of days, e.g. 180d")
    return int(m.group(1))


def tree_size(path):
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            note("files_checked")
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


def is_inside(child, parent):
    child, parent = os.path.realpath(child), os.path.realpath(parent)
    try:
        return os.path.commonpath([child, parent]) == parent
    except ValueError:
        return False


def run_cmd(args, timeout=30):
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout.strip(), p.stderr.strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, "", str(e)


# ---------------------------------------------------------------- process control

def windows_end_session(pids):
    """Ask a Windows program to shut down the way Windows itself does at sign-out. Returns the windows reached.

    Resilio Sync on Windows ignores an ordinary close request (it only hides in the tray), but it saves its
    state and exits on these two messages. They only reach windows in the same desktop session, so this does
    nothing when the tool runs over SSH or as a service.
    """
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
    except (ImportError, AttributeError):
        return 0
    pids, wins = set(pids), []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def each(hwnd, _lparam):
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in pids:
            wins.append(hwnd)
        return True

    user32.EnumWindows(each, 0)
    result = ctypes.c_size_t()
    for message, wparam in ((0x0011, 0), (0x0016, 1)):  # WM_QUERYENDSESSION, then WM_ENDSESSION
        for hwnd in wins:
            user32.SendMessageTimeoutW(wintypes.HWND(hwnd), message, wparam, 0, 2, 5000, ctypes.byref(result))
    return len(wins)


def last_index_write(storage):
    """When Resilio last wrote to one of its index databases (newest change time of *.db and *.db-wal)."""
    newest = 0.0
    try:
        for name in os.listdir(storage):
            if name.endswith((".db", ".db-wal")):
                try:
                    newest = max(newest, os.path.getmtime(os.path.join(storage, name)))
                except OSError:
                    pass
    except OSError:
        pass
    return newest


def wait_until_idle(storage, quiet=None, limit=None, sleep=time.sleep):
    """Wait until Resilio has stopped writing to its index, so a quit does not catch it mid-update.

    Seen on Resilio 3.1.2: quit two minutes after files changed, it came back having forgotten those changes,
    then treated another device's older copies as newer and overwrote later edits with them. Returns True when
    the index was quiet, False when the wait ran out.
    """
    quiet = IDLE_QUIET if quiet is None else quiet
    limit = IDLE_WAIT if limit is None else limit
    waited, told = 0, False
    while True:
        since = time.time() - last_index_write(storage)
        if since >= quiet:
            return True
        if waited >= limit:
            print(f"  Resilio Sync is still writing to its index after {limit // 60} minutes; going ahead anyway.")
            return False
        if not told:
            print(f"  Resilio Sync is busy recording file changes; waiting until it has been quiet for {quiet} s "
                  f"(at most {limit // 60} minutes)...")
            told = True
        step = min(5, max(1, quiet - since))
        sleep(step)
        waited += step


class Resilio:
    """Find, stop and restart the Resilio Sync process. Never force-kills."""

    def __init__(self):
        self.restart = None  # how to start it again, set by stop()
        self.stop_requested = None

    def pids(self):
        if SYS == "Windows":
            rc, out, _ = run_cmd(["tasklist", "/FI", "IMAGENAME eq Resilio Sync.exe", "/FO", "CSV", "/NH"])
            return [int(r[1]) for r in csv.reader(out.splitlines())
                    if len(r) > 1 and r[0].lower() == "resilio sync.exe"]
        name = "Resilio Sync" if SYS == "Darwin" else "rslsync"
        rc, out, _ = run_cmd(["pgrep", "-x", name])
        return [int(x) for x in out.split()] if rc == 0 else []

    def rss_bytes(self):
        total = 0
        for pid in self.pids():
            if SYS == "Windows":
                rc, out, _ = run_cmd(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"])
                for r in csv.reader(out.splitlines()):
                    if len(r) > 4:
                        total += int(re.sub(r"\D", "", r[4]) or 0) * 1024
            else:
                rc, out, _ = run_cmd(["ps", "-o", "rss=", "-p", str(pid)])
                if rc == 0 and out.strip().isdigit():
                    total += int(out.strip()) * 1024
        return total or None

    def uptime(self, pid):
        """Seconds since the process started, or None if unknown."""
        if SYS == "Windows":
            rc, out, _ = run_cmd(["powershell", "-NoProfile", "-Command",
                                  f"[int]((Get-Date) - (Get-Process -Id {int(pid)}).StartTime).TotalSeconds"])
            return int(out) if rc == 0 and out.strip().isdigit() else None
        rc, out, _ = run_cmd(["ps", "-o", "etime=", "-p", str(pid)])
        m = re.fullmatch(r"(?:(?:(\d+)-)?(\d+):)?(\d+):(\d+)", out.strip())
        if rc != 0 or not m:
            return None
        d, h, mi, sec = (int(x or 0) for x in m.groups())
        return ((d * 24 + h) * 60 + mi) * 60 + sec

    def stop(self, wait=60):
        pids = self.pids()
        if not pids:
            return False
        # Quitting Resilio while it is still loading its index crashed it once (a quit 22 s after start).
        up = self.uptime(pids[0])
        if up is not None and up < MIN_UPTIME:
            print(f"  Resilio Sync started {up:.0f} s ago; waiting {MIN_UPTIME - up:.0f} s so it finishes loading...")
            time.sleep(MIN_UPTIME - up)
            pids = self.pids()
            if not pids:
                return False
        if getattr(self, "storage", None):
            self.was_idle = wait_until_idle(self.storage)
            pids = self.pids()
            if not pids:
                return False
        self.stop_requested = time.time()
        if SYS == "Darwin":
            rc, comm, _ = run_cmd(["ps", "-o", "comm=", "-p", str(pids[0])])
            app = comm.split(".app/")[0] + ".app" if ".app/" in comm else None
            self.restart = ["open", app] if app else ["open", "-a", "Resilio Sync"]
            rc, _, err = run_cmd(["osascript", "-e", 'tell application "Resilio Sync" to quit'], timeout=wait)
            if rc != 0:
                print(f"  quit request failed ({err.splitlines()[-1] if err else rc}); sending SIGTERM instead")
                for pid in pids:
                    os.kill(pid, signal.SIGTERM)
        elif SYS == "Linux":
            unit = None
            for scope in ([], ["--user"]):
                rc, out, _ = run_cmd(["systemctl", *scope, "is-active", "resilio-sync"])
                if out == "active":
                    unit = ["systemctl", *scope]
            if unit:
                self.restart = unit + ["start", "resilio-sync"]
                rc, _, err = run_cmd(unit + ["stop", "resilio-sync"], timeout=wait)
                if rc != 0:
                    raise Abort(f"could not stop the resilio-sync service: {err}")
            else:
                try:
                    with open(f"/proc/{pids[0]}/cmdline", "rb") as fh:
                        self.restart = [a.decode() for a in fh.read().split(b"\0") if a]
                except OSError:
                    self.restart = None
                for pid in pids:
                    os.kill(pid, signal.SIGTERM)
        else:
            rc, exe, _ = run_cmd(["powershell", "-NoProfile", "-Command",
                                  "(Get-Process -Name 'Resilio Sync' | Select-Object -First 1).Path"])
            self.restart = [exe, "/MINIMIZED"] if rc == 0 and exe else None
            # Resilio on Windows is a tray app that ignores an ordinary close request. It does shut down cleanly
            # on the messages Windows sends at sign-out, so try those first. It is never forced. If it still
            # does not quit (the tool runs in another session, over SSH for instance), a person has to exit it.
            if windows_end_session(pids):
                for _ in range(30):
                    if not self.pids():
                        return True
                    time.sleep(1)
            run_cmd(["taskkill", "/IM", "Resilio Sync.exe"])
            for _ in range(10):
                if not self.pids():
                    return True
                time.sleep(1)
            print("  Please exit Resilio Sync yourself: right-click its icon near the clock and choose Exit.")
            print(f"  Waiting up to {MANUAL_QUIT_WAIT // 60} minutes for it to close...")
            self.stop_requested = time.time()
            wait = MANUAL_QUIT_WAIT
        deadline = time.time() + wait
        while time.time() < deadline:
            if not self.pids():
                return True
            time.sleep(1)
        raise Abort("Resilio Sync did not quit within %d s. Quit it yourself and run again." % wait)

    def start(self):
        if not self.restart:
            print("  Could not work out how to restart Resilio Sync. Please start it yourself.")
            return False
        try:
            extra = {"start_new_session": True}
            if SYS == "Windows":  # detach, so Resilio outlives this tool and its console
                extra = {"creationflags": getattr(subprocess, "DETACHED_PROCESS", 0)
                         | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
            subprocess.Popen(self.restart, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             stdin=subprocess.DEVNULL, **extra)
        except OSError as e:
            print(f"  Restart failed ({e}). Please start Resilio Sync yourself.")
            return False
        for _ in range(20):
            if self.pids():
                break
            time.sleep(1)
        else:
            print("  Resilio Sync did not appear within 20 s. Please check it.")
            return False
        time.sleep(30)  # appearing is not enough: make sure it stays up
        if not self.pids():
            print("  Resilio Sync started but exited within 30 s. Please start it yourself and check it.")
            return False
        return True


# ---------------------------------------------------------------- setup discovery

def find_storage(explicit):
    if explicit:
        cands = [explicit]
    elif SYS == "Darwin":
        cands = ["~/Library/Application Support/Resilio Sync"]
    elif SYS == "Windows":
        cands = [os.path.join(os.environ.get("APPDATA", ""), "Resilio Sync")]
    else:
        cands = ["~/.config/resilio-sync", "/var/lib/resilio-sync"]
    for c in cands:
        c = os.path.expanduser(c)
        if os.path.isfile(os.path.join(c, "sync.dat")):
            return c
    raise Abort("no Resilio Sync storage folder found (looked in: %s). Use --storage." % ", ".join(cands))


def plain_path(path):
    """Windows stores folder paths in extended form (\\\\?\\E:\\folder). Return the ordinary form."""
    if path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[8:]
    if path.startswith("\\\\?\\"):
        return path[4:]
    return path


def extended_path(p):
    """On Windows, the extended form of a path: no 260-character limit, and names such as NUL are taken literally."""
    if SYS != "Windows":
        return p
    p = p.replace("/", "\\")   # the extended form takes backslashes only
    if not p.startswith("\\\\?\\"):
        p = ("\\\\?\\UNC\\" + p[2:]) if p.startswith("\\\\") else "\\\\?\\" + p
    return p


def disk_path(root, index_path):
    """Where an index entry lives on disk. On Windows in extended form, so paths over 260 characters work."""
    return extended_path(os.path.join(root, *index_path.split(INDEX_SEP)))


_DEVICE_NAMES = {"CON", "PRN", "AUX", "NUL"} | {f"{d}{n}" for d in ("COM", "LPT") for n in range(1, 10)}


def device_name(rel):
    """True if any part of a relative path is a name Windows reserves for a device (NUL, CON, COM1, nul.txt...).

    Windows resolves such a name to the device instead of the file unless the path is in extended form, so a file
    called that cannot be handled like any other.
    """
    return any(part.split(".")[0].rstrip(" ").upper() in _DEVICE_NAMES for part in re.split(r"[\\/]", rel))


def read_setup(storage):
    """Folder list from sync.dat. Only the fields listed here are ever read; keys and licenses are not."""
    sync, raw = load_bencoded(os.path.join(storage, "sync.dat"))
    settings = {}
    if os.path.isfile(os.path.join(storage, "settings.dat")):
        settings, _ = load_bencoded(os.path.join(storage, "settings.dat"))
    v = settings.get("v")
    # e.g. 0x03010002 is 3.1.2 (Resilio's own log prints it that way): major, minor, then a 16-bit patch number
    version = f"{v >> 24}.{(v >> 16) & 255}.{v & 0xFFFF}" if isinstance(v, int) and 0 <= v < 2**32 else None
    folders = []
    for f in sync.get("folders", []):
        if not isinstance(f, dict) or not f.get("path"):
            continue
        fc = f.get("fc") or {}
        db_name = text(fc.get("db_name") or b"")
        path = plain_path(text(f["path"]))
        prefs = os.path.join(path, text(fc.get("prefs_folder_name") or b".sync"))
        peers = [{"name": text(p.get("name") or b"?"),
                  "last_sync_completed": p.get("last_sync_completed") or 0,
                  "last_seen": p.get("last_seen") or 0}
                 for p in f.get("peers", []) if isinstance(p, dict)]
        folders.append({
            "path": path,
            "service": bool(f.get("service_folder")),
            "share": db_name[:-3] if db_name.endswith(".db") else None,
            "db_dir": prefs if fc.get("db_locate_in_prefs_folder") else storage,
            "prefs": prefs,
            "peers": peers,
            "unsynced_files": (f.get("size") or {}).get("unsyncedSizeOnPeer_files"),
            "unsynced_bytes": (f.get("size") or {}).get("unsyncedSizeOnPeer_size"),
            "last_sync_completed": f.get("last_sync_completed") or 0,
        })
    return {"folders": folders, "version": version, "sync_raw": raw,
            "state_saved_at": os.path.getmtime(os.path.join(storage, "sync.dat"))}


# ---------------------------------------------------------------- database access

def wal_size(db):
    try:
        return os.path.getsize(db + "-wal")
    except OSError:
        return 0


def check_unlocked(db):
    """Take and release the write lock without writing. Only called when the WAL is empty or absent."""
    con = sqlite3.connect(db, timeout=2, isolation_level=None)
    try:
        con.execute("BEGIN IMMEDIATE")
        con.execute("ROLLBACK")
    except sqlite3.OperationalError as e:
        raise Abort(f"{os.path.basename(db)} is still locked ({e}). Is Resilio Sync running?")
    finally:
        con.close()


def text_codec(con):
    """(codec, error handler) for the bytes a database stores its text in."""
    enc = con.execute("pragma encoding").fetchone()[0].upper()
    return {"UTF-16LE": ("utf-16-le", "surrogatepass"),
            "UTF-16BE": ("utf-16-be", "surrogatepass")}.get(enc, ("utf-8", "surrogateescape"))


def db_format(con):
    """Layout facts of one database: what a cleanup relies on, plus how much free space it holds."""
    def pragma(name):
        return con.execute(f"pragma {name}").fetchone()[0]
    schema = {r[0]: " ".join((r[1] or "").split())
              for r in con.execute("select name, sql from sqlite_master where type in ('table', 'index') order by name")}
    return {"encoding": pragma("encoding"), "user_version": pragma("user_version"),
            "application_id": pragma("application_id"), "page_size": pragma("page_size"),
            "free_bytes": pragma("freelist_count") * pragma("page_size"), "schema": schema}


def storage_breakdown(storage):
    """Bytes in the storage folder by what they are."""
    out = collections.Counter()
    for name in os.listdir(storage):
        p = os.path.join(storage, name)
        try:
            size = tree_size(p) if os.path.isdir(p) else os.lstat(p).st_size
        except OSError:
            continue
        low = name.lower()
        if re.search(r"\.db(-wal|-shm)?$", low):
            kind = "index databases"
        elif low.startswith("sync.log") or low.endswith(".log"):
            kind = "logs"
        elif low.endswith(".dmp"):
            kind = "crash dumps"
        elif re.fullmatch(r"sync-v.+\.backup", low):
            kind = "upgrade backups"
        elif low.endswith((".dat", ".dat.old", ".dat.new")):
            kind = "settings and state"
        elif low.endswith((".exe", ".dll")):
            kind = "the program itself"
        else:
            kind = "other"
        out[kind] += size
    return dict(out.most_common())


_MEM_LINE = re.compile(rb"\[(\d{4})-?(\d\d)-?(\d\d) (\d\d):(\d\d):(\d\d)[^\]]*\] CoreState: Total memory: \d+, used by Sync: (\d+)")


def memory_history(storage, tail_bytes=40_000_000):
    """Resilio writes its own memory use to sync.log about once a minute. Returns its recent sessions.

    A session is one run of Resilio from start to exit: {"start", "end", "minutes", "peak", "last"}.
    Reads only the end of the log, and returns [] when the log is missing or has no such lines.
    """
    path = os.path.join(storage, "sync.log")
    try:
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - tail_bytes))
            data = fh.read()
    except OSError:
        return []
    sessions, prev_t, prev_v = [], None, None
    for m in _MEM_LINE.finditer(data):
        y, mo, d, h, mi, sec, v = (int(x) for x in m.groups())
        try:
            t = time.mktime((y, mo, d, h, mi, sec, 0, 0, -1))
        except (OverflowError, ValueError):
            continue
        # a fresh start reports a small figure; a long gap means Resilio was not running in between
        if prev_t is None or t - prev_t > 600 or (v < 300_000_000 and prev_v is not None and v < prev_v * 0.4):
            sessions.append({"start": t, "end": t, "peak": v, "last": v, "readings": 0})
        cur = sessions[-1]
        cur["end"], cur["last"], cur["peak"] = t, v, max(cur["peak"], v)
        cur["readings"] += 1
        prev_t, prev_v = t, v
    for cur in sessions:
        cur["minutes"] = round((cur["end"] - cur["start"]) / 60)
    return sessions[-12:]


def format_fingerprint(fmt):
    """A short id of the parts of an index format that a cleanup relies on."""
    import hashlib
    relied = [fmt["files_db"]["schema"].get("files"), fmt["main_db"]["schema"].get("meta"),
              fmt["files_db"]["encoding"].upper(),
              sorted((int(tag), sorted(types)) for tag, types in fmt.get("fields", {}).items()
                     if int(tag) in RELIED_FIELDS)]
    return hashlib.sha1(json.dumps(relied).encode()).hexdigest()[:12]


def format_problems(fmt, tier):
    """Why this index format is not one the given cleanup was proven on, in plain words. Empty when it is."""
    out = []
    if fmt["files_db"]["schema"].get("files") != RELIED_SQL["files"]:
        out.append("the table of file entries is laid out differently from every index this tool has cleaned")
    if fmt["main_db"]["schema"].get("meta") != RELIED_SQL["meta"]:
        out.append("the table of piece data is laid out differently from every index this tool has cleaned")
    for tag, expected in RELIED_FIELDS.items():
        seen = {int(t) for t in fmt.get("fields", {}).get(str(tag), {})}
        if seen and seen != {expected}:
            out.append(f"the {RELIED_FIELD_NAMES[tag]} of an entry (field {tag}) is stored as "
                       f"{' or '.join(TYPE_NAMES.get(t, f'type {t}') for t in sorted(seen))}, where the tool expects "
                       f"{TYPE_NAMES[expected]}")
    enc = fmt["files_db"]["encoding"]
    if enc.upper() not in PROVEN_ENCODINGS[tier]:
        out.append(f"the databases store text as {enc}, which this cleanup has never been run on")
    return out


def format_news(fmt):
    """Record fields this tool has never seen. They do not block anything; they are worth knowing about."""
    return sorted(int(t) for t in fmt.get("fields", {}) if int(t) not in KNOWN_FIELDS)


def proven_here_path(backup_root):
    return os.path.join(os.path.normpath(os.path.expanduser(backup_root)), "proven-here.json")


def load_proven_here(backup_root):
    """Index formats that passed the small real write test on this machine: {fingerprint: {"tiers": [...], ...}}."""
    try:
        with open(proven_here_path(backup_root), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def record_proven_here(backup_root, fingerprint, tier, version):
    data = load_proven_here(backup_root)
    entry = data.setdefault(fingerprint, {"tiers": []})
    if tier not in entry["tiers"]:
        entry["tiers"].append(tier)
    entry.update({"when": time.strftime("%Y-%m-%d %H:%M:%S"), "resilio": version, "os": os_name(), "tool": VERSION})
    os.makedirs(os.path.dirname(proven_here_path(backup_root)), exist_ok=True)
    with open(proven_here_path(backup_root), "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1)


def other_blocks(fr, tier):
    """Reasons a tier is held back for a folder, apart from an unproven index format."""
    return [r for r in fr.get("blocked_tiers", {}).get(tier, []) if not r.startswith(FORMAT_REASON)]


_FAILED_TO_INSERT = {}


def failed_to_insert(log_dir):
    """Paths Resilio's own log says it could not load ('Failed to insert entry "..."'), from the end of sync.log."""
    if log_dir not in _FAILED_TO_INSERT:
        found = set()
        try:
            with open(os.path.join(log_dir, "sync.log"), "rb") as fh:
                fh.seek(0, 2)
                fh.seek(max(0, fh.tell() - 40_000_000))
                for m in re.finditer(rb'Failed to insert entry "([^"\r\n]+)"', fh.read()):
                    found.add(m.group(1).decode("utf-8", "surrogateescape"))
        except OSError:
            pass
        _FAILED_TO_INSERT[log_dir] = found
    return _FAILED_TO_INSERT[log_dir]


def entries_without_parent(con):
    """Paths in the files table whose parent folder has no row of its own."""
    sep = INDEX_SEP
    parent = "substr(rtrim(f.path, replace(f.path, ?, '')), 1, length(rtrim(f.path, replace(f.path, ?, ''))) - 1)"
    return [r[0] for r in con.execute(
        f"select f.path from files f where instr(f.path, ?) > 0 "
        f"and not exists (select 1 from files p where p.path = {parent})", (sep, sep, sep))]


_VERSIONED = re.compile(r"^(.*)\.\d+(\.[^./\\]*)?$")


def archived_original(rel):
    """Names the archived file may have had in the synced folder: as it is, and without a version number.

    Resilio keeps a second archived version of report.txt as report.1.txt.
    """
    m = _VERSIONED.match(rel)
    return [rel] + ([m.group(1) + (m.group(2) or "")] if m else [])


def scan_archive(prefs, root, mcon, min_age_days, now):
    """What a folder's Archive holds, split by what it is, and which of it is older than min_age_days.

    "revisions" are earlier versions of files that still exist in the synced folder; "deleted" are copies of
    files that are no longer there. Returns a summary, the files to move per kind (absolute path, relative path,
    size), and the keys of the Archive's index rows (table deleted_files2) per kind, plus "stale" keys whose file
    is no longer in the Archive at all.
    """
    arch = os.path.join(prefs, "Archive")
    cutoff = now - min_age_days * 86400
    summary = {"files": 0, "bytes": 0, "index_rows": 0, "stale_rows": 0, "min_age_days": min_age_days, "reserved": 0,
               "revisions": {"files": 0, "bytes": 0, "old_files": 0, "old_bytes": 0},
               "deleted": {"files": 0, "bytes": 0, "old_files": 0, "old_bytes": 0}}
    prunable = {"revisions": [], "deleted": []}
    kind_of, on_disk = {}, set()
    if os.path.isdir(arch) and not os.path.islink(arch):
        top, base = extended_path(arch), extended_path(root)   # extended, so a file called NUL is read as a file
        for folder, _dirs, names in os.walk(top):
            for name in names:
                path = os.path.join(folder, name)
                note("files_checked")
                try:
                    st = os.lstat(path)
                except OSError:
                    continue
                rel = path[len(top):].lstrip("\\/")
                kind = "revisions" if any(os.path.lexists(os.path.join(base, o)) for o in archived_original(rel)) \
                    else "deleted"
                on_disk.add(rel)
                part = summary[kind]
                summary["files"] += 1
                summary["bytes"] += st.st_size
                part["files"] += 1
                part["bytes"] += st.st_size
                if SYS == "Windows" and device_name(rel):
                    summary["reserved"] += 1   # counted, never offered: moving it could address the device instead
                    continue
                if st.st_mtime < cutoff:
                    part["old_files"] += 1
                    part["old_bytes"] += st.st_size
                    prunable[kind].append((os.path.join(arch, rel), rel, st.st_size))
                    kind_of[rel] = kind
    keys = {"revisions": [], "deleted": [], "stale": []}
    try:
        for (key,) in mcon.execute("select path from deleted_files2"):
            note("records_read")
            summary["index_rows"] += 1
            name = key if isinstance(key, str) else bytes(key).decode("utf-8", "surrogateescape")
            if name in kind_of:
                keys[kind_of[name]].append(key)
            elif name not in on_disk:
                summary["stale_rows"] += 1
                keys["stale"].append(key)
    except sqlite3.Error:
        pass
    return summary, prunable, keys


def open_readonly(db, tmp_dir, notes):
    """Open a database for reading without changing it.

    Clean state (no pending WAL): open the file itself, read-only and immutable.
    Pending WAL left behind by Resilio: read a private copy, so the original is not checkpointed by us.
    """
    if wal_size(db) > 0:
        os.makedirs(tmp_dir, exist_ok=True)
        copy = os.path.join(tmp_dir, os.path.basename(db))
        with doing("copying a database to read it safely"):
            copy_file(db, copy)
            copy_file(db + "-wal", copy + "-wal")
        notes.append(f"{os.path.basename(db)}: Resilio left a {human(wal_size(db))} WAL; scanned a private copy")
        con = sqlite3.connect(copy)
    else:
        con = sqlite3.connect(pathlib.Path(db).as_uri() + "?mode=ro&immutable=1", uri=True)
    con.text_factory = lambda b: b.decode("utf-8", "surrogateescape")
    return con


# ---------------------------------------------------------------- scanning

def scan_storage_files(storage, setup, now):
    """Tier 1 items that live in the storage folder."""
    items = []  # (category, path, size, mtime)
    referenced = setup["sync_raw"]
    for name in sorted(os.listdir(storage)):
        p = os.path.join(storage, name)
        note("files_checked")
        try:
            st = os.lstat(p)
        except OSError:
            continue
        if os.path.isdir(p) and re.fullmatch(r"sync-v.+\.backup", name):
            items.append(("upgrade_backups", p, tree_size(p), st.st_mtime))
        elif re.fullmatch(r"sync\.log\..+\.zip", name):
            items.append(("rotated_logs", p, st.st_size, st.st_mtime))
        elif name.endswith(".dmp"):
            items.append(("crash_dumps", p, st.st_size, st.st_mtime))
        elif name.startswith("etilqs_") and os.path.isfile(p) and now - st.st_mtime > 86400:
            # SQLite's temporary files ("sqlite_" backwards). Resilio leaves them behind on Windows.
            items.append(("sqlite_temp", p, st.st_size, st.st_mtime))
        else:
            m = re.fullmatch(r"(.+?)\.(?:files\.|sf\.)?db(?:-wal|-shm)?", name)
            if m and m.group(1) != "storage" and m.group(1).encode() not in referenced:
                items.append(("unreferenced_db_sets", p, st.st_size, st.st_mtime))
    return items


def scan_folder(folder, opts, tmp_dir, now, tomb_writer, meta_writer):
    """Read one folder's index. Returns a result dict; writes drilldown rows as it goes."""
    res = {"path": folder["path"], "share": folder["share"], "peers": folder["peers"],
           "unsynced_files": folder["unsynced_files"], "unsynced_bytes": folder["unsynced_bytes"],
           "last_sync_completed": folder["last_sync_completed"], "checks": [], "notes": []}
    files_db = os.path.join(folder["db_dir"], folder["share"] + ".files.db")
    main_db = os.path.join(folder["db_dir"], folder["share"] + ".db")
    for db in (files_db, main_db):
        if not os.path.isfile(db):
            res["skipped"] = f"missing {os.path.basename(db)}"
            return res
    res["db_bytes"] = sum(os.path.getsize(p) for db in (files_db, main_db)
                          for p in (db, db + "-wal") if os.path.exists(p))

    def check(name, ok, detail="", blocks=()):
        res["checks"].append({"name": name, "ok": bool(ok), "detail": detail, "blocks": list(blocks)})

    if not opts.no_process_control:
        for db in (files_db, main_db):
            if wal_size(db) == 0:
                check_unlocked(db)

    fcon = open_readonly(files_db, tmp_dir, res["notes"])
    mcon = open_readonly(main_db, tmp_dir, res["notes"])
    # Row sizes are counted as stored: paths take two bytes per character in the UTF-16 databases of Windows.
    path_codec = text_codec(fcon)
    res["format"] = {"files_db": db_format(fcon), "main_db": db_format(mcon), "fields": {}}
    try:
        for label, con in (("files", fcon), ("db", mcon)):
            tables = {r[0] for r in con.execute("select name from sqlite_master where type='table'")}
            check(f"{label} database layout", tables == KNOWN_TABLES[label],
                  "" if tables == KNOWN_TABLES[label] else f"tables found: {sorted(tables)}", blocks=(2, 3))
            if not opts.skip_integrity:
                r = con.execute("pragma integrity_check").fetchone()[0]
                check(f"{label} database integrity", r == "ok", "" if r == "ok" else str(r)[:200], blocks=(2, 3))
        if not KNOWN_TABLES["files"] <= {r[0] for r in fcon.execute("select name from sqlite_master")}:
            res["skipped"] = "unknown database layout"
            return res

        # -- peers: the cutoff before which every known peer has completed a sync
        peers = folder["peers"]
        slowest = min(peers, key=lambda p: p["last_sync_completed"]) if peers else None
        peer_cutoff = slowest["last_sync_completed"] - opts.peer_margin_hours * 3600 if slowest else None
        age_cutoff = now - opts.tombstones_older_than * 86400

        alive = tombs = bad = 0
        alive_bytes = tomb_bytes = 0
        alive_hashes, kept_hashes, removable_hashes = set(), set(), set()
        alive_refs = set()  # 20-byte values in other fields of live rows
        decisions = collections.Counter()
        decision_bytes = collections.Counter()
        removable_paths, tomb_meta_hashes = [], []
        needed_dirs = set()   # every folder path that has a row beneath it which stays in the index
        candidates = []       # deleted rows that pass the per-row rules; decided after the loop

        def keep_ancestors(p):
            while INDEX_SEP in p:
                p = p.rsplit(INDEX_SEP, 1)[0]
                if p in needed_dirs:
                    break
                needed_dirs.add(p)

        def settle(path, decision, row_bytes, refs, kind, size, changed, age_days):
            decisions[decision] += 1
            decision_bytes[decision] += row_bytes
            for ref in refs:
                (removable_hashes if decision == "removable" else kept_hashes).add(ref)
            tomb_writer.writerow([root, path, "folder" if kind == 2 else "file", size,
                                  time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(changed)),
                                  f"{age_days:.1f}", decision])
        by_top = collections.defaultdict(lambda: [0, 0])
        churn_names = collections.Counter()   # deleted-file rows under a folder with a well-known churning name
        churn_dirs = collections.Counter()    # deleted-file rows per folder prefix, two to six levels deep
        field_types = collections.defaultdict(collections.Counter)   # record field -> storage type, from a sample
        kinds = {"live": collections.Counter(), "deleted": collections.Counter()}
        live_top = collections.Counter()      # live rows per top-level folder
        deleted_by_month = collections.Counter()
        sampled = seen = 0
        by_age = collections.defaultdict(lambda: [0, 0])
        missing_on_disk, missing_samples = 0, []
        root = folder["path"]

        for path, data in fcon.execute("select path, data from files"):
            note("records_read")
            try:
                f = sfe_fields(data)
                state, kind = f[2], f[4]
            except Exception:
                bad += 1
                continue
            row_bytes = len(path.encode(*path_codec)) + len(data)
            seen += 1
            if seen % 25 == 1:                # every 25th record is enough to learn the record layout
                sampled += 1
                for tag, typ in sfe_layout(data):
                    field_types[tag][typ] += 1
            kinds["live" if state == 1 else "deleted"][kind] += 1
            h = f.get(7)
            # Piece data is keyed by a 20-byte hash. Files keep theirs in field 7, but symlinks keep one in
            # field 19 (seen on Resilio 2.7.3), so every 20-byte field counts as a possible reference.
            others = [v for tag, v in f.items() if tag != 7 and isinstance(v, (bytes, bytearray)) and len(v) == 20]
            if state == 1:
                alive += 1
                alive_bytes += row_bytes
                if h:
                    alive_hashes.add(h)
                alive_refs.update(others)
                keep_ancestors(path)
                live_top[path.split(INDEX_SEP, 1)[0] if INDEX_SEP in path else "(entries at the top level)"] += 1
                if not opts.skip_disk_check and not os.path.lexists(disk_path(root, path)):
                    missing_on_disk += 1
                    if len(missing_samples) < 20:
                        missing_samples.append(path)
                continue
            tombs += 1
            tomb_bytes += row_bytes
            changed = f.get(3) or 0
            age_days = max(0.0, (now - changed) / 86400)
            if changed > 0:
                deleted_by_month[time.strftime("%Y-%m", time.localtime(changed))] += 1
            # A row may go only when every known peer has completed a sync after the deletion (plus a
            # margin), so no peer can still hold the file. A folder with no peers has nobody to ask.
            if changed >= age_cutoff:
                decision = f"kept: newer than {opts.tombstones_older_than} days"
            elif peers and changed >= peer_cutoff:
                decision = f"kept: {slowest['name']} has not synced since"
            elif os.path.lexists(disk_path(root, path)):   # always checked, whatever --skip-disk-check says
                # Something is at this path although the index says it was deleted. Without the row Resilio
                # would treat it as a new file and send it to the other devices, so the row stays.
                decision = "kept: something is at this path on disk"
            else:
                decision = None   # passes the per-row rules; whether it can go depends on what is beneath it
            refs = ([h] if h else []) + others
            if decision is None:
                candidates.append((path, row_bytes, refs, kind, f.get(6, ""), changed, age_days))
            else:
                keep_ancestors(path)
                settle(path, decision, row_bytes, refs, kind, f.get(6, ""), changed, age_days)
            parts = path.split(INDEX_SEP)
            hit = next((c for c in parts[:-1] if c in CHURN_NAMES), None)
            if hit:
                churn_names[hit] += 1
            for depth in range(2, min(len(parts), 7)):
                churn_dirs[tuple(parts[:depth])] += 1
            top = parts[0]
            by_top[top][0] += 1
            by_top[top][1] += row_bytes
            b = bucket(age_days)
            by_age[b][0] += 1
            by_age[b][1] += row_bytes

        # A deleted folder's row must stay while any row beneath it stays: Resilio cannot load an entry whose
        # parent folder it has no row for (it logs "Failed to insert entry" and drops the entry). Deepest
        # first, so a folder kept for this reason protects its own parents too.
        candidates.sort(key=lambda c: -c[0].count(INDEX_SEP))
        for path, row_bytes, refs, kind, size, changed, age_days in candidates:
            if path in needed_dirs:
                keep_ancestors(path)
                settle(path, "kept: entries inside this folder remain", row_bytes, refs, kind, size, changed, age_days)
            else:
                removable_paths.append(path)
                settle(path, "removable", row_bytes, refs, kind, size, changed, age_days)
        del candidates

        res["format"]["fields"] = {str(tag): {str(t): n for t, n in types.items()}
                                   for tag, types in sorted(field_types.items())}
        res["format"]["sampled"] = sampled
        check("every index record decodes", bad == 0, f"{bad:,} records could not be decoded" if bad else "",
              blocks=(2, 3))

        # -- meta: classify every row by who still refers to its hash
        meta = collections.Counter()
        meta_bytes = collections.Counter()
        unref_hashes = []
        missing_alive = set(alive_hashes)
        for h, n in mcon.execute("select hash, length(data) from meta"):
            note("records_read")
            n += len(h)
            if h in alive_hashes or h in alive_refs:
                kind_ = "alive"
                missing_alive.discard(h)
            elif h in kept_hashes:
                kind_ = "kept_tombstones"
            elif h in removable_hashes:
                kind_ = "removable_tombstones"
                tomb_meta_hashes.append(h)
                meta_writer.writerow([root, h.hex(), n, "only referenced by removable deleted-file rows"])
            else:
                kind_ = "unreferenced"
                unref_hashes.append(h)
                meta_writer.writerow([root, h.hex(), n, "unreferenced"])
            meta[kind_] += 1
            meta_bytes[kind_] += n

        # -- is 0x07 really the key into meta? Most live hashes must be found there. Not all: on a real
        #    setup about 2% of live files (recent, locally created) had no meta row yet, so Resilio
        #    evidently writes meta rows lazily. Below 90% the key assumption itself is in doubt.
        found = len(alive_hashes) - len(missing_alive)
        share = found / len(alive_hashes) if alive_hashes else 1.0
        check("content hash is the key into meta", share >= 0.9,
              f"{found:,} of {len(alive_hashes):,} live hashes found ({100 * share:.1f}%); "
              f"{len(missing_alive):,} have no piece data yet", blocks=(2,))

        # -- entries Resilio itself cannot load: no row for their parent folder, and named as failed in its log
        orphans = entries_without_parent(fcon)
        failed = failed_to_insert(folder["db_dir"])
        unloadable = [o for o in orphans if o in failed and not fcon.execute(
            "select 1 from files where path >= ? and path < ? limit 1",
            (o + INDEX_SEP, o + chr(ord(INDEX_SEP) + 1))).fetchone()]   # leave any that still has rows beneath it
        res["unloadable"] = {"without_parent": len(orphans), "confirmed": len(unloadable)}
        res["_unloadable_paths"] = unloadable
        res["archive"], res["_archive_files"], res["_archive_keys"] = scan_archive(
            folder["prefs"], root, mcon, getattr(opts, "archive_older_than", ARCHIVE_MIN_AGE_DAYS), now)

        partial_keys = {bytes(r[0]).hex().upper() for r in mcon.execute("select path from partial_meta")
                        if r[0] is not None} if "partial_meta" in KNOWN_TABLES["db"] else set()
    finally:
        fcon.close()
        mcon.close()

    # -- leftover partial downloads in the folder's .sync directory
    partials, live_partials, partial_names = [], 0, 0
    if os.path.isdir(folder["prefs"]):
        for name in os.listdir(folder["prefs"]):
            if not name.endswith(".!sync"):
                continue
            partial_names += 1
            p = os.path.join(folder["prefs"], name)
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if name[:-6].upper() in partial_keys:
                live_partials += 1
            elif now - st.st_mtime > PARTIAL_MIN_AGE:
                partials.append(("partial_downloads", p, st.st_size, st.st_mtime))

    res.update({
        "files": {"alive": alive, "alive_bytes": alive_bytes, "tombstones": tombs, "tombstone_bytes": tomb_bytes,
                  "undecodable": bad, "alive_missing_on_disk": missing_on_disk,
                  "alive_missing_examples": missing_samples},
        "tombstones": {"decisions": dict(decisions), "decision_bytes": dict(decision_bytes),
                       "by_top": {k: v for k, v in sorted(by_top.items(), key=lambda kv: -kv[1][0])},
                       "by_month": dict(sorted(deleted_by_month.items())),
                       "churn_names": dict(churn_names.most_common(12)),
                       "churn_dirs": churn_hotspots(churn_dirs),
                       "by_age": dict(by_age),
                       "slowest_peer": slowest and {"name": slowest["name"],
                                                    "last_sync_completed": slowest["last_sync_completed"]}},
        "meta": {"rows": dict(meta), "bytes": dict(meta_bytes)},
        "partials": {"in_folder": partial_names, "listed_in_partial_meta": live_partials,
                     "partial_meta_rows": len(partial_keys), "leftover": len(partials)},
        "partial_items": partials,
        "_unref_hashes": unref_hashes, "_main_db": main_db, "_files_db": files_db,
        "kinds": {k: {str(a): b for a, b in v.items()} for k, v in kinds.items()},
        "live_top": dict(live_top.most_common(10)),
        "_tomb_paths": removable_paths, "_tomb_meta": tomb_meta_hashes, "_disk_checked": True,
    })
    return res


# ---------------------------------------------------------------- report

CATEGORIES = [
    # id, title, tier, on by default
    ("upgrade_backups", "Upgrade backups (sync-v*.backup)", 1, True),
    ("rotated_logs", "Old log archives (sync.log.*.zip)", 1, True),
    ("crash_dumps", "Crash dumps (*.dmp)", 1, True),
    ("sqlite_temp", "Leftover temporary files (etilqs_*)", 1, True),
    ("partial_downloads", "Leftover partial downloads (.!sync)", 1, True),
    ("unreferenced_db_sets", "Databases no folder uses", 1, False),
    ("unreferenced_meta", "Piece data no file row refers to", 2, True),
    ("old_tombstones", "Old deleted-file rows", 3, False),
    ("unloadable_entries", "Entries Resilio cannot load", 4, False),
    ("archive_revisions", "Archive: earlier versions of files you still have", 5, False),
    ("archive_deleted", "Archive: copies of files that were deleted", 6, False),
]
ARCHIVE_KINDS = {"archive_revisions": "revisions", "archive_deleted": "deleted"}


def os_name():
    """The system's name as people know it. Python reports Windows 11 as "10"; the build number tells them apart."""
    if SYS == "Windows":
        try:
            build = int(platform.version().split(".")[-1])
            return f"Windows {'11' if build >= 22000 else platform.release()} (build {build})"
        except ValueError:
            pass
    if SYS == "Darwin":
        return f"macOS {platform.mac_ver()[0] or platform.release()}"
    return f"{SYS} {platform.release()}"


def build_report(storage, setup, file_items, folder_results, opts, now, rss, run_dir):
    blocked = {2: [], 3: [], 4: [], 5: [], 6: []}   # reasons that hold a tier back for the whole run
    for fr in folder_results:  # a failed check holds a tier back for that folder only
        fr["blocked_tiers"] = {}
        for c in fr.get("checks", []):
            if not c["ok"]:
                for tier in c["blocks"]:
                    fr["blocked_tiers"].setdefault(tier, []).append(f"{c['name']} failed")
    if setup.get("clean_shutdown") is False:
        for tier in (2, 3, 4, 5, 6):
            blocked[tier].append("Resilio did not shut down cleanly")
    if setup.get("crashed_on_quit"):
        for tier in (2, 3, 4, 5, 6):
            blocked[tier].append("Resilio crashed while quitting")
    # A cleanup is offered for a folder only when its index has a format the cleanup was proven on, or when
    # that format passed the small real write test on this machine.
    proven_here = load_proven_here(opts.backup_root)
    for fr in folder_results:
        fmt = fr.get("format")
        if not fmt or not fmt.get("fields"):
            continue
        fmt["fingerprint"] = format_fingerprint(fmt)
        fmt["problems"] = {str(t): format_problems(fmt, t) for t in (2, 3)}
        fmt["new_fields"] = format_news(fmt)
        fmt["proven_here"] = proven_here.get(fmt["fingerprint"], {}).get("tiers", [])
        for tier in (2, 3):
            if fmt["problems"][str(tier)] and tier not in fmt["proven_here"] \
                    and not getattr(opts, "allow_untested", False):
                fr["blocked_tiers"].setdefault(tier, []).append(
                    FORMAT_REASON + ": " + "; ".join(fmt["problems"][str(tier)]))

    totals = {cid: [0, 0] for cid, *_ in CATEGORIES}
    for cat, _p, size, _m in file_items:
        totals[cat][0] += 1
        totals[cat][1] += size
    held = {"unreferenced_meta": [], "old_tombstones": []}  # reasons for folders that had something but are held
    for fr in folder_results:
        if "meta" not in fr:
            continue
        n2 = fr["meta"]["rows"].get("unreferenced", 0)
        n3 = fr["tombstones"]["decisions"].get("removable", 0)
        if 2 in fr["blocked_tiers"]:
            held["unreferenced_meta"] += fr["blocked_tiers"][2] if n2 else []
        else:
            totals["unreferenced_meta"][0] += n2
            totals["unreferenced_meta"][1] += fr["meta"]["bytes"].get("unreferenced", 0)
        if 3 in fr["blocked_tiers"]:
            held["old_tombstones"] += fr["blocked_tiers"][3] if n3 else []
        else:
            totals["old_tombstones"][0] += n3
            totals["old_tombstones"][1] += fr["tombstones"]["decision_bytes"].get("removable", 0)
            if 2 not in fr["blocked_tiers"]:  # their piece data goes too, unless that check failed here
                totals["old_tombstones"][1] += fr["meta"]["bytes"].get("removable_tombstones", 0)
        totals["unloadable_entries"][0] += fr.get("unloadable", {}).get("confirmed", 0)
        for cid, kind in ARCHIVE_KINDS.items():
            totals[cid][0] += fr.get("archive", {}).get(kind, {}).get("old_files", 0)
            totals[cid][1] += fr.get("archive", {}).get(kind, {}).get("old_bytes", 0)

    cats = []
    for cid, title, tier, default in CATEGORIES:
        reasons = sorted(set(blocked.get(tier, [])))
        if not reasons and not totals[cid][0] and held.get(cid):
            reasons = sorted(set(held[cid]))  # every folder that had something failed a check
        cats.append({"id": cid, "title": title, "tier": tier, "default": default,
                     "items": totals[cid][0], "bytes": totals[cid][1],
                     "status": ("blocked: " + "; ".join(reasons)) if reasons
                     else ("nothing found" if not totals[cid][0] else "ready")})
    return {
        "tool_version": VERSION, "created": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
        "os": os_name(), "resilio_version": setup["version"],
        "storage": storage, "storage_bytes": tree_size(storage), "run_dir": run_dir,
        "state_saved_at": setup["state_saved_at"], "scan_started": now,
        "clean_shutdown": setup.get("clean_shutdown"), "crashed_on_quit": bool(setup.get("crashed_on_quit")),
        "resilio_rss_before": rss, "free_bytes_backup_root": shutil.disk_usage(run_dir).free,
        "tombstones_older_than_days": opts.tombstones_older_than,
        "categories": cats,
        "storage_breakdown": storage_breakdown(storage),
        "memory_history": memory_history(storage),
        "crash_dumps": sorted(time.strftime("%Y-%m-%d %H:%M", time.localtime(m))
                              for cat, _p, _s, m in file_items if cat == "crash_dumps"),
        "folders": [{k: v for k, v in fr.items() if k != "partial_items" and not k.startswith("_")}
                    for fr in folder_results],
        "skipped_folders": [f["path"] for f in setup["folders"] if f.get("_skipped")],
    }


def render_text(rep):
    L = []
    w = L.append
    w(f"resilio-clean {rep['tool_version']} report, {rep['created']}")
    w(f"Resilio Sync {rep['resilio_version'] or '?'} on {rep['os']}")
    w(f"Storage folder: {rep['storage']}")
    w("Current usage:")
    w(f"  Disk:   {human(rep['storage_bytes'])} in Resilio's storage folder")
    if rep["resilio_rss_before"]:
        w(f"  Memory: {human(rep['resilio_rss_before'])} used by Resilio just before it was stopped"
          + running_for(rep.get("resilio_uptime_before")))
    else:
        w("  Memory: unknown, Resilio was not running when the scan started")
    w(f"Free space for backups: {human(rep['free_bytes_backup_root'])}")
    if rep.get("crashed_on_quit"):
        w("WARNING: Resilio crashed while quitting (it wrote a crash dump). Database cleanup is blocked for this run.")
        w("         A crash at this point can make Resilio forget file changes from the last few minutes; it may")
        w("         then replace a file you edit soon after with another device's copy (the replaced version goes")
        w("         to the folder's .sync/Archive). Let Resilio run for a while before editing recent files.")
    elif rep.get("clean_shutdown") is False:
        w("WARNING: Resilio did not save its state when asked to quit, so it did not shut down cleanly.")
        w("         Database cleanup is blocked for this run. Let Resilio run for a while, then run again.")
    elif rep.get("clean_shutdown"):
        w("Resilio shut down cleanly.")
    w("")
    w("WHAT COULD BE CLEANED")
    w(f"  {'Category':<40} {'In':>8} {'Items':>10} {'Size':>10}  Status")
    for c in rep["categories"]:
        w(f"  {c['title']:<40} {'files' if c['tier'] in (1, 5, 6) else 'database':>8} {c['items']:>10,} {human(c['bytes']):>10}  "
          f"{c['status']}{'' if c['default'] else '  (off by default)'}")
    w("  Sizes of database rows are raw row bytes; the space actually freed is known only after a rebuild.")
    for line in glance_lines(rep):
        w(line)
    for fr in rep["folders"]:
        w("")
        w(f"FOLDER {fr['path']}")
        if fr.get("skipped"):
            w(f"  skipped: {fr['skipped']}")
            continue
        f, m, t = fr["files"], fr["meta"], fr["tombstones"]
        total = f["alive"] + f["tombstones"]
        w(f"  Index databases on disk: {human(fr['db_bytes'])}")
        w(f"  File rows: {total:,}  live {f['alive']:,} ({human(f['alive_bytes'])})  "
          f"deleted {f['tombstones']:,} ({human(f['tombstone_bytes'])}, "
          f"{100 * f['tombstones'] / total if total else 0:.0f}% of rows)")
        if f["alive_missing_on_disk"]:
            w(f"  Live rows whose path is missing on disk: {f['alive_missing_on_disk']:,}")
        w("  Piece data (meta) rows:")
        for key, label in (("alive", "used by live files"), ("kept_tombstones", "used only by kept deleted-file rows"),
                           ("removable_tombstones", "used only by removable deleted-file rows"),
                           ("unreferenced", "used by nothing")):
            w(f"    {label:<42} {m['rows'].get(key, 0):>10,}  {human(m['bytes'].get(key, 0)):>10}")
        def when(ts):
            if not ts:
                return "never"
            mins = max(0, (rep["state_saved_at"] - ts) / 60)
            ago = f"{mins:.0f} min" if mins < 120 else f"{mins / 60:.1f} h" if mins < 2880 else f"{mins / 1440:.1f} days"
            return f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(ts))} ({ago} earlier)"

        w(f"  Sync state, as Resilio last saved it at {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(rep['state_saved_at']))}:")
        stale = (rep["scan_started"] - rep["state_saved_at"]) / 60
        if stale > 10:
            w(f"    Note: Resilio saved this {stale:.0f} min before the scan, so it may not show the latest activity.")
        w(f"    Folder last fully synced: {when(fr.get('last_sync_completed'))}")
        if fr.get("unsynced_files"):
            w(f"    SYNC WAS IN PROGRESS: {fr['unsynced_files']:,} files ({human(fr.get('unsynced_bytes'))}) "
              f"had not reached every peer")
        else:
            w("    Nothing was waiting to sync to a peer")
        for p in fr["peers"] or [{"name": "(no peers recorded)", "last_sync_completed": 0, "last_seen": 0}]:
            w(f"    {p['name']:<14} last completed sync: {when(p['last_sync_completed'])}")
            w(f"    {'':<14} last seen online:    {when(p.get('last_seen'))}")
        w(f"  Deleted-file rows may hold up to about {human(f['tombstones'] * ROW_MEMORY_BYTES)} of Resilio's memory.")
        w(f"    That is an upper estimate ({ROW_MEMORY_BYTES} bytes per row, measured once, on a Mac, on a folder that was")
        w("    syncing). A cleanup on Windows showed no measurable change, so treat it as a ceiling, not a promise.")
        w(f"  Deleted-file rows, at a cutoff of {rep['tombstones_older_than_days']} days:")
        for d, n in sorted(t["decisions"].items(), key=lambda kv: -kv[1]):
            w(f"    {d:<42} {n:>10,}  {human(t['decision_bytes'][d]):>10}")
        w("  Deleted-file rows by age:")
        for name in [b for _l, b in AGE_BUCKETS] + [">=1y"]:
            if name in t["by_age"]:
                w(f"    {name:<8} {t['by_age'][name][0]:>10,}  {human(t['by_age'][name][1]):>10}")
        w("  Deleted-file rows by top-level folder (top 15):")
        for name, (n, b) in list(t["by_top"].items())[:15]:
            w(f"    {n:>10,}  {human(b):>10}  {name}")
        for line in ignore_suggestions(t, f["tombstones"]):
            w(line)
        for line in folder_stats_lines(fr):
            w(line)
        for line in format_lines(fr):
            w(line)
        for line in extra_cleanup_lines(fr):
            w(line)
        p = fr["partials"]
        w(f"  Partial downloads: {p['in_folder']} .!sync files, {p['leftover']} older than 7 days. "
          f"{p['partial_meta_rows']} download records in the index ({p['listed_in_partial_meta']} match a file name)")
        w("  Checks:")
        for c in fr["checks"]:
            w(f"    [{'ok' if c['ok'] else 'FAIL'}] {c['name']}{': ' + c['detail'] if c['detail'] else ''}")
        for n in fr["notes"]:
            w(f"    note: {n}")
    w("")
    w("Deleted-file rows: removing them lasts only if the same cleanup is run on every device that syncs the")
    w("folder before Resilio starts again on any of them; a device that still has the rows sends them back.")
    w("Only devices in each folder's peer list were checked. A device that is not listed can still hold")
    w("deleted files and bring them back.")
    w("")
    w(f"Item lists (CSV): {os.path.join(rep['run_dir'], 'manifest')}")
    w("Nothing has been removed.")
    return "\n".join(L) + "\n"


# ---------------------------------------------------------------- tier 1 cleanup (files only)

def ask(question, default=False):
    """Yes/no question on stdin. No input available counts as no."""
    try:
        a = input(f"{question} [{'Y/n' if default else 'y/N'}] ").strip().lower()
    except EOFError:
        print()
        return False
    return default if a == "" else a in ("y", "yes")


def prompt_tier1(rep, opts, run_dir):
    """Ask which file categories to clean. Returns the chosen category ids (empty set = do nothing)."""
    cats = [c for c in rep["categories"] if c["tier"] == 1 and c["items"]]
    if not cats:
        print("No files to clean up.")
        return set()
    print("LOOSE FILES")
    if opts.no_backup:
        print("  --no-backup: chosen files will be DELETED PERMANENTLY.")
    else:
        print(f"  Chosen files are moved to {os.path.join(run_dir, 'backup')} and can be put back with 'restore'.")
        print("  Disk space is freed only when that backup is deleted ('purge').")
    chosen = set()
    for c in cats:
        if ask(f"  Remove {c['title']}: {c['items']:,} items, {human(c['bytes'])}?", c["default"]):
            chosen.add(c["id"])
    if not chosen:
        return set()
    n = sum(c["items"] for c in cats if c["id"] in chosen)
    size = human(sum(c["bytes"] for c in cats if c["id"] in chosen))
    verb = "Permanently delete" if opts.no_backup else "Move to backup"
    return chosen if ask(f"{verb}: {n:,} items, {size}. Go ahead?", False) else set()


def item_still_valid(cat, path, storage, prefs_dirs):
    """Re-check an item right before touching it: right place, right name, right kind, not a symlink."""
    name, parent = os.path.basename(path), os.path.dirname(path)
    try:
        st = os.lstat(path)
    except OSError:
        return False
    import stat as _stat
    is_dir, is_file = _stat.S_ISDIR(st.st_mode), _stat.S_ISREG(st.st_mode)
    if cat == "partial_downloads":
        return parent in prefs_dirs and name.endswith(".!sync") and is_file
    if parent != storage:
        return False
    if cat == "upgrade_backups":
        return is_dir and bool(re.fullmatch(r"sync-v.+\.backup", name))
    if cat == "rotated_logs":
        return is_file and bool(re.fullmatch(r"sync\.log\..+\.zip", name))
    if cat == "crash_dumps":
        return is_file and name.endswith(".dmp")
    if cat == "sqlite_temp":
        return is_file and name.startswith("etilqs_")
    if cat == "unreferenced_db_sets":
        return is_file and bool(re.fullmatch(r".+\.db(?:-wal|-shm)?", name)) and not name.startswith("storage.")
    return False


def item_size(path):
    return tree_size(path) if os.path.isdir(path) and not os.path.islink(path) else os.lstat(path).st_size


def move_item(src, dst):
    """Move without ever overwriting. Same disk: rename. Another disk: copy, compare sizes, then remove."""
    if os.path.lexists(dst):
        raise OSError(f"{dst} already exists")
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if os.lstat(src).st_dev == os.stat(os.path.dirname(dst)).st_dev:
        os.rename(src, dst)
        note("files_moved")
        return
    size = item_size(src)
    if shutil.disk_usage(os.path.dirname(dst)).free < size:
        raise OSError("not enough free space at the destination")
    if os.path.isdir(src):
        shutil.copytree(src, dst, symlinks=True)
    else:
        shutil.copy2(src, dst, follow_symlinks=False)
    if item_size(dst) != size:
        shutil.rmtree(dst, ignore_errors=True) if os.path.isdir(dst) else os.remove(dst)
        raise OSError("copy did not match the original; original left in place")
    shutil.rmtree(src) if os.path.isdir(src) else os.remove(src)
    note("bytes_copied", size)
    note("files_moved")


def snapshot(dirs, exclude):
    """Size and modification time of everything directly inside dirs, minus the items being cleaned."""
    out = {}
    for d in dirs:
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for name in names:
            p = os.path.join(d, name)
            if p in exclude:
                continue
            try:
                st = os.lstat(p)
            except OSError:
                continue
            out[p] = (st.st_size, st.st_mtime_ns)
    return out


def outcome_lines(o, run_dir):
    """The before-and-after figures of a run, as text lines."""
    before, after = o["storage_bytes_before"], o["storage_bytes_after"]
    L = [f"  Disk:   Resilio's storage folder was {human(before)}, reduced to {human(after)}." if after < before
         else f"  Disk:   Resilio's storage folder is {human(after)} (was {human(before)})."]
    if o["backup_bytes"]:
        L.append(f"          This run's backup holds {human(o['backup_bytes'])} until you free it.")
    if o["memory_before"]:
        L.append(f"  Memory: Resilio used {human(o['memory_before'])} before{running_for(o['uptime_before'])}. The new figure "
                 f"is only comparable once Resilio has run for {MEMORY_SETTLE // 60} minutes. Then see it with:")
        L.append(f"            resilio-clean report {run_dir}")
    return L


def save_cleanup(run_dir, state):
    tmp = os.path.join(run_dir, "cleanup.json.tmp")
    with open(tmp, "w", encoding="utf-8", errors="surrogateescape") as fh:
        json.dump(state, fh, indent=1)
    os.replace(tmp, os.path.join(run_dir, "cleanup.json"))


def clean_tier1(file_items, chosen, run_dir, storage, prefs_dirs, no_backup):
    """Move (or delete) the chosen items, then verify. Every step is recorded in cleanup.json."""
    selected = [it for it in file_items if it[0] in chosen]
    watch = [storage] + list(prefs_dirs)
    before = snapshot(watch, {p for _c, p, _s, _m in selected})
    state = {"mode": "delete" if no_backup else "move", "started": time.strftime("%Y-%m-%d %H:%M:%S"),
             "storage": storage, "items": [], "problems": []}
    for n, (cat, path, _size, _mtime) in enumerate(selected):
        rec = {"category": cat, "original": path, "status": "pending"}
        state["items"].append(rec)
        if not item_still_valid(cat, path, storage, prefs_dirs):
            rec["status"] = "skipped: changed since the scan"
            continue
        rec["size"] = item_size(path)
        try:
            if no_backup:
                shutil.rmtree(path) if os.path.isdir(path) else os.remove(path)
                rec["status"] = "deleted"
                note("files_deleted")
            else:
                where = "storage" if os.path.dirname(path) == storage else f"folder-{prefs_dirs.index(os.path.dirname(path))}"
                rec["backup"] = os.path.join(run_dir, "backup", "files", cat, where, os.path.basename(path))
                move_item(path, rec["backup"])
                rec["status"] = "moved"
        except OSError as e:
            rec["status"] = f"failed: {e}"
        if n % 50 == 0:
            save_cleanup(run_dir, state)
    # -- verify
    problems = state["problems"]
    for rec in state["items"]:
        if rec["status"] in ("moved", "deleted") and os.path.lexists(rec["original"]):
            problems.append(f"still present: {rec['original']}")
        if rec["status"] == "moved" and (not os.path.lexists(rec["backup"]) or item_size(rec["backup"]) != rec["size"]):
            problems.append(f"backup copy missing or wrong size: {rec['backup']}")
        if rec["status"].startswith("failed"):
            problems.append(f"{rec['original']}: {rec['status']}")
    after = snapshot(watch, {p for _c, p, _s, _m in selected})
    for p in sorted(set(before) | set(after)):
        if before.get(p) != after.get(p):
            problems.append(f"changed during cleanup although it was not selected: {p}")
    if problems and not no_backup:
        print("  Verification failed; putting everything back.")
        restore_items(state)
    state["finished"] = time.strftime("%Y-%m-%d %H:%M:%S")
    save_cleanup(run_dir, state)
    return state


def restore_items(state):
    """Move backed-up items to where they came from. Never overwrites."""
    restored = 0
    for rec in state["items"]:
        if rec["status"] != "moved":
            continue
        if os.path.lexists(rec["original"]):
            state["problems"].append(f"not restored, something is already there: {rec['original']}")
            continue
        try:
            move_item(rec["backup"], rec["original"])
            rec["status"] = "restored"
            restored += 1
        except OSError as e:
            state["problems"].append(f"not restored ({e}): {rec['original']}")
    return restored


def cleanup_summary(state):
    L = ["", "CLEANUP RESULT"]
    counts = collections.Counter()
    sizes = collections.Counter()
    for rec in state["items"]:
        key = (rec["category"], rec["status"].split(":")[0])
        counts[key] += 1
        sizes[key] += rec.get("size", 0)
    for (cat, status), n in sorted(counts.items()):
        L.append(f"  {cat:<24} {status:<10} {n:>6,} items  {human(sizes[(cat, status)]):>10}")
    for pr in state["problems"][:20]:
        L.append(f"  PROBLEM: {pr}")
    if len(state["problems"]) > 20:
        L.append(f"  ... and {len(state['problems']) - 20} more problems (see cleanup.json)")
    if not state["problems"]:
        L.append("  Verified: every chosen item is gone from its original place, backups match, nothing else changed.")
    return "\n".join(L) + "\n"


def load_run(run_dir):
    run_dir = os.path.abspath(os.path.expanduser(run_dir))
    path = os.path.join(run_dir, "cleanup.json")
    if not os.path.basename(run_dir).startswith("resilio-clean-") or not os.path.isfile(path):
        raise Abort(f"{run_dir} is not a run folder with a cleanup record")
    with open(path, encoding="utf-8", errors="surrogateescape") as fh:
        return run_dir, json.load(fh)


def came_back(run_dir, state, limit=None):
    """Files that exist on disk again although this run removed their deleted-file rows.

    Reads only the run's own backup (or its saved list) and the synced folder; Resilio's data is not touched,
    so this is safe while Resilio runs. Returns (rows checked, [(folder, path), ...], notes).
    """
    checked, back, notes = 0, [], []
    if any(r.get("table") == "files" and r["status"].startswith("removed") and not r.get("none_on_disk_at_removal")
           and "write test" not in r.get("label", "") for r in state.get("db", [])):
        notes.append("This run was made before the tool checked the disk first, so files listed here may simply "
                     "never have left: they could already have been on disk when the rows were removed.")
    for rec in state.get("db", []):
        if rec.get("table") != "files" or not rec["status"].startswith("removed") or "write test" in rec.get("label", ""):
            continue
        folder = rec["folder"]
        if not os.path.isdir(folder):
            notes.append(f"{folder}: the folder is not there, so it could not be checked")
            continue
        if os.path.isfile(rec["backup"]):
            con = sqlite3.connect(pathlib.Path(rec["backup"]).as_uri() + "?mode=ro", uri=True)
            con.text_factory = lambda b: b.decode("utf-8", "surrogateescape")
            try:
                rows = [(p, d) for p, d in con.execute("select path, data from files")]
            finally:
                con.close()
            paths = []
            for p, d in rows:
                try:
                    if sfe_fields(d).get(4) != 2:   # folders may legitimately exist again; only files count
                        paths.append(p)
                except Exception:
                    pass
        else:
            listing = os.path.join(run_dir, "manifest", "tombstones.csv")
            if not os.path.isfile(listing):
                notes.append(f"{folder}: the backup and the item list are both gone, so it could not be checked")
                continue
            with open(listing, newline="", encoding="utf-8", errors="surrogateescape") as fh:
                paths = [r["path"] for r in csv.DictReader(fh)
                         if r["folder"] == folder and r["decision"] == "removable" and r["kind"] != "folder"]
        for p in paths:
            checked += 1
            if os.path.lexists(disk_path(folder, p)):
                back.append((folder, p))
    return checked, back[:limit] if limit else back, notes


def came_back_lines(run_dir, state):
    checked, back, notes = came_back(run_dir, state)
    if not checked and not notes:
        return []
    L = ["", "FILES THAT CAME BACK"]
    L += [f"  {n}" for n in notes]
    if checked and not back:
        L.append(f"  None. {checked:,} deleted files whose rows this run removed were looked for; none is on disk.")
    elif back:
        out = os.path.join(run_dir, "came-back.csv")
        with open(out, "w", newline="", encoding="utf-8", errors="surrogateescape") as fh:
            w = csv.writer(fh)
            w.writerow(["folder", "path"])
            w.writerows(back)
        L.append(f"  {len(back):,} of {checked:,} deleted files whose rows this run removed are on disk again.")
        L.append("  Either a device that never heard about the deletion sent them back, or they were created again.")
        L.append("  This tool does not delete them. Delete the ones you do not want; Resilio then syncs that deletion.")
        for folder, p in back[:15]:
            L.append(f"    {os.path.join(folder, *p.split(INDEX_SEP))}")
        if len(back) > 15:
            L.append(f"    ... and {len(back) - 15:,} more")
        L.append(f"  Full list: {out}")
    return L


def cmd_restore(opts):
    run_dir, state = load_run(opts.run_dir)
    todo = [r for r in state["items"] if r["status"] == "moved"]
    todo_db = [r for r in state.get("db", []) if r["status"] == "removed"]
    if not todo and not todo_db:
        raise Abort("nothing to restore in this run (already restored, purged, or cleaned without a backup)")
    resilio = Resilio()
    resilio.storage = state.get("storage")
    stopped = False
    try:
        if not opts.no_process_control and resilio.pids():
            print("Stopping Resilio Sync...")
            stopped = resilio.stop()
        state["problems"] = []
        n = restore_items(state)
        if todo:
            print(f"Restored {n:,} of {len(todo):,} items.")
        for rec in todo_db:
            rec["problems"] = []
            if os.path.exists(rec["db"]) and wal_size(rec["db"]) > 0:
                rec["problems"].append(f"{rec['folder']}: Resilio left unfinished writes on this database, so the rows "
                                       "were not put back. Start Resilio, exit it normally, then run restore again.")
                ok = False
            else:
                ok = restore_db(rec)
            print(f"{rec['folder']}: {rec['rows']:,} {rec.get('label', 'rows')} {'put back' if ok else 'NOT put back'}.")
            state["problems"] += rec["problems"]
        save_cleanup(run_dir, state)
        for pr in state["problems"]:
            print(f"  PROBLEM: {pr}")
    finally:
        if stopped and not opts.no_restart:
            print("Restarting Resilio Sync...")
            if resilio.start():
                print("Resilio Sync is running again.")
    return 1 if state["problems"] else 0


def purge_backup(run_dir, state):
    """Delete a run's backup folder for good and record that in its cleanup.json."""
    shutil.rmtree(os.path.join(run_dir, "backup"))
    for r in state["items"]:
        if r["status"] == "moved":
            r["status"] = "purged"
    for r in state.get("db", []):
        if r["status"] == "removed":
            r["status"] = "removed, backup purged"
    save_cleanup(run_dir, state)


def cmd_purge(opts):
    run_dir, state = load_run(opts.run_dir)
    backup = os.path.join(run_dir, "backup")
    if not os.path.isdir(backup) or os.path.islink(backup):
        raise Abort("this run has no backup folder")
    n = sum(1 for r in state["items"] if r["status"] == "moved")
    n += sum(r["rows"] for r in state.get("db", []) if r["status"] == "removed")
    size = human(tree_size(backup))
    print(f"{backup}\n  holds {n:,} backed-up items and rows, {size}." if n else
          f"{backup}\n  holds {size} that this run no longer needs: everything in it was already put back.")
    if not ask("Delete this backup permanently? The items can no longer be restored.", False):
        print("Nothing deleted.")
        return 0
    purge_backup(run_dir, state)
    print("Backup deleted.")
    return 0


# ---------------------------------------------------------------- tier 2 cleanup (unused piece data)

DB_FACTS = ("page_size", "journal_mode", "auto_vacuum", "encoding", "user_version", "application_id")


def db_facts(con):
    """Settings and layout that must be identical before and after the cleanup."""
    facts = {name: con.execute(f"pragma {name}").fetchone()[0] for name in DB_FACTS}
    facts["schema"] = sorted(r[0] or "" for r in con.execute("select sql from main.sqlite_master"))
    return facts


def tier2_options(rep, results, opts, run_dir):
    """What tier 2 could remove per folder. Returns (reason it is not offered or None, list of options)."""
    cat = next(c for c in rep["categories"] if c["id"] == "unreferenced_meta")
    if cat["status"].startswith("blocked"):
        return cat["status"], []
    if opts.no_backup:
        return ("with --no-backup: this build always backs up the rows it removes", []) if cat["items"] else (None, [])
    out = []
    for fr in results:
        n = fr.get("meta", {}).get("rows", {}).get("unreferenced", 0)
        if not n:
            continue
        size = fr["meta"]["bytes"]["unreferenced"]
        db = fr["_main_db"]
        need_backup, need_db = int(size * 1.3) + 1_000_000, os.path.getsize(db)
        skip = None
        if 2 in fr.get("blocked_tiers", {}):
            skip = "held back for this folder: " + "; ".join(fr["blocked_tiers"][2])
        elif wal_size(db) > 0:
            skip = "Resilio left unfinished writes on this database"
        elif shutil.disk_usage(run_dir).free < need_backup or shutil.disk_usage(os.path.dirname(db)).free < need_db:
            skip = f"needs {human(need_backup)} free for the backup and {human(need_db)} to rebuild the database"
        out.append({"fr": fr, "rows": n, "bytes": size, "skip": skip})
    return None, out


def typed_folder_name(fr):
    name = os.path.basename(fr["path"].rstrip("/\\"))
    try:
        typed = input(f"    Type the folder name '{name}' to go ahead, or press Enter to skip: ").strip()
    except EOFError:
        print()
        typed = ""
    return typed == name


def prompt_tier2(rep, results, opts, run_dir):
    """Ask, per folder, whether to remove piece data that no file row refers to. Returns the folders chosen."""
    blocked, options = tier2_options(rep, results, opts, run_dir)
    if not blocked and not options:
        return []
    print()
    print("UNUSED PIECE DATA: piece data no file row refers to.")
    if blocked:
        print(f"  Not offered: {blocked}")
        return []
    chosen = []
    for o in options:
        print(f"  {o['fr']['path']}: {o['rows']:,} rows, {human(o['bytes'])}")
        if o["skip"]:
            print(f"    skipped: {o['skip']}")
            continue
        print(f"    The rows are copied to {os.path.join(run_dir, 'backup')} first, then removed, and the database is rebuilt.")
        if typed_folder_name(o["fr"]):
            chosen.append(o["fr"])
    return chosen


def remove_rows(folder, db, table, key, keys, backup, label, row_check=None, rebuild=True):
    """Back up, remove and verify rows of one table. Returns a record for cleanup.json.

    key is the primary-key column. Text keys are compared as the exact bytes the database stores (UTF-8 on
    macOS and Linux, UTF-16 in the databases Resilio writes on Windows), so names that are not valid UTF-8
    survive the round trip. row_check(data) may veto a row before anything is removed.
    """
    text_key = isinstance(keys[0], str)
    match = f"CAST({key} AS BLOB)" if text_key else key
    params = None if text_key else ((k,) for k in keys)
    rec = {"folder": folder, "db": db, "table": table, "key": key, "label": label, "rows": len(keys),
           "status": "pending", "backup": backup, "db_bytes_before": os.path.getsize(db)}
    os.makedirs(os.path.dirname(backup), exist_ok=True)
    trial = folder == "trial"               # a rehearsal or check, on a copy
    on = " on a copy" if trial else ""
    con = sqlite3.connect(db, isolation_level=None, timeout=5)
    con.set_progress_handler(_db_step, DB_STEP)
    was_doing = TALLY.doing
    try:
        before = db_facts(con)
        if text_key:
            # CAST(text AS BLOB) gives the stored bytes, which are in the database's own text encoding
            enc = con.execute("pragma encoding").fetchone()[0].upper()
            codec, errors = {"UTF-16LE": ("utf-16-le", "surrogatepass"),
                             "UTF-16BE": ("utf-16-be", "surrogatepass")}.get(enc, ("utf-8", "surrogateescape"))
            params = ((k.encode(codec, errors),) for k in keys)
        count_before = con.execute(f"select count(*) from {table}").fetchone()[0]
        ddl = con.execute("select sql from sqlite_master where name=?", (table,)).fetchone()[0]
        con.execute("ATTACH DATABASE ? AS bak", (backup,))
        con.execute(ddl.replace(f"CREATE TABLE {table}", f"CREATE TABLE bak.{table}", 1))
        con.execute(f"CREATE TEMP TABLE doomed(k BLOB NOT NULL PRIMARY KEY) WITHOUT ROWID")
        # 1. copy the rows to the backup file and commit that on its own, before anything is removed
        TALLY.doing = f"backing up the records{on}"
        con.execute("BEGIN")
        con.executemany("INSERT INTO doomed VALUES(?)", params)
        con.execute(f"INSERT INTO bak.{table} SELECT * FROM main.{table} WHERE {match} IN (SELECT k FROM doomed)")
        con.execute("COMMIT")
        saved = con.execute(f"select count(*) from bak.{table}").fetchone()[0]
        if saved != len(keys):
            rec["status"] = f"failed: only {saved:,} of {len(keys):,} rows could be backed up; nothing removed"
            return rec
        if row_check:
            vetoed = 0
            for (d,) in con.execute(f"select data from bak.{table}"):
                note("records_read")
                vetoed += not row_check(d)
            if vetoed:
                rec["status"] = f"failed: {vetoed:,} rows are not what the scan saw; nothing removed"
                return rec
        # 2. remove them in one transaction; any surprise in the count undoes it
        TALLY.doing = f"removing the records{on}"
        con.execute("BEGIN IMMEDIATE")
        removed = con.execute(f"DELETE FROM main.{table} WHERE {match} IN (SELECT k FROM doomed)").rowcount
        if removed != len(keys):
            con.execute("ROLLBACK")
            rec["status"] = f"failed: {removed:,} rows matched instead of {len(keys):,}; nothing removed"
            return rec
        con.execute("COMMIT")
        rec["status"] = "removed"
        if not trial:
            note("records_removed", removed)
        # 3. rebuild the file so the space is actually given back
        con.execute("DROP TABLE temp.doomed")
        con.execute("DETACH DATABASE bak")
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        if rebuild:   # a rehearsal on a copy skips this: it is the slow part and changes nothing that is checked
            TALLY.doing = f"compacting the database{on}"
            con.execute("VACUUM")
            con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        # 4. verify
        problems = []
        TALLY.doing = f"checking the database{on}"
        check = con.execute("pragma integrity_check").fetchone()[0]
        if check != "ok":
            problems.append(f"integrity check: {str(check)[:120]}")
        count_after = con.execute(f"select count(*) from {table}").fetchone()[0]
        if count_after != count_before - len(keys):
            problems.append(f"row count is {count_after:,}, expected {count_before - len(keys):,}")
        after = db_facts(con)
        if after != before:
            problems.append("database settings or layout changed: " +
                            ", ".join(k for k in before if before[k] != after.get(k)))
        rec["problems"] = problems
    except sqlite3.Error as e:
        if rec["status"] != "removed":
            rec["status"] = f"failed: {e}; nothing removed"
            return rec
        rec["problems"] = [f"after removal: {e}"]
    finally:
        TALLY.doing = was_doing
        con.close()
    rec["db_bytes_after"] = os.path.getsize(db)
    if rec["problems"]:
        print("    Verification failed; putting the rows back.")
        restore_db(rec)
    return rec


def unloadable_options(rep, results, opts, run_dir):
    """Entries Resilio cannot load, per folder. Returns (reason it is not offered or None, list of options)."""
    cat = next(c for c in rep["categories"] if c["id"] == "unloadable_entries")
    if cat["status"].startswith("blocked"):
        return cat["status"], []
    if opts.no_backup:
        return ("with --no-backup: this build always backs up the rows it removes", []) if cat["items"] else (None, [])
    out = []
    for fr in results:
        paths = fr.get("_unloadable_paths") or []
        if not paths:
            continue
        skip = None
        if other_blocks(fr, 3):
            skip = "held back for this folder: " + "; ".join(other_blocks(fr, 3))
        elif wal_size(fr["_files_db"]) > 0:
            skip = "Resilio left unfinished writes on this database"
        out.append({"fr": fr, "rows": len(paths), "bytes": 0, "skip": skip})
    return None, out


def archive_options(rep, results, opts, run_dir, cid):
    """One kind of Archive content per folder. Returns (reason it is not offered or None, list of options)."""
    kind = ARCHIVE_KINDS[cid]
    cat = next(c for c in rep["categories"] if c["id"] == cid)
    if cat["status"].startswith("blocked"):
        return cat["status"], []
    if opts.no_backup:
        return ("with --no-backup: this build always backs up what it removes from the Archive", []) \
            if cat["items"] else (None, [])
    out = []
    for fr in results:
        part = (fr.get("archive") or {}).get(kind) or {}
        if not part.get("old_files"):
            continue
        skip = None
        if wal_size(fr["_main_db"]) > 0:
            skip = "Resilio left unfinished writes on this database"
        elif shutil.disk_usage(run_dir).free < part["old_bytes"] * 1.05 + 50_000_000:
            skip = f"needs {human(part['old_bytes'])} free for the backup"
        out.append({"fr": fr, "rows": part["old_files"], "bytes": part["old_bytes"], "kind": cid,
                    "days": fr["archive"]["min_age_days"], "skip": skip})
    return None, out


def prompt_folders(heading, blocked, options, describe):
    """Ask, per folder, whether to go ahead with a database cleanup. Returns the folders chosen."""
    if not blocked and not options:
        return []
    print()
    print(heading)
    if blocked:
        print(f"  Not offered: {blocked}")
        return []
    chosen = []
    for o in options:
        print(f"  {o['fr']['path']}: {describe(o)}")
        if o["skip"]:
            print(f"    skipped: {o['skip']}")
            continue
        if typed_folder_name(o["fr"]):
            chosen.append(o["fr"])
    return chosen


def clean_unloadable(fr, run_dir):
    """Remove the rows of entries Resilio cannot load. They are never rows of deleted files, so no check on that."""
    return remove_rows(fr["path"], fr["_files_db"], "files", "path", fr["_unloadable_paths"],
                       os.path.join(run_dir, "backup", f"unloadable-{fr['share']}.sqlite"),
                       "entries Resilio could not load")


def clean_archive(fr, run_dir, state, number, cid):
    """Move one kind of a folder's old Archive files to the backup, then remove their rows from the Archive's index.

    Index rows whose file is no longer in the Archive at all go with them.
    """
    kind = ARCHIVE_KINDS[cid]
    moved = failed = 0
    dest = os.path.join(run_dir, "backup", "files", cid, f"folder-{number}")
    not_moved = set()
    for path, rel, size in fr["_archive_files"][kind]:
        rec = {"category": cid, "original": path, "size": size, "backup": os.path.join(dest, rel)}
        try:
            move_item(path, rec["backup"])
            rec["status"] = "moved"
            moved += 1
        except OSError as e:
            rec["status"] = f"failed: {e}"
            failed += 1
            not_moved.add(rel)
        state["items"].append(rec)
    save_cleanup(run_dir, state)
    keys = [k for k in fr["_archive_keys"][kind]
            if (k if isinstance(k, str) else bytes(k).decode("utf-8", "surrogateescape")) not in not_moved]
    keys += fr["_archive_keys"]["stale"]
    fr["_archive_keys"]["stale"] = []      # removed once, whichever kind is cleaned first
    db_rec = None
    if keys:
        db_rec = remove_rows(fr["path"], fr["_main_db"], "deleted_files2", "path", keys,
                             os.path.join(run_dir, "backup", f"{cid}-rows-{fr['share']}.sqlite"),
                             "Archive index rows")
    return moved, failed, db_rec


def clean_tier2(fr, run_dir):
    """Remove one folder's piece data that no file row refers to."""
    return remove_rows(fr["path"], fr["_main_db"], "meta", "hash", fr["_unref_hashes"],
                       os.path.join(run_dir, "backup", f"rows-{fr['share']}.sqlite"), "unused piece-data rows")


def is_deleted_row(data):
    try:
        return sfe_fields(data).get(2) == 2
    except Exception:
        return False


def clean_tier3(fr, run_dir):
    """Remove one folder's removable deleted-file rows, then the piece data only they referred to."""
    recs = [remove_rows(fr["path"], fr["_files_db"], "files", "path", fr["_tomb_paths"],
                        os.path.join(run_dir, "backup", f"deleted-rows-{fr['share']}.sqlite"),
                        "deleted-file rows", row_check=is_deleted_row)]
    recs[0]["none_on_disk_at_removal"] = bool(fr.get("_disk_checked"))
    if recs[0]["status"] == "removed" and fr["_tomb_meta"] and 2 not in fr.get("blocked_tiers", {}):
        recs.append(remove_rows(fr["path"], fr["_main_db"], "meta", "hash", fr["_tomb_meta"],
                                os.path.join(run_dir, "backup", f"deleted-rows-meta-{fr['share']}.sqlite"),
                                "piece-data rows of deleted files"))
    return recs


TIER3_WARNING = (
    "THIS ONLY LASTS IF EVERY DEVICE IS CLEANED. This folder also syncs with: {peers}.\n"
    "Run this tool on each of them before Resilio starts again on any device. A device that still\n"
    "has these rows sends them back when it reconnects, and that part of the saving is lost.\n"
    "Nothing breaks if that happens; the rows simply return.")
TIER3_NO_PEERS = "No other device is recorded for this folder, so the rows stay removed."


def tier3_options(rep, results, opts, run_dir):
    """What tier 3 could remove per folder. Returns (reason it is not offered or None, list of options)."""
    cat = next(c for c in rep["categories"] if c["id"] == "old_tombstones")
    if cat["status"].startswith("blocked"):
        return cat["status"], []
    if opts.no_backup:
        return ("with --no-backup: this build always backs up the rows it removes", []) if cat["items"] else (None, [])
    out = []
    for fr in results:
        t = fr.get("tombstones", {})
        n = t.get("decisions", {}).get("removable", 0)
        if not n:
            continue
        held = fr.get("blocked_tiers", {})
        size = t["decision_bytes"]["removable"] + (0 if 2 in held else fr["meta"]["bytes"].get("removable_tombstones", 0))
        need = int(size * 1.3) + 1_000_000
        skip = None
        if 3 in held:
            skip = "held back for this folder: " + "; ".join(held[3])
        elif any(wal_size(db) > 0 for db in (fr["_files_db"], fr["_main_db"])):
            skip = "Resilio left unfinished writes on this folder's databases"
        elif shutil.disk_usage(run_dir).free < need or \
                shutil.disk_usage(os.path.dirname(fr["_files_db"])).free < os.path.getsize(fr["_files_db"]):
            skip = f"needs {human(need)} free for the backup and room to rebuild the database"
        out.append({"fr": fr, "rows": n, "bytes": size, "memory": n * ROW_MEMORY_BYTES,
                    "kept": fr["files"]["tombstones"] - n, "peers": [p["name"] for p in fr["peers"]], "skip": skip})
    return None, out


def tier3_note(option):
    return TIER3_WARNING.format(peers=", ".join(option["peers"])) if option["peers"] else TIER3_NO_PEERS


def prompt_tier3(rep, results, opts, run_dir):
    """Ask, per folder, whether to remove old deleted-file rows. Returns the folders chosen."""
    blocked, options = tier3_options(rep, results, opts, run_dir)
    if not blocked and not options:
        return []
    print()
    print("OLD DELETED-FILE ROWS: rows for files deleted long ago.")
    if blocked:
        print(f"  Not offered: {blocked}")
        return []
    chosen = []
    for o in options:
        print(f"  {o['fr']['path']}: {o['rows']:,} rows, {human(o['bytes'])} on disk, "
              f"up to about {human(o['memory'])} of memory (an upper estimate).")
        print(f"    {o['kept']:,} newer or unconfirmed rows are kept.")
        if o["skip"]:
            print(f"    skipped: {o['skip']}")
            continue
        for line in tier3_note(o).splitlines():
            print("    " + line)
        if typed_folder_name(o["fr"]):
            chosen.append(o["fr"])
    return chosen


def restore_db(rec):
    """Put backed-up rows back. Rows that exist again (Resilio rewrote them) are left as they are."""
    con = sqlite3.connect(rec["db"], isolation_level=None, timeout=5)
    con.set_progress_handler(_db_step, DB_STEP)
    try:
        if not os.path.isfile(rec["backup"]):
            rec.setdefault("problems", []).append(f"backup file is missing: {rec['backup']}")
            return False
        con.execute("ATTACH DATABASE ? AS bak", (rec["backup"],))
        con.execute("BEGIN IMMEDIATE")
        con.execute(f"INSERT OR IGNORE INTO main.{rec['table']} SELECT * FROM bak.{rec['table']}")
        key = rec.get("key", "hash")
        missing = con.execute(f"select count(*) from bak.{rec['table']} b where not exists "
                              f"(select 1 from main.{rec['table']} m where m.{key} = b.{key})").fetchone()[0]
        if missing:
            con.execute("ROLLBACK")
            rec.setdefault("problems", []).append(f"{missing:,} rows could not be put back")
            return False
        con.execute("COMMIT")
        rec["status"] = "restored"
        return True
    except sqlite3.Error as e:
        rec.setdefault("problems", []).append(f"restore failed: {e}")
        return False
    finally:
        con.close()


def tier2_summary(recs):
    L = ["", "DATABASE CLEANUP RESULT"]
    for rec in recs:
        L.append(f"  {rec['folder']}: {rec['rows']:,} {rec.get('label', 'rows')}, {rec['status']}")
        if "db_bytes_after" in rec:
            L.append(f"    database file: {human(rec['db_bytes_before'])} -> {human(rec['db_bytes_after'])}")
        for pr in rec.get("problems", []):
            L.append(f"    PROBLEM: {pr}")
        if rec["status"] == "removed" and not rec.get("problems"):
            L.append("    Verified: integrity check passed, row count is exact, settings and layout unchanged.")
    return "\n".join(L) + "\n"


# ---------------------------------------------------------------- commands

class Session:
    """One run: stop Resilio, scan, clean what was chosen, restart. Shared by the command line and the GUI.

    Everything it has to say is printed, so a caller can show or capture the text.
    """

    def __init__(self, opts):
        self.opts = opts
        self.now = time.time()
        self.storage = find_storage(opts.storage)
        self.setup = read_setup(self.storage)
        backup_root = os.path.normpath(os.path.expanduser(opts.backup_root))  # normpath: one kind of slash
        for f in self.setup["folders"]:
            if is_inside(backup_root, f["path"]):
                raise Abort(f"--backup-root {backup_root} is inside the synced folder {f['path']}. Pick another place.")
        base = os.path.join(backup_root, "resilio-clean-" + time.strftime("%Y%m%d-%H%M%S", time.localtime(self.now)))
        self.run_dir, n = base, 1
        while os.path.exists(self.run_dir):  # two runs in the same second
            n += 1
            self.run_dir = f"{base}_{n}"
        self.wanted = [os.path.realpath(os.path.expanduser(p)) for p in opts.folder or []]
        self._pick_targets(self.setup)  # fail early, before stopping anything
        self.resilio = Resilio()
        self.resilio.storage = self.storage   # lets it wait for a quiet index before quitting
        self.rss = None
        self.uptime_before = None
        self.outcome = None   # disk and memory figures before and after, set at finish when something was removed
        self.stopped = False
        self.hold = False     # leave Resilio stopped at the end (asked for after removing deleted-file rows)
        self.finished = False
        self.state = None     # what was removed; None until something is
        self.rep = None
        self.results, self.file_items, self.targets = [], [], []

    def _pick_targets(self, setup):
        targets = []
        for f in setup["folders"]:
            if self.wanted and os.path.realpath(f["path"]) not in self.wanted:
                f["_skipped"] = True
            elif not f["share"] or (f["service"] and not self.wanted):
                f["_skipped"] = True
            else:
                targets.append(f)
        if not targets:
            raise Abort("no folders to scan")
        return targets

    def stop(self):
        if self.opts.no_process_control:
            return
        self.rss = self.resilio.rss_bytes()
        pids = self.resilio.pids()
        self.uptime_before = self.resilio.uptime(pids[0]) if pids else None
        if pids:
            print("Stopping Resilio Sync...")
            with doing("waiting for Resilio to close"):
                self.stopped = self.resilio.stop()
        else:
            print("Resilio Sync is not running.")

    def scan(self):
        """Scan and write the report files. Returns the report as text; the data is in self.rep."""
        opts, run_dir = self.opts, self.run_dir
        # Resilio saves sync.dat when it quits, so read it again now for the final state.
        self.setup = read_setup(self.storage)
        self.targets = self._pick_targets(self.setup)
        # A clean quit ends with Resilio saving sync.dat. If it wasn't saved, Resilio crashed or was killed.
        self.setup["clean_shutdown"] = (self.setup["state_saved_at"] >= self.resilio.stop_requested - 2) \
            if self.stopped else None
        if self.stopped and self.resilio.stop_requested:
            try:
                fresh = [n for n in os.listdir(self.storage) if n.lower().endswith(".dmp")
                         and os.path.getmtime(os.path.join(self.storage, n)) >= self.resilio.stop_requested - 5]
            except OSError:
                fresh = []
            if fresh:
                self.setup["clean_shutdown"] = False
                self.setup["crashed_on_quit"] = True
        os.makedirs(os.path.join(run_dir, "manifest"), exist_ok=True)   # a scan may be repeated within one run
        tmp_dir = os.path.join(run_dir, "tmp")
        print("Scanning storage folder...")
        self.file_items = scan_storage_files(self.storage, self.setup, self.now)
        self.results = []
        with open(os.path.join(run_dir, "manifest", "tombstones.csv"), "w", newline="", encoding="utf-8",
                  errors="surrogateescape") as tf, \
             open(os.path.join(run_dir, "manifest", "meta.csv"), "w", newline="", encoding="utf-8") as mf:
            tw, mw = csv.writer(tf), csv.writer(mf)
            tw.writerow(["folder", "path", "kind", "size", "deleted_at", "age_days", "decision"])
            mw.writerow(["folder", "hash", "bytes", "reason"])
            for f in self.targets:
                print(f"Scanning {f['path']} ...")
                self._still_stopped("during the scan")
                r = scan_folder(f, opts, tmp_dir, self.now, tw, mw)
                self.file_items += r.pop("partial_items", [])
                self.results.append(r)
        shutil.rmtree(tmp_dir, ignore_errors=True)
        with open(os.path.join(run_dir, "manifest", "files.csv"), "w", newline="", encoding="utf-8",
                  errors="surrogateescape") as fh:
            fw = csv.writer(fh)
            fw.writerow(["category", "path", "size", "modified"])
            for cat, p, size, mtime in self.file_items:
                fw.writerow([cat, p, size, time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mtime))])
        self.rep = build_report(self.storage, self.setup, self.file_items, self.results, opts, self.now,
                                self.rss, run_dir)
        self.rep["resilio_uptime_before"] = self.uptime_before
        with open(os.path.join(run_dir, "report.json"), "w", encoding="utf-8", errors="surrogateescape") as fh:
            json.dump(self.rep, fh, indent=1)
        out = render_text(self.rep)
        with open(os.path.join(run_dir, "report.txt"), "w", encoding="utf-8", errors="surrogateescape") as fh:
            fh.write(out)
        return out

    def _still_stopped(self, when):
        if not self.opts.no_process_control and self.resilio.pids():
            raise Abort(f"Resilio Sync started again {when}. Nothing more was changed.")

    def _record(self, summary):
        with open(os.path.join(self.run_dir, "report.txt"), "a", encoding="utf-8", errors="surrogateescape") as fh:
            fh.write(summary)
        sys.stdout.write(summary.encode("utf-8", "replace").decode("utf-8"))

    def _db_state(self):
        if self.state is None:
            self.state = {"mode": "move", "started": time.strftime("%Y-%m-%d %H:%M:%S"),
                          "storage": self.storage, "items": [], "problems": []}
        self.state.setdefault("db", [])
        return self.state

    def tier1_options(self):
        return [c for c in self.rep["categories"] if c["tier"] == 1 and c["items"]]

    def tier2_options(self):
        return tier2_options(self.rep, self.results, self.opts, self.run_dir)

    def tier3_options(self):
        return tier3_options(self.rep, self.results, self.opts, self.run_dir)

    def clean_files(self, chosen):
        """Tier 1: move (or delete) the chosen file categories."""
        self._still_stopped("before the cleanup")
        self.state = clean_tier1(self.file_items, set(chosen), self.run_dir, self.storage,
                                 [f["prefs"] for f in self.targets], self.opts.no_backup)
        self._record(cleanup_summary(self.state))

    def _rehearse(self, fr, steps):
        """Rehearse each removal on a copy. steps: (database, table, key column, keys, row check). True = go ahead."""
        if getattr(self.opts, "no_rehearsal", False):
            return True
        for db, table, key, keys, check in steps:
            if not keys:
                continue
            ok, text = rehearse(db, table, key, keys, os.path.join(self.run_dir, "rehearsal"), check)
            print(f"    Rehearsal on a copy first ({table} table): {text}")
            if ok is False:
                self._record(f"  {fr['path']}: the rehearsal on a copy went wrong ({text}).\n"
                             "    Nothing was removed from this folder's database.\n")
                return False
        return True

    def clean_piece_data(self, folders):
        """Tier 2: remove unreferenced piece data in the given folders (scan results)."""
        self._still_stopped("before the cleanup")
        state, done = self._db_state(), []
        for fr in folders:
            print(f"  Cleaning {fr['path']} ...")
            if not self._rehearse(fr, [(fr["_main_db"], "meta", "hash", fr["_unref_hashes"], None)]):
                continue
            done.append(clean_tier2(fr, self.run_dir))
            state["db"].append(done[-1])
            save_cleanup(self.run_dir, state)
        self._record(tier2_summary(done))

    def unloadable_options(self):
        return unloadable_options(self.rep, self.results, self.opts, self.run_dir)

    def archive_options(self, cid):
        return archive_options(self.rep, self.results, self.opts, self.run_dir, cid)

    def clean_unloadable(self, folders):
        """Remove the rows of entries Resilio cannot load, in the given folders (scan results)."""
        self._still_stopped("before the cleanup")
        state, done = self._db_state(), []
        for fr in folders:
            print(f"  Cleaning {fr['path']} ...")
            if not self._rehearse(fr, [(fr["_files_db"], "files", "path", fr["_unloadable_paths"], None)]):
                continue
            done.append(clean_unloadable(fr, self.run_dir))
            state["db"].append(done[-1])
            save_cleanup(self.run_dir, state)
        self._record(tier2_summary(done))

    def clean_archive(self, folders, cid):
        """Move one kind of old Archive files to this run's backup and drop their index rows, in the given folders."""
        self._still_stopped("before the cleanup")
        state, done = self._db_state(), []
        what = "earlier versions" if cid == "archive_revisions" else "copies of deleted files"
        lines = ["", "ARCHIVE RESULT"]
        for fr in folders:
            print(f"  Removing old {what} from the Archive of {fr['path']} ...")
            keys = fr["_archive_keys"][ARCHIVE_KINDS[cid]] + fr["_archive_keys"]["stale"]
            if not self._rehearse(fr, [(fr["_main_db"], "deleted_files2", "path", keys, None)]):
                continue
            moved, failed, rec = clean_archive(fr, self.run_dir, state, self.results.index(fr) + 1, cid)
            lines.append(f"  {fr['path']}: {moved:,} {what} moved to the backup"
                         + (f", {failed:,} could not be moved" if failed else ""))
            if rec:
                state["db"].append(rec)
                done.append(rec)
            save_cleanup(self.run_dir, state)
        self._record("\n".join(lines) + "\n" + (tier2_summary(done) if done else ""))

    def clean_deleted_rows(self, folders):
        """Tier 3: remove old deleted-file rows. Returns the other devices that still have them."""
        self._still_stopped("before the cleanup")
        state, done = self._db_state(), []
        for fr in folders:
            print(f"  Cleaning {fr['path']} ...")
            steps = [(fr["_files_db"], "files", "path", fr["_tomb_paths"], is_deleted_row)]
            if 2 not in fr.get("blocked_tiers", {}):
                steps.append((fr["_main_db"], "meta", "hash", fr["_tomb_meta"], None))
            if not self._rehearse(fr, steps):
                continue
            recs = clean_tier3(fr, self.run_dir)
            done += recs
            state["db"] += recs
            save_cleanup(self.run_dir, state)
        self._record(tier2_summary(done))
        if not any(r["status"] == "removed" for r in done):
            return []
        return sorted({p["name"] for fr in folders for p in fr["peers"]})

    def _outcome(self):
        """Disk before and after, measured while Resilio is still stopped. Memory can only be compared later."""
        backup = os.path.join(self.run_dir, "backup")
        o = {"storage_bytes_before": self.rep["storage_bytes"], "storage_bytes_after": tree_size(self.storage),
             "backup_bytes": tree_size(backup) if os.path.isdir(backup) else 0,
             "memory_before": self.rss, "uptime_before": self.uptime_before}
        self.outcome = self.state["outcome"] = o
        save_cleanup(self.run_dir, self.state)
        L = ["", "RESULT"] + outcome_lines(o, self.run_dir)
        self._record("\n".join(L) + "\n")

    def has_backup(self):
        return not self.opts.no_backup and os.path.isdir(os.path.join(self.run_dir, "backup"))

    def prune_lists(self):
        """Drop the per-item lists nobody needs any more. They are large (166 MB for a 1.2 million row index).

        A run that removed nothing keeps only its small report. A run that removed something keeps the lists
        that record what it removed. Report-only runs and --keep-lists keep everything.
        """
        manifest = os.path.join(self.run_dir, "manifest")
        if self.opts.report_only or self.opts.keep_lists or not os.path.isdir(manifest):
            return
        keep = set()
        if self.state:
            if any(r["status"] in ("moved", "deleted") for r in self.state.get("items", [])):
                keep.add("files.csv")
            for r in self.state.get("db", []):
                if r["status"].startswith("removed"):
                    keep.add("tombstones.csv" if r["table"] == "files" else "meta.csv")
        freed = 0
        for name in os.listdir(manifest):
            if name not in keep:
                path = os.path.join(manifest, name)
                freed += os.path.getsize(path)
                os.remove(path)
        if not keep:
            os.rmdir(manifest)
        if freed > 1_000_000:
            print(f"Removed {human(freed)} of item lists from this run's folder; the report is kept.")

    def finish(self):
        """Tidy the run folder and restart Resilio if this run stopped it. Safe to call more than once."""
        if self.finished:
            return
        self.finished = True
        try:
            self.prune_lists()
        except OSError as e:
            print(f"Could not tidy the run folder: {e}")
        if self.state and self.rep and self.outcome is None and not getattr(self, "is_check", False):
            try:
                self._outcome()
            except OSError as e:
                print(f"Could not measure the result: {e}")
        if self.stopped and self.hold:
            print("Resilio Sync was left stopped, as you asked. Start it yourself when the other devices are done.")
        elif self.stopped and not self.opts.no_restart:
            print("Restarting Resilio Sync...")
            if self.resilio.start():
                print("Resilio Sync is running again.")


def cmd_run(opts):
    s = Session(opts)
    try:
        s.stop()
        out = s.scan()
        print()
        sys.stdout.write(out.encode("utf-8", "replace").decode("utf-8"))
        if not opts.report_only:
            print()
            chosen = prompt_tier1(s.rep, opts, s.run_dir)
            if chosen:
                s.clean_files(chosen)
            folders2 = prompt_tier2(s.rep, s.results, opts, s.run_dir)
            if folders2:
                s.clean_piece_data(folders2)
            folders3 = prompt_tier3(s.rep, s.results, opts, s.run_dir)
            if folders3:
                others = s.clean_deleted_rows(folders3)
                if others:
                    print()
                    print(f"  To keep this saving, clean these devices too before any Resilio starts: {', '.join(others)}.")
                    if s.stopped and not opts.no_restart:
                        s.hold = not ask("  Start Resilio Sync on this device now? Answer no to leave it stopped "
                                         "while you clean the others.", True)
            folders4 = prompt_folders(
                "ENTRIES RESILIO CANNOT LOAD: rows whose parent folder has no row, named as failed in Resilio's log.",
                *s.unloadable_options(), lambda o: f"{o['rows']:,} entries. Their rows are backed up first, then removed.")
            if folders4:
                s.clean_unloadable(folders4)
            for cid, heading in (
                    ("archive_revisions", "ARCHIVE, EARLIER VERSIONS: previous versions of files you still have."),
                    ("archive_deleted", "ARCHIVE, DELETED FILES: the last copies of files that were deleted.")):
                chosen = prompt_folders(
                    heading, *s.archive_options(cid),
                    lambda o: f"{o['rows']:,} files older than {o['days']} days, {human(o['bytes'])}. They are moved to "
                              "this run's backup. After you free that backup they cannot be recovered.")
                if chosen:
                    s.clean_archive(chosen, cid)
            if s.state is None:
                print("Nothing was removed.")
            elif s.has_backup():
                print(f"  Undo:        resilio-clean restore {s.run_dir}")
                print(f"  Free space:  resilio-clean purge {s.run_dir}")
    finally:
        s.finish()
    return 0


def _fingerprint(db, table, key):
    con = sqlite3.connect(db, timeout=5)
    try:
        return con.execute(f"select count(*), total(length(data)), total(length(cast({key} as blob))) "
                           f"from {table}").fetchone()
    finally:
        con.close()


def rehearse(db, table, key, keys, work_dir, row_check=None):
    """Do a removal and its undo on a throwaway copy of the database first. Returns (passed, text).

    passed is None when the rehearsal could not be run (no room for the copy); the caller then goes ahead,
    because the real removal has its own backup, verification and automatic undo.
    """
    if not keys:
        return None, "nothing to rehearse"
    need = int(os.path.getsize(db) * 1.1) + 20_000_000
    os.makedirs(work_dir, exist_ok=True)
    try:
        if shutil.disk_usage(work_dir).free < need:
            return None, f"skipped: it needs {human(need)} free for the copy"
        copy = os.path.join(work_dir, "copy.db")
        with doing("copying the database for the rehearsal"):
            for ext in ("", "-wal", "-shm"):
                if os.path.exists(db + ext):
                    copy_file(db + ext, copy + ext, stat=True)
        return _trial(copy, table, key, list(keys), os.path.join(work_dir, "rows.sqlite"), row_check, rebuild=False)
    except Exception as e:  # a rehearsal must report, not stop the run
        return False, f"FAILED: {type(e).__name__}: {e}"
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def _trial(db, table, key, keys, backup, row_check=None, rebuild=True):
    """Remove rows from a copy of a database and put them back. Returns (passed, text)."""
    if not keys:
        return None, "nothing to try (no such rows here)"
    before = _fingerprint(db, table, key)
    rec = remove_rows("trial", db, table, key, keys, backup, "rows", row_check=row_check, rebuild=rebuild)
    if rec["status"] != "removed" or rec.get("problems"):
        return False, "FAILED at removal: " + "; ".join([rec["status"]] + rec.get("problems", []))
    if _fingerprint(db, table, key)[0] != before[0] - len(keys):
        return False, "FAILED: the row count after removal is wrong"
    if not restore_db(rec):
        return False, "FAILED at undo: " + "; ".join(rec.get("problems", []))
    if _fingerprint(db, table, key) != before:
        return False, "FAILED: the table is not the same after undo"
    return True, f"passed ({len(keys):,} rows removed and put back)"


def trial_folder(fr, trial_dir):
    """Try both database cleanups on private copies of one folder's databases. The originals are only read."""
    out = {"encoding": "?", "tier2": (None, "not tried"), "tier3": (None, "not tried")}
    dbs = {"files": fr["_files_db"], "main": fr["_main_db"]}
    need = sum(os.path.getsize(d) for d in dbs.values()) * 2.5 + 50_000_000
    os.makedirs(trial_dir, exist_ok=True)
    try:
        if shutil.disk_usage(trial_dir).free < need:
            out["tier2"] = out["tier3"] = (None, f"not tried: needs {human(need)} of free space for the copies")
            return out
        copies = {}
        for name, db in dbs.items():
            copies[name] = os.path.join(trial_dir, name + ".db")
            with doing("copying the databases for the check"):
                for ext in ("", "-wal", "-shm"):
                    if os.path.exists(db + ext):
                        copy_file(db + ext, copies[name] + ext, stat=True)
        con = sqlite3.connect(copies["files"])
        try:
            out["encoding"] = con.execute("pragma encoding").fetchone()[0]
        finally:
            con.close()
        for tier, name, table, key, keys, check in (
                (2, "main", "meta", "hash", fr["_unref_hashes"], None),
                (3, "files", "files", "path", fr["_tomb_paths"], is_deleted_row)):
            try:
                out[f"tier{tier}"] = _trial(copies[name], table, key, list(keys),
                                            os.path.join(trial_dir, f"bak{tier}.sqlite"), check)
            except Exception as e:  # a check must report, not stop
                out[f"tier{tier}"] = (False, f"FAILED: {type(e).__name__}: {e}")
    finally:
        shutil.rmtree(trial_dir, ignore_errors=True)
    return out


WRITE_TEST_ROWS = 20


def _dumps(storage):
    return {n for n in os.listdir(storage) if n.lower().endswith(".dmp")}


def write_test(s, trials):
    """Remove a few old deleted-file rows for real, let Resilio run on the result, and check it afterwards.

    Returns (passed or None, lines). The rows are put back if anything looks wrong.
    """
    ok = [(fr, t) for fr, t in trials if t.get("tier3", (None,))[0] is True and not other_blocks(fr, 3)
          and not any(wal_size(d) > 0 for d in (fr["_files_db"], fr["_main_db"]))]
    if not ok:
        return None, ["not run: no folder has old deleted-file rows that passed the trial on a copy"]
    if not s.opts.no_process_control and not (s.stopped and s.rep.get("clean_shutdown")):
        return None, ["not run: it needs Resilio running when the check starts, and a clean shutdown"]
    fr = min(ok, key=lambda x: os.path.getsize(x[0]["_files_db"]))[0]
    number = [f for f, _t in trials].index(fr) + 1
    keys = list(fr["_tomb_paths"])[:WRITE_TEST_ROWS]
    db = fr["_files_db"]
    L = []
    state = s._db_state()
    rec = remove_rows(fr["path"], db, "files", "path", keys,
                      os.path.join(s.run_dir, "backup", f"write-test-{fr['share']}.sqlite"),
                      "deleted-file rows (write test)", row_check=is_deleted_row)
    state["db"].append(rec)
    save_cleanup(s.run_dir, state)
    if rec["status"] != "removed" or rec.get("problems"):
        return False, [f"FAILED at removal in folder {number}: " + "; ".join([rec["status"]] + rec.get("problems", []))]
    L.append(f"removed {len(keys)} old deleted-file rows from folder {number} for real")
    problems = []
    if s.opts.no_process_control:
        L.append("Resilio was not started on the result (--no-process-control)")
    else:
        before = _dumps(s.storage)
        print("  Starting Resilio Sync on the changed index...")
        if not s.resilio.start():
            problems.append("Resilio did not start or did not stay up")
        else:
            print(f"  Letting it run for {MIN_UPTIME // 60} minutes, then stopping it again...")
            s.resilio.stop()
            if s.resilio.pids():
                problems.append("Resilio could not be stopped again")
            else:
                setup = read_setup(s.storage)
                if setup["state_saved_at"] < s.resilio.stop_requested - 2:
                    problems.append("Resilio did not shut down cleanly after running on the changed index")
        new = _dumps(s.storage) - before
        if new:
            problems.append(f"Resilio wrote {len(new)} crash dump(s)")
        if not problems:
            L.append(f"Resilio ran on it for {MIN_UPTIME // 60} minutes, shut down cleanly, and wrote no crash dump")
    if not s.resilio.pids() or s.opts.no_process_control:
        con = sqlite3.connect(db, timeout=5)
        try:
            res = con.execute("pragma integrity_check").fetchone()[0]
            if res != "ok":
                problems.append(f"index integrity check: {str(res)[:100]}")
            enc = con.execute("pragma encoding").fetchone()[0].upper()
            codec, errors = {"UTF-16LE": ("utf-16-le", "surrogatepass"),
                             "UTF-16BE": ("utf-16-be", "surrogatepass")}.get(enc, ("utf-8", "surrogateescape"))
            back = sum(con.execute("select count(*) from files where cast(path as blob) = ?",
                                   (k.encode(codec, errors),)).fetchone()[0] for k in keys)
        finally:
            con.close()
        if not problems:
            L.append("the index is intact; " + (f"all {len(keys)} rows stayed removed" if not back else
                     f"{back} of the {len(keys)} rows were sent back by another device, which is expected"))
        else:
            restore_db(rec)
            save_cleanup(s.run_dir, state)
            L.append("the rows were put back" if rec["status"] == "restored" else "THE ROWS COULD NOT BE PUT BACK")
    if problems:
        return False, ["FAILED: " + "; ".join(problems)] + L
    fmt = fr.get("format") or {}
    if fmt.get("fingerprint") and not s.opts.no_process_control:   # only a run with Resilio itself counts
        record_proven_here(s.opts.backup_root, fmt["fingerprint"], 3, s.rep.get("resilio_version"))
        L.append(f"index format {fmt['fingerprint']} is now recorded as proven on this machine for old deleted-file rows")
    L.append(f"undo, if you want the rows back: resilio-clean restore {s.run_dir}")
    return True, L


def render_check(s, trials, write=None):
    rep, L = s.rep, []
    w = L.append
    w("SAFETY CHECK")
    w("Nothing in Resilio's data was changed. Both database cleanups were tried on private copies only.")
    w("")
    w(f"  System:        {rep['os']}, Python {sys.version.split()[0]}, SQLite {sqlite3.sqlite_version}")
    version = rep["resilio_version"] or "version not found"
    w(f"  Resilio Sync:  {version}")
    unproven = {t: sorted({p for fr, _t in trials for p in (fr.get("format") or {}).get("problems", {}).get(str(t), [])})
                for t in (2, 3)}
    if s.opts.no_process_control:
        w("  Stop / start:  not tried (--no-process-control)")
    elif not s.stopped:
        w("  Stop / start:  not tried, Resilio was not running. Run the check with Resilio running to test this.")
    else:
        w("  Stop / start:  stopped by the tool; " + {True: "it shut down cleanly", False: "IT DID NOT SHUT DOWN CLEANLY",
                                                      None: "clean shutdown unknown"}[rep.get("clean_shutdown")])
    t1 = [c for c in rep["categories"] if c["tier"] == 1]
    w(f"  Loose files:   {sum(c['items'] for c in t1):,} items recognised in "
      f"{sum(1 for c in t1 if c['items'])} of {len(t1)} categories")
    verdict = {2: [], 3: []}
    for i, (fr, t) in enumerate(trials, 1):
        w("")
        if "meta" not in fr:
            w(f"  Folder {i}: could not be read")
            continue
        w(f"  Folder {i}: {fr['files']['alive'] + fr['files']['tombstones']:,} file rows, text stored as {t['encoding']}")
        for c in fr.get("checks", []):
            w(f"    [{'ok' if c['ok'] else 'FAIL'}] {c['name']}" + ("" if c["ok"] else f": {c.get('detail', '')}"))
        for tier, label in ((2, "unused piece data"), (3, "old deleted-file rows")):
            ok, text = t[f"tier{tier}"]
            held = other_blocks(fr, tier)
            w(f"    Removing {label} on a copy, then undoing it: {text}")
            verdict[tier].append(False if ok is False else ("held" if held else ok))
    w("")
    w("RESULT")
    w("  Loose files need no check of the index; that cleanup is offered everywhere.")
    for tier, label in ((2, "Unused piece data"), (3, "Old deleted-file rows")):
        v = verdict[tier]
        if any(x is False for x in v):
            line = "DO NOT USE on this setup: the trial failed. Please report this output."
        elif "held" in v and not any(x is True for x in v):
            line = "held back here: a safety check on reading the index failed (see above)."
        elif any(x is True for x in v):
            line = "the mechanics work here" + (" in the folders that passed their checks." if "held" in v else ".")
        else:
            line = "nothing to try it on."
        w(f"  {label}: {line}")
        if not unproven[tier]:
            w(f"      The index format here is one this cleanup was proven on ({'; '.join(SEEN_ON[tier])}).")
        else:
            w("      The index format here is NOT one this cleanup was proven on, because:")
            for reason in unproven[tier]:
                w(f"        - {reason}")
    if write is None:
        w("  What this check did not show: that Resilio itself runs correctly on a cleaned index.")
        w("  The small real test finds that out: it removes 20 old deleted-file rows for real, runs Resilio on the")
        w("  result for a few minutes, checks it, and puts the rows back if anything is wrong.")
        w("  In the window, answer yes when the check asks about it. In a terminal, add --write-test.")
    else:
        passed, lines = write
        w(f"  Small real write test: {'PASSED' if passed else 'FAILED' if passed is False else 'not run'}")
        for line in lines:
            w(f"      {line}")
        if passed and unproven[3]:
            w("      That was the proof this format lacked. Removing old deleted-file rows is offered here from now on.")
    w("")
    w("Apart from an undo line, this summary contains no folder names, paths or keys, so it is safe to share.")
    return "\n".join(L) + "\n"


def check_points(trials, write):
    """The check's outcome in a few plain sentences, as (True passed / False failed / None not shown, text)."""
    points = []
    readable = all("meta" in fr and all(c["ok"] for c in fr.get("checks", [])) for fr, _t in trials)
    points.append((readable, "Resilio's data could be read and passed every test." if readable else
                   "Some of Resilio's data could not be read, or failed a test."))
    for tier, label in ((2, "Removing leftovers of old file versions"), (3, "Removing records of deleted files")):
        results = [t.get(f"tier{tier}", (None,))[0] for _fr, t in trials]
        if any(r is False for r in results):
            points.append((False, f"{label} failed on a private copy. Do not use it here."))
        elif any(r is True for r in results):
            points.append((True, f"{label} worked on a private copy, and so did undoing it."))
        else:
            points.append((None, f"{label}: there was nothing to try it on."))
    if any((fr.get("format") or {}).get("problems", {}).get(str(t)) for fr, _t in trials for t in (2, 3)) \
            and not (write and write[0]):
        points.append((None, "Your Resilio stores its index in a form this tool has not been proven on. The cleanups "
                             "that depend on it stay switched off until the small real test passes."))
    if write is None:
        points.append((None, "The small real test was not run. Only that test shows that Resilio itself runs "
                             "correctly after a cleanup."))
    elif write[0]:
        points.append((True, "The small real test passed: Resilio ran correctly on a cleaned index."))
    elif write[0] is False:
        points.append((False, "The small real test failed. What it removed was put back."))
    else:
        points.append((None, "The small real test could not run here."))
    return points


def run_check(s, with_write_test=False):
    """Stop, scan, try the database cleanups on copies, optionally do the small real write test.

    Returns the summary text, which is also saved as check.txt. The caller finishes the session.
    """
    s.is_check = True  # a check removes at most a few rows; a disk before/after figure would mislead
    s.stop()
    s.scan()
    return check_scanned(s, with_write_test)


def check_scanned(s, with_write_test=False):
    """The check itself, on a session that has already been stopped and scanned."""
    trials = []
    for i, fr in enumerate(s.results, 1):
        if "meta" in fr:
            print(f"Trying the database cleanups on a copy of folder {i}...")
            s._still_stopped("during the check")
            trials.append((fr, trial_folder(fr, os.path.join(s.run_dir, "trial"))))
        else:
            trials.append((fr, {}))
    write = None
    if with_write_test:
        print("Running the small real write test...")
        s._still_stopped("before the write test")
        write = write_test(s, trials)
    s.check_passed = not any(t.get(k, (None,))[0] is False for _fr, t in trials for k in ("tier2", "tier3")) \
        and (write is None or write[0] is not False)
    s.check_points = check_points(trials, write)
    text = render_check(s, trials, write)
    with open(os.path.join(s.run_dir, "check.txt"), "w", encoding="utf-8") as fh:
        fh.write(text)
    return text


def cmd_check(opts):
    full = make_options()
    for k, v in vars(opts).items():
        setattr(full, k, v)
    s = Session(full)
    try:
        text = run_check(s, opts.write_test)
        print()
        sys.stdout.write(text)
        print(f"Saved as {os.path.join(s.run_dir, 'check.txt')}; the full scan report is next to it.")
    finally:
        s.finish()
    return 0


def cmd_report(opts):
    if not os.path.isfile(os.path.join(opts.run_dir, "report.txt")):
        raise Abort(f"{opts.run_dir} is not a run folder: it has no report.txt")
    with open(os.path.join(opts.run_dir, "report.txt"), encoding="utf-8", errors="replace") as fh:
        sys.stdout.write(fh.read())
    try:
        with open(os.path.join(opts.run_dir, "report.json"), encoding="utf-8", errors="surrogateescape") as fh:
            rep = json.load(fh)
        print("\nNOW, COMPARED WITH THIS RUN'S SCAN")
        print("\n".join(usage_now(rep)))
        cleanup = os.path.join(opts.run_dir, "cleanup.json")
        if os.path.isfile(cleanup):
            run_dir, state = load_run(opts.run_dir)
            lines = came_back_lines(run_dir, state)
            if lines:
                print("\n".join(lines).encode("utf-8", "replace").decode("utf-8"))
    except (OSError, ValueError, KeyError) as e:
        print(f"\nCould not compare with the current state: {e}")
    return 0


def build_parser():
    ap = argparse.ArgumentParser(prog="resilio-clean", description=__doc__.split("\n\n")[0])
    ap.add_argument("--version", action="version", version=f"Resilio Sync Cleaner {VERSION}")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="stop Resilio, scan, report, ask what to clean, clean, restart")
    r.add_argument("--storage", help="Resilio Sync storage folder (found automatically by default)")
    r.add_argument("--folder", action="append", help="only scan this synced folder (repeatable)")
    r.add_argument("--backup-root", default="~/resilio-clean",
                   help="where run folders go (default: a resilio-clean folder in your home folder)")
    r.add_argument("--deleted-older-than", "--tombstones-older-than", dest="tombstones_older_than",
                   type=parse_days, default=180, metavar="DAYS",
                   help="age cutoff for deleted-file rows (default 180d)")
    r.add_argument("--archive-older-than", type=parse_days, default=ARCHIVE_MIN_AGE_DAYS, metavar="DAYS",
                   help=f"age cutoff for what is offered from the Archive (default {ARCHIVE_MIN_AGE_DAYS}d)")
    r.add_argument("--no-restart", action="store_true", help="leave Resilio stopped afterwards")
    r.add_argument("--no-rehearsal", action="store_true",
                   help="skip the rehearsal on a copy that comes before each database cleanup")
    # For tests only: how long after a deletion every peer must have completed a sync before the row may go.
    r.add_argument("--peer-margin-hours", type=float, default=PEER_MARGIN / 3600, help=argparse.SUPPRESS)
    r.add_argument("--report-only", action="store_true",
                   help="report and restart without asking to clean (keeps the per-item lists)")
    r.add_argument("--keep-lists", action="store_true",
                   help="keep the per-item lists (CSV) even when nothing was removed")
    r.add_argument("--no-backup", action="store_true",
                   help="delete chosen files permanently instead of moving them to the run's backup folder")
    r.add_argument("--allow-untested", action="store_true",
                   help="offer database cleanup even where the index format is not one it was proven on")
    r.add_argument("--skip-integrity", action="store_true", help="skip the database integrity check")
    r.add_argument("--skip-disk-check", action="store_true", help="don't count live rows whose file is missing on disk (a report figure only)")
    r.add_argument("--no-process-control", action="store_true",
                   help="don't stop/start Resilio or test locks; only for a storage folder Resilio isn't using")
    r.set_defaults(fn=cmd_run)
    c = sub.add_parser("check", help="harmless safety check: scan, then try the database cleanups on copies")
    c.add_argument("--storage", help="Resilio Sync storage folder (found automatically by default)")
    c.add_argument("--folder", action="append", help="only check this synced folder (repeatable)")
    c.add_argument("--backup-root", default="~/resilio-clean", help="where the check's folder goes")
    c.add_argument("--no-restart", action="store_true", help="leave Resilio stopped afterwards")
    c.add_argument("--write-test", action="store_true",
                   help="also remove 20 old deleted-file rows for real, run Resilio on the result, check it, "
                        "and put the rows back if anything is wrong")
    c.add_argument("--no-process-control", action="store_true", help=argparse.SUPPRESS)
    c.set_defaults(fn=cmd_check)
    p = sub.add_parser("report", help="print the report of a past run")
    p.add_argument("run_dir")
    p.set_defaults(fn=cmd_report)
    p = sub.add_parser("restore", help="put a run's backed-up files and rows back where they were")
    p.add_argument("run_dir")
    p.add_argument("--no-restart", action="store_true", help="leave Resilio stopped afterwards")
    p.add_argument("--no-process-control", action="store_true", help=argparse.SUPPRESS)
    p.set_defaults(fn=cmd_restore)
    p = sub.add_parser("purge", help="delete a run's backup to free the disk space")
    p.add_argument("run_dir")
    p.set_defaults(fn=cmd_purge)
    g = sub.add_parser("gui", help="open the window version")
    g.set_defaults(fn=cmd_gui)
    return ap


def make_options(**overrides):
    """The options of a plain `run`, with some changed. For callers that are not the command line."""
    opts = build_parser().parse_args(["run"])
    for k, v in overrides.items():
        if not hasattr(opts, k):
            raise TypeError(f"unknown option {k}")
        setattr(opts, k, v)
    return opts


def cmd_gui(opts):
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import resilio_clean_gui
    return resilio_clean_gui.main()


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):  # a Windows console cannot show every character in a file name
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    opts = build_parser().parse_args(argv)
    try:
        return opts.fn(opts)
    except Abort as e:
        print(f"Stopped: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
