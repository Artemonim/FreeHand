"""Local, best-effort diagnostics for a single delegation. Standard library only, Python 3.12+."""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter, defaultdict
from collections.abc import Iterator
from pathlib import Path
from typing import Any, BinaryIO

if __package__:
    from . import errors
else:
    import errors


TOOLS = ("bash", "powershell", "cmd", "bash_jobs", "view_image", "checkpoint", "todo", "session_history",
         "subagent", "subagent_jobs", "timer", "write_file", "edit_file", "unknown")
ERROR_KINDS = ("invalid_json", "invalid_args", "no_match", "ambiguous_match", "not_found", "not_regular_file",
               "binary_nul", "invalid_utf8", "disabled", "interrupted", "io_error", "unknown_tool", "timeout",
               "runtime_error", "unknown")
OUTCOMES = ("ok", "error", "timed_out", "violation", "cancelled", "interrupted")
ERROR_CODES = errors.JOURNAL_CODES | {
    "missing_status_complete", "model_error", "relay_error", "artifact_error", "audit_incomplete", *OUTCOMES[1:],
}
_REASONING = ("none", "off", "minimal", "low", "medium", "high", "xhigh", "max", "auto", "default")
_COUNTERS = ("turn", "model_calls", "input_tokens", "cached_tokens", "ws_fallbacks", "retry_waits",
             "throttle_waits", "throttle_wait_s")
_MAX_RECORD = 32 * 1024 * 1024
_TAIL_BYTES = 64 * 1024


def count(value: Any) -> int | None:
    return value if type(value) is int and 0 <= value < 2**63 else None


def seconds(value: Any) -> float | None:
    return float(value) if type(value) in (float, int) and 0 <= value < 2**40 else None


def valid_session(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", value) is not None


def reasoning(value: Any) -> str:
    return value.lower() if isinstance(value, str) and len(value) <= 16 and value.lower() in _REASONING else "?"


def _object(raw: bytes) -> dict[str, Any]:
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError, OverflowError):
        return {}
    return data if isinstance(data, dict) else {}


