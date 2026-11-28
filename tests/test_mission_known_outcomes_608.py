"""DREAM-608: a failed tool call whose outcome is KNOWN is an ordinary result, and the run goes on.

Until now every tool result with is_error became an unresolved action ("it may have had effects"), and a mission
ended with need_input on the first one: a guessed path, a missing file or a failing test run stopped it. An
unresolved action is now only a call whose outcome nobody knows: the handler raised, was cancelled, or returned
an error it could not place. Everything else is stated by the handler itself, where it knows it: refused before
any access, failed without any effect, a command that ran to its end, a command ended at its time limit.

Model-free. The worker's turns and the reviewer are injected; where a command really runs it is a short child
process in the real sandbox, as in tests/test_mission_execution.py.
"""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import asdict
import errno
import io
import json
import os
from pathlib import Path

import httpx
import pytest
from claude_agent_sdk import SdkMcpTool

from dream import mission_execution
from dream.core import task_checkpoints
from dream.core.backends.base import Event
from dream.core.backends.transports.base import Transport
from dream.core.execution import ExecutionRefused, ProcessResult, SandboxCapability
from dream.core.profiles import PROFILES
from dream.core.run_state import inspect_run
from dream.core.task_checkpoints import bind, wrap_tool
from dream.mission_execution import MAX_FILE_BYTES, WorkspaceTools
from dream.mission_worker import MissionBackend, MissionEngine, MissionRuntime, Protocol
from test_task_checkpoints import managed  # noqa: F401 -- the managed-task fixture

REPORT = '{"status": "ok"}'
SAVED = [("write_file", {"path": "dist/report.json", "text": REPORT}),
         ("write_progress", {"text": "Wrote the release report."})]


@pytest.fixture
def manifest(tmp_path):
    for name in ("origin", "execution", "state"):
        (tmp_path / name).mkdir(mode=0o700)
    (tmp_path / "state" / "admission.json").write_text(json.dumps({"attempt_id": "b" * 32, "admitted": True}))
    return {
        "attempt_id": "b" * 32,
        "version": 1,
        "run_id": "run-test",
        "mission_id": "mission-test",
        "origin_workspace": str(tmp_path / "origin"),
        "execution_workspace": str(tmp_path / "execution"),
        "state_dir": str(tmp_path / "state"),
        "source_digest": "a" * 64,
        "options": {
            "runtime_profile": asdict(PROFILES["balanced"]),
            "provider": "codex",
            "model": "gpt-fixture",
            "profile": "balanced",
            "effort": "high",
            "mode": "auto",                 # the worker's own shell commands run without asking
            "concurrency": 1,
            "limits": {"max_dispatches": 8, "max_wall_seconds": 60},
        },
        "plan": {
            "goal": "Ship the release",
            "tasks": [
                {
                    "task_id": 1,
                    "title": "Release report",
                    "goal": "Produce the release report",
                    "contract": "- The release report is produced",
                    "owner": "builder",
                    "depends_on": [],
                    "allowed_paths": ["dist/report.json"],
                    "acceptance": [{"path": "dist/report.json", "text": REPORT}],
                    "commands": [],
                }
            ],
        },
    }


class Reviewer:
    def __init__(self, tools, path):
        self.tools, self.path = tools, path

    async def connect(self):
        pass

    async def disconnect(self):
        pass

    async def ask(self, prompt):
        await self.tools[0].handler({"path": str(self.path)})
        yield Event("assistant_done", "VERDICT: PASS\nGAPS: none")


