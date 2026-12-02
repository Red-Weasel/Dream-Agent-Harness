"""Production credential boundary checks; generated credentials, isolated files, no accounts.

The subprocess worker uses real provider file locks and the real ChatGPT refresh
parser against a MockTransport. It never loads a keyring or opens a network socket.
"""
from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from dream.core.signin import credentials, oauth
from dream.core.signin.claude import ClaudeFlow
from dream.core.signin.manager import SignIn
from dream.core.signin.openai import ChatGPTFlow, Endpoints
from dream.core.signin.store import MemoryStore
from dream.core.signin.xai import XaiFlow
from signin_fakes import FileStore, ScriptedFlow, fake_jwt, make_credential


ROOT = Path(__file__).resolve().parent.parent


async def until(predicate, timeout=10):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.005)


def lock_descriptors(pid, path):
    """Inspect only this test's process and its own temporary provider lock."""
    found = []
    for entry in Path(f"/proc/{pid}/fd").iterdir():
        try:
            if entry.readlink() == path:
                found.append(entry.name)
        except FileNotFoundError:
            pass
    return found


async def worker(directory, action, name):
    # Spawned interpreters do not execute conftest. Explicitly deny keyring and
    # install a transport which cannot create real HTTP connections.
    sys.modules["keyring"] = None
    credentials.LOCK_DIR = directory / "locks"
    credentials.LOCK_POLL = 0.005
    credentials.LOCK_WAIT = 5

    class ObservedStore(FileStore):
        def read(self, provider):
            result = super().read(provider)
            (directory / f"{name}.read").touch()
            return result

    memory = ObservedStore(directory / "store.json")
    replacement = FileStore(directory / "replacement.json").read("codex")

    async def token(request):
        assert request.url == "https://fixture.invalid/token"
        with (directory / "refreshes").open("a") as stream:
            stream.write(name + "\n")
        (directory / "refresh-entered").touch()
        await until(lambda: (directory / "release-refresh").exists())
        if (directory / "retire").exists():
            return httpx.Response(400, json={"error": "invalid_grant"})
        return httpx.Response(200, json={"access_token": replacement.access,
                                        "refresh_token": replacement.refresh, "expires_in": 3600})

    oauth.TRANSPORT = httpx.MockTransport(token)
    (directory / f"{name}.started").touch()
    if action == "refresh":
        flow = ChatGPTFlow(Endpoints(token="https://fixture.invalid/token"))
        runtime = credentials.Credentials("codex", memory, flow)
        try:
            actual = await runtime.current()
        except credentials.SignedOut:
            outcome = "signed-out"
        else:
            assert actual.access == replacement.access
            outcome = "fresh"
    else:
        flow = ScriptedFlow()
        manager = SignIn(memory, {"codex": flow})
        try:
            if action == "signin":
                login = await manager.start("codex")
                flow.finish(login["login_id"], replacement)
                await manager._logins[login["login_id"]].task
                assert manager.status(login["login_id"])["state"] == "connected"
            else:
                await manager.sign_out("codex")
            outcome = "mutated"
        finally:
            await manager.close()
    assert not lock_descriptors(os.getpid(), directory / "locks" / "codex.lock")
    print(outcome)


def child(directory, action, name):
    return subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), "worker", str(directory), action, name],
        cwd=ROOT, env={**os.environ, "PYTHONPATH": str(ROOT)},
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )


async def reap(children):
    """Bounded waits, including failed assertion cleanup; no orphaned workers."""
    results = []
    try:
        await until(lambda: all(process.poll() is not None for process in children))
        for process in children:
            stdout, stderr = process.communicate()
            assert process.returncode == 0, stderr
            results.append(stdout.strip())
        return results
    finally:
        for process in children:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=5)


def seed(directory):
    old = make_credential(expires_at=0)
    new = replace(make_credential(expires_at=time.time() + 3600), access=fake_jwt(old.account))
    FileStore(directory / "store.json").write(old)
    FileStore(directory / "replacement.json").write(new)
    return old, new


@pytest.mark.parametrize("mutation", ["signin", "signout"])
@pytest.mark.parametrize("retired", [False, True])
async def test_separate_process_mutation_waits_for_refresh_and_wins(tmp_path, mutation, retired):
    old, new = seed(tmp_path)
    if retired:
        (tmp_path / "retire").touch()
    processes = [child(tmp_path, "refresh", "refresh")]
    try:
        await until(lambda: (tmp_path / "refresh-entered").exists())
        processes.append(child(tmp_path, mutation, "mutation"))
        await until(lambda: lock_descriptors(processes[1].pid, tmp_path / "locks" / "codex.lock"))
        # Both processes now have the same lock open. The mutation cannot persist
        # while the refresh's fake token response is deliberately suspended.
        assert processes[1].poll() is None
        assert FileStore(tmp_path / "store.json").read("codex") == old
    finally:
        (tmp_path / "release-refresh").touch()
        results = await reap(processes)
    assert results == ["signed-out" if retired else "fresh", "mutated"]
    assert FileStore(tmp_path / "store.json").read("codex") == (new if mutation == "signin" else None)
    assert len((tmp_path / "refreshes").read_text().splitlines()) == 1


