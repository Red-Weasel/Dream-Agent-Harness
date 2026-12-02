"""Shared Studio accounts with fake flows and keyrings, never owner credentials."""
import asyncio
import json
import sys
from dataclasses import replace

import pytest

from dream.core import api_keys
from dream.core.providers import get_provider, Provider
from dream.core.signin import store
from dream.core.signin.manager import SignIn
from dream.gui.accounts import StudioAccounts
from signin_fakes import ScriptedFlow, make_credential
from test_signin_core import FakeRing


@pytest.fixture
def key_store(monkeypatch):
    ring = FakeRing("keyring.backends.macOS")
    monkeypatch.setitem(sys.modules, "keyring", ring)
    result = api_keys.KeyStore()
    monkeypatch.setattr(api_keys, "default_store", lambda: result)
    for _, env in api_keys.PROVIDERS.values():
        monkeypatch.delenv(env, raising=False)
    return result, ring


async def settled(service, login_id):
    for _ in range(100):
        status = await service.control({"action": "signin_status", "id": login_id})
        if status["state"] != "pending":
            return status
        await asyncio.sleep(0.001)
    pytest.fail("Fake sign-in did not settle")


@pytest.mark.asyncio
async def test_existing_bots_credentials_visible_without_login_or_identity_disclosure(key_store):
    credentials = store.default_store()
    value = make_credential("codex", expires_at=9999999999, account="private-account-id")
    credentials.write(value)
    service = StudioAccounts(key_store=key_store[0], flows={})
    result = await service.snapshot()
    assert next(row for row in result["accounts"] if row["provider"] == "codex")["status"] == "signed_in"
    rendered = json.dumps(result)
    assert all(secret not in rendered for secret in (value.access, value.refresh, value.account))
    assert service._signin is None
    await service.close()


@pytest.mark.asyncio
async def test_signin_submit_finish_reused_by_bots_and_signout(key_store):
    credentials = store.default_store()
    flow = ScriptedFlow()
    service = StudioAccounts(key_store=key_store[0], flows={"codex": flow})
    begun = await service.control({"action": "signin_start", "provider": "codex"})
    login_id = begun["login_id"]
    assert begun["url"].startswith("https://")
    assert begun["state"] == "pending"
    await service.control({"action": "signin_submit", "id": login_id, "text": "fixture-code"})
    assert flow.submitted == [(login_id, "fixture-code")]
    value = make_credential("codex", expires_at=9999999999)
    flow.finish(login_id, value)
    assert (await settled(service, login_id))["state"] == "connected"
    bots = SignIn(credentials, {})
    assert bots.state("codex")["signed"] is True
    assert credentials.read("codex") == value
    await service.control({"action": "signout", "provider": "codex"})
    assert bots.state("codex")["signed"] is False
    await service.close()
    await bots.close()


# DREAM-834: Dream's own Google sign-in and requests were removed; Gemini runs through Google's own program.
# This was test_antigravity_uses_same_gemini_entry (the Antigravity row was the saved "gemini" sign-in, and Sign out
# deleted it). A saved Google sign-in now says nothing about the row, is removed when the page is read, and no
# sign-in action for it is taken.
@pytest.mark.asyncio
async def test_antigravity_row_is_not_the_saved_gemini_entry_and_that_entry_is_removed(key_store):
    credentials = store.default_store()
    credentials.write(make_credential("gemini", expires_at=9999999999))
    service = StudioAccounts(key_store=key_store[0], flows={})
    row = next(x for x in (await service.snapshot())["accounts"] if x["provider"] == "antigravity")
    assert row["status"] == "signed_out" and row["managed_by"] == "antigravity"     # the program is not installed here
    assert credentials.read("gemini") is None
    with pytest.raises(ValueError, match="Gemini signs in inside Antigravity"):
        await service.control({"action": "signout", "provider": "antigravity"})
    assert service._signin is None
    await service.close()


@pytest.mark.asyncio
async def test_replacement_cancel_and_close_reap_pending_flows(key_store):
    flow = ScriptedFlow()
    service = StudioAccounts(key_store=key_store[0], flows={"codex": flow})
    first = await service.control({"action": "signin_start", "provider": "codex"})
    second = await service.control({"action": "signin_start", "provider": "codex"})
    assert first["login_id"] in flow.cancelled
    assert (await settled(service, first["login_id"]))["state"] == "error"
    await service.control({"action": "signin_cancel", "id": second["login_id"]})
    third = await service.control({"action": "signin_start", "provider": "codex"})
    await service.close()
    assert not flow.waits
    assert third["login_id"] in flow.cancelled
    with pytest.raises(ValueError, match="closed"):
        await service.control({"action": "signin_start", "provider": "codex"})


