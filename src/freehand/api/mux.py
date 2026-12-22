"""Multiplexed multi-session event stream: channel rings, bounded subscriptions and ticket validation.

Each Controller owns two independent channels (`events` and `jobs`) with their own cursors and replay rings.
A multiplex subscription registers on those channels and buffers live records in bounded per-channel queues;
the HTTP handler owns only ticket consumption and request framing. This module uses the standard library only
and never imports the server, controller or workbench modules, keeping dependencies one-way.
"""
from __future__ import annotations

import json
import threading
import time
from collections import deque
from functools import partial
from typing import Any, Callable

MUX_TICKET_TTL_S = 120.0       # single-use stream ticket lifetime
EVENTS = "events"
JOBS = "jobs"
CHANNELS = (EVENTS, JOBS)
CURSOR_FIELDS = {EVENTS: "event_cursor", JOBS: "jobs_cursor"}
JOB_EVENT_TYPES = frozenset({"subagent_job", "bash_job"})
HISTORY_MAX = 500              # one ring per channel, so jobs traffic never evicts conversation events
LIVE_LIMIT = 256               # per (session, channel): overflow becomes an explicit resync, never silent loss
MAX_CURSOR = 10**16 - 1        # 16 decimal digits, matching the legacy Last-Event-ID and after parsers

SessionBinding = tuple[str, int | None, int | None]


class TicketRequestError(ValueError):
    """A POST /api/events/ticket body that does not match the exact cursor-map contract."""


class StreamForbidden(Exception):
    """GET /api/events carried no valid, live, single-use stream ticket."""


class MuxError(Exception):
    """A fail-closed stream setup error reported as a normal JSON API error before SSE headers."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def _parse_cursor(value: Any, field: str) -> int | None:
    # ? bool is an int subclass, so an explicit type check keeps true/false from becoming cursors.
    if value is None:
        return None
    if type(value) is not int:
        raise TicketRequestError(f"{field} must be null or a non-negative integer.")
    if value < 0 or value > MAX_CURSOR:
        raise TicketRequestError(f"{field} must be between 0 and {MAX_CURSOR}.")
    return value


def parse_ticket_request(data: Any) -> tuple[SessionBinding, ...]:
    """Validate the strict request body and preserve the caller's session order."""
    if not isinstance(data, dict):
        raise TicketRequestError("The ticket request body must be a JSON object.")
    if set(data) != {"sessions"}:
        raise TicketRequestError("The ticket request must contain only a sessions object.")
    sessions = data["sessions"]
    if not isinstance(sessions, dict):
        raise TicketRequestError("sessions must be an object keyed by session id.")
    if not sessions:
        raise TicketRequestError("Choose at least one session.")
    bindings: list[SessionBinding] = []
    for sid, entry in sessions.items():
        if not isinstance(sid, str) or not sid:
            raise TicketRequestError("Each session id must be a non-empty string.")
        if not isinstance(entry, dict) or set(entry) != {"event_cursor", "jobs_cursor"}:
            raise TicketRequestError("Each session needs event_cursor and jobs_cursor, and nothing else.")
        bindings.append((sid, _parse_cursor(entry["event_cursor"], "event_cursor"),
                         _parse_cursor(entry["jobs_cursor"], "jobs_cursor")))
    return tuple(bindings)


