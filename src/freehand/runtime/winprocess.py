"""Start and stop Windows Bash process trees with the standard library."""
from __future__ import annotations

import ctypes as ct
from ctypes import wintypes as wt
from contextlib import ExitStack
import os
import signal
import subprocess
import threading
import time
from typing import BinaryIO, Mapping

import _winapi
import msvcrt


class _StartupInfo(ct.Structure):
    _fields_ = [("cb", wt.DWORD), ("reserved", wt.LPWSTR), ("desktop", wt.LPWSTR), ("title", wt.LPWSTR),
                ("x", wt.DWORD), ("y", wt.DWORD), ("x_size", wt.DWORD), ("y_size", wt.DWORD),
                ("x_chars", wt.DWORD), ("y_chars", wt.DWORD), ("fill", wt.DWORD), ("flags", wt.DWORD),
                ("show", wt.WORD), ("reserved_size", wt.WORD), ("reserved_bytes", ct.c_void_p),
                ("stdin", wt.HANDLE), ("stdout", wt.HANDLE), ("stderr", wt.HANDLE)]


class _StartupInfoEx(ct.Structure):
    _fields_ = [("startup", _StartupInfo), ("attributes", ct.c_void_p)]


class _ProcessInfo(ct.Structure):
    _fields_ = [("process", wt.HANDLE), ("thread", wt.HANDLE), ("pid", wt.DWORD), ("thread_id", wt.DWORD)]


class _JobAccounting(ct.Structure):
    _fields_ = [("user_time", ct.c_int64), ("kernel_time", ct.c_int64), ("period_user_time", ct.c_int64),
                ("period_kernel_time", ct.c_int64), ("faults", wt.DWORD), ("total", wt.DWORD),
                ("active", wt.DWORD), ("terminated", wt.DWORD)]


_kernel = ct.WinDLL("kernel32", use_last_error=True)


def _api(name, result, *args):
    function = getattr(_kernel, name)
    function.restype, function.argtypes = result, args
    return function


_create_job = _api("CreateJobObjectW", wt.HANDLE, ct.c_void_p, wt.LPCWSTR)
_initialize = _api("InitializeProcThreadAttributeList", wt.BOOL, ct.c_void_p, wt.DWORD, wt.DWORD,
                   ct.POINTER(ct.c_size_t))
_update = _api("UpdateProcThreadAttribute", wt.BOOL, ct.c_void_p, wt.DWORD, ct.c_size_t, ct.c_void_p, ct.c_size_t,
               ct.c_void_p, ct.c_void_p)
_delete = _api("DeleteProcThreadAttributeList", None, ct.c_void_p)
_create_process = _api("CreateProcessW", wt.BOOL, wt.LPCWSTR, wt.LPWSTR, ct.c_void_p, ct.c_void_p, wt.BOOL, wt.DWORD,
                       ct.c_void_p, wt.LPCWSTR, ct.POINTER(_StartupInfoEx), ct.POINTER(_ProcessInfo))
_terminate_job = _api("TerminateJobObject", wt.BOOL, wt.HANDLE, wt.UINT)
_set_job = _api("SetInformationJobObject", wt.BOOL, wt.HANDLE, ct.c_int, ct.c_void_p, wt.DWORD)
_query_job = _api("QueryInformationJobObject", wt.BOOL, wt.HANDLE, ct.c_int, ct.c_void_p, wt.DWORD, ct.c_void_p)
_assign_job = _api("AssignProcessToJobObject", wt.BOOL, wt.HANDLE, wt.HANDLE)
_console_cp = _api("GetConsoleCP", wt.UINT)
_console_handler = _api("SetConsoleCtrlHandler", wt.BOOL, ct.c_void_p, wt.BOOL)

class _JobLimits(ct.Structure):
    _fields_ = [
        ("process_time", ct.c_longlong), ("job_time", ct.c_longlong), ("flags", wt.DWORD),
        ("min_working_set", ct.c_size_t), ("max_working_set", ct.c_size_t), ("active_processes", wt.DWORD),
        ("affinity", ct.c_size_t), ("priority", wt.DWORD), ("scheduling", wt.DWORD),
    ]


class _ExtendedJobLimits(ct.Structure):
    _fields_ = [
        ("basic", _JobLimits), ("io_counts", ct.c_ulonglong * 6), ("process_memory", ct.c_size_t),
        ("job_memory", ct.c_size_t), ("peak_process_memory", ct.c_size_t), ("peak_job_memory", ct.c_size_t),
    ]


