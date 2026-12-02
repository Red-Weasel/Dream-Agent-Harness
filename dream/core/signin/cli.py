"""Terminal sign-in: signin <provider> [--code | --paste] [--open] | signout <provider> | status.

The link is printed; the browser opens only with --open (plan Pineapple 6). Nothing printed is ever a token, a code
the provider issued, an account id or an email: the device code the owner types is the one exception, by design."""
from __future__ import annotations

import argparse
import asyncio
import io
import os
import stat
import sys
import webbrowser

from . import FLOWS, GOOGLE, LABELS, UNKNOWN, flow_for, forget_google, refuse_google, resolve_provider
from . import store as signin_store
from .manager import SignIn
from .oauth import CANCELLED, SignInFailed, plain_error
from .store import StoreUnavailable

POLL = 0.2
CHOICES = "claude, chatgpt, grok, copilot"


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m dream.core.signin",
        description="Sign in to a model provider with your subscription; the sign-in is kept in the system keyring.")
    commands = parser.add_subparsers(dest="command", required=True)
    signin = commands.add_parser("signin", help=f"sign in to a provider ({CHOICES})")
    signin.add_argument("provider")
    method = signin.add_mutually_exclusive_group()
    method.add_argument("--code", action="store_true", help="use device authorization (ChatGPT or Grok)")
    method.add_argument("--paste", action="store_true", help="paste the final browser address or code (Claude)")
    signin.add_argument("--open", action="store_true", help="open the sign-in link in your browser")
    signout = commands.add_parser("signout", help="forget the saved sign-in on this computer")
    signout.add_argument("provider")
    commands.add_parser("status", help="which providers are signed in")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)
    try:
        if args.command == "status":
            return _status()
        provider = resolve_provider(args.provider)
        if provider == GOOGLE:
            # DREAM-834: Gemini signs in inside Google's own program. A sign-in an older version saved is removed
            # from this computer (nothing is sent to Google) and the request is answered in plain words.
            forget_google(signin_store.default_store())
            refuse_google(provider)
        if args.command == "signout":
            return _signout(provider)
        if args.paste and provider == "grok":
            raise ValueError("Grok uses device authorization; omit --paste.")
        return _signin(provider, code=args.code, open_browser=args.open, paste=args.paste)
    except ValueError as exc:
        text = str(exc)
        print(f"{text} Choose one of: {CHOICES}." if text == UNKNOWN else text, file=sys.stderr)
        return 2
    except StoreUnavailable as exc:
        print(exc, file=sys.stderr)
        return 1


def _status() -> int:
    store = signin_store.default_store()
    lines = []
    for provider, label in LABELS.items():
        if provider == GOOGLE:       # DREAM-834: nothing of Google's is kept here, and nothing is read
            lines.append(f"{label}: signs in inside Antigravity")
            continue
        if provider not in FLOWS:
            lines.append(f"{label}: not available yet")
            continue
        signed = signin_store.state(provider, store)["signed"]     # StoreUnavailable: the one line printed
        lines.append(f"{label}: {'signed in' if signed else 'not signed in'}")
    print("\n".join(lines))
    return 0


def _signout(provider: str) -> int:
    manager = SignIn(signin_store.default_store(), {})
    try:
        asyncio.run(manager.sign_out(provider))
    except KeyboardInterrupt:
        print(CANCELLED)
        return 1
    except Exception as exc:
        print(plain_error(exc, LABELS[provider]), file=sys.stderr)
        return 1
    print(f"Signed out of {LABELS[provider]} on this computer.")
    return 0


def _signin(provider: str, *, code: bool, open_browser: bool, paste: bool = False) -> int:
    flow = flow_for(provider)
    manager = SignIn(signin_store.default_store(), {provider: flow})
    try:
        return asyncio.run(_run(manager, provider, LABELS[provider], code=code, open_browser=open_browser, paste=paste))
    except KeyboardInterrupt:
        print(CANCELLED)
        return 1


