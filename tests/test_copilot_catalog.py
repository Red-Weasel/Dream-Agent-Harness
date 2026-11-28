"""Account model metadata is authority; fixtures contain no real account material."""
import asyncio
from types import SimpleNamespace

import httpx
import pytest

from dream.core import copilot_catalog as module
from dream.core.backends.transports import base
from dream.core.signin.credentials import SignedOut


def model(identifier="fixture", endpoints=None, **extra):
    return {"id": identifier, "name": "Fixture model", "model_picker_enabled": True,
            "policy": {"state": "enabled"},
            "supported_endpoints": endpoints or ["/chat/completions"],
            "capabilities": {"type": "chat", "limits": {"max_context_window_tokens": 32768,
                "max_output_tokens": 4096}, "supports": {"tool_calls": True, "streaming": True,
                "vision": True}}, **extra}


class Credentials:
    def __init__(self, account="one", origin="https://api.individual.githubcopilot.com"):
        self.value = SimpleNamespace(provider="copilot", access="fixture-service-token", refresh=account,
                                     api_base=origin)

    async def current(self):
        if self.value is None:
            raise SignedOut("Sign in to GitHub Copilot first.")
        return self.value


def test_parse_policy_endpoints_and_bounds():
    data = [model("first", ["/v1/messages", "/responses", "/chat/completions"]),
            model("disabled", policy={"state": "disabled"}),
            model("unconfigured", policy={"state": "unconfigured"}),
            model("unknown-policy", policy={"state": "mystery"}),
            model("hidden", model_picker_enabled=False), model("websocket", ["/responses/ws"]),
            model("unknown", ["https://foreign.example/responses"])]
    cards = module.parse_catalog({"data": data}, allow_policy_fallback=True)
    assert [c["id"] for c in cards] == ["first"]
    assert cards[0]["endpoint"] == "/responses"
    assert cards[0]["context_window"] == 32768 and cards[0]["max_output"] == 4096


def test_policy_fallback_is_individual_only_and_requires_explicit_enabled():
    hidden = model("hidden", model_picker_enabled=False)
    missing = model("missing", model_picker_enabled=False, policy=None)
    assert module.parse_catalog({"data": [hidden, missing]}, allow_policy_fallback=False) == []
    assert [c["id"] for c in module.parse_catalog({"data": [hidden, missing]}, allow_policy_fallback=True)] == ["hidden"]
    assert module.parse_catalog({"data": [model(policy=None)]}, allow_policy_fallback=False)


@pytest.mark.parametrize("policy", ["disabled", ["disabled"], 7, False,
    {"status": "disabled"}, {}, {"state": None}, {"state": True}, {"state": "unknown"}])
def test_malformed_policy_cannot_authorize_picker_or_fallback(policy):
    entry = model(policy=policy)
    assert module.parse_catalog({"data": [entry]}) == []
    entry["model_picker_enabled"] = False
    assert module.parse_catalog({"data": [entry]}, allow_policy_fallback=True) == []


@pytest.mark.parametrize("change", [lambda x: x["capabilities"]["supports"].pop("tool_calls"),
    lambda x: x["capabilities"]["supports"].update(streaming=False),
    lambda x: x["capabilities"].update(type="embedding"),
    lambda x: x["capabilities"]["limits"].update(max_output_tokens=True),
    lambda x: x["capabilities"]["limits"].update(max_context_window_tokens=0),
    lambda x: x.update(id="https://foreign.example/model")])
def test_invalid_capabilities_are_not_advertised(change):
    entry = model()
    change(entry)
    assert module.parse_catalog({"data": [entry]}, allow_policy_fallback=False) == []


@pytest.mark.asyncio
async def test_cache_freshness_rotation_and_revocation(monkeypatch):
    clock = [100.0]
    requests = []
    entries = [model()]
    def answer(request):
        requests.append(request)
        return httpx.Response(200, json={"data": entries})
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(answer))
    catalog, credentials = module.Catalog(clock=lambda: clock[0]), Credentials()
    assert await catalog.refresh(credentials)
    assert len(requests) == 1 and requests[0].url.path == "/models"
    assert requests[0].headers["authorization"] == "Bearer fixture-service-token"
    assert requests[0].headers["x-github-api-version"] == "2026-06-01"
    await catalog.refresh(credentials)
    assert len(requests) == 1
    credentials.value.access = "rotated-service"
    assert catalog.card("fixture", credentials.value)["id"] == "fixture"
    clock[0] += 61
    assert catalog.choices() == []
    with pytest.raises(module.CatalogUnavailable):
        catalog.card("fixture")
    entries.clear()
    assert await catalog.refresh(credentials) == []
    with pytest.raises(module.CatalogUnavailable):
        catalog.card("fixture")
    assert "eligible" in catalog.problem.lower()
    credentials.value = None
    with pytest.raises(SignedOut):
        await catalog.refresh(credentials)
    assert catalog.choices() == []


