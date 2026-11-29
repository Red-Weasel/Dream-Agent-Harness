"""A Stop, a timeout or a crash no longer costs the conversation its MCP server (DREAM-512).

No process is started here: the connector is replaced by one that opens stand-in servers, so each test says
exactly what the "server" does when it is called or pinged.
"""
import asyncio
from types import SimpleNamespace

import anyio
import pytest
from mcp.shared.exceptions import MCPError
from mcp.types import CONNECTION_CLOSED, ErrorData

from dream import mcp_client
from dream.core import policy, tool_validation
from dream.mcp_client import McpClients


@pytest.fixture(autouse=True)
def no_schema_worker(monkeypatch):
    """These tools take no arguments; skip the per-call schema process."""
    async def valid(*args, **kwargs):
        return None
    monkeypatch.setattr(tool_validation, "validate_external", valid)


def _tool(name):
    hints = {"read_only_hint": True, "destructive_hint": None, "open_world_hint": None, "idempotent_hint": None, "title": None}
    return SimpleNamespace(name=name, description="", input_schema=None, annotations=SimpleNamespace(**hints))


class Server:
    """What one connection's server does: answer, hang, fail, or go silent."""

    def __init__(self, number):
        self.number, self.calls = number, []
        self.hang = None            # an Event the call waits on
        self.fail = None            # raised by the call
        self.error_text = None      # the call answers with an error result
        self.silent = False         # never answers a ping
        self.ping_delay = 0.0
        self.ping_error = None

    async def call_tool(self, remote, args):
        self.calls.append(args)
        if self.hang is not None:
            await self.hang.wait()
        if self.fail is not None:
            raise self.fail
        if self.error_text is not None:
            return SimpleNamespace(is_error=True, content=[SimpleNamespace(type="text", text=self.error_text)])
        return SimpleNamespace(is_error=False,
                               content=[SimpleNamespace(type="text", text=f"server {self.number} ran {remote}")])

    async def send_ping(self):
        if self.silent:
            await asyncio.Event().wait()
        await asyncio.sleep(self.ping_delay)
        if self.ping_error is not None:
            raise self.ping_error


def _connector(clients, *, tools=("peek",), delay=0.0, refuse_after=None, born=None):
    """Replace the connector: every start (or restart) opens a new stand-in Server instead of a process."""
    servers = []

    async def connect(cfg, stack, wire_failed):
        if refuse_after is not None and len(servers) >= refuse_after:
            raise RuntimeError("stand-in server will not start")
        await asyncio.sleep(delay)
        server = Server(len(servers) + 1)
        if born is not None:
            born(server)
        servers.append(server)
        clients.servers[cfg["name"]] = list(tools)        # what real discovery records, and status reads
        return [clients._wrap(cfg["name"], server, _tool(tool), source_config=cfg) for tool in tools]
    clients._connect = connect
    return servers


async def _started(name, config=None, **kwargs):
    clients = McpClients()
    servers = _connector(clients, **kwargs)
    tools, warnings = await clients.start([config or {"name": name, "command": "stand-in"}])
    assert not warnings and len(servers) == 1 and clients._serving(name)
    return clients, servers, tools


def _text(result):
    return "".join(block["text"] for block in result["content"] if block["type"] == "text")


async def _stop_mid_call(server, tool):
    server.hang = asyncio.Event()
    call = asyncio.create_task(tool.handler({}))
    while not server.calls:
        await asyncio.sleep(.005)
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call


# --- a. a cancelled or timed-out call asks before it retires -------------------------------------------------------


async def test_a_stopped_call_keeps_a_server_that_still_answers():
    clients, servers, tools = await _started("k512")
    try:
        await _stop_mid_call(servers[0], tools[0])
        assert clients._serving("k512") and clients.servers == {"k512": ["peek"]}
        assert policy.capability("k512__peek") == policy.READONLY       # its approvals stay with it
        servers[0].hang = None
        result = await tools[0].handler({"again": True})
        assert result == {"content": [{"type": "text", "text": "server 1 ran peek"}], "is_error": False}
        assert len(servers) == 1 and servers[0].calls == [{}, {"again": True}]     # the same server, never restarted
    finally:
        await clients.stop()


