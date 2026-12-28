"""Machine-readable JSON Schemas for existing REST payloads and the multiplexed SSE envelope.

Every public schema is a standalone JSON Schema draft 2020-12 document made of plain JSON-serializable Python
data with local `#/$defs/...` references only. This module uses the standard library only and never imports
`freehand.server`, `freehand.control` or `freehand.workbench`.
"""
from __future__ import annotations

import copy
from typing import Any

DRAFT_2020_12 = "https://json-schema.org/draft/2020-12/schema"
REF_PREFIX = "#/$defs/"


def _ref(name: str) -> dict[str, str]:
    return {"$ref": REF_PREFIX + name}


def _str(**extra: Any) -> dict[str, Any]:
    return {"type": "string", **extra}


def _int(**extra: Any) -> dict[str, Any]:
    return {"type": "integer", **extra}


def _num(**extra: Any) -> dict[str, Any]:
    return {"type": "number", **extra}


def _bool() -> dict[str, bool]:
    return {"type": "boolean"}


def _nullable(*types: str) -> dict[str, Any]:
    return {"type": [*types, "null"]}


def _array(items: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {"type": "array", "items": items, **extra}


def _tool_state_props() -> dict[str, Any]:
    """Optional journal state fields shared by timeline tool entries."""
    return {
        "active": _bool(),
        "inherited": _bool(),
        "call_id": _str(),
        "started_at": _nullable("number"),
    }


def _timeline_variants() -> list[dict[str, Any]]:
    """Every timeline event shape emitted by `api.events.history`."""
    tool_state = _tool_state_props()
    file_names = ["write_file", "edit_file"]
    command_names = ["bash", "powershell", "cmd", "apply_patch", "view_image", "checkpoint", "todo", "session_history"]
    return [
        {
            "type": "object",
            "required": ["type", "text", "queued", "images", "at", "pictures"],
            "properties": {
                "type": {"const": "user"},
                "text": _str(),
                "queued": _bool(),
                "images": _int(minimum=0),
                "at": _nullable("number"),
                "pictures": _array(_str()),
                "n": _int(minimum=0),
            },
        },
        {
            "type": "object",
            "required": ["type", "text"],
            "properties": {"type": {"const": "shared"}, "text": _str()},
        },
        {
            "type": "object",
            "required": ["type", "text", "at"],
            "properties": {
                "type": {"const": "assistant"},
                "text": _str(),
                "at": _nullable("number"),
                "cut": _bool(),
            },
        },
        {
            "type": "object",
            "required": ["type", "text", "at"],
            "properties": {"type": {"const": "thought"}, "text": _str(), "at": _nullable("number")},
        },
        {
            "type": "object",
            "required": ["type", "summary", "at"],
            "properties": {"type": {"const": "finish"}, "summary": _str(), "at": _nullable("number")},
        },
        {
            "type": "object",
            "additionalProperties": False,
            "required": ["type", "viewed", "note"],
            "properties": {"type": {"const": "context_edit"}, "viewed": {"const": True}, "note": _str()},
        },
        {
            "type": "object",
            "additionalProperties": False,
            "required": ["type", "you", "note", "tokens_before", "tokens_after"],
            "properties": {
                "type": {"const": "context_edit"},
                "you": _bool(),
                "note": _str(),
                "tokens_before": _nullable("integer"),
                "tokens_after": _nullable("integer"),
            },
        },
        {
            "type": "object",
            "required": ["type", "note"],
            "properties": {"type": {"const": "compaction"}, "note": _str()},
        },
        {
            "type": "object",
            "required": ["type", "at"],
            "properties": {"type": {"const": "interrupt"}, "at": _nullable("number")},
        },
        {
            "type": "object",
            "required": ["type", "status", "summary"],
            "properties": {
                "type": {"const": "turn_end"},
                "retry_id": _str(),
                "status": _nullable("string"),
                "summary": _nullable("string"),
                "at": _nullable("number"),
            },
        },
        {
            "type": "object",
            "required": ["type", "files", "commit", "to"],
            "properties": {
                "type": {"const": "changes"},
                "files": _array(_ref("changed_file")),
                "commit": _nullable("string"),
                "to": _nullable("string"),
            },
        },
        {
            "type": "object",
            "required": ["type", "name", "args", "done", "at", "path", "description", "status", "ok", "error",
                         "summary", "diff"],
            "properties": {
                "type": {"const": "tool"},
                "name": _str(enum=file_names),
                "args": {"type": "object"},
                "done": _bool(),
                "at": _nullable("number"),
                "path": _str(),
                "description": _str(),
                "status": _str(enum=["ok", "error", "cancelled", "incomplete"]),
                "ok": _bool(),
                "error": _str(),
                "summary": _str(),
                "diff": _str(),
                "added": _int(),
                "removed": _int(),
                "bytes": _int(),
                "lines": _int(),
                "edit_count": _int(),
                "mode": _str(enum=["append", "overwrite"]),
                "created": _bool(),
                **tool_state,
            },
        },
        {
            "type": "object",
            "required": ["type", "name", "args", "done", "ok", "status", "output", "subagent", "at",
                         "parent_turn", "jobs"],
            "properties": {
                "type": {"const": "tool"},
                "name": {"const": "subagent"},
                "args": {"type": "object"},
                "done": _bool(),
                "ok": _bool(),
                "status": _str(),
                "output": _str(),
                "subagent": _ref("subagent_card"),
                "at": _nullable("number"),
                "parent_turn": _nullable("integer"),
                "jobs": _array(_ref("subagent_job")),
                **tool_state,
            },
        },
        {
            "type": "object",
            "required": ["type", "name", "args", "done", "at", "action", "status", "ok", "output"],
            "properties": {
                "type": {"const": "tool"},
                "name": _str(enum=["subagent_jobs", "bash_jobs"]),
                "args": {"type": "object"},
                "done": _bool(),
                "at": _nullable("number"),
                "action": _str(),
                "status": _str(),
                "ok": _bool(),
                "output": _str(),
                **tool_state,
            },
        },
        {
            "type": "object",
            "required": ["type", "name", "args", "done", "ok", "status", "at"],
            "properties": {
                "type": {"const": "tool"},
                "name": _str(enum=command_names),
                "args": {"type": "object"},
                "done": _bool(),
                "ok": _bool(),
                "status": _nullable("string"),
                "at": _nullable("number"),
                "output": _str(),
                "bash_job": _ref("bash_job"),
                **tool_state,
            },
        },
    ]


def _pool() -> dict[str, dict[str, Any]]:
    """Return every reusable definition by local name."""
    defs: dict[str, dict[str, Any]] = {}

    defs["project"] = {
        "type": "object",
        "required": ["path", "name", "missing", "sessions", "count", "archived"],
        "properties": {
            "path": _nullable("string"),
            "name": _str(),
            "missing": _bool(),
            "sessions": _array(_ref("session_row")),
            "count": _int(minimum=0),
            "archived": _int(minimum=0),
        },
    }

    defs["session_row"] = {
        "type": "object",
        "required": ["id", "title", "updated", "asked", "project", "branch", "calls", "busy",
                     "background_active", "warming", "pinned", "archived"],
        "properties": {
            "id": _str(),
            "title": _str(),
            "updated": _num(),
            "asked": _num(),
            "transcript_path": _str(),
            "session_folder_path": _str(),
            "project": _str(),
            "branch": _str(),
            "calls": _int(minimum=0),
            "busy": _bool(),
            "background_active": _bool(),
            "warming": _nullable("string"),
            "pinned": _bool(),
            "archived": _bool(),
        },
        "oneOf": [
            {"required": ["transcript_path"]},
            {"required": ["session_folder_path"]},
        ],
    }

    defs["todo_item"] = {
        "type": "object",
        "additionalProperties": False,
        "required": ["id", "title", "status"],
        "properties": {
            "id": _str(minLength=1, maxLength=64),
            "title": _str(minLength=1, maxLength=240),
            "status": _str(enum=["pending", "in_progress", "completed", "blocked"]),
            "note": _str(maxLength=1024),
            "blocked_reason": _str(maxLength=512),
        },
    }

    defs["subagent_integrity"] = {
        "type": "object",
        "required": ["status", "counts", "paths", "truncated", "incomplete", "reason_kind"],
        "properties": {
            "status": _str(),
            "counts": {"type": "object", "additionalProperties": _int(minimum=0)},
            "paths": {"type": "object", "additionalProperties": _array(_str())},
            "truncated": _bool(),
            "incomplete": _bool(),
            "reason_kind": _str(),
            "strategy": _str(),
            "reason": _str(),
            "head_changed": _bool(),
            "concurrent_read_write_in_same_cwd": _bool(),
            "concurrent_parent_activity_in_same_cwd": _bool(),
        },
    }

    defs["usage_metrics"] = {
        "type": "object",
        "required": ["input_tokens", "cached_tokens", "cache_write_tokens", "output_tokens",
                     "reasoning_tokens", "cost_usd", "cost_known", "usage_known", "source"],
        "properties": {
            "input_tokens": _nullable("integer"),
            "cached_tokens": _nullable("integer"),
            "cache_write_tokens": _nullable("integer"),
            "output_tokens": _nullable("integer"),
            "reasoning_tokens": _nullable("integer"),
            "cost_usd": _nullable("number"),
            "cost_known": _bool(),
            "usage_known": _bool(),
            "source": _nullable("string"),
            "subagents": {"type": "object"},
        },
    }

    defs["subagent_card"] = {
        "type": "object",
        "required": ["mode", "model", "route", "provider", "requested_model", "badge_model", "badge_pending",
                     "cwd", "resume_id", "status", "status_line", "ok", "done", "underlying_status",
                     "exit_code", "duration_s", "summary", "summary_truncated", "answer_chars",
                     "max_output_chars", "reason", "artifact", "metadata", "integrity"],
        "properties": {
            "mode": _str(),
            "model": _str(),
            "route": _str(),
            "provider": _str(),
            "requested_model": _str(),
            "badge_model": _str(),
            "badge_pending": _bool(),
            "cwd": _str(),
            "resume_id": _str(),
            "status": _str(),
            "status_line": _str(),
            "ok": _bool(),
            "done": _bool(),
            "underlying_status": _str(),
            "exit_code": _nullable("integer"),
            "duration_s": _nullable("number"),
            "summary": _str(),
            "summary_truncated": _bool(),
            "answer_chars": _nullable("integer"),
            "max_output_chars": _nullable("integer"),
            "reason": _str(),
            "artifact": _str(),
            "metadata": _str(),
            "integrity": _ref("subagent_integrity"),
            "usage": _ref("usage_metrics"),
            "usage_text": _str(),
        },
    }

    defs["subagent_job"] = {
        "type": "object",
        "required": ["type", "job_id", "parent_call_id", "parent_turn", "call_id", "background",
                     "description", "index", "route", "mode", "cwd", "state", "status"],
        "properties": {
            "type": {"const": "subagent_job"},
            "job_id": _str(pattern=r"^job_[0-9a-f]{32}$"),
            "parent_call_id": _str(),
            "parent_turn": _int(),
            "call_id": _str(),
            "batch_id": _str(),
            "index": _int(minimum=0),
            "route": _str(),
            "description": _str(),
            "mode": _str(),
            "cwd": _str(),
            "background": _bool(),
            "revision": _int(minimum=0),
            "state": _str(),
            "status": _str(),
            "elapsed_s": _num(minimum=0),
            "progress": _str(),
            "idle_s": _num(minimum=0),
            "audit_pending": _bool(),
            "process_status": _str(),
            "journal_error": _str(),
            "delivery_error": _str(),
            "subagent": _ref("subagent_card"),
            "result": {"type": "object"},
        },
    }

    defs["bash_job"] = {
        "type": "object",
        "required": ["type", "job_id", "state", "status", "revision"],
        "properties": {
            "type": {"const": "bash_job"},
            "job_id": _str(pattern=r"^bjob_[0-9a-f]{32}$"),
            "session_id": _str(),
            "parent_call_id": _str(),
            "parent_turn": _int(),
            "tool": _str(enum=["bash", "powershell", "cmd"]),
            "command": _str(),
            "description": _str(),
            "cwd": _str(),
            "pid": _int(),
            "started_at": _num(),
            "finished_at": _nullable("number"),
            "duration_s": _num(minimum=0),
            "idle_s": _num(minimum=0),
            "revision": _int(minimum=0),
            "state": _str(enum=["running", "terminal"]),
            "status": _str(enum=["running", "running_in_background", "ok", "error", "cancelled", "detached"]),
            "exit_code": _nullable("integer"),
            "bytes_written": _int(minimum=0),
            "reason": _nullable("string"),
            "journal_error": _str(),
            "delivery_error": _str(),
            "output_error": _str(),
            "external": _bool(),
        },
    }

    defs["retry_event"] = {
        "type": "object",
        "required": ["type", "reason", "wait_s", "attempt", "layer", "status", "max_retries"],
        "properties": {
            "type": {"const": "retry"},
            "reason": _str(),
            "status": _nullable("integer"),
            "wait_s": _num(),
            "attempt": _int(),
            "layer": _str(),
            "max_retries": _nullable("integer"),
            "detail": _str(),
            "retry_at": _num(),
            "waiting_for_network": _bool(),
        },
    }

    defs["transport_notice"] = {
        "type": "object",
        "required": ["type", "message", "detail"],
        "properties": {
            "type": {"const": "transport_fallback"},
            "message": _str(),
            "detail": _str(),
        },
    }

    defs["queued_message"] = {
        "type": "object",
        "required": ["id", "text", "mode", "images"],
        "properties": {
            "id": _str(minLength=1),
            "text": _str(),
            "mode": _str(enum=["steer", "queue"]),
            "images": _array({
                "type": "object",
                "required": ["name", "picture"],
                "properties": {"name": _str(), "picture": _str()},
            }),
        },
    }

    defs["keepalive_state"] = {
        "type": "object",
        "required": ["active", "eligible", "totals", "repeat"],
        "properties": {
            "active": _bool(),
            "eligible": _bool(),
            "repeat": _bool(),
            "totals": {"type": "object"},
            "mode": _str(),
            "turn": _nullable("string"),
            "in_flight": _bool(),
            "reason": _nullable("string"),
            "expires_in_s": _num(minimum=0),
            "start_window_s": _num(minimum=0),
            "next_in_s": _nullable("number"),
            "auto_stop_in_s": _nullable("number"),
            "budget_usd": _nullable("number"),
            "repeat_id": _str(),
            "arm_turn": _str(),
            "armed": _bool(),
        },
    }

    defs["state"] = {
        "type": "object",
        "required": [
            "id", "title", "cwd", "busy", "legacy", "continued_from", "project", "stopping", "retry", "retry_id",
            "transport_notice", "elsewhere", "pinned", "archived", "model", "reasoning_effort", "efforts",
            "pending_models_scope", "compaction", "progress_updates", "next_question", "suggestion_turn",
            "keepalive", "background_jobs", "bash_jobs", "todos", "todos_error", "todos_preserved",
            "provider", "models_scope", "connection", "account", "service",
            "subagents_count", "subagents_priced_count", "subagents_unpriced_count", "subagents_tokens",
            "subagents_duration_s", "subagents_cost_usd", "subagents_cost_known", "subagents_tokens_known",
            "subagents_input_tokens", "subagents_cached_tokens", "subagents_cache_write_tokens",
            "subagents_output_tokens", "subagents_reasoning_tokens",
            "root_cost_usd", "root_cost_known", "root_cost_text", "subagents_cost_text",
            "team_cost_usd", "team_cost_known", "team_cost_text",
            "subagents_text", "context_tokens", "context_window", "context_share", "compacted_tokens",
            "compacted_checkpoints", "compacted_items", "compacted_unestimated_checkpoints",
            "compacted_unestimated_items",
            "run_cost", "cost", "model_calls", "since", "steer", "commands", "items", "undo_off",
            "queued", "queued_messages", "pending",
        ],
        "properties": {
            "id": _str(),
            "title": _str(),
            "cwd": _str(),
            "busy": _bool(),
            "legacy": _nullable("string"),
            "continued_from": _nullable("string"),
            "transcript_path": _str(),
            "session_folder_path": _str(),
            "project": _nullable("string"),
            "stopping": _bool(),
            "retry_id": _nullable("string"),
            "retry": {"oneOf": [{"type": "null"}, _ref("retry_event")]},
            "transport_notice": {"oneOf": [{"type": "null"}, _ref("transport_notice")]},
            "elsewhere": _bool(),
            "pinned": _bool(),
            "archived": _bool(),
            "model": _nullable("string"),
            "reasoning_effort": _nullable("string"),
            "efforts": _array(_str()),
            "pending_models_scope": _nullable("string"),
            "compaction": {
                "type": ["object", "null"],
                "properties": {
                    "enabled": _bool(),
                    "threshold_tokens": _nullable("integer"),
                    "reserve_tokens": _int(minimum=0),
                    "keep_recent_tokens": _int(minimum=0),
                    "model_overrides": {"type": "object"},
                },
            },
            "progress_updates": _bool(),
            "next_question": _bool(),
            "suggestion_turn": _nullable("string"),
            "keepalive": _ref("keepalive_state"),
            "background_jobs": _array(_ref("subagent_job")),
            "bash_jobs": _array(_ref("bash_job")),
            "todos": _array(_ref("todo_item")),
            "todos_error": _bool(),
            "todos_preserved": _bool(),
            "provider": _str(),
            "models_scope": _str(),
            "connection": _str(),
            "account": _str(),
            "service": _str(),
            "subagents_count": _int(minimum=0),
            "subagents_priced_count": _nullable("integer"),
            "subagents_unpriced_count": _nullable("integer"),
            "subagents_tokens": _nullable("integer"),
            "subagents_duration_s": _num(minimum=0),
            "subagents_cost_usd": _nullable("number"),
            "subagents_cost_known": _bool(),
            "subagents_cost_lower_bound": _bool(),
            "subagents_tokens_known": _bool(),
            "subagents_input_tokens": _nullable("integer"),
            "subagents_cached_tokens": _nullable("integer"),
            "subagents_cache_write_tokens": _nullable("integer"),
            "subagents_output_tokens": _nullable("integer"),
            "subagents_reasoning_tokens": _nullable("integer"),
            "subagents_tokens_reconciled": _bool(),
            "root_cost_usd": _nullable("number"),
            "root_cost_known": _bool(),
            "root_cost_text": _str(),
            "subagents_cost_text": _str(),
            "team_cost_usd": _nullable("number"),
            "team_cost_known": _bool(),
            "team_cost_text": _str(),
            "subagents_text": _str(),
            "context_tokens": _int(minimum=0),
            "context_window": _nullable("integer"),
            "context_share": _nullable("number"),
            "compacted_tokens": _int(minimum=0),
            "compacted_checkpoints": _int(minimum=0),
            "compacted_items": _int(minimum=0),
            "compacted_unestimated_checkpoints": _int(minimum=0),
            "compacted_unestimated_items": _int(minimum=0),
            "run_cost": _str(),
            "cost": _str(),
            "model_calls": _int(minimum=0),
            "since": _nullable("number"),
            "steer": _bool(),
            "commands": _int(minimum=0),
            "items": _int(minimum=0),
            "undo_off": _nullable("string"),
            "queued": _array(_str()),
            "queued_messages": _array(_ref("queued_message")),
            "pending": {"type": "object"},
        },
        "oneOf": [
            {"required": ["transcript_path"]},
            {"required": ["session_folder_path"]},
        ],
    }

    defs["changed_file"] = {
        "type": "object",
        "required": ["path", "status", "binary", "added", "deleted"],
        "properties": {
            "path": _str(),
            "status": _str(),
            "binary": _bool(),
            "added": _int(minimum=0),
            "deleted": _int(minimum=0),
        },
    }

    defs["timeline_event"] = {"oneOf": _timeline_variants()}

    defs["connection_credential"] = {
        "type": "object",
        "required": ["source", "variable", "ready", "saved"],
        "properties": {
            "source": _str(enum=["", "none", "sign-in", "environment", "saved"]),
            "variable": _str(),
            "ready": _bool(),
            "saved": _bool(),
        },
    }

    defs["connection_item"] = {
        "type": "object",
        "required": ["id", "name", "config", "credential", "warning", "default_model", "models"],
        "properties": {
            "id": _str(),
            "name": _str(),
            "config": {"type": "object"},
            "credential": _ref("connection_credential"),
            "warning": _nullable("string"),
            "default_model": _nullable("string"),
            "models": {"type": ["array", "null"], "items": _str()},
        },
    }

    defs["service_preset"] = {
        "type": "object",
        "required": ["id", "name", "config"],
        "properties": {
            "id": _str(),
            "name": _str(),
            "config": {"type": "object"},
        },
    }

    defs["picker_item"] = {
        "type": "object",
        "required": ["id", "name", "models_scope", "current", "can_list"],
        "properties": {
            "id": _str(),
            "name": _str(),
            "models_scope": _str(),
            "current": _nullable("string"),
            "can_list": _bool(),
        },
    }

    amounts = {
        "cost_micros": {**_nullable("integer"), "minimum": 0,
                        "description": "Recorded root cost in millionths of USD; null when unpriced."},
        "input": {**_nullable("integer"), "minimum": 0, "description": "Recorded input tokens, if known."},
        "output": {**_nullable("integer"), "minimum": 0, "description": "Recorded output tokens, if known."},
    }
    defs["usage_call"] = {
        "type": "object",
        "description": "One dated root model call after the last fork, including compaction and rewound turns.",
        "additionalProperties": False,
        "required": ["ts", "model", "auth_kind", *amounts],
        "properties": {
            "ts": _num(exclusiveMinimum=0, description="Unix seconds. Group by the browser's local calendar."),
            "model": {**_nullable("string"), "description": "Requested model, then response model, if recorded."},
            "auth_kind": {"enum": ["api_key", "chatgpt", "none", None],
                          "description": "Credential type only; not a record of the full service route."},
            **amounts,
        },
    }
    defs["usage_history"] = {
        "type": "object",
        "description": "Root estimates only. Session and team fields on the enclosing row remain lifetime totals.",
        "additionalProperties": False,
        "required": ["calls", "undated", "incomplete"],
        "properties": {
            "calls": _array(_ref("usage_call")),
            "undated": {
                "type": ["object", "null"],
                "description": "Known usage without a date, including uncovered non-fork totals. Exclude from periods.",
                "additionalProperties": False,
                "required": list(amounts),
                "properties": amounts,
            },
            "incomplete": {**_bool(), "description": "Some history is unavailable, damaged or undated."},
        },
    }
    defs["usage_row"] = {
        "type": "object",
        "required": [
            "id", "title", "updated", "asked", "project", "branch", "calls", "busy", "background_active",
            "warming", "pinned", "archived",
            "cost", "cost_known", "model", "service", "plan", "input", "output", "status", "seen", "summary",
            "root_cost_usd", "root_cost_known", "root_cost_text", "subagents_cost_text",
            "team_cost_usd", "team_cost_known", "team_cost_text",
            "subagents_count", "subagents_priced_count", "subagents_unpriced_count",
            "subagents_cost_usd", "subagents_cost_known", "subagents_tokens", "subagents_tokens_known",
        ],
        "properties": {
            "id": _str(),
            "title": _str(),
            "updated": _num(),
            "asked": _num(),
            "transcript_path": _str(),
            "session_folder_path": _str(),
            "project": _str(),
            "branch": _str(),
            "calls": _int(minimum=0),
            "busy": _bool(),
            "background_active": _bool(),
            "warming": _nullable("string"),
            "pinned": _bool(),
            "archived": _bool(),
            "cost": _num(),
            "cost_known": _bool(),
            "model": _nullable("string"),
            "service": _str(),
            "plan": _bool(),
            "input": _int(minimum=0),
            "output": _int(minimum=0),
            "status": _str(),
            "seen": _num(),
            "summary": _str(),
            "history": _ref("usage_history"),
            "root_cost_usd": _nullable("number"),
            "root_cost_known": _bool(),
            "root_cost_text": _str(),
            "subagents_cost_text": _str(),
            "team_cost_usd": _nullable("number"),
            "team_cost_known": _bool(),
            "team_cost_text": _str(),
            "subagents_count": _int(minimum=0),
            "subagents_priced_count": _nullable("integer"),
            "subagents_unpriced_count": _nullable("integer"),
            "subagents_cost_usd": _nullable("number"),
            "subagents_cost_known": _bool(),
            "subagents_cost_lower_bound": _bool(),
            "subagents_tokens": _nullable("integer"),
            "subagents_tokens_known": _bool(),
            "since": _num(),
            "doing": {
                "type": ["object", "null"],
                "properties": {
                    "kind": _str(),
                    "text": _str(),
                    "label": _str(),
                },
            },
            "steps": _int(minimum=0),
            "commands": _int(minimum=0),
        },
        "oneOf": [
            {"required": ["transcript_path"]},
            {"required": ["session_folder_path"]},
        ],
    }

    return defs


def _overview_root() -> dict[str, Any]:
    return {
        "type": "object",
        "required": [
            "version", "message_modes", "cwd", "no_project", "home", "sessions", "model",
            "reasoning_effort", "models_scope", "service", "connection", "projects", "projects_total",
            "pinned", "trust", "project", "efforts", "default_efforts", "theme", "show_thinking",
            "ready", "git",
        ],
        "properties": {
            "version": _str(),
            "message_modes": _array(_str()),
            "cwd": _nullable("string"),
            "no_project": _ref("project"),
            "home": _str(),
            "sessions": _array(_ref("session_row")),
            "model": _nullable("string"),
            "reasoning_effort": _nullable("string"),
            "models_scope": _str(),
            "service": _str(),
            "connection": _str(),
            "projects": _array(_ref("project")),
            "projects_total": _int(minimum=0),
            "pinned": _array(_ref("session_row")),
            "trust": _nullable("boolean"),
            "project": _nullable("string"),
            "efforts": _array(_str()),
            "default_efforts": _array(_str()),
            "theme": _str(),
            "show_thinking": _str(),
            "ready": _bool(),
            "git": _bool(),
        },
    }


def _session_state_root() -> dict[str, Any]:
    return {
        "type": "object",
        "required": ["state", "history", "job_seq", "event_cursor", "jobs_cursor", "asset_ticket",
                     "asset_ticket_expires_in"],
        "properties": {
            "state": _ref("state"),
            "history": _array(_ref("timeline_event")),
            "job_seq": _int(minimum=0),
            "event_cursor": _int(minimum=0),
            "jobs_cursor": _int(minimum=0),
            "asset_ticket": _str(minLength=1),
            "asset_ticket_expires_in": _num(),
        },
    }


def _timeline_root() -> dict[str, Any]:
    return _array(_ref("timeline_event"))


def _connections_root() -> dict[str, Any]:
    return {
        "oneOf": [
            {
                "type": "object",
                "additionalProperties": False,
                "required": ["active", "items", "presets"],
                "properties": {
                    "active": _str(),
                    "items": _array(_ref("connection_item")),
                    "presets": _array(_ref("service_preset")),
                },
            },
            {
                "type": "object",
                "additionalProperties": False,
                "required": ["items"],
                "properties": {
                    "items": _array(_ref("picker_item")),
                },
            },
        ],
    }


def _todos_root() -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["todos", "todos_error", "todos_preserved"],
        "properties": {
            "todos": _array(_ref("todo_item")),
            "todos_error": _bool(),
            "todos_preserved": _bool(),
        },
    }


