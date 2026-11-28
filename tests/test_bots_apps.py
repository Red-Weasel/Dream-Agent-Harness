"""Real settings/trust services, isolated files; never start MCP or import plugin code."""
import json
import os
import stat
from concurrent.futures import ThreadPoolExecutor

import pytest

from dream import config, extensions, plugins
from dream.bots import apps
from dream.mcp_client import McpClients, load_config
from dream.tools import installed_skill_tools


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("DREAM_EXTENSION_SETTINGS", str(tmp_path / "config" / "extensions.json"))
    monkeypatch.setenv("DREAM_SKILL_DIRS", str(tmp_path / "skills"))
    monkeypatch.setattr(config, "PLUGINS_DIR", tmp_path / "plugins")
    monkeypatch.setattr(config, "CUSTOM_TOOLS_DIR", tmp_path / "tools")
    monkeypatch.setattr(config, "MCP_CONFIG_PATH", tmp_path / "config" / "mcp.json")
    monkeypatch.setattr(installed_skill_tools, "_CACHE", None)
    monkeypatch.setattr(extensions, "_RUNTIME", {})
    config.MCP_CONFIG_PATH.parent.mkdir()
    monkeypatch.setattr(McpClients, "start", lambda *args, **kwargs: pytest.fail("owner controls must not start MCP"))
    plugins.load()


def mcp(path, name="example"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"servers": [{"name": name, "command": "python", "args": ["--token", "private-value"],
        "env": {"PRIVATE_KEY": "private-env"}}]}))


def plugin(name="owner", *, source=False):
    root = config.PLUGINS_DIR / name
    root.mkdir(parents=True)
    (root / "plugin.yaml").write_text(f"name: {name}\ndescription: Owner plugin\nenabled: false\n")
    mcp(root / "mcp.json", "plugin-server")
    if source:
        tools = root / "tools"
        tools.mkdir()
        (tools / "example.py").write_text("raise RuntimeError('THIS MUST NEVER BE IMPORTED')\n")
    return root


def test_server_switch_persists_explicit_values_and_retains_parent_gate():
    mcp(config.MCP_CONFIG_PATH)
    plugin()
    listing = apps.listing()
    assert {row["id"] for row in listing["servers"]} == {"example", "plugin-server"}
    assert "private-value" not in str(listing) and "private-env" not in str(listing)
    assert all(row["connection"] == "not-tested" for row in listing["servers"])
    first = apps.set_server("example", False)
    second = apps.set_server("example", False)
    assert first == second and first["server"]["state"] == "off"
    rows, warnings = load_config(config.MCP_CONFIG_PATH)
    assert not warnings and extensions.filter_mcp_configs(rows) == []
    assert apps.set_server("example", True)["server"]["on"]
    assert extensions.filter_mcp_configs(rows)[0]["name"] == "example"
    child = apps.set_server("plugin-server", True)["server"]
    assert child["configured"] and not child["on"] and child["parent"] == "owner"
    assert child["parent_id"] == "plugin:owner" and "parent" in child["reason"]
    assert apps.set_plugin("owner", True)["affected"] == ["plugin-server"]
    assert apps.set_server("plugin-server", True)["server"]["on"]
    assert apps.set_plugin("owner", False)["plugin"]["on"] is False
    assert extensions.settings()["overrides"] == {"mcp:example": True, "mcp:plugin-server": True, "plugin:owner": False}


@pytest.mark.parametrize("call", [apps.set_server, apps.set_plugin])
@pytest.mark.parametrize("value", [None, "true", 1, [], {}])
def test_switch_rejects_nonboolean_without_mutating_settings(call, value):
    with pytest.raises(ValueError, match="explicit"):
        call("missing", value)
    assert not extensions.settings_path().exists()


def test_unknown_switch_and_untrusted_enable_are_rejected_without_import():
    with pytest.raises(ValueError, match="no longer configured"):
        apps.set_server("missing", True)
    with pytest.raises(ValueError, match="no longer installed"):
        apps.set_plugin("missing", True)
    plugin(source=True)
    with pytest.raises(ValueError, match="Review and approve"):
        apps.set_plugin("owner", True)
    assert not extensions.is_enabled("plugin:owner", False)
    assert apps.listing()["plugins"][0]["review"] == "needs"
    assert not apps.set_plugin("owner", False)["plugin"]["on"]


def test_review_and_approve_exact_current_sources_without_import():
    root = plugin(source=True)
    connectors = root / "sleepwalk"
    connectors.mkdir()
    (connectors / "source.py").write_text("raise RuntimeError('NO CONNECTOR IMPORT')\n")
    review = apps.review_plugin("owner")
    assert {row["name"] for row in review["modules"]} == {"tools/example.py", "sleepwalk/source.py"}
    assert all(len(row["sha256"]) == 64 and "raise RuntimeError" in row["source"] for row in review["modules"])
    assert str(root) not in str(review)
    hashes = {row["id"]: row["sha256"] for row in review["modules"]}
    result = apps.approve_plugin("owner", hashes)
    assert result["plugin"]["on"] and result["plugin"]["review"] == "reviewed"
    assert apps.approve_plugin("owner", hashes) == result  # same explicit approval is safe to retry
    assert len(extensions.settings()["trusted_modules"]) == 2


