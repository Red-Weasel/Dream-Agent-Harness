"""The progress guard's line in the chat says what the guard did (DREAM-579)."""
from dream.core.progress_guard import PLAN_NUDGE_AFTER, ProgressGuard


def _guard(tmp_path, after=3):
    return ProgressGuard(after=after, workspace=tmp_path)


def test_a_run_of_read_only_steps_is_described_as_one(tmp_path):
    guard = _guard(tmp_path)
    notes = [guard.observe("read_file", {"path": f"f{i}"}, f"c{i}") for i in range(3)]
    assert notes[-1] and guard.last_note == "reads"
    assert guard.said().startswith("3 read-only steps without a project write")


def test_a_plan_reminder_is_not_described_as_a_stalled_run(tmp_path):
    (tmp_path / "PLAN.md").write_text("# Plan\n")
    guard = _guard(tmp_path, after=500)
    note = None
    for i in range(PLAN_NUDGE_AFTER + 1):
        guard.observe("write_file", {"path": f"f{i}.py", "content": "x"}, f"c{i}")
        guard.confirm("write_file", False, f"c{i}")
        note = note or (guard.last_note if guard.last_note else None)
        if guard.last_note == "plan":
            break
    assert guard.last_note == "plan" and guard.reads == 0
    line = guard.said()
    assert "PLAN.md unchanged" in line and "read-only steps" not in line        # it used to say "0 read-only steps"


def test_a_step_with_no_note_has_no_kind(tmp_path):
    guard = _guard(tmp_path)
    assert guard.observe("read_file", {"path": "a"}, "c0") is None and guard.last_note is None
