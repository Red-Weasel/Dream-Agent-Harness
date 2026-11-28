"""Model-free regressions for the observed `call` envelope; no shell is run."""
import pytest

from test_description_discovery_http import _backend, _call_round, _results, _run, _text_round, _tool


async def test_call_envelope_runs_inner_tool_once_and_preserves_wire_history():
    calls = []
    backend = _backend([_tool("run_bash", calls, required=("command",))], mode="descriptions")
    events = await _run(backend, [
        _call_round("call", {"name": "run_bash", "arguments": {"command": "fixture"}}, "outer"),
        _text_round(),
    ])
    assert calls == [("run_bash", {"command": "fixture"})]
    assert _results(events)[0]["name"] == "run_bash"
    assert _results(events)[0]["id"] == "outer"
    history = backend._client.payloads[1]["messages"]
    invocation = next(m for m in history if m.get("tool_calls"))
    assert invocation["tool_calls"][0]["function"]["name"] == "call"


async def test_registered_call_wins_over_compatibility_envelope():
    calls = []
    backend = _backend([_tool("call", calls), _tool("run_bash", calls)], mode="descriptions")
    args = {"name": "run_bash", "arguments": {"command": "fixture"}}
    events = await _run(backend, [_call_round("call", args), _text_round()])
    assert calls == [("call", args)]
    assert _results(events)[0]["name"] == "call"


@pytest.mark.parametrize("args", [
    {"name": "run_bash", "arguments": [], "command": "fixture"},
    {"name": "run_bash", "arguments": "not json"},
    {"name": "tool_call", "arguments": {"name": "run_bash", "arguments": {}}},
    {"name": "call", "arguments": {"name": "run_bash", "arguments": {}}},
    {"name": "run_bash", "arguments": {}},
])
async def test_bad_envelope_never_reaches_handler(args):
    calls = []
    backend = _backend([_tool("run_bash", calls, required=("command",))], mode="descriptions")
    events = await _run(backend, [_call_round("call", args), _text_round()])
    assert calls == []
    assert _results(events)[0]["is_error"]


async def test_lookup_through_the_envelope_answers_and_runs_nothing():
    # DREAM-469: wrapping the lookup is the commonest slip and its intent is unambiguous, so it is answered as
    # a lookup. It still reaches no tool handler.
    calls = []
    backend = _backend([_tool("run_bash", calls, required=("command",))], mode="descriptions")
    events = await _run(backend, [
        _call_round("call", {"name": "tool_schema", "arguments": {"name": "run_bash"}}), _text_round()])
    assert calls == []
    assert not _results(events)[0]["is_error"]


@pytest.mark.parametrize("guard", ["full_schema", "scope", "permission"])
async def test_call_compatibility_does_not_bypass_guards(guard):
    calls, asked = [], []
    backend = _backend([_tool("run_bash", calls, required=("command",))],
                       mode="default" if guard == "full_schema" else "descriptions")
    if guard == "scope":
        backend.tool_scope = frozenset({"other"})
    if guard == "permission":
        async def decline(name, args):
            asked.append(name)
            return False
        backend.permission_cb = decline
    events = await _run(backend, [
        _call_round("call", {"name": "run_bash", "arguments": {"command": "fixture"}}), _text_round()])
    assert calls == []
    assert _results(events)[0]["is_error"]
    assert asked == (["run_bash"] if guard == "permission" else [])


@pytest.mark.parametrize("described,allowed,executed", [
    (True, {"inspect"}, True), (True, {"other"}, False), (False, {"inspect"}, False),
])
async def test_worker_dispatch_only_unwraps_when_offered_and_scoped(described, allowed, executed):
    calls = []
    backend = _backend([_tool("inspect", calls)], mode="descriptions")
    _, failed = await backend._exec_tool("call", {"name": "inspect", "arguments": {}},
                                         allowed=allowed, described=described)
    assert bool(calls) is executed
    assert failed is not executed


async def test_call_alias_still_honors_disabled_tool(monkeypatch):
    from dream import extensions
    calls = []
    backend = _backend([_tool("inspect", calls)], mode="descriptions")
    monkeypatch.setattr(extensions, "tool_enabled", lambda tool: False)
    events = await _run(backend, [_call_round("call", {"name": "inspect", "arguments": {}}), _text_round()])
    assert calls == []
    assert _results(events)[0]["is_error"]
    assert "disabled" in _results(events)[0]["content"]
