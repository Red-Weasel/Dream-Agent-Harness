"""Sandman's tools are there when Sandman tells the model to use them (DREAM-803).

The owner's Codex, 2026-11-29, in a conversation with his own tool preset active: Dream told it Sandman was on
and to call sandman_advise; it looked the tool up and called it, and both were answered that no such tool
exists. The preset keeps only the tool groups it lists, and Sandman's were not among them: Dream's own note
sent the model to a tool Dream had taken away.

What must hold: no preset removes Sandman's two tools; while Sandman is on at the session's start, the agent
tools its routing hands work off with are kept too, and with Sandman off the preset decides them as before; a
bot still has none of Sandman's; and the note names only what the conversation has."""
from types import SimpleNamespace

import pytest

from dream import presets
from dream.core import sandman
from dream.tools import registry
from dream.tools.agent_tools import AGENT_TOOL_NAMES
from dream.tools.sandman_tools import SANDMAN_TOOL_NAMES

# The shape of the owner's preset: a few tool groups, made before Sandman and the agents existed.
LEAN = {"skills": [], "tools": ["files", "web", "project", "questions"], "mcp": [], "plugins": []}


@pytest.fixture
def lean(monkeypatch):
    monkeypatch.setattr(registry, "_load_custom_tools", lambda: ([], []))
    monkeypatch.setattr(presets, "_SESSION", presets._normal("Software Development", LEAN))


def names(**options):
    return {tool.name for tool in registry.build(**options)["tools"]}


@pytest.mark.parametrize("switched_on", [True, False])
def test_no_preset_removes_sandmans_two_tools(lean, monkeypatch, switched_on):
    monkeypatch.setattr(sandman, "on", lambda: switched_on)
    built = names()
    assert SANDMAN_TOOL_NAMES <= built, "on, he is told to call them; off, to call them when the owner asks"
    assert "cron_create" not in built and "media_create" not in built, "the preset still does its narrowing"


def test_while_sandman_is_on_the_agent_tools_its_routing_uses_are_kept(lean, monkeypatch):
    monkeypatch.setattr(sandman, "on", lambda: True)
    assert AGENT_TOOL_NAMES <= names()
    monkeypatch.setattr(sandman, "on", lambda: False)
    assert not AGENT_TOOL_NAMES & names(), "with Sandman off the preset decides them, as before"


def test_a_switch_that_cannot_be_read_is_off_for_the_agent_tools_and_never_costs_sandmans(lean, monkeypatch):
    def broken():
        raise OSError("settings unreadable")
    monkeypatch.setattr(sandman, "on", broken)
    built = names()
    assert SANDMAN_TOOL_NAMES <= built and not AGENT_TOOL_NAMES & built


def test_a_bot_still_has_none_of_sandmans(lean, monkeypatch):
    monkeypatch.setattr(sandman, "on", lambda: True)
    assert not SANDMAN_TOOL_NAMES & names(exclude=frozenset(SANDMAN_TOOL_NAMES))


def test_without_a_preset_nothing_changes(monkeypatch):
    monkeypatch.setattr(registry, "_load_custom_tools", lambda: ([], []))
    monkeypatch.setattr(presets, "_SESSION", None)
    monkeypatch.setattr(sandman, "on", lambda: False)
    assert SANDMAN_TOOL_NAMES | AGENT_TOOL_NAMES <= names()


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
