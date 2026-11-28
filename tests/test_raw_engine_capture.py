"""Raw events retain returned data before the readable transcript clips it."""
import asyncio
import json

import pytest

from test_engine_profile_task import Transport, _text_round, tool_round
from test_engine_profile_task import isolated_runtime as isolated_runtime
from test_engine_profile_task import task_engine as task_engine


@pytest.mark.usefixtures('isolated_runtime')
async def test_engine_raw_preserves_thinking_full_tool_result_and_turn_identity(task_engine, monkeypatch):  # noqa: F811 - pytest fixture import
    engine, _, _ = await task_engine(history=False)
    monkeypatch.setenv('DREAM_RAW_TRACE', '1')
    # Over the transcript's bound (DREAM-499: 4,000 characters, head and tail kept since DREAM-551), with a marker
    # in the middle that only the raw capture can still hold.
    text = ('PRIVATE_SYNTHETIC_LINE ' * 95 + ' MIDDLE_OF_FULL_TOOL_RESULT ' + 'PRIVATE_SYNTHETIC_LINE ' * 95
            + ' END_OF_FULL_TOOL_RESULT')          # about 4,400 characters: over the bound, inside the window
    (engine.workspace / 'shipping.py').write_text(text)
    thinking = 'Synthetic returned reasoning, not hidden model state.'
    rounds = [tool_round('read_file', {'path': 'shipping.py'}, 1),
              ['data: ' + json.dumps({'choices': [{'delta': {'reasoning_content': thinking}}]})]
              + _text_round('Read it.')]
    transport = Transport(engine.backend, rounds)
    engine.backend._client = transport
    try:
        async with asyncio.timeout(15):
            events = [event async for event in engine.ask('Read shipping.py in full.')]
    finally:
        if engine.backend._idle_work is not None:
            await engine.backend._idle_work.close()
    records = [json.loads(line) for path in (engine.workspace / '.dream/raw').rglob('events.jsonl')
               for line in path.read_text().splitlines()]
    # Validate the actual emitted bytes and the truncation boundary separately.
    raw_tool = next(record for record in records if record['kind'] == 'tool_result')
    assert 'END_OF_FULL_TOOL_RESULT' in json.dumps(raw_tool)
    transcript = [json.loads(line) for line in engine.working.log_path.read_text().splitlines()]
    short = next(record for record in transcript if record['role'] == 'tool_result')
    from dream.core.transcript import TOOL_EXCERPT_CHARS
    assert 'MIDDLE_OF_FULL_TOOL_RESULT' in json.dumps(raw_tool)
    assert len(short['content']) <= TOOL_EXCERPT_CHARS and 'Dream transcript truncated' in short['content']
    assert 'MIDDLE_OF_FULL_TOOL_RESULT' not in short['content']          # the transcript holds a bounded excerpt
    assert thinking in json.dumps(records)
    handler = next(record for record in records if record['kind'] == 'tool_handler_result')
    assert 'END_OF_FULL_TOOL_RESULT' in json.dumps(handler['data']['result'])
    assert any(event.kind == 'thinking_delta' for event in events)
    assert records[0]['kind'] == 'turn_start'
    assert records[0]['data']['provider'] == 'openai'
    assert records[-1]['kind'] == 'turn_end'
    assert records[-1]['data']['outcome'] == 'completed'
    assert len(transport.payloads) == 2


@pytest.mark.usefixtures('isolated_runtime')
@pytest.mark.parametrize('failure,outcome', [(RuntimeError, 'error'), (asyncio.CancelledError, 'interrupted')])
async def test_engine_failure_keeps_original_exception_and_raw_outcome(task_engine, monkeypatch, failure, outcome):  # noqa: F811 - pytest fixture import
    from dream.core.backends.base import Event
    engine, _, _ = await task_engine(history=False)
    monkeypatch.setenv('DREAM_RAW_TRACE', '1')
    original = failure('synthetic interruption')
    async def interrupted(prompt):
        yield Event('thinking_delta', 'partial returned thinking')
        raise original
    monkeypatch.setattr(engine.backend, 'ask', interrupted)
    try:
        with pytest.raises(failure) as caught:
            async with asyncio.timeout(15):
                _ = [event async for event in engine.ask('Synthetic request.')]
        assert caught.value is original
    finally:
        if engine.backend._idle_work is not None:
            await engine.backend._idle_work.close()
    records = [json.loads(line) for path in (engine.workspace / '.dream/raw').rglob('events.jsonl')
               for line in path.read_text().splitlines()]
    assert records[-1]['kind'] == 'turn_end'
    assert records[-1]['data']['outcome'] == outcome
    assert records[-2]['data'] == 'partial returned thinking'
