"""DREAM-598: two conversations working in the same folder each have their own plan.

Both used to write the workspace's one PLAN.md: the second replaced the first's phases, and the first's next
compaction handed it the second's lessons as its own. Now PLAN.md belongs to one live conversation at a time
(core/plan_store.py): the holder keeps an operating-system lock for as long as it lives, another conversation in
the folder keeps its plan in .dream/plans/<session id>/PLAN.md, and once the holder has ended the next new
conversation takes PLAN.md over. A conversation alone in a folder sees no difference.

The conversations here are tool contexts in one process (each holds its own descriptor, which is what conflicts),
and, for the crash, a real second process that is killed."""
import asyncio
import shutil
import stat
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest

import dream
from dream import config
from dream.core import handoff, plan_store, settings
from dream.gui import lucid_routes
from dream.gui.bus import EventBus
from dream.gui.server import StudioServer
from dream.tools import project
from dream.tools.context import ToolContext, bind_context
from dream.tools.project import PHASE_DONE, _LAST_PLAN, update_plan
from test_schema_deferral import _backend

A_LESSON = "Rocket: this Blender has no denoiser, render without it."
B_LESSON = "Website: the dev server only answers on port 5174."
OLD_POINTER = "- PLAN.md in the workspace holds the phased plan: read it before the next step."


@pytest.fixture
def ws(tmp_path):
    folder = tmp_path / "repo"
    folder.mkdir()
    _LAST_PLAN.clear()
    before = set(plan_store._CLAIMS)
    yield folder
    for _where, session in set(plan_store._CLAIMS) - before:     # the test's conversations end with it
        plan_store.release(session)
    if folder.is_dir():      # a holder killed in another process left its lock file behind: take it and let it go
        plan_store.plan_path(folder, "tidying-up", create=True)
        plan_store.release("tidying-up")


def _context(ws, session, **extra):
    return ToolContext(store=None, working=None, browser=None,  # type: ignore[arg-type]
                       session_id=session, workspace=ws, **extra)


def _own(ws, session):
    return ws / ".dream" / "plans" / session / "PLAN.md"


async def _aupdate(ws, session, title, lessons=None, status="in_progress", summary="", emitted=None):
    args = {"title": title, "phases": [{"name": f"{title} build", "status": status, "summary": summary,
                                        "steps": [{"name": "first step", "status": "pending"}]}]}
    if lessons is not None:
        args["lessons"] = lessons
    with bind_context(_context(ws, session, emit=None if emitted is None else emitted.append)):
        return await update_plan.handler(args)


def _update(*args, **kwargs):
    return asyncio.run(_aupdate(*args, **kwargs))


def _said(out):
    assert not out.get("is_error"), out
    return out["content"][0]["text"]


def _pointers(parts):
    return handoff.compose(parts, handoff.FileLedger(), []).split("## To recover detail\n", 1)[1]


# --- one conversation in a folder: exactly as before ---------------------------------------------------------------

def test_a_conversation_alone_writes_and_reads_plan_md_exactly_as_before(ws):
    emitted = []
    assert _said(_update(ws, "A", "Rocket", lessons=[A_LESSON], emitted=emitted)) == (
        "PLAN.md updated: 1 phase(s), 0/1 steps done. 1 lesson(s) kept.")
    assert emitted[-1].kind == "plan" and emitted[-1].data["path"] == str(ws / "PLAN.md")
    assert project.plan_lessons(ws / "PLAN.md") == [A_LESSON]
    done = _said(_update(ws, "A", "Rocket", status="done", summary="built"))       # lessons omitted: kept
    assert done.startswith(f"{PHASE_DONE} Rocket build.") and done.endswith(
        "PLAN.md, phase summaries and notes remain available.\n"
        "PLAN.md updated: 1 phase(s), 0/1 steps done. 1 lesson(s) kept.")
    assert _said(_update(ws, "A", "Rocket", status="done", summary="built", lessons=[])).endswith(
        "Lessons cleared (PLAN.md has none now).")
    _update(ws, "A", "Rocket", status="done", summary="built", lessons=[A_LESSON])
    md = (ws / "PLAN.md").read_text()
    assert "# Plan: Rocket" in md and f"## Lessons\n- {A_LESSON}\n" in md
    # it has no file of its own, and its lock is not kept in the workspace (DREAM-611): nothing else is made here
    assert [p.name for p in ws.iterdir()] == ["PLAN.md"]
    parts = handoff.gather(_context(ws, "A"))
    assert parts.plan and parts.plan_name == "PLAN.md" and parts.lessons == [A_LESSON]
    assert OLD_POINTER in _pointers(parts).splitlines()
    assert handoff.lessons_note(ws, _context(ws, "A")) == handoff.LESSONS_NOTE_OPEN + ":]\n- " + A_LESSON


