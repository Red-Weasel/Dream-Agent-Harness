"""Gemini owner actions across the real API, manager, store and model transport.

Provider HTTP is fictional and in memory. No account, browser, system keyring or
model service is accessed. Provider response contracts are covered separately in
test_signin_antigravity; these cases assert the owner-visible lifecycle.
"""
import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from dream.bots.engines import Engines, sign_in_state
from dream.bots.server import BotsServer
from dream.core.backends.transports import base
from dream.core.backends.transports.antigravity import AntigravityTransport
from dream.core.signin import antigravity, oauth, store as signin_store
from dream.core.signin.antigravity import AntigravityFlow, Endpoints
from dream.core.signin.credentials import Credentials
from dream.core.signin.manager import SignIn
from dream.core.signin.store import MemoryStore


class RecordingStore(MemoryStore):
    def __init__(self):
        super().__init__()
        self.writes = []

    def write(self, credential):
        self.writes.append(credential)
        super().write(credential)


@pytest.fixture
async def gemini(monkeypatch):
    store = RecordingStore()
    monkeypatch.setattr(signin_store, "default_store", lambda: store)
    monkeypatch.setattr(antigravity, "POLL_INTERVAL", 0.001)
    monkeypatch.setattr(antigravity, "ONBOARD_TIMEOUT", 0.1)
    state = SimpleNamespace(
        loaded={"allowedTiers": [{"id": "consumer", "isDefault": True}]},
        operation={"done": True, "response": {}},
        polling=False, entered=asyncio.Event(), released=asyncio.Event(), calls=[], exchanges=0,
    )

    async def provider(request):
        assert request.url.host == "gemini.fixture.invalid"
        state.calls.append(request)
        if request.url.path == "/token":
            state.exchanges += 1
            return httpx.Response(200, json={"access_token": f"fixture-access-{state.exchanges}",
                "refresh_token": f"fixture-refresh-{state.exchanges}", "expires_in": 3600})
        assert request.headers["authorization"].startswith("Bearer fixture-access-")
        if request.url.path == "/v1internal:loadCodeAssist":
            loaded = state.loaded
            if isinstance(loaded, list):
                loaded = loaded.pop(0) if len(loaded) > 1 else loaded[0]
            return httpx.Response(200, json=loaded)
        if request.url.path == "/v1internal:onboardUser":
            return httpx.Response(200, json={"name": "operations/fixture", "done": False}
                                  if state.polling else state.operation)
        if request.url.path == "/v1internal/operations/fixture":
            state.entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                state.released.set()
        raise AssertionError("Unexpected provider request")

    monkeypatch.setattr(oauth, "TRANSPORT", httpx.MockTransport(provider))
    flow = AntigravityFlow(Endpoints(authorize="https://gemini.fixture.invalid/auth",
        token="https://gemini.fixture.invalid/token", base_url="https://gemini.fixture.invalid"))
    manager = SignIn(store, {"gemini": flow})
    engines = Engines(sign_in=sign_in_state, serving=lambda: False,
                      loaded=lambda: False, served=lambda: None)
    await engines.refresh(max_age=0)
    server = BotsServer(state_provider=lambda: {"engines": engines.engines()}, on_act=lambda _: {})
    server.signin = manager

    async def refresh():
        await engines.refresh(max_age=0)

    server.refresh_auth = refresh
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),
            base_url="http://127.0.0.1:12345", headers={"X-Dream-Token": server.token}) as client:
        async def act(kind, **payload):
            return await client.post("/api/act", json={"type": kind, "p": payload})

        async def start():
            response = await act("signin-start", engine="gemini")
            assert response.status_code == 200
            return response.json()["login_id"]

        async def status(login):
            async with asyncio.timeout(2):
                while True:
                    result = (await act("signin-status", id=login)).json()
                    if result["state"] != "pending":
                        return result
                    await asyncio.sleep(0.001)

        yield SimpleNamespace(store=store, flow=flow, manager=manager, engines=engines,
            state=state, act=act, start=start, status=status, client=client)
    await server.stop()
    assert not flow._logins
    assert not manager._active and not manager._pending_starts
    assert all(login.task.done() for login in manager._logins.values())


