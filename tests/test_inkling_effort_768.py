"""DREAM-768 (the owner, 2026-11-25: [feedback]). Inkling 2 Mini runs at medium when no effort was chosen; a picked or saved level and /effort win,
and /effort changes the next request without a reload. Model-free."""
from dream.core.backends.openai_compat import OpenAICompatBackend
from dream.local import settings as local_settings
from test_schema_deferral import _FakeClient, _backend, _text_round


def inkling(options=None, architecture="inkling2_loop"):
    b = _backend()
    b._local_options, b._local_options_model = dict(options or {}), b.model
    b._local_capabilities = {"architecture": architecture}
    return b


def test_no_effort_chosen_sends_medium_for_inkling_and_nothing_for_other_models():
    assert inkling()._base_effort_params() == {"reasoning_effort": "medium"}
    assert inkling(architecture="qwen35")._base_effort_params() == {}


def test_a_picked_level_and_effort_win_and_clearing_effort_returns_to_medium():
    assert inkling({"reasoning_effort": "xhigh"})._base_effort_params() == {"reasoning_effort": "xhigh"}
    b = inkling()
    b.set_effort("high")
    assert b._base_effort_params() == {"reasoning_effort": "high"}
    b.set_effort("med")
    assert b._base_effort_params() == {"reasoning_effort": "medium"}
    b.set_effort(None)
    assert b._base_effort_params() == {"reasoning_effort": "medium"}


async def test_effort_changes_the_next_request_without_a_reload():
    b = inkling()
    b._client = _FakeClient([_text_round("one"), _text_round("two")])
    await b.prepare_user_turn()
    [e async for e in b.ask("first")]
    b.set_effort("high")                                   # /effort high, between messages
    await b.prepare_user_turn()
    [e async for e in b.ask("second")]
    assert [p.get("reasoning_effort") for p in b._client.payloads] == ["medium", "high"]


def test_the_load_screen_default_for_inkling_is_medium():
    capabilities = {"architecture": "inkling2_loop", "load": ["reasoning_effort"], "defaults": {"reasoning_effort": "high"},
                    "reasoning": {"default_effort": "high", "effort_levels": ["low", "medium", "high"]}}
    control = next(c for c in local_settings.available_controls(capabilities) if c.name == "reasoning_effort")
    assert control.default == "medium"
    capabilities["reasoning"]["effort_levels"] = ["low", "high"]           # an engine without medium keeps its own
    control = next(c for c in local_settings.available_controls(capabilities) if c.name == "reasoning_effort")
    assert control.default == "high"
