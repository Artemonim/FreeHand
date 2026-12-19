"""Server concurrency, watcher shutdown and history output I/O for chat switching."""
from __future__ import annotations

import json
import re
import threading
from pathlib import Path

import pytest

from freehand import control, export, server, session
from repl_driver import wait_until

_RealEvent = threading.Event


def _session(root: Path) -> Path:
    return session.create(root, interactive=True, web=True)


class _ObservedEvent(threading.Event):
    def __init__(self) -> None:
        super().__init__()
        self.waiters = 0

    def wait(self, timeout: float | None = None) -> bool:
        self.waiters += 1
        return super().wait(timeout)


class _ObservedOpening(server._Opening):
    def __init__(self) -> None:
        super().__init__()
        self.event = _ObservedEvent()


class _WatchStopEvent(_RealEvent):
    """Records every wait on the watcher stop signal and its outcome."""

    def __init__(self) -> None:
        super().__init__()
        self.entered = _RealEvent()
        self.results: list[bool] = []

    def wait(self, timeout: float | None = None) -> bool:
        self.entered.set()
        result = super().wait(timeout)
        self.results.append(result)
        return result


def test_hub_controller_is_non_blocking_single_flight_and_failure_safe(tmp_path, monkeypatch):
    hub = server.Hub(tmp_path)
    a = _session(tmp_path)
    b = _session(tmp_path)
    monkeypatch.setattr(server, "_Opening", _ObservedOpening)
    entered = threading.Event()
    release = threading.Event()
    real = server.Controller
    constructed: list[str] = []
    opened: dict[str, object] = {}

    class GatedController(real):
        def __init__(self, session_dir, cwd):
            constructed.append(session_dir.name)
            if session_dir.name == a.name:
                entered.set()
                assert release.wait(10)
            super().__init__(session_dir, cwd)

    monkeypatch.setattr(server, "Controller", GatedController)

    def fetch(key, sid):
        try:
            opened[key] = hub.controller(sid)
        except BaseException as exc:
            opened[f"{key}:error"] = exc

    first = threading.Thread(target=fetch, args=("a1", a.name))
    first.start()
    try:
        assert entered.wait(10)
        second = threading.Thread(target=fetch, args=("a2", a.name))
        second.start()
        wait_until(lambda: hub._opening[a.name].event.waiters >= 1, timeout=5,
                   what="the second caller to wait on the opening slot")
        other: dict[str, object] = {}

        def fetch_other() -> None:
            try:
                other["c"] = hub.controller(b.name)
            except BaseException as exc:
                other["error"] = exc

        other_thread = threading.Thread(target=fetch_other)
        other_thread.start()
        other_thread.join(5)
        if other_thread.is_alive():
            pytest.fail("hub.controller(B) blocked while A was opening")
        assert "error" not in other
        b_controller = other["c"]
        assert b_controller is hub.controllers[b.name]
        assert constructed.count(a.name) == 1
        assert "a1" not in opened and "a2" not in opened
        release.set()
        first.join(10)
        second.join(10)
        assert opened["a1"] is opened["a2"] is hub.controllers[a.name]
        assert constructed.count(a.name) == 1
        assert not hub._opening
        assert not hub._closing
    finally:
        release.set()
        first.join(10)
        for controller in list(hub.controllers.values()):
            controller.close()

    c = _session(tmp_path)
    attempts: list[str] = []
    gate = threading.Event()
    go = threading.Event()

    class FlakyController(real):
        def __init__(self, session_dir, cwd):
            attempts.append(session_dir.name)
            if session_dir.name == c.name and len(attempts) == 1:
                go.set()
                assert gate.wait(10)
                raise RuntimeError("constructor exploded")
            super().__init__(session_dir, cwd)

    monkeypatch.setattr(server, "Controller", FlakyController)
    results: dict[str, object] = {}

    def attempt(key):
        try:
            results[key] = hub.controller(c.name)
        except BaseException as exc:
            results[f"{key}:error"] = exc

    one = threading.Thread(target=attempt, args=("one",))
    one.start()
    try:
        assert go.wait(10)
        two = threading.Thread(target=attempt, args=("two",))
        two.start()
        wait_until(lambda: hub._opening[c.name].event.waiters >= 1, timeout=5,
                   what="the second caller to wait on the failed opening")
        gate.set()
        one.join(10)
        two.join(10)
        assert isinstance(results.get("one:error"), RuntimeError)
        assert isinstance(results.get("two:error"), RuntimeError)
        assert str(results["one:error"]) == "constructor exploded"
        assert results["one:error"] is results["two:error"]
        assert not hub._opening and c.name not in hub.controllers
        retry = hub.controller(c.name)
        assert retry is hub.controllers[c.name]
        retry.close()
    finally:
        gate.set()
        one.join(10)
        for controller in list(hub.controllers.values()):
            controller.close()


