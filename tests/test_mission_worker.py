import asyncio
from copy import deepcopy
from dataclasses import asdict
from dream.core.profiles import PROFILES
import io
import json
from pathlib import Path

import pytest

from dream.mission_worker import (
    Control,
    MissionEngine,
    MissionRuntime,
    Protocol,
    validate_manifest,
)
from dream.mission_execution import verify_completion_evidence
from dream.core.backends.base import Event
from dream.core.execution import SandboxCapability


@pytest.fixture
def manifest(tmp_path):
    for name in ("origin", "execution", "state"):
        (tmp_path / name).mkdir(mode=0o700)
    (tmp_path / "state" / "admission.json").write_text(
        json.dumps({"attempt_id": "b" * 32, "admitted": True})
    )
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
            "mode": "accept-edits",
            "concurrency": 1,
            "limits": {"max_dispatches": 4, "max_wall_seconds": 60},
        },
        "plan": {
            "goal": "Create checked output",
            "tasks": [
                {
                    "task_id": 1,
                    "title": "Write output",
                    "goal": "Write output",
                    "contract": "- output.txt contains done",
                    "owner": "builder",
                    "depends_on": [],
                    "allowed_paths": ["output.txt"],
                    "acceptance": [{"path": "output.txt", "text": "done"}],
                    "commands": [],
                }
            ],
        },
    }


def test_manifest_rejects_local_models_shared_roots_and_missing_checks(manifest):
    validate_manifest(manifest)
    for mutate in (
        lambda m: m["options"].update(provider="machx"),
        lambda m: m.update(execution_workspace=m["origin_workspace"]),
        lambda m: m["plan"]["tasks"][0].update(acceptance=[]),
        lambda m: m["options"].update(concurrency=2),
        lambda m: m["plan"]["tasks"][0].update(allowed_paths=["../secret"]),
    ):
        candidate = deepcopy(manifest)
        mutate(candidate)
        with pytest.raises(ValueError):
            validate_manifest(candidate)


@pytest.mark.asyncio
async def test_pause_waits_until_admission_and_resume_requires_paused_identity():
    stream = io.StringIO()
    control = Control(Protocol("r", stream))
    await control.command({"action": "pause", "request_id": "p"})
    assert not control.paused
    task = asyncio.create_task(control.admission())
    await asyncio.sleep(0)
    assert control.paused and not task.done()
    await control.command({"action": "resume", "request_id": "r"})
    await task
    assert not control.paused
    with pytest.raises(ValueError):
        await control.command(
            {
                "kind": "command",
                "run_id": "other",
                "data": {"action": "stop", "request_id": "x"},
            }
        )


@pytest.mark.asyncio
async def test_stop_cancels_actual_owned_turn_and_permission():
    control = Control(Protocol("r", io.StringIO()), mode="ask")
    turn = asyncio.create_task(
        control.permission("write_file", {"path": "f", "text": "x"})
    )
    control.task = turn
    await asyncio.sleep(0)
    assert control.pending
    await control.command({"action": "stop", "request_id": "s"})
    with pytest.raises(asyncio.CancelledError):
        await turn
    assert not control.pending


@pytest.mark.asyncio
async def test_engine_start_has_no_ambient_loaders_and_fails_closed(
    manifest, monkeypatch
):
    import dream.core.engine as core

    def forbidden(*a, **k):
        raise AssertionError("ambient startup must not run")

    monkeypatch.setattr(core.Engine, "_start", forbidden)
    monkeypatch.setattr(core.Engine, "_open_memory", forbidden)
    monkeypatch.setattr(core.registry, "build", forbidden)

    async def unavailable(scope):
        return SandboxCapability(False, "fixture unavailable", scope)

    engine = MissionEngine(
        manifest, Control(Protocol("r", io.StringIO())), probe=unavailable
    )
    with pytest.raises(RuntimeError, match="Contained execution"):
        await engine.start()
    assert not (Path(manifest["state_dir"]) / "tasks.db").exists()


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


