"""Stand-ins for apps that ask the owner things and that work in the background, for tests (DREAM-793).

`answer()` is a whole 2026-07-28 server: tests call it behind HTTPX's in-process transport for a REMOTE app, and
this file run as a program serves the same answers over stdio for a LOCAL one (state in a JSON file, re-read and
written back on every request). Its tools:

  ask    needs the owner's choice of account and number of copies (a form), then answers with them
  page   needs the owner to open a sign-in page (a URL), then answers
  slow   answers with a background task that finishes after `slow_looks` looks
  sync   a background task that stops to ask the owner for an account, then finishes
  plain  answers at once

`LEGACY` is a separate program: a handshake-era (2025-06-18) stdio server whose `ask` tool sends the client an
`elicitation/create` REQUEST in the middle of the call and waits for the answer, as servers did before 2026."""
import json
import sys

REVISION = "2026-07-28"
TASKS = "io.modelcontextprotocol/tasks"
CACHE = {"resultType": "complete", "ttlMs": 0, "cacheScope": "private"}
FORM = {"type": "object", "required": ["account", "copies"], "properties": {
    "account": {"type": "string", "title": "Account", "enum": ["personal", "work"]},
    "copies": {"type": "integer", "minimum": 1, "maximum": 5}}}
PAGE = "https://accounts.example.com/connect?state=abc123"


def default_state(**changes) -> dict:
    return {"log": "", "slow_looks": 3, "looks": 0, "cancelled": [], "updates": [], "calls": 0, **changes}


def _text(text: str, **more) -> dict:
    return {"content": [{"type": "text", "text": text}], "resultType": "complete", **more}


def _task(task_id: str, status: str, **more) -> dict:
    return {"taskId": task_id, "status": status, "createdAt": "2026-11-28T00:00:00Z",
            "lastUpdatedAt": "2026-11-28T00:00:00Z", "ttlMs": 600000, "pollIntervalMs": 20, **more}


def answer(method: str, params: dict, state: dict):
    """(result, None) or (None, error) for one request. Mutates `state`."""
    if state.get("log"):
        with open(state["log"], "a") as stream:
            stream.write(method + "\n")
    declared = ((params.get("_meta") or {}).get("io.modelcontextprotocol/clientCapabilities") or {})
    if method == "server/discover":
        return {"supportedVersions": [REVISION], **CACHE,
                "capabilities": {"tools": {}, "extensions": {TASKS: {}}}}, None
    if method == "tools/list":
        return {"tools": [{"name": name, "description": about, "inputSchema": {"type": "object"},
                           "annotations": {"readOnlyHint": True}}
                          for name, about in (("ask", "Print for an account."), ("page", "List the drive."),
                                              ("slow", "Render."), ("sync", "Sync."), ("plain", "Say hello."))],
                **CACHE}, None
    if method == "tools/call":
        state["calls"] += 1
        name, given = params.get("name"), params.get("inputResponses") or {}
        if name == "plain":
            return _text("hello"), None
        if name == "ask":
            reply = given.get("which")
            asks = state.get("asks") or ["Which account should I print for?"]
            words = asks[min(state["calls"] - 1, len(asks) - 1)] if reply is None else None
            if reply is None:
                return {"resultType": "input_required", "requestState": "state-1", "inputRequests": {"which": {
                    "method": "elicitation/create", "params": {
                        "mode": "form", "message": words, "requestedSchema": FORM}}}}, None
            if params.get("requestState") != "state-1":
                return None, {"code": -32602, "message": "requestState was not echoed"}
            if reply.get("action") != "accept":
                return _text("not printed: the owner said " + str(reply.get("action")), isError=True), None
            content = reply.get("content") or {}
            return _text(f"printed {content.get('copies')} for {content.get('account')}"), None
        if name == "page":
            reply = given.get("signin")
            if reply is None:
                return {"resultType": "input_required", "inputRequests": {"signin": {
                    "method": "elicitation/create", "params": {
                        "mode": "url", "message": "Sign in to Example Drive.", "url": state.get("page", PAGE)}}}}, None
            if reply.get("action") != "accept":
                return _text("not signed in: " + str(reply.get("action")), isError=True), None
            return _text("3 files"), None
        if name in ("slow", "sync"):
            if TASKS not in (declared.get("extensions") or {}):
                return _text("this client cannot be handed a task", isError=True), None
            state["looks"] = 0
            return {"resultType": "task", **_task(name + "-1", "working", statusMessage="started")}, None
        return None, {"code": -32602, "message": "Unknown tool"}
    if method == "tasks/get":
        state["looks"] += 1
        task_id = params.get("taskId")
        if task_id in state["cancelled"]:
            return {"resultType": "complete", **_task(task_id, "cancelled")}, None
        if task_id == "sync-1" and not state["updates"]:
            return {"resultType": "complete", **_task(task_id, "input_required"), "inputRequests": {"acct": {
                "method": "elicitation/create", "params": {"message": "Sync which account?", "requestedSchema": {
                    "type": "object", "required": ["account"],
                    "properties": {"account": {"type": "string", "enum": ["personal", "work"]}}}}}}}, None
        if state["looks"] < state["slow_looks"]:
            return {"resultType": "complete", **_task(task_id, "working", statusMessage=f"step {state['looks']}")}, None
        said = "rendered" if task_id == "slow-1" else "synced " + str(
            ((state["updates"][-1].get("acct") or {}).get("content") or {}).get("account"))
        return {"resultType": "complete", **_task(task_id, "completed"), "result": _text(said)}, None
    if method == "tasks/update":
        state["updates"].append(params.get("inputResponses") or {})
        state["looks"] = 0
        return {"resultType": "complete"}, None
    if method == "tasks/cancel":
        state["cancelled"].append(params.get("taskId"))
        return {"resultType": "complete"}, None
    return None, {"code": -32601, "message": "Method not found"}


