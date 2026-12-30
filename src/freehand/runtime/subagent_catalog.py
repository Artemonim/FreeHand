"""Resume bindings and usage baselines for the subagent tool. Standard library only, Python 3.12+.

This module owns `subagents/sessions.json`: the locked read/write catalog, continuation bindings and
their cumulative usage baselines. It depends only on atomic file replacement and usage normalization;
the subagent facade keeps its public and private names as aliases.
"""
from __future__ import annotations

import json
import threading
import uuid
from pathlib import Path
from typing import Any

try:
    from . import atomicfile as _atomicfile
    from . import subagent_usage as _usage
except ImportError:
    import atomicfile as _atomicfile
    import subagent_usage as _usage

CATALOG_NAME = "sessions.json"
LOCK = threading.Lock()


def catalog_path(agent: Any) -> Path:
    return Path(agent.h).resolve() / "subagents" / CATALOG_NAME


def write_json(path: Path, data: Any) -> None:
    raw = (json.dumps(data, indent=1, ensure_ascii=True) + "\n").encode("utf-8")
    _atomicfile.write_bytes(path, raw)


def load(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"subagents/sessions.json cannot be read ({exc})") from exc
    if not isinstance(data, dict):
        raise ValueError("subagents/sessions.json must be a JSON object")
    return data


def saved_binding(agent: Any, resume_id: Any) -> Any:
    path = catalog_path(agent)
    with LOCK:
        return load(path).get(resume_id)


def _plain(value: Any, label: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    if len(value) > limit or any(ch in value for ch in "\x00\r\n"):
        raise ValueError(f"{label} must be a single line of at most {limit} characters")
    return value


def resume_binding(state: Any, *, allow_empty_hint: bool = False,
                   session_id: str | None = None,
                   policy: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Catalog fields for a new id, or None when the relay did not provide a real continuation."""
    if not (allow_empty_hint and state.report is None and session_id is not None):
        report = state.report or {}
        try:
            session_id = _plain(report.get("session_id"), "relay session id", 1024)
        except ValueError:
            return None
        # * AgentRelay leaves the hint empty for stopped Freehand children. Its argv text is never executed.
        hint = report.get("resume_hint", "")
        if not isinstance(hint, str) or (not hint.strip() and not (allow_empty_hint and hint == "")):
            return None
    binding: dict[str, Any] = {
        "route": state.route, "provider": state.provider, "model": state.model, "cwd": state.cwd,
        "relay_session_id": session_id, "reasoning": state.reasoning,
    }
    if state.role_parts:
        binding["has_role"] = True
    if isinstance(policy, dict):
        binding["policy"] = policy
    return binding


def update_resume_usage(agent: Any, state: Any, *, before: dict[str, Any] | None = None) -> None:
    """Serialize cumulative counter comparisons without creating a new continuation."""
    path = catalog_path(agent)
    try:
        with LOCK:
            data = load(path)
            binding = data.get(state.resume_id)
            if not isinstance(binding, dict) or binding.get("relay_session_id") != state.relay_session:
                raise ValueError("resume binding changed")
            previous = binding.get("usage_baseline")
            anchor = previous
            unchanged = False
            if before is not None:
                initial = before.get("usage")
                if isinstance(initial, dict) and initial.get("source") == "freehand.meta":
                    # * Discard pre-launch growth, but never subtract a regressed snapshot directly.
                    if _usage.normalize(initial) != _usage.normalize(previous):
                        _, anchor = _usage.advance(initial, previous)
                else:
                    initial = previous
                # * Canonicalization alone (e.g. marking an already unknown price untrusted) is not
                # * an observation. A regression still needs the retained high-water mark and quarantine.
                unchanged = _usage.normalize(initial) == _usage.normalize(anchor) == _usage.normalize(state.usage)
            delta_usage, cumulative = _usage.advance(state.usage, anchor)
            if not unchanged and cumulative != previous:
                binding["usage_baseline"] = cumulative
                # * A crash can separate the catalog replace from the terminal journal append. This
                # * receipt identifies the last advance, not a second cumulative counter.
                binding["usage_receipt"] = {"job_id": state.job_id, "usage": delta_usage}
                write_json(path, data)
            state.usage = delta_usage
    except (OSError, ValueError) as exc:
        fallback = _usage.normalize()
        current = getattr(state, "usage", None)
        has_nested = isinstance(current, dict) and isinstance(current.get("subagents"), dict)
        delegating = getattr(state, "provider", None) == "Freehand" and getattr(state, "allow_delegation", False)
        if has_nested or delegating:
            fallback = _usage.with_unknown_descendants(fallback)
        state.usage = fallback
        state.catalog_error = str(exc)[:500]


def remember(agent: Any, state: Any, *, allow_empty_hint: bool = False,
             session_id: str | None = None, policy: dict[str, Any] | None = None) -> str | None:
    """Publish a new continuation only after its artifacts exist."""
    binding = resume_binding(state, allow_empty_hint=allow_empty_hint, session_id=session_id, policy=policy)
    if binding is None:
        return None
    if state.provider == "Freehand" and (state.report is not None or state.usage.get("source") == "freehand.meta"):
        binding["usage_baseline"] = state.usage
    opaque = uuid.uuid4().hex
    path = catalog_path(agent)
    try:
        with LOCK:
            data = load(path)
            if opaque in data:
                raise ValueError("resume id already exists")
            data[opaque] = binding
            write_json(path, data)
    except (OSError, ValueError) as exc:
        state.catalog_error = str(exc)[:500]
        return None
    return opaque


def drop_binding(agent: Any, opaque: str) -> None:
    path = catalog_path(agent)
    with LOCK:
        data = load(path)
        if opaque not in data:
            return
        del data[opaque]
        write_json(path, data)
