"""Output observers and session driver for freehand -p."""
from __future__ import annotations

import json
import os
import re
import threading
import unicodedata
from collections.abc import Iterator
from pathlib import Path
from typing import Any, TextIO

from freehand import __version__, export, hooks, session, usercommands
from freehand.runtime import filetools
from freehand.runtime.agent import COMMAND_TOOLS, HEADLESS_FAILURES, Agent, Cancelled, SessionBusy, SessionConfigError
from freehand.textutil import clean, compaction_note, duration, edit_note, kfmt, past_tense, status_text, viewed_note

JSON_SCHEMA = 1
BRANCH = " ├─ "
INDENT = " │    "
STOPPED = "[stopped]"
INTERRUPTED_SUMMARY = "interrupted by the user"


class JsonEvents:
    """`freehand -p --json`: one JSON object per line on stdout for what the agent does."""

    STREAM = {"response.output_text.delta": "text", "response.reasoning_summary_text.delta": "reasoning"}

    def __init__(self, out: TextIO) -> None:
        self.out = out
        self.lock = threading.Lock()

    def emit(self, obj: dict[str, Any]) -> None:
        with self.lock:
            self.out.write(json.dumps(obj, ensure_ascii=False) + "\n")
            self.out.flush()

    def __call__(self, kind: str, data: dict[str, Any]) -> None:
        if kind == "bash_job" or kind == "subagent_job" and (data.get("background") or data.get("batch_id")):
            self.emit({"type": kind, **data})
        elif kind == "stream":
            name = self.STREAM.get(data["event"])
            if name:
                self.emit({"type": name, "delta": data["data"].get("delta", "")})
        elif kind == "model_call":
            self.emit({"type": "model_call", "turn": data.get("turn")})
        elif kind == "tool_start":
            name, args = data["name"], data["args"]
            if name in filetools.NAMES:
                args = filetools.display_args(name, args)
            self.emit({"type": "tool_start", "name": name, "args": args, "call_id": data.get("call_id")})
        elif kind == "tool_end" and data["name"] in filetools.NAMES:
            view = export.file_view(data["name"], data.get("args"), data)
            self.emit({"type": "tool_end", "name": data["name"], "call_id": data.get("call_id"),
                       "result": view["summary"], **view})
        elif kind == "tool_end":
            result = data["summary"] if data["name"] == "session_history" else data["result"]
            self.emit({"type": "tool_end", "name": data["name"], "result": str(result),
                       "call_id": data.get("call_id")})
        elif kind == "transcript_edit":
            self.emit({"type": "context_edit", **{k: v for k, v in data.items()}})
        elif kind in ("retry", "transport_fallback", "compaction_start", "compaction", "compaction_failed",
                      "repetition_loop"):
            self.emit({"type": kind, **data})


def _inline(tokens: list[Any]) -> str:
    parts = []
    hrefs = []
    for token in tokens:
        if token.type in ("softbreak", "hardbreak"):
            parts.append("\n")
        elif token.type == "image":
            parts.append(_inline(token.children or []))
            parts.append(f" ({token.attrGet('src')})")
        elif token.type == "link_open":
            hrefs.append(token.attrGet("href"))
        elif token.type == "link_close":
            parts.append(f" ({hrefs.pop()})")
        else:
            parts.append(token.content)
    return "".join(parts)


def _width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text if not unicodedata.combining(c))


def _table(rows: list[list[str]]) -> Iterator[str]:
    # * A long cell may overflow its border without multiplying its width across every other row.
    widths = [min(120, max(map(_width, column))) for column in zip(*rows)]

    def border(chars: str) -> str:
        return chars[0] + chars[1].join("─" * (w + 2) for w in widths) + chars[2]

    yield border("┌┬┐")
    for index, row in enumerate(rows):
        if index:
            yield border("├┼┤")
        yield "│ " + " │ ".join(cell + " " * max(0, w - _width(cell)) for cell, w in zip(row, widths)) + " │"
    yield border("└┴┘")


