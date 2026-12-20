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

Standard library only, except the Anthropic provider, which imports the official `anthropic` SDK when it is used.
"""
from __future__ import annotations

import base64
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
from pathlib import Path
from typing import Any, Callable, Iterator

try:                                   # imported as freehand.runtime.providers
    from . import auth as _auth
    from .shellenv import ENV_DISABLE_TOOLS
    from .calltrace import mark_cache_points
except ImportError:                    # run as a script (container mode)
    import auth as _auth  # noqa: E402
    from shellenv import ENV_DISABLE_TOOLS
    from calltrace import mark_cache_points  # noqa: E402

COPILOT = "copilot"
RESPONSES, ANTHROPIC, CHAT = "openai-responses", "anthropic", "openai-chat"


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


class InvalidToolJSON(StreamInterrupted):
    """The provider failed to decode streamed tool arguments."""

    def __init__(self) -> None:
        super().__init__("the stream contained invalid tool JSON")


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


def _data_url(url: str) -> tuple[str, str] | None:
    """(media type, base64 data) from a data: URL."""
    if not url.startswith("data:") or ";base64," not in url:
        return None
    head, data = url[5:].split(";base64,", 1)
    return head, data


def _text(parts: Any) -> str:
    if isinstance(parts, str):
        return parts
    return "".join(p.get("text", "") for p in parts or [] if isinstance(p, dict) and p.get("type") in ("text", "output_text"))


IMAGE_REMOVED = "[harness] an attached image was removed because the API rejected it as invalid image data]"


# ----------------------------------------------------------------------------------------------------------------- #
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
            elif t == "message" and it.get("role") == "user":     # steered in mid-turn: the person's words
                kept.append(it)
            elif t == "message":
                kept.append({"type": "message", "role": it.get("role", "assistant"), "id": it.get("id"),
                             "content": it.get("content", [])})
                text += _text(it.get("content"))
            elif t == "function_call":
                kept.append({k: it[k] for k in ("type", "id", "call_id", "name", "arguments") if k in it})
            else:
                kept.append(it)
        calls = [{"call_id": it.get("call_id"), "name": it.get("name"), "arguments": it.get("arguments") or "{}"}
                 for it in resp.get("output") or [] if it.get("type") == "function_call"]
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
        cfg = agent.cfg
        items = [{k: v for k, v in it.items() if k != "id"} if it.get("type") in self.UNSENT_ID and "id" in it else it
                 for it in self.sendable(agent.items)]
        effort = cfg.get("reasoning_effort") or "medium"
        tools = []
        for spec in agent.tools:
            if (spec.get("name") in ("subagent", "subagent_jobs", "bash_jobs", "write_file", "edit_file",
                                     "checkpoint", "todo")
                    or spec.get("name") in ("bash", "powershell", "cmd")
                    and "background" in spec.get("parameters", {}).get("properties", {})):
                # * Strict mode would require every property and drop the optional ones.
                tools.append({**spec, "strict": False})
            else:
                tools.append(spec)
        body: dict[str, Any] = {
            "model": deployment(cfg["model"], cfg.get("accounts")),
            "instructions": agent.prompt, "input": items, "tools": tools,
            "parallel_tool_calls": bool(cfg.get("parallel_tool_calls", True)),
            "reasoning": {"effort": effort},
            "store": False, "include": ["reasoning.encrypted_content"],
            "stream": bool(cfg.get("stream", True)) or plan,       # a ChatGPT sign-in requires streaming
        }
        if cfg.get("service_tier") is not None:
            body["service_tier"] = cfg["service_tier"]
        if cfg.get("reasoning_summary"):
            body["reasoning"]["summary"] = cfg["reasoning_summary"]
        if cfg.get("prompt_cache_key", True):
            body["prompt_cache_key"] = agent.meta["session_id"]
        if cfg.get("max_output_tokens") and not plan:            # rejected with a ChatGPT sign-in
            body["max_output_tokens"] = int(cfg["max_output_tokens"])
        return body

    def send(self, agent: Any, token: str | None, kind: str) -> dict[str, Any]:
        cfg = agent.cfg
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
                return self.send_ws(agent, url, headers, body)
            except ws.HandshakeError as exc:
                if exc.status in (401, 429) or exc.status >= 500:
                    raise HTTPStatusError(exc.status, exc.body, _retry_after(exc.headers)) from None
                agent.fallback_http(f"WebSocket mode refused (HTTP {exc.status}).")
            except (ws.Closed, OSError, TimeoutError) as exc:
                agent._check_cancel()
                # Corporate proxies or firewalls often block WebSocket upgrades or direct TCP; fall back to HTTP SSE.
                agent.fallback_http(f"WebSocket connection failed ({exc}).")
        agent._last_transport = "http"
        agent._response_started = False
        out = _post(agent, url, headers, body, lambda resp: read_stream(resp, agent._on_stream))
        # read_stream returns only a completed or incomplete response; a service that ignored "stream" (or a JSON
        # route) answers with one object, which must be one too.
        return check_json_reply(out, lambda d: d.get("status") in ("completed", "incomplete")
                                and isinstance(d.get("output", []), list))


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
            state: dict[str, Any] = {"current": None, "pending": [], "accepted": [], "early": [], "open": True}

            def send_steer(text: str) -> bool:        # with the lock held
                try:
                    ws.send_json({"type": "response.steer", "previous_response_id": state["current"], "input": text})
                except Exception:  # noqa: BLE001  -- not steered: it waits in the inbox for the next call
                    return False
                state["pending"].append(text)
                return True

            def steer(text: str) -> bool:
                with lock:
                    if not state["open"]:
                        return False
                    if state["current"] is None:      # before the response has an id: sent as soon as it has one
                        state["early"].append(text)
                        return True
                    return send_steer(text)

            output: list[dict[str, Any]] = []
            consumed: list[str] = []
            items: list[tuple[int, dict[str, Any]]] = []
            last: dict[str, Any] | None = None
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
                                state["accepted"].append(state["pending"].pop(0))
                    elif kind == "response.steer.failed":
                        with lock:
                            if state["pending"]:
                                state["pending"].pop(0)
                    else:
                        if kind == "response.created":
                            with lock:
                                if state["current"] is not None:      # a continuation: it carries what was steered in
                                    output.extend(self.user([{"type": "input_text", "text": t}])
                                                  for t in state["accepted"])
                                    consumed.extend(state["accepted"])
                                    state["accepted"] = []
                                state["current"] = (d.get("response") or {}).get("id")
                                early, state["early"] = state["early"], []
                                for text in early:
                                    send_steer(text)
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
                                agent.account(last)               # an earlier response of the chain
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
                            if calls or not (state["pending"] or state["accepted"]):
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
        result["_steered"] = consumed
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


class _TrackedNetStream:
    """Wraps an httpcore NetworkStream so raw and TLS-upgraded sockets are registered for cancel()."""

    def __init__(self, inner: Any, track: Callable[[Any], Any], guard: Callable[[bool], None] | None) -> None:
        self._inner = inner
        self._track = track
        self._guard = guard
        sock = getattr(inner, "_sock", None)
        if sock is None and hasattr(inner, "get_extra_info"):
            sock = inner.get_extra_info("socket")
        track(sock)

    def start_tls(self, *args: Any, **kwargs: Any) -> Any:
        return _TrackedNetStream(self._inner.start_tls(*args, **kwargs), self._track, self._guard)

    def write(self, buffer: bytes, *args: Any, **kwargs: Any) -> Any:
        if self._guard is not None:
            self._guard(not buffer.startswith(b"CONNECT "))
        return self._inner.write(buffer, *args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _hook_httpx_sockets(client: Any, tracker: _SocketTracker) -> None:
    http_client = getattr(client, "_client", None)
    if http_client is None:
        return
    transports = [getattr(http_client, "_transport", None)]
    mounts = getattr(http_client, "_mounts", None)
    if isinstance(mounts, dict):
        transports.extend(mounts.values())
    seen: set[int] = set()
    guard = getattr(tracker.agent, "before_dispatch", None)
    for transport in transports:
        backend = getattr(getattr(transport, "_pool", None), "_network_backend", None)
        if backend is None or id(backend) in seen or not hasattr(backend, "connect_tcp"):
            continue
        seen.add(id(backend))
        orig = backend.connect_tcp

        def connect_tcp(*args: Any, _orig: Any = orig, **kwargs: Any) -> Any:
            return _TrackedNetStream(_orig(*args, **kwargs), tracker.track, guard)

        backend.connect_tcp = connect_tcp


def _post(agent: Any, url: str, headers: dict[str, str], body: dict[str, Any], read_stream: Any) -> dict[str, Any]:
    """POST a JSON body; read a stream when one was asked for (the ChatGPT route sends no Content-Type), else JSON."""
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), method="POST", headers=headers)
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
                    return json.loads(resp.read().decode("utf-8"))
                finally:
                    agent._resp = None
    except urllib.error.HTTPError as exc:
        raise HTTPStatusError(exc.code, exc.read().decode("utf-8", "replace"), _retry_after(exc.headers)) from None


# ----------------------------------------------------------------------------------------------------------------- #
_INTERLEAVED_HOSTS = ("deepseek.com", "moonshot.ai", "moonshot.cn", "kimi.ai", "kimi.com", "bigmodel.cn", "z.ai",
                      "minimax.io", "minimax.cn", "minimaxi.com", "aliyuncs.com", "qwencloud.com")
_INTERLEAVED_RE = re.compile(
    r"^(?:deepseek-(?:reasoner|r\d|v3\.2|v[4-9]|flash)|kimi-k[2-9]|glm-(?:4\.[5-9]|[5-9])|"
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
                  or bool(re.match(r"^(?:deepseek-(?:reasoner|r\d|v[4-9])|kimi-k[2-9]|glm-)", slug)))
    if setting in (True, "on", "true", "always"):
        return True, fill_empty
    if setting in (False, "off", "false", "never"):
        return False, False
    return interleaved or "openrouter.ai" in host, fill_empty


def _chat_effort(effort: Any, host: str, slug: str) -> dict[str, Any]:
    """Use the provider's field names without changing effort levels. `request_extra` overrides these fields."""
    if not effort:
        return {}
    eff = str(effort)
    off = eff in ("none", "off")
    if "openrouter.ai" in host:
        return {"reasoning": {"effort": "none" if off else eff}}
    if host.endswith(".mistral.ai") and slug.startswith("deepseek-v4"):
        # Hosted DeepSeek takes Mistral's effort field, not the native DeepSeek thinking toggle.
        return {"reasoning_effort": "none" if off else eff}
    if host.endswith("deepseek.com") or slug.startswith(("deepseek-reasoner", "deepseek-v3.2", "deepseek-v4")):
        if off:
            return {"thinking": {"type": "disabled"}}
        out: dict[str, Any] = {"thinking": {"type": "enabled"}}
        if slug.startswith(("deepseek-v4", "deepseek-flash")):
            out["reasoning_effort"] = eff
        return out
    if host.endswith(("moonshot.ai", "moonshot.cn", "kimi.ai", "kimi.com")) or slug.startswith(("kimi-k2", "kimi-k3")):
        if slug.startswith("kimi-k3"):
            return {} if off else {"reasoning_effort": eff}
        if slug.startswith("kimi-k2.7"):
            return {"thinking": {"type": "enabled"}}
        if slug.startswith(("kimi-k2.5", "kimi-k2.6")):
            return {"thinking": {"type": "disabled" if off else "enabled"}}
        return {}
    if host.endswith(("bigmodel.cn", "z.ai")) or slug.startswith(("glm-4.5", "glm-4.6", "glm-4.7", "glm-5")):
        if re.match(r"glm-(?:5\.[3-9]|[6-9])", slug):     # GLM-5.3 and later always think; disabled -> error
            return {"thinking": {"type": "enabled"}} if off else {"thinking": {"type": "enabled"},
                                                                  "reasoning_effort": eff}
        if slug.startswith("glm-5.2") and not off:
            return {"thinking": {"type": "enabled"}, "reasoning_effort": eff}
        return {"thinking": {"type": "disabled" if off else "enabled"}}
    if slug == "minimax-m4" and host in ("api.minimax.io", "api.minimax.cn", "api.minimaxi.com"):
        # M4 always reasons adaptively; off/none are not valid effort values.
        return {"reasoning_effort": eff} if eff in ("low", "medium", "high", "xhigh", "max") else {}
    if host.endswith(("minimax.io", "minimax.cn", "minimaxi.com")) or slug.startswith(("minimax-m2", "minimax-m3")):
        if slug.startswith("minimax-m3.1"):                # always thinks, low to max; disabled/none -> 400
            return {} if off else {"reasoning_effort": eff}
        if slug.startswith("minimax-m3"):
            return {"thinking": {"type": "disabled" if off else "adaptive"}}
        return {}                                              # MiniMax-M2.x always thinks
    if host.endswith(("aliyuncs.com", "qwencloud.com")):
        if off:
            return {"enable_thinking": False}
        qwen_out: dict[str, Any] = {"enable_thinking": True}
        if slug.startswith(("qwen3.8", "qwen4")):
            qwen_out["reasoning_effort"] = eff
        return qwen_out
    if host.endswith("mistral.ai") or slug.startswith(("mistral-large-4", "mistral-medium-26", "mistral-medium-3")):
        if slug.startswith("mistral-large-4"):
            return {} if off else {"reasoning_effort": eff}
        if slug.startswith(("mistral-medium-26", "mistral-medium-3")):
            return {"reasoning_effort": "none" if off else eff}
        return {}
    if host.endswith("groq.com") and slug.startswith(("gpt-oss", "qwen3")):
        if off:
            return {"reasoning_effort": "none"} if slug.startswith("qwen3") else {}
        return {"reasoning_effort": eff}
    if ("generativelanguage.googleapis.com" in host or slug.startswith(("gemini-2.5", "gemini-3", "gemini-4",
                                                                         "o1", "o3", "o4", "gpt-5", "gpt-6",
                                                                         "grok-3-mini", "grok-4", "qwen3", "qwen4"))):
        if off and "generativelanguage.googleapis.com" in host:
            return {}
        return {"reasoning_effort": eff}
    return {}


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
        todo_fields = []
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
            if invoke[1] == "todo":
                # * Preserve repeated parameters and nested keys for the agent's duplicate-field check.
                field = raw_json if raw_json is not None else json.dumps(value)
                todo_fields.append(f"{json.dumps(parameter[1])}: {field}")
            else:
                arguments[parameter[1]] = value
            pos = end.end()
        close = _DSML_INVOKE_END.match(block, pos)
        if not close:
            return []
        pos = close.end()
        try:
            encoded = "{" + ", ".join(todo_fields) + "}" if invoke[1] == "todo" else json.dumps(arguments)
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
        calls = [{"call_id": c.get("id"), "name": (c.get("function") or {}).get("name"),
                  "arguments": (c.get("function") or {}).get("arguments") or "{}"} for c in msg.get("tool_calls") or []]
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
                if Anthropic.valid_image_source(source):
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

    def history(self, cfg: dict[str, Any], items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Prepare the transcript using the request's reasoning policy."""
        host, _, slug = _chat_target(cfg.get("api_base"), cfg.get("model"))
        send_reasoning, fill_empty = _chat_sends_reasoning(cfg.get("send_reasoning", "auto"), host, slug, items)
        mistral = host.endswith("mistral.ai") or slug.startswith(_MISTRAL_MODELS)
        id_map: dict[str, str] = {}
        messages: list[dict[str, Any]] = []
        for it in self.normalize_parts(items):
            role = it.get("role")
            if role == "assistant":
                m = dict(it) if send_reasoning else {
                    k: v for k, v in it.items() if k not in ("reasoning_content", "reasoning", "reasoning_details")}
                has_reasoning = bool(m.get("reasoning_content") or m.get("reasoning") or m.get("reasoning_details"))
                if not m.get("content") and not m.get("tool_calls") and not (send_reasoning and has_reasoning):
                    continue                # nothing to send (a cut-off reply); most APIs reject it
                if m.get("content") is None:
                    m["content"] = ""       # several OpenAI-compatible gateways reject null assistant content
                if send_reasoning and fill_empty and m.get("tool_calls") and "reasoning_content" not in m:
                    m["reasoning_content"] = str(m.get("reasoning") or "")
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
        host, raw, slug = _chat_target(cfg.get("api_base"), cfg.get("model"))
        messages = [{"role": "system", "content": agent.prompt}, *self.history(cfg, agent.items)]
        if "openrouter.ai" in host and ("anthropic/" in raw or slug.startswith("claude-")):
            messages = _chat_mark_anthropic_cache(messages)
        stream = bool(cfg.get("stream", True))
        body: dict[str, Any] = {"model": deployment(cfg["model"], cfg.get("accounts")), "messages": messages,
                                "tools": self.tools(agent.tools), "stream": stream}
        if stream and not getattr(agent, "_no_stream_options", False):
            body["stream_options"] = {"include_usage": True}
        if cfg.get("max_output_tokens"):
            key = "max_completion_tokens" if slug.startswith(("o1", "o3", "o4", "gpt-5", "gpt-6")) else "max_tokens"
            body[key] = int(cfg["max_output_tokens"])
        body.update(_chat_effort(cfg.get("reasoning_effort"), host, slug))
        body.update(cfg.get("request_extra") or {})            # explicit user fields always win
        if os.environ.get(ENV_DISABLE_TOOLS) == "1":
            # * Strict chat gateways reject an explicit empty tools array. Drop the keys after request_extra.
            for key in ("tools", "tool_choice", "functions", "function_call"):
                body.pop(key, None)
        return body

    def send(self, agent: Any, token: str | None, kind: str) -> dict[str, Any]:
        if not agent.cfg.get("api_base"):
            raise HTTPStatusError(400, json.dumps({"error": {"message": "openai-chat needs api_base, e.g. "
                                                             "https://openrouter.ai/api/v1"}}))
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
            # * self.body() already applies deployment() and request_extra; strip any matching gateway wrapper.
            model = _unrouted_override(body.get("model"), agent.cfg.get("accounts"))
            allow_dsml = bool(body.get("tools")) and body.get("tool_choice") != "none" and _is_deepseek_model(model)
            out = _post(agent, url, headers, body, lambda resp: self.read_stream(resp, agent, allow_dsml))
            return self.read_reply(out, agent, allow_dsml)

        body = self.body(agent)
        try:
            return post(body)
        except HTTPStatusError as exc:
            if (exc.status == 400 and "stream_options" in exc.body and body.get("stream_options")
                    and not getattr(agent, "cache_probe", False)):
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
        return {"output": out, "usage": self.usage(data.get("usage") or {}), "model": data.get("model"),
                "status": "incomplete" if choice.get("finish_reason") == "length" else "completed",
                "refusal": {"type": "refusal"} if msg.get("refusal") or choice.get("finish_reason") == "content_filter"
                else None,
                "incomplete_details": {"reason": "length"} if choice.get("finish_reason") == "length" else None}

    @staticmethod
    def usage(u: dict[str, Any], *, reported: bool = False) -> dict[str, Any]:
        details = u.get("prompt_tokens_details") or {}
        cached = int(details.get("cached_tokens") or u.get("prompt_cache_hit_tokens") or 0)
        written = int(details.get("cache_write_tokens") or 0)
        out: dict[str, Any] = {
            "input_tokens": int(u.get("prompt_tokens") or 0),
            "input_tokens_details": {"cached_tokens": cached, "cache_write_tokens": written},
            "output_tokens": int(u.get("completion_tokens") or 0),
            "output_tokens_details": {"reasoning_tokens": int(
                (u.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0)},
        }
        amount = usd_amount(u.get("cost"))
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
        for _event, data in iter_sse(lines):
            if data.strip() == "[DONE]":
                done = True
                break
            try:
                chunk = json.loads(data)
            except json.JSONDecodeError:
                continue
            if side_usage is not None and isinstance(chunk.get("usage"), dict):
                side_usage(self.usage(chunk["usage"], reported=True))
            if chunk.get("error"):
                _raise_chat_top(chunk["error"], chunk.get("choices"))
            for choice in chunk.get("choices") or []:
                failure = _chat_choice_failure(choice)
                if failure is not None:   # * before this delta can become a turn
                    raise StreamFailure(failure["code"], json.dumps({"error": failure}))
            model = chunk.get("model") or model
            if chunk.get("usage"):
                usage = chunk["usage"]
                if getattr(agent, "cache_probe", False):
                    agent.probe_usage(self.usage(usage))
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
        return {"output": msg, "usage": self.usage(usage), "model": model,
                "status": "incomplete" if finish == "length" else "completed",
                "refusal": {"type": "refusal"} if refused or finish == "content_filter" else None,
                "incomplete_details": {"reason": "length"} if finish == "length" else None}

# ----------------------------------------------------------------------------------------------------------------- #
# Claude: adaptive thinking without block_binding (thinking blocks are kept with their signatures, and an edited
# transcript keeps them as it keeps reasoning items on GPT), the model's maximum output, harness notes as
# mid-conversation system messages, and prompt-cache breakpoints where the last requests ended. A response that a
# safety classifier stops ends the turn (agent.handle_refusal); it is never retried on another model.
MAX_TOKENS = 128000                    # max_output_tokens null = the model's maximum
CACHE_BREAKPOINTS = 4                  # the API's limit per request, the top-level automatic breakpoint included
# Models that take mid-conversation system messages; the others get harness notes as user text.
SYSTEM_MESSAGES = ("claude-opus-5-5", "claude-opus-5", "claude-opus-4-8", "claude-sonnet-5-5", "claude-haiku-5-5",
                   "claude-fable-5-2", "claude-fable-5-1", "claude-fable-5", "claude-mythos")


def claude_name(model: Any) -> str:
    """The Claude model name inside a gateway's (my-gateway-claude-opus-5-5 -> claude-opus-5-5)."""
    name = str(model or "")
    i = name.find("claude-")
    return name[i:] if i >= 0 else name


def _account_route(model: Any, accounts: Any) -> tuple[str, str, str] | None:
    name = str(model or "")
    for prefix, account in (accounts or {}).items() if isinstance(accounts, dict) else ():
        if prefix and account and name.startswith(prefix) and len(name) > len(prefix):
            return prefix, name[len(prefix):], str(account)
    return None


def _unrouted_override(model: Any, accounts: Any) -> str:
    """Strip a configured LiteLLM deployment wrapper from the final wire model name."""
    name = str(model or "")
    folded = name.lower()
    for prefix, account in (accounts or {}).items() if isinstance(accounts, dict) else ():
        if not isinstance(prefix, str) or not prefix.rstrip("-") or not account:
            continue
        head = f"{prefix.rstrip('-')}/"
        tail = f"@{account}"
        if folded.startswith(head.lower()) and folded.endswith(tail.lower()) and len(name) > len(head) + len(tail):
            return name[len(head):-len(tail)]
    return name


def deployment(model: Any, accounts: Any) -> str:
    """The name a request carries for *model*. *accounts* (config "accounts") maps a gateway prefix to one account
    behind it; LiteLLM names that deployment <prefix without its dash>/<model>@<account>:
    {"gw-": "team-a"} sends gw-gpt-6-astra as gw/gpt-6-astra@team-a. Everything else (display, price,
    context window) keeps the configured name; a model under no listed prefix goes as it is."""
    route = _account_route(model, accounts)
    if route is None:
        return str(model or "")
    prefix, target, account = route
    return f"{prefix.rstrip('-')}/{target}@{account}"


def takes_system(model: str) -> bool:
    name = claude_name(model).lower()
    return name.startswith(SYSTEM_MESSAGES) or bool(
        re.match(r"^claude-(?:opus|sonnet|haiku|fable)-(?:[6-9]|\d{2,})", name)
    )


NO_ADAPTIVE_THINKING = ("claude-haiku-4-5", "claude-sonnet-4-5", "claude-opus-4-5", "claude-opus-4-1", "claude-opus-4-0",
                        "claude-sonnet-4-0", "claude-3")


VERTEX = re.compile(r"(?P<root>https?://[^/]+/v1)/projects/(?P<project>[^/]+)/locations/(?P<location>[^/]+)/?")


def anthropic_client(api_key: str, base_url: str, max_retries: int = 0, timeout: float = 300,
                     google: bool = False, *, follow_redirects: bool = True) -> Any:
    """An SDK client. Loopback addresses (a local gateway, a test double) never go through a proxy: the SDK mounts the
    system proxy for every host, and unlike urllib it ignores the macOS proxy exception list, so 127.0.0.1 would be
    sent to the proxy. A mount of None is httpx's own "no proxy" rule (the same one NO_PROXY produces).

    *google*: *api_key* is a Google access token and *base_url* a Vertex AI location
    (https://aiplatform.googleapis.com/v1/projects/<project>/locations/<location>); the SDK's Vertex client puts
    the model in the path and the API version in the body."""
    import anthropic
    kwargs: dict[str, Any] = {"base_url": base_url, "max_retries": max_retries, "timeout": timeout}
    mounts = {}
    if urllib.parse.urlsplit(base_url).hostname in ("127.0.0.1", "localhost", "::1"):
        mounts = {"all://127.0.0.1": None, "all://localhost": None, "all://[::1]": None}
    if mounts or not follow_redirects:
        kwargs["http_client"] = anthropic.DefaultHttpxClient(mounts=mounts, follow_redirects=follow_redirects)
    vertex = VERTEX.fullmatch(base_url) if google else None
    if google and not vertex:
        raise ValueError(f"{base_url} is not a Vertex AI address like "
                         "https://aiplatform.googleapis.com/v1/projects/<project>/locations/global")
    if vertex:
        return anthropic.AnthropicVertex(access_token=api_key, project_id=vertex["project"],
                                         region=vertex["location"], **{**kwargs, "base_url": vertex["root"]})
    return anthropic.Anthropic(api_key=api_key, **kwargs)


class Anthropic:
    """Claude through the Messages API, using the official `anthropic` SDK. The transcript is the `messages` list
    (assistant turns are kept exactly as returned, thinking blocks and signatures included)."""

    name = ANTHROPIC
    api_base = "https://api.anthropic.com"
    api_key_env = "ANTHROPIC_API_KEY"
    image_part = "an image block"

    def user(self, parts: list[dict[str, Any]]) -> dict[str, Any]:
        content = []
        for p in parts:
            if p.get("type") == "input_image" and _data_url(str(p.get("image_url", ""))):
                media, data = _data_url(str(p["image_url"]))  # type: ignore[misc]
                content.append({"type": "image", "source": {"type": "base64", "media_type": media, "data": data}})
            else:
                content.append({"type": "text", "text": p.get("text", "")})
        return {"role": "user", "content": content}

    def note(self, text: str) -> dict[str, Any]:
        # A text block after the tool results, earlier copies left in place: append-only, so later thinking stays valid.
        return {"role": "user", "content": [{"type": "text", "text": text}]}

    def add_note(self, agent: Any, text: str) -> None:
        """A mid-conversation system message where the model takes one: only after a user message (one right after a
        system message is merged into it). Anywhere else the note is user text."""
        items = agent.items
        last = items[-1] if items else {}
        system = takes_system(agent.cfg["model"])
        if system and last.get("role") == "system" and isinstance(last.get("content"), str):
            last["content"] += "\n" + text
        elif system and last.get("role") == "user":
            items.append({"role": "system", "content": text})
        else:
            items.append(self.note(text))

    def pair_calls(self, items: list[dict[str, Any]], text: str) -> int:
        """Missing results go in a user message right after their assistant message. On the wire it is joined with
        the results that follow (joined_results), and the API merges it with a user message after it, so the
        tool_result blocks come first, as they must."""
        missing = set(self.open_calls(items))
        added = 0
        i = 0
        while i < len(items):
            content = items[i].get("content")
            ids = [b.get("id") for b in content if isinstance(b, dict) and b.get("type") == "tool_use"] \
                if items[i].get("role") == "assistant" and isinstance(content, list) else []
            blocks = [{"type": "tool_result", "tool_use_id": t, "content": text, "is_error": True}
                      for t in ids if t in missing]
            if blocks:
                items.insert(i + 1, {"role": "user", "content": blocks})
                added += len(blocks)
                i += 1
            i += 1
        return added

    @staticmethod
    def cache_points(ends: list[int], messages: list[dict[str, Any]]) -> list[int]:
        """Messages that get an explicit prompt-cache breakpoint: where each of the last three requests ended.

        The top-level automatic breakpoint caches every request whole, but a read only finds an entry written at an
        earlier breakpoint within about 20 blocks. When the transcript is edited near its end (the model swapping images
        in and out through transcript.json), the last request's entry no longer matches and the edit is usually
        further back than that, so the whole prefix would be written again at the cache-write price. A breakpoint
        where each earlier request ended leaves an entry from before the edit. Breakpoints already in the transcript
        count against the API's limit."""
        def cacheable(m: dict[str, Any]) -> bool:
            c = m.get("content")
            if m.get("role") not in ("user", "assistant") or not isinstance(c, list) or not c:
                return False
            last = c[-1]
            return (isinstance(last, dict) and last.get("type") not in ("thinking", "redacted_thinking")
                    and not (last.get("type") == "text" and not last.get("text")) and "cache_control" not in last)
        used = sum(1 for m in messages if isinstance(m.get("content"), list)
                   for b in m["content"] if isinstance(b, dict) and "cache_control" in b)
        points: list[int] = []
        for end in sorted(set(ends), reverse=True):
            if len(points) >= CACHE_BREAKPOINTS - 1 - used:
                break
            i = min(end - 1, len(messages) - 2)       # the final message has the automatic breakpoint
            while i >= 0 and not cacheable(messages[i]):
                i -= 1
            if i >= 0 and i not in points:
                points.append(i)
        return sorted(points)

    def tool_result(self, call_id: str, output: str) -> dict[str, Any]:
        return {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call_id, "content": output}]}

    @staticmethod
    def clean_block(block: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in block.items() if v is not None}

    def digest(self, resp: dict[str, Any], keep_reasoning: bool = True) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
        blocks = [self.clean_block(b) for b in resp.get("output") or []
                  if keep_reasoning or b.get("type") not in ("thinking", "redacted_thinking")]
        text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
        calls = []
        stop = resp.get("stop_reason")
        for b in blocks:
            if b.get("type") == "tool_use":
                cut = stop in ("max_tokens", "refusal") or (
                    stop == "model_context_window_exceeded"
                    and b.get("name") in ("write_file", "edit_file", "checkpoint", "todo"))
                raw = None
                if not cut and b.get("name") == "todo" and isinstance(b.get("id"), str):
                    raw = resp.get("_todo_arguments", {}).get(b["id"])
                calls.append({"call_id": b.get("id"), "name": b.get("name"),
                              "arguments": raw or json.dumps(b.get("input")),
                              "invalid": "the response was cut off before this call was complete; it was not run"
                              if cut else None})
        return ([{"role": "assistant", "content": blocks}] if blocks else []), calls, text

    def open_calls(self, items: list[dict[str, Any]]) -> list[str]:
        answered = {b.get("tool_use_id") for i in items if i.get("role") == "user" and isinstance(i.get("content"), list)
                    for b in i["content"] if isinstance(b, dict) and b.get("type") == "tool_result"}
        return [b.get("id") for i in items if i.get("role") == "assistant" and isinstance(i.get("content"), list)
                for b in i["content"] if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("id") not in answered]

    def strip_images(self, items: list[dict[str, Any]]) -> int:
        removed = 0

        def clean(content: list[Any]) -> list[Any]:
            nonlocal removed
            out = []
            for b in content:
                if isinstance(b, dict) and b.get("type") == "image":
                    removed += 1
                    out.append({"type": "text", "text": IMAGE_REMOVED})
                elif isinstance(b, dict) and b.get("type") == "tool_result" and isinstance(b.get("content"), list):
                    out.append({**b, "content": clean(b["content"])})
                else:
                    out.append(b)
            return out

        for it in items:
            if isinstance(it.get("content"), list):
                it["content"] = clean(it["content"])
        return removed

    def strip_reasoning(self, items: list[dict[str, Any]]) -> int:
        removed = 0
        for it in items:
            if it.get("role") == "assistant" and isinstance(it.get("content"), list):
                kept = [b for b in it["content"] if not (isinstance(b, dict) and b.get("type") in ("thinking", "redacted_thinking"))]
                removed += len(it["content"]) - len(kept)
                it["content"] = kept
        return removed

    @staticmethod
    def sendable(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """What of the transcript can go out; the transcript itself keeps everything. The API rejects a thinking block
        without its signature (a reply cut off mid-thinking), redacted thinking without data and an empty text block,
        and a message left with no content; any of them would fail every later request of the session."""
        def ok(b: Any) -> bool:
            if not isinstance(b, dict):
                return True
            kind = b.get("type")
            if kind == "thinking":
                return bool(b.get("signature"))
            if kind == "redacted_thinking":
                return bool(b.get("data"))
            if kind == "text":
                return bool(b.get("text"))
            return True
        out = []
        for m in items:
            c = m.get("content")
            if isinstance(c, list):
                kept = [b for b in c if ok(b)]
                if not kept:
                    continue
                m = m if len(kept) == len(c) else {**m, "content": kept}
            elif not c:
                continue
            out.append(m)
        return out

    @staticmethod
    def joined_results(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Consecutive user messages made only of tool results go out as one; the transcript keeps one per result.
        Anthropic's API joins them itself. An Anthropic-compatible endpoint that does not finds the later results of
        parallel calls missing from the message after the calls and refuses every request of the session."""
        def results(m: dict[str, Any]) -> bool:
            c = m.get("content")
            return (m.get("role") == "user" and isinstance(c, list) and bool(c)
                    and all(isinstance(b, dict) and b.get("type") == "tool_result" for b in c))
        out: list[dict[str, Any]] = []
        for m in messages:
            if out and results(m) and results(out[-1]):
                out[-1] = {**out[-1], "content": out[-1]["content"] + m["content"]}
            else:
                out.append(m)
        return out

    def tools(self, specs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        # Streamed requests: tool inputs (patches can be long) stream as generated; they are validated before running.
        return [{"name": t["name"], "description": t["description"], "input_schema": t["parameters"],
                 "eager_input_streaming": True} for t in specs]

    @staticmethod
    def valid_image_source(source: Any) -> bool:
        """Check the source schema, not the payload: existing API-native images must keep their bytes and URLs."""
        if not isinstance(source, dict):
            return False
        if source.get("type") == "url":
            return isinstance(source.get("url"), str) and bool(source["url"])
        return (source.get("type") == "base64"
                and source.get("media_type") in ("image/png", "image/jpeg", "image/gif", "image/webp")
                and isinstance(source.get("data"), str) and bool(source["data"]))

    def materialize_images(self, items: list[dict[str, Any]], workdir: str) -> list[dict[str, Any]]:
        """Resolve local image blocks only on the wire, so a bad attachment cannot poison later turns."""
        def image(block: dict[str, Any]) -> dict[str, Any]:
            if self.valid_image_source(block.get("source")):
                return block
            cache = {"cache_control": block["cache_control"]} if "cache_control" in block else {}

            def unavailable(reason: str) -> dict[str, Any]:
                return {"type": "text", "text": "[harness] image not sent: " + reason, **cache}

            raw = block.get("path")
            if not isinstance(raw, str) or not raw:
                return unavailable("missing or invalid source and no local image path.")
            if "\x00" in raw:
                return unavailable("local image path contains a NUL byte.")
            try:
                path = Path(raw).expanduser()
                if not path.is_absolute():
                    path = Path(workdir) / path
                # Pipes and devices can block a model call indefinitely; only regular files are attachments.
                if not path.is_file():
                    return unavailable(f"{raw!r} does not exist or is not a regular file.")
                with path.open("rb") as f:
                    head = f.read(12)
                    mime = image_mime(head)
                    if not mime:
                        return unavailable(f"{raw!r} is not a supported PNG, JPEG, GIF or WEBP image.")
                    data = head + f.read()
            except (OSError, ValueError, RuntimeError) as exc:
                return unavailable(f"could not read {raw!r}: {exc}")
            return {"type": "image", "source": {"type": "base64", "media_type": mime,
                                               "data": base64.b64encode(data).decode("ascii")}, **cache}

        def content(blocks: list[Any]) -> list[Any]:
            out = []
            for b in blocks:
                if isinstance(b, dict) and b.get("type") == "image":
                    out.append(image(b))
                elif isinstance(b, dict) and b.get("type") == "tool_result" and isinstance(b.get("content"), list):
                    out.append({**b, "content": content(b["content"])})
                else:
                    out.append(b)
            return out

        return [{**m, "content": content(m["content"])} if isinstance(m.get("content"), list) else m for m in items]

    def params(self, agent: Any) -> dict[str, Any]:
        cfg = agent.cfg
        model = cfg["model"]
        old = claude_name(model).startswith(NO_ADAPTIVE_THINKING)
        max_tokens = int(cfg.get("max_output_tokens") or (64000 if old else MAX_TOKENS))
        messages = self.materialize_images(self.joined_results(self.sendable(agent.items)),
                                           cfg.get("workdir") or "/app")
        system = takes_system(model)
        # A system message must precede an assistant message or end the list. One that does not (the person's next
        # message, or an item the model appended to its transcript, follows it), and every one on a model that takes
        # none, goes as user text on the wire; the transcript keeps it as it is.
        messages = [dict(m, role="user") if m.get("role") == "system" and not (
            system and (i + 1 == len(messages) or messages[i + 1].get("role") == "assistant")) else m
            for i, m in enumerate(messages)]
        params: dict[str, Any] = {
            "model": deployment(model, cfg.get("accounts")), "max_tokens": max_tokens, "system": agent.prompt, "messages": messages,
            "tools": self.tools(agent.tools), "cache_control": {"type": "ephemeral"},
        }
        if getattr(agent, "cache_probe", False):
            params.pop("cache_control")
            params["system"] = [{"type": "text", "text": agent.prompt, "cache_control": {"type": "ephemeral"}}]
        effort = str(cfg.get("reasoning_effort") or "medium")
        if not old and effort in ("none", "off"):    # Claude has no "none" effort: thinking is turned off instead
            params["thinking"] = {"type": "disabled"}
        elif not old:
            thinking: dict[str, Any] = {"type": "adaptive"}
            if cfg.get("reasoning_summary"):
                thinking["display"] = "summarized"
            params["thinking"] = thinking
            params["output_config"] = {"effort": effort}
        if not cfg.get("parallel_tool_calls", True):
            params["tool_choice"] = {"type": "auto", "disable_parallel_tool_use": True}
        if os.environ.get(ENV_DISABLE_TOOLS) == "1":
            # * Omitted tools mean no new calls, including when parallel calls are already off. History stays as it is.
            params.pop("tools", None)
            params.pop("tool_choice", None)
        return params

    def send(self, agent: Any, token: str | None, kind: str) -> dict[str, Any]:
        return self.send_wire(agent, token)

    def send_wire(self, agent: Any, token: str | None, wire: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            import anthropic
        except ImportError:
            raise HTTPStatusError(400, json.dumps({"error": {"message": "the Anthropic provider needs the anthropic "
                                                             "package: pip install anthropic"}})) from None
        if not token:
            env = key_env(agent.cfg, self)
            need = f"set {env}" if env else 'name the variable that holds the key for this address ("api_key_env")'
            raise HTTPStatusError(401, json.dumps({"error": {"type": "authentication_error", "message": need}}))
        probing = getattr(agent, "cache_probe", False)
        base = str(agent.cfg.get("api_base") or self.api_base)
        side_request = getattr(agent, "before_dispatch", None) is not None
        client = anthropic_client(token, base,
                                  timeout=response_timeout(agent), google=agent.cfg.get("auth") == "google",
                                  **({"follow_redirects": False} if probing or side_request else {}))
        message_count = None
        try:
            if wire is None:
                params = self.params(agent)
                points = self.cache_points(agent.request_ends, params["messages"])
                agent.sending(params, "messages", points)
                wire = ({**params, "messages": mark_cache_points(params["messages"], points)}
                        if points else params)
                message_count = len(params["messages"])
                capture = getattr(agent, "capture_keepalive", None)
                if capture is not None:
                    capture(wire, base, {})
            with _SocketTracker(agent) as tracker:
                _hook_httpx_sockets(client, tracker)
                if probing:
                    agent.probe_sending()
                with client.beta.messages.stream(**wire) as stream:
                    agent._response_started = True
                    agent._resp = stream
                    try:
                        kinds: dict[int, str] = {}
                        todo_inputs: dict[int, tuple[str, list[str]]] = {}
                        usage: dict[str, Any] = {}
                        # * The SDK filters pings, so only reply events reset the timer.
                        with _StallWatch(tracker, stall_timeout(agent)) as watch:
                            for event in stream:
                                watch.data()
                                if side_request and event.type in ("message_start", "message_delta"):
                                    snapshot = event.message.usage if event.type == "message_start" else event.usage
                                    if snapshot is not None:
                                        usage.update({key: value for key, value in snapshot.to_dict().items()
                                                      if value is not None})
                                        agent.keepalive_usage(self.usage(usage, reported=True))
                                # * The SDK collapses duplicate keys before the agent can validate todo input.
                                if event.type == "content_block_start":
                                    block = event.content_block
                                    if block.type == "tool_use" and block.name == "todo":
                                        call_id = getattr(block, "id", None)
                                        if isinstance(call_id, str) and call_id:
                                            todo_inputs[event.index] = (call_id, [])
                                elif event.type == "content_block_delta" and event.delta.type == "input_json_delta":
                                    if event.index in todo_inputs:
                                        todo_inputs[event.index][1].append(event.delta.partial_json)
                                self.relay(agent, event, kinds)
                            watch.ended()
                        msg = stream.get_final_message()
                    except ValueError as exc:
                        # * The SDK embeds the raw tool input in this parse error, before argument validation.
                        if not str(exc).startswith("Unable to parse tool parameter JSON from model"):
                            raise
                        raise InvalidToolJSON() from None
                    finally:
                        agent._resp = None
        except anthropic.APIStatusError as exc:
            body = json.dumps(exc.body) if isinstance(exc.body, (dict, list)) else str(exc.body or exc.message)
            raise HTTPStatusError(exc.status_code, body, _retry_after(getattr(exc.response, "headers", None))) from None
        except anthropic.APITimeoutError:
            agent._check_cancel()
            raise TimeoutError("the Anthropic API timed out") from None
        except anthropic.APIConnectionError as exc:
            agent._check_cancel()
            cause = f" ({exc.__cause__})" if exc.__cause__ else ""     # "Connection refused" is said only there
            raise ConnectionError(f"Anthropic API connection failed: {exc}{cause}") from None
        except Exception:
            agent._check_cancel()                 # a stream closed by cancel() surfaces as some transport error
            raise
        finally:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass
        data = msg.to_dict()
        if not data.get("stop_reason"):
            # The SDK assembles whatever arrived: a stream cut before message_delta/message_stop (a dropped connection,
            # a proxy that closes cleanly on an upstream failure) yields a message with no stop reason, often a thinking
            # block without its signature. It is not a reply; retry rather than keep it.
            agent._check_cancel()
            raise StreamInterrupted("the stream ended before message_stop (no stop_reason)")
        if message_count is not None:
            agent.request_ends = (agent.request_ends + [message_count])[-3:]
        stop = data.get("stop_reason")
        details = {"reason": stop, **({"stop_details": data["stop_details"]} if data.get("stop_details") else {})}
        todo_arguments = {call_id: "".join(parts) for call_id, parts in todo_inputs.values() if parts}
        return {"output": data.get("content") or [], "model": data.get("model"), "stop_reason": stop,
                **({"_todo_arguments": todo_arguments} if todo_arguments else {}),
                "status": "incomplete" if stop in ("max_tokens", "model_context_window_exceeded") else "completed",
                "incomplete_details": details if stop in ("max_tokens", "refusal", "model_context_window_exceeded")
                else None,
                "refusal": (data.get("stop_details") or {"type": "refusal"}) if stop == "refusal" else None,
                "input_transformations": data.get("input_transformations"),
                "usage": self.usage(data.get("usage") or {}, reported=side_request)}

    @staticmethod
    def usage(data: dict[str, Any], *, reported: bool = False) -> dict[str, Any]:
        read = int(data.get("cache_read_input_tokens") or 0)
        written = int(data.get("cache_creation_input_tokens") or 0)
        out = {"input_tokens": int(data.get("input_tokens") or 0) + read + written,
               "input_tokens_details": {"cached_tokens": read, "cache_write_tokens": written},
               "output_tokens": int(data.get("output_tokens") or 0),
               "output_tokens_details": {"reasoning_tokens": 0}}
        if reported:
            cost = usd_amount(data.get("cost_usd"))
            if cost is None:
                cost = usd_amount(data.get("cost"))
            if cost is not None:
                out["cost_usd"] = cost
        return out

    @staticmethod
    def relay(agent: Any, event: Any, kinds: dict[int, str]) -> None:
        """Pass streamed events on in the Responses event names the display understands."""
        t = getattr(event, "type", "")
        if t == "content_block_start":
            kinds[event.index] = event.content_block.type
            if event.content_block.type == "thinking":
                agent._on_stream("response.reasoning_summary_part.added", {})
        elif t == "content_block_delta":
            d = event.delta
            if d.type == "text_delta":
                agent._on_stream("response.output_text.delta", {"delta": d.text})
            elif d.type == "thinking_delta":
                agent._on_stream("response.reasoning_summary_text.delta", {"delta": d.thinking})
            else:
                agent._check_cancel()
        elif t == "content_block_stop":
            kind = kinds.get(event.index)
            agent._on_stream("response.reasoning_summary_part.done" if kind == "thinking"
                             else "response.output_item.done", {})
        elif t == "message_stop":
            agent._on_stream("response.completed", {})
        else:
            agent._check_cancel()


class Copilot(Chat):
    """Official SDK inference, using Chat-shaped editable history and Freehand-owned tool execution."""

    name = COPILOT
    api_base = "https://api.githubcopilot.com"
    api_key_env = "COPILOT_GITHUB_TOKEN"

    def __init__(self) -> None:
        self.bridge = None

    def close(self) -> None:
        if self.bridge is not None:
            self.bridge.close()

    def send(self, agent: Any, token: str | None, kind: str) -> dict[str, Any]:
        try:
            from . import copilot
        except ImportError:
            import copilot
        cfg = agent.cfg
        if (cfg.get("gateway") or (cfg.get("api_base") or self.api_base).rstrip("/") != self.api_base
                or cfg.get("auth") not in (None, "auto") or cfg.get("request_extra")
                or cfg.get("max_output_tokens")):
            raise HTTPStatusError(400, "Copilot uses the official SDK sign-in; custom endpoints, authentication "
                                  "modes, request_extra and max_output_tokens are not supported.")
        if self.bridge is None:
            self.bridge = copilot.Bridge()
        body = {"model": cfg["model"], "prompt": agent.prompt, "items": agent.items, "tools": agent.tools,
                "effort": cfg.get("reasoning_effort")}
        agent.sending(body, "items")
        agent._last_transport = "copilot-sdk"
        agent._resp = self.bridge

        def notify(message: dict[str, Any]) -> None:
            if message.get("event"):
                agent._response_started = True
                agent._on_stream(message["event"], message.get("data") or {})
        try:
            return self.bridge.request("call", body, timeout=response_timeout(agent), notify=notify,
                                       check=agent._check_cancel)
        except copilot.CopilotError as exc:
            agent._check_cancel()
            raise HTTPStatusError(exc.status, str(exc)) from None
        finally:
            agent._resp = None


PROVIDERS = {RESPONSES: Responses, CHAT: Chat, ANTHROPIC: Anthropic, COPILOT: Copilot}


# ---- switching APIs mid-session (/model across Responses, Anthropic Messages and Chat Completions) ----------------- #
FORMAT_NAMES = {RESPONSES: "OpenAI Responses", ANTHROPIC: "Anthropic Messages", CHAT: "Chat Completions"}
_OTHER_URL_IMAGE = "[harness] an image that was not inline data was left out when the transcript changed format"
_ANTHROPIC_TOOL_ID = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


def _anthropic_id(raw: Any, mapping: dict[str, str]) -> str:
    """Anthropic rejects tool_use IDs outside `^[a-zA-Z0-9_-]{1,64}$` (Responses IDs may have `|` or >64 chars)."""
    s = str(raw or "")
    if s in mapping:
        return mapping[s]
    if _ANTHROPIC_TOOL_ID.match(s) and s not in mapping.values():
        mapping[s] = s
        return s
    stem = re.sub(r"[^a-zA-Z0-9_-]", "_", s)[:48].strip("_") or "call"
    cand = f"{stem}_{hashlib.sha256(s.encode('utf-8')).hexdigest()[:12]}"[:64]
    mapping[s] = cand
    return cand


def _plain(content: Any) -> str:
    if isinstance(content, str):
        return content
    return "".join(str(p.get("text") or "") for p in content or []
                   if isinstance(p, dict) and p.get("type") in ("text", "input_text", "output_text"))


def _anthropic_parts(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    out: list[dict[str, Any]] = []
    for p in content or []:
        t = p.get("type") if isinstance(p, dict) else None
        if t in ("input_text", "output_text", "text") and p.get("text"):
            out.append({"type": "text", "text": p["text"]})
        elif t == "refusal" and p.get("refusal"):
            out.append({"type": "text", "text": p["refusal"]})
        elif t in ("input_image", "image_url"):
            raw_url = p.get("image_url")
            url = raw_url.get("url") if isinstance(raw_url, dict) else raw_url
            data = _data_url(str(url or ""))
            out.append({"type": "image", "source": {"type": "base64", "media_type": data[0], "data": data[1]}}
                       if data else {"type": "text", "text": _OTHER_URL_IMAGE})
    return out


def to_anthropic(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A Responses transcript as Messages API messages. Encrypted reasoning only works for the model that wrote it,
    so it is left out; calls and their outputs become tool_use / tool_result blocks with valid IDs."""
    out: list[dict[str, Any]] = []
    id_map: dict[str, str] = {}

    def push(role: str, blocks: list[dict[str, Any]]) -> None:
        if not blocks:
            return
        if role == "assistant" and out and out[-1]["role"] == "assistant":
            out[-1]["content"].extend(blocks)
        else:
            out.append({"role": role, "content": list(blocks)})

    for it in items:
        t, role = it.get("type"), it.get("role")
        if t == "function_call":
            try:
                inp = json.loads(it.get("arguments") or "{}")
            except ValueError:
                inp = {}
            push("assistant", [{"type": "tool_use", "id": _anthropic_id(it.get("call_id"), id_map),
                                "name": it.get("name"), "input": inp if isinstance(inp, dict) else {}}])
        elif t == "function_call_output":
            o = it.get("output")
            push("user", [{"type": "tool_result", "tool_use_id": _anthropic_id(it.get("call_id"), id_map),
                           "content": o if isinstance(o, str) else (_anthropic_parts(o) or "")}])
        elif t == "reasoning":
            continue
        elif role in ("developer", "system"):
            out.append({"role": "system", "content": _plain(it.get("content"))})
        elif role in ("user", "assistant"):
            push(role, _anthropic_parts(it.get("content")))
    return out


def _responses_parts(blocks: list[Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for b in blocks:
        t = b.get("type") if isinstance(b, dict) else None
        if t in ("text", "input_text", "output_text") and b.get("text"):
            out.append({"type": "input_text", "text": b["text"]})
        elif t == "image":
            src = b.get("source") or {}
            out.append({"type": "input_image", "image_url": f"data:{src.get('media_type')};base64,{src.get('data')}"}
                       if src.get("type") == "base64" else {"type": "input_text", "text": _OTHER_URL_IMAGE})
        elif t == "image_url":
            raw_url = b.get("image_url")
            url = raw_url.get("url") if isinstance(raw_url, dict) else raw_url
            if url:
                out.append({"type": "input_image", "image_url": str(url)})
        elif t == "input_image" and b.get("image_url"):
            out.append({"type": "input_image", "image_url": str(b["image_url"])})
    return out


def to_responses(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A Messages API transcript as Responses items. Thinking blocks only verify for the model that wrote them, so
    they are left out; an image inside a tool result follows the output as a user message."""
    out: list[dict[str, Any]] = []
    for it in items:
        role, c = it.get("role"), it.get("content")
        if role == "system":
            out.append({"type": "message", "role": "developer", "content": [{"type": "input_text", "text": _plain(c)}]})
            continue
        blocks = [{"type": "text", "text": c}] if isinstance(c, str) else [b for b in c or [] if isinstance(b, dict)]
        if role == "assistant":
            texts: list[dict[str, Any]] = []
            for b in blocks:
                if b.get("type") == "text" and b.get("text"):
                    texts.append({"type": "output_text", "text": b["text"]})
                elif b.get("type") == "tool_use":
                    if texts:
                        out.append({"type": "message", "role": "assistant", "content": texts})
                        texts = []
                    out.append({"type": "function_call", "call_id": b.get("id"), "name": b.get("name"),
                                "arguments": json.dumps(b.get("input") or {})})
            if texts:
                out.append({"type": "message", "role": "assistant", "content": texts})
        elif role == "user":
            parts: list[dict[str, Any]] = []
            for b in blocks:
                if b.get("type") == "tool_result":
                    rc = b.get("content")
                    sub = _responses_parts(rc) if isinstance(rc, list) else []
                    text = _plain(rc) if isinstance(rc, list) else str(rc or "")
                    out.append({"type": "function_call_output", "call_id": b.get("tool_use_id"), "output": text})
                    images = [p for p in sub if p["type"] == "input_image"]
                    if images:
                        out.append({"type": "message", "role": "user", "content": images})
                else:
                    parts += _responses_parts([b])
            if parts:
                out.append({"type": "message", "role": "user", "content": parts})
    return out


def responses_to_chat(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A Responses transcript as Chat Completions messages. Encrypted reasoning is dropped."""
    out: list[dict[str, Any]] = []
    chat = Chat()
    for it in items:
        t, role = it.get("type"), it.get("role")
        if t == "reasoning":
            continue
        if t == "function_call":
            call = {"id": it.get("call_id"), "type": "function",
                    "function": {"name": it.get("name") or "", "arguments": it.get("arguments") or "{}"}}
            if out and out[-1].get("role") == "assistant":
                out[-1].setdefault("tool_calls", []).append(call)
            else:
                out.append({"role": "assistant", "content": "", "tool_calls": [call]})
        elif t == "function_call_output":
            o = it.get("output")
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
    return out


def chat_to_responses(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A Chat Completions transcript as Responses items. Vendor-specific reasoning fields are left out."""
    out: list[dict[str, Any]] = []
    for it in items:
        role, c = it.get("role"), it.get("content")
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
    return out


def convert(items: list[dict[str, Any]], src: str, dst: str) -> list[dict[str, Any]] | None:
    """*items* in the transcript format of *dst*, or None when *src* or *dst* is unknown."""
    if src == dst and src in PROVIDERS:
        return items
    to_resp = {RESPONSES: lambda x: x, ANTHROPIC: to_responses,
               CHAT: chat_to_responses, COPILOT: chat_to_responses}.get(src)
    from_resp = {RESPONSES: lambda x: x, ANTHROPIC: to_anthropic,
                 CHAT: responses_to_chat, COPILOT: responses_to_chat}.get(dst)
    return from_resp(to_resp(items)) if to_resp and from_resp else None

def get(name: str | None) -> Any:
    try:
        return PROVIDERS[name or RESPONSES]()
    except KeyError:
        raise ValueError(f"unknown provider {name!r}; choose one of {', '.join(PROVIDERS)}") from None


def key_env(cfg: dict[str, Any], provider: Any) -> str | None:
    """The variable that holds the API key of a session with this config. One the config names is used as named. The
    provider's own (OPENAI_API_KEY, ANTHROPIC_API_KEY) stands in only at the provider's own address: that key is
    that service's, and an address set for another service must name the key it is to be sent."""
    named = cfg.get("api_key_env")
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
        return _auth.Store().api_keys().get(env_name)
    except Exception:  # noqa: BLE001  (a task container without a home directory: there is nothing saved to find)
        return None

