"""Run and stop the user's own shell commands."""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path
from typing import Any

from freehand.runtime import shellenv
from freehand.runtime.agent import truncate_middle


def run_shell(command: str, cwd: Path, max_chars: int = 40000,
              started: Any = None, output: list[bytes] | None = None) -> tuple[int, str]:
    """Return the exit code and middle-truncated output of the user's `!command`.

    *started* receives the process so the caller can stop its entire group. *output* receives raw chunks
    while the command runs, before truncation.
    """
    chunks = output if output is not None else []
    if os.name == "nt":
        code = _windows_shell(command, cwd, started, chunks)
        return code, truncate_middle(b"".join(chunks).decode("utf-8", "replace"), max_chars, None)
    proc = subprocess.Popen(["bash", "-lc", command], cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL, start_new_session=True)
    if started:
        started(proc)
    try:
        assert proc.stdout is not None
        while True:
            chunk = proc.stdout.read1(65536)
            if not chunk:
                break
            chunks.append(chunk)
        proc.wait()
    except BaseException:
        stop_shell(proc)
        raise
    return proc.returncode, truncate_middle(b"".join(chunks).decode("utf-8", "replace"), max_chars, None)


def _windows_shell(command: str, cwd: Path, started: Any, chunks: list[bytes]) -> int:
    import _winapi
    import msvcrt

    from freehand.runtime import winprocess

    shell = shellenv.resolve_windows_bash(os.environ)
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb") as reader:
        with os.fdopen(write_fd, "wb") as writer:
            env = shellenv.windows_bash_environment(shell, os.environ)
            proc = winprocess.start_bash(shellenv.windows_bash_command(shell, command), cwd=str(cwd.resolve()),
                                         env=env, output=writer)
        try:
            if started:
                started(proc)
            handle = msvcrt.get_osfhandle(reader.fileno())
            while True:
                # * A blocking pipe read would prevent the console thread from handling Ctrl+C.
                try:
                    available, _ = _winapi.PeekNamedPipe(handle, 0)
                except BrokenPipeError:
                    break
                if available:
                    chunks.append(reader.read1(min(available, 65536)))
                else:
                    time.sleep(0.025)
            return proc.wait()
        except BaseException:
            proc.terminate_tree()
            raise
        finally:
            proc.close()


def stop_shell(proc: Any) -> None:
    if os.name == "nt":
        proc.terminate_tree()
        return
    import signal
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(2)
    except (OSError, subprocess.TimeoutExpired):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
    proc.wait()
