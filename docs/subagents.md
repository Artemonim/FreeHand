# Delegating to subagents

This fork offers an optional `subagent` tool, off by default. The model chooses whether to delegate.
The runtime uses only the standard library and requires Python 3.12 or later.

## Configure routes

In Web or Desktop, open **Settings → Subagents** to enable the tool and add, edit, or delete routes. Set a
default route or require the model to name one on every call. **Advanced** exposes the relay and shell paths,
depth and output limits, timeouts, the parallel limit, the workspace audit strategy and its snapshot timeout.
Enter provider and mode arguments as JSON arrays of strings.

The tab saves the `subagent` section of `~/.freehand/config.json` (or `$FREEHAND_HOME/config.json`). You can
edit it by hand. Each key in `models` selects an AgentRelay provider and model. Replace
`PATH_TO_INVOKE_AGENT_PS1` with the path to your copy, or omit `relay_script` and set `FREEHAND_AGENTRELAY_SCRIPT`.
Use model IDs available on your provider.

```json
{
  "subagent": {
    "enabled": true,
    "relay_script": "PATH_TO_INVOKE_AGENT_PS1",
    "default_model": "gemini-review",
    "models": {
      "cursor-code": { "provider": "Cursor", "model": "composer-2.5" },
      "gemini-review": {
        "provider": "Freehand",
        "model": "google/gemini-4-neon",
        "connection": "YOUR_OPENROUTER_CONNECTION_ID",
        "description": "Review changes and report findings."
      },
      "deepseek-fast": {
        "provider": "Dsh", "model": "openrouter/deepseek/deepseek-v4.1-flash-1017",
        "idle_timeout_s": 300, "timeout_s": 4800
      },
      "pi-review": {
        "provider": "Pi",
        "model": "openrouter/google/gemini-4-neon",
        "provider_args": ["--no-extensions", "--no-mcp"],
        "mode_args": {
          "read_only": ["--tools", "read,grep,find,ls"],
          "no_tools": ["--no-tools"]
        }
      }
    }
  }
}
```

