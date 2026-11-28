"""Antigravity subscription protocol fixtures; never open an account or invoke a model."""
import asyncio
import base64
import hashlib
import json
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest

from dream.core.signin import oauth
from dream.core.signin.antigravity import AntigravityFlow, Endpoints, CLIENT_ID, SCOPE
from dream.core.signin.oauth import Retired, SignInFailed, Transient
from dream.core.signin.store import Credential


@pytest.fixture
def fake(monkeypatch):
    calls = []
    settings = {"token": {"access_token": "fixture-access", "refresh_token": "fixture-refresh", "expires_in": 3600},
                "loaded": {"cloudaicompanionProject": "fixture-project"},
                "operation": {"name": "operations/fixture", "done": True,
                              "response": {"cloudaicompanionProject": {"id": "onboard-project"}}},
                "status": 200}
    async def send(request):
        calls.append(request)
        path = request.url.path
        if path == "/token":
            return httpx.Response(settings["status"], json=settings["token"])
        assert request.headers["authorization"] == "Bearer fixture-access"
        if path.endswith(":loadCodeAssist"):
            if settings.get("load_responses"):
                return settings["load_responses"].pop(0)
            loaded = settings["loaded"]
            return httpx.Response(200, json=loaded.pop(0) if isinstance(loaded, list) else loaded)
        if path.endswith(":onboardUser"):
            return httpx.Response(settings.get("operation_status", 200), json=settings["operation"])
        if path == "/v1internal/operations/fixture":
            return httpx.Response(200, json={"done": True,
                "response": {"cloudaicompanionProject": {"id": "onboard-project"}}})
        raise AssertionError("Unexpected protocol route")
    monkeypatch.setattr(oauth, "TRANSPORT", httpx.MockTransport(send))
    return calls, settings, AntigravityFlow(Endpoints(authorize="http://127.0.0.1/auth",
        token="http://127.0.0.1/token", base_url="http://127.0.0.1"), clock=lambda: 1000)


async def finish(flow):
    begin = await flow.begin()
    params = parse_qs(urlsplit(begin.url).query)
    await flow.submit(begin.login_id, "https://antigravity.google/oauth-callback?" + urlencode({
        "code": "fixture-code", "state": params["state"][0]}))
    return await flow.wait(begin.login_id), params


async def test_oauth_pkce_subscription_project_and_no_cli(fake):
    calls, _, flow = fake
    credential, params = await finish(flow)
    assert params["client_id"] == [CLIENT_ID]
    assert params["scope"] == [SCOPE]
    assert params["access_type"] == ["offline"] and params["prompt"] == ["consent"]
    fields = parse_qs(calls[0].content.decode())
    verifier = fields["code_verifier"][0]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    assert params["code_challenge"] == [challenge] and params["code_challenge_method"] == ["S256"]
    assert fields["redirect_uri"] == ["https://antigravity.google/oauth-callback"]
    assert fields["grant_type"] == ["authorization_code"]
    assert credential.provider == "gemini" and credential.project == "fixture-project"
    assert credential.expires_at == 4600 and credential.account is None
    assert "fixture-access" not in repr(credential) and "fixture-refresh" not in repr(credential)
    assert not flow._logins and len(calls) == 2


@pytest.mark.parametrize("pasted", ["code=x&state=wrong", "code=x&state=one&state=two",
    "https://antigravity.google/oauth-callback?code=x", "code=x&error=denied", "x\x00"])
async def test_rejects_mismatched_ambiguous_or_missing_url_state(fake, pasted):
    calls, _, flow = fake
    begin = await flow.begin()
    try:
        with pytest.raises(ValueError):
            await flow.submit(begin.login_id, pasted)
        assert not calls
    finally:
        await flow.cancel(begin.login_id)


async def test_refresh_preserves_refresh_and_project_when_google_omits_refresh(fake):
    calls, settings, flow = fake
    settings["token"] = {"access_token": "new-access", "expires_in": 1800}
    cred = await flow.refresh(Credential("gemini", "old", "saved-refresh", 0, project="saved-project"))
    assert cred.refresh == "saved-refresh" and cred.project == "saved-project" and cred.expires_at == 2800
    assert parse_qs(calls[0].content.decode())["grant_type"] == ["refresh_token"]
    assert len(calls) == 1


@pytest.mark.parametrize("status,error,expected", [(400,"invalid_grant",Retired),
    (500,"invalid_grant",Transient),(429,"rate_limited",Transient)])
async def test_refresh_retirement_is_bounded_to_terminal_4xx(fake, status, error, expected):
    _, settings, flow = fake
    settings.update(status=status, token={"error": error})
    with pytest.raises(expected):
        await flow.refresh(Credential("gemini", "old", "saved-refresh", 0, project="saved-project"))