async def _run(manifest, backend_for, executor=None):
    """Run the mission with the backend `backend_for(engine, tools, authorize)` builds; returns the run's
    result and the task run's ledger, as records and as text."""

    async def probe(scope):
        return SandboxCapability(True, "fixture", scope, "/usr/bin/bwrap")

    def factory(m, c):
        return MissionEngine(m, c, backend_factory=backend_for, probe=probe, executor=executor)

    report = Path(manifest["execution_workspace"]) / "dist" / "report.json"
    stream = io.StringIO()
    runtime = MissionRuntime(manifest, Protocol(manifest["run_id"], stream), engine_factory=factory,
                             reviewer_factory=lambda settings, tools, *a: Reviewer(tools, report))
    result = await runtime.run()
    schedules = Path(manifest["state_dir"]) / "schedules"
    schedule = result.get("schedule_id") or json.loads(stream.getvalue().splitlines()[-1])["data"]["schedule_id"]
    child = inspect_run(schedules, schedule)["state"]["phase_schedule"]["phases"][0]["run_id"]
    ledger = (schedules / "children" / child / "ledger.jsonl").read_text()
    return result, [json.loads(line) for line in ledger.splitlines()], ledger


async def _mission(manifest, calls, executor=None):
    """A worker whose one turn makes `calls` in order and then reports DONE. Also returns what each call
    handed back to the worker."""
    seen = []

    class Backend(MissionBackend):
        async def connect(self):
            pass

        async def disconnect(self):
            pass

        async def ask(self, prompt):
            for name, args in calls:
                seen.append(await self._exec_tool(name, args))
            yield Event("assistant_done", "STATUS: DONE")

    def backend(e, tools, authorize):
        return Backend(provider=e.provider, model=e.model, tools=tools, profile=e.profile,
                       system_prompt=e._assembled_system_prompt, permission_cb=authorize,
                       discovery_mode="default", ask_tools=frozenset(t.name for t in tools))

    result, records, ledger = await _run(manifest, backend, executor)
    return result, seen, records, ledger


def _returned(records):
    return [r for r in records if r["event"] == "action_returned"]


async def test_a_write_refused_for_its_path_does_not_stop_the_mission(manifest):
    result, seen, records, ledger = await _mission(manifest, [
        ("write_file", {"path": "notes/guessed-place.json", "text": REPORT}),   # not one of the task's paths
        *SAVED,
    ])
    assert result["status"] == "done" and result["accepted"], result       # not need_input: nothing to reconcile

    # The worker saw the refusal as an ordinary tool error and went on in the same turn.
    assert seen[0] == ("ValueError: workspace write refused", True)
    assert seen[1][1] is False and seen[2][1] is False
    assert not (Path(manifest["execution_workspace"]) / "notes").exists()

    returned = _returned(records)
    assert [r["data"]["action"]["disposition"] for r in returned] == ["refused", "returned-success", "returned-success"]
    refused = returned[0]["data"]["action"]
    assert refused["tool"] == "write_file" and refused["refusal_reason"] == "path_not_allowed"
    assert refused["effect_status"] == "host_refused_before_effect"
    assert all(r["changes"]["managed"]["unresolved"] == {} for r in returned)   # never an unresolved action
    assert "guessed-place" not in ledger                                        # the reason is a fixed word, not the path


async def test_a_missing_file_a_failing_command_and_one_ended_at_its_limit_do_not_stop_the_mission(manifest):
    # The commands are real, in the real sandbox; the last one is ended by Dream after its one-second limit.
    result, seen, records, _ = await _mission(manifest, [
        SAVED[0],
        ("read_file", {"path": "docs/missing.md"}),
        ("run_bash", {"command": "echo 2 tests failed; exit 1"}),
        ("run_bash", {"command": "echo started; sleep 30", "timeout": 1}),
        SAVED[1],
    ])
    assert result["status"] == "done" and result["accepted"], result

    # Each is an ordinary result for the worker: what happened, as an error it can act on.
    assert seen[1] == ("FileNotFoundError: workspace file unavailable", True)
    assert seen[2] == ("Exit: 1; timeout: False; truncated: False\n2 tests failed\n", True)
    assert seen[3][0].startswith("Exit: ") and "; timeout: True; truncated: False\nstarted\n" in seen[3][0] and seen[3][1]

    returned = _returned(records)
    actions = [r["data"]["action"] for r in returned]
    assert [(a["tool"], a["disposition"], a.get("outcome_reason")) for a in actions] == [
        ("write_file", "returned-success", None),
        ("read_file", "failed-no-effect", "file_missing"),
        ("run_bash", "completed-with-error", "nonzero_exit"),
        ("run_bash", "ended-at-limit", "time_limit"),
        ("write_progress", "returned-success", None),
    ]
    assert [a.get("effect_status") for a in actions[1:4]] == [
        "failed_without_effect", "ran_to_its_end", "ended_at_time_limit"]
    assert all(r["changes"]["managed"]["unresolved"] == {} for r in returned)   # never an unresolved action


