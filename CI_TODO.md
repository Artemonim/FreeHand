# CI_TODO — FreeHand Local CI Overhaul (Standard Zone)

Routing: every item and section in this document belongs to the **Standard** routing zone. Isolation-guard
and advisory-exception work is tracked separately in another file and is never part of Standard tasks.

This document supersedes the initial local-CI bootstrap specification for all changed contracts. The bootstrap
delivery (2026-12-18, commits `b98cd7d`, `289884b`, hardened later in `3337d11` and `70dd79c`) established the
three-layer entry point (`ci.ps1` -> `tools/ci/build.ps1` -> `tools/ci/build.py`), headless `WindowGuard`,
120-character line ratchet, scoped `fmt`, isolated `FREEHAND_HOME`, and AE2 report/Enforcer conventions.

## Architect Oracle (Verbatim)

1. «Надо бы разобраться с [CI -fast / CI] в данном проекте. Референс: "G:\GitHub\NotArtemonim\CI_TODO.md"»
2. «Работай как /techlead - берём всё. Мультипоточность и параллельность подбирайте экспериментально по правилу
   "следующий шаг должен давать не менее +5% скорости". Сделать это как значение по умолчанию, а также опциональный
   non-git конфиг, в котором можно будет указать количество воркеров для конкретного ПК.»
3. «берём всё» подтверждает четыре этапа: (1) полный Windows-совместимый `core` и честные профили/штампы;
   (2) `pytest-xdist`, планирование по длительностям, ускорение тестов раннера и калибровка параллелизма;
   (3) селективный `test_impact` для `-Fast` с аудитом промахов; (4) `linux-posix` в Docker, изоляция записей
   (отдельный контур), очередь CI (`ci_queue`) и `-UltraFast`.
4. «Дополнение: тебе разрешено обновлять зависимости самостоятельно или предлагать на согласование их замену,
   или предлагать на согласование новые зависимости для улучшения и оптимизации нашей CI.»
   - Bound interpretation: updating EXISTING dependencies = autonomous (with lock update and CI verification;
     Pillow always follows C6 rule). REPLACING existing dependencies or adding NEW dependencies = propose to
     the Architect for approval before adding. `pytest-xdist` is already approved by item 2 («берём всё» on a
     plan explicitly naming `pytest-xdist`) and item 3 (MC2).
5. «Дополнение:
   - Если pytest-тесты в целом должен быть быстрее чем linux-тесты, то всё, что можно делать в рамках pytest
   должно проверяться в рамках pytest, а не в linux стадии.
   - Между pytest и linux стадией не должно быть дублирующихся тестов.»
   - **Binding authority override:** item 5 is a direct Architect requirement and has higher authority than
     the panel's earlier suggestion to run full Linux `--suite=core` in `linux-posix`. `linux-posix` MUST run
     ONLY tests carrying the `posix_only` marker (`--suite=core -m posix_only`), never Windows-runnable tests.

6. **MC2 delivery override (2026-12-25, Variant 3):**
   - «НЕ запускай сейчас `+5%`-калибровку воркеров и `duration_ordering`».
   - «Разрешаю временно оставить проверенные текущие дефолты (`$CalibratedDefaultWorkers = 8`,
     `DURATION_ORDERING_ENABLED = False`, `$WorkerBudgetGiB = 1.5`) как рабочий промежуточный дефолт.»
   - **MC2b is deferred until FreeHand joins the shared CIQD queue.** Other jobs on this PC can skew timings.
     The per-checkout mutex in MC3 is not that prerequisite. Passing CI verifies functionality, not a speedup.

7. **Scope of the speed threshold (2026-12-28):**
   «Это ограничение относится только к изменению многопоточности, к выбору воркеров. Все остальные изменения
   которые делают CI лучше, тем более без негативных эффектов - это хорошие изменения.»

## Advisor Panel Consensus (Binding Technical Authority)

Panel run 2026-12-23, Standard zone. Valid votes (`status == ok`, `STATUS: complete` in full artifacts):
- `Advisor` (Gemini): `PROCEED` (3 valid routes with non-OpenAI support; `Advisor (Kimi)` timed out at 900 s and
  did not vote).
- `Advisor (Astra)`: `TARGETED_FIX`.
- `Advisor (DeepSeek)`: `TARGETED_FIX`.

Binding consensus (`TARGETED_FIX`, 2/3 majority, non-OpenAI supported; unanimous points marked unanimous):
- `Full` runs core tests **once**: on `coverage` (measured via `tools/ci/coverage_plugin.py` in controller and xdist
  workers), returning both `metrics.coverage` and `metrics.test_counts`; `test` gets `skip` (`Measured in coverage
  stage`) unless `-SkipCoverage` is passed, in which case `test` runs full unmeasured and `coverage` is `skip`.
  (unanimous — Variant B′; keeps `AGENTS.md` true without editing it)
- `-Fast` skips `coverage`, `browser`, `security`, `build` (and `linux-posix` unless `-Linux` is passed), runs
  `desktop` and `test`; `launch` is skipped only by `-SkipLaunch` (preserving `-Fast` without `-SkipLaunch`
  running `launch`). (unanimous)
