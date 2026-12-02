"""Select a wire transport for Dream's shared Bots agent loop.

Claude, ChatGPT and Grok use Dream-owned subscription credentials. The explicit
legacy openai/xai provider keys retain API authentication. A subscription never
falls back to a metered API key. CLI token stores are never opened.
"""
from __future__ import annotations

import os
from pathlib import Path

import httpx

from ..frontier_runtime import generation_timeout
from ..model_catalog import model_choices
from ..providers import Provider
from ..signin.credentials import SignedOut, credentials_for
from .transports import ChatCompletionsTransport, CodexResponsesTransport, OpenAIResponsesTransport, Transport
from .transports.anthropic import AnthropicMessagesTransport
from .transports.antigravity import AntigravityTransport


def table_model_choices(provider: str) -> list[dict]:
    """Dream's own table for a provider: its models and the efforts each takes, before anything an account's live
    list adds (DREAM-709)."""
    return _model_choices(provider, account=False)


def direct_model_choices(provider: str) -> list[dict]:
    """Dream's table with what this account's live list adds. A list that names a model and says nothing about
    effort does not erase the table's efforts (DREAM-709)."""
    return _model_choices(provider, account=True)


def _model_choices(provider: str, *, account: bool) -> list[dict]:
    """Catalog labels with the public API's effort vocabulary, not CLI switches.

    Gemini levels: Google's GenerateContent thinking guide, checked 2026-10-16.
    Unknown/custom models retain a provider-default option without invented levels.
    """
    provider = "gemini" if provider == "antigravity" else provider
    if provider == "copilot":
        from ..copilot_catalog import catalog
        return [{**choice, "catalog_source": "account", "catalog_freshness": "current",
                 "availability_checked": True,
                 "catalog_note": "Current account catalog; refresh Copilot models when it expires."}
                for choice in catalog.choices()]
    choices = model_choices(provider)
    if provider == "gemini":
        from .transports.gemini import THINKING_LEVELS
        for choice in choices:
            choice["efforts"] = list(THINKING_LEVELS.get(choice["id"], ()))
    elif provider == "anthropic":
        for choice in choices:
            if not _verified_anthropic_model(choice["id"]):
                choice.update(efforts=[], capability_status="unknown",
                              capability_note="Provider defaults; capability metadata unavailable.")
            if choice["id"] in {"claude-opus-4-6", "claude-sonnet-4-6"}:
                choice["efforts"] = [level for level in choice["efforts"] if level != "xhigh"]
    elif provider == "grok":
        for choice in choices:
            if choice["id"] == "grok-4.5":
                choice["efforts"] = ["low", "medium", "high"]
        choices.append({"id": "grok-4.3", "label": "Grok 4.3", "efforts": ["off", "low", "medium", "high"],
                        "catalog_source": "bundled", "catalog_freshness": "unknown", "availability_checked": False})
    for choice in choices:
        if choice["catalog_source"] == "installed_codex_cache":
            freshness = choice["catalog_freshness"]
            choice["catalog_note"] = (f"Installed Codex CLI cache ({freshness}); reread when opened. "
                                      "Not a live Dream account check.")
        else:
            choice["catalog_note"] = "Bundled suggestion; freshness and account access are not verified."
    if not account:
        return choices
    # Model discovery is asynchronous and account-fenced. This synchronous
    # surface supplies capability facts for validation, never account readiness.
    from ..account_model_catalog import known_capabilities
    known = known_capabilities(provider)
    by_id = {entry['id']: entry for entry in known}
    for choice in choices:
        if choice['id'] in by_id:
            metadata = by_id.pop(choice['id'])
            # DREAM-709: the provider's word on effort replaces the table's only when the provider gave one. Claude's
            # and Grok's lists give none; taking their silence as "no effort" refused every effort on those models.
            if metadata['efforts'] or metadata['capability_status'] == 'verified':
                choice.update(efforts=list(metadata['efforts']), capability_status=metadata['capability_status'])
    choices.extend({**entry, 'catalog_source': 'discovered_capabilities',
                    'catalog_freshness': 'unknown', 'availability_checked': False,
                    'catalog_note': 'Previously advertised capability metadata; refresh the account catalog for availability.'}
                   for entry in by_id.values())
    return choices


def _verified_anthropic_model(model: str) -> bool:
    try:
        anthropic_model_card(model)
    except ValueError:
        return False
    return True