@pytest.mark.parametrize("failure,told", [
    (KeyError("lost"), "Error: KeyError: 'lost'"),      # the tool's handler raised
    (RuntimeError("lost"), "RuntimeError: contained execution unavailable; no fallback"),   # an error it cannot place
])
async def test_a_raise_and_an_error_nobody_can_place_still_stop_the_mission(manifest, failure, told):
    async def executor(argv, scope, **kwargs):
        raise failure

    result, seen, records, _ = await _mission(manifest, [
        SAVED[0], ("run_bash", {"command": "make test"}), SAVED[1]], executor)
    assert seen[1] == (told, True)
    assert result["status"] == "need_input" and not result["accepted"]
    (action,) = result["recovery"]["unresolved_actions"].values()
    assert (action["tool"], action["disposition"]) == ("run_bash", "error")
    assert "outcome_reason" not in action and "effect_status" not in action
    assert [r["data"]["action"]["disposition"] for r in _returned(records)] == ["returned-success", "error"]


async def test_a_cancelled_call_still_leaves_an_unresolved_action_and_ends_the_mission(manifest):
    async def executor(argv, scope, **kwargs):
        raise asyncio.CancelledError

    result, seen, records, _ = await _mission(manifest, [
        SAVED[0], ("run_bash", {"command": "make test"}), SAVED[1]], executor)
    assert len(seen) == 1 and not result["accepted"] and result["status"] != "done"
    returned = _returned(records)
    assert [r["data"]["action"]["disposition"] for r in returned] == ["returned-success", "interrupted"]
    assert list(returned[-1]["changes"]["managed"]["unresolved"]) == [returned[-1]["data"]["action"]["id"]]


# --- the worker's own long command -----------------------------------------------------------------------------

LONG = "head -c {size} /dev/zero | tr '\\0' x; echo; echo 'AssertionError: expected 3'; exit 1"


async def test_a_long_command_hands_back_both_ends_and_the_count_within_one_result(tmp_path):
    async def permit(name, args):
        return True

    tools = WorkspaceTools(tmp_path, permission=permit)
    result = await tools.run_bash({"command": LONG.format(size=100_000)})        # really run, in the sandbox
    text = result["content"][0]["text"]
    full = b"x" * 100_000 + b"\nAssertionError: expected 3\n"
    status, _, output = text.partition("\n")
    omitted = int(status.rsplit("; ", 1)[1].split(" bytes omitted")[0])
    assert status == f"Exit: 1; timeout: False; truncated: True; {omitted} bytes omitted between the start and the end"
    head, gap, tail = output.partition(f"\n[... {omitted} bytes of output omitted here; the start and the end are kept ...]\n")
    assert gap and full.startswith(head.encode()) and full.endswith(tail.encode())
    assert tail.endswith("x\nAssertionError: expected 3\n") and omitted == len(full) - len(head) - len(tail)
    assert result["is_error"] and len(text) <= 32_000       # one tool result: nothing is cut off its end


