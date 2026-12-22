"""R.5b cut boundary: manually moved view_image captions/results must not survive a Web cut as orphans."""
from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
from contextlib import contextmanager
from pathlib import Path

import pytest

from edit_helpers import expected_webp, journal_records, make_png
from fake_providers import FakeChat
from fakes import FakeResponses, call, say
from freehand import session, textutil
from test_server import Client
from waiting import wait_until

SECOND = "second question"
CAPTION = "[harness] view_image pic.png"
LEGACY_PATH = "pic.webp"
LEGACY_CAPTION = f"[harness] view_image {LEGACY_PATH}"
LEGACY_WIDTH, LEGACY_HEIGHT = 2, 3


# * Cold transcript and journal edits keep the failure deterministic without racing the live server.
def _text(item):
    content = item.get("content") if isinstance(item, dict) else None
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(part.get("text", "") for part in content
                       if isinstance(part, dict) and part.get("type") in ("input_text", "text"))
    return ""


def _images(item):
    content = item.get("content") if isinstance(item, dict) else None
    return [part for part in content if isinstance(part, dict)
            and part.get("type") in ("input_image", "image", "image_url")] if isinstance(content, list) else []


def _inline_bytes(part):
    url = part.get("image_url")
    while isinstance(url, dict):
        url = url.get("url")
    assert isinstance(url, str) and url.startswith("data:image/webp;base64,")
    return base64.b64decode(url.split(",", 1)[1])


def _read_items(root):
    return json.loads((root / "transcript.json").read_text(encoding="utf-8"))["items"]


def _write_items(root, items):
    (root / "transcript.json").write_text(json.dumps({"items": items}, ensure_ascii=False), encoding="utf-8")


def _read_meta(root):
    return json.loads((root / ".state" / "meta.json").read_text(encoding="utf-8"))


