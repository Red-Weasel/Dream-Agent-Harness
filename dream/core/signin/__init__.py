"""Subscription sign-in flows and provider names.

Claude, ChatGPT, Grok, Gemini and GitHub Copilot use Dream's own OAuth flows. Tokens live in the system
keyring and are refreshed through credentials.py. Flow registration describes
implemented protocols; local tests do not establish live account acceptance.
"""
from __future__ import annotations

from typing import Callable

from .oauth import Flow
from .openai import ChatGPTFlow
from .claude import ClaudeFlow
from .xai import XaiFlow
from .antigravity import AntigravityFlow
from .copilot import CopilotFlow

LABELS = {"anthropic": "Claude", "codex": "ChatGPT", "grok": "Grok", "gemini": "Gemini", "copilot": "GitHub Copilot"}
FLOWS: dict[str, Callable[[], Flow]] = {"anthropic": ClaudeFlow, "codex": ChatGPTFlow, "grok": XaiFlow, "gemini": AntigravityFlow,
                                    "copilot": CopilotFlow}
UNKNOWN = "Unknown provider."
_ALIASES = {"claude": "anthropic", "anthropic": "anthropic", "chatgpt": "codex", "codex": "codex", "grok": "grok",
            "xai": "grok", "gemini": "gemini", "google": "gemini", "agy": "gemini", "antigravity": "gemini",
            "copilot": "copilot", "github-copilot": "copilot", "github copilot": "copilot"}
_MAX_NAME = 32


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
    label = LABELS.get(provider) if isinstance(provider, str) else None
    return f"{label} sign-in is not available yet." if label else UNKNOWN


def flow_for(provider: str) -> Flow:
    make = FLOWS.get(provider) if isinstance(provider, str) else None
    if make is None:
        raise ValueError(unavailable_message(provider))
    return make()
