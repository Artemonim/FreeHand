"""The terminal end-of-turn notification: real Interactive.notify and notify_sound with OS boundaries stubbed."""
from __future__ import annotations

import subprocess
import sys
import types
from pathlib import Path

import pytest
from prompt_toolkit.output import DummyOutput

from freehand import session, ui

SND_FILENAME = 0x00020000
SND_ASYNC = 0x0001
SND_NODEFAULT = 0x0002
PLAY_FLAGS = SND_FILENAME | SND_ASYNC | SND_NODEFAULT
SOUNDS = Path(ui.notify_sound.__file__).resolve().parent / "web"
DONE = SOUNDS / "notify-done.wav"
QUESTION = SOUNDS / "notify-question.wav"


@pytest.fixture()
def terminal_notify(tmp_path, monkeypatch, capsys):
    app = ui.Interactive(session.create(tmp_path, interactive=True), tmp_path, pt_output=DummyOutput())
    plays, osascript = [], []

    def fake_run(command, **kwargs):
        osascript.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, b"", b"")

    def install_winsound(error=None):
        module = types.ModuleType("winsound")
        module.SND_FILENAME = SND_FILENAME
        module.SND_ASYNC = SND_ASYNC
        module.SND_NODEFAULT = SND_NODEFAULT

        def play(path, flags):
            plays.append((Path(path).resolve(), flags))
            if error is not None:
                raise error
        module.PlaySound = play
        monkeypatch.setitem(sys.modules, "winsound", module)

    monkeypatch.setattr(ui.subprocess, "run", fake_run)

    def call(*, mode=None, platform="win32", elapsed=30, status="replied", audio="ok"):
        session.write_settings({} if mode is None else {"notify": mode})
        monkeypatch.setattr(sys, "platform", platform)
        plays.clear()
        osascript.clear()
        if audio == "ok":
            install_winsound()
        elif audio == "unavailable":
            monkeypatch.setitem(sys.modules, "winsound", None)
        elif audio == "runtime-error":
            install_winsound(RuntimeError("no audio device"))
        else:
            install_winsound(OSError("device unavailable"))
        capsys.readouterr()
        app.notify(elapsed, status)
        return capsys.readouterr().out, list(plays), list(osascript)
    return call


def test_terminal_notify_preserves_bell_default_off_and_30s_threshold(terminal_notify):
    out, plays, osa = terminal_notify(mode=None, platform="win32", elapsed=30)
    assert out == "\a" and plays == [] and osa == []
    out, plays, osa = terminal_notify(mode="bell", platform="win32", elapsed=30)
    assert out == "\a" and plays == [] and osa == []
    out, plays, osa = terminal_notify(mode="system", platform="win32", elapsed=29.9)
    assert out == "" and plays == [] and osa == []
    out, plays, osa = terminal_notify(mode="system", platform="win32", elapsed=30)
    assert out == "" and plays == [(DONE, PLAY_FLAGS)] and osa == []
    out, plays, osa = terminal_notify(mode="off", platform="win32", elapsed=60)
    assert out == "" and plays == [] and osa == []


def test_terminal_notify_windows_system_maps_outcome_and_falls_back_to_bell(terminal_notify):
    for status in ("replied", "done"):
        out, plays, _ = terminal_notify(mode="system", platform="win32", status=status)
        assert out == "" and plays == [(DONE, PLAY_FLAGS)]
    for status in ("error", "interrupted", "context_full", "stopped_refusal", "stopped_usage_limit"):
        out, plays, _ = terminal_notify(mode="system", platform="win32", status=status)
        assert out == "" and plays == [(QUESTION, PLAY_FLAGS)]

    cases = (("replied", DONE), ("error", QUESTION),
             ("stopped_refusal", QUESTION), ("stopped_usage_limit", QUESTION))
    for status, expected in cases:
        for audio in ("runtime-error", "os-error"):
            out, plays, _ = terminal_notify(mode="system", platform="win32", status=status, audio=audio)
            assert plays == [(expected, PLAY_FLAGS)]
            assert out == "\a" and out.count("\a") == 1
        out, plays, _ = terminal_notify(mode="system", platform="win32", status=status, audio="unavailable")
        assert plays == [] and out == "\a" and out.count("\a") == 1


def test_terminal_notify_preserves_macos_and_non_windows_branches(terminal_notify):
    out, plays, osa = terminal_notify(mode="system", platform="darwin", status="replied")
    assert out == "" and plays == [] and len(osa) == 1
    command, kwargs = osa[0]
    assert command[0] == "osascript" and "-e" in command
    assert kwargs.get("capture_output") is True and kwargs.get("timeout") == 5
    success_command = command

    out, plays, osa = terminal_notify(mode="system", platform="darwin", status="error")
    assert out == "" and plays == [] and len(osa) == 1
    failure_command = osa[0][0]
    assert failure_command[0] == "osascript" and "-e" in failure_command
    assert failure_command != success_command

    out, plays, osa = terminal_notify(mode="system", platform="linux", status="replied")
    assert out == "\a" and out.count("\a") == 1 and plays == [] and osa == []
