"""Copilot protocol fixtures: no accounts, keyring, external network or coding CLI."""
from __future__ import annotations

import asyncio
import json
from urllib.parse import parse_qs

import httpx
import pytest

from dream.core.signin import oauth, scrub
from dream.core.signin.copilot import CopilotFlow, Endpoints, service_api_base, trusted_api_base
from dream.core.signin.oauth import Retired, SignInFailed, Transient


class Clock:
    def __init__(self):
        self.now = 1000.0
        self.delays = []

    def __call__(self):
        return self.now

    async def sleep(self, delay):
        self.delays.append(delay)
        self.now += delay
        await asyncio.sleep(0)


class Provider:
    def __init__(self, monkeypatch):
        self.clock = Clock()
        self.calls = []
        self.device = {"device_code": "test_device_123456789", "user_code": "ABCD-EFGH",
                       "verification_uri": "https://github.com/login/device", "expires_in": 900, "interval": 5}
        self.github = {"access_token": "gho_" "fixture_123456789abcdef", "token_type": "bearer", "scope": "read:user"}
        self.service = {"token": "copilot_fixture_123456789abcdef", "expires_at": 2800, "refresh_in": 1200,
                        "endpoints": {"api": "https://api.individual.githubcopilot.com"}}
        self.polls = []
        self.service_status = 200
        self.gate = None
        self.gate_path = None
        self.entered = asyncio.Event()
        self.cancelled = asyncio.Event()
        monkeypatch.setattr(oauth, "TRANSPORT", httpx.MockTransport(self.handle))
        self.flow = CopilotFlow(Endpoints(device_code="http://127.0.0.1/device", token="http://127.0.0.1/token",
                                         service_token="http://127.0.0.1/service"),
                                clock=self.clock, monotonic=self.clock, sleep=self.clock.sleep)

    async def handle(self, request):
        assert request.url.host == "127.0.0.1", "fixture forbids external network"
        fields = parse_qs(request.content.decode()) if request.method == "POST" else {}
        self.calls.append((request.method, request.url.path, fields, dict(request.headers), self.clock.now))
        if request.url.path == "/device":
            return httpx.Response(200, json=self.device)
        self.entered.set()
        if self.gate and self.gate_path in (None, request.url.path):
            try:
                await self.gate.wait()
            except asyncio.CancelledError:
                self.cancelled.set()
                raise
        if request.url.path == "/token":
            status, body = self.polls.pop(0) if self.polls else (200, self.github)
            return httpx.Response(status, json=body)
        assert request.url.path == "/service"
        return httpx.Response(self.service_status, json=self.service)

    async def signin(self):
        begin = await self.flow.begin()
        return await self.flow.wait(begin.login_id)


@pytest.mark.asyncio
async def test_device_exchange_refresh_and_each_secret_scrubbed(monkeypatch):
    provider = Provider(monkeypatch)
    begin = await provider.flow.begin()
    assert begin.provider == "copilot" and begin.mode == "device-code"
    assert begin.url == "https://github.com/login/device" and begin.user_code == "ABCD-EFGH"
    assert provider.calls[0][2] == {"client_id": ["Iv1.b507a08c87ecfe98"], "scope": ["read:user"]}
    provider.polls = [(200, {"error": "authorization_pending"}), (200, {"error": "slow_down", "interval": 1})]
    credential = await provider.flow.wait(begin.login_id)
    assert provider.clock.delays == [5, 5, 10]
    assert credential.access == provider.service["token"]
    assert credential.provider == "copilot" and credential.api_base == provider.service["endpoints"]["api"]
    assert credential.expires_at == 2220
    envelope = json.loads(credential.refresh)
    assert envelope == {"v": 1, "github_access": provider.github["access_token"]}
    for secret in (credential.access, envelope["github_access"], provider.device["device_code"]):
        assert secret not in scrub.scrub("value=" + secret)
    assert not provider.flow._logins
    service_call = provider.calls[-1]
    assert service_call[0] == "GET" and service_call[3]["authorization"] == "Bearer " + envelope["github_access"]
    provider.service["token"] = "copilot_rotated_fixture_123456789"
    refreshed = await provider.flow.refresh(credential)
    assert refreshed.access == provider.service["token"] and refreshed.refresh == credential.refresh
    assert [call[1] for call in provider.calls] == ["/device", "/token", "/token", "/token", "/service", "/service"]


