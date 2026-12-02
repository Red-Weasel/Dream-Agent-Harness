"""Shared description-first defaults supersede the historical local-only policy."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from dream.core import discovery
from dream.core.backends.openai_compat import OpenAICompatBackend
from dream.core.providers import Provider, get_provider
from dream.core.system_prompt import DESCRIPTION_BASE
from test_description_discovery import _started_with

LOCAL_HTTP = Provider(key="openai", label="LM Studio", kind="openai", base_url="http://127.0.0.1:1234/v1")
REMOTE_HTTP = Provider(key="openai", label="OpenAI", kind="openai", base_url="https://api.openai.com/v1")
DESCRIPTION_HEAD = DESCRIPTION_BASE[:60]


@pytest.mark.parametrize("provider,descriptions", [
    (get_provider("machx"), True), (LOCAL_HTTP, True),
    (replace(get_provider("anthropic"), kind="openai"), True),
    (replace(get_provider("codex"), kind="openai"), True), (REMOTE_HTTP, True),
    (replace(get_provider("gemini"), kind="openai"), True), (get_provider("xai"), True),
    (get_provider("anthropic"), False), (get_provider("codex"), False),
])
def test_unset_is_descriptions_for_local_and_frontier(monkeypatch, provider, descriptions):
    _started_with(monkeypatch, None)
    assert discovery.for_provider(provider).descriptions is descriptions


@pytest.mark.parametrize("value,descriptions", [("descriptions", True), ("default", False), ("off", False)])
def test_an_explicit_mode_applies_to_every_provider(monkeypatch, value, descriptions):
    _started_with(monkeypatch, value)
    for provider in (get_provider("machx"), get_provider("anthropic"), get_provider("codex"), REMOTE_HTTP):
        assert discovery.for_provider(provider).descriptions is descriptions


def _engine(tmp_path, monkeypatch, provider, shared=True):
    from dream.core import engine as engine_module
    from dream.memory.store import MemoryStore
    monkeypatch.setattr(engine_module.config, "SESSIONS_DIR", tmp_path / "sessions")
    e = engine_module.Engine(provider=provider, model="fixture", workspace=tmp_path, shared_signin=shared)
    e._mcp = SimpleNamespace(servers=[])
    e._session_tools = {}
    e._built_tools = {"tools": [], "server": {}, "exempt_tool_ids": []}
    e._local_subs = {}
    e.store = MemoryStore(tmp_path / "t.db")
    e.store.start_session(e.session_id)
    return e


# DREAM-833: Gemini is no longer sent by Dream itself; it runs through Google's own program even when the shared sign-in
# is asked for, so its prompt is the native session's (False), as in test_native_session_prompt_keeps_its_own_tool_protocol.
@pytest.mark.parametrize("provider,descriptions", [("machx", True), ("anthropic", True), ("codex", True), ("gemini", False), ("xai", True)])
def test_the_engine_system_prompt_follows_the_provider(tmp_path, monkeypatch, provider, descriptions):
    _started_with(monkeypatch, None)
    e = _engine(tmp_path, monkeypatch, provider)
    try:
        assert (DESCRIPTION_HEAD in str(e._system_prompt())) is descriptions
    finally:
        e.store.close()


def test_remote_and_local_http_backends_share_description_default(monkeypatch):
    _started_with(monkeypatch, None)
    remote = OpenAICompatBackend(provider=REMOTE_HTTP, model="m", system_prompt="S", tools=[], permission_cb=None)
    local = OpenAICompatBackend(provider=LOCAL_HTTP, model="m", system_prompt="S", tools=[], permission_cb=None)
    assert remote._discovery.descriptions and local._discovery.descriptions
    assert not any("was built in discovery mode" in note for note in remote._discovery_notes)



@pytest.mark.parametrize('provider', ['machx', 'anthropic', 'codex', 'grok', 'gemini', 'xai', 'openai'])
async def test_default_http_wire_defers_full_schema_until_lookup(monkeypatch, provider):
    import json
    from test_description_discovery_http import _call_round, _run, _text_round, _toolset
    _started_with(monkeypatch, None)
    calls = []
    backend = OpenAICompatBackend(provider=get_provider(provider), model='m', system_prompt='SYSTEM',
                                  tools=_toolset(calls, 24), permission_cb=None)
    backend.n_ctx = 1_000_000
    events = await _run(backend, [
        _call_round('tool_schema', {'name': 'ext__moon_phase'}, 'schema'),
        _call_round('tool_call', {'name': 'ext__moon_phase', 'arguments': {'date': '2026-10-24'}}, 'invoke'),
        _text_round('Finished.'),
    ])
    payloads = backend._client.payloads
    surface = payloads[0]['tools']
    assert {tool['function']['name'] for tool in surface} == {'tool_schema', 'tool_call'}
    assert 'ext__moon_phase' in json.dumps(surface)
    assert 'perigee' not in json.dumps(surface)
    assert all(payload['tools'] == surface for payload in payloads)
    assert calls == [('ext__moon_phase', {'date': '2026-10-24'})]
    assert any(event.kind == 'tool_result' and 'perigee' in str(event.data) for event in events)


@pytest.mark.parametrize('provider', ['anthropic', 'codex', 'grok', 'gemini'])
def test_native_session_prompt_keeps_its_own_tool_protocol(tmp_path, monkeypatch, provider):
    _started_with(monkeypatch, None)
    engine = _engine(tmp_path, monkeypatch, provider, shared=False)
    try:
        assert DESCRIPTION_HEAD not in str(engine._system_prompt())
    finally:
        engine.store.close()
