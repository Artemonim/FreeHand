"""Event shapes for the web history, live listeners and session state.

Pure presentation and journal-history helpers over runtime event dicts. The controller owns live state and calls
these helpers for serialization; this module does not import `freehand.control`, `freehand.server` or
`freehand.workbench`.
"""
from __future__ import annotations

import json
import threading
from collections import Counter
from pathlib import Path
from typing import Any

from freehand import export, textutil
from freehand.runtime import filetools
from freehand.runtime.agent import COMMAND_TOOLS, estimate_from_sizes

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
        return {"type": "context_edit", "viewed": True, "note": textutil.viewed_note(data["viewed"])}
    before, after = data.get("tokens_before"), data.get("tokens_after_est")
    return {"type": "context_edit", "you": you, "note": textutil.edit_note(data),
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
            out.append({"type": "compaction", "note": textutil.compaction_note(e)})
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
        elif k in (*COMMAND_TOOLS, "apply_patch", "view_image", "checkpoint", "todo", "session_history"):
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
            elif k in ("checkpoint", "todo", "session_history") and r:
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
                if row.get("ok") is not True or row.get("status") != "ok" or type(items) is not int or items < 0:
                    return
                # * Older in-place cuts have no sizes. A refresh or a memory block alone proves no reduction.
                estimated = all(type(n) is int and n >= 0 for n in (before, after))
                legacy_cut = ("tokens_before" not in row and "tokens_after_est" not in row and any(
                    type(row.get(key)) is int and row[key] > 0
                    for key in ("updated_images", "folded_users", "dropped_skills")))
                if not items and not legacy_cut and (not estimated or before <= after):
                    return
                self.pending["compacted_checkpoints"] += 1
                self.pending["compacted_items"] += items
                self.checkpoint_rollback_valid = True
                # * Older receipts identify the cut but carry no sizes. Adjacent requests can differ in other inputs.
                if not estimated:
                    self.pending["compacted_unestimated_checkpoints"] += 1
                    self.pending["compacted_unestimated_items"] += items
                    return
                self.checkpoint_before = before
                self.pending["compacted_tokens"] = max(0, before - after)
                return
            if kind == "transcript_edit" and self.pending["compacted_checkpoints"]:
                # * A branch can inherit the journal but use the compacted draft as its own rollback history.
                if row.get("edit_pending_before") is False:
                    self.checkpoint_rollback_valid = False
                after = row.get("history_tokens_after_est")
                if self.checkpoint_rollback_valid and row.get("restored_last_good") is True:
                    self.pending.clear()
                    self.checkpoint_before = None
                    self.checkpoint_rollback_valid = False
                    self.baseline = None
                elif (self.checkpoint_before is not None and row.get("history_unchanged") is not True
                      and type(after) is int and after >= 0):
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
