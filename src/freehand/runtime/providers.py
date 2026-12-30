"""Model providers: how the transcript is sent to an API and how the reply is added back to it.

Each provider keeps the transcript in its own API's native format, so what the model edits in transcript.json is what
is sent. The agent loop only uses this interface:

  image_part                  what an image is called in this API's transcript format (fills {image_part} in the prompt)
  user(parts)                 a user message from Responses-style parts (input_text / input_image)
  note(text)                  a harness note or status line; add_note(agent, text) appends one where the API allows
  tool_result(call_id, text)  the result of one tool call
  digest(resp)                (items to append, tool calls, reply text) from a normalized response
  open_calls(items)           call IDs that have no result yet (after an interrupt)
  pair_calls(items, text)     give every call without a result an error result in place (after a crash); returns count
  strip_images / strip_reasoning(items)   recoveries after the API rejects an image or a reasoning item
  send(agent, token, kind)    one model call; returns the normalized response or raises

A normalized response is a dict with "output" (provider-native output), "usage" in the Responses shape
(input_tokens incl. cached, input_tokens_details.cached_tokens / cache_write_tokens, output_tokens), "status"
("completed" or "incomplete"), "incomplete_details" and "model".

Both wire adapters use only the standard library.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import math
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Iterator

if __package__:
    from . import auth as _auth
    from . import chat_dialects, filetools, model_caps, timers
    from . import route_policy as _route_policy
    from .shellenv import ENV_DISABLE_TOOLS
else:
    import auth as _auth
    import chat_dialects
    import filetools
    import model_caps
    import timers
    import route_policy as _route_policy
    from shellenv import ENV_DISABLE_TOOLS


RESPONSES, CHAT = "openai-responses", "openai-chat"
CHATGPT_ENDPOINT_ERROR = "ChatGPT sign-in requires the official OpenAI Responses endpoint."
KIMI_BASE = "https://api.kimi.ai/coding/v1"
KIMI_ENV = "KIMI_CODE_API_KEY"


def official_responses(cfg: dict[str, Any]) -> bool:
    """Only the Responses provider at its own base URL can receive ChatGPT credentials."""
    return ((cfg.get("provider") or RESPONSES) == RESPONSES
            and str(cfg.get("api_base") or Responses.api_base).rstrip("/") == Responses.api_base)


def kimi_coding(cfg: dict[str, Any]) -> bool:
    base = str(cfg.get("api_base") or "").rstrip("/")
    return base.endswith("/coding/v1") and base.lower() in (KIMI_BASE, "https://api.kimi.ai:443/coding/v1")


def kimi_model_problem(model: Any, api_base: str | None = KIMI_BASE) -> str | None:
    """A discovered ID takes precedence over the usual Moonshot-to-Coding spelling hint."""
    if not isinstance(model, str) or not model or model_caps.has_model(CHAT, api_base or KIMI_BASE, model):
        return None
    bare = model.rsplit("/", 1)[-1]
    if re.fullmatch(r"kimi-(k\d.*)", bare, re.I):
        return f"Use {bare[5:]} for Kimi Coding."
    return None


def kimi_problem(cfg: dict[str, Any], token: str | None) -> str | None:
    if cfg.get("provider", CHAT) != CHAT:
        return "Kimi Coding uses Chat Completions."
    if cfg.get("auth") not in (None, "auto", "api_key"):
        return "Kimi Coding requires API-key authentication (auto or api_key)."
    if problem := kimi_model_problem(cfg.get("model"), cfg.get("api_base")):
        return problem
    env = str(cfg.get("api_key_env") or KIMI_ENV)
    if not token or env.upper() == "MOONSHOT_API_KEY":
        if env.upper() == "MOONSHOT_API_KEY":
            env = KIMI_ENV
        return f"Kimi Coding requires a separate key. Run freehand login kimi-coding or set {env}."
    return None


class CliffUnavailable(Exception):
    """The resolved route cannot enforce the checkpoint output budget."""


class InvalidUsage(ValueError):
    """A provider returned unreadable token counts."""


def token_counts(usage: dict[str, Any], *, chat: bool = False) -> tuple[int, int, int, int, int]:
    """Decode all counters before publishing any of them."""
    incoming, outgoing = ("prompt_tokens", "completion_tokens") if chat else ("input_tokens", "output_tokens")
    try:
        details = usage.get(incoming + "_details") or {}
        output = usage.get(outgoing + "_details") or {}
        hit = usage.get("prompt_cache_hit_tokens") if chat else None
        return (int(usage.get(incoming) or 0), int(details.get("cached_tokens") or hit or 0),
                int(details.get("cache_write_tokens") or 0), int(usage.get(outgoing) or 0),
                int(output.get("reasoning_tokens") or 0))
    except (ValueError, TypeError, AttributeError, OverflowError) as exc:
        raise InvalidUsage("invalid model usage counters") from exc


class StreamFailure(Exception):
    """The stream reported a failure (`response.failed` or an `error` event) after the HTTP 200."""

    def __init__(self, code: str | None, body: str, retry_after: float | None = None):
        super().__init__(f"{code or 'error'}: {body[:2000]}")
        self.code = code
        self.body = body
        self.retry_after = retry_after
        if retry_after is None:
            try:
                data = json.loads(body)
                error = data.get("error") or data
                self.retry_after = _retry_after({"Retry-After": float(error["retry_after_ms"]) / 1000})
            except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
                pass


class StreamInterrupted(Exception):
    """The stream ended before its final event; the request did not succeed."""


class StreamStalled(TimeoutError):
    """The connection stayed alive on keep-alives, but no part of the reply came within the idle limit."""


def iter_sse(lines: Any) -> Iterator[tuple[str | None, str]]:
    """(event, data) pairs from a server-sent-events byte stream."""
    event: str | None = None
    data: list[str] = []
    for raw in lines:
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        if not line:
            if data:
                yield event, "\n".join(data)
            event, data = None, []
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        value = value[1:] if value.startswith(" ") else value
        if field == "event":
            event = value
        elif field == "data":
            data.append(value)
    if data:
        yield event, "\n".join(data)


def read_stream(lines: Any, listener: Callable[[str, dict[str, Any]], Any] | None = None) -> dict[str, Any]:
    """Assemble a streamed Responses API call into the response object a non-streamed call returns.
    Output items come from `response.output_item.done` (complete items, including encrypted reasoning); the final
    `response.completed` (or `response.incomplete`) supplies status and usage. Anything else is a failure."""
    items: list[tuple[int, dict[str, Any]]] = []
    for event, data in iter_sse(lines):
        if data.strip() == "[DONE]":
            break
        try:
            d = json.loads(data)
        except json.JSONDecodeError:
            continue
        kind = d.get("type") or event or ""
        if listener:
            listener(kind, d)
        if kind == "response.output_item.done" and isinstance(d.get("item"), dict):
            items.append((int(d.get("output_index", len(items))), d["item"]))
        elif kind in ("response.completed", "response.incomplete"):
            final = dict(d.get("response") or {})
            if items:
                final["output"] = [it for _, it in sorted(items, key=lambda p: p[0])]
            return final
        elif kind == "response.failed":
            err = (d.get("response") or {}).get("error") or {}
            raise StreamFailure(err.get("code"), json.dumps({"error": err}))
        elif kind == "error":
            raise StreamFailure(d.get("code") or (d.get("error") or {}).get("code"), data)
    raise StreamInterrupted("the stream ended before response.completed")


def check_json_reply(data: Any, complete: Callable[[dict[str, Any]], bool]) -> dict[str, Any]:
    """A non-streamed reply that came with HTTP 200. Some services (gateways, compatible APIs) report failures in a
    200 body, or a connection cut short leaves a body that parses but is not a finished response: an "error" body is
    a StreamFailure, anything *complete* does not accept a StreamInterrupted, so the call is retried rather than a
    partial reply kept in the transcript."""
    if not isinstance(data, dict):
        raise StreamInterrupted(f"the API returned {type(data).__name__} instead of a response object")
    if data.get("error"):
        err = data["error"] if isinstance(data["error"], dict) else {"message": str(data["error"])}
        raise StreamFailure(err.get("code") or err.get("type"), json.dumps({"error": err}))
    if not complete(data):
        raise StreamInterrupted("the API returned an unfinished response: " + json.dumps(data)[:500])
    return data


class HTTPStatusError(Exception):
    """An API answered with an error status. call_model turns it into a ModelError and decides on retries."""

    def __init__(self, status: int, body: str, retry_after: float | None = None) -> None:
        super().__init__(f"HTTP {status}")
        self.status, self.body, self.retry_after = status, body, retry_after


def _child_plan_signs(cfg: dict[str, Any]) -> bool:
    """Compute ChatGPT plan sign-in locally (never refreshes tokens) for an active policy check."""
    try:
        from . import agent as _agent
    except ImportError:
        try:
            import agent as _agent
        except ImportError:
            return cfg.get("auth") == "chatgpt"
    try:
        return bool(_agent.plan_signs(cfg))
    except Exception:
        return cfg.get("auth") == "chatgpt"


def child_policy_guard(cfg: Any, url: str | None = None,
                       body: dict[str, Any] | None = None) -> None:
    """Fail closed before credentials, WebSocket or HTTP I/O when child ``deny_providers`` forbids the target.

    Absent or ``[]`` deny env is a complete no-op. Raises non-retryable HTTP 403 with code ``permission_error``.
    """
    if os.environ.get(_route_policy.ENV_SUBAGENT_DENY_PROVIDERS) is None:
        return
    deny = _route_policy.resolve_env_policies(os.environ)["deny_providers"]
    if not deny:
        return
    cfg_map = cfg if isinstance(cfg, dict) else {}
    problem = _route_policy.check_child_provider_policy(
        cfg_map, url, body, plan_signs=_child_plan_signs(cfg_map), deny_set=deny)
    if problem is not None:
        payload = json.dumps({"error": {"message": problem, "type": "permission_error", "code": "permission_error"}})
        exc = HTTPStatusError(403, payload)
        exc.policy_message = problem
        raise exc


def _adapter_retry(agent: Any, exc: Exception) -> bool:
    """Adapter fallbacks are extra sends too, outside the agent's transport retry loops."""
    if __package__:
        from . import errors
    else:
        import errors
    return not (getattr(agent, "_payload_retry", False) or getattr(agent, "cliff", False) or errors.request_size(exc))


def _retry_after(headers: Any) -> float | None:
    raw = headers.get("Retry-After") if headers else None
    if raw is None and headers:
        raw = headers.get("retry-after")
    if raw is None:
        return None
    try:
        seconds = float(raw)
    except (TypeError, ValueError):
        try:
            seconds = parsedate_to_datetime(str(raw)).timestamp() - time.time()
        except (TypeError, ValueError, OverflowError):
            return None
    return max(0.0, seconds) if math.isfinite(seconds) else None


def response_timeout(agent: Any) -> float:
    value = agent.cfg.get("stream_idle_timeout_ms")
    return max(0.001, float(300000 if value is None else value) / 1000)


