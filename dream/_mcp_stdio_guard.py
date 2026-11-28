"""Independent bounded newline proxy inside Dream's process-tree supervisor.

Only complete bounded frames reach the SDK. Child stderr is intentionally not
forwarded: external diagnostics may contain credentials or arbitrary bodies.
This helper uses only the standard library and runs with Python isolated mode.
"""
import json
import os
import importlib.util
from pathlib import Path
import re
import subprocess
import sys
import threading

# Isolated mode omits the script directory from sys.path. Load only this exact
# owned stdlib-only sibling; never import from the current working directory.
_spec = importlib.util.spec_from_file_location("_dream_mcp_wire_json", Path(__file__).with_name("_mcp_wire_json.py"))
_wire = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_wire)
LIMIT = _wire.MAX_FRAME_BYTES
REQUEST_LIMIT = _wire.MAX_REQUEST_BYTES


# DREAM-512: one reply over a limit used to end this proxy, and with it the server and everything it held (open
# targets, sessions). An over-limit REPLY is now answered in the server's place -- a JSON-RPC error for the same
# id -- and the proxy keeps running. Of a frame too long to hold, only its first bytes (where "jsonrpc", "id" and
# the first member's name are) and its last few (where some servers write the id) are kept.
HEAD_BYTES = 4096
TAIL_BYTES = 256
TOO_LARGE_CODE = -32603     # "internal error". Never -32000: the SDK reads that as "connection closed".
_MEMBER = re.compile(rb'\s*"((?:[^"\\]|\\.)*)"\s*:\s*')
_SCALAR = re.compile(rb'("(?:[^"\\]|\\.)*"|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?|true|false|null)\s*([,}])')
_ID_LAST = re.compile(rb'[,{]\s*"id"\s*:\s*("(?:[^"\\]|\\.)*"|-?\d+)\s*}\s*$')


def _id(token):
    """A JSON-RPC id from its JSON text: an integer or a string, else None."""
    try:
        value = json.loads(token)
    except ValueError:
        return None
    return value if type(value) in (int, str) else None


def reply_id(head, tail):
    """The id to answer for a frame too long to hold, or None when it is not plainly a reply (DREAM-512).

    Reads the object's leading scalar members up to the first value that does not fit in `head`. Only a frame
    whose large member is "result" or "error" is a reply. One with a "method" is the server's own request or
    notification: its id is in the server's numbering, and an error under that number could fail an unrelated
    call of ours. Servers that write the id last are covered by `tail`."""
    text = head.lstrip()
    if not text.startswith(b'{'):
        return None
    position, members, large = 1, {}, None
    while True:
        key = _MEMBER.match(text, position)
        if key is None:
            break
        value = _SCALAR.match(text, key.end())
        if value is None:
            large = key.group(1)
            break
        members[key.group(1)] = value.group(1)
        if value.group(2) == b'}':
            break
        position = value.end()
    if b'method' in members or large not in (b'result', b'error'):
        return None
    if b'id' in members:
        return _id(members[b'id'])
    last = _ID_LAST.search(tail)
    return _id(last.group(1)) if last else None


def parsed_reply_id(value):
    """The same question for a frame that was read in full but holds too many values."""
    if 'method' in value or not ('result' in value or 'error' in value):
        return None
    request_id = value.get('id')
    return request_id if type(request_id) in (int, str) else None


def too_large(request_id, size):
    """The frame sent in place of an over-limit reply, or None when there is no id to answer and it is dropped."""
    if request_id is None:
        return None
    return json.dumps({'jsonrpc': '2.0', 'id': request_id, 'error': {
        'code': TOO_LARGE_CODE, 'message': f'reply too large: {size} bytes; narrow the request',
        'data': {'dream': 'reply_too_large', 'bytes': size}}}, separators=(',', ':')).encode('utf-8') + b'\n'


def _write(target, data):
    frame = memoryview(data)
    while frame:
        frame = frame[os.write(target, frame):]


def pump(source, target, limit, max_nodes, stop, replies=False):
    """Copy complete, bounded frames from `source` to `target` until either end closes or a frame is refused.

    `replies` marks the server-to-client direction, the only one where an over-limit frame is answered or
    dropped instead of ending the proxy (DREAM-512)."""
    pending = bytearray()
    over = None     # [bytes so far, head, tail] while the rest of an over-limit reply is being discarded
    try:
        while not stop.is_set():
            chunk = os.read(source, 65536)
            if not chunk:
                break
            start = 0
            while start < len(chunk):
                end = chunk.find(b'\n', start)
                piece = chunk[start:] if end < 0 else chunk[start:end + 1]
                start = len(chunk) if end < 0 else end + 1
                if over is None and len(pending) + len(piece) > limit:
                    head = (bytes(pending[:HEAD_BYTES]) + piece)[:HEAD_BYTES]
                    if not replies or not head.lstrip().startswith(b'{'):
                        return      # a request, or not a JSON-RPC message at all: refuse the stream, as before
                    over = [len(pending), head, bytes(pending[-TAIL_BYTES:])]
                    pending.clear()
                if over is not None:
                    over[0] += len(piece)
                    over[2] = (over[2] + piece)[-TAIL_BYTES:]
                    if end >= 0:
                        answer = too_large(reply_id(over[1], over[2]), over[0])
                        over = None
                        if answer is not None:
                            _write(target, answer)
                    continue
                pending.extend(piece)
                if end < 0:
                    break
                frame = bytes(pending)
                pending.clear()
                try:
                    _wire.decode_json(frame, limit, max_nodes=max_nodes)
                except ValueError:
                    if not replies:
                        raise
                    # DREAM-512: read it again without the node budget. If that passes, the frame is well-formed
                    # and only holds too many values to pass on; anything else still ends the stream.
                    value = _wire.decode_json(frame, limit, max_nodes=sys.maxsize)
                    if not isinstance(value, dict):
                        raise
                    answer = too_large(parsed_reply_id(value), len(frame))
                    if answer is not None:
                        _write(target, answer)
                    continue
                _write(target, frame)
    except (OSError, ValueError):
        pass
    finally:
        stop.set()


def main():
    try:
        process = subprocess.Popen(sys.argv[1:], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, bufsize=0)
    except (OSError, ValueError):
        return 1
    stop = threading.Event()
    for source, target, limit, max_nodes, replies in (
            (sys.stdin.fileno(), process.stdin.fileno(), REQUEST_LIMIT, _wire.MAX_NODES, False),
            (process.stdout.fileno(), sys.stdout.fileno(), LIMIT, _wire.MAX_RECEIVE_NODES, True)):
        threading.Thread(target=pump, args=(source, target, limit, max_nodes, stop, replies), daemon=True).start()
    stop.wait()
    # The outer supervisor reaps descendants, including detached children. Do not
    # wait indefinitely here on a server that ignores SIGTERM or holds pipe FDs.
    try:
        process.terminate()
    except OSError:
        pass
    return 0


if __name__ == '__main__':
    os._exit(main())
