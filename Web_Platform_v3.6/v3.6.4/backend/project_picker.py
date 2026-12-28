"""Run Tk on its own main thread, outside the web server's worker threads."""
import json
import os
from pathlib import Path
import subprocess
import sys


def _show_dialog():
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    try:
        root.withdraw()
        root.attributes("-topmost", True)
        return filedialog.askdirectory(parent=root, title="选择被测项目文件夹", mustexist=True) or None
    finally:
        root.destroy()


def choose_directory() -> str | None:
    # No command shell, project input, API credentials or user-supplied script path.
    allowed = ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "USERPROFILE", "HOME",
               "DISPLAY", "XAUTHORITY", "LANG", "LC_ALL", "XDG_RUNTIME_DIR")
    result = subprocess.run(
        [sys.executable, "-B", "-s", str(Path(__file__).resolve())],
        stdin=subprocess.DEVNULL, capture_output=True, timeout=300,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        env={name: os.environ[name] for name in allowed if name in os.environ},
    )
    if result.returncode:
        raise RuntimeError("Folder dialog failed")
    try:
        selected = json.loads(result.stdout)
    except ValueError as exc:
        raise RuntimeError("Invalid folder dialog response") from exc
    if selected is not None and (not isinstance(selected, str) or not Path(selected).is_absolute()):
        raise RuntimeError("Invalid folder path")
    return selected


if __name__ == "__main__":
    # ASCII JSON keeps Unicode paths independent of the Windows console code page.
    print(json.dumps(_show_dialog(), ensure_ascii=True))
