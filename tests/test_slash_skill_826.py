"""DREAM-826: "/skill-name" invokes the skill, with or without a task, and an unknown command is said in the chat.

The owner, 2026-12-01: he sent "/thinking-out-loud" from the chat, twice. It showed as his message and nothing else
happened. The slash menu lists a skill as "/its-name" but the only form the command reader took was
"/skill its-name <task>"; anything else was "unknown command", printed in the terminal the chat page does not show."""
import asyncio
from io import StringIO
from types import SimpleNamespace

import pytest
from rich.console import Console

from dream.core import invocations, turn_origin
from dream.core.backends.base import Event
from dream.tui.app import App


@pytest.fixture
def skills(monkeypatch, tmp_path):
    root = tmp_path / 'thinking-out-loud'
    root.mkdir()
    skill = SimpleNamespace(name='thinking-out-loud', root=root, description='Think it through together.')
    from dream.skills import loader
    from dream.tools import installed_skill_tools
    monkeypatch.setattr(installed_skill_tools, 'installed', lambda: [skill])
    monkeypatch.setattr(loader, 'load_body', lambda s: 'Procedure: develop the thought together.')
    from dream import mcp_skills, plugins
    monkeypatch.setattr(mcp_skills, 'is_live', lambda name: False)
    monkeypatch.setattr(plugins, 'loaded', lambda: [SimpleNamespace(name='helper', enabled=True, description='d', parts=[])])
    return skill


def app(asked):
    made = App.__new__(App)
    made.engine = SimpleNamespace(store=None)
    output = StringIO()
    made.renderer = SimpleNamespace(console=Console(file=output, force_terminal=False, width=200))
    made.bus = SimpleNamespace(sent=[], publish=lambda ev: made.bus.sent.append(ev))

    async def ask(prompt, origin=None):
        asked.append((prompt, origin))
    made._ask_owner = ask
    return made, output


def test_the_skills_name_alone_invokes_it(skills):
    asked = []
    made, output = app(asked)
    assert asyncio.run(made._command('/thinking-out-loud')) is False
    (prompt, origin), = asked
    assert 'explicitly invoked the enabled skill thinking-out-loud' in prompt
    assert 'Procedure: develop the thought together.' in prompt and 'No task came with it.' in prompt
    assert 'Owner task:' not in prompt
    assert origin == prompt.origin and origin.endswith(':0')            # none of it is the owner's own words
    assert output.getvalue() == '' and made.bus.sent == []              # nothing was refused


def test_the_name_with_a_task_carries_the_task_as_his_words(skills):
    asked = []
    made, _ = app(asked)
    asyncio.run(made._command('/Thinking-Out-Loud  is a 1M window worth it?'))
    (prompt, origin), = asked
    task = 'is a 1M window worth it?'
    assert prompt.endswith('Owner task:\n' + task) and 'No task came with it.' not in prompt
    kind, start, length = origin.rsplit(':', 2)
    assert kind == turn_origin.INVOKED and prompt[int(start):int(start) + int(length)] == task


def test_the_listed_form_takes_no_task_too_and_a_plugin_still_needs_one(skills):
    bare = invocations.expand_invocation('/skill thinking-out-loud')
    assert 'No task came with it.' in bare and bare.origin.endswith(':0')
    assert invocations.named_invocation('helper', 'do the thing').endswith('Owner task:\ndo the thing')
    assert invocations.named_invocation('helper') is None               # a plugin alone is not an invocation
    with pytest.raises(ValueError, match='Add your task'):
        invocations.expand_invocation('/plugin helper')
    assert invocations.named_invocation('nothing-called-this') is None


def test_an_unknown_command_is_said_in_the_chat_as_well(skills):
    asked = []
    made, output = app(asked)
    assert asyncio.run(made._command('/thinking-aloud')) is False
    assert asked == []
    assert 'unknown command: /thinking-aloud  (try /help)' in output.getvalue()
    (event,) = made.bus.sent
    assert isinstance(event, Event) and event.kind == 'system' and 'unknown command: /thinking-aloud' in event.data


def test_a_refused_invocation_is_said_in_the_chat_as_well(skills):
    asked = []
    made, output = app(asked)
    asyncio.run(made._command('/skill not-installed do it'))
    assert asked == [] and 'not enabled in this session' in output.getvalue()
    assert [e.kind for e in made.bus.sent] == ['system'] and 'not enabled in this session' in made.bus.sent[0].data


def test_a_command_reader_with_no_chat_attached_still_answers(skills):
    made = App.__new__(App)
    made.engine = SimpleNamespace(store=None)
    output = StringIO()
    made.renderer = SimpleNamespace(console=Console(file=output, force_terminal=False, width=200))
    asyncio.run(made._command('/nope'))
    assert 'unknown command: /nope' in output.getvalue()


def test_the_handoff_lists_the_task_of_a_long_skill(skills, monkeypatch):
    """The handoff read a user turn's first 2,000 characters; an invoked skill's prompt carries the owner's task
    last, after the whole procedure. A long skill's task was cut, or left out."""
    import sqlite3
    import threading
    from dream.core import handoff
    from dream.skills import loader
    monkeypatch.setattr(loader, 'load_body', lambda s: 'Procedure line. ' * 400)        # 6,400 characters
    task = 'Write it up for whoever picks up the landing burn next.'
    prompt = invocations.named_invocation('thinking-out-loud', task)
    assert len(prompt) > 6_000 and prompt.endswith(task)
    conn = sqlite3.connect(':memory:', check_same_thread=False)
    conn.execute('CREATE TABLE turns (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT, tool_name TEXT)')
    conn.execute("INSERT INTO turns (session_id, role, content, tool_name) VALUES ('s', 'user', ?, NULL)", ('x' * 5_000,))
    conn.execute("INSERT INTO turns (session_id, role, content, tool_name) VALUES ('s', 'user', ?, ?)",
                 (str(prompt), prompt.origin))
    bare = invocations.named_invocation('thinking-out-loud')
    conn.execute("INSERT INTO turns (session_id, role, content, tool_name) VALUES ('s', 'user', ?, ?)",
                 (str(bare), bare.origin))
    store = SimpleNamespace(_lock=threading.Lock(), _conn=conn)
    asked, _, generated = handoff.transcript(store, 's')
    assert asked == ['x' * 2_000, task]             # an ordinary turn is still read in part; the task is whole
    assert generated == 2                           # the invocation with no task adds no words of his