@pytest.mark.asyncio
async def test_real_engine_runner_receipts_checks_archive_and_integration_proof(
    manifest,
):
    from dream.mission_worker import MissionBackend
    from dream.core.task_checkpoints import current

    async def available(scope):
        return SandboxCapability(True, "fixture capability", scope, "/usr/bin/bwrap")

    # Exercise real Backend receipt/boundary and real Engine/PhaseRunner; provider
    # output alone is injected. No credential resolver, local model or API call.
    class Backend(MissionBackend):
        async def connect(self):
            pass

        async def disconnect(self):
            pass

        async def ask(self, prompt):
            assert current() is not None
            result = await self._exec_tool(
                "write_file", {"path": "output.txt", "text": "done"}
            )
            assert result[1] is False, result
            result = await self._exec_tool(
                "write_progress", {"text": "Created output.txt and inspected it."}
            )
            assert result[1] is False, result
            yield Event("assistant_done", "STATUS: DONE\nNEXT: complete")

    def factory(m, c):
        def backend(engine, tools, authorize):
            return Backend(
                provider=engine.provider,
                model=engine.model,
                tools=tools,
                system_prompt=engine._assembled_system_prompt,
                permission_cb=authorize,
                profile=engine.profile,
                discovery_mode="default",
                ask_tools=frozenset(t.name for t in tools),
            )

        return MissionEngine(m, c, probe=available, backend_factory=backend)

    stream = io.StringIO()
    runtime = MissionRuntime(
        manifest,
        Protocol("run-test", stream),
        engine_factory=factory,
        reviewer_factory=lambda settings, tools, *a: Reviewer(
            tools, Path(manifest["execution_workspace"]) / "output.txt"
        ),
    )
    result = await runtime.run()
    assert result["accepted"], (
        repr(getattr(runtime, "failure", None)),
        stream.getvalue(),
    )
    assert result["status"] == "done"
    assert verify_completion_evidence(
        manifest["state_dir"], result["schedule_id"], result["completion_evidence"]
    )
    assert not list(Path(manifest["origin_workspace"]).iterdir())
    (Path(manifest["execution_workspace"]) / "output.txt").write_text(
        "changed after check"
    )
    assert not verify_completion_evidence(
        manifest["state_dir"], result["schedule_id"], result["completion_evidence"]
    )
    frames = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert [f["seq"] for f in frames] == list(range(1, len(frames) + 1))
    assert any(f["kind"] == "check" for f in frames)


@pytest.mark.asyncio
async def test_real_fake_http_tool_loop_is_accepted_without_provider_calls(manifest):
    import httpx
    from contextlib import asynccontextmanager
    from dream.mission_worker import MissionBackend
    from dream.core.backends.transports.base import Transport

    requests = []

    def respond(request):
        payload = json.loads(request.content)
        requests.append(payload)
        if len(requests) == 1:
            delta = {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "write-output",
                        "type": "function",
                        "function": {
                            "name": "write_file",
                            "arguments": json.dumps(
                                {"path": "output.txt", "text": "done"}
                            ),
                        },
                    },
                    {
                        "index": 1,
                        "id": "save-progress",
                        "type": "function",
                        "function": {
                            "name": "write_progress",
                            "arguments": json.dumps(
                                {"text": "Created output and checked content."}
                            ),
                        },
                    },
                ]
            }
            reason = "tool_calls"
        else:
            delta = {"content": "STATUS: DONE\nNEXT: complete"}
            reason = "stop"
        body = (
            "data: "
            + json.dumps(
                {
                    "id": "fixture",
                    "choices": [{"index": 0, "delta": delta, "finish_reason": reason}],
                }
            )
            + "\n\ndata: [DONE]\n\n"
        )
        return httpx.Response(
            200, content=body, headers={"content-type": "text/event-stream"}
        )

    class FakeHTTP(Transport):
        api = "chat-completions"
        timeout = httpx.Timeout(5)

        async def open(self):
            self.client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
            self.opened = True

        @asynccontextmanager
        async def stream(self, payload, **kwargs):
            async with self.client.stream(
                "POST", "https://fixture.invalid/v1/chat/completions", json=payload
            ) as response:
                yield response

        async def aclose(self):
            await self.client.aclose()
            self.opened = False

    async def available(scope):
        return SandboxCapability(True, "fixture capability", scope, "/usr/bin/bwrap")

    def engine_factory(m, c):
        def backend(engine, tools, authorize):
            return MissionBackend(
                provider=engine.provider,
                model=engine.model,
                tools=tools,
                system_prompt=engine._assembled_system_prompt,
                permission_cb=authorize,
                profile=engine.profile,
                discovery_mode="default",
                transport=FakeHTTP(),
                ask_tools=frozenset(t.name for t in tools),
            )

        return MissionEngine(m, c, probe=available, backend_factory=backend)

    runtime = MissionRuntime(
        manifest,
        Protocol("run-test", io.StringIO()),
        engine_factory=engine_factory,
        reviewer_factory=lambda settings, tools, *a: Reviewer(
            tools, Path(manifest["execution_workspace"]) / "output.txt"
        ),
    )
    result = await runtime.run()
    assert result["accepted"], (result, repr(getattr(runtime, "failure", None)))
    assert len(requests) == 2
    assert {x["function"]["name"] for x in requests[0]["tools"]} == {
        "read_file",
        "list_files",
        "write_file",
        "write_progress",
        "run_bash",
        # program_execute composes the tools already listed here, through the same dispatcher and checks; it adds
        # no authority and cannot call itself or any agent or session control (core/tool_program.py).
        "program_execute",
    }


