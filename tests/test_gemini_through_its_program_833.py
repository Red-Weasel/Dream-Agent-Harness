"""DREAM-833: Gemini runs through Google's own Antigravity program, and Dream sends Google nothing itself.

Dream had been sending Gemini requests itself with the user's subscription sign-in and the Antigravity app's client
identity, which Google's terms do not allow (it disables the service on such accounts). Decided 2026-12-02: Gemini
is the one model that runs through its own program (`agy`), and nothing looks different."""
import asyncio
import inspect
import json
from types import SimpleNamespace

import pytest

from dream.core import account_model_catalog, subscription_usage
from dream.core.backends import direct
from dream.core.backends.base import Event
from dream.core.backends.transports import antigravity_cli
from dream.core.engine import Engine
from dream.core.providers import get_provider


class FakeProgram:
    """Stands in for one `agy` turn."""
    def __init__(self, events, seen):
        self.events, self.seen = events, seen

    async def connect(self):
        self.seen.append('connect')

    def set_effort(self, level):
        self.seen.append(('effort', level))

    async def ask(self, prompt):
        self.seen.append(('ask', prompt))
        for event in self.events:
            yield event

    async def disconnect(self):
        self.seen.append('disconnect')


def transport(events, seen, model='gemini-4-hydrogen-high'):
    folders = []

    def factory(folder, chosen):
        folders.append((folder, chosen))
        return FakeProgram(events, seen)
    made = antigravity_cli.AntigravityCliTransport(model=model, backend_factory=factory)
    made.folders = folders
    return made


def test_every_gemini_transport_is_the_program_and_no_sign_in_is_read(monkeypatch):
    monkeypatch.setattr(direct, 'credentials_for', lambda name: pytest.fail('the Google sign-in was read'))
    for key in ('antigravity', 'gemini'):
        made = direct.make_transport(get_provider(key), 'gemini-4-hydrogen-high', session_id='s')
        assert isinstance(made, antigravity_cli.AntigravityCliTransport) and made.model == 'gemini-4-hydrogen-high'
    source = inspect.getsource(direct.make_transport)
    assert 'AntigravityTransport(' not in source          # Dream's own requests to Google are not built anywhere


def test_a_conversation_with_gemini_is_never_the_shared_sign_in():
    engine = Engine.__new__(Engine)
    engine.shared_signin = True                            # what the start screen and saved conversations say
    assert engine._uses_shared_signin(get_provider('antigravity')) is False
    assert engine._uses_shared_signin(get_provider('gemini')) is False
    assert engine._uses_shared_signin(get_provider('codex')) is True
    assert engine._session_provider(get_provider('antigravity')).kind == 'cli'     # its own program stays its route


async def test_one_question_is_one_turn_of_the_program_in_an_empty_folder():
    seen = []
    made = transport([Event('text_delta', 'It is '), Event('assistant_done', 'It is 42.'),
                      Event('result', {'is_error': False, 'subtype': 'success',
                                       'usage': {'prompt_tokens': 30, 'completion_tokens': 4, 'secret': 'x'}})], seen)
    response = await made.post({'model': 'gemini-4-hydrogen-low', 'reasoning_effort': 'high', 'messages': [
        {'role': 'system', 'content': 'You check work.'}, {'role': 'user', 'content': 'What is 17 + 25?'}]})
    body = response.json()
    assert response.status_code == 200 and body['choices'][0]['message'] == {'role': 'assistant', 'content': 'It is 42.'}
    assert body['usage'] == {'prompt_tokens': 30, 'completion_tokens': 4}
    assert seen[0] == 'connect' and seen[-1] == 'disconnect' and ('effort', 'high') in seen
    prompt = next(item[1] for item in seen if isinstance(item, tuple) and item[0] == 'ask')
    assert prompt.startswith(antigravity_cli.ONLY_TEXT) and 'You check work.' in prompt and prompt.endswith('What is 17 + 25?')
    (folder, model), = made.folders
    assert model == 'gemini-4-hydrogen-low' and 'dream-agy-' in folder
    import os
    assert not os.path.exists(folder)                      # the empty folder it ran in is gone


@pytest.mark.parametrize('events,words', [
    ([Event('result', {'is_error': True, 'subtype': 'error', 'error': 'Antigravity rejected the selected model.'})],
     'rejected the selected model'),
    ([Event('error', 'the program exited 1')], 'exited 1'),
    ([Event('result', {'is_error': False, 'subtype': 'success'})], 'answered with nothing'),
])
async def test_a_program_that_could_not_answer_is_a_plain_refusal(events, words):
    response = await transport(events, []).post({'messages': [{'role': 'user', 'content': 'hello'}]})
    assert response.status_code == 502 and words in response.json()['error']['message']


async def test_a_request_that_needs_dream_to_run_the_tools_is_refused_not_sent():
    seen = []
    made = transport([], seen)
    answer = await made.post({'messages': [{'role': 'user', 'content': 'x'}], 'tools': [{'type': 'function'}]})
    assert answer.status_code == 400 and "Google's Antigravity program" in answer.json()['error']['message']
    async with made.stream({'messages': []}) as streamed:           # a Bot's turn: refused like a refused request
        assert streamed.status_code == 400
        body = json.loads(await streamed.aread())
        assert body['error']['code'] == 'needs_dream_tools' and 'Choose another model' in body['error']['message']
    assert seen == []                                               # nothing was started


