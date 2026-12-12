"""Atomic file replacement that tolerates short-lived Windows readers."""
import os
from pathlib import Path
import stat
import time
import uuid


def replace(staged: Path, destination: Path) -> None:
    if os.name != "nt":
        os.replace(staged, destination)
        return
    deadline = time.monotonic() + 1
    while True:
        try:
            os.replace(staged, destination)
            return
        except PermissionError as exc:
            # Windows also reports access denied when an open reader prevents replacement.
            if exc.winerror not in (5, 32, 33) or time.monotonic() >= deadline:
                raise
            time.sleep(0.025)


def write_bytes(path: Path, raw: bytes, *, preserve_mode: bool = False) -> None:
    staged = path.with_name(f".{uuid.uuid4().hex}.tmp")
    mode = None
    if preserve_mode:
        try:
            mode = stat.S_IMODE(path.stat().st_mode) & 0o777
        except FileNotFoundError:
            pass
    try:
        if mode is None or os.name == "nt":
            staged.write_bytes(raw)
        else:
            # * Create private staging files before writing any bytes, even with a permissive umask.
            with open(staged, "xb", opener=lambda name, flags: os.open(name, flags, 0o600)) as stream:
                stream.write(raw)
            staged.chmod(mode)
        replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)
