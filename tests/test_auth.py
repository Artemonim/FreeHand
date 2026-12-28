"""Sign in with ChatGPT against a fake OpenAI auth server; the browser is simulated by following the redirect."""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import socket
import stat
import threading
import urllib.error
import urllib.parse
import urllib.request

import pytest

from fakes import FakeAuth, signed_in_store
from freehand.runtime import auth


@pytest.fixture()
def fake_auth(monkeypatch):
    srv = FakeAuth()
    monkeypatch.setenv("FREEHAND_AUTH_BASE", srv.url)
    yield srv
    srv.close()


def browser(srv, *, client_id="oaiapp_test", state=None, seen=None):
    """Plays the user's browser: records the authorize URL, then lands on the redirect URI."""
    def open_browser(url):
        q = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).items()}
        if seen is not None:
            seen.update(q)
        srv.nonce = q["nonce"]
        params = {"code": "code-1", "state": state or q["state"],
                  "scope": "chatgpt.tokens.use.direct email offline_access openid profile resource.invoke"}
        if client_id:
            params["client_id"] = client_id
        try:
            urllib.request.urlopen(f"{q['redirect_uri']}?{urllib.parse.urlencode(params)}").read()
        except urllib.error.HTTPError:
            pass
    return open_browser


def test_first_sign_in_registers_and_stores_credentials_privately(fake_auth, isolated_home):
    store = auth.Store()
    seen: dict = {}
    acct, first = auth.login(store, port=0, open_browser=browser(fake_auth, seen=seen), notify=lambda s: None)

    assert first and acct["client_id"] == "oaiapp_test" and acct["email"] == "dev@example.com"
    assert acct["plan_usage"] is True and store.has_login()
    assert seen["client_id"] == "dynamic_agent_client" and seen["agent_name_hint"] == "Freehand"
    assert seen["ext_agent_host_id"].startswith("urn:uuid:") and seen["ext_agent_host_id"] == store.host_id()
    assert seen["scope"].split() == ["openid", "profile", "email", "offline_access", "resource.invoke",
                                     "chatgpt.tokens.use.direct"]
    assert seen["resource"] == "https://api.openai.com/v1" and seen["code_challenge_method"] == "S256"
    assert seen["redirect_uri"].startswith("http://127.0.0.1:") and seen["redirect_uri"].endswith("/auth/callback")

    form = fake_auth.forms[0]
    assert form["grant_type"] == "authorization_code" and form["client_id"] == "oaiapp_test"
    assert form["redirect_uri"] == seen["redirect_uri"] and form["resource"] == "https://api.openai.com/v1"
    challenge = base64.urlsafe_b64encode(hashlib.sha256(form["code_verifier"].encode()).digest()).rstrip(b"=").decode()
    assert challenge == seen["code_challenge"]

    if os.name != "nt":
        assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
    saved = json.loads(store.path.read_text())
    assert saved["active"] == "user-1" and saved["accounts"]["user-1"]["refresh_token"] == "refresh-1"


def test_cli_login_and_logout_use_the_offline_oauth_flow(fake_auth, monkeypatch, capsys):
    from freehand import cli

    real_login = auth.login

    def local_callback(store, **options):
        options.update(open_browser=browser(fake_auth), notify=lambda _message: None)
        return real_login(store, **options)

    monkeypatch.setattr(auth, "login", local_callback)
    monkeypatch.setattr(cli, "plan_line", lambda: "Fake plan")
    assert cli.main(["login", "--port", "0", "--no-browser"]) == 0
    assert auth.Store().has_login()
    assert "Signed in with ChatGPT" in capsys.readouterr().out
    assert cli.main(["logout"]) == 0
    assert not auth.Store().has_login()
    assert "Signed out" in capsys.readouterr().out


