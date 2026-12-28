"""Verify the measured stage, JUnit population and worker evidence independently."""

from __future__ import annotations

import hashlib
import json
import math
import re
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

from inputs import sha256

HISTORY = "test_durations.json"
CONTAIN = {
    "test_background_server_records_mode_and_reuses_only_matching_requests",
    "test_settings_polling_tolerates_concurrent_credential_saves_on_windows",
    "test_expired_handshake_and_pending_request_allow_fresh_request",
}
INVALID = (
    OSError,
    ValueError,
    TypeError,
    KeyError,
    IndexError,
    AttributeError,
    OverflowError,
    RecursionError,
)


class InvalidEvidence(ValueError):
    """Only fixed diagnostics may be copied to the public summary."""


def check(condition, reason: str) -> None:
    if not condition:
        raise InvalidEvidence(reason)


def digest(data) -> str:
    return hashlib.sha256(
        json.dumps(data, sort_keys=True, allow_nan=False).encode()
    ).hexdigest()


def _unique(pairs):
    data = dict(pairs)
    check(len(data) == len(pairs), "Duplicate JSON field")
    return data


def read(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique)
    check(isinstance(data, dict), "Expected JSON object")
    # * Python accepts NaN and overflowing exponents. They cannot enter an evidence record.
    json.dumps(data, allow_nan=False)
    return data


def _matches(data, **fields) -> bool:
    return all(type(data[k]) is type(v) and data[k] == v for k, v in fields.items())


def _sha(value) -> bool:
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) is not None


def _failure(row: dict, key: str, kind: str, text: str) -> dict:
    """Distinguish failing test identities from passing names in slow-test tables."""
    name = key.partition("[")[0].split("::")[-1]
    if name in CONTAIN:
        row["stop"] = name
    error = re.search(r"\b(?:[A-Za-z]+(?:Error|Exception)|TimeoutExpired)\b", text)
    message = error[0] if error else kind
    if not re.fullmatch(r"[\w.]+::[\w.]+(?:\[(?:ready|waiting)\])?", key):
        key = (
            f"{name}#{digest(key)[:12]}"
            if re.fullmatch(r"test_\w+", name)
            else digest(key)
        )
    item = {"test": key, "message": message}
    # * Record an OS error number without retaining the filename or the original exception text.
    code = re.search(r"\[(Errno|WinError) (\d{1,10})\]", text)
    if code:
        item[code[1].lower()] = int(code[2])
    if item not in row["failed_tests"]:
        row["failed_tests"].append(item)
    return item


def _redact(path: Path, content: bytes, row: dict) -> None:
    """A failed write must not truncate the only copy or hide a later shard's failure."""
    try:
        temp = path.with_suffix(".tmp")
        temp.write_bytes(content)
        temp.replace(path)
    except OSError as exc:
        row["errors"].append(f"Cannot redact evidence ({type(exc).__name__})")
        row.setdefault("stop", "Evidence write failed")


def _logs(path: Path, row: dict) -> None:
    """Retain aggregate diagnostics, never launcher arguments, assertion bodies or temporary paths."""
    shards = []
    for filename in ("test.log", "inventory.log"):
        file = path / filename
        if not file.exists():
            row["errors"].append(f"Missing {filename}")
            continue
        facts = []
        for line in file.read_text(encoding="utf-8", errors="replace").splitlines():
            line = re.sub(r"\x1b\[[0-9;]*m", "", line)
            if re.search(
                r"Timeout \(\d+:\d+:\d+\)!$|^timeout after \d+s|^E +(?:subprocess\.)?Timeout(?:Expired|Error)\b",
                line,
            ):
                row["errors"].append("Timeout detected in log")
            if re.match(
                r"^(?:Fatal Python error:|Windows fatal exception:|E +MemoryError\b|\[gw\d+\] node down)",
                line,
            ):
                row["errors"].append("Crash or out of memory")
            failure = re.match(
                r"^(?:\[gw\d+\] )?(FAILED|ERROR) (tests[/\\][^ :]+\.py::\S+)", line
            )
            if failure:
                key = re.sub(r"[/\\]", ".", failure[2]).replace(".py::", "::")
                facts.append(json.dumps(_failure(row, key, failure[1], line)))
            shard = re.fullmatch(r"=== Shard (\d+)/(\d+) \(exit (-?\d+)\) ===", line)
            if shard:
                shards.append(shard.groups())
                facts.append(line)
            elif re.fullmatch(r"violations=\d+ polls=\d+ writes=\d+ non200=\d+", line):
                facts.append(line)
            elif line.startswith("{'violation':"):
                flags = re.findall(
                    r"'(poll|writes|writer_done|rows|present|payload_home_ok|env_home_ok|file_exists)'"
                    r": (True|False|None|\d+)",
                    line,
                )
                facts.append(json.dumps(dict(flags)))
            elif re.fullmatch(
                r"[\d ,.]+(?:passed|skipped|failed|errors?)(?:[\w ,.:()]+)?", line
            ):
                facts.append(
                    " ".join(re.findall(r"\d+ (?:passed|skipped|failed|errors?)", line))
                )
        _redact(file, ("\n".join(facts) + "\n").encode(), row)
    n = row["workers"]
    expected = (
        [(str(i + 1), str(n), "0") for i in range(n)]
        if row["mode"] == "sharded"
        else []
    )
    if shards != expected:
        row["errors"].append("Missing, failed or unexpected shard processes")