@pytest.mark.parametrize("project", [{"id": 42}, ["project"], "wrong-shape"])
async def test_unusable_onboarding_project_never_connects_or_persists(gemini, project, caplog):
    gemini.state.operation["response"]["cloudaicompanionProject"] = project
    login = await gemini.start()
    assert (await gemini.act("signin-submit", id=login, text="fixture-code")).status_code == 200
    result = await gemini.status(login)
    assert result["state"] == "error"
    assert gemini.store.writes == [] and gemini.store.read("gemini") is None
    assert not gemini.engines.ready("gemini")[0]
    assert gemini.state.exchanges == 1 and not gemini.flow._logins
    for secret in ("fixture-code", "fixture-access-1", "fixture-refresh-1"):
        assert secret not in json.dumps(result) and secret not in caplog.text


@pytest.mark.parametrize("project", ["assigned-project", None])
async def test_explicit_retry_connects_once_and_uses_subscription_in_model_request(gemini, monkeypatch, tmp_path, project):
    gemini.state.operation = {"done": True, "error": {"code": 7, "message": "PRIVATE-FIXTURE-DENIAL"}}
    failed = await gemini.start()
    await gemini.act("signin-submit", id=failed, text="fixture-failed-code")
    assert (await gemini.status(failed))["state"] == "error"
    assert gemini.store.writes == [] and gemini.state.exchanges == 1
    # Existing-project shape from the native LoadCodeAssistResponse contract.
    gemini.state.loaded = {"currentTier": {"id": "consumer"}}
    if project is not None:
        gemini.state.loaded["cloudaicompanionProject"] = project
    retry = await gemini.start()
    assert retry != failed
    assert (await gemini.act("signin-submit", id=failed, text="fixture-stale-code")).status_code == 400
    assert (await gemini.act("signin-submit", id=retry, text="fixture-retry-code")).status_code == 200
    assert (await gemini.status(retry))["state"] == "connected"
    assert (await gemini.act("signin-submit", id=retry, text="fixture-repeated-code")).status_code == 400
    assert gemini.engines.ready("gemini") == (True, "")
    assert len(gemini.store.writes) == 1 and gemini.state.exchanges == 2
    assert (await gemini.status(failed))["state"] == "error"

    requests = []
    async def model(request):
        requests.append(request)
        return httpx.Response(200, text='data: {"response":{"candidates":[{"content":{"role":"model",'
            '"parts":[{"text":"fixture reply"}]},"finishReason":"STOP"}]}}\n\n',
            headers={"content-type": "text/event-stream"})
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(model))
    credentials = Credentials("gemini", gemini.store, gemini.flow, lock_dir=tmp_path)
    transport = AntigravityTransport(credentials=credentials, session_id="fixture-bot",
                                    base_url="https://gemini.fixture.invalid")
    try:
        result = await transport.post({"model": "fixture-model", "messages": [
            {"role": "user", "content": "fixture prompt"}], "max_tokens": 8})
    finally:
        await transport.aclose()
    assert result.json()["choices"][0]["message"]["content"] == "fixture reply"
    assert len(requests) == 1
    body = json.loads(requests[0].content)
    if project is None:
        assert "project" not in body
    else:
        assert body["project"] == project
    assert requests[0].headers["authorization"] == "Bearer fixture-access-2"


