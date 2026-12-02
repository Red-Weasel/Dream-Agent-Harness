"""The terminal sign-in (P1, review I9): python -m dream.core.signin signin|signout|status. main() runs in a worker
thread (it owns its own event loop) while the test's loop serves the fake OAuth server and plays the browser."""
from __future__ import annotations

import asyncio
import contextlib
import io
import os
import re
import subprocess
import sys
import time
import webbrowser
from pathlib import Path

import pytest

from dream.core import signin
from dream.core.signin import cli, oauth, store
from dream.core.signin.openai import ChatGPTFlow
from signin_fakes import FakeOAuthServer, ScriptedFlow, follow_browser, free_port, make_credential

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
async def oauth_server():
    server = await FakeOAuthServer().start()
    try:
        yield server
    finally:
        await server.stop()


@pytest.fixture
def no_browser(monkeypatch):
    monkeypatch.setattr(webbrowser, "open", lambda *args, **kwargs: pytest.fail("the browser is opened only with --open"))


@pytest.fixture
def fake_flow(oauth_server, monkeypatch):
    port = free_port()
    monkeypatch.setitem(signin.FLOWS, "codex", lambda: ChatGPTFlow(oauth_server.endpoints(port)))
    monkeypatch.setattr(oauth, "MIN_POLL_INTERVAL", 0.01)
    return port


class Run:
    """main(argv) in a thread with its stdout and stderr captured; the test watches the output as it appears."""

    def __init__(self, argv: list[str]) -> None:
        self.out, self.err = io.StringIO(), io.StringIO()
        self.argv = argv

    def __call__(self) -> int:
        with contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(self.err):
            return cli.main(self.argv)

    async def start(self) -> "Run":
        self.future = asyncio.get_running_loop().run_in_executor(None, self)
        return self

    async def output_matching(self, pattern: str, timeout: float = 10.0) -> str:
        deadline = time.monotonic() + timeout
        while True:
            match = re.search(pattern, self.out.getvalue())
            if match:
                return match.group(0)
            if self.future.done() or time.monotonic() > deadline:
                raise AssertionError(f"no {pattern!r} in: {self.out.getvalue()!r} / {self.err.getvalue()!r}")
            await asyncio.sleep(0.02)

    async def exit_code(self) -> int:
        return await asyncio.wait_for(self.future, 30)


async def test_signin_chatgpt_prints_the_link_and_connects(oauth_server, fake_flow, no_browser):
    run = await Run(["signin", "chatgpt"]).start()
    url = await run.output_matching(r"http://127\.0\.0\.1:\d+/oauth/authorize\?\S+")
    assert "Sign in to ChatGPT at this link:" in run.out.getvalue()
    assert f"redirect_uri=http%3A%2F%2Flocalhost%3A{fake_flow}%2Fauth%2Fcallback" in url
    landing = await follow_browser(url)
    assert landing.status_code == 200
    assert await run.exit_code() == 0
    assert run.out.getvalue().rstrip().endswith("Connected to ChatGPT.") and run.err.getvalue() == ""
    cred = store.default_store().read("codex")
    assert cred is not None and cred.account == oauth_server.account
    for secret in oauth_server.secrets + [cred.account]:
        assert secret not in run.out.getvalue()


async def test_signin_code_prints_the_code(oauth_server, fake_flow, no_browser):
    oauth_server.pending_polls = 2
    run = await Run(["signin", "codex", "--code"]).start()
    line = await run.output_matching(r"Enter this code at \S+/codex/device: [A-F0-9]{4}-[A-F0-9]{4} \(it expires in 15 minutes\)")
    device = next(iter(oauth_server.devices.values()))
    assert device["user_code"] in line
    assert await run.exit_code() == 0
    assert "Connected to ChatGPT." in run.out.getvalue()
    assert store.default_store().read("codex").account == oauth_server.account


async def test_signin_open_uses_the_browser_only_when_asked(oauth_server, fake_flow, monkeypatch):
    opened: list[str] = []
    monkeypatch.setattr(webbrowser, "open", lambda url, *args, **kwargs: opened.append(url) or True)
    run = await Run(["signin", "chatgpt", "--open"]).start()
    url = await run.output_matching(r"http://127\.0\.0\.1:\d+/oauth/authorize\?\S+")
    assert "Opening ChatGPT's sign-in in your browser… If it does not open, use this link:" in run.out.getvalue()
    await follow_browser(url)
    assert await run.exit_code() == 0 and opened == [url]