def _reply_lines(tokens: list[Any]) -> Iterator[str]:
    counters: list[int | None] = []
    prefixes: list[str] = []
    rows: list[list[str]] | None = None

    def prefixed(line: str) -> str:
        # * A nested block can supply the first visible line for several enclosing items at once.
        prefix = "".join(prefixes)
        for index, marker in enumerate(prefixes):
            prefixes[index] = " " * len(marker)
        return prefix + line

    for token in tokens:
        kind = token.type
        if kind == "table_open":
            rows = []
        elif rows is not None:
            if kind == "tr_open":
                rows.append([])
            elif kind == "inline":
                rows[-1].append(clean(_inline(token.children or [])).expandtabs())
            elif kind == "table_close":
                for line in _table(rows):
                    yield prefixed(line)
                rows = None
        elif kind in ("bullet_list_open", "ordered_list_open"):
            counters.append(None if kind == "bullet_list_open" else int(token.attrs.get("start", 1)))
        elif kind in ("bullet_list_close", "ordered_list_close"):
            counters.pop()
        elif kind == "list_item_close":
            if prefixes[-1].strip():
                yield prefixed("").rstrip()
            prefixes.pop()
        elif kind == "list_item_open":
            number = counters[-1]
            prefixes.append("- " if number is None else f"{number}. ")
            if number is not None:
                counters[-1] = number + 1
        elif kind in ("inline", "fence", "code_block", "hr"):
            if kind == "inline":
                text = _inline(token.children or [])
            else:
                text = "---" if kind == "hr" else token.content.removesuffix("\n")
            for line in text.split("\n"):
                yield prefixed(line)