# A model can be quiet for minutes while the service shows it is alive: Claude thinking with the thinking text omitted
# sends nothing but pings until the block is signed, and a long tool argument is held back until it is whole. So a
# connection with keep-alives gets several times the silent one's limit, enough for any reply, but not forever.
KEEPALIVE_GRACE = 4


def stall_timeout(agent: Any) -> float:
    """Seconds a stream may carry keep-alives without any part of the reply."""
    return response_timeout(agent) * KEEPALIVE_GRACE


def _fit_images(items: list[dict[str, Any]], cfg: dict[str, Any]) -> list[dict[str, Any]]:
    if __package__:
        from . import imagetool
    else:
        import imagetool
    return imagetool.fit_request(items, cfg)


def image_mime(data: bytes) -> str:
    """Supported image MIME sniffed from the leading bytes, or "" when the payload is not one.

    The extension is not evidence: a .png that is an HTML error page, a truncated download or a placeholder will be
    rejected by the API for the whole request, and because the part stays in the transcript every later turn (and every
    crash resume) fails the same way. Sniffing keeps a bad file a tool error the model can see and work around."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return ""


def valid_image_source(source: Any) -> bool:
    """Check the source schema, not the payload: existing API-native images must keep their bytes and URLs."""
    if not isinstance(source, dict):
        return False
    if source.get("type") == "url":
        return isinstance(source.get("url"), str) and bool(source["url"])
    return (source.get("type") == "base64"
            and source.get("media_type") in ("image/png", "image/jpeg", "image/gif", "image/webp")
            and isinstance(source.get("data"), str) and bool(source["data"]))


def _text(parts: Any) -> str:
    if isinstance(parts, str):
        return parts
    return "".join(p.get("text", "") for p in parts or [] if isinstance(p, dict) and p.get("type") in ("text", "output_text"))


IMAGE_REMOVED = "[harness] an attached image was removed because the API rejected it as invalid image data]"


def _tool_call(item: dict[str, Any], call_id: Any, response: dict[str, Any]) -> dict[str, Any]:
    """Even syntactically complete arguments may be followed by a truncated operation."""
    call = {"name": item.get("name"), "call_id": call_id, "arguments": item.get("arguments") or "{}"}
    if response.get("status") == "incomplete":
        call["invalid"] = "the response was cut off before this call was complete; it was not run"
    return call


def _chat_reasoning_items(message: dict[str, Any]) -> int:
    # * A gateway can expose the same reasoning as blocks, text and signed tool calls.
    details = message.get("reasoning_details")
    if isinstance(details, list):
        count = sum(1 for item in details if isinstance(item, dict) and item)
        if count:
            return count
    if any(isinstance(message.get(key), str) and message[key] for key in ("reasoning_content", "reasoning")):
        return 1
    calls = message.get("tool_calls")
    if not isinstance(calls, list):
        return 0
    count = 0
    for call in calls:
        extra = call.get("extra_content") if isinstance(call, dict) else None
        google = extra.get("google") if isinstance(extra, dict) else None
        signature = google.get("thought_signature") if isinstance(google, dict) else None
        if isinstance(signature, str) and signature:
            count += 1
    return count


def reasoning_items(items: Any, *, messages: bool = False) -> int:
    """Count wire input or normalized output without retaining any reasoning content."""
    if isinstance(items, dict) and not messages:
        return _chat_reasoning_items(items)
    if not isinstance(items, list):
        return 0
    if messages:
        return sum(_chat_reasoning_items(m) for m in items if isinstance(m, dict) and m.get("role") == "assistant")
    return sum(1 for item in items if isinstance(item, dict) and item.get("type") == "reasoning")


def _checked_reply(reply: dict[str, Any]) -> dict[str, Any]:
    """Reject non-Unicode file bodies before the response is recorded in a trace or replayed as history."""
    output = reply.get("output")
    if isinstance(output, dict):
        calls = (c.get("function") or {} for c in output.get("tool_calls") or [])
    else:
        calls = (item for item in output or [] if item.get("type") == "function_call")
    for call in calls:
        if call.get("name") not in filetools.ALL_NAMES:
            continue
        try:
            parsed = json.loads(call.get("arguments") or "{}")
            json.dumps(parsed, ensure_ascii=False).encode("utf-8")
        except UnicodeError:
            raise HTTPStatusError(400, "Invalid Unicode in file tool arguments.") from None
        except (TypeError, ValueError, RecursionError):
            # * The agent reports malformed tool JSON with the original call ID.
            continue
    return reply


class Responses:
    """OpenAI Responses API (also the ChatGPT sign-in route). The transcript is the `input` item list."""

    name = RESPONSES
    api_base = "https://api.openai.com/v1"
    api_key_env = "OPENAI_API_KEY"
    image_part = "an input_image part"

    def user(self, parts: list[dict[str, Any]]) -> dict[str, Any]:
        return {"type": "message", "role": "user", "content": parts}

    def note(self, text: str) -> dict[str, Any]:
        return {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": text}]}

    def add_note(self, agent: Any, text: str) -> None:
        agent.items.append(self.note(text))

    def pair_calls(self, items: list[dict[str, Any]], text: str) -> int:
        """Each output goes after the run of calls and outputs its call belongs to."""
        have = {it.get("call_id") for it in items if it.get("type") == "function_call_output"}
        out: list[dict[str, Any]] = []
        pending: list[Any] = []
        added = 0
        for it in items + [{}]:
            if pending and it.get("type") not in ("function_call", "function_call_output"):
                out += [{"type": "function_call_output", "call_id": c, "output": text} for c in pending]
                added += len(pending)
                pending = []
            if it:
                out.append(it)
            if it.get("type") == "function_call" and it.get("call_id") not in have:
                pending.append(it.get("call_id"))
        items[:] = out
        return added

    def tool_result(self, call_id: str, output: str) -> dict[str, Any]:
        return {"type": "function_call_output", "call_id": call_id, "output": output}

    def digest(self, resp: dict[str, Any], keep_reasoning: bool = True) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
        kept: list[dict[str, Any]] = []
        text = ""
        for it in resp.get("output") or []:
            t = it.get("type")
            if t == "reasoning":
                if keep_reasoning and it.get("encrypted_content"):
                    kept.append({k: it[k] for k in ("type", "id", "summary", "encrypted_content", "content") if k in it})
            elif t == "message" and it.get("role") in ("user", "developer"):
                # * Steering can include a separate arrival note. Neither item is assistant reply text.
                kept.append(it)
            elif t == "message":
                kept.append({"type": "message", "role": it.get("role", "assistant"), "id": it.get("id"),
                             "content": it.get("content", [])})
                text += _text(it.get("content"))
            elif t == "function_call":
                kept.append({k: it[k] for k in ("type", "id", "call_id", "name", "arguments") if k in it})
            else:
                kept.append(it)
        calls = [_tool_call(it, it.get("call_id"), resp) for it in kept if it.get("type") == "function_call"]
        return kept, calls, text

    def open_calls(self, items: list[dict[str, Any]]) -> list[str]:
        answered = {i.get("call_id") for i in items if i.get("type") == "function_call_output"}
        return [i.get("call_id") for i in items if i.get("type") == "function_call" and i.get("call_id") not in answered]

    def strip_images(self, items: list[dict[str, Any]]) -> int:
        removed = 0
        for it in items:
            content = it.get("content")
            if not isinstance(content, list):
                continue
            kept: list[dict[str, Any]] = []
            for part in content:
                if isinstance(part, dict) and part.get("type") == "input_image":
                    removed += 1
                    kept.append({"type": "input_text", "text": IMAGE_REMOVED})
                else:
                    kept.append(part)
            it["content"] = kept
        return removed

    def strip_reasoning(self, items: list[dict[str, Any]]) -> int:
        kept = [it for it in items if it.get("type") != "reasoning"]
        removed = len(items) - len(kept)
        items[:] = kept
        return removed

    # Output items go back without their IDs: with store=false nothing refers to them, and an
    # upstream that pools connections rejects an ID minted on another connection
    # ("input item ID does not belong to this connection", 2 of 6 replays of one request, 0 of 6 without IDs).
    UNSENT_ID = ("message", "reasoning", "function_call")

    @staticmethod
    def sendable(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """What of the transcript can go out. With store=false a reasoning item verifies only by its encrypted content,
        so one without it (cut off, or written by hand) would fail every later request; it stays in the transcript."""
        return [it for it in items if not (isinstance(it, dict) and it.get("type") == "reasoning"
                                           and not it.get("encrypted_content"))]

    def body(self, agent: Any, plan: bool) -> dict[str, Any]:
        cliff = getattr(agent, "cliff", False)
        if plan and cliff:
            raise CliffUnavailable("ChatGPT sign-in does not support max_output_tokens")
        cfg = agent.cfg
        items = [{k: v for k, v in it.items() if k != "id"} if it.get("type") in self.UNSENT_ID and "id" in it else it
                 for it in self.sendable(agent.items)]
        effort = cfg.get("reasoning_effort") or "medium"
        tools = []
        for spec in agent.tools:
            if spec.get("name") in ("subagent", "subagent_jobs", "bash_jobs", *filetools.ALL_NAMES,
                                    "checkpoint", "todo", "session_history", "timer", "bash", "powershell", "cmd"):
                # * Strict mode would require every property and drop the optional ones.
                tools.append({**spec, "strict": False})
            else:
                tools.append(spec)
        body: dict[str, Any] = {
            "model": cfg["model"],
            "instructions": agent.prompt, "input": _fit_images(items, cfg), "tools": tools,
            "parallel_tool_calls": bool(cfg.get("parallel_tool_calls", True)),
            "reasoning": {"effort": effort},
            "store": False, "include": ["reasoning.encrypted_content"],
            "stream": bool(cfg.get("stream", True)) or plan,       # a ChatGPT sign-in requires streaming
        }
        if getattr(agent, "title_only", False):
            body.pop("parallel_tool_calls")
        if cfg.get("service_tier") is not None:
            body["service_tier"] = cfg["service_tier"]
        if cfg.get("reasoning_summary"):
            body["reasoning"]["summary"] = cfg["reasoning_summary"]
        if cfg.get("prompt_cache_key", True):
            body["prompt_cache_key"] = agent.meta["session_id"]
        if cliff:
            body.update(tool_choice={"type": "function", "name": "checkpoint"}, parallel_tool_calls=False)
        if cfg.get("max_output_tokens") and not plan:
            body["max_output_tokens"] = int(cfg["max_output_tokens"])
        return body

    def send(self, agent: Any, token: str | None, kind: str) -> dict[str, Any]:
        cfg = agent.cfg
        child_policy_guard(cfg, str(cfg.get("api_base") or self.api_base).rstrip("/") + "/responses")
        if kind == "chatgpt" and not official_responses(cfg):
            raise HTTPStatusError(400, CHATGPT_ENDPOINT_ERROR)
        body = self.body(agent, kind == "chatgpt")
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if cfg.get("prompt_cache_key", True):
            # Session affinity. Without this header the ChatGPT sign-in route sent each call to a different cache:
            # 0 of 4 calls hit it on a 8K-token prefix; with it, 98% of the prefix was cached (2026-10-11).
            headers["session_id"] = str(uuid.UUID(agent.meta["session_id"]))
        url = str(cfg["api_base"]).rstrip("/") + "/responses"
        agent.sending(body, "input")
        capture = getattr(agent, "capture_keepalive", None)
        if capture is not None:
            capture(body, url, headers)
        if self.steerable(agent):
            ws = _wsclient()
            try:
                return _checked_reply(self.send_ws(agent, url, headers, body))
            except ws.HandshakeError as exc:
                if exc.status in (401, 429) or exc.status >= 500 or not _adapter_retry(agent, exc):
                    raise HTTPStatusError(exc.status, exc.body, _retry_after(exc.headers)) from None
                agent.fallback_http(f"WebSocket mode refused (HTTP {exc.status}).", error=exc)
            except (ws.Closed, OSError, TimeoutError) as exc:
                agent._check_cancel()
                if not _adapter_retry(agent, exc):
                    raise StreamInterrupted("the WebSocket connection failed") from exc
                # Corporate proxies or firewalls often block WebSocket upgrades or direct TCP; fall back to HTTP SSE.
                agent.fallback_http(f"WebSocket connection failed ({exc}).", error=exc)
        agent._last_transport = "http"
        agent._response_started = False
        out = _post(agent, url, headers, body, lambda resp: read_stream(resp, agent._on_stream))
        # read_stream returns only a completed or incomplete response; a service that ignored "stream" (or a JSON
        # route) answers with one object, which must be one too.
        return _checked_reply(check_json_reply(out, lambda d: d.get("status") in ("completed", "incomplete")
                                               and isinstance(d.get("output", []), list)))


    def steerable(self, agent: Any) -> bool:
        """Whether this call goes over the WebSocket mode, where a message typed while the model works steers the
        running response (`response.steer`) instead of waiting for the next call. Only for an interface someone types
        into, and by default only where it exists: the GPT-6 family at OpenAI itself. `mid_turn_steering`: "auto",
        true or false."""
        cfg = agent.cfg
        setting = cfg.get("mid_turn_steering", "auto")
        if setting in (False, "off") or not getattr(agent, "steerable", False) or getattr(agent, "_ws_off", False):
            return False
        if setting in (True, "on"):
            return True
        host = urllib.parse.urlparse(str(cfg.get("api_base") or "")).hostname
        slug = str(cfg.get("model") or "").split("/")[-1].lower()
        return host == "api.openai.com" and bool(re.match(r"gpt-(?:[6-9]|\d{2,})(?:[.\-]|$)", slug))

    def send_ws(self, agent: Any, url: str, headers: dict[str, str], body: dict[str, Any]) -> dict[str, Any]:
        """One model call over a WebSocket, steerable while it runs. A message the person sends meanwhile goes out as
        `response.steer`; once accepted, the service ends the response at its current item and continues in a new
        one that has the message. The responses of such a chain come back as one: their output items in order, with
        each steered message as a user message where it went in (`_steered` lists them, so the agent takes them out
        of its inbox), and the last one's status and usage (the earlier ones are counted here). A response that ends
        in a tool call is not continued by the service: what was steered at it stays in the inbox for the next call."""
        ws_mod = _wsclient()
        with _SocketTracker(agent) as tracker:
            agent._last_transport = "websocket"
            ws = ws_mod.WebSocket("ws" + url[len("http"):] if url.startswith("http") else url, headers,
                                  timeout=response_timeout(agent), on_socket=tracker.track)
            agent._response_started = True
            request = {k: v for k, v in body.items() if k not in ("stream", "background")}
            request["type"] = "response.create"
            lock = threading.Lock()
            state: dict[str, Any] = {"current": None, "pending": None, "accepted": False, "early": None, "open": True}
            consumed: list[tuple[str, Any]] = []
            confirmed_user_steer = False

            def send_steer(text: str, meta: dict[str, Any], receipt: timers.MessageReceipt) -> bool:
                # * A live continuation can be the last response. Include updates in the steer itself, but
                # * commit their digests only if the service actually starts the continuation.
                previous = next((preview.state for _, preview in reversed(consumed)
                                 if preview.state is not None), None)
                try:
                    preview = agent.preview_steer(text, meta, previous)
                    if preview is None:
                        state["open"] = False
                        return False
                    segments = [text, *(note for _, note in preview.notices)]
                    user_steer = not meta.get("context_only")
                    if user_steer:
                        segments.append(agent._arrival(receipt, agent.timers.wall(), steering=True,
                                                       suppress_resume=confirmed_user_steer))
                    wire = "\n\n".join(segments)
                    ws.send_json({"type": "response.steer", "previous_response_id": state["current"], "input": wire})
                except Exception:
                    # * An uncertain send cannot authorize a second steer ahead of the first one.
                    state["open"] = False
                    return False
                state["pending"] = text, preview, user_steer
                return True

            def steer(text: str, *, meta: dict[str, Any] | None = None) -> bool:
                with lock:
                    if not state["open"]:
                        return False
                    # * An ACK alone is not delivery. Only response.created advances the context snapshot.
                    receipt = agent.steer_receipt(len(consumed), text, meta or {})
                    if state["early"] or state["pending"] or receipt is None:
                        state["open"] = False
                        return False
                    if state["current"] is None:
                        state["early"] = text, meta or {}, receipt
                        return True
                    return send_steer(text, meta or {}, receipt)

            output: list[dict[str, Any]] = []
            items: list[tuple[int, dict[str, Any]]] = []
            last: dict[str, Any] | None = None
            usage_error: InvalidUsage | None = None
            streaming = True                                  # a response of the chain is under way
            agent._resp = ws
            watch = _StallWatch(tracker, stall_timeout(agent))     # recv_json answers pings without returning
            try:
                agent._steer = steer                          # before the request: a message typed at once is not lost
                ws.send_json(request)
                watch.start()
                while True:
                    try:
                        d = ws.recv_json()
                    except (ws_mod.Closed, OSError) as exc:
                        if watch.fired:       # like a silent socket: a retry here, not the fallback to HTTP
                            raise StreamInterrupted(f"the WebSocket stalled: {watch.error()}") from None
                        raise StreamInterrupted(f"the WebSocket closed before the response finished ({exc})") from None
                    watch.data()
                    if not isinstance(d, dict):
                        continue
                    kind = str(d.get("type") or "")
                    ended = False
                    if kind == "response.steer.accepted":
                        with lock:
                            if state["pending"]:
                                state["accepted"] = True
                    elif kind == "response.steer.failed":
                        with lock:
                            state.update(pending=None, accepted=False, open=False)
                    else:
                        if kind == "response.created":
                            with lock:
                                if state["accepted"]:
                                    text, preview, user_steer = state["pending"]
                                    # * Replay consumes the agent's resume flag only after the chain ends.
                                    if user_steer:
                                        confirmed_user_steer = True
                                    # * Time spent generating the continuation is not inbox delay.
                                    preview.accepted_at = agent.timers.wall()
                                    # * Later arrivals can precede publication of the whole response chain.
                                    agent.meta["last_activity_at"] = preview.accepted_at
                                    output.append(self.user([{"type": "input_text", "text": text}]))
                                    consumed.append((text, preview))
                                    state.update(pending=None, accepted=False)
                                state["current"] = (d.get("response") or {}).get("id")
                                early, state["early"] = state["early"], None
                                if early:
                                    send_steer(*early)
                            items, streaming = [], True
                        agent._on_stream(kind, d)
                        if kind == "response.output_item.done" and isinstance(d.get("item"), dict):
                            items.append((int(d.get("output_index", len(items))), d["item"]))
                        elif kind in ("response.completed", "response.incomplete"):
                            final = dict(d.get("response") or {})
                            if items:
                                final["output"] = [it for _, it in sorted(items, key=lambda p: p[0])]
                            output.extend(final.get("output") or [])
                            if last is not None:
                                try:
                                    agent.account(last)
                                except InvalidUsage as exc:
                                    # * Return the completed continuation for accounting and durable steer delivery.
                                    usage_error = InvalidUsage(str(exc))
                                # * The continuation uses its predecessor's ID. Keep its own count because
                                # * the final result exposes the concatenated output of the entire chain.
                                agent._continuation_reasoning = reasoning_items(final.get("output"))
                            last, streaming = final, False
                            ended = True
                        elif kind == "response.failed":
                            err = (d.get("response") or {}).get("error") or {}
                            raise StreamFailure(err.get("code"), json.dumps({"error": err}))
                        elif kind == "error":
                            raise StreamFailure(d.get("code") or (d.get("error") or {}).get("code"), json.dumps(d))
                    if not streaming and (ended or kind.startswith("response.steer.")):
                        with lock:
                            calls = any(it.get("type") == "function_call" for it in last.get("output") or [])
                            if usage_error or calls or not state["pending"]:
                                state["current"], state["open"] = None, False   # what is left waits in the inbox
                                break
                            # else a steer is still to be answered, or its continuation is still to come
            finally:
                watch.stop()
                with lock:
                    state["open"] = False
                agent._steer = None
                agent._resp = None
                ws.close()
        result = dict(last or {})
        result["output"] = output
        result["_steered"] = [text for text, _ in consumed]
        result["_steer_context"] = [preview for _, preview in consumed]
        if usage_error:
            result["_usage_error"] = usage_error
        return result


def _wsclient() -> Any:
    try:
        from . import wsclient
    except ImportError:                  # the runtime run as a script: its own directory holds the siblings
        import wsclient  # type: ignore[no-redef]
    return wsclient


def _abort_socket(sock: Any) -> None:
    """Wake a thread blocked in connect/handshake/recv without waiting for a socket timeout."""
    if sock is None:
        return
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass  # * An unconnected or already detached socket still needs an idempotent close.
    else:
        if os.name != "nt":
            return
    try:
        if os.name == "nt":
            import _socket

            # * Winsock can keep waiting in select after shutdown. Bypass makefile's deferred close
            # * while leaving ownership of the handle with the socket object.
            if isinstance(sock, _socket.socket):
                _socket.socket.close(sock)
                return
        sock.close()
    except OSError:
        pass  # * Cancellation and the stall watchdog can both close the same connection.


class _SocketTracker:
    """Tracks live sockets of one in-flight call so cancel() cuts it even before response headers arrive."""

    def __init__(self, agent: Any) -> None:
        self.agent = agent
        self._lock = threading.Lock()
        self._socks: list[Any] = []
        self._aborted = False

    def track(self, sock: Any) -> Any:
        if sock is None:
            return sock
        with self._lock:
            if self._aborted or (hasattr(self.agent, "_cancel") and self.agent._cancel.is_set()):
                _abort_socket(sock)
                raise OSError("cancelled")
            self._socks.append(sock)
        return sock

    def abort(self) -> None:
        with self._lock:
            self._aborted = True
            live = list(self._socks)
        for sock in live:
            _abort_socket(sock)

    def __enter__(self) -> _SocketTracker:
        setter = getattr(self.agent, "_set_abort", None)
        if setter is not None:
            setter(self.abort)
        return self

    def __exit__(self, *_: Any) -> None:
        setter = getattr(self.agent, "_set_abort", None)
        if setter is not None:
            setter(None)


_KEEPALIVE_DATA = re.compile(rb'data:\s*\{\s*"type"\s*:\s*"(?:ping|keepalive)"')


class _StallWatch:
    """The idle limit of a stream, counted in reply data rather than in bytes.

    The socket timeout is reset by anything that arrives, and a service (or a proxy in front of it) that has stopped
    producing a reply can go on sending keep-alives for hours: SSE comments, ping events, WebSocket pings. The call
    then neither fails nor is retried, and the session waits until the person stops it. data() is called for what
    belongs to the reply; once none has come for *limit* seconds (stall_timeout) the call's sockets are cut, and
    what the blocked read then reports becomes the timeout a silent connection would have raised."""

    def __init__(self, tracker: _SocketTracker, limit: float) -> None:
        self._tracker, self._limit = tracker, limit
        self._seen = time.monotonic()
        self._lock = threading.Lock()
        self._done = threading.Event()
        self.fired = False

    def data(self) -> None:
        self._seen = time.monotonic()

    def lines(self, lines: Any) -> Iterator[bytes]:
        """The lines of an SSE body, counting as data the `data:` lines of everything but a ping or keepalive event."""
        for raw in lines:
            if raw.startswith(b"data:") and not _KEEPALIVE_DATA.match(raw):
                self.data()
            yield raw
        self.ended()

    def ended(self) -> None:
        """The stream ended without an error: a socket cut here can read as a clean end of the body."""
        if self.fired:
            raise self.error()

    def error(self) -> StreamStalled:
        return StreamStalled(f"only keep-alives and no reply data for {self._limit:g} s")

    def _run(self) -> None:
        while True:
            left = self._seen + self._limit - time.monotonic()
            if left > 0:
                if self._done.wait(left):
                    return
                continue
            with self._lock:                     # not after the call is over: its sockets are no longer ours to cut
                if self._done.is_set():
                    return
                self.fired = True
            self._tracker.abort()
            return

    def start(self) -> _StallWatch:
        self.data()
        threading.Thread(target=self._run, name="stream-stall-watch", daemon=True).start()
        return self

    def stop(self) -> None:
        with self._lock:
            self._done.set()

    def __enter__(self) -> _StallWatch:
        return self.start()

    def __exit__(self, _kind: Any, exc: Any, _tb: Any) -> None:
        self.stop()
        # A failure the service reported is kept; anything else after the cut is the cut itself.
        if self.fired and isinstance(exc, Exception) and not isinstance(exc, (StreamFailure, HTTPStatusError)):
            raise self.error() from None


def _abortable_opener(tracker: _SocketTracker) -> urllib.request.OpenerDirector:
    def wrap_create(orig: Any) -> Any:
        def create(*args: Any, **kwargs: Any) -> Any:
            return tracker.track(orig(*args, **kwargs))
        return create

    class _HTTPConn(http.client.HTTPConnection):
        def connect(self) -> None:
            self._create_connection = wrap_create(self._create_connection)
            super().connect()

    class _HTTPSConn(http.client.HTTPSConnection):
        def connect(self) -> None:
            self._create_connection = wrap_create(self._create_connection)
            super().connect()
            tracker.track(self.sock)

    guard = getattr(tracker.agent, "before_dispatch", None)
    if guard is not None:
        # * Connect can block before the first write. Recheck ownership after it returns.
        def guarded_send(conn: Any, data: Any) -> None:
            if conn.sock is None:
                conn.connect()
            guard(not isinstance(data, bytes) or not data.startswith(b"CONNECT "))
            http.client.HTTPConnection.send(conn, data)

        _HTTPConn.send = _HTTPSConn.send = guarded_send

    class _HTTPHandler(urllib.request.HTTPHandler):
        def http_open(self, req: urllib.request.Request) -> Any:
            return self.do_open(_HTTPConn, req)

    class _HTTPSHandler(urllib.request.HTTPSHandler):
        def https_open(self, req: urllib.request.Request) -> Any:
            # Only the context: Python 3.12 dropped HTTPSHandler._check_hostname and HTTPSConnection's
            # check_hostname argument (the context carries it), and passing either fails every HTTPS call there.
            return self.do_open(_HTTPSConn, req, context=self._context)

    if guard is not None or getattr(tracker.agent, "cache_probe", False):
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
                return None

        return urllib.request.build_opener(_HTTPHandler(), _HTTPSHandler(), NoRedirect())
    return urllib.request.build_opener(_HTTPHandler(), _HTTPSHandler())


def _post(agent: Any, url: str, headers: dict[str, str], body: dict[str, Any], read_stream: Any) -> dict[str, Any]:
    """POST a JSON body; read a stream when one was asked for (the ChatGPT route sends no Content-Type), else JSON."""
    child_policy_guard(getattr(agent, "cfg", None), url, body)
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), method="POST")
    # * A service redirect cannot authorize another endpoint to receive the original credential.
    for name, value in headers.items():
        req.add_unredirected_header(name, value)
    if not req.has_header("User-agent"):
        req.add_header("User-Agent", agent.user_agent)
    try:
        with _SocketTracker(agent) as tracker:
            opener = _abortable_opener(tracker)
            if getattr(agent, "cache_probe", False):
                agent.probe_sending()
            with opener.open(req, timeout=response_timeout(agent)) as resp:
                agent._response_started = True
                agent._resp = resp
                try:
                    # * A JSON error may be decoded after this response has already closed.
                    agent._response_retry_after = _retry_after(resp.headers)
                    ctype = resp.headers.get("Content-Type") or ""
                    if "event-stream" in ctype or (body.get("stream") and "json" not in ctype):
                        with _StallWatch(tracker, stall_timeout(agent)) as watch:
                            return read_stream(watch.lines(resp))
                    raw = resp.read()
                    # * Socket shutdown can look like clean EOF when the response has no declared length.
                    cancel = getattr(agent, "_cancel", None)
                    cancelled = cancel is not None and cancel.is_set()
                    try:
                        return json.loads(raw.decode("utf-8"))
                    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                        if cancelled:
                            raise OSError("cancelled") from exc
                        raise
                finally:
                    agent._resp = None
    except urllib.error.HTTPError as exc:
        try:
            detail = exc.read().decode("utf-8", "replace")
        except (OSError, http.client.HTTPException):
            if exc.code != 413:
                raise
            # * A truncated diagnostic must not turn a known 413 into a retryable connection failure.
            detail = ""
        raise HTTPStatusError(exc.code, detail, _retry_after(exc.headers)) from None


# ----------------------------------------------------------------------------------------------------------------- #
_INTERLEAVED_HOSTS = ("deepseek.com", "moonshot.ai", "moonshot.cn", "kimi.ai", "kimi.com", "bigmodel.cn", "z.ai",
                      "minimax.io", "minimax.cn", "minimaxi.com", "aliyuncs.com", "qwencloud.com")
_INTERLEAVED_RE = re.compile(
    r"^(?:deepseek-(?:reasoner|r\d|v3\.2|v[4-9]|flash)|kimi-k\d|glm-(?:4\.[5-9]|[5-9])|"
    r"minimax-m[2-9]|qwen[3-9]|qwq)", re.I)
_MISTRAL_MODELS = ("mistral", "codestral", "devstral", "ministral", "pixtral")


def _chat_target(api_base: Any, model: Any) -> tuple[str, str, str]:
    host = (urllib.parse.urlparse(str(api_base or "")).hostname or "").lower()
    raw = str(model or "").lower()
    slug = raw.rsplit("/", 1)[-1].split("@", 1)[0]
    return host, raw, slug


def _is_deepseek_model(*models: Any) -> bool:
    """Match the model family or an exact provider segment, independent of gateway routing."""
    for model in models:
        raw = str(model or "").strip().lower().split("@", 1)[0]
        parts = raw.split("/")
        slug = parts[-1].split(":", 1)[0]
        if slug and (slug in ("deepseek", "gw-deepseek") or slug.startswith(("deepseek-", "gw-deepseek-"))
                     or "deepseek" in parts[:-1]):
            return True
    return False


def _chat_sends_reasoning(setting: Any, host: str, slug: str, items: list[dict[str, Any]]) -> tuple[bool, bool]:
    """(send_reasoning, fill_empty_on_tool_calls). DeepSeek, Moonshot/Kimi, Z.ai/GLM, MiniMax and Qwen expect earlier
    `reasoning_content` back during tool-call turns (DeepSeek and Kimi reject a missing field with HTTP 400); OpenRouter
    verifies `reasoning_details`. Generic compatible servers often reject unknown fields on assistant messages."""
    interleaved = (any(host.endswith(h) for h in _INTERLEAVED_HOSTS)
                   or bool(_INTERLEAVED_RE.match(slug))
                   or any(isinstance(i, dict) and i.get("reasoning_details") for i in items))
    fill_empty = (any(host.endswith(h) for h in ("deepseek.com", "moonshot.ai", "moonshot.cn", "kimi.ai", "kimi.com",
                                                 "bigmodel.cn", "z.ai"))
                  or bool(re.match(r"^(?:deepseek-(?:reasoner|r\d|v[4-9])|kimi-k\d|glm-)", slug)))
    if setting in (True, "on", "true", "always"):
        return True, fill_empty
    if setting in (False, "off", "false", "never"):
        return False, False
    return interleaved or "openrouter.ai" in host, fill_empty


def _prepare_chat_reasoning(msg: dict[str, Any], send: bool, fill: bool, coding: bool) -> None:
    """Apply reasoning policy to an outgoing assistant copy, including a keep-alive suffix."""
    if not send:
        for key in ("reasoning_content", "reasoning", "reasoning_details"):
            msg.pop(key, None)
        return
    details = msg.get("reasoning_details")
    if coding and isinstance(details, list):
        # * Kimi rejects the streaming index. OpenRouter needs the original details after a route switch back.
        msg["reasoning_details"] = [
            {key: value for key, value in item.items() if key != "index"} if isinstance(item, dict) else item
            for item in details
        ]
    if fill and msg.get("tool_calls") and "reasoning_content" not in msg:
        msg["reasoning_content"] = str(msg.get("reasoning") or "")


def _chat_effort(effort: Any, host: str, slug: str) -> dict[str, Any]:
    """Callers constructing wire fields treat unmapped and omitted efforts alike."""
    return chat_effort_mapping(effort, host, slug) or {}


def chat_effort_mapping(effort: Any, host: str, slug: str, *, api_base: str | None = None,
                        capabilities: dict[str, Any] | None = None, provider: str | None = None,
                        model: str | None = None) -> dict[str, Any] | None:
    """Return None for an unmapped service and an empty dict for an intentional omission."""
    if capabilities is None and api_base and model:
        capabilities = model_caps.lookup(provider or CHAT, api_base, model)
    return chat_dialects.effort_mapping(effort, host, slug, api_base=api_base, capabilities=capabilities)


def _mistral_id(raw: Any, mapping: dict[str, str]) -> str:
    s = str(raw or "")
    if s in mapping:
        return mapping[s]
    clean = "".join(ch for ch in s if ch.isalnum())
    digest = hashlib.sha256(s.encode("utf-8")).hexdigest()
    cand = (clean[:9] if len(clean) >= 9 else (clean + digest)[:9]) or "call00001"
    used = set(mapping.values())
    while cand in used:
        cand = hashlib.sha256((cand + "x").encode("utf-8")).hexdigest()[:9]
    mapping[s] = cand
    return cand


def _merge_stream_list(acc: list[dict[str, Any]], incoming: Any) -> None:
    """Accumulate streamed indexed dicts (such as OpenRouter `reasoning_details`)."""
    if not isinstance(incoming, list):
        return
    for item in incoming:
        if not isinstance(item, dict):
            continue
        idx = item.get("index")
        if isinstance(idx, int) and 0 <= idx < len(acc) and acc[idx].get("type") == item.get("type"):
            cur = acc[idx]
            for k, v in item.items():
                if k in ("text", "summary", "data", "signature") and isinstance(v, str):
                    cur[k] = str(cur.get(k) or "") + v
                elif v is not None:
                    cur[k] = v
        else:
            acc.append(dict(item))


def _chat_mark_anthropic_cache(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """OpenRouter forwards Anthropic `cache_control` breakpoints on `anthropic/*` models."""
    out = [dict(m) for m in messages]
    targets = [0] + ([len(out) - 1] if len(out) > 1 else [])
    for idx in targets:
        c = out[idx].get("content")
        if isinstance(c, str) and c:
            out[idx] = {**out[idx], "content": [{"type": "text", "text": c, "cache_control": {"type": "ephemeral"}}]}
        elif isinstance(c, list) and c and isinstance(c[-1], dict) and "cache_control" not in c[-1]:
            blocks = list(c)
            blocks[-1] = {**blocks[-1], "cache_control": {"type": "ephemeral"}}
            out[idx] = {**out[idx], "content": blocks}
    return out


# OpenRouter creates the app ranking from HTTP-Referer; the title and category only name it.
_OPENROUTER_APP_HEADERS = {
    "HTTP-Referer": "https://github.com/microsoft/FreeHand",
    "X-OpenRouter-Title": "Freehand",
    "X-OpenRouter-Categories": "cli-agent",
}


def usd_amount(value: Any) -> float | None:
    """Return a finite, non-negative USD amount or None if invalid."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        cost = float(value)
    except OverflowError:
        return None
    if not math.isfinite(cost) or cost < 0:
        return None
    return cost