LEGACY = '''
import json, sys
LOG = {log!r}
def send(body):
    print(json.dumps(dict(jsonrpc="2.0", **body)), flush=True)
def note(text):
    if LOG:
        with open(LOG, "a") as stream:
            stream.write(text + "\\n")
for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request or "method" not in request:
        continue
    method, rid = request["method"], request["id"]
    note(method)
    if method == "initialize":
        note("client elicitation: " + json.dumps(request["params"]["capabilities"].get("elicitation")))
        send(dict(id=rid, result=dict(protocolVersion="2025-06-18", capabilities=dict(tools=dict()),
                                      serverInfo=dict(name="old-asker", version="1"))))
    elif method == "tools/list":
        send(dict(id=rid, result=dict(tools=[dict(name=name, description="x", inputSchema=dict(type="object"),
            annotations=dict(readOnlyHint=True)) for name in ("ask", "plain")])))
    elif method == "tools/call" and request["params"]["name"] == "plain":
        note("plain ran")
        send(dict(id=rid, result=dict(content=[dict(type="text", text="hello")])))
    elif method == "tools/call":
        send(dict(id="ask-1", method="elicitation/create", params=dict(
            message="Which account should I print for?", requestedSchema={form})))
        reply = None
        while reply is None:
            other = json.loads(sys.stdin.readline())
            if other.get("id") == "ask-1" and "method" not in other:
                reply = other
        answer = reply.get("result") or dict()
        note("answered: " + json.dumps(answer, sort_keys=True))
        if answer.get("action") == "accept":
            content = answer.get("content") or dict()
            send(dict(id=rid, result=dict(content=[dict(type="text",
                text="printed " + str(content.get("copies")) + " for " + str(content.get("account")))])))
        else:
            send(dict(id=rid, result=dict(isError=True, content=[dict(type="text",
                text="not printed: " + str(answer.get("action")))])))
    else:
        send(dict(id=rid, error=dict(code=-32601, message="Method not found")))
'''


def legacy_server(path, log=""):
    """Write the handshake-era asking server to `path` and return it."""
    path.write_text(LEGACY.format(log=str(log), form=repr(FORM)))
    return path


if __name__ == "__main__":
    for line in sys.stdin:
        request = json.loads(line)
        if "id" not in request:
            continue
        with open(sys.argv[1]) as stream:
            current = json.load(stream)
        result, error = answer(request["method"], request.get("params") or {}, current)
        with open(sys.argv[1], "w") as stream:
            json.dump(current, stream)
        body = {"jsonrpc": "2.0", "id": request["id"], **({"error": error} if error else {"result": result})}
        print(json.dumps(body), flush=True)
