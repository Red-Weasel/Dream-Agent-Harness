"""Progress guard: 55 minutes of reads and no product edit on 2026-09-21 until the
owner typed [feedback]. The harness says it first."""
from __future__ import annotations
import pytest
from dream.core.progress_guard import ProgressGuard


@pytest.fixture
def guard(tmp_path):
    return ProgressGuard(after=3, workspace=tmp_path)


def test_fires_on_the_nth_consecutive_read_only_step(guard):
    assert guard.observe("read_file", {"path": "a.js"}) is None
    assert guard.observe("list_dir", {"path": "."}) is None
    note = guard.observe("grep", {"pattern": "x"})
    assert note and "3 consecutive read-only" in note and "no change to a project file" in note


def test_rearms_after_another_n_steps(guard):
    for _ in range(3):
        guard.observe("read_file", {"path": "a.js"})
    assert guard.observe("read_file", {"path": "a.js"}) is None
    assert guard.observe("read_file", {"path": "a.js"}) is None
    assert guard.observe("read_file", {"path": "a.js"})  # 6th


def test_a_write_resets_the_count(guard):
    # DREAM-496: a write resets the run only when its result is confirmed non-error (observe no longer resets).
    guard.observe("read_file", {"path": "a.js"})
    guard.observe("read_file", {"path": "a.js"})
    assert guard.observe("write_file", {"path": "a.js", "content": "x"}, "w1") is None
    guard.confirm("write_file", False, "w1")
    assert guard.observe("read_file", {"path": "a.js"}) is None
    assert guard.observe("read_file", {"path": "a.js"}) is None
    assert guard.observe("str_replace_edit", {"path": "a.js", "old_string": "a", "new_string": "b"}, "e1") is None
    guard.confirm("str_replace_edit", False, "e1")
    assert guard.observe("read_file", {"path": "a.js"}) is None


@pytest.mark.parametrize("name", ["update_plan", "mcp__dream__update_plan"])
def test_plan_updates_are_project_writes(guard, name):
    """B144: permission category MEMORY does not mean no project-file write."""
    from dream import config
    name = name.replace("mcp__dream__", f"mcp__{config.MCP_SERVER_NAME}__")
    args = {"phases": [{"name": "Build", "status": "in_progress"}]}
    assert [guard.observe(name, args) for _ in range(8)] == [None] * 8
    assert guard.reads == 0 and guard.fired == 0
    guard.observe("read_file", {"path": "a.js"})
    guard.observe("read_file", {"path": "a.js"})
    assert guard.observe(name, args, "p1") is None
    guard.confirm(name, False, "p1")
    assert guard.reads == 0
    assert guard.observe("read_file", {"path": "a.js"}) is None
    assert guard.observe("read_file", {"path": "a.js"}) is None
    assert guard.observe("read_file", {"path": "a.js"})


@pytest.mark.parametrize("name", [
    "remember", "note", "project_note", "set_project_title", "update_todos",
    "memory_write", "memory_append", "memory_str_replace", "memory_delete",
    "task_add", "task_update", "skill_save", "skill_patch", "bot_memory_save",
])
def test_private_memory_updates_do_not_count_as_project_file_writes(guard, name):
    guard.observe("read_file", {"path": "a.js"})
    guard.observe("read_file", {"path": "a.js"})
    note = guard.observe(name, {})
    assert note and "3 consecutive read-only" in note


def test_read_only_shell_counts_but_a_shell_write_resets(guard):
    guard.observe("run_bash", {"command": 'cd "/p" && ls -la src | head -40'})
    guard.observe("run_bash", {"command": "grep -n foo src/a.js | head"})
    assert guard.observe("run_bash", {"command": "sed -n '1,40p' src/a.js"})
    guard.observe("run_bash", {"command": "sed -i 's/a/b/' src/a.js"})
    assert guard.observe("read_file", {"path": "a.js"}) is None
    assert guard.observe("read_file", {"path": "a.js"}) is None
    assert guard.observe("read_file", {"path": "a.js"})


def test_zero_disables(tmp_path):
    g = ProgressGuard(after=0, workspace=tmp_path)
    assert all(g.observe("read_file", {"path": "a"}) is None for _ in range(50))


