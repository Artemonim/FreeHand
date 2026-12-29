"""A session's history from its journal, for the resume replay and the HTML export.

The journal records everything that happened, including what the model later cut from its own context.
New image files are bound to journal events. Only legacy entries depend on the original file ordering.
"""
from __future__ import annotations

import base64
import html
import json
import re
import time
from itertools import islice
from pathlib import Path
from typing import Any, BinaryIO, Callable, Iterator

from freehand import __version__, session, usercommands
from freehand.runtime import attachments, filetools, imagetool, legacy, session_history, subagent_usage
from freehand.runtime.agent import COMMAND_TOOLS, cost_at_api_prices, image_mime
from freehand.stats import keepalive_usage
from freehand.textutil import compaction_note, edit_note, root_cost_text, usd_text, viewed_note

MAX_OUTPUT_LINES = 400
_JOB_GROUPS = ("running", "completed", "cancelled")


def recorded_journal(d: Path) -> Iterator[dict[str, Any]]:
    try:
        # * Unicode line separators inside JSON strings (including diffs) are part of the record.
        with (d / "log" / "journal.jsonl").open("rb") as stream:
            for raw in stream:
                try:
                    event = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(event, dict):
                    yield event
    except FileNotFoundError:
        pass


def journal(d: Path) -> Iterator[dict[str, Any]]:
    events = recorded_journal(d)
    first = next(events, None)
    if first is not None:
        yield first
        yield from events
    elif (d / "transcript.json").is_file() and legacy.source(d):
        items, _ = legacy.view_items(d)
        yield from legacy.journal(items)


def _args(raw: str, known: dict[str, Any] | Callable[[], dict[str, Any]] | None = None) -> dict[str, Any]:
    """A tool call's arguments from the journal. Before 0.1 the journal kept only the first 3000 characters of their
    JSON (with non-ASCII escaped, so a few hundred characters of Chinese); such a call is found whole in transcript.json
    when it is still there (`known`), otherwise its first string value is read as far as it goes ("_partial")."""
    try:
        args = json.loads(raw or "{}")
        return args if isinstance(args, dict) else {}
    except ValueError:
        pass
    if callable(known):
        known = known()
    if known and raw in known:
        return known[raw]
    m = re.match(r'\{"(\w+)": "', raw)
    if m:
        body = raw[m.end():]
        for cut in range(0, 8):                       # back off past a half-written escape at the cut
            try:
                return {m.group(1): json.loads('"' + body[:len(body) - cut] + '"'), "_partial": True}
            except ValueError:
                continue
    return {"_truncated": raw}


def without_skills(text: str) -> str:
    """Skip only leading instruction blocks, leaving examples in the person's message intact."""
    return text[usercommands.skill_request_start(text):]


def join_messages(messages: list[str]) -> str:
    """Group skill instructions before the queued requests so replay can preserve arbitrary pasted text."""
    prefixes, requests = [], []
    for message in messages:
        request = without_skills(message)
        prefixes.append(message.removesuffix(request))
        requests.append(request)
    return "".join(prefixes) + "\n\n".join(requests)


def user_text(text: str) -> str:
    """A message as the person wrote it: without the project context Freehand put before the first one (only there;
    a "</context>" inside a pasted text stays)."""
    if text.startswith("<context>"):
        # * The generated context ends after its last section. Older transcripts can have inline context.
        end = re.search(r"\n</[a-z_]+>\n</context>\n\n", text) if text.startswith("<context>\n") else None
        text = text[end.end():] if end else text.partition("</context>")[2]
    return without_skills(text.strip())


OLD_TEXT_CUT = 4000                                    # before 0.1 the journal kept this many characters of a reply


def _known_calls(d: Path) -> dict[str, Any]:
    """Tool calls and replies still in transcript.json, keyed the way the old journal cut them, to restore them."""
    out: dict[str, Any] = {}
    for it in session._transcript_items(d):
        if it.get("role") == "assistant" and isinstance(it.get("content"), list):
            text = "".join(str(c.get("text") or "") for c in it["content"] if isinstance(c, dict))
            if len(text) > OLD_TEXT_CUT:
                out["text:" + text[:OLD_TEXT_CUT]] = text
        if isinstance(it.get("arguments"), str):
            try:
                args = json.loads(it["arguments"])
            except ValueError:
                continue
            if isinstance(args, dict):
                out[json.dumps(args)[:3000]] = args
    return out


def _bind_command(ev: dict[str, Any], result: dict[str, Any] | None,
                  commands: dict[tuple[int, str], dict[str, Any]]) -> None:
    """Pair a launch with its worker within a journal segment, including a handoff without a receipt."""
    if (ev.get("kind") == "tool_call" and ev.get("tool") in COMMAND_TOOLS
            and isinstance(ev.get("call_id"), str) and type(ev.get("turn")) is int):
        ev.pop("bash_job", None)
        if result and result.get("background") and isinstance(result.get("job_id"), str):
            ev["bash_job"] = dict(result, state="running", revision=0)
        commands[ev["turn"], ev["call_id"]] = ev
    elif ev.get("kind") == "bash_job":
        turn, call = ev.get("parent_turn"), ev.get("parent_call_id")
        if (type(turn) is int and isinstance(call, str) and (turn, call) in commands
                and isinstance(ev.get("job_id"), str) and type(ev.get("revision")) is int):
            parent = commands[turn, call]
            previous = parent.get("bash_job", {})
            if (previous.get("job_id", ev["job_id"]) == ev["job_id"]
                    and ev["revision"] > previous.get("revision", -1)):
                if "tail" not in ev and "tail" in previous:
                    ev["tail"] = previous["tail"]
                parent["bash_job"] = ev