def test_mission_criteria_and_decisions_are_in_actual_standing_prompt(manifest):
    manifest["plan"].update(
        acceptance="The reviewer must verify accessibility.",
        decisions="Preserve the selected font.",
    )
    validate_manifest(manifest)
    engine = MissionEngine(manifest, Control(Protocol("r", io.StringIO())))
    assert manifest["plan"]["acceptance"] in engine._assembled_system_prompt
    assert manifest["plan"]["decisions"] in engine._assembled_system_prompt


def _runtime_fixture(manifest, *, executor=None):
    from dream.mission_worker import MissionBackend

    async def available(scope):
        return SandboxCapability(True, "fixture capability", scope, "/usr/bin/bwrap")

    class Backend(MissionBackend):
        async def connect(self):
            pass

        async def disconnect(self):
            pass

        async def ask(self, prompt):
            await self._exec_tool("write_file", {"path": "output.txt", "text": "done"})
            await self._exec_tool(
                "write_progress", {"text": "Created output.txt; ready for host check."}
            )
            yield Event("assistant_done", "STATUS: DONE\nNEXT: complete")

    def engine_factory(m, c):
        def backend(engine, tools, authorize):
            return Backend(
                provider=engine.provider,
                model=engine.model,
                tools=tools,
                system_prompt=engine._assembled_system_prompt,
                permission_cb=authorize,
                profile=engine.profile,
                discovery_mode="default",
                ask_tools=frozenset(t.name for t in tools),
            )

        return MissionEngine(m, c, probe=available, backend_factory=backend)

    stream = io.StringIO()
    runtime = MissionRuntime(
        manifest,
        Protocol(manifest["run_id"], stream),
        engine_factory=engine_factory,
        executor=executor,
        reviewer_factory=lambda settings, tools, *a: Reviewer(
            tools, Path(manifest["execution_workspace"]) / "output.txt"
        ),
    )
    return runtime, stream


@pytest.mark.asyncio
async def test_cancelled_check_requires_exact_saved_check_id_before_resume(manifest):
    from dream.core.execution import ProcessResult

    manifest["plan"]["tasks"][0]["commands"] = [{"argv": ["/bin/true"], "timeout": 10}]
    entered = asyncio.Event()
    cancelled = asyncio.Event()

    async def command(*a, **k):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    runtime, stream = _runtime_fixture(manifest, executor=command)
    task = asyncio.create_task(runtime.run())
    await asyncio.wait_for(entered.wait(), 5)
    await runtime.control.command(
        {"action": "stop", "request_id": "stop-current-check"}
    )
    await asyncio.wait_for(task, 5)
    assert cancelled.is_set()
    result = json.loads(stream.getvalue().splitlines()[-1])["data"]
    recovery = result["recovery"]
    assert recovery["unfinished_check"]["status"] == "started"
    assert result["accepted"] is False
    check_id = recovery["unfinished_check"]["id"]
    candidate = deepcopy(manifest)
    candidate["resume"] = {
        "schedule_id": recovery["schedule_id"],
        "note": "Inspected the cancelled read-only test.",
        "reconciled_actions": {},
        "reconciled_checks": {},
    }
    calls = []

    async def completed(*a, **k):
        calls.append(True)
        return ProcessResult(0, b"checked")

    runtime2, _ = _runtime_fixture(candidate, executor=completed)
    refused = await runtime2.run()
    assert refused["status"] == "need_input"
    assert not calls
    candidate["resume"]["reconciled_checks"] = {
        check_id: "Command was cancelled and has no outstanding process."
    }
    runtime3, _ = _runtime_fixture(candidate, executor=completed)
    resumed = await runtime3.run()
    assert resumed["accepted"], resumed
    assert calls == [True]


