"""Server-sent events for one session: cursor parsing, hello and replay assembly, framing and the stream loop.

The controller owns sequence numbers, the replay ring, listeners and publication policy; this module owns the
wire format and connection lifecycle. It calls only the controller's public state and lock/listener members.
"""
from __future__ import annotations

import json
import queue
import re
from typing import Any

from freehand.runtime.agent import COMMAND_TOOLS

PING_S = 15.0                  # a comment line this often keeps an idle event stream open through proxies and sleeps
_CURSOR = re.compile(r"[0-9]{1,16}")
_CARRIED_STATE_KEYS = ("context_tokens", "context_window", "context_share", "cost", "run_cost", "compacted_tokens",
                       "keepalive", "background_jobs", "bash_jobs", "todos", "todos_error", "todos_preserved")
_CARRIED_STATE_PREFIXES = ("compacted_", "subagents_", "root_cost_", "team_")
_OMITTED_REPLAY_TYPES = ("usage", "keepalive", "todos")
_RESYNC_BOUNDARY_TOOLS = (*COMMAND_TOOLS, "bash_jobs", "subagent", "subagent_jobs")


def cursor(raw: str | None) -> int | None:
    """An invalid cursor represents a gap. Force a snapshot instead of silently skipping events."""
    if raw is None:
        return None
    return int(raw) if _CURSOR.fullmatch(raw) else -1


def event_cursors(headers: Any, query: dict[str, str]) -> tuple[int | None, int | None]:
    """Session and child-job replay cursors: Last-Event-ID wins over *after*, child jobs have their own cursor."""
    after = cursor(headers.get("Last-Event-ID") or query.get("after"))
    jobs_after = cursor(query.get("jobs_after"))
    return after, jobs_after


def frame(event: dict[str, Any] | None) -> str:
    """One SSE frame; None is the keep-alive ping comment."""
    if event:
        eid = f"id: {event['seq']}\n" if "seq" in event else ""
        return f"{eid}data: {json.dumps(event, ensure_ascii=False)}\n\n"
    return ": ping\n\n"


def carried_state(state: dict[str, Any]) -> dict[str, Any]:
    """State fields replayed conversation events must keep consistent with the hello snapshot."""
    usage = {key: state[key] for key in _CARRIED_STATE_KEYS}
    usage.update((key, value) for key, value in state.items() if key.startswith(_CARRIED_STATE_PREFIXES))
    return usage


def replay_events(missed: list[dict[str, Any]] | tuple[dict[str, Any], ...],
                  usage: dict[str, Any]) -> list[dict[str, Any]]:
    """Replayed conversation events keep the current plan, usage and warming state advertised by hello."""
    out: list[dict[str, Any]] = []
    for event in missed:
        if event.get("type") in _OMITTED_REPLAY_TYPES:
            continue
        if isinstance(event.get("state"), dict):
            event = {**event, "state": {**event["state"], **usage}}
        out.append(event)
    return out


def _register(c: Any, after: int | None, jobs_after: int | None) -> tuple[queue.Queue[dict[str, Any]],
                                                                           dict[str, Any], Any, dict[str, Any]]:
    """Register this connection's inbox under the controller lock and capture the hello snapshot."""
    inbox: queue.Queue[dict[str, Any]] = queue.Queue()
    jobs: dict[str, dict[str, Any]] = {}
    commands: dict[str, dict[str, Any]] = {}
    returned = []
    with c.lock:
        # * A rewind must not pair pre-rewind revisions with a post-rewind snapshot.
        state = c.state()
        cursor_seq = after if after is not None else jobs_after
        gap = c.replay_after(cursor_seq) if cursor_seq is not None else None
        missed = gap if after is not None else None
        jobs_resync = cursor_seq is not None and gap is None
        if cursor_seq is not None and (after is None or gap is None):
            # * Drafts and their images have no journal entry, even in a second history snapshot.
            draft_events = gap or ()
            if gap is None and 0 <= cursor_seq < c.seq:
                # * A missing prefix requires resync, but rewind clears the buffer and only newer drafts survive.
                draft_events = (event for event in c.buffer if event["seq"] > cursor_seq)
            for ev in draft_events:
                if ev["type"] == "returned":
                    returned.append(ev)
                elif ev["type"] == "turn_end" and (ev.get("give_back") or ev.get("returned_images")):
                    returned.append({"type": "returned", "seq": ev["seq"], "texts": ev.get("give_back", []),
                                     "images": ev.get("returned_images", []), "not_sent": ev.get("not_sent", [])})
            # * A turn can start or finish in the snapshot gap. Only turn-starting messages have a history dedup key.
            jobs_resync = jobs_resync or any(
                ev["type"] in ("external", "retry_started", "turn_end")
                or (ev["type"] == "user" and not ev.get("queued"))
                or (ev["type"] in ("tool_start", "tool_end") and ev.get("name") in _RESYNC_BOUNDARY_TOOLS)
                for ev in gap or ())
            if not jobs_resync:
                jobs = {ev["job_id"]: ev for ev in gap if ev["type"] == "subagent_job"}
                commands = {ev["job_id"]: ev for ev in gap if ev["type"] == "bash_job"}
        c.listeners.append(inbox.put)
        hello_seq = after if missed else c.seq
    hello = {"type": "hello", "state": state, "resumed": after is not None and missed is not None,
             "seq": hello_seq, "jobs_resync": jobs_resync, "jobs": list(jobs.values()),
             "bash_jobs": list(commands.values()), **({"returned": returned} if returned else {})}
    return inbox, hello, missed, state


def stream(host: Any, c: Any, after: int | None = None, jobs_after: int | None = None,
           ping_s: float = PING_S) -> None:
    """Server-sent events: the session's state first, then any missed buffered events (Last-Event-ID), then live."""
    inbox, hello, missed, state = _register(c, after, jobs_after)
    try:
        host.send_response(200)
        host.send_header("Content-Type", "text/event-stream; charset=utf-8")
        host.send_header("Cache-Control", "no-store")
        host.send_header("Connection", "close")
        host.end_headers()
        host.close_connection = True
        pending: list[dict[str, Any]] = [hello, *replay_events(missed or (), carried_state(state))]
        while True:
            if pending:
                event: dict[str, Any] | None = pending.pop(0)
            else:
                try:
                    event = inbox.get(timeout=ping_s)
                except queue.Empty:
                    event = None
            host.wfile.write(frame(event).encode("utf-8"))
            host.wfile.flush()
    except (BrokenPipeError, ConnectionResetError, OSError):
        pass
    finally:
        with c.lock:
            if inbox.put in c.listeners:
                c.listeners.remove(inbox.put)