def test_deleting_a_session_never_hands_out_its_closed_controller(tmp_path):
    hub = server.Hub(tmp_path)
    folder = _session(tmp_path)
    controller = hub.controller(folder.name)
    closing = threading.Event()
    release = threading.Event()
    real_close = controller.close

    def gated_close() -> None:
        closing.set()
        assert release.wait(10)
        real_close()

    controller.close = gated_close
    events: list[dict] = []
    controller.listeners.append(events.append)
    removed: dict[str, object] = {}

    def remove() -> None:
        try:
            hub.remove(folder.name)
        except BaseException as exc:
            removed["error"] = exc

    worker = threading.Thread(target=remove)
    worker.start()
    try:
        assert closing.wait(10)
        assert controller.closed is True
        assert not folder.exists()
        assert controller in hub._closing
        with pytest.raises(server.ApiError) as caught:
            hub.controller(folder.name)
        assert caught.value.status == 404
        assert "error" not in removed and worker.is_alive()
    finally:
        release.set()
        worker.join(10)
    assert "error" not in removed
    assert [event.get("type") for event in events].count("deleted") == 1
    assert not hub._closing
    assert folder.name not in hub.controllers


def test_server_close_waits_for_a_controller_being_removed(tmp_path):
    httpd, hub = server.make_server(tmp_path, 0)
    folder = _session(tmp_path)
    controller = hub.controller(folder.name)
    release = threading.Event()
    removing = threading.Event()
    settled_or_waiting = threading.Event()
    real_wait = controller.wait_closed
    removed = threading.Event()
    closed = threading.Event()

    def remove() -> None:
        hub.remove(folder.name)
        removed.set()

    def shutdown() -> None:
        try:
            httpd.server_close()
        finally:
            closed.set()
            settled_or_waiting.set()

    worker = threading.Thread(target=remove)
    closer = threading.Thread(target=shutdown)

    def wait_closed() -> None:
        if threading.current_thread() is worker:
            removing.set()
        elif threading.current_thread() is closer:
            settled_or_waiting.set()
        assert release.wait(10)
        real_wait()

    controller.wait_closed = wait_closed
    try:
        worker.start()
        assert removing.wait(10)
        assert controller in hub._closing
        closer.start()
        assert settled_or_waiting.wait(10)
        assert hub.closed and not closed.is_set() and not removed.is_set()
        assert closer.is_alive()
    finally:
        release.set()
        worker.join(10)
        if closer.is_alive():
            closer.join(10)
    assert removed.is_set() and closed.is_set()
    assert not hub._closing
    assert folder.name not in hub.controllers