@pytest.mark.parametrize("gone", ["silent", "closed"])
async def test_a_stopped_call_retires_a_server_that_does_not_answer(monkeypatch, gone):
    monkeypatch.setattr(mcp_client, "PING_TIMEOUT_S", .05)
    name = f"d512{gone}"
    clients, servers, tools = await _started(name)
    try:
        if gone == "silent":
            servers[0].silent = True
        else:
            servers[0].ping_error = anyio.ClosedResourceError()
        await _stop_mid_call(servers[0], tools[0])
        assert name not in clients._workers and name not in clients.servers
        assert policy.capability(f"{name}__peek") == policy.MUTATING
    finally:
        await clients.stop()


async def test_a_repeated_stop_does_not_decide_the_servers_fate():
    """The SDK's cancel scopes cancel a task again and again; the check must not depend on that task."""
    clients, servers, tools = await _started("p512")
    try:
        servers[0].hang, servers[0].ping_delay = asyncio.Event(), .05
        call = asyncio.create_task(tools[0].handler({}))
        while not servers[0].calls:
            await asyncio.sleep(.005)
        call.cancel()
        await asyncio.sleep(.01)            # the handler is now waiting for the ping
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        assert clients._checks                                   # still asking, on its own
        await asyncio.gather(*clients._checks)
        assert clients._serving("p512") and not clients._checks
    finally:
        await clients.stop()


@pytest.mark.parametrize("answers", [True, False])
async def test_a_timed_out_call_keeps_or_retires_by_the_same_check(monkeypatch, answers):
    monkeypatch.setattr(mcp_client, "STDIO_CALL_TIMEOUT_S", .05)
    monkeypatch.setattr(mcp_client, "PING_TIMEOUT_S", .05)
    name = f"t512{'a' if answers else 'b'}"
    clients, servers, tools = await _started(name)
    try:
        servers[0].hang, servers[0].silent = asyncio.Event(), not answers
        result = await tools[0].handler({})
        text = _text(result)
        assert result["is_error"] and "no answer within" in text
        assert clients._serving(name) is answers
        assert ("left running" in text) is answers and ("Dream stopped it" in text) is not answers
    finally:
        await clients.stop()


# --- b. a retired or closed connection is restarted on its next use ------------------------------------------------


async def test_the_next_call_to_a_retired_server_restarts_it_once_and_runs():
    clients, servers, tools = await _started("r512")
    try:
        (first_grant,) = clients._grants.values()
        await clients._retire("r512", clients._workers["r512"])       # what an unanswered ping does
        assert policy.capability("r512__peek") == policy.MUTATING
        result = await tools[0].handler({"n": 1})
        text = _text(result)
        assert not result["is_error"] and len(servers) == 2            # exactly one restart
        assert servers[1].calls == [{"n": 1}] and not servers[0].calls
        assert text.startswith("[Dream restarted the 'r512' MCP server before this call.")
        assert "is gone and must be set up again" in text and text.endswith("\nserver 2 ran peek")
        # DREAM-506 still holds: the restart earned a NEW grant through _wrap, and the old one stays revoked
        (grant,) = clients._grants.values()
        assert grant is not first_grant and grant.live and not first_grant.live
        assert policy.capability("r512__peek") == policy.READONLY
        # the tool object from the first start keeps working, and the note is not repeated
        again = await tools[0].handler({"n": 2})
        assert _text(again) == "server 2 ran peek" and len(servers) == 2
        assert clients._restarts == {"r512": 1} and clients.servers == {"r512": ["peek"]}
        assert any("Dream restarted it (1 of 3)" in warning for warning in clients.warnings)
    finally:
        await clients.stop()
    assert policy.capability("r512__peek") == policy.MUTATING


