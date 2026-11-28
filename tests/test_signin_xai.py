"""Grok subscription device grants and refresh, using only local OAuth fixtures."""
import asyncio
import logging
import time

import pytest

from dream.core.signin import flow_for, oauth
from dream.core.signin.credentials import Credentials, SignedOut
from dream.core.signin.manager import SignIn
from dream.core.signin.scrub import scrub
from dream.core.signin.store import MemoryStore
from dream.core.signin.xai import CLIENT_ID, SCOPE, REFERRER, XaiFlow, GrokFlow, Endpoints
from signin_fakes import FakeSubscriptionOAuthServer
from test_signin_openai import settled


@pytest.fixture
async def server(monkeypatch):
    monkeypatch.setattr(oauth, "MIN_POLL_INTERVAL", .01)
    instance = await FakeSubscriptionOAuthServer().start()
    try:
        yield instance
    finally:
        await instance.stop()


def test_defaults_and_registration():
    endpoints = Endpoints()
    assert endpoints.device_code == "https://auth.x.ai/oauth2/device/code"
    assert endpoints.token == "https://auth.x.ai/oauth2/token"
    assert endpoints.client_id == CLIENT_ID and REFERRER == "dream"
    assert isinstance(flow_for("grok"), GrokFlow)


async def test_device_flow_waits_polls_and_scrubs(server, caplog):
    caplog.set_level(logging.INFO)
    server.pending_polls = 2
    flow = XaiFlow(server.xai_endpoints(), clock=lambda: 1000)
    memory = MemoryStore()
    manager = SignIn(memory, {"grok": flow})
    try:
        begin = await manager.start("grok")
        assert begin["mode"] == "device-code" and begin["user_code"]
        assert begin["url"] == server.verification_uri_complete
        assert "SuperGrok or X Premium" in begin["message"]
        assert server.device_requests == [{"client_id": CLIENT_ID, "scope": SCOPE, "referrer": "dream"}]
        # begin never polls; wait must allow one interval before its first request.
        assert not [r for r in server.requests if r["path"] == "/oauth2/token"]
        status = await settled(manager, begin["login_id"])
        assert status["state"] == "connected"
        credential = memory.read("grok")
        assert credential.expires_at == 1000 + server.expires_in - 300
        assert credential.account is None
        assert len([r for r in server.requests if r["path"] == "/oauth2/token"]) == 3
        visible = caplog.text + repr(credential) + str(status)
        assert all(secret not in visible for secret in server.secrets)
        assert "fixture-account@example.invalid" not in visible
        assert credential.access not in scrub(credential.access)
    finally:
        await manager.close()


@pytest.mark.parametrize("address", ["http://example.invalid/device", "javascript:alert(1)", "https://user:secret@example.invalid/x", "not a URL"])
async def test_untrusted_verification_uri_rejected(server, address):
    server.verification_uri = address
    flow = XaiFlow(server.xai_endpoints())
    with pytest.raises(oauth.SignInFailed, match="Untrusted sign-in address from xAI"):
        await flow.begin()
    assert not flow._logins


async def test_slow_down_uses_server_interval_and_first_delay(server):
    server.interval = 2
    server.poll_errors = [{"error": "slow_down", "interval": 7}]
    clock = [0.0]
    delays = []
    async def sleep(delay):
        delays.append(delay)
        clock[0] += delay
        await asyncio.sleep(0)
    flow = XaiFlow(server.xai_endpoints(), monotonic=lambda: clock[0], sleep=sleep)
    begin = await flow.begin()
    assert (await flow.wait(begin.login_id)).provider == "grok"
    assert delays == [2, 7]


@pytest.mark.parametrize("error,message", [("access_denied", "xAI refused the sign-in."),
    ("authorization_denied", "xAI refused the sign-in."), ("expired_token", "The code expired. Start again.")])
async def test_refusal_is_plain_and_attempt_is_removed(server, error, message):
    server.poll_errors = [error]
    flow = XaiFlow(server.xai_endpoints())
    begin = await flow.begin()
    with pytest.raises(oauth.SignInFailed) as caught:
        await flow.wait(begin.login_id)
    assert str(caught.value) == message and not flow._logins


async def test_cancel_and_expiry(server):
    server.pending_polls = 10000
    flow = XaiFlow(server.xai_endpoints())
    manager = SignIn(MemoryStore(), {"grok": flow})
    begin = await manager.start("grok")
    await manager.cancel(begin["login_id"])
    assert not flow._logins and manager.status(begin["login_id"])["message"] == oauth.CANCELLED
    server.expires_in = .03
    begin = await manager.start("grok")
    assert (await settled(manager, begin["login_id"]))["message"] == oauth.TIMED_OUT
    await manager.close()
    assert not flow._logins


async def test_refresh_keeps_omitted_token_and_retirement_fence(server, tmp_path):
    flow = XaiFlow(server.xai_endpoints(), clock=lambda: 1000)
    old = server.issue_subscription("grok", expires_at=999)
    server.omit_refresh = True
    fresh = await flow.refresh(old)
    assert fresh.refresh == old.refresh and fresh.access != old.access
    memory = MemoryStore()
    memory.write(fresh)
    credentials = Credentials("grok", memory, flow, clock=lambda: 100000, lock_dir=tmp_path)
    server.refresh_mode = "500-invalid_grant"
    with pytest.raises(oauth.Transient):
        await credentials.current()
    assert memory.read("grok") == fresh
    server.refresh_mode = "invalid_grant"
    with pytest.raises(SignedOut):
        await credentials.current()
    assert memory.read("grok") is None
    memory.write(fresh)
    replacement = server.issue_subscription("grok", expires_at=200000)
    server.before_refresh = lambda: memory.write(replacement)
    assert await credentials.current() == replacement


async def test_paste_not_accepted_and_bad_methods_do_not_start(server):
    flow = XaiFlow(server.xai_endpoints())
    with pytest.raises(ValueError, match="Unknown sign-in method"):
        await flow.begin(method="other")
    assert server.requests == []
    begin = await flow.begin()
    with pytest.raises(ValueError, match="not waiting for a pasted code"):
        await flow.submit(begin.login_id, "any text")
    await flow.cancel(begin.login_id)


async def test_cancel_during_token_request_never_saves_credential(server):
    server.token_gate = asyncio.Event()
    flow = XaiFlow(server.xai_endpoints())
    memory = MemoryStore()
    manager = SignIn(memory, {"grok": flow})
    try:
        begin = await manager.start("grok")
        await asyncio.wait_for(server.token_entered.wait(), 2)
        await manager.cancel(begin["login_id"])
        assert manager.status(begin["login_id"])["message"] == oauth.CANCELLED
        assert memory.read("grok") is None and not flow._logins
    finally:
        server.token_gate.set()
        await manager.close()


@pytest.mark.parametrize("field,value", [("expires_in", 0), ("expires_in", True), ("expires_in", float("nan")),
                                         ("access_token", ""), ("refresh_token", None)])
def test_malformed_token_values_rejected(field, value):
    with pytest.raises(oauth.SignInFailed, match="incomplete"):
        XaiFlow()._credential({"access_token": "test-access", "refresh_token": "test-refresh", "expires_in": 3600, field: value})