@pytest.mark.parametrize("expiry", [0,-1,True,float("inf"),"3600"])
async def test_invalid_token_expiry_never_onboards(fake, expiry):
    calls, settings, flow = fake
    settings["token"]["expires_in"] = expiry
    # JSON cannot carry Infinity; exercise token validation directly for that case.
    if expiry == float("inf"):
        with pytest.raises(SignInFailed):
            flow._credential(settings["token"])
        return
    with pytest.raises(SignInFailed):
        await finish(flow)
    assert len(calls) == 1 and not flow._logins


async def test_default_tier_onboarding_and_bounded_operation_poll(fake, monkeypatch):
    calls, settings, flow = fake
    settings["loaded"] = {"allowedTiers": [{"id": "paid-unselected"}, {"id": "consumer", "isDefault": True}]}
    settings["operation"] = {"name": "operations/fixture", "done": False}
    monkeypatch.setattr("dream.core.signin.antigravity.POLL_INTERVAL", 0)
    credential, _ = await finish(flow)
    assert credential.project == "onboard-project"
    assert json.loads(calls[2].content)["tierId"] == "consumer"
    assert calls[3].method == "GET"


async def test_completed_onboarding_without_project_reloads_authoritative_project(fake):
    calls, settings, flow = fake
    settings["loaded"] = [
        {"allowedTiers": [{"id": "consumer", "isDefault": True}]},
        {"currentTier": {"id": "consumer"}, "cloudaicompanionProject": "resolved-project"},
    ]
    settings["operation"] = {"name": "operations/fixture", "done": True, "response": {}}
    credential, _ = await finish(flow)
    assert credential.project == "resolved-project"
    assert [request.url.path for request in calls] == ["/token", "/v1internal:loadCodeAssist",
        "/v1internal:onboardUser", "/v1internal:loadCodeAssist"]
    assert not flow._logins


@pytest.mark.parametrize("existing", [True, False])
async def test_current_consumer_tier_can_be_projectless(fake, existing):
    calls, settings, flow = fake
    entitled = {"currentTier": {"id": "consumer"}}
    settings["loaded"] = entitled if existing else [
        {"allowedTiers": [{"id": "consumer", "isDefault": True}]}, entitled]
    settings["operation"] = {"done": True, "response": {}}
    credential, _ = await finish(flow)
    assert credential.project is None
    assert len(calls) == (2 if existing else 4)


@pytest.mark.parametrize("project", ["", None])
async def test_proto_scalar_zero_project_still_requires_assigned_tier(fake, project):
    calls, settings, flow = fake
    settings["loaded"] = {"currentTier": {"id": "consumer"}, "cloudaicompanionProject": project}
    credential, _ = await finish(flow)
    assert credential.project is None and len(calls) == 2


@pytest.mark.parametrize("project", [{}, {"id": ""}, {"name": "display-name-only"}])
async def test_empty_onboard_project_reconciles_without_inventing_id(fake, project):
    calls, settings, flow = fake
    settings["loaded"] = [{"allowedTiers": [{"id": "consumer", "isDefault": True}]},
                          {"currentTier": {"id": "consumer"}}]
    settings["operation"] = {"done": True, "response": {"cloudaicompanionProject": project}}
    credential, _ = await finish(flow)
    assert credential.project is None and len(calls) == 4


@pytest.mark.parametrize("project", [" ", "a/b", "12345", {"id": "project"}, False])
async def test_malformed_loaded_project_cannot_be_excused_by_current_tier(fake, project):
    calls, settings, flow = fake
    settings["loaded"] = {"currentTier": {"id": "consumer"}, "cloudaicompanionProject": project}
    with pytest.raises(SignInFailed, match="invalid subscription project"):
        await finish(flow)
    assert len(calls) == 2 and not flow._logins


@pytest.mark.parametrize("refreshed", [
    {},
    {"allowedTiers": [{"id": "consumer", "isDefault": True}]},
    {"paidTier": {"id": "consumer"}},
])
async def test_completed_onboarding_accepts_successful_projectless_status(fake, refreshed):
    calls, settings, flow = fake
    settings["loaded"] = [
        {"allowedTiers": [{"id": "consumer", "isDefault": True}]}, refreshed, refreshed, refreshed]
    settings["operation"] = {"done": True, "response": {}}
    credential, _ = await finish(flow)
    assert credential.project is None
    assert [request.url.path for request in calls] == ["/token", "/v1internal:loadCodeAssist",
        "/v1internal:onboardUser", "/v1internal:loadCodeAssist"]
    assert not flow._logins


