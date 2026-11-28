"""Local recovery immediately updates working-context estimates, never usage."""
import json
from pathlib import Path
import re
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from dream.core import session_recovery
from dream.gui.bus import EventBus
from dream.tui.app import App
from test_session_recovery import engine, populate


@pytest.mark.parametrize('operation', ['compact', 'reset'])
def test_recovery_updates_runtime_report_and_emits_estimate_without_stats(engine, operation):
    backend = engine.backend
    populate(backend)
    backend._last_prompt_tokens = 205000
    backend.context_report = {'input_tokens': 205000, 'window': 225000, 'remaining': -1}
    backend._anchor = (0, 0)
    emitted = []
    app = SimpleNamespace(engine=engine, bus=EventBus(),
        _context_idle=lambda **kwargs: None, _render_event=emitted.append)
    result = App._session_recovery(app, operation)
    report = engine.runtime_status()['context']
    assert result['context'] == report == backend.context_report
    assert report['estimated'] is True and report['source'] == 'current_working_context'
    assert 0 < report['input_tokens'] < 205000
    assert backend._last_prompt_tokens == 0
    assert [event.data for event in emitted if event.kind == 'context_budget'] == [report]
    assert not any(event.kind in {'stats', 'result', 'usage'} for event in emitted)
    assert engine.store.session_turns(engine.session_id) == []


def test_compacted_history_replaces_old_report_even_without_another_request(engine):
    backend = engine.backend
    backend.context_report = {'input_tokens': 205000, 'window': 225000}
    backend._last_prompt_tokens = 205000
    backend.messages.append({'role': 'user', 'content': 'Short local handoff'})
    backend._compacted()
    assert backend.context_report['estimated']
    assert backend.context_report['input_tokens'] < 205000
    assert backend._last_prompt_tokens == 0


def test_accepted_context_rewrite_refreshes_report_without_a_request(engine):
    backend = engine.backend
    backend.context_report = {'input_tokens': 205000, 'window': 225000}
    result = SimpleNamespace(messages=backend.messages[:1], record={'revision': 1}, notice='Rewritten')
    backend._accept_context_maintenance(result)
    assert backend.context_report['estimated']
    assert backend.context_report['input_tokens'] < 205000


def test_handoff_app_emits_updated_context_without_model_stats(engine):
    from dream.core.backends.base import Event
    emitted = []
    def handoff():
        engine.backend.messages = engine.backend.messages[:1]
        engine.backend._compacted()
        return [Event('system', 'Handoff saved.')]
    engine.fresh_start = handoff
    app = SimpleNamespace(engine=engine, _render_event=emitted.append)
    result = App._fresh_start(app)
    assert result == {'notices': ['Handoff saved.']}
    assert [event.kind for event in emitted] == ['system', 'context_budget']
    assert emitted[-1].data == engine.runtime_status()['context']


@pytest.mark.skipif(shutil.which('node') is None, reason='Node required for actual chip renderer')
def test_budget_chip_renders_estimate_and_rejects_invalid_values():
    source = Path('dream/gui/static/chat-workbench.js').read_text()
    function = re.search(r'  function contextBudget\(report\)\{.*?\n  \}', source, re.S).group()
    assert "if(m.kind==='context_budget')contextBudget(d);" in source
    script = "const ctx={};\n" + function + """
contextBudget({input_tokens:11000,window:225000,method:'calibrated estimate'});
const good={...ctx};
contextBudget({input_tokens:NaN,window:225000});
contextBudget({input_tokens:100,window:0});
if(JSON.stringify(ctx)!==JSON.stringify(good))throw Error('Invalid report changed meter');
console.log(JSON.stringify(ctx));
"""
    result = subprocess.run(['node', '-e', script], capture_output=True, text=True, check=True)
    chip = json.loads(result.stdout)
    assert chip['textContent'] == 'ctx ~4.9%'
    assert 'Estimated working context:' in chip['title']
    assert '11,000 / 225,000 tokens' in chip['title']
