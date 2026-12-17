"""Windows turn-end WAV playback: real packaged assets with only winsound replaced at its boundary."""
from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

from freehand import notify_sound

SND_SYNC = 0x0000
SND_ASYNC = 0x0001
SND_NODEFAULT = 0x0002
SND_FILENAME = 0x00020000
WEB = Path(notify_sound.__file__).resolve().parent / "web"


def install_winsound(monkeypatch, calls, error=None):
    module = types.ModuleType("winsound")
    module.SND_SYNC = SND_SYNC
    module.SND_ASYNC = SND_ASYNC
    module.SND_NODEFAULT = SND_NODEFAULT
    module.SND_FILENAME = SND_FILENAME

    def play(path, flags):
        calls.append((path, flags))
        if error is not None:
            raise error
    module.PlaySound = play
    monkeypatch.setitem(sys.modules, "winsound", module)
    return module


@pytest.mark.parametrize(("ok", "name"), [(True, "notify-done.wav"), (False, "notify-question.wav")])
def test_play_turn_end_selects_packaged_wav_with_async_no_default_flags(monkeypatch, ok, name):
    calls = []
    module = install_winsound(monkeypatch, calls)
    monkeypatch.setattr(sys, "platform", "win32")

    assert notify_sound.play_turn_end(ok) is True
    assert len(calls) == 1
    path, flags = calls[0]
    asset = WEB / name
    assert Path(path).resolve() == asset.resolve()
    assert flags == module.SND_FILENAME | module.SND_ASYNC | module.SND_NODEFAULT
    assert flags & module.SND_ASYNC == module.SND_ASYNC
    assert flags != module.SND_SYNC

    for built in ("notify-done.wav", "notify-question.wav"):
        data = (WEB / built).read_bytes()
        assert data[:4] == b"RIFF" and data[8:12] == b"WAVE" and len(data) > 44


@pytest.mark.parametrize("ok", [True, False])
@pytest.mark.parametrize("scenario", ["linux", "darwin", "missing-asset", "import-blocked", "runtime-error",
                                      "os-error"])
def test_play_turn_end_returns_false_without_raising_on_failure_paths(monkeypatch, tmp_path, scenario, ok):
    calls = []
    error = None
    if scenario in ("linux", "darwin"):
        monkeypatch.setattr(sys, "platform", scenario)
        install_winsound(monkeypatch, calls)
    elif scenario == "missing-asset":
        monkeypatch.setattr(sys, "platform", "win32")
        install_winsound(monkeypatch, calls)
        monkeypatch.setattr(notify_sound, "__file__", str(tmp_path / "notify_sound.py"))
    elif scenario == "import-blocked":
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setitem(sys.modules, "winsound", None)
    else:
        monkeypatch.setattr(sys, "platform", "win32")
        error = RuntimeError("no audio device") if scenario == "runtime-error" else OSError("device unavailable")
        install_winsound(monkeypatch, calls, error)

    assert notify_sound.play_turn_end(ok) is False
    if scenario in ("linux", "darwin", "missing-asset", "import-blocked"):
        assert calls == []
    else:
        assert len(calls) == 1
