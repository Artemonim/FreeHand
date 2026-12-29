"""Provider accounting and the journal-backed delegation ledger."""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Iterator

if __package__:
    from . import providers
else:
    import providers

TOKENS = ("input_tokens", "cached_tokens", "cache_write_tokens", "output_tokens", "reasoning_tokens")
COUNTERS = (*TOKENS, "cost_usd")
_NESTED_COUNTS = ("count", "priced_count", "unpriced_count")
_COST_LOWER_BOUND = "_cost_lower_bound"
_ACP_TOKENS = {
    "input_tokens": ("inputTokens", "input_tokens"),
    "cached_tokens": ("cachedReadTokens", "cached_tokens", "cache_read_input_tokens"),
    "cache_write_tokens": ("cachedWriteTokens", "cache_write_tokens", "cache_creation_input_tokens"),
    "output_tokens": ("outputTokens", "output_tokens"),
    "reasoning_tokens": ("thoughtTokens", "reasoning_tokens"),
}


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _number(value: Any) -> float | None:
    if type(value) in (int, float) and 0 <= value <= 1e100 and math.isfinite(value):
        return value
    return None


def _tokens(value: Any) -> int | None:
    return value if type(value) is int and 0 <= value < 2**63 else None


def _strict_number(value: Any) -> float | int | None:
    if type(value) not in (int, float):
        return None
    try:
        if not math.isfinite(value) or value < 0:
            return None
    except (OverflowError, TypeError):
        return None
    return value


def _producer_lower_bound(data: dict[str, Any]) -> float | None:
    # * Agent.account writes a cumulative priced lower bound beside cost_known=false.
    if data.get("cost_known") is not False:
        return None
    cost = _number(data.get("cost_usd"))
    if cost is None or cost <= 0:
        return None
    calls = data.get("model_calls")
    if type(calls) is not int or calls < 2:
        return None
    if any(_tokens(data.get(key)) is None for key in TOKENS):
        return None
    if _number(data.get("t0")) is None:
        return None
    turn = data.get("turn")
    if type(turn) is not int or turn < 0:
        return None
    if not all(isinstance(data.get(key), str) and bool(data.get(key))
               for key in ("session_id", "status", "version")):
        return None
    if not isinstance(data.get("user_origins"), dict):
        return None
    return cost


def _verified_lower_bound(raw: dict[str, Any], source: str | None) -> float | None:
    # * Keep the numeric lower bound only when it is producer-backed or already verified metadata.
    if raw.get("cost_known") is not False:
        return None
    cost = _number(raw.get("cost_usd"))
    if cost is None or cost <= 0:
        return None
    effective = source if source is not None else raw.get("source")
    if effective not in (None, "freehand.meta"):
        return None
    if raw.get(_COST_LOWER_BOUND) is True:
        return cost
    return _producer_lower_bound(raw)


def _unknown_descendants() -> dict[str, Any]:
    # * Unknown descendant data must not turn past totals into new costs or known zero.
    return {"count": None, "priced_count": None, "unpriced_count": None,
            **{key: None for key in TOKENS}, "tokens": None, "duration_s": 0.0,
            "cost_usd": None, "cost_known": False, "tokens_known": False}


def unknown_descendants() -> dict[str, Any]:
    return _unknown_descendants()


def with_unknown_descendants(usage: dict[str, Any]) -> dict[str, Any]:
    result = dict(usage)
    result["subagents"] = _unknown_descendants()
    return result