def _junit(path: Path, row: dict) -> set[str]:
    """Count real cases per suite and deduplicate only cross-shard collection skips."""
    files = {p.name for p in path.glob("*.xml") if p.name != "probe.xml"}
    expected = {"junit.xml"}
    if row["mode"] == "sharded":
        expected = {f"shard-{i + 1}.xml" for i in range(row["workers"])}
    if files != expected:
        row["errors"].append("Missing or unexpected JUnit files")
    passed, skipped, timed = [], [], set()
    total = Counter()
    for filename in sorted(files):
        file = path / filename
        file_skips = set()
        try:
            root = ET.parse(file).getroot()
        except OSError as exc:
            row["errors"].append(f"Unreadable JUnit ({type(exc).__name__})")
            continue
        except (ET.ParseError, ValueError, LookupError):
            row["errors"].append("Malformed JUnit")
            continue
        suites = [root] if root.tag == "testsuite" else root.findall("testsuite")
        if (
            not suites
            or root.tag not in {"testsuite", "testsuites"}
            or sum(len(s.findall("testcase")) for s in suites)
            != len(root.findall(".//testcase"))
        ):
            row["errors"].append("Missing JUnit suite")
        for suite in suites:
            suite.attrib.pop("hostname", None)
            counts = Counter()
            skips = suite.get("skipped", "")
            if skips.isdecimal() and len(skips) <= 10:
                total["raw_skipped"] += int(skips)
            for case in suite.findall("testcase"):
                cls, name = case.get("classname", ""), case.get("name", "")
                key = f"{cls}::{name}"
                outcomes = [
                    item for item in case if item.tag in {"skipped", "failure", "error"}
                ]
                if len(outcomes) > 1 or not name.strip():
                    row["errors"].append("Malformed testcase")
                for item in outcomes:
                    if item.tag == "skipped":
                        if key in file_skips:
                            row["errors"].append("Repeated skip within one JUnit file")
                        file_skips.add(key)
                        skipped.append(key)
                        counts["skipped"] += 1
                        item.attrib.pop("message", None)
                    else:
                        counts[item.tag + "s"] += 1
                        text = item.get("message", "") + (item.text or "")
                        item.set(
                            "message", _failure(row, key, item.tag, text)["message"]
                        )
                    item.text = None
                if not outcomes:
                    passed.append(key)
                if cls.strip():
                    timed.add(key)
                elif not case.findall("skipped"):
                    row["errors"].append("Missing executed classname")
                counts["tests"] += 1
            if not counts["tests"] or any(
                suite.get(k) != str(counts[k])
                for k in ("tests", "skipped", "failures", "errors")
            ):
                row["errors"].append("JUnit suite counts disagree")
            total.update(counts)
        for node in root.iter():
            if node.tag in {"system-out", "system-err", "property"}:
                node.clear()
        _redact(file, ET.tostring(root, encoding="utf-8", xml_declaration=True), row)
    row["counts"] = {
        "total": total["tests"],
        "passed": len(passed),
        "skipped": total["skipped"],
        "failed": total["failures"] + total["errors"],
    }
    row["raw_skipped"] = total["raw_skipped"]
    row["corpus"] = {
        "exec_count": len(passed),
        "exec_unique": len(set(passed)),
        "executed_sha256": digest(sorted(passed)),
        "skipped_unique": len(set(skipped)),
        "skipped_sha256": digest(sorted(set(skipped))),
    }
    if (
        not passed
        or len(passed) != len(set(passed))
        or set(passed).intersection(skipped)
    ):
        row["errors"].append("Empty, duplicate or conflicting execution")
    if any(
        n > 1 and (not key.startswith("::") or row["mode"] != "sharded")
        for key, n in Counter(skipped).items()
    ):
        row["errors"].append("Repeated non-collection skip")
    return timed