async def test_eight_process_burst_rotates_once_and_adopts(tmp_path):
    seed(tmp_path)
    processes = [child(tmp_path, "refresh", str(index)) for index in range(8)]
    try:
        await until(lambda: all((tmp_path / f"{index}.read").exists() for index in range(8)))
        await until(lambda: (tmp_path / "refresh-entered").exists())
        assert all(process.poll() is None for process in processes)
    finally:
        (tmp_path / "release-refresh").touch()
        results = await reap(processes)
    assert results == ["fresh"] * 8
    assert len((tmp_path / "refreshes").read_text().splitlines()) == 1


async def test_cancelled_and_timed_out_waiters_leave_no_descriptors_or_tasks(tmp_path, monkeypatch):
    import fcntl

    memory = MemoryStore()
    old = make_credential(expires_at=0)
    memory.write(old)
    path = credentials.lock_dir() / "codex.lock"
    held = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
    initial_tasks = asyncio.all_tasks()
    flow = ScriptedFlow()
    waiters = []
    try:
        for _ in range(32):
            waiter = asyncio.create_task(credentials.Credentials("codex", memory, flow).current())
            waiters.append(waiter)
            await until(lambda: len(lock_descriptors(os.getpid(), path)) == 2)
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
            assert len(lock_descriptors(os.getpid(), path)) == 1
        monkeypatch.setattr(credentials, "LOCK_WAIT", 0.01)
        monkeypatch.setattr(credentials, "LOCK_POLL", 0.005)
        for _ in range(8):
            with pytest.raises(oauth.Transient, match="Another Dream process"):
                await credentials.Credentials("codex", memory, flow).current()
            assert len(lock_descriptors(os.getpid(), path)) == 1
        assert memory.read("codex") == old
        assert not flow.refreshed
    finally:
        os.close(held)
        for waiter in waiters:
            waiter.cancel()
        await asyncio.gather(*waiters, return_exceptions=True)
    assert not lock_descriptors(os.getpid(), path)
    assert not (asyncio.all_tasks() - initial_tasks)
    await credentials.Credentials("codex", memory, flow).current()
    assert len(flow.refreshed) == 1


# DREAM-834: Dream's own Google sign-in and requests were removed; Gemini runs through Google's own program.
FLOWS = {flow.provider: flow for flow in (ChatGPTFlow, ClaudeFlow, XaiFlow)}


@pytest.mark.parametrize("provider", FLOWS)
@pytest.mark.parametrize("failure", ["terminal", "throttled", "gateway", "malformed", "timeout"])
async def test_provider_failure_preserves_or_retires_without_exposing_secrets(provider, failure, monkeypatch, caplog):
    memory = MemoryStore()
    old = make_credential(provider, expires_at=0)
    memory.write(old)
    private = "fixture-private-body-" + old.refresh

    async def response(request):
        if failure == "timeout":
            raise httpx.ReadTimeout(private, request=request)
        if failure == "malformed":
            return httpx.Response(200, content=private)
        status = {"terminal": 400, "throttled": 429, "gateway": 503}[failure]
        return httpx.Response(status, json={"error": "invalid_grant", "error_description": private})

    monkeypatch.setattr(oauth, "TRANSPORT", httpx.MockTransport(response))
    caplog.set_level(logging.DEBUG)
    runtime = credentials.Credentials(provider, memory, FLOWS[provider]())
    expected = credentials.SignedOut if failure == "terminal" else oauth.Transient
    with pytest.raises(expected) as caught:
        await runtime.current()
    assert memory.read(provider) == (None if failure == "terminal" else old)
    exposed = str(caught.value) + caplog.text
    assert all(secret not in exposed for secret in (old.access, old.refresh, private))
    assert not lock_descriptors(os.getpid(), credentials.lock_dir() / f"{provider}.lock")