def _parse_descendants(raw: Any, *, allow_lower_bound: bool = True) -> dict[str, Any]:
    """Strictly parse one nested source; invalid present fields never become known zero."""
    if not isinstance(raw, dict):
        return {"canonical": _unknown_descendants(), "malformed": True, "counts_valid": False,
                "anchor_valid": False, "known_empty": False, "cost_state": "unknown",
                "tokens_known": False}
    data = raw
    malformed = False

    def read_int(name: str) -> int | None:
        nonlocal malformed
        if name not in data or data[name] is None:
            return None
        value = _tokens(data[name])
        if value is None:
            malformed = True
        return value

    def read_number(name: str) -> float | int | None:
        nonlocal malformed
        if name not in data or data[name] is None:
            return None
        value = _strict_number(data[name])
        if value is None:
            malformed = True
        return value

    def read_flag(name: str) -> bool | None:
        nonlocal malformed
        if name not in data or data[name] is None:
            return None
        value = data[name]
        if type(value) is not bool:
            malformed = True
            return None
        return value

    count = read_int("count")
    priced = read_int("priced_count")
    unpriced = read_int("unpriced_count")
    typed = {key: read_int(key) for key in TOKENS}
    explicit_tokens = read_int("tokens")
    duration = read_number("duration_s")
    cost = read_number("cost_usd")
    cost_flag = read_flag("cost_known")
    token_flag = read_flag("tokens_known")
    reconciled_flag = read_flag("tokens_reconciled")
    lower_flag = read_flag("cost_lower_bound")
    if not allow_lower_bound:
        lower_flag = None
    if malformed:
        return {"canonical": _unknown_descendants(), "malformed": True, "counts_valid": False,
                "anchor_valid": False, "known_empty": False, "cost_state": "unknown",
                "tokens_known": False}
    if count == 0:
        zero_compatible = (priced in (None, 0) and unpriced in (None, 0)
                           and cost in (None, 0) and explicit_tokens in (None, 0)
                           and all(typed[key] in (None, 0) for key in TOKENS)
                           and duration in (None, 0) and reconciled_flag is not True
                           and lower_flag is not True)
        if not zero_compatible:
            return {"canonical": _unknown_descendants(), "malformed": True, "counts_valid": False,
                    "anchor_valid": False, "known_empty": False, "cost_state": "unknown",
                    "tokens_known": False}
        if cost_flag is True and token_flag is True:
            canonical = {"count": 0, "priced_count": 0, "unpriced_count": 0,
                         **{key: None for key in TOKENS}, "tokens": None, "duration_s": 0.0,
                         "cost_usd": None, "cost_known": True, "tokens_known": True}
            return {"canonical": canonical, "malformed": False, "counts_valid": True,
                    "anchor_valid": True, "known_empty": True, "cost_state": "full",
                    "tokens_known": True}
        # * Keep complete zero-count deltas with explicit flags; uncorroborated metadata stays unknown.
        if (cost_flag is not None and token_flag is not None
                and "priced_count" in data and "unpriced_count" in data and "duration_s" in data):
            canonical = {"count": 0, "priced_count": 0, "unpriced_count": 0,
                         **{key: None for key in TOKENS}, "tokens": None, "duration_s": 0.0,
                         "cost_usd": None, "cost_known": cost_flag is True,
                         "tokens_known": token_flag is True}
            return {"canonical": canonical, "malformed": False, "counts_valid": True,
                    "anchor_valid": False, "known_empty": False, "cost_state": "unknown",
                    "tokens_known": token_flag is True}
        return {"canonical": _unknown_descendants(), "malformed": False, "counts_valid": False,
                "anchor_valid": False, "known_empty": False, "cost_state": "unknown",
                "tokens_known": False}
    counts_complete = count is not None and priced is not None and unpriced is not None
    counts_valid = False
    if counts_complete:
        if priced + unpriced != count:
            return {"canonical": _unknown_descendants(), "malformed": True, "counts_valid": False,
                    "anchor_valid": False, "known_empty": False, "cost_state": "unknown",
                    "tokens_known": False}
        counts_valid = True
    canon_priced = priced if counts_complete else None
    canon_unpriced = unpriced if counts_complete else None
    marked = (lower_flag is True and counts_complete and unpriced > 0
              and cost_flag is False and cost is not None and cost > 0)
    if marked:
        cost_state, cost_known_c, cost_c = "lower", False, cost
    elif counts_complete:
        if unpriced == 0:
            if cost_flag is True and priced > 0 and cost is not None:
                cost_state, cost_known_c, cost_c = "full", True, cost
            elif cost_flag is True and priced == 0:
                cost_state, cost_known_c, cost_c = "full", True, None
            else:
                cost_state, cost_known_c = "unknown", False
                cost_c = cost if (priced > 0 and cost is not None) else None
        elif cost_flag is not True:
            if priced == 0:
                if cost in (None, 0):
                    cost_state, cost_known_c, cost_c = "mixed", False, None
                else:
                    # * Keep the nonzero price so the contradictory priced==0 state stays unknown on reparse.
                    cost_state, cost_known_c, cost_c = "unknown", False, cost
            elif cost is not None:
                cost_state, cost_known_c, cost_c = "mixed", False, cost
            else:
                cost_state, cost_known_c, cost_c = "unknown", False, None
        else:
            if priced == 0:
                if cost in (None, 0):
                    # * A known-cost flag beside unpriced-only work is contradictory, not a mixed anchor.
                    return {"canonical": _unknown_descendants(), "malformed": True, "counts_valid": False,
                            "anchor_valid": False, "known_empty": False, "cost_state": "unknown",
                            "tokens_known": False}
                # * Keep the nonzero price so the contradictory priced==0 state stays unknown on reparse.
                cost_state, cost_known_c, cost_c = "unknown", False, cost
            else:
                # * Drop a numeric partial price here so canonicalization cannot become a clean mixed anchor.
                cost_state, cost_known_c, cost_c = "unknown", False, None
    else:
        cost_state, cost_known_c, cost_c = "unknown", False, cost
    typed_pair = typed["input_tokens"] is not None and typed["output_tokens"] is not None
    typed_sum = (typed["input_tokens"] + typed["output_tokens"]) if typed_pair else None
    reconciled = reconciled_flag is True
    tokens_consistent = True
    if explicit_tokens is not None:
        tokens_c = explicit_tokens
        if typed_pair and explicit_tokens != typed_sum and not reconciled:
            tokens_consistent = False
    else:
        tokens_c = typed_sum
    if tokens_c is None:
        tokens_consistent = False
    tokens_known_c = (token_flag is True and count is not None and count > 0
                      and tokens_consistent and tokens_c is not None)
    canonical = {"count": count, "priced_count": canon_priced, "unpriced_count": canon_unpriced,
                 **typed, "tokens": tokens_c, "duration_s": 0.0 if duration is None else duration,
                 "cost_usd": cost_c, "cost_known": cost_known_c, "tokens_known": tokens_known_c}
    if marked:
        canonical["cost_lower_bound"] = True
    if reconciled and explicit_tokens is not None and typed_pair and explicit_tokens != typed_sum:
        canonical["tokens_reconciled"] = True
    return {"canonical": canonical, "malformed": False, "counts_valid": counts_valid,
            "anchor_valid": counts_valid and count > 0, "known_empty": False,
            "cost_state": cost_state, "tokens_known": tokens_known_c}


def _descendants(raw: Any, *, allow_lower_bound: bool = True) -> dict[str, Any]:
    """Public canonical nested aggregate; internal baseline markers never leak."""
    return _parse_descendants(raw, allow_lower_bound=allow_lower_bound)["canonical"]


def _nested_count_value(nested: dict[str, Any], key: str) -> int | None:
    value = nested.get(key)
    if value is None and nested.get("count") == 0:
        return 0
    return value


def _nested_token_value(nested: dict[str, Any], key: str) -> int | None:
    value = nested.get(key)
    if value is None and nested.get("count") == 0:
        return 0
    return value


def _nested_tokens_value(nested: dict[str, Any]) -> int | None:
    value = _tokens(nested.get("tokens"))
    if value is not None:
        return value
    if nested.get("count") == 0:
        return 0
    inputs, outputs = nested.get("input_tokens"), nested.get("output_tokens")
    if inputs is not None and outputs is not None:
        return inputs + outputs
    return None


def _nested_priced_sum(nested: dict[str, Any]) -> float | None:
    cost = nested.get("cost_usd")
    if cost is not None:
        return cost
    if nested.get("count") == 0:
        return 0.0
    priced, unpriced = nested.get("priced_count"), nested.get("unpriced_count")
    if priced == 0 and unpriced is not None:
        return 0.0
    return None


def _nested_cost_fields(nested: dict[str, Any]) -> dict[str, Any]:
    fields = {"cost_usd": nested.get("cost_usd"), "cost_known": nested.get("cost_known") is True}
    if nested.get("cost_lower_bound") is True:
        fields["cost_lower_bound"] = True
    return fields


def _pack_nested_baseline(canonical: dict[str, Any], *, quarantined: bool = False,
                          cost_untrusted: bool = False, tokens_untrusted: bool = False) -> dict[str, Any]:
    internal = {"quarantined", "cost_untrusted", "tokens_untrusted"}
    nested = {key: value for key, value in canonical.items() if key not in internal}
    unpriced = nested.get("unpriced_count")
    if cost_untrusted or (type(unpriced) is int and unpriced > 0):
        # * Keep a numeric HWM parseable as unknown/mixed without a contradictory known-cost flag.
        nested["cost_known"] = False
    if quarantined:
        nested["quarantined"] = True
    if cost_untrusted:
        nested["cost_untrusted"] = True
    if tokens_untrusted:
        nested["tokens_untrusted"] = True
    return nested


def _baseline_flags(raw: Any) -> tuple[bool, bool, bool]:
    data = raw if isinstance(raw, dict) else {}
    return (data.get("quarantined") is True, data.get("cost_untrusted") is True,
            data.get("tokens_untrusted") is True)


def _token_public_fields(nested: dict[str, Any]) -> dict[str, Any]:
    fields = {key: nested.get(key) for key in TOKENS}
    fields["tokens"] = nested.get("tokens")
    fields["tokens_known"] = nested.get("tokens_known") is True and fields["tokens"] is not None
    if nested.get("tokens_reconciled") is True:
        fields["tokens_reconciled"] = True
    return fields