def test_default_comes_from_the_environment(tmp_path, monkeypatch):
    monkeypatch.delenv("DREAM_PROGRESS_GUARD_AFTER", raising=False)
    assert ProgressGuard.from_env(tmp_path).after == 12
    monkeypatch.setenv("DREAM_PROGRESS_GUARD_AFTER", "5")
    assert ProgressGuard.from_env(tmp_path).after == 5


@pytest.mark.parametrize("command,read_only", [
    ('cd "/p" && ls -la src | head -40', True),
    ("grep -n foo src/a.js | head", True),
    ("sed -n '1,40p' src/a.js", True),
    ("awk 'NR>=10 && NR<=20 {print}' a.js", True),
    ("git status && git diff --stat", True),
    ("sed -i 's/a/b/' src/a.js", False),
    ("perl -pi -e 's/a/b/' a.js", False),
    ("echo x > out.txt", False),
    ("python3 scripts/render.py", False),
    ("python3 - <<'EOF'\nprint(1)\nEOF", False),
    ("rm -rf build", False),
    ("git commit -am x", False),
])
def test_shell_read_only_classifier(command, read_only):
    from dream.core.policy import shell_read_only
    assert shell_read_only(command) is read_only


def test_the_second_note_comes_sooner(tmp_path):
    g = ProgressGuard(after=12, workspace=tmp_path)
    fired = [i for i in range(1, 31) if g.observe("read_file", {"path": "a"})]
    assert fired == [12, 18, 24, 30]


# --- fix list #89 (DREAM-119): PLAN.md unwritten for 2.5 hours while the model built phase 3 -------------
# With a PLAN.md in the workspace, every PLAN_NUDGE_AFTER tool calls that leave it unwritten add one line to
# the guard's note asking for an update; a write of PLAN.md (seen by its mtime, or the update_plan call
# itself) resets the count; no PLAN.md, no line.


@pytest.fixture
def plan(tmp_path):
    path = tmp_path / "PLAN.md"
    path.write_text("# Plan: Model car\n\n## ◐ 1. Body\n- ○ greenhouse\n")
    return path


PLAN_LINE = "update it with update_plan"   # the nudge's one line, counted
from dream.core.progress_guard import PLAN_NUDGE_AFTER as EVERY   # noqa: E402  (40 since DREAM-631; it was 12)


def _writes(guard, n):
    return [guard.observe("write_file", {"path": f"f{i}.js", "content": "x"}) for i in range(n)]


def test_the_fortieth_call_without_a_plan_write_mentions_the_plan_once(tmp_path, plan):
    assert EVERY == 40                                       # DREAM-631 (owner): not every 12 calls
    g = ProgressGuard(after=3, workspace=tmp_path)
    assert _writes(g, EVERY - 1) == [None] * (EVERY - 1)     # one short: not yet
    note = g.observe("write_file", {"path": "f.js", "content": "x"})
    assert note and note.startswith("[Dream progress guard]") and note.count(PLAN_LINE) == 1
    # The gate's wording (#93 twice refused a steps-less update_plan tonight): the line keeps the steps lists.
    assert "mark finished steps done" in note and "keep each phase's steps list" in note
    assert "give a done phase its summary" in note and "one line per phase" not in note
    # DREAM-631: it asks only if something finished, and says it may be ignored.
    assert "If a step or a phase finished since then" in note and "If nothing finished, ignore this" in note
    assert "read-only" not in note                            # the writes were productive; only the plan is stale
    assert _writes(g, EVERY - 1) == [None] * (EVERY - 1)     # at most once per EVERY calls
    again = g.observe("write_file", {"path": "f.js", "content": "x"})
    assert again and again.count(PLAN_LINE) == 1
    assert plan.read_text().startswith("# Plan: Model car")  # the guard only asks; it never writes the plan


def test_a_write_of_plan_md_resets_the_count(tmp_path, plan):
    import os
    g = ProgressGuard(after=3, workspace=tmp_path)
    _writes(g, EVERY - 1)
    plan.write_text("# Plan: Model car\n\n## ● 1. Body\n- ● greenhouse\n")
    stamp = plan.stat().st_mtime_ns + 5_000_000               # a later mtime even on a coarse-clock filesystem
    os.utime(plan, ns=(stamp, stamp))
    assert _writes(g, EVERY - 1) == [None] * (EVERY - 1)     # the write is seen; the count starts again there
    note = g.observe("write_file", {"path": "f.js", "content": "x"})
    assert note and "PLAN.md" in note


