"""The sign-in core (P1): the store, the OAuth helpers, the listener, device polling, the shared credentials with the
cross-process lock and the stale-failure fence, scrub, the manager, and the suite's isolation fixture. Fakes only:
no real sign-in, browser, keyring, network beyond loopback or token."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import socket
import subprocess
import sys
import time
import types
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from dream.core import signin
from dream.core.signin import credentials, oauth, store
from dream.core.signin.manager import SignIn
from dream.core.signin.claude import ClaudeFlow
from dream.core.signin.openai import ChatGPTFlow
from dream.core.signin.xai import XaiFlow
from signin_fakes import (FakeOAuthServer, FileStore, LoopbackOnlyTransport, ScriptedFlow, follow_browser, free_port,
                          ipv6_loopback, make_credential, port_is_free)

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
async def oauth_server():
    server = await FakeOAuthServer().start()
    try:
        yield server
    finally:
        await server.stop()


async def settled(manager: SignIn, login_id: str, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        status = manager.status(login_id)
        if status["state"] != "pending" or time.monotonic() > deadline:
            return status
        await asyncio.sleep(0.01)


class FakeRing(types.ModuleType):
    """A `keyring` module recording its calls; get_keyring() answers a backend of the given module."""

    def __init__(self, backend_module: str) -> None:
        super().__init__("keyring")
        self.items: dict[tuple[str, str], str] = {}
        self.calls: list[tuple[str, str, str]] = []
        self._backend = type("Keyring", (), {"__module__": backend_module})()
        self.errors = types.SimpleNamespace(PasswordDeleteError=type("PasswordDeleteError", (Exception,), {}))

    def get_keyring(self):
        return self._backend

    def get_password(self, service, username):
        self.calls.append(("get_password", service, username))
        return self.items.get((service, username))

    def set_password(self, service, username, value):
        self.calls.append(("set_password", service, username))
        self.items[(service, username)] = value

    def delete_password(self, service, username):
        self.calls.append(("delete_password", service, username))
        if (service, username) not in self.items:
            raise self.errors.PasswordDeleteError("no such entry")
        del self.items[(service, username)]


# 1 ------------------------------------------------------------------------------------------------------------------
def test_store_round_trip_and_state(monkeypatch, caplog):
    memory = store.MemoryStore()
    assert store.state("codex", memory) == {"signed": False, "account": None, "expires_at": None}
    cred = make_credential(expires_at=123.0, account="acct_1")
    memory.write(cred)
    assert memory.read("codex") == cred
    assert store.state("codex", memory) == {"signed": True, "account": "acct_1", "expires_at": 123.0}
    text = repr(cred)
    assert cred.access not in text and cred.refresh not in text and "acct_1" not in text
    assert "codex" in text and "123.0" in text
    memory.delete("codex")
    assert memory.read("codex") is None
    assert store.state("codex", memory)["signed"] is False

    # Generic keyring API coverage; SecretService's noninteractive path has
    # dedicated tests using its actual collection/item protocol.
    ring = FakeRing("keyring.backends.Windows")
    monkeypatch.setitem(sys.modules, "keyring", ring)
    keyring_store = store.KeyringStore()
    assert keyring_store.read("anthropic") is None
    assert ring.calls == [("get_password", "dream", "signin:anthropic")]
    entry = replace(cred, provider="anthropic")
    keyring_store.write(entry)
    assert ring.calls[-1] == ("set_password", "dream", "signin:anthropic")
    saved = json.loads(ring.items[("dream", "signin:anthropic")])
    assert saved["type"] == "oauth" and saved["access"] == cred.access and saved["account"] == "acct_1"
    assert keyring_store.read("anthropic") == entry
    assert store.state("anthropic", keyring_store)["signed"] is True
    keyring_store.delete("anthropic")
    assert ring.calls[-1] == ("delete_password", "dream", "signin:anthropic")
    assert ("dream", "signin:anthropic") not in ring.items
    keyring_store.delete("anthropic")                      # absent: no error

    ring.items[("dream", "signin:anthropic")] = "{not json"
    with caplog.at_level(logging.WARNING):
        assert keyring_store.read("anthropic") is None     # absent; a passive read never deletes
    assert ring.items[("dream", "signin:anthropic")] == "{not json"
    assert "ignored a damaged sign-in entry" in caplog.text and "{not json" not in caplog.text
    ring.items[("dream", "signin:anthropic")] = json.dumps({"type": "oauth", "access": "", "refresh": "r", "expires_at": 1})
    assert keyring_store.read("anthropic") is None and ("dream", "signin:anthropic") in ring.items

    for backend in ("keyring.backends.fail", "keyring.backends.chainer", "keyring.backends.null", "keyrings.alt.file"):
        monkeypatch.setitem(sys.modules, "keyring", FakeRing(backend))
        with pytest.raises(store.StoreUnavailable, match="No system keyring is available"):
            store.KeyringStore().read("anthropic")
        with pytest.raises(store.StoreUnavailable):
            store.KeyringStore().write(entry)
    for backend in ("keyring.backends.kwallet", "keyring.backends.macOS", "keyring.backends.Windows"):
        monkeypatch.setitem(sys.modules, "keyring", FakeRing(backend))
        assert store.KeyringStore().read("anthropic") is None
    monkeypatch.setitem(sys.modules, "keyring", None)
    with pytest.raises(store.StoreUnavailable):
        store.KeyringStore().read("anthropic")


# 2 ------------------------------------------------------------------------------------------------------------------
def test_pkce_and_state_and_paste_parsing():
    verifier, challenge = oauth.pkce()
    assert 43 <= len(verifier) <= 128 and not set(verifier) & set("=+/")
    expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    assert challenge == expected and oauth.pkce()[0] != verifier
    one, two = oauth.random_state(), oauth.random_state()
    assert one != two and len(one) == 32 and set(one) <= set("0123456789abcdef")

    assert oauth.parse_pasted("http://localhost:1455/auth/callback?code=C1&state=S1") == ("C1", "S1")
    assert oauth.parse_pasted("http://localhost:1455/auth/callback?code=C1") == ("C1", None)
    assert oauth.parse_pasted("C2#S2") == ("C2", "S2")
    assert oauth.parse_pasted("code=C3&state=S3") == ("C3", "S3")
    assert oauth.parse_pasted("  C4  ") == ("C4", None)
    assert oauth.parse_pasted("") == (None, None)
    assert oauth.parse_pasted("http://localhost:1455/auth/callback?state=S5") == (None, "S5")


def test_resolve_provider():
    for name, key in [("claude", "anthropic"), ("Anthropic", "anthropic"), ("chatgpt", "codex"), ("CODEX", "codex"),
                      ("grok", "grok"), ("xai", "grok"), ("gemini", "gemini"), ("google", "gemini"),
                      ("agy", "gemini"), ("antigravity", "gemini"), (" ChatGPT ", "codex"),
                      ("Copilot", "copilot"), ("GitHub Copilot", "copilot"), ("github-copilot", "copilot")]:
        assert signin.resolve_provider(name) == key
    for bad in ("zzz-secret-provider", "", "x" * 40, None, 7, "claude code"):
        with pytest.raises(ValueError) as info:
            signin.resolve_provider(bad)
        assert str(info.value) == "Unknown provider."
    assert signin.LABELS == {"anthropic": "Claude", "codex": "ChatGPT", "grok": "Grok", "gemini": "Gemini", "copilot": "GitHub Copilot"}
    for provider, flow_type in {"anthropic": ClaudeFlow, "codex": ChatGPTFlow, "grok": XaiFlow}.items():
        assert isinstance(signin.flow_for(provider), flow_type)
    with pytest.raises(ValueError, match="^Unknown provider.$"):
        signin.flow_for("zzz-secret-provider")


# 3 ------------------------------------------------------------------------------------------------------------------
async def test_loopback_listener_accepts_one_matching_get():
    port = free_port()
    listener = oauth.LoopbackListener(port=port, path="/auth/callback", state="good-state")
    assert await listener.start() == port
    assert listener.hosts == {f"localhost:{port}", f"127.0.0.1:{port}", f"[::1]:{port}"}
    waiting = asyncio.ensure_future(listener.wait("good-state", timeout=10))
    base = f"http://127.0.0.1:{port}"
    async with httpx.AsyncClient() as client:
        async def get(url, host=f"localhost:{port}"):
            return await client.get(url, headers={"Host": host})

        assert (await get(f"{base}/auth/callback?code=c&state=wrong")).status_code == 400
        assert (await get(f"{base}/elsewhere?code=c&state=good-state")).status_code == 404
        assert (await get(f"{base}/auth/callback?code=c&state=good-state", host="evil.example:80")).status_code == 400
        assert (await get(f"{base}/auth/callback?code=c&state=good-state", host=f"localhost:{port + 1}")).status_code == 400
        assert (await get(f"{base}/auth/callback?code=c&code=d&state=good-state")).status_code == 400
        assert (await get(f"{base}/auth/callback?code=c&state=good-state&state=good-state")).status_code == 400
        assert (await get(f"{base}/auth/callback?state=good-state")).status_code == 400
        post = await client.post(f"{base}/auth/callback?code=c&state=good-state", headers={"Host": f"localhost:{port}"})
        assert post.status_code == 400
        await asyncio.sleep(0.01)
        assert not waiting.done()                                       # still waiting after every rejection
        accepted = await get(f"{base}/auth/callback?code=the-code&state=good-state", host=f"127.0.0.1:{port}")
        assert accepted.status_code == 200 and "You can close this tab and return to Dream." in accepted.text
        assert await waiting == "the-code"
        assert (await get(f"{base}/auth/callback?code=the-code&state=good-state")).status_code == 400   # consumed
    await listener.close()
    assert port_is_free(port)                                           # the port is free again

    # error= with the right state fails the attempt; without it, it is just another rejected GET
    denied = oauth.LoopbackListener(port=port, path="/auth/callback", state="good-state")
    await denied.start()
    waiting = asyncio.ensure_future(denied.wait("good-state", timeout=10))
    async with httpx.AsyncClient() as client:
        rejected = await client.get(f"{base}/auth/callback?error=access_denied", headers={"Host": f"localhost:{port}"})
        assert rejected.status_code == 400 and not waiting.done()
        refused = await client.get(f"{base}/auth/callback?error=access_denied&state=good-state",
                                   headers={"Host": f"localhost:{port}"})
        assert refused.status_code == 400
    with pytest.raises(oauth.OAuthDenied, match=r"The sign-in was refused \(access_denied\). Try again."):
        await waiting
    await denied.close()

    # the port taken by another socket
    with socket.socket() as held:
        held.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        held.bind(("127.0.0.1", port))
        held.listen()
        with pytest.raises(oauth.PortBusy, match=f"Port {port} is in use \\(another sign-in is open\\)"):
            await oauth.LoopbackListener(port=port, path="/auth/callback").start()

    # port 0 picks one; the same GET over [::1] is accepted when the host has it
    chosen = oauth.LoopbackListener(port=0, path="/auth/callback", state="good-state")
    picked = await chosen.start()
    assert picked > 1024
    waiting = asyncio.ensure_future(chosen.wait("good-state", timeout=10))
    if ipv6_loopback():
        async with httpx.AsyncClient() as client:
            six = await client.get(f"http://[::1]:{picked}/auth/callback?code=v6-code&state=good-state",
                                   headers={"Host": f"[::1]:{picked}"})
            assert six.status_code == 200
        assert await waiting == "v6-code"
    else:
        waiting.cancel()
    await chosen.close()

    # a timeout
    slow = oauth.LoopbackListener(port=0, path="/auth/callback", state="s")
    await slow.start()
    with pytest.raises(oauth.SignInFailed, match="Sign-in timed out. Try again."):
        await slow.wait("s", timeout=0.05)
    await slow.close()


# 4 ------------------------------------------------------------------------------------------------------------------
async def test_poll_device_follows_rfc_8628():
    sleeps: list[float] = []
    now = [0.0]

    async def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    clock = lambda: now[0]
    answers = iter([("pending", None), ("slow_down", None), ("pending", None), ("slow_down", 7), ("done", "value")])

    async def poll():
        return next(answers)

    cancel = asyncio.Event()
    assert await oauth.poll_device(poll, interval=5, expires_in=900, cancel=cancel, sleep=sleep, clock=clock) == "value"
    assert sleeps == [5, 10, 10, 7]

    sleeps.clear()
    now[0] = 0.0

    async def pending():
        return "pending", None

    with pytest.raises(oauth.SignInFailed, match="Sign-in timed out. Try again."):
        await oauth.poll_device(pending, interval=5, expires_in=12, cancel=cancel, sleep=sleep, clock=clock)
    assert sleeps == [5, 5, 2]

    sleeps.clear()
    now[0] = 0.0
    with pytest.raises(oauth.SignInFailed, match="Sign-in timed out. Try again."):
        await oauth.poll_device(pending, interval=None, expires_in=6, cancel=cancel, sleep=sleep, clock=clock)
    assert sleeps == [5, 1]                                             # no interval: 5 s (RFC 8628 §3.2)

    sleeps.clear()
    now[0] = 0.0
    with pytest.raises(oauth.SignInFailed, match="Sign-in timed out. Try again."):
        await oauth.poll_device(pending, interval=0.2, expires_in=2, cancel=cancel, sleep=sleep, clock=clock)
    assert sleeps == [1, 1]                                             # never below the floor

    async def failed():
        return "failed", "The provider said no."

    with pytest.raises(oauth.SignInFailed, match="The provider said no."):
        await oauth.poll_device(failed, interval=5, expires_in=900, cancel=cancel, sleep=sleep, clock=clock)

    stop = asyncio.Event()
    polls = []

    async def forever():
        polls.append(1)
        return "pending", None

    task = asyncio.ensure_future(oauth.poll_device(forever, interval=5, expires_in=900, cancel=stop))
    await asyncio.sleep(0.05)
    stop.set()
    with pytest.raises(oauth.SignInFailed, match="Sign-in cancelled."):
        await asyncio.wait_for(task, 2)
    assert polls == [1]


async def test_http_rules(oauth_server, monkeypatch):
    """30 s timeout, no proxy from the environment, a 64 KiB read cap, a plain status on a non-2xx, JSON objects only."""
    server = oauth_server
    for name in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://proxy.invalid:9")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    async with oauth.Http() as http:
        assert http._client.timeout == httpx.Timeout(30.0) and http._client.trust_env is False
        data = await http.post_json(f"{server.base}/api/accounts/deviceauth/usercode", {"client_id": "c"})
        assert {"device_auth_id", "user_code"} <= set(data)           # reached directly, not through the "proxy"
        with pytest.raises(oauth.SignInFailed, match="The sign-in server's answer was too large."):
            await http.get(f"{server.base}/big")
        with pytest.raises(oauth.SignInFailed, match="The sign-in server's answer could not be read."):
            await http.get(f"{server.base}/text")
        with pytest.raises(oauth.OAuthHttpError) as info:
            await http.post_json(f"{server.base}/api/accounts/deviceauth/token", {"device_auth_id": "x", "user_code": "y"})
        assert info.value.status == 400 and str(info.value) == "The sign-in server answered 400."
        assert "invalid_request" in info.value.body and "invalid_request" not in str(info.value)
    with pytest.raises(RuntimeError, match="inside `async with`"):
        await oauth.Http().get(f"{server.base}/text")
    assert oauth.terminal_marker(oauth.OAuthHttpError(400, '{"error":"invalid_grant"}')) == "invalid_grant"
    assert oauth.terminal_marker(oauth.OAuthHttpError(401, '{"error":"refresh_token_expired"}')) == "refresh_token_expired"
    assert oauth.terminal_marker(oauth.OAuthHttpError(500, '{"error":"invalid_grant"}')) is None
    assert oauth.terminal_marker(oauth.OAuthHttpError(400, '{"error":"invalid_request"}')) is None


# 8 ------------------------------------------------------------------------------------------------------------------
async def test_refresh_rules(oauth_server):
    server = oauth_server
    memory = store.MemoryStore()
    now = [1_000_000.0]
    clock = lambda: now[0]
    flow = ChatGPTFlow(server.endpoints(free_port()), clock=clock)
    cred = server.issue(expires_at=now[0] + 600)
    memory.write(cred)
    refreshed: list[str] = []
    creds = credentials.Credentials("codex", memory, flow, clock=clock, on_refresh=refreshed.append)

    assert await creds.current() == cred and server.refreshes == 0   # more than 5 minutes left: untouched
    assert await creds.bearer() == cred.access

    now[0] += 360                                                     # 4 minutes left
    first, second = await asyncio.gather(creds.bearer(), creds.bearer())
    assert server.refreshes == 1 and first == second and first != cred.access
    fresh = memory.read("codex")
    assert fresh.access == first and fresh.refresh != cred.refresh and fresh.refresh in server.valid_refresh
    assert fresh.account == cred.account and fresh.expires_at == pytest.approx(now[0] + server.expires_in)
    assert refreshed == ["codex"]
    request = [r for r in server.requests if r["path"] == "/oauth/token"][-1]
    assert request["keys"] == ["client_id", "grant_type", "refresh_token"]
    assert request["headers"]["user-agent"].startswith("dream/")

    expiring = server.issue(expires_at=now[0] + 100)
    memory.write(expiring)
    server.refresh_mode = "invalid_grant"
    with pytest.raises(credentials.SignedOut) as info:
        await creds.bearer()
    assert str(info.value) == "Sign in to ChatGPT again (Settings > Models): the saved sign-in was refused."
    assert memory.read("codex") is None
    with pytest.raises(credentials.SignedOut, match=r"^Sign in to ChatGPT first \(Settings > Models\).$"):
        await creds.bearer()

    expiring = server.issue(expires_at=now[0] + 100)
    memory.write(expiring)
    server.refresh_mode = "503"
    with pytest.raises(credentials.Transient):
        await creds.bearer()
    assert memory.read("codex") == expiring                           # kept
    server.refresh_mode = "500-invalid_grant"                         # a 5xx quoting the marker stays transient
    with pytest.raises(credentials.Transient):
        await creds.bearer()
    assert memory.read("codex") == expiring

    server.refresh_mode = "other-account"
    with pytest.raises(credentials.SignedOut) as info:
        await creds.bearer()
    assert str(info.value) == "The ChatGPT account changed during sign-in refresh. Sign in again."
    assert memory.read("codex") is None

    server.refresh_mode = "ok"                                        # the loser of a race elsewhere: reused token
    stale = server.issue(expires_at=now[0] + 100)
    server.valid_refresh.discard(stale.refresh)
    server.used_refresh.add(stale.refresh)
    memory.write(stale)
    with pytest.raises(credentials.SignedOut, match="Sign in to ChatGPT again"):
        await creds.bearer()
    assert memory.read("codex") is None


# 9 ------------------------------------------------------------------------------------------------------------------
async def test_two_objects_two_lock_files_refresh_once(oauth_server, tmp_path):
    server = oauth_server
    memory = store.MemoryStore()
    now = [1_000_000.0]
    clock = lambda: now[0]
    flow = ChatGPTFlow(server.endpoints(free_port()), clock=clock)
    cred = server.issue(expires_at=now[0] + 240)
    memory.write(cred)
    one = credentials.Credentials("codex", memory, flow, clock=clock, lock_dir=tmp_path / "locks")
    two = credentials.Credentials("codex", memory, flow, clock=clock, lock_dir=tmp_path / "locks")
    first, second = await asyncio.gather(one.bearer(), two.bearer())
    assert server.refreshes == 1 and first == second and first != cred.access
    stored = memory.read("codex")
    assert stored.access == first and stored.refresh != cred.refresh and stored.refresh in server.valid_refresh
    assert (tmp_path / "locks" / "codex.lock").exists()
    assert oct((tmp_path / "locks").stat().st_mode & 0o777) == "0o700"
    assert oct((tmp_path / "locks" / "codex.lock").stat().st_mode & 0o777) == "0o600"


# 10 -----------------------------------------------------------------------------------------------------------------
async def test_two_processes_refresh_once(oauth_server, tmp_path):
    server = oauth_server
    store_path = tmp_path / "store.json"
    file_store = FileStore(store_path)
    cred = server.issue(expires_at=time.time() + 240)
    file_store.write(cred)
    assert file_store.read("codex") == cred
    command = [sys.executable, "-m", "signin_fakes", "refresh", str(store_path), str(tmp_path / "locks"),
               f"{server.base}/oauth/token", "codex"]
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    children = [subprocess.Popen(command, cwd=ROOT / "tests", env=env, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True) for _ in range(2)]
    loop = asyncio.get_running_loop()
    results = await asyncio.gather(*(loop.run_in_executor(None, child.communicate, None, 120) for child in children))
    outputs = [out.strip() for out, _err in results]
    assert [child.returncode for child in children] == [0, 0], results
    assert sorted(outputs) == ["adopted", "refreshed"], results
    assert server.refreshes == 1
    stored = file_store.read("codex")
    assert stored.refresh != cred.refresh and stored.refresh in server.valid_refresh and stored.access != cred.access
    assert "signed-out" not in outputs


# 11 -----------------------------------------------------------------------------------------------------------------
async def test_stale_failure_fence(tmp_path):
    memory = store.MemoryStore()
    now = [1_000_000.0]
    old = make_credential(expires_at=now[0] + 100)
    newer = make_credential(expires_at=now[0] + 7200)
    memory.write(old)
    flow = ScriptedFlow(refresh=oauth.Retired("refresh_token_reused"), before_refresh=lambda: memory.write(newer))
    creds = credentials.Credentials("codex", memory, flow, clock=lambda: now[0], lock_dir=tmp_path / "locks")
    assert await creds.current() == newer                             # adopted; nothing deleted, no SignedOut
    assert memory.read("codex") == newer and flow.refreshed == [old]

    memory.write(old)
    flow.before_refresh = None
    with pytest.raises(credentials.SignedOut, match="Sign in to ChatGPT again"):
        await creds.current()
    assert memory.read("codex") is None                               # the failed entry itself: deleted

    memory.write(old)
    flow.refresh_script = oauth.Transient("later")
    with pytest.raises(credentials.Transient):
        await creds.current()
    assert memory.read("codex") == old


async def test_refresh_never_undoes_an_external_credential_change(tmp_path):
    """Raw-store mutations from legacy/external writers retain the stale-result fence.
    Current manager mutations are serialized; their concurrency tests use the actual shared lock."""
    memory = store.MemoryStore()
    now = [1_000_000.0]
    old = make_credential(expires_at=now[0] + 100, account="acct_a")
    fresh = make_credential(expires_at=now[0] + 3600, account="acct_a")
    flow = ScriptedFlow(refresh=fresh)
    refreshed: list[str] = []
    creds = credentials.Credentials("codex", memory, flow, clock=lambda: now[0], on_refresh=refreshed.append,
                                    lock_dir=tmp_path / "locks")

    memory.write(old)
    flow.before_refresh = lambda: memory.delete("codex")              # legacy/external mutation during the request
    with pytest.raises(credentials.SignedOut, match=r"^Sign in to ChatGPT first \(Settings > Models\).$"):
        await creds.current()
    assert memory.read("codex") is None and flow.refreshed == [old]   # not resurrected

    memory.write(old)
    other = make_credential(expires_at=now[0] + 7200, account="acct_b")
    flow.before_refresh = lambda: memory.write(other)                  # a new sign-in (the manager's write) lands
    assert await creds.current() == other                              # adopted, not overwritten by acct_a's tokens
    assert memory.read("codex") == other and flow.refreshed == [old, old]
    assert refreshed == [] and {fresh.access, fresh.refresh} <= credentials.secrets()


# 12 -----------------------------------------------------------------------------------------------------------------
async def test_credentials_for_is_one_per_provider_and_scrub():
    flow = ScriptedFlow()
    first = credentials.credentials_for("codex", flow=flow)
    assert credentials.credentials_for("codex") is first
    assert credentials.credentials_for("codex", flow=ScriptedFlow()) is first   # the first call's arguments stick
    assert first.store is store.default_store()                                 # the suite's memory store
    credentials.reset()
    default = credentials.credentials_for("codex")
    assert default is not first and isinstance(default.flow, ChatGPTFlow)
    credentials.reset()
    for provider, flow_type in {"anthropic": ClaudeFlow, "codex": ChatGPTFlow, "grok": XaiFlow}.items():
        default = credentials.credentials_for(provider)
        assert isinstance(default.flow, flow_type)
        assert credentials.credentials_for(provider) is default
    credentials.reset()

    memory = store.default_store()
    cred = make_credential(expires_at=time.time() + 3600)
    memory.write(cred)
    creds = credentials.credentials_for("codex", flow=flow)
    assert await creds.current() == cred
    assert {cred.access, cred.refresh} <= credentials.secrets()
    assert credentials.scrub(f"x {cred.access} y") == "x [sign-in token removed] y"
    assert credentials.scrub(f"{cred.access}{cred.refresh}") == "[sign-in token removed][sign-in token removed]"
    assert credentials.scrub("nothing here") == "nothing here"

    memory.write(replace(cred, access="abcde"))
    assert (await creds.current()).access == "abcde"
    assert "abcde" not in credentials.secrets() and credentials.scrub("abcde") == "abcde"
    credentials.reset()
    assert credentials.secrets() == frozenset()


def test_registered_credentials_construct_without_reading_store(monkeypatch):
    memory = store.MemoryStore()
    monkeypatch.setattr(memory, "read", lambda provider: pytest.fail("construction must not read saved credentials"))
    for provider in signin.FLOWS:
        first = credentials.credentials_for(provider, store=memory)
        assert first.store is memory
        assert credentials.credentials_for(provider) is first


# 13 -----------------------------------------------------------------------------------------------------------------
async def test_manager_rules():
    memory = store.MemoryStore()
    flow = ScriptedFlow()
    now = [0.0]
    manager = SignIn(memory, {"codex": flow}, clock=lambda: now[0])

    with pytest.raises(ValueError) as info:
        await manager.start("zzz-secret-provider")
    assert str(info.value) == "Unknown provider."
    with pytest.raises(ValueError, match="^Claude sign-in is not available yet.$"):
        await manager.start("anthropic")

    first = await manager.start("codex")
    assert first["state"] == "pending" and first["mode"] == "auth-url" and first["provider"] == "codex"
    assert first["url"].startswith("https://") and first["user_code"] is None and first["expires_in"] == 900
    assert manager.status(first["login_id"]) == {"state": "pending", "message": "", "provider": "codex"}
    assert manager.state("codex") == {"signed": False, "account": None, "expires_at": None,
                                      "login": {"state": "pending", "message": "", "provider": "codex"}}
    second = await manager.start("codex")                                     # one active login per provider
    assert manager.status(first["login_id"]) == {"state": "error", "message": "Sign-in replaced.", "provider": "codex"}
    assert flow.cancelled == [first["login_id"]]
    assert manager.state("codex")["login"]["state"] == "pending"

    device = await manager.start("codex", method="device")
    assert device["mode"] == "device-code" and device["user_code"] == "ABCD-EFGH"
    assert manager.status(second["login_id"])["message"] == "Sign-in replaced."
    with pytest.raises(ValueError, match="^This sign-in is not waiting for a pasted code.$"):
        await manager.submit(device["login_id"], "code")
    with pytest.raises(ValueError, match="^Sign-in session not found. Start sign-in again.$"):
        await manager.submit("nope", "code")
    assert manager.status("nope") == {"state": "error", "message": "Sign-in session not found. Start sign-in again.",
                                      "provider": None}
    await manager.cancel(device["login_id"])
    assert manager.status(device["login_id"]) == {"state": "error", "message": "Sign-in cancelled.", "provider": "codex"}
    assert device["login_id"] in flow.cancelled and manager.state("codex")["login"] is None
    await manager.cancel("nope")
    with pytest.raises(ValueError, match="Sign-in session not found"):
        await manager.submit(device["login_id"], "code")               # a finished login takes no paste

    third = await manager.start("codex")
    await manager.submit(third["login_id"], "code#state")
    assert flow.submitted == [(third["login_id"], "code#state")]
    cred = make_credential(expires_at=5000.0)
    seen_at_write = []
    original_write = memory.write

    def write(credential):
        seen_at_write.append(manager.status(third["login_id"])["state"])
        original_write(credential)

    memory.write = write
    flow.finish(third["login_id"], cred)
    assert await settled(manager, third["login_id"]) == {"state": "connected", "message": "Connected to ChatGPT.",
                                                         "provider": "codex"}
    assert seen_at_write == ["pending"] and memory.read("codex") == cred   # written BEFORE the status turned
    assert manager.state("codex") == {"signed": True, "account": "acct_test", "expires_at": 5000.0, "login": None}
    memory.write = original_write

    fourth = await manager.start("codex")
    state_at_delete = []
    original_delete = memory.delete

    def delete(provider):
        state_at_delete.append(manager.status(fourth["login_id"])["state"])
        original_delete(provider)

    memory.delete = delete
    await manager.sign_out("codex")                                                  # cancel first, then delete
    assert state_at_delete == ["error"] and memory.read("codex") is None
    assert manager.status(fourth["login_id"])["message"] == "Sign-in cancelled."
    await asyncio.sleep(0.01)
    assert fourth["login_id"] in flow.cancelled and manager.state("codex")["login"] is None
    memory.delete = original_delete

    fifth = await manager.start("codex")
    flow.fail(fifth["login_id"], oauth.OAuthHttpError(503, "{}"))
    assert await settled(manager, fifth["login_id"]) == {"state": "error", "provider": "codex",
                                                         "message": "ChatGPT's sign-in server answered 503. Try again."}

    sixth = await manager.start("codex")
    now[0] += 901
    assert manager.status(sixth["login_id"]) == {"state": "error", "message": "Sign-in timed out. Try again.",
                                                 "provider": "codex"}
    await asyncio.sleep(0.01)
    assert sixth["login_id"] in flow.cancelled

    seventh = await manager.start("codex")
    await manager.close()
    assert manager.status(seventh["login_id"])["message"] == "Sign-in cancelled."
    assert not [t for t in asyncio.all_tasks() if t.get_name().startswith("signin:") and not t.done()]
    assert manager.state("codex")["login"] is None


async def test_manager_start_failure_is_plain(oauth_server):
    """begin() failing (the device endpoint down) is one plain sentence, not an httpx error."""
    server = oauth_server
    server.device_mode = "503"
    manager = SignIn(store.MemoryStore(), {"codex": ChatGPTFlow(server.endpoints(free_port()))})
    with pytest.raises(oauth.SignInFailed, match="^ChatGPT's sign-in server answered 503. Try again.$"):
        await manager.start("codex", method="device")
    assert manager.state("codex")["login"] is None
    await manager.close()


@pytest.mark.parametrize("action", ["supersede", "signout", "close"])
async def test_manager_fences_suspended_begin_and_closes_old_listener(action):
    class SuspendedBegin(ScriptedFlow):
        provider, label = "grok", "Grok"

        def __init__(self):
            super().__init__()
            self.entered = asyncio.Event()
            self.interrupted = asyncio.Event()
            self.release = asyncio.Event()
            self.listeners = {}
            self.ports = []
            self.calls = 0

        async def begin(self, *, method=None):
            self.calls += 1
            begin = await super().begin(method=method)
            listener = oauth.LoopbackListener(port=free_port(), path="/callback", state="test-state")
            self.ports.append(await listener.start())
            self.listeners[begin.login_id] = listener
            if self.calls == 1:
                self.entered.set()
                try:
                    await self.release.wait()
                except asyncio.CancelledError:
                    # Simulate a response arriving as cancellation is processed.
                    # The manager must close even this late-created session.
                    self.interrupted.set()
                    await self.release.wait()
            return begin

        async def cancel(self, login_id):
            listener = self.listeners.pop(login_id, None)
            if listener is not None:
                await listener.close()
            await super().cancel(login_id)

    memory = store.MemoryStore()
    flow = SuspendedBegin()
    manager = SignIn(memory, {"grok": flow})
    first = asyncio.create_task(manager.start("grok"))
    await asyncio.wait_for(flow.entered.wait(), 2)
    closer = None
    try:
        if action == "supersede":
            second = await manager.start("grok")
            assert manager.state("grok")["login"]["state"] == "pending"
        elif action == "signout":
            await manager.sign_out("grok")
        else:
            closer = asyncio.create_task(manager.close())
        await asyncio.wait_for(flow.interrupted.wait(), 2)
        flow.release.set()
        expected = "Sign-in replaced." if action == "supersede" else "Sign-in cancelled."
        with pytest.raises(oauth.SignInFailed, match=f"^{re.escape(expected)}$"):
            await asyncio.wait_for(first, 2)
        assert port_is_free(flow.ports[0])
        assert memory.read("grok") is None
        assert not manager._pending_starts
        if action == "supersede":
            assert list(manager._active) == ["grok"]
            flow.finish(second["login_id"], make_credential("grok", expires_at=time.time() + 3600))
            assert (await settled(manager, second["login_id"]))["state"] == "connected"
            assert memory.read("grok") is not None
        if closer:
            await asyncio.wait_for(closer, 2)
    finally:
        flow.release.set()
        await manager.close()
        await asyncio.gather(first, return_exceptions=True)
    assert not flow.listeners and not flow.waits
    assert all(port_is_free(port) for port in flow.ports)
    assert not manager._active and not manager._pending_starts and not manager._cleanup


@pytest.mark.parametrize("action", ["signout", "cancel", "supersede", "close", "timeout"])
async def test_manager_never_writes_cancelled_wait_result(action):
    class LateWait(ScriptedFlow):
        async def wait(self, login_id):
            try:
                return await super().wait(login_id)
            except asyncio.CancelledError:
                return make_credential(expires_at=time.time() + 3600)

    memory = store.MemoryStore()
    now = [0.0]
    flow = LateWait()
    manager = SignIn(memory, {"codex": flow}, clock=lambda: now[0])
    first = await manager.start("codex")
    if action == "signout":
        await manager.sign_out("codex")
    elif action == "cancel":
        await manager.cancel(first["login_id"])
    elif action == "supersede":
        await manager.start("codex")
    elif action == "timeout":
        now[0] = 901
        assert manager.status(first["login_id"])["state"] == "error"
    else:
        await manager.close()
    await manager.close()
    assert memory.read("codex") is None
    assert manager.status(first["login_id"])["state"] == "error"
    assert not flow.waits


@pytest.mark.parametrize("connected", [False, True])
async def test_manager_overlapping_stops_do_not_cancel_listener_cleanup(connected):
    class SlowCleanup(ScriptedFlow):
        def __init__(self):
            super().__init__()
            self.cleaning = asyncio.Event()
            self.release = asyncio.Event()
            self.finished = False

        async def cancel(self, login_id):
            self.cleaning.set()
            await self.release.wait()
            await super().cancel(login_id)
            self.finished = True

    flow = SlowCleanup()
    manager = SignIn(store.MemoryStore(), {"codex": flow})
    first = await manager.start("codex")
    if connected:
        flow.finish(first["login_id"], make_credential(expires_at=time.time() + 3600))
    else:
        await manager.sign_out("codex")
    await asyncio.wait_for(flow.cleaning.wait(), 2)
    close = asyncio.create_task(manager.close())
    await asyncio.sleep(0)
    assert not close.done()
    if connected:
        flow.release.set()
        await asyncio.wait_for(close, 2)
        assert flow.finished and flow.cancelled == [first["login_id"]]
        return
    stop = asyncio.create_task(manager._stop(manager._logins[first["login_id"]], oauth.CANCELLED))
    await asyncio.sleep(0)
    stop.cancel()                       # a disconnected request cannot cancel shared cleanup
    with pytest.raises(asyncio.CancelledError):
        await stop
    flow.release.set()
    await asyncio.wait_for(close, 2)
    assert flow.finished and flow.cancelled == [first["login_id"]]
    assert not flow.waits and not manager._cleanup


# 14 -----------------------------------------------------------------------------------------------------------------
async def test_nothing_reads_credential_files_or_logs_tokens(oauth_server, monkeypatch, caplog):
    server = oauth_server
    monkeypatch.setattr(Path, "read_text", lambda *args, **kwargs: pytest.fail("must not read a credential file"))
    assert sys.modules["keyring"] is None
    caplog.set_level(logging.DEBUG)
    now = [time.time()]
    flow = ChatGPTFlow(server.endpoints(free_port()), clock=lambda: now[0])
    memory = store.MemoryStore()
    manager = SignIn(memory, {"codex": flow})

    begin = await manager.start("codex")
    landing = await follow_browser(begin["url"])
    assert landing.status_code == 200
    assert (await settled(manager, begin["login_id"]))["state"] == "connected"
    cred = memory.read("codex")
    creds = credentials.Credentials("codex", memory, flow, clock=lambda: now[0])
    now[0] += server.expires_in - 100
    refreshed = await creds.current()
    assert refreshed != cred and server.refreshes == 1
    server.refresh_mode = "invalid_grant"
    now[0] += server.expires_in - 100
    with pytest.raises(credentials.SignedOut):
        await creds.current()
    await manager.close()

    text = caplog.text
    assert "signin_refresh provider=codex" in text and "signin_retired provider=codex" in text
    for secret in server.secrets + [cred.access, cred.refresh, refreshed.access, refreshed.refresh, cred.account]:
        assert secret not in text
    assert "Bearer" not in text and "@" not in text
    assert sys.modules["keyring"] is None


# 16 -----------------------------------------------------------------------------------------------------------------
async def test_conftest_fixture_isolates(tmp_path):
    current = store.default_store()
    assert isinstance(current, store.MemoryStore) and current.read("codex") is None
    assert store.default_store() is current
    with pytest.raises(ImportError):
        import keyring  # noqa: F401
    assert isinstance(oauth.TRANSPORT, LoopbackOnlyTransport)
    async with oauth.Http() as http:
        with pytest.raises(RuntimeError, match="^tests never reach example.invalid$"):
            await http.get("https://example.invalid/")
        with pytest.raises(ValueError, match="Sign-in endpoints must use HTTPS."):
            await http.get("http://example.invalid/")
    lock_dir = credentials.lock_dir()
    assert lock_dir.is_relative_to(tmp_path) and oct(lock_dir.stat().st_mode & 0o777) == "0o700"
    assert credentials.credentials_for("codex", flow=ScriptedFlow()).store is current
