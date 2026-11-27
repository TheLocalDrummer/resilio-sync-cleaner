#!/usr/bin/env python3
"""Window version of resilio-clean. A front end only: all the work is done by resilio_clean.Session.

Run:  python3 resilio_clean_gui.py      (or: python3 resilio_clean.py gui)
"""
import collections
import contextlib
import json
import os
import queue
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox, simpledialog, ttk

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import resilio_clean as rc  # noqa: E402

STEPS = ["Scan", "Review", "Clean", "Done"]
DARK = dict(bg="#1c1d20", card="#26282c", border="#3a3d43", text="#ececee", muted="#9da1a8", accent="#4c8dff",
            accent_hi="#6aa1ff", on_accent="#ffffff", warn="#f0b354", danger="#ff7a7a", ok="#5fd38d",
            field="#17181b", button="#34373d", button_hi="#40444b", dim="#6c7078", tip="#3a3d44")
LIGHT = dict(bg="#f3f4f6", card="#ffffff", border="#d9dce2", text="#1d1f23", muted="#666b74", accent="#2563eb",
             accent_hi="#3b76f0", on_accent="#ffffff", warn="#a75a00", danger="#c62828", ok="#1b8a4b",
             field="#ffffff", button="#e6e8ec", button_hi="#d9dce2", dim="#a0a4ab", tip="#fffbe6")


TIPS = {
    "folder": "One of your synced folders. Your files in it are never touched. Only Resilio's own records about "
              "them are looked at.",
    "reports": "Each scan saves a short report here. If you clean something, a copy of what was removed is kept "
               "here too, so you can undo it. Pick a place outside your synced folders.",
    "days": "Resilio remembers every file you ever deleted. Only records older than this many days are offered "
            "for removal. Newer ones are kept in case another device has not heard about the deletion yet.",
    "scan": "Resilio has to be closed while its data is read, so this quits it first. Nothing is removed by "
            "scanning. Resilio opens again when you finish.",
    "check": "For a Resilio version or a computer this tool has not been used on. It reads everything, then tries "
             "both database cleanups, and undoing them, on private copies. Resilio's own data is not changed, "
             "unless you also choose the small real test it offers.",
    "now": "What Resilio uses at this moment. Compare it with the Storage then and Memory then columns of a run to "
           "see what that cleanup changed.",
    "came_back": "For a run that removed old deleted-file records. If another device never heard that those files "
                 "were deleted, it can send them back. This looks in your folder for any that have returned. "
                 "It only reads; it deletes nothing.",
    "advanced": "Where reports are saved, how old something must be before it is offered, the rehearsal, and the "
                "safety check. The defaults are fine for most people.",
    "cancel": "Stops the scan. A scan only reads, so nothing has been changed. Resilio is opened again.",
    "check_details": "The full technical summary of the check, as saved in check.txt.",
    "details": "The tool's own step-by-step log of this run, for when you want to see exactly what it did.",
    "runs": "See past cleanups. You can undo one, or delete its backup, which is what actually frees the disk space.",
    "storage": "Where Resilio keeps its own data: its databases, logs and settings. This is separate from your "
               "synced files.",
    "tile_storage": "How much disk space Resilio's own data takes up right now. Your synced files are not counted.",
    "tile_avail": "Everything this scan found that could be removed, added up.",
    "tile_ticked": "How much the items you have ticked add up to. This is what 'Clean ticked items' would remove.",
    "tile_memory": "Resilio keeps a record of every deleted file in memory while it runs. This is an upper "
                   "estimate of how much memory those records use, from one measurement on a Mac. On another "
                   "setup the real figure can be much lower.",
    "upgrade_backups": "When Resilio updates itself it saves a copy of its old databases. It never uses that copy "
                       "again, and it is often the biggest thing here. Safe to remove.",
    "rotated_logs": "Resilio's older activity logs, zipped up. They only matter if you are investigating a past "
                    "problem. Safe to remove.",
    "crash_dumps": "Files Resilio wrote when it crashed. They are only useful to Resilio's developers. Safe to remove.",
    "sqlite_temp": "Temporary files Resilio's database engine created and never cleaned up. Only ones untouched "
                   "for over a day are listed. Safe to remove.",
    "partial_downloads": "Bits of downloads that never finished and have not changed for over a week. Safe to remove.",
    "unreferenced_db_sets": "Database files for folders Resilio no longer lists. Left unticked on purpose: only "
                            "remove them if you know you removed those folders from Resilio yourself.",
    "meta": "Every time a file changes, Resilio stores checksums for the new version and keeps the old ones "
            "forever. This removes the ones nothing uses any more. Your files are not touched, other devices are "
            "not affected, and it can be undone. It makes Resilio's database smaller.",
    "rows": "Resilio keeps a record of every file you have deleted, so it can tell your other devices. Old records "
            "use disk space and memory. This removes the old ones. Important: your other devices have the same "
            "records and will send them back unless you clean those devices too before reopening Resilio.",
    "unloadable": "Sometimes Resilio's list of a folder's contents includes something inside a subfolder it has no "
                  "record of. Resilio cannot place "
                  "such an entry, so it reports an error every time it starts and ignores the entry. This removes "
                  "those leftover records. Only entries Resilio's own log complains about are offered.",
    "archive_revisions": "The Archive is Resilio's recycle bin for this folder. These are previous versions of "
                         "files that another device changed, where the file itself still exists. Resilio clears "
                         "them after 30 days. Removing them sooner frees the space, but you can no longer go back "
                         "to those older versions.",
    "archive_deleted": "These are the last copies of files that another device deleted. Until they are removed you "
                       "can still get such a file back out of the Archive. Resilio clears them after 30 days.",
    "archive_days": "Resilio keeps previous versions of files that other devices changed, and the last copies of "
                    "files they deleted, and clears them after 30 days. Anything older than this many days can be "
                    "offered for removal sooner.",
    "rehearse": "Before each database cleanup the tool copies that database, does the removal and its undo on the "
                "copy, and compares. It takes from a few seconds to about a minute and needs room for the copy. "
                "Leave it on unless disk space is very tight.",
    "safety_test": "Proves the cleanup on this computer in a small way before you trust it with more. It takes about "
                   "ten minutes because Resilio has to run for a while on the result.",
    "blocked": "This kind of cleanup is not available this time. The reason is shown beside it.",
    "full_report": "Shows the complete technical report as text, with every number from the scan.",
    "lists": "Opens a folder of spreadsheet files that list every single item the scan found.",
    "nothing": "Leaves everything exactly as it was and opens Resilio again.",
    "clean": "Removes what is ticked, after asking you to confirm. For database cleanup you type the folder's "
             "name, so it cannot happen by accident.",
    "undo": "Puts back everything this cleanup removed. Resilio is closed briefly while that happens.",
    "open_run": "Opens the folder holding this run's report and backup.",
    "purge": "Deletes the selected run's backup for good. This is what frees the disk space. It cannot be undone, "
             "so do it once you are happy that Resilio is working normally.",
}


# The tool's own words for what it removes from a database, and what the window says instead
PLAIN = {"unused piece-data rows": "leftover records of old file versions",
         "deleted-file rows": "records of deleted files",
         "piece-data rows of deleted files": "leftover records belonging to those deleted files",
         "Archive index rows": "Archive records",
         "entries Resilio could not load": "records of entries Resilio could not load",
         "deleted-file rows (write test)": "records of deleted files (the small real test)"}


class _NoResilio:
    """Stands in for Resilio when the window runs on a storage folder that Resilio is not using (tests)."""
    def pids(self): return []
    def uptime(self, pid): return None
    def rss_bytes(self): return None


class Tooltip:
    """A small help bubble shown after the pointer rests on any of the given widgets."""

    DELAY, WRAP = 450, 380

    def __init__(self, app, widgets, text):
        self.app, self.text, self.widgets = app, text, list(widgets)
        self.win, self._show_id, self._hide_id = None, None, None
        self._pointer = None   # where the pointer last was over these widgets, in screen coordinates
        for w in self.widgets:
            w.bind("<Motion>", self._moved, add="+")
            w.bind("<Enter>", self._enter, add="+")
            w.bind("<Leave>", self._leave, add="+")
            w.bind("<ButtonPress>", self._leave, add="+")

    def _cancel(self, name):
        job = getattr(self, name)
        if job:
            try:
                self.app.root.after_cancel(job)
            except tk.TclError:
                pass
            setattr(self, name, None)

    def _moved(self, e):
        self._pointer = (e.x_root, e.y_root)

    def _enter(self, e=None):
        if e is not None:
            self._pointer = (e.x_root, e.y_root)
        self._cancel("_hide_id")
        if not self.win and not self._show_id:
            self._show_id = self.app.root.after(self.DELAY, self.show)

    def _leave(self, _e=None):
        self._cancel("_show_id")
        self._cancel("_hide_id")
        # moving between the parts of one row fires Leave then Enter; wait a moment before hiding
        self._hide_id = self.app.root.after(90, self.hide)

    def _place(self, at, width, height):
        """Where to put the bubble: just below the pointer, kept inside the tool's own window.

        The position comes from the pointer events themselves, or failing that from the widget. Asking Tk
        where the pointer is, and clamping to "the screen", put the bubble in the top-left corner of the
        display on Windows.
        """
        root, anchor = self.app.root, self.widgets[0]
        if at:
            x, y = at
        elif self._pointer:
            x, y = self._pointer[0] + 14, self._pointer[1] + 18
        else:
            x, y = anchor.winfo_rootx() + 20, anchor.winfo_rooty() + anchor.winfo_height() + 6
        left, top = root.winfo_rootx(), root.winfo_rooty()
        right, bottom = left + root.winfo_width(), top + root.winfo_height()
        x = max(left + 8, min(x, right - width - 8))
        if y + height > bottom - 8:      # no room below: go above the pointer
            y = y - height - 30
        return int(x), int(max(top + 8, y))

    def show(self, at=None):
        self._show_id = None
        if self.win:
            return
        c, root = self.app.c, self.app.root
        try:
            win = tk.Toplevel(root)
            win.withdraw()               # build and place it first, then show it, so it never appears elsewhere
            win.wm_overrideredirect(True)
            try:
                win.tk.call("::tk::unsupported::MacWindowStyle", "style", win._w, "help", "noActivates")
            except tk.TclError:
                pass
            frame = tk.Frame(win, bg=c["tip"], highlightthickness=1, highlightbackground=c["border"])
            frame.pack()
            tk.Label(frame, text=self.text, bg=c["tip"], fg=c["text"], font=self.app.f["small"], justify="left",
                     wraplength=self.app.px(self.WRAP), padx=12, pady=9).pack()
            win.update_idletasks()
            x, y = self._place(at, win.winfo_reqwidth(), win.winfo_reqheight())
            win.wm_geometry(f"+{x}+{y}")
            win.deiconify()
            win.attributes("-topmost", True)
            win.lift()
            self.win = win
        except tk.TclError:
            self.win = None

    def hide(self):
        self._hide_id = None
        if self.win:
            try:
                self.win.destroy()
            except tk.TclError:
                pass
            self.win = None


