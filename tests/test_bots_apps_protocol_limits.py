"""App mutations must never publish configuration the MCP reader refuses."""
import json

import pytest

from dream import config, extensions
from dream.bots import apps
from test_bots_apps import isolated  # noqa: F401


def test_server_capacity_refusal_preserves_file_and_switches():
    config.MCP_CONFIG_PATH.write_text(json.dumps({'servers': [
        {'name': f'fixture-{i}', 'command': 'true', 'args': []} for i in range(32)
    ]}))
    original = config.MCP_CONFIG_PATH.read_bytes()
    overrides = extensions.settings()['overrides'].copy()
    with pytest.raises(ValueError):
        apps.add_server('one-too-many', 'true')
    assert config.MCP_CONFIG_PATH.read_bytes() == original
    assert extensions.settings()['overrides'] == overrides