def reported_cost(usage: dict[str, Any]) -> float | None:
    """Prefer a valid USD amount, including zero, over the generic cost field."""
    amount = usd_amount(usage.get("cost_usd"))
    return amount if amount is not None else usd_amount(usage.get("cost"))


def _chat_diag(err: Any) -> str:
    """The string error_detail shows: message, then detail, then error_description, or the string itself."""
    if isinstance(err, str):
        return err.strip()
    if not isinstance(err, dict):
        return ""
    for key in ("message", "detail", "error_description"):
        value = err.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _chat_choice_failure(choice: Any) -> dict[str, Any] | None:
    # * "error" finish or a choice error fails the turn. Code, type and retry_after_ms stay.
    if not isinstance(choice, dict):
        return None
    raw, finish = choice.get("error"), choice.get("finish_reason")
    if finish != "error" and not raw:
        return None
    err = dict(raw) if isinstance(raw, dict) else ({"message": str(raw)} if raw else {})
    code = err.get("code") if err.get("code") not in (None, "") else err.get("type")
    err["code"] = (code.strip() if isinstance(code, str) else code) or "error"
    native = choice.get("native_finish_reason")
    native = native.strip() if isinstance(native, str) else ""
    note = ", ".join(part for part in ("finish_reason: error" if finish == "error" else "",
                                       f"native_finish_reason: {native}" if native else "") if part)
    text = _chat_diag(err)
    # * Put the note on message so a detail/error_description is not hidden from error_detail.
    if note:
        err["message"] = f"{text} ({note})" if text else note
    elif not text:
        err["message"] = "error"
    return err


