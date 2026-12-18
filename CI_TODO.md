# CI_TODO — FreeHand Local CI (Agent Enforcer 2)

Local Quality Gate specification for **FreeHand**, following the
[Agent Enforcer 2](https://github.com/Artemonim/AgentEnforcer2) three-layer local CI blueprint
(`ci.ps1` -> `tools/ci/build.ps1` -> `tools/ci/build.py`).

FreeHand already uses `run.ps1` / `build.ps1` for the operator harness (`status`, `update`, `build`,
`autostart`), where a no-argument invocation defaults to the live `update` action. CI therefore has a
separate entry point (`ci.ps1`); the harness scripts remain byte-for-byte unchanged.

## Binding Decisions

1. **Separate entry point.** `.\ci.ps1` is the only public local-CI command. `run.ps1` and `build.ps1`
   are not modified. The default profile is `Full`; `-Fast` is an explicit iteration profile.
2. **Three layers, one orchestrator.** `ci.ps1` validates flags and forwards to
   `tools/ci/build.ps1`. `tools/ci/build.ps1` is the only stage planner and owns cache, heartbeat,
   timeouts, reports, and logs. `tools/ci/build.py` executes one requested stage at a time and returns
   structured results; it does not plan or reorder stages.
3. **Locked CI tools.** CI-only Python tools (`ruff`, `coverage`, `pip-audit`) live in the separate
   `ci` dependency group in `pyproject.toml` and are locked in `uv.lock`. The project `dev` extra and
   runtime dependencies remain unchanged. CI runs with `uv run --no-sync`; it never mutates the lock or
   environment implicitly. The CI group requires Python 3.11 or newer because `pip-audit` uses
   `filelock` through `cachecontrol`. Python 3.10 resolves to a vulnerable version. This constraint
   applies only to the CI tools. The CLI supports Python 3.10 and the copied runtime supports 3.9.
4. **No mass formatting.** The upstream tree is not `ruff format`-clean (248 files would be reformatted)
   and has 155 lines longer than 120 characters across 38 tracked files in the baseline.
   Mass reformatting would violate `additive-first`.
   `fmt` is scoped to CI-owned Python files; `line-limits` is a 120-character ratchet that blocks new
   violations while tolerating the existing baseline.
5. **Coverage policy.** `coverage` always runs in `Full` and is skipped in `-Fast`. Target thresholds
   are the AE2 defaults: `warn < 75%`, `fail < 60%`. A blocking 60% floor is enabled only after the
   measured baseline on the repository's representative suite is recorded here; otherwise the stage is
   `warn < 75%` with no fail floor and an explicit policy TODO.
6. **Security policy.** `security` runs in `Full` and is skipped in `-Fast`. It runs the project's
   existing `npm_audit.py` (including its reviewed advisory allowlist and expiry) plus pinned
   `pip-audit` against the locked Python environment. Network or registry failure is a `fail` with no
   trusted cache, never an `ok`. `bandit`, `mypy`/`ty`, and local `actionlint` are deferred because the
   existing baseline is untriaged (118 bandit findings; no type checker configuration; actionlint is a
   GitHub-CI-only pinned binary).
7. **Platform-correct tests.** POSIX runs the full `--suite=core` through `.github/scripts/ci.py
   parallel --shards <TestWorkers>`. Windows runs the Windows CI slice from `.github/workflows/ci.yml`
   plus quality/workflow, harness, and local-CI contract tests. The full cross-OS matrix and the full
   browser suite stay in GitHub CI; local CI must not pretend a partial slice is the full corpus.
8. **Isolation and threat model.** Every test, coverage, browser, and launch process receives a fresh
   temporary `FREEHAND_HOME` under `.ci_cache/temp/`; nothing touches the operator's `~/.freehand`.
   `-Clean` deletes only CI-owned paths under `.ci_cache/` and preserves `.enforcer/Enforcer_stats.log`.
   In scope: cache integrity, secret-free logs, atomic reports, ownership of spawned process trees,
   network-audit honesty, and safe cleanup. Explicitly out of model: a same-OS-user attacker planting
   symlinks/hardlinks or racing local files, a malicious repository owner, and multi-tenant remote CI.
9. **Documentation boundary.** `AGENTS.md` and `TODO.md` are not edited by this task because `AGENTS.md`
   is part of the model-visible first-message context. The recommended final-verification command is
   documented here and offered to the architect as a manual follow-up.

## Stage Matrix (All Agent Enforcer 2 Stages)

Every runtime stage emits one of `ok | warn | fail | cached | skip`; `not_applicable` is a matrix
decision represented in `report.json` as `skip` with an explicit reason. All AE2 stages appear in every
report so an aborted run still shows which planned checks were not reached.

| # | Stage | Decision | Full | `-Fast` |
|---|-------|----------|------|---------|
| 0 | `self-check` | Implement | Run | Run |
| 1 | `fmt` | Scoped | Run | Run |
| 2 | `lint` | Implement | Run | Run |
| 3 | `line-limits` | Ratchet | Run | Run |
| 4 | `compile` | Implement | Run | Run |
| 5 | `runtime-python39` | Implement | Run | Run |
| 6 | `desktop` | Implement | Run | Run |
| 7 | `test` | Implement | Run | Run |
| 8 | `coverage` | Implement | Run | Skip |
| 9 | `browser` | Implement | Run | Skip |
| 10 | `security` | Implement | Run | Skip |
| 11 | `build` | Implement | Run | Skip |
| 12 | `launch` | Implement | Unless `-SkipLaunch` | Unless `-SkipLaunch` |
| 13 | `archive` | Skip | Skip | Skip |
| 14 | `e2e` | Skip | Skip | Skip |
| 15 | `workspace-policy` | Skip | Skip | Skip |
| 16 | `target-size` | Skip | Skip | Skip |

### Stage contracts

- `self-check` checks the PowerShell AST, PSScriptAnalyzer errors and warnings, Python CI scripts
  (`py_compile` and `pyflakes`), the locked environment, JSON configuration and required tools.
  Before any cache lookup, `uv sync --check --locked --offline --extra dev --group ci` checks
  the installed packages without changing them.
- `fmt` runs `ruff format --check` on Python files in `tools/ci/` and on `tests/test_local_ci.py`.
  The scope protects the upstream formatting described in Binding Decision 4.
- `lint` runs `uv run --no-sync pyflakes src tests .github/scripts tools/ci` and requires silent success.
- `line-limits` reads `.py`, `.js` and `.ps1` files from `git ls-files --cached --others --exclude-standard`.
  It excludes submodules listed in `.gitmodules`. Each 120-character exception uses the path, SHA-256 of
  the line and its multiplicity. Moving a line within a file or deleting it is allowed. New violations fail.
- `compile` runs `python -m compileall -q` with `PYTHONPYCACHEPREFIX` under `.ci_cache/pycache` and
  `node --check` on each JavaScript file in the working-tree inventory.
- `runtime-python39` uses the isolated Python 3.9 command in `AGENTS.md` to import all 12 modules
  plus `winprocess` on Windows.
- `desktop` uses stamps for `desktop/package-lock.json` and the installed tree: the cache stamp,
  `desktop/node_modules/.ci-install.sha256`, and `.ci_cache/desktop_tree.sha256` over the hidden
  npm install lock. Missing, stale, or partially pruned dependencies trigger `npm ci` with
  `npm_config_include=dev` before `npm run test:build-deps` and `npm run test:updates`.
  The live Desktop stays open.
- `test` runs the platform suite from Binding Decision 7 through
  `.github/scripts/ci.py parallel --shards <TestWorkers>`, including the harness and local CI contracts.
- `coverage` uses the same suite with `coverage run --parallel-mode` per shard, followed by
  `coverage combine`, `coverage json` and `coverage report`. Thresholds apply to `src/freehand`.
- `browser` requires real Chrome unless explicitly skipped. POSIX runs the sharded
  `--suite=browser --require-browser` suite. Windows runs the real terminal scenario from Windows CI.
- `security` runs `npm_audit.py` and `pip-audit` on the applicable locked runtime, dev and CI pins.
  The npm audit environment strips inherited `NPM_CONFIG_*`/`NODE_ENV` and forces online mode with
  development dependencies, so an offline or production-mode empty report cannot become trusted.
  Trust expires when either the UTC date or the local date used by npm exceptions changes.
  Network errors and incomplete results fail the stage.
- `build` runs `uv build --out-dir .ci_cache/dist` and checks for a fresh wheel and source distribution.
  Desktop packaging and updates stay separate.
- `launch` runs `freehand --version` and `freehand --help` with a temporary `FREEHAND_HOME`. It makes
  no model, daemon, Desktop or network calls.
- `archive` is reserved for the GitHub desktop and PyPI release workflows.
- `e2e` is skipped because `browser` covers real browser scenarios and local tests use offline providers.
- `workspace-policy` is skipped for this single project. The test stage covers workflows, releases,
  versions and branding in `test_ci.py`, `test_release_workflows.py` and `test_brand_assets.py`.
- `target-size` is skipped because no artifact budget is defined. The build stage records artifact sizes.

## Tool Matrix

| Tool | Version source | Stage(s) | Purpose |
|------|----------------|----------|---------|
| PowerShell | 7.6.11 local; scripts require >= 7.0 | all | Entry point and orchestrator. |
| PSScriptAnalyzer | Highest installed (1.24.0/1.25.0) | `self-check` | `PSScriptAnalyzerSettings.psd1` |
| `uv` | 0.13.5 local | all | Locked Python environment; Python 3.9 isolation. |
| Python | 3.11+ for CI, 3.9 for runtime imports | all | Stage runner and isolated runtime checks |
| `pyflakes` | `dev` extra (4.0.3) | `lint`, `self-check` | Unused names, imports and syntax. Must stay silent. |
| `ruff` | `ci` dependency group / `uv.lock` | `fmt` | Format check for CI-owned Python only. |
| `coverage` | `ci` dependency group / `uv.lock` | `coverage` | Per-shard line counts, combined data and JSON report. |
| `pip-audit` | `ci` dependency group / `uv.lock` | `security` | Locked Python dependency vulnerability audit. |
| Node.js / npm | 26.8.1 / 11.5.2 | `compile`, `desktop`, `security` | JS syntax, desktop tests and npm audit |
| Chrome/Chromium | system install or `FREEHAND_CHROME` | `browser` | Real-browser smoke/full browser suite. |

Exact resolved versions of the `ci` group are recorded in `uv.lock` and echoed in `report.json`
metrics. External tools (`pwsh`, PSScriptAnalyzer, Node/npm, Chrome) are prerequisites; CI validates
they are available and fails with an actionable message when a required tool is missing.

## Thresholds & Exit Rules

| Stage | `ok` | `warn` | `fail` |
|-------|------|--------|--------|
| `self-check` | All prerequisites and checks pass | — | Missing tools, invalid inputs or diagnostics |
| `fmt` | `ruff format --check` clean on CI-owned Python | — | Any CI-owned file would be reformatted |
| `lint` | `pyflakes` prints nothing, exit 0 | — | Any output or error |
| `line-limits` | Within existing budgets | — | New fingerprints or extra occurrences |
| `compile` | All Python and JS files compile | — | Missing runtime, syntax or compiler errors |
| `runtime-python39` | Exact import command exits 0 | — | Non-zero, missing Python 3.9, or import failure |
| `desktop` | Current lock stamp and both test scripts pass | — | Missing tools, bootstrap or test errors |
| `test` | Selected suite exits 0 | — | Any test failure/timeout |
| `coverage` | At least 75% | Below 75% and above or at any enabled floor | Test/collection error or below floor |
| `browser` | Required Chrome tests pass | — | Missing browser, skipped required test or failure |
| `security` | Both audits pass | — | Unaccepted advisory, expired exception, network/tool error or missing data |
| `build` | `uv build` exits 0 and artifacts exist | — | Build failure or missing artifact |
| `launch` | Both commands report results in isolation | — | Non-zero, empty output or live home use |
| `archive`/`e2e`/`workspace-policy`/`target-size` | — | — | Always `skip` with the documented reason |

Overall: any `fail` stops the remaining stages and exits `1`; no `fail` and at least one `warn` exits
`0` with overall `warn`; all `ok`/`cached`/`skip` exits `0` with overall `ok`. Invalid flags or invalid
integer values exit `2` before any stage runs.

## CLI Flags

```powershell
.\ci.ps1                                                # Full profile
.\ci.ps1 -SkipLaunch                                    # Full local Quality Gate
.\ci.ps1 -Fast -SkipLaunch                              # Fast agent feedback loop
.\ci.ps1 -SkipLaunch -NoCache                           # Re-run ignoring cache hits, refresh ok cache
.\ci.ps1 -SkipLaunch -ForceAll                          # Same plus clear stage trust/hash files first
.\ci.ps1 -Clean -Fast -SkipLaunch                       # Clean CI-owned .ci_cache paths, then run
.\ci.ps1 -Help                                          # Usage, exit 0
```

| Flag | Default | Meaning |
|------|---------|---------|
| `-Fast` | `false` | Skips `coverage`, `browser`, `security`, and `build`. Core `test` corpus is unchanged. |
| `-SkipLaunch` | `false` | Skips the CLI smoke stage. |
| `-SkipBrowser` | `false` | Skips `browser` explicitly (for hosts without Chrome). |
| `-SkipCoverage` | `false` | Skips `coverage` explicitly. |
| `-SkipSecurity` | `false` | Skips `security` explicitly. |
| `-SkipBuild` | `false` | Skips `build`. |
| `-NoCache` | `false` | Ignores cache hits; successful `ok` stages still refresh cache stamps. |
| `-ForceAll` | `false` | Implies `-NoCache` and deletes existing stage `.sha256`/`.trusted` files before running. |
| `-Clean` | `false` | Clear only CI-owned files under `.ci_cache`. Preserve `.enforcer/`. |
| `-TestWorkers <N>` | `3` | Positive shard/worker count (1..16). |
| `-HeartbeatSec <N>` | `60` | Positive heartbeat interval in seconds. |
| `-StageTimeoutSec <N>` | `1800` | Hard limit per stage in seconds. Set to `0` to disable. |
| `-Help`, `-h`, `-?` | — | Print usage and exit 0. |

Unknown parameters and harness-only flags (`Action`, `DryRun`, `NoRestart`, `Force`) are rejected.
Every documented command includes the explicit `ci.ps1` entry point.

## Cache, Report, Logs, and Heartbeat

- **Cache:** `.ci_cache/<stage>.sha256` and `.ci_cache/<stage>.trusted`. Keys hash actual working-tree
  file contents (tracked + untracked non-ignored, respecting `.gitmodules`), relevant flags/profile,
  tool versions, platform, and both UTC and local dates for `security`. Windows test, browser and coverage keys also
  include Bash, the MSYS runtime, `FREEHAND_TEST_MSYS2` and `FREEHAND_TEST_WIN_BASH`.
  Before a real run the `.trusted` stamp is
  removed; only `ok` writes both hash and trust. `warn`/`fail`/timeout never become trusted. `-NoCache`
  skips reading hits but writes fresh `ok` trust; `-ForceAll` removes old stamps first and implies
  `-NoCache`.
- **Report:** `.ci_cache/report.json` follows AE2 schema v1 (`schema_version`, `started_at_utc`,
  `finished_at_utc`, `duration_ms`, `status`, `stages[]`, `issues[]`, `metrics`), plus additive fields
  `profile`, `ci` (`passed`, `flags`, git head/dirty), and stage details. Required fields and statuses
  are validated before publication. Writes are atomic (temp file + replace); failure to write the
  report is exit 1.
- **Enforcer logs:** `.enforcer/Enforcer_last_check.log` is overwritten with the latest report/run
  summary; `.enforcer/Enforcer_stats.log` is append-only (timestamp, profile, status, duration,
  issues, coverage, stage summary) and never auto-rotated. `.ci_cache/logs/<stage>_last.log` holds the
  complete stdout/stderr for the stage; console output is compact and points to the log.
- **Heartbeat/timeout:** Long-running stages emit
  `[heartbeat] <stage> alive t+HH:MM:SS last-out=<N>s pid=<pid> line='<snip>'`. On hard timeout the
  spawned process tree is terminated (`taskkill /T /F` on Windows; process-group/child termination on
  POSIX), the stage is `fail` with a timeout note, and the report is still written.

## Measured Baseline

- Baseline line-length debt is recorded in `.ci/line_limits_baseline.json` (path + line hash +
  multiplicity). The baseline is data, not an auto-updated allowlist; updating it is an explicit
  operator decision.
- The first successful Full run measured **26.3602845%** line coverage (7,078 of 26,851 lines) on the
  Windows headless, quality, harness and available CI contract slice. It recorded 251 passes and 6 skips
  before the independent local CI tests were added. Full POSIX coverage has not been measured.
  Keep `fail_percent: null` and `warn_percent: 75.0` (warn below 75%). Revisit the 60% floor after a
  representative measurement reaches that threshold.
- Windows nested collection excludes `test_fullscreen`, `test_terminal_startup_cleanup` and
  `test_terminal_theme` because they require `fcntl` or `termios`. Four Linux/macOS Chrome fixture
  cases require symlink privileges unavailable on this Windows host. See the test and coverage stage
  details for the targets and exclusions.
- The Windows browser smoke passed with Chrome for Testing 153.0.8010.12 via `FREEHAND_CHROME`.
  System Chrome failed twice to create `DevToolsActivePort`. The browser check remains required.
- `test_windows_integrated_terminal_input_resize_interrupt_and_close` intermittently lost the first
  character of `printf` after a resize. It passed on reruns without source changes, including a Full
  run with `-TestWorkers 1`. The test remains enabled.

## Commands and Verification

Use a separate CI environment to keep an existing Python 3.10 development environment intact.
When `UV_PROJECT_ENVIRONMENT` is unset, `ci.ps1` automatically selects
`.ci_cache/venv313` if that prepared environment exists; an explicit
`UV_PROJECT_ENVIRONMENT` always wins. Missing environment, including an explicit path without an
interpreter, fails with exit 1 before any stage or cache mutation and prints the setup commands below.
`-Clean` preserves the CI environment.

```powershell
$env:UV_PROJECT_ENVIRONMENT = Join-Path $PWD '.ci_cache/venv313'
uv sync --locked --extra dev --group ci --python 3.13
.\ci.ps1 -Fast -SkipLaunch
.\ci.ps1 -SkipLaunch
uv run --no-sync pyflakes src tests .github/scripts tools/ci
uv run --no-sync pytest -q tests/test_harness_scripts.py tests/test_local_ci.py tests/test_providers.py
uv run --no-sync pytest -q tests/test_dsml.py
```

`AGENTS.md` is intentionally not edited here. Recommended manual addition after architect approval:
`.\ci.ps1 -Fast -SkipLaunch` as the final verification command.

## Implementation Checklist

- [x] `CI_TODO.md` stage matrix, thresholds, CLI, cache/report/log rules, and threat-model boundary.
- [x] `ci.ps1` thin wrapper with flag validation/help/exit-code propagation.
- [x] `tools/ci/build.ps1` orchestrator (planner, cache, heartbeat/timeout, report, Enforcer logs).
- [x] `tools/ci/build.py` stage executor (Python/Node/coverage/security/line-limits).
- [x] `tools/ci/self_check.ps1`, `PSScriptAnalyzerSettings.psd1`, `.vscode/settings.json`.
- [x] `pyproject.toml` `ci` dependency group + `uv.lock`; `.ci/config.json` + line baseline.
- [x] `.gitignore` excludes `.ci_cache/` and `.enforcer/`.
- [x] Local CI contract tests authored by the independent Test Engineer.
- [x] Fast and Full runs verified on the working tree with isolated `FREEHAND_HOME`.
