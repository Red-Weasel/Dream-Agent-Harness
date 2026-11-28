"""Deterministic, read-only prompt and workflow diagnostics (DREAM-339).

Use captured prompt provenance, the existing bounded HTTP journal and private
runtime metadata. Never rebuild a prompt, discover/import extensions, execute a
hook/tool, load a tokenizer/model or contact a provider. Reports contain counts
and redacted duplicate guidance, never conversation or tool-argument contents.
"""
from __future__ import annotations

from collections import Counter
import hashlib
from itertools import islice
import json
import math
import os
from pathlib import Path
import re
import stat
import sqlite3
import sys

from . import context_inspection
from .context_budget import estimate
from ..projects.workspace import _directory

MAX_FILES = 32
MAX_FILE_BYTES = 512_000
MAX_LOG_BYTES = 4_000_000
MAX_LINE_BYTES = 64_000
MAX_PROMPT_CHARS = 1_200_000
MAX_ROWS = 2048
MAX_MATCHES = 40
_ID = re.compile(r'[A-Za-z0-9_-]{1,128}\Z')


def _label(value, limit=128):
    if not isinstance(value, str):
        return ''
    text = ''.join(c if c.isprintable() else ' ' for c in value[:limit])
    return re.sub(r'(?<!\w)/(?:[^\s,;]+)', '[path]', context_inspection.redact(text))


def _number(value):
    return value if type(value) in (int, float) and 0 <= value <= 10**15 and math.isfinite(value) else None


def _prompt(engine):
    prompt = getattr(engine, '_assembled_system_prompt', None)
    layers = []
    cut = False
    if isinstance(prompt, str):
        spans = context_inspection.spans_of(prompt)
        for start, end, source, detail in spans[:MAX_ROWS]:
            if start >= MAX_PROMPT_CHARS:
                cut = True
                break
            text = prompt[start:min(end, MAX_PROMPT_CHARS)]
            cut |= end > MAX_PROMPT_CHARS
            layers.append(dict(source=_label(source), file=_label((detail or {}).get('file')) or None,
                               chars=len(text), tokens_estimated=estimate(text), truncated=end > MAX_PROMPT_CHARS))
        cut |= len(spans) > MAX_ROWS
    latest = None
    for entry in context_inspection.JOURNAL.list(getattr(engine, 'session_id', '')):
        if entry.get('recipient') != 'lead':
            continue
        record = context_inspection.JOURNAL.get(engine.session_id, entry['request_id'])
        if record is None:
            continue
        latest = dict(request_id=entry['request_id'], model=_label(record.get('model')),
                      provider=_label(record.get('provider')), created_at=record.get('created_at'),
                      provider_prompt_tokens=record.get('usage', {}).get('prompt_tokens'),
                      tokenizer_method=_label(record.get('tokenizer', {}).get('method')) or None,
                      layers=[dict(source=_label(c.get('source')), kind=_label(c.get('kind')),
                                   chars=c.get('chars'), bytes=c.get('bytes'),
                                   tokens_text_count=c.get('tokens'),
                                   tokens_estimated=math.ceil(c['bytes'] / 3.5) if type(c.get('bytes')) is int else None,
                                   tokens_reason=_label(c.get('tokens_reason')) or None)
                              for c in record.get('components', [])[:MAX_ROWS]],
                      tools_text_tokens=record.get('tools', {}).get('tokens'),
                      tools_tokens_estimated=math.ceil(record['tools']['bytes'] / 3.5)
                          if type(record.get('tools', {}).get('bytes')) is int else None,
                      tools_tokens_reason=_label(record.get('tools', {}).get('tokens_reason')) or None,
                      complete=record.get('request', {}).get('complete') is True,
                      reductions=record.get('reduced', []))
        break
    return dict(state='captured' if isinstance(prompt, str) else 'not_captured', layers=layers,
                total_tokens_estimated=sum(x['tokens_estimated'] for x in layers) if layers else None,
                truncated=cut, latest_request=latest,
                estimate_method='ceil(UTF-8 bytes / 3.5) per captured layer; approximate text size, not billing.',
                limitations=['Captured assembly can differ from the most recent outgoing request after compaction.',
                    'Request text counts are retained observations, not newly tokenized. They exclude chat-template/image overhead and are not additive.',
                    'Provider usage is a whole-request total, never apportioned to layers. SDK/CLI-owned context is not visible.'])


