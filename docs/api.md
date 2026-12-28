# Freehand local API: multiplexed multi-session SSE

This document defines the additive multi-session SSE contract for the local `freehand web` / Desktop service. It
describes the new ticket and stream endpoints, the independent `(event_cursor, jobs_cursor)` channels, bounded queue
overflow recovery, and the session snapshot cursor fields. Existing routes keep their current behaviour; see
[Legacy behaviour unchanged](#legacy-behaviour-unchanged).

The service listens on loopback only. Every request must carry the server's own `Host` header. Requests that change
state must have `Content-Type: application/json`, must come from this server's own `Origin` when an `Origin` header is
present, and need the bearer token. JSON Schemas for existing REST payloads and the multiplexed SSE envelope are
defined in `freehand.api.schemas` and served by the read-only endpoints described in
[JSON Schemas](#json-schemas).

## Authentication

- **REST requests** use `Authorization: Bearer <token>`. The short-lived, path-scoped GET tickets from `/api/ticket`
  never authorize a POST and never authorize the multiplex stream.
- **`POST /api/events/ticket`** uses the normal POST checks: matching `Host`, matching `Origin` when present,
  `Content-Type: application/json`, and a valid bearer token. A path ticket in the query string is not accepted.
- **`GET /api/events?ticket=<ticket>`** requires matching `Host` and matching `Origin` when present, and a dedicated
  stream ticket from `POST /api/events/ticket`. A bearer token alone does not open the stream. Missing, malformed,
  expired, or already used tickets receive the existing plain-text `403` response before any subscription exists.
  The stream ticket is consumed before session validation; it remains consumed even if validation or setup fails.
  Query parameters other than `ticket` and the `Last-Event-ID` header are ignored; neither can supply cursor state.

## `POST /api/events/ticket`

Request a single-use ticket bound to an exact, ordered list of sessions and reconnect cursors.

Request body (exactly one top-level key, `sessions`; session order is preserved):

```json
{
  "sessions": {
    "4f1c9a2e7b3d4c5e8a6f0b1c2d3e4f50": {"event_cursor": 42, "jobs_cursor": 7},
    "9a8b7c6d5e4f3a2b1c0d9e8f7a6b5c4d": {"event_cursor": null, "jobs_cursor": null}
  }
}
```

- `sessions` must be a non-empty JSON object keyed by non-empty session ids.
- Each session value must contain exactly `event_cursor` and `jobs_cursor`.
- Each cursor is either `null` (fresh start: no replay for that channel) or an integer from `0` through
  `9999999999999999` (16 decimal digits, i.e. `< 10^16`). Booleans, strings, floats, negative numbers, and larger
  integers are rejected.
- Any structural violation returns `400` with an `ApiError` JSON body (`{"error": ..., "code": "error"}`).

All requested sessions are resolved and validated (existing, valid, not closed) before any ticket is issued. If any
session is missing, invalid, closed, or the server is shutting down, the normal API error status (`404`, `503`, ...)
is returned and no ticket is issued; validation is all-or-nothing.

Success response:

```json
{"ticket": "<opaque token>", "expires_in": 120.0}
```

- Tickets are random `secrets.token_urlsafe(32)` values stored separately from legacy path tickets under the Hub lock.
- Lifetime is `MUX_TICKET_TTL_S = 120.0` seconds. Expired tickets are purged when tickets are issued or consumed.
- Each ticket is single-use: consuming it pops it atomically. A second use returns `403`.
- Each ticket authorizes only one `GET /api/events` connection for exactly the bound sessions and cursors. Request a
  new ticket for every reconnect.

## `GET /api/events?ticket=<ticket>`

Opens one multiplexed SSE stream for all sessions bound to the ticket.

1. Host/Origin checks run before the ticket is consumed.
2. The ticket is consumed atomically; invalid or reused tickets fail with plain-text `403`.
3. Every bound session is resolved and validated again before any SSE header is sent and before any subscription is
   registered. Missing/invalid/closed sessions fail closed with a normal JSON API error (for example `404`), no SSE
   `200` is sent, and no partial subscription remains. A failure during setup rolls back any subscriptions already
   registered for that request and fails before headers.
4. Sessions are prepared one at a time, taking only that session's controller lock (never two session locks at
   once). Under that lock the current state is read, replay/resync is computed against the ticket cursors, the
   `hello` and replay frames are prepared, and the subscription is registered on that controller's channels before
   the lock is released, so no live event can fall between replay and publication.
5. Only after all sessions are ready does the server send `200` with
   `Content-Type: text/event-stream; charset=utf-8`, `Cache-Control: no-store`, and `Connection: close`.
6. The stream itself never holds a session lock while writing to the socket, and it never takes a session lease.
   Idle streams receive the keep-alive comment `: ping\n\n` at the server ping interval.

SSE framing:

- Every event is `data: <json>\n\n` with an explicit `session_id`.
- The multiplex stream never emits `id:` lines and never reads or encodes cursor maps in `Last-Event-ID`.
- Comments are `: ping\n\n`.

### `hello` frame

Exactly one `hello` frame is emitted for every bound session before that session's replay or live records:

```json
{
  "type": "hello",
  "session_id": "<sid>",
  "state": { "...": "current GET /api/sessions/{sid} state snapshot" },
  "jobs": ["<state background_jobs snapshot>"],
  "bash_jobs": ["<state bash_jobs snapshot>"],
  "event_cursor": 42,
  "jobs_cursor": 7,
  "events_resumed": true,
  "jobs_resumed": false,
  "events_resync": false,
  "jobs_resync": true
}
```

- `event_cursor` / `jobs_cursor` are the current channel heads at snapshot time.
- `jobs` and `bash_jobs` are the current `background_jobs` and `bash_jobs` snapshots from `state`.

## Channels, cursors and replay

Each controller owns two independent channels:

| Channel | Events | Cursor field | Ring |
| --- | --- | --- | --- |
| `events` | every emitted event except `subagent_job` and `bash_job` | `event_cursor` | 500 records |
| `jobs` | `subagent_job` and `bash_job` | `jobs_cursor` | 500 records |

- Each channel starts at cursor `0` and increments by one for every published record. Cursors are independent: heavy
  job traffic cannot advance the conversation channel cursor and vice versa.
- A channel record is a copy of the emitted event payload (including the legacy `seq` when present) plus `channel`
  and the channel's cursor field.
- Replay rules per channel, matching the legacy ring math:
  - `null` cursor: fresh start; no replay; `resumed = false`, `resync = false`.
  - cursor equal to the channel head: caught up; no replay; `resumed = true`, `resync = false`.
  - cursor within the channel's 500-record ring: replay records with cursor greater than the given cursor;
    `resumed = true`, `resync = false`.
  - negative cursor, cursor greater than the head, an empty history when cursor is behind the head, or a history
    whose oldest record is more than one past the given cursor: gap; no replay for that channel; `resumed = false`,
    `resync = true`.
- A rewind invalidates both channels: their histories are cleared and both cursors increment by one, so every
  pre-rewind cursor becomes a gap. Every active multiplex subscription for that session also receives an explicit
  non-sticky `resync` frame for both channels with `"reason": "rewind"` (see
  [Bounded queues, overflow and explicit resync](#bounded-queues-overflow-and-explicit-resync)).
- A local rewind emits the `external` snapshot event (full state and history) on the `events` channel for
  multiplex subscribers even when no legacy `/api/sessions/{sid}/events` listener is attached; legacy listener
  behaviour is unchanged. Independent resync means one channel or one session can require resync without resetting
  neighbouring sessions or the other channel.
- Replayed records from both channels are merged in legacy `seq` order to preserve emission order while keeping each
  record's own channel cursor field. Each session's `hello` is sent before that session's replay and live records.

### Replay and live record frames

Every replay or live record is the original event payload plus authoritative fields:

- `session_id`: always the bound session id; overrides any payload value.
- `channel`: `"events"` or `"jobs"`.
- `event_cursor` when `channel == "events"`, or `jobs_cursor` when `channel == "jobs"`.
- The legacy `seq` is preserved when the event had one.

Job records preserve `job_id` and `revision` (and their lifecycle fields), so clients apply revisions idempotently.
The `hello` snapshot (`state`, `jobs`, `bash_jobs`) is the basis for lifecycle resync.

## Bounded queues, overflow and explicit resync

- Publication from `Controller.emit` into a subscription is non-blocking. Each subscription has a bounded live queue
  per `(session, channel)` with capacity `LIVE_LIMIT = 256` records. `push` only briefly takes the subscription's own
  condition lock, never writes to the socket, never waits for capacity, never takes a session lock, and never raises
  into `emit`.
- The per-session prelude (`hello` plus replay) is bounded separately by the channel rings (at most one `hello` plus
  500 `events` records and 500 `jobs` records per session).
- If a live queue is full, that queue is cleared and only that `(session, channel)` is marked closed for this
  subscription. Further records for that channel are dropped. Later the writer emits exactly one explicit frame:

  ```json
  {"type": "resync", "session_id": "<sid>", "channel": "events", "reason": "overflow"}
  ```

  Overflow closure is sticky per `(session, channel)` for this subscription. The other channel of the same session
  and all other sessions keep flowing undisturbed.
- A rewind invalidation (see [Channels, cursors and replay](#channels-cursors-and-replay)) notifies every active
  multiplex subscription for the affected session and queues one explicit non-sticky frame per channel:

  ```json
  {"type": "resync", "session_id": "<sid>", "channel": "events", "reason": "rewind"}
  {"type": "resync", "session_id": "<sid>", "channel": "jobs", "reason": "rewind"}
  ```

  For that session and channel only, queued pre-rewind live records are dropped and the marker is delivered before
  any subsequent new events (after that session's prelude, preserving `hello` and replay order). Multiple rewinds
  before the writer drains coalesce into one pending `rewind` marker per channel. A rewind marker does not close
  the channel: new events after invalidation, including the `external` snapshot on `events`, continue queuing
  behind the marker with their normal cursors. If the channel is already overflow-closed, its existing `overflow`
  resync semantics remain and the rewind marker is not duplicated. Other sessions and the other channel keep their
  queues and cursors untouched. The notification takes only the subscription's condition lock, never writes to the
  socket, never takes a session lock, and never raises into the rewind.
- The writer drains fairly round-robin across sessions and across the two channels of a session, keeps prelude order
  per session, and never holds a session or subscription lock while writing to the socket. A slow client therefore
  cannot block event publication or other sessions.

## Explicit recovery procedure

A `resync` signal is never a silent loss. When either appears:

- `hello` reports `events_resync: true` or `jobs_resync: true` for a session; or
- a `{"type": "resync", "session_id": ..., "channel": ..., "reason": "overflow"}` data frame arrives; or
- a `{"type": "resync", "session_id": ..., "channel": ..., "reason": "rewind"}` data frame arrives;

the client refreshes only the affected session/channel:

1. Fetch `GET /api/sessions/{sid}` for the affected session. The response includes `state`, `history`, `job_seq`, and
   the additive cursor fields `event_cursor` and `jobs_cursor` (sampled under the same controller lock as `job_seq`).
   For a rewind, the affected session's `external` snapshot event (delivered on `events` after the rewind marker)
   also carries the refreshed state and history.
2. Request a new ticket with `POST /api/events/ticket` using an explicit cursor map:
   - for the affected session/channel, use the cursor from the refreshed snapshot (or `null` to start fresh); for a
     rewind both channels of the affected session were invalidated, so refresh both from the snapshot cursors;
   - for every unaffected session and the unaffected channel of the same session, keep the last cursor received from
     the stream so they replay from where they were without a reset. Neighbouring sessions are unaffected by a
     rewind and keep their cursors and queues.
3. Reconnect with `GET /api/events?ticket=<new ticket>`. All sessions are validated again before subscribing; valid
   neighbours replay from their supplied cursors and continue normally. A reconnecting client that still supplies a
   pre-rewind cursor for an invalidated channel sees a cursor gap: that channel reports `events_resync: true` or
   `jobs_resync: true` with no replay, never a silent reset.

Never encode the cursor map in `Last-Event-ID`, and always obtain a new ticket on reconnect.

## Session snapshot cursor fields

`GET /api/sessions/{sid}` keeps all existing fields and adds:

- `event_cursor`: current `events` channel head.
- `jobs_cursor`: current `jobs` channel head.

Both are sampled under the controller lock alongside `job_seq`. Existing fields such as `job_seq`, `asset_ticket`,
and `asset_ticket_expires_in` are unchanged.

## JSON Schemas

Machine-readable JSON Schemas for the existing REST payloads and the multiplexed SSE envelope are exposed by two
read-only, bearer-authenticated GET routes:

- `GET /api/schemas` returns `{"schemas": {<name>: <schema>, ...}}` with all eight schema documents.
- `GET /api/schemas/<name>` returns the schema document for that exact public name. Unknown names and any extra path
  segments return the normal `404` `ApiError` JSON body.

Both routes use the normal REST GET checks: matching `Host`, matching `Origin` when present, and
`Authorization: Bearer <token>`. Path tickets from `/api/ticket` are not accepted (they are scoped to the session or
`bootstrap.js` paths) and no query ticket is honoured. Neither route changes state or reads or writes files. The
schemas are served live from `freehand.api.schemas.SCHEMAS`; no validation dependency is added and ordinary
endpoints do not validate their payloads against them at runtime.

Every document is a standalone JSON Schema draft 2020-12 schema (`$schema` set to the 2020-12 dialect, unique
`$id` `urn:freehand:api:schema:<name>`, a `title`, and local `$defs` only, with every `$ref` pointing to
`#/$defs/...`), so an external validator can validate any document without resolving remote references.

- `overview`: response of `GET /api/state` (`Hub.overview`): `version`, `message_modes`, `cwd`, `no_project`,
  `home`, `sessions` (`SessionRow`), `model`, `reasoning_effort`, `models_scope`, `service`, `connection`,
  `projects` (`Project`), `projects_total`, `pinned`, `trust`, `project`, `efforts`, `default_efforts`,
  `theme`, `show_thinking`, `ready`, `git`. A `SessionRow` has exactly one of `transcript_path` or
  `session_folder_path`; `Project` is shared by `projects` and `no_project` (`path` is `null` for `no_project`).
- `session_state`: response of `GET /api/sessions/{sid}`. Requires `state`, `history`, `job_seq`, the additive
  `event_cursor` and `jobs_cursor` (non-negative integers), `asset_ticket` (non-empty string) and
  `asset_ticket_expires_in` (number). `state` describes the full `Controller._snapshot` payload: identity and
  path fields, model/effort/connection, retry and transport notices, keepalive, `background_jobs`, `bash_jobs`,
  `todos`/`todos_error`/`todos_preserved`, usage and team cost totals, `queued`/`queued_messages`, `pending`
  and the remaining live status fields.
- `timeline`: the timeline array used as `history` in `session_state` (the output of
  `export.timeline_with_pictures` as shaped by `api.events.history`): `oneOf` every emitted event type
  (`user`, `shared`, `assistant`, `thought`, `finish`, `context_edit` viewed/edit, `compaction`, `interrupt`,
  `turn_end`, `changes`) plus the `tool` variants for file tools, `subagent`, `subagent_jobs`/`bash_jobs` and
  the command/other tools (`bash`, `powershell`, `cmd`, `apply_patch`, `view_image`, `checkpoint`, `todo`).
- `connections`: both connection list routes via `oneOf`: `GET /api/workbench/connections` (`active`, `items`
  with `config`, `credential`, `warning`, `default_model`, `models`, and `presets`) and
  `GET /api/sessions/{sid}/connections` (`items` with `id`, `name`, `models_scope`, `current`, `can_list`).
  Connection `config` objects stay open.
- `todos`: the session todo plan payload `{todos, todos_error, todos_preserved}` embedded in `state`: each item
  requires non-empty `id` and `title`, a `status` of `pending`, `in_progress`, `completed` or `blocked`,
  optional `note`/`blocked_reason`, and no extra fields.
- `jobs`: background jobs snapshot `{jobs: [SubagentJob], bash_jobs: [BashJob]}` matching the `hello` snapshot
  contract. The shared `subagent_job` and `bash_job` definitions are used by `state.background_jobs`,
  `state.bash_jobs` and the `hello` frame, keeping their optional snapshot fields unchanged. The `jobs`-channel
  frames reuse those definitions through `allOf` and additionally require `job_id`, `revision`, `state` and
  `status` alongside the envelope fields.
- `usage`: response of `GET /api/workbench/usage`: `{items: [UsageRow], note}` where each row carries the session
  row fields, cost/input/output/seen/status fields, the team cost fields, and the busy-only optional `since`,
  `doing`, `steps` and `commands`. The row's totals are for the lifetime of the conversation. An optional
  `history` object provides the dated root usage for the [Usage panel](workbench.md#usage-by-date):
  - `calls` contains the conversation's own recorded model calls after the last fork. Each has `ts` (Unix
    seconds), `model` (requested, falling back to the response model), `auth_kind` (`chatgpt`, `api_key` or
    `none`), `cost_micros` (millionths of USD), `input` and `output` (tokens). All but `ts` may be `null` for
    unknown values. A credential type does not identify the full service route.
  - `undated` is `null` or a separate subtotal with the same three amount fields. It does not belong to any
    period. A branch's inherited lifetime totals are not evidence of additional usage by that branch.
  - `incomplete` flags gaps such as undated usage or a damaged journal. A dated call with an unknown price
    has `cost_micros: null` even if the journal is otherwise complete. An empty `calls` array is not a reason
    to date the session's lifetime cost by `updated`.
- `sse_envelope`: the JSON object in each `data:` line of the multiplexed `GET /api/events` stream only; legacy
  `GET /api/sessions/{sid}/events` frames are unchanged and not covered. `oneOf`: `hello`, an `events`-channel
  record, two `jobs`-channel variants split by `type` (`subagent_job` and `bash_job`, each `allOf` the matching
  job definition plus the `session_id`/`channel`/`jobs_cursor` envelope and required `job_id`, `revision`,
  `state`, `status`), or `resync` (`channel` `events`/`jobs`, `reason` `overflow`/`rewind`). On the live/recovery
  `jobs`-channel `subagent_job` branch, `state` (`queued`, `running`, `no_progress`, `finished`, `terminal`) and
  `status` (`queued`, `running`, `no_progress`, `finished`, `ok`, `error`, `cancelled`, `timed_out`, `violation`,
  `interrupted`) are constrained to those runtime lifecycle token sets, while the shared `subagent_job` definition
  used by snapshots, history and `hello` stays open for snapshot/history/legacy records. Every variant requires
  `session_id`; channel records require their `event_cursor` or `jobs_cursor`, and their original event payload
  fields stay open.

## Constants and limits

| Constant | Value | Meaning |
| --- | --- | --- |
| `MUX_TICKET_TTL_S` | `120.0` s | stream ticket lifetime (`freehand.api.mux`) |
| ticket token | `secrets.token_urlsafe(32)` | single-use bearer-style stream ticket |
| channel ring | `500` records | per channel per controller (`HISTORY_MAX`) |
| live queue | `256` records | per `(session, channel)` per subscription (`LIVE_LIMIT`) |
| cursor maximum | `10^16 - 1` | 16-digit non-negative integer |

## Legacy behaviour unchanged

- `GET /api/sessions/{sid}/events` is unchanged: it still uses `Last-Event-ID` over `after`, `jobs_after`, its own
  500-record ring, legacy `resume`/`jobs_resync` fields, `id:` lines, ping, and per-session path tickets.
- `GET /api/ticket` path-ticket semantics and storage are unchanged and separate from multiplex stream tickets.
- `POST /api/sessions/{sid}/*` session lease behaviour, closed/legacy fail-closed sessions, and endpoint key
  isolation are unchanged.
- `Hub.overview`, draft POST handling, model-visible prompt/tool behaviour, and legacy streaming are not changed by
  the multiplex stream.
