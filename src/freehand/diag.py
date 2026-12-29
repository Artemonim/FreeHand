"""Read-only comparisons of completed subagent jobs under one Freehand home."""
from __future__ import annotations

import math
import re
import statistics
import time
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from freehand.runtime import diagnostics as diag
from freehand.runtime.errors import USAGE_LIMIT_CODE
from freehand.runtime.subagent_config import PROVIDERS
from freehand.runtime.tools_registry import COMMAND_TOOLS

_OUTCOME = {"ok": "ok", "error": "err", "timed_out": "timeout", "violation": "violation",
            "cancelled": "cancel", "interrupted": "cancel"}
_TOOLS = ("edit_file", "write_file", *COMMAND_TOOLS)
_SUMS = ("ws_fallbacks", "retry_waits", "throttle_waits", "throttle_wait_s", "reasoning_drop_events", "compactions")
_SENSITIVE = re.compile(
    r"authorization|bearer|password|secret|token|api[ _-]?key|auth\.json|"
    r"(?:^|[ /_.-])(?:sk[-_]|gh[pousr]_|github_pat_|xox[baprs]-|akia|aiza|eyJ)|[a-z0-9]{32,}", re.IGNORECASE)


def _label(value: Any, *, model: bool = False) -> str:
    # * Only display identifier-like labels. In particular, never clip a URL, command or credential into a label.
    if not isinstance(value, str) or not 0 < len(value) <= 96 or _SENSITIVE.search(value) or ".." in value:
        return "?"
    pattern = (r"[\w][\w.+-]*(?:/[\w][\w.+-]*){0,2}(?::[\w.-]+)?" if model
               else r"[\w][\w .+()-]*(?:: [\w][\w .+()-]*)?")
    return value if re.fullmatch(pattern, value) else "?"


def _labels(values: set[str], field: str) -> dict[str, str]:
    # * Redaction is presentation only. Each hidden identifier keeps a distinct report-local label.
    labels = {}
    hidden = 0
    efforts = Counter(map(diag.reasoning, values)) if field == "reasoning" else {}
    for value in sorted(values):
        if field == "provider":
            label = value if value in PROVIDERS else "?"
        elif field == "reasoning":
            label = diag.reasoning(value)
            if label != "?" and efforts[label] > 1:
                label = value
        else:
            label = _label(value, model=field == "model")
        if value and label == "?":
            hidden += 1
            label = f"?{hidden}"
        labels[value] = label
    return labels


def _started(meta: dict[str, Any], path: Path) -> float | None:
    value = meta.get("started_at")
    if isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value)
            return (stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)).timestamp()
        except (OSError, ValueError, OverflowError):
            pass
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def _pct(part: int, total: int) -> float | None:
    return round(100 * part / total, 4) if total and part <= total else None


class _Tool:
    def __init__(self) -> None:
        self.calls: int | None = None
        self.measured: int | None = None
        self.errors = 0
        self.kinds: Counter[str] = Counter()

    def add(self, name: str, data: dict[str, Any]) -> None:
        calls, errors = data.get("tool_calls_by_name"), data.get("tool_errors_by_name")
        if not isinstance(calls, dict) or (n := diag.count(calls.get(name, 0))) is None:
            return
        self.calls = (self.calls or 0) + n
        if not isinstance(errors, dict):
            return
        entry = errors.get(name, {"total": 0})
        if not isinstance(entry, dict) or (total := diag.count(entry.get("total"))) is None or total > n:
            return
        self.measured = (self.measured or 0) + n
        self.errors += total
        kinds = entry.get("by_kind")
        counts = {k: v for k in diag.ERROR_KINDS if isinstance(kinds, dict) and (v := diag.count(kinds.get(k)))}
        if (known := sum(counts.values())) <= total:
            self.kinds.update(counts)
            total -= known
        if total:
            self.kinds["unknown"] += total

    def report(self) -> dict[str, Any]:
        return {"calls": self.calls, "measured_calls": self.measured,
                "errors": self.errors if self.measured is not None else None,
                "error_pct": _pct(self.errors, self.measured or 0),
                "by_kind": {k: {"count": v, "pct": _pct(v, self.measured or 0)} for k, v in self.kinds.items()}}


