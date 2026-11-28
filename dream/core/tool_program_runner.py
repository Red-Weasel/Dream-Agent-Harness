"""Contained JavaScript orchestration; every tool call crosses a trusted callback.

The VM is a convenience API, not the security boundary. Bubblewrap and the owned
subreaper remain mandatory. No project roots, caller environment or credentials
are mounted. Dispatch is supplied by the harness and must enforce its own policy.
"""
from __future__ import annotations

import asyncio
import json
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

from .execution import (
    ExecutionRefused, ExecutionScope, ExecutionUnavailable, _SUPERVISOR_PYTHON,
    run_contained,
)


@dataclass(frozen=True)
class ProgramLimits:
    code_bytes: int = 64 * 1024
    output_bytes: int = 64 * 1024
    frame_bytes: int = 4 * 1024 * 1024
    calls: int = 64
    cpu_seconds: int = 10
    memory_bytes: int = 1024 * 1024 * 1024

    def __post_init__(self) -> None:
        if any(type(v) is not int or v <= 0 for v in vars(self).values()):
            raise ValueError("program quotas must be positive integers")


class ProgramProtocolError(ValueError):
    pass


def _node_runtime() -> str | None:
    # No PATH lookup into a writable project. These paths are already mounted by
    # containment; even the executable itself never runs outside that boundary.
    for raw in ("/usr/bin/node", "/usr/local/bin/node", "/bin/node"):
        path = Path(raw)
        if path.is_file() and path.resolve().is_relative_to("/usr"):
            return str(path.resolve())
    return None


