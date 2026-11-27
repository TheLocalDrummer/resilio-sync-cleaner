# Technical notes

How Resilio Sync stores its index, what that implies for cleaning it, and how this tool was verified.

Resilio Sync is closed-source and its on-disk format is undocumented. Everything below was established by
observation: by changing files in a synced folder and comparing the index before and after, by reading the debug
log, and by running each cleanup on real installations. Statements are limited to what was observed on the versions
listed in section 1. Where something is inferred or unknown, the text says so.

## 1. Scope

| | Installation A | Installation B |
|---|---|---|
| System | macOS (Apple Silicon) | Windows 11 |
| Resilio Sync | 3.1.2 | 2.7.3 |
| Largest index examined | 1.24 million entries | 1.24 million entries |

The two installations sync one large folder with each other and with a third device, which was not examined. A
small folder created for the purpose was used for every test that could disturb synchronisation.

The folder archive (`.sync/Archive`) was studied on installation B and then cleaned on both; see section 7.

## 2. Storage layout

Resilio keeps its own state in one storage folder per installation, separate from the synced folders.

| Item | Contents |
|---|---|
| `<share>.<n>.files.db` | SQLite. Table `files(path, data)`: one row per path the folder has ever contained. |
| `<share>.<n>.db` | SQLite. Table `meta(hash, data)`: piece data, keyed by content hash. Also `deleted_files2`, the Archive's index (section 7), and `partial_meta`, which the tool does not modify. |
| `<share>.<n>.sf.db` | SQLite. Empty on both installations. |
| `<share>.availability` | Written at every clean exit and read at the next start. Not waste. |
| `sync.dat`, `settings.dat` | Bencoded folder list and settings. They contain folder keys; the tool reads only the fields it needs and never prints them. |
| `sync-v<version>-<time>.backup/` | Full copy of the databases, written when Resilio upgrades itself. Not read again. |
| `sync.log`, `sync.log.*.zip`, `*.dmp` | Debug log, rotated logs, crash dumps. |
| `<folder>/.sync/` | Per synced folder: `ID`, `IgnoreList`, `Archive/`, and `*.!sync` partial downloads. |

All databases use write-ahead logging. After a clean exit no write-ahead log is left behind. After a crash or a
forced termination one is, and `sync.dat` is not saved.

## 3. Index entries

Each row of `files` holds a path and a binary record. The record starts with the four bytes `1SFE` and a version
byte of zero, followed by fields of the form `[type][tag][value]`:

| Type code | Value |
|---|---|
| 1 | Byte string, preceded by a 32-bit little-endian length. May contain a nested record. |
| 2 | 8-bit unsigned integer |
| 4 | 32-bit unsigned integer, little-endian |
| 5 | 64-bit signed integer, little-endian |

Fields the tool relies on:

| Tag | Type | Meaning |
|---|---|---|
| 2 | 2 | State: 1 = present, 2 = deleted |
| 3 | 5 | Time of the last change, including the deletion |
| 4 | 2 | Kind: 1 = file, 2 = folder, 3 = symbolic link, 4 = empty file, 5 = extended-attribute entry |
| 6 | 5 | Size in bytes |
| 7 | 1 | Content hash, 20 bytes. Key into `meta`. |
| 19 | 1 | Second 20-byte hash, set on symbolic links. Also a key into `meta`. |

Other fields were identified with less certainty and are not used: 8 (piece count), 10 (POSIX mode), 11 (identifier
of the device that made the change), 13 (signature), 21 (modification time), 29 (hash of the entry, changes on every
edit), 31 (event sequence number), 32 (nested path components), 34 (local file identifier, absent once deleted).

Thirty-two distinct top-level tags were seen in total. Tag 36 appears only on 3.1.2.

## 4. How file operations change the index