class _Group:
    def __init__(self) -> None:
        self.outcomes: Counter[str] = Counter()
        self.codes: Counter[str] = Counter()
        self.sums: Counter[str] = Counter()
        self.durations: list[float] = []
        self.peaks: list[int] = []
        self.followup = self.cached = 0
        self.tools = {name: _Tool() for name in _TOOLS}

    def add(self, meta: dict[str, Any]) -> None:
        status = meta["status"]
        self.outcomes[_OUTCOME[status]] += 1
        data = meta.get("diagnostics")
        if not isinstance(data, dict):
            data = {}
        if status != "ok":
            code = data.get("error_code") if status == "error" else status
            if not isinstance(code, str) or code not in diag.ERROR_CODES:
                code = diag.failure_code(meta, meta.get("reason"))
            self.codes[code] += 1
        duration = diag.seconds(meta.get("duration_s"))
        # * Recovery synthesizes an interrupted result with the legacy duration placeholder 0.
        if duration is not None and not (status == "interrupted" and not duration and "process_exit_code" not in meta):
            self.durations.append(duration)
        if (peak := diag.count(data.get("peak_context_tokens"))) is not None:
            self.peaks.append(peak)
        total = diag.count(data.get("followup_input_tokens"))
        cached = diag.count(data.get("followup_cached_tokens"))
        if total and cached is not None and cached <= total:
            self.followup += total
            self.cached += cached
        for key in _SUMS:
            parse = diag.seconds if key == "throttle_wait_s" else diag.count
            if (value := parse(data.get(key))) is not None:
                self.sums[key] += value
        for name, tool in self.tools.items():
            tool.add(name, data)

    def report(self, route: str, provider: str, model: str, reasoning: str) -> dict[str, Any]:
        self.durations.sort()
        durations, peaks = self.durations, self.peaks
        return {
            "route": route, "provider": provider, "model": model, "reasoning": reasoning, "n": self.outcomes.total(),
            **{k: self.outcomes[k] for k in ("ok", "err", "timeout", "violation", "cancel")},
            "duration_s": {"n": len(durations), "median": statistics.median(durations) if durations else None,
                           "p90": durations[math.ceil(0.9 * len(durations)) - 1] if durations else None},
            "peak_context_tokens": {"n": len(peaks), "median": statistics.median(peaks) if peaks else None,
                                    "max": max(peaks, default=None)},
            "followup_input_tokens": self.followup or None,
            "followup_cached_tokens": self.cached if self.followup else None,
            "followup_cache_hit_pct": _pct(self.cached, self.followup),
            **{k: self.sums.get(k) for k in _SUMS},
            "error_codes": dict(sorted(self.codes.items())),
            "tools": {name: tool.report() for name, tool in self.tools.items()},
        }


def collect(home: Path, days: float, route: str | None, provider: str | None) -> list[dict[str, Any]]:
    """Count each final job once, even when its metadata contains a second, nested copy of the result."""
    groups: dict[tuple[str, ...], _Group] = defaultdict(_Group)
    fields = ("route", "provider", "model", "reasoning")
    now = time.time()
    seen = set()
    for path in sorted((home / "sessions").glob("*/subagents/*/meta.json")):
        meta = diag.read_meta(path)
        if meta.get("status") not in diag.OUTCOMES:
            continue
        key = tuple(meta[k] if isinstance(meta.get(k), str) else "" for k in fields)
        alias, source, _, _ = key
        if route is not None and alias.casefold() != route.casefold():
            continue
        if provider is not None and source.casefold() != provider.casefold():
            continue
        started = _started(meta, path)
        if started is None or not now - days * 86400 <= started <= now:
            continue
        job = meta.get("job_id")
        if diag.valid_session(job):
            if job in seen:
                continue
            seen.add(job)
        groups[key].add(meta)
    labels = [_labels({key[i] for key in groups}, field) for i, field in enumerate(fields)]
    return [group.report(*(labels[i][value] for i, value in enumerate(key))) for key, group in sorted(groups.items())]


def _number(value: float | None) -> str:
    if value is None:
        return "-"
    return str(value) if isinstance(value, int) else f"{value:.3f}".rstrip("0").rstrip(".")


def table(groups: list[dict[str, Any]]) -> str:
    if not groups:
        return "No completed subagent jobs in this period."
    headers = ("n", "ok/err/timeout/viol/cancel", "s med/p90", "peak med/max", "followup%",
               "WS/retry/throttle(s)", "limit", "drops/compact")
    lines = ["Route / Provider / Model / Reasoning", "  " + "  ".join(headers)]
    for row in groups:
        lines.append(" / ".join(row[k] for k in ("route", "provider", "model", "reasoning")))
        outcome = "/".join(str(row[k]) for k in ("ok", "err", "timeout", "violation", "cancel"))
        duration, peak = row["duration_s"], row["peak_context_tokens"]
        waits = "/".join(_number(row[k]) for k in ("ws_fallbacks", "retry_waits", "throttle_wait_s"))
        codes = row["error_codes"]
        cells = (str(row["n"]), outcome, f"{_number(duration['median'])}/{_number(duration['p90'])}",
                 f"{_number(peak['median'])}/{_number(peak['max'])}", _number(row["followup_cache_hit_pct"]),
                 waits, str(codes.get(USAGE_LIMIT_CODE, 0)),
                 f"{_number(row['reasoning_drop_events'])}/{_number(row['compactions'])}")
        lines.append("  " + "  ".join(cell.rjust(len(title)) for cell, title in zip(cells, headers, strict=True)))
        tools = []
        for name, values in row["tools"].items():
            if name in COMMAND_TOOLS and not values["calls"]:
                continue
            kinds = " ".join(f"{k}={_number(v['pct'])}%" for k, v in values["by_kind"].items())
            pct = "-" if values["error_pct"] is None else _number(values["error_pct"]) + "%"
            tools.append(f"{name} {_number(values['calls'])} ({pct}{' ' + kinds if kinds else ''})")
        lines.append("  " + "  ".join(tools))
        if codes:
            lines.append("  " + "  ".join(f"{k}={v}" for k, v in codes.items()))
    return "\n".join(lines)