@pytest.mark.parametrize("size", [10_000, 100_000])
async def test_the_worker_sees_how_its_own_long_command_ended(manifest, size):
    """Through the real tool loop: what the worker's NEXT request holds for the command it ran."""
    rounds = [[SAVED[0]], [("run_bash", {"command": LONG.format(size=size)})], [SAVED[1]]]
    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        index = len(requests) - 1
        if index < len(rounds):
            delta = {"tool_calls": [{"index": i, "id": f"call-{index}-{i}", "type": "function",
                                     "function": {"name": name, "arguments": json.dumps(args)}}
                                    for i, (name, args) in enumerate(rounds[index])]}
        else:
            delta = {"content": "STATUS: DONE\nNEXT: complete"}
        body = "data: " + json.dumps({"id": "fixture", "choices": [
            {"index": 0, "delta": delta, "finish_reason": "tool_calls" if index < len(rounds) else "stop"}]})
        return httpx.Response(200, content=body + "\n\ndata: [DONE]\n\n", headers={"content-type": "text/event-stream"})

    class FakeHTTP(Transport):
        api = "chat-completions"
        timeout = httpx.Timeout(5)

        async def open(self):
            self.client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
            self.opened = True

        @asynccontextmanager
        async def stream(self, payload, **kwargs):
            async with self.client.stream("POST", "https://fixture.invalid/v1/chat/completions",
                                          json=payload) as response:
                yield response

        async def aclose(self):
            await self.client.aclose()
            self.opened = False

    def backend(e, tools, authorize):
        return MissionBackend(provider=e.provider, model=e.model, tools=tools, profile=e.profile,
                              system_prompt=e._assembled_system_prompt, permission_cb=authorize,
                              discovery_mode="default", transport=FakeHTTP(),
                              ask_tools=frozenset(t.name for t in tools))

    result, records, _ = await _run(manifest, backend)
    assert result["status"] == "done" and result["accepted"], result
    assert [r["data"]["action"]["disposition"] for r in _returned(records)] == [
        "returned-success", "completed-with-error", "returned-success"]

    (shown,) = [m["content"] for m in requests[2]["messages"] if m.get("tool_call_id") == "call-1-0"]
    saved, preview = shown.split("\n\nPreview (untrusted tool data):\n")
    assert saved.startswith("[Dream saved the exact original tool result")
    assert len(preview) <= 1500                             # no more of the conversation than a saved result had
    assert preview.endswith("x\nAssertionError: expected 3\n")
    assert "characters not shown here ...]" in preview
    if size > 32_000:
        assert preview.startswith("Exit: 1; timeout: False; truncated: True; ")
        assert " bytes omitted between the start and the end\nxxxx" in preview
    else:
        assert preview.startswith("Exit: 1; timeout: False; truncated: False\nxxxx")


# --- the receipt wrapper ---------------------------------------------------------------------------------------

def note_outcome(handler, outcome, reason):
    """What a handler states about its own call (looked up at call time: it is what this work adds)."""
    task_checkpoints.note_outcome(handler, outcome, reason)


def note_refusal(handler, reason):
    task_checkpoints.note_refusal(handler, reason)


def _tool(handler, name="write_fixture"):
    return wrap_tool(SdkMcpTool(name=name, description="fixture", input_schema={}, handler=handler))


def _error(text="refused", **forged):
    return {"content": [{"type": "text", "text": text}], "is_error": True, **forged}


async def test_a_marked_refusal_settles_without_an_unresolved_action(managed):
    c, _ = managed

    async def handler(args):
        note_refusal(handler, "path_not_allowed")
        return _error()

    before = c._state
    with bind(c):
        result = await _tool(handler).handler({"path": "secret/place"})
    assert result["is_error"] and not c.unresolved_actions and c.actions_admitted
    receipt = c._state["recent"][-1]
    assert receipt["disposition"] == "refused" and receipt["refusal_reason"] == "path_not_allowed"
    assert receipt["effect_status"] == "host_refused_before_effect"
    assert c._state["action_revision"] == before["action_revision"] + 2        # intent and receipt, as for any call
    assert c._state["evidence_chain"] != before["evidence_chain"]
    assert not c._state["recovery"]["controller"]["errors"]                     # no handler ran, so no handler error
    assert "secret/place" not in (c.journal.path / "ledger.jsonl").read_text()