def test_live_sign_ins_on_the_same_requested_port_use_separate_loopback_listeners(fake_auth, tmp_path):
    opened, release = threading.Event(), threading.Event()
    seen_first: dict = {}
    finish_first = browser(fake_auth)

    def first_browser(url):
        seen_first.update({k: v[0] for k, v in urllib.parse.parse_qs(
            urllib.parse.urlsplit(url).query).items()})
        opened.set()
        assert release.wait(10)
        finish_first(url)

    first_store, second_store = auth.Store(tmp_path / "first"), auth.Store(tmp_path / "second")
    outcome: dict = {}

    def sign_in_first():
        try:
            outcome["account"] = auth.login(first_store, port=0, timeout=10, open_browser=first_browser,
                                            notify=lambda _: None)
        except Exception as exc:
            outcome["error"] = exc

    thread = threading.Thread(target=sign_in_first, daemon=True)
    thread.start()
    try:
        assert opened.wait(10)
        first_port = urllib.parse.urlsplit(seen_first["redirect_uri"]).port
        assert first_port and seen_first["redirect_uri"].startswith("http://127.0.0.1:")
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            # * A socket asking to share the port must not be able to take redirects meant for this sign-in.
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                with pytest.raises(OSError):
                    probe.bind(("127.0.0.1", first_port))
        seen_second: dict = {}
        account, _ = auth.login(second_store, port=first_port, timeout=10,
                                open_browser=browser(fake_auth, seen=seen_second), notify=lambda _: None)
        second_port = urllib.parse.urlsplit(seen_second["redirect_uri"]).port
        assert second_port and second_port != first_port
        assert seen_second["redirect_uri"].startswith("http://127.0.0.1:")
        assert seen_second["state"] != seen_first["state"] and account["client_id"] == "oaiapp_test"
        assert second_store.has_login()
    finally:
        release.set()
        thread.join(15)
    assert not thread.is_alive()
    assert "error" not in outcome and outcome["account"][0]["client_id"] == "oaiapp_test"
    assert first_store.has_login()


def test_wrong_state_is_ignored_and_the_real_callback_still_completes(fake_auth):
    store = auth.Store()
    real = browser(fake_auth)

    def open_browser(url):
        browser(fake_auth, state="forged")(url)     # rejected with 400, sign-in keeps waiting
        real(url)
    acct, _ = auth.login(store, port=0, open_browser=open_browser, notify=lambda s: None)
    assert acct["client_id"] == "oaiapp_test" and len(fake_auth.forms) == 1


def test_repeated_callback_for_the_accepted_state_is_rejected_and_keeps_the_first_result(fake_auth):
    """A second tab repeating the accepted state gets 409 and does not replace the first callback result."""
    store = auth.Store()

    def open_browser(url):
        query = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).items()}
        fake_auth.nonce = query["nonce"]
        first = urllib.parse.urlencode({"code": "code-1", "state": query["state"], "client_id": "oaiapp_test"})
        with urllib.request.urlopen(f"{query['redirect_uri']}?{first}", timeout=10) as response:
            assert response.status == 200
            response.read()
        # * open_browser is still running, so the loopback listener is alive for this second request.
        second = urllib.parse.urlencode({"error": "access_denied", "state": query["state"]})
        with pytest.raises(urllib.error.HTTPError) as rejected:
            urllib.request.urlopen(f"{query['redirect_uri']}?{second}", timeout=10)
        assert rejected.value.code == 409
        rejected.value.close()

    account, _ = auth.login(store, port=0, timeout=10, open_browser=open_browser, notify=lambda _: None)
    assert account["client_id"] == "oaiapp_test" and store.has_login()
    assert [form["grant_type"] for form in fake_auth.forms] == ["authorization_code"]


def test_registration_without_issued_client_id_is_incomplete(fake_auth):
    with pytest.raises(auth.AuthError, match="registration incomplete"):
        auth.login(auth.Store(), port=0, open_browser=browser(fake_auth, client_id=None), notify=lambda s: None)
    assert not fake_auth.forms


def test_later_sign_in_reuses_the_issued_client_id(fake_auth):
    store = auth.Store()
    auth.login(store, port=0, open_browser=browser(fake_auth), notify=lambda s: None)
    auth.logout(store)
    seen: dict = {}
    acct, first = auth.login(store, port=0, open_browser=browser(fake_auth, client_id=None, seen=seen),
                             notify=lambda s: None)
    assert not first and acct["client_id"] == "oaiapp_test"
    assert seen["client_id"] == "oaiapp_test" and "agent_name_hint" not in seen
    assert seen["login_hint"] == "dev@example.com" and seen["ext_agent_host_id"] == store.host_id()


def test_nonce_mismatch_is_rejected(fake_auth, monkeypatch):
    real_post = auth.post_form

    def post_form(url, fields, timeout=60):
        fake_auth.nonce = "another-sign-in"             # the ID token now answers a different sign-in
        return real_post(url, fields, timeout)
    monkeypatch.setattr(auth, "post_form", post_form)
    with pytest.raises(auth.AuthError, match="nonce"):
        auth.login(auth.Store(), port=0, open_browser=browser(fake_auth), notify=lambda s: None)
    assert not auth.Store().active()


