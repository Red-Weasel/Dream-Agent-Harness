"""DREAM-595: the read-only helper roles on the HTTP backend can search file contents.

They are told to search broadly; with only read_file and list_dir that meant reading a repository file by file.
"""
import pytest

from dream.core import policy
from dream.core.subagents import local_subagents, subagents
from dream.tools.native import NATIVE_TOOLS


@pytest.mark.parametrize("role", ["explorer", "reviewer"])
def test_a_reader_role_can_search_and_still_holds_nothing_that_changes_anything(role):
    tools = local_subagents()[role].tool_names
    assert "grep" in tools
    assert "grep" in {tool.name for tool in NATIVE_TOOLS}, "the role names a tool the HTTP backend does not have"
    assert {name: policy.capability(name) for name in tools} == dict.fromkeys(tools, policy.READONLY)
    assert "Grep" in subagents()[role].tools        # the same role on the SDK backend already could