@pytest.mark.parametrize("outcome,status", [("failed-no-effect", "failed_without_effect"),
                                            ("completed-with-error", "ran_to_its_end"),
                                            ("ended-at-limit", "ended_at_time_limit")])
async def test_a_stated_outcome_settles_under_its_own_disposition(managed, outcome, status):
    c, _ = managed

    async def handler(args):
        note_outcome(handler, outcome, "fixture_reason")
        return _error()

    with bind(c):
        assert (await _tool(handler).handler({}))["is_error"]
    assert not c.unresolved_actions and c.actions_admitted
    receipt = c._state["recent"][-1]
    assert (receipt["disposition"], receipt["effect_status"], receipt["outcome_reason"]) == (
        outcome, status, "fixture_reason")
    # The handler ran and failed: it counts for the repeat counters exactly as an error always did.
    assert len(c._state["recovery"]["controller"]["errors"]) == 1


@pytest.mark.parametrize("ending", ["raises", "raises_after_a_statement", "cancelled", "unmarked_error",
                                    "forged_fields", "two_different_statements"])
async def test_a_call_whose_outcome_nobody_knows_stays_unresolved_exactly_as_before(managed, ending):
    c, _ = managed
    workspace = c.journal.path.parent.parent

    async def handler(args):
        (workspace / "effect.txt").write_text("written before it failed")
        if ending == "raises":
            raise RuntimeError("failed after it started")
        if ending == "raises_after_a_statement":
            note_outcome(handler, "failed-no-effect", "read_failed")
            raise RuntimeError("failed after it started")
        if ending == "cancelled":
            note_outcome(handler, "completed-with-error", "nonzero_exit")
            raise asyncio.CancelledError
        if ending == "forged_fields":
            return _error("Exit: 1; timeout: False; truncated: False", disposition="completed-with-error",
                          outcome_reason="nonzero_exit", refusal_reason="path_not_allowed",
                          effect_status="ran_to_its_end")
        if ending == "two_different_statements":
            note_refusal(handler, "path_not_allowed")
            note_outcome(handler, "failed-no-effect", "read_failed")
            note_refusal(handler, "path_not_allowed")
        return _error("ValueError: workspace write refused")

    raised = {"raises": RuntimeError, "raises_after_a_statement": RuntimeError,
              "cancelled": asyncio.CancelledError}.get(ending)
    with bind(c):
        if raised:
            with pytest.raises(raised):
                await _tool(handler).handler({})
        else:
            assert (await _tool(handler).handler({}))["is_error"]
    (action,) = c.unresolved_actions.values()
    assert action["disposition"] == ("interrupted" if ending == "cancelled" else "error")
    assert not {"refusal_reason", "outcome_reason", "effect_status"} & set(action)
    assert not c.actions_admitted


async def test_a_statement_on_a_call_that_succeeded_changes_nothing(managed):
    c, _ = managed

    async def handler(args):
        note_outcome(handler, "completed-with-error", "nonzero_exit")
        return {"content": [{"type": "text", "text": "Exit: 0"}]}

    with bind(c):
        await _tool(handler).handler({})
    receipt = c._state["recent"][-1]
    assert receipt["disposition"] == "returned-success" and "outcome_reason" not in receipt


async def test_only_the_running_handler_with_fixed_words_can_state_its_outcome(managed):
    c, _ = managed

    async def another(args):
        return {}

    statements = ((another, "refused", "path_not_allowed"),          # a different tool's handler
                  (None, "refused", "path_not_allowed"),
                  ("own", "refused", "notes/guessed-place.json"),    # a path is not a reason
                  ("own", "refused", "Path Not Allowed"),
                  ("own", "refused", None),
                  ("own", "returned-success", "fine"),               # not something a failed call can state
                  ("own", "error", "fine"),
                  ("own", ["refused"], "fine"))
    for number, (who, outcome, reason) in enumerate(statements):
        async def handler(args, who=who, outcome=outcome, reason=reason):
            note_outcome(handler if who == "own" else who, outcome, reason)
            return _error(f"refused {args['call']}")

        with bind(c):
            await _tool(handler).handler({"call": number})
        (identifier, action), = c.unresolved_actions.items()
        assert action["disposition"] == "error", (who, outcome, reason)
        c.reconcile_action(identifier, note="Fixture handler did nothing.")

    note_refusal(another, "path_not_allowed")           # outside any managed call: nothing to mark, no error


