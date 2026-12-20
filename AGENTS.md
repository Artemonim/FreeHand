# Rules for coding agents in this repository

Freehand itself loads this file into the first message of a session started here. Other agents that read `AGENTS.md`
do the same.

## Commands

```bash
uv sync --extra dev                                # set up
uv run pyflakes src tests .github/scripts tools/ci  # lint; must print nothing
uv run pytest -q tests/test_runtime.py -k <name>   # targeted test (fast: run this while iterating)
uv run pytest -q tests/test_web_e2e.py --require-browser  # targeted real-browser test file
# Broad local core check (3 parallel shards, ~1.5-2 min); avoid single-threaded `pytest -q` (~15 min with Chrome):
uv run --no-sync python .github/scripts/ci.py parallel --shards 3 -- uv run --no-sync pytest -q --suite=core
```

While iterating locally, run `pyflakes` and only the directly affected test file(s); leave the full cross-OS and full
browser suite to GitHub CI rather than running single-threaded `uv run pytest -q` after every edit.

When changing `src/freehand/runtime/`, verify stdlib-only imports on the minimum Python version, without site
packages (`winprocess` is Windows-only):

```bash
uv run --no-project --python 3.12 python -I -S .github/scripts/check_runtime.py
```

When changing `desktop/`, run `python3 ../.github/scripts/npm_audit.py`, `npm run test:build-deps`, and
`npm run test:updates` inside `desktop/`.

## Layout

- `src/freehand/runtime/`: the agent loop, providers, and fork runtime tools (`filetools.py`, `subagent.py`,
  `subagent_jobs.py`, `compaction.py`, `keepalive.py`, `winshell.py`, plus Windows-only `winprocess.py`). Standard
  library only, Python 3.12+. Harbor copies this directory without the installed package. Only Harbor setup may
  provision Python; it passes the checked interpreter to `run.sh`, which validates it and never installs packages.
- `src/freehand/`: Python 3.12+ CLI and shared session code. Use `freehand web` for interactive work or
  `freehand -p TASK` / `freehand --resume ID -p TASK` for headless runs. `headless.py` separates progress on
  stderr from the answer or schema 1 JSONL on stdout. Plain progress and HTML export use `markdown-it-py`.
  `model_catalog.py`, `textutil.py` and `user_shell.py` are independent of terminal UI libraries.
- `src/freehand/control.py`, `server.py`, `workbench.py`, `web/`: the browser interface (`freehand web`), including
  `panels.js` and `workbench.js`. Standard library and plain JavaScript, no build step and no dependency.
  `desktop/` is an Electron shell around it and holds no agent code.
- `run.ps1` / `build.ps1`: Windows build/update helpers for the local fork (`status`, `update`, `build`, `autostart`).
- `TODO.md`: active roadmap and track specifications for this fork.
- `src/freehand/ui_state.py`: revision-aware draft and preference storage in `workbench.sqlite3`.
  `/api/ui-state` and the legacy `/api/workbench/state` share this store during the UI migration.
- `src/freehand/prompt.md`: the system prompt.
- `tests/`: offline tests. `fakes.py` and `fake_providers.py` script the model APIs; `waiting.py` provides the
  shared wait helper for asynchronous work.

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

- **Superhand (Track 2 Reborn):** this is an independent MIT fork. Port selected upstream fixes instead of designing
  for regular upstream merges. Preserve Microsoft attribution and third-party notices. Python 3.12+ is the baseline
  for the entire project, including CI. Follow `TODO.md` in order: move consumers, builds and tests before removals.
- **Target architecture:** ChatGPT / OpenAI via Responses, OpenRouter and Kimi Coding via Chat Completions (also
  for local compatible servers). R.6 replaces the current Web UI with modular TypeScript, React and Vite behind a
  desktop bridge. Keep `freehand`, `FREEHAND_HOME`, existing sessions and exports compatible throughout Reborn.
- **Live editable root vs development worktree:** on this machine, `G:\GitHub\FreeHand` (`dev`) is the live editable
  install root backing the installed `freehand` CLI (`uv tool` editable). When developing FreeHand code from inside a
  running FreeHand session (especially with `provider: "Freehand"` subagents), do NOT edit Python/JS code directly in
  `G:\GitHub\FreeHand`; work in an operator-approved Git worktree branched from `dev` (e.g., under
  `G:\GitHub\.worktrees\FreeHand\`) so intermediate edits cannot break live subagents.
- **Isolated test state:** tests and local UI smoke servers must always use a temporary `FREEHAND_HOME` (`tmp_path`)
  and a non-conflicting port—never touch the operator's live `~/.freehand`.
- **Headless test contract:** direct pytest, agent runs, Desktop smoke and local/GitHub CI run without visible
  windows, browser launches, external file handlers or interactive recovery dialogs, even on failure. A browser
  test uses headless Chromium. Windows console signal tests keep a real hidden console; scheduled test tasks use
  windowless executables and verify their own console visibility. Smoke failures report errors and exit nonzero.
  Windows CI and pytest fail on new visible windows attributable to the test run. Check identity and baseline;
  never read window titles, log private data or hide/close other windows. Exercise regressions with a simulated
  window boundary, not a visible test window. Detection complements prevention: a transient window can evade sampling.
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
  Desktop/Web/CLI clients, and preserving default behavior byte-for-byte when an opt-in feature is off
  (`bash_jobs.enabled = false`).
