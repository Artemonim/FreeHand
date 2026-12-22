"""Shared observation helpers for R.5b history, report and image contract tests."""
from __future__ import annotations

import hashlib
import json

from edit_helpers import decoded_image_bytes
from r5b_helpers import item_text, last_tool_result, reply, request_items, tool_call


def replay_items(provider, body, anchor=None):
    """Return (caption, decoded bytes) for session_history image deliveries in one provider request."""
    rows = []
    for item in request_items(provider, body):
        if item.get("role") != "user":
            continue
        text = item_text(item).strip()
        if not text.startswith("[harness] session_history "):
            continue
        if anchor is not None and not text.startswith(f"[harness] session_history {anchor} "):
            continue
        content = item.get("content")
        rows.append((text, decoded_image_bytes(content if isinstance(content, list) else [])))
    return rows


def stored_webp_files(root):
    folder = root / "images"
    return sorted(path for path in folder.glob("*.webp")) if folder.is_dir() else []


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def submit_history(agent, srv, provider, requests, text="history round"):
    """Run real session_history tool calls in one turn and return each parsed provider result."""
    payloads = []
    entries = []
    for index, args in enumerate(requests):
        def make(index=index, args=args):
            def run(body):
                if index:
                    payloads.append(json.loads(last_tool_result(provider, body)))
                return tool_call(provider, "session_history", index + 1, **args)
            return run
        entries.append(make())

    def final(body):
        payloads.append(json.loads(last_tool_result(provider, body)))
        return reply(provider, "history done")

    entries.append(final)
    srv.script.extend(entries)
    assert agent.submit(text) == ("replied", "history done")
    return payloads


def bash_job_records(root, owner, job_id, msg_id, tail, *, turn=1, started_at=1000.0):
    """Measured running and terminal bash_job records for an already verified session."""
    common = dict(job_id=job_id, session_id=owner, session_root=str(root), parent_call_id="call_bash_1",
                  parent_turn=turn, tool="bash", command="echo " + tail, description="Tail job", cwd=str(root),
                  pid=4242, started_at=started_at, log_path=str(root / "bash_jobs" / job_id / "output.log"))
    running = {"ts": started_at, "turn": turn, "kind": "bash_job", **common, "finished_at": None,
               "state": "running", "status": "running", "exit_code": None, "duration_s": 0.0,
               "bytes_written": 0, "reason": None, "revision": 1}
    terminal = {"ts": started_at + 1.0, "turn": turn, "kind": "bash_job", "msg_id": msg_id, **common,
                "finished_at": started_at + 1.0, "state": "terminal", "status": "ok", "exit_code": 0,
                "duration_s": 1.0, "tail": tail, "truncated": False, "bytes_written": len(tail),
                "reason": None, "revision": 2}
    return running, terminal


def append_journal(root, records):
    path = root / "log" / "journal.jsonl"
    with path.open("a", encoding="utf-8") as stream:
        for record in records:
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")
