"""Latest dialogue, project evidence and guidance survive explicit local recovery.

DREAM-352 restores bounded context without a provider turn. The source transcript
stays intact, generated notes stay excluded, and foreign workspaces are refused.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from dream import config
from dream.core import turn_origin, session_recovery, profiles
from dream.core.backends.openai_compat import OpenAICompatBackend
from dream.core.providers import PROVIDERS
from copy import deepcopy
from dream.core.backends.base import Event
from dream.memory import project as project_memory
from dream.memory.store import MemoryStore
from dream.skills import loader
from dream.skills.selection import select_for_task
from dream.tui import app as app_mod
from test_task_guidance_integration import engine as _guidance_engine

engine = _guidance_engine

BLENDER_TOOLS = ("blender__get_scene_info", "blender__execute_blender_code", "read_file", "write_file")  # offered at every desktop session
BLENDER_CALL = "blender__execute_blender_code"
# The shape of the 2026-09-24 restore prompt: a modelling session's opening exchange, in the selector's
# frontend-design words, about no web page.
MODELLING_RESTORE = (
    "[context restored from a previous session — continue from here, don't re-answer]\n"
    "Resuming session 20260924-2101-ab12 (123 turns).\n"
    "Recent exchange:\n"
    "- user: Here are the reference photos of the vehicle. Model it with a distinctive aesthetic: the look and feel "
    "of the reference, a restrained color palette, clean typography on the badges.\n"
    "- assistant: Plan: 1) analyse the reference photos 2) block out the body 3) refine the shell 4) materials.\n"
    "- user: Go ahead with phase 1.\n\nReady to continue."
)
MODELLING_EXCHANGE = MODELLING_RESTORE.split("\n", 1)[1]     # the same words as the owner's own message
LANDING_PAGE = "Design a distinctive landing page with strong typography and a real visual identity"
# The gate's eight web-page prompts (its full strings) with what pristine selects for each: a session that merely
# OFFERS the Blender tools must select exactly this. Each carries a frontend-design word and no page word, so each
# exercises the rule.
OFFERED_ONLY = [
    ("Redesign the pricing page with a distinctive look and feel", ("frontend-design",)),
    ("Give our homepage a stronger visual identity", ("frontend-design",)),
    ("Build a portfolio site with distinctive typography.", ("coding", "frontend-design")),
    ("Restyle the front-end with a new color palette.", ("frontend-design",)),
    ("Design the About page with better typography.", ("frontend-design",)),
    ("Pick a color palette and typography for the docs site", ("frontend-design",)),
    ("The dashboard needs a redesign: it looks like a template", ("frontend-design",)),
    ("Make the signup flow feel distinctive", ("frontend-design",)),
]
PLAN = ("# Plan: the shell\n\n"
        "Status: ● done · ◐ in progress · ○ not started — updated 2026-09-24 23:10 by Dream\n\n"
        "## ● 1. Reference analysis\n- ● measure the references\n\n> **Summary:** proportions fixed\n\n"
        "## ◐ 2. Body blockout\n- ● hull\n- ○ cabin\n\n"
        "## ○ 3. Materials\n- ○ paint\n")


@pytest.fixture(scope="module")
def curated():
    skills, warnings = loader.discover(config.bundled_skill_dirs())
    assert not warnings, warnings
    return skills


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SESSIONS_DIR", tmp_path / "sessions")
    monkeypatch.setattr(config, "MEMORY_DIR", tmp_path / "memory")
    monkeypatch.setattr(profiles, "settings_path", lambda: tmp_path / "settings.json")
    s = MemoryStore(tmp_path / "memory.db")
    s.project = project_memory.project_key(tmp_path)
    yield s
    s.close()


def rows(store, session_id, n):
    """A session of n rows, 'row 1' .. 'row n', user and assistant alternating."""
    store.start_session(session_id, "Earlier work")
    for i in range(1, n + 1):
        store.add_turn(session_id, "user" if i % 2 else "assistant", f"row {i}")


def recovery_engine(store, workspace):
    """Real stored dialogue and HTTP context; every provider request is forbidden."""
    store.start_session("current", project=project_memory.project_key(workspace))
    backend = OpenAICompatBackend(provider=PROVIDERS['openai'], model='fixture',
        system_prompt='Keep owner instructions.', tools=[], permission_cb=None,
        profile=profiles.PROFILES['balanced'])
    def forbidden(*args, **kwargs):
        pytest.fail('Local resume must not request a model turn')
    backend.ask = forbidden
    return SimpleNamespace(store=store, session_id="current", workspace=workspace, backend=backend)


def restored(engine, identifier):
    before = deepcopy(engine.backend.messages)
    source = engine.store.session_turns(identifier, limit=10000)
    result = session_recovery.resume(engine, identifier)
    assert result['source_session_id'] == identifier
    assert engine.store.session_turns(identifier, limit=10000) == source
    assert json.loads(Path(result['archive']).read_text())['messages'] == before
    assert engine.backend.messages[-1]['name'] == 'dream_recovery_instruction'
    marker = engine.store.session_turns(engine.session_id)[-1]
    assert marker['tool_name'] == turn_origin.RESUME
    return engine.backend.messages[-1]['content']


class BlenderThenReplies:
    """A backend whose first turn makes one Blender call (`call`: the tool's name as the backend reports it); every turn
    ends with one reply."""

    def __init__(self, call=BLENDER_CALL):
        self.prompts, self.prepared, self.turns, self.call = [], [], 0, call

    def prepare_turn(self, tools):
        self.prepared.append(tuple(tools))

    async def ask(self, prompt):
        self.prompts.append(prompt)
        self.turns += 1
        if self.turns == 1:
            yield Event("tool_use", {"name": self.call, "input": {"code": "import bpy"}})
            yield Event("tool_result", {"name": self.call, "content": "ok"})
        yield Event("assistant_done", "ok")
        yield Event("result", {"is_error": False})


# --- #91: the latest turns and the workspace's state --------------------------------------------------------


def test_session_turns_latest_gives_the_last_n_rows_oldest_first(store):
    rows(store, "s", 50)
    assert [t["content"] for t in store.session_turns("s", limit=10, latest=True)] == [f"row {i}" for i in range(41, 51)]
    # the default keeps its first-N meaning: engine._transcript_digest reads the session's opening with it
    assert [t["content"] for t in store.session_turns("s", limit=10)] == [f"row {i}" for i in range(1, 11)]
    assert len(store.session_turns("s", latest=True)) == 50


def test_resume_shows_the_whole_saved_conversation_in_order_under_its_marker(store, tmp_path):
    # It was the last ten rows (#91). The owner's rule since 2026-11-14: a model brought into a conversation is
    # given all of it that fits, oldest first, ending with the newest, and told how many of how many it holds.
    rows(store, "old", 50)
    prompt = restored(recovery_engine(store, tmp_path), "old")
    shown = [line for line in prompt.splitlines() if line.startswith(("user: row", "assistant: row"))]
    assert [line.split("row ")[1] for line in shown] == [str(i) for i in range(1, 51)]
    assert "50 of 50 saved messages" in prompt
    assert prompt.startswith("[Saved conversation for reference.")
    assert "Await the owner's next message" in prompt


def test_resume_keeps_bounded_plan_and_newest_file_receipts(store, tmp_path):
    (tmp_path / "PLAN.md").write_text(PLAN, encoding="utf-8")
    store.start_session("old", "Earlier work")
    store.add_turn("old", "user", "Model the shell")
    # Each call is followed by its recorded result, as the Engine logs them (DREAM-569 pairs them).
    for i in range(1, 16):
        store.add_turn("old", "tool_use", json.dumps({"path": f"parts/part{i:02d}.py", "content": "x"}), "write_file")
        store.add_turn("old", "tool_result", f"Wrote 1 chars to parts/part{i:02d}.py", "write_file")
    store.add_turn("old", "tool_use", json.dumps({"path": "parts/part15.py", "old_string": "x", "new_string": "y"}), "str_replace_edit")
    store.add_turn("old", "tool_result", "Edited parts/part15.py: 1 replacement(s).", "str_replace_edit")
    store.add_turn("old", "tool_use", json.dumps({"path": "build/assemble.py", "content": "#" * 5000})[:2000], "write_file")
    store.add_turn("old", "tool_result", "Wrote 5000 chars to build/assemble.py", "write_file")
    store.add_turn("old", "tool_use", json.dumps({"command": "ls"}), "run_bash")
    store.add_turn("old", "tool_result", "ok", "run_bash")
    store.add_turn("old", "assistant", "Assembled.")
    prompt = restored(recovery_engine(store, tmp_path), "old")
    assert "Current workspace PLAN.md" in prompt
    assert "Status: ● done · ◐ in progress · ○ not started" in prompt
    for phase in ("## ● 1. Reference analysis", "## ◐ 2. Body blockout", "## ○ 3. Materials"):
        assert phase in prompt
    assert "Saved file-operation receipts" in prompt
    files = [line for line in prompt.splitlines() if line.startswith("- ") and " — " in line]
    assert files[:3] == ["- build/assemble.py — wrote", "- parts/part15.py — wrote, edited", "- parts/part14.py — wrote"]
    assert len(files) == 12
    assert "part03.py" not in prompt and "part01.py" not in prompt
    assert "Assembled." in prompt


def test_resume_without_a_plan_or_writes_says_nothing_of_them(store, tmp_path):
    rows(store, "old", 4)
    prompt = restored(recovery_engine(store, tmp_path), "old")
    assert "PLAN.md" not in prompt and "file-operation receipts" not in prompt
    assert all(f"row {i}" in prompt for i in range(1,5))


def test_resume_refuses_another_projects_session_without_changing_live_context(store, tmp_path):
    here, there = tmp_path / "here", tmp_path / "there"
    here.mkdir()
    there.mkdir()
    (there / "PLAN.md").write_text("Status: over there\n## ◐ 1. Other project\n", encoding="utf-8")
    store.start_session("far", "Earlier work", project=project_memory.project_key(there))
    store.add_turn("far", "user", "Carry on")
    store.add_turn("far", "tool_use", json.dumps({"path": "parts/wing.py", "content": "x"}), "write_file")
    instance = recovery_engine(store, here)
    original = deepcopy(instance.backend.messages)
    with pytest.raises(ValueError, match="another or unknown workspace"):
        session_recovery.resume(instance, "far")
    assert instance.backend.messages == original
    assert store.session_turns(instance.session_id) == []


def test_the_plan_excerpt_counts_phases_not_file_lines(tmp_path):
    plan = ("Status: ● done · ◐ in progress · ○ not started — updated 2026-09-24 by Dream\n"
            + "".join(f"## ○ {i}. Phase {i}\n- ○ a step\n" for i in range(1, 15)))
    (tmp_path / "PLAN.md").write_text(plan, encoding="utf-8")
    shown = app_mod._plan_excerpt(tmp_path / "PLAN.md")
    assert shown[0].startswith("Status:") and shown[1] == "## ○ 1. Phase 1" and shown[12] == "## ○ 12. Phase 12"
    assert shown[13] == "(+2 more phases)" and len(shown) == 14
    assert app_mod._plan_excerpt(tmp_path / "missing.md") == []


def test_resume_keeps_owner_request_when_tool_rows_fill_the_latest_turns(store, tmp_path):
    store.start_session("busy", "Earlier work")
    store.add_turn("busy", "user", "Model the shell")
    store.add_turn("busy", "user", "[Dream progress guard] act now", "dream:progress_guard")
    for i in range(12):
        store.add_turn("busy", "tool_use", json.dumps({"code": f"step {i}"}), BLENDER_CALL)
        store.add_turn("busy", "tool_result", "ok", BLENDER_CALL)
    prompt = restored(recovery_engine(store, tmp_path), "busy")
    assert "user: Model the shell" in prompt
    assert "progress guard" not in prompt and "tool_use:" not in prompt and "tool_result:" not in prompt


def test_owner_request_is_kept_even_when_older_than_the_former_tool_scan_limit(store, tmp_path):
    store.start_session("deep", "Earlier work")
    store.add_turn("deep", "user", "Model the shell")
    for i in range(app_mod.RESUME_SCAN + 5):
        store.add_turn("deep", "tool_use", json.dumps({"code": f"step {i}"}), BLENDER_CALL)
    prompt = restored(recovery_engine(store, tmp_path), "deep")
    assert "user: Model the shell" in prompt and "tool_use:" not in prompt


# --- #92: the selector on a restore prompt, and in Blender work ---------------------------------------------------


def _guidance_events(engine):
    log = config.LOG_DIR / "runtime" / f"{engine.session_id}.jsonl"
    if not log.is_file():
        return []
    return [e for e in map(json.loads, log.read_text().splitlines()) if e["event"] == "task_guidance"]


async def _drain(events):
    return [e async for e in events]


async def test_the_restore_prompt_selects_no_guidance(engine):
    engine.tool_names = list(BLENDER_TOOLS)
    with turn_origin.generated(turn_origin.RESUME):
        events = await _drain(engine.ask(MODELLING_RESTORE))
    assert engine.backend.prompts == [MODELLING_RESTORE + '\n\n' + engine._runtime_context_note()]
    assert engine.backend.prepared == [()]
    assert not any(e.kind == "system" and "workflow" in str(e.data).lower() for e in events)
    assert _guidance_events(engine) == []
    # the control: the same words as the owner's own message do select (nothing of Blender used or named yet)
    await _drain(engine.ask(MODELLING_RESTORE))
    assert [e["skills"] for e in _guidance_events(engine)] == [["frontend-design"]]


@pytest.mark.parametrize("prompt,expected", OFFERED_ONLY)
async def test_a_session_that_merely_offers_blender_tools_selects_as_pristine(engine, prompt, expected):
    """The gate's finding: Engine.start registers the live-Blender server at every desktop session start, so a rule
    keyed on the tools being OFFERED narrowed frontend-design in every session."""
    engine.tool_names = list(BLENDER_TOOLS)
    await _drain(engine.ask(prompt))
    assert [tuple(e["skills"]) for e in _guidance_events(engine)] == ([expected] if expected else [])


@pytest.mark.parametrize("call", [BLENDER_CALL, "mcp__dream__" + BLENDER_CALL])
async def test_after_a_blender_call_this_session_the_modelling_words_select_no_frontend_design(engine, call):
    """`call`: the raw name the owner's MiMo path emits, and the `mcp__dream__<name>` id of the Anthropic/SDK path
    (config.tool_id) -- the gate's note: both count as Blender use."""
    engine.backend = BlenderThenReplies(call)
    engine.tool_names = list(BLENDER_TOOLS)
    await _drain(engine.ask("Set up the scene."))                  # turn 1 makes the blender call
    assert engine.tools_used == {call}
    await _drain(engine.ask(MODELLING_EXCHANGE))                   # the words that alone select frontend-design
    assert not any("frontend-design" in e["skills"] for e in _guidance_events(engine))
    assert engine.backend.prepared[-1] == ()


def test_the_selector_narrows_frontend_design_only_in_blender_work(curated):
    for prompt, expected in OFFERED_ONLY:                           # nothing used, nothing named: exactly pristine
        assert select_for_task(prompt, curated, used=()).names == expected, prompt
    assert select_for_task(MODELLING_EXCHANGE, curated).names == ("frontend-design",)            # the misfire's words
    assert select_for_task(MODELLING_EXCHANGE, curated, used=(BLENDER_CALL,)).names == ()          # after a blender call
    assert select_for_task(MODELLING_EXCHANGE, curated, used=("mcp__dream__" + BLENDER_CALL,)).names == ()   # SDK tool id
    assert select_for_task(MODELLING_EXCHANGE, curated, used=("read_file", "run_bash")).names == ("frontend-design",)
    names = select_for_task(MODELLING_EXCHANGE + " Do it in Blender.", curated).names             # named in the text
    assert "blender-animation" in names and "frontend-design" not in names
    assert "frontend-design" not in select_for_task("Polish the look and feel of scene.blend", curated).names


def test_a_real_front_end_prompt_still_selects_frontend_design_in_blender_work(curated):
    used = (BLENDER_CALL,)
    assert "frontend-design" in select_for_task(LANDING_PAGE, curated, used=used).names
    assert "frontend-design" in select_for_task("Redesign the hero section of our website", curated, used=used).names
    assert "frontend-design" in select_for_task("$frontend-design " + MODELLING_EXCHANGE, curated, used=used).names  # explicit
    assert "frontend-design" in select_for_task("A landing page in Blender's style: distinctive typography", curated).names


def test_the_rules_edges_in_blender_work(curated):
    """The gate's notes, pinned: a web request that names Blender is narrowed by text (pristine selected frontend-design
    beside blender-animation); after one Blender call every web prompt without a page word loses frontend-design for
    the rest of the session, while a page word or an explicit request still selects it."""
    names = select_for_task("Redesign my Blender portfolio site with distinctive typography.", curated).names
    assert "frontend-design" not in names and "blender-animation" in names
    for prompt, _ in OFFERED_ONLY:
        assert "frontend-design" not in select_for_task(prompt, curated, used=(BLENDER_CALL,)).names, prompt
    assert "frontend-design" in select_for_task(LANDING_PAGE, curated, used=(BLENDER_CALL,)).names
    assert "frontend-design" in select_for_task("$frontend-design " + OFFERED_ONLY[0][0], curated, used=(BLENDER_CALL,)).names


async def test_the_task_guidance_event_says_what_matched(engine):
    await _drain(engine.ask(LANDING_PAGE))
    await _drain(engine.ask("Use the coding skill to fix the sorting bug in the project."))
    matched = [e["matched"] for e in _guidance_events(engine)]
    assert matched[0] == {"frontend-design": "distinctive"}
    assert matched[1]["coding"] == "explicit"


# --- DREAM-569 (second Codex audit): the receipts say what really happened ---

def test_a_refused_write_and_an_unconfirmed_one_are_not_listed_as_done(store, tmp_path):
    from dream.core.transcript import TOOL_ERROR_MARK
    store.start_session("old", "Earlier work")
    store.add_turn("old", "user", "Save the results")
    store.add_turn("old", "tool_use", json.dumps({"path": "ok.txt", "content": "fine"}), "write_file")
    store.add_turn("old", "tool_result", "Wrote 4 chars to ok.txt", "write_file")
    store.add_turn("old", "tool_use", json.dumps({"path": "result.txt", "content": "x"}), "write_file")
    store.add_turn("old", "tool_result", TOOL_ERROR_MARK + "Dream checkpoint authority and saved originals cannot "
                   "be written by file tools.", "write_file")
    store.add_turn("old", "tool_use", json.dumps({"path": "notes.md", "old_string": "a", "new_string": "b"}), "str_replace_edit")
    store.add_turn("old", "tool_result", TOOL_ERROR_MARK + "old_string matches 0 time(s)", "str_replace_edit")
    store.add_turn("old", "tool_use", json.dumps({"path": "cut.txt", "content": "y"}), "write_file")   # the session died here
    store.add_turn("old", "assistant", "Saved.")
    prompt = restored(recovery_engine(store, tmp_path), "old")
    files = [line for line in prompt.splitlines() if line.startswith("- ") and " — " in line]
    assert files == ["- cut.txt — wrote (outcome not recorded)", "- notes.md — edit failed",
                     "- result.txt — write failed", "- ok.txt — wrote"]
    assert 'a call the tool refused says "failed"' in prompt


def test_results_of_calls_made_together_pair_with_their_calls_in_order(store, tmp_path):
    from dream.core.transcript import TOOL_ERROR_MARK
    store.start_session("old", "Earlier work")
    store.add_turn("old", "user", "Write both")
    store.add_turn("old", "tool_use", json.dumps({"path": "first.txt", "content": "1"}), "write_file")
    store.add_turn("old", "tool_use", json.dumps({"path": "second.txt", "content": "2"}), "write_file")
    store.add_turn("old", "tool_result", "Wrote 1 chars to first.txt", "write_file")
    store.add_turn("old", "tool_result", TOOL_ERROR_MARK + "ENOSPC", "write_file")
    store.add_turn("old", "assistant", "Done.")
    prompt = restored(recovery_engine(store, tmp_path), "old")
    files = [line for line in prompt.splitlines() if line.startswith("- ") and " — " in line]
    assert files == ["- second.txt — write failed", "- first.txt — wrote"]


def test_the_transcript_marks_a_failed_tool_result():
    from dream.core.transcript import TOOL_ERROR_MARK, result_excerpt
    assert result_excerpt("Wrote 3 chars", False) == "Wrote 3 chars"
    assert result_excerpt("No file at x", True) == TOOL_ERROR_MARK + "No file at x"
    assert result_excerpt("x" * 10_000, True).startswith(TOOL_ERROR_MARK)          # the mark survives the bound


def test_one_result_for_two_writes_made_together_belongs_to_the_first(store, tmp_path):
    """DREAM-582: the session stopped after the first result. The second write's outcome is not known."""
    store.start_session("old", "Earlier work")
    store.add_turn("old", "user", "Write both")
    store.add_turn("old", "tool_use", json.dumps({"path": "first.txt", "content": "1"}), "write_file")
    store.add_turn("old", "tool_use", json.dumps({"path": "second.txt", "content": "2"}), "write_file")
    store.add_turn("old", "tool_result", "Wrote 1 chars to first.txt", "write_file")
    prompt = restored(recovery_engine(store, tmp_path), "old")
    files = [line for line in prompt.splitlines() if line.startswith("- ") and " — " in line]
    assert files == ["- second.txt — wrote (outcome not recorded)", "- first.txt — wrote"]


def test_a_write_interrupted_in_one_turn_is_not_credited_with_a_later_turns_result(store, tmp_path):
    """DREAM-585: the abandoned write stays unconfirmed; the later one is the one that was written."""
    store.start_session("old", "Earlier work")
    store.add_turn("old", "user", "Write the draft")
    store.add_turn("old", "tool_use", json.dumps({"path": "abandoned.txt", "content": "1"}), "write_file")   # cut off here
    store.add_turn("old", "user", "Try again, to another file")
    store.add_turn("old", "tool_use", json.dumps({"path": "finished.txt", "content": "2"}), "write_file")
    store.add_turn("old", "tool_result", "Wrote 1 chars to finished.txt", "write_file")
    store.add_turn("old", "assistant", "Done.")
    prompt = restored(recovery_engine(store, tmp_path), "old")
    files = [line for line in prompt.splitlines() if line.startswith("- ") and " — " in line]
    assert files == ["- finished.txt — wrote", "- abandoned.txt — wrote (outcome not recorded)"]


def test_many_later_messages_do_not_push_the_file_receipts_out(store, tmp_path, monkeypatch):
    """DREAM-588: the owner's messages were read with the file rows and counted against their limit."""
    from dream.core import handoff
    monkeypatch.setattr(handoff, "_LEDGER_ROWS", 6)
    store.start_session("old", "Earlier work")
    store.add_turn("old", "user", "Write the draft")
    store.add_turn("old", "tool_use", json.dumps({"path": "draft.txt", "content": "1"}), "write_file")
    store.add_turn("old", "tool_result", "Wrote 1 chars to draft.txt", "write_file")
    for i in range(20):
        store.add_turn("old", "user", f"follow-up question {i}")
        store.add_turn("old", "assistant", f"answer {i}")
    prompt = restored(recovery_engine(store, tmp_path), "old")
    files = [line for line in prompt.splitlines() if line.startswith("- ") and " — " in line]
    assert files == ["- draft.txt — wrote"]


def test_a_row_limit_that_falls_inside_a_turn_does_not_credit_an_unanswered_call(store, tmp_path, monkeypatch):
    """DREAM-590: the limit kept the second call and the FIRST call's result; the unanswered second write was
    listed as done. The oldest turn is read to its start."""
    from dream.core import handoff
    monkeypatch.setattr(handoff, "_LEDGER_ROWS", 2)
    store.start_session("old", "Earlier work")
    store.add_turn("old", "user", "Write both files")
    store.add_turn("old", "tool_use", json.dumps({"path": "a.txt", "content": "1"}), "write_file")
    store.add_turn("old", "tool_use", json.dumps({"path": "b.txt", "content": "2"}), "write_file")
    store.add_turn("old", "tool_result", "Wrote 1 chars to a.txt", "write_file")
    prompt = restored(recovery_engine(store, tmp_path), "old")
    files = [line for line in prompt.splitlines() if line.startswith("- ") and " — " in line]
    assert files == ["- b.txt — wrote (outcome not recorded)", "- a.txt — wrote"]


def test_an_over_long_turn_is_left_out_rather_than_paired_by_guess(store, tmp_path, monkeypatch):
    """DREAM-590/591: a turn too long to read to its start. As the LAST turn its kept rows credited a result to
    the wrong call; with a later message only that later turn is listed."""
    from dream.core import handoff
    monkeypatch.setattr(handoff, "_LEDGER_ROWS", 2)
    store.start_session("old", "Earlier work")
    store.add_turn("old", "user", "Write four files")
    for name in "abcd":
        store.add_turn("old", "tool_use", json.dumps({"path": f"{name}.txt", "content": "1"}), "write_file")
    store.add_turn("old", "tool_result", "Wrote 1 chars to a.txt", "write_file")

    def files():
        prompt = restored(recovery_engine(store, tmp_path), "old")
        return [line for line in prompt.splitlines() if line.startswith("- ") and " — " in line]

    assert files() == []                                        # d.txt was listed as written
    store.add_turn("old", "user", "And one more")
    store.add_turn("old", "tool_use", json.dumps({"path": "e.txt", "content": "1"}), "write_file")
    assert files() == ["- e.txt — wrote (outcome not recorded)"]

