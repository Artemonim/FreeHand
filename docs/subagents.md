# Delegating to subagents

This fork offers an optional `subagent` tool, off by default. The model chooses whether to delegate.
The runtime remains standard-library-only and importable on Python 3.9.

## Configure routes

In Web or Desktop, open **Settings → Subagents** to enable the tool and add, edit, or delete routes. Set a
default route or require the model to name one on every call. **Advanced** exposes the relay and shell paths,
depth and output limits, timeouts, the parallel limit, and the workspace audit strategy. Enter provider and
mode arguments as JSON arrays of strings.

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
        "description": "Review changes and report findings.",
        "provider_args": [
          "--provider", "openai-chat",
          "--api-base", "https://openrouter.ai/api/v1",
          "--api-key-env", "OPENROUTER_API_KEY"
        ]
      },
      "deepseek-fast": { "provider": "Dsh", "model": "openrouter/deepseek/deepseek-v4.1-flash-1017", "timeout_s": 300 },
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

A Dsh id is the advertised `provider/model` pair. `deepseek-official/...` calls the official DeepSeek API.
Routes saved in the DSH desktop profile are not visible to `dsh --profile acp` until they are also in
`$DSH_HOME/profiles/acp/cordis.patch.yml`. An OpenRouter model then looks like
`openrouter/deepseek/deepseek-v4.1-flash-1017`.

`backend` defaults to `agentrelay`. `shell` selects a PowerShell executable or command; otherwise Freehand looks
for `pwsh` (`FREEHAND_AGENTRELAY_SHELL` can override the default). The default timeout is `default_timeout_s: 600`.
Each route can set `reasoning` (default `high`), `timeout_s`, `provider_args`, and arguments appended per mode
in `mode_args`. The model sees aliases in name order, the default marker, and each optional `description`
(a non-empty single line of up to 512 characters). Use environment variables and provider sign-in for credentials.
The `max_output_chars` setting defaults to `20000` and caps the answer text returned to the model,
not the status, metadata, or artifact on disk.
`max_parallel` allows 1–16 concurrent delegations and defaults to `16`. It applies only to calls that opt
into parallel execution. `audit` defaults to `"auto"`; see the workspace audit modes below.

Application-managed sessions inherit home settings when their own `config.json` has no `subagent` section.
To override them, add a `subagent` section to the session file. Use `"subagent": null` to disable delegation
for that session. Standalone runtime directories use their own config. When Settings first changes the home
configuration, it records a fingerprint of the previous section if it was a JSON object. Older
application-managed sessions with an exact copy of that object then follow home settings. An explicit
`"subagent": null` keeps delegation disabled in legacy sessions too. If the original home section was absent
or `null`, any legacy session with its own object keeps that local configuration, including an object with
default values. To inherit, remove the local `subagent` section and any `"subagent_source": "session"` entry.
To pin a legacy session to its own section, set `"subagent_source": "session"` in that session's file.

The runtime applies changes when it starts or begins a user turn. A message steered or delivered into an active
turn uses that turn's settings. If the relevant file is unreadable or invalid during a session, Freehand keeps
the last valid settings and reports a configuration error.

`freehand --no-subagent` disables delegation for that process; `freehand --no-tools` disables all model tools.
`FREEHAND_DISABLE_SUBAGENT=1` also blocks the tool. `max_depth` defaults to `1`; the tool is hidden at that
depth or higher. Freehand always disables subagent calls in its own delegated children, even with a higher
configured limit.

## Calls and artifacts

A call supplies `description` and `prompt`, plus the route key `model` if there is no `default_model`.
`mode` defaults to `read_only`. `cwd` defaults to the parent session's working directory; relative paths
start there. Omit `timeout_s` to use the route's `timeout_s` or `default_timeout_s`. Pass it only
to impose a call-specific time limit. Set `require_status` to ask AgentRelay to require the child to end with
`STATUS: complete`.

`execution: "sequential"` is the default. Consecutive valid calls with `execution: "parallel"` in one model
turn run together, up to `max_parallel`. Sequential calls, invalid calls, and other tools separate those
groups. The transcript keeps tool results in the original call order. Use parallel execution for independent
reviews or disjoint working directories, and sequential execution for dependent steps or edits to the same
directory.

An eligible successful call returns a `resume_id` that is local to the parent session. Pass it with the same
route and working directory to continue the child's conversation. If a default route is configured, omitting
`model` on resume keeps the saved route. Access mode is selected afresh on each call.

Freehand records the dispatched prompt, tool result and process logs under `<session>/subagents/<call_id>/`.
The result includes the status, model and mode, a summary, and paths to the full answer and `meta.json`.
When AgentRelay exposes the raw provider logs, Freehand also copies them here. The terminal, Web/Desktop
activity, and exports show the call and its result without requiring the raw logs.

## Trust boundary

Enable the tool only with a trusted AgentRelay script, provider executables and route configuration. The
model can choose an existing working directory; this capability does not sandbox provider processes or
restrict them to that directory. Use provider tool restrictions where available.

- `read_only` is the default. It gives the child a read-only instruction, applies configured provider
  arguments for the mode and can audit the working directory before and after the call. The instruction asks
  the child to use `git --no-optional-locks` for read-only commands such as `status` and `diff`.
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
non-ignored files; ignored caches and artifacts are not scanned. The filesystem fallback visits at most
50,000 entries per snapshot. It uses metadata for files over 1 MiB, entries after the 32 MiB hash budget,
common cache and build trees, and Windows cloud placeholders.

Stop or the 10-second snapshot deadline returns an incomplete audit without waiting for a stalled filesystem
operation. The OS may keep that operation alive. It occupies one of four scan slots until it returns, so a
stalled filesystem cannot cause a growing backlog of scan threads. If every slot is busy, the next audit
reports `incomplete`. A call cancelled in the queue without launching its child has no audit to complete.

Calls in a parallel group that share a `cwd` share snapshots; a change is evidence about the directory, not
about which child made it. If `read_write` overlaps a restricted call in the same directory, the report marks
the overlap so it does not treat the shared changes as a violation by the restricted call.

The audit excludes the calls' artifact directories and the parent session's journal and resume catalog. It
does not undo changes or detect writes outside `cwd`, transient changes restored before the second snapshot,
or changes behind links that are not followed. An incomplete audit is not proof of an unchanged directory.
A violation includes affected paths, with the full list in `meta.json`.

Delegated Freehand processes, including continuations, cannot use the `subagent` tool. The effective
limits are per invocation; they do not modify the child's saved settings.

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
