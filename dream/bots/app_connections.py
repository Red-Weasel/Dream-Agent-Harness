"""Bounded, owner-requested MCP initialization and discovery checks.

No tool handler is called. Public records contain only source identity, revision,
counts and fixed messages; captured configurations remain private to each job.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
import secrets
from typing import Any

ACTIVE_LIMIT = 4
HISTORY_LIMIT = 32


async def _snapshot(name, revision):
    from ..mcp_registry import snapshot_connection
    return await snapshot_connection(name, revision)


async def _current(config):
    from ..mcp_registry import check_current
    return await check_current(config)


def _client():
    from ..mcp_client import McpClients
    return McpClients()


def _now():
    return datetime.now(timezone.utc).isoformat()


@dataclass(repr=False)
class _Job:
    key: str
    name: str
    revision: str
    config: Any
    state: str = 'running'
    started_at: str = ''
    finished_at: str | None = None
    tool_count: int | None = None
    message: str = 'Initializing the connection and listing tools. No tools are invoked.'
    requested: str | None = None
    task: asyncio.Task | None = None
    client: Any = None


class ConnectionChecks:
    def __init__(self, *, snapshot=None, current=None, client_factory=None, changed=None):
        self._snapshot = snapshot or _snapshot
        self._current = current or _current
        self._client = client_factory or _client
        self._changed = changed or (lambda: None)
        self._jobs: OrderedDict[str, _Job] = OrderedDict()
        self._closed = False

    def _notify(self):
        # Notifications are advisory. Their failure cannot abandon owned cleanup.
        try:
            self._changed()
        except Exception:
            pass

    @staticmethod
    def _active(job):
        return bool(job.task and not job.task.done()) or bool(
            job.client and job.client.cleanup_pending)

    @staticmethod
    def _public(job):
        return {'job_id': job.key, 'id': job.name, 'revision': job.revision,
                'state': job.state, 'started_at': job.started_at,
                'finished_at': job.finished_at, 'tool_count': job.tool_count,
                'message': job.message}

    def _job(self, key):
        if not isinstance(key, str) or key not in self._jobs:
            raise ValueError('That connection check no longer exists. Start a new check.')
        return self._jobs[key]

    async def _is_current(self, job):
        try:
            return bool(await self._current(job.config))
        except Exception:
            return False

    async def start(self, name, expected_revision):
        if self._closed:
            raise ValueError('Connection checks are shutting down.')
        if (not isinstance(name, str) or not 1 <= len(name) <= 128 or
                not isinstance(expected_revision, str) or not 1 <= len(expected_revision) <= 128):
            raise ValueError('Choose a configured connection and its current revision.')
        # Snapshot performs no connection or keyring operation. No slot or task
        # exists if the initiating request is cancelled while this read awaits.
        config = await self._snapshot(name, expected_revision)
        if self._closed:
            raise ValueError('Connection checks are shutting down.')
        for job in self._jobs.values():
            if job.name == name and job.revision == expected_revision and self._active(job):
                return self._public(job)
        if sum(self._active(job) for job in self._jobs.values()) >= ACTIVE_LIMIT:
            raise ValueError('Four connection checks are active. Wait for cleanup or cancel a check first.')
        while len(self._jobs) >= HISTORY_LIMIT:
            expired = next((key for key, job in self._jobs.items() if not self._active(job)), None)
            if expired is None:
                raise ValueError('Connection check capacity is full. Wait for cleanup first.')
            del self._jobs[expired]
        job = _Job(secrets.token_hex(16), name, expected_revision, config, started_at=_now())
        self._jobs[job.key] = job
        job.task = asyncio.create_task(self._run(job), name='app-check:' + job.key)
        job.task.add_done_callback(lambda task: self._settle_task(job, task))
        self._notify()
        return self._public(job)

    def latest(self, name, revision):
        job = next((job for job in reversed(self._jobs.values())
                    if job.name == name and job.revision == revision), None)
        return self._public(job) if job else None

    async def status(self, key):
        job = self._job(key)
        if job.state in ('running', 'passed') and not await self._is_current(job):
            self._invalidate_job(job)
            self._notify()
        return self._public(job)

    def cancel(self, key):
        job = self._job(key)
        if self._active(job):
            if job.requested != 'stale':
                job.requested = 'cancelled'
                job.state = 'cancelling'
                job.message = 'Stopping the check and closing its connection resources.'
            if job.task and not job.task.done():
                job.task.cancel()
            self._notify()
        return self._public(job)

    def invalidate(self, names):
        for job in self._jobs.values():
            if job.name not in names:
                continue
            self._invalidate_job(job)
        self._notify()

    @staticmethod
    def _invalidate_job(job):
        job.requested = 'stale'
        job.state = 'stale'
        job.tool_count = None
        job.message = 'The connection changed. Start a check of its current settings.'
        if job.task and not job.task.done():
            job.task.cancel()

    def invalidate_all(self):
        self.invalidate({job.name for job in self._jobs.values()})

    async def _close_client(self, job):
        try:
            await job.client.stop()
        finally:
            # stop() has a deadline; it can deliberately retain uncooperative
            # tasks. Keep this job/client/slot until those tasks actually exit.
            while job.client.cleanup_pending:
                try:
                    await job.client.wait_closed()
                except Exception:
                    await asyncio.sleep(.05)

    def _finish(self, job, outcome):
        job.state = outcome
        job.finished_at = _now()
        if outcome != 'passed':
            job.tool_count = None
        job.message = {
            'passed': f'Connection check passed. Listed {job.tool_count} tools; no tools were invoked.',
            'failed': 'Connection check failed. Review its target and authorization, then try again.',
            'cancelled': 'Connection check cancelled. Its connection resources are closed.',
            'stale': 'The connection changed. Start a check of its current settings.',
        }[outcome]
        self._notify()

    def _settle_task(self, job, task):
        # A task cancelled before its first instruction never enters _run's
        # finally block. Also consume unexpected failures without exposing them.
        cancelled = task.cancelled()
        if not cancelled:
            task.exception()
        if job.finished_at is None and not (job.client and job.client.cleanup_pending):
            self._finish(job, job.requested or ('cancelled' if cancelled else 'failed'))

    async def _run(self, job):
        outcome = 'failed'
        cleanup_failed = False
        try:
            if not await self._is_current(job):
                outcome = 'stale'
            else:
                job.client = self._client()
                tools, warnings = await job.client.start([job.config])
                if not warnings:
                    if await self._is_current(job):
                        job.tool_count = len(tools)
                        outcome = 'passed'
                    else:
                        outcome = 'stale'
        except asyncio.CancelledError:
            outcome = job.requested or 'cancelled'
        except Exception:
            # MCP diagnostics and captured configuration can contain secrets.
            # This public record never serializes an arbitrary exception/warning.
            outcome = 'failed'
        finally:
            if job.client is not None:
                cleanup = asyncio.create_task(self._close_client(job))
                while not cleanup.done():
                    try:
                        await asyncio.shield(cleanup)
                    except asyncio.CancelledError:
                        outcome = job.requested or 'cancelled'
                    except Exception:
                        break
                try:
                    cleanup.result()
                except Exception:
                    cleanup_failed = True
            if outcome == 'passed' and not await self._is_current(job):
                outcome = 'stale'
            outcome = job.requested or outcome
            if cleanup_failed:
                outcome = 'failed'
            self._finish(job, outcome)

    async def close(self, timeout=6.0):
        """Stop checks; return retained unfinished count after one shared deadline."""
        self._closed = True
        tasks = []
        for job in self._jobs.values():
            if self._active(job):
                self.cancel(job.key)
                if job.task is not None:
                    tasks.append(job.task)
        if not tasks:
            return 0
        _, pending = await asyncio.wait(tasks, timeout=timeout)
        # Never discard unfinished jobs/client references or release their slots.
        return len(pending)
