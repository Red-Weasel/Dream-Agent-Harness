"""Explicit completed generation rejection recovery, never command replay."""
import asyncio
import time
from types import SimpleNamespace
import pytest

from dream.core.backends.openai_compat import _RequestFailed, _ServerGenerationError
from test_description_discovery_http import (
    _FakeClient, _FakeResponse, _backend, _call_round, _check, _checking_backend,
    _results, _run, _sse, _text_round, _tool, _wrapped,
)


MESSAGE = "error: deepseek41 completion: invalid JSON parameter"


def _rejected(*, delta=None, message=MESSAGE, preview=True, usages=()):
    lines = []
    if preview:
        lines.append(_sse({"choices": [{"delta": {"tool_call_preview": "untrusted incomplete preview"}}]}))
    if delta:
        lines.append(_sse({"choices": [{"delta": delta}]}))
    lines.extend(_sse({"choices": [], "usage": usage}) for usage in usages)
    return [*lines, _sse({"error": {"type": "server_error", "message": message}})]


def _result(events):
    return [e.data for e in events if e.kind == "result"][-1]


async def test_completed_tools_survive_one_correction_without_replay():
    calls = []
    backend = _backend([_tool("inspect", calls)], mode="descriptions")
    events = await _run(backend, [
        _call_round("inspect", {"p0": "first"}, "one"),
        _call_round("inspect", {"p0": "second"}, "two"),
        _rejected(),
        _call_round("inspect", {"p0": "third"}, "three"),
        _text_round("finished"),
    ])
    assert not _result(events).get("is_error")
    assert calls == [("inspect", {"p0": p}) for p in ("first", "second", "third")]
    assert len(_results(events)) == 3
    payloads = backend._client.payloads
    assert len(payloads) == 5
    retained = [m for m in payloads[3]["messages"] if m.get("role") == "tool"]
    assert [m["tool_call_id"] for m in retained] == ["one", "two"]
    assert any("retry" in str(e.data).lower() for e in events if e.kind == "system")
    notice_index = next(i for i, e in enumerate(events)
                        if e.kind == "system" and "retry this model request" in str(e.data))
    assert events[notice_index - 1].kind == "tool_preview"
    assert events[notice_index - 1].data == ""
    assert "untrusted incomplete preview" not in str(payloads[3])


async def test_repeated_generated_json_error_is_visible_and_bounded():
    backend = _backend([], mode="descriptions")
    events = await _run(backend, [_rejected(), _rejected(), _text_round()])
    assert len(backend._client.payloads) == 2
    assert _result(events)["is_error"]
    assert _result(events)["subtype"] == "generated_tool_json_invalid"
    assert MESSAGE in str([e.data for e in events if e.kind == "error"])


@pytest.mark.parametrize("delta", [
    {"function_call": {"name": "inspect", "arguments": "{}"}},
    {"refusal": "unrecognized response kind"},
    {"_provider": {"opaque": "provider-specific reply"}},
    {"audio": {"data": "unknown reply payload"}},
    {"tool_calls": [{"index": 0, "id": "pending", "function": {"name": "inspect", "arguments": "{}"}}]},
])
async def test_partial_real_reply_is_never_retried_or_executed(delta):
    calls = []
    backend = _backend([_tool("inspect", calls)], mode="descriptions")
    events = await _run(backend, [_rejected(delta=delta), _text_round()])
    assert _result(events)["is_error"]
    assert len(backend._client.payloads) == 1
    assert calls == []


