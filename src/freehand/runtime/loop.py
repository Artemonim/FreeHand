"""The runtime's ReAct turn loop, driven through an explicit Agent host and injected dependencies."""
from __future__ import annotations

import contextlib
import json
import re
from dataclasses import dataclass
from typing import Any, Callable

if __package__:
    from . import cliff, providers, repetition, shellenv
else:
    import cliff
    import providers
    import repetition
    import shellenv


class Repetition:
    """One agent's last three cycles. Only accepted, continuing main replies can add a step."""

    def __init__(self) -> None:
        self._todos: bytes | None = None
        self.reset()

    def reset(self) -> None:
        self._window: list[tuple | bytes] = []
        self._tools: dict[int, tuple] | None = None
        self._period = self._extra = 0
        self.pending = False

    def plan(self, todos: list[dict[str, str]]) -> None:
        current = repetition.digest(todos)
        if current != self._todos:
            self.reset()
            self._todos = current

    def begin(self) -> None:
        self._tools = {}

    def record(self, call: Any, result: str, structured: dict[str, Any] | None) -> None:
        if self._tools is None:
            return
        if structured and repetition.progress(call.name, structured):
            self.reset()
        elif key := repetition.tool(call, result, structured):
            # * Parallel completions can arrive out of order; the step follows the model's call order.
            self._tools[call.number] = key
        else:
            # * A live poll exempts the whole step, including calls recorded before or after it.
            self.reset()

    def continued(self, agent: Any, has_calls: bool, reply: str) -> bool:
        """Stop only on the second continuation of the same phase after the nudge."""
        tools, self._tools = self._tools, None
        if agent.has_pending_input() or (has_calls and not tools):
            self.reset()
            return False
        if tools is None:
            return False
        step = tuple(tools[i] for i in sorted(tools)) if has_calls else repetition.digest(reply.strip())
        if self._period and step != self._window[-self._period]:
            self.reset()
        self._window.append(step)
        del self._window[:-9]
        if self._period:
            self._extra += 1
            return self._extra == 2
        for period in (1, 2, 3):
            if len(self._window) >= 3 * period and self._window[-3 * period:] == self._window[-period:] * 3:
                self._period, self.pending = period, True
                event = dict(action="nudge", period=period, repeats=3)
                agent._journal_diagnostic(repetition.REASON, **event)
                agent.observe(repetition.REASON, turn=agent.meta["turn"], **event)
                break
        return False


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
    agent._turn_error = {}
    agent._repetition.reset()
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
        agent._turn_error = {}
        agent.drain_background_jobs(cancel=True)
        raise
    finally:
        agent._repetition.reset()
        agent._step_started = None
        agent._overload_waits = None
        agent._in_turn = False
        agent._keepalive_reply = agent._keepalive_wire = agent._keepalive_policy = None
        if not completed:
            agent.keepalive.invalidate()


def request_with_media_retry(agent: Any, deps: LoopDependencies, send: Callable[[], Any]) -> tuple[Any, bool]:
    """Rebuild the submitted view once after a proven omission, without running another turn prologue."""
    entries = agent.meta["user_origins"]["entries"]
    through = entries[-1]["msg_id"] if entries else None
    try:
        return send(), False
    except deps.model_error as exc:
        agent._check_cancel()
        if exc.status != 413 or exc.size_error != "media" or not agent._omit_old_image(through, exc):
            raise
    agent._check_cancel()
    agent._payload_retry = True
    try:
        return send(), True
    except deps.model_error as exc:
        exc.after_payload_retry = True
        raise
    finally:
        agent._payload_retry = False


def _main_request(agent: Any, deps: LoopDependencies, retry: bool) -> tuple[dict[str, Any], dict[str, Any] | None]:
    agent.observe("model_call", turn=agent.meta["turn"])
    with agent._with_edit_report(retry=retry):
        enabled = deps.compaction.settings(agent.cfg)["enabled"]
        track = (enabled or agent.checkpoint_enabled
                 or (agent.cfg.get("context_window") and not shellenv.vanilla_enabled()))
        # * A one-request suffix cannot serve as the durable prefix for later usage estimates.
        checkpoint = deps.compaction.usage_checkpoint(agent) if track and not agent._repetition.pending else None
        response = agent.call_model()
        agent._repetition.pending = False
        return response, checkpoint


def _cost_limit(agent: Any) -> tuple[str, str] | None:
    limit = agent.cfg.get("max_cost_usd")
    if limit and agent.meta["cost_usd"] >= float(limit):
        return "stopped_max_cost", f"max_cost_usd={limit} reached"
    return None


def _context_full(agent: Any) -> tuple[str, str]:
    window = f" of {int(agent.cfg['context_window']):,}" if agent.cfg.get("context_window") else ""
    return "context_full", (f"the context no longer fits the model's window{window} tokens "
                            f"(last request: {agent.meta['last_context_tokens']:,} tokens before this turn)")