@pytest.mark.parametrize("prefixed", [False, True])
def test_the_update_plan_call_itself_is_the_write(tmp_path, plan, prefixed):
    from dream import config
    g = ProgressGuard(after=3, workspace=tmp_path)
    _writes(g, EVERY - 1)
    name = f"mcp__{config.MCP_SERVER_NAME}__update_plan" if prefixed else "update_plan"
    assert g.observe(name, {"phases": [{"name": "Body", "status": "done", "steps": []}]}, "p1") is None
    g.confirm(name, False, "p1")
    assert _writes(g, EVERY - 1) == [None] * (EVERY - 1)
    assert g.observe("write_file", {"path": "f.js", "content": "x"})


def test_no_plan_file_never_asks(tmp_path):
    g = ProgressGuard(after=100, workspace=tmp_path)
    assert _writes(g, 40) == [None] * 40
    (tmp_path / "PLAN.md").write_text("# Plan\n")           # created mid-turn: the count starts there
    assert _writes(g, EVERY - 1) == [None] * (EVERY - 1)
    assert g.observe("write_file", {"path": "f.js", "content": "x"})


def test_the_plan_line_is_one_line_of_a_read_only_note_when_both_are_due(tmp_path, plan):
    g = ProgressGuard(after=EVERY, workspace=tmp_path)
    notes = [g.observe("read_file", {"path": "a"}) for _ in range(EVERY)]
    assert notes[:EVERY - 1] == [None] * (EVERY - 1)
    note = notes[EVERY - 1]
    assert f"{EVERY} consecutive read-only steps" in note and note.count(PLAN_LINE) == 1
    assert g.last_note == "both" and "PLAN.md" not in g.said()      # the owner's line: the stalled run only
    assert note.count("[Dream progress guard]") == 1 and len(note.splitlines()) == 2
    assert g.fired == 1


def test_a_plan_only_nudge_is_counted_as_a_note_and_leaves_the_read_count_alone(tmp_path, plan):
    g = ProgressGuard(after=12, workspace=tmp_path)
    _writes(g, EVERY)
    assert g.fired == 1 and g.reads == 0


def test_zero_still_disables_everything(tmp_path, plan):
    g = ProgressGuard(after=0, workspace=tmp_path)
    assert _writes(g, 30) == [None] * 30


def test_a_failed_edit_does_not_credit_progress(tmp_path):
    # DREAM-496 (Astra #7): a write is credited optimistically at tool_use, but confirm() undoes that credit if the
    # result is an error -- so a read -> failed-edit loop keeps accumulating read-only steps and still gets nudged,
    # while a confirmed successful edit does reset the count.
    from dream.core.progress_guard import ProgressGuard
    g = ProgressGuard(after=3, workspace=tmp_path)
    assert g.observe("read_file", {"path": "a"}) is None
    assert g.observe("read_file", {"path": "a"}) is None
    g.observe("str_replace_edit", {"path": "a"}, "e1")   # optimistic reset at tool_use
    g.confirm("str_replace_edit", True, "e1")            # ERROR result -> undo the credit (reads restored to 2)
    assert g.observe("read_file", {"path": "a"})          # 3rd read now fires; the failed edit was not progress
    g.observe("write_file", {"path": "a", "content": "x"}, "w1")
    g.confirm("write_file", False, "w1")                  # success -> keep the reset
    assert g.observe("read_file", {"path": "a"}) is None  # back under threshold after a real write


def test_a_failed_read_still_counts_and_nudges(guard):
    # DREAM-496 (Astra #7): a failed read is still a read-only step; confirm must not undo it.
    guard.observe("read_file", {"path": "a"}, "r1"); guard.confirm("read_file", True, "r1")
    guard.observe("read_file", {"path": "a"}, "r2"); guard.confirm("read_file", True, "r2")
    note = guard.observe("read_file", {"path": "a"}, "r3")
    assert note and "3 consecutive read-only" in note


