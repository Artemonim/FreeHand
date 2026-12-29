# Rules for coding agents in this repository

Freehand itself loads this file into the first message of a session started here. Other agents that read `AGENTS.md`
do the same.

## Commands

From the repository root in PowerShell 7, use `.\ci.ps1 -Fast -SkipLaunch` by default, including for final
verification before ordinary commits and merges. A passing Fast run is sufficient unless Full is required below.
Commit only after a successful run with a fresh `.ci_cache/report.json` matching HEAD, the worktree and the index.
An interrupted run or a stale report does not count. Run individual tests or test files only to debug a failure
or reproduce a defect. After a fix, rerun CI to verify the result.

If the CI environment is missing, prepare it once from the repository root.

```powershell
$env:UV_PROJECT_ENVIRONMENT = Join-Path $PWD '.ci_cache/venv313'
uv sync --locked --extra dev --group ci --python 3.13
```

Use `.\ci.ps1 -SkipLaunch` (Full) for releases and update candidates, changes to `desktop/`, dependencies or
lockfiles, and work requiring browser tests, coverage, dependency audits or packaging. Fast skips those stages.
Use Full when debugging CI or investigating a failure that Fast cannot explain. A Full pass does not excuse
an unresolved Fast failure. Both commands skip the CLI smoke test. GitHub CI runs the cross-platform and browser matrix.

CI checks stdlib-only runtime imports with its own interpreter. For changes to `src/freehand/runtime/`, also
verify imports on the minimum version when CI uses a newer Python (`winprocess` is Windows-only).

```bash
uv run --no-project --python 3.12 python -I -S .github/scripts/check_runtime.py
```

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
- **Git hooks:** The `git push` restriction does not apply to standard Git hooks.
  The [local CI hook](docs/ci.md#local-git-hooks) checks the tested content before commit. On machines configured
  for automatic push, a `post-commit` hook pushes `dev` only. Fast-forward updates do not trigger it.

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
- **Updating FreeHand:** an explicit operator request to update FreeHand (for example, “выполните обновление”),
  `/update-freehand` or the compatible alias `/merge-to-dev` authorizes one update. Unless the operator narrows
  the scope, include all eligible accumulated development changes under the
  [update rules](.agents/skills/update-freehand/SKILL.md). Respect branch protections and any request to skip
  installation. Do not ask the operator to supply or reconfirm a commit SHA. In a running FreeHand session,
  prepare and verify the candidate in `integration/next` without moving live `dev`. A CI failure blocks
  installation but not autonomous diagnosis and repair within `/techlead` without weakening checks. Pin the full
  SHA and tree after clean checks; never substitute an unchecked revision. The first installation and external
  emergency recovery of [update handoff](docs/update-handoff.md) are manual and external while idle. On a
  compatible Windows install, request the independent worker from live `dev` with
  `.\run.ps1 request-update -Target <full-SHA> -Reviewed` (adding `-AutoResume` only when already supported by the
  installed `dev` checkout and running inside an open Desktop conversation). Return the ID and finish the turn;
  do not wait on your own lease. Only the worker can promote that SHA, build and restart Desktop after closing
  admission, confirming idle and stopping the bound processes. Never run `.\run.ps1 update` on the instance
  serving your session, bypass a refusal, use force or clean up a pending release. A bare `.\run.ps1` means
  `update`; always use `.\run.ps1 status` for read-only checks.
- **No blind short kills on long suites:** monitor CI heartbeats and stage logs in `.ci_cache/logs/`.
  Keep actively progressing runs alive. Check `.ci_cache/report.json` for the final result and stage scope.
- **Threat-model boundary (local single-user tool):** FreeHand runs as a local single-user CLI/Desktop/Web tool. A
  local attacker with the same OS user's rights (replacing session, config, or log files with hardlinks or symlinks,
  or local filesystem TOCTOU races by that user) is out of scope: do not add hardlink/symlink/TOCTOU checks or
  quarantine/mirror infrastructure to upstream files or fork modules, and do not reopen that class in reviews. In
  scope for browser-facing surfaces: validating `(session_id, job_id)` on Web/REST endpoints such as `bash_jobs`
  `tail`/`cancel` (no arbitrary file paths or path traversal), keeping the session lease consistent across
  Desktop/Web/CLI clients, and preserving default behavior byte-for-byte when an opt-in feature is off
  (`bash_jobs.enabled = false`).