class SessionChannels:
    """Two independent replay rings and subscriber lists owned by one Controller.

    The owning Controller's lock serializes all access. `publish` is called from Controller.emit while that
    lock is held, so channel cursors and live publication stay in the same order as the legacy listener list.
    """

    def __init__(self, sid: str = "") -> None:
        self.sid = sid
        self.cursors: dict[str, int] = {channel: 0 for channel in CHANNELS}
        self.history: dict[str, deque[dict[str, Any]]] = {
            channel: deque(maxlen=HISTORY_MAX) for channel in CHANNELS}
        self.subscribers: list[Callable[[str, dict[str, Any]], Any]] = []
        self.resync_subscribers: list[Callable[[str, str, str], Any]] = []

    @staticmethod
    def classify(event: dict[str, Any]) -> str:
        """Put job revisions on their own channel so their ring cannot evict conversation events."""
        return JOBS if event.get("type") in JOB_EVENT_TYPES else EVENTS

    def publish(self, event: dict[str, Any]) -> None:
        """Append a copy to the channel ring and hand it to live subscribers without touching *event*."""
        channel = self.classify(event)
        cursor = self.cursors[channel] + 1
        self.cursors[channel] = cursor
        record = {**event, "channel": channel, CURSOR_FIELDS[channel]: cursor}
        self.history[channel].append(record)
        for listener in list(self.subscribers):
            try:
                listener(channel, record)
            except Exception:  # * A subscriber that went away must not stop the turn.
                pass

    def subscribe(self, listener: Callable[[str, dict[str, Any]], Any]) -> None:
        self.subscribers.append(listener)

    def subscribe_resync(self, listener: Callable[[str, str, str], Any]) -> None:
        self.resync_subscribers.append(listener)

    def unsubscribe(self, listener: Callable[..., Any]) -> None:
        if listener in self.subscribers:
            self.subscribers.remove(listener)
        if listener in self.resync_subscribers:
            self.resync_subscribers.remove(listener)

    def has_subscribers(self) -> bool:
        return bool(self.subscribers or self.resync_subscribers)

    def heads(self) -> tuple[int, int]:
        return self.cursors[EVENTS], self.cursors[JOBS]

    def resume(self, channel: str, cursor: int | None) -> tuple[bool, bool, list[dict[str, Any]]]:
        """Return (resumed, resync, records) with the same gap rules as Controller.replay_after."""
        if cursor is None:
            return False, False, []
        head = self.cursors[channel]
        if cursor < 0 or cursor > head:
            return False, True, []
        if cursor == head:
            return True, False, []
        history = self.history[channel]
        field = CURSOR_FIELDS[channel]
        if not history or history[0][field] > cursor + 1:
            return False, True, []
        return True, False, [record for record in history if record[field] > cursor]

    def invalidate(self, sid: str | None = None) -> None:
        """Leave a gap for every pre-rewind cursor and queue an explicit resync for both channels."""
        for channel in CHANNELS:
            self.cursors[channel] += 1
            self.history[channel].clear()
        session_id = self.sid if sid is None else sid
        for listener in list(self.resync_subscribers):
            for channel in CHANNELS:
                try:
                    listener(session_id, channel, "rewind")
                except Exception:  # * A closing stream must not disturb the rewind.
                    pass


class _LiveChannel:
    __slots__ = ("queue", "closed", "resync_pending", "rewind_pending")

    def __init__(self) -> None:
        self.queue: deque[dict[str, Any]] = deque()
        self.closed = False
        self.resync_pending = False
        self.rewind_pending = False


class _SessionSlot:
    __slots__ = ("prelude", "channels", "channel_rr")

    def __init__(self, prelude: list[dict[str, Any]]) -> None:
        self.prelude: deque[dict[str, Any]] = deque(prelude)
        self.channels = {channel: _LiveChannel() for channel in CHANNELS}
        self.channel_rr = 0


