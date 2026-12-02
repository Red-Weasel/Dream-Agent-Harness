"""Offline Council model suggestions, not account access or readiness checks.

Bundled choices reflect requested labels and conventional IDs, not verified
vendor availability, account access or installed CLI capabilities. Native
providers validate effort suggestions. Codex cache metadata narrows requested
efforts when a matching entry exists; missing entries remain suggestions.
Runtime only reads that cache; it never refreshes it or starts a provider.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re

_NATIVE = ['low', 'medium', 'high', 'xhigh', 'max']
_HTTP = ['medium', 'high', 'xhigh']  # Values Dream's existing HTTP adapter forwards.
_CACHE_TIMESTAMP = re.compile(
    r'[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}'
    r'(?:\.[0-9]+)?(?:[Zz]|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])'
)


def _choice(model: str, label: str, efforts: list[str]) -> dict:
    return dict(id=model, label=label, efforts=list(efforts),
                catalog_source='bundled', catalog_freshness='unknown',
                availability_checked=False)


def _cache_metadata(data: dict) -> dict:
    """A recent file is still a CLI snapshot, never a signed-in account check."""
    result = dict(catalog_source='installed_codex_cache', catalog_freshness='unknown',
                  availability_checked=False)
    fetched = data.get('fetched_at')
    if not isinstance(fetched, str) or len(fetched) > 64 or not _CACHE_TIMESTAMP.fullmatch(fetched):
        return result
    try:
        stamp = datetime.fromisoformat(fetched[:-1] + '+00:00' if fetched[-1] in 'Zz' else fetched)
        if stamp.tzinfo is None:
            return result
        stamp = stamp.astimezone(timezone.utc)
        age = (datetime.now(timezone.utc) - stamp).total_seconds()
    except (ValueError, OverflowError):
        return result
    if age < 0:
        return result
    result.update(catalog_fetched_at=stamp.isoformat(),
                  catalog_freshness='recent' if age <= 86400 else 'stale')
    return result


_CODEX = [
    _choice(model.lower(), model, _NATIVE) for model in (
        'GPT-6.1-Sol', 'GPT-6-Astra', 'GPT-6-Sol', 'GPT-6-Luna',
        'GPT-5.6-Sol', 'GPT-5.6-Terra', 'GPT-5.6-Luna')
]
_CATALOG = {
    'anthropic': [
        _choice('claude-' + label.lower().replace(' ', '-').replace('.', '-'), label, _NATIVE)
        if label != 'Haiku 4.5' else _choice('claude-haiku-4-5-20251001', label, _NATIVE)
        for label in ('Opus 5.5', 'Fable 5.2', 'Fable 5.1', 'Sonnet 5.5', 'Haiku 5.5', 'Haiku 4.5',
                      'Sonnet 5', 'Opus 5', 'Fable 5', 'Opus 4.8', 'Opus 4.7',
                      'Opus 4.6', 'Sonnet 4.6')
    ],
    'openai': [_choice(model, label, _HTTP) for model, label in (
        ('gpt-6-astra', 'GPT-6-Astra'), ('gpt-5.6-sol', 'GPT-5.6-Sol'),
        ('gpt-5.6-terra', 'GPT-5.6-Terra'), ('gpt-5.6-luna', 'GPT-5.6-Luna'))],
    'xai': [_choice('grok-4.6', 'Grok 4.6', _HTTP)],
    'grok': [_choice(model, label, _NATIVE[:4]) for model, label in (
        ('grok-4.7', 'Grok 4.7'), ('grok-4.7-fast', 'Grok 4.7 Fast'),
        ('grok-4.6', 'Grok 4.6'), ('grok-4.5', 'Grok 4.5'))],
    # DREAM-639: Gemini's own models only (shown until the live list arrives; that list is the account's truth).
    'antigravity': [
        _choice('gemini-4-neon-high', 'Gemini 4 Neon · High', []),
        _choice('gemini-4-neon-medium', 'Gemini 4 Neon · Medium', []),
        _choice('gemini-4-neon-low', 'Gemini 4 Neon · Low', []),
        _choice('gemini-4-hydrogen-high', 'Gemini 4 Hydrogen · High', []),
        _choice('gemini-4-hydrogen-medium', 'Gemini 4 Hydrogen · Medium', []),
        _choice('gemini-4-hydrogen-low', 'Gemini 4 Hydrogen · Low', []),
        _choice('gemini-3.8-flash-high', 'Gemini-3.8-Flash · High', []),
        _choice('gemini-3.8-flash-medium', 'Gemini-3.8-Flash · Medium', []),
        _choice('gemini-3.8-flash-low', 'Gemini-3.8-Flash · Low', []),
    ],
    'gemini': [
        _choice('gemini-3.5-flash-lite', 'Gemini-3.5-Flash-Lite', ['off', 'on']),
        _choice('gemini-3.8-flash', 'Gemini-3.8-Flash', ['off', 'on']),
        _choice('gemini-3.1-pro-preview', 'Gemini-3.1 Pro', ['off', 'on']),
    ],
}


def _safe_text(value: object) -> bool:
    return (isinstance(value, str) and bool(value.strip()) and len(value) <= 256
            and all(ord(c) >= 32 and ord(c) != 127
                    and not 0xD800 <= ord(c) <= 0xDFFF for c in value))


def codex_context(entry) -> int | None:
    """The most context the installed Codex catalog allows this model.

    An entry carries two sizes. `context_window` is the size Codex starts a model with unless it is told otherwise
    (272,000 for most); `max_context_window` is the most it accepts when a larger one is asked for, and Codex clamps
    a request to it. DREAM-825: Dream read the first as the model's limit, so the owner's saved 1,000,000 opened
    GPT-6.2 Astra at 272,000 where the catalog allows 872,000 (2026-12-01)."""
    def size(value):
        return value if type(value) is int and 2048 <= value <= 2_000_000 else None
    usual, most = size(entry.get('context_window')), size(entry.get('max_context_window'))
    return max(usual, most) if usual is not None and most is not None else most if usual is None else usual


def _cached_codex() -> list[dict]:
    home = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex')
    try:
        # Bound reads of local metadata, including malformed caches.
        with (home / 'models_cache.json').open('rb') as stream:
            raw = stream.read(2_000_001)
        if len(raw) > 2_000_000:
            return []
        data = json.loads(raw)
    except (OSError, ValueError, RecursionError):
        return []
    models = data.get('models') if isinstance(data, dict) else None
    if not isinstance(models, list):
        return []
    choices = {}
    for model in models:
        if not isinstance(model, dict):
            continue
        slug = model.get('slug')
        # Requested labels stay visible, but matching capability metadata is
        # authoritative even when the CLI hides that entry from its own picker.
        if model.get('visibility') != 'list' and not any(choice['id'] == slug for choice in _CODEX):
            continue
        if not _safe_text(slug) or slug in choices:
            continue
        label = model.get('display_name')
        levels = model.get('supported_reasoning_levels', [])
        levels = levels if isinstance(levels, list) else []
        efforts = [level for level in [*_NATIVE, 'ultra'] if any(
            isinstance(item, dict) and item.get('effort') == level for item in levels)]
        choices[slug] = _choice(slug, label if _safe_text(label) else slug, efforts)
        choices[slug].update(_cache_metadata(data))
        context=codex_context(model)
        if context is not None:
            choices[slug]['context_window']=context
            choices[slug]['context_source']='Installed Codex model catalog'
    return list(choices.values())


def model_choices(provider: str) -> list[dict]:
    """Known models only; callers preserve custom and previously saved IDs."""
    if provider == 'codex':
        cached = {choice['id']: choice for choice in _cached_codex()}
        choices = deepcopy(_CODEX)
        for choice in choices:
            known = cached.pop(choice['id'], None)
            if known is not None:
                choice['efforts'] = list(known['efforts'])
                for field in ('context_window', 'context_source', 'catalog_source',
                              'catalog_freshness', 'catalog_fetched_at', 'availability_checked'):
                    if field in known:
                        choice[field]=known[field]
        return choices + list(cached.values())
    return deepcopy(_CATALOG.get(provider, []))


def encoded_antigravity_effort(model: str | None) -> str | None:
    """The installed CLI selects Gemini thinking through its variant ID."""
    match = re.fullmatch(r'gemini-[A-Za-z0-9.-]+-(low|medium|high|xhigh)', model) if isinstance(model, str) else None
    return match.group(1) if match else None


def model_efforts(provider: str, model: str | None) -> list[str] | None:
    """None means unknown; an empty list means no supported effort control."""
    if provider == 'antigravity' and encoded_antigravity_effort(model):
        return []
    if model:
        for choice in model_choices(provider):
            if choice['id'] == model:
                return choice['efforts']
    return None