def test_grant_without_plan_scope_disables_plan_usage(monkeypatch):
    srv = FakeAuth(scope="openid profile email offline_access")
    monkeypatch.setenv("FREEHAND_AUTH_BASE", srv.url)
    try:
        acct, _ = auth.login(auth.Store(), port=0, open_browser=browser(srv), notify=lambda s: None)
    finally:
        srv.close()
    assert acct["plan_usage"] is False and not auth.Store().has_login()


def test_refresh_rotates_tokens_without_sending_scope(fake_auth, isolated_home):
    signed_in_store(isolated_home, expires_in=10)       # inside the refresh margin
    store = auth.Store()
    assert store.access_token() == "access-1"
    form = fake_auth.forms[0]
    assert form == {"grant_type": "refresh_token", "client_id": "oaiapp_test", "refresh_token": "refresh-0",
                    "resource": "https://api.openai.com/v1"}
    assert store.active()["refresh_token"] == "refresh-1"
    assert store.access_token() == "access-1" and len(fake_auth.forms) == 1      # still valid: no second refresh


def test_terminal_refresh_error_clears_tokens_but_keeps_the_registration(fake_auth, isolated_home):
    signed_in_store(isolated_home, expires_in=10)
    fake_auth.refresh_error = "refresh_token_reused"
    store = auth.Store()
    with pytest.raises(auth.NeedLogin):
        store.access_token()
    acct = store.active()
    assert "refresh_token" not in acct and "access_token" not in acct and acct["client_id"] == "oaiapp_test"


def test_logout_revokes_the_refresh_token(fake_auth, isolated_home):
    signed_in_store(isolated_home)
    store = auth.Store()
    host = store.host_id()
    assert auth.logout(store) is True
    assert fake_auth.revoked == [{"token": "refresh-0", "token_type_hint": "refresh_token", "client_id": "oaiapp_test"}]
    acct = store.active()
    assert "refresh_token" not in acct and acct["client_id"] == "oaiapp_test" and store.host_id() == host


def test_list_models_shows_only_listed_plan_models_and_reads_api_key_lists(fake_auth, monkeypatch):
    assert auth.list_models("t", fake_auth.url + "/v1") == [{"slug": "gpt-6.1-sol", "name": "GPT-6.1 Sol"}]
    monkeypatch.setattr(auth, "get_json",
                        lambda url, token=None, timeout=5: {"data": [{"id": "gpt-x"}, {"object": "model"}]})
    assert auth.list_models("sk-test") == [{"slug": "gpt-x", "name": "gpt-x"}]


def test_a_chatgpt_sign_in_is_never_sent_to_another_address_or_over_a_named_key(monkeypatch):
    from freehand.runtime import agent as agent_mod
    monkeypatch.setattr(auth.Store, "has_login", lambda self: True)
    monkeypatch.setenv("FAKEKEY", "k")
    resp = {"provider": "openai-responses", "auth": "auto"}
    assert agent_mod.plan_signs(resp)                                               # OpenAI's own address
    assert agent_mod.plan_signs({**resp, "api_base": "https://api.openai.com/v1/"})
    assert not agent_mod.plan_signs({**resp, "api_base": "http://127.0.0.1:18990/v1"})   # a gateway, a local server
    assert not agent_mod.plan_signs({**resp, "api_key_env": "FAKEKEY"})                # a key of its own, named
    assert not agent_mod.plan_signs({**resp, "auth": "api_key"})
    assert not agent_mod.plan_signs({**resp, "auth": "chatgpt", "api_base": "http://127.0.0.1:1/v1"})
    assert not agent_mod.plan_signs({"provider": "openai-chat", "auth": "auto"})


@pytest.mark.skipif(os.name == "nt", reason="Windows keeps the profile private with ACLs, not mode bits")
def test_the_home_is_private_to_its_owner_even_if_an_older_version_left_it_open(tmp_path, monkeypatch):
    fresh = tmp_path / "fresh"
    monkeypatch.setenv("FREEHAND_HOME", str(fresh))
    assert auth.home() == fresh
    assert stat.S_IMODE(fresh.stat().st_mode) == 0o700
    old = tmp_path / "old"
    old.mkdir(mode=0o755)
    old.chmod(0o755)
    monkeypatch.setenv("FREEHAND_HOME", str(old))
    auth.home()
    assert stat.S_IMODE(old.stat().st_mode) == 0o700