def _unknown_token_delta() -> dict[str, Any]:
    return {**{key: None for key in TOKENS}, "tokens": None, "tokens_known": False}


def _nested_anchor_monotonic(cur: dict[str, Any], prev: dict[str, Any]) -> bool:
    for key in _NESTED_COUNTS:
        before, after = prev.get(key), cur.get(key)
        if before is not None and (type(after) is not int or after < before):
            return False
    if (cur.get("duration_s") or 0.0) + 1e-9 < (prev.get("duration_s") or 0.0):
        return False
    p_cost, c_cost = _nested_priced_sum(prev), _nested_priced_sum(cur)
    if p_cost is not None and (c_cost is None or c_cost + 1e-12 < p_cost):
        return False
    p_tokens, c_tokens = _nested_tokens_value(prev), _nested_tokens_value(cur)
    if prev.get("tokens_known") is True:
        if cur.get("tokens_known") is not True:
            return False
        if p_tokens is not None and (c_tokens is None or c_tokens < p_tokens):
            return False
    elif p_tokens is not None and prev.get("count") is not None:
        if c_tokens is None or c_tokens < p_tokens:
            return False
    for key in TOKENS:
        before, after = prev.get(key), cur.get(key)
        if before is not None and (after is None or after < before):
            return False
    return True


def _advance_descendants(current_raw: Any, previous_raw: Any) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    prev_has = isinstance(previous_raw, dict) and bool(previous_raw)
    cur_has = isinstance(current_raw, dict) and bool(current_raw)
    if not prev_has and not cur_has:
        return None, None
    prev_parse = _parse_descendants(previous_raw) if prev_has else None
    prev_canon = prev_parse["canonical"] if prev_parse is not None else None
    prev_q, prev_cu, prev_tu = _baseline_flags(previous_raw)
    if prev_has:
        if prev_q or prev_parse["malformed"] or not prev_parse["anchor_valid"]:
            prev_state = "quarantined"
        else:
            prev_state = "anchor"
    else:
        prev_state = "absent"
    cur_parse = _parse_descendants(current_raw) if cur_has else None
    cur_canon = cur_parse["canonical"] if cur_parse is not None else None
    cur_anchor = bool(cur_has and cur_parse is not None and cur_parse["anchor_valid"])
    if prev_state == "absent":
        if not cur_has:
            return None, None
        if not cur_anchor:
            return _unknown_descendants(), _pack_nested_baseline(_unknown_descendants(), quarantined=True)
        if cur_parse["known_empty"]:
            return None, _pack_nested_baseline(cur_canon)
        cost_untrusted = cur_parse["cost_state"] == "unknown"
        tokens_untrusted = cur_canon.get("tokens_known") is not True
        return _unknown_descendants(), _pack_nested_baseline(
            cur_canon, cost_untrusted=cost_untrusted, tokens_untrusted=tokens_untrusted)
    if prev_state == "quarantined":
        keep = _pack_nested_baseline(prev_canon, quarantined=True,
                                     cost_untrusted=prev_cu, tokens_untrusted=prev_tu)
        if not cur_anchor or not _nested_anchor_monotonic(cur_canon, prev_canon):
            return _unknown_descendants(), keep
        cost_untrusted = cur_parse["cost_state"] == "unknown"
        tokens_untrusted = cur_canon.get("tokens_known") is not True
        return _unknown_descendants(), _pack_nested_baseline(
            cur_canon, cost_untrusted=cost_untrusted, tokens_untrusted=tokens_untrusted)
    # * Clean anchor: structural regressions quarantine the whole nested baseline with its HWM.
    hwm = _pack_nested_baseline(prev_canon, quarantined=True,
                                cost_untrusted=prev_cu, tokens_untrusted=prev_tu)
    if not cur_anchor:
        return _unknown_descendants(), hwm
    for key in _NESTED_COUNTS:
        if cur_canon[key] < prev_canon[key]:
            return _unknown_descendants(), hwm
    if (cur_canon["duration_s"] or 0.0) + 1e-9 < (prev_canon["duration_s"] or 0.0):
        return _unknown_descendants(), hwm
    count_deltas = {key: cur_canon[key] - prev_canon[key] for key in _NESTED_COUNTS}
    duration_delta = (cur_canon["duration_s"] or 0.0) - (prev_canon["duration_s"] or 0.0)
    priced_delta = count_deltas["priced_count"]
    unpriced_delta = count_deltas["unpriced_count"]
    p_cost, c_cost = _nested_priced_sum(prev_canon), _nested_priced_sum(cur_canon)
    p_cost_fields = _nested_cost_fields(prev_canon)
    c_cost_fields = _nested_cost_fields(cur_canon)
    p_state, c_state = prev_parse["cost_state"], cur_parse["cost_state"]
    p_cost_trusted = (not prev_cu) and p_state in ("full", "mixed", "lower")
    cost_delta_lower = False
    if p_cost_trusted:
        if c_state == "unknown" or p_cost is None or c_cost is None or c_cost + 1e-12 < p_cost:
            cost_delta_usd, cost_delta_known, cost_baseline, cost_untrusted_new = None, False, p_cost_fields, True
        elif c_state == "lower":
            if priced_delta == 0 and unpriced_delta == 0:
                if c_cost > p_cost + 1e-12:
                    cost_delta_usd, cost_delta_known, cost_baseline, cost_untrusted_new = (
                        None, False, p_cost_fields, True)
                else:
                    cost_delta_usd, cost_delta_known, cost_baseline, cost_untrusted_new = (
                        None, False, c_cost_fields, False)
            elif priced_delta > 0 and unpriced_delta == 0:
                cost_delta_usd, cost_delta_known, cost_baseline, cost_untrusted_new = (
                    round(c_cost - p_cost, 9), True, c_cost_fields, False)
            elif c_cost > p_cost + 1e-12:
                # * Confirmed growth beside incomplete rows is a lower bound, not a new exact price.
                cost_delta_usd, cost_delta_known, cost_baseline, cost_untrusted_new = (
                    round(c_cost - p_cost, 9), False, c_cost_fields, False)
                cost_delta_lower = True
            else:
                cost_delta_usd, cost_delta_known, cost_baseline, cost_untrusted_new = (
                    None, False, c_cost_fields, False)
        elif priced_delta == 0 and c_cost > p_cost + 1e-12:
            cost_delta_usd, cost_delta_known, cost_baseline, cost_untrusted_new = None, False, p_cost_fields, True
        elif p_state == "full" and c_state == "full":
            cost_delta_usd, cost_delta_known, cost_baseline, cost_untrusted_new = (
                round(c_cost - p_cost, 9), True, c_cost_fields, False)
        elif p_state == "full" and c_state == "mixed":
            cost_delta_usd, cost_delta_known, cost_baseline, cost_untrusted_new = None, False, c_cost_fields, False
        elif p_state in ("mixed", "lower") and c_state == "mixed":
            if unpriced_delta > 0:
                cost_delta_usd, cost_delta_known, cost_baseline, cost_untrusted_new = None, False, c_cost_fields, False
            elif priced_delta > 0:
                cost_delta_usd, cost_delta_known, cost_baseline, cost_untrusted_new = (
                    round(c_cost - p_cost, 9), True, c_cost_fields, False)
            elif c_cost > p_cost + 1e-12:
                cost_delta_usd, cost_delta_known, cost_baseline, cost_untrusted_new = None, False, p_cost_fields, True
            else:
                cost_delta_usd, cost_delta_known, cost_baseline, cost_untrusted_new = None, False, c_cost_fields, False
        else:
            cost_delta_usd, cost_delta_known, cost_baseline, cost_untrusted_new = None, False, p_cost_fields, True
    else:
        if c_state in ("full", "mixed", "lower"):
            if p_cost is not None and (c_cost is None or c_cost + 1e-12 < p_cost):
                cost_delta_usd, cost_delta_known, cost_baseline, cost_untrusted_new = None, False, p_cost_fields, True
            else:
                cost_delta_usd, cost_delta_known, cost_baseline, cost_untrusted_new = None, False, c_cost_fields, False
        else:
            cost_delta_usd, cost_delta_known, cost_baseline, cost_untrusted_new = None, False, p_cost_fields, True
    p_token_fields = _token_public_fields(prev_canon)
    c_token_fields = _token_public_fields(cur_canon)
    if cur_parse["known_empty"]:
        # * A clean zero-descendant anchor has no token total but is explicitly known empty.
        c_token_fields["tokens_known"] = True
    p_tokens_val, c_tokens_val = _nested_tokens_value(prev_canon), _nested_tokens_value(cur_canon)
    p_tokens_trusted = (not prev_tu) and prev_canon.get("tokens_known") is True
    if p_tokens_trusted:
        if cur_canon.get("tokens_known") is True:
            regression = p_tokens_val is None or c_tokens_val is None or c_tokens_val < p_tokens_val
            if not regression:
                for key in TOKENS:
                    before, after = prev_canon.get(key), cur_canon.get(key)
                    if before is not None and (after is None or after < before):
                        regression = True
                        break
            if regression:
                token_delta = _unknown_token_delta()
                token_baseline = p_token_fields
                tokens_untrusted_new = True
            else:
                typed_delta = {}
                for key in TOKENS:
                    before, after = prev_canon.get(key), cur_canon.get(key)
                    typed_delta[key] = after - before if before is not None and after is not None else None
                token_delta = dict(typed_delta, tokens=c_tokens_val - p_tokens_val, tokens_known=True)
                if (typed_delta["input_tokens"] is not None and typed_delta["output_tokens"] is not None
                        and typed_delta["input_tokens"] + typed_delta["output_tokens"]
                        != token_delta["tokens"]):
                    token_delta["tokens_reconciled"] = True
                token_baseline = c_token_fields
                tokens_untrusted_new = False
        else:
            token_delta = _unknown_token_delta()
            token_baseline = p_token_fields
            tokens_untrusted_new = True
    elif cur_canon.get("tokens_known") is True:
        stale = p_tokens_val is not None and (c_tokens_val is None or c_tokens_val < p_tokens_val)
        if not stale:
            for key in TOKENS:
                before, after = prev_canon.get(key), cur_canon.get(key)
                if before is not None and (after is None or after < before):
                    stale = True
                    break
        if stale:
            token_delta = _unknown_token_delta()
            token_baseline = p_token_fields
            tokens_untrusted_new = True
        else:
            token_delta = _unknown_token_delta()
            token_baseline = c_token_fields
            tokens_untrusted_new = False
    else:
        token_delta = _unknown_token_delta()
        token_baseline = p_token_fields
        tokens_untrusted_new = True
    base = {key: cur_canon[key] for key in ("count", "priced_count", "unpriced_count", "duration_s")}
    base.update(cost_baseline)
    base.update(token_baseline)
    baseline_nested = _pack_nested_baseline(base, cost_untrusted=cost_untrusted_new,
                                            tokens_untrusted=tokens_untrusted_new)
    token_known = token_delta.get("tokens_known") is True
    token_change = token_known and (
        token_delta.get("tokens") not in (None, 0)
        or any(token_delta.get(key) not in (None, 0) for key in TOKENS)
        or token_delta.get("tokens_reconciled") is True)
    cost_change = (cost_delta_known or cost_delta_lower) and cost_delta_usd not in (None, 0, 0.0)
    propagate_unknown = (not token_known or tokens_untrusted_new or prev_tu
                         or cost_untrusted_new or prev_cu)
    has_count = any(count_deltas[key] != 0 for key in _NESTED_COUNTS)
    if not has_count and duration_delta <= 0 and not token_change and not cost_change and not propagate_unknown:
        return None, baseline_nested
    delta_nested = {"count": count_deltas["count"], "priced_count": count_deltas["priced_count"],
                    "unpriced_count": count_deltas["unpriced_count"], **token_delta,
                    "duration_s": duration_delta, "cost_usd": cost_delta_usd,
                    "cost_known": cost_delta_known}
    if cost_delta_lower:
        delta_nested["cost_lower_bound"] = True
    return delta_nested, baseline_nested


