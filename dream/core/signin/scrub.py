"""The sign-in tokens this process has held, and their removal from text that leaves the process (plan D8, review I12).

Every access and refresh token a Credentials object reads, writes or adopts is registered here; Q2 passes tool
results through scrub() before they reach the model, the events log or memory. Nothing here is persisted."""
from __future__ import annotations

MIN_LENGTH = 16                       # shorter strings are too likely to be ordinary words
REPLACEMENT = "[sign-in token removed]"
_SECRETS: set[str] = set()


def register(*values: object) -> None:
    """Remember each string of MIN_LENGTH or more characters; anything else is ignored."""
    for value in values:
        if isinstance(value, str) and len(value) >= MIN_LENGTH:
            _SECRETS.add(value)


def secrets() -> frozenset[str]:
    return frozenset(_SECRETS)


def scrub(text: str) -> str:
    """`text` with every registered token replaced by REPLACEMENT (longest first, so no token survives inside a longer one)."""
    if not _SECRETS or not isinstance(text, str):
        return text
    for secret in sorted(_SECRETS, key=len, reverse=True):
        text = text.replace(secret, REPLACEMENT)
    return text


def clear() -> None:
    _SECRETS.clear()