def test_server_close_waits_for_an_opening_slot_and_closes_unpublished_controller(tmp_path, monkeypatch):
    httpd, hub = server.make_server(tmp_path, 0)
    folder = _session(tmp_path)
    monkeypatch.setattr(server, "_Opening", _ObservedOpening)
    entered = threading.Event()
    release = threading.Event()
    instances: list[object] = []
    real = server.Controller

    class SlowController(real):
        def __init__(self, session_dir, cwd):
            instances.append(self)
            entered.set()
            assert release.wait(10)
            super().__init__(session_dir, cwd)

    monkeypatch.setattr(server, "Controller", SlowController)
    opener: dict[str, object] = {}

    def open_session() -> None:
        try:
            opener["controller"] = hub.controller(folder.name)
        except BaseException as exc:
            opener["error"] = exc

    opened = threading.Thread(target=open_session)
    closed = threading.Event()

    def shutdown() -> None:
        try:
            httpd.server_close()
        finally:
            closed.set()

    closer = threading.Thread(target=shutdown)
    try:
        opened.start()
        assert entered.wait(10)
        closer.start()
        wait_until(lambda: hub.closed and folder.name in hub._opening
                   and hub._opening[folder.name].event.waiters >= 1,
                   timeout=5, what="server close to wait on the opening slot")
        assert not closed.is_set() and closer.is_alive()
    finally:
        release.set()
        opened.join(10)
        closer.join(10)
    assert closed.is_set()
    assert isinstance(opener.get("error"), server.ApiError)
    assert opener["error"].status == 503
    assert "controller" not in opener
    assert len(instances) == 1
    unpublished = instances[0]
    assert unpublished.closed is True
    assert unpublished._watch_thread.is_alive() is False
    assert not hub.controllers and not hub._opening


def test_controller_close_stops_the_journal_watcher_promptly(tmp_path, monkeypatch):
    monkeypatch.setattr(control, "WATCH_EVERY_S", 30.0)
    folder = _session(tmp_path)
    with monkeypatch.context() as patch:
        patch.setattr(threading, "Event", _WatchStopEvent)
        controller = control.Controller(folder, tmp_path)
    try:
        stop = controller._watch_stop
        assert isinstance(stop, _WatchStopEvent)
        assert stop.entered.wait(10), "the watcher never waited on its stop signal"
        controller.close()
        controller._watch_thread.join(5)
        assert controller._watch_thread.is_alive() is False
        assert stop.results == [True]
    finally:
        if not controller.closed:
            controller.close()


