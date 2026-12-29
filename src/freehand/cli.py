"""Command line entry point: headless runs and subcommands."""
from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Any, BinaryIO

from freehand import __version__, update_admission

DIST = "freehand-ai"                 # the distribution name; the command and the package are called freehand
SOURCE = "git+https://github.com/microsoft/FreeHand"     # where install.sh builds it from; not on PyPI yet
CHECK_MODEL = "gpt-6.1-sol"          # live checks use this model by default, not the benchmark model (gpt-6-astra)
UNTRUSTED_HEADLESS = ("This folder is not trusted, so its AGENTS.md and project skills are left out. To load them, "
                      "run `freehand web` here and trust the folder.")
USAGE_HINT = ("Use `freehand web` for the browser, `freehand -p TASK` for a headless run, "
              "or `freehand --resume ID -p TASK` to continue a session.")
CHECK_TASK = ("This is a connectivity check of the Freehand harness. Call the bash tool with command "
              "'echo freehand-check && cat check_token.txt' right now, then reply with its output.")


def _key_services() -> dict[str, tuple[str, str, str]]:
    # * An editable launch must acquire admission before importing session and the agent runtime.
    from freehand import session
    return {name: (spec["label"], spec["provider"], spec["api_key_env"]) for name, spec in session.SERVICES.items()}


def reasoning_round_trip(token: str, model: str, api_base: str) -> tuple[bool, str]:
    """Two direct calls: one that needs some reasoning, then one that sends its encrypted reasoning back."""
    import urllib.request
    from freehand.runtime import agent as runtime

    def call(items: list[dict[str, Any]]) -> dict[str, Any]:
        body = {"model": model, "instructions": "You are a careful assistant.", "store": False, "stream": True,
                "reasoning": {"effort": "high"}, "include": ["reasoning.encrypted_content"], "input": items}
        headers = {"Content-Type": "application/json", "User-Agent": runtime.Agent.user_agent}
        req = urllib.request.Request(f"{api_base.rstrip('/')}/responses", data=json.dumps(body).encode(), method="POST",
                                     headers=headers)
        req.add_unredirected_header("Authorization", f"Bearer {token}")
        with urllib.request.urlopen(req, timeout=300) as resp:
            return runtime.read_stream(resp)

    def user(text: str) -> dict[str, Any]:
        return {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}

    items = [user("A train leaves at 09:47 and arrives at 14:12; a second leg takes 2h55m after a 38-minute wait. "
                  "At what time does the trip end? Answer with the time only.")]
    first = call(items)
    kept = [{k: it[k] for k in ("type", "id", "summary", "encrypted_content") if k in it}
            for it in first.get("output", []) if it.get("type") == "reasoning" and it.get("encrypted_content")]
    if not kept:
        return False, "no encrypted reasoning item was returned"
    answer = [{"type": "message", "role": "assistant", "content": it.get("content", [])}
              for it in first["output"] if it.get("type") == "message"]
    second = call(items + kept + answer + [user("Add 1 hour 5 minutes to that. Time only.")])
    return second.get("status") == "completed", f"{len(kept)} item(s) returned and accepted on the next request"


def plan_line() -> str:
    from freehand.runtime import auth
    return f"Using ChatGPT plan · Manage usage: {auth.USAGE_URL}"


def read_secret(prompt: str) -> str:
    """A key typed without echo, or the first line of a pipe; never an argument, which the shell would record."""
    if sys.stdin.isatty():
        import getpass
        return getpass.getpass(prompt).strip()
    return sys.stdin.readline().strip()


def key_target(args: argparse.Namespace) -> tuple[str, str | None, str] | None:
    """What `login`/`logout` act on when it is an API key: (label, provider or None, variable name)."""
    if args.key_env:
        return args.key_env, None, args.key_env
    return _key_services().get(args.service)


def save_key(label: str, provider: str | None, name: str, key: str, default: bool = False,
             service: str | None = None) -> tuple[list[str], bool]:
    """Save an API key under *name* in auth.json (nowhere else) and, when it is the only credential there is or
    *default* is set, make its provider (and service preset) the one new sessions use. Returns what to tell the
    person, and whether another provider/service is still the default."""
    from freehand import session
    from freehand.runtime import auth, providers
    store = auth.Store()
    others = store.has_login() or any(providers.api_key(v[2]) for v in _key_services().values())
    said = [f"Saved in {store.path} (only your account can read it). It is used when "
            f"{name} is not set in the environment."]
    if provider is None:
        store.set_api_key(name, key)
        return said + [f'Name it in the settings that use it: "api_key_env": "{name}".'], False
    extra = session.service_settings(service or "")
    profile = session.active_profile()
    current = profile.get("provider") or providers.RESPONSES
    same_service = (not session.legacy.unsupported(profile) and current == provider
                    and all(profile.get(k) == v for k, v in extra.items() if k != "model"))
    if default or (not same_service and not others):                # the only credential there is: use it
        dropped = session.set_default_provider(provider, extra, credential=(name, key))
        said.append(f"New sessions use {label}" + (f" (kept {', '.join(dropped)} in the previous profile)."
                                                   if dropped else "."))
        return said, False
    store.set_api_key(name, key)
    return said, not same_service


def login_key(args: argparse.Namespace, label: str, provider: str | None, name: str) -> int:
    from freehand import session
    try:
        key = read_secret(f"{label} API key (not shown): ")
    except (EOFError, KeyboardInterrupt):
        print()
        return 1
    if not key:
        print("No key given; nothing was saved.", file=sys.stderr)
        return 1
    said, other_default = save_key(label, provider, name, key, default=args.default, service=args.service)
    print("\n".join(said))
    if other_default:
        extra = session.service_settings(args.service or "")
        flags = f"--provider {provider}" + (
            f" --api-base {extra['api_base']} --api-key-env {name} --model {extra['model']}" if extra else "")
        print(f"Use it with `freehand {flags} -p TASK`, or make it the default: "
              f"`freehand login {args.service} --default`.")
    return 0


def remote_sign_in(port: int | None = None) -> str | None:
    """On a machine reached over SSH, or in a container, the browser that signs in is on another computer, and the
    sign-in ends at 127.0.0.1 on this one, which that browser cannot reach. What to do about it, or None here."""
    from freehand.runtime import auth
    if port is None:
        port = auth.DEFAULT_PORT
    if os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY"):
        return (f"This is a remote machine: the sign-in ends at 127.0.0.1:{port} here. Forward that port from "
                f"your own computer first (ssh -L {port}:127.0.0.1:{port} <this host>), then open the link there.")
    if Path("/.dockerenv").exists() or Path("/run/.containerenv").exists():
        return (f"This is a container: the sign-in ends at 127.0.0.1:{port} inside it, which your browser cannot "
                "reach. Sign in on your own machine instead (see docs/container.md), or publish the port.")
    return None


