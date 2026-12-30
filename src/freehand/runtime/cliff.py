"""Window-edge checkpoint policy and an isolated, bounded model request."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

if __package__:
    from . import checkpointtool, compaction, shellenv
else:
    import checkpointtool
    import compaction
    import shellenv


DIRECTIVE = ("[harness] The context is nearly full. Call checkpoint once with action compact and a concise "
             "summary of decisions, constraints, progress and remaining work. Do not continue the task yet.")
NOTICE_STEP = 100_000


@dataclass(frozen=True)
class Budget:
    window: int
    reserve: int
    output: int
    margin: int

    @property
    def threshold(self) -> int:
        return self.window - self.reserve

    def fits(self, agent: Any, items: list[dict[str, Any]], tokens: int) -> bool:
        # * Replacing the ordinary tools saves input. Keep the larger of the projected usage and the estimate.
        request = Request(agent, items, self)
        history = max(tokens - compaction.estimate(agent.tools),
                      compaction.estimate(agent.prompt) + compaction.estimate_history(request, items))
        return history + _overhead(agent) + self.output + self.margin <= self.window


def _overhead(agent: Any) -> int:
    return compaction.estimate([checkpointtool.cliff_spec(), agent.provider.note(DIRECTIVE)])


def budget(agent: Any, settings: dict[str, Any]) -> Budget | None:
    window = agent.cfg.get("context_window")
    if type(window) is not int or window <= 0 or shellenv.vanilla_enabled():
        return None
    # * The completion cap includes reasoning. Scale it before reserving space on small models, never afterwards.
    cap = int(agent.cfg.get("max_output_tokens") or 16_384)
    output = min(16_384, max(256, window // 8), max(1, cap))
    margin = min(4096, max(512, window // 32))
    floor = window // 2 if window < 65_536 else max(32_768, settings["reserve_tokens"])
    reserve = max(floor, _overhead(agent) + output + margin)
    return Budget(window, reserve, output, margin)


class Request(compaction.SummaryRequest):
    """Use normal transport, credentials and cancellation without mutating the main request or accepting steers."""

    cliff = True

    def __init__(self, agent: Any, items: list[dict[str, Any]], limit: Budget) -> None:
        super().__init__(agent)
        self.prompt = agent.prompt
        self.tools = [checkpointtool.cliff_spec()]
        self.items = [*items, agent.provider.note(DIRECTIVE)]
        # * Keep the actual Chat route, not arbitrary overrides of history, tools or generation budgets.
        extra = self.cfg.get("request_extra") or {}
        route = {k: extra[k] for k in ("provider", "route", "service_tier") if k in extra}
        if agent.provider.name == "openai-chat" and extra.get("model"):
            self.cfg["model"] = extra["model"]
        self.cfg.update(max_output_tokens=limit.output, mid_turn_steering="off", parallel_tool_calls=False,
                        request_extra=route)


def _first_notice(agent: Any) -> int:
    window = agent.cfg.get("context_window")
    return min(250_000, window * 3 // 5) if type(window) is int and window > 0 else 250_000


def reset_notice(agent: Any, tokens: int) -> None:
    """A still-large compacted context should not immediately prompt another checkpoint."""
    first = _first_notice(agent)
    if tokens < first or not agent.checkpoint_enabled:
        agent.meta.pop("context_notice", None)
    else:
        agent.meta["context_notice"] = {"first": first, "next": tokens + NOTICE_STEP}


def notify(agent: Any, tokens: int, budget: Budget | None) -> None:
    """Append at most one reminder, skipping any intermediate milestones crossed in a single step."""
    first = _first_notice(agent)
    sent = agent.meta.get("context_notice") or {}
    due = sent["next"] if sent.get("first") == first else first
    if not agent.checkpoint_enabled or tokens < due:
        return
    note = f"[harness] Context is about {tokens:,} tokens. Consider checkpoint if useful."
    if budget is not None and tokens + compaction.estimate(agent.provider.note(note)) >= budget.threshold:
        return
    agent.append_note(note)
    agent.meta["context_notice"] = {"first": first, "next": due + ((tokens - due) // NOTICE_STEP + 1) * NOTICE_STEP}
