"""Model-free RPC and real containment qualification for DREAM-410."""
import asyncio
import contextvars
import json
import socket
import time
import uuid
from pathlib import Path

import pytest

from dream.core import execution as ex
from dream.core import tool_program_runner as runner


@pytest.mark.asyncio
async def test_rejects_oversize_code_before_launch(tmp_path, monkeypatch):
    async def forbidden(*a, **kw):
        pytest.fail("invalid code launched")
    monkeypatch.setattr(runner, "run_contained", forbidden)
    result = await runner.run_program("x" * 65537, forbidden, ex.ExecutionScope(tmp_path))
    assert result["status"] == "failed"
    assert "code" in result["error"]


@pytest.mark.asyncio
async def test_sandbox_unavailable_is_explicit_no_dispatch(tmp_path, monkeypatch):
    async def unavailable(*a, **kw):
        raise ex.ExecutionUnavailable("fixture unavailable")
    async def forbidden(*a):
        pytest.fail("dispatched without worker")
    monkeypatch.setattr(runner, "run_contained", unavailable)
    result = await runner.run_program("text(1)", forbidden, ex.ExecutionScope(tmp_path))
    assert result["status"] == "unavailable"


def fake_transport(monkeypatch, frames, *, hold=False):
    async def contained(argv, scope, **kwargs):
        assert scope.network is False and scope.private_network and not scope.read_roots
        assert kwargs["timeout"] is None
        reader = asyncio.StreamReader()
        for frame in frames:
            reader.feed_data(json.dumps(frame).encode() + b"\n")
        if not hold:
            reader.feed_eof()
        class Writer:
            def write(self, data):
                pass
            async def drain(self):
                pass
            def close(self):
                pass
        await kwargs["on_session"](reader, Writer())
        return ex.ProcessResult(0, b"")
    monkeypatch.setattr(runner, "run_contained", contained)


@pytest.mark.asyncio
async def test_parallel_siblings_retained_after_failure_and_inherit_context(tmp_path, monkeypatch):
    marker = contextvars.ContextVar("runner_test", default="missing")
    marker.set("caller")
    started = set()
    both = asyncio.Event()
    async def dispatch(name, args):
        assert marker.get() == "caller"
        started.add(name)
        if len(started) == 2:
            both.set()
        await asyncio.wait_for(both.wait(), 1)
        return {"name": name}
    fake_transport(monkeypatch, [
        {"kind": "call", "id": "1", "name": "a", "args": {}},
        {"kind": "call", "id": "2", "name": "b", "args": {}},
        {"kind": "error", "error": "JS failed"},
    ])
    result = await runner.run_program("throw Error('JS failed')", dispatch, ex.ExecutionScope(tmp_path))
    assert result["status"] == "failed"
    assert [x["status"] for x in result["calls"]] == ["completed", "completed"]


@pytest.mark.asyncio
async def test_stop_preserves_output_and_marks_inflight_unknown(tmp_path, monkeypatch):
    entered = asyncio.Event()
    async def dispatch(*a):
        entered.set()
        await asyncio.Event().wait()
    fake_transport(monkeypatch, [
        {"kind": "text", "value": "partial"},
        {"kind": "call", "id": "1", "name": "slow", "args": {}},
    ], hold=True)
    task = asyncio.create_task(runner.run_program("", dispatch, ex.ExecutionScope(tmp_path)))
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    result = await task
    assert result["status"] == "stopped" and result["output"] == ["partial"]
    assert result["calls"][0]["status"] == "unknown"


@pytest.mark.asyncio
async def test_real_contained_parallel_rpc_and_no_ambient_access(tmp_path):
    await real_prerequisites(tmp_path)
    names = set()
    both = asyncio.Event()
    async def dispatch(name, args):
        names.add(name)
        if len(names) == 2:
            both.set()
        await asyncio.wait_for(both.wait(), 2)
        return args["n"] * 2
    result = await runner.run_program('''
      text([typeof process, typeof require, typeof fetch,
            typeof Atomics, typeof SharedArrayBuffer, typeof FinalizationRegistry]);
      const values = await Promise.all([
        tools.call("one", {n: 2}), tools.call("two", {n: 3})]);
      emit(values);
    ''', dispatch, ex.ExecutionScope(tmp_path))
    assert result["status"] == "completed", result
    assert result["output"] == [["undefined"] * 6, [4, 6]]


