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
| `models.json` | cached model list, discovered capabilities and context windows by endpoint |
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
Global settings such as `prompt_cache`, `session_titles`, `title_model` and `context_summarizer`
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
| `overload_max_retries` | 0–3 | `3` | delayed attempts after a provider reports overload; `0` disables them |
| `unbounded_connection_retries` | boolean | `true` | keep waiting for a lost remote network until stopped |
| `stream_idle_timeout_ms` | milliseconds | `300000` | response timeout, quadrupled for keep-alives alone |
| `retry_budget_s` | seconds or `null` | `null` | optional cap on accumulated retry waits, excluding request time |

See [Providers](usage.md#providers) for login commands and local server examples. Kimi Coding uses
`openai-chat` at `https://api.kimi.ai/coding/v1` with `KIMI_CODE_API_KEY`. Use a Kimi Coding ID such as
`k3.1-pro` instead of the Moonshot ID `kimi-k3.1-pro`. Kimi Coding requires thinking by default. Freehand
uses the effort levels advertised by `/models`. Without that information, the levels are
`low`, `high` and `max` (default `high`). Unsupported standard levels map to the nearest available level.
`off` and unknown values fall back to the default available when the effort is resolved, usually `high`.
When you switch from OpenRouter, Freehand removes the streaming `index` from each `reasoning_details` entry
only in the request sent to Kimi Coding. Switching back can reuse the original details in the transcript.
See [Prices](usage.md#prices) for Kimi Coding cost estimates.

`--connection ID_OR_NAME` selects a saved profile for one new headless session. `--provider` overrides the API.
`--auth auto|chatgpt|api_key` overrides the authentication mode. Only the official OpenAI Responses endpoint
accepts ChatGPT sign-in. See [choosing a connection](usage.md#choosing-a-connection).
In Responses WebSocket mode, steering sends a message typed
during a response into that response. `auto` enables it for interactive GPT-6 sessions at `api.openai.com`.

An explicit provider or address change clears inherited credentials from the previous service. Name a key
variable specifically for the destination if it needs one.

### Comparing tool configurations

File tools, background commands, automatic command handoff, checkpoints, task plans, timers and session history
lookup are on by default.
Delegation stays off by default. When enabled, it supports automatic handoff on every provider.

Run `freehand --vanilla -p "TASK"` or `freehand web --vanilla` to disable file tools,
background commands, checkpoints, task plans, timers, session history lookup and automatic subagent handoff for
this process. `freehand --vanilla web` works too. The switch preserves configured subagent routes and
explicit background delegation.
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

With or without `bash_jobs`, `bash`, `powershell` and `cmd` accept an optional `cwd` for one command.
Use an absolute path or a path relative to the session's `workdir`. The directory must already exist.
On Windows, drive-relative paths such as `C:folder` and `C:` are not supported. CMD also rejects UNC paths,
including directories that resolve to UNC, because it can silently switch to the Windows directory.
The command keeps this directory if it moves to the background. The session's `workdir` does not change.

Ordinary foreground commands with `auto_background: false` use `<session>/log/outputs/tNNN_cK.txt` directly.
Explicit background commands and foreground commands eligible for automatic handoff write directly to
`<session>/bash_jobs/<job_id>/output.log`. On natural foreground completion, Freehand atomically moves the log
to the standard foreground path. If the move fails, the log
stays in place and the journal records its actual path. A background handoff keeps the original log and returns
`running_in_background` with the job ID, log path and a bounded tail. The full log can grow without a size limit.

Use `bash_jobs` with `status` or `tail` to inspect jobs, `wait` to collect results, or `cancel` to stop command trees.
Uncollected results appear at the next model step. Completion alone never starts a model call. Jobs can run
between interactive turns. Headless runs stop remaining jobs on exit, so wait for required work before replying.

### Timers and cooperative waits

The `timer` tool is enabled by default. Set `"timer_tool": {"enabled": false}` in `~/.freehand/config.json`
to disable it. Managed sessions read this setting between turns unless the session has its own override.
Standalone runtimes use the session configuration. `--vanilla`, `--no-tools` and `FREEHAND_DISABLE_TOOLS=1`
also hide and disable the tool. Disabling it leaves saved timers on disk.

Use `set` with a single-line `label` of 1–120 characters and one target. A relative `in_s` accepts 1–604800
seconds. An absolute `at` accepts a future `YYYY-MM-DD HH:MM[:SS][ ±HH:MM]` or `YYYY-MM-DDTHH:MM[:SS][±HH:MM]`.
An omitted offset uses the local time zone. Each session can have up to 32 active timers.

```json
{"action":"set","label":"Have a verified build ready","kind":"deadline","in_s":3600,"warn_before_s":900,
 "note":"Check the test report and leave time to fix failures."}
```

The default kind is `reminder`. An optional positive `warn_before_s` smaller than the time remaining fires a
single `warning` before the `due` event. Both carry the optional `note` of up to 2000 characters, even after
compaction. `list` reports live `remaining_s`. Use `cancel` with the returned `id` or `all: true` to remove
future warnings and deadlines. Timers are saved in `.state/timers.json` and stay with their original session
when you fork. They use wall time, so deadlines still pass during system sleep.

Use `wait` for the next event or supply an `id`. The optional `timeout_s` accepts 0–86400 seconds, with zero
for a poll. A timeout is required when there are no active timers. Timer events and incoming steering messages
can wake a blocking `timer`, `bash_jobs` or `subagent_jobs` wait. Each wait reports `waited_s` and local `now`.
An early return has `status="ok"` and `reason="timer"` or `reason="followup"`. A snapshot can include completed
jobs that remain available for collection. Running jobs and their progress timeouts continue unchanged.
If jobs complete at the same instant, the normal result also includes `fired_timers`. Steering works with
timers disabled. Messages queued for a separate turn and context-only shell output do not interrupt waits.

Timers cannot interrupt generation or foreground commands. Run long work in the background near a deadline.
Replying ends the turn even when timers are active. No idle process starts a new turn. The next run reports
active timers and delivers elapsed events once, with `OVERDUE` for events more than 60 seconds late.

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
A Freehand child also reports progress from nested subagents and growth of active `bash_jobs` logs,
including foreground commands before automatic handoff. The command header does not count. Both managers
share one rate-limited integer counter, `AGENTRELAY_TEMP/freehand-progress`. Launches, live processes,
polling and snapshots never advance it. Silent work can still trigger a warning, including Claude calls
that emit only a final JSON result.

In `subagent_jobs` status and `reason: "no_progress"` responses, each running entry includes `children`
and `waiting_on`. The latter lists IDs of direct foreground jobs and targets of blocking waits, not every
background job. Each child shows its kind, ID, state, `age_s`, `idle_s` and subagent `route` or shell
`description`, with the same nesting for deeper jobs. For subagents, the snapshot can include a 16-hex-digit
identifier derived from the provider and route alias. The parent shows an alias from its own `subagent.models`
only when exactly one route with the same provider matches that identifier. Otherwise, including when the
identifier is absent, `route` shows the provider. `children_truncated` flags omitted jobs. Only the
current verified Freehand attempt can supply this tree, via `AGENTRELAY_TEMP/freehand-jobs.json` (8 KiB,
16 jobs, four levels, at most four writes per second). It contains no command text, output, prompts, paths,
route aliases or user descriptions. Changes can lag until the next write and poll, but ages and idle times
advance between snapshots. Missing or invalid snapshots yield empty lists without changing progress detection,
timeouts or result delivery.

With `subagent.auto_background: true` (the default), a foreground job reaching its inherited limit
continues in the background if it made progress within the idle window, or the last 300 seconds
when idle is unset. The same process keeps any hard idle limit. An idle timeout stops the job.
An explicit `timeout_s` on the call always remains hard. Calls launched directly in the background
ignore route idle limits. They ignore inherited total limits on Dsh and Kimi, and on every provider
with `auto_background` enabled. On all providers, waits can report `no_progress` every 300 seconds of silence
without cancelling the job. See [Background limits and progress](subagents.md#background-limits-and-progress).

### Image input

The built-in `view_image(path)` accepts PNG, JPEG, GIF and WebP files. Relative paths start in the session working
directory. Absolute paths can point outside it. The tool reports metadata for the source file.
`image_max_bytes` (default 4,000,000 bytes per file) applies to `view_image`.
Set it in the session's own `config.json` or the standalone runtime's `config.json`. New sessions do not inherit
this setting from `~/.freehand/config.json`.
Web and Desktop message attachments have a fixed limit of 4,000,000 bytes per image.

The installed application uses Pillow to encode a new attachment or viewed image as WebP at quality 85.
It uses the first frame, applies EXIF orientation, and omits metadata. The decoder safety limits are
32,000,000 file bytes and 40,000,000 pixels. WebP can represent at most 16,383 pixels per side. A file that
cannot be represented safely is refused. If the installed codec is unavailable, `view_image` returns a tool
error so the agent can continue. The standalone Harbor runtime sends the original bytes without Pillow.

By default the resolution stays unchanged. For a destination with a known limit, set `image_limits` in that
connection's `config` or the session's `config.json`. A `model_options` entry can specify stricter `image_limits`
for a particular model. Each field is optional and takes a positive integer.

```json
{ "image_limits": { "max_side": 4096, "max_bytes": 5000000 } }
```

`max_side` limits the longer side in pixels. `max_bytes` limits each WebP before base64 encoding. Freehand
uses proportional LANCZOS resizing only when an image exceeds a destination limit. For OpenRouter's
`anthropic/claude-*` models, the [Claude image limits](https://platform.claude.com/docs/en/build-with-claude/vision)
also apply. The longest side is capped at 8,000 pixels, or 3,000 for requests with more than 20 images.
The 10 MB base64 cap allows 7,500,000 file bytes. Set lower limits for more restrictive routes.
On a switch to a stricter route, request fitting leaves saved WebP files and original digests intact.
The model used for these limits is the one in the outgoing request. Only Chat Completions honors a model
override in `request_extra`.

Each delivery gets a fresh numbered file under `images/` in the session, including repeated screenshots.
The user event or `view_image` result in `log/journal.jsonl` records the message ID, relative path, SHA-256,
width and height for each file. Queued previews stay in memory until delivery. History and HTML export use
the same verified bindings. Missing or changed files cannot take another attachment's place. Old positional
attachments stay in their own range and remain readable. A branch uses its local copy of the files and journal.
If an append fails, Freehand checks for the exact delivery in the journal before removing new files or
returning a message as unsent. An uncertain delivery keeps its files and returns the original input for
manual recovery. Check history before resending it.

External image URLs and paths in a message are passed through without fetching the target. The origin record
tracks their order with fingerprints only. Checkpointing replaces local image bytes with references and leaves
external references in place. A fingerprint of a URL cannot verify the bytes a provider might retrieve.

When known, input modalities from the local model catalog appear in the first message. This hint can be stale or
differ from the active route. It never disables the tool. If the API rejects image input, Freehand can remove
images from the transcript and retry. Image usage is measured in visual tokens, independently of base64 length.

### Session history lookup

`session_history` is a read-only model tool. Set `"session_history": {"enabled": false}` in
`~/.freehand/config.json` to disable it. Managed sessions inherit the setting at the next turn unless
their own configuration overrides it. Standalone runtimes use the session configuration. Both
`--vanilla` and `--no-tools` block lookup even if the model calls the tool directly.

Use one selector per call. Paths and session selectors are invalid.

| Selector | Returned data |
| --- | --- |
| `query` | Literal case-insensitive search, up to 512 characters. An exact kind, tool or route also matches. |
| `msg_id` | Original message, including the visible user request or the recorded assistant answer. |
| `job_id` | One verified subagent answer, including text beyond the original preview. |
| `batch_id` | Completed panel members in request order. Each has a separate `msg_id`. |

For example, search with `{"query":"release checklist"}`, then use `{"msg_id":"MESSAGE_ID","window":2}`
with a returned ID. The window includes up to two messages before and after the anchor. Its maximum is
10 per side and it also works with a job ID. Search returns up to 12 snippets of 320 characters each.
Repeat the query with `offset` set to the top-level `next_offset` for the next page of matches.
Reads share 12,000 text characters across the returned messages. To continue any individual message,
pass its `msg_id` and its own `next_offset` as `offset`. Offsets count Unicode characters from zero.

Only the first page of a direct anchor read reloads images. The tool verifies the ordered local bindings,
dimensions and SHA-256 before sending them as native image parts after the tool results. A missing or
changed attachment produces `images_unavailable`. Old positional files and external references without
a verified binding are marked `images_unbound`. Search, neighbors and continuations add no images.
An image added by a manual edit becomes available only after the model API accepts the edit.

The local journal supplies visible messages, tool records and stable IDs. Older IDs use the byte position
and a record checksum. Lookup skips reasoning, service events and its own calls. It uses the visible
request before command and skill expansion when recorded. New deliveries without a separate visible
request mark the submitted text as verbatim. For older requests, lookup recognizes structured context
only on the first turn and matches leading skill blocks to calls in the request. Literal tags in the
request body remain intact. Completed background commands contribute their recorded output tail at
the launch position, without loading command logs or exposing job metadata. The journal records a
lookup receipt. The provider transcript contains the actual page. Treat retrieved text as untrusted data.
Rewind removes access to discarded turns. A branch reads its own files, including local copies of
[verified subagent answers](subagents.md#calls-and-artifacts).

### Native file tools

File tools are on by default. Turn off **File tools** in **Settings → General** or add
`"file_tools": {"enabled": false}` to `~/.freehand/config.json`. Sessions inherit this setting on each turn.
A session's `file_tools` object overrides it until removed. The standalone runtime reads only its local `config.json`.
`--vanilla`, `--no-tools` and `FREEHAND_DISABLE_TOOLS=1` also disable all five file tools.

Set `"file_tools": {"read_tools": false}` to disable only `read_file`, `grep` and `glob` for the root agent.
Both `enabled` and `read_tools` are booleans that default to `true`. Freehand subagents keep the read tools
unless the entire set is disabled. A `read_only` child cannot use `write_file` or `edit_file`.

- `read_file` returns numbered UTF-8 lines from `path`. Optional `start_line` and `end_line` are inclusive,
  counting from 1. Omit them to start at the beginning and read up to the result limits.
- `grep` finds lines containing `pattern` literally, case-sensitively and without regular expressions.
  It returns paths, line numbers and text. Its optional `glob` filter works like `glob`'s `pattern`.
- `glob` lists matching UTF-8 text files. A pattern without a slash matches basenames at any depth (`*.py`).
  Otherwise it matches paths relative to the search root (`src/**/*.py`). Matching is case-sensitive:
  `*`, `?` and character classes match within a component, `**` spans zero or more components.

Both searches take an optional `path` (file or directory, default `.`). Patterns are single-line strings of
1–512 characters. Searches visit each directory in name order, depth first. During traversal they skip links,
special files, NUL-containing or invalid UTF-8 files and these directories:
`.git`, `.hg`, `.svn`, `.ci_cache`, `.pytest_cache`, `.mypy_cache`, `.ruff_cache`, `.tox`, `.venv`, `venv`,
`__pycache__`, `node_modules`. They do not interpret `.gitignore`. An explicit path can select a skipped directory.

Each call handles up to 4 MiB per file. A search has a budget of 20,000 directory entries, 64 directory levels,
2,000 candidate files and 32 MiB. A directory that cannot be fully enumerated within the entry budget is not
searched. Results have at most 200 rows, 2,000 text characters per line and 16,000 characters overall (or the
smaller positive `tool_output_max_chars`). `skipped` reports exclusions. `incomplete` flags a limit, clipped
text or inaccessible entries: narrow the search or continue reading from a later line. No shell is started.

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

Call `checkpoint` alone. If a reply includes another tool call (even a second `checkpoint`), none of the
calls run. Retry the checkpoint in a separate reply. A session can keep several independent memory blocks,
for example one for design decisions and another for outstanding work. Use the `action` field to manage them.

| Action | Arguments and effect |
| --- | --- |
| `add` | Supply only a nonempty `title` and `content`. Omit `id`; the receipt returns the generated block ID. |
| `update` | Supply `id` and either or both of `title` and `content`. Omitted fields stay unchanged. |
| `merge` | Supply at least two distinct `ids`. The first block keeps its ID. |
| `drop` | Remove the block with the given `id`. |
| `compact` | Shorten history and include current blocks and report cards in the paired tool result. |

By default, `merge` keeps the first title and joins the contents in the given order with blank lines.
Optional `title` and `content` override the merged values. Block IDs start with `b`; summary card IDs start
with `c`. To remove one block, use `{"action":"drop","id":"b1122033453"}`. To remove cards, pass their IDs
in `drop_cards` on `compact`. Neither operation deletes the originals from the session journal.

The first four actions atomically replace `<session>/checkpoints.json`. Version 1 contains a `blocks` array
of objects with `id`, `title` and `content`. The first card edit upgrades it to version 2 with a `cards` array
and the original blocks. Each card stores an `id`, a `summary`, the original `msg_ids` in order and a
`sha256` digest binding them to their source text. A missing file means empty memory.
An invalid file blocks every operation until repaired or moved aside. Branching copies the current blocks,
even at an earlier reply. Rewinding leaves the current blocks in place.

Editing a block appends the ordinary tool exchange and leaves the existing prompt and conversation prefix
unchanged for caching. Only `compact` loads the combined snapshot. The older call with just a nonempty
`summary` still compacts the conversation. That one-time summary stays in the native tool call and does not
overwrite named blocks. Block edits and ordinary compacts make no separate model requests and never schedule
[automatic compaction](#optional-context-compaction).

`keep_recent_turns` takes a non-negative integer N and counts completed **model responses**, not user
requests or the current response. After 170 tool rounds in one request, `{"action":"compact","keep_recent_turns":1}`
keeps the last substantive round, not all 170. The default `0` keeps no previous rounds.

A round with text or a non-checkpoint tool call counts once, including its reasoning, messages, parallel calls
and all their results. Old checkpoint pairs and harness notes are removed; a checkpoint-only round does not
count. Freehand remembers boundaries that would otherwise disappear on repeated compaction of the same history.
After an API format conversion or a history rewrite, adjacent text replies with no intervening tool results
may be indistinguishable. They count as one group rather than splitting a reply by guessing where it ends.

Every user message survives, including repeated inputs and confirmed messages beginning with `[harness]`.
User images stay inline for the last N user requests unless explicitly folded. Messages delivered mid-request
do not start another request. Viewed images follow the retained model rounds. With a positive N, a pending
`view_image` keeps its caption until processed. A processed view uses its journal reference as the label.
Outside the retention window, each verified attachment becomes a lightweight link with its message ID, path
and dimensions. The original text and image hashes survive.

Two optional boolean arguments apply only to `compact`. Both default to `false`.

| Argument | Effect when true |
| --- | --- |
| `refresh_context` | Rebuild the initial context from current instructions and the skill catalog. |
| `drop_skills` | Remove generated `<invoked_skill>` blocks and their change notices. |

For example, `{"action":"compact","refresh_context":true,"drop_skills":true}` does both in one checkpoint.
The original requests, including literal tags and slash commands, keep their message IDs. Neither option
authorizes folding user text. The original journal and the active representation have separate digests.
An ordinary compact keeps the initial context, expanded skills and their updates. Refresh clears earlier
instruction and catalog notices. It leaves the original skill invocations intact and keeps only the last
correction or removal still needed for each skill, on the turn that received it. An ambiguous initial
context in a legacy command prevents refresh. Freehand keeps the saved command expansion. See
[what the model is given](usage.md#what-the-model-is-given) for the delivery checks.

Freehand refuses to compact history with missing, changed or ambiguous tracked originals, unpaired tools, or
a pending or concurrent manual edit. An empty operation reports `noop`. Freehand replaces `transcript.json`
atomically and keeps the last accepted history and its matching user records for rollback on API rejection.
Manual edits to `transcript.json` remain available.

### Linked report cards and user requests

Extra service calls are **off by default**. To allow them, set this top-level preference in
`~/.freehand/config.json`. The installed CLI, Web and Desktop read it when the model requests the operation.

```json
{
  "context_summarizer": {
    "enabled": true,
    "mode": "current",
    "min_fold_user_chars": 2000
  }
}
```

| Mode | Destination |
| --- | --- |
| `current` | The session's actual connection and model, including a Chat `request_extra.model` override. |
| `title_model` | The saved fixed `title_model`. This explicit selection also works with automatic titles off. |
| `fixed` | Supply `connection_id` and `model` in `context_summarizer`. Only that profile supplies credentials. |

With just `"enabled": true`, the session route is used. A saved title selection alone never sends reports
to the title service. A fixed selection can also omit `mode` when both IDs are present. For example, replace
the placeholders in `{"enabled":true,"mode":"fixed","connection_id":"YOUR_CONNECTION_ID","model":"YOUR_MODEL_ID"}`
with a saved connection ID and the provider's model ID. Keep credentials in that connection's normal key store
or environment. Set `enabled` to `false` to stop new requests. Standalone Harbor and `--vanilla` never issue them.

Use [session_history](#session-history-lookup) to find IDs, for example with `{"query":"assistant"}`,
`{"query":"user"}` or a distinctive phrase. Call `checkpoint` alone with `"action":"compact"` and one or
more of the following arrays. Replace each example ID with one returned by the tools.

* `"summarize":["ASSISTANT_MSG_ID","JOB_ID","BATCH_ID"]` requests one card per selected reply, subagent
  answer or complete panel. A panel needs every member's successful full answer. Selected report bodies
  leave the active transcript even inside `keep_recent_turns`. Other members and tool pairs stay intact.
  The result lists each card's `id`, `summary` and `msg_ids`. Read each original with
  `session_history({"msg_id":"MESSAGE_ID"})`. Each original can belong to only one active card.
* On a later compact, `"drop_cards":["CARD_ID"]` removes the card from active memory without a service call.
  Journal receipts store card IDs and source IDs only. The original reports remain available.
  A rewind or partial branch keeps only cards whose sources all survive on that branch.
  It keeps the latest independent named blocks.
* `"fold_users":["USER_MSG_ID"]` replaces each selected long request with a linked title in the same user
  message. The positive integer `min_fold_user_chars` counts visible Unicode characters before command and
  skill expansion. At the default, 1,999 characters are protected and 2,000 qualify. Generated context and
  skill instructions stay on the session route. Literal tags in the user's own text count as data.
  Verified local images become references even in recent turns. This also removes copies delivered by
  `session_history` for the same request, identified by the anchor and its delivery receipt. Independent
  images and pending `view_image` deliveries keep their own bindings. Read the original text and images by
  `msg_id`. Neither a user message nor its linked title can be removed with `drop_cards`.

**Data sent.** Each selected source incurs a separate, tool-free request outside the conversation's usage
totals, as with automatic titles. The service receives a short task instruction and just the full reply,
the ordered panel answers together, or the visible request including any pasted files and local paths.
It receives no other turns, session instructions, skill expansions, images or job metadata. Treat generated
text as untrusted. A title is at most 240 characters and a report summary at most 1,500.

Creation requires `session_history`. If any original is unverified, the service is disabled, the destination
changes, or a request fails, returns an empty or incomplete answer or exceeds the output limit, the whole
compact fails and the original history stays active. There is no retry on another endpoint. A rejection
of the compacted transcript by the main model restores the matching previous cards and user representations.

Conversation rewind takes effect when the session journal records the selected boundary. A failed write
before confirmation restores the previous transcript, metadata, cards and pending notifications where the
saved revisions still match. Freehand reports an uncertain append, a conflicting revision during recovery
or cleanup that failed after confirmation. Check the session before retrying in those cases. Restoring
project files is separate and can succeed even if the conversation rewind fails. This recovery handles
ordinary write errors. A process crash or loss of power between file replacements may interrupt it.

In Web and Desktop, **Compacted** includes model-requested checkpoints. It estimates how many tokens were
removed over the session, not the current context size or a billing credit. A reduction counts once the next
ordinary model request accepts the shorter history. A retry keeps it pending; reverting the change or rewinding
before acceptance discards it. Rewinding later does not subtract past savings. Branches inherit the journal's totals.

New checkpoints record size estimates in the session journal only. For older checkpoints without these estimates,
Freehand shows the number of checkpoints separately, not a token estimate based on item counts or the difference
between adjacent requests. Those requests may also differ in instructions, tools or other input.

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
details.

If the model service explicitly reports overload (including `server_is_overloaded` in an HTTP 200 stream),
Freehand can wait for the service to recover after normal retries run out. The extra waits are 30, 90 and 180
seconds, subject to `overload_max_retries`, `retry_budget_s` and server advice. The extra attempts share a
limit of 900 seconds of waiting across the turn, including tool steps. Freehand never shortens a server-requested
wait to fit a budget. A generic HTTP 200, a billing or authentication error, a tool failure
or a message mentioning overload is not enough. The active turn keeps the session lease while waiting. Stop
interrupts the wait. Closing the browser does not stop a server-side wait; restarting the process does.

In the browser and desktop app, **Try again** continues an eligible failed model request from the last saved
conversation state. It does not rewind, resend the original user message, or replay completed tools. Delivered
follow-ups, tool results, attachments and usage stay in the conversation. It cannot revive cancelled jobs or
reconstruct a conversation already rewound. A stale button cannot start another turn. To discard history,
use **Rewind** explicitly.

### Reasoning effort

Freehand uses capabilities from live model discovery first, then the cached catalog, then bundled defaults.
Kimi Coding maps unsupported standard levels to the nearest offered level. For `off` or unknown values,
it uses the available default (usually `high`). Other providers may reject unsupported levels.
Models with only a thinking switch do not have a named
effort control. For Chat Completions, `request_extra` can override request fields, but cannot disable mandatory
thinking for Kimi Coding. With `--connection`, explicit `--model` and `--effort` take precedence
over the profile's model and provider-specific effort fields in `request_extra`.

### Status line

By default, `"status_line": true` adds one `[harness]` line to the model's context after each model step.
It shows the turn, context size, token totals, cost when known and local time (`YYYY-MM-DD HH:MM:SS ±HH:MM`).
`run` starts with each independent submission and continues across steering and retries in the same process.
`step +` appears for steps lasting at least 60 seconds. Both use monotonic time. `session` measures time since
the original start (`t0`), including pauses between runs. Durations use forms such as `42s`, `4m 12s` and `3h 26m`.
Subsequent user messages have a separate arrival note. It includes delivery time after at least a minute in
the inbox, and idle time after a minute of inactivity, a date change or a restart. Successful compaction adds
a fresh clock, estimated context size and any active timers at the end of the shortened history.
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

**Context reminders.** With `checkpoint` available, a short `[harness]` note suggests using it at 250,000 tokens
(or 60% of the model window, if earlier), then every 100,000 more. Crossing several milestones at once adds one
note. A compaction resets the next reminder based on the new size. These notes do not start compaction or change
the window. The catalog or connection supplies that window unless you explicitly override `context_window`.
The window-edge check takes priority and suppresses the reminder if the request would reach the edge with it.

**Window edge.** Independently of scheduled summaries, Freehand checks the main request including arrivals,
the edit report, instructions and tools. At the known window minus emergency headroom it tries one model checkpoint
if the tool is available and the request fits. This separate request allows only `checkpoint` with `action: compact`
and a nonempty `summary`. Its directive is not added to the transcript. Chat uses automatic tool choice; Responses
requests the named tool. Until ChatGPT sign-in supports a hard cap on output including reasoning, Freehand skips
this checkpoint locally for sign-in and goes directly to the emergency fallback. The checkpoint must preserve user
bindings and active memory and leave the next main input smaller and below the edge. A rejected candidate does not
replace the transcript.

Headroom on windows of 65,536 tokens or larger is at least `max(reserve_tokens, 32768)`. On smaller windows the
32,768 floor scales to half the window. The checkpoint output cap includes reasoning and is at most 16,384 tokens
(4,096 for a 32,768 window), subject to a lower configured output limit. The request must also fit its extra input
and a safety margin. Without a known window there is no predictive edge check.

**Fallback.** An unavailable, non-fitting, failed or ineffective edge checkpoint goes directly to one emergency
rolling compaction. A service context overflow skips the checkpoint and uses the same one-attempt recovery, even
with `enabled: false`. If recovery fails or the retry still overflows, the turn ends as `context_full`.
`--vanilla` keeps the previous fallback above `context_window - reserve_tokens`, without an edge checkpoint.
Payload-size errors, including ambiguous HTTP 413 responses, never trigger text compaction. An explicit media-size
413 may omit one verified older image and retry once; an unresolved size rejection ends as `payload_too_large`.

Outside `--vanilla`, setting `request_extra.messages` for Chat Completions replaces the local history, so Freehand
skips scheduled compaction, context notices and edge checkpoints. If the provider reports context overflow, the turn
ends as `context_full` without sending the local history for summarization.

Summaries are **lossy** and incur additional model usage, included in normal totals and marked as `compaction`
in the model-call journal. Thinking blocks are excluded from summary input; each older tool result is limited
to its first 2,000 characters. File paths and operations are retained through the summary, not inferred from
arbitrary shell commands. Unsuccessful, refused, incomplete, non-shrinking or cancelled summaries do not replace
the original context. A sole oversized message or history with no safe removable prefix can still overflow.

Before replacement, the entire original transcript is archived under
`<session>/log/outputs/compaction-*.json`. Conversation history in the interface is retained. The model's active
`transcript.json` becomes a summary user message followed by protected user messages and the recent native
messages. Outside `--vanilla`, a rolling cut keeps short requests, linked titles and the initial project
context. It also keeps later user deliveries so the retired prefix has a single verifiable boundary.
Rolling summaries never invoke `context_summarizer` or create linked titles. The model can still edit the
transcript. Setting `enabled` back to `false` stops future automatic summaries.

Freehand records the summary's text digest and the last covered turn locally in `user_origins`. A new
summary includes the coverage of its predecessor. Rewind, branch and partial session copies retain a
summary only when its verified coverage ends within the selected history. An older service summary with
unknown coverage is removed on a cut. Literal user messages stay intact. If the two cannot be
distinguished, Freehand stops the cut before changing the session.

For manual edits, Freehand appends unsaved tool calls, results and other pending items after the edited history.
The edit report gives item and image counts, added image metadata and a token estimate excluding those pending
items. The status line's `prev request` still refers to the previous completed main request after edits or compaction.

New inline image inputs in edited history use the same WebP conversion and destination limits as uploads.
Existing occurrences keep their bytes. The edit report describes the source format and byte count before
conversion. Each newly stored occurrence has its own `manual_image` journal record and `msg_id`. It adds no
human delivery to `user_origins`. The `manual_images` metadata matches each ID to a SHA-256 and its ordinal
among equal images. The ordinal can change after a cut while the ID remains fixed.

The first successful main `model_call` acknowledges the surviving draft IDs in `accepted_images`. History
lookup excludes unacknowledged images and events removed by rewind. A provider rejection restores the last
accepted transcript and its bindings. Retries of interrupted edits reuse files by edit revision and occurrence.
An undecodable header stays in the native edit for provider validation without receiving an image ID. A safety
limit, storage or encoding failure stops adoption of the image.

Each new user, assistant, tool call and tool result or error in `log/journal.jsonl` has a unique `msg_id`.
Identical deliveries get different IDs. A copied journal keeps its IDs. A reference to an older record combines
its byte position and a check of the record at that position. Reading old sessions leaves their journals intact.
The wire format carries IDs only in the text of explicit references.

Version 2 of `user_origins` in `.state/meta.json` tracks each delivery with its journal ID, original and active
SHA-256 digests, representation state and inline image hashes. The ordered `digests` field reflects the active
representations. A `verbatim` delivery becomes `folded_ref` only for the exact linked title created by an
explicit fold. The original ID, digest and image hashes stay bound to it. For example, when an API rejects
an image, only the exact replacement message is authorized.
Editing that replacement still raises a warning. Verification uses the content, order and number of occurrences
across provider changes. It warns about missing or changed messages without reinserting them.
When a delivery proof exists, `session_history` verifies the original before exposing its text or images.
A failed check makes that message unavailable for direct reads, nearby windows and search.

Older digest lists remain readable. Freehand binds a legacy ID only when the original journal sequence can be
verified. Untracked history stays unverified. Rolling automatic compaction retires the summarized occurrences,
and rewinds and branches retain the bindings of the selected history.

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
numbers and usage totals remain cumulative. `max_cost_usd` limits the cumulative root conversation cost only.

### Session costs and cache keepalive

`≈` means the amount includes a ChatGPT or Kimi Coding estimate at API prices, not a subscription bill.
The marker follows priced calls across connection changes. A model ID or the current connection alone cannot
identify a past Coding charge. `freehand stats` does not reprice a recorded unknown.

`freehand stats` and HTML exports show keepalive separately from root calls and team costs. The ping ledger
projects `keepalive_cost_usd` into `.state/meta.json` and `log/harness.log` without changing root `cost_usd`.
No priced pings means `null`, not zero. With both priced and unpriced pings, `+` in HTML or `+ unpriced` in
stats marks a lower bound. With only unpriced pings the cost is `unknown`. No pings means no keepalive row.
Reports reconcile the journal with saved charges. HTML includes the session's full history, while `freehand stats`
counts a ping with the same run ID and ping number only once across the selected sessions, including branches.

If a ping caches less than a quarter of its input (including zero cached tokens), `cache_miss` stops the cycle.
For 300 seconds the session blocks both tool and idle pings to that endpoint and effective model. The cooldown
is in memory only; other routes remain eligible.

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
