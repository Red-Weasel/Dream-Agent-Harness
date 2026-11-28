"""Bounded, read-only summaries of observed extension counters.

No conversation contents or failure causes are inferred from cumulative counters.
Parent plugin/MCP/module observations are not summed twice with their tools.
"""
from __future__ import annotations

COUNT_KEYS = ('attempted', 'completed', 'failed', 'cancelled', 'blocked', 'opened', 'file_read', 'started')
MAX_ROWS = 1000


def summarize(catalog: dict, usage: dict | None = None) -> dict:
    entries = {r['id']: r for r in catalog.get('extensions', []) if isinstance(r, dict) and isinstance(r.get('id'), str)}
    for identifier, observation in (usage or {}).items():
        if identifier not in entries:
            entries[identifier] = dict(id=identifier, name=identifier.split(':', 1)[-1],
                kind=identifier.split(':', 1)[0], enabled=False, usage={'state': 'observed', **observation})
    rows = []
    for identifier, item in sorted(entries.items())[:MAX_ROWS]:
        observed = item.get('usage') or {}
        raw = observed.get('counts') or {}
        counts = {key: raw[key] if type(raw.get(key)) is int and raw[key] >= 0 else 0 for key in COUNT_KEYS}
        attempted, completed, failed = (counts[k] for k in ('attempted', 'completed', 'failed'))
        unconfirmed = max(0, attempted - completed - failed - counts['cancelled'] - counts['blocked'])
        rate = failed / (completed + failed) if completed + failed else None
        severity, reason = 'none', ''
        if failed >= 10 and rate is not None and rate >= .5:
            severity, reason = 'critical', 'At least 10 confirmed errors and at least 50% of completed/error outcomes failed.'
        elif failed >= 3 and rate is not None and rate >= .2:
            severity, reason = 'warning', 'Repeated confirmed errors exceed 20% of completed/error outcomes.'
        elif failed or unconfirmed:
            severity, reason = 'info', 'Inspect confirmed errors or attempts with no recorded terminal outcome.'
        rows.append(dict(id=identifier, name=str(item.get('name', identifier))[:240], kind=item.get('kind'),
            enabled=item.get('enabled') is True, counts=counts, unconfirmed=unconfirmed,
            history=observed.get('state', 'not_observed'), failure_rate=rate, severity=severity, reason=reason,
            last_observed_at=observed.get('last_observed_at')))
    owners = {r.get('owner') for r in entries.values() if r.get('owner')}
    tools = [r for r in rows if r['kind'] == 'tool' and r['id'] not in owners
             and not r['id'].startswith(('tool:custom/', 'tool:plugin/'))
             and entries[r['id']].get('provenance') != 'python-tool-module']
    totals = {k: sum(r['counts'][k] for r in tools) for k in ('attempted', 'completed', 'failed', 'cancelled', 'blocked')}
    totals.update(unconfirmed=sum(r['unconfirmed'] for r in tools),
        observed=sum(r['history'] == 'observed' for r in rows),
        not_observed=sum(r['history'] == 'not_observed' for r in rows),
        critical=sum(r['severity'] == 'critical' for r in tools))
    return dict(version=1, rows=rows, totals=totals,
        top_used=sorted([r for r in rows if any(r['counts'].values())],
            key=lambda r: (r['counts']['attempted'], r['counts']['opened'] + r['counts']['file_read']), reverse=True)[:20],
        high_failures=sorted([r for r in rows if r['counts']['failed']], key=lambda r:r['counts']['failed'], reverse=True)[:20],
        never_observed=[r for r in rows if r['history'] == 'not_observed'][:20],
        warnings=catalog.get('warnings', [])[:20], truncated=len(entries) > MAX_ROWS,
        summary_basis='Leaf tool observations; parent plugin, MCP and module counters are excluded from execution totals.',
        limitations=['Cumulative observed counters, not a recent time window or proof of task quality.',
            'Confirmed failures record exceptions or error-marked results. Historical failure reasons are unavailable.',
            'Unconfirmed means no matching terminal counter, not a confirmed failure.',
            'No history means not observed by Dream, not never used elsewhere.',
            'Empty successful searches are not failures. Existing error counters cannot establish whether missing memory caused an error.'])


def status() -> dict:
    from .. import extensions
    catalog = extensions.status()
    try:
        observed = extensions.settings()['usage']
    except extensions.SettingsError:
        observed = {}
    return summarize(catalog, observed)
