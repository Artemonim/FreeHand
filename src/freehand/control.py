"""A session driven by a program instead of the terminal interface: the web and desktop interface (server.py).

A Controller owns one session's Agent. It runs each turn in a thread, as the terminal interface does (a snapshot of
the files first, the environment and instructions in front of the first message, messages typed meanwhile delivered at
the model's next step), and reports what happens as plain dicts to whoever listens. What has happened before is read
back from the journal with history(), in the same shapes.
"""
from __future__ import annotations

import base64
import codecs
import contextlib
import json
import shutil
import threading
import time
import uuid
from collections import Counter, deque
from concurrent.futures import Future
from pathlib import Path
from typing import Any, Callable, Iterator

from freehand import export, hooks, inputs, session, ui
from freehand.runtime import filetools, providers, subagent_usage
from freehand.runtime.agent import (COMMAND_TOOLS, Agent, Cancelled, SessionBusy, SessionConfigError,
                                    estimate_from_sizes, image_part, message_origin, plan_signs)
from freehand.snapshots import SnapshotError, Snapshots
from freehand.suggestions import Suggestions

OUTPUT_MAX = 20000            # characters of a command's output sent to an interface; the whole is in the session
TAIL_EVERY_S = 0.2            # how often a running command's output file is read for the interface
WATCH_EVERY_S = 0.5           # how often the journal is looked at for what another Freehand process does
IMAGES_MAX = 8


def _display_text(text: str, origin: dict[str, str] | None) -> str:
    return origin["display"] if origin and "display" in origin else export.without_skills(text)


def _waiting_text(entry: dict[str, Any] | None, fallback: str = "") -> str:
    return _display_text(entry["text"], entry.get("_origin")) if entry else export.without_skills(fallback)


def doing(event: dict[str, Any], was: dict[str, Any] | None) -> dict[str, Any] | None:
    """What a turn is at after *event*: thinking, writing, running a command (its first line) or another tool,
    retrying, compacting; None once it ended. Events that say nothing new keep *was*.

    *label* is the description of the turn's latest step, kept while the model thinks between steps, as the
    conversation's own live line keeps it: what Activity shows, so it says what the conversation says."""
    kind = event.get("type")
    label = {"label": was["label"]} if was and was.get("label") else {}
    if kind in ("model_call", "reasoning", "tool_end", "retry_end"):
        return was if kind == "reasoning" and was and was["kind"] == "thinking" else {"kind": "thinking", **label}
    if kind == "text":
        return was if was and was["kind"] == "writing" else {"kind": "writing", **label}
    if kind == "tool_start":
        args = event.get("args") if isinstance(event.get("args"), dict) else {}
        description = args.get("description")
        description = " ".join(description.split())[:120] if isinstance(description, str) else ""
        if event.get("name") in filetools.NAMES:
            path = filetools.display_args(event["name"], args).get("path", "")
            title = description or " ".join(f"{event['name']} {path}".split())[:160]
            return {"kind": "tool", "text": title, "label": title}
        line = description or next((ln.strip() for ln in str(args.get("command") or "").splitlines() if ln.strip()), "")
        if description:
            label = {"label": description}
        return ({"kind": "command", "text": line[:160], **label} if event.get("name") in COMMAND_TOOLS
                else {"kind": "tool", "text": str(event.get("name") or ""), **label})
    if kind == "retry":
        return {"kind": "retrying", **label}
    if kind == "compaction_start":
        return {"kind": "compacting", **label}
    if kind in ("turn_end", "idle", "interrupt"):
        return None
    return was

class ControlError(Exception):
    """Something the person has to know about before a turn can start; the message is for them, *detail* (what a
    tool said) for a bug report."""

    def __init__(self, message: str = "", detail: str = "") -> None:
        super().__init__(message)
        self.detail = detail