def test_reading_in_a_folder_without_a_plan_takes_nothing_and_makes_nothing(ws):
    assert handoff.lessons_note(ws, _context(ws, "A")) is None
    assert not handoff.gather(_context(ws, "A")).plan
    assert list(ws.iterdir()) == []
    # so the conversation that plans first gets PLAN.md, and the one that only looked gets its own from then on
    assert _said(_update(ws, "B", "Website")).startswith("PLAN.md updated: ")
    assert plan_store.plan_path(ws, "A", create=True) == _own(ws, "A")


def test_a_file_where_dreams_folder_would_be_does_not_matter_to_a_conversation_alone(ws):
    # DREAM-611: the lock is no longer kept under .dream, so this is not a folder without a lock any more
    # (tests/test_plan_ownership_611.py has that case, and what a second conversation gets here).
    (ws / ".dream").write_text("a file where Dream's folder would be")
    assert _said(_update(ws, "A", "Rocket", lessons=[A_LESSON])).startswith("PLAN.md updated: ")
    assert A_LESSON in handoff.lessons_note(ws, _context(ws, "A"))


# --- two live conversations in one folder ---------------------------------------------------------------------------

def test_a_second_conversation_never_writes_the_first_ones_plan(ws):
    _update(ws, "A", "Rocket", lessons=[A_LESSON])
    before = (ws / "PLAN.md").read_bytes()
    emitted = []
    said = _said(_update(ws, "B", "Website", lessons=[B_LESSON], emitted=emitted))
    assert (ws / "PLAN.md").read_bytes() == before                       # byte-identical
    own = _own(ws, "B")
    assert "# Plan: Website" in own.read_text() and project.plan_lessons(own) == [B_LESSON]
    # the model is told where its plan really is, and the panel's event names that file
    assert said.startswith(".dream/plans/B/PLAN.md updated: 1 phase(s)")
    assert "this conversation's plan is kept in .dream/plans/B/PLAN.md: read that file, not PLAN.md." in said
    assert emitted[-1].data["path"] == str(own)
    # Dream's folder under the workspace, owner-only
    assert stat.S_IMODE(own.stat().st_mode) == 0o600
    assert stat.S_IMODE(own.parent.stat().st_mode) == stat.S_IMODE(own.parent.parent.stat().st_mode) == 0o700
    assert (own.parent.parent / ".gitignore").read_text() == "*\n"      # and the folder keeps itself out of git
    # the first one goes on writing PLAN.md and never touches the second's file
    kept = own.read_bytes()
    assert _said(_update(ws, "A", "Rocket, second stage")).startswith("PLAN.md updated: ")
    assert own.read_bytes() == kept and "# Plan: Rocket, second stage" in (ws / "PLAN.md").read_text()
    assert project.plan_lessons(ws / "PLAN.md") == [A_LESSON]


def test_each_conversations_compaction_and_handoff_read_only_its_own_plan(ws):
    _update(ws, "A", "Rocket", lessons=[A_LESSON])
    _update(ws, "B", "Website", lessons=[B_LESSON])
    assert handoff.lessons_note(ws, _context(ws, "A")) == handoff.LESSONS_NOTE_OPEN + ":]\n- " + A_LESSON
    assert handoff.lessons_note(ws, _context(ws, "B")) == handoff.LESSONS_NOTE_OPEN + ":]\n- " + B_LESSON
    a, b = handoff.gather(_context(ws, "A")), handoff.gather(_context(ws, "B"))
    assert (a.plan, a.plan_name, a.lessons) == (True, "PLAN.md", [A_LESSON])
    assert (b.plan, b.plan_name, b.lessons) == (True, ".dream/plans/B/PLAN.md", [B_LESSON])
    text_a, text_b = (handoff.compose(p, handoff.FileLedger(), []) for p in (a, b))
    assert OLD_POINTER in text_a.splitlines() and B_LESSON not in text_a
    assert ("- .dream/plans/B/PLAN.md in the workspace holds the phased plan: read it before the next step. "
            "(PLAN.md there is another conversation's plan, not yours.)") in text_b.splitlines()
    assert OLD_POINTER not in text_b and A_LESSON not in text_b and f"- {B_LESSON}" in text_b


