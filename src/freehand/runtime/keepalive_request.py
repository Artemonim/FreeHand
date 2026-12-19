"""Provider-native request copies and an independent, cancellable ping transport."""
from __future__ import annotations

import copy
import json
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

try:
    from . import prompt_cache, providers
except ImportError:
    import prompt_cache
    import providers

CHAT_FIELDS = frozenset("""
    model messages stream stream_options tools tool_choice parallel_tool_calls max_tokens max_completion_tokens
    reasoning reasoning_effort thinking enable_thinking temperature top_p top_k min_p seed frequency_penalty
    presence_penalty stop provider route service_tier usage top_a repetition_penalty logit_bias logprobs
    top_logprobs user verbosity response_format prompt_cache_key prompt_cache_retention store
""".split())


class Unsupported(ValueError):
    pass


def _pin_anthropic_breakpoint(body: dict[str, Any]) -> None:
    marker = body.pop("cache_control", None)
    if marker is None:
        return
    # * Automatic caching would move the breakpoint to the synthetic suffix. Pin its existing location.
    for msg in reversed(body["messages"]):
        blocks = msg.get("content")
        if isinstance(blocks, str) and blocks:
            msg["content"] = [{"type": "text", "text": blocks, "cache_control": marker}]
            return
        if isinstance(blocks, list):
            for block in reversed(blocks):
                if (isinstance(block, dict) and block.get("type") not in ("thinking", "redacted_thinking")
                        and (block.get("type") != "text" or block.get("text"))):
                    block.setdefault("cache_control", marker)
                    return
    raise Unsupported("cache_breakpoint_unavailable")


def _chat_tail(cfg: dict[str, Any], body: dict[str, Any], tail: list[dict[str, Any]]) -> None:
    if not tail:
        return
    host, _, slug = providers._chat_target(cfg.get("api_base"), body["model"])
    send, fill = providers._chat_sends_reasoning(cfg.get("send_reasoning", "auto"), host, slug,
                                                 body["messages"] + tail)
    msg = tail[-1]
    if not send:
        for key in ("reasoning_content", "reasoning", "reasoning_details"):
            msg.pop(key, None)
    elif fill and msg.get("tool_calls"):
        msg.setdefault("reasoning_content", str(msg.get("reasoning") or ""))
    if msg.get("tool_calls") and (host.endswith("mistral.ai") or slug.startswith(providers._MISTRAL_MODELS)):
        used = {f"\x00{i}": tc["id"] for i, tc in enumerate(
            tc for old in body["messages"] for tc in old.get("tool_calls") or [] if tc.get("id"))}
        for call in msg["tool_calls"]:
            call["id"] = providers._mistral_id(call.get("id"), used)


def _ping_effort(profile: dict[str, Any], cfg: dict[str, Any], body: dict[str, Any], catalog: Path | None) -> str:
    target = prompt_cache.keepalive_effort(profile, cfg, catalog)
    if target == "same":
        return target

    reasoning, thinking, output = (body.get(key) for key in ("reasoning", "thinking", "output_config"))
    if (body.get("enable_thinking") is False or thinking is False or reasoning is False
            or (isinstance(reasoning, dict) and reasoning.get("enabled") is False)):
        return "same"
    # * Provider-specific wire fields can lower the effort below the session setting.
    current = (cfg.get("reasoning_effort"), body.get("reasoning_effort"),
               reasoning.get("effort") if isinstance(reasoning, dict) else reasoning,
               thinking.get("type") if isinstance(thinking, dict) else thinking,
               output.get("effort") if isinstance(output, dict) else None)
    ordered = ("none", "minimal", *prompt_cache.EFFORT_LEVELS)
    preserve = ("off", "disabled", *ordered[:ordered.index(target) + 1])
    return "same" if any(level in preserve for level in current) else target


