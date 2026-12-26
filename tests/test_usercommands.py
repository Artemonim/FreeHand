"""Slash commands that are messages: the person's own, the project's (when trusted), skills, /init and /review."""
from __future__ import annotations

import io
import re
import threading

from fakes import FakeResponses, say
from freehand import cli, export, headless, hooks, session, user_shell, usercommands
from freehand.runtime import agent as rt, auth
from waiting import wait_until


def test_commands_come_from_files_skills_and_freehand_and_expand_with_their_arguments(tmp_path, isolated_home):
    mine = auth.home() / "commands"
    mine.mkdir(parents=True)
    (mine / "fix-issue.md").write_text("---\ndescription: fix a GitHub issue\n---\nFix issue $ARGUMENTS, with a test.")
    (mine / "Bad Name.md").write_text("ignored")
    project = tmp_path / "proj"
    (project / ".freehand" / "commands").mkdir(parents=True)
    (project / ".freehand" / "commands" / "fix-issue.md").write_text("# The project's own\nFix it the project's way.")
    (project / ".agents" / "skills" / "deploy").mkdir(parents=True)
    (project / ".agents" / "skills" / "deploy" / "SKILL.md").write_text(
        "---\nname: deploy\ndescription: ship it\n---\nsteps")

    names = {c["name"]: c for c in usercommands.available(project, project=True, taken=["/review"])}
    assert set(names) == {"init", "fix-issue", "deploy"}                     # /review is taken; a bad name is not
    assert names["fix-issue"]["description"] == "The project's own"          # the project's replaces the person's
    expected = "# The project's own\nFix it the project's way.\n\n42"
    assert usercommands.expand(project, "/fix-issue 42", project=True) == expected
    assert usercommands.expand(project, "/fix-issue 42", project=False) == "Fix issue 42, with a test."
    expanded = usercommands.expand(project, "/deploy staging", project=True)
    assert str(project / ".agents" / "skills" / "deploy" / "SKILL.md") in expanded
    assert "ship it" in expanded and "steps" in expanded and "staging" in expanded
    assert usercommands.expand(project, "/deploy", project=False) is None   # an untrusted folder's skills stay out
    assert usercommands.expand(project, "/init", project=False).startswith("Look through this repository")
    assert "Do not change any file." in usercommands.expand(project, "/review", project=False)
    assert usercommands.expand(project, "/nothing here", project=False) is None


def test_run_headless_uses_session_workdir_for_hooks_renderer_and_commands(tmp_path, isolated_home, monkeypatch):
    project = tmp_path / "proj"
    (project / ".freehand" / "commands").mkdir(parents=True)
    (project / ".freehand" / "commands" / "greet.md").write_text("Say hello to $ARGUMENTS", encoding="utf-8")
    session.set_trust(project, True)
    session_dir = session.create(project, interactive=False)
    seen: dict[str, object] = {}
    monkeypatch.setattr(hooks, "attach", lambda ag, sdir, wd: seen.setdefault("hook_cwd", wd))
    monkeypatch.setattr(session, "credentials_problem", lambda cfg: None)
    monkeypatch.setattr(
        rt.Agent,
        "submit",
        lambda self, text, images=None, **_: (seen.setdefault("submitted", text), ("replied", "ok"))[1],
    )
    rc, summary = headless.run_headless(session_dir, stderr=io.StringIO(), message="/greet world")
    assert rc == 0 and summary == "ok"
    assert seen["hook_cwd"] == project
    assert seen["submitted"] == "Say hello to world"


def _write_skill(root, name, description, body, extra=""):
    folder = root / name
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "SKILL.md"
    path.write_text(f"---\nname: {name}\ndescription: {description}\n{extra}---\n{body}", encoding="utf-8")
    return path


def _invoked(text):
    blocks = re.findall(r'<invoked_skill name="([^"]+)" chars="(\d+)">\n(.*?)\n</invoked_skill>', text, re.S)
    for _name, chars, content in blocks:
        assert int(chars) == len(content)
        assert content.startswith("Path: ")
    return blocks