def _write_journal(root, records):
    (root / "log" / "journal.jsonl").write_text(
        "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records), encoding="utf-8")


def _second_index(items):
    matches = [i for i, item in enumerate(items)
               if item.get("type") == "message" and item.get("role") == "user"
               and textutil.user_item_text(item).strip().endswith(SECOND)]
    if not matches:
        matches = [i for i, item in enumerate(items)
                   if item.get("role") == "user" and textutil.user_item_text(item).strip().endswith(SECOND)]
    assert len(matches) == 1
    return matches[0]


def _caption_index(items):
    matches = [i for i, item in enumerate(items)
               if item.get("role") == "user" and _text(item).strip() == CAPTION and _images(item)]
    assert len(matches) == 1
    return matches[0]


def _captions(items, caption):
    return [(i, item) for i, item in enumerate(items)
            if item.get("role") == "user" and _text(item).strip() == caption and _images(item)]


def _view_call(items):
    matches = [(i, item) for i, item in enumerate(items)
               if item.get("type") == "function_call" and item.get("name") == "view_image"]
    assert len(matches) == 1
    return matches[0]


def _view_calls(items, form):
    calls = []
    for index, item in enumerate(items):
        if form == "chat":
            if item.get("role") == "assistant":
                for tool_call in item.get("tool_calls") or []:
                    function = tool_call.get("function") or {}
                    if function.get("name") == "view_image":
                        calls.append((index, tool_call.get("id"), tool_call))
        elif item.get("type") == "function_call" and item.get("name") == "view_image":
            calls.append((index, item.get("call_id"), item))
    return calls


def _set_call_path(form, tool_call, path):
    arguments = json.dumps({"path": path}, ensure_ascii=False)
    if form == "chat":
        tool_call["function"]["arguments"] = arguments
    else:
        tool_call["arguments"] = arguments


def _view_result(items, call_id):
    matches = [(i, item) for i, item in enumerate(items)
               if item.get("type") == "function_call_output" and item.get("call_id") == call_id]
    assert len(matches) == 1
    return matches[0]


def _result_for(items, form, call_id):
    matches = []
    for index, item in enumerate(items):
        if form == "chat":
            matched = item.get("role") == "tool" and item.get("tool_call_id") == call_id
        else:
            matched = item.get("type") == "function_call_output" and item.get("call_id") == call_id
        if matched:
            matches.append((index, item))
    assert len(matches) == 1
    return matches[0]


def _result_text(form, item):
    value = item.get("content") if form == "chat" else item.get("output")
    assert isinstance(value, str)
    return value


def _set_result_text(form, item, text):
    if form == "chat":
        item["content"] = text
    else:
        item["output"] = text


def _set_caption_text(item, caption):
    found = False
    for part in item["content"]:
        if isinstance(part, dict) and part.get("type") in ("input_text", "text"):
            part["text"] = caption
            found = True
    assert found


def _state_files(root):
    names = ("transcript.json", ".state/meta.json", ".state/transcript.last_good.json",
             "log/journal.jsonl", "messages.json", "checkpoints.json")
    return {name: (root / name).read_bytes() if (root / name).is_file() else None for name in names}


def _session_dirs():
    return sorted(path.name for path in session.sessions_dir().iterdir() if path.is_dir())


def _view_events(root):
    return [record for record in journal_records(root, "tool_result")
            if record.get("tool") == "view_image" and record.get("ok") is True]


def _view_event(root):
    events = _view_events(root)
    assert len(events) == 1
    return events[0]


def _legacy_record(root, call_id):
    events = [event for event in _view_events(root) if event.get("call_id") == call_id]
    assert len(events) == 1
    return events[0]


def _reference(view):
    ref = view["attachments"][0]
    return f"[image msg_id={view['msg_id']} {ref['path']} {ref['width']}x{ref['height']}]"


def _historical_summary(path, data):
    # * Exact pre-R.5b imagetool.summary: the relative call argument, not the journal's absolute metadata path.
    return (f"Image: {path}\nFormat: WEBP\nDimensions: {LEGACY_WIDTH}x{LEGACY_HEIGHT}\n"
            f"Size: {len(data)} bytes\nThis image is included in the next request as an image input.")


def _configure(form, srv, cwd):
    if form == "chat":
        session.save_setting("provider", "openai-chat")
        session.save_setting("model", "fake-chat-model")
    session.save_setting("api_base", srv.url)
    session.set_trust(cwd, True)


def _create_view_image_session(tmp_path):
    """Two Web turns where the second turn calls view_image; the server closes before the cold edit."""
    srv = FakeResponses([[say("First answer.")], [call("view_image", 2, path="pic.png")],
                         [say("Second answer.")]])
    client = None
    try:
        client = Client(tmp_path / "project")
        session.save_setting("api_base", srv.url)
        session.set_trust(client.hub.cwd, True)
        (client.hub.cwd / "pic.png").write_bytes(make_png(2, 3, b"r5b-cut"))
        status, made = client.request("/api/sessions", {})
        assert status == 200
        sid = made["id"]
        at = f"/api/sessions/{sid}"
        seen = []
        client.events(sid, seen)
        assert client.request(at + "/message", {"text": "first question"})[0] == 200
        wait_until(lambda: sum(event["type"] == "idle" for event in seen) == 1, what="the first turn")
        assert client.request(at + "/message", {"text": SECOND})[0] == 200
        wait_until(lambda: sum(event["type"] == "idle" for event in seen) == 2, what="the second turn")
        assert len(srv.requests) == 3
        root = session.sessions_dir() / sid
        client.close()
        client = None
        return srv, sid, root
    except BaseException:
        if client is not None:
            client.close()
        srv.close()
        raise


def _reopen_and_cut(tmp_path, sid, root, action, payload):
    """Open the cold-edited session through Web and require a refusal before any mutation."""
    client = Client(tmp_path / "project")
    try:
        at = f"/api/sessions/{sid}"
        status, _ = client.request(at)
        assert status == 200
        before = _state_files(root)
        sessions_before = _session_dirs()
        status, body = client.request(at + "/" + action, payload)
        assert status == 409 and body.get("code") == "refused", (status, body.get("code"), body.get("error"))
        assert _state_files(root) == before
        assert _session_dirs() == sessions_before
    finally:
        client.close()


def _moved_refusal(tmp_path, action, payload, mutate):
    srv, sid, root = _create_view_image_session(tmp_path)
    try:
        items = _read_items(root)
        mutate(items, root)
        _write_items(root, items)
        _reopen_and_cut(tmp_path, sid, root, action, payload)
    finally:
        srv.close()


def _make_legacy_server(form, view_arg=LEGACY_PATH):
    if form == "chat":
        return FakeChat([
            {"tool_calls": [("view_image", {"path": "pic.png"})]}, {"content": "First answer."},
            {"tool_calls": [("view_image", {"path": view_arg})]}, {"content": "Second answer."},
        ])
    return FakeResponses([
        [call("view_image", 1, path="pic.png")], [say("First answer.")],
        [call("view_image", 2, path=view_arg)], [say("Second answer.")],
    ])


def _rooted_argument(cwd, name):
    """Build the drive-less rooted Windows path that resolves to *cwd* / *name* on the current drive."""
    drive, tail = os.path.splitdrive(str(cwd))
    assert drive and tail.startswith(os.sep)
    rooted = tail + os.sep + name
    assert os.path.normcase(os.path.join(drive, rooted)) == os.path.normcase(str(Path(cwd) / name))
    return rooted


def _recast_legacy_group(root, form, webp, *, legacy_text, legacy_arg=LEGACY_PATH):
    """Replace turn 1's modern view_image group with the verified pre-R.5b journal and transcript shape."""
    items = _read_items(root)
    calls = _view_calls(items, form)
    assert len(calls) == 1
    call_index, call_id, tool_call = calls[0]
    result_index, result_item = _result_for(items, form, call_id)
    caption_index, caption_item = _captions(items, CAPTION)[0]
    assert call_index < result_index < caption_index
    assert _inline_bytes(_images(caption_item)[0]) == webp
    _set_call_path(form, tool_call, legacy_arg)
    _set_result_text(form, result_item, _historical_summary(legacy_arg, webp))
    _set_caption_text(caption_item, f"[harness] view_image {legacy_arg}")
    _write_items(root, items)

    records = journal_records(root)
    rewritten = []
    for record in records:
        if record.get("kind") == "image_storage":
            continue
        if record.get("kind") == "tool_call" and record.get("tool") == "view_image" \
                and record.get("call_id") == call_id:
            rewritten.append({"ts": record["ts"], "turn": record["turn"], "kind": "tool_call",
                              "tool": "view_image", "args": json.dumps({"path": legacy_arg}),
                              "call_id": call_id})
        elif record.get("kind") == "tool_result" and record.get("tool") == "view_image" \
                and record.get("call_id") == call_id:
            entry = {"ts": record["ts"], "turn": record["turn"], "kind": "tool_result",
                     "tool": "view_image", "ok": True, "call_id": call_id,
                     "path": str(Path(record["path"]).with_name(LEGACY_PATH)), "format": "WEBP",
                     "bytes": len(webp), "width": LEGACY_WIDTH, "height": LEGACY_HEIGHT}
            if legacy_text:
                entry["text"] = _historical_summary(legacy_arg, webp)
            rewritten.append(entry)
        else:
            rewritten.append(record)
    _write_journal(root, rewritten)
    images = root / "images"
    if images.is_dir():
        for path in images.iterdir():
            path.unlink()
        images.rmdir()
    return call_id


def _inspect_legacy_scene(root, form, png, webp, old_call, *, legacy_text, legacy_arg=LEGACY_PATH):
    caption = f"[harness] view_image {legacy_arg}"
    items = _read_items(root)
    second = _second_index(items)
    calls = _view_calls(items, form)
    assert len(calls) == 2
    assert calls[0][0] < second < calls[1][0]
    new_call = calls[1][1]
    assert calls[0][1] == old_call and new_call != old_call
    old_result_index, old_result = _result_for(items, form, old_call)
    new_result_index, new_result = _result_for(items, form, new_call)
    assert old_result_index < second < new_result_index
    captions = _captions(items, caption)
    assert len(captions) == 2
    (old_caption_index, old_caption), (new_caption_index, new_caption) = captions
    assert old_caption_index < second < new_caption_index
    assert _inline_bytes(_images(old_caption)[0]) == webp == _inline_bytes(_images(new_caption)[0])
    upload = next(item for item in items if item.get("role") == "user"
                  and textutil.user_item_text(item).strip().endswith(SECOND))
    assert _inline_bytes(_images(upload)[0]) == webp
    old_output = _result_text(form, old_result)
    new_output = _result_text(form, new_result)
    assert old_output == _historical_summary(legacy_arg, webp)
    assert old_output.splitlines()[0] == f"Image: {legacy_arg}"
    events = _view_events(root)
    assert len(events) == 2
    old_event = _legacy_record(root, old_call)
    new_event = next(event for event in events if event.get("call_id") == new_call)
    expected_keys = {"ts", "turn", "kind", "tool", "ok", "call_id", "path", "format", "bytes",
                     "width", "height"} | ({"text"} if legacy_text else set())
    assert set(old_event) == expected_keys
    if legacy_text:
        assert old_event["text"] == old_output
    assert Path(old_event["path"]).is_absolute() and Path(old_event["path"]).name == LEGACY_PATH
    if not os.path.splitdrive(legacy_arg)[0] and os.path.isabs(legacy_arg):
        assert os.path.splitdrive(old_event["path"])[0]
    assert old_event["format"] == "WEBP" and old_event["bytes"] == len(webp)
    assert (old_event["width"], old_event["height"]) == (LEGACY_WIDTH, LEGACY_HEIGHT)
    assert new_event["caption"] == caption
    assert new_output == old_output + "\n" + _reference(new_event)
    assert new_event["attachments"][0]["sha256"] == hashlib.sha256(webp).hexdigest()
    return new_call


@contextmanager
def _legacy_scene(tmp_path, form, *, legacy_text=False, rooted=False):
    """A real session whose turn 1 group is pre-R.5b and whose turn 2 uploads/views the same WebP."""
    png = make_png(LEGACY_WIDTH, LEGACY_HEIGHT, b"r5b-legacy")
    webp = expected_webp(png)
    project = tmp_path / "project"
    client = None
    srv = None
    try:
        client = Client(project)
        legacy_arg = _rooted_argument(client.hub.cwd, LEGACY_PATH) if rooted else LEGACY_PATH
        srv = _make_legacy_server(form, legacy_arg)
        _configure(form, srv, client.hub.cwd)
        (client.hub.cwd / "pic.png").write_bytes(png)
        status, made = client.request("/api/sessions", {})
        assert status == 200
        sid = made["id"]
        at = f"/api/sessions/{sid}"
        root = session.sessions_dir() / sid
        seen = []
        client.events(sid, seen)
        assert client.request(at + "/message", {"text": "first question"})[0] == 200
        wait_until(lambda: sum(event["type"] == "idle" for event in seen) == 1, what="the first turn")
        client.close()
        client = None
        old_call = _recast_legacy_group(root, form, webp, legacy_text=legacy_text, legacy_arg=legacy_arg)
        (project / LEGACY_PATH).write_bytes(webp)
        (project / "pic.png").unlink()
        client = Client(project)
        seen = []
        client.events(sid, seen)
        upload = base64.b64encode(png).decode()
        status, _ = client.request(at + "/message", {"text": SECOND,
                                                     "images": [{"name": "pic.png", "data": upload}]})
        assert status == 200
        wait_until(lambda: sum(event["type"] == "idle" for event in seen) == 1, what="the second turn")
        assert len(srv.requests) == 4
        client.close()
        client = None
        new_call = _inspect_legacy_scene(root, form, png, webp, old_call, legacy_text=legacy_text,
                                         legacy_arg=legacy_arg)
        yield {"sid": sid, "root": root, "old_call": old_call, "new_call": new_call, "webp": webp}
    finally:
        if client is not None:
            client.close()
        if srv is not None:
            srv.close()


CUTS = [
    pytest.param("rewind", {"n": 1, "what": "conversation"}, id="rewind"),
    pytest.param("branch", {"n": 0}, id="branch"),
]


# * An active caption moved before the cut keeps bytes while its result is hidden, so the cut must fail.
@pytest.mark.parametrize(("action", "payload"), CUTS)
def test_cut_refuses_moved_active_view_caption_without_its_result(tmp_path, action, payload):
    """F1: a caption moved before the second message keeps inline bytes after the cut while its result is hidden."""
    def mutate(items, root):
        call_index, call_item = _view_call(items)
        result_index, result_item = _view_result(items, call_item["call_id"])
        caption_index = _caption_index(items)
        assert [call_index, result_index, caption_index] == sorted([call_index, result_index, caption_index])
        view = _view_event(root)
        assert _text(items[caption_index]).strip() == view["caption"] == CAPTION
        assert len(_images(items[caption_index])) == 1
        assert _reference(view) in result_item["output"]
        moved = items.pop(caption_index)
        insert_at = _second_index(items)
        items.insert(insert_at, moved)
        second_index = _second_index(items)
        moved_index = _caption_index(items)
        call_index, call_item = _view_call(items)
        result_index, result_item = _view_result(items, call_item["call_id"])
        # * The rewind target (n=1) cuts immediately before this message, so the moved caption would be kept
        # * with its inline image while the view_image result stays on the discarded side of the boundary.
        assert moved_index == second_index - 1
        assert call_index > second_index and result_index > second_index
        assert _reference(view) in result_item["output"]
        assert "data:image/webp;base64," in json.dumps(items[moved_index])
        records = journal_records(root)
        second_user_event = next(i for i, event in enumerate(records)
                                 if event.get("kind") == "user" and event.get("text") == SECOND)
        view_event = next(i for i, event in enumerate(records)
                          if event.get("kind") == "tool_result" and event.get("tool") == "view_image")
        assert view_event > second_user_event

    _moved_refusal(tmp_path, action, payload, mutate)


# * An exact auto-link survives in the prefix even when the caption carrying the image is discarded.
@pytest.mark.parametrize(("action", "payload"), CUTS)
def test_cut_refuses_moved_view_result_reference_without_its_caption(tmp_path, action, payload):
    """A moved call/result pair keeps its exact auto-link in the cut prefix while the caption image is discarded."""
    def mutate(items, root):
        call_index, call_item = _view_call(items)
        result_index, result_item = _view_result(items, call_item["call_id"])
        view = _view_event(root)
        assert _reference(view) in result_item["output"]
        call_item = items.pop(call_index)
        result_index, _ = _view_result(items, call_item["call_id"])
        result_item = items.pop(result_index)
        insert_at = _second_index(items)
        items[insert_at:insert_at] = [call_item, result_item]
        second_index = _second_index(items)
        call_index, call_item = _view_call(items)
        result_index, result_item = _view_result(items, call_item["call_id"])
        caption_index = _caption_index(items)
        assert call_index == second_index - 2 and result_index == second_index - 1
        assert caption_index > second_index
        assert _reference(view) in result_item["output"]
        assert _reference(view) not in items[caption_index]["content"][0]["text"]

    _moved_refusal(tmp_path, action, payload, mutate)


# * Moving the whole pair and caption together must keep the already closed C2-R3-01 refusal.
@pytest.mark.parametrize(("action", "payload"), CUTS)
def test_cut_refuses_moved_whole_view_image_group(tmp_path, action, payload):
    """Moving the call, result and caption together is the closed C2-R3-01 pair-and-caption case."""
    def mutate(items, root):
        call_index, call_item = _view_call(items)
        result_index, result_item = _view_result(items, call_item["call_id"])
        caption_index = _caption_index(items)
        group = [items[call_index], items[result_index], items[caption_index]]
        for index in sorted((call_index, result_index, caption_index), reverse=True):
            del items[index]
        insert_at = _second_index(items)
        items[insert_at:insert_at] = group
        second_index = _second_index(items)
        assert _caption_index(items) == second_index - 1
        assert _view_call(items)[0] == second_index - 3

    _moved_refusal(tmp_path, action, payload, mutate)


# * A legacy group without bindings needs surviving call, result and caption evidence before a cut.
def _assert_legacy_cut_kept(tmp_path, scene, action, payload):
    root, sid = scene["root"], scene["sid"]
    before_items = _read_items(root)
    expected_prefix = before_items[:_second_index(before_items)]
    before_files = _state_files(root)
    before_dirs = _session_dirs()
    legacy_before = _legacy_record(root, scene["old_call"])
    client = Client(tmp_path / "project")
    try:
        at = f"/api/sessions/{sid}"
        assert client.request(at)[0] == 200
        status, body = client.request(at + "/" + action, payload)
        assert status == 200, (status, body.get("code"), body.get("error"))
        if action == "branch":
            assert body.get("id") and body["id"] != sid
            assert _state_files(root) == before_files
            assert _session_dirs() == sorted([*before_dirs, body["id"]])
            target_id = body["id"]
            target = session.sessions_dir() / target_id
        else:
            assert body.get("conversation") is True and body.get("text") == SECOND
            assert _session_dirs() == before_dirs
            target_id, target = sid, root
        assert _read_items(target) == expected_prefix
        if action == "branch":
            status, opened = client.request(f"/api/sessions/{target_id}")
            assert status == 200
            history = opened["history"]
        else:
            history = body["history"]
        assert [entry["text"] for entry in history if entry.get("type") == "user"] == ["first question"]
        tools = [entry for entry in history
                 if entry.get("type") == "tool" and entry.get("name") == "view_image"]
        assert len(tools) == 1 and tools[0].get("ok") is True
        assert _legacy_record(target, scene["old_call"]) == legacy_before
        assert not any(record.get("kind") == "manual_image" for record in journal_records(target))
        assert "manual_images" not in _read_meta(target)
    finally:
        client.close()


@pytest.mark.parametrize("form", ["responses", "chat"])
@pytest.mark.parametrize(("action", "payload"), CUTS)
def test_cut_keeps_intact_legacy_view_image_group_with_matching_modern_view(tmp_path, form, action, payload):
    """An old pic.webp group and a later identical view are not the same occurrence: the cut succeeds."""
    with _legacy_scene(tmp_path, form) as scene:
        _assert_legacy_cut_kept(tmp_path, scene, action, payload)


@pytest.mark.parametrize(("action", "payload"), CUTS)
def test_cut_keeps_legacy_view_image_group_with_exact_journal_text(tmp_path, action, payload):
    """The same legacy group with a matching Harbor journal text is accepted, not refused."""
    with _legacy_scene(tmp_path, "responses", legacy_text=True) as scene:
        _assert_legacy_cut_kept(tmp_path, scene, action, payload)


@pytest.mark.skipif(os.name != "nt", reason="drive-less rooted paths only resolve this way on Windows")
@pytest.mark.parametrize(("action", "payload"), CUTS)
def test_cut_keeps_legacy_view_image_group_with_rooted_windows_argument(tmp_path, action, payload):
    """A drive-less rooted argument must match the absolute Windows event path for both Web cuts."""
    with _legacy_scene(tmp_path, "responses", rooted=True) as scene:
        _assert_legacy_cut_kept(tmp_path, scene, action, payload)


@pytest.mark.parametrize("scenario", ["extra-active-caption", "copy-without-manual-binding", "lost-legacy-result"])
@pytest.mark.parametrize(("action", "payload"), CUTS)
def test_cut_refuses_orphaned_caption_beside_legacy_group(tmp_path, action, payload, scenario):
    """One legacy proof covers one caption; an extra unbound caption or missing old result is refused."""
    with _legacy_scene(tmp_path, "responses") as scene:
        root, sid = scene["root"], scene["sid"]
        items = _read_items(root)
        second = _second_index(items)
        old_caption, new_caption = (index for index, _ in _captions(items, LEGACY_CAPTION))
        assert old_caption < second < new_caption
        if scenario == "extra-active-caption":
            moved = items.pop(new_caption)
            items.insert(_second_index(items), moved)
            _write_items(root, items)
            edited = _read_items(root)
            second = _second_index(edited)
            assert _captions(edited, LEGACY_CAPTION)[1][0] == second - 1
            assert _result_for(edited, "responses", scene["new_call"])[0] > second
        elif scenario == "copy-without-manual-binding":
            items.insert(_second_index(items), copy.deepcopy(items[old_caption]))
            _write_items(root, items)
            edited = _read_items(root)
            second = _second_index(edited)
            assert _captions(edited, LEGACY_CAPTION)[1][0] == second - 1
            assert not journal_records(root, "manual_image")
            assert not _read_meta(root).get("manual_images")
        else:
            old_result_index, _ = _result_for(items, "responses", scene["old_call"])
            items.pop(old_result_index)
            _write_items(root, items)
            edited = _read_items(root)
            assert not any(item.get("type") == "function_call_output"
                           and item.get("call_id") == scene["old_call"] for item in edited)
            assert _captions(edited, LEGACY_CAPTION)[0][0] < _second_index(edited)
        _reopen_and_cut(tmp_path, sid, root, action, payload)


# * An ordinary view_image in the retained turn must stay bound, visible and downloadable after the cut.
@pytest.mark.parametrize(("action", "payload"), CUTS)
def test_normal_cut_keeps_view_image_with_result_and_journal_binding(tmp_path, action, payload):
    """A view_image in turn 1 stays bound and visible when the cut only discards the later user message."""
    srv = FakeResponses([[call("view_image", 1, path="pic.png")], [say("First answer.")],
                         [say("Second answer.")]])
    client = Client(tmp_path / "project")
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(client.hub.cwd, True)
        (client.hub.cwd / "pic.png").write_bytes(make_png(4, 5, b"r5b-keep"))
        status, made = client.request("/api/sessions", {})
        assert status == 200
        sid = made["id"]
        at = f"/api/sessions/{sid}"
        root = session.sessions_dir() / sid
        seen = []
        client.events(sid, seen)
        assert client.request(at + "/message", {"text": "first question"})[0] == 200
        wait_until(lambda: sum(event["type"] == "idle" for event in seen) == 1, what="the first turn")
        assert client.request(at + "/message", {"text": SECOND})[0] == 200
        wait_until(lambda: sum(event["type"] == "idle" for event in seen) == 2, what="the second turn")
        assert len(srv.requests) == 3

        if action == "rewind":
            status, body = client.request(at + "/" + action, payload)
            assert status == 200 and body["conversation"] is True and body["text"] == SECOND
            target_id, target = sid, root
        else:
            source_before = (root / "transcript.json").read_bytes()
            status, body = client.request(at + "/" + action, payload)
            assert status == 200
            target_id = body["id"]
            target = session.sessions_dir() / target_id
            assert (root / "transcript.json").read_bytes() == source_before

        items = _read_items(target)
        caption_index = _caption_index(items)
        call_index, call_item = _view_call(items)
        result_index, result_item = _view_result(items, call_item["call_id"])
        view = _view_event(target)
        assert call_index < result_index < caption_index
        assert _reference(view) in result_item["output"]
        assert not any(event.get("type") == "message" and event.get("role") == "user"
                       and textutil.user_item_text(event).strip().endswith(SECOND) for event in items)

        status, opened = client.request(f"/api/sessions/{target_id}")
        assert status == 200
        tools = [entry for entry in opened["history"]
                 if entry.get("type") == "tool" and entry.get("name") == "view_image"]
        assert len(tools) == 1 and tools[0]["ok"] is True
        ref = view["attachments"][0]
        headers, raw = client.raw(f"/api/sessions/{target_id}/images/{Path(ref['path']).name}")
        assert headers.get("Content-Type") == "image/webp"
        assert raw == _inline_bytes(_images(items[caption_index])[0])
    finally:
        client.close()
        srv.close()


# * A confirmed human literal with the same caption and bytes is not a harness caption, so it rewinds.
def test_rewind_keeps_confirmed_user_literal_with_attached_image(tmp_path):
    """A human message that looks like a caption and matches a discarded view_image is still rewound."""
    literal = make_png(3, 2, b"r5b-literal")
    literal_webp = expected_webp(literal)
    srv = FakeResponses([[say("First.")], [say("Second.")],
                         [call("view_image", 1, path="pic.png")], [say("Third.")]])
    client = Client(tmp_path / "project")
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(client.hub.cwd, True)
        (client.hub.cwd / "pic.png").write_bytes(literal)
        status, made = client.request("/api/sessions", {})
        assert status == 200
        sid = made["id"]
        at = f"/api/sessions/{sid}"
        root = session.sessions_dir() / sid
        seen = []
        client.events(sid, seen)
        assert client.request(at + "/message", {"text": "first question"})[0] == 200
        wait_until(lambda: sum(event["type"] == "idle" for event in seen) == 1, what="the first turn")
        upload = base64.b64encode(literal).decode()
        status, _ = client.request(at + "/message", {"text": CAPTION, "images": [{"name": "literal.png",
                                                                                  "data": upload}]})
        assert status == 200
        wait_until(lambda: sum(event["type"] == "idle" for event in seen) == 2, what="the second turn")
        assert client.request(at + "/message", {"text": "third question"})[0] == 200
        wait_until(lambda: sum(event["type"] == "idle" for event in seen) == 3, what="the third turn")
        assert len(srv.requests) == 4
        users = [event for event in journal_records(root, "user") if event.get("text") == CAPTION]
        assert len(users) == 1 and users[0].get("images") == 1 and users[0].get("display") == CAPTION
        view = _view_event(root)
        assert view["caption"] == CAPTION
        assert view["attachments"][0]["sha256"] == hashlib.sha256(literal_webp).hexdigest()
        items = _read_items(root)
        matching = [item for item in items if item.get("role") == "user"
                    and _text(item).strip() == CAPTION and _images(item)]
        assert len(matching) == 2
        assert [_inline_bytes(_images(item)[0]) for item in matching] == [literal_webp, literal_webp]

        status, body = client.request(at + "/rewind", {"n": 2, "what": "conversation"})
        assert status == 200 and body["conversation"] is True and body["text"] == "third question"

        items = _read_items(root)
        literals = [item for item in items if item.get("role") == "user"
                    and _text(item).strip() == CAPTION and _images(item)]
        assert len(literals) == 1
        assert _inline_bytes(_images(literals[0])[0]) == literal_webp
        assert not any(item.get("role") == "user" and textutil.user_item_text(item).strip() == "third question"
                       for item in items)
        assert not [entry for entry in body["history"]
                    if entry.get("type") == "tool" and entry.get("name") == "view_image"]
        shown = [entry for entry in body["history"] if entry["type"] == "user"]
        assert [(entry["text"], entry["images"]) for entry in shown] == [("first question", 0), (CAPTION, 1)]
        assert shown[-1]["pictures"]
    finally:
        client.close()
        srv.close()
