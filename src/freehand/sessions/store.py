"""Disk-facing session storage: session headers, listings, locks, titles and Trash.

The freehand.session module is the compatibility facade over this store; it owns settings, model catalog and config
resolution, and the first-message context.
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Iterator

from freehand.runtime import atomicfile, auth, filelock, history_reports, legacy, message_ids, shellenv

TRASHED_AT = ".trashed-at"


def sessions_dir() -> Path:
    return auth.home() / "sessions"


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        staged.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
        atomicfile.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)


def project_path(info: dict[str, Any]) -> str | None:
    """The selected folder, not the working directory; older sessions were always started in a project."""
    return info.get("project", info.get("cwd"))


def copy_path_fields(d: Path) -> dict[str, str]:
    """Shell-only sessions can exist before the first model turn writes a transcript."""
    directory = d.absolute()
    transcript = directory / "transcript.json"
    if transcript.is_file():
        return {"transcript_path": str(transcript)}
    return {"session_folder_path": str(directory)}


def _read_header(d: Path) -> dict[str, Any] | None:
    """Read session.json alone; a missing or malformed record fails closed to None."""
    try:
        data = json.loads((d / "session.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def header(d: Path) -> dict[str, Any]:
    """Read the session description and fallback title without reading the active turn's metadata."""
    data = _read_header(d)
    if data is None:
        return {}
    data["title"] = data.get("title") or _title_from_items(d, _header_transcript_items(d), header=True)
    return data


