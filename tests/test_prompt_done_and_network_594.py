"""DREAM-594: the system prompt's Studio sentences agree with the session's tools and with the preview's network rule.

(1) Description mode's base named `done` in every session ("done(path) reports console errors", "finish with done"),
although a skill preset can leave that tool out: Finance has no `studio` group, so its session has no `done`. The base
now names `done` only when the session's preset keeps it. Default, and every preset that keeps the tool, send the
base byte for byte as before.
(2) The full base said "(the preview has the internet)" and, in its Studio bullet, "The hidden frame has no network,
like the panel", while the hidden frame lets https to a public host through (dream/gui/preview.py, DREAM-234). The
bullet now states the preview's own rule.

No model, no network: the name lookup of the preview's rule is faked."""
from types import SimpleNamespace

import pytest

from dream import presets
from dream.core import system_prompt
from dream.core.sandbox_net import _Refused
from dream.gui import preview
from dream.tools import installed_skill_tools, registry

# The two description-base sentences that name `done`, and what a session without the tool is sent instead.
VERIFIER_WITH = ("done(path) reports console\nerrors; fix them. Let the verifier check visuals after done; "
                 "directed checks follow its schema.")
VERIFIER_WITHOUT = "The verifier's directed checks\nfollow its schema."
PAGES_WITH = "no localStorage; finish with done and concise delivery."
PAGES_WITHOUT = "no localStorage; finish with concise delivery."
NAMES_DONE = ("done(path)", "after done", "finish with done")


def _session(monkeypatch, name):
    """This process's session preset, as presets.start_session leaves it for the shipped preset `name` (None: Default)."""
    preset = None if name is None else presets._normal(name, presets._builtins()[name])
    monkeypatch.setattr(presets, "_SESSION", preset)
    monkeypatch.setattr(presets, "_SESSION_NAME", name or presets.DEFAULT)


def _described(monkeypatch, name):
    _session(monkeypatch, name)
    return system_prompt.base_text(None, discovery_mode="descriptions")


def test_a_finance_session_has_no_done_tool_and_its_description_base_names_none(monkeypatch):
    default = _described(monkeypatch, None)
    assert default.count(VERIFIER_WITH) == 1 and default.count(PAGES_WITH) == 1   # the sentences the fix is about

    _session(monkeypatch, "Finance")
    assert "done" not in registry.build()["names"], "the shipped Finance preset leaves the Studio tools out"
    finance = system_prompt.base_text(None, discovery_mode="descriptions")
    assert not any(phrase in finance for phrase in NAMES_DONE)
    # nothing else moved: the page rule, the verifier's schema and every other sentence are as they were
    assert finance == default.replace(VERIFIER_WITH, VERIFIER_WITHOUT).replace(PAGES_WITH, PAGES_WITHOUT)
    assert "User-facing pages use one index.html in a named\nfolder, edit that same file in parts" in finance


@pytest.mark.parametrize("name", [None, "Software Development", "Security", "Creative"])
def test_a_session_that_has_done_is_sent_the_description_base_unchanged(monkeypatch, name):
    # Software Development and Creative keep the `studio` group; Security names the one tool; Default filters nothing.
    text = _described(monkeypatch, name)
    assert "done" in registry.build()["names"]
    assert text == (system_prompt.DESCRIPTION_BASE
                    .replace("__MEMORY_DIR__", str(system_prompt.config.MEMORY_DIR))
                    .replace("__IDENTITY_FILE__", str(system_prompt.config.IDENTITY_FILE))
                    .replace("__THREADS_FILE__", str(system_prompt.config.THREADS_FILE)))
    assert all(phrase in text for phrase in NAMES_DONE)


def test_the_assembled_prompt_follows_the_preset_and_does_not_change_between_builds(monkeypatch, tmp_path):
    from dream.core import instructions
    from dream.memory import project
    store = SimpleNamespace(project=None, previous_session=lambda session_id, scope=None: None,
                            top_memories=lambda limit=8, scope=None, active=False: [])
    monkeypatch.setattr(system_prompt.config, "IDENTITY_FILE", tmp_path / "IDENTITY.md")
    monkeypatch.setattr(system_prompt.config, "THREADS_FILE", tmp_path / "THREADS.md")
    monkeypatch.setattr(system_prompt, "_open_work", lambda store, scope: [])
    monkeypatch.setattr(system_prompt.skills, "index_lines", lambda store, scope=None: [])
    monkeypatch.setattr(installed_skill_tools, "installed", lambda refresh=False: [])
    monkeypatch.setattr(instructions, "as_prompt_section", lambda: "")
    monkeypatch.setattr(instructions, "project_instructions", lambda workspace: "")
    monkeypatch.setattr(project, "prompt_section", lambda workspace: "")

    def build():
        return str(system_prompt.build_system_prompt(store, "s", discovery_mode="descriptions"))

    _session(monkeypatch, "Finance")
    first = build()
    assert not any(phrase in first for phrase in NAMES_DONE) and PAGES_WITHOUT in first
    assert build() == first, "the same text for every request of the session"
    _session(monkeypatch, None)
    assert all(phrase in build() for phrase in NAMES_DONE)


async def test_the_full_base_states_the_previews_network_rule_once(monkeypatch):
    bullet = system_prompt.BASE[system_prompt.BASE.index("- Studio (see what you made)"):
                                system_prompt.BASE.index("- Visual answers (Studio)")]
    assert "The hidden frame reaches the public internet over https only, like the panel." in bullet
    assert "(the preview has the internet)" in system_prompt.BASE
    for text in (system_prompt.BASE, system_prompt.COMPACT_BASE, system_prompt.DESCRIPTION_BASE):
        assert "no network" not in text

    # What the hidden frame's own rule lets through: https to a public host, never plain http or a local name.
    async def resolved(host):
        if host != "cdn.example.org":
            raise _Refused(f"{host} is this machine")
        return ["93.184.216.34"]

    monkeypatch.setattr(preview, "_public_addresses", resolved)
    assert await preview._allowed("https://cdn.example.org/three.module.js")
    assert not await preview._allowed("http://cdn.example.org/three.module.js")
    assert not await preview._allowed("https://localhost/private")