def _log_events(engine, workspace, coverage):
    session_id = getattr(engine, 'session_id', '')
    ids = [session_id] if isinstance(session_id, str) and _ID.fullmatch(session_id) else []
    store = getattr(engine, 'store', None)
    if store is not None:
        try:
            from ..memory.project import project_key
            recent = store.recent_sessions(MAX_FILES, scope=(project_key(workspace),))
            coverage['scope'] = 'current_workspace_recent_sessions'
            for row in islice(recent, MAX_FILES):
                identifier = row.get('id') if isinstance(row, dict) else None
                if isinstance(identifier, str) and _ID.fullmatch(identifier) and identifier not in ids:
                    ids.append(identifier)
            coverage['session_limit_reached'] = len(ids) > MAX_FILES or len(recent) >= MAX_FILES
        except (OSError, ValueError, RuntimeError, AttributeError, sqlite3.Error):
            coverage['history_unavailable'] = True
    coverage['sessions_selected'] = min(MAX_FILES, len(ids))
    root = getattr(engine, 'log_dir', None)
    if root is None:
        coverage['logs_unavailable'] = True
        return
    remaining = MAX_LOG_BYTES
    try:
        with _directory(Path(root) / 'runtime') as directory:
            for identifier in ids[:MAX_FILES]:
                if remaining <= 0:
                    coverage['byte_limit_reached'] = True
                    break
                try:
                    fd = os.open(identifier + '.jsonl', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                    with os.fdopen(fd, 'rb') as f:
                        info = os.fstat(f.fileno())
                        if not stat.S_ISREG(info.st_mode):
                            raise OSError('not a regular log')
                        limit = min(MAX_FILE_BYTES, remaining)
                        offset = max(0, info.st_size - limit)
                        if offset:
                            coverage['truncated_files'] += 1
                            f.seek(offset)
                        raw = f.read(limit)
                    coverage['files_read'] += 1
                    remaining -= len(raw)
                    coverage['bytes_read'] += len(raw)
                    # A tail may start inside JSON. An in-progress final write is not a full event.
                    if offset:
                        raw = raw.partition(b'\n')[2]
                    lines = raw.splitlines(keepends=True)
                    for line in lines:
                        if len(line) > MAX_LINE_BYTES:
                            coverage['oversized_lines'] += 1
                            continue
                        if not line.endswith(b'\n'):
                            coverage['partial_lines'] += 1
                            continue
                        try:
                            event = json.loads(line)
                        except (ValueError, UnicodeError, RecursionError):
                            coverage['malformed_lines'] += 1
                            continue
                        if not isinstance(event, dict) or event.get('session') != identifier:
                            coverage['unmatched_lines'] += 1
                            continue
                        coverage['events_read'] += 1
                        ts = _number(event.get('ts'))
                        if ts is not None:
                            first, last = coverage['first_event_at'], coverage['last_event_at']
                            coverage['first_event_at'] = min(first, ts) if first is not None else ts
                            coverage['last_event_at'] = max(last, ts) if last is not None else ts
                        yield event
                except FileNotFoundError:
                    coverage['missing_files'] += 1
                except (OSError, ValueError):
                    coverage['unreadable_files'] += 1
    except (OSError, ValueError):
        coverage['logs_unavailable'] = True


def _observations(engine, workspace):
    coverage = dict(scope='current_session', sessions_selected=0, files_read=0, bytes_read=0,
                    events_read=0, first_event_at=None, last_event_at=None, missing_files=0,
                    unreadable_files=0, truncated_files=0, oversized_lines=0, malformed_lines=0,
                    partial_lines=0, unmatched_lines=0, logs_unavailable=False, history_unavailable=False,
                    session_limit_reached=False, byte_limit_reached=False, observations_omitted=0,
                    max_files=MAX_FILES, max_bytes=MAX_LOG_BYTES, max_file_bytes=MAX_FILE_BYTES)
    observed, hooks = Counter(), {}
    guidance_events = skill_tools = 0
    for event in _log_events(engine, workspace, coverage):
        if event.get('event') == 'task_guidance' and isinstance(event.get('skills'), list):
            guidance_events += 1
            for name in event['skills'][:MAX_ROWS]:
                if isinstance(name, str):
                    name = _label(name)
                    if name in observed or len(observed) < MAX_ROWS:
                        observed[name] += 1
                    else:
                        coverage['observations_omitted'] += 1
        elif event.get('event') == 'tool_started' and event.get('tool') in {'skill_open', 'skill_load'}:
            skill_tools += 1  # runtime logs deliberately omit arguments, so no attribution is possible
        elif event.get('event') == 'hook':
            identifier = _label(event.get('id')) or 'unknown'
            if identifier not in hooks and len(hooks) >= MAX_ROWS:
                coverage['observations_omitted'] += 1
                continue
            row = hooks.setdefault(identifier, dict(id=identifier, observations=0, timed_count=0,
                unknown_duration_count=0, total_duration_s=0.0, max_duration_s=None, statuses={}))
            row['observations'] += 1
            status = _label(event.get('status'), 64) or 'unknown'
            if status not in row['statuses'] and len(row['statuses']) >= 32:
                status = 'other'
            row['statuses'][status] = row['statuses'].get(status, 0) + 1
            duration = _number(event.get('duration_s'))
            if duration is None or duration > 86400:
                row['unknown_duration_count'] += 1
            else:
                row['timed_count'] += 1
                row['total_duration_s'] += duration
                row['max_duration_s'] = max(row['max_duration_s'] or 0, duration)
    # Read existing metadata only. inventory()/installed() would discover plugin roots if cold.
    cached = sys.modules.get('dream.tools.installed_skill_tools')
    inventory = getattr(cached, '_CACHE', None)
    bot = getattr(engine, 'bot', None)
    if bot is not None:
        inventory = getattr(getattr(engine, '_tool_context', None), 'bot_skills', None)
    selection = getattr(engine, 'skill_selection', None)
    selected = set(islice(getattr(selection, 'names', ()) or (), MAX_ROWS))
    names = {_label(s.name) for s in islice(inventory or (), MAX_ROWS) if isinstance(getattr(s, 'name', None), str)}
    names.update(_label(n) for n in selected if isinstance(n, str))
    names.update(observed)
    rows = [dict(name=n, selected=n.casefold() in selected, guidance_activations=observed[n],
                 state='observed' if observed[n] else 'not_observed') for n in sorted(names)[:MAX_ROWS]]
    skill = dict(catalog_state='captured' if inventory is not None else 'selection_only' if selected else 'unavailable',
                 history_state='observed' if guidance_events or skill_tools else 'no_activity_observed',
                 rows=rows, never_observed=[r['name'] for r in rows if not r['guidance_activations']],
                 guidance_events=guidance_events, unattributed_skill_tool_calls=skill_tools,
                 truncated=len(names) > MAX_ROWS or len(inventory or ()) > MAX_ROWS,
                 note='Not observed means no task-guidance activation in these retained workspace logs. Skill reads through other tools/providers are not attributed; this is not proof of never being used.')
    hook_rows = sorted(hooks.values(), key=lambda x: x['total_duration_s'], reverse=True)
    for row in hook_rows:
        row['mean_duration_s'] = row['total_duration_s'] / row['timed_count'] if row['timed_count'] else None
        if not row['timed_count']:
            row['total_duration_s'] = None
    timed = sum(r['timed_count'] for r in hook_rows)
    return skill, dict(state='observed' if hooks else 'not_observed', rows=hook_rows,
                       timed_count=timed, total_duration_s=sum(r['total_duration_s'] or 0 for r in hook_rows) if timed else None,
                       note='Observed Dream hook durations only. No hook is run by checkup; missing timing is unknown. Native provider hooks and cancelled hooks without a completed runtime record are not covered.'), coverage


def _duplicates(engine):
    prompt = getattr(engine, '_assembled_system_prompt', '')
    prompt = prompt if isinstance(prompt, str) else ''
    base = ''.join(prompt[s:min(e, MAX_PROMPT_CHARS)] for s, e, source, _ in context_inspection.spans_of(prompt)
                   if source == 'base' and s < MAX_PROMPT_CHARS)
    fragments = re.split(r'\n+|(?<=[.!?])\s+', base)
    normalized = {' '.join(fragment.split()).strip() for fragment in fragments}
    tools = getattr(engine, '_session_tools', {})
    tools = tools if isinstance(tools, dict) else {}
    matches, seen = [], set()
    remaining, count = MAX_PROMPT_CHARS, 0
    truncated = len(prompt) > MAX_PROMPT_CHARS or len(tools) > MAX_ROWS
    for name, tool in islice(tools.items(), MAX_ROWS):
        description = getattr(tool, 'description', '')
        if not isinstance(description, str):
            continue
        text = description[:min(remaining, 32_000)]
        remaining -= len(text)
        truncated |= len(text) < len(description)
        count += 1
        # Whole lines and sentences only; whitespace normalization is the only equivalence.
        for fragment in re.split(r'\n+|(?<=[.!?])\s+', text)[:512]:
            fragment = ' '.join(fragment.split()).strip()
            if len(fragment) < 40 or fragment not in normalized:
                continue
            key = (name, fragment)
            if key in seen:
                continue
            seen.add(key)
            matches.append(dict(tool=_label(name), text=_label(fragment, 240), chars=len(fragment),
                                sha256=hashlib.sha256(fragment.encode()).hexdigest(),
                                tokens_estimated=estimate(fragment)))
            if len(matches) >= MAX_MATCHES:
                truncated = True
                break
        if len(matches) >= MAX_MATCHES or remaining <= 0:
            truncated |= remaining <= 0
            break
    return dict(matches=matches, tools_checked=count, truncated=truncated,
                base_available=bool(base), method='Exact whole-line or sentence equality of at least 40 characters after whitespace normalization against the captured base layer.',
                note='Candidates for owner review, not proof that removing either copy is safe. Semantic paraphrases and non-base instruction layers are not matched.')


def report(engine, workspace) -> dict:
    """Return a JSON-safe diagnostic report for this engine's current workspace.

    Synchronous bounded reads; GUI callers should use their existing in_thread
    helper. No prompt/tool payload is written, and no runtime state is mutated.
    """
    if Path(workspace).resolve() != Path(engine.workspace).resolve():
        raise ValueError('Checkup workspace differs from the active session workspace.')
    skills, hooks, coverage = _observations(engine, workspace)
    return dict(version=1, session_id=_label(getattr(engine, 'session_id', '')),
                model=_label(getattr(engine, 'model', '')), provider=_label(getattr(getattr(engine, 'provider', None), 'key', '')),
                prompt=_prompt(engine), skills=skills, hooks=hooks, duplicates=_duplicates(engine), coverage=coverage,
                read_only=True, model_calls=0)