@pytest.mark.parametrize("change", ["modified", "added", "removed"])
def test_changed_review_cannot_enable_plugin(change):
    root = plugin(source=True)
    review = apps.review_plugin("owner")
    hashes = {row["id"]: row["sha256"] for row in review["modules"]}
    if change == "modified":
        (root / "tools" / "example.py").write_text("raise RuntimeError('CHANGED')\n")
    elif change == "added":
        (root / "tools" / "added.py").write_text("raise RuntimeError('ADDED')\n")
    else:
        (root / "tools" / "example.py").unlink()
    with pytest.raises(ValueError, match="changed since review"):
        apps.approve_plugin("owner", hashes)
    assert not extensions.is_enabled("plugin:owner", False)
    assert extensions.settings()["trusted_modules"] == {}


def test_add_command_saves_disabled_effective_config_and_preserves_other_settings():
    config.MCP_CONFIG_PATH.write_text(json.dumps({"servers": [], "owner_setting": {"keep": True}}))
    result = apps.add_server("my-server", 'python -m example --folder "folder with spaces"')
    assert result["server"]["id"] == "my-server" and not result["server"]["on"]
    assert result["server"]["connection"] == "not-tested"
    raw = json.loads(config.MCP_CONFIG_PATH.read_text())
    assert raw == {"owner_setting": {"keep": True}, "servers": [{"name": "my-server", "command": "python",
        "args": ["-m", "example", "--folder", "folder with spaces"]}]}
    assert stat.S_IMODE(config.MCP_CONFIG_PATH.stat().st_mode) == 0o600
    rows, warnings = load_config(config.MCP_CONFIG_PATH)
    assert not warnings and extensions.filter_mcp_configs(rows) == []
    apps.set_server("my-server", True)
    assert extensions.filter_mcp_configs(rows) == rows
    with pytest.raises(ValueError, match="already exists"):
        apps.add_server("MY-SERVER", "anything")


@pytest.mark.parametrize("url", ["https://mcp.example.invalid/api", "http://127.0.0.1:8456/mcp", "http://[::1]:8456/mcp"])
def test_add_http_server_persists_supported_transport_disabled(url):
    result = apps.add_server("remote", url)
    assert result["server"]["transport"] == "http" and result["server"]["state"] == "off"
    assert result["server"]["connection"] == "not-tested"
    raw = json.loads(config.MCP_CONFIG_PATH.read_text())
    assert raw["servers"] == [{"name": "remote", "transport": "http", "url": url}]
    rows, warnings = load_config(config.MCP_CONFIG_PATH)
    assert not warnings and rows[0]["url"] == url
    assert extensions.filter_mcp_configs(rows) == []


@pytest.mark.parametrize("name,command", [("dream", "python"), ("mcp", "python"), ("blender", "python"),
    ("a__b", "python"), ("../bad", "python"), ("x", '"" --arg'), ("x", "python; echo bad"), ("x", "python | other"),
    ("x", "python\nother"), ("x", "python 'unterminated"), ("x", "http://remote.invalid/mcp"),
    ("x", "https://user:password@remote.invalid/mcp"), ("x", "file:///tmp/file"),
    ("x", "https://remote.invalid:wrong/mcp"), ("x", "https://remote.invalid/mcp#fragment")])
def test_add_rejects_malformed_commands_urls_and_reserved_names(name, command):
    with pytest.raises(ValueError):
        apps.add_server(name, command)
    assert not config.MCP_CONFIG_PATH.exists()
    assert not extensions.settings_path().exists()


def test_add_refuses_plugin_collision_and_keeps_malformed_settings():
    plugin()
    with pytest.raises(ValueError, match="already exists"):
        apps.add_server("plugin-server", "python")
    config.MCP_CONFIG_PATH.write_text("{not-json")
    with pytest.raises(ValueError, match="invalid"):
        apps.add_server("new", "python")
    assert config.MCP_CONFIG_PATH.read_text() == "{not-json"


def test_add_refuses_config_symlink(tmp_path):
    outside = tmp_path / "outside.json"
    outside.write_text('{"servers":[]}')
    config.MCP_CONFIG_PATH.symlink_to(outside)
    with pytest.raises(ValueError, match="safely"):
        apps.add_server("new", "python")
    assert outside.read_text() == '{"servers":[]}'


def test_concurrent_adds_preserve_both_and_duplicate_does_not_overwrite():
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda name: apps.add_server(name, "python"), ["one", "two"]))
    assert {row["server"]["id"] for row in results} == {"one", "two"}
    assert {row["name"] for row in json.loads(config.MCP_CONFIG_PATH.read_text())["servers"]} == {"one", "two"}
    assert not extensions.is_enabled("mcp:one") and not extensions.is_enabled("mcp:two")
