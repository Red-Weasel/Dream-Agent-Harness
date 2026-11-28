"""Claude subscription OAuth against local endpoints; no real accounts or models."""
import asyncio
import logging
import socket
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from dream.core.signin import flow_for, oauth
from dream.core.signin.claude import ClaudeFlow, Endpoints, CLIENT_ID, SCOPE
from dream.core.signin.credentials import Credentials, SignedOut
from dream.core.signin.manager import SignIn
from dream.core.signin.scrub import scrub
from dream.core.signin.store import MemoryStore
from signin_fakes import FakeSubscriptionOAuthServer, challenge_of, follow_browser, free_port, port_is_free
from test_signin_openai import settled


@pytest.fixture
async def server():
    instance = await FakeSubscriptionOAuthServer().start()
    try:
        yield instance
    finally:
        await instance.stop()


def test_defaults_and_registration():
    endpoints = Endpoints()
    assert endpoints.authorize == "https://claude.ai/oauth/authorize"
    assert endpoints.token == "https://platform.claude.com/v1/oauth/token"
    assert endpoints.client_id == CLIENT_ID and endpoints.port == 53692
    assert endpoints.redirect_uri() == "http://localhost:53692/callback"
    assert isinstance(flow_for("anthropic"), ClaudeFlow)


async def test_browser_flow_pkce_json_and_private_credential(server, caplog):
    caplog.set_level(logging.INFO)
    flow = ClaudeFlow(server.claude_endpoints(free_port()), clock=lambda: 1000)
    store = MemoryStore()
    manager = SignIn(store, {"anthropic": flow})
    try:
        begin = await manager.start("anthropic")
        params = parse_qs(urlsplit(begin["url"]).query)
        assert params["code"] == ["true"] and params["client_id"] == [CLIENT_ID]
        assert params["scope"] == [SCOPE] and params["code_challenge_method"] == ["S256"]
        assert len(params["state"][0]) == 43 and len(params["code_challenge"][0]) == 43
        assert challenge_of(params["state"][0]) == params["code_challenge"][0]
        assert "automatically" in begin["message"] and "paste" not in begin["message"]
        assert (await follow_browser(begin["url"])).status_code == 200
        status = await settled(manager, begin["login_id"])
        assert status["state"] == "connected"
        credential = store.read("anthropic")
        assert credential.expires_at == 1000 + server.expires_in - 300
        assert credential.account is None and credential.project is None
        request = next(r for r in server.requests if r["path"] == "/claude/token")
        assert request["keys"] == ["client_id", "code", "code_verifier", "grant_type", "redirect_uri", "state"]
        assert request["headers"]["content-type"] == "application/json"
        assert port_is_free(flow.endpoints.port)
        visible = caplog.text + str(status) + repr(credential)
        assert all(secret not in visible for secret in server.secrets)
        assert "fixture-account@example.invalid" not in visible
        assert credential.access not in scrub("value=" + credential.access)
    finally:
        await manager.close()


async def final_location(url):
    # Simulated browser logging is independent of the application's logging.
    logger = logging.getLogger("httpx")
    old = logger.level
    logger.setLevel(logging.CRITICAL)
    try:
        async with httpx.AsyncClient() as client:
            response = await client.get(url, follow_redirects=False)
        return response.headers["location"]
    finally:
        logger.setLevel(old)


@pytest.mark.parametrize("compact", ["url", "code-state", "query", "bare"])
async def test_pasted_code_forms_and_wrong_state(server, compact):
    flow = ClaudeFlow(server.claude_endpoints(free_port()))
    begin = await flow.begin(method="paste")
    assert "paste" in begin.message
    location = await final_location(begin.url)
    query = parse_qs(urlsplit(location).query)
    code, state = query["code"][0], query["state"][0]
    with pytest.raises(ValueError, match="another sign-in"):
        await flow.submit(begin.login_id, code + "#wrong")
    with pytest.raises(ValueError, match="could not be read"):
        await flow.submit(begin.login_id, location + "&state=duplicate")
    text = {"url": location, "code-state": code + "#" + state, "query": urlsplit(location).query, "bare": code}[compact]
    await flow.submit(begin.login_id, text)
    result = await flow.wait(begin.login_id)
    assert result.provider == "anthropic" and not flow._logins


@pytest.mark.parametrize("method", [None, "browser"])
async def test_port_busy_refuses_automatic_login_without_leaking_attempt(server, method):
    port = free_port()
    with socket.socket() as held:
        held.bind(("127.0.0.1", port))
        held.listen()
        flow = ClaudeFlow(server.claude_endpoints(port))
        with pytest.raises(oauth.SignInFailed, match="Finish or cancel the other sign-in"):
            await flow.begin(method=method)
        assert not flow._logins
        assert not server.exchanges
    assert port_is_free(port)