def _cliff_request(agent: Any, budget: cliff.Budget) -> dict[str, Any] | None:
    """Rebuild the view on the one permitted media retry. Never consume an edit report or a steer here."""
    agent._check_cancel()
    request = cliff.Request(agent, agent._request_items(main=False), budget)
    last, estimate = agent.meta["last_context_tokens"], agent.context_est
    agent._summary_request, agent._compacting = request, True
    try:
        response = agent.call_model()
    except providers.CliffUnavailable:
        agent._check_cancel()
        return None
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        # * A malformed provider envelope cannot authorize a checkpoint.
        agent._check_cancel()
        return None
    else:
        try:
            agent.account(response)
        except providers.InvalidUsage:
            agent._check_cancel()
            return None
    finally:
        agent._summary_request, agent._compacting = None, False
        agent.meta["last_context_tokens"], agent.context_est = last, estimate
    agent.save_meta()
    agent.observe("usage")
    return response


def _try_cliff(agent: Any, deps: LoopDependencies, budget: cliff.Budget) -> bool:
    try:
        response, _ = request_with_media_retry(agent, deps, lambda: _cliff_request(agent, budget))
    except (deps.model_error, deps.auth.NeedLogin) as exc:
        agent._check_cancel()
        if isinstance(exc, deps.model_error) and exc.payload_too_large:
            raise
        agent._intercept_model_error(exc)
        return False
    agent._check_cancel()
    agent._refresh_todo_prompt()
    return response is not None and agent._apply_cliff(response, budget.threshold)


@dataclass
class _Recovery:
    """Stay disarmed until the main model accepts a genuinely smaller prefix."""

    attempted: bool = False
    forced: bool = False

    def force(self, agent: Any) -> bool:
        agent._check_cancel()
        if self.forced:
            return False
        self.forced = True
        recovered = agent.compact_context(force=True)
        agent._check_cancel()
        return recovered

    def prepare(self, agent: Any, deps: LoopDependencies, budget: cliff.Budget | None,
                settings: dict[str, Any]) -> tuple[str, str] | None:
        if self.forced or deps.compaction.has_messages_override(agent):
            return None
        items = agent._request_items()
        tokens = deps.compaction.context_tokens(agent, items)
        limit = deps.compaction.threshold(agent.cfg, settings)
        if (settings["enabled"] and limit is not None and tokens > limit
                and (budget is None or tokens < budget.threshold)):
            agent.compact_context()
            if stop := _after_service(agent, deps):
                return stop
            items = agent._request_items()
            tokens = deps.compaction.context_tokens(agent, items)
        if budget is None or tokens < budget.threshold:
            cliff.notify(agent, tokens, budget)
            return None
        if agent._repetition.pending:
            # * The main request crosses the threshold with its suffix, but the cliff has its own directive.
            items = agent._request_items(main=False)
            tokens = deps.compaction.context_tokens(agent, items)
        if not self.attempted and agent.checkpoint_enabled and budget.fits(agent, items, tokens):
            self.attempted = True
            if _try_cliff(agent, deps, budget):
                if stop := _after_service(agent, deps):
                    return stop
                # * Late arrivals can consume the space freed by the accepted checkpoint.
                agent._check_cancel()
                if deps.compaction.context_tokens(agent, agent._request_items()) < budget.threshold:
                    return None
            else:
                agent._check_cancel()
                # * A competing edit supersedes the old request, not just the checkpoint proposal.
                if agent.load_transcript_if_edited(when="mid-turn"):
                    return _after_service(agent, deps)
                if stop := _cost_limit(agent):
                    return stop
        if not self.force(agent):
            return _cost_limit(agent) or _context_full(agent)
        return _after_service(agent, deps)


def _deliver_arrivals(agent: Any, deps: LoopDependencies, *, reopen: bool, retry: bool = False) -> None:
    before = len(agent.items)
    if not retry:
        agent.subagent_jobs.deliver(reopen=reopen)
        if not deps.subagent.tools_disabled():
            agent.bash_jobs.deliver(reopen=reopen)
    # * An exact request retry already has its jobs, but wall-clock timers may have elapsed since failure.
    if agent.timer_enabled:
        agent.timers.deliver()
        if agent._resume_timers_pending:
            agent.timers.resume()
            agent._resume_timers_pending = False
    if len(agent.items) != before:
        agent._repetition.reset()


def _after_service(agent: Any, deps: LoopDependencies) -> tuple[str, str] | None:
    """Long service calls cannot steer. Publish late arrivals before the main request, without another prologue."""
    agent._check_cancel()
    if stop := _cost_limit(agent):
        return stop
    if problem := agent._deliver_pending():
        return "error", problem
    _deliver_arrivals(agent, deps, reopen=False)
    agent._refresh_todo_prompt()
    return None


def _terminal_error(agent: Any, deps: LoopDependencies, exc: Any, failure: dict[str, Any]) -> tuple[str, str]:
    agent._journal_model_error(failure, terminal=True)
    if exc.code == deps.usage_limit_code:
        return "stopped_usage_limit", ("Usage limit reached on your ChatGPT plan (or on Freehand's share "
                                       f"of it). Manage usage: {deps.auth.USAGE_URL}")
    agent._failed_request = True
    return "error", agent.failure_text(exc)