@pytest.mark.parametrize("value", ["http://github.com/login/device", "https://github.com.evil.invalid/login/device",
                                    "https://evil.invalid", "https://user@github.com/login/device",
                                    "https://github.com:444/login/device", "https://github.com/login/device?next=evil",
                                    "https://github.com/other", "https://github.com/login/device#fragment", None])
@pytest.mark.asyncio
async def test_untrusted_verification_is_rejected_before_browser(monkeypatch, value):
    provider = Provider(monkeypatch)
    provider.device["verification_uri"] = value
    with pytest.raises(SignInFailed):
        await provider.flow.begin()
    assert not provider.flow._logins and len(provider.calls) == 1


@pytest.mark.parametrize("field,value", [("expires_in", True), ("expires_in", float("inf")), ("expires_in", 0),
    ("expires_in", 1801), ("interval", -1), ("interval", True), ("interval", 301), ("device_code", " "),
    ("user_code", "x" * 129)])
@pytest.mark.asyncio
async def test_invalid_device_response(monkeypatch, field, value):
    provider = Provider(monkeypatch)
    provider.device[field] = value
    # Avoid serializing nonfinite JSON; the Http contract can produce this value from JSON's Infinity extension.
    if isinstance(value, float):
        async def handle(request):
            return httpx.Response(200, content=json.dumps(provider.device))
        monkeypatch.setattr(oauth, "TRANSPORT", httpx.MockTransport(handle))
    with pytest.raises(SignInFailed):
        await provider.flow.begin()
    assert not provider.flow._logins


@pytest.mark.parametrize("error", ["access_denied", "expired_token", "token_expired", "incorrect_device_code",
                                    "device_flow_disabled", "incorrect_client_credentials", "unsupported_grant_type"])
@pytest.mark.asyncio
async def test_terminal_poll_errors_cleanup_and_never_exchange(monkeypatch, error):
    provider = Provider(monkeypatch)
    provider.polls = [(200, {"error": error, "error_description": "private fixture detail"})]
    with pytest.raises(SignInFailed) as raised:
        await provider.signin()
    assert "private fixture" not in str(raised.value)
    assert not provider.flow._logins and [c[1] for c in provider.calls] == ["/device", "/token"]


@pytest.mark.asyncio
async def test_transient_poll_retries_and_original_deadline(monkeypatch):
    provider = Provider(monkeypatch)
    provider.device["expires_in"] = 25
    provider.polls = [(503, {"error": "invalid_grant"}), (429, {"error": "rate_limited"})] * 8
    begin = await provider.flow.begin()
    provider.clock.now += 10
    with pytest.raises(SignInFailed, match="timed out"):
        await provider.flow.wait(begin.login_id)
    assert provider.clock.now == 1025 and not provider.flow._logins
    assert [c[1] for c in provider.calls] == ["/device", "/token"]


@pytest.mark.asyncio
async def test_cancel_pending_network_drains_wait_and_rejects_second_waiter(monkeypatch):
    provider = Provider(monkeypatch)
    provider.gate = asyncio.Event()
    begin = await provider.flow.begin()
    waiting = asyncio.create_task(provider.flow.wait(begin.login_id))
    await asyncio.wait_for(provider.entered.wait(), 1)
    with pytest.raises(SignInFailed, match="already"):
        await provider.flow.wait(begin.login_id)
    await provider.flow.cancel(begin.login_id)
    assert waiting.done() and waiting.cancelled() and provider.cancelled.is_set()
    provider.gate.set()
    await asyncio.sleep(0)
    assert not provider.flow._logins and len(provider.calls) == 2


@pytest.mark.asyncio
async def test_original_deadline_includes_slow_exchange(monkeypatch):
    provider = Provider(monkeypatch)
    provider.device["expires_in"] = 0.04
    provider.device["interval"] = 0.001
    monkeypatch.setattr(oauth, "MIN_POLL_INTERVAL", 0.001)
    provider.flow = CopilotFlow(provider.flow.endpoints)
    provider.gate = asyncio.Event()
    with pytest.raises(SignInFailed, match="timed out"):
        await asyncio.wait_for(provider.signin(), 1)
    assert provider.cancelled.is_set() and not provider.flow._logins


