"""DREAM-629 and 630: Codex review 14b. (The shell wrapper cases of 629 are in test_readonly_patterns_623.py; the
mission write that created a file is a case of test_mission_known_outcomes_608.py.)"""
from types import SimpleNamespace

from dream.core import plan_store
from dream.workspaces import host as host_module


# --- 5: whose plan the folder's PLAN.md is ----------------------------------------------------------------------

def test_a_resumed_conversation_is_not_given_a_plan_a_later_one_took_over(tmp_path):
    workspace = tmp_path / "project"
    workspace.mkdir()
    first = plan_store.plan_path(workspace, "session-a", create=True)
    first.write_text("# A's plan\n")
    assert plan_store.saved_plan(workspace, "session-a", "reader") is None      # A is live and holds it
    plan_store.release("session-a")
    assert plan_store.saved_plan(workspace, "session-a", "reader") == workspace / "PLAN.md"   # still A's
    second = plan_store.plan_path(workspace, "session-b", create=True)
    assert second == workspace / "PLAN.md"
    second.write_text("# B's plan\n")
    plan_store.release("session-b")
    assert plan_store.saved_plan(workspace, "session-a", "reader") is None        # B's words are in it now
    assert plan_store.saved_plan(workspace, "session-b", "reader") == workspace / "PLAN.md"
    assert not (workspace / ".dream").exists()                                    # nothing was added to the folder


def test_a_plan_from_before_the_record_was_kept_is_quoted_as_before(tmp_path):
    workspace = tmp_path / "project"
    workspace.mkdir()
    (workspace / "PLAN.md").write_text("# an old plan\n")
    assert plan_store.saved_plan(workspace, "long-ago", "reader") == workspace / "PLAN.md"


def test_only_taking_the_plan_to_write_it_records_a_writer(tmp_path):
    workspace = tmp_path / "project"
    workspace.mkdir()
    (workspace / "PLAN.md").write_text("# someone's plan\n")
    assert plan_store.plan_path(workspace, "just-reading") == workspace / "PLAN.md"     # read, not written
    plan_store.release("just-reading")
    assert plan_store.saved_plan(workspace, "long-ago", "reader") == workspace / "PLAN.md"


# --- 6: descendants a leftover Stop could not signal -------------------------------------------------------------

def _host(alive):
    host = host_module.Host.__new__(host_module.Host)
    host.left_behind = {}
    host.registry = SimpleNamespace(update=lambda row, **fields: row.update(fields))
    host.leftover_stopping = False
    return host


def test_descendants_are_said_even_when_the_process_itself_had_just_gone(monkeypatch):
    saved, child = {"pid": 4001, "start": 1}, {"pid": 4002, "start": 2}
    why = next(iter(host_module._LEFT_WHY))
    monkeypatch.setattr(host_module, "leftover_refusal", lambda *a: None)
    monkeypatch.setattr(host_module.Worker, "signal_tree", staticmethod(lambda pid, birth: [(saved, "gone"), (child, why)]))
    monkeypatch.setattr(host_module, "orphan_alive", lambda birth: birth == child)
    host = _host(None)
    row = {"id": "c1", "worker_identity": saved, "worker_mark": "m"}
    host._stop_leftover(row)
    assert row["error"].startswith(host_module.ORPHAN_GONE) and "process 4002" in row["error"]
    assert host_module.LEFT_RUNNING in row["error"]


def test_a_second_stop_does_not_forget_a_survivor_it_can_no_longer_find(monkeypatch):
    survivor, other = {"pid": 5002, "start": 2}, {"pid": 5003, "start": 3}
    why = next(iter(host_module._LEFT_WHY))
    alive = {5002, 5003}
    monkeypatch.setattr(host_module, "orphan_alive", lambda birth: birth["pid"] in alive)
    host = _host(None)
    assert "process 5002" in host._left_running("c1", [(survivor, why)])
    said = host._left_running("c1", [(other, why)])              # the survivor is no longer under the root
    assert "process 5002" in said and "process 5003" in said
    alive.discard(5002)                                           # seen gone: forgotten
    said = host._left_running("c1", [])
    assert "process 5002" not in said and "process 5003" in said


# --- 2: a restarted server's tool that lost its read-only mark ----------------------------------------------------

async def test_a_tool_that_comes_back_without_its_read_only_mark_is_not_run_on_the_unasked_answer():
    """Plan mode runs only what the server itself marks read-only (DREAM-615). "Safe to repeat" is the same
    no-approval class in every other mode, so the class alone did not notice the mark had gone."""
    import anyio
    from dream.core import policy
    from dream.mcp_client import McpClients
    from test_mcp_restart_512 import Server, _text

    clients = McpClients()
    servers, describe = [], {"read_only_hint": True}

    def tool(name):
        hints = {"read_only_hint": None, "destructive_hint": None, "open_world_hint": None, "idempotent_hint": None,
                 "title": None, **describe}
        return SimpleNamespace(name=name, description="", input_schema=None, annotations=SimpleNamespace(**hints))

    async def connect(cfg, stack, wire_failed):
        server = Server(len(servers) + 1)
        servers.append(server)
        clients.servers[cfg["name"]] = ["peek"]
        return [clients._wrap(cfg["name"], server, tool("peek"), source_config=cfg)]

    clients._connect = connect
    tools, warnings = await clients.start([{"name": "g630", "command": "stand-in"}])
    try:
        assert not warnings and policy.capability("g630__peek") == policy.READONLY
        assert policy.decide("g630__peek", {}, "plan", ".")[0] == "allow"
        servers[0].fail = anyio.ClosedResourceError()
        describe.clear()        # it comes back "safe to repeat", no longer marked read-only: still no approval needed
        describe.update(destructive_hint=False, open_world_hint=False, idempotent_hint=True)
        first = await tools[0].handler({})
        assert first["is_error"] and "no longer marks it read-only" in _text(first)
        assert len(servers) == 2 and servers[1].calls == []
        assert policy.capability("g630__peek") in policy.AUTO_CAPS          # the class did not change ...
        assert policy.decide("g630__peek", {}, "plan", ".")[0] == "deny"     # ... and plan mode now refuses it
    finally:
        await clients.stop()
