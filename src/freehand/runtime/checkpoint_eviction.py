"""Retire selected report bodies even inside the checkpoint's recent-turn window."""
from __future__ import annotations

import json
from collections import defaultdict
from itertools import chain
from typing import Any

if __package__:
    from . import compaction, history_reports, session_history, todotool
else:
    import compaction
    import history_reports
    import session_history
    import todotool


def _assistant(history: list[dict[str, Any]], selected: dict[int, dict[str, Any]], entries: list[session_history.Entry],
               users: dict[int, str], targets: set[str]) -> None:
    """Match exact replies within a delivery, counting repeated replies separately across tool exchanges."""
    originals = defaultdict(list)
    steering = set()
    anchor = None
    for event in entries:
        if isinstance(event, history_reports.Report):
            continue
        if event["kind"] == "user":
            if event.get("steered"):
                steering.add(event["msg_id"])
            else:
                anchor = event["msg_id"]
        elif event["kind"] == "assistant" and isinstance(event.get("text"), str):
            originals[anchor, event["text"]].append(event["msg_id"])

    # * Responses can split one answer around reasoning, function calls and live steering. A conversion to
    # * Chat can join its text with a tool call. Neither form can use provider IDs as durable message IDs.
    spans = defaultdict(list)
    anchor = None
    group = []
    # * Count the original boundaries even when compact also removes a previous checkpoint exchange.
    for i, item in chain(enumerate(history), [(-1, {})]):
        if item.get("role") == "assistant":
            if compaction.text(item.get("content")):
                group.append(i)
            continue
        if item.get("type") in ("function_call", "reasoning") or users.get(i) in steering:
            continue
        if group:
            text = "".join(compaction.text(history[j]["content"]) for j in group)
            spans[anchor, text].append(group)
            group = []
        if i in users:
            anchor = users[i]

    for key, ids in originals.items():
        if not targets.intersection(ids):
            continue
        copies = spans.get(key, [])
        if not copies:
            # * An earlier compact can leave adjacent assistant messages after removing the pair between
            # * them. A literal item is still separable. Never guess a boundary inside a merged Chat string.
            adjacent = [g for (user, text), groups in spans.items() if user == key[0] and key[1] in text
                        for g in groups if any(i in selected for i in g)]
            if adjacent:
                copies = [[i] for g in adjacent for i in g if compaction.text(history[i]["content"]) == key[1]]
                if not copies:
                    raise ValueError("cannot separate a merged assistant report in the recent history")
        if not copies:
            # * A legacy turn without a bound user ID can still prove one unique verbatim answer.
            copies = spans.get((None, key[1]), [])
            if not copies:
                continue
            if sum(len(v) for (_, body), v in originals.items() if body == key[1]) != len(ids):
                raise ValueError("ambiguous legacy assistant report")
        if len(copies) != len(ids) and any(i in selected for group in copies for i in group):
            raise ValueError("ambiguous repeated assistant report")
        for ref, indices in zip(ids, copies):
            if ref not in targets:
                continue
            for index in indices:
                if index not in selected:
                    continue
                item = selected[index]
                if item.get("tool_calls"):
                    selected[index] = {**item, "content": ""}
                else:
                    del selected[index]


def _tool_results(selected: dict[int, dict[str, Any]], reports: list[history_reports.Report],
                  targets: set[str]) -> None:
    """Keep paired calls and other panel members. Replace only bound answers and replayed history pages."""
    jobs = {report.end["job_id"]: report.end["msg_id"] for report in reports}
    legacy = {(r.launch["parent_call_id"], r.end["result"].get("artifact")): r.end["msg_id"] for r in reports
              if "job_id" not in r.end["result"] and isinstance(r.end["result"].get("artifact"), str)}
    pending = {}
    for index, item in selected.items():
        if item.get("type") == "function_call":
            pending[item["call_id"]] = item.get("name")
        for call in item.get("tool_calls") or []:
            pending[call["id"]] = (call.get("function") or {}).get("name")
        if item.get("type") != "function_call_output" and item.get("role") != "tool":
            continue
        key = item.get("call_id", item.get("tool_call_id"))
        tool = pending.pop(key, None)
        if tool != "session_history" and (not reports or tool not in ("subagent", "subagent_jobs")):
            continue
        field = "output" if item.get("type") == "function_call_output" else "content"
        raw = item.get(field)
        if not isinstance(raw, str) or not raw.lstrip().startswith("{"):
            continue
        data = json.loads(raw, object_pairs_hook=todotool.unique_fields)
        changed = False
        groups = ("messages",) if tool == "session_history" else ("results", "completed")
        rows = [data] if tool == "subagent" else []
        for name in groups:
            if isinstance(data.get(name), list):
                rows.extend(data[name])
        for row in rows:
            if not isinstance(row, dict):
                continue
            if tool == "session_history":
                if row.get("msg_id") not in targets or "text" not in row:
                    continue
                ref = row["msg_id"]
            else:
                ref = jobs.get(row.get("job_id")) or legacy.get((key, row.get("artifact")))
                if not ref or "summary" not in row:
                    continue
            row.clear()
            row["msg_id"] = ref
            changed = True
        if changed:
            selected[index] = {**item, field: json.dumps(data, ensure_ascii=False, separators=(",", ":"))}


def retire(history: list[dict[str, Any]], selected: dict[int, dict[str, Any]], entries: list[session_history.Entry],
           users: dict[int, str], reports: set[str], folds: set[str]) -> None:
    children = [e for e in entries if isinstance(e, history_reports.Report) and e.end["msg_id"] in reports]
    if len(children) != len(reports):
        _assistant(history, selected, entries, users, reports)
    _tool_results(selected, children, reports | folds)