@pytest.mark.parametrize("field", ["refresh_token", "expires_in", "refresh_token_expires_in"])
@pytest.mark.asyncio
async def test_expiring_github_contract_explicitly_refused_without_discarding_refresh(monkeypatch, field):
    provider = Provider(monkeypatch)
    provider.github[field] = "ghr_fixture_secret_12345678" if field == "refresh_token" else 3600
    with pytest.raises(SignInFailed, match="expiring GitHub"):
        await provider.signin()
    assert [c[1] for c in provider.calls] == ["/device", "/token"]
    if field == "refresh_token":
        assert provider.github[field] not in scrub.scrub(provider.github[field])


@pytest.mark.parametrize("status,error,expected", [(401, "bad_credentials", Retired), (403, "subscription_required", Transient),
    (429, "rate_limited", Transient), (503, "invalid_grant", Transient)])
@pytest.mark.asyncio
async def test_refresh_terminal_revocation_distinct_from_subscription_and_transient(monkeypatch, status, error, expected):
    provider = Provider(monkeypatch)
    credential = await provider.signin()
    provider.service_status = status
    provider.service = {"error": error}
    with pytest.raises(expected):
        await provider.flow.refresh(credential)
    assert len(provider.calls) == 4


@pytest.mark.parametrize("value", ["https://evil.invalid", "https://api.githubcopilot.com.evil.invalid",
    "http://api.githubcopilot.com", "https://api.githubcopilot.com/path", "https://api.githubcopilot.com?q=x",
    "https://api.githubcopilot.com#x", "https://user@api.githubcopilot.com", "https://api.githubcopilot.com:444",
    "https://api.githubcopilot.com\\@evil.invalid", " https://api.githubcopilot.com", None])
def test_api_base_rejects_token_exfiltration_destinations(value):
    with pytest.raises(SignInFailed):
        trusted_api_base(value)


def test_endpoint_precedence_exact_proxy_mapping_and_missing_only_fallback():
    for sku in ("individual", "business", "enterprise"):
        assert service_api_base({"token": f"opaque;proxy-ep=proxy.{sku}.githubcopilot.com;rest=x"}) == f"https://api.{sku}.githubcopilot.com"
    assert service_api_base({"token": "opaque"}) == "https://api.individual.githubcopilot.com"
    assert service_api_base({"token": "opaque;proxy-ep=proxy.individual.githubcopilot.com", "endpoints": {
        "api": "https://api.business.githubcopilot.com:443/"}}) == "https://api.business.githubcopilot.com"
    for malformed in ({"endpoints": None}, {"endpoints": {"api": None}}, {"token": "opaque;proxy-ep="},
                      {"token": "opaque;proxy-ep=proxy.evil.invalid"}, {"token": "proxy-ep=proxy.githubcopilot.com;proxy-ep=proxy.githubcopilot.com"}):
        with pytest.raises(SignInFailed):
            service_api_base(malformed)


@pytest.mark.parametrize("field,value", [("token", ""), ("token", "contains whitespace"), ("expires_at", True),
    ("expires_at", 999), ("expires_at", 1060), ("expires_at", 999999999), ("refresh_in", 0),
    ("refresh_in", True), ("endpoints", {"api": "https://malicious.invalid"})])
@pytest.mark.asyncio
async def test_malformed_service_refresh_keeps_saved_bytes(monkeypatch, tmp_path, field, value):
    from dream.core.signin import LABELS
    from dream.core.signin.credentials import Credentials
    from dream.core.signin.store import MemoryStore
    from dataclasses import replace

    monkeypatch.setitem(LABELS, "copilot", "GitHub Copilot")
    provider = Provider(monkeypatch)
    original = replace(await provider.signin(), expires_at=1001)
    store = MemoryStore()
    store.write(original)
    provider.service[field] = value
    credentials = Credentials("copilot", store, provider.flow, clock=provider.clock, lock_dir=tmp_path)
    with pytest.raises(Transient):
        await credentials.current()
    assert store.read("copilot") == original
    assert len(provider.calls) == 4


@pytest.mark.parametrize("refresh", ["not-json", '{}', '{"v":true,"github_access":"fixture_123456789"}',
    '{"v":1,"github_access":"fixture_123456789","extra":1}',
    '{"v":1,"github_access":"fixture_123456789","github_access":"other_123456789"}',
    '{"v":2,"github_access":"fixture_123456789"}', '{"v":1,"github_access":"x\\r\\ny"}'])