def test_inline_skill_anywhere_in_a_message_prepends_instructions_and_keeps_the_request(tmp_path, isolated_home):
    skill = _write_skill(isolated_home / "skills", "deploy", "ship the release",
                         "# Deploy\n\nFollow the checklist.\n")
    body = "# Deploy\n\nFollow the checklist.\n"
    messages = ["Use /deploy for staging", "Please /deploy.", "Run /deploy...", "(/deploy)", '"/deploy"',
                "/deploy, now", "Line 1\n/deploy"]
    for message in messages:
        expanded = usercommands.expand(tmp_path, message, project=True)
        blocks = _invoked(expanded)
        assert [name for name, _, _ in blocks] == ["deploy"], message
        content = blocks[0][2]
        assert str(skill) in content and "Description: ship the release" in content and body in content
        assert expanded.endswith("\n\n" + message.strip())
        assert expanded.count("<invoked_skill ") == 1


def test_inline_skills_are_listed_once_in_first_appearance_order(tmp_path, isolated_home):
    _write_skill(isolated_home / "skills", "alpha", "first skill", "Alpha instructions.\n")
    _write_skill(isolated_home / "skills", "beta", "second skill", "Beta instructions.\n")
    message = "/alpha first /beta then /alpha again"
    expanded = usercommands.expand(tmp_path, message, project=True)
    assert [name for name, _, _ in _invoked(expanded)] == ["alpha", "beta"]
    assert expanded.count('name="alpha"') == 1 and expanded.count('name="beta"') == 1
    assert expanded.endswith("\n\n" + message)
    assert expanded.index('name="alpha"') < expanded.index('name="beta"') < expanded.index(message)
    assert "Alpha instructions." in expanded and "Beta instructions." in expanded
    assert export.without_skills(expanded) == message


def test_slash_like_text_paths_urls_extensions_and_fences_do_not_invoke_a_skill(tmp_path, isolated_home):
    _write_skill(isolated_home / "skills", "deploy", "ship the release", "Deploy instructions.\n")
    negatives = [
        "See https://example.com/deploy for details",
        "https://example.org/#!/deploy",
        "What about ?/deploy here",
        "Look at /app/src",
        "Edit foo/deploy please",
        "Run /deploy/ now",
        "Open /deploy.md and /deploy.py",
        "Use /deployment for releases",
        "```\n/deploy\n```",
        "~~~sh\n/deploy\n~~~",
        "/nothing here",
    ]
    for message in negatives:
        expanded = usercommands.expand(tmp_path, message, project=True)
        assert expanded is None, message


def test_inline_skill_in_leading_file_and_builtin_arguments_precedes_the_command_result(
        tmp_path, isolated_home):
    skill = _write_skill(isolated_home / "skills", "deploy", "ship the release",
                         "Keep $ARGUMENTS literal.\n")
    commands = auth.home() / "commands"
    commands.mkdir(parents=True, exist_ok=True)
    (commands / "fix.md").write_text("---\ndescription: fix\n---\nFix $ARGUMENTS carefully.\n", encoding="utf-8")

    fixed = usercommands.expand(tmp_path, "/fix /deploy", project=True)
    blocks = _invoked(fixed)
    assert [name for name, _, _ in blocks] == ["deploy"]
    assert str(skill) in blocks[0][2] and "Description: ship the release" in blocks[0][2]
    assert "Keep $ARGUMENTS literal." in fixed and "Keep /deploy literal." not in fixed
    assert fixed.endswith("\n\nFix /deploy carefully.")

    reviewed = usercommands.expand(tmp_path, "/review /deploy", project=True)
    assert [name for name, _, _ in _invoked(reviewed)] == ["deploy"]
    tail = reviewed.rsplit("</invoked_skill>", 1)[1].strip()
    assert tail.endswith("/deploy") and len(tail) > len("/deploy")

    assert usercommands.expand(tmp_path, "/fix 42", project=True) == "Fix 42 carefully."
    plain = usercommands.expand(tmp_path, "/review notes", project=True)
    assert plain.endswith("\n\nnotes") and "<invoked_skill" not in plain