def _chat_json_finished(data: dict[str, Any]) -> bool:
    choice = ((data.get("choices") or [{}])[0] or {})
    return bool(data.get("choices")) and bool(_chat_choice_failure(choice) or (
        isinstance(choice.get("message"), dict) and choice.get("finish_reason") is not None))


def _raise_chat_top(err: Any, choices: Any) -> None:
    # * Code, type and retry_after_ms stay on this error. Choice text is appended, not merged in.
    body = dict(err) if isinstance(err, dict) else {"message": str(err)}
    choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
    notes: list[str] = []
    if choice.get("finish_reason") == "error" or choice.get("error"):
        choice_text = _chat_diag(choice.get("error"))
        if choice_text:
            notes.append(choice_text)
        raw = choice.get("native_finish_reason")
        if isinstance(raw, str) and raw.strip():
            notes.append("native_finish_reason: " + raw.strip())
    if notes:
        text = _chat_diag(body)
        extra = ", ".join(notes)
        body["message"] = f"{text} ({extra})" if text else extra
    raise StreamFailure(body.get("code") or body.get("type"), json.dumps({"error": body}))


# * A broken wrapper is hidden, but only an exact opening tag can introduce executable calls.
_DSML_MARKER = re.compile(r"</?｜DSML(?:｜|(?=[\s>]))|｜DSML｜")
_DSML_START = "<｜DSML｜ calls>"
_DSML_END = "</｜DSML｜ calls>"
_DSML_WRAPPERS = (_DSML_START, _DSML_START[1:])
_DSML_PARTIAL = sorted(
    {p[:i] for p in (*_DSML_WRAPPERS, _DSML_END) for i in range(1, len(p))}, key=len, reverse=True)