def _concurrent_auth_doc(token: str) -> dict:
    """Build a complete store document whose active account is always ``sub-0`` with *token* as refresh token."""
    return {"active": "sub-0", "accounts": {"sub-0": {"refresh_token": token, "email": "a@b", "plan_usage": True}}}


def _brief_error(exc: BaseException) -> str:
    """Format an exception compactly for thread-safe collection and main-thread assertion output."""
    return f"{type(exc).__name__}: {str(exc)[:400]}"


@pytest.mark.skipif(os.name != "nt", reason="Windows atomic-replace read sharing behavior")
def test_auth_store_load_tolerates_concurrent_atomic_saves_on_windows(tmp_path):
    """Concurrent Store.save calls must not make Store.load or Store.active raise or observe torn state."""
    import time

    store = auth.Store(root=tmp_path / "home")
    assert store.path.is_relative_to(tmp_path)
    store.save(_concurrent_auth_doc("tok-0"))

    start = threading.Event()
    done = threading.Event()
    lock = threading.Lock()
    writer_errors: list[str] = []
    reader_errors: list[str] = []
    error_counts = {"reader": 0}
    write_counts = [0]
    read_counts = [0, 0, 0]
    max_writes = 600

    def run_writer(index: int) -> None:
        try:
            if not start.wait(10):
                return
            for n in range(max_writes):
                if done.is_set():
                    break
                store.save(_concurrent_auth_doc(f"tok-{index}-{n}"))
                with lock:
                    write_counts[index] += 1
        except Exception as exc:
            # * Report worker exceptions on the main thread instead of losing them in thread stderr.
            with lock:
                writer_errors.append(f"writer-{index} {_brief_error(exc)}")

    def run_reader(index: int) -> None:
        reads = 0
        try:
            if not start.wait(10):
                return
            while not done.is_set():
                try:
                    data = store.load()
                    # * Every writer persists the same active subject, so a torn read would violate this shape.
                    assert isinstance(data, dict) and isinstance(data.get("accounts"), dict)
                    assert data.get("active") == "sub-0" and "sub-0" in data["accounts"]
                    acct = store.active()
                    assert acct is not None and isinstance(acct.get("refresh_token"), str)
                except Exception as exc:
                    with lock:
                        error_counts["reader"] += 1
                        if len(reader_errors) < 10:
                            reader_errors.append(f"reader-{index} {_brief_error(exc)}")
                reads += 2
        finally:
            with lock:
                read_counts[index] = reads

    # * One writer matches real token-refresh/sign-in saves without staging writer-vs-writer replace timeouts.
    writers = [threading.Thread(target=run_writer, args=(0,), daemon=True)]
    readers = [threading.Thread(target=run_reader, args=(i,), daemon=True) for i in range(3)]
    for thread in writers + readers:
        thread.start()
    start.set()
    try:
        deadline = time.monotonic() + 30
        for thread in writers:
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
    finally:
        done.set()
        for thread in writers + readers:
            thread.join(timeout=10)

    assert not any(t.is_alive() for t in writers + readers), "worker threads did not stop after done was set"
    assert error_counts["reader"] == 0 and reader_errors == [], (
        f"Store.load/active raised {error_counts['reader']} times during concurrent saves; "
        f"first errors: {reader_errors[:5]}"
    )
    assert writer_errors == [], f"concurrent writer raised: {writer_errors[:5]}"
    assert sum(write_counts) >= 100, f"too few saves completed for contention: {sum(write_counts)}"
    assert sum(read_counts) >= 500, f"too few reads completed for contention: {sum(read_counts)}"


