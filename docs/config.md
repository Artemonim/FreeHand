# Configuration

Freehand stores its files under `~/.freehand/` (or `$FREEHAND_HOME`). It also reads shared personal skills
from `~/.agents/skills/` even when `$FREEHAND_HOME` is set.

| Path | Contents |
|---|---|
| `config.json` | your settings: the defaults of new sessions, and how the interface looks |
| `auth.json` | credentials (mode 0600): the ChatGPT sign-in and API keys saved with `freehand login` |
| `AGENTS.md` | your own instructions, given to the model at the start of every session |
| `skills/` | your skills (see [Skills](usage.md#skills)) |
| `sessions/` | one directory per session |
| `workspaces/` | persistent working directories for No project sessions; kept when conversations are deleted |
| `models.json` | cached model list and context windows |
| `history` | what you typed, for the up arrow |

## `config.json`

Freehand stores settings and folder trust decisions in one JSON object. The default for new sessions is the
profile named by `active_connection`. Each ID in `connections` has a display `name`, a `config` object and an optional
saved list of `models`. Up to 100 profiles can be saved. For example, a local configuration can look like this.

```json
{
  "connections_version": 1,
  "active_connection": "local",
  "connections": {
    "local": {
      "name": "Local",
      "config": {
        "provider": "openai-chat",
        "api_base": "http://localhost:11434/v1",
        "auth": "none",
        "model": "YOUR_LOCAL_MODEL_ID"
      }
    }
  },
  "bash_timeout_s": 120
}
```

Replace `YOUR_LOCAL_MODEL_ID` with an ID served by the local endpoint. Keep API keys in the credential store or
environment. The only key reference in a profile is its variable name.

The CLI and Web server upgrade existing files on startup. Settings writes also check the file under the same
lock. Reading settings or listing profiles alone leaves the file untouched. Before publishing an upgrade, Freehand
saves the original bytes in `config.json.pre-reborn.bak` beside the file. An existing backup stays intact.

If a flat setup differs from a saved profile, the profile keeps its ID, settings, model list and title references.
The flat setup becomes the default through an exact match or a separate profile. If a nested legacy profile was
already in effect, it stays active with a warning and the supported flat setup (complete or partial) remains
separate and inactive. A file with just the nested profiles keeps its selected default.
Global settings such as `prompt_cache`, `session_titles` and `title_model`
stay at the top level. Cache profiles retain their model and route keys and their existing fallback rules.

Invalid JSON, duplicate keys, an unsupported schema version, an ambiguous default or insufficient space for a
profile stop the upgrade. Freehand reports the problem and leaves the original in place. Fix the file and restart,
or open **Service health** in Web to back up and reset an invalid configuration. For a failed backup or write,
check permissions and disk space before retrying.

### Model and provider

These keys belong in `connections[ID].config`. Change the default by setting `active_connection` to an existing ID.

| Key | Values | Default | Meaning |
|---|---|---|---|
| `provider` | `openai-responses`, `openai-chat` | `openai-responses` | API for new sessions |
| `model` | model ID | `gpt-6.1-sol` for Responses | `--model` overrides `/model` |
| `reasoning_effort` | `low`, `medium`, `high`, `xhigh`, `max` | `high` | set by `/effort`, overridden by `--effort` |
| `service_tier` | a tier name or `null` | none | `openai-responses` only: explicit processing tier; unset omits it |
| `api_base` | a URL | the provider's own | where requests go; the OpenAI ones include `/v1` |
| `api_key_env` | a variable name | the provider's own, at its own address | which key signs requests (see below) |
| `auth` | `auto`, `chatgpt`, `api_key`, `none` | `auto` | `auto` uses the ChatGPT sign-in if available, else the key |
| `request_extra` | an object | none | `openai-chat` only: extra fields for every request |
| `context_window` | tokens | automatic | model context size |
| `max_output_tokens` | tokens | automatic | output limit |
| `model_options` | an object keyed by model ID | none | per-model limits, effort, tier and request parameters |

The following settings stay at the top level.

| Key | Values | Default | Meaning |
|---|---|---|---|
| `mid_turn_steering` | `auto`, `true`, `false` | `auto` | [Steering](usage.md#steering-a-running-response) |
| `bash_timeout_s` | seconds | `120` | foreground limit when the model omits the command timeout |
| `request_max_retries` | 0–100 | `4` | retries for HTTP 5xx and failed request connections |
| `stream_max_retries` | 0–100 | `5` | retries for interrupted responses, per transport |
| `unbounded_connection_retries` | boolean | `true` | keep waiting for a lost remote network until stopped |
| `stream_idle_timeout_ms` | milliseconds | `300000` | response timeout, quadrupled for keep-alives alone |
| `retry_budget_s` | seconds or `null` | `null` | optional cap on accumulated retry waits, excluding request time |

See [Providers](usage.md#providers) for login commands and local server examples. Kimi Coding uses
`openai-chat` at `https://api.kimi.ai/coding/v1` with `KIMI_CODE_API_KEY`. The `k3.1-pro` model requires
thinking and accepts `low`, `high` or `max`. Other effort values fall back to `high`.

`--connection ID_OR_NAME` selects a saved profile for one new headless session. `--provider` overrides the API.
`--auth auto|chatgpt|api_key` overrides the authentication mode. Only the official OpenAI Responses endpoint
accepts ChatGPT sign-in. See [choosing a connection](usage.md#choosing-a-connection).
In Responses WebSocket mode, steering sends a message typed
during a response into that response. `auto` enables it for interactive GPT-6 sessions at `api.openai.com`.

An explicit provider or address change clears inherited credentials from the previous service. Name a key
variable specifically for the destination if it needs one.

### Comparing tool configurations

File tools, background commands, automatic command handoff, checkpoints and task plans are on by default.
Delegation stays off by default. When enabled, it supports automatic handoff on every provider.

Run `freehand --vanilla -p "TASK"` or `freehand web --vanilla` to disable file tools,
background commands, checkpoints, task plans and automatic subagent handoff for this process. `freehand --vanilla web`
works too. The switch preserves configured subagent routes and explicit background delegation.
Use `--no-subagent` to disable delegation, or `--no-tools` to disable all tools, including shell and image access.

The switch sets `FREEHAND_VANILLA=1` for the run. Child Freehand processes inherit it even with a restrictive
shell environment policy. It also applies to resumed sessions and live settings refreshes. It leaves saved
settings unchanged, so resuming without the flag or environment variable restores the configured behavior.

### Background commands

The default setting in `~/.freehand/config.json` is:

```json
{"bash_jobs": {"enabled": true, "auto_background": true}}
```

The model can pass `background: true` on `bash`, `powershell` or `cmd`. A foreground command continues in the
background when its timeout expires. Set `auto_background` to `false` to terminate it on timeout while retaining
explicit background commands. Set `enabled` to `false` to restore the base command schema and termination on
timeout, and hide `bash_jobs`. Both settings must be booleans.

Ordinary foreground commands with `auto_background: false` use `<session>/log/outputs/tNNN_cK.txt` directly.
Explicit background commands and foreground commands eligible for automatic handoff write directly to
`<session>/bash_jobs/<job_id>/output.log`. On natural foreground completion, Freehand atomically moves the log
to the standard foreground path. If the move fails, the log
stays in place and the journal records its actual path. A background handoff keeps the original log and returns
`running_in_background` with the job ID, log path and a bounded tail. The full log can grow without a size limit.

Use `bash_jobs` with `status` or `tail` to inspect jobs, `wait` to collect results, or `cancel` to stop command trees.
Uncollected results appear at the next model step. Completion alone never starts a model call. Jobs can run
between interactive turns. Headless runs stop remaining jobs on exit, so wait for required work before replying.

### Subagent routes

The optional `subagent` tool is off by default. In `subagent.models`, each alias can supply instructions
for the child. For example, configure a reviewer with a shared guide and a route-specific checklist.

```json
{
  "subagent": {
    "enabled": true,
    "auto_background": true,
    "models": {
      "reviewer": {
        "provider": "Codex",
        "model": "YOUR_MODEL_ID",
        "prompt_file": "skills/review/SKILL.md",
        "prompt_files": ["skills/review/checklist.md"],
        "system_prompt": "Include the affected file and line for each finding.",
        "allow_delegation": false
      }
    }
  }
}
```

On a new call the child receives `prompt_file`, then `prompt_files` in list order, then `system_prompt`.
All three are optional and may be `null`. Paths expand `~` and resolve relative to `FREEHAND_HOME`
(default `~/.freehand`), independent of the project directory. Files must be readable regular UTF-8 files
with or without a BOM. An invalid or missing file stops the call before AgentRelay starts.
With `resume_id`, Freehand skips the role files and inline text already in the conversation.

`allow_delegation` defaults to `false`. Turning it on lets the child delegate subject to its access mode
and provider restrictions. Freehand still enforces `max_depth`, read-only access for nested delegations
from `read_only`, and the tool ban in `no_tools`. See [Delegating to subagents](subagents.md) for relay
setup, trust boundaries and artifacts.

`subagent.audit` selects `"auto"` (default), `"git"`, or `"off"`. `subagent.audit_timeout_s` (1–3600,
default `30`) bounds each workspace audit snapshot and any background checkpoint scan; see
[Delegating to subagents](subagents.md#workspace-audit) for the checks and failure semantics.

`subagent.max_output_chars` (1–1,000,000, default `1,000,000`) applies as a per-result safeguard to each
delivered subagent summary. Explicitly saved values, including small limits, are preserved. Above the
limit the summary is marked truncated and names the full artifact path while `output.txt` keeps the
complete answer. See [Calls and artifacts](subagents.md#calls-and-artifacts). A successful Dsh or Kimi
ACP report supplies its final text in `final_answer`; Freehand uses legacy `answer` only when that key is
absent.

Every route accepts `timeout_s` and `idle_timeout_s` in seconds (1–86400). The total limit defaults to
`subagent.default_timeout_s` (600). The idle limit is off by default. Dsh and Kimi count ACP text,
thoughts and advancing tool stages. Other providers count growth of their own stdout or stderr.
This measures activity and can miss silent work, including Claude calls that emit only a final JSON result.

With `subagent.auto_background: true` (the default), a foreground job reaching its inherited limit
continues in the background if it made progress within the idle window, or the last 300 seconds
when idle is unset. The same process keeps any hard idle limit. An idle timeout stops the job.
An explicit `timeout_s` on the call always remains hard. Calls launched directly in the background
ignore route idle limits. They ignore inherited total limits on Dsh and Kimi, and on every provider
with `auto_background` enabled. On all providers, waits can report `no_progress` every 300 seconds of silence
without cancelling the job. See [Background limits and progress](subagents.md#background-limits-and-progress).

### Image input

The built-in `view_image(path)` accepts PNG, JPEG, GIF and WebP files. Relative paths start in the session working
directory. Absolute paths can point outside it. The tool sends the original file without resizing.
`image_max_bytes` (default 4,000,000 bytes per file) applies to `view_image`.
Set it in the session's own `config.json` or the standalone runtime's `config.json`. New sessions do not inherit
this setting from `~/.freehand/config.json`.
Web and Desktop message attachments have a fixed limit of 4,000,000 bytes per image.

When known, input modalities from the local model catalog appear in the first message. This hint can be stale or
differ from the active route. It never disables the tool. If the API rejects image input, Freehand can remove
images from the transcript and retry. Image usage is measured in visual tokens, independently of base64 length.

### Native file tools

File tools are on by default. Turn off **File tools** in **Settings → General** or add
`"file_tools": {"enabled": false}` to `~/.freehand/config.json`. Sessions inherit this setting on each turn.
A session's `file_tools` object overrides it until removed. The standalone runtime reads only its local `config.json`.
`--no-tools` disables both tools even when enabled here.

`write_file` creates parent directories and writes UTF-8 text, replacing the file atomically by default.
Append mode adds bytes directly. `edit_file` applies a sequence of exact replacements in memory and saves
once, preserving the UTF-8 BOM and line endings. Each match must be unique unless the edit sets
`replace_all` to `true`. A failed match leaves the file unchanged. Large diffs are saved in the session's
`log/outputs/` directory.

These tools use your account's permissions and bypass shell hooks. Relative paths start in the working
directory. Absolute paths and paths outside that directory are allowed. See the [security model](security.md).

### Session task plan

The `todo` tool is on by default (`"todo_tool": {"enabled": true}`). Turn off **Task plan** in
**Settings → General** or set `"todo_tool": {"enabled": false}` in `~/.freehand/config.json`. Managed sessions
inherit changes on the next user turn unless their own `config.json` overrides the setting. The standalone runtime
reads only its local configuration. Disabling the tool, including with `--vanilla`, `--no-tools` or
`FREEHAND_DISABLE_TOOLS=1`, hides the tool and progress, rejects calls and leaves the saved plan intact.

Freehand stores the ordered task array in `<session>/todos.json`. A typical call to the tool looks like this.

```json
{"action":"upsert","todos":[{"id":"review","title":"Review the changes","status":"in_progress"}]}
```

- `read` and `list` return the plan. A missing file means an empty plan.
- `replace` takes a nonempty `todos` array and replaces the entire plan.
- `upsert` takes a nonempty `todos` array. It replaces matching items in place, including their optional fields,
  and appends new items in the order supplied.
- `clear` saves an empty array. Only `replace` and `upsert` accept `todos`. No action accepts a path.

Each item requires a unique nonblank `id` without surrounding whitespace (up to 64 characters), a nonblank
`title` (240) and a `status` of `pending`, `in_progress`, `completed` or `blocked`. Optional fields are `note`
(1,024) and `blocked_reason` (512). All fields are strings. Freehand rejects unknown or duplicate fields and checks
the complete resulting plan against both limits of 32 tasks and 8,192 bytes of compact UTF-8 JSON before atomic
replacement. A failed update leaves the file unchanged. If the file is unreadable, repair it or move it aside
before using the tool, even to clear the plan.

Each ordinary model request includes the current nonempty plan as JSON data at the end of the system prompt.
It counts toward the context budget. The snapshot stays out of the transcript and the separate summary request.
Tool calls and their results remain ordinary conversation history. The first request after compaction, a checkpoint
or a restart uses the saved plan. Clear the plan or disable the tool to remove the snapshot from subsequent requests.

Web and Desktop show the completed count, any blocked tasks and the first task in progress above the message box.
A branch starts with an independent copy of the current plan, even when branching from an earlier reply. Rewinding
the conversation or files keeps the current plan. The interface and the model see a reminder until the next update.

### Model-requested checkpoints

By default, the model can shorten its active history with `checkpoint`. To disable it, add
`"checkpoint_tool": {"enabled": false}` to `~/.freehand/config.json`. Managed sessions pick up changes on the
next turn unless their own `config.json` overrides it. The standalone runtime reads its local configuration only. Both
`--no-tools` and `FREEHAND_DISABLE_TOOLS=1` disable the tool.

The model calls `checkpoint` alone with a nonempty string `summary`. The optional `keep_recent_turns` is a
non-negative integer (default `0`). Freehand keeps every original user message, including images and repeated
messages, and retains the requested number of recent user turns in full. Older assistant output, tool pairs,
notes and previous summaries can be discarded. The model should include any details it still needs in the
summary. The summary remains in the tool call, paired with a `[harness] checkpoint` result. This requires no
separate summarization request and works independently of [automatic compaction](#optional-context-compaction).

Freehand refuses to compact history with missing tracked originals, unpaired tools, or a pending or concurrent
manual edit. If there is nothing to remove, the tool reports `noop`. Freehand writes the new `transcript.json`
atomically and keeps the previous accepted history for rollback if the API rejects the change. You and the
model can still edit `transcript.json` manually.

### Models settings (web and desktop)

**Settings → Models** manages named connections, each with its own protocol, endpoint, authentication,
default model, effort and model-specific overrides. **Add connection** starts with a built-in service,
ChatGPT sign-in, Ollama, LM Studio or a custom compatible endpoint. Give each connection a recognizable name;
two connections may use the same model ID without sharing their settings.

1. Choose a preset and name the connection. Edit the protocol, endpoint, key variable or extra request parameters.
2. Save a key, refer to an environment variable, sign in with ChatGPT through **Accounts and keys**, or use
   no authentication for a local OpenAI-compatible server. ChatGPT sign-in requires the official Responses
   endpoint.
3. Save the connection. **Load models** explicitly refreshes **that saved connection's** model list, even when
   another connection is the default. Save connection or credential changes first. Select a model or type its exact ID.
   Discovery is not an inference request and cannot prove that a returned model will accept an inference call.
4. Save the chosen model, then choose **Make default**. Adding or editing a non-default connection does not
   silently change the default. A new connection can instead opt into **Use for new conversations** when saving.

Selecting another saved connection edits it; it does not activate it. Switching defaults retains every connection's
settings. The default connection cannot be deleted until another default is selected. Deleting a profile retains
its saved keys (which may be shared) and existing conversations. Unsaved edits are confirmed before switching
connections or service presets, and failed saves retain the draft and typed key.

On the new-session page, the composer's model picker lists the other saved connections' models in a group under
each connection's name; picking one there makes that connection the default, like **Make default** here, and uses
the model for the new conversation. A connection without a default model gets the picked model saved as its
default in the same step.

**Model list** under an open connection keeps the connection's own model list: tick the models to offer (what the
last connection check found, plus names typed into **Add model ID**) and **Save list**. The list is stored beside
the profile's `name` and `config` in `config.json` (a `models` key), and the composer's model picker — in a
conversation and on the new-session page — then offers exactly that list without asking
the service. **Use the service's list** removes the key and pickers ask the service again; the connection check and
**Load models** always ask the service live.

**Model limits** are visible beside the model picker. Choosing or typing a known model ID fills its context
window and output token limit from a bundled models.dev snapshot and the local metadata cache. This also works
before a new connection is saved, without fetching a remote model list. Unknown IDs remain usable: enter the
service's limits yourself or leave them empty. No model request or catalog download happens to fill these fields.

Automatic values, including edits to those suggestions, are saved **for the selected model only**. Existing
connection-wide limits and manual entries are kept; switching models never overwrites a manual edit. The
**Per-model overrides** editor also accepts effort, Responses processing tiers and Chat Completions request
parameters for exact model IDs.
Empty override fields inherit the connection default. An extra-parameters object replaces the connection-level
object rather than deep-merging it. An empty context window uses the model catalog; an empty output limit uses
the runtime default. ChatGPT sign-in ignores the output-token request limit. Extra request parameters are Chat
Completions only, not a generic parameter surface for every protocol.

Catalog values are suggestions, not a guarantee of your endpoint's allowance. When the same model ID has
conflicting catalog entries, the snapshot uses the smallest reported limit; adjust it to match your service.
`freehand models --sync` explicitly refreshes local context windows, output limits, capabilities and pricing.
Saved model overrides still take precedence and are not rewritten by a sync. Context lookup retains its existing
cache and built-in-table precedence, with the bundled snapshot as an additional offline fallback. This does not
enable context compaction; that remains a separate setting.

The snapshot ships with the Python package and desktop app; builds and normal use do not download it. Maintainers
can update it with `uv run python scripts/model-metadata.py`, or generate it offline with
`uv run python scripts/model-metadata.py --source /path/to/api.json`. The same input produces the same file.
Custom request headers, capability declarations, pricing editors and named parameter variants are not implemented.

Editing a profile in Settings leaves existing conversations on their saved connection snapshots.
In an **open conversation**, the composer lists models by connection. Selecting a connection, model or effort
changes only that conversation, even when it uses the default connection. A selection during a turn takes
effect before the next queued message. Another connection pick replaces the entire pending selection.
Subsequent model and effort picks use that selection, even if the saved profile changes or disappears.

Switching between Responses and Chat Completions converts the conversation and its rollback history.
Freehand keeps messages, images and tool results and reports that provider-specific reasoning was discarded.
During conversion, temporary copies in the session's `.state` directory protect the original files.
If conversion is interrupted, the next holder of the session lock restores the originals before proceeding.
The next message shares the conversation history with the selected service.

Credentials are stored in `auth.json`, not profile configuration. Custom connections without an explicit key
variable receive a separate generated variable. Environment variables take precedence over saved keys; the UI
shows which source is used but never returns the key. An empty key field preserves the saved key. The optional
**Remove saved key** switch applies on save: it does not unset an environment variable, and all connections and
existing conversations sharing that variable will be affected. Credential and configuration files are separate
writes; a configuration-write failure after a credential change is reported explicitly, not treated as an atomic save.

**Advanced** edits the selected profile. Retry and shell limits remain shared. Opening Settings does not trigger
discovery or inference. When changing the endpoint, explicitly choose the key variable for the new service.

Freehand preserves unsupported profiles, including `gateway` settings, and displays a warning. Select a supported
connection for new sessions. See [Continuing a legacy conversation](usage.md#continuing-a-legacy-conversation)
to copy an existing conversation.

### Responses processing tier

**Settings → Models → Processing tier** sets `service_tier` for an OpenAI Responses connection, independently of
model and reasoning effort. Web and desktop use the same setting; the conversation's model picker is unchanged.
**Unspecified (server default)** removes the setting and omits the request field. It is not the same as explicitly
choosing **Standard (default)**. A per-model tier overrides the connection's tier; **Inherit connection** (an absent
or `null` model option) restores inheritance. Switching models restores that model's override or the connection default.
Saving affects new conversations only; existing conversations retain their connection snapshot.

For CLI/headless use, set these fields inside the connection's `config` object for new sessions. To change
one existing session, set them in that session's own `config.json` before resuming it.

```json
{
  "provider": "openai-responses",
  "service_tier": "priority"
}
```

Unset or `null` omits `service_tier`; an explicit value is sent unchanged, including over WebSocket transport.
Freehand does not change model, effort or authentication, silently downgrade the tier, or retry a rejected tier
without it. The service decides availability and actual processing; requesting a tier does not guarantee it is used.
`request_extra` remains Chat Completions only; this setting does not add a tier to Chat requests.

Authentication differences (official documentation checked 2026-12-03; no live inference probe):

- **OpenAI API key:** [Fast mode](https://developers.openai.com/api/docs/guides/fast-mode) documents both
  `priority` and `fast` on supported models, at a per-token premium over Standard. The
  [Responses reference](https://developers.openai.com/api/reference/resources/responses/methods/create) also lists
  `auto`, `default`, `flex`, `scale` and `ultrafast`; access and availability vary. With no tier supplied, OpenAI uses
  project defaults, which may themselves enable Fast mode. Its response can report a different actual tier, for
  example `default` after a service-side downgrade. Freehand's local token-cost estimates are not a tier-aware bill.
- **ChatGPT sign-in:** uses the same public Responses endpoint but draws on ChatGPT plan usage, not API-key billing.
  The [plan API requirements](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations)
  require `store: false` and `stream: true`, and reject fields such as `max_output_tokens`; Freehand preserves these
  restrictions. They do not list `service_tier` as unsupported, but do not explicitly confirm `priority` availability
  or its plan-usage treatment either. **Priority on ChatGPT plans is unconfirmed**, not implied by API-key support.
  Freehand forwards an explicitly chosen tier with either authentication method and surfaces any service rejection;
  it never falls back to an API key to obtain a tier. Leave it unspecified if unsure.
- **Compatible Responses services:** support and pricing are defined by that service. Saved tier names not in the
  dropdown are preserved; Freehand does not maintain a model-specific tier allowlist.

### Retries and recovery

Requests use exponential backoff starting at 200 ms with ±10% jitter. Server `Retry-After` seconds or HTTP dates
are respected without shortening a long delay. After HTTP retries, only server advice permits another batch of
5xx requests. HTTP 429 responses and interrupted streams use `stream_max_retries`. A 429 without
`Retry-After` uses the same backoff even when the provider omits the error code or sends a numeric code.
Known terminal codes, including exhausted quota and billing errors, stop retries. An expired ChatGPT
access token is refreshed once.

When a remote connection cannot be established, the default is to keep the turn alive: after request retries,
wait 5, 10, 20, 40, then 60 seconds between new batches. Stop interrupts the wait immediately. Set
`unbounded_connection_retries` to `false` for bounded unattended runs. A refused local endpoint stops after
three attempts so the missing server can be fixed. A configured `retry_budget_s`, including an older session's
300-second default, remains an additional cap on waits; it is not a wall-clock deadline. Existing sessions keep
their saved configuration. Change the connection defaults in Settings for new conversations.

WebSocket failures can fall back to HTTPS. The interface announces the switch. Web and Desktop
show retry counts, waits and diagnostics. Browser reconnections restore the live retry state. Failed streamed
blocks are removed together before a new attempt; completed tool results stay. Final errors keep the provider's
details. The **Try again** button resends the last user message after rewinding only the conversation; files stay.

### Reasoning effort

Except for Kimi Coding's required thinking mode, Freehand passes the selected effort through for models with
an effort field. Unsupported levels can return a provider error. Models with only a thinking switch do not
have a named effort control. For Chat Completions, `request_extra` can override request fields, but cannot
disable thinking for Kimi Coding's `k3.1-pro`. With `--connection`, explicit `--model` and `--effort` take precedence
over the profile's model and provider-specific effort fields in `request_extra`.

### Status line

By default, `"status_line": true` adds one `[harness]` line to the model's context after each model step.
It shows the turn, context size, token totals, cost when known and local time (`HH:MM`).
`run` measures minutes on a monotonic clock from the first step of this run, across user turns.
Each new agent instance starts a new run, for example when you launch a new CLI or headless process.
Reusing a live agent or controller continues the current run.
`session` measures minutes since the original start (`t0`), including idle time between runs.
Once a subagent finishes, the line also shows cumulative usage as `subagents N (Z.Zm, $C)`,
with `cost unknown` for partial or missing prices. Set `"status_line": false` to omit the line from model context.

### Progress updates

Web and Desktop give brief progress updates by default: one short sentence
before the first tool call, then meaningful updates at findings, changes of direction or blockers, without narrating
internal deliberation. The extra instructions, messages and reminders use a few more tokens; turn it off in
**Settings → General → Progress updates**. Headless runs (`freehand -p`) and runs of the bare runtime leave it off
unless their config sets it.

With a conversation open, choose **This conversation and new ones** or **New conversations**. A change to a working
conversation takes effect after its current turn; other existing conversations keep their configuration. The same
setting can be written as `"progress_updates": true` in `~/.freehand/config.json` for new sessions, or in a session's
`config.json` before resuming it. Set it to `false` to disable it. Sessions created before it became the default
keep it off until it is turned on.

When enabled, the runtime also adds a reminder to an existing continuation request after five consecutive responses
without assistant text, or after at least one such response and 60 seconds without an update. A reminder re-arms both
thresholds; at most three are sent until the next assistant update. Each user turn starts fresh. Tool output and
reasoning do not count as progress reports. Reminders do not start extra model calls, interrupt running tools or
force the model to continue after a final reply. A long-running tool can delay the next opportunity to remind it.

The bash tool's schema always has a required `description` string, whether or not progress updates are on: a
brief, user-facing title in the person's language. The field asks for clear active voice, no repeated command text,
flags or paths, brief descriptions for simple commands and enough context for pipes or unfamiliar options. Web and
desktop show it during execution and in Activity. Older calls without a description still fall back to Working or the
actual command. Inside expanded work, each step also uses the description as its title; opening that step
reveals the full original command and output. Described steps start collapsed; failures still open automatically.
The description never participates in command execution. The latest description stays visible between commands
and model calls until a new description replaces it or the turn ends, so fast commands do not make it flash back
to Working.
No extra inference request is needed, and no reasoning summary is required.

When disabled, neither the extra prompt nor new reminders are added; earlier conversation history is left intact.

### Optional next-question suggestions (web and desktop)

**Settings → General → Next question** is off by default and has its own cost confirmation and scope selector.
Choose **This conversation and new ones** or **New conversations**; other existing conversations are unchanged.
The setting is `"next_question": true` in the user or session `config.json`. It has no effect on headless runs.

After a successful reply, an open conversation with an empty composer may request one short suggestion from its
own model, using only bounded, recent user/assistant text. This is a separate inference request, not free UI
completion: it cannot be assumed to reuse the main conversation's prompt cache. It uses the same service and
sign-in as the conversation, and may incur extra charges or subscription usage. Its usage is **not included** in
the conversation's token/cost counter. Cancelling cannot refund tokens already processed by the service.

A suggestion appears in grey, not in the draft or transcript. Only **Tab** or **Right** accepts it into the
editor; clicking only focuses the editor. **Enter does not accept or send a grey suggestion**. Type, attach a file,
use an IME, press Escape or disable the feature to dismiss it. Switching conversations hides an existing suggestion.
Returning restores it from the conversation's cache without a new model request. Leaving cancels a pending request.
An accepted suggestion still needs a normal Send/Enter.
If you clear the editor after accepting, the same suggestion reappears without another model request. Escape
explicitly dismisses it for this turn.

Each completed turn permits at most one attempt. The service caches the result (including empty, failed and
cancelled attempts) so reloads, reconnects and multiple tabs do not start another request for that turn. Background
requests have no tools or hooks, do not edit the main context, do not retry, and are cancelled after 15 seconds.
A model may return nothing when no natural follow-up is implied; suggestions are never a promise of a next task.

### Optional context compaction

Context remains model-managed by default: Freehand does not summarize or remove history on a schedule. The one
exception is a last-resort fallback, described below, for a context that would no longer fit the model's window.
To opt into rolling automatic summaries, use **Settings → Context** in the browser or desktop app, or add this
object to `~/.freehand/config.json` for new sessions:

```json
{
  "compaction": {
    "enabled": true,
    "threshold_tokens": 100000,
    "reserve_tokens": 16384,
    "keep_recent_tokens": 20000
  }
}
```

| Key inside `compaction` | Default | Meaning |
|---|---|---|
| `enabled` | `false` | opt into automatic summaries; `false` preserves model-managed context |
| `threshold_tokens` | `null` | fixed absolute token threshold; `null` uses the model window minus reserve |
| `reserve_tokens` | `16384` | headroom below the model's context window, not the summary's output length |
| `keep_recent_tokens` | `20000` | recent tokens kept verbatim, rounded to safe message boundaries |
| `model_overrides` | `{}` | token-budget overrides keyed by exact `provider/model` |

When a context window is known, the effective threshold is the smaller of `threshold_tokens` and
`context_window - reserve_tokens`. Without a known window, set an explicit threshold. The check runs before
ordinary model requests; it triggers when context **exceeds** the threshold, not at a fixed percentage. The last
successful request's token usage plus estimates for subsequent messages is preferred; after edits or a model
switch, Freehand falls back to approximate character-based counting. This is not a precise tokenizer or a
hard upper bound, especially for images and non-English text. Use enough headroom for your workload.

The current model and provider generate a structured summary of older messages, updating any previous summary.
Recent messages retain their native API representation, including reasoning signatures. Tool calls stay with
their results. If a long task must be split, its early messages get a separate summary. The summarizer has no
tools and cannot receive live steering; messages typed during it remain queued for the task. This works with
Responses and Chat Completions. It does not use a provider's
native compact endpoint or automatically select a different model.

**Fallback.** While `enabled` is `false`, Freehand still summarizes the same way as a last resort, but only when
the context exceeds the model's window less `reserve_tokens` (`threshold_tokens` is ignored; without a known window,
only an overflow error triggers it), or when the service reports an overflow. A turn that reaches that point would
otherwise end as *context full*; a model that keeps its own context short never reaches it. Small models with short
windows are the case it is for.

Summaries are **lossy** and incur additional model usage, included in normal totals and marked as `compaction`
in the model-call journal. Thinking blocks are excluded from summary input; each older tool result is limited
to its first 2,000 characters. File paths and operations are retained through the summary, not inferred from
arbitrary shell commands. Unsuccessful, refused, incomplete, non-shrinking or cancelled summaries do not replace
the original context. With compaction enabled, a context-overflow error can trigger one compaction and retry;
a sole oversized message or history with no safe removable prefix can still overflow.

Before replacement, the entire original transcript is archived under
`<session>/log/outputs/compaction-*.json`. Conversation history in the interface is retained. The model's active
`transcript.json` becomes a summary user message followed by the recent native messages, and the model can still
edit it. Setting `enabled` back to `false` stops future automatic summaries; it does not undo past ones.

For manual edits, Freehand appends unsaved tool calls, results and other pending items after the edited history.
The edit report gives item and image counts, added image metadata and a token estimate excluding those pending
items. The status line's `prev request` still refers to the previous completed main request after edits or compaction.

Freehand stores ordered SHA-256 digests of original user messages in `.state/meta.json` under `user_origins`.
It checks text and images after merging, counting repeated messages separately, and warns about missing or changed
originals without restoring them. Older sessions track new messages only and label earlier history unverified.
Compaction retires summarized originals. Rewinds and branches keep only originals present in the retained history.

For different models, for example:

```json
{
  "compaction": {
    "enabled": true,
    "threshold_tokens": 100000,
    "model_overrides": {
      "openai-chat/anthropic/claude-opus-5.5": {
        "threshold_tokens": 150000,
        "keep_recent_tokens": 30000
      }
    }
  }
}
```

The Context settings page can save only new-session defaults, or apply to the current session and new defaults.
Changes to a running session take effect after its current turn. You can also edit the defaults file for
new sessions, or the existing session's `config.json` while it is idle; the next turn reloads it. No main prompt,
tool description, or status-line format is changed by this setting.

### Credentials

A key is looked up by the name in `api_key_env`: first in the environment, then among the keys saved with
`freehand login openai`, `freehand login openrouter`, `freehand login kimi-coding` or
`freehand login --key-env NAME`. A saved key sits in
`auth.json`, which only your account can read; a key in the environment is passed on to every command the model
runs (unless `shell_environment_policy` leaves it out). `freehand status` lists available credentials without
displaying their values.

The OpenAI key is implicit only at OpenAI's own endpoint. The OpenRouter preset names `OPENROUTER_API_KEY`.
Kimi Coding defaults to `KIMI_CODE_API_KEY` and rejects `MOONSHOT_API_KEY`. For a custom endpoint, specify
a dedicated `api_key_env` only if it requires authentication. Check the endpoint before assigning a key.

### Commands, trust and hooks

Freehand has no sandbox: commands run with your account's permissions. See the
[security model](security.md).

| Key | Values | Default | Meaning |
|---|---|---|---|
| `shell_environment_policy` | object | inherit all | controls the environment passed to subprocesses |
| `hooks` | `{"<event>": [...]}` | none | user-only hooks for session, command and turn events |
| `model_catalog_url` | URL or `null` | `https://models.dev/api.json` | model catalog for `freehand models --sync` |
| `projects` | `{"<path>": "trusted" \| "untrusted"}` | none | whether to load `AGENTS.md` and project skills |

The shell policy accepts `inherit` (`all`, `core` or `none`), `ignore_default_excludes`, `exclude`, `include_only`
and `set`. Setting `ignore_default_excludes` to `false` removes `*KEY*`, `*SECRET*` and `*TOKEN*`.
The model catalog supplies context windows and pricing. A `null` URL disables sync.

Hook events include `on_session_start`, `pre_bash`, `post_bash` and `post_turn`. Nonzero `pre_bash` blocks the command.
Freehand waits for a hook's own command; processes the hook starts in the background keep running after it exits.
Redirect such a process's output (`cmd > /dev/null 2>&1 &`, or to a log file): otherwise what it prints is kept in a
hidden temporary file until it exits.

A registered linked Git worktree inherits the main worktree's trust decision when it has no entry of its own.
An explicit decision for the linked worktree takes precedence. A malformed entry or an unverifiable link
leaves trust undecided. Changing trust saves the decision for the current worktree only.

See [Trust and permissions](usage.md#trust-and-permissions).

### Interface

| Key | Values | Default | Meaning |
|---|---|---|---|
| `web_theme` | `dark`, `light`, `system` | `dark` | the colours of `freehand web` and the desktop app |
| `web_projects` | lists `added`, `hidden` | none | folders added to, and taken off, the page's projects |
| `notify` | `bell`, `system`, `off` | unset | `system` enables Web and Desktop notifications |
| `session_titles` | `auto`, `off` | `auto` | automatic session naming after the first exchange |
| `title_model` | object | absent | optional saved connection and model for automatic titles |

In **Settings → General**, **Current** uses each conversation's own service and effective model, including a
Chat Completions `request_extra.model` override. **Fixed model** sends title requests for all conversations to
the saved connection you choose. Pick a listed model or choose **Other model…** and type its ID. For example,
`"title_model": {"connection_id": "YOUR_CONNECTION_ID", "model": "YOUR_MODEL_ID"}` uses the connection's
credentials and model options. The explicit model ID takes precedence over `request_extra.model`. Removing
`title_model` restores **Current**. Neither choice changes the default connection or a conversation's settings.

The selected service receives the **entire first message as displayed**, including embedded file text and local
paths, and up to 1,000 characters from the first reply. This separate request excludes separately attached images,
project context, expanded skill instructions and tools.
The service may charge for it. Its usage is excluded from the conversation's cost counter. If the saved connection
is unavailable, Settings shows a warning and Freehand skips the request. A rejected request leaves the name
unchanged. `"session_titles": "off"` disables the request and keeps the model choice. Manual names take priority.

While you are away, `system` shows a Desktop card or a permitted browser notification and plays a WAV sound
(`done` for success, `question` for failure) if playback is allowed. A background session noticed through the
overview uses `done` because its result is unknown.
Choose `off` to disable turn notifications.

## A session's own `config.json`

Each session directory has a `config.json` with a resolved snapshot of the chosen route and its `connection_id`.
The session uses its own provider, endpoint, key variable, model, defaults and overrides on resume. Editing or
deleting the profile leaves this snapshot intact. Shared tool and prompt cache settings still apply as documented.
The runtime keys, with one line each, are under `_doc` in `DEFAULT_CONFIG`
([`runtime/agent.py`](../src/freehand/runtime/agent.py)): among them `max_turns`, `max_cost_usd`,
`pricing_per_token`, `context_window`, `tool_output_max_chars` and `writable_roots`. Edit it between runs to change
one session only.

`max_turns` limits agent loop iterations per run or user message, not across the whole session. Headless sessions
(default `1000`) get a fresh budget on each resume; interactive sessions default to `null` (no cap). Session turn
numbers and usage totals remain cumulative. `max_cost_usd` still limits the total cost of the session.

## Environment variables

| Variable | Meaning |
|---|---|
| `FREEHAND_HOME` | where all of the above lives, instead of `~/.freehand` |
| `OPENAI_API_KEY`, `OPENROUTER_API_KEY`, `KIMI_CODE_API_KEY` | Keys for the respective services |
| `FREEHAND_INSTALL_SPEC` | for `install.sh`: what to install instead of the GitHub source, such as a local checkout |

## There is no project configuration

A repository cannot change Freehand's settings: a file in it could point requests (and your key) at another
server or add a hook. What a repository can give the model is instructions
(`AGENTS.md`) and skills, and only in a folder you trust.