| Operation | `files` | `meta` |
|---|---|---|
| Create | New row, state 1 | One new row per distinct content hash |
| Modify | Row updated in place | New row for the new content. **The row for the old content is kept.** |
| Rename or move | Detected by file identifier. **The old path becomes a deleted row**; the new path gets a new row. Moving a folder leaves one deleted row per child. | Unchanged |
| Change of permissions | No change | No change |
| Delete | **Row kept**, state changes from 1 to 2 | Row kept |

Neither Resilio version was observed to remove a deleted row or a `meta` row. Both tables only grow. In the large
folder examined, 43% of all rows were deleted rows, and on installation A, 1.05 million of 1.65 million `meta`
rows (942 MB) were referred to by no entry at all.

## 5. Piece data and what refers to it

A `meta` row is in use if any entry refers to its hash. Two findings shaped how the tool decides this.

**More than one field refers to piece data.** Symbolic links carry their hash in tag 19, not tag 7. On installation
B, 207 present symbolic links referred to `meta` rows that a tag-7-only rule would have classed as unused. The tool
therefore treats every 20-byte top-level field of a present or retained entry as a possible reference. A search of
40,000 records for unreferenced hashes at any offset found no further references.

**A present file does not always have piece data.** On installation A, every present file's hash was found in `meta`
after the index had settled. On installation B, in its two largest folders, only 52% and 72% were; three smaller
folders on the same installation had 100%. The entries without piece data share one field layout (tags 14, 15 and
34 absent). The cause was not determined. Because the tool cannot then confirm that it understands the link between
entries and piece data, it refuses to remove piece data from any folder where fewer than 90% of present files'
hashes are found.

Removing unreferenced `meta` rows was not observed to affect synchronisation. With a peer connected, and separately
with a peer offline and then catching up on changes it had missed, no data was hashed again, nothing was requested
again, and no error concerning missing piece data appeared in the log.

## 6. Deleted rows and synchronisation

Deleted rows are how a deletion reaches other devices, and they are themselves synchronised.

- **Removed on one device only, peer in sync.** At the next contact the folder's root hash differed from the peer's.
  Resilio requested exactly the missing entries and the hashes matched nine seconds later. No file reappeared. The
  rows were back in the database. The cleanup was harmless and achieved nothing.
- **Removed on one device, peer had not seen the deletion.** The peer sent the entries back as present files and the
  deleted files were downloaded again within seconds.
- **Removed where no other device holds the rows.** The rows stayed removed.

Consequences implemented in the tool:

1. A deleted row is removed only if it is older than a cutoff (180 days by default) and every recorded peer
   completed a synchronisation at least a day after the deletion. A peer's recorded time does not advance when only
   deletions are exchanged, so this rule errs towards keeping rows.
2. A deleted row is kept if anything exists at its path on disk. Without the row, Resilio would index that file as
   new and send it to the other devices. On installation B, 210 of 363,625 otherwise removable rows were in this
   state.
3. A deleted folder's row is kept while any row beneath it remains. Resilio cannot load an entry whose parent
   folder has no row: it logs `Failed to insert entry` at every start and drops the entry. On installation B this
   happened to four entries after their parent's row had been removed.
4. The tool states, every time, that the saving lasts only if every device that syncs the folder is cleaned before
   Resilio starts again on any of them. That case, every device cleaned with this tool, has not been tested.
5. Only peers recorded in the folder's peer list can be checked. A device that is not listed can still bring
   deleted files back.

## 7. The Archive and entries that cannot be loaded

**The Archive.** When another device changes or deletes a file, Resilio moves the previous version into the folder's
`.sync/Archive`. The table `deleted_files2` is its index: one row per archived file. At every start Resilio scans
each Archive with a maximum file age of 30 days, so it empties the Archive by age without help.

Two tests were made on installation B, in the test folder. Removing archived files alone was tolerated: no error,
and later versions were archived normally, but the index rows of the removed files stayed behind. Removing files
together with their rows, and the leftover rows with them, left the index matching the folder exactly, and
archiving continued to work. The tool therefore moves files and removes their rows together, and removes rows whose
file is no longer there. It was then run for real on both installations.

