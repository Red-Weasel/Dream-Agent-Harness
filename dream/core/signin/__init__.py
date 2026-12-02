"""Subscription sign-in flows and provider names.

Claude, ChatGPT, Grok and GitHub Copilot use Dream's own OAuth flows. Tokens live in the system
keyring and are refreshed through credentials.py. Flow registration describes
implemented protocols; local tests do not establish live account acceptance.

Gemini has no flow here (DREAM-834, the owner, 2026-12-02): it signs in inside Google's own Antigravity
program, which Dream runs. Dream holds no Google sign-in and sends Google nothing itself. The name stays in
LABELS and the aliases so a request for it is answered in plain words instead of "unknown".
"""
from __future__ import annotations

from typing import Callable

from .oauth import Flow
from .openai import ChatGPTFlow
from .claude import ClaudeFlow
from .xai import XaiFlow
from .copilot import CopilotFlow

LABELS = {"anthropic": "Claude", "codex": "ChatGPT", "grok": "Grok", "gemini": "Gemini", "copilot": "GitHub Copilot"}
FLOWS: dict[str, Callable[[], Flow]] = {"anthropic": ClaudeFlow, "codex": ChatGPTFlow, "grok": XaiFlow,
                                    "copilot": CopilotFlow}
UNKNOWN = "Unknown provider."
GOOGLE = "gemini"            # the name older versions kept a Google sign-in under
GOOGLE_MANAGED = "Gemini signs in inside Antigravity. Dream uses Antigravity's own program and keeps no Google sign-in."
_ALIASES = {"claude": "anthropic", "anthropic": "anthropic", "chatgpt": "codex", "codex": "codex", "grok": "grok",
            "xai": "grok", "gemini": "gemini", "google": "gemini", "agy": "gemini", "antigravity": "gemini",
            "copilot": "copilot", "github-copilot": "copilot", "github copilot": "copilot"}
_MAX_NAME = 32


class GoogleManaged(ValueError):
    """A Google sign-in was asked of Dream. The text is the fixed sentence, never anything from the request."""

    def __init__(self) -> None:
        super().__init__(GOOGLE_MANAGED)


def refuse_google(provider: object) -> None:
    """DREAM-834: no route in Dream starts, continues, refreshes or ends a Google sign-in."""
    if isinstance(provider, str) and provider == GOOGLE:
        raise GoogleManaged()


def forget_google(store=None) -> None:
    """DREAM-834: remove a Google sign-in an older version saved. The local entry is deleted and nothing else: it
    is not read, nothing is sent to Google, a locked or missing keyring is left as it is, and this never raises."""
    try:
        if store is None:
            from .store import default_store
            store = default_store()
        store.delete(GOOGLE)
    except Exception:
        pass


def resolve_provider(name: object) -> str:
    """The provider key for a name or alias, case-insensitive. Anything else is refused without echoing it."""
    if not isinstance(name, str) or len(name) > _MAX_NAME:
        raise ValueError(UNKNOWN)
    key = _ALIASES.get(name.strip().lower())
    if key is None:
        raise ValueError(UNKNOWN)
    return key


def unavailable_message(provider: object) -> str:
    """Why a provider key has no registered flow, without echoing unrecognized input."""
    if isinstance(provider, str) and provider == GOOGLE:
        return GOOGLE_MANAGED
    label = LABELS.get(provider) if isinstance(provider, str) else None
    return f"{label} sign-in is not available yet." if label else UNKNOWN


def flow_for(provider: str) -> Flow:
    refuse_google(provider)
    make = FLOWS.get(provider) if isinstance(provider, str) else None
    if make is None:
        raise ValueError(unavailable_message(provider))
    return make()