def cmd_login(args: argparse.Namespace) -> int:
    from freehand import session
    from freehand.runtime import auth, providers
    target = key_target(args)
    if target:
        return login_key(args, *target)
    store = auth.Store()
    hint = remote_sign_in(args.port)
    if hint:
        print(hint, file=sys.stderr)
    try:
        acct, first = auth.login(store, new_account=args.new_account, port=args.port,
                                 open_browser=(lambda url: None) if args.no_browser or hint else None)
    except auth.AuthError as exc:
        print(f"Sign-in failed: {exc}", file=sys.stderr)
        return 1
    print(f"Signed in with ChatGPT as {acct.get('email') or acct['subject']}.")
    if not acct.get("plan_usage"):
        print("Plan usage was not granted, so Freehand cannot use your ChatGPT plan with this sign-in. Run "
              "`freehand login` again and allow it, or use your own API key (`freehand login openai`).")
        return 1
    if first:
        print("\nYou're using your ChatGPT plan\n"
              "Freehand's requests count toward your ChatGPT plan usage. You can cap Freehand's weekly share or check "
              f"your usage at {auth.USAGE_URL}\n")
    print(plan_line())
    if args.default:
        session.set_default_provider(providers.RESPONSES)
    return 0


def cmd_logout(args: argparse.Namespace) -> int:
    from freehand.runtime import auth
    store = auth.Store()
    target = key_target(args)
    if target:
        print(f"Removed the saved {target[0]} API key." if store.set_api_key(target[2], None)
              else f"No {target[0]} API key is saved.")
        return 0
    if not store.active() or not store.active().get("refresh_token"):
        print("Not signed in.")
        return 0
    if auth.logout(store):
        print("Signed out; the refresh token was revoked.")
    else:
        print("Signed out locally, but revocation could not be confirmed. To be sure, disconnect Freehand in ChatGPT "
              "Settings > Security and login > Sign in with ChatGPT.")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    """Every credential Freehand could use, without showing any of them."""
    from freehand import session
    from freehand.runtime import auth, providers
    store = auth.Store()
    acct = store.active()
    signed_in = bool(acct and acct.get("refresh_token"))
    if signed_in:
        print(f"Signed in with ChatGPT as {acct.get('email') or acct['subject']}")
        if acct.get("plan_usage"):
            print(plan_line())
        else:
            print("Plan usage is not enabled for this sign-in; run `freehand login` again and allow it.")
        left = float(acct.get("expires_at") or 0) - time.time()
        print(f"Access token: {'valid for %d min' % (left // 60) if left > 0 else 'expired'} (refreshed automatically)")
    else:
        print("Not signed in with ChatGPT (`freehand login`).")
    saved = store.api_keys()
    names = sorted({v[2] for v in _key_services().values()} | set(saved))
    found = [(n, "environment" if os.environ.get(n) else "saved") for n in names if os.environ.get(n) or n in saved]
    for name, where in found:
        print(f"API key {name}: {where}")
    if not found:
        print("No API keys. Use freehand login with openai, openrouter or kimi-coding.")
    print(f"Provider of new sessions: {session.active_profile().get('provider') or providers.RESPONSES}")
    print(f"Credentials: {store.path}")
    return 0 if signed_in or found else 1


def cmd_models(args: argparse.Namespace) -> int:
    """The models of the provider new sessions use (or --provider), with whatever credential a session would."""
    from freehand import connections, session
    from freehand.runtime import agent as runtime, auth, providers
    if getattr(args, "sync", False):
        try:
            count = session.sync_catalog(url=args.catalog_url or None)
        except Exception as exc:  # noqa: BLE001
            print(f"Could not sync model catalog: {exc}", file=sys.stderr)
            return 1
        if count:
            print(f"Synced {count} model entries into {auth.home() / 'models.json'}.")
        else:
            print("Catalog sync is disabled (`model_catalog_url` is empty/null) or returned no entries.")
        return 0
    cfg = session.new_config(Path.cwd(), interactive=False,
                             overrides={"provider": args.provider} if args.provider else {})
    if session.legacy.unsupported(cfg):
        print(session.legacy.WARNING, file=sys.stderr)
        return 1
    name = cfg["provider"]
    prov = providers.get(name)
    base = str(cfg.get("api_base") or prov.api_base)
    env = providers.key_env(cfg, prov)
    if not base:
        print('This provider has no address of its own: set "api_base" in config.json.', file=sys.stderr)
        return 1
    try:
        if runtime.plan_signs(cfg):
            # Not shortened: the server rotates the refresh token before it answers, so a refresh cut off at 5 s
            # leaves a retired token behind and the next refresh signs the person out.
            token = auth.Store().access_token()
            models = auth.list_models(token, base)
            session.refresh_models(token, base, timeout=5)
        else:
            key = providers.api_key(env) if cfg.get("auth") != "none" else None
            if problem := session.credentials_problem(cfg):
                print(problem, file=sys.stderr)
                return 1
            if name == providers.CHAT:
                models = [{"slug": m["slug"], "name": m.get("display_name") or m["slug"]}
                          for m in session.refresh_models(key, base, name, timeout=5)
                          if m.get("visibility", "list") == "list" and m.get("slug")]
            else:
                models = auth.list_models(key, base)
    except Exception as exc:  # noqa: BLE001  (a sign-in problem, the network, a service without a model list)
        _, message = connections.discovery_error(exc)
        print(message, file=sys.stderr)
        return 1
    for m in models:
        print(m["slug"] if m["name"] == m["slug"] else f"{m['slug']}  ({m['name']})")
    return 0


def _tool_outputs(items: list[dict[str, Any]], prov_name: str) -> list[str]:
    from freehand.runtime import providers
    if prov_name == providers.RESPONSES:
        return [str(i.get("output") or "") for i in items if i.get("type") == "function_call_output"]
    return [str(i.get("content") or "") for i in items if i.get("role") == "tool"]