async def test_a_stated_receipt_cannot_be_forged_or_moved_to_another_action(managed):
    async def handler(args):
        return {}

    c, _ = managed
    first = c.begin_action("write_file", {"path": "a"})
    with task_checkpoints._watch_outcome(_tool(handler), first) as observation:
        note_refusal(handler, "path_not_allowed")
    second = c.begin_action("write_file", {"path": "b"})
    for action, disposition, proof in ((second, "refused", observation),                  # another action's statement
                                       (first, "refused", {"stated": "refused", "reason": "path_not_allowed"}),
                                       (first, "error", observation),                       # it states a refusal only
                                       (first, "failed-no-effect", observation),
                                       (first, "returned-success", observation),
                                       (first, "failed-no-effect", None),                   # the new ones need one
                                       (first, "completed-with-error", None),
                                       (first, "ended-at-limit", None)):
        with pytest.raises(ValueError, match="outcome"):
            c.finish_action(action, disposition, _error(), _outcome=proof)
    assert set(c.unresolved_actions) == {first, second}
    assert c.finish_action(first, "refused", _error(), _outcome=observation)["refusal_reason"] == "path_not_allowed"
    assert set(c.unresolved_actions) == {second}


# --- each mission tool -----------------------------------------------------------------------------------------

class _Os:
    """mission_execution's `os`, with one call made to fail as a full or read-only disk would."""

    def __init__(self, failing):
        self.failing = failing

    def __getattr__(self, name):
        return getattr(os, name)

    def ftruncate(self, fd, length):
        if self.failing == "while_writing":
            raise OSError(errno.ENOSPC, "No space left on device")
        return os.ftruncate(fd, length)

    def fdopen(self, fd, *args, **kwargs):
        if self.failing == "after_creating":
            os.close(fd)
            raise OSError(errno.EMFILE, "Too many open files")
        return os.fdopen(fd, *args, **kwargs)

    def mkdir(self, name, *args, **kwargs):
        if self.failing == "after_a_folder" and name == "deeper":
            raise PermissionError(errno.EACCES, "Permission denied")
        return os.mkdir(name, *args, **kwargs)


