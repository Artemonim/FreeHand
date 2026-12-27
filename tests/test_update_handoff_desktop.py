"""Desktop U5 lifecycle barrier tests running real main.js in a Node VM with real pulse files."""
from __future__ import annotations

import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import threading
import uuid

import pytest

from freehand import update_admission


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tests" / "desktop_update_handoff.js"
NODE = shutil.which("node")
WINDOWS = os.name == "nt"
pytestmark = pytest.mark.skipif(NODE is None, reason="Node runtime required")


class NodeSession:
    def __init__(self, profile: Path, monkeypatch):
        self.profile = profile
        profile.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("USERPROFILE", str(profile))
        monkeypatch.setenv("HOME", str(profile))
        env = {k: v for k, v in os.environ.items() if not k.startswith("FREEHAND_")}
        env["USERPROFILE"] = str(profile)
        env["HOME"] = str(profile)
        self.proc = subprocess.Popen(
            [str(NODE), str(SCRIPT), "session", str(profile)],
            cwd=str(profile), env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8", bufsize=1,
        )
        self.lines: queue.Queue[str] = queue.Queue()
        self.stderr: list[str] = []
        self._threads = [
            threading.Thread(target=self._pump, args=(self.proc.stdout, self.lines), daemon=True),
            threading.Thread(target=self._pump, args=(self.proc.stderr, self.stderr), daemon=True),
        ]
        for thread in self._threads:
            thread.start()
        ready = self._read()
        assert ready.get("ready") is True, ready
        self.initial = ready["state"]

    @staticmethod
    def _pump(stream, sink) -> None:
        try:
            for line in stream:
                if isinstance(sink, queue.Queue):
                    sink.put(line)
                else:
                    sink.append(line)
        except (ValueError, OSError):
            pass

    def _read(self) -> dict:
        try:
            line = self.lines.get(timeout=20)
        except queue.Empty:
            raise AssertionError(f"Node VM timed out; stderr={''.join(self.stderr)[-2000:]}") from None
        payload = json.loads(line)
        if "ok" in payload and payload["ok"] is False:
            raise AssertionError(f"Node VM command failed: {payload['error']}")
        return payload

    def cmd(self, name: str, **fields) -> dict:
        self.proc.stdin.write(json.dumps({"cmd": name, **fields}) + "\n")
        self.proc.stdin.flush()
        return self._read()["result"]

    def close(self) -> None:
        if self.proc.poll() is None:
            try:
                self.proc.stdin.close()
                self.proc.wait(timeout=10)
            except (subprocess.TimeoutExpired, BrokenPipeError):
                self.proc.kill()
                self.proc.wait(timeout=10)
        for stream in (self.proc.stdout, self.proc.stderr):
            if stream:
                stream.close()


@pytest.fixture()
def session_factory(tmp_path, monkeypatch):
    sessions = []

    def make(index: int = 0):
        session = NodeSession(tmp_path / f"profile-{index}", monkeypatch)
        sessions.append(session)
        return session

    yield make
    for session in sessions:
        session.close()


def _confirm_attempt(session: NodeSession, marker: str = "a") -> tuple[str, dict]:
    message = f"{marker * 32} 777"
    after_initial = session.cmd("write_pulse", content=message)
    assert after_initial["pulse"] == message
    ready = session.cmd("poll")
    assert ready["pulse"] == message + " ready" and ready["enabled"] is False
    session.cmd("append_pulse", suffix=" check")
    confirmed = session.cmd("poll")
    assert confirmed["pulse"] == message + " ready check ready" and confirmed["enabled"] is False
    return message, confirmed


@pytest.mark.skipif(not WINDOWS, reason="Windows sharing violation semantics")
def test_idle_confirm_and_real_ebusy_quit(session_factory):
    session = session_factory()
    assert session.initial["enabled"] is True and session.initial["watchers"] >= 1
    message, _ = _confirm_attempt(session)
    assert session.initial["exits"] == []

    # Python holds a real Windows no-share handle; Node openSync must report EBUSY and Desktop quits.
    with update_admission.exclusive():
        session.cmd("append_pulse", suffix=" quit")
        result = session.cmd("poll")
    assert result["quits"] == 1 and result["exits"] == []
    assert result["pulse"] == message + " ready check ready quit"


