"""Publish a conversation rewind under the session lease with the journal as its commit boundary."""
from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from freehand.runtime import atomicfile, checkpoint_store, message_ids
from freehand.runtime.agent import Agent, json_bytes, sha
from freehand.sessions.history_cut import Cut


class CommittedError(ValueError):
    """The rewind is durable, but a subsequent local operation needs attention."""


def _read(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


@dataclass(frozen=True)
class _Revision:
    path: Path
    before: bytes | None
    after: bytes

    def restore(self) -> None:
        """An atomic replacement or its cleanup may raise after the destination has already changed."""
        current = _read(self.path)
        if current == self.before:
            return
        if current != self.after:
            raise ValueError("a different revision is present")
        try:
            if self.before is None:
                self.path.unlink()
            else:
                atomicfile.write_bytes(self.path, self.before)
        except OSError:
            if _read(self.path) != self.before:
                raise


def _publish(agent: Agent, users: int, revisions: list[_Revision]) -> None:
    """Keep preimages until the exact journal append is confirmed, including an error on close."""
    path = agent.log_dir / "journal.jsonl"
    before = message_ids.prepare_append(path)
    marker = dict(users=users, rewind_id=message_ids.new_id())
    attempted = []
    outcome = False
    try:
        for revision in revisions:
            if _read(revision.path) != revision.before:
                raise ValueError(f"{revision.path.name} changed before rewind")
            if revision.before != revision.after:
                attempted.append(revision)
                atomicfile.write_bytes(revision.path, revision.after)
        for revision in revisions:
            if _read(revision.path) != revision.after:
                raise ValueError(f"{revision.path.name} changed during rewind")
        try:
            agent.journal("rewind", **marker)
        except Exception:
            expected = dict(kind="rewind", turn=agent.meta["turn"], **marker)
            outcome = message_ids.publication(path, before, expected, key="rewind_id")
            if outcome is not True:
                raise
    except Exception as exc:
        # * A failed restore of one file must not prevent restoration of any other owned revision.
        errors = []
        for revision in reversed(attempted):
            try:
                revision.restore()
            except (OSError, ValueError) as error:
                errors.append(f"{revision.path.name} ({error})")
        detail = "Journal publication is uncertain. Inspect the session before retrying. " if outcome is None else ""
        if errors:
            detail += f"Could not restore {', '.join(errors)}. "
        raise ValueError(f"{detail}{exc}") from exc


def commit(agent: Agent, cut: Cut, users: int, discarded: set[str], commands: set[str],
           records: list[dict[str, Any]] | None) -> None:
    """Stage only the affected session files. Do not change live state or acknowledge jobs before commit."""
    with agent._meta_lock, agent._journal_lock:
        transcript = agent.h / "transcript.json"
        old = _read(transcript)
        if agent.transcript_sha and (old is None or sha(old) != agent.transcript_sha):
            raise ValueError("The transcript changed. Review the edit before rewinding.")
        raw = json_bytes({"items": cut.items})
        meta_path = agent.state_dir / "meta.json"
        previous = _read(meta_path)
        disk = json.loads(previous) if previous is not None else None
        draft = dict(cut.meta, transcript_sha=sha(raw))
        if agent.todo_state()["todos"]:
            draft["todos_preserved"] = True
        agent._prepare_meta_locked(draft, disk)
        origins = copy.deepcopy(draft["user_origins"])
        revisions = []
        for manager, removed in ((agent.subagent_jobs, discarded), (agent.bash_jobs, commands)):
            if removed:
                path = manager.pending.path
                index = _read(path)
                projected = manager.rewind_index(removed)
                if index is not None:
                    revisions.append(_Revision(path, index, projected))
        memory = cut.memory
        path = agent.h / checkpoint_store.FILENAME
        saved = _read(path)
        if checkpoint_store._parse(saved) != memory.before:
            raise ValueError("Checkpoint memory changed before rewind.")
        if memory.before != memory.after:
            revisions.append(_Revision(path, saved, checkpoint_store.encode(memory.after)))
        if records is not None:
            path = agent.h / "messages.json"
            revisions.append(_Revision(path, _read(path), json_bytes(cut.records(records))))
        revisions.extend((_Revision(agent._last_good, _read(agent._last_good), raw),
                          _Revision(transcript, old, raw), _Revision(meta_path, previous, json_bytes(draft))))
        _publish(agent, users, revisions)

        agent.items = cut.items
        agent.meta.clear()
        agent.meta.update(draft)
        agent._saved_origins = origins
        agent.saved_bytes, agent.saved_len, agent.transcript_sha = len(raw), len(cut.items), draft["transcript_sha"]
        agent.edited_pending = False
        agent.request_ends = []
        agent.context_est = None

    # * Cleanup cannot roll back a visible rewind. Perform independent actions even if one fails.
    failures = []
    try:
        agent.keepalive.invalidate()
    except Exception as exc:
        failures.append(f"cached conversation prefix ({exc})")
    for manager, removed in ((agent.subagent_jobs, discarded), (agent.bash_jobs, commands)):
        if removed:
            try:
                manager.forget_committed(removed)
            except Exception as exc:
                failures.append(f"{manager.pending.path.name} notifications ({exc})")
    if isinstance(disk, dict) and "rollback_cards" in disk:
        try:
            checkpoint_store.discard_backup(agent.h)
        except OSError as exc:
            failures.append(f"checkpoint backup ({exc})")
    if failures:
        raise CommittedError(f"The conversation was rewound. Could not finish cleanup of {', '.join(failures)}.")
