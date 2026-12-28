"""The desktop app's background server: reused while it runs, replaced when idle and out of date, ended when idle."""
from __future__ import annotations

import errno
import http.client
import json
import os
from pathlib import Path
import signal
import threading
import time
import urllib.error
import urllib.request

import pytest

from freehand import __version__, daemon
from freehand.runtime import shellenv


@pytest.fixture(autouse=True)
def clean_mode_env(monkeypatch):
    """Keep delegated-session guards and vanilla mode out of daemon mode checks."""
    for key in (shellenv.ENV_VANILLA, shellenv.ENV_DISABLE_TOOLS, shellenv.ENV_DISABLE_SUBAGENT):
        monkeypatch.delenv(key, raising=False)


def stop(state, request):
    try:
        if os.name == "nt" and state:
            request(state, "/api/shutdown", {})
        else:
            os.kill(state["pid"], 15)
    except (ProcessLookupError, TypeError, KeyError, http.client.HTTPException):
        pass


@pytest.mark.parametrize("truncated_shutdown", [False, True])
def test_a_background_server_is_started_reused_and_replaced_by_a_newer_build(
    tmp_path, monkeypatch, truncated_shutdown
):
    original_call = daemon._call

    def call(state, path, *args, **kwargs):
        result = original_call(state, path, *args, **kwargs)
        if path == "/api/shutdown" and truncated_shutdown:
            raise http.client.IncompleteRead(b"", 12)
        return result

    monkeypatch.setattr(daemon, "_call", call)
    monkeypatch.setenv("FREEHAND_WEB_BUILD", "build-a")
    first = daemon.ensure(tmp_path)
    state = daemon.read_state()
    try:
        assert first["reused"] is False and state["build"] == "build-a"
        if os.name != "nt":
            assert oct(daemon.state_path().stat().st_mode)[-3:] == "600"       # it holds the token
        if daemon.ensure(tmp_path) != {**first, "reused": True}:
            pytest.fail("Reopening Freehand should reuse the same server.")
        assert daemon.ping(state)["busy"] is False
        monkeypatch.setenv("FREEHAND_WEB_BUILD", "build-b")                     # an update, while it is idle
        second = daemon.ensure(tmp_path)
        if second["reused"] or second["url"] == first["url"]:
            pytest.fail("An idle server should be replaced by the newer build.")
        assert daemon.ping(state) is None and daemon.read_state()["build"] == "build-b"
    finally:
        stop(daemon.read_state() or {}, original_call)


def test_an_out_of_date_server_that_is_working_is_kept(monkeypatch):
    state = {"url": "http://127.0.0.1:1/?token=t", "token": "t"}
    monkeypatch.setattr(daemon, "read_state", lambda: state)
    monkeypatch.setattr(daemon, "ping", lambda s: {"build": "old", "busy": True, "version": "0.1"})
    monkeypatch.setattr(daemon, "_call", lambda *a, **k: (_ for _ in ()).throw(AssertionError("asked to stop")))
    assert daemon.ensure(__import__("pathlib").Path(".")) == {"url": state["url"], "version": "0.1", "reused": True,
                                                              "stale": True}


