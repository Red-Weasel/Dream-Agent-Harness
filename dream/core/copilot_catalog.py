"""Bounded, account-scoped Copilot model discovery; no static model fallback.

Picker/policy semantics: pi-ai 0.87.1 auth/oauth/github-copilot.js. Capability
metadata follows Microsoft's vscode-copilot-chat endpointProvider.ts contract. Only the
three implemented HTTP protocols are admitted. Unconfigured policies never
cause enrollment or a policy-changing request.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from collections import Counter
from copy import deepcopy
from typing import Callable

import httpx

from .backends.transports import base
from .signin.credentials import SignedOut
from .signin.scrub import register

ENDPOINTS = ("/responses", "/v1/messages", "/chat/completions")
MAX_BYTES = 1024 * 1024
MAX_MODELS = 1024
MAX_AGE = 60.0
REQUEST_TIMEOUT = 15.0
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}\Z")
_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")


class CatalogUnavailable(ValueError):
    """Sign-in may be valid, but no currently usable catalog is established."""


def identity(credential) -> str:
    from .signin.copilot import trusted_api_base
    if getattr(credential, "provider", None) != "copilot":
        raise CatalogUnavailable("A GitHub Copilot sign-in is required.")
    origin = trusted_api_base(getattr(credential, "api_base", None))
    refresh = getattr(credential, "refresh", None)
    if not isinstance(refresh, str) or not refresh:
        raise CatalogUnavailable("The GitHub Copilot account identity is unavailable. Sign in again.")
    return hashlib.sha256((origin + "\0" + refresh).encode()).hexdigest()


def _record(value):
    return value if isinstance(value, dict) else {}


def _count(value, maximum):
    return value if type(value) is int and 16 <= value <= maximum else None


def parse_catalog(raw, *, allow_policy_fallback: bool = False) -> list[dict]:
    entries = _record(raw).get("data")
    if not isinstance(entries, list) or len(entries) > MAX_MODELS:
        raise CatalogUnavailable("GitHub Copilot returned an invalid model catalog.")
    # Fallback is defined over all account picker flags, before protocol filtering.
    # Unsupported picker models must not accidentally enable hidden models.
    use_fallback = allow_policy_fallback and not any(
        _record(e).get("model_picker_enabled") is True
        and _record(_record(e).get("policy")).get("state") != "disabled" for e in entries)
    cards = []
    identifiers = Counter(e["id"] for e in entries if isinstance(e, dict) and isinstance(e.get("id"), str))
    duplicates = {identifier for identifier, count in identifiers.items() if count > 1}
    for entry in entries:
        item = _record(entry)
        identifier = item.get("id")
        if not isinstance(identifier, str) or not _ID.fullmatch(identifier) or identifier in duplicates:
            continue
        policy = item.get("policy")
        if policy is None:
            state = None
        elif isinstance(policy, dict) and isinstance(policy.get("state"), str):
            state = policy["state"]
        else:
            continue
        if state not in (None, "enabled"):
            continue
        if not (item.get("model_picker_enabled") is True or use_fallback and state == "enabled"):
            continue
        capabilities = _record(item.get("capabilities"))
        supports, limits = _record(capabilities.get("supports")), _record(capabilities.get("limits"))
        if capabilities.get("type") != "chat" or supports.get("tool_calls") is not True or supports.get("streaming") is not True:
            continue
        endpoints = item.get("supported_endpoints")
        if not isinstance(endpoints, list):
            continue
        endpoint = next((e for e in ENDPOINTS if e in endpoints), None)
        context = _count(limits.get("max_context_window_tokens"), 2_000_000)
        output = _count(limits.get("max_output_tokens"), 128_000)
        prompt = _count(limits.get("max_prompt_tokens"), 2_000_000)
        if "max_prompt_tokens" in limits and prompt is None:
            continue
        if "max_context_window_tokens" not in limits:
            context = prompt
        if context is not None and prompt is not None:
            context = min(context, prompt)
        if endpoint is None or context is None or context < 4096 or output is None or output > context:
            continue
        label = item.get("name")
        label = label if isinstance(label, str) and 0 < len(label) <= 200 and all(ord(c) >= 32 for c in label) else identifier
        card = {"id": identifier, "label": label, "endpoint": endpoint,
                "context_window": context, "max_input": prompt, "max_output": output, "images": supports.get("vision") is True,
                "efforts": (), "thinking_levels": None, "reasoning_levels": None,
                "temperature": supports.get("thinking") is not True,
                "thinking": "adaptive" if supports.get("adaptive_thinking") is True else "budget"
                            if supports.get("thinking") is True else None}
        for key in ("min_thinking_budget", "max_thinking_budget"):
            if type(supports.get(key)) is int and 0 <= supports[key] <= output:
                card[key] = supports[key]
        # An affirmative reasoning boolean alone does not specify legal levels.
        # Populate controls only from explicit server capability values.
        levels = supports.get("reasoning_effort")
        if (isinstance(levels, list) and levels and all(isinstance(v, str) and v in _EFFORTS for v in levels)
                and (endpoint != "/v1/messages" or supports.get("adaptive_thinking") is True)):
            offered = tuple(v for v in _EFFORTS if v in levels)
            card.update(efforts=offered, thinking_levels={v: v for v in offered},
                        reasoning_levels={v: v for v in offered}, temperature=False)
        cards.append(card)
    return cards


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


class Catalog:
    def __init__(self, *, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._lock = asyncio.Lock()
        self._identity: str | None = None
        self._cards: dict[str, dict] = {}
        self._expires = 0.0
        self._generation = 0
        self.problem = "Refresh GitHub Copilot models after signing in."

    def clear(self, reason: str = "Refresh GitHub Copilot models after signing in.") -> None:
        self._generation += 1
        self._identity, self._cards, self._expires = None, {}, 0.0
        self.problem = reason

    def choices(self) -> list[dict]:
        return deepcopy(list(self._cards.values())) if self._clock() < self._expires else []

    def card(self, model: str, credential=None) -> dict:
        if credential is not None and identity(credential) != self._identity:
            self.clear("GitHub Copilot account changed. Refresh models.")
        if self._clock() >= self._expires or model not in self._cards:
            raise CatalogUnavailable(self.problem or "This GitHub Copilot model is no longer eligible. Refresh models.")
        return deepcopy(self._cards[model])

    async def refresh(self, credentials, *, force: bool = False, max_age: float = MAX_AGE) -> list[dict]:
        from .signin.copilot import COPILOT_HEADERS, COPILOT_API_VERSION, trusted_api_base
        try:
            credential = await credentials.current()
            account = identity(credential)
        except BaseException:
            self.clear()
            raise
        if account != self._identity:
            self.clear("Loading the signed-in GitHub Copilot account's models.")
            self._identity = account
        async with self._lock:
            # A queued refresh must not restore an account replaced during its wait.
            try:
                credential = await credentials.current()
            except BaseException:
                self.clear()
                raise
            if identity(credential) != account or self._identity != account:
                raise CatalogUnavailable("GitHub Copilot sign-in changed during model discovery. Refresh models.")
            if not force and self._clock() < self._expires:
                return self.choices()
            generation = self._generation
            self._cards, self._expires = {}, 0.0
            self.problem = "GitHub Copilot models are unavailable. Refresh models to retry."
            origin = trusted_api_base(credential.api_base)
            register(credential.access, credential.refresh)
            headers = {**COPILOT_HEADERS, "X-GitHub-Api-Version": COPILOT_API_VERSION,
                       "Authorization": f"Bearer {credential.access}", "Accept": "application/json",
                       "Accept-Encoding": "identity"}
            try:
                async with asyncio.timeout(REQUEST_TIMEOUT):
                    async with httpx.AsyncClient(timeout=httpx.Timeout(5), trust_env=False,
                            follow_redirects=False, transport=base.TRANSPORT) as client:
                        async with client.stream("GET", origin + "/models", headers=headers) as response:
                            if response.status_code != 200:
                                raise CatalogUnavailable(f"GitHub Copilot model discovery returned HTTP {response.status_code}. Refresh models to retry.")
                            if response.headers.get("content-encoding", "identity") != "identity":
                                raise CatalogUnavailable("GitHub Copilot returned an unsupported encoded catalog.")
                            content = bytearray()
                            async for chunk in response.aiter_bytes():
                                if len(content) + len(chunk) > MAX_BYTES:
                                    raise CatalogUnavailable("GitHub Copilot model catalog exceeds the response limit.")
                                content.extend(chunk)
                data = json.loads(content, object_pairs_hook=_object,
                                  parse_constant=lambda _: (_ for _ in ()).throw(ValueError("non-finite")))
                cards = parse_catalog(data, allow_policy_fallback=origin == "https://api.individual.githubcopilot.com")
                latest = await credentials.current()
                if generation != self._generation or identity(latest) != account:
                    raise CatalogUnavailable("GitHub Copilot sign-in changed during model discovery. Refresh models.")
                self._cards = {card["id"]: card for card in cards}
                self._expires = self._clock() + min(MAX_AGE, max(0.0, float(max_age)))
                self.problem = "" if cards else "No eligible GitHub Copilot models support Dream's tools and HTTP streaming."
                return self.choices()
            except asyncio.CancelledError:
                if self._generation == generation:
                    self.clear("GitHub Copilot model discovery was cancelled. Refresh models to retry.")
                raise
            except (ValueError, httpx.HTTPError, TimeoutError, SignedOut) as exc:
                if self._generation == generation:
                    self.clear(str(exc) if isinstance(exc, CatalogUnavailable) else "GitHub Copilot model discovery failed. Refresh models to retry.")
                if isinstance(exc, SignedOut):
                    raise
                raise CatalogUnavailable(self.problem) from None


catalog = Catalog()
