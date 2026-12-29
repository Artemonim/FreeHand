"""Plain text shared by the CLI, session history, browser and exports."""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from typing import Any

from freehand.runtime import providers, subagent_usage, user_origins
from freehand.runtime.agent import IMAGE_TYPES, Agent, cost_at_api_prices, user_digest

ESCAPES = re.compile(r"\x1b\[[0-9;:?<>=]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][A-Z0-9]"
                     r"|[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def clean(text: Any, *, keep_separators: bool = False) -> str:
    """Text from the model or a command with terminal control sequences removed: written raw, they act on the
    terminal (clear the screen, move the cursor, set the clipboard) instead of being read. Newlines and tabs stay."""
    if keep_separators:
        # * Redirected results may use NUL, line breaks or ASCII information separators as delimiters.
        return ESCAPES.sub(lambda m: m[0] if m[0] in "\0\v\f\r\x1c\x1d\x1e\x1f" else "", str(text))
    return ESCAPES.sub("", str(text))


IRREGULAR = {
    "being": "was", "beginning": "began", "breaking": "broke", "bringing": "brought", "building": "built",
    "buying": "bought", "catching": "caught", "choosing": "chose", "coming": "came", "cutting": "cut",
    "dealing": "dealt", "digging": "dug", "doing": "did", "drawing": "drew", "feeling": "felt", "finding": "found",
    "getting": "got", "giving": "gave", "going": "went", "having": "had", "hitting": "hit", "holding": "held",
    "keeping": "kept", "knowing": "knew", "laying": "laid", "leading": "led", "leaving": "left", "letting": "let",
    "losing": "lost", "making": "made", "meaning": "meant", "meeting": "met", "paying": "paid", "putting": "put",
    "reading": "read", "running": "ran", "saying": "said", "seeing": "saw", "seeking": "sought", "selling": "sold",
    "sending": "sent", "setting": "set", "shooting": "shot", "showing": "showed", "sitting": "sat",
    "speaking": "spoke", "spending": "spent", "splitting": "split", "standing": "stood", "sticking": "stuck",
    "taking": "took", "teaching": "taught", "telling": "told", "thinking": "thought", "understanding": "understood",
    "winning": "won", "writing": "wrote",
}
NOT_VERBS = {"anything", "billing", "ceiling", "evening", "everything", "morning", "nothing", "pricing", "something",
             "spring", "string", "thing", "things"}


def compaction_note(data: dict[str, Any]) -> str:
    if data.get("error"):
        return "Context compaction skipped: " + str(data["error"])
    head = "Context nearly full, compacted as a fallback" if data.get("fallback") else "Context compacted"
    return (f"{head}: {int(data.get('tokens_before') or 0):,} → "
            f"~{int(data.get('estimated_tokens_after') or 0):,} tokens; original transcript archived")


def past_tense(title: str) -> str:
    """"Clarifying the task" -> "Clarified the task": a reasoning step's title once the step is over. Only a leading
    -ing word changes (and one joined to it by "and" or "or"); anything else is left as it is."""
    words = title.split(" ")

    def past(word: str) -> str | None:
        low = word.lower()
        if not low.endswith("ing") or len(low) < 5 or not low.isalpha() or low in NOT_VERBS:
            return None
        for prefix in ("", "re", "un", "over", "out", "mis", "under"):
            if low.startswith(prefix) and low[len(prefix):] in IRREGULAR:
                done = prefix + IRREGULAR[low[len(prefix):]]
                break
        else:
            stem = low[:-3]
            done = (stem[:-1] + "ied" if stem.endswith("y") and stem[-2:-1] not in "aeiou" else
                    stem + "d" if stem.endswith("e") else stem + "ed")
        return done.capitalize() if word[0].isupper() else done

    first = past(words[0]) if words else None
    if first is None:
        return title
    words[0] = first
    for i in range(1, len(words) - 1):
        if words[i] in ("and", "or") and (joined := past(words[i + 1])):
            words[i + 1] = joined
    return " ".join(words)


def kfmt(n: float) -> str:
    return f"{n / 1e6:.1f}M" if n >= 1e6 else f"{n / 1e3:.1f}K" if n >= 1e3 else f"{int(n)}"


def edit_note(data: dict[str, Any]) -> str:
    """What a context edit did, in tokens: "48.2K → ≈9.6K tokens (-80%)"; in items when no request has reported
    usage yet."""
    t0, t1 = int(data.get("tokens_before") or 0), data.get("tokens_after_est")
    if t0 and t1 is not None:
        note = f"{kfmt(t0)} → ≈{kfmt(t1)} tokens ({100 * (t1 - t0) / t0:+.0f}%)"
    else:
        note = f"{data['before']} → {data['after']} items"
    images = int(data.get("images_after") or 0) - int(data.get("images_before") or 0)
    if images:
        note += f" · {images:+d} image{'s' if abs(images) != 1 else ''}"
    return note


def viewed_note(viewed: list[dict[str, Any]]) -> str:
    """The images a model put into its context to view them: "2 images · 1400×954, 1400×954"."""
    sizes = [f"{v['w']}×{v['h']}" if v.get("w") else f"{v.get('kb', 0)} KB" for v in viewed]
    shown = ", ".join(sizes[:3]) + (f", +{len(sizes) - 3}" if len(sizes) > 3 else "")
    return f"{len(viewed)} image{'s' if len(viewed) != 1 else ''} · {shown}"


def usd_text(amount: float | None, *, known: bool, at_api_prices: bool, precise: bool = False,
             lower_suffix: str = "+") -> str:
    """Keep sub-cent charges visible and avoid rounding a lower bound up to the next cent."""
    if amount is None:
        return "unknown"
    value = f"{amount:,.2f}"
    if (precise or not known or amount < 0.01) and round(amount, 2) != round(amount, 9):
        value = f"{amount:,.9f}".rstrip("0").rstrip(".")
    return ("≈" if at_api_prices else "") + "$" + value + ("" if known else lower_suffix)


def root_cost_text(meta: dict[str, Any], *, long: bool = False) -> str:
    usage = subagent_usage.normalize(meta, "freehand.meta")
    if usage["cost_usd"] is None:
        return "cost unknown" if long else "unknown"
    api_prices = cost_at_api_prices(meta)
    price = usd_text(usage["cost_usd"], known=usage["cost_known"], at_api_prices=api_prices)
    return price + (" at API prices" if long and api_prices else "")


def cost_text(agent: Agent, long: bool = True) -> str:
    m = agent.meta
    if not m.get("input_tokens") and not m.get("model_calls"):
        return ""
    return root_cost_text(m, long=long)


def delegation_text(meta: dict[str, Any]) -> str:
    count = meta.get("subagents_count")
    if not count:
        return ""
    price = subagent_usage.delegation_cost(meta, include_tokens=True)
    duration = meta.get("subagents_duration_s") or 0
    return f"{count} subagent{'s' if count != 1 else ''} · {duration:g}s · {price}"


def status_text(agent: Agent) -> str:
    m, cfg = agent.meta, agent.cfg
    cached = f" ({100 * m['cached_tokens'] / m['input_tokens']:.0f}% cached)" if m["input_tokens"] else ""
    cost = f" · {price}" if (price := cost_text(agent)) else ""
    if m.get("subagents_count"):
        cost += " · " + delegation_text(m)
    window = cfg.get("context_window")
    used = (f"{kfmt(m['last_context_tokens'])}/{kfmt(window)} ({100 * m['last_context_tokens'] / window:.0f}%)"
            if window else kfmt(m["last_context_tokens"]))
    return (f"{cfg['model']} · {cfg.get('reasoning_effort')} · prev request: {used} input tokens · "
            f"session in {kfmt(m['input_tokens'])}{cached} out {kfmt(m['output_tokens'])}{cost}")


def context_share(agent: Agent) -> float | None:
    """The share of the context window the last request used, or None before the first one."""
    window, used = agent.cfg.get("context_window"), agent.meta.get("last_context_tokens") or 0
    return min(1.0, used / window) if window and used else None


def user_item_text(item: Any) -> str:
    """Raw text of a user-role item in any provider's format."""
    if not isinstance(item, dict) or item.get("role") != "user":
        return ""
    content = item.get("content")
    if isinstance(content, str):
        return content
    return " ".join(str(b.get("text", "")) for b in content or [] if isinstance(b, dict))


def is_view_image_item(item: Any) -> bool:
    """Recognize image captions with their attachment or its provider rejection marker."""
    if not isinstance(item, dict) or item.get("role") != "user":
        return False
    content = item.get("content")
    text_types = ("input_text", "text")
    if isinstance(content, str):
        caption = content
    elif (isinstance(content, list) and len(content) in (1, 2) and isinstance(content[0], dict)
          and content[0].get("type") in text_types and isinstance(content[0].get("text"), str)):
        caption = content[0]["text"]
    else:
        return False
    prefix = "[harness] view_image "
    if not caption.startswith(prefix):
        return False
    if isinstance(content, list) and len(content) == 2:
        part = content[1]
        return (bool(caption[len(prefix):].strip()) and isinstance(part, dict)
                and (part.get("type") in ("input_image", "image_url", "image")
                     or (part.get("type") in text_types and part.get("text") == providers.IMAGE_REMOVED)))
    # * Provider conversion can merge the caption and rejection marker into a single text block.
    return (caption.endswith(providers.IMAGE_REMOVED)
            and bool(caption[len(prefix):-len(providers.IMAGE_REMOVED)].strip()))


def _is_harness_note(item: Any) -> bool:
    if not isinstance(item, dict) or item.get("role") not in ("developer", "system", "user"):
        return False
    if is_view_image_item(item):
        return False
    content = item.get("content")
    if isinstance(content, list) and content and all(
        isinstance(part, dict) and part.get("type") in ("text", "input_text") and isinstance(part.get("text"), str)
        for part in content
    ):
        content = "".join(part["text"] for part in content)
    return isinstance(content, str) and content.startswith("[harness]")


def _rewind_image_text(raw: str, event: dict[str, Any]) -> str | None:
    """Verify the original text against the suffix left by rejected attachments, split or merged."""
    original, images = event.get("text"), event.get("images")
    if not isinstance(original, str) or not raw.startswith(original):
        return None
    # * Literal markers belong to the original prefix. Each attachment can account for one extra marker.
    suffix = raw[len(original):]
    if not suffix.strip():
        return original
    marker = providers.IMAGE_REMOVED
    if type(images) is int and images > 0 and suffix.count(marker) == images and not suffix.replace(marker, "").strip():
        return original
    return None


def _unpaired_image_text(content: Any, users: list[dict[str, Any]]) -> str | None:
    """Recover a unique journal spelling when a deletion breaks positional pairing."""
    # * Display joins insert spaces. Provider conversion preserves the exact concatenation, even for merged markers.
    raw = providers._plain(content)
    blocks = content if isinstance(content, list) else ()
    kept = sum(isinstance(part, dict) and part.get("type") in IMAGE_TYPES for part in blocks)
    marker = providers.IMAGE_REMOVED
    originals = set()
    for event in users:
        text, images = event.get("text"), event.get("images", 0)
        if not isinstance(text, str) or type(images) is not int or images < kept:
            continue
        removed = images - kept
        if len(raw) == len(text) + removed * len(marker) and raw == text + marker * removed:
            originals.add(text)
    return originals.pop() if len(originals) == 1 else None


def bound_cut_point(items: list[dict[str, Any]], record: dict[str, Any] | None, target: dict[str, Any],
                    users: list[dict[str, Any]], origins: dict[str, Any], provider: str) -> int | None:
    """Resolve a journal turn to its verified active representation, independent of provider item offsets."""
    from freehand.export import user_text

    matches = user_origins.positions(origins, items, provider)
    by_id = {origins["entries"][number]["msg_id"]: (i, origins["entries"][number])
             for i, number in matches.items()}
    snippet = user_text(str(target.get("text", "")))[:200]
    for event in users:
        pair = by_id.get(event["msg_id"])
        if event["msg_id"] == target["msg_id"]:
            if not pair or not user_origins.verified_original(pair[1], event):
                return None
            index = pair[0]
            at = int(record.get("items") or 0) if record is not None else -1
            # * A saved checkpoint can move over generated notes only, never over a confirmed human copy.
            if 0 <= at <= index < at + 3 and all(
                    i not in matches and _is_harness_note(items[i]) for i in range(at, index)):
                return at
            return index
        if (origins["complete"] and snippet and snippet in user_text(str(event.get("text", "")))
                and (not pair or not user_origins.verified_original(pair[1], event))):
            # * A prior matching turn missing after a manual edit or rolling summary remains a cut barrier.
            return None
    return None


def rewind_cut_point(items: list[dict[str, Any]], record: dict[str, Any] | None, text: str, nth: int, *,
                     origins: dict[str, Any] | None = None, provider: str | None = None,
                     users: list[dict[str, Any]] | None = None, summary_index: int | None = None) -> int | None:
    # * Export imports the shared formatting helpers from this module.
    from freehand.export import user_text

    text = text.strip()
    snippet = text[:200]
    if not snippet or nth < 0:
        return None

    # * Chat represents notes as user messages. Compare the registry against all retained copies before
    # * using a prefix either to skip a match or to move the cut back over flushed notes.
    tracked = Counter((origins or {}).get("digests", ()))
    complete = (origins or {}).get("complete") is True
    copies: dict[str, list[int]] = defaultdict(list)
    notes, matches, captions = set(), set(), set()
    marker_hits = {}
    projected = {}
    for i, item in enumerate(items):
        if i == summary_index:
            continue
        if _is_harness_note(item):
            notes.add(i)
        raw = user_item_text(item)
        if not raw:
            continue
        if tracked and (digest := user_digest(item, provider)) in tracked:
            copies[digest].append(i)
        if is_view_image_item(item):
            # * A user attachment can have the same caption as a tool image. Both remain barriers to note skipping.
            captions.add(i)
        # * The journal omits generated project and skill instructions.
        visible = user_text(raw)
        if snippet in visible:
            matches.add(i)
            projected[i] = visible
            if origins is not None and raw.rstrip().endswith(providers.IMAGE_REMOVED):
                marker_hits[i] = raw

    conflicts = []
    for digest, indices in copies.items():
        count = tracked[digest]
        if not complete and count != len(indices):
            # * Untracked legacy copies can be either human messages or notes.
            continue
        notes.difference_update(indices[:count])
        captions.difference_update(indices[:count])
        if count < len(indices):
            # * A mixed group contributes its known multiplicity to later ordinals, but no individual copy
            # * can be identified as human. Neither a target nor a checkpoint may split that group.
            conflicts.append((indices[0], indices[-1]))
            matches.difference_update(indices[count:])
        elif count > len(indices) and matches.intersection(indices):
            # * A missing matching copy can shift even a later, otherwise unambiguous ordinal.
            conflicts.append((indices[0], len(items) - 1))

    matches.difference_update(notes, captions)
    if marker_hits:
        # * Only unambiguous human positions can be paired with the journal, including mid-turn deliveries.
        confirmed = sorted(i for digest, indices in copies.items() if len(indices) == tracked[digest] for i in indices)
        evidence = dict(zip(confirmed, users)) if users is not None and len(confirmed) == len(users) else {}
        for i in matches.intersection(marker_hits):
            raw = marker_hits[i]
            original = _rewind_image_text(raw, evidence.get(i, {}))
            if complete and users and not evidence and i in confirmed:
                original = _unpaired_image_text(items[i]["content"], users)
                if original is None:
                    # * An ambiguous spelling cannot prove a matching journal occurrence survived.
                    projected[i] = None
            if original is None:
                # * An uncertain suffix cannot shift the ordinal if the prefix already matches.
                prefix = raw.rstrip()
                while prefix.endswith(providers.IMAGE_REMOVED):
                    prefix = prefix.removesuffix(providers.IMAGE_REMOVED).rstrip()
                if snippet not in user_text(prefix):
                    conflicts.append((i, len(items) - 1))
            elif snippet not in user_text(original):
                matches.remove(i)
            else:
                projected[i] = user_text(original)

    if complete and users is not None:
        # * Compaction can retire a digest entirely. Check only matching journal messages, including
        # * deliveries, and count each retained human copy at most once. A later identical copy cannot
        # * prove which occurrence survived if the group spans the requested ordinal.
        retained = Counter(projected[i] for digest, indices in copies.items()
                           for i in indices[:tracked[digest]] if i in matches)
        expected = [visible for event in users if snippet in (visible := user_text(str(event.get("text", ""))))]
        missing = Counter(expected) - retained
        if any(visible in missing for visible in expected[:nth + 1]):
            return None

    at = int(record.get("items") or 0) if record is not None else -1
    found = sorted(matches)
    if nth < len(found):
        target = found[nth]
    elif found and origins is None:
        # * Legacy callers without an origin registry use the last surviving match after a context edit.
        return found[-1]
    elif (not complete and not found and nth == 0 and at != summary_index
          and 0 <= at < len(items) and user_item_text(items[at]).strip() == text):
        # * Only a full text match at the recorded index identifies a literal copy of an image caption.
        target = at
    else:
        return None
    if users is not None and origins and origins.get("version") == 2:
        # * A legacy ordinal must not take a later ID-bound message for a missing unbound occurrence.
        bound = user_origins.positions(origins, items, provider)
        if target in bound and origins["entries"][bound[target]]["msg_id"]:
            return None
    # * Conversion can shift a checkpoint into a previous reply or onto a later copy of the request.
    cut = at if 0 <= at <= target < at + 3 and all(i in notes for i in range(at, target)) else target
    if any(first <= target <= last or first <= cut <= last for first, last in conflicts):
        return None
    return cut


def rewind_match(shown: list[dict[str, Any]], n: int) -> tuple[str, int]:
    """Count repeated turns by their transcript text, since different commands can expand to the same request."""
    matches = [e.get("transcript", e["text"]) for e in shown]
    snippet = matches[n].strip()[:200]
    nth = sum(1 for text in matches[:n] if snippet and snippet in text)
    return matches[n], nth


def said_item(provider: str, text: str) -> dict[str, Any] | None:
    """What the model had written of a reply when it was stopped, as an item of its transcript in *provider*'s
    format (None for one this does not know): the model reads on from there, as the person saw it."""
    if provider == providers.RESPONSES:
        return {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}
    if provider == providers.CHAT:
        return {"role": "assistant", "content": text}
    return None


def duration(seconds: float) -> str:
    s = int(seconds)
    return f"{s}s" if s < 60 else f"{s // 60}m {s % 60:02d}s" if s < 3600 else f"{s // 3600}h {s % 3600 // 60:02d}m"
