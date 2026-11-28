"""DREAM-640 (owner, 2026-11-19): Dream learns from the provider which model answered.

[feedback] Each provider's answer
names the model that produced it; Dream dropped that, and some transports echoed Dream's own requested name back.
"""
import json
from types import SimpleNamespace

from dream.core.backends.transports.gemini import GeminiTransport
from dream.core.backends.transports.native import REPORTED_MODEL, chunk


async def _lines(transport, events, model):
    async def feed():
        for event in events:
            yield event
    return [json.loads(line[6:]) async for line in transport.translate(feed(), model) if line.startswith("data: {")]


def test_the_helper_carries_a_reported_model_only_when_there_is_one():
    assert REPORTED_MODEL not in json.loads(chunk({"content": "x"})[6:])
    assert json.loads(chunk({"content": "x"}, model="gemini-4-neon")[6:])[REPORTED_MODEL] == "gemini-4-neon"


async def test_googles_answer_names_the_model_and_the_requested_variant_is_not_taken_for_it():
    transport = GeminiTransport.__new__(GeminiTransport)
    transport.api = "gemini"
    events = [{"modelVersion": "gemini-4-neon", "candidates": [{"content": {"parts": [{"text": "OK"}]}}]},
              {"modelVersion": "gemini-4-neon", "candidates": [{"finishReason": "STOP", "content": {"parts": []}}],
               "usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 1}}]
    lines = await _lines(transport, events, "gemini-4-neon-low")
    assert lines and all(line[REPORTED_MODEL] == "gemini-4-neon" for line in lines)
    assert "gemini-4-neon-low" not in json.dumps([line.get(REPORTED_MODEL) for line in lines])


async def test_an_answer_that_names_no_model_reports_none():
    transport = GeminiTransport.__new__(GeminiTransport)
    transport.api = "gemini"
    lines = await _lines(transport, [{"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "OK"}]}}]}], "m")
    assert lines and all(REPORTED_MODEL not in line for line in lines)


def _backend(transport=None, model="asked-for"):
    from dream.core.backends.openai_compat import OpenAICompatBackend
    backend = OpenAICompatBackend.__new__(OpenAICompatBackend)
    backend.model, backend._transport = model, transport
    backend.reported_model = backend.reported_for = None
    return backend


def test_the_backend_keeps_what_the_provider_said_and_never_the_name_it_asked_for():
    translating = SimpleNamespace()                       # a transport that translates: its `model` echoes the request
    backend = _backend(translating)
    backend._note_reported_model({"model": "asked-for", "choices": []}, "asked-for")
    assert backend.model_identity() == {"requested": "asked-for", "reported": None, "agrees": None}
    backend._note_reported_model({"model": "asked-for", REPORTED_MODEL: "real-model-2026-01"}, "asked-for")
    assert backend.model_identity() == {"requested": "asked-for", "reported": "real-model-2026-01", "agrees": False}


def test_a_plain_chat_endpoints_own_model_field_is_the_providers_word():
    for transport in (None, SimpleNamespace(passes_model=True)):
        backend = _backend(transport, model="gpt-x")
        backend._note_reported_model({"model": "gpt-x-2026-02-01", "choices": []}, "gpt-x")
        assert backend.model_identity() == {"requested": "gpt-x", "reported": "gpt-x-2026-02-01", "agrees": True}


def test_agreement_allows_a_date_a_level_or_a_prefix_and_nothing_else():
    backend = _backend(SimpleNamespace())
    for requested, reported, agrees in (("gemini-4-neon-low", "gemini-4-neon", True), ("claude-haiku-4-5", "claude-haiku-4-5-20251001", True),
                                        ("models/gemini-3", "gemini-3", True), ("giant-model", "claude-opus-5-5", False)):
        backend.model = requested
        backend._note_reported_model({REPORTED_MODEL: reported}, requested)
        assert backend.model_identity()["agrees"] is agrees, (requested, reported)


def test_a_report_made_for_another_model_is_not_this_models_and_junk_is_not_kept():
    backend = _backend(SimpleNamespace())
    backend._note_reported_model({REPORTED_MODEL: "model-a-real"}, "model-a")
    backend.model = "model-b"                              # the owner switched models: nothing confirmed yet
    assert backend.model_identity() == {"requested": "model-b", "reported": None, "agrees": None}
    for junk in ("", "   ", "x" * 201, "bad\\x00name".encode().decode("unicode_escape"), 7, None, ["m"]):
        backend._note_reported_model({REPORTED_MODEL: junk}, "model-b")
    assert backend.model_identity()["reported"] is None


def test_the_claude_backend_keeps_the_leads_reported_model_and_no_placeholder():
    from dream.core.backends.anthropic import AnthropicBackend
    backend = AnthropicBackend.__new__(AnthropicBackend)
    backend.model = None                                   # the provider's default: Dream named nothing
    assert backend.model_identity() == {"requested": None, "reported": None, "agrees": None}
    backend._note_reported_model("claude-fable-5-2")
    backend._note_reported_model("<synthetic>")            # the SDK's own placeholder is not a model
    assert backend.model_identity() == {"requested": None, "reported": "claude-fable-5-2", "agrees": None}
    backend.model = "claude-opus-5-5"                      # switched: the earlier report says nothing about this one
    assert backend.model_identity()["reported"] is None
    backend._note_reported_model("claude-opus-5-5-20261001")
    assert backend.model_identity() == {"requested": "claude-opus-5-5", "reported": "claude-opus-5-5-20261001", "agrees": True}


async def test_a_whole_turn_leaves_the_backend_knowing_what_the_provider_called_the_model(monkeypatch):
    from test_backend_resilience import _hosted, _ScriptedClient, _sse
    backend = _hosted(monkeypatch)                         # a plain chat endpoint: its own `model` field is its word
    assert backend.model_identity() == {"requested": "m", "reported": None, "agrees": None}
    backend._client = _ScriptedClient([[
        _sse({"model": "m-2026-03-01", "choices": [{"delta": {"content": "hello"}, "finish_reason": "stop"}]}),
        "data: [DONE]"]])
    events = [event async for event in backend.ask("hi")]
    assert not [e for e in events if e.kind == "error"]
    assert backend.model_identity() == {"requested": "m", "reported": "m-2026-03-01", "agrees": True}


def test_a_command_line_stream_names_the_model_only_where_it_really_does():
    from dream.core.backends.cli_agent import CliAgentBackend, adapter_for
    gemini, codex, grok = adapter_for("gemini"), adapter_for("codex"), adapter_for("grok")
    assert gemini.reported_model({"type": "init", "session_id": "s", "model": "gemini-4-neon"}) == "gemini-4-neon"
    assert gemini.reported_model({"type": "message", "role": "assistant", "content": "I am gemini-9"}) is None
    assert gemini.reported_model({"event": "init", "init": {"model": "gemini-4-hydrogen"}}) == "gemini-4-hydrogen"
    assert codex.reported_model({"type": "thread.started", "thread_id": "t"}) is None
    assert grok.reported_model({"type": "end", "sessionId": "abc"}) is None
    backend = CliAgentBackend.__new__(CliAgentBackend)
    backend.model = "gemini-4-neon-low"
    assert backend.model_identity() == {"requested": "gemini-4-neon-low", "reported": None, "agrees": None}
    backend._note_reported_model(codex.reported_model({"type": "turn.started"}))      # names nothing: stays unconfirmed
    assert backend.model_identity()["reported"] is None
    backend._note_reported_model(gemini.reported_model({"type": "init", "model": "gemini-4-neon"}))
    assert backend.model_identity() == {"requested": "gemini-4-neon-low", "reported": "gemini-4-neon", "agrees": True}


def test_the_window_is_told_when_the_identity_becomes_known_or_changes_and_not_otherwise():
    from dream.tui.app import App
    sent, now = [], [{"requested": "m", "reported": None, "agrees": None}]
    app = SimpleNamespace(engine=SimpleNamespace(model_identity=lambda: dict(now[0])),
                          bus=SimpleNamespace(publish=sent.append))
    App._publish_model_identity(app)
    App._publish_model_identity(app)
    assert sent == []                                      # no provider has named a model: nothing to say
    now[0] = {"requested": "m", "reported": "m-1", "agrees": True}
    App._publish_model_identity(app)
    App._publish_model_identity(app)
    now[0] = {"requested": "other", "reported": None, "agrees": None}      # the model was changed: not confirmed any more
    App._publish_model_identity(app)
    App._publish_model_identity(app)
    assert [(e.kind, e.data["reported"]) for e in sent] == [("model_identity", "m-1"), ("model_identity", None)]
    app.engine = SimpleNamespace()                         # an engine that cannot say: nothing sent, nothing raised
    App._publish_model_identity(app)
    assert len(sent) == 2


async def test_a_whole_claude_turn_keeps_the_leads_model_and_not_a_helpers():
    import asyncio

    from claude_agent_sdk import AssistantMessage, SystemMessage, TextBlock
    from test_claude_midturn_447 import ScriptedClient, collect, terminal
    from dream.core.backends.anthropic import AnthropicBackend
    backend = AnthropicBackend(system_prompt='', mcp_server=None, preapproved_tool_ids=[], agents=None,
                               permission_cb=None, model=None)
    backend.client = ScriptedClient()
    turn = asyncio.create_task(collect(backend.ask('hello')))
    for message in (SystemMessage(subtype='init', data={'session_id': 'fixture', 'model': 'claude-fable-5-2'}),
                    AssistantMessage(content=[TextBlock('from a helper')], model='claude-haiku-5-5', parent_tool_use_id='toolu_1'),
                    AssistantMessage(content=[TextBlock('hello')], model='claude-fable-5-2'),
                    AssistantMessage(content=[TextBlock('note')], model='<synthetic>'),
                    terminal()):
        backend.client.queue.put_nowait(message)
    events = await turn
    assert [e.data['is_error'] for e in events if e.kind == 'result'] == [False]
    # asked for the provider's default (no name): Dream now knows what that default is
    assert backend.model_identity() == {"requested": None, "reported": "claude-fable-5-2", "agrees": None}


def test_the_model_is_told_the_reported_name_only_once_there_is_one():
    from dream.core.engine import Engine
    engine = Engine.__new__(Engine)
    engine.model = "giant-model"
    engine.backend = SimpleNamespace(model_identity=lambda: {"requested": "giant-model", "reported": None, "agrees": None})
    assert engine._runtime_identity_note() == ""
    engine.backend = SimpleNamespace(model_identity=lambda: {"requested": "giant-model", "reported": "claude-opus-5-5", "agrees": False})
    note = engine._runtime_identity_note()
    assert "`claude-opus-5-5`" in note and "Dream asked for `giant-model`" in note and "not the same model" in note
    assert "give the provider-reported name" in note
    engine.backend = SimpleNamespace()                    # a backend that cannot say
    assert engine.model_identity() == {"requested": "giant-model", "reported": None, "agrees": None}
    assert engine._runtime_identity_note() == ""