@pytest.mark.asyncio
async def test_streaming_owned_callback_failure_reaps_worker(tmp_path):
    if not ex._trusted_system_file(Path(ex._SUPERVISOR_PYTHON)):
        pytest.skip("trusted system supervisor unavailable")
    async def session(reader, writer):
        assert await reader.readline() == b"ready\n"
        raise ValueError("bad frame")
    with pytest.raises(ValueError, match="bad frame"):
        await ex.run_owned([ex._SUPERVISOR_PYTHON, "-I", "-c",
                            "import time; print('ready',flush=True); time.sleep(30)"],
                           cwd=tmp_path, env=ex.minimal_environment(), timeout=None,
                           on_session=session)


async def real_prerequisites(tmp_path):
    capability = await ex.probe_sandbox(ex.ExecutionScope(tmp_path, private_network=True))
    if not capability.available:
        pytest.skip("real containment prerequisite: " + capability.reason)
    if runner._node_runtime() is None:
        pytest.skip("installed Node runtime unavailable")


@pytest.mark.asyncio
@pytest.mark.parametrize("frames,error", [
    ([{"kind": "text", "value": "x" * 100}], "output"),
    ([{"kind": "call", "id": "x", "name": "ok", "args": []}], "tool call"),
    ([{"kind": "wrong"}], "unknown RPC"),
])
async def test_protocol_and_output_quotas(tmp_path, monkeypatch, frames, error):
    fake_transport(monkeypatch, frames)
    async def forbidden(*a):
        pytest.fail("malformed input dispatched")
    result = await runner.run_program("", forbidden, ex.ExecutionScope(tmp_path),
                                      limits=runner.ProgramLimits(output_bytes=16))
    assert result["status"] == "failed" and error in result["error"]


@pytest.mark.asyncio
async def test_real_waiting_for_tool_does_not_spend_cpu_budget(tmp_path):
    await real_prerequisites(tmp_path)
    async def dispatch(*a):
        await asyncio.sleep(1.3)
        return "done"
    result = await runner.run_program('text(await tools.call("slow", {}))', dispatch,
                                      ex.ExecutionScope(tmp_path),
                                      limits=runner.ProgramLimits(cpu_seconds=1))
    assert result["status"] == "completed", result
    assert result["output"] == ["done"]


@pytest.mark.asyncio
async def test_real_cpu_quota_and_code_error_preserve_partial_output(tmp_path):
    await real_prerequisites(tmp_path)
    async def dispatch(*a):
        return None
    failed = await runner.run_program('text("before"); throw Error("fixture failed")',
                                     dispatch, ex.ExecutionScope(tmp_path))
    assert failed["status"] == "failed" and failed["output"] == ["before"]
    async with asyncio.timeout(5):
        result = await runner.run_program('while(true) {}', dispatch, ex.ExecutionScope(tmp_path),
                                          limits=runner.ProgramLimits(cpu_seconds=1))
    assert result["status"] == "failed", result


@pytest.mark.asyncio
async def test_real_error_keeps_sibling_results(tmp_path):
    await real_prerequisites(tmp_path)
    async def dispatch(name, args):
        if name == "fail":
            raise RuntimeError("fixture refusal")
        await asyncio.sleep(.1)
        return "sibling completed"
    result = await runner.run_program('''
      await Promise.all([tools.call("fail", {}), tools.call("sibling", {})]);
    ''', dispatch, ex.ExecutionScope(tmp_path))
    assert result["status"] == "failed", result
    assert [x["status"] for x in result["calls"]] == ["failed", "completed"]


