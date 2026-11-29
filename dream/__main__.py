"""Entrypoint: ``dream`` / ``python -m dream`` / ``dream local``."""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys


def main() -> None:
    from .environment import NumericEnvironmentError, numeric_environment_errors
    try:
        # Fail before picker/native/provider imports. Keep CLI help available
        # for recovery; diagnostics reports every invalid known setting.
        if sys.argv[1:] not in (['-h'], ['--help']):
            errors = numeric_environment_errors()
            if errors:
                raise errors[0]
            from . import config
            config.apply_saved_numeric()   # the Settings tab's saved numbers, before anything reads them
        _main()
    except NumericEnvironmentError as error:
        raise SystemExit(str(error)) from None


def _main() -> None:
    argv = sys.argv[1:]

    if argv and argv[0] == "media":
        from .media.cli import main as media_main
        raise SystemExit(media_main(argv[1:]))

    if argv and argv[0] == "desktop":
        from .desktop.launcher import launch

        raise SystemExit(launch(argv[1:]))

    if argv and argv[0] == "bots":
        from .bots.cli import main as bots_main

        raise SystemExit(bots_main(argv[1:]))

    if argv and argv[0] in {"status", "profile", "settings", "engine", "extensions", "backup", "runs"}:
        from .management import main as manage
        raise SystemExit(manage(argv))

    # The picker and local launcher share profile selection with explicit
    # providers. Set this before constructing either App/Engine.
    argv = [piece for arg in argv for piece in (arg.split("=", 1) if arg.startswith("--profile=") else [arg])]
    if "--profile" in argv:
        pos = argv.index("--profile")
        if pos + 1 >= len(argv) or argv[pos + 1] not in {"auto", "lean", "balanced", "frontier"}:
            raise SystemExit("--profile requires auto, lean, balanced or frontier")
        os.environ["DREAM_PROFILE"] = argv[pos + 1]
        argv = argv[:pos] + argv[pos + 2:]

    # Bare `dream` → the engine picker: Claude, a local GGUF (MachX), or — as the
    # later phases land — a signed-in frontier CLI or Dream MoE. Flags still route
    # to the full CLI below (`dream --provider anthropic …`); `dream local` remains
    # the direct-to-MachX spelling.
    if not argv:
        keep_hot = os.environ.get("DREAM_KEEP_MACHX") == "1"
        from .tui.picker import run_picker

        try:
            asyncio.run(run_picker(keep_hot=keep_hot))
        except KeyboardInterrupt:
            pass
        return

    # `dream local` → interactive MachX launcher (pick model, context, GPUs).
    # Exiting unloads the GPUs; --keep-hot (or DREAM_KEEP_MACHX=1) keeps the
    # model loaded for a fast next boot.
    if argv[0] == "local":
        from . import config

        if "--gui" in argv:
            config.GUI = True
        no_consolidate = "--no-consolidate" in argv
        keep_hot = "--keep-hot" in argv or os.environ.get("DREAM_KEEP_MACHX") == "1"
        from .local.launcher import run_local

        try:
            asyncio.run(run_local(
                consolidate_on_exit=config.CONSOLIDATE_ON_EXIT and not no_consolidate,
                keep_hot=keep_hot))
        except KeyboardInterrupt:
            pass
        return

    # `dream sleepwalk run-due`: the background timer's one tick (DREAM-161).
    if argv[:2] == ["sleepwalk", "run-due"]:
        from .sleepwalk.scheduler import run_due

        raise SystemExit(asyncio.run(run_due()))

    parser = argparse.ArgumentParser(
        prog="dream", description="Dream — a personal multi-model agent harness. Use --profile auto|lean|balanced|frontier."
    )
    parser.add_argument(
        "--provider",
        choices=["anthropic", "machx", "openai", "xai", "codex", "grok", "gemini", "antigravity"],
        default="anthropic",
        help="Model provider. Default: anthropic (Claude). codex/grok/antigravity are the "
             "subscription CLIs; xai is the xAI HTTP API. For MachX, prefer `dream local`.",
    )
    parser.add_argument("--model", default=None, help="Model id/alias for the provider.")
    parser.add_argument(
        "--no-consolidate", action="store_true", help="Skip end-of-session memory consolidation."
    )
    parser.add_argument(
        "--workspace", default=None,
        help="Directory Dream works in this session (reads anywhere; writes outside ask first).",
    )
    parser.add_argument(
        "--gui", action="store_true",
        help="Start Dream Studio — Dream's whole interface for this session, in your browser, "
             "alongside the terminal; its address is printed once. Loopback only, token-guarded. "
             "To use it from another machine, set DREAM_GUI_PORT to a fixed port, forward that port "
             "over SSH (ssh -L PORT:127.0.0.1:PORT host) and open the printed address there, key and all.",
    )
    parser.add_argument(
        "--serve", action="store_true",
        help="Dream for a browser with no terminal: for another machine, a service, or a start by an agent. "
             "Implies --gui, reads nothing from this shell, prints the address on a line of its own and runs "
             "until it is stopped (Ctrl-C or kill). Questions Dream would ask in the terminal are asked in the page.",
    )
    parser.add_argument("--bot", metavar="HOME", default=None,
                        help="Run manually as the bot whose folder is HOME (the Bots host runs engines in-process).")
    parser.add_argument(
        "--loop", metavar="GOAL", default=None, help="Run autonomously toward GOAL, then exit."
    )
    parser.add_argument(
        "--goal", metavar="CONDITION", default=None,
        help="Run a session goal with separate tool-free completion evaluation, then exit. "
             "Requires explicit --mode; exits 0 only when achieved. Unlike --loop, "
             "this does not start the durable autonomous worker.",
    )
    parser.add_argument("--iterations", type=int, default=None,
                        help="Optional positive autonomous iteration limit; unlimited when omitted.")
    parser.add_argument("--resume-run", metavar="ID", help="Resume an existing durable autonomous run")
    parser.add_argument("--phase-plan", metavar="FILE", help="Run an operator-selected immutable JSON phase schedule")
    parser.add_argument("--resume-schedule", metavar="ID", help="Resume a schedule using the same --phase-plan")
    parser.add_argument("--reconcile-check", action="append", default=[], metavar="CHECK_ID=REPORT",
                        help="Explicit owner report for an interrupted schedule host check")
    parser.add_argument("--resume-note", help="What you verified about interrupted actions, or input resolving a pause")
    parser.add_argument("--reconcile-action", action="append", default=[], metavar="ACTION_ID=REPORT",
                        help="Explicit owner report about one uncertain managed action; repeat for multiple actions.")
    parser.add_argument(
        "--mode",
        choices=["ask", "accept-edits", "auto", "plan"],
        default=None,
        help="Permission mode. Headless --loop defaults to 'auto': confined shell "
             "commands run without asking, anything reaching outside the workspace "
             "still asks (and with nobody to ask, is refused). Pass accept-edits to "
             "keep the interactive default, where every shell command is declined.",
    )
    args = parser.parse_args(argv)
    if args.goal is not None:
        if not args.goal.strip() or len(args.goal) > 4000 or "\x00" in args.goal:
            parser.error("--goal requires a nonempty condition of at most 4000 characters without NUL characters")
        conflicts = [flag for flag, value in (
            ("--loop", args.loop), ("--resume-run", args.resume_run),
            ("--phase-plan", args.phase_plan), ("--resume-schedule", args.resume_schedule),
            ("--iterations", args.iterations), ("--bot", args.bot),
        ) if value is not None]
        if conflicts:
            parser.error("--goal cannot be combined with " + ", ".join(conflicts))
        if args.mode is None:
            parser.error("--goal requires --mode ask, accept-edits, auto or plan")
        args.goal = args.goal.strip()
    if args.iterations is not None and args.iterations < 1:
        parser.error("--iterations must be a positive integer; omit it for no iteration limit")
    if args.bot is not None and args.mode is None:
        parser.error("--bot requires --mode")   # a bot runs at its saved level, never Dream's default (DREAM-300)

    from .core.run_resume import reconciliation_actions
    try:
        reconciled_actions = reconciliation_actions(args.reconcile_action)
        reconciled_checks = reconciliation_actions(args.reconcile_check)
    except ValueError as exc:
        parser.error(str(exc))
    if reconciled_actions and not (args.resume_run or args.resume_schedule):
        parser.error("--reconcile-action requires --resume-run or --resume-schedule")

    phase_plan = None
    if args.resume_schedule is not None and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,99}', args.resume_schedule):
        parser.error("--resume-schedule requires a canonical schedule ID")
    if args.phase_plan is not None:
        if not args.phase_plan.strip():
            parser.error("--phase-plan requires a nonempty plan path")
        if args.loop is not None or args.resume_run is not None or args.iterations is not None:
            parser.error("--phase-plan has its own fixed goal and limits; omit --loop, --resume-run and --iterations")
        if reconciled_checks and not args.resume_schedule:
            parser.error("--reconcile-check requires --resume-schedule")
        if args.resume_note is not None and (not args.resume_schedule or not args.resume_note.strip() or len(args.resume_note) > 8192):
            parser.error("--resume-note requires explicit --resume-schedule and a meaningful report of at most 8192 characters")
        if any(len(report) > 4096 for report in [*reconciled_actions.values(), *reconciled_checks.values()]):
            parser.error("Schedule reconciliation reports are limited to 4096 characters")
        from pathlib import Path
        from .core.providers import get_provider
        if get_provider(args.provider).kind != 'openai':
            parser.error("Phase schedules require a compatible HTTP backend with actual managed receipts; native CLI/SDK is unqualified")
        from .core.phase_plan import load_phase_plan
        try:
            phase_plan = load_phase_plan(args.phase_plan, workspace=Path(args.workspace or Path.cwd()))
            args.workspace = str(phase_plan.workspace)
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
    elif args.resume_schedule or reconciled_checks:
        parser.error("--resume-schedule and --reconcile-check require --phase-plan")

    if args.resume_run:
        from . import config
        from .core.run_state import RunState
        if args.loop:
            parser.error("--resume-run uses the recorded goal; omit --loop")
        try:
            state = RunState(config.LOOP_DIR, args.resume_run)
            try:
                args.loop = state.state["goal"]
                args.workspace = args.workspace or state.state["worker_workspace"]
            finally:
                state.close()
        except (OSError, ValueError, KeyError) as exc:
            parser.error(str(exc))
    elif args.resume_note and not args.resume_schedule:
        parser.error("--resume-note requires --resume-run")

    try:
        from . import config
        from .tui.app import App
        app = App(
            provider=args.provider, model=args.model,
            consolidate_on_exit=config.CONSOLIDATE_ON_EXIT and not args.no_consolidate,
            workspace=args.workspace,
            gui=args.gui or args.serve or config.GUI,
            bot=args.bot,
        )
        app.serve = bool(args.serve)
        if app.serve:
            # A start by an agent is read by an agent: the Claude library's 6 KB developer notice about tool
            # permissions (one line naming every tool) buried the address it has to find.
            import warnings
            warnings.filterwarnings("ignore", message=r"can_use_tool will not be invoked")
        # A headless loop has nobody to answer a permission prompt, so accept-edits —
        # which asks for EVERY shell command — silently refuses all of them. Measured:
        # Dream was blocked in 11 of 11 unattended benchmark runs and solved the tasks
        # by reasoning instead of executing. 'auto' still asks for anything not
        # provably confined to the workspace, so the boundary holds.
        if args.mode:
            app.mode = args.mode
        elif args.loop or phase_plan is not None:
            app.mode = "auto"
        if args.goal is not None:
            result = asyncio.run(app.run_goal(args.goal))
            raise SystemExit(0 if isinstance(result, dict) and result.get("state") == "achieved" else 1)
        elif phase_plan is not None:
            asyncio.run(app.run_phase_schedule(phase_plan, resume_schedule_id=args.resume_schedule,
                resume_note=args.resume_note, reconciled_actions=reconciled_actions,
                reconciled_checks=reconciled_checks))
        elif args.loop:
            options = {"resume_run_id": args.resume_run, "resume_note": args.resume_note, "reconciled_actions": reconciled_actions} if args.resume_run else {}
            asyncio.run(app.run_autonomous(args.loop, args.iterations, **options))
        else:
            asyncio.run(app.run())
    except KeyboardInterrupt:
        if args.goal is not None:
            raise SystemExit(1) from None
    finally:
        if phase_plan is not None:
            close = getattr(phase_plan, 'close', None)
            if callable(close):
                close()


if __name__ == "__main__":
    from .desktop.crash_log import enable
    stop_crash_log = enable()   # DREAM-086: only the desktop window's Terminal session sets the file
    try:
        main()
    finally:
        stop_crash_log()
