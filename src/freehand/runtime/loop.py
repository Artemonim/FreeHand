"""The runtime's ReAct turn loop, driven through an explicit Agent host and injected dependencies."""
from __future__ import annotations

import contextlib
import json
import re
from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True)
class LoopDependencies:
    """Module-level runtime seams owned by the Agent facade."""

    monotonic: Callable[[], float]
    retry_delay_s: Callable[[], float]
    write_json: Callable[..., bytes]
    model_error: type[Exception]
    unpaired: re.Pattern[str]
    image_input_error: Callable[[str], bool]
    usage_limit_code: str
    continue_text: str
    auth: Any
    compaction: Any
    progress: Any
    subagent: Any


def run_turn(agent: Any, interactive: bool, deps: LoopDependencies) -> tuple[str, str]:
    """Call the model and run its tools until the turn ends; returns (status, summary). A turn ends when the model
    replies without a tool call (summary = the reply; status "done" headless, "replied" interactive) or a stop
    condition is reached."""
    if agent.read_only:
        return "error", deps.continue_text
    completed = False
    agent._failed_request = False
    agent._overload_waits = []
    agent._in_turn = True
    try:
        status, summary = agent._run_turn(interactive)
        if status != "replied":
            # * Headless runs have no continuing owner to receive or stop command trees.
            agent.bash_jobs.drain(cancel=True)
            agent.drain_subagents(cancel=status != "done")
            agent._check_cancel()
        completed = status == "replied" and agent.keepalive_idle
        agent.meta["last_activity_at"] = agent.timers.wall()
        if status in ("done", "replied"):
            agent.timers.idle()
        return status, summary
    except BaseException:
        agent.drain_background_jobs(cancel=True)
        raise
    finally:
        agent._step_started = None
        agent._overload_waits = None
        agent._in_turn = False
        agent._keepalive_reply = agent._keepalive_wire = agent._keepalive_policy = None
        if not completed:
            agent.keepalive.invalidate()


