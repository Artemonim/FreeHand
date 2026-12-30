"""Session control for the Web and Desktop interfaces.

A Controller owns one session's Agent and runs each turn in a thread. It snapshots the files, supplies the
environment and instructions with the first message and delivers steering messages at the next model step.
Listeners receive plain dicts. history() reads the same event shapes back from the journal.
"""
from __future__ import annotations

import base64
import codecs
import contextlib
import json
import math
import shutil
import threading
import time
import uuid
from collections import deque
from concurrent.futures import Future
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator

from freehand import connections, export, hooks, model_catalog, session, textutil, ui_state, update_resume, user_shell
from freehand.runtime import attachments, filetools, legacy, message_ids, rolling, routes, subagent_usage, timers
from freehand.runtime.agent import (COMMAND_TOOLS, Agent, Cancelled, SessionBusy, SessionConfigError,
                                    image_part, message_origin, plan_signs, sha)
from freehand.sessions import history_cut, rewind
from freehand.snapshots import SnapshotError, Snapshots
from freehand.suggestions import Suggestions
from freehand.api.events import (IMAGES_MAX, OUTPUT_MAX, TAIL_EVERY_S, WATCH_EVERY_S, ControlError, ContextSavings,
                                 _bash_event, _display_text, _job_event, _subagent_history, _tool_history_state,
                                 _waiting_text, clip, doing, edit_event, history, item_summary)
from freehand.api.http import ApiError
from freehand.api.mux import SessionChannels

# Compatibility re-exports: callers keep importing these names from `freehand.control`.
IMAGES_MAX = IMAGES_MAX
_subagent_history = _subagent_history
_tool_history_state = _tool_history_state

# * Brief journal reads can hold the lock even when the session is idle.
_UPDATE_BUSY_LOCK_TIMEOUT_S = 0.05

_ContextStamp = tuple[str, tuple[tuple[int, int, int], ...]]


@dataclass
class _UpdateTurn:
    request: dict[str, Any]
    drafts: str
    revision: dict[str, Any] | None = None


@dataclass
class _UserDelivery:
    """The worker retains the delivery outcome even after submit releases its observer payload."""

    event: dict[str, Any]
    delivered: bool = False
    initial: bool = False
    handoff: tuple[timers.MessageReceipt, bool] | None = None
    accepted: Future[str] | None = None


def _returned_images(images: list[tuple[str, bytes]]) -> list[dict[str, str]]:
    return [{"name": name, "url": part["image_url"], "data": part["image_url"].split(",", 1)[1]}
            for name, data in images if (part := image_part(data))]