@pytest.mark.parametrize("operation", [
    {"done": True}, {"done": True, "response": None},
    {"done": True, "response": []}, {"done": True, "response": "invalid"},
    {"done": True, "response": False},
])
async def test_completed_operation_requires_decoded_response_object(fake, operation):
    calls, settings, flow = fake
    # A later assigned tier cannot excuse an invalid completed operation.
    settings["loaded"] = [{"allowedTiers": [{"id": "consumer", "isDefault": True}]},
                          {"currentTier": {"id": "consumer"}}]
    settings["operation"] = operation
    with pytest.raises(SignInFailed, match="invalid subscription onboarding response"):
        await finish(flow)
    assert len(calls) == 3 and not flow._logins


@pytest.mark.parametrize("refreshed", [
    {"projectValidationError": {"message": "PRIVATE-SERVER-DETAIL"}},
    {"cloudaicompanionProject": {"id": "wrong-shape"}},
    {"currentTier": {"id": 42}},
])
async def test_completed_onboarding_rejects_invalid_refreshed_status(fake, refreshed):
    calls, settings, flow = fake
    settings["loaded"] = [{"allowedTiers": [{"id": "consumer", "isDefault": True}]}, refreshed]
    settings["operation"] = {"done": True, "response": {}}
    with pytest.raises(SignInFailed) as failure:
        await finish(flow)
    assert "PRIVATE-SERVER-DETAIL" not in str(failure.value)
    assert len(calls) == 4 and not flow._logins


@pytest.mark.parametrize("status,recover", [(503, True), (503, False), (403, False)])
async def test_post_onboarding_status_failure_never_replays_enrollment(fake, monkeypatch, status, recover):
    calls, settings, flow = fake
    monkeypatch.setattr("dream.core.signin.antigravity.POLL_INTERVAL", 0)
    settings["loaded"] = {}
    settings["load_responses"] = [httpx.Response(200, json={"allowedTiers": [
        {"id": "consumer", "isDefault": True}]})] + [
        httpx.Response(status, json={"error": "PRIVATE-FIXTURE-BODY"})
        for _ in range(1 if recover else 3)]
    settings["operation"] = {"done": True, "response": {}}
    if recover:
        credential, _ = await finish(flow)
        assert credential.project is None
    else:
        with pytest.raises(SignInFailed) as failure:
            await finish(flow)
        assert "PRIVATE-FIXTURE-BODY" not in str(failure.value)
    assert sum(request.url.path == "/token" for request in calls) == 1
    assert sum(request.url.path.endswith(":onboardUser") for request in calls) == 1
    assert sum(request.url.path.endswith(":loadCodeAssist") for request in calls) == (
        3 if recover else 2 if status == 403 else 4)
    assert not flow._logins


@pytest.mark.parametrize("status,recover", [(429, True), (503, True), (503, False), (403, False)])
async def test_read_only_setup_retry_is_bounded_and_does_not_expose_error_bodies(fake, monkeypatch, status, recover):
    calls, settings, flow = fake
    monkeypatch.setattr("dream.core.signin.antigravity.POLL_INTERVAL", 0)
    settings["load_responses"] = [httpx.Response(status, json={"error": "PRIVATE-FIXTURE-BODY"})
                                  for _ in range(1 if recover else 3)]
    if recover:
        credential, _ = await finish(flow)
        assert credential.project == "fixture-project" and len(calls) == 3
    else:
        with pytest.raises(SignInFailed) as failure:
            await finish(flow)
        assert "PRIVATE-FIXTURE-BODY" not in str(failure.value)
        assert len(calls) == (2 if status == 403 else 4)
    assert not flow._logins


async def test_onboarding_mutation_is_never_retried_on_transient_failure(fake, monkeypatch):
    calls, settings, flow = fake
    monkeypatch.setattr("dream.core.signin.antigravity.POLL_INTERVAL", 0)
    settings["loaded"] = {"allowedTiers": [{"id": "consumer", "isDefault": True}]}
    settings["operation_status"] = 503
    with pytest.raises(oauth.OAuthHttpError):
        await finish(flow)
    assert len(calls) == 3 and not flow._logins


async def test_only_server_listed_free_tier_can_be_selected_without_default(fake):
    calls, settings, flow = fake
    settings["loaded"] = {"allowedTiers": [{"id": "paid-unselected"}, {"id": "free-tier"}]}
    credential, _ = await finish(flow)
    assert credential.project == "onboard-project"
    assert json.loads(calls[2].content)["tierId"] == "free-tier"


@pytest.mark.parametrize("tier", [{}, {"id": " "}, {"id": 42}, {"id": "consumer\x00"}])
async def test_malformed_current_tier_never_proves_eligibility(fake, tier):
    calls, settings, flow = fake
    settings["loaded"] = {"currentTier": tier}
    with pytest.raises(SignInFailed, match="invalid subscription tier"):
        await finish(flow)
    assert len(calls) == 2 and not flow._logins


