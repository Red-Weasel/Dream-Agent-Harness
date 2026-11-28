"""DREAM-432: Recover reopens a local-model conversation on the local model loaded now (the owner had loaded another
model, and every Recover failed with "The running model changed or stopped" and a blank page); with no local model
loaded it says so before spending an attempt; a process that ended reports its own startup reason instead of the
generic line; a cloud conversation recovers exactly as before. Model-free: a stand-in worker and a stand-in for the
loaded model, on the real Host and Registry."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from dream.workspaces.host import ENDED, Host

REPO = Path(__file__).resolve().parents[1]


class Proc:
    pid = 2 ** 22 + 12345          # no such process: nothing for the host to fence or adopt

    def __init__(self):
        self.code = None

    def poll(self):
        return self.code


class FakeWorker:
    def __init__(self, command, workspace, env):
        self.command, self.env, self.proc, self.identity = command, env, Proc(), None

    def read(self):
        pass

    def close(self):
        pass


@pytest.fixture
def host(tmp_path):
    loaded = {"model": "Qwen3.8-Flash-Next"}
    ws = tmp_path / "project"
    ws.mkdir()
    h = Host(sys.executable, REPO, tmp_path / "state", worker_factory=FakeWorker, served_model=lambda: loaded["model"])
    return h, ws, loaded


def launch_dir(h, row):
    return h.root / "sessions" / row["id"] / str(row["generation"])


def end(h, row, status=None):
    """The conversation's process exits (code 1), having written this startup status."""
    if status is not None:
        (launch_dir(h, row) / "startup-status.json").write_text(json.dumps(status))
    h.workers[row["id"]].proc.code = 1
    h.poll()
    return h.registry.public(h.registry.row(row["id"]))


def test_a_local_conversation_recovers_on_the_model_loaded_now(host):
    h, ws, loaded = host
    row = h.dispatch({"op": "create", "request": {"workspace": str(ws), "choice": {
        "kind": "attach", "provider": "machx", "model": "Qwen3.8-Flash-Next", "local_options": {"ctx": 65536}}}})
    assert row["model"] == "Qwen3.8-Flash-Next" and row["generation"] == 1
    ended = end(h, row, {"state": "error", "message": "The running model changed or stopped. Refresh and select it again."})
    assert ended["state"] == "recoverable"
    assert ended["error"] == "It could not open: The running model changed or stopped. Refresh and select it again."

    loaded["model"] = None                                                        # nothing loaded: said, no attempt spent
    with pytest.raises(ValueError, match="No local model is running. Choose an agent to continue this conversation with"):
        h.dispatch({"op": "recover", "id": row["id"], "generation": 1})
    assert h.registry.row(row["id"])["generation"] == 1

    loaded["model"] = "DeepSeek-V4.1-Flash"                                       # another model loaded: continue on it
    recovered = h.dispatch({"op": "recover", "id": row["id"], "generation": 1})
    assert (recovered["generation"], recovered["model"], recovered["state"]) == (2, "DeepSeek-V4.1-Flash", "starting")
    sent = json.loads((launch_dir(h, recovered) / "request.json").read_text())
    assert sent["choice"] == {"kind": "attach", "provider": "machx", "model": "DeepSeek-V4.1-Flash"}  # old load settings dropped
    assert h.registry.row(row["id"])["request"]["choice"]["model"] == "DeepSeek-V4.1-Flash"            # and kept for the next time

    assert end(h, recovered)["error"] == ENDED                                    # no status written: the generic line


def test_the_same_model_and_a_cloud_conversation_recover_unchanged(host):
    h, ws, loaded = host
    local = h.dispatch({"op": "create", "request": {"workspace": str(ws), "choice": {
        "kind": "attach", "provider": "machx", "model": "Qwen3.8-Flash-Next", "local_options": {"ctx": 65536}}}})
    end(h, local)
    again = h.dispatch({"op": "recover", "id": local["id"], "generation": 1})
    sent = json.loads((launch_dir(h, again) / "request.json").read_text())
    assert sent["choice"]["local_options"] == {"ctx": 65536} and again["model"] == "Qwen3.8-Flash-Next"

    def no_lookup():
        raise AssertionError("a cloud conversation never asks which local model is loaded")

    h.served_model = no_lookup
    cloud = h.dispatch({"op": "create", "request": {"workspace": str(ws), "choice": {
        "kind": "provider", "provider": "anthropic", "model": "claude-opus-5-5"}}})
    end(h, cloud)
    back = h.dispatch({"op": "recover", "id": cloud["id"], "generation": 1})
    assert (back["generation"], back["model"]) == (2, "claude-opus-5-5")


def test_any_conversation_continues_with_the_agent_chosen_for_it(host):
    """The owner's rule: a conversation is a working session; with no local model running it continues in Claude
    Code, Codex, Grok... -- the same conversation (id, history source), its earlier settings left behind."""
    h, ws, loaded = host
    loaded["model"] = None
    row = h.dispatch({"op": "create", "request": {"workspace": str(ws), "choice": {
        "kind": "attach", "provider": "machx", "model": "Qwen3.8-Flash-Next", "local_options": {"ctx": 65536}}}})
    end(h, row)
    moved = h.dispatch({"op": "recover", "id": row["id"], "generation": 1, "effort": "high",
                        "choice": {"kind": "provider", "provider": "anthropic", "model": "claude-opus-5-5"}})
    assert (moved["id"], moved["generation"], moved["provider"], moved["model"], moved["transport"], moved["effort"]) == (
        row["id"], 2, "anthropic", "claude-opus-5-5", "native", "high")
    sent = json.loads((launch_dir(h, moved) / "request.json").read_text())
    assert sent["choice"] == {"kind": "provider", "provider": "anthropic", "model": "claude-opus-5-5"} and sent["effort"] == "high"
    end(h, moved)
    with pytest.raises(ValueError, match="Open an explicit provider or attach"):     # a choice create would refuse
        h.dispatch({"op": "recover", "id": row["id"], "generation": 2, "choice": {"kind": "local", "provider": "machx"}})
    assert h.registry.row(row["id"])["generation"] == 2                            # nothing spent on a refused choice
