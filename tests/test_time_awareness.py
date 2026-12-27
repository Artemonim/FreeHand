"""Decision-coupled time awareness and cooperative wake-ups of blocking waits (offline, controlled clocks)."""
from __future__ import annotations

import base64
import hashlib
import json
import re
import socket
import sys
import threading
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from pathlib import Path

import pytest
from edit_helpers import (
    decoded_image_bytes,
    edit_transcript,
    journal_records,
    user_item,
)
from fake_providers import FakeChat
from fake_ws import FakeMultiSteerWS
from fakes import FakeResponses, call, say
from waiting import wait_until

from freehand import control, session, user_shell
from freehand.runtime import agent as agent_mod
from freehand.runtime import atomicfile, shellenv
from freehand.runtime import subagent as relay
from freehand.runtime import timers as timers_mod
from freehand.runtime.agent import Agent, Cancelled, image_part, user_digest

PNG_BYTES = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5E"
                             "rkJggg==")
PRICING = {"input": 1e-5, "cached_input": 1e-6, "output": 5e-5}
LOCAL_NOON = datetime(2026, 12, 26, 12, 0, 0).astimezone().timestamp()
CLOCK_RE = re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} [+-]\d{2}:\d{2}")


def local_ts(epoch: float) -> str:
    return datetime.fromtimestamp(epoch).astimezone().strftime("%Y-%m-%d %H:%M:%S %:z")


def iso_at(epoch: float, *, space: bool = False, with_seconds: bool = True, offset: bool = True) -> str:
    stamp = datetime.fromtimestamp(epoch).astimezone()
    text = stamp.isoformat(timespec="seconds" if with_seconds else "minutes")
    if not offset:
        text = text[:19] if with_seconds else text[:16]
        return text.replace("T", " ") if space else text
    date_part, time_part = text.split("T")
    if space:
        # * Space-separated at format carries its own space before ±HH:MM.
        return f"{date_part} " + re.sub(r"([+-]\d{2}:\d{2})$", r" \1", time_part)
    return f"{date_part}T{time_part}"


class ControlledClock:
    """Shared wall epoch and monotonic seconds for agent and subagent managers."""

    def __init__(self, wall: float = LOCAL_NOON) -> None:
        self.wall = wall
        self.mono = 50_000.0

    def monotonic(self) -> float:
        return self.mono