class PlainEvents:
    """Stream safe, unwrapped progress to stderr, keeping the final answer separate."""

    TITLE = re.compile(r"^\s*\*\*(.+?)\*\*\s*", re.S)
    QUOTE_PREFIX = re.compile(r" {0,3}>[ \t]?")
    LIST_PREFIX = r"(?: {0,3}(?:[-+*]|[0-9]{1,9}[.)])[ \t]{1,4}+)"
    MIXED_PREFIX = re.compile(r"[ \t0-9.+*>)-]++")
    FENCE = re.compile(r"(" + LIST_PREFIX + r"*+)([ \t]*)(`{3,}|~{3,})(.*)")
    FENCE_LINE = re.compile(r"([ \t]*)(.*)")

    def __init__(self, out: TextIO) -> None:
        self.out = out
        self.lock = threading.Lock()
        self.printed = False
        self.in_turn = False
        self.summary = ""
        self.partial = ""
        self.lines: list[str] = []
        self.parser = None
        self.fence: tuple[str, str, range] | None = None
        self.in_reply = False
        self.job_revisions: dict[str, int | None] = {}

    def _write(self, text: str, *, gap: bool = True) -> None:
        separator = (" │\n" if self.in_turn else "\n") if gap and self.printed else ""
        self.out.write(separator + clean(text) + "\n")
        self.out.flush()
        self.printed = True

    def _block(self) -> None:
        if not self.lines:
            return
        block = clean("\n".join(self.lines))
        self.lines.clear()
        if not block.strip():
            return
        if self.parser is None:
            self.parser = export.markdown_parser()
        lines = list(_reply_lines(self.parser.parse(block)))
        if lines:
            prefix = " │\n │  " if self.in_reply else BRANCH
            self._write(prefix + "\n │  ".join(lines), gap=not self.in_reply)
            self.in_reply = True

    def _text(self, delta: str) -> None:
        # * Keep the unfinished block private until a boundary. A retry replaces its partial reply.
        *lines, self.partial = (self.partial + delta).split("\n")
        for line in lines:
            if self.fence or line.strip():
                self.lines.append(line)
            else:
                self._block()
                continue
            text = clean(line)
            if self.fence is None:
                offset = 0
                while quote := self.QUOTE_PREFIX.match(text, offset):
                    offset = quote.end()
                match = self.FENCE.match(text, offset)
                mixed = match is None
                if mixed:
                    prefix = self.MIXED_PREFIX.match(text, offset)
                    if not prefix or not (match := self.FENCE.match(text, prefix.end())):
                        continue
                items, spaces, marker, tail = match.groups()
                if marker[0] == "`" and "`" in tail:
                    continue
                width = len((items + spaces).expandtabs(4))
                # * Nested quotes after list markers and partially consumed tabs obscure the closing column.
                if mixed or (offset and "\t" in text[:match.start(3)]):
                    columns = range(0)
                elif items and not spaces:
                    columns = range(width, width + 4)
                elif items or width > 3 or (width >= 2 and len(self.lines) > 1):
                    # * A possible list continuation gives us the opening column but not the list's base.
                    columns = range(width, width + 1)
                else:
                    columns = range(4)
                self.fence = marker, text[:offset].rstrip(" \t"), columns
            else:
                opening, prefix, columns = self.fence
                if not columns:
                    continue
                # * A shifted quote may leave a list. Extra markers after the opening prefix are literal.
                if not text.startswith(prefix):
                    self.fence = opening, prefix, range(0)
                    continue
                offset = len(prefix)
                if prefix and text.startswith((" ", "\t"), offset):
                    offset += 1
                spaces, content = self.FENCE_LINE.match(text, offset).groups()
                width = len(spaces.expandtabs(4))
                closer = content.startswith(opening) and not content.rstrip(" \t").rstrip(opening[0])
                if closer and prefix and "\t" in text[:offset + len(spaces)]:
                    self.fence = opening, prefix, range(0)
                elif closer and width in columns:
                    self.fence = None
                    self._block()
                elif (content and width < columns.start) or (closer and width <= columns.start + 3):
                    # * After a container break or an uncertain close, a later marker may open a new block.
                    self.fence = opening, prefix, range(0)

    def _close(self) -> None:
        if self.partial:
            self._text("\n")
        self._block()
        self.fence = None
        self.in_reply = False

    def _reasoning(self, interrupted: bool = False) -> None:
        summary, self.summary = self.summary.strip(), ""
        if summary:
            self._close()
            match = self.TITLE.match(summary)
            title = match.group(1).strip() if match else summary.splitlines()[0][:100]
            self._write(" ◇ " + (title if interrupted else past_tense(title)))

    def _retry(self, data: dict[str, Any], fallback: bool) -> None:
        streamed = bool(self.partial or self.lines or self.in_reply)
        self.partial = self.summary = ""
        self.lines.clear()
        self.fence = None
        self.in_reply = False
        detail = f": {data['detail']}" if data.get("detail") else ""
        if fallback:
            text = f"{data['message']}{detail}"
        else:
            attempt, maximum = data.get("attempt", 1), data.get("max_retries")
            count = f"retry {attempt}/{maximum}" if maximum is not None else f"attempt {attempt + 1}"
            text = f"⚠ {data.get('reason')}{detail}; retrying in {data.get('wait_s', 0):.1f}s ({count})"
        self._write("  " + text)
        if streamed:
            self._write("  The reply was cut off; it starts again below.")

    def _tool_start(self, name: str, args: dict[str, Any]) -> None:
        # * A file or child has one complete receipt when it finishes, without a duplicate pending line.
        if name in filetools.NAMES or name == "subagent":
            return
        if name in COMMAND_TOOLS:
            parts = clean(args.get("command", "")).strip().splitlines() or [""]
            title = "$ " + parts[0]
            if len(parts) > 1:
                title += f" +{len(parts) - 1} line{'s' if len(parts) > 2 else ''}"
            if args.get("timeout_s"):
                try:
                    title += " · timeout " + duration(float(args["timeout_s"]))
                except (TypeError, ValueError, OverflowError):
                    pass
        else:
            title = f"{name}({json.dumps(args, ensure_ascii=False)})"
        self._write(BRANCH + title)

    def _child(self, view: dict[str, Any], *, prompt: bool) -> None:
        title = f"{view['description'] or 'Subagent'}  {view['mode']}  {view['badge_model']}"
        if view["status_line"]:
            title += "  " + view["status_line"]
        lines = export.subagent_detail_lines(view, prompt=prompt, summary_limit=None)
        self._write(BRANCH + title + "".join("\n" + INDENT + line for line in lines), gap=prompt)

    def _job(self, job: dict[str, Any]) -> None:
        key, revision = job["job_id"], job.get("revision", 0)
        terminal = job.get("state") == "terminal"
        previous = self.job_revisions.get(key, -1)
        if previous is None or (not terminal and revision <= previous):
            return
        self._child(export.job_view(job), prompt=False)
        self.job_revisions[key] = None if terminal else revision

    def _tool_end(self, data: dict[str, Any]) -> None:
        name, args = data["name"], data["args"]
        result = data.get("result")
        if name in filetools.NAMES:
            view = export.file_view(name, args, data)
            error = "\n" + INDENT + view["error"][:500] if view["error"] else ""
            self._write(BRANCH + export.file_caption(view) + "  " + export.file_status(view) + error)
        elif name == "subagent":
            stopped = result == STOPPED
            view = export.subagent_view(args, None if stopped else result, stopped=stopped, usage=data.get("usage"))
            self._child(view, prompt=True)
        elif name in ("subagent_jobs", "bash_jobs"):
            stopped = result == STOPPED
            jobs = export.jobs_view(args, None if stopped else result, stopped=stopped)
            output = "\n  " + jobs["output"] if jobs["output"] else ""
            self._write(f"  {name} · {jobs['action']} · {jobs['status']}{output}", gap=False)
        else:
            if name in COMMAND_TOOLS:
                body, ok, status = export.bash_parts(STOPPED if data.get("cancelled") else str(result))
                lines = body.rstrip("\n").splitlines() or ["(no output)"]
                if len(lines) > 6:
                    lines = lines[:3] + [f"… +{len(lines) - 5} lines"] + lines[-2:]
                if not ok and status:
                    lines.append(status)
            else:
                text = data["summary"] if name in ("todo", "session_history") else result
                lines = clean(text).splitlines()[:4 if name in ("view_image", "checkpoint", "todo") else 3]
            self._write("\n".join(INDENT + line for line in lines), gap=False)

    def _edit(self, data: dict[str, Any]) -> None:
        if data.get("viewed"):
            before, after = int(data.get("tokens_before") or 0), data.get("tokens_after_est")
            text = "◉ Viewed " + viewed_note(data["viewed"])
            if before and after is not None:
                text += f"  ≈{'+' if after >= before else '-'}{kfmt(abs(after - before))} tokens"
            self._write(BRANCH + text)
        else:
            edited = data.get("when") == "between turns"
            who = "You edited the context" if edited else "The model edited its own context"
            self._write(f" ◆ {who} · {edit_note(data)}")

    def __call__(self, kind: str, data: dict[str, Any]) -> None:
        with self.lock:
            if kind == "stream":
                event = data["event"]
                delta = data["data"].get("delta", "")
                if event == "response.output_text.delta":
                    self._reasoning()
                    self._text(delta)
                elif event == "response.reasoning_summary_text.delta":
                    self.summary += delta
                elif event == "response.reasoning_summary_part.added":
                    self._reasoning()
                elif event in ("response.output_item.done", "response.completed"):
                    self._reasoning()
                    self._close()
            elif kind == "model_call":
                self._reasoning()
                self.in_reply = False
            elif kind in ("retry", "transport_fallback"):
                self._retry(data, kind == "transport_fallback")
            elif kind == "tool_start":
                self._reasoning()
                self._close()
                self._tool_start(data["name"], data["args"])
            elif kind == "tool_end":
                self._tool_end(data)
            elif kind == "subagent_job" and (data.get("background") or data.get("batch_id")):
                self._job(data)
            elif kind in ("compaction", "compaction_failed"):
                self._close()
                self._write("  " + compaction_note(data))
            elif kind == "transcript_edit":
                self._close()
                self._edit(data)
            elif kind == "delivered":
                self._close()
                display = data.get("display")
                text = display if isinstance(display, str) else export.without_skills(str(data.get("text", "")))
                lines = text.splitlines()
                if len(lines) > 12:
                    lines = lines[:6] + [f"… {len(lines) - 9} more lines"] + lines[-3:]
                self._write(" › " + "\n   ".join(lines))
                self.in_turn = True

    def finish(self, receipt: str = "", *, interrupted: bool = False) -> None:
        with self.lock:
            self._reasoning(interrupted)
            self._close()
            if receipt:
                self._write(receipt)


