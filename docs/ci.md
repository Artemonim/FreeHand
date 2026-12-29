# CI: fast feedback, complete checks

The normal entry point is [CI](../.github/workflows/ci.yml). It runs for every PR and every push to `main`.
The release workflows reuse it **on the release commit**, not on an unrelated green revision of `main`.

```text
change scope ──┐
quick checks ──┴─► core + browser + runtime/install/dependencies ──► CI result
```

## What runs

| Check | Coverage |
| --- | --- |
| Quick checks | Python/JS/workflow syntax, CI contracts, documentation assets, wheel and sdist builds; runs once |
| Core | Non-browser tests (backend + Node contracts): Linux/macOS × Python 3.12/3.14, 3 parallel shards per runner |
| Browser | Chrome-required journeys and UI interactions: Linux/macOS × three shards, on Python 3.12 |
| Runtime / install / dependencies | Isolated 3.12 imports, Harbor, installer and desktop checks |
| CI result | Always runs; verifies that every applicable job succeeded and writes a readable summary |

The Linux runtime job also runs `FREEHAND_HARBOR_DOCKER=1 uv run --locked --extra dev pytest -q tests/test_harbor.py`.
It needs Docker and network access for the Python 3.11 image, uv and the initial interpreter installation. It then
repeats setup and launches the agent without a network. Ordinary pytest runs do not pull images or install Python.

Core and browser are disjoint test sets. The default `pytest -q` still runs their union. CI does not retry failed
tests automatically, turn errors into warnings, or accept a missing browser. JUnit results and the 20 slowest test
phases are recorded; a test stalled for two minutes dumps thread stacks. Browser failures also retain screenshots
and bounded diagnostic state. Artifact names include
the platform and shard so that results cannot overwrite one another.

A small allowlist of root documentation and files under `docs/` takes the quick path. A source change mixed with
docs, an unknown file type, a missing diff base, or any release caller takes the full path. Renaming a source file
into documentation is still a source change. We do **not** skip the workflow with `paths-ignore`: every PR gets a
final check, including docs-only PRs.

Superseded PR runs and ordinary `main` runs are cancelled. Release callers have separate concurrency groups and are
not cancelled by ordinary CI runs. Desktop packaging relies on the shared source checks instead of running the full
suite again on all three packaging runners; native dependency and built-binary smoke checks remain in place.

## Required-check migration

Configure branch protection/rulesets to require **`CI result`**, rather than individual matrix job names. Do this
when adopting the workflow: the former `test (...)` and `ui` job names no longer exist, and platform jobs are
intentionally skipped for documentation-only PRs. Workflow files cannot change the repository's ruleset for you.

The result gate only accepts skipped platform jobs after a successful documentation-only classification. A failure,
cancellation, missing scope output or missing job result cannot pass the gate. Releases never use the docs exception.

## Local CI and the Windows queue

Run [ci.ps1](../ci.ps1) from the checkout you want to test, using PowerShell 7. On Windows, install the CIQD
client (`ciq.exe` on `PATH`) and configure access to the local `ciqd` service. Run `ciq doctor` from the same
shell to check connectivity. The client is a machine tool, not a FreeHand Python dependency.

```powershell
# Prepare the CI environment once per worktree.
$env:UV_PROJECT_ENVIRONMENT = Join-Path $PWD '.ci_cache/venv313'
uv sync --locked --extra dev --group ci --python 3.13

.\ci.ps1 -Fast -SkipLaunch   # Default for development, including ordinary commits and merges
.\ci.ps1 -SkipLaunch         # Full checks, including browser, audits and packaging
```

