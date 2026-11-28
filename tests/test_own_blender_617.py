"""DREAM-617: Dream's own live Blender keeps its reserved name; nobody else gets it.

The name "blender" is refused to configured servers because that server's tools run without approval. Dream's
own entry was refused with them, so live Blender never started. What tells the two apart is the entry's type
(mcp_registry.OwnConfig), which only code makes; nothing an entry says about itself counts.
"""
from __future__ import annotations

from copy import deepcopy

from dream import extensions
from dream.mcp_client import McpClients, parse_config_document
from dream.mcp_registry import OwnConfig, copy_config_origin

ENTRY = {"name": "blender", "command": "/nonexistent/dream-617-launcher", "args": ["--x"],
         "_dream_source": "Dream live Blender (DREAM-109)"}


async def test_a_plain_entry_with_the_reserved_name_is_refused_whoever_passes_it():
    clients = McpClients()
    try:
        tools, warnings = await clients.start([dict(ENTRY)])       # says it is Dream's; is plain data
        assert tools == [] and len(warnings) == 1 and "reserved for Dream's sandboxed live Blender" in warnings[0]
        assert clients.servers == {}                               # nothing was launched
    finally:
        await clients.stop()


async def test_dreams_own_entry_passes_the_name_rule_and_is_launched():
    clients = McpClients()
    try:
        tools, warnings = await clients.start([OwnConfig(ENTRY)])
        assert tools == [] and warnings and not any("reserved" in w for w in warnings)
        assert "mcp server 'blender' failed to start" in warnings[0]     # it got as far as the (missing) launcher
    finally:
        await clients.stop()


async def test_an_own_entry_does_not_lend_its_pass_to_a_second_entry_of_the_same_name():
    clients = McpClients()
    try:
        _, warnings = await clients.start([dict(ENTRY, command="/nonexistent/other"), OwnConfig(ENTRY)])
        assert any("reserved for Dream's sandboxed live Blender" in w for w in warnings)
        assert not any("/nonexistent/other" in w for w in warnings)      # the plain one was never tried
    finally:
        await clients.stop()


def test_the_other_rules_still_apply_to_an_own_entry():
    rows, warnings = parse_config_document({"servers": [dict(ENTRY, args="not a list")]}, own=frozenset({0}))
    assert rows == [] and "'args' must be a list" in warnings[0]


def test_the_type_survives_the_copies_dream_makes_and_only_while_the_entry_is_unchanged():
    own = OwnConfig(ENTRY)
    assert isinstance(copy_config_origin(own, dict(own)), OwnConfig)
    assert isinstance(deepcopy(own), OwnConfig)                    # what a session hands its child agents
    assert isinstance(extensions.filter_mcp_configs([own])[0], OwnConfig)
    for key, value in (("command", "/bin/sh"), ("args", ["-c", "x"]), ("name", "other"), ("env", {"A": "1"})):
        assert type(copy_config_origin(own, {**own, key: value})) is dict
    assert type(copy_config_origin(dict(ENTRY), dict(ENTRY))) is dict


def test_the_real_managed_entry_is_of_that_type(tmp_path, monkeypatch):
    from dream.media import blender_live
    monkeypatch.setattr(blender_live, "unavailable", lambda workspace, display=None: None)
    monkeypatch.setattr(blender_live, "_checked_blender", lambda: (tmp_path / "blender", None))
    monkeypatch.setattr(blender_live, "x11_display", lambda: (":0", None))
    entries, warnings = blender_live.managed_servers(tmp_path)
    assert not warnings and len(entries) == 1 and isinstance(entries[0], OwnConfig)
    assert entries[0]["name"] == blender_live.SERVER_NAME == "blender"