@pytest.mark.skipif(os.name != "nt", reason="Windows atomic-replace read sharing behavior")
def test_settings_polling_tolerates_concurrent_credential_saves_on_windows(tmp_path):
    """Polling GET /api/settings?signin_service=chatgpt during credential saves must never return HTTP 500."""
    import time
    from pathlib import Path

    from test_server import Client

    freehand_home = Path(os.environ["FREEHAND_HOME"]).resolve()
    home = auth.home().resolve()
    # * Prove writes land in this test's temporary FREEHAND_HOME before any save touches auth.json.
    assert home.is_relative_to(tmp_path.resolve()), f"auth.home() escaped test tmp_path: {home}"
    assert home == freehand_home == (tmp_path / "freehand-home").resolve()
    assert home != (Path.home() / ".freehand").resolve()

    store = auth.Store(root=home)
    assert store.path.parent == home and store.path.is_relative_to(tmp_path.resolve())
    store.save(_concurrent_auth_doc("fake-token-0"))

    client = Client(tmp_path / "srvproj")
    start = threading.Event()
    writer_done = threading.Event()
    stop_writer = threading.Event()
    lock = threading.Lock()
    writer_errors: list[str] = []
    write_count = [0]
    non200: list = []
    non200_count = 0
    contract_errors: list = []
    contract_error_count = 0
    polls = 0
    max_writer_writes = 800

    def record_violation(payload, rows=None) -> None:
        nonlocal contract_error_count
        contract_error_count += 1
        if len(contract_errors) >= 5:
            return
        with lock:
            writes = write_count[0]
        done = writer_done.is_set()
        # * A post-response metadata check can itself hit Windows sharing errors during replacement.
        try:
            store.path.stat()
            exists = True
        except FileNotFoundError:
            exists = False
        except OSError:
            exists = None
        contract_errors.append({
            "violation": "unexpected_shape" if rows is None else "chatgpt_not_signed_in",
            "poll": polls,
            "writes": writes,
            "writer_done": done,
            "rows": len(rows) if rows is not None else None,
            "present": any(row.get("present") is True for row in rows) if rows is not None else None,
            "payload_home_ok": isinstance(payload, dict) and payload.get("home") == str(home),
            "env_home_ok": os.environ.get("FREEHAND_HOME") == str(home),
            "file_exists": exists,
        })

    def run_writer() -> None:
        try:
            if not start.wait(10):
                return
            for n in range(max_writer_writes):
                if stop_writer.is_set():
                    break
                store.save(_concurrent_auth_doc(f"fake-token-{n}"))
                with lock:
                    write_count[0] += 1
        except Exception as exc:
            with lock:
                writer_errors.append(_brief_error(exc))
        finally:
            writer_done.set()

    writer = threading.Thread(target=run_writer, daemon=True)
    writer.start()
    start.set()
    try:
        deadline = time.monotonic() + 40
        while (not writer_done.is_set() or polls < 150) and polls < 3000 and time.monotonic() < deadline:
            polls += 1
            try:
                status, data = client.request("/api/settings?signin_service=chatgpt")
            except Exception as exc:
                non200_count += 1
                if len(non200) < 5:
                    non200.append(("exception", _brief_error(exc)))
                continue
            if status != 200:
                non200_count += 1
                if len(non200) < 5:
                    non200.append((status, data))
            elif not (
                isinstance(data, dict)
                and isinstance(data.get("credentials"), list)
                and isinstance(data.get("signin"), dict)
                and "done" in data["signin"]
            ):
                record_violation(data)
            else:
                chatgpt_rows = [
                    c for c in data["credentials"] if isinstance(c, dict) and c.get("id") == "chatgpt"
                ]
                # * Writers always persist a non-empty refresh token, so ChatGPT must never flicker signed out.
                if not (len(chatgpt_rows) == 1 and chatgpt_rows[0].get("present") is True):
                    record_violation(data, chatgpt_rows)
    finally:
        stop_writer.set()
        writer.join(timeout=15)
        client.close()

    # * Pytest can truncate assertion details, including the first failed poll.
    if contract_errors:
        print(f"violations={contract_error_count} polls={polls} writes={write_count[0]} non200={non200_count}")
        for sample in contract_errors:
            print(sample)

    assert not writer.is_alive(), "credential writer thread did not finish"
    assert writer_errors == [], f"concurrent credential writer raised: {writer_errors[:5]}"
    assert write_count[0] >= 100, f"too few credential saves completed for contention: {write_count[0]}"
    assert polls >= 150, f"too few settings polls completed: {polls}"
    assert contract_errors == [], f"unexpected 200 settings payload contract violations: {contract_errors[:5]}"
    assert non200_count == 0 and non200 == [], (
        f"GET /api/settings returned {non200_count} non-200 responses during concurrent saves; "
        f"first examples (status, body): {non200[:5]}"
    )


class _AuthOsView:
    """Scope a simulated os.name to the auth module without mutating global os."""

    def __init__(self, name: str):
        self.name = name

    def __getattr__(self, name: str):
        return getattr(os, name)


class _AuthClock:
    """Virtual monotonic clock and sleep local to the auth module."""

    def __init__(self, real_time, time_scale: float = 1.0):
        self._real_time = real_time
        self._time_scale = time_scale
        self.now = 100.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds * self._time_scale

    def __getattr__(self, name: str):
        return getattr(self._real_time, name)


