"""Getting set up and scripting: settings that cannot be read, credentials (none, saved keys), headless sessions."""
from __future__ import annotations

import io
import json
import os
import stat
import sys
from contextlib import closing
from pathlib import Path

import pytest

from fakes import FakeResponses, call, meta, say
from freehand import cli, control, headless, model_catalog, session
from freehand.runtime import auth, providers
from freehand.runtime.agent import Agent


# ---- settings ------------------------------------------------------------------------------------------------------ #
def test_settings_that_are_not_valid_json_stop_the_command_line_and_are_never_written_over(isolated_home, capsys):
    isolated_home.mkdir(parents=True)
    broken = '{"model": "gpt-6-astra", "gateway": {"api_base": "http://127.0.0.1:4000/v1"},\n "theme": "dark",}\n'
    (isolated_home / "config.json").write_text(broken)

    if os.name != "nt":
        assert cli.main(["sessions"]) == 2
        err = capsys.readouterr().err
        assert "config.json is not valid JSON (line 2, column " in err and "Fix it" in err
    with pytest.raises(session.SettingsError):
        session.save_setting("theme", "light")
    assert (isolated_home / "config.json").read_text() == broken
    assert session.load_settings() == {}


def test_settings_must_be_a_json_object(isolated_home, capsys):
    isolated_home.mkdir(parents=True)
    (isolated_home / "config.json").write_text('["model"]\n')
    assert cli.main(["status"]) == 2
    assert "must hold a JSON object" in capsys.readouterr().err


def test_a_setting_is_saved_next_to_the_others(isolated_home):
    session.save_setting("model", "gpt-6-astra")
    session.save_setting("theme", "light")
    saved = json.loads((isolated_home / "config.json").read_text())
    assert saved["theme"] == "light" and "model" not in saved
    assert saved["connections"][saved["active_connection"]]["config"] == {"model": "gpt-6-astra"}
    names = sorted(p.name for p in isolated_home.iterdir())
    assert "config.json" in names and not any(n.endswith(".tmp") for n in names)   # no temporary file is left