@pytest.mark.parametrize("partial", [
    {"content": "I will verify the captured fixture.", "reasoning_content": "The first two steps succeeded."},
    {"reasoning_content": "Preserve the existing results."},
    {"content": "Next I will inspect the fixture."},
])
async def test_partial_prose_and_reasoning_survive_correction_once_after_completed_writes(partial):
    calls = []
    backend = _backend([_tool("fixture_write", calls)], mode="descriptions")
    events = await _run(backend, [
        _call_round("fixture_write", {"p0": "first"}, "one"),
        _call_round("fixture_write", {"p0": "second"}, "two"),
        _rejected(delta=partial),
        _call_round("fixture_write", {"p0": "third"}, "three"), _text_round("finished"),
    ])
    assert not _result(events).get("is_error")
    assert calls == [("fixture_write", {"p0": p}) for p in ("first", "second", "third")]
    assert len(backend._client.payloads) == 5
    correction_history = backend._client.payloads[3]["messages"]
    retained = [m for m in correction_history if m.get("role") == "tool"]
    assert [m["tool_call_id"] for m in retained] == ["one", "two"]
    # no text is "" and never None (DREAM-463: a strict local server rejects null content)
    expected = {"role": "assistant", "content": partial.get("content") or "",
                **({"reasoning_content": partial["reasoning_content"]} if "reasoning_content" in partial else {})}
    assert correction_history.count(expected) == 1
    assert backend.messages.count(expected) == 1
    assert "untrusted incomplete preview" not in str(correction_history)
    for field, event_kind in (("content", "text_delta"), ("reasoning_content", "thinking_delta")):
        if field in partial:
            assert [e.data for e in events if e.kind == event_kind].count(partial[field]) == 1


async def test_persistent_partial_rejections_keep_both_partial_replies_without_replay():
    backend = _backend([], mode="descriptions")
    events = await _run(backend, [
        _rejected(delta={"content": "First partial", "reasoning_content": "First thought"}),
        _rejected(delta={"content": "Second partial", "reasoning_content": "Second thought"}),
        _text_round(),
    ])
    assert len(backend._client.payloads) == 2
    assert _result(events)["subtype"] == "generated_tool_json_invalid"
    for prefix in ("First", "Second"):
        expected = {"role": "assistant", "content": f"{prefix} partial", "reasoning_content": f"{prefix} thought"}
        assert backend.messages.count(expected) == 1
        assert [e.data for e in events if e.kind == "text_delta"].count(f"{prefix} partial") == 1


async def test_worker_partial_reply_is_carried_to_correction_and_loop_history_once():
    backend = _backend([], mode="descriptions")
    partial = {"content": "worker partial", "reasoning_content": "worker thought"}
    backend._client = _FakeClient([_rejected(delta=partial), _text_round("worker finished")])
    state = {"attempted": False}
    activity = []
    backend._agent_activity = lambda kind, **fields: activity.append((kind, fields))
    payload = {"model": "m", "messages": [{"role": "user", "content": "fixture"}], "tools": []}
    body, streamed = await backend._subagent_stream(payload, 0, _json_recovery_state=state)
    assert streamed and body["choices"][0]["message"]["content"] == "worker finished"
    expected = {"role": "assistant", **partial}
    assert backend._client.payloads[1]["messages"].count(expected) == 1
    assert state["history"].count(expected) == 1
    assert payload["messages"] == [{"role": "user", "content": "fixture"}]
    for field, kind in (("content", "text_delta"), ("reasoning_content", "thinking_delta")):
        assert sum(fields.get("text", "").count(partial[field]) for k, fields in activity if k == kind) == 1


async def test_worker_loop_keeps_partial_reply_after_corrected_tool_result():
    calls = []
    backend = _checking_backend(calls)
    partial = {"content": "The first inspections are complete.", "reasoning_content": "Capture the remaining evidence."}
    text, failed = await _check(backend, [
        _wrapped("show_html", {"p0": "fixture.html"}, "one"),
        _wrapped("get_webview_logs", None, "two"),
        _rejected(delta=partial),
        _wrapped("save_screenshot", {"p0": "fixture.png"}, "three"),
        _wrapped("view_image", {"p0": "fixture.png"}, "four"),
        _text_round("PASS"),
    ])
    assert (text, failed) == ("PASS", False)
    assert [name for name, _ in calls] == ["show_html", "get_webview_logs", "save_screenshot", "view_image"]
    expected = {"role": "assistant", **partial}
    assert backend.messages.count(expected) == 1
    for payload in backend._client.payloads[3:]:
        assert payload["messages"].count(expected) == 1


