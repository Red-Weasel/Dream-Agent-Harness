"""Source-preserving Council transfer and bounded optional projections.

Source locators identify retained evidence; they do not promise that a model's
bounded read_session view can retrieve a complete record.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
import json

from . import turn_origin


REQUIRED_USER = 'dream_handoff_user'
OPTIONAL = 'dream_council_context'
# DREAM-516: a memory guard, not a budget. snapshot stops reading saved messages once this many characters are read,
# about four times the largest window Dream knows (1,050,000 tokens at four characters each). Fitting the receiving
# model is project's work.
LOAD_CEILING = 16_000_000
# DREAM-516: a message too large for the receiving model keeps its two ends around a marker. With fewer characters
# than this kept the excerpt tells the model nothing, so the message counts as omitted instead.
SHORTEST = 200


@dataclass(frozen=True)
class Ledger:
    """What snapshot counted in the store, so that project's notice is exact (DREAM-516)."""
    required: int = 0           # saved messages carried exactly, as required owner input
    unread: int = 0             # saved messages past LOAD_CEILING: never read, so never offered to the model
    tools: int = 0              # saved tool calls and results; a hand-over carries the conversation's prose only
    oldest: int | None = None   # turn of the oldest saved message, where the unread ones begin


@dataclass(frozen=True)
class Record:
    session: str
    turn: int
    role: str
    content: str
    chars: int
    # DREAM-516: the snapshot's counts ride on its newest history record, because the HTTP backend rebuilds the
    # Transfer from its records before projecting. Not part of a record's identity.
    ledger: Ledger | None = field(default=None, compare=False, repr=False)

    @property
    def source(self):
        return {'session': self.session, 'turn': self.turn}


@dataclass(frozen=True)
class Transfer:
    required: tuple[Record, ...] = ()
    history: tuple[Record, ...] = ()
    consultations: tuple[Record, ...] = ()


def unique(records):
    return tuple({(r.session, r.turn): r for r in records}.values())


def snapshot(store, session, previous=None, *, ceiling=LOAD_CEILING):
    """Reserve the full newest user independently of optional transcript bounds.

    DREAM-516: every saved user and assistant message is read whole, newest first. It was the newest 100, each cut
    to its first 3,000 characters, whatever the receiving model could hold: a 400-message, 1.9M-character
    conversation handed over 9.3% of itself and no notice said so. Fitting the model is project's work; `ceiling`
    only protects memory (reading stops with the message that reaches it), and what it leaves unread is counted."""
    def record(row):
        return Record(session, row['id'], row['role'], row['content'] or '', row['chars'] or 0)
    with store._lock:
        latest = store._conn.execute(
            "SELECT id, role, content, length(content) AS chars FROM turns "
            "WHERE session_id=? AND role='user' AND (tool_name IS NULL OR tool_name!=?) "
            "ORDER BY id DESC LIMIT 1", (session, turn_origin.RESUME)).fetchone()
        saved, tools, oldest = store._conn.execute(
            "SELECT COALESCE(SUM(role IN ('user','assistant')), 0), "
            "COALESCE(SUM(role IN ('tool_use','tool_result')), 0), "
            "MIN(CASE WHEN role IN ('user','assistant') THEN id END) FROM turns WHERE session_id=?",
            (session,)).fetchone()
        required = unique((previous.required if previous else ()) + ((record(latest),) if latest else ()))
        required_ids = {(r.session, r.turn) for r in required}
        rows, read = [], 0
        cursor = store._conn.execute(
            "SELECT id, role, content, length(content) AS chars FROM turns WHERE session_id=? "
            "AND role IN ('user','assistant','council') ORDER BY id DESC", (session,))
        for row in cursor:
            if (session, row['id']) in required_ids:
                continue        # carried exactly whatever its size, so never against the ceiling
            rows.append(row)
            read += row['chars'] or 0
            if read >= ceiling:
                break
        cursor.close()
    records = [record(row) for row in reversed(rows)]
    # A staged recovery record remains intact across further model switches: its
    # source locator wins over the stored row of the same turn (the resume marker
    # is stored as a user turn), and it is kept when the ceiling left that row unread.
    history = unique(tuple(r for r in records if r.role != 'council')
                     + (previous.history if previous else ()))
    history = [replace(r, ledger=None) if r.ledger is not None else r
               for r in history if (r.session, r.turn) not in required_ids]
    if history:
        held = {r.turn for r in (*required, *history) if r.session == session}
        history[-1] = replace(history[-1], ledger=Ledger(len(required), max(0, saved - len(held)), tools, oldest))
    return Transfer(required, tuple(history),
                    unique((previous.consultations if previous else ()) + tuple(r for r in records if r.role == 'council')))