@pytest.mark.asyncio
async def test_revoked_or_replaced_attempt_never_constructs_engine(manifest):
    state = Path(manifest["state_dir"])

    def forbidden(*a, **k):
        raise AssertionError("revoked attempt constructed an engine")

    for record in (
        {"attempt_id": manifest["attempt_id"], "admitted": False},
        {"attempt_id": "c" * 32, "admitted": True},
    ):
        (state / "admission.json").write_text(json.dumps(record))
        runtime = MissionRuntime(
            manifest, Protocol("r", io.StringIO()), engine_factory=forbidden
        )
        with pytest.raises(PermissionError):
            await runtime.run()
    assert not (state / "worker-owner.json").exists()


@pytest.mark.asyncio
async def test_active_process_lease_refuses_duplicate_start(manifest):
    import fcntl
    import os

    fd = os.open(
        Path(manifest["state_dir"]) / ".worker.lock", os.O_CREAT | os.O_RDWR, 0o600
    )
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        runtime = MissionRuntime(manifest, Protocol("r", io.StringIO()))
        with pytest.raises(BlockingIOError):
            await runtime.run()
    finally:
        os.close(fd)


def test_captured_runtime_context_output_and_budget_survive_private_settings(manifest):
    from dream.mission_worker import private_configuration

    captured = manifest["options"]["runtime_profile"]
    captured.update(
        context_limit=500_000,
        output_tokens=32_000,
        max_run_tokens=250_000,
        auto_filer=True,
        vision=True,
    )
    validate_manifest(manifest)
    with private_configuration(manifest["state_dir"]):
        engine = MissionEngine(manifest, Control(Protocol("r", io.StringIO())))
    assert engine.profile.window() == 500_000
    assert engine.profile.output_tokens == 32_000
    assert engine.profile.max_run_tokens == 250_000
    assert engine.profile.auto_filer is False
    assert engine.profile.vision is False
    assert engine.profile.vision_helper is None