@pytest.mark.parametrize("case", ["other_error", "other_provider", "no_preview"])
async def test_recovery_does_not_generalize_to_unknown_failures(case):
    backend = _backend([], mode="descriptions")
    if case == "other_provider":
        backend.provider.key = "openai"
    events = await _run(backend, [_rejected(
        message="device lost" if case == "other_error" else MESSAGE,
        preview=case != "no_preview"), _text_round()])
    assert _result(events)["is_error"]
    assert len(backend._client.payloads) == 1


async def test_correction_honors_http_request_budget():
    backend = _backend([], mode="descriptions")
    backend._http_request_limit = 1
    events = await _run(backend, [_rejected(), _text_round()])
    assert len(backend._client.payloads) == 1
    assert _result(events)["is_error"]


async def test_worker_uses_same_bounded_preview_only_recovery():
    backend = _backend([], mode="descriptions")
    backend._client = _FakeClient([_rejected(), _text_round("worker finished")])
    payload = {"model": "m", "messages": [{"role": "user", "content": "fixture"}], "tools": []}
    body, streamed = await backend._subagent_stream(payload, 0)
    assert streamed
    assert body["choices"][0]["message"]["content"] == "worker finished"
    assert len(backend._client.payloads) == 2
    assert payload["messages"] == [{"role": "user", "content": "fixture"}]


async def test_worker_repeated_failure_remains_an_error():
    backend = _backend([], mode="descriptions")
    backend._client = _FakeClient([_rejected(), _rejected()])
    with pytest.raises(_ServerGenerationError):
        await backend._subagent_stream({"model": "m", "messages": [], "tools": []}, 0)
    assert len(backend._client.payloads) == 2


async def test_worker_repeated_partial_failure_preserves_both_partial_messages():
    backend = _backend([], mode="descriptions")
    backend._client = _FakeClient([
        _rejected(delta={"content": "First worker partial"}),
        _rejected(delta={"reasoning_content": "Second worker thought"}),
    ])
    state = {"attempted": False}
    with pytest.raises(_ServerGenerationError):
        await backend._subagent_stream({"model": "m", "messages": [], "tools": []}, 0,
                                        _json_recovery_state=state)
    assert len(backend._client.payloads) == 2
    assert state["history"].count({"role": "assistant", "content": "First worker partial"}) == 1
    assert state["history"].count({"role": "assistant", "content": "",      # "" and never None: DREAM-463
                                    "reasoning_content": "Second worker thought"}) == 1


async def test_worker_correction_refuses_context_overflow_without_compacting_history():
    backend = _backend([], mode="descriptions")
    partial = {"content": "Retained partial " * 200}
    backend._client = _FakeClient([_rejected(delta=partial), _text_round()])
    state = {"attempted": False, "window": 512}
    payload = {"model": "m", "messages": [{"role": "user", "content": "original fixture"}],
               "tools": [], "max_tokens": 256}
    with pytest.raises(_RequestFailed) as failed:
        await backend._subagent_stream(payload, 0, _json_recovery_state=state)
    assert failed.value.code == "context_overflow"
    assert len(backend._client.payloads) == 1
    assert payload["messages"] == [{"role": "user", "content": "original fixture"}]
    assert state["history"].count({"role": "assistant", **partial}) == 1


async def test_worker_corrected_output_fits_its_own_window_and_prior_output_limit():
    backend = _backend([], mode="descriptions")
    partial = {"content": "Retained partial " * 30}
    backend._client = _FakeClient([_rejected(delta=partial), _text_round("done")])
    state = {"attempted": False, "window": 1024}
    payload = {"model": "m", "messages": [{"role": "user", "content": "fixture"}],
               "tools": [], "max_tokens": 700}
    await backend._subagent_stream(payload, 0, _json_recovery_state=state)
    sent = backend._client.payloads[1]
    from dream.core.context_budget import account
    report = account(sent["messages"], sent["tools"], 1024, sent["max_tokens"])
    assert report.remaining >= 0
    assert 0 < sent["max_tokens"] < 700