def test_the_program_route_has_no_reply_deadline_of_its_own():
    made = antigravity_cli.AntigravityCliTransport(model='gemini-4-hydrogen-high')
    assert made.timeout.read is None                                # as Dream's other routes: no hidden time limit


def test_the_programs_model_list_is_read_as_it_prints_it():
    text = ('gemini-4-hydrogen-high\tGemini 4 Hydrogen (High)\ngemini-4-hydrogen-low\tGemini 4 Hydrogen (Low)\n'
            'Fetching available models...\ngemini-4-hydrogen-high\tagain\n\x1b[31mbad\tline\n')
    assert antigravity_cli.parse_models(text) == [('gemini-4-hydrogen-high', 'Gemini 4 Hydrogen (High)'),
                                                  ('gemini-4-hydrogen-low', 'Gemini 4 Hydrogen (Low)')]


async def test_the_model_picker_shows_what_the_program_lists_and_asks_google_nothing(monkeypatch):
    async def listed(*, force=False):
        return [('gemini-4-hydrogen-high', 'Gemini 4 Hydrogen (High)')]
    monkeypatch.setattr(antigravity_cli, 'listed_models', listed)
    catalog = account_model_catalog.AccountModelCatalog() if hasattr(account_model_catalog, 'AccountModelCatalog') \
        else type(account_model_catalog.catalog)()
    monkeypatch.setattr(catalog, '_auth', lambda provider: pytest.fail('the Google sign-in was read'))
    monkeypatch.setattr(catalog, '_fetch', lambda *a: pytest.fail('Google was asked for its models'))
    for name in ('antigravity', 'gemini'):
        result = await catalog.discover(name)
        assert result['state'] == 'ready' and result['provider'] == name
        assert [row['id'] for row in result['models']] == ['gemini-4-hydrogen-high']
        assert 'Antigravity program' in result['models'][0]['catalog_note']


async def test_without_the_program_or_its_list_the_picker_still_opens(monkeypatch):
    catalog = type(account_model_catalog.catalog)()

    async def missing(*, force=False):
        raise antigravity_cli.NotInstalled('no agy')
    monkeypatch.setattr(antigravity_cli, 'listed_models', missing)
    result = await catalog.discover('antigravity')
    assert result['state'] == 'signed_out' and 'agy' in result['error'] and result['models'] == []

    async def nothing(*, force=False):
        return []
    monkeypatch.setattr(antigravity_cli, 'listed_models', nothing)
    result = await catalog.discover('antigravity')
    assert result['state'] == 'ready' and result['models']
    assert all(row['availability_checked'] is False for row in result['models'])       # Dream's own table, unchecked


async def test_the_usage_card_asks_google_nothing(monkeypatch):
    reader = type(subscription_usage.usage)() if hasattr(subscription_usage, 'usage') else None
    if reader is None:
        pytest.skip('no usage reader instance to copy')
    monkeypatch.setattr(reader, '_auth', lambda provider: pytest.fail('the Google sign-in was read'), raising=False)
    result = await reader._read('antigravity')
    assert result['state'] == 'unavailable' and "Antigravity program" in result['error'] and result['windows'] == []


def test_the_start_screen_row_is_ready_when_the_program_is_installed(monkeypatch):
    from dream.core.signin import store as signin_store
    from dream.desktop import startup

    class Store:
        def read(self, name):
            if name == 'gemini':
                pytest.fail('the Google sign-in was read')
            return None
    monkeypatch.setattr(signin_store, 'default_store', lambda: Store())
    monkeypatch.setattr(antigravity_cli, 'installed', lambda: '/usr/bin/agy')
    rows, _ = startup.account_choices()
    row = next(r for r in rows if r['provider'] == 'antigravity')
    assert row['ready'] is True and row['label'] == 'Gemini' and row['shared_signin'] is True       # the row as before
    monkeypatch.setattr(antigravity_cli, 'installed', lambda: None)
    rows, _ = startup.account_choices()
    row = next(r for r in rows if r['provider'] == 'antigravity')
    assert row['ready'] is False and 'agy' in row['note']


async def test_no_test_can_start_googles_program():
    """The suite's own guard (tests/conftest.py): the program is "not installed" for every test, so neither a
    conversation nor a single question can start it. On 2026-12-02 tests started it for real on a machine where
    it is installed, through CliAgentBackend, whose command line begins with Dream's supervisor and not with `agy`."""
    from dream.core import cli_discovery
    from dream.core.backends import cli_agent
    from dream.core.backends.antigravity_adapter import AntigravityAdapter
    assert cli_discovery.locate_command('agy') is None and cli_agent.locate_command('agy') is None
    assert antigravity_cli.installed() is None
    backend = cli_agent.CliAgentBackend(AntigravityAdapter(), system_prompt='', cwd='.', model='test-model')
    with pytest.raises(RuntimeError, match='not found'):
        await backend.connect()
    assert backend._executable is None
    with pytest.raises(antigravity_cli.NotInstalled):
        await antigravity_cli.AntigravityCliTransport(model='test-model').open()
    with pytest.raises(antigravity_cli.NotInstalled):
        await antigravity_cli.listed_models()
