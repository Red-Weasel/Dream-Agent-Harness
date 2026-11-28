"""DREAM-611: three gaps an independent review found in the plan ownership of DREAM-598.

1. PLAN.md could get two holders. The lock sat in the workspace's own .dream folder: removing that folder gave the
   next conversation a new lock file while the first still had PLAN.md, and where the lock could not be made at all
   (.dream is a file or a link, a read-only folder) every conversation used PLAN.md unlocked. The lock is now in the
   user's private lock folder (tools/safe_write._lock_folder), named for the workspace folder itself; a conversation
   that can get no lock uses its own file.
2. The Memories card took a private plan's own folder as its trust root, so a link put where that folder was sent
   the read and the save outside the workspace. The workspace is the root: every folder below it is opened through
   it without following a link.
3. /resume quoted the plan of the session being resumed INTO, and took PLAN.md for it. It quotes the plan the saved
   session left, looked up without taking anything.

Real temporary folders; the second process is real."""
import os
import shutil

import httpx
import pytest

from dream.core import handoff, plan_store, session_recovery
from dream.gui import lucid_routes
from dream.gui.bus import EventBus
from dream.gui.server import StudioServer
from dream.tools import project, safe_write
from test_plan_per_conversation_598 import (A_LESSON, B_LESSON, _context, _holder_in_another_process,  # noqa: F401
                                            _own, _said, _update, board, ws)
from test_session_recovery import engine, saved  # noqa: F401

YESTERDAY = f"# Plan: Rocket\n\n## Lessons\n- {A_LESSON}\n\n## ◐ 1. Build\n"


# --- 1. one holder of PLAN.md, whatever happens to the workspace's contents ----------------------------------------

def test_removing_dreams_folder_between_resolving_and_writing_gives_plan_md_no_second_holder(ws):
    assert plan_store.plan_path(ws, "A", create=True) == ws / "PLAN.md"      # A has its file; it has not written yet
    shutil.rmtree(ws / ".dream", ignore_errors=True)
    assert _said(_update(ws, "B", "Website", lessons=[B_LESSON])).startswith(".dream/plans/B/PLAN.md updated: ")
    assert not (ws / "PLAN.md").exists()
    assert _said(_update(ws, "A", "Rocket", lessons=[A_LESSON])).startswith("PLAN.md updated: ")    # the late write
    assert project.plan_lessons(ws / "PLAN.md") == [A_LESSON] and project.plan_lessons(_own(ws, "B")) == [B_LESSON]
    shutil.rmtree(ws / ".dream")                     # and again, with both of them having written
    assert plan_store.plan_path(ws, "A", create=True) == ws / "PLAN.md"
    assert plan_store.plan_path(ws, "C", create=True) == _own(ws, "C")


@pytest.mark.parametrize("blocked", ["a file", "a link"])
def test_where_dreams_folder_cannot_be_made_only_the_holder_writes_plan_md(ws, tmp_path, blocked):
    if blocked == "a file":
        (ws / ".dream").write_text("a file where Dream's folder would be")
    else:
        (tmp_path / "elsewhere").mkdir()
        (ws / ".dream").symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    assert _said(_update(ws, "A", "Rocket", lessons=[A_LESSON])).startswith("PLAN.md updated: ")   # alone: as ever
    before = (ws / "PLAN.md").read_bytes()
    refused = _update(ws, "B", "Website", lessons=[B_LESSON])       # its own file cannot be made here
    assert refused.get("is_error") and (ws / "PLAN.md").read_bytes() == before
    assert handoff.lessons_note(ws, _context(ws, "B")) is None       # and it is told none of A's lessons
    assert A_LESSON in handoff.lessons_note(ws, _context(ws, "A"))
    if blocked == "a link":
        assert list((tmp_path / "elsewhere").iterdir()) == []


def test_in_a_folder_that_cannot_be_written_only_the_holder_reads_plan_md(ws):
    if os.geteuid() == 0:
        pytest.skip("root writes to a read-only folder")
    (ws / "PLAN.md").write_text(YESTERDAY, encoding="utf-8")
    ws.chmod(0o555)
    try:
        assert A_LESSON in handoff.lessons_note(ws, _context(ws, "A"))
        assert handoff.lessons_note(ws, _context(ws, "B")) is None
        assert _update(ws, "B", "Website", lessons=[B_LESSON]).get("is_error")
        assert (ws / "PLAN.md").read_text(encoding="utf-8") == YESTERDAY
    finally:
        ws.chmod(0o755)


