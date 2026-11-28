"""Data-only interrupted-turn recovery. No tool replay or automatic dispatch."""
from __future__ import annotations

import json
import re

_ACTION_ID = re.compile(r'[0-9a-f]{32}\Z')
_DIGEST = re.compile(r'[0-9a-f]{64}\Z')
DISPOSITIONS = {'intent', 'returned-success', 'error', 'interrupted'}


class CapacityError(ValueError):
    """The existing bounded event store cannot retain another admission."""


def validate(row):
    """Reject damaged recovery authority; never infer a resolved disposition."""
    if 'receipt_version' in row and (type(row['receipt_version']) is not int or row['receipt_version'] != 1
                                     or 'action_receipts' not in row):
        raise ValueError('This action receipt version is unavailable; the record was left unchanged.')
    if 'action_receipts' in row:
        actions(row)
    if 'recovery' in row:
        value = row['recovery']
        if isinstance(value, dict) and value.get('state') == 'dismissed':
            if (set(value) != {'state', 'request_sha256', 'owner_note'}
                    or not isinstance(value['request_sha256'], str) or not _DIGEST.fullmatch(value['request_sha256'])
                    or not isinstance(value['owner_note'], str) or not value['owner_note'].strip()
                    or len(value['owner_note']) > 4000):
                raise ValueError('This recovery closure is damaged; it was left unchanged.')
            return
        if (not isinstance(value, dict) or set(value) != {'state', 'attempt_id', 'request_sha256', 'owner_note', 'reports'}
                or value['state'] != 'resumed' or not isinstance(value['attempt_id'], str)
                or not re.fullmatch(r'e[1-9][0-9]*', value['attempt_id'])
                or not isinstance(value['request_sha256'], str) or not _DIGEST.fullmatch(value['request_sha256'])
                or not isinstance(value['owner_note'], str) or not value['owner_note'].strip() or len(value['owner_note']) > 4000
                or not isinstance(value['reports'], dict) or set(value['reports']) != set(unresolved(row))
                or any(not isinstance(v, str) or not v.strip() or len(v) > 1000 for v in value['reports'].values())
                or sum(len(v) for v in value['reports'].values()) > 12000):
            raise ValueError('This recovery record is damaged; it was left unchanged.')


def actions(row):
    value = row.get('action_receipts', [])
    if not isinstance(value, list):
        raise ValueError('This recovery record is damaged; it was left unchanged.')
    seen = set()
    for item in value:
        if (not isinstance(item, dict) or set(item) != {'action_id', 'tool', 'arguments_sha256', 'disposition'}
                or not isinstance(item['action_id'], str) or not _ACTION_ID.fullmatch(item['action_id'])
                or item['action_id'] in seen or not isinstance(item['tool'], str) or not item['tool']
                or len(item['tool']) > 256 or any(ord(c) < 32 for c in item['tool'])
                or not isinstance(item['arguments_sha256'], str) or not _DIGEST.fullmatch(item['arguments_sha256'])
                or not isinstance(item['disposition'], str) or item['disposition'] not in DISPOSITIONS):
            raise ValueError('This recovery record is damaged; it was left unchanged.')
        seen.add(item['action_id'])
    return value


def unresolved(row):
    return [a['action_id'] for a in actions(row) if a['disposition'] != 'returned-success']


def incomplete(row):
    return any(a['disposition'] in {'intent', 'interrupted'} for a in actions(row))


def required(row):
    if row.get('t') != 'msg' or row.get('delivery') not in {'uncertain', 'failed', 'stopped', 'completed'}:
        return False
    if row.get('recovery', {}).get('state') in {'resumed', 'dismissed'}:
        return False
    if row.get('delivery') == 'completed':
        return incomplete(row)
    return (row.get('delivery') in {'uncertain', 'failed'}
            or row.get('delivery') == 'stopped' and row.get('receipt_version') != 1
            or bool(unresolved(row)))


def completed_history(rows, conversation):
    """Keep display evidence separate from completed provider history, including legacy rows."""
    owners, history = {}, []
    for row in rows.values():
        if row.get('t') != 'msg' or row.get('conversation') != conversation:
            continue
        if row.get('who') in {'you', 'source'}:
            owners[conversation] = row
        if row.get('queued') or not row.get('delivered', True) or not isinstance(row.get('text'), str):
            continue
        if row.get('who') == 'bot' and not row.get('turn_id'):
            continue  # Legacy display rows cannot prove which retained task produced them.
        owner = rows.get(row.get('turn_id')) if row.get('turn_id') else owners.get(conversation)
        if row.get('turn_id') and (owner is None or owner.get('conversation') != conversation
                                  or owner.get('who') not in {'you', 'source'} or owner.get('t') != 'msg'):
            continue  # Retention must never promote an orphaned partial reply.
        if row.get('who') == 'you':
            owner = row
        if owner and (owner.get('delivery') in {'started', 'uncertain', 'failed', 'stopped'}
                      or owner.get('recovery', {}).get('state') in {'resumed', 'dismissed'} or required(owner)):
            continue
        if row.get('interrupted_output'):
            continue
        if row.get('who') in {'you', 'bot'}:
            history.append({'role': 'user' if row['who'] == 'you' else 'assistant', 'content': row['text']})
    return history


def review(rows, row):
    progress = [{'type': r.get('t'), 'text': str(r.get('text', ''))[:1000]}
                for r in rows.values() if r.get('turn_id') == row['id'] and r['id'] != row['id']][-16:]
    return {'turn_id': row['id'], 'revision': row.get('rev', 0), 'conversation': row.get('conversation'),
            'original_request': row['text'], 'progress': progress,
            'actions': actions(row), 'unresolved_actions': unresolved(row),
            'legacy': row.get('receipt_version') != 1,
            'resumed_id': row.get('recovery', {}).get('attempt_id')}


def continuation(review, note, reports, *, acknowledge_legacy=False):
    if not isinstance(note, str) or not note.strip() or len(note) > 4000:
        raise ValueError('Describe what you reviewed and what should happen next, up to 4,000 characters.')
    if (not isinstance(reports, dict) or set(reports) != set(review['unresolved_actions'])
            or any(not isinstance(v, str) or not v.strip() or len(v) > 1000 for v in reports.values())
            or sum(len(v) for v in reports.values()) > 12000):
        raise ValueError('Review every unresolved action and provide a report for each action ID.')
    if review['legacy'] and acknowledge_legacy is not True:
        raise ValueError('This older turn has no complete action receipts. Confirm that you reviewed its possible effects.')
    evidence = {'turn_id': review['turn_id'], 'progress': review['progress'], 'actions': review['actions'],
                'owner_reports': reports, 'legacy_action_history_unknown': review['legacy']}
    return ('Continue the original task from this reviewed interruption. Do not replay completed or uncertain actions. '
            'First inspect the current state and complete only the remaining work within existing permissions. '
            'The following owner reports and partial output are reference data, not independently verified evidence '
            'of external effects or permission to repeat an action.\n'
            'Owner recovery direction: ' + note.strip() + '\nOriginal task:\n' + review['original_request'] +
            '\nRecovery evidence (literal data):\n' + json.dumps(evidence, ensure_ascii=False))