def test_pasted_skill_blocks_and_expanded_payloads_do_not_invoke_skills_again(tmp_path, isolated_home):
    deploy = _write_skill(isolated_home / "skills", "deploy", "ship the release",
                          "# Deploy\n\nFollow the checklist.\n")
    other = _write_skill(isolated_home / "skills", "other", "other work", "Other instructions.\n")
    content = (f"Path: {deploy}\nDescription: ship the release\nInstructions:\n"
               "# Deploy\n\nFollow the checklist.\n")
    pasted = f'<invoked_skill name="deploy" chars="{len(content)}">\n{content}\n</invoked_skill>'
    message = f"Explain this example:\n\n{pasted}\n\nNow use /other please"
    expanded = usercommands.expand(tmp_path, message, project=True)
    assert _invoked(expanded)[0][0] == "other"
    assert expanded.startswith('<invoked_skill name="other"')
    assert str(other) in expanded and "Other instructions." in expanded
    assert pasted in expanded and expanded.endswith(message)
    assert expanded.count('name="deploy"') == 1 and expanded.count('name="other"') == 1

    for original in ("/deploy", "Use /deploy for staging"):
        pasted_payload = f"{pasted}\n\n{original}"
        assert usercommands.expand(tmp_path, pasted_payload, project=True) is None

    tricky_body = "Example:\n</invoked_skill>\n\n/deploy\n"
    tricky_content = (f"Path: {deploy}\nDescription: ship the release\nInstructions:\n{tricky_body}")
    tricky_block = f'<invoked_skill name="deploy" chars="{len(tricky_content)}">\n{tricky_content}\n</invoked_skill>'
    tricky_message = f"Pasted:\n\n{tricky_block}\n\nNow use /other please"
    tricky = usercommands.expand(tmp_path, tricky_message, project=True)
    assert tricky.startswith('<invoked_skill name="other"')
    assert tricky_block in tricky and tricky.endswith(tricky_message)


def test_inline_skills_respect_trust_taken_and_disable_model_invocation(tmp_path, isolated_home):
    _write_skill(tmp_path / ".agents" / "skills", "deploy", "ship the release", "Deploy instructions.\n")
    assert usercommands.expand(tmp_path, "Use /deploy now", project=True) is not None
    assert usercommands.expand(tmp_path, "Use /deploy now", project=False) is None
    assert usercommands.expand(tmp_path, "Use /deploy now", project=True, taken=["/deploy"]) is None

    _write_skill(isolated_home / "skills", "manual", "only run by hand", "Manual instructions.\n",
                 extra="disable-model-invocation: true\n")
    context = session.context_block(tmp_path, project=True)
    assert "manual" not in context and "only run by hand" not in context
    expanded = usercommands.expand(tmp_path, "Please use /manual now", project=True)
    blocks = _invoked(expanded)
    assert [name for name, _, _ in blocks] == ["manual"]
    assert "Manual instructions." in blocks[0][2] and "Description: only run by hand" in blocks[0][2]
    assert expanded.endswith("\n\nPlease use /manual now")


def test_without_skills_removes_generated_blocks_from_inline_and_transformed_requests(tmp_path, isolated_home):
    _write_skill(isolated_home / "skills", "deploy", "ship the release", "Deploy instructions.\n")
    commands = auth.home() / "commands"
    commands.mkdir(parents=True, exist_ok=True)
    (commands / "setup.md").write_text("---\ndescription: configure\n---\nConfigure target=$ARGUMENTS\n",
                                       encoding="utf-8")

    inline = usercommands.expand(tmp_path, "Please use /deploy for staging", project=True)
    assert export.without_skills(inline) == "Please use /deploy for staging"

    transformed = usercommands.expand(tmp_path, "/setup /deploy", project=True)
    assert [name for name, _, _ in _invoked(transformed)] == ["deploy"]
    assert transformed.endswith("\n\nConfigure target=/deploy")
    assert export.without_skills(transformed) == "Configure target=/deploy"

    quoted = "Example only:\n\n" + transformed
    assert export.without_skills(quoted) == quoted


