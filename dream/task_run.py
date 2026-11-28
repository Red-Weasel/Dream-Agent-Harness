"""One task, one real Dream session, no window (DREAM-715).

    python -m dream.task_run --workspace /app --prompt-file instruction.md --record /logs/agent/dream

The prompt goes in as the first message, as one typed into Dream's chat is; the session is Dream's real engine and
chat loop on the workspace (so a turn that stops on an unfinished tool call is asked to carry on, as in the owner's
chat), in Auto mode, with its own empty Dream root (no memory, no notes, no earlier conversation, no outside
tool servers). Nothing is answered on the model's behalf; when the engine cuts a turn short, the next turn is
started with the sentence Dream's keep-working mode uses. The record folder gets:

    result.json    how it ended, what it did, what it used (tokens in, cached, out; the largest prompt), and how
                   fast the engine wrote and read for it (tok/s and prefill, as the engine measured them)
    session.json   the whole conversation as Dream holds it
    live.jsonl     what it is doing as it does it, in the lines the coding quiz writes (the agent list reads them)

A control folder (--control, default: `control` in the record folder) is how it is paused or stopped from outside: a
file named `pause` makes it wait between requests until the file is gone; a file named `stop` ends it within a second.
The record is readable by everyone on purpose: in a container it is written as root and read from the host.

Made for a benchmark task inside a container (DeepSWE under Pier), where the engine is reached at DREAM_MACHX_URL
through the container's proxy; it runs anywhere a Dream session does. Exit status 0 when a session ran, however it
ended; 2 when it never got a reply (the set-up is wrong, not the model)."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import sys
import time
from contextlib import nullcontext
from pathlib import Path

LEAN = {"DREAM_SEMANTIC_MEMORY": "0", "DREAM_RERANK": "0", "DREAM_AUTO_FILE": "0", "DREAM_GUI": "0",
        "DREAM_PROJECT_FILES": "0"}


# What Dream's keep-working mode says when it picks up a turn the engine cut short (dream/core/session_goal.py).
CONTINUE = ("[Dream] The previous turn ended incomplete ({kind}): nothing after that point ran. Pick the work up from "
            "there in smaller steps, or by another route; do not redo what already finished.")
HOST_ONLY = ("roles", "blender")           # settings that name another account or a program on the owner's computer


def _arguments(argv):
    parser = argparse.ArgumentParser(prog="python -m dream.task_run", description=__doc__.split("\n\n")[0])
    parser.add_argument("--workspace", required=True, help="the folder Dream works in")
    parser.add_argument("--record", required=True, help="where the result, the conversation and the live lines go")
    where = parser.add_mutually_exclusive_group(required=True)
    where.add_argument("--prompt-file", help="a file holding the task, sent unchanged")
    where.add_argument("--prompt", help="the task itself")
    parser.add_argument("--name", default=None, help="what the live lines call this task; default: the workspace's name")
    parser.add_argument("--provider", default="machx")
    parser.add_argument("--model", default=None, help="default: the model the local engine is serving")
    parser.add_argument("--mode", default="auto", choices=["auto", "accept-edits", "ask", "plan"])
    parser.add_argument("--temperature", type=float, default=None)
    parser.add_argument("--top-p", type=float, default=None)
    parser.add_argument("--thinking", choices=["on", "off"], default=None)
    parser.add_argument("--top-k", type=int, default=None)
    parser.add_argument("--min-p", type=float, default=None)
    parser.add_argument("--repeat-penalty", type=float, default=None, help="1 = off")
    parser.add_argument("--presence-penalty", type=float, default=None)
    parser.add_argument("--frequency-penalty", type=float, default=None)
    parser.add_argument("--max-tokens", type=int, default=None,
                        help="the most one reply may use, thinking included; Dream's own default is small (4,096)")
    parser.add_argument("--effort", default=None,
                        help="the reasoning effort, sent with every request and not lowered between steps: an account "
                             "model's, or the local model's (low, medium, high, xhigh); none = the provider's own")
    parser.add_argument("--shared-signin", action="store_true", help="an account's model through Dream's sign-in")
    parser.add_argument("--minutes", type=float, default=None, help="a limit on time worked; none by default")
    parser.add_argument("--root", default=None, help="the Dream root to use; default: a new one in the record folder")
    parser.add_argument("--control", default=None, help="the folder watched for `pause` and `stop`")
    parser.add_argument("--carry-on", type=int, default=3,
                        help="when the engine cuts a turn short (a malformed tool call, the output ceiling, ...), start "
                             "the next turn at once, as Dream's keep-working mode does; give up after this many such "
                             "turns in a row without one tool call. 0 = end on the first")
    parser.add_argument("--settings", default=None,
                        help="a Dream behaviour-settings file (data/runtime-settings.json) to run with; the entries "
                             "that name other programs or accounts on the computer it came from are left out")
    return parser.parse_args(argv)


def _environment(args) -> Path:
    """Set before any of Dream is imported: its settings are read when its modules load."""
    os.umask(0o022)
    record = Path(args.record).expanduser().resolve()
    record.mkdir(parents=True, exist_ok=True)
    try:
        record.chmod(0o755)
    except OSError:
        pass
    root = Path(args.root).expanduser().resolve() if args.root else record / "root"
    os.environ["DREAM_ROOT"] = str(root)
    if args.settings:                      # as the quiz does for each problem: the owner's behaviour settings, copied in
        try:
            carried = json.loads(Path(args.settings).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            carried = None
        if isinstance(carried, dict):
            (root / "data").mkdir(parents=True, exist_ok=True)
            kept = {key: value for key, value in carried.items() if key not in HOST_ONLY}
            (root / "data" / "runtime-settings.json").write_text(json.dumps(kept, indent=1))
    for key, value in LEAN.items():
        os.environ.setdefault(key, value)
    os.environ.setdefault("DREAM_MCP_CONFIG", str(record / "no-mcp.json"))
    os.environ.setdefault("DREAM_PLUGINS_DIR", str(record / "no-plugins"))
    for key in ("DREAM_DB", "DREAM_LIBRARY_DB", "DREAM_CONSOLIDATE", "DREAM_DESKTOP_SESSION_FILE",
                "DREAM_WORKSPACE_HOST", "DREAM_BOT_ID"):
        os.environ.pop(key, None)
    return record


async def _session(args, record: Path, prompt: str) -> dict:
    from .core.engine import Engine
    from .core.session_goal import INCOMPLETE_TURN
    from .quiz_eval import EXITED, LIVE_FILE, _Live, _Speed, _context, _short
    speed = _Speed()                       # DREAM-724: tok/s and prefill, as the engine measured them
    began = time.monotonic()
    result = {"provider": args.provider, "model": args.model, "ended": "error", "error": "", "seconds": 0,
              "requests": 0, "tool_calls": 0, "failed_tool_calls": 0, "nonzero_exits": 0, "wrong_calls": 0,
              "recovered_calls": 0, "input_tokens": 0, "cached_tokens": 0, "output_tokens": 0, "peak_prompt_tokens": 0,
              "reported_model": None, "turns": 0, "carried_on": 0}
    options = nullcontext()
    if args.provider == "machx":
        from .local import machx
        from .local.settings import session_options
        if not args.model:
            args.model = result["model"] = machx.served_model_id()
        if not args.model:
            result["error"] = "The local engine did not answer with a model: is it serving, and is its address right?"
            return result
        chosen = {key: value for key, value in (
            ("temperature", args.temperature), ("top_p", args.top_p), ("max_tokens", args.max_tokens),
            ("top_k", args.top_k), ("min_p", args.min_p), ("repeat_penalty", args.repeat_penalty),
            ("presence_penalty", args.presence_penalty), ("frequency_penalty", args.frequency_penalty),
            ("thinking", None if args.thinking is None else args.thinking == "on")) if value is not None}
        if chosen:
            options = session_options(chosen, args.model)
    try:                                   # made readable before the quiz's writer opens it (it would make it private)
        os.close(os.open(record / LIVE_FILE, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644))
        os.chmod(record / LIVE_FILE, 0o644)
    except OSError:
        pass
    said = _Live(record, args.name or Path(args.workspace).resolve().name)
    control = Path(args.control).expanduser() if args.control else record / "control"
    paused = {"yes": False}

    async def hold():
        """Between requests: wait here while a `pause` file is in the control folder. The request before has finished
        and the next has not been sent, so the engine is idle meanwhile."""
        if not (control / "pause").exists():
            return
        said.flush()
        paused["yes"] = True
        said.write(kind="status", status="paused", text="Paused by you between requests.")
        try:
            while (control / "pause").exists() and not (control / "stop").exists():
                await asyncio.sleep(0.3)
        finally:
            paused["yes"] = False
        said.write(kind="status", status="running", text="Resumed by you.")
    said.write(kind="status", status="running", text=" ".join(prompt.split())[:200])
    engine, called, waiting, partial, over = None, {}, set(), {"thinking": "", "text": ""}, {"limit": False}
    task = asyncio.current_task()
    try:
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    except (NotImplementedError, RuntimeError, ValueError):
        pass

    async def watch(limit: float):
        worked, last = 0.0, time.monotonic()
        while worked < limit:
            await asyncio.sleep(min(1.0, max(0.05, limit - worked)))
            now = time.monotonic()
            if not paused["yes"]:
                worked += min(now - last, 3.0)
            last = now
        over["limit"] = True
        task.cancel()

    async def stopped():
        while not (control / "stop").exists():
            await asyncio.sleep(0.5)
        task.cancel()
    watcher = asyncio.create_task(watch(args.minutes * 60)) if args.minutes else None
    stopper = asyncio.create_task(stopped())
    try:
        with options:
            account = {"shared_signin": True} if args.shared_signin else {}
            engine = Engine(provider=args.provider, model=args.model, workspace=Path(args.workspace).resolve(),
                            mode_getter=lambda: args.mode, **account)
            if args.effort:
                engine.effort = args.effort
            await engine.start()
            if args.effort and callable(getattr(engine, "set_effort", None)):
                engine.set_effort(args.effort)
            failed, text, idle = None, prompt, 0
            while True:
                failed, cut, before = None, "", result["tool_calls"]
                await hold()
                said.write(kind="request", request_index=said.round, **_context(engine), **speed.line())
                # DREAM-720: the path the owner's chat takes, not the plainer one loops use: a turn that stops with a
                # call left open, or right after a failed call, is told nothing ran and asked for the next call.
                async for event in engine.ask_chat(text):
                    data = event.data
                    if event.kind in ("thinking_delta", "text_delta") and isinstance(data, str):
                        said.delta(event.kind, data)
                        key = "thinking" if event.kind == "thinking_delta" else "text"
                        partial[key] = (partial[key] + data)[-200000:]
                    elif event.kind == "tool_use" and isinstance(data, dict):
                        result["tool_calls"] += 1
                        said.flush()
                        ident = str(data.get("id") or "")
                        called[ident] = str(data.get("name") or "")
                        waiting.add(ident)
                        said.write(kind="tool_use", request_index=said.round,
                                   data={"id": ident, "name": called[ident] or "tool", "input": _short(data.get("input"))})
                    elif event.kind == "tool_result" and isinstance(data, dict):
                        ident = str(data.get("id") or "")
                        text = data.get("content") if isinstance(data.get("content"), str) else json.dumps(data.get("content"), default=str)
                        if data.get("is_error"):
                            if "bash" in called.get(ident, "") and EXITED.match(text):
                                result["nonzero_exits"] += 1       # the command ran and ended with an error: not a failed call
                            else:
                                result["failed_tool_calls"] += 1
                                if text.startswith("Invalid arguments for "):
                                    result["wrong_calls"] += 1
                        waiting.discard(ident)
                        said.write(kind="tool_result", request_index=said.round,
                                   data={"id": ident, "is_error": bool(data.get("is_error")), "content": _short(text)})
                        if not waiting:                        # every result is in: the next request goes out ...
                            await hold()                       # ... unless it is paused: then it waits here
                            said.write(kind="request", request_index=said.round, **_context(engine), **speed.line())
                    elif event.kind == "assistant_done":
                        said.flush()
                        said.write(kind="response", request_index=said.round, **_context(engine), **speed.line())
                        said.round += 1
                        partial.update(thinking="", text="")
                    elif event.kind == "stats" and isinstance(data, dict) and type(data.get("prompt_tokens")) is not int:
                        speed.add(data)
                    elif event.kind == "stats" and isinstance(data, dict):
                        speed.add(data)
                        result["requests"] += 1                    # one request's own counts, as the engine gave them
                        result["input_tokens"] += data["prompt_tokens"]
                        result["cached_tokens"] += data.get("cached") if type(data.get("cached")) is int else 0
                        result["peak_prompt_tokens"] = max(result["peak_prompt_tokens"], data["prompt_tokens"])
                    elif event.kind == "result" and isinstance(data, dict):
                        whole = data.get("stats") if isinstance(data.get("stats"), dict) else {}
                        if type(whole.get("completion_tokens")) is int:
                            result["output_tokens"] += whole["completion_tokens"]
                        if not result["requests"] and type(whole.get("prompt_tokens")) is int:
                            result["input_tokens"] += whole["prompt_tokens"]
                        cut = str(data.get("subtype") or "")
                        if data.get("is_error"):
                            info = data.get("failure") if isinstance(data.get("failure"), dict) else {}
                            failed = " · ".join(str(info[k]) for k in ("code", "message") if info.get(k)) \
                                or str(data.get("subtype") or "the request failed")
                    elif event.kind == "system" and isinstance(data, str) and data.strip():
                        said.flush()                               # Dream's own notices: it asked the model to carry on, ...
                        said.write(kind="status", status="running", text=" ".join(data.split())[:300])
                result["turns"] += 1
                kind = "output_length" if cut == "length" else cut
                if kind not in INCOMPLETE_TURN or args.carry_on <= 0:
                    break
                # The engine cut the turn short; nothing was refused and nobody is here to press Continue. Dream's
                # keep-working mode picks such a turn up at once (DREAM-509); so does this, in that mode's words.
                idle = 0 if result["tool_calls"] > before else idle + 1
                if idle >= args.carry_on:
                    failed = f"{kind} · {idle} turns in a row were cut short without one tool call"
                    break
                result["carried_on"] += 1
                said.write(kind="status", status="running",
                           text=f"The turn was cut short ({kind}); Dream asked the model to pick the work up.")
                text = CONTINUE.format(kind=kind)
            result.update(ended="error" if failed else "finished", error=(failed or "")[:500])
    except asyncio.CancelledError:
        result.update(ended="time_limit" if over["limit"] else "stopped", error="")
    except Exception as exc:
        result.update(ended="error", error=f"{type(exc).__name__}: {exc}"[:500])
    finally:
        if watcher is not None:
            watcher.cancel()
        stopper.cancel()
        backend = getattr(engine, "backend", None)
        result["recovered_calls"] = int(getattr(backend, "_text_recovered_calls", 0) or 0)
        result.update(speed.totals())
        result["seconds"] = round(time.monotonic() - began)
        try:
            identity = engine.model_identity() if engine is not None else {}
            result["reported_model"] = identity.get("reported") if isinstance(identity, dict) else None
        except Exception:
            pass
        messages = getattr(backend, "messages", None)
        saved = {"messages": messages if isinstance(messages, list) else []}
        if result["ended"] != "finished" and (partial["thinking"] or partial["text"]):
            saved["unfinished_reply"] = dict(partial)
        try:
            (record / "session.json").write_text(json.dumps(saved, default=str))
            (record / "session.json").chmod(0o644)
        except (OSError, TypeError, ValueError):
            pass
        facts = f"{result['tool_calls']} tool calls · {result['seconds']} s"
        end = {"finished": ("completed", "Finished · " + facts), "time_limit": ("interrupted", "Stopped at its time limit · " + facts),
               "stopped": ("interrupted", "Stopped before it finished · " + facts)}.get(
                   result["ended"], ("failed", "The session failed: " + (result["error"] or "no reply")[:300]))
        said.write(kind="status", status=end[0], text=end[1])
        said.close()
        if engine is not None:
            try:
                await asyncio.wait_for(engine.stop(consolidate=False), 3 if result["ended"] == "stopped" else 30)
            except BaseException:
                pass
    return result


def main(argv=None) -> int:
    args = _arguments(sys.argv[1:] if argv is None else argv)
    record = _environment(args)
    prompt = Path(args.prompt_file).read_text(encoding="utf-8") if args.prompt_file else args.prompt
    try:
        result = asyncio.run(_session(args, record, prompt))
    except BaseException as exc:                                   # the session could not even be set up
        result = {"provider": args.provider, "model": args.model, "ended": "error",
                  "error": f"{type(exc).__name__}: {exc}"[:500], "tool_calls": 0, "output_tokens": 0}
    (record / "result.json").write_text(json.dumps(result, indent=1, default=str))
    print(json.dumps({key: result.get(key) for key in ("ended", "error", "model", "seconds", "requests", "tool_calls",
                                                         "input_tokens", "cached_tokens", "output_tokens")}))
    never_answered = result.get("ended") == "error" and not result.get("tool_calls") and not result.get("output_tokens")
    return 2 if never_answered else 0


if __name__ == "__main__":
    sys.exit(main())
