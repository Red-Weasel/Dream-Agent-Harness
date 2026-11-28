"""Synthetic SSE comparisons; these do not qualify any live model or engine."""
import json

import pytest

from test_description_discovery_http import _backend, _call_round, _run, _sse, _text_round, _tool


FINISH = {"answer": "42", "status": "completed", "evidence": ["fixture:answer"]}


@pytest.mark.parametrize("mode", ["auto", "required"])
@pytest.mark.parametrize("discovery", ["default", "descriptions"])
async def test_action_finish_and_surface(mode, discovery):
    backend = _backend([], mode=discovery)
    backend.configure_action_mode(mode)
    events = await _run(backend, [_call_round("action_finish", FINISH)])
    payload = backend._client.payloads[0]
    assert payload["tool_choice"] == mode
    names = [t["function"]["name"] for t in payload["tools"]]
    assert "action_finish" in names and "action_ask" in names
    result = [e.data for e in events if e.kind == "result"][-1]
    assert result["action_terminal"] == {"kind": "finish", **FINISH}
    assert result["action_verified"] is False
    assert len(backend._client.payloads) == 1
    assert [e.data for e in events if e.kind == "assistant_done"] == ["42"]


async def test_required_plain_text_fails_auto_keeps_baseline():
    for mode in ("auto", "required"):
        backend = _backend([])
        backend.configure_action_mode(mode)
        events = await _run(backend, [_text_round("42")])
        result = [e.data for e in events if e.kind == "result"][-1]
        assert result["subtype"] == ("success" if mode == "auto" else "action_protocol_error")
        assert result["is_error"] == (mode == "required")


async def test_terminal_mixed_with_work_rejects_entire_batch():
    executed = []
    backend = _backend([_tool("inspect", executed)])
    backend.configure_action_mode("required")
    calls = [{"index": i, "id": f"c{i}", "function": {"name": name, "arguments": json.dumps(args)}}
             for i, (name, args) in enumerate((("inspect", {}), ("action_finish", FINISH)))]
    events = await _run(backend, [[_sse({"choices": [{"delta": {"tool_calls": calls},
                                                     "finish_reason": "tool_calls"}]}), "data: [DONE]"]])
    assert executed == []
    assert [e.data for e in events if e.kind == "result"][-1]["subtype"] == "action_protocol_error"
    assert len([m for m in backend.messages if m["role"] == "tool"]) == 2


@pytest.mark.parametrize("args", [{}, {**FINISH, "status": "success"}, {**FINISH, "extra": True},
                                  {**FINISH, "evidence": "trust me"}, {**FINISH, "status": []},
                                  {**FINISH, "answer": "\ud800"}, {**FINISH, "evidence": ["\ud800"]}])
async def test_malformed_finish_is_not_success(args):
    backend = _backend([])
    backend.configure_action_mode("required")
    events = await _run(backend, [_call_round("action_finish", args)])
    assert [e.data for e in events if e.kind == "result"][-1]["is_error"]


async def test_ask_is_explicit_and_not_claimed_complete():
    backend = _backend([])
    backend.configure_action_mode("required")
    events = await _run(backend, [_call_round("action_ask", {"question": "Which fixture?"})])
    result = [e.data for e in events if e.kind == "result"][-1]
    assert result["action_terminal"] == {"kind": "ask", "question": "Which fixture?"}
    assert result["action_verified"] is False


async def test_action_mode_cannot_change_after_a_turn():
    backend = _backend([])
    await _run(backend, [_text_round()])
    with pytest.raises(ValueError, match="fresh"):
        backend.configure_action_mode("required")


def test_action_names_cannot_collide():
    backend = _backend([_tool("action_finish", [])])
    with pytest.raises(ValueError, match="reserved"):
        backend.configure_action_mode("required")


def test_unknown_transport_is_rejected_without_downgrade():
    from types import SimpleNamespace
    backend = _backend([])
    backend._transport = SimpleNamespace(api="native-cli")
    with pytest.raises(ValueError, match="unsupported"):
        backend.configure_action_mode("required")
    assert backend.action_mode is None


def test_action_mode_cannot_opt_in_an_ambient_workspace(monkeypatch):
    from dream.core.backends import openai_compat
    backend = _backend([])
    monkeypatch.setattr(openai_compat, '_bound_context', lambda: object())
    with pytest.raises(ValueError, match='isolated evaluation'):
        backend.configure_action_mode('required')
    assert backend.action_mode is None


@pytest.mark.parametrize("finish_reason", ["content_filter", "refusal", "length", "error"])
async def test_non_successful_generation_cannot_finish(finish_reason):
    backend = _backend([])
    backend.configure_action_mode("required")
    reply = _call_round("action_finish", FINISH)
    reply[1] = _sse({"choices": [{"delta": {}, "finish_reason": finish_reason}]})
    events = await _run(backend, [reply])
    result = [e.data for e in events if e.kind == "result"][-1]
    assert result["is_error"]
    assert not result.get("action_terminal")