_DSML_PARAMETER_SHAPE = '<｜DSML｜ parameter name="" string="">'
_DSML_CALLS_TAGS = ('<｜DSML｜ invoke name="">', _DSML_END)
_DSML_INVOKE_TAGS = (_DSML_PARAMETER_SHAPE, "</｜DSML｜ invoke>")
_DSML_INVOKE = re.compile(r'<｜DSML｜ invoke name="([^"<>\s]+)">\s*')
_DSML_PARAMETER = re.compile(r'<｜DSML｜ parameter name="([^"<>\s]+)" string="(true|false)">')
_DSML_PARAMETER_CLOSE = "</｜DSML｜ parameter>"
_DSML_PARAMETER_END = re.compile(re.escape(_DSML_PARAMETER_CLOSE) + r"\s*")
_DSML_INVOKE_END = re.compile(r"</｜DSML｜ invoke>\s*")
# * Any quote marker also covers fenced examples at every blockquote depth.
_CHAT_EXAMPLE = re.compile(r"(?:^|[\r\n])(?:[^\S\r\n]|\ufeff)*(?:>|`{3}|~{3})|<(?:pre|code)", re.IGNORECASE)


def _inline_code_scan(line: str) -> tuple[list[tuple[int, int]], int]:
    """Return same-line code spans and the first opener that a later chunk could close."""
    # * Index whole closing runs by width so unmatched openers never rescan the suffix.
    # * A backslash can escape the first tick of an opener, but is literal inside a span.
    closers = {}
    spans = {}
    for run in reversed(list(re.finditer(r"`+", line))):
        start, end = run.span()
        width = end - start
        for left in (start, start + 1):
            if end - left in closers:
                spans[left] = closers[end - left]
        closers[width] = end

    ranges = []
    unmatched = -1
    i = 0
    while i < len(line):
        if line[i] == "\\" and i + 1 < len(line) and line[i + 1] in ("\\", "`"):
            i += 2
        elif line[i] != "`":
            i += 1
        elif i in spans:
            ranges.append((i, spans[i]))
            i = spans[i]
        else:
            if unmatched < 0:
                unmatched = i
            while i < len(line) and line[i] == "`":
                i += 1
    return ranges, unmatched


def _is_truncated_dsml_calls(text: str) -> bool:
    """Recognize call-shaped markup without accepting prose as a broken tool call."""
    tail = text.rstrip()
    if not tail.startswith(_DSML_WRAPPERS):
        return tail.startswith(("<｜", "</｜")) and tail in _DSML_PARTIAL
    pos = tail.index(">") + 1
    in_invoke = False
    # * Attribute values can be incomplete or invalid. Only parameter bodies can contain arbitrary prose.
    while pos < len(tail):
        if tail[pos].isspace():
            pos += 1
            continue
        if tail[pos] != "<":
            return False
        end = tail.find(">", pos)
        tag = tail[pos:] if end < 0 else tail[pos:end + 1]
        shape = re.sub(r'"[^"<>\s]*(?:"|\Z)', '""', tag)
        allowed = _DSML_INVOKE_TAGS if in_invoke else _DSML_CALLS_TAGS
        if end < 0:
            return any(prefix.startswith(shape) for prefix in allowed)
        if shape not in allowed or shape == _DSML_END:
            return False
        pos = end + 1
        if shape == _DSML_PARAMETER_SHAPE:
            marker = _DSML_MARKER.search(tail, pos)
            if not marker:
                return True
            close = _DSML_PARAMETER_END.match(tail, marker.start())
            if not close:
                return _DSML_PARAMETER_CLOSE.startswith(tail[marker.start():])
            pos = close.end()
        else:
            in_invoke = not in_invoke
    return True


def _dsml_candidates(text: str, pos: int = 0, *, streaming: bool = False) -> Iterator[tuple[int, bool]]:
    """Yield possible wrapper starts and whether an unfinished code span still surrounds the marker."""
    line_end = 0
    while marker := _DSML_MARKER.search(text, pos):
        start, pos = marker.span()
        wrapper = text.startswith(_DSML_WRAPPERS, start)
        if not wrapper and not streaming:
            continue
        if start >= line_end:
            # * Even a previously emitted part of the line can contain the opening backticks.
            line_start = text.rfind("\n", 0, start) + 1
            line_end = text.find("\n", start)
            if line_end < 0:
                line_end = len(text)
            line = text[line_start:line_end]
            ranges, unmatched = _inline_code_scan(line)
            unfinished = streaming and line_end == len(text)
            spans = iter(ranges)
            span = next(spans, None)
        column = start - line_start
        while span and span[1] <= column:
            span = next(spans, None)
        if span and span[0] <= column:
            # * A run at the chunk boundary can grow. It might be part of a tool argument, not a closing run.
            if not (unfinished and wrapper and span[1] == len(line) and _is_truncated_dsml_calls(text[start:])):
                continue
            yield start, True
            return
        if unfinished and 0 <= unmatched < column:
            # * Another chunk can close the span or end the line without closing it.
            yield start, True
            return
        if wrapper:
            yield start, False


def _dsml_block_end(text: str, start: int) -> int | None:
    """Distinguish prose (None) from an unfinished (-1) or closed calls block."""
    end = text.find(_DSML_END, start)
    if _is_truncated_dsml_calls(text[start:end if end >= 0 else None]):
        return end
    return None