def info(d: Path, *, interactive_only: bool = False) -> dict[str, Any]:
    data = _read_header(d)
    # * Sidebar requests can skip headless transcripts before computing potentially expensive fallback titles.
    if data is None or (interactive_only and not data.get("interactive")):
        return {}
    try:
        meta = json.loads((d / ".state" / "meta.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    data["turns"] = meta.get("turn", 0)
    data["updated"] = (d / ".state" / "meta.json").stat().st_mtime if meta else (d / "session.json").stat().st_mtime
    # when the person last sent a message: what lists are ordered by, so a session does not move while it works
    try:
        records = json.loads((d / "messages.json").read_text(encoding="utf-8"))
        data["asked"] = float(records[-1]["time"]) if records else 0.0
        data["has_messages"] = bool(records)
    except (FileNotFoundError, ValueError, KeyError, TypeError, IndexError):
        data["asked"], data["has_messages"] = 0.0, False
    if not data["has_messages"] and not data["turns"] and (d / "transcript.json").is_file():
        try:
            data["has_messages"] = bool(data.get("continued_from") or legacy.source(d)) and bool(
                transcript_items(d))
        except (ValueError, OSError):
            pass
    data["asked"] = data["asked"] or data["updated"]
    data["title"] = data.get("title") or first_user_text(d)
    data["path"] = d
    data["meta"] = meta
    return data


def transcript_items(d: Path) -> list[dict[str, Any]]:
    """Read transcript.json whether wrapped in {"items": [...]} or edited as a bare list."""
    try:
        data = json.loads((d / "transcript.json").read_text(encoding="utf-8"))
    except ValueError:
        try:
            return legacy.view_items(d)[0] if legacy.source(d) else []
        except (ValueError, OSError):
            return []
    except OSError:
        return []
    items = data.get("items") if isinstance(data, dict) else data
    if not isinstance(items, list):
        return []
    return [it for it in items if isinstance(it, dict)]


def _header_transcript_items(d: Path) -> list[dict[str, Any]]:
    """Read transcript items for a header title without session metadata; unreadable data fails closed."""
    try:
        return legacy.view_items(d)[0]
    except (ValueError, PermissionError):
        # * Windows can deny a read during replacement. Only the optional title waits for the next refresh.
        return []


def first_user_text(d: Path) -> str:
    """The person's first words in the session, without the context block that precedes them."""
    return _title_from_items(d, transcript_items(d))


def _title_from_items(d: Path, items: list[dict[str, Any]], *, header: bool = False) -> str:
    for it in items:
        if it.get("role") == "user":
            content = it.get("content") or []
            # Chat Completions keeps a message without images as a bare string, the other APIs as a list of parts
            if isinstance(content, str):
                text = content
            elif isinstance(content, list):
                text = "".join(c["text"] for c in content if isinstance(c, dict) and isinstance(c.get("text"), str))
            else:
                text = ""
            from freehand import export
            shown = export.user_text(text)
            # * A command template can fence the skill call, leaving its generated header in the fallback title.
            if shown.startswith("<invoked_skill "):
                for ev in (_recorded_journal(d) if header else _fallback_journal(d)):
                    if ev.get("kind") == "user" and not ev.get("context_only") and ev.get("text") == text:
                        if isinstance(display := ev.get("display"), str):
                            shown = display.strip()
                        break
            return clip_title(shown.splitlines()[0]) if shown else ""
    return ""


def _recorded_journal(d: Path) -> Iterator[dict[str, Any]]:
    """Read the recorded journal only, without session metadata; missing data yields nothing."""
    from freehand import export

    yield from export.recorded_journal(d)


def _fallback_journal(d: Path) -> Iterator[dict[str, Any]]:
    from freehand import export

    with contextlib.suppress(OSError):
        yield from export.journal(d)


def clip_title(line: str, limit: int = 80) -> str:
    """A first line too long to be a title, ended at a word with an ellipsis: cut mid-word, it reads as a fault."""
    if len(line) <= limit:
        return line
    cut = line[:limit - 1]
    space = cut.rfind(" ")
    if space > limit // 2:                            # text without spaces (Chinese, a path) is cut where it is
        cut = cut[:space]
    return cut.rstrip(" ,;:-") + "…"


def all_sessions(*, interactive_only: bool = False) -> list[dict[str, Any]]:
    """Every session the person has sent a message in, or that has run a model call; the one they wrote to last
    first."""
    root = sessions_dir()
    if not root.is_dir():
        return []
    found = [info(d, interactive_only=interactive_only) for d in root.iterdir() if d.is_dir()]
    return sorted((s for s in found if s.get("turns") or s.get("has_messages")), key=lambda s: s["asked"],
                  reverse=True)


def find(prefix: str) -> Path | None:
    root = sessions_dir()
    matches = [d for d in root.iterdir() if d.is_dir() and d.name.startswith(prefix)] if root.is_dir() else []
    return matches[0] if len(matches) == 1 else None


def for_cwd(cwd: Path, interactive_only: bool = True) -> list[dict[str, Any]]:
    """Sessions started in *cwd* (the interactive ones, unless told otherwise), most recently used first."""
    root = sessions_dir()
    if not root.is_dir():
        return []
    found = [info(d) for d in root.iterdir() if d.is_dir()]
    return sorted((s for s in found if s.get("cwd") == str(cwd) and (s.get("turns") or s.get("has_messages"))
                   and (s.get("interactive") or not interactive_only)), key=lambda s: s["asked"], reverse=True)


def create(cwd: Path | None, *, interactive: bool, project: bool, worktree: dict[str, Any] | None,
           config_for: Callable[[Path, bool], dict[str, Any]], prompt: str,
           root: Path | None = None) -> Path:
    """Create a session directory, prompt, config and session.json; config_for resolves settings before any write."""
    # * A delegated headless child uses one UUID for both the relay session and the runtime's provider identity.
    sid = uuid.uuid4().hex
    if interactive or not os.environ.get(shellenv.ENV_SUBAGENT_DEPTH):
        sid = time.strftime("%Y%m%d-%H%M%S") + "-" + sid[:6]
    d = (root or sessions_dir()) / sid
    workspace = cwd is None
    if workspace:
        project = False
        # Outside the session: trashing its conversation must not remove files a branch still works on.
        cwd = (auth.home() / "workspaces" / sid).resolve()
    config = config_for(cwd, project)
    d.mkdir(parents=True)
    if workspace:
        cwd.mkdir(parents=True)
    (d / "prompt.md").write_text(prompt, encoding="utf-8")
    atomic_write_json(d / "config.json", config)
    record = {"id": sid, "cwd": str(cwd), "project": str(cwd) if project else None,
              "created": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "interactive": interactive}
    if worktree and project:
        record.update(project=str(worktree["project"]),
                      worktree={k: str(worktree.get(k) or "") for k in ("branch", "base")})
    (d / "session.json").write_text(json.dumps(record, indent=1) + "\n", encoding="utf-8")
    return d


@contextlib.contextmanager
def exclusive_lock(d: Path) -> Iterator[None]:
    """Keep the source stable during a copy or removal by a caller without a local Agent."""
    lock = filelock.session_lock_path(d)
    lock.parent.mkdir(exist_ok=True)
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(filelock.hold(lock, blocking=False))
        except BlockingIOError:
            raise RuntimeError("the model is working in that session in another Freehand; stop it there "
                               "first") from None
        yield


removal_lock = exclusive_lock


def trash(d: Path) -> Path:
    """Take a session out of every list by moving it to trash/ under Freehand's home (as the web's delete does):
    not deleted, so a mistake can be undone by moving it back. Refused while a turn runs in it elsewhere."""
    # Taken even when no turn has made the lock file yet (a branch that never ran), and held until the folder has
    # moved: a turn starting meanwhile in another Freehand is refused instead of writing into it.
    with removal_lock(d):
        return _move_to_trash(d)


def _move_to_trash(d: Path) -> Path:
    target = auth.home() / "trash" / d.name
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        target = target.with_name(f"{d.name}-{int(time.time())}")
    # Write the timestamp before the session becomes visible to gc.
    (d / TRASHED_AT).touch()
    shutil.move(str(d), str(target))
    return target


def set_title(d: Path, title: str) -> None:
    write_title(d, title, automatic=False)


@contextlib.contextmanager
def header_lock(d: Path) -> Iterator[None]:
    """Serialize title and flag updates to the same session header across clients."""
    with filelock.hold(d / ".title.lock"):
        yield


def write_title(d: Path, title: str, *, automatic: bool) -> bool:
    # * A manual rename can land while the title service is answering, including from another client.
    with header_lock(d):
        path = d / "session.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        if automatic and (not isinstance(data, dict) or data.get("title")):
            return False
        data["title"] = title
        atomic_write_json(path, data)
        return True


def copy_journal(d: Path, new: Path, *, legacy_items: list[dict[str, Any]] | None = None,
                 rewind_users: int | None = None) -> None:
    """Mark a branch boundary so unfinished children remain owned only by the source."""
    from freehand import export

    (new / "log").mkdir(exist_ok=True)
    source, target = d / "log" / "journal.jsonl", new / "log" / "journal.jsonl"
    if legacy_items is not None and next(export.recorded_journal(d), None) is None:
        with target.open("w", encoding="utf-8") as stream:
            for event in legacy.journal(legacy_items):
                stream.write(json.dumps(dict(event, msg_id=message_ids.new_id())) + "\n")
    elif source.exists():
        shutil.copy2(source, target)
    else:
        return
    with target.open("ab+") as stream:
        if stream.tell():
            stream.seek(-1, os.SEEK_END)
            if stream.read(1) != b"\n":
                stream.write(b"\n")
        if legacy_items is not None:
            # * Inline legacy images can have no file, even when their journal counts are nonzero.
            last = max((int(p.stem) for p in export.stored_images(new) if p.stem.isdecimal()), default=0)
            stream.write(json.dumps({"kind": "legacy_images", "last": last}).encode() + b"\n")
        marker: dict[str, Any] = {"kind": "fork"}
        if owner := history_reports.session_owner(d):
            marker["session_id"] = owner
        if (d / "subagents").is_dir():
            stream.flush()
            if reports := history_reports.copy_reports(d, new, rewind_users):
                marker["reports"] = reports
        stream.write(json.dumps(marker, separators=(",", ":")).encode() + b"\n")