def test_history_images_rewind_order_and_legacy_transcript_parity(tmp_path, monkeypatch):
    folder = _session(tmp_path)
    (folder / "images").mkdir()
    for number in range(1, 7):
        (folder / "images" / f"{number:04d}.png").write_bytes(b"image" + bytes([number]))
    full_answer = "A" * export.OLD_TEXT_CUT + "REST-OF-ANSWER"
    long_summary = "S" * 5000
    legacy_args = json.dumps({"summary": long_summary})
    lines = [
        {"ts": 1.0, "turn": 1, "kind": "user", "text": "first", "images": 2},
        {"ts": 1.5, "turn": 1, "kind": "user", "text": "queued", "queued": True, "images": 1},
        {"ts": 2.0, "turn": 1, "kind": "user", "text": "second", "images": 1},
        {"ts": 2.5, "turn": 1, "kind": "rewind", "users": 1},
        {"ts": 3.0, "turn": 2, "kind": "user", "text": "third", "images": 2},
        {"ts": 3.5, "turn": 2, "kind": "user", "text": "<context>shared context</context>", "context_only": True},
        {"ts": 4.0, "turn": 2, "kind": "assistant", "text": full_answer[:export.OLD_TEXT_CUT]},
        {"ts": 4.5, "turn": 2, "kind": "tool_call", "tool": "finish", "args": legacy_args[:3000], "call_id": "f1"},
    ]
    log = folder / "log"
    log.mkdir()
    (log / "journal.jsonl").write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    transcript = {"items": [
        {"role": "assistant", "content": [{"type": "output_text", "text": full_answer}]},
        {"type": "function_call", "call_id": "f1", "name": "finish", "arguments": legacy_args},
    ]}
    (folder / "transcript.json").write_text(json.dumps(transcript), encoding="utf-8")

    transcript_reads: list[str] = []
    real_read_text = Path.read_text
    real_read_bytes = Path.read_bytes
    real_open = Path.open

    def spy_read_text(self, *args, **kwargs):
        if self.name == "transcript.json":
            transcript_reads.append(str(self))
        return real_read_text(self, *args, **kwargs)

    def spy_read_bytes(self, *args, **kwargs):
        if self.name == "transcript.json":
            transcript_reads.append(str(self))
        return real_read_bytes(self, *args, **kwargs)

    def spy_open(self, *args, **kwargs):
        if self.name == "transcript.json":
            transcript_reads.append(str(self))
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", spy_read_text)
    monkeypatch.setattr(Path, "read_bytes", spy_read_bytes)
    monkeypatch.setattr(Path, "open", spy_open)

    timeline = list(export.timeline(folder))
    for entry in timeline:
        if entry["kind"] == "user":
            assert "pictures" not in entry

    history = control.history(folder)
    users = [entry for entry in history if entry["type"] == "user"]
    assert [entry["text"] for entry in users] == ["first", "queued", "third"]
    assert [entry.get("n") for entry in users] == [0, None, 1]
    assert users[0]["pictures"] == ["0001.png", "0002.png"]
    assert users[1]["pictures"] == ["0003.png"]
    assert users[2]["pictures"] == ["0005.png", "0006.png"]
    assert any(entry["type"] == "shared" for entry in history)
    assistant = next(entry for entry in history if entry["type"] == "assistant")
    assert assistant["text"] == full_answer
    finish = next(entry for entry in history if entry["type"] == "finish")
    assert finish["summary"] == long_summary
    assert "at" in finish
    assert transcript_reads, "legacy restoration must read transcript.json for truncated records"

    transcript_reads.clear()
    normal = _session(tmp_path)
    normal_log = normal / "log"
    normal_log.mkdir()
    plain = [
        {"ts": 1.0, "turn": 1, "kind": "user", "text": "hello", "images": 0},
        {"ts": 2.0, "turn": 1, "kind": "assistant", "text": "short answer"},
        {"ts": 3.0, "turn": 1, "kind": "tool_call", "tool": "bash",
         "args": json.dumps({"command": "echo ok"}), "call_id": "c1"},
    ]
    (normal_log / "journal.jsonl").write_text("".join(json.dumps(line) + "\n" for line in plain),
                                               encoding="utf-8")
    assert [entry["kind"] for entry in export.timeline(normal)] == [
        "user", "assistant", "bash",
    ]
    assert transcript_reads == []


def _entry(path: Path, command: str = "cmd", **result: object) -> dict:
    return {"args": {"command": command}, "result": {"output": str(path), **result}}


def _omission_separator(output: str, head: str, tail: str) -> int:
    """The single structural gap between a preserved head and tail, with its positive omitted count."""
    assert output.startswith(head)
    assert output.endswith(tail)
    end = len(output) - len(tail) if tail else len(output)
    sep = output[len(head):end]
    assert sep.startswith("\n… ") and sep.endswith(" …\n"), sep
    numbers = re.findall(r"[\d,]+", sep)
    assert len(numbers) == 1, sep
    count = int(numbers[0].replace(",", ""))
    assert count > 0
    assert sep.count("…") == 2 and output.count("…") == 2, output
    return count


def test_small_output_matches_clip_and_rstrip(tmp_path):
    path = tmp_path / "out.txt"
    path.write_bytes(("$ run task\r\nline one\r\n中文 text — ünïcode\r\ntail\r\n\r\n").encode("utf-8"))
    entry = _entry(path, "run task")
    default = export.bash_output(entry)
    assert default == "line one\n中文 text — ünïcode\ntail\n\n"
    for max_chars in (12, 16, 40, 10_000):
        got = export.bash_output(entry, max_chars=max_chars, rstrip=True)
        expected = control.clip(export.bash_output(entry).rstrip("\n"), max_chars)
        assert got == expected


def test_small_output_matches_clip_for_an_odd_limit(tmp_path):
    path = tmp_path / "odd.txt"
    path.write_bytes(("$ run task\n" + "line one\ncode\ntail\n").encode("utf-8"))
    entry = _entry(path, "run task")
    got = export.bash_output(entry, max_chars=17, rstrip=True)
    expected = control.clip(export.bash_output(entry).rstrip("\n"), 17)
    assert got == expected


