"""The double-click entry: show startup failures instead of silently exiting."""
from pathlib import Path

try:
    from manju_agent.gui import launch
    raise SystemExit(launch(Path(__file__).resolve().parent))
except Exception as exc:
    import tkinter as tk
    from tkinter import messagebox
    window = tk.Tk()
    window.withdraw()
    from manju_agent.util import safe_error
    messagebox.showerror("漫剧窗口无法启动", "启动错误已保存到 data/gui/startup。\n\n" + safe_error(exc)[:500], parent=window)
    window.destroy()