async def test_signin_failure_exits_1(oauth_server, fake_flow, no_browser):
    oauth_server.device_mode = "503"
    run = await Run(["signin", "chatgpt", "--code"]).start()
    assert await run.exit_code() == 1
    assert run.err.getvalue().strip() == "ChatGPT's sign-in server answered 503. Try again."
    assert store.default_store().read("codex") is None


def test_signout_and_status(capsys):
    memory = store.default_store()
    cred = make_credential(expires_at=time.time() + 3600, account="acct_status")
    memory.write(cred)
    assert cli.main(["status"]) == 0
    out = capsys.readouterr().out
    # DREAM-834: Dream's own Google sign-in and requests were removed; Gemini runs through Google's own program.
    assert out == ("Claude: not signed in\nChatGPT: signed in\nGrok: not signed in\n"
                   "Gemini: signs in inside Antigravity\nGitHub Copilot: not signed in\n")
    assert cred.access not in out and cred.refresh not in out and "acct_status" not in out and "@" not in out

    assert cli.main(["signout", "chatgpt"]) == 0
    assert capsys.readouterr().out == "Signed out of ChatGPT on this computer.\n"
    assert memory.read("codex") is None
    assert cli.main(["status"]) == 0
    assert "ChatGPT: not signed in" in capsys.readouterr().out
    assert cli.main(["signout", "chatgpt"]) == 0                        # already signed out: still fine