def _encode(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode()


async def run_program(
    code: str,
    dispatch: Callable[[str, dict], Awaitable[Any]],
    scope: ExecutionScope,
    *,
    limits: ProgramLimits = ProgramLimits(),
) -> dict:
    """Return bounded partial output and child outcomes, including after Stop.

    Already dispatched siblings settle after a JavaScript error; they are never
    replayed. Cancellation asks the trusted callbacks to cancel, preserving an
    unknown outcome for any interrupted call whose side effects cannot be proven.
    CPU limits measure worker CPU, not time awaiting a frontier tool or approval.
    """
    result = {"status": "unknown", "output": [], "logs": [], "error": None, "calls": []}
    tasks: list[asyncio.Task] = []
    seen: set[str] = set()
    output_size = 0
    terminal = False

    async def settle(cancel=False):
        if cancel:
            for task in tasks:
                if not task.done():
                    task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    try:
        if not isinstance(code, str) or len(code.encode("utf-8")) > limits.code_bytes:
            raise ProgramProtocolError("program code exceeds the code limit or is not a string")
        scope.validate()
        node = _node_runtime()
        if node is None:
            raise ExecutionUnavailable("installed Node runtime unavailable; worker was not run")

        async def session(reader, writer):
            nonlocal output_size, terminal
            write_lock = asyncio.Lock()

            async def send(value):
                payload = _encode(value)
                if len(payload) > limits.frame_bytes:
                    raise ProgramProtocolError("RPC response exceeds frame limit")
                async with write_lock:
                    writer.write(payload + b"\n")
                    await writer.drain()

            async def child(frame, record):
                try:
                    value = await dispatch(frame["name"], frame["args"])
                    payload = {"id": frame["id"], "ok": True, "value": value}
                    if len(_encode(payload)) > limits.frame_bytes:
                        raise ProgramProtocolError("tool result exceeds RPC frame limit")
                    record.update(status="completed", result=value)
                except asyncio.CancelledError:
                    record.update(status="unknown", error="interrupted; side effects may have occurred")
                    raise
                except Exception as exc:
                    detail = str(exc)[:2000]
                    record.update(status="failed", error=detail)
                    payload = {"id": frame["id"], "ok": False, "error": detail}
                try:
                    if not terminal:
                        await send(payload)
                except (BrokenPipeError, ConnectionResetError):
                    pass  # the recorded result survives a failed worker

            await send({"code": code, "frame_bytes": limits.frame_bytes,
                        "output_bytes": limits.output_bytes,
                        "calls": limits.calls, "step_ms": limits.cpu_seconds * 1000})
            buffer = bytearray()
            reading = asyncio.create_task(reader.read(65536))
            idle_since = time.monotonic()
            try:
                while True:
                    done, _ = await asyncio.wait({reading}, timeout=.1)
                    if any(not task.done() for task in tasks):
                        idle_since = time.monotonic()
                    elif time.monotonic() - idle_since > limits.cpu_seconds:
                        raise ProgramProtocolError("program active/idle budget exhausted")
                    if not done:
                        continue
                    chunk = reading.result()
                    if not chunk:
                        if buffer:
                            raise ProgramProtocolError("incomplete RPC frame")
                        break
                    buffer.extend(chunk)
                    while b"\n" in buffer:
                        raw, _, rest = buffer.partition(b"\n")
                        buffer = bytearray(rest)
                        if len(raw) > limits.frame_bytes:
                            raise ProgramProtocolError("RPC frame exceeds limit")
                        try:
                            frame = json.loads(raw, parse_constant=_invalid_constant)
                        except (ValueError, RecursionError) as exc:
                            raise ProgramProtocolError("invalid RPC JSON") from exc
                        if not isinstance(frame, dict):
                            raise ProgramProtocolError("RPC frame must be an object")
                        kind = frame.get("kind")
                        if terminal:
                            raise ProgramProtocolError("RPC after terminal outcome")
                        if kind == "call":
                            call_id, name, args = frame.get("id"), frame.get("name"), frame.get("args")
                            if (not isinstance(call_id, str) or not call_id or len(call_id) > 64
                                    or call_id in seen or len(seen) >= limits.calls
                                    or not isinstance(name, str) or not name or len(name) > 256
                                    or not isinstance(args, dict)):
                                raise ProgramProtocolError("invalid or excess tool call")
                            seen.add(call_id)
                            record = {"id": call_id, "name": name, "status": "running"}
                            result["calls"].append(record)
                            tasks.append(asyncio.create_task(child(frame, record)))
                        elif kind in {"text", "log"}:
                            value = frame.get("value")
                            output_size += len(_encode(value))
                            if output_size > limits.output_bytes:
                                raise ProgramProtocolError("program output exceeds limit")
                            result["logs" if kind == "log" else "output"].append(value)
                        elif kind in {"done", "error"}:
                            terminal = True
                            result["status"] = "completed" if kind == "done" else "failed"
                            if kind == "error":
                                result["error"] = str(frame.get("error", "JavaScript failed"))[:2000]
                        else:
                            raise ProgramProtocolError("unknown RPC event")
                    if len(buffer) > limits.frame_bytes:
                        raise ProgramProtocolError("RPC frame exceeds limit")
                    if terminal:
                        break
                    reading = asyncio.create_task(reader.read(65536))
            finally:
                if not reading.done():
                    reading.cancel()
                await asyncio.gather(reading, return_exceptions=True)
            await settle()

        with tempfile.TemporaryDirectory(prefix="dream-tool-program-") as directory:
            private_scope = ExecutionScope(Path(directory), expires_at=scope.expires_at,
                                           write_roots=(), private_network=True)
            process = await run_contained(
                [_SUPERVISOR_PYTHON, "-I", "-c", _LIMIT_WRAPPER,
                 str(limits.cpu_seconds), str(limits.memory_bytes), node, _NODE_WORKER],
                private_scope, timeout=None, max_output=4096, on_session=session,
            )
        if process.timed_out:
            result.update(status="stopped", error="execution scope expired; owned worker reaped")
            await settle(cancel=True)
        elif process.returncode != 0:
            result.update(status="failed", error="contained worker failed or exceeded CPU/memory quota: "
                          + process.output.decode("utf-8", "replace")[-2000:])
        elif not terminal:
            result.update(status="unknown", error="worker exited without a terminal outcome")
    except asyncio.CancelledError:
        result.update(status="stopped", error="stopped; owned worker reaped")
        await settle(cancel=True)
    except ExecutionUnavailable as exc:
        result.update(status="unavailable", error=str(exc)[:2000])
    except (ExecutionRefused, ProgramProtocolError, OSError, ValueError) as exc:
        result.update(status="failed", error=str(exc)[:2000])
        # Ordinary code/protocol failure never discards already-issued siblings.
        await settle()
    return result


def _invalid_constant(value):
    raise ValueError("non-finite JSON number: " + value)


_LIMIT_WRAPPER = r'''
import os, resource, sys
cpu, memory = int(sys.argv[1]), int(sys.argv[2])
resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu + 1))
resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
resource.setrlimit(resource.RLIMIT_FSIZE, (1024 * 1024, 1024 * 1024))
resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
os.execv(sys.argv[3], [sys.argv[3], '--jitless', '--max-old-space-size=128', '-e', sys.argv[4]])
'''

# Only JSON strings cross into the VM. No host function/object is exposed to
# program code (including exception objects). OS containment remains mandatory.
_NODE_WORKER = r'''
const vm = require('node:vm');
const readline = require('node:readline');
const input = readline.createInterface({input: process.stdin, crlfDelay: Infinity});
let ctx, config, finished = false;
function frame(value) { process.stdout.write(JSON.stringify(value) + '\n'); }
function run(source) { return vm.runInContext(source, ctx, {timeout: config.step_ms}); }
function flush() {
  const frames = JSON.parse(run('__dreamDrain()'));
  for (const raw of frames) {
    if (Buffer.byteLength(raw) > config.frame_bytes) throw Error('RPC frame exceeds limit');
    const value = JSON.parse(raw);
    frame(value);
    if (value.kind === 'done' || value.kind === 'error') finished = true;
  }
  // afterEvaluate drained every VM microtask. Only an outstanding tools.call
  // can supply another event: this context exposes no timers or host callbacks.
  if (!finished && run('__dreamPending()') === 0) {
    frame({kind:'error', error:'unresolvable await: no tool call remains pending'});
    finished = true;
  }
  if (finished) input.close();
}
input.on('line', line => {
  try {
    if (!config) {
      config = JSON.parse(line);
      ctx = vm.createContext(Object.create(null), {
        codeGeneration: {strings: false, wasm: false}, microtaskMode: 'afterEvaluate'
      });
      run(`(() => {
        // tools.call is the sole supported external async event source. Promise
        // composition remains available; timer/GC-driven intrinsics do not.
        for (const name of ['Atomics', 'SharedArrayBuffer', 'FinalizationRegistry']) {
          Object.defineProperty(globalThis, name, {
            value:undefined, writable:false, configurable:false
          });
        }
        const stringify = JSON.stringify.bind(JSON), parse = JSON.parse.bind(JSON);
        const queue = [], pending = new Map(); let next = 0, output = 0;
        const mapSize = Object.getOwnPropertyDescriptor(Map.prototype, 'size').get;
        const apply = Reflect.apply;
        Object.defineProperty(globalThis, '__dreamPending', {
          value: () => apply(mapSize, pending, []), writable:false, configurable:false
        });
        const push = value => {
          const raw = stringify(value);
          if (raw.length > ${config.frame_bytes}) throw Error('RPC frame exceeds limit');
          queue.push(raw);
        };
        const display = (kind, value) => {
          const safe = value === undefined ? null : value;
          output += stringify(safe).length;
          if (output > ${config.output_bytes}) throw Error('program output exceeds limit');
          push({kind, value:safe});
        };
        globalThis.tools = Object.freeze({call(name, args = {}) {
          if (++next > ${config.calls}) throw Error('tool call limit exceeded');
          const id = String(next);
          return new Promise((resolve, reject) => {
            pending.set(id, {resolve, reject}); push({kind:'call', id, name, args});
          });
        }});
        globalThis.text = value => display('text', value);
        globalThis.emit = globalThis.text;
        globalThis.console = Object.freeze({log: (...args) => display('log', args.map(
          x => typeof x === 'string' ? x : stringify(x)).join(' '))});
        globalThis.__dreamDrain = () => stringify(queue.splice(0));
        globalThis.__dreamReply = raw => {
          const data = parse(raw), item = pending.get(data.id);
          if (!item) throw Error('unexpected RPC response');
          pending.delete(data.id);
          if (data.ok) item.resolve(data.value); else item.reject(new Error(data.error));
        };
        globalThis.__dreamFinish = error => push(error === null ? {kind:'done'} :
          {kind:'error', error:String(error).slice(0,2000)});
      })()`);
      run('(async () => {\n' + config.code + '\n})().then(() => __dreamFinish(null), error => __dreamFinish(String(error)))');
    } else {
      if (Buffer.byteLength(line) > config.frame_bytes) throw Error('RPC frame exceeds limit');
      run('__dreamReply(' + JSON.stringify(line) + ')');
    }
    flush();
  } catch (error) {
    frame({kind:'error', error:String(error).slice(0,2000)});
    finished = true; input.close();
  }
});
input.on('close', () => { process.stdin.destroy(); });
'''
