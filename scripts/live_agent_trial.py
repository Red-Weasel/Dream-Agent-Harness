#!/usr/bin/env python3
"""Run a REAL model through Dream's agents and gated builds, in a Dream of its own.

Model-free tests and careful reviews missed faults that only a real model on the real wiring showed (2026-11-28,
DREAM-780 to 785: a result delivered twice, an agent denied the file it was told to read, a Planner that could run
nothing, a wrong check that stalled a build, a built-in helper started in place of the owner's agent). This is the
check that found them, kept so it can be run again.

What it does: starts one headless conversation the way the desktop start screen does (the provider's shared
sign-in, Dream's own tool loop, Auto mode), wires it with the desktop app's own agent binding and its hand-over of
finished agents, sends one request through the owner's chat-turn path, and writes every tool call, result, agent
state and reply to a log. It judges nothing: read the log, the plan file and what was built.

It is isolated: an empty DREAM_ROOT of its own (only the runtime settings and model list are copied in, and the
Sandman switches with --sandman), its own workspace, no GUI, no plugins, no memory models, and no connected apps
unless --apps names an mcp.json of servers to start (a copy is used; the owner's own is never read). It
never reads or writes the owner's conversations, memory or agents. It loads no model: a cloud provider uses no
GPU, and --provider machx only attaches to a local engine that is already serving. It DOES spend the provider
subscription it is pointed at, and with --sandman the other models Sandman asks.

What the isolation does not cover: the trial's model runs in Auto mode with the host shell, like any Dream
conversation in Auto. Dream's own state is separate; what the model does in its workspace is not sandboxed.

    python scripts/live_agent_trial.py build "a CSV to HTML report tool with tests, in two phases" --model MODEL
    python scripts/live_agent_trial.py ask "Have the Researcher look at this folder and tell me what is in it" --model MODEL
    python scripts/live_agent_trial.py read /tmp/dream-live-XXXX

build sends the request as /build does (the orchestrator's playbook, then the goal). ask sends the words as they
are. Options: --provider (default anthropic), --minutes (default 30), --sandman, --run DIR (default: a new folder
under /tmp), --seed DIR (a folder copied into the workspace first: a .venv with pytest, sample files),
--apps FILE (an mcp.json whose servers the trial's Dream connects to), --native (the provider's own agent
program, handed Dream's tools over MCP, instead of Dream's tool loop).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
COPIED = ("runtime-settings.json", "model_lists_seen.json")
OFF = {"DREAM_SEMANTIC_MEMORY": "0", "DREAM_RERANK": "0", "DREAM_AUTO_FILE": "0", "DREAM_GUI": "0", "PYTHONUNBUFFERED": "1"}
# Anything in the caller's shell that could point the trial's Dream at the owner's own state, or switch off a check.
DROPPED = ("DREAM_DB", "DREAM_LIBRARY_DB", "DREAM_CONSOLIDATE", "DREAM_DESKTOP_SESSION_FILE", "DREAM_AGENTS_PATH",
           "DREAM_WORKSPACE_RECOVER_SESSION", "DREAM_DEEPSLEEP_NODE_ID", "DREAM_BOT_ID", "DREAM_WORKSPACE_HOST",
           "DREAM_EXTENSION_SETTINGS", "DREAM_BOTS_ROOT", "PYTHONOPTIMIZE")


def short(value, limit=900):
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[:limit] + f"… [{len(text) - limit} more]"


def summarize(log: Path) -> str:
    """The run in a few lines: agents, gates, refused calls, how it ended. Nothing here is a verdict."""
    rows = []
    for line in log.read_text(errors="replace").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue                    # a line cut short when the run was stopped
        if isinstance(row, dict):
            rows.append({"t": 0, **row})
    lines, calls = [], {}
    for row in rows:
        kind = row.get("kind")
        if kind == "call":
            calls[row["name"]] = calls.get(row["name"], 0) + 1
        elif kind == "result" and row.get("error"):
            lines.append(f"{row['t']:>8}  refused or failed: {short(row['content'], 160)}")
        elif kind == "result" and '"verdict"' in row.get("content", "")[:400]:
            lines.append(f"{row['t']:>8}  gate: {short(row['content'], 170)}")
        elif kind == "agent" and row.get("state") in ("running", "completed", "failed"):
            lines.append(f"{row['t']:>8}  agent {row.get('name')!r} {row['state']} on {row.get('model')}")
        elif kind == "handed":
            lines.append(f"{row['t']:>8}  a finished agent's result was ALSO handed over as a note: {row.get('name')!r}")
        elif kind in ("started", "ended"):
            lines.append(f"{row['t']:>8}  {kind}: " + short({k: v for k, v in row.items() if k not in ('t', 'kind')}, 200))
    replies = [row["text"] for row in rows if row.get("kind") == "reply"]
    return "\n".join([*lines, "tool calls: " + json.dumps(calls), "last reply: " + short(replies[-1] if replies else "(none)", 1200)])


async def child(args) -> None:
    run, workspace = Path(args.run), Path(args.run) / "project"
    # Real checks, not asserts (python -O removes those): never a Dream root that is not this trial's own folder.
    root, given = run / "root", os.environ.get("DREAM_ROOT") or ""
    if not given or root.is_symlink() or not root.is_dir() or Path(given).resolve() != root.resolve():
        raise SystemExit("not the trial's own DREAM_ROOT: refusing to start (run this script without --child)")
    sys.path.insert(0, str(REPO))
    import dream
    if not Path(dream.__file__).resolve().is_relative_to(REPO):
        raise SystemExit(f"dream was imported from {dream.__file__}, not from this repository: refusing to start")
    from types import SimpleNamespace
    from dream.core import build_pipeline, plan_store, turn_origin
    from dream.core.engine import Engine
    from dream.core.session_agents import SessionAgentHost
    from dream.tui.app import App

    log, began = (run / "log.jsonl").open("a", buffering=1), time.monotonic()

    def write(kind, **data):
        log.write(json.dumps({"t": round(time.monotonic() - began, 1), "kind": kind, **data}, ensure_ascii=False, default=str) + "\n")

    account = {} if args.provider == "machx" or args.native else {"shared_signin": True}
    engine = Engine(provider=args.provider, model=args.model, workspace=workspace, mode_getter=lambda: "auto", **account)
    await engine.start()
    write("started", provider=engine.provider.key, kind_of_provider=engine.provider.kind, model=engine.model, session=engine.session_id)
    states: dict = {}

    def emit(event):
        data = event.data if isinstance(event.data, dict) else {}
        if event.kind == "session_agent_activity" and states.get(data.get("run_id")) != data.get("state"):
            states[data.get("run_id")] = data.get("state")
            write("agent", run=str(data.get("run_id"))[:8], name=data.get("name"), state=data.get("state"),
                  model=data.get("model"), permission=data.get("permission"), error=short(data.get("error") or "", 300))
        elif event.kind == "plan":
            write("plan", gated=data.get("gated"), phases=[{k: p.get(k) for k in ("name", "status", "gate", "verifier")} for p in data.get("phases", [])])

    # The desktop app's own agent wiring and its hand-over of finished agents: a stand-in host hid a double delivery.
    app = App.__new__(App)
    app.mode, app.engine, app.bus, app._ordinary_chat_active = "auto", engine, SimpleNamespace(publish=emit), True

    async def handed(session, name, run_id, text):
        receipt = await app._agent_steer(session, name, run_id, text)
        write("handed", name=name, run=run_id[:8], status=(receipt or {}).get("status"), chars=len(text))
        return receipt

    host = SessionAgentHost(parent=lambda: engine, mode=lambda: "auto", emit=emit, root=run / "agents", steer=handed)
    engine._tool_context.emit = emit
    app._session_agents = host
    app._bind_session_agents()
    build = args.command == "build"
    prompt = ("The owner started a gated build with /build. You are its orchestrator.\n" + build_pipeline.PLAYBOOK
              + "\n\nOwner goal:\n" + args.request) if build else args.request
    ended = "finished"
    try:
        async with asyncio.timeout(args.minutes * 60):
            with (turn_origin.generated(turn_origin.BUILD) if build else open(os.devnull)):
                async for event in engine.ask_chat(prompt):          # the owner's chat turn, not a loop's `ask`
                    data = event.data
                    if event.kind == "tool_use" and isinstance(data, dict):
                        write("call", name=data.get("name"), input=short(data.get("input"), 700))
                    elif event.kind == "tool_result" and isinstance(data, dict):
                        write("result", error=bool(data.get("is_error")), content=short(data.get("content"), 1400))
                    elif event.kind == "assistant_done" and isinstance(data, str) and data.strip():
                        write("reply", text=short(data, 4000))
                    elif event.kind == "result" and isinstance(data, dict):
                        write("turn", is_error=data.get("is_error"), subtype=data.get("subtype"), usage=data.get("usage"))
    except TimeoutError:
        ended = "time_limit"
    except Exception as exc:  # noqa: BLE001 - whatever ended it is what the log is for
        ended = f"error: {type(exc).__name__}: {exc}"
    try:
        path = plan_store.plan_path(workspace, engine.session_id)
        record = build_pipeline.load(path) if path else None
        write("gates", plan=str(path) if path else None, gated=bool(record and record["gated"]),
              phases={name: {"state": row["state"], "fails": build_pipeline.fails(row), "closed": bool(row.get("closed")),
                             "checked_by": [a.get("by") for a in row["attempts"]]}
                      for name, row in (record or {"phases": {}})["phases"].items()})
    finally:
        for closing in (host.close(), engine.stop(consolidate=False)):
            try:
                await asyncio.wait_for(closing, 30)
            except Exception as exc:  # noqa: BLE001
                write("close_error", error=str(exc)[:200])
        write("ended", ended=ended, seconds=round(time.monotonic() - began))


def parent(args) -> int:
    run = Path(args.run or tempfile.mkdtemp(prefix="dream-live-", dir="/tmp")).resolve()
    root, workspace = run / "root", run / "project"
    (root / "data").mkdir(parents=True, exist_ok=True)
    if args.seed:
        shutil.copytree(args.seed, workspace, symlinks=True, dirs_exist_ok=True)
    workspace.mkdir(parents=True, exist_ok=True)
    for name in COPIED + (("sandman.json",) if args.sandman else ()):
        if (REPO / "data" / name).is_file() and not (root / "data" / name).exists():
            shutil.copyfile(REPO / "data" / name, root / "data" / name)
    apps = root / "no-mcp.json"
    if args.apps:
        apps = root / "mcp.json"
        shutil.copyfile(args.apps, apps)
    env = {**os.environ, **OFF, "DREAM_ROOT": str(root), "PYTHONPATH": str(REPO), "XDG_DATA_HOME": str(run / "xdg-data"),
           "XDG_STATE_HOME": str(run / "xdg-state"),
           "DREAM_MCP_CONFIG": str(apps), "DREAM_PLUGINS_DIR": str(root / "no-plugins")}
    for key in DROPPED:
        env.pop(key, None)
    print(f"live trial: {args.provider} {args.model} (spends that subscription"
          + ("; Sandman may ask your other models" if args.sandman else "") + f"). Run folder: {run}", flush=True)
    done = subprocess.run([sys.executable, __file__, "--child", args.command, args.request, "--provider", args.provider,
                           "--model", args.model, "--minutes", str(args.minutes), "--run", str(run)]
                          + (["--native"] if args.native else []),
                          env=env, cwd=str(workspace), stdout=open(run / "stdout.log", "ab"), stderr=subprocess.STDOUT)
    if (run / "log.jsonl").exists():
        print(summarize(run / "log.jsonl"))
    else:
        print("no log was written; see", run / "stdout.log")
    return done.returncode


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("command", choices=("build", "ask", "read"))
    parser.add_argument("request", help="the goal or request, or for read: the run folder")
    parser.add_argument("--provider", default="anthropic")
    parser.add_argument("--model")
    parser.add_argument("--minutes", type=float, default=30)
    parser.add_argument("--sandman", action="store_true", help="copy the owner's Sandman switches into the trial")
    parser.add_argument("--run", help="the run folder (default: a new one under /tmp)")
    parser.add_argument("--seed", help="a folder copied into the workspace before the run")
    parser.add_argument("--apps", help="an mcp.json whose servers the trial's Dream connects to")
    parser.add_argument("--native", action="store_true",
                        help="the provider's own agent program (Claude Agent SDK) with Dream's tools over MCP, "
                             "not Dream's tool loop")
    args = parser.parse_args(argv)
    if args.command == "read":
        log = Path(args.request) / "log.jsonl"
        if not log.is_file():
            print(f"no log at {log}: give the run folder a trial printed when it started")
            return 1
        print(summarize(log))
        return 0
    if not args.model:
        parser.error("--model is required: name the exact model to spend on (agent_catalog or the start screen lists them)")
    if args.child:
        asyncio.run(child(args))
        return 0
    return parent(args)


if __name__ == "__main__":
    raise SystemExit(main())
