"""Exercise the native CLI inside a fresh, hidden console owned by the test."""
import ctypes as ct
from ctypes import wintypes as wt
import os
from pathlib import Path
import runpy
import subprocess
import sys


def require_hidden_console():
    # * The console host can be outside the test tree. Check it from the attached supervisor itself.
    console = ct.WinDLL("kernel32").GetConsoleWindow
    console.restype = wt.HWND
    visible = ct.WinDLL("user32").IsWindowVisible
    visible.argtypes = (wt.HWND,)
    visible.restype = wt.BOOL
    handle = console()
    if not handle or visible(handle):
        raise RuntimeError("The native console test needs its own hidden console")


def main():
    sessions = Path(os.environ["FREEHAND_HOME"]) / "sessions"
    with open("CONIN$", "rb") as stdin, open("CONOUT$", "wb") as stdout, open("cli-error.log", "ab") as stderr:
        def turn(*args):
            subprocess.run([sys.executable, "-m", "freehand", *args], stdin=stdin, stdout=stdout, stderr=stderr,
                           check=True, timeout=20)
            saved, = sessions.glob("*/session.json")
            return saved.parent.name

        sid = turn("-p", "first native message")
        assert turn("--resume", sid, "-p", "second native message") == sid


if __name__ == "__main__":
    require_hidden_console()
    if sys.argv[1:] == ["--ctrl-c"]:
        runpy.run_path("console.py", run_name="__main__")
    else:
        main()
