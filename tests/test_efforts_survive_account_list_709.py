"""DREAM-709 (the owner, 2026-11-21: [feedback]). An account's live model list that names a model without saying which efforts it takes
(Claude's, Grok's) must not erase what Dream's own table knows."""
import pytest

from dream.core import account_model_catalog as amc
from dream.core.backends import direct
from dream.core.council_config import validate_effort


def silent(*ids):
    """Rows as an account list gives them when it says nothing about effort."""
    return [amc._row(identifier) for identifier in ids]


@pytest.fixture
def seen(monkeypatch):
    """What the account catalogue has discovered, as the running session's lookup reads it."""
    def set_known(provider, rows):
        monkeypatch.setitem(amc.catalog._capabilities, provider,
                            [{key: row[key] for key in ('id', 'label', 'efforts', 'capability_status')} for row in rows])
    return set_known


def efforts(provider, model):
    return next(row['efforts'] for row in direct.direct_model_choices(provider) if row['id'] == model)


def test_a_silent_account_list_no_longer_erases_claudes_and_groks_efforts(seen):
    table = {p: {row['id']: row['efforts'] for row in direct.table_model_choices(p)} for p in ('anthropic', 'grok')}
    assert table['anthropic']['claude-opus-5-5'] == ['low', 'medium', 'high', 'xhigh', 'max'] and table['grok']['grok-4.7']
    seen('anthropic', silent('claude-opus-5-5', 'claude-fable-5-2', 'claude-sonnet-4-6', 'claude-newer-than-the-table'))
    seen('grok', silent('grok-4.7', 'grok-4.5', 'grok-imagine-image'))
    assert efforts('anthropic', 'claude-opus-5-5') == table['anthropic']['claude-opus-5-5']     # it was [] : every effort refused
    assert efforts('anthropic', 'claude-sonnet-4-6') == ['low', 'medium', 'high', 'max']        # the table's own exception stays
    assert efforts('grok', 'grok-4.7') == table['grok']['grok-4.7'] and efforts('grok', 'grok-4.5') == ['low', 'medium', 'high']
    assert efforts('anthropic', 'claude-newer-than-the-table') == []                             # unknown to both: not invented
    assert efforts('grok', 'grok-imagine-image') == []


def test_what_a_provider_states_about_effort_still_wins(seen):
    stated = [amc._row('gpt-6.2-sol', efforts=('low', 'high'))]
    assert stated[0]['capability_status'] == 'verified'
    seen('codex', stated)
    assert efforts('codex', 'gpt-6.2-sol') == ['low', 'high']
    seen('codex', [{**amc._row('gpt-6.2-sol'), 'capability_status': 'verified'}])               # stated: none at all
    assert efforts('codex', 'gpt-6.2-sol') == []


def test_the_rows_the_start_page_is_given_carry_the_tables_efforts():
    rows = amc.with_known_efforts('anthropic', silent('claude-opus-5-5', 'claude-haiku-5-5', 'claude-newer-than-the-table'))
    by_id = {row['id']: row for row in rows}
    assert by_id['claude-opus-5-5']['efforts'] == ['low', 'medium', 'high', 'xhigh', 'max']
    assert by_id['claude-opus-5-5']['capability_status'] == 'known' and 'model table' in by_id['claude-opus-5-5']['capability_note']
    assert by_id['claude-newer-than-the-table']['efforts'] == [] and by_id['claude-newer-than-the-table']['capability_status'] == 'unknown'
    for level in by_id['claude-haiku-5-5']['efforts']:                       # every level offered is one a launch accepts
        assert validate_effort('anthropic', level, 'claude-haiku-5-5') == level
    grok = {row['id']: row['efforts'] for row in amc.with_known_efforts('grok', silent('grok-4.7', 'grok-imagine-video'))}
    assert grok['grok-4.7'] and grok['grok-imagine-video'] == []
    gemini = amc.with_known_efforts('gemini', silent('gemini-4-neon-high', 'gemini-4-hydrogen-low'))
    assert all(row['efforts'] == [] for row in gemini)                       # its level is in the model's name: no second switch
    stated = amc.with_known_efforts('codex', [amc._row('gpt-6-luna', efforts=('low', 'medium'))])
    assert stated[0]['efforts'] == ['low', 'medium'] and stated[0]['capability_status'] == 'verified'


def test_a_running_claude_session_takes_an_effort_after_the_account_list_was_read(seen, tmp_path, monkeypatch):
    """The refusal the owner met: the session's own check, with the account list read and silent."""
    from dream.core.backends.openai_compat import OpenAICompatBackend
    from dream.core.providers import get_provider
    seen('anthropic', silent('claude-opus-5-5'))
    backend = OpenAICompatBackend.__new__(OpenAICompatBackend)
    backend.provider, backend.model, backend._transport = get_provider('anthropic'), 'claude-opus-5-5', object()
    assert backend._native_effort('high') == 'high' and backend._native_effort('max') == 'max'
    with pytest.raises(ValueError, match="not supported by this model's catalog"):
        backend._native_effort('ultra')                                      # a level Claude does not have is still refused


def test_sonnet_5_5_takes_its_five_efforts(seen):
    """DREAM-711: the owner, 2026-11-21: [feedback]."""
    assert efforts('anthropic', 'claude-sonnet-5-5') == ['low', 'medium', 'high', 'xhigh', 'max']
    seen('anthropic', silent('claude-sonnet-5-5'))                           # and it keeps them once the account list is read
    assert efforts('anthropic', 'claude-sonnet-5-5') == ['low', 'medium', 'high', 'xhigh', 'max']
    assert direct.anthropic_model_card('claude-sonnet-5-5')['thinking'] == 'adaptive'
