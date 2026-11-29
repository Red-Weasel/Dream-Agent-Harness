"""DREAM-739 (the owner, 2026-11-22: [feedback]): Sandman's two tools
for the main model, the approval question, what the model is told and when, the workers view, the count, and the
/sandman command. Model-free: a helper's answer and the main model's replies are stand-ins; no account is touched."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from lease_isolation import isolated_lease_dir  # noqa: F401  (leases under tmp_path, never the live folder)

from dream import config
from dream.core import policy, sandman
from dream.core.backends.base import Event
from dream.tools import registry, sandman_tools
from dream.tools.context import ToolContext, bind_context
from test_backend_resilience import _ScriptedClient, _backend, _multi_call_round, _text_round

TABLES = {"anthropic": [{"id": "claude-fable-5-2", "label": "Fable 5.2", "efforts": []}],
          "codex": [{"id": "gpt-6-astra", "label": "Astra 6", "efforts": []}]}


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(sandman, "_models", lambda provider: [dict(row) for row in TABLES.get(provider, [])])
    monkeypatch.setattr(sandman, "_signed_in", lambda provider: provider in TABLES)
    monkeypatch.setattr(sandman, "_served", lambda: None)
    monkeypatch.setattr(sandman, "_room", lambda provider, model: 400000)
    sandman._SEEN.clear()
    return tmp_path


def said(result):
    return "".join(block.get("text", "") for block in result["content"])


def test_both_tools_are_built_in_listed_in_one_line_and_take_no_required_argument():
    names = set(registry.build()["names"])
    assert sandman_tools.SANDMAN_TOOL_NAMES <= names
    from dream.core.tool_one_liners import ONE_LINERS
    assert ONE_LINERS["sandman_advise"] == "another model reads this conversation and advises"
    assert ONE_LINERS["sandman_verify"] == "another model checks your finished work"
    for tool in sandman_tools.SANDMAN_TOOLS:
        assert tool.input_schema == {"type": "object", "additionalProperties": False, "properties": {"helper": {
            "type": "string", "maxLength": 120, "description": tool.input_schema["properties"]["helper"]["description"]}}}
        assert "whole conversation automatically" in tool.description
    assert sandman_tools.SANDMAN_TOOL_NAMES <= policy.builtin_names()      # a self-built tool cannot take the name


def test_the_owner_is_asked_before_each_call_in_every_mode_until_auto_sandman_is_on(home):
    for mode in ("ask", "accept-edits", "auto", "plan"):
        for name in ("sandman_advise", "mcp__dream__sandman_verify"):
            assert policy.decide(name, {}, mode, home) == (
                "ask", "Sandman: ask another of your models for help (uses that account)"), (mode, name)
    sandman.set_on(True)                                   # on is not the approval
    assert policy.decide("sandman_advise", {}, "auto", home)[0] == "ask"
    sandman.set_auto(True)
    for mode in ("ask", "accept-edits", "auto", "plan"):
        assert policy.decide("sandman_advise", {}, mode, home) == ("allow", "Auto Sandman is on"), mode
    sandman.set_on(False)                                  # turning Sandman off takes the approval with it
    assert policy.decide("sandman_verify", {}, "auto", home)[0] == "ask"


@pytest.mark.asyncio
async def test_a_call_goes_to_the_owners_conversation_only_and_returns_what_the_helper_said(home):
    asked = []
    async def binding(kind, helper):
        asked.append((kind, helper))
        return {"text": "Sandman · Astra 6 · Reviewed\nIts advice:\nRead the failing test first."}
    owner = ToolContext(None, None, None, "owner", workspace=home, sandman=binding)
    with bind_context(owner):
        result = await sandman_tools.sandman_advise.handler({})
        assert not result.get("is_error") and said(result).startswith("Sandman · Astra 6 · Reviewed\nIts advice:")
        await sandman_tools.sandman_verify.handler({"helper": "  Grok 4.7 "})
        for bad in ({"question": "what now"}, {"helper": 7}, "advise me"):
            refused = await sandman_tools.sandman_advise.handler(bad)
            assert refused.get("is_error") and "takes no arguments" in said(refused) or "helper is the name" in said(refused)
    assert asked == [("advise", None), ("verify", "Grok 4.7")]
    for context in (ToolContext(None, None, None, "bot", workspace=home, sandman=binding, bot=object()),
                    ToolContext(None, None, None, "other", workspace=home)):
        with bind_context(context):
            refused = await sandman_tools.sandman_advise.handler({})
        assert refused.get("is_error") and "not available to a bot or a sub-agent" in said(refused)
    assert len(asked) == 2


@pytest.mark.asyncio
async def test_the_main_model_is_told_once_before_the_owners_message_and_again_only_when_it_changes(home):
    sandman.save([{"provider": "codex", "model": "gpt-6-astra", "role": "review"}])
    async def binding(kind, helper):
        return {"text": "unused"}
    owner = ToolContext(None, None, None, "owner", workspace=home, sandman=binding)
    b = _backend(tools=sandman_tools.SANDMAN_TOOLS)       # DREAM-803: the note is for a conversation that has them
    b._client = _ScriptedClient([_text_round("ok")])
    def notes(payload):
        return [m["content"] for m in payload["messages"] if m.get("name") == "dream_live_state"]
    async def turn(text):
        with bind_context(owner):
            async for _ in b.ask(text):
                pass
        return b._client.payloads[-1]
    assert notes(await turn("first")) == []                               # off: the model is told nothing
    sandman.set_on(True)
    payload = await turn("second")
    told = notes(payload)
    assert len(told) == 1 and told[0].startswith("[Dream, not from the user: Sandman is on.")
    assert "Models that can be asked now: Astra 6 (review and verify)." in told[0] and "Dream asks the owner to allow each call" in told[0]
    order = [m.get("name") or m["role"] for m in payload["messages"]]
    assert order.index("dream_live_state") < len(order) - 1 and payload["messages"][-1]["role"] == "user"   # before his message
    assert payload["messages"][0] == {"role": "system", "content": "s"}  # the opening instructions are untouched
    assert len(notes(await turn("third"))) == 1                           # not repeated
    sandman.set_auto(True)
    assert "they go without asking" in notes(await turn("fourth"))[-1]    # the approval changed: told
    b.messages[:] = [m for m in b.messages if m.get("name") != "dream_live_state"]      # a compaction took the notes
    assert len(notes(await turn("fifth"))) == 1                           # told again
    sandman.set_on(False)
    assert notes(await turn("sixth"))[-1].startswith("[Dream, not from the user: Sandman is now off.")
    assert len(notes(await turn("seventh"))) == 2                         # and nothing more after that
    # a sub-agent or a bot conversation is told nothing
    other = _backend()
    other._client = _ScriptedClient([_text_round("ok")])
    sandman.set_on(True)
    with bind_context(ToolContext(None, None, None, "bot", workspace=home, sandman=binding, bot=object())):
        async for _ in other.ask("hello"):
            pass
    assert notes(other._client.payloads[-1]) == []


@pytest.mark.asyncio
async def test_the_models_call_runs_and_the_advice_is_what_it_reads_next(home):
    held = []
    async def binding(kind, helper):
        held.append(sandman.transcript(list(b.messages), room=10 ** 6)[0])      # the conversation as it stands now
        return {"text": "Sandman · Astra 6 · Reviewed\nIts advice:\nRead the failing test first."}
    owner = ToolContext(None, None, None, "owner", workspace=home, sandman=binding)
    b = _backend(tools=sandman_tools.SANDMAN_TOOLS)
    b._client = _ScriptedClient([_multi_call_round(1, "sandman_advise"), _text_round("I will read the failing test.")])
    events = []
    with bind_context(owner):
        async for event in b.ask("fix the build"):
            events.append(event)
    second = b._client.payloads[1]["messages"]
    result = next(m for m in second if m["role"] == "tool")
    assert result["content"].startswith("Sandman · Astra 6 · Reviewed\nIts advice:\nRead the failing test first.")
    assert [e.data for e in events if e.kind == "tool_use"][0]["name"] == "sandman_advise"
    # what a helper would be handed at that moment: the owner's request and the model's own call for advice
    assert held == ["=== THE PERSON ===\nfix the build\n\n=== MAIN MODEL CALLED sandman_advise ===\n{}"]


@pytest.mark.asyncio
async def test_the_engine_hands_over_the_whole_conversation_shows_the_helper_and_counts_it(home, monkeypatch):
    from dream.core.engine import Engine
    sandman.save([{"provider": "codex", "model": "gpt-6-astra"}])
    seen, shown, counted = {}, [], []
    async def helper(row, system, user, *, session_id):
        seen.update(model=row["model"], user=user, session=session_id)
        return {"text": "Do the small fix.", "usage": {"prompt_tokens": 700, "completion_tokens": 20}, "source": "provider"}
    monkeypatch.setattr(sandman, "ask", helper)
    monkeypatch.setattr(sandman.consult, "__kwdefaults__", {**sandman.consult.__kwdefaults__, "asker": helper})
    messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "Make the importer skip blank lines."},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "function": {"name": "sandman_advise", "arguments": "{}"}}]}]
    engine = SimpleNamespace(backend=SimpleNamespace(messages=messages), model="Qwen3.8-Flash", session_id="s9",
                             provider=SimpleNamespace(key="machx", label="MachX"), emit=shown.append,
                             runtime_meter=SimpleNamespace(usage=lambda usage, phase: counted.append((usage, phase))))
    result = await Engine._sandman_consult(engine, "advise")
    assert result["line"] == "Sandman · Astra 6 · Reviewed" and result["text"].endswith("Its advice:\nDo the small fix.")
    assert seen["model"] == "gpt-6-astra" and seen["session"] == "s9"
    assert seen["user"].startswith("The main model is Local Qwen3.8-Flash.") and "=== THE PERSON ===\nMake the importer skip blank lines." in seen["user"]
    assert all(isinstance(event, Event) and event.kind == "agent_activity" for event in shown)
    assert [(e.data["agent"], e.data["kind"], e.data.get("status")) for e in shown] == [
        ("Sandman · Astra 6", "status", "running"), ("Sandman · Astra 6", "response", None), ("Sandman · Astra 6", "status", "completed")]
    assert counted == [({"prompt_tokens": 700, "completion_tokens": 20}, "sandman:codex:gpt-6-astra")]
    assert sandman.usage_summary(session="s9")[0]["tokens"] == 720
    # a session whose conversation Dream does not hold (a native CLI) says so plainly and asks nobody
    native = SimpleNamespace(backend=SimpleNamespace(), model="m", session_id="s", provider=SimpleNamespace(key="anthropic", label="Claude"),
                             emit=None, runtime_meter=None)
    away = await Engine._sandman_consult(native, "verify")
    assert away["outcome"] == "unavailable" and away["text"].startswith("Sandman · Unavailable (this kind of session cannot hand")


@pytest.mark.asyncio
async def test_the_sandman_command_turns_it_on_and_off_and_says_who_is_asked(home):
    from dream.tui.app import App
    printed, prompts, origins = [], [], []
    async def ask_owner(text, origin=None):
        prompts.append(text)
        origins.append(origin)
    app = SimpleNamespace(renderer=SimpleNamespace(console=SimpleNamespace(print=lambda text, **kw: printed.append(text)),
                                                   error=printed.append), _ask_owner=ask_owner)
    sandman.save([{"provider": "codex", "model": "gpt-6-astra", "role": "review"},
                  {"provider": "anthropic", "model": "claude-fable-5-2", "on": False}])
    await App._sandman_command(app, "")
    assert printed[0].startswith("Sandman is off.") and "/sandman on" in printed[0]
    printed.clear()
    await App._sandman_command(app, "on")
    assert printed == ["Sandman is on. Auto Sandman is off: Dream asks you to allow each call.",
                       "  1. ChatGPT · Astra 6, review and verify", "Choose helpers and roles in Settings, Sandman."]
    assert (sandman.on(), sandman.auto()) == (True, False)
    printed.clear()
    await App._sandman_command(app, "auto on")
    assert printed[0] == "Sandman is on and Auto Sandman is on: your main model may ask the models below without asking you."
    await App._sandman_command(app, "off")
    assert (sandman.on(), sandman.auto()) == (False, False)
    printed.clear()
    await App._sandman_command(app, "sideways")
    assert printed == ["usage: /sandman [on | off | auto on | auto off | ask | verify]"]
    await App._sandman_command(app, "ask")
    await App._sandman_command(app, "verify")
    assert "call sandman_advise" in prompts[0] and "call sandman_verify" in prompts[1]
    assert origins == ["dream:sandman", "dream:sandman"]                   # Dream's sentence, logged as Dream's
    from dream.tui.terminal_commands import COMMANDS
    assert "sandman" in COMMANDS
