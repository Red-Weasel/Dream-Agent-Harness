"""The skill library's own rules, kept when skill presets were removed (DREAM-818; these tests lived in
tests/test_skill_presets.py): a plugin's copy of a built-in's name is a note, a plain duplicate still warns; a skill
you made is removed to the trash and a built-in never is; a plugin's skill is edited as your copy, which follows its
plugin's switch; without a session selection the wake index is the curated one and search sees every enabled skill."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from dream import config
from dream.skills import loader
from dream.tools import installed_skill_tools as ist


@pytest.fixture(autouse=True)
def _fresh_skill_cache(monkeypatch):
    monkeypatch.setattr(ist, "_CACHE", None)


def _skill(root: Path, name: str, desc: str) -> None:
    (root / name).mkdir(parents=True)
    (root / name / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {desc}\n---\nbody\n")


def test_the_wake_index_is_curated_and_search_sees_every_enabled_skill(tmp_path, monkeypatch):
    _skill(tmp_path / "skills", "clause-notes", "Keep notes on contract clauses.")
    monkeypatch.setenv("DREAM_SKILL_DIRS", str(tmp_path / "skills"))
    monkeypatch.setattr(config, "bundled_skill_dirs", lambda: [tmp_path / "skills" / "research"])
    _skill(tmp_path / "skills", "research", "Find and weigh sources.")
    _skill(tmp_path / "skills", "coding", "Change code.")
    assert [ln.split(" — ")[0] for ln in ist.index_lines()] == ["research"]
    assert {s.name for s in ist.installed(refresh=True)} == {"clause-notes", "research", "coding"}


def test_an_intended_plugin_alias_is_a_note_and_a_plain_duplicate_still_warns(tmp_path, monkeypatch):
    from dream import plugins

    _skill(tmp_path / "curated", "understand", "Ours.")
    _skill(tmp_path / "plugin", "understand", "The plugin's.")
    _skill(tmp_path / "other", "understand", "A plain copy.")
    owner = SimpleNamespace(name="understand-anything")
    monkeypatch.setattr(plugins, "owner", lambda path: owner if "plugin" in path.parts else None)
    notes: list[str] = []
    skills, warnings = loader.discover([tmp_path / "curated", tmp_path / "plugin", tmp_path / "other"], aliases=notes)
    assert [s.name for s in skills] == ["understand", "understand-anything:understand"]
    assert len(notes) == 1 and "understand-anything:understand" in notes[0]
    assert len(warnings) == 1 and "shadowed" in warnings[0] and str(tmp_path / "other") in warnings[0]


def test_remove_moves_your_skill_to_the_trash_and_never_touches_a_builtin(monkeypatch):
    from dream.skills import editor

    monkeypatch.delenv("DREAM_SKILL_DIRS", raising=False)
    text = "---\nname: {0}\ndescription: Mine.\n---\nbody\n"
    editor.create("clause-notes", text.format("clause-notes"))
    research = editor.read("research")
    assert research["origin"] == "builtin" and editor.read("clause-notes")["origin"] == "yours"
    with pytest.raises(ValueError, match="cannot be deleted"):
        editor.remove("research", research["sha256"])
    copy = editor.save("research", research["content"] + "\nmine\n", research["sha256"])
    assert copy["origin"] == "copy"
    with pytest.raises(editor.Conflict):
        editor.remove("research", research["sha256"])
    assert editor.remove("research", copy["sha256"])["restored"] is True
    gone = editor.remove("clause-notes", editor.read("clause-notes")["sha256"])
    assert gone["restored"] is False and Path(gone["trash"], "SKILL.md").is_file()
    names = {s["name"] for s in editor.listing()["skills"]}
    assert "clause-notes" not in names and editor.read("research")["origin"] == "builtin"


def test_a_plugins_agents_are_offered_while_it_is_enabled(tmp_path):
    from dream import extensions, plugins
    from dream.core import subagents
    from test_plugins import _plugin

    _plugin(tmp_path / "plugins", "full", agent=True)
    plugins.load(tmp_path / "plugins")
    assert "greeter" in subagents.local_subagents()
    extensions.set_enabled(extensions.extension_id("plugin", "full"), False)
    plugins.load(tmp_path / "plugins")
    assert "greeter" not in subagents.local_subagents()


def test_a_plugin_skill_is_edited_as_your_copy_and_the_plugin_files_stay(tmp_path):
    from dream import plugins
    from dream.skills import editor
    from test_plugins import _plugin

    source = _plugin(tmp_path / "plugins", "full", skill=True) / "skills" / "greet" / "SKILL.md"
    before = source.read_bytes()
    plugins.load(tmp_path / "plugins")
    ist.inventory(refresh=True)
    theirs = editor.read("greet-people")
    assert theirs["origin"] == "plugin"
    mine = editor.save("greet-people", theirs["content"] + "\nMy way.\n", theirs["sha256"])
    assert mine["origin"] == "copy" and source.read_bytes() == before
    assert editor.remove("greet-people", mine["sha256"])["restored"] is True
    assert editor.read("greet-people")["origin"] == "plugin" and source.read_bytes() == before


def test_a_plugin_skill_copy_follows_its_plugins_switch(tmp_path):
    from dream import extensions, plugins
    from dream.skills import editor
    from test_plugins import _plugin

    _plugin(tmp_path / "plugins", "full", skill=True)
    plugins.load(tmp_path / "plugins")
    ist.inventory(refresh=True)
    theirs = editor.read("greet-people")
    mine = editor.save("greet-people", theirs["content"] + "\nMine.\n", theirs["sha256"])
    assert mine["origin"] == "copy" and mine["copy_of"] == "full:greet-people"
    assert "greet-people" in {s.name for s in ist.installed(refresh=True)}
    extensions.set_enabled(extensions.extension_id("plugin", "full"), False)   # the plugin off: the copy off too
    assert "greet-people" not in {s.name for s in ist.installed(refresh=True)}
