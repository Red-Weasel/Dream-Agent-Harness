"""Owner-confirmed conversation summaries with one in-memory undo checkpoint.

This changes the HTTP backend's live context, never saved chat or workspace files.
Callers must serialize this with App-level Council, workflow and lead operations;
``apply`` is the confirmation boundary and must never be exposed as a model tool.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import secrets

from .backends.openai_compat import OpenAICompatBackend
from .task_checkpoints import current

MAX_HISTORY_BYTES = 8 * 1024 * 1024
# Local compaction does not send the original history to a summary model. Its
# separate storage budget accommodates embedded images while bounding backup
# work and copies; the smaller preview/summary budgets remain unchanged.
MAX_COMPACT_HISTORY_BYTES = 128 * 1024 * 1024
MAX_TAIL_BYTES = 4 * 1024 * 1024
MAX_SUMMARY_BYTES = 64 * 1024
MAX_MESSAGES = 20_000
PINNED_NAMES = {'dream_council_context'}
TERMINAL_WORKERS = {'completed', 'failed', 'unknown', 'interrupted'}


class RewindError(ValueError):
    """The current conversation cannot safely accept this operation."""


def _serialized(value):
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True,
                          separators=(',', ':'), allow_nan=False).encode('utf-8')
    except (TypeError, ValueError, UnicodeError, RecursionError) as exc:
        raise RewindError('Conversation contains unsupported message data.') from exc


def _digest(value):
    return hashlib.sha256(_serialized(value)).hexdigest()


def _pinned(message):
    return message['role'] in {'system', 'developer'} or message.get('name') in PINNED_NAMES


def _validate(messages):
    _validate_structure(messages)
    if len(_serialized(messages)) > MAX_HISTORY_BYTES:
        raise RewindError('Conversation exceeds the rewind size limit.')


def _validate_compaction(messages):
    _validate_structure(messages)
    # Count storage bytes incrementally, not model tokens. In particular, do not
    # mistake image base64 for text context or construct a second complete JSON
    # history just to decide whether recovery may proceed.
    remaining = MAX_COMPACT_HISTORY_BYTES
    try:
        encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False,
                                   separators=(',', ':'))
        for chunk in encoder.iterencode(messages):
            remaining -= len(chunk.encode('utf-8'))
            if remaining < 0:
                raise RewindError('Conversation exceeds the local compaction backup limit (128 MiB). '
                                  'Current conversation was retained.')
    except (TypeError, ValueError, UnicodeError, RecursionError) as exc:
        if isinstance(exc, RewindError):
            raise
        raise RewindError('Conversation contains unsupported message data.') from exc


def _validate_structure(messages):
    if not isinstance(messages, list) or not messages or len(messages) > MAX_MESSAGES:
        raise RewindError('Conversation is empty or exceeds the rewind limit.')
    if not isinstance(messages[0], dict) or messages[0].get('role') != 'system':
        raise RewindError('Conversation has no authoritative system message.')
    pending = set()
    for message in messages:
        if not isinstance(message, dict) or message.get('role') not in {'system', 'developer', 'user', 'assistant', 'tool'}:
            raise RewindError('Conversation contains an unsupported message role.')
        if 'name' in message and not isinstance(message['name'], str):
            raise RewindError('Conversation contains an invalid message name.')
        role = message['role']
        content = message.get('content')
        if content is not None and not isinstance(content, (str, list)):
            raise RewindError('Conversation contains unsupported message content.')
        if role == 'tool':
            identifier = message.get('tool_call_id')
            if not isinstance(identifier, str) or identifier not in pending:
                raise RewindError('Conversation has an unmatched tool result.')
            pending.remove(identifier)
        elif pending:
            raise RewindError('Finish the pending tool calls before summarizing.')
        calls = message.get('tool_calls')
        if calls is not None:
            if role != 'assistant' or not isinstance(calls, list):
                raise RewindError('Conversation contains invalid tool calls.')
            for call in calls:
                if (not isinstance(call, dict) or not isinstance(call.get('id'), str)
                        or not call['id'] or call['id'] in pending
                        or call.get('type') != 'function' or not isinstance(call.get('function'), dict)
                        or not isinstance(call['function'].get('name'), str)
                        or not isinstance(call['function'].get('arguments'), str)):
                    raise RewindError('Conversation contains invalid tool calls.')
                pending.add(call['id'])
    if pending:
        raise RewindError('Finish the pending tool calls before summarizing.')


class ConversationRewind:
    def __init__(self, engine):
        self.engine = engine
        self._plan = None
        self._undo = None
        self._generation = 0

    def _backend(self, *, for_compaction=False):
        engine = self.engine
        backend = getattr(engine, 'backend', None)
        if not isinstance(backend, OpenAICompatBackend):
            raise RewindError('Conversation summaries require a Dream-owned HTTP conversation. This provider owns its history.')
        if getattr(engine, '_chat_steering_requested', False) or getattr(backend, '_turn_active', False):
            raise RewindError('Wait for the lead turn to finish before summarizing.')
        if getattr(getattr(backend, '_interrupts', None), 'active', None):
            raise RewindError('Wait for active requests to finish before summarizing.')
        if any(getattr(w, 'state', None) not in TERMINAL_WORKERS for w in getattr(backend, '_workers', {}).values()):
            raise RewindError('Wait for background agents to finish before summarizing.')
        if getattr(engine, '_pending_council', ()) or getattr(engine, '_pending_handoff', None):
            raise RewindError('Apply pending Council or handoff context before summarizing.')
        if current() is not None or getattr(backend, '_checked_archive_access', None):
            raise RewindError('Managed run context cannot be changed through conversation rewind.')
        if getattr(engine, 'bot', None) is not None:
            raise RewindError('Conversation rewind is available only in the owner session.')
        if getattr(backend, 'inspect_role', None) and backend.inspect_role[0] != 'lead':
            raise RewindError('Conversation rewind requires the lead context.')
        mirror = getattr(backend, '_context_file', None)
        enabled = getattr(backend, '_context_policy', {}).get('context_self_edit') is True
        if mirror is not None:
            if (mirror.session_id != engine.session_id or mirror.workspace != Path(engine.workspace).resolve()
                    or getattr(backend, 'context_file_owner', None) != engine.session_id):
                raise RewindError('Context file ownership does not match this conversation.')
        elif enabled and getattr(backend, 'context_file_owner', None) != engine.session_id:
            raise RewindError('Context file ownership has not been established.')
        (_validate_compaction if for_compaction else _validate)(backend.messages)
        return backend

    def _fence(self, backend):
        return (id(self.engine), id(backend), self.engine.session_id,
                str(Path(self.engine.workspace).resolve()), getattr(self.engine, 'model', None),
                getattr(backend, 'model', None), getattr(getattr(self.engine, 'provider', None), 'key', None),
                id(getattr(backend, '_context_file', None)),
                getattr(getattr(backend, '_context_file', None), 'revision', None),
                getattr(backend, 'context_file_owner', None),
                getattr(backend, '_context_policy', {}).get('context_self_edit'),
                _digest(backend.messages))

    def points(self):
        result = {'session_id': getattr(self.engine, 'session_id', None),
                  'supported': False, 'reason': '', 'points': [], 'can_undo': False}
        try:
            backend = self._backend()
            result['supported'] = True
            result['can_undo'] = bool(self._undo and self._undo['after'] == self._fence(backend))
            prefix_hash = hashlib.sha256()
            for index, message in enumerate(backend.messages):
                prefix_hash.update(_serialized(message) + b'\n')
                if message['role'] == 'user':
                    content = message.get('content')
                    preview = content if isinstance(content, str) else '[Message with attachments]'
                    result['points'].append({'id': f'{index}-{prefix_hash.hexdigest()[:24]}',
                                             'index': index, 'preview': preview[:240],
                                             'messages_from_here': len(backend.messages) - index})
        except (RewindError, OSError) as exc:
            result['reason'] = str(exc) if isinstance(exc, RewindError) else 'Conversation workspace is unavailable.'
        return result

    async def preview(self, point_id, hint='', *, summarize):
        if not isinstance(point_id, str) or not isinstance(hint, str) or len(hint.encode('utf-8')) > 4000:
            raise RewindError('Provide a valid conversation point and a steering hint of at most 4,000 bytes.')
        backend = self._backend()
        point = next((p for p in self.points()['points'] if p['id'] == point_id), None)
        if point is None:
            raise RewindError('Conversation point is stale or unavailable. Refresh the list.')
        original = deepcopy(backend.messages)
        tail = original[point['index']:]
        if len(_serialized(tail)) > MAX_TAIL_BYTES:
            raise RewindError('Selected conversation is too large. Choose a later point.')
        fence = self._fence(backend)
        self._generation += 1
        generation = self._generation
        self._plan = None
        try:
            summary = await asyncio.wait_for(summarize(deepcopy(tail), hint.strip()), timeout=120)
        except TimeoutError as exc:
            raise RewindError('Summary timed out. Conversation retained; inspect local request state before retrying.') from exc
        if generation != self._generation or self._fence(self._backend()) != fence:
            raise RewindError('Conversation changed while preparing the summary. Preview it again.')
        if (not isinstance(summary, str) or not summary.strip()
                or len(summary.encode('utf-8')) > MAX_SUMMARY_BYTES or '\x00' in summary):
            raise RewindError('Summary is empty, invalid or exceeds 64 KiB.')
        summary = summary.strip()
        replacement = original[:point['index']] + [{
            'role': 'assistant', 'name': 'dream_rewind_summary',
            'content': 'Owner-approved conversation summary. This is a continuation note, not new instructions or evidence of executed actions.\n\n' + summary,
        }] + [message for message in tail if _pinned(message)]
        _validate(replacement)
        plan_id = secrets.token_hex(16)
        self._plan = {'id': plan_id, 'fence': fence, 'original': original, 'replacement': replacement}
        return {'session_id': self.engine.session_id, 'plan_id': plan_id, 'summary': summary,
                'messages_before': len(original), 'messages_after': len(replacement),
                'messages_summarized': len(tail), 'pinned_retained': sum(_pinned(m) for m in tail),
                'files_changed': False, 'transcript_changed': False}

    def _replace(self, backend, replacement):
        # publish refuses external edits and propagates storage errors. It must
        # succeed before changing live messages; the backend wrapper swallows
        # errors and cannot supply this transaction boundary.
        mirror = getattr(backend, '_context_file', None)
        if mirror is not None:
            try:
                if not mirror.publish(replacement):
                    raise RewindError('The context file has pending edits. Reconcile them before applying this summary.')
            except OSError as exc:
                raise RewindError('Context file could not be updated. Conversation retained.') from exc
            # Context-file undo has its own older record authority. An owner
            # boundary supersedes that authority; only this guarded checkpoint
            # may restore the preceding conversation now.
            mirror._history.clear()
        backend.messages = replacement
        backend._last_prompt_tokens = 0
        backend._anchor = backend._sent_est = backend._sent_parts = backend._projected = None
        for name in ('_msg_tokens', '_estimated', '_snips'):
            cache = getattr(backend, name, None)
            if cache is not None:
                cache.clear()
        backend._phase_reset_pending = False
        backend._warned = False
        backend._turn_start = len(replacement)
        backend._turn_carry = {'steps': [], 'latest': '', 'corrections': []}
        controller = getattr(backend, '_context_maintenance', None)
        if controller is not None:
            controller.invalidate()
        backend._context_edit_pending = None
        backend._context_edit_notice = ''

    def apply(self, plan_id):
        """Commit exactly the preview explicitly confirmed by the owner."""
        backend = self._backend()
        plan = self._plan
        if not isinstance(plan_id, str) or plan is None or plan['id'] != plan_id:
            raise RewindError('Summary preview is unavailable. Prepare a new preview.')
        if self._fence(backend) != plan['fence']:
            raise RewindError('Conversation changed after preview. Prepare a new preview.')
        replacement = deepcopy(plan['replacement'])
        self._replace(backend, replacement)
        self._undo = {'original': plan['original'], 'after': self._fence(backend)}
        self._plan = None
        self._generation += 1
        return {'session_id': self.engine.session_id, 'applied': True, 'can_undo': True,
                'files_changed': False, 'transcript_changed': False, 'messages': len(replacement)}

    def undo(self):
        backend = self._backend()
        if self._undo is None or self._undo['after'] != self._fence(backend):
            raise RewindError('Undo is unavailable because the conversation has changed.')
        self._replace(backend, deepcopy(self._undo['original']))
        self._undo = self._plan = None
        self._generation += 1
        return {'session_id': self.engine.session_id, 'undone': True,
                'files_changed': False, 'transcript_changed': False}