def test_a_failed_write_does_not_reset_the_count(guard):
    # DREAM-496 (Astra #7): a read -> failed-edit loop keeps accumulating and still gets the nudge.
    guard.observe("read_file", {"path": "a"})
    guard.observe("read_file", {"path": "a"})
    guard.observe("str_replace_edit", {"path": "a"}, "e1")
    guard.confirm("str_replace_edit", True, "e1")            # FAILED edit -> no reset
    assert guard.observe("read_file", {"path": "a"})          # 3rd read fires


def test_interleaved_results_do_not_clobber(guard):
    # DREAM-496 (Astra #7): tool starts can arrive before their results; a failed result must not erase a later call.
    guard.observe("str_replace_edit", {"path": "a"}, "e1")   # write A starts (uncredited)
    guard.observe("read_file", {"path": "a"})                # read B
    guard.observe("read_file", {"path": "a"})                # read C
    guard.confirm("str_replace_edit", True, "e1")            # A failed -> nothing (no restore, no clobber)
    assert guard.observe("read_file", {"path": "a"})          # B and C preserved -> fires


# --- DREAM-532: waiting, asking, showing and checking are neither looking nor changing ------------------------

@pytest.mark.parametrize("tool", ["agent_status", "sleep", "session_inbox", "questions_v2", "ask_user_input",
                                  "done", "show_to_user"])
def test_waiting_asking_and_showing_never_build_the_run(guard, tool):
    for n in range(10):                                   # a lead polling its helpers for ten rounds
        assert guard.observe(tool, {}, f"w{n}") is None
        guard.confirm(tool, False, f"w{n}")
    assert guard.reads == 0


@pytest.mark.parametrize("tool", ["agent_status", "sleep", "questions_v2", "done"])
def test_they_do_not_end_a_run_of_looks_either(guard, tool):
    guard.observe("read_file", {"path": "a.js"})
    guard.observe("read_file", {"path": "b.js"})
    guard.observe(tool, {}, "n1")
    guard.confirm(tool, False, "n1")
    note = guard.observe("grep", {"pattern": "x"})        # the third LOOK still fires
    assert note and "3 consecutive read-only" in note


@pytest.mark.parametrize("command", [
    "pytest -q", "python -m pytest tests/test_x.py -x", "uv run --locked pytest -q tests/test_x.py 2>&1 | tail -20",
    "cd web && npm test", "npm run test:unit", "cargo test --quiet", "go vet ./...", "make test", "ruff check .",
    "timeout 600 python3 -m unittest discover -s tests", "FOO=1 pytest -k name && echo done",
])
def test_a_check_run_neither_builds_nor_ends_the_run(guard, command):
    from dream.core.progress_guard import checks_only
    assert checks_only(command)
    guard.observe("read_file", {"path": "a.js"})
    guard.observe("read_file", {"path": "b.js"})
    assert guard.observe("run_bash", {"command": command}, "t1") is None
    guard.confirm("run_bash", False, "t1")
    note = guard.observe("read_file", {"path": "c.js"})   # look, look, test, look: the loop is seen
    assert note and "3 consecutive read-only" in note


@pytest.mark.parametrize("command", [
    "python fix_imports.py", "pytest -q > report.txt", "ruff check --fix .", "ruff format .", "npm run build",
    "sed -i s/a/b/ app.py", "make install", "pytest && git commit -am wip", "python -m pip install x",
    "eslint --fix src", "cargo build", "pytest $(cat list.txt)",
])
def test_anything_that_may_change_the_project_still_ends_the_run(guard, command):
    from dream.core.progress_guard import checks_only
    assert not checks_only(command)
    guard.observe("read_file", {"path": "a.js"})
    guard.observe("read_file", {"path": "b.js"})
    guard.observe("run_bash", {"command": command}, "s1")
    guard.confirm("run_bash", False, "s1")
    assert guard.reads == 0


# --- DREAM-553 (second review) ------------------------------------------------------------------------------------

def test_a_command_that_writes_bytecode_is_not_a_check_and_a_flagged_runner_is():
    from dream.core.progress_guard import checks_only
    assert not checks_only("python3 -m py_compile src/module.py")
    assert not checks_only("python -m compileall src")
    assert checks_only("python3 -B -m unittest discover -s tests")
    assert checks_only("python -u -W error -m pytest -q")
    assert not checks_only("python3 -B script.py")