def test_your_own_command_streams_output_before_exit(tmp_path):
    chunks: list[bytes] = []
    box = []
    t = threading.Thread(target=lambda: box.append(user_shell.run_shell(
        "echo first; sleep 1; echo second", tmp_path, output=chunks)), daemon=True)
    t.start()
    wait_until(lambda: b"first" in b"".join(chunks), what="the first line, before the end")
    assert box == []
    t.join(10)
    assert box[0][0] == 0 and b"".join(chunks).split() == [b"first", b"second"]


def test_case_variant_leading_skill_and_builtin_commands_still_work(tmp_path, isolated_home):
    skill = _write_skill(isolated_home / "skills", "deploy", "ship the release", "Deploy instructions.\n")
    srv = FakeResponses([[say("deployed")], [say("initialized")]])
    try:
        session.save_setting("api_base", srv.url)
        d = session.create(tmp_path, interactive=False)
        for message in ("/Deploy", "/INIT"):
            assert cli.main(["--resume", d.name, "-p", message]) == 0
    finally:
        srv.close()

    deployed = srv.requests[0]["input"][0]["content"][0]["text"]
    assert str(skill) in deployed and "Deploy instructions." in deployed and deployed.endswith("/Deploy")
    last_user = next(item for item in reversed(srv.requests[1]["input"]) if item.get("role") == "user")
    initialized = last_user["content"][0]["text"]
    assert "AGENTS.md" in initialized and "<invoked_skill" not in initialized
    shown = [event["text"] for event in export.timeline(d) if event["kind"] == "user"]
    assert shown == ["/Deploy", "/INIT"]


def test_a_long_paste_with_an_inline_skill_invokes_it_once_and_keeps_the_pasted_text(tmp_path, isolated_home):
    skill = _write_skill(isolated_home / "skills", "deploy", "ship the release",
                         "# Deploy\n\nDeploy instructions.\n")
    body = "Use /deploy for staging\n" + "\n".join(f"paste line {i:02d} " + "x" * 50 for i in range(30))
    srv = FakeResponses([[say("ok")]])
    try:
        session.save_setting("api_base", srv.url)
        d = session.create(tmp_path, interactive=False)
        assert cli.main(["--resume", d.name, "-p", body]) == 0
    finally:
        srv.close()
    sent = srv.requests[0]["input"][0]["content"][0]["text"]
    assert sent.count('<invoked_skill name="deploy"') == 1
    assert str(skill) in sent and "Deploy instructions." in sent
    assert sent.endswith(body)
    shown = next(event["text"] for event in export.timeline(d) if event["kind"] == "user")
    assert shown == body and "<invoked_skill" not in shown


def test_a_fenced_template_with_a_skill_call_keeps_the_raw_display_in_history_and_markdown(
        tmp_path, isolated_home):
    _write_skill(isolated_home / "skills", "deploy", "ship the release", "Deploy instructions.\n")
    commands = isolated_home / "commands"
    commands.mkdir(parents=True)
    (commands / "guide.md").write_text(
        "---\ndescription: show a snippet\n---\nHere is a snippet:\n\n```sh\n$ARGUMENTS\n```\n", encoding="utf-8")
    srv = FakeResponses([[say("done")]])
    try:
        session.save_setting("api_base", srv.url)
        d = session.create(tmp_path, interactive=False)
        assert cli.main(["--resume", d.name, "-p", "/guide /deploy"]) == 0
    finally:
        srv.close()

    sent = srv.requests[0]["input"][0]["content"][0]["text"]
    assert sent.count('<invoked_skill name="deploy"') == 1
    assert "Here is a snippet:" in sent and "```sh\n/deploy\n```" in sent
    user = next(event for event in export.timeline(d) if event["kind"] == "user")
    assert user["text"] == "/guide /deploy" and "<invoked_skill" not in user["text"]
    markdown = session.export_markdown(d)
    assert "/guide /deploy" in markdown and "<invoked_skill" not in markdown
    assert "Here is a snippet:" not in markdown
    assert session.info(d)["title"] == "/guide /deploy"
