"""Session-owned, single-use orchestration over the existing authorized dispatcher.

This layer never executes generated source itself and never grants tool authority.
The Engine supplies its exact session-bound dispatcher and a trusted read-only
classifier; the isolated runner receives only a bounded call bridge.
"""
from __future__ import annotations

import asyncio
import json
import re
import uuid
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Awaitable, Callable

MAX_CALLS = 64
MAX_CONCURRENCY = 4
MAX_TOOLS = 32
MAX_OUTPUT_BYTES = 65536
MAX_CODE_BYTES = 65536
MAX_ARGUMENT_BYTES = 1024 * 1024
CURRENT_INVOCATION: ContextVar[str | None] = ContextVar('dream_program_invocation', default=None)
MAX_RESULT_BYTES = 4 * 1024 * 1024
# The runner's 4 MiB frame also contains the response kind, bounded call ID and
# framing fields. Keep their allocation separate from the child result budget.
_RESULT_ENVELOPE_RESERVE = 4096
_NAME = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.:-]{0,255}\Z')
_BLOCKED = frozenset({'program_execute', 'run_script', 'tool_call', 'tool_schema',
                      'task', 'delegate', 'delegate_local',
                      'cron_create', 'cron_delete', 'schedule_wakeup'})


def blocked_tool(name: str) -> bool:
    """Also reject namespaced aliases of wrappers and session lifecycle controls."""
    leaf = re.split(r'__|[.:/]', name)[-1]
    return leaf in _BLOCKED or leaf.startswith(('agent_', 'session_', 'bot_'))


def validate_request(args: Any) -> tuple[str, frozenset[str], int, int]:
    if not isinstance(args, dict) or set(args) - {'code', 'tools', 'max_calls', 'concurrency'}:
        raise ValueError('Unknown program arguments; only code, tools, max_calls and concurrency are allowed.')
    code = args.get('code')
    if not isinstance(code, str) or not code.strip() or len(code.encode('utf-8')) > MAX_CODE_BYTES:
        raise ValueError('code must be nonempty text of at most 65536 UTF-8 bytes.')
    names = args.get('tools')
    if (not isinstance(names, list) or not 1 <= len(names) <= MAX_TOOLS
            or any(not isinstance(name, str) or not _NAME.fullmatch(name) for name in names)):
        raise ValueError('tools must list 1–32 exact tool names; wildcards are not allowed.')
    if len(set(names)) != len(names) or any(blocked_tool(name) for name in names):
        raise ValueError('tools must be unique; recursive wrappers and agent/session controls are unavailable.')
    max_calls, concurrency = args.get('max_calls', MAX_CALLS), args.get('concurrency', 1)
    if type(max_calls) is not int or not 1 <= max_calls <= MAX_CALLS:
        raise ValueError('max_calls must be an integer between 1 and 64.')
    if type(concurrency) is not int or not 1 <= concurrency <= MAX_CONCURRENCY:
        raise ValueError('concurrency must be an integer between 1 and 4.')
    return code, frozenset(names), max_calls, concurrency


def _error(message: str) -> dict[str, Any]:
    return {'is_error': True, 'content': [{'type': 'text', 'text': message}]}


def _bounded_text(value: str, limit: int) -> str:
    return value.encode('utf-8', errors='replace')[:limit].decode('utf-8', errors='ignore')


def _result_fits(value: dict) -> bool:
    """Match the runner's ASCII JSON wire encoding, reserving envelope space."""
    size = 0
    encoder = json.JSONEncoder(ensure_ascii=True, allow_nan=False, separators=(',', ':'))
    for chunk in encoder.iterencode(value):
        # ASCII wire characters are exactly one byte, including the escapes
        # generated for non-ASCII text. No complete serialized copy is retained.
        size += len(chunk)
        if size > MAX_RESULT_BYTES - _RESULT_ENVELOPE_RESERVE:
            return False
    return True


