"""Main model requests have an optional limit, separate from tool-call budgets."""
import json

import pytest

from dream import config
from dream.core import settings
from dream.environment import NumericEnvironmentError, read_numeric
from dream.gui import settings_panel


ENV = "DREAM_MAX_TOOL_ROUNDS"
KEY = "numeric.max_tool_rounds"


def test_main_round_limit_is_unlimited_by_default():
    assert read_numeric(ENV, environ={}) is None


@pytest.mark.parametrize("raw", ["0", "none", "NONE", "unlimited", "Unlimited", ""])
def test_main_round_limit_accepts_disabled_forms(raw):
    assert read_numeric(ENV, environ={ENV: raw}) is None
    assert settings.numeric_text(KEY, raw) == "none"


@pytest.mark.parametrize("raw,expected", [("1", 1), ("400", 400), ("1000", 1000)])
def test_main_round_limit_keeps_explicit_positive_values(raw, expected):
    assert read_numeric(ENV, environ={ENV: raw}) == expected
    assert settings.numeric_text(KEY, raw) == str(expected)


@pytest.mark.parametrize("raw", ["-1", "1.5", "nan", "invalid", "1" * 1025])
def test_main_round_limit_rejects_invalid_values(raw):
    with pytest.raises(NumericEnvironmentError):
        read_numeric(ENV, environ={ENV: raw})
    with pytest.raises(ValueError):
        settings.numeric_text(KEY, raw)


def test_subagent_round_limit_still_requires_positive_number():
    with pytest.raises(NumericEnvironmentError):
        read_numeric("DREAM_SUBAGENT_ROUNDS", environ={"DREAM_SUBAGENT_ROUNDS": "0"})


def test_optional_limit_settings_control_and_saved_values(monkeypatch):
    monkeypatch.delenv(ENV, raising=False)
    row = settings_panel._row(KEY, None, "default", {})
    assert row["display"] == "Unlimited"
    assert "model" in row["label"].lower()
    assert "tool calls" in row["help"]
    assert row["edit"]["value"] is None
    assert row["edit"]["min"] == 0
    assert row["edit"]["placeholder"] == "0 = no limit"

    settings_panel.save(KEY, "400")
    assert settings.effective(provider="machx")[KEY] == settings.Effective(400, "global")
    settings_panel.save(KEY, "0")
    assert settings.effective(provider="machx")[KEY] == settings.Effective(None, "global")
    saved = json.loads((config.DATA_DIR / "runtime-settings.json").read_text())
    assert saved["numeric"]["max_tool_rounds"] == "none"
    settings_panel.save(KEY, None)
    assert settings.effective(provider="machx")[KEY] == settings.Effective(None, "default")


def test_saved_unlimited_limit_is_applied_at_startup(monkeypatch):
    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.setattr(config, "MAX_TOOL_ROUNDS", 100)
    settings_panel.save(KEY, "unlimited")
    assert ENV in config.apply_saved_numeric()
    assert config.MAX_TOOL_ROUNDS is None


def test_explicit_environment_limit_still_wins(monkeypatch):
    settings.set_value(KEY, "none")
    monkeypatch.setenv(ENV, "400")
    assert settings.effective(provider="machx")[KEY] == settings.Effective(400, "env " + ENV)


def test_round_limit_copy_explains_weighted_local_reads():
    label,help_text,*_=settings_panel._CATALOG[KEY]
    assert label=='Model rounds per turn'
    assert 'local read-only rounds count half' in help_text
