"""Shared OAuth attempt revocation across managers/processes, with fake stores."""
import asyncio
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest

from dream.core.signin import credentials
from dream.core.signin.manager import SignIn
from dream.core.signin.oauth import SignInFailed
from dream.core.signin.store import MemoryStore
from signin_fakes import FileStore, ScriptedFlow, make_credential


async def complete(manager, flow, begun):
    value = make_credential("codex", expires_at=9999999999)
    flow.finish(begun["login_id"], value)
    await asyncio.wait_for(manager._logins[begun["login_id"]].task, 2)
    return value


async def test_other_manager_logout_revokes_absent_entry_pending_login():
    store = MemoryStore()
    flow = ScriptedFlow()
    first, second = SignIn(store, {"codex": flow}), SignIn(store, {})
    begun = await first.start("codex")
    await second.sign_out("codex")
    await complete(first, flow, begun)
    assert store.read("codex") is None
    assert first.status(begun["login_id"])["state"] == "error"
    await first.close()
    await second.close()


async def test_newest_manager_attempt_wins_when_old_finishes_last():
    store = MemoryStore()
    old_flow, new_flow = ScriptedFlow(), ScriptedFlow()
    old, new = SignIn(store, {"codex": old_flow}), SignIn(store, {"codex": new_flow})
    old_begin = await old.start("codex")
    new_begin = await new.start("codex")
    value = await complete(new, new_flow, new_begin)
    await complete(old, old_flow, old_begin)
    assert store.read("codex") == value
    assert old.status(old_begin["login_id"])["state"] == "error"
    await old.close()
    await new.close()


@pytest.mark.parametrize("operation", ["cancel", "close"])
async def test_old_manager_cleanup_never_revokes_newer_attempt(operation):
    store = MemoryStore()
    old_flow, new_flow = ScriptedFlow(), ScriptedFlow()
    old, new = SignIn(store, {"codex": old_flow}), SignIn(store, {"codex": new_flow})
    old_begin = await old.start("codex")
    new_begin = await new.start("codex")
    if operation == "cancel":
        await old.cancel(old_begin["login_id"])
    else:
        await old.close()
    value = await complete(new, new_flow, new_begin)
    assert store.read("codex") == value
    await old.close()
    await new.close()


async def test_new_attempt_supersedes_other_managers_pending_logout():
    entered, release = asyncio.Event(), asyncio.Event()
    class HeldStore(MemoryStore):
        async def unlock(self):
            entered.set()
            await release.wait()
    store = HeldStore()
    flow = ScriptedFlow()
    first, other = SignIn(store, {}), SignIn(store, {"codex": flow})
    logout = asyncio.create_task(first.sign_out("codex"))
    await entered.wait()
    begun = await other.start("codex")
    release.set()
    with pytest.raises(SignInFailed, match="replaced"):
        await logout
    value = await complete(other, flow, begun)
    assert store.read("codex") == value
    await first.close()
    await other.close()


async def test_revoked_result_waiting_for_unlock_cannot_reconnect():
    entered, release = asyncio.Event(), asyncio.Event()
    store = MemoryStore()
    class HeldStore:
        read = store.read
        write = store.write
        delete = store.delete
        async def unlock(self):
            entered.set()
            await release.wait()
    flow = ScriptedFlow()
    first, other = SignIn(HeldStore(), {"codex": flow}), SignIn(store, {})
    begun = await first.start("codex")
    flow.finish(begun["login_id"], make_credential(expires_at=9999999999))
    await entered.wait()
    await other.sign_out("codex")
    release.set()
    await first._logins[begun["login_id"]].task
    assert store.read("codex") is None
    await first.close()
    await other.close()


async def test_separate_process_logout_revokes_parent_pending_login(tmp_path):
    path = tmp_path / "fixture-credentials.json"
    store = FileStore(path)
    flow = ScriptedFlow()
    manager = SignIn(store, {"codex": flow})
    begun = await manager.start("codex")
    script = """
import asyncio, sys
from pathlib import Path
sys.path.insert(0, sys.argv[3])
from signin_fakes import FileStore
from dream.core.signin import credentials
from dream.core.signin.manager import SignIn
credentials.LOCK_DIR = Path(sys.argv[1])
async def main():
    manager = SignIn(FileStore(Path(sys.argv[2])), {})
    await manager.sign_out('codex')
    await manager.close()
asyncio.run(main())
"""
    result = subprocess.run([sys.executable, "-c", script, str(credentials.lock_dir()), str(path),
                             str(Path(__file__).parent)], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    await complete(manager, flow, begun)
    assert store.read("codex") is None
    assert manager.status(begun["login_id"])["state"] == "error"
    marker = (credentials.lock_dir() / "codex.epoch").read_bytes()
    assert re.fullmatch(rb"[0-9a-f]{32}\n", marker)
    await manager.close()


@pytest.mark.parametrize("target", ["directory", "ancestor", "lock", "intent", "marker"])
async def test_symlinked_coordination_refused_without_touching_target(tmp_path, monkeypatch, target):
    directory = tmp_path / "private"
    directory.mkdir(mode=0o700)
    sentinel = tmp_path / "sentinel"
    sentinel.write_text("unchanged")
    if target in {"directory", "ancestor"}:
        link = tmp_path / "linked"
        link.symlink_to(directory, target_is_directory=True)
        monkeypatch.setattr(credentials, "LOCK_DIR", link if target == "directory" else link / "child")
    else:
        monkeypatch.setattr(credentials, "LOCK_DIR", directory)
        (directory / {"lock": "codex.lock", "intent": "codex.intent.lock", "marker": "codex.epoch"}[target]).symlink_to(sentinel)
    store = MemoryStore()
    original = make_credential(expires_at=9999999999)
    store.write(original)
    manager = SignIn(store, {})
    with pytest.raises(credentials.Transient, match="unsafe"):
        await manager.sign_out("codex")
    assert store.read("codex") == original
    assert sentinel.read_text() == "unchanged"
    assert not (directory / "child").exists()
    await manager.close()


@pytest.mark.parametrize("damage", ["large", "malformed", "permissions", "hardlink", "directory"])
async def test_unsafe_marker_fails_closed_and_preserves_credentials(damage, tmp_path):
    directory = credentials.lock_dir()
    marker = directory / "codex.epoch"
    marker.write_text("a" * 32 + "\n")
    marker.chmod(0o600)
    if damage == "large":
        marker.write_text("a" * 4096)
    elif damage == "malformed":
        marker.write_text(json.dumps({"not": "a claim"}))
    elif damage == "permissions":
        marker.chmod(0o644)
    elif damage == "hardlink":
        os.link(marker, tmp_path / "linked-marker")
    elif damage == "directory":
        directory.chmod(0o755)
    store = MemoryStore()
    original = make_credential(expires_at=9999999999)
    store.write(original)
    manager = SignIn(store, {})
    with pytest.raises(credentials.Transient, match="unsafe"):
        await manager.sign_out("codex")
    assert store.read("codex") == original
    await manager.close()


async def test_atomic_marker_write_failure_never_deletes_credentials(monkeypatch):
    store = MemoryStore()
    original = make_credential(expires_at=9999999999)
    store.write(original)
    manager = SignIn(store, {})
    directory = credentials.lock_dir()
    def failed_replace(*args, **kwargs):
        raise OSError("fixture failure")
    monkeypatch.setattr(credentials.os, "replace", failed_replace)
    with pytest.raises(credentials.Transient, match="unsafe"):
        await manager.sign_out("codex")
    assert store.read("codex") == original
    assert not list(directory.glob("*.tmp"))
    await manager.close()