def read_meta(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as stream:
            size = stream.seek(0, 2)
            if not 0 < size <= _MAX_RECORD:
                return {}
            stream.seek(0)
            raw = stream.read(size)
    except OSError:
        return {}
    return _object(raw)


def _records(stream: BinaryIO) -> Iterator[dict[str, Any]]:
    while raw := stream.readline(_MAX_RECORD + 1):
        if len(raw) > _MAX_RECORD:
            while raw and not raw.endswith(b"\n"):
                raw = stream.readline(_MAX_RECORD)
            yield {}
        elif raw.strip():
            yield _object(raw)


def _counters(meta: dict[str, Any]) -> dict[str, Any]:
    result = {}
    for key in _COUNTERS:
        parse = seconds if key == "throttle_wait_s" else count
        if (value := parse(meta.get(key))) is not None:
            result[key] = value
    return result


def _tail(stream: BinaryIO, offset: int) -> bytes:
    # * A shortened or replaced journal must not turn the entire session into a new job.
    start = max(0, offset - _TAIL_BYTES)
    stream.seek(start)
    return stream.read(offset - start)


def baseline(directory: Path) -> dict[str, Any]:
    """Capture only numeric baselines and a byte boundary before the resumed process can append."""
    before: dict[str, Any] = {}
    try:
        with (directory / "log" / "journal.jsonl").open("rb") as stream:
            offset = stream.seek(0, 2)
            before.update(offset=offset, anchor=hashlib.sha256(_tail(stream, offset)).hexdigest())
            # * Bracket the metadata interval with journal reads so concurrent submissions stay visible.
            before.update(_counters(read_meta(directory / ".state" / "meta.json")))
            if not before.get("model_calls"):
                stream.seek(0)
                before["warm"] = any(row.get("kind") == "model_call" for row in _records(stream))
    except FileNotFoundError:
        before.update(offset=0, anchor=hashlib.sha256(b"").hexdigest())
        before.update(_counters(read_meta(directory / ".state" / "meta.json")))
    except OSError:
        pass
    return before


def _tokens(row: dict[str, Any]) -> tuple[int, int] | None:
    total, cached = count(row.get("input_tokens")), count(row.get("cached_tokens"))
    if total is not None and cached is not None and cached <= total:
        return total, cached
    return None


def _cache(result: dict[str, Any], prefix: str, total: int, cached: int) -> None:
    if total:
        result[prefix + "input_tokens"] = total
        result[prefix + "cached_tokens"] = cached
        result[prefix + "cache_hit_ratio"] = cached / total


def _error_status(value: Any) -> int | None:
    return value if type(value) is int and 100 <= value <= 599 else None


def _model_code(value: Any) -> str | None:
    return value if isinstance(value, str) and value in errors.JOURNAL_CODES else None


def _submission(row: dict[str, Any]) -> bool:
    return row.get("kind") == "user" and not row.get("queued") and not row.get("context_only")


class _Journal:
    """Accumulate a bounded set of measurements without retaining messages, paths or provider payloads."""

    def __init__(self, warm: bool) -> None:
        self.warm = warm
        self.calls = self.turns = self.drops = self.compactions = 0
        self.last_turn = self.peak = None
        self.total = self.cached = self.followup = self.followup_cached = self.pairs = 0
        self.transports: Counter[str] = Counter()
        self.waits = self.fallbacks = 0
        self.items: Counter[str] = Counter()
        self.previous: tuple[Any, ...] | None = None
        self.has_output = False
        self.tools: Counter[str] = Counter()
        self.failures: dict[str, Counter[str]] = defaultdict(Counter)
        self.terminal: dict[str, Any] = {}
        self.partial = False
        self.seen = False
        self.submissions = 0

    def seed(self, tail: bytes, offset: int) -> None:
        # * Prior output can explain a drop on the first resumed request. No historical counts cross the boundary.
        previous = _Journal(False)
        if offset > len(tail):
            tail = tail.partition(b"\n")[2]
        for raw in tail.splitlines():
            previous.add(_object(raw))
        self.previous, self.has_output = previous.previous, previous.has_output

    def _model(self, row: dict[str, Any]) -> None:
        self.calls += 1
        if (size := count(row.get("input_tokens"))) is not None:
            self.peak = max(size, self.peak or 0)
        if pair := _tokens(row):
            self.pairs += 1
            self.total += pair[0]
            self.cached += pair[1]
            if self.warm:
                self.followup += pair[0]
                self.followup_cached += pair[1]
        self.warm = True
        if (transport := row.get("transport")) in ("websocket", "http"):
            self.transports[transport] += 1
        incoming = count(row.get("reasoning_items_in"))
        outgoing = count(row.get("reasoning_items_out"))
        if incoming is not None:
            self.items["reasoning_items_in_total"] += incoming
        if outgoing is not None:
            self.items["reasoning_items_out_total"] += outgoing
        if row.get("purpose") == "compaction":
            return
        # * A steer sends a delta on an existing WebSocket. The next full request follows all its segments.
        identity = tuple(row.get(k) if isinstance(row.get(k), str) else None
                         for k in ("request_model", "model", "provider", "api"))
        same = any(identity[:2]) and identity == self.previous
        continuation = row.get("ws_continuation", False)
        if continuation is False and same and self.has_output and incoming == 0:
            self.drops += 1
        self.has_output = bool(outgoing) or (continuation is True and same and self.has_output)
        self.previous = identity

    def add(self, row: dict[str, Any]) -> None:
        kind = row.get("kind")
        if not isinstance(kind, str):
            self.partial = True
            self.previous = None
            return
        self.seen = True
        if kind in ("model_call", "model_error", "model_retry", "model_retry_wait") or _submission(row):
            self.terminal = {}
        if _submission(row):
            self.submissions += 1
        if kind in ("model_call", "model_error"):
            turn = count(row.get("turn"))
            if turn and turn != self.last_turn:
                self.turns += 1
                self.last_turn = turn
        if kind == "model_call":
            self._model(row)
        elif kind == "finish" and row.get("status") in ("done", "replied", "interrupted"):
            self.terminal = {}
        elif kind == "model_error" and row.get("terminal") is True:
            self.terminal = {"error_code": _model_code(row.get("code")) or "model_error",
                             "error_status": _error_status(row.get("status"))}
        elif kind == "model_retry_wait":
            self.waits += 1
        elif kind == "transport_fallback":
            self.fallbacks += 1
        elif kind in ("api_switch", "model_switch", "reasoning_strip", "transcript_edit", "transcript_revert",
                      "rewind", "refusal"):
            self.previous = None
        elif kind in ("tool_call", "tool_error"):
            name = row.get("tool")
            if name not in TOOLS:
                name = "unknown"
            if kind == "tool_call":
                self.tools[name] += 1
            else:
                error = row.get("error_kind")
                self.failures[name][error if error in ERROR_KINDS else "unknown"] += 1
        elif kind == "compaction" or (
                kind == "tool_result" and row.get("tool") == "checkpoint" and row.get("status") == "ok"
                and row.get("ok", True) is True and row.get("action", "compact") == "compact"
                and (row.get("action") == "compact" or count(row.get("compacted_items")) is not None)):
            self.compactions += 1
            self.previous = None

    def merge(self, result: dict[str, Any]) -> None:
        if not self.seen:
            return
        # * A crash can leave the last journal writes ahead of the cumulative metadata. Never add both.
        if self.turns:
            result["turns"] = max(result.get("turns", 0), self.turns)
        for key, value in (("model_calls", self.calls), ("ws_fallbacks", self.fallbacks), ("retry_waits", self.waits)):
            if value or (self.transports and not self.partial):
                result[key] = max(result.get(key, 0), value)
        if self.peak is not None:
            result["peak_context_tokens"] = self.peak
        if self.transports:
            result["transport_counts"] = dict(self.transports)
        result.update(self.items)
        if len(self.items) == 2:
            result["reasoning_drop_events"] = self.drops
        if self.compactions or not self.partial:
            result["compactions"] = self.compactions
        if self.tools or not self.partial:
            result["tool_calls_by_name"] = dict(self.tools)
        if self.failures or not self.partial:
            result["tool_errors_by_name"] = {
                k: {"total": values.total(), "by_kind": dict(values)} for k, values in self.failures.items()
            }
        complete = self.pairs == self.calls == result.get("model_calls") and not self.partial
        if "cache_hit_ratio" not in result or complete:
            _cache(result, "", self.total, self.cached)
        if "followup_cache_hit_ratio" not in result or complete:
            _cache(result, "followup_", self.followup, self.followup_cached)
        result.update(self.terminal)


def recovery_prompt(path: Path) -> str | None:
    try:
        with path.open("rb") as stream:
            raw = stream.read(_MAX_RECORD + 1)
        return raw.decode("utf-8") if len(raw) <= _MAX_RECORD else None
    except (OSError, UnicodeError):
        return None


def _prompt(value: Any) -> str:
    return value.replace("\r\n", "\n").replace("\r", "\n").strip() if isinstance(value, str) else ""


def _resume_rows(stream: BinaryIO, journal: _Journal, prompt: str) -> bool:
    # * The relay session header precedes lease acquisition. Only delivery identifies the delegated turn.
    for row in _records(stream):
        kind = row.get("kind")
        if _submission(row):
            if journal.submissions or row.get("headless") is not True:
                return False
            if _prompt(row.get("source", row.get("text"))) != prompt:
                return False
        elif kind == "model_retry" or not isinstance(kind, str):
            return False
        elif not journal.submissions and kind not in (
                "api_switch", "model_switch", "transcript_edit", "transcript_revert", "user_origin_check",
                "tool_result_repair", "subagent_job", "user"):
            return False
        journal.add(row)
    return journal.submissions == 1


def _mixed_rows(stream: BinaryIO, journal: _Journal) -> bool:
    for row in _records(stream):
        journal.add(row)
        if journal.submissions > 1 or row.get("kind") == "model_retry":
            return True
    return False


def mixed_session(directory: Path) -> bool:
    """Require positive evidence of a later submission or manual retry before rejecting totals."""
    try:
        with (directory / "log" / "journal.jsonl").open("rb") as stream:
            return _mixed_rows(stream, _Journal(False))
    except OSError:
        # * Missing or unreadable journals cannot prove that another submission ran.
        return False


def collect(directory: Path, before: dict[str, Any] | None, prompt: str | None = None) -> dict[str, Any]:
    """Read one child's direct activity. Only a new session can use counters without a delivery receipt."""
    meta = read_meta(directory / ".state" / "meta.json")
    current = _counters(meta)
    if before is not None:
        for key, value in list(current.items()):
            parse = seconds if key == "throttle_wait_s" else count
            previous = parse(before.get(key))
            if previous is None or value < previous:
                del current[key]
            else:
                current[key] = value - previous
    result = {k: v for k, v in current.items() if k not in ("input_tokens", "cached_tokens", "turn")}
    if "turn" in current:
        result["turns"] = current["turn"]
    # * last_error_code alone includes recovered attempts and can survive a successful resume.
    if meta.get("status") == "stopped_usage_limit" and (before is None or current.get("turn")):
        result["error_code"] = errors.USAGE_LIMIT_CODE
        if meta.get("last_error_code") == errors.USAGE_LIMIT_CODE:
            result["error_status"] = _error_status(meta.get("last_error_status"))
    pair = _tokens(current)
    if pair:
        _cache(result, "", *pair)
    warm = False
    if before is not None:
        warm = bool(count(before.get("model_calls")) or before.get("warm") is True)
        if warm and pair:
            _cache(result, "followup_", *pair)
    journal = _Journal(warm)
    try:
        with (directory / "log" / "journal.jsonl").open("rb") as stream:
            if before is not None:
                offset = count(before.get("offset"))
                expected = _prompt(prompt)
                if not expected or offset is None or stream.seek(0, 2) < offset:
                    return {}
                tail = _tail(stream, offset)
                if hashlib.sha256(tail).hexdigest() != before.get("anchor"):
                    return {}
                journal.seed(tail, offset)
                if not _resume_rows(stream, journal, expected):
                    return {}
            elif _mixed_rows(stream, journal):
                return {}
    except OSError:
        return result if before is None else {}
    journal.merge(result)
    return result


def failure_code(report: dict[str, Any], reason: Any) -> str:
    """Map a relay refusal to a fixed code. Do not forward arbitrary text or invented provider keys."""
    for value in (report.get("error_code"), report.get("code"), report.get("reason"), reason):
        if not isinstance(value, str):
            continue
        if value in ERROR_CODES:
            return value
        text = value[:4000]
        if re.search(r"\bmissing_status_complete\b", text, re.IGNORECASE) or (
                re.search(r"\bSTATUS:\s*complete\b", text, re.IGNORECASE)
                and re.search(r"\b(missing|required|expected|not|no|absent)\b", text, re.IGNORECASE)):
            return "missing_status_complete"
        for word in re.findall(r"\b[a-z][a-z0-9_]{2,80}\b", text):
            if word in errors.JOURNAL_CODES:
                return word
    return "relay_error"


def outcome(result: dict[str, Any], measurements: dict[str, Any], report: dict[str, Any]) -> dict[str, Any]:
    """Keep the final published outcome authoritative even if an audit overrides the relay result."""
    status = result["status"]
    underlying = result.get("underlying_status", status)
    data = dict(measurements, status=status, timed_out=underlying == "timed_out")
    if status != "error" or underlying == "ok":
        data.pop("error_code", None)
        data.pop("error_status", None)
        if status == "error":
            data["error_code"] = "artifact_error" if result.get("artifact_error") else "audit_incomplete"
        elif status != "ok":
            data["error_code"] = status
    elif "error_code" not in data:
        data["error_code"] = failure_code(report, result.get("reason"))
        if (code := _error_status(report.get("error_status"))) is not None:
            data["error_status"] = code
    return data
