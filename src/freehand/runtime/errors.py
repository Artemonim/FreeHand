"""Stateless API and connection error classifiers. Standard library only, Python 3.12+.

The module classifies errors by HTTP status, body and exception shape without owning retry state.
Retry delay timing and the ModelError type stay in the agent facade.
"""
from __future__ import annotations

import errno
import http.client
import json
import re
import socket
import ssl
import urllib.error
from typing import Any, Literal

try:
    from . import providers as _providers
except ImportError:
    import providers as _providers

NETWORK_ERRORS = (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException, OSError)
# * Error codes that retrying cannot fix (Sign in with ChatGPT errors-and-recovery, plus API quota exhaustion).
NON_RETRYABLE_CODES = {
    "subscription_sharing_usage_limit_exceeded", "subscription_sharing_user_not_eligible",
    "subscription_sharing_unsupported_capability", "subscription_sharing_route_not_supported",
    "subscription_sharing_invalid_user", "chatpass_v2_scope_not_authorized",
    "chatpass_v2_invalid_authorization_context", "insufficient_quota",
    "quota_exceeded", "usage_limit_reached", "billing_hard_limit_reached", "invalid_api_key",
    "authentication_error", "permission_error", "invalid_request_error", "context_length_exceeded",
    "model_not_found", "content_policy_violation",
}
USAGE_LIMIT_CODE = "subscription_sharing_usage_limit_exceeded"
LOCAL_REFUSED_TRIES = 3          # * attempts at an address on this machine that refuses, before the turn says so
OVERLOAD_SIGNALS = {"server_is_overloaded", "server_overloaded", "service_unavailable_error", "overloaded_error"}
JOURNAL_CODES = NON_RETRYABLE_CODES | OVERLOAD_SIGNALS | {
    "subscription_sharing_usage_unavailable", "payload_too_large",
    "policy_capacity", "policy_capacity_unavailable", "validation_error", "rate_limit_error", "rate_limit_exceeded",
    "server_error", "service_unavailable", "invalid_image", "invalid_image_url", "unknown_error",
}
_ERROR_TYPES = {
    "HTTPStatusError", "StreamFailure", "StreamInterrupted", "StreamStalled", "ModelError", "HandshakeError",
    "Closed", "AuthError", "NeedLogin", "JSONDecodeError", "ImageLimitError", "URLError", "TimeoutError",
    "ConnectionError", "ConnectionRefusedError", "ConnectionResetError", "ConnectionAbortedError", "BrokenPipeError",
    "SSLError", "SSLEOFError", "SSLCertVerificationError", "HTTPException", "RemoteDisconnected", "OSError",
    "InvalidUsage",
}


_CONTEXT = re.compile(
    r"\bcontext (?:length|window|size)\b.{0,160}?(?:exceed|limit|overflow|too (?:long|large))|"
    r"\bexceed(?:s|ed|ing)?\b.{0,120}?\bcontext (?:window|length|size)\b|maximum context|prompt (?:is )?too long|"
    r"(?:input|prompt|model) token (?:count|limit).{0,100}?exceed|maximum prompt length|exceeded model token limit|"
    r"reduce the length of the messages|\bcontext overflow\b|\btoo many (?:input |prompt )?tokens\b")
_BYTES = r"\b\d[\d.,]{0,24} ?(?:[kmgt]i?b|(?:kilo|mega|giga)?bytes?)\b"
_BYTE_LIMIT = re.compile(
    r"\b(?:exceed\w*|limit\w*|maximum|max|more than|at most|up to|less than)\b.{0,100}?" + _BYTES
    + "|" + _BYTES + r" (?:size )?limit\b")
_SIZE = (r"\b(?:too (?:large|big)|(?:larger|bigger) than|size exceed\w*|(?:size|byte) limit|"
         r"max(?:imum)? (?:allowed )?size)\b")
