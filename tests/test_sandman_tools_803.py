"""Sandman's tools are there when Sandman tells the model to use them (DREAM-803).

The owner's Codex, 2026-11-29, in a conversation with his own tool preset active: Dream told it Sandman was on
and to call sandman_advise; it looked the tool up and called it, and both were answered that no such tool
exists. The preset kept only the tool groups it listed, and Sandman's were not among them: Dream's own note
sent the model to a tool Dream had taken away. Skill presets are gone (DREAM-818), so nothing narrows the tools
any more.

What must hold: every session has Sandman's two tools and the agent tools its routing hands work off with,
whatever the Sandman switch says or whether it can be read; a bot still has none of Sandman's; and the note names
only what the conversation has."""
from types import SimpleNamespace

import pytest

from dream.core import sandman
from dream.tools import registry
from dream.tools.agent_tools import AGENT_TOOL_NAMES
from dream.tools.sandman_tools import SANDMAN_TOOL_NAMES


@pytest.fixture(autouse=True)
def _no_custom_tools(monkeypatch):
    monkeypatch.setattr(registry, "_load_custom_tools", lambda: ([], []))


def names(**options):
    return {tool.name for tool in registry.build(**options)["tools"]}


def _unreadable():
    raise OSError("settings unreadable")


@pytest.mark.parametrize("switch", [lambda: True, lambda: False, _unreadable])
def test_every_session_has_sandmans_tools_and_the_agent_tools(monkeypatch, switch):
    monkeypatch.setattr(sandman, "on", switch)
    built = names()
    assert SANDMAN_TOOL_NAMES | AGENT_TOOL_NAMES <= built
    assert {"cron_create", "media_create"} <= built, "nothing narrows the tools"


def test_a_bot_still_has_none_of_sandmans(monkeypatch):
    monkeypatch.setattr(sandman, "on", lambda: True)
    assert not SANDMAN_TOOL_NAMES & names(exclude=frozenset(SANDMAN_TOOL_NAMES))


# ------------------------------------------------------------------------------------------------- the note

@pytest.fixture
def helpers(monkeypatch, tmp_path):
    monkeypatch.setattr(sandman, "on", lambda: True)
    monkeypatch.setattr(sandman, "auto", lambda: True)
    monkeypatch.setattr(sandman, "candidates", lambda kind, **kw: ([{"model_label": "Grok 4.7"}], []))
    monkeypatch.setattr(sandman, "_helper_names", lambda rows: "Grok 4.7")


def test_the_note_mentions_handing_work_off_only_when_the_conversation_can(helpers):
    with_agents, mark = sandman.model_note("codex", "gpt-6.2-sol", told=None, present=False)
    assert "call agent_start without provider and model" in with_agents
    without, other = sandman.model_note("codex", "gpt-6.2-sol", told=None, present=False, routing=False)
    assert "agent_start" not in without and "Models that can be asked now: Grok 4.7." in without
    assert "sandman_advise" in without, "advice and checking are still his"
    assert mark != other, "a conversation that gains or loses the agent tools is told again"


def _backend(tools, told=None):
    from dream.core.backends import openai_compat
    backend = SimpleNamespace(tools_by_name={name: object() for name in tools}, messages=[], _sandman_told=told,
                              provider=SimpleNamespace(key="codex"), model="gpt-6.2-sol")
    return openai_compat, backend


@pytest.mark.parametrize("tools, said", [
    (("read_file", "sandman_advise", "sandman_verify", "agent_start"), "agent_start"),
    (("read_file", "sandman_advise", "sandman_verify"), "sandman_advise"),
    (("read_file",), None),                         # a conversation without the tools is told nothing about them
    (("read_file", "sandman_advise"), None),
])
def test_dream_never_tells_a_model_to_call_a_sandman_tool_it_does_not_have(helpers, monkeypatch, tools, said):
    openai_compat, backend = _backend(tools)
    monkeypatch.setattr(openai_compat, "_bound_context", lambda: SimpleNamespace(bot=None, sandman=object()))
    monkeypatch.setattr(openai_compat, "active_worker", lambda: None)
    sync = next(cls for cls in vars(openai_compat).values()
                if isinstance(cls, type) and "_sandman_sync" in vars(cls))._sandman_sync
    sync(backend)
    notes = [m["content"] for m in backend.messages]
    if said is None:
        assert notes == []
    else:
        assert len(notes) == 1 and said in notes[0]
        assert ("agent_start" in notes[0]) is ("agent_start" in tools)