def cmd_check(args: argparse.Namespace) -> int:
    """Live check of a provider or the ChatGPT sign-in: model list, then a tiny agent run that streams, calls bash,
    carries reasoning and harness status messages across requests, and finishes."""
    from freehand import session
    from freehand.runtime import agent as runtime, auth, providers
    ok = True

    def report(passed: bool, text: str) -> None:
        nonlocal ok
        ok = ok and passed
        print(f"  {'✓' if passed else '✗'} {text}")

    service = getattr(args, "service", None) or ""
    preset = session.SERVICES.get(service) or {}
    model_arg = getattr(args, "model", None) or getattr(args, "session_model", None)
    overrides = {k: v for k, v in (
        ("provider", getattr(args, "provider", None) or preset.get("provider")),
        ("api_base", getattr(args, "api_base", None) or preset.get("api_base")),
        ("model", model_arg or preset.get("model")),
    ) if v}
    if getattr(args, "api_key_env", None) is not None:
        overrides["api_key_env"] = args.api_key_env
    cfg = session.new_config(Path.cwd(), interactive=False, overrides=overrides)
    if preset.get("api_key_env") and "api_key_env" not in overrides:
        address = preset.get("api_base") or ""
        base = session._normalized_api_base(cfg.get("api_base"))
        own = address or providers.get(preset["provider"]).api_base
        matches = base == session._normalized_api_base(own)
        if base and matches:
            cfg["api_key_env"] = overrides["api_key_env"] = preset["api_key_env"]
    if "api_key_env" in overrides:
        cfg["auth"] = "api_key"
    if session.legacy.unsupported(cfg):
        print(session.legacy.WARNING, file=sys.stderr)
        return 1
    prov_name = str(cfg.get("provider") or providers.RESPONSES)
    store = auth.Store()
    acct = store.active()
    use_chatgpt = runtime.plan_signs(cfg) and bool(acct and acct.get("refresh_token"))
    if use_chatgpt:
        assert acct is not None
        print(f"Freehand {__version__} check: Sign in with ChatGPT as {acct.get('email') or acct['subject']}")
        print(f"  {plan_line()}")
        print("  This sends a few small requests on your ChatGPT plan.")
        try:
            token = store.access_token()
            models = auth.list_models(token, runtime.DEFAULT_CONFIG["api_base"])
        except Exception as exc:  # noqa: BLE001
            report(False, f"listing models failed: {exc}")
            return 1
        slugs = [m["slug"] for m in models]
        report(bool(slugs), f"{len(slugs)} models available: {', '.join(slugs[:12]) or 'none'}")
        model = model_arg or (CHECK_MODEL if CHECK_MODEL in slugs else (slugs[0] if slugs else None))
        if not model:
            return 1
        run_cfg: dict[str, Any] = {"model": model, "reasoning_effort": args.effort, "auth": "chatgpt", "max_turns": 6}
    else:
        problem = session.credentials_problem(cfg)
        if problem:
            print(problem, file=sys.stderr)
            return 1
        base = str(cfg.get("api_base") or "")
        env = str(cfg.get("api_key_env") or "")
        key = providers.api_key(env) if cfg.get("auth") != "none" else None
        print(f"Freehand {__version__} check: {prov_name} at {base}")
        slugs = []
        try:
            listed = session.refresh_models(key or "", base, prov_name)
            slugs = [str(m.get("slug")) for m in listed if m.get("slug")]
            report(bool(slugs), f"{len(slugs)} models listed (sample: {', '.join(slugs[:6]) or 'none'})")
        except Exception as exc:  # noqa: BLE001
            print(f"  · model list skipped ({exc})")
        model = str(cfg.get("model") or (slugs[0] if slugs else ""))
        if not model:
            print("Pass --model MODEL (none configured and model list returned none).", file=sys.stderr)
            return 1
        run_cfg = {**cfg, "model": model, "reasoning_effort": args.effort, "max_turns": 6}

    print(f"  model for the run: {model} (reasoning effort {args.effort})")
    events: Counter[str] = Counter()
    with tempfile.TemporaryDirectory(prefix="freehand-check-") as td:
        sdir, work = Path(td) / "session", Path(td) / "work"
        sdir.mkdir()
        work.mkdir()
        (work / "check_token.txt").write_text("ok\n", encoding="utf-8")
        shutil.copyfile(session.PROMPT, sdir / "prompt.md")
        context = session.context_block(work, project=False, model=model,
                                        command_shell=runtime.effective_command_shell(run_cfg))
        (sdir / "task.md").write_text(context + CHECK_TASK + "\n", encoding="utf-8")
        (sdir / "config.json").write_text(json.dumps({**run_cfg, "workdir": str(work)}), encoding="utf-8")
        agent = runtime.Agent(sdir)
        agent.log_to_stderr = False
        agent.stream_listener = lambda kind, data: events.update([kind])
        rc = agent.run(task_display=CHECK_TASK)
        meta = json.loads((sdir / ".state" / "meta.json").read_text(encoding="utf-8"))
        items = json.loads((sdir / "transcript.json").read_text(encoding="utf-8"))["items"]

    done = meta["status"] == "done"
    report(done, f"agent run: status {meta['status']} after {meta['model_calls']} model calls"
           + ("" if done else f" — {str(meta.get('finish_summary'))[:600]}"))
    report(events["response.completed"] >= 1 and events["response.output_item.done"] >= 1,
           f"streaming: {events['response.completed']} completed responses, {sum(events.values())} events")
    outputs = _tool_outputs(items, prov_name)
    report(any("freehand-check" in o for o in outputs), "function tool call (bash) accepted and executed")
    if use_chatgpt:
        try:
            passed, detail = reasoning_round_trip(store.access_token(), model, runtime.DEFAULT_CONFIG["api_base"])
        except Exception as exc:  # noqa: BLE001
            passed, detail = False, f"failed: {exc}"
        report(passed, f"encrypted reasoning round trip: {detail}")
        developer = [i for i in items if i.get("role") == "developer"]
        report(bool(developer) and done and meta["model_calls"] >= 2,
               f"developer-role status messages accepted ({len(developer)} in the transcript)")
    else:
        report(done and meta["model_calls"] >= 2,
               f"multi-turn tool + status round trip accepted ({meta['model_calls']} model calls)")
    print(f"  tokens: input {meta['input_tokens']:,} (cached {meta['cached_tokens']:,}), "
          f"output {meta['output_tokens']:,}")
    print("All checks passed." if ok and rc == 0 else "Some checks failed.")
    return 0 if ok and rc == 0 else 1


def _json_error(message: str) -> None:
    print(json.dumps({"type": "result", "status": "error", "summary": message}), flush=True)


def _headless_error(message: str, *, as_json: bool) -> int:
    from freehand.textutil import clean
    print(clean(message), file=sys.stderr, flush=True)
    if as_json:
        _json_error(message)
    return 2


def _windows_auth_hint(cfg: dict[str, Any], problem: str) -> str:
    from freehand import session
    from freehand.runtime import providers
    provider = str(cfg.get("provider") or providers.RESPONSES)
    alternative = " For a compatible endpoint, use --provider openai-chat with --api-base and --model."
    if session.legacy.unsupported(cfg) or providers.kimi_coding(cfg) or cfg.get("auth") == "chatgpt":
        return problem
    key = cfg.get("api_key_env") or providers.get(provider).api_key_env
    return f"Set {key} in the environment for this provider." + alternative


def _windows_utf8(stream: Any) -> None:
    if isinstance(stream, io.TextIOWrapper) and not stream.isatty():
        stream.reconfigure(encoding="utf-8", errors="strict" if stream is sys.stdin else "backslashreplace")


def _command_shell_problem(kind: str) -> str | None:
    from freehand.runtime import shellenv, winshell
    if not isinstance(kind, str) or kind not in ("bash", *winshell.WINDOWS_COMMAND_SHELLS):
        return f"Unknown command shell {kind!r}."
    if sys.platform != "win32":
        return f"{kind} command sessions require Windows." if kind != "bash" else None
    try:
        if kind == "bash":
            shellenv.resolve_windows_bash(os.environ)
        elif kind == "cmd":
            winshell.resolve_cmd(os.environ)
        else:
            winshell.resolve_powershell(kind, os.environ)
    except RuntimeError as exc:
        return str(exc)
    return None


def _saved_command_shell(path: Path) -> str:
    from freehand.runtime import agent as runtime
    agent = runtime.Agent(path)
    agent.load_config(require_snapshot=True)
    return agent.command_shell


