"""Adaptive reasoning effort (fix #40): 2026-09-21/22 sessions spent 3-18 minutes of
hidden reasoning per step to emit one read call. Orientation rounds (the previous
round was all read-only tools) now run at medium; the first call of a turn and any
call after a write/edit or a consequential shell command keep the configured base."""
from __future__ import annotations
import json
import pytest
from test_compaction import _FakeClient, _backend, _text_round, _tool, _tool_round

pytestmark = pytest.mark.asyncio


def _tools():
    async def ok(args):
        return {"content": [{"type": "text", "text": "ok"}]}
    return [_tool("read_file", ok), _tool("write_file", ok), _tool("run_bash", ok)]


def _b(monkeypatch, base="high"):
    monkeypatch.delenv("DREAM_ADAPTIVE_EFFORT", raising=False)
    b = _backend(_tools(), n_ctx=32768)
    b._local_options = {"reasoning_effort": base}
    b._local_options_model = b.model
    return b


def _efforts(b):
    return [p.get("reasoning_effort") for p in b._client.payloads]


async def test_read_only_rounds_drop_to_medium_and_a_write_restores_the_base(monkeypatch):
    b = _b(monkeypatch)
    b._client = _FakeClient([_tool_round("read_file"),
                             _tool_round("write_file", json.dumps({"path": "a.js", "content": "x"})),
                             _text_round()])
    [ev async for ev in b.ask("polish it")]
    assert _efforts(b) == ["high", "medium", "high"]


async def test_shell_reads_count_as_orientation_but_shell_edits_do_not(monkeypatch):
    b = _b(monkeypatch)
    b._client = _FakeClient([_tool_round("run_bash", json.dumps({"command": 'cd "/p" && ls -la src | head'})),
                             _tool_round("run_bash", json.dumps({"command": "sed -i 's/a/b/' src/a.js"})),
                             _text_round()])
    [ev async for ev in b.ask("polish it")]
    assert _efforts(b) == ["high", "medium", "high"]


async def test_an_explicit_effort_wins(monkeypatch):
    b = _b(monkeypatch)
    b.set_effort("med")
    b._client = _FakeClient([_tool_round("read_file"), _tool_round("write_file", '{"path":"a","content":"x"}'), _text_round()])
    [ev async for ev in b.ask("polish it")]
    assert _efforts(b) == ["medium", "medium", "medium"]


async def test_the_knob_turns_it_off(monkeypatch):
    b = _b(monkeypatch)
    monkeypatch.setenv("DREAM_ADAPTIVE_EFFORT", "0")
    b._client = _FakeClient([_tool_round("read_file"), _text_round()])
    [ev async for ev in b.ask("polish it")]
    assert _efforts(b) == ["high", "high"]


def _with_usage(lines, prompt, cached):
    """The same round, with the engine's usage for it: how much of the prompt it had cached."""
    from test_schema_deferral import _sse
    usage = _sse({"choices": [], "usage": {"prompt_tokens": prompt, "completion_tokens": 5,
                                            "prompt_tokens_details": {"cached_tokens": cached}}})
    return lines[:-1] + [usage, lines[-1]]


async def test_a_flip_that_costs_the_prompt_cache_turns_adaptation_off_for_the_conversation(monkeypatch):
    # DREAM-517: high -> medium arrives with almost nothing cached (the engine re-read 60K tokens), so the
    # next orientation round stays at the base effort instead of flipping again.
    b = _b(monkeypatch)
    b.n_ctx = 262144
    b._client = _FakeClient([_with_usage(_tool_round("read_file"), 60000, 59000),
                             _with_usage(_tool_round("read_file", '{"path": "b"}'), 60500, 5030),
                             _with_usage(_tool_round("read_file", '{"path": "c"}'), 61000, 60400),
                             _text_round()])
    events = [ev async for ev in b.ask("polish it")]
    assert _efforts(b) == ["high", "medium", "high", "high"]
    assert sum(e.kind == "system" and "keeping one effort level" in e.data for e in events) == 1


async def test_a_flip_that_keeps_the_cache_leaves_adaptation_on(monkeypatch):
    b = _b(monkeypatch)
    b.n_ctx = 262144
    b._client = _FakeClient([_with_usage(_tool_round("read_file"), 60000, 59000),
                             _with_usage(_tool_round("read_file", '{"path": "b"}'), 60500, 59900),
                             _text_round()])
    [ev async for ev in b.ask("polish it")]
    assert _efforts(b) == ["high", "medium", "medium"]


def _with_plain_usage(lines, prompt, timings=None):
    """A round whose usage carries no cache figure, and optionally the engine's timings."""
    from test_schema_deferral import _sse
    chunk = {"choices": [], "usage": {"prompt_tokens": prompt, "completion_tokens": 5}}
    if timings is not None:
        chunk["timings"] = timings
    return lines[:-1] + [_sse(chunk), lines[-1]]


async def test_no_reported_cache_figure_is_not_a_cache_miss(monkeypatch):
    # DREAM-531 (independent review): an engine that reports no cached-token count said nothing about its cache.
    b = _b(monkeypatch)
    b.n_ctx = 262144
    b._client = _FakeClient([_with_plain_usage(_tool_round("read_file"), 60000),
                             _with_plain_usage(_tool_round("read_file", '{"path": "b"}'), 60500),
                             _text_round()])
    events = [ev async for ev in b.ask("polish it")]
    assert _efforts(b) == ["high", "medium", "medium"]
    assert not any(e.kind == "system" and "keeping one effort level" in e.data for e in events)


async def test_a_cache_figure_in_the_engines_timings_is_measured_too(monkeypatch):
    b = _b(monkeypatch)
    b.n_ctx = 262144
    b._client = _FakeClient([_with_plain_usage(_tool_round("read_file"), 60000, {"cached_tokens": 59000}),
                             _with_plain_usage(_tool_round("read_file", '{"path": "b"}'), 60500, {"cached_tokens": 4000}),
                             _with_plain_usage(_tool_round("read_file", '{"path": "c"}'), 61000, {"cached_tokens": 60400}),
                             _text_round()])
    [ev async for ev in b.ask("polish it")]
    assert _efforts(b) == ["high", "medium", "high", "high"]


async def test_a_cache_figure_that_is_not_a_count_is_ignored(monkeypatch):
    # DREAM-552 (second review): NaN crashed int() after the reply had arrived; a negative sentinel read as a miss.
    b = _b(monkeypatch)
    b.n_ctx = 262144
    b._client = _FakeClient([_with_plain_usage(_tool_round("read_file"), 60000, {"cached_tokens": 59000}),
                             _with_plain_usage(_tool_round("read_file", '{"path": "b"}'), 60500, {"cached_tokens": -1}),
                             _with_plain_usage(_tool_round("read_file", '{"path": "c"}'), 61000,
                                               {"cached_tokens": float("nan")}),
                             _text_round()])
    events = [ev async for ev in b.ask("polish it")]
    assert events[-1].data["subtype"] == "success"
    assert not any(e.kind == "system" and "keeping one effort level" in e.data for e in events)

