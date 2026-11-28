"""Writing helpers accept complete model answers without weakening draft boundaries."""
import asyncio
import json

import pytest

from dream import prompt_optimizer as po
from dream.bots import setup
from dream.bots.store import Bot
from dream.core.backends.base import Event
from dream.core.evaluator import ReviewSettings
from dream.core.providers import get_provider


def prompt_reply():
    return json.dumps({'prompt': 'GOAL\nKeep the supplied restrictions.', 'questions': [], 'notes': []})


def setup_reply(**extra):
    return json.dumps({'instructions': 'Keep private.', 'routines': [], 'skills': [], **extra})


@pytest.mark.parametrize('opening', ['```json\n', '```\n', '```JSON\r\n'])
def test_complete_document_fences(opening):
    assert po._parse(opening + prompt_reply() + '\n```', {}, [])['prompt'].startswith('GOAL')
    assert setup.validate_proposal(opening + setup_reply() + '\n```')['instructions'] == 'Keep private.'


@pytest.mark.parametrize('wrap', [
    lambda text: 'Here is the proposal:\n```json\n' + text + '\n```',
    lambda text: '```json\n' + text,
    lambda text: '```json\n' + text + '\n```\nExtra explanation',
    lambda text: '```json\n' + text + '\n```\n```json\n{}\n```',
    lambda text: '```javascript\n' + text + '\n```',
    lambda text: ' ' * 48001 + text,
])
def test_unbounded_partial_or_mixed_fences_are_rejected(wrap):
    with pytest.raises(ValueError):
        po._parse(wrap(prompt_reply()), {}, [])
    with pytest.raises(ValueError):
        setup.validate_proposal(wrap(setup_reply()))


def test_fences_do_not_hide_duplicate_keys_or_invalid_numbers():
    for text in [prompt_reply()[:-1] + ',"prompt":"GOAL\\nOverwrite"}',
                 prompt_reply().replace('[]', '[NaN]', 1)]:
        with pytest.raises(ValueError):
            po._parse('```json\n' + text + '\n```', {}, [])
    with pytest.raises(ValueError):
        setup.validate_proposal('```json\n' + setup_reply()[:-1] + ',"instructions":"Overwrite"}\n```')


class Answers:
    def __init__(self, events):
        self.events, self.closed = events, False
    async def connect(self): pass
    async def disconnect(self): self.closed = True
    async def ask(self, prompt):
        for event in self.events:
            yield event


async def test_intermediate_messages_are_not_joined_to_final_json():
    backend = Answers([Event('assistant_done', 'I will revise the supplied draft.'),
                       Event('tool_use', {'name': 'Read'}), Event('tool_result', {}),
                       Event('assistant_done', '```json\n' + prompt_reply() + '\n```'),
                       Event('result', {'is_error': False, 'subtype': 'success'})])
    result = await po._collect(backend, 'draft', require_terminal=True)
    assert po._parse(result, {}, [])['prompt'].startswith('GOAL')
    assert backend.closed


async def test_intermediate_json_before_tool_is_not_a_final_proposal():
    backend = Answers([Event('assistant_done', prompt_reply()), Event('tool_use', {}),
                       Event('tool_result', {}), Event('result', {'is_error': False, 'subtype': 'success'})])
    with pytest.raises(ValueError):
        po._parse(await po._collect(backend, 'draft', require_terminal=True), {}, [])
    assert backend.closed


async def test_global_reply_reports_pinned_model(monkeypatch, tmp_path):
    async def complete(*args): return prompt_reply()
    monkeypatch.setattr(po, '_complete', complete)
    result = await po.optimize({'draft': 'Improve wording'}, [], tmp_path,
                               ReviewSettings(get_provider('openai'), 'chosen-model'))
    assert result['drafting_model'] == {'provider': 'openai', 'model': 'chosen-model'}


