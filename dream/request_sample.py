"""Write to a file exactly what Dream sends a model at the start of a conversation (DREAM-748).

    python -m dream.request_sample --out sample.json [--model NAME] [--provider machx] [--workspace DIR]
                                   [--root DIR] [--prompt TEXT] [--discovery MODE]

For whoever has to reproduce Dream's requests byte for byte (the engine's trainer renders training conversations the
way Dream's live requests look). A real Dream session is started against the model the local engine is serving, its
first request is taken as it leaves, and nothing is sent: the model generates nothing and no graphics-card work is
started. The file holds the request body whole (the system page, the user's message as Dream wraps it, the `tools`
array, the sampling fields) and, for convenience, the system page and the tools on their own.

What the sample is a sample of. The page and the tools depend on the session: what the engine says about the model
(its window, whether it sees images, whether it thinks), the tool-listing mode, the instruction files found in and
above the workspace, the memory and skills of the Dream root. So this starts a Dream of its own in a new, empty root
(no memory, no saved conversations) and a new, empty workspace beside the output file, unless told otherwise. It is
one honest sample of an ordinary new conversation, not every page Dream can send.

Semantic memory, the reranker and after-turn filing are off here, as they are for the benchmarks: they load models
or make further requests, and none of them changes the request sampled."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path

REPLY = ('data: {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}', "data: [DONE]")
QUIET = {"DREAM_SEMANTIC_MEMORY": "0", "DREAM_RERANK": "0", "DREAM_AUTO_FILE": "0", "DREAM_GUI": "0"}


class _Answer:
    """The stand-in reply to the sampled request: one word, as a stream, so the turn ends normally."""
    status_code = 200

    def __init__(self):
        self.headers = {}

    async def aiter_lines(self):
        for line in REPLY:
            yield line

    async def aread(self):
        return b""


class _Held:
    def __init__(self, answer):
        self._answer = answer

    async def __aenter__(self):
        return self._answer

    async def __aexit__(self, *exc):
        return False


class Capture:
    """Stands where the backend's connection is for one turn: a generation request is kept and answered here; every
    other use of the connection (the engine's health and facts) goes to the real one."""

    def __init__(self, real):
        self._real, self.seen = real, []

    def __getattr__(self, name):
        return getattr(self._real, name)

    def stream(self, *args, **kwargs):
        # The plain connection is called stream("POST", url, json=payload); a provider transport stream(payload).
        payload = kwargs.get("json") if "json" in kwargs else next((a for a in args if isinstance(a, dict)), None)
        url = next((str(a) for a in args[1:2] if not isinstance(a, dict)), "")
        self.seen.append({"url": url, "payload": payload})
        return _Held(_Answer())


async def sample(backend, prompt: str) -> dict:
    """The first request `backend` makes for `prompt`, as it would leave. The backend's connection is put back."""
    spot = "_transport" if getattr(backend, "_transport", None) is not None else "_client"
    real = getattr(backend, spot)
    if real is None:
        raise ValueError("This session has no connection to take a request from.")
    capture = Capture(real)
    setattr(backend, spot, capture)
    try:
        async for _ in backend.ask(prompt):
            pass
    finally:
        setattr(backend, spot, real)
    taken = next((row for row in capture.seen if isinstance(row["payload"], dict) and row["payload"].get("messages")), None)
    if taken is None:
        raise ValueError("The session made no request.")
    return taken


def _arguments(argv):
    parser = argparse.ArgumentParser(prog="python -m dream.request_sample", description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", required=True, help="the JSON file to write")
    parser.add_argument("--provider", default="machx")
    parser.add_argument("--model", default=None, help="default: the model the local engine is serving")
    parser.add_argument("--workspace", default=None, help="the folder the session works in; default: a new empty one beside the output")
    parser.add_argument("--root", default=None, help="the Dream root to use; default: a new empty one beside the output")
    parser.add_argument("--prompt", default="Hello.", help="the user's first message")
    parser.add_argument("--discovery", default=None, help="the tool-listing mode (DREAM_DISCOVERY_MODE); default: Dream's own")
    parser.add_argument("--without-model", action="store_true",
                        help="write a sample although no local model is served: the model's name, its window and what "
                             "the engine says it can do are then missing from it")
    return parser.parse_args(argv)


def _environment(args) -> tuple[Path, Path]:
    """Set before any of Dream is imported: its settings are read when its modules load."""
    out = Path(args.out).expanduser().resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    root = Path(args.root).expanduser().resolve() if args.root else out.with_name(out.stem + ".dream-root")
    workspace = Path(args.workspace).expanduser().resolve() if args.workspace else out.with_name(out.stem + ".workspace")
    root.mkdir(parents=True, exist_ok=True)
    workspace.mkdir(parents=True, exist_ok=True)
    os.environ["DREAM_ROOT"] = str(root)
    for key, value in QUIET.items():
        os.environ.setdefault(key, value)
    if args.discovery is not None:
        os.environ["DREAM_DISCOVERY_MODE"] = args.discovery
    os.environ.setdefault("DREAM_MCP_CONFIG", str(root / "no-mcp.json"))
    os.environ.setdefault("DREAM_PLUGINS_DIR", str(root / "no-plugins"))
    for key in ("DREAM_DB", "DREAM_LIBRARY_DB", "DREAM_CONSOLIDATE", "DREAM_DESKTOP_SESSION_FILE", "DREAM_WORKSPACE_HOST", "DREAM_BOT_ID"):
        os.environ.pop(key, None)
    return out, workspace


async def _session(args, workspace: Path) -> dict:
    from .core import discovery
    from .core.engine import Engine
    if args.provider == "machx" and not args.without_model:
        from .local import machx
        if not machx.is_serving(timeout=3.0):
            raise ValueError("no local model is being served")
    engine = Engine(provider=args.provider, model=args.model, workspace=workspace, mode_getter=lambda: "auto")
    await engine.start()
    try:
        backend = engine.backend
        if not hasattr(backend, "messages"):
            raise ValueError("This kind of session does not send its requests through Dream; there is nothing to sample.")
        from .tools.context import bind_context
        with bind_context(engine._tool_context):
            taken = await sample(backend, args.prompt)
        payload = taken["payload"]
        messages = payload.get("messages") or []
        mode = discovery.for_provider(engine.provider)
        return {"what": "The first request of a new Dream conversation, as it would leave. Nothing was sent to the model.",
                "taken_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "provider": engine.provider.key, "model": str(engine.model or ""),
                "url": taken["url"], "window": getattr(backend, "n_ctx", None),
                "tool_listing": "descriptions" if getattr(mode, "descriptions", False) else "default",
                "workspace": str(workspace), "root": os.environ["DREAM_ROOT"],
                "system": next((m.get("content") for m in messages if m.get("role") == "system"), None),
                "tools": payload.get("tools") or [], "request": payload}
    finally:
        await engine.stop(consolidate=False)


def main(argv=None) -> int:
    args = _arguments(sys.argv[1:] if argv is None else argv)
    out, workspace = _environment(args)
    try:
        result = asyncio.run(_session(args, workspace))
    except Exception as exc:
        print(f"No sample was written: {type(exc).__name__}: {exc}"[:600], file=sys.stderr)
        print("A sample needs the model to be served by the local engine: what Dream sends depends on what the engine "
              "says about that model.", file=sys.stderr)
        return 2
    scratch = out.with_name(out.name + ".tmp")
    scratch.write_text(json.dumps(result, indent=1, ensure_ascii=False, default=str))
    os.replace(scratch, out)
    print(json.dumps({"out": str(out), "model": result["model"], "window": result["window"], "tool_listing": result["tool_listing"],
                      "system_characters": len(result["system"] or ""), "tools": len(result["tools"]),
                      "messages": len(result["request"].get("messages") or [])}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
