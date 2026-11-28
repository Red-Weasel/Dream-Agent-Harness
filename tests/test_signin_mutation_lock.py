"""Credential mutations contend on real file locks, using fake persisted credentials only."""
import asyncio
import fcntl
import os
import time

import pytest

from dream.core.signin import credentials, oauth
from dream.core.signin.manager import SignIn
from signin_fakes import FileStore, ScriptedFlow, make_credential


async def ticks():
    # Permit the manager runner and one LOCK_POLL retry to execute.
    await asyncio.sleep(0.08)


@pytest.mark.parametrize("mutation", ["signin", "signout"])
@pytest.mark.parametrize("retired", [False, True])
async def test_manager_mutation_waits_for_refresh_then_wins(tmp_path, mutation, retired):
    old = make_credential(expires_at=0)
    fresh = make_credential(expires_at=time.time() + 3600)
    replacement = make_credential(expires_at=time.time() + 7200)
    entered, release = asyncio.Event(), asyncio.Event()

    class Refresh(ScriptedFlow):
        async def refresh(self, stored):
            entered.set()
            await release.wait()
            if retired:
                raise oauth.Retired("invalid_grant")
            return fresh

    path = tmp_path / "credentials.json"
    runtime_store, manager_store = FileStore(path), FileStore(path)
    runtime_store.write(old)
    runtime = credentials.Credentials("codex", runtime_store, Refresh())
    flow = ScriptedFlow()
    manager = SignIn(manager_store, {"codex": flow})
    refresh = asyncio.create_task(runtime.current())
    await asyncio.wait_for(entered.wait(), 1)
    change = None
    try:
        if mutation == "signin":
            login = await manager.start("codex")
            flow.finish(login["login_id"], replacement)
        else:
            # ensure_future intentionally also exposes the old synchronous API.
            change = asyncio.ensure_future(manager.sign_out("codex"))
        await ticks()
        assert runtime_store.read("codex") == old
        if mutation == "signin":
            assert manager.status(login["login_id"])["state"] == "pending"
        else:
            assert not change.done()
        release.set()
        if retired:
            with pytest.raises(credentials.SignedOut):
                await asyncio.wait_for(refresh, 1)
        else:
            assert await asyncio.wait_for(refresh, 1) == fresh
        if change is not None:
            await asyncio.wait_for(change, 1)
        else:
            await asyncio.wait_for(manager._logins[login["login_id"]].task, 1)
        assert runtime_store.read("codex") == (replacement if mutation == "signin" else None)
    finally:
        release.set()
        await asyncio.gather(refresh, *([change] if change else []), return_exceptions=True)
        await manager.close()


@pytest.mark.parametrize("mutation", ["signin", "signout"])
async def test_cancelled_mutation_waiter_never_changes_store(tmp_path, mutation):
    memory = FileStore(tmp_path / "credentials.json")
    old = make_credential(expires_at=time.time() + 3600)
    memory.write(old)
    flow = ScriptedFlow()
    manager = SignIn(memory, {"codex": flow})
    fd = os.open(credentials.lock_dir() / "codex.lock", os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    change = None
    try:
        if mutation == "signin":
            login = await manager.start("codex")
            flow.finish(login["login_id"], make_credential(expires_at=time.time() + 7200))
            await ticks()
            assert manager.status(login["login_id"])["state"] == "pending"
            await manager.cancel(login["login_id"])
        else:
            change = asyncio.ensure_future(manager.sign_out("codex"))
            await ticks()
            assert not change.done()
            change.cancel()
            with pytest.raises(asyncio.CancelledError):
                await change
    finally:
        os.close(fd)
        await manager.close()
    await ticks()
    assert memory.read("codex") == old
    # Cancellation must close its waiter descriptor: a fresh mutation can acquire.
    await asyncio.wait_for(SignIn(memory, {}).sign_out("codex"), 1)
    assert memory.read("codex") is None


async def test_new_login_supersedes_waiting_signout(tmp_path):
    memory = FileStore(tmp_path / "credentials.json")
    old = make_credential(expires_at=time.time() + 3600)
    new = make_credential(expires_at=time.time() + 7200)
    memory.write(old)
    flow = ScriptedFlow()
    manager = SignIn(memory, {"codex": flow})
    fd = os.open(credentials.lock_dir() / "codex.lock", os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    signout = asyncio.create_task(manager.sign_out("codex"))
    try:
        await ticks()
        login = await manager.start("codex")
        flow.finish(login["login_id"], new)
        assert memory.read("codex") == old
    finally:
        os.close(fd)
    try:
        with pytest.raises(oauth.SignInFailed, match="Sign-in replaced"):
            await asyncio.wait_for(signout, 1)
        await asyncio.wait_for(manager._logins[login["login_id"]].task, 1)
        assert memory.read("codex") == new
    finally:
        await manager.close()


@pytest.mark.parametrize("mutation", ["signin", "signout", "refresh"])
async def test_lock_timeout_preserves_entry_and_releases_waiter(tmp_path, monkeypatch, mutation):
    monkeypatch.setattr(credentials, "LOCK_WAIT", 0.01)
    memory = FileStore(tmp_path / "credentials.json")
    old = make_credential(expires_at=0)
    memory.write(old)
    manager = SignIn(memory, {"codex": ScriptedFlow()})
    fd = os.open(credentials.lock_dir() / "codex.lock", os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        if mutation == "signin":
            login = await manager.start("codex")
            manager.flows["codex"].finish(login["login_id"], make_credential(expires_at=time.time() + 3600))
            await asyncio.wait_for(manager._logins[login["login_id"]].task, 1)
            status = manager.status(login["login_id"])
            assert status["state"] == "error" and status["message"] == credentials.LOCK_BUSY
        else:
            with pytest.raises(oauth.Transient, match="Another Dream process"):
                await (manager.sign_out("codex") if mutation == "signout" else
                       credentials.Credentials("codex", memory, ScriptedFlow()).current())
    finally:
        os.close(fd)
        await manager.close()
    assert memory.read("codex") == old
    await SignIn(memory, {}).sign_out("codex")
    assert memory.read("codex") is None


@pytest.mark.parametrize("provider", ["../outside", "", None, ["codex"]])
async def test_invalid_provider_cannot_mutate_or_open_lock(tmp_path, provider):
    memory = FileStore(tmp_path / "credentials.json")
    manager = SignIn(memory, {})
    with pytest.raises(ValueError, match="^Unknown provider.$"):
        await manager.sign_out(provider)
    assert not list(tmp_path.rglob("*.lock"))


@pytest.mark.parametrize("operation", ["signin", "refresh"])
async def test_wrong_provider_result_never_changes_any_entry(tmp_path, operation):
    memory = FileStore(tmp_path / "credentials.json")
    old = make_credential(expires_at=0)
    wrong = make_credential("grok", expires_at=time.time() + 3600)
    memory.write(old)
    flow = ScriptedFlow(refresh=wrong)
    manager = SignIn(memory, {"codex": flow})
    try:
        if operation == "signin":
            login = await manager.start("codex")
            flow.finish(login["login_id"], wrong)
            await asyncio.wait_for(manager._logins[login["login_id"]].task, 1)
            assert manager.status(login["login_id"])["state"] == "error"
        else:
            with pytest.raises(oauth.Transient, match="different provider"):
                await credentials.Credentials("codex", memory, flow).current()
        assert memory.read("codex") == old and memory.read("grok") is None
    finally:
        await manager.close()