async def test_read_setup_transport_failure_recovers_without_token_reexchange(fake, monkeypatch):
    _, _, flow = fake
    calls = []
    async def send(request):
        calls.append(request.url.path)
        if request.url.path == "/token":
            return httpx.Response(200, json={"access_token": "fixture-access", "refresh_token": "fixture-refresh",
                                            "expires_in": 3600})
        if len(calls) == 2:
            raise httpx.ConnectError("PRIVATE-CONNECTION-DETAIL", request=request)
        return httpx.Response(200, json={"currentTier": {"id": "consumer"}})
    monkeypatch.setattr(oauth, "TRANSPORT", httpx.MockTransport(send))
    monkeypatch.setattr("dream.core.signin.antigravity.POLL_INTERVAL", 0)
    credential, _ = await finish(flow)
    assert credential.project is None and len(calls) == 3 and calls.count("/token") == 1


@pytest.mark.parametrize("loaded", [{"allowedTiers": [{"id": "not-default"}]},
    {"ineligibleTiers": [{"reasonMessage": "PRIVATE-SERVER-DETAIL"}]},
    {"projectValidationError": {"message": "PRIVATE-SERVER-DETAIL"}, "cloudaicompanionProject": "invalid"}])
async def test_ineligible_account_never_gets_fabricated_project(fake, loaded):
    calls, settings, flow = fake
    settings["loaded"] = loaded
    with pytest.raises(SignInFailed) as exc:
        await finish(flow)
    assert "PRIVATE-SERVER-DETAIL" not in str(exc.value) and len(calls) == 2


async def test_rejects_operation_redirect_or_traversal(fake):
    calls, settings, flow = fake
    settings["loaded"] = {"allowedTiers": [{"id": "consumer", "isDefault": True}]}
    settings["operation"] = {"name": "https://other.invalid/steal", "done": False}
    with pytest.raises(SignInFailed, match="invalid onboarding"):
        await finish(flow)
    assert len(calls) == 3


async def test_cancel_waiting_signin_is_prompt_and_cleans_up(fake):
    calls, _, flow = fake
    begin = await flow.begin()
    task = asyncio.create_task(flow.wait(begin.login_id))
    await asyncio.sleep(0)
    await flow.cancel(begin.login_id)
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not calls and not flow._logins


async def test_expired_attempt_cannot_exchange(fake):
    calls, _, flow = fake
    begin = await flow.begin()
    flow._logins[begin.login_id].deadline = 0
    with pytest.raises(ValueError, match="timed out"):
        await flow.submit(begin.login_id, "fixture-code")
    assert not calls and not flow._logins


@pytest.mark.parametrize("stage", ["token", "load", "refresh"])
async def test_cancel_during_http_never_returns_credentials(fake, monkeypatch, stage):
    _, _, flow = fake
    entered = asyncio.Event()
    released = asyncio.Event()
    load_calls = 0
    async def slow(request):
        nonlocal load_calls
        if stage in ("load", "refresh") and request.url.path == "/token":
            return httpx.Response(200, json={"access_token": "fixture-access", "refresh_token": "fixture-refresh",
                                            "expires_in": 3600})
        if stage == "refresh":
            if request.url.path.endswith(":onboardUser"):
                return httpx.Response(200, json={"done": True, "response": {}})
            load_calls += 1
            if load_calls == 1:
                return httpx.Response(200, json={"allowedTiers": [{"id": "free-tier"}]})
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            released.set()
    monkeypatch.setattr(oauth, "TRANSPORT", httpx.MockTransport(slow))
    begin = await flow.begin()
    await flow.submit(begin.login_id, "fixture-code")
    task = asyncio.create_task(flow.wait(begin.login_id))
    await entered.wait()
    await flow.cancel(begin.login_id)
    with pytest.raises(asyncio.CancelledError):
        await task
    assert released.is_set() and not flow._logins


async def test_onboarding_timeout_stops_polling_without_credentials(fake, monkeypatch):
    calls, settings, flow = fake
    settings["loaded"] = {"allowedTiers": [{"id":"consumer","isDefault":True}]}
    settings["operation"] = {"name":"operations/fixture","done":False}
    monkeypatch.setattr("dream.core.signin.antigravity.ONBOARD_TIMEOUT", .01)
    with pytest.raises(SignInFailed, match="timed out"):
        await finish(flow)
    assert len(calls) == 3 and not flow._logins


async def test_manager_persists_only_onboarded_credentials(fake):
    from dream.core.signin.manager import SignIn
    from dream.core.signin.store import MemoryStore
    _, _, flow = fake
    store = MemoryStore()
    manager = SignIn(store, {"gemini":flow})
    try:
        begin = await manager.start("gemini")
        assert store.read("gemini") is None
        await manager.submit(begin["login_id"], "fixture-code")
        for _ in range(20):
            if store.read("gemini"):
                break
            await asyncio.sleep(0)
        assert store.read("gemini").project == "fixture-project"
    finally:
        await manager.close()
