"""Passive Apps metadata names the actual transport and never exposes credentials."""
import json

from dream import config
from dream.bots import apps
from test_bots_apps import isolated  # noqa: F401


def test_configured_sse_metadata_is_truthful_private_and_passive():
    config.MCP_CONFIG_PATH.write_text(json.dumps({'servers': [{
        'name': 'fixture-sse', 'transport': 'sse',
        'url': 'https://example.org/events?credential=private-query-marker',
        'headers': {'Authorization': 'Bearer private-header-marker'},
    }]}))
    original = config.MCP_CONFIG_PATH.read_bytes()
    result = apps.listing()
    assert len(result['servers']) == 1
    server = result['servers'][0]
    assert server['transport'] == 'sse'
    assert server['about'] == 'SSE MCP · example.org'
    assert server['connection'] == 'not-tested'
    assert 'private-query-marker' not in str(result)
    assert 'private-header-marker' not in str(result)
    assert config.MCP_CONFIG_PATH.read_bytes() == original