@pytest.mark.parametrize("project", ["resolved-project", None])
async def test_completed_onboarding_recovers_authoritative_account_without_second_login(gemini, project):
    # Native types specify an optional string project on LoadCodeAssistResponse.
    # Native getCAICProject also accepts no project for consumer accounts. A
    # successful refresh may supply a project, but neither project nor tier is required.
    resolved = {"currentTier": {"id": "consumer"}}
    if project is not None:
        resolved["cloudaicompanionProject"] = project
    gemini.state.loaded = [gemini.state.loaded, resolved]
    login = await gemini.start()
    await gemini.act("signin-submit", id=login, text="fixture-code")
    result = await gemini.status(login)
    assert result["state"] == "connected", result
    assert gemini.engines.ready("gemini") == (True, "")
    assert gemini.store.read("gemini").project == project
    assert len(gemini.store.writes) == 1 and gemini.state.exchanges == 1
    assert sum(r.url.path.endswith(":onboardUser") for r in gemini.state.calls) == 1


@pytest.mark.parametrize("project", [None, {}, {"id": ""}])
async def test_projectless_onboarding_connects_and_persists_before_first_message(gemini, project):
    # The server leaves loadCodeAssist projectless/tierless even after enrollment.
    gemini.state.operation["response"]["cloudaicompanionProject"] = project
    login = await gemini.start()
    await gemini.act("signin-submit", id=login, text="fixture-code")
    assert (await gemini.status(login))["state"] == "connected"
    assert gemini.engines.ready("gemini") == (True, "")
    assert gemini.store.read("gemini").project is None
    assert len(gemini.store.writes) == 1 and gemini.state.exchanges == 1
    assert [request.url.path for request in gemini.state.calls] == ["/token",
        "/v1internal:loadCodeAssist", "/v1internal:onboardUser", "/v1internal:loadCodeAssist"]
    assert (await gemini.act("signin-submit", id=login, text="fixture-repeated-code")).status_code == 400


@pytest.mark.parametrize("operation", [{"done": True}, {"done": True, "response": None},
    {"done": True, "response": []}])
async def test_missing_or_invalid_onboarding_response_never_persists(gemini, operation):
    gemini.state.operation = operation
    gemini.state.loaded = [gemini.state.loaded, {"currentTier": {"id": "consumer"}}]
    login = await gemini.start()
    await gemini.act("signin-submit", id=login, text="fixture-code")
    assert (await gemini.status(login))["state"] == "error"
    assert gemini.store.writes == [] and not gemini.engines.ready("gemini")[0]
    assert len(gemini.state.calls) == 3


@pytest.mark.parametrize("interruption", ["cancel", "signout", "supersede"])
async def test_interrupting_onboarding_poll_never_saves_stale_credentials(gemini, interruption):
    gemini.state.polling = True
    login = await gemini.start()
    await gemini.act("signin-submit", id=login, text="fixture-code")
    await asyncio.wait_for(gemini.state.entered.wait(), 1)
    assert (await gemini.act("signin-submit", id=login, text="fixture-repeated-code")).status_code == 400
    if interruption == "cancel":
        await gemini.act("signin-cancel", id=login)
    elif interruption == "signout":
        await gemini.act("signout", engine="gemini")
    else:
        replacement = await gemini.start()
        assert replacement != login
        await gemini.act("signin-cancel", id=replacement)
    await asyncio.wait_for(gemini.state.released.wait(), 1)
    assert (await gemini.status(login))["state"] == "error"
    assert gemini.state.exchanges == 1 and gemini.store.writes == []
    assert not gemini.engines.ready("gemini")[0] and not gemini.flow._logins


async def test_api_token_and_pasted_state_gate_prevent_token_exchange(gemini):
    response = await gemini.client.post("/api/act", headers={"X-Dream-Token": "wrong"},
        json={"type": "signin-start", "p": {"engine": "gemini"}})
    assert response.status_code == 401 and not gemini.flow._logins
    login = await gemini.start()
    response = await gemini.act("signin-submit", id=login,
        text="https://antigravity.google/oauth-callback?code=fixture-code&state=wrong")
    assert response.status_code == 400
    assert gemini.state.calls == [] and gemini.store.writes == []
    await gemini.act("signin-cancel", id=login)
