"""Which model a conversation runs on: the name Dream asked for, and the name the provider says answered (DREAM-640).

The owner, 2026-11-19: [feedback]
Every backend keeps the last model a provider's own answer named for the conversation's requests (`reported_model`)
with the requested name it was said for (`reported_for`). This module is the one place that reads the pair.
"""
from __future__ import annotations

from typing import Any


def usable(said: Any) -> str | None:
    """A provider-reported model name worth keeping: printable text of sensible length, not a placeholder."""
    if not isinstance(said, str):
        return None
    said = said.strip()
    if not said or len(said) > 200 or not said.isprintable() or said.startswith("<"):
        return None
    return said


def agrees(requested: Any, reported: Any) -> bool | None:
    """Whether two names mean the same model. Providers add a date, a version or an effort level to a name, or a
    path in front of it; one being the other with such an addition is agreement. None when either is unknown."""
    if not isinstance(requested, str) or not requested or not isinstance(reported, str) or not reported:
        return None
    a, b = requested.casefold().rsplit("/", 1)[-1], reported.casefold().rsplit("/", 1)[-1]
    return a == b or a.startswith(b) or b.startswith(a)


def identity(requested: Any, reported: Any, reported_for: Any) -> dict:
    """{requested, reported, agrees}. `reported` is None until an answer named a model for the name now requested
    (after a model change the earlier report says nothing about the new model)."""
    reported = reported if reported and reported_for == requested else None
    return {"requested": requested, "reported": reported, "agrees": agrees(requested, reported)}
