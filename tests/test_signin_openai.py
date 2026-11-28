"""The ChatGPT sign-in (P1, plan §1.2): the browser flow with its listener and paste fallback, the device flow, the
automatic switch to a code when the port is busy, the account id from the JWT, and refresh. The fake OAuth server
plays auth.openai.com on a loopback port; nothing real is reached."""
from __future__ import annotations

import asyncio
import socket
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from dream.core.signin import oauth, store
from dream.core.signin.manager import SignIn
from dream.core.signin.openai import ChatGPTFlow, Endpoints, account_id
from signin_fakes import FakeOAuthServer, fake_jwt, follow_browser, free_port, port_is_free


@pytest.fixture
async def oauth_server():
    server = await FakeOAuthServer().start()
    try:
        yield server
    finally:
        await server.stop()


async def settled(manager: SignIn, login_id: str, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        status = manager.status(login_id)
        if status["state"] != "pending" or time.monotonic() > deadline:
            return status
        await asyncio.sleep(0.01)


def test_real_endpoints_are_openai_and_dream_says_who_it_is():
    endpoints = Endpoints()
    assert endpoints.authorize == "https://auth.openai.com/oauth/authorize"
    assert endpoints.token == "https://auth.openai.com/oauth/token"
    assert endpoints.device_usercode == "https://auth.openai.com/api/accounts/deviceauth/usercode"
    assert endpoints.device_token == "https://auth.openai.com/api/accounts/deviceauth/token"
    assert endpoints.device_verify == "https://auth.openai.com/codex/device"
    assert endpoints.device_redirect == "https://auth.openai.com/deviceauth/callback"
    assert endpoints.port == 1455 and endpoints.redirect_uri() == "http://localhost:1455/auth/callback"
    from dream.core.signin import openai
    assert openai.ORIGINATOR == "dream" and oauth.USER_AGENT.startswith("dream/")
    flow = ChatGPTFlow()
    assert flow.provider == "codex" and flow.label == "ChatGPT"


def test_account_id_from_the_jwt():
    assert account_id(fake_jwt("acct_42")) == "acct_42"
    assert account_id(fake_jwt(None)) is None
    assert account_id("not.a.jwt") is None and account_id("") is None and account_id("a.b") is None


async def test_chatgpt_browser_flow_end_to_end(oauth_server):
    server = oauth_server
    port = free_port()
    now = [time.time()]
    flow = ChatGPTFlow(server.endpoints(port), clock=lambda: now[0])
    memory = store.MemoryStore()
    manager = SignIn(memory, {"codex": flow})

    begin = await manager.start("codex")
    assert begin["mode"] == "auth-url" and begin["state"] == "pending" and begin["user_code"] is None
    assert begin["message"] == ("Finish signing in to ChatGPT in your browser. If the final page does not load, paste "
                                "its address here.")
    parts = urlsplit(begin["url"])
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == server.endpoints(port).authorize
    params = {key: values[0] for key, values in parse_qs(parts.query).items()}
    assert params["response_type"] == "code" and params["client_id"] == "app_EMoamEEZ73f0CkXaXp7hrann"
    assert params["redirect_uri"] == f"http://localhost:{port}/auth/callback"
    assert params["scope"] == "openid profile email offline_access"
    assert params["code_challenge_method"] == "S256" and len(params["code_challenge"]) == 43
    assert len(params["state"]) == 32
    assert params["id_token_add_organizations"] == "true" and params["codex_cli_simplified_flow"] == "true"
    assert params["originator"] == "dream"
    assert not port_is_free(port)                                       # the listener holds the port meanwhile

    landing = await follow_browser(begin["url"])
    assert landing.status_code == 200 and "You can close this tab and return to Dream." in landing.text
    assert await settled(manager, begin["login_id"]) == {"state": "connected", "message": "Connected to ChatGPT.",
                                                         "provider": "codex"}
    cred = memory.read("codex")
    assert cred.provider == "codex" and cred.account == server.account and cred.project is None
    assert cred.refresh in server.valid_refresh and cred.expires_at == pytest.approx(now[0] + server.expires_in)
    assert manager.state("codex") == {"signed": True, "account": server.account, "expires_at": cred.expires_at,
                                      "login": None}
    exchange = [r for r in server.requests if r["path"] == "/oauth/token"][-1]
    assert exchange["keys"] == ["client_id", "code", "code_verifier", "grant_type", "redirect_uri"]
    assert exchange["headers"]["content-type"] == "application/x-www-form-urlencoded"
    assert exchange["headers"]["user-agent"] == oauth.USER_AGENT
    assert server.exchanges[-1]["redirect_uri"] == f"http://localhost:{port}/auth/callback"
    assert port_is_free(port)                                           # the listener is closed
    await manager.close()


async def test_chatgpt_paste_completes_the_browser_flow(oauth_server):
    server = oauth_server
    port = free_port()
    flow = ChatGPTFlow(server.endpoints(port))
    memory = store.MemoryStore()
    manager = SignIn(memory, {"codex": flow})
    begin = await manager.start("codex")
    state = parse_qs(urlsplit(begin["url"]).query)["state"][0]
    async with httpx.AsyncClient() as client:
        page = await client.get(begin["url"], follow_redirects=False)
    location = page.headers["location"]                                  # the final page's address, pasted instead
    with pytest.raises(ValueError, match="^The pasted address belongs to another sign-in. Start again.$"):
        await manager.submit(begin["login_id"], location.replace(state, "another-state"))
    with pytest.raises(ValueError, match="Paste the final page's address"):
        await manager.submit(begin["login_id"], "   ")
    assert manager.status(begin["login_id"])["state"] == "pending"      # a bad paste does not end the login
    await manager.submit(begin["login_id"], location)
    assert (await settled(manager, begin["login_id"]))["state"] == "connected"
    assert memory.read("codex").account == server.account
    with pytest.raises(ValueError, match="Sign-in session not found"):
        await manager.submit(begin["login_id"], location)
    await manager.close()


async def test_chatgpt_device_flow(oauth_server, monkeypatch):
    monkeypatch.setattr(oauth, "MIN_POLL_INTERVAL", 0.01)
    server = oauth_server
    server.pending_polls = 3
    endpoints = server.endpoints(free_port())
    flow = ChatGPTFlow(endpoints)
    memory = store.MemoryStore()
    manager = SignIn(memory, {"codex": flow})

    begin = await manager.start("codex", method="device")
    device = next(iter(server.devices.values()))
    assert begin["mode"] == "device-code" and begin["user_code"] == device["user_code"]
    assert begin["url"] == endpoints.device_verify and begin["expires_in"] == 900
    assert begin["message"].startswith(f"Enter this code at 127.0.0.1:{server.port}/codex/device: {device['user_code']} "
                                       "(it expires in 15 minutes).")
    assert "ChatGPT Settings > Security" in begin["message"]
    assert "workspace permissions" in begin["message"]
    assert "cancel this attempt and retry" in begin["message"]
    assert [r["keys"] for r in server.requests if r["path"].endswith("/usercode")] == [["client_id"]]
    assert (await settled(manager, begin["login_id"]))["state"] == "connected"
    polls = [r for r in server.requests if r["path"].endswith("/deviceauth/token")]
    assert len(polls) == 4 and all(r["keys"] == ["device_auth_id", "user_code"] for r in polls)
    assert server.exchanges[-1]["redirect_uri"] == endpoints.device_redirect
    exchange = [r for r in server.requests if r["path"] == "/oauth/token"][-1]
    assert exchange["keys"] == ["client_id", "code", "code_verifier", "grant_type", "redirect_uri"]
    assert memory.read("codex").account == server.account
    await manager.close()


async def test_chatgpt_port_busy_falls_back_to_device(oauth_server, monkeypatch):
    monkeypatch.setattr(oauth, "MIN_POLL_INTERVAL", 0.01)
    server = oauth_server
    port = free_port()
    flow = ChatGPTFlow(server.endpoints(port))
    manager = SignIn(store.MemoryStore(), {"codex": flow})
    with socket.socket() as held:
        held.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        held.bind(("127.0.0.1", port))
        held.listen()
        begin = await manager.start("codex")
        assert begin["mode"] == "device-code" and begin["user_code"]
        assert begin["message"].startswith(f"Port {port} is in use (another sign-in is open), so this sign-in uses "
                                           "a code instead. Enter this code at ")
        assert begin["user_code"] in begin["message"]
        assert (await settled(manager, begin["login_id"]))["state"] == "connected"
    await manager.close()


async def test_device_issuance_unavailable_is_actionable_without_response_body(monkeypatch):
    def unavailable(request):
        assert request.url.path.endswith("/deviceauth/usercode")
        return httpx.Response(404, json={"error": "private-fixture-response"})

    monkeypatch.setattr(oauth, "TRANSPORT", httpx.MockTransport(unavailable))
    flow = ChatGPTFlow()
    manager = SignIn(store.MemoryStore(), {"codex": flow})
    try:
        with pytest.raises(oauth.SignInFailed, match="device code sign-in is unavailable") as failure:
            await manager.start("codex", method="device")
        assert "browser sign-in" in str(failure.value)
        assert "ChatGPT Settings > Security" in str(failure.value)
        assert "private-fixture-response" not in str(failure.value)
        assert not flow._logins and not manager._active
    finally:
        await manager.close()


@pytest.mark.parametrize("terminal_status", [None, 400])
async def test_device_polling_preserves_pending_and_never_reports_false_connection(monkeypatch, terminal_status):
    monkeypatch.setattr(oauth, "MIN_POLL_INTERVAL", 0.001)
    polls = []
    exchanges = []

    def respond(request):
        if request.url.path.endswith("/deviceauth/usercode"):
            return httpx.Response(200, json={"device_auth_id": "fixture-device", "user_code": "fixture-code",
                                            "interval": 0.001})
        if request.url.path.endswith("/deviceauth/token"):
            polls.append(request.url.path)
            if len(polls) <= 2:
                # Even an unrecognized body must not reinterpret documented pending statuses.
                return httpx.Response([403, 404][len(polls) - 1], json={"error": "private-fixture-response"})
            if terminal_status:
                return httpx.Response(terminal_status, json={"error": {"code": "private-fixture-response"}})
            return httpx.Response(200, json={"authorization_code": "fixture-authorization",
                                            "code_verifier": "fixture-verifier"})
        assert request.url.path == "/oauth/token"
        exchanges.append(request.url.path)
        return httpx.Response(200, json={"access_token": fake_jwt("fixture-account"),
                                        "refresh_token": "fixture-refresh", "expires_in": 3600})

    monkeypatch.setattr(oauth, "TRANSPORT", httpx.MockTransport(respond))
    memory = store.MemoryStore()
    flow = ChatGPTFlow()
    manager = SignIn(memory, {"codex": flow})
    try:
        begin = await manager.start("codex", method="device")
        result = await settled(manager, begin["login_id"])
        assert len(polls) == 3 and not flow._logins
        if terminal_status:
            assert result["state"] == "error"
            assert "answered 400" in result["message"]
            assert "private-fixture-response" not in result["message"]
            assert not exchanges and memory.read("codex") is None
        else:
            assert result["state"] == "connected"
            assert len(exchanges) == 1 and memory.read("codex").account == "fixture-account"
    finally:
        await manager.close()


async def test_chatgpt_refused_and_missing_account(oauth_server):
    server = oauth_server
    port = free_port()
    flow = ChatGPTFlow(server.endpoints(port))
    manager = SignIn(store.MemoryStore(), {"codex": flow})
    begin = await manager.start("codex")
    redirect = parse_qs(urlsplit(begin["url"]).query)
    async with httpx.AsyncClient() as client:
        refused = await client.get(f"http://127.0.0.1:{port}/auth/callback?error=access_denied&state={redirect['state'][0]}",
                                   headers={"Host": f"localhost:{port}"})
    assert refused.status_code == 400
    assert await settled(manager, begin["login_id"]) == {
        "state": "error", "message": "The sign-in was refused (access_denied). Try again.", "provider": "codex"}

    server.account = None                                                # a JWT without chatgpt_account_id
    begin = await manager.start("codex")
    await follow_browser(begin["url"])
    assert await settled(manager, begin["login_id"]) == {
        "state": "error", "message": "The ChatGPT sign-in returned no account id. Try again.", "provider": "codex"}
    assert manager.state("codex")["signed"] is False
    await manager.close()


async def test_chatgpt_refresh_rotates_and_keeps_the_account(oauth_server):
    server = oauth_server
    flow = ChatGPTFlow(server.endpoints(free_port()))
    cred = server.issue(expires_at=time.time() + 100)
    fresh = await flow.refresh(cred)
    assert fresh.account == cred.account and fresh.access != cred.access and fresh.refresh != cred.refresh
    assert fresh.refresh in server.valid_refresh and cred.refresh in server.used_refresh
    request = [r for r in server.requests if r["path"] == "/oauth/token"][-1]
    assert request["keys"] == ["client_id", "grant_type", "refresh_token"]
    assert request["headers"]["content-type"] == "application/x-www-form-urlencoded"

    with pytest.raises(oauth.Retired) as info:                           # the rotated-out token, used again
        await flow.refresh(cred)
    assert info.value.reason == "refresh_token_reused" and cred.refresh not in str(info.value)
    server.refresh_mode = "other-account"
    with pytest.raises(oauth.Retired) as info:
        await flow.refresh(fresh)
    assert info.value.reason == "account-changed"
    assert str(info.value) == "The ChatGPT account changed during sign-in refresh. Sign in again."
    server.refresh_mode = "503"
    with pytest.raises(oauth.Transient):
        await flow.refresh(fresh)


async def test_second_start_closes_the_first_listener(oauth_server):
    server = oauth_server
    port = free_port()
    manager = SignIn(store.MemoryStore(), {"codex": ChatGPTFlow(server.endpoints(port))})
    first = await manager.start("codex")
    second = await manager.start("codex")
    assert second["mode"] == "auth-url"                                  # the port was free again: no code fallback
    assert manager.status(first["login_id"])["message"] == "Sign-in replaced."
    assert not port_is_free(port)                                        # the second login's listener
    await manager.close()
    assert port_is_free(port)