async def test_stop_after_retry_notice_prevents_correction_request():
    backend = _backend([], mode="descriptions")
    backend._client = _FakeClient([_rejected(), _text_round()])
    with pytest.raises(asyncio.CancelledError):
        async for event in backend.ask("fixture"):
            if event.kind == "system" and "retry this model request" in str(event.data):
                backend._interrupts.generation += 1
    assert len(backend._client.payloads) == 1


async def test_finish_signal_before_rejection_prevents_retry():
    backend = _backend([], mode="descriptions")
    lines = _rejected()
    lines.insert(1, _sse({"choices": [{"delta": {}, "finish_reason": "stop"}]}))
    events = await _run(backend, [lines, _text_round()])
    assert _result(events)["is_error"]
    assert len(backend._client.payloads) == 1


async def test_lead_correction_is_once_across_all_tool_rounds():
    calls = []
    backend = _backend([_tool("inspect", calls)], mode="descriptions")
    events = await _run(backend, [
        _rejected(), _call_round("inspect", {}), _rejected(), _text_round()])
    assert len(backend._client.payloads) == 3
    assert calls == [("inspect", {})]
    assert _result(events)["is_error"]


async def test_worker_correction_budget_survives_next_tool_round():
    backend = _backend([], mode="descriptions")
    backend._client = _FakeClient([_rejected(), _text_round("one"), _rejected(), _text_round("two")])
    state = {"attempted": False}
    payload = {"model": "m", "messages": [], "tools": []}
    await backend._subagent_stream(payload, 0, _json_recovery_state=state)
    with pytest.raises(_ServerGenerationError):
        await backend._subagent_stream(payload, 1, _json_recovery_state=state)
    assert len(backend._client.payloads) == 3


async def test_last_allowed_round_reports_error_without_claiming_retry(monkeypatch):
    from dream.core.backends import openai_compat
    monkeypatch.setattr(openai_compat, "_MAX_TOOL_ROUNDS", 1)
    backend = _backend([], mode="descriptions")
    events = await _run(backend, [_rejected(), _text_round()])
    assert len(backend._client.payloads) == 1
    assert _result(events)["subtype"] == "generated_tool_json_invalid"
    assert not any("retry this model request" in str(e.data) for e in events if e.kind == "system")


@pytest.mark.parametrize("phase", ["lead", "worker"])
@pytest.mark.parametrize("budget", ["time", "tokens", "tools"])
async def test_budget_expiring_during_rejected_reply_prevents_recovery(monkeypatch, phase, budget):
    from dream.telemetry.runtime import RunMeter
    backend = _backend([], mode="descriptions")
    meter = RunMeter("fixture", 1, SimpleNamespace(
        max_run_tools=10, max_run_tokens=100, max_run_seconds=10))
    records = []
    meter.record = lambda event, **fields: records.append((event, fields))
    backend.runtime_meter = meter
    original_lines = _FakeResponse.aiter_lines

    async def expired_lines(response):
        async for line in original_lines(response):
            if '"error"' in line:
                if budget == "time":
                    meter.started = time.monotonic() - 11
                elif budget == "tokens":
                    meter.output_tokens = 100
                else:
                    meter.tools = 10
            yield line

    monkeypatch.setattr(_FakeResponse, "aiter_lines", expired_lines)
    partial = {"content": "Partial before budget denial", "reasoning_content": "An unfinished thought"}
    backend._client = _FakeClient([_rejected(delta=partial), _text_round()])
    expected = {"role": "assistant", **partial}
    state = {"attempted": False}
    if phase == "lead":
        events = [event async for event in backend.ask("fixture")]
        assert _result(events)["subtype"] == "run_budget"
        assert not any("retry this model request" in str(e.data) for e in events if e.kind == "system")
        assert backend.messages.count(expected) == 1
    else:
        with pytest.raises(_RequestFailed) as failed:
            await backend._subagent_stream({"model": "m", "messages": [], "tools": []}, 0,
                                           _json_recovery_state=state)
        assert failed.value.code == "run_budget"
        assert state["history"].count(expected) == 1
    assert len(backend._client.payloads) == 1
    assert "generation_recovery" not in [event for event, _ in records]