def run_print(task: str, cwd: Path, overrides: dict[str, Any], as_json: bool = False, *, cont: bool = False,
              resume: str | None = None, settings: dict[str, Any] | None = None, prepared: bool = False) -> int:
    """Headless: one task, activity on stderr, the model's final reply on stdout. With *cont* or *resume* the
    task is the next message of an earlier session; `-` reads the task from standard input."""
    from freehand import connections, headless, session, usercommands
    from freehand.runtime import agent as runtime, shellenv
    from freehand.textutil import clean
    if (cont or resume is not None) and {"connection", "connection_id", "auth"}.intersection(overrides):
        return _headless_error("--connection and --auth are only for new sessions. "
                               "Omit them with --resume or --continue.", as_json=as_json)
    if task.strip() == "-":
        if sys.platform == "win32":
            _windows_utf8(sys.stdin)
            try:
                task = sys.stdin.read()
            except UnicodeDecodeError:
                return _headless_error("Pass UTF-8 text to freehand -p -.", as_json=as_json)
        else:
            task = sys.stdin.read()
    if not task.strip():
        print("No task: give it after -p, or use `-p -` and write it to standard input.", file=sys.stderr)
        return 2
    d: Path | None = None
    if resume:
        d = session.find(resume)
        if d is None:
            print(f"No single session matches {resume!r} (see `freehand sessions --all`).", file=sys.stderr)
            return 2
    elif cont or resume is not None:
        found = session.for_cwd(cwd, interactive_only=False)
        if found:
            d = found[0]["path"]
        else:
            print("No earlier session in this directory; starting a new one.", file=sys.stderr)
    if d is not None:
        try:
            if session.legacy.source(d):
                return _headless_error(f"{session.legacy.CONTINUE} Open the session with `freehand web`.",
                                       as_json=as_json)
        except (OSError, ValueError) as exc:
            return _headless_error(f"Cannot read the saved session. {exc}", as_json=as_json)
    if d is None:
        if settings is None:
            settings = session.read_settings()
        if not prepared:
            try:
                settings, overrides = _prepare_new_print(cwd, settings, overrides)
            except connections.WorkbenchError as exc:
                return _headless_error(str(exc), as_json=as_json)
        kind = overrides.get("command_shell") or settings.get("command_shell", "bash")
    else:
        kind = _saved_command_shell(d)
    # * Tools are off for --no-tools and for an inherited no-tools child, so shell discovery is not required.
    if os.environ.get(shellenv.ENV_DISABLE_TOOLS) != "1":
        if problem := _command_shell_problem(kind):
            return _headless_error(problem, as_json=as_json)
    json_out = sys.stdout if as_json else None
    if d is not None:
        bound = [k for k in ("provider", "api_base", "api_key_env", "command_shell") if k in overrides]
        if bound:                                    # a session keeps the API it was started with
            flags = ", ".join("--" + k.replace("_", "-") for k in bound)
            print(f"Ignored for a resumed session: {flags}.", file=sys.stderr)
        rc, summary = headless.run_headless(
            d, stderr=sys.stderr, json_out=json_out, message=task.strip(),
            overrides={k: v for k, v in overrides.items() if k not in bound})
    else:
        trusted = session.trust(cwd) is True
        if not trusted and (session.project_files(cwd) or session.skills(cwd) != session.skills(cwd, project=False)):
            # Nobody is asked here, so without this line the project's instructions would just quietly be missing.
            print(UNTRUSTED_HEADLESS, file=sys.stderr)
        d = session.create(cwd, interactive=False, overrides=overrides, settings=settings)
        agent = runtime.Agent(d)
        agent.load_config(require_snapshot=True)
        problem = session.credentials_problem(agent.cfg)
        if problem:                                  # before any request: the service would only answer 401
            from freehand.runtime import calltrace
            shutil.rmtree(d, ignore_errors=True)
            shutil.rmtree(calltrace.trace_dir(d), ignore_errors=True)
            if sys.platform == "win32":
                problem = "Credentials are not configured. " + _windows_auth_hint(agent.cfg, problem)
            return _headless_error(problem, as_json=as_json)
        original = task.strip()
        preamble = {}
        task = usercommands.expand_headless(cwd, original, trusted, preamble=preamble)
        context = session.context_block(cwd, project=trusted, model=agent.cfg.get("model"),
                                        command_shell=agent.command_shell, preamble=preamble)
        (d / "task.md").write_text(context + task + "\n", encoding="utf-8")
        rc, summary = headless.run_headless(d, stderr=sys.stderr, json_out=json_out, task_display=original,
                                            preamble=preamble)
    if summary:
        # * Shell pipelines consume the answer, while errors always go to stderr.
        out = sys.stdout if rc == 0 else sys.stderr
        print(clean(summary, keep_separators=rc == 0 and not out.isatty()), file=out, flush=True)
    return rc


def cmd_sessions(args: argparse.Namespace) -> int:
    from freehand import session
    if args.action in ("rm", "export"):
        d = session.find(args.id) if args.id else None
        if d is None:
            print(f"No single session matches {args.id!r} (see `freehand sessions`).", file=sys.stderr)
            return 1
        if args.action == "export":
            from freehand import export
            html = args.html or bool(args.output and args.output.lower().endswith((".html", ".htm")))
            text = export.export_html(d) if html else session.export_markdown(d)
            if args.output:
                Path(args.output).write_text(text, encoding="utf-8")
                print(f"Exported to {args.output}")
            else:
                print(text)
            return 0
        if not args.yes and input(
                f"Delete session {d.name} ({session.info(d).get('title') or 'untitled'})? [y/N] ").lower() != "y":
            return 1
        from freehand.runtime import calltrace
        try:
            with session.removal_lock(d):
                shutil.rmtree(d)
                shutil.rmtree(calltrace.trace_dir(d), ignore_errors=True)
        except (RuntimeError, OSError) as exc:
            print(f"Cannot delete {d.name}. {exc}", file=sys.stderr)
            return 1
        print(f"Deleted {d.name}")
        return 0
    rows = session.all_sessions()
    if not args.all:
        rows = [r for r in rows if r.get("cwd") == str(Path.cwd())]
    for r in rows[: args.limit]:
        m = r.get("meta") or {}
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(r["updated"]))
        where = f"  {r.get('cwd')}" if args.all else ""
        print(f"{r['id']}  {when}  {m.get('model_calls', 0):>4} calls  {m.get('input_tokens', 0) / 1e6:>6.2f}M in  "
              f"{(r.get('title') or '(untitled)')[:60]}{where}")
    if not rows:
        print("No sessions here yet." if not args.all else "No sessions yet.")
    return 0


