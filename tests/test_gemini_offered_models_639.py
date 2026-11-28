"""DREAM-639 (owner, 2026-11-19): the Gemini model list is what Google's own picker offers this account.

Google's answer names every model its service can route to: other makers' models, tab-completion and image
helpers, old aliases, and models the plan does not include. Dream listed all of them. The shapes below are the
ones observed on 2026-11-19 (ids and field names only)."""
from dream.core.account_model_catalog import parse_models
from dream.core.model_catalog import encoded_antigravity_effort, model_choices


def _answer():
    google, other = "MODEL_PROVIDER_GOOGLE", "MODEL_PROVIDER_ANTHROPIC"
    return {
        "models": {
            "claude-opus-5-5-high": {"displayName": "Claude Opus 5.5 (High)", "modelProvider": other},
            "gemini-2.5-flash": {"displayName": "Gemini 3.5 Flash Lite", "modelProvider": google},        # an old alias
            "gemini-3.1-flash-image": {"displayName": "Gemini 3.1 Flash Image", "modelProvider": google},
            "gemini-3.8-flash-high": {"displayName": "Gemini 3.8 Flash (High)", "modelProvider": google},
            "gemini-4-carbon-disabled": {"displayName": "Gemini 4 Carbon", "modelProvider": google, "disabled": True},
            "gemini-4-hydrogen-high": {"displayName": "Gemini 4 Hydrogen (High)", "modelProvider": google},
            "gemini-4-hydrogen-sonar": {"modelProvider": google},                                           # no name
            "gemini-4-neon-xhigh": {"displayName": "Gemini 4 Neon (XHigh)", "modelProvider": google},
            "gpt-oss-120b-medium": {"displayName": "GPT-OSS 120B (Medium)", "modelProvider": "MODEL_PROVIDER_OPENAI"},
            "tab_jump_flash_lite_preview": {"modelProvider": google},
        },
        "agentModelSorts": [{"displayName": "Recommended", "groups": [{"modelIds": [
            "gemini-4-neon-xhigh", "gemini-4-hydrogen-high", "gemini-4-carbon-disabled", "gemini-3.8-flash-high",
            "claude-opus-5-5-high", "gpt-oss-120b-medium", "not-in-the-answer"]}]}],
        "imageGenerationModelIds": ["gemini-3.1-flash-image"],
    }


def test_the_list_is_the_pickers_in_its_order_of_googles_own_models_that_are_not_disabled():
    rows = parse_models("gemini", _answer())
    assert [row["id"] for row in rows] == ["gemini-4-neon-xhigh", "gemini-4-hydrogen-high", "gemini-3.8-flash-high"]
    assert rows[0]["label"] == "Gemini 4 Neon (XHigh)"


def test_without_a_picker_the_helpers_aliases_without_a_name_and_other_makers_are_left_out():
    answer = _answer()
    del answer["agentModelSorts"]
    ids = [row["id"] for row in parse_models("gemini", answer)]
    assert ids == ["gemini-2.5-flash", "gemini-3.8-flash-high", "gemini-4-hydrogen-high", "gemini-4-neon-xhigh"]
    assert "gemini-3.1-flash-image" not in ids and "tab_jump_flash_lite_preview" not in ids


def test_an_answer_that_names_none_of_its_models_hides_none_of_googles():
    rows = parse_models("gemini", {"models": {"gemini-3.5-flash-lite": {}, "claude-x": {}}})
    assert [row["id"] for row in rows] == ["gemini-3.5-flash-lite"]


def test_the_built_in_list_names_geminis_own_models_only_and_xhigh_is_an_effort_level():
    ids = [choice["id"] for choice in model_choices("antigravity")]
    assert ids and all(model.startswith("gemini-") for model in ids)
    assert any("neon" in model for model in ids) and any("hydrogen" in model for model in ids)
    assert encoded_antigravity_effort("gemini-4-neon-xhigh") == "xhigh"
    assert encoded_antigravity_effort("gemini-4-hydrogen-low") == "low"