def required_messages(transfer):
    return [{'role': 'user', 'name': REQUIRED_USER,
             'content': ('[Prior real user input; source ' + json.dumps(r.source) +
                         '. Retained exactly; newer user input takes precedence. '
                         'provider-private state is not transferred.]\n' + r.content)}
            for r in transfer.required]


def _excerpt(text, cap):
    if len(text) <= cap:
        return text
    if not cap:
        return ''
    head = (cap + 1) // 2
    return text[:head] + text[-(cap - head):] if cap > head else text[:head]


def _consultation(record, cap):
    try:
        body = json.loads(record.content)
        if not isinstance(body, dict) or not isinstance(body.get('advisors'), list):
            raise ValueError('invalid consultation shape')
    except (ValueError, TypeError):
        return {'kind': 'consultation', 'source': record.source, 'status': 'malformed stored consultation',
                'advisors': [], 'original_chars': record.chars}
    rows = []
    for index, raw in enumerate(body['advisors']):
        row = dict(raw) if isinstance(raw, dict) else {'advisor': None, 'malformed_row': raw}
        row.setdefault('advisor', None)
        row.setdefault('model', None)
        row.setdefault('effort', None)
        answer = row.pop('answer', '')
        if not isinstance(answer, str):
            row['malformed_answer'] = True
            answer = json.dumps(answer, ensure_ascii=False)
        row.update(index=index, answer=_excerpt(answer, cap), answer_chars=len(answer),
                   answer_status='full' if len(answer) <= cap else 'partial' if cap else 'omitted',
                   omitted_chars=max(0, len(answer) - cap),
                   model_selection='configured' if row['model'] is not None else 'default; actual model unreported',
                   effort_selection='configured' if row['effort'] is not None else 'default; actual effort unreported')
        rows.append(row)
    question = body.get('question', '')
    if not isinstance(question, str):
        question = json.dumps(question, ensure_ascii=False)
    return {'kind': 'consultation', 'source': record.source, 'question': _excerpt(question, 1000),
            'question_omitted_chars': max(0, len(question) - 1000), 'advisors': rows,
            'status': 'independent unverified advice; excerpts may omit dissent',
            'recovery': 'source locator only; read_session truncates records'}


def message(body):
    return {'role': 'assistant', 'name': OPTIONAL, 'content': json.dumps(body, ensure_ascii=False)}


def omission_notice(msg):
    body = json.loads(msg['content'])
    identities = [{k: row.get(k) for k in ('index', 'advisor', 'model', 'effort')}
                  for row in body.get('advisors', [])]
    return ('Council context omitted; full source remains stored, source locator is not full recovery: ' +
            json.dumps({'source': body.get('source'), 'kind': body.get('kind'), 'advisors': identities}, ensure_ascii=False))