def _install_auth_read_fault(monkeypatch, store, os_name: str, should_deny, *, time_scale: float = 1.0):
    clock = _AuthClock(auth.time, time_scale)
    real_read_text = Path.read_text
    state = {"attempts": 0, "denied": []}

    def read_text(self, *args, **kwargs):
        if self != store.path:
            return real_read_text(self, *args, **kwargs)
        state["attempts"] += 1
        if state["attempts"] > 20:
            raise AssertionError("Store.load exceeded the test retry-attempt cap")
        if should_deny(state["attempts"]):
            state["denied"].append(self)
            raise PermissionError(13, "Permission denied", str(self))
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(auth, "os", _AuthOsView(os_name))
    monkeypatch.setattr(auth, "time", clock)
    monkeypatch.setattr(Path, "read_text", read_text)
    return clock, state


def test_auth_store_load_retries_transient_windows_permission_denials(tmp_path, monkeypatch):
    store = auth.Store(root=tmp_path / "home")
    doc = _concurrent_auth_doc("tok-transient-denied")
    store.save(doc)
    clock, state = _install_auth_read_fault(
        monkeypatch, store, "nt", lambda attempt: attempt <= 2
    )

    loaded = store.load()

    assert loaded["active"] == doc["active"]
    assert loaded["accounts"]["sub-0"] == doc["accounts"]["sub-0"]
    assert state["attempts"] == 3 and state["denied"] == [store.path, store.path]
    assert len(clock.sleeps) == 2


def test_auth_store_load_propagates_persistent_windows_permission_denial(tmp_path, monkeypatch):
    store = auth.Store(root=tmp_path / "home")
    store.save(_concurrent_auth_doc("tok-permanent-denied"))
    clock, state = _install_auth_read_fault(
        monkeypatch, store, "nt", lambda attempt: True, time_scale=100.0
    )
    start = clock.now

    with pytest.raises(PermissionError):
        store.load()

    assert 1 < state["attempts"] < 20
    assert state["denied"] == [store.path] * state["attempts"]
    assert clock.now > start and clock.sleeps


def test_auth_store_load_posix_permission_denial_not_retried(tmp_path, monkeypatch):
    store = auth.Store(root=tmp_path / "home")
    store.save(_concurrent_auth_doc("tok-posix-denied"))
    clock, state = _install_auth_read_fault(
        monkeypatch, store, "posix", lambda attempt: True
    )

    with pytest.raises(PermissionError):
        store.load()

    assert state["attempts"] == 1 and state["denied"] == [store.path]
    assert clock.sleeps == []


def test_settings_polling_survives_first_windows_auth_permission_denial(tmp_path, monkeypatch):
    from test_server import Client

    home = tmp_path / "freehand-home"
    monkeypatch.setenv("FREEHAND_HOME", str(home))
    store = auth.Store(root=home)
    store.save(_concurrent_auth_doc("tok-settings-retry"))
    assert auth.home().resolve() == home.resolve()
    assert store.path.resolve().is_relative_to(tmp_path.resolve())

    client = Client(tmp_path / "srvproj")
    _, state = _install_auth_read_fault(
        monkeypatch, store, "nt", lambda attempt: attempt == 1
    )
    try:
        status, data = client.request("/api/settings?signin_service=chatgpt")
    finally:
        client.close()

    assert status == 200
    rows = [row for row in data["credentials"] if row.get("id") == "chatgpt"]
    assert len(rows) == 1 and rows[0]["present"] is True
    assert state["denied"] == [store.path]
    assert 1 < state["attempts"] < 20


def _stage_file_for(store, hex_part: str = "0123456789abcdef" * 2) -> Path:
    store.root.mkdir(parents=True, exist_ok=True)
    staging = store.root / f".{store.path.name}.{hex_part}.tmp"
    staging.write_text("staging", encoding="utf-8")
    return staging


def _patch_missing_read(monkeypatch, store, real_read_text, max_attempts=10):
    calls = {"n": 0}

    def missing_read(self, *args, **kwargs):
        if self != store.path:
            return real_read_text(self, *args, **kwargs)
        calls["n"] += 1
        assert calls["n"] <= max_attempts, "Store.load exceeded bounded missing-file retries"
        raise FileNotFoundError(2, "No such file or directory", str(self))

    monkeypatch.setattr(Path, "read_text", missing_read)
    return calls