class ProgramExecutor:
    """One execution, no replay. Trusted callbacks are captured, never globally found.

    ``classify(name) is True`` permits overlapping reads. Every other result is
    exclusive. Authorization and durable raw receipts remain the dispatcher's
    responsibility, including immediately before each side effect.
    """

    def __init__(self, *, session_id: str, workspace: Path,
                 dispatch: Callable[[str, dict], Awaitable[dict]],
                 classify: Callable[[str], bool],
                 runner: Callable[[str, Callable, Any], Awaitable[dict]],
                 scope: Any = None):
        if not isinstance(session_id, str) or not session_id:
            raise ValueError('An exact owning session is required.')
        self.session_id = session_id
        self.workspace = Path(workspace)
        self._dispatch, self._classify, self._runner, self._scope = dispatch, classify, runner, scope
        self._used = False
        self._closed = False
        self._stopped = False
        self._run_task: asyncio.Task | None = None
        self._children: set[asyncio.Task] = set()
        self.last_receipt: dict[str, Any] | None = None

    def stop(self) -> None:
        """Fence admissions before cancellation; never acknowledge uncertain effects."""
        self._closed = True
        self._stopped = True
        if self.last_receipt is not None and self.last_receipt['status'] == 'running':
            self.last_receipt['status'] = 'cancelled'
        try:
            current = asyncio.current_task()
        except RuntimeError:
            current = None
        tasks = self._children | ({self._run_task} if self._run_task is not None else set())
        for task in tasks:
            # Repeated Stop/cleanup must not interrupt an already-running
            # cancellation handler that is reaping its owned process.
            if task is not current and not task.done() and not task.cancelling():
                task.cancel()

    async def aclose(self) -> None:
        """Stop and await owned runner/call cleanup; no fresh call or replay."""
        self.stop()
        current = asyncio.current_task()
        tasks = self._children | ({self._run_task} if self._run_task is not None else set())
        pending = [task for task in tasks if task is not current and not task.done()]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    @property
    def closed(self) -> bool:
        return self._closed

    async def execute(self, args: dict[str, Any]) -> dict[str, Any]:
        code, allowed, max_calls, concurrency = validate_request(args)
        if self._used or self._closed:
            raise ValueError('This program executor is closed; programs are never automatically replayed.')
        self._used = True
        receipt = self.last_receipt = {
            'program_id': uuid.uuid4().hex, 'status': 'running', 'output': '',
            'calls': [], 'rejected_calls': 0,
        }
        condition = asyncio.Condition()
        waiting: list[tuple[dict, bool]] = []
        active = 0
        writing = False

        async def call(name: str, arguments: dict) -> dict:
            nonlocal active, writing
            # No await before reservation: concurrent callbacks cannot overspend.
            if self._closed:
                return _error('Program is closed; no further calls are admitted.')
            if len(receipt['calls']) >= max_calls:
                receipt['rejected_calls'] += 1
                return _error('Program call budget exhausted; no call was dispatched.')
            row = {'call_id': f"{receipt['program_id']}:{len(receipt['calls']) + 1}",
                   'tool': name if isinstance(name, str) and _NAME.fullmatch(name) else '<invalid>',
                   'status': 'queued'}
            receipt['calls'].append(row)
            if not isinstance(name, str) or name not in allowed or blocked_tool(name):
                row['status'] = 'denied'
                return _error('Tool is not in this program’s explicit allowed list.')
            try:
                if not isinstance(arguments, dict):
                    raise ValueError('not an object')
                encoded = json.dumps(arguments, ensure_ascii=False, allow_nan=False)
                if len(encoded.encode('utf-8')) > MAX_ARGUMENT_BYTES:
                    raise ValueError('too large')
                arguments = json.loads(encoded)
            except (TypeError, ValueError, RecursionError, UnicodeError):
                row['status'] = 'denied'
                return _error('Tool arguments must be a JSON object of at most 1 MiB.')
            try:
                readonly = self._classify(name) is True
            except Exception:
                readonly = False
            task = asyncio.current_task()
            self._children.add(task)
            entry = (row, readonly)
            waiting.append(entry)
            acquired = False

            def ready():
                if self._closed:
                    return True
                if writing or active >= concurrency:
                    return False
                if not readonly:
                    return active == 0 and waiting[0] is entry
                return all(is_read for candidate, is_read in waiting[:waiting.index(entry)])

            try:
                async with condition:
                    await condition.wait_for(ready)
                    if self._closed:
                        row['status'] = 'cancelled'
                        return _error('Program stopped before this call dispatched.')
                    waiting.remove(entry)
                    active += 1
                    writing = not readonly
                    acquired = True
                    row['status'] = 'running'
                invocation_token = CURRENT_INVOCATION.set(row['call_id'])
                try:
                    result = await self._dispatch(name, arguments)
                finally:
                    CURRENT_INVOCATION.reset(invocation_token)
                if not isinstance(result, dict):
                    raise TypeError('Dispatcher must return a JSON object.')
                # Keep the complete bounded MCP envelope, including isError and
                # structuredContent, for program data flow rather than model context.
                if not _result_fits(result):
                    row['status'] = 'result_unavailable'
                    return _error('Child result exceeds the 4 MiB bridge frame budget including JSON encoding '
                                  'and envelope space, and is unavailable to this program. '
                                  'Inspect the existing tool receipt; no retry was performed.')
                row['status'] = 'tool_error' if result.get('is_error') or result.get('isError') else 'succeeded'
                return result
            except asyncio.CancelledError:
                row['status'] = 'interrupted' if acquired else 'cancelled'
                if acquired:
                    row['effects'] = 'unknown'
                raise
            except Exception as exc:
                row['status'] = 'tool_error'
                row['error_type'] = type(exc).__name__[:80]
                return _error('Child tool failed; inspect its existing tool receipt before any deliberate retry.')
            finally:
                async with condition:
                    if entry in waiting:
                        waiting.remove(entry)
                    if acquired:
                        active -= 1
                        if not readonly:
                            writing = False
                    condition.notify_all()
                self._children.discard(task)

        try:
            self._run_task = asyncio.create_task(self._runner(code, call, self._scope))
            result = await self._run_task
            if not isinstance(result, dict):
                raise TypeError('Runner must return a result object.')
            status = result.get('status', 'failed')
            receipt['status'] = {'failed': 'code_error', 'stopped': 'cancelled'}.get(status, status)
            if self._stopped:
                receipt['status'] = 'cancelled'
            if receipt['status'] not in {'completed', 'code_error', 'cancelled', 'unavailable', 'unknown'}:
                receipt['status'] = 'code_error'
            output = result.get('output', '')
            serialized = output if isinstance(output, str) else json.dumps(output, ensure_ascii=False, allow_nan=False)
            if len(serialized.encode('utf-8')) > MAX_OUTPUT_BYTES:
                receipt['output'] = _bounded_text(serialized, MAX_OUTPUT_BYTES)
                receipt['output_truncated'] = True
            else:
                receipt['output'] = output
            if result.get('error'):
                receipt['error'] = _bounded_text(str(result['error']), 4096)
        except asyncio.CancelledError:
            receipt['status'] = 'cancelled'
            raise
        except Exception as exc:
            receipt['status'] = 'runner_error'
            receipt['error_type'] = type(exc).__name__[:80]
        finally:
            self._closed = True
            children = tuple(task for task in self._children if not task.done())
            for task in children:
                if not task.cancelling():
                    task.cancel()
            if children:
                await asyncio.gather(*children, return_exceptions=True)
            if receipt['status'] == 'completed' and (receipt['rejected_calls'] or any(
                    row['status'] != 'succeeded' for row in receipt['calls'])):
                receipt['status'] = 'child_error'
        return receipt
