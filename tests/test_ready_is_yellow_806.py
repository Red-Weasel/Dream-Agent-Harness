"""In the Conversations list a Ready conversation is yellow, not the grey of a stopped one (DREAM-806).

Owner, 2026-11-29: Working is green, Stopped is grey, and Ready was grey as well. Ready is a conversation waiting
for his next message; it should be told from a stopped one at a glance."""
import re
from pathlib import Path

DESKTOP = Path(__file__).resolve().parents[1] / "dream" / "desktop"
STYLE = (DESKTOP / "workspace-style.css").read_text()
WINDOW = (DESKTOP / "workspace_window.py").read_text()


def colour(selector):
    return re.search(re.escape(selector) + r"\s*\{[^}]*?color:\s*(#[0-9a-fA-F]{6})", STYLE).group(1).lower()


def test_ready_has_its_own_colour_and_it_is_dreams_yellow():
    palette = (DESKTOP.parent / "gui" / "static" / "palette.css").read_text()
    yellow = re.search(r"--palette-yellow:\s*(#[0-9a-fA-F]{6})", palette).group(1).lower()
    assert colour(".workspace-state.ready") == yellow
    grey = re.search(r"\.workspace-activity, \.workspace-state \{[^}]*?color:\s*(#[0-9a-fA-F]{6})", STYLE).group(1).lower()
    assert len({colour(".workspace-state.ready"), colour(".workspace-state.working"),
                colour(".workspace-state.attention"), grey}) == 4, "four states, four colours"


def test_the_list_marks_a_ready_conversation_and_leaves_a_stopped_one_plain():
    assert "elif state == 'ready':" in WINDOW
    assert WINDOW.count("add_class('ready')") == 1
    assert "'stopped'" not in WINDOW.split("activity.get_style_context().add_class('workspace-state')")[1].split("metadata.pack_start")[0], (
        "a stopped conversation gets no state class: it keeps the list's grey")
