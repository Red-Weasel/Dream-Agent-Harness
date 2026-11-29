"""One over-limit reply no longer ends the stdio guard, the server behind it, or the call that asked (DREAM-512)."""
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp.shared.exceptions import MCPError
from mcp.types import ErrorData

from dream import _mcp_stdio_guard as guard
from dream import mcp_client

SMALL = 200     # a frame limit small enough to exceed by hand


def _frame(message):
    return json.dumps(message, separators=(",", ":")).encode() + b"\n"


def _pumped(data, *, limit=SMALL, max_nodes=1000, replies=True):
    """Run the guard's pump over `data` as main() does for one direction; return (frames that came out, raw)."""
    source_read, source_write = os.pipe()
    target_read, target_write = os.pipe()
    stop = threading.Event()
    thread = threading.Thread(target=guard.pump, args=(source_read, target_write, limit, max_nodes, stop, replies))
    thread.start()
    try:
        os.write(source_write, data)
        os.close(source_write)
        thread.join(5)
        assert not thread.is_alive() and stop.is_set()
        os.close(target_write)
        raw = b""
        while chunk := os.read(target_read, 65536):
            raw += chunk
    finally:
        os.close(source_read)
        os.close(target_read)
    return [json.loads(line) for line in raw.splitlines()], raw


OK_1 = {"jsonrpc": "2.0", "id": 1, "result": {}}
OK_3 = {"jsonrpc": "2.0", "id": 3, "result": {"ok": True}}


def test_an_oversized_reply_becomes_an_error_for_its_id_and_later_frames_still_arrive():
    big = _frame({"jsonrpc": "2.0", "id": 2, "result": {"content": [{"type": "text", "text": "x" * 500}]}})
    frames, _ = _pumped(_frame(OK_1) + big + _frame(OK_3))
    assert frames[0] == OK_1 and frames[2] == OK_3 and len(frames) == 3
    assert frames[1] == {"jsonrpc": "2.0", "id": 2, "error": {
        "code": guard.TOO_LARGE_CODE, "message": f"reply too large: {len(big)} bytes; narrow the request",
        "data": {"dream": "reply_too_large", "bytes": len(big)}}}
    assert guard.TOO_LARGE_CODE != -32000       # that code would read as "connection closed" and retire the server


def test_a_reply_that_writes_its_id_last_is_still_answered():
    big = b'{"result":{"text":"' + b"y" * 500 + b'"},"jsonrpc":"2.0","id":"call-7"}\n'
    frames, _ = _pumped(big + _frame(OK_3))
    assert frames[0]["id"] == "call-7" and "reply too large" in frames[0]["error"]["message"]
    assert frames[1] == OK_3


def test_a_reply_with_too_many_values_is_answered_the_same_way():
    crowded = _frame({"jsonrpc": "2.0", "id": 4, "result": {"items": [0] * 40}})
    assert len(crowded) < SMALL
    frames, _ = _pumped(_frame(OK_1) + crowded + _frame(OK_3), max_nodes=30)
    assert [frame["id"] for frame in frames] == [1, 4, 3]
    assert frames[1]["error"]["data"] == {"dream": "reply_too_large", "bytes": len(crowded)}


@pytest.mark.parametrize("unanswerable", [
    {"jsonrpc": "2.0", "id": 9, "method": "sampling/createMessage", "params": {"text": "z" * 500}},   # its own request
    {"jsonrpc": "2.0", "method": "notifications/message", "params": {"data": "z" * 500}},
    {"jsonrpc": "2.0", "result": {"text": "z" * 500}},                                                # no id at all
])
def test_an_oversized_frame_that_is_not_a_reply_is_dropped_and_the_stream_goes_on(unanswerable):
    """A server's own request has an id in ITS numbering: answering it could fail an unrelated call of ours."""
    frames, _ = _pumped(_frame(OK_1) + _frame(unanswerable) + _frame(OK_3))
    assert frames == [OK_1, OK_3]


@pytest.mark.parametrize("garbage", [b"x" * 500 + b"\n", b"[" + b"0," * 40 + b"0]\n", b"{not-json}\n"])
def test_a_stream_that_is_not_json_rpc_is_still_refused(garbage):
    frames, _ = _pumped(_frame(OK_1) + garbage + _frame(OK_3), max_nodes=30)
    assert frames == [OK_1]         # nothing after the refused frame is passed on


def test_requests_to_the_server_keep_the_strict_limit():
    big = _frame({"jsonrpc": "2.0", "id": 2, "result": {"text": "x" * 500}})
    frames, _ = _pumped(_frame(OK_1) + big + _frame(OK_3), replies=False)
    assert frames == [OK_1]