def anthropic_model_card(model: str) -> dict:
    """Thinking classes from pi-ai 0.87.1's anthropic.json, read 2026-10-16. Fable 5.2 and Haiku 5.5 added
    2026-11-14 from Anthropic's model documentation (1M context, 128K output, thinking on by default)."""
    managed = {"claude-opus-5-5", "claude-opus-5", "claude-fable-5-2", "claude-fable-5-1", "claude-haiku-5-5"}
    # claude-sonnet-5-5: the owner, 2026-11-21 (low, medium, high, xhigh, max); checked with a real request (DREAM-711).
    adaptive = {"claude-fable-5", "claude-sonnet-5", "claude-sonnet-5-5", "claude-opus-4-8", "claude-opus-4-7",
                "claude-opus-4-6", "claude-sonnet-4-6"}
    budget = {"claude-haiku-4-5", "claude-haiku-4-5-20251001", "claude-opus-4-5",
              "claude-opus-4-5-20251101", "claude-sonnet-4-5", "claude-sonnet-4-5-20250929"}
    if model not in managed | adaptive | budget:
        raise ValueError("This Claude model has no verified subscription wire capability card yet.")
    return {"id": model, "thinking": "managed" if model in managed else "adaptive" if model in adaptive else "budget",
            "max_output": 64000 if model in budget else 128000,
            "temperature": model not in {"claude-opus-5", "claude-opus-5-5", "claude-opus-4-8", "claude-opus-4-7",
                                         "claude-fable-5-2", "claude-haiku-5-5"}}


def _transport_model_card(provider: Provider, model: str) -> dict:
    """Use only the selected model's capability facts, never its lead's card."""
    card = next((entry for entry in direct_model_choices(provider.key) if entry["id"] == model), {"id": model})
    card = {**card, "images": provider.multimodal, "temperature": False,
            "thinking_levels": {"off": None, **{level: level for level in card["efforts"]}} if card.get("efforts") else None}
    if provider.key == "anthropic":
        try:
            card.update(anthropic_model_card(model))
        except ValueError:
            card["thinking"] = None  # unknown: let the provider validate the model
    if provider.key == "grok":
        card["images"] = True
        if model == "grok-4.3":
            card["thinking_levels"]["off"] = "none"
    return card


def make_transport(provider: Provider, model: str, *, session_id: str, root: Path | None = None) -> Transport:
    """No inference or sign-in side effects. Credentials are checked per request.

    root names the bot's private state; credentials remain in Dream's OS keyring,
    whose per-provider refresh lock is shared across bots. No credentials are copied.
    """
    timeout = (httpx.Timeout(180.0, connect=15.0) if provider.key == "machx"
               else generation_timeout())
    if provider.key == "copilot":
        from .transports.copilot import CopilotTransport
        from ..copilot_catalog import catalog
        return CopilotTransport(credentials=credentials_for("copilot"), timeout=timeout,
                                catalog=catalog, session_id=session_id)
    card = _transport_model_card(provider, model)
    def resolve_card(selected):
        return _transport_model_card(provider, selected)
    if provider.key == "codex":
        return CodexResponsesTransport(credentials=credentials_for("codex"), session_id=session_id, model_card=card, timeout=timeout,
                                       model_card_resolver=resolve_card)
    if provider.key == "anthropic":
        return AnthropicMessagesTransport(credentials=credentials_for("anthropic"),
            model_card=card, model_card_resolver=resolve_card, session_id=session_id,
            base_url=provider.base_url or "https://api.anthropic.com", timeout=timeout)
    if provider.key == "grok":
        return OpenAIResponsesTransport(credentials=credentials_for("grok"), base_url=provider.base_url or "https://api.x.ai/v1",
            session_id=session_id, model_card=card, model_card_resolver=resolve_card, provider_key="xai", extra_headers={"referrer": "dream"}, timeout=timeout)
    if provider.key in {"gemini", "antigravity"}:
        # DREAM-833 (2026-12-02): Gemini runs through Google's own Antigravity program and nothing else. Dream
        # no longer sends Gemini requests itself with the subscription sign-in (AntigravityTransport): Google's
        # terms allow that sign-in in Google's own clients only, and it disables accounts used otherwise.
        from .transports.antigravity_cli import AntigravityCliTransport
        return AntigravityCliTransport(model=model, timeout=timeout)
    env = {"xai": "XAI_API_KEY", "openai": "OPENAI_API_KEY"}.get(provider.key)
    key = provider.api_key() or (os.environ.get(env, "") if env else "")
    if provider.key != "machx" and not key:
        raise SignedOut(f"The explicit {provider.label} API provider needs {env or 'a configured API key'}.")
    if provider.key in {"openai", "xai"}:
        return OpenAIResponsesTransport(api_key=key, base_url=provider.base_url or "https://api.x.ai/v1",
                                        session_id=session_id, model_card=card, model_card_resolver=resolve_card, provider_key=provider.key, timeout=timeout)
    if provider.key == "machx":
        return ChatCompletionsTransport(api_key=key, base_url=provider.base_url, timeout=timeout)
    raise ValueError("No direct transport is registered for this provider.")
