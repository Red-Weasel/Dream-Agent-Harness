"""An encoded Gemini CLI variant never receives an unsupported effort switch."""
import pytest
from dream.core.backends.cli_agent import native_effort_argv
from dream.core.council_config import validate_effort, effort_choices
from dream.core.model_catalog import model_choices

@pytest.mark.parametrize('model,effort', [
    ('gemini-3.1-pro-high','high'), ('gemini-3.8-flash-high','high'),
    ('gemini-3.8-flash-medium','medium'), ('gemini-3.8-flash-low','low'),
    ('gemini-future-pro-high','high')])
def test_variant_retains_requested_reasoning_without_extra_native_flag(model,effort):
    assert native_effort_argv('antigravity',effort,model)==[]
    assert validate_effort('antigravity',effort,model) is None
    assert effort_choices('antigravity',model)==[]

@pytest.mark.parametrize('effort',['low','medium','xhigh','max'])
def test_conflicting_effort_is_rejected_without_changing_variant(effort):
    with pytest.raises(ValueError,match='selected model'):
        native_effort_argv('antigravity',effort,'gemini-3.8-flash-high')

def test_no_fabricated_effort_options_for_bundled_gemini_variants():
    assert all(row['efforts']==[] for row in model_choices('antigravity') if row['id'].startswith('gemini-'))

def test_other_native_provider_controls_are_preserved():
    assert native_effort_argv('codex','high','custom')==['-c','model_reasoning_effort="high"']
    assert native_effort_argv('grok','high','custom')==['--effort','high']