async def test_recovered_work_is_distinct_from_provider_tool_enforcement():
    executed = []
    backend = _backend([_tool("inspect", executed)], mode="default")
    backend.configure_action_mode("required")
    events = await _run(backend, [_text_round('<invoke name="inspect"></invoke>'),
                                  _call_round("action_finish", FINISH)])
    reports = [e.data for e in events if e.kind == "action_response"]
    assert reports[0]["structured_calls"] == 0
    assert reports[0]["recovered_calls"] == 1
    assert reports[1]["structured_calls"] == 1
    assert executed == [("inspect", {})]


async def test_wrapped_terminal_cannot_close_turn():
    backend = _backend([], mode="descriptions")
    backend.configure_action_mode("required")
    events = await _run(backend, [_call_round("tool_call", {"name": "action_finish", "arguments": FINISH}),
                                  _text_round("done")])
    assert [e.data for e in events if e.kind == "tool_result"][0]["is_error"]
    assert not [e.data for e in events if e.kind == "result"][-1].get("action_terminal")


async def test_terminal_controls_do_not_escape_scope():
    backend = _backend([])
    backend.configure_action_mode("required")
    backend.tool_scope = frozenset({"inspect"})
    assert not {"action_ask", "action_finish"} & {
        t["function"]["name"] for t in backend._request_tools()}
    events = await _run(backend, [_call_round("action_finish", FINISH)])
    assert [e.data for e in events if e.kind == "result"][-1]["is_error"]


async def test_required_rejected_by_server_is_not_retried_as_auto():
    from test_description_discovery_http import _FakeResponse, _FakeStream, _FakeClient
    class RejectResponse(_FakeResponse):
        status_code = 400

        def __init__(self):
            self.status_code = 400

        async def aread(self):
            return b'{"error":{"message":"tool_choice required is unsupported"}}'

    class RejectStream(_FakeStream):
        async def __aenter__(self):
            return RejectResponse()

    class RejectClient(_FakeClient):
        def stream(self, method, url, json=None):
            self.payloads.append(json)
            return RejectStream([])

    backend = _backend([])
    backend.configure_action_mode("required")
    backend._client = RejectClient([])
    events = [e async for e in backend.ask("go")]
    assert len(backend._client.payloads) == 1
    assert backend._client.payloads[0]["tool_choice"] == "required"
    assert [e.data for e in events if e.kind == "result"][-1]["is_error"]


def test_both_arms_have_identical_tools_and_prompt_and_mode_is_read_only():
    from dream.core.action_mode import ACTION_INSTRUCTIONS
    auto, required = _backend([], mode="descriptions"), _backend([], mode="descriptions")
    auto.configure_action_mode("auto")
    required.configure_action_mode("required")
    assert auto._request_tools() == required._request_tools()
    assert auto.messages == required.messages
    required.set_system_prompt("fresh base")
    assert ACTION_INSTRUCTIONS in required.messages[0]["content"]
    with pytest.raises(AttributeError):
        required.action_mode = "auto"


async def test_no_tool_free_salvage_in_action_mode():
    backend = _backend([])
    backend.configure_action_mode("required")
    assert await backend._salvage_reply("fixture stop") == ""


async def test_recovered_terminal_cannot_claim_provider_enforcement():
    backend = _backend([])
    backend.configure_action_mode("required")
    events = await _run(backend, [_text_round('<invoke name="action_ask">'
        '<parameter name="question" string="true">Which fixture?</parameter></invoke>')])
    result = [e.data for e in events if e.kind == "result"][-1]
    assert result["subtype"] == "action_protocol_error"
    assert not result["action_terminal"]


async def test_normal_calls_still_obey_permissions():
    executed = []
    backend = _backend([_tool("inspect", executed)], mode="descriptions")
    backend.configure_action_mode("required")
    async def deny(name, args):
        return False
    backend.permission_cb = deny
    events = await _run(backend, [_call_round("tool_call", {"name": "inspect", "arguments": {}}),
                                  _call_round("action_finish", {**FINISH, "status": "blocked"})])
    assert not executed
    assert [e.data for e in events if e.kind == "tool_result"][0]["is_error"]


async def test_stop_after_response_does_not_accept_terminal():
    import asyncio
    from test_description_discovery_http import _FakeClient
    backend = _backend([])
    backend.configure_action_mode("required")
    backend._client = _FakeClient([_call_round("action_finish", FINISH)])
    events = []
    with pytest.raises(asyncio.CancelledError):
        async for event in backend.ask("go"):
            events.append(event)
            if event.kind == "action_response":
                backend._interrupts.generation += 1
    assert not any(e.kind == "result" for e in events)
    assert not any(m.get("role") == "tool" for m in backend.messages)


async def test_non_unicode_question_is_protocol_error():
    backend = _backend([])
    backend.configure_action_mode("required")
    events = await _run(backend, [_call_round("action_ask", {"question": "\ud800"})])
    assert [e.data for e in events if e.kind == "result"][-1]["subtype"] == "action_protocol_error"
