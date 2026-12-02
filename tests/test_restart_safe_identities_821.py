"""DREAM-821: Persisted workspace/file identities survive disk device renumbering on reboot."""
from __future__ import annotations

import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from dream import hooks
from dream.core import gate_evidence, tool_artifacts, worker_checkpoints
from dream.gui import deepsleep


def _with_dev(info: os.stat_result, dev: int):
    return SimpleNamespace(
        st_mode=info.st_mode,
        st_ino=info.st_ino,
        st_dev=dev,
        st_nlink=info.st_nlink,
        st_uid=info.st_uid,
        st_gid=info.st_gid,
        st_size=info.st_size,
        st_atime=info.st_atime,
        st_mtime=info.st_mtime,
        st_ctime=info.st_ctime,
        st_atime_ns=info.st_atime_ns,
        st_mtime_ns=info.st_mtime_ns,
        st_ctime_ns=info.st_ctime_ns,
    )


def test_artifact_handle_survives_device_renumbering_but_rejects_replacement(tmp_path, monkeypatch):
    workspace = tmp_path / "proj"
    workspace.mkdir(mode=0o700)
    real_fstat = os.fstat
    real_ino = workspace.stat().st_ino

    current_dev = {"value": 66306}

    def fake_fstat(fd):
        info = real_fstat(fd)
        if info.st_ino == real_ino:
            return _with_dev(info, current_dev["value"])
        return info

    monkeypatch.setattr(tool_artifacts.os, "fstat", fake_fstat)

    before_reboot = tool_artifacts.ArtifactStore(workspace, "sess-1", "run-1")
    receipt = before_reboot.save("persisted tool output", "call-1")

    # Same running store still detects a mid-process device swap.
    current_dev["value"] = 66307
    with pytest.raises(tool_artifacts.ArtifactError) as exc:
        before_reboot.read(receipt.handle)
    assert exc.value.code == "scope"

    # A fresh store after reboot sees the new st_dev with the same path + inode and accepts the handle.
    after_reboot = tool_artifacts.ArtifactStore(workspace, "sess-1", "run-1")
    assert after_reboot.workspace_key == before_reboot.workspace_key
    page = after_reboot.read(receipt.handle)
    assert page["text"] == "persisted tool output"

    # A genuinely replaced workspace (new inode at the same path) is still rejected.
    moved = tmp_path / "proj-old"
    workspace.rename(moved)
    workspace.mkdir(mode=0o700)
    replaced = tool_artifacts.ArtifactStore(workspace, "sess-1", "run-1")
    assert replaced.workspace_key != before_reboot.workspace_key
    with pytest.raises(tool_artifacts.ArtifactError) as exc2:
        replaced.read(receipt.handle)
    assert exc2.value.code == "scope"


def test_worker_checkpoint_survives_device_renumbering(tmp_path, monkeypatch):
    workspace = tmp_path / "proj"
    workspace.mkdir(mode=0o700)
    real_fstat = os.fstat
    real_ino = workspace.stat().st_ino
    current_dev = {"value": 66306}

    def fake_fstat(fd):
        info = real_fstat(fd)
        if info.st_ino == real_ino:
            return _with_dev(info, current_dev["value"])
        return info

    monkeypatch.setattr(tool_artifacts.os, "fstat", fake_fstat)
    monkeypatch.setattr(worker_checkpoints.os, "fstat", fake_fstat)

    run_id = "a" * 32
    binding = {"task": "survive-reboot", "parent": "lead", "tools": ["read_file"]}
    snapshot = {"history": ["sentinel"], "rules": "default", "spent": 1}
    with worker_checkpoints.WorkerJournal(workspace, "sess-1", run_id, create=True) as ckpt:
        ckpt.create(binding, snapshot, deadline_ns=time.time_ns() + 60_000_000_000, max_rounds=4)
        before_key = ckpt.store.workspace_key

    current_dev["value"] = 66307
    with worker_checkpoints.WorkerJournal(workspace, "sess-1", run_id, create=False) as reopened:
        assert reopened.store.workspace_key == before_key
        state = reopened.inspect()
        assert state["binding"]["task"] == "survive-reboot"


