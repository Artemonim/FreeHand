"""Lock-contention contracts for HandoffRig.task_registered polling against the fake bridge."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import uuid

import pytest

from freehand.runtime import filelock
import test_update_handoff_worker as _hw
from test_update_handoff_worker import HandoffRig
from waiting import wait_until

pwsh_shim = _hw.pwsh_shim  # Expose the imported session-scoped fixture under its fixture name.


@pytest.fixture
def rig(tmp_path, monkeypatch, pwsh_shim):
    value = HandoffRig(tmp_path, monkeypatch, pwsh_shim)
    yield value
    value.close()


def test_task_registered_completes_after_real_bridge_waits_for_state_lock(rig: HandoffRig):
    """A real bridge register blocked on state.lock must land once released, keeping prior tasks."""
    previous_id = uuid.uuid4().hex
    latest = uuid.uuid4().hex
    rig.update_state(tasks={previous_id: {"interpreter": "pythonw.exe", "cwd": str(rig.root), "started": 1}})

    staged_dir = Path(rig.profile) / ".freehand-update" / latest / "tools"
    staged_dir.mkdir(parents=True)
    (staged_dir / "update_handoff.py").write_text("# staged\n", encoding="utf-8")
    bridge_path = staged_dir / "bridge.ps1"
    bridge_script = rig.bdir / "fake_bridge.py"
    pythonw = Path(sys.executable).resolve().with_name("pythonw.exe")

    env = {k: v for k, v in rig.env.items() if k.upper() != "PYTHONPATH"}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    command = [
        str(pythonw if pythonw.is_file() else Path(sys.executable).resolve()),
        "-B",
        str(bridge_script),
        "--bridge",
        str(bridge_path),
        "-Operation",
        "register",
        "-RequestId",
        latest,
        "-Interpreter",
        str(pythonw),
    ]

    with filelock.hold(rig.state_lock):
        proc = subprocess.Popen(
            command,
            cwd=str(rig.root),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            # * While the lock is held, non-blocking probes report absence rather than blocking or failing.
            assert rig.task_registered(latest) is False
            assert rig.task_registered(previous_id) is False
            assert proc.poll() is None, "register bridge exited while state.lock was still held"
        except BaseException:
            proc.kill()
            proc.wait(timeout=10)
            raise

    # * Lock is now released: the real fake bridge can finish registration and the poller observes it.
    try:
        wait_until(lambda: rig.task_registered(latest), timeout=15, what="scheduler registration")
        out, err = proc.communicate(timeout=15)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
    assert proc.returncode == 0, (out, err)
    state = rig.read_state()
    assert set(state["tasks"]) == {previous_id, latest}
    assert state["tasks"][previous_id]["cwd"] == str(rig.root)


def test_task_registered_surfaces_read_errors_when_lock_free_and_skips_read_while_locked(
    rig: HandoffRig,
):
    """Lock contention returns False quietly, while an unreadable unlocked snapshot propagates its error."""
    rid = uuid.uuid4().hex
    (rig.bdir / "state.json").write_text("{partial-write", encoding="utf-8")
    with pytest.raises(ValueError):
        rig.task_registered(rid)

    # * Holding the same lock the writer/bridge uses suppresses reading even a corrupt snapshot.
    with filelock.hold(rig.state_lock):
        (rig.bdir / "state.json").write_text(
            json.dumps({"tasks": {rid: {"interpreter": "pythonw.exe"}}}), encoding="utf-8"
        )
        assert rig.task_registered(rid) is False
        (rig.bdir / "state.json").write_text("{partial-write", encoding="utf-8")
        assert rig.task_registered(rid) is False

    with pytest.raises(ValueError):
        rig.task_registered(rid)

    (rig.bdir / "state.json").write_text(
        json.dumps({"tasks": {rid: {"interpreter": "pythonw.exe"}}}), encoding="utf-8"
    )
    assert rig.task_registered(rid) is True
    assert rig.task_registered("other-request") is False