def test_the_lock_is_kept_outside_the_workspace_and_named_for_the_folder_itself(ws, tmp_path, monkeypatch):
    locks = tmp_path / "locks"
    locks.mkdir(mode=0o700)
    monkeypatch.setattr(safe_write, "_lock_folder", lambda: str(locks))
    assert _said(_update(ws, "A", "Rocket", lessons=[A_LESSON])).startswith("PLAN.md updated: ")
    assert [p.name for p in ws.iterdir()] == ["PLAN.md"]             # a conversation alone adds nothing else
    info = ws.stat()
    assert [p.name for p in locks.iterdir()] == [f"plan-{info.st_dev:x}-{info.st_ino:x}.lock"]
    # a renamed folder is the same workspace ...
    moved = ws.rename(tmp_path / "renamed")
    assert plan_store.plan_path(moved, "B", create=True) == _own(moved, "B")
    assert plan_store.plan_path(moved, "A", create=True) == moved / "PLAN.md"
    # ... and another folder under the old name is not
    ws.mkdir()
    assert plan_store.plan_path(ws, "C", create=True) == ws / "PLAN.md"
    assert len(list(locks.iterdir())) == 2
    # a conversation that ends takes its lock file with it; the next one here starts a new one
    for session in ("A", "B", "C"):
        plan_store.release(session)
    assert list(locks.iterdir()) == []
    assert plan_store.plan_path(moved, "D", create=True) == moved / "PLAN.md"
    plan_store.release("D")


def test_without_any_lock_a_conversation_keeps_to_its_own_file(ws, monkeypatch):
    (ws / "PLAN.md").write_text(YESTERDAY, encoding="utf-8")
    with monkeypatch.context() as patch:
        patch.setattr(safe_write, "_lock_folder", lambda: None)      # nowhere to keep a lock
        # nothing shows that it is alone here, so it is not assumed: no lessons from PLAN.md, nothing made by looking
        assert handoff.lessons_note(ws, _context(ws, "A")) is None and handoff.lessons_note(ws) is None
        assert not handoff.gather(_context(ws, "A")).plan and [p.name for p in ws.iterdir()] == ["PLAN.md"]
        assert _said(_update(ws, "A", "Rocket, day two", lessons=[B_LESSON])).startswith(
            ".dream/plans/A/PLAN.md updated: ")
        assert _said(_update(ws, "B", "Website")).startswith(".dream/plans/B/PLAN.md updated: ")
        assert (ws / "PLAN.md").read_text(encoding="utf-8") == YESTERDAY
        assert handoff.lessons_note(ws, _context(ws, "A")) == handoff.LESSONS_NOTE_OPEN + ":]\n- " + B_LESSON
    # locks work again: it stays with the plan it has, and PLAN.md is there for a new conversation
    assert plan_store.plan_path(ws, "A", create=True) == _own(ws, "A")
    assert plan_store.plan_path(ws, "C") == ws / "PLAN.md"


def test_a_lock_held_in_another_process_survives_the_removal_of_dreams_folder(ws):
    (ws / "PLAN.md").write_text(YESTERDAY, encoding="utf-8")
    with _holder_in_another_process(ws):
        shutil.rmtree(ws / ".dream", ignore_errors=True)
        assert plan_store.plan_path(ws, "B", create=True) == _own(ws, "B")
        assert handoff.lessons_note(ws) is None
    assert plan_store.plan_path(ws, "C", create=True) == ws / "PLAN.md"      # killed: its lock went with it


# --- 2. the Memories card: the workspace is the trust root -----------------------------------------------------------

def _redirect(ws, tmp_path, where, to):
    """Put a link where one of the folders above B's own plan was, so that the old path now leads to another
    PLAN.md: one outside the workspace, or the workspace's own (A's plan). Returns the file it leads to."""
    below = {".dream": ("plans", "B"), "plans": ("B",), "B": ()}[where]
    if to == "the workspace":
        end = ws
    else:
        end = tmp_path / "outside"
        end.joinpath(*below).mkdir(parents=True)
        (end.joinpath(*below) / "PLAN.md").write_text("# outside the workspace\n- private plan secret\n")
    replaced = {".dream": ws / ".dream", "plans": ws / ".dream" / "plans", "B": _own(ws, "B").parent}[where]
    shutil.rmtree(replaced)
    replaced.symlink_to(end, target_is_directory=True)
    return end.joinpath(*below) / "PLAN.md"


@pytest.mark.parametrize("where,to", [("B", "outside"), ("plans", "outside"), (".dream", "outside"),
                                      ("B", "the workspace")])
def test_a_link_where_a_private_plans_folder_was_is_never_followed_by_the_plan_card(board, tmp_path, where, to):
    ws = board
    _update(ws, "A", "Rocket", lessons=[A_LESSON])
    _update(ws, "B", "Website", lessons=[B_LESSON])
    opened = lucid_routes.read("project", "plan", "B")
    assert opened["path"] == str(_own(ws, "B")) and B_LESSON in opened["text"]
    reached = _redirect(ws, tmp_path, where, to)
    assert _own(ws, "B").resolve() == reached.resolve() and reached.is_file()      # the old path leads there now
    before = reached.read_bytes()
    with pytest.raises((ValueError, OSError)):
        lucid_routes.read("project", "plan", "B")
    card = next(f for f in lucid_routes.overview("B")["project"] if f["key"] == "plan")
    assert card["problem"] and not card["editable"] and not card["exists"]
    for stamp in (opened["stamp"], None):
        with pytest.raises((ValueError, OSError)):
            lucid_routes.save("project", "plan", {"text": "redirected\n", "stamp": stamp}, "B")
    assert reached.read_bytes() == before                                   # nothing written at the link's end
    if to == "outside":
        assert [p.name for p in reached.parent.iterdir()] == ["PLAN.md"]
    assert A_LESSON in (ws / "PLAN.md").read_text()                         # and A's plan is as it was


