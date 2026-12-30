# Requesting a Windows update from a Freehand session

An explicit request to update FreeHand (for example, “выполните обновление”), `/update-freehand` or the
compatible alias `/merge-to-dev` authorizes one update without a second prompt for a SHA. Unless the operator
specifies a narrower scope, gather all eligible accumulated development changes under the
[update rules](../.agents/skills/update-freehand/SKILL.md). A request to merge without installation stops at the
checked candidate. Finishing development alone is not approval.

The foreground command hands the request to Task Scheduler and returns. Finish the current turn and let the
independent worker wait for idle.
Do not wait for completion inside the requesting turn, a standalone Web server or an integrated terminal.

## First installation and external recovery

The operator performs the first rollout — and any emergency recovery when FreeHand cannot run — **outside Freehand
while idle**. Close all sessions, jobs, terminals, standalone servers, Desktop and the old daemon before advancing
the primary checkout on `dev`. Verify clean status on `dev`, merge only verified eligible branches (`--ff-only` or
checked `--no-ff`), confirm `pwsh -NoProfile -File .\run.ps1 status`, then run a full `.\run.ps1 update` and
verify the installation. If `run.ps1 update` exits with code `2` (`Busy`), do not kill FreeHand processes; wait
for idle and retry. Omitting the action also means immediate update. Use `.\run.ps1 status` for the ordinary
read-only installation report.

Local builds (`npm run app` and `npm run dist`) run `node scripts/ensure-deps.js` before bundling the CLI.
The script compares the root lockfile, npm's hidden lockfile and installed package versions, running
`npm ci --include=dev` only when they disagree or an installed package is missing or mismatched. A clean tree
never invokes npm, and the script neither reads nor writes CI stamps or other persistent markers.

A full build stamps the installed Desktop shell, app and bundled daemon with their hashes and admission protocol.
A missing or mismatched stamp requires manual repair. An older running server cannot accept a handoff shutdown.
Keep the machine signed in. The demand-only task runs in the same interactive Windows session at limited privilege.
It needs PowerShell 7, Git, uv, the normal Desktop build tools and a standalone Python 3.12+ with a sibling
`pythonw.exe`. These must be accessible to Task Scheduler independently of the requesting shell. The default Desktop
location is `%LOCALAPPDATA%\Programs\freehand-desktop`. Use the existing editable `freehand-ai` uv tool bound
to the primary checkout. Harness overrides, alternate Desktop launchers and custom tool options are unsupported.
The scheduler must resolve the same user profile, Freehand home, tool and installation. It receives no copied
shell environment, credentials, session files or command text.

## Approve and request

1. Integrate and resolve conflicts in the registered `integration/next` worktree. Leave both checkouts clean,
   including untracked files. Keep the integration worktree in place until the request finishes.
2. In that worktree, record `git rev-parse HEAD` and `git rev-parse HEAD^{tree}` (quote `'HEAD^{tree}'` in PowerShell).
   Run the required final checks on those exact inputs. Verify the checked commit, tree and clean status again.
   The agent pins the full 40-digit SHA; the operator does not need to supply or confirm it. If the candidate
   changes, verify its scope and rerun checks before requesting installation. Never rely on a stale CI report.
   `-Reviewed` attests that the operator requested the update and this exact candidate passed the checks.
3. From the primary `dev` checkout use PowerShell 7. Replace the placeholders with the checked SHA and returned ID.

```powershell
.\run.ps1 request-update -Target <full-reviewed-commit-sha> -Reviewed
.\run.ps1 update-status
.\run.ps1 update-status -Id <request-id>
.\run.ps1 cancel-update -Id <request-id>
```

Only issue the last command to withdraw a request. Handoff rejects `-Force`, `-SkipBuild`, `-NoRestart` and
`-DryRun`. It never registers an automatic update at logon. A successful request prints `ID` and `STATUS=waiting`
after the independent worker confirms its bindings. A second live request is refused. The launch handshake
expires in 60 seconds (`queued` or `ready`). Once accepted, a request waits for idle without a time limit.
Changes to the system clock do not expire it. Cancel by ID if you no longer want the update. Keep both worktrees
and the installation unchanged until the worker finishes.