def uniq(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def wire_items(request: dict) -> list[dict]:
    return request.get("input") if "input" in request else request.get("messages", [])


def tool_result_map(items: list[dict]) -> dict[str, dict]:
    results = {}
    for item in items:
        raw = None
        key = None
        if item.get("type") == "function_call_output":
            key, raw = item.get("call_id"), item.get("output")
        elif item.get("role") == "tool":
            key, raw = item.get("tool_call_id"), item.get("content")
        if key and isinstance(raw, str):
            try:
                parsed = json.loads(raw)
            except ValueError:
                continue
            if isinstance(parsed, dict):
                results[key] = parsed
    return results


def harness_notes(items: list[dict]) -> list[str]:
    notes = []
    for item in items:
        content = item.get("content")
        texts = [content] if isinstance(content, str) else [
            part.get("text", "") for part in content if isinstance(part, dict)
        ] if isinstance(content, list) else []
        for text in texts:
            if isinstance(text, str) and text.startswith("[harness]"):
                notes.append(text)
    return notes


def human_texts(items: list[dict]) -> list[str]:
    out = []
    for item in items:
        if item.get("role") != "user":
            continue
        content = item.get("content")
        parts = [{"text": content}] if isinstance(content, str) else content or []
        for part in parts:
            if (isinstance(part, dict) and isinstance(part.get("text"), str)
                    and not part["text"].startswith("[harness]")):
                out.append(part["text"])
    return out


def sha_item(item: dict) -> str:
    return hashlib.sha256(json.dumps(item, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def read_transcript(h: Path) -> list[dict]:
    return json.loads((h / "transcript.json").read_text(encoding="utf-8"))["items"]


def read_timer_state(h: Path) -> dict:
    return json.loads((h / ".state" / "timers.json").read_text(encoding="utf-8"))


def journal_kind(h: Path, kind: str) -> list[dict]:
    return journal_records(h, kind)


def add_observer(a: Agent, fn) -> None:
    previous = a.observer

    def observed(kind, data):
        fn(kind, data)
        if previous is not None:
            previous(kind, data)

    a.observer = observed


def _notify_managers(a: Agent) -> None:
    for manager in (a.bash_jobs, a.subagent_jobs, a.timers):
        with manager.changed:
            manager.changed.notify_all()


class ConditionWaitProbe:
    """Instrument a manager's real Condition.wait boundary while leaving the manager loop untouched."""

    def __init__(self, condition: threading.Condition, *, safeguard: float | None = None,
                 max_slice: float | None = None) -> None:
        self.condition = condition
        self.real_wait = condition.wait
        self.safeguard = safeguard
        self.max_slice = max_slice
        self.entered = threading.Event()
        self.requested: list[float | None] = []
        self.notified: list[bool] = []

    def __enter__(self):
        def observed_wait(timeout=None):
            self.requested.append(timeout)
            self.entered.set()
            if self.safeguard is not None:
                effective = self.safeguard
            elif self.max_slice is not None and timeout is not None:
                effective = min(timeout, self.max_slice)
            else:
                effective = timeout
            notified = self.real_wait(effective)
            self.notified.append(notified)
            return notified

        self.condition.wait = observed_wait
        return self

    def close(self) -> None:
        self.condition.wait = self.real_wait

    def __exit__(self, *exc):
        self.close()
        return False


class Rig:
    """Builds isolated sessions, real Agents and controlled external subagent/background boundaries."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp_path = tmp_path
        self.mp = monkeypatch
        self.clock = ControlledClock()
        self.agents: list[Agent] = []
        self.servers: list = []
        self.bash_ready_files: list[Path] = []
        self.bash_job_ready: dict[str, Path] = {}
        self.sub_releases: dict[str, threading.Event] = {}
        self.sub_started: dict[str, threading.Event] = {}
        self.sub_controls: dict[str, dict] = {}
        self._n = 0
        self.mp.setattr(agent_mod, "now", lambda: self.clock.wall)
        self.mp.setattr(agent_mod, "monotonic", lambda: self.clock.mono)
        self._install_subagent_boundary()

    def _install_subagent_boundary(self) -> None:
        def fake_begin(agent, calls, background=False):
            for _, state in calls:
                state.audit = None
                state.call_dir = None
            return set()

        def fake_execute(job, state, cancelled):
            started = self.sub_started.get(state.job_id)
            if started is not None:
                started.set()
            if not job.background:
                state.status, state.reason = "ok", ""
                return
            release = self.sub_releases[state.job_id]
            deadline = time.monotonic() + 30.0
            while not release.wait(0.02):
                if job._cancel.is_set() or job._parent_cancel.is_set():
                    state.status, state.reason = "cancelled", "cancelled"
                    return
                if time.monotonic() > deadline:
                    state.status, state.reason = "timed_out", "test deadline"
                    return
            state.status = "ok"
            state.reason = ""
            return

        def fake_compose(agent, state):
            return json.dumps({"status": state.status, "summary": f"child-answer-{state.job_id}-{state.status}",
                               "job_id": state.job_id, "index": 0, "route": state.route or "r",
                               "exit_code": 0 if state.status == "ok" else 1})

        self.mp.setattr(relay, "begin", fake_begin)
        self.mp.setattr(relay, "execute", fake_execute)
        self.mp.setattr(relay, "compose", fake_compose)

    def add_server(self, srv):
        self.servers.append(srv)
        return srv

    def session_dir(self, url: str = "http://127.0.0.1:1", **overrides) -> Path:
        self._n += 1
        work = self.tmp_path / f"work-{self._n}"
        work.mkdir(parents=True, exist_ok=True)
        cfg = {"api_base": url, "model": "fake", "api_key_env": None, "pricing_per_token": PRICING}
        cfg.update(overrides)
        return session.create(work, interactive=True, overrides=cfg)

    def agent(self, srv=None, *, url: str | None = None, start: bool = True, **overrides) -> Agent:
        if url is None:
            url = srv.url if srv is not None else "http://127.0.0.1:1"
        h = self.session_dir(url, **overrides)
        a = Agent(h, subagent_clock=self.clock)
        a.log_to_stderr = False
        if start:
            a.start()
        self.agents.append(a)
        return a

    def track_agent(self, a: Agent) -> Agent:
        self.agents.append(a)
        return a

    def bash_worker(self, label: str) -> tuple[str, Path]:
        # * A loopback socket accept/recv blocks in the kernel without sleep polling or busy loops.
        script = self.tmp_path / "bash_worker.py"
        if not script.exists():
            script.write_text(
                "import socket, sys\nfrom pathlib import Path\n"
                "ready, label = Path(sys.argv[1]), sys.argv[2]\n"
                "with socket.socket() as srv:\n"
                "    srv.bind(('127.0.0.1', 0))\n"
                "    srv.listen(1)\n"
                "    ready.write_text(str(srv.getsockname()[1]), encoding='utf-8')\n"
                "    conn, _ = srv.accept()\n"
                "    with conn:\n"
                "        conn.recv(16)\n"
                "print('DONE-' + label, flush=True)\n",
                encoding="utf-8",
            )
        tag = f"{label}-{uuid.uuid4().hex[:6]}"
        ready = self.tmp_path / f"ready-{tag}.txt"
        self.bash_ready_files.append(ready)
        py, sc, rd = (Path(p).as_posix() for p in (sys.executable, script, ready))
        cmd = f'"{py}" "{sc}" "{rd}" {label}'
        return cmd, ready

    def start_bash_bg(self, a: Agent, labels: list[str]) -> list:
        srv = next(s for s in self.servers if getattr(s, "url", None) == a.cfg["api_base"])
        specs = [self.bash_worker(label) for label in labels]
        calls = [call("bash", i + 1, command=spec[0], background=True, description=label)
                 for i, (label, spec) in enumerate(zip(labels, specs))]
        before = set(a.bash_jobs.jobs)
        srv.script.extend([[*calls], [say("started")]])
        assert a.submit("start background commands") == ("replied", "started")
        jobs = [j for j in a.bash_jobs.jobs.values() if j.id not in before]
        for job, (_, ready) in zip(jobs, specs):
            self.bash_job_ready[job.id] = ready
        wait_until(lambda: all(r.exists() and r.read_text(encoding="utf-8").strip().isdigit()
                               for _, r in specs), what="worker ready ports")
        return jobs

    def _release_ready(self, ready: Path) -> None:
        if not ready.exists():
            return
        try:
            port = int(ready.read_text(encoding="utf-8").strip())
        except ValueError:
            return
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=2.0) as sock:
                sock.sendall(b"release\n")
        except OSError:
            # * A worker already released or stopped by the test has closed its listener.
            return
        self._forget_ready(ready)

    def _forget_ready(self, ready: Path) -> None:
        # * Closed worker ports refuse slowly or get reused, so released entries leave the teardown set.
        if ready in self.bash_ready_files:
            self.bash_ready_files.remove(ready)

    def start_sub_jobs(self, a: Agent, labels: list[str]) -> list[str]:
        states = []
        for label in labels:
            st = relay._Call()
            st.job_id = "job_" + uuid.uuid4().hex
            st.background = True
            st.route, st.provider, st.model = "r", "Pi", "test/model"
            st.mode, st.cwd = "read_only", str(a.cfg.get("workdir") or self.tmp_path)
            self.sub_releases[st.job_id] = threading.Event()
            self.sub_started[st.job_id] = threading.Event()
            self.sub_controls[st.job_id] = {"label": label}
            states.append(st)
        a.subagent_jobs.background("call_bg_" + uuid.uuid4().hex, {"description": labels[0]}, states)
        for st in states:
            assert self.sub_started[st.job_id].wait(10)
        return [st.job_id for st in states]

    def release_bash(self, job) -> None:
        ready = self.bash_job_ready[job.id]
        wait_until(lambda: ready.exists() and ready.read_text(encoding="utf-8").strip().isdigit(),
                   what=f"bash worker {job.id} ready port")
        self._release_ready(ready)
        wait_until(lambda: job.settled, what=f"bash job {job.id} settles")
        self._forget_ready(ready)

    def release_sub(self, job_id: str) -> None:
        self.sub_releases[job_id].set()

    def close(self) -> None:
        settled_ready = {
            self.bash_job_ready[job.id]
            for a in self.agents for job in a.bash_jobs.jobs.values()
            if job.settled and job.id in self.bash_job_ready
        }
        for ready in list(self.bash_ready_files):
            if ready not in settled_ready:
                self._release_ready(ready)
            self._forget_ready(ready)
        for event in self.sub_releases.values():
            event.set()
        for a in self.agents:
            a.subagent_jobs.drain(cancel=True)
            with a.bash_jobs.changed:
                settled = a.bash_jobs.changed.wait_for(
                    lambda a=a: all(j.settled for j in a.bash_jobs.jobs.values()), timeout=10)
            if not settled:
                a.bash_jobs.stop()
                with a.bash_jobs.changed:
                    a.bash_jobs.changed.wait_for(
                        lambda a=a: all(j.settled for j in a.bash_jobs.jobs.values()), timeout=5)
        for srv in self.servers:
            srv.close()


@pytest.fixture
def rig(tmp_path, monkeypatch):
    r = Rig(tmp_path, monkeypatch)
    try:
        yield r
    finally:
        r.close()


def test_cache_system_tools_context_and_message0_stable_across_turns(rig):
    srv = rig.add_server(FakeResponses([
        [call("timer", 1, action="set", label="cache-secret-label", in_s=60000)], [say("one")],
        [say("two")],
    ]))
    h = rig.session_dir(srv.url, timer_tool={"enabled": True})
    cwd = Path(json.loads((h / "config.json").read_text(encoding="utf-8"))["workdir"])
    cwd.mkdir(parents=True, exist_ok=True)
    with closing(control.Controller(h, cwd)) as c:
        c.send("initial context user text")
        wait_until(lambda: not c.busy and len(srv.requests) >= 2, what="first controller turn")
        rig.clock.wall += 3 * 3600 + 26 * 60
        t_received = rig.clock.wall
        c.send("second turn user text")
        wait_until(lambda: not c.busy and len(srv.requests) >= 3, what="second controller turn")
    requests = [r for r in srv.requests if r.get("tools")]
    assert len(requests) == 3
    first, mid, last = requests
    assert "<context>" in json.dumps(first["input"][0])
    assert last["instructions"] == first["instructions"]
    assert last["tools"] == first["tools"]
    assert last["input"][:len(mid["input"])] == mid["input"]
    assert last["input"][0] == first["input"][0]
    arrivals = [n for n in harness_notes(last["input"])
                if "user message received" in n or "steering message received" in n]
    assert len(arrivals) == 1 and "idle 3h 26m" in arrivals[0] and local_ts(t_received) in arrivals[0]
    # * Timer identifiers in cached instructions would break cross-turn prompt-cache stability.
    tid = next(iter(read_timer_state(h)["timers"]))
    assert tid not in last["instructions"] and "cache-secret-label" not in last["instructions"]
    statuses = [n for n in harness_notes(last["input"]) if n.startswith("[harness] turn ")]
    assert statuses and all(tid not in s and "cache-secret-label" not in s and "remaining" not in s for s in statuses)
    saved_meta = json.loads((h / ".state" / "meta.json").read_text(encoding="utf-8"))
    items = read_transcript(h)
    user0 = next(i for i in items if i.get("role") == "user" and "initial context user text" in json.dumps(i))
    assert saved_meta["user_origins"]["entries"][0]["original_digest"] == user_digest(user0, "openai-responses")


@pytest.mark.parametrize("cross_midnight", [False, True])
def test_idle_3h26m_keeps_user_origins_and_manual_compact(rig, cross_midnight):
    msg1, msg2 = uniq("human-original"), uniq("second-human")
    if cross_midnight:
        base_wall = datetime(2026, 12, 26, 22, 40, 0).astimezone().timestamp()
    else:
        base_wall = LOCAL_NOON
    rig.clock.wall = base_wall
    srv = rig.add_server(FakeResponses([
        [say("reply one")],
        [call("timer", 5, action="set", label="active-compact-timer", in_s=600)],
        [say("reply two")],
        [call("checkpoint", 1, action="compact", keep_recent_turns=0)],
        [say("after compact")],
    ]))
    a = rig.agent(srv)
    a.meta["t0"] = base_wall
    assert a.submit(msg1) == ("replied", "reply one")
    items_before = list(a.items)
    original_item = next(i for i in items_before if i.get("role") == "user" and msg1 in human_texts([i]))
    orig_digest = user_digest(original_item, "openai-responses")
    orig_sha = sha_item(original_item)
    h = a.h
    saved_meta = json.loads((h / ".state" / "meta.json").read_text(encoding="utf-8"))
    assert saved_meta["user_origins"]["entries"][0]["original_digest"] == orig_digest

    pause_s = 3 * 3600 + 26 * 60
    rig.clock.wall = base_wall + pause_s
    assert a.submit(msg2)[0] == "replied"
    main_second = next(r for r in srv.requests if any(msg2 in t for t in human_texts(wire_items(r))))
    arrivals = [n for n in harness_notes(wire_items(main_second)) if "user message received" in n]
    assert len(arrivals) == 1
    note = arrivals[0]
    assert local_ts(base_wall + pause_s) in note and "3h 26m" in note and local_ts(base_wall) in note
    assert msg2 in human_texts(wire_items(main_second))

    assert a.submit("compact now")[0] == "replied"
    current_items = read_transcript(a.h)
    current_orig_items = [i for i in current_items if i.get("role") == "user" and msg1 in human_texts([i])]
    assert len(current_orig_items) == 1 and sha_item(current_orig_items[0]) == orig_sha
    assert user_digest(current_orig_items[0], "openai-responses") == orig_digest
    final_meta = json.loads((a.h / ".state" / "meta.json").read_text(encoding="utf-8"))
    orig_entries = [e for e in final_meta["user_origins"]["entries"] if e["original_digest"] == orig_digest]
    assert len(orig_entries) == 1 and orig_entries[0]["state"] == "verbatim"
    cp_results = [e for e in journal_kind(a.h, "tool_result") if e.get("tool") == "checkpoint"]
    assert any(e.get("status") == "ok" and e.get("ok") for e in cp_results)
    anchors = [n for n in harness_notes(current_items) if n.startswith("[harness] compacted")]
    assert anchors and "active-compact-timer" in anchors[-1]
    assert all(e["original_digest"] for e in final_meta["user_origins"]["entries"])


@pytest.mark.parametrize("provider", ["openai-responses", "openai-chat"])
def test_retry_does_not_duplicate_arrival_note_or_change_request(rig, provider):
    ok = {"openai-responses": [say("seed")], "openai-chat": {"content": "seed"}}[provider]
    recovered = {"openai-responses": [say("recovered")], "openai-chat": {"content": "recovered"}}[provider]
    fail = ("error", 400, {"error": {"type": "invalid_request_error", "message": "bad input"}})
    script = [ok, fail, recovered]
    srv = rig.add_server(FakeResponses(script) if provider == "openai-responses" else FakeChat(script))
    a = rig.agent(srv, provider=provider, **({"auth": "none"} if provider == "openai-chat" else {}))
    assert a.submit("seed before retry") == ("replied", "seed")
    assert a.submit("hello retry")[0] == "error"
    rid = a.model_retry_id()
    assert rid
    arrival_count_before = sum("message received" in n for n in harness_notes(a.items))
    with a.submission(retry_id=rid):
        assert a.submit(None) == ("replied", "recovered")
    failed_req, retry_req = srv.requests[1], srv.requests[2]
    assert wire_items(retry_req) == wire_items(failed_req)
    items = read_transcript(a.h)
    assert sum("message received" in n for n in harness_notes(items)) == arrival_count_before == 1
    assert Counter(human_texts(items))["hello retry"] == 1


def _parse_clock_fields(line):
    match = re.search(r"\| (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d [+-]\d\d:\d\d) \| run ([^)]+) \(session ([^)]+)\)", line)
    assert match, line
    return match.groups()


def _statuses(items, turn):
    return [n for n in harness_notes(items) if n.startswith(f"[harness] turn {turn} |")]


def test_status_clock_midnight_date_change_without_minute_and_backward_clamp(rig):
    base_wall = datetime(2026, 12, 26, 23, 59, 50).astimezone().timestamp()
    rig.clock.wall = base_wall
    srv = rig.add_server(FakeResponses([[say("one")], [say("two")]]))
    a = rig.agent(srv)
    a.meta["t0"] = base_wall
    assert a.submit("late night") == ("replied", "one")
    s1 = _statuses(a.items, 1)[0]
    clock1, run1, session1 = _parse_clock_fields(s1)
    assert (clock1, run1, session1) == (local_ts(base_wall), "0s", "0s")
    rig.clock.wall = base_wall + 20
    assert a.submit("past midnight") == ("replied", "two")
    items = read_transcript(a.h)
    clock2, _, _ = _parse_clock_fields(_statuses(items, 2)[0])
    assert clock2 == local_ts(base_wall + 20) and clock2[:10] != clock1[:10]
    main_second = next(r for r in srv.requests if "past midnight" in human_texts(wire_items(r)))
    arrivals = [n for n in harness_notes(wire_items(main_second)) if "user message received" in n]
    assert len(arrivals) == 1 and "idle 20s" in arrivals[0] and local_ts(base_wall) in arrivals[0]
    # * Monotonic durations stay non-negative even when wall time jumps backward.
    rig.clock.wall = base_wall - 3600
    _, run_back, session_back = _parse_clock_fields(a.status_line())
    assert run_back != "" and session_back == "0s" and not run_back.startswith("-")


@pytest.mark.parametrize(("seconds", "expected"), [
    (42, "42s"), (59.9, "59s"), (60, "1m"), (252, "4m 12s"), (12360, "3h 26m"), (90000, "1d 1h"), (100800, "1d 4h"),
])
def test_human_duration_format_table_in_status_session(rig, seconds, expected):
    a = rig.agent()
    a.meta["t0"] = rig.clock.wall
    a.meta["last_activity_at"] = rig.clock.wall
    rig.clock.wall += seconds
    _, _, session = _parse_clock_fields(a.status_line())
    assert session == expected


def test_run_resets_between_submits_but_not_on_followup_or_context_only(rig):
    srv = rig.add_server(FakeResponses([[say("one")], [say("two")], [say("three")], [say("four")]]))
    a = rig.agent(srv)
    a.meta["t0"] = rig.clock.wall
    assert a.submit("first independent") == ("replied", "one")
    rig.clock.wall += 7200
    rig.clock.mono += 120
    assert a.submit("second independent") == ("replied", "two")
    _, run2, session2 = _parse_clock_fields(_statuses(a.items, 2)[0])
    assert (run2, session2) == ("0s", "2h")
    # * Follow-up and context-only inputs do not start a new user run.
    rig.clock.mono += 60
    assert a.submit("follow up turn", follow_up=True) == ("replied", "three")
    _, run3, _ = _parse_clock_fields(_statuses(a.items, 3)[0])
    assert run3 == "1m"
    rig.clock.mono += 30
    assert a.submit("context only input", context_only=True)[0] == "replied"
    _, run4, _ = _parse_clock_fields(_statuses(a.items, 4)[0])
    assert run4 == "1m 30s"


def test_run_not_reset_on_failed_request_retry(rig):
    fail = ("error", 400, {"error": {"type": "invalid_request_error", "message": "bad input"}})
    srv = rig.add_server(FakeResponses([fail, [call("bash", 2, command="echo after-retry")], [say("done")]]))
    a = rig.agent(srv)
    a.meta["t0"] = rig.clock.wall
    mono0 = rig.clock.mono
    assert a.submit("start then fail")[0] == "error"
    rid = a.model_retry_id()
    assert rid

    def advance_during_retry_tool(kind, data):
        if kind == "tool_end" and data.get("name") == "bash":
            rig.clock.mono = mono0 + 60

    add_observer(a, advance_during_retry_tool)
    rig.clock.mono = mono0 + 50
    with a.submission(retry_id=rid):
        assert a.submit(None) == ("replied", "done")
    statuses = [n for n in harness_notes(read_transcript(a.h)) if n.startswith("[harness] turn ")]
    _, run_after, _ = _parse_clock_fields(statuses[-1])
    assert run_after == "1m"  # * run spans from the original submit, not the retry start.


def test_step_field_threshold_59_9_vs_60_and_resets_next_step(rig):
    srv = rig.add_server(FakeResponses([
        [call("bash", 1, command="echo one")], [say("r1")],
        [call("bash", 2, command="echo two")], [say("r2")],
        [call("bash", 3, command="echo three")], [say("r3")],
    ]))
    a = rig.agent(srv)
    # * Deltas apply on tool_end so only odd tool-call iterations exceed the step threshold.
    deltas = {"call_bash_1": 59.9, "call_bash_2": 60.0, "call_bash_3": 10.0}
    current = {}

    def on_obs(kind, data):
        if kind == "model_call":
            current["mono"] = rig.clock.mono
        elif kind == "tool_end" and data.get("call_id") in deltas:
            rig.clock.mono = current["mono"] + deltas[data["call_id"]]

    add_observer(a, on_obs)
    assert a.submit("step one") == ("replied", "r1")
    assert a.submit("step two") == ("replied", "r2")
    assert a.submit("step three") == ("replied", "r3")
    items = read_transcript(a.h)
    for turn in (1, 2, 4, 5, 6):
        assert len(_statuses(items, turn)) == 1
        assert not any("step +" in line for line in _statuses(items, turn))
    s3 = _statuses(items, 3)
    assert len(s3) == 1
    m = re.search(r"\| step \+(\S+)$", s3[0])
    assert m and m.group(1) == "1m"


def test_status_line_has_no_timer_countdown_with_active_timer(rig):
    a = rig.agent()
    created = json.loads(a.timers.tool({"action": "set", "label": "countdown-label", "in_s": 600}))
    line = a.status_line()
    assert created["id"] not in line and "countdown-label" not in line and "remaining" not in line


def _assert_compact_anchor(items: list[dict], wall: float, timer_id: str, timer_label: str) -> str:
    anchors = [n for n in harness_notes(items) if n.startswith("[harness] compacted")]
    assert anchors, harness_notes(items)
    note = anchors[-1]
    assert re.search(r"est\. ~\d[\d,]* tokens", note), note
    assert local_ts(wall) in note and re.search(r"\| run [^|]+ \(session [^)]+\)", note), note
    assert timer_id in note and timer_label in note, note
    return note


def test_manual_compact_anchor_position_and_fields_in_next_request_and_transcript(rig):
    label = "manual-anchor-timer"
    srv = rig.add_server(FakeResponses([
        [call("timer", 1, action="set", label=label, in_s=600)], [say("setup done")],
        [call("checkpoint", 2, action="compact", keep_recent_turns=0)], [say("after compact")],
    ]))
    a = rig.agent(srv)
    assert a.submit("seed before compact") == ("replied", "setup done")
    tid = next(iter(read_timer_state(a.h)["timers"]))
    rig.clock.wall += 75
    wall_compact = rig.clock.wall
    assert a.submit("compact it") == ("replied", "after compact")
    last_main = srv.requests[-1]
    items = wire_items(last_main)
    note = _assert_compact_anchor(items, wall_compact, tid, label)
    assert sum(note == n for n in harness_notes(items)) == 1
    positions = [idx for idx, i in enumerate(items) if note in harness_notes([i])]
    assert positions == [len(items) - 1]
    _assert_compact_anchor(read_transcript(a.h), wall_compact, tid, label)


@pytest.mark.parametrize("mode", ["threshold", "overflow"])
def test_auto_and_overflow_compaction_anchor_and_origins(rig, mode):
    label = "auto-anchor-timer"
    compact_cfg = {"enabled": True, "threshold_tokens": 10**9, "keep_recent_tokens": 1}
    srv = rig.add_server(FakeResponses([[say("seed reply")]]))
    a = rig.agent(srv, compaction=compact_cfg)
    seed = "seed human message " + "x" * 15000
    assert a.submit(seed) == ("replied", "seed reply")
    timer = json.loads(a.timers.tool({"action": "set", "label": label, "in_s": 900}))
    seed_items = [i for i in a.items if i.get("role") == "user" and seed in human_texts([i])]
    assert len(seed_items) == 1
    orig_item_sha = sha_item(seed_items[0])
    orig_digest = user_digest(seed_items[0], "openai-responses")
    assert orig_digest in a.meta["user_origins"]["digests"]
    rig.clock.wall += 40
    wall_compact = rig.clock.wall
    if mode == "threshold":
        a.cfg["compaction"]["threshold_tokens"] = 500
        srv.script.extend([[say("auto summary body")], [say("auto finished")]])
    else:
        srv.script.extend([
            ("error", 400, {"error": {"code": "context_length_exceeded", "message": "context length exceeded"}}),
            [say("overflow summary body")], [say("overflow finished")],
        ])
    status, _ = a.submit("trigger compaction")
    assert status == "replied", (status, a.meta.get("finish_summary"))
    last_main = srv.requests[-1]
    assert last_main.get("tools")
    items = wire_items(last_main)
    _assert_compact_anchor(items, wall_compact, timer["id"], label)
    _assert_compact_anchor(read_transcript(a.h), wall_compact, timer["id"], label)
    # * Rolling compaction archives retired originals and summarizes their digests, keeping active digests intact.
    uo = a.meta["user_origins"]
    assert uo["complete"] and uo["retired_through"] and len(uo["rolling_summary"]["sha256"]) == 64
    retained_user = [i for i in a.items if i.get("role") == "user" and "trigger compaction" in human_texts([i])]
    assert len(retained_user) == 1 and user_digest(retained_user[0], "openai-responses") in uo["digests"]
    archives = list(a.h.rglob("compaction-*.json"))
    assert len(archives) == 1
    archived = json.loads(archives[0].read_text(encoding="utf-8"))["items"]
    matching = [i for i in archived if sha_item(i) == orig_item_sha]
    assert len(matching) == 1 and user_digest(matching[0], "openai-responses") == orig_digest


def test_controller_queue_delay_received_and_delivered_and_private_receipts(rig):
    msg = uniq("deferred-queue-message")
    entered = threading.Event()
    release = threading.Event()

    def hold_turn(body):
        entered.set()
        assert release.wait(15)
        return [say("first turn finished")]

    srv = rig.add_server(FakeResponses([hold_turn, [say("queued turn finished")]]))
    h = rig.session_dir(srv.url)
    cwd = Path(json.loads((h / "config.json").read_text(encoding="utf-8"))["workdir"])
    cwd.mkdir(parents=True, exist_ok=True)
    with closing(control.Controller(h, cwd)) as c:
        assert c.send("busy first turn") == "started"
        try:
            assert entered.wait(10)
            rig.clock.wall = LOCAL_NOON + 200
            t_recv = rig.clock.wall
            assert c.send(msg, mode="queue") == "queued"
            rig.clock.wall = t_recv + 65
            q = c.state()["queued_messages"]
            assert len(q) == 1
            blob = json.dumps(q)
            assert msg in blob and all(not k.startswith("_") for e in q for k in e)
        finally:
            release.set()
        wait_until(lambda: not c.busy and any(msg in human_texts(wire_items(r)) for r in srv.requests),
                   what="deferred queue message delivered")
    delivered_reqs = [r for r in srv.requests if msg in human_texts(wire_items(r))]
    assert len(delivered_reqs) == 1
    arrivals = [n for n in harness_notes(wire_items(delivered_reqs[0])) if local_ts(t_recv) in n]
    assert len(arrivals) == 1
    note = arrivals[0]
    assert "user message received" in note and f"delivered {local_ts(t_recv + 65)}" in note
    assert note.index(local_ts(t_recv)) < note.index(local_ts(t_recv + 65))
    items = read_transcript(h)
    assert sum(msg in t for t in human_texts(items)) == 1
    saved_meta = json.loads((h / ".state" / "meta.json").read_text(encoding="utf-8"))
    user_items = [i for i in items if i.get("role") == "user" and msg in human_texts([i])]
    assert len(user_items) == 1
    digests = [e["active_digest"] for e in saved_meta["user_origins"]["entries"]]
    assert user_digest(user_items[0], "openai-responses") in digests


@pytest.mark.parametrize("with_image", [False, True])
def test_inbox_delay_immutable_receipt_and_delivered_once(rig, with_image):
    P = LOCAL_NOON
    rig.clock.wall = P
    msg = uniq("inbox-delayed")
    script = [[call("bash", 1, command="echo activity")], [say("after activity")]]
    srv = rig.add_server(FakeResponses(script))
    a = rig.agent(srv)
    a.meta["t0"] = P
    assert a.submit("turn one") == ("replied", "after activity")
    assert a.meta["last_activity_at"] == P

    images = [image_part(PNG_BYTES)] if with_image else []
    def turn_two_first(body):
        rig.clock.wall = P + 70
        a.queue_message(msg, images)
        return [call("bash", 2, command="echo during-batch")]

    srv.script.extend([turn_two_first, [say("turn two done")]])

    def on_obs(kind, data):
        if data.get("call_id") != "call_bash_2":
            return
        if kind == "tool_start":
            rig.clock.wall = P + 95
        elif kind == "tool_end":
            rig.clock.wall = P + 135

    add_observer(a, on_obs)
    assert a.submit("turn two tool") == ("replied", "turn two done")
    reqs_with_msg = [r for r in srv.requests if msg in human_texts(wire_items(r))]
    assert len(reqs_with_msg) == 1
    wire = wire_items(reqs_with_msg[0])
    notes_with_recv = [n for n in harness_notes(wire) if local_ts(P + 70) in n]
    assert len(notes_with_recv) == 1
    note = notes_with_recv[0]
    assert local_ts(P + 135) in note and "1m 10s" in note and local_ts(P) in note
    assert f"since {local_ts(P)}" in note
    user_items = [i for i in wire if i.get("role") == "user" and msg in human_texts([i])]
    assert len(user_items) == 1
    if with_image:
        blocks = [b for b in (user_items[0].get("content") or []) if isinstance(b, dict)]
        assert len(decoded_image_bytes(blocks)) == 1
    saved = read_transcript(a.h)
    assert sum(msg in t for t in human_texts(saved)) == 1
    assert a.meta["last_activity_at"] >= P + 135


SUB_CFG = {"enabled": True, "default_model": "r", "auto_background": True,
           "models": {"r": {"provider": "Pi", "model": "test/model"}}}


def _timer_wait_results(items, prefix="call_timer_"):
    mapped = tool_result_map(items)
    return {k: v for k, v in mapped.items() if k.startswith(prefix)}


def test_bash_jobs_wait_wakes_on_warn_and_due_without_losing_job(rig):
    w0 = LOCAL_NOON + 600
    rig.clock.wall = w0
    cmd, ready = rig.bash_worker("warnjob")
    srv = rig.add_server(FakeResponses([
        [call("bash", 1, command=cmd, background=True, description="warnjob"),
         call("timer", 2, action="set", kind="deadline", label="deadline-label", in_s=120, warn_before_s=30,
              note="check-now")],
        [say("jobs started")],
    ]))
    a = rig.agent(srv)
    assert a.submit("launch") == ("replied", "jobs started")
    jobs = list(a.bash_jobs.jobs.values())
    assert len(jobs) == 1 and not jobs[0].settled
    job_id = jobs[0].id
    rig.bash_job_ready[job_id] = ready

    def warn_step(body):
        rig.clock.wall = w0 + 90
        return [call("bash_jobs", 3, action="wait", timeout_s=300)]

    def due_step(body):
        rig.clock.wall = w0 + 120
        return [call("bash_jobs", 4, action="wait", timeout_s=300)]

    def finish_step(body):
        rig.release_bash(jobs[0])
        return [call("bash_jobs", 5, action="wait", timeout_s=30)]

    srv.script.extend([warn_step, due_step, finish_step, [say("collected all")]])
    assert a.submit("wait for timer") == ("replied", "collected all")
    items = read_transcript(a.h)
    by_call = tool_result_map(items)
    warn, due, done = by_call["call_bash_jobs_3"], by_call["call_bash_jobs_4"], by_call["call_bash_jobs_5"]
    for res, expected_wall in ((warn, w0 + 90), (due, w0 + 120)):
        assert res["status"] == "ok" and res["reason"] == "timer", res
        assert res["now"] == local_ts(expected_wall) and isinstance(res["waited_s"], (int, float))
        assert any(entry["job_id"] == job_id for entry in res["running"]), res
    assert len(warn["fired_timers"]) == 1 and warn["fired_timers"][0]["phase"] == "warning"
    assert len(due["fired_timers"]) == 1 and due["fired_timers"][0]["phase"] == "due"
    for ev, stamp in ((warn["fired_timers"][0], w0 + 90), (due["fired_timers"][0], w0 + 120)):
        assert ev["scheduled_at"] == local_ts(stamp) and ev["fired_at"] == local_ts(stamp)
        assert ev["overdue_s"] == 0 and "overdue" not in ev and ev["note"] == "check-now"
        assert ev["kind"] == "deadline" and ev["label"] == "deadline-label"
    assert done["status"] == "ok" and not done.get("reason") and len(done["completed"]) == 1
    assert "DONE-warnjob" in done["completed"][0]["tail"] and done["completed"][0]["job_id"] == job_id
    tid = warn["fired_timers"][0]["id"]
    assert sum(1 for i in items for e in timers_mod.events_in(i) if e["id"] == tid and e["phase"] == "warning") == 1
    assert sum(1 for i in items for e in timers_mod.events_in(i) if e["id"] == tid and e["phase"] == "due") == 1
    state = read_timer_state(a.h)
    assert state["timers"] == {} and state["pending"] == []
    # * Zero-poll takes priority over follow-up and timer interception, even after earlier collection.
    again = json.loads(a.bash_jobs.tool({"action": "wait", "timeout_s": 0}))
    assert again["status"] == "ok" and again["completed"] == []
    assert again.get("reason") not in ("timer", "followup")


def test_subagent_jobs_wait_wakes_on_warn_and_due_without_delivered_flag(rig):
    w0 = LOCAL_NOON + 600
    rig.clock.wall = w0
    srv = rig.add_server(FakeResponses([]))
    a = rig.agent(srv, subagent=SUB_CFG)
    assert "subagent_jobs" in [t["name"] for t in a.tools]
    job_ids = rig.start_sub_jobs(a, ["sub-warn-due"])
    jid = job_ids[0]
    job = a.subagent_jobs.jobs[jid]
    timer = json.loads(a.timers.tool({"action": "set", "kind": "deadline", "label": "sub-deadline",
                                     "in_s": 120, "warn_before_s": 30}))

    def warn_step(body):
        rig.clock.wall = w0 + 90
        return [call("subagent_jobs", 1, action="wait", timeout_s=300)]

    def due_step(body):
        rig.clock.wall = w0 + 120
        return [call("subagent_jobs", 2, action="wait", timeout_s=300)]

    delivered_before_final_wait = []

    def finish_step(body):
        delivered_before_final_wait.append(job.delivered)
        rig.release_sub(jid)
        wait_until(lambda: job.settled, what="fake subagent settles")
        return [call("subagent_jobs", 3, action="wait", timeout_s=30)]

    srv.script.extend([warn_step, due_step, finish_step, [say("sub collected")]])
    assert a.submit("wait subagents") == ("replied", "sub collected")
    by_call = tool_result_map(read_transcript(a.h))
    warn, due, done = by_call["call_subagent_jobs_1"], by_call["call_subagent_jobs_2"], by_call["call_subagent_jobs_3"]
    for res, expected_wall in ((warn, w0 + 90), (due, w0 + 120)):
        assert res["status"] == "ok" and res["reason"] == "timer" and res["now"] == local_ts(expected_wall)
        assert "waited_s" in res and any(entry["job_id"] == jid for entry in res["running"])
        assert res["completed"] == []
    assert warn["fired_timers"][0]["phase"] == "warning" and warn["fired_timers"][0]["id"] == timer["id"]
    assert due["fired_timers"][0]["phase"] == "due"
    assert not delivered_before_final_wait[0] and job.delivered
    assert done["status"] == "ok" and done.get("reason") not in ("timer", "followup")
    assert [r["job_id"] for r in done["completed"]] == [jid] and done["completed"][0]["status"] == "ok"
    assert job.delivered and a.subagent_jobs.pending._load() == {}


@pytest.mark.parametrize("kind", ["bash_jobs", "subagent_jobs"])
def test_partial_wait_for_all_early_timer_wake_preserves_completed_for_next_wait(rig, kind):
    rig.clock.wall = LOCAL_NOON
    srv = rig.add_server(FakeResponses([]))
    a = rig.agent(srv, subagent=SUB_CFG)
    timer = json.loads(a.timers.tool({"action": "set", "label": "partial-timer", "in_s": 60}))
    if kind == "bash_jobs":
        jobs = rig.start_bash_bg(a, ["first", "second"])
        mgr = a.bash_jobs
        first_id, second_id = jobs[0].id, jobs[1].id
        rig.release_bash(jobs[0])
        first_done = lambda: jobs[0].settled
        second_done = lambda: jobs[1].settled
    else:
        ids = rig.start_sub_jobs(a, ["first", "second"])
        mgr = a.subagent_jobs
        first_id, second_id = ids
        rig.release_sub(first_id)
        first_done = lambda: a.subagent_jobs.jobs[first_id].settled
        second_done = lambda: a.subagent_jobs.jobs[second_id].settled
    wait_until(first_done, what="first job finished before timer")
    assert not second_done()

    # * Advancing wall after submit keeps step-boundary delivery from consuming the timer before the direct wait.
    rig.clock.wall += 61
    early = json.loads(mgr.tool({"action": "wait", "wait_for": "all", "timeout_s": 60}))
    assert early["status"] == "ok" and early["reason"] == "timer" and early["now"] == local_ts(rig.clock.wall)
    assert early["fired_timers"][0]["id"] == timer["id"] and early["fired_timers"][0]["phase"] == "due"
    assert [e["job_id"] for e in early["completed"]] == [first_id]
    assert [e["job_id"] for e in early["running"]] == [second_id]
    assert not mgr.jobs[first_id].delivered
    if kind == "bash_jobs":
        assert mgr._uncollected(mgr.jobs[first_id]) and first_id not in mgr.staged

    if kind == "bash_jobs":
        rig.release_bash(mgr.jobs[second_id])
    else:
        rig.release_sub(second_id)
    wait_until(second_done, what="second job finishes after early wake")
    collected = json.loads(mgr.tool({"action": "wait", "wait_for": "all", "timeout_s": 30}))
    assert collected["status"] == "ok" and collected.get("reason") not in ("timer", "followup")
    assert {e["job_id"] for e in collected["completed"]} == {first_id, second_id}
    assert all(mgr.jobs[key].delivered for key in (first_id, second_id))
    after = json.loads(mgr.tool({"action": "wait", "wait_for": "all", "timeout_s": 0}))
    assert after["completed"] == []


def test_partial_wait_for_all_e2e_skips_bash_staging_on_timer_reason(rig):
    srv = rig.add_server(FakeResponses([]))
    a = rig.agent(srv)
    jobs = rig.start_bash_bg(a, ["p1", "p2"])
    timer = json.loads(a.timers.tool({"action": "set", "label": "e2e-partial", "in_s": 60}))
    seen_at_tool_end = []

    def on_obs(kind, data):
        if data.get("name") != "bash_jobs":
            return
        if kind == "tool_start":
            # * Completing one job mid-wait leaves wait_for="all" unsatisfied when the timer fires.
            rig.release_bash(jobs[0])
            rig.clock.wall += 61
        elif kind == "tool_end":
            seen_at_tool_end.append((not jobs[0].delivered, jobs[0].id in a.bash_jobs.staged))

    add_observer(a, on_obs)
    srv.script.extend([[call("bash_jobs", 1, action="wait", wait_for="all", timeout_s=30)], [say("batch done")]])
    assert a.submit("do partial wait") == ("replied", "batch done")
    assert seen_at_tool_end == [(True, False)]
    res = tool_result_map(read_transcript(a.h))["call_bash_jobs_1"]
    assert res["status"] == "ok" and res["reason"] == "timer"
    assert [e["job_id"] for e in res["completed"]] == [jobs[0].id]
    assert [e["job_id"] for e in res["running"]] == [jobs[1].id]
    assert timer["id"] == res["fired_timers"][0]["id"]


@pytest.mark.parametrize("names", [("bash_jobs", "bash_jobs"), ("timer", "timer"), ("bash_jobs", "timer")])
def test_second_wait_in_same_batch_after_timer_returns_immediately_without_duplicate(rig, names):
    srv = rig.add_server(FakeResponses([]))
    a = rig.agent(srv)
    jobs = rig.start_bash_bg(a, ["still-running"])
    timer = json.loads(a.timers.tool({"action": "set", "label": "batch-timer", "in_s": 60}))
    w_before = rig.clock.wall

    calls = []
    for i, name in enumerate(names):
        args = {"action": "wait", "timeout_s": 30}
        if name == "bash_jobs":
            args["wait_for"] = "all"
        calls.append(call(name, 10 + i, **args))
    srv.script.extend([[*calls], [say("batch finished")]])

    def advance_on_first_wait(kind, data):
        if kind == "tool_start" and data.get("name") == calls[0]["name"] and not advance_on_first_wait.done:
            advance_on_first_wait.done = True
            rig.clock.wall = w_before + 61

    advance_on_first_wait.done = False
    add_observer(a, advance_on_first_wait)
    assert a.submit("run two waits in batch") == ("replied", "batch finished")
    items = read_transcript(a.h)
    results = tool_result_map(items)
    r1, r2 = results[f"call_{names[0]}_10"], results[f"call_{names[1]}_11"]
    assert r1["status"] == "ok" and r1["reason"] == "timer"
    assert [e["id"] for e in r1["fired_timers"]] == [timer["id"]]
    assert r2["status"] == "ok" and r2["reason"] == "timer" and r2.get("fired_timers", []) == []
    assert sum(1 for i in items for e in timers_mod.events_in(i) if e["id"] == timer["id"]) == 1
    last_wire = srv.requests[-1]
    assert sum(1 for i in wire_items(last_wire) for e in timers_mod.events_in(i) if e["id"] == timer["id"]) == 1
    assert jobs[0].settled is False


def test_timer_wait_wakes_immediately_on_agent_cancel(rig):
    w0 = LOCAL_NOON
    rig.clock.wall = w0
    srv = rig.add_server(FakeResponses([[call("timer", 1, action="wait", timeout_s=3600)], [say("should not reach")]]))
    b = rig.agent(srv)
    timer = json.loads(b.timers.tool({"action": "set", "label": "cancel-wait-timer", "in_s": 600}))

    # * A bounded OS wait safeguard keeps slice polling from masking a missing notify_all.
    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = None
        with ConditionWaitProbe(b.timers.changed, safeguard=30.0) as probe:
            try:
                fut = pool.submit(b.submit, "block on timer")
                assert probe.entered.wait(10)
                rig.clock.mono += 1.26
                rig.clock.wall = w0 + 3.0
                b.cancel()
                try:
                    fut.result(timeout=10)
                except Cancelled:
                    # * cancel() may abort the model call after the cancelled tool result is persisted.
                    pass
            finally:
                probe.close()
                if fut is None or not fut.done():
                    _notify_managers(b)

    assert probe.requested and probe.notified and all(probe.notified)
    results = tool_result_map(read_transcript(b.h))
    res = results["call_timer_1"]
    assert res["status"] == "cancelled"
    assert res["waited_s"] == 1.3 and res["now"] == local_ts(w0 + 3.0)
    saved = read_timer_state(b.h)
    assert timer["id"] in saved["timers"] and saved["pending"] == []


def test_timer_wait_wall_jump_four_hours_triggers_at_timer_overdue_once(rig):
    start_wall = LOCAL_NOON
    rig.clock.wall = start_wall
    srv = rig.add_server(FakeResponses([
        [call("timer", 1, action="wait", timeout_s=86400)], [say("woken")],
        [call("timer", 2, action="list")], [say("listed")],
    ]))
    b = rig.agent(srv)
    target_epoch = start_wall + 3600
    at_str = iso_at(target_epoch, space=False, with_seconds=True, offset=True)
    created = json.loads(b.timers.tool({"action": "set", "at": at_str, "label": "jump-timer"}))
    assert created["status"] == "ok" and created["fire_at"] == local_ts(target_epoch)

    # * Capping the OS slice only at the Condition boundary lets timeout expiry re-read wall time.
    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = None
        with ConditionWaitProbe(b.timers.changed, max_slice=0.05) as probe:
            try:
                fut = pool.submit(b.submit, "wait for at timer")
                assert probe.entered.wait(10)
                rig.clock.wall = start_wall + 4 * 3600
                rig.clock.mono += 1.26
                assert fut.result(timeout=10) == ("replied", "woken")
            finally:
                probe.close()
                if fut is None or not fut.done():
                    b.cancel()
                    _notify_managers(b)

    assert probe.requested and all(t is not None and 0 < t <= 5.0 for t in probe.requested)
    assert probe.notified and not probe.notified[0]
    results = tool_result_map(read_transcript(b.h))
    waited = results["call_timer_1"]
    assert waited["status"] == "ok" and waited["reason"] == "timer"
    assert waited["now"] == local_ts(start_wall + 4 * 3600) and waited["waited_s"] == 1.3
    assert waited["active_timers"] == []
    fired = waited["fired_timers"]
    assert len(fired) == 1 and fired[0]["phase"] == "due"
    assert fired[0]["overdue_s"] == 3 * 3600 and fired[0]["overdue"] == "OVERDUE by 3h"
    assert fired[0]["scheduled_at"] == local_ts(target_epoch)
    assert fired[0]["fired_at"] == local_ts(start_wall + 4 * 3600)
    assert b.submit("list again") == ("replied", "listed")
    results2 = tool_result_map(read_transcript(b.h))
    assert results2["call_timer_2"]["timers"] == []
    items = read_transcript(b.h)
    assert sum(1 for i in items for e in timers_mod.events_in(i) if e["id"] == created["id"]) == 1


def _nonexistent_local_iso():
    from datetime import timedelta
    base = datetime.now().astimezone().replace(hour=0, minute=30, second=0, microsecond=0, tzinfo=None)
    for day in range(1, 371):
        cand = base + timedelta(days=day)
        if datetime.fromtimestamp(cand.timestamp()) != cand:
            return cand.isoformat(timespec="seconds")
    return None


def test_timer_validation_rejections_via_default_dispatch(rig):
    bad_cases = [
        {},
        {"action": "unknown"},
        {"action": "set", "label": "x"},
        {"action": "set", "label": "x", "in_s": 10, "at": iso_at(rig.clock.wall + 100)},
        {"action": "set", "label": "x", "in_s": 0},
        {"action": "set", "label": "x", "in_s": 604801},
        {"action": "set", "label": "x", "in_s": True},
        {"action": "set", "label": "", "in_s": 10},
        {"action": "set", "label": "   ", "in_s": 10},
        {"action": "set", "label": "two\nlines", "in_s": 10},
        {"action": "set", "label": "x" * 121, "in_s": 10},
        {"action": "set", "label": "ok", "note": "n" * 2001, "in_s": 10},
        {"action": "set", "label": "ok", "in_s": 60, "warn_before_s": 0},
        {"action": "set", "label": "ok", "in_s": 60, "warn_before_s": 60},
        {"action": "set", "label": "ok", "in_s": 60, "warn_before_s": 70},
        {"action": "set", "label": "ok", "in_s": 60, "kind": "cron"},
        {"action": "set", "label": "past", "at": iso_at(rig.clock.wall - 60)},
        {"action": "set", "label": "bad1", "at": "not-a-date"},
        {"action": "set", "label": "bad2", "at": "2026-02-30T10:00:00"},
        {"action": "set", "label": "bad3", "at": "2026-12-26T10:00:00+03:99"},
        {"action": "set", "label": "bad4", "at": "2026-12-26 10:00:00+03:00"},
        {"action": "list", "id": "timer_" + "0" * 32},
        {"action": "cancel", "id": "timer_" + "0" * 32},  # * Schema-valid id still fails runtime lookup.
        {"action": "cancel", "id": "timer_" + "0" * 32, "all": True},
        {"action": "cancel", "all": False},
        {"action": "wait", "timeout_s": -1},
        {"action": "wait", "timeout_s": 86401},
        {"action": "wait"},
        {"action": "wait", "id": "timer_" + "f" * 32, "timeout_s": 0},
    ]
    gap_iso = _nonexistent_local_iso()
    if gap_iso is not None:
        bad_cases.append({"action": "set", "label": "gap", "at": gap_iso})
    calls = [call("timer", i + 1, **args) for i, args in enumerate(bad_cases)]
    srv = rig.add_server(FakeResponses([[*calls], [say("validation finished")]]))
    a = rig.agent(srv)
    assert a.submit("run invalid timer calls") == ("replied", "validation finished")
    items = read_transcript(a.h)
    results = tool_result_map(items)
    errors = [e for e in journal_kind(a.h, "tool_error") if e.get("tool") == "timer"]
    ok_j = [e for e in journal_kind(a.h, "tool_result") if e.get("tool") == "timer"]
    for i, args in enumerate(bad_cases):
        cid = f"call_timer_{i + 1}"
        assert results[cid]["status"] == "error" and results[cid].get("reason"), (args, results[cid])
        assert sum(e.get("call_id") == cid for e in errors) == 1, args
        assert sum(e.get("call_id") == cid for e in ok_j) == 0, args
    past_res = results[f"call_timer_{next(i for i, a in enumerate(bad_cases) if a.get('label') == 'past') + 1}"]
    assert local_ts(rig.clock.wall) in past_res["reason"]
    assert sum(1 for i in items if i.get("type") == "function_call_output") == len(bad_cases)


def test_timer_valid_boundaries_formats_remaining_limits_and_cancel(rig):
    a = rig.agent()
    now_w = rig.clock.wall
    rounded = (int(now_w) // 60 + 10) * 60
    at_variants = [
        (iso_at(now_w + 300, space=False, with_seconds=True, offset=True), now_w + 300),
        (iso_at(now_w + 300, space=True, with_seconds=True, offset=True), now_w + 300),
        (iso_at(now_w + 300, space=True, with_seconds=True, offset=False), now_w + 300),
        (iso_at(rounded, space=False, with_seconds=False, offset=False), rounded),
        (iso_at(rounded, space=True, with_seconds=False, offset=False), rounded),
    ]
    for idx, (at_value, expected_epoch) in enumerate(at_variants):
        res = json.loads(a.timers.tool({"action": "set", "label": f"fmt-{idx}", "at": at_value}))
        assert res["status"] == "ok" and res["fire_at"] == local_ts(expected_epoch) and res["now"] == local_ts(now_w)
    big = json.loads(a.timers.tool({"action": "set", "label": "x" * 120, "note": "n" * 2000,
                                    "in_s": 604800, "kind": "deadline", "warn_before_s": 3600}))
    assert big["kind"] == "deadline" and "warn_at" in big
    assert big["fire_at"] == local_ts(now_w + 604800) and big["warn_at"] == local_ts(now_w + 604800 - 3600)
    default_kind = json.loads(a.timers.tool({"action": "set", "label": "default-kind", "in_s": 1}))
    assert default_kind["kind"] == "reminder" and "warn_at" not in default_kind
    one = json.loads(a.timers.tool({"action": "list"}))
    target_view = next(t for t in one["timers"] if t["id"] == default_kind["id"])
    assert target_view["remaining_s"] == 1
    rig.clock.wall += 0.5
    listed = json.loads(a.timers.tool({"action": "list"}))
    assert next(t for t in listed["timers"] if t["id"] == default_kind["id"])["remaining_s"] == 0.5



def test_timer_32_limit_33rd_json_error_and_cancel_removes_warn_and_due(rig):
    srv = rig.add_server(FakeResponses([
        [call("timer", 1, action="set", label="overflow-33", in_s=300)],
        [call("timer", 2, action="cancel", id="timer_" + "0" * 32)],
        [call("timer", 3, action="cancel", all=True)],
        [call("timer", 4, action="list")],
        [call("timer", 5, action="wait", timeout_s=0)],
        [say("limits done")],
    ]))
    b = rig.agent(srv)
    first_id = None
    for i in range(32):
        r = json.loads(b.timers.tool({"action": "set", "label": f"lim-{i}", "in_s": 300,
                                      "kind": "deadline", "warn_before_s": 60}))
        assert r["status"] == "ok"
        first_id = first_id or r["id"]
    srv.script[1] = [call("timer", 2, action="cancel", id=first_id)]
    assert b.submit("limits sequence") == ("replied", "limits done")
    results = tool_result_map(read_transcript(b.h))
    assert results["call_timer_1"]["status"] == "error"
    assert results["call_timer_2"]["status"] == "ok" and results["call_timer_2"]["cancelled"] == [first_id]
    assert results["call_timer_3"]["status"] == "ok" and len(results["call_timer_3"]["cancelled"]) == 31
    assert results["call_timer_4"]["timers"] == []
    assert results["call_timer_5"]["status"] == "timed_out" and results["call_timer_5"]["fired_timers"] == []
    rig.clock.wall += 400
    assert b.timers.deliver() is None
    items = read_transcript(b.h)
    assert all(timers_mod.events_in(i) == [] for i in items)
    assert not read_timer_state(b.h)["timers"]


def test_cancel_warn_and_due_before_expiry_produces_no_events(rig):
    w0 = rig.clock.wall
    a = rig.agent()
    created = json.loads(a.timers.tool({"action": "set", "label": "cancelled-deadline", "in_s": 200,
                                        "kind": "deadline", "warn_before_s": 100}))
    cancelled = json.loads(a.timers.tool({"action": "cancel", "id": created["id"]}))
    assert cancelled["status"] == "ok" and cancelled["cancelled"] == [created["id"]]
    rig.clock.wall = w0 + 300
    polled = json.loads(a.timers.tool({"action": "wait", "timeout_s": 0}))
    assert polled["fired_timers"] == [] and polled["active_timers"] == [] and polled["status"] == "timed_out"
    assert read_timer_state(a.h)["pending"] == []


@pytest.mark.parametrize("tool_name", ["bash_jobs", "subagent_jobs", "timer"])
@pytest.mark.parametrize("payload", ["text", "image"])
def test_queue_message_text_and_image_wake_each_wait_and_deliver_once_next_step(rig, tool_name, payload):
    w0 = LOCAL_NOON + 200
    rig.clock.wall = w0
    srv = rig.add_server(FakeResponses([]))
    a = rig.agent(srv, subagent=SUB_CFG)
    if tool_name == "bash_jobs":
        jobs = rig.start_bash_bg(a, ["follow-bash"])
        jid, manager = jobs[0].id, a.bash_jobs
    elif tool_name == "subagent_jobs":
        jid = rig.start_sub_jobs(a, ["follow-sub"])[0]
        manager = a.subagent_jobs
    else:
        timer = json.loads(a.timers.tool({"action": "set", "label": "follow-timer", "in_s": 600}))
        manager = a.timers
    msg = uniq("followup-body")
    wait_args = {"action": "wait", "timeout_s": 30}
    srv.script.extend([[call(tool_name, 1, **wait_args)], [say("handled followup")]])

    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = None
        with ConditionWaitProbe(manager.changed, safeguard=30.0) as probe:
            try:
                fut = pool.submit(a.submit, "start wait for followup")
                assert probe.entered.wait(10)
                rig.clock.mono += 1.26
                rig.clock.wall = w0 + 3.0
                parts = [image_part(PNG_BYTES)] if payload == "image" else None
                a.queue_message(msg, parts)
                assert fut.result(timeout=10) == ("replied", "handled followup")
            finally:
                probe.close()
                if fut is None or not fut.done():
                    a.cancel()
                    _notify_managers(a)

    assert probe.requested and probe.notified and all(probe.notified)
    items = read_transcript(a.h)
    res = tool_result_map(items)[f"call_{tool_name}_1"]
    assert res["status"] == "ok" and res["reason"] == "followup", res
    assert res["now"] == local_ts(w0 + 3.0) and res["waited_s"] == 1.3
    if tool_name in ("bash_jobs", "subagent_jobs"):
        assert res["completed"] == [] and any(e["job_id"] == jid for e in res["running"])
        assert not mgr_job_delivered(a, tool_name, jid)
    else:
        assert res["fired_timers"] == [] and [t["id"] for t in res["active_timers"]] == [timer["id"]]
    reqs_with = [r for r in srv.requests if msg in human_texts(wire_items(r))]
    assert len(reqs_with) == 1
    assert sum(msg in t for t in human_texts(wire_items(reqs_with[0]))) == 1
    if payload == "image":
        u_item = next(i for i in wire_items(reqs_with[0]) if i.get("role") == "user" and msg in human_texts([i]))
        # * Image delivery may re-encode bytes (e.g. WebP), so checks verify non-empty images instead of exact bytes.
        imgs = decoded_image_bytes(u_item.get("content") or [])
        assert len(imgs) == 1 and imgs[0]
    assert sum(msg in t for t in human_texts(items)) == 1
    assert sum(e.get("text") == msg for e in journal_kind(a.h, "user")) == 1
    assert not a.has_pending_followup()


def mgr_job_delivered(a: Agent, tool_name: str, jid: str) -> bool:
    job = a.bash_jobs.jobs[jid] if tool_name == "bash_jobs" else a.subagent_jobs.jobs[jid]
    return bool(job.delivered)


@pytest.mark.parametrize("tool_name", ["bash_jobs", "subagent_jobs", "timer"])
def test_simultaneous_own_completion_wins_over_followup_and_timer(rig, tool_name):
    srv = rig.add_server(FakeResponses([]))
    a = rig.agent(srv, subagent=SUB_CFG)
    msg = uniq("keep-in-inbox-followup")
    timer = json.loads(a.timers.tool({"action": "set", "label": "simul-timer", "in_s": 60}))
    w0 = rig.clock.wall
    jid = None
    if tool_name == "bash_jobs":
        jobs = rig.start_bash_bg(a, ["simul-bash"])
        jid = jobs[0].id
    elif tool_name == "subagent_jobs":
        jid = rig.start_sub_jobs(a, ["simul-sub"])[0]

    wait_args = {"action": "wait", "timeout_s": 30}
    srv.script.extend([[call(tool_name, 1, **wait_args)], [say("own done won")]])

    def trigger_all(kind, data):
        if kind == "tool_start" and data.get("name") == tool_name and not trigger_all.done:
            trigger_all.done = True
            if tool_name == "bash_jobs":
                rig.release_bash(jobs[0])
            elif tool_name == "subagent_jobs":
                rig.release_sub(jid)
                wait_until(lambda: a.subagent_jobs.jobs[jid].settled, what="subagent settled before wait check")
            rig.clock.wall = w0 + 61
            a.queue_message(msg)

    trigger_all.done = False
    add_observer(a, trigger_all)
    assert a.submit("wait with simultaneous conditions") == ("replied", "own done won")
    items = read_transcript(a.h)
    res = tool_result_map(items)[f"call_{tool_name}_1"]
    assert res["status"] == "ok"
    if tool_name in ("bash_jobs", "subagent_jobs"):
        assert res.get("reason") not in ("followup", "timer"), res
        assert [e["job_id"] for e in res["completed"]] == [jid]
        # * Own-done wins the wait, but a simultaneous timer event must still be reported.
        assert [e["id"] for e in res.get("fired_timers", [])] == [timer["id"]]
    else:
        assert res["reason"] == "timer" and [e["id"] for e in res["fired_timers"]] == [timer["id"]]
    # * Batch-scoped delivery defers follow-up delivery until after every wait in the batch finishes.
    assert sum(msg in t for t in human_texts(wire_items(srv.requests[-1]))) == 1
    assert sum(msg in t for t in human_texts(items)) == 1


def test_timeout_zero_poll_not_intercepted_by_followup_all_three(rig):
    srv = rig.add_server(FakeResponses([]))
    a = rig.agent(srv, subagent=SUB_CFG)
    jobs = rig.start_bash_bg(a, ["poll-bash"])
    jids = rig.start_sub_jobs(a, ["poll-sub"])
    timer = json.loads(a.timers.tool({"action": "set", "label": "poll-timer", "in_s": 600}))
    msg = uniq("poll-followup")
    calls = [
        call("bash_jobs", 1, action="wait", timeout_s=0),
        call("subagent_jobs", 2, action="wait", timeout_s=0),
        call("timer", 3, action="wait", timeout_s=0),
    ]
    srv.script.extend([[*calls], [say("polled")]])
    queued = []

    def queue_once(kind, data):
        if kind == "tool_start" and not queued:
            queued.append(True)
            a.queue_message(msg)

    add_observer(a, queue_once)
    assert a.submit("poll all") == ("replied", "polled")
    results = tool_result_map(read_transcript(a.h))
    for cid in ("call_bash_jobs_1", "call_subagent_jobs_2", "call_timer_3"):
        r = results[cid]
        assert r["status"] == "timed_out" and r["reason"] == "timeout" and "now" in r and "waited_s" in r
    assert sum(msg in t for t in human_texts(wire_items(srv.requests[-1]))) == 1
    assert jobs[0].settled is False and a.subagent_jobs.jobs[jids[0]].settled is False
    assert timer["id"] in read_timer_state(a.h)["timers"]


def test_multi_wait_same_batch_all_return_followup_immediately(rig):
    srv = rig.add_server(FakeResponses([]))
    a = rig.agent(srv, subagent=SUB_CFG)
    jobs = rig.start_bash_bg(a, ["mw-bash"])
    jids = rig.start_sub_jobs(a, ["mw-sub"])
    timer = json.loads(a.timers.tool({"action": "set", "label": "mw-timer", "in_s": 600}))
    msg = uniq("multiwait-followup")
    calls = [
        call("bash_jobs", 1, action="wait", timeout_s=60),
        call("subagent_jobs", 2, action="wait", timeout_s=60),
        call("timer", 3, action="wait", timeout_s=60),
        call("bash_jobs", 4, action="wait", timeout_s=60),
    ]
    srv.script.extend([[*calls], [say("multi handled")]])
    queued = []

    def queue_once(kind, data):
        if kind == "tool_start" and not queued:
            queued.append(True)
            a.queue_message(msg)

    add_observer(a, queue_once)
    assert a.submit("multi waits") == ("replied", "multi handled")
    results = tool_result_map(read_transcript(a.h))
    for cid in ("call_bash_jobs_1", "call_subagent_jobs_2", "call_timer_3", "call_bash_jobs_4"):
        assert results[cid]["status"] == "ok" and results[cid]["reason"] == "followup"
    last_wire = wire_items(srv.requests[-1])
    ids_in_wire = [i["call_id"] for i in last_wire if i.get("type") == "function_call_output"]
    for cid in ("call_bash_jobs_1", "call_subagent_jobs_2", "call_timer_3", "call_bash_jobs_4"):
        assert ids_in_wire.count(cid) == 1
    assert sum(msg in t for t in human_texts(last_wire)) == 1
    assert jobs[0].settled is False and a.subagent_jobs.jobs[jids[0]].settled is False
    assert timer["id"] in read_timer_state(a.h)["timers"]


def test_unqueue_before_and_after_early_followup(rig):
    srv = rig.add_server(FakeResponses([]))
    a = rig.agent(srv)
    jobs = rig.start_bash_bg(a, ["unqueue-job"])
    srv.script.append([say("after")])
    msg1, msg2 = uniq("withdraw-before"), uniq("withdraw-after")
    a.queue_message(msg1)
    assert a.has_pending_followup()
    assert a.unqueue(msg1) is True and not a.has_pending_followup()
    polled = json.loads(a.bash_jobs.tool({"action": "wait", "timeout_s": 0}))
    assert polled.get("reason") != "followup"
    assert a.unqueue(msg1) is False

    # * Early wake leaves the follow-up pending, so unqueue can still retract it before delivery.
    a.queue_message(msg2)
    res = json.loads(a.bash_jobs.tool({"action": "wait", "timeout_s": 30}))
    assert res["status"] == "ok" and res["reason"] == "followup"
    assert a.unqueue(msg2) is True and not a.has_pending_followup()
    assert a.submit("continue without withdrawn messages")[0] == "replied"
    all_items = read_transcript(a.h)
    for text in (msg1, msg2):
        assert all(text not in t for t in human_texts(all_items))
        assert all(text not in json.dumps(r) for r in srv.requests)
        assert sum(e.get("text") == text for e in journal_kind(a.h, "user")) == 0
    assert not jobs[0].settled


def test_queue_mode_and_context_only_do_not_interrupt_timer_wait_via_controller(rig, monkeypatch):
    t0 = LOCAL_NOON + 100
    rig.clock.wall = t0
    queued_msg = uniq("controller-queued-msg")
    # * Context-only notes deliver on the next loop iteration, whereas deferred queue input starts a separate turn.
    srv = rig.add_server(FakeResponses([
        [call("timer", 1, action="wait", timeout_s=3600)], [say("turn one done")], [say("queued turn done")],
    ]))
    h = rig.session_dir(srv.url)
    cwd = Path(json.loads((h / "config.json").read_text(encoding="utf-8"))["workdir"])
    cwd.mkdir(parents=True, exist_ok=True)
    with closing(control.Controller(h, cwd)) as c:
        timer = json.loads(c.agent.timers.tool({"action": "set", "label": "noninterrupt-timer", "in_s": 50}))
        condition = c.agent.timers.changed
        in_wait = threading.Event()
        real_wait = condition.wait
        notify_count = [0]
        real_notify = condition.notify_all

        def observed_wait(timeout=None):
            in_wait.set()
            return real_wait(timeout)

        def counting_notify():
            notify_count[0] += 1
            return real_notify()

        condition.wait = observed_wait
        condition.notify_all = counting_notify
        wait_done = threading.Event()
        base_obs = c.agent.observer

        def obs(kind, data):
            if kind == "tool_end" and data.get("name") == "timer":
                wait_done.set()
            if base_obs is not None:
                base_obs(kind, data)

        c.agent.observer = obs
        monkeypatch.setattr(user_shell, "run_shell", lambda cmd, cwd, limit, started=None: (0, "shell-out-marker-ok"))
        try:
            assert c.send("start turn with timer wait") == "started"
            assert in_wait.wait(10)
            rig.clock.wall = t0 + 5
            t_recv = rig.clock.wall
            assert c.send(queued_msg, mode="queue") == "queued"
            rig.clock.wall = t0 + 6
            c.shell("echo shared")  # * context_only shell input must not wake the wait.
            assert not wait_done.is_set()
            assert notify_count[0] == 0
        finally:
            rig.clock.wall = t0 + 80
            condition.wait = real_wait
            condition.notify_all = real_notify
            c.agent.timers.stop()
        wait_until(lambda: not c.busy and len(srv.requests) >= 3
                   and queued_msg in human_texts(wire_items(srv.requests[-1])),
                   what="controller turns after timer wait")

    assert len(srv.requests) == 3
    assert queued_msg not in json.dumps(wire_items(srv.requests[0]))
    assert queued_msg not in json.dumps(wire_items(srv.requests[1]))
    assert "shell-out-marker-ok" not in json.dumps(wire_items(srv.requests[0]))
    assert "shell-out-marker-ok" in json.dumps(wire_items(srv.requests[1]))
    items = read_transcript(h)
    timer_res = tool_result_map(items)["call_timer_1"]
    assert timer_res["status"] == "ok" and timer_res["reason"] == "timer"
    assert timer_res["fired_timers"][0]["id"] == timer["id"]
    arrivals = [n for n in harness_notes(items) if "user message received" in n]
    assert len(arrivals) == 1 and local_ts(t_recv) in arrivals[0] and f"delivered {local_ts(t0 + 80)}" in arrivals[0]
    assert sum(queued_msg in t for t in human_texts(items)) == 1
    shell_items = [i for i in items if i.get("role") == "user"
                   and any("shell-out-marker-ok" in t for t in human_texts([i]))]
    assert len(shell_items) == 1
    user_recs = [e for e in journal_kind(h, "user") if "shell-out-marker-ok" in str(e.get("text", ""))]
    assert len(user_recs) == 1 and user_recs[0].get("context_only") is True


@pytest.mark.parametrize("kind", ["bash_jobs", "subagent_jobs"])
def test_partial_wait_for_all_followup_wake_keeps_unacknowledged_and_inbox(rig, kind):
    srv = rig.add_server(FakeResponses([]))
    a = rig.agent(srv, subagent=SUB_CFG)
    if kind == "bash_jobs":
        jobs = rig.start_bash_bg(a, ["fp-first", "fp-second"])
        mgr = a.bash_jobs
        first_id, second_id = jobs[0].id, jobs[1].id
        rig.release_bash(jobs[0])
        first_done = lambda: jobs[0].settled
        second_done = lambda: jobs[1].settled
        release_second = lambda: rig.release_bash(jobs[1])
    else:
        ids = rig.start_sub_jobs(a, ["fp-first", "fp-second"])
        mgr = a.subagent_jobs
        first_id, second_id = ids
        rig.release_sub(first_id)
        first_done = lambda: a.subagent_jobs.jobs[first_id].settled
        second_done = lambda: a.subagent_jobs.jobs[second_id].settled
        release_second = lambda: rig.release_sub(second_id)
    wait_until(first_done, what="first job finished before follow-up wait")
    assert not second_done()

    msg = uniq("partial-followup-body")
    a.queue_message(msg)
    early = json.loads(mgr.tool({"action": "wait", "wait_for": "all", "timeout_s": 30}))
    assert early["status"] == "ok" and early["reason"] == "followup"
    assert CLOCK_RE.fullmatch(early["now"]) and isinstance(early["waited_s"], (int, float))
    assert [e["job_id"] for e in early["completed"]] == [first_id]
    assert [e["job_id"] for e in early["running"]] == [second_id]
    assert not mgr.jobs[first_id].delivered
    if kind == "bash_jobs":
        assert first_id not in mgr.staged
    # * Early wake never consumes the follow-up needed by the model.
    assert a.has_pending_followup() and a.unqueue(msg) is True

    release_second()
    wait_until(second_done, what="second job finishes after follow-up early return")
    collected = json.loads(mgr.tool({"action": "wait", "wait_for": "all", "timeout_s": 30}))
    assert collected["status"] == "ok" and collected.get("reason") not in ("timer", "followup")
    assert {e["job_id"] for e in collected["completed"]} == {first_id, second_id}


@pytest.mark.parametrize("tool_name", ["bash_jobs", "subagent_jobs"])
def test_followup_wake_works_when_timer_tool_disabled(rig, tool_name):
    srv = rig.add_server(FakeResponses([]))
    a = rig.agent(srv, timer_tool={"enabled": False}, subagent=SUB_CFG)
    assert not a.timer_enabled and "timer" not in [t["name"] for t in a.tools]
    if tool_name == "bash_jobs":
        rig.start_bash_bg(a, ["no-timer-bash"])
    else:
        rig.start_sub_jobs(a, ["no-timer-sub"])
    msg = uniq("disabled-timer-followup")
    srv.script.extend([[call(tool_name, 1, action="wait", timeout_s=30)], [say("still woken")]])
    manager = a.bash_jobs if tool_name == "bash_jobs" else a.subagent_jobs
    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = None
        with ConditionWaitProbe(manager.changed, safeguard=30.0) as probe:
            try:
                fut = pool.submit(a.submit, "wait with timer disabled")
                assert probe.entered.wait(10)
                a.queue_message(msg)
                assert fut.result(timeout=10) == ("replied", "still woken")
            finally:
                probe.close()
                if fut is None or not fut.done():
                    a.cancel()
                    _notify_managers(a)
    assert probe.notified and all(probe.notified)
    res = tool_result_map(read_transcript(a.h))[f"call_{tool_name}_1"]
    assert res["status"] == "ok" and res["reason"] == "followup"
    assert sum(msg in t for t in human_texts(read_transcript(a.h))) == 1


def test_cancel_priority_beats_followup_and_due_timer(rig):
    w0 = rig.clock.wall
    a = rig.agent(subagent=SUB_CFG)
    json.loads(a.timers.tool({"action": "set", "label": "cancel-prio", "in_s": 30}))
    rig.clock.wall = w0 + 40
    a.queue_message(uniq("prio-followup"))
    a.cancel()
    tw = json.loads(a.timers.tool({"action": "wait", "timeout_s": 0}))
    assert tw["status"] == "cancelled"


def test_threaded_queue_unqueue_and_waits_no_deadlock(rig):
    srv = rig.add_server(FakeResponses([]))
    a = rig.agent(srv, subagent=SUB_CFG)
    rig.start_bash_bg(a, ["stress-bash"])
    rig.start_sub_jobs(a, ["stress-sub"])
    json.loads(a.timers.tool({"action": "set", "label": "stress-timer", "in_s": 40}))
    barrier = threading.Barrier(8)

    def producer(idx):
        barrier.wait(timeout=10)
        for n in range(12):
            text = f"stress-{idx}-{n}"
            a.queue_message(text)
            a.queue_message(f"{text}-img", [image_part(PNG_BYTES)])
            a.queue_message(f"{text}-ctx", meta={"context_only": True})
            if n % 2 == 0:
                a.unqueue(text)

    def consumer(kind):
        barrier.wait(timeout=10)
        for n in range(6):
            if kind == "timer":
                res = json.loads(a.timers.tool({"action": "wait", "timeout_s": 0.2 if n % 2 else 1}))
            elif kind == "bash_jobs":
                res = json.loads(a.bash_jobs.tool({"action": "wait", "timeout_s": 1}))
            else:
                res = json.loads(a.subagent_jobs.tool({"action": "wait", "timeout_s": 1}))
            assert "status" in res

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(producer, i) for i in range(4)]
        futures += [pool.submit(consumer, k) for k in ("bash_jobs", "subagent_jobs", "timer", "bash_jobs")]
        try:
            rig.clock.wall += 45  # * Cross timer expiry while producers contend on locks.
            for _ in range(25):
                rig.clock.mono += 1.0
                a._wake_waiters()
                if all(f.done() for f in futures):
                    break
            for fut in futures:
                fut.result(timeout=20)
        finally:
            if not all(f.done() for f in futures):
                a.cancel()
                _notify_managers(a)
    # * Live predicate must match remaining non-context_only items once producers quiesce.
    with a._inbox_lock:
        expected_pending = any(not m.get("context_only") for m in a._inbox_meta)
    assert a.has_pending_followup() is expected_pending
    a.take_pending_with_meta(for_delivery=True)


def test_resume_delivers_overdue_timer_once_and_keeps_future_active(rig):
    w0 = LOCAL_NOON
    rig.clock.wall = w0
    srv = rig.add_server(FakeResponses([
        [call("timer", 1, action="set", label="overdue-one", in_s=30, note="resume-task"),
         call("timer", 2, action="set", label="future-one", in_s=3600)],
        [say("timers set")],
        [say("headless resumed reply")],
        [say("another resumed turn")],
    ]))
    a1 = rig.agent(srv)
    assert a1.submit("setup timers") == ("replied", "timers set")
    ids = {t["label"]: k for k, t in read_timer_state(a1.h)["timers"].items()}
    soon_id, later_id = ids["overdue-one"], ids["future-one"]
    rig.clock.wall = w0 + 120  # * 90s overdue exceeds 60s while the future timer stays pending.

    a2 = rig.track_agent(Agent(a1.h, subagent_clock=rig.clock))
    a2.log_to_stderr = False
    assert a2.run() == 0
    resume_req = srv.requests[2]
    fired = [e for i in wire_items(resume_req) for e in timers_mod.events_in(i) if e["id"] == soon_id]
    assert len(fired) == 1
    ev = fired[0]
    assert ev["phase"] == "due" and ev["overdue"] == "OVERDUE by 1m 30s" and ev["overdue_s"] == 90
    assert ev["scheduled_at"] == local_ts(w0 + 30) and ev["fired_at"] == local_ts(w0 + 120)
    assert ev["note"] == "resume-task"
    notes = harness_notes(wire_items(resume_req))
    assert any("future-one" in n and later_id in n for n in notes)
    assert all(later_id not in json.dumps(e) for e in fired)

    state = read_timer_state(a1.h)
    assert list(state["timers"]) == [later_id] and state["pending"] == []
    saved_items = read_transcript(a1.h)
    assert sum(1 for i in saved_items for e in timers_mod.events_in(i) if e["id"] == soon_id) == 1

    # * Durable acknowledgment prevents a second restart from redelivering overdue events.
    rig.clock.wall += 10
    a3 = rig.track_agent(Agent(a1.h, subagent_clock=rig.clock))
    a3.log_to_stderr = False
    assert a3.start() is True
    assert a3.submit("follow up after restart")[0] == "replied"
    all_items = read_transcript(a1.h)
    assert sum(1 for i in all_items for e in timers_mod.events_in(i) if e["id"] == soon_id) == 1
    assert list(read_timer_state(a1.h)["timers"]) == [later_id]


def test_cold_retry_resume_note_once_and_active_timer_not_duplicated(rig):
    srv = rig.add_server(FakeResponses([
        [call("timer", 1, action="set", label="resume-active-label", in_s=900)],
        [say("seed ok")],
        ("error", 400, {"error": {"type": "invalid_request_error", "message": "first fail"}}),
        ("error", 400, {"error": {"type": "invalid_request_error", "message": "second fail"}}),
        [say("retry eventually ok")],
    ]))
    a1 = rig.agent(srv)
    assert a1.submit("set timer") == ("replied", "seed ok")
    tid = next(iter(read_timer_state(a1.h)["timers"]))
    assert a1.submit("fails now")[0] == "error"
    rid1 = a1.model_retry_id()
    assert rid1

    b = rig.track_agent(Agent(a1.h, subagent_clock=rig.clock))
    b.log_to_stderr = False
    assert b.start() is True
    with b.submission(retry_id=rid1):
        assert b.submit(None)[0] == "error"
    req_retry1 = srv.requests[-1]
    resumed_notes1 = [n for n in harness_notes(wire_items(req_retry1)) if n.startswith("[harness] resumed")]
    assert len(resumed_notes1) == 1 and tid in resumed_notes1[0] and "resume-active-label" in resumed_notes1[0]
    rid2 = b.model_retry_id()
    assert rid2
    with b.submission(retry_id=rid2):
        assert b.submit(None) == ("replied", "retry eventually ok")
    req_retry2 = srv.requests[-1]
    resumed_notes2 = [n for n in harness_notes(wire_items(req_retry2)) if n.startswith("[harness] resumed")]
    assert len(resumed_notes2) == 1 and resumed_notes2[0] == resumed_notes1[0]


def test_cold_retry_keeps_exact_request_and_recovers_pending_bash_once(rig):
    srv = rig.add_server(FakeResponses([]))
    a1 = rig.agent(srv)
    jobs = rig.start_bash_bg(a1, ["recover-me"])
    job = jobs[0]
    # * Finishing before the 400 response avoids turn-end drain while still leaving the job uncollected.
    def fail_after_job_finishes(body):
        rig.release_bash(job)
        return ("error", 400, {"error": {"type": "invalid_request_error", "message": "transient 400"}})

    srv.script.append(fail_after_job_finishes)
    assert a1.submit("failing while job runs")[0] == "error"
    failed_req = srv.requests[-1]
    rid = a1.model_retry_id()
    assert rid
    assert job.settled and not job.delivered

    srv.script.extend([[call("bash", 9, command="echo retry-tool")], [say("recovered done")]])
    c = rig.track_agent(Agent(a1.h, subagent_clock=rig.clock))
    c.log_to_stderr = False
    assert c.start() is True
    with c.submission(retry_id=rid):
        assert c.submit(None) == ("replied", "recovered done")
    failed_idx = next(i for i, r in enumerate(srv.requests) if r is failed_req)
    retry_req = srv.requests[failed_idx + 1]
    assert wire_items(retry_req) == wire_items(failed_req)
    assert "DONE-recover-me" not in json.dumps(wire_items(retry_req))
    assert any("DONE-recover-me" in json.dumps(wire_items(r)) for r in srv.requests[failed_idx + 2:])
    all_items = read_transcript(a1.h)
    assert any("DONE-recover-me" in json.dumps(i) for i in all_items)
    assert all(j.delivered for j in c.bash_jobs.jobs.values())
    leftovers = json.loads(c.bash_jobs.tool({"action": "wait", "timeout_s": 0}))
    assert leftovers["completed"] == []


def test_timer_event_survives_pre_replace_transcript_failure_once(rig):
    srv = rig.add_server(FakeResponses([[say("seed saved")]]))
    a = rig.agent(srv)
    assert a.submit("persist seed turn") == ("replied", "seed saved")
    created = json.loads(a.timers.tool({"action": "set", "label": "durable-timer", "in_s": 30}))
    rig.clock.wall += 40
    transcript_path = (a.h / "transcript.json").resolve()
    fail = [True]
    real_write = atomicfile.write_bytes

    def flaky_write(path, raw, **kwargs):
        if fail[0] and Path(path).resolve() == transcript_path:
            fail[0] = False
            raise OSError("simulated pre-replace disk failure")
        return real_write(path, raw, **kwargs)

    rig.mp.setattr(atomicfile, "write_bytes", flaky_write)
    with pytest.raises(OSError):
        a.timers.deliver()
    assert fail[0] is False
    # * A failed transcript write keeps the event in the durable outbox without acknowledging it.
    st = read_timer_state(a.h)
    assert len(st["pending"]) == 1 and st["pending"][0]["id"] == created["id"] and st["timers"] == {}
    on_disk = read_transcript(a.h)
    assert all(e["id"] != created["id"] for i in on_disk for e in timers_mod.events_in(i))

    a.timers.deliver()
    a.timers.deliver()  # * Persisted events are not delivered twice.
    for path in (a.h / "transcript.json", a._last_good):
        items = json.loads(path.read_text(encoding="utf-8"))["items"]
        assert sum(1 for i in items for e in timers_mod.events_in(i) if e["id"] == created["id"]) == 1
    assert sum(1 for i in a.items for e in timers_mod.events_in(i) if e["id"] == created["id"]) == 1
    assert read_timer_state(a.h)["pending"] == []


def test_timer_store_close_after_replace_is_idempotent(rig):
    a = rig.agent()
    timers_path = (a.h / ".state" / "timers.json").resolve()
    real_write = atomicfile.write_bytes
    fail = [True]

    def close_fail_write(path, raw, **kwargs):
        result = real_write(path, raw, **kwargs)
        if fail[0] and Path(path).resolve() == timers_path:
            fail[0] = False
            raise OSError("simulated close failure after replace")
        return result

    rig.mp.setattr(atomicfile, "write_bytes", close_fail_write)
    srv = rig.add_server(FakeResponses([[call("timer", 1, action="set", label="close-ok", in_s=120)], [say("ok")]]))
    # * A fresh Agent on the same .state simulates a process restart against the same session.
    cfg_p = a.h / "config.json"
    cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
    cfg["api_base"] = srv.url
    cfg_p.write_text(json.dumps(cfg), encoding="utf-8")
    b = rig.track_agent(Agent(a.h, subagent_clock=rig.clock))
    b.log_to_stderr = False
    b.start()
    assert b.submit("set with close failure") == ("replied", "ok")
    results = tool_result_map(read_transcript(a.h))
    assert results["call_timer_1"]["status"] == "ok"
    st = read_timer_state(a.h)
    assert len(st["timers"]) == 1 and st["pending"] == []


def test_transcript_close_after_replace_with_pending_timer_keeps_single_event(rig):
    a = rig.agent()
    created = json.loads(a.timers.tool({"action": "set", "label": "close-transcript-timer", "in_s": 30}))
    rig.clock.wall += 40
    transcript_path = (a.h / "transcript.json").resolve()
    real_write = atomicfile.write_bytes
    fail = [True]

    def close_fail_write(path, raw, **kwargs):
        result = real_write(path, raw, **kwargs)
        if fail[0] and Path(path).resolve() == transcript_path:
            fail[0] = False
            raise OSError("simulated close failure after transcript replace")
        return result

    rig.mp.setattr(atomicfile, "write_bytes", close_fail_write)
    assert a.timers.deliver() is None  # * Byte verification treats close-after-replace failure as persisted.
    assert fail[0] is False
    assert read_timer_state(a.h)["pending"] == []
    for path in (a.h / "transcript.json", a._last_good):
        items = json.loads(path.read_text(encoding="utf-8"))["items"]
        assert sum(1 for i in items for e in timers_mod.events_in(i) if e["id"] == created["id"]) == 1


def test_edited_pending_timer_event_survives_rollback_save_and_api_rejection(rig):
    srv = rig.add_server(FakeResponses([
        [say("seed reply")],
        ("error", 400, {"error": {"type": "invalid_request_error", "message": "reject draft"}}),
        [say("recovered after rollback")],
    ]))
    a = rig.agent(srv)
    assert a.submit("original user text")[0] == "replied"
    items_before_edit = read_transcript(a.h)
    orig_item = next(i for i in items_before_edit
                     if i.get("role") == "user" and "original user text" in human_texts([i]))
    orig_digest = user_digest(orig_item, "openai-responses")

    # * Manual image drafts mark the transcript provisional (edited_pending=True).
    def add_draft(items):
        draft = user_item("openai-responses", "manual image draft", [PNG_BYTES])
        return [*items, draft]

    edit_transcript(a.h, add_draft)
    assert a.load_transcript_if_edited(when="between turns") is True and a.edited_pending

    created = json.loads(a.timers.tool({"action": "set", "label": "rollback-timer", "in_s": 30}))
    rig.clock.wall += 40
    a.timers.deliver()  # * Good save persists the event to draft and rollback.
    assert read_timer_state(a.h)["pending"] == []
    rb_before = json.loads(a._last_good.read_text(encoding="utf-8"))["items"]
    assert sum(1 for i in rb_before for e in timers_mod.events_in(i) if e["id"] == created["id"]) == 1

    # * Rollback after an API 400 restores _last_good, which must already hold the event.
    assert a.submit("validate edited draft") == ("replied", "recovered after rollback")
    assert not a.edited_pending
    items = read_transcript(a.h)
    assert all("manual image draft" not in t for t in human_texts(items))
    assert sum(1 for i in items for e in timers_mod.events_in(i) if e["id"] == created["id"]) == 1
    rb_after = json.loads(a._last_good.read_text(encoding="utf-8"))["items"]
    assert sum(1 for i in rb_after for e in timers_mod.events_in(i) if e["id"] == created["id"]) == 1
    orig_now = next(i for i in items if i.get("role") == "user" and "original user text" in human_texts([i]))
    assert user_digest(orig_now, "openai-responses") == orig_digest


def test_rollback_last_good_fail_after_replace_recovers_without_duplicate(rig):
    srv = rig.add_server(FakeResponses([[say("seed")]]))
    a = rig.agent(srv)
    assert a.submit("seed original") == ("replied", "seed")
    edit_transcript(a.h, lambda items: [*items, user_item("openai-responses", "draft without image", None)])
    assert a.load_transcript_if_edited(when="between turns") is True and a.edited_pending
    created = json.loads(a.timers.tool({"action": "set", "label": "rb-fail-timer", "in_s": 30}))
    rig.clock.wall += 40
    rb_path = a._last_good.resolve()
    real_write = atomicfile.write_bytes
    fail = [True]

    def close_fail_rb(path, raw, **kwargs):
        result = real_write(path, raw, **kwargs)
        if fail[0] and Path(path).resolve() == rb_path:
            fail[0] = False
            raise OSError("simulated rollback close failure after replace")
        return result

    rig.mp.setattr(atomicfile, "write_bytes", close_fail_rb)
    with pytest.raises(OSError):
        a.timers.deliver()
    assert fail[0] is False
    assert len(read_timer_state(a.h)["pending"]) == 1
    rb_now = json.loads(a._last_good.read_text(encoding="utf-8"))["items"]
    assert sum(1 for i in rb_now for e in timers_mod.events_in(i) if e["id"] == created["id"]) == 1
    draft_now = read_transcript(a.h)
    assert sum(1 for i in draft_now for e in timers_mod.events_in(i) if e["id"] == created["id"]) == 0

    a.timers.deliver()  # * Retry reconciles histories without duplicating events.
    for path in (a.h / "transcript.json", a._last_good):
        items = json.loads(path.read_text(encoding="utf-8"))["items"]
        assert sum(1 for i in items for e in timers_mod.events_in(i) if e["id"] == created["id"]) == 1
    assert read_timer_state(a.h)["pending"] == []


def test_corrupt_timers_file_not_overwritten_and_other_tools_continue(rig):
    srv = rig.add_server(FakeResponses([
        [call("timer", 1, action="list")], [call("bash", 2, command="echo still-works")], [say("survived")],
    ]))
    a = rig.agent(srv)
    timer_path = a.h / ".state" / "timers.json"
    corrupt = b"{this is not valid timer json"
    timer_path.write_bytes(corrupt)
    assert a.submit("list timers then run bash") == ("replied", "survived")
    assert timer_path.read_bytes() == corrupt
    items = read_transcript(a.h)
    results = tool_result_map(items)
    assert results["call_timer_1"]["status"] == "error" and results["call_timer_1"].get("reason")
    assert "still-works" in json.dumps(items)
    terr = [e for e in journal_kind(a.h, "tool_error") if e.get("call_id") == "call_timer_1"]
    tok = [e for e in journal_kind(a.h, "tool_result") if e.get("call_id") == "call_timer_1"]
    assert len(terr) == 1 and tok == []


def test_failed_timers_json_write_keeps_timer_armed_for_retry(rig):
    a = rig.agent()
    created = json.loads(a.timers.tool({"action": "set", "label": "store-fail-timer", "in_s": 30}))
    rig.clock.wall += 40
    timer_path = (a.h / ".state" / "timers.json").resolve()
    before_raw = timer_path.read_bytes()
    real_write = atomicfile.write_bytes
    fail = [True]

    def fail_timer_store(path, raw, **kwargs):
        if fail[0] and Path(path).resolve() == timer_path:
            fail[0] = False
            raise OSError("simulated timers.json write failure before replace")
        return real_write(path, raw, **kwargs)

    rig.mp.setattr(atomicfile, "write_bytes", fail_timer_store)
    with pytest.raises(OSError):
        a.timers.deliver()
    assert fail[0] is False and timer_path.read_bytes() == before_raw
    # * A failed state write must leave the timer armed and unclaimed for a later attempt.
    st = json.loads(timer_path.read_bytes())
    assert created["id"] in st["timers"] and st["pending"] == []
    a.timers.deliver()
    st2 = read_timer_state(a.h)
    assert st2["timers"] == {} and st2["pending"] == []
    assert sum(1 for i in read_transcript(a.h) for e in timers_mod.events_in(i) if e["id"] == created["id"]) == 1


def test_fork_does_not_inherit_parent_timers(rig):
    srv = rig.add_server(FakeResponses([[say("parent turn")]]))
    parent = rig.agent(srv)
    created = json.loads(parent.timers.tool({"action": "set", "label": "parent-only-timer", "in_s": 600}))
    assert parent.submit("parent message")[0] == "replied"
    fork_dir = session.fork(parent.h)
    child = rig.track_agent(Agent(fork_dir, subagent_clock=rig.clock))
    child.log_to_stderr = False
    assert child.start() is True
    listed = json.loads(child.timers.tool({"action": "list"}))
    assert listed["timers"] == [] and created["id"] not in json.dumps(listed)
    child_set = json.loads(child.timers.tool({"action": "set", "label": "child-only-timer", "in_s": 600}))
    assert child_set["status"] == "ok"
    parent_listed = json.loads(parent.timers.tool({"action": "list"}))
    assert [t["label"] for t in parent_listed["timers"]] == ["parent-only-timer"]


def test_timer_tool_disabled_hides_tool_note_events_but_keeps_saved_timers(rig):
    srv = rig.add_server(FakeResponses([
        [say("enabled turn")],
        [call("timer", 1, action="list")], [say("disabled turn reply")],
    ]))
    a1 = rig.agent(srv)
    t_created = json.loads(a1.timers.tool({"action": "set", "label": "hidden-saved-timer", "in_s": 60}))
    assert a1.submit("turn with enabled timer")[0] == "replied"
    raw_before = (a1.h / ".state" / "timers.json").read_bytes()
    cfg_p = a1.h / "config.json"
    cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
    cfg["timer_tool"] = {"enabled": False}
    cfg_p.write_text(json.dumps(cfg), encoding="utf-8")
    rig.clock.wall += 120  # * Wall clock passes fire_at while disabled.

    a2 = rig.track_agent(Agent(a1.h, subagent_clock=rig.clock))
    a2.log_to_stderr = False
    a2.start()
    assert not a2.timer_enabled and "timer" not in [t["name"] for t in a2.tools]
    assert timers_mod.PROMPT_NOTE not in a2.prompt
    assert a2.submit("next message while disabled") == ("replied", "disabled turn reply")
    req = srv.requests[-1]
    names = [s.get("function", s)["name"] for s in req["tools"]]
    assert "timer" not in names and timers_mod.PROMPT_NOTE not in req["instructions"]
    assert all(e["id"] != t_created["id"] for i in wire_items(req) for e in timers_mod.events_in(i))
    assert t_created["id"] not in "".join(harness_notes(wire_items(req)))
    results = tool_result_map(read_transcript(a1.h))
    assert results["call_timer_1"]["status"] == "error"
    terr = [e for e in journal_kind(a1.h, "tool_error") if e.get("call_id") == "call_timer_1"]
    assert len(terr) == 1
    assert (a1.h / ".state" / "timers.json").read_bytes() == raw_before


def test_vanilla_preserves_foreground_bash_and_subagent_and_disables_timer(rig, monkeypatch):
    relay_file = rig.tmp_path / "fake-relay.ps1"
    relay_file.write_text("# offline stub path\n", encoding="utf-8")
    sub_cfg = dict(SUB_CFG, relay_script=str(relay_file))
    srv = rig.add_server(FakeResponses([
        [call("bash", 1, command="echo vanilla-bash-output")], [say("vanilla bash done")],
        [call("subagent", 2, description="fg child", prompt="run fg task")], [say("vanilla sub done")],
    ]))
    a = rig.agent(srv, subagent=sub_cfg, timer_tool={"enabled": True})
    assert "timer" in [t["name"] for t in a.tools] and "subagent" in [t["name"] for t in a.tools]
    timer = json.loads(a.timers.tool({"action": "set", "label": "vanilla-hidden-timer", "in_s": 30}))
    cfg_before = (a.h / "config.json").read_bytes()

    monkeypatch.setenv(shellenv.ENV_VANILLA, "1")
    assert not a.timer_enabled

    assert a.submit("run foreground bash under vanilla") == ("replied", "vanilla bash done")
    rig.clock.wall += 120  # * Wall clock passes fire_at under vanilla.
    assert a.submit("run foreground subagent under vanilla") == ("replied", "vanilla sub done")
    req1, req3 = srv.requests[0], srv.requests[-1]
    # * Public submit refreshes optional settings itself; wire tools must drop timer and bash_jobs only there.
    for req in (req1, req3):
        wire_names = [s.get("function", s)["name"] for s in req["tools"]]
        assert "timer" not in wire_names and "bash_jobs" not in wire_names
        assert "bash" in wire_names and "subagent" in wire_names
        assert timers_mod.PROMPT_NOTE not in req["instructions"]
    assert (a.h / "config.json").read_bytes() == cfg_before  # * Vanilla leaves persisted config untouched.
    items = read_transcript(a.h)
    assert all(timer["id"] not in json.dumps(res) for res in tool_result_map(items).values())
    assert all(timer["id"] not in n for n in harness_notes(items))
    assert timer["id"] in read_timer_state(a.h)["timers"]
    sub_res = next(r for k, r in tool_result_map(items).items() if k.startswith("call_subagent_"))
    assert sub_res["status"] == "ok" and "child-answer-" in sub_res["summary"]
    assert "fired_timers" not in sub_res and "active_timers" not in sub_res
    assert any(i.get("call_id") == "call_bash_1" and "vanilla-bash-output" in str(i.get("output")) for i in items)


def test_no_tools_env_disables_timer_and_prompt_note(rig, monkeypatch):
    srv = rig.add_server(FakeResponses([[call("timer", 1, action="list")], [say("no tools reply")]]))
    a = rig.agent(srv)
    monkeypatch.setenv(shellenv.ENV_DISABLE_TOOLS, "1")
    assert a.tools == [] and not a.timer_enabled
    assert a.submit("try tools disabled") == ("replied", "no tools reply")
    req = srv.requests[0]
    assert req["tools"] == [] and timers_mod.PROMPT_NOTE not in req["instructions"]
    assert timers_mod.PROMPT_NOTE not in a.prompt
    assert tool_result_map(read_transcript(a.h))["call_timer_1"]["status"] == "error"
    terr = [e for e in journal_kind(a.h, "tool_error") if e.get("call_id") == "call_timer_1"]
    assert len(terr) == 1


def test_ws_cold_retry_two_steers_idle_only_first_and_separate_clock_segments(rig):
    http_srv = rig.add_server(FakeResponses([
        [say("seed reply")],
        ("error", 400, {"error": {"type": "invalid_request_error", "message": "bad input"}}),
    ]))
    w_prev = LOCAL_NOON
    rig.clock.wall = w_prev
    a1 = rig.agent(http_srv)
    a1.meta["t0"] = w_prev
    assert a1.submit("seed message")[0] == "replied"
    assert a1.submit("failing msg")[0] == "error"
    rid = a1.model_retry_id()
    assert rid
    assert json.loads((a1.h / ".state" / "meta.json").read_text())["last_activity_at"] == w_prev

    ws_srv = rig.add_server(FakeMultiSteerWS([
        {"output": [say("ws part 1")],
         "steers": [{"accept": True, "output": [say("ws part 2")]},
                    {"accept": True, "output": [say("ws part 3")]}]},
    ]))
    cfg_p = a1.h / "config.json"
    cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
    cfg.update(api_base=ws_srv.url, mid_turn_steering=True)
    cfg_p.write_text(json.dumps(cfg), encoding="utf-8")

    w_s1 = w_prev + 300
    rig.clock.wall = w_s1
    b = rig.track_agent(Agent(a1.h, subagent_clock=rig.clock))
    b.log_to_stderr = False
    assert b.start() is True and b._resumed
    b.steerable = True
    assert b.meta["last_activity_at"] == w_prev

    state = {"created": [], "completed_activity": [], "after_delivery": [], "at_r3": None,
             "cont1": threading.Event()}

    def on_stream(kind, data):
        if kind == "response.created":
            state["created"].append(((data.get("response") or {}).get("id"),
                                     b.meta["last_activity_at"], rig.clock.wall))
            if len(state["created"]) == 2:
                # * Steer 2 arrives 20s after continuation 1 accepted_at on the same calendar date.
                rig.clock.wall = state["created"][-1][2] + 20
                state["cont1"].set()
            elif len(state["created"]) == 3:
                state["at_r3"] = b.meta["last_activity_at"]
                rig.clock.wall = rig.clock.wall + 45  # * Advance wall during continuation 2 generation.
        elif kind == "response.completed":
            state["completed_activity"].append(b.meta["last_activity_at"])

    b.stream_listener = on_stream

    def on_obs(kind, data):
        if kind == "delivered" and data.get("steered"):
            state["after_delivery"].append(b.meta["last_activity_at"])

    b.observer = on_obs

    def run_retry():
        with b.submission(retry_id=rid):
            return b.submit(None)

    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(run_retry)
        try:
            assert ws_srv.steer_waits.get(timeout=10) == 0
            b.queue_message("first steer")
            assert state["cont1"].wait(10)
            b.queue_message("second steer")
            status, _ = fut.result(timeout=20)
            assert status == "replied"
        finally:
            if not fut.done():
                b.cancel()

    assert len(ws_srv.creates) == 1 and len(http_srv.requests) == 2
    assert len(ws_srv.steers) == 2
    t_recv2 = w_s1 + 20  # * Clock stayed fixed until continuation 1 response.created, so w_acc1 == w_s1.
    segs0 = ws_srv.steers[0]["input"].split("\n\n")
    segs1 = ws_srv.steers[1]["input"].split("\n\n")
    assert segs0[0] == "first steer" and segs1[0] == "second steer"
    assert segs0[-1].startswith("[harness]") and local_ts(w_s1) in segs0[-1]
    assert "idle 5m" in segs0[-1] and local_ts(w_prev) in segs0[-1]
    assert segs1[-1].startswith("[harness]") and local_ts(t_recv2) in segs1[-1] and "idle" not in segs1[-1]

    items = read_transcript(a1.h)
    clock_notes = [n for n in harness_notes(items) if n.startswith("[harness] steering message received")]
    assert len(clock_notes) == 2
    assert local_ts(w_s1) in clock_notes[0] and "idle 5m" in clock_notes[0] and local_ts(w_prev) in clock_notes[0]
    assert local_ts(t_recv2) in clock_notes[1] and "idle" not in clock_notes[1]

    # * Append-only delivery keeps user text intact and orders each clock note after its steer.
    idx_u1 = next(i for i, it in enumerate(items) if "first steer" in human_texts([it]) and
                  any(t == "first steer" for t in human_texts([it])))
    idx_u2 = next(i for i, it in enumerate(items) if any(t == "second steer" for t in human_texts([it])))
    idx_c1 = next(i for i, it in enumerate(items) if clock_notes[0] in harness_notes([it]))
    idx_c2 = next(i for i, it in enumerate(items) if clock_notes[1] in harness_notes([it]))
    assert idx_u1 < idx_c1 < idx_u2 < idx_c2
    assert sum("first steer" == t for t in human_texts(items)) == 1
    assert sum("second steer" == t for t in human_texts(items)) == 1
    saved_meta = json.loads((a1.h / ".state" / "meta.json").read_text(encoding="utf-8"))
    orig_digests = {e["original_digest"] for e in saved_meta["user_origins"]["entries"]}
    assert user_digest(items[idx_u1], "openai-responses") in orig_digests
    assert user_digest(items[idx_u2], "openai-responses") in orig_digests

    # * last_activity_at tracks confirmed response.created, never late preview replay or later wall time.
    assert len(state["created"]) == 3
    w_acc1 = state["created"][1][2]
    w_acc2 = state["created"][2][2]
    assert w_acc1 == w_s1 and w_acc2 == t_recv2
    assert state["created"][1][1] == w_acc1 and state["created"][2][1] == w_acc2
    assert state["at_r3"] == w_acc2 and state["completed_activity"][-1] == w_acc2
    assert state["after_delivery"] == [w_acc2, w_acc2]


def test_ws_context_only_steer_does_not_consume_resume_flag(rig):
    fail = ("error", 400, {"error": {"type": "invalid_request_error", "message": "retryable bad input"}})
    seed_srv = rig.add_server(FakeResponses([[say("seed")], fail]))
    rig.clock.wall = LOCAL_NOON
    a1 = rig.agent(seed_srv)
    assert a1.submit("seed prompt") == ("replied", "seed")
    assert a1.submit("failed prompt")[0] == "error"
    rid = a1.model_retry_id()
    assert rid

    ws_srv = rig.add_server(FakeMultiSteerWS([
        {"output": [say("c1")], "steers": [{"accept": True, "output": [say("c2")]},
                                           {"accept": True, "output": [say("c3")]}]},
    ]))
    cfg_p = a1.h / "config.json"
    cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
    cfg.update(api_base=ws_srv.url, mid_turn_steering=True)
    cfg_p.write_text(json.dumps(cfg), encoding="utf-8")
    b = rig.track_agent(Agent(a1.h, subagent_clock=rig.clock))
    b.log_to_stderr = False
    assert b.start() is True and b._resumed
    b.steerable = True

    cont1 = threading.Event()
    count = [0]

    def on_stream(kind, data):
        if kind == "response.created":
            count[0] += 1
            if count[0] == 2:
                cont1.set()

    b.stream_listener = on_stream
    t_ctx, t_user = LOCAL_NOON + 100, LOCAL_NOON + 115

    def run_retry():
        with b.submission(retry_id=rid):
            return b.submit(None)

    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(run_retry)
        try:
            assert ws_srv.steer_waits.get(timeout=10) == 0
            rig.clock.wall = t_ctx
            b.queue_message("ctx only steer", meta={"context_only": True})
            assert cont1.wait(10)
            rig.clock.wall = t_user
            # * Only confirmed user steers may consume resume or idle-suppression state.
            assert b._resumed
            b.queue_message("user after ctx")
            assert fut.result(timeout=20)[0] == "replied"
        finally:
            if not fut.done():
                b.cancel()

    assert not b._resumed and not b.has_pending_followup()
    wire0 = ws_srv.steers[0]["input"].split("\n\n")
    assert wire0[0] == "ctx only steer" and all("message received" not in seg for seg in wire0)
    wire1 = ws_srv.steers[1]["input"].split("\n\n")
    assert wire1[0] == "user after ctx"
    wire1_clock = wire1[-1]
    assert local_ts(t_user) in wire1_clock and "idle" in wire1_clock

    items = read_transcript(a1.h)
    clock_notes = [n for n in harness_notes(items) if n.startswith("[harness] steering message received")]
    assert len(clock_notes) == 1 and local_ts(t_user) in clock_notes[0] and "idle" in clock_notes[0]
    assert clock_notes[0].startswith(f"[harness] steering message received {local_ts(t_user)}")
    assert f"since {local_ts(t_ctx)}" in clock_notes[0]
    assert sum("ctx only steer" == t for t in human_texts(items)) == 1
    assert sum("user after ctx" == t for t in human_texts(items)) == 1


def test_ws_unconfirmed_steer_keeps_inbox_and_resume_flag_until_next_turn(rig):
    fail = ("error", 400, {"error": {"type": "invalid_request_error", "message": "retryable bad input"}})
    seed_srv = rig.add_server(FakeResponses([[say("seed")], fail]))
    rig.clock.wall = LOCAL_NOON
    a1 = rig.agent(seed_srv)
    assert a1.submit("seed prompt") == ("replied", "seed")
    assert a1.submit("failed prompt")[0] == "error"
    rid = a1.model_retry_id()
    assert rid

    ws_srv = rig.add_server(FakeMultiSteerWS([
        {"output": [say("held without cont")], "steers": [{"accept": False, "output": []}]},
        [say("next turn reply")],
    ]))
    cfg_p = a1.h / "config.json"
    cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
    cfg.update(api_base=ws_srv.url, mid_turn_steering=True)
    cfg_p.write_text(json.dumps(cfg), encoding="utf-8")
    b = rig.track_agent(Agent(a1.h, subagent_clock=rig.clock))
    b.log_to_stderr = False
    assert b.start() is True and b._resumed
    b.steerable = True
    rig.clock.wall = LOCAL_NOON + 45

    def run_retry():
        with b.submission(retry_id=rid):
            return b.submit(None)

    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(run_retry)
        try:
            assert ws_srv.steer_waits.get(timeout=10) == 0
            b.queue_message("unconfirmed user text")
            assert fut.result(timeout=20)[0] == "replied"
        finally:
            if not fut.done():
                b.cancel()
    # * An unconfirmed steer leaves the inbox item and cold-retry resume flag intact.
    assert b.has_pending_followup() and b._resumed
    assert "unconfirmed user text" not in human_texts(read_transcript(a1.h))
    assert len(ws_srv.steers) == 1

    rig.clock.wall = LOCAL_NOON + 120
    assert b.submit("next prompt")[0] == "replied"
    items = read_transcript(a1.h)
    assert not b.has_pending_followup() and not b._resumed
    assert sum("unconfirmed user text" == t for t in human_texts(items)) == 1
    arrivals = [n for n in harness_notes(items)
                if n.startswith((f"[harness] user message received {local_ts(LOCAL_NOON + 45)}",
                                 f"[harness] steering message received {local_ts(LOCAL_NOON + 45)}"))]
    assert len(arrivals) == 1 and "delivered" in arrivals[0]
    assert sum("unconfirmed user text" == t for t in human_texts(wire_items(ws_srv.creates[-1]))) == 1


def test_warn_and_due_both_deliver_after_long_sleep_jump(rig):
    w0 = LOCAL_NOON
    rig.clock.wall = w0
    srv = rig.add_server(FakeResponses([
        [call("timer", 1, action="wait", timeout_s=86400)], [say("both delivered")],
    ]))
    a = rig.agent(srv)
    created = json.loads(a.timers.tool({"action": "set", "label": "sleep-jump-timer", "kind": "deadline",
                                        "in_s": 60, "warn_before_s": 30}))

    def jump_past_both(kind, data):
        if kind == "tool_start" and data.get("name") == "timer":
            rig.clock.wall = w0 + 150  # * warn is 120s overdue and due is 90s overdue.
            a.timers.stop()

    add_observer(a, jump_past_both)
    assert a.submit("wait through long sleep") == ("replied", "both delivered")
    res = tool_result_map(read_transcript(a.h))["call_timer_1"]
    assert res["status"] == "ok" and res["reason"] == "timer"
    fired = res["fired_timers"]
    assert [e["phase"] for e in fired] == ["warning", "due"]
    assert [e["overdue_s"] for e in fired] == [120, 90]
    assert [e["overdue"] for e in fired] == ["OVERDUE by 2m", "OVERDUE by 1m 30s"]
    assert [e["scheduled_at"] for e in fired] == [local_ts(w0 + 30), local_ts(w0 + 60)]
    assert all(e["id"] == created["id"] and e["fired_at"] == local_ts(w0 + 150) for e in fired)
    st = read_timer_state(a.h)
    assert st["timers"] == {} and st["pending"] == []
    items = read_transcript(a.h)
    for phase in ("warning", "due"):
        assert sum(1 for i in items for e in timers_mod.events_in(i)
                   if e["id"] == created["id"] and e["phase"] == phase) == 1


def test_cancel_after_claim_due_recovers_event_once_on_restart(rig):
    srv = rig.add_server(FakeResponses([[say("seed reply")], [say("after restart")]]))
    a1 = rig.agent(srv)
    created = json.loads(a1.timers.tool({"action": "set", "label": "claimed-before-cancel", "in_s": 30}))
    assert a1.submit("seed turn")[0] == "replied"
    rig.clock.wall += 40
    claimed = a1.timers.claim_due()  # * Public claim persists the phase into the durable outbox.
    assert [e["id"] for e in claimed] == [created["id"]]
    a1.cancel()  # * Cancel before the claimed event reaches transcript.

    # * A fresh lease recovers the durable pending outbox and delivers each phase once.
    b = rig.track_agent(Agent(a1.h, subagent_clock=rig.clock))
    b.log_to_stderr = False
    assert b.start() is True
    assert b.submit("turn after cancel/restart") == ("replied", "after restart")
    items = read_transcript(a1.h)
    assert sum(1 for i in items for e in timers_mod.events_in(i) if e["id"] == created["id"]) == 1
    st = read_timer_state(a1.h)
    assert st["pending"] == [] and created["id"] not in st["timers"]


def test_controller_leftover_steer_handoff_uses_immutable_receipt(rig):
    leftover_msg = uniq("leftover-steer-msg")
    p_wall = LOCAL_NOON
    rig.clock.wall = p_wall
    srv = rig.add_server(FakeResponses([]))
    h = rig.session_dir(srv.url)
    cwd = Path(json.loads((h / "config.json").read_text(encoding="utf-8"))["workdir"])
    cwd.mkdir(parents=True, exist_ok=True)

    srv.script.extend([
        [call("bash", 1, command="echo before-leftover")],
        [say("turn 1 final")],
        [say("leftover handoff reply")],
    ])
    with closing(control.Controller(h, cwd)) as c:
        base_obs = c.agent.observer

        def obs(kind, data):
            if kind == "tool_end" and data.get("name") == "bash":
                rig.clock.wall = p_wall + 30
            if base_obs is not None:
                base_obs(kind, data)

        c.agent.observer = obs
        original_reply = srv.script[1]

        def queue_inside_reply(body):
            rig.clock.wall = p_wall + 50
            c.send(leftover_msg, mode="steer")  # * Busy controller queues a steer at t=p+50.
            rig.clock.wall = p_wall + 115       # * Delivery at t=p+115 follows activity at t=p+30.
            return original_reply

        srv.script[1] = queue_inside_reply
        assert c.send("turn one") == "started"
        wait_until(lambda: not c.busy and any(leftover_msg in human_texts(wire_items(r)) for r in srv.requests),
                   what="leftover steer handoff turn")
        json.dumps(c.state())

    items = read_transcript(h)
    arrivals = [n for n in harness_notes(items) if "steering message received" in n and local_ts(p_wall + 50) in n]
    assert len(arrivals) == 1
    note = arrivals[0]
    assert f"delivered {local_ts(p_wall + 115)}" in note
    # * Idle compares receipt time to previous activity, so 65s delivery lag alone does not trigger idle.
    assert "idle" not in note and f"since {local_ts(p_wall + 30)}" not in note
    assert sum(leftover_msg in t for t in human_texts(items)) == 1
