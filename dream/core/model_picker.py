"""One authenticated picker protocol; discovery never runs a model generation."""
from __future__ import annotations

import asyncio

NATIVE = frozenset({'anthropic', 'codex', 'grok', 'antigravity', 'machx'})
SHARED = NATIVE | {'openai', 'xai', 'copilot'}


async def discover(provider, transport, *, force=False):
    if provider == 'gemini':
        provider = 'antigravity'
    if not isinstance(provider, str) or transport not in ('native', 'shared'):
        raise ValueError('Choose an exact provider and native or shared transport.')
    if type(force) is not bool:
        raise ValueError('Model refresh must be explicit.')
    if provider not in (NATIVE if transport == 'native' else SHARED):
        raise ValueError('Model discovery is unavailable for this provider and transport.')
    if provider == 'machx':
        result = await _local_models(transport)
    elif transport == 'native':
        from .native_model_catalog import discover_native_models
        result = await discover_native_models(provider, force=force)
    else:
        from .account_model_catalog import discover as discover_account
        result = await discover_account(provider, force=force)
    # Never let one service's identity or shape silently cross a picker boundary.
    if (not isinstance(result, dict) or result.get('provider') != provider
            or result.get('transport') != transport or not isinstance(result.get('models'), list)):
        raise ValueError('Provider returned an invalid model catalog.')
    if provider != 'machx' and result.get('state') in ('ready', 'cached') and result['models']:
        _remember(provider, transport, result['models'])
    # DREAM-439 (owner, 2026-11-14: [feedback]):
    # when the provider's own list cannot be read (signed out, offline, empty), Dream's known list for that provider
    # rides along as `fallback`, marked as suggestions. `state` and `models` stay the provider's observation
    # (DREAM-423); the picker shows the fallback only when it has no observed models.
    if provider != 'machx' and (result.get('state') not in ('ready', 'cached') or not result['models']):
        fallback = known_models(provider, transport)
        if fallback:
            result = {**result, 'fallback': fallback}
    return result


_SEEN_FILE = 'model_lists_seen.json'


def _seen_path():
    from .. import config
    return config.DATA_DIR / _SEEN_FILE


_SEEN_CACHE = {}        # DREAM-676: the parsed lists file, until the file changes (a size lookup read it every time)


def _read_seen():
    import json
    path = _seen_path()
    try:
        info = path.stat()
        stamp = (str(path), info.st_mtime_ns, info.st_size, info.st_ino)
        if _SEEN_CACHE.get('stamp') != stamp:
            data = json.loads(path.read_text())
            _SEEN_CACHE.update(stamp=stamp, data=data if isinstance(data, dict) else {})
    except (OSError, ValueError):
        _SEEN_CACHE.clear()
        return {}
    return dict(_SEEN_CACHE['data'])       # a copy: a caller may add to it before writing the file back


def _clean(rows, limit=200):
    """Model IDs, labels and effort names only: nothing account-specific is kept."""
    keep, seen = [], set()
    for row in rows[:limit] if isinstance(rows, list) else []:
        ident = row.get('id') if isinstance(row, dict) else None
        if (not isinstance(ident, str) or not ident or len(ident) > 256 or not ident.isprintable()
                or ident == '__custom__' or ident in seen or row.get('catalog_source') in (None, '', 'bundled')):
            continue
        seen.add(ident)
        label = row.get('label')
        label = label if isinstance(label, str) and label and label.isprintable() else ident
        item = {'id': ident, 'label': label[:120],
                'efforts': [level for level in row.get('efforts') or [] if isinstance(level, str)][:12]}
        window = row.get('context_window')
        if type(window) is int and 2048 <= window <= 4_000_000:      # DREAM-663: the provider's listed size
            item['context_window'] = window
        keep.append(item)
    return keep


def listed_context(provider, model):
    """DREAM-663: (size, date) the provider's own list gave for `model` the last time Dream read it, else None."""
    if provider == 'gemini':
        provider = 'antigravity'
    if not isinstance(model, str) or not model:
        return None
    seen = _read_seen()
    for transport in ('shared', 'native'):
        entry = seen.get(f'{provider}/{transport}')
        for row in (entry.get('models') if isinstance(entry, dict) else None) or []:
            window = row.get('context_window') if isinstance(row, dict) and row.get('id') == model else None
            if type(window) is int and 2048 <= window <= 4_000_000:
                return window, entry.get('seen') if isinstance(entry.get('seen'), str) else ''
    return None