The Archive can be switched off per folder. Resilio then skips that folder's Archive at start (`trash is
disabled`), so whatever it already holds is never cleared. On installation A one such folder held 17 files from
19 months earlier and 2,353 index rows for files no longer there.

The tool separates two kinds of archived file by checking whether the original still exists in the synced folder,
allowing for the version number Resilio inserts when it keeps several versions (`report.1.txt` beside
`report.txt`): earlier versions of files that still exist, and the last copies of files that were deleted.

**Entries that cannot be loaded.** Resilio builds a tree of entries when it loads an index. An entry whose parent
folder has no row cannot be placed: Resilio logs `Failed to insert entry` and leaves it out, at every start. The
tool offers to remove such rows only when both conditions hold: the index shows no row for the parent folder, and
Resilio's own log names that entry as failed. After four such rows were removed on installation B, the next start
logged none.

## 8. Memory

On installation A, 200,000 small files were created and then deleted in an otherwise idle folder, and Resilio's
physical memory footprint was read at equal uptime after each restart.

| State | Footprint |
|---|---|
| Baseline | 988 MB |
| 200,000 deleted rows present | 1,098 MB |
| Those rows removed | 968 to 973 MB |

This gives roughly 550 to 650 bytes of memory per deleted row; a present row cost about the same. Memory fell back
while the corresponding `meta` rows were still in the database, so `meta` rows are not held in memory.

This is one measurement on one installation. On installation B, removing 363,625 deleted rows from a folder with no
peers produced no measurable change in settled memory. The figure the tool reports is therefore labelled an upper
estimate.

Memory also depends strongly on uptime. Both versions use considerably more while loading the index after a start
(1.4 to 2.1 GB on these installations) and settle between five and thirty-five minutes later (about 1.0 GB).
Readings are comparable only at similar uptime.

## 9. Differences between the two installations

| | A: macOS, 3.1.2 | B: Windows, 2.7.3 |
|---|---|---|
| Table layout | identical | identical |
| Relied-upon fields and their types | identical | identical |
| Text encoding of the databases | UTF-8 | UTF-16LE |
| Path separator inside the index | `/` | `\` |
| Folder paths in `sync.dat` | plain | extended form (`\\?\`) |
| Tag 36 | present | absent |
| Log timestamp | `YYYYMMDD hh:mm:ss` | `YYYY-MM-DD hh:mm:ss` |
| Leftover SQLite temporary files (`etilqs_*`) | none | present |
| Response to an ordinary close request | exits | hides in the notification area |

With one installation of each, differences cannot be attributed to the version or to the operating system.

Two consequences are worth recording. Text keys must be matched as stored bytes in the database's own encoding; an
early version that assumed UTF-8 failed on installation B, safely, before removing anything. And on Windows a
running Resilio's database of over 1 GB cannot be copied, which is one reason the tool never reads a running
installation.

## 10. Shutdown behaviour

A clean exit ends with Resilio saving `sync.dat`. The tool uses that as its primary evidence of a clean shutdown.

On Windows, Resilio ignores an ordinary close request. It does exit cleanly on the two messages Windows sends at
sign-out (`WM_QUERYENDSESSION`, then `WM_ENDSESSION`): the full shutdown sequence appears in its log, `sync.dat` is
saved and no write-ahead log is left. The tool uses this, never forced termination. The messages reach only windows
in the same desktop session, so over a remote shell the tool asks the person to exit Resilio instead.

Resilio 3.1.2 crashed on three of roughly twenty-five quit requests on installation A. Each time it was busy: once
still loading, 22 seconds after a start, and twice shortly after files in a synced folder had changed. Older crash
dumps show that it also crashes without the tool's involvement. In every case it restarted and loaded all folders
normally.

One of these crashes had a consequence beyond the crash itself. Resilio had saved `sync.dat`, so the shutdown
looked clean, but it had lost its index updates for files changed in the preceding minutes, and its per-device
change counter had gone backwards. After the restart it judged other devices' older copies of those files to be
newer and replaced three subsequent local edits with them. The replaced versions were recoverable from the folder
archive. Normal behaviour resumed once the counter passed its earlier value.

The tool's response:

- It waits until Resilio has been running for three minutes before asking it to quit.
- It waits until no index database has been modified for 60 seconds, for up to five minutes. This is a heuristic.
  Modification times were at one point observed not to change while Resilio was writing, so a quiet reading does
  not prove that Resilio is idle.
- A crash dump written at the time of the quit is treated as an unclean shutdown regardless of `sync.dat`. Database
  cleanup is then blocked for that run and the report warns about the risk described above.

The tool cannot prevent such a crash.

## 11. Verification

### Automated tests

Seventy-five tests: scanning, every cleanup, undo, freeing a backup, the per-folder checks, the format rules,
UTF-16 databases and the window version run against a generated installation, and stopping and starting run against
a simulated Resilio process. They do not touch a real installation. They exercise 84% of the code; the part least
covered is the handling of the real Resilio process, which is why that part is also listed under the real runs.

### Rehearsal

Before each database cleanup the tool copies that database, performs the same removal and its undo on the copy, and
compares the table before and after. A failure stops that folder's cleanup before the real database is opened for
writing. The rehearsal can be switched off, since the real removal has its own backup, verification and undo.

### Runs on real installations

| Step | A: macOS, 3.1.2 | B: Windows, 2.7.3 |
|---|---|---|
| Scan, from the window and the terminal | yes | yes |
| Loose files removed | yes | yes |
| Unused piece data removed | yes, 1.05 million rows; database 1.2 GB to 156 MB | yes, two small folders |
| Old deleted rows removed | test folder, and 20 rows of the large folder | yes, 363,625 rows; database 1.0 GB to 296 MB |
| Entries Resilio cannot load removed | no such entries | yes, four |
| Archive emptied, with its index rows | yes, 17 files and 2,368 rows | yes, test folder |
| Undo of a loose-file cleanup | yes | yes |
| Undo of a database cleanup | yes | yes, 363,625 rows; row count and integrity confirmed |
| Backup freed | yes | yes |
| Safety check, including the small real test | passed | passed |
| Tool quits and restarts Resilio | yes | yes |

After every run Resilio started, remained running, wrote no crash dump apart from the cases in section 10, and
completed a state synchronisation with its peers.

An independent check was made of the largest removal. None of the 1.05 million `meta` hashes removed on
installation A appears in any 20-byte field of any entry of the index as it stood afterwards.

### Defects found by these runs

| Defect | Found by | Outcome |
|---|---|---|
| Text keys assumed to be UTF-8 | First database cleanup on installation B | Stopped before removing anything. Keys are now matched as stored bytes. |
| Symbolic links' reference to piece data not recognised | Investigating why a check failed on installation B | The check had already blocked the affected folder. Every 20-byte field now counts as a reference. |
| Deleted rows removed although a file existed at the path | Looking for returned files on installation B | Affected one folder with no peers. Such rows are now kept. |
| A deleted folder's row removed while entries inside it remained | Reading Resilio's log after a later test on installation B | Four entries in one folder with no peers could no longer be loaded. Such rows are now kept. |
| Crash on quit reported as a clean shutdown | Local edits being replaced on installation A | A crash dump at the quit now marks the shutdown unclean. |

## 12. Open questions

- Removing old deleted rows on every device that syncs a folder, followed by the rows staying removed.
- Why Resilio 2.7.3 holds no piece data for many present files in large folders. A search of every other file in
  the storage folder for a sample of the missing hashes found none, so the data is absent, not stored elsewhere.
- Removing unloadable entries on Resilio 3.1.2.
- Whether Resilio uses archived copies for anything besides restoring files, for example to avoid a download.
- Whether the differences in section 9 follow the version or the operating system.
- The memory cost of a deleted row on installations other than A.
- Any Resilio version other than 2.7.3 and 3.1.2, and any Linux installation.
- A reliable way to tell that Resilio is idle.