- `linux-posix` is active by default in `Full` and opt-in via `-Linux` in `-Fast`/`-UltraFast`. Per Architect's
  higher-priority item 5 above (overriding panel's earlier full-Linux-core detail), it runs **only `posix_only`
  tests** (`--suite=core -m posix_only`), never duplicating host `pytest`. When active, missing/unavailable
  Docker or non-Linux container engine is `fail` (like `browser` without Chrome), remedied by `-SkipLinux`.
- `-UltraFast` default runs `self-check`, `fmt`, `lint`, `line-limits`, `compile`, `runtime-stdlib` (2/3 vote:
  no `test` by default). Positive opt-in flags use `-Run*` names to avoid PowerShell prefix collision with
  `-TestWorkers` (`-Test` would prefix-bind to `-TestWorkers`).
- Queue is a per-checkout named mutex, never a machine-global mutex (unanimous Q1).
- No general parallel stage DAG in `build.ps1` (unanimous rejection). Only `test`/`coverage` and `linux-posix`
  overlap (`parallel_linux`) is experimentally eligible, enabled by default only if it meets `>= +5%`.
- General non-goals (unanimous): never modify `AGENTS.md`, `.github/workflows/ci.yml`, `.github/scripts/ci.py`
  (`parallel`, `scope`, `result`, `chrome`, `CHECKS`), `pyproject`/`ci` coverage thresholds (`warn_percent: 75.0`,
  `fail_percent: null`), or `line_limit` (`120`) in this work.

## Protected Files and Contracts

- Never edit: `AGENTS.md`, `.github/workflows/**`, `.github/scripts/ci.py` behavior/`CHECKS`, `.ci/config.json`
  coverage thresholds, `.ci/line_limits_baseline.json` (unless adding legitimate new lines is impossible —
  new code must simply obey 120 chars), `run.ps1`/`build.ps1` harness scripts (root operator harness stays
  byte-for-byte unchanged).
- Team Work test authorship:
  - SWE implements production/CI code, maintains existing tests under Protected Expectations, updates
    `_make_fixture` copy lists and `ci_shims` boundary shims to reflect new external boundary files/tools.
  - SWE never writes new behavioral or red tests. Fresh cross-vendor `Test Engineer` writes new behavioral
    tests (strictly 0 edits to production/CI implementation files).
  - Every pre-existing assertion edit is recorded in the `Edited Pre-Existing Assertions` section below.
- `tools/ci/build.py` external command contract with `UV_SHIM` (`tests/test_local_ci.py:142-438`):
  - `uv run --no-sync python` may only be used for: `-u tools/ci/build.py ...`, `.github/scripts/ci.py ...`,
    `.github/scripts/npm_audit.py` (relative to `desktop/`), `-c ...`, `-m py_compile`, `-m compileall`.
  - Never invoke a new helper `.py` script via `uv run --no-sync python path/to/script.py` — put code in
    `build.py` or modules imported by `build.py` (or `build.py` sub-modes such as `--plan-tests` only when called
    inside `build.py` or from `build.ps1` through `build.py`).
  - `test`/`coverage`/`browser` pytest invocations use `uv run --no-sync pytest ... --junitxml=<one file>` (for
    `coverage` stage `coverage_plugin` via `PYTEST_PLUGINS` traces controller and workers, and `build.py` then runs
    `uv run --no-sync coverage combine`, `coverage json -o ...`, `coverage report` with one shared `COVERAGE_FILE`).
    Do not use `pytest --cov` or `python -m pytest` through `uv` (`UV_SHIM` rejects `python -m pytest`, and coverage
    JSON comes from `coverage json`). Keep `UV_SHIM` `coverage combine/json/report` subcommands unchanged.
  - New Python modules under `tools/ci/*.py` that `build.py` imports must also be added to `_make_fixture`'s
    copied file list in `tests/test_local_ci.py` (SWE maintains fixture copy lists).
  - Fixture repos created by `_make_fixture` run `git init` with **no commits** (no `HEAD`) and an **empty**
    `tests/` directory, and do not copy `.gitignore`. Planner and config reader must handle all three safely.

## Stage Matrix and Profiles

Stages (order fixed in `report.stages`; `STAGES` in `test_local_ci.py` updated once to match):

1. `self-check` (Full, Fast, UltraFast default)
2. `fmt` (Full, Fast, UltraFast default)
3. `lint` (Full, Fast, UltraFast default)
4. `line-limits` (Full, Fast, UltraFast default)
5. `compile` (Full, Fast, UltraFast default)
6. `runtime-stdlib` (Full, Fast, UltraFast default)
7. `desktop` (Full, Fast; UltraFast via `-RunDesktop`)
8. `test` (Fast default; Full only when `-SkipCoverage` or coverage otherwise skipped and not covered by measured
   run; UltraFast via `-RunTest`; UltraFast `-RunCoverage` runs measured `coverage` and skips `test`)
9. `coverage` (Full default; Full `-SkipCoverage` -> `skip`; Fast -> `skip` (`Skipped by -Fast`); UltraFast via
   `-RunCoverage`)
10. `linux-posix` (Full default — Linux `posix_only` tests only (`--suite=core -m posix_only`); `-SkipLinux` ->
    `skip` and `ci.full_scope=false` (`-not $SkipLinux` added to `full_scope` formula in MC5); Fast -> `skip`
    (`Skipped by -Fast (pass -Linux to enable)`) unless `-Linux`; UltraFast -> `skip` unless `-Linux`)
11. `browser` (Full default; Fast `skip`; UltraFast via `-RunBrowser`; on Windows runs the real terminal Chrome
    smoke test as today; POSIX runs `--suite=browser --require-browser` as today)
12. `security` (Full default; Fast `skip`; UltraFast via `-RunSecurity`)
13. `build` (Full default; Fast `skip`; UltraFast via `-RunBuild`)
14. `launch` (Full default unless `-SkipLaunch`; Fast unless `-SkipLaunch`; UltraFast `skip` unless `-RunLaunch`,
    and `-RunLaunch` + `-SkipLaunch` is a flag conflict -> exit 2)
15. `archive` (`skip` — release workflows)
16. `e2e` (`skip` — `browser` covers browser scenarios; offline providers locally)
17. `workspace-policy` (`skip` — single project; covered by `test_ci.py`/`test_release_workflows.py`)
18. `target-size` (`skip` — no size budget)

Status rules and report fields:
- `profile` is `"Full"`, `"Fast"` or `"UltraFast"`.
- `status` (overall and stage status rules): any `fail` stops remaining stages (`not run: pipeline stopped after
  <stage> fail`) and overall `status="fail"`, exit code `1`. `warn` without `fail` gives overall `warn` (or `ok`
  from other stages preserved by current logic — current code sets `report.status="warn"` on any `warn` and
  `fail` dominates), exit code `0`. Only `ok` stages get `.trusted` stamps; `warn`/`fail`/`skip`/`cached` do not
  create new trust (and `cached` revalidates existing `ok` trust and signed `meta.json`).
- `ci.passed` = `(report.status != "fail")` for **all** profiles (`Fast` and `UltraFast` keep `passed=true` on
  green runs; exit code 0).
- `ci.full_scope` (bool): `true` **only** when `profile == "Full"`, `status != "fail"`, and none of `-SkipCoverage`,
  `-SkipBrowser`, `-SkipLinux`, `-SkipSecurity`, `-SkipBuild` were set (`-SkipLaunch` is allowed because `AGENTS.md`
  explicitly documents `.\ci.ps1 -SkipLaunch` as full local verification). Otherwise `false`.
- `-Fast` default selective behavior:
  - `test` in `-Fast` is selective by default once the selector megacluster lands. Before selector lands (MC1),
    it runs full Windows `core` (`--suite=core`), `cache_scope="full"`.
  - `-SelectiveTests` (explicit true) is allowed only in `-Fast` (and `-UltraFast -RunTest` if supported;
    default decision: allow `-SelectiveTests` only in `-Fast` — in `Full` or `-UltraFast` explicit
    `-SelectiveTests` (true) is an exit-2 error: `Full` must always run full; `-SelectiveTests:$false` is accepted
    in `-Fast` and is a no-op in `Full`/`-UltraFast` where runs are already full — simpler and friendlier: accept
    `-SelectiveTests:$false` everywhere, require explicit `-SelectiveTests` (true) to be Fast-only).
  - `-SelectiveTests:$false`, `-NoCache`, `-ForceAll`, `-Clean` force full `test` execution (selection disabled).
  - Even when selective pytest is skipped (`no affected test files`), stage `test` status is `ok`, `note` names
    `no affected tests`, `details.cache_scope = "partial"`, `metrics.test_selection.pytest_skipped = true`.
  - Changing `notes.txt` (unknown root `.txt` file, not an allowlisted Markdown doc) is an unknown input ->
    full `test` run (`status="ok"`, `cache_scope="full"`), preserving `test_fast_run` assertion unchanged.

## CLI Flags (`ci.ps1` and `tools/ci/build.ps1`)

Keep manual token parser in `ci.ps1` (never implicit `[CmdletBinding()]` binding on `ci.ps1` `$args`):

- Boolean switches (no value): `-Fast`, `-UltraFast`, `-SkipLaunch`, `-SkipBrowser`, `-SkipCoverage`,
  `-SkipSecurity`, `-SkipBuild`, `-SkipLinux`, `-Linux`, `-NoCache`, `-ForceAll`, `-Clean`, `-NoQueue`,
  `-RunTest`, `-RunCoverage`, `-RunDesktop`, `-RunBrowser`, `-RunSecurity`, `-RunBuild`, `-RunLaunch`.
- Boolean option with optional explicit value: `-SelectiveTests` supports:
  - `-SelectiveTests` alone -> `$true`;
  - single token `-SelectiveTests:true` / `-SelectiveTests:false` (case-insensitive, optional literal `$`,
    e.g. `-SelectiveTests:$false` from bash) -> bool;
  - token `-SelectiveTests:` followed by typed `[bool]` or case-insensitive string `"true"`/`"false"` -> bool;
  - token `-SelectiveTests` followed immediately by a **typed `[bool]`** (PowerShell passes `$false` as Boolean
    when calling `& ci.ps1 -SelectiveTests:$false` or `pwsh -File ci.ps1 -SelectiveTests:$false`) -> bool.
  - Never convert arbitrary strings via `[bool]"false"` (which is `$true`). Unknown string after colon ->
    exit 2. A positional string `"false"` after `-SelectiveTests` (not typed bool from `:` syntax? Note Astra's
    measurement: `& script.ps1 -SelectiveTests:$false` yields `'-SelectiveTests:'` then `[bool]$false`;
    `pwsh -File ci.ps1 -SelectiveTests:$false` yields `'-SelectiveTests'` then `[bool]$false`. So typed `[bool]`
    after `-SelectiveTests` is safe to accept; plain string `'False'` positional remains exit 2).
- Numeric options: `-TestWorkers N` (`0..64`; omitted checks local config first, explicit `0` bypasses it
  and uses the resource-capped default; explicit `1..64` forces the exact count), `-HeartbeatSec N`
  (`>=1`, default `60`), `-StageTimeoutSec N` (`>=0`, default `1800`, `0` disables).
- Conflicts and invalid inputs return **exit 2 before reading `.ci.local.json`, before checking venv
  interpreter, before creating `.ci_cache`/`.enforcer`, and before any `uv` invocation**:
  - unknown, positional, duplicate (after case-insensitive normalization and colon-form normalization) args;
  - `-Fast` + `-UltraFast`;
  - `-Linux` + `-SkipLinux`;
  - any `-Run*` flag without `-UltraFast`;
  - `-RunLaunch` + `-SkipLaunch`;
  - explicit `-SelectiveTests` (true) outside `-Fast`;
  - `-TestWorkers` outside `0..64`, missing value, non-digits (except `-StageTimeoutSec` allows `0`, negative
    strings like `-1` rejected by regex `\A[0-9]+\z`).
- `-Help`, `-h`, `-?` exit `0` without reading `.ci.local.json` or touching `.ci_cache`/`.enforcer`, and print
  all flags and setup instructions.

## Non-Git Per-PC Config (`.ci.local.json`)

- Path: `<checkout>/.ci.local.json`. Added to root `.gitignore` as exact line `/.ci.local.json` AND explicitly
  excluded by exact relative path in `tools/ci/inputs.py::files()` (so even fixture repos without `.gitignore`
  never include it in `inventory.files`, cache hashes or dirty status).
- JSON schema (`schema_version` required = `1`, all other keys optional, unknown keys forbidden):
  ```json
  {
    "schema_version": 1,
    "test_workers": 16,
    "linux_test_workers": 12,
    "linux_cpus": 12,
    "parallel_linux": false
  }
  ```
  - `test_workers`, `linux_test_workers`: integers (strict int, not bool) `1..64`.
  - `linux_cpus`: integer `1..64`.
  - `parallel_linux`: boolean (`true`/`false`).
- Validation:
  - Absent file -> defaults apply.
  - Present and unreadable, invalid JSON, wrong `schema_version`, unknown key, wrong type, out-of-range value ->
    clear stderr message and **exit 2** before `.ci_cache`/`.enforcer` creation and before mutex wait (implement
    validation in a small shared PowerShell function invoked in `ci.ps1` and at the start of `build.ps1` so
    direct `build.ps1` calls are equally protected).
  - `-Help` bypasses reading `.ci.local.json`.
- Precedence (per knob): explicit CLI (`-TestWorkers N` with `N >= 1` forces; `-TestWorkers 0` forces auto
  ignoring `.ci.local.json` `test_workers`) > `.ci.local.json` > built-in default (provisional until MC2b).
  Same rule for `linux_test_workers` (explicit override only via `.ci.local.json` or calibrated default;
  no separate CLI flag needed for Linux workers, `-Linux`/`parallel_linux` come from config/default unless
  calibrated default is enabled). `parallel_linux` from config overrides calibrated default.
- Cache keys:
  - Effective resolved `test` worker count (`selected`) and `cache_scope` mode/selection mode/policy version are
    included in `Get-StageKey` `$identity` for `test`. Effective `linux_workers`/`linux_cpus`/`parallel_linux` are
    included in `linux-posix` key (and `linux-posix` identity for overlap eligibility). Thus `.ci.local.json`
    edits never dirty other stages (`lint`, `fmt`, `self-check`), and only invalidate test stages whose resolved
    parallelism actually changed.

## Cache Stamps and Integrity

Physical stamp prefixes under `.ci_cache/` (each with `.sha256`, `.meta.json`, `.trusted` where `.trusted` =
`SHA256(key + serialized_meta_json)`):
- `test-fast.*` — only `-Fast` `test` (holds `details.cache_scope` = `"partial"` or `"full"`).
- `test.*` — only `Full` `test` (when `Full` runs unmeasured tests; always `cache_scope = "full"`).
- `test-ultrafast.*` — only `-UltraFast` `test` (never read or overwritten by Fast/Full).
- `coverage.*` — only `Full` `coverage` (`cache_scope = "full"`, `details.counts` and `metrics.test_counts` plus
  `metrics.coverage`); `coverage` output JSON stays at `.ci_cache/coverage/coverage.json`.
- `coverage-ultrafast.*` — `-UltraFast -RunCoverage` (`coverage` stage); UltraFast writes its coverage artifacts
  under `.ci_cache/coverage-ultrafast/` so it never overwrites `.ci_cache/coverage/coverage.json` used by Full.
- `linux-posix.*` — `linux-posix` stage (bound to Linux plan identity, Linux workers/cpus, export digest,
  toolchain image tag; `cache_scope = "full"` in first delivery).
- Other stages (`self-check`, `fmt`, etc.) use `<stage>.*` as today (keys include `profile` already).

Rules:
- `Read-CachedStage` takes the profile-specific cache prefix and `requireFullScope: bool`:
  - `-Fast` selective accepts `details.cache_scope` of `"partial"` or `"full"`.
  - `-Fast` with `-SelectiveTests:$false` (or `-NoCache`/`-ForceAll`, which bypass cache anyway) requires
    `"full"`. `Full` (`test` prefix) always requires `"full"`.
  - `coverage` stamp additionally requires `Test-StageOutput` to verify `.ci_cache/coverage/coverage.json`
    exists and matches `metrics.coverage.lines_percent` (existing check, keep it).
  - When `test` is `skip` in `Full` because `coverage` measures tests, `test` is `skip` (never reads `test` or
    `test-fast` cache and never writes `test.trusted`).
  - Ordinary `skip` never deletes other modes' stamps. `-Clean` and `-ForceAll` delete stamps for **all**
    known prefixes (`test`, `test-fast`, `test-ultrafast`, `coverage`, `coverage-ultrafast`, `linux-posix`, and
    all other stage prefixes). `-Clean` also deletes selection baseline/audit/history files
    (`.ci_cache/test_selection_*.json*`, `.ci_cache/test_impact/`) so `-Clean` resets selection to full, while
    preserving `.ci_cache/venv313`, `.ci_cache/test_durations.json` and duration samples (duration history is not
    trust state). `-Clean` still never deletes unrelated files or `.enforcer/Enforcer_stats.log`, and after a
    run `.ci_cache/temp` must be empty/absent.
- `Assert-StageResult` compatibility:
  - Keep `metrics.coverage` strict shape `{status, lines_percent}` (exact two keys; `metric.status == result.status`
    when present). Therefore when a measured run fails because of test failures (`test_counts.failed > 0`), omit
    `metrics.coverage` from the failed stage result (still write combined `coverage.json` for debugging and
    include `details.coverage_percent` + `details.counts`); when tests pass but coverage is below `warn`/`fail`
    threshold, set `metrics.coverage = {status: <warn|fail|ok>, lines_percent}` matching stage status.
  - Always include `metrics.test_counts` (`{total, passed, failed, skipped}` longs) for `test` and `coverage`
    runs that produced JUnit (including failed runs so diagnostics show real counts; if JUnit missing/unreadable
    or process failed before producing valid JUnit, return `status="fail"` with note explaining missing/invalid
    JUnit). `test` stage on `pytest_skipped=true` has `details.cache_scope="partial"` and `details.selection`
    explaining skip (no fabricated `test_counts` needed on skipped pytest; `test_fast_run` only checks
    `test_counts` on its first run where pytest runs).

## pytest-xdist, Duration History, and Coverage (MC2)

- Dependency: add `pytest-xdist` to `[dependency-groups] ci` in `pyproject.toml` (version range `>=3.8,<4` or
  compatible current) and update `uv.lock` via `uv lock`. Keep project `dependencies` and `dev` extra unchanged.
  Add `pytest-xdist` version to `inputs.py::tools()` (so tool upgrade invalidates stage keys) and to
  `_missing_ci_prereqs()` in `tests/test_local_ci.py` (with fixture venv updated by `uv sync`). Note: fixture
  runs check `_missing_ci_prereqs()` from the **outer** interpreter (`test_local_ci.py` runs inside CI venv where
  xdist will be installed); `inputs.py::tools()` runs inside `.ci_cache/venv313` of the worktree (synced) and in
  `test_local_ci` fixture runs `--inventory` runs `uv` fake which executes real `build.py --inventory` with
  `sys.executable` of the outer test interpreter — so `pytest-xdist` must be installed in the outer test venv
  too (it will be, since tests run from `.ci_cache/venv313`).
- Local `test` and `coverage` on Windows run **all Windows-compatible `--suite=core`** (no `WINDOWS_TESTS`
  10-file restriction). On POSIX local CI (non-Windows host running `ci.ps1` directly) keep `--suite=core` for
  `test`/`coverage` and `--suite=browser` for `browser`.
  - Replace top-level `import fcntl` in `tests/test_terminal_startup_cleanup.py` with import inside the test
    (plus `posix_only` marker) so module collection succeeds on Windows and `tests/test_ci.py` nested
    `pytest --collect-only` works without relying on inherited `PYTEST_ADDOPTS`.
  - Remove `PYTEST_ADDOPTS` reliance on `--ignore=tests/test_terminal_startup_cleanup.py`; keep clearing
    inherited `PYTEST_ADDOPTS` (`env.pop("PYTEST_ADDOPTS", None)`), never put `--junitxml`, `--shard` or `-n`
    into `PYTEST_ADDOPTS` (would leak into nested pytest runs in tests).
  - `conftest.py` `--suite=core` and `--shard` remain unchanged (GitHub CI and `test_ci.py` rely on them; do not
    pass `--shard` locally when using xdist).
- xdist invocation: `pytest -n <N> --dist worksteal ... -q --suite=core --junitxml=<scratch>/junit.xml
  -o faulthandler_timeout=120 --durations=20` (plus duration-ordering plugin via `-p` once implemented and
  verified). Keep `--require-browser` and Chrome resolution for `browser` (shards=1 for Windows browser smoke or
  `-n 0`/`-n 1` — keep browser smoke 1 worker without `-n` or with `-n 1`, matching current behavior).
  `test_counts` parses JUnit XML files found for the run (`junit.xml` or `shard-*.xml` fallback), requiring
  `total > skipped` and summing `tests`, `failures + errors`, `skipped`. On non-zero pytest exit code, do not
  throw before reading JUnit and combining coverage; produce structured `fail` result with counts and log.
- Ordinary Windows `test` and `coverage` with multiple xdist workers pass `-o tmp_path_retention_policy=failed`
  to pytest for the CI-owned `--basetemp` only. Keep final synchronous cleanup on both success and failure.
  JUnit, coverage and logs live outside that tree. Do not propagate this override to calibration, browser,
  serial runs, other platforms, nested pytest or direct developer runs.
- Worker-side coverage measurement under xdist (mandatory verified contract — implemented and measured):
  - `coverage run --parallel-mode` alone only traces the xdist controller, and `COVERAGE_PROCESS_START` leaks into
    non-pytest child Python processes (tracing fixture copies of `src/freehand` and failing export — observed).
    Use `tools/ci/coverage_plugin.py` loaded via `PYTEST_PLUGINS` (with `tools/ci` on child `PYTHONPATH`): in
    `pytest_configure` it starts `coverage.Coverage(data_file=$FREEHAND_CI_COV_DATA, data_suffix=True,
    source=[$FREEHAND_CI_COV_SOURCE])` where `FREEHAND_CI_COV_SOURCE` is the **absolute** `<checkout>/src/freehand`
    path. Workers strip `FREEHAND_CI_COV_*` and `coverage_plugin` from their `os.environ` so nested pytest runs do
    not trace fixture trees. Plugin saves on `pytest_sessionfinish` (workers, before xdist `workerfinished`) and
    `pytest_unconfigure` (idempotently). `build.py` runs `coverage combine <data_dir>`, `coverage json -o`, and
    `coverage report` with the same `COVERAGE_FILE`. Verify empirically that worker-only lines appear in combined
    `coverage.json`. Check the worker-only lines in the plugin regression and the managed Full report.
- Duration history and balanced ordering (`tools/ci/duration_plugin.py` or `tools/ci/` module loaded via
  `-p` with `PYTHONPATH` entry — probe loadability in a child pytest before passing `-p`, like NotArtemonim):
  - History files in `.ci_cache/`: `test_duration_samples.json` (`format` = `"freehand-test-duration-samples"`,
    `version: 1`, up to 5 most recent observations per nodeid) and `test_durations.json` (`format` =
    `"freehand-test-durations"`, `version: 1`, `durations: {nodeid: median_low_seconds}`). Corrupt/wrong-version
    file treated as absent; unreadable file not overwritten; never part of stage cache keys.
  - Plugin sums `setup + call + teardown` per nodeid on controller (and workers report via `workeroutput` or
    controller `pytest_runtest_logreport` — controller already receives all phase reports in xdist, so recording
    on controller only is simple and exact), tracks `setup` of first non-skipped test of each process
    (`worker_start_setup`), subtracts it from recorded observation, and writes JSON report to a file path given
    by CLI option/env outside checkout (or `.ci_cache/temp/...` cleaned by orchestrator; never leaves temp).
  - Balanced ordering for `worksteal` with >= 2 workers: controller reads `test_durations.json` once and passes
    its text (or snapshot path + digest) to workers via `pytest_configure_node` so all workers compute the same
    permutation. Workers permute in `pytest_collection_modifyitems` (`trylast`) using xdist `worksteal` initial
    chunk sizes `remaining // (workers - k)`: keep each chunk's item count unchanged, balance total estimated
    duration across chunks (LPT into chunks with capacity, keeping tests sharing higher-scoped fixtures grouped
    where practical without exploding chunk count), put heavier modules first within a chunk and keep
    collection order within a module. Any error, missing history, `<2` workers, or non-`worksteal` dist -> keep
    original collection order unchanged.
  - MC2 records history on successful managed core runs. Recording does not turn on ordering.
    Until MC2b the automatic worker limit is provisionally 8, bounded by CPU and available memory, with a
    provisional budget of 1.5 GiB per worker. Ordering stays off. Neither setting is a calibration result.

## Experimental Calibration Protocol (`>= +5%` Rule)

Windows experiments below are **MC2b, after CIQD integration**, not a gate for MC2. Use fresh measurements on
one frozen corpus. Historical counts, timings and interrupted attempts are not qualifying samples.

Apply the `>= +5%` rule only when tuning parallel execution (including worker selection). The accepted settings
become defaults. For other improvements, such as reducing fixture I/O or cleanup time at a fixed worker count,
weigh measured benefits against regressions and maintenance cost. There is no minimum speedup for those changes.

- Metric formula: `speedup = median(T_prev) / median(T_new) - 1 >= 0.05` (speed ratio, not `(T_prev - T_new)/T_prev`).
- Valid measurement conditions (all mandatory):
  - Identical source tree, lockfile, platform filters, frozen duration-history snapshot across compared points,
    `-NoCache` and selection disabled (`-SelectiveTests:$false`).
  - Identical **set of executed nodeids** and `passed`/`skipped` counts across compared points (extract sorted
    nodeid list from JUnit `testcase` elements — total counts alone are insufficient); `failed == 0`, `errors == 0`,
    no `cached` stages, no worker crashes/OOM/timeouts. Save failed runs in raw log as rejected evidence, never
    accept them.
  - Primary metric: stage wall time (`stage.duration_ms` for `test` or `coverage`) after queue acquisition
    (`queue_wait_ms` recorded separately); for overlap decisions compare whole-profile wall time
    (`report.duration_ms` minus queue wait) of identical profiles.
- Repetitions: 1 unrecorded warmup per new config; 3 measured runs per point, median (interleave `A,B,A,B,B,A` or
  alternate adjacent pairs when drift suspected); if measured speedup falls in `[0.03, 0.07]` (borderline) or
  spread `(max-min)/median > 0.10`, add 2 more runs and decide on median of 5.
  - Root measurement-protocol implementation detail (preserves the `>= +5%` formula and 3/5-run medians):
    all point comparisons (Step 2 fixed-N runner modes, every adjacent Step 3 worker step `N_prev -> N_next` with
    fresh contemporaneous runs of both sides, and Step 4 `ord=0` vs `ord=1` at `N*`) interleave adjacent rounds
    `A` then `B` (`A,B,A,B,A,B` -> 3 valid runs per point; extend by 2 more rounds `A,B` to median of 5 per point if
    speedup in `[0.03, 0.07]` or spread `(max-min)/median > 0.10`). 1 unrecorded valid warmup is run per new config
    (`next_n` before its step and `ord=1` at `N*` before Step 4; xdist N=8 warmup also records the real full-corpus
    duration history frozen and restored before every subsequent run).
    Executed-set identity key is `classname::name` from non-skipped JUnit `<testcase>` elements (`classname::name`
    verified 1:1 unique; every accepted run has `exec_count == exec_unique == counts.passed`, `failed == 0`,
    identical executed hash, identical `passed` count and identical unique skipped nodeid count vs the reference
    established at warmup). Raw `<testsuite skipped>` attribute sums across shards include per-shard copies of
    the `tests/test_stop_under_lock.py` collection-skip entry (`fcntl` skip at import before `--shard`); that raw
    sum is reported separately and never confused with `skipped_unique` (`54`).
  - Rejected evidence policy (implements `CI_TODO.md` "Save failed runs in raw log as rejected evidence, never
    accept them"): a run failing validity (`status != ok`, `failed != 0`, missing/invalid JUnit, or nodeid-set/
    count/hash mismatch vs reference) is **never accepted into any median**. Every rejected run's full `scratch`
    (JUnit XMLs + durations report) is preserved in `failures/`, its row stays in `results.jsonl`, and an entry
    with test keys, error messages, counts and `evidence_dir` is recorded in `summary.rejected_runs` and reported
    in the `CI_TODO.md` calibration tables (no silent hiding of flakes or product defects). Valid runs are accepted
    strictly in collection order — a slow but passing valid run is **never** discarded. To survive isolated rare
    (~single-digit %) flakes without discarding hours of valid measurements, a point may collect replacement
    attempts up to a budget of **at most 3 rejected runs per side of a point** (for warmups at most 3 rejected
    attempts to obtain 1 valid warmup). If a side still has fewer than `target_n` valid runs after exceeding that
    rejection budget (`rejected > 3` while `valid < target_n`), that is treated as a **systematic failure** at that
    configuration and calibration **aborts immediately** (`CalibrationAbort`, exit 3) with all evidence saved for
    root `Fix Now` triage (assertions and timeouts are never loosened).
  - Host-quiet & external-CI contamination guard (unbiased by test outcome): before starting each run timer,
    calibration waits for 20s continuous quiet (system CPU `< 22%` and `0` external CI/pytest processes outside
    the calibration process tree and run paths). During each run it samples external CI/pytest process presence
    every ~20s; any run with `> 0` such external-CI observations is marked `contaminated: true` in `results.jsonl`,
    archived under `contaminated/` (with its JUnit preserved) and re-measured in quiet **regardless of whether it
    passed or failed** (contamination flag never reads test status or wall time). With zero external-CI observations,
    a failed attempt stays rejected and only the replacement budget above applies.
  - **MC2b stop rules (2026-12-28):** three consecutive contaminated attempts on one side, including warmup,
    stop the comparison for load diagnosis. An uncontaminated attempt resets that streak. Contamination does
    not spend the rejection budget. Keep each attempt's outcome and evidence even when stopping.
    - A timeout exception in a test or a diagnostic traceback dump invalidates the attempt; it does not prove
      the runner stopped the stage. Apply the ordinary rejection or contamination rule. A reported stage timeout,
      runner exit 124, failed admission, lost receipt, source/inventory/history drift or failed evidence publication
      stops the series even under load. Malformed JUnit or worker evidence cannot enter a median.
    - Stop on recurrence of the Windows settings polling, handoff handshake or daemon-state failures below,
      even under load. Do not retry those failures as ordinary noise. Record test identities, counts and safe
      diagnostics, not raw exception bodies or command lines. Use a new series after resolving the cause.
    - Each attempt goes through CIQD. Keep the bytecode cache, history, reports and stamps separate from normal
      CI: clearing the normal cache between admissions must not change the series' warm state. Preserve the
      failed stage and a machine-readable precondition code even when inventory or JUnit is missing. Revisit
      those boundaries on evidence of shared state or loss of a failure reason.
- Sequential knob tuning (each next step compares against last accepted point; stop increasing a knob at first
  confirmed `< +5%` step and keep last accepted value):
  1. Record reference of full Windows `core` on pre-xdist sharding (do not mix with the old 10-file 384 s baseline;
     they have different corpora — record corpora sizes in the calibration table). The earlier N=3 observation
     (`1229.828 s`, 3628 passed / 56 skipped, 0 failed) used a different corpus and cannot serve as this reference.
  2. xdist `--dist worksteal` vs current sharded mode at comparable worker count (`N = 8`), interleaved.
  3. Windows worker grid: spec ladder `3 -> 6 -> 8 -> 12 -> 16 -> 20 -> 24 -> 28 -> 32` (capped by safe RAM/commit
     budget). The interim default of 8 is not evidence that the preceding steps passed the `>= +5%` rule.
  4. Duration-balanced ordering at the chosen `N` (enable `DURATION_ORDERING_ENABLED` by default iff `>= +5%`),
     comparing `ord=0` vs `ord=1` interleaved with real full-corpus duration history frozen before every run.
  5. Linux container worker grid (`linux_test_workers` x `linux_cpus`) within Docker VM limits (23.5 GiB RAM):
     e.g. workers `4 -> 6 -> 8 -> 12 -> 16` with cpus scaled sensibly; also test container memory budget so no OOM.
  6. `parallel_linux` overlap (`coverage`/`test` and `linux-posix` running concurrently in `Full`): enable in
     default only if `(T_win + T_linux) / T_overlap - 1 >= 0.05` on identical full profile with zero new failures.
- RAM/commit guard on Windows (implementation decision — CIM `Win32_OperatingSystem` via `Get-CimInstance`,
  measured against the system commit API; reserves `4 GiB` physical RAM and `8 GiB` commit). Validate the
  provisional worker budget against observed peaks with headroom in MC2b:
  `ram_cap = max(1, floor(min(avail_phys - 4GiB, avail_commit - 8GiB) / PER_WORKER_COMMIT_GIB))`.
  - `ram_cap` reported in `metrics.test_workers.ram_cap` is the uncapped integer resource cap (`>=1`, may exceed 64);
    `selected` worker count is always bounded `1..64`.
  - Measured equivalence on this host: CIM `FreeVirtualMemory` 142.32 GiB vs `GetPerformanceInfo` system available
    commit `(CommitLimit-CommitTotal)*PageSize` 142.40 GiB (0.08 GiB sampling drift = 0.05%); CIM
    `FreePhysicalMemory` 53.93 GiB vs `PhysicalAvailable` 53.94 GiB (0.01 GiB drift). CIM avoids P/Invoke `Add-Type`
    and unit-file duplication — accepted implementation decision (triage `MC2-B-04`).
  - Default worker resolution: `max(1, min(CALIBRATED_DEFAULT_WORKERS, cpu_count, ram_cap))` (bounded `1..64`).
  - Explicit CLI `-TestWorkers 1..64` is **not** silently reduced by `ram_cap` (user explicit intent wins); write
    a warning note/metric if above `ram_cap`.
- Defaults recorded as constants near top of `build.py`/`build.ps1` (`CALIBRATED_DEFAULT_WORKERS`,
  `CALIBRATED_LINUX_WORKERS`, `CALIBRATED_LINUX_CPUS`, `CALIBRATED_PARALLEL_LINUX`) with measured calibration
  tables (N, median wall ms, speedup %, test count identity check, memory peaks) committed to `CI_TODO.md`.
- `metrics.test_workers` = `{"requested": int, "selected": int, "source": "cli"|"config"|"default", "reason": str,
  "cpu_count": int, "ram_cap": int}`; `ci.flags.TestWorkers` = requested value (`0` when omitted or `-TestWorkers 0`,
  explicit `N` when `-TestWorkers N` given — keeps `test_fast_run` `flags.TestWorkers == 2` true).

## Selective `test_impact` for `-Fast` (MC4)

Design (stdlib-only, no application imports, ~800–1200 lines in `tools/ci/test_impact.py`, policy version constant):

- Universe: Windows `core` test files (all `tests/test_*.py` that participate in `--suite=core`; mixed files
  containing both core and browser tests are test files — pytest `--suite=core` deselects browser items inside
  them). Selection chooses **test files** passed via sorted absolute paths in an `@argfile` (or explicit sorted
  file arguments on command line; `@argfile` avoids Windows command-line length limits — verify pytest 9 `@file`
  support with quoted/space-free or properly quoted absolute paths and `--suite=core`).
- Snapshot & reference:
  - Snapshot `S_pre` = `{path: sha256}` over `inputs.files()` captured **before** pytest starts (reuse inventory
    file hashes computed at run start — note `build.py` runs after cache miss, so snapshot inside `build.py`
    immediately before pytest; after pytest, re-hash or compare current inventory to verify tree did not change
    during run: if changed during run, do not publish trusted stamp or advance `last_full`, and set
    `details.inputs_changed_during_run = true` while still reporting real test outcome/status `ok` without
    `.trusted`? Cleanest: mark stage `fail` or `warn`? Do not fail user tests due to concurrent edit — report
    `status="ok"` but do not write `.trusted` (like `warn` without warn? Better: `status="ok"`, delete `.trusted`
    by not writing it and note `"inputs changed during run; result not trusted for cache"`). Simplest and clean:
    skip writing cache when `inputs_changed_during_run` is true).
  - Single authoritative reference snapshot `.ci_cache/test_selection_last_full.json` (plus facts cache
    `.ci_cache/test_impact/facts.json` keyed by `(path, sha256, policy_version)` — corrupted cache discarded
    whole). Reference stores `schema_version`, `policy_version`, `captured_at_utc`, `files` (`path -> sha256`),
    `baseline_graph` (or facts sufficient to compute reverse consumers from baseline graph too — store per-file
    AST facts or forward dependencies in reference so deleted modules still select their old consumers!).
  - Reference advances **only** after a full (`cache_scope == "full"`), `pytest_skipped == false`, `failed == 0`,
    `inputs_changed_during_run == false` Windows `core` run (`Full` on `coverage` with 0 test failures or `test`
    with 0 failures, or `Fast` full). Never advances on `UltraFast`, `browser` or failed runs.
  - Self-healing periodic full: also run full when reference age >= 24 hours or `consecutive_selective_runs >= 20`
    (persist counter in `.ci_cache/test_selection_state.json` or derive from history JSONL). On a failed full
    run reference is not advanced, so subsequent runs keep planning against last green full reference.
- AST facts per `.py` file (functions, methods, `try`/`except`, `TYPE_CHECKING` all included):
  - Imports (`import a.b`, `from . import x`, `from a import b`) resolved against `src/` (`freehand.*`),
    `tests/` (helpers `fakes`, `waiting`, etc.), `tools/` and `.github/scripts/` path layouts; include parent
    `__init__.py` files of imported packages and `tests/conftest.py` as implicit dependency of all tests.
  - Module strings: `importlib.import_module`, `__import__`, `importorskip`, `runpy.run_module`, first string
    arg of `monkeypatch.setattr`/`delattr` (`"a.b.c"`), `unittest.mock.patch`/`mocker.patch` string targets,
    `-m <module>` in `subprocess` argv or shell command strings, `pkg.mod:attr` literals.
  - Path references: string literals that equal or resolve to repo-relative paths (including `.js`, `.json`,
    `.ps1`, `.sh`, `.py`, `.md`, `.toml`, `.yml` files and nodeid literals `tests/x.py::test_name` cut at `::`);
    symbolic `Path(__file__)` / `ROOT` / `.parent(s)` / `/` join / `.with_name()` constant folding sufficient to
    resolve expressions like `ROOT / "desktop" / "main.js"` or `Path(__file__).with_name("desktop_x.js")`.
  - Subtree / directory-reader dependencies: calls to `os.walk`, `os.listdir`, `os.scandir`, `Path.glob`,
    `Path.rglob`, `Path.iterdir`, `glob.glob`, `Path.read_text` over globbed dirs, or subprocess `git ls-files` —
    resolve static root argument to repo prefix (`tests/`, `src/`, `docs/`, `.github/`, `desktop/` or `.` for
    unresolved) and add a membership edge from every file (and future added/removed file) under that prefix to
    this reader. If root is unresolvable and file uses `rglob`/`os.walk` — treat as repo-root reader `.`.
  - Uncertainty flags on a file: syntax error parsing it, calls to `eval`/`exec` with non-literal code, or
    unresolved dynamic imports/patch targets -> file marked `opaque`; when an `opaque` test file is unchanged,
    changing any file it might touch should widen (for `exec`/`eval` dynamic import uncertainty select `src/**`
    dependents or full — be conservative: unresolved dynamic import/patch target in a test -> select full `core`
    on uncertainty; rare in FreeHand).
- Reverse reachability computed on **both** current facts graph and reference graph (so deleted/renamed modules
  select tests that used to depend on them). Changed test file always selects itself.
- Mandatory FULL fallback (`mode="full"`, `cache_scope="full"`):
  - Missing/invalid reference or `policy_version` mismatch; periodic full due (`>=20` selective runs or `>=24h`);
    `no changes` (empty delta vs reference when cache missed — operator or environment invalidated trust);
  - Changed runner/harness/CI files: `ci.ps1`, `tools/ci/**`, `.ci/**`, `pyproject.toml`, `uv.lock`, `.gitignore`,
    `tests/conftest.py`, `build.ps1`, `run.ps1`, `PSScriptAnalyzerSettings.psd1`, `.github/scripts/ci.py`;
  - Removed file under `src/`, `tests/`, `desktop/`, `.github/` or removed documentation;
  - Added/changed/removed file in executable zones (`src/`, `tests/`, `tools/`, `desktop/`, `.github/`, `.ci/`)
    that has **zero** resolved test consumers or is an unknown file type (e.g. root `notes.txt` -> not in
    documentation allowlist -> unknown input -> full);
  - Any planner exception / `planning error` (never crash `build.py` into missing result — catch and fall back to
    full with `reason_kind` recorded);
  - Selected set covers all test files in universe (then report `mode="full"`, `cache_scope="full"`).
- `pytest_skipped` (`no affected test files`, `cache_scope="partial"`): allowed **only** when all changed paths
  are allowlisted documentation (`README*.md`, `CHANGELOG.md`, `CONTRIBUTING.md`, `CODE_OF_CONDUCT.md`,
  `SECURITY.md`, `SUPPORT.md`, `docs/**/*.md`) or non-executable static assets outside executable zones, and none
  are read by any test file or subtree reader. Baseline/reference is NOT advanced on `pytest_skipped` unless
  also `test` full? Decision (conservative, follows single-reference design): `pytest_skipped` does not advance
  reference (so docs changes remain pending vs reference until next code full run? If docs change stays pending,
  next run computes delta vs reference still containing that docs change -> selection still excludes it -> still
  `pytest_skipped`! That works cleanly and avoids re-running pytest for unchanged docs on every Fast run: first
  docs edit -> `pytest_skipped` `ok` cached under new tree key; second identical Fast -> `cached` hit; then a code
  edit -> delta vs reference = docs + code -> selects code's tests. Clean and sound!). Also write/refresh
  reference's non-code docs hashes? Not needed — selection only reacts to consumers of changed files.
- `metrics.test_selection` = `{"mode": "selective"|"full", "reason": str, "reason_kind": str, "cache_scope":
  "partial"|"full", "pytest_skipped": bool, "selected_test_file_count": int, "total_test_file_count": int,
  "changed_file_count": int, "planning_ms": int, "policy_version": int, "preview": [first 20 selected paths]}`.
- Shadow selection audit on **every full** Windows `core` run (whenever reference `test_selection_last_full.json`
  exists, whether pytest passes or fails — `coverage` in `Full` counts as full run too):
  - Before pytest, compute `shadow_plan` = selector decision for delta `(reference -> S_pre)`.
  - After pytest finishes, parse JUnit XML(s) for `<testcase>` with `<failure>` or `<error>` children, map each to
    file via `file` attribute if present else `classname` (`tests.foo_bar` -> `tests/foo_bar.py`; fallback handle
    `::`), plus `<testsuite>` collection errors (if present mark `incomplete` with reason).
  - `escapes` = sorted set of failed file paths not in `shadow_plan.selected_files` (if `shadow_plan.mode ==
    "full"` then `escapes = []` trivially; `escape_count = 0`).
  - `metrics.test_selection_audit` = `{"status": "complete"|"no reference"|"incomplete", "reasons": [...],
    "shadow_mode": str, "shadow_selected_count": int, "failed_count": int, "escape_count": int, "escapes": [...],
    "uncertain": true}` (`uncertain=true` because failing tests are not re-run — cannot distinguish order/env
    flakiness from selector miss; matches NotArtemonim honesty).
  - Append one JSON line to `.ci_cache/test_selection_audit.jsonl` and one summary line per managed run to
    `.ci_cache/test_selection_history.jsonl`; after each append keep at most 200 lines and <= 5 MiB (atomic
    replace). Audit/history errors never change stage status, stamps or baseline.
- Persisted `details.cache_scope` is inside signed `meta.json` (`details` object), so `SHA256(key + meta)`
  authenticates it.

## `linux-posix` Docker Stage (MC5)

Goal: local verification of POSIX-only tests (those that cannot execute on Windows `pytest`) on Windows via
Docker Desktop before pushing, without mounting or modifying the host checkout, and with network disabled
during tests. Binding rules from Architect item 5:
- Host `pytest` (`test`/`coverage` on Windows) executes every test that can run on Windows; tests MUST NOT be
  moved to `linux-posix` merely to make Windows `pytest` faster. `posix_only` marker is only for tests whose
  target contract is genuinely POSIX-only (`fcntl`, POSIX signals to process group/self, WSL-gated CLI paths,
  `/bin/sh` scripts, Windows-illegal filename chars, POSIX-semantic bundle/symlink fixtures that cannot run
  on this Windows host).
- **Zero duplicated tests:** `posix_only` tests are skipped on Windows in `conftest.py` (never executed — JUnit
  marks them `<skipped/>`), and `linux-posix` runs `pytest ... --suite=core -m posix_only` so ONLY `posix_only`
  tests execute in Linux. Non-`posix_only` tests never execute in `linux-posix`. A dedicated Test Engineer
  integration check verifies that the set of non-skipped `testcase` nodeids executed in Linux JUnit is non-empty,
  non-overlapping (`browser` tests never in `posix_only`) with Windows executed `core` nodeids and matches the
  `posix_only` marker selection. Pre-existing tests that already skip on Windows for POSIX-only reasons
  (`skipif(os.name == "nt")` / `importorskip("fcntl")`) MAY additionally carry `posix_only` marker so Linux
  runs them too — adding that marker never changes their Windows skip behavior and never duplicates execution.

- Dockerfile: `tools/ci/Dockerfile.linux-posix` (or generated/pinned Dockerfile in `tools/ci/` read by
  `build.py`; keep everything in `tools/ci/`).
  - Multi-stage: `FROM node:22-bookworm-slim` (or pinned `node:22.14.0-bookworm-slim` — pin exact tag and digest
    after verifying pull) and `python:3.12-slim-bookworm` (pin digest after pull). Install system packages with
    `apt-get update && apt-get install -y --no-install-recommends git bash procps ca-certificates libstdc++6 &&
    rm -rf /var/lib/apt/lists/*` (`bash` is in Debian slim; explicitly ensure it). Copy `/usr/local/bin/node`
    from node stage (`node` dynamic deps: ensure `libstdc++6` and `libatomic1` installed or copy needed libs —
    verify `node --version` inside image). Copy `uv` from `ghcr.io/astral-sh/uv:0.13.5` (match host uv version or
    pinned version; pin digest after verification).
  - Install locked deps at build time (network allowed at build only) without installing stale project code into
    site-packages:
    `UV_PROJECT_ENVIRONMENT=/opt/venv uv sync --frozen --no-install-project --extra dev --group ci --python /usr/local/bin/python`.
    (`--frozen` inside Docker offline-friendly; verify flag combination works with uv 0.13.5 — `--frozen` or
    `--locked` both supported by `uv sync`).
  - Content-addressed image tag: `freehand-linux-posix:<first 24 hex of sha256(Dockerfile bytes +
    pyproject.toml bytes + uv.lock bytes + policy string + base digests)>` (include `pyproject.toml` and
    `uv.lock` in docker build context tar along with Dockerfile). Build if `docker image inspect <tag>` missing;
    write label `freehand.ci.toolchain=<key>`. Concurrent builds of same tag safe via docker build tag atomicity
    or build into pending tag then `docker tag`.
- Source export (current working tree, dirty bytes respected, deletions respected):
  - Enumerate via `git ls-files --cached --others --exclude-standard -z` (same as `inputs.files()`, excluding
    `.ci_cache`, `.enforcer`, `desktop/node_modules`, submodules, and `.ci.local.json`).
  - Explicitly refuse to export sensitive local files if present: `.env`, `.env.*` (except `.env.example`), root
    `auth.json` or paths containing `.freehand/` credentials — never broaden to `*.pem` indiscriminately if
    test fixtures use certs (check repo tracked files: no tracked `.env*` except possibly `.env.example` — check
    and exclude only non-example `.env*` and `auth.json`).
  - Build deterministic tar in host temp dir (outside checkout or `.ci_cache/temp/<run>` cleaned afterward) with
    forward-slash relative paths, Unix modes (preserve executable bit for `.sh`/`run.sh`/`install.sh`, else
    `0o644` regular files; `0o755` dirs), fixed uid/gid `10001`, sorted entries, plus `manifest.json` mapping
    each path to `sha256` and `size`.
- Container lifecycle (never lose tmpfs output after container exit — Astra fix):
  1. `docker create` (pull/create once per run) with labels `--label freehand.ci.managed=1
     --label freehand.ci.run=<run_guid>`:
     `--network none --read-only --user 10001:10001 --cap-drop ALL --security-opt no-new-privileges
     --pids-limit 512 --cpus <linux_cpus> --memory <linux_memory_gib>g` (memory default e.g. `12g` or calibrated
     to avoid OOM within Docker VM 23.5 GiB) `--tmpfs /tmp:rw,exec,nosuid,mode=1777,uid=10001,gid=10001,size=2g`
     `--tmpfs /work:rw,exec,nosuid,mode=1777,uid=10001,gid=10001,size=6g`
     `--tmpfs /out:rw,noexec,nosuid,mode=1777,uid=10001,gid=10001,size=64m`
     `-e HOME=/tmp/home -e PYTHONPATH=/work/repo/src -e PATH=/opt/venv/bin:/usr/local/bin:/usr/bin:/bin:/tmp/bin`
     `<toolchain_tag> python -c "import time,signal; signal.signal(signal.SIGTERM, lambda *_: exit(0)); time.sleep(86400)"`.
  2. `docker start <cid>` (container stays alive under non-root `10001` supervisor).
  3. Before running tests, remove stale `freehand.ci.managed=1` containers from earlier crashed runs **only** if
     their label `run` != current run and container `Created` timestamp is older than this CI process start
     (never touch active containers of concurrent runs or non-labelled containers).
  4. Stream tar into container via `docker exec -i <cid> tar -x -C /work`? `/work` is writable by `10001`:
     create `/work/repo` first via `docker exec <cid> mkdir -p /work/repo`, then
     `docker exec -i <cid> tar -x -C /work/repo -f -` with tar bytes on stdin (use `subprocess.run(input=tar_bytes)`
     — tar archive of FreeHand source is a few MB, verify size; streaming via `Popen(stdin=PIPE)` is fine).
     Write `manifest.json` to `/out/manifest.json` via `docker exec -i <cid> sh -c "cat > /out/manifest.json"`
     and run a verifier via `docker exec <cid> python -c "<manifest verifier code>"` checking every file's
     SHA-256 and count matches inside `/work/repo` (proves exported tree is intact before testing).
  5. Create `/tmp/bin/freehand` launcher (`exec /opt/venv/bin/python -m freehand "$@"`) in container if tests
     need `freehand` on PATH (check `src/freehand/__main__.py` exists and calls `cli:main`; create via
     `docker exec` writing script and `chmod +x`, in `/tmp` which is `exec` tmpfs).
  6. Run pytest via `docker exec` (stream stdout/stderr so `build.ps1` heartbeat sees live progress and timeouts
     kill child cleanly):
     `/opt/venv/bin/python -m pytest -c /work/repo/pyproject.toml --rootdir=/work/repo --suite=core
     -m posix_only -n <linux_workers> --dist worksteal -q -p no:cacheprovider --basetemp=/tmp/pytest
     --junitxml=/out/junit.xml -o faulthandler_timeout=120 --durations=20` (when calibrated `linux_workers`
     resolves to `1`, omit `-n` and `--dist` to avoid unnecessary xdist overhead on a small POSIX subset).
     Never run non-`posix_only` tests here (Architect rule 5 — no duplication with host `pytest`). Note `python -m
     pytest` inside container runs inside Docker (`docker exec`), NOT through host `uv run` — `UV_SHIM` on host
     intercepts `docker` instead (docker shim in `test_local_ci` must simulate `docker create/start/exec/rm/ps`).
  7. Even on non-zero pytest exit code, container main process is still running -> fetch `/out/junit.xml` via
     `docker exec <cid> cat /out/junit.xml` (works from tmpfs via stdout stream; never `docker cp` from tmpfs)
     to a host file and parse `test_counts` (require valid JUnit and `total > skipped` for `ok`).
  8. `finally`: `docker rm -f <cid>` (exact container ID owned by this run). Afterward verify
     `docker ps -a --filter label=freehand.ci.run=<run_guid> -q` returns empty; if removal fails or owned
     containers remain -> stage result `status="fail"` with issue `linux_cleanup_failed` (cleanup failure
     never passes).
- Stage result:
  - `status="ok"` iff all docker steps succeeded, JUnit valid, `failed == 0`, `total > skipped`, and cleanup
    verified. Emit `metrics.test_counts` for Linux? Keep separate `metrics.linux_test_counts` (so `metrics.
    test_counts` continues to refer to Windows host tests and `Assert-StageResult`/`test_fast_run` contracts on
    `metrics.test_counts` never get overwritten by Linux counts!). Include `details.linux_counts`,
    `details.image_tag`, `details.duration_ms` inside stage `details` and `metrics.linux_test_counts` (assert
    shape only validated if named `test_counts` — `Assert-StageResult` only validates `test_counts` key, so
    `metrics.linux_test_counts` is free-form and safe).
  - `browser` tests inside Linux: `--suite=core` excludes them automatically; document non-goal (Chrome not in
    Linux container; full browser matrix runs in GitHub CI, local `browser` stage runs Windows Chrome smoke).
- Parallel overlap (`parallel_linux`):
  - Only when `linux-posix` and `coverage` (or `test` in `Full -SkipCoverage`) are both planned in `Full`, and
    only if `parallel_linux` effective value is `true` (from calibrated default or `.ci.local.json`).
  - Implemented with clean isolation: `linux-posix` writes separate log files (`linux-posix.out/.err` and stage
    `linux-posix_last.log`), separate result JSON, separate stamp prefix `linux-posix.*`, never touches
    `coverage/` or `test` cache files, never runs `npm` or mutates checkout.
  - Commit frontier: results are committed to `report.stages`, `metrics`, `issues`, and `.trusted` stamps
    **strictly in planned stage order** (`test`, `coverage`, then `linux-posix`), so report order and stop-on-fail
    behave deterministically. If `coverage` fails fast on timeout, kill overlapping `linux-posix` process tree
    (and `linux-posix` child cleanup handles container removal best-effort via label sweep) and mark later
    stages `skip` per normal rules; if `linux-posix` fails, retain its failed result at its planned slot while
    still recording `coverage` result at `coverage`'s slot (both ran; honest report of both outcomes — fail
    overall if either failed). Document exact semantics in tests.

## CI Queue (Per-Checkout Named Mutex)

- Implemented in `tools/ci/build.ps1` (guards direct `build.ps1` and `ci.ps1` invocations), acquired **after**
  parameter validation, flag-conflict checks and `.ci.local.json` validation, **before** `Initialize-CiStorage`
  and before creating `.ci_cache`/`.enforcer`/any files.
- Name: on Windows `Global\FreeHand.LocalCI.<sha256(normalized_full_root_lowercase)[0..15]>` (fallback to
  `Local\` prefix on `UnauthorizedAccessException`); on POSIX use `fcntl.flock` on a lock file under
  `%TEMP%`/`/tmp` keyed by the same hash (or Python/PowerShell — FreeHand local CI runs on Windows primarily,
  keep POSIX path simple and non-throwing). Normalize root path via `[IO.Path]::GetFullPath($root).TrimEnd('\','/')`.
- Re-entrancy: while held, set `$env:FREEHAND_CI_QUEUE_LEASE = <queue_key>`. If a nested `build.ps1` starts with
  `$env:FREEHAND_CI_QUEUE_LEASE -eq $queue_key`, skip waiting (guest of own checkout's CI). Restore previous env
  value in `finally` and call `ReleaseMutex()` only when this invocation acquired it. `AbandonedMutexException`
  on `WaitOne` means lock acquired (OS released on owner death; treat cached `.trusted` integrity checks as
  unchanged — they already validate SHA-256 of signed meta and stage output hashes).
- Waiting: use `WaitOne(1000)` loop so a message is printed to **stderr** every 30 seconds:
  `[queue] waiting for local CI in this checkout (elapsed Ns)` — never contains the string `[heartbeat]`.
  Default wait is unlimited while owner is alive (OS releases mutex when owner process dies — never kill a live
  owner on a wall-clock timer). Support optional `-QueueTimeoutSec N` (`>=0`, default `0` = unlimited; positive
  N = max wait seconds; `-NoQueue` switch or `FREEHAND_CI_NO_QUEUE=1` bypasses queue for operator override).
  On queue timeout: write message to stderr and `exit 1` **without** overwriting `.ci_cache/report.json` or
  `.enforcer/*` (active owner is still running).
- Metrics: measure queue wait with a `Stopwatch` around acquisition; store `$report.metrics.queue_wait_ms`
  (`int >= 0`; set to `0` for guests/`NoQueue`). Start `$clock` (overall CI `duration_ms`) **after** acquiring
  the mutex so `duration_ms` excludes `queue_wait_ms` (per calibration and NotArtemonim convention). Do not
  change `Enforcer_stats.log` line format.

## Test Runner & Harness Speedups (MC2/MC3, Protected Expectations)

- `self-check` PSScriptAnalyzer sub-check caching: cache only PSScriptAnalyzer result in
  `.ci_cache/psa_cache.json` keyed by `{sha256 of ci.ps1, tools/ci/*.ps1, PSScriptAnalyzerSettings.psd1}` +
  `PSScriptAnalyzer` version + `pwsh` version. On hit, skip only `self_check.ps1` invocation (keep note suffix
  `PSScriptAnalyzer: cache hit`) while still running `uv lock --check --offline`, `.vscode/settings.json` check,
  line baseline check, `py_compile` and `ruff check --quiet` on CI Python files on every `self-check` execution. Store
  cache in `.ci_cache/` so `-Clean` removes it (include `psa_cache.json` or pycache in `-Clean` — `-Clean` removes
  named cache files; add `psa_cache.json` cleanup on `-Clean`/`-ForceAll`). `test_local_ci.py` uses a fake
  PSScriptAnalyzer module via `PSModulePath` — include resolved module version/path marker in PSA cache key so
  fixture vs real PSScriptAnalyzer never share cache entries (and fixture `self-check` tests still exercise
  PSScriptAnalyzer execution). Simpler: include `$env:PSModulePath` hash or PSM1 module path in key — verify
  `self-check` cache hit test in `test_fast_run` still gets `cached` stage from stage stamp.
- Remove `PYTHONDONTWRITEBYTECODE=1` from `test`/`coverage` child env (set to `"0"` or pop) so Python writes
  bytecode caches for `src` and `tests` (use `.ci_cache/pycache` via `PYTHONPYCACHEPREFIX`? If we set
  `PYTHONPYCACHEPREFIX` to `.ci_cache/pycache`, pytest assertion-rewritten `.pyc` also goes there, avoiding
  dirtying worktree `__pycache__` — but note `__pycache__` already gitignored; shared prefix speeds subsequent
  runs. Check `test_ci.py` or `test_harness_scripts.py` don't assert `__pycache__` absence — verify).
- Investigate and speed up slow tests without weakening assertions:
  - `test_harness_scripts.py::test_failed_launch_removes_launch_task_and_keeps_autostart` (~72s): read
    `_start_launch_task_observer` and sleeps/polling intervals; replace fixed sleeps/polling with event-driven
    waits (`tests/waiting.py` or bounded polling with short interval) and eliminate redundant real 35s waits
    where test setup can signal readiness deterministically. Keep all assertions and real Task Scheduler/process
    behavior intact.
  - `test_local_ci.py` tests taking 20–55s: measure breakdown (how many real `ci.ps1`/`pwsh` launches each test
    performs and time per launch). Apply NotArtemonim-style fixture-state seeding **only** where the test's
    purpose is testing the *transition* from a prior state, not the seed run itself, and write prior `.trusted`/
    `.meta.json` stamps using real `build.ps1` format + valid SHA-256 (`SHA256(key+meta)` needs matching key —
    easier: run `build.py` directly for seed or keep real runs where stamp integrity is what's tested!). Do not
    skip `self-check` or stub internal `build.ps1` logic. Prefer safe parallel-friendly wins first and measure.

## Real Windows Product Bugs to Fix in MC1 (Existing Failing Tests Are Oracle)

1. `src/freehand/workbench.py:675-680`: save-as/promote destination validation requires
   `raw.startswith(("/", "~"))` and rejects Windows absolute paths like `C:\Users\...` (Electron
   `dialog.showSaveDialog` returns native Windows paths). Fix so native absolute Windows paths on `os.name ==
   "nt"` (and `~` expansion) are accepted while relative paths and non-absolute inputs are still rejected with
   the same error contract. Existing tests in `tests/test_workbench.py` (currently failing with `400 != 409` on
   Windows) must pass without editing their assertions.
2. `src/freehand/server.py:746-768` (`Hub.files` non-git fallback): uses `os.path.relpath` producing backslashes
   (`src\cart.py`) on Windows; normalize returned relative file names to POSIX `/` separators
   (`.replace(os.sep, "/")` or `Path(...).as_posix()`). Existing `tests/test_server.py` test expecting
   `["cartoon.txt", "src/cart.py"]` must pass unmodified.

## POSIX-Only Test Gating on Windows (MC1)

Add marker `posix_only` to `[tool.pytest.ini_options].markers` in `pyproject.toml`:
`"posix_only: requires POSIX OS semantics; skipped on Windows and executed in Linux CI"`. In
`tests/conftest.py` `pytest_collection_modifyitems`, add `pytest.mark.skip(reason=...)` (or skipif) for items
with `posix_only` marker when `sys.platform == "win32"` so they skip cleanly (counted as skipped, never fail or
kill worker) and always run on Linux (`linux-posix` and GitHub Ubuntu).

Gate exactly the verified POSIX-specific tests (never weaken assertions; preserve Linux coverage):
- `tests/test_terminal_startup_cleanup.py`: import `fcntl` inside test, add `posix_only` (fixes nested
  collection on Windows).
- `tests/test_interactive.py:105-119` `test_ctrl_c_during_a_command_kills_its_process_group` (`os.kill(self,
  SIGINT)` kills Windows pytest + `ps -p`/`sleep 30` POSIX commands) — `posix_only`. Also sweep all `tests/`
  for other `os.kill`/`signal` self-signal patterns and confirm none can `TerminateProcess` Windows pytest.
- `tests/test_server.py` `test_the_web_command_prints_its_address_as_json_and_stops_on_an_interrupt`
  (`proc.send_signal(signal.SIGINT)` unsupported on Windows; Windows Ctrl+C covered in `test_windows_headless.py`).
- WSL-gated CLI commands (product contract `cli.py:1080-1084` deliberately returns `Use WSL2` on Windows,
  pinned by `tests/test_reborn_r2.py:344`): gate only the specific tests or parametrized cases that invoke
  `cli.main(["trace", ...])`, `["sessions", ...]` (not `login`/`logout`/`status`/`doctor`/`skills`), `["gc", ...]`,
  `["models", ...]`, `["check"]` on Windows — use per-parameter `pytest.param(..., marks=pytest.mark.posix_only)`
  where parametrized so non-WSL cases still run on Windows! Files: `tests/test_calltrace.py`,
  `tests/test_hardening.py` (gc / `models --sync` cases and proxy-detail cases depending on POSIX `doctor`
  proxy detail output at `cli.py:776` — for proxy privacy on Windows add equivalent check that `doctor` still
  does not leak userinfo if adding new test is warranted by Test Engineer; never weaken existing test), `tests/
  test_setup.py` (`sessions`, `trace`, `check` cases), `tests/test_model_discovery.py` (`command()` invoking CLI
  `models` — for tests mixing API and CLI checks, keep API assertion running on Windows and gate CLI part or
  split via `skipif` only where whole test is CLI `models` — inspect each test individually and preserve
  Windows-applicable assertions!).
- `fcntl` lock semantics: `tests/test_hardening.py` `test_trash_keeps_the_session_lock_until_the_folder_has_moved`
  (`fcntl.flock` and POSIX `.state/session.lock` path — Windows uses `msvcrt`/`LockFileEx` and sibling
  `.lock` path in `runtime/filelock.py`).
- POSIX mode-bits `st_mode & 0o777 == 0o600`: `tests/test_connections.py:61`, `tests/test_workbench.py:61`,
  `tests/test_setup.py:106` — gate the mode assertion line (`if os.name != "nt": assert ...` — keeps all other
  assertions in the test running on Windows, matching convention in `tests/test_auth.py:67`!) rather than
  skipping whole test; `tests/desktop_recovery.js:15` — gate mode assertion `if (process.platform !== "win32")`
  in JS script keeping remaining recovery assertions running.
- POSIX filenames (`\`, `"`, `\t`, `\n`): `tests/test_file_index_paths.py` parametrize — apply `posix_only` mark
  only to POSIX-illegal parameters (`back\slash.py`, `quoted"name.py`, `tab\tname.py`, `line\nname.py` — check
  which chars Windows rejects; `' or normal spaces are fine so keep those running on Windows).
- Symlinks requiring privileges on Windows (`WinError 1314`): use capability check helper or
  `pytest.mark.skipif(os.name == "nt", reason="symlinks require privileges on Windows")` matching existing
  convention in `tests/test_snapshot_repositories.py:168` for symlink-specific tests:
  `test_html_preview.py` (`test_assets_are_relative_bounded_and_do_not_serve_other_files` — only symlink part
  needs gating or helper `supports_symlinks()` try/except `OSError` skip when symlink creation fails with
  `errno 1314`/`WinError 1314` — **prefer a `symlink_or_skip` helper in `tests/`** that attempts real symlink
  creation and skips on `WinError 1314`/`EACCES` privilege error only, so on machines WITH Developer Mode /
  symlink privilege the test RUNS on Windows and skips only on hosts lacking privilege! Check `test_snapshot_
  repositories` convention vs capability helper — capability helper is more honest and covers hosts with
  Developer Mode; use for the symlink fixture cases in `test_html_preview.py`, `test_web_files.py`,
  `test_workbench.py`, `test_worktree_files.py`, `test_web_ui.py` (and `test_web_preview.py` for consistency).
  Also `test_ci.py` `BUNDLE_CASES` (macOS/Linux bundle symlink cases already `--deselect`ed on Windows in
  `build.py` — keep or mark cleanly).
- `tests/test_packaging.py` `install.sh` tests using `/bin/sh` and shebang executables: skip on Windows with
  `posix_only` (run on Linux).
- Fixture portability fixes (no assertion changes):
  - Replace `python3 - <<'PY'` heredocs with cross-platform invocation of `sys.executable` using a temporary
    `.py` script file or `shlex.quote(Path(sys.executable).as_posix())` + `-c` without unquoted backslash paths:
    `tests/test_chat_images.py` (`edit_command`), `tests/test_image_recovery.py` (`append_image`),
    `tests/test_runtime.py` (lines ~204, ~284, ~371), `tests/test_calltrace.py` (lines ~21–34, quote script path
    with `shlex.quote` and pass POSIX path). Note: tests call `edit_command` via bash tool inside FreeHand agent
    — `sys.executable` is Windows `C:\...\python.exe`, convert via `.as_posix()` and `shlex.quote` so Git Bash
    receives valid quoted path.
- `isolated_home` autouse fixture in `tests/conftest.py`: also clear `PYTHONPATH` (`monkeypatch.delenv("PYTHONPATH",
  raising=False)`) so outer environment `PYTHONPATH=G:\GitHub\Telemarketing\cybuild` can never pollute imports in
  tests or child Python processes during tests (check tests that intentionally set `PYTHONPATH` — they set it
  via monkeypatch/env in test body after fixture, so clearing in fixture is safe and beneficial). Also clear
  `FREEHAND_SUBAGENT_ENVELOPE`, `FREEHAND_SUBAGENT_DEPTH`, `FREEHAND_DISABLE_SUBAGENT` if leaked from host env
  (check `tests/fakes.py` sets `FREEHAND_SESSION` itself — keep `fakes.py` behavior intact, only sanitize host
  leakage before test fixtures run).

## Megacluster Execution Plan (Sequential in Worktree, Commit per Megacluster)

Each megacluster runs the full cycle: SWE implementation (+ maintenance of existing tests) -> local checks ->
fresh `Verifier` (Cluster Review) to PASS -> cross-vendor Audit (`Verifier Pro` DeepSeek) -> fresh cross-vendor
`Test Engineer` for new behavioral tests per Test Spec -> Full Quality Gate (`.\ci.ps1 -Fast -SkipLaunch` and at
appropriate milestones `.\ci.ps1 -SkipLaunch`) -> root `git add` + `git write-tree` + Final Acceptance (`Verifier
Pro safe` Gemini while Gemini not in authors; if Gemini authored code use `Verifier Pro` DeepSeek) -> `git commit`
with `HEAD^{tree}` verification.

- **MC1 — Windows full `core`, real Windows bug fixes, profiles B′ and separate stamps:**
  - Fix `workbench.py` and `server.py` bugs; POSIX test gating & fixture portability; `test_terminal_startup_
    cleanup.py` lazy `fcntl` import; `conftest.py` env hygiene.
  - Local `test`/`coverage` run full `--suite=core` on Windows (still via existing sharding or initial parallel
    mode — keep `ci.py parallel` or direct pytest as suits; switch to xdist in MC2 so MC1 can verify full core
    green with current shard mechanism first, then MC2 proves equivalence). Keep `--ignore` removal clean via
    `fcntl` lazy import.
  - Implement Variant B′ in `build.ps1`/`build.py` (`Full` default `coverage` full run returning both
    `metrics.coverage` and `metrics.test_counts`, `test=skip` `Measured in coverage stage`; `Full -SkipCoverage`
    `test` full and `coverage=skip`), separate stamp prefixes (`test-fast` for Fast, `test` for Full, `coverage`
    for Full coverage), `ci.full_scope`, `-Linux`/`-SkipLinux` CLI acceptance can wait for MC5 unless needed —
    keep MC1 to B′ + stamps + Windows core only.
  - Update pre-existing assertions in `test_local_ci.py` strictly per `Edited Pre-Existing Assertions` list.
  - Measure full Windows `core` pass rate and coverage on Windows.
- **MC2 — pytest-xdist, duration history/ordering, RAM guard, `.ci.local.json`, `-TestWorkers` range, speedups:**
  - `pytest-xdist` in `ci` group + `uv.lock` + `tools()` + `_missing_ci_prereqs()`; local `test`/`coverage` switch
    to `pytest -n <selected> --dist worksteal --junitxml=<single>` (browser smoke stays 1 process); verified
    xdist worker coverage via `coverage_plugin` in controller and workers; JUnit parsing even on non-zero exit.
  - Duration history recording + optional balanced ordering plugin with `-p` probe + `test_durations.json` /
    `test_duration_samples.json` (window 5, `median_low`, `worker_start_setup` excluded).
  - `-TestWorkers` `0..64` (`0` forces auto, omitted permits config), `.ci.local.json` (`schema_version` 1 keys
    `test_workers`, `linux_test_workers`, `linux_cpus`, `parallel_linux` — validated even before `linux-posix`
    stage exists so config file contract is complete once), `.gitignore` entry + `inputs.files()` exclusion,
    `ram_cap` via CIM `Win32_OperatingSystem`, `metrics.test_workers`, effective workers in stage keys.
  - `self-check` PSA cache; bytecode env cleanup; `test_harness_scripts.py` and `test_local_ci.py` safe speedups.
  - Windows product fixes: preserve rejected POST responses on late uploads and tolerate concurrent credential
    saves during settings polling. See the MC2 verification record below.
- **MC2b — deferred until the project joins the shared CIQD queue:** measure the Windows worker grid and duration
  ordering under the `>= +5%` rule. Publish the raw table and adopt only measured defaults.
- **MC3 — CI queue (`ci_queue` per-checkout mutex) and `-UltraFast` profile:**
  - Per-checkout named mutex in `build.ps1` (re-entrancy via `FREEHAND_CI_QUEUE_LEASE`, `AbandonedMutexException`,
    `[queue]` stderr lines every 30s, `metrics.queue_wait_ms`, `duration_ms` measured after acquisition,
    `-QueueTimeoutSec` and `-NoQueue` operator overrides, no `report.json` overwrite on queue timeout).
  - `-UltraFast` profile + `-Run*` positive flags + `-Run*`/`ultrafast` stamps (`test-ultrafast.*`,
    `coverage-ultrafast.*` and `.ci_cache/coverage-ultrafast/`), `profile="UltraFast"`, `ci.passed` preserved,
    `ci.full_scope=false` for Fast/UltraFast. Add `UltraFast` to `_validate_report` allowed profiles (and assert
    `ci.full_scope` relationship). New flags validated before any disk access.
- **MC4 — Selective `test_impact` for `-Fast` with shadow audit:**
  - `tools/ci/test_impact.py` stdlib-only AST graph + subtree readers + conservative resource maps, single
    authoritative green-full reference `test_selection_last_full.json` (with baseline graph/facts for removed
    files), pre-run snapshot & post-run tree-change check, 20-run/24h periodic full, `no changes` full,
    `pytest_skipped` only for provably reader-less docs, `@argfile` or sorted path args, `details.cache_scope`,
    `-SelectiveTests` parsing in `ci.ps1` (all 4 bool forms) and `build.ps1` (`[bool]`/`[switch]` handled cleanly),
    `metrics.test_selection` + `metrics.test_selection_audit` + bounded JSONL histories.
  - Shadow audit on every full Windows `core` run (`Full` `coverage`/`test` and `Fast` full), parsing JUnit even
    on failures. Add new `tools/ci/*.py` files to `_make_fixture` copy list.
- **MC5 — `linux-posix` Docker stage and `linux` calibration (+ overlap calibration):**
  - `tools/ci/Dockerfile.linux-posix` + `linux-posix` stage in `build.py` (import helper module `tools/ci/
    linux_docker.py` so `build.py` stays readable; add both to `_make_fixture` copy list — Dockerfile under
    `tools/ci/` not imported by `build.py` at module top so fixture without it falls back cleanly if stage not
    run, or copy it in `_make_fixture` too — copy both `.py` and Dockerfile in `_make_fixture`).
  - Add `linux-posix` to `STAGES` (after `coverage`, before `browser`) and `FAST_SKIPPED` in `test_local_ci.py`;
    `-Linux` and `-SkipLinux` flags in `ci.ps1`/`build.ps1` (and conflict `-Linux`+`-SkipLinux` -> exit 2).
  - `docker` shim in `ci_shims` so `test_local_ci` never calls real `docker.exe`; docker boundary tests written
    by independent Test Engineer (ok, daemon-down fail in Full and with `-Linux` in Fast, `-SkipLinux` skip, Fast
    default skip, incomplete/empty JUnit fail, pytest fail still extracts JUnit, cleanup failure -> fail, no
    owned containers left).
  - Real Docker build & calibration on host: calibrate `linux_test_workers`/`linux_cpus` on the `posix_only`
    subset (include small/serial worker counts since subset is small — follow the `>= +5%` step rule honestly,
    choosing serial if parallel workers do not give `>= +5%`) and test `parallel_linux` overlap by `>= +5%` rule
    (enable default overlap ONLY if `>= +5%`, else keep sequential default and record rejected step). Write
    measured constants into defaults and tables into `CI_TODO.md`. Confirm `posix_only` tests skipped on Windows
    RUN and PASS inside Linux container (report exact count), and verify zero duplicated executed nodeids
    between Windows `pytest` and Linux `linux-posix` JUnits.
  - Re-run Windows worker calibration once more after final stage/test additions to confirm defaults still hold.
- **MC6 (`[route: no-openai]` — NOT in this file):** tracked separately in `CI_ISOLATION_TODO.md`. Runs last via
  `safe` cards only. Standard cards never read that file or its diffs.

## Premortem (Top Failure Modes and Required Mitigations)

1. **xdist order/state pollution:** FreeHand tests previously ran in 3 hash-sharded processes, now `worksteal`
   mixes modules in one worker (shared module singletons, cwd, `sys.path`, `os.environ`). Mitigation: enforce
   `isolated_home` `monkeypatch` cleanup + sanitize `PYTHONPATH`/subagent env vars in fixture; compare exact
   executed nodeid set and failures under xdist vs pre-xdist full core; if specific pollution found, fix test
   isolation (never delete assertions; never use `--dist` hacks to hide real shared-state bugs; `--dist loadfile`
   only as measured alternative if justified).
2. **`ci_shims` / `csc.exe` storm and nested `pwsh` contention under N workers:** `ci_shims` is `scope="module"`,
   so workers that steal `test_local_ci` tests each compile `uv.exe` via `csc.exe` once and spawn nested `ci.ps1`.
   Mitigation: measure compile/setup duration; if significant, cache compiled launcher bytes in a session-scoped
   per-worker fixture or once-per-controller temp template passed via `workerinput` (prebuilt before workers
   spawn) while keeping per-test mutable `tmp_path` repos and logs separate; calibrate worker count empirically —
   CPU contention will show up in wall time and `>= +5%` rule will reject oversubscription.
3. **False coverage from xdist controller only:** `coverage run -m pytest -n N` alone misses worker execution.
   Mitigation: `coverage_plugin` in controller and workers, a test of worker-only lines, and inspection of
   combined coverage against the full-core baseline (not just the exit code of `coverage report`).
4. **Glass selector:** AST planner misses dynamic path/string consumer and skips failing test; partial run
   hides regression. Mitigation: single authoritative green-full reference (never advanced on selective runs,
   so prior untested deltas are never forgotten — stricter than NotArtemonim's advancing baseline and protects
   against exactly this), delta computed against reference so past unverified deltas stay in scope, subtree
   reader edges, conservative resource maps, full fallback on runner edits/unknown executables/`no changes`/
   periodic 20-run or 24h refresh, signed `cache_scope` inside `meta.json`, shadow audit on every full run.
5. **Docker tmpfs result loss or leaked containers:** container exits and tmpfs JUnit vanishes, or crash leaves
   containers running. Mitigation: long-lived non-root supervisor container + `docker exec` for tests and `cat`
   for JUnit while container is alive, manifest SHA-256 verification after untar, owned labels, `finally` exact
   removal plus label-filter verification (non-empty leftover -> `fail`), stale-label sweep only for older
   finished-run IDs, `docker` shim in unit tests.

## Threat-Model Boundaries and Triage Decisions Registry

In model (must handle and test):
- Concurrent CI invocations in the same checkout racing `report.json`, `.trusted` stamps and logs (solved by
  per-checkout mutex + signed meta).
- Cache trust integrity: partial (`cache_scope="partial"`) replayed for a full request; corrupted `meta.json` or
  `.sha256`/`.trusted` mismatch; stale `coverage.json` from another profile/run; `warn`/`fail` cached as `ok`;
  environment drift (`uv sync --check`) skipped on cached self-check (note: keep `self-check` behavior where
  cached `self-check` skips `inventory`? Current `Invoke-CiStage` runs `Get-Inventory` BEFORE `Read-CachedStage`
  for `self-check`, so environment sync check runs even on cached `self-check` — preserve that!). Keep that.
- Secret-free logs and Docker export (never export non-example `.env*` or credential files, never mount checkout
  or pass `~/.freehand`/tokens into container; strip inherited auth/API-key env vars from test child processes
  as `build.py` already does, plus `PYTHONPATH` hygiene).
- Headless execution: no visible windows; `WindowGuard` in `tests/conftest.py` runs in every xdist worker too
  (each worker installs its own guard on its own PID tree — verify `WindowGuard` root PID per worker works and
  no false cross-worker attribution since each guard only tracks its own PID descendants).
- Offline tests (no live model calls; `security` network audit remains its existing documented behavior in Full).

Explicitly OUT of model (`Rejected` — do not build or re-raise in reviews without new contract evidence):
- Local attacker with the same OS user's rights planting symlinks/hardlinks or racing local `.ci_cache`,
  `.ci.local.json`, mutex names, or `tmp_path` (matches `AGENTS.md` and `~/.freehand/AGENTS.md` §4).
- Cross-user or multi-tenant attacks on CI daemon (there is no daemon; no `ciqd` service, no RPC tokens).
- Out-of-model infra: PostgreSQL, Alembic `db-checks`, Phoenix release/publish, pwsh inside Linux container,
  10k-line `import_graph`/`facts.py` ports, general parallel stage DAG scheduler in `build.ps1`.
- Changes to GitHub Actions matrix/jobs, `ci.py parallel` contract, `AGENTS.md`, coverage thresholds or
  `line_limit` (require separate Architect decision).
- Full local `--suite=browser` on Windows: exploratory probe on 2026-12-23 with system Chrome ran >20 min without
  completing (Chrome instances alive, shards stalled) while 1-test Windows real terminal smoke passes in ~3s and
  GitHub CI runs the full Linux/macOS browser matrix. Keep local Windows `browser` stage as the documented real
  terminal smoke; do not expand default local `Full` to full `--suite=browser` on Windows.

## Edited Pre-Existing Assertions (Registry — Report in Final `Special Attention Required`)

Only these existing expectation categories may change because Architect's new requirements change the contract
(or evidence proves platform misstatement); all edits must preserve or strengthen behavioral intent and be
listed in the final report with exact test names:

1. `tests/test_local_ci.py`:
   - `STAGES` / `FAST_SKIPPED` / `FAST_ACTIVE`: add `linux-posix` to `STAGES` (after `coverage`) and to
     `FAST_SKIPPED` (MC5). Keep `FAST_ACTIVE` 8 stages unchanged.
   - `_validate_report` (`:966`): allow `profile in ("Full", "Fast", "UltraFast")` and assert new `ci.full_scope`
     boolean (`isinstance` and relationship to profile/flags on non-Full).
   - `test_ci_rejects_invalid_duplicate_positional_and_harness_arguments` (`:1350-1364`): update numeric
     boundary list for `-TestWorkers` to new `0..64` range — remove `"0"` and `"17"` from invalid values (move
     valid boundary checks to new tests), add `"-1"` and `"65"` as invalid; keep `-TestWorkers` missing value,
     `"abc"`, duplicates, `-Action`, `-DryRun`, `-NoRestart`, `-Force` invalid with exit 2 and no `.ci_cache`/
     `.enforcer` creation. Also test `-Fast -UltraFast` conflict as invalid exit 2.
   - `test_security_failure_is_not_trusted_and_pipeline_stops` (`:2040`): second Full run checks
     `stages["coverage"]["status"] == "cached"` and `stages["test"]["status"] == "skip"` instead of
     `stages["test"]["status"] == "cached"` (the full measured run was cached via `coverage` stamp).
   - `test_manual_cache_overrides_revoke_preexisting_trust` (`:2067` area): on Full `-NoCache` run without
     `-SkipCoverage` check `stages["test"]["status"] == "skip"` and `stages["coverage"]["status"] == "ok"` (and
     verify coverage actually re-ran via uv log count — preserving intent of `-NoCache` forcing real execution).
     First run (`coverage=ok`, `coverage.trusted` exists) and third run (`-ForceAll -SkipCoverage`: `test=ok`,
     `coverage=skip`, `coverage.trusted/.sha256` removed) remain unchanged.
   - `_make_fixture` copy list (`:762-774`): add new `tools/ci/*.py` (and Dockerfile/helper data files under
     `tools/ci/`) so fixture repos run real new code.
   - `_missing_ci_prereqs()` (`:110-127`): include `pytest-xdist` metadata check once xdist is required by CI
     `test` stage.
   - `ci_shims` (`:652-709`): add external `docker` boundary shim (MC5) alongside `uv`/`npm` shims (mocks only
     external Docker engine boundary, never `build.py`/`build.ps1` internals).
   - Any `UV_SHIM` additions strictly needed for new external boundary behavior (e.g., if xdist runs via `pytest`
     it is already handled; duration history plugin report files if asserted in tests) — keep shimming only
     external tools, never `build.py` internals.
2. Platform-specific expectations on Windows in existing tests (Bucket b above: `posix_only` markers on
   POSIX-only tests, `if os.name != "nt":` around POSIX `0o600` mode-bit asserts in `test_connections.py:61`,
   `test_workbench.py:61`, `test_setup.py:106`, `desktop_recovery.js:15`, splitting mixed CLI-WSL vs API tests in
   `test_model_discovery.py`/`test_hardening.py`/`test_setup.py` so Windows-valid assertions still run and only
   WSL-gated command calls are POSIX-gated, capability-based symlink skips on `WinError 1314`). Zero deletions of
   tests; every gated assertion still executes in Linux CI (`linux-posix`).
3. No assertion changes in `tests/test_workbench.py` or `tests/test_server.py` for the two real Windows product
   bugs — those tests pass by fixing `src/freehand/`.
4. MC2: `test_windows_integrated_terminal_input_resize_interrupt_and_close` waits for an executed command
   after resize and checks `size-34 92` after that cursor. Interrupt and close checks remain mandatory.
   `test_harness_scripts.py` shares one cleanup process with a fresh task query; the launch observer and fake
   service poll more frequently. `UV_SHIM.run_build` runs the real fixture entry point in the shim process.
   `tests/conftest.py` propagates a worker's final headless failure to the controller.
5. MC2 review: `test_test_workers_resolution_precedence_metrics_argv_and_cache` uses the approved default 8,
   not a regex reading the implementation. `test_duration_history_fails_safe_on_invalid_or_unreadable` directs
   both paths to the same temporary cache: the injected read error must not overwrite real timing history.
   A single selected worker uses serial pytest. Keep Windows-only console setup off POSIX. Timing checks use
   independent expected windows and groups, config errors check the file and outcome rather than English prose,
   and monitor failure tests exercise real stage dispatch. Publish timings only after the monitor succeeds.
   `test_settings_polling_tolerates_concurrent_credential_saves_on_windows` checks the exact per-test home,
   not the location of pytest's chosen base directory relative to the system temporary directory.
6. `test_rest_tail_and_cancel_binding_validation`: the first MC2 Full failed the final PID check after two
   successful cancel responses; the unchanged test passed in isolation. Looking up a numeric PID afterwards
   cannot prove process identity. PID reuse is possible, not established. Check the original worker and child by
   pre-cancel handles on Windows, with zero wait after settlement. Keep the immediate POSIX check. A live handle
   at that point warrants investigation of cancellation, not more retries. The worker fixture publishes both
   marker formats by replacing the destination with a closed sibling file (3/4 panel decision). Existence
   alone did not guarantee a complete PID. Keep the existing waits and revisit only on new failure evidence.
7. `test_duration_order_keeps_worksteal_capacity_and_contracts` checks the order of the supplied collection,
   not the identity of a local variable with its own alias. No production changes follow from these test fixes.
8. `test_expired_handshake_and_pending_request_allow_fresh_request[ready|waiting]` (Fix Now, 4/4): Fast hit
   its 1,800 s timeout at 99%. The active worker's previous request had expired; its fresh request stayed queued.
   The driver thread's exact failure is unknown. If it exits without cancelling, the simulated 0.2 s polls never
   advance wall time, so the handshake cannot expire. Deliver the cancellation at the first wait after registration
   instead of racing publication in another thread. Check the new ID, registration, queued state and operator
   reason. Preserve expiry, unchanged HEAD, no shutdowns, returned ID and cancellation checks. Separate single-flight
   tests exercise concurrency. Revisit on recurrence or a stall with real clocks; do not change shared clocks or
   product deadlines on this evidence.
9. `test_real_snapshot_worker_success_order_pins_and_restart_policy` (Fix Now): a registration poll could
   read the simulated scheduler's `state.json` during its write. Read and update the fixture under the bridge's
   existing `state.lock`. A busy lock defers the poll; an error reading a locked snapshot still fails the test.
   Keep the same request ID in `tasks`, the 15 s deadline and every result assertion. Increasing the timeout
   would not make a partial JSON document valid. Revisit on a missed registration or an unexpected read failure.
   `test_auto_resume_real_cli_and_staged_worker_continue_once_on_new_service` uses the same nonblocking poll:
   a blocking snapshot read could outlast `wait_until`. Keep the same task ID, 15 s deadline and result checks.
10. `test_cursor_parallel_wave_recovers_only_startup_collisions` (Fix Now): Windows Full on 2026-12-28
    reported different prompts for the initial launch and retry (4,057 passed, 55 skipped, 1 failed). The
    temporary traces were gone, so PID reuse in that run is unconfirmed. A PID-only lookup does overwrite
    an earlier trace if Windows reuses the PID of an exited child. Match by the full per-attempt report path,
    check each PID against the attempt and the live group, and consume all five initial and four retry traces
    exactly once. Keep the independent prompt and argument comparisons, output order, healthy launch, logs,
    bindings, parallel gates and deadlines. Revisit on a mismatch with the new keys; investigate the actual
    call and report bindings rather than relaxing the comparisons or increasing timeouts.
11. `test_heartbeat_with_disabled_stage_timeout_lets_slow_stage_complete` (Fix Now): Windows Fast reported
    a live shim PID after the nested run succeeded (4,171 passed, 55 skipped, 1 failed). The PID was gone
    at inspection; reuse in this run is unconfirmed. A PID alone cannot distinguish a surviving process from
    a later occupant. In all three stage timeout and heartbeat tests, record Windows creation times for the
    shim and child and compare on the handle used for the wait. Still require both processes and all heartbeat
    PIDs to exit, with the original deadlines. Surface query errors. Revisit on a surviving matching lifetime
    or a failure to identify the fixture processes; do not extend timeouts or terminate an unrelated process.
12. `test_heartbeat_progress_and_stage_timeout_fails_without_survivors` (Fix Now, 2026-12-29): Windows Full
    on the R.5c accounting branch reported a live heartbeat PID with `created=None` (4,290 passed, 55 skipped,
    1 failed). The PID was gone at inspection; the isolated test and unchanged Full rerun passed. PID reuse in
    that run is unconfirmed. The Windows `uv` launchers for inventory and the stage share the `self-check`
    heartbeat label, but neither was in the shim/child lifetime map. Capture both launchers while live and
    check all four original lifetimes, even if a PID is reused. Require the stage launcher in heartbeat output
    and reject unbound PIDs. Keep the original deadlines and surface query failures. Revisit on a surviving
    matching lifetime or a change to the stage launch protocol, not by extending the wait.
13. `test_integrated_terminal_renders_real_shell_output` (Fix Now, 2026-12-29): after one successful Windows
    browser test, Python failed to acquire the stderr lock at shutdown (exit 3221226505). A delayed traceback
    from a real HTTP handler outlived pytest session finish. This demonstrates the race but does not identify
    the thread in the original crash. In this fixture only, close Chrome first, wake idle SSE writers with ping
    notifications and let the server join its handlers. Do not suppress tracebacks, change deadlines or replace
    the real browser and shell. Four isolated runs and a Full browser run passed. Two pings do not guarantee a
    fixed teardown time. Revisit on another shutdown crash, a stalled close or a change in server lifetime.
14. `test_bash_jobs` shell matrix (Fix Now, 2026-12-30): the fixture probed bare `bash` on Windows, which
    resolved to a WSL launcher even though the runtime and CI selected Git Bash. This skipped five `cwd` cases
    and three existing job cases. Exercise the required Windows shell through the real command path: neither a
    missing shell nor a failed probe should silently remove these cases. Keep the POSIX capability check. Revisit
    if Windows Bash becomes optional in the runtime and local CI.
15. `test_windows_native_shell_reaps_the_command_tree` (Fix Now, 2026-12-30): a Windows PowerShell timeout case
    saw the ready file but opening it failed with `PermissionError`. Visibility of a rename need not imply that
    the publishing handle has closed. The specific source of the denial is unconfirmed. Close the PID file before
    publishing a separate readiness signal. Require two distinct, positive PIDs and check both process handles
    for cancellation and timeout without extending the original deadlines. Revisit if the closed file cannot be
    read or either process survives.

### Test directory lifetime (2026-12-28)

- One Windows Fast comparison on `730ed2d` with temporary timing probes and eight workers had the same 4,113
  JUnit cases and outcomes. Final cleanup took 42.92 s versus 8.32 s with earlier cleanup. The pytest command
  took 457.10 s versus 479.05 s. The control also included a concurrent directory survey, so these measurements
  do not establish an overall speedup or a peak disk saving. Prefer the built-in policy over background cleanup:
  it frees files during the run without leaving work after the stage returns.
- Risk accepted: pytest may reuse a directory name on the same worker and may remove `tmp_path` before a setup
  or teardown failure is reported. A test must finish using its files during its fixture lifetime. No per-test
  directory survives the normal final cleanup. Revisit on a path collision, a lost diagnostic or a repeatable
  regression in runtime or cleanup. Do not weaken checks to accommodate a failure.

### Windows fixture isolation and WebSocket steering (2026-12-29)

- `test_auto_title` (both API variants) and `test_interactive` (fork) included the temporary Freehand home in
  the project. The private Git index contained 407, 407 and 419 home paths respectively, mostly snapshot data.
  With separate project folders it contained none. A sequential diagnostic run of these three cases took 34.30 s
  before isolation and 7.59 s after. This is neither a suite benchmark nor proof of the original timeout cause.
  Use real snapshots and trust the actual project, as in the server session-order test. Keep checks and deadlines.
  Revisit if a turn still times out in an isolated project; do not change user snapshot scope on this evidence.
- A Windows Full run timed out waiting for a steer in the three-segment WebSocket test. A retry consumed the
  next scripted answer. The server's write can precede the client's confirmation of the previous steer. Wait
  for the matching `response.created` at the client as well as the server signal. Keep both steers, all five
  model calls and the next full request. The exact race was not reproduced in isolation. Revisit on another
  missing steer after confirmation rather than relaxing the timeouts or changing retry policy.
- The runtime branch also encountered the older log-lock failures during calibration inventory and a failing
  stage. Use the same Windows launcher handshake as the CI branch for both, retaining the Ruff fixture settings.

## Verification Commands

In PowerShell 7 from worktree root (`G:\GitHub\.worktrees\FreeHand\ci-overhaul`):
```powershell
$env:UV_PROJECT_ENVIRONMENT = Join-Path $PWD '.ci_cache/venv313'
.\ci.ps1 -Fast -SkipLaunch
.\ci.ps1 -SkipLaunch
```
Python 3.12 minimum runtime check when changing `src/freehand/runtime/`:
```bash
uv run --no-project --python 3.12 python -I -S .github/scripts/check_runtime.py
```

## Measured Baselines and Calibration Results

To be filled by root Techlead from raw measured runs (no estimates presented as measurements).

- Pre-overhaul (corpus: 10 Windows test files only, 324 passed / 4 skipped = 328 tests): Fast `-SkipLaunch`
  384,237 ms wall, `test` 382,344 ms; Full 650–809 s with coverage 28.60% (`warn`), `browser` 1 smoke test.
- MC1 full Windows-compatible `core` (corpus: `--suite=core` on Windows, 3,674 nodeids = 3,613 passed + 61
  skipped (`posix_only` + pre-existing platform/env skips); 0 failed):
  - Full `pwsh -NoProfile -File ./ci.ps1 -SkipLaunch -TestWorkers 8`: exit code 0, `status="warn"` (only approved
    C6 Pillow advisory `warn`), `ci.passed=true`, `ci.full_scope=true`, `duration_ms=670770`. Stages:
    `coverage` fresh `ok` **604,945 ms**, **87.88%** line coverage (`lines_percent=87.8783680820115`,
    `test_counts={total: 3674, passed: 3613, skipped: 61, failed: 0}`); `browser` `ok` 21,382 ms (1 real
    terminal Chrome smoke test passed); `security` `warn` 16,576 ms (C6 Pillow exception only, npm passed);
    `build` `ok` 12,364 ms. Note `test` correctly `skip` (`Measured in coverage stage`).
  - Fast `pwsh -NoProfile -File ./ci.ps1 -Fast -SkipLaunch -TestWorkers 8`: exit code 0, `status="ok"`,
    `ci.passed=true`, `ci.full_scope=false`, `duration_ms=593157`, `test` fresh `ok` **563,858 ms**
    (3,613 passed / 61 skipped). Immediate identical Fast rerun: `status="ok"`, `duration_ms=2170`, `test`
    `cached` (15 ms) via `test-fast` stamp — Fast/Full stamps separated cleanly.
  - Do NOT compare MC1 3,674-test wall time against pre-overhaul 328-test wall time as an optimization ratio:
    corpus grew **11.2x** in executed tests. MC2b must use the same then-current Windows `core` at every point,
    not the historical MC1 totals (which include repeated collection skips across shards).
  - Triage of MC1 pre-commit QG incidents (all closed, no assertions/timeouts loosened):
    - 3-shard default `Full` during external machine load (Architect later confirmed another project loading
      PC) failed `coverage` at 1,445 s with 4 timeout failures (`test_ci` 30 s nested collect timeout,
      `test_auto_title` 5 s turn timeout, 2 `test_interactive` turn timeouts); all 4 passed unmodified on
      unchanged bytes in isolation (`4 passed in 74.91s`). Contained for MC1 by clean 8-worker QG runs on calm
      host (all green); mandatory structural resolution in MC2 (xdist `worksteal` + duration scheduling +
      harness speedups) with acceptance criterion that default-profile `ci.ps1` without `-TestWorkers` flag
      passes green on this host.
    - `browser` failed with `Chrome did not write DevToolsActivePort` even on calm machine: root-caused to
      Chrome auto-update to `159.0.8154.109` refusing DevTools port when `USERPROFILE` is a temp directory
      (set by `isolated_home`). Fixed in test helper `tests/test_web_e2e.py` `CDPPage.__init__` (child Chrome
      `env` gets original `USERPROFILE` on Windows; `HOME`/`FREEHAND_HOME` stay temp, `--user-data-dir` fresh
      temp). Verified by `browser` `ok` (21.4 s) and passing E2E browser tests.
    - Review finding `MC1-03` (`CHANGES_REQUIRED` round 4 -> fixed round 5 `PASS`): `symlink_or_skip` used
      `exc.winerror` directly, which is absent on POSIX `OSError` under monkeypatched `sys.platform`.
      Changed to `getattr(exc, "winerror", None)` in `tests/conftest.py` (no test assertion edits).
- MC2 infrastructure and two Windows product fixes: implemented and verified with managed Windows core tests.
  - Initial Fast before review fixes: 3,633 passed, 54 skipped, 0 failed; 8 default workers, `--dist worksteal`.
    Immediate replay: `test` cached. These are functional results only. Final gates on the commit tree include
    Fast and replay, Full (measured core once, `coverage combine/json/report`, browser, security and build),
    distinct `test-fast` and `coverage` stamps, and the isolated Python 3.12 runtime import check.
  - `api/http.py`: rejected POSTs send JSON before a bounded drain. Socket tests verify 403/413 with late
    body bytes, clean EOF, no ticket issuance on rejection and a working subsequent valid POST.
  - `runtime/auth.py`: serialize Windows file access within a store and retry transient read denial within a
    bounded interval. Tests exercise concurrent atomic saves, active-account reads and real settings polling.
  - Review decision (3/4): report the temporary worker default as such without changing the selection algorithm
    or the metrics schema. An initial test wrote synthetic samples into the checkout cache instead of the
    temporary test cache. After isolation, all 3,686 timed items gained a second sample on the next fresh Fast;
    replay left both the sample file and the `test-fast` stamp unchanged.
- MC2 follow-up (2026-12-27): `7a011ca` defers unused imports in the external test shims. Single Windows
  `-Fast -SkipLaunch -NoCache -TestWorkers 8` observations before and after: `test` 527,982 → 494,289 ms,
  profile 552,525 → 508,491 ms, queue wait 0 → 26,422 ms (separate); both 3,986 passed / 55 skipped. Not a
  calibration pair: different trees, one run each, no JUnit identity proof. No worker or ordering decision.
- **Fixed — Windows auth read race:** `test_settings_polling_tolerates_concurrent_credential_saves_on_windows`
  recurred in eight-worker Full CI (poll 129, 101 writes, `writer_done=False`, `present=False`,
  `payload_home_ok=True`, `env_home_ok=True`, `file_exists=False`). A WinAPI probe on Windows 11 confirmed that
  concurrent `CreateFileW` racing against `MoveFileExW(..., MOVEFILE_REPLACE_EXISTING)` transiently returns
  `ERROR_FILE_NOT_FOUND` (2) as well as access/sharing denials, while `Store._io_lock` was per-instance and
  `/api/settings` created a new `Store` per request. Fixed in `src/freehand/runtime/auth.py` with a weak-valued
  per-path `RLock` registry on Windows plus bounded retry on `FileNotFoundError` when a matching
  `.auth.json.<32-hex>.tmp` staging file is present (at most one immediate zero-sleep retry otherwise, preserving
  zero sleep on an empty home). Keep the existing assertions and load; do not relax the test.
- **Fixed — Windows stage-log teardown race:** `test_heartbeat_progress_and_stage_timeout_fails_without_survivors`
  failed in eight-worker Full CI when `.ci_cache/logs/self-check_last.log` was absent after stage timeout.
  `Write-StageLog` in `tools/ci/build.ps1` read redirected `.out`/`.err` with `FileShare.Read` (`ReadAllText`),
  throwing a sharing violation while descendants killed asynchronously by `taskkill /T /F` briefly held inherited
  handles, and the outer catch swallowed the error before writing the log. Fixed in `tools/ci/build.ps1` with
  shared-read `FileShare.ReadWrite | FileShare.Delete` + bounded retry (`Read-CiSharedText`), strict happy-path
  checks (preserving trusted-stamp and calibration-evidence integrity), and `-AllowPartial` + isolated `try/catch`
  on failure paths (`Invoke-CiStage` and calibration `inventory` catch) so logs and `report.json` are preserved.
- **Fix Now — Windows daemon state:** the 2026-12-27 Fast run on the working tree based on `5037b04` had
  3,985 passes, 55 skips and one `PermissionError` (`errno=13`) reading `web.json` during shutdown in
  `test_background_server_records_mode_and_reuses_only_matching_requests`. The holder and native error are unknown.
  The same read is used to decide whether to reuse a server. Retry only transient Windows access denials on
  read and PID-checked removal, for at most one second per operation. Surface persistent errors: treating one
  as a missing file could launch a duplicate. A second lock could deadlock cleanup. Stop and investigate any
  recurrence on the fixed path; do not relax the test or launch deadline.
- Windows fixture costs and reliability (2026-12-29, based on `ba39a21`, eight workers, Fast with `-NoCache`):
  - The control failed after 603,798 ms (`test` 581,749 ms; 4,224 passed, 55 skipped, one failed). The helper
    in `test_unreadable_failure_stage_output_writes_partial_log_and_report` was no longer alive at the check.
    Its stdout owner waited for the helper to deny reads, but the owner's own read access prevented that open.
    In a direct Windows probe the open failed 32/32 times before stdout closed and succeeded 32/32 afterwards.
  - Reuse one unlinked Git template per pytest worker and immutable Desktop stub bytes per mode. Each case keeps
    its own repository copy, real linked worktree, processes and receipts. Fast: 566,711 ms (`test` 541,706 ms).
  - For the deny-read scenarios, finish draining the child, release the launcher's stdout, then acknowledge the
    helper's actual lock before launcher exit. Only the test `uv.exe` targets x86: on this Windows x64 host the
    .NET Framework AnyCPU and x64 launchers kept another stdout handle in 16/16 probes each; x86 did not in
    16/16. Revisit on another runtime or a recurring failure, not by relaxing the timeouts or assertions.
    Fast after both changes: 636,773 ms (`test` 619,178 ms). Both green runs had 4,225 passes and 55 skips.
  - No overall speedup follows from these single runs on different trees. They are not calibration samples.
- MC2b: **not calibrated**. Keep `8` / `ordering=False` / `1.5 GiB` provisionally. Shared CIQD admission is
  available. Use the [comparison driver](docs/ci.md#comparing-windows-test-runners) on one clean, verified
  integration commit, not a different test population on the development branch. Keep calibration results separate
  from ordinary CI checks and fixture timings.
- MC5 Linux worker and overlap calibration series: `<record here>`.

## Checklist

- [x] Advisor panel (3 valid votes, TARGETED_FIX consensus) and binding spec written.
- [x] MC1 Standard: Windows `core`, 2 Windows product fixes, POSIX gating, Variant B′, separate stamps (`dd3e52e`).
- [x] MC2 Standard: xdist, coverage, duration history, worker config, speedups and Windows HTTP/auth fixes.
- [ ] MC2b after shared CIQD integration: `+5%` worker and duration-ordering experiments; publish measured defaults.
- [ ] MC3 Standard: per-checkout CI queue mutex and `-UltraFast` with `-Run*` flags.
- [ ] MC4 Standard: `test_impact` selective `-Fast` and shadow selection audit.
- [ ] MC5 Standard: `linux-posix` Docker stage and Linux/overlap calibration.
- [ ] MC6 (separate `[route: no-openai]` file, `safe` routes only): workspace write isolation and C6 verification.
