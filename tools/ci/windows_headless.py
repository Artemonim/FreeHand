"""Detect visible top-level windows belonging to a Windows test run."""

from __future__ import annotations

import argparse
from collections import defaultdict
from contextlib import contextmanager
import ctypes as ct
from ctypes import wintypes as wt
import os
import subprocess
import sys
import threading


SAMPLE_INTERVAL = 0.1
_SNAP_PROCESS = 0x00000002
_QUERY_LIMITED_INFORMATION = 0x1000
_NO_MORE_FILES = 18


class _ProcessEntry(ct.Structure):
    _fields_ = [
        ("size", wt.DWORD),
        ("usage", wt.DWORD),
        ("pid", wt.DWORD),
        ("heap", ct.c_size_t),
        ("module", wt.DWORD),
        ("threads", wt.DWORD),
        ("parent", wt.DWORD),
        ("priority", wt.LONG),
        ("flags", wt.DWORD),
        ("unused", wt.WCHAR * 260),
    ]


class Win32Desktop:
    """Read only owner IDs, visibility, parent IDs and process creation times."""

    def __init__(self):
        kernel = ct.WinDLL("kernel32", use_last_error=True)
        user = ct.WinDLL("user32", use_last_error=True)

        def api(dll, name, result, *args):
            function = getattr(dll, name)
            function.restype, function.argtypes = result, args
            return function

        timestamp = ct.POINTER(ct.c_uint64)
        self._clock = api(kernel, "GetSystemTimePreciseAsFileTime", None, timestamp)
        self._snapshot = api(
            kernel, "CreateToolhelp32Snapshot", wt.HANDLE, wt.DWORD, wt.DWORD
        )
        entry = ct.POINTER(_ProcessEntry)
        self._first = api(kernel, "Process32FirstW", wt.BOOL, wt.HANDLE, entry)
        self._next = api(kernel, "Process32NextW", wt.BOOL, wt.HANDLE, entry)
        self._open = api(kernel, "OpenProcess", wt.HANDLE, wt.DWORD, wt.BOOL, wt.DWORD)
        self._close = api(kernel, "CloseHandle", wt.BOOL, wt.HANDLE)
        self._times = api(
            kernel, "GetProcessTimes", wt.BOOL, wt.HANDLE, *([timestamp] * 4)
        )
        self._callback = ct.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        self._enum = api(user, "EnumWindows", wt.BOOL, self._callback, wt.LPARAM)
        self._visible = api(user, "IsWindowVisible", wt.BOOL, wt.HWND)
        self._owner = api(
            user, "GetWindowThreadProcessId", wt.DWORD, wt.HWND, ct.POINTER(wt.DWORD)
        )

    def parents(self) -> tuple[int, dict[int, int]]:
        """Exclude processes born after the snapshot, including recycled PIDs."""
        before = ct.c_uint64()
        self._clock(ct.byref(before))
        handle = self._snapshot(_SNAP_PROCESS, 0)
        if handle == ct.c_void_p(-1).value:
            raise ct.WinError(ct.get_last_error())
        try:
            entry = _ProcessEntry()
            entry.size = ct.sizeof(entry)
            if not self._first(handle, ct.byref(entry)):
                raise ct.WinError(ct.get_last_error())
            parents = {entry.pid: entry.parent}
            while self._next(handle, ct.byref(entry)):
                parents[entry.pid] = entry.parent
            if ct.get_last_error() != _NO_MORE_FILES:
                raise ct.WinError(ct.get_last_error())
            return before.value, parents
        finally:
            self._close(handle)

    def created(self, pid: int) -> int | None:
        """Unqueryable or already gone processes cannot establish ownership."""
        handle = self._open(_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            if ct.get_last_error() in (5, 87):
                return None
            raise ct.WinError(ct.get_last_error())
        try:
            times = [ct.c_uint64() for _ in range(4)]
            if not self._times(handle, *(ct.byref(value) for value in times)):
                raise ct.WinError(ct.get_last_error())
            return times[0].value
        finally:
            self._close(handle)

    def visible_windows(self) -> set[tuple[int, int]]:
        windows = set()

        @self._callback
        def visit(hwnd, _):
            # ! ctypes swallows callback exceptions. Stop enumeration so the caller fails closed.
            try:
                pid = wt.DWORD()
                if self._visible(hwnd) and self._owner(hwnd, ct.byref(pid)):
                    windows.add((hwnd, pid.value))
                return True
            except BaseException:
                return False

        if not self._enum(visit, 0):
            raise ct.WinError(ct.get_last_error())
        return windows


class HeadlessError(RuntimeError):
    """A test window appeared or the monitor could not verify the run."""


class WindowGuard:
    """Sample the calling process and descendants without changing their job or console."""

    def __init__(self, desktop):
        self.desktop = desktop
        self.root = os.getpid()
        self.known = {}
        self.failure = None
        self.done = threading.Event()
        self.thread = threading.Thread(
            target=self._watch, name="window-guard", daemon=True
        )

    def _sample(self) -> set[tuple[int, int, int]]:
        # * Keep observed descendants after a launcher exits, but only for that exact process lifetime.
        cutoff, parents = self.desktop.parents()
        children = defaultdict(list)
        for pid, parent in parents.items():
            children[parent].append(pid)
        owned = {
            pid: created
            for pid, created in self.known.items()
            if pid in parents and self.desktop.created(pid) == created
        }
        if not self.known:
            created = self.desktop.created(self.root)
            if self.root in parents and created is not None:
                owned[self.root] = created
        if self.root not in owned:
            raise HeadlessError("Cannot verify the test process identity")
        pending = list(owned)
        while pending:
            parent = pending.pop()
            for pid in children[parent]:
                if pid in owned:
                    continue
                created = self.desktop.created(pid)
                if created is not None and owned[parent] <= created <= cutoff:
                    owned[pid] = created
                    pending.append(pid)
        self.known = owned
        return {
            (hwnd, pid, owned[pid])
            for hwnd, pid in self.desktop.visible_windows()
            if pid in owned and self.desktop.created(pid) == owned[pid]
        }

    def start(self) -> None:
        self.baseline = self._sample()
        self.thread.start()

    def _check(self) -> None:
        current = self._sample()
        new = current - self.baseline
        if new:
            _, pid, _ = next(iter(new))
            raise HeadlessError(f"New visible window owned by test process PID {pid}")
        self.baseline.intersection_update(current)

    def _watch(self) -> None:
        try:
            while not self.done.wait(SAMPLE_INTERVAL):
                self._check()
        except HeadlessError as exc:
            self.failure = exc
        except BaseException:
            self.failure = HeadlessError("Windows visibility monitoring failed")

    def stop(self) -> None:
        self.done.set()
        self.thread.join(timeout=5)
        if self.thread.is_alive():
            raise HeadlessError("Windows visibility monitoring did not stop")

    def finish(self) -> None:
        running = self.thread.is_alive()
        self.stop()
        if self.failure:
            raise self.failure
        if not running:
            raise HeadlessError("Windows visibility monitoring ended prematurely")
        self._check()


@contextmanager
def monitor():
    """Check the final sample even for a command shorter than the sampling interval."""
    if os.name != "nt":
        yield
        return
    guard = WindowGuard(Win32Desktop())
    guard.start()
    try:
        yield
    finally:
        guard.finish()


def main() -> int:
    """Run a non-Python test command with the same checks as pytest."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command", nargs=argparse.REMAINDER, help="Program and arguments"
    )
    command = parser.parse_args().command
    if command[:1] == ["--"]:
        command = command[1:]
    if not command:
        parser.error("a test command is required")
    try:
        with monitor():
            return subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ).returncode
    except HeadlessError as exc:
        print(exc, file=sys.stderr)
    except OSError as exc:
        print(f"Headless command failed (OS error {exc.errno})", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
