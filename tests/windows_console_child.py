"""Exercise the native terminal inside a fresh, hidden console owned by the test."""
import ctypes as ct
from ctypes import wintypes as wt
import json
import msvcrt
import os
from pathlib import Path
import runpy
import subprocess
import sys
import time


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


class KeyEvent(ct.Structure):
    _fields_ = [("down", wt.BOOL), ("repeat", wt.WORD), ("key", wt.WORD), ("scan", wt.WORD),
                ("character", wt.WCHAR), ("controls", wt.DWORD)]


class InputEvent(ct.Structure):
    _fields_ = [("kind", wt.WORD), ("key", KeyEvent)]


def send_text(console, text):
    events = (InputEvent * (len(text) * 2))()
    for offset, char in enumerate(text):
        for index, down in enumerate((True, False)):
            events[offset * 2 + index] = InputEvent(1, KeyEvent(down, 1, ord(char.upper()), 0, char, 0))
    written = wt.DWORD()
    write = ct.WinDLL("kernel32", use_last_error=True).WriteConsoleInputW
    write.argtypes = (wt.HANDLE, ct.POINTER(InputEvent), wt.DWORD, ct.POINTER(wt.DWORD))
    write.restype = wt.BOOL
    if not write(msvcrt.get_osfhandle(console.fileno()), events, len(events), ct.byref(written)):
        raise ct.WinError()
    assert written.value == len(events)


def wait_for_reply(proc, sessions, turn):
    end = time.monotonic() + 15
    while time.monotonic() < end:
        if proc.poll() is not None:
            raise RuntimeError(f"the interactive CLI exited before replying, exit {proc.returncode}")
        for path in sessions.glob("*/.state/meta.json"):
            try:
                state = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if state.get("status") == "idle" and state.get("turn", 0) >= turn:
                return path.parent.parent.name
        time.sleep(0.05)
    raise TimeoutError("the interactive CLI did not reply")


def interactive_turn(argv, sessions, turn):
    with open("CONIN$", "rb") as stdin, open("CONOUT$", "wb") as stdout:
        with open("cli-error.log", "ab") as stderr:
            proc = subprocess.Popen([sys.executable, "-m", "freehand", *argv], stdin=stdin, stdout=stdout,
                                    stderr=stderr)
        try:
            sid = wait_for_reply(proc, sessions, turn)
            send_text(stdin, "/quit\r")
            assert proc.wait(10) == 0
            return sid
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()


def main():
    sessions = Path(os.environ["FREEHAND_HOME"]) / "sessions"
    sid = interactive_turn(["first native message"], sessions, 1)
    again = interactive_turn(["--resume", sid, "second native message"], sessions, 2)
    assert sid == again and len(list(sessions.glob("*/session.json"))) == 1


if __name__ == "__main__":
    require_hidden_console()
    if sys.argv[1:] == ["--ctrl-c"]:
        runpy.run_path("console.py", run_name="__main__")
    else:
        main()
