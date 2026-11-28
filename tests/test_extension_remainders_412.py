"""Rust audit B78/79/121–123: truthful extension state and session-owned offers."""
import json

import pytest

from dream import config, extensions, plugins
from dream.skills import editor, loader
from dream.tools import plugin_tools
from dream.tools.context import ToolContext, bind_context
from test_extensions import isolated, plugin, skill, tool_module, trust_tool  # noqa: F401


def test_usage_projects_only_observed_fields():
    extensions.record_usage("skill:example", "opened")
    path = extensions.settings_path()
    data = json.loads(path.read_text())
    row = data["usage"]["skill:example"]
    row.update(state="not_observed", private_metadata="do not expose")
    path.write_text(json.dumps(data))
    assert extensions.usage("skill:example") == {
        "state": "observed", "counts": {"opened": 1},
        "first_observed_at": row["first_observed_at"],
        "last_observed_at": row["last_observed_at"],
    }
    assert json.loads(path.read_text())["usage"]["skill:example"] == row


@pytest.mark.parametrize("operation", [extensions.usage, extensions.clear_override])
@pytest.mark.parametrize("corrupt", [False, True])
def test_invalid_identifier_checked_before_storage(operation, corrupt):
    path = extensions.settings_path()
    if corrupt:
        path.parent.mkdir(parents=True)
        path.write_text("broken settings")
    before = sorted(path.parent.iterdir()) if path.parent.exists() else []
    with pytest.raises(ValueError, match="qualified id"):
        operation("unqualified")
    assert (sorted(path.parent.iterdir()) if path.parent.exists() else []) == before
    if not corrupt:
        assert not path.parent.exists(), "invalid request must not create a settings directory/lock"


@pytest.mark.parametrize("manifest_disabled", [False, True])
def test_trusted_module_enable_reports_disabled_parent(tmp_path, manifest_disabled):
    package = plugin(config.PLUGINS_DIR)
    if manifest_disabled:
        with (package / "plugin.yaml").open("a") as out:
            out.write("enabled: false\n")
    marker = tmp_path / "must-not-import"
    module = tool_module(package / "tools", marker)
    plugins.load()
    trust_tool(module, "sample")
    if not manifest_disabled:
        extensions.set_enabled("plugin:sample", False)
    result = extensions.set_enabled(extensions.tool_module_id(module, "sample"), True)
    assert result["override"] is True
    assert result["configured_enabled"] is False
    assert result["enabled"] is False
    assert not marker.exists()
    extensions.set_enabled("plugin:sample", True)
    result = extensions.set_enabled(extensions.tool_module_id(module, "sample"), True)
    assert result["configured_enabled"] is result["enabled"] is True


@pytest.mark.parametrize("manifest_disabled", [False, True])
def test_skill_editor_identifies_disabled_parent(manifest_disabled):
    package = plugin(config.PLUGINS_DIR)
    if manifest_disabled:
        with (package / "plugin.yaml").open("a") as out:
            out.write("enabled: false\n")
    path = skill(package / "skills")
    plugins.load()
    if not manifest_disabled:
        extensions.set_enabled("plugin:sample", False)
    item = loader.FileSkill("Portable", "description", path / "SKILL.md", path,
                            "sample", provenance="dream-plugin", parent_extension="plugin:sample")
    info = editor._info(item, originals=set())
    assert info["extension_id"] == "skill:portable"
    assert info["parent_enabled"] is False
    assert info["enabled"] is False
    extensions.set_enabled("plugin:sample", True)
    info = editor._info(item, originals=set())
    assert info["parent_enabled"] is info["enabled"] is True


@pytest.mark.parametrize("kind", ["plugins", "skills"])
def test_suggestion_offers_and_reset_belong_to_each_context(kind, monkeypatch):
    monkeypatch.setattr(plugin_tools, "studio", lambda: None)
    a = ToolContext(None, None, None, "session-a")
    b = ToolContext(None, None, None, "session-b")
    def offer():
        return plugin_tools._card(kind, [{"id": "example", "what": "description"}], False)["content"][0]["text"]
    with bind_context(a):
        plugin_tools.reset_offers()
        assert "already shown" not in offer()
        assert "already shown" in offer()
    with bind_context(b):
        assert "already shown" not in offer()
        assert "already shown" in offer()
    with bind_context(a):
        plugin_tools.reset_offers()
        assert "already shown" not in offer()
    with bind_context(b):
        assert "already shown" in offer(), "resetting one session must not affect another"
        result = plugin_tools._card(kind, [{"id": "example", "what": "description"}], True)
        assert "already shown" not in result["content"][0]["text"]
