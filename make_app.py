#!/usr/bin/env python3
"""Build 'Resilio Sync Cleaner.app', a double-clickable macOS app for the window version.

usage: python3 make_app.py [OUTPUT_DIR]      (default: next to this file)

The app carries its own copy of the two Python files, so it keeps working if it is moved, for example
into /Applications. It starts them with the Python that ran this script, because apps opened from Finder
do not see your shell's PATH. Rebuild after updating the tool or changing Python.
"""
import os
import plistlib
import shutil
import stat
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
NAME = "Resilio Sync Cleaner"


def build(out_dir):
    sys.path.insert(0, HERE)
    import resilio_clean as rc
    import tkinter  # noqa: F401  fail here, not at first launch, if this Python has no Tk

    app = os.path.join(out_dir, NAME + ".app")
    if os.path.exists(app):
        shutil.rmtree(app)
    macos = os.path.join(app, "Contents", "MacOS")
    res = os.path.join(app, "Contents", "Resources")
    os.makedirs(macos)
    os.makedirs(res)
    for name in ("resilio_clean.py", "resilio_clean_gui.py"):
        shutil.copy2(os.path.join(HERE, name), os.path.join(res, name))
    os.makedirs(os.path.join(res, "assets"))
    shutil.copy2(os.path.join(HERE, "assets", "icon.icns"), os.path.join(res, "icon.icns"))             # the app's icon
    for name in ("icon-256.png", "icon-64.png"):                                                         # the window's
        shutil.copy2(os.path.join(HERE, "assets", name), os.path.join(res, "assets", name))
    with open(os.path.join(app, "Contents", "Info.plist"), "wb") as fh:
        plistlib.dump({
            "CFBundleName": NAME, "CFBundleDisplayName": NAME, "CFBundleIdentifier": "local.resilio-sync-cleaner",
            "CFBundleExecutable": "launcher", "CFBundlePackageType": "APPL", "CFBundleIconFile": "icon",
            "CFBundleShortVersionString": rc.VERSION, "CFBundleVersion": rc.VERSION,
            "NSHighResolutionCapable": True, "LSMinimumSystemVersion": "10.13",
            "NSAppleEventsUsageDescription": "Resilio Sync Cleaner asks Resilio Sync to quit before it scans.",
        }, fh)
    launcher = os.path.join(macos, "launcher")
    log = "$HOME/Library/Logs/resilio-sync-cleaner.log"
    with open(launcher, "w") as fh:
        fh.write(f"""#!/bin/sh
# Built by make_app.py. Starts the window version with the Python that built this app.
RES="$(cd "$(dirname "$0")/../Resources" && pwd)"
PY="{sys.executable}"
[ -x "$PY" ] || PY="$(command -v python3)"
if [ -z "$PY" ]; then
  osascript -e 'display alert "Resilio Sync Cleaner" message "Python 3 was not found. Install it from python.org, then rebuild this app with make_app.py."'
  exit 1
fi
"$PY" "$RES/resilio_clean_gui.py" >"{log}" 2>&1
code=$?
if [ $code -ne 0 ]; then
  osascript -e 'display alert "Resilio Sync Cleaner could not start" message "Details are in ~/Library/Logs/resilio-sync-cleaner.log"'
fi
exit $code
""")
    os.chmod(launcher, os.stat(launcher).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return app


if __name__ == "__main__":
    if sys.platform != "darwin":
        sys.exit("make_app.py builds a macOS app. On other systems run: python3 resilio_clean_gui.py")
    path = build(os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else HERE)
    print(f"Built {path}")
    print("Double-click it, or drag it into Applications.")