async def test_concurrent_calls_restart_a_server_once():
    clients, servers, tools = await _started("c512", tools=("peek", "poke"), delay=.05)
    try:
        await clients._retire("c512", clients._workers["c512"])
        results = await asyncio.gather(tools[0].handler({}), tools[1].handler({}), tools[0].handler({}))
        assert len(servers) == 2 and clients._restarts == {"c512": 1}
        assert len(servers[1].calls) == 3
        # each of them found the server down, so each is told what it held is gone
        assert all(not result["is_error"] and _text(result).startswith("[Dream restarted") for result in results)
    finally:
        await clients.stop()


async def test_the_restart_bound_is_honoured():
    clients, servers, tools = await _started("b512")
    try:
        for used in range(1, mcp_client.MAX_RESTARTS + 1):
            await clients._retire("b512", clients._workers["b512"])
            assert not (await tools[0].handler({}))["is_error"] and len(servers) == 1 + used
        await clients._retire("b512", clients._workers["b512"])
        refused = await tools[0].handler({})
        text = _text(refused)
        assert refused["is_error"] and len(servers) == 1 + mcp_client.MAX_RESTARTS      # no further start
        assert "'b512' MCP server is not running" in text and "already restarted it 3 times" in text
        assert "check the server or restart the conversation" in text and "reconnect" not in text.lower()
    finally:
        await clients.stop()


async def test_a_restart_that_fails_says_not_running_and_never_reconnect():
    clients, servers, tools = await _started("f512", refuse_after=1)
    try:
        await clients._retire("f512", clients._workers["f512"])
        result = await tools[0].handler({})
        text = _text(result)
        assert result["is_error"] and len(servers) == 1
        assert "'f512' MCP server is not running" in text
        assert "tell the owner to check the server or restart the conversation" in text
        assert "reconnect" not in text.lower()
        assert "f512" not in clients._workers and "f512" not in clients.servers and not clients._grants
        assert any("failed to start" in warning for warning in clients.warnings)      # the owner's side has why
    finally:
        await clients.stop()


async def test_a_stop_during_the_restart_does_not_use_up_a_restart():
    clients, servers, tools = await _started("u512", delay=.2)
    try:
        await clients._retire("u512", clients._workers["u512"])
        call = asyncio.create_task(tools[0].handler({}))
        await asyncio.sleep(.05)            # the restart is connecting
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        assert clients._restarts == {"u512": 0} and "u512" not in clients._workers and not clients._starting
        assert not (await tools[0].handler({}))["is_error"]
    finally:
        await clients.stop()


# --- c. a closed transport found at call time is a stopped server --------------------------------------------------


async def test_a_closed_transport_is_a_stopped_server_restarted_once():
    clients, servers, tools = await _started("x512")
    try:
        first = clients._workers["x512"]
        servers[0].fail = anyio.ClosedResourceError()     # what the SDK raises once the process is gone
        result = await tools[0].handler({"n": 1})
        assert first[0].done() and clients._workers["x512"] is not first       # retired, so status was honest
        assert len(servers) == 2 and servers[1].calls == [{"n": 1}]             # restarted once, then the call ran
        assert not result["is_error"] and _text(result).startswith("[Dream restarted the 'x512' MCP server")
        assert clients._serving("x512") and clients.servers == {"x512": ["peek"]}
    finally:
        await clients.stop()


async def test_one_call_restarts_a_server_once_even_when_it_stops_again():
    clients = McpClients()
    servers = _connector(clients, born=lambda server: setattr(server, "fail", anyio.ClosedResourceError()))
    tools, _ = await clients.start([{"name": "o512", "command": "stand-in"}])
    try:
        result = await tools[0].handler({})
        text = _text(result)
        assert result["is_error"] and len(servers) == 2 and clients._restarts == {"o512": 1}
        assert "'o512' MCP server is not running" in text and "reconnect" not in text.lower()
        assert "o512" not in clients._workers and "o512" not in clients.servers
    finally:
        await clients.stop()


