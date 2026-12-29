# Local subagent diagnostics

Compare the routes configured for [delegation](subagents.md), including on native Windows.

```console
freehand diag
freehand diag --days 7 --route "Middle SWE" --provider Freehand --json
```

The command only reads `sessions/*/subagents/*/meta.json` under `FREEHAND_HOME` (default `~/.freehand`).
It works with an absent home and never initializes it, migrates settings, reads credentials, opens provider
databases or contacts a service. The command uses the saved diagnostics even if the child session has since
been resumed or removed. It does not reconstruct missing measurements from old sessions.

## Reading the comparison

- The lookback is a positive number of 24-hour days, including fractions, ending now. The default is seven.
  Jobs use their ISO `started_at` (UTC if naive) or the metadata modification time if missing or invalid.
  Route and relay provider filters match the original names exactly, ignoring case, before display redaction.
  For example, `--route "swe: a"` selects `SWE: A`.
- Each group is one combination of route alias, relay provider, requested model and reasoning effort.
  The provider identifies the runner, such as Freehand or Codex. It does not identify the child's API endpoint.
  Use different aliases for different connections to the same model. Grouping preserves all four original
  identifiers. Missing labels appear as `?`. Hidden labels receive distinct numbers such as `?1` and `?2`
  within each column of this report. Known efforts use lowercase unless that would obscure a case distinction.
- `n` counts final jobs, once per job ID or once per metadata file for older jobs without usable IDs.
  `ok`, `err`, `timeout`, `violation` and `cancel` partition that count by final status. Cancel includes
  `interrupted`. A violation takes precedence over an underlying timeout. Running jobs are excluded.
- `duration_s` measures parent execution through the relay's exit, excluding queue and final audit time.
  `peak_context_tokens` is the largest observed model input for a job. Both report the sample count and median
  (mean of the middle two for even counts). Duration p90 is the sorted value at one-based rank
  `ceil(0.9 * sample count)`. Peak also reports the maximum across jobs.
- `followup_cache_hit_pct` is 100 times the sum of follow-up cached tokens divided by the sum of corresponding
  input tokens. The report includes both sums. A job without a valid denominator contributes neither sum.
- WS, retry and throttle in the table give total WebSocket fallbacks, retry waits and throttled seconds.
  JSON also includes the throttle wait count. Drops and compactions are sums. The limit column counts
  `subscription_sharing_usage_limit_exceeded`. The error breakdown counts one final code per unsuccessful job.
  A code absent from `error_codes` has no recorded occurrences.
- `edit_file`, `write_file`, `bash`, `powershell` and `cmd` show calls, overall error percentage and percentages
  by kind. The table shows only shell tools with recorded calls. JSON includes all five tools. Both `pwsh` and
  Windows PowerShell use the `powershell` tool.
  Each percentage uses calls for which the error tally is available (`measured_calls`) as its denominator.
  For example, two `no_match` errors in ten measured edits give 20% even if there were other errors.
  JSON includes counts and percentages for each observed kind.

`--json` prints an object containing `days` and a sorted `groups` array. Missing measurements and rates with
zero denominators show as `-` or JSON `null`. The report skips unreadable job documents and invalid fields.
Old jobs still contribute their observed outcomes and durations. Sums and rates cover available samples only.

## What gets recorded

The optional top-level `diagnostics` in the job metadata stays outside the tool result, job notices and resume
catalog. Every runner records `status`, `timed_out` and, on failure, a safe `error_code` and optional HTTP
`error_status`. Codes include the final stop status, `missing_status_complete`, a known provider code,
`model_error` or `relay_error`. If the child succeeded but publication failed, the code is `artifact_error`
or `audit_incomplete`. A later successful attempt supersedes a failed attempt. The session's
`last_error_code` and `last_error_status` can describe a recovered attempt and alone cannot prove failure.

For an identified Freehand child, the parent reads its `.state/meta.json` and `log/journal.jsonl` at completion.
Only the direct child's activity belongs to the job. Missing fields are optional. The reader skips malformed
JSONL records, including a torn final line, and limits a metadata document or journal record to 32 MiB.
Partial data can understate event counts and peaks.