def test_hook_fingerprint_survives_device_renumbering_but_tracks_changes(tmp_path, monkeypatch):
    script = tmp_path / "check.sh"
    script.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    script.chmod(0o700)
    spec = hooks.validate_spec({
        "name": "restart_test",
        "command": [str(script)],
        "cwd": str(tmp_path),
        "events": ["before_tool"],
    })
    real_stat = Path.stat
    script_ino = script.stat().st_ino
    current_dev = {"value": 66306}

    def fake_stat(self, *args, **kwargs):
        info = real_stat(self, *args, **kwargs)
        if info.st_ino == script_ino:
            return _with_dev(info, current_dev["value"])
        return info

    monkeypatch.setattr(Path, "stat", fake_stat)

    before = hooks.fingerprint(spec)
    current_dev["value"] = 66307
    after = hooks.fingerprint(spec)
    assert after == before

    # Editing the hook file still invalidates trust.
    script.write_text("#!/bin/sh\necho changed\n", encoding="utf-8")
    changed = hooks.fingerprint(spec)
    assert changed != before


def test_gate_evidence_reuse_survives_device_renumbering(tmp_path):
    workspace = tmp_path / "proj"
    workspace.mkdir()
    target = workspace / "app.py"
    target.write_text("print('ok')\n", encoding="utf-8")

    saved = gate_evidence.capture(workspace, ["app.py"])
    saved["files"]["app.py"]["stamp"][0] += 1
    saved["files"]["app.py"]["ancestors"][0][0] += 1

    # Cached reuse across restart remains valid when content and mode match.
    assert gate_evidence.mismatch(workspace, saved, during_check=False) is None
    # Mid-verification check still flags a device change.
    assert gate_evidence.mismatch(workspace, saved, during_check=True) is not None

    # Content modification still invalidates cached reuse.
    target.write_text("print('edited')\n", encoding="utf-8")
    assert gate_evidence.mismatch(workspace, saved, during_check=False) is not None