_HANDLE_LIST = 0x00020002
_JOB_LIST = 0x0002000D
_PSEUDOCONSOLE = 0x00020016
_EXTENDED_STARTUPINFO_PRESENT = 0x00080000
_CREATE_UNICODE_ENVIRONMENT = 0x00000400
_STARTF_USESTDHANDLES = 0x00000100
_BASIC_ACCOUNTING = 1
_EXTENDED_LIMITS = 9
_KILL_ON_JOB_CLOSE = 0x00002000


def _check(success, detail):
    if not success:
        error = ct.WinError()
        raise OSError(f"{detail}: {error}") from error


def enable_cli_interrupt() -> None:
    """Allow the headless CLI to reap command trees even if its launcher ignores console Ctrl-C."""
    if _console_cp() and signal.getsignal(signal.SIGINT) is signal.default_int_handler:
        _check(_console_handler(None, False), "Could not enable console Ctrl-C")


class WindowsBashProcess:
    def __init__(self, argv: list[str], process: int, job: int, label: str, pid: int) -> None:
        self.argv, self._process, self._job = argv, process, job
        self.pid = pid
        self._label = label
        self.returncode: int | None = None
        self._lock = threading.Lock()
        self._terminating = False

    def wait(self, timeout: float | None = None) -> int:
        deadline = time.monotonic() + timeout if timeout is not None else None
        while True:
            remaining = 0.05 if deadline is None else min(0.05, max(0, deadline - time.monotonic()))
            with self._lock:
                if self.returncode is not None:
                    return self.returncode
                if _winapi.WaitForSingleObject(self._process, round(remaining * 1000)) == _winapi.WAIT_OBJECT_0:
                    self.returncode = _winapi.GetExitCodeProcess(self._process)
                    return self.returncode
            if deadline is not None and time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(self.argv, timeout)

    def poll(self) -> int | None:
        with self._lock:
            if self.returncode is None and self._job is not None:
                if _winapi.WaitForSingleObject(self._process, 0) == _winapi.WAIT_OBJECT_0:
                    self.returncode = _winapi.GetExitCodeProcess(self._process)
            return self.returncode

    def terminate_tree(self) -> None:
        with self._lock:
            if self._job is None:
                return
            if not self._terminating:
                _check(_terminate_job(self._job, 1), f"Could not terminate {self._label} job")
                self._terminating = True
            deadline = time.monotonic() + 5
            stats = _JobAccounting()
            while True:
                _check(_query_job(self._job, _BASIC_ACCOUNTING, ct.byref(stats), ct.sizeof(stats), None),
                       f"Could not check {self._label} job")
                if not stats.active:
                    return
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"{self._label} job did not terminate")
                time.sleep(0.01)

    def terminate(self) -> None:
        # Callers written against subprocess.Popen (MCP transports among them) stop the process this way.
        self.terminate_tree()

    def close(self) -> None:
        with self._lock:
            if self._job is not None:
                _winapi.CloseHandle(self._process)
                _winapi.CloseHandle(self._job)
                self._job = None


def start_bash(argv: list[str], *, cwd: str, env: Mapping[str, str], output: BinaryIO,
               stdin: BinaryIO | None = None, stderr: BinaryIO | None = None) -> WindowsBashProcess:
    """Pass only the command's standard handles and place it in the job before any Bash code runs."""
    with ExitStack() as stack:
        if stdin is None:
            stdin = stack.enter_context(open(os.devnull, "rb"))
        streams = (stdin, output) if stderr is None else (stdin, output, stderr)
        return _start(argv, cwd, env, streams=streams)


def start_native(argv: list[str], *, cwd: str, env: Mapping[str, str], output: BinaryIO,
                 label: str, raw_tail: str | None = None) -> WindowsBashProcess:
    with open(os.devnull, "rb") as stdin:
        return _start(argv, cwd, env, streams=(stdin, output), label=label, raw_tail=raw_tail)


def start_stdio(argv: list[str], *, cwd: str, env: Mapping[str, str], stdin: BinaryIO, stdout: BinaryIO,
                stderr: BinaryIO) -> WindowsBashProcess:
    """Start a native executable with separate streams in its own job and without a console."""
    return _start(argv, cwd, env, streams=(stdin, stdout, stderr), label="MCP server", kill_on_close=True)


def start_terminal(argv: list[str], *, cwd: str, env: Mapping[str, str], console: int) -> WindowsBashProcess:
    """Connect an interactive shell to an existing pseudoconsole at process creation."""
    return _start(argv, cwd, env, console=console)