def run_turn_loop(agent: Any, interactive: bool, deps: LoopDependencies) -> tuple[str, str]:
    """Payload failures of any request, including a nested summary, end the turn without a retry receipt."""
    try:
        return _run_steps(agent, interactive, deps)
    except deps.model_error as exc:
        if not exc.payload_too_large:
            raise
        agent._check_cancel()
        agent._journal_model_error(agent._take_model_error(exc), terminal=True)
        return "payload_too_large", agent.failure_text(exc)


def _run_steps(agent: Any, interactive: bool, deps: LoopDependencies) -> tuple[str, str]:
    ModelError = deps.model_error
    # Keep session-wide turn numbers while giving each run its own loop budget.
    start_turn = agent.meta["turn"]
    retry = agent._prepared_retry is not None
    reopen = True
    empty_replies = 0
    progress = deps.progress.Reminder() if agent.cfg.get("progress_updates") is True else None
    recovery = _Recovery()
    while True:
        agent._step_started = deps.monotonic()
        m = agent.meta
        if m["turn"] - start_turn >= int(agent.cfg.get("max_turns") or 10**9):
            return "stopped_max_turns", f"max_turns={agent.cfg.get('max_turns')} reached"
        if stop := _cost_limit(agent):
            return stop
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
        vanilla = shellenv.vanilla_enabled()
        if vanilla and not retry and not recovery.forced:
            agent.compact_context()
            if stop := _cost_limit(agent):
                return stop
        if not retry and progress is not None:
            note = progress.continuation(agent.has_background_jobs())
            if note:
                agent.append_note(note)
                agent.journal("progress_reminder", count=progress.sent)
                agent.save_transcript()
        _deliver_arrivals(agent, deps, reopen=reopen, retry=retry)
        if not retry:
            reopen = False
        settings = deps.compaction.settings(agent.cfg)
        budget = cliff.budget(agent, settings)
        if not retry and not vanilla:
            # * The last arrival can cross the edge. Include the same report the main request would send.
            agent._check_cancel()
            if stop := recovery.prepare(agent, deps, budget, settings):
                return stop
            agent._check_cancel()
        first_retry, retry = retry, False
        try:
            (resp, checkpoint), media_retried = request_with_media_retry(
                agent, deps, lambda: _main_request(agent, deps, first_retry))
        except ModelError as exc:
            agent._check_cancel()
            if exc.payload_too_large:
                raise
            failure = agent._take_model_error(exc)
            # An effort validation error cannot be repaired by rewriting the conversation or dropping thinking.
            if (not exc.size_error and exc.status == 400
                    and re.search(r"\beffort\b|\breasoning_effort\b", exc.body, re.I)):
                agent._journal_model_error(failure, terminal=True)
                agent._failed_request = True
                return "error", agent.failure_text(exc)
            if exc.size_error == "context":
                # * A user interrupt during the summary still leaves one intercepted overflow attempt.
                recovered = None
                try:
                    recovered = not exc.after_payload_retry and recovery.force(agent)
                finally:
                    agent._journal_model_error(failure, terminal=recovered is False)
                if recovered:
                    continue
                return _cost_limit(agent) or _context_full(agent)
            if exc.after_payload_retry:
                # * A different rejection must not trigger another send or a blanket image strip.
                return _terminal_error(agent, deps, exc, failure)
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
            return _terminal_error(agent, deps, exc, failure)
        except providers.InvalidUsage as exc:
            # * call_model already journals terminal provider failures raised during send.
            agent._check_cancel()
            agent._save_stopped_tail()
            return "error", str(exc)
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
        usage_error = resp.get("_usage_error")
        try:
            agent.account(resp)
        except providers.InvalidUsage as exc:
            usage_error = exc
        if isinstance(usage_error, providers.InvalidUsage):
            # * Accepted steering is no longer in the inbox, even when usage invalidates the reply.
            agent.items.extend(steering)
            agent._check_cancel()
            agent._journal_model_error(agent._take_model_error(usage_error), terminal=True)
            agent._save_stopped_tail()
            return "error", str(usage_error)
        if resp.get("_steered"):
            # * Continuation usage already includes earlier output and steer input from the combined tail.
            m.pop("compaction_usage", None)
            agent._main_usage = None
        elif checkpoint is not None:
            usage = {**checkpoint, "tokens": m["last_context_tokens"]}
            if settings["enabled"] or budget is not None:
                m["compaction_usage"] = usage
                agent._main_usage = None
            else:
                # * With no known window and scheduling off, only in-process soft notices need the baseline.
                agent._main_usage = usage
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
            agent._journal_model_error(failure, terminal=media_retried or empty_replies >= 3)
            agent.items.extend(steering)
            agent.save_transcript()
            agent.save_meta()
            if media_retried:
                return "error", "the model returned no assistant text or tool calls after the image retry"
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
        if recovery.attempted or recovery.forced:
            if budget is None or deps.compaction.context_tokens(agent) < budget.threshold:
                recovery = _Recovery()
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
        agent._repetition.begin()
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
        agent._check_cancel()
        if agent._repetition.continued(agent, bool(calls), reply):
            agent._turn_error = {"reason": repetition.REASON}
            return "error", "Repeated steps without progress. Change strategy or provide new input to continue."