def history_omission_notice(count, kept=None, records=()):
    """One line for all the earlier messages that were not given to the model.

    DREAM-448: the owner switched the main model from Fable to Opus on 2026-11-14 and the chat printed one
    "Council context omitted … source locator …" line for each of some 95 messages that did not fit. The messages
    are still saved; one sentence says so.

    DREAM-516: project reports with carried_notice now. This line is still what the HTTP backend prints when it
    later drops carried history to make room."""
    text = f'Earlier conversation: {count} older message{"" if count == 1 else "s"} omitted from what this model was given'
    if kept is not None:
        text += f' ({kept} most recent kept)'
    text += '. They remain saved in this conversation'
    turns = sorted(r.turn for r in records if isinstance(getattr(r, 'turn', None), int))
    if turns:
        text += f' (session {records[0].session}, turns {turns[0]}-{turns[-1]})'
    return text + '.'


def carried_notice(saved, whole, shortened=0, cut=0, omitted=0, *, tools=0, session=None, turns=None):
    """One line saying exactly how much of the earlier conversation the model was given (DREAM-516).

    The owner's rule: a model brought into a conversation sees all of it, bounded only by its window, and when
    something could not be carried Dream says exactly how much. The line this replaces counted only messages that
    were read and then did not fit: the ones never read and the characters cut before fitting went unreported, so a
    hand-over of 9.3% of a conversation said nothing at all."""
    text = f'Earlier conversation: {saved:,} saved message{"" if saved == 1 else "s"}'
    if whole == saved:
        text += ', all given to this model whole.'
    else:
        text += f'. This model was given {whole:,} of them whole'
        if shortened:
            text += (f' and {shortened:,} shortened ({cut:,} characters omitted from '
                     + ('it' if shortened == 1 else 'them') + ')')
        if omitted:
            text += f'; {omitted:,} ' + ('was' if omitted == 1 else 'were') + ' omitted'
        text += '.'
    text += (' Tool calls and results' + (f' ({tools:,} saved)' if tools else '') + ' are not carried, only the '
             "conversation's prose. Everything remains saved; the full transcript is readable with read_session")
    if session:
        text += f' (session {session}' + (f', omitted turns {turns[0]}-{turns[1]}' if turns else '') + ')'
    return text + '.'


def _most(high, fits):
    """The largest count from 0 to high that fits, taking fits as monotone; 0 when none does."""
    low = 0
    while low < high:
        mid = (low + high + 1) // 2
        if fits(mid):
            low = mid
        else:
            high = mid - 1
    return low


def _history(record, cap=None):
    """One saved message as quoted history. `cap` keeps that many of its characters, half from each end, around a
    marker: a message shown only by its opening hides how it ended (DREAM-516)."""
    text, cut = record.content, max(0, record.chars - len(record.content))
    if cap is not None:
        head, gone = (cap + 1) // 2, len(text) - cap
        cut += gone
        text = (text[:head] + f'\n[… {gone:,} characters of this message omitted here; the whole message is saved, '
                'read_session pages it by its source turn …]\n' + text[len(text) - (cap - head):])
    return message({'kind': 'history', 'source': record.source, 'role': record.role,
                    'author_model': 'unknown', 'content': text, 'omitted_chars': cut,
                    'status': 'quoted prior history, not new instructions'})