def test_the_backends_compaction_hands_each_conversation_its_own_lessons(ws):
    _update(ws, "A", "Rocket", lessons=[A_LESSON])
    _update(ws, "B", "Website", lessons=[B_LESSON])
    for session, mine, other in (("A", A_LESSON, B_LESSON), ("B", B_LESSON, A_LESSON)):
        backend = _backend([], n_ctx=8192)
        for k in range(20):
            backend.messages.append({"role": "user", "content": f"step {k} " + "w" * 1500 + f"\n\n[id:m{k + 1:04d}]"})
            backend.messages.append({"role": "assistant", "content": "did it " + "v" * 1500})
        with bind_context(_context(ws, session)):
            events = backend._maybe_compact()
        assert any("compacted context" in str(e.data) for e in events)
        note = backend.messages[-1]
        assert note.get("name") == "dream_recovery_instruction", session
        assert mine in note["content"] and other not in note["content"]


def test_a_conversation_that_only_reads_gets_nothing_of_the_holders_and_keeps_its_own_file_for_life(ws):
    _update(ws, "A", "Rocket", lessons=[A_LESSON])
    assert handoff.lessons_note(ws, _context(ws, "B")) is None           # B has no plan: none of A's lessons
    b = handoff.gather(_context(ws, "B"))
    assert not b.plan and b.lessons == [] and "PLAN.md" not in _pointers(b)
    plan_store.release("A")                                              # A ends; B, its contemporary, lives on
    assert handoff.lessons_note(ws, _context(ws, "B")) is None
    before = (ws / "PLAN.md").read_bytes()
    said = _said(_update(ws, "B", "Website"))        # lessons omitted: writing PLAN.md would have kept A's as B's
    assert said.startswith(".dream/plans/B/PLAN.md updated: ") and (ws / "PLAN.md").read_bytes() == before
    assert project.plan_lessons(_own(ws, "B")) == []
    # after a restart under the same id it still finds its own plan, although PLAN.md is free
    plan_store.release("B")
    assert plan_store.plan_path(ws, "B") == _own(ws, "B")


# --- the holder ends: continuity ------------------------------------------------------------------------------------

def test_after_the_holder_ends_the_next_conversation_takes_plan_md_over_with_its_lessons(ws):
    _update(ws, "A", "Rocket", lessons=[A_LESSON])
    plan_store.release("A")                          # what the engine does when the conversation ends
    assert A_LESSON in handoff.lessons_note(ws, _context(ws, "C"))
    c = handoff.gather(_context(ws, "C"))
    assert (c.plan, c.plan_name, c.lessons) == (True, "PLAN.md", [A_LESSON])
    assert _said(_update(ws, "C", "Rocket, day two")) == (       # lessons omitted: yesterday's are kept
        "PLAN.md updated: 1 phase(s), 0/1 steps done. 1 lesson(s) kept.")
    assert "# Plan: Rocket, day two" in (ws / "PLAN.md").read_text()
    assert project.plan_lessons(ws / "PLAN.md") == [A_LESSON] and not _own(ws, "C").parent.exists()
    # and it holds PLAN.md now: the next one that comes while it lives gets its own
    assert _said(_update(ws, "D", "Website")).startswith(".dream/plans/D/PLAN.md updated: ")


async def test_stopping_the_engine_lets_go_of_the_plan(ws, monkeypatch):
    from test_engine_cleanup_failures import fixture_engine
    engine, _calls, _warnings = fixture_engine(monkeypatch)
    assert plan_store.plan_path(ws, engine.session_id, create=True) == ws / "PLAN.md"
    assert plan_store.plan_path(ws, "meanwhile", create=True) == _own(ws, "meanwhile")
    await engine._cleanup()
    assert plan_store.plan_path(ws, "next", create=True) == ws / "PLAN.md"