def test_quit_refuses_without_gate_with_non_ebusy_or_when_pulse_changes(session_factory):
    session = session_factory()
    # No exclusive gate: openSync succeeds, so Desktop must refuse rather than quit.
    _confirm_attempt(session, "b")
    session.cmd("append_pulse", suffix=" quit")
    result = session.cmd("poll")
    assert result["quits"] == 0 and result["enabled"] is True and result["pulse"].endswith(" refused")

    # Non-EBUSY open failure cannot be mistaken for proof that the worker holds admission.
    _confirm_attempt(session, "c")
    session.cmd("lock_error", code="EACCES")
    session.cmd("append_pulse", suffix=" quit")
    result = session.cmd("poll")
    assert result["quits"] == 0 and result["enabled"] is True and result["pulse"].endswith(" refused")
    session.cmd("lock_error", code=None)

    # EBUSY alone is insufficient when the pulse content changes concurrently.
    _confirm_attempt(session, "d")
    session.cmd("lock_error", code="EBUSY", mutatePulse=True)
    session.cmd("append_pulse", suffix=" quit")
    result = session.cmd("poll")
    session.cmd("lock_error", code=None)
    assert result["quits"] == 0 and result["enabled"] is True


@pytest.mark.parametrize(
    "values,expected_reply",
    [
        ({"sending": True, "dialogOpen": True}, "busy"),  # needs_trust modal with pending send
        ({"sending": True}, "busy"),
        ({"attachmentCount": 2}, "busy"),  # slow/unresolved attachment read
        ({"overview": None}, "busy"),
        ({"readyState": "loading"}, "busy"),
        ({"inert": True}, "busy"),
        ({"contenteditable": True}, "busy"),
        ({"loadingSession": "session-loading"}, "busy"),
        ({"replaying": True}, "busy"),
        ({"missingSavedState": True}, "refused"),
    ],
)
def test_busy_renderer_states_keep_window_enabled_and_retryable(session_factory, values: dict, expected_reply: str):
    session = session_factory()
    session.cmd("set_renderer", values={
        "draftText": "unsent draft with attachments", "draftImages": [{"name": "kept.png"}], **values,
    })
    flush_before = session.cmd("inspect")["flushCalls"]
    message = uuid.uuid4().hex + " 777"
    session.cmd("write_pulse", content=message)
    result = session.cmd("poll")
    assert result["pulse"] == message + " " + expected_reply
    assert result["enabled"] is True and False not in result["enabledCalls"]
    assert result["flushCalls"] == flush_before
    assert result["inputValue"] == "unsent draft with attachments" and result["quits"] == 0

    # Recovery without restart: once the user resolves the state, a fresh attempt gets ready.
    session.cmd("set_renderer", values={
        "sending": False, "dialogOpen": False, "attachmentCount": 0, "overview": {"ok": True},
        "readyState": "complete", "inert": False, "contenteditable": False, "loadingSession": None,
        "replaying": False, "missingSavedState": False,
    })
    session.cmd("set_ping", values={"pid": 777, "busy": False, "warming": False, "settling": False})
    second = uuid.uuid4().hex + " 777"
    session.cmd("write_pulse", content=second)
    recovered = session.cmd("poll")
    assert recovered["pulse"] == second + " ready" and recovered["enabled"] is False


@pytest.mark.parametrize(
    "values",
    [{"flushResult": False}, {"storageError": "synthetic-storage-error"},
     {"mirrorWrite": False}, {"draftsTouchedCount": 1}],
)
def test_storage_failures_return_unsaved_and_reenable_window(session_factory, values: dict):
    session = session_factory()
    session.cmd("set_renderer", values=values)
    message = uuid.uuid4().hex + " 777"
    session.cmd("write_pulse", content=message)
    result = session.cmd("poll")
    assert result["pulse"] == message + " unsaved"
    assert result["enabled"] is True and result["quits"] == 0


@pytest.mark.parametrize(
    "ping",
    [{"pid": 999, "admission": 1}, {"pid": 777, "admission": 0},
     {"pid": 777, "admission": 1, "busy": True}, {"pid": 777, "admission": 1, "warming": True},
     {"pid": 777, "admission": 1, "settling": True}],
)
def test_ping_identity_and_activity_gate_desktop_ack(session_factory, ping: dict):
    session = session_factory()
    session.cmd("set_ping", values=ping)
    message = uuid.uuid4().hex + " 777"
    session.cmd("write_pulse", content=message)
    result = session.cmd("poll")
    refused = ping["pid"] != 777 or ping["admission"] != 1
    expected = "refused" if refused else "busy"
    assert result["pulse"] == f"{message} {expected}" and result["enabled"] is True and result["quits"] == 0


