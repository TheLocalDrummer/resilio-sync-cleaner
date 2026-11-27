"""Double-click on Windows to open the window version (runs without a console window)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import resilio_clean_gui
    resilio_clean_gui.main()
except Exception:  # there is no console to show an error in, so show it in a box
    import traceback
    import tkinter
    from tkinter import messagebox
    root = tkinter.Tk()
    root.withdraw()
    messagebox.showerror("Resilio Sync Cleaner could not start", traceback.format_exc())