def cmd_trace(args: argparse.Namespace) -> int:
    """What every model call of a session was sent and got back, from its log/trace (see runtime/calltrace.py)."""
    from freehand import session
    from freehand.runtime import calltrace
    if args.id:
        d = session.find(args.id)
    else:
        here = session.for_cwd(Path.cwd(), interactive_only=False)
        d = Path(here[0]["path"]) if here else None
    if d is None:
        print(f"No single session matches {args.id!r} (see `freehand sessions`)." if args.id
              else "No session here yet (pass a session ID).", file=sys.stderr)
        return 1
    r = calltrace.Reader(calltrace.trace_dir(d))
    if not r.requests:
        print(f"{d.name} has no call trace: sessions record one from this version of Freehand on.", file=sys.stderr)
        return 1
    if args.request is not None:
        if args.request not in r.requests:
            print(f"No request {args.request}; this session has 1 to {max(r.requests)}.", file=sys.stderr)
            return 1
        text = json.dumps(r.body(args.request), indent=1, ensure_ascii=False) + "\n"
        if args.output:
            Path(args.output).write_text(text, encoding="utf-8")
            print(f"Request {args.request} written to {args.output}"
                  + ("" if r.check(args.request) else " (it does NOT match the recorded hash)"))
        else:
            sys.stdout.write(text)
        return 0
    if args.verify:
        bad = [n for n in r.requests if not r.check(n)]
        print(f"{len(r.requests) - len(bad)} of {len(r.requests)} requests rebuild exactly as sent"
              + (f"; these do not: {', '.join(map(str, bad))}" if bad else ""))
        return 1 if bad else 0
    edits: dict[int, list[dict]] = {}
    for ev in r.edits:
        edits.setdefault(ev["turn"], []).append(ev)
    size = sum(f.stat().st_size for f in calltrace.trace_dir(d).iterdir()) / 1e6
    failed = sum(1 for rs in r.responses.values() for x in rs if not x.get("ok"))
    print(f"{d.name} · {len(r.requests)} requests ({failed} failed) · {sum(map(len, edits.values()))} context edits · "
          f"trace {size:.1f} MB")
    print(f"{'#':>4}  {'turn':>4}  {'items':>5}  {'new':>4}  outcome")
    for n, rec in r.requests.items():
        for ev in edits.pop(rec["turn"] - 1, []):      # an edit recorded in turn t is first sent with turn t + 1
            print(f"      edit ({ev['when']}): {len(ev['removed'])} items removed, {len(ev['added'])} written, "
                  f"{len(ev['after'])} in the transcript after it")
        outs = r.responses.get(n) or [{}]
        o = outs[-1]
        u = o.get("usage") or {}
        what = (f"ok · {u.get('input_tokens', 0):,} in, {u.get('output_tokens', 0):,} out" if o.get("ok")
                else f"failed: {o.get('status') or o.get('error_type') or 'no answer'}" if o
                else "no outcome (cut short)")
        print(f"{n:>4}  {rec['turn']:>4}  {rec['items']:>5}  {len(rec['add']):>4}  {what}")
    print("freehand trace ID --request N prints a request exactly as sent; --verify checks them all.")
    return 0


def cmd_skills(args: argparse.Namespace) -> int:
    """The skills a session started here would be told about, and where they are looked for."""
    from freehand import session
    cwd = Path.cwd()
    trusted = session.trust(cwd) is True
    found = session.skills(cwd, project=trusted)
    for s in found:
        print(f"{s['name']}  {s['description'][:100]}\n    {s['path']}")
    if not found:
        print("No skills. A skill is a directory with a SKILL.md that opens with `name:` and `description:`, in:")
        for d in session.skill_dirs(cwd, project=trusted):
            print(f"  {d}")
    if not trusted:
        print("This folder is not trusted, so its own skills are left out.")
    return 0


def cmd_web(args: argparse.Namespace) -> int:
    """The interface in a browser window (or, with --json, for the desktop app that starts this)."""
    from freehand import daemon, server, session
    if args.daemon:
        return daemon.serve(Path.cwd(), startup=args.startup)
    if args.background:
        # * A desktop launch can reuse a running daemon without constructing another Web server.
        try:
            session.migrate_settings()
        except session.SettingsError as exc:
            print(str(exc), file=sys.stderr)
        try:
            print(json.dumps(daemon.ensure(Path.cwd())), flush=True)
        except RuntimeError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        return 0
    try:
        httpd, hub = server.make_server(Path.cwd(), args.port)
    except OSError as exc:
        print(f"Could not listen on 127.0.0.1:{args.port} ({exc}).", file=sys.stderr)
        return 1
    url = server.address(httpd, hub)
    if args.json:                                    # one line for the program that started us
        print(json.dumps({"url": url, "version": __version__}), flush=True)
    else:
        print(f"Freehand {__version__} is at {url}\n"
              "It answers this machine only, and only someone with this address. Ctrl-C stops it.", flush=True)
        if not args.no_open:
            import webbrowser
            webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


def _dir_bytes(path: Path) -> int:
    total = 0
    if not path.exists():
        return 0
    if path.is_file():
        try:
            return path.stat().st_size
        except OSError:
            return 0
    for root, _, files in os.walk(path):
        for name in files:
            try:
                total += (Path(root) / name).stat().st_size
            except OSError:
                pass
    return total


