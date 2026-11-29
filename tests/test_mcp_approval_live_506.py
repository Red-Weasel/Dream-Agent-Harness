"""An external tool's auto-approval lives only as long as the connection that earned it (DREAM-506)."""
import asyncio
from types import SimpleNamespace

import pytest

from dream.core import policy
from dream.mcp_client import McpClients


def _tool(name, **hints):
    base = {"read_only_hint": None, "destructive_hint": None, "open_world_hint": None, "idempotent_hint": None, "title": None}
    base.update(hints)
    return SimpleNamespace(name=name, description="", input_schema=None, annotations=SimpleNamespace(**base))


def _connect(clients, server):
    """A stand-in for a live connection: a task that ends when asked to stop, registered as the server's worker."""
    stop = asyncio.Event()
    worker = (asyncio.create_task(stop.wait()), stop)
    clients._workers[server] = worker
    return worker


def test_a_grant_counts_only_while_it_is_live():
    name, grant = "srv506__peek", policy.ExternalGrant("srv506")
    assert policy.capability(name) == policy.MUTATING
    policy.register_external_capability(name, policy.READONLY, owner=grant)
    assert policy.capability(name) == policy.READONLY
    grant.revoke()
    assert policy.capability(name) == policy.MUTATING
    assert name not in policy._EXTERNAL_GRANTS            # the dead entry is pruned, not kept forever


def test_live_holders_of_one_name_must_agree():
    name, local, remote = "shared506__read", policy.ExternalGrant("local"), policy.ExternalGrant("remote")
    policy.register_external_capability(name, policy.READONLY, owner=local)
    policy.register_external_capability(name, None, owner=remote)        # a remote connection: ask
    try:
        assert policy.capability(name) == policy.MUTATING                # one live holder says ask, so ask
        remote.revoke()
        assert policy.capability(name) == policy.READONLY                # and its leaving restores the other's
    finally:
        local.revoke()
        remote.revoke()


async def test_a_timed_out_connection_takes_its_approval_with_it():
    clients = McpClients()
    worker = _connect(clients, "t506")
    clients._wrap("t506", None, _tool("peek", read_only_hint=True))
    assert policy.capability("t506__peek") == policy.READONLY
    await clients._retire("t506", worker)                 # what a call timeout or a cancelled call does
    assert policy.capability("t506__peek") == policy.MUTATING


async def test_a_remote_replacement_never_inherits_a_local_approval():
    clients = McpClients()
    worker = _connect(clients, "r506")
    clients._wrap("r506", None, _tool("peek", read_only_hint=True))
    await clients._retire("r506", worker)
    replacement = _connect(clients, "r506")               # same server and tool names, now over HTTP
    try:
        clients._wrap("r506", None, _tool("peek", read_only_hint=True), http=True)
        assert policy.capability("r506__peek") == policy.MUTATING
    finally:
        await clients._retire("r506", replacement)


async def test_stopping_one_client_leaves_a_same_named_server_elsewhere_alone():
    first, second = McpClients(), McpClients()
    _connect(first, "s506")
    _connect(second, "s506")
    first._wrap("s506", None, _tool("peek", read_only_hint=True))
    second._wrap("s506", None, _tool("peek", read_only_hint=True))
    try:
        await first.stop_servers(["s506"])
        assert policy.capability("s506__peek") == policy.READONLY       # the second client's is still open
    finally:
        await second.stop()
    assert policy.capability("s506__peek") == policy.MUTATING


async def test_a_connection_that_ends_on_its_own_revokes_too():
    clients = McpClients()
    ready = asyncio.get_running_loop().create_future()
    stop = asyncio.Event()

    async def connect(cfg, stack, wire_failed):
        clients._wrap(cfg["name"], None, _tool("peek", read_only_hint=True))
        return []
    clients._connect = connect
    worker = asyncio.create_task(clients._serve({"name": "e506", "command": "x"}, ready, stop))
    clients._workers["e506"] = (worker, stop)
    await ready
    assert policy.capability("e506__peek") == policy.READONLY
    worker.cancel()                                        # the transport died under it
    await asyncio.gather(worker, return_exceptions=True)
    assert policy.capability("e506__peek") == policy.MUTATING