class MultiplexSubscription:
    """One multiplex SSE connection: per-session preludes plus bounded live queues per channel."""

    def __init__(self) -> None:
        self._cond = threading.Condition(threading.Lock())
        self._sessions: dict[str, _SessionSlot] = {}
        self._order: list[str] = []
        self._bindings: list[tuple[Any, Callable[[str, dict[str, Any]], Any], Callable[..., Any]]] = []
        self._next_session = 0
        self._closed = False

    def attach(self, c: Any, sid: str, event_cursor: int | None, jobs_cursor: int | None) -> None:
        """Snapshot one controller, queue its prelude and subscribe before releasing that controller lock."""
        with c.lock:
            if c.closed:
                raise MuxError(404, "No such session.")
            # * c.state() may consume the journal and emit, so cursors and replay are read after it.
            state = c.state()
            event_head, jobs_head = c.channels.heads()
            events_resumed, events_resync, missed_events = c.channels.resume(EVENTS, event_cursor)
            jobs_resumed, jobs_resync, missed_jobs = c.channels.resume(JOBS, jobs_cursor)
            hello = {
                "type": "hello",
                "session_id": sid,
                "state": state,
                "jobs": state.get("background_jobs") or [],
                "bash_jobs": state.get("bash_jobs") or [],
                "event_cursor": event_head,
                "jobs_cursor": jobs_head,
                "events_resumed": events_resumed,
                "jobs_resumed": jobs_resumed,
                "events_resync": events_resync,
                "jobs_resync": jobs_resync,
            }
            replay = [*missed_events, *missed_jobs]
            replay.sort(key=lambda record: record.get("seq") or 0)
            prelude = [hello, *({**record, "session_id": sid} for record in replay)]
            listener = partial(self.push, sid)
            resync_listener = self.resync
            with self._cond:
                if self._closed:
                    raise MuxError(409, "The event stream is closing.")
                self._sessions[sid] = _SessionSlot(prelude)
                self._order.append(sid)
                self._bindings.append((c, listener, resync_listener))
                # * Still under c.lock: no emit can slip between the replay snapshot and live publication.
                c.channels.subscribe(listener)
                c.channels.subscribe_resync(resync_listener)
                self._cond.notify_all()

    def push(self, sid: str, channel: str, record: dict[str, Any]) -> None:
        """Non-blocking publish from Controller.emit: never writes and never waits for capacity."""
        with self._cond:
            slot = self._sessions.get(sid)
            if slot is None or self._closed:
                return
            live = slot.channels.get(channel)
            if live is None or live.closed:
                return
            if len(live.queue) >= LIVE_LIMIT:
                live.queue.clear()
                live.closed = True
                live.resync_pending = True
                live.rewind_pending = False
            else:
                live.queue.append(record)
            self._cond.notify_all()

    def resync(self, sid: str, channel: str, reason: str) -> None:
        """Non-blocking invalidation from Controller: queue an explicit resync marker for one channel."""
        with self._cond:
            slot = self._sessions.get(sid)
            if slot is None or self._closed:
                return
            live = slot.channels.get(channel)
            if live is None or live.closed:
                return
            live.queue.clear()
            live.rewind_pending = True
            self._cond.notify_all()

    def _take_session_locked(self, sid: str, slot: _SessionSlot) -> dict[str, Any] | None:
        if slot.prelude:
            return slot.prelude.popleft()
        for channel in CHANNELS:
            live = slot.channels[channel]
            if live.resync_pending:
                live.resync_pending = False
                return {"type": "resync", "session_id": sid, "channel": channel, "reason": "overflow"}
        for channel in CHANNELS:
            live = slot.channels[channel]
            if live.rewind_pending:
                live.rewind_pending = False
                return {"type": "resync", "session_id": sid, "channel": channel, "reason": "rewind"}
        for offset in range(len(CHANNELS)):
            index = (slot.channel_rr + offset) % len(CHANNELS)
            channel = CHANNELS[index]
            live = slot.channels[channel]
            if live.queue:
                record = live.queue.popleft()
                slot.channel_rr = (index + 1) % len(CHANNELS)
                return {**record, "session_id": sid}
        return None

    def _take_locked(self) -> dict[str, Any] | None:
        count = len(self._order)
        for offset in range(count):
            index = (self._next_session + offset) % count
            sid = self._order[index]
            slot = self._sessions.get(sid)
            if slot is None:
                continue
            frame = self._take_session_locked(sid, slot)
            if frame is not None:
                self._next_session = (index + 1) % count
                return frame
        return None

    def next_frame(self, timeout: float) -> dict[str, Any] | None:
        """Return the next ready frame, or None after *timeout* seconds so the caller sends a ping."""
        deadline = time.monotonic() + timeout
        with self._cond:
            while True:
                frame = self._take_locked()
                if frame is not None:
                    return frame
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._cond.wait(remaining)

    def close(self) -> None:
        """Unsubscribe from every bound controller one lock at a time; safe to call twice."""
        with self._cond:
            self._closed = True
            bindings, self._bindings = self._bindings, []
            self._sessions.clear()
            self._order.clear()
        for c, listener, resync_listener in bindings:
            with c.lock:
                c.channels.unsubscribe(listener)
                c.channels.unsubscribe(resync_listener)


def _send_headers(host: Any) -> None:
    host.send_response(200)
    host.send_header("Content-Type", "text/event-stream; charset=utf-8")
    host.send_header("Cache-Control", "no-store")
    host.send_header("Connection", "close")
    host.end_headers()
    host.close_connection = True


def _wire_frame(payload: dict[str, Any]) -> bytes:
    # * No id: line on the multiplex stream: cursor maps must never be encoded in Last-Event-ID.
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")


def _write_loop(host: Any, subscription: MultiplexSubscription, ping_s: float) -> None:
    while True:
        frame = subscription.next_frame(ping_s)
        wire = b": ping\n\n" if frame is None else _wire_frame(frame)
        host.wfile.write(wire)
        host.wfile.flush()


def stream(host: Any, ticket: str, ping_s: float) -> None:
    """Serve one multiplexed SSE connection bound by a single-use stream ticket."""
    bindings = host.hub.consume_mux_ticket(ticket)
    if bindings is None:
        raise StreamForbidden()
    # * Revalidate every bound session before headers or subscriptions; a stale ticket fails closed.
    resolved = []
    for sid, event_cursor, jobs_cursor in bindings:
        c = host.hub.controller(sid)
        if c.closed:
            raise MuxError(404, "No such session.")
        resolved.append((sid, event_cursor, jobs_cursor, c))
    subscription = MultiplexSubscription()
    try:
        for sid, event_cursor, jobs_cursor, c in resolved:
            subscription.attach(c, sid, event_cursor, jobs_cursor)
        try:
            _send_headers(host)
        except (BrokenPipeError, ConnectionResetError, OSError):
            return
        try:
            _write_loop(host, subscription, ping_s)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
    finally:
        subscription.close()