def test_large_output_preserves_ends_utf8_and_omits_middle(tmp_path):
    first = "开始" * 50_000
    last = "终点" * 50_000
    path = tmp_path / "big.txt"
    path.write_bytes(("$ run big\n" + first + "MIDDLE_SENTINEL" + last + "\n\n").encode("utf-8"))
    entry = _entry(path, "run big")
    output = export.bash_output(entry, max_chars=20_000, rstrip=True)
    assert "MIDDLE_SENTINEL" not in output
    assert "\ufffd" not in output
    _omission_separator(output, "开始" * 5000, "终点" * 5000)


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_large_output_keeps_last_text_and_strips_trailing_newlines(tmp_path, newline):
    path = tmp_path / "end.txt"
    body = "A" * 300_000 + "END" + newline * 45_000
    path.write_bytes(("$ show\n" + body).encode("utf-8"))
    entry = _entry(path, "show")
    output = export.bash_output(entry, max_chars=20_000, rstrip=True)
    assert not output.endswith(("\n", "\r"))
    count = _omission_separator(output, "A" * 10_000, "A" * 9_997 + "END")
    assert count == len("A" * 300_000 + "END") - 20_000


def test_large_trailing_newline_suffix_matches_exact_clipped_body(tmp_path):
    cases = [
        ("short", "A" * 5000, 295_000),
        ("long", "A" * 80_000, 250_000),
    ]
    for name, body, newlines in cases:
        path = tmp_path / f"{name}.txt"
        path.write_bytes(("$ cmd\n" + body + "\n" * newlines).encode("utf-8"))
        entry = _entry(path, "cmd")
        output = export.bash_output(entry, max_chars=20_000, rstrip=True)
        assert output == control.clip(body, 20_000)
    empty = tmp_path / "empty.txt"
    empty.write_bytes(("$ cmd\n" + "\n" * 300_000).encode("utf-8"))
    assert export.bash_output(_entry(empty, "cmd"), max_chars=20_000, rstrip=True) == ""


def test_large_output_strips_crlf_multiline_command_header(tmp_path):
    command = "echo one\necho two"
    prefix = b"$ echo one\r\necho two\r\n"
    head = tail = "X" * 10_000
    path = tmp_path / "multiline.txt"
    path.write_bytes(prefix + b"X" * 300_000)
    entry = _entry(path, command)
    output = export.bash_output(entry, max_chars=20_000, rstrip=True)
    count = _omission_separator(output, head, tail)
    assert count == 300_000 - 20_000
    assert "echo two" not in output and "$ echo one" not in output
    larger = tmp_path / "larger.txt"
    larger.write_bytes(prefix + b"X" * 301_000)
    bigger = export.bash_output(_entry(larger, command), max_chars=20_000, rstrip=True)
    assert _omission_separator(bigger, head, tail) == count + 1000


def test_large_output_preserves_odd_limit_split_around_single_separator(tmp_path):
    path = tmp_path / "odd-large.txt"
    path.write_bytes(b"$ run\n" + b"A" * 150_000 + b"MIDDLE" + b"B" * 150_000)
    output = export.bash_output(_entry(path, "run"), max_chars=20_001, rstrip=True)
    assert "MIDDLE" not in output
    head, tail = "A" * 10_000, "B" * 10_001
    count = _omission_separator(output, head, tail)
    assert count == len("A" * 150_000 + "MIDDLE" + "B" * 150_000) - 20_001


