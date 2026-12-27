"""Process admission shared by the Windows launchers and the independent update worker."""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
import os
from pathlib import Path
import sys
import time
from typing import BinaryIO, Iterator


class Updating(RuntimeError):
    """The caller must retry after the installation becomes available."""


def directory() -> Path:
    # * One editable tool and Desktop serve multiple FREEHAND_HOME directories.
    return Path.home() / ".freehand-update"


def installed_daemon() -> bool:
    if os.name != "nt" or not getattr(sys, "frozen", False) or not os.environ.get("LOCALAPPDATA"):
        return False
    installed = Path(os.environ["LOCALAPPDATA"]) / "Programs/freehand-desktop/resources/freehand/freehand.exe"
    return Path(sys.executable).resolve() == installed.resolve()


def reader() -> BinaryIO | nullcontext:
    """A nonblocking launch lease. Windows share modes also cover Electron and PowerShell handles."""
    if os.name != "nt":
        return nullcontext()
    try:
        return _open(shared=True)
    except OSError as exc:
        raise Updating("Freehand update in progress or admission unavailable. Retry later.") from exc


def _process_started_ns() -> int:
    import _winapi
    import ctypes as ct
    from ctypes import wintypes as wt

    times = ct.WinDLL("kernel32", use_last_error=True).GetProcessTimes
    times.argtypes = (wt.HANDLE, *([ct.POINTER(ct.c_uint64)] * 4))
    times.restype = wt.BOOL
    stamps = [ct.c_uint64() for _ in range(4)]
    if not times(_winapi.GetCurrentProcess(), *(ct.byref(stamp) for stamp in stamps)):
        raise ct.WinError(ct.get_last_error())
    # * FILETIME counts 100 ns intervals since 1601. stat() reports nanoseconds since 1970.
    return (stamps[0].value - 116_444_736_000_000_000) * 100


def _publish_generation(pending: Path) -> None:
    os.utime(pending)
    os.replace(pending, directory() / "generation")


@contextmanager
def replacing() -> Iterator[None]:
    """Under exclusive admission, fence even a partial checkout or installation."""
    pending = directory() / "generation.pending"
    pending.touch()
    try:
        yield
    finally:
        _publish_generation(pending)


def _check_generation() -> None:
    # * A reader proves the worker and its mutating children released the gate. Seal an interrupted update
    # * before admitting any process, including a launcher suspended before its first Python instruction.
    pending = directory() / "generation.pending"
    try:
        pending.stat()
        _publish_generation(pending)
    except FileNotFoundError:
        pass
    marker = directory() / "generation"
    try:
        changed = marker.stat().st_mtime_ns
    except FileNotFoundError:
        return
    started = _process_started_ns()
    now = time.time_ns()
    if changed > now:
        # * A clock adjustment must not lock out future launches.
        os.utime(marker)
    if not changed < started <= now:
        raise Updating("Freehand changed during startup. Retry the command.")


@contextmanager
def startup() -> Iterator[BinaryIO | None]:
    """Hold launch admission from before runtime imports until exit or daemon publication."""
    with reader() as lease:
        if os.name == "nt":
            try:
                _check_generation()
            except OSError as exc:
                raise Updating("Cannot verify the Freehand installation generation. Retry later.") from exc
        yield lease


def closed() -> bool:
    try:
        with reader():
            return False
    except Updating as exc:
        # * Only a sharing violation proves an updater holds the file. A permission error proves nothing.
        return getattr(exc.__cause__, "winerror", None) == 32


def exclusive() -> BinaryIO:
    """Refuse contention without delaying an active session. Death releases the kernel reservation."""
    try:
        return _open(shared=False)
    except OSError as exc:
        if exc.winerror == 32:
            raise BlockingIOError("Freehand is in use") from None
        raise


def _open(*, shared: bool) -> BinaryIO:
    import _winapi
    import msvcrt

    directory().mkdir(exist_ok=True)
    # * GENERIC_READ | GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE or none, OPEN_ALWAYS.
    access = _winapi.GENERIC_READ | _winapi.GENERIC_WRITE
    handle = _winapi.CreateFile(str(directory() / "admission.lock"), access, 3 if shared else 0,
                                _winapi.NULL, 4, 0, _winapi.NULL)
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY)
    except BaseException:
        _winapi.CloseHandle(handle)
        raise
    return os.fdopen(fd, "r+b")