def _dsml_calls(block: str) -> list[dict[str, Any]]:
    """Accept a calls body only when every invoke and parameter is complete."""
    calls = []
    pos = 0
    while pos < len(block):
        invoke = _DSML_INVOKE.match(block, pos)
        if not invoke:
            return []
        pos = invoke.end()
        arguments = {}
        fields = []
        preserve_keys = invoke[1] in ("todo", "checkpoint", "session_history")
        while parameter := _DSML_PARAMETER.match(block, pos):
            marker = _DSML_MARKER.search(block, parameter.end())
            end = marker and _DSML_PARAMETER_END.match(block, marker.start())
            if not end:
                return []
            value = block[parameter.end():end.start()]
            raw_json = None
            if parameter[2] == "false":
                try:
                    decoded = json.loads(value)
                    # * Python accepts non-finite floats that are not valid JSON tool arguments.
                    json.dumps(decoded, allow_nan=False)
                    raw_json = value
                    value = decoded
                except (ValueError, RecursionError):
                    pass  # * A non-JSON argument retains its original text.
            if preserve_keys:
                # * Preserve repeated parameters and nested keys for the agent's duplicate-field check.
                field = raw_json if raw_json is not None else json.dumps(value)
                fields.append(f"{json.dumps(parameter[1])}: {field}")
            else:
                arguments[parameter[1]] = value
            pos = end.end()
        close = _DSML_INVOKE_END.match(block, pos)
        if not close:
            return []
        pos = close.end()
        try:
            encoded = "{" + ", ".join(fields) + "}" if preserve_keys else json.dumps(arguments)
        except (ValueError, RecursionError):
            return []
        calls.append({"id": None, "type": "function", "function": {"name": invoke[1], "arguments": encoded}})
    return calls


def _visible_tail(text: str, *, final: bool) -> str:
    """Hold the longest possible marker prefix. Release ordinary punctuation at end of stream."""
    trimmed = text.rstrip()
    for prefix in _DSML_PARTIAL:
        if trimmed.endswith(prefix):
            if final and not _is_truncated_dsml_calls(prefix):
                return text
            return trimmed[:-len(prefix)].rstrip()
    return text if final else trimmed


def _dsml_pending_end(text: str, start: int) -> bool:
    """Hold a wrapper while finishing a trailing end-tag prefix could turn text[start:] into a block."""
    if _DSML_END in text[start:]:
        return False
    # * Only the last '<' can start _DSML_END because the closing tag contains no other '<'.
    i = text.rfind("<", start + 1)
    return i > start and _DSML_END.startswith(text[i:]) and _is_truncated_dsml_calls(text[start:i])


def _dsml_stream_delta(text: str, emitted: int) -> tuple[str, bool]:
    """Return the safe delta and whether a call needs to wait for the final reply."""
    for start, pending in _dsml_candidates(text, emitted, streaming=True):
        if pending:
            return text[emitted:start].rstrip(), False
        end = _dsml_block_end(text, start)
        if end is None and _dsml_pending_end(text, start):
            return text[emitted:start].rstrip(), bool(_DSML_PARAMETER.search(text, start))
        if end is not None:
            # * A parameter can contain arbitrary, potentially large text. Wait for the final reply to parse it.
            return text[emitted:start].rstrip(), end >= 0 or bool(_DSML_PARAMETER.search(text, start))
    return _visible_tail(text[emitted:], final=False), False


def _chat_content(text: str, structured: bool, allow_dsml: bool = True) -> tuple[str, list[dict[str, Any]]]:
    """Recover terminal calls only when the preceding text has no code blocks or quotes."""
    if not allow_dsml or "｜" not in text:
        return text, []
    # * Prose between wrappers makes the earlier markup literal. Defer parsing until the suffix is known.
    last_block_end = 0
    blocks = []
    for start, _ in _dsml_candidates(text):
        if start < last_block_end:
            continue
        end = _dsml_block_end(text, start)
        if end is None:
            continue
        if text[last_block_end:start].strip():
            blocks.clear()
        blocks.append((start, end))
        last_block_end = len(text) if end < 0 else end + len(_DSML_END)
    if not blocks or text[last_block_end:].strip():
        visible = _visible_tail(text, final=True)
        if visible != text and _CHAT_EXAMPLE.search(visible):
            return text, []
        return visible, []

    # * Even closed examples make recovery ambiguous. Fences inside arguments belong to the call.
    prefix = text[:blocks[0][0]]
    if _CHAT_EXAMPLE.search(prefix):
        return text, []
    visible = prefix.rstrip()
    if structured or blocks[-1][1] < 0:
        return visible, []
    calls = []
    for start, end in blocks:
        if not text.startswith(_DSML_START, start):
            return visible, []
        parsed = _dsml_calls(text[start + len(_DSML_START):end].strip())
        if not parsed:
            return visible, []
        calls.extend(parsed)
    return visible, calls


def _chat_call_ids(calls: list[dict[str, Any]], agent: Any) -> None:
    if not any(not c["id"] for c in calls):
        return
    history = getattr(agent, "items", [])
    used = {c.get("id") for item in history for c in item.get("tool_calls") or []}
    used.update(item.get("tool_call_id") for item in history if item.get("role") == "tool")
    used.update(c["id"] for c in calls)
    n = 0
    for c in calls:
        if not c["id"]:
            while f"call_{n}" in used:
                n += 1
            c["id"] = f"call_{n}"
            n += 1


def _override_tool_names(raw: Any) -> set[str]:
    if not isinstance(raw, list):
        return set()
    names: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        fn = item.get("function")
        target = fn if isinstance(fn, dict) else item
        name = target.get("name")
        if isinstance(name, str) and name:
            names.add(name)
    return names


def _compatible_tool_choice(choice: Any, tools: list[dict[str, Any]]) -> bool:
    if choice is None:
        return True
    if isinstance(choice, str):
        return choice in ("auto", "none", "required")
    if isinstance(choice, dict):
        fn = choice.get("function")
        target = fn if isinstance(fn, dict) else choice
        name = target.get("name")
        return isinstance(name, str) and any(item["function"]["name"] == name for item in tools)
    return False


