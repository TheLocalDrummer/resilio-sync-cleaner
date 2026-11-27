#!/usr/bin/env python3
"""Print the decoded entries of a Resilio Sync index database.

    python3 dev/dump_index.py PATH/TO/<share>.<n>.files.db [TEXT]

Shows every entry whose path contains TEXT (all entries when TEXT is omitted), one field per line, with the
field's tag, storage type and value. Nested records are indented. See docs/technical-notes.md, section 3.

The database is opened read-only and is never modified. Quit Resilio Sync first: a database it has open can be
mid-update, and on Windows a large one cannot be read at all while Resilio runs.
"""
import datetime
import os
import pathlib
import sqlite3
import struct
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import resilio_clean as rc  # noqa: E402

TYPES = {1: "bytes", 2: "u8", 4: "u32", 5: "i64"}


def fields(record):
    """Yield (tag, type, value) for each top-level field of a 1SFE record."""
    if record[:4] != b"1SFE":
        raise ValueError("not a 1SFE record")
    i = 5
    while i < len(record):
        kind, tag = record[i], record[i + 1]
        i += 2
        if kind == 2:
            value, i = record[i], i + 1
        elif kind == 4:
            value, i = struct.unpack_from("<I", record, i)[0], i + 4
        elif kind == 5:
            value, i = struct.unpack_from("<q", record, i)[0], i + 8
        elif kind == 1:
            length = struct.unpack_from("<I", record, i)[0]
            value, i = record[i + 4:i + 4 + length], i + 4 + length
        else:
            raise ValueError(f"unknown field type {kind}")
        yield tag, kind, value


def show(record, indent="  "):
    for tag, kind, value in fields(record):
        if isinstance(value, bytes) and value[:4] == b"1SFE":
            print(f"{indent}{tag:>3}  nested")
            show(value, indent + "    ")
            continue
        note = ""
        if kind == 5 and 1_000_000_000 < value < 4_000_000_000:
            note = "   " + datetime.datetime.fromtimestamp(value).isoformat(sep=" ")
        if isinstance(value, bytes):
            value = value.hex() if len(value) <= 40 else f"{value[:20].hex()}... ({len(value)} bytes)"
        print(f"{indent}{tag:>3}  {TYPES[kind]:<5}  {value}{note}")


def main(argv):
    if len(argv) < 2 or not os.path.isfile(argv[1]):
        sys.exit(__doc__)
    if rc.Resilio().pids():
        sys.exit("Resilio Sync is running. Quit it first.")
    wanted = argv[2] if len(argv) > 2 else ""
    con = sqlite3.connect(pathlib.Path(os.path.abspath(argv[1])).as_uri() + "?mode=ro&immutable=1", uri=True)
    con.text_factory = lambda b: b.decode("utf-8", "surrogateescape")
    try:
        for path, data in con.execute("select path, data from files"):
            if wanted in path:
                print(path.encode("utf-8", "replace").decode("utf-8"))
                show(bytes(data))
    finally:
        con.close()


if __name__ == "__main__":
    main(sys.argv)