def test_an_idle_background_server_ends_and_says_so(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEHAND_WEB_IDLE_S", "1")
    monkeypatch.setenv("FREEHAND_WEB_BUILD", "idle-test")
    daemon.ensure(tmp_path)
    state = daemon.read_state()
    end = time.time() + 10
    while time.time() < end and daemon.read_state() is not None:
        time.sleep(0.2)
    assert daemon.read_state() is None and daemon.ping(state) is None
    assert json.loads(json.dumps(state))["pid"]


def test_ping_treats_an_incomplete_response_as_unavailable(monkeypatch):
    def incomplete(*args, **kwargs):
        raise http.client.IncompleteRead(b"", 12)

    monkeypatch.setattr(daemon, "_call", incomplete)
    assert daemon.ping({}) is None


@pytest.mark.parametrize("status", [409, 403, 500])
def test_a_refused_shutdown_never_starts_a_second_server(tmp_path, monkeypatch, status):
    state = {"url": "http://127.0.0.1:1/?token=t", "token": "t"}
    monkeypatch.setattr(daemon, "read_state", lambda: state)
    monkeypatch.setattr(daemon, "ping", lambda s: {"build": "old", "busy": False, "version": "0.1"})

    def refuse(state, path, body):
        assert path == "/api/shutdown"
        raise urllib.error.HTTPError(state["url"], status, "Refused", {}, None)

    def no_start(*args, **kwargs):
        pytest.fail("must not start a second server when the old one refused to stop")

    monkeypatch.setattr(daemon, "_call", refuse)
    monkeypatch.setattr(daemon.subprocess, "Popen", no_start)
    if status == 409:
        assert daemon.ensure(tmp_path) == {"url": state["url"], "version": "0.1", "reused": True, "stale": True}
    else:
        with pytest.raises(urllib.error.HTTPError) as error:
            daemon.ensure(tmp_path)
        assert error.value.code == status


@pytest.mark.parametrize("recorded,environment,ok", [
    pytest.param({}, {shellenv.ENV_VANILLA: "1"}, False, id="legacy-vs-vanilla"),
    pytest.param({"vanilla": True}, {}, False, id="vanilla-running-vs-default"),
    pytest.param({"no_tools": True, "no_subagent": True}, {}, False, id="no-tools-running-vs-default"),
    pytest.param({"no_tools": False, "no_subagent": True}, {shellenv.ENV_DISABLE_TOOLS: "1"}, False,
                 id="no-subagent-vs-no-tools"),
    pytest.param({"no_tools": True, "no_subagent": True}, {shellenv.ENV_DISABLE_TOOLS: "1"}, True,
                 id="no-tools-equivalent"),
    pytest.param({}, {}, True, id="legacy-default"),
    pytest.param({"vanilla": True}, {shellenv.ENV_VANILLA: "1"}, True, id="vanilla-matching"),
])
def test_ensure_rejects_different_mode_without_shutdown_or_state_rewrite(
        tmp_path, monkeypatch, recorded, environment, ok):
    """Reusing a server with a different tool mode must fail before any endpoint call or state rewrite."""
    url = "http://127.0.0.1:1/?token=fixture"
    state = {"url": url, "token": "fixture", "pid": 1, "build": daemon.build_id(), "version": "test",
             **recorded}
    path = daemon.state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state), encoding="utf-8")
    before = path.read_bytes()
    for key, value in environment.items():
        monkeypatch.setenv(key, value)
    calls = []
    monkeypatch.setattr(daemon, "_call", lambda *args, **kwargs: calls.append(args))
    monkeypatch.setattr(daemon.subprocess, "Popen", lambda *a, **k: pytest.fail("must not start a server"))
    monkeypatch.setattr(daemon, "ping", lambda s: {"build": daemon.build_id(), "busy": False, "version": "test"})
    if ok:
        assert daemon.ensure(tmp_path) == {"url": url, "version": __version__, "reused": True, "stale": False}
    else:
        with pytest.raises(RuntimeError):
            daemon.ensure(tmp_path)
    assert calls == []
    assert path.read_bytes() == before


def test_ensure_checks_mode_of_server_discovered_after_spawn(tmp_path, monkeypatch):
    """A server first discovered after launch must also match the requested mode instead of being reused."""
    started, calls = [], []
    snapshot = {}

    def start(*args, **kwargs):
        started.append((args, kwargs))
        state = {"url": "http://127.0.0.1:1/?token=fixture", "token": "fixture", "pid": 1,
                 "build": daemon.build_id(), "version": "test", "vanilla": True, "no_tools": False,
                 "no_subagent": False}
        daemon.state_path().write_text(json.dumps(state), encoding="utf-8")
        snapshot["bytes"] = daemon.state_path().read_bytes()

    monkeypatch.setattr(daemon.subprocess, "Popen", start)
    monkeypatch.setattr(daemon, "_call", lambda *args, **kwargs: calls.append(args))
    monkeypatch.setattr(daemon, "ping", lambda s: {"build": daemon.build_id(), "busy": False, "version": "test"})
    with pytest.raises(RuntimeError):
        daemon.ensure(tmp_path)
    assert len(started) == 1
    assert calls == []
    assert daemon.state_path().read_bytes() == snapshot["bytes"]


def stop_background_server():
    state = daemon.read_state()
    if not state:
        return
    try:
        if os.name == "nt":
            daemon._call(state, "/api/shutdown", {})
        else:
            os.kill(state["pid"], signal.SIGTERM)
    except (OSError, KeyError, TypeError, http.client.HTTPException, urllib.error.URLError):
        pass
    end = time.time() + 20
    while time.time() < end and daemon.read_state() is not None:
        time.sleep(0.1)