def test_history_keeps_one_omission_boundary_for_large_command_outputs(tmp_path):
    folder = _session(tmp_path)
    log = folder / "log"
    log.mkdir()
    middle = "MIDDLE_SENTINEL"
    normal = log / "out.txt"
    normal.write_bytes(("$ big\n" + "A" * 150_000 + middle + "B" * 150_000).encode("utf-8"))
    cancelled_text = "text for cancelled"
    cancelled = log / "out2.txt"
    cancelled.write_bytes(("$ big\n" + cancelled_text + "C" * 300_000).encode("utf-8"))
    lines = [
        {"ts": 1.0, "turn": 1, "kind": "user", "text": "run big", "images": 0},
        {"ts": 2.0, "turn": 1, "kind": "tool_call", "tool": "bash",
         "args": json.dumps({"command": "big"}), "call_id": "c1"},
        {"ts": 3.0, "turn": 1, "kind": "tool_result", "tool": "bash", "call_id": "c1",
         "exit_code": 0, "duration_s": 0.2, "output": str(normal)},
        {"ts": 4.0, "turn": 1, "kind": "tool_call", "tool": "bash",
         "args": json.dumps({"command": "cancelled"}), "call_id": "c2"},
        {"ts": 5.0, "turn": 1, "kind": "tool_result", "tool": "bash", "call_id": "c2",
         "cancelled": True, "output": str(cancelled)},
        {"ts": 6.0, "turn": 1, "kind": "assistant", "text": "done"},
    ]
    (log / "journal.jsonl").write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    entries = [entry for entry in control.history(folder) if entry["type"] == "tool"]
    assert len(entries) == 2
    normal_count = _omission_separator(entries[0]["output"], "A" * 10_000, "B" * 10_000)
    assert normal_count == len("A" * 150_000 + middle + "B" * 150_000) - 20_000
    assert "MIDDLE_SENTINEL" not in entries[0]["output"]
    assert entries[1]["status"] == "stopped" and entries[1]["ok"] is False
    cancelled_head = cancelled_text + "C" * (10_000 - len(cancelled_text))
    cancelled_count = _omission_separator(entries[1]["output"], cancelled_head, "C" * 10_000)
    assert cancelled_count == len(cancelled_text + "C" * 300_000) - 20_000


def test_background_entries_never_read_the_log_file(tmp_path, monkeypatch):
    secret = tmp_path / "job-output.log"
    secret.write_text("SECRET_FROM_DISK\n" * 50_000, encoding="utf-8")
    reads: list[str] = []
    real_read_text = Path.read_text
    real_read_bytes = Path.read_bytes
    real_open = Path.open

    def spy_read_text(self, *args, **kwargs):
        if self == secret:
            reads.append(self.name)
        return real_read_text(self, *args, **kwargs)

    def spy_read_bytes(self, *args, **kwargs):
        if self == secret:
            reads.append(self.name)
        return real_read_bytes(self, *args, **kwargs)

    def spy_open(self, *args, **kwargs):
        if self == secret:
            reads.append(self.name)
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", spy_read_text)
    monkeypatch.setattr(Path, "read_bytes", spy_read_bytes)
    monkeypatch.setattr(Path, "open", spy_open)
    background = {"args": {"command": "long"}, "result": {
        "background": True, "job_id": "job_abc", "output_log": str(secret), "tail": "bounded tail\n"}}
    assert export.bash_output(background, max_chars=20_000, rstrip=True) == "bounded tail"
    assert "SECRET_FROM_DISK" not in export.bash_output(background, max_chars=20_000, rstrip=True)
    by_log = {"args": {"command": "long"}, "result": {"output_log": str(secret), "tail": "log tail\n"}}
    assert export.bash_output(by_log, max_chars=20_000, rstrip=True) == "log tail"
    child = {"args": {"command": "long"}, "bash_job": {"tail": "child tail\n" + "Z" * 30_000 + "\n"}}
    clipped = export.bash_output(child, max_chars=100, rstrip=True)
    assert clipped == control.clip(child["bash_job"]["tail"].rstrip("\n"), 100)
    assert "SECRET_FROM_DISK" not in clipped
    crlf = {"args": {"command": "long"}, "bash_job": {"tail": "line one\r\nline two\r\n"}}
    assert export.bash_output(crlf, max_chars=20_000, rstrip=True) == "line one\nline two"
    assert export.bash_output(background) == "bounded tail\n"
    assert reads == []