@pytest.mark.asyncio
async def test_real_worker_mounts_no_caller_project_or_environment(tmp_path, monkeypatch):
    await real_prerequisites(tmp_path)
    marker = tmp_path / "private-fixture"
    marker.write_text("fixture content")
    monkeypatch.setenv("DREAM_PROGRAM_TEST_SECRET", "private-fixture-value")
    # Trusted diagnostic bootstrap tests the OS boundary independently of VM APIs.
    bootstrap = """
      const fs = require('node:fs');
      process.stdin.once('data', () => {
        const value = [fs.existsSync(MARKER), process.env.DREAM_PROGRAM_TEST_SECRET || null];
        console.log(JSON.stringify({kind:'text', value}));
        console.log(JSON.stringify({kind:'done'}));
        process.stdin.destroy();
      });
    """.replace("MARKER", json.dumps(str(marker)))
    monkeypatch.setattr(runner, "_NODE_WORKER", bootstrap)
    async def dispatch(*a):
        pytest.fail("diagnostic bootstrap dispatched")
    result = await runner.run_program("", dispatch, ex.ExecutionScope(tmp_path))
    assert result["status"] == "completed", result
    assert result["output"] == [[False, None]]


@pytest.mark.asyncio
async def test_real_stop_cancels_callback_and_keeps_output(tmp_path):
    await real_prerequisites(tmp_path)
    started, cancelled = asyncio.Event(), asyncio.Event()
    async def dispatch(*a):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
    task = asyncio.create_task(runner.run_program('text("partial"); await tools.call("slow", {})',
                                                  dispatch, ex.ExecutionScope(tmp_path)))
    await asyncio.wait_for(started.wait(), 3)
    task.cancel()
    result = await asyncio.wait_for(task, 3)
    assert cancelled.is_set()
    assert result["status"] == "stopped" and result["output"] == ["partial"]
    assert result["calls"][0]["status"] == "unknown"


@pytest.mark.asyncio
async def test_real_worker_cannot_reconnect_socketpair_to_host_abstract_socket(tmp_path, monkeypatch):
    await real_prerequisites(tmp_path)
    address = "\0dream410-test-" + uuid.uuid4().hex
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as listener:
        listener.bind(address)
        listener.setblocking(False)
        # Replace only the trusted diagnostic payload, retaining run_program's
        # actual scope, run_contained and seccomp. No unrelated socket is touched.
        diagnostic = '''
import json, socket, sys
sys.stdin.readline()
a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
try:
    a.connect(ADDRESS)
    a.send(b"owned-fixture-probe")
    delivered = True
except OSError:
    delivered = False
finally:
    a.close()
    b.close()
print(json.dumps({"kind": "text", "value": delivered}), flush=True)
print(json.dumps({"kind": "done"}), flush=True)
'''.replace("ADDRESS", repr(address))
        monkeypatch.setattr(runner, "_LIMIT_WRAPPER", diagnostic)
        async def dispatch(*a):
            pytest.fail("diagnostic dispatched a tool")
        result = await runner.run_program("", dispatch, ex.ExecutionScope(tmp_path))
        assert result["status"] == "completed", result
        assert result["output"] == [False], "contained socketpair reached the host namespace"
        with pytest.raises(BlockingIOError):
            listener.recv(1024)


def test_private_network_does_not_change_existing_proxy_scopes(tmp_path):
    assert ex.ExecutionScope(tmp_path).private_network is False
    assert ex.ExecutionScope(tmp_path, network=True).private_network is False
    with pytest.raises(ValueError, match="network proxy"):
        ex.ExecutionScope(tmp_path, network=True, private_network=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [
    'text("before"); await new Promise(() => {})',
    '''
      globalThis.__dreamPending = () => 1;
      Object.defineProperty(Map.prototype, 'size', {get() {return 1}});
      text("before"); await new Promise(() => {});
    ''',
])
async def test_real_unresolvable_await_fails_without_waiting_for_idle_budget(tmp_path, code):
    await real_prerequisites(tmp_path)
    async def dispatch(*a):
        pytest.fail("unresolvable program dispatched a tool")
    started = time.monotonic()
    result = await runner.run_program(code, dispatch, ex.ExecutionScope(tmp_path))
    assert time.monotonic() - started < 3
    assert result["status"] == "failed", result
    assert "unresolvable await" in result["error"]
    assert result["output"] == ["before"]