async def test_the_memories_route_refuses_a_redirected_private_plan(board, tmp_path):
    ws = board
    first = lucid_routes.save("project", "plan", {"text": YESTERDAY, "stamp": None}, "A")
    assert first["path"] == str(ws / "PLAN.md")
    lucid_routes.save("project", "plan", {"text": "# Plan: Website\n", "stamp": None}, "B")
    reached = _redirect(ws, tmp_path, "B", "outside")
    server = StudioServer(EventBus(), on_prompt=lambda p: None,
                          session={"workspace": str(ws), "model": "fixture", "session_id": "B"})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://127.0.0.1",
                                 headers={"X-Dream-Token": server.token}) as client:
        got = await client.get("/api/lucid/project/plan")
        assert got.status_code == 400 and "private plan secret" not in got.text
        sent = await client.post("/api/lucid/project/plan", json={"text": "redirected\n", "stamp": None})
        assert sent.status_code == 400
    assert "private plan secret" in reached.read_text()


# --- 3. /resume quotes the plan the saved session left, and takes nothing ------------------------------------------

def _restored(engine):
    return engine.backend.messages[-1]["content"]


def test_resume_quotes_the_saved_sessions_own_plan_not_the_receiving_sessions(engine):
    ws = engine.workspace
    saved(engine)
    (ws / "PLAN.md").write_text(YESTERDAY, encoding="utf-8")
    assert plan_store.plan_path(ws, "A", create=True) == ws / "PLAN.md"       # a live conversation holds PLAN.md
    try:
        own = _own(ws, "prior")
        own.parent.mkdir(parents=True)
        own.write_text(f"# Plan: Website\n\n## Lessons\n- {B_LESSON}\n\n## ◐ 1. Pages\n", encoding="utf-8")
        session_recovery.resume(engine, "prior")
        text = _restored(engine)
        assert "Current workspace .dream/plans/prior/PLAN.md, clipped:\n# Plan: Website" in text and B_LESSON in text
        assert "# Plan: Rocket" not in text and A_LESSON not in text
        assert plan_store.held_path(ws, engine.session_id) is None            # resuming took nothing
        assert not (ws / ".dream" / "plans" / engine.session_id).exists()
    finally:
        plan_store.release("A")


def test_resume_quotes_plan_md_for_a_session_that_used_it_without_taking_it(engine):
    ws = engine.workspace
    saved(engine)
    (ws / "PLAN.md").write_text(YESTERDAY, encoding="utf-8")
    session_recovery.resume(engine, "prior")
    text = _restored(engine)
    assert "Current workspace PLAN.md, clipped:\n# Plan: Rocket" in text and A_LESSON in text
    assert plan_store.held_path(ws, engine.session_id) is None and not (ws / ".dream").exists()
    try:
        assert plan_store.plan_path(ws, "someone-else", create=True) == ws / "PLAN.md"     # still free to take
    finally:
        plan_store.release("someone-else")


def test_resume_quotes_nothing_of_a_plan_md_another_live_conversation_holds(engine):
    ws = engine.workspace
    saved(engine)
    (ws / "PLAN.md").write_text(YESTERDAY, encoding="utf-8")
    assert plan_store.plan_path(ws, "A", create=True) == ws / "PLAN.md"
    try:
        session_recovery.resume(engine, "prior")
        text = _restored(engine)
        assert "Build this and preserve the files." in text
        assert "# Plan: Rocket" not in text and A_LESSON not in text and "Current workspace" not in text
    finally:
        plan_store.release("A")


def test_the_saved_plan_lookup_follows_no_link_and_makes_nothing(tmp_path):
    ws = tmp_path / "repo"
    ws.mkdir()
    (ws / "PLAN.md").write_text(YESTERDAY, encoding="utf-8")
    assert plan_store.saved_plan(ws, "prior") == ws / "PLAN.md" and [p.name for p in ws.iterdir()] == ["PLAN.md"]
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "PLAN.md").write_text("# outside\n\n## Lessons\n- private plan secret\n")
    (ws / ".dream" / "plans").mkdir(parents=True)
    (ws / ".dream" / "plans" / "prior").symlink_to(outside, target_is_directory=True)
    assert plan_store.saved_plan(ws, "prior") == ws / "PLAN.md"               # the link is not its own plan
    (ws / ".dream" / "plans" / "prior").unlink()
    (ws / ".dream" / "plans" / "prior").mkdir()
    (ws / ".dream" / "plans" / "prior" / "PLAN.md").symlink_to(outside / "PLAN.md")
    assert plan_store.saved_plan(ws, "prior") == ws / "PLAN.md"
    (ws / ".dream" / "plans" / "prior" / "PLAN.md").unlink()
    (ws / ".dream" / "plans" / "prior" / "PLAN.md").write_text("# mine\n")
    assert plan_store.saved_plan(ws, "prior") == _own(ws, "prior")
    assert plan_store.held_path(ws, "prior") is None