def is_dark(root):
    """Whether the system is set to a dark appearance. Light when it cannot be told."""
    try:
        if sys.platform == "darwin":
            return bool(int(root.tk.call("tk::unsupported::MacWindowStyle", "isdark", root)))
        if os.name == "nt":
            import winreg
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                 r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize")
            try:
                return winreg.QueryValueEx(key, "AppsUseLightTheme")[0] == 0
            finally:
                winreg.CloseKey(key)
        out = subprocess.run(["gsettings", "get", "org.gnome.desktop.interface", "color-scheme"],
                             capture_output=True, text=True, timeout=3).stdout
        return "dark" in out.lower()
    except Exception:  # noqa: BLE001  any failure just means the light palette
        return False


def dark_title_bar(root):
    """Windows draws the title bar light unless asked. Ask for a dark one to match the dark palette."""
    if os.name != "nt":
        return
    try:
        import ctypes
        root.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(root.winfo_id())
        value = ctypes.c_int(1)
        for attribute in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE on current and on older Windows 10 builds
            if ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attribute, ctypes.byref(value),
                                                          ctypes.sizeof(value)) == 0:
                break
    except Exception:  # noqa: BLE001  cosmetic only
        pass


def short_path(path, limit=64):
    home = os.path.expanduser("~")
    if os.name != "nt" and (path == home or path.startswith(home + os.sep)):
        path = "~" + path[len(home):]   # "~" means the home folder on macOS and Linux; Windows has no such habit
    if len(path) > limit:
        keep = (limit - 1) // 2
        path = path[:keep] + "…" + path[-keep:]
    return path


def default_reports_folder():
    """Where reports go unless changed, written the way this system writes paths."""
    if os.name == "nt":
        return os.path.normpath(os.path.join(os.path.expanduser("~"), "resilio-clean"))
    return "~/resilio-clean"


def open_path(path):
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["open", path])
        elif os.name == "nt":
            os.startfile(path)  # noqa: S606
        else:
            subprocess.Popen(["xdg-open", path])
    except OSError as e:
        messagebox.showerror("Resilio Sync Cleaner", f"Could not open {path}:\n{e}")


TICKER = (("files_checked", "file checked", "files checked"),
          ("records_read", "database record read", "database records read"),
          ("files_moved", "file moved", "files moved"),
          ("files_deleted", "file deleted", "files deleted"),
          ("records_removed", "record removed", "records removed"),
          ("db_steps", "database step", "database steps"))


def ticker_text(tally):
    """The live line on the progress screen: the long step under way, then every count that has started."""
    counts = dict(tally.counts)
    parts = [tally.doing[:1].upper() + tally.doing[1:] + "…"] if tally.doing else []
    for kind, one, many in TICKER:
        if counts[kind]:
            parts.append(f"{counts[kind]:,} {one if counts[kind] == 1 else many}")
    if counts["bytes_copied"]:
        parts.append(f"{rc.human(counts['bytes_copied'])} copied")
    return "  ·  ".join(parts)


class QueueWriter:
    """Stands in for stdout while a worker runs, so everything the core prints lands in the log pane."""

    def __init__(self, q, checkpoint=None):
        self.q = q
        self.checkpoint = checkpoint   # called on every line the worker prints; may raise to stop the worker

    def write(self, text):
        if text:
            self.q.put(("log", text))
            if self.checkpoint:
                self.checkpoint()

    def flush(self):
        pass


class CheckBox(tk.Canvas):
    """A drawn tick box bound to a BooleanVar, so it looks the same on every platform and theme."""

    SIZE = 20

    def __init__(self, parent, var, colors, bg, enabled=True, scale=1.0):
        self.k = scale
        size = int(round(self.SIZE * scale))
        super().__init__(parent, width=size, height=size, bg=bg, highlightthickness=0, bd=0)
        self.var, self.c, self.enabled = var, colors, enabled
        self._trace = var.trace_add("write", lambda *_: self.redraw())
        self.bind("<Destroy>", lambda _e: self._untrace())
        self.redraw()

    def _untrace(self):
        try:
            self.var.trace_remove("write", self._trace)
        except tk.TclError:
            pass

    def redraw(self):
        try:
            self.delete("all")
        except tk.TclError:
            return
        c, k = self.c, self.k
        s = self.SIZE * k
        line = max(2, int(round(2 * k)))
        if not self.enabled:
            self.create_rectangle(2 * k, 2 * k, s - 2 * k, s - 2 * k, outline=c["border"], width=1)
            self.create_line(6 * k, s / 2, s - 6 * k, s / 2, fill=c["dim"], width=line)
        elif self.var.get():
            self.create_rectangle(2 * k, 2 * k, s - 2 * k, s - 2 * k, outline=c["accent"], fill=c["accent"], width=1)
            self.create_line(5 * k, 10 * k, 9 * k, 14 * k, 15 * k, 6 * k, fill=c["on_accent"], width=line,
                             capstyle="round", joinstyle="round")
        else:
            self.create_rectangle(2 * k, 2 * k, s - 2 * k, s - 2 * k, outline=c["muted"], width=1)


