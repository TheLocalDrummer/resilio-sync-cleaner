# Changelog

## 0.2.0

### Added

- The progress screen counts the work as it happens, next to the clock: files checked, database records read,
  files moved, records removed and data copied. During a long single step, such as waiting for Resilio to close
  or compacting a database, it names the step. Rehearsals on a copy are not counted as removals.

### Changed

- Cancelling a scan takes effect at the next file or record instead of at the next folder.
- Copies of a database made for reading, rehearsing or checking are counted as they are written.

## 0.1.1

### Fixed

- On Windows, the scan stopped with "path is on mount '\\\\.\\NUL'" when a folder's Archive held a file named like a
  device (NUL, CON, COM1 and similar). Such files are now read correctly, counted in the report, and never offered
  for removal.

## 0.1.0

First release.

### What it does

- Scans Resilio Sync's storage folder and each synced folder's index, read-only, and reports what could be cleaned
  before anything is offered.
- Three cleanups, each confirmed separately:
  - **Loose files**: upgrade backups, old zipped logs, crash dumps, leftover partial downloads, leftover temporary
    database files.
  - **Unused piece data**: piece data that no entry in the index refers to.
  - **Old deleted-file rows**: rows for files deleted more than 180 days ago that every known device has synced past.
- Two smaller cleanups:
  - **Entries Resilio cannot load**: entries whose parent folder is missing from the index and which Resilio's own
    log reports as failing to load.
  - **The Archive**, as two separate choices: earlier versions of files you still have, and the last copies of
    files that were deleted. Resilio clears both after 30 days; this does it sooner.
- Each database cleanup is rehearsed on a throwaway copy first. This can be switched off.
- Everything removed is backed up first, verified afterwards, and put back automatically if verification fails.
- `restore` undoes a run. `purge` frees a run's backup.
- `check` tries both database cleanups and their undo on private copies of the index. `check --write-test` then
  removes 20 old deleted-file rows for real, runs Resilio on the result, and puts them back if anything is wrong.
- A window version with the same steps, tooltips throughout, dark and light mode. Where a cleanup is not yet
  proven for an index format, the window offers the small real test on the spot.
- Ready-to-run programs for Windows, macOS and Linux with each release, as well as the Python source.
- Technical notes on Resilio Sync's index format and on how the tool was verified, in `docs/`.

### What the report explains

- What fills the storage folder, Resilio's memory use over its recent runs, crash dumps.
- Per folder: what the index is made of, where the tracked entries are, deletions still remembered per month,
  how other devices are keeping up.
- Which folders the deleted-file rows come from, with candidate lines for the folder's ignore list.
- Whether the folder's index is in a format each database cleanup was proven on, and if not, what differs.

### Safeguards

- Resilio is never read while running and never force-killed. The tool waits until it has been up for three
  minutes and has stopped writing to its index before asking it to quit.
- A bad shutdown, or a crash dump written at the quit, blocks database cleanup for that run.
- A database cleanup is offered for a folder only when its index format matches one the cleanup was run on for
  real, or one that passed the small real test on that machine.
- A deleted-file row is kept if it is recent, if any device may not have synced since, if something exists at
  its path on disk, or if it is a folder with any entry still inside it.
- Piece data is kept if any field of any live or kept entry refers to it.
- Unfinished writes left by Resilio block database cleanup for that folder, and block undo into that database.
- Backups cannot be placed inside a synced folder.

### Run for real on

| System | Resilio Sync | Index text encoding |
|---|---|---|
| macOS | 3.1.2 | UTF-8 |
| Windows 11 | 2.7.3 | UTF-16 |

Linux support is written but has not been run.

### Known limits

- Removing old deleted-file rows only lasts if every device that syncs the folder is cleaned before Resilio starts
  again on any of them. Otherwise the other devices send the rows back. Nothing breaks; the saving is lost.
- The memory figure shown for deleted-file rows is an upper estimate from one measurement.
- Resilio 3.1.2 can crash when asked to quit while busy. The tool waits for it to be idle and detects a crash, but
  cannot prevent one.
- The ready-to-run programs attached to a release are not signed, so Windows and macOS warn before opening them.
  Running from source needs Python 3.8 or newer with Tkinter.