def _fmt_bytes(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024  # type: ignore[assignment]
    return f"{n} B"


def _proxy_display(value: str) -> str:
    """Remove user information from a proxy URL before it is shown in a support diagnostic."""
    import re
    scheme = re.match(r"[A-Za-z][A-Za-z0-9+.-]*://", value)
    start = scheme.end() if scheme else 0
    # Up to the last "@", as urllib reads a proxy: a password may hold "#", "?", "/" or "@" without being encoded,
    # and such a setting works. Nothing is parsed, so a malformed value is shown rather than stopping the check.
    at = value.rfind("@")
    return f"{value[:start]}***{value[at:]}" if at >= start else value


def cmd_doctor(args: argparse.Namespace) -> int:
    """Offline environment and security self-check: zero API calls, zero cost."""
    import stat
    from freehand import session
    from freehand.runtime import auth, shellenv

    windows = sys.platform == "win32"
    ok = True

    def row(passed: bool | None, label: str, detail: str) -> None:
        nonlocal ok
        if passed is False:
            ok = False
        mark = "✓" if passed is True else "!" if passed is None else "✗"
        print(f"  {mark} {label:<16} {detail}")

    print(f"Freehand {__version__} doctor ({sys.platform}, Python {sys.version.split()[0]})")
    # * Snapshots and file suggestions use the same Git discovery as this check.
    git_bin = shellenv.find_windows_git(os.environ) if windows else shutil.which("git")
    if git_bin:
        ver = subprocess.run([git_bin, "--version"], capture_output=True, text=True, timeout=5).stdout.strip()
        row(True, "git", ver)
    else:
        row(None, "git", "not found (snapshots disabled)")
    # 2. Shell
    if windows:
        try:
            row(True, "shell", shellenv.resolve_windows_bash(os.environ))
        except RuntimeError as exc:
            row(False, "shell", str(exc))
    else:
        shell_bin = shutil.which("bash") or shutil.which("sh")
        row(bool(shell_bin), "shell", shell_bin or "neither bash nor sh found on PATH")
    # 3. Credentials & private file permissions
    cfg = session.new_config(Path.cwd(), interactive=True)
    prob = session.credentials_problem(cfg)
    if prob is None:
        row(True, "credentials", "configured")
    elif windows:
        row(None, "credentials", _windows_auth_hint(cfg, prob))
    else:
        row(False, "credentials", "not configured — run `freehand login` or set an API key")
    home = auth.home()
    for fname in ("auth.json", "web.json"):
        fp = home / fname
        if fp.exists():
            if windows:
                row(None, fname, "Windows file ACLs are outside this check")
                continue
            mode = stat.S_IMODE(fp.stat().st_mode)
            safe = (mode & 0o077) == 0
            row(safe, fname, f"mode {oct(mode)}" + ("" if safe else f" (too open; run `chmod 600 {fp}`)"))
    # 4. Proxy & tools
    proxies = [f"{k}={_proxy_display(os.environ[k])}" for k in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY")
               if os.environ.get(k)]
    proxy_detail = "configured" if windows and proxies else ", ".join(proxies)
    row(True, "proxy", proxy_detail or "none")
    row(True, "tools", f"node={'yes' if shutil.which('node') else 'no'}")
    # 5. Disk usage under ~/.freehand
    sizes = {name: _dir_bytes(home / name) for name in ("sessions", "trace", "snapshots", "trash", "web.log")}
    total = sum(sizes.values())
    parts = ", ".join(f"{k} {_fmt_bytes(v)}" for k, v in sizes.items() if v)
    detail = f"{_fmt_bytes(total)} ({parts})" if parts else "0 B (empty)"
    row(None if total > 1_000_000_000 else True, "disk", detail + (" — run `freehand gc`" if total > 1e9 else ""))
    return 0 if ok else 1


def cmd_gc(args: argparse.Namespace) -> int:
    """Reclaim disk space under ~/.freehand (old trash, orphan traces, stale snapshots, rotated logs, old outputs)."""
    from freehand import session
    from freehand.runtime import auth, shellenv
    home = auth.home()
    cutoff = time.time() - max(0.0, float(args.days)) * 86400.0
    dry = bool(args.dry_run)
    freed = 0
    actions: list[str] = []

    def remove(path: Path, label: str) -> None:
        nonlocal freed
        size = _dir_bytes(path)
        freed += size
        actions.append(f"  {'would remove' if dry else 'removed'} {label} ({_fmt_bytes(size)})")
        if not dry:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path, ignore_errors=True)
            else:
                path.unlink(missing_ok=True)

    # 1. Trash entries older than --days
    trash = home / "trash"
    trashed_ids: set[str] = set()
    if trash.is_dir():
        for entry in sorted(trash.iterdir()):
            try:
                try:
                    trashed_at = (entry / session.TRASHED_AT).stat().st_mtime
                except (FileNotFoundError, NotADirectoryError):
                    trashed_at = entry.stat().st_mtime
                if trashed_at < cutoff:
                    remove(entry, f"trash/{entry.name}")
                else:
                    # A session in the trash can still be moved back, so its trace stays with it. A name clash in
                    # the trash adds "-<unix time>" to the session's name.
                    name = entry.name
                    trashed_ids.add(name)
                    head, _, tail = name.rpartition("-")
                    if head and tail.isdigit() and len(tail) == 10:
                        trashed_ids.add(head)
            except OSError:
                pass
    # 2. Orphaned traces (session deleted)
    sess_dir = session.sessions_dir()
    known_ids = {d.name for d in sess_dir.iterdir() if d.is_dir()} if sess_dir.is_dir() else set()
    known_ids |= trashed_ids
    trace_root = home / "trace"
    if trace_root.is_dir():
        for entry in sorted(trace_root.iterdir()):
            if entry.is_dir() and entry.name not in known_ids:
                remove(entry, f"trace/{entry.name} (orphaned)")
    # 3. Large tool outputs in sessions older than --days
    if sess_dir.is_dir():
        for entry in sorted(sess_dir.iterdir()):
            out_dir = entry / "log" / "outputs"
            if not out_dir.is_dir():
                continue
            try:
                mtime = (entry / ".state" / "meta.json").stat().st_mtime if (
                    entry / ".state" / "meta.json").exists() else entry.stat().st_mtime
            except OSError:
                continue
            if mtime < cutoff:
                try:
                    with session.removal_lock(entry):
                        if any(out_dir.iterdir()):
                            remove(out_dir, f"sessions/{entry.name}/log/outputs")
                except (RuntimeError, OSError) as exc:
                    print(f"Skipped sessions/{entry.name}/log/outputs. {exc}", file=sys.stderr)
    # 4. Stale snapshot repos (workdir gone) + git gc --auto on active ones
    snaps = home / "snapshots"
    if snaps.is_dir():
        for repo in sorted(snaps.iterdir()):
            if not repo.is_dir():
                continue
            wf = repo / "workdir"
            if wf.is_file():
                target = Path(wf.read_text(encoding="utf-8", errors="replace").strip())
                # An unmounted drive looks like a deleted project, so the repo also has to be old.
                if not target.exists() and repo.stat().st_mtime < cutoff:
                    remove(repo, f"snapshots/{repo.name} (missing workdir)")
                    continue
            if not dry and (repo / "HEAD").exists():
                try:
                    command = shellenv.git_command(f"--git-dir={repo}", "gc", "--auto", "--quiet")
                    subprocess.run(command, capture_output=True, timeout=60)
                except FileNotFoundError:
                    pass
    # 5. Rotated web.log.*
    for old_log in sorted(home.glob("web.log.*")):
        remove(old_log, old_log.name)

    if actions:
        print("\n".join(actions))
        print(f"{'Would free' if dry else 'Freed'} {_fmt_bytes(freed)}.")
    else:
        print(f"Nothing to clean (threshold: {args.days:g} days).")
    return 0


def cmd_stats(args: argparse.Namespace) -> int:
    from freehand import stats
    by = stats.collect(args.days)
    print(f"Token use in the last {args.days:g} days (Freehand sessions; Codex and Claude Code from their local logs)")
    for line in stats.report(by, args.by_model):
        print(line)
    if not by:
        print("Nothing recorded in this period.")
    return 0


def cmd_diag(args: argparse.Namespace) -> int:
    from freehand import diag
    from freehand.runtime import auth
    if not 0 < args.days * 86400 < float("inf"):
        print("freehand diag requires a positive, finite number of days.", file=sys.stderr)
        return 2
    groups = diag.collect(auth.home_path(), args.days, args.route, args.provider)
    if args.json:
        print(json.dumps({"days": args.days, "groups": groups}, allow_nan=False))
    else:
        print(diag.table(groups))
    return 0


def update_command(prefix: Path, package_file: Path) -> list[str] | None:
    """How to upgrade this installation, judged by what installed it; None for a source checkout."""
    if "site-packages" not in package_file.resolve().parts:
        return None
    if (prefix / "uv-receipt.toml").exists():
        return ["uv", "tool", "upgrade", DIST]
    if (prefix / "pipx_metadata.json").exists():
        return ["pipx", "upgrade", DIST]
    # pip keeps an installation from a Git URL whose version has not changed, which is most new commits
    return [sys.executable, "-m", "pip", "install", "--upgrade", "--force-reinstall", SOURCE]


def cmd_update(args: argparse.Namespace) -> int:
    import freehand
    cmd = update_command(Path(sys.prefix), Path(freehand.__file__))
    if cmd is None:
        print(f"Freehand {__version__} runs from a source checkout at {Path(freehand.__file__).resolve().parents[2]}; "
              "update it with git pull.")
        return 0
    if not shutil.which(cmd[0]) and not Path(cmd[0]).is_absolute():
        print(f"Freehand was installed with {cmd[0]}, which is not on PATH. Run: {' '.join(cmd)}", file=sys.stderr)
        return 1
    print(f"Freehand {__version__}: {' '.join(cmd)}")
    return subprocess.call(cmd)


class _CommandParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        # * argparse includes rejected positional text and option values in its default diagnostics.
        self.exit(2, f"freehand: error: {USAGE_HINT}\n")