def test_reply_id_reads_only_plain_replies():
    head = b'{"jsonrpc":"2.0","id":12,"result":{"content":[{"type":"text","text":"aaaa'
    assert guard.reply_id(head, b'aaaa"}]}}\n') == 12
    assert guard.reply_id(b'{"jsonrpc":"2.0","id":12,"error":{"code":1,"message":"aaaa', b'aaaa"}}\n') == 12
    assert guard.reply_id(b'{"result":{"text":"aaaa', b'aaaa"},"jsonrpc":"2.0","id":8}\n') == 8
    # a nested object that happens to end the frame is not the frame's id
    assert guard.reply_id(b'{"result":{"text":"aaaa', b'aaaa","inner":{"id":8}}}\n') is None
    assert guard.reply_id(b'{"jsonrpc":"2.0","id":3,"method":"roots/list","params":{"x":"aaaa', b'aaaa"}}\n') is None
    assert guard.reply_id(b'{"method":"notifications/x","params":{"x":"aaaa', b'"},"jsonrpc":"2.0","id":3}\n') is None
    assert guard.reply_id(b'{"jsonrpc":"2.0","id":1.5,"result":{"x":"aaaa', b'aaaa"}}\n') is None
    assert guard.reply_id(b'[{"jsonrpc":"2.0","id":3,"result":{"x":"aaaa', b'aaaa"}}]\n') is None


def test_the_real_guard_keeps_running_after_an_oversized_reply(tmp_path):
    """The whole proxy, at its real 8 MB limit, in front of a stand-in that only writes frames."""
    script = tmp_path / "frames.py"
    script.write_text(
        "import json, sys\n"
        "def send(message):\n"
        "    sys.stdout.write(json.dumps(message) + '\\n')\n"
        "    sys.stdout.flush()\n"
        "send({'jsonrpc': '2.0', 'id': 1, 'result': {}})\n"
        f"send({{'jsonrpc': '2.0', 'id': 2, 'result': {{'text': 'x' * ({guard.LIMIT} + 1)}}}})\n"
        "send({'jsonrpc': '2.0', 'id': 3, 'result': {'ok': True}})\n"
        "sys.stdin.read()\n")
    process = subprocess.Popen([sys.executable, "-I", guard.__file__, sys.executable, "-I", str(script)],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    watchdog = threading.Timer(30, process.kill)
    watchdog.start()
    try:
        frames = [json.loads(process.stdout.readline() or b"null") for _ in range(3)]
        assert frames[0] == OK_1 and frames[2] == OK_3
        assert frames[1]["id"] == 2 and frames[1]["error"]["data"]["bytes"] > guard.LIMIT
        assert "reply too large" in frames[1]["error"]["message"]
        assert process.poll() is None           # the oversized frame did not end it
        process.stdin.close()
        assert process.wait(10) == 0
    finally:
        watchdog.cancel()
        if process.poll() is None:
            process.kill()
            process.wait()
        process.stdout.close()


async def test_the_model_is_told_the_tool_ran_and_to_narrow_the_request():
    stand_in = json.loads(guard.too_large(5, 9_000_000))

    async def call_tool(remote, args):
        raise MCPError.from_error_data(ErrorData(**stand_in["error"]))        # what the SDK raises for the guard's frame
    tool = SimpleNamespace(name="list_strings", input_schema={"type": "object", "properties": {}}, description="")
    wrapped = mcp_client.McpClients()._wrap("big512", SimpleNamespace(call_tool=call_tool), tool)
    result = await wrapped.handler({})
    text = result["content"][0]["text"]
    assert result["is_error"] and text.startswith("big512__list_strings: its reply (9000000 bytes)")
    assert "narrow the request" in text and "check before repeating a call that changes things" in text
    assert "Whether the call took effect is not known" in text and "the tool ran" not in text


STATEFUL = '''
import json, sys
calls = 0
for line in sys.stdin:
    request = json.loads(line)
    if 'id' not in request:
        continue
    if request['method'] == 'initialize':
        result = {'protocolVersion': '2025-11-25', 'capabilities': {'tools': {}},
                  'serverInfo': {'name': 'fixture', 'version': '1'}}
    elif request['method'] == 'tools/list':
        result = {'tools': [{'name': name, 'inputSchema': {'type': 'object'}} for name in ('big', 'count')]}
    elif request['method'] == 'tools/call':
        calls += 1
        text = 'x' * (LIMIT + 1) if request['params']['name'] == 'big' else str(calls)
        result = {'content': [{'type': 'text', 'text': text}]}
    else:
        result = {}
    print(json.dumps({'jsonrpc': '2.0', 'id': request['id'], 'result': result}), flush=True)
'''


async def test_a_very_large_reply_no_longer_costs_the_server_or_what_it_holds(tmp_path):
    """Through the real client, supervisor and guard: the stand-in keeps a counter, as rea keeps open binaries."""
    script = tmp_path / "stateful.py"
    script.write_text(STATEFUL.replace("LIMIT", str(guard.LIMIT)))
    clients = mcp_client.McpClients()
    tools, warnings = await clients.start([{"name": "state512", "command": sys.executable, "args": [str(script)]}])
    try:
        assert not warnings
        by = {tool.name: tool for tool in tools}
        refused = await by["state512__big"].handler({})
        text = refused["content"][0]["text"]
        assert refused["is_error"] and "was dropped" in text and "narrow the request" in text
        assert "check before repeating a call that changes things" in text
        counted = await by["state512__count"].handler({})
        assert counted == {"content": [{"type": "text", "text": "2"}], "is_error": False}    # same process: it remembers
        assert clients._restarts == {} and clients._serving("state512")
    finally:
        await clients.stop()
