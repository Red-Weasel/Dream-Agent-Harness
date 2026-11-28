from dream import config
from dream.environment import NumericEnvironmentError, read_numeric
from dream.core.settings import numeric_text
import pytest


def test_deeply_nested_runtime_settings_do_not_stop_startup(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'DATA_DIR', tmp_path)
    (tmp_path / 'runtime-settings.json').write_text('{"numeric":' + '[' * 3000 + '0' + ']' * 3000 + '}')
    assert config.apply_saved_numeric() == []


@pytest.mark.parametrize('name', ['DREAM_MAX_TOOL_ROUNDS', 'DREAM_SUBAGENT_ROUNDS'])
@pytest.mark.parametrize('value', ['0', '-1'])
def test_zero_or_negative_round_limits_are_rejected(name, value):
    if name == 'DREAM_MAX_TOOL_ROUNDS' and value == '0':
        assert read_numeric(name, environ={name: value}) is None
        assert numeric_text('numeric.max_tool_rounds', value) == 'none'
        return
    with pytest.raises(NumericEnvironmentError, match='at least 1'):
        read_numeric(name, environ={name: value})
    with pytest.raises(ValueError):
        numeric_text('numeric.' + name.removeprefix('DREAM_').lower(), value)