@pytest.mark.asyncio
async def test_old_account_and_clear_cannot_publish_delayed_catalog(monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    async def answer(request):
        entered.set()
        await release.wait()
        return httpx.Response(200, json={"data": [model()]})
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(answer))
    catalog, credentials = module.Catalog(), Credentials()
    task = asyncio.create_task(catalog.refresh(credentials))
    await entered.wait()
    catalog.clear()
    release.set()
    with pytest.raises(module.CatalogUnavailable):
        await task
    assert not catalog.choices()


@pytest.mark.asyncio
@pytest.mark.parametrize("status,body", [(302, b"redirect"), (401, b"private"), (200,b"not-json"),
                                         (200,b"x" * (1024 * 1024 + 1))])
async def test_bad_catalog_fails_closed_without_response_disclosure(monkeypatch, status, body):
    seen = []
    def answer(request):
        seen.append(request)
        return httpx.Response(status, content=body, headers={"location": "https://foreign.example/models"})
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(answer))
    catalog = module.Catalog()
    with pytest.raises(module.CatalogUnavailable):
        await catalog.refresh(Credentials())
    assert len(seen) == 1 and not catalog.choices()
    assert "private" not in catalog.problem


def test_duplicate_ids_and_bad_json_shape_cannot_override_model_authority():
    assert module.parse_catalog({"data": [model(), model()]}) == []
    for body in ([], {"data": {}}, {"data": [model()] * 1025}):
        with pytest.raises(module.CatalogUnavailable):
            module.parse_catalog(body)


def test_prompt_limit_is_conservative_and_returned_cards_are_copies():
    entry = model()
    entry["capabilities"]["limits"]["max_prompt_tokens"] = 16000
    card = module.parse_catalog({"data": [entry]})[0]
    assert card["context_window"] == card["max_input"] == 16000
    entry["capabilities"]["limits"].pop("max_context_window_tokens")
    assert module.parse_catalog({"data": [entry]})[0]["context_window"] == 16000


def test_official_reasoning_metadata_only_advertises_implemented_controls():
    adaptive, budget, response = model("adaptive", ["/v1/messages"]), model("budget", ["/v1/messages"]), model("reason", ["/responses"])
    adaptive["capabilities"]["supports"].update(thinking=True, adaptive_thinking=True, reasoning_effort=["low", "high"])
    budget["capabilities"]["supports"].update(thinking=True, min_thinking_budget=1024,
                                            max_thinking_budget=2048, reasoning_effort=["low", "high"])
    response["capabilities"]["supports"].update(reasoning_effort=["minimal", "low", "medium", "high"])
    a, b, r = module.parse_catalog({"data": [adaptive, budget, response]})
    assert a["thinking"] == "adaptive" and a["efforts"] == ("low", "high")
    assert b["thinking"] == "budget" and b["efforts"] == ()
    assert b["min_thinking_budget"] == 1024 and b["max_thinking_budget"] == 2048
    assert r["efforts"] == ("minimal", "low", "medium", "high")


async def test_changed_account_clears_old_choices_before_network_and_cancel_stays_empty(monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []
    async def answer(request):
        calls.append(request)
        if len(calls) > 1:
            entered.set()
            await release.wait()
        return httpx.Response(200, json={"data": [model()]})
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(answer))
    catalog, credentials = module.Catalog(), Credentials()
    await catalog.refresh(credentials)
    credentials.value.refresh = "new-account"
    task = asyncio.create_task(catalog.refresh(credentials))
    await entered.wait()
    assert not catalog.choices()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()
    assert not catalog.choices() and "cancelled" in catalog.problem


async def test_single_fetch_for_concurrent_refreshes_and_final_account_fence(monkeypatch):
    requests = []
    async def answer(request):
        requests.append(request)
        await asyncio.sleep(0)
        return httpx.Response(200, json={"data": [model()]})
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(answer))
    catalog, credentials = module.Catalog(), Credentials()
    await asyncio.gather(*(catalog.refresh(credentials) for _ in range(8)))
    assert len(requests) == 1
    choice = catalog.choices()[0]
    choice["endpoint"] = "https://foreign.example"
    assert catalog.card("fixture")["endpoint"] == "/chat/completions"
    credentials.value.refresh = "changed"
    with pytest.raises(module.CatalogUnavailable):
        catalog.card("fixture", credentials.value)
    assert not catalog.choices()


async def test_bounded_discovery_stall(monkeypatch):
    async def answer(request):
        await asyncio.Event().wait()
    monkeypatch.setattr(base, "TRANSPORT", httpx.MockTransport(answer))
    monkeypatch.setattr(module, "REQUEST_TIMEOUT", 0.02)
    catalog = module.Catalog()
    with pytest.raises(module.CatalogUnavailable):
        await catalog.refresh(Credentials())
    assert not catalog.choices()