Use the [project rules](../AGENTS.md#commands) to choose the profile. Fast runs the core tests without coverage.
It does not replace Full for changes to Desktop, dependencies or lockfiles, or when a skipped stage is needed.
A passing Fast report can satisfy the [commit hook](#local-git-hooks) but has `ci.full_scope=false`. Before an
[update](update-handoff.md#approve-and-request), run Full on the clean, committed candidate and verify
`ci.passed=true`, `ci.full_scope=true`, `ci.dirty=false` and the exact `ci.head`.

On Windows, `ci.ps1` checks arguments, local configuration and the interpreter before requesting a slot.
Use `ciq status --json` in another shell to see `freehand` waiting or running with label `Fast` or `Full` and the
current worktree root. CI starts only after admission. The slot covers the whole run, including the isolated
CLI smoke test if you omit `-SkipLaunch`. A missing client returns 1. Queue failures propagate the client's
exit code (including 120–130); there is no unqueued retry. A failure before admission leaves any previous
`.ci_cache/report.json` in place.

The report records this run's wait in `metrics.queue_wait_ms`, even on a cache hit. `duration_ms` and stage
timeouts exclude queueing. Compare with `ciq history --days 1` for recent activity. Linux and macOS run the
build script directly and omit the wait metric. The Desktop helper `run.ps1` and direct `pytest` invocations
do not request a slot. To diagnose `tests/test_local_ci.py` with `pytest` directly on Windows, first run
`.\.ci_cache\venv313\Scripts\Activate.ps1` so the launch check finds the matching `freehand.exe` on `PATH`.
The Windows queue integration test uses a temporary `ciqd --test-instance` with its own profile when both
executables are available; it never uses the workstation service.

## Local Git hooks

Run local CI in the worktree where you plan to commit. Before its first stage, the runner sets the repository's
local `core.hooksPath` to `.githooks` if the hook is present and the local setting is empty or `.git/hooks`.
It skips setup when `GIT_DIR` is set. A custom local path is preserved. To keep a global hooks directory,
set it locally before running CI and arrange to call [pre-commit](../.githooks/pre-commit) there.
Linked worktrees share the local setting. Check the active hook with `git hook list pre-commit` on Git 2.55.

After the initial commit, the hook requires a passing `.ci_cache/report.json` for the current `HEAD`.
`ci.tested_content_fingerprint` records paths and Git blob IDs at inventory time. Both the working files and
Git's proposed commit must match that snapshot. This includes non-ignored untracked inputs, but not submodules,
`.gitmodules`, `.ci_cache`, `.enforcer` or `.ci.local.json`. Stage `*.sh` files and hooks with LF endings.
If the hook blocks a commit, check both `git diff` and `git diff --cached`. Separate unrelated work rather than
staging it just to pass. Rerun `./ci.ps1 -Fast -SkipLaunch` on the intended files; use Full when required.
This guards against mistakes in a local checkout, not deliberate edits to reports or bypassing hooks.

Automatic push is a separate, machine-local choice. CI never enables it. On Git 2.55 the operator can use a
local `includeIf` for `onbranch:dev` pointing to `autopush.config` beside the repository's Git config. The local
`hook.freehand-autopush` has event `post-commit` and command
`git push --no-follow-tags --recurse-submodules=no origin HEAD`. Verify the destination and the CI hook first.
Check `git hook list post-commit` on `dev` and on a development branch. Do not publish `integration/next` or
feature branches this way. A fast-forward does not trigger `post-commit`; a failed push leaves the commit local.

## Comparing Windows test runners

Use the optional calibration driver from a clean Windows checkout with the local CI environment and CIQD set up
as above. It runs the entire Windows core suite many times. **A comparison does not count as a passing CI run**
and does not set a new worker default. For a routine check, use `ci.ps1` instead.

```powershell
& .\.ci_cache\venv313\Scripts\python.exe -B tools/ci/calibrate.py start
# After reviewing a completed comparison, substitute the series ID printed by the driver.
& .\.ci_cache\venv313\Scripts\python.exe -B tools/ci/calibrate.py next <series-id>
```

Each invocation measures one pair. `start` compares eight shards with eight xdist workers. The first successful
xdist warmup provides the duration history and test population for the series. Each `next` compares adjacent
worker counts, starting at 3 versus 6, then compares duration ordering off and on at the chosen count. Every
attempt gets its own queue slot. Only the `test` stage time enters the comparison, not queueing or host checks.
A worker increase needs a median speed ratio of at least 1.05. See the
[measurement protocol](../CI_TODO.md#experimental-calibration-protocol--5-rule) for sampling and stop rules.

Inspect `.ci_cache/mc2b/<series-id>/summary.json` and `results.jsonl`. Each row points to its evidence directory.
The series uses its own bytecode cache. Its reports, logs and history are separate from normal CI. Keep the
checkout, lockfile, tools, frozen history and evidence unchanged across comparisons.

- `ready`: inspect the result before the next pair. `review`: xdist missed the initial threshold. Only after
  reviewing that result, `next <series-id> --allow-slower-xdist` can continue the experiment. This does not turn
  the missed threshold into a pass.
- `complete`: the series is finished. `aborted`: inspect the recorded reason and failed or contaminated attempts.
  Resolve the cause and use `start` for a fresh series. Incomplete attempts cannot be resumed with `next`.
- The driver preserves CIQD client failures. A successful command means a comparison finished, not that the
  faster configuration met the threshold. Never invoke the internal `-Calibration` stage directly for measurements.

## Reproduce locally

```sh
uv sync --locked --extra dev
uv run ruff check --quiet src tests .github/scripts
uv run pytest -q                                  # everything, as before
uv run pytest -q --suite=core --durations=20       # no Chrome needed
uv run pytest -q --suite=browser --require-browser --shard=2/3 --durations=20
uv run pytest -q tests/test_ci.py tests/test_release_workflows.py
```

All test functions and fixtures constructing a `CDPPage` request the shared `chrome_binary` fixture. Tests depending
on it are classified as browser tests automatically, including imported, renamed and nested page fixtures. A regression
test enforces this dependency so reusing a fixture cannot silently send browser work to a job without Chrome or fonts.
An explicit `browser` marker is also supported. Sharding hashes the full pytest node ID with SHA-256, not Python's
randomized `hash()`. Collection tests verify that the two suites cover every test exactly once, imported browser
fixtures stay in the browser suite, and shards cover that suite without overlap. Run the same shard number/count to
reproduce a CI failure; no parallel-test plugin is needed.

## Reading a red check

Browser jobs first restore Chrome's `.app` bundle on macOS and check that its renderer responds. An invalid browser
installation fails immediately at that step, rather than timing out once per test. Startup failures also close the
browser and its temporary profile. `--version` alone is not enough: Chrome can print its version while unable to render.

Start with the **CI result** job summary, then open the failed job's test output and artifacts. Do not infer the cause
from a red badge alone:

- A test assertion needs investigation; a passing rerun is evidence of instability, not proof of a fix.
- Browser startup or communication errors need the failure diagnostics and runner timings. Do not solve them by
  disabling assertions or endlessly increasing waits.
- A failed npm audit is a dependency issue. Do not omit build dependencies or run `npm audit fix --force` blindly.
  Accept an advisory in `.github/scripts/npm_audit.py` only after confirming that the installed code is unaffected
  (see `docs/releasing.md`).
- A green shared CI followed by a red publishing job is a **release** failure. PyPI `invalid-publisher` requires the
  maintainer to configure the matching trusted publisher/environment in PyPI. Linux deb packaging requires valid
  package homepage and maintainer metadata. Neither is fixed by rerunning the test suite.

Compare actual job and queue timings after rollout before promising a wall-clock target. The workflow reduces
repeated work and splits browser tests; runner availability and the slowest shard still determine elapsed time.