def _jobs_root() -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["jobs", "bash_jobs"],
        "properties": {
            "jobs": _array(_ref("subagent_job")),
            "bash_jobs": _array(_ref("bash_job")),
        },
    }


def _usage_root() -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["items", "note"],
        "properties": {
            "items": _array(_ref("usage_row")),
            "note": _str(),
        },
    }


def _sse_root() -> dict[str, Any]:
    return {
        "oneOf": [
            {
                "type": "object",
                "additionalProperties": False,
                "required": ["type", "session_id", "state", "jobs", "bash_jobs", "event_cursor",
                             "jobs_cursor", "events_resumed", "jobs_resumed", "events_resync",
                             "jobs_resync"],
                "properties": {
                    "type": {"const": "hello"},
                    "session_id": _str(minLength=1),
                    "state": _ref("state"),
                    "jobs": _array(_ref("subagent_job")),
                    "bash_jobs": _array(_ref("bash_job")),
                    "event_cursor": _int(minimum=0),
                    "jobs_cursor": _int(minimum=0),
                    "events_resumed": _bool(),
                    "jobs_resumed": _bool(),
                    "events_resync": _bool(),
                    "jobs_resync": _bool(),
                },
            },
            {
                "type": "object",
                "required": ["type", "session_id", "channel", "event_cursor"],
                "properties": {
                    "type": {"type": "string",
                             "not": {"enum": ["hello", "resync", "subagent_job", "bash_job"]}},
                    "session_id": _str(minLength=1),
                    "channel": {"const": "events"},
                    "event_cursor": _int(minimum=0),
                    "seq": _int(),
                    "state": {"type": "object"},
                    "history": {"type": "array"},
                    "text": _str(),
                    "delta": _str(),
                    "note": _str(),
                },
            },
            {
                "allOf": [
                    _ref("subagent_job"),
                    {
                        "type": "object",
                        "required": ["type", "session_id", "channel", "jobs_cursor",
                                     "job_id", "revision", "state", "status"],
                        "properties": {
                            "type": {"const": "subagent_job"},
                            "session_id": _str(minLength=1),
                            "channel": {"const": "jobs"},
                            "jobs_cursor": _int(minimum=0),
                            "seq": _int(),
                            "state": _str(enum=["queued", "running", "no_progress", "finished", "terminal"]),
                            "status": _str(enum=[
                                "queued", "running", "no_progress", "finished",
                                "ok", "error", "cancelled", "timed_out", "violation", "interrupted",
                            ]),
                        },
                    },
                ],
            },
            {
                "allOf": [
                    _ref("bash_job"),
                    {
                        "type": "object",
                        "required": ["type", "session_id", "channel", "jobs_cursor",
                                     "job_id", "revision", "state", "status"],
                        "properties": {
                            "type": {"const": "bash_job"},
                            "session_id": _str(minLength=1),
                            "channel": {"const": "jobs"},
                            "jobs_cursor": _int(minimum=0),
                            "seq": _int(),
                        },
                    },
                ],
            },
            {
                "type": "object",
                "additionalProperties": False,
                "required": ["type", "session_id", "channel", "reason"],
                "properties": {
                    "type": {"const": "resync"},
                    "session_id": _str(minLength=1),
                    "channel": _str(enum=["events", "jobs"]),
                    "reason": _str(enum=["overflow", "rewind"]),
                },
            },
        ],
    }