The update that first installs unlimited waiting still uses the previously installed worker and its 30-minute
idle deadline. Existing requests keep their recorded deadlines. Unlimited waiting applies to subsequent requests.

## Continue the requesting conversation (optional)

An agent running a command in an open Desktop conversation can request one visible follow-up in **that same
conversation**. Use this command **instead of** the ordinary request above. The same authorization and commit
checks apply. Return the request ID and finish the turn normally; do not wait inside the session.

```powershell
.\run.ps1 request-update -Target <full-reviewed-commit-sha> -Reviewed -AutoResume
```

The worker is copied from the currently installed checkout **before** promotion. Install support for this option
with an ordinary update first. Both the worker and the receiving Desktop service must support the protocol.
A standalone CLI or Web server cannot request this follow-up. The worker never starts a headless agent.
Without the switch the worker does not request a turn, even after a successful restart.

- **Success:** after verifying the installation, restarting Desktop, checking its service and recording `succeeded`,
  the worker asks the agent to continue the original task. This is a new turn, not a replay of the previous command.
- **Failure of an accepted request:** if a working installation can be verified, the agent receives a notice with
  the request ID, target, phase, reason code, running version and checked HEAD. It is asked to report the failure,
  not to retry the update. The update remains `failed` even if the agent starts successfully.
- **No follow-up:** a rejected request, cancellation, expiry or interrupted worker does not trigger a turn.
  Checking status, manually reopening Desktop or repairing the installation later cannot replay it.

Before replacement, the worker can use the same verified, still-running Desktop and service if the editor
confirmed the current draft save and shutdown has not been sent or was explicitly refused.
If it confirmed both exited and the fast-forward never changed the checkout,
`-AutoResume` permits **one** attempt to reopen the previously open Desktop. This requires the clean original
`dev` at `BASE`, the unchanged installation, no pending replacement, no running owner and the same current request.
If only restart verification failed after a fully checked installation, the worker can use the already launched
instance only if it can verify that specific PID, the new installation, service and checkout. A new Desktop must
match the request's launch ID and process creation time, not just the executable name or PID. The worker never
tries a second launch. An ambiguous shutdown, mixed installation or failed build, sync or copy requires manual recovery.

The request binds the installation, session and initiating turn. The service must confirm normal completion of
that turn. A failure while checking for idle allows up to ten seconds for this confirmation. An interrupted turn,
new user input (even a completed turn), queued work, a busy session, an untrusted project or a saved draft can
prevent the follow-up. Restoring files through the conversation also revokes a pending follow-up, even without
rewinding its messages. The service checks the conversation again under its writer lease. It never accepts trust,
sends a draft, steers a running turn or queues the automatic message. Active sessions still block replacement;
this option neither pauses them nor transfers in-flight commands.

`update-status` reports `RESUME_STATUS` and `RESUME_REASON` separately for this option. `pending`, `reopening`
and `ready` are preparation states. `started` confirms acceptance of the new message, not completion of the task.
`skipped` means the worker could not start it. The service records `claimed` **before** starting a turn; if it
remains `claimed` with `unconfirmed`, the acknowledgement was not established. Check the conversation before
continuing manually. There is no automatic second attempt, including after a crash or a lost response.

## Progress and recovery

`update-status` defaults to the latest request. Read `STATUS`, `PHASE`, `REASON`, `BASE`, `TARGET`, `TREE`, `HEAD`
and, once stop is authorized, `WAS_RUNNING`. `EXPIRES` (Unix seconds) appears only for a numeric deadline.
Acceptance sets `expires` to `null` in `state.json` when switching to `waiting`, so the CLI omits `EXPIRES`.
The request directory under
`%USERPROFILE%\.freehand-update\<request-id>` contains the staged worker and atomic `state.json`. Keep it
available throughout the operation. If a partial checkout prevents running the wrapper, inspect that file
and verify the actual branch, HEAD, tree and working status directly. After a crash the last recorded HEAD
can predate the failed operation. A status check detects a lost worker by its OS lock and refreshes that HEAD.