@dataclass(frozen=True)
class Request:
    provider: str
    url: str = field(repr=False)
    headers: dict[str, str] = field(repr=False)
    body: dict[str, Any] = field(repr=False)
    token: str | None = field(repr=False)
    auth: str
    api_key_env: str | None
    user_agent: str
    cap: int
    tail_tokens: int

    @classmethod
    def build(cls, provider: Any, cfg: dict[str, Any], profile: dict[str, Any], url: str, headers: dict[str, str],
              wire: dict[str, Any], token: str | None, auth: str, user_agent: str, response: dict[str, Any],
              mode: str, *, effort_catalog: Path | None = None) -> Request:
        body = wire
        cap = profile.get("keepalive_max_tokens") or 16
        effort = _ping_effort(profile, cfg, body, effort_catalog)
        tail, _, _ = provider.digest(copy.deepcopy({"output": response.get("output")}))
        if provider.name == providers.RESPONSES:
            key = "input"
            if urlsplit(url).hostname == "api.openai.com":
                cap = max(16, cap)
            body["max_output_tokens"] = cap
            if effort != "same":
                body["reasoning"]["effort"] = effort
            tail = [{k: v for k, v in item.items() if k != "id"} if item.get("type") in provider.UNSENT_ID else item
                    for item in provider.sendable(tail)]
        elif provider.name == providers.ANTHROPIC:
            key = "messages"
            _pin_anthropic_breakpoint(body)
            body["max_tokens"] = cap
            if effort != "same" and not providers.claude_name(cfg["model"]).startswith(providers.NO_ADAPTIVE_THINKING):
                if effort == "none":
                    body["thinking"] = {"type": "disabled"}
                    body.pop("output_config", None)
                else:
                    body["thinking"] = {**body.get("thinking", {}), "type": "adaptive"}
                    body["output_config"] = {**body.get("output_config", {}), "effort": effort}
            tail = provider.sendable(tail)
        else:
            key = "messages"
            if body.keys() - CHAT_FIELDS:
                raise Unsupported("custom_request_unsupported")
            _chat_tail(cfg, body, tail)
            host, _, slug = providers._chat_target(cfg.get("api_base"), body["model"])
            cap_field = "max_completion_tokens" if ("max_completion_tokens" in body or slug.startswith(
                ("o1", "o3", "o4", "gpt-5", "gpt-6"))) else "max_tokens"
            body.pop("max_tokens", None)
            body.pop("max_completion_tokens", None)
            body[cap_field] = cap
            if "store" in body:
                body["store"] = False
            if effort != "same":
                for name in ("reasoning", "reasoning_effort", "thinking", "enable_thinking"):
                    body.pop(name, None)
                body.update(providers._chat_effort(effort, host, slug))
        calls = provider.open_calls(tail)
        if mode == "tools" and calls and all(calls):
            tail += [provider.tool_result(call_id, "[in progress]") for call_id in calls]
            if provider.name == providers.ANTHROPIC:
                tail = provider.joined_results(tail)
        elif mode == "idle" and not calls and tail:
            tail.append(provider.user([{"type": "input_text", "text": "."}]))
        else:
            raise Unsupported("assistant_suffix_unavailable")
        body[key] = body[key] + tail
        # * A local allowance for uncached text and per-item framing, used only for the next ping's cost estimate.
        tail_tokens = (len(json.dumps(tail, ensure_ascii=False).encode("utf-8")) + 2) // 3 + 8 * len(tail)
        api_key_env = providers.key_env(cfg, provider) if auth == "api_key" else None
        return cls(provider.name, url, headers, body, token, auth, api_key_env, user_agent, cap, tail_tokens)


class Transport:
    def __init__(self, request: Request, cancel: threading.Event, dispatch: Callable[[bool], None], timeout: float):
        self.cfg = {"api_base": request.url, "auth": request.auth, "stream_idle_timeout_ms": timeout * 1000}
        self.user_agent = request.user_agent
        self._cancel = cancel
        self._abort: Callable[[], None] | None = None
        self._lock = threading.Lock()
        self._resp: Any = None
        self._response_started = False
        self.usage: dict[str, Any] = {}
        self.before_dispatch = dispatch

    def _check_cancel(self) -> None:
        if self._cancel.is_set():
            raise providers.StreamInterrupted("keep-alive cancelled")

    def _set_abort(self, abort: Callable[[], None] | None) -> None:
        with self._lock:
            self._abort = abort
            if abort is not None and self._cancel.is_set():
                abort()

    def abort(self) -> None:
        self._cancel.set()
        with self._lock:
            if self._abort is not None:
                self._abort()

    def keepalive_usage(self, usage: dict[str, Any]) -> None:
        self.usage.update(usage)

    def _on_stream(self, _kind: str, event: dict[str, Any]) -> None:
        response = event.get("response")
        usage = response.get("usage") if isinstance(response, dict) else None
        if isinstance(usage, dict):
            self.keepalive_usage(usage)

    def send(self, request: Request) -> dict[str, Any]:
        self._check_cancel()
        provider = providers.get(request.provider)
        if request.provider == providers.ANTHROPIC:
            return provider.send_wire(self, request.token, request.body)
        if request.provider == providers.CHAT:
            out = providers._post(self, request.url, request.headers, request.body,
                                  lambda response: provider.read_stream(response, self, allow_dsml=False))
            if isinstance(out, dict) and "choices" in out and isinstance(out.get("usage"), dict):
                self.keepalive_usage(provider.usage(out["usage"], reported=True))
            return provider.read_reply(out, allow_dsml=False)
        out = providers._post(self, request.url, request.headers, request.body,
                              lambda response: providers.read_stream(response, self._on_stream))
        if isinstance(out, dict):
            self._on_stream("", {"response": out})
        return providers.check_json_reply(out, lambda data: data.get("status") in ("completed", "incomplete"))
