"""Offline model context defaults with explicit source provenance.

A catalog/default is not an account entitlement or a measured server limit.
Unknown models retain their profile fallback; local endpoints use loaded metadata.
"""
from __future__ import annotations

from .providers import Provider

_OPENAI = 'https://developers.openai.com/api/docs/models/gpt-6.1-sol'
_CLAUDE = 'https://platform.claude.com/docs/en/build-with-claude/context-windows'
_GEMINI = 'https://ai.google.dev/gemini-api/docs/models/'
_GROK = 'https://docs.x.ai/developers/models/'
# DREAM-662: the provider's own list (Antigravity fetchAvailableModels, maxTokens), read 2026-11-19
_GEMINI_LIST = 'Antigravity model list (maxTokens)'
_CLAUDE_MILLION = {
    'claude-opus-5-5', 'claude-opus-5', 'claude-fable-5-2', 'claude-fable-5-1', 'claude-fable-5', 'claude-haiku-5-5',
    'claude-sonnet-5-5', 'claude-sonnet-5', 'claude-opus-4-8', 'claude-opus-4-7',
    'claude-opus-4-6', 'claude-sonnet-4-6',
}


def model_context(provider: Provider, model: str | None) -> dict | None:
    """A model-specific default, never inferred from an unknown model's name."""
    from .profiles import is_local
    if not isinstance(model, str) or not model or is_local(provider):
        return None
    key=provider.key
    if key == 'codex':
        from .model_catalog import _cached_codex
        entry=next((entry for entry in _cached_codex() if entry['id']==model), None)
        if entry is not None and 'context_window' in entry:
            return {'value':entry['context_window'],'source':'Installed Codex model catalog',
                    'kind':'catalog','reference':'models_cache.json'}
        # DREAM-676: not in the installed CLI's own cache: the provider's list, below, may still have it
    value=reference=None
    if key=='openai' and model=='gpt-6.1-sol':
        value,reference=1050000,_OPENAI
    elif key=='anthropic':
        if model in _CLAUDE_MILLION:
            value,reference=1000000,_CLAUDE
        elif model in {'claude-haiku-4-5','claude-haiku-4-5-20251001'}:
            value,reference=200000,_CLAUDE
    elif key in {'grok','xai'} and model in {'grok-4.7','grok-4.7-fast','grok-4.6'}:
        value,reference=500000,_GROK+model.removesuffix('-fast')
    elif key in {'gemini','antigravity'}:
        base=model
        for suffix in ('-tiered-xhigh','-tiered-high','-xhigh','-high','-medium','-low'):
            if base.endswith(suffix):
                base=base[:-len(suffix)]
                break
        if base in {'gemini-3.8-flash','gemini-3.1-pro','gemini-3.1-pro-preview','gemini-3.5-flash-lite'}:
            value,reference=1048576,_GEMINI+base
        elif base in {'gemini-4-neon','gemini-4-hydrogen','gemini-4-argon'}:
            value,reference=1048576,_GEMINI_LIST
    if value is None:
        # DREAM-663: nothing in the table above. Use the size the provider's own list gave for this exact model
        # the last time Dream read it; a model nobody has listed still gets nothing (never a size from a name).
        try:
            from .model_picker import listed_context
            listed = listed_context(key, model)
        except Exception:
            listed = None
        if listed is None:
            return None
        return {'value': listed[0], 'source': "Provider's model list", 'kind': 'catalog',
                'reference': 'listed ' + listed[1] if listed[1] else 'listed by the provider'}
    return {'value':value,'source':'Documented model context default','kind':'documented','reference':reference}