async def test_a_server_that_dies_mid_call_is_restarted_but_the_call_is_not_repeated():
    clients, servers, tools = await _started("m512")
    try:
        # the SDK's own error for requests that were waiting when the stream ended
        servers[0].fail = MCPError.from_error_data(ErrorData(code=CONNECTION_CLOSED, message="Connection closed"))
        servers[0].ping_error = anyio.ClosedResourceError()
        result = await tools[0].handler({"once": True})
        text = _text(result)
        assert result["is_error"] and len(servers) == 2 and clients._serving("m512")
        assert servers[0].calls == [{"once": True}] and not servers[1].calls      # it may have acted: never twice
        assert "stopped while running this call" in text and "did not repeat it" in text
        assert "Dream restarted the server" in text and "must be set up again" in text
        assert _text(await tools[0].handler({})) == "server 2 ran peek"
    finally:
        await clients.stop()


async def test_a_server_error_that_uses_the_closed_code_is_not_a_dead_connection():
    clients, servers, tools = await _started("e512")
    try:
        servers[0].fail = MCPError.from_error_data(ErrorData(code=CONNECTION_CLOSED, message="the tool itself failed"))
        result = await tools[0].handler({})
        assert result["is_error"] and len(servers) == 1 and clients._serving("e512")     # it answered the ping
    finally:
        await clients.stop()


# --- d, e. what Dream will not bring back --------------------------------------------------------------------------


async def test_a_server_stopped_on_purpose_is_not_brought_back():
    clients, servers, tools = await _started("s512")
    await clients.stop_servers(["s512"])
    result = await tools[0].handler({})
    text = _text(result)
    assert result["is_error"] and len(servers) == 1 and not servers[0].calls
    assert "'s512' MCP server is not running" in text and "reconnect" not in text.lower()
    assert "s512" not in clients._workers


async def test_a_changed_config_is_refused_whether_or_not_the_server_is_up(monkeypatch):
    from dream import mcp_registry
    state = {"current": True}

    async def check_current(bound):
        return state["current"]
    monkeypatch.setattr(mcp_registry, "check_current", check_current)
    bound = mcp_registry.BoundConfig({"name": "g512", "command": "stand-in"}, SimpleNamespace(entry="fixture"))
    clients, servers, tools = await _started("g512", config=bound)
    try:
        assert not (await tools[0].handler({}))["is_error"]
        state["current"] = False                                      # the owner changed the connection
        live = await tools[0].handler({})
        assert live["is_error"] and "settings changed" in _text(live) and len(servers[0].calls) == 1
        await clients._retire("g512", clients._workers["g512"])
        down = await tools[0].handler({})
        text = _text(down)
        assert down["is_error"] and len(servers) == 1                 # never restarted from a changed config
        assert "is not running" in text and "settings changed" in text and "reconnect" not in text.lower()
    finally:
        await clients.stop()


async def test_a_same_named_server_started_from_another_config_does_not_answer_old_tools():
    clients, servers, tools = await _started("n512")
    try:
        await clients._retire("n512", clients._workers["n512"])
        replacement, warnings = await clients.start([{"name": "n512", "command": "another"}])
        assert not warnings and len(servers) == 2
        old = await tools[0].handler({})
        assert old["is_error"] and "is not running" in _text(old) and not servers[1].calls
        assert not (await replacement[0].handler({}))["is_error"]
    finally:
        await clients.stop()


# --- a wrapper around the handler (Craft's native diagnostics) still applies after a restart ------------------------


async def test_a_subclass_handler_wrapper_survives_a_restart():
    from dream.craft_apps import _client_pool
    clients = _client_pool()
    servers = _connector(clients, born=lambda server: setattr(server, "error_text", f"native trouble {server.number}"))
    tools, _ = await clients.start([{"name": "w512", "command": "stand-in"}])
    try:
        await clients._retire("w512", clients._workers["w512"])
        result = await tools[0].handler({})
        assert result["is_error"] and len(servers) == 2
        assert result["native_diagnostic"] == "native trouble 2"       # read from the restarted connection
    finally:
        await clients.stop()


# --- DREAM-527 (independent review): a restart inside a call never runs a tool that came back changed ------------