_MEDIA = r"\b(?:images?|media|multimodal|attachments?)\b"
_BODY = r"\b(?:payload|request (?:body|entity|content)|body|content length)\b"
_MEDIA_SIZE = re.compile(_MEDIA + r"(?: (?:input|url|content|file|data|size|payload|is|are|was|were)){0,4} "
                         + r"(?:exceed(?:s|ed)? (?:the )?)?" + _SIZE
                         + r"|\bmax(?:imum)? (?:total )?" + _MEDIA + r" size|" + _MEDIA + r" (?:content|data) exceed")


def request_size(exc: Any) -> Literal["media", "payload", "context"] | None:
    """Classify transport and stream errors alike. A byte limit outranks even a conflicting context code."""
    status = getattr(exc, "status", None)
    if status == 0:
        return None
    code = getattr(exc, "code", None)
    stream_code = getattr(exc, "stream_code", None)
    raw = " ".join(str(value) for value in (code, stream_code, getattr(exc, "body", "")) if value)
    text = re.sub(r"[_\s-]+", " ", raw.lower())
    byte_limit = _BYTE_LIMIT.search(text)
    if (_MEDIA_SIZE.search(text) or byte_limit and re.search(_MEDIA, text)
            or status == 413 and re.search(_MEDIA + r" (?:content|size)\b", text)):
        return "media"
    if (byte_limit or re.search(_SIZE, text) and re.search(_BODY, text)
            or re.search(_BODY + r" (?:size )?exceed", text)):
        return "payload"
    # * A token rate limit is not evidence that the prompt exceeds the context window.
    quota = re.search(r"rate limit|too many requests|throttl|\btpm\b|"
                      r"\btokens? *(?:per |/) *(?:min|minute|sec|second|hour|day)s?\b", text)
    if not quota and (_CONTEXT.search(text) or "context_length" in (code, stream_code, raw.strip().lower())):
        return "context"
    # * Generic request size can refer to tokens rather than transport bytes.
    if re.search(r"\brequest size\b", text) and re.search(_SIZE, text):
        return "payload"
    return "payload" if status == 413 or code in (413, "413") or stream_code in (413, "413") else None


def _journal_code(exc: BaseException) -> str | None:
    # * Provider codes and types are arbitrary input. Prefer a known terminal signal even if another
    # * field reports overload, and never derive a code from the message or a nested diagnostic string.
    candidates = [getattr(exc, "code", None)]
    body = getattr(exc, "body", None)
    if isinstance(body, str):
        try:
            data = json.loads(body)
        except (ValueError, RecursionError):
            data = None
        if isinstance(data, dict):
            error = data.get("error")
            if isinstance(error, dict):
                candidates.extend((error.get("code"), error.get("type")))
            else:
                candidates.append(error)
            candidates.extend((data.get("code"), data.get("type")))
    codes = [code for code in candidates if isinstance(code, str) and code in JOURNAL_CODES]
    if USAGE_LIMIT_CODE in codes:
        return USAGE_LIMIT_CODE
    return next((code for code in codes if code in NON_RETRYABLE_CODES), codes[0] if codes else None)


def failure_fields(exc: BaseException) -> dict[str, Any]:
    """Keep only structural evidence of a failed attempt, before retry handling wraps the exception."""
    code = _journal_code(exc)
    status = getattr(exc, "status", None)
    if isinstance(exc, _providers.StreamFailure):
        status = 429 if code == USAGE_LIMIT_CODE else 200
    elif isinstance(exc, (json.JSONDecodeError, _providers.InvalidUsage)):
        status = 200
    elif type(status) is not int or not 100 <= status <= 599:
        status = 0
    kind = type(exc).__name__
    if kind not in _ERROR_TYPES:
        kind = "OSError" if isinstance(exc, OSError) else "ModelError"
    message = kind + (f" HTTP {status}" if status else "") + (f" ({code})" if code else "")
    return dict(status=status, code=code, error_type=kind, message=message)


def _non_retryable_code(code: object) -> bool:
    return isinstance(code, str) and code in NON_RETRYABLE_CODES