For a **Freehand** route, replace `YOUR_OPENROUTER_CONNECTION_ID` with the ID or unique name of a saved
OpenRouter connection. The **Connection** field offers saved IDs with their display names. Leave it blank to use
the new-session default or the connection specified in the advanced arguments. The route's model and reasoning
level override the profile. The child uses its own [connection snapshot](usage.md#choosing-a-connection).

Existing `provider_args` and per-mode `mode_args` still work. For example, `["--connection", "Review server",
"--auth", "api_key"]` supplies two separate option/value pairs. Use each option once across the effective
arguments, including the **Connection** field. Supply variable names with `--api-key-env` and keep keys out of
arguments. A new call requires an AgentRelay version that supports the options you use.
On `resume_id`, Freehand removes `--connection`, `--auth`, `--provider`, `--api-base`, `--api-key-env` and
`--command-shell` together with their values so the child retains its saved route and shell.

A Dsh id is the advertised `provider/model` pair. `deepseek-official/...` calls the official DeepSeek API.
Routes saved in the DSH desktop profile are not visible to `dsh --profile acp` until they are also in
`$DSH_HOME/profiles/acp/cordis.patch.yml`. An OpenRouter model then looks like
`openrouter/deepseek/deepseek-v4.1-flash-1017`.

`backend` defaults to `agentrelay`. `shell` selects a PowerShell executable or command; otherwise Freehand looks
for `pwsh` (`FREEHAND_AGENTRELAY_SHELL` can override the default). The default timeout is `default_timeout_s: 600`.
Each route can set `reasoning` (default `high`), `timeout_s`, `idle_timeout_s`, `provider_args`, and arguments
appended per mode in `mode_args`. The model sees aliases in name order, the default marker and optional `description`
(a non-empty single line of up to 512 characters). Use environment variables and provider sign-in for credentials.
The `max_output_chars` setting defaults to `1,000,000` and applies as a per-result safeguard to each
subagent's answer text returned to the model, not the status, metadata, or artifact on disk. An explicitly
saved limit, including a small value, is preserved. When an answer exceeds the limit, the delivered summary
is marked with `summary_truncated: true` and ends with a visible notice naming the full artifact path;
`answer_chars` and `max_output_chars` report the full answer length and the applied limit. The artifact
(`output.txt`) always keeps the complete untouched answer.
`max_parallel` allows 1–16 concurrent delegations and defaults to `16`. Background jobs, multi-route
calls and foreground calls share the same slots. Excess jobs queue until a slot is free.
`audit` defaults to `"auto"`. See the workspace audit modes below. `audit_timeout_s` sets each snapshot's
deadline in seconds (1–3600) and defaults to `30`; an explicit value applies to both snapshots and
background checkpoints.

### Route policies and tool allowlists

A route entry in `subagent.models.<alias>` accepts three optional policy fields. All three accept JSON `null`
or a list of non-empty strings (no blank/whitespace-only items and no NUL/newline characters). Any other value
raises a field-specific validation error such as
`subagent.models.<alias>.allowed_models must be null or a list of non-empty strings` (and returns HTTP 400
from Web Settings without modifying `config.json`).

- `allowed_models` (`list[str] | null`): route aliases this card's subagent tool may target. `null` (or omitted)
  is neutral — no extra route restriction. `[]` means **zero** allowed delegation routes.
- `deny_providers` (`list[str] | null`): provider/service tokens or saved connection IDs this card must not use,
  enforced both on selecting/resuming this route's own target and (unioned into child env) on its descendants.
  `null` (or omitted) and `[]` both deny nothing (`[]` is an explicit empty deny set, kept distinct from `null`
  when round-tripped through settings). An effective `deny_providers` of `[]` (or env `"[]"`) is non-restrictive:
  callers do not require destination proof (`known: true`) on account of an empty deny set alone.
- `allowed_tools` (`list[str] | null`): strict tool allowlist for a **Freehand** child's own model tools.
  `null` (or omitted) keeps the normal mode toolset, preserving compatibility with existing configs. `[]` allows
  no tools. Names are exact runtime tool names (`read_file`, `grep`, `glob`, `write_file`, `edit_file`,
  `view_image`, `bash_jobs`, `todo`, `checkpoint`, `session_history`, `timer`, `subagent`, `subagent_jobs`, …)
  plus the logical alias `"shell"`.

`"shell"` in `allowed_tools` matches the session's active command tool from `tools_registry.COMMAND_TOOLS`
(`bash`, `powershell` or `cmd`, chosen by the session's `command_shell` on Windows). Specific names such as
`"bash"`, `"powershell"` or `"cmd"` may also be listed; `"shell"` only allows the shell tool actually selected
for the child session, never all three shells at once during tool filtering. Dispatch in `tool_dispatch.py`
fails closed on any tool outside the effective allowlist, `Agent.tools` / `compose_session_tools` omit disallowed
tools, and their prompt notes (`PROMPT_NOTE` / `_apply_prompt_notes`) are not added.

`allowed_tools` intersects with the access mode, never widening it. With `mode="read_only"`, `write_file` and
`edit_file` are already removed and `bash_jobs` should be omitted for minimal leaf profiles; with
`mode="no_tools"` all model tools remain disabled regardless of `allowed_tools`. The effective allowlist
never adds tools that config, mode, vanilla or `tools_disabled` already removed, and unknown names in the list
are inert. Specific shell names (`bash`, `powershell`, `cmd`) are accepted alongside `"shell"`, but only the
session's active `agent.command_tool` is composed and executed on the shell branch. `allowed_tools: []` (or a
present but corrupt/empty `FREEHAND_SUBAGENT_ALLOWED_TOOLS` env value) yields `Agent.tools == []` and
`file_tool_names == ()`, with all optional tool gates false.

At runtime a child process reads its effective allowlist dynamically from `FREEHAND_SUBAGENT_ALLOWED_TOOLS`
via `route_policy.env_allowed_tools()` (`None` when the key is absent, otherwise a `list[str]` resolving corrupt
values to `[]`), and checks concrete tool names with `route_policy.tool_allowed` (`"shell"` matches `COMMAND_TOOLS`):

- **Schemas and `file_tool_names`:** `Agent.tools` intersects config/mode availability with the allowlist and also
  passes `allowed_tools` as a final post-filter to `tools_registry.compose_session_tools` (which leaves its legacy
  output untouched when `allowed_tools=None`). `Agent.file_tool_names` is filtered by the same predicate.
  `checkpoint_enabled`, `todo_enabled`, `history_enabled` (`session_history`) and `timer_enabled` each AND with
  `tool_allowed`. `subagent.available` is false when `subagent` is disallowed, which omits both `subagent` and
  `subagent_jobs` schemas and `subagent.PROMPT_NOTE` (a `subagent_jobs`-only profile without `subagent` is not
  advertised). When `subagent` is allowed but `subagent_jobs` is omitted, `subagent` is advertised and
  `subagent_jobs` is omitted, and `subagent` schema omits its `background` property and `auto_background` handoff
  wording in `timeout_s` (matching rejected `background=True` and disabled handoff at execution).
- **Prompt notes and `Tools:` line:** with an active tool allowlist, the header lists the available tools from
  `Agent.tools`. It says `Tools: none.` only for an empty set. Disabled tools lose their notes. The shared file
  editing note requires both `write_file` and `edit_file`. The timer note names only available wait tools and
  suggests background commands only with `bash_jobs`. If route filtering removes every delegation target, both
  delegation tools and the entire subagent note disappear. If `subagent` remains available but `subagent_jobs`
  does not, the note still explains delegation but omits background launches and handoffs.
  Without route or tool restrictions, the default schemas and prompt text stay unchanged.
- **Chat Completions wire (`Chat.body`):** only when `env_allowed_tools()` is non-`None` (including `[]` and
  corrupt values), the final wire body after `request_extra` and dialect finalization advertises only canonical
  runtime tool schemas. An explicit `request_extra.tools` narrows by intersecting names with the canonical list
  (an empty or unparseable override yields no tools and never widens), and override descriptions, parameters and
  extra fields are discarded in favor of canonical schemas. Legacy `functions` and `function_call` keys are
  always removed; `tool_choice` survives only when compatible with the final tool list (`"none"` is kept as-is,
  forbidden or unknown tool names are dropped), and an allowed `cliff` call keeps its single narrow schema with
  `tool_choice="auto"`. When the final tool list is empty — including empty, corrupt or mode-intersected empty
  allowlists and isolated summaries without tools — `tools`, `tool_choice`, `functions` and `function_call` are
  all omitted rather than sending `tools: []`. `title_only` and disabled-tool modes keep stripping all four keys.
  Non-tool fields and settings (such as `temperature`) are untouched and `cfg` is not mutated. Without an active
  `allowed_tools` allowlist (`None`), `allowed_models` alone never triggers this rewriting and user wire overrides
  stay unchanged.
- **Cliff and fallback:** `apply_cliff`, `loop` cliff attempts and narrow `cliff.Request` construction inside
  them, and `cliff.notify` all gate on `checkpoint_enabled`, so excluding `checkpoint` suppresses the narrow
  checkpoint schema, `cliff.DIRECTIVE` and size reminders suggesting `checkpoint`. Emergency
  `compact_context(force=True)` is not gated by `checkpoint_enabled` and remains the independent last-resort fallback.
- **Dispatch fail-closed before side effects:** `tool_dispatch.read_tool_call` checks the predicate before
  `invalid_arguments` and before `_plan_bash` reservation, marks disallowed calls with a policy error
  (`error_kind="disabled"`), and `parallel_subagent` refuses them so no lookahead `prepare` runs.
  `tool_dispatch.run_tool` re-checks immediately after `_tool_start` before every early branch
  (`session_history`, `todo`, `checkpoint`, `view_image`, file tools), `keepalive.start_tools`, shell, subagent
  and job-manager branches, routing denials to the normal error-result completion (`_tool_end` inserts exactly
  one matching provider tool result). This also covers manually constructed `run_tool` calls, cached tool lists
  and returned sessions. `subagent.prepare`, `_parse_request` and `subagent.run` additionally refuse disallowed
  `subagent` directly.
- **Background and auto-background:** when `bash_jobs` is disallowed, the shell schema omits `background`, the
  `bash_jobs` spec and prompt note are absent, and `Agent._plan_bash` never reserves a job (so `auto_background`
  runs foreground). Explicit `background=True` on a shell tool is rejected in `read_tool_call` with
  `<name>: background requires bash_jobs which is not allowed by policy; nothing was run` and never reaches
  `bash_jobs.reserve()`. When `subagent` is allowed without `subagent_jobs`, explicit `subagent` `background=True`
  is rejected pre-launch (`read_tool_call`/`prepare`) and before execution (`run_tool`/`subagent.run`), and
  `state.can_handoff` is forced false so config `auto_background` cannot leave an unmanaged background job.

#### Chain inheritance and environment variables

Restrictions propagate to descendant Freehand processes through three guard environment variables containing
compact JSON lists of strings:

- `FREEHAND_SUBAGENT_ALLOWED_MODELS` (from `shellenv.ENV_SUBAGENT_ALLOWED_MODELS`)
- `FREEHAND_SUBAGENT_DENY_PROVIDERS` (from `shellenv.ENV_SUBAGENT_DENY_PROVIDERS`)
- `FREEHAND_SUBAGENT_ALLOWED_TOOLS` (from `shellenv.ENV_SUBAGENT_ALLOWED_TOOLS`)

A variable that is **absent** from the environment is neutral (`null`). Otherwise the child's effective policy
combines the inherited value and the route's value:

- `allowed_models`: set intersection (`null` neutral, `[]` zero). Effective child env is removed when both sides
  are `null`; otherwise it is written as a JSON list, including `"[]"`.
- `allowed_tools`: intersection after expanding `"shell"` on both sides to `COMMAND_TOOLS` when both sides are
  non-null. This means an intersection never widens and matches the concrete shell names in the child even if
  parent and child use different logical shells. Effective child env is removed only when both sides are `null`.
- `deny_providers`: monotonic union (`null` neutral, `[]` empty set; union with `[]` adds nothing). A non-null
  but empty effective deny list (`[]` in config or `"[]"` in env) denies nothing and needs no destination proof.

**Fail-closed corrupt env:** a variable that is *present* but empty (`""`), whitespace-only, invalid JSON,
JSON `null` or any non-list JSON, or contains non-string, blank or NUL/CR/LF-containing items is corrupt. A corrupt
allowlist resolves to `[]` (zero routes/tools — for `allowed_models` this disables delegation routes); a corrupt
`deny_providers` resolves to `["*"]` (deny every provider). Corrupt env never widens or clears a restriction.

All three variables belong to `shellenv.GUARD_ENV`: `shellenv.filter_env` restores them from the source
environment after `shell_environment_policy` (`inherit`, `exclude`, `include_only`) filtering, even when their
value is `""`, just like `FREEHAND_SUBAGENT_MAX_DEPTH`. `_launch_env` passes the resolved values to both the
primary launch and the legacy retry (which strips unsupported `--no-subagent`/`--no-tools` flags). Existing
`FREEHAND_DISABLE_SUBAGENT`, `FREEHAND_SUBAGENT_READ_ONLY` and `FREEHAND_DISABLE_TOOLS` guards are unchanged.

Route selection applies one effective allowed-route set when building the subagent `tool_spec`, checking
`available`, choosing `default_model` (`model_required`), single `model`, fan-out `models` (any disallowed route
rejects the whole `models` batch before any child launches) and `resume_id`. Schema listings classify routes in
the omitted-call default mode `read_only`, while `model_required(agent, mode=...)`, `validation_model_required`,
`prepare` and `_parse_request` classify with the call's actual `mode` (so `mode_args` that deny `read_only` but
allow `read_write` do not block an explicit `mode="read_write"` default call). Aliases excluded by inherited
`allowed_models` (exact, case-sensitive match), an entry's effective `deny_providers` (monotonic union of inherited
env `deny_providers` and that route entry's `deny_providers`) or non-null effective `allowed_tools` on an external
route are omitted from `model`/`models` schema enums and help and refused before launch. Thus a `Leader safe`
entry with `deny_providers: ["openai", "chatgpt", "codex"]` is refused early (and never advertised) if that route
itself is reassigned to Codex or an OpenAI endpoint, while still launching normally on its allowed Kimi route.
Whenever `deny_providers` is non-empty for a route (entry or inherited union), unknown/unprovable destinations
(`known: false`) are also refused; with effective `deny_providers` empty (`None` or `[]`), no destination proof is
required. Local ChatGPT plan sign-in (`agent.plan_signs` via `plan_signs_check`) is evaluated on the effective
`api_base`/`protocol`, `auth` and `api_key_env` (mirroring `session.new_config` reset/default rules, so a custom
`--api-key-env` holding a key suppresses a false `chatgpt` tag), and the same computed tags are stored in new
resume bindings' `policy` descriptor.