def run_headless(session_dir: Path, *, stderr: TextIO, json_out: TextIO | None = None,
                 message: str | None = None, overrides: dict[str, Any] | None = None,
                 task_display: str | None = None, preamble: dict[str, Any] | None = None) -> tuple[int, str]:
    """Run a session without the interface. A new one works on its task.md; with *message* an earlier one gets that
    as its next message (*overrides*: the model and effort for this run) and ends when the model replies."""
    agent = Agent(session_dir)
    agent.log_to_stderr = False
    renderer = JsonEvents(json_out) if json_out is not None else PlainEvents(stderr)
    agent.observer = renderer
    progress_finished = False

    def stopped() -> None:
        # * Only run() and submit() know when this turn owns the current transcript and the lease.
        nonlocal progress_finished
        if isinstance(renderer, PlainEvents):
            renderer.finish(interrupted=True)
            progress_finished = True
        agent.interrupted()
        agent.finish("interrupted", INTERRUPTED_SUMMARY)

    try:
        if isinstance(renderer, JsonEvents):
            renderer.emit({"type": "session", "schema": JSON_SCHEMA, "id": session_dir.name, "path": str(session_dir),
                           "version": __version__, "resumed": message is not None})
        agent.load_config(require_snapshot=True)
        agent.ensure_route_policy()
        if (os.name == "nt" and agent.cfg["bash_jobs"]["enabled"]
                and threading.current_thread() is threading.main_thread()):
            from freehand.runtime import winprocess
            winprocess.enable_cli_interrupt()
        workdir = Path(agent.cfg.get("workdir") or Path.cwd())
        hooks.attach(agent, session_dir, workdir)
        if message is None:
            rc = agent.run(on_cancel=stopped, task_display=task_display, preamble=preamble)
            status, summary = str(agent.meta["status"]), agent.meta.get("finish_summary")
        else:
            with agent.submission(cold_start=True):
                # * Synchronization under the lease can reload the saved route. Overrides last only for this run.
                if overrides:
                    agent.cfg.update(overrides)
                    session.apply_chat_overrides(agent.cfg, overrides)
                agent.ensure_route_policy()
                if problem := session.credentials_problem(agent.cfg):
                    raise SessionConfigError(problem)
                trusted = agent.cfg.get("project_instructions", True) is not False
                original = message
                preamble = {}
                message = usercommands.expand_headless(workdir, message, trusted, preamble=preamble)
                status, summary = agent.submit(message, on_cancel=stopped, interactive=False,
                                               display=original, source=original, preamble=preamble)
            if status == "done":
                status = "replied"
            rc = 1 if status in HEADLESS_FAILURES else 0
    except (SessionBusy, SessionConfigError) as exc:
        print(clean(exc), file=stderr, flush=True)
        if isinstance(renderer, JsonEvents):
            renderer.emit({"type": "result", "status": "error", "summary": str(exc), "session": str(session_dir)})
        return 2, ""
    except (Cancelled, KeyboardInterrupt):
        if isinstance(renderer, PlainEvents):
            if not progress_finished:
                renderer.finish(interrupted=True)
            return 130, ""
        # * On startup the metadata can still describe another turn. The relay needs this invocation's result.
        rc, status, summary = 130, "interrupted", INTERRUPTED_SUMMARY
    meta = agent.meta
    if isinstance(renderer, JsonEvents):
        renderer.emit({"type": "result", "status": status, "summary": summary,
                       **(agent._turn_error if status == "error" else {}),
                       "session": str(session_dir), "model": agent.cfg.get("model"),
                       "usage": {k: meta.get(k) for k in ("model_calls", "tool_calls", "input_tokens", "cached_tokens",
                                                          "cache_write_tokens", "output_tokens", "reasoning_tokens",
                                                          "cost_usd", "cost_known")}})
        return rc, ""
    renderer.finish(f"{status_text(agent)} · {status} · session {session_dir}")
    return rc, str(summary or "")