class App:
    def __init__(self, root, **option_overrides):
        self.root = root
        self.overrides = option_overrides
        self.q = queue.Queue()
        self.session = None
        self.busy = False
        self.screen = None
        self.rows = {}        # row id -> {"kind", "ref", "ok", "checked", "var", "bytes"}
        self.last_error = None
        self.log = None
        self.tips = []        # Tooltip objects of the screen being shown
        self.c = DARK if is_dark(root) else LIGHT
        # 1.0 on a 100% display. Above that on a scaled Windows display, where pixel sizes must grow with the text.
        try:
            self.k = max(1.0, root.winfo_fpixels("1i") / 96.0) if os.name == "nt" else 1.0
        except tk.TclError:
            self.k = 1.0
        self._style()
        root.title("Resilio Sync Cleaner")
        try:   # the icon in the title bar, taskbar or Dock; the app works the same without it
            here = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
            self._icon = tk.PhotoImage(file=os.path.join(here, "assets", "icon-256.png"))
            root.iconphoto(True, self._icon)
        except (tk.TclError, OSError):
            pass
        try:   # the same mark beside the title on the first screen
            self.logo = tk.PhotoImage(file=os.path.join(here, "assets", "icon-64.png"))
        except (tk.TclError, OSError):
            self.logo = None
        w, h = self.px(1020), self.px(740)
        w, h = min(w, root.winfo_screenwidth() - 80), min(h, root.winfo_screenheight() - 120)
        root.geometry(f"{w}x{h}")
        root.minsize(min(self.px(900), w), min(self.px(620), h))
        root.configure(bg=self.c["bg"])
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        if self.c is DARK:
            dark_title_bar(root)
        self.body = tk.Frame(root, bg=self.c["bg"], padx=24, pady=18)
        self.body.pack(fill="both", expand=True)
        self._poll_id = self.root.after(100, self._poll)
        self._wheel_target = None  # (canvas, inner frame) of the scrolling area on the current screen
        self.cancel_requested = self.cancel_armed = self.cancelled = False
        rc.TALLY.checkpoint = self._cancel_point   # a cancelled scan stops at the next thing it counts
        self.cancel_btn = None
        root.bind_all("<MouseWheel>", self._on_wheel)
        root.bind_all("<Button-4>", lambda e: self._on_wheel(e, -1))  # Linux sends wheel turns as buttons 4 and 5
        root.bind_all("<Button-5>", lambda e: self._on_wheel(e, 1))
        self.show_start()

    # ------------------------------------------------------------ look

    def _style(self):
        c = self.c
        base = tkfont.nametofont("TkDefaultFont")
        fam, size = base.actual("family"), max(12, abs(int(base.actual("size"))))
        self.f = {"body": (fam, size), "small": (fam, size - 1), "bold": (fam, size, "bold"),
                  "h1": (fam, size + 9, "bold"), "h2": (fam, size + 2, "bold"), "num": (fam, size + 7, "bold")}
        st = ttk.Style(self.root)
        st.theme_use("clam")
        st.configure(".", background=c["bg"], foreground=c["text"], font=self.f["body"], bordercolor=c["border"],
                     lightcolor=c["border"], darkcolor=c["border"], troughcolor=c["card"], focuscolor=c["accent"])
        st.configure("TButton", background=c["button"], foreground=c["text"], padding=(16, 8), borderwidth=0,
                     relief="flat")
        st.map("TButton", background=[("active", c["button_hi"]), ("disabled", c["card"])],
               foreground=[("disabled", c["dim"])])
        st.configure("Primary.TButton", background=c["accent"], foreground=c["on_accent"], font=self.f["bold"])
        st.map("Primary.TButton", background=[("active", c["accent_hi"]), ("disabled", c["button"])],
               foreground=[("disabled", c["dim"])])
        st.configure("Link.TButton", background=c["bg"], foreground=c["accent"], padding=(4, 4))
        st.map("Link.TButton", background=[("active", c["bg"])], foreground=[("active", c["accent_hi"])])
        st.configure("TEntry", fieldbackground=c["field"], foreground=c["text"], insertcolor=c["text"], padding=6)
        st.configure("Horizontal.TProgressbar", background=c["accent"], troughcolor=c["card"], borderwidth=0,
                     lightcolor=c["accent"], darkcolor=c["accent"], thickness=6)
        st.configure("TScrollbar", background=c["button"], troughcolor=c["bg"], borderwidth=0, arrowcolor=c["muted"])
        st.layout("Vertical.TScrollbar", [("Vertical.Scrollbar.trough", {"sticky": "ns", "children": [
            ("Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})]})])
        st.configure("Vertical.TScrollbar", width=10)
        st.configure("Treeview", background=c["card"], fieldbackground=c["card"], foreground=c["text"],
                     rowheight=self.px(30), borderwidth=0)
        st.configure("Treeview.Heading", background=c["bg"], foreground=c["muted"], font=self.f["small"],
                     borderwidth=0, padding=(6, 6))
        st.map("Treeview", background=[("selected", c["accent"])], foreground=[("selected", c["on_accent"])])

    def px(self, n):
        """A pixel size from the design, adjusted for the display's scaling."""
        return int(round(n * self.k))

    def lab(self, parent, text="", kind="body", color=None, bg=None, wrap=0, **kw):
        font = {"muted": "small", "warn": "small", "danger": "small"}.get(kind, kind)
        fg = color or {"muted": self.c["muted"], "warn": self.c["warn"], "danger": self.c["danger"]}.get(
            kind, self.c["text"])
        return tk.Label(parent, text=text, font=self.f[font], fg=fg, bg=bg or parent.cget("bg"),
                        wraplength=self.px(wrap), justify="left", anchor="w", **kw)

    def tip(self, widgets, key_or_text):
        """Attach a help bubble to one widget or a list of widgets. Takes a TIPS key or literal text."""
        if not isinstance(widgets, (list, tuple)):
            widgets = [widgets]
        t = Tooltip(self, widgets, TIPS.get(key_or_text, key_or_text))
        self.tips.append(t)
        return t

    def info_mark(self, parent):
        """The small sign that says: rest the pointer here for an explanation."""
        return tk.Label(parent, text=" ⓘ", font=self.f["small"], fg=self.c["muted"], bg=parent.cget("bg"))

    def tipped_label(self, parent, text, key, kind="body"):
        """A label with an info mark; both show the tip."""
        box = tk.Frame(parent, bg=parent.cget("bg"))
        lab = self.lab(box, text, kind)
        lab.pack(side="left")
        mark = self.info_mark(box)
        mark.pack(side="left")
        self.tip([box, lab, mark], key)
        return box

    def card(self, parent, title=None, pad=16):
        outer = tk.Frame(parent, bg=self.c["card"], highlightthickness=1, highlightbackground=self.c["border"],
                         highlightcolor=self.c["border"])
        inner = tk.Frame(outer, bg=self.c["card"], padx=pad, pady=pad - 2)
        inner.pack(fill="both", expand=True)
        if title:
            self.lab(inner, title, "h2").pack(anchor="w", pady=(0, 8))
        return outer, inner

    def button(self, parent, text, command, kind="", tip=None):
        b = ttk.Button(parent, text=text, command=command, style=(kind + ".TButton") if kind else "TButton")
        if tip:
            self.tip(b, tip)
        return b

    def check_row(self, parent, var, title, subtitle="", right="", right_sub="", enabled=True, warn="",
                  inline="", tip=None):
        """A clickable row: tick box, title and note on the left, numbers on the right."""
        bg = parent.cget("bg")
        row = tk.Frame(parent, bg=bg, pady=7)
        box = CheckBox(row, var, self.c, bg, enabled, scale=self.k)
        box.pack(side="left", anchor="n", padx=(0, 12), pady=2)
        numbers = tk.Frame(row, bg=bg)
        numbers.pack(side="right", anchor="n", padx=(12, 0))
        if right:
            tk.Label(numbers, text=right, font=self.f["bold"], bg=bg, anchor="e",
                     fg=self.c["text"] if enabled else self.c["dim"]).pack(anchor="e")
        if right_sub:
            tk.Label(numbers, text=right_sub, font=self.f["small"], fg=self.c["muted"], bg=bg, anchor="e").pack(anchor="e")
        textcol = tk.Frame(row, bg=bg)
        textcol.pack(side="left", fill="x", expand=True)
        line = tk.Frame(textcol, bg=bg)
        line.pack(anchor="w", fill="x")
        self.lab(line, title, "bold", color=None if enabled else self.c["dim"]).pack(side="left")
        if tip:
            self.info_mark(line).pack(side="left")
        if inline:
            self.lab(line, "   " + inline, "muted").pack(side="left")
        if subtitle:
            self.lab(textcol, subtitle, "muted", wrap=640).pack(anchor="w")
        if warn:
            self.lab(textcol, warn, "warn", wrap=640).pack(anchor="w", pady=(2, 0))
        parts = ([row, box, textcol, numbers, line] + textcol.winfo_children() + numbers.winfo_children()
                 + line.winfo_children())
        if enabled:
            def flip(_e=None):
                var.set(not var.get())
            for w in parts:
                w.bind("<Button-1>", flip)
                w.configure(cursor="hand2")
        if tip:
            self.tip(parts, tip)
        return row

    def divider(self, parent, pady=0):
        tk.Frame(parent, bg=self.c["border"], height=1).pack(fill="x", pady=pady)

    def scrollable(self, parent):
        """A frame that scrolls vertically when its content is taller than the space it gets."""
        wrap = tk.Frame(parent, bg=self.c["bg"])
        canvas = tk.Canvas(wrap, bg=self.c["bg"], highlightthickness=0, bd=0)
        bar = ttk.Scrollbar(wrap, orient="vertical", command=canvas.yview)
        inner = tk.Frame(canvas, bg=self.c["bg"])
        win = canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.configure(yscrollcommand=bar.set)

        def fit(_e=None):
            canvas.configure(scrollregion=canvas.bbox("all"))
            if canvas.winfo_width() > 1:   # not before the canvas has its real size
                canvas.itemconfigure(win, width=canvas.winfo_width())
            need = inner.winfo_reqheight() > canvas.winfo_height() + 2
            if need and not bar.winfo_ismapped():
                bar.pack(side="right", fill="y")
            elif not need and bar.winfo_ismapped():
                bar.pack_forget()

        pending = {"id": None}

        def later(_e=None):
            """Fit once things have settled. Changing the canvas from inside its own resize event can leave the
            list undrawn."""
            if pending["id"] is None:
                pending["id"] = canvas.after_idle(run)

        def run():
            pending["id"] = None
            if canvas.winfo_exists():
                fit()

        inner.bind("<Configure>", later)
        canvas.bind("<Configure>", later)

        self._wheel_target = (canvas, inner)
        canvas.pack(side="left", fill="both", expand=True)
        return wrap, inner

    def _log_pane(self, parent, height=12):
        frame = tk.Frame(parent, bg=self.c["border"], padx=1, pady=1)
        text = tk.Text(frame, height=height, wrap="none", font="TkFixedFont", state="disabled", relief="flat",
                       bg=self.c["field"], fg=self.c["text"], insertbackground=self.c["text"], padx=10, pady=8,
                       highlightthickness=0, bd=0)
        sb = ttk.Scrollbar(frame, command=text.yview)
        text.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        text.pack(side="left", fill="both", expand=True)
        return frame, text

    def _append(self, text_widget, s):
        try:
            text_widget.configure(state="normal")
            text_widget.insert("end", s)
            text_widget.see("end")
            text_widget.configure(state="disabled")
        except tk.TclError:
            pass  # the pane was replaced while text was still arriving

    def _clear(self, screen, step=None, title=None, subtitle=None):
        self._wheel_target = None
        for t in self.tips:
            t._cancel("_show_id")
            t.hide()
        self.tips = []
        for w in self.body.winfo_children():
            w.destroy()
        self.screen = screen
        head = tk.Frame(self.body, bg=self.c["bg"])
        head.pack(fill="x", pady=(0, 14))
        steps = tk.Frame(head, bg=self.c["bg"])
        steps.pack(side="right", anchor="n", pady=8)
        if step is not None:
            for i, name in enumerate(STEPS):
                current = i == step
                tk.Label(steps, text=f"{i + 1}  {name}", bg=self.c["bg"],
                         font=self.f["bold"] if current else self.f["small"],
                         fg=self.c["accent"] if current else self.c["dim"] if i > step else self.c["muted"]
                         ).pack(side="left")
                if i < len(STEPS) - 1:
                    tk.Label(steps, text="  ›  ", bg=self.c["bg"], fg=self.c["dim"], font=self.f["small"]).pack(side="left")
        if screen == "start" and getattr(self, "logo", None) is not None:
            tk.Label(head, image=self.logo, bg=self.c["bg"], bd=0).pack(side="left", anchor="n", padx=(0, 16))
        words = tk.Frame(head, bg=self.c["bg"])
        words.pack(side="left", anchor="n")
        if title:
            self.lab(words, title, "h1").pack(anchor="w")
        if subtitle:
            self.lab(words, subtitle, "muted", wrap=520).pack(anchor="w", pady=(4, 0))
        self.footer = tk.Frame(self.body, bg=self.c["bg"])
        self.footer.pack(fill="x", side="bottom", pady=(14, 0))

    # ------------------------------------------------------------ plumbing

    def _work(self, fn, done):
        """Run fn in a thread with its output captured; call done(error) on the Tk thread afterwards."""
        self.busy = True

        def runner():
            err = None
            try:
                with contextlib.redirect_stdout(QueueWriter(self.q, self._cancel_point)):
                    fn()
            except rc.Abort as e:
                err = str(e)
            except Exception:  # noqa: BLE001  shown to the user in full
                err = traceback.format_exc()
            self.q.put(("done", (done, err)))

        threading.Thread(target=runner, daemon=True).start()

    def _cancel_point(self):
        """Runs in the worker each time it prints. Stops a scan the user cancelled; a scan only reads."""
        if self.cancel_requested and self.cancel_armed:
            self.cancel_requested = self.cancel_armed = False
            self.cancelled = True
            raise rc.Abort("cancelled")

    def request_cancel(self):
        self.cancel_requested = True
        try:
            self.cancel_btn.configure(text="Cancelling…")
            self.cancel_btn.state(["disabled"])
        except (tk.TclError, AttributeError):
            pass

    def _poll(self):
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "log" and self.log is not None:
                    self._append(self.log, payload)
                elif kind == "done":
                    self.busy = False
                    done, err = payload
                    self.last_error = err
                    done(err)
        except queue.Empty:
            pass
        self._poll_id = self.root.after(100, self._poll)

    def _on_wheel(self, event, step=None):
        """Scroll the current screen's scrolling area when the pointer is over it."""
        if not self._wheel_target:
            return
        canvas, inner = self._wheel_target
        try:
            w = self.root.winfo_containing(event.x_root, event.y_root)
            if w is None or w.winfo_class() in ("Text", "Treeview"):
                return  # those scroll themselves
            inside = False
            while w is not None:
                if w is canvas:
                    inside = True
                    break
                w = w.master
            if inside and inner.winfo_reqheight() > canvas.winfo_height():
                if step is None:
                    step = -1 if event.delta > 0 else 1
                canvas.yview_scroll(step, "units")
        except tk.TclError:
            pass

    def shutdown(self):
        """Stop polling and remove this app's widgets, leaving the Tk root usable (used by the tests)."""
        for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            self.root.unbind_all(seq)
        self.root.after_cancel(self._poll_id)
        rc.TALLY.checkpoint = None
        self.body.destroy()

    def _options(self):
        o = dict(self.overrides)
        o["backup_root"] = self.backup_var.get().strip() or default_reports_folder()
        o["tombstones_older_than"] = max(0, int(self.days_var.get() or 180))
        o["allow_untested"] = bool(self.untested_var.get())
        o["archive_older_than"] = max(0, int(self.archive_days_var.get() or rc.ARCHIVE_MIN_AGE_DAYS))
        o["no_rehearsal"] = not self.rehearse_var.get()
        chosen = [p for p, v in self.folder_vars.items() if v.get()]
        o["folder"] = chosen if len(chosen) != len(self.folder_vars) else None
        return rc.make_options(**o)

    # ------------------------------------------------------------ start screen

    def show_start(self):
        self._clear("start", 0, "Clean up Resilio Sync",
                    "Find what Resilio never tidies away. Nothing is removed until you have seen the report and "
                    "chosen what to clean.")
        self.session = None
        b = self.body
        try:
            storage = rc.find_storage(self.overrides.get("storage"))
            setup = rc.read_setup(storage)
        except rc.Abort as e:
            self.lab(b, str(e), "danger", wrap=900).pack(anchor="w")
            return

        wrap, b = self.scrollable(self.body)   # five folders and the options do not fit a small window
        wrap.pack(fill="both", expand=True)
        outer, box = self.card(b, "Folders to scan")
        outer.pack(fill="x", padx=(0, 4))
        self.folder_vars = {}
        folders = [f for f in setup["folders"] if f["share"] and not f["service"]]
        for i, f in enumerate(folders):
            var = tk.BooleanVar(value=True)
            self.folder_vars[f["path"]] = var
            peers = ", ".join(p["name"] for p in f["peers"])
            if i:
                self.divider(box)
            self.check_row(box, var, short_path(f["path"]), tip="folder",
                           inline=f"syncs with {peers}" if peers else "not shared with another device"
                           ).pack(fill="x")
        if not folders:
            self.lab(box, "Resilio has no folders set up.", "muted").pack(anchor="w")

        outer, box = self.card(b, "What happens when you press Scan")
        outer.pack(fill="x", pady=(14, 0), padx=(0, 4))
        for n, (name, text) in enumerate((
                ("Scan", "Resilio is closed and its data is read. Nothing is changed."),
                ("Review", "You see what can be cleaned and how much space it takes, and tick what you want."),
                ("Clean", "What you ticked is backed up, removed and checked. You can undo it afterwards.")), 1):
            line = tk.Frame(box, bg=self.c["card"])
            line.pack(fill="x", pady=2)
            self.lab(line, f"{n}  {name}", "bold", width=10).pack(side="left")
            self.lab(line, text, "muted").pack(side="left")
        self.lab(box, "Resilio is opened again when you finish.", "muted").pack(anchor="w", pady=(6, 0))

        # Everything a first-time user can leave alone lives behind one switch.
        self.advanced = tk.Frame(b, bg=self.c["bg"])
        self.advanced_btn = self.button(b, "", self.toggle_advanced, tip="advanced")
        self.advanced_btn.pack(anchor="w", pady=(12, 0))
        adv = self.advanced
        outer, box = self.card(adv, "Options")
        outer.pack(fill="x", pady=(10, 0), padx=(0, 4))
        form = tk.Frame(box, bg=self.c["card"])
        form.pack(fill="x")
        self.tipped_label(form, "Save reports to", "reports").grid(row=0, column=0, sticky="w", pady=4, padx=(0, 14))
        self.backup_var = tk.StringVar(value=self.overrides.get("backup_root", default_reports_folder()))
        ttk.Entry(form, textvariable=self.backup_var, font=self.f["body"]).grid(row=0, column=1, sticky="we")
        self.button(form, "Choose…", self._choose_backup).grid(row=0, column=2, padx=(8, 0))
        self.lab(form, "A backup is added there only when something is removed.", "muted"
                 ).grid(row=1, column=1, columnspan=2, sticky="w", pady=(4, 12))
        self.tipped_label(form, "Deleted-file records older than", "days").grid(row=2, column=0, sticky="w", pady=4, padx=(0, 14))
        days = tk.Frame(form, bg=self.c["card"])
        days.grid(row=2, column=1, sticky="w")
        self.days_var = tk.StringVar(value=str(self.overrides.get("tombstones_older_than", 180)))
        ttk.Entry(days, textvariable=self.days_var, width=6, font=self.f["body"]).pack(side="left")
        self.lab(days, "  days can be offered for removal", "muted").pack(side="left")
        self.tipped_label(form, "Archived copies older than", "archive_days"
                          ).grid(row=3, column=0, sticky="w", pady=4, padx=(0, 14))
        arch = tk.Frame(form, bg=self.c["card"])
        arch.grid(row=3, column=1, sticky="w")
        self.archive_days_var = tk.StringVar(value=str(self.overrides.get("archive_older_than", rc.ARCHIVE_MIN_AGE_DAYS)))
        ttk.Entry(arch, textvariable=self.archive_days_var, width=6, font=self.f["body"]).pack(side="left")
        self.lab(arch, "  days can be offered for removal", "muted").pack(side="left")
        form.columnconfigure(1, weight=1)
        self.untested_var = tk.BooleanVar(value=bool(self.overrides.get("allow_untested", False)))
        self.rehearse_var = tk.BooleanVar(value=not self.overrides.get("no_rehearsal", False))
        self.divider(box, pady=(14, 6))
        self.check_row(box, self.rehearse_var, "Rehearse each database cleanup on a copy first",
                       "The removal and its undo are tried on a throwaway copy of the database. If anything looks "
                       "wrong, the real one is not touched.", tip="rehearse").pack(fill="x")

        outer, box = self.card(adv, "Safety check")
        outer.pack(fill="x", pady=(14, 0), padx=(0, 4))
        self.lab(box, "Not sure this tool understands your version of Resilio? The safety check reads Resilio's data "
                      "and tries the database cleanups on private copies, without changing anything. The scan runs "
                      "the same checks and tells you if you need this.", "muted", wrap=880).pack(anchor="w")
        self.button(box, "Run the safety check…", self.start_check, tip="check").pack(anchor="w", pady=(10, 0))
        self.tipped_label(adv, f"Resilio's storage folder: {short_path(storage, 90)}", "storage", "muted"
                          ).pack(anchor="w", pady=(12, 0))
        self.hint = self.lab(b, "Rest the pointer on anything marked ⓘ for an explanation.", "muted")
        self.hint.pack(anchor="w", pady=(10, 0))
        self._show_advanced()
        past = len(self.list_runs())
        if past:   # nothing to undo or free until something has been cleaned
            self.button(self.footer, f"Past cleanups ({past})…", self.show_runs, tip="runs").pack(side="left")
        self.button(self.footer, "Scan", self.start_scan, "Primary", tip="scan").pack(side="right")

    def toggle_advanced(self):
        self.advanced_open = not getattr(self, "advanced_open", False)
        self._show_advanced()

    def _show_advanced(self):
        opened = getattr(self, "advanced_open", False)
        self.advanced_btn.configure(text="Hide advanced options" if opened else "Advanced options…")
        if opened:
            self.advanced.pack(fill="x", before=self.hint)
        else:
            self.advanced.pack_forget()

    def _choose_backup(self):
        d = filedialog.askdirectory(title="Where should reports (and backups of removed data) go?")
        if d:
            self.backup_var.set(d)

    # ------------------------------------------------------------ progress

    def show_progress(self, title, step=0, hint="", cancel=False):
        self._clear("progress", step, title)
        self.bar = ttk.Progressbar(self.body, mode="indeterminate")
        self.bar.pack(fill="x", pady=(0, 6))
        self.bar.start(12)
        started = time.time()
        line = tk.Frame(self.body, bg=self.c["bg"])
        line.pack(fill="x", pady=(0, 2 if hint else 10))
        clock = self.lab(line, "", "muted")
        clock.pack(side="left")
        self.ticker = self.lab(line, "", "small")     # what the tool has done so far, counted as it happens
        self.ticker.pack(side="right")
        if hint:
            self.lab(self.body, hint, "muted").pack(anchor="w", pady=(0, 10))
        rc.TALLY.reset()

        def tick():
            if not clock.winfo_exists() or self.screen != "progress":
                return
            sec = int(time.time() - started)
            clock.configure(text=f"{sec // 60}:{sec % 60:02d} so far")
            self.ticker.configure(text=ticker_text(rc.TALLY))
            self.root.after(200, tick)

        tick()
        self.cancel_requested = self.cancel_armed = self.cancelled = False
        self.cancel_btn = None
        if cancel:
            self.cancel_btn = self.button(self.footer, "Cancel", self.request_cancel, tip="cancel")
            self.cancel_btn.pack(side="right")
        frame, self.log = self._log_pane(self.body, height=24)
        frame.pack(fill="both", expand=True)

    def start_scan(self):
        if not any(v.get() for v in self.folder_vars.values()):
            messagebox.showinfo("Resilio Sync Cleaner", "Tick at least one folder to scan.")
            return
        try:
            opts = self._options()
            self.session = rc.Session(opts)
        except (rc.Abort, ValueError) as e:
            messagebox.showerror("Resilio Sync Cleaner", str(e))
            return
        self.show_progress("Closing Resilio and scanning…", 0, cancel=True,
                           hint="A scan takes from seconds to several minutes, depending on how many files you sync.")
        s = self.session

        def job():
            s.stop()
            self.cancel_armed = True    # from here on only reading happens, so stopping is harmless
            try:
                self.report_text = s.scan()
            finally:
                self.cancel_armed = False

        self._work(job, self._scan_done)

    def start_check(self):
        """The harmless compatibility check, optionally with the small real write test."""
        if not any(v.get() for v in self.folder_vars.values()):
            messagebox.showinfo("Resilio Sync Cleaner", "Tick at least one folder to check.")
            return
        real = messagebox.askyesnocancel(
            "Safety check",
            "The check quits Resilio, reads its data and tries both database cleanups on private copies. "
            "Resilio's own data is not changed.\n\n"
            "Also run the small real test? It removes 20 old deleted-file records for real, runs Resilio on the "
            "result for three minutes, and puts them back if anything is wrong.\n\n"
            "Yes: with the small real test.   No: copies only.")
        if real is None:
            return
        try:
            self.session = rc.Session(self._options())
        except (rc.Abort, ValueError) as e:
            messagebox.showerror("Resilio Sync Cleaner", str(e))
            return
        self.show_progress("Checking this setup…", 0)
        s = self.session
        self.check_text = None

        def job():
            try:
                self.check_text = rc.run_check(s, bool(real))
            finally:
                s.finish()

        self._work(job, self._check_done)

    def _check_done(self, err):
        if err:
            self._fail("The check stopped", err)
            return
        s = self.session
        passed = getattr(s, "check_passed", False)
        self._clear("check", None, "Check passed" if passed else "Check found problems", (
            "The tool could read Resilio's data here, and what it tried worked." if passed else
            "Something did not work as expected, so do not use the database cleanups here yet.")
            + ("  Resilio is running again." if s.stopped else ""))
        b = self.body
        outer, box = self.card(b, "What was checked")
        outer.pack(fill="x")
        marks = {True: ("✓", "ok"), False: ("✗", "danger"), None: ("–", "muted")}
        for ok, text in getattr(s, "check_points", []):
            mark, colour = marks[ok]
            line = tk.Frame(box, bg=self.c["card"])
            line.pack(fill="x", pady=3)
            self.lab(line, mark, "bold", color=self.c[colour], width=2).pack(side="left", anchor="n")
            self.lab(line, text, "body", color=self.c["danger"] if ok is False else None, wrap=880).pack(side="left", anchor="n")
        self.divider(box, pady=(10, 10))
        self.lab(box, "What to do next", "bold").pack(anchor="w")
        self.lab(box, "Go back to the start and press Scan. Anything this check could not vouch for is not offered."
                 if passed else
                 "Loose files can still be cleaned. Leave the database cleanups alone here, and please report this: "
                 "the saved summary, check.txt, has what is needed and nothing private.", "muted", wrap=900
                 ).pack(anchor="w", pady=(2, 0))
        details = tk.Frame(b, bg=self.c["bg"])
        frame, self.log = self._log_pane(details, height=14)
        frame.pack(fill="both", expand=True)
        self._append(self.log, self.check_text or "")
        self.log.see("1.0")
        shown = {"on": False}

        def toggle():
            shown["on"] = not shown["on"]
            details_btn.configure(text="Hide details" if shown["on"] else "Show details")
            if shown["on"]:
                details.pack(fill="both", expand=True, pady=(14, 0))
            else:
                details.pack_forget()

        details_btn = self.button(self.footer, "Show details", toggle, tip="check_details")
        details_btn.pack(side="left")
        self.button(self.footer, "Open the saved summary", lambda: open_path(s.run_dir), tip="open_run"
                    ).pack(side="left", padx=8)
        self.button(self.footer, "Back to start", self.show_start, "Primary").pack(side="right")
        self.button(self.footer, "Close", self.root.destroy).pack(side="right", padx=8)

    def _scan_done(self, err):
        if err and self.cancelled:
            self._fail("Scan cancelled", "Nothing was changed.")
        elif err:
            self._fail("The scan stopped", err)
        else:
            self.show_report()

    def _fail(self, title, err):
        """Something went wrong: say so, make sure Resilio is started again, offer the way back."""
        self.bar.stop()
        self._append(self.log, f"\n{title}:\n{err}\n")
        s = self.session
        if s and s.stopped and not s.finished:
            self._append(self.log, "\n")
            self._work(s.finish, lambda _e: self._fail_buttons())
        else:
            self._fail_buttons()

    def _fail_buttons(self):
        self.screen = "failed"
        self.bar.pack_forget()
        if self.cancel_btn is not None:
            self.cancel_btn.destroy()
            self.cancel_btn = None
        self.button(self.footer, "Back to start", self.show_start, "Primary").pack(side="right")

    # ------------------------------------------------------------ report screen

    def tile(self, parent, value, caption, color=None, tip=None):
        outer, inner = self.card(parent, pad=14)
        v = tk.Label(inner, text=value, font=self.f["num"], fg=color or self.c["text"], bg=self.c["card"], anchor="w")
        v.pack(anchor="w")
        cap = self.lab(inner, caption + ("  ⓘ" if tip else ""), "muted", wrap=200)
        cap.pack(anchor="w")
        if tip:
            self.tip([outer, inner, v, cap], tip)
        return outer, v

    def show_report(self):
        s, rep = self.session, self.session.rep
        self._clear("report", 1, "Review", "Nothing has been removed. Tick what you want cleaned.")
        b = self.body
        self.log = None
        self.rows = {}
        if rep.get("clean_shutdown") is False:
            self.lab(b, "Resilio did not shut down cleanly, so database cleanup is not offered this time. "
                        "Let it run for a while and scan again.", "warn", wrap=940).pack(anchor="w", pady=(0, 10))

        deleted_rows = sum(fr.get("files", {}).get("tombstones", 0) for fr in s.results)
        tiles = tk.Frame(b, bg=self.c["bg"])
        tiles.pack(fill="x")
        specs = [(rc.human(rep["storage_bytes"]), "Resilio's storage folder", None, "tile_storage"),
                 ("", "can be cleaned", None, "tile_avail"),
                 ("", "ticked", self.c["accent"], "tile_ticked"),
                 (rc.human(deleted_rows * rc.ROW_MEMORY_BYTES),
                  f"of memory, at most, is taken by Resilio's {deleted_rows:,} records of deleted files", None,
                  "tile_memory")]
        self.tiles = []
        for i, (value, caption, color, tip) in enumerate(specs):
            outer, vlabel = self.tile(tiles, value, caption, color, tip)
            outer.grid(row=0, column=i, sticky="nsew", padx=(0 if i == 0 else 10, 0))
            tiles.columnconfigure(i, weight=1, uniform="tiles")
            self.tiles.append(vlabel)

        wrap, lst = self.scrollable(b)
        wrap.pack(fill="both", expand=True, pady=(14, 0))

        def add(parent, kind, ref, title, subtitle, size_bytes, items, ok, checked=False, warn="", first=True,
                compact=False):
            iid = f"r{len(self.rows)}"
            var = tk.BooleanVar(value=bool(checked and ok))
            row = {"kind": kind, "ref": ref, "ok": ok, "checked": var.get(), "var": var, "bytes": size_bytes or 0}
            self.rows[iid] = row
            var.trace_add("write", lambda *_a, r=row: self._row_changed(r))
            if not first:
                self.divider(parent)
            count = f"{items:,} {'item' if items == 1 else 'items'}" if items else ""
            size = rc.human(size_bytes) if size_bytes is not None else ""
            tip = (ref if kind == "files" else kind) if ok else "blocked" if ref is None else kind
            if compact:
                self.check_row(parent, var, title, "", size, "", ok, warn, inline=count, tip=tip).pack(fill="x")
            else:
                self.check_row(parent, var, title, subtitle, size, count.replace("item", "record"), ok, warn,
                               tip=tip).pack(fill="x")

        files = s.tier1_options()
        if files:
            outer, box = self.card(lst, "Files Resilio no longer uses")
            outer.pack(fill="x", padx=(0, 4))
            self.lab(box, "These are deleted permanently (--no-backup)." if s.opts.no_backup else
                     "The safe place to start. They are moved to this run's backup, so it can be undone.", "muted"
                     ).pack(anchor="w", pady=(0, 4))
            for i, c in enumerate(files):
                add(box, "files", c["id"], c["title"], "", c["bytes"], c["items"], True, c["default"],
                    first=i == 0, compact=True)

        self.sections = {}

        def section(name, title, note):
            """A compartment that starts closed: a title, what is at stake, a one-line summary, and a switch."""
            if name in self.sections:
                return self.sections[name]
            outer, box = self.card(lst, title)
            outer.pack(fill="x", pady=(12, 0), padx=(0, 4))
            self.lab(box, note, "muted", wrap=880).pack(anchor="w")
            head = tk.Frame(box, bg=self.c["card"])
            head.pack(fill="x", pady=(8, 0))
            summary = self.lab(head, "", "bold")
            summary.pack(side="left")
            inner = tk.Frame(box, bg=self.c["card"])
            sec = {"inner": inner, "summary": summary, "open": False, "kinds": 0, "show": "Show"}

            def toggle(opened=None):
                sec["open"] = (not sec["open"]) if opened is None else opened
                btn.configure(text=sec["show"].replace("Show", "Hide", 1) if sec["open"] else sec["show"])
                if sec["open"]:
                    inner.pack(fill="x", pady=(10, 0))
                else:
                    inner.pack_forget()

            btn = self.button(head, "Show", toggle)
            btn.pack(side="right")
            sec["toggle"], sec["button"] = toggle, btn
            self.sections[name] = sec
            return sec

        SECTIONS = {
            "database": ("In Resilio's databases",
                         "Leftover records Resilio never clears. Each removal is rehearsed on a copy and backed up "
                         "first, and can be undone."),
            "archive": ("In the Archive",
                        "Old copies Resilio keeps so you can get a file back. They are moved to this run's backup. "
                        "Once you free that backup they are gone for good."),
        }
        for kind, title, intro, (blocked, options) in (
                ("meta", "Database: leftovers from old file versions",
                 "Checksums of file versions that no longer exist. Frees disk space only; other devices are not affected.",
                 s.tier2_options()),
                ("rows", "Database: records of files deleted long ago",
                 "Resilio remembers every deleted file. Removing old records frees disk space and memory.",
                 s.tier3_options()),
                ("unloadable", "Database: entries Resilio cannot load",
                 "Leftover records of things inside a subfolder Resilio has lost track of. It logs an error for each "
                 "at every start and "
                 "leaves it out. Removing their records stops that.",
                 s.unloadable_options()),
                ("archive_revisions", "Archive: earlier versions of files you still have",
                 "When another device changes a file, Resilio keeps the previous version and clears it after 30 days. "
                 "This does it sooner. The current files are not touched.",
                 s.archive_options("archive_revisions")),
                ("archive_deleted", "Archive: copies of files that were deleted",
                 "When another device deletes a file, Resilio keeps the last copy and clears it after 30 days. "
                 "Removing these makes those deletions permanent.",
                 s.archive_options("archive_deleted"))):
            if not blocked and not options:
                continue
            name = "archive" if kind.startswith("archive") else "database"
            sec = section(name, *SECTIONS[name])
            box = sec["inner"]
            if sec["kinds"]:
                self.divider(box, pady=(10, 10))
            sec["kinds"] += 1
            self.lab(box, title.split(": ", 1)[-1][:1].upper() + title.split(": ", 1)[-1][1:], "bold").pack(anchor="w")
            self.lab(box, intro, "muted", wrap=860).pack(anchor="w", pady=(2, 4))
            if blocked:
                if rc.FORMAT_REASON in blocked:
                    why = ("Resilio's records on this computer are stored in a form this cleanup has not been proven on: "
                           + blocked.split(rc.FORMAT_REASON + ": ", 1)[-1].split("; held")[0] + ". "
                           + ("The safety test below can prove it here." if kind == "rows" else
                              "This one cannot be proven by the safety test yet."))
                else:
                    why = blocked.replace("blocked: ", "").capitalize() + "."
                add(box, kind, None, "Not offered", why, None, 0, False)
                if rc.FORMAT_REASON in blocked and kind == "rows":
                    self.button(box, "Run the safety test now (about 10 minutes)…", self.run_inline_test,
                                tip="safety_test").pack(anchor="w", pady=(8, 2))
            for i, o in enumerate(options):
                where = short_path(o["fr"]["path"])
                warn = ""
                if kind == "meta":
                    note = "The records are backed up first. Then the database file is rewritten without them, which shrinks it."
                elif kind == "unloadable":
                    note = "Resilio's own log names these as entries it could not load. Backed up first."
                elif kind.startswith("archive"):
                    note = (f"Files older than {o['days']} days. They are moved to this run's backup; once you free "
                            "that backup they cannot be recovered.")
                else:
                    note = (f"Up to about {rc.human(o['memory'])} of memory. {o['kept']:,} newer or unconfirmed records are kept.")
                    if o["peers"]:
                        warn = ("Lasts only if every device is cleaned before Resilio starts again on any: "
                                + ", ".join(o["peers"]))
                if o["skip"]:
                    note, warn = "Skipped: " + o["skip"], ""
                add(box, kind, o, where, note, o["bytes"] if kind != "unloadable" else None, o["rows"], not o["skip"],
                    False, warn, first=i == 0)

        for name, sec in self.sections.items():   # the closed compartment says what is inside
            kinds = ("meta", "rows", "unloadable") if name == "database" else ("archive_revisions", "archive_deleted")
            mine = [r for r in self.rows.values() if r["kind"] in kinds]
            offered = [r for r in mine if r["ok"]]
            if offered:
                n = len(offered)
                sec["summary"].configure(text=f"{n} cleanup{'' if n == 1 else 's'} available, "
                                              f"{rc.human(sum(r['bytes'] for r in offered))}")
            else:
                sec["summary"].configure(text="Nothing is offered here this time.", font=self.f["small"],
                                         fg=self.c["muted"])
            sec["show"] = "Show cleanups" if offered else "Show why"
            sec["button"].configure(text=sec["show"])
        if not self.rows:
            outer, box = self.card(lst)
            outer.pack(fill="x")
            self.lab(box, "Nothing to clean was found.", "h2").pack(anchor="w")

        self.report_frame, self.report_pane = self._log_pane(b, height=11)
        self._append(self.report_pane, self.report_text)
        self.report_pane.see("1.0")
        self.report_shown = False
        self.report_btn = self.button(self.footer, "Show full report", self._toggle_report, tip="full_report")
        self.report_btn.pack(side="left")
        self.button(self.footer, "Open item lists", lambda: open_path(os.path.join(s.run_dir, "manifest")),
                    tip="lists").pack(side="left", padx=8)
        self.clean_btn = self.button(self.footer, "Clean ticked items…", self.clean_selected, "Primary",
                                     tip="clean")
        self.clean_btn.pack(side="right")
        self.button(self.footer, "Change nothing", self.finish_without_cleaning, tip="nothing").pack(side="right", padx=8)
        self._update_totals()

    def _toggle_report(self):
        self.report_shown = not self.report_shown
        if self.report_shown:
            self.report_frame.pack(fill="x", pady=(12, 0))
            self.report_btn.configure(text="Hide full report")
        else:
            self.report_frame.pack_forget()
            self.report_btn.configure(text="Show full report")

    def _row_changed(self, row):
        row["checked"] = bool(row["var"].get()) and row["ok"]
        self._update_totals()

    def _update_totals(self):
        if self.screen != "report":
            return
        avail = sum(r["bytes"] for r in self.rows.values() if r["ok"])
        ticked = [r for r in self.rows.values() if r["checked"]]
        try:
            self.tiles[1].configure(text=rc.human(avail))
            self.tiles[2].configure(text=rc.human(sum(r["bytes"] for r in ticked)))
            self.clean_btn.state(["!disabled"] if ticked else ["disabled"])
        except tk.TclError:
            pass

    def toggle(self, iid, value=None):
        row = self.rows[iid]
        if not row["ok"]:
            return
        row["var"].set((not row["var"].get()) if value is None else bool(value))

    def run_inline_test(self):
        """Prove an unproven index format without leaving the review: the check and its small real test."""
        if not messagebox.askyesno("Run the safety test", (
                "First both database cleanups are tried on private copies. Then 20 old deleted-file records are "
                "removed for real, Resilio is started, runs for three minutes and is stopped again, and the result "
                "is checked. If anything is wrong the records are put back.\n\n"
                "If it passes, removing old deleted-file records is offered on this computer from now on.\n\n"
                "Run it now?")):
            return
        s = self.session
        self.show_progress("Running the safety test…", 1)
        self.check_text = None

        def job():
            self.check_text = rc.check_scanned(s, True)
            self.report_text = s.scan()   # the report again, now knowing the result

        self._work(job, self._inline_test_done)

    def _inline_test_done(self, err):
        if err:
            self._fail("The safety test stopped", err)
            return
        passed = getattr(self.session, "check_passed", False)
        self.show_report()
        messagebox.showinfo("Safety test", (
            "Passed. The summary is saved as check.txt in this run's folder." if passed else
            "The safety test did not pass, so nothing more is offered. The summary is saved as check.txt in this "
            "run's folder; \"Show full report\" has the details."))

    def selection(self):
        picked = [r for r in self.rows.values() if r["checked"]]
        return tuple([r["ref"] for r in picked if r["kind"] == kind]
                     for kind in ("files", "meta", "rows", "unloadable", "archive_revisions", "archive_deleted"))

    # ------------------------------------------------------------ cleaning

    def _confirm(self, files, meta, rows, unloadable=(), revisions=(), deleted=()):
        s = self.session
        if files:
            cats = {c["id"]: c for c in s.tier1_options()}
            n = sum(cats[i]["items"] for i in files)
            size = rc.human(sum(cats[i]["bytes"] for i in files))
            verb = ("PERMANENTLY DELETE" if s.opts.no_backup else "Move to this run's backup folder")
            if not messagebox.askyesno("Clean files", f"{verb}: {n:,} items, {size}.\n\nGo ahead?"):
                return False
        for kind, options in (("meta", meta), ("rows", rows), ("unloadable", unloadable),
                              ("archive_revisions", revisions), ("archive_deleted", deleted)):
            for o in options:
                name = os.path.basename(o["fr"]["path"].rstrip("/\\"))
                if kind == "meta":
                    msg = (f"Remove {o['rows']:,} leftover records of old file versions ({rc.human(o['bytes'])}) from\n"
                           f"{o['fr']['path']}\n\nThey are copied to this run's backup first. Then the database file "
                           "is rewritten without them.")
                elif kind == "unloadable":
                    msg = (f"Remove the records of {o['rows']:,} entries Resilio cannot load from\n{o['fr']['path']}\n\n"
                           "They are copied to this run's backup first.")
                elif kind.startswith("archive"):
                    what = ("earlier versions of files you still have" if kind == "archive_revisions"
                            else "copies of files that were deleted")
                    msg = (f"Move {o['rows']:,} {what} ({rc.human(o['bytes'])}), older than {o['days']} days, out of "
                           f"the Archive of\n{o['fr']['path']}\n\nThey go to this run's backup. Once you free that "
                           "backup they cannot be recovered.")
                else:
                    msg = (f"Remove {o['rows']:,} records of deleted files ({rc.human(o['bytes'])}) from\n"
                           f"{o['fr']['path']}\n{o['kept']:,} newer or unconfirmed records are kept.\n\n"
                           + rc.tier3_note(o).replace("these rows", "these records").replace("the rows", "the records"))
                typed = simpledialog.askstring("Confirm", f"{msg}\n\nType the folder name '{name}' to go ahead:",
                                               parent=self.root)
                if (typed or "").strip() != name:
                    messagebox.showinfo("Resilio Sync Cleaner", "The name did not match. Nothing was removed.")
                    return False
        return True

    def clean_selected(self):
        files, meta, rows, unloadable, revisions, deleted = self.selection()
        if not (files or meta or rows or unloadable or revisions or deleted):
            messagebox.showinfo("Resilio Sync Cleaner", "Nothing is ticked.")
            return
        if not self._confirm(files, meta, rows, unloadable, revisions, deleted):
            return
        s = self.session
        self.show_progress("Cleaning…", 2)
        self.others = []

        def job():
            if files:
                s.clean_files(files)
            if meta:
                s.clean_piece_data([o["fr"] for o in meta])
            if rows:
                self.others = s.clean_deleted_rows([o["fr"] for o in rows])
            if unloadable:
                s.clean_unloadable([o["fr"] for o in unloadable])
            if revisions:
                s.clean_archive([o["fr"] for o in revisions], "archive_revisions")
            if deleted:
                s.clean_archive([o["fr"] for o in deleted], "archive_deleted")

        self._work(job, self._clean_done)

    def _clean_done(self, err):
        if err:
            self._fail("The cleanup stopped", err)
            return
        s = self.session
        if self.others and s.stopped and not s.opts.no_restart:
            s.hold = not messagebox.askyesno("Start Resilio now?", (
                f"To keep the saving from removing records of deleted files, clean these devices too before "
                f"Resilio starts on any of them:\n\n{', '.join(self.others)}\n\n"
                "Start Resilio Sync on this device now?\n"
                "Choose No to leave it stopped while you clean the others."))
        self._finish()

    def finish_without_cleaning(self):
        self.others = []
        self.show_progress("Restarting Resilio…", 3)
        self._append(self.log, "Nothing was removed.\n")
        self._finish()

    def _finish(self):
        self._work(self.session.finish, lambda err: self.show_done(err))

    def _result_lines(self):
        """What this run removed, as (text, colour key, group) lines for the summary card."""
        s, lines = self.session, []
        titles = {cid: title for cid, title, _t, _d in rc.CATEGORIES}
        if not s.state:
            return [("Nothing was removed.", "text", "")]
        folders = {r["folder"] for r in s.state.get("db", [])}
        groups = collections.Counter()
        sizes = collections.Counter()
        for r in s.state.get("items", []):
            key = (r["category"], r["status"].split(":")[0])
            groups[key] += 1
            sizes[key] += r.get("size", 0)
        for (cat, status), n in sorted(groups.items()):
            good = status in ("moved", "deleted")
            title = titles.get(cat, cat).split(": ", 1)[-1]
            lines.append((f"{title[:1].upper()}{title[1:]}: {n:,} {status}, {rc.human(sizes[(cat, status)])}",
                          "text" if good else "warn", "The Archive" if cat.startswith("archive") else "Files"))
        for r in s.state.get("db", []):
            label = r.get("label", "records")
            text = f"{r['rows']:,} {PLAIN.get(label, label)} {r['status']}"
            if len(folders) > 1:     # with one folder its name on every line is noise
                text = f"{short_path(r['folder'])}: {text}"
            if "db_bytes_after" in r and r["status"] == "removed" and r["db_bytes_after"] < r["db_bytes_before"]:
                text += f"  (database {rc.human(r['db_bytes_before'])} → {rc.human(r['db_bytes_after'])})"
            lines.append((text[:1].upper() + text[1:], "text" if r["status"] == "removed" else "warn",
                          "The Archive" if label.startswith("Archive") else "Resilio's databases"))
        for p in list(s.state.get("problems", [])) + [p for r in s.state.get("db", []) for p in r.get("problems", [])]:
            lines.append(("Problem: " + p, "danger", "Problems"))
        order = ["Files", "Resilio's databases", "The Archive", "Problems"]
        return sorted(lines, key=lambda line: order.index(line[2]))   # stable: the order within a group is kept

    def show_done(self, err=None):
        s = self.session
        log_text = self.log.get("1.0", "end") if self.log is not None else ""
        lines = self._result_lines()
        bad = bool(err) or any(k == "danger" for _t, k, _g in lines)
        resilio = ("Resilio was left stopped, as you asked." if s.stopped and s.hold else
                   "Resilio is running again." if s.stopped else "")
        self._clear("done", 3, "Finished with problems" if bad else "Finished" if s.state else "Nothing was removed",
                    resilio)
        self.screen = "done"
        b = self.body
        wrap, top = self.scrollable(b)
        wrap.pack(fill="both", expand=True)
        outer, box = self.card(top)
        outer.pack(fill="x", padx=(0, 4))
        o = s.outcome
        if o:      # the one number that matters comes first
            before, after = o["storage_bytes_before"], o["storage_bytes_after"]
            disk = (f"Resilio's storage folder was {rc.human(before)}, reduced to {rc.human(after)}."
                    if after < before else f"Resilio's storage folder is {rc.human(after)}.")
            self.lab(box, disk, "h2", wrap=900).pack(anchor="w", pady=(0, 6))
        group = None
        for text, key, g in lines:
            if g != group and g:
                self.lab(box, g, "bold").pack(anchor="w", pady=(8, 2))
            group = g
            self.lab(box, text, "body", color=self.c[key], wrap=900).pack(anchor="w", pady=1)
        if err:
            self.lab(box, err.strip().splitlines()[-1], "danger", wrap=900).pack(anchor="w", pady=(6, 0))
        if o:
            if o["memory_before"]:
                self.lab(box, f"Memory: Resilio used {rc.human(o['memory_before'])} before"
                              f"{rc.running_for(o['uptime_before'])}. It uses extra memory while it loads, so compare "
                              f"once it has run for {rc.MEMORY_SETTLE // 60} minutes.",
                         "muted", wrap=900).pack(anchor="w", pady=1)
        others = getattr(self, "others", None)
        if others:
            names = ", ".join(others)
            has, it, connects = (("has", "it", "connects") if len(others) == 1 else ("have", "they", "connect"))
            if s.stopped and s.hold:
                msg = (f"Still to do: clean {names} with this tool now, while Resilio is closed everywhere. Then start "
                       "Resilio on every device. That keeps the deleted-file records from coming back.")
            elif s.stopped:
                msg = (f"Resilio is running again here, and {names} still {has} the deleted-file records, so those will be "
                       f"sent back when {it} {connects}. Nothing breaks, but that saving is lost. To keep it next time, "
                       "clean every device before starting Resilio on any of them.")
            else:
                msg = (f"{names} still {has} the deleted-file records and will send them back when {it} {connects}. To keep "
                       "the saving, clean every device with this tool before Resilio runs again on any of them.")
            self.lab(box, msg, "warn", wrap=900).pack(anchor="w", pady=(8, 0))
        if s.state and s.has_backup():
            self.divider(box, pady=(12, 10))
            self.lab(box, "Changed your mind?", "bold").pack(anchor="w")
            self.lab(box, "The removed data is in this run's backup, so this cleanup can be undone. The backup still "
                          "takes up disk space until you free it under Past cleanups, on the first screen.", "muted",
                     wrap=900).pack(anchor="w", pady=(2, 8))
            self.button(box, "Undo this cleanup…", lambda: self.restore_run(s.run_dir), tip="undo").pack(anchor="w")
        # the technical log and the run's folder, out of the way until asked for
        details = tk.Frame(b, bg=self.c["bg"])
        frame, self.log = self._log_pane(details, height=9)
        frame.pack(fill="x")
        self._append(self.log, log_text)
        self.button(details, "Open this run's folder", lambda: open_path(s.run_dir), tip="open_run"
                    ).pack(anchor="w", pady=(8, 0))
        shown = {"on": False}

        def toggle():
            shown["on"] = not shown["on"]
            details_btn.configure(text="Hide details" if shown["on"] else "Show details")
            if shown["on"]:
                details.pack(fill="x", pady=(14, 0))
            else:
                details.pack_forget()

        details_btn = self.button(self.footer, "Show details", toggle, tip="details")
        details_btn.pack(side="left")
        self.button(self.footer, "Close", self.root.destroy, "Primary").pack(side="right")
        self.button(self.footer, "Back to start", self.show_start).pack(side="right", padx=8)

    # ------------------------------------------------------------ past cleanups

    def _backup_root(self):
        var = getattr(self, "backup_var", None)
        return os.path.expanduser((var.get() if var else "") or self.overrides.get("backup_root", default_reports_folder()))

    def list_runs(self):
        root_dir, out = self._backup_root(), []
        if not os.path.isdir(root_dir):
            return out
        for name in sorted(os.listdir(root_dir), reverse=True):
            run_dir = os.path.join(root_dir, name)
            try:
                _d, state = rc.load_run(run_dir)
            except rc.Abort:
                continue
            moved = sum(1 for r in state["items"] if r["status"] == "moved")
            rows = sum(r["rows"] for r in state.get("db", []) if r["status"] == "removed")
            backup = os.path.join(run_dir, "backup")
            size = rc.tree_size(backup) if os.path.isdir(backup) else 0
            disk = mem = None
            try:
                with open(os.path.join(run_dir, "report.json"), encoding="utf-8", errors="surrogateescape") as fh:
                    rep = json.load(fh)
                disk, mem = rep.get("storage_bytes"), rep.get("resilio_rss_before")
            except (OSError, ValueError):
                pass
            out.append({"run_dir": run_dir, "name": name, "files": moved, "rows": rows, "bytes": size,
                        "disk": disk, "memory": mem, "undoable": bool(size and (moved or rows))})
        return out

    def show_runs(self):
        root_dir = self._backup_root()
        self._clear("runs", None, "Past cleanups",
                    "Undo puts back everything a run removed. Freeing space deletes a run's backup for good; until "
                    "then the removed data still takes up disk space.")
        b = self.body
        self.log = None
        frame = tk.Frame(b, bg=self.c["border"], padx=1, pady=1)
        frame.pack(fill="both", expand=True)
        tree = ttk.Treeview(frame, columns=("what", "size", "undo"), height=12, selectmode="browse")
        tree.heading("#0", text="When", anchor="w")
        tree.column("#0", width=self.px(200))
        for col, t, width, side in (("what", "What was removed", 330, "w"), ("size", "Backup takes up", 150, "e"),
                                    ("undo", "Can be undone", 200, "e")):
            tree.heading(col, text=t, anchor=side)
            tree.column(col, width=self.px(width), anchor=side)
        self.runs = {r["name"]: r for r in self.list_runs()}
        for r in self.runs.values():
            when = r["name"].replace("resilio-clean-", "")
            pretty = (f"{when[0:4]}-{when[4:6]}-{when[6:8]}  {when[9:11]}:{when[11:13]}{when[15:]}"
                      if len(when) >= 15 and when[8] == "-" else r["name"])
            parts = ([f"{r['files']:,} file{'' if r['files'] == 1 else 's'}"] if r["files"] else []) + \
                    ([f"{r['rows']:,} database record{'' if r['rows'] == 1 else 's'}"] if r["rows"] else [])
            tree.insert("", "end", iid=r["name"], text="  " + pretty,
                        values=(", ".join(parts) or "–", rc.human(r["bytes"]) if r["bytes"] else "nothing",
                                "Yes" if r["undoable"] else "No, the space was freed"))
        tree.pack(fill="both", expand=True)
        self.runs_tree = tree
        try:
            now = rc.current_usage(rc.find_storage(self.overrides.get("storage")),
                                   None if not self.overrides.get("no_process_control") else _NoResilio())
            text = f"Now: Resilio's storage folder is {rc.human(now['disk'])}"
            if now["memory"] is None:
                text += "; Resilio is not running."
            else:
                text += f", and Resilio uses {rc.human(now['memory'])} of memory{rc.running_for(now['uptime'])}."
                if not now["settled"]:
                    text += (f" It uses extra memory while it loads, so compare once it has run for "
                             f"{rc.MEMORY_SETTLE // 60} minutes.")
            self.now_text = text
            self.lab(b, text + "  ⓘ", "body", wrap=900).pack(anchor="w", pady=(10, 0))
            self.tip(b.winfo_children()[-1], "now")
        except (rc.Abort, OSError):
            self.now_text = None
        total = sum(r["bytes"] for r in self.runs.values())
        self.lab(b, (f"{len(self.runs)} run{'' if len(self.runs) == 1 else 's'}, {rc.human(total)} of backups in {short_path(root_dir, 80)}" if self.runs
                     else f"No runs that removed anything were found in {short_path(root_dir, 80)}"), "muted"
                 ).pack(anchor="w", pady=(8, 0))

        def picked():
            sel = tree.selection()
            if not sel:
                messagebox.showinfo("Resilio Sync Cleaner", "Select a run first.")
                return None
            return self.runs[sel[0]]

        self.button(self.footer, "Back", self.show_start).pack(side="left")
        acts = [self.button(self.footer, "Did deleted files come back?",
                            lambda: (r := picked()) and self.came_back_run(r["run_dir"]), tip="came_back"),
                self.button(self.footer, "Undo…",
                            lambda: (r := picked()) and self.restore_run(r["run_dir"]), "Primary", tip="undo"),
                self.button(self.footer, "Free the space…",
                            lambda: (r := picked()) and self.purge_run(r["run_dir"]), tip="purge")]
        acts[0].pack(side="left", padx=8)
        acts[1].pack(side="right")
        acts[2].pack(side="right", padx=8)
        if self.runs:          # the newest run is selected to begin with, so the buttons always have something to act on
            first = next(iter(self.runs))
            tree.selection_set(first)
            tree.focus(first)
        else:
            for a in acts:
                a.state(["disabled"])

    def came_back_run(self, run_dir):
        """Look on disk for files whose deleted-file records that run removed."""
        try:
            _d, state = rc.load_run(run_dir)
            lines = rc.came_back_lines(run_dir, state)
        except (rc.Abort, OSError, sqlite3.Error) as e:
            messagebox.showerror("Resilio Sync Cleaner", str(e))
            return
        self.came_back_text = "\n".join(l.strip() for l in lines[2:]) if lines else \
            "That run did not remove any deleted-file records, so there is nothing to look for."
        messagebox.showinfo("Did deleted files come back?", self.came_back_text)

    def restore_run(self, run_dir):
        if not messagebox.askyesno("Undo", f"Put everything from\n{run_dir}\nback where it was?\n\n"
                                           "Resilio Sync is stopped while this happens and started again afterwards."):
            return
        self.show_progress("Restoring…", None)
        opts = rc.build_parser().parse_args(["restore", run_dir])
        opts.no_process_control = bool(self.overrides.get("no_process_control", False))

        def job():
            code = rc.cmd_restore(opts)
            if code:
                raise rc.Abort("some things could not be put back; see the lines above")

        self._work(job, self._simple_done)

    def purge_run(self, run_dir):
        try:
            run_dir, state = rc.load_run(run_dir)
        except rc.Abort as e:
            messagebox.showerror("Resilio Sync Cleaner", str(e))
            return
        backup = os.path.join(run_dir, "backup")
        if not os.path.isdir(backup):
            messagebox.showinfo("Resilio Sync Cleaner", "This run has no backup left.")
            return
        if not messagebox.askyesno("Free space", f"Delete this backup for good?\n\n{backup}\n"
                                                 f"{rc.human(rc.tree_size(backup))}\n\n"
                                                 "What it holds can no longer be restored."):
            return
        rc.purge_backup(run_dir, state)
        self.show_runs()

    def _simple_done(self, err):
        self.bar.stop()
        self.bar.pack_forget()
        self.screen = "done"
        if err:
            self._append(self.log, f"\nStopped: {err}\n")
        self.lab(self.footer, "Finished with problems. See the log." if err else "Finished.", "bold",
                 color=self.c["danger"] if err else self.c["ok"]).pack(side="left")
        self.button(self.footer, "Back to start", self.show_start, "Primary").pack(side="right")

    # ------------------------------------------------------------ closing

    def on_close(self):
        if self.busy:
            messagebox.showinfo("Resilio Sync Cleaner", "Please wait until the current step has finished.")
            return
        s = self.session
        if s and s.stopped and not s.finished:
            if not messagebox.askyesno("Close", "Resilio Sync is still stopped. Start it again and close?"):
                return
            self.show_progress("Restarting Resilio…", 3)
            self._work(s.finish, lambda _e: self.root.destroy())
            return
        self.root.destroy()


def sharp_on_windows():
    """Tell Windows this program draws at the display's real resolution, so it is not stretched and blurry."""
    if os.name != "nt":
        return
    try:
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)   # Windows 8.1 and later
        except Exception:  # noqa: BLE001
            ctypes.windll.user32.SetProcessDPIAware()        # older Windows
    except Exception:  # noqa: BLE001  cosmetic only
        pass


def main(**option_overrides):
    sharp_on_windows()
    root = tk.Tk()
    App(root, **option_overrides)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
