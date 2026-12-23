"""Chat Completions reasoning fields, in protocol precedence order, without discovery or file access."""
from __future__ import annotations

import re
from typing import Any, Callable, NamedTuple

if __package__:
    from . import model_caps
else:
    import model_caps


class _Request(NamedTuple):
    host: str
    slug: str
    api_base: str | None
    capabilities: dict[str, Any]
    effort: str

    @property
    def off(self) -> bool:
        return self.effort in ("none", "off")


class _Dialect(NamedTuple):
    matches: Callable[[_Request], bool]
    encode: Callable[[_Request], dict[str, Any] | None]
    finalize: Callable[[_Request, dict[str, Any]], None] | None = None


def _kimi_coding(req: _Request) -> bool:
    if req.api_base is None:
        # * Legacy callers know only the host. An explicit base must match the full Coding endpoint.
        return req.host == "api.kimi.ai"
    base = str(req.api_base).rstrip("/")
    return base.endswith("/coding/v1") and base.lower() in (
        "https://api.kimi.ai/coding/v1", "https://api.kimi.ai:443/coding/v1")


def _no_thinking(caps: dict[str, Any]) -> bool:
    return caps.get("thinking_type") == "none" or caps.get("reasoning") is False


def _kimi_mode(req: _Request) -> str:
    if _no_thinking(req.capabilities):
        return "none"
    return req.capabilities.get("thinking_type") or "only"


def _kimi_level(req: _Request, mode: str) -> str | None:
    levels = req.capabilities.get("reasoning_efforts", ("low", "high", "max"))
    if mode == "only":
        levels = [level for level in levels if level != "none"]
    if not levels:
        return None
    effort = req.effort
    if effort in levels:
        return effort
    if effort not in model_caps.DEFAULT_EFFORTS:
        default = req.capabilities.get("default_effort")
        if default in levels:
            return default
        effort = "high"
    # * Fit in canonical order, independent of server order. A tie favors more reasoning, never switching it off.
    rank = model_caps.LEVELS.index
    target = rank(effort)
    choices = [level for level in levels if level != "none"] or levels
    return min(choices, key=lambda level: (abs(rank(level) - target), -rank(level)))


def _kimi(req: _Request) -> dict[str, Any]:
    mode = _kimi_mode(req)
    if mode == "none" and not req.capabilities.get("reasoning_efforts"):
        return {}
    if mode == "toggle" and req.off:
        return {"thinking": {"type": "disabled"}}
    fields: dict[str, Any] = {} if mode == "none" else {"thinking": {"type": "enabled"}}
    if level := _kimi_level(req, mode):
        fields["reasoning_effort"] = level
    return fields


def _finalize_kimi(req: _Request, body: dict[str, Any]) -> None:
    if _kimi_mode(req) == "only":
        # * Inherited overrides can disable mandatory thinking or set a level on a model without adjustable effort.
        body.pop("enable_thinking", None)
        body.pop("reasoning_effort", None)
        body.update(_kimi(req))
    elif isinstance(req.capabilities.get("reasoning_efforts"), list) and not req.capabilities["reasoning_efforts"]:
        body.pop("reasoning_effort", None)


def _deepseek(req: _Request) -> dict[str, Any]:
    fields: dict[str, Any] = {"thinking": {"type": "disabled" if req.off else "enabled"}}
    if not req.off and req.slug.startswith(("deepseek-v4", "deepseek-flash")):
        fields["reasoning_effort"] = req.effort
    return fields


def _moonshot(req: _Request) -> dict[str, Any] | None:
    if req.slug.startswith("kimi-k3"):
        return {} if req.off else {"reasoning_effort": req.effort}
    if req.slug.startswith("kimi-k2.7"):
        return {"thinking": {"type": "enabled"}}
    if req.slug.startswith(("kimi-k2.5", "kimi-k2.6")):
        return {"thinking": {"type": "disabled" if req.off else "enabled"}}
    return None


def _glm(req: _Request) -> dict[str, Any]:
    # * GLM-5.3 and later reject disabled thinking, while GLM-5.2 accepts the toggle.
    mandatory = re.match(r"^glm-(?:5\.[3-9]|[6-9])", req.slug)
    if not req.off and (mandatory or req.slug.startswith("glm-5.2")):
        return {"thinking": {"type": "enabled"}, "reasoning_effort": req.effort}
    return {"thinking": {"type": "disabled" if req.off and not mandatory else "enabled"}}


def _minimax(req: _Request) -> dict[str, Any] | None:
    if req.slug.startswith("minimax-m3.1"):
        return {} if req.off else {"reasoning_effort": req.effort}
    if req.slug.startswith("minimax-m3"):
        return {"thinking": {"type": "disabled" if req.off else "adaptive"}}
    if req.slug.startswith("minimax-m2"):
        return {}
    return None