def _start(argv: list[str], cwd: str, env: Mapping[str, str], *, streams: tuple[BinaryIO, ...] = (),
           console: int | None = None, label: str = "Git Bash", kill_on_close: bool = False,
           raw_tail: str | None = None) -> WindowsBashProcess:
    if any("\0" in value for value in (*argv, cwd)):
        raise ValueError(f"{label} arguments and working directory cannot contain NUL")
    job = _create_job(None, None)
    _check(job, f"Could not create {label} job")
    info = _ProcessInfo()
    inherited = []
    attributes = None
    try:
        if kill_on_close:
            limits = _ExtendedJobLimits()
            limits.basic.flags = _KILL_ON_JOB_CLOSE
            _check(_set_job(job, _EXTENDED_LIMITS, ct.byref(limits), ct.sizeof(limits)), f"Could not limit {label} job")
        startup = _StartupInfoEx()
        startup.startup.cb = ct.sizeof(startup)
        flags = _EXTENDED_STARTUPINFO_PRESENT | _CREATE_UNICODE_ENVIRONMENT
        if console is None:
            current = _winapi.GetCurrentProcess()
            for file in streams:
                inherited.append(_winapi.DuplicateHandle(current, msvcrt.get_osfhandle(file.fileno()), current,
                                                         0, True, _winapi.DUPLICATE_SAME_ACCESS))
            startup.startup.flags = _STARTF_USESTDHANDLES
            startup.startup.stdin, startup.startup.stdout = inherited[:2]
            startup.startup.stderr = inherited[-1]
            flags |= subprocess.CREATE_NO_WINDOW
            attachment = (_HANDLE_LIST, (wt.HANDLE * len(inherited))(*inherited))
        else:
            attachment = (_PSEUDOCONSOLE, wt.HANDLE(console))
        jobs = (wt.HANDLE * 1)(job)
        size = ct.c_size_t()
        _initialize(None, 2, 0, ct.byref(size))
        buffer = ct.create_string_buffer(size.value)
        _check(_initialize(buffer, 2, 0, ct.byref(size)), f"Could not initialize {label} startup attributes")
        attributes = buffer
        for attribute, value in (attachment, (_JOB_LIST, jobs)):
            _check(_update(attributes, 0, attribute, value, ct.sizeof(value), None, None),
                   f"Could not set {label} startup attributes")
        startup.attributes = ct.addressof(attributes)
        command_line = subprocess.list2cmdline(argv)
        if raw_tail is not None:
            command_line += " " + raw_tail
        command = ct.create_unicode_buffer(command_line)
        if any("\0" in key or "=" in key or "\0" in value for key, value in env.items()):
            raise ValueError(f"Invalid {label} environment variable")
        entries = (f"{key}={env[key]}" for key in sorted(env, key=str.upper))
        environment = ct.create_unicode_buffer("\0".join(entries) + "\0\0")
        _check(_create_process(argv[0], command, None, None, bool(inherited), flags, environment, cwd,
                               ct.byref(startup), ct.byref(info)), f"Could not start {label} in its job")
        return WindowsBashProcess(argv, info.process, job, label, info.pid)
    except BaseException:
        if info.process:
            _terminate_job(job, 1)
            _winapi.CloseHandle(info.process)
        _winapi.CloseHandle(job)
        raise
    finally:
        if info.thread:
            _winapi.CloseHandle(info.thread)
        if attributes is not None:
            _delete(attributes)
        for handle in inherited:
            _winapi.CloseHandle(handle)


def attach_to_kill_job(proc: subprocess.Popen, label: str = "subagent") -> WindowsBashProcess:
    """Attach the exact process from Popen while its startup barrier holds."""
    job = _create_job(None, None)
    _check(job, f"Could not create {label} job")
    process = None
    try:
        limits = _ExtendedJobLimits()
        limits.basic.flags = _KILL_ON_JOB_CLOSE
        _check(_set_job(job, _EXTENDED_LIMITS, ct.byref(limits), ct.sizeof(limits)), f"Could not limit {label} job")
        # * The original Popen handle still refers to this process even if the PID is reused.
        current = _winapi.GetCurrentProcess()
        process = _winapi.DuplicateHandle(current, int(proc._handle), current, 0, False,
                                           _winapi.DUPLICATE_SAME_ACCESS)
        _check(_assign_job(job, process), f"Could not attach {label} process {proc.pid} to its job")
        return WindowsBashProcess(proc.args, process, job, label, proc.pid)
    except BaseException:
        try:
            if process is not None:
                _winapi.CloseHandle(process)
        finally:
            _winapi.CloseHandle(job)
        raise