An `allowed_models` or effective-deny filter that excludes `default_model` in the call's mode never substitutes
another route: `model_required` becomes true and an explicit allowed `model` is required. Whenever `models` is
non-empty and filtering leaves zero effective routes (or active env policy leaves zero routes), delegation and its
prompt hints (`subagent`/`subagent_jobs` and `PROMPT_NOTE`) are hidden, and `tool_spec` never emits an empty `enum`
even when called directly. Without policy and with `models: {}`, legacy `available` and schema are unchanged.
Separate parallel `subagent` tool calls each fail closed before their own launch on policy denial; a single fan-out
`models` call is atomic.

On `resume_id` the saved binding's route/provider/model governs (new selectors and dropped Freehand route
arguments are not reapplied), `allowed_models` / external `allowed_tools` / child leaf rules must still allow the
alias, and under a non-empty effective `deny_providers` for the saved route (inherited env union the route entry's
`deny_providers`) the real continuation destination is checked against that union: the verified child session's
`config.json` on disk (`classify_config`) plus surviving resume `--model` overrides is primary because resume reloads
it (unverifiable retained flags refuse under non-empty deny), with the binding's compact `policy`
descriptor (`known`, `provider`, `protocol`, `host`, `connection`, `auth`, `model`, optional `mode`, `tags` — never
keys, query strings, userinfo or raw args) as fallback when disk config is unavailable (and cross-checked on
external resumes). Legacy bindings without a stored descriptor resume under non-empty `deny_providers` only when
that disk config is provable and allowed; when both inherited and entry effective `deny_providers` are empty no
provider proof is required.

A Freehand child process with a non-empty effective `deny_providers` env checks its **effective runtime
destination** before credentials/OAuth refresh, WebSocket or HTTP `_post`, and again at startup and after headless
route overrides (`Agent.start` / `headless.run_headless`, `Agent.credentials`, `Responses.send` / `Chat.send`,
`_post`). Checking `Responses.send` before transport covers the WebSocket steerable path as well as SSE; `_post`
also covers keep-alive `Transport` and direct service posts using the concrete request URL host/path plus body
`model`. Because `titles.TextRequest` carries the resolved service destination in its own `cfg` and calls
`provider.send`, `current` / `fixed` / `title_model` summarizer and title requests are checked against that
destination too. Identity covers protocol, `api_base`/request URL host, `auth` / active ChatGPT plan sign-in
(`agent.plan_signs(cfg)`, local check only), `model` and `request_extra.model` overrides and connection ID. Denial
raises non-retryable HTTP 403 with error code `permission_error` (or `SessionConfigError` at headless/startup
checks, exiting `2` cleanly without a model call); unknown/unprovable endpoints fail closed. Absent `deny_providers`
or `deny_providers: []` makes the child network guard a complete no-op.

**External (non-Freehand) routes and `allowed_tools`:** Freehand does not fabricate per-CLI tool flags for the
six external CLIs. A route whose `provider` is not `"Freehand"` is rejected before launch (before a batch starts)
when its effective `allowed_tools` is non-`null` (including `[]`). External routes without an `allowed_tools`
profile keep their existing compatibility and normal route/provider checks. Under active route policy
(`allowed_models` non-null or non-empty `deny_providers`) inside a subagent child process (`FREEHAND_SUBAGENT_DEPTH`
>= 1), delegation targets are structurally restricted to non-delegating leaf routes (`allow_delegation` falsy),
so `Leader*` cards cannot delegate to `Leader*` cards under any alias even if `allowed_models` lists one. At the
root process without a child depth, `allowed_models` naming a delegating route still permits calling it, and with
no active inherited env route policy legacy recursive `allow_delegation` chains are unchanged (an entry's own
`deny_providers` filters its own destination regardless of that leaf-gating trigger).

#### `deny_providers` canonical tokens

Tokens are matched case-insensitively after `.strip().lower()` against the target's tag set (see
`runtime/route_policy.py`, which exposes `classify_route`, `classify_config` and `denied_by`):

- `"openai"` — endpoint host `api.openai.com` (including the default Responses base `https://api.openai.com/v1`
  when `provider` is `"openai-responses"` and `api_base` is empty), `auth == "chatgpt"`, an active ChatGPT plan
  sign-in, AgentRelay `provider: "Codex"`, or an explicit `openai/...` model (`model`, `--model` override or
  `request_extra.model`). Setting `deny_providers: ["openai"]` reliably blocks Codex, ChatGPT sign-in and the
  OpenAI API even when a route alias is renamed or reassigned to another provider/connection.
- `"chatgpt"` — ChatGPT sign-in (`auth == "chatgpt"` or active plan sign-in) and AgentRelay `provider: "Codex"`.
- `"codex"` — AgentRelay `provider: "Codex"` (also its lowercase provider token).
- `"openrouter"` — endpoint hostname `openrouter.ai` or a subdomain (`*.openrouter.ai`).
- `"kimi-coding"` — Kimi Coding HTTP endpoint host `api.kimi.ai` with path under `/coding`
  (for example `https://api.kimi.ai/coding/v1`).
- Lowercase AgentRelay provider names: `"freehand"`, `"codex"`, `"claude"`, `"cursor"`, `"dsh"`, `"kimi"`, `"pi"`.
  Note `"kimi"` denotes the external Kimi CLI relay provider, whereas `"kimi-coding"` denotes the HTTP endpoint.