@pytest.mark.asyncio
async def test_provider_failures_never_expose_exception_body(key_store, caplog):
    flow = ScriptedFlow()
    service = StudioAccounts(key_store=key_store[0], flows={"codex": flow})
    first = await service.control({"action": "signin_start", "provider": "codex"})
    secret = "fixture-sensitive-provider-body"
    flow.fail(first["login_id"], RuntimeError(secret))
    result = await settled(service, first["login_id"])
    assert result["state"] == "error"
    assert secret not in json.dumps(result) + caplog.text
    await service.close()


@pytest.mark.parametrize("body", [None, [], {}, {"action": []}, {"action": "unknown"},
    {"action": "signin_start", "provider": "openai"},
    {"action": "signin_start", "provider": []},
    {"action": "signin_start", "provider": "codex", "method": []},
    {"action": "signin_start", "provider": "codex", "method": "paste"},
    {"action": "signin_start", "provider": "codex", "url": "https://evil.invalid"},
    {"action": "signin_status", "id": []}, {"action": "signin_status", "id": "../x"},
    {"action": "signin_submit", "id": "abc", "text": "bad\nvalue"},
    {"action": "signin_submit", "id": "abc", "text": "x" * 16385},
    {"action": "api_key_save", "provider": "codex", "key": "x"},
    {"action": "api_key_save", "provider": "openai", "key": ""},
    {"action": "api_key_save", "provider": "openai", "key": "bad value"},
    {"action": "api_key_save", "provider": "openai", "key": "x" * 8193},
    {"action": "api_key_save", "provider": "openai", "key": "x", "path": "/tmp/key"}])
@pytest.mark.asyncio
async def test_invalid_actions_rejected_without_mutation(body, key_store):
    service = StudioAccounts(key_store=key_store[0], flows={})
    with pytest.raises(ValueError):
        await service.control(body)
    assert not key_store[1].items
    assert service._signin is None
    await service.close()


@pytest.mark.parametrize("provider", ["openai", "xai"])
@pytest.mark.asyncio
async def test_saved_key_reaches_real_provider_transport_and_remove_is_idempotent(provider, key_store, caplog):
    from dream.core.backends.direct import make_transport
    service = StudioAccounts(key_store=key_store[0], env={})
    key = "fixture-saved-key-" + provider
    result = await service.control({"action": "api_key_save", "provider": provider, "key": key})
    assert result["api_key"]["source"] == "keyring"
    assert get_provider(provider).api_key() == key
    transport = make_transport(get_provider(provider), "fixture-model", session_id="fixture")
    assert transport.api_key == key
    assert key not in json.dumps(result) + json.dumps(await service.snapshot()) + caplog.text
    assert (store.SERVICE, "api-key:" + provider) in key_store[1].items
    for _ in range(2):
        result = await service.control({"action": "api_key_remove", "provider": provider})
        assert result["api_key"]["configured"] is False
    assert get_provider(provider).api_key() == ""
    await service.close()


@pytest.mark.asyncio
async def test_environment_precedence_and_remove_preserves_environment(key_store, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "fixture-environment-key")
    service = StudioAccounts(key_store=key_store[0])
    result = await service.control({"action": "api_key_save", "provider": "openai", "key": "fixture-saved-key"})
    assert result["api_key"]["saved"] is True
    assert result["api_key"]["source"] == "environment"
    assert get_provider("openai").api_key() == "fixture-environment-key"
    result = await service.control({"action": "api_key_remove", "provider": "openai"})
    assert result["api_key"]["configured"] is True
    assert result["api_key"]["saved"] is False
    assert get_provider("openai").api_key() == "fixture-environment-key"
    await service.close()


def test_local_custom_and_subscription_providers_do_not_adopt_other_keys(key_store):
    key_store[0].write("openai", "fixture-key")
    assert get_provider("machx").api_key() == "not-needed"
    assert get_provider("codex").api_key() == ""
    assert Provider("custom", "Custom", "openai", api_key_env="CUSTOM_API_KEY").api_key() == ""
    assert replace(get_provider("openai"), api_key_env="CUSTOM_API_KEY").api_key() == ""