def _remember(provider, transport, rows):
    """DREAM-440 (owner, 2026-11-14: models should update themselves): the last list a provider actually
    returned becomes Dream's suggestion list for it, so suggestions follow the provider, not Dream's release."""
    keep = _clean(rows)
    if not keep:
        return
    from datetime import datetime, timezone
    import json
    from .run_state import atomic_write
    key, today = f'{provider}/{transport}', datetime.now(timezone.utc).date().isoformat()
    data = _read_seen()
    entry = data.get(key)
    if isinstance(entry, dict) and entry.get('models') == keep and entry.get('seen') == today:
        return
    data[key] = {'seen': today, 'models': keep}
    try:
        _seen_path().parent.mkdir(parents=True, exist_ok=True)
        atomic_write(_seen_path(), json.dumps(data, indent=1, sort_keys=True) + '\n')
    except OSError:
        pass


def known_models(provider, transport):
    """Suggestions when the provider's own list cannot be read: the last list it returned, else Dream's
    bundled list."""
    entry = _read_seen().get(f'{provider}/{transport}')
    if isinstance(entry, dict):
        rows = _clean([{**row, 'catalog_source': 'remembered'} for row in entry.get('models') or []
                       if isinstance(row, dict)])
        if rows:
            seen = entry.get('seen') if isinstance(entry.get('seen'), str) else ''
            return [{**row, 'catalog_source': 'remembered', 'seen': seen, 'suggested': True} for row in rows]
    try:
        if transport == 'shared':
            from .backends.direct import direct_model_choices
            rows = direct_model_choices(provider)
        else:
            from .model_catalog import model_choices
            rows = model_choices(provider)
    except Exception:
        return []
    known, seen = [], set()
    for row in rows if isinstance(rows, list) else []:
        ident = row.get('id') if isinstance(row, dict) else None
        if not isinstance(ident, str) or not ident or ident == '__custom__' or ident in seen:
            continue
        seen.add(ident)
        known.append({'id': ident, 'label': row.get('label') or ident,
                      'efforts': [level for level in row.get('efforts') or [] if isinstance(level, str)],
                      'catalog_source': 'bundled', 'suggested': True})
    return known


async def _local_models(transport):
    """Advertise running local models only; this never starts an engine."""
    from datetime import datetime, timezone
    import httpx
    from ..local.machx import BASE_URL
    result = {'provider': 'machx', 'transport': transport, 'state': 'unavailable',
              'models': [], 'error': 'No model catalog is available from the local server.',
              'checked_at': datetime.now(timezone.utc).isoformat()}
    try:
        async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
            async with client.stream('GET', BASE_URL + '/models') as response:
                if response.status_code != 200:
                    return result
                raw = bytearray()
                async for chunk in response.aiter_bytes():
                    raw.extend(chunk)
                    if len(raw) > 262144:
                        return result
        import json
        entries = json.loads(raw).get('data')
        if not isinstance(entries, list) or len(entries) > 256:
            return result
        seen = set()
        rows = []
        for entry in entries:
            identifier = entry.get('id') if isinstance(entry, dict) else None
            if (not isinstance(identifier, str) or not identifier or len(identifier) > 256
                    or not identifier.isprintable() or identifier in seen):
                return result
            seen.add(identifier)
            rows.append({'id': identifier, 'label': identifier, 'efforts': [],
                         'catalog_source': 'local_server', 'catalog_freshness': 'current',
                         'availability_checked': True, 'capability_status': 'unknown'})
        result.update(state='ready' if rows else 'empty', models=rows, error=None)
    except (OSError, ValueError, httpx.HTTPError):
        pass
    return result


async def respond(request):
    """Common handler body, called only after each server's capability check."""
    from starlette.responses import JSONResponse
    try:
        if request.method == 'POST':
            raw = bytearray()
            async for chunk in request.stream():
                raw.extend(chunk)
                if len(raw) > 4096:
                    raise ValueError('Model discovery request is too large.')
            import json
            data = json.loads(raw)
        else:
            data = dict(request.query_params)
            if any(len(request.query_params.getlist(key)) != 1 for key in data):
                raise ValueError('Choose one provider and one transport.')
        if not isinstance(data, dict) or set(data) != {'provider', 'transport'}:
            raise ValueError('Model discovery requires only provider and transport.')
        result = await discover(data['provider'], data['transport'], force=request.method == 'POST')
        return JSONResponse({'ok': True, 'result': result}, headers={'Cache-Control': 'no-store'})
    except asyncio.CancelledError:
        raise
    except (ValueError, TypeError):
        return JSONResponse({'error': 'Choose a supported provider and transport, then refresh models.'},
                            status_code=400, headers={'Cache-Control': 'no-store'})