def test_background_server_records_mode_and_reuses_only_matching_requests(
        tmp_path, isolated_home, monkeypatch):
    """A real background server records its tool mode and only reuses requests that match that mode."""
    monkeypatch.setenv("FREEHAND_WEB_BUILD", "daemon-mode-test")
    first = daemon.ensure(tmp_path)
    state = daemon.read_state()
    try:
        assert state is not None and first["reused"] is False and state["build"] == "daemon-mode-test"
        assert state["vanilla"] is False and state["no_tools"] is False and state["no_subagent"] is False
        assert daemon.ensure(tmp_path) == {**first, "reused": True}
        before = daemon.state_path().read_bytes()
        monkeypatch.setenv(shellenv.ENV_VANILLA, "1")
        with pytest.raises(RuntimeError):
            daemon.ensure(tmp_path)
        assert daemon.ping(state) is not None
        assert daemon.state_path().read_bytes() == before
        monkeypatch.delenv(shellenv.ENV_VANILLA)
        again = daemon.ensure(tmp_path)
        assert again["reused"] is True and again["url"] == first["url"]
    finally:
        stop_background_server()


@pytest.mark.skipif(os.name != "nt", reason="Windows console flags")
def test_the_windows_background_server_gets_a_hidden_console(tmp_path, monkeypatch):
    # Without a console of its own, every console program the server runs (git on each Git panel refresh) would
    # open a window of its own that flashes and takes the focus.
    import subprocess
    calls, states = [], iter([None])
    monkeypatch.setattr(daemon, "read_state", lambda: next(states, {"build": daemon.build_id(), "url": "u"}))
    monkeypatch.setattr(daemon, "ping", lambda s: {})
    monkeypatch.setattr(daemon.subprocess, "Popen", lambda *a, **k: calls.append(k))
    assert daemon.ensure(tmp_path)["reused"] is False
    flags = calls[0]["creationflags"]
    assert flags & subprocess.CREATE_NO_WINDOW and flags & subprocess.CREATE_NEW_PROCESS_GROUP
    assert not flags & subprocess.DETACHED_PROCESS

class _DaemonFakeClock:
    """Advance virtual retry time without wall-clock sleeps."""

    def __init__(self):
        self.now = 500.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        assert seconds > 0
        self.sleeps.append(seconds)
        self.now += seconds

    def time(self):
        return time.time()


class _DaemonOsProxy:
    """Override only os.name for retry branch checks without mutating the global os module."""

    def __init__(self, name):
        self.name = name

    def __getattr__(self, key):
        return getattr(os, key)


