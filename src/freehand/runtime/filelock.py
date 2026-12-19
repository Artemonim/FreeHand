"""Cross-process file locks. The runtime uses only Python 3.12+ standard library modules."""
from __future__ import annotations

import contextlib
import os
from pathlib import Path
from typing import Iterator

if os.name == "nt":
    import ctypes as ct
    from ctypes import wintypes as wt
    import msvcrt

    class _Overlapped(ct.Structure):
        _fields_ = [("internal", ct.c_size_t), ("internal_high", ct.c_size_t),
                    ("offset", wt.DWORD), ("offset_high", wt.DWORD), ("event", wt.HANDLE)]

    _kernel = ct.WinDLL("kernel32", use_last_error=True)
    _lock = _kernel.LockFileEx
    _lock.argtypes = (wt.HANDLE, wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, ct.POINTER(_Overlapped))
    _lock.restype = wt.BOOL
    _unlock = _kernel.UnlockFileEx
    _unlock.argtypes = (wt.HANDLE, wt.DWORD, wt.DWORD, wt.DWORD, ct.POINTER(_Overlapped))
    _unlock.restype = wt.BOOL
    _FAIL_IMMEDIATELY, _EXCLUSIVE_LOCK, _LOCK_VIOLATION = 1, 2, 33

    @contextlib.contextmanager
    def _hold_fd(fd: int, shared: bool, blocking: bool) -> Iterator[None]:
        handle = msvcrt.get_osfhandle(fd)
        flags = (0 if shared else _EXCLUSIVE_LOCK) | (0 if blocking else _FAIL_IMMEDIATELY)
        position = _Overlapped()
        if not _lock(handle, flags, 0, 1, 0, ct.byref(position)):
            error = ct.get_last_error()
            if not blocking and error == _LOCK_VIOLATION:
                raise BlockingIOError("file lock is already held") from None
            raise ct.WinError(error)
        try:
            yield
        finally:
            if not _unlock(handle, 0, 1, 0, ct.byref(position)):
                raise ct.WinError()
else:
    import fcntl

    @contextlib.contextmanager
    def _hold_fd(fd: int, shared: bool, blocking: bool) -> Iterator[None]:
        flags = (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | (0 if blocking else fcntl.LOCK_NB)
        fcntl.flock(fd, flags)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)


@contextlib.contextmanager
def hold(path: Path, *, shared: bool = False, blocking: bool = True, existing_only: bool = False) -> Iterator[None]:
    """Hold a lock until exit. An existing-only probe must leave a missing lock file alone."""
    mode = ("rb" if shared else "r+b") if existing_only else "a+b"
    with path.open(mode) as stream, _hold_fd(stream.fileno(), shared, blocking):
        yield


def session_lock_path(root: Path) -> Path:
    if os.name == "nt":
        # Keep the open handle outside the session directory so trash can rename that directory under the lock.
        return root.parent / f".{root.name}.lock"
    return root / ".state" / "session.lock"


def session_in_use(root: Path) -> bool:
    try:
        with hold(session_lock_path(root), shared=True, blocking=False, existing_only=True):
            return False
    except FileNotFoundError:
        return False
    except BlockingIOError:
        return True


def _probe_sessions() -> int:
    import argparse
    import json
    import re
    import stat

    parser = argparse.ArgumentParser(description="List busy Freehand session IDs without creating locks.")
    parser.add_argument("sessions", type=Path, help="Freehand sessions directory")
    root = parser.parse_args().sessions
    try:
        try:
            entries = list(root.iterdir())
        except FileNotFoundError:
            entries = []
        busy = []
        for path in entries:
            if os.name == "nt":
                if not (path.name.startswith(".") and path.name.endswith(".lock")):
                    continue
                name = path.name[1:-5]
                if name in ("", ".", ".."):
                    raise ValueError("invalid lock name")
                path = root / name
            else:
                try:
                    if not stat.S_ISDIR(path.stat().st_mode):
                        continue
                except FileNotFoundError:
                    continue
            if session_in_use(path):
                if not re.fullmatch(r"[A-Za-z0-9_.-]+", path.name):
                    raise ValueError("invalid session ID")
                busy.append(path.name)
    except (OSError, ValueError):
        parser.error("cannot determine session lock ownership")
    print(json.dumps({"busy": sorted(busy)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(_probe_sessions())