def _output_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("-p", "--print", dest="task", metavar="TASK", help="run TASK once; "
                        "activity goes to stderr, the final summary to stdout. `-p -` reads TASK from standard input")
    parser.add_argument("--json", action="store_true", help="with -p: print one JSON event per line on stdout "
                        "(text, tool_start, tool_end, context_edit, ..., then result)")
    parser.add_argument("-c", "--continue", dest="cont", action="store_true",
                        help="with -p, send TASK to the most recent session in this directory")


def _command_parser(*, output_only: bool = False) -> _CommandParser:
    if sys.platform == "win32":
        _windows_utf8(sys.stdout)
        _windows_utf8(sys.stderr)
    parser = _CommandParser(prog="freehand", description=USAGE_HINT, add_help=not output_only)
    if output_only:
        _output_options(parser)
    else:
        parser.add_argument("--version", action="version", version=f"freehand {__version__}")
    return parser


def main(argv: list[str] | None = None) -> int:
    raw = sys.argv[1:] if argv is None else list(argv)
    if raw == ["--version"]:
        # * Both installers probe the version while holding exclusive admission.
        _command_parser().parse_args(raw)
    try:
        with update_admission.startup() as startup:
            return _admitted_cli(raw, startup)
    except update_admission.Updating as exc:
        # * The full parser and textutil depend on the runtime being replaced.
        args, _ = _command_parser(output_only=True).parse_known_args(raw)
        print(exc, file=sys.stderr, flush=True)
        if args.task is not None and args.json:
            _json_error(str(exc))
        return 75


def _admitted_cli(raw: list[str], startup: BinaryIO | None) -> int:
    from freehand import session
    from freehand.runtime import agent as runtime, auth, providers, shellenv, winshell

    windows = sys.platform == "win32"
    parser = _command_parser()
    key_services = _key_services()
    parser.add_argument("--command-shell", choices=("bash", *winshell.WINDOWS_COMMAND_SHELLS),
                        help="command shell for a new Windows session (default: Bash)")
    _output_options(parser)
    parser.add_argument("--resume", nargs="?", const="", metavar="SESSION",
                        help="with -p, resume by ID (prefix) or use the latest session in this directory")
    parser.add_argument("--fork", "--fork-session", dest="fork", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--connection", action="append", metavar="ID_OR_NAME",
                        help="use a saved connection for a new -p session (exact ID, then unique name)")
    parser.add_argument("--auth", action="append", choices=("auto", "chatgpt", "api_key"),
                        help="authentication for a new -p session (ChatGPT requires official OpenAI Responses)")
    parser.add_argument("--model", dest="session_model", help="model for this session")
    parser.add_argument("--effort", dest="session_effort", choices=["none", "low", "medium", "high", "xhigh", "max"],
                        help="reasoning effort for this session, among those the model takes (none: thinking off)")
    parser.add_argument("--provider", choices=list(providers.PROVIDERS),
                        help="OpenAI Responses (default, ChatGPT or API key) or compatible Chat Completions")
    parser.add_argument("--api-base", help="API base URL, e.g. https://openrouter.ai/api/v1 for --provider openai-chat")
    parser.add_argument("--api-key-env", help="environment variable that holds the API key")
    parser.add_argument("--no-subagent", action="store_true",
                        help="do not offer or run the subagent tool in this process")
    parser.add_argument("--no-tools", action="store_true",
                        help="do not offer or run tools in this process, including subagent")
    vanilla_help = ("disable file tools, background commands, checkpoints, todo, session history lookup "
                    "and automatic subagent handoff for this run")
    parser.add_argument("--vanilla", action="store_true", help=vanilla_help)
    sub = parser.add_subparsers(dest="command")
    p = sub.add_parser("login", help="Sign in with ChatGPT or save an API key for OpenAI, OpenRouter or Kimi Coding")
    p.add_argument("service", nargs="?", default="chatgpt", choices=["chatgpt", *key_services])
    p.add_argument("--key-env", metavar="NAME", help="save a key for a custom service under this variable name")
    p.add_argument("--default", action="store_true", help="make this the provider of new sessions")
    p.add_argument("--new-account", action="store_true", help="register another ChatGPT account")
    p.add_argument("--port", type=int, default=auth.DEFAULT_PORT, help="local callback port (default 1455)")
    p.add_argument("--no-browser", action="store_true", help="print the sign-in link instead of opening a browser")
    p.set_defaults(func=cmd_login)
    p = sub.add_parser("logout", help="revoke and remove the ChatGPT sign-in, or remove a saved API key")
    p.add_argument("service", nargs="?", default="chatgpt", choices=["chatgpt", *key_services])
    p.add_argument("--key-env", metavar="NAME", help="remove the key saved under this variable's name")
    p.set_defaults(func=cmd_logout)
    sub.add_parser("status", help="show the sign-in and which API keys are there").set_defaults(func=cmd_status)
    p = sub.add_parser("models", help="list the models you can use, or sync pricing/context windows")
    p.add_argument("--provider", choices=list(providers.PROVIDERS),
                   help="default: the provider of new sessions")
    p.add_argument("--sync", action="store_true",
                   help="refresh models.json context windows and pricing from the model catalog (models.dev)")
    p.add_argument("--catalog-url", help="override the catalog JSON URL for --sync")
    p.set_defaults(func=cmd_models)
    p = sub.add_parser("sessions", help="list, export or delete sessions")
    p.add_argument("action", nargs="?", choices=["list", "export", "rm"], default="list")
    p.add_argument("id", nargs="?", help="session ID (a unique prefix is enough)")
    p.add_argument("--all", action="store_true", help="list sessions from every directory")
    p.add_argument("--limit", type=int, default=30)
    p.add_argument("-o", "--output", help="export: write to this file instead of stdout (.html for a web page)")
    p.add_argument("--html", action="store_true", help="export: a self-contained web page instead of Markdown")
    p.add_argument("-y", "--yes", action="store_true", help="rm: do not ask")
    p.set_defaults(func=cmd_sessions)
    p = sub.add_parser("trace", help="what each model call of a session was sent and got back")
    p.add_argument("id", nargs="?", help="session ID (a unique prefix; default: the latest session here)")
    p.add_argument("--request", type=int, help="print request N exactly as it was sent (JSON)")
    p.add_argument("--verify", action="store_true", help="rebuild every request and check it against its hash")
    p.add_argument("-o", "--output", help="--request: write to this file instead of stdout")
    p.set_defaults(func=cmd_trace)
    sub.add_parser("skills", help="list the skills a session here is told about").set_defaults(func=cmd_skills)
    p = sub.add_parser("web", help="the interface in a browser window, served to this machine only")
    p.add_argument("--vanilla", action="store_true", default=argparse.SUPPRESS, help=vanilla_help)
    p.add_argument("--port", type=int, default=0, help="port on 127.0.0.1 (default: any free one)")
    p.add_argument("--no-open", action="store_true", help="print the address instead of opening a browser")
    p.add_argument("--background", action="store_true",
                   help="for the desktop app: use the server running in the background, or start one that outlives "
                        "the app, and print its address as one JSON line")
    p.add_argument("--daemon", action="store_true", help=argparse.SUPPRESS)   # the background server itself
    p.add_argument("--json", action="store_true", help="print the address as one JSON line and open nothing "
                   "(what the desktop app uses)")
    p.set_defaults(func=cmd_web)
    p = sub.add_parser("stats", help="token use: Freehand, and Codex and Claude Code from their local logs")
    p.add_argument("--days", type=float, default=7, help="period in days (default 7)")
    p.add_argument("--by-model", action="store_true", help="one row per tool and model")
    p.set_defaults(func=cmd_stats)
    p = sub.add_parser("diag", help="compare completed subagent jobs from local metadata, read-only")
    p.add_argument("--days", type=float, default=7, help="look back this many days (default 7)")
    p.add_argument("--route", help="exact route alias, ignoring case")
    p.add_argument("--provider", help="relay provider, e.g. Freehand or Codex")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="print the report as JSON")
    p.set_defaults(func=cmd_diag)
    sub.add_parser("doctor", help="offline environment and security self-check (no API calls)").set_defaults(
        func=cmd_doctor)
    p = sub.add_parser("gc", help="reclaim disk space under ~/.freehand (old trash, orphan traces, snapshots)")
    p.add_argument("--days", type=float, default=30,
                   help="clean trash and outputs older than this many days (default 30)")
    p.add_argument("--dry-run", action="store_true", help="show what would be removed without deleting anything")
    p.set_defaults(func=cmd_gc)
    sub.add_parser("update", help="upgrade Freehand with the tool that installed it (uv, pipx or pip)").set_defaults(
        func=cmd_update)
    p = sub.add_parser("check", help="live check of a provider or sign-in with a tiny agent run")
    p.add_argument("service", nargs="?", choices=[*key_services], help="service preset (e.g. openrouter, kimi-coding)")
    p.add_argument("--provider", default=argparse.SUPPRESS, choices=list(providers.PROVIDERS))
    p.add_argument("--api-base", default=argparse.SUPPRESS, help="API base URL")
    p.add_argument("--api-key-env", default=argparse.SUPPRESS, help="environment variable holding the API key")
    p.add_argument("--model", help=f"model slug (default: preset model, or {CHECK_MODEL} on ChatGPT)")
    p.add_argument("--effort", default="low", choices=["low", "medium", "high", "max"],
                   help="reasoning effort (default low)")
    p.set_defaults(func=cmd_check)
    args = parser.parse_args(raw)
    for name in ("connection", "auth"):
        values = getattr(args, name)
        if values is None:
            continue
        if len(values) != 1:
            return _headless_error(f"Supply --{name} only once.", as_json=args.json and args.task is not None)
        if args.command is not None:
            return _headless_error(f"--{name} is only for new sessions with -p. {USAGE_HINT}", as_json=False)
        setattr(args, name, values[0])
    if args.command is None:
        if args.task is None:
            return _headless_error(USAGE_HINT, as_json=False)
        if args.session_model is not None and not args.session_model.strip():
            return _headless_error("Supply a model name with --model.", as_json=args.json)
    elif args.task is not None or args.cont or args.resume is not None or args.fork:
        return _headless_error(USAGE_HINT, as_json=False)
    flags = []
    if args.vanilla:
        flags.append(shellenv.ENV_VANILLA)
    if args.no_tools:
        flags.append(shellenv.ENV_DISABLE_TOOLS)
    if args.no_tools or args.no_subagent:
        flags.append(shellenv.ENV_DISABLE_SUBAGENT)
    previous = {key: os.environ.get(key) for key in flags}
    os.environ.update(dict.fromkeys(flags, "1"))
    try:
        args.startup = startup
        return _run_cli(args, windows)
    except KeyboardInterrupt:
        # * Headless preflight and stdin can be interrupted before a session stream exists.
        if args.task is None:
            raise
        return 130
    except (session.SettingsError, runtime.SessionConfigError) as exc:
        return _headless_error(str(exc), as_json=windows and args.task is not None and args.json)
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _run_cli(args: argparse.Namespace, windows: bool) -> int:
    from freehand import session
    # * Diagnostics must work on an absent or damaged home without initializing it or migrating settings.
    if args.command == "diag":
        return int(args.func(args))
    if windows:
        if args.command not in {None, "doctor", "web", "status", "login", "logout", "skills"}:
            return _headless_error("Use WSL2 for this command (`wsl --install`). Native Windows supports "
                                   "`freehand -p TASK` and `freehand web`.", as_json=False)
        if args.task is not None and args.fork:
            return _headless_error("Run a headless Windows session without --fork.", as_json=args.json)
    # * Web owns startup migration so its recovery panel can open even with a broken config.
    if args.command == "web":
        if windows:
            recovery = False
            try:
                saved = session.read_settings().get("command_shell")
            except session.SettingsError:
                # * Shell discovery must not block recovery, even with an explicit override.
                saved, recovery = None, True
            kind = args.command_shell or saved or "bash"
            if problem := _command_shell_problem(kind):
                if not recovery:
                    return _headless_error(problem, as_json=args.json)
                print(problem, file=sys.stderr)
        return int(args.func(args))
    settings = session.migrate_settings()
    if any(session.legacy.unsupported(p["config"]) for p in settings["connections"].values()):
        print(session.legacy.WARNING, file=sys.stderr)
    if args.command:
        return int(args.func(args))
    from freehand import connections
    cwd = Path.cwd()
    overrides = {k: v for k, v in (("model", args.session_model), ("reasoning_effort", args.session_effort),
                                    ("provider", args.provider), ("api_base", args.api_base),
                                    ("api_key_env", args.api_key_env), ("command_shell", args.command_shell),
                                    ("auth", args.auth), ("connection", args.connection)) if v is not None}
    if args.cont or args.resume is not None:
        return run_print(args.task, cwd, overrides, args.json, cont=args.cont, resume=args.resume, settings=settings)
    try:
        settings, overrides = _prepare_new_print(cwd, settings, overrides)
    except connections.WorkbenchError as exc:
        return _headless_error(str(exc), as_json=args.json)
    return run_print(args.task, cwd, overrides, args.json, settings=settings, prepared=True)


