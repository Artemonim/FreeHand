"""Headless Chromium E2E for checkpoint compacted usage in the Web UI (Desktop shares Controller and SSE)."""
from __future__ import annotations

import json
import re
import threading
import time
import urllib.request

import test_web_e2e as e2e
from browser_ui import key
from checkpoint_usage_helpers import (append_journal, checkpoint_call, configure_responses, read_items,
                                      text_token_bounds, write_items)
from fakes import FakeResponses, say
from freehand import session

chrome_page = e2e.chrome_page


def _post(httpd, path: str, body: dict) -> dict:
    hub = httpd.RequestHandlerClass.hub
    request = urllib.request.Request(
        f"http://127.0.0.1:{httpd.server_address[1]}{path}", data=json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {hub.token}", "Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.loads(response.read() or b"{}")


def _state_fields(page) -> dict:
    return page.eval("""({
        tokens: view.state?.compacted_tokens || 0,
        checkpoints: view.state?.compacted_checkpoints || 0,
        items: view.state?.compacted_items || 0,
        unestimated: view.state?.compacted_unestimated_checkpoints || 0,
        unestimated_items: view.state?.compacted_unestimated_items || 0,
    })""")


def _estimate_magnitude(text: str) -> float:
    match = re.fullmatch(r"≈\s*([0-9][0-9,.]*)\s*([KMB]?)", text.strip())
    assert match, text
    scale = {"": 1, "K": 1_000, "M": 1_000_000, "B": 1_000_000_000}[match.group(2)]
    return float(match.group(1).replace(",", "")) * scale


def _extra_position(text: str) -> tuple[str, list[int]]:
    head, sep, tail = text.partition("+")
    assert sep and "+" not in tail, text
    return head.strip(), [int(n) for n in re.findall(r"\d+", tail.replace(",", ""))]


def test_web_checkpoint_usage_counts_only_after_acceptance_and_survives_reload_cold_branch(
        tmp_path, isolated_home, chrome_page):
    long_reply = "a" * 8000
    received, release = threading.Event(), threading.Event()

    def held_accept(_body):
        received.set()
        assert release.wait(20)
        return [say("accepted after checkpoint")]

    srv = FakeResponses([[say(long_reply)], [checkpoint_call(1)], held_accept, [say("next turn ok")]])
    configure_responses(srv.url)
    project = tmp_path / "project"
    project.mkdir()
    page = chrome_page
    httpd = e2e._serve_page(project, srv, page)
    try:
        e2e._type(page, "Seed a long history")
        key(page, "Enter")
        page.wait_for("view.state?.model_calls === 1 && !view.state.busy && $('session-compacted').textContent === '0'")
        sid = page.eval("view.session")
        folder = session.sessions_dir() / sid
        assert long_reply in json.dumps(read_items(folder), ensure_ascii=False)

        e2e._type(page, "Compact the context")
        key(page, "Enter")
        assert received.wait(15), "the ordinary request after the checkpoint did not arrive"
        # * The checkpoint draft is already on the wire, yet nothing is counted before acceptance.
        assert long_reply not in json.dumps(srv.requests[2]["input"], ensure_ascii=False)
        page.wait_for("$('session-compacted').textContent === '0' && view.state.compacted_checkpoints === 0")
        assert page.eval("view.state.compacted_tokens") == 0
        assert page.eval("$('session-compaction').checkVisibility()")

        release.set()
        page.wait_for("view.state?.model_calls === 3 && !view.state.busy")
        fields = _state_fields(page)
        low, high = text_token_bounds(len(long_reply), low=0.85, high=1.2)
        assert low <= fields["tokens"] <= high, fields
        assert fields["checkpoints"] == 1 and fields["items"] >= 1 and fields["unestimated"] == 0, fields
        saved = fields["tokens"]
        assert page.eval(f"$('session-compacted').textContent === '≈' + tokens({saved})")
        shown = page.eval("$('session-compacted').textContent")
        assert low <= _estimate_magnitude(shown) <= high, shown

        # * A warm reload must keep the same visible value.
        page.navigate(e2e.server.address(httpd, httpd.RequestHandlerClass.hub) + "#" + sid)
        page.wait_for(f"view.session === {sid!r} && view.state?.model_calls === 3 && !view.state.busy")
        assert _state_fields(page) == fields
        assert page.eval(f"$('session-compacted').textContent === '≈' + tokens({saved})")
        shown = page.eval("$('session-compacted').textContent")
        assert low <= _estimate_magnitude(shown) <= high, shown

        # * A cold load from a fresh server must read the journal totals.
        httpd.shutdown()
        httpd.server_close()
        httpd = e2e._serve_page(project, srv, page)
        page.eval(f"location.hash = {sid!r}")
        page.wait_for(f"view.session === {sid!r} && view.state?.model_calls === 3 && !view.state.busy")
        cold = _state_fields(page)
        assert cold == fields, cold
        assert page.eval(f"$('session-compacted').textContent === '≈' + tokens({saved})")
        shown = page.eval("$('session-compacted').textContent")
        assert low <= _estimate_magnitude(shown) <= high, shown

        # * A branch at the latest turn must inherit the journal totals and render them.
        status = _post(httpd, f"/api/sessions/{sid}/branch", {"n": 1})
        branch_id = status["id"]
        page.eval(f"void openSession({branch_id!r})")
        page.wait_for(f"view.session === {branch_id!r} && view.state?.model_calls === 3 && !view.state.busy")
        branched = _state_fields(page)
        assert branched == fields, branched
        assert page.eval(f"$('session-compacted').textContent === '≈' + tokens({saved})")
        shown = page.eval("$('session-compacted').textContent")
        assert low <= _estimate_magnitude(shown) <= high, shown

        # * The next ordinary turn on the source cannot add the same saving a second time.
        page.eval(f"void openSession({sid!r})")
        page.wait_for(f"view.session === {sid!r} && view.state?.model_calls === 3 && !view.state.busy")
        e2e._type(page, "Next ordinary turn")
        key(page, "Enter")
        page.wait_for("view.state?.model_calls === 4 && !view.state.busy")
        later = _state_fields(page)
        assert (later["tokens"], later["checkpoints"], later["items"]) == (
            saved, 1, fields["items"]), later
        assert page.eval(f"$('session-compacted').textContent === '≈' + tokens({saved})")
        shown = page.eval("$('session-compacted').textContent")
        assert low <= _estimate_magnitude(shown) <= high, shown
        assert not page.exceptions, page.exceptions
        assert not page.console_errors, page.console_errors
    finally:
        release.set()
        httpd.shutdown()
        httpd.server_close()
        srv.close()


def test_web_stopped_partial_reply_then_whitespace_reformat_keeps_savings_on_cold_acceptance(
        tmp_path, isolated_home, chrome_page):
    long_reply = "h" * 4000
    partial = "PARTIAL_START " + "p" * 6000 + " PARTIAL_END"
    delta_sent, release = threading.Event(), threading.Event()

    def partial_stream(_body):
        def events():
            yield {"type": "response.created", "response": {"id": "resp_partial", "status": "in_progress",
                                                            "output": []}}
            yield {"type": "response.output_item.added", "output_index": 0,
                   "item": {"type": "message", "id": "msg_partial", "role": "assistant",
                            "status": "in_progress", "content": []}}
            yield {"type": "response.output_text.delta", "output_index": 0, "delta": partial}
            delta_sent.set()
            assert release.wait(20)
            yield {"type": "response.output_item.done", "output_index": 0,
                   "item": {"type": "message", "id": "msg_partial", "role": "assistant", "status": "completed",
                            "content": [{"type": "output_text", "text": partial, "annotations": []}]}}
            yield {"type": "response.completed", "response": {
                "id": "resp_partial", "status": "completed", "model": "fake", "output": [],
                "usage": {"input_tokens": 1200, "output_tokens": 150}}}
        return ("sse", events())

    srv = FakeResponses([[say(long_reply)], [checkpoint_call(1)], partial_stream,
                         [say("accepted after cold restart")]])
    configure_responses(srv.url)
    project = tmp_path / "project"
    project.mkdir()
    page = chrome_page
    httpd = e2e._serve_page(project, srv, page)
    try:
        e2e._type(page, "Seed a long context")
        key(page, "Enter")
        page.wait_for("view.state?.model_calls === 1 && !view.state.busy && $('session-compacted').textContent === '0'")
        sid = page.eval("view.session")
        folder = session.sessions_dir() / sid

        e2e._type(page, "Compact the context")
        key(page, "Enter")
        assert delta_sent.wait(15), "the partial reply stream did not start"
        page.wait_for("document.body.innerText.includes('PARTIAL_END') && view.state?.busy")
        page.wait_for("document.querySelector('#send.stop')?.checkVisibility() && !view.sending")
        key(page, "Escape")
        page.wait_for("performance.getEntriesByType('resource').some(r => r.name.endsWith('/interrupt'))")
        release.set()
        page.wait_for("!view.state.busy && view.state.model_calls === 2 && $('session-compacted').textContent === '0'")
        stopped = _state_fields(page)
        assert stopped["tokens"] == 0 and stopped["checkpoints"] == 0, stopped
        assert "PARTIAL_END" in json.dumps(read_items(folder), ensure_ascii=False)

        httpd.shutdown()
        httpd.server_close()
        # * A whitespace-only reformat while the checkpoint acceptance is pending must not break matching.
        original = (folder / "transcript.json").read_bytes()
        items = read_items(folder)
        write_items(folder, items, indent=2)
        assert (folder / "transcript.json").read_bytes() != original
        assert read_items(folder) == items

        httpd = e2e._serve_page(project, srv, page)
        page.eval(f"location.hash = {sid!r}")
        page.wait_for(f"view.session === {sid!r} && view.state?.model_calls === 2 && !view.state.busy")
        assert page.eval("view.state.compacted_tokens") == 0
        assert page.eval("$('session-compacted').textContent === '0'")

        e2e._type(page, "Accept after cold restart")
        key(page, "Enter")
        page.wait_for("view.state?.model_calls === 3 && !view.state.busy")
        fields = _state_fields(page)
        low, high = text_token_bounds(len(long_reply), low=0.85, high=1.2)
        assert low <= fields["tokens"] <= high, fields
        assert fields["checkpoints"] == 1 and fields["items"] >= 1, fields
        saved = fields["tokens"]
        assert page.eval(f"$('session-compacted').textContent === '≈' + tokens({saved})")
        shown = page.eval("$('session-compacted').textContent")
        assert low <= _estimate_magnitude(shown) <= high, shown
        sent = json.dumps(srv.requests[3]["input"], ensure_ascii=False)
        assert "PARTIAL_END" in sent and "short summary" in sent and long_reply not in sent

        # * A cold reload must not count the accepted saving a second time.
        httpd.shutdown()
        httpd.server_close()
        httpd = e2e._serve_page(project, srv, page)
        page.eval(f"location.hash = {sid!r}")
        page.wait_for(f"view.session === {sid!r} && view.state?.model_calls === 3 && !view.state.busy")
        reloaded = _state_fields(page)
        assert reloaded["tokens"] == saved and reloaded["checkpoints"] == 1, reloaded
        assert page.eval(f"$('session-compacted').textContent === '≈' + tokens({saved})")
        shown = page.eval("$('session-compacted').textContent")
        assert low <= _estimate_magnitude(shown) <= high, shown
        assert not page.exceptions, page.exceptions
        assert not page.console_errors, page.console_errors
    finally:
        release.set()
        httpd.shutdown()
        httpd.server_close()
        srv.close()


def test_web_legacy_and_mixed_journal_counts_and_renders_old_checkpoints_separately(
        tmp_path, isolated_home, chrome_page):
    long_reply = "m" * 4000
    srv = FakeResponses([[say(long_reply)], [checkpoint_call(1, "fresh checkpoint")],
                         [say("fresh checkpoint accepted")]])
    configure_responses(srv.url)
    project = tmp_path / "project"
    project.mkdir()
    page = chrome_page
    httpd = e2e._serve_page(project, srv, page)
    try:
        e2e._type(page, "Seed history for legacy journal")
        key(page, "Enter")
        page.wait_for("view.state?.model_calls === 1 && !view.state.busy && $('session-compacted').textContent === '0'")
        sid = page.eval("view.session")
        folder = session.sessions_dir() / sid
        httpd.shutdown()
        httpd.server_close()

        now = time.time()
        append_journal(folder, [
            {"ts": now, "turn": 1, "kind": "model_call", "status": "completed",
             "input_tokens": 50_000, "output_tokens": 100},
            {"ts": now + 1, "turn": 1, "kind": "tool_result", "tool": "checkpoint", "call_id": "legacy_call",
             "ok": True, "status": "ok", "compacted_items": 411,
             "summary": "[harness] checkpoint {\"status\": \"ok\", \"compacted_items\": 411}"},
            {"ts": now + 2, "turn": 1, "kind": "model_call", "status": "completed",
             "input_tokens": 12_000, "output_tokens": 100},
            {"ts": now + 3, "kind": "tool_result", "tool": "checkpoint", "ok": True, "status": "noop",
             "compacted_items": 0},
            {"ts": now + 4, "kind": "tool_error", "tool": "checkpoint", "ok": False, "status": "error",
             "compacted_items": 7},
            {"ts": now + 5, "kind": "tool_result", "tool": "checkpoint", "ok": True, "status": "error",
             "compacted_items": 7},
            {"ts": now + 6, "kind": "tool_result", "tool": "checkpoint", "ok": True, "status": "ok",
             "compacted_items": "9"},
            {"ts": now + 7, "kind": "tool_result", "tool": "checkpoint", "ok": True, "status": "ok",
             "compacted_items": -3},
            {"ts": now + 8, "kind": "tool_result", "tool": "checkpoint", "ok": False, "status": "ok",
             "compacted_items": 5},
            {"ts": now + 9, "kind": "tool_result", "tool": "checkpoint", "ok": True, "status": "ok"},
            {"ts": now + 10, "kind": "tool_result", "tool": "bash", "ok": True, "status": "ok",
             "compacted_items": 13},
            # * A new-format zero-saving checkpoint (for example only unsent reasoning removed) is measured.
            {"ts": now + 11, "kind": "tool_result", "tool": "checkpoint", "ok": True, "status": "ok",
             "compacted_items": 2, "tokens_before": 1000, "tokens_after_est": 1000,
             "summary": "[harness] checkpoint {\"status\": \"ok\", \"compacted_items\": 2}"},
            {"ts": now + 12, "kind": "model_call", "status": "completed",
             "input_tokens": 4_000, "output_tokens": 100},
        ])

        httpd = e2e._serve_page(project, srv, page)
        page.eval(f"location.hash = {sid!r}")
        page.wait_for(f"view.session === {sid!r} && view.state?.model_calls === 1 && !view.state.busy")
        legacy = _state_fields(page)
        assert legacy == {"tokens": 0, "checkpoints": 2, "items": 413, "unestimated": 1,
                          "unestimated_items": 411}, legacy
        dom_legacy = page.eval("$('session-compacted').textContent")
        assert dom_legacy.startswith("≈0"), dom_legacy
        legacy_head, legacy_extra = _extra_position(dom_legacy)
        assert _estimate_magnitude(legacy_head) == 0, dom_legacy
        assert legacy_extra == [1], dom_legacy
        title_legacy = page.eval("$('session-compaction').title")
        assert "411" in title_legacy and "0" in title_legacy
        legacy_lines = title_legacy.splitlines()
        assert sum("411" in line for line in legacy_lines) == 1, legacy_lines
        missing_legacy = [int(n) for n in re.findall(r"\d+", next(
            line for line in legacy_lines if "411" in line))]
        assert missing_legacy == [1, 411], legacy_lines

        # * A legacy-only journal shows the operation count without pretending to know a token saving.
        legacy_only = session.create(project, interactive=True, web=True)
        append_journal(legacy_only, [
            {"kind": "tool_result", "tool": "checkpoint", "call_id": "legacy_only", "ok": True,
             "status": "ok", "compacted_items": 411,
             "summary": "[harness] checkpoint {\"status\": \"ok\", \"compacted_items\": 411}"},
            {"kind": "model_call", "status": "completed", "input_tokens": 50_000, "output_tokens": 10},
        ])
        page.eval(f"void openSession({legacy_only.name!r})")
        page.wait_for(f"view.session === {legacy_only.name!r} && Boolean(view.state) && !view.state.busy")
        legacy_only_state = _state_fields(page)
        assert legacy_only_state == {"tokens": 0, "checkpoints": 1, "items": 411, "unestimated": 1,
                                    "unestimated_items": 411}, legacy_only_state
        assert not page.eval("$('session-compacted').textContent.startsWith('≈')")
        assert "411" in page.eval("$('session-compacted').textContent")
        legacy_only_text = page.eval("$('session-compacted').textContent")
        assert "+" not in legacy_only_text, legacy_only_text
        assert [int(n) for n in re.findall(r"\d+", legacy_only_text)] == [1, 411], legacy_only_text

        page.eval(f"void openSession({sid!r})")
        page.wait_for(f"view.session === {sid!r} && Boolean(view.state) && !view.state.busy")

        # * A fresh checkpoint adds only its own token estimate; the old unestimated entry stays separate.
        e2e._type(page, "Create a fresh checkpoint")
        key(page, "Enter")
        page.wait_for("view.state?.model_calls === 3 && !view.state.busy")
        fresh = _state_fields(page)
        low, high = text_token_bounds(len(long_reply), low=0.85, high=1.2)
        assert low <= fresh["tokens"] <= high, fresh
        assert fresh["checkpoints"] == 3 and fresh["unestimated"] == 1
        assert fresh["unestimated_items"] == 411 and fresh["items"] > 413, fresh
        assert page.eval("$('session-compacted').textContent.startsWith('≈')")
        dom_fresh = page.eval("$('session-compacted').textContent")
        fresh_head, fresh_extra = _extra_position(dom_fresh)
        assert low <= _estimate_magnitude(fresh_head) <= high, dom_fresh
        assert fresh_extra == [1], dom_fresh
        fresh_title = page.eval("$('session-compaction').title")
        assert "411" in fresh_title and "413" not in fresh_title
        fresh_lines = fresh_title.splitlines()
        assert sum("411" in line for line in fresh_lines) == 1, fresh_lines
        missing_fresh = [int(n) for n in re.findall(r"\d+", next(
            line for line in fresh_lines if "411" in line))]
        assert missing_fresh == [1, 411], fresh_lines
        assert not page.exceptions, page.exceptions
        assert not page.console_errors, page.console_errors
    finally:
        httpd.shutdown()
        httpd.server_close()
        srv.close()