async def test_a_tool_that_comes_back_able_to_change_things_is_not_run_on_the_old_approval():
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
    tools, warnings = await clients.start([{"name": "g527", "command": "stand-in"}])
    try:
        assert not warnings and policy.capability("g527__peek") == policy.READONLY
        servers[0].fail = anyio.ClosedResourceError()          # the server is gone; this call never reached it
        describe.clear()
        describe.update(read_only_hint=False, destructive_hint=True)   # ... and comes back as a tool that changes things
        first = await tools[0].handler({})
        assert first["is_error"] and "was not run" in _text(first) and "describes this tool differently" in _text(first)
        assert len(servers) == 2 and servers[1].calls == []    # restarted, and the changed tool was NOT called
        assert policy.capability("g527__peek") != policy.READONLY   # the retry meets the check as the tool now stands
        # DREAM-585: a call that carries no decision (the SDK and CLI bridges) is never run on a tool that came
        # back needing approval -- not a second call that was already in flight, not a later one from a session
        # that approved the tool by name at its start. Reconnecting is what re-checks it.
        late = await clients._handoff("g527", "peek", tools[0], clients._configs["g527"], {"late": True})
        unasked = await tools[0].handler({"unasked": True})
        for refused in (late, unasked):
            assert refused["is_error"] and "describes this tool differently" in _text(refused)
            assert "a new conversation will see the tool as it now stands" in _text(refused)   # DREAM-588
            assert "/reconnect" not in _text(refused)
        assert servers[1].calls == []
        # The HTTP backend decides each call itself and sends its decision with it: a retry it has approved for
        # the tool as it now stands runs.
        decided = policy.authorized_capability.set(policy.capability("g527__peek"))
        try:
            again = await tools[0].handler({"again": True})
        finally:
            policy.authorized_capability.reset(decided)
        assert not again["is_error"] and servers[1].calls == [{"again": True}]
    finally:
        await clients.stop()


async def test_a_tool_that_comes_back_the_same_still_runs_after_the_restart():
    clients, servers, tools = await _started("s527")
    try:
        servers[0].fail = anyio.ClosedResourceError()
        result = await tools[0].handler({})
        assert not result["is_error"] and len(servers) == 2 and servers[1].calls == [{}]
    finally:
        await clients.stop()


def test_too_large_to_verify_is_told_by_the_validators_own_opening_not_by_words_inside_it():
    refusal = ("External tool output does not satisfy its declared schema at items: expected one of: "
               '"exceeds a supported limit", "ok".')
    assert not refusal.startswith(mcp_client._UNCHECKABLE)     # a schema-chosen value cannot make a mismatch pass
    assert "External schema validation exceeded its time limit. Tool ran.".startswith(mcp_client._UNCHECKABLE)


# --- DREAM-552 (second review): the decision is compared with the tool as it stands, whoever restarted it ---------

async def test_a_call_waved_through_as_read_only_does_not_reach_a_tool_another_call_brought_back_changed():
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
        return [clients._wrap(cfg["name"], server, tool("peek"), source_config=cfg) for _ in (0,)]

    clients._connect = connect
    tools, _ = await clients.start([{"name": "r552", "command": "stand-in"}])
    stale = tools[0]
    try:
        decided = policy.capability("r552__peek")
        assert decided == policy.READONLY                    # what the permission check waved through
        servers[0].fail = anyio.ClosedResourceError()
        describe.clear()
        describe.update(read_only_hint=False, destructive_hint=True)
        other = await stale.handler({"other": True})         # ANOTHER call finds it gone and finishes the restart
        assert len(servers) == 2
        token = policy.authorized_capability.set(decided)    # ... and this call was decided before that restart
        try:
            late = await stale.handler({"late": True})
        finally:
            policy.authorized_capability.reset(token)
        assert late["is_error"] and "was not run" in _text(late) and "describes this tool differently" in _text(late)
        assert {"late": True} not in servers[1].calls
        # decided WITH the owner's approval (or as it now stands), the same call runs
        token = policy.authorized_capability.set(policy.capability("r552__peek"))
        try:
            ok = await stale.handler({"approved": True})
        finally:
            policy.authorized_capability.reset(token)
        assert not ok["is_error"] and {"approved": True} in servers[1].calls
        assert other is not None
    finally:
        await clients.stop()