def _prepare_new_print(cwd: Path, settings: dict, overrides: dict) -> tuple[dict, dict]:
    """Validate the new route for both ordinary launches and continuations without history."""
    from freehand import connections, session
    overrides = overrides.copy()
    if "connection" in overrides:
        settings = connections.select_for_session(settings, overrides.pop("connection"))
        # * An explicit selection excludes model preferences inferred from a different saved profile.
        overrides["connection_id"] = settings["active_connection"]
    if "api_key_env" in overrides:
        if not overrides["api_key_env"].strip():
            raise connections.WorkbenchError("Supply a variable name with --api-key-env.")
        overrides.setdefault("auth", "api_key")
    elif "connection_id" in overrides:
        # * A new address must not silently enable sign-in or downgrade a selected plan to an unsigned call.
        overrides.setdefault("auth", session.active_profile(settings).get("auth") or "auto")
    probe = session.new_config(cwd, interactive=False, settings=settings, overrides=overrides)
    connections.check_session_route(probe, session.active_profile(settings), overrides)
    if effort := overrides.get("reasoning_effort"):
        offered = session.model_efforts(probe)
        if effort not in offered:
            message = (f"{probe['model']} takes the reasoning effort {', '.join(offered)}." if offered else
                       f"The reasoning effort of {probe['model']} cannot be set.")
            raise connections.WorkbenchError(message)
    return settings, overrides


if __name__ == "__main__":
    sys.exit(main())
