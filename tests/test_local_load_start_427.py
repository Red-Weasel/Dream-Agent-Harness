"""DREAM-427: Load model and start in the concurrent-projects desktop. The window loads the model outside every
conversation, then a conversation attaches to it with the settings it was loaded with. Fixture engines only: no GPU,
no model load."""
from __future__ import annotations

import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from dream.desktop import engine_controls, startup
from dream.local.settings import SESSION_ENV
from dream.workspaces.registry import validate_request

LOADED = {'temperature': 1.0, 'top_p': 0.95, 'thinking': True, 'stop': ['\nUser:'], 'threads': None,
          'context_overflow': 'compact', 'max_tokens': 60000}


def attach(tmp_path, **extra):
    return dict(workspace=str(tmp_path), choice=dict(kind='attach', provider='machx', model='Fixture-Model-Q8',
                                                     **extra))


def test_the_window_reads_what_its_own_load_recorded(tmp_path):
    assert engine_controls.LOADED_MARKER == startup.LOADED_MARKER
    assert engine_controls.loaded_engine(tmp_path) == {}
    (tmp_path / engine_controls.LOADED_MARKER).write_text('not json')
    assert engine_controls.loaded_engine(tmp_path) == {}
    (tmp_path / engine_controls.LOADED_MARKER).write_text('[1, 2]')
    assert engine_controls.loaded_engine(tmp_path) == {}
    record = {'pid': 4242, 'model': 'Fixture-Model-Q8', 'options': LOADED}
    (tmp_path / engine_controls.LOADED_MARKER).write_text(json.dumps(record))
    assert engine_controls.loaded_engine(tmp_path) == record


def test_the_host_keeps_load_settings_for_an_attached_conversation_only(tmp_path):
    request, _ = validate_request(attach(tmp_path, local_options=LOADED))
    assert request['choice']['local_options'] == LOADED
    with pytest.raises(ValueError, match='local model settings'):
        validate_request(dict(workspace=str(tmp_path), choice=dict(kind='provider', provider='anthropic',
                                                                   local_options={'temperature': 1.0})))
    for bad in ([], 'temperature', {'': 1}, {'temperature': {'nested': 1}}, {'k%d' % i: 1 for i in range(65)},
                {'stop': ['x'] * 65}, {'stop': [1]}, {'reasoning_effort': 'x' * 513}, {'k' * 65: 1}):
        with pytest.raises(ValueError, match='local model settings'):
            validate_request(attach(tmp_path, local_options=bad))


def _attach_fixture(monkeypatch):
    from dream.core import project_bootstrap
    from dream.local import machx
    from dream.tui import app
    seen, fake = [], SimpleNamespace(run=AsyncMock())

    def construct(**kwargs):
        seen.append(os.environ.get(SESSION_ENV))
        return fake
    constructor = Mock(side_effect=construct)
    monkeypatch.setattr(app, 'App', constructor)
    monkeypatch.setattr(project_bootstrap, 'initialize', lambda _: [])
    monkeypatch.setattr(machx, 'served_model_id', lambda: 'Fixture-Model-Q8')
    monkeypatch.setattr(machx, 'served_model_path', lambda: None)
    monkeypatch.setattr(startup, '_load_local', AsyncMock(side_effect=AssertionError('an attach never loads')))
    monkeypatch.setattr(startup, '_stop_loaded', Mock(side_effect=AssertionError('an attach never unloads')))
    monkeypatch.setenv('DREAM_WORKSPACE_HOST', '1')
    monkeypatch.delenv(SESSION_ENV, raising=False)
    return constructor, seen, fake


@pytest.mark.asyncio
async def test_an_attached_conversation_asks_for_the_settings_its_model_was_loaded_with(monkeypatch, tmp_path):
    constructor, seen, fake = _attach_fixture(monkeypatch)
    await startup.run(attach(tmp_path, local_options=LOADED), tmp_path / 'status.json')
    fake.run.assert_awaited_once()
    assert constructor.call_args.kwargs['model'] == 'Fixture-Model-Q8'
    assert json.loads(seen[0]) == {'model': 'Fixture-Model-Q8', 'options': LOADED}
    assert SESSION_ENV not in os.environ            # scoped to that conversation's launch


@pytest.mark.asyncio
async def test_an_attach_without_load_settings_is_unchanged(monkeypatch, tmp_path):
    constructor, seen, fake = _attach_fixture(monkeypatch)
    await startup.run(attach(tmp_path), tmp_path / 'status.json')
    fake.run.assert_awaited_once()
    assert seen == [None]


@pytest.mark.asyncio
async def test_unknown_load_settings_are_refused_before_the_conversation_opens(monkeypatch, tmp_path):
    constructor, _, _ = _attach_fixture(monkeypatch)
    with pytest.raises(ValueError, match='Unknown MachX setting'):
        await startup.run(attach(tmp_path, local_options={'no_such_setting': 1}), tmp_path / 'status.json')
    constructor.assert_not_called()


@pytest.mark.asyncio
async def test_load_settings_never_apply_to_a_provider_conversation(monkeypatch, tmp_path):
    constructor, _, _ = _attach_fixture(monkeypatch)
    with pytest.raises(ValueError, match='running local model'):
        await startup.run(dict(workspace=str(tmp_path), choice=dict(kind='provider', provider='anthropic',
                                                                    local_options={'temperature': 1.0})),
                          tmp_path / 'status.json')
    constructor.assert_not_called()
