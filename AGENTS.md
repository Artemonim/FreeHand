# Rules for coding agents in this repository

Freehand itself loads this file into the first message of a session started here. Other agents that read `AGENTS.md`
do the same.

## Commands

```bash
uv sync --extra dev                                # set up
uv run pyflakes src tests .github/scripts          # lint; must print nothing
uv run pytest -q tests/test_runtime.py -k <name>   # targeted test (fast: run this while iterating)
uv run pytest -q tests/test_web_e2e.py --require-browser  # targeted real-browser test file
# Broad local core check (3 parallel shards, ~1.5-2 min); avoid single-threaded `pytest -q` (~15 min with Chrome):
uv run --no-sync python .github/scripts/ci.py parallel --shards 3 -- uv run --no-sync pytest -q --suite=core
```

While iterating locally, run `pyflakes` and only the directly affected test file(s); leave the full cross-OS and full
browser suite to GitHub CI rather than running single-threaded `uv run pytest -q` after every edit.

When changing `src/freehand/runtime/`, verify stdlib-only Python 3.9 imports (POSIX-safe; `winprocess` is
Windows-only and imported conditionally under `os.name == "nt"`):

```bash
uv run --no-project --python 3.9 python -I -c \
  "import os, sys; sys.path.insert(0, 'src/freehand/runtime'); \
  import agent, providers, auth, shellenv, wsclient, calltrace, filetools, \
  subagent, subagent_jobs, compaction, keepalive, winshell; \
  os.name == 'nt' and __import__('winprocess')"
```

When changing `desktop/`, run `python3 ../.github/scripts/npm_audit.py`, `npm run test:build-deps`, and
`npm run test:updates` inside `desktop/`.

## Layout

- `src/freehand/runtime/`: the agent loop, providers, and fork runtime tools (`filetools.py`, `subagent.py`,
  `subagent_jobs.py`, `compaction.py`, `keepalive.py`, `winshell.py`, plus Windows-only `winprocess.py`). Standard
  library only, and it must import on Python 3.9, because it is copied into benchmark containers. Do not add a
  dependency or 3.10+ syntax here (`from __future__ import annotations` is what makes the type hints work).
- `src/freehand/`: the command line and the interactive interface (prompt_toolkit, rich), Python 3.10+.
- `src/freehand/control.py`, `server.py`, `workbench.py`, `web/`: the browser interface (`freehand web`), including
  `panels.js` and `workbench.js`. Standard library and plain JavaScript, no build step and no dependency.
  `desktop/` is an Electron shell around it and holds no agent code.
- `run.ps1` / `build.ps1`: Windows build/update helpers for the local fork (`status`, `update`, `build`, `autostart`).
- `TODO.md`: active roadmap and track specifications for this fork.
- `src/freehand/mcp.py`: the MCP client behind `freehand mcp`. Servers are reached from bash; they are never turned
  into tools of the model.
- `src/freehand/prompt.md`: the system prompt.
- `tests/`: offline tests. `fakes.py` and `fake_providers.py` script the model APIs; `repl_driver.py` drives the
  interactive interface in a pseudo-terminal.

## Rules

- What the model sees (`prompt.md`, the tool descriptions in `tool_specs`, the status line, harness notes, the
  first message's context block in `session.context_block`) is not changed as part of another task. Ask first.
- Keep context model-managed by default: do not add hidden scheduled compaction (last-resort edge-of-window fallback
  compaction remains documented in `docs/config.md`), unsolicited approval prompts, or implicit behavior that decides
  for the model without an explicit setting or task spec. Explicit opt-in fork tools (such as `subagent`/
  `subagent_jobs`, `file_tools`, opt-in scheduled `compaction`, and planned `bash_jobs` / `todo` in `TODO.md`) are
  allowed when explicitly requested and guarded by config/tests.
- A change in behaviour comes with a test. Never call a real model API from a test.
- The version lives in four places that must match: `__version__` in `src/freehand/__init__.py`, `VERSION` in
  `src/freehand/runtime/agent.py`, `version` in `desktop/package.json`, and `desktop/package-lock.json`.
- Do not edit `CHANGELOG.md` in ordinary pull requests; maintainers update it at release time to avoid merge conflicts.
- Lines are at most 120 characters. Comments say why, not what.
- Never write credentials, tokens or the contents of `~/.freehand/auth.json` to a log, transcript or test fixture.
- Do not commit temporary debugging or reproduction artifacts (such as local `reproductions/` scripts or screenshots).
- After implementing a feature and verifying that its tests pass, commit your changes for that feature.
- Commit only your own changes; leave unrelated or pre-existing changes untouched unless explicitly asked to
  include them.
- Do not push or tag unless asked.

## Fork & Self-Hosting Policy

- **Additive-first (preserve `upstream/main` mergeability):** do not delete or artificially restrict upstream providers,
  settings, or existing UI panels. Place fork features in dedicated modules (e.g., `runtime/bash_jobs.py`,
  `runtime/todotool.py`, `web/agents_panel.js`) with minimal, well-tested wiring seams in core upstream files.
- **Live editable root vs development worktree:** on this machine, `G:\GitHub\FreeHand` (`dev`) is the live editable
  install root backing the installed `freehand` CLI (`uv tool` editable). When developing FreeHand code from inside a
  running FreeHand session (especially with `provider: "Freehand"` subagents), do NOT edit Python/JS code directly in
  `G:\GitHub\FreeHand`; work in an operator-approved Git worktree branched from `dev` (e.g., under
  `G:\GitHub\.worktrees\FreeHand\`) so intermediate edits cannot break live subagents.
- **Isolated test state:** tests and local UI smoke servers must always use a temporary `FREEHAND_HOME` (`tmp_path`)
  and a non-conflicting port—never touch the operator's live `~/.freehand`.
- **Operator-only live update:** merging finished worktree branches into `dev` and running `.\run.ps1 update` (note:
  `.\run.ps1` with no arguments defaults to `update`—always pass `.\run.ps1 status` for read-only checks) or
  rebuilding/restarting Desktop are operator actions performed when FreeHand is idle; agents never run
  `.\run.ps1 update` against the active FreeHand instance serving their own session.
- **No blind short kills on long suites:** when running long test suites or CI commands, stream/log progress or use
  the sharded core command (`ci.py parallel --shards 3 -- uv run --no-sync pytest -q --suite=core` on POSIX, or the
  Windows test slice from `.github/workflows/ci.yml` plus targeted tests on native Windows) rather than killing an
  actively progressing run on a short wall-clock timer.
- **Threat-model boundary (local single-user tool):** FreeHand runs as a local single-user CLI/Desktop/Web tool. A
  local attacker with the same OS user's rights (replacing session, config, or log files with hardlinks or symlinks,
  or local filesystem TOCTOU races by that user) is out of scope: do not add hardlink/symlink/TOCTOU checks or
  quarantine/mirror infrastructure to upstream files or fork modules, and do not reopen that class in reviews. In
  scope for browser-facing surfaces: validating `(session_id, job_id)` on Web/REST endpoints such as `bash_jobs`
  `tail`/`cancel` (no arbitrary file paths or path traversal), keeping the session lease consistent across
  TUI/Web/CLI clients, and preserving default behavior byte-for-byte when an opt-in feature is off
  (`bash_jobs.enabled = false`).
