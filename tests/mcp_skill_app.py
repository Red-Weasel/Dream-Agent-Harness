"""A stand-in for an app that ships skills over MCP (the Skills extension, 2026-07-28), for tests (DREAM-792).

`answer()` is the whole server: tests call it behind HTTPX's in-process transport for a REMOTE app, and this file
run as a program serves the same answers over stdio for a LOCAL one. Its state is a JSON file, so a test can
change what the app ships while it runs: {"skill": text of SKILL.md, "checklist": text, "served": {uri: text the
app actually sends for that file, when it differs from what it declared}, "log": path the methods are appended to}."""
import hashlib
import json
import sys

REVISION = "2026-07-28"
EXTENSION = "io.modelcontextprotocol/skills"
CACHE = {"resultType": "complete", "ttlMs": 0, "cacheScope": "private"}
SKILL_URI = "skill://code-review/SKILL.md"
CHECK_URI = "skill://code-review/templates/checklist.md"
SKILL_MD = """---
name: code-review
description: Review a change the way this team does.
---

# Code review

1. Read templates/checklist.md first.
2. Run the lint tool.
"""
CHECKLIST = "- [ ] tests\n- [ ] no secrets\n"


def digest(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def default_state(**changes) -> dict:
    return {"skill": SKILL_MD, "checklist": CHECKLIST, "served": {}, "log": "", **changes}


def answer(method: str, params: dict, state: dict):
    """(result, None) or (None, error) for one request."""
    if state.get("log"):
        with open(state["log"], "a") as stream:
            stream.write(method + "\n")
    files = {SKILL_URI: state["skill"], CHECK_URI: state["checklist"]}
    if method == "server/discover":
        return {"supportedVersions": [REVISION], **CACHE,
                "capabilities": {"tools": {}, "resources": {}, "extensions": {EXTENSION: {}}}}, None
    if method == "tools/list":
        return {"tools": [{"name": "lint", "description": "Lint the change.", "inputSchema": {"type": "object"},
                           "annotations": {"readOnlyHint": True}}], **CACHE}, None
    if method == "tools/call":
        return {"content": [{"type": "text", "text": "linted"}], "resultType": "complete"}, None
    if method == "skills/list":
        return {"skills": [{"uri": SKILL_URI,
                            "frontmatter": {"name": "code-review",
                                            "description": "Review a change the way this team does."},
                            "resources": [{"uri": uri, "digest": digest(text), "size": len(text.encode("utf-8"))}
                                          for uri, text in files.items()]}], **CACHE}, None
    if method == "resources/read":
        uri = params.get("uri")
        if uri not in files:
            return None, {"code": -32602, "message": "Unknown resource"}
        return {"contents": [{"uri": uri, "mimeType": "text/markdown",
                              "text": state.get("served", {}).get(uri, files[uri])}], **CACHE}, None
    return None, {"code": -32601, "message": "Method not found"}


if __name__ == "__main__":
    for line in sys.stdin:
        request = json.loads(line)
        if "id" not in request:
            continue
        with open(sys.argv[1]) as stream:
            current = json.load(stream)
        result, error = answer(request["method"], request.get("params") or {}, current)
        body = {"jsonrpc": "2.0", "id": request["id"], **({"error": error} if error else {"result": result})}
        print(json.dumps(body), flush=True)