def _report(path: Path, row: dict, state: dict) -> None:
    report = read(path / "report.json")
    cal = report["calibration"]
    if cal["timeout_stage"] is not None:
        row["stop"] = "timeout"
    metrics, ci = report["metrics"], report["ci"]
    counts = metrics.get("test_counts")
    if isinstance(counts, dict):
        row["reported_counts"] = {
            key: counts[key]
            for key in ("total", "passed", "failed", "skipped")
            if type(counts.get(key)) is int
        }
    if report.get("status") != "ok":
        # * A failed precondition can leave neither an inventory digest nor a JUnit file.
        if cal.get("failure_stage") == "inventory":
            stage_name = "inventory"
            code = cal.get("failure_code")
            if code not in (
                "environment_out_of_sync",
                "missing_psscriptanalyzer",
                "invalid_inventory",
            ):
                code = "inventory_failed"
        else:
            stage_name = "test" if cal.get("failure_stage") == "test" else "build"
            code = "stage_failed"
        row["failure_stage"] = cal["failure_stage"] = stage_name
        row["failure_code"] = cal["failure_code"] = code
        # * Runner failures can contain user paths. Keep machine fields and use the sanitized test diagnostics.
        for issue in report.get("issues", []):
            issue["message"] = "Calibration failure"
        for stage in report.get("stages", []):
            stage["note"] = "Calibration failure"
            details = stage.get("details") or {}
            if "headless_error" in details:
                details["headless_error"] = True
        _redact(path / "report.json", json.dumps(report, indent=2).encode(), row)
    check(
        _matches(report, schema_version=1, profile="Calibration"), "Unexpected profile"
    )
    check(
        _matches(cal, schema_version=1, run_id=row["run_id"], mode=row["mode"]),
        "Wrong attempt",
    )
    inventory = cal["inventory_sha256"]
    check(_sha(inventory), "Missing inventory")
    if ci.get("dirty") is not False or ci.get("head") != state["source"]["head"]:
        row["stop"] = "Source tree changed"
    if cal["history_sha256"] != state["history_sha256"]:
        row["stop"] = "History changed"
    row["inventory_sha256"] = inventory
    if inventory != state.get("inventory_sha256", inventory):
        row["stop"] = "Inventory changed"
    check(
        _matches(ci, passed=False, full_scope=False),
        "CI success claimed by calibration",
    )
    n, mode = row["workers"], row["mode"]
    check(
        _matches(ci["flags"], Fast=True, NoCache=True, SkipLaunch=True, TestWorkers=n)
        and ci["flags"].get("SelectiveTests", False) is False
        and "test_selection" not in metrics,
        "Wrong flags or selective execution",
    )
    check(_matches(metrics, queue_wait_ms=row["queue_wait_ms"]), "Queue wait mismatch")
    check(
        _matches(metrics["test_workers"], requested=n, selected=n, source="cli"),
        "Wrong worker count",
    )
    (stage,) = report["stages"]
    check(stage["name"] == "test", "Unexpected stage")
    duration = stage["duration_ms"]
    check(
        type(duration) is int
        and type(report["duration_ms"]) is int
        and 0 < duration <= report["duration_ms"],
        "Invalid test duration",
    )
    row["duration_ms"] = duration
    # * The host clock surrounds the entire build but excludes CIQD wait, just like the report clock.
    if "host" in row:
        check(
            report["duration_ms"] <= math.ceil(1000 * row["host"]["observed_s"]),
            "Report exceeds observed build time",
        )
    check(
        report["status"] == stage["status"] == "ok" and report["issues"] == [],
        "Unsuccessful or cached stage",
    )
    details = stage["details"]
    check(
        _matches(
            details,
            scope="Windows full core",
            suite="core",
            cache_scope="full",
            mode=mode,
            workers=n,
            shards=n,
            pytest_exit_code=0,
            runner="ci.py parallel" if mode == "sharded" else "pytest-xdist",
        )
        and "headless_error" not in details
        and "selection" not in details,
        "Incomplete scope or wrong runner",
    )
    for counts in (metrics["test_counts"], details["counts"]):
        check(
            _matches(counts, **row["counts"])
            and type(counts.get("errors", 0)) is int
            and counts.get("errors", 0) == 0
            and counts["failed"] == 0,
            "Report counts disagree with JUnit",
        )