@pytest.mark.asyncio
async def test_plaintext_keyring_refused_and_no_false_saved_status(key_store, monkeypatch):
    ring = FakeRing("keyrings.alt.file")
    monkeypatch.setitem(sys.modules, "keyring", ring)
    service = StudioAccounts(key_store=key_store[0], env={})
    with pytest.raises(ValueError, match="keyring"):
        await service.control({"action": "api_key_save", "provider": "openai", "key": "fixture-key"})
    result = await service.snapshot()
    assert all(row["source"] is None and row["saved"] is None for row in result["api_keys"])
    assert not ring.items
    assert api_keys.resolve("openai", store=key_store[0], env={}) == ""
    await service.close()


@pytest.mark.asyncio
async def test_close_during_keyring_unlock_cancels_write_and_waiters(key_store, monkeypatch):
    waiting = asyncio.Event()
    async def unlock():
        waiting.set()
        await asyncio.Future()
    monkeypatch.setattr(key_store[0], "unlock", unlock)
    service = StudioAccounts(key_store=key_store[0])
    first = asyncio.create_task(service.control({"action": "api_key_save", "provider": "openai", "key": "fixture-key"}))
    await waiting.wait()
    second = asyncio.create_task(service.control({"action": "api_key_remove", "provider": "openai"}))
    await asyncio.sleep(0)
    await service.close()
    assert first.cancelled() and second.cancelled()
    assert not key_store[1].items


@pytest.mark.asyncio
async def test_close_cancels_inflight_oauth_begin(key_store):
    began = asyncio.Event()
    class SlowFlow(ScriptedFlow):
        async def begin(self, *, method=None):
            began.set()
            await asyncio.Future()
    flow = SlowFlow()
    service = StudioAccounts(key_store=key_store[0], flows={"codex": flow})
    pending = asyncio.create_task(service.control({"action": "signin_start", "provider": "codex"}))
    await began.wait()
    await service.close()
    with pytest.raises(ValueError, match="could not finish"):
        await pending
    assert not flow.waits


@pytest.mark.asyncio
async def test_other_service_cannot_submit_or_cancel_this_login(key_store):
    flow = ScriptedFlow()
    first = StudioAccounts(key_store=key_store[0], flows={"codex": flow})
    other = StudioAccounts(key_store=key_store[0], flows={})
    begun = await first.control({"action": "signin_start", "provider": "codex"})
    login_id = begun["login_id"]
    with pytest.raises(ValueError):
        await other.control({"action": "signin_submit", "id": login_id, "text": "fixture-code"})
    await other.control({"action": "signin_cancel", "id": login_id})
    assert login_id in flow.waits
    assert (await other.control({"action": "signin_status", "id": login_id}))["state"] == "error"
    await first.close()
    await other.close()


@pytest.mark.asyncio
async def test_keyring_failure_is_sanitized_and_retry_works(key_store, monkeypatch, caplog):
    service = StudioAccounts(key_store=key_store[0], env={})
    ring = key_store[1]
    key_store[0].write("openai", "fixture-old-key")
    original = ring.set_password
    def failed(*args):
        raise RuntimeError("fixture-sensitive-key-provider-body")
    monkeypatch.setattr(ring, "set_password", failed)
    with pytest.raises(ValueError) as caught:
        await service.control({"action": "api_key_save", "provider": "openai", "key": "fixture-new-key"})
    assert "fixture-sensitive" not in str(caught.value) + caplog.text
    assert key_store[0].read("openai") == "fixture-old-key"
    monkeypatch.setattr(ring, "set_password", original)
    result = await service.control({"action": "api_key_save", "provider": "openai", "key": "fixture-new-key"})
    assert result["api_key"]["saved"] is True
    assert key_store[0].read("openai") == "fixture-new-key"
    await service.close()


def test_damaged_api_key_is_absent_without_deleting_entry(key_store):
    key_store[1].items[(store.SERVICE, "api-key:openai")] = "bad\nkey"
    assert key_store[0].read("openai") is None
    assert (store.SERVICE, "api-key:openai") in key_store[1].items


@pytest.mark.asyncio
async def test_snapshot_does_not_unlock_or_start_oauth(key_store, monkeypatch):
    async def forbidden():
        pytest.fail("A passive snapshot cannot unlock the system keyring")
    monkeypatch.setattr(key_store[0], "unlock", forbidden)
    credentials = store.default_store()
    monkeypatch.setattr(credentials, "unlock", forbidden)
    service = StudioAccounts(store=credentials, key_store=key_store[0], flows={})
    result = await service.snapshot()
    assert len(result["accounts"]) == 5
    assert len(result["api_keys"]) == 2
    assert service._signin is None
    await service.close()
