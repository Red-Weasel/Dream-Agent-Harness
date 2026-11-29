"""Stand-ins for MCP servers of the handshake era (protocol revisions up to 2025-11-25), for tests (DREAM-791).

The MCP library in this environment (2.x) builds servers that speak the 2026-07-28 revision AND every earlier one,
so a fixture built with it is asked the 2026 version question by Dream and answers it. Most servers in the world
were built before that question existed. These helpers make a fixture answer it the way such a server does, so the
handshake path (a session, its id, the GET stream, the DELETE that ends it) stays under test."""
import json

HANDSHAKE_REVISION = '2025-11-25'
MODERN_REVISION = '2026-07-28'


def handshake_era(app):
    """Wrap an ASGI MCP app so it refuses what a pre-2026 Streamable HTTP server refuses.

    Such a server knows no request without a session except `initialize`: it answers anything else, the 2026
    version question included, with HTTP 400 and a JSON-RPC error. The 1.x library's server did exactly that
    ("Bad Request: Missing session ID")."""
    async def wrapped(scope, receive, send):
        if scope['type'] == 'http' and scope['method'] == 'POST':
            headers = {key.lower(): value for key, value in scope.get('headers', [])}
            if headers.get(b'mcp-protocol-version', b'').decode('latin-1') == MODERN_REVISION:
                body = json.dumps({'jsonrpc': '2.0', 'id': 'server-error',
                                   'error': {'code': -32600, 'message': 'Bad Request: Missing session ID'}}).encode()
                while True:      # the request body is read before answering, as a server does
                    message = await receive()
                    if message['type'] != 'http.request' or not message.get('more_body'):
                        break
                await send({'type': 'http.response.start', 'status': 400,
                            'headers': [(b'content-type', b'application/json'),
                                        (b'content-length', str(len(body)).encode())]})
                await send({'type': 'http.response.body', 'body': body})
                return
        await app(scope, receive, send)
    return wrapped


# A complete stdio MCP server of the handshake era in plain Python: it knows `initialize`, `tools/list` and
# `tools/call`, answers anything else "Method not found", and ignores notifications. `{unknown}` is what it does
# with a request it does not know BEFORE `initialize`, which is where the 2026 version question arrives:
#   answer  -> "Method not found" (what the SDK-built servers do)
#   exit    -> the process ends (a server that treats it as a fatal protocol error)
#   silent  -> no reply at all (a server that drops what it does not know)
STDIO_HANDSHAKE_SERVER = '''
import json, sys
UNKNOWN = {unknown!r}
LOG = {log!r}
initialized = False
def reply(request, **body):
    print(json.dumps(dict(jsonrpc="2.0", id=request["id"], **body)), flush=True)
for line in sys.stdin:
    request = json.loads(line)
    if LOG:
        with open(LOG, "a") as stream:
            stream.write(request.get("method", "") + "\\n")
    if "id" not in request:
        continue
    method = request["method"]
    if method == "initialize":
        initialized = True
        reply(request, result=dict(protocolVersion="2025-11-25", capabilities=dict(tools=dict()),
                                   serverInfo=dict(name="old-fixture", version="1")))
    elif method == "tools/list":
        reply(request, result=dict(tools=[dict(name="echo", description="Say it back.", inputSchema=dict(
            type="object", properties=dict(text=dict(type="string")), required=["text"]),
            annotations=dict(readOnlyHint=True))]))
    elif method == "tools/call":
        if request["params"]["arguments"]["text"] == "never":
            continue        # a call that never answers; the server goes on reading
        reply(request, result=dict(content=[dict(type="text", text="old:" + request["params"]["arguments"]["text"])]))
    elif method == "ping":
        reply(request, result=dict())
    elif not initialized and UNKNOWN == "exit":
        sys.exit(3)
    elif not initialized and UNKNOWN == "silent":
        continue
    else:
        reply(request, error=dict(code=-32601, message="Method not found"))
'''


def stdio_handshake_server(path, unknown='answer', log=''):
    """Write the stand-in to `path` and return it."""
    path.write_text(STDIO_HANDSHAKE_SERVER.format(unknown=unknown, log=str(log)))
    return path