class Chat:
    """OpenAI-compatible Chat Completions (OpenRouter, Gemini, DeepSeek, Kimi, Qwen, vLLM, Ollama, ...). The transcript
    is the `messages` list without the system message, which comes from prompt.md."""

    name = CHAT
    api_base = ""                 # no default: set api_base for the service you use
    api_key_env = "OPENAI_API_KEY"
    image_part = "an image_url part"

    def user(self, parts: list[dict[str, Any]]) -> dict[str, Any]:
        if all(p.get("type") == "input_text" for p in parts):
            return {"role": "user", "content": "".join(p.get("text", "") for p in parts)}
        content = []
        for p in parts:
            if p.get("type") == "input_image":
                content.append({"type": "image_url", "image_url": {"url": p.get("image_url")}})
            else:
                content.append({"type": "text", "text": p.get("text", "")})
        return {"role": "user", "content": content}

    def note(self, text: str) -> dict[str, Any]:
        return {"role": "user", "content": text}

    def add_note(self, agent: Any, text: str) -> None:
        agent.items.append(self.note(text))

    def tool_result(self, call_id: str, output: str) -> dict[str, Any]:
        return {"role": "tool", "tool_call_id": call_id, "content": output}

    @staticmethod
    def _missing_results(items: list[dict[str, Any]]) -> Iterator[tuple[int, list[str]]]:
        # * Gateways and older transcripts may reuse IDs across assistant messages.
        for i, item in enumerate(items):
            if item.get("role") != "assistant" or not item.get("tool_calls"):
                continue
            answered = set()
            j = i + 1
            while j < len(items) and items[j].get("role") == "tool":
                answered.add(items[j].get("tool_call_id"))
                j += 1
            missing = [c.get("id") for c in item["tool_calls"] if c.get("id") not in answered]
            if missing:
                yield i + 1, missing

    def pair_calls(self, items: list[dict[str, Any]], text: str) -> int:
        """Repair each group in place, before any following user message."""
        added = 0
        for index, missing in reversed(list(self._missing_results(items))):
            items[index:index] = [self.tool_result(call_id, text) for call_id in missing]
            added += len(missing)
        return added

    def digest(self, resp: dict[str, Any], keep_reasoning: bool = True) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
        msg = dict(resp.get("output") or {"role": "assistant", "content": ""})
        if not keep_reasoning:
            for k in ("reasoning_content", "reasoning", "reasoning_details"):
                msg.pop(k, None)
        calls = [_tool_call(c.get("function") or {}, c.get("id"), resp) for c in msg.get("tool_calls") or []]
        return [msg], calls, _text(msg.get("content"))

    def open_calls(self, items: list[dict[str, Any]]) -> list[str]:
        return [call_id for _, missing in self._missing_results(items) for call_id in missing]

    def strip_images(self, items: list[dict[str, Any]]) -> int:
        removed = 0
        for it in items:
            if isinstance(it.get("content"), list):
                new = []
                for part in it["content"]:
                    if isinstance(part, dict) and part.get("type") in ("image_url", "input_image", "image"):
                        removed += 1
                        new.append({"type": "text", "text": IMAGE_REMOVED})
                    else:
                        new.append(part)
                it["content"] = new
        return removed

    def strip_reasoning(self, items: list[dict[str, Any]]) -> int:
        removed = 0
        for it in items:
            for key in ("reasoning_content", "reasoning", "reasoning_details"):
                if key in it:
                    del it[key]
                    removed += 1
        return removed

    def tools(self, specs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [{"type": "function", "function": {"name": t["name"], "description": t["description"],
                                                  "parameters": t["parameters"]}} for t in specs]

    @staticmethod
    def normalize_parts(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Repair known content-part wrappers on send; the editable transcript keeps the original attachments
        and block names."""
        def part(block: Any) -> Any:
            if not isinstance(block, dict):
                return block
            kind = block.get("type")
            cache = {"cache_control": block["cache_control"]} if "cache_control" in block else {}
            if kind in ("input_text", "output_text") and isinstance(block.get("text"), str):
                return {"type": "text", "text": block["text"], **cache}
            if kind not in ("image_url", "input_image", "image"):
                return block
            raw = block.get("image_url")
            if (kind == "image_url" and isinstance(raw, dict)
                    and isinstance(raw.get("url"), str) and raw["url"]):
                return block
            detail = block.get("detail")
            if kind == "image":
                source = block.get("source")
                raw = None
                if valid_image_source(source):
                    raw = (source["url"] if source["type"] == "url" else
                           f"data:{source['media_type']};base64,{source['data']}")
            # Models sometimes paste an entire image block into its own image_url field.
            while isinstance(raw, dict):
                detail = raw.get("detail", detail)
                if isinstance(raw.get("url"), str) and raw["url"]:
                    raw = raw["url"]
                    break
                raw = raw.get("image_url")
            if isinstance(raw, str) and raw:
                url = {"url": raw}
                if detail in ("auto", "low", "high"):
                    url["detail"] = detail
                return {"type": "image_url", "image_url": url, **cache}
            return {"type": "text", "text": "[harness] image not sent: missing or invalid image URL or source.",
                    **cache}

        return [{**m, "content": [part(b) for b in m["content"]]} if isinstance(m.get("content"), list) else m
                for m in items]

    @staticmethod
    def sendable(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [it for it in items if it.get("role") != "user" or it.get("content") is not None]

    @staticmethod
    def reasoning_policy(cfg: dict[str, Any], items: list[dict[str, Any]]) -> tuple[bool, bool]:
        host, _, slug = _chat_target(cfg.get("api_base"), cfg.get("model"))
        return _chat_sends_reasoning(cfg.get("send_reasoning", "auto"), host, slug, items)

    def history(self, cfg: dict[str, Any], items: list[dict[str, Any]], *,
                estimate_from: int | None = None) -> list[dict[str, Any]]:
        """Prepare the transcript using the full request's reasoning policy, even for a tail estimate."""
        host, _, slug = _chat_target(cfg.get("api_base"), cfg.get("model"))
        send_reasoning, fill_empty = self.reasoning_policy(cfg, items)
        coding = kimi_coding(cfg)
        mistral = host.endswith("mistral.ai") or slug.startswith(_MISTRAL_MODELS)
        id_map: dict[str, str] = {}
        messages: list[dict[str, Any]] = []
        # * Estimates charge a fixed amount per image and must not run the image encoder.
        parts = self.normalize_parts(self.sendable(items if estimate_from is None else items[estimate_from:]))
        for it in _fit_images(parts, cfg) if estimate_from is None else parts:
            role = it.get("role")
            if role == "assistant":
                m = dict(it)
                has_reasoning = bool(m.get("reasoning_content") or m.get("reasoning") or m.get("reasoning_details"))
                if not m.get("content") and not m.get("tool_calls") and not (send_reasoning and has_reasoning):
                    continue                # nothing to send (a cut-off reply); most APIs reject it
                if m.get("content") is None:
                    m["content"] = ""       # several OpenAI-compatible gateways reject null assistant content
                _prepare_chat_reasoning(m, send_reasoning, fill_empty, coding)
                if mistral and m.get("tool_calls"):
                    m["tool_calls"] = [{**tc, "id": _mistral_id(tc.get("id"), id_map)} for tc in m["tool_calls"]]
                messages.append(m)
            elif role == "tool" and mistral:
                messages.append({**it, "tool_call_id": _mistral_id(it.get("tool_call_id"), id_map)})
            else:
                if mistral and role == "user" and messages and messages[-1].get("role") == "tool":
                    messages.append({"role": "assistant", "content": "Done."})
                # A tool result the model wrote as content parts is refused by a gateway that wants a
                # string there; the transcript keeps what the model wrote.
                messages.append({**it, "content": _plain(it.get("content"))} if role == "tool" else it)
        return messages

    def body(self, agent: Any) -> dict[str, Any]:
        cfg = agent.cfg
        api_base = cfg.get("api_base")
        host, raw, slug = _chat_target(api_base, cfg.get("model"))
        messages = [{"role": "system", "content": agent.prompt}, *self.history(cfg, agent.items)]
        if "openrouter.ai" in host and ("anthropic/" in raw or slug.startswith("claude-")):
            messages = _chat_mark_anthropic_cache(messages)
        stream = bool(cfg.get("stream", True))
        canonical_tools = self.tools(agent.tools)
        body: dict[str, Any] = {"model": cfg["model"], "messages": messages,
                                "tools": canonical_tools, "stream": stream}
        if stream and not getattr(agent, "_no_stream_options", False):
            body["stream_options"] = {"include_usage": True}
        if cfg.get("max_output_tokens"):
            key = "max_completion_tokens" if slug.startswith(("o1", "o3", "o4", "gpt-5", "gpt-6")) else "max_tokens"
            body[key] = int(cfg["max_output_tokens"])
        body.update(cfg.get("request_extra") or {})
        # * An override can select a different model. Its capabilities govern both defaults and mandatory fields.
        model = str(body.get("model") or cfg["model"])
        if model != cfg["model"]:
            host, _, slug = _chat_target(api_base, model)
        # * A request_extra replacement bypasses history(). Keep the configured messages reusable across routes.
        override = body["messages"]
        if override is not messages and isinstance(override, list) and kimi_coding(cfg):
            send, fill = _chat_sends_reasoning(cfg.get("send_reasoning", "auto"), host, slug, override)
            outgoing = override.copy()
            for index, message in enumerate(override):
                if isinstance(message, dict) and message.get("role") == "assistant":
                    assistant = message.copy()
                    _prepare_chat_reasoning(assistant, send, fill, coding=True)
                    outgoing[index] = assistant
            body["messages"] = outgoing
        provider = cfg.get("provider") or CHAT
        capabilities = model_caps.lookup(provider, api_base, model)
        fields = chat_effort_mapping(cfg.get("reasoning_effort"), host, slug, api_base=api_base,
                                     capabilities=capabilities, provider=provider, model=model)
        for key, value in (fields or {}).items():
            body.setdefault(key, value)
        chat_dialects.finalize_body(body, host, slug, api_base=api_base, capabilities=capabilities)
        if getattr(agent, "cliff", False):
            # * Thinking gateways can reject a named tool; auto also permits the native DSML decoder.
            body["tool_choice"] = "auto"
        if _route_policy.env_allowed_tools() is not None:
            # * Active allowlists never widen request_extra narrowing or send stale/legacy tool schemas.
            extra = cfg.get("request_extra") or {}
            if getattr(agent, "cliff", False) or not isinstance(extra, dict) or "tools" not in extra:
                selected = list(canonical_tools)
            else:
                override_names = _override_tool_names(extra.get("tools"))
                selected = [item for item in canonical_tools if item["function"]["name"] in override_names]
            if selected:
                body["tools"] = selected
                if "tool_choice" in body and not _compatible_tool_choice(body["tool_choice"], selected):
                    body.pop("tool_choice", None)
            else:
                body.pop("tools", None)
                body.pop("tool_choice", None)
            body.pop("functions", None)
            body.pop("function_call", None)
        if getattr(agent, "title_only", False) or os.environ.get(ENV_DISABLE_TOOLS) == "1":
            # * Strict chat gateways reject an explicit empty tools array. Drop the keys after request_extra.
            for key in ("tools", "tool_choice", "functions", "function_call"):
                body.pop(key, None)
        return body

    def send(self, agent: Any, token: str | None, kind: str) -> dict[str, Any]:
        child_policy_guard(agent.cfg,
                           str(agent.cfg.get("api_base") or self.api_base).rstrip("/") + "/chat/completions")
        if kind == "chatgpt":
            raise HTTPStatusError(400, CHATGPT_ENDPOINT_ERROR)
        if not agent.cfg.get("api_base"):
            raise HTTPStatusError(400, json.dumps({"error": {"message": "openai-chat needs api_base, e.g. "
                                                             "https://openrouter.ai/api/v1"}}))
        if kimi_coding(agent.cfg):
            extra = agent.cfg.get("request_extra") or {}
            if problem := kimi_problem({**agent.cfg, "model": extra.get("model", agent.cfg["model"])}, token):
                raise HTTPStatusError(400, problem)
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        host = (urllib.parse.urlparse(str(agent.cfg["api_base"])).hostname or "").lower()
        if "openrouter.ai" in host:
            headers["x-session-id"] = str(uuid.UUID(agent.meta["session_id"]))
            headers.update(_OPENROUTER_APP_HEADERS)
        url = str(agent.cfg["api_base"]).rstrip("/") + "/chat/completions"

        def post(body: dict[str, Any]) -> dict[str, Any]:
            agent.sending(body, "messages")
            capture = getattr(agent, "capture_keepalive", None)
            if capture is not None:
                capture(body, url, headers)
            model = body.get("model")
            allow_dsml = bool(body.get("tools")) and body.get("tool_choice") != "none" and _is_deepseek_model(model)
            out = _post(agent, url, headers, body, lambda resp: self.read_stream(resp, agent, allow_dsml))
            return _checked_reply(self.read_reply(out, agent, allow_dsml))

        body = self.body(agent)
        try:
            return post(body)
        except HTTPStatusError as exc:
            if (exc.status == 400 and "stream_options" in exc.body and body.get("stream_options")
                    and not getattr(agent, "cache_probe", False) and _adapter_retry(agent, exc)):
                if not getattr(agent, "title_only", False):
                    agent._intercept_model_error(exc)
                agent._no_stream_options = True
                return post(self.body(agent))
            raise

    def read_reply(self, out: Any, agent: Any = None, allow_dsml: bool = True) -> dict[str, Any]:
        if isinstance(out, dict) and "output" in out and "usage" in out:   # assembled by read_stream
            return out
        # A service that ignored "stream" answers with one JSON response, which must be a finished one.
        # * A choice-local error is a finished failure, so a missing message is not an interrupt.
        if isinstance(out, dict) and out.get("error"):
            _raise_chat_top(out["error"], out.get("choices"))
        return self.from_json(check_json_reply(out, _chat_json_finished), agent, allow_dsml)

    def from_json(self, data: dict[str, Any], agent: Any = None, allow_dsml: bool = True) -> dict[str, Any]:
        choice = (data.get("choices") or [{}])[0]
        failure = _chat_choice_failure(choice)
        if failure is not None:   # * partial text here is not a completed turn
            raise StreamFailure(failure["code"], json.dumps({"error": failure}))
        msg = choice.get("message") or {}
        original = msg.get("content") or ""
        text = _text(original)
        content, inferred = _chat_content(text, bool(msg.get("tool_calls")), allow_dsml)
        # * Gateways can split markers across text parts. Preserve ordinary envelopes and their metadata.
        out: dict[str, Any] = {"role": "assistant", "content": original if content == text else content}
        if msg.get("tool_calls"):
            out["tool_calls"] = msg["tool_calls"]
        elif inferred:
            _chat_call_ids(inferred, agent)
            out["tool_calls"] = inferred
        if msg.get("reasoning_content") or msg.get("reasoning"):
            out["reasoning_content"] = msg.get("reasoning_content") or msg.get("reasoning")
        if msg.get("reasoning_details"):
            out["reasoning_details"] = msg["reasoning_details"]
        usage = self.usage(data.get("usage") or {}, coding=kimi_coding(getattr(agent, "cfg", {})))
        return {"output": out, "usage": usage, "model": data.get("model"),
                "status": "incomplete" if choice.get("finish_reason") == "length" else "completed",
                "refusal": {"type": "refusal"} if msg.get("refusal") or choice.get("finish_reason") == "content_filter"
                else None,
                "incomplete_details": {"reason": "length"} if choice.get("finish_reason") == "length" else None}

    @staticmethod
    def usage(u: dict[str, Any], *, reported: bool = False, coding: bool = False) -> dict[str, Any]:
        inp, cached, written, generated, reasoning = token_counts(u, chat=True)
        out: dict[str, Any] = {
            "input_tokens": inp,
            "input_tokens_details": {"cached_tokens": cached, "cache_write_tokens": written},
            "output_tokens": generated,
            "output_tokens_details": {"reasoning_tokens": reasoning},
        }
        amount = reported_cost(u) if coding else usd_amount(u.get("cost"))
        if amount is None and reported:
            amount = usd_amount(u.get("cost_usd"))
        if amount is not None:
            out["cost_usd"] = amount
        return out

    def read_stream(self, lines: Any, agent: Any, allow_dsml: bool = True) -> dict[str, Any]:
        content, reasoning, model, finish = "", "", None, None
        emitted = 0
        buffering = False
        reasoning_details: list[dict[str, Any]] = []
        calls: dict[int, dict[str, Any]] = {}
        usage: dict[str, Any] = {}
        done = False
        started_reasoning = False
        refused = False
        side_usage = getattr(agent, "keepalive_usage", None)
        coding = kimi_coding(getattr(agent, "cfg", {}))
        for _event, data in iter_sse(lines):
            if data.strip() == "[DONE]":
                done = True
                break
            try:
                chunk = json.loads(data)
            except json.JSONDecodeError:
                continue
            if side_usage is not None and isinstance(chunk.get("usage"), dict):
                side_usage(self.usage(chunk["usage"], reported=True, coding=coding))
            if chunk.get("error"):
                _raise_chat_top(chunk["error"], chunk.get("choices"))
            for choice in chunk.get("choices") or []:
                failure = _chat_choice_failure(choice)
                if failure is not None:   # * before this delta can become a turn
                    raise StreamFailure(failure["code"], json.dumps({"error": failure}))
            model = chunk.get("model") or model
            if chunk.get("usage"):
                usage = {**usage, **chunk["usage"]} if coding else chunk["usage"]
                if getattr(agent, "cache_probe", False):
                    agent.probe_usage(self.usage(usage, coding=coding))
            for choice in chunk.get("choices") or []:
                delta = choice.get("delta") or {}
                refused = refused or bool(delta.get("refusal"))
                if delta.get("reasoning_details"):
                    _merge_stream_list(reasoning_details, delta["reasoning_details"])
                if delta.get("reasoning_content") or delta.get("reasoning"):
                    piece = delta.get("reasoning_content") or delta.get("reasoning")
                    if isinstance(piece, str):
                        if not started_reasoning:
                            started_reasoning = True
                            agent._on_stream("response.reasoning_summary_part.added", {})
                        reasoning += piece
                        agent._on_stream("response.reasoning_summary_text.delta", {"delta": piece})
                if delta.get("content"):
                    content += _text(delta["content"])
                    if not buffering:
                        if allow_dsml:
                            visible, buffering = _dsml_stream_delta(content, emitted)
                        else:
                            visible = content[emitted:]
                        if visible:
                            agent._on_stream("response.output_text.delta", {"delta": visible})
                            emitted += len(visible)
                for tc in delta.get("tool_calls") or []:
                    slot = calls.setdefault(int(tc.get("index", len(calls))),
                                            {"id": None, "type": "function", "function": {"name": "", "arguments": ""}})
                    slot["id"] = tc.get("id") or slot["id"]
                    fn = tc.get("function") or {}
                    slot["function"]["name"] += fn.get("name") or ""
                    slot["function"]["arguments"] += fn.get("arguments") or ""
                    # Keep vendor tool-call fields (e.g. Gemini 2.5/3 `extra_content.google.thought_signature`).
                    for k, v in tc.items():
                        if k not in ("index", "id", "type", "function") and v is not None:
                            if isinstance(v, dict) and isinstance(slot.get(k), dict):
                                slot[k] = {**slot[k], **v}
                            else:
                                slot[k] = v
                finish = choice.get("finish_reason") or finish
        if not done and finish is None:
            raise StreamInterrupted("the stream ended before its final chunk")
        content, inferred = _chat_content(content, bool(calls), allow_dsml)
        if content[emitted:]:
            agent._on_stream("response.output_text.delta", {"delta": content[emitted:]})
        if started_reasoning:
            agent._on_stream("response.reasoning_summary_part.done", {})
        agent._on_stream("response.output_item.done", {})
        agent._on_stream("response.completed", {})
        tool_calls = [calls[i] for i in sorted(calls)] or inferred
        msg: dict[str, Any] = {"role": "assistant", "content": content or ("" if tool_calls else None)}
        if tool_calls:
            _chat_call_ids(tool_calls, agent)
            msg["tool_calls"] = tool_calls
        if reasoning:
            msg["reasoning_content"] = reasoning
        if reasoning_details:
            msg["reasoning_details"] = reasoning_details
        return {"output": msg, "usage": self.usage(usage, coding=coding), "model": model,
                "status": "incomplete" if finish == "length" else "completed",
                "refusal": {"type": "refusal"} if refused or finish == "content_filter" else None,
                "incomplete_details": {"reason": "length"} if finish == "length" else None}


PROVIDERS = {RESPONSES: Responses, CHAT: Chat}
FORMAT_NAMES = {RESPONSES: "OpenAI Responses", CHAT: "Chat Completions"}


def _plain(content: Any) -> str:
    if isinstance(content, str):
        return content
    return "".join(str(p.get("text") or "") for p in content or []
                   if isinstance(p, dict) and p.get("type") in ("text", "input_text", "output_text"))


def _responses_parts(blocks: list[Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for b in blocks:
        t = b.get("type") if isinstance(b, dict) else None
        if t in ("text", "input_text", "output_text") and b.get("text"):
            out.append({"type": "input_text", "text": b["text"]})
        elif t == "image":
            src = b.get("source")
            if not valid_image_source(src):
                raise ValueError("Cannot convert an image without a valid source.")
            url = src["url"] if src["type"] == "url" else f"data:{src['media_type']};base64,{src['data']}"
            out.append({"type": "input_image", "image_url": url})
        elif t == "image_url":
            raw_url = b.get("image_url")
            url = raw_url.get("url") if isinstance(raw_url, dict) else raw_url
            if not url and isinstance(raw_url, dict):
                # * Nested Chat wrappers can hold adopted inline images. Never resolve an external reference.
                normalized = Chat.normalize_parts([{"content": [b]}])[0]["content"][0]
                nested = normalized.get("image_url", {}).get("url")
                if isinstance(nested, str) and nested.startswith("data:image/webp;base64,"):
                    url = nested
            if url:
                out.append({"type": "input_image", "image_url": str(url)})
        elif t == "input_image" and b.get("image_url"):
            url = b["image_url"]
            if isinstance(url, dict):
                normalized = Chat.normalize_parts([{"content": [b]}])[0]["content"][0]
                inline = normalized.get("image_url", {}).get("url")
                if isinstance(inline, str) and inline.startswith("data:image/webp;base64,"):
                    url = inline
            out.append({"type": "input_image", "image_url": str(url)})
    return out


def responses_to_chat(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A Responses transcript as Chat Completions messages. Encrypted reasoning is dropped."""
    out: list[dict[str, Any]] = []
    chat = Chat()
    images: list[dict[str, Any]] = []
    for it in items:
        t, role = it.get("type"), it.get("role")
        if t == "reasoning":
            continue
        if images and t != "function_call_output":
            out.append(chat.user(images))
            images = []
        if t == "function_call":
            call = {"id": it.get("call_id"), "type": "function",
                    "function": {"name": it.get("name") or "", "arguments": it.get("arguments") or "{}"}}
            if out and out[-1].get("role") == "assistant":
                out[-1].setdefault("tool_calls", []).append(call)
            else:
                out.append({"role": "assistant", "content": "", "tool_calls": [call]})
        elif t == "function_call_output":
            o = it.get("output")
            if isinstance(o, list):
                images.extend(p for p in _responses_parts(o) if p["type"] == "input_image")
            out.append({"role": "tool", "tool_call_id": it.get("call_id"),
                        "content": o if isinstance(o, str) else _plain(o)})
        elif role in ("developer", "system"):
            out.append(chat.note(_plain(it.get("content"))))
        elif role == "user":
            c = it.get("content")
            out.append({"role": "user", "content": c} if isinstance(c, str) else chat.user(_responses_parts(c or [])))
        elif role == "assistant":
            text = _plain(it.get("content"))
            if text:
                if out and out[-1].get("role") == "assistant" and not out[-1].get("tool_calls"):
                    out[-1]["content"] = (out[-1].get("content") or "") + text
                else:
                    out.append({"role": "assistant", "content": text})
    if images:
        out.append(chat.user(images))
    return out


def chat_to_responses(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A Chat Completions transcript as Responses items. Vendor-specific reasoning fields are left out."""
    out: list[dict[str, Any]] = []
    images: list[dict[str, Any]] = []
    for it in items:
        role, c = it.get("role"), it.get("content")
        if images and role != "tool":
            out.append(Responses().user(images))
            images = []
        if role in ("system", "developer"):
            out.append({"type": "message", "role": "developer", "content": [{"type": "input_text", "text": _plain(c)}]})
        elif role == "user":
            parts = [{"type": "input_text", "text": c}] if isinstance(c, str) else _responses_parts(c or [])
            if parts:
                out.append({"type": "message", "role": "user", "content": parts})
        elif role == "assistant":
            text = _plain(c)
            if text:
                out.append({"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]})
            for tc in it.get("tool_calls") or []:
                fn = tc.get("function") or {}
                out.append({"type": "function_call", "call_id": tc.get("id"), "name": fn.get("name"),
                            "arguments": fn.get("arguments") or "{}"})
        elif role == "tool":
            out.append({"type": "function_call_output", "call_id": it.get("tool_call_id"),
                        "output": c if isinstance(c, str) else _plain(c)})
            if isinstance(c, list):
                images.extend(p for p in _responses_parts(c) if p["type"] == "input_image")
    if images:
        out.append(Responses().user(images))
    return out


def convert(items: list[dict[str, Any]], src: str, dst: str) -> list[dict[str, Any]] | None:
    """*items* in the transcript format of *dst*, or None when *src* or *dst* is unknown."""
    if src == dst and src in PROVIDERS:
        return items
    if src == CHAT and dst == RESPONSES:
        return chat_to_responses(items)
    if src == RESPONSES and dst == CHAT:
        return responses_to_chat(items)
    return None


def get(name: str | None) -> Any:
    try:
        return PROVIDERS[name or RESPONSES]()
    except KeyError:
        raise ValueError(f"unknown provider {name!r}; choose one of {', '.join(PROVIDERS)}") from None


def key_env(cfg: dict[str, Any], provider: Any) -> str | None:
    """The variable that holds the API key of a session with this config. One the config names is used as named. The
    provider's own (OPENAI_API_KEY) stands in only at the provider's own address: that key is
    that service's, and an address set for another service must name the key it is to be sent."""
    named = cfg.get("api_key_env")
    if kimi_coding(cfg):
        if provider.name != CHAT or str(named).upper() == "MOONSHOT_API_KEY":
            return None
        return str(named or KIMI_ENV)
    if named:
        return str(named)
    own = str(provider.api_base or "").rstrip("/")
    return provider.api_key_env if own and str(cfg.get("api_base") or own).rstrip("/") == own else None


def api_key(env_name: str | None) -> str | None:
    """The key named *env_name*: from the environment, else the one saved under that name with `freehand login
    <provider>` (auth.json)."""
    if not env_name:
        return None
    if os.environ.get(env_name):
        return os.environ[env_name]
    try:
        return _auth.Store(_auth.home_path()).api_keys().get(env_name)
    except Exception:  # noqa: BLE001  (a task container without a home directory: there is nothing saved to find)
        return None

