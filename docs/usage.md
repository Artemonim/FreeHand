# Usage

## Commands

```bash
freehand login            # Continue with ChatGPT: requests count toward your ChatGPT plan (Plus or Pro)
freehand login openai     # alternative: save an OpenAI API key at the hidden prompt
freehand status           # which credentials are there
cd your/project
freehand                  # interactive session in this directory
freehand -c               # continue the last session here (--resume to pick one)
freehand -p "fix the failing test"   # headless: activity on stderr, the final summary on stdout
freehand -p "..." --json  # headless with one JSON event per line on stdout
freehand -c -p "and now the tests"   # headless: the next message of the last session here (--resume ID for another)
git diff | freehand -p -  # headless: the task is read from standard input
freehand check            # a few small live requests that confirm the sign-in works end to end
freehand --provider openai-chat --api-base http://localhost:8000/v1 --model local-model
freehand models           # the models you can use (--provider for another provider's, --sync to refresh catalog)
freehand skills           # the skills a session here is told about
freehand acp              # ACP v1 over stdio for editors and other clients (see acp.md)
freehand web              # the same sessions in a browser window (see below)
freehand mcp              # MCP servers: list, add (--persistent for long-lived stdio), remove (see below)
freehand sessions         # list (--all), `sessions export <id> [-o page.html]`, `sessions rm <id>`
freehand stats            # token use over the last 7 days, next to Codex and Claude Code from their local logs
freehand doctor           # offline environment and security self-check (no API calls)
freehand gc               # reclaim disk space under ~/.freehand (--days 30, --dry-run)
freehand update           # upgrade with whichever tool installed Freehand
```

The default OpenAI connection uses ChatGPT OAuth when available. Otherwise it uses `OPENAI_API_KEY` or the
key saved with `freehand login openai`. Use `/login` to sign in during an interactive session.

In Web and Desktop, choosing **Sign in with ChatGPT** again while a sign-in is pending reuses that
attempt. You can finish it in the browser tab you already opened. Once the browser returns, the link
disappears while Freehand finishes signing in. After success, failure or timeout, the next request starts
a fresh sign-in.

For ChatGPT, the browser returns to a listener on `127.0.0.1`. Freehand tries port `1455` first and asks
the OS for a free port if it is occupied.

## Native Windows

