"""DREAM-435: the owner names conversations (every one was "New conversation") and deletes stopped ones from the
Conversations list. Model-free: the real Host and Registry with a stand-in worker."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from dream.workspaces.host import Host
from test_workspace_recover_model_432 import FakeWorker

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def host(tmp_path):
    ws = tmp_path / "project"
    ws.mkdir()
    h = Host(sys.executable, REPO, tmp_path / "state", worker_factory=FakeWorker, served_model=lambda: None)
    row = h.dispatch({"op": "create", "request_id": "first", "request": {"workspace": str(ws), "choice": {
        "kind": "provider", "provider": "anthropic"}}})
    return h, row


def test_rename_any_state_and_refuse_an_empty_or_long_name(host):
    h, row = host
    renamed = h.dispatch({"op": "rename", "id": row["id"], "title": "  Anti-cheat\n review  "})
    assert renamed["title"] == "Anti-cheat review" and renamed["state"] == "starting"
    for bad in ("   ", "x" * 121, None, "a\x00b"):
        with pytest.raises(ValueError):
            h.dispatch({"op": "rename", "id": row["id"], "title": bad})
    assert h.registry.row(row["id"])["title"] == "Anti-cheat review"


def test_delete_needs_a_stopped_conversation_and_leaves_nothing_behind(host):
    h, row = host
    h.dispatch({"op": "select", "id": row["id"], "view": "chat"})
    with pytest.raises(ValueError, match="Stop this conversation before deleting it"):
        h.dispatch({"op": "delete", "id": row["id"], "generation": 1})
    h.workers[row["id"]].proc.code = 0                  # its process ends
    h.poll()
    assert h.registry.row(row["id"])["state"] == "recoverable"
    with pytest.raises(ValueError, match="generation is required"):
        h.dispatch({"op": "delete", "id": row["id"]})
    assert h.dispatch({"op": "delete", "id": row["id"], "generation": 1}) == {"deleted": row["id"]}
    listed = h.dispatch({"op": "list"})
    assert listed == {"sessions": [], "selection": None}
    assert h.registry.data["requests"] == {}            # a replayed create receipt must not point at a missing row
    h.poll()                                            # the worker it held is gone too: no lookup of a missing row
    with pytest.raises(ValueError, match="Unknown conversation"):
        h.dispatch({"op": "rename", "id": row["id"], "title": "x"})
    reloaded = Host(sys.executable, REPO, h.root, worker_factory=FakeWorker, served_model=lambda: None)
    assert reloaded.registry.data["sessions"] == {}     # saved to disk