def test_signout_busy_lock_reports_failure_without_deleting(capsys, monkeypatch):
    import fcntl
    from dream.core.signin import credentials

    memory = store.default_store()
    cred = make_credential(expires_at=time.time() + 3600)
    memory.write(cred)
    monkeypatch.setattr(credentials, "LOCK_WAIT", 0.01)
    fd = os.open(credentials.lock_dir() / "codex.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        assert cli.main(["signout", "codex"]) == 1
    finally:
        os.close(fd)
    captured = capsys.readouterr()
    assert captured.err.strip() == credentials.LOCK_BUSY and captured.out == ""
    assert memory.read("codex") == cred
    assert cli.main(["signout", "codex"]) == 0
    assert memory.read("codex") is None


def test_bad_provider_exits_2_without_echo(capsys, no_browser, monkeypatch):
    assert cli.main(["signin", "zzz-secret-name"]) == 2
    captured = capsys.readouterr()
    # DREAM-834: Gemini is no longer a sign-in Dream offers, so it is not among the choices.
    assert captured.err == "Unknown provider. Choose one of: claude, chatgpt, grok, copilot.\n" and captured.out == ""
    assert "zzz-secret-name" not in captured.err
    assert cli.main(["signout", "zzz-secret-name"]) == 2
    assert "zzz-secret-name" not in capsys.readouterr().err
    monkeypatch.delitem(signin.FLOWS, "anthropic")                       # exercise an unavailable registration
    assert cli.main(["signin", "claude"]) == 2
    assert capsys.readouterr().err == "Claude sign-in is not available yet.\n"


def test_keyring_unavailable_is_one_plain_line(capsys, monkeypatch):
    monkeypatch.setattr(store, "default_store", store.KeyringStore)   # the real store with `keyring` unimportable
    assert cli.main(["status"]) == 1
    assert capsys.readouterr().err == ("No system keyring is available. Install and unlock GNOME Keyring or KWallet, "
                                       "then sign in again.\n")


def test_help_and_module_entry(capsys):
    assert cli.main(["--help"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("usage: python -m dream.core.signin") and "signin" in out and "status" in out
    assert "copilot" in out
    assert cli.main([]) == 2
    probe = subprocess.run([sys.executable, "-m", "dream.core.signin", "--help"], cwd=ROOT, capture_output=True,
                           text=True, timeout=120)
    assert probe.returncode == 0 and probe.stdout.startswith("usage: python -m dream.core.signin")
    assert "copilot" in probe.stdout


@pytest.mark.parametrize("alias", ["copilot", "github-copilot", "GitHub Copilot"])
def test_cli_accepts_copilot_aliases(alias, monkeypatch):
    calls = []
    monkeypatch.setattr(cli, "_signin", lambda provider, **options: calls.append((provider, options)) or 0)
    assert cli.main(["signin", alias]) == 0
    assert calls == [("copilot", {"code": False, "open_browser": False, "paste": False})]


# DREAM-834: Dream's own Google sign-in and requests were removed; Gemini runs through Google's own program.
# The terminal's paste handling below was written against Gemini, whose sign-in pasted by default. The same handling
# is exercised with Claude and --paste, the sign-in that still pastes.
class PasteFlow(ScriptedFlow):
    def __init__(self, provider="anthropic"):
        super().__init__()
        self.provider = provider
        self.label = signin.LABELS[provider]
        self.methods = []

    async def begin(self, *, method=None):
        self.methods.append(method)
        return await super().begin(method=method)

    async def submit(self, login_id, text):
        if text != "valid-private-code":
            raise ValueError("The pasted address belongs to another sign-in. Try again.")
        await super().submit(login_id, text)
        self.finish(login_id, make_credential(self.provider, expires_at=time.time() + 3600))


@pytest.mark.parametrize("provider,flags,method", [
    ("anthropic", ["--paste"], "paste"), ("codex", ["--paste"], None)])
def test_terminal_paste_retry_and_success(provider, flags, method, monkeypatch, capsys, no_browser):
    flow = PasteFlow(provider)
    monkeypatch.setitem(signin.FLOWS, provider, lambda: flow)
    monkeypatch.setattr(sys, "stdin", io.StringIO("invalid-private-code\nvalid-private-code\n"))
    assert cli.main(["signin", provider, *flags]) == 0
    captured = capsys.readouterr()
    assert "another sign-in" in captured.err and f"Connected to {flow.label}." in captured.out
    credential = store.default_store().read(provider)
    assert credential is not None and flow.methods == [method]
    assert not flow.waits and len(flow.cancelled) == 1
    for secret in ("invalid-private-code", "valid-private-code", credential.access, credential.refresh):
        assert secret not in captured.out + captured.err


def test_terminal_paste_eof_cancels(monkeypatch, capsys, no_browser):
    flow = PasteFlow()
    monkeypatch.setitem(signin.FLOWS, "anthropic", lambda: flow)
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    assert cli.main(["signin", "claude", "--paste"]) == 1
    assert oauth.CANCELLED in capsys.readouterr().err
    assert store.default_store().read("anthropic") is None
    assert not flow.waits and len(flow.cancelled) == 1


def test_grok_device_code_is_visible_without_paste(monkeypatch, capsys, no_browser):
    from dataclasses import replace

    class DeviceFlow(PasteFlow):
        async def begin(self, *, method=None):
            begin = await super().begin(method=method)
            return replace(begin, message="Sign in with SuperGrok or X Premium.")

        async def wait(self, login_id):
            return make_credential("grok", expires_at=time.time() + 3600)

    flow = DeviceFlow("grok")
    monkeypatch.setitem(signin.FLOWS, "grok", lambda: flow)
    assert cli.main(["signin", "grok", "--code"]) == 0
    captured = capsys.readouterr()
    assert "Enter this code at https://example.invalid/device: ABCD-EFGH" in captured.out
    assert flow.methods == ["device"] and not flow.waits
    assert cli.main(["signin", "grok", "--paste"]) == 2
    assert "Grok uses device authorization" in capsys.readouterr().err


@pytest.mark.parametrize("complete", [False, True])
async def test_terminal_pending_input_is_cancellable_without_threads(complete, monkeypatch, capsys):
    from dream.core.signin.manager import SignIn
    flow = PasteFlow()
    manager = SignIn(store.MemoryStore(), {"anthropic": flow})
    read_fd, write_fd = os.pipe()
    stream = os.fdopen(read_fd, "r")
    monkeypatch.setattr(sys, "stdin", stream)
    monkeypatch.setattr(cli, "POLL", 0.01)
    entered = asyncio.Event()
    original = cli._read_paste

    async def reading():
        entered.set()
        return await original()

    monkeypatch.setattr(cli, "_read_paste", reading)
    task = asyncio.create_task(cli._run(manager, "anthropic", "Claude", code=False, open_browser=False, paste=True))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        if complete:
            flow.finish(next(iter(flow.waits)), make_credential("anthropic", expires_at=time.time() + 3600))
            assert await asyncio.wait_for(task, 1) == 0
        else:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
        assert not flow.waits and len(flow.cancelled) == 1
        assert not asyncio.get_running_loop().remove_reader(read_fd)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        stream.close()
        os.close(write_fd)


@pytest.mark.parametrize("cancel", [False, True])
async def test_terminal_paste_hides_input_and_restores_echo(cancel, monkeypatch, capsys):
    import pty
    import termios
    master, slave = pty.openpty()
    stream = os.fdopen(slave, "r")
    original = termios.tcgetattr(slave)
    monkeypatch.setattr(sys, "stdin", stream)
    task = asyncio.create_task(cli._read_paste())
    try:
        await asyncio.sleep(0)
        assert not termios.tcgetattr(slave)[3] & termios.ECHO
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            os.write(master, b"private-terminal-code\n")
            assert await asyncio.wait_for(task, 1) == "private-terminal-code"
        assert termios.tcgetattr(slave) == original
        assert "private-terminal-code" not in capsys.readouterr().out
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        stream.close()
        os.close(master)