def test_confirm_rechecks_idle_and_cancellation_restores_input(session_factory):
    session = session_factory()
    message = uuid.uuid4().hex + " 777"
    session.cmd("write_pulse", content=message)
    assert session.cmd("poll")["enabled"] is False
    # A send begins between the first ACK and exclusive gate check: confirm refuses and re-enables input.
    session.cmd("set_renderer", values={"sending": True})
    session.cmd("append_pulse", suffix=" check")
    confirmed = session.cmd("poll")
    assert confirmed["pulse"] == message + " ready check busy" and confirmed["enabled"] is True
    assert confirmed["quits"] == 0

    # A new clean attempt reaches ready; worker withdrawal removes pulse (ENOENT) and input is restored.
    session.cmd("set_renderer", values={"sending": False})
    message2 = uuid.uuid4().hex + " 777"
    session.cmd("write_pulse", content=message2)
    assert session.cmd("poll")["enabled"] is False
    session.cmd("delete_pulse")
    cancelled = session.cmd("poll")
    assert cancelled["enabled"] is True and cancelled["pulse"] is None and cancelled["quits"] == 0


def test_hung_renderer_main_timer_releases_and_late_flush_cannot_ack(session_factory):
    session = session_factory()
    session.cmd("set_renderer", values={"deferFlush": True})
    message = uuid.uuid4().hex + " 777"
    session.cmd("write_pulse", content=message)
    stuck = session.cmd("poll")
    assert stuck["enabled"] is False and stuck["pulse"] == message

    expired = session.cmd("fire_hold_timeout")
    assert expired["enabled"] is True and expired["pulse"] == message and expired["quits"] == 0
    # The renderer eventually finishes its flush after timeout; stale promise resolution cannot write ready.
    late = session.cmd("resolve_flushes", value=True)
    assert late["enabled"] is True and late["pulse"] == message and late["quits"] == 0


def test_late_old_attempt_flush_cannot_confirm_new_attempt_or_change_window(session_factory):
    session = session_factory()
    session.cmd("set_renderer", values={"deferFlush": True})
    first = uuid.uuid4().hex + " 777"
    session.cmd("write_pulse", content=first)
    assert session.cmd("poll")["enabled"] is False

    # Renderer becomes unresponsive: main process releases pause without needing renderer cooperation.
    crashed = session.cmd("renderer_event", event="render-process-gone")
    assert crashed["enabled"] is True and crashed["pulse"] == first + " refused"

    # New attempt for another challenge completes normally while old flush promise is still pending.
    session.cmd("set_renderer", values={"deferFlush": False})
    second = uuid.uuid4().hex + " 777"
    session.cmd("write_pulse", content=second)
    second_ready = session.cmd("poll")
    assert second_ready["pulse"] == second + " ready" and second_ready["enabled"] is False

    after_late = session.cmd("resolve_flushes", value=True)
    assert after_late["pulse"] == second + " ready" and after_late["enabled"] is False and after_late["quits"] == 0


def test_window_inert_or_navigation_loading_change_releases_hold(session_factory):
    session = session_factory()
    message = uuid.uuid4().hex + " 777"
    session.cmd("write_pulse", content=message)
    assert session.cmd("poll")["enabled"] is False
    # did-start-loading invalidates updateBound; main poll observes mismatch and restores input.
    session.cmd("renderer_event", event="did-start-loading")
    released = session.cmd("poll")
    assert released["enabled"] is True and released["quits"] == 0


def _startup_run(profile: Path, mode: str) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("FREEHAND_")}
    env.update(USERPROFILE=str(profile), HOME=str(profile))
    proc = subprocess.run(
        [str(NODE), str(SCRIPT), "startup", str(profile), mode], cwd=str(profile), env=env,
        capture_output=True, text=True, encoding="utf-8", timeout=30,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return json.loads(proc.stdout.strip())


@pytest.mark.skipif(not WINDOWS, reason="Windows sharing violation semantics")
def test_desktop_startup_admission_gate_exit_75_and_recovery(tmp_path, monkeypatch):
    profile = tmp_path / "startup-profile"
    profile.mkdir()
    monkeypatch.setenv("USERPROFILE", str(profile))
    monkeypatch.setenv("HOME", str(profile))
    with update_admission.exclusive():
        locked = _startup_run(profile, "gate")
    assert locked["exits"] == [75] and locked["quits"] == 0 and locked["singleLockCalls"] == 0
    assert locked["watchers"] == 0

    # After the updater releases admission, startup is admitted normally.
    released = _startup_run(profile, "gate")
    assert released["exits"] == [] and released["singleLockCalls"] == 1 and released["watchers"] == 1
    # Ordinary single-instance denial behavior is unchanged.
    denied = _startup_run(profile, "single-lock-deny")
    assert denied["quits"] == 1 and denied["exits"] == []
    # Worker-triggered restart failure exits nonzero without an interactive recovery dialog.
    restart_failed = _startup_run(profile, "restart-fail")
    assert restart_failed["exits"] == [1] and restart_failed["dialogCount"] == 0