@pytest.mark.asyncio
async def test_damaged_refresh_envelope_never_reaches_network(monkeypatch, refresh):
    from dataclasses import replace
    provider = Provider(monkeypatch)
    original = await provider.signin()
    with pytest.raises(Transient):
        await provider.flow.refresh(replace(original, refresh=refresh))
    assert len(provider.calls) == 3


@pytest.mark.asyncio
async def test_concurrent_credentials_share_one_service_refresh_and_signout_wins(monkeypatch, tmp_path):
    from dataclasses import replace
    from dream.core.signin import LABELS
    from dream.core.signin.credentials import Credentials, SignedOut
    from dream.core.signin.store import MemoryStore

    monkeypatch.setitem(LABELS, "copilot", "GitHub Copilot")
    provider = Provider(monkeypatch)
    original = replace(await provider.signin(), expires_at=1001)
    store = MemoryStore()
    store.write(original)
    first = Credentials("copilot", store, provider.flow, clock=provider.clock, lock_dir=tmp_path)
    second = Credentials("copilot", store, provider.flow, clock=provider.clock, lock_dir=tmp_path)
    values = await asyncio.gather(*(obj.current() for obj in (first, second, first, second)))
    assert all(value == values[0] for value in values)
    assert len(provider.calls) == 4
    store.write(original)
    provider.entered.clear()
    provider.gate = asyncio.Event()
    refreshing = asyncio.create_task(first.current())
    await asyncio.wait_for(provider.entered.wait(), 1)
    store.delete("copilot")
    provider.gate.set()
    with pytest.raises(SignedOut):
        await refreshing
    assert store.read("copilot") is None


@pytest.mark.parametrize("status,error", [(403, "subscription_required"), (503, "bad_credentials"), (429, "rate_limited")])
@pytest.mark.asyncio
async def test_service_access_refusal_keeps_github_authorization(monkeypatch, tmp_path, status, error):
    from dataclasses import replace
    from dream.core.signin import LABELS
    from dream.core.signin.credentials import Credentials
    from dream.core.signin.store import MemoryStore

    monkeypatch.setitem(LABELS, "copilot", "GitHub Copilot")
    provider = Provider(monkeypatch)
    original = replace(await provider.signin(), expires_at=1001)
    store = MemoryStore()
    store.write(original)
    provider.service_status = status
    provider.service = {"error": error}
    credentials = Credentials("copilot", store, provider.flow, clock=provider.clock, lock_dir=tmp_path)
    with pytest.raises(Transient):
        await credentials.current()
    assert store.read("copilot") == original


@pytest.mark.asyncio
async def test_service401_retires_only_same_generation_and_preserves_newer_login(monkeypatch, tmp_path):
    from dataclasses import replace
    from dream.core.signin import LABELS
    from dream.core.signin.credentials import Credentials, SignedOut
    from dream.core.signin.store import MemoryStore

    monkeypatch.setitem(LABELS, "copilot", "GitHub Copilot")
    provider = Provider(monkeypatch)
    original = replace(await provider.signin(), expires_at=1001)
    store = MemoryStore()
    store.write(original)
    provider.service_status = 401
    credentials = Credentials("copilot", store, provider.flow, clock=provider.clock, lock_dir=tmp_path)
    with pytest.raises(SignedOut):
        await credentials.current()
    assert store.read("copilot") is None
    store.write(original)
    provider.gate = asyncio.Event()
    provider.entered.clear()
    refreshing = asyncio.create_task(credentials.current())
    await asyncio.wait_for(provider.entered.wait(), 1)
    newer = replace(original, access="new_service_fixture_123456789", refresh='{"v":1,"github_access":"new_github_fixture_123456789"}', expires_at=5000)
    store.write(newer)
    provider.gate.set()
    assert await refreshing == newer
    assert store.read("copilot") == newer


@pytest.mark.asyncio
async def test_cancel_service_refresh_preserves_original_and_releases_lock(monkeypatch, tmp_path):
    from dataclasses import replace
    from dream.core.signin import LABELS
    from dream.core.signin.credentials import Credentials
    from dream.core.signin.store import MemoryStore

    monkeypatch.setitem(LABELS, "copilot", "GitHub Copilot")
    provider = Provider(monkeypatch)
    original = replace(await provider.signin(), expires_at=1001)
    store = MemoryStore()
    store.write(original)
    provider.gate = asyncio.Event()
    provider.entered.clear()
    credentials = Credentials("copilot", store, provider.flow, clock=provider.clock, lock_dir=tmp_path)
    refreshing = asyncio.create_task(credentials.current())
    await asyncio.wait_for(provider.entered.wait(), 1)
    refreshing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await refreshing
    assert provider.cancelled.is_set() and store.read("copilot") == original
    provider.gate.set()
    assert (await asyncio.wait_for(credentials.current(), 1)).expires_at > original.expires_at