def image_input_error(body: str) -> bool:
    """Some gateways report image validation as an HTTP 200 stream with an unknown error code."""
    return bool(re.search(r"input_image image_url normalization error|\binvalid_image(?:_[a-z]+)?\b|"
                          r"\binvalid image\b|\bimage data\b.*\b(?:invalid|valid image|decode)\b", body, re.I))


def _connection_problem(exc: BaseException | None) -> str:
    """What went wrong with a connection, in words rather than an exception's repr."""
    if isinstance(exc, _providers.StreamInterrupted):
        return "the connection was cut before the reply was finished"
    if isinstance(exc, _providers.StreamStalled):
        return f"the service did not answer in time ({exc})"
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "the service did not answer in time"
    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        if isinstance(reason, ConnectionRefusedError):
            return "the connection was refused (is the service running at that address?)"
        if isinstance(reason, socket.gaierror):
            return "the service's address could not be found (DNS); check the network or api_base"
        if isinstance(reason, (TimeoutError, socket.timeout)):
            return "the service did not answer in time"
        return f"could not reach the service: {reason}"
    if isinstance(exc, (ConnectionError, http.client.HTTPException)):
        return f"the connection failed ({type(exc).__name__}: {exc})" if str(exc) else "the connection failed"
    return str(exc) if exc else "no answer"


def refused_here(exc: BaseException, api_base: Any) -> bool:
    """A connection refused by an address on this machine (localhost, 127.x, ::1): nothing listens there."""
    from urllib.parse import urlparse
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    refused = isinstance(reason, ConnectionRefusedError) or "connection refused" in str(exc).lower() \
        or "errno 61" in str(exc).lower() or "errno 111" in str(exc).lower()
    host = (urlparse(str(api_base or "")).hostname or "").lower()
    return refused and (host in ("localhost", "::1", "0.0.0.0") or host.startswith("127."))


def error_detail(body: str) -> str:
    """The message inside a service's error body: {"error": {"message"}} (OpenAI, Anthropic, most gateways), a list
    of those (Google), {"message"} or {"detail"}; an HTML page by its title; anything else as it came, cut short."""
    text = (body or "").strip()
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if isinstance(data, list) and data:
        data = data[0]
    if isinstance(data, dict):
        inner = data.get("error", data)
        if isinstance(inner, str):
            return _innermost(inner)
        if isinstance(inner, dict):
            for key in ("message", "detail", "error_description"):
                if isinstance(inner.get(key), str) and inner[key].strip():
                    return _innermost(inner[key])
        if isinstance(data.get("detail"), str):
            return _innermost(data["detail"])
    title = re.search(r"<title>(.*?)</title>", text, re.I | re.S)
    if title:
        return title.group(1).strip()[:200]
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text)).strip()
    return text[:400] or "no details"


def _innermost(message: str) -> str:
    """A gateway (LiteLLM, say) puts the service's whole error body inside its own message: "litellm.APIError: …
    {"error": {"message": "You have exceeded your monthly quota"}} … model group failed". The service's message is
    the one that says what is wrong."""
    start = message.find("{")
    if start >= 0:
        try:
            inner, _ = json.JSONDecoder().raw_decode(message[start:])
        except ValueError:
            inner = None
        if isinstance(inner, (dict, list)):
            deeper = error_detail(json.dumps(inner))
            if deeper != "no details" and not deeper.startswith("{"):
                return deeper
    return re.sub(r"\s+", " ", message).strip()[:400]


def connection_failure(exc: BaseException) -> bool:
    cause = getattr(exc, "reason", exc)
    return isinstance(cause, (ConnectionError, socket.gaierror)) or getattr(cause, "errno", None) in (
        errno.ENETDOWN, errno.ENETUNREACH, errno.EHOSTUNREACH)


def network_error(exc: BaseException) -> bool:
    return connection_failure(exc) or isinstance(exc, (
        urllib.error.URLError, TimeoutError, http.client.HTTPException, ssl.SSLError))
