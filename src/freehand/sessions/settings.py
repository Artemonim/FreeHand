"""Settings persistence for config.json: locked reads, validation, normalization, backups and writes.

The freehand.session facade owns domain operations over these primitives and passes its patchable atomic
writer into the edit context. The module uses only standard library code and Freehand runtime modules.
"""
from __future__ import annotations

import contextlib
import json
import os
import stat
from pathlib import Path
from typing import Any, Callable, Iterator

from freehand.runtime import (atomicfile, auth, bash_jobs, checkpointtool, filelock, filetools, prompt_cache,
                              session_history, subagent, timers, todotool)
from freehand.runtime.agent import validate_session_config

CONFIG_NAME = "config.json"
BACKUP_NAME = "config.json.pre-reborn.bak"


class SettingsError(ValueError):
    """config.json is there but cannot be used; the message says where and why."""


def settings_path() -> Path:
    return auth.home_path() / CONFIG_NAME


def _settings_bytes(*, locked: bool = False) -> bytes | None:
    path = settings_path()
    try:
        try:
            return path.read_bytes()
        except FileNotFoundError:
            return None
        except PermissionError:
            if os.name != "nt" or locked:
                raise
            # * On Windows a concurrent replace can briefly deny new opens. Wait for that writer only.
            with filelock.hold(path.parent / "config.lock", shared=True, existing_only=True):
                return path.read_bytes()
    except OSError as exc:
        raise SettingsError(f"{path} cannot be read ({exc}).") from None


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise SettingsError("Duplicate JSON keys in config.json. Resolve them before saving settings.")
    return obj


def _parse_settings(raw: bytes | None) -> tuple[dict, bool]:
    path = settings_path()
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys) if raw is not None else {}
    except json.JSONDecodeError as exc:
        raise SettingsError(f"{path} is not valid JSON (line {exc.lineno}, column {exc.colno}: {exc.msg}). Fix it, or "
                            "move the file away to start from the defaults.") from None
    except SettingsError:
        raise
    except (ValueError, RecursionError):
        raise SettingsError(f"{path} cannot be decoded as UTF-8 JSON.") from None
    normalized = _normalize_settings(data, repair_kimi_auth=True)
    return normalized, raw is not None and normalized != data


def _normalize_settings(data: dict, *, repair_kimi_auth: bool = False) -> dict:
    from freehand import connections

    path = settings_path()
    if not isinstance(data, dict):
        raise SettingsError(f"{path} must hold a JSON object ({{...}}), not {type(data).__name__}. Fix it, or move "
                            "the file away to start from the defaults.")
    try:
        # * Reject non-finite numbers and unpaired surrogates before a backup or a partial rewrite is possible.
        json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
        validate_session_config(data)
        # * Check types only. Unknown nested keys stay in the file for later writers.
        if "subagent" in data:
            subagent.validate_config(data["subagent"])
        if "file_tools" in data:
            filetools.settings(data["file_tools"])
        if "checkpoint_tool" in data:
            checkpointtool.settings(data["checkpoint_tool"])
        if "todo_tool" in data:
            todotool.settings(data["todo_tool"])
        if "timer_tool" in data:
            timers.settings(data["timer_tool"])
        if "session_history" in data:
            session_history.settings(data["session_history"])
        if "bash_jobs" in data:
            bash_jobs.settings(data["bash_jobs"])
        if "prompt_cache" in data:
            prompt_cache.profiles(data["prompt_cache"])
        return connections.materialize(data, repair_kimi_auth=repair_kimi_auth)
    except (RecursionError, UnicodeError):
        raise SettingsError(f"{path} cannot be saved as UTF-8 JSON.") from None
    except ValueError as exc:
        raise SettingsError(f"{path}: {exc}") from None


def read_settings() -> dict[str, Any]:
    """Read a private, normalized snapshot without migrating the file or creating a home directory."""
    return _parse_settings(_settings_bytes())[0]


def load_settings() -> dict[str, Any]:
    """Best-effort display preferences, including while the Web recovery panel is open."""
    try:
        return read_settings()
    except SettingsError:
        return {}


@contextlib.contextmanager
def settings_lock() -> Iterator[None]:
    """Serialize config.json / models.json read-modify-write across concurrent CLI and Web processes."""
    home = auth.home()
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    with filelock.hold(home / "config.lock"):
        yield


def _backup_settings(path: Path, raw: bytes) -> None:
    # * All writers hold config.lock. Publish only complete backups so a retry can trust an existing file.
    try:
        mode = path.stat().st_mode
    except FileNotFoundError:
        atomicfile.write_bytes(path, raw)
    else:
        if not stat.S_ISREG(mode):
            raise SettingsError(f"{path} is not a regular backup file.")


@contextlib.contextmanager
def edit_settings(write_json: Callable[[Path, Any], None]) -> Iterator[dict[str, Any]]:
    """Hold one cross-process lock from reading the source through publishing a single complete update."""
    with settings_lock():
        raw = _settings_bytes(locked=True)
        data, migration = _parse_settings(raw)
        original = json.dumps(data)
        before = {cid: json.dumps(profile["config"], sort_keys=True) for cid, profile in data["connections"].items()}
        active_before = data["active_connection"]
        yield data
        if json.dumps(data) != original:
            from freehand import connections

            # * Unrelated edits must leave other profiles available for repair.
            profiles = data.get("connections")
            if isinstance(profiles, dict):
                for cid, profile in profiles.items():
                    if not isinstance(profile, dict):
                        continue
                    config = profile.get("config")
                    activated = data.get("active_connection") == cid != active_before
                    if activated or json.dumps(config, sort_keys=True) != before.get(cid):
                        try:
                            connections.check_route(config)
                        except ValueError as exc:
                            raise SettingsError(str(exc)) from None
            data = _normalize_settings(data, repair_kimi_auth=True)
        elif not migration:
            return
        path = settings_path()
        if migration and raw is not None:
            _backup_settings(path.with_name(BACKUP_NAME), raw)
        write_json(path, data)