def clip(text: str, limit: int = OUTPUT_MAX) -> str:
    if len(text) <= limit:
        return text
    return text[: limit // 2] + f"\n… {len(text) - limit:,} characters …\n" + text[-limit // 2:]


def _subagent_history(entry: dict[str, Any]) -> dict[str, Any]:
    """One subagent call for the web history. The prompt stays on args; the card carries the result fields."""
    args = entry.get("args") if isinstance(entry.get("args"), dict) else {}
    if set(args) <= {"_truncated"}:
        args = {}
    view = export.subagent_view(args, entry.get("result"), stopped=bool(entry.get("stopped")))
    envelope = entry.get("result") if isinstance(entry.get("result"), dict) else {}
    return {"type": "tool", "name": "subagent", "args": args, "done": view["done"], "ok": view["ok"],
            "status": view["status_line"], "output": view["summary"], "subagent": view["card"],
            "at": envelope.get("ts"), "parent_turn": entry.get("parent_turn"),
            "jobs": [_job_event(job) for job in entry.get("jobs", [])], **_tool_history_state(entry)}


def _job_event(job: dict[str, Any]) -> dict[str, Any]:
    """The same compact child card for journal replay and live notifications."""
    keys = ("job_id", "parent_call_id", "parent_turn", "call_id", "batch_id", "index", "route", "description",
            "mode", "cwd", "background", "revision", "state", "status", "elapsed_s", "progress", "idle_s",
            "audit_pending", "process_status", "journal_error", "delivery_error")
    event = {key: job[key] for key in keys if key in job}
    if "result" in job:
        event["subagent"] = export.job_view(job)["card"]
    return {"type": "subagent_job", **event}


def _bash_event(job: dict[str, Any]) -> dict[str, Any]:
    """Keep log content out of the event buffer. The authenticated tail route reads it on demand."""
    keys = ("job_id", "session_id", "parent_call_id", "parent_turn", "tool", "command", "description", "cwd",
            "pid", "started_at", "finished_at", "duration_s", "idle_s", "revision", "state", "status", "exit_code",
            "bytes_written", "reason", "journal_error", "delivery_error", "output_error", "external")
    return {"type": "bash_job", **{key: job[key] for key in keys if key in job}}


def _tool_history_state(entry: dict[str, Any]) -> dict[str, Any]:
    state = {"active": True} if entry.get("active") else {}
    if entry.get("inherited"):
        state["inherited"] = True
    if entry.get("call_id"):
        state.update(call_id=entry["call_id"], started_at=entry.get("ts"))
    return state


def edit_event(data: dict[str, Any], you: bool) -> dict[str, Any]:
    if data.get("viewed"):
        return {"type": "context_edit", "viewed": True, "note": ui.viewed_note(data["viewed"])}
    before, after = data.get("tokens_before"), data.get("tokens_after_est")
    return {"type": "context_edit", "you": you, "note": ui.edit_note(data),
            "tokens_before": before, "tokens_after": after}


def history(d: Path) -> list[dict[str, Any]]:
    """The session so far as the events an interface shows, from its journal. "at" is when each happened, where the
    journal says: how long a turn took is read from it."""
    out: list[dict[str, Any]] = []
    asked = 0
    for e in export.timeline_with_pictures(d):
        k = e["kind"]
        if k == "user":
            entry = {"type": "user", "text": e["text"], "queued": bool(e.get("queued")), "images": e.get("images", 0),
                     "at": e.get("ts"), "pictures": e["pictures"]}
            if not e.get("queued"):
                entry["n"] = asked               # which of the person's messages this is: what a rewind names
                asked += 1
            out.append(entry)
        elif k == "shared":
            out.append({"type": "shared", "text": clip(e["text"])})
        elif k == "assistant":
            out.append({"type": "assistant", "text": e["text"], "at": e.get("ts")})
        elif k == "reasoning":
            out.append({"type": "thought", "text": e["text"], "at": e.get("ts")})
        elif k == "finish":
            out.append({"type": "finish", "summary": e["summary"], "at": e.get("ts")})
        elif k == "edit":
            keys = ("tokens_before", "tokens_after_est", "before", "after", "viewed", "images_before", "images_after")
            out.append(edit_event({key: e.get(key) for key in keys}, bool(e.get("you"))))
        elif k in ("compaction", "compaction_failed"):
            out.append({"type": "compaction", "note": ui.compaction_note(e)})
        elif k == "interrupt":
            if out and out[-1]["type"] == "assistant":
                out[-1]["cut"] = True                    # what the model was writing when it was stopped
            out.append({"type": "interrupt", "at": e.get("ts")})
        elif k == "refusal":
            out.append({"type": "turn_end", "status": "stopped_refusal", "summary": ""})
        elif k == "turn_end":
            out.append({"type": "turn_end", "status": e["status"], "summary": e["summary"], "at": e.get("ts"),
                        **({"retry_id": e["retry_id"]} if e.get("retry_id") else {})})
        elif k == "changes":
            out.append({"type": "changes", "files": e["files"], "commit": e.get("commit"), "to": e.get("to")})
        elif k in filetools.NAMES:
            result = e.get("result")
            view = export.file_view(k, e["args"], result, stopped=bool(e.get("stopped")))
            out.append({"type": "tool", "name": k, "args": e["args"], "done": view["status"] != "incomplete",
                        "at": (result or {}).get("ts"), **_tool_history_state(e), **view})
        elif k == "subagent":
            out.append(_subagent_history(e))
        elif k in ("subagent_jobs", "bash_jobs"):
            result = e.get("result")
            out.append({"type": "tool", "name": k, "args": e["args"], "done": bool(result),
                        "at": (result or {}).get("ts"), **_tool_history_state(e),
                        **export.jobs_view(e["args"], result, stopped=bool(e.get("stopped")))})
        elif k in (*COMMAND_TOOLS, "apply_patch", "view_image", "checkpoint", "todo"):
            r = e.get("result") or {}
            args = e["args"] if "_truncated" not in e["args"] else {"command": e["args"]["_truncated"]}
            entry = {"type": "tool", "name": k, "args": args, "done": bool(r), "ok": True, "status": "",
                     "at": r.get("ts"), **_tool_history_state(e)}
            if e.get("bash_job"):
                output, ok, status = export.background_parts(e["bash_job"])
                entry.update(done=True, output=clip(output), ok=ok, status=status, bash_job=_bash_event(e["bash_job"]))
            elif r.get("cancelled"):
                entry.update(ok=False, status="stopped",
                             output=export.bash_output(e, max_chars=OUTPUT_MAX, rstrip=True))
            elif k == "view_image" and r:
                ok = r.get("ok") is True
                entry.update(ok=ok, status="" if ok else "failed", output=clip(str(r.get("error") or r.get("path"))))
            elif k in ("checkpoint", "todo") and r:
                entry.update(ok=r.get("ok") is True, status=r.get("status"), output=clip(str(r.get("summary") or "")))
            elif k in COMMAND_TOOLS and r:
                took = f"{float(r.get('duration_s') or 0):.1f}s"
                ok = r.get("exit_code") == 0 and not r.get("killed")
                entry.update(output=export.bash_output(e, max_chars=OUTPUT_MAX, rstrip=True), ok=ok,
                             status=(f"killed after {took}" if r.get("killed") else took if ok
                                     else f"exit {r.get('exit_code')} · {took}"))
            elif not r:
                entry.update(ok=False, status="stopped" if e.get("stopped") else "no result")
            out.append(entry)
    return out


def item_summary(item: Any) -> dict[str, Any]:
    """One item of the transcript for the context view: what it is, how big, and how it starts. The three APIs keep
    different shapes; this reads all of them."""
    size = len(json.dumps(item, ensure_ascii=False))
    kind, texts = "note", []
    if isinstance(item, dict):
        role, typ = item.get("role"), item.get("type")
        content = item.get("content")
        blocks = content if isinstance(content, list) else []
        types = {b.get("type") for b in blocks if isinstance(b, dict)}
        if typ == "reasoning" or types & {"thinking", "redacted_thinking"} and not types & {"text", "tool_use"}:
            kind = "reasoning"
        elif typ == "function_call" or role == "assistant" and (item.get("tool_calls") or "tool_use" in types):
            kind = "call"
        elif typ == "function_call_output" or role == "tool" or "tool_result" in types:
            kind = "result"
        elif role == "user":
            kind = "user"
        elif role == "assistant":
            kind = "assistant"
        if isinstance(content, str):
            texts.append(content)
        for b in blocks:
            if isinstance(b, dict):
                texts.append(str(b.get("text") or b.get("content") or (b.get("input") or {}).get("command") or ""))
        texts.append(str(item.get("output") or ""))
        texts += [str(part.get("text") or "") for part in item.get("summary") or [] if isinstance(part, dict)]
        if typ == "function_call":
            try:
                texts.append(str(json.loads(item.get("arguments") or "{}").get("command") or item.get("arguments")))
            except ValueError:
                texts.append(str(item.get("arguments")))
        for call in item.get("tool_calls") or []:
            texts.append(str((call.get("function") or {}).get("arguments") or ""))
    images = json.dumps(item).count('"input_image"') + json.dumps(item).count('"image"') if size < 5_000_000 else 0
    preview = " ".join(" ".join(t for t in texts if t).split())[:160]
    if kind == "user" and preview.startswith("[harness]"):
        kind = "note"
    return {"kind": kind, "chars": size, "preview": preview, "images": images}


said_item = ui.said_item


class ContextSavings:
    """Count accepted reductions from the same journal for live, external and resumed sessions."""

    def __init__(self, directory: Path) -> None:
        self.path = directory / "log" / "journal.jsonl"
        self.lock = threading.Lock()
        self.offset = 0
        self.total = Counter(compacted_tokens=0, compacted_checkpoints=0, compacted_items=0,
                             compacted_unestimated_checkpoints=0, compacted_unestimated_items=0)
        self.pending: Counter[str] = Counter()
        self.checkpoint_before: int | None = None
        self.checkpoint_rollback_valid = False
        self.baseline: tuple[int, int, int] | None = None

    def usage(self) -> dict[str, int]:
        # * An external writer can still be finishing a line. Advance only through complete records.
        with self.lock:
            try:
                with self.path.open("rb") as journal:
                    journal.seek(self.offset)
                    for line in journal:
                        if not line.endswith(b"\n"):
                            break
                        self.offset += len(line)
                        try:
                            row = json.loads(line)
                        except ValueError:
                            continue
                        if isinstance(row, dict):
                            self._record(row)
            except OSError:
                # * The journal may not exist yet, or a concurrent move may make it temporarily unavailable.
                pass
            return dict(self.total)

    @staticmethod
    def accepts(row: dict[str, Any]) -> bool:
        # * A truncated reply still accepts the input. Older records can omit the response status.
        return (row.get("kind") == "model_call" and row.get("purpose") != "compaction"
                and row.get("status") in (None, "completed", "incomplete"))

    def _record(self, row: dict[str, Any]) -> None:
        kind = row.get("kind")
        if kind in ("transcript_revert", "rewind") or self.accepts(row):
            if kind == "model_call":
                self.total.update(self.pending)
            self.pending.clear()
            self.checkpoint_before = None
            self.checkpoint_rollback_valid = False
            self.baseline = None
        elif kind in ("compaction", "transcript_edit") or (kind == "tool_result" and row.get("tool") == "checkpoint"):
            before = row.get("tokens_before")
            after = row.get("estimated_tokens_after" if kind == "compaction" else "tokens_after_est")
            if kind == "tool_result":
                items = row.get("compacted_items")
                if row.get("ok") is not True or row.get("status") != "ok" or type(items) is not int or items <= 0:
                    return
                self.pending["compacted_checkpoints"] += 1
                self.pending["compacted_items"] += items
                # * Older receipts identify the cut but carry no sizes. Adjacent requests can differ in other inputs.
                if not all(type(n) is int and n >= 0 for n in (before, after)):
                    self.pending["compacted_unestimated_checkpoints"] += 1
                    self.pending["compacted_unestimated_items"] += items
                    return
                self.checkpoint_before = before
                self.checkpoint_rollback_valid = True
                self.pending["compacted_tokens"] = max(0, before - after)
                return
            if kind == "transcript_edit" and self.checkpoint_before is not None:
                # * A branch can inherit the journal but use the compacted draft as its own rollback history.
                if row.get("edit_pending_before") is False:
                    self.checkpoint_rollback_valid = False
                after = row.get("history_tokens_after_est")
                if self.checkpoint_rollback_valid and row.get("restored_last_good") is True:
                    self.pending["compacted_tokens"] = 0
                elif row.get("history_unchanged") is not True and type(after) is int and after >= 0:
                    self.pending["compacted_tokens"] = max(0, self.checkpoint_before - after)
                return
            # * After an interrupt, edits can undo a reduction before the next accepted model request.
            # * Reuse the original scale because new messages change the text-to-token ratio between edits.
            chars, images = row.get("chars_after"), row.get("images_after")
            if self.baseline and type(chars) is int and type(images) is int and min(chars, images) >= 0:
                before, original_chars, original_images = self.baseline
                after, _, _ = estimate_from_sizes(before, (original_chars, original_images), (chars, images))
                self.pending["compacted_tokens"] = 0
            elif not self.baseline:
                chars, images = row.get("chars_before"), row.get("images_before")
                if all(type(n) is int and n >= 0 for n in (before, chars, images)) and before and chars:
                    self.baseline = before, chars, images
            if type(before) is int and type(after) is int and min(before, after) >= 0:
                self.pending["compacted_tokens"] = max(0, self.pending["compacted_tokens"] + before - after)


class Controller:
    def __init__(self, session_dir: Path, cwd: Path) -> None:
        self.dir, self.cwd = session_dir, cwd
        self.agent = Agent(session_dir)
        self.agent.keepalive_idle = True
        self.agent.keepalive.idle_current = self.keepalive_current
        self._keepalive_stamp: tuple[tuple[int, int, int], ...] | None = None
        self._warm_turn: str | None = None
        self._warm_armed = False
        self._warm_repeat: str | None = None
        self.agent.log_to_stderr = False
        self.agent.observer = self.observe
        self.agent.steerable = True                # someone types here: a message can steer a running response
        hooks.attach(self.agent, session_dir, cwd)
        # * A writer can publish a terminal job and release its lease while start loads the index.
        self.journal_size = self._journal_size()
        resumed = bool(self.agent.start())
        self.fresh = not resumed or not self.agent.items
        self.snaps = Snapshots(session_dir, Path(self.agent.cfg.get("workdir") or cwd))
        self.listeners: list[Callable[[dict[str, Any]], Any]] = []
        self.lock = threading.RLock()
        self.busy = False
        self.stopping = False
        self._interrupted_event: dict[str, Any] | None = None
        self.worker: threading.Thread | None = None
        self.queued: list[str] = []
        self.waiting: list[dict[str, Any]] = []
        self.deferred: list[tuple[str, list[tuple[str, bytes]]]] = []
        self.shell_proc: list[Any] | None = None       # the `!command` running, for Esc to stop
        self.shell_cancel: threading.Event | None = None
        self.pending: dict[str, Any] = {}       # settings chosen mid-turn take effect once it is over
        self.tail: threading.Event | None = None          # set to stop reading the running command's output
        self._snapshot_error: str | None = None
        self._last_snap: threading.Event | None = None    # latest background snapshot, awaited by undo/rewind/branch
        self._turn_tools = 0                              # tools started in this turn (0 -> files unchanged)
        self._retry_snapshot: dict[str, Any] | None = None
        self.retry: dict[str, Any] | None = None
        self.doing: dict[str, Any] | None = None          # what a working turn is at now, for Activity to show
        self._active_tools: dict[str, dict[str, Any]] = {}
        self._journal_jobs: set[str] = set()
        self.transport_notice: dict[str, Any] | None = None
        self.seq = 0
        self.buffer: deque[dict[str, Any]] = deque(maxlen=500)   # recent events for SSE Last-Event-ID replay
        self.titling = False
        self.asked_at = 0.0                               # when the person last sent a message that started a turn
        self._said, self._said_at = "", -1                # the reply being streamed, and the items before it
        # Another Freehand process (the terminal, a second server) may run a turn of this session: it holds the
        # session's lock, and what it does goes into the journal. A watcher follows it for the page.
        self.elsewhere = self.locked_elsewhere()
        self.elsewhere_since: float | None = None
        self.context_savings = ContextSavings(self.dir)
        self.closed = False
        self.mcp_names: list[str] | None = None
        self.mcp_refresh: str | None = None
        self.suggestions = Suggestions(self.dir / ".state" / "suggestion.json", self.publish_suggestion)
        try:
            marker = json.loads((self.dir / ".state" / "workbench.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            marker = {}
        self.suggestion_turn = (marker.get("turn_id") if isinstance(marker, dict)
                                and marker.get("outcome") in ("replied", "done") else None)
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
            try:
                session._atomic_write_json(self.dir / ".state" / "workbench.json",
                                           {"outcome": event.get("status"), "time": time.time(),
                                            "turn_id": self.suggestion_turn,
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

    def state(self) -> dict[str, Any]:
        """What an interface shows around the conversation: the model, the context, the cost."""
        with self.lock:
            # * SSE checks replay cursors immediately after this snapshot, possibly before the watcher runs.
            if not self.busy and not self.closed:
                self._consume_journal()
            return self._snapshot()

    def conversation(self) -> dict[str, Any]:
        return {"state": self.state(), "history": history(self.dir)}

    def _snapshot(self) -> dict[str, Any]:
        """Read the current state under the controller lock without consuming more journal records."""
        cfg, m = self.agent.cfg, self.agent.meta
        info = session.header(self.dir)
        waiting = [{k: v for k, v in e.items() if not k.startswith("_")} | {"text": _waiting_text(e)}
                   for e in self.waiting]
        queued = [e["text"] for e in waiting]
        return {"id": self.dir.name, "title": info.get("title") or "", "cwd": str(self.cwd), "busy": self.busy,
                **session.copy_path_fields(self.dir),
                "project": session.project_path(info), "stopping": self.stopping,
                "retry": self.retry, "transport_notice": self.transport_notice,
                "retry_id": None if self.busy or self.elsewhere or self.closed else self.agent.model_retry_id(),
                "elsewhere": bool(self.elsewhere and not self.busy),
                "pinned": bool(info.get("pinned")), "archived": bool(info.get("archived")),
                "model": cfg.get("model"), "reasoning_effort": cfg.get("reasoning_effort"),
                "efforts": session.model_efforts(cfg, self.pending.get("model") or cfg.get("model")),
                "compaction": cfg.get("compaction"), "progress_updates": cfg.get("progress_updates") is True,
                "next_question": cfg.get("next_question") is True, "suggestion_turn": self.suggestion_turn,
                "keepalive": self.keepalive_state(),
                "background_jobs": [_job_event(job) for job in self.agent.subagent_jobs.snapshot()
                                    if job["background"] and job["state"] != "terminal"],
                "bash_jobs": [_bash_event(job) for job in self.agent.bash_jobs.snapshot(include_external=True)],
                **self.agent.todo_state(),
                "provider": cfg.get("provider") or "openai-responses", "models_scope": ui.models_scope(cfg),
                # which saved connection it runs on: the picker keeps recent and favorite models per connection
                "connection": cfg.get("connection_id") or "current",
                "account": self.account(), "service": ui.service_text(cfg, str(m.get("auth") or "")),
                **self.usage(),
                "model_calls": m.get("model_calls", 0),
                "since": self.asked_at if self.busy else self.elsewhere_since if self.elsewhere else None,
                "steer": bool(hasattr(self.agent.provider, "steerable") and self.agent.provider.steerable(self.agent)),
                "commands": m.get("bash_calls", 0), "items": len(self.agent.items),
                "undo_off": self.snaps.disabled, "queued": queued,
                "queued_messages": waiting, "pending": dict(self.pending)}

    def usage(self) -> dict[str, Any]:
        cost = self.agent.meta.get("run_cost_usd")
        prefix = "≈$" if self.agent.meta.get("auth") == "chatgpt" else "$"
        totals = self.agent.subagent_totals()
        return {**totals, **subagent_usage.breakdown(self.agent.meta, totals),
                "subagents_text": ui.delegation_text(totals),
                "context_tokens": self.agent.meta.get("last_context_tokens") or 0,
                "context_window": self.agent.cfg.get("context_window"), "context_share": ui.context_share(self.agent),
                **self.context_savings.usage(),
                "run_cost": f"{prefix}{cost:.2f}" if cost is not None else "",
                "cost": ui.cost_text(self.agent, long=False)}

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

    def _context_stamp(self) -> tuple[tuple[int, int, int], ...] | None:
        try:
            names = ["transcript.json", "config.json", "prompt.md"]
            if self.agent.todo_enabled and (self.dir / "todos.json").is_file():
                names.append("todos.json")
            files = ((self.dir / name).stat() for name in names)
            return tuple((stat.st_ino, stat.st_mtime_ns, stat.st_size) for stat in files)
        except OSError:
            return None

    def keepalive_current(self) -> bool:
        try:
            return (not self.closed and not self.busy and not self.elsewhere and self._keepalive_stamp is not None
                    and self._keepalive_stamp == self._context_stamp()
                    and not self.agent.session_in_use_elsewhere())
        except OSError:
            return False

    def keep_warm(self, turn: str, *, action: str = "start") -> dict[str, Any]:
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

    def wait_closed(self) -> None:
        """The foreground and child observers may need the controller lock while finishing."""
        with self.lock:
            worker = self.worker
            shell = self.shell_proc[0] if self.shell_proc else None
        if shell is not None:
            inputs.stop_shell(shell)
        if self._watch_thread is not threading.current_thread():
            self._watch_thread.join()
        if worker and worker is not threading.current_thread() and worker.is_alive():
            # * A blocked provider may outlive the service grace period. Child cleanup still has to finish.
            worker.join(15)
        self.agent.drain_background_jobs(cancel=True)

    def close(self) -> None:
        self.begin_close()
        self.wait_closed()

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
            if not turn or turn != self.suggestion_turn:
                return {"turn": turn, "status": "stale", "text": ""}
            if cancel:
                self.suggestions.cancel(turn)
                return {"turn": turn, "status": "cancelled", "text": ""}
            if self.closed or self.busy or self.elsewhere or self.agent.cfg.get("next_question") is not True:
                return {"turn": turn, "status": "disabled", "text": ""}
            return self.suggestions.request(turn, self.agent.cfg, history(self.dir))

    def publish_suggestion(self, result: dict[str, Any]) -> None:
        with self.lock:
            if (not self.closed and not self.busy and result["turn"] == self.suggestion_turn
                    and self.agent.cfg.get("next_question") is True):
                self.emit({"type": "suggestion", **result})

    def account(self) -> str:
        """How this session signs its requests, in the page's words: the terminal's commands are not where a person
        in the browser signs in, and a service of its own address that needs no key is not "not signed in"."""
        text = ui.plan_text(self.agent)
        if session.credentials_problem(self.agent.cfg) is None and (text.startswith("Not signed in")
                                                                     or text.endswith(("no API key", ui.NAME_A_KEY))):
            return f"Using {self.agent.cfg.get('api_base') or 'the configured service'}"
        return (text.replace("/login, or set", "sign in under Settings, or set")
                .replace("no key: freehand login anthropic", "no key: add one under Settings"))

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

    def _journal_since(self, size: int) -> tuple[int, list[dict[str, Any]]] | None:
        if size <= self.journal_size:
            return size, []
        try:
            with (self.dir / "log" / "journal.jsonl").open("rb") as journal:
                journal.seek(self.journal_size)
                data = journal.read(size - self.journal_size)
            # * A partial final record must not delay an earlier complete rewind.
            data = data[:data.rfind(b"\n") + 1]
            if not data:
                return None
        except OSError:
            return None
        rows = []
        for line in data.splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                # * As in export.journal, a damaged record must not hide a later rewind.
                continue
            if isinstance(row, dict):
                rows.append(row)
        return self.journal_size + len(data), rows

    def _consume_journal(self, *, local: bool = False, rewound: bool = False, notify: bool = True) -> None:
        """Under the controller lock, consume only the byte range inspected for history changes."""
        size = self._journal_size()
        was = self.elsewhere
        if size == self.journal_size and not was and not rewound:
            return
        batch = self._journal_since(size)
        # * A partial row must not hold up a lease handoff. Retry it from the same offset on the next pass.
        size, rows = batch if batch is not None else (self.journal_size, [])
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
        now = self.locked_elsewhere(between_turns=True)
        if size == self.journal_size and now == was and not rewind:
            return
        metrics_changed = self.agent.keepalive.sync_ledger(rows)
        # * Usage accounting can run while idle and does not change conversation history.
        if not now and not was and rows and not rewind and all(
                row.get("kind") in ("keepalive", "model_call")
                or row.get("kind") in ("subagent_job", "bash_job") and row.get("job_id") in self._journal_jobs
                for row in rows):
            self._journal_jobs.difference_update(row.get("job_id") for row in rows if row.get("state") == "terminal")
            self.journal_size = size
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
            return
        if now and any(row.get("kind") == "user" for row in rows):
            self.agent.refresh_todo_tool()
        self.invalidate_suggestion(persist=False)
        self.agent.keepalive.invalidate()
        self.elsewhere = now
        if rewind:
            self._invalidate_replay()
        asks = [e for e in shown if e["type"] == "user" and not e.get("queued")]
        self.elsewhere_since = ((asks[-1].get("at") if asks else None) or time.time()) if now else None
        self.journal_size = size
        if notify and (not rewound or self.listeners):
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
        elif kind == "todos":
            self.emit({"type": "todos", **data})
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
            if not self._turn_tools and self._retry_snapshot is not None:
                self._retry_snapshot["commit"] = self._retry_commit(self._retry_snapshot["retry_id"])
            self._turn_tools += 1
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
                # * The summary is already bounded. Clipping the JSON string would cut it in the middle.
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
                    output, ok, status = ui.bash_parts(output)
                elif data["name"] == "view_image" and not data.get("ok"):
                    ok, status = False, "failed"
                elif data["name"] in ("checkpoint", "todo"):
                    output = data.get("summary", output)
                    ok, status = data.get("ok") is True, data.get("status")
                self.emit({"type": "tool_end", "name": data["name"], "output": clip(output), "ok": ok,
                           "status": status, "call_id": data.get("call_id")})
        elif kind == "compaction_start":
            self.emit({"type": kind})
        elif kind in ("compaction", "compaction_failed"):
            self.emit({"type": "compaction", "note": ui.compaction_note(data), "state": self.state()})
        elif kind == "transcript_edit":
            self.emit({**edit_event(data, data.get("when") == "between turns"), "state": self.state()})
        elif kind == "delivered":
            text = str(data.get("text", ""))
            with self.lock:
                entry = self.forget_waiting(text, "steer")
                pictures = [export.store_image(self.dir, base64.b64decode(p["image_url"].split(",", 1)[1])).name
                            for p in data.get("images", [])]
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
    def send(self, text: str, images: list[tuple[str, bytes]] | None = None, mode: str = "steer",
             display: str | None = None, source: str | None = None) -> str:
        """Start a turn, steer the running one, or defer a separate turn until it finishes.
        Returns "started" or "queued". Raises ControlError when there is nothing to sign a request with."""
        if mode not in ("steer", "queue"):
            raise ControlError("Message mode must be steer or queue.")
        text = text.strip()
        if not text and not images:
            raise ControlError("The message is empty.")
        text = text or "(see the image)"
        origin = message_origin(display, source)
        with self.lock:
            if self.closed:
                raise ControlError("This conversation is closed.")
            self.agent.keepalive.invalidate()
            if self.busy:
                parts = [image_part(data) for _, data in images or []]
                # * A busy worker can still be waiting for the lease. Only delivered images belong on disk.
                attachments = [{"name": name, "picture": f"{uuid.uuid4().int:04d}{export.image_suffix(data)}"}
                               for name, data in images or []]
                previews = {item["picture"]: data for item, (_, data) in zip(attachments, images or [])}
                self.queued.append(text)
                self.waiting.append({"id": uuid.uuid4().hex, "text": text, "mode": mode, "images": attachments,
                                     "_origin": origin, "_previews": previews})
                if mode == "queue":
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
                    # * Both the credential check and the optimistic message need the current owner's route.
                    self._consume_journal()
                    if problem := session.credentials_problem(self.agent.cfg):
                        raise ControlError(problem)
            except (SessionBusy, OSError, ValueError) as exc:
                raise ControlError(str(exc)) from None
            self._begin_work()
            self.agent.meta["run_cost_usd"] = 0.0
        self.emit({"type": "user", "text": _display_text(text, origin), "images": len(images or []),
                   "n": len(self.asked())})
        self.observe("usage", {})
        if self._warm_turn:
            self.observe("keepalive", {})
        with self.lock:
            if self.closed:
                self.busy = False
                raise ControlError("This conversation is closed.")
            self.worker = threading.Thread(target=self.work, args=(text, images or [], origin),
                                           name="freehand-turn", daemon=True)
            self.worker.start()
        return "started"

    def _begin_work(self) -> None:
        self.invalidate_suggestion(persist=False)
        self.agent.reset_cancel()
        self.stopping = False
        can_arm = (self.agent.keepalive_policy() and self.agent.provider.name != providers.COPILOT
                   and not plan_signs(self.agent.cfg))
        self.busy = True
        self._warm_turn = uuid.uuid4().hex if can_arm else None
        self._warm_armed = bool(self._warm_turn and self._warm_repeat)
        self.asked_at = time.time()

    def retry_model(self, retry_id: str) -> str:
        """Acknowledge only after the worker owns the validated session, without an optimistic user event."""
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
                except Exception as exc:
                    accepted.set_exception(exc)
                    return
                accepted.set_result("started")
                self.work(None, [], retry_lease=lease.pop_all())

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

    def name(self) -> None:
        """The session's name, from its first exchange, when the person has not given it one."""
        title = session.auto_title(self.dir)
        if title:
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
            stopped.update(not_sent=dropped, give_back=typed, returned_images=images)
        else:
            self.emit({"type": "returned", "texts": typed, "images": images})

    def work(self, text: str | None, images: list[tuple[str, bytes]], origin: dict[str, str] | None = None,
             *, retry_lease: contextlib.ExitStack | None = None) -> None:
        completed = False
        follow_up = False
        try:
            message: str | None = text
            while retry_lease is not None or (message and not self.closed):
                completed = False
                if retry_lease is not None:
                    # * Release the first lease before processing any separate queued turn.
                    with retry_lease:
                        self.emit({"type": "retry_started", "state": self.state()})
                        completed = self._turn_locked(None, [], "", True, None, None)
                    retry_lease = None
                else:
                    assert message is not None
                    completed = self.turn(message, images, follow_up=follow_up, **(origin or {}))
                follow_up = True
                if not completed:
                    break
                with self.lock:
                    if self.closed:
                        break
                    leftovers = self.agent.take_pending(limit=1)
                    message, parts = leftovers[0] if leftovers else (None, [])
                    mode = "steer"
                    images = [("image", base64.b64decode(p["image_url"].split(",", 1)[1])) for p in parts]
                    if message is None and self.deferred:
                        message, images = self.deferred.pop(0)
                        mode = "queue"
                        parts = [image_part(data) for _, data in images]
                        parts = [p for p in parts if p]
                    if message:
                        entry = self.forget_waiting(message, mode)
                        origin = entry.get("_origin") if entry else None
                        self.emit({"type": "user", "text": _display_text(message, origin), "images": len(images),
                                   "queue_id": entry.get("id") if entry else None,
                                   "pics": [p["image_url"] for p in parts], "n": len(self.asked())})
                    else:
                        break
        finally:
            if self.tail:
                self.tail.set()
            with self.lock:
                self.mine()
                stopped_early = self.stopping
                self.busy = False
                self.stopping = False
                self._return_waiting()
                self.queued.clear()
                self.waiting.clear()
                self.deferred.clear()
                problem = self.apply_pending()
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

    def apply_pending(self) -> str | None:
        """The model or effort chosen while the turn ran, set now that it is over (what could not be, said)."""
        pending, self.pending = self.pending, {}
        for key, value in sorted(pending.items(), key=lambda kv: kv[0] != "model"):    # the effort is the model's
            if key == "reasoning_effort":
                value = session.fit_effort(value, session.model_efforts(self.agent.cfg))
            try:
                self.configure(key, value)
            except ControlError as exc:
                return str(exc)
        return None

    def turn(self, text: str, images: list[tuple[str, bytes]], *, follow_up: bool = False,
             display: str | None = None, source: str | None = None) -> bool:
        asked = display if display is not None else export.without_skills(text)
        try:
            with self.agent.submission():
                return self._turn_locked(text, images, asked, follow_up, display, source)
        except (SessionBusy, SessionConfigError) as exc:
            # * The optimistic send can lose to another process before the worker takes the lease.
            self.elsewhere = isinstance(exc, SessionBusy)
            self.emit({"type": "turn_end", "status": "error", "not_sent": [asked], "give_back": [asked],
                       "summary": f"{exc}. Your message was not sent."})
            return False

    def _turn_locked(self, text: str | None, images: list[tuple[str, bytes]], asked: str, follow_up: bool,
                     display: str | None, source: str | None) -> bool:
        with self.lock:
            self._consume_journal(local=True)
            if text is not None and (problem := session.credentials_problem(self.agent.cfg)):
                raise SessionConfigError(problem)
            self.fresh = self.fresh and not self.agent.items
            self.invalidate_suggestion()
        at, sent = len(self.agent.items), time.time()
        snap: dict[str, Any] = {}
        self._turn_tools = 0

        def record(commit: str | None) -> None:
            snap["commit"] = commit
            with self.lock:
                try:
                    self.save_messages(self.messages()
                                       + [{"items": at, "commit": commit, "text": asked[:4000], "time": sent}])
                except (OSError, ValueError) as exc:
                    self._snapshot_error = f"Could not save the message checkpoint: {exc}"
                else:
                    self._snapshot_error = None

        parts = []
        for _, data in images:
            export.store_image(self.dir, data)
            parts.append(image_part(data))
        if text is None:
            snap["retry_id"] = self.agent.meta["model_retry"]["id"]
            self._retry_snapshot = snap
            ready = threading.Event()
            ready.set()
        elif self.fresh:
            trusted = self.agent.cfg.get("project_instructions", True) is not False
            text = session.context_block(self.cwd, project=trusted, command_shell=self.agent.command_shell,
                                         mcp_names=self.mcp_names, model=self.agent.cfg.get("model")) + text
            self.fresh = False
        elif self.mcp_refresh is not None:
            text = self.mcp_refresh + "\n\n" + text
        if text is not None:
            self.mcp_refresh = None
            ready = self.snaps.checkpoint_async((asked.splitlines() or [""])[0][:80], record, agent=self.agent)
            self._last_snap = self.agent.tools_gate = ready
        t0 = time.time()
        kept: dict[str, Any] | None = None

        def stopped() -> None:
            # Run by submit() while it still holds the session lock: saved after that, this could replace the turn
            # another window had started meanwhile.
            # The part of a reply on screen when it was stopped stays in the conversation, for the model too: what
            # the person read and answers is what the model goes on from. A call that had ended put its own there.
            nonlocal kept
            cut = self._said.strip() if len(self.agent.items) == self._said_at else ""
            kept = said_item(self.agent.provider.name, cut) if cut else None
            if kept:
                self.agent.journal("assistant", text=cut)
            self.agent.interrupted()
            if kept:
                self.agent.items.append(kept)
                self.agent.save_transcript()
                self.agent.save_meta()

        try:
            status, summary = self.agent.submit(text, [p for p in parts if p], clear_cancel=False, on_cancel=stopped,
                                                follow_up=follow_up, **message_origin(display, source))
        except (Cancelled, KeyboardInterrupt):
            self._said = ""
            # Never block stop on an unfinished initial snapshot, and skip diffing when no tool ran in this turn.
            if ready.is_set() and self._turn_tools > 0:
                self.report_changes(snap.get("commit"))
            self._interrupted_event = {"type": "turn_end", "status": "interrupted", "summary": "", "kept": bool(kept)}
            return False
        except Exception as exc:  # noqa: BLE001
            ready.wait()
            self.report_changes(snap.get("commit"))
            self.emit({"type": "turn_end", "status": "error", "summary": repr(exc)})
            return False
        finally:
            self.agent.tools_gate = None
            self._retry_snapshot = None
        ready.wait()
        self.report_changes(snap.get("commit"))
        elapsed_s = round(time.time() - t0, 1)
        retry = self.agent.meta.get("model_retry")
        if retry:
            self._bind_retry_snapshot(snap, retry["id"])
        self.emit({"type": "turn_end", "status": status, "summary": summary if status != "replied" else "",
                   "elapsed_s": elapsed_s, **({"retry_id": retry["id"]} if retry else {})})
        if text is not None:
            hooks.run_event("post_turn", {"session": self.dir.name, "cwd": str(self.cwd), "status": status,
                                          "elapsed_s": elapsed_s}, cwd=self.cwd, blocking=False)
        if not self.closed and status in ("replied", "done") and not self.titling and session.auto_titles():
            self.titling = True                           # one try per session opened: a failed one is not repeated
            threading.Thread(target=self.name, name="freehand-title", daemon=True).start()
        return status in ("replied", "done")

    def _bind_retry_snapshot(self, snap: dict[str, Any], retry_id: str) -> None:
        """Bind the receipt to the original message under its lease, including repeated tool-free failures."""
        try:
            records = self.messages()
            if not records or not records[-1].get("commit"):
                return
            if snap.get("retry_id"):
                if records[-1].get("retry_id") != snap["retry_id"]:
                    return
            elif records[-1]["commit"] != snap.get("commit"):
                return
            records[-1]["retry_id"] = retry_id
            self.save_messages(records)
        except (OSError, ValueError) as exc:
            self.agent.log(f"Could not bind the retry to its message checkpoint: {exc}")

    def _retry_commit(self, retry_id: str) -> str | None:
        """Bind every continuation to the original message, even when the last tool interval starts later."""
        if self.snaps.disabled:
            return None
        try:
            records = self.messages()
            if not records or records[-1].get("retry_id") != retry_id or not records[-1].get("commit"):
                raise SnapshotError("The retry has no matching message checkpoint.")
            return self.snaps.resume(records[-1]["commit"])
        except (OSError, ValueError, SnapshotError) as exc:
            self.snaps.disabled = f"Undo is off until the next checkpoint succeeds: {exc}"
            self.agent.log(f"Could not verify the retry checkpoint: {exc}")
            return None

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
        """messages.json, as the terminal interface keeps it: what a rewind and an undo go back to."""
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
                inputs.stop_shell(shell)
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
        message unless *share* is off. The words the model reads are the terminal interface's."""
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
            self.invalidate_suggestion()
            self.shell_proc, self.shell_cancel = box, cancel

        def started(proc: Any) -> None:
            with self.lock:
                box.append(proc)
            if cancel.is_set():
                inputs.stop_shell(proc)

        try:
            self.emit({"type": "shell_start", "command": command})
            with self.agent.subagent_activity(self.cwd):
                limit = int(self.agent.cfg.get("tool_output_max_chars") or 40000)
                rc, output = inputs.run_shell(command, self.cwd, limit, started=started)
        finally:
            with self.lock:
                self.shell_proc = self.shell_cancel = None
        if cancel.is_set() or (box and box[0].returncode is not None and box[0].returncode < 0):
            output += "\n[stopped]"
        if share:
            shared = f"I ran this command myself:\n$ {command}\n{output.rstrip()}\n[exit {rc}]"
            with self.lock:
                if self.closed:
                    share = False
                elif self.busy:
                    self.agent.queue_message(shared)
                else:
                    self._consume_journal()
                    try:
                        self.agent.add_user_context(shared)
                    except (SessionBusy, SessionConfigError) as exc:
                        output += f"\n[output was not shared: {exc}]"
                        share, self.elsewhere = False, isinstance(exc, SessionBusy)
                    else:
                        self.mine()
        event = {"type": "shell", "command": command, "rc": rc, "output": clip(output.rstrip("\n")), "shared": share}
        self.emit(event)
        return event

    def changes(self, commit: str | None = None, to: str | None = None) -> dict[str, Any]:
        """A diff of the working directory: between two checkpoints of a turn, or (with neither) since the person's
        last message, which is what undo() would put back."""
        self._wait_snapshot()
        if self.snaps.disabled:
            return {"off": self.snaps.disabled, "files": [], "patch": "", "label": ""}
        label = ""
        if commit is None:
            entries = self.snaps.entries()
            if not entries:
                return {"files": [], "patch": "", "label": ""}
            commit, label = entries[-1]["commit"], entries[-1]["label"]
        try:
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
                    last, done = self.snaps.undo(require_end=True) or (last, [])
                else:
                    done = self.snaps.restore_paths(last["commit"], paths)
            except SnapshotError as exc:
                raise ControlError(f"The files could not be restored: {exc}") from None
            if done:
                files = ", ".join(p for _, p in done[:20]) + (f" and {len(done) - 20} more" if len(done) > 20 else "")
                self.agent.notes.append(f"[harness] the user undid the file changes made since their message "
                                        f"“{last['label']}”; these files are back to their earlier state: {files}.")
            return {"label": last["label"], "files": [{"status": s, "path": p} for s, p in done]}

    def cut_point(self, record: dict[str, Any] | None, text: str, nth: int) -> int | None:
        """Where the transcript goes back to: before the message's item. None when a context edit took it out."""
        return ui.rewind_cut_point(self.agent.items, record, text, nth)

    def rewind_preview(self, n: int) -> dict[str, Any]:
        self.idle()
        shown, records = self.asked(), self.messages()
        if not 0 <= n < len(shown):
            raise ControlError("There is no such message to go back to.")
        at = n - (len(shown) - len(records))
        record = records[at] if 0 <= at < len(records) else None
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
        restores them). The notes to the model are the terminal interface's."""
        self.idle()
        self.invalidate_suggestion(persist=False)
        self.agent.keepalive.invalidate()
        with self._history_lock():
            try:
                session.check_rewind(self.agent)
            except (OSError, ValueError) as exc:
                raise ControlError(str(exc)) from None
            self.invalidate_suggestion(persist=True)
            return self._rewind_locked(n, what, force)

    def _rewind_locked(self, n: int, what: str, force: bool) -> dict[str, Any]:
        shown = self.asked()
        if not 0 <= n < len(shown) or what not in ("conversation", "code", "both"):
            raise ControlError("There is no such message to go back to.")
        records = self.messages()
        offset = len(shown) - len(records)                 # records line up with the newest messages
        record = records[n - offset] if 0 <= n - offset < len(records) else None
        text = shown[n]["text"]
        cut = self.cut_point(record, *ui.rewind_match(shown, n))
        code, talk = what in ("code", "both"), what in ("conversation", "both")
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
        more = f" and {len(changes) - 20} more" if len(changes) > 20 else ""
        listing = ", ".join(p for _, p in changes[:20]) + more
        overwritten: list[str] = []
        if code and record and changes:
            try:
                changes = self.snaps.restore_to(record["commit"], require_end=True, force=force)
                overwritten = self.snaps.overwritten[1] if self.snaps.overwritten else []
                more = f" and {len(changes) - 20} more" if len(changes) > 20 else ""
                listing = ", ".join(p for _, p in changes[:20]) + more
            except SnapshotError as exc:
                raise ControlError(f"The files could not be restored: {exc}") from None
        if talk and cut is not None:
            with self.lock:
                self.idle()
                try:
                    session.rewind_conversation(self.agent, cut, n, acquire_lock=False)
                except (OSError, ValueError) as exc:
                    raise ControlError(f"The conversation could not be rewound: {exc}") from None
                self.mine(rewound=True)
            self.save_messages(records[:max(n - offset, 0)])
            self.fresh = self.fresh or cut == 0
            if not code and changes:
                self.agent.notes.append("[harness] the user rewound the conversation to before one of their messages; "
                                        f"the files kept the changes made after it: {listing}.")
        elif code and changes:
            with self.lock:
                if state := session.save_rewind_meta(self.agent, conversation=False):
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
        with self._history_lock():
            self.invalidate_suggestion()
            return self._put_back_locked()

    def _put_back_locked(self) -> dict[str, Any]:
        if not self.snaps.overwritten:
            raise ControlError("There are no overwritten changes to put back.")
        before, paths = self.snaps.overwritten
        try:
            done = self.snaps.restore_paths(before, paths)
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
        records = self.messages()
        offset = len(shown) - len(records)                 # records line up with the newest messages
        items, kept = list(self.agent.items), records[:max(n + 1 - offset, 0)]
        if n + 1 < len(shown):                             # a reply before the last: cut before the next message
            nxt = n + 1
            record = records[nxt - offset] if 0 <= nxt - offset < len(records) else None
            cut = self.cut_point(record, *ui.rewind_match(shown, nxt))
            if cut is None:
                raise ControlError("A context edit took the next message out of the transcript, so the conversation "
                                   "cannot be cut after this reply.")
            items = items[:cut]
        d = session.create(self.cwd, interactive=True, project=session.project_path(session.info(self.dir)) is not None)
        for name in ("config.json", "prompt.md", "snapshots.json", "todos.json"):
            if (self.dir / name).exists():
                shutil.copy2(self.dir / name, d / name)
        for name in ("images", "snapshots.git"):
            if (self.dir / name).is_dir():
                shutil.copytree(self.dir / name, d / name)
        session.copy_journal(self.dir, d)
        if n + 1 < len(shown):                             # what came after, taken back as a rewind takes it back
            with open(d / "log" / "journal.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps({"ts": round(time.time(), 3), "turn": self.agent.meta.get("turn", 0),
                                    "kind": "rewind", "users": n + 1}) + "\n")
        session._atomic_write_json(d / "messages.json", kept)
        (d / ".state").mkdir(exist_ok=True)
        meta = {**self.agent.meta, "status": "idle", "finish_summary": None}
        session.history_boundary(meta, items, self.agent.provider.name)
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
        from freehand.server import ApiError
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

    def configure(self, key: str, value: Any) -> None:
        """The model or the reasoning effort of this session (and, like /model, of new ones). Chosen while the model
        works, it is set when the turn is over: a turn does not change model halfway."""
        if key == "reasoning_effort":
            model = self.pending.get("model") or self.agent.cfg.get("model")
            offered = session.model_efforts(self.agent.cfg, model)
            if value not in offered:
                raise ControlError(f"{model} takes the effort {ui.efforts_text(offered)}." if offered
                                   else f"The reasoning effort of {model} cannot be set.")
        if key in ("progress_updates", "next_question"):
            if type(value) is not bool:
                raise ControlError(f"{key} must be true or false.")
        elif key == "compaction":
            from freehand.runtime.compaction import validate
            try:
                value = validate(value)
            except ValueError as exc:
                raise ControlError(str(exc)) from None
        elif key not in ("model", "reasoning_effort") or not isinstance(value, str) or not value:
            raise ControlError(f"{key} cannot be set here.")
        with self.lock:
            if key in ("model", "reasoning_effort", "compaction", "progress_updates"):
                self.agent.keepalive.invalidate()
            if self.busy:
                self.pending[key] = value
                return
            try:
                with self.agent.configuring():
                    self._consume_journal()
                    self._configure_idle(key, value)
            except (SessionBusy, OSError, ValueError) as exc:
                raise ControlError(str(exc)) from None

    def _configure_idle(self, key: str, value: Any) -> None:
        self.suggestions.cancel()
        changes: dict[str, Any] = {key: value}
        if key == "model":
            gw = self.agent.cfg.get("gateway")
            route = session.gateway_route(value, gw) if gw else None
            if route and route["provider"] != self.agent.provider.name:
                try:                                 # e.g. GPT -> Claude through one gateway: another transcript format
                    self.agent._switch_api_locked(value, **route)
                except ValueError as exc:
                    raise ControlError(str(exc)) from None
                changes.update(route)
            changes.update(session.model_changes(self.agent.cfg, value))
        cfg = json.loads((self.dir / "config.json").read_text(encoding="utf-8"))
        cfg.update(changes)
        session._atomic_write_json(self.dir / "config.json", cfg)
        self.agent.cfg.update(changes)
        if key == "progress_updates":
            self.agent.load_prompt()
        self.mine()                                  # a switch of API is journaled
        if key in ("model", "reasoning_effort"):
            session.save_session_setting(self.agent.cfg, key, value)
        else:
            session.save_setting(key, value)
