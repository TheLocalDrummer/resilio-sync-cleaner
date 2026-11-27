<p align="center"><img src="assets/logo.png" width="128" alt="Resilio Sync Cleaner logo"></p>

# Resilio Sync Cleaner

Finds and removes what Resilio Sync never cleans up on its own: leftover files in its storage folder, piece data
for file versions that no longer exist, rows for files deleted long ago, and entries it can no longer load. It can
also empty a folder's Archive (earlier versions, and copies of deleted files) sooner than Resilio does. It shows
you a report first, backs up everything it removes, checks each removal, and can undo it.

An independent tool, not affiliated with or endorsed by Resilio, Inc.

![The review screen: what was found, with a tick box for each cleanup](docs/images/review.jpg)

## What it removes

| Cleanup | What | You confirm by | Notes |
|---|---|---|---|
| Loose files | Upgrade backups (`sync-v*.backup`), old zipped logs, crash dumps, leftover partial downloads, leftover temporary database files (`etilqs_*`, seen on Windows) | yes or no per category | Files Resilio no longer opens. Frees disk only. |
| Unused piece data | Piece data that no file row refers to | typing the folder's name | Old versions of changed files. Frees disk only. Other devices are not affected. |
| Old deleted-file rows | Rows for files deleted more than 180 days ago | typing the folder's name | Frees disk, and up to about 600 bytes of memory per row. That memory figure was measured once, on a Mac; a cleanup on Windows showed no measurable change. **Only lasts if every device is cleaned; see below.** |
| Entries Resilio cannot load | Entries whose parent folder is missing from the index, and which Resilio's own log reports as failing to load | typing the folder's name | Stops an error Resilio logs for each of them at every start. Frees almost nothing. |
| Archive: earlier versions | Previous versions Resilio kept when another device changed a file you still have, older than 14 days | typing the folder's name | The current files are not touched. Once the backup is freed, those older versions cannot be recovered. |
| Archive: deleted files | The last copies Resilio kept of files another device deleted, older than 14 days | typing the folder's name | Makes those deletions permanent once the backup is freed. |

Resilio clears a folder's Archive by itself after 30 days, unless the Archive is switched off for that folder, in
which case what is already there stays until something removes it.

The tool works on one device at a time and never contacts other devices.

## Why this exists

*My story, as I told it. The wording is an AI's, not mine.*

I'm the kind of person who uses Resilio Sync for everything: GitHub repos, datasets, Claude sessions. Over the
years that meant some very large files and millions of tiny ones, many of which only existed for a moment.

At some point my MacBook and my PC both felt like they were choking on memory, and I found that Resilio Sync was
using around 6 to 8 GB of RAM after years of this. I used Claude to look into how Resilio stores its data, and it
turned out the database was badly bloated. Once it was cleaned up, Resilio settled at about 1 GB.

That is what made me want a proper maintenance tool for Resilio Sync. How much you get back depends on your setup;
the [technical notes](docs/technical-notes.md) have what was measured while building it. I hope it finds its users!

## Get it

**Download.** Each [release](../../releases) has ready-to-run programs for Windows, macOS (Apple Silicon and
Intel) and Linux that need nothing else installed. Each download holds the window, **Resilio Sync Cleaner**, and
the same tool for a terminal, **resilio-clean**. They are not signed, so Windows and macOS warn before opening them
the first time; the release page says how to get past that. Unpack them anywhere outside the folders Resilio
syncs.

**Or run it from source.** There is nothing to compile and nothing to install besides Python 3.8 or newer with
Tkinter (included in the python.org and Windows installers; on Linux install `python3-tk`). Download the source and
unpack it anywhere that is not inside a folder Resilio syncs. Then:

| | |
|---|---|
| Windows | Double-click `Resilio Sync Cleaner.pyw` |
| macOS | Run `python3 make_app.py` once, then double-click `Resilio Sync Cleaner.app` |
| Any system, window | `python3 resilio_clean_gui.py` |
| Any system, terminal | `python3 resilio_clean.py run` |

The window and the terminal do the same thing; the window is a front end to the same code.

## Using it

![The first screen: the folders to scan and the Scan button](docs/images/start.jpg)

1. **Scan.** Resilio is asked to quit, because its data cannot be read safely while it runs. The storage folder and
   each folder's index are read, and a report is shown. Nothing has been changed at this point. A scan can be
   cancelled.