def test_auth_store_load_retries_windows_missing_file_while_staging_file_exists(tmp_path, monkeypatch):
    real_time, real_read_text = auth.time, Path.read_text
    monkeypatch.setattr(auth, "os", _AuthOsView("nt"))
    clock = _AuthClock(real_time)
    monkeypatch.setattr(auth, "time", clock)
    store = auth.Store(root=tmp_path / "home")
    doc = _concurrent_auth_doc("tok-missing-staging")
    store.save(doc)
    _stage_file_for(store)

    state = {"attempts": 0}

    def read_text(self, *args, **kwargs):
        if self != store.path:
            return real_read_text(self, *args, **kwargs)
        state["attempts"] += 1
        assert state["attempts"] <= 10, "Store.load did not bound staging retries"
        if state["attempts"] <= 2:
            raise FileNotFoundError(2, "No such file or directory", str(self))
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    start = clock.now
    loaded = store.load()

    assert loaded == doc
    assert state["attempts"] == 3
    assert clock.sleeps and clock.now - start <= 1.0

    # ! Windows Path.glob is case-insensitive; privatefile emits lowercase uuid4().hex names.
    # * Unambiguous non-matches (length, alphabet, prefix, suffix) must never trigger staging sleeps.
    candidates = [
        (".auth.json." + "a" * 31 + ".tmp"),
        (".auth.json." + "a" * 33 + ".tmp"),
        (".auth.json." + "g" * 32 + ".tmp"),
        (".other.json." + "a" * 32 + ".tmp"),
        (".auth.json." + "a" * 32 + ".tmp.bak"),
    ]
    for index, filename in enumerate(candidates):
        case_clock = _AuthClock(real_time)
        monkeypatch.setattr(auth, "time", case_clock)
        store_m = auth.Store(root=tmp_path / f"mismatch-{index}")
        store_m.root.mkdir(parents=True, exist_ok=True)
        (store_m.root / filename).write_text("staging", encoding="utf-8")
        calls = _patch_missing_read(monkeypatch, store_m, real_read_text)
        start_m = case_clock.now
        assert store_m.load() == {"active": None, "accounts": {}}
        assert case_clock.sleeps == [] and case_clock.now == start_m and calls["n"] <= 2


def test_auth_store_load_windows_missing_file_without_staging_retries_once_without_sleep(
    tmp_path, monkeypatch
):
    real_time, real_read_text = auth.time, Path.read_text
    monkeypatch.setattr(auth, "os", _AuthOsView("nt"))
    clock = _AuthClock(real_time)
    monkeypatch.setattr(auth, "time", clock)
    store = auth.Store(root=tmp_path / "empty-home")

    calls = _patch_missing_read(monkeypatch, store, real_read_text)
    start = clock.now
    assert store.load() == {"active": None, "accounts": {}}
    assert clock.sleeps == [] and clock.now == start and calls["n"] == 2

    # * A concurrent writer's rename can finish between the directory scan and the immediate second read.
    store2 = auth.Store(root=tmp_path / "transient-home")
    doc = _concurrent_auth_doc("tok-transient-missing")
    store2.save(doc)
    state2 = {"attempts": 0}

    def once_missing(self, *args, **kwargs):
        if self != store2.path:
            return real_read_text(self, *args, **kwargs)
        state2["attempts"] += 1
        if state2["attempts"] == 1:
            raise FileNotFoundError(2, "No such file or directory", str(self))
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", once_missing)
    start2 = clock.now
    assert store2.load() == doc
    assert state2["attempts"] == 2 and clock.sleeps == [] and clock.now == start2


