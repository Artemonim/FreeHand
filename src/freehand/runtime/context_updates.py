"""Delivery-bound checks for changes to instructions, invoked skills and subagent routes."""
from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

if __package__:
    from . import compaction, context_files, shellenv, user_origins, winshell
else:
    import compaction
    import context_files
    import shellenv
    import user_origins
    import winshell


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def baseline(registry: dict[str, Any]) -> dict[str, Any]:
    # * Snapshots occur only at changes. A branch inherits the last snapshot before its own cut.
    return next((e["sources"] for e in reversed(registry["entries"]) if "sources" in e),
                registry.get("retired_sources", {}))


def written(agent: Any, path: Path, data: bytes) -> None:
    """Record the committed bytes, never a later read that may already include an external edit."""
    if shellenv.vanilla_enabled():
        return
    skill = path.name.lower() == "skill.md"
    encoding = "utf-8-sig" if skill else "utf-8"
    text = data.decode(encoding, errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    path = Path(os.path.abspath(path))
    key = os.path.normcase(path)
    for name in ("user_origins", "rollback_user_origins"):
        registry = agent.meta.get(name)
        if registry and registry["entries"]:
            state = dict(baseline(registry))
            state["writes"] = {**state.get("writes", {}), key: context_files.digest(text)}
            if skill:
                if "files" in state:
                    state["files"] = context_files.after_write(state["files"], path, text)
                for p in state.get("invoked", {}):
                    if Path(p) == path:
                        visible = context_files.skill_digest(context_files.skill_instructions(text))
                        state["invoked"] = {**state["invoked"], p: visible}
                        break
            registry["entries"][-1]["sources"] = state


def _own(writes: dict[str, str], path: str, text: str | None) -> bool:
    key = os.path.normcase(os.path.abspath(path))
    return text is not None and key in writes and writes[key] == context_files.digest(text)


def _changes(old: Mapping[Path, str], current: Mapping[Path, str]) -> list[Path]:
    return [p for p in dict.fromkeys([*old, *current]) if old.get(p) != current.get(p)]


def _update(path: str, text: str | None) -> str:
    if text is None:
        return f"Instructions removed: {context_files.escape(path)}"
    return f"Updated instructions from: {context_files.escape(path)}\n{context_files.escape(text.strip())}"


def read(agent: Any, watch: set[str]) -> context_files.Snapshot:
    cwd = Path(agent.cfg.get("workdir") or os.getcwd())
    return context_files.read(cwd, agent.cfg.get("project_instructions", True) is not False, watch=watch)


def _files(agent: Any, state: dict[str, Any], preamble: dict[str, Any]) -> tuple[list[str], dict[str, str], set[str]]:
    previous = state.get("files")
    invoked = {**state.get("invoked", {}), **preamble.get("invoked", {})}
    writes = state.get("writes", {})
    if "files" in preamble and not invoked:
        # * The initial render and its baseline come from the very same read, even for truncated files.
        state.update(files=preamble["files"])
        return [], {}, set()
    watch = set(invoked).union(writes)
    snapshot = read(agent, watch)
    files = snapshot.baseline()
    base, skills = [], {}
    shared = set()
    for path, old in invoked.items():
        text = snapshot.bodies.get(path)
        visible = context_files.skill_instructions(text) if text is not None else None
        current = context_files.skill_digest(visible) if visible is not None else None
        if current != old and (path in preamble.get("invoked", {}) or not _own(writes, path, text)):
            skills[path] = _update(path, visible)
        invoked[path] = current
    previous = preamble.get("files", previous)
    if previous is not None:
        instructions = previous["instructions"]
        # * A file created by this agent can disappear again before the first subsequent delivery.
        for path in dict.fromkeys([*instructions, *snapshot.checked]):
            expected = writes.get(os.path.normcase(os.path.abspath(path)), instructions.get(path))
            if expected != files["instructions"].get(path):
                base.append(_update(path, snapshot.instructions.get(path)))
        # * An untouched or self-written definition can become visible because a higher-priority one was removed.
        current_rows = {Path(p): files["catalog"][p] if "names" in previous else context_files.digest(row)
                        for p, row in snapshot.catalog.items()}
        catalog = _changes(snapshot.expected_catalog(previous), current_rows)
        external = [str(p) for p in catalog
                    if "names" in previous or not _own(writes, str(p), snapshot.bodies.get(str(p)))]
        if external:
            # * Only an emitted removal can stand in for a missing catalog row.
            for path in external:
                if path in snapshot.catalog:
                    continue
                if path in skills and invoked[path] is None:
                    shared.add(path)
                else:
                    base.append(_update(path, None))
            if path := next((p for p in external if p in snapshot.catalog), None):
                base.append(f"Updated instructions from: {context_files.escape(path)}\n{snapshot.listing()}")
    state["files"] = files
    if invoked:
        state["invoked"] = invoked
    state.pop("writes", None)
    return base, skills, shared


def bind(entry: dict[str, Any], base: str, skills: str, invoked: dict[str, str]) -> None:
    """Bind the exact generated span independently of any literal tags in the remaining request."""
    entry["preamble"] = {"base": len(base), "skills": len(skills), "sha256": compaction.fingerprint([base, skills])}
    if skills and invoked:
        entry["preamble"]["invoked"] = dict(invoked)


def parts(entry: dict[str, Any], text: str) -> tuple[str, str, str]:
    prefix = entry.get("preamble")
    if prefix is None:
        return "", "", text
    if not isinstance(prefix, dict):
        raise ValueError("invalid generated preamble")
    base, skills = prefix.get("base"), prefix.get("skills")
    if (type(base) is not int or type(skills) is not int or min(base, skills) < 0 or base + skills > len(text)
            or prefix.get("sha256") != compaction.fingerprint([text[:base], text[base:base + skills]])):
        raise ValueError("cannot verify the generated context or skill boundary")
    return text[:base], text[base:base + skills], text[base + skills:]


def _recovered(base: str, prefix: str) -> dict[str, Any] | None:
    invoked = {}
    if prefix:
        if __package__ != "freehand.runtime":
            return None
        from freehand.usercommands import SKILL_END, SKILL_HEADER

        # * The original Markdown may contain examples of its own wrapper. Follow the declared lengths.
        start = 0
        while header := SKILL_HEADER.match(prefix, start):
            stop = header.end() + int(header["chars"])
            content = prefix[header.end():stop]
            path, _, body = content.removeprefix("Path: ").partition("\nDescription: ")
            if (not path or "\x00" in path or not body or "\nInstructions:\n" not in body
                    or not prefix.startswith(SKILL_END, stop)):
                return None
            invoked[path] = context_files.skill_digest("Description: " + body)
            start = stop + len(SKILL_END)
        if start != len(prefix):
            return None
    return dict(base=base, skills=prefix, invoked=invoked)


def recover(text: str, visible: str | None) -> dict[str, Any] | None:
    """Direct callers may supply a rendered prompt and its visible suffix without an expander receipt."""
    if (not isinstance(visible, str) or not visible or text == visible
            or not text.startswith(("<context>\n<environment>\n", "<invoked_skill "))):
        return None
    prefix = next((text[:-len(s)] for s in (visible, visible + "\n") if text.endswith(s)), "")
    if not prefix:
        return None
    base = ""
    if prefix.startswith("<context>"):
        marker = "\n</context>\n\n"
        if prefix.count(marker) != 1 or "\n</environment>" not in prefix:
            return None
        end = prefix.index(marker) + len(marker)
        base, prefix = prefix[:end], prefix[end:]
    if prefix:
        if __package__ != "freehand.runtime":
            return None
        from freehand.usercommands import skill_request_start

        if skill_request_start(prefix + visible) != len(prefix):
            return None
    return _recovered(base, prefix)


def _expanded_command(text: str, visible: str) -> dict[str, Any] | None:
    """A legacy command can replace the entire visible suffix. Its saved expansion is authoritative."""
    if __package__ != "freehand.runtime":
        return None
    from freehand.usercommands import NAME, skill_request_start

    words = visible.split(maxsplit=1)
    marker = "\n</context>\n\n"
    if (not words or not words[0].startswith("/") or not NAME.fullmatch(words[0][1:].lower())
            or not text.startswith("<context>\n<environment>\n") or text.count(marker) != 1):
        return None
    base, _, tail = text.partition(marker)
    if not tail.strip():
        return None
    # * A template may itself start with a pasted skill. Only blocks matching actual arguments qualify.
    end = skill_request_start(tail, mentions=words[1]) if len(words) == 2 else 0
    return _recovered(base + marker, tail[:end])


def _saved_files(base: str) -> dict[str, dict[str, str]] | None:
    """Read only complete outer sections. A quoted skills example inside AGENTS.md is not the catalog."""
    env, close, rest = base.removesuffix("\n</context>\n\n").partition("\n</environment>")
    if not close or not env.removeprefix("<context>\n<environment>\n").strip():
        return None
    instructions, catalog, names = {}, {}, {}
    section = re.compile(r'\n<(user_instructions|project_instructions) path="([^\n\x00]+)">\n(.*?)\n</\1>', re.S)
    start = 0
    while match := section.match(rest, start):
        instructions[match[2]] = context_files.digest(match[3])
        start = match.end()
    listing = rest[start:]
    if listing:
        if not listing.startswith("\n<skills>\n") or not listing.endswith("\n</skills>"):
            return None
        for row in listing.splitlines():
            if row.startswith("- ") and row.endswith(")") and " (" in row:
                label, path = row[:-1].rsplit(" (", 1)
                if not path or "\x00" in path:
                    return None
                catalog[path] = context_files.digest(label)
                names[path] = context_files.digest(label[2:].partition(": ")[0])
    return {"instructions": instructions, "catalog": catalog, "names": names}


def inherit(registry: dict[str, Any], events: list[dict[str, Any]]) -> None:
    """Only independently verified older expansions can authorize replacing a generated span."""
    by_id = {event["msg_id"]: event for event in events}
    first = next((e for e in events if not e.get("queued") and not e.get("context_only")), None)
    state = {}
    for entry in registry["entries"]:
        # * Vanilla can record later invocations before a normal resume verifies the legacy first turn.
        if "sources" in entry:
            saved_state = entry["sources"]
            if "invoked" in state:
                saved_state["invoked"] = {**state["invoked"], **saved_state.get("invoked", {})}
            state.update(saved_state)
            if "files" in state:
                saved_state.setdefault("files", state["files"])
        event = by_id.get(entry["msg_id"])
        if (not event or "preamble" in entry or entry["state"] != "verbatim" or event.get("verbatim")
                or not user_origins.verified_original(entry, event)):
            continue
        text = event["text"]
        visible = event.get("display", event.get("source"))
        if event is not first and text.startswith("<context>"):
            continue
        saved = recover(text, visible)
        if not saved and event is first and text.startswith("<context>") and text != visible:
            saved = _expanded_command(text, visible) if isinstance(visible, str) else None
            if not saved:
                entry["ambiguous_context"] = True
        if not saved:
            continue
        base = saved["base"]
        if base:
            files = _saved_files(base)
            if files is None:
                entry["ambiguous_context"] = True
                continue
            state["files"] = files
        bind(entry, base, saved["skills"], saved["invoked"])
        if saved["invoked"]:
            state["invoked"] = {**state.get("invoked", {}), **saved["invoked"]}
        entry["sources"] = dict(state)


@dataclass
class Delivery:
    """A proposal remains private until the associated input reaches the journal."""

    state: dict[str, Any] | None = None
    notices: list[tuple[str | dict[str, Any], str]] = field(default_factory=list)
    preamble: tuple[str, str, dict[str, str]] | None = None
    accepted_at: float | None = None

    def items(self, provider: Any) -> list[dict[str, Any]]:
        # * Project files retain the same authority as the initial user context on both providers.
        return [provider.user([{"type": "input_text", "text": text}]) for _, text in self.notices]

    def commit(self, registry: dict[str, Any]) -> None:
        if not registry["entries"]:
            return
        entry = registry["entries"][-1]
        if self.preamble is not None:
            bind(entry, *self.preamble)
        if self.state is not None and (self.state != baseline(registry) or self.preamble and self.preamble[2]):
            entry["sources"] = self.state
        for kind, text in self.notices:
            updates = entry.setdefault("context_updates", {})
            key = _sha(text)
            previous = updates.get(key)
            # * Repeated resumes share one turn and one binding per text. Either removal can carry
            # * the catalog correction, even when the other concerns only a hidden invocation.
            if isinstance(kind, dict) and kind["digest"] is None:
                if previous == "base" or (isinstance(previous, dict) and previous.get("catalog")
                                           and previous["skill"] == kind["skill"]):
                    kind = {**kind, "catalog": True}
            elif kind == "base" and isinstance(previous, dict) and previous["digest"] is None:
                kind = {**previous, "catalog": True}
            updates[key] = kind
            user_origins.note(registry, text)

    def add(self, kind: str | dict[str, Any], lines: list[str]) -> None:
        if lines:
            self.notices.append((kind, "<context_update>\n" + "\n\n".join(lines) + "\n</context_update>"))

    def routes(self, models: str | None) -> None:
        if models is not None and self.state is not None and not shellenv.vanilla_enabled():
            if "models" in self.state and self.state["models"] != models:
                self.add("base", ["subagent.models changed. See the current tool schema for available routes."])
            self.state["models"] = models


def prepare(agent: Any, text: str = "", preamble: dict[str, Any] | None = None, *,
            previous: dict[str, Any] | None = None) -> Delivery:
    """Compare only on delivery or resume. No route data other than a digest belongs in the saved state."""
    result = Delivery()
    if preamble is not None:
        base, skills = preamble.get("base", ""), preamble.get("skills", "")
        if text.startswith(base + skills):
            result.preamble = base, skills, preamble.get("invoked", {})
        else:
            # * task.md can be changed outside the expander. Never assign its new text the old boundary.
            preamble = None
    state = dict(baseline(agent.meta["user_origins"]) if previous is None else previous)
    if shellenv.vanilla_enabled():
        # * Keep provenance for a later normal resume without probing any files in a vanilla session.
        if preamble and "files" in preamble:
            state["files"] = preamble["files"]
        if preamble and preamble.get("invoked"):
            state["invoked"] = {**state.get("invoked", {}), **preamble["invoked"]}
        result.state = state
        return result
    result.state = state
    try:
        base_changes, skill_changes, shared = _files(agent, state, preamble or {})
        state.pop("unreadable", None)
    except (OSError, ValueError, RuntimeError, RecursionError):
        # * Failure to read a file is not proof that its old instructions were removed.
        base_changes, skill_changes, shared = [], {}, set()
        if not state.get("unreadable"):
            base_changes.append("Cannot read all context files. The last verified instructions remain in effect.")
        state["unreadable"] = True
        if preamble and "files" in preamble:
            # * The initial render was delivered even if the additional strict skill scan failed.
            state.setdefault("files", preamble["files"])
        if preamble and preamble.get("invoked"):
            state["invoked"] = {**state.get("invoked", {}), **preamble["invoked"]}
    result.add("base", base_changes)
    for path, note in skill_changes.items():
        binding = {"skill": path, "digest": state["invoked"][path]}
        if path in shared:
            binding["catalog"] = True
        result.add(binding, [note])
    return result


def rollback(agent: Any, current: Delivery, text: str = "", preamble: dict[str, Any] | None = None) -> Delivery:
    """A rejected refresh can restore older instructions even when the current draft needs no notification."""
    saved = agent.meta.get("rollback_user_origins")
    if not agent.edited_pending or saved is None or baseline(saved) == baseline(agent.meta["user_origins"]):
        return current
    result = prepare(agent, text, preamble, previous=baseline(saved))
    result.routes(agent._settings_models)
    return result


def notices(registry: dict[str, Any], items: list[dict[str, Any]], protected: set[int]) -> dict[int, str]:
    """Recognize only emitted updates. A human can paste even an exact copy of an earlier notice."""
    known = {key for entry in registry["entries"] for key in entry.get("context_updates", {})}
    found = {}
    if known:
        for i, item in enumerate(items):
            if i in protected or item.get("role") != "user":
                continue
            content = item.get("content")
            if isinstance(content, list) and any(not isinstance(p, dict) or p.get("type") not in ("input_text", "text")
                                                 for p in content):
                continue
            text = compaction.text(content)
            if text.startswith("<context_update>\n") and (key := _sha(text)) in known:
                found[i] = key
    return found


def check_cut(registry: dict[str, Any], items: list[dict[str, Any]], provider: str, keep: set[int]) -> None:
    """A manual move must not leave the contents of an excluded skill or instruction update in a branch."""
    if not keep or not any("context_updates" in entry for entry in registry["entries"]):
        return
    matched = user_origins.positions(registry, items, provider)
    retained = {key for i, n in matched.items() if i in keep
                for key in registry["entries"][n].get("context_updates", {})}
    for index, key in notices(registry, items, set(matched)).items():
        if index in keep and key not in retained:
            raise ValueError("a retained context update would lose its user turn")


def _prune_updates(registry: dict[str, Any], selected: dict[int, dict[str, Any]], matched: dict[int, int],
                   updates: dict[int, str], *, refresh: bool, drop: bool) -> None:
    """Keep the last needed correction at its original delivery and rebase every possible rewind prefix."""
    entries = registry["entries"]
    current = baseline(registry).get("invoked", {})
    active = {}
    latest = {}
    last_removal = {}
    changes: dict[int, dict[str, set[str | None]]] = {}
    owners = {}
    anchor = None
    # * An explicit invocation supersedes older notices for just that skill. The same removal text can
    # * also occur in a different turn as a catalog notice, so use its owner as well as the digest.
    for i in selected:
        if i in matched:
            anchor = matched[i]
            for path, digest in entries[anchor].get("preamble", {}).get("invoked", {}).items():
                active[path] = digest
                latest.pop(path, None)
        if i not in updates:
            continue
        key = updates[i]
        if anchor is None or key not in entries[anchor].get("context_updates", {}):
            raise ValueError("cannot verify the original turn of a context update")
        update = entries[anchor]["context_updates"][key]
        owners[i] = anchor
        if isinstance(update, dict):
            path, digest = update["skill"], update["digest"]
            if update.get("catalog"):
                last_removal[anchor, key] = i
            # * On repeated resumes a catalog removal can share a binding with an earlier body removal.
            # * Only the final snapshot identifies the needed body, but any correction can explain this turn.
            changes.setdefault(anchor, {}).setdefault(path, set()).add(digest)
            if path in active and path in current and digest == current[path] and digest != active[path]:
                latest[path] = i

    retain = set() if drop else set(latest.values())
    bindings: dict[int, dict[str, Any]] = {}
    for i, owner in owners.items():
        key = updates[i]
        update = entries[owner]["context_updates"][key]
        # * Restoring the invoked body does not necessarily restore the catalog row.
        if isinstance(update, dict) and update.get("catalog"):
            # * A listing between identical removals must precede the surviving correction.
            if not refresh and i != last_removal[owner, key]:
                selected.pop(i)
                continue
            update = {"skill": update["skill"], "digest": None} if refresh else "base"
        if i in retain or not refresh and update == "base":
            bindings.setdefault(owner, {})[key] = update
        else:
            selected.pop(i)

    # * Omitting an intermediate correction also removes the evidence for its digest in a shorter branch.
    # * Keep observations from the agent's own writes, which intentionally have no injected body.
    retired = registry.get("retired_sources", {})
    if drop:
        retired.pop("invoked", None)
    previous = retired.get("invoked", {})
    projected = dict(previous)
    # * A retained correction supersedes the invocation in the visible prefix. Own writes only change the baseline.
    visible: dict[str, str | None] = {}
    for n, entry in enumerate(entries):
        entry.pop("context_updates", None)
        if n in bindings:
            entry["context_updates"] = bindings[n]
        if "sources" not in entry:
            continue
        state = entry["sources"]
        if drop:
            state.pop("invoked", None)
            continue
        invoked = entry.get("preamble", {}).get("invoked", {})
        kept = {u["skill"]: u["digest"] for u in bindings.get(n, {}).values() if isinstance(u, dict)}
        for rendered in (invoked, kept):
            visible.update(rendered)
            projected.update(rendered)
        corrections = changes.get(n, {})
        observed = state.get("invoked", {})
        writes = state.get("writes", {})
        for path, digest in observed.items():
            # * A committed write can restore the previous digest after an intervening correction.
            if writes and os.path.normcase(os.path.abspath(path)) in writes:
                projected[path] = digest
                continue
            changed = path in invoked or path in kept or path not in previous or previous[path] != digest
            corrected = path in corrections and digest in corrections[path]
            restored = corrected and path in visible and digest == visible[path]
            if restored or (changed and not corrected):
                projected[path] = digest
        previous = observed
        if projected:
            state["invoked"] = dict(projected)


def _replace(item: dict[str, Any], size: int, prefix: str) -> dict[str, Any]:
    """Replace only the leading generated span, leaving image parts and the exact text suffix in place."""
    content = item["content"]
    if isinstance(content, str):
        return {**item, "content": prefix + content[size:]}
    parts = list(content)
    for i, part in enumerate(parts):
        if (not isinstance(part, dict) or part.get("type") not in ("text", "input_text")
                or not isinstance(part.get("text"), str)):
            break
        if size <= len(part["text"]):
            first = {**part, "text": prefix + part["text"][size:]}
            return {**item, "content": [first, *parts[i + 1:]]}
        size -= len(part["text"])
    raise ValueError("cannot safely replace the generated context in this user message")


def shell_line(command_shell: str | None) -> str:
    """Keep the login-shell hint for Bash, but name the selected native Windows host directly."""
    if command_shell in winshell.WINDOWS_COMMAND_SHELLS:
        return f"shell: {command_shell}"
    shell = Path(os.environ.get("SHELL") or "sh").name
    return f"shell: {shell} (commands run in bash -lc)"


def _base(agent: Any, snapshot: context_files.Snapshot) -> str:
    cwd = Path(agent.cfg.get("workdir") or os.getcwd())
    if __package__ == "freehand.runtime":
        from freehand.session import environment

        return snapshot.render(environment(cwd, model=agent.cfg.get("model"), command_shell=agent.command_shell))
    return snapshot.render(f"cwd: {cwd}")


def compact(agent: Any, args: dict[str, Any], selected: dict[int, dict[str, Any]], matched: dict[int, int],
            registry: dict[str, Any], updates: dict[int, str]) -> tuple[set[int], dict[str, Any]]:
    """Edit only the proposed prefix and its private origin registry. Publication belongs to checkpoint."""
    refresh, drop = args.get("refresh_context"), args.get("drop_skills")
    if not refresh and not drop:
        return set(), {}
    entries = registry["entries"]
    snapshot = read(agent, set()) if refresh else None
    base = _base(agent, snapshot) if snapshot else ""
    anchor = next((i for i, n in matched.items() if i in selected and entries[n].get("preamble", {}).get("base")),
                  None)
    if refresh and anchor is None:
        anchor = next((i for i in matched if i in selected), None)
        if anchor is None or not entries[matched[anchor]]["msg_id"]:
            raise ValueError("cannot verify the initial user message for refresh_context")
    _prune_updates(registry, selected, matched, updates, refresh=refresh, drop=drop)
    rewritten = set()
    dropped = 0
    for i, n in matched.items():
        if i not in selected:
            continue
        entry = entries[n]
        item = selected[i]
        old, skills, _ = parts(entry, compaction.text(item["content"]))
        if not (refresh and i == anchor or drop and skills):
            continue
        current = base if refresh and i == anchor else old
        kept = "" if drop else skills
        if skills and drop:
            dropped += 1
        selected[i] = _replace(item, len(old) + len(skills), current + kept)
        bind(entry, current, kept, entry.get("preamble", {}).get("invoked", {}))
        rewritten.add(i)
    # * A rewind can retain any earlier delivery. Its context now contains the same refreshed base.
    files = snapshot.baseline() if snapshot else None
    for n, entry in enumerate(entries):
        if files is not None and (n == matched[anchor] or "sources" in entry):
            state = entry.setdefault("sources", {})
            state["files"] = files
            state.pop("unreadable", None)
            if "writes" in state:
                state["writes"] = {p: value for p, value in state["writes"].items()
                                   if Path(p).name.lower() == "skill.md"}
    receipt = {}
    if refresh:
        receipt["refreshed_context"] = True
    if dropped:
        receipt["dropped_skills"] = dropped
    return rewritten, receipt