def _build_direct_baseline(token_fields: dict[str, Any], cost_fields: dict[str, Any], source: Any, *,
                           usage_known: bool, tokens_untrusted: bool, cost_untrusted: bool) -> dict[str, Any]:
    raw = {key: token_fields.get(key) for key in TOKENS}
    raw["cost_usd"] = cost_fields.get("cost_usd")
    raw["cost_known"] = cost_fields.get("cost_known") is True
    if cost_fields.get(_COST_LOWER_BOUND) is True:
        raw[_COST_LOWER_BOUND] = True
    baseline = normalize(raw, source)
    baseline["usage_known"] = usage_known
    if tokens_untrusted:
        baseline["_direct_tokens_untrusted"] = True
    if cost_untrusted:
        baseline["_direct_cost_untrusted"] = True
    return baseline


def _advance_direct_cost(cur: dict[str, Any], prev: dict[str, Any], prev_raw: Any
                         ) -> tuple[float | None, bool, bool, dict[str, Any], bool]:
    cur_value = cur.get("cost_usd")
    cur_known = cur.get("cost_known") is True and cur_value is not None
    cur_lower = (cur.get(_COST_LOWER_BOUND) is True and cur.get("cost_known") is False
                 and cur_value is not None)
    cur_fields = {"cost_usd": cur_value if (cur_known or cur_lower) else None,
                  "cost_known": cur_known, _COST_LOWER_BOUND: cur_lower}
    prev_value = prev.get("cost_usd")
    prev_known = prev.get("cost_known") is True and prev_value is not None
    prev_lower = (prev.get(_COST_LOWER_BOUND) is True and prev.get("cost_known") is False
                  and prev_value is not None)
    prev_fields = {"cost_usd": prev_value if (prev_known or prev_lower) else None,
                   "cost_known": prev_known, _COST_LOWER_BOUND: prev_lower}
    untrusted = (prev_raw.get("_direct_cost_untrusted") is True
                 if isinstance(prev_raw, dict) else True)
    if not (prev_known or prev_lower):
        untrusted = True
    if untrusted:
        if cur_known:
            if (prev_known or prev_lower) and cur_value < prev_value:
                return None, False, False, prev_fields, True
            return None, False, False, cur_fields, False
        if cur_lower:
            if (prev_known or prev_lower) and cur_value < prev_value:
                return None, False, False, prev_fields, True
            return None, False, False, cur_fields, False
        return None, False, False, prev_fields, True
    if not (cur_known or cur_lower) or cur_value < prev_value:
        return None, False, False, prev_fields, True
    if cur_lower and cur_value > prev_value:
        # * A trusted anchor proves at least this much new spend, even across a loss of pricing coverage.
        return round(cur_value - prev_value, 9), False, True, cur_fields, False
    if prev_known and cur_known:
        return round(cur_value - prev_value, 9), True, False, cur_fields, False
    # * Equal lower bounds and incomplete-to-complete transitions only re-anchor.
    return None, False, False, cur_fields, False