- Saved connection ID — the canonical connection ID (resolved by exact ID first, then unique display name) is
  included in the target's tags in lowercase, so a connection ID can be listed directly in `deny_providers`.
  Endpoint hostnames (lowercase, with trailing DNS dots stripped, e.g. `api.openai.com.` matches `api.openai.com`)
  are also tags; host matching never retains URL credentials, queries or userinfo.
- `"*"` — deny-all token (produced automatically for corrupt `FREEHAND_SUBAGENT_DENY_PROVIDERS` env; explicit
  `"*"` in config also denies everything).

For Freehand routes, the classifier assembles arguments in exact launch order via
`subagent_config._route_args(route, mode)`: `provider_args`, then `mode_args[mode]` (with `mode` defaulting to
`"read_only"`, the omitted-mode default in `subagent.py`), then `--connection <route.connection>` when `connection`
is set. Only **exact** Freehand headless CLI options are recognized — Freehand's parser in `cli.py` does not set
`allow_abbrev=False`, so unambiguous long-option abbreviations would otherwise resolve to real options:

- Tracked routing options: `--connection`, `--provider` (`openai-responses` or `openai-chat`), `--api-base`,
  `--auth` (`auto`, `chatgpt` or `api_key`), `--model` and `--api-key-env`. Values may be separate tokens or
  `--flag=value` (except `--connection` and `--auth`, which require separate values per `subagent_config`).
  Freehand has **no `-m` short flag**; `-m` is rejected like any unknown option.
- Known-safe pass-through options that cannot change provider, endpoint, model, connection or session target:
  `--json`, `--no-subagent`, `--no-tools`, `--vanilla` (no value) and `--command-shell`, `--effort`, `-p`/`--print`
  (one non-flag value).
- **Any other `-`-prefixed token** yields `known: false`: abbreviations (`--provi`, `--api-b`, `--mo`, `--conne`,
  `--au`, `--api-k`), `-m`, unknown flags, bare positional/subcommand tokens, and session-switching flags
  (`--resume`, `--continue`, `-c`, `--fork`, `--fork-session`) that would override the route destination from a
  saved session. Missing values or values starting with `-` (including `--model=--x`), duplicate tracked flags,
  or route `connection` combined with `--connection` also yield `known: false`.

The classifier mirrors `session.new_config` and `cli._prepare_new_print` for base changes (`switched` when
protocol differs from the base profile or normalized `api_base` differs from the base endpoint): when switched,
base `auth` resets to `"auto"` (unless `--auth` is given) and base `request_extra`/`model_options` are dropped;
when `--api-key-env` is present without `--auth`, effective `auth` is `"api_key"`. When not switched,
`model_options[model].request_extra.model` is also included in model tag candidates. The descriptor stores only
`known`, `provider`, `protocol`, `host`, `connection`, `auth`, `model` and `tags` — never API keys, URL query
strings, URL userinfo or raw `provider_args`.

#### Example route profiles (documentation samples only)

These examples are not applied automatically. Adapt aliases and connection IDs to your own config. With
`max_depth: 2` and a `Leader` at depth 1, leaves run at depth 2 and cannot delegate further. Never narrow a
delegating card's `allowed_tools` so far that its intended leaf descendants lose tools they need: every child
intersects its route `allowed_tools` with the parent's inherited list. For the same reason, a delegating card
with **non-null** `allowed_tools` can only have **Freehand** descendants: external non-Freehand routes are
rejected before launch whenever effective `allowed_tools` is non-null (including `[]`), and inherited intersection
passes that non-null list to every child.

- **`Leader`** (delegating card, Standard zone): a `provider: "Freehand"` route with `allow_delegation: true`
  and an explicit `allowed_models` listing only leaf route aliases. Delegating routes can target only leaf
  routes structurally, so a `Leader` cannot call another `Leader` regardless of what aliases are named:

  ```json
  "Leader": {
    "provider": "Freehand", "model": "YOUR_MODEL_ID", "allow_delegation": true,
    "allowed_models": ["Explorer", "Verifier", "Middle SWE", "Test Engineer", "Advisor"],
    "allowed_tools": null
  }
  ```

- **`Leader safe`** (delegating card, `[route: no-openai]` zone): blocks OpenAI/ChatGPT/Codex by service
  identity (`deny_providers`), restricts delegation to non-OpenAI leaf aliases, and sets a broad upper-bound
  `allowed_tools` that still includes `"shell"`, write tools and `"subagent"`/`"subagent_jobs"` so leaf authors
  and test authors at depth 2 still receive their tools:

  ```json
  "Leader safe": {
    "provider": "Freehand", "model": "deepseek/deepseek-v4.1", "connection": "YOUR_DEEPSEEK_CONNECTION_ID",
    "allow_delegation": true,
    "deny_providers": ["openai", "chatgpt", "codex"],
    "allowed_models": ["Explorer safe", "Verifier safe", "Middle SWE safe", "Test Engineer safe",
                       "Advisor (DeepSeek)", "Advisor (Kimi)"],
    "allowed_tools": ["shell", "read_file", "grep", "glob", "write_file", "edit_file", "view_image",
                      "bash_jobs", "subagent", "subagent_jobs"]
  }
  ```

  Every leaf named in this `Leader safe` `allowed_models` (including `Advisor (DeepSeek)` and `Advisor (Kimi)`
  when listed here) must be a `provider: "Freehand"` route, as in the Freehand Advisor profile below — they
  inherit its non-null `allowed_tools` upper bound.