def test_deepsleep_node_workspace_survives_device_renumbering(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    info = repo.stat()

    manager = deepsleep.DeepSleep(workspace=lambda: repo, base_url="http://127.0.0.1:0")
    node = SimpleNamespace(workspace=str(repo), workspace_identity=(info.st_dev + 99, info.st_ino))
    resolved = manager.node_workspace(node)
    assert resolved == repo
    assert node.workspace_identity == (info.st_dev, info.st_ino)

    # Within the same running process, a device swap after initial load is still rejected.
    real_stat = Path.stat
    repo_ino = info.st_ino

    def fake_stat(self, *args, **kwargs):
        st = real_stat(self, *args, **kwargs)
        if st.st_ino == repo_ino:
            return _with_dev(st, info.st_dev + 55)
        return st

    monkeypatch.setattr(Path, "stat", fake_stat)
    with pytest.raises(ValueError, match="replaced"):
        manager.node_workspace(node)
    monkeypatch.undo()

    replaced = SimpleNamespace(workspace=str(repo), workspace_identity=(info.st_dev, info.st_ino + 1))
    with pytest.raises(ValueError, match="replaced"):
        manager.node_workspace(replaced)


def test_legacy_031_artifact_handle_and_worker_journal_remain_readable_after_upgrade(tmp_path):
    """Dream <=0.3.1 handles and journals (hashing st_dev into workspace_key) still open on the same boot."""
    import hashlib
    import json

    workspace = tmp_path / "proj031"
    workspace.mkdir(mode=0o700)
    info = workspace.stat()
    legacy_wk = tool_artifacts._key(f"{workspace}\0{info.st_dev}\0{info.st_ino}")

    # 1. Construct an actual 0.3.1-format artifact handle and file on disk.
    store = tool_artifacts.ArtifactStore(workspace, "sess-031", "a" * 32)
    assert store.legacy_workspace_key == legacy_wk
    assert store.workspace_key != legacy_wk

    payload = b"legacy 0.3.1 observation"
    call_key = tool_artifacts._identity("call-legacy")
    digest = hashlib.sha256(payload).hexdigest()
    legacy_handle = ":".join((
        "dream-artifact", "v1", legacy_wk, store.session_key, store.run_key, call_key, digest, str(len(payload)),
    ))
    art_dir = workspace / ".dream" / "tool-artifacts" / "v1"
    art_dir.mkdir(parents=True, mode=0o700)
    (workspace / ".dream").chmod(0o700)
    (workspace / ".dream" / "tool-artifacts").chmod(0o700)
    art_file = art_dir / (tool_artifacts._key(legacy_handle) + ".utf8")
    art_file.write_bytes(payload)
    art_file.chmod(0o600)

    page = store.read(legacy_handle)
    assert page["text"] == "legacy 0.3.1 observation"

    # 2. Construct an actual 0.3.1-format WorkerJournal ledger whose scope & receipt use legacy_wk.
    run_id = "b" * 32
    journal_store = tool_artifacts.ArtifactStore(workspace, "sess-031", run_id)
    snap = {"history": ["from-0.3.1"], "rules": "default", "spent": 1}
    snap_bytes = json.dumps(snap, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    snap_digest = hashlib.sha256(snap_bytes).hexdigest()
    snap_call = tool_artifacts._identity("snapshot:1")
    snap_handle = ":".join((
        "dream-artifact", "v1", legacy_wk, journal_store.session_key, journal_store.run_key,
        snap_call, snap_digest, str(len(snap_bytes)),
    ))
    snap_file = art_dir / (tool_artifacts._key(snap_handle) + ".utf8")
    snap_file.write_bytes(snap_bytes)
    snap_file.chmod(0o600)

    now = time.time_ns()
    state = {
        "scope": {"workspace_key": legacy_wk, "session_key": journal_store.session_key, "run_id": run_id},
        "binding": {"task": "legacy-031-worker", "parent": "lead", "tools": ["read_file"]},
        "snapshot_receipt": {
            "version": 1,
            "handle": snap_handle,
            "sha256": snap_digest,
            "full_bytes": len(snap_bytes),
            "workspace_key": legacy_wk,
            "session_key": journal_store.session_key,
            "run_key": journal_store.run_key,
            "call_key": snap_call,
        },
        "requests": 0,
        "max_rounds": 3,
        "created_ns": now,
        "last_clock_ns": now,
        "deadline_ns": now + 60_000_000_000,
        "control": "running",
        "outcome": None,
        "completion_seq": None,
        "acknowledged": False,
        "messages": [],
        "pending": None,
    }
    entry = {
        "kind": "dream.worker_checkpoint",
        "version": 1,
        "seq": 1,
        "previous": worker_checkpoints._ZERO,
        "event": "created",
        "state": state,
    }
    entry["sha256"] = hashlib.sha256(worker_checkpoints._encode(entry)).hexdigest()
    jdir = workspace / ".dream" / "worker-checkpoints" / "v1" / journal_store.session_key / run_id
    jdir.mkdir(parents=True, mode=0o700)
    for anc in (workspace / ".dream" / "worker-checkpoints",
                workspace / ".dream" / "worker-checkpoints" / "v1",
                workspace / ".dream" / "worker-checkpoints" / "v1" / journal_store.session_key):
        anc.chmod(0o700)
    (jdir / ".lock").write_bytes(b"")
    (jdir / ".lock").chmod(0o600)
    (jdir / "ledger.jsonl").write_bytes(worker_checkpoints._encode(entry) + b"\n")
    (jdir / "ledger.jsonl").chmod(0o600)

    with worker_checkpoints.WorkerJournal(workspace, "sess-031", run_id, create=False) as reopened:
        inspected = reopened.inspect()
        assert inspected["binding"]["task"] == "legacy-031-worker"
        assert inspected["scope"]["workspace_key"] == legacy_wk
