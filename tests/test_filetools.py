"""Offline model turns exercising native file tools against real files."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import codecs
import html
import io
import json
import os
from pathlib import Path
import re
import stat
from threading import Event

from markdown_it import MarkdownIt
import pytest

from conftest import symlink_or_skip
from fake_providers import FakeChat
from fakes import FakeResponses, call, expected_prompt, make_session, say, transcript
from freehand import export, headless, session
from freehand.runtime import filetools, fileread, providers, shellenv
from freehand.runtime.agent import Agent, Cancelled, tool_specs
from test_providers import cutoff_server


@pytest.fixture
def offline_model():
    with ExitStack() as resources:
        def start(script, server=FakeResponses):
            model = server(script)
            resources.callback(model.close)
            return model

        yield start


def _start(root):
    agent = Agent(root)
    agent.log_to_stderr = False
    agent.start()
    return agent


def _standalone(tmp_path, model, *, enabled=True, **settings):
    if enabled is not None:
        settings["file_tools"] = {"enabled": enabled}
    settings.setdefault("auth", "none")
    return _start(make_session(tmp_path, model.url, status_line=False, **settings))


def _journal(agent, kind):
    records = (agent.log_dir / "journal.jsonl").read_text(encoding="utf-8").splitlines()
    return [record for record in map(json.loads, records) if record["kind"] == kind]


def _response_outputs(items):
    return {item["call_id"]: item["output"] for item in items if item.get("type") == "function_call_output"}


def test_write_file_creates_parents_overwrites_large_utf8_and_appends(tmp_path, offline_model):
    relpath = "nested/资料/report.txt"
    target = tmp_path / "work" / relpath
    new_target = tmp_path / "work" / "missing" / "appended.txt"
    large = "Literal $HOME, `quotes`, naïve café and 🐚.\n" * 4096
    assert len(large.encode("utf-8")) > 100 * 1024
    steps = [
        (relpath, "сборка\r\nsecond", {}, target, "сборка\r\nsecond", True, 2),
        (str(target), large, {"mode": "overwrite"}, target, large, False, 4096),
        (relpath, "尾\r\n", {"mode": "append"}, target, large + "尾\r\n", False, 1),
        (str(new_target), "début\n", {"mode": "append"}, new_target, "début\n", True, 1),
    ]
    script = []
    for index, (path, content, options, *_) in enumerate(steps):
        script.extend([[call("write_file", index, description="Записать отчёт", path=path, content=content, **options)],
                       [say("Done")]])
    model = offline_model(script)
    agent = _standalone(tmp_path, model, enabled=None)
    assert agent.cfg["file_tools"] == {"enabled": True, "read_tools": True}
    events = []
    agent.observer = lambda kind, data: events.append((kind, data)) if kind.startswith("tool_") else None

    for _, _, _, destination, expected, _, _ in steps:
        assert agent.submit("Update the report")[0] == "replied"
        assert destination.read_bytes() == expected.encode("utf-8")

    calls, reports = _journal(agent, "tool_call"), _journal(agent, "tool_result")
    assert len(calls) == len(reports) == len(steps)
    assert [kind for kind, _ in events] == ["tool_start", "tool_end"] * len(steps)
    assert not _journal(agent, "tool_error")
    for index, (path, content, options, _, _, created, lines) in enumerate(steps):
        start, end = events[2 * index][1], events[2 * index + 1][1]
        logged, report = calls[index], reports[index]
        assert start["call_id"] == end["call_id"] == logged["call_id"] == report["call_id"]
        assert start["args"] == end["args"] == json.loads(logged["args"])
        assert start["args"]["description"] == "Записать отчёт"
        assert start["args"]["path"] == path and "content" not in start["args"]
        assert report["path"] == path and report["created"] is created
        assert report["bytes"] == len(content.encode("utf-8")) and report["lines"] == lines
        assert end["mode"] == report["mode"] == options.get("mode", "overwrite")
        result = _response_outputs(model.requests[2 * index + 1]["input"])[end["call_id"]]
        assert path in result and report["mode"] in result and len(result) < len(path) + 150
        assert re.search(rf"\b{len(content.encode('utf-8'))}\s+bytes\b", result)
        assert re.search(rf"\b{lines}\s+lines?\b", result)


@pytest.mark.parametrize("name", ["write_file", "edit_file"])
def test_atomic_file_tools_accept_long_existing_filenames(tmp_path, offline_model, name):
    path = "a" * 216 + ".txt"
    target = tmp_path / "work" / path
    if os.name == "nt":
        # * Address the file explicitly so Windows MAX_PATH policy cannot limit the total path in this test.
        path = str(target)
        if not path.startswith("\\\\?\\"):
            path = "\\\\?\\UNC\\" + path[2:] if path.startswith("\\\\") else "\\\\?\\" + path
        target = Path(path)
    args = {"content": "after\n"} if name == "write_file" else {
        "edits": [{"old_text": "before", "new_text": "after"}],
    }
    request = call(name, 1, description="Update the entry", path=path, **args)
    model = offline_model([[request], [say("Done")]])
    agent = _standalone(tmp_path, model)
    target.write_bytes(b"before\n")

    assert agent.submit("Update the entry")[0] == "replied"

    errors = [record["error"] for record in _journal(agent, "tool_error")]
    assert not errors, "\n".join(errors)
    assert target.read_bytes() == b"after\n"


@pytest.mark.parametrize(("name", "argument_patch", "field"), [
    ("write_file", {"description": None}, "description"),
    ("write_file", {"path": 123}, "path"),
    ("write_file", {"content": ["unusable"]}, "content"),
    ("write_file", {"mode": "replace"}, "mode"),
    ("write_file", {"unknown": True}, "argument"),
    ("edit_file", {"edits": {}}, "edits"),
    ("edit_file", {"edits": []}, "edits"),
    ("edit_file", {"edits": [{"old_text": "before"}]}, "new_text"),
    ("edit_file", {"edits": [{"old_text": "before", "new_text": "after", "replace_all": 1}]}, "replace_all"),
    ("edit_file", {"edits": [{"old_text": "before", "new_text": "after", "unknown": True}]}, "edits[0]"),
    ("write_file", None, "JSON"),
], ids=["description", "path", "content", "mode", "extra", "edits-type", "edits-empty",
        "missing-new", "replace-all-type", "extra-hunk-property", "truncated-json"])
def test_file_tool_rejects_invalid_streamed_arguments(tmp_path, offline_model, name, argument_patch, field):
    path, description = "check.txt", "Update the test file"
    args = {"content": "replacement"} if name == "write_file" else {
        "edits": [{"old_text": "before", "new_text": "after"}],
    }
    request = call(name, 1, **{"description": description, "path": path, **args, **(argument_patch or {})})
    if argument_patch is None:
        request["arguments"] = request["arguments"][:-1]
    model = offline_model([[request], [say("Done")]])
    agent = _standalone(tmp_path, model)
    target = tmp_path / "work" / path
    target.write_bytes(b"before")

    assert agent.submit("Try the operation")[0] == "replied"

    assert target.read_bytes() == b"before"
    error, = _journal(agent, "tool_error")
    assert error["tool"] == name and error["call_id"] == request["call_id"]
    result = _response_outputs(model.requests[1]["input"])[request["call_id"]]
    assert field.casefold() in result.casefold()
    assert not _journal(agent, "tool_result")


def test_edit_file_applies_hunks_in_order_and_reports_the_unified_diff(tmp_path, offline_model):
    edits = [{"old_text": "version=old", "new_text": "version=staged"},
             {"old_text": "version=staged", "new_text": "version=released"},
             {"old_text": "repeat=0", "new_text": "repeat=1", "replace_all": True},
             {"old_text": "remove=1\n", "new_text": ""}]
    model = offline_model([[call("edit_file", 1, description="Release configuration", path="settings", edits=edits)],
                           [say("Done")]])
    agent = _standalone(tmp_path, model)
    target = tmp_path / "work" / "settings"
    target.write_bytes(b"version=old\nrepeat=0\nkeep\nrepeat=0\nremove=1\n")
    ends = []
    agent.observer = lambda kind, data: ends.append(data) if kind == "tool_end" else None

    assert agent.submit("Release the settings")[0] == "replied"

    assert target.read_bytes() == b"version=released\nrepeat=1\nkeep\nrepeat=1\n"
    report, = _journal(agent, "tool_result")
    event, = ends
    assert report["edit_count"] == 4 and report["path"] == "settings"
    assert (event["added"], event["removed"]) == (3, 4)
    assert report["diff"] == event["diff"]
    changes = event["diff"].splitlines()
    assert changes[0].startswith("--- ") and changes[1].startswith("+++ ")
    assert "+version=released" in changes and "-version=old" in changes and "-remove=1" in changes
    assert changes.count("+repeat=1") == changes.count("-repeat=0") == 2
    logged, = _journal(agent, "tool_call")
    assert event["call_id"] == logged["call_id"] == report["call_id"]
    assert "edits" not in json.loads(logged["args"]) and "edits" not in event["args"]
    assert event["diff"] in _response_outputs(model.requests[1]["input"])[event["call_id"]]


def test_edit_file_reports_only_the_changed_line_in_a_repetitive_file(tmp_path, offline_model):
    path = "service.ini"
    request = call("edit_file", 1, description="Enable the service", path=path,
                   edits=[{"old_text": "enabled=false", "new_text": "enabled=true"}])
    model = offline_model([[request], [say("Done")]])
    agent = _standalone(tmp_path, model)
    target = tmp_path / "work" / path
    common = b"worker=local\n" * 128
    target.write_bytes(common + b"enabled=false\n" + common)

    assert agent.submit("Enable the service")[0] == "replied"

    assert target.read_bytes() == common + b"enabled=true\n" + common
    report, = _journal(agent, "tool_result")
    assert (report["added"], report["removed"]) == (1, 1)
    changes = _response_outputs(model.requests[1]["input"])[request["call_id"]].splitlines()
    assert "+enabled=true" in changes and "-enabled=false" in changes
    assert "+worker=local" not in changes and "-worker=local" not in changes


def test_edit_file_preserves_diff_offsets_across_a_shifted_repeated_block(tmp_path, offline_model):
    path = "service.ini"
    edits = [{"old_text": "start", "new_text": "new\ninserted"}, {"old_text": "end", "new_text": "finish"}]
    request = call("edit_file", 1, description="Update the service boundaries", path=path, edits=edits)
    model = offline_model([[request], [say("Done")]])
    agent = _standalone(tmp_path, model)
    target = tmp_path / "work" / path
    common = b"worker=local\n" * 256
    target.write_bytes(b"start\n" + common + b"end\n")

    assert agent.submit("Update the service boundaries")[0] == "replied"

    assert target.read_bytes() == b"new\ninserted\n" + common + b"finish\n"
    report, = _journal(agent, "tool_result")
    assert (report["added"], report["removed"]) == (3, 2)
    context = [" worker=local"] * 3
    assert report["diff"].splitlines() == [
        f"--- {path}", f"+++ {path}",
        "@@ -1,4 +1,5 @@", "-start", "+new", "+inserted", *context,
        "@@ -255,4 +256,4 @@", *context, "-end", "+finish",
    ]
    shown = _response_outputs(model.requests[1]["input"])[request["call_id"]]
    assert report["diff"] in shown and "\0" not in shown


def test_file_tools_render_compact_terminal_cards_and_safe_exports(tmp_path, offline_model):
    draft_name, release_name = "draft.txt", "release.txt"
    draft_title, release_title = "Create a rough draft", "Publish the release notes"
    draft_body = "Draft contents belong in the file only.\n"
    markup = "<em>published</em>\u2028literal"
    replacement = markup + "\n````"
    model = offline_model([[
        call("write_file", 1, description=draft_title, path=draft_name, content=draft_body),
        call("edit_file", 2, description=release_title, path=release_name,
             edits=[{"old_text": "unreleased", "new_text": replacement}]),
    ], [say("Done")]])
    root = make_session(tmp_path, model.url, auth="none", file_tools={"enabled": True})
    target = tmp_path / "work" / release_name
    target.write_bytes(b"unreleased\n")
    output = io.StringIO()

    code, _ = headless.run_headless(root, stderr=output, message="Prepare the release notes")

    assert code == 0
    assert (target.parent / draft_name).read_bytes() == draft_body.encode("utf-8")
    assert target.read_bytes() == (replacement + "\n").encode("utf-8")
    terminal = output.getvalue()
    document = export.export_html(root)
    markdown = session.export_markdown(root)
    for rendered in (terminal, document, markdown):
        assert all(value in rendered for value in (draft_title, release_title, draft_name, release_name, "+2/-1"))
        assert draft_body.rstrip() not in rendered
    assert markup not in terminal
    assert html.escape(markup) in document and markup not in document
    diff, = (token for token in MarkdownIt().parse(markdown) if token.type == "fence" and token.info == "diff")
    assert f"+{markup}\n+````\n" in diff.content and "-unreleased\n" in diff.content


@pytest.mark.parametrize("old, facts", [
    ("absent", ("0 matches",)),
    ("repeated", ("2 matches", "replace_all=true")),
    ("", ("old_text",)),
], ids=["zero-matches", "ambiguous-with-line-numbers", "invalid-second-hunk"])
def test_edit_file_rolls_back_the_batch_if_a_later_hunk_fails(tmp_path, offline_model, old, facts):
    edits = [{"old_text": "start", "new_text": "changed"}, {"old_text": old, "new_text": "changed"}]
    request = call("edit_file", 1, description="Update both fragments", path="sample", edits=edits)
    model = offline_model([[request], [say("Done")]])
    agent = _standalone(tmp_path, model)
    target = tmp_path / "work" / "sample"
    original = b"start\nrepeated\nseparator\nrepeated\n"
    target.write_bytes(original)

    assert agent.submit("Try both edits")[0] == "replied"

    assert target.read_bytes() == original
    error, = _journal(agent, "tool_error")
    assert error["call_id"] == request["call_id"] and "edits[1]" in error["error"]
    assert all(fact in error["error"] for fact in facts)
    if old == "repeated":
        assert re.search(r"\blines?\D+2\D+4\b", error["error"])


@pytest.mark.parametrize("original, reason", [(b"prefix\0suffix", "NUL"), (b"prefix\xffsuffix", "UTF-8")])
def test_edit_file_refuses_binary_or_invalid_utf8(tmp_path, offline_model, original, reason):
    request = call("edit_file", 1, path="data", description="Change prefix",
                   edits=[{"old_text": "prefix", "new_text": "changed"}])
    model = offline_model([[request], [say("Done")]])
    agent = _standalone(tmp_path, model)
    target = tmp_path / "work" / "data"
    target.write_bytes(original)

    assert agent.submit("Try to change the prefix")[0] == "replied"

    assert target.read_bytes() == original
    error, = _journal(agent, "tool_error")
    assert error["path"] == "data" and reason in error["error"]


@pytest.mark.parametrize("eol", ["\n", "\r\n"], ids=["LF", "CRLF"])
@pytest.mark.parametrize("bom", [b"", codecs.BOM_UTF8], ids=["no-bom", "bom"])
def test_edit_file_preserves_eol_bom_and_posix_file_mode(tmp_path, offline_model, eol, bom):
    request = call("edit_file", 1, path="text", description="Replace a multiline fragment",
                   edits=[{"old_text": "α\nβ", "new_text": "one\r\ntwo\n三"}])
    model = offline_model([[request], [say("Done")]])
    agent = _standalone(tmp_path, model)
    target = tmp_path / "work" / "text"
    target.write_bytes(bom + eol.join(["header", "α", "β", "tail"]).encode("utf-8"))
    if os.name == "posix":
        target.chmod(0o750)

    assert agent.submit("Replace the fragment")[0] == "replied"

    assert target.read_bytes() == bom + eol.join(["header", "one", "two", "三", "tail"]).encode("utf-8")
    if os.name == "posix":
        assert stat.S_IMODE(target.stat().st_mode) == 0o750


def test_edit_file_caps_inline_diff_and_retains_full_diff_on_disk(tmp_path, offline_model):
    before = [f"old {index:04d}\n" for index in range(200)]
    after = [f"new {index:04d}\n" for index in range(200)]
    request = call("edit_file", 1, description="Rewrite the entries", path="series.txt",
                   edits=[{"old_text": "".join(before), "new_text": "".join(after)}])
    model = offline_model([[request], [say("Done")]])
    cap = 280
    agent = _standalone(tmp_path, model, tool_output_max_chars=cap)
    target = tmp_path / "work" / "series.txt"
    target.write_bytes("".join(before).encode("utf-8"))

    assert agent.submit("Replace the entries")[0] == "replied"

    assert target.read_bytes() == "".join(after).encode("utf-8")
    report, = _journal(agent, "tool_result")
    assert (report["added"], report["removed"]) == (200, 200)
    output, = (agent.log_dir / "outputs").iterdir()
    shown = _response_outputs(model.requests[1]["input"])[request["call_id"]]
    assert str(output) in shown and len(shown.replace(str(output), "")) < 2 * cap
    assert "old 0100" not in shown and "new 0100" not in shown
    full = output.read_text(encoding="utf-8").splitlines()
    assert [line[1:] for line in full if line.startswith("-old ")] == [line.rstrip("\n") for line in before]
    assert [line[1:] for line in full if line.startswith("+new ")] == [line.rstrip("\n") for line in after]


class _SnapshotGate(Event):
    def __init__(self):
        super().__init__()
        self.waiting = Event()

    def wait(self, timeout=None):
        self.waiting.set()
        return super().wait(timeout)


@pytest.mark.parametrize("tool", ["write_file", "edit_file"])
@pytest.mark.parametrize("cancel", [False, True], ids=["release", "cancel"])
def test_file_tool_waits_for_snapshot_and_honors_cancellation(tmp_path, offline_model, tool, cancel):
    args = {"content": "after"} if tool == "write_file" else {
        "edits": [{"old_text": "before", "new_text": "after"}],
    }
    request = call(tool, 1, description="Update the file", path="snapshot/target", **args)
    model = offline_model([[request], [say("Done")]])
    agent = _standalone(tmp_path, model)
    target = tmp_path / "work" / "snapshot" / "target"
    if tool == "edit_file":
        target.parent.mkdir()
        target.write_bytes(b"before")
    gate = _SnapshotGate()
    agent.tools_gate = gate

    with ThreadPoolExecutor(max_workers=1) as executor:
        turn = executor.submit(agent.submit, "Update after the snapshot")
        try:
            assert gate.waiting.wait(10)
            if tool == "write_file":
                assert not target.parent.exists()
            else:
                assert target.read_bytes() == b"before"
            if cancel:
                agent.cancel()
                with pytest.raises(Cancelled):
                    turn.result(timeout=10)
            else:
                gate.set()
                assert turn.result(timeout=10)[0] == "replied"
        finally:
            gate.set()

    if cancel:
        if tool == "write_file":
            assert not target.parent.exists()
        else:
            assert target.read_bytes() == b"before"
        error, = _journal(agent, "tool_error")
        assert error["call_id"] == request["call_id"] and error["status"] == "cancelled"
        assert request["call_id"] in _response_outputs(transcript(agent.h))
    else:
        assert target.read_bytes() == b"after"


@pytest.mark.parametrize("no_tools", [False, True], ids=["explicit-off", "no-tools"])
def test_file_tool_guards_block_unadvertised_calls(tmp_path, offline_model, monkeypatch, no_tools):
    model = offline_model([[
        call("write_file", 1, description="Create an item", path="unexpected", content="check"),
        call("edit_file", 2, description="Change an item", path="existing",
             edits=[{"old_text": "keep", "new_text": "changed"}]),
    ], [say("Done")]])
    if no_tools:
        monkeypatch.setenv(shellenv.ENV_DISABLE_TOOLS, "1")
    else:
        session.write_settings({"file_tools": {"enabled": True}})
    agent = _standalone(tmp_path, model, enabled=no_tools, bash_jobs={"enabled": False},
                        checkpoint_tool={"enabled": False}, todo_tool={"enabled": False},
                        session_history={"enabled": False}, timer_tool={"enabled": False})
    target = tmp_path / "work" / "existing"
    target.write_bytes(b"keep")
    assert agent.tools == ([] if no_tools else tool_specs(agent.user))
    if not no_tools:
        assert agent.prompt == expected_prompt(agent.h, agent.provider.image_part)

    assert agent.submit("Try both file tools")[0] == "replied"

    assert target.read_bytes() == b"keep" and not (target.parent / "unexpected").exists()
    errors = _journal(agent, "tool_error")
    assert [error["tool"] for error in errors] == ["write_file", "edit_file"]
    assert set(_response_outputs(model.requests[1]["input"])) == {error["call_id"] for error in errors}


def test_managed_session_refreshes_file_tools_between_turns_with_local_override(tmp_path, offline_model):
    model = offline_model([[say("Done")]] * 4)
    home_files = {"future_setting": {"keep": "value"}}
    session.write_settings({"api_base": model.url, "model": "fake", "auth": "none", "file_tools": home_files,
                            "bash_jobs": {"enabled": False}, "checkpoint_tool": {"enabled": False}})
    work = tmp_path / "work"
    work.mkdir()
    root = session.create(work, interactive=False)
    agent = _start(root)
    config_path = root / "config.json"
    assert agent.submit("Use inherited settings")[0] == "replied"

    session.save_file_tools_settings({"enabled": False})
    assert session.read_settings()["file_tools"] == {**home_files, "enabled": False}
    assert agent.submit("Use the updated settings")[0] == "replied"

    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["file_tools"] = {"enabled": True}
    config_path.write_text(json.dumps(config), encoding="utf-8")
    assert agent.submit("Use session settings")[0] == "replied"

    del config["file_tools"]
    config_path.write_text(json.dumps(config), encoding="utf-8")
    assert agent.submit("Return to inherited settings")[0] == "replied"

    names = {"write_file", "edit_file"}
    requested = [{tool["name"] for tool in req["tools"]} & names for req in model.requests]
    assert requested == [names, set(), names, set()]
    on, off, override, inherited = [req["instructions"] for req in model.requests]
    assert on == override and off == inherited
    assert on.startswith(off)
    note = on[len(off):].strip()
    assert 2 <= len(note.splitlines()) <= 4 and all(name in note for name in names)


@pytest.mark.parametrize("provider", [providers.RESPONSES, providers.CHAT])
def test_provider_file_tools_keep_optional_fields_and_return_results(tmp_path, offline_model, monkeypatch, provider):
    write = {"description": "Create a draft", "path": "draft", "content": "before\n"}
    edit = {"description": "Finish the draft", "path": "draft", "edits": [{"old_text": "before", "new_text": "after"}]}
    calls = [("write_file", write), ("edit_file", edit)]
    if provider == providers.RESPONSES:
        model = offline_model([[call(name, n, **args) for n, (name, args) in enumerate(calls)], [say("Done")]])
    else:
        model = offline_model([{"tool_calls": calls}, {"content": "Done"}], FakeChat)
    monkeypatch.setenv("FREEHAND_TEST_FILETOOLS_KEY", "test-key")
    agent = _standalone(tmp_path, model, provider=provider, auth="api_key", api_key_env="FREEHAND_TEST_FILETOOLS_KEY")

    assert agent.submit("Create and edit the draft")[0] == "replied"

    assert (tmp_path / "work" / "draft").read_bytes() == b"after\n"
    first, second = model.requests
    tools = [tool["function"] if provider == providers.CHAT else tool for tool in first["tools"]]
    files = {tool["name"]: tool for tool in tools if tool["name"] in {"write_file", "edit_file"}}
    assert files.keys() == {"write_file", "edit_file"}
    if provider == providers.RESPONSES:
        assert all(tool["strict"] is False for tool in files.values())
    write_schema, edit_schema = files["write_file"]["parameters"], files["edit_file"]["parameters"]
    for schema, required in [(write_schema, {"description", "path", "content"}),
                             (edit_schema, {"description", "path", "edits"})]:
        assert set(schema["required"]) == required and schema["additionalProperties"] is False
        assert schema["properties"]["description"]["type"] == schema["properties"]["path"]["type"] == "string"
    assert write_schema["properties"]["content"]["type"] == "string"
    assert set(write_schema["properties"]["mode"]["enum"]) == {"overwrite", "append"}
    edits = edit_schema["properties"]["edits"]
    assert edits["type"] == "array" and edits["minItems"] == 1
    item = edits["items"]
    assert set(item["required"]) == {"old_text", "new_text"} and item["additionalProperties"] is False
    assert item["properties"]["replace_all"]["type"] == "boolean"
    assert item["properties"]["old_text"]["type"] == item["properties"]["new_text"]["type"] == "string"

    if provider == providers.RESPONSES:
        outputs = _response_outputs(second["input"])
    else:
        outputs = {m["tool_call_id"]: m["content"] for m in second["messages"] if m["role"] == "tool"}
    reports = _journal(agent, "tool_result")
    assert len(reports) == 2 and outputs.keys() == {report["call_id"] for report in reports}
    assert all("draft" in out for out in outputs.values())
    assert any("+after" in out and "-before" in out for out in outputs.values())


def test_chat_rejects_unreadable_streamed_file_input_without_crashing(tmp_path, offline_model, monkeypatch):
    private_text = "malformed-file-body-sentinel"
    args = {"description": "Update the draft", "path": "draft", "content": private_text + "\ud800"}
    model = offline_model([{"tool_calls": [("write_file", args)]}, {"content": "Done"}], FakeChat)
    monkeypatch.setenv("FREEHAND_TEST_FILETOOLS_KEY", "test-key")
    agent = _standalone(tmp_path, model, provider=providers.CHAT, stream_max_retries=0,
                        auth="api_key", api_key_env="FREEHAND_TEST_FILETOOLS_KEY")
    target = tmp_path / "work" / "draft"
    target.write_bytes(b"keep")

    status, reply = agent.submit("Try the invalid file write")

    assert target.read_bytes() == b"keep"
    assert status in ("error", "replied")
    if status == "error":
        assert len(model.requests) == 1
        error = reply
    else:
        error = " ".join(record["error"] for record in _journal(agent, "tool_error"))
    assert re.search(r"utf|unicode|json|content", error, re.IGNORECASE)
    assert private_text not in error
    assert private_text not in agent.trace.requests.read_text(encoding="utf-8")


def test_chat_does_not_run_file_tools_after_a_reply_is_cut_off(tmp_path, offline_model, monkeypatch):
    calls = [
        call("write_file", 1, description="Create a new draft", path="new.txt", content="incomplete draft"),
        call("edit_file", 2, description="Change the notes", path="notes.txt",
             edits=[{"old_text": "before", "new_text": "incomplete revision"}]),
    ]
    model = offline_model([calls, "Done"], cutoff_server)
    monkeypatch.setenv("FREEHAND_TEST_FILETOOLS_KEY", "test-key")
    agent = _standalone(tmp_path, model, provider=providers.CHAT,
                        auth="api_key", api_key_env="FREEHAND_TEST_FILETOOLS_KEY")
    work = tmp_path / "work"
    (work / "notes.txt").write_bytes(b"before")

    assert agent.submit("Update these drafts")[0] == "replied"

    assert not (work / "new.txt").exists() and (work / "notes.txt").read_bytes() == b"before"
    first, second = model.requests
    assert {item["name"] for item in calls} <= {tool["function"]["name"] for tool in first["tools"]}
    errors = {entry["call_id"]: entry["status"] for entry in _journal(agent, "tool_error")}
    results = {message["tool_call_id"] for message in second["messages"] if message["role"] == "tool"}
    assert errors == {item["call_id"]: "error" for item in calls}
    assert results == errors.keys() and not _journal(agent, "tool_result")


def test_subagent_read_only_blocks_foreign_file_tools_and_runs_shell(
        tmp_path, offline_model, monkeypatch):
    """A read_only child process rejects unadvertised file writes while a harmless shell still runs."""
    work = tmp_path / "work"
    work.mkdir(parents=True, exist_ok=True)
    existing = work / "existing.txt"
    existing.write_bytes(b"before\n")
    write = call("write_file", 1, description="Create a new file", path="created.txt", content="new\n")
    edit = call("edit_file", 2, description="Change the existing file", path="existing.txt",
                edits=[{"old_text": "before", "new_text": "after"}])
    shell = call("bash", 3, description="Print a harmless value", command="printf shell-ok")
    model = offline_model([[write, edit, shell], [say("Done")]])
    monkeypatch.setenv(shellenv.ENV_SUBAGENT_READ_ONLY, "1")
    agent = _standalone(tmp_path, model, enabled=True)

    assert agent.subagent_read_only is True
    advertised = {spec.get("function", spec)["name"] for spec in agent.tools}
    assert {"write_file", "edit_file"}.isdisjoint(advertised)
    assert agent.submit("Try the calls")[0] == "replied"

    assert not (work / "created.txt").exists()
    assert existing.read_bytes() == b"before\n"
    first, second = model.requests
    assert {"write_file", "edit_file"}.isdisjoint(
        {spec.get("function", spec)["name"] for spec in first["tools"]})
    outputs = _response_outputs(second["input"])
    assert set(outputs) == {write["call_id"], edit["call_id"], shell["call_id"]}
    assert "write_file" in outputs[write["call_id"]] and "edit_file" in outputs[edit["call_id"]]
    assert "shell-ok" in outputs[shell["call_id"]]
    errors = _journal(agent, "tool_error")
    assert {(entry["call_id"], entry["tool"], entry["error_kind"]) for entry in errors} == {
        (write["call_id"], "write_file", "disabled"),
        (edit["call_id"], "edit_file", "disabled"),
    }
    reports = _journal(agent, "tool_result")
    assert [entry["tool"] for entry in reports] == ["bash"]
    assert reports[0]["call_id"] == shell["call_id"] and reports[0]["exit_code"] == 0
    assert "shell-ok" in reports[0]["text"]



def _tool_specs_in(request):
    return {item.get("function", item)["name"]: item.get("function", item) for item in request["tools"]}


def _chat_tool_outputs(request):
    return {item["tool_call_id"]: item["content"] for item in request["messages"] if item["role"] == "tool"}


def _numbered_lines(text):
    return [line for line in text.splitlines() if re.match(r"^\d+: ", line)]


@pytest.mark.parametrize("provider", [providers.RESPONSES, providers.CHAT])
def test_read_tools_run_by_default_through_agent_without_shell(tmp_path, offline_model, monkeypatch, provider):
    work = tmp_path / "work"
    (work / "src" / "sub").mkdir(parents=True)
    (work / "src" / "a.py").write_text('print("x")\nneedle here\n', encoding="utf-8")
    (work / "src" / "sub" / "b.py").write_text("needle deep\n", encoding="utf-8")
    (work / "src" / "notes.txt").write_text("needle note\n", encoding="utf-8")
    args = [
        ("read_file", {"description": "Read module", "path": "src/a.py"}),
        ("grep", {"description": "Find needle", "pattern": "needle"}),
        ("glob", {"description": "List python files", "pattern": "*.py"}),
    ]
    if provider == providers.CHAT:
        monkeypatch.setenv("FREEHAND_TEST_READTOOLS_KEY", "test-key")
        model = offline_model([{"tool_calls": args}, {"content": "Done"}], FakeChat)
        agent = _standalone(tmp_path, model, enabled=None, provider=provider,
                            auth="api_key", api_key_env="FREEHAND_TEST_READTOOLS_KEY")
    else:
        model = offline_model([[call(name, i, **kw) for i, (name, kw) in enumerate(args)], [say("Done")]])
        agent = _standalone(tmp_path, model, enabled=None)
    events = []
    agent.observer = lambda kind, data: events.append((kind, data)) if kind == "tool_end" else None

    assert agent.submit("Inspect files without a shell")[0] == "replied"

    assert agent.meta["bash_calls"] == 0
    first = model.requests[0]
    specs = _tool_specs_in(first)
    for name in ("read_file", "grep", "glob", "write_file", "edit_file", agent.command_tool):
        assert name in specs
    assert set(specs["read_file"]["parameters"]["required"]) == {"description", "path"}
    for name in ("grep", "glob"):
        assert set(specs[name]["parameters"]["required"]) == {"description", "pattern"}
        assert specs[name]["parameters"]["additionalProperties"] is False
    results = {row["call_id"]: row for row in _journal(agent, "tool_result")}
    assert {row["tool"] for row in results.values()} == {"read_file", "grep", "glob"}
    shown = _chat_tool_outputs(model.requests[-1]) if provider == providers.CHAT else _response_outputs(
        model.requests[-1]["input"])
    assert set(shown) == set(results)
    for call_id, row in results.items():
        assert row["status"] == "ok" and shown[call_id] == row["text"]
    texts = {row["tool"]: row["text"] for row in results.values()}
    assert _numbered_lines(texts["read_file"]) == ["1: print(\"x\")", "2: needle here"]
    assert "src/a.py:2: needle here" in texts["grep"] and "src/sub/b.py:1: needle deep" in texts["grep"]
    assert "src/notes.txt:1: needle note" in texts["grep"]
    glob_rows = [line for line in texts["glob"].splitlines() if not line.startswith("[")]
    assert glob_rows == ["src/a.py", "src/sub/b.py"]
    assert [data["name"] for _, data in events] == ["read_file", "grep", "glob"]


@pytest.mark.parametrize("argument_patch", [
    {"start_line": 0},
    {"start_line": 4, "end_line": 2},
    {"start_line": True},
    {"end_line": False},
    {"start_line": 1.5},
    {"start_line": "2"},
    {"path": "   "},
], ids=["zero-start", "inverted", "bool-start", "bool-end", "float-start", "str-start", "blank-path"])
def test_read_file_rejects_invalid_ranges_types_and_bool(tmp_path, offline_model, argument_patch):
    target = tmp_path / "work" / "data.txt"
    target.parent.mkdir(parents=True, exist_ok=True)
    secret = "TOP_SECRET_LINE_CONTENT"
    target.write_text(f"one\n{secret}\nthree\n", encoding="utf-8")
    bad_args = {"description": "Bad read", "path": "data.txt", **argument_patch}
    model = offline_model([[call("read_file", 1, **bad_args)], [say("Done")]])
    agent = _standalone(tmp_path, model, enabled=None)

    assert agent.submit("Try invalid range")[0] == "replied"

    error, = _journal(agent, "tool_error")
    assert error["tool"] == "read_file" and error["error_kind"] == "invalid_args"
    assert not _journal(agent, "tool_result")
    shown = _response_outputs(model.requests[1]["input"])[error["call_id"]]
    assert shown == error["error"] and secret not in shown


def test_read_file_ranges_bom_crlf_cr_and_empty_files(tmp_path, offline_model):
    work = tmp_path / "work"
    work.mkdir(parents=True, exist_ok=True)
    raw = codecs.BOM_UTF8 + "α first\r\nβ second\rlone third\nfourth".encode("utf-8")
    (work / "mixed.txt").write_bytes(raw)
    (work / "empty.txt").write_bytes(b"")
    requests = [
        call("read_file", 1, description="All", path="mixed.txt"),
        call("read_file", 2, description="From two", path="mixed.txt", start_line=2),
        call("read_file", 3, description="To two", path="mixed.txt", end_line=2),
        call("read_file", 4, description="Two to three", path="mixed.txt", start_line=2, end_line=3),
        call("read_file", 5, description="Only four", path="mixed.txt", start_line=4, end_line=4),
        call("read_file", 6, description="Empty", path="empty.txt"),
        call("read_file", 7, description="Past end", path="mixed.txt", start_line=9),
    ]
    model = offline_model([requests, [say("Done")]])
    agent = _standalone(tmp_path, model, enabled=None)

    assert agent.submit("Read line variants")[0] == "replied"

    assert not _journal(agent, "tool_error")
    results = {row["call_id"]: row["text"] for row in _journal(agent, "tool_result")}
    assert _numbered_lines(results["call_read_file_1"]) == [
        "1: α first", "2: β second", "3: lone third", "4: fourth"]
    assert _numbered_lines(results["call_read_file_2"]) == [
        "2: β second", "3: lone third", "4: fourth"]
    assert _numbered_lines(results["call_read_file_3"]) == ["1: α first", "2: β second"]
    assert _numbered_lines(results["call_read_file_4"]) == ["2: β second", "3: lone third"]
    assert _numbered_lines(results["call_read_file_5"]) == ["4: fourth"]
    assert not _numbered_lines(results["call_read_file_6"])
    assert not _numbered_lines(results["call_read_file_7"])
    assert all("\r" not in text and "\ufeff" not in text for text in results.values())


def test_grep_literal_case_glob_anchor_and_glob_matching(tmp_path, offline_model):
    work = tmp_path / "work"
    (work / "sub" / "deep").mkdir(parents=True)
    (work / "top.py").write_text("a.b*(c)+[x] needle\nNEEDLE upper\n", encoding="utf-8")
    (work / "regex.py").write_text("axb*(c)oo[x] needle\n", encoding="utf-8")
    (work / "sub" / "inner.py").write_text("a.b*(c)+[x] needle\n", encoding="utf-8")
    (work / "sub" / "deep" / "leaf.py").write_text("plain needle\n", encoding="utf-8")
    (work / "sub" / "readme.txt").write_text("a.b*(c)+[x] needle\n", encoding="utf-8")
    external = tmp_path / "external-search"
    external.mkdir()
    (external / "outside.py").write_text("external literal needle\n", encoding="utf-8")
    calls = [
        call("grep", 1, description="Literal metachars", pattern="a.b*(c)+[x]"),
        call("grep", 2, description="Case check", pattern="NEEDLE"),
        call("grep", 3, description="Glob filter", pattern="needle", glob="*.py"),
        call("grep", 4, description="External path", pattern="external literal", path=str(external)),
        call("glob", 5, description="Basename glob", pattern="*.py"),
        call("glob", 6, description="Double star", pattern="sub/**/*.py"),
        call("glob", 7, description="Root anchored", pattern="./*.py"),
        call("glob", 8, description="Subdir root", pattern="*.py", path="sub"),
    ]
    model = offline_model([calls, [say("Done")]])
    agent = _standalone(tmp_path, model, enabled=None)

    assert agent.submit("Search variants")[0] == "replied"

    assert not _journal(agent, "tool_error")
    texts = {row["call_id"]: row["text"] for row in _journal(agent, "tool_result")}

    def paths_with(text, token):
        return sorted(line.split(":", 1)[0] for line in text.splitlines()
                      if not line.startswith("[") and token in line)

    assert paths_with(texts["call_grep_1"], "needle") == ["sub/inner.py", "sub/readme.txt", "top.py"]
    assert texts["call_grep_2"].splitlines() == ["top.py:2: NEEDLE upper"]
    glob_grep_rows = [line for line in texts["call_grep_3"].splitlines() if not line.startswith("[")]
    assert glob_grep_rows and all(line.split(":", 1)[0].endswith(".py") for line in glob_grep_rows)
    assert not any("readme.txt" in line for line in glob_grep_rows)
    assert "outside.py:1: external literal needle" in texts["call_grep_4"]

    def glob_paths(key):
        return [line for line in texts[key].splitlines() if not line.startswith("[")]

    assert glob_paths("call_glob_5") == [
        "regex.py", "sub/deep/leaf.py", "sub/inner.py", "top.py"]
    assert glob_paths("call_glob_6") == ["sub/deep/leaf.py", "sub/inner.py"]
    assert glob_paths("call_glob_7") == ["regex.py", "top.py"]
    assert glob_paths("call_glob_8") == ["sub/deep/leaf.py", "sub/inner.py"]


def test_search_skips_binary_service_dirs_and_explicit_paths(tmp_path, offline_model):
    work = tmp_path / "work"
    for folder in (".git", "node_modules/pkg", "sub/.venv"):
        (work / folder).mkdir(parents=True)
    (work / "good.txt").write_text("token visible\n", encoding="utf-8")
    (work / "bin.dat").write_bytes(b"token\0binary-secret")
    (work / "bad.txt").write_bytes(b"token\xff\xfeinvalid-secret")
    (work / ".git" / "config.txt").write_text("token git-internal\n", encoding="utf-8")
    (work / "node_modules" / "pkg" / "index.js").write_text("token module-internal\n", encoding="utf-8")
    (work / "sub" / ".venv" / "lib.txt").write_text("token venv-internal\n", encoding="utf-8")
    model = offline_model([[
        call("grep", 1, description="Search text", pattern="token"),
        call("glob", 2, description="List text", pattern="*"),
        call("grep", 3, description="Explicit skipped dir", pattern="token", path=".git"),
        call("read_file", 4, description="Explicit binary", path="bin.dat"),
    ], [say("Done")]])
    agent = _standalone(tmp_path, model, enabled=None)

    assert agent.submit("Search exclusions")[0] == "replied"

    results = {row["call_id"]: row["text"] for row in _journal(agent, "tool_result")}
    errors = {row["call_id"]: row for row in _journal(agent, "tool_error")}
    assert "token visible" in results["call_grep_1"]
    for leaked in ("git-internal", "module-internal", "venv-internal"):
        assert leaked not in results["call_grep_1"] and leaked not in results["call_glob_2"]
    assert "binary_nul=1" in results["call_grep_1"] and "invalid_utf8=1" in results["call_grep_1"]
    assert "directories=" in results["call_grep_1"] and "binary_nul=1" in results["call_glob_2"]
    assert "good.txt" in results["call_glob_2"]
    assert "bin.dat" not in results["call_glob_2"] and "bad.txt" not in results["call_glob_2"]
    glob_paths = [line for line in results["call_glob_2"].splitlines() if not line.startswith("[")]
    assert glob_paths == ["good.txt"]
    assert "git-internal" in results["call_grep_3"]
    assert errors["call_read_file_4"]["error_kind"] == "binary_nul"


def test_search_does_not_follow_symlink_directory_cycles(tmp_path, offline_model):
    work = tmp_path / "work"
    work.mkdir(parents=True, exist_ok=True)
    (work / "only.txt").write_text("cycle-marker content\n", encoding="utf-8")
    symlink_or_skip(work / "loop", work, target_is_directory=True)
    model = offline_model([[
        call("grep", 1, description="Search cycle", pattern="cycle-marker"),
        call("glob", 2, description="Glob cycle", pattern="*"),
    ], [say("Done")]])
    agent = _standalone(tmp_path, model, enabled=None)

    assert agent.submit("Search with symlink loop")[0] == "replied"

    results = {row["call_id"]: row["text"] for row in _journal(agent, "tool_result")}
    assert set(results) == {"call_grep_1", "call_glob_2"}
    assert not _journal(agent, "tool_error")
    grep_rows = [line for line in results["call_grep_1"].splitlines() if not line.startswith("[")]
    glob_rows = [line for line in results["call_glob_2"].splitlines() if not line.startswith("[")]
    assert grep_rows == ["only.txt:1: cycle-marker content"] and glob_rows == ["only.txt"]
    for text in results.values():
        skipped = [line for line in text.splitlines() if line.startswith("[skipped: ")]
        assert len(skipped) == 1 and re.search(r"=[1-9]\d*", skipped[0]) and skipped[0].endswith("]")
        assert not any(line.startswith(("loop/", "loop\\", "loop:")) for line in text.splitlines())


def test_row_limit_boundary_and_continuation(tmp_path, offline_model):
    work = tmp_path / "work"
    work.mkdir(parents=True, exist_ok=True)
    exact = "".join(f"row-{i:03d}\n" for i in range(1, 201))
    over = "".join(f"over-{i:03d}\n" for i in range(1, 202))
    (work / "exact.txt").write_text(exact, encoding="utf-8")
    (work / "over.txt").write_text(over, encoding="utf-8")
    model = offline_model([[
        call("read_file", 1, description="Exact rows", path="exact.txt"),
        call("read_file", 2, description="Over rows", path="over.txt"),
        call("read_file", 3, description="Continue", path="over.txt", start_line=201),
    ], [say("Done")]])
    agent = _standalone(tmp_path, model, enabled=None)

    assert agent.submit("Check row boundary")[0] == "replied"

    texts = {row["call_id"]: row["text"] for row in _journal(agent, "tool_result")}
    assert len(_numbered_lines(texts["call_read_file_1"])) == 200
    assert "[incomplete:" not in texts["call_read_file_1"]
    assert len(_numbered_lines(texts["call_read_file_2"])) == 200
    assert "incomplete" in texts["call_read_file_2"] and "over-201" not in texts["call_read_file_2"]
    assert _numbered_lines(texts["call_read_file_3"]) == ["201: over-201"]


def test_small_budgets_for_files_bytes_depth_entries_and_pattern_length(tmp_path, offline_model, monkeypatch):
    work = tmp_path / "work"
    (work / "sub").mkdir(parents=True)
    for name in ("a.txt", "b.txt", "c.txt"):
        (work / name).write_text("budget-marker here\n", encoding="utf-8")
    monkeypatch.setattr(fileread, "MAX_FILES", 2)
    long_pattern = "p" * (filetools.MAX_PATTERN + 1)
    exact_pattern = "q" * filetools.MAX_PATTERN
    model = offline_model([[
        call("grep", 1, description="File budget", pattern="budget-marker"),
        call("glob", 2, description="Pattern too long", pattern=long_pattern),
        call("glob", 3, description="Pattern exact max", pattern=exact_pattern),
    ], [say("Done")]])
    agent = _standalone(tmp_path, model, enabled=None)
    assert agent.submit("Budget files and patterns")[0] == "replied"
    texts = {row["call_id"]: row["text"] for row in _journal(agent, "tool_result")}
    errors = {row["call_id"]: row for row in _journal(agent, "tool_error")}
    assert "a.txt:" in texts["call_grep_1"] and "b.txt:" in texts["call_grep_1"]
    assert "c.txt" not in texts["call_grep_1"] and "incomplete" in texts["call_grep_1"]
    assert errors["call_glob_2"]["error_kind"] == "invalid_args"
    assert "call_glob_3" in {row["call_id"] for row in _journal(agent, "tool_result")}

    monkeypatch.setattr(fileread, "MAX_FILES", 2000)
    monkeypatch.setattr(fileread, "MAX_FILE_BYTES", 64)
    (work / "huge.txt").write_text("byte-marker " + "z" * 80 + "\n", encoding="utf-8")
    monkeypatch.setattr(fileread, "MAX_DEPTH", 1)
    deep = work / "d1" / "d2"
    deep.mkdir(parents=True)
    (deep / "deep.txt").write_text("deep-marker here\n", encoding="utf-8")
    model.script.extend([[
        call("grep", 4, description="Byte and depth budget", pattern="marker"),
        call("read_file", 5, description="Explicit large", path="huge.txt"),
    ], [say("Done")]])
    assert agent.submit("Budget bytes and depth")[0] == "replied"
    results2 = {row["call_id"]: row["text"] for row in _journal(agent, "tool_result") if row["call_id"] in
                ("call_grep_4", "call_read_file_5")}
    errors2 = {row["call_id"]: row for row in _journal(agent, "tool_error")}
    assert "budget-marker" in results2["call_grep_4"]
    assert "deep-marker" not in results2["call_grep_4"]
    assert "byte-marker" not in results2["call_grep_4"]
    assert "incomplete" in results2["call_grep_4"]
    assert errors2["call_read_file_5"]["error_kind"] == "too_large"

    byte_dir = work / "byte-budget"
    byte_dir.mkdir()
    byte_fixtures = [
        ("01-hit.txt", b"alpha hit-one\r\n"),
        ("02-nomatch.txt", b"filler without the pattern, plain text\r\n"),
        ("03-hit.txt", b"beta hit-two\r\n"),
        ("04-after.txt", b"gamma hit-after\r\n"),
    ]
    for filename, payload in byte_fixtures:
        (byte_dir / filename).write_bytes(payload)
    # * Exact cumulative size proves non-matching files still consume the shared byte budget.
    monkeypatch.setattr(fileread, "MAX_BYTES", sum(len(data) for _, data in byte_fixtures[:3]))
    model.script.extend([[call("grep", 7, description="Aggregate byte budget", pattern="hit-", path="byte-budget")],
                         [say("Done")]])
    assert agent.submit("Budget aggregate bytes")[0] == "replied"
    byte_text, = [row["text"] for row in _journal(agent, "tool_result") if row["call_id"] == "call_grep_7"]
    assert "01-hit.txt:1: alpha hit-one" in byte_text and "03-hit.txt:1: beta hit-two" in byte_text
    assert "04-after.txt" not in byte_text and "hit-after" not in byte_text and "incomplete" in byte_text

    monkeypatch.setattr(fileread, "MAX_FILE_BYTES", 4 * 1024 * 1024)
    monkeypatch.setattr(fileread, "MAX_DEPTH", 64)
    monkeypatch.setattr(fileread, "MAX_ENTRIES", 3)
    crowded = work / "crowded"
    crowded.mkdir()
    for i in range(4):
        (crowded / f"f{i}.txt").write_text("entry-crowd-marker\n", encoding="utf-8")
    model.script.extend([[call("grep", 6, description="Crowded dir", pattern="entry-crowd-marker", path="crowded")],
                         [say("Done")]])
    assert agent.submit("Budget entries")[0] == "replied"
    text3, = [row["text"] for row in _journal(agent, "tool_result") if row["call_id"] == "call_grep_6"]
    assert "entry limit" in text3 and "incomplete" in text3
    assert "entry-crowd-marker" not in text3


def test_long_line_clipping_is_bounded_and_marked_incomplete(tmp_path, offline_model):
    work = tmp_path / "work"
    work.mkdir(parents=True, exist_ok=True)
    line = "x" * 3000 + "needle-tail" + "y" * 500
    (work / "long.txt").write_text(line + "\n", encoding="utf-8")
    model = offline_model([[call("grep", 1, description="Long line", pattern="needle-tail")], [say("Done")]])
    agent = _standalone(tmp_path, model, enabled=None)

    assert agent.submit("Search long line")[0] == "replied"

    text, = [row["text"] for row in _journal(agent, "tool_result")]
    assert "incomplete" in text and "needle-tail" in text and "…" in text
    data_rows = [row for row in text.splitlines() if not row.startswith("[")]
    assert len(data_rows) == 1 and len(data_rows[0]) < 2050


def test_small_tool_output_cap_bounds_read_results_and_errors(tmp_path, offline_model):
    cap = 180
    work = tmp_path / "work"
    work.mkdir(parents=True, exist_ok=True)
    (work / "big.txt").write_text("".join(f"line-{i:03d} " + "a" * 40 + "\n" for i in range(60)), encoding="utf-8")
    long_missing = "missing-" + "x" * 240
    model = offline_model([[
        call("read_file", 1, description="Big read", path="big.txt"),
        call("read_file", 2, description="Missing path", path=long_missing),
        call("read_file", 3, description="Invalid start", path=long_missing, start_line=0),
    ], [say("Done")]])
    agent = _standalone(tmp_path, model, enabled=None, tool_output_max_chars=cap)

    assert agent.submit("Read within small output cap")[0] == "replied"

    outputs = _response_outputs(model.requests[1]["input"])
    assert set(outputs) == {f"call_read_file_{i}" for i in (1, 2, 3)}
    assert all(0 < len(value) <= cap for value in outputs.values())
    assert "incomplete" in outputs["call_read_file_1"]
    errors = {row["call_id"]: row for row in _journal(agent, "tool_error")}
    assert errors["call_read_file_2"]["error_kind"] == "not_found"
    assert errors["call_read_file_3"]["error_kind"] == "invalid_args"
    for row in errors.values():
        assert outputs[row["call_id"]] == row["error"] and len(row["error"]) <= cap


def test_read_tools_false_root_keeps_write_edit_and_blocks_unsolicited_reads(tmp_path, offline_model):
    work = tmp_path / "work"
    work.mkdir(parents=True, exist_ok=True)
    (work / "existing.txt").write_text("before\n", encoding="utf-8")
    secret_file = work / "secret.txt"
    secret_file.write_text("ROOT_READ_SECRET_TOKEN\n", encoding="utf-8")
    model = offline_model([[
        call("read_file", 1, description="Unsolicited read", path="secret.txt"),
        call("grep", 2, description="Unsolicited grep", pattern="ROOT_READ_SECRET_TOKEN"),
        call("glob", 3, description="Unsolicited glob", pattern="*.txt"),
        call("write_file", 4, description="Write allowed", path="created.txt", content="written-by-root"),
        call("edit_file", 5, description="Edit allowed", path="existing.txt",
             edits=[{"old_text": "before", "new_text": "after"}]),
    ], [say("Done")]])
    agent = _standalone(tmp_path, model, enabled=None,
                        file_tools={"enabled": True, "read_tools": False})

    assert agent.submit("Try read_tools false root")[0] == "replied"

    assert agent.file_tool_names == ("write_file", "edit_file")
    names = set(_tool_specs_in(model.requests[0]))
    assert {"write_file", "edit_file"} <= names
    assert not {"read_file", "grep", "glob"} & names
    outputs = _response_outputs(model.requests[1]["input"])
    read_calls = {1: "call_read_file_1", 2: "call_grep_2", 3: "call_glob_3"}
    for cid in read_calls.values():
        assert "ROOT_READ_SECRET_TOKEN" not in outputs[cid]
    errors = {row["call_id"]: row["error_kind"] for row in _journal(agent, "tool_error")}
    assert errors == {cid: "disabled" for cid in read_calls.values()}
    assert (work / "created.txt").read_text(encoding="utf-8") == "written-by-root"
    assert (work / "existing.txt").read_text(encoding="utf-8") == "after\n"


@pytest.mark.parametrize("case", ["read_only_keeps_reads", "read_only_wide_off", "child_keeps_reads"])
def test_child_read_tool_gating_vs_root_read_tools_flag(tmp_path, offline_model, monkeypatch, case):
    work = tmp_path / "work"
    work.mkdir(parents=True, exist_ok=True)
    (work / "notes.txt").write_text("CHILD_READ_CONTENT\n", encoding="utf-8")
    if case.startswith("read_only"):
        monkeypatch.setenv(shellenv.ENV_SUBAGENT_READ_ONLY, "1")
        files_cfg = {"enabled": case == "read_only_keeps_reads", "read_tools": False}
    else:
        monkeypatch.setenv(shellenv.ENV_SUBAGENT_DEPTH, "1")
        files_cfg = {"enabled": True, "read_tools": False}
    calls = [call("read_file", 1, description="Child read", path="notes.txt")]
    if case != "child_keeps_reads":
        calls.append(call("write_file", 2, description="Child write", path="forbidden.txt", content="nope"))
    model = offline_model([calls, [say("Done")]])
    agent = _standalone(tmp_path, model, enabled=None, file_tools=files_cfg)
    expected_reads = case != "read_only_wide_off"

    assert agent.submit("Child read check")[0] == "replied"

    names = set(_tool_specs_in(model.requests[0]))
    assert ({"read_file", "grep", "glob"} <= names) is expected_reads
    if case == "read_only_wide_off":
        assert not ({"read_file", "grep", "glob", "write_file", "edit_file"} & names)
    outputs = _response_outputs(model.requests[1]["input"])
    if expected_reads:
        assert "CHILD_READ_CONTENT" in outputs["call_read_file_1"]
    else:
        assert "CHILD_READ_CONTENT" not in outputs["call_read_file_1"]
        errors = {row["call_id"]: row["error_kind"] for row in _journal(agent, "tool_error")}
        assert errors["call_read_file_1"] == "disabled"
    if case.startswith("read_only"):
        assert "write_file" not in names
        assert not (work / "forbidden.txt").exists()
        errors = {row["call_id"]: row["error_kind"] for row in _journal(agent, "tool_error")}
        assert errors["call_write_file_2"] == "disabled"


@pytest.mark.parametrize("env_name", [shellenv.ENV_DISABLE_TOOLS, shellenv.ENV_VANILLA])
def test_wide_process_opt_outs_disable_reads_even_for_read_only_child(
        tmp_path, offline_model, monkeypatch, env_name):
    work = tmp_path / "work"
    work.mkdir(parents=True, exist_ok=True)
    (work / "notes.txt").write_text("WIDE_OPT_OUT_SECRET\n", encoding="utf-8")
    monkeypatch.setenv(shellenv.ENV_SUBAGENT_READ_ONLY, "1")
    monkeypatch.setenv(env_name, "1")
    model = offline_model([[
        call("read_file", 1, description="Try read", path="notes.txt"),
        call("grep", 2, description="Try grep", pattern="WIDE_OPT_OUT_SECRET"),
        call("glob", 3, description="Try glob", pattern="*.txt"),
    ], [say("Done")]])
    agent = _standalone(tmp_path, model, enabled=None)

    assert agent.file_tool_names == ()
    assert agent.submit("Try wide opt-out")[0] == "replied"

    names = set(_tool_specs_in(model.requests[0]))
    assert not {"read_file", "grep", "glob", "write_file", "edit_file"} & names
    outputs = _response_outputs(model.requests[1]["input"])
    errors = {row["call_id"]: row["error_kind"] for row in _journal(agent, "tool_error")}
    for cid in ("call_read_file_1", "call_grep_2", "call_glob_3"):
        assert "WIDE_OPT_OUT_SECRET" not in outputs[cid]
        assert errors[cid] == "disabled"


def test_invalid_read_tools_settings_and_reload_and_cold_keep_tools_disabled(
        tmp_path, offline_model, isolated_home):
    for bad in ("false", 1, None, [], 0.0):
        with pytest.raises(ValueError):
            filetools.settings({"enabled": True, "read_tools": bad})
    assert filetools.settings({"read_tools": False}) == {"enabled": True, "read_tools": False}

    session.write_settings({"file_tools": {"enabled": True, "read_tools": False}})
    assert session.read_settings()["file_tools"] == {"enabled": True, "read_tools": False}
    isolated_home.mkdir(parents=True, exist_ok=True)
    home_cfg = isolated_home / "config.json"
    raw_home = json.loads(home_cfg.read_text(encoding="utf-8"))
    raw_home["file_tools"] = {"enabled": True, "read_tools": "yes"}
    home_cfg.write_text(json.dumps(raw_home), encoding="utf-8")
    with pytest.raises(session.SettingsError):
        session.read_settings()

    work = tmp_path / "managed-work"
    work.mkdir()
    (work / "data.txt").write_text("MANAGED_SECRET_DATA\n", encoding="utf-8")
    model = offline_model([
        [say("first")],
        [call("read_file", 2, description="Read after bad reload", path="data.txt")],
        [say("second")],
    ])
    home_cfg.write_text(json.dumps({"api_base": model.url, "model": "fake", "auth": "none",
                                    "file_tools": {"enabled": True, "read_tools": True}}), encoding="utf-8")
    root = session.create(work, interactive=False)
    agent = _start(root)
    assert agent.submit("first turn")[0] == "replied"
    assert "read_file" in _tool_specs_in(model.requests[0])

    raw_home = json.loads(home_cfg.read_text(encoding="utf-8"))
    raw_home["file_tools"] = {"enabled": False, "read_tools": "broken-bool"}
    home_cfg.write_text(json.dumps(raw_home), encoding="utf-8")
    assert agent.submit("second turn")[0] == "replied"

    second_request = model.requests[1]
    assert not ({"read_file", "grep", "glob", "write_file", "edit_file"} & set(_tool_specs_in(second_request)))
    assert agent.file_tool_names == () and agent.cfg["file_tools"]["enabled"] is False
    after_turn = json.dumps(model.requests[-1]["input"], ensure_ascii=False)
    assert "MANAGED_SECRET_DATA" not in after_turn
    errors = {row["call_id"]: row["error_kind"] for row in _journal(agent, "tool_error")}
    assert errors.get("call_read_file_2") == "disabled"

    cold_model = offline_model([[
        call("read_file", 1, description="Cold read", path="data.txt"),
        call("grep", 2, description="Cold grep", pattern="MANAGED_SECRET_DATA"),
    ], [say("Done")]])
    cold = _standalone(tmp_path / "cold", cold_model, enabled=None,
                       file_tools={"enabled": False, "read_tools": 123})
    assert cold.submit("cold invalid read_tools")[0] == "replied"
    assert cold.file_tool_names == ()
    assert not ({"read_file", "grep", "glob", "write_file", "edit_file"} & set(_tool_specs_in(cold_model.requests[0])))
    cold_outputs = _response_outputs(cold_model.requests[1]["input"])
    assert all("MANAGED_SECRET_DATA" not in text for text in cold_outputs.values())