def _advance_direct(cur: dict[str, Any], previous: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    source = cur.get("source")
    prev_raw = previous if isinstance(previous, dict) else None
    prev_absent = prev_raw is None or not any(
        key in prev_raw for key in (*COUNTERS, "usage_known", "cost_known"))
    cur_tokens = {key: cur.get(key) for key in TOKENS}
    cur_value = cur.get("cost_usd")
    cur_known = cur.get("cost_known") is True and cur_value is not None
    cur_lower = (cur.get(_COST_LOWER_BOUND) is True and cur.get("cost_known") is False
                 and cur_value is not None)
    cur_cost = {"cost_usd": cur_value if (cur_known or cur_lower) else None,
                "cost_known": cur_known, _COST_LOWER_BOUND: cur_lower}
    cur_tokens_trusted = cur.get("usage_known") is True
    if prev_absent:
        tokens_untrusted = not cur_tokens_trusted
        cost_untrusted = not (cur_known or cur_lower)
        baseline = _build_direct_baseline(
            cur_tokens, cur_cost, source, usage_known=cur.get("usage_known") is True and not tokens_untrusted,
            tokens_untrusted=tokens_untrusted, cost_untrusted=cost_untrusted)
        return normalize({}, source), baseline
    prev = normalize(previous)
    prev_tokens = {key: prev.get(key) for key in TOKENS}
    prev_tokens_untrusted = prev_raw.get("_direct_tokens_untrusted") is True or prev.get("usage_known") is not True
    if not prev_tokens_untrusted:
        if cur_tokens_trusted:
            regression = False
            for key in ("input_tokens", "output_tokens"):
                before, after = prev_tokens.get(key), cur_tokens.get(key)
                if before is None or after is None or after < before:
                    regression = True
                    break
            if not regression:
                for key in TOKENS:
                    before, after = prev_tokens.get(key), cur_tokens.get(key)
                    if before is not None and (after is None or after < before):
                        regression = True
                        break
            if regression:
                token_deltas = {key: None for key in TOKENS}
                token_baseline = prev_tokens
                tokens_untrusted_new = True
            else:
                token_deltas = {
                    key: (cur_tokens[key] - prev_tokens[key]
                          if prev_tokens.get(key) is not None and cur_tokens.get(key) is not None else None)
                    for key in TOKENS}
                token_baseline = cur_tokens
                tokens_untrusted_new = False
        else:
            token_deltas = {key: None for key in TOKENS}
            token_baseline = prev_tokens
            tokens_untrusted_new = True
    elif cur_tokens_trusted:
        stale = False
        for key in TOKENS:
            before, after = prev_tokens.get(key), cur_tokens.get(key)
            if before is not None and (after is None or after < before):
                stale = True
                break
        if stale:
            token_deltas = {key: None for key in TOKENS}
            token_baseline = prev_tokens
            tokens_untrusted_new = True
        else:
            token_deltas = {key: None for key in TOKENS}
            token_baseline = cur_tokens
            tokens_untrusted_new = False
    else:
        token_deltas = {key: None for key in TOKENS}
        token_baseline = prev_tokens
        tokens_untrusted_new = True
    (cost_delta_usd, cost_delta_known, cost_delta_lower,
     cost_baseline, cost_untrusted_new) = _advance_direct_cost(cur, prev, prev_raw)
    delta_raw = {key: token_deltas[key] for key in TOKENS if token_deltas.get(key) is not None}
    if cost_delta_usd is not None and (cost_delta_known or cost_delta_lower):
        delta_raw["cost_usd"] = cost_delta_usd
        delta_raw["cost_known"] = cost_delta_known
        if cost_delta_lower:
            delta_raw[_COST_LOWER_BOUND] = True
    delta_direct = normalize(delta_raw, source)
    baseline_usage_known = (not tokens_untrusted_new and token_baseline.get("input_tokens") is not None
                            and token_baseline.get("output_tokens") is not None)
    baseline = _build_direct_baseline(
        token_baseline, cost_baseline, source or prev.get("source"),
        usage_known=baseline_usage_known, tokens_untrusted=tokens_untrusted_new,
        cost_untrusted=cost_untrusted_new)
    return delta_direct, baseline


def advance(current: dict[str, Any], previous: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return (delta, baseline) using strict canonical states and validated transitions."""
    source = current.get("source") if isinstance(current, dict) else None
    cur = normalize(current, source)
    delta_direct, baseline_direct = _advance_direct(cur, previous)
    prev_raw = previous if isinstance(previous, dict) else {}
    prev_nested = prev_raw.get("subagents") if isinstance(prev_raw.get("subagents"), dict) else None
    cur_nested = cur.get("subagents") if isinstance(cur.get("subagents"), dict) else None
    nested_delta, nested_baseline = _advance_descendants(cur_nested, prev_nested)
    delta_result = delta_direct
    if nested_delta is not None:
        delta_result["subagents"] = nested_delta
    baseline_result = baseline_direct
    if nested_baseline is not None:
        baseline_result["subagents"] = nested_baseline
    return delta_result, baseline_result


def normalize(data: Any = None, source: str | None = None) -> dict[str, Any]:
    raw = _object(data)
    usage = {key: _tokens(raw.get(key)) for key in TOKENS}
    if raw.get("cost_known", True) is True:
        cost = _number(raw.get("cost_usd"))
        lower_bound = False
    else:
        cost = _verified_lower_bound(raw, source)
        lower_bound = cost is not None
    known = usage["input_tokens"] is not None and usage["output_tokens"] is not None
    result = dict(usage, cost_usd=cost, cost_known=cost is not None and not lower_bound,
                  usage_known=known and raw.get("usage_known", True) is True, source=source)
    if lower_bound:
        result[_COST_LOWER_BOUND] = True
        result["cost_lower_bound"] = True
    nested = raw.get("subagents")
    if isinstance(nested, dict) and nested:
        effective_source = source if source is not None else raw.get("source")
        # * Only producer metadata or internal canonical snapshots may carry a nested lower bound.
        result["subagents"] = _descendants(
            nested, allow_lower_bound=effective_source in (None, "freehand.meta"))
    return result


def delta(current: dict[str, Any], previous: Any) -> dict[str, Any]:
    return advance(current, previous)[0]


def _records(path: Path, *, allow_array: bool = False) -> Iterator[dict[str, Any]]:
    try:
        stream = path.open("rb")
    except OSError:
        # * A missing capture leaves the verified relay report and child metadata available.
        return
    with stream:
        for line in stream:
            if allow_array:
                line = line.removeprefix(b"\xef\xbb\xbf").lstrip()
                if not line:
                    continue
                allow_array = False
                # * Claude can emit one JSON array spanning multiple lines. Keep JSONL providers streaming.
                if line.startswith(b"["):
                    stream.seek(0)
                    try:
                        records = json.load(stream)
                    except (ValueError, RecursionError):
                        stream.seek(0)
                        continue
                    yield from (_object(record) for record in records)
                    return
            try:
                yield _object(json.loads(line))
            except (ValueError, RecursionError):
                continue


def _split(raw: dict[str, Any], keys: tuple[str, str, str, str]) -> dict[str, Any]:
    # * Cursor CLI, Claude modelUsage and Pi report uncached input separately from reads and writes.
    plain, read, write, output = (_tokens(raw.get(key)) for key in keys)
    total = None if plain is None else plain + (read or 0) + (write or 0)
    return dict(input_tokens=total, cached_tokens=read, cache_write_tokens=write, output_tokens=output)


def _sum(rows: list[dict[str, Any]], *, optional: tuple[str, ...] = ()) -> dict[str, Any]:
    totals = {}
    for key in COUNTERS:
        values = [row[key] for row in rows if row.get(key) is not None]
        if values and (len(values) == len(rows) or key in optional):
            totals[key] = sum(values)
    return totals


def _acp_fields(payload: dict[str, Any]) -> dict[str, Any]:
    # * Only explicit usage counters measure billed tokens. The update's used/size describe context occupancy.
    raw = _object(payload.get("usage"))
    fields: dict[str, Any] = {}
    for key, names in _ACP_TOKENS.items():
        for name in names:
            value = _tokens(raw.get(name))
            if value is not None:
                fields[key] = value
                break
    if raw.get("cost_known") is False or payload.get("cost_known") is False:
        fields["cost_known"] = False
        return fields
    for item in (raw, payload):
        amount = _number(item.get("cost_usd"))
        cost = _object(item.get("cost"))
        if amount is None and cost.get("currency") == "USD":
            amount = _number(cost.get("amount"))
        if amount is not None:
            fields.update(cost_usd=amount, cost_known=True)
            break
    return fields


def _acp(records: Iterator[dict[str, Any]], session_id: str, prompt_id: int | str | None) -> dict[str, Any]:
    snapshot, terminal = {}, {}
    other_requests = set()
    for event in records:
        if event.get("jsonrpc") != "2.0" or "error" in event:
            continue
        method, key = event.get("method"), event.get("id")
        params, result = _object(event.get("params")), _object(event.get("result"))
        payload = _object(params.get("update")) if method == "session/update" else result
        foreign = any("sessionId" in obj and obj["sessionId"] != session_id
                      for obj in (event, params, payload, _object(payload.get("usage"))))
        if method == "session/update":
            if not session_id or params.get("sessionId") != session_id or foreign:
                continue
            if payload.get("sessionUpdate") == "usage_update":
                # * Partial snapshots replace only reported fields. Explicit unknown revokes a prior quote.
                fields = _acp_fields(payload)
                if fields.get("cost_known") is False:
                    snapshot.pop("cost_usd", None)
                snapshot.update(fields)
            continue
        if type(key) not in (int, str):
            continue
        if method is not None:
            if method != "session/prompt" or foreign:
                other_requests.add(key)
            elif prompt_id is None:
                prompt_id, terminal = key, {}
            continue
        # * Requests in the opposite direction can reuse IDs. A bound prompt ID takes precedence.
        matches = key == prompt_id if prompt_id is not None else key not in other_requests
        if foreign or not matches:
            continue
        if isinstance(result.get("usage"), dict) or "stopReason" in result:
            terminal = _acp_fields(result)
    # * A prompt response can supply final token counts while only the last update quotes a price.
    if any(key in terminal for key in TOKENS):
        snapshot = {key: value for key, value in snapshot.items() if key not in TOKENS}
    return {**snapshot, **terminal}


def _child_descendants(meta: dict[str, Any]) -> dict[str, Any] | None:
    mapping = (
        ("subagents_count", "count"),
        ("subagents_priced_count", "priced_count"),
        ("subagents_unpriced_count", "unpriced_count"),
        ("subagents_tokens", "tokens"),
        ("subagents_duration_s", "duration_s"),
        ("subagents_cost_usd", "cost_usd"),
        ("subagents_cost_known", "cost_known"),
        ("subagents_cost_lower_bound", "cost_lower_bound"),
        ("subagents_tokens_known", "tokens_known"),
        ("subagents_tokens_reconciled", "tokens_reconciled"),
        *(("subagents_" + key, key) for key in TOKENS),
    )
    raw = {nested: meta[flat] for flat, nested in mapping if flat in meta}
    if not raw:
        return None
    if type(raw.get("count")) is int and raw["count"] == 0:
        # * A child zero needs explicit knownness; missing or false flags prove nothing about descendants.
        if raw.get("cost_known") is not True or raw.get("tokens_known") is not True:
            return _unknown_descendants()
    return _descendants(raw)


def _child_usage(child: Path | dict[str, Any]) -> dict[str, Any]:
    if isinstance(child, dict):
        meta = child
    else:
        try:
            meta = _object(json.loads(child.read_bytes()))
        except (OSError, ValueError, RecursionError):
            return {}
    # * A confirmed zero-call snapshot can precede initialization of the individual counters.
    if (isinstance(child, dict) and _tokens(meta.get("model_calls")) == 0
            and not any(key in meta for key in COUNTERS)):
        meta = {**meta, **dict.fromkeys(COUNTERS, 0)}
    # * Invalid or absent metadata fields leave the JSONL counters intact. An explicit unknown price is binding.
    usage = normalize(meta)
    fields = {key: usage[key] for key in COUNTERS if usage[key] is not None}
    if usage["cost_known"] or meta.get("cost_known") is False:
        fields["cost_known"] = usage["cost_known"]
    if usage.get(_COST_LOWER_BOUND) is True:
        fields[_COST_LOWER_BOUND] = True
    if meta.get("usage_known") is False:
        fields["usage_known"] = False
    nested = _child_descendants(meta)
    if nested is not None:
        fields["subagents"] = nested
    return fields


def _with_report(provider: str, data: dict[str, Any], source: str | None,
                 report: dict[str, Any] | None) -> dict[str, Any]:
    usage = normalize(data, source)
    if not report:
        return usage
    # * The relay repeats the attempt totals. Only its exact top-level numeric fields can fill gaps.
    missing = {}
    for key in COUNTERS:
        if usage[key] is not None:
            continue
        validate = _number if key == "cost_usd" else _tokens
        lower = validate(report.get("usage_" + key))
        upper = validate(report.get("USAGE_" + key.upper()))
        if lower is not None and upper is not None and lower != upper:
            continue
        value = lower if lower is not None else upper
        if value is None:
            continue
        if key == "cost_usd":
            flags = (report.get("usage_cost_known"), report.get("USAGE_COST_KNOWN"))
            if data.get("cost_known", True) is not True or any(flag is False for flag in flags):
                continue
            # * Legacy Freehand reports also use zero for an unknown price.
            if provider == "Freehand" and value == 0 and not any(flag is True for flag in flags):
                continue
        missing[key] = value
    if not missing:
        return usage
    return normalize({**data, **missing}, source or "agentrelay.report")


def read(provider: str, path: Path | None, session_id: str, child: Path | dict[str, Any] | None, *,
         report: dict[str, Any] | None = None, prompt_id: int | str | None = None) -> dict[str, Any]:
    """Read the final attempt only. A decoded child snapshot is already bound to its owned session header."""
    result = {}
    messages = []
    session_path = None
    records = _records(path, allow_array=provider == "Claude") if path else iter(())
    if provider in ("Dsh", "Kimi"):
        result = _acp(records, session_id, prompt_id)
        return _with_report(provider, result, provider.lower() + ".acp" if result else None, report)
    for event in records:
        kind = event.get("type")
        if provider == "Freehand" and kind == "session":
            if event.get("id") != session_id or (isinstance(child, dict) and session_path is not None):
                if isinstance(child, dict):
                    # * A conflicting stream cannot take away an independently verified snapshot.
                    result = {}
                    break
                return normalize()
            session_path = event.get("path")
        if provider == "Codex" and kind == "turn.completed":
            raw = _object(event.get("usage"))
            messages.append(normalize(dict(input_tokens=raw.get("input_tokens"),
                                           cached_tokens=raw.get("cached_input_tokens"),
                                           cache_write_tokens=raw.get("cache_write_input_tokens"),
                                           output_tokens=raw.get("output_tokens"),
                                           reasoning_tokens=raw.get("reasoning_output_tokens"))))
        elif provider == "Pi" and kind == "message_end":
            message = _object(event.get("message"))
            if message.get("role") == "assistant":
                raw = _object(message.get("usage"))
                row = _split(raw, ("input", "cacheRead", "cacheWrite", "output"))
                row["cost_usd"] = _number(_object(raw.get("cost")).get("total"))
                messages.append(row)
        elif kind == "result":
            raw = _object(event.get("usage"))
            if provider == "Cursor":
                result = _split(raw, ("inputTokens", "cacheReadTokens", "cacheWriteTokens", "outputTokens"))
            elif provider == "Claude":
                keys = ("inputTokens", "cacheReadInputTokens", "cacheCreationInputTokens", "outputTokens")
                result = _sum([_split(_object(model), keys) for model in _object(event.get("modelUsage")).values()])
                result["cost_usd"] = event.get("total_cost_usd")
            elif provider == "Freehand":
                if isinstance(child, dict) and session_path and event.get("session", session_path) != session_path:
                    continue
                # * Provider results cannot forge producer provenance or metadata-only fields.
                keys = (*COUNTERS, "cost_known", "usage_known", "subagents")
                result = {key: raw[key] for key in keys if key in raw}
                if isinstance(result.get("subagents"), dict):
                    # * Raw JSONL nested aggregates never supply lower-bound provenance.
                    result["subagents"] = {key: value for key, value in result["subagents"].items()
                                           if key not in ("cost_lower_bound", "_cost_lower_bound")}
    source = provider.lower() + ".result"
    if provider == "Codex":
        result = _sum(messages, optional=("cached_tokens", "cache_write_tokens", "reasoning_tokens"))
        source = "codex.turn.completed"
    elif provider == "Pi":
        return _with_report(provider, _sum(messages), "pi.message_end", report)
    elif provider == "Freehand":
        # * Older JSONL results omit cost_known and use zero even for an unpriced session.
        if "cost_known" not in result and result.get("cost_usd") == 0:
            result = dict(result, cost_usd=None)
        meta = _child_usage(child) if child is not None else {}
        if meta:
            if isinstance(child, dict) and session_path:
                # * The owned result and snapshot are cumulative for the same child. Relay fields and
                # * resume deltas are not: compare neither with the cumulative high-water marks.
                prior = normalize(result, source)
                for key in COUNTERS:
                    if prior[key] is not None and key in meta:
                        meta[key] = max(meta[key], prior[key])
            result = {**result, **meta}
            source = "freehand.meta"
    return _with_report(provider, result, source if result else None, report)


def _price(cost: float | None, known: bool, tokens: int | None, tokens_known: bool, *,
           include_tokens: bool = False) -> str:
    token_text = f"{tokens:,}{'' if tokens_known else '+'} tok" if tokens is not None else "tokens unknown"
    if cost is None:
        return f"{token_text}, cost unknown" if tokens is not None else "cost unknown"
    amount = f"${cost:.6g}{'' if known else '+'}"
    return f"{token_text} · {amount}" if include_tokens else amount


def _delegated_price(meta: dict[str, Any]) -> tuple[float | None, bool]:
    # * Older snapshots already carry the sum of priced jobs, even when they lack the two counts.
    cost = _number(meta.get("subagents_cost_usd"))
    unpriced = meta.get("subagents_unpriced_count")
    if unpriced and meta.get("subagents_priced_count") == 0 and not cost:
        cost = None
    complete = not unpriced and meta.get("subagents_cost_known", True) is True
    return cost, complete and (cost is not None or not meta.get("subagents_count"))


def delegation_cost(meta: dict[str, Any], *, include_tokens: bool = False) -> str:
    return _price(*_delegated_price(meta), _tokens(meta.get("subagents_tokens")),
                  meta.get("subagents_tokens_known") is True, include_tokens=include_tokens)


def cost_at_api_prices(meta: dict[str, Any], *, run: bool = False) -> bool:
    """Whether the recorded session or run amount includes subscription usage."""
    key = "run_cost_at_api_prices" if run else "cost_at_api_prices"
    if key in meta:
        return meta[key] is True
    # * Legacy auth can identify the failed request rather than an earlier priced call.
    if meta.get("status") == "error" and meta.get("model_retry") is not None and meta.get("run_cost_usd") in (0, None):
        return False
    # * Only a single call can tie legacy Coding provenance to the last run.
    if run and meta.get("model_calls") == 1 and "cost_at_api_prices" in meta:
        return meta["cost_at_api_prices"] is True
    return meta.get("auth") == "chatgpt" or (meta.get("model_calls") == 1 and providers.kimi_coding(meta))


def breakdown(root: dict[str, Any], totals: dict[str, Any]) -> dict[str, Any]:
    """Use the same session totals for live usage, replay and the workbench's stored sessions."""
    cost = _number(root.get("cost_usd")) if root.get("cost_known", True) is True else None
    inputs, outputs = _tokens(root.get("input_tokens")), _tokens(root.get("output_tokens"))
    root_tokens = (inputs or 0) + (outputs or 0) if inputs is not None or outputs is not None else None
    root_complete = inputs is not None and outputs is not None
    if not root_tokens and root.get("model_calls") == 0:
        # * An empty root starts at zero before the provider has reported a price or any token counts.
        root_tokens = None
        if cost == 0:
            cost = None
    delegated, complete = _delegated_price(totals)
    tokens = _tokens(totals.get("subagents_tokens"))
    team_tokens = [n for n in (root_tokens, tokens) if n is not None]
    tokens_known = root_complete and (not totals.get("subagents_count") or totals.get("subagents_tokens_known") is True)
    prices = [amount for amount in (cost, delegated) if amount is not None]
    team = round(sum(prices), 9) if prices else None
    team_known = cost is not None and complete
    prefix = "≈" if cost is not None and cost_at_api_prices(root) else ""
    return {
        "root_cost_usd": cost, "root_cost_known": cost is not None,
        "root_cost_text": prefix + _price(cost, True, root_tokens, root_complete),
        "subagents_cost_text": delegation_cost(totals),
        "team_cost_usd": team, "team_cost_known": team_known,
        "team_cost_text": prefix + _price(team, team_known, sum(team_tokens) if team_tokens else None, tokens_known),
    }


class Ledger:
    """Fold complete terminal rows once per job, independently of transcript edits and rewinds."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.offset = 0
        self.seen: set[str] = set()
        # * Only unmatched launches can need a large composed document on reopen.
        self.unpublished: dict[str, str] = {}
        self.totals: dict[str, Any] = dict.fromkeys((*COUNTERS, "tokens"))
        self.duration = 0.0
        self.tokens_known = True
        self.priced_count = self.unpriced_count = 0
        self.nested_count = 0
        self.counts_known = True
        self.cost_complete = True
        self.cost_lower_bound = False
        self.direct_tokens: int | None = None
        self.nested_tokens: int | None = None

    def _record(self, event: dict[str, Any]) -> None:
        key = event.get("job_id")
        if event.get("kind") != "subagent_job" or not isinstance(key, str) or not key or key in self.seen:
            return
        if event.get("state") != "terminal":
            if (event.get("state") == "queued" and event.get("provider") == "Freehand"
                    and isinstance(event.get("artifact_dir"), str)):
                self.unpublished[key] = event["artifact_dir"]
            return
        self.unpublished.pop(key, None)
        self.seen.add(key)
        result = _object(event.get("result"))
        usage = normalize(event.get("usage", result.get("usage")))
        self.duration += _number(event.get("duration_s", result.get("duration_s"))) or 0
        self.tokens_known &= usage["usage_known"]
        if usage["cost_known"]:
            self.priced_count += 1
        else:
            self.unpriced_count += 1
        if (usage.get(_COST_LOWER_BOUND) is True and usage["cost_usd"] is not None
                and usage["cost_usd"] > 0):
            self.cost_lower_bound = True
        for field in COUNTERS:
            if usage[field] is not None:
                self.totals[field] = (self.totals[field] or 0) + usage[field]
        row_tokens = [value for value in (usage["input_tokens"], usage["output_tokens"])
                      if value is not None]
        if row_tokens:
            self.direct_tokens = (self.direct_tokens or 0) + sum(row_tokens)
        nested = usage.get("subagents")
        if isinstance(nested, dict):
            self._fold_nested(nested)
        tokens = None
        if self.direct_tokens is not None or self.nested_tokens is not None:
            tokens = (self.direct_tokens or 0) + (self.nested_tokens or 0)
        self.totals["tokens"] = tokens

    def _fold_nested(self, nested: dict[str, Any]) -> None:
        count = nested.get("count")
        priced, unpriced = nested.get("priced_count"), nested.get("unpriced_count")
        if count is not None:
            self.nested_count += count
        if count is None or priced is None or unpriced is None or priced + unpriced != count:
            self.counts_known = False
            self.cost_complete = False
        else:
            self.priced_count += priced
            self.unpriced_count += unpriced
        if nested.get("cost_known") is not True:
            self.cost_complete = False
        lower_bound = nested.get("cost_lower_bound") is True
        cost = _number(nested.get("cost_usd"))
        if cost is not None and (priced is None or priced > 0 or lower_bound):
            self.totals["cost_usd"] = (self.totals["cost_usd"] or 0) + cost
            if lower_bound:
                self.cost_lower_bound = True
        elif priced is not None and priced > 0 and cost is None:
            self.cost_complete = False
        self.tokens_known &= nested.get("tokens_known") is True
        for field in TOKENS:
            value = _tokens(nested.get(field))
            if value is not None:
                self.totals[field] = (self.totals[field] or 0) + value
        nested_tokens = _nested_tokens_value(nested)
        if nested_tokens is not None:
            self.nested_tokens = (self.nested_tokens or 0) + nested_tokens
        duration = _number(nested.get("duration_s"))
        if duration is not None:
            self.duration += duration

    def snapshot(self) -> dict[str, Any]:
        try:
            with self.path.open("rb") as stream:
                stream.seek(self.offset)
                for line in stream:
                    if not line.endswith(b"\n"):
                        break
                    self.offset += len(line)
                    if b"subagent_job" in line:
                        try:
                            self._record(_object(json.loads(line)))
                        except (ValueError, RecursionError):
                            continue
        except FileNotFoundError:
            pass
        priced = self.priced_count if self.counts_known else None
        unpriced = self.unpriced_count if self.counts_known else None
        cost_known = self.cost_complete and self.counts_known and self.unpriced_count == 0
        values = dict(self.totals, count=len(self.seen) + self.nested_count,
                      duration_s=round(self.duration, 3), priced_count=priced, unpriced_count=unpriced,
                      tokens_known=self.tokens_known, cost_known=cost_known)
        if self.cost_lower_bound:
            values["cost_lower_bound"] = True
        if (values["tokens_known"] is True and values["tokens"] is not None
                and values["input_tokens"] is not None and values["output_tokens"] is not None
                and values["input_tokens"] + values["output_tokens"] != values["tokens"]):
            # * Explicit aggregate tokens stay authoritative when the typed breakdown cannot reconstruct them.
            values["tokens_reconciled"] = True
        if values["cost_usd"] is not None:
            values["cost_usd"] = round(values["cost_usd"], 9)
        return {"subagents_" + key: value for key, value in values.items()}
