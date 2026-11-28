"""Offline preview and process-scoped overrides for the native agent chooser.

No credentials, models or persistent settings are changed. Both preview and launch
use the runtime profile resolver, including exact model bounds and inherited caps.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
import os

FIELDS = ('context_limit', 'output_tokens', 'max_run_tools', 'idle_timeout_s')


def validate(values):
    from ..core.profiles import _profile_name, _validate_overrides
    if not isinstance(values, dict) or set(values) - {*FIELDS, 'profile'}:
        raise ValueError('Invalid conversation limits.')
    values = dict(values)
    if 'profile' in values:
        _profile_name(values['profile'])
    _validate_overrides({key: value for key, value in values.items() if key != 'profile'})
    if any(value is None and key != 'idle_timeout_s' for key, value in values.items()):
        raise ValueError('Choose a positive limit or use recommendations.')
    return values


@contextmanager
def applied(values):
    """Only the already isolated preview/session process receives these overrides."""
    from .. import config
    from ..core.profiles import PROFILE_ENVS
    values = validate(values)
    env = {('DREAM_PROFILE' if key == 'profile' else PROFILE_ENVS[key][0]): str(value)
           for key, value in values.items()}
    previous = {key: os.environ.get(key) for key in env}
    output = config.MAX_OUTPUT_TOKENS
    try:
        os.environ.update(env)
        if 'output_tokens' in values:
            config.MAX_OUTPUT_TOKENS = values['output_tokens']
        yield
    finally:
        config.MAX_OUTPUT_TOKENS = output
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def preview(choice, workspace, values=None):
    from ..core import settings
    from ..core.profiles import PROFILES, resolve_profile, is_local
    from ..core.providers import get_provider
    from ..core.model_context import model_context
    from ..core.council_config import validate_model

    if not isinstance(choice, dict) or choice.get('kind') != 'provider':
        raise ValueError('Conversation limits are for a selected cloud agent.')
    provider = get_provider(choice['provider'])
    local_endpoint = is_local(provider)
    # Native startup uses Dream-owned shared transports for subscription accounts.
    if provider.key in {'anthropic', 'codex', 'grok', 'antigravity', 'copilot'}:
        provider = replace(provider, kind='openai', cli_cmd=None)
    from .. import config
    explicit_model = validate_model(choice.get('model') or '', allow_empty=True)
    model = explicit_model or (config.MODEL if provider.key in {'openai', 'xai'} else None) or provider.default_model
    if provider.key in {'anthropic', 'codex', 'grok', 'antigravity', 'copilot'}:
        from ..core.bench_calls import shared_model
        model = shared_model(provider.key, model)
    values = validate(values or {})
    previous_workspace = settings.workspace()
    try:
        settings.set_workspace(workspace)
        with applied(values):
            resolved = resolve_profile(provider, model=model)
            rows = settings.effective(provider=provider.key, model=model, strict=False)
            capacity = model_context(provider, model)
            context = resolved.window()
            output = rows['output.ceiling'].value
            cap = rows['overrides.context_limit']
            source = (f'{cap.source} cap {cap.value:,}; ' if cap.value else '')
            source += capacity['source'] if capacity else f'{resolved.name} profile fallback; model capacity unknown'
            if 'context_limit' in values:
                source = 'This conversation; ' + source
            fields = {
                'context_limit': {'value': context, 'source': source},
                'output_tokens': {'value': output, 'source': rows['output.ceiling'].source},
                'max_run_tools': {'value': resolved.max_run_tools, 'source': rows['overrides.max_run_tools'].source},
                'idle_timeout_s': {'value': resolved.idle_timeout_s, 'source': rows['overrides.idle_timeout_s'].source},
            }
            for key in values.keys() & fields.keys():
                if key != 'context_limit':
                    fields[key]['source'] = 'This conversation'
            base = PROFILES[resolved.name]
            # The owner's saved frontier defaults are this button's too (DREAM-779): it must not type the profile's
            # small output over them. A local endpoint has none.
            from ..core.profiles import read_settings
            frontier = {} if local_endpoint else read_settings().get('frontier', {})
            recommended = {'context_limit': (capacity['value'] if capacity
                                             else frontier.get('context_limit', base.assumed_context)),
                           'output_tokens': frontier.get('output_tokens', base.output_tokens),
                           'max_run_tools': base.max_run_tools,
                           'idle_timeout_s': base.idle_timeout_s if local_endpoint else None}
            return {'model': model, 'profile': rows['profile'].value, 'resolved_profile': resolved.name,
                    'profile_source': 'This conversation' if 'profile' in values else rows['profile'].source,
                    'fields': fields, 'recommended': recommended,
                    'note': ('Local endpoint: the loaded server context remains authoritative after connecting.'
                             if local_endpoint else
                             'Output is Dream\'s reservation for a reply. Codex manages its own output length.'
                             if provider.key == 'codex' else
                             'Reply length also depends on remaining context and the provider\'s limits.'),
                    'reference': capacity['reference'] if capacity else None}
    finally:
        settings.set_workspace(previous_workspace)
