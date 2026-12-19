"""The session plan's compact progress indicator, rewind notice and settings toggle in the real web UI."""
from __future__ import annotations

from fakes import FakeResponses, call, say
from freehand import session
from freehand.runtime import todotool
import test_web_e2e as e2e
import test_workbench as wb
from test_web_workbench import start

chrome_page = e2e.chrome_page
client = wb.client


def test_todo_progress_rewind_note_and_settings_toggle(client, chrome_page):
    plan = [
        {"id": "1", "title": "Inspect code", "status": "completed"},
        {"id": "2", "title": "Write tests", "status": "in_progress"},
        {"id": "3", "title": "Review", "status": "blocked", "blocked_reason": "needs user"},
        {"id": "4", "title": "Finish", "status": "pending"},
    ]
    srv = FakeResponses([
        [call("todo", 1, action="replace", todos=plan)], [say("Plan recorded.")],
        [call("todo", 2, action="clear")], [say("Plan cleared.")],
    ])
    try:
        session.save_setting("api_base", srv.url)
        session.save_setting("model", "fake")
        session.save_setting("auth", "none")
        sid = wb.create(client)
        controller = client.hub.controller(sid)
        start(chrome_page, client, sid)
        chrome_page.wait_for("view.stream?.readyState === EventSource.OPEN && sessionReady === null")
        e2e._type(chrome_page, "Make a plan")
        e2e._press(chrome_page, "Enter", 13)
        chrome_page.wait_for("view.state && !view.state.busy && view.state.todos.length === 4")
        box = "$('todo-progress')"
        assert not chrome_page.eval(f"{box}.hidden")
        assert chrome_page.eval("document.querySelector('#todo-progress progress').max") == 4
        assert chrome_page.eval("document.querySelector('#todo-progress progress').value") == 1
        assert "1/4" in chrome_page.eval(f"{box}.textContent")
        blocked = sum(1 for item in plan if item["status"] == "blocked")
        warning = chrome_page.eval("document.querySelector('#todo-progress .todo-warning')?.textContent || ''")
        assert [int(token) for token in warning.split() if token.isdigit()] == [blocked]
        assert chrome_page.eval("document.querySelector('#todo-progress .todo-current').textContent") == "Write tests"
        assert chrome_page.eval(f"{box}.children.length") == 1
        plan_bytes = (controller.dir / "todos.json").read_bytes()

        chrome_page.eval("[...document.querySelectorAll('.you .back')].pop().click()")
        chrome_page.wait_for("dialog.open && Boolean(dialog.querySelector('.rewind-confirm:not(:disabled)'))")
        notes = chrome_page.eval(" [...dialog.querySelectorAll('form > p')]"
                                 ".filter(p => !p.classList.contains('rewind-status')).map(p => p.textContent)")
        assert len(notes) == 2 and notes[1].strip() and notes[1] != notes[0]
        if chrome_page.eval("dialog.querySelector('[name=revert-files]').checked"):
            chrome_page.eval("dialog.querySelector('[name=revert-files]').click()")
        chrome_page.eval("dialog.querySelector('.rewind-confirm').click()")
        chrome_page.wait_for("!dialog.open && view.state?.todos_preserved === true")
        assert (controller.dir / "todos.json").read_bytes() == plan_bytes
        assert not chrome_page.eval(f"{box}.hidden")
        assert chrome_page.eval(f"{box}.children.length") == 2
        notice = chrome_page.eval(f"{box}.children[1].textContent.trim()")
        assert notice and notice != chrome_page.eval(f"{box}.children[0].textContent.trim()")
        assert chrome_page.eval("view.state.todos.length") == 4

        chrome_page.eval("setInput('')")
        e2e._type(chrome_page, "Clear the plan")
        e2e._press(chrome_page, "Enter", 13)
        chrome_page.wait_for("view.state && !view.state.busy && view.state.todos.length === 0")
        assert chrome_page.eval(f"{box}.hidden") is True

        chrome_page.eval("document.getElementById('settings').click()")
        chrome_page.wait_for("document.querySelector('#dialog nav button[data-tab=defaults]') !== null")
        chrome_page.eval("document.querySelector('#dialog nav button[data-tab=defaults]').click()")
        switch = "document.querySelector('#dialog .todo-tool-setting [role=switch]')"
        chrome_page.wait_for(f"{switch}?.getAttribute('aria-checked') === 'true' && !{switch}.disabled")
        chrome_page.eval(f"{switch}.click()")
        chrome_page.wait_for(f"{switch}?.getAttribute('aria-checked') === 'false' && !{switch}.disabled")
        assert session.read_settings()["todo_tool"] == {"enabled": False}
        assert client.request("/api/settings")[1]["todo_tool"] == {"enabled": False}
        chrome_page.eval(f"{switch}.click()")
        chrome_page.wait_for(f"{switch}?.getAttribute('aria-checked') === 'true' && !{switch}.disabled")
        assert session.read_settings()["todo_tool"] == {"enabled": True}
        assert client.request("/api/settings")[1]["todo_tool"] == {"enabled": True}
        chrome_page.eval("document.getElementById('dialog').close()")

        session.save_setting("todo_tool", {"enabled": False})
        sid2 = wb.create(client)
        controller2 = client.hub.controller(sid2)
        todotool.run(controller2.dir, {"action": "replace", "todos": plan})
        controller2.agent.load_prompt()
        assert controller2.agent.cfg["todo_tool"] == {"enabled": False}
        chrome_page.eval(f"openSession({sid2!r})")
        chrome_page.wait_for(f"view.session === {sid2!r} && view.state && !view.state.busy")
        assert chrome_page.eval("view.state.todos") == []
        assert chrome_page.eval(f"{box}.hidden") is True
        assert not chrome_page.exceptions, f"JS exceptions: {chrome_page.exceptions}"
    finally:
        srv.close()