def _xdist(path: Path, row: dict, state: dict, timed: set[str]) -> None:
    from _pytest.junitxml import bin_xml_escape, mangle_test_address

    data = read(path / "durations_report.json")
    timings, starts = data["durations"], data["worker_start_setup"]
    n, mode = row["workers"], row["mode"]
    check(
        isinstance(timings, dict) and isinstance(starts, dict) and 0 < len(starts) <= n,
        "Missing timing data",
    )
    keys = set()
    for nodeid, seconds in timings.items():
        startup = starts.get(nodeid, 0)
        check(
            all(
                type(value) in (int, float) and math.isfinite(value)
                for value in (seconds, startup)
            )
            and 0 <= startup <= seconds,
            "Invalid duration",
        )
        *parts, name = mangle_test_address(nodeid)
        keys.add(f"{'.'.join(parts)}::{bin_xml_escape(name)}")
    check(
        keys == timed and len(keys) == len(timings) and starts.keys() <= timings.keys(),
        "Incomplete timings",
    )
    row["timed_sha256"] = digest(sorted(timings))
    evidence = read(path / "evidence.json")
    config = {
        "mode": mode,
        "worker_count": n,
        "dist": "worksteal",
        "history_sha256": state["history_sha256"],
    }
    check(
        _matches(
            evidence,
            **config,
            schema_version=1,
            run_id=row["run_id"],
            scheduler="WorkStealingScheduling",
        ),
        "Wrong xdist configuration",
    )
    ids = {f"gw{i}" for i in range(n)}
    check(
        isinstance(evidence["configured"], list)
        and len(evidence["configured"]) == n
        and set(evidence["configured"]) == ids,
        "Worker replacement",
    )
    for key in ("workers", "collections"):
        group = evidence[key]
        check(
            len(group) == n and {item["worker_id"] for item in group} == ids,
            "Worker evidence missing or repeated",
        )
    for worker in evidence["workers"]:
        check(_matches(worker, crashed=False, exitstatus=0), "Worker failed")
        collection = worker["collection"]
        before, after = collection["before_sha256"], collection["after_sha256"]
        check(
            _sha(before)
            and _sha(after)
            and _matches(
                collection,
                **config,
                worker_id=worker["worker_id"],
                count=len(timed),
                reordered=before != after,
            )
            and (before != after) == (mode == "xdist-ord1"),
            "Worker ordering fallback or mismatch",
        )
        for key, value in (("before_sha256", before), ("after_sha256", after)):
            check(row.setdefault(key, value) == value, "Worker orders disagree")
    for collection in evidence["collections"]:
        check(
            _matches(collection, count=len(timed), sha256=row["after_sha256"]),
            "Final xdist collection mismatch",
        )
    for key in ("before_sha256", "timed_sha256"):
        check(row[key] == state.get(key, row[key]), "Frozen xdist collection changed")
    if mode == "xdist-ord1":
        check(
            row["after_sha256"] == state.get("ordered_sha256", row["after_sha256"]),
            "Unstable ordering",
        )


def inspect(path: Path, row: dict, state: dict) -> None:
    """Collect failure evidence even when a different required artifact is unreadable."""
    timed = set()
    for source in ("logs", "JUnit", "report", "workers"):
        try:
            if source == "logs":
                _logs(path, row)
            elif source == "JUnit":
                timed = _junit(path, row)
                check(
                    row["corpus"] == state.get("corpus", row["corpus"]),
                    "Corpus mismatch",
                )
            elif source == "report":
                _report(path, row, state)
            elif row["mode"] != "sharded":
                _xdist(path, row, state, timed)
            else:
                check(not (path / "evidence.json").exists(), "Mixed runner evidence")
        except InvalidEvidence as exc:
            row["errors"].append(str(exc))
        except INVALID:
            row["errors"].append(f"Missing or invalid {source}")
    if row["failed_tests"]:
        row["errors"].append("Test failure")
    history = path / HISTORY
    if (sha256(history) if history.exists() else None) != state["history_sha256"]:
        row["stop"] = "History copy changed"
