"""Sign in with ChatGPT against a fake OpenAI auth server; the browser is simulated by following the redirect."""
from __future__ import annotations

import base64
import hashlib
import json
import os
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
    assert agent_mod.plan_signs({**resp, "auth": "chatgpt", "api_base": "http://127.0.0.1:1/v1"})   # asked for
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
