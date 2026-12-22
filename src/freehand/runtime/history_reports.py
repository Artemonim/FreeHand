"""Resolve terminal reports at their launch positions, without importing jobs or following recorded paths."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

if __package__:
    from . import atomicfile, bash_jobs, message_ids, subagent
else:
    import atomicfile
    import bash_jobs
    import message_ids
    import subagent


JOB = re.compile(r"job_[0-9a-f]{32}")
BATCH = re.compile(r"batch_[0-9a-f]{32}")
_BINDING = ("job_id", "index", "batch_id", "parent_turn", "parent_call_id", "call_id", "route", "mode", "cwd")


def _document(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_bytes())
    if not isinstance(data, dict):
        raise ValueError("invalid report metadata")
    return data


def session_owner(root: Path) -> str | None:
    """Missing ownership evidence excludes command output without blocking a journal copy."""
    try:
        owner = _document(root / ".state" / "meta.json").get("session_id")
    except (OSError, ValueError, RecursionError):
        return None
    return owner if isinstance(owner, str) and owner.strip() else None


@dataclass
class Report:
    """One invocation, including a distinct job for every repeated route and resume."""

    launch: dict[str, Any]
    end: dict[str, Any]
    receipt_id: str | None = None
    inherited: bool = False
    copy_sha: str | None = None

    def _local(self, root: Path, result: dict[str, Any]) -> bytes:
        start = self.launch
        directory = start.get("artifact_dir")
        name = subagent._safe_id(start["call_id"])
        if (not isinstance(directory, str)
                or not re.fullmatch(re.escape(name) + r"(?:-[a-f0-9]{32})?", directory)):
            raise ValueError("unverified report owner")
        folder = root.resolve() / "subagents" / directory
        output = folder / "output.txt"
        meta = folder / "meta.json"
        if result.get("artifact") != str(output) or result.get("metadata") != str(meta):
            raise ValueError("unverified report location")
        raw = _output(output, result["answer_chars"])
        if "output_sha256" in self.end:
            if hashlib.sha256(raw).hexdigest() != self.end["output_sha256"]:
                raise ValueError("report digest mismatch")
            return raw

        # * Older foreground terminals omit the session and single results omit job_id. The queued record
        # * and completed metadata bind both. A truncated preview cannot authenticate the rest of the file.
        saved = _document(meta)
        if (saved.get("session_id") != start["session_id"] or saved.get("status") != "ok"
                or saved.get("result") != result
                or any(saved.get(key) != start.get(key) for key in _BINDING)):
            raise ValueError("unverified legacy report")
        expected = result.get("summary")
        if result.get("summary_truncated") is True:
            path = next((p for p in (folder / "report.json", folder / "report-retry.json")
                         if str(p) == result.get("report")), None)
            if path is None:
                raise ValueError("missing legacy report")
            report = _document(path)
            if (report.get("status") != "ok" or report.get("model_check") == "mismatch"
                    or any(report.get(key) != start.get(key) for key in ("provider", "model", "cwd"))):
                raise ValueError("unverified legacy answer")
            expected = subagent._report_answer(report, provider=start["provider"], success=True)
        if not isinstance(expected, str) or raw != expected.encode("utf-8"):
            raise ValueError("legacy report mismatch")
        return raw

    def read(self, root: Path) -> str:
        result = self.end.get("result")
        if (not isinstance(result, dict) or self.end.get("status") != "ok" or result.get("status") != "ok"
                or type(result.get("answer_chars")) is not int or result["answer_chars"] < 0
                or type(result.get("exit_code")) is not int or result["exit_code"]
                or result.get("model_check") == "mismatch"
                or result.get("job_id", self.end["job_id"]) != self.end["job_id"]
                or any(self.launch.get(k) != result.get(k) for k in ("provider", "model", "route", "mode", "cwd"))):
            raise ValueError("no confirmed answer")
        if self.end.get("background") or self.end.get("batch_id"):
            if any(result.get(key) != self.end.get(key) for key in ("job_id", "batch_id", "index")):
                raise ValueError("mismatched child result")
        if self.inherited:
            if not self.copy_sha:
                raise ValueError("report not inherited")
            raw = _output(root / "subagents" / (self.end["job_id"] + ".txt"), result["answer_chars"])
            if (hashlib.sha256(raw).hexdigest() != self.copy_sha
                    or self.end.get("output_sha256", self.copy_sha) != self.copy_sha):
                raise ValueError("inherited report mismatch")
        else:
            raw = self._local(root, result)
        text = raw.decode("utf-8")
        if len(text) != result["answer_chars"]:
            raise ValueError("invalid answer length")
        return text


def _output(path: Path, chars: int) -> bytes:
    # * Reject an unrelated oversized file before allocating its contents. UTF-8 uses one to four bytes per scalar.
    if not chars <= path.stat().st_size <= 4 * chars:
        raise ValueError("invalid report size")
    return path.read_bytes()


def messages(root: Path, *, snapshot: Path | None = None,
             rewind_users: int | None = None) -> list[dict[str, Any] | Report]:
    """Keep the queue slot through rewinds. A late completion belongs to the launch, even across user turns."""
    parents: dict[tuple[int, str], list[str]] = {}
    pending = {}
    commands = {}
    tails = {}
    segment_owners: list[str | None] = []
    reports: dict[str, Report] = {}
    inherited = set()
    copies = {}
    reports_only = snapshot is not None

    def select(event: dict[str, Any]) -> bool:
        nonlocal copies
        kind = event["kind"]
        if kind in ("rewind", "fork"):
            parents.clear()
            pending.clear()
            if kind == "fork":
                inherited.update(reports)
                # * Each fork closes just its source segment, even when its owner is unknown.
                source = event.get("session_id")
                segment_owners.append(source if isinstance(source, str) and source.strip() else None)
                commands.clear()
                copies = event.get("reports", {})
                if not isinstance(copies, dict):
                    copies = {}
            return False
        if kind == "bash_job":
            key = event.get("job_id")
            if not isinstance(key, str) or not bash_jobs.JOB_ID.fullmatch(key):
                return False
            segment = len(segment_owners)
            if event.get("state") == "running":
                if (event.get("status") != "running" or key in commands or (segment, key) in tails
                        or event.get("tool") not in ("bash", "powershell", "cmd")
                        or not isinstance(event.get("session_id"), str) or not event["session_id"]
                        or not isinstance(event.get("parent_call_id"), str) or not event["parent_call_id"]
                        or type(event.get("parent_turn")) is not int or event["parent_turn"] != event.get("turn")):
                    return False
                event["_segment"] = segment
                commands[key] = event
                return True
            if event.get("state") == "terminal" and (launch := commands.pop(key, None)):
                binding = ("session_id", "session_root", "parent_turn", "parent_call_id", "tool", "started_at",
                           "pid", "command")
                if (event.get("status") in ("ok", "error", "cancelled") and isinstance(event.get("tail"), str)
                        and all(event.get(k) == launch.get(k) for k in binding)):
                    tails[segment, key] = launch, {k: event[k] for k in ("kind", "msg_id", "tool", "tail")}
            return False
        if (event.get("tool") == "subagent" and isinstance(event.get("call_id"), str)
                and type(event.get("turn")) is int):
            pair = event["turn"], event["call_id"]
            if kind == "tool_call":
                parents[pair] = []
            elif kind == "tool_result":
                jobs = parents.pop(pair, [])
                # * A synchronous result has a second journal ID. Resolve either ID to the same answer(s)
                # * without indexing a duplicate preview or interpreting a background start as completion.
                if jobs and all(j in reports and reports[j].end.get("background") is False for j in jobs):
                    for job in jobs:
                        reports[job].receipt_id = event["msg_id"]
                    return False
        if kind != "subagent_job":
            if event.get("tool") in ("subagent", "subagent_jobs") and isinstance(event.get("result"), dict):
                fields = ("status", "count", "batch_id", "job_id")
                event["result"] = {k: v for k, v in event["result"].items() if k in fields}
            return not reports_only and event.get("tool") != "session_history"
        key = event.get("job_id")
        if not isinstance(key, str) or not JOB.fullmatch(key):
            return False
        if event.get("state") == "queued":
            # * A queued sibling may move to background before launch. Only the initial slot counts.
            if key in pending:
                return False
            batch = event.get("batch_id")
            parent = event.get("parent_call_id")
            if (not isinstance(parent, str) or type(event.get("parent_turn")) is not int
                    or (event["parent_turn"], parent) not in parents or key in reports
                    or type(event.get("index")) is not int or not 0 <= event["index"] < 16
                    or not isinstance(event.get("route"), str) or not 1 <= len(event["route"]) <= 128
                    or (batch is not None and (not isinstance(batch, str) or not BATCH.fullmatch(batch)))
                    or event.get("call_id") != (key if batch else parent)):
                return False
            pending[key] = event
            parents[event["parent_turn"], parent].append(key)
            return True
        if event.get("state") == "terminal" and (launch := pending.pop(key, None)):
            owner = launch.get("session_id")
            if (isinstance(owner, str) and owner and event.get("session_id", owner) == owner
                    and ("output_sha256" not in event or "session_id" in event)
                    and type(event.get("index")) is int and type(event.get("background")) is bool
                    and isinstance(event.get("status"), str) and len(event["status"]) <= 32
                    and all(event.get(k) == launch.get(k) for k in _BINDING)):
                if "output_sha256" in event and isinstance(event.get("result"), dict):
                    # * Only the pre-digest format needs the original preview as corroborating evidence.
                    event["result"].pop("summary", None)
                reports[key] = Report(launch, event)
        return False

    kinds = ("tool_call",) if reports_only else (*message_ids.KINDS, "bash_job")
    path = (snapshot or root) / "log" / "journal.jsonl"
    events = message_ids.visible_records(path, (*kinds, "subagent_job", "fork", "rewind"),
                                         select=select, rewind_users=rewind_users, strict_rewinds=not reports_only)
    visible = []
    segment_owners.append(session_owner(root) if tails else None)
    owner = None
    first = True
    for event in events:
        if event["kind"] == "user" and not event.get("queued") and not event.get("context_only"):
            event["_first_turn"] = first
            first = False
        if event["kind"] == "subagent_job" and event["job_id"] not in inherited:
            if owner is None:
                try:
                    owner = _document(root / ".state" / "meta.json").get("session_id") or ""
                except (OSError, ValueError, RecursionError):
                    # * Unverifiable jobs cannot hide independent user or assistant messages.
                    owner = ""
            if owner != event.get("session_id"):
                continue
        if event["kind"] == "bash_job":
            # * Only a surviving launch can expose a tail, even when completion follows a later turn.
            segment = event["_segment"]
            tail = tails.get((segment, event["job_id"]))
            if tail and tail[0] is event and segment_owners[segment] == event["session_id"]:
                visible.append(tail[1])
        elif event["kind"] != "subagent_job":
            visible.append(event)
        elif (report := reports.get(event["job_id"])) and report.launch is event:
            if event["job_id"] in inherited:
                report.inherited = True
                report.copy_sha = copies.get(report.end["msg_id"])
            visible.append(report)
    return visible


def copy_reports(source: Path, target: Path, rewind_users: int | None) -> dict[str, str]:
    """Copy only verified answers from the exact journal snapshot, never logs, prompts, jobs or resume bindings."""
    bindings = {}
    for report in messages(source, snapshot=target, rewind_users=rewind_users):
        if not isinstance(report, Report) or report.end.get("status") != "ok":
            continue
        try:
            raw = report.read(source).encode("utf-8")
        except (OSError, ValueError, RecursionError):
            # * A missing or corrupt source remains unavailable on the branch. Never fall back to a parent path.
            continue
        # * Files at the top level cannot be mistaken for a worker with a missing running marker.
        folder = target / "subagents"
        folder.mkdir(exist_ok=True)
        atomicfile.write_bytes(folder / (report.end["job_id"] + ".txt"), raw)
        bindings[report.end["msg_id"]] = hashlib.sha256(raw).hexdigest()
    return bindings