@contextmanager
def _holder_in_another_process(ws):
    """A real second process that takes PLAN.md and stays alive until it is killed (no clean-up code runs then)."""
    code = ("import sys\n"
            "from dream.core import plan_store\n"
            "print(plan_store.plan_path(sys.argv[1], 'another-process', create=True), flush=True)\n"
            "sys.stdin.read()\n")
    holder = subprocess.Popen([sys.executable, "-c", code, str(ws)], cwd=Path(dream.__file__).resolve().parents[1],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == str(ws / "PLAN.md")
        yield holder
    finally:
        holder.kill()
        holder.wait(timeout=30)
        holder.stdout.close()
        holder.stdin.close()


def test_a_crashed_holder_blocks_nobody(ws):
    (ws / "PLAN.md").write_text(f"# Plan: Rocket\n\n## Lessons\n- {A_LESSON}\n\n## ◐ 1. Build\n", encoding="utf-8")
    with _holder_in_another_process(ws):
        before = (ws / "PLAN.md").read_bytes()
        assert _said(_update(ws, "B", "Website")).startswith(".dream/plans/B/PLAN.md updated: ")
        assert (ws / "PLAN.md").read_bytes() == before
    # killed: the operating system dropped its lock, and nothing it wrote says otherwise
    assert A_LESSON in handoff.lessons_note(ws, _context(ws, "C"))
    assert _said(_update(ws, "C", "Rocket, recovered")).startswith("PLAN.md updated: ")
    assert project.plan_lessons(ws / "PLAN.md") == [A_LESSON]


def test_deleting_dreams_folder_never_leaves_two_conversations_writing_plan_md(ws):
    # DREAM-611: the lock is not in that folder any more, so the holder keeps PLAN.md through it. (It used to
    # lose the lock with the folder, and gave way to whoever took the new one.)
    _update(ws, "A", "Rocket", lessons=[A_LESSON])
    _update(ws, "B", "Website", lessons=[B_LESSON])
    shutil.rmtree(ws / ".dream")                     # B's own plan goes with it; A's hold on PLAN.md does not
    assert plan_store.plan_path(ws, "A", create=True) == ws / "PLAN.md"
    assert plan_store.plan_path(ws, "B", create=True) == _own(ws, "B")       # B keeps to its own file
    assert plan_store.plan_path(ws, "C", create=True) == _own(ws, "C")       # and a newcomer never gets PLAN.md


# --- readers that keep no plan of their own -------------------------------------------------------------------------

def test_a_helper_agent_never_takes_plan_md_from_the_conversation_it_works_for(ws):
    (ws / "PLAN.md").write_text(f"# Plan: Rocket\n\n## Lessons\n- {A_LESSON}\n\n## ◐ 1. Build\n", encoding="utf-8")
    helper = _context(ws, "helper-1", bot=object())          # a helper's or a bot's context: it has no update_plan
    assert A_LESSON in handoff.lessons_note(ws, helper)       # yesterday's lessons, as before
    assert handoff.gather(helper).lessons == [A_LESSON]
    assert not (ws / ".dream").exists()                       # and nothing taken
    assert _said(_update(ws, "lead", "Rocket, day two")) == (
        "PLAN.md updated: 1 phase(s), 0/1 steps done. 1 lesson(s) kept.")


def test_a_reader_with_no_plan_of_its_own_reads_its_conversations_plan_never_another_processs(ws):
    (ws / "PLAN.md").write_text(f"# Plan: Rocket\n\n## Lessons\n- {A_LESSON}\n\n## ◐ 1. Build\n", encoding="utf-8")
    helper = _context(ws, "helper-1", bot=object())
    with _holder_in_another_process(ws):
        # held by a live conversation elsewhere: its lessons are not handed to this process's helpers or tools
        assert handoff.lessons_note(ws, helper) is None and handoff.lessons_note(ws) is None
        assert not handoff.gather(helper).plan
        _update(ws, "B", "Website", lessons=[B_LESSON])
        # the conversation of this process has its own plan now: that is what its helper reads
        assert handoff.lessons_note(ws, helper) == handoff.LESSONS_NOTE_OPEN + ":]\n- " + B_LESSON
        assert handoff.gather(helper).plan_name == ".dream/plans/B/PLAN.md"


# --- the window's plan card -----------------------------------------------------------------------------------------

@pytest.fixture
def board(ws, tmp_path, monkeypatch):
    root = tmp_path / "board-memory"
    root.mkdir()
    for name, attr in (("INSTRUCTIONS.md", "INSTRUCTIONS_FILE"), ("IDENTITY.md", "IDENTITY_FILE"),
                       ("THREADS.md", "THREADS_FILE"), ("MEMORY.md", "MEMORY_INDEX_FILE")):
        monkeypatch.setattr(config, attr, root / name)
    monkeypatch.setattr(config, "MEMORY_DIR", root)
    settings.set_workspace(ws)
    yield ws
    settings.set_workspace(None)


def _card(session=None):
    return next(f for f in lucid_routes.overview(session)["project"] if f["key"] == "plan")


def test_the_plan_card_shows_the_plan_of_the_conversation_being_looked_at(board):
    ws = board
    _update(ws, "A", "Rocket", lessons=[A_LESSON])
    _update(ws, "B", "Website", lessons=[B_LESSON])
    a, b = lucid_routes.read("project", "plan", "A"), lucid_routes.read("project", "plan", "B")
    assert a["path"] == str(ws / "PLAN.md") and "# Plan: Rocket" in a["text"] and B_LESSON not in a["text"]
    assert a["about"] == lucid_routes._PROJECT["plan"][2]
    assert b["path"] == str(_own(ws, "B")) and "# Plan: Website" in b["text"] and A_LESSON not in b["text"]
    assert "another open conversation in this folder is using PLAN.md" in b["about"]
    assert _card("A")["path"] == str(ws / "PLAN.md")
    assert (_card("B")["path"], _card("B")["exists"], _card("B")["editable"]) == (str(_own(ws, "B")), True, True)
    # a window that shows no conversation: the folder's PLAN.md, as before
    assert lucid_routes.read("project", "plan")["path"] == _card()["path"] == str(ws / "PLAN.md")
    # a save from B's window changes B's plan only
    before = (ws / "PLAN.md").read_bytes()
    saved = lucid_routes.save("project", "plan", {"text": "# Plan: Website, by hand\n", "stamp": b["stamp"]}, "B")
    assert saved["saved"] and saved["path"] == str(_own(ws, "B"))
    assert _own(ws, "B").read_text() == "# Plan: Website, by hand\n" and (ws / "PLAN.md").read_bytes() == before


def test_the_plan_card_of_a_conversation_without_a_plan_never_opens_the_holders(board):
    ws = board
    _update(ws, "A", "Rocket", lessons=[A_LESSON])
    before = (ws / "PLAN.md").read_bytes()
    shown = lucid_routes.read("project", "plan", "C")
    assert (shown["path"], shown["exists"], shown["text"], shown["problem"]) == (str(_own(ws, "C")), False, "", None)
    lucid_routes.save("project", "plan", {"text": "mine\n", "stamp": shown["stamp"]}, "C")
    assert _own(ws, "C").read_text() == "mine\n" and (ws / "PLAN.md").read_bytes() == before
    assert stat.S_IMODE(_own(ws, "C").stat().st_mode) == 0o600


async def test_the_memories_route_asks_for_the_conversation_its_window_shows(board):
    ws = board
    await _aupdate(ws, "A", "Rocket", lessons=[A_LESSON])
    await _aupdate(ws, "B", "Website", lessons=[B_LESSON])
    seen = {}
    for session in ("A", "B"):
        server = StudioServer(EventBus(), on_prompt=lambda p: None,
                              session={"workspace": str(ws), "model": "fixture", "session_id": session})
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://127.0.0.1",
                                     headers={"X-Dream-Token": server.token}) as client:
            reply = await client.get("/api/lucid/project/plan")
            assert reply.status_code == 200, reply.text
            seen[session] = reply.json()
            listed = next(f for f in (await client.get("/api/lucid")).json()["project"] if f["key"] == "plan")
            assert listed["path"] == seen[session]["path"]
    assert seen["A"]["path"] == str(ws / "PLAN.md") and A_LESSON in seen["A"]["text"]
    assert seen["B"]["path"] == str(_own(ws, "B")) and B_LESSON in seen["B"]["text"] and A_LESSON not in seen["B"]["text"]