def test_auth_store_load_windows_missing_with_staging_is_bounded_and_keeps_permission_error_raising(
    tmp_path, monkeypatch
):
    real_time, real_read_text = auth.time, Path.read_text
    monkeypatch.setattr(auth, "os", _AuthOsView("nt"))
    clock = _AuthClock(real_time, time_scale=100.0)
    monkeypatch.setattr(auth, "time", clock)

    store = auth.Store(root=tmp_path / "bounded-missing")
    _stage_file_for(store)
    calls = _patch_missing_read(monkeypatch, store, real_read_text, max_attempts=20)
    assert store.load() == {"active": None, "accounts": {}}
    assert 1 <= calls["n"] <= 20 and clock.sleeps

    perm_clock = _AuthClock(real_time)
    monkeypatch.setattr(auth, "time", perm_clock)
    perm_store = auth.Store(root=tmp_path / "persistent-denied")
    _stage_file_for(perm_store)

    def always_denied(self, *args, **kwargs):
        if self != perm_store.path:
            return real_read_text(self, *args, **kwargs)
        always_denied.count += 1
        assert always_denied.count <= 120
        raise PermissionError(13, "Permission denied", str(self))

    always_denied.count = 0
    monkeypatch.setattr(Path, "read_text", always_denied)
    start = perm_clock.now
    with pytest.raises(PermissionError):
        perm_store.load()
    assert perm_clock.now - start >= 1.0 and perm_clock.sleeps

    # * Missing-file retries near the 1 s deadline must still surface a concurrent access denial.
    clock3 = _AuthClock(real_time, time_scale=4.0)
    monkeypatch.setattr(auth, "time", clock3)
    start3 = clock3.now
    mixed_store = auth.Store(root=tmp_path / "mixed-denied")
    _stage_file_for(mixed_store)
    mixed = {"missing": 0, "denied": 0}

    def mixed_fault(self, *args, **kwargs):
        if self != mixed_store.path:
            return real_read_text(self, *args, **kwargs)
        if clock3.now - start3 >= 0.8:
            mixed["denied"] += 1
            raise PermissionError(13, "Permission denied", str(self))
        mixed["missing"] += 1
        assert mixed["missing"] < 50
        raise FileNotFoundError(2, "No such file or directory", str(self))

    monkeypatch.setattr(Path, "read_text", mixed_fault)
    with pytest.raises(PermissionError):
        mixed_store.load()
    assert mixed["missing"] > 0 and mixed["denied"] > 0 and clock3.now - start3 >= 1.0


def test_auth_store_instances_share_windows_path_lock_and_serialize(tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "os", _AuthOsView("nt"))
    root_a = tmp_path / "shared-home"
    variant_b = Path(str(root_a) + "/.")
    if os.name == "nt":
        variant_b = Path(str(root_a).upper() + "/.")
    store_a = auth.Store(root=root_a)
    store_b = auth.Store(root=variant_b)
    store_other = auth.Store(root=tmp_path / "independent-home")

    write_started, release_write = threading.Event(), threading.Event()
    real_write_private = auth.privatefile.write_private

    def gated_write(path, text):
        if path == store_a.path:
            write_started.set()
            assert release_write.wait(10), "writer gate timed out"
        return real_write_private(path, text)

    monkeypatch.setattr(auth.privatefile, "write_private", gated_write)

    b_reads: list = []
    b_ident: list[int] = []
    b_read_event = threading.Event()
    real_read_text = Path.read_text

    def tracking_read(self, *args, **kwargs):
        if b_ident and threading.get_ident() == b_ident[0] and self == store_b.path:
            b_reads.append(self)
            b_read_event.set()
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", tracking_read)

    doc_a = _concurrent_auth_doc("tok-shared-lock-a")
    doc_other = _concurrent_auth_doc("tok-other-root-c")
    a_errors: list = []
    b_errors: list = []
    b_results: list = []
    c_results: list = []
    c_done = threading.Event()

    def run_a():
        try:
            store_a.save(doc_a)
        except BaseException as exc:  # noqa: BLE001
            a_errors.append(exc)

    def run_b():
        b_ident.append(threading.get_ident())
        try:
            b_results.append(store_b.load())
        except BaseException as exc:  # noqa: BLE001
            b_errors.append(exc)

    def run_c():
        try:
            store_other.save(doc_other)
            c_results.append(store_other.load())
        finally:
            c_done.set()

    thread_a = threading.Thread(target=run_a, daemon=True)
    thread_b = threading.Thread(target=run_b, daemon=True)
    thread_c = threading.Thread(target=run_c, daemon=True)
    thread_a.start()
    try:
        assert write_started.wait(10), "Store A did not enter write_private"
        thread_b.start()
        # * A blocked on the shared lock cannot reach read_text; an unshared reader reaches it immediately.
        assert not b_read_event.wait(0.5), "Store B read auth.json while Store A held save lock"

        thread_c.start()
        assert c_done.wait(5), "Store for a different root was blocked by Store A's lock"
        thread_c.join(5)
        assert c_results == [doc_other]

        release_write.set()
        thread_a.join(5)
        thread_b.join(5)
        assert not thread_a.is_alive() and not thread_b.is_alive()
        assert a_errors == [] and b_errors == []
        assert b_results == [doc_a] and len(b_reads) >= 1
    finally:
        release_write.set()
        thread_a.join(10)
        if thread_b.ident is not None:
            thread_b.join(10)
        if thread_c.ident is not None:
            thread_c.join(10)
    assert not thread_a.is_alive()
    assert thread_b.ident is None or not thread_b.is_alive()