def _refs(node: Any) -> set[str]:
    if isinstance(node, dict):
        found: set[str] = set()
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith(REF_PREFIX):
            found.add(ref[len(REF_PREFIX):])
        for value in node.values():
            found |= _refs(value)
        return found
    if isinstance(node, list):
        found = set()
        for value in node:
            found |= _refs(value)
        return found
    return set()


def _closure(root: dict[str, Any], pool: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    needed: set[str] = set()
    pending = list(_refs(root))
    while pending:
        key = pending.pop()
        if key in needed:
            continue
        if key not in pool:
            raise KeyError(key)
        needed.add(key)
        pending.extend(_refs(pool[key]))
    return {key: copy.deepcopy(pool[key]) for key in sorted(needed)}


def _document(name: str, title: str, root: dict[str, Any], pool: dict[str, dict[str, Any]]) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "$schema": DRAFT_2020_12,
        "$id": f"urn:freehand:api:schema:{name}",
        "title": title,
    }
    doc.update(copy.deepcopy(root))
    doc["$defs"] = _closure(root, pool)
    return doc


def _build_schemas() -> dict[str, dict[str, Any]]:
    pool = _pool()
    return {
        "overview": _document(
            "overview", "Freehand GET /api/state overview response", _overview_root(), pool),
        "session_state": _document(
            "session_state", "Freehand GET /api/sessions/{sid} snapshot response", _session_state_root(), pool),
        "timeline": _document(
            "timeline", "Freehand session timeline history array", _timeline_root(), pool),
        "connections": _document(
            "connections", "Freehand connection list responses", _connections_root(), pool),
        "todos": _document("todos", "Freehand session todo plan payload", _todos_root(), pool),
        "jobs": _document("jobs", "Freehand background jobs snapshot", _jobs_root(), pool),
        "usage": _document(
            "usage", "Freehand GET /api/workbench/usage response", _usage_root(), pool),
        "sse_envelope": _document(
            "sse_envelope", "Freehand multiplexed SSE data envelope", _sse_root(), pool),
    }


SCHEMAS: dict[str, dict[str, Any]] = _build_schemas()
