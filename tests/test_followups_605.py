"""What was found next to DREAM-597 and DREAM-598 (DREAM-605)."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from test_schema_deferral import _backend  # noqa: E402
from dream.core import plan_store  # noqa: E402
from dream.core.progress_guard import ProgressGuard  # noqa: E402
from dream.tools.native import NATIVE_TOOLS  # noqa: E402

CONTEXT = "[Saved project context; current user instructions still apply.]\nSaved project instructions:\nUse tabs."


def _conversation(b):
    b.messages[1:] = [
        {"role": "user", "content": "first request\n\n[id:m0001]"},
        {"role": "assistant", "content": "done one"},
        {"role": "user", "name": "dream_project_context", "content": b._PROJECT_CONTEXT_REPLACES + CONTEXT},
        {"role": "user", "content": "second request\n\n[id:m0002]"},
        {"role": "assistant", "content": "done two"},
        {"role": "user", "content": "third request\n\n[id:m0003]"},
    ]


def test_the_models_own_clean_up_leaves_the_one_copy_of_the_project_context():
    b = _backend(NATIVE_TOOLS)
    _conversation(b)
    b._snips = [("m0001", "m0002", "finished")]
    removed = b._execute_snips()
    kept = [m for m in b.messages if m.get("name") == "dream_project_context"]
    assert removed == 4 and len(kept) == 1 and b._saved_project_context() == CONTEXT
    assert [m["content"][:5] for m in b.messages[1:]] == [kept[0]["content"][:5], "third"]


def test_removing_the_saved_context_is_said_once_and_then_nothing_is_held():
    b = _backend(NATIVE_TOOLS)
    b.prepare_project_context(CONTEXT)
    b.prepare_project_context("")
    assert b.messages[-1]["content"] == b._PROJECT_CONTEXT_WITHDRAWN and b._saved_project_context() == ""
    before = len(b.messages)
    b.prepare_project_context("")
    assert len(b.messages) == before                              # said once
    b.prepare_project_context(CONTEXT)                            # put back: sent again (nothing is held to replace)
    assert b.messages[-1]["content"] == CONTEXT and b._saved_project_context() == CONTEXT
    fresh = _backend(NATIVE_TOOLS)
    fresh.prepare_project_context("")
    assert not any(m.get("name") == "dream_project_context" for m in fresh.messages)   # never had one: nothing said


def test_the_filer_reads_the_reply_before_the_saved_context():
    """It reads the first 12,000 characters; long instructions ahead of the reply left it none of the reply."""
    b = _backend(NATIVE_TOOLS)
    b.prepare_project_context(CONTEXT + " " + "i" * 15_000)
    b.messages += [{"role": "user", "content": "what is the port?\n\n[id:m0001]"},
                   {"role": "assistant", "content": "The port is 8443."}]
    text = b._turn_text("what is the port?")
    assert text.index("The port is 8443.") < text.index("Saved project instructions:")
    assert "The port is 8443." in text[:12_000]


def test_the_plan_reminder_watches_this_conversations_own_plan(tmp_path):
    (tmp_path / "PLAN.md").write_text("# plan of A\n")
    first = plan_store.plan_path(tmp_path, "conversation-a", create=True)
    second = plan_store.plan_path(tmp_path, "conversation-b", create=True)
    try:
        assert first == tmp_path / "PLAN.md" and second != first
        guard = ProgressGuard(workspace=tmp_path)
        assert guard._plan_file() == tmp_path / "PLAN.md"          # nobody's in particular: the folder's file
        guard.session_id = "conversation-b"
        assert guard._plan_file() == second
        guard.session_id = "conversation-c"                        # has used no plan: looking takes nothing
        assert guard._plan_file() == tmp_path / "PLAN.md"
        assert plan_store.held_path(tmp_path, "conversation-c") is None
    finally:
        for name in ("conversation-a", "conversation-b", "conversation-c"):
            plan_store.release(name)