def _image_count(event: dict[str, Any]) -> int:
    try:
        return max(0, int(event.get("images") or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def _bind_pictures(users: list[dict[str, Any]], files: list[Path]) -> None:
    stored = iter(files)
    for user in users:
        user["pictures"] = [p.name for p in islice(stored, min(_image_count(user), len(files)))]


def paired_journal(d: Path, *, pictures: bool = False
                   ) -> Iterator[tuple[dict[str, Any], dict[str, Any] | None]]:
    """Keep child updates on their launching call, even across replies, other turns and reused call IDs."""
    pairs = []
    parents = {}
    commands = {}
    inherited = 0
    image_users = []
    files = None
    for ev, result in _paired_tools(d):
        if ev.get("kind") in ("legacy_images", "image_storage"):
            last = ev.get("last")
            if pictures and type(last) is int and last >= 0:
                inherited_files, uploads = [], []
                for path in stored_images(d) if files is None else files:
                    if path.stem.isdecimal() and int(path.stem) > last:
                        uploads.append(path)
                    else:
                        inherited_files.append(path)
                _bind_pictures(image_users, inherited_files)
                image_users.clear()
                # * After the storage boundary every file is either explicitly bound or an incomplete write.
                files = uploads if ev["kind"] == "legacy_images" else []
            continue
        # * Keep slots even for messages removed by rewind. The file boundary follows the legacy messages.
        if pictures and ev.get("kind") == "user":
            ev["pictures"] = []
            if "attachments" in ev:
                ev["pictures"] = attachments.picture_names(d, ev)
            elif _image_count(ev) > 0:
                image_users.append(ev)
        if ev.get("kind") == "fork":
            # * The source owns any unfinished workers. A copy cannot receive their future updates.
            for parent in parents.values():
                for job in parent.get("jobs", {}).values():
                    if job.get("state") != "terminal":
                        job.update(state="terminal", status="detached", result={"status": "detached"})
            parents.clear()
            for parent in commands.values():
                command = parent.get("bash_job")
                if command and command.get("state") != "terminal":
                    command.update(state="terminal", status="detached")
            commands.clear()
            inherited = len(pairs)
            continue
        if ev.get("kind") == "rewind":
            keep = max(0, int(ev.get("users") or 0))
            starts = [i for i, (row, _) in enumerate(pairs) if row.get("kind") == "user"
                      and not row.get("queued") and not row.get("context_only")]
            if keep < len(starts):
                del pairs[starts[keep]:]
                inherited = min(inherited, len(pairs))
            commands.clear()
            parents.clear()
            continue
        _bind_command(ev, result, commands)
        if ev.get("kind") == "bash_job":
            continue
        if ev.get("kind") == "subagent_job":
            key = (ev.get("parent_turn"), ev.get("parent_call_id"))
            if not (ev.get("background") or ev.get("batch_id")):
                if (ev.get("state") == "terminal" and ev.get("status") == "interrupted"
                        and type(key[0]) is int and isinstance(key[1], str) and key in parents):
                    parents[key]["interrupted_result"] = ev.get("result")
                continue
            job_id, revision = ev.get("job_id"), ev.get("revision")
            if not (isinstance(job_id, str) and type(revision) is int and type(ev.get("index")) is int
                    and type(key[0]) is int and isinstance(key[1], str) and key in parents):
                continue
            jobs = parents[key].setdefault("jobs", {})
            if revision > jobs.get(job_id, {}).get("revision", -1):
                jobs[job_id] = ev
            continue
        if (ev.get("kind") == "tool_call" and ev.get("tool") == "subagent"
                and isinstance(ev.get("call_id"), str) and type(ev.get("turn")) is int):
            ev.pop("jobs", None)
            parents[ev.get("turn"), ev["call_id"]] = ev
        pairs.append((ev, result))
    if image_users:
        _bind_pictures(image_users, stored_images(d) if files is None else files)
    for i, (ev, result) in enumerate(pairs):
        if ev.get("kind") == "tool_call" and ev.get("tool") == "subagent":
            interrupted = ev.pop("interrupted_result", None)
            if result is None and isinstance(interrupted, dict):
                result = {"kind": "tool_result", "tool": "subagent", "result": interrupted}
                ev["active"] = False
        if ev.get("kind") == "tool_call" and (ev.get("bash_job") or ev.get("tool") == "bash_jobs"):
            ev["inherited"] = i < inherited
        if ev.get("kind") == "tool_call" and isinstance(ev.get("jobs"), dict):
            ev["jobs"] = sorted(ev["jobs"].values(), key=lambda job: job["index"])
        yield ev, result


def _paired_tools(d: Path) -> Iterator[tuple[dict[str, Any], dict[str, Any] | None]]:
    """Attach results at the call's journal position, including when a later call finishes first."""
    batch: list[tuple[dict[str, Any], dict[str, Any] | None]] = []
    pending: dict[tuple[Any, Any], int] = {}
    legacy = None

    def flush(*, stopped: bool = False, active: bool = False) -> Iterator[tuple[dict, dict | None]]:
        for i in pending.values():
            batch[i][0].update(stopped=stopped, active=active)
        if legacy is not None:
            batch[legacy][0].update(stopped=stopped, active=active)
        yield from batch
        batch.clear()
        pending.clear()

    for ev in journal(d):
        if session_history.is_bash_jobs_error(ev):
            ev = dict(ev, kind="tool_result")
        kind = ev.get("kind")
        call_id = ev.get("call_id")
        key = (ev.get("turn"), call_id) if isinstance(call_id, str) and call_id else None
        boundary = kind in ("user", "interrupt", "assistant", "rewind", "fork", "model_call", "transcript_edit",
                            "turn_end")
        if boundary and not (kind == "user" and ev.get("queued") and pending):
            yield from flush(stopped=kind == "interrupt")
            legacy = None
        if kind == "tool_call":
            legacy = None
            if key is not None:
                if key in pending:
                    yield from flush()
                pending[key] = len(batch)
            else:
                legacy = len(batch)
            batch.append((ev, None))
        elif kind == "tool_result" or (kind == "tool_error"
                                       and ev.get("tool") not in ("subagent", "subagent_jobs", "bash_jobs")):
            i = pending.get(key) if key is not None else legacy
            if i is not None and batch[i][0].get("tool") == ev.get("tool"):
                if (kind == "tool_result"
                        or ev.get("tool") in (*filetools.NAMES, "view_image", "checkpoint", "todo", "session_history")):
                    call, _ = batch[i]
                    batch[i] = (call, dict(ev, ok=False) if kind == "tool_error" and ev["tool"] == "view_image" else ev)
                if key is not None:
                    pending.pop(key)
                else:
                    legacy = None
            else:
                batch.append((ev, None))
        else:
            batch.append((ev, None))
        if not pending and legacy is None:
            yield from flush()
    yield from flush(active=True)


def timeline(d: Path, *, for_rewind: bool = False) -> Iterator[dict[str, Any]]:
    """Entries: user, shared, assistant, reasoning, bash, apply_patch, view_image, checkpoint, subagent, write_file,
    edit_file, finish, edit, interrupt, refusal, changes, step, turn_end. A rewind (Esc Esc) takes back everything
    from the message it went back before."""
    yield from _timeline(d, for_rewind=for_rewind)


def timeline_with_pictures(d: Path) -> Iterator[dict[str, Any]]:
    """Include stored image names on visible user entries in the web history."""
    yield from _timeline(d, pictures=True)


def _timeline(d: Path, *, for_rewind: bool = False, pictures: bool = False) -> Iterator[dict[str, Any]]:
    calls = None

    def known() -> dict[str, Any]:
        nonlocal calls
        if calls is None:
            calls = _known_calls(d)
        return calls

    for ev, result in paired_journal(d, pictures=pictures):
        kind = ev.get("kind")
        if kind == "user":
            text = str(ev.get("text", ""))
            if ev.get("context_only"):
                yield {"kind": "shared", "text": text}
            else:
                display = ev.get("display")
                entry = {"kind": "user", "text": display if isinstance(display, str) else user_text(text),
                         "queued": bool(ev.get("queued")), "images": _image_count(ev), "ts": ev.get("ts")}
                if pictures:
                    entry["pictures"] = ev["pictures"]
                if isinstance(ev.get("source"), str):
                    entry["source"] = ev["source"]
                # * The transcript contains the command's expansion, which can omit its typed name entirely.
                if for_rewind and isinstance(display, str) and not entry["queued"]:
                    entry["transcript"] = user_text(text)
                if for_rewind:
                    for key in ("checkpoint_id", "headless"):
                        if key in ev:
                            entry[key] = ev[key]
                yield entry
        elif kind == "assistant":
            text = str(ev.get("text", ""))
            whole = known().get("text:" + text) if len(text) == OLD_TEXT_CUT else None
            yield {"kind": "assistant", "text": whole or text, "partial": len(text) == OLD_TEXT_CUT and not whole,
                   "ts": ev.get("ts")}
        elif kind == "tool_call":
            args = _args(str(ev.get("args") or ""), known)
            if ev.get("tool") in filetools.NAMES:
                args = filetools.display_args(ev["tool"], args)
            if ev.get("tool") == "finish":          # sessions recorded while the model ended a task with finish
                yield {"kind": "finish", "summary": str(args.get("summary", "")), "partial": bool(args.get("_partial")),
                       "ts": ev.get("ts")}
            else:
                entry = {"kind": str(ev.get("tool")), "args": args, "result": result, "ts": ev.get("ts"),
                         "stopped": bool(ev.get("stopped") or (result or {}).get("cancelled")),
                         "active": bool(ev.get("active"))}
                if ev.get("call_id"):
                    entry["call_id"] = ev["call_id"]
                if ev.get("inherited"):
                    entry["inherited"] = True
                if ev.get("tool") == "subagent":
                    entry.update(parent_turn=ev.get("turn"), jobs=ev.get("jobs", []))
                elif ev.get("tool") in COMMAND_TOOLS and ev.get("bash_job"):
                    entry["bash_job"] = ev["bash_job"]
                yield entry
        elif kind == "transcript_edit":
            yield {"kind": "edit", "you": ev.get("when") == "between turns", "before": ev.get("items_before"),
                   "after": ev.get("items_after"), "tokens_before": ev.get("tokens_before"),
                   "tokens_after_est": ev.get("tokens_after_est"), "images_before": ev.get("images_before"),
                   "images_after": ev.get("images_after"), "viewed": ev.get("viewed")}
        elif kind in ("compaction", "compaction_failed"):
            yield {"kind": kind, **{k: ev.get(k) for k in ("tokens_before", "estimated_tokens_after", "error", "archive")}}
        elif kind == "interrupt":
            yield {"kind": "interrupt", "ts": ev.get("ts")}
        elif kind == "reasoning":
            yield {"kind": "reasoning", "text": str(ev.get("text", "")), "ts": ev.get("ts")}
        elif kind == "changes":                      # the files a turn changed, as the web interface recorded them
            yield {"kind": "changes", "files": ev.get("files") or [], "commit": ev.get("commit"), "to": ev.get("to")}
        elif kind == "refusal":
            yield {"kind": "refusal", "details": ev.get("details")}
        elif kind == "turn_end":
            yield {"kind": "turn_end", "status": ev.get("status"), "summary": ev.get("summary", ""),
                   "ts": ev.get("ts"), **({"retry_id": ev["retry_id"]} if ev.get("retry_id") else {})}
        elif kind == "model_call":
            yield {"kind": "step", **{k: ev.get(k) for k in ("model", "input_tokens", "cached_tokens", "output_tokens")}}


def _clip_output(text: str, limit: int | None) -> str:
    if limit is None or len(text) <= limit:
        return text
    half = limit // 2
    tail = limit - half
    return text[:half] + f"\n… {len(text) - limit:,} characters …\n" + (text[-tail:] if tail else "")


def _body_start(text: str, prefix: str | None) -> int:
    return len(prefix) if prefix and text.startswith(prefix) else text.find("\n") + 1


def _edge_bytes(raw: bytes, chars: int, *, tail: bool = False) -> int:
    """Count original bytes for a displayed span, including CRs consumed by universal newlines."""
    if not chars:
        return 0
    text = raw.decode("utf-8", errors="surrogateescape")
    if tail:
        text = text[::-1]
    end = chars
    for match in re.finditer("\n\r" if tail else "\r\n", text):
        if match.start() >= end:
            break
        end += 1
    return len(text[:end].encode("utf-8", errors="surrogateescape"))


def _trimmed_tail(stream: BinaryIO, size: int, window: int, floor: int) -> tuple[int, bytes]:
    """Find the last non-newline byte beyond the cached head and reuse its chunk when possible."""
    chunk_size = max(window, 65536)
    while size > floor:
        offset = max(floor, size - chunk_size)
        stream.seek(offset)
        trimmed = stream.read(size - offset).rstrip(b"\r\n")
        if trimmed:
            effective_end = offset + len(trimmed)
            if len(trimmed) >= window:
                return effective_end, trimmed[-window:]
            tail_start = max(0, effective_end - window)
            stream.seek(tail_start)
            return effective_end, stream.read(effective_end - tail_start)
        size = offset
        chunk_size = 65536
    return floor, b""


def _large_output(path: Path, size: int, prefix: str | None, prefix_bytes: int, max_chars: int,
                  threshold: int, *, rstrip: bool = False) -> str:
    # * Four bytes cover one UTF-8 character or CRLF. Allow for Windows line endings in multiline commands.
    half = max_chars // 2
    tail_chars = max_chars - half
    window = tail_chars * 4 + 4
    with path.open("rb") as stream:
        head = stream.read(prefix_bytes + 65536 + window)
        first = head.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
        if prefix is not None:
            prefix = prefix.replace("\r\n", "\n").replace("\r", "\n")
        start = _body_start(first, prefix)
        if rstrip:
            effective_end, tail = _trimmed_tail(stream, size, window, len(head))
            # * A long newline suffix can leave a small body that needs exact character clipping.
            if effective_end <= len(head):
                return _clip_output(first[start:].rstrip("\n"), max_chars)
            if effective_end <= threshold:
                stream.seek(0)
                text = stream.read(effective_end).decode("utf-8", errors="replace")
                body = text.replace("\r\n", "\n").replace("\r", "\n")[start:]
                return _clip_output(body.rstrip("\n"), max_chars)
        else:
            effective_end = size
            stream.seek(max(0, size - window))
            tail = stream.read(window)
    skip = 0
    while skip < 3 and skip < len(tail) and 0x80 <= tail[skip] <= 0xBF:
        skip += 1
    tail = tail[skip:]
    last = tail.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    left = first[start:start + half]
    end = last.rstrip("\n") if rstrip else last
    right = end[-tail_chars:] if tail_chars else ""
    tail_bytes = _edge_bytes(tail, len(right) + len(last) - len(end), tail=True)
    omitted = max(1, effective_end - _edge_bytes(head, start + len(left)) - tail_bytes)
    return left + f"\n… {omitted:,} bytes omitted …\n" + right


def bash_output(entry: dict[str, Any], *, max_chars: int | None = None, rstrip: bool = False) -> str:
    """Command output without the command line, optionally limited to a preview of both ends."""
    if max_chars is not None and max_chars < 0:
        max_chars = 0
    result = entry.get("result") or {}
    if entry.get("bash_job") or result.get("background") or "job_id" in result or "output_log" in result:
        # * A fork only owns the bounded journal copy. Never follow a background log path from history.
        tail = _display((entry.get("bash_job") or {}).get("tail", result.get("tail")))
        if rstrip:
            tail = tail.rstrip("\n")
        return _clip_output(tail, max_chars)
    path = Path(str(result.get("output")))
    command = (entry.get("args") or {}).get("command")
    prefix = f"$ {command}\n" if isinstance(command, str) else None
    try:
        if max_chars is not None:
            size = path.stat().st_size
            prefix_bytes = len((prefix or "").encode("utf-8", errors="replace")) + (prefix or "").count("\n")
            threshold = max(max_chars * 4 + prefix_bytes + 65536 + 64, 262_144)
            if size > threshold:
                return _large_output(path, size, prefix, prefix_bytes, max_chars, threshold, rstrip=rstrip)
        text = path.read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        return ""
    body = text[_body_start(text, prefix):]
    if rstrip:
        body = body.rstrip("\n")
    return _clip_output(body, max_chars)


# * Child text stays plain. Exit code 0 does not turn a violation, timeout, or cancellation into success.
_PATH_KEYS = ("created", "modified", "deleted", "unreadable")
_STATUS_WORD = {"timed_out": "timed out"}
_DISPLAY_CONTROLS = re.compile(
    r"\x1b\[[0-9;:<>=?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|[\x00-\x08\x0b-\x1f\x7f]")


def _display(value: Any) -> str:
    """Plain text for a model-controlled or child-controlled value."""
    if not isinstance(value, str):
        return ""
    return _DISPLAY_CONTROLS.sub("", value)


def _one_line(value: Any) -> str:
    return " ".join(_display(value).split())


def background_parts(job: dict[str, Any]) -> tuple[str, bool, str]:
    """A launch receipt or its latest journal revision, shared by live and historical displays."""
    status = job.get("status")
    running = status in ("running", "running_in_background")
    label = "background" if running else _one_line(status)
    if not running and job.get("exit_code") is not None:
        label += f" · exit {job['exit_code']}"
    ok = running or status in ("ok", "detached")
    return _display(job.get("tail")), ok, f"{label} · {_one_line(job.get('job_id'))}"


def bash_parts(result: str) -> tuple[str, bool, str]:
    """A bash result as (output, succeeded, status such as "2.0s" or "exit 1 · 2.0s")."""
    if result.startswith("{") and result.endswith("}"):
        try:
            job = json.loads(result)
        except (ValueError, RecursionError):
            job = None
        if isinstance(job, dict) and job.get("job_id") and (
                job.get("status") == "running_in_background" or job.get("state") in ("running", "terminal")):
            return background_parts(job)
    body, _, tail = result.rpartition("\n")
    if not tail.startswith("["):
        body, tail = result, ""
    ok = tail.startswith("[exit 0")
    parts = tail.strip("[]").split(", ") if tail else ["not run"]
    return body, ok, " · ".join(parts[1:] if ok else parts)


def _number(value: float) -> str:
    text = f"{value:.3f}".rstrip("0").rstrip(".")
    return text or "0"


def _empty_integrity() -> dict[str, Any]:
    return {"status": "", "counts": {}, "paths": {}, "truncated": False, "incomplete": False,
            "reason_kind": ""}


def _integrity(value: Any) -> dict[str, Any]:
    raw = value if isinstance(value, dict) else {}
    counts_in = raw.get("counts") if isinstance(raw.get("counts"), dict) else {}
    counts = {}
    for key in _PATH_KEYS:
        count = counts_in.get(key)
        if type(count) is int and count > 0:
            counts[key] = count
    paths = {}
    for key in _PATH_KEYS:
        items = raw.get(key)
        if not isinstance(items, list):
            continue
        shown = [_display(item) for item in items if isinstance(item, str) and _display(item)]
        if shown:
            paths[key] = shown
    status = _one_line(raw.get("status"))
    reason_kind = _one_line(raw.get("reason_kind"))
    details = {key: _one_line(raw.get(key)) for key in ("strategy", "reason") if raw.get(key)}
    details.update({key: True for key in ("head_changed", "concurrent_read_write_in_same_cwd",
                                         "concurrent_parent_activity_in_same_cwd")
                    if raw.get(key) is True})
    return {"status": status, "counts": counts, "paths": paths, "truncated": raw.get("truncated") is True,
            "incomplete": raw.get("incomplete") is True, "reason_kind": reason_kind, **details}


def _subagent_payload(result: Any) -> tuple[dict[str, Any] | None, str]:
    """The result object, or plain fallback text when the value is not that object."""
    if result is None or result == "":
        return None, ""
    if isinstance(result, str):
        try:
            parsed = json.loads(result)
        except ValueError:
            return None, _display(result)
        if not isinstance(parsed, dict):
            return None, _display(result)
        result = parsed
    if not isinstance(result, dict):
        return None, ""
    # * A journal envelope carries the object under result. A result object has status itself.
    envelope = result.get("kind") == "tool_result" or session_history.is_bash_jobs_error(result) or (
        result.get("tool") == "subagent" and "result" in result and "status" not in result)
    if envelope:
        inner = result.get("result")
        if isinstance(inner, dict):
            return inner, ""
        if isinstance(inner, str):
            try:
                parsed = json.loads(inner)
            except ValueError:
                return None, _display(inner)
            return (parsed, "") if isinstance(parsed, dict) else (None, _display(inner))
        return None, ""
    if isinstance(result.get("status"), str):
        return result, ""
    return None, ""


def _status_line(status: str, underlying: str, exit_code: int | None, duration: float | None) -> str:
    parts = [_STATUS_WORD.get(status, status or "error")]
    if underlying:
        parts.append(_STATUS_WORD.get(underlying, underlying))
    if exit_code is not None and (status != "ok" or exit_code != 0):
        parts.append(f"exit {exit_code}")
    if duration is not None:
        parts.append(f"{_number(duration)}s")
    return " · ".join(parts)


def subagent_view(args: Any, result: Any, *, stopped: bool = False, usage: Any = None) -> dict[str, Any]:
    """Display fields for one subagent call.

    Args:
        args: Tool arguments. A non-dict is an empty call.
        result: A journal envelope, a result object, a JSON string, or None.
        stopped: True when replay ended before a result was journaled.
        usage: Separate live telemetry for a completed child.

    Returns:
        Plain display fields and a JSON card. The card omits the prompt, which stays on the call arguments.
    """
    call = args if isinstance(args, dict) else {}
    payload, fallback = _subagent_payload(result)
    done = not (result is None or result == "")
    models = call.get("models")
    requested = (", ".join(_one_line(route) for route in models) if isinstance(models, list)
                 else _one_line(call.get("model")))
    mode = _one_line((payload or {}).get("mode")) or _one_line(call.get("mode")) or "read_only"
    actual = _one_line((payload or {}).get("model"))
    route = _one_line((payload or {}).get("route")) or requested
    provider = _one_line((payload or {}).get("provider"))
    cwd = _one_line((payload or {}).get("cwd")) or _one_line(call.get("cwd"))
    resume_id = _one_line((payload or {}).get("resume_id")) or _one_line(call.get("resume_id"))
    description = _one_line(call.get("description"))
    prompt = _display(call.get("prompt"))
    status, underlying, summary, reason = "", "", "", ""
    exit_code: int | None = None
    duration: float | None = None
    artifact = metadata = ""
    summary_truncated = False
    answer_chars: int | None = None
    max_output_chars: int | None = None
    integrity = _empty_integrity()
    if payload is not None:
        raw_status = payload.get("status")
        status = raw_status.strip() if isinstance(raw_status, str) and raw_status.strip() else "error"
        raw_underlying = payload.get("underlying_status")
        if isinstance(raw_underlying, str) and raw_underlying.strip() and raw_underlying.strip() != status:
            underlying = raw_underlying.strip()
        summary = _display(payload.get("summary"))
        summary_truncated = payload.get("summary_truncated") is True
        if type(payload.get("answer_chars")) is int:
            answer_chars = payload["answer_chars"]
        if type(payload.get("max_output_chars")) is int:
            max_output_chars = payload["max_output_chars"]
        reason = _display(payload.get("reason"))
        if reason == summary:
            reason = ""
        if type(payload.get("exit_code")) is int:
            exit_code = payload.get("exit_code")
        if type(payload.get("duration_s")) in (int, float):
            duration = float(payload.get("duration_s"))
        artifact = _display(payload.get("artifact")).strip()
        metadata = _display(payload.get("metadata")).strip()
        integrity = _integrity(payload.get("integrity"))
    elif done:
        status = "error"
        summary = fallback
    ok = status in ("ok", "started")
    if done:
        status_line = _status_line(status, underlying, exit_code, duration)
        badge = actual or route or requested or "Unknown model"
        badge_pending = not (actual or route or requested)
    else:
        status_line = "stopped" if stopped else "no result"
        badge = requested or "Pending model"
        badge_pending = not requested
    card = {
        "mode": mode, "model": actual, "route": route, "provider": provider, "requested_model": requested,
        "badge_model": badge, "badge_pending": badge_pending, "cwd": cwd, "resume_id": resume_id, "status": status,
        "status_line": status_line, "ok": ok, "done": done, "underlying_status": underlying, "exit_code": exit_code,
        "duration_s": duration, "summary": summary, "summary_truncated": summary_truncated,
        "answer_chars": answer_chars, "max_output_chars": max_output_chars,
        "reason": reason, "artifact": artifact, "metadata": metadata,
        "integrity": integrity,
    }
    if usage is None:
        usage = (payload or {}).get("usage")
    if isinstance(usage, dict):
        metrics = subagent_usage.normalize(usage, _one_line(usage.get("source")) or None)
        price = f"${metrics['cost_usd']:.6g}" if metrics["cost_known"] else "cost unknown"
        parts = [f"{metrics[k]:,} {label}" for k, label in zip(
            subagent_usage.TOKENS, ("in", "cached", "cache write", "out", "reasoning")) if metrics[k] is not None]
        card.update(usage=metrics, usage_text=" · ".join([*(parts or ["tokens unknown"]), price]))
    return {**card, "description": description, "prompt": prompt, "card": card}


def job_view(job: dict[str, Any]) -> dict[str, Any]:
    """One child's own route, result and progress, without the parent's prompt."""
    route = _one_line(job.get("route"))
    label = "Background" if job.get("background") else "Subagent"
    args = {"description": f"{label} · {route} · {_one_line(job.get('job_id'))}",
            "model": route, "mode": job.get("mode"), "cwd": job.get("cwd")}
    view = subagent_view(args, job.get("result"), usage=job.get("usage"))
    if not view["done"]:
        state = _one_line(job.get("state"))
        status = "finished · audit pending" if state == "finished" else state.replace("_", " ")
        view.update(status_line=status, ok=True)
    return view


def jobs_view(args: Any, result: Any, *, stopped: bool = False) -> dict[str, Any]:
    """A compact receipt for management actions. The full answers belong on the child cards."""
    action = _one_line(args.get("action")) if isinstance(args, dict) else ""
    payload, fallback = _subagent_payload(result)
    payload = payload or {}
    status = _one_line(payload.get("status")) or ("error" if result else "stopped" if stopped else "no result")
    rows = [_display(payload.get("reason") or payload.get("summary")) or fallback]
    if payload.get("job_id"):
        rows.extend((_one_line(payload["job_id"]), _display(payload.get("tail"))))
    for group in _JOB_GROUPS:
        entries = payload.get(group)
        if isinstance(entries, list):
            for item in entries:
                if isinstance(item, dict):
                    label = "tool" if "tool" in item else "route"
                    rows.append(" · ".join(_one_line(item.get(key)) for key in ("job_id", label, "status")))
    return {"action": action, "status": status, "ok": status == "ok", "output": "\n".join(filter(None, rows))}


def subagent_meta_lines(view: dict[str, Any]) -> list[str]:
    """Result fields other than the summary. Empty fields are left out."""
    rows: list[str] = []

    def add(label: str, value: str) -> None:
        if value:
            rows.append(f"{label}: {value}")

    add("route", view["route"])
    add("usage", view.get("usage_text", ""))
    add("provider", view["provider"])
    add("model", view["model"])
    add("mode", view["mode"])
    add("cwd", view["cwd"])
    add("resume_id", view["resume_id"])
    if view["exit_code"] is not None:
        add("exit_code", str(view["exit_code"]))
    if view["duration_s"] is not None:
        add("duration_s", f"{_number(view['duration_s'])}s")
    integrity = view["integrity"]
    bits: list[str] = []
    if integrity["status"]:
        bits.append(integrity["status"])
    if integrity.get("strategy"):
        bits.append(integrity["strategy"])
    if integrity.get("head_changed"):
        bits.append("HEAD changed")
    for key in _PATH_KEYS:
        count = integrity["counts"].get(key)
        if count:
            bits.append(f"{count} {key}")
    if bits:
        add("integrity", " · ".join(bits))
    add("audit_reason", integrity.get("reason", ""))
    add("audit_reason_kind", integrity.get("reason_kind", ""))
    if not integrity.get("reason"):
        if integrity.get("concurrent_read_write_in_same_cwd"):
            rows.append("A writable subagent used an overlapping directory.")
        if integrity.get("concurrent_parent_activity_in_same_cwd"):
            rows.append("A parent tool used an overlapping directory.")
    for key in _PATH_KEYS:
        paths = integrity["paths"].get(key) or []
        if paths:
            rows.append(f"{key}:")
            rows.extend(f"  {path}" for path in paths)
    if integrity["incomplete"]:
        rows.append("integrity_incomplete: true")
    if integrity["truncated"]:
        rows.append("integrity_paths: truncated")
    add("artifact", view["artifact"])
    add("metadata", view["metadata"])
    if view.get("summary_truncated"):
        rows.append("summary_truncated: true")
    add("underlying_status", view["underlying_status"])
    if view["reason"]:
        rows.append("reason:")
        rows.extend(view["reason"].splitlines() or [""])
    return rows


def subagent_detail_lines(view: dict[str, Any], *, prompt: bool, summary_limit: int | None) -> list[str]:
    """The summary, then paths and other fields, then the raw prompt when requested.

    A summary window never drops the field block that follows it.
    """
    lines: list[str] = []
    summary = view["summary"].splitlines()
    if summary_limit is not None and len(summary) > summary_limit:
        head = summary_limit // 2
        tail = summary_limit - head - 1
        hidden = len(summary) - head - tail
        summary = summary[:head] + [f"… +{hidden} lines"] + summary[-tail:]
    lines.extend(summary)
    meta = subagent_meta_lines(view)
    if lines and meta:
        lines.append("")
    lines.extend(meta)
    if prompt and view["prompt"]:
        if lines:
            lines.append("")
        lines.append("Prompt:")
        lines.extend(view["prompt"].splitlines() or [""])
    return lines


def file_view(name: str, args: Any, result: Any, *, stopped: bool = False) -> dict[str, Any]:
    """The same compact file result for observers and journal readers. Never include the request body."""
    args = filetools.display_args(name, args)
    r = result if isinstance(result, dict) else {}
    status = r.get("status")
    if stopped or r.get("cancelled"):
        status = "cancelled"
    elif status not in ("ok", "error", "cancelled"):
        status = "error" if r.get("error") or r.get("kind") == "tool_error" else "incomplete"
    path = _display(r.get("path")) or _display(args.get("path"))
    description = _one_line(args.get("description"))[:120] or name
    view = {"path": path, "description": description, "status": status, "ok": status == "ok",
            "error": _display(r.get("error")), "summary": _display(r.get("summary")), "diff": ""}
    if status == "ok":
        for key in ("added", "removed", "bytes", "lines", "edit_count"):
            if type(r.get(key)) is int:
                view[key] = r[key]
        if name == "write_file":
            view.update(mode="append" if r.get("mode") == "append" else "overwrite", created=r.get("created") is True)
        elif isinstance(r.get("diff"), str):
            view["diff"] = r["diff"]
    return view


def file_caption(view: dict[str, Any]) -> str:
    path = view["path"]
    title = view["description"]
    shown = path in title and re.search(r"(?<!\w)" + re.escape(path) + r"(?!\w)", title)
    return f"{title} · {path}" if path and not shown else title


def file_status(view: dict[str, Any]) -> str:
    status = view["status"]
    if not view["ok"]:
        return status
    if "mode" in view:
        action = ("created · " if view["created"] else "") + view["mode"]
        return f"{action} · {view.get('bytes', '?')} bytes · {view.get('lines', '?')} lines · {status}"
    return f"+{view.get('added', '?')}/-{view.get('removed', '?')} · {status}"


def _fenced(text: str, language: str = "text") -> list[str]:
    """A text fence long enough that a backtick run inside *text* does not close it."""
    size = max(3, 1 + max((len(run) for run in re.findall(r"`+", text)), default=0))
    bar = "`" * size
    return [f"{bar}{language}", text, bar]


def file_markdown(name: str, args: Any, result: Any, stopped: bool) -> list[str]:
    view = file_view(name, args, result, stopped=stopped)
    lines = [file_caption(view), file_status(view)]
    if view["error"]:
        lines.append(view["error"])
    out = [f"### {name}", "", *_fenced("\n".join(lines)), ""]
    if view["diff"]:
        out += [*_fenced(view["diff"], "diff"), ""]
    return out


def file_html(entry: dict[str, Any]) -> str:
    view = file_view(entry["kind"], entry["args"], entry.get("result"), stopped=bool(entry.get("stopped")))
    cls = "file" if view["ok"] else "file bad"
    body = f'<pre class="out">{html.escape(view["error"] or view["summary"])}</pre>'
    if view["diff"]:
        body += _diff(view["diff"], unified=True)
    return _tool(cls, entry["kind"], file_caption(view), file_status(view), body, bool(view["error"]))


def subagent_markdown_call(args: Any) -> list[str]:
    """The call as fenced plain text, with the prompt in its own fence."""
    view = subagent_view(args, None)
    rows = [f"description: {view['description']}", f"mode: {view['mode']}",
            "model: " + (view["requested_model"] or "Pending model")]
    if isinstance(args, dict) and args.get("background"):
        rows.append("background: true")
    if view["cwd"]:
        rows.append(f"cwd: {view['cwd']}")
    if view["resume_id"]:
        rows.append(f"resume_id: {view['resume_id']}")
    lines = ["### Subagent", "", *_fenced("\n".join(rows)), ""]
    if view["prompt"]:
        lines += ["Prompt:", "", *_fenced(view["prompt"]), ""]
    return lines


def subagent_markdown_pending(*, stopped: bool) -> list[str]:
    return ["", "Status: stopped" if stopped else "Status: no result", ""]


def subagent_markdown_result(result: Any) -> list[str]:
    """The result as fenced plain text so child Markdown and HTML are not rendered."""
    view = subagent_view({}, result)
    # * The status line keeps timeout, cancellation, and violation distinct from exit code alone.
    lines = [f"status: {view['status_line']}", *subagent_detail_lines(view, prompt=False, summary_limit=None)]
    return ["", "Result:", "", *_fenced("\n".join(lines)), ""]


def job_markdown(job: dict[str, Any]) -> list[str]:
    view = job_view(job)
    lines = [view["description"], f"status: {view['status_line']}",
             *subagent_detail_lines(view, prompt=False, summary_limit=None)]
    return ["", *_fenced("\n".join(lines)), ""]


def subagent_html(entry: dict[str, Any]) -> str:
    """One subagent call. Dynamic text is escaped once and is not passed through Markdown."""
    view = subagent_view(entry.get("args"), entry.get("result"), stopped=bool(entry.get("stopped")))
    return _subagent_html(view) + "".join(_subagent_html(job_view(job)) for job in entry.get("jobs", []))


def _subagent_html(view: dict[str, Any]) -> str:
    title = view["description"] or "Subagent"
    kind = "bad" if not view["ok"] else ""
    if view["status"] == "violation":
        kind = (kind + " violation").strip()
    elif view["status"] == "timed_out":
        kind = (kind + " timed").strip()
    parts: list[str] = []
    if view["summary"]:
        parts.append(f'<pre class="out">{html.escape(view["summary"])}</pre>')
    meta = "\n".join(subagent_meta_lines(view))
    if meta:
        parts.append(f'<pre class="out">{html.escape(meta)}</pre>')
    if view["prompt"]:
        parts.append('<details class="prompt"><summary>Prompt</summary>'
                     f'<pre class="out">{html.escape(view["prompt"])}</pre></details>')
    pending = " pending" if view["badge_pending"] else ""
    summary = ('<span class="dot">●</span><span class="name">Subagent</span>'
               f'<span class="arg sub">{html.escape(title)}</span>'
               f'<span class="badge mode">{html.escape(view["mode"])}</span>'
               f'<span class="badge model{pending}">{html.escape(view["badge_model"])}</span>'
               f'<span class="side">{html.escape(view["status_line"])}</span>')
    classes = " ".join(part for part in ("tool", "subagent", kind) if part)
    open_ = " open" if not view["ok"] else ""
    return (f'<details class="{classes}"{open_}><summary>{summary}</summary>'
            f'<div class="body">{"".join(parts)}</div></details>')


PICTURE = re.compile(r"[0-9]{4,}\.(png|jpg|gif|webp)")


def stored_images(d: Path) -> list[Path]:
    folder = d / "images"
    return sorted(folder.iterdir()) if folder.is_dir() else []


def image_suffix(data: bytes) -> str:
    extensions = {"image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif", "image/webp": ".webp"}
    return extensions.get(image_mime(data), ".bin")


def store_image(d: Path, data: bytes) -> Path:
    """Encode a standalone asset. Agent deliveries also bind each file to its journal event."""
    from freehand.images import webp
    return attachments.store_file(d, webp(data))


# ---- HTML -------------------------------------------------------------------------------------------------------- #
CSS = """
:root { --bg:#ffffff; --fg:#1f2328; --dim:#6e7781; --card:#f6f8fa; --line:#d8dee4; --accent:#0e8a7e; --ok:#1a7f37;
  --err:#cf222e; --add:#dafbe1; --del:#ffebe9; --code:#eff1f3; --you:#eef6f5; }
@media (prefers-color-scheme: dark) { :root { --bg:#0d1117; --fg:#e6edf3; --dim:#8b949e; --card:#161b22; --line:#30363d;
  --accent:#4fd1c5; --ok:#4eba65; --err:#ff6b6b; --add:#12301d; --del:#3d1a20; --code:#1f242c; --you:#122624; } }
* { box-sizing:border-box; }
body { margin:0; background:var(--bg); color:var(--fg); font:15px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI",
  Helvetica,Arial,sans-serif; }
main { max-width:880px; margin:0 auto; padding:40px 20px 80px; }
header h1 { font-size:24px; line-height:1.3; margin:0 0 8px; }
.meta { color:var(--dim); font-size:13px; }
.stats { display:flex; flex-wrap:wrap; gap:8px; margin:16px 0 32px; }
.stat { background:var(--card); border:1px solid var(--line); border-radius:8px; padding:6px 12px; font-size:13px; }
.stat b { display:block; font-size:16px; }
.entry { margin:18px 0; }
.you { background:var(--you); border-left:3px solid var(--accent); border-radius:6px; padding:10px 14px;
  white-space:pre-wrap; overflow-wrap:anywhere; }
.label { font-size:12px; color:var(--dim); text-transform:uppercase; letter-spacing:.04em; margin-bottom:4px; }
.reply > :first-child { margin-top:0; } .reply > :last-child { margin-bottom:0; }
.reply pre, pre.out { background:var(--code); border-radius:6px; padding:10px 12px; overflow-x:auto; font-size:13px;
  line-height:1.45; }
code { font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace; font-size:.92em; }
.reply :not(pre) > code { background:var(--code); padding:1px 5px; border-radius:4px; }
.reply table { border-collapse:collapse; } .reply td, .reply th { border:1px solid var(--line); padding:4px 10px; }
details.tool { border:1px solid var(--line); border-radius:8px; background:var(--card); }
details.tool > summary { cursor:pointer; padding:8px 12px; list-style:none; display:flex; gap:8px; align-items:baseline;
  font-size:14px; }
details.tool > summary::-webkit-details-marker { display:none; }
details.tool[open] > summary { border-bottom:1px solid var(--line); }
.dot { color:var(--ok); } .bad .dot { color:var(--err); }
.bad.violation .dot, .bad.timed .dot { color:#c48a12; }
.name { font-weight:600; } .arg { font-family:ui-monospace,Menlo,monospace; font-size:13px; overflow:hidden;
  text-overflow:ellipsis; white-space:nowrap; flex:1; min-width:0; } .side { color:var(--dim); font-size:12px; white-space:nowrap; }
details.tool.subagent > summary { flex-wrap:wrap; }
details.tool.file > summary { flex-wrap:wrap; }
details.tool.file .arg { flex-basis:12em; white-space:pre-wrap; overflow-wrap:anywhere; }
details.tool.file .side { white-space:normal; }
details.tool[open] .arg.sub { white-space:pre-wrap; text-overflow:clip; overflow:visible; }
.badge { flex:none; border:1px solid var(--line); border-radius:999px; padding:0 6px; font-size:11px;
  color:var(--dim); }
.badge.pending { font-style:italic; }
details.prompt { margin-top:8px; }
details.prompt > summary { cursor:pointer; color:var(--dim); font-size:12px; }
details.tool .body { padding:4px 12px 12px; }
pre.out { margin:8px 0 0; white-space:pre-wrap; overflow-wrap:anywhere; }
.diff { font-family:ui-monospace,Menlo,monospace; font-size:13px; line-height:1.45; overflow-x:auto; margin-top:8px; }
.diff div { white-space:pre; padding:0 8px; } .diff .a { background:var(--add); } .diff .d { background:var(--del); }
.diff .f { color:var(--dim); padding-top:6px; }
.note { color:var(--dim); font-size:13px; text-align:center; margin:22px 0; }
.note::before, .note::after { content:"—"; margin:0 8px; color:var(--line); }
.done { border-left:3px solid var(--ok); padding:2px 14px; }
img.att { max-width:100%; border-radius:6px; border:1px solid var(--line); margin-top:8px; display:block; }
footer { color:var(--dim); font-size:12px; margin-top:48px; text-align:center; }
"""


def markdown_parser() -> Any:
    from markdown_it import MarkdownIt
    return MarkdownIt("commonmark", {"html": False, "linkify": False}).enable("table").enable("strikethrough")


def _md(text: str) -> str:
    return markdown_parser().render(text)


def _img(path: Path) -> str:
    try:
        data, _ = imagetool.read(path, imagetool.MAX_FILE_BYTES)
    except (OSError, ValueError):
        return ""
    mime = image_mime(data)
    return f'<img class="att" alt="{html.escape(path.name)}" src="data:{mime};base64,{base64.b64encode(data).decode()}">'


def _tool(cls: str, name: str, arg: str, side: str, body: str, open_: bool = False) -> str:
    return (f'<details class="tool {cls}"{" open" if open_ else ""}><summary><span class="dot">●</span>'
            f'<span class="name">{html.escape(name)}</span><span class="arg">{html.escape(arg)}</span>'
            f'<span class="side">{html.escape(side)}</span></summary><div class="body">{body}</div></details>')


def _diff(patch: str, *, unified: bool = False) -> str:
    rows = []
    for i, line in enumerate(patch.split("\n") if unified else patch.splitlines()):
        if not unified and line in ("*** Begin Patch", "*** End Patch"):
            continue
        header = (unified and i < 2) or line.startswith(("***", "@@"))
        cls = "f" if header else "a" if line.startswith("+") else \
            "d" if line.startswith("-") else ""
        rows.append(f'<div class="{cls}">{html.escape(line) or " "}</div>')
    return f'<div class="diff">{"".join(rows)}</div>'


def export_html(d: Path) -> str:
    s = session.info(d)
    meta = s.get("meta") or {}
    try:
        cfg = json.loads((d / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cfg = {}
    title = s.get("title") or d.name
    cwd = Path(str(s.get("cwd") or "/"))

    def rel(path: str) -> str:
        p = Path(path)
        return str(p.relative_to(cwd)) if p.is_absolute() and p.is_relative_to(cwd) else path

    out: list[str] = []
    for e in timeline_with_pictures(d):
        k = e["kind"]
        if k == "user":
            pics = "".join(_img(d / "images" / name) for name in e["pictures"])
            label = "You" + (" · sent while the model worked" if e.get("queued") else "")
            out.append(f'<div class="entry"><div class="label">{label}</div><div class="you">{html.escape(e["text"])}'
                       f'</div>{pics}</div>')
        elif k == "shared":
            out.append(f'<div class="entry"><div class="label">You · shared output</div><pre class="out">'
                       f'{html.escape(e["text"])}</pre></div>')
        elif k == "assistant":
            out.append(f'<div class="entry reply">{_md(e["text"])}</div>')
        elif k in COMMAND_TOOLS:
            r = e.get("result") or {}
            command = str(e["args"].get("command") or e["args"].get("_truncated") or "")    # _truncated: unreadable
            ok = r.get("exit_code") == 0 and not r.get("killed")
            side = ("killed (timeout)" if r.get("killed") else f"exit {r.get('exit_code')}") + (
                f" · {r.get('duration_s')}s" if r.get("duration_s") is not None else "") if r else "interrupted"
            if r.get("cancelled"):
                side = "interrupted"
            if e.get("bash_job"):
                _, ok, side = background_parts(e["bash_job"])
            lines = bash_output(e).rstrip("\n").splitlines()
            if len(lines) > MAX_OUTPUT_LINES:
                half = MAX_OUTPUT_LINES // 2
                lines = lines[:half] + [f"… {len(lines) - MAX_OUTPUT_LINES} lines …"] + lines[-half:]
            body = (f'<pre class="out"><code>$ {html.escape(command)}</code></pre>'
                    + (f'<pre class="out">{html.escape(chr(10).join(lines))}</pre>' if lines else ""))
            label = {"bash": "Bash", "powershell": "PowerShell", "cmd": "CMD"}[k]
            short = command.splitlines()[0] if command else ""
            out.append('<div class="entry">' + _tool("" if ok else "bad", label, short, side, body) + "</div>")
        elif k == "apply_patch":
            r = e.get("result") or {}
            patch = str(e["args"].get("patch") or e["args"].get("_truncated") or "")
            files = r.get("files") or [ln.split(":", 1)[1].strip() for ln in patch.splitlines()
                                        if ln.startswith(("*** Update File:", "*** Add File:", "*** Delete File:"))]
            adds = sum(1 for ln in patch.splitlines() if ln.startswith("+"))
            dels = sum(1 for ln in patch.splitlines() if ln.startswith("-"))
            ok = r.get("ok", True) is not False
            body = _diff(patch) + ("" if ok else f'<pre class="out">{html.escape(str(r.get("error", "")))}</pre>')
            out.append('<div class="entry">' + _tool("" if ok else "bad", "Edit", ", ".join(rel(f) for f in files),
                                                     f"+{adds} −{dels}",
                                                     body) + "</div>")
        elif k == "view_image":
            r = e.get("result") or {}
            path = Path(str(r.get("path") or e["args"].get("path") or ""))
            ok = r.get("ok") is True
            if ok and ("attachments" in r or "caption" in r):
                body = "".join(_img(d / "images" / name) for name in attachments.picture_names(d, r))
            else:
                body = _img(path) if ok else html.escape(str(r.get("error") or ""))
            out.append('<div class="entry">' + _tool("" if ok else "bad", "View", rel(str(path)), "", body) + "</div>")
        elif k in ("checkpoint", "session_history"):
            r = e.get("result") or {}
            body = f'<pre class="out">{html.escape(str(r.get("summary") or ""))}</pre>'
            out.append(_tool("" if r.get("ok") else "bad", k, "", str(r.get("status") or "incomplete"), body))
        elif k in filetools.NAMES:
            out.append('<div class="entry">' + file_html(e) + "</div>")
        elif k == "subagent":
            out.append('<div class="entry">' + subagent_html(e) + "</div>")
        elif k in ("subagent_jobs", "bash_jobs"):
            jobs = jobs_view(e["args"], e.get("result"), stopped=e.get("stopped", False))
            body = f'<pre class="out">{html.escape(jobs["output"])}</pre>'
            out.append(_tool("" if jobs["ok"] else "bad", k, jobs["action"], jobs["status"], body))
        elif k == "finish":
            cut = '<p class="note">… the rest of this reply was not kept in the log</p>' if e.get("partial") else ""
            out.append(f'<div class="entry done reply">{_md(e["summary"])}{cut}</div>')
        elif k == "edit" and e.get("viewed"):
            out.append('<div class="entry">' + _tool("", "View", viewed_note(e["viewed"]), "", "") + "</div>")
        elif k == "edit":
            who = "You edited the context" if e["you"] else "The model edited its context"
            out.append(f'<div class="note">✂ {who}: {html.escape(edit_note(e))}</div>')
        elif k in ("compaction", "compaction_failed"):
            out.append(f'<div class="note">{html.escape(compaction_note(e))}</div>')
        elif k == "interrupt":
            out.append('<div class="note">Interrupted</div>')
        elif k == "refusal":
            out.append('<div class="note">The model declined to continue</div>')
    stats = []
    ping = keepalive_usage(d, meta)
    if meta:
        inp = int(meta.get("input_tokens") or 0)
        cached = f"{100 * int(meta.get('cached_tokens') or 0) / inp:.0f}%" if inp else "–"
        label = "Root cost" if ping.get("pings") else "Cost"
        if cost_at_api_prices(meta):
            label += " at API prices"
        stats = [("Model calls", str(meta.get("model_calls", 0))), ("Tool calls", str(meta.get("tool_calls", 0))),
                 ("Input tokens", f"{inp:,}"), ("Cached", cached),
                 ("Output tokens", f"{int(meta.get('output_tokens') or 0):,}"), (label, root_cost_text(meta)),
                 ("Context edits", str(meta.get("transcript_edits", 0)))]
    if ping.get("pings"):
        api_prices = ping.get("cost_at_api_prices") is True
        label = "Keepalive cost at API prices" if api_prices else "Keepalive cost"
        price = usd_text(ping["cost_usd"], known=ping.get("cost_known") is True, at_api_prices=api_prices, precise=True)
        stats.append((f"{label} · {ping['pings']} ping{'s' if ping['pings'] != 1 else ''}", price))
    started = str(s.get("created") or "").replace("T", " ")[:16]
    head = (f'<header><h1>{html.escape(title)}</h1><div class="meta">{html.escape(str(cfg.get("model") or ""))} · '
            f'{html.escape(str(cfg.get("reasoning_effort") or ""))} · {html.escape(str(s.get("cwd") or ""))} · '
            f'started {html.escape(str(started))}</div></header>'
            + '<div class="stats">' + "".join(f'<div class="stat"><b>{html.escape(v)}</b>{html.escape(k)}</div>'
                                              for k, v in stats) + "</div>")
    return ("<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
            f"<title>{html.escape(title)} · Freehand</title><style>{CSS}</style></head><body><main>{head}"
            + "\n".join(out)
            + f"<footer>Exported from Freehand {__version__} on {time.strftime('%Y-%m-%d %H:%M')} · session "
              f"{html.escape(d.name)}</footer></main></body></html>\n")
