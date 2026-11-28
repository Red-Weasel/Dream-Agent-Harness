"""DREAM-774: tool_call written with `args` (or `parameters`, `input`) instead of `arguments` runs the target with
those arguments (Inkling 2 Mini, 2026-11-26); DREAM-466's arguments-beside-name rule is unchanged."""
import pytest

from dream.core.discovery import unwrap_invocation


@pytest.mark.parametrize("key", ["args", "parameters", "input"])
def test_the_arguments_under_another_usual_name_are_the_arguments(key):
    assert unwrap_invocation({"name": "list_dir", key: {"path": "."}}, controls=()) == ("list_dir", {"path": "."}, None)
    assert unwrap_invocation({"name": "list_dir", key: '{"path": "."}'}, controls=()) == ("list_dir", {"path": "."}, None)


def test_arguments_beside_the_name_and_a_tool_whose_own_field_is_called_input_still_work():
    assert unwrap_invocation({"name": "run_bash", "command": "ls"}, controls=()) == ("run_bash", {"command": "ls"}, None)
    # a target whose own argument is named `input` and is plain text: not an object, so it stays that argument
    assert unwrap_invocation({"name": "say", "input": 3}, controls=()) == ("say", {"input": 3}, None)