def _meter(token_limit):
    from dream.telemetry.runtime import RunMeter
    meter = RunMeter("fixture", 1, SimpleNamespace(
        max_run_tools=100, max_run_tokens=token_limit, max_run_seconds=None))
    records = []
    meter.record = lambda event, **fields: records.append((event, fields))
    return meter, records


@pytest.mark.parametrize("phase", ["lead", "worker"])
async def test_reported_rejected_usage_exhausts_budget_before_correction(phase):
    backend = _backend([], mode="descriptions")
    meter, records = _meter(100)
    backend.runtime_meter = meter
    partial = {"content": "Preserve this partial", "reasoning_content": "Preserve this thought"}
    rounds = [_rejected(delta=partial, usages=[
        {"prompt_tokens": 60, "completion_tokens": 5},
        {"prompt_tokens": 60, "completion_tokens": 40},
    ]), _text_round()]
    backend._client = _FakeClient(rounds)
    if phase == "lead":
        events = [event async for event in backend.ask("fixture")]
        assert _result(events)["subtype"] == "run_budget"
        assert _result(events)["stats"]["prompt_tokens"] == 60
        assert _result(events)["stats"]["completion_tokens"] == 40
        assert backend.messages.count({"role": "assistant", **partial}) == 1
    else:
        state = {"attempted": False, "phase": "fixture_worker"}
        with pytest.raises(_RequestFailed) as failed:
            await backend._subagent_stream({"model": "m", "messages": [], "tools": []}, 0,
                                           _json_recovery_state=state)
        assert failed.value.code == "run_budget"
        assert backend._delegated_usage == {"prompt_tokens": 60, "completion_tokens": 40}
        assert state["history"].count({"role": "assistant", **partial}) == 1
    assert len(backend._client.payloads) == 1
    assert (meter.prompt_tokens, meter.output_tokens) == (60, 40)
    assert [event for event, _ in records].count("usage") == 1
    assert "generation_recovery" not in [event for event, _ in records]


async def test_lead_rejected_and_corrected_usage_are_counted_once_each():
    backend = _backend([], mode="descriptions")
    meter, records = _meter(1000)
    backend.runtime_meter = meter
    success = _text_round("finished")
    success.insert(-1, _sse({"choices": [], "usage": {"prompt_tokens": 20, "completion_tokens": 7}}))
    events = await _run(backend, [
        _rejected(delta={"content": "partial"}, usages=[{"prompt_tokens": 10, "completion_tokens": 3}]),
        success,
    ])
    assert not _result(events).get("is_error")
    assert _result(events)["stats"]["prompt_tokens"] == 30
    assert _result(events)["stats"]["completion_tokens"] == 10
    assert (meter.prompt_tokens, meter.output_tokens) == (30, 10)
    assert [event for event, _ in records].count("usage") == 2


async def test_worker_loop_counts_rejected_and_corrected_usage_once_each():
    backend = _checking_backend([])
    meter, records = _meter(1000)
    backend.runtime_meter = meter
    success = _text_round("The fixture needs no page inspections.")
    success.insert(-1, _sse({"choices": [], "usage": {"prompt_tokens": 20, "completion_tokens": 7}}))
    await _check(backend, [
        _rejected(delta={"content": "partial"}, usages=[{"prompt_tokens": 10, "completion_tokens": 3}]),
        success,
    ])
    assert (meter.prompt_tokens, meter.output_tokens) == (30, 10)
    assert backend._delegated_usage == {"prompt_tokens": 30, "completion_tokens": 10}
    assert meter.phases["verifier"]["requests"] == 2
    assert [event for event, _ in records].count("usage") == 2