async def test_cancelled_refresh_closes_response_and_releases_provider_lock(monkeypatch):
    entered, closed = asyncio.Event(), asyncio.Event()

    class HangingBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            entered.set()
            await asyncio.Future()
            yield b""

        async def aclose(self):
            closed.set()

    monkeypatch.setattr(oauth, "TRANSPORT", httpx.MockTransport(
        lambda request: httpx.Response(200, stream=HangingBody())))
    memory = MemoryStore()
    old = make_credential(expires_at=0)
    memory.write(old)
    baseline_tasks = asyncio.all_tasks()
    refresh = asyncio.create_task(credentials.Credentials("codex", memory, ChatGPTFlow()).current())
    try:
        await asyncio.wait_for(entered.wait(), 1)
        refresh.cancel()
        with pytest.raises(asyncio.CancelledError):
            await refresh
        assert closed.is_set()
        assert memory.read("codex") == old
        assert not lock_descriptors(os.getpid(), credentials.lock_dir() / "codex.lock")
        await asyncio.wait_for(SignIn(memory, {}).sign_out("codex"), 1)
        assert memory.read("codex") is None
        assert not (asyncio.all_tasks() - baseline_tasks)
    finally:
        refresh.cancel()
        await asyncio.gather(refresh, return_exceptions=True)


async def test_oauth_response_has_total_deadline_even_when_bytes_keep_arriving(monkeypatch):
    closed = asyncio.Event()

    class TrickleBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            # Each byte arrives within the idle timeout, but the entire response
            # exceeds it. Such a response must not hold a provider lock forever.
            for _ in range(12):
                await asyncio.sleep(0.01)
                yield b" "
            yield b"{}"

        async def aclose(self):
            closed.set()

    monkeypatch.setattr(oauth, "TRANSPORT", httpx.MockTransport(
        lambda request: httpx.Response(200, stream=TrickleBody())))
    async with asyncio.timeout(1), oauth.Http(timeout=0.03) as http:
        with pytest.raises((httpx.TimeoutException, TimeoutError)):
            await http.get("https://fixture.invalid/token")
    assert closed.is_set()


async def test_whitespace_refresh_response_never_replaces_usable_codex_credential(monkeypatch):
    memory = MemoryStore()
    old = make_credential(expires_at=0)
    memory.write(old)
    monkeypatch.setattr(oauth, "TRANSPORT", httpx.MockTransport(lambda request: httpx.Response(
        200, json={"access_token": fake_jwt(old.account), "refresh_token": " \t ", "expires_in": 3600})))
    with pytest.raises(oauth.Transient):
        await credentials.Credentials("codex", memory, ChatGPTFlow()).current()
    assert memory.read("codex") == old


async def test_completed_login_history_is_bounded_and_latest_status_remains_available():
    class PendingGrok(ScriptedFlow):
        provider, label = "grok", "Grok"

    memory = MemoryStore()
    flow = ScriptedFlow(mode="device-code")
    grok = PendingGrok()
    manager = SignIn(memory, {"codex": flow, "grok": grok})
    try:
        pending = await manager.start("grok")
        for _ in range(160):
            login = await manager.start("codex")
            flow.finish(login["login_id"], make_credential(expires_at=time.time() + 3600))
            await manager._logins[login["login_id"]].task
        assert manager.status(login["login_id"])["state"] == "connected"
        assert manager.status(pending["login_id"])["state"] == "pending"
        await manager.cancel(pending["login_id"])
        assert manager.status(pending["login_id"])["state"] == "error"
        assert not grok.waits
        assert not manager._active and not manager._pending_starts and not flow.waits
        # A long-lived desktop must not retain every completed URL/device code
        # and Task forever. Keep a generous bounded window for status polling.
        assert len(manager._logins) <= 128
    finally:
        await manager.close()


async def test_history_pruning_keeps_unfinished_cleanup_reachable_until_close():
    cleaning, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class DelayedCleanup(ScriptedFlow):
        first = None

        async def cancel(self, login_id):
            if self.first is None:
                self.first = login_id
                cleaning.set()
                await release.wait()
                finished.set()
            await super().cancel(login_id)

    flow = DelayedCleanup()
    manager = SignIn(MemoryStore(), {"codex": flow})
    closing = None
    try:
        first = await manager.start("codex")
        flow.finish(first["login_id"], make_credential(expires_at=time.time() + 3600))
        await asyncio.wait_for(cleaning.wait(), 1)
        assert manager.status(first["login_id"])["state"] == "connected"
        for _ in range(160):
            login = await manager.start("codex")
            flow.finish(login["login_id"], make_credential(expires_at=time.time() + 3600))
            await manager._logins[login["login_id"]].task
        closing = asyncio.create_task(manager.close())
        await asyncio.sleep(0)
        assert not closing.done(), "shutdown returned with an old login still cleaning up"
        release.set()
        await asyncio.wait_for(closing, 1)
        assert finished.is_set() and not flow.waits
        assert not [task for task in asyncio.all_tasks() if task.get_name().startswith("signin:")]
    finally:
        release.set()
        await manager.close()
        if closing is not None:
            await closing


if __name__ == "__main__":
    assert sys.argv[1] == "worker"
    asyncio.run(worker(Path(sys.argv[2]), sys.argv[3], sys.argv[4]))