class Controller:
    def __init__(self, session_dir: Path, cwd: Path) -> None:
        self.dir, self.cwd = session_dir, cwd
        self.agent = Agent(session_dir)
        self.agent.keepalive_idle = True
        self.agent.keepalive.idle_current = self.keepalive_current
        self._keepalive_stamp: _ContextStamp | None = None
        self._warm_turn: str | None = None
        self._warm_armed = False
        self._warm_repeat: str | None = None
        self.agent.log_to_stderr = False
        self.agent.observer = self.observe
        self.agent.steerable = True                # someone types here: a message can steer a running response
        hooks.attach(self.agent, session_dir, cwd)
        # * A writer can publish a terminal job and release its lease while start loads the index.
        self.journal_size = self._journal_size()
        try:
            resumed = bool(self.agent.start())
        except (SessionBusy, SessionConfigError) as exc:
            raise ControlError(str(exc)) from None
        self.fresh = not resumed or not self.agent.items
        self.snaps = Snapshots(session_dir, Path(self.agent.cfg.get("workdir") or cwd))
        self.listeners: list[Callable[[dict[str, Any]], Any]] = []
        self.lock = threading.RLock()
        self.busy = False
        self.stopping = False
        self._interrupted_event: dict[str, Any] | None = None
        self._user_ui: _UserDelivery | None = None
        self._update_turn: _UpdateTurn | None = None
        self.worker: threading.Thread | None = None
        self.queued: list[str] = []
        self.waiting: list[dict[str, Any]] = []
        self.deferred: list[tuple[str, list[tuple[str, bytes]]]] = []
        self.shell_proc: list[Any] | None = None       # the `!command` running, for Esc to stop
        self.shell_cancel: threading.Event | None = None
        self.pending: dict[str, Any] = {}       # settings chosen mid-turn take effect once it is over
        self._pending_route: dict[str, Any] | None = None
        self._pending_source: str | None = None
        self._pending_effort: str | None = None
        self._pending_problem: str | None = None
        self.tail: threading.Event | None = None          # set to stop reading the running command's output
        self._snapshot_error: str | None = None
        self._last_snap: threading.Event | None = None    # latest background snapshot, awaited by undo/rewind/branch
        self.retry: dict[str, Any] | None = None
        self.doing: dict[str, Any] | None = None          # what a working turn is at now, for Activity to show
        self._active_tools: dict[str, dict[str, Any]] = {}
        self._journal_jobs: set[str] = set()
        self.transport_notice: dict[str, Any] | None = None
        self.seq = 0
        self.buffer: deque[dict[str, Any]] = deque(maxlen=500)   # recent events for SSE Last-Event-ID replay
        self.channels = SessionChannels(self.dir.name)             # independent events/jobs rings for multiplex SSE
        self.titling = False
        self._title_worker: threading.Thread | None = None
        self.asked_at = 0.0                               # when the person last sent a message that started a turn
        self._said, self._said_at = "", -1                # the reply being streamed, and the items before it
        # Another Freehand process (the terminal, a second server) may run a turn of this session: it holds the
        # session's lock, and what it does goes into the journal. A watcher follows it for the page.
        self.elsewhere = self.locked_elsewhere()
        self.elsewhere_since: float | None = None
        self.context_savings = ContextSavings(self.dir)
        self.closed = False
        self.suggestions = Suggestions(self.dir / ".state" / "suggestion.json", self.publish_suggestion)
        try:
            marker = json.loads((self.dir / ".state" / "workbench.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            marker = {}
        self._suggestion_binding = self._suggestion_route()
        self.suggestion_turn = (marker.get("turn_id") if isinstance(marker, dict)
                                and marker.get("outcome") in ("replied", "done")
                                and marker.get("route", self._suggestion_binding) == self._suggestion_binding else None)
        with self.lock:
            # * start() may have skipped restoration under a lease released after the last journal append.
            if not self.elsewhere:
                self._sync_session()
            self._consume_journal(notify=False)
        self._watch_stop = threading.Event()
        self._watch_thread = threading.Thread(target=self.watch, name="freehand-watch", daemon=True)
        self._watch_thread.start()

    # ---- what listeners get --------------------------------------------------------------------------------------- #
    def emit(self, event: dict[str, Any]) -> None:
        if event.get("type") == "turn_end" and not (event.get("status") == "error" and event.get("not_sent")):
            self.suggestion_turn = uuid.uuid4().hex if event.get("status") in ("replied", "done") else None
            self._suggestion_binding = self._suggestion_route()
            try:
                session._atomic_write_json(self.dir / ".state" / "workbench.json",
                                           {"outcome": event.get("status"), "time": time.time(),
                                            "turn_id": self.suggestion_turn, "route": self._suggestion_binding,
                                            "summary": str(event.get("summary") or "")[:300]})
            except OSError:
                pass  # An optional inbox marker must not make an otherwise completed turn fail.
        with self.lock:
            kind = event.get("type")
            if kind == "retry":
                self.retry = dict(event)
            elif kind in ("model_call", "text", "reasoning", "tool_start", "retry_end", "turn_end",
                          "transport_fallback"):
                self.retry = None
            call_id = event.get("call_id") or event.get("name")
            if kind == "tool_start":
                self._active_tools[call_id] = doing(event, self.doing)
            elif kind == "tool_end":
                self._active_tools.pop(call_id, None)
            elif kind in ("turn_end", "idle", "interrupt", "model_call"):
                self._active_tools.clear()
            self.doing = (next(reversed(self._active_tools.values())) if self._active_tools
                          else doing(event, self.doing))
            if kind == "transport_fallback":
                self.transport_notice = dict(event)
            elif kind in ("model_call", "turn_end"):
                self.transport_notice = None
            self.seq += 1
            event = {**event, "seq": self.seq}
            self.buffer.append(event)
            self.channels.publish(event)
            listeners = list(self.listeners)
        for listener in listeners:
            try:
                listener(event)
            except Exception:  # noqa: BLE001  (an interface that went away must not stop the turn)
                pass

    def replay_after(self, last_seq: int) -> list[dict[str, Any]] | None:
        """Events emitted after *last_seq* when still in the ring buffer, or None if the gap is too old."""
        with self.lock:
            if last_seq < 0 or last_seq > self.seq:
                return None
            if last_seq == self.seq:
                return []
            if not self.buffer or self.buffer[0]["seq"] > last_seq + 1:
                return None
            return [ev for ev in self.buffer if ev["seq"] > last_seq]

    def _invalidate_replay(self) -> None:
        # * Leave a gap even for a client caught up to the last event of the discarded conversation.
        self.seq += 1
        self.buffer.clear()
        self.channels.invalidate()

    def state(self) -> dict[str, Any]:
        """What an interface shows around the conversation: the model, the context, the cost."""
        with self.lock:
            # * SSE checks replay cursors immediately after this snapshot, possibly before the watcher runs.
            if not self.busy and not self.closed:
                self._consume_journal()
            return self._snapshot()

    def conversation(self) -> dict[str, Any]:
        return {"state": self.state(), "history": history(self.dir)}

    def picker_config(self) -> dict[str, Any]:
        """Use the pending endpoint for discovery and subsequent picks, never for the running turn."""
        with self.lock:
            if not self.busy:
                self._consume_journal()
            return dict(self._pending_route or self.agent.cfg)

    def _snapshot(self) -> dict[str, Any]:
        """Read the current state under the controller lock without consuming more journal records."""
        cfg, m = self.agent.cfg, self.agent.meta
        info = session.header(self.dir)
        waiting = [{k: v for k, v in e.items() if not k.startswith("_")} | {"text": _waiting_text(e)}
                   for e in self.waiting]
        queued = [e["text"] for e in waiting]
        return {"id": self.dir.name, "title": info.get("title") or "", "cwd": str(self.cwd), "busy": self.busy,
                "legacy": self.account() if self.agent.read_only else None,
                "continued_from": info.get("continued_from"), **session.copy_path_fields(self.dir),
                "project": session.project_path(info), "stopping": self.stopping,
                "retry": self.retry, "transport_notice": self.transport_notice,
                "retry_id": None if self.busy or self.elsewhere or self.closed or self.agent.read_only
                else self.agent.model_retry_id(),
                "elsewhere": bool(self.elsewhere and not self.busy),
                "pinned": bool(info.get("pinned")), "archived": bool(info.get("archived")),
                "model": cfg.get("model"), "reasoning_effort": cfg.get("reasoning_effort"),
                "efforts": session.model_efforts(self._pending_route or cfg),
                "pending_models_scope": (model_catalog.models_scope(self._pending_route)
                                         if self._pending_route else None),
                "compaction": cfg.get("compaction"), "progress_updates": cfg.get("progress_updates") is True,
                "next_question": cfg.get("next_question") is True, "suggestion_turn": self.suggestion_turn,
                "keepalive": self.keepalive_state(),
                "background_jobs": [_job_event(job) for job in self.agent.subagent_jobs.snapshot()
                                    if job["background"] and job["state"] != "terminal"],
                "bash_jobs": [_bash_event(job) for job in self.agent.bash_jobs.snapshot(include_external=True)],
                **self.agent.todo_state(),
                "provider": cfg.get("provider") or "openai-responses", "models_scope": model_catalog.models_scope(cfg),
                # which saved connection it runs on: the picker keeps recent and favorite models per connection
                "connection": cfg.get("connection_id") or "current",
                "account": self.account(), "service": model_catalog.service_text(cfg),
                **self.usage(),
                "model_calls": m.get("model_calls", 0),
                "since": self.asked_at if self.busy else self.elsewhere_since if self.elsewhere else None,
                "steer": bool(hasattr(self.agent.provider, "steerable") and self.agent.provider.steerable(self.agent)),
                "commands": m.get("bash_calls", 0), "items": len(self.agent.items),
                "undo_off": self.snaps.disabled, "queued": queued,
                "queued_messages": waiting, "pending": dict(self.pending)}

    def usage(self) -> dict[str, Any]:
        cost = self.agent.meta.get("run_cost_usd")
        prefix = "≈$" if subagent_usage.cost_at_api_prices(self.agent.meta, run=True) else "$"
        totals = self.agent.subagent_totals()
        return {**totals, **subagent_usage.breakdown(self.agent.meta, totals),
                "subagents_text": textutil.delegation_text(totals),
                "context_tokens": self.agent.meta.get("last_context_tokens") or 0,
                "context_window": self.agent.cfg.get("context_window"),
                "context_share": textutil.context_share(self.agent),
                **self.context_savings.usage(),
                "run_cost": f"{prefix}{cost:.2f}" if cost is not None else "",
                "cost": textutil.cost_text(self.agent, long=False)}

    def publish_keepalive(self) -> None:
        with self.lock:
            if not self.closed:
                self.emit({"type": "keepalive", "keepalive": self.keepalive_state()})

    def keepalive_state(self, *, include_profile: bool = True) -> dict[str, Any]:
        with self.lock:
            state = self.agent.keepalive.state()
            state["repeat"] = self._warm_repeat is not None
            if self._warm_repeat:
                state["repeat_id"] = self._warm_repeat
            if self.busy and self._warm_turn and not self.stopping:
                state.update(arm_turn=self._warm_turn, armed=self._warm_armed)
            profile_notice = getattr(self.agent, "keepalive_profile_notice", None)
            notice = profile_notice() if include_profile and profile_notice else None
            if notice:
                state.update(notice)
            return state

    def warming_status(self) -> str | None:
        """Only manual warming belongs on the conversation row."""
        state = self.keepalive_state(include_profile=False)
        if state.get("armed"):
            return "armed"
        if state.get("mode") == "idle" and state["active"]:
            return "active"
        return None

    def _context_stamp(self) -> _ContextStamp | None:
        try:
            # * Atomic suggestion preference writes replace config.json without changing the cached request.
            config = json.loads((self.dir / "config.json").read_text(encoding="utf-8"))
            if not isinstance(config, dict):
                return None
            config.pop("next_question", None)
            digest = sha(json.dumps(config, sort_keys=True, allow_nan=False).encode())
            names = ["transcript.json", "prompt.md"]
            if self.agent.todo_enabled and (self.dir / "todos.json").is_file():
                names.append("todos.json")
            files = ((self.dir / name).stat() for name in names)
            return digest, tuple((stat.st_ino, stat.st_mtime_ns, stat.st_size) for stat in files)
        except (OSError, ValueError, RecursionError):
            return None

    def keepalive_current(self) -> bool:
        try:
            return (not self.closed and not self.busy and not self.elsewhere and self._keepalive_stamp is not None
                    and self._keepalive_stamp == self._context_stamp()
                    and not self.agent.session_in_use_elsewhere())
        except OSError:
            return False

    def keep_warm(self, turn: str, *, action: str = "start") -> dict[str, Any]:
        self._require_writable()
        with self.lock:
            # * A repeat selection outlives its prefix. A delayed opt-out cannot clear a newer selection.
            if action == "once":
                if self._warm_repeat and turn != self._warm_repeat:
                    raise ValueError("stale_turn")
                self._warm_repeat = None
                self.observe("keepalive", {})
                return {"keepalive": self.keepalive_state()}
            if self.closed or self.elsewhere or self.stopping:
                raise ValueError("session_busy")
            stop = action == "stop"
            repeat = self._warm_repeat
            if action == "repeat" and not repeat:
                repeat = uuid.uuid4().hex
            elif stop:
                repeat = None
            if self.busy:
                if not turn or turn != self._warm_turn:
                    raise ValueError("stale_turn")
                self._warm_repeat = repeat
                self._warm_armed = not stop
                self.observe("keepalive", {})
                return {"keepalive": self.keepalive_state()}
            if not stop and not self.keepalive_current():
                raise ValueError("stale_turn")
            # * idle publishes synchronously on success, so the event must include the committed selection.
            previous, self._warm_repeat = self._warm_repeat, repeat
            try:
                self.agent.keepalive.idle(turn, stop=stop)
            except ValueError:
                self._warm_repeat = previous
                raise
            return {"keepalive": self.keepalive_state()}

    def begin_close(self) -> None:
        """Reject new work and signal cancellation before shutdown waits for any session's worker."""
        with self.lock:
            self.closed = True
            self._watch_stop.set()
            self.stopping = self.busy
            if self.shell_cancel is not None:
                self.shell_cancel.set()
            self.agent.keepalive.close()
            self.suggestions.cancel()
        self.agent.cancel(wait=False)

    def update_busy(self) -> bool:
        """Include the handoff from a finished turn to deferred writes and idle Keep-Alive."""
        # * The turn clears busy inside this lock before applying pending settings and arming warming.
        if not self.lock.acquire(timeout=_UPDATE_BUSY_LOCK_TIMEOUT_S):
            return True
        try:
            return bool(self.busy or self.queued or self.waiting or self.deferred or self.shell_proc is not None
                        or self.elsewhere or self.agent.has_background_jobs()
                        or (self.worker and self.worker.is_alive())
                        or (self._title_worker and self._title_worker.is_alive())
                        or (self._last_snap and not self._last_snap.is_set())
                        or self.suggestions.saved.get("status") == "pending")
        finally:
            self.lock.release()

    def wait_closed(self) -> None:
        """The foreground and child observers may need the controller lock while finishing."""
        with self.lock:
            worker = self.worker
            shell = self.shell_proc[0] if self.shell_proc else None
        if shell is not None:
            user_shell.stop_shell(shell)
        if self._watch_thread is not threading.current_thread():
            self._watch_thread.join()
        if worker and worker is not threading.current_thread() and worker.is_alive():
            # * A blocked provider may outlive the service grace period. Child cleanup still has to finish.
            worker.join(15)
        self.agent.drain_background_jobs(cancel=True)

    def close(self) -> None:
        self.begin_close()
        self.wait_closed()

    def _suggestion_route(self) -> list[Any]:
        cfg = self.agent.cfg
        return [model_catalog.models_scope(cfg), cfg.get("model"), cfg.get("reasoning_effort")]

    def invalidate_suggestion(self, *, persist: bool = True) -> None:
        self.suggestions.cancel()
        self.suggestion_turn = None
        if not persist:
            return
        path = self.dir / ".state" / "workbench.json"
        try:
            marker = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(marker, dict):
                return
            marker.pop("turn_id", None)
            session._atomic_write_json(path, marker)
        except (OSError, ValueError):
            pass

    def suggest(self, turn: str, *, cancel: bool = False) -> dict[str, Any]:
        with self.lock:
            if not self.busy:
                self._consume_journal()
            if not turn or turn != self.suggestion_turn:
                return {"turn": turn, "status": "stale", "text": ""}
            if cancel:
                self.suggestions.cancel(turn)
                return {"turn": turn, "status": "cancelled", "text": ""}
            if (self.agent.read_only or self.closed or self.busy or self.elsewhere
                    or self.agent.cfg.get("next_question") is not True):
                return {"turn": turn, "status": "disabled", "text": ""}
            try:
                with self.agent.configuring():
                    self._consume_journal()
                    if turn != self.suggestion_turn or self._suggestion_route() != self._suggestion_binding:
                        return {"turn": turn, "status": "stale", "text": ""}
                    if self.agent.cfg.get("next_question") is not True:
                        return {"turn": turn, "status": "disabled", "text": ""}
                    return self.suggestions.request(turn, self.agent.cfg, history(self.dir))
            except (SessionBusy, SessionConfigError):
                return {"turn": turn, "status": "stale", "text": ""}

    def publish_suggestion(self, result: dict[str, Any]) -> None:
        with self.lock:
            if (not self.closed and not self.busy and not self.agent.route_changed()
                    and result["turn"] == self.suggestion_turn and self._suggestion_route() == self._suggestion_binding
                    and self.agent.cfg.get("next_question") is True):
                self.emit({"type": "suggestion", **result})

    def account(self) -> str:
        """Show how the session signs requests, including local services that need no key."""
        if self.agent.read_only:
            if self.agent.legacy_recovered:
                return ("Read-only. Showing the last valid transcript because transcript.json is invalid. "
                        "Fix the edit before continuing in a new session with a supported connection.")
            return legacy.CONTINUE
        cfg = self.agent.cfg
        if session.credentials_problem(cfg):
            return "Check credentials in Settings → Models."
        if plan_signs(cfg):
            return "Using ChatGPT plan"
        return "Using the configured service"

    # ---- another process at work on this session ------------------------------------------------------------------ #
    def _journal_size(self) -> int:
        try:
            # * A partially written child record would look like an external edit to the watcher.
            with self.agent._journal_lock:
                return (self.dir / "log" / "journal.jsonl").stat().st_size
        except OSError:
            return 0

    def locked_elsewhere(self, *, between_turns: bool = False) -> bool:
        """Whether another Freehand process runs a turn of this session now: it holds the session's lock. Looked at
        with a shared lock let go at once, and only when there is reason to (see watch), since the other process
        could not take the lock in the moment this one holds it."""
        if self.busy and not between_turns:
            return False
        try:
            return self.agent.session_in_use_elsewhere()
        except OSError:
            return True

    def _sync_session(self) -> None:
        # * Command publication and collection can leave the transcript hash unchanged.
        self.agent.sync()
        self.fresh = self.fresh and not self.agent.items

    def mine(self, *, rewound: bool = False) -> None:
        """Account for local writes without skipping a rewind by a previous lease holder."""
        with self.lock:
            active = {job["job_id"] for job in self.agent.subagent_jobs.snapshot()
                      if job["background"] and job["state"] != "terminal"}
            active.update(job["job_id"] for job in self.agent.bash_jobs.snapshot() if job["state"] != "terminal")
            # * Keep observed IDs through consumption even if a manager already trimmed a completed job.
            self._consume_journal(local=True, rewound=rewound)
            self._journal_jobs = active

    @staticmethod
    def _rewind_tail(raw: bytes) -> dict[str, Any] | None:
        """Only a complete marker from the rewind commit can survive a failed final LF write."""
        try:
            row = json.loads(raw)
        except (ValueError, RecursionError):
            return None
        if (not isinstance(row, dict) or row.keys() != {"kind", "rewind_id", "turn", "users", "ts"}
                or row["kind"] != "rewind" or not message_ids.valid(row["rewind_id"])
                or row["rewind_id"].startswith("legacy-")
                or any(type(row[k]) is not int or row[k] < 0 for k in ("turn", "users"))
                or type(row["ts"]) not in (int, float) or row["ts"] < 0
                or isinstance(row["ts"], float) and not math.isfinite(row["ts"])):
            return None
        return row

    def _journal_since(self, size: int) -> tuple[int, list[dict[str, Any]], bool, dict[str, Any] | None] | None:
        if size <= self.journal_size:
            return size, [], size == self.journal_size, None
        try:
            with (self.dir / "log" / "journal.jsonl").open("rb") as journal:
                journal.seek(self.journal_size)
                data = journal.read(size - self.journal_size)
                if self.journal_size and data.startswith(b"\n"):
                    # * The next append can supply just the delimiter of an already consumed marker.
                    journal.seek(self.journal_size - 1)
                    if journal.read(1) != b"\n":
                        self.journal_size += 1
                        data = data[1:]
            # * A partial final record must not delay an earlier complete rewind.
            boundary = data.rfind(b"\n") + 1
            tail = None
            if boundary < len(data) and len(data) == size - self.journal_size:
                tail = self._rewind_tail(data[boundary:])
            data = data[:boundary]
            if not data and tail is None:
                return None
        except OSError:
            return None
        rows = []
        lines = data.splitlines()
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:
                # * As in export.journal, a damaged record must not hide a later rewind.
                continue
            if isinstance(row, dict):
                rows.append(row)
        end = self.journal_size + len(data)
        # * A skipped or unfinished row can hide a history change even when all decoded rows are usage records.
        return end, rows, end == size and len(rows) == len(lines), tail

    def _consume_journal(self, *, local: bool = False, rewound: bool = False, notify: bool = True) -> None:
        """Under the controller lock, consume only the byte range inspected for history changes."""
        size = self._journal_size()
        journal_changed = size != self.journal_size
        was = self.elsewhere
        config_changed = not local and self.agent.route_changed()
        if not journal_changed and not was and not rewound and not config_changed:
            return
        batch = self._journal_since(size)
        # * A partial row must not hold up a lease handoff. Retry it from the same offset on the next pass.
        end, rows, complete, tail = batch if batch is not None else (self.journal_size, [], False, None)
        # * A writer can still be between the JSON and its delimiter. Leave the marker for the lease handoff.
        now = self.locked_elsewhere(between_turns=True) if tail is not None else None
        if tail is not None and not now:
            rows.append(tail)
            end = size
        size = end
        rewind = rewound or any(row.get("kind") == "rewind" for row in rows)
        if local and not was and not rewind:
            # * Another writer can finish a job after submit releases the lease but before the worker goes idle.
            unknown = {row["job_id"] for row in rows if row.get("kind") in ("bash_job", "subagent_job")
                       and isinstance(row.get("job_id"), str)} - self._journal_jobs
            if unknown:
                unknown.difference_update(self.agent.bash_jobs.owned_ids())
                unknown.difference_update(job["job_id"] for job in self.agent.subagent_jobs.snapshot())
            if not unknown:
                self.journal_size = size
                return
        # * A local worker can be between leases even while the controller is busy.
        if now is None:
            now = self.locked_elsewhere(between_turns=True)
        if size == self.journal_size and now == was and not rewind and (now or not config_changed):
            return
        metrics_changed = self.agent.keepalive.sync_ledger(rows)
        # * A preference change can arrive alongside accounting for the same warm prefix.
        accounting_only = complete and bool(rows) and all(
            row.get("kind") in ("keepalive", "model_call")
            or (row.get("kind") in ("subagent_job", "bash_job") and isinstance(row.get("job_id"), str)
                and row["job_id"] in self._journal_jobs)
            for row in rows)

        def advance() -> None:
            # * A retry needs the same job identities until the handoff succeeds.
            if accounting_only:
                self._journal_jobs.difference_update(row["job_id"] for row in rows
                                                     if row.get("state") == "terminal"
                                                     and row.get("kind") in ("subagent_job", "bash_job"))
            self.journal_size = size

        if not now and not was and not rewind and not config_changed and accounting_only:
            advance()
            if notify and metrics_changed:
                self.observe("keepalive", {})
            # * The external writer can confirm a pending reduction in a batch containing only the model call.
            if notify and any(self.context_savings.accepts(row) for row in rows):
                self.observe("usage", {})
            return
        try:
            if not now:
                self._sync_session()
            shown = history(self.dir)
        except (OSError, ValueError, RecursionError):
            # * Retry the same handoff and byte range if the history or saved metadata is unreadable.
            if rewound:
                raise
            return
        if now and any(row.get("kind") == "user" for row in rows):
            self.agent.refresh_todo_tool()
        self.invalidate_suggestion(persist=False)
        # * For configuration-only handoffs the agent invalidates warming when its inputs change.
        if was or now or rewind or (journal_changed and not accounting_only):
            self.agent.keepalive.invalidate()
        self.elsewhere = now
        if rewind:
            if not now:
                self.fresh = not self.agent.items
            self._invalidate_replay()
        asks = [e for e in shown if e["type"] == "user" and not e.get("queued")]
        self.elsewhere_since = ((asks[-1].get("at") if asks else None) or time.time()) if now else None
        advance()
        if notify and (not rewound or self.listeners or self.channels.has_subscribers()):
            self.emit({"type": "external", "state": self._snapshot(), "history": shown,
                       "done": was and not now})

    def watch(self) -> None:
        """Follow another process's turn and take up its transcript when the session lease is released."""
        while not self.closed and not self._watch_stop.wait(WATCH_EVERY_S):
            if self.busy:
                continue
            self.agent.keepalive.expire()
            with self.lock:
                if not self.busy and not self.closed:
                    self._consume_journal()

    def observe(self, kind: str, data: dict[str, Any]) -> None:
        if kind == "model_call":
            self._said, self._said_at = "", len(self.agent.items)
            self.emit({"type": "model_call", "turn": data.get("turn")})
        elif kind == "usage":
            self.emit({"type": "usage", "usage": self.usage()})
        elif kind in ("todos", "repetition_loop"):
            self.emit({"type": kind, **data})
        elif kind == "keepalive":
            self.publish_keepalive()
        elif kind == "stream":
            if self.retry:
                self.emit({"type": "retry_end"})
            event, d = data["event"], data["data"]
            if event == "response.output_text.delta":
                self._said += d.get("delta", "")
                self.emit({"type": "text", "delta": d.get("delta", "")})
            elif event == "response.reasoning_summary_text.delta":
                self.emit({"type": "reasoning", "delta": d.get("delta", "")})
            elif event in ("response.output_item.done", "response.completed", "response.reasoning_summary_part.done"):
                self.emit({"type": "block_end"})
        elif kind == "subagent_job":
            if data.get("state") == "terminal":
                self.emit({"type": "usage", "usage": self.usage()})
            if data.get("background") and data.get("state") in ("queued", "running"):
                with self.lock:
                    self._journal_jobs.add(data["job_id"])
            if data.get("background") or data.get("batch_id"):
                self.emit(_job_event(data))
        elif kind == "bash_job":
            with self.lock:
                if data.get("revision") == 1:
                    self._journal_jobs.add(data["job_id"])
                    if self.tail:
                        self.tail.set()
                self.emit(_bash_event(data))
        elif kind == "tool_start":
            name, args = data["name"], data["args"]
            if name in filetools.NAMES:
                args = filetools.display_args(name, args)
            parent = {"parent_turn": self.agent.meta.get("turn")} if name == "subagent" else {}
            self.emit({"type": "tool_start", "name": name, "args": args, "call_id": data.get("call_id"), **parent})
            if name in COMMAND_TOOLS and data.get("output") and not args.get("background"):
                self.follow_output(Path(data["output"]), data.get("call_id"))
        elif kind == "tool_end":
            if self.tail:
                self.tail.set()
            if data.get("name") in filetools.NAMES:
                view = export.file_view(data["name"], data.get("args"), data)
                self.emit({"type": "tool_end", "name": data["name"], "call_id": data.get("call_id"), **view})
            elif data.get("name") == "subagent":
                # * The summary already carries the single per-result safeguard; clipping would cut it mid-text.
                view = export.subagent_view(data.get("args"), data.get("result"), usage=data.get("usage"))
                self.emit({"type": "tool_end", "name": "subagent", "output": view["summary"], "ok": view["ok"],
                           "status": view["status_line"], "subagent": view["card"], "call_id": data.get("call_id"),
                           "parent_turn": self.agent.meta.get("turn")})
            elif data.get("name") in ("subagent_jobs", "bash_jobs"):
                self.emit({"type": "tool_end", "name": data["name"], "call_id": data.get("call_id"),
                           **export.jobs_view(data.get("args"), data.get("result"))})
            else:
                output, ok, status = str(data["result"]), True, ""
                if data.get("cancelled"):
                    output, ok, status = "", False, "stopped"
                elif data["name"] in COMMAND_TOOLS:
                    output, ok, status = export.bash_parts(output)
                elif data["name"] == "view_image" and not data.get("ok"):
                    ok, status = False, "failed"
                elif data["name"] in ("checkpoint", "todo", "session_history"):
                    output = data.get("summary", output)
                    ok, status = data.get("ok") is True, data.get("status")
                self.emit({"type": "tool_end", "name": data["name"], "output": clip(output), "ok": ok,
                           "status": status, "call_id": data.get("call_id")})
        elif kind == "compaction_start":
            self.emit({"type": kind})
        elif kind in ("compaction", "compaction_failed"):
            self.emit({"type": "compaction", "note": textutil.compaction_note(data), "state": self.state()})
        elif kind == "transcript_edit":
            self.emit({**edit_event(data, data.get("when") == "between turns"), "state": self.state()})
        elif kind == "user_delivered":
            with self.lock:
                user_ui, self._user_ui = self._user_ui, None
                if user_ui is None:
                    return
                user_ui.delivered = True
            event = {"type": "user", **user_ui.event}
            if pictures := (data.get("pictures") or []):
                event["pictures"] = pictures
            self.emit(event)
            if user_ui.accepted is not None:
                user_ui.accepted.set_result("started")
            if user_ui.initial:
                self.observe("usage", {})
                with self.lock:
                    warm_turn = self._warm_turn
                if warm_turn:
                    self.observe("keepalive", {})
        elif kind == "delivered":
            text = str(data.get("text", ""))
            with self.lock:
                entry = self.forget_waiting(text, "steer")
                pictures = data.get("pictures", [])
            self.emit({"type": "user", "text": _waiting_text(entry, text), "queued": True,
                       "queue_id": entry.get("id") if entry else None, "images": len(pictures), "pictures": pictures})
        elif kind == "retry":
            self._said = ""                               # the call streams the whole reply again
            self.emit({"type": "retry", **data})
        elif kind == "transport_fallback":
            self._said = ""
            self.emit({"type": kind, **data})

    def follow_output(self, path: Path, call_id: str | None = None) -> None:
        """While a command runs, pass on what it prints. The runtime writes a command's output to a file of its own
        as it comes; that file is read here, so the runtime does not have to know anybody is watching."""
        stop = self.tail = threading.Event()

        def read() -> None:
            pos, sent, skipped = 0, 0, False
            decoder = codecs.getincrementaldecoder("utf-8")("replace")
            while sent < OUTPUT_MAX and not stop.wait(TAIL_EVERY_S):
                try:
                    with path.open("rb") as stream:
                        stream.seek(pos)
                        raw = stream.read(OUTPUT_MAX * 4)
                except OSError:
                    continue
                pos += len(raw)
                text = decoder.decode(raw)
                if not skipped:
                    _, separator, text = text.partition("\n")
                    skipped = bool(separator)
                if text:
                    with self.lock:
                        if stop.is_set():
                            return
                        sent += len(text)
                        self.emit({"type": "tool_output", "delta": text, "call_id": call_id})

        threading.Thread(target=read, name="freehand-tail", daemon=True).start()

    # ---- turns ---------------------------------------------------------------------------------------------------- #
    def _require_writable(self) -> None:
        if self.agent.read_only:
            raise ControlError(legacy.CONTINUE)

    def send(self, text: str, images: list[tuple[str, bytes]] | None = None, mode: str = "steer",
             display: str | None = None, source: str | None = None, *,
             preamble: dict[str, Any] | None = None) -> str:
        """Start a turn, steer the running one, or defer a separate turn until it finishes.
        Returns "started" or "queued". Raises ControlError when there is nothing to sign a request with."""
        self._require_writable()
        if mode not in ("steer", "queue"):
            raise ControlError("Message mode must be steer or queue.")
        receipt = self.agent._message_receipt(self.agent.timers.wall()) if mode == "queue" else None
        text = text.strip()
        if not text and not images:
            raise ControlError("The message is empty.")
        if images:
            from freehand.images import validate
            try:
                for _, data in images:
                    validate(data)
            except ValueError as exc:
                raise ApiError(400, f"Invalid image: {exc}") from None
        text = text or "(see the image)"
        origin: dict[str, Any] = message_origin(display, source)
        if preamble is not None:
            origin["preamble"] = preamble
        with self.lock:
            if self.closed:
                raise ControlError("This conversation is closed.")
            self.agent.keepalive.invalidate()
            if self.busy:
                # * Withdrawal or a failed queued delivery must not revive an earlier update request.
                self._update_turn = None
                parts = [image_part(data) for _, data in images or []]
                # * A busy worker can still be waiting for the lease. Only delivered images belong on disk.
                attachments = [{"name": name, "picture": f"{uuid.uuid4().int:04d}{export.image_suffix(data)}"}
                               for name, data in images or []]
                previews = {item["picture"]: data for item, (_, data) in zip(attachments, images or [])}
                self.queued.append(text)
                self.waiting.append({"id": uuid.uuid4().hex, "text": text, "mode": mode, "images": attachments,
                                     "_origin": origin, "_previews": previews})
                if mode == "queue":
                    self.waiting[-1]["_receipt"] = receipt
                    self.deferred.append((text, list(images or [])))
                else:
                    self.agent.queue_message(text, [p for p in parts if p], meta=origin)
                self.emit({"type": "queue_changed", "state": self.state()})
                return "queued"
            if self.locked_elsewhere():
                self.elsewhere = True
                raise ControlError("The model is working on this session in another Freehand window or terminal. "
                                   "Your message stays in the input: send it once that turn is done.")
            try:
                with self.agent.configuring():
                    # * Check credentials against the current owner's route.
                    self._consume_journal()
                    if problem := session.credentials_problem(self.agent.cfg):
                        raise ControlError(problem)
            except (SessionBusy, OSError, ValueError) as exc:
                raise ControlError(str(exc)) from None
            self._begin_work()
            self.agent.meta.update(run_cost_usd=0.0, run_cost_at_api_prices=False)
            user_ui = _UserDelivery({"text": _display_text(text, origin), "images": len(images or [])}, initial=True)
            if self.closed:
                self.busy = False
                raise ControlError("This conversation is closed.")
            self.worker = threading.Thread(target=self.work, args=(text, images or [], {**origin, "user_ui": user_ui}),
                                           name="freehand-turn", daemon=True)
            self.worker.start()
        return "started"

    def _begin_work(self) -> None:
        self.invalidate_suggestion(persist=False)
        self.agent.reset_cancel()
        self.stopping = False
        can_arm = self.agent.keepalive_policy() and not plan_signs(self.agent.cfg)
        self.busy = True
        self._warm_turn = uuid.uuid4().hex if can_arm else None
        self._warm_armed = bool(self._warm_turn and self._warm_repeat)
        self.asked_at = time.time()

    def _update_session(self, request: dict[str, Any]) -> None:
        info = session.header(self.dir)
        sid = request["resume"]["session"]
        if (self.dir != session.sessions_dir() / sid or info.get("id") != sid or info.get("interactive") is not True
                or info.get("archived") or not self.cwd.is_dir() or Path(info["cwd"]) != self.cwd
                or Path(self.agent.cfg["workdir"]) != self.cwd
                or session.project_path(info) is not None and session.trust(self.cwd) is not True):
            raise update_resume.Unavailable("stale")

    def bind_update(self, request: dict[str, Any]) -> str:
        """Only a command of this daemon's live submission can ask it to attest completion."""
        with self.lock:
            if (self.closed or self.stopping or not self.busy or self.agent.read_only
                    or self.queued or self.waiting or self.deferred or self.shell_proc is not None
                    or self.agent.has_pending_input() or self.agent.update_cursor() != request["resume"]["cursor"]):
                raise update_resume.Unavailable("stale")
            self._update_session(request)
            with ui_state.draft_guard(self.dir.name) as (draft, revisions):
                if draft:
                    raise update_resume.Unavailable("draft")
                self._update_turn = _UpdateTurn(request, update_resume.digest(revisions))
            return "bound"

    def _update_revision(self, request: dict[str, Any], drafts: str) -> dict[str, Any] | None:
        """Compare completed turns, not the in-flight transcript containing the request tool call."""
        meta = self.agent.meta
        entries = meta["user_origins"]["entries"]
        stamp, journal = self._context_stamp(), self._journal_size()
        if (not entries or entries[-1].get("msg_id") != request["resume"]["cursor"].split(":")[1]
                or not stamp or not journal or meta.get("status") != "idle" or self.agent.edited_pending
                or not self.agent.items or self.agent.transcript_sha != meta.get("transcript_sha")):
            return None
        try:
            disk = json.loads((self.dir / ".state" / "meta.json").read_text("utf-8"))
            if (not isinstance(disk, dict) or any(disk.get(k) != meta[k] for k in ("session_id", "status", "turn"))
                    or disk.get("transcript_sha") != self.agent.transcript_sha
                    or sha((self.dir / "transcript.json").read_bytes()) != self.agent.transcript_sha):
                return None
        except (OSError, ValueError, RecursionError):
            return None
        # * Compare the transcript by content, not the inode that a normal startup refresh can replace.
        state = update_resume.digest([request["resume_binding"], drafts, stamp[0], stamp[1][1:],
                                      meta["session_id"], meta["turn"]])
        return {"state": state, "journal": journal, "transcript": self.agent.transcript_sha}

    def _same_update_revision(self, before: dict[str, Any], after: dict[str, Any]) -> bool:
        if before["state"] != after["state"]:
            return False
        if (before["transcript"] != after["transcript"]
                and self.agent.resume_context_change != (before["transcript"], after["transcript"])):
            return False
        offset = before["journal"]
        if type(offset) is not int or not 0 < offset <= after["journal"]:
            return False
        # * Settling background jobs and Keep-Alive can append after the turn. A new user, rewind, Stop or
        # * model retry supersedes the receipt even if it leaves the same transcript on disk.
        if offset != after["journal"]:
            passive = ("keepalive", "user_origin_check", "bash_job", "subagent_job")
            with (self.dir / "log" / "journal.jsonl").open("rb") as stream:
                stream.seek(offset)
                for line in stream:
                    event = json.loads(line)
                    if not line.endswith(b"\n") or not isinstance(event, dict) or event.get("kind") not in passive:
                        return False
                return stream.tell() == after["journal"]
        return True

    def resume_update(self, request: dict[str, Any]) -> str:
        """Acquire on the actual turn thread so no foreground writer can slip between validation and submit."""
        message = update_resume.message(request)
        accepted: Future[str] = Future()

        def resume() -> None:
            with contextlib.ExitStack() as lease:
                try:
                    checkpoint_id = message_ids.new_id()
                    with self.lock:
                        if self.closed or self.stopping or self.update_busy():
                            raise update_resume.Unavailable("busy")
                        lease.enter_context(self.agent.submission(checkpoint_id=checkpoint_id))
                        self._update_session(request)
                        if (self.update_busy() or self.pending or self.agent.has_pending_input()
                                or self.agent.keepalive.state().get("active")):
                            raise update_resume.Unavailable("busy")
                        if session.credentials_problem(self.agent.cfg):
                            raise update_resume.Unavailable("unavailable")
                        with ui_state.draft_guard(self.dir.name) as (draft, revisions):
                            if draft:
                                raise update_resume.Unavailable("draft")
                            revision = self._update_revision(request, update_resume.digest(revisions))
                            if not revision or not self._same_update_revision(request["resume_revision"], revision):
                                raise update_resume.Unavailable("stale")
                            update_resume.claim(request, self.dir.parent.parent)
                        self.agent.keepalive.invalidate()
                        self._begin_work()
                        self.worker = threading.current_thread()
                        self._said = ""
                    user_ui = _UserDelivery({"text": message, "images": 0}, initial=True, accepted=accepted)
                    self.work(message, [], {"user_ui": user_ui, "prepared": (checkpoint_id, lease)})
                except Exception as exc:
                    if accepted.done():
                        raise
                    accepted.set_exception(exc)
                finally:
                    if not accepted.done():
                        accepted.set_result("unavailable")

        threading.Thread(target=resume, name="freehand-turn", daemon=True).start()
        return accepted.result()

    def retry_model(self, retry_id: str) -> str:
        """Acknowledge only after the worker owns the validated session, without an optimistic user event."""
        self._require_writable()
        accepted: Future[str] = Future()

        def resume() -> None:
            with contextlib.ExitStack() as lease:
                try:
                    with self.lock:
                        self.idle()
                        if self.closed or self.stopping or self.shell_proc is not None:
                            raise ControlError("The conversation is not idle.")
                        lease.enter_context(self.agent.submission(retry_id=retry_id))
                        if problem := session.credentials_problem(self.agent.cfg):
                            raise ControlError(problem)
                        self._begin_work()
                        self.worker = threading.current_thread()
                        self._said = ""
                    self.work(None, [], retry=(lease.pop_all(), retry_id, accepted))
                except Exception as exc:
                    if accepted.done():
                        raise
                    accepted.set_exception(exc)

        threading.Thread(target=resume, name="freehand-turn", daemon=True).start()
        try:
            return accepted.result()
        except (SessionBusy, SessionConfigError, OSError) as exc:
            raise ControlError(str(exc)) from None

    def forget_waiting(self, text: str, mode: str, latest: bool = False) -> dict[str, Any] | None:
        """Delivery and withdrawal must not consume an identical message queued in the other mode."""
        indices = range(len(self.waiting) - 1, -1, -1) if latest else range(len(self.waiting))
        entry = next((self.waiting.pop(i) for i in indices
                      if self.waiting[i]["text"] == text and self.waiting[i]["mode"] == mode), None)
        if entry is not None and text in self.queued:
            self.queued.remove(text)
        return entry

    def unqueue(self, text: str, queue_id: str = "") -> None:
        """An ID identifies a particular follow-up even when several have identical text."""
        with self.lock:
            entry = next((e for e in self.waiting if e["id"] == queue_id), None) if queue_id else None
            if queue_id and entry is None:
                raise ControlError("The model has read it already.")
            if not queue_id and text not in self.queued:
                entry = next((e for e in reversed(self.waiting) if _waiting_text(e) == text), None)
                if entry:
                    queue_id = entry["id"]
            if entry is not None:
                text = entry["text"]
            if entry is None or entry["mode"] == "queue":
                deferred = [e for e in self.waiting if e["mode"] == "queue"]
                index = next((i for i in range(len(self.deferred) - 1, -1, -1)
                              if (deferred[i]["id"] == queue_id if queue_id else self.deferred[i][0] == text)), None)
                if index is not None:
                    del self.deferred[index]
                    removed = deferred[index] if index < len(deferred) else None
                    if removed:
                        self.waiting.remove(removed)
                    self.queued.remove(text)
                    self.emit({"type": "unqueued", "text": _waiting_text(removed, text),
                               "queue_id": removed["id"] if removed else None,
                               "state": self.state()})
                    return
            if entry is not None:
                matches = [e for e in self.waiting if e["mode"] == "steer" and e["text"] == text]
                if matches[-1] is not entry:
                    raise ControlError("Take back the newest matching message first.")
            if text not in self.queued or not self.agent.unqueue(text):
                raise ControlError("The model has read it already.")
            removed = self.forget_waiting(text, "steer", latest=True)
            self.emit({"type": "unqueued", "text": _waiting_text(removed, text),
                       "queue_id": removed["id"] if removed else None,
                       "state": self.state()})

    def name(self, config: dict[str, Any] | None = None) -> None:
        """The session's name, from its first exchange, when the person has not given it one."""
        title = session.auto_title(self.dir, config)
        if title:
            with self.lock:
                if session.info(self.dir).get("title") == title:
                    self.emit({"type": "title", "title": title})

    def asked(self) -> list[dict[str, Any]]:
        """The messages the person sent as turns (not the ones delivered mid-turn), oldest first."""
        return [e for e in export.timeline(self.dir, for_rewind=True) if e["kind"] == "user" and not e.get("queued")]

    def _return_waiting(self) -> None:
        """Return undelivered messages under the queue lock so a retry cannot send them a second time."""
        stopped = self._interrupted_event
        if stopped is None and not self.waiting:
            return
        typed = [_waiting_text(e) for e in self.waiting]
        dropped, images = [], []
        for text, parts, meta in self.agent.take_pending_with_meta():
            entry = self.forget_waiting(text, "steer")
            if entry is None and stopped is None:
                # * Shared shell output belongs to the next request and must stay out of the editable input.
                self.agent.queue_message(text, parts, meta=meta)
                continue
            dropped.append(_display_text(text, meta))
            attachments = entry["images"] if entry else []
            for i, part in enumerate(parts):
                url = part["image_url"]
                name = attachments[i]["name"] if len(attachments) == len(parts) else "image"
                images.append({"name": name, "data": url.split(",", 1)[1], "url": url})
        dropped.extend(_waiting_text(e) for e in self.waiting if e["mode"] == "queue")
        images.extend({"name": name, "data": base64.b64encode(data).decode("ascii"),
                       "url": (image_part(data) or {}).get("image_url")}
                      for _, attached in self.deferred for name, data in attached)
        if stopped is not None:
            # * The active message may also have been stopped before it reached the journal.
            stopped.setdefault("not_sent", []).extend(dropped)
            stopped.setdefault("give_back", []).extend(typed)
            stopped.setdefault("returned_images", []).extend(images)
        else:
            self.emit({"type": "returned", "texts": typed, "images": images})

    def work(self, text: str | None, images: list[tuple[str, bytes]], turn_args: dict[str, Any] | None = None,
             *, retry: tuple[contextlib.ExitStack, str, Future[str]] | None = None) -> None:
        completed = False
        follow_up = False
        try:
            message: str | None = text
            while retry is not None or message:
                completed = False
                if retry is not None:
                    # * Release the first lease before processing any separate queued turn.
                    retry_lease, retry_id, accepted = retry
                    with retry_lease:
                        tools_before = self.agent.meta["tool_calls"]
                        commit = self._retry_commit(retry_id)
                        try:
                            accepted.set_result("started")
                            self.emit({"type": "retry_started", "state": self.state()})
                            completed = self._turn_locked(None, [], "", True, None, None, None, False,
                                                          retry_commit=commit)
                        finally:
                            # * The dispatcher counts tools before notifying any fallible observers.
                            if commit and self.agent.meta["tool_calls"] == tools_before:
                                self.snaps.finish(commit, None)
                    retry = None
                else:
                    assert message is not None
                    completed = self.turn(message, images, follow_up=follow_up, **(turn_args or {}))
                follow_up = True
                if not completed:
                    break
                with self.lock:
                    if self.closed:
                        break
                    # * A pick can race the handoff from the completed submission to the next queued message.
                    if self.pending:
                        self._pending_problem = self.apply_pending()
                        if self._pending_problem:
                            break
                    leftovers = self.agent.take_pending_with_meta(limit=1, include_receipt=True)
                    message, parts, pending_origin = leftovers[0] if leftovers else (None, [], None)
                    receipt = pending_origin.pop("_receipt", None) if pending_origin else None
                    mode = "steer"
                    images = [("image", base64.b64decode(p["image_url"].split(",", 1)[1])) for p in parts]
                    if message is None and self.deferred:
                        message, images = self.deferred.pop(0)
                        mode = "queue"
                        parts = [image_part(data) for _, data in images]
                        parts = [p for p in parts if p]
                    if message:
                        self._update_turn = None
                        entry = self.forget_waiting(message, mode)
                        if mode == "queue" and entry:
                            receipt = entry["_receipt"]
                        origin = entry.get("_origin") if entry else pending_origin
                        if mode == "steer" and entry and len(entry["images"]) == len(images):
                            images = [(item["name"], data) for item, (_, data) in zip(entry["images"], images)]
                        user_ui = _UserDelivery({"text": _display_text(message, origin), "images": len(images),
                                                 "queue_id": entry.get("id") if entry else None,
                                                 "pics": [p["image_url"] for p in parts]})
                        if receipt is not None:
                            user_ui.handoff = receipt, mode == "steer"
                        turn_args = {**(origin or {}), "user_ui": user_ui}
                    else:
                        break
        finally:
            if self.tail:
                self.tail.set()
            with self.lock:
                update, self._update_turn = self._update_turn, None
                self.mine()
                stopped_early = self.stopping
                self.busy = False
                self.stopping = False
                self._return_waiting()
                self.queued.clear()
                self.waiting.clear()
                self.deferred.clear()
                problem, self._pending_problem = self._pending_problem, None
                late_problem = self.apply_pending()
                problem = problem or late_problem
                warm_turn, self._warm_turn = self._warm_turn, None
                armed, self._warm_armed = self._warm_armed, False
                if completed and self.suggestion_turn and not stopped_early and not self.closed and not problem:
                    self._keepalive_stamp = self._context_stamp()
                    # * A click racing completion still addresses the same run, including its final queued message.
                    turn = warm_turn or self.suggestion_turn
                    self.agent.keepalive.complete(turn)
                    if armed and (not self._warm_repeat or self.keepalive_state()["eligible"]):
                        try:
                            self.keep_warm(turn)
                        except ValueError:
                            problem = "Keep-Alive is unavailable for this turn."
                else:
                    self.agent.keepalive.invalidate()
                state = self.state()
                # A visible "Stopped" receipt must mean rewind is safe, not that cleanup is still busy.
                stopped, self._interrupted_event = self._interrupted_event, None
                if stopped is not None:
                    self.emit({**stopped, "state": state})
                self.emit({"type": "idle", "state": state, **({"problem": problem} if problem else {})})
                if update and update.revision and completed and not (stopped_early or self.closed or problem):
                    try:
                        update_resume.confirm(update.request, update.revision)
                    except (OSError, ValueError, KeyError, TypeError):
                        # * The worker reports an unconfirmed turn; receipt failure cannot break the completed reply.
                        pass

    def apply_pending(self, *, leased: bool = False) -> str | None:
        """Commit one resolved route between turns. Never look up the profile again at delivery."""
        with self.lock:
            if not self.pending:
                return None
            pending, self.pending = self.pending, {}
            route, self._pending_route = self._pending_route, None
            source, self._pending_source = self._pending_source, None
            self._pending_effort = None
            try:
                with contextlib.nullcontext() if leased else self.agent.configuring():
                    if route is not None:
                        if source != routes.signature(self.agent.cfg):
                            raise ControlError("Another client changed this conversation. Choose the connection again.")
                        self._configure_idle("route", route)
                    for key, value in pending.items():
                        if key not in ("connection_id", "model", "reasoning_effort"):
                            self._configure_idle(key, value)
            except (ControlError, SessionBusy, SessionConfigError, session.SettingsError) as exc:
                return str(exc)
            except (OSError, ValueError, RecursionError):
                return "Could not save the selected settings. Check the session files and try again."
        return None

    def turn(self, text: str, images: list[tuple[str, bytes]], *, follow_up: bool = False,
             display: str | None = None, source: str | None = None, preamble: dict[str, Any] | None = None,
             context_only: bool = False, user_ui: _UserDelivery | None = None,
             prepared: tuple[str, contextlib.ExitStack] | None = None) -> bool:
        asked = display if display is not None else export.without_skills(text)
        if context_only:
            user_ui = None
        try:
            # * A close can race worker startup or the handoff after forget_waiting removes a follow-up.
            if self.closed:
                if user_ui is None:
                    return False
                raise Cancelled()
            checkpoint_id = prepared[0] if prepared else message_ids.new_id()
            with prepared[1].pop_all() if prepared else self.agent.submission(checkpoint_id=checkpoint_id):
                completed = self._turn_locked(text, images, asked, follow_up, display, source, preamble, context_only,
                                              checkpoint_id=checkpoint_id, user_ui=user_ui)
                with self.lock:
                    self._pending_problem = self.apply_pending(leased=True)
                    return completed and not self._pending_problem
        except (Exception, KeyboardInterrupt) as exc:
            # * Lease acquisition and preparation can fail before submit gets a chance to notify its observer.
            if user_ui is None and not isinstance(exc, (SessionBusy, SessionConfigError)):
                raise
            if user_ui is not None and user_ui.delivered:
                raise
            unsent = {"not_sent": [asked], "give_back": [asked], "returned_images": _returned_images(images)}
            if isinstance(exc, (Cancelled, KeyboardInterrupt)):
                self._interrupted_event = {"type": "turn_end", "status": "interrupted", "summary": "",
                                           "kept": False, **unsent}
            else:
                if isinstance(exc, (SessionBusy, SessionConfigError)):
                    self.elsewhere = isinstance(exc, SessionBusy)
                self.emit({"type": "turn_end", "status": "error", **unsent,
                           "summary": f"{exc}. Your message was not sent."})
            return False

    def _turn_locked(self, text: str | None, images: list[tuple[str, bytes]], asked: str, follow_up: bool,
                     display: str | None, source: str | None, preamble: dict[str, Any] | None,
                     context_only: bool, *, retry_commit: str | None = None, checkpoint_id: str | None = None,
                     user_ui: _UserDelivery | None = None) -> bool:
        with self.lock:
            self._consume_journal(local=True)
            if text is not None and (problem := session.credentials_problem(self.agent.cfg)):
                raise SessionConfigError(problem)
            self.fresh = self.fresh and not self.agent.items
            self.invalidate_suggestion()
        if user_ui is not None:
            # * Count under the submission lease, before the new journal row joins the same history.
            user_ui.event["n"] = len(self.asked())
        candidate = not self.titling and session.auto_titles()
        first = candidate and session.first_title_turn(self.dir, retry=text is None)
        at, sent = len(self.agent.items), time.time()
        snap: dict[str, Any] = {}
        tools_before = self.agent.meta["tool_calls"]
        fresh = self.fresh

        def record(commit: str | None) -> None:
            snap["commit"] = commit
            snap["record"] = {"items": at, "commit": commit, "text": asked[:4000], "time": sent,
                              "checkpoint_id": checkpoint_id}
            with self.lock:
                if snap.get("discard"):
                    return
                try:
                    self.save_messages(self.messages() + [snap["record"]])
                except (OSError, ValueError) as exc:
                    self._snapshot_error = f"Could not save the message checkpoint: {exc}"
                else:
                    self._snapshot_error = None

        def discard_checkpoint() -> None:
            # * A stopped worker can finish before its snapshot callback. Neither order may leave a phantom turn.
            with self.lock:
                self.fresh = fresh
                snap["discard"] = True
                try:
                    records = self.messages()
                    if records and records[-1] == snap.get("record"):
                        self.save_messages(records[:-1])
                except (OSError, ValueError) as failure:
                    self._snapshot_error = f"Could not restore the message checkpoints: {failure}"

        parts = [image_part(data) for _, data in images]
        if text is None:
            snap["retry_id"] = self.agent.meta["model_retry"]["id"]
            snap["commit"] = retry_commit
            ready = threading.Event()
            ready.set()
        elif self.fresh:
            trusted = self.agent.cfg.get("project_instructions", True) is not False
            display = asked
            preamble = dict(preamble or {})
            text = session.context_block(self.cwd, project=trusted, model=self.agent.cfg.get("model"),
                                         command_shell=self.agent.command_shell, preamble=preamble) + text
        if text is not None:
            ready = self.snaps.checkpoint_async((asked.splitlines() or [""])[0][:80], record, agent=self.agent)
            self._last_snap = self.agent.tools_gate = ready
            self.fresh = False
        t0 = time.time()
        kept: dict[str, Any] | None = None

        def stopped() -> None:
            # Run by submit() while it still holds the session lock: saved after that, this could replace the turn
            # another window had started meanwhile.
            # The part of a reply on screen when it was stopped stays in the conversation, for the model too: what
            # the person read and answers is what the model goes on from. A call that had ended put its own there.
            nonlocal kept
            cut = self._said.strip() if len(self.agent.items) == self._said_at else ""
            kept = textutil.said_item(self.agent.provider.name, cut) if cut else None
            if kept:
                self.agent.journal("assistant", text=cut, incomplete=True)
            self.agent.interrupted()
            if kept:
                self.agent.items.append(kept)
                self.agent.save_transcript()
                self.agent.save_meta()

        try:
            self._user_ui = user_ui
            try:
                delivery = {"_handoff": user_ui.handoff} if user_ui and user_ui.handoff else {}
                status, summary = self.agent.submit(text, [p for p in parts if p], clear_cancel=False,
                                                    on_cancel=stopped, follow_up=follow_up, preamble=preamble,
                                                    context_only=context_only, **message_origin(display, source),
                                                    **delivery)
            finally:
                self._user_ui = None
        except attachments.DeliveryError as exc:
            ready.wait()
            returned = _returned_images(images)
            if isinstance(exc, attachments.UncertainDelivery):
                self.emit({"type": "turn_end", "status": "error", "summary": str(exc)})
                self.emit({"type": "returned", "texts": [asked], "images": returned})
                return False
            discard_checkpoint()
            self.emit({"type": "turn_end", "status": "error", "summary": str(exc), "not_sent": [asked],
                       "give_back": [asked], "returned_images": returned})
            return False
        except (Cancelled, KeyboardInterrupt):
            self._said = ""
            if user_ui is not None and not user_ui.delivered:
                discard_checkpoint()
                raise
            # Never block stop on an unfinished initial snapshot, and skip diffing when no tool ran in this turn.
            if ready.is_set() and self.agent.meta["tool_calls"] != tools_before:
                self.report_changes(snap.get("commit"))
            self._interrupted_event = {"type": "turn_end", "status": "interrupted", "summary": "", "kept": bool(kept)}
            return False
        except Exception as exc:  # noqa: BLE001
            ready.wait()
            if user_ui is not None and not user_ui.delivered:
                discard_checkpoint()
                raise
            if text is not None or self.agent.meta["tool_calls"] != tools_before:
                self.report_changes(snap.get("commit"))
            self.emit({"type": "turn_end", "status": "error", "summary": repr(exc)})
            return False
        finally:
            self.agent.tools_gate = None
        ready.wait()
        if text is not None or self.agent.meta["tool_calls"] != tools_before:
            self.report_changes(snap.get("commit"))
        elapsed_s = round(time.time() - t0, 1)
        retry = self.agent.meta.get("model_retry")
        if retry and retry.get("headless") is not True:
            self._bind_retry_snapshot(snap, retry["id"])
            retry = self.agent.meta.get("model_retry")
        self.emit({"type": "turn_end", "status": status, "summary": summary if status != "replied" else "",
                   "elapsed_s": elapsed_s, **self.agent._turn_error, **({"retry_id": retry["id"]} if retry else {})})
        if text is not None:
            hooks.run_event("post_turn", {"session": self.dir.name, "cwd": str(self.cwd), "status": status,
                                          "elapsed_s": elapsed_s}, cwd=self.cwd, blocking=False)
        if candidate and not self.closed and status in ("replied", "done"):
            self.titling = True
            if first:
                # * A pending model change can apply before the background thread starts.
                self._title_worker = threading.Thread(target=self.name, args=(dict(self.agent.cfg),),
                                                      name="freehand-title", daemon=True)
                self._title_worker.start()
        if self._update_turn and status in ("replied", "done"):
            with self.lock:
                update = self._update_turn
                turn_id = checkpoint_id or snap.get("retry_id")
                if update and not self.pending and update.request["resume"]["cursor"].split(":")[0] == turn_id:
                    update.revision = self._update_revision(update.request, update.drafts)
        return status in ("replied", "done")

    def _bind_retry_snapshot(self, snap: dict[str, Any], retry_id: str) -> None:
        """Bind the receipt to the original message under its lease, including repeated tool-free failures."""
        if not snap.get("commit") and not snap.get("retry_id"):
            return
        try:
            records = self.messages()
            last = records[-1] if records else {}
            if snap.get("retry_id") and last.get("retry_id") != snap["retry_id"] and not snap.get("commit"):
                # * A headless turn or one without snapshots has no file checkpoint to extend.
                return
            key = "retry_id" if snap.get("retry_id") else "commit"
            if not last.get("commit") or last.get(key) != snap[key]:
                raise SnapshotError("The retry has no matching message checkpoint.")
            last["retry_id"] = retry_id
            self.save_messages(records)
        except (OSError, ValueError, SnapshotError) as exc:
            # * The receipt survives a restart. Revoke it under the lease before a tool can escape this undo.
            self._invalidate_model_retry()
            self.agent.log(f"Could not bind the retry to its message checkpoint: {exc}")

    def _retry_commit(self, retry_id: str) -> str | None:
        """Bind every continuation to the original message, even when the last tool interval starts later."""
        if self.agent.meta["model_retry"].get("headless") is True:
            return None
        try:
            records = self.messages()
            if (not records and not self.snaps.entries()) or (records and not records[-1].get("commit")):
                return None
            if not records or records[-1].get("retry_id") != retry_id:
                raise SnapshotError("The retry has no matching message checkpoint.")
            if self.snaps.disabled:
                raise SnapshotError(self.snaps.disabled)
            return self.snaps.resume(records[-1]["commit"])
        except (OSError, ValueError, SnapshotError) as exc:
            raise ControlError(f"Could not verify the retry checkpoint: {exc}") from None

    def report_changes(self, commit: str | None) -> None:
        """After a turn: which files it changed, kept in the journal so the conversation shows it again later."""
        if not commit or self.snaps.disabled:
            return
        try:
            found = self.snaps.diff(commit, max_chars=0)
            self.snaps.finish(commit, found["to"])
        except SnapshotError:
            return
        if found["files"]:
            self.agent.journal("changes", files=found["files"][:200], commit=commit, to=found["to"])
            self.emit({"type": "changes", "files": found["files"][:200], "commit": commit, "to": found["to"]})

    def messages(self) -> list[dict[str, Any]]:
        try:
            return json.loads((self.dir / "messages.json").read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return []

    def save_messages(self, records: list[dict[str, Any]]) -> None:
        """Save the message records used by rewind and undo."""
        session._atomic_write_json(self.dir / "messages.json", records)

    def interrupt(self, *, target: str | None = None) -> None:
        """Legacy callers stop the user's command first. A targeted stop never falls through to other work."""
        if target not in (None, "shell", "turn"):
            raise ControlError("Choose the command or the turn to stop.")
        with self.lock:
            stop_shell = target == "shell" or (target is None and self.shell_proc is not None)
            shell = self.shell_proc[0] if stop_shell and self.shell_proc else None
            if stop_shell and self.shell_cancel is not None:
                self.shell_cancel.set()
            busy = self.busy and not stop_shell
            first = busy and not self.stopping
            if busy:
                self.stopping = True
        if stop_shell:
            if shell is not None:
                user_shell.stop_shell(shell)
            return
        if not busy:
            # * Stopping only children leaves the completed reply's cache prefix valid.
            self.agent.drain_background_jobs(cancel=True)
            return
        if first:
            self.emit({"type": "stopping"})
        self.agent.cancel()

    def _wait_snapshot(self) -> None:
        snap = self._last_snap
        if snap is not None:
            snap.wait()
            if self._snapshot_error:
                raise ControlError(self._snapshot_error)

    def idle(self) -> None:
        if self.busy:
            raise ControlError("This waits until the model is done.")
        if self.agent.has_background_jobs():
            raise ControlError("Stop the background jobs or wait for them to finish first.")

    # ---- the person's own commands -------------------------------------------------------------------------------- #
    def shell(self, command: str, share: bool = True) -> dict[str, Any]:
        """`!command`: run in the person's shell, in the working directory; the model gets the output with the next
        message unless *share* is off."""
        self._require_writable()
        command = command.strip()
        if not command:
            raise ControlError("There is no command.")
        box: list[Any] = []
        cancel = threading.Event()
        with self.lock:
            if self.closed:
                raise ControlError("This conversation is closed.")
            if self.shell_proc is not None:
                raise ControlError("A shell command is already running. Stop it before starting another.")
            self._update_turn = None
            self.invalidate_suggestion()
            self.shell_proc, self.shell_cancel = box, cancel

        def started(proc: Any) -> None:
            with self.lock:
                box.append(proc)
            if cancel.is_set():
                user_shell.stop_shell(proc)

        try:
            self.emit({"type": "shell_start", "command": command})
            with self.agent.subagent_activity(self.cwd):
                limit = int(self.agent.cfg.get("tool_output_max_chars") or 40000)
                rc, output = user_shell.run_shell(command, self.cwd, limit, started=started)
            # * Sharing still writes the session after the child exits. It belongs to the same busy interval.
            if cancel.is_set() or (box and box[0].returncode is not None and box[0].returncode < 0):
                output += "\n[stopped]"
            if share:
                shared = f"I ran this command myself:\n$ {command}\n{output.rstrip()}\n[exit {rc}]"
                with self.lock:
                    if self.closed:
                        share = False
                    elif self.busy:
                        self.agent.queue_message(shared, meta={"context_only": True})
                    else:
                        self._consume_journal()
                        try:
                            self.agent.add_user_context(shared)
                        except (SessionBusy, SessionConfigError) as exc:
                            output += f"\n[output was not shared: {exc}]"
                            share, self.elsewhere = False, isinstance(exc, SessionBusy)
                        else:
                            self.mine()
            event = {"type": "shell", "command": command, "rc": rc,
                     "output": clip(output.rstrip("\n")), "shared": share}
            self.emit(event)
            return event
        finally:
            with self.lock:
                self.shell_proc = self.shell_cancel = None

    def changes(self, commit: str | None = None, to: str | None = None, *, undo: bool = False) -> dict[str, Any]:
        """Show a checkpoint diff or the files affected by undoing a continued turn."""
        self._wait_snapshot()
        if self.snaps.disabled:
            return {"off": self.snaps.disabled, "files": [], "patch": "", "label": ""}
        label = ""
        preview = False
        if commit is None:
            entries = self.snaps.entries()
            if not entries:
                return {"files": [], "patch": "", "label": ""}
            last = entries[-1]
            commit, label = last["commit"], last["label"]
            preview = undo and to is None and (last.get("segments") or last.get("retry_pending"))
        try:
            if preview:
                return {"files": self.snaps.preview_restore_to(commit), "patch": "", "label": label, "planned": True}
            return {**self.snaps.diff(commit, to), "label": label}
        except SnapshotError as exc:
            raise ControlError("The saved checkpoint for these changes could not be read, so they cannot be shown "
                               "here. The Git panel still shows the folder's uncommitted changes.",
                               detail=str(exc)) from None

    def undo(self) -> dict[str, Any]:
        """Put the files back as they were before the person's last message; the model is told with the next one."""
        return self._restore_last(None)

    def revert_files(self, paths: list[str]) -> dict[str, Any]:
        """Restore selected files without dropping the last checkpoint."""
        return self._restore_last(paths)

    def _invalidate_file_retry(self) -> None:
        self._invalidate_model_retry()
        self._update_turn = None
        if not update_resume.revoke_file_resume(self.dir):
            # * Never wait on the worker queue under the snapshot and session locks. A non-passive event
            # * invalidates the confirmed revision even if the worker still holds an older receipt.
            try:
                self.agent.journal("update_resume_revoked")
            except OSError as exc:
                raise SnapshotError("Could not invalidate the pending update continuation.") from exc

    def _invalidate_model_retry(self) -> None:
        # * A partial restore must never leave a retry for tools whose files were undone.
        with self.agent._meta_lock:
            if "model_retry" in self.agent.meta:
                draft = self.agent.meta.copy()
                del draft["model_retry"]
                try:
                    self.agent._write_meta_locked(draft)
                except (OSError, ValueError, RecursionError) as exc:
                    raise SnapshotError(f"Could not cancel the pending retry: {exc}") from exc
                del self.agent.meta["model_retry"]

    def _restore_last(self, paths: list[str] | None) -> dict[str, Any]:
        self.idle()
        with self._history_lock(), self.lock:
            self.idle()
            try:
                session.check_rewind(self.agent)
            except (OSError, ValueError) as exc:
                raise ControlError(str(exc)) from None
            if self.snaps.disabled:
                raise ControlError(self.snaps.disabled)
            entries = self.snaps.entries()
            if not entries:
                raise ControlError("Nothing to undo in this session." if paths is None else
                                   "There is no checkpoint to put these files back to.")
            self.invalidate_suggestion()
            last = entries[-1]
            try:
                if paths is None:
                    restored = self.snaps.undo(require_end=True, before_apply=self._invalidate_file_retry)
                    last, done = restored or (last, [])
                else:
                    done = self.snaps.restore_paths(last["commit"], paths, before_apply=self._invalidate_file_retry)
            except SnapshotError as exc:
                raise ControlError(f"The files could not be restored: {exc}") from None
            if done:
                files = ", ".join(p for _, p in done[:20]) + (f" and {len(done) - 20} more" if len(done) > 20 else "")
                self.agent.notes.append(f"[harness] the user undid the file changes made since their message "
                                        f"“{last['label']}”; these files are back to their earlier state: {files}.")
            return {"label": last["label"], "files": [{"status": s, "path": p} for s, p in done]}

    def cut_point(self, record: dict[str, Any] | None, text: str, nth: int, *,
                  users: list[dict[str, Any]] | None = None) -> int | None:
        """Where the transcript goes back to: before the message's item. None when a context edit took it out."""
        origins = getattr(self.agent, "meta", {}).get("user_origins") or {}
        provider = getattr(self.agent, "provider", None)
        summary = None
        if users is not None:
            # * Older sessions use snippet matches. A quotation in the summary must not consume a user ordinal.
            try:
                summary = rolling.locate(self.agent.items, origins, provider.name,
                                         self.dir / "log" / "journal.jsonl", cutting=True)
            except (OSError, ValueError, RecursionError):
                return None
        return textutil.rewind_cut_point(self.agent.items, record, text, nth, origins=origins, users=users,
                                         provider=provider.name if provider else None,
                                         summary_index=summary.index if summary else None)

    def _turn_cut(self, record: dict[str, Any] | None, shown: list[dict[str, Any]], n: int) -> int | None:
        text, nth = textutil.rewind_match(shown, n)
        snippet = text.strip()[:200]
        try:
            users = message_ids.visible_users(self.dir / "log" / "journal.jsonl")
        except (OSError, ValueError, RecursionError):
            # * A malformed boundary cannot authorize removal of any conversation history.
            return None
        # * Delivered messages also occupy user items but have no checkpoint. Count their actual expansions.
        turns = 0
        for event in users:
            if event.get("queued") or event.get("context_only"):
                if snippet in export.user_text(str(event.get("text", ""))):
                    nth += 1
            elif turns == n:
                origins = self.agent.meta["user_origins"]
                refs = {entry["msg_id"] for entry in origins.get("entries", ())}
                if event["msg_id"] in refs or (origins.get("complete") and refs and None not in refs):
                    return textutil.bound_cut_point(self.agent.items, record, event, users, origins,
                                                    self.agent.provider.name)
                break
            else:
                turns += 1
        else:
            return None
        return self.cut_point(record, text, nth, users=users)

    def _check_cut(self, cut: int, users: int) -> history_cut.Cut:
        try:
            return history_cut.plan(self.dir, self.agent.meta, self.agent.items, self.agent.provider.name, cut, users)
        except (OSError, ValueError, RecursionError) as exc:
            raise ControlError(str(exc)) from None

    def rewind_preview(self, n: int) -> dict[str, Any]:
        self.idle()
        shown, records = self.asked(), self.messages()
        if not 0 <= n < len(shown):
            raise ControlError("There is no such message to go back to.")
        record = history_cut.align_records(shown, records)[n]
        if self._last_snap is not None and not self._last_snap.is_set():
            return {"files": [],
                    "off": "The file checkpoint is still being saved. Only the conversation will be undone."}
        if self.snaps.disabled or not record or not record.get("commit"):
            return {"files": [], "off": self.snaps.disabled or "No saved file checkpoint for this message."}
        try:
            return {"files": self.snaps.preview_restore_to(record["commit"])}
        except SnapshotError as exc:
            return {"files": [], "off": str(exc)}

    @contextlib.contextmanager
    def _history_lock(self) -> Iterator[None]:
        self._require_writable()
        # * A local idle check cannot rule out a terminal or another server owning the session.
        self._wait_snapshot()
        try:
            with self.agent._session_lock():
                yield
        except SessionBusy as exc:
            raise ControlError(str(exc)) from None

    def rewind(self, n: int, what: str, force: bool = False) -> dict[str, Any]:
        """Back to before the person's message number *n*: the "conversation", the "code", or "both". Returns the
        message's text, for the input, and the files whose changes by someone else *force* overwrote (put_back()
        restores them)."""
        self.idle()
        with self._history_lock():
            try:
                session.check_rewind(self.agent)
            except (OSError, ValueError) as exc:
                raise ControlError(str(exc)) from None
            return self._rewind_locked(n, what, force)

    def _rewind_locked(self, n: int, what: str, force: bool) -> dict[str, Any]:
        shown = self.asked()
        if not 0 <= n < len(shown) or what not in ("conversation", "code", "both"):
            raise ControlError("There is no such message to go back to.")
        records = history_cut.align_records(shown, self.messages())
        record = records[n] or None
        text = shown[n]["text"]
        cut = self._turn_cut(record, shown, n)
        code, talk = what in ("code", "both"), what in ("conversation", "both")
        selection = self._check_cut(cut, n) if talk and cut is not None else None
        changes: list[tuple[str, str]] = []
        if code and (self.snaps.disabled or not record or not record.get("commit")):
            raise ControlError(self.snaps.disabled or "No saved file checkpoint for this message.")
        if record and record.get("commit") and not self.snaps.disabled:
            try:
                changes = self.snaps.restore_changes(record["commit"])
            except SnapshotError as exc:
                if code:
                    raise ControlError(f"The files could not be restored: {exc}") from None
        if talk and cut is None:
            raise ControlError("A context edit took this message out of the transcript; only the files can go back.")
        if code and not talk and not changes:
            raise ControlError("The files have not changed since this message.")
        if code and changes:
            self.invalidate_suggestion()
            self.agent.keepalive.invalidate()
        more = f" and {len(changes) - 20} more" if len(changes) > 20 else ""
        listing = ", ".join(p for _, p in changes[:20]) + more
        overwritten: list[str] = []
        if code and record and changes:
            try:
                changes = self.snaps.restore_to(record["commit"], require_end=True, force=force,
                                                before_apply=self._invalidate_file_retry)
                overwritten = self.snaps.overwritten[1] if self.snaps.overwritten else []
                more = f" and {len(changes) - 20} more" if len(changes) > 20 else ""
                listing = ", ".join(p for _, p in changes[:20]) + more
            except SnapshotError as exc:
                raise ControlError(f"The files could not be restored: {exc}") from None
        if talk and cut is not None:
            restored = "Project files were already restored separately. " if code and changes else ""
            with self.lock:
                problem = None
                try:
                    self.idle()
                    session.rewind_conversation(self.agent, cut, n, acquire_lock=False, selection=selection,
                                                records=records[:n])
                except rewind.CommittedError as exc:
                    problem = str(exc)
                except (OSError, ValueError, RecursionError, ControlError) as exc:
                    raise ControlError(f"{restored}Conversation rewind failed. {exc}") from None
                self.fresh = not self.agent.items
                try:
                    if not (code and changes):
                        self.invalidate_suggestion()
                    self.mine(rewound=True)
                except Exception as exc:
                    problem = f"{problem or 'The conversation was rewound.'} Could not refresh the session. {exc}"
                if problem:
                    raise ControlError(restored + problem)
            if not code and changes:
                self.agent.notes.append("[harness] the user rewound the conversation to before one of their messages; "
                                        f"the files kept the changes made after it: {listing}.")
        elif code and changes:
            with self.lock:
                if state := session.save_file_rewind_meta(self.agent):
                    self._consume_journal(local=True)
                    self.agent.observe("todos", **state)
            first = (text.strip().splitlines() or [""])[0]
            self.agent.notes.append(f"[harness] the user put the files back as they were before their message "
                                    f"“{first[:80]}”: {listing}.")
        return {"text": text if talk else "", "source": shown[n].get("source"),
                "files": len(changes) if code else 0, "conversation": talk,
                "overwritten": overwritten}

    def put_back(self) -> dict[str, Any]:
        """Put back the person's own changes that a forced rewind overwrote; the model is told with the next message."""
        self.idle()
        with self._history_lock(), self.lock:
            self.idle()
            try:
                session.check_rewind(self.agent)
            except (OSError, ValueError) as exc:
                raise ControlError(str(exc)) from None
            self.invalidate_suggestion()
            return self._put_back_locked()

    def _put_back_locked(self) -> dict[str, Any]:
        if not self.snaps.overwritten:
            raise ControlError("There are no overwritten changes to put back.")
        before, paths = self.snaps.overwritten
        try:
            done = self.snaps.restore_paths(before, paths, before_apply=self._invalidate_file_retry)
        except SnapshotError as exc:
            raise ControlError(f"The files could not be restored: {exc}") from None
        self.snaps.overwritten = None
        if done:
            files = ", ".join(p for _, p in done[:20]) + (f" and {len(done) - 20} more" if len(done) > 20 else "")
            self.agent.notes.append(f"[harness] the user put back their own changes to these files: {files}.")
        return {"files": [{"status": s, "path": p} for s, p in done]}

    def branch(self, n: int) -> Path:
        """A new session holding this one up to the end of the turn the person's message number *n* started: the
        transcript, the journal it is shown from, the images and the file snapshots. This session is left as it is,
        and so are the files in the folder: both sessions work on them."""
        if self.busy:
            raise ControlError("This waits until the model is done.")
        with self._history_lock():
            self._sync_session()
            return self._branch_locked(n)

    def _branch_locked(self, n: int) -> Path:
        shown = self.asked()
        if not 0 <= n < len(shown):
            raise ControlError("There is no such reply to branch from.")
        records = history_cut.align_records(shown, self.messages())
        items, kept = list(self.agent.items), records[:n + 1]
        selection = None
        if n + 1 < len(shown):                             # a reply before the last: cut before the next message
            nxt = n + 1
            record = records[nxt] or None
            cut = self._turn_cut(record, shown, nxt)
            if cut is None:
                raise ControlError("A context edit took the next message out of the transcript, so the conversation "
                                   "cannot be cut after this reply.")
            selection = self._check_cut(cut, nxt)
            items, kept = selection.items, selection.records(kept)
        else:
            kept = [record for record in kept if record]
        meta = selection.meta if selection else history_cut.baseline(self.agent.meta, items, self.agent.provider.name)
        d = session.create(self.cwd, interactive=True, project=session.project_path(session.info(self.dir)) is not None)
        session.copy_memory(self.dir, d, selection.memory if selection else None)
        for name in ("config.json", "prompt.md", "snapshots.json", "todos.json"):
            if (self.dir / name).exists():
                shutil.copy2(self.dir / name, d / name)
        for name in ("images", "snapshots.git"):
            if (self.dir / name).is_dir():
                shutil.copytree(self.dir / name, d / name)
        session.copy_journal(self.dir, d, rewind_users=n + 1 if n + 1 < len(shown) else None)
        if n + 1 < len(shown):                             # what came after, taken back as a rewind takes it back
            with open(d / "log" / "journal.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps({"ts": round(time.time(), 3), "turn": self.agent.meta.get("turn", 0),
                                    "kind": "rewind", "users": n + 1}) + "\n")
        session._atomic_write_json(d / "messages.json", kept)
        (d / ".state").mkdir(exist_ok=True)
        meta = {**meta, "status": "idle", "finish_summary": None}
        session._atomic_write_json(d / ".state" / "meta.json", meta)
        copy = Agent(d)                                    # writes the transcript with its hash and last good copy
        copy.log_to_stderr = False
        copy.start()
        copy.items = items
        copy.save_transcript()
        copy.save_meta()
        title = session.info(self.dir).get("title") or "Untitled"
        session.set_title(d, title if title.endswith("(branch)") else f"{title} (branch)")
        return d

    IMAGE_FILE_MAX = 20_000_000

    def image_file(self, raw: str) -> tuple[bytes, str]:
        """An image the model shows in a reply (`![...](path)`): read for the page, but only an image (by its bytes),
        and only from the working directory, its Git worktrees, the session or the temp directories, so a reply
        cannot put an unrelated file of the machine on the page."""
        import tempfile
        from freehand import workbench
        from freehand.runtime.agent import image_mime
        workdir = Path(self.agent.cfg.get("workdir") or self.cwd).expanduser().resolve()
        path = Path(raw.removeprefix("file://")).expanduser()
        path = (path if path.is_absolute() else workdir / path).resolve()
        roots = {workdir.resolve(), self.dir.resolve(), Path(tempfile.gettempdir()).resolve(), Path("/tmp").resolve()}
        if (not path.is_file() or (not any(path == r or r in path.parents for r in roots)
                                  and not workbench.in_related_worktree(workdir, path))):
            raise ApiError(404, "No such image here.")
        if path.stat().st_size > self.IMAGE_FILE_MAX:
            raise ApiError(413, "The image is too large to show.")
        data = path.read_bytes()
        kind = image_mime(data)
        if not kind:
            raise ApiError(404, "That is not an image.")
        return data, kind

    def context(self) -> dict[str, Any]:
        """The transcript the model edits, item by item, for looking at: nothing here changes it."""
        rows = [item_summary(item) for item in self.agent.items]
        total = sum(r["chars"] for r in rows) or 1
        tokens = self.agent.meta.get("last_context_tokens") or 0
        for r in rows:                               # the API counts tokens for the whole; an item gets its share
            r["tokens"] = round(tokens * r["chars"] / total) if tokens else round(r["chars"] / 4)
        return {"items": rows, "tokens": tokens, "window": self.agent.cfg.get("context_window"),
                "path": str(self.dir / "transcript.json")}

    def configure(self, key: str, value: Any, *, scope: str | None = None) -> None:
        """Resolve session choices under the controller lock. A running turn keeps its original route."""
        self._require_writable()
        if key in ("progress_updates", "next_question"):
            if type(value) is not bool:
                raise ControlError(f"{key} must be true or false.")
        elif key == "compaction":
            from freehand.runtime.compaction import validate
            try:
                value = validate(value)
            except ValueError as exc:
                raise ControlError(str(exc)) from None
        elif key not in ("route", "model", "reasoning_effort"):
            raise ControlError("This setting cannot be changed here.")
        with self.lock:
            if self.closed:
                raise ControlError("This conversation is closed.")
            try:
                with contextlib.nullcontext() if self.busy else self.agent.configuring():
                    if not self.busy:
                        self._consume_journal()
                    if key in ("route", "model", "reasoning_effort"):
                        route = connections.session_route(self.cwd, self._pending_route or self.agent.cfg,
                                                          key, value, scope=scope, pending_effort=self._pending_effort)
                        if self.busy:
                            self._defer_route(key, value, route)
                            return
                        key, value = "route", route
                    if self.busy:
                        if key in ("compaction", "progress_updates") and self.agent.cfg.get(key) != value:
                            self.agent.keepalive.invalidate()
                        self.pending[key] = value
                        return
                    self._configure_idle(key, value)
            except (SessionBusy, SessionConfigError, session.SettingsError, connections.WorkbenchError) as exc:
                raise ControlError(str(exc)) from None
            except (OSError, ValueError, RecursionError):
                message = "Could not save the selected settings. Check the session files and try again."
                raise ControlError(message) from None

    def _defer_route(self, key: str, value: Any, route: dict[str, Any]) -> None:
        # * Only the public selection goes into state, events and replay. The resolved endpoint stays private.
        if key == "route":
            self.pending["connection_id"] = route["connection_id"]
            self._pending_effort = value.get("reasoning_effort")
        elif key == "reasoning_effort" or self._pending_effort is not None:
            self._pending_effort = route["reasoning_effort"]
        if key == "route" or self._pending_route is None:
            self._pending_source = routes.signature(self.agent.cfg)
        self._pending_route = route
        self.pending.update(model=route["model"], reasoning_effort=route["reasoning_effort"])
        self.agent.keepalive.invalidate()
        self.emit({"type": "configured", "state": self._snapshot()})

    def _configure_idle(self, key: str, value: Any) -> None:
        if key == "route":
            try:
                converted = self.agent._switch_api_locked(**value)
            except (KeyError, TypeError, IndexError, AttributeError):
                raise ControlError("Could not convert the saved conversation. Check the transcript.") from None
            self.invalidate_suggestion()
            self._keepalive_stamp = self._warm_turn = None
            self._warm_armed = False
            self.mine()
            self.emit({"type": "configured", "state": self._snapshot(), "converted": converted})
            return
        self.suggestions.cancel()
        cfg = json.loads((self.dir / "config.json").read_text(encoding="utf-8"))
        cfg[key] = value
        session._atomic_write_json(self.dir / "config.json", cfg)
        self.agent.sync()
        self.mine()
        session.save_setting(key, value)