def _qwen(req: _Request) -> dict[str, Any]:
    fields: dict[str, Any] = {"enable_thinking": not req.off}
    if not req.off and req.slug.startswith(("qwen3.8", "qwen4")):
        fields["reasoning_effort"] = req.effort
    return fields


def _mistral(req: _Request) -> dict[str, Any] | None:
    if req.slug.startswith("mistral-large-4"):
        return {} if req.off else {"reasoning_effort": req.effort}
    if req.slug.startswith(("mistral-medium-26", "mistral-medium-3")):
        return {"reasoning_effort": "none" if req.off else req.effort}
    return None


def _groq(req: _Request) -> dict[str, Any]:
    if req.off:
        return {"reasoning_effort": "none"} if req.slug.startswith("qwen3") else {}
    return {"reasoning_effort": req.effort}


_GOOGLE = "generativelanguage.googleapis.com"
_GENERIC = ("gemini-2.5", "gemini-3", "gemini-4", "o1", "o3", "o4", "gpt-5", "gpt-6",
            "grok-3-mini", "grok-4", "qwen3", "qwen4")

# * The first matching service owns the request even when its model is unknown. Gateways can override family rules.
_DIALECTS = (
    _Dialect(_kimi_coding, _kimi, _finalize_kimi),
    _Dialect(lambda r: "openrouter.ai" in r.host,
             lambda r: {"reasoning": {"effort": "none" if r.off else r.effort}}),
    _Dialect(lambda r: r.host.endswith(".mistral.ai") and r.slug.startswith("deepseek-v4"),
             lambda r: {"reasoning_effort": "none" if r.off else r.effort}),
    _Dialect(lambda r: r.host.endswith("deepseek.com")
             or r.slug.startswith(("deepseek-reasoner", "deepseek-v3.2", "deepseek-v4")), _deepseek),
    _Dialect(lambda r: r.host.endswith(("moonshot.ai", "moonshot.cn", "kimi.ai", "kimi.com"))
             or r.slug.startswith(("kimi-k2", "kimi-k3")), _moonshot),
    _Dialect(lambda r: r.host.endswith(("bigmodel.cn", "z.ai"))
             or r.slug.startswith(("glm-4.5", "glm-4.6", "glm-4.7", "glm-5")), _glm),
    _Dialect(lambda r: r.slug == "minimax-m4" and r.host in ("api.minimax.io", "api.minimax.cn", "api.minimaxi.com"),
             lambda r: {"reasoning_effort": r.effort} if r.effort in model_caps.DEFAULT_EFFORTS else {}),
    _Dialect(lambda r: r.host.endswith(("minimax.io", "minimax.cn", "minimaxi.com"))
             or r.slug.startswith(("minimax-m2", "minimax-m3")), _minimax),
    _Dialect(lambda r: r.host.endswith(("aliyuncs.com", "qwencloud.com")), _qwen),
    _Dialect(lambda r: r.host.endswith("mistral.ai")
             or r.slug.startswith(("mistral-large-4", "mistral-medium-26", "mistral-medium-3")), _mistral),
    _Dialect(lambda r: r.host.endswith("groq.com") and r.slug.startswith(("gpt-oss", "qwen3")), _groq),
    _Dialect(lambda r: _GOOGLE in r.host or r.slug.startswith(_GENERIC),
             lambda r: {} if r.off and _GOOGLE in r.host else {"reasoning_effort": r.effort}),
)


def _dialect(req: _Request) -> _Dialect | None:
    return next((rule for rule in _DIALECTS if rule.matches(req)), None)


def effort_mapping(effort: Any, host: str, slug: str, *, api_base: str | None = None,
                   capabilities: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Distinguish intentional omissions from unknown encodings so routes can preserve explicit user fields."""
    req = _Request(host, slug, api_base, capabilities or {}, str(effort or ""))
    rule = _dialect(req)
    if not effort:
        # * An empty selection omits optional fields but cannot turn off mandatory thinking.
        required: dict[str, Any] = {}
        if rule and rule.finalize:
            rule.finalize(req, required)
        return required
    fields = rule.encode(req) if rule else None
    if fields is None and _no_thinking(req.capabilities) and not req.capabilities.get("reasoning_efforts"):
        return {}
    return fields


def finalize_body(body: dict[str, Any], host: str, slug: str, *, api_base: str | None = None,
                  capabilities: dict[str, Any] | None = None) -> None:
    """Enforce mandatory protocol fields after explicit request overrides."""
    req = _Request(host, slug, api_base, capabilities or {}, str(body.get("reasoning_effort") or "high"))
    rule = _dialect(req)
    if rule and rule.finalize:
        rule.finalize(req, body)