- `turns` counts loop iterations. `model_calls` counts accounted responses, including steering segments and
  summary calls. Multiple responses may share a turn. For counters present in both sources, the larger of the
  metadata delta and the observed journal count covers writes that reached only one file.
- `cache_hit_ratio` is `cached_tokens / input_tokens`. The matching `followup_` fields exclude only the
  session's first model call. Valid token pairs have nonnegative counts with cached at most input.
  `transport_counts` counts responses by `websocket` and `http`.
- `reasoning_items_in_total` and `reasoning_items_out_total` sum the per-call counts. The `reasoning_drop_events`
  counter increases when a full request sends zero items after a comparable request returned some. Comparison
  requires matching model identity. WebSocket continuations contribute output to their chain and may
  legitimately send zero items. Summary requests stay separate from that chain. API/model switches, explicit
  reasoning removal, transcript edits or reverts, rewinds, refusals, damaged records and successful compaction
  break continuity. This signal cannot prove that a provider lost information.
- `compactions` counts automatic `compaction` events and successful checkpoint compact receipts. Summary
  requests (`purpose=compaction`), block edits, no-ops and failed attempts add no compactions.
- `tool_calls_by_name` counts `tool_call` records. `tool_errors_by_name` counts `tool_error` records with
  `total` and `by_kind` per tool. Unknown names and categories map to `unknown`. A killed shell command or
  a structured subagent failure recorded as `tool_result` stays a result. A failed `bash_jobs` query counts once.
  A `bash_jobs` wait that reaches its total or idle timeout (including a zero-second poll) returns `timed_out`
  as a `tool_result`, not a `tool_error`.

On resume, the parent captures cumulative counters, the journal byte offset and a suffix fingerprint
before launch. Only nondecreasing counter deltas and new journal records qualify. Earlier calls establish
whether the first new response is already a follow-up. The last 64 KiB before the boundary can establish
reasoning continuity across jobs. A running marker carries the baseline for crash recovery.
The parent checks that exactly one headless submission matches the delegated prompt, using the job's existing
`prompt.md` during recovery. This comparison adds no prompt text to diagnostics. Queued and context-only
messages do not count as submissions. An unverifiable boundary, missing receipt, earlier model activity,
overlapping resumes, a separate retry or another submission (including interactive input) can leave only
the job outcome. Recovery never grants a continuation based on diagnostic evidence.

## Journal fields and privacy

`model_call` includes `transport` and `auth_kind` (`chatgpt`, `api_key` or `none`).
`reasoning_items_in` and `reasoning_items_out` count wire input and response items.
Chat uses the first available representation per assistant message, preferring reasoning details, then reasoning
text, then signed Google tool calls. `ws_continuation=true` identifies an additional WebSocket segment.

`model_error` records one failed attempt with `terminal`, `error_type`, `code`, `status` (0 if unavailable),
`transport`, `auth_kind`, last input size (`input_tokens_last`) and prior retry time (`retried_s`).
Stopping a request does not count the resulting socket or stream interruption as a model error. Earlier failed
attempts, such as an overflow that triggered a summary, still count.
`model_retry_wait` records `layer`, one-based `attempt`, `status`, `code` and planned seconds (`wait_s`).
`transport_fallback` marks a switch from WebSocket to HTTP. The corresponding `message`, `reason` and
`detail` fields use structural error categories or fixed descriptions. Session counters
`retry_waits` and `ws_fallbacks` count these decisions. `throttle_waits` and `throttle_wait_s` count completed
overload, HTTP 429 and server-error waits and their seconds.

`tool_error.error_kind` classifies invalid JSON or arguments, disabled tools, interruptions, unknown tools,
timeouts, runtime and file errors. File results and errors have `duration_s` rounded to milliseconds.
`content_chars` counts supplied write text. `edit_count` counts proposed entries and `edits_chars` sums the
lengths of supplied old and new text strings, in characters.

The added metrics contain counts and categories. Existing session files, reports, diffs and tool logs can
still contain private text. Keep the home private. The comparison omits raw messages, paths, IDs, arbitrary
map keys and credential-like labels. Short route and model names remain visible. Never use secrets as names.
