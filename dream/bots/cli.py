"""`dream bots host | url | open` (DREAM-300): the Bots runner from a terminal.

`dream/__main__.py` hands `dream bots ...` here; `python -m dream.bots.cli` works the same way.
"""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import sys

USAGE = """\
usage: dream bots host [--parent PID]   run the Bots runner until it is stopped (Ctrl-C) or PID exits
       dream bots url                   print the address of the running Bots page
       dream bots open                  open the running Bots page in the browser
"""
NOT_RUNNING = "Bots is not running. Start it with `dream bots host` or open Dream Desktop."


def main(argv: list[str]) -> int:
    if argv and argv[0] in ("--help", "-h", "help"):
        print(USAGE, end="")
        return 0
    command, rest = (argv[0], argv[1:]) if argv else ("", [])
    if command == "host":
        parent = None
        if rest:
            if len(rest) != 2 or rest[0] != "--parent" or not rest[1].isdigit():
                return _usage_error()
            parent = int(rest[1])
        return asyncio.run(_host(parent))
    if command in ("url", "open"):
        from . import paths
        from .runner import read_discovery

        found = read_discovery(paths.runner_discovery())
        if found is None:
            print(NOT_RUNNING, file=sys.stderr)
            return 1
        base, token = found
        address = f"{base}/#token={token}"
        print(address)
        if command == "open":
            _open(address)
        return 0
    return _usage_error()


def _usage_error() -> int:
    print(USAGE, end="", file=sys.stderr)
    return 2


async def _host(parent: int | None) -> int:
    from . import runner

    try:
        from .host import BotHost
    except ModuleNotFoundError as exc:
        # Only the host module itself may be absent (it lands with B2); a missing import inside it is a fault.
        if exc.name != "dream.bots.host":
            raise
        host_factory = None
    else:
        host_factory = BotHost.start
    return await runner.serve(parent=parent, host_factory=host_factory)


def _open(address: str) -> None:
    """Hand the address to the desktop's browser (xdg-open). Without an opener the printed address is the answer."""
    opener = shutil.which("xdg-open")
    if opener is None:
        return
    try:
        subprocess.Popen([opener, address], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError as exc:
        print(f"Could not start the browser ({exc}). Open the address above yourself.", file=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