async def test_unsaved_instructions_are_source_and_never_saved(tmp_path):
    bot = Bot('abc123def456', 'Fixture', model='fixture', root=tmp_path)
    bot.home().mkdir()
    path = bot.home() / 'BOT.md'
    path.write_text('Saved instructions')
    async def drafter(system, prompt, **kwargs):
        assert json.loads(prompt)['current_instructions'] == 'Unsaved editor instructions'
        assert 'Do not propose routines or skills' in system
        return '```json\n' + setup_reply() + '\n```'
    result = await setup.draft_setup(bot, 'Improve clarity', current_instructions='Unsaved editor instructions',
                                    instructions_only=True, drafter=drafter)
    assert result['instructions'] == 'Keep private.'
    assert path.read_text() == 'Saved instructions'


@pytest.mark.parametrize('draft', ['', 'New draft'])
async def test_editor_source_does_not_read_stored_context(monkeypatch, tmp_path, draft):
    monkeypatch.setattr(setup, '_instructions', lambda bot: pytest.fail('unsaved editor must take precedence'))
    async def drafter(system, prompt, **kwargs):
        assert json.loads(prompt)['current_instructions'] == draft
        return setup_reply()
    await setup.draft_setup(Bot('abc123def456', 'Fixture', model='fixture', root=tmp_path),
                           'Improve clarity', current_instructions=draft, instructions_only=True, drafter=drafter)
    assert not (tmp_path / "abc123def456").exists()


@pytest.mark.parametrize('value', [1, {}, 'x' * 16001, 'bad\x00text'])
async def test_editor_source_rejected_before_drafting(tmp_path, value):
    async def drafter(*args, **kwargs): pytest.fail('invalid input reached provider')
    with pytest.raises(ValueError):
        await setup.draft_setup(Bot('abc123def456', 'Fixture', model='fixture', root=tmp_path),
                               'Improve clarity', current_instructions=value, drafter=drafter)


async def test_instruction_only_rejects_unrequested_setup_actions(tmp_path):
    async def drafter(*args, **kwargs):
        return setup_reply(skills=[{'name': 'Unexpected', 'text': 'Do extra work'}])
    with pytest.raises(ValueError, match='instructions only'):
        await setup.draft_setup(Bot('abc123def456', 'Fixture', model='fixture', root=tmp_path),
                               'Improve clarity', instructions_only=True, drafter=drafter)
    assert not (tmp_path / "abc123def456").exists()


async def test_cancel_unsaved_draft_preserves_original(tmp_path):
    bot = Bot('abc123def456', 'Fixture', model='fixture', root=tmp_path)
    bot.home().mkdir()
    path = bot.home() / 'BOT.md'
    path.write_text('Saved instructions')
    entered, cleaned = asyncio.Event(), asyncio.Event()
    async def drafter(*args, **kwargs):
        entered.set()
        try: await asyncio.Event().wait()
        finally: cleaned.set()
    task = asyncio.create_task(setup.draft_setup(bot, 'Improve clarity', current_instructions='Unsaved',
                                                instructions_only=True, drafter=drafter))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError): await task
    assert cleaned.is_set() and path.read_text() == 'Saved instructions'


async def test_real_sdk_intermediate_text_followed_by_fenced_proposal(monkeypatch, tmp_path):
    from claude_agent_sdk import AssistantMessage, TextBlock, ResultMessage
    from dream.core.evaluator import review_backend
    from dream.tools import context
    monkeypatch.setattr(context, '_CTX', None)
    async def query(*, prompt, options):
        assert options.model == 'pinned'
        async for message in prompt:
            pass
        yield AssistantMessage(content=[TextBlock(text='I will preserve the constraints.')], model='pinned')
        yield AssistantMessage(content=[TextBlock(text='```json\n' + prompt_reply() + '\n```')], model='pinned')
        yield ResultMessage(subtype='success', duration_ms=1, duration_api_ms=1,
                            is_error=False, num_turns=1, session_id='fixture')
    monkeypatch.setattr(po, 'review_backend', lambda settings, tools, system, cwd:
                        review_backend(settings, tools, system, cwd, sdk_query=query))
    result = await po.optimize({'draft': 'Improve wording'}, [], tmp_path,
                               ReviewSettings(get_provider('anthropic'), 'pinned'))
    assert result['prompt'] == 'GOAL\nKeep the supplied restrictions.'
    assert result['drafting_model'] == {'provider': 'anthropic', 'model': 'pinned'}
