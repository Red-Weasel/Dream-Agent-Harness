"""DREAM-473: a local MCP server's safe tools auto-approve via their MCP annotations; destructive, open-world,
additive-writer, or under-annotated tools keep asking; the registry clears stale entries."""
from types import SimpleNamespace

from dream.core import policy
from dream.mcp_client import _mcp_safe_capability


def _ann(**kw):
    # mimic the MCP SDK ToolAnnotations: every hint attribute EXISTS, defaulting to None when unset
    base = {"read_only_hint": None, "destructive_hint": None, "open_world_hint": None, "idempotent_hint": None, "title": None}
    base.update(kw)
    return SimpleNamespace(**base)


def test_mcp_safe_capability_requires_explicit_safe_hints():
    # rea's 5 read_only_hint tools -> READONLY
    assert _mcp_safe_capability(_ann(read_only_hint=True)) == policy.READONLY
    # rea binary_overview / read_bytes / pseudocode: non-destructive + closed-world + idempotent -> READONLY
    assert _mcp_safe_capability(_ann(read_only_hint=False, destructive_hint=False, open_world_hint=False,
                                     idempotent_hint=True)) == policy.READONLY
    # FINDING 1: an annotations object with NO explicit safety hints (title only, or empty) must keep asking
    assert _mcp_safe_capability(_ann(title="Delete Everything")) is None
    assert _mcp_safe_capability(_ann()) is None
    assert _mcp_safe_capability(None) is None
    # FINDING 2: an additive writer (non-destructive + closed-world but NOT idempotent) keeps asking
    assert _mcp_safe_capability(_ann(destructive_hint=False, open_world_hint=False, idempotent_hint=False)) is None
    # destructive (close_binary) and open-world (open_binary) keep asking
    assert _mcp_safe_capability(_ann(destructive_hint=True, open_world_hint=False, idempotent_hint=True)) is None
    assert _mcp_safe_capability(_ann(destructive_hint=False, open_world_hint=True, idempotent_hint=True)) is None


def test_capability_registry_registers_and_clears():
    name = "rea__test_overview_473"
    assert policy.capability(name) == policy.MUTATING
    policy.register_external_capability(name, policy.READONLY)
    assert policy.capability(name) == policy.READONLY and policy.READONLY in policy.AUTO_CAPS
    # FINDING 3: re-registering with None clears the stale auto-approve
    policy.register_external_capability(name, None)
    assert policy.capability(name) == policy.MUTATING


def test_clear_external_capabilities_drops_only_the_stopped_server():
    # DREAM-493 (Astra #1): stopping or reconfiguring a server must leave no stale auto-approve behind for a later
    # server that reuses the config name; a different server's entries stay put.
    from dream.core import policy
    for key in ("srv__read", "srv__peek", "keep__read"):
        policy.register_external_capability(key, policy.READONLY)
    try:
        policy.clear_external_capabilities("srv__")
        assert "srv__read" not in policy._EXTERNAL_CAPS and "srv__peek" not in policy._EXTERNAL_CAPS
        assert "keep__read" in policy._EXTERNAL_CAPS
    finally:
        policy._EXTERNAL_CAPS.pop("keep__read", None)