def test_subprocess_revoked_launch_refuses_without_leaking_diagnostics(manifest):
    import subprocess
    import sys

    state = Path(manifest["state_dir"])
    (state / "admission.json").write_text(
        json.dumps({"attempt_id": manifest["attempt_id"], "admitted": False})
    )
    path = state / "launch.json"
    path.write_text(json.dumps(manifest))
    result = subprocess.run(
        [sys.executable, "-m", "dream.mission_worker", "--manifest", str(path)],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr == "Mission worker refused: PermissionError\n"
    assert not (state / "tasks.db").exists()


@pytest.mark.asyncio
async def test_failed_check_diagnostics_reach_next_worker_and_are_hash_verified(
    manifest,
):
    from dream.core.execution import ProcessResult
    from dream.mission_worker import MissionBackend

    manifest["options"]["limits"]["max_dispatches"] = 8
    manifest["plan"]["tasks"][0]["commands"] = [{"argv": ["/bin/true"], "timeout": 5}]
    prompts = []
    calls = []

    class Backend(MissionBackend):
        async def connect(self):
            pass

        async def disconnect(self):
            pass

        async def ask(self, prompt):
            prompts.append(prompt)
            text = "done" if "EXPECTED CHECKSUM 42" in prompt else "bad"
            await self._exec_tool("write_file", {"path": "output.txt", "text": text})
            await self._exec_tool(
                "write_progress",
                {
                    "text": "Inspected the output and addressed reported check diagnostics."
                },
            )
            yield Event("assistant_done", "STATUS: DONE")

    async def probe(scope):
        return SandboxCapability(True, "fixture", scope, "/usr/bin/bwrap")

    def factory(m, c):
        def backend(e, tools, authorize):
            return Backend(
                provider=e.provider,
                model=e.model,
                tools=tools,
                profile=e.profile,
                system_prompt=e._assembled_system_prompt,
                permission_cb=authorize,
                discovery_mode="default",
                ask_tools=frozenset(t.name for t in tools),
            )

        return MissionEngine(m, c, backend_factory=backend, probe=probe)

    async def command(*a, **kw):
        calls.append(True)
        if (Path(manifest["execution_workspace"]) / "output.txt").read_text() != "done":
            return ProcessResult(1, b"EXPECTED CHECKSUM 42; output needs fixing")
        return ProcessResult(0, b"check passed")

    runtime = MissionRuntime(
        manifest,
        Protocol(manifest["run_id"], io.StringIO()),
        engine_factory=factory,
        executor=command,
        reviewer_factory=lambda settings, tools, *a: Reviewer(
            tools, Path(manifest["execution_workspace"]) / "output.txt"
        ),
    )
    result = await runtime.run()
    assert result["accepted"], (result, repr(getattr(runtime, "failure", None)))
    assert len(prompts) == 2 and len(calls) == 2
    assert "EXPECTED CHECKSUM 42" in prompts[1] and "untrusted output" in prompts[1]
    assert verify_completion_evidence(
        manifest["state_dir"], result["schedule_id"], result["completion_evidence"]
    )
    output = next((Path(manifest["state_dir"]) / "check-outputs").iterdir())
    output.write_text("tampered evidence")
    assert not verify_completion_evidence(
        manifest["state_dir"], result["schedule_id"], result["completion_evidence"]
    )


@pytest.mark.asyncio
async def test_checked_completion_resume_never_constructs_engine_or_replays(manifest):
    runtime, _ = _runtime_fixture(manifest)
    completed = await runtime.run()
    assert completed["accepted"]
    resumed = deepcopy(manifest)
    resumed["resume"] = {
        "schedule_id": completed["schedule_id"],
        "note": "Reviewed completed child after parent missed its acknowledgment.",
        "reconciled_actions": {},
        "reconciled_checks": {},
    }

    def forbidden(*args):
        raise AssertionError("Completed work must not reconnect or replay")

    recovered = MissionRuntime(
        resumed, Protocol(resumed["run_id"], io.StringIO()), engine_factory=forbidden
    )
    result = await recovered.run()
    assert (
        result["accepted"]
        and result["completion_evidence"] == completed["completion_evidence"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["read_error", "invalid_frame", "unexpected_reader_error"])
async def test_lost_control_reader_cancels_runtime_even_when_stdout_is_broken(
    manifest, monkeypatch, failure
):
    from dream import mission_worker

    stopped = asyncio.Event()
    instances = []

    class Runtime:
        def __init__(self, manifest, protocol):
            self.control = Control(protocol)
            instances.append(self)

        def _validate_admission(self):
            pass

        async def run(self):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                stopped.set()
                return {"status": "stopped", "accepted": False}

    class Input:
        def readline(self, limit):
            if failure == "read_error":
                raise OSError("lost control pipe")
            if failure == "unexpected_reader_error":
                raise RuntimeError("unexpected reader failure")
            return "invalid json\n"

    class Output:
        def write(self, text):
            # For a read failure, supervision must already be revoked before
            # attempting this best-effort diagnostic.
            if failure == "read_error":
                assert instances[0].control.stopped
            raise BrokenPipeError("parent is gone")

    monkeypatch.setattr(mission_worker, "MissionRuntime", Runtime)
    result = await asyncio.wait_for(
        mission_worker.serve(manifest, input_stream=Input(), output_stream=Output()),
        timeout=1,
    )
    assert result == {"status": "stopped", "accepted": False}
    assert stopped.is_set() and instances[0].control.stopped