class _JsonHttpResponse:
    """Context-managed HTTP response body served by the urllib boundary."""

    def __init__(self, payload):
        self.payload = json.dumps(payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self.payload


def _denial(winerror=32, err=errno.EACCES):
    exc = PermissionError(err, "simulated file access conflict")
    exc.winerror = winerror
    return exc


def _run_serve(tmp_path, monkeypatch, on_http):
    """Run real daemon.serve() with the real loopback HTTP server and a scripted serve_forever boundary."""
    import socketserver

    class _IdleWatcherThread:
        # * The idle watcher has its own 30s sleep loop; keep it from spinning on the virtual retry clock.
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            pass

    real_thread = threading.Thread

    def thread_factory(*args, **kwargs):
        if kwargs.get("name") == "freehand-idle":
            return _IdleWatcherThread()
        return real_thread(*args, **kwargs)

    def serve_forever(httpd, *args, **kwargs):
        on_http(httpd, httpd.RequestHandlerClass.hub)

    previous_sigterm = signal.getsignal(signal.SIGTERM)
    monkeypatch.setattr(socketserver.BaseServer, "serve_forever", serve_forever)
    monkeypatch.setattr(threading, "Thread", thread_factory)
    try:
        return daemon.serve(tmp_path)
    finally:
        signal.signal(signal.SIGTERM, previous_sigterm)


@pytest.mark.parametrize("winerror,err", [
    (5, errno.EACCES),
    (32, errno.EACCES),
    (33, errno.EACCES),
    (None, errno.EACCES),
])
def test_read_state_recovers_after_transient_windows_read_denials(
    isolated_home, monkeypatch, winerror, err
):
    """Transient WinError 5/32/33 or bare EACCES must not be mistaken for a missing server."""
    clock = _DaemonFakeClock()
    monkeypatch.setattr(daemon, "time", clock)
    monkeypatch.setattr(daemon, "os", _DaemonOsProxy("nt"))
    expected = {"url": "http://127.0.0.1:9/?token=t", "token": "t", "pid": 777}
    path = daemon.state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(expected), encoding="utf-8")
    real_read = Path.read_text
    failures = 0

    def flaky_read(self, *args, **kwargs):
        nonlocal failures
        if self == path and failures < 3:
            failures += 1
            raise _denial(winerror, err)
        return real_read(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", flaky_read)
    assert daemon.read_state() == expected
    assert 0 < clock.now - 500.0 <= 1.05


def test_read_state_persistent_denial_raises_within_bounded_budget(isolated_home, monkeypatch):
    """A state file that stays locked past the brief budget must raise, never return None."""
    clock = _DaemonFakeClock()
    monkeypatch.setattr(daemon, "time", clock)
    monkeypatch.setattr(daemon, "os", _DaemonOsProxy("nt"))
    path = daemon.state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {"url": "http://127.0.0.1:9/?token=t", "token": "t", "pid": 888}
    path.write_text(json.dumps(record), encoding="utf-8")
    real_read = Path.read_text

    def denied_read(self, *args, **kwargs):
        if self == path:
            raise _denial(32, errno.EACCES)
        return real_read(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", denied_read)
    with pytest.raises(PermissionError):
        daemon.read_state()
    assert 0.9 <= clock.now - 500.0 <= 1.05
    assert json.loads(real_read(path, encoding="utf-8")) == record


@pytest.mark.parametrize("exc_factory", [
    lambda: _denial(87, errno.EACCES),          # WinError 87 is not a sharing retry code, even with EACCES
    lambda: _denial(None, errno.EPERM),         # EPERM without a retry WinError is not a sharing conflict
    lambda: OSError(errno.EBADF, "bad fd"),     # non-permission filesystem failure
])
def test_read_state_propagates_unrelated_errors_without_retry(isolated_home, monkeypatch, exc_factory):
    """Non-retryable failures must surface immediately without advancing the retry budget."""
    clock = _DaemonFakeClock()
    monkeypatch.setattr(daemon, "time", clock)
    monkeypatch.setattr(daemon, "os", _DaemonOsProxy("nt"))
    path = daemon.state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"url": "u", "token": "t"}', encoding="utf-8")
    real_read = Path.read_text

    def failing_read(self, *args, **kwargs):
        if self == path:
            raise exc_factory()
        return real_read(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", failing_read)
    with pytest.raises(OSError):
        daemon.read_state()
    assert clock.now == 500.0 and clock.sleeps == []


def test_read_state_does_not_retry_permission_denials_off_windows(isolated_home, monkeypatch):
    """Public read_state must propagate a PermissionError immediately when os.name is not nt."""
    clock = _DaemonFakeClock()
    monkeypatch.setattr(daemon, "time", clock)
    monkeypatch.setattr(daemon, "os", _DaemonOsProxy("posix"))
    path = daemon.state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"url": "http://127.0.0.1:9/?token=t", "token": "t"}', encoding="utf-8")
    real_read = Path.read_text

    def denied_read(self, *args, **kwargs):
        if self == path:
            raise _denial(32, errno.EACCES)
        return real_read(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", denied_read)
    with pytest.raises(PermissionError):
        daemon.read_state()
    assert clock.now == 500.0 and clock.sleeps == []


def test_read_state_missing_or_corrupt_file_is_none_without_retry(isolated_home, monkeypatch):
    clock = _DaemonFakeClock()
    monkeypatch.setattr(daemon, "time", clock)
    path = daemon.state_path()
    assert daemon.read_state() is None
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{broken", encoding="utf-8")
    assert daemon.read_state() is None
    assert clock.sleeps == []


def test_ensure_reuses_other_pid_server_after_transient_read_denial_without_spawning(
    tmp_path, isolated_home, monkeypatch
):
    """Transient web.json read denial followed by a valid record must reuse, never duplicate the server."""
    clock = _DaemonFakeClock()
    monkeypatch.setattr(daemon, "time", clock)
    monkeypatch.setattr(daemon, "os", _DaemonOsProxy("nt"))
    build = "transient-retry-build"
    monkeypatch.setenv("FREEHAND_WEB_BUILD", build)
    path = daemon.state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "url": "http://127.0.0.1:9/?token=t", "token": "t", "pid": 424242, "build": build,
        "version": __version__, "vanilla": False, "no_tools": False, "no_subagent": False,
    }
    raw = json.dumps(record).encode()
    path.write_bytes(raw)
    real_read = Path.read_text
    failures = 0

    def flaky_read(self, *args, **kwargs):
        nonlocal failures
        if self == path and failures < 2:
            failures += 1
            raise _denial(33, errno.EACCES)
        return real_read(self, *args, **kwargs)

    http_requests = []

    def fake_urlopen(request, timeout=None):
        http_requests.append((request.get_method(), request.full_url, request.headers.get("Authorization")))
        return _JsonHttpResponse({"build": build, "busy": False, "version": __version__})

    monkeypatch.setattr(Path, "read_text", flaky_read)
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(
        daemon.subprocess, "Popen", lambda *a, **k: pytest.fail("must not spawn a duplicate server")
    )
    assert daemon.ensure(tmp_path) == {
        "url": record["url"], "version": __version__, "reused": True, "stale": False,
    }
    assert http_requests and all(method == "GET" for method, _, _ in http_requests)
    assert all(token == "Bearer t" for _, _, token in http_requests)
    assert path.read_bytes() == raw and 0 < clock.now - 500.0 <= 1.05


def test_ensure_persistent_state_denial_never_starts_duplicate_and_keeps_record(
    tmp_path, isolated_home, monkeypatch
):
    """Persistent web.json access denial in ensure() must raise instead of starting a second server."""
    clock = _DaemonFakeClock()
    monkeypatch.setattr(daemon, "time", clock)
    monkeypatch.setattr(daemon, "os", _DaemonOsProxy("nt"))
    path = daemon.state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {"url": "http://127.0.0.1:9/?token=t", "token": "t", "pid": 31337, "build": "other"}
    raw = json.dumps(record).encode()
    path.write_bytes(raw)
    real_read = Path.read_text

    def denied_read(self, *args, **kwargs):
        if self == path:
            raise _denial(5, errno.EACCES)
        return real_read(self, *args, **kwargs)

    def forbidden_http(*args, **kwargs):
        pytest.fail("must not ping an unreadable record")

    monkeypatch.setattr(Path, "read_text", denied_read)
    monkeypatch.setattr(urllib.request, "urlopen", forbidden_http)
    monkeypatch.setattr(
        daemon.subprocess, "Popen", lambda *a, **k: pytest.fail("must not start a duplicate server")
    )
    with pytest.raises(PermissionError):
        daemon.ensure(tmp_path)
    assert 0.9 <= clock.now - 500.0 <= 1.05
    assert path.read_bytes() == raw


def test_serve_shutdown_removes_web_json_after_transient_unlink_denial(tmp_path, isolated_home, monkeypatch):
    """A locked web.json at server exit must still be cleaned up after brief sharing conflicts."""
    from freehand.runtime import filelock

    clock = _DaemonFakeClock()
    monkeypatch.setattr(daemon, "time", clock)
    monkeypatch.setattr(daemon, "os", _DaemonOsProxy("nt"))
    monkeypatch.setenv("FREEHAND_WEB_BUILD", "serve-unlink-test")
    path = daemon.state_path()
    real_unlink = Path.unlink
    failures = 0

    def flaky_unlink(self, *args, **kwargs):
        nonlocal failures
        if self == path and failures < 3:
            failures += 1
            raise _denial(32, errno.EACCES)
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", flaky_unlink)
    assert _run_serve(tmp_path, monkeypatch, lambda httpd, hub: None) == 0
    assert not path.exists() and 0 < clock.now - 500.0 <= 1.05
    with filelock.hold(path.with_suffix(".lock"), blocking=False):
        pass


def test_serve_shutdown_preserves_newer_record_of_another_pid(tmp_path, isolated_home, monkeypatch):
    """serve() cleanup must never unlink web.json once another PID owns the published record."""
    monkeypatch.setenv("FREEHAND_WEB_BUILD", "serve-other-pid-test")
    path = daemon.state_path()
    other = {"url": "http://127.0.0.1:9/?token=other", "token": "other", "pid": os.getpid() + 5000}
    raw = json.dumps(other).encode()

    def replace_owner(httpd, hub):
        path.write_bytes(raw)

    assert _run_serve(tmp_path, monkeypatch, replace_owner) == 0
    assert path.read_bytes() == raw


def test_serve_shutdown_persistent_unlink_denial_raises_and_releases_lock(
    tmp_path, isolated_home, monkeypatch
):
    """Persistent unlink denial must surface after the bounded budget without leaking the state lock."""
    from freehand.runtime import filelock

    clock = _DaemonFakeClock()
    monkeypatch.setattr(daemon, "time", clock)
    monkeypatch.setattr(daemon, "os", _DaemonOsProxy("nt"))
    monkeypatch.setenv("FREEHAND_WEB_BUILD", "serve-unlink-fail-test")
    path = daemon.state_path()
    real_unlink = Path.unlink

    def denied_unlink(self, *args, **kwargs):
        if self == path:
            raise _denial(5, errno.EACCES)
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", denied_unlink)
    with pytest.raises(PermissionError):
        _run_serve(tmp_path, monkeypatch, lambda httpd, hub: None)
    assert 0.9 <= clock.now - 500.0 <= 1.05
    assert path.exists()
    with filelock.hold(path.with_suffix(".lock"), blocking=False):
        pass