# ---- credentials --------------------------------------------------------------------------------------------------- #
def test_print_mode_without_credentials_says_how_to_get_them_and_sends_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("KIMI_CODE_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)
    assert cli.main(["-p", "say hi"]) == 2
    err = capsys.readouterr().err
    if os.name != "nt":
        assert "freehand login openai" in err and "freehand login kimi-coding" in err
    assert cli.main(["--provider", "openai-chat", "--model", "k3.1-pro",
                     "--api-base", "https://api.kimi.ai/coding/v1", "-p", "say hi"]) == 2
    assert "freehand login kimi-coding" in capsys.readouterr().err
    assert not list(session.sessions_dir().iterdir())                         # no session is left behind


def test_a_gateway_or_a_local_server_needs_no_credentials():
    assert session.credentials_problem({"provider": "openai-responses", "api_base": "http://127.0.0.1:4000/v1"}) is None
    assert session.credentials_problem({"provider": "openai-chat", "api_base": "http://127.0.0.1:11434/v1"}) is None
    assert session.credentials_problem({"provider": "openai-responses", "auth": "none"}) is None
    assert "freehand login" in session.credentials_problem({"provider": "openai-responses"})


def test_status_names_the_credentials_without_showing_keys(tmp_path, isolated_home, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("KIMI_CODE_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-from-the-environment")
    auth.Store().set_api_key("KIMI_CODE_API_KEY", "sk-kimi-saved")
    skill = isolated_home / "skills" / "release"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: release\ndescription: Cut a release\n---\n")
    assert cli.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "KIMI_CODE_API_KEY: saved" in out and "OPENAI_API_KEY: environment" in out
    assert "sk-kimi-saved" not in out and "sk-from-the-environment" not in out
    assert cli.main(["skills"]) == 0
    assert "release" in capsys.readouterr().out


def test_status_names_the_key_in_use_the_way_the_credentials_list_does(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("GATEWAY_KEY", raising=False)
    auth.Store().set_api_key("GATEWAY_KEY", "sk-gw-test")
    auth.Store().set_api_key("OPENROUTER_API_KEY", "sk-ant-test")
    d = session.create(tmp_path, interactive=True, overrides={
        "provider": "openai-responses", "api_base": "http://127.0.0.1:4000", "api_key_env": "GATEWAY_KEY",
        "model": "claude-haiku-4-5"})
    agent = Agent(d)
    agent.load_config()
    assert "GATEWAY_KEY saved via 127.0.0.1:4000" in model_catalog.plan_text(agent)
    assert cli.main(["status"]) == 0
    creds = capsys.readouterr().out
    assert "GATEWAY_KEY: saved" in creds and "OPENROUTER_API_KEY: saved" in creds


def test_a_saved_api_key_signs_requests_and_is_never_printed(tmp_path, monkeypatch, capsys, isolated_home):
    monkeypatch.setattr(sys, "stdin", io.StringIO("sk-saved-key\n"))
    assert cli.main(["login", "openai"]) == 0
    if os.name != "nt":
        assert stat.S_IMODE((isolated_home / "auth.json").stat().st_mode) == 0o600
    assert providers.api_key("OPENAI_API_KEY") == "sk-saved-key"
    assert session.credentials_problem({"provider": "openai-responses"}) is None
    assert cli.main(["status"]) == 0
    out = capsys.readouterr()
    assert "API key OPENAI_API_KEY: saved" in out.out and "sk-saved-key" not in out.out + out.err

    srv = FakeResponses([[say("hi")]])
    try:
        session.save_setting("api_base", srv.url)
        session.save_setting("api_key_env", "OPENAI_API_KEY")       # named: another address is not sent it otherwise
        monkeypatch.chdir(tmp_path)
        assert cli.main(["-p", "say hi"]) == 0
        assert srv.headers[0]["Authorization"] == "Bearer sk-saved-key"
        monkeypatch.setenv("OPENAI_API_KEY", "sk-from-env")                   # the environment comes first
        assert cli.main(["-p", "say hi"]) == 0
        assert srv.headers[1]["Authorization"] == "Bearer sk-from-env"
    finally:
        srv.close()

    assert cli.main(["logout", "openai"]) == 0 and "Removed" in capsys.readouterr().out
    assert auth.Store().api_keys() == {}


def test_the_only_credential_decides_the_provider_of_new_sessions(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("KIMI_CODE_API_KEY", raising=False)
    session.save_setting("model", "gpt-6-astra")                              # set for the provider before it
    monkeypatch.setattr(sys, "stdin", io.StringIO("sk-kimi-saved\n"))
    assert cli.main(["login", "kimi-coding"]) == 0
    assert "Kimi Coding" in capsys.readouterr().out
    settings = session.load_settings()
    profile = session.active_profile(settings)
    assert profile["provider"] == "openai-chat" and profile["model"] == "k3.1-pro"
    assert settings["connections"]["current"]["config"]["model"] == "gpt-6-astra"
    cfg = json.loads((session.create(tmp_path, interactive=True) / "config.json").read_text())
    assert cfg["provider"] == "openai-chat" and cfg["model"] == "k3.1-pro"

    monkeypatch.setattr(sys, "stdin", io.StringIO("sk-openai\n"))             # a second one changes nothing by itself
    assert cli.main(["login", "openai"]) == 0
    assert session.active_profile()["provider"] == "openai-chat" and "--default" in capsys.readouterr().out
    monkeypatch.setattr(sys, "stdin", io.StringIO("sk-openai\n"))
    assert cli.main(["login", "openai", "--default"]) == 0
    assert session.active_profile()["provider"] == "openai-responses"


def test_a_key_for_another_service_is_saved_under_the_name_config_json_uses(monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO("gw-key\n"))
    assert cli.main(["login", "--key-env", "GATEWAY_API_KEY"]) == 0
    assert providers.api_key("GATEWAY_API_KEY") == "gw-key"
    assert '"api_key_env": "GATEWAY_API_KEY"' in capsys.readouterr().out
    assert cli.main(["logout", "--key-env", "GATEWAY_API_KEY"]) == 0 and providers.api_key("GATEWAY_API_KEY") is None


def test_a_message_without_credentials_is_not_sent(tmp_path, monkeypatch):
    monkeypatch.delenv("KIMI_CODE_API_KEY", raising=False)
    auth.Store().set_api_key("OPENAI_API_KEY", "sk-about-to-go")
    with closing(control.Controller(session.create(tmp_path, interactive=True), tmp_path)) as controller:
        auth.Store().set_api_key("OPENAI_API_KEY", None)
        with pytest.raises(control.ControlError):
            controller.send("hello there")
        assert not controller.busy and not controller.agent.meta["model_calls"] and not controller.asked()


# ---- what the first message carries -------------------------------------------------------------------------------- #
def test_the_persons_own_instructions_come_before_the_projects(tmp_path, isolated_home):
    (tmp_path / "AGENTS.md").write_text("project rules")
    plain = session.context_block(tmp_path)
    assert "user_instructions" not in plain and "<skills>" not in plain       # nothing there, nothing added
    isolated_home.mkdir(parents=True, exist_ok=True)
    (isolated_home / "AGENTS.md").write_text("always answer in French\n")
    block = session.context_block(tmp_path)
    mine = isolated_home / "AGENTS.md"
    assert f'<user_instructions path="{mine}">\nalways answer in French\n</user_instructions>' in block
    assert block.index("always answer in French") < block.index("project rules")
    assert "always answer in French" in session.context_block(tmp_path, project=False)   # theirs, whatever the folder


def test_skills_are_named_with_their_description_and_the_projects_only_in_a_trusted_folder(
        tmp_path, isolated_home, capsys, monkeypatch):
    mine = isolated_home / "skills" / "release"
    mine.mkdir(parents=True)
    (mine / "SKILL.md").write_text("---\nname: release\ndescription: >\n  Cut a release:\n  tag, build, publish.\n"
                                   "---\n# Steps\n")
    theirs = tmp_path / ".agents" / "skills" / "db-migrations"
    theirs.mkdir(parents=True)
    (theirs / "SKILL.md").write_text('---\ndescription: "Write and test a schema migration"\n---\nbody\n')
    (tmp_path / ".agents" / "skills" / "not-a-skill").mkdir()

    found = session.skills(tmp_path)
    assert [(s["name"], s["description"]) for s in found] == [
        ("release", "Cut a release: tag, build, publish."), ("db-migrations", "Write and test a schema migration")]
    block = session.context_block(tmp_path)
    assert f"- release: Cut a release: tag, build, publish. ({mine / 'SKILL.md'})" in block
    assert f"- db-migrations: Write and test a schema migration ({theirs / 'SKILL.md'})" in block
    assert "# Steps" not in block                                             # the model reads a skill when it wants it
    untrusted = session.context_block(tmp_path, project=False)
    assert "release" in untrusted and "db-migrations" not in untrusted

    monkeypatch.chdir(tmp_path)
    assert cli.main(["skills"]) == 0
    out = capsys.readouterr().out
    assert "release" in out and "db-migrations" not in out                    # undecided folder: project skills omitted
    session.set_trust(tmp_path, True)
    assert cli.main(["skills"]) == 0
    out = capsys.readouterr().out
    assert "release" in out and "db-migrations" in out and str(theirs / "SKILL.md") in out


# ---- headless ------------------------------------------------------------------------------------------------------ #
def test_print_mode_expands_slash_commands_that_are_messages(tmp_path, monkeypatch):
    (auth.home() / "commands").mkdir(parents=True)
    (auth.home() / "commands" / "fix-issue.md").write_text("Fix issue $ARGUMENTS, with a test.")
    work = tmp_path / "work"
    (work / ".freehand" / "commands").mkdir(parents=True)
    (work / ".freehand" / "commands" / "theirs.md").write_text("The project's own way.")
    srv = FakeResponses([[say("one")], [say("two")], [say("three")], [say("four")]])
    try:
        session.save_setting("api_base", srv.url)
        monkeypatch.chdir(work)
        assert cli.main(["-p", "/fix-issue 42"]) == 0                     # a new session's task
        assert cli.main(["-c", "-p", "/review"]) == 0                     # a message to an earlier session
        assert cli.main(["-c", "-p", "/theirs"]) == 0                     # undecided folder: its commands stay out
        assert cli.main(["-c", "-p", "/fix-issue"]) == 0                  # without arguments
    finally:
        srv.close()
    users = [i["content"][0]["text"] for i in srv.requests[3]["input"] if i.get("role") == "user"]
    assert users[0].endswith("\n\nFix issue 42, with a test.\n") and "/fix-issue" not in users[0]
    assert "Do not change any file." in users[1] and not users[1].startswith("/review")
    assert users[2] == "/theirs"
    assert users[3].startswith("Fix issue ")


def test_print_mode_uses_a_trusted_projects_commands(tmp_path, monkeypatch):
    (tmp_path / ".freehand" / "commands").mkdir(parents=True)
    (tmp_path / ".freehand" / "commands" / "theirs.md").write_text("The project's own way.")
    session.set_trust(tmp_path, True)
    srv = FakeResponses([[say("done")]])
    try:
        session.save_setting("api_base", srv.url)
        monkeypatch.chdir(tmp_path)
        assert cli.main(["-p", "/theirs now"]) == 0
    finally:
        srv.close()
    task = srv.requests[0]["input"][0]["content"][0]["text"]
    assert task.endswith("The project's own way.\n\nnow\n")


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"], ids=["utf8", "utf8-bom"])
def test_print_mode_injects_a_global_skill_into_new_and_continued_sessions(tmp_path, monkeypatch, encoding):
    skill = Path.home() / ".agents" / "skills" / "release-digest" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    details = "Compare the release notes with the changelog and group entries by audience. " * 8
    description = details + "Give the commit range last."
    markdown = "# Draft a release digest\n\n```text\nexample: $ARGUMENTS\n```\n\nList skipped entries separately.\n"
    skill.write_text(
        "---\nname: release-digest\ndisable-model-invocation: true\ndescription: >\n"
        f"  {details.rstrip()}\n  Give the commit range last.\n---\n{markdown}", encoding=encoding)

    fresh, resumed = "/release-digest version 3", "/release-digest version 2"
    srv = FakeResponses([[say("Ready")], [say("Earlier digest")], [say("Latest digest")]])
    try:
        session.save_setting("api_base", srv.url)
        monkeypatch.chdir(tmp_path)
        assert cli.main(["--no-tools", "-p", "List the current version"]) == 0
        assert cli.main(["--no-tools", "-c", "-p", resumed]) == 0
        assert cli.main(["--no-tools", "-p", fresh]) == 0
    finally:
        srv.close()

    first = srv.requests[0]["input"][0]["content"][0]["text"]
    assert "release-digest" not in first and description not in first and markdown not in first
    for request, invocation in zip(srv.requests[1:], (resumed, fresh), strict=True):
        user_text = [item["content"][0]["text"] for item in request["input"] if item.get("role") == "user"][-1]
        assert user_text.count(str(skill)) == 1
        path_at = user_text.index(str(skill))
        description_at = user_text.index(description, path_at + len(str(skill)))
        markdown_at = user_text.index(markdown, description_at + len(description))
        assert user_text.rstrip().endswith(invocation)
        assert user_text.index(invocation) > markdown_at + len(markdown)


@pytest.mark.parametrize(("trusted", "selected"), [(False, "personal"), (True, "project")])
def test_print_mode_resolves_a_skill_using_personal_priority_and_project_trust(
        tmp_path, isolated_home, monkeypatch, trusted, selected):
    roots = {"shared": Path.home() / ".agents" / "skills", "personal": isolated_home / "skills",
             "project": tmp_path / ".agents" / "skills"}
    descriptions = {"shared": "Use the shared rules", "personal": "Use personal rules",
                    "project": 'Label project results as "ready"'}
    for source, root in roots.items():
        skill = root / "format-report" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text(f"---\ndescription: {descriptions[source]}\n---\n# {source} report rules\n", encoding="utf-8")

    srv = FakeResponses([[say("Done")]])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(tmp_path, trusted)
        monkeypatch.chdir(tmp_path)
        assert cli.main(["--no-tools", "-p", "/format-report"]) == 0
    finally:
        srv.close()

    text = srv.requests[0]["input"][0]["content"][0]["text"]
    _, context_end, task = text.partition("</context>")
    assert context_end and f"# {selected} report rules" in task
    assert str(roots[selected] / "format-report" / "SKILL.md") in task
    assert descriptions[selected] in task
    assert all(descriptions[source] not in text for source in roots if source != selected)


def test_print_mode_keeps_an_indented_separator_in_a_skill_description(tmp_path, isolated_home, monkeypatch):
    skill = isolated_home / "skills" / "verify-release" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\ndescription: >-\n  Verify the package signature.\n  ---\n  Check the release manifest.\n"
                     "---\n# List verification results\n", encoding="utf-8")
    srv = FakeResponses([[say("Verification reported.")]])
    try:
        session.save_setting("api_base", srv.url)
        monkeypatch.chdir(tmp_path)
        assert cli.main(["--no-tools", "-p", "/verify-release"]) == 0
    finally:
        srv.close()

    text = srv.requests[0]["input"][0]["content"][0]["text"]
    _, context_end, task = text.partition("</context>")
    assert context_end and "# List verification results" in task
    assert "Verify the package signature. --- Check the release manifest." in " ".join(task.split())


def test_print_mode_continues_the_last_session_of_the_directory(tmp_path, monkeypatch, capsys):
    srv = FakeResponses([[say("first done")], [say("The second answer.")]])
    try:
        session.save_setting("api_base", srv.url)
        monkeypatch.chdir(tmp_path)
        assert cli.main(["-p", "first task"]) == 0
        assert cli.main(["-c", "--model", "other-model", "-p", "and now this"]) == 0
    finally:
        srv.close()
    assert capsys.readouterr().out == "first done\nThe second answer.\n"
    users = [i["content"][0]["text"] for i in srv.requests[1]["input"] if i.get("role") == "user"]
    assert users[0].endswith("first task\n") and users[1] == "and now this"
    assert srv.requests[1]["model"] == "other-model"
    found = session.for_cwd(tmp_path, interactive_only=False)
    assert len(found) == 1 and found[0]["meta"]["status"] == "idle"

    assert cli.main(["--resume", "no-such-session", "-p", "x"]) == 2


@pytest.mark.parametrize("previous_calls", [1, 2, 3])
def test_print_mode_resume_gets_a_full_max_turns_budget(tmp_path, monkeypatch, capsys, previous_calls):
    script = [[call("bash", k, command="true")] for k in range(1, previous_calls)]
    script += [[say("first done")], [call("bash", previous_calls, command="true")], [say("second done")]]
    srv = FakeResponses(script)
    try:
        session.save_setting("api_base", srv.url)
        monkeypatch.chdir(tmp_path)
        assert cli.main(["-p", "first task", "--json"]) == 0
        first = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        d = session.find(first[0]["id"])
        assert d is not None and meta(d)["turn"] == previous_calls
        config_path = d / "config.json"
        config = json.loads(config_path.read_text())
        config["max_turns"] = 2
        config_path.write_text(json.dumps(config))

        monkeypatch.setattr(sys, "stdin", io.StringIO("second task\n"))
        assert cli.main(["--resume", d.name, "-p", "-", "--json"]) == 0
        second = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    finally:
        srv.close()
    assert first[-1]["status"] == "done"
    assert second[0]["id"] == first[0]["id"] and second[0]["resumed"] is True
    assert second[-1]["status"] == "replied" and second[-1]["summary"] == "second done"
    assert second[-1]["usage"]["model_calls"] == previous_calls + 2
    assert meta(d)["turn"] == len(srv.requests) == previous_calls + 2
    assert meta(d)["status"] == "idle"
    users = [i["content"][0]["text"] for i in srv.requests[previous_calls]["input"] if i.get("role") == "user"]
    assert len(users) == 2 and users[0].endswith("first task\n") and users[1] == "second task"
    assert any(i.get("role") == "assistant" and i["content"][0]["text"] == "first done"
               for i in srv.requests[previous_calls]["input"])


def test_print_mode_reads_the_task_from_standard_input(tmp_path, monkeypatch, capsys):
    srv = FakeResponses([[say("read it")]])
    try:
        session.save_setting("api_base", srv.url)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(sys, "stdin", io.StringIO("explain this failure:\nTraceback ...\n"))
        assert cli.main(["-p", "-"]) == 0
        monkeypatch.setattr(sys, "stdin", io.StringIO(""))
        assert cli.main(["-p", "-"]) == 2
    finally:
        srv.close()
    assert srv.requests[0]["input"][0]["content"][0]["text"].endswith("explain this failure:\nTraceback ...\n")
    assert len(srv.requests) == 1


def test_the_json_stream_opens_with_the_session_and_closes_with_the_result(tmp_path, monkeypatch, capsys):
    srv = FakeResponses([[call("bash", 1, command="echo hi")], [say("said hi")], [say("Again.")]])
    try:
        session.save_setting("api_base", srv.url)
        monkeypatch.chdir(tmp_path)
        assert cli.main(["-p", "say hi", "--json"]) == 0
        first = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        assert cli.main(["-c", "-p", "again", "--json"]) == 0
        second = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    finally:
        srv.close()
    assert first[0]["type"] == "session" and first[0]["schema"] == 1 and first[0]["resumed"] is False
    assert [e["type"] for e in first if e["type"] in ("tool_start", "tool_end")] == ["tool_start", "tool_end"]
    assert first[-1]["type"] == "result" and first[-1]["status"] == "done" and first[-1]["summary"] == "said hi"
    assert second[0]["id"] == first[0]["id"] and second[0]["resumed"] is True
    assert second[-1]["status"] == "replied" and second[-1]["summary"] == "Again."


def test_signing_in_over_ssh_says_how_the_browser_gets_back_and_opens_none(monkeypatch, capsys):
    # The sign-in ends at 127.0.0.1 on the machine Freehand runs on; a browser on another computer cannot reach it.
    from freehand.runtime import auth
    seen = {}

    def fake_login(store, **kw):
        seen.update(kw)
        raise auth.AuthError("stopped by the test")
    monkeypatch.setattr(auth, "login", fake_login)
    monkeypatch.setenv("SSH_CONNECTION", "10.0.0.2 50000 10.0.0.3 22")
    assert cli.main(["login"]) == 1
    err = capsys.readouterr().err
    assert "ssh -L 1455:127.0.0.1:1455" in err
    opened = []
    seen["open_browser"]("https://example.invalid/") if seen["open_browser"] else opened.append(1)
    assert not opened                                    # nothing tries to open a browser on the remote machine
    monkeypatch.delenv("SSH_CONNECTION")
    monkeypatch.delenv("SSH_TTY", raising=False)
    assert cli.remote_sign_in() is None or "container" in cli.remote_sign_in()


def test_print_mode_writes_the_summary_to_stdout(tmp_path, monkeypatch, capsys):
    srv = FakeResponses([[call("bash", 1, command="echo hi")], [say("said hi")]])
    try:
        session.save_setting("api_base", srv.url)
        monkeypatch.chdir(tmp_path)
        assert cli.main(["-p", "say hi", "--model", "test-model"]) == 0
    finally:
        srv.close()
    captured = capsys.readouterr()
    assert captured.out == "said hi\n" and " ├─ $ echo hi" in captured.err
    assert srv.requests[0]["model"] == "test-model"
    assert srv.requests[0]["input"][0]["content"][0]["text"].endswith("</context>\n\nsay hi\n")


def test_renderer_shows_text_commands_output_and_context_edits():
    buf = io.StringIO()
    r = headless.PlainEvents(buf)
    r("stream", {"event": "response.output_text.delta", "data": {"delta": "Checking "}})
    r("stream", {"event": "response.output_text.delta", "data": {"delta": "the tests."}})
    r("stream", {"event": "response.output_item.done", "data": {}})
    r("tool_start", {"name": "bash", "args": {"command": "pytest -q", "timeout_s": 600}})
    r("tool_end", {"name": "bash", "args": {},
                   "result": "\n".join(f"line {i}" for i in range(20)) + "\n[exit 1, 2.0s]"})
    r("transcript_edit", {"when": "mid-turn", "before": 40, "after": 12})
    out = buf.getvalue()
    assert " ├─ Checking the tests." in out and " ├─ $ pytest -q · timeout 10m 00s" in out
    assert " │    line 0" in out and "… +15 lines" in out and "line 19" in out and "exit 1 · 2.0s" in out
    assert " ◆ The model edited its own context · 40 → 12 items" in out


def test_the_headless_summary_is_one_line_the_terminal_wraps(tmp_path):
    srv = FakeResponses([[say("done")]])
    try:
        session.save_setting("api_base", srv.url)
        d = session.create(tmp_path, interactive=False)
        buf = io.StringIO()
        headless.run_headless(d, stderr=buf, message="go")
    finally:
        srv.close()
    last = [line for line in buf.getvalue().splitlines() if "session " in line]
    assert last and last[-1].endswith(str(d)) and not last[-1].rstrip().endswith("·")


def test_windows_shows_web_and_headless_guidance_without_a_command(monkeypatch, capsys):
    monkeypatch.setattr(sys, "platform", "win32")
    rc = cli.main([])
    err = capsys.readouterr().err
    assert rc == 2 and "freehand web" in err and "freehand -p" in err
    # * Version lookup works without a command.
    with pytest.raises(SystemExit) as exc:
        cli.main(["--version"])
    assert exc.value.code == 0


def test_trace_finds_headless_session_in_cwd_and_check_keeps_toplevel_flags(tmp_path, isolated_home, monkeypatch,
                                                                            capsys):
    monkeypatch.chdir(tmp_path)
    srv = FakeResponses([[say("headless-done")]])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(tmp_path, True)
        rc = cli.main(["-p", "say hi"])
        assert rc == 0
        capsys.readouterr()
        if os.name == "nt":
            return  # * Native Windows supports headless runs but requires WSL for trace and check.
        # * `freehand trace --verify` with no ID must find the latest headless `-p` session in cwd.
        assert cli.main(["trace", "--verify"]) == 0
        out = capsys.readouterr().out
        assert "verified" in out.lower() or "ok" in out.lower() or "request" in out.lower()
    finally:
        srv.close()
    # * Top-level `--provider` / `--api-base` before `check` must not be overwritten by subparser defaults.
    monkeypatch.setenv("CUSTOM_CHECK_KEY", "sk-test")
    srv2 = FakeResponses([[say("ok")]])
    try:
        rc2 = cli.main(["--provider", "openai-responses", "--api-base", srv2.url,
                        "--api-key-env", "CUSTOM_CHECK_KEY", "--model", "gpt-6-astra", "check"])
        out2 = capsys.readouterr().out + capsys.readouterr().err
        assert "Not signed in" not in out2 and srv2.url in out2
        assert rc2 in (0, 1)
    finally:
        srv2.close()
