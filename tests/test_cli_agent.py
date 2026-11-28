"""Module A — CLI-agent backend.

Two layers: (1) ``CodexAdapter.translate`` is a pure function of one decoded stream
object, driven here over the synthetic ``codex exec --json`` fixtures and asserted
against the exact Event sequences the plan specifies; (2) one subprocess-level
``ask()`` test that spawns a tiny fake ``codex`` shell script (which just cats a
fixture) to confirm the backend streams the events and captures the thread_id for a
resume. The real codex binary is never invoked.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from dream.core.backends import cli_agent
from dream.core.backends.cli_agent import CliAgentBackend, CodexAdapter

FIXTURES = Path(__file__).parent / "fixtures"


def _load(name: str) -> list[dict]:
    text = (FIXTURES / name).read_text()
    return [json.loads(ln) for ln in text.splitlines() if ln.strip()]


def _run_fixture(name: str) -> tuple[list, str | None]:
    """Feed every object of a fixture through the adapter, returning (events, session)."""
    adapter = CodexAdapter()
    state: dict = {}
    events: list = []
    session: str | None = None
    for obj in _load(name):
        sid = adapter.capture_session(obj)
        if sid:
            session = sid
        events.extend(adapter.translate(obj, state))
    return events, session


# --- pure translate() over the fixtures --------------------------------------


def test_translate_simple_fixture():
    events, session = _run_fixture("codex_simple.jsonl")

    assert [e.kind for e in events] == ["text_delta", "assistant_done", "result"]  # DREAM-478: answer also streamed
    # thread.started captured, not rendered; the skills-budget error dropped.
    assert session == "00000000-0000-4000-8000-000000000002"

    assert events[0].data == "pong"          # text_delta renders the answer
    assert events[1].data == "pong"          # assistant_done carries it for storage

    result = events[2].data
    assert result["is_error"] is False
    assert result["subtype"] == "success"
    assert result["total_cost_usd"] is None
    usage = result["usage"]
    assert usage["prompt_tokens"] == 20411      # mapped from input_tokens
    assert usage["completion_tokens"] == 5       # mapped from output_tokens
    assert usage["input_tokens"] == 20411        # raw kept alongside
    assert usage["cached_input_tokens"] == 8960


def test_translate_toolcall_fixture():
    events, session = _run_fixture("codex_toolcall.jsonl")

    assert [e.kind for e in events] == [
        "text_delta", "assistant_done", "tool_use", "tool_result", "text_delta", "assistant_done", "result",
    ]
    assert session == "00000000-0000-4000-8000-000000000003"

    assert events[0].data == "I'll run `ls -a` once in the current directory and report the output."

    tool_use = events[2].data
    assert tool_use["name"] == "shell"
    assert tool_use["input"]["command"] == "/bin/bash -lc 'ls -a'"
    assert tool_use["id"] == "item_2"

    tool_result = events[3].data
    assert tool_result["name"] == "shell"
    assert tool_result["content"] == ".\n..\n"
    assert tool_result["is_error"] is False

    assert events[5].data == "The directory contains only `.` and `..` — no files."
    assert events[6].kind == "result"
    assert events[6].data["usage"]["completion_tokens"] == 141


# --- translate() edge cases --------------------------------------------------


def test_thread_started_and_turn_started_render_nothing():
    adapter = CodexAdapter()
    assert adapter.translate({"type": "thread.started", "thread_id": "x"}, {}) == []
    assert adapter.translate({"type": "turn.started"}, {}) == []


def test_skills_budget_error_is_dropped():
    adapter = CodexAdapter()
    obj = {"type": "item.completed", "item": {
        "type": "error",
        "message": "Skill descriptions were shortened to fit the 2% skills context budget.",
    }}
    assert adapter.translate(obj, {}) == []


def test_other_error_becomes_system_event():
    adapter = CodexAdapter()
    obj = {"type": "item.completed", "item": {"type": "error", "message": "sandbox denied write"}}
    events = adapter.translate(obj, {})
    assert [e.kind for e in events] == ["system"]
    assert events[0].data == "sandbox denied write"


def test_command_nonzero_exit_is_error():
    adapter = CodexAdapter()
    obj = {"type": "item.completed", "item": {
        "type": "command_execution", "command": "false",
        "aggregated_output": "boom", "exit_code": 1, "status": "completed",
    }}
    (event,) = adapter.translate(obj, {})
    assert event.kind == "tool_result"
    assert event.data["is_error"] is True
    assert event.data["content"] == "boom"


# --- DREAM-514: failures and edits Codex reports outside the items above -----


def test_turn_failed_is_an_error_event_and_a_failed_result_carrying_the_reason():
    adapter = CodexAdapter()
    reason = "You've hit your usage limit. Try again at 9:41 PM."
    error, result = adapter.translate({"type": "turn.failed", "error": {"message": reason}}, {})
    assert (error.kind, error.data) == ("error", reason)
    assert result.kind == "result" and result.data["is_error"] is True
    assert result.data["subtype"] == "error" and result.data["error"] == reason

    # Bounded; a reason in another shape, or none at all, still fails the turn in words.
    long_error, long_result = adapter.translate({"type": "turn.failed", "error": {"message": "x" * 5000}}, {})
    assert len(long_error.data) == len(long_result.data["error"]) == 1000
    assert adapter.translate({"type": "turn.failed", "error": "plain text"}, {})[0].data == "plain text"
    bare = adapter.translate({"type": "turn.failed"}, {})
    assert [e.kind for e in bare] == ["error", "result"]
    assert "without giving a reason" in bare[0].data and bare[1].data["is_error"] is True


def test_top_level_error_is_a_system_note_not_a_failure():
    adapter = CodexAdapter()
    (note,) = adapter.translate({"type": "error", "message": "Reconnecting... 1/5"}, {})
    assert (note.kind, note.data) == ("system", "Reconnecting... 1/5")
    assert len(adapter.translate({"type": "error", "message": "y" * 5000}, {})[0].data) == 1000
    # Housekeeping stays quiet here as it does for an error item, and an empty notice says nothing.
    clamp = "clamping SessionEnd hook timeout to 3s in /fixture/hooks.json"
    assert adapter.translate({"type": "error", "message": clamp}, {}) == []
    assert adapter.translate({"type": "error"}, {}) == []


def test_file_change_item_is_a_matched_tool_pair_listing_the_paths():
    adapter = CodexAdapter()
    changes = [{"path": "/work/app.py", "kind": "update"}, {"path": "/work/new.txt", "kind": "add"}]
    item = {"id": "item_4", "type": "file_change", "changes": changes, "status": "completed"}
    use, result = adapter.translate({"type": "item.completed", "item": item}, {})
    assert use.kind == "tool_use"
    assert use.data == {"name": "file_change", "input": {"changes": changes}, "id": "item_4"}
    assert result.kind == "tool_result"
    assert result.data == {"name": "file_change", "content": "update /work/app.py\nadd /work/new.txt",
                           "is_error": False, "id": "item_4"}
    # The pair is emitted once, when the edit is applied: a started record for the same item adds nothing.
    assert adapter.translate({"type": "item.started", "item": {**item, "status": "in_progress"}}, {}) == []

    # A patch that did not apply is an error result.
    failed = adapter.translate({"type": "item.completed", "item": {**item, "status": "failed"}}, {})
    assert failed[1].data["is_error"] is True

    # Bounded, and without an id from the provider the two halves still share one (numbered within the turn).
    many = {"type": "item.completed", "item": {
        "type": "file_change", "changes": [{"path": f"/work/{i}.py", "kind": "add"} for i in range(250)]}}
    state: dict = {}
    use, result = adapter.translate(many, state)
    assert len(use.data["input"]["changes"]) == 100 and use.data["input"]["omitted"] == 150
    assert result.data["content"].endswith("and 150 more")
    assert use.data["id"] == result.data["id"] == "file_change_1"
    assert adapter.translate(many, state)[0].data["id"] == "file_change_2"


def test_unknown_completed_item_is_a_neutral_tool_pair_named_after_its_type():
    adapter = CodexAdapter()
    item = {"id": "item_7", "type": "web_search", "query": "dream harness", "status": "completed"}
    use, result = adapter.translate({"type": "item.completed", "item": item}, {})
    assert (use.kind, result.kind) == ("tool_use", "tool_result")
    assert use.data == {"name": "web_search", "id": "item_7",
                        "input": {"query": "dream harness", "status": "completed"}}
    assert result.data == {"name": "web_search", "content": "completed", "is_error": False, "id": "item_7"}

    # Whatever the item carries is clipped, and a failed one is an error result.
    plan = {"type": "todo_list", "status": "failed", "items": [{"text": "t" * 2000, "completed": False}]}
    use, result = adapter.translate({"type": "item.completed", "item": plan}, {})
    assert use.data["name"] == "todo_list" and use.data["id"] == result.data["id"] == "todo_list_1"
    assert isinstance(use.data["input"]["items"], str) and len(use.data["input"]["items"]) == 500
    assert result.data["is_error"] is True

    # Items the adapter does know keep their own mapping; an item without a type has no name to show.
    assert adapter.translate({"type": "item.completed", "item": {"type": "reasoning", "text": ""}}, {}) == []
    assert adapter.translate({"type": "item.completed", "item": {"id": "item_9"}}, {}) == []
    assert adapter.translate({"type": "item.started", "item": item}, {}) == []


# --- MCP tool calls (Dream's own tools reaching codex over the stdio server) ---


def test_mcp_tool_call_fixture_translates_to_dream_tool_events():
    events, session = _run_fixture("codex_mcp_toolcall.jsonl")
    kinds = [e.kind for e in events]
    assert kinds == ["tool_use", "tool_result", "text_delta", "assistant_done", "result"]
    tu, tr = events[0], events[1]
    assert tu.data["name"] == "recall" and tu.data["input"] == {"query": "the user"}
    assert tr.data["name"] == "recall" and tr.data["is_error"] is False
    assert "Synthetic fixture: example project uses four-space indentation" in tr.data["content"]
    assert session == "00000000-0000-4000-8000-000000000001"


def test_mcp_tool_call_error_is_flagged():
    adapter = CodexAdapter()
    obj = {"type": "item.completed", "item": {
        "id": "x", "type": "mcp_tool_call", "server": "dream", "tool": "remember",
        "arguments": {}, "result": None, "error": "bad args", "status": "completed",
    }}
    (ev,) = adapter.translate(obj, {})
    assert ev.kind == "tool_result" and ev.data["is_error"] is True
    assert "bad args" in ev.data["content"]


def test_argv_injects_session_scoped_mcp_overrides():
    adapter = CodexAdapter()
    cfg = {"name": "dream", "command": "/venv/py", "args": ["-m", "dream.mcp"],
           "env": {"DREAM_SESSION_ID": "s1"}}
    argv = adapter.argv("hi", cwd="/w", resume_id=None, sandbox="read-only", mcp_config=cfg)
    joined = " ".join(argv)
    assert '-c mcp_servers.dream.command="/venv/py"' in joined
    assert 'mcp_servers.dream.args=["-m", "dream.mcp"]' in joined
    assert 'mcp_servers.dream.env={"DREAM_SESSION_ID"="s1"}' in joined
    assert argv[-1] == "-"  # the prompt travels on stdin
    # No config → no MCP overrides.
    assert "mcp_servers" not in " ".join(adapter.argv("hi", cwd="/w", resume_id=None, sandbox="read-only"))


# --- argv ---------------------------------------------------------------------


def test_argv_first_turn_and_resume():
    adapter = CodexAdapter()
    first = adapter.argv("hello", cwd="/work", resume_id=None, sandbox="read-only")
    assert first == [
        "codex", "exec", "--json", "--skip-git-repo-check",
        "--sandbox", "read-only", "-C", "/work", "-c", 'model_reasoning_summary="detailed"', "-",
    ]

    # Options belong to `exec` and must come BEFORE the subcommand. This test
    # previously asserted the reverse and so encoded a real bug: every turn past
    # the first died with "unexpected argument '--sandbox' found", because
    # `codex exec resume` accepts no sandbox flag. First turns passed, so the
    # suite stayed green while the backend was unusable for multi-turn work.
    resumed = adapter.argv("again", cwd="/work", resume_id="tid-9", sandbox="workspace-write")
    assert resumed == [
        "codex", "exec", "--json", "--skip-git-repo-check",
        "--sandbox", "workspace-write", "-C", "/work", "-c", 'model_reasoning_summary="detailed"',
        "resume", "tid-9", "-",
    ]
    # The flags must precede the subcommand, whatever else changes.
    assert resumed.index("--sandbox") < resumed.index("resume")


# --- subprocess-level ask() against a fake codex ------------------------------


def _write_fake_codex(tmp_path, fixture: Path, argsdir: Path) -> Path:
    """A stand-in 'codex' that records its argv and cats a fixture — never the real CLI."""
    argsdir.mkdir(parents=True, exist_ok=True)
    fake = tmp_path / "codex"
    fake.write_text(
        "#!/usr/bin/env bash\n"
        f'DIR="{argsdir}"\n'
        'n=$(ls "$DIR"/call_* 2>/dev/null | wc -l)\n'
        'printf "%s" "$*" > "$DIR/call_$n"\n'
        'cat > "$DIR/payload_$n"\n'
        f'cat "{fixture}"\n'
    )
    fake.chmod(0o755)
    return fake


async def test_ask_subprocess_streams_events_and_captures_thread_id(tmp_path, monkeypatch):
    fixture = FIXTURES / "codex_simple.jsonl"
    argsdir = tmp_path / "calls"
    fake = _write_fake_codex(tmp_path, fixture, argsdir)

    adapter = CodexAdapter()
    monkeypatch.setattr(adapter, "cmd", str(fake))  # absolute path; never the real codex
    backend = CliAgentBackend(adapter, system_prompt="SYSTEM-PROMPT", cwd=str(tmp_path))
    await backend.connect()

    # First turn: streams the fixture's events, captures the resume id.
    turn1 = [e async for e in backend.ask("ping")]
    assert [e.kind for e in turn1] == ["text_delta", "assistant_done", "result"]
    assert turn1[0].data == "pong"
    assert backend._session_id == "00000000-0000-4000-8000-000000000002"

    # Second turn: resumes the captured session.
    turn2 = [e async for e in backend.ask("again")]
    assert [e.kind for e in turn2] == ["text_delta", "assistant_done", "result"]

    call0 = (argsdir / "call_0").read_text()
    call1 = (argsdir / "call_1").read_text()
    # First turn prepends the system prompt and does not resume.
    assert "resume" not in call0
    assert "SYSTEM-PROMPT" not in call0
    assert (argsdir / "payload_0").read_text() == "SYSTEM-PROMPT\n\nping"
    # Second turn resumes with the captured thread id and drops the system prompt.
    assert "resume" in call1
    assert "00000000-0000-4000-8000-000000000002" in call1
    assert "SYSTEM-PROMPT" not in call1
    assert (argsdir / "payload_1").read_text() == "again"

    await backend.disconnect()


async def test_ask_uses_sandbox_getter(tmp_path, monkeypatch):
    fixture = FIXTURES / "codex_simple.jsonl"
    argsdir = tmp_path / "calls"
    fake = _write_fake_codex(tmp_path, fixture, argsdir)

    adapter = CodexAdapter()
    monkeypatch.setattr(adapter, "cmd", str(fake))
    backend = CliAgentBackend(
        adapter, system_prompt="S", cwd=str(tmp_path),
        sandbox_getter=lambda: "read-only",
    )
    await backend.connect()

    _ = [e async for e in backend.ask("ping")]
    call0 = (argsdir / "call_0").read_text()
    assert "--sandbox read-only" in call0

    await backend.disconnect()


async def test_ask_nonzero_exit_without_result_yields_error(tmp_path, monkeypatch):
    fake = tmp_path / "codex"
    fake.write_text("#!/usr/bin/env bash\necho 'auth expired' 1>&2\nexit 3\n")
    fake.chmod(0o755)

    adapter = CodexAdapter()
    monkeypatch.setattr(adapter, "cmd", str(fake))
    backend = CliAgentBackend(adapter, system_prompt="S", cwd=str(tmp_path))
    await backend.connect()

    events = [e async for e in backend.ask("ping")]
    assert [e.kind for e in events] == ["error"]
    assert "auth expired" in events[0].data
    assert "exited 3" in events[0].data

    await backend.disconnect()


async def test_stderr_is_bounded_and_keeps_the_end(tmp_path, monkeypatch):
    """A crash-looping CLI can spew megabytes to stderr; only the tail is ever
    shown, so only a bounded tail may be HELD. The trim must keep the end —
    that's where the actual failure reason lands."""
    fake = tmp_path / "codex"
    fake.write_text(
        "#!/usr/bin/env bash\n"
        "for i in $(seq 1 20000); do echo 'noise noise noise' 1>&2; done\n"
        "echo 'FINAL-REASON: auth expired' 1>&2\n"
        "exit 7\n"
    )
    fake.chmod(0o755)

    adapter = CodexAdapter()
    monkeypatch.setattr(adapter, "cmd", str(fake))
    backend = CliAgentBackend(adapter, system_prompt="S", cwd=str(tmp_path))
    await backend.connect()

    events = [e async for e in backend.ask("ping")]
    assert [e.kind for e in events] == ["error"]
    assert "FINAL-REASON: auth expired" in events[0].data
    await backend.disconnect()


async def test_abort_kills_a_cli_that_ignores_sigterm(tmp_path, monkeypatch):
    """The abort path used to terminate() and then wait() forever — a CLI that
    shrugs off SIGTERM hung the whole session on Ctrl-C. terminate must
    escalate to kill after the grace period."""
    fake = tmp_path / "codex"
    fake.write_text(
        "#!/usr/bin/env bash\n"
        "trap '' TERM\n"
        'echo \'{"type":"item.completed","item":{"type":"agent_message","text":"hi"}}\'\n'
        "sleep 60\n"
    )
    fake.chmod(0o755)

    adapter = CodexAdapter()
    monkeypatch.setattr(adapter, "cmd", str(fake))
    monkeypatch.setattr(cli_agent, "_TERM_GRACE_S", 0.2)
    backend = CliAgentBackend(adapter, system_prompt="S", cwd=str(tmp_path))
    await backend.connect()

    gen = backend.ask("ping")
    ev = await gen.__anext__()
    assert ev.kind == "text_delta"

    t0 = time.monotonic()
    await gen.aclose()  # consumer walks away mid-stream — must not hang
    assert time.monotonic() - t0 < 5
    await backend.disconnect()