async def _read_paste() -> str:
    """Cancellable terminal input without an executor thread left blocked on stdin."""
    print("Paste the final browser address or code (input hidden; Ctrl-C cancels): ", end="", flush=True)
    stream = sys.stdin
    if isinstance(stream, io.StringIO):
        value = stream.readline(8193)
        if not value:
            raise EOFError
        return value.rstrip("\r\n")
    try:
        fd = stream.fileno()
        if stat.S_ISREG(os.fstat(fd).st_mode):
            value = stream.readline(8193)
            if not value:
                raise EOFError
            return value.rstrip("\r\n")
    except (AttributeError, OSError, ValueError):
        raise SignInFailed("Terminal input is unavailable. Use the sign-in page in Dream.") from None
    loop = asyncio.get_running_loop()
    future = loop.create_future()
    data = bytearray()
    saved = None
    terminal = None
    registered = False

    def readable():
        if future.done():
            loop.remove_reader(fd)
            return
        try:
            value = os.read(fd, 1)
            if not value:
                if data:
                    future.set_result(data.decode("utf-8", errors="replace"))
                else:
                    future.set_exception(EOFError())
            elif value == b"\n":
                future.set_result(data.decode("utf-8", errors="replace").rstrip("\r"))
            elif len(data) >= 8192:
                future.set_exception(SignInFailed("The pasted response is too long. Start sign-in again."))
            else:
                data.extend(value)
        except OSError:
            future.set_exception(SignInFailed("Could not read terminal input. Start sign-in again."))
        if future.done():
            loop.remove_reader(fd)

    try:
        if os.isatty(fd):
            import termios
            terminal = termios
            saved = terminal.tcgetattr(fd)
            hidden = saved[:]
            hidden[3] &= ~terminal.ECHO
            terminal.tcsetattr(fd, terminal.TCSANOW, hidden)
        loop.add_reader(fd, readable)
        registered = True
        return await future
    except (ImportError, NotImplementedError, PermissionError):
        raise SignInFailed("Terminal input is unavailable. Use the sign-in page in Dream.") from None
    finally:
        if registered:
            loop.remove_reader(fd)
        if saved is not None:
            terminal.tcsetattr(fd, terminal.TCSANOW, saved)
        print(flush=True)


async def _wait_status(manager: SignIn, login_id: str) -> dict:
    while True:
        status = manager.status(login_id)
        if status["state"] != "pending":
            return status
        await asyncio.sleep(POLL)


async def _paste_or_complete(manager: SignIn, login_id: str, label: str) -> dict:
    waiting = asyncio.create_task(_wait_status(manager, login_id))
    reading = None
    try:
        while True:
            reading = asyncio.create_task(_read_paste())
            done, _ = await asyncio.wait({waiting, reading}, return_when=asyncio.FIRST_COMPLETED)
            if waiting in done:
                return waiting.result()
            try:
                text = reading.result()
            except EOFError:
                await manager.cancel(login_id)
                return manager.status(login_id)
            try:
                await manager.submit(login_id, text)
            except ValueError as exc:
                print(plain_error(exc, label), file=sys.stderr)
                continue
            return await waiting
    finally:
        tasks = [task for task in (waiting, reading) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _run(manager: SignIn, provider: str, label: str, *, code: bool, open_browser: bool,
               paste: bool = False) -> int:
    try:
        try:
            method = "device" if code else "paste" if paste and provider == "anthropic" else None
            begin = await manager.start(provider, method=method)
        except Exception as exc:
            print(plain_error(exc, label), file=sys.stderr)
            return 1
        if begin["mode"] == "device-code":
            print(begin["message"])
            if begin["user_code"] and begin["user_code"] not in begin["message"]:
                print(f"Enter this code at {begin['url']}: {begin['user_code']}")
            if open_browser and begin["url"]:
                webbrowser.open(begin["url"])
        elif open_browser:
            print(f"Opening {label}'s sign-in in your browser… If it does not open, use this link: {begin['url']}")
            webbrowser.open(begin["url"])
        else:
            print(f"Sign in to {label} at this link: {begin['url']}")
        print("Waiting for the sign-in to finish (Ctrl-C cancels)…", flush=True)
        try:
            status = await (_paste_or_complete(manager, begin["login_id"], label)
                            if paste and begin["mode"] == "auth-url" else _wait_status(manager, begin["login_id"]))
        except Exception as exc:
            print(plain_error(exc, label), file=sys.stderr)
            return 1
        print(status["message"], file=sys.stdout if status["state"] == "connected" else sys.stderr)
        return 0 if status["state"] == "connected" else 1
    finally:
        await manager.close()