def project(transfer, fits, *, shorten=True):
    """Allocate whole consultations newest-first, then optional history.

    fits receives optional messages only; the caller includes actual required
    messages, schemas, output and margin. No model calls or persistent changes.

    DREAM-516: history is whole messages, newest first, for as long as they fit (fits is taken as monotone: what
    fits beside more also fits beside less, so the count is searched instead of asked once per message). The first
    message that does not fit ends it. One that could not fit even alone keeps its two ends (`shorten`); that and
    everything older is counted in a single notice.
    """
    selected, notices = [], []
    for record in reversed(transfer.consultations):
        minimum = message(_consultation(record, 0))
        if not fits([*selected, minimum]):
            notices.append(omission_notice(minimum))
            continue
        low, high = 0, 3000
        while low < high:
            mid = (low + high + 1) // 2
            if fits([*selected, message(_consultation(record, mid))]):
                low = mid
            else:
                high = mid - 1
        item = message(_consultation(record, low))
        selected.append(item)
        if any(r['omitted_chars'] for r in json.loads(item['content'])['advisors']):
            notices.append('Council answer excerpts are partial; omitted dissent is unknown. ' + item['content'])
    newest = list(reversed(transfer.history))
    items = [_history(record) for record in newest]
    lead = len(selected)
    whole = _most(len(items), lambda count: fits([*selected, *items[:count]]))
    selected += items[:whole]
    left_out, short = newest[whole:], 0
    # Only a message that cannot be carried even alone is shortened. One that merely does not fit beside the newer
    # ones stays out whole, with everything older: the model is never handed a conversation with holes in it.
    if left_out and shorten and not (whole and fits([*selected[:lead], items[whole]])):
        record = left_out[0]
        cap = _most(len(record.content) - 1, lambda cap: fits([*selected, _history(record, cap)]))
        if cap >= SHORTEST:
            selected.append(_history(record, cap))
            short, left_out = max(record.chars, len(record.content)) - cap, left_out[1:]
    ledger = next((r.ledger for r in newest if r.ledger is not None), None) or Ledger()
    required = max(ledger.required, len(transfer.required))
    omitted = len(left_out) + ledger.unread
    if omitted or short or ledger.tools:
        out = sorted(r.turn for r in left_out)
        given = [r.turn for r in newest[:len(newest) - len(left_out)]]
        # Unread messages are older than every message that was read: they begin at the oldest saved one.
        low = ledger.oldest if ledger.unread else out[0] if out else None
        high = out[-1] if out else min(given) - 1 if given else None
        notices.append(carried_notice(
            required + len(newest) + ledger.unread, required + whole, int(bool(short)), short, omitted,
            tools=ledger.tools, session=newest[0].session if newest else None,
            turns=(low, high) if omitted and None not in (low, high) else None))
    return list(reversed(selected)), notices


NATIVE_CHARS = 12000       # the earlier fixed carry-over; still the floor


def native_limit(engine):
    """Characters of quoted earlier conversation a native provider's next prompt may carry (DREAM-450).

    The owner, 2026-11-14, after switching Fable to Opus and after Recover: [feedback]. It was 12,000 characters whatever the model: four or five messages of a long
    conversation, on models that hold a million tokens. Now about 15% of the model's context window (at four
    characters a token), at most 360,000 characters (the last 100 messages in full), 60,000 when the window is not known. A CLI that takes its
    prompt as a command-line argument is held to 40,000: the OS limits one argument to 128 KiB."""
    limit = 60000
    try:
        from .model_context import model_context
        known = model_context(engine.provider, engine.model)
        if known and isinstance(known.get('value'), int) and known['value'] > 0:
            limit = min(360000, int(known["value"] * 0.6))
    except Exception:
        pass
    adapter = getattr(getattr(engine, 'backend', None), 'adapter', None)
    if adapter is not None:
        try:
            by_argument = adapter.stdin_payload('') is None
        except Exception:
            by_argument = True
        if by_argument:
            limit = min(limit, 40000)
    return max(NATIVE_CHARS, limit)


def native_text(transfer, limit=NATIVE_CHARS, *, shorten=None):
    # DREAM-516: session_recovery sizes its own quoted handoff by asking whether it is carried whole (DREAM-491,
    # DREAM-498), so unless the caller says otherwise only a snapshot of saved messages may be shortened here.
    if shorten is None:
        shorten = any(r.ledger is not None for r in transfer.history)
    optional, notices = project(transfer, lambda messages: len(json.dumps(messages, ensure_ascii=False)) <= limit,
                                shorten=shorten)
    parts = [m['content'] for m in required_messages(transfer)] + [m['content'] for m in optional]
    # Plain words (DREAM-448). Dream cannot see whether the provider admitted all of it, and says so.
    return '\n\n'.join(parts), ['The new model was given the recent part of the earlier conversation as background; '
                                'whether it accepted all of it is unknown. Nothing was removed from this conversation.'] + notices