@pytest.mark.parametrize("name,args,disposition,reason", [
    # Refused before anything was opened, written or run.
    ("write_file", {"path": "elsewhere.txt", "text": "x"}, "refused", "path_not_allowed"),   # not the task's path
    ("write_file", {"path": "../outside.txt", "text": "x"}, "refused", "path_not_allowed"),
    ("write_file", {"path": ".git/config", "text": "x"}, "refused", "path_not_allowed"),
    ("write_file", {"text": "x"}, "refused", "path_not_allowed"),
    ("write_file", {"path": "src/a.txt", "text": None}, "refused", "invalid_text"),
    ("write_file", {"path": "src/a.txt", "text": "x" * (MAX_FILE_BYTES + 1)}, "refused", "file_too_large"),
    ("read_file", {"path": "../outside.txt"}, "refused", "path_not_allowed"),
    ("list_files", {"contains": "x" * 300}, "refused", "invalid_filter"),
    ("write_progress", {"text": None}, "refused", "invalid_progress"),
    ("run_bash", {"command": ""}, "refused", "invalid_command"),
    ("run_bash", {"command": "declined"}, "refused", "command_declined"),
    ("run_bash", {"command": "refuse"}, "refused", "execution_refused"),
    # It ran, failed for a definite reason, and can have changed nothing.
    ("read_file", {"path": "src/missing.txt"}, "failed-no-effect", "file_missing"),
    ("read_file", {"path": "src/taken"}, "failed-no-effect", "read_failed"),               # a folder, not a file
    ("read_file", {"path": "src/linked.txt"}, "failed-no-effect", "read_failed"),          # a hard link
    ("read_file", {"path": "src/kept.txt", "start_line": 0}, "failed-no-effect", "read_failed"),
    ("write_file", {"path": "src/taken", "text": "x"}, "failed-no-effect", "file_not_written"),      # a folder is in the way
    ("write_file", {"path": "src/linked.txt", "text": "x"}, "failed-no-effect", "file_not_written"),  # a hard link
    ("write_file", {"path": "src/kept.txt/under", "text": "x"}, "failed-no-effect", "file_not_written"),
    # A command that ran: its exit status, or the limit it was ended at, is the outcome.
    ("run_bash", {"command": "exit 3"}, "completed-with-error", "nonzero_exit"),
    ("run_bash", {"command": "limit"}, "ended-at-limit", "time_limit"),
    # Nobody knows what these left behind: unresolved, exactly as before.
    ("run_bash", {"command": "lost"}, "error", None),                              # the executor failed some other way
    ("write_file", {"path": "src/kept.txt", "text": "while_writing"}, "error", None),      # emptied, then no space
    ("write_file", {"path": "src/fresh/deeper/a.txt", "text": "after_a_folder"}, "error", None),   # made a folder first
    # DREAM-630 (Codex 14b): the open created the file, then the write could not go on: an empty file is there.
    ("write_file", {"path": "src/new.txt", "text": "after_creating"}, "error", None),
])
async def test_each_mission_tool_states_what_it_knows_and_nothing_more(managed, monkeypatch, name, args,
                                                                      disposition, reason):
    c, _ = managed
    workspace = c.journal.path.parent.parent / "workspace"
    (workspace / "src" / "taken").mkdir(parents=True)
    (workspace / "src" / "kept.txt").write_text("kept")
    outside = workspace.parent / "outside.txt"
    outside.write_text("someone else's")
    (workspace / "src" / "linked.txt").hardlink_to(outside)
    if name == "write_file" and args.get("text") in ("while_writing", "after_a_folder", "after_creating"):
        monkeypatch.setattr(mission_execution, "os", _Os(args["text"]))
    ran = []

    async def executor(argv, scope, **kwargs):
        ran.append(argv[-1])
        if argv[-1] == "refuse":
            raise ExecutionRefused("writable root is unavailable; create the assigned path first")
        if argv[-1] == "lost":
            raise OSError("the process could not be followed")
        return ProcessResult(143 if argv[-1] == "limit" else 3, b"boom", timed_out=argv[-1] == "limit")

    async def permission(tool, arguments):
        return arguments["command"] != "declined"

    adapter = WorkspaceTools(workspace, permission=permission, executor=executor, allowed_paths=lambda: ["src"])
    tools = {tool.name: wrap_tool(tool) for tool in adapter.tools()}
    with bind(c):
        result = await tools[name].handler(args)
    assert result["is_error"]
    receipt = c._state["recent"][-1]
    assert (receipt["disposition"], receipt.get("refusal_reason") or receipt.get("outcome_reason")) == (
        disposition, reason)
    if disposition == "error":
        assert set(c.unresolved_actions) == {receipt["id"]} and not c.actions_admitted
        return
    assert not c.unresolved_actions and c.actions_admitted
    assert outside.read_text() == "someone else's"
    if disposition in ("refused", "failed-no-effect"):
        # Nothing was written or made, and nothing was run that the executor did not refuse.
        assert sorted(p.name for p in (workspace / "src").iterdir()) == ["kept.txt", "linked.txt", "taken"]
        assert (workspace / "src" / "kept.txt").read_text() == "kept"
        assert ran == (["refuse"] if reason == "execution_refused" else [])