def run_turn_loop(agent: Any, interactive: bool, deps: LoopDependencies) -> tuple[str, str]:
    ModelError = deps.model_error
    # Keep session-wide turn numbers while giving each run its own loop budget.
    start_turn = agent.meta["turn"]
    retry = agent._prepared_retry is not None
    reopen = True
    empty_replies = 0
    progress = deps.progress.Reminder() if agent.cfg.get("progress_updates") is True else None
    overflow_compacted = False
    while True:
        agent._step_started = deps.monotonic()
        m = agent.meta
        if m["turn"] - start_turn >= int(agent.cfg.get("max_turns") or 10**9):
            return "stopped_max_turns", f"max_turns={agent.cfg.get('max_turns')} reached"
        if agent.cfg.get("max_cost_usd") and m["cost_usd"] >= float(agent.cfg["max_cost_usd"]):
            return "stopped_max_cost", f"max_cost_usd={agent.cfg.get('max_cost_usd')} reached"
        agent._check_cancel()
        # * The failed request already includes its delivered messages, notices and compaction.
        if not retry:
            agent.load_transcript_if_edited()
            agent.flush_notes()
            if problem := agent._deliver_pending():
                return "error", problem
        m["turn"] += 1
        # * Budget the same system prefix that the main request uses, even after a tool or a lease handoff.
        agent._refresh_todo_prompt()
        if not retry and not overflow_compacted:
            agent.compact_context()
        if agent.cfg.get("max_cost_usd") and m["cost_usd"] >= float(agent.cfg["max_cost_usd"]):
            return "stopped_max_cost", f"max_cost_usd={agent.cfg.get('max_cost_usd')} reached"
        if not retry and progress is not None:
            note = progress.continuation(agent.has_background_jobs())
            if note:
                agent.append_note(note)
                agent.journal("progress_reminder", count=progress.sent)
                agent.save_transcript()
        if not retry:
            agent.subagent_jobs.deliver(reopen=reopen)
            if not deps.subagent.tools_disabled():
                agent.bash_jobs.deliver(reopen=reopen)
            reopen = False
        # * An exact request retry already has its arrivals, but wall-clock timers may have elapsed since failure.
        if agent.timer_enabled:
            agent.timers.deliver()
            if agent._resume_timers_pending:
                agent.timers.resume()
                agent._resume_timers_pending = False
        first_retry, retry = retry, False
        try:
            agent.observe("model_call", turn=m["turn"])
            with agent._with_edit_report(retry=first_retry):
                enabled = deps.compaction.settings(agent.cfg)["enabled"]
                checkpoint = deps.compaction.usage_checkpoint(agent) if enabled else None
                resp = agent.call_model()
        except ModelError as exc:
            failure = agent._take_model_error(exc)
            # An effort validation error cannot be repaired by rewriting the conversation or dropping thinking.
            if exc.status == 400 and re.search(r"\beffort\b|\breasoning_effort\b", exc.body, re.I):
                agent._journal_model_error(failure, terminal=True)
                agent._failed_request = True
                return "error", agent.failure_text(exc)
            if deps.compaction.overflow(exc):
                # * A user interrupt during the summary still leaves one intercepted overflow attempt.
                recovered = None
                try:
                    recovered = not overflow_compacted and agent.compact_context(force=True)
                finally:
                    agent._journal_model_error(failure, terminal=recovered is False)
                if recovered:
                    overflow_compacted = True
                    continue
                window = f" of {int(agent.cfg['context_window']):,}" if agent.cfg.get("context_window") else ""
                return "context_full", (f"the context no longer fits the model's window{window} tokens "
                                        f"(last request: {m['last_context_tokens']:,} tokens before this turn)")
            if agent.edited_pending and exc.rejects_transcript_edit() and agent._last_good.is_file():
                agent._journal_model_error(failure, terminal=False)
                # * The rejection applies only to the submitted revision. Validate a newer edit separately.
                if agent.load_transcript_if_edited(when="mid-turn"):
                    continue
                agent.items = json.loads(agent._last_good.read_text(encoding="utf-8"))["items"]
                agent._restore_origins()
                m.pop("pending_edit_report", None)
                agent.context_est = None
                reason = f"HTTP {exc.status}" if exc.status in (400, 422) else "stream validation"
                agent.append_note(f"[harness] the API rejected your edited transcript ({reason}); "
                                  "the last accepted transcript was restored.")
                agent.journal("transcript_revert", error=reason)
                agent.edited_pending = False
                agent.save_transcript()
                agent.save_meta()
                continue
            if exc.status == 400 and deps.unpaired.search(exc.body) and agent.repair_tool_pairs():
                agent._journal_model_error(failure, terminal=False)
                continue
            image_rejected = ((exc.status in (400, 422)
                               and (re.search(r"\b(?:image|vision|multimodal)\b", exc.body, re.I)
                                    or deps.image_input_error(exc.body)))
                              or (exc.status == 200 and deps.image_input_error(exc.body)))
            if image_rejected and agent._strip_images():
                agent._journal_model_error(failure, terminal=False)
                # A rejected image part poisons every later request, including crash resumes: drop the attachments
                # and keep going rather than losing the run.
                # strip_images already leaves the existing rejection marker in place of each image.
                if exc.status in (400, 422):
                    agent.append_note(f"[harness] the API rejected an attached image (HTTP {exc.status}), "
                                      "so every image attached so far was removed from your transcript. "
                                      "Inspect such files with bash before viewing them.")
                agent.journal("image_strip", error=f"HTTP {exc.status}")
                agent.save_transcript()
                agent.save_meta()
                continue
            if (exc.status == 400 and re.search(r"reasoning|encrypted|thinking|signature|thought", exc.body, re.I)
                    and agent.provider.strip_reasoning(agent.items)):
                agent._journal_model_error(failure, terminal=False)
                # Encrypted reasoning only verifies for the model that produced it, e.g. after /model.
                agent.append_note("[harness] the API rejected earlier reasoning items (HTTP 400), so "
                                  "they were removed from your transcript. Error: " + exc.body[:1000])
                agent.journal("reasoning_strip", error=exc.body[:1000])
                agent.save_transcript()
                agent.save_meta()
                continue
            agent._journal_model_error(failure, terminal=True)
            if exc.code == deps.usage_limit_code:
                return "stopped_usage_limit", ("Usage limit reached on your ChatGPT plan (or on Freehand's share "
                                               f"of it). Manage usage: {deps.auth.USAGE_URL}")
            if exc.code == "context_length_exceeded" or re.search(
                    r"context (length|window)|maximum context|prompt is too long|input token count.*exceeds|"
                    r"exceeded the model's context size",
                    exc.body, re.I):
                window = f" of {int(agent.cfg['context_window']):,}" if agent.cfg.get("context_window") else ""
                return "context_full", (f"the context no longer fits the model's window{window} tokens "
                                        f"(last request: {m['last_context_tokens']:,} tokens before this turn)")
            agent._failed_request = True
            return "error", agent.failure_text(exc)
        except deps.auth.NeedLogin as exc:
            agent._journal_model_error(agent._take_model_error(exc), terminal=True)
            return "error", f"{exc}"
        accepted_edit = agent.edited_pending
        agent.edited_pending = False      # the API accepted what we sent
        m.pop("rollback_user_origins", None)
        m.pop("rollback_cards", None)
        steering = (agent.steered(list(resp["_steered"]), resp.get("output"), resp.get("_steer_context"))
                    if resp.get("_steered") else [])
        if accepted_edit or steering:
            # * A tool can edit history before the next save. Unfinished calls never belong in rollback.
            deps.write_json(agent._last_good, {"items": [*agent.items, *steering]})
        agent.account(resp)
        overflow_compacted = False
        if checkpoint is not None:
            agent.meta["compaction_usage"] = {**checkpoint, "tokens": m["last_context_tokens"]}
        refused = agent.handle_refusal(resp)
        if refused:
            # * A refused response discards model output, but accepted steering is still human input.
            agent.items.extend(steering)
            agent.save_transcript()
            agent.save_meta()
            return "stopped_refusal", refused
        new_items, calls, reply = agent.provider.digest(resp, bool(agent.cfg.get("keep_reasoning_items", True)))
        if not calls and not reply.strip() and resp.get("status") != "incomplete":
            # A completed API request can still contain no answer. Retry without adding empty assistant turns
            # or extra harness notes to the context; the trace and usage keep every attempt.
            empty_replies += 1
            failure = dict(**agent._model_error_context(), status=200, code=None, error_type="EmptyReply",
                           message="Empty model reply")
            agent._journal_model_error(failure, terminal=empty_replies >= 3)
            agent.items.extend(steering)
            agent.save_transcript()
            agent.save_meta()
            if empty_replies >= 3:
                return "error", ("the model returned no assistant text or tool calls in 3 consecutive responses; "
                                 "no final answer was received")
            delay = deps.retry_delay_s()
            agent._journal_retry_wait("empty", empty_replies, None, delay, failure)
            agent.log(f"model returned no assistant text or tool calls; retrying in {delay:g}s "
                      f"({empty_replies}/2)")
            agent.observe("retry", reason="the model sent an empty reply", status=None, wait_s=delay,
                          attempt=empty_replies, max_retries=2, layer="empty")
            agent._sleep(delay)
            continue
        empty_replies = 0
        if progress is not None:
            progress.observe(reply)
        reply_start = len(agent.items)
        agent.items.extend(new_items)
        if resp.get("status") == "incomplete":
            agent.notes.append(f"[harness] the model response was cut off: "
                               f"{json.dumps(resp.get('incomplete_details'))}")
        if reply:
            incomplete = {"incomplete": True} if resp.get("status") == "incomplete" else {}
            agent.journal("assistant", text=reply, **incomplete)
        if calls or resp.get("status") != "incomplete":
            agent._retain_keepalive(resp, "tools" if calls else "idle")
        with (progress.tool_work(agent.has_background_jobs) if progress is not None
              else contextlib.nullcontext()):
            plan = agent._run_tools(calls)
        agent.meta["last_activity_at"] = agent.timers.wall()
        block_edit = plan is not None and plan.block_edit
        if plan is None or block_edit or not agent._apply_checkpoint(plan, reply_start):
            agent.load_transcript_if_edited(when="mid-turn")
            agent._turn_notes()
            # * A rejected or empty checkpoint stays in the unsaved tail until the next normal save.
            # * Accepted steering and other tools still require their ordinary durable delivery.
            if block_edit or steering or len(calls) != 1 or calls[0].get("name") != "checkpoint":
                agent.save_transcript()
            agent.save_meta()
        agent.log(agent.status_line()[10:] + f" | {len(calls)} tool calls | {len(agent.items)} items")
        # A reply cut off by the output limit is not the model's decision to stop: it gets another call.
        if not calls and resp.get("status") != "incomplete":
            return ("replied" if interactive else "done"), reply