2. **Tick what you want cleaned.** Start with the loose files: they are the safest, and usually the biggest. The
   database and Archive cleanups are folded away below them until you open them.
3. **Clean.** Whatever you chose is backed up, removed and verified. If verification fails, it is put back.
4. Resilio is started again.

Reports and backups go to a folder outside anything Resilio syncs. That folder, the age limits and the safety check
are under **Advanced options…** on the first screen; the defaults suit most setups. The scan tells you if your
Resilio stores its index in a form the tool has not seen, and offers the safety check on the spot. See
[Check a setup first](#check-a-setup-first).

![The finished screen: what was removed and the size of the storage folder before and after](docs/images/finished.jpg)

On Windows, Resilio sits in the notification area and ignores an ordinary close request. The tool asks it to shut
down the way Windows does at sign-out, which it obeys and which saves its state. If that does not work (over a
remote shell, for instance), it asks you to exit Resilio yourself and carries on once it has closed.

Every run gets its own folder under `resilio-clean` in your home folder. It holds the report, and, when something
was removed, a backup of it and the lists of what was removed. A backup is made only when something is removed.

## Safeguards

This tool edits the databases of a program that syncs your files, so it is built to refuse rather than guess.

Before anything is read:

- **Resilio is never read while it runs.** It is asked to quit normally and is never force-killed.
- **It waits for Resilio to be idle**: three minutes after a start, and until Resilio has gone 60 seconds without
  writing to its index. Resilio 3.1.2 has crashed when quit while busy, and after one such crash it forgot the last
  few minutes of file changes and overwrote newer edits with another device's copy.
- **A bad shutdown blocks database cleanup.** If Resilio did not save its state, or wrote a crash dump while
  quitting, only file cleanup is offered for that run.

Before anything is offered:

- **The scan changes nothing.** A report is shown first; every removal needs an explicit yes, and database
  cleanups need the folder's name typed out.
- **Each folder is checked separately**: database layout, integrity, that every entry can be decoded, and that
  the link between entries and piece data reads the way the tool expects. A failed check holds that folder back.
- **The index format must be one the cleanup was proven on.** If it is not, the report says exactly what differs.
- **A deleted-file row is kept** if it is newer than the cutoff, if any device may not have synced since the
  deletion, if something exists at that path on disk, or if it is a folder with any entry still inside it.
- **Piece data is kept** if any field of any live or kept entry refers to it.
- **Unfinished writes block database cleanup** for that folder (they appear after a crash or a forced stop).
- **Free space is checked** before a backup or a database rebuild.

While removing:

- **Each database cleanup is rehearsed first.** The removal and its undo are done on a throwaway copy of the
  database and compared. If anything looks wrong, the real database is not touched. This can be switched off.
- **Everything removed is backed up first**, and the backup is committed before the removal starts.
- **Removal is one transaction** that is rolled back if the number of rows is not exactly what the scan saw.
- **Every removal is verified** (integrity, exact row count, unchanged database settings) and put back
  automatically if verification fails.
- **Backups cannot go inside a synced folder.**

Afterwards:

- **Undo** puts back everything a run removed and never overwrites anything.
- **Nothing is deleted for good** until you free a run's backup yourself.
- **The tool checks that Resilio stays up** after restarting it.
- **It can look for deleted files that came back**, and it never deletes them itself.

What it never does: touch your synced files, edit the ignore list, contact other devices, or read or print folder
keys and license data. A folder's Archive is touched only if you ask for it to be emptied.

How Resilio Sync stores its index, the reasoning behind each safeguard and how the tool was verified are set out in
the [technical notes](docs/technical-notes.md).

## Removing old deleted-file rows only lasts if every device is cleaned

Deleted-file rows are part of what Resilio syncs. If you clean one device and start Resilio while another device
still has those rows, that device sends them back, and that part of the saving is lost. Nothing breaks; the rows
simply return.

To keep the saving:

1. Quit Resilio Sync on every device that syncs the folder.
2. Run this tool on each device and choose old deleted-file rows.
3. Start Resilio Sync again only when all of them are done.

After that cleanup the tool names the other devices and asks whether to start Resilio now or leave it stopped
while you do the rest. A folder that syncs with no other device has no such limit.

The tool keeps any row that another device may not have seen deleted yet (it compares the deletion time with each
device's last completed sync). Removing such a row would bring the deleted file back. Only devices recorded in the
folder's peer list can be checked; a device that is not listed can still bring deleted files back.

What has not been shown yet is every device being cleaned of old deleted-file rows with this tool and the rows
staying gone.

## Check a setup first

![The check result: a short list of what was tried and what to do next](docs/images/check.jpg)

In the window: **Advanced options…** on the first screen, then **Run the safety check…**. In the terminal:

```bash
python3 resilio_clean.py check
```

It stops Resilio, scans as usual, then copies each folder's index databases and tries both database cleanups
and their undo on the copies. Resilio's own data is only read. The summary says, per folder, whether the index
could be read and whether removal and undo worked, and it is saved as `check.txt` without folder names or paths,
so it can be shared. It needs free space for a copy of the largest folder's databases.

What the copies cannot show is whether Resilio itself is happy with a cleaned index. For that there is a small
real test:

```bash
python3 resilio_clean.py check --write-test
```

After the trial on copies passes, it removes 20 old deleted-file rows from the smallest suitable folder for real,
starts Resilio, lets it run for three minutes, stops it again, and checks that it shut down cleanly, wrote no crash
dump and left the index intact. If anything is wrong the rows are put back. On a folder that syncs with other
devices those 20 rows are simply sent back, which is harmless.

The tool does not go by Resilio's version number. It looks at the format of each folder's index and offers a
database cleanup only where that format matches one the cleanup has been run on for real. When it does not match,
the report lists what differs, for example "the table of piece data is laid out differently from every index this
tool has cleaned". For old deleted-file rows, passing the small real test proves the format on that machine, and
the cleanup is offered there from then on (recorded in `proven-here.json` next to the run folders). In the window
the review screen offers that test right where the cleanup is shown as not offered.

## After a cleanup

**Undo.** In the window: **Past cleanups…** on the first screen, select the run, **Undo…**. In the terminal:

```bash
python3 resilio_clean.py restore ~/resilio-clean/resilio-clean-YYYYMMDD-HHMMSS
```

This puts back everything that run removed: files to their original places, rows into the databases. It never
overwrites.

**Free the space.** Until you do this, the removed data still takes up disk space, just in a different place.

```bash
python3 resilio_clean.py purge ~/resilio-clean/resilio-clean-YYYYMMDD-HHMMSS
```

**Did deleted files come back?** If old deleted-file rows were removed and another device never heard about those
deletions, it can send the files back. In the window: **Past cleanups…**, select the run, **Did deleted files come
back?** In the terminal, `report` on the run's folder ends with the same answer. It only looks in the synced folder
and never deletes anything, so it can run while Resilio is running.

**Compare disk and memory.** Memory cannot be compared straight away, because Resilio uses extra memory while it
loads its index after a start. Once it has run for 30 minutes, this shows then and now side by side:

```bash
python3 resilio_clean.py report ~/resilio-clean/resilio-clean-YYYYMMDD-HHMMSS
```

## Stopping the buildup

The scan report shows, per synced folder, where the deleted-file rows come from: well-known churning folder names
(`node_modules`, `.git`, build and cache folders) and the specific subfolders that hold most of the rows. Under that
it lists candidate lines for the folder's `.sync/IgnoreList`. Adding a line stops Resilio tracking that folder, which
also means it is no longer synced, so pick only what you do not need on your other devices, and add the same lines
on every device. The tool never edits that file.

The report explains more than what can be cleaned: what fills Resilio's storage folder, its memory use over recent
runs (from its own log), crash dumps, and for each folder what the index is made of, where the tracked entries are,
how many deletions it still remembers per month, and how other devices are keeping up.

## Commands and options

With the downloaded program, type `resilio-clean` where the examples in this README say `python3 resilio_clean.py`.

| Command | What it does |
|---|---|
| `run` | Stop Resilio, scan, report, ask what to clean, clean, restart |
| `check` | Scan, then try both database cleanups and their undo on private copies |
| `report RUN_FOLDER` | Print a past run's report, then compare disk and memory with now and look for returned files |
| `restore RUN_FOLDER` | Put back everything that run removed |
| `purge RUN_FOLDER` | Delete that run's backup for good |
| `gui` | Open the window |
| `--version` | Print the version |

Options for `run`:

| Option | Effect |
|---|---|
| `--report-only` | Scan and report, then restart Resilio without asking anything. Keeps the per-item lists |
| `--folder PATH` | Only this synced folder (repeatable) |
| `--deleted-older-than DAYS` | Age cutoff for old deleted-file rows (default 180) |
| `--archive-older-than DAYS` | Age cutoff for what is offered from the Archive (default 14) |
| `--no-rehearsal` | Skip the rehearsal on a copy that comes before each database cleanup |
| `--backup-root DIR` | Where run folders go (default `resilio-clean` in your home folder). Must not be inside a synced folder |
| `--no-backup` | Loose files are deleted permanently. No database or Archive cleanup is offered |
| `--no-restart` | Leave Resilio stopped afterwards |
| `--keep-lists` | Keep the per-item lists even when nothing was removed. They are large: about 166 MB for 1.2 million rows |
| `--allow-untested` | Offer the database cleanups even where the index format is not one they were proven on |
| `--storage DIR` | Resilio's storage folder, if it is not in the usual place |
| `--skip-integrity` | Skip the integrity check of each database during the scan |
| `--skip-disk-check` | Do not count tracked entries whose file is missing on disk. This only affects a figure in the report |

Options for `check`:

| Option | Effect |
|---|---|
| `--write-test` | After the trial on copies, also run the small real test described above |
| `--folder PATH` | Only this synced folder (repeatable) |
| `--backup-root DIR` | Where the check's folder goes |
| `--no-restart` | Leave Resilio stopped afterwards |
| `--storage DIR` | Resilio's storage folder, if it is not in the usual place |

`restore` also takes `--no-restart`.

## Tested on

| System | Resilio Sync | What has been run for real |
|---|---|---|
| macOS 26.2 (Apple Silicon) | 3.1.2 | Scan (window and terminal), the three main cleanups, the Archive, undo, freeing a backup, the check with its small real test, the tool quitting and restarting Resilio |
| Windows 11 | 2.7.3 | Scan (window and terminal), the three main cleanups, the Archive, unloadable entries, undo, freeing a backup, the check with its small real test, the tool quitting and restarting Resilio |

Two things differ between the rows. On Windows, unused piece data was removed only from two small folders. On the
Mac, old deleted-file rows were removed only from a test folder and by the small real test, never in bulk from a
real folder. Linux is written but untested.

The two setups store their index the same way, with two differences: Windows stores text as UTF-16 where the Mac
uses UTF-8, and Resilio 3.1.2 adds one field to each entry that 2.7.3 does not have.

## Things to know

- Run it when you have not just been changing files in a synced folder. Resilio 3.1.2 sometimes crashes when asked
  to quit while busy. The tool waits for it to be idle and notices a crash, but it cannot prevent one.
- The memory figure for deleted-file rows is an upper estimate from one measurement on a Mac.
- Removing entries Resilio cannot load has been run for real on Windows with Resilio 2.7.3 only.

## Reporting a problem

Open an issue and attach the `check.txt` that the safety check saves. It was written to be shared: it contains no
folder names, paths or keys. Please do not attach `report.txt`, `sync.dat` or anything from Resilio's storage
folder: those do contain your folder paths, and `sync.dat` contains your folder keys.

## For developers

- [docs/technical-notes.md](docs/technical-notes.md): the index format and the evidence behind the tool's rules.
- `resilio_clean.py` is the tool; `resilio_clean_gui.py` is the window, a front end to it.
- `dev/dump_index.py`: prints the decoded entries of an index database, read-only.
- `dev/screenshots.py`: captures the window's screens on a generated installation (macOS).
- `dev/make_icons.py`: rebuilds the icon files in `assets/` from `assets/logo.svg` (macOS).

```bash
python3 -m unittest discover -s tests
```

75 tests: a generated Resilio installation for the cleanups, the window driven end to end, and a simulated
Resilio process for stopping and starting. They do not touch a real installation. The window tests are skipped
where Tkinter or a display is missing.

## Changes

See [CHANGELOG.md](CHANGELOG.md).

## License

Apache License 2.0; see [LICENSE](LICENSE). If you pass this tool on, changed or not, keep the [NOTICE](NOTICE)
file with it: that is how the credit travels.