| Status | Operator action |
| --- | --- |
| `queued`, `ready`, `waiting` | Wait outside the turn or cancel by ID. Repeating cancellation is safe. |
| `applying` | Cancellation is closed. Leave the worker running through stop, FF, build, sync, install and restart. |
| `cancelled`, `expired` | No stop was authorized. Recheck the release before making a fresh request. |
| `failed`, `interrupted` | Inspect the phase and actual state before choosing the recovery below. |
| `succeeded` | The worker verified the pinned tree and installation, and restarted a previously open Desktop. |

The worker waits for CLI and standalone Web lifetimes, session leases, jobs, queued turns, shell commands,
Keep-Alive, cache probes and integrated terminals. Close standalone servers and integrated terminals normally.

When Desktop is open, the worker first asks that instance to prepare while the service still accepts draft saves.
`waiting` with `REASON=desktop-busy` leaves the window usable. Finish the send or dismiss its folder trust
question, let attachments load, resolve any failed attachments and close open dialogs. The worker retries while
Desktop is busy unless you cancel. This preparation never answers a trust question, sends a message or replaces a draft.
An idle window briefly pauses input while it saves drafts and confirms readiness. Desktop verifies the daemon
PID and must confirm the same attempt again after admission closes. A service restart cannot overlap this pause.

The first reply has 20 seconds and the second has 5 seconds. The worker rejects the entire exchange after
90 seconds. A missing or late reply, a failed save (`desktop-unsaved`) or a lost confirmation blocks promotion.
Check draft storage and the actual service state before requesting a retry. Cancellation, contention or a
shutdown refusal releases the pause. If the worker exits, Windows removes its temporary request and Desktop
restores input independently of the renderer. A stalled worker cannot keep input paused beyond two minutes.
An older shell that cannot confirm readiness requires the manual rollout. With no open Desktop the worker
performs the service and lease checks directly.

During the final recheck and replacement, new CLI launches exit with 75, new Desktop launches exit quietly
and Web operations including Reload can return HTTP 409. A page already loading can still retrieve its saved
drafts. Retry refused operations after the update.
A busy shutdown refusal preserves the service. An ambiguous owner, unbound service, bad response or exit timeout
prevents promotion. The worker never kills a stalled service.

Windows CLI startup checks admission before loading the runtime. A process started before replacement finished
also exits with 75 if it reaches that check late. After an interrupted replacement, the first launch may record
the installation change and exit with 75. Follow the recovery steps below before retrying. The exact `--version`
probe remains available to both installers. Windows itself can refuse to load a launcher during replacement.

The worker stops the identified service and asks the matching Desktop process to quit. Process enumeration retries
brief transient Windows WMI lookup failures during process teardown or startup while still failing closed immediately
on confirmed owner or session mismatches, and stop waits for exiting Electron child processes even if the main app
exits first. It verifies exit and rechecks the installation and release before `git merge --ff-only` with the approved
SHA. It checks HEAD and tree,
builds Desktop, refreshes and verifies the editable tool and launcher, copies and verifies the app, then releases
admission. A previously open Desktop is launched separately and verified by PID, ping and overview. A daemon
without an open Desktop stays stopped. A new CLI launch or Web request can resume after the installation check.

- **Before FF**, confirm that `dev` still points at `BASE` and is clean. If you requested `-AutoResume`, check the
  recovery result above first. Resolve the blocker, reopen Desktop manually if needed, recheck the candidate
  and make a fresh approved request. There is no automatic retry.
- **At or after FF**, check the actual checkout first. If it is inconsistent, preserve local work and repair it
  manually. If HEAD and tree match the approved release, keep clients idle and complete a normal full
  `.\run.ps1 update` outside Freehand. Repair a broken uv tool or launcher first. If only restart failed,
  verify the installed files and start Desktop manually. Do not issue a second promotion for the same HEAD.
- A stopped worker leaves no permanent admission lock. The task definition is removed on startup. If Windows
  interrupted dispatch before startup, check for the exact demand-only `Freehand-Update-<request-id>` task.
  After confirming the request is terminal and the task belongs to this user and staged worker, the operator
  can remove that definition. Never manually start it or delete lock files to bypass a running worker.

The worker performs no rollback, reset, stash, worktree cleanup, push or tag. Approval covers only this request.
