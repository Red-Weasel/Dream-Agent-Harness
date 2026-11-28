"""DREAM-448: a model switch says in one line what was carried over.

The owner switched from Fable to Opus on 2026-11-14 and the chat printed about 95 "Council context omitted" lines,
one per earlier message that did not fit the 12,000 characters handed to the new model."""
import re

from dream.core.council_context import Record, Transfer, native_text, project


def long_history(count):
    return Transfer(history=tuple(Record('session-a', 1000 + n, 'assistant', 'x' * 2900, 2900) for n in range(count)))


def test_native_switch_reports_omitted_history_in_one_line():
    text, notices = native_text(long_history(100))
    assert len(text) <= 12000 and len(notices) == 2
    assert 'accepted all of it is unknown' in notices[0] and 'Council' not in ' '.join(notices)
    # DREAM-516: still one line, and it now counts everything: saved, given whole, omitted, and where those are.
    said = re.fullmatch(r'Earlier conversation: 100 saved messages\. This model was given (\d+) of them whole; '
                        r'(\d+) were omitted\. Tool calls and results are not carried, only the conversation\'s '
                        r'prose\. Everything remains saved; the full transcript is readable with read_session '
                        r'\(session session-a, omitted turns 1000-(\d+)\)\.', notices[1])
    kept, omitted, last = map(int, said.groups())
    assert kept >= 1 and kept + omitted == 100 and last == 999 + omitted


def test_everything_fitting_reports_nothing_omitted():
    _, notices = project(long_history(3), lambda messages: True)
    assert notices == []