Install [Git for Windows](https://gitforwindows.org/) and use native Windows Python 3.12 or later. From a checkout
of the fork, install the package in your Windows Python environment and check the detected Bash path.

```powershell
python -m pip install .
python -m freehand doctor
```

Start `freehand` from Command Prompt, Windows PowerShell 5.1, PowerShell 7, or Git Bash. The agent uses Git Bash by
default. Freehand searches for Git for Windows on `PATH` and in its standard install directories, then tries MSYS2
on `PATH` and under the system drive's `msys64` directory. As a third choice, it recognizes the published win-bash
1.1 distribution on `PATH` (the shell reports version 0.8.5). To choose an installation, set `FREEHAND_BASH` to
the full path of its `bash.exe`. win-bash uses legacy Bash syntax and Windows drive-letter paths. Workspace Git
operations use Git for Windows.

To start a session using a native command tool, pass `--command-shell pwsh` for PowerShell 7,
`--command-shell powershell` for Windows PowerShell 5.1, or `--command-shell cmd` for CMD.
This choice is saved in the session and used on resume. Set `"command_shell"` in your Freehand settings to
select it for new sessions, including from the Web interface. CMD uses batch syntax, including `%%` for
`FOR` variables and `exit /b` when setting a command's exit status.

Set `OPENAI_API_KEY` to use the OpenAI API.
For an authenticated Chat Completions endpoint, set the variable passed to `--api-key-env`. For example, with
a local Chat Completions endpoint and the model it serves, use the following commands.

```powershell
python -m freehand -p "Summarize this directory"
python -m freehand -p "Summarize this directory" --provider openai-chat `
    --api-base http://127.0.0.1:8080/v1 --model local
```

Redirected standard input and output use UTF-8. In Windows PowerShell 5.1, set `$OutputEncoding` when sending
non-ASCII text through the pipeline to `-p -`.

```powershell
$savedEncoding = $OutputEncoding
try {
    $OutputEncoding = [System.Text.UTF8Encoding]::new($false)
    Get-Content -Raw -Encoding UTF8 .\task.txt | python -m freehand -p - --json
} finally {
    $OutputEncoding = $savedEncoding
}
```

Run `python -m freehand` from a terminal for an interactive session. Add `--resume SESSION_ID` to reopen a session
or use `--continue -p TASK` to send another message from a script.
Use `python -m freehand login` to sign in or save an API key. `python -m freehand web` opens the local browser
interface, and `python -m freehand web --background` starts or reuses its background server.

On Windows, `!command` and configured hooks use Git Bash. The Web interface opens a Git Bash session in its integrated
terminal using Windows ConPTY. Windows supports HTTP and stdio MCP servers, including persistent stdio. For a stdio
server, configure its Windows executable and arguments directly, such as `node.exe server.js` or `python.exe server.py`.

## Providers

| Provider | Flag | Credentials |
|---|---|---|
| OpenAI Responses (default) | none | `freehand login` (ChatGPT plan), `freehand login openai` or `OPENAI_API_KEY` |
| OpenRouter | `--provider openai-chat` | `freehand login openrouter` or `OPENROUTER_API_KEY` |
| Kimi Coding | `--provider openai-chat` | `freehand login kimi-coding` or `KIMI_CODE_API_KEY` |
| Local Chat Completions | `--provider openai-chat` | Optional `--api-key-env NAME` or no key |

For a preset, use `freehand login openrouter --default` or `freehand login kimi-coding --default` to set the
endpoint and model for new sessions. To select a service for one run, specify the endpoint and model too.
Replace `local-model` with the ID served by your local server.

```bash
freehand --provider openai-chat --api-base https://openrouter.ai/api/v1 \
  --api-key-env OPENROUTER_API_KEY --model anthropic/claude-opus-5.5
freehand --provider openai-chat --api-base https://api.kimi.ai/coding/v1 \
  --api-key-env KIMI_CODE_API_KEY --model k3.1-pro
freehand --provider openai-chat --api-base http://localhost:8000/v1 --model local-model
```

The Claude example uses OpenRouter. Kimi Coding requires a subscription key and always enables thinking
for `k3.1-pro`. See [model settings](config.md#model-and-provider) for effort levels.

Save custom keys with `freehand login --key-env NAME` and specify the same name with `--api-key-env NAME`.
[Credential settings](config.md#credentials) explain how environment variables and saved keys interact.

### Continuing a legacy conversation

Sessions from retired connections such as direct Anthropic, Copilot or a saved gateway open read-only.
View the original in Web or Desktop, or export it with `freehand sessions export ID -o page.html`.

- In a terminal, run `freehand --resume ID` and enter a connection number. Press Enter to cancel.
- In Web or Desktop, open the session and click **Choose a connection**. If needed, add a supported
  connection in **Settings → Models** first.

Check the destination before selecting it. Freehand creates a new session linked to the original and copies
the history, including recorded journal events. The new model context excludes provider-specific reasoning
and replaces unavailable images with explanatory notes. The copy takes extra disk space and uses the chosen connection.
It inherits no old credentials or running jobs. The original and the global default stay unchanged.
Headless `--resume ID -p TASK` and `-c -p TASK` stop on a legacy session without sending the task.

## In a session

The conversation scrolls up: your messages, the model's replies as rendered Markdown, a run of commands as one line
("Read 2 files, ran 3 shell commands"), and a line whenever the model edits its own context. A command that failed
stays under that line with how it ended and the end of its output; Ctrl-O shows every command with all of its output.
While the model works, a line above the input names the command that is running and for how long. Below sit the
input and a footer with the model, context use and cost.

| Key | What it does |
|---|---|
| Enter | send; while the model works, the message is delivered at its next step |
| ↑, ↓ | go through what you sent; past the newest, back to what you were typing |
| ↑ on an empty input, while the model works | take back the last queued message before the model reads it |
| Ctrl-R | search what you sent (also while the model works); the pick goes in the input |
| Ctrl-F | find words in the conversation: Enter or `n` older, `N` newer, Esc closes |
| Alt-↑, Alt-↓ (Ctrl-↑, Ctrl-↓) | go to your previous or next message in the conversation |
| End | back to the newest, after scrolling |
| Alt-P | switch model |
| Ctrl-L | draw the screen again |
| Alt+Enter, Ctrl-J | new line (Shift+Enter too, in terminals that tell it apart) |
| Ctrl-G, Ctrl-X Ctrl-E | write the message in `$VISUAL` or `$EDITOR`; what is saved comes back to send |
| Ctrl-Z | suspend to the shell; `fg` brings it back |
| Esc, Ctrl-C | stop the turn (the model call and the running command); the model keeps what it had written |
| Esc Esc | clear the input (↑ brings it back), or rewind to before one of your messages |
| Ctrl-V | paste an image (or drag an image file in) |
| Ctrl-O | show the commands' output in full (a running one as it comes), and fold it again |
| PgUp, PgDn | scroll the conversation |
| Ctrl-D | quit; the conversation stays in the terminal's scrollback (while the model works, a second Ctrl-D) |
| `?` | list the shortcuts |

Type `/` for commands and `@` for files (the model reads a file itself if it wants to). A long paste is shown
collapsed. Start a line with `!` to run a command yourself and share its output with the model; `!!` runs it without
sharing.

| Command | What it does |
|---|---|
| `/model`, `/effort`, `/thinking`, `/theme`, `/resume` | arrow-key pickers; `/model` also takes a name it does not list |
| `/theme auto` | follow terminal appearance where supported; run again to recheck the background |
| `/resume` keys | Ctrl-A every folder's sessions, Ctrl-R rename, Ctrl-D delete (to `~/.freehand/trash`) |
| `/init`, `/review` | ask the model to write an AGENTS.md for this repository, or to review the uncommitted changes |
| `/context` | open the model's editable transcript in `$EDITOR` |
| `/skills` | the skills this folder's sessions are told about |
| `/diff` | what the files changed since your last message (`/diff all`: the whole session; `/diff PATH` for one) |
| `/undo` | restore the files to before one of your messages, one turn at a time |
| `/copy` | copy the model's last reply as Markdown; `/copy N` the Nth from the end, `/copy code` a code block |
| `/fork` (or `/branch`) | go on in a copy of this session; it stays as it was (`--resume ID --fork` from the shell) |
| `/vim` | vim keys in the input, or the usual ones again (`editor_mode` in config) |
| `/mouse` | leave selection and scrolling to the terminal, or take them back (`mouse` in config) |
| `/export` | save the session as a self-contained web page |
| `/status`, `/usage` | model, credentials, context, token use, MCP servers and skills |
| `/new` (or `/clear`), `/rename` | start a fresh session (in the same folder, as trusted as this one), name this one |
| `/mcp` | your MCP servers; pick one to list its tools (`/mcp NAME`) |
| `/login` | continue with ChatGPT or paste an API key (typed unseen) |
| `/logout` | remove the ChatGPT sign-in or a saved key; asks which when there are several |
| `/help`, `/quit` (or `/exit`) | commands by group and the keys; leave |

With `auto`, supported terminals notify Freehand when their appearance changes. Other terminals are detected at
startup; run `/theme auto` again to request a fresh background reading. Explicit `light` and `dark` selections stay
fixed. If the terminal does not answer a fresh query, the current palette stays in use.

A word after `/` that is no command is not sent to the model: Freehand says so and offers the closest one.

Turns lasting at least 30 seconds ring the terminal bell when they end. Set `"notify": "system"` in
`~/.freehand/config.json` for a macOS notification or distinct WAV sounds for success and failure on Windows.
Windows falls back to the bell if playback fails. Set `"notify": "off"` to disable these alerts.

## What the model is given

The first message of a session carries the environment (cwd, OS, shell, date, local start time with UTC offset,
git root if available), your own
`~/.freehand/AGENTS.md` if you keep one, every `AGENTS.md` from the repository root down to the current directory
(`CLAUDE.md` where a directory has no `AGENTS.md`), and one line per skill. The system prompt is
[`src/freehand/prompt.md`](../src/freehand/prompt.md): seven lines.

## Skills

A skill is a directory with a `SKILL.md` that opens with its name and description (the
[Agent Skills](https://agentskills.io) format):

```markdown
---
name: release
description: Cut a release: bump the version, tag, build, publish.
---
1. ...
```

Freehand looks in `~/.agents/skills/`, then `~/.freehand/skills/` (or `$FREEHAND_HOME/skills/`). In a trusted
folder it also checks `.agents/skills/` and `.freehand/skills/` in the repository root and then the current
directory. A later skill with the same name takes precedence.

`freehand skills` and `/skills` list available skills. A new session includes a short catalog of names,
descriptions and paths. Put `/NAME` anywhere in a message, for example `Use /deploy for staging`. Freehand
prepends each distinct skill's path, description and Markdown instructions in order of first appearance,
keeping your request intact. Slash commands inside fenced code blocks and attached text files do not invoke
skills. File commands, `/init` and `/review` apply to the whole message and must come first. Skills in their
arguments also apply. Set `disable-model-invocation: true` in the front matter to leave a skill out of the
initial catalog while keeping its slash command.

### Your own commands

A Markdown file in `~/.freehand/commands/` (and, in a folder you trust, in `.freehand/commands/` of the repository)
is a command named after it, in the terminal and the browser: `/fix-issue 42` sends the text of `fix-issue.md`,
with `42` put in at `$ARGUMENTS` (or after the text). A `description:` between `---` lines at the top is shown in
the `/` menu. It sends a message as you would type it; Freehand's own commands keep their names.

## MCP servers

Freehand gives the model a command tool and `view_image` by default. The model reaches MCP servers with commands.

```bash
freehand mcp add files -- npx -y @modelcontextprotocol/server-filesystem ~/notes   # a server started as a process
freehand mcp add docs --url https://example.com/mcp --header 'Authorization=Bearer ${DOCS_TOKEN}'   # one over HTTP
freehand mcp                      # list them; `freehand mcp remove NAME` removes one
freehand mcp tools files          # a server's tools, one line each
freehand mcp tools files read_file   # one tool with its description and input schema
freehand mcp call files read_file '{"path": "todo.md"}'
```

Servers are kept under `mcp_servers` in `~/.freehand/config.json`. `${NAME}` in `--env` and `--header` values is
read from the environment at each call, so a token does not have to be in the file.

A session whose first message is sent while servers are set up is told their names and the `tools` and `call`
commands, nothing more. The model lists a server's tools when it wants them, so no tool description is in the
context before that, and a session without servers starts as it always did.

A server is started (or connected to) for each call, with your permissions, like any other command. Tools are all
this client asks a server for; a server's own requests (sampling, roots, elicitation) are declined. A repository cannot add servers.

## In a browser, and the desktop app

```bash
freehand web              # opens http://127.0.0.1:<port>/ in your browser; Ctrl-C stops it
freehand web --no-open --port 8123
```

These are the same sessions as in the terminal: one started here continues there with `freehand --resume`, and the
other way round. The page is its own interface, not the terminal's redrawn.
See also the [interface controls guide](web-ui.md) for previews, code wrapping and panel shortcuts:

- **Conversations.** Use `+` beside **Conversations** to start without a project, or choose **No project** from
  **Work in** on the welcome page. The desktop app starts here when it has no saved selection; `freehand web` still
  starts in the folder you launched it from. No directory is created until you start a session. Each new session gets
  `~/.freehand/workspaces/<session-id>/` as its working directory (`$FREEHAND_HOME/workspaces/` with a custom home).
  Its files persist across restarts. These sessions appear directly in **Conversations**, separate from
  **Projects**. The session menu's **Copy working directory** gives you the path. Forks share that directory, just as
  project sessions share a folder; deleting a conversation or running `freehand gc` does not delete these files.
  Remove a workspace yourself when you no longer need it. Commands still run with your permissions, not in a sandbox.
- **Files in replies.** Click a local Markdown link (`[review](output/review.pdf)`) to open a document in its
  default application. Use the `⋯` next to it, or right-click it, for **Show in Finder** (macOS), **Open in Preview**
  (PDFs and images on macOS), **Preview in sidebar**, **Download**, and **Copy path**. Images in replies also
  have the right-click menu. Sidebar previews are read-only, with file tabs and Markdown source/rendered modes.
  Relative paths use that session's working directory, including **No project**; saved conversations work too.
  Paths with spaces can use angle brackets (`[review](<output/review draft.pdf>)`) or URL encoding (`%20`).
  Files must be in the working directory, the session directory, or a system temporary directory. Missing files
  show an error. Scripts, executables and unknown file types can be revealed or downloaded, not launched from a
  reply. Downloads are limited to 100 MB. Native actions run on the machine hosting Freehand, even in a browser.
- **The conversation.** Your messages, the model's replies as Markdown, and between them the model's work: what
  it thought, as quieter text (`show_thinking` makes that one line each to open, or hides it), and each run of
  commands as one line ("Ran 6 commands · 1 failed") that opens to the commands and their output as it comes.
  Where the model edited its own context, a rule crosses the conversation and says by how much; while a command
  that names the transcript runs, the rule says "The model is editing its context".
  While the model works, the line above the input says so ("Thinking", "Working", "Writing") and the input's
  edge breathes. When the turn is over, all of that folds into one line above the answer ("Worked for 2m 10s ·
  14 commands"), which opens again on a click.
- **What changed.** A chip in the header says how many files changed since your last message (since the one before
  it after an undo), even while the model works; it opens the diff, with "Undo these" (the terminal's `/undo`).
  **Split** compares old/new side by side; **Wrap** wraps long lines. Files can fold independently, and live
  refresh keeps the reading position. Panels can be resized by dragging their separators (arrow keys also work).
  Beside a narrow window's conversation the diff takes the sidebar's place; a click beside it closes it.
- **Going back.** Hover one of your messages: "back to here" rewinds the conversation, the files, or both, and
  puts the message back in the input with its images (the terminal's Esc Esc), to change and send again.
- **The model's context.** "Look inside the model's context" in the session's menu (`…`, which also says how full
  the context is and what the session has cost) opens the transcript the model reads and edits, item by item with
  its share of the tokens. It is for looking; nothing there changes it.
- **The input.** `/` lists the commands, `@` finds a file, `!command` runs in your own shell and shares the output
  with your next message (`!!command` does not share), images are pasted, dropped or attached; a text file attached
  or dropped goes with the message as a fenced block. In the desktop app, other files appear as removable cards
  with their name, type, size and an optional native preview; the model receives the local path. Hold Shift while
  dropping to insert an editable path instead. Your own commands (below) are listed after `/`. Enter while the
  model works sends the message to its next step, or, with a GPT-6 model at OpenAI, steers the response it is
  writing (below). Cmd/Ctrl-Enter queues a separate follow-up until the turn finishes; Shift-Enter adds a new line,
  and Esc stops the model. A queued message can be taken back ("take back") until the model reads it;
  ones a stop left unsent come back into the input. ↑ and ↓ go through what you sent, as in the terminal. What you
  type stays in the input when you pick a model, switch sessions or reload, and anything that comes back to the
  input (a rewound message, a suggestion) goes before it, never in its place, and Cmd+Z takes it back. A failed
  turn has "Try again", which sends the message once more. A word after `/` that is no command stays in the input
  to correct; a path such as `/usr/local/bin …` is sent. `!command` says it is running, and Esc stops it. Esc keeps
  what the model had written of its reply, for it to go on from. Math in replies ($…$, $$…$$, \(…\), \[…\]) is
  set as math.
- **Model and effort.** The chip by the send button opens one panel: type to narrow the models (a name the
  service does not list can still be used), ↑ ↓ and Enter pick one, and the reasoning effort is under them. The list
  is fetched when the page opens and kept, so the panel does not wait for the service. A model's star (⌘D for the
  highlighted one) keeps it among the favorites; favorites and recent choices are kept in this browser, separately
  from model configuration.
- **Finding things.** ⌘K opens a switcher for sessions (including their contents), projects and existing interface
  actions; the shortcut button beside Settings opens it too. In the desktop app ⌘F finds
  words in the conversation, opening folded work where they are (⌘G for the next). ⇧⌘O starts a new session in a
  browser, which keeps ⌘N for itself.
- **Settings.** General (how the model's thinking shows, the editor files open in, a notification when a reply is
  ready while you are elsewhere), Appearance (light or dark, type, density, language), Shortcuts, Models (sign in
  with ChatGPT or save an API key), Context, MCP servers (add, check, remove), Skills, Usage, Workspaces, Trash,
  Advanced (the defaults new conversations start with) and About.
- **Projects.** The sidebar lists the folders you have worked in, each with its sessions. `+` beside "Projects"
  adds a folder; `+` beside a project starts a session in it; its menu takes it off the list (the sessions stay,
  and working there again brings it back). "New conversation" starts one in the project you are in.
- **Sessions.** Search (the magnifier, across Conversations and Projects; it finds projects by name too), rename
  (F2, or Enter on the title), pin to the top, archive (off the list; the Conversations or project menu lists them,
  and search still finds them), copy the absolute path to the session's `transcript.json` (or to the session
  folder before the transcript exists),
  export as a web page or Markdown, delete (the session moves to `~/.freehand/trash/`; nothing is erased). A
  session the terminal or another window is working on shows the work as it happens; what you send meanwhile waits
  in the input. With notifications on, a turn that ends while you are away triggers a Desktop card or a browser
  notification if permitted. Each plays a different WAV for success and failure when playback is allowed; a
  background session noticed through the overview uses the success sound. The tab's title starts with ● while
  a session works.

Keys: `⌘N` / `Ctrl+N` new session, `⌘K` search sessions, `⌘B` the sidebar, `⌘/` every key, `⌘,` settings, `F2`
rename.

Not there: editing the transcript by hand (`/context` in the terminal opens it in your editor).

The server listens on 127.0.0.1 only and answers only requests that carry the token in the address it printed (the
page keeps it in this origin's storage, not a cookie). Anyone who has that address while the server runs can run
commands as you, so do not share it, and do not put the port behind a proxy.

The desktop app in [`desktop/`](../desktop/README.md) is a window around this page, with the system's folder dialog,
an application menu, and a mark in the Dock when a turn ends in the background. Its server keeps running when the
app quits, so turns that are running carry on, and the app shows them when it opens again; the server ends by itself
after ten minutes with nothing running and no window open.

## Headless runs

`freehand -p TASK` works on one task and prints the model's summary on stdout; what it does on the way goes to
stderr. The exit status is 0 when the run ended normally, 1 on an error or a reached usage limit, 2 when it could
not start (no credentials, no task) and 130 when interrupted.

- `-p -` reads the task from standard input. Standard input is read only when asked for like this.
- `-c -p TASK` sends TASK as the next message of the most recent session in this directory, and
  `--resume ID -p TASK` of a given one. The session keeps its provider; `--model` and `--effort` apply to this run.
  [Legacy conversations](#continuing-a-legacy-conversation) require interactive selection before you can continue.
- Nobody is asked whether to trust the folder, so a folder you have not trusted runs without its `AGENTS.md` and
  project skills, and stderr says so when it has them.
- A skill can appear anywhere in a task or message. Personal and trusted project command files, `/init`
  and `/review` expand only at the start and use the rest as arguments. Freehand's own commands
  (`/model`, `/undo`, ...) are interactive only.

With `--json`, stdout carries one JSON object per line instead:

| `type` | Fields | When |
|---|---|---|
| `session` | `schema`, `id`, `path`, `version`, `resumed` | first |
| `model_call` | `turn` | before each request to the model |
| `text`, `reasoning` | `delta` | as the reply or a reasoning summary streams |
| `tool_start` | `name`, `args` | before a tool runs |
| `tool_end` | `name`, `result` | after it |
| `context_edit` | counts before and after, `when` | the model (or you) edited the transcript |
| `compaction_start`, `compaction`, `compaction_failed` | token estimates, archive path or error | optional auto-compaction |
| `retry` | `reason`, `status`, `wait_s`, `attempt` | a failed model call is tried again (its streamed text is sent again) |
| `result` | `status`, `summary`, `session`, `model`, `usage` | last |

`schema` is 1. It goes up when an event changes its meaning or loses a field; new events and new fields do not
change it, so ignore what you do not know.

## Trust and permissions

Freehand has no sandbox and does not ask before a command runs. Every command the model runs, and every MCP server it
calls, does whatever your account can do: read and write any of your files, use the network, push with your git
credentials. That is by design: you draw the boundary around Freehand, not inside it. For a repository or a task
you do not trust, run Freehand in a container or a VM ([container.md](container.md) has a ready setup).

The first interactive start in a folder asks whether you trust it; the answer is kept per repository under `projects`
in `~/.freehand/config.json`. Trust decides one thing: whether the folder's `AGENTS.md` (or `CLAUDE.md`) and its
project skills (`.agents/skills/`, `.freehand/skills/`) go into the first message of a session. A folder you have
not trusted cannot add instructions to the model that way. It does not limit what commands can do.

What still keeps a mistake small:

- **Undo.** `/undo` and rewinding restore the working directory's files from per-turn snapshots (below). They do not
  undo anything outside it, anything a command sent over the network, or a `git push`.
- **Environment.** `shell_environment_policy` in `config.json` keeps variables out of commands, for example
  `{"ignore_default_excludes": false}` to leave out every `*KEY*`, `*SECRET*` and `*TOKEN*` variable
  ([config.md](config.md)).
- **Hooks.** A `pre_bash` hook in `config.json` sees every command first and can refuse it, which is where a policy
  of your own goes (for example, no `git push`).

See the [security model](security.md).

## Undo

Before each of your messages the files are snapshotted into a private repository for the folder, shared by its
sessions, in `~/.freehand/snapshots/` (in a git repository it reads the project's own objects instead of copying
them, and never writes to your repository, index or branches); `/undo` restores them, one turn at a time. Files your `.gitignore` excludes are not
snapshotted, nor are files over 1 MB (data, media, archives) or folders that can be made again (`node_modules`,
`.venv`, `venv`, `__pycache__`, tool caches); a file left out once stays out for the session. The snapshot is taken
while the model is first called, so it does not hold the model up; the model's first command waits for it. Undo
is off when the working directory is your home directory.

## Files

| Path | Contents |
|---|---|
| `~/.freehand/auth.json` | credentials (mode 0600): the ChatGPT sign-in and saved API keys |
| `~/.freehand/config.json` | your settings: every key is in [config.md](config.md) |
| `~/.freehand/AGENTS.md` | your own instructions for every session |
| `~/.agents/skills/`, `~/.freehand/skills/` | your skills |
| `~/.freehand/sessions/` | one directory per session: transcript, journal, call trace, its list of snapshots |
| `~/.freehand/snapshots/` | one repository per folder worked in, holding the snapshots of all its sessions |
| `~/.freehand/models.json` | cached model list and context windows |

## Prices

`pricing_per_token` in a session's `config.json` overrides the cost calculation with explicit token rates.
By default Freehand uses the provider's reported cost for each call, including zero. This reflects the tier
applied by the provider, such as Flex. If the provider omits the cost or reports an invalid amount, Freehand uses
the built-in prices (`PRICING` in [`runtime/agent.py`](../src/freehand/runtime/agent.py)) or a price cached by
`freehand models --sync`. When all sources are unavailable, the cost is unknown. With a ChatGPT sign-in, the displayed
cost is an API-price estimate.

## Steering a running response

A message you send while the model works normally waits for its next step: after the command it is running, before
it is called again. With the GPT-6 family at OpenAI (a ChatGPT sign-in or an OpenAI API key), the interactive
session and the browser instead use the Responses API's WebSocket mode and send the message into the response the
model is writing (`response.steer`). The service lets the model finish the item it is on (a paragraph of its reply,
a thought, a tool call) and continues in a new response that has your message, so the model changes course without
first finishing what it was doing. A response that ends in a command is not continued by the service; your message
then goes with the command's output, as before. `"mid_turn_steering": false` in `config.json` turns this off,
`true` turns it on for a Responses endpoint that supports it; headless runs never use it.

### Image input and editable context

The model can inspect a local file with `view_image(path)`. The result gives the path, format, dimensions when known
and byte count. The next request includes the image after all results from that batch of calls. To show an image in
the browser or desktop app, the model includes it in a Markdown reply.

For advanced context management, the model can edit `transcript.json` directly. Edited items replace saved history.
Freehand then appends the current assistant calls, results and other unsaved items. Preserve original user messages
verbatim, including the initial `<context>` block. Freehand checks their digests after merging and warns about
missing or changed originals without restoring them. The edit report counts items and images, describes added
images and estimates input tokens for the edited history alone. It reports the appended items separately.
The status line's `prev request` gives input usage for the previous completed main request. Editing or compacting
the transcript changes the estimate while that usage stays the same until the next main request completes.

### Optional fixed-threshold context compaction

By default, the model decides what to keep by editing its own transcript. To enable automatic rolling summaries,
open **Settings → Context** in the browser or desktop app: turn on **Summarize automatically**, set where it
starts (a token threshold), and choose how much recent context to keep. Save for new conversations, or for the current conversation and
new defaults. A running turn finishes before the setting changes. Turning it off restores model-managed behavior
for future requests; existing summaries remain. While it is off, a last-resort fallback still summarizes once
if the context would no longer fit the model's window. See [configuration](config.md#optional-context-compaction) for
JSON settings, per-model overrides, archives, token estimates and the information that summaries may lose.