- **`Advisor`** (including non-OpenAI `Advisor (DeepSeek)` / `Advisor (Kimi)` and Standard `Advisor (Astra)`):
  give Advisors direct minimal read-only tools rather than stripping them down to delegating through one
  `Explorer` (indirection conflicts with `max_depth=2`, creates intermediary blind spots, and multiplies 429s
  and latency). On a **Freehand** Advisor route, use `mode="read_only"` (the call's mode also intersects) with
  direct read tools and no `shell`:

  ```json
  "Advisor": {
    "provider": "Freehand", "model": "deepseek/deepseek-v4.1", "connection": "YOUR_DEEPSEEK_CONNECTION_ID",
    "allowed_tools": ["read_file", "grep", "glob", "view_image"]
  }
  ```

  For an **external** Advisor variant such as `{"provider": "Codex", ...}` (or when the context passed in the
  prompt is fully self-contained), set `allowed_tools: null` (or omit it) and use `mode="read_only"` or
  `mode="no_tools"` respectively: non-Freehand external routes are rejected before launch whenever effective
  `allowed_tools` is non-null, even `[]`. When the context is self-contained on a Freehand Advisor too,
  `mode="no_tools"` works with `allowed_tools: null` or a list. A future Tier-2B profile on Freehand routes may
  add `web_search`/`web_fetch` to the list without adding `shell`.

- **`Explorer` and `Verifier*` (`Verifier`, `Verifier safe`, `Verifier Pro`)**: minimal read-only profile.
  `mode="read_only"` already removes `write_file`/`edit_file`; omitting `bash_jobs` keeps background shell
  jobs out too. Add `"shell"` to the list only where shell-based read-only verification is needed:

  ```json
  "Explorer": {
    "provider": "Freehand", "model": "YOUR_MODEL_ID",
    "allowed_tools": ["read_file", "grep", "glob", "view_image"]
  }
  ```

- **Authors (`Middle SWE`, `Middle SWE safe`, `Senior SWE`, `Senior SWE safe`)**: omit `todo`, `checkpoint`,
  `session_history`, `timer`, `subagent` and `subagent_jobs` from the harness surface. `bash_jobs` is optional
  (include it if background commands are wanted):

  ```json
  "Middle SWE": {
    "provider": "Freehand", "model": "YOUR_MODEL_ID",
    "allowed_tools": ["shell", "read_file", "grep", "glob", "write_file", "edit_file", "view_image", "bash_jobs"]
  }
  ```

- **Test authors (`Test Engineer`, `Test Engineer safe`)**: can edit tests and run them in the foreground, with
  no orchestration or metadata tools:

  ```json
  "Test Engineer": {
    "provider": "Freehand", "model": "YOUR_MODEL_ID",
    "allowed_tools": ["shell", "read_file", "grep", "glob", "write_file", "edit_file", "view_image"]
  }
  ```

**Web Settings:** the backend (`SUBAGENT_ROUTE_FIELDS`, `subagent_settings`, `save_subagent_settings`,
`/api/settings/subagent`) accepts, validates and round-trips `allowed_models`, `deny_providers` and
`allowed_tools` now, preserving explicit `null` and `[]` distinctly. Dedicated form fields for editing them in
the browser UI will be added in the R.6 TypeScript UI; legacy `workbench.js` is intentionally unchanged.

### Role instructions

In **Settings → Subagents**, add or edit a route and open **Advanced**. A route can supply a common
instruction file, a JSON array of additional file paths and a short inline instruction. For example, add
this entry to `subagent.models` and replace the model ID with one available to your provider.

```json
{
  "Leader": {
    "provider": "Codex",
    "model": "YOUR_MODEL_ID",
    "description": "Coordinate the implementation and review.",
    "prompt_file": "skills/techlead/SKILL.md",
    "prompt_files": ["skills/techlead/references/review.md", "~/team/checks.md"],
    "system_prompt": "Report each decision and its supporting evidence.",
    "allow_delegation": true
  }
}
```

Freehand reads `prompt_file` first, then each path in `prompt_files` in order, then appends
`system_prompt`. Each field is optional and accepts `null`. Clear a field in the editor to remove its
value. Each path must be non-blank and at most 1024 characters long. On Windows, use a full path
instead of a drive-relative path such as `C:guide.md`. Paths starting with `~` expand to the user's home.
Relative paths start at `FREEHAND_HOME`
(the directory containing the home `config.json`, normally `~/.freehand`), even when the working
directory or session changes.

On a new call, Freehand checks all selected routes before starting AgentRelay. A missing, unreadable,
non-regular or invalid UTF-8 file fails the call with the route alias and path. A UTF-8 BOM is accepted.
Each child receives only its own role in its `prompt.md`, after the access rules and before the parent's
task. The access rules and workspace audit take precedence. The parent's tool description lists the
route and its description without the role text. A call with `resume_id` reuses the original conversation
without reading or sending the role again. Start a new call to pick up changes to the instructions.

Use only trusted instruction files. Their text goes to the child provider and remains in the local
prompt artifact. Keep credentials and other secrets out of these files and the inline instruction.

Application-managed sessions inherit home settings when their own `config.json` has no `subagent` section.
To override them, add a `subagent` section to the session file. Use `"subagent": null` to disable delegation
for that session. Standalone runtime directories use their own config. When Settings first changes the home
configuration, it records a fingerprint of the previous section if it was a JSON object. Older
application-managed sessions with an exact copy of that object then follow home settings. An explicit
`"subagent": null` keeps delegation disabled in legacy sessions too. If the original home section was absent
or `null`, any legacy session with its own object keeps that local configuration, including an object with
default values. To inherit, remove the local `subagent` section and any `"subagent_source": "session"` entry.
To pin a legacy session to its own section, set `"subagent_source": "session"` in that session's file.

The runtime applies settings on startup and at the start of a user turn. For sessions with
`"subagent_source": "settings"` and no local override, a delivered follow-up also checks the routes.
When `subagent.models` changes, the next full request uses the updated tool schema and dispatch table. The model
gets a short notice. Only a digest of the routes is kept for comparison. A model step alone does not cause a
reload. If the configuration becomes unreadable or invalid during a session, Freehand keeps the last valid
settings and reports a configuration error. `--vanilla` suppresses change notices.

A live WebSocket continuation uses the tools and routes of its original request. If the settings have
changed or cannot be verified, the message waits for a full request. Only one steer can await confirmation
at a time. Later messages wait in order, as they do when a steer fails.

`freehand --no-subagent` disables delegation for that process; `freehand --no-tools` disables all model tools.
`FREEHAND_DISABLE_SUBAGENT=1` also blocks the tool. `max_depth` defaults to `1`; the tool is hidden at that
depth or higher. Routes forbid further delegation by default. Set `allow_delegation` to `true` to omit that
instruction and allow a child to delegate within its access mode. Freehand increments `FREEHAND_SUBAGENT_DEPTH`
for every child. To let a Freehand child delegate once, enable the tool and set `max_depth` to `2`.
If sessions have different limits, the lowest limit in the chain applies. External providers manage
their own native subagents and depth limits.

## Calls and artifacts

A call supplies `description` and `prompt`, plus `model` or `models` if there is no `default_model`.
`mode` defaults to `read_only`. `cwd` defaults to the parent session's working directory; relative paths
start there. Synchronous calls inherit the route's `timeout_s` or `default_timeout_s` unless the caller
sets a limit. Set `require_status` to ask AgentRelay to require the child to end with
`STATUS: complete`.

Use `"include_checkpoints": ["b1a2b3c4d5e"]` to send selected active
[checkpoint blocks](config.md#model-requested-checkpoints) from the parent session's `checkpoints.json` as
data to the child. This parameter on `subagent` transfers existing block data and does not invoke the
`checkpoint` model tool: it stays available whenever `subagent` itself is allowed, even if `checkpoint` is
excluded from `allowed_tools` (`checkpoint_enabled` false, with the `checkpoint` schema and prompt note hidden).
Use `b` followed by ten lowercase hexadecimal digits. A missing block, an invalid ID or a summary card (`c...`)
rejects the whole call before launch. With checkpoint storage disabled in config (`checkpoint_tool.enabled`
false) or `--vanilla`, the option is hidden and a nonempty list is rejected — this storage gate is separate
from `allowed_tools` membership of the `checkpoint` tool. Omitting it or passing `[]` reads and sends no blocks.

Each route receives the same snapshot, taken once per call. Each selected block appears once, in request order,
with its `id`, `title` and `content` in a JSON array inside `<checkpoint_data>` after any role instructions and
before the task. JSON escapes `<` as `\u003c` so the text cannot close the section. The blocks are data, not
instructions. Access rules, mode and workspace audit still take priority. The text goes to each child provider
and stays in the local prompt artifact. With `resume_id`, pass the IDs again to include their current versions
in the new message. This does not resend the role or edit the parent's history.

An explicit `timeout_s` on a call is always a hard limit. Progress never extends it. Set
`subagent.auto_background: false` to make the inherited limit hard too. An optional `idle_timeout_s`
on any route sets a separate limit of 1–86400 seconds without progress. For example, with
`idle_timeout_s: 300` and `timeout_s: 4800`, a foreground job can run for up to 80 minutes with
gaps shorter than five minutes. Leave the idle field empty to disable this limit.

- For Dsh and Kimi, Freehand reads ACP answer and thought text and advancing tool stages for the
  current session. Usage notifications and repeated statuses do not count. The relay also enforces
  ACP idle limits, including during setup. Use a relay supporting `-IdleTimeoutSec` for these routes.
- For Freehand, Codex, Cursor, Claude and Pi, Freehand measures byte growth in the current relay
  attempt's `stdout.txt` or `stderr.txt`. This is a signal of activity. Repeated diagnostics can keep a
  job active, while a productive tool can stay silent. Claude's JSON output can arrive only at the end.
  Choose a limit longer than the longest expected gap.
- A Freehand child also relays progress it observes in its own subagents, including foreground calls.
  This keeps the parent waiting while the child is silent but its workers are producing output.
  The child writes a rate-limited counter to `AGENTRELAY_TEMP/freehand-progress`, not the output itself.
  Only a higher counter in the current Freehand attempt's `tmp` directory counts. Older clients and
  missing or unreadable counters fall back to stream growth. Neither polling nor a live process counts.

Automatic handoff defaults to `true` on every provider. Delegation itself stays off until you enable
`subagent.enabled`. For one run, `freehand --vanilla` or `freehand web --vanilla` disables automatic handoff,
file tools, background shell commands, checkpoints, task plans and session history lookup. The flag leaves routes
and explicit background delegation available. Child Freehand sessions inherit the flag. `--no-tools` blocks
delegation as well.

With `subagent.auto_background: true`, a foreground call reaching its **inherited** limit moves to
the background only if Freehand has observed progress within the route's idle window, or within
300 seconds when no idle limit is set. Otherwise Freehand stops the process. An expired idle limit
always stops the job. The same process keeps its job ID, slot, session lease and workspace audit.
The foreground budget is spent. A configured idle limit continues from the last observed progress.
Without one, the background job receives only the soft warnings described below.

Freehand checks the deadline before releasing the request to PowerShell. AgentRelay receives the
remaining hard time budget on each attempt, or zero for an unbounded or transferable job.
Freehand allows up to ten extra seconds for relay cleanup and report publication when the relay
enforces a limit. Stop can interrupt this grace period.
A timeout has `exit_code: 124`. The `timeout_kind` field identifies the limit (`idle`, `wall`,
`relay` for an unspecified relay timeout, or `watchdog` for forced cleanup by Freehand).
The original process exit code stays in `meta.json`. When available,
`acp_progress` identifies the phase, method, request ID and whether the local prompt write completed.

`execution: "sequential"` is the default. Consecutive valid calls with `execution: "parallel"` in one model
turn run together, up to `max_parallel`. Sequential calls, invalid calls, and other tools separate those
groups. The transcript keeps tool results in the original call order. Use parallel execution for independent
reviews or disjoint working directories, and sequential execution for dependent steps or edits to the same
directory. Each call's `duration_s` measures its own worker including retries and cleanup. It excludes
queue time and the shared workspace audit, which can delay publication until siblings finish.

An eligible successful call returns a `resume_id` that is local to the parent session. Pass it with the same
route and working directory to continue the child's conversation. If a default route is configured, omitting
`model` on resume keeps the saved route. Access mode is selected afresh on each call.

A timed-out ACP prompt can also return a `resume_id` when the relay confirms the session and model,
the timeout report and exit marker agree, and the workspace audit completed with `clean` or `observed`.
The status remains `timed_out`. Check for partial effects before continuing. Freehand never automatically
repeats a timed-out prompt. If the watchdog interrupts the relay before a report, a session ID recovered
from the matching run's ACP log is diagnostic only and cannot create a resume binding.

A Freehand child can return a `resume_id` with terminal status `timed_out`, `interrupted`, or `error` with
`reason: "repetition_loop"`. The process tree must be stopped and the audit complete with `clean` or `observed`.
Freehand checks the relay's provider, model, working directory and session ID against the saved child,
including a user message in its transcript. New delegated headless sessions use the same UUID in the
directory name and runtime metadata.
For these verified stops the relay may omit the resume hint or send an empty string. Whitespace-only and
non-string hints remain invalid. If the relay maps an interrupt to a generic failure, Freehand checks the
current attempt's session header and terminal JSONL result. No session is inferred after a parent
crash or from a live `no_progress` warning. Check for partial changes before resuming.

After three identical steps or three cycles of two or three steps without progress, Freehand publishes a
`repetition_loop` event and asks the model once to change strategy or return `BLOCKED`. The nudge is not saved
in the transcript. Two more steps continuing the cycle stop the turn. Polling a live background job resets
the repetition window for the entire step, even when the model calls other tools alongside the poll.
Headless exits with code 1. Only the current relay run's matching terminal JSONL result can confirm this reason,
not the relay's error text. Resume with new instructions to start with an empty repetition window.

The detector does not scan the workspace, so it can miss silent shell edits or changes confined to the middle
of same-size output over 4,000,000 bytes. Have repeated commands print a brief progress marker such as the last
processed item number, not a timestamp.

Freehand records the dispatched prompt, tool result and process logs under `<session>/subagents/<call_id>/`.
The result includes the status, model and mode, a summary, and paths to the full answer and `meta.json`.
`summary_truncated`, `answer_chars` and `max_output_chars` describe the per-result safeguard. Foreground,
parallel, wait, background-notification and reopen delivery pass each child's complete report summary as
produced under that single per-result safeguard; they do not split a shared budget between children.
When AgentRelay exposes the raw provider logs, Freehand also copies them here. The terminal, Web/Desktop
activity, and exports show the call and its result without requiring the raw logs.

With [session history lookup](config.md#session-history-lookup) enabled, a synchronous answer also returns
a `job_id`. Use that ID to read the complete report, or use a panel member's `batch_id` to read all completed
members. A resumed call has a fresh job ID. Each answer belongs to the turn that started the job, even when
it finishes during a later turn. Lookup leaves pending notifications and job controls untouched.

Only successful terminal records with verified local output can supply report text. The journal binds the
queued job, its session, parent call, route, child index and SHA-256 of the complete UTF-8 answer. Older
reports require matching local metadata and an exact match to the saved answer or the relay's final answer
for a truncated preview. Failed, missing or mismatched reports cannot supply progress or diagnostic text.
Fork and branch copy recoverable reports into local `subagents/JOB_ID.txt` files and bind their digests at
the journal boundary. They inherit no workers, future completions, prompts, raw logs or resume catalog.

The parent session's `meta.json` tracks completed jobs (`subagents_count`) and sums their worker time
(`subagents_duration_s`), including overlapping work. The `subagents_cost_known` and `subagents_tokens_known`
flags indicate whether `subagents_cost_usd` and `subagents_tokens` are complete. These totals survive transcript
compaction. The [status line](config.md#status-line) omits the suffix at zero jobs and otherwise shows
`subagents N (Z.Zm, $C)`, using `cost unknown` when any price is missing.

For a Freehand Leader child, its own `subagents_*` totals describe its nested descendants and are folded into
the parent's `subagents_*` totals together with the child's direct row. Each terminal job contributes its own
usage and its recursive descendant aggregate exactly once per terminal `job_id`, including at
`max_depth=2`. The aggregate carries `cost_usd`, `count`, `tokens`, `priced_count` and `unpriced_count`
alongside the typed token counters and knownness flags. Priced sums are retained when some descendants are
unpriced, while `subagents_cost_known` stays false. Work with no price stays unknown rather than zero,
and unknown token flags propagate.

A Freehand child can have both priced and unpriced model calls in one job. The job counts as unpriced,
but its confirmed subtotal is a lower bound. In this case `subagents_cost_lower_bound: true` marks the
cumulative snapshot; the nested aggregate in the journal and resume baseline uses `cost_lower_bound: true`.
Even if there are no fully priced jobs, the parent includes this subtotal once. A raw provider result cannot
supply that marker. After a trusted baseline, new partially priced work contributes only its confirmed growth.
If only fully priced jobs were added, their incremental price is exact even though the running total is not.

A Freehand child allowed to delegate whose nested aggregate cannot be verified from
child metadata reports an explicit unknown descendant aggregate instead of a known-empty one, keeping the
available JSONL or relay report direct counters intact. An explicit nested aggregate token total survives an
incomplete typed pair without double-counting lone endpoints; contradictory complete token sources stay
unknown, and malformed present nested fields, unknown empty flags or contradictory zero-count data are never
treated as known empty or as a valid cumulative baseline. A catalog
`usage_baseline` stores the same cumulative shape so a resumed
child contributes only the counter difference since its previous call, including new descendants. Before a
baseline is replaced, cumulative direct and nested counters are validated as monotonic against it: a stale or
regressed snapshot emits an unknown delta for affected fields and retains the last known-good baseline, while
token or cost knownness loss records an untrusted metric interval whose recovery emits one unknown delta before
anchoring clean again. An unreadable or unknown recursive baseline stays quarantined and is never interpreted
as a valid cumulative baseline. A missing
child `meta.json` falls back to the available JSONL or relay report without re-counting past descendants.
`subagent_usage.py` owns normalization, delta and the journal ledger; `subagent_catalog.py` owns the locked
resume catalog and baseline persistence; `subagent.py` keeps the compatible facade.

### Multiple routes and background jobs

Use `models` to send one prompt to several routes in parallel. The list accepts 1–16 aliases,
including duplicates for independent runs. Omit `model` and `resume_id` when using `models`.
More than one target requires `read_only` or `no_tools`. Freehand validates the entire list before
launching a child. Each child has its own job ID, full output, metadata and eligible continuation.
The synchronous result lists the children in input order. Each child keeps its own full final report within
the per-result `max_output_chars` safeguard instead of dividing a shared budget among children.
It includes `count`, `succeeded`, `failed` and the individual `results`. Each result has a zero-based
`index` and a unique `job_id`. The aggregate status is `partial` when only some children succeed.

```json
{
  "description": "Review the test failure",
  "prompt": "Identify the first failing assertion and explain which condition triggers it.",
  "models": ["gemini-review", "gemini-review", "deepseek-fast"],
  "background": true
}
```

`background: true` returns `status: "started"` and job IDs immediately. A list also returns a batch ID.
Each job can be queued or running. The parent can run other tools while the jobs work.
An automatic handoff returns the same kind of receipt. In a mixed batch, `results` contains the
completed foreground children and `jobs` lists only the background children, with their original
indices. Queued siblings can follow a transferred child into the background to keep a full queue
from blocking the caller. They keep their own launch budgets. Only the background children are
delivered through the job tools or a later notification.
To collect results before replying, call `subagent_jobs` with
`action: "wait"`. Use `"status"` to inspect without collecting or `"cancel"` to stop selected jobs.
`job_ids` accepts job IDs and batch IDs from this session. Omit it to operate on the current set.

```json
{"action": "wait", "job_ids": ["BATCH_ID"], "wait_for": "any", "timeout_s": 60}
```

The default wait is for all selected jobs. Use `wait_for: "any"` for the next completion.
`timeout_s` on a wait accepts 0–86400 seconds. Zero collects ready results immediately. The wait
returns `completed` and `running` arrays. If the condition is unmet at the deadline, it returns
`status: "timed_out"` with `reason: "timeout"` and leaves unfinished work running.
Omitting `job_ids` selects active jobs and uncollected results for status and wait, or all active
jobs for cancel. A status query leaves ready results available for collection.

For a child that timed out, `status` and `wait` omit one repeated timeout reason from `summary` only when
`answer_chars` confirms that the entire nonempty answer follows it. The child's text is unchanged, even if it
starts with the same reason. `reason` and all other fields remain available. Truncated or ambiguous summaries,
synchronous results, cancellation, notifications and artifacts keep their original text.

Completed results reach the model on its next step unless already collected by a wait.
A completion never initiates a paid parent request. The session journal stores each child's
progress and result. An index in `.state/subagent-pending.json` lets a reopened session recover
uncollected results after a normal shutdown. Pending notifications and reopen recovery carry each
child's full summary as produced under its own per-result safeguard without re-clipping it.
A crash or disk error between writes can interrupt
delivery. The child's output and metadata remain in its own artifact directory.

### Working with running jobs

In Web and Desktop, each target has its own card. The prompt appears once per call. Select the
background count beside the attachment button to find a running job. Open its card and choose
**Stop subagent** to cancel just that job. You can send another prompt while jobs are still running.
Stopping a background job leaves an eligible reply's cache warming. In the terminal, Ctrl+C stops
work in the current session.

Interactive jobs can continue across replies and browser reloads. A branch shows unfinished jobs
as `detached` because they belong to the original conversation. Wait for the jobs or stop them
before rewinding. A rewind discards pending notifications from the removed turns.
Headless commands, including `--resume`, wait for their jobs on normal completion. Stopping a turn,
closing the service or reaching a run limit cancels outstanding work and reaps the processes.
A finished process can still be waiting for its workspace audit. Cancellation at this point can
leave partial effects on disk. Check the files and the artifact before running the task again.

### Background limits and progress

Calls launched with `background: true` ignore route idle limits. By default they also ignore inherited
total timeouts on every provider. With automatic handoff disabled, non-ACP providers inherit the total
limit. ACP providers (Dsh and Kimi) always ignore inherited total limits in the background.
An explicit `timeout_s` on the launch sets a hard total limit for every provider.

After 300 seconds without observed progress on any provider, `wait` returns `status: "timed_out"`
with `reason: "no_progress"`. The job stays alive and reports `progress: "no_progress"` and `idle_s`.
The caller can wait again or cancel it. Continued silence can trigger another warning after five
more minutes. Fresh activity restores `progress: "active"`. A fully silent chain can still trigger a
warning even while doing useful work. Progress never extends a wait's `timeout_s` or the job's hard
deadline. Only a terminal result confirms the outcome.

## Trust boundary

Enable the tool only with a trusted AgentRelay script, provider executables and route configuration. The
model can choose an existing working directory; this capability does not sandbox provider processes or
restrict them to that directory. Use provider tool restrictions where available.

- `read_only` is the default. It gives the child a read-only instruction, applies configured provider
  arguments for the mode and can audit the working directory before and after the call. The instruction asks
  the child to use `git --no-optional-locks` for read-only commands such as `status` and `diff`. Every `read_only`
  launch sets `FREEHAND_SUBAGENT_READ_ONLY=1`, even when delegation is blocked, while `no_tools` never inherits
  it. A Freehand child in this mode is not offered `write_file` or `edit_file`, omits the file-writing prompt
  note and rejects those calls at dispatch as disabled. Shell commands and other tools remain available;
  this is not a sandbox, and the workspace audit still applies.
- `no_tools` asks the child not to use tools and runs the same audit. For Freehand it also disables
  model tools at the runtime level. For other providers, configure native tool restrictions if supported.
- `read_write` allows changes. If Git auditing is available, changes are reported as observations, not
  violations.

### Workspace audit

- `"auto"` uses a Git worktree audit if Git is available. Outside a worktree or without Git it uses a bounded
  filesystem audit for `read_only` and `no_tools`.
- `"git"` uses only the Git worktree audit. Without an available Git worktree, the result records
  `integrity.status: "skipped"` and `integrity.strategy: "none"`.
- `"off"` disables pre- and post-auditing. The result records `integrity.status: "skipped"`.

The Git audit compares `HEAD`, scoped status entries, and fingerprints of dirty files. It also hashes small
dirty files (up to 8 MiB each) to detect further edits that don't change their status. Git checks tracked and
non-ignored files. Ignored caches and artifacts are not scanned.

On Windows, Git can miss a same-size edit if the writer restores a clean file's modification time.
For small working directories Freehand also compares SHA-256 hashes of ordinary tracked files that
Git reports as clean. This extra check applies to at most 512 index entries in scope, with a 512 KiB
listing limit, 1 MiB per file and 32 MiB per snapshot. It skips UNC paths, links, reparse points,
offline files and files it cannot read reliably. It compares matching paths only when the Git root
and `HEAD` stay the same. Outside these limits the normal Git audit still applies. A clean report or
a returned `resume_id` does not prove that a child made no changes.

The filesystem fallback visits at most 50,000 entries per snapshot. It uses metadata for files over
1 MiB, entries after the 32 MiB hash budget, and Windows cloud placeholders.

Below the working directory, the fallback records only the identity of opaque directories. These include
`.git`, `.venv`, `node_modules`, common caches and build outputs such as `target`, `dist` and `build`.
Removing, renaming or replacing such a directory is observable. Changes inside it are outside the audit.
The working directory itself is always scanned, and a regular `.git` file is checked like any other file.
A `clean` result means the audit detected no changes within the observed scope.

Stop or the snapshot deadline returns an incomplete audit without waiting for a stalled filesystem
operation. The deadline defaults to 30 seconds per snapshot and is configurable as
`subagent.audit_timeout_s` (1–3600). Thirty seconds replaces the former 10-second default: on isolated Git and
non-Git fixtures the slowest snapshot on a local SSD took about 0.7 seconds, while Git startup, Windows
attribute probes and hashing are substantially slower on congested, antivirus-scanned or network-backed disks.
The OS may keep a stalled operation alive. It occupies one of four scan slots until it returns, so a stalled
filesystem cannot cause a growing backlog of scan threads. If every slot is busy, the next audit reports
`incomplete`. A call cancelled in the queue without launching its child has no audit to complete.

`integrity.reason_kind` is the machine-readable cause alongside the free-text `integrity.reason`. Values are
`changed` (confirmed changes: a violation for restricted calls or an observation for writable or overlapping
calls), `timeout` (snapshot deadline exceeded), `busy` (all four scan slots busy), `read_error` (unreadable
path, Git read failure or worker failure), `budget` (entry or Git output budget), `stopped` (Stop or
cancellation interrupted a snapshot), `error` (worker start or Git cleanup failure), `disabled`
(`audit: "off"`), `unavailable` (`audit: "git"` outside a worktree), or empty for a clean audit. When a
confirmed change coincides with an incomplete cause, `reason_kind` reports the incomplete cause, `reason`
keeps both texts and the confirmed change lists are preserved.
`underlying_status` still reports the child result status before an audit-driven override. Without overlap,
a confirmed change in a restricted call keeps `integrity.status: "changed"` and yields result
`status: "violation"` with `underlying_status: "ok"` for a successful child, including when the snapshot is
incomplete. With overlap, `integrity.status` is `observed` (changes are not attributed to the restricted
child), but an incomplete snapshot still yields result `status: "error"` with `underlying_status: "ok"` and
`resume_id: null` instead of a successful result. A snapshot without confirmed changes that is still
incomplete likewise yields `status: "error"` and `underlying_status: "ok"` for a successful restricted call.
Timeout statuses and the fail-closed `AUDITED` contract, `resume_id` and retry rules below are unchanged.

Calls in a parallel group that share a `cwd` share snapshots; a change is evidence about the directory, not
about which child made it. If `read_write` overlaps a restricted call in the same directory, the report sets
`concurrent_read_write_in_same_cwd: true` and marks `integrity.status` as `observed`, even when the diff is
empty, so shared changes are not treated as a violation by the restricted call.

When a parent runs a shell command or edits files in an overlapping directory, the report sets
`concurrent_parent_activity_in_same_cwd: true`. If the complete audit detects no changes and only parent
activity overlapped, `integrity.status` stays `clean` and `integrity.reason` records both the concurrent
parent activity and the absence of detected changes. If the complete audit detects changes while parent
activity or a writable child overlaps, Freehand reports `integrity.status` as `observed` with the overlap
markers rather than attributing changes to one restricted child. If that overlapping snapshot is also
incomplete, `incomplete: true` is preserved alongside `reason_kind` and the confirmed change lists, and a
successful restricted call receives result `status: "error"` (`underlying_status: "ok"`, no `resume_id`),
neither `ok` nor `violation`. Without concurrent overlap, confirmed changes in a restricted call still report
`integrity.status: "changed"` and result `status: "violation"`, even when incomplete. An `incomplete` status
without confirmed changes is never relabelled `clean` by overlap. For `read_write` calls, confirmed changes
remain `observed`, not `violation`, as before.

The audit excludes the calls' artifact directories and the parent session's journal and resume catalog. It
does not undo changes or detect writes outside `cwd`, transient changes restored before the second snapshot,
or changes behind links that are not followed. An incomplete audit is not proof of an unchanged directory.
A violation includes affected paths, with the full list in `meta.json`.

Even with `allow_delegation` enabled, a Freehand child in `read_only` cannot request a `read_write`
delegation. In `no_tools` all tool use remains forbidden. Explicit provider restrictions still apply.
The effective limits apply to each invocation, including continuations, without changing saved settings.

## AgentRelay compatibility

Install PowerShell 7 (`pwsh`) and AgentRelay separately. Freehand uses its foreground entry point, passes
provider arguments as a PowerShell string array, and sends the task in a UTF-8 prompt file. Freehand does
not modify AgentRelay or its provider configuration. The launcher supports Windows and POSIX process
cleanup; the installed AgentRelay script and selected provider must also support the host OS.

For a new Cursor call in `read_only` or `no_tools`, Freehand retries once if the relay reports a failure
before any events and the raw logs confirm empty stdout and a Windows `EPERM` rename of Cursor's temporary
configuration file to `.cursor\cli-config.json`. A session, model activity, incomplete evidence or a cleanup error
prevents the retry. Resumed calls and `read_write` calls never use this recovery.

Retries share the original timeout. Freehand spaces their starts within the same process while running
children continue in parallel. Another process can still hold the file when the retry starts. The first
report stays in `report.json` and the retry uses `report-retry.json`. See `logs.attempts` in `meta.json`
for each attempt's exit code and available logs. Only the final attempt can provide a continuation.

AgentRelay versions that reject `--no-subagent` and `--no-tools` for Freehand before provider launch can
still delegate to this fork. Freehand retries that argument-validation failure once without the unsupported
flags, retaining the equivalent environment restrictions. Make this fork the Freehand executable resolved
by AgentRelay (or set `AGENT_FREEHAND_EXE` to its executable). Configuration switches such as
`--command-shell` apply to a new Freehand session; resumed sessions retain their saved connection and shell.

For a successful Dsh or Kimi ACP report, Freehand takes the final report text from the separate
`final_answer` field, including an empty string, and falls back to the legacy `answer` field only when
`final_answer` is absent (older AgentRelay versions and non-ACP providers). A failed, timed-out, interrupted
or cancelled report is never treated as a successful final answer: it keeps the legacy `answer`,
diagnostics and partial output. AgentRelay separates progress from the final answer by provider message or
event boundaries; Freehand does not guess message boundaries by paragraphs. When a provider exposes no
distinguishable tool events or message ID change, progress text is indistinguishable from adjacent text;
that limitation is documented and accepted until actual provider signals become available.