async def test_explicit_paste_still_works_with_busy_port(server):
    port = free_port()
    with socket.socket() as held:
        held.bind(("127.0.0.1", port))
        held.listen()
        flow = ClaudeFlow(server.claude_endpoints(port))
        begin = await flow.begin(method="paste")
        assert begin.mode == "auth-url" and "paste" in begin.message
        await flow.submit(begin.login_id, await final_location(begin.url))
        assert (await flow.wait(begin.login_id)).provider == "anthropic"


async def test_cancel_timeout_and_replacement_close_listener(server, monkeypatch):
    from dream.core.signin import claude
    port = free_port()
    flow = ClaudeFlow(server.claude_endpoints(port))
    manager = SignIn(MemoryStore(), {"anthropic": flow})
    first = await manager.start("anthropic")
    second = await manager.start("anthropic")
    assert manager.status(first["login_id"])["message"] == "Sign-in replaced."
    await manager.cancel(second["login_id"])
    assert port_is_free(port) and not flow._logins
    monkeypatch.setattr(claude, "LOGIN_EXPIRES_IN", .03)
    third = await manager.start("anthropic")
    assert (await settled(manager, third["login_id"]))["message"] == oauth.TIMED_OUT
    await manager.close()
    assert port_is_free(port) and not flow._logins


async def test_refresh_rotation_retirement_and_transient_fence(server, tmp_path):
    flow = ClaudeFlow(server.claude_endpoints(free_port()), clock=lambda: 1000)
    old = server.issue_subscription("anthropic", expires_at=999)
    fresh = await flow.refresh(old)
    assert fresh.access != old.access and fresh.refresh != old.refresh
    memory = MemoryStore()
    memory.write(fresh)
    credentials = Credentials("anthropic", memory, flow, clock=lambda: 100000, lock_dir=tmp_path)
    server.refresh_mode = "503"
    with pytest.raises(oauth.Transient):
        await credentials.current()
    assert memory.read("anthropic") == fresh
    server.refresh_mode = "invalid_grant"
    with pytest.raises(SignedOut):
        await credentials.current()
    assert memory.read("anthropic") is None
    replacement = server.issue_subscription("anthropic", expires_at=200000)
    memory.write(fresh)
    server.before_refresh = lambda: memory.write(replacement)
    assert await credentials.current() == replacement
    assert memory.read("anthropic") == replacement


@pytest.mark.parametrize("field,value", [("expires_in", 0), ("expires_in", True), ("expires_in", float("inf")),
                                         ("access_token", ""), ("refresh_token", None)])
async def test_malformed_token_answer_not_accepted(server, field, value):
    flow = ClaudeFlow(server.claude_endpoints(free_port()))
    with pytest.raises(oauth.SignInFailed, match="incomplete"):
        flow._credential({"access_token": "test-access", "refresh_token": "test-refresh", "expires_in": 3600, field: value})


async def test_callback_rejects_wrong_state_and_duplicate_fields(server):
    port = free_port()
    flow = ClaudeFlow(server.claude_endpoints(port))
    manager = SignIn(MemoryStore(), {"anthropic": flow})
    try:
        begin = await manager.start("anthropic")
        location = await final_location(begin["url"])
        params = parse_qs(urlsplit(location).query)
        wrong = location.replace(params["state"][0], "wrong")
        async with httpx.AsyncClient() as client:
            assert (await client.get(wrong)).status_code == 400
            assert (await client.get(location + "&state=duplicate")).status_code == 400
            assert (await client.get(location + "&code=duplicate")).status_code == 400
        assert manager.status(begin["login_id"])["state"] == "pending"
        await manager.submit(begin["login_id"], location)
        assert (await settled(manager, begin["login_id"]))["state"] == "connected"
    finally:
        await manager.close()


async def test_cancel_during_token_exchange_never_saves_credential(server):
    server.token_gate = asyncio.Event()
    flow = ClaudeFlow(server.claude_endpoints(free_port()))
    memory = MemoryStore()
    manager = SignIn(memory, {"anthropic": flow})
    try:
        begin = await manager.start("anthropic")
        await manager.submit(begin["login_id"], await final_location(begin["url"]))
        await asyncio.wait_for(server.token_entered.wait(), 2)
        await manager.cancel(begin["login_id"])
        assert manager.status(begin["login_id"])["message"] == oauth.CANCELLED
        assert memory.read("anthropic") is None and not flow._logins
        assert port_is_free(flow.endpoints.port)
    finally:
        server.token_gate.set()
        await manager.close()
