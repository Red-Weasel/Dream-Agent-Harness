"""DREAM-594: the system prompt's Studio sentences agree with the session's tools and with the preview's network rule.

(1) Description mode's base names `done` ("done(path) reports console errors", "finish with done"). A skill preset
could leave that tool out, and the base then said the same without it. Skill presets are gone (DREAM-818): every
session has `done`, and the base is sent byte for byte as written.
(2) The full base said "(the preview has the internet)" and, in its Studio bullet, "The hidden frame has no network,
like the panel", while the hidden frame lets https to a public host through (dream/gui/preview.py, DREAM-234). The
bullet now states the preview's own rule.

No model, no network: the name lookup of the preview's rule is faked."""
from types import SimpleNamespace

from dream.core import system_prompt
from dream.core.sandbox_net import _Refused
from dream.gui import preview
from dream.tools import installed_skill_tools, registry

NAMES_DONE = ("done(path)", "after done", "finish with done")


def test_a_session_has_done_and_is_sent_the_description_base_unchanged():
    text = system_prompt.base_text(None, discovery_mode="descriptions")
    assert "done" in registry.build()["names"]
    assert text == (system_prompt.DESCRIPTION_BASE
                    .replace("__MEMORY_DIR__", str(system_prompt.config.MEMORY_DIR))
                    .replace("__IDENTITY_FILE__", str(system_prompt.config.IDENTITY_FILE))
                    .replace("__THREADS_FILE__", str(system_prompt.config.THREADS_FILE)))
    assert all(phrase in text for phrase in NAMES_DONE)


def test_the_assembled_prompt_names_done_and_does_not_change_between_builds(monkeypatch, tmp_path):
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

    first = build()
    assert all(phrase in first for phrase in NAMES_DONE)
    assert build() == first, "the same text for every request of the session"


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