@pytest.mark.asyncio
async def test_original_deadline_covers_service_exchange_as_well_as_poll(monkeypatch):
    provider = Provider(monkeypatch)
    provider.device["expires_in"] = 0.04
    provider.device["interval"] = 0.001
    monkeypatch.setattr(oauth, "MIN_POLL_INTERVAL", 0.001)
    provider.flow = CopilotFlow(provider.flow.endpoints)
    provider.gate = asyncio.Event()
    provider.gate_path = "/service"
    with pytest.raises(SignInFailed, match="timed out"):
        await asyncio.wait_for(provider.signin(), 1)
    assert provider.cancelled.is_set() and not provider.flow._logins
    assert [c[1] for c in provider.calls] == ["/device", "/token", "/service"]


@pytest.mark.asyncio
async def test_cancel_before_wait_and_expired_wait_make_no_poll(monkeypatch):
    provider = Provider(monkeypatch)
    begin = await provider.flow.begin()
    await provider.flow.cancel(begin.login_id)
    await provider.flow.cancel(begin.login_id)
    with pytest.raises(SignInFailed, match="not found"):
        await provider.flow.wait(begin.login_id)
    begin = await provider.flow.begin()
    provider.clock.now += 901
    with pytest.raises(SignInFailed, match="timed out"):
        await provider.flow.wait(begin.login_id)
    assert not provider.flow._logins and [c[1] for c in provider.calls] == ["/device", "/device"]


@pytest.mark.asyncio
async def test_http_redirect_is_not_followed_and_no_service_bearer_leaks(monkeypatch):
    provider = Provider(monkeypatch)
    credential = await provider.signin()
    calls = []
    async def redirect(request):
        calls.append(request)
        return httpx.Response(302, headers={"Location": "https://evil.invalid/capture"})
    monkeypatch.setattr(oauth, "TRANSPORT", httpx.MockTransport(redirect))
    with pytest.raises(Transient):
        await provider.flow.refresh(credential)
    assert len(calls) == 1 and calls[0].url.host == "127.0.0.1"


@pytest.mark.asyncio
async def test_http400_pending_default_interval_slowdown_and_then_success(monkeypatch):
    provider = Provider(monkeypatch)
    provider.device.pop("interval")
    provider.polls = [(400, {"error": "authorization_pending"}), (400, {"error": "slow_down"}),
                      (200, {"error": "slow_down", "interval": 30})]
    await provider.signin()
    assert provider.clock.delays == [5, 5, 10, 30]


@pytest.mark.asyncio
async def test_pending_attempt_count_is_bounded_even_with_concurrent_begin(monkeypatch):
    from dream.core.signin.copilot import MAX_LOGINS
    provider = Provider(monkeypatch)
    results = await asyncio.gather(*(provider.flow.begin() for _ in range(MAX_LOGINS + 5)), return_exceptions=True)
    assert len(provider.flow._logins) == MAX_LOGINS
    assert sum(isinstance(result, SignInFailed) for result in results) == 5
    for login_id in list(provider.flow._logins):
        await provider.flow.cancel(login_id)
    assert not provider.flow._logins


@pytest.mark.asyncio
async def test_success_arriving_after_original_deadline_cannot_authorize(monkeypatch):
    provider = Provider(monkeypatch)
    async def late(request):
        response = await provider.handle(request)
        if request.url.path == "/service":
            provider.clock.now += 1000
        return response
    monkeypatch.setattr(oauth, "TRANSPORT", httpx.MockTransport(late))
    with pytest.raises(SignInFailed, match="timed out"):
        await provider.signin()
    assert not provider.flow._logins


def test_cached_envelope_registers_inner_token_without_printing_or_parsing_other_providers():
    from dream.core.signin.copilot import register_credential_secrets
    from dream.core.signin.store import Credential
    token = "gho_" "separate_fixture_123456789"
    credential = Credential("copilot", "copilot_fixture_123456789", json.dumps({"v": 1, "github_access": token}), 1)
    register_credential_secrets(credential)
    assert token not in scrub.scrub(token)
    assert token not in repr(credential)
