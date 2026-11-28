"""The Bots runner process and `dream bots` (DREAM-300, B1): the discovery file, the single-instance lock, the parent
guard, serve()'s lifecycle on a real loopback port, and the url / open / host commands. No model, no bot process; the
opener is a fake xdg-open on PATH, never the real one."""
import asyncio
import importlib.util
import json
import os
import signal
import stat
import subprocess
import sys
import textwrap
import time
import types

import httpx
import pytest

from dream.bots import cli, runner
from dream.bots.runner import DISCOVERY_VERSION, guard_parent, read_discovery, serve, take_lock, write_discovery
from dream.core import sandbox_net

URL = "http://127.0.0.1:4321/#token=abc"
# serve() in a process of its own, with a host that takes a second to stop (the bots' processes do), for the signal tests.
SLOW_HOST = textwrap.dedent("""
    import asyncio
    from dream.bots import runner

    class Host:
        async def stop(self):
            print("host.stop start", flush=True)
            await asyncio.sleep(1.0)
            print("host.stop end", flush=True)

    async def host_factory(server):
        print("host ready", flush=True)
        return Host()

    code = asyncio.run(runner.serve(parent=None, host_factory=host_factory, announce=lambda line: print(line, flush=True)))
    print(f"serve returned {code}", flush=True)
""")


@pytest.fixture(autouse=True)
def bots_root(tmp_path, monkeypatch):
    """Every bots path under tmp_path, with or without conftest's _isolate_bots (A1): nothing here may touch
    ~/.local/share/dream/bots."""
    root = tmp_path / "bots"
    monkeypatch.setenv("DREAM_BOTS_ROOT", str(root))
    return root


def finished_pid() -> int:
    """The pid of a process that has exited (a dead pid for the liveness checks)."""
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    assert process.wait(timeout=30) == 0
    return process.pid


def test_discovery_write_and_read(tmp_path):
    folder = tmp_path / "discovery"
    folder.mkdir()
    path = folder / ".runner.json"
    write_discovery(path, URL)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert [p.name for p in folder.iterdir()] == [".runner.json"]  # no temporary file left behind
    assert json.loads(path.read_text()) == {"url": URL, "pid": os.getpid(), "version": DISCOVERY_VERSION}
    assert read_discovery(path) == ("http://127.0.0.1:4321", "abc")

    write_discovery(path, "http://127.0.0.1:5000/#token=def")  # replaced in place
    assert read_discovery(path) == ("http://127.0.0.1:5000", "def")
    assert [p.name for p in folder.iterdir()] == [".runner.json"]

    path.write_text(json.dumps({"url": URL, "pid": finished_pid(), "version": DISCOVERY_VERSION}))
    assert read_discovery(path) is None  # a dead runner
    write_discovery(path, URL)
    path.chmod(0o644)
    assert read_discovery(path) is None  # readable by others: not ours to trust
    path.chmod(0o600)
    assert read_discovery(path) == ("http://127.0.0.1:4321", "abc")
    path.write_text(json.dumps({"url": URL, "pid": os.getpid(), "version": DISCOVERY_VERSION + 1}))
    assert read_discovery(path) is None  # a format this runner does not know
    path.write_text(json.dumps({"url": "http://10.0.0.1:4321/#token=abc", "pid": os.getpid(), "version": DISCOVERY_VERSION}))
    assert read_discovery(path) is None  # never a non-loopback address
    path.write_text("{not json")
    assert read_discovery(path) is None
    path.unlink()
    assert read_discovery(path) is None
    link = tmp_path / "link.json"
    write_discovery(tmp_path / "real.json", URL)
    link.symlink_to(tmp_path / "real.json")
    assert read_discovery(link) is None  # only a regular file


def test_lock_single_instance(tmp_path):
    path = tmp_path / ".runner.lock"
    fd = take_lock(path)
    assert fd is not None
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert take_lock(path) is None  # a second descriptor in the same process
    os.close(fd)
    fd = take_lock(path)
    assert fd is not None  # released with the descriptor
    os.close(fd)

    holder = subprocess.Popen(
        [sys.executable, "-c", textwrap.dedent(f"""
            import os, sys
            from dream.bots.runner import take_lock
            fd = take_lock({str(path)!r})
            print("held" if fd is not None else "free", flush=True)
            sys.stdin.readline()
        """)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "held"
        assert take_lock(path) is None  # held by another process
    finally:
        holder.stdin.close()
        holder.wait(timeout=20)
    fd = take_lock(path)
    assert fd is not None
    os.close(fd)


def test_parent_guard(monkeypatch):
    """PR_SET_PDEATHSIG is set in a child of our own (never on the test process); the 5 s re-check notices a dead parent."""
    probe = subprocess.run(
        [sys.executable, "-c", textwrap.dedent("""
            import ctypes, signal
            from dream.bots.runner import _set_parent_death_signal
            _set_parent_death_signal()
            libc = ctypes.CDLL(None, use_errno=True)
            got = ctypes.c_int(0)
            assert libc.prctl(2, ctypes.byref(got), 0, 0, 0) == 0  # PR_GET_PDEATHSIG
            print(got.value)
        """)],
        capture_output=True, text=True, check=True)
    assert int(probe.stdout) == signal.SIGTERM

    async def check():
        monkeypatch.setattr(runner, "PARENT_CHECK_SECONDS", 0.01)
        monkeypatch.setattr(runner, "_set_parent_death_signal", lambda: None)
        lost = asyncio.Event()
        task = guard_parent(finished_pid(), lost.set)
        await asyncio.wait_for(lost.wait(), 5)
        await task
        alive = asyncio.Event()
        task = guard_parent(os.getpid(), alive.set)
        await asyncio.sleep(0.05)
        assert not alive.is_set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(check())


async def test_serve_announces_existing_runner_and_exits_0(bots_root, monkeypatch):
    from dream.bots import paths

    bots_root.mkdir(mode=0o700)
    held = take_lock(paths.runner_lock())
    assert held is not None
    write_discovery(paths.runner_discovery(), URL)

    async def never(self, **kwargs):
        raise AssertionError("a second runner must not start a server")

    monkeypatch.setattr(runner.BotsServer, "start", never)
    said = []
    try:
        assert await serve(parent=None, announce=said.append) == 0
        assert said == [f"Bots is already running at {URL}"]
        said.clear()
        paths.runner_discovery().unlink()  # the other runner is still starting: no address yet
        assert await serve(parent=None, announce=said.append) == 0
        assert said == ["Bots is already starting in another process. Try `dream bots url` in a moment."]
    finally:
        os.close(held)


def test_cli_url_and_open(bots_root, capsys, monkeypatch, tmp_path):
    from dream.bots import paths

    assert cli.main(["--help"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("usage:") and "dream bots host" in out and "dream bots url" in out and "dream bots open" in out
    assert cli.main([]) == 2
    assert cli.main(["nope"]) == 2
    assert cli.main(["host", "--parent", "soon"]) == 2
    assert "usage:" in capsys.readouterr().err

    assert cli.main(["url"]) == 1
    assert capsys.readouterr().err.strip() == "Bots is not running. Start it with `dream bots host` or open Dream Desktop."
    assert cli.main(["open"]) == 1

    bots_root.mkdir(mode=0o700)
    write_discovery(paths.runner_discovery(), URL)
    capsys.readouterr()
    assert cli.main(["url"]) == 0
    assert capsys.readouterr().out == URL + "\n"

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    record = tmp_path / "opened"
    opener = fake_bin / "xdg-open"
    opener.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" > {record}\n")
    opener.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake_bin))  # only the fake opener, never the real one
    assert cli.main(["open"]) == 0
    assert capsys.readouterr().out == URL + "\n"
    for _ in range(500):
        if record.exists() and record.read_text():
            break
        time.sleep(0.01)
    assert record.read_text() == URL + "\n"

    monkeypatch.setenv("PATH", str(tmp_path / "nowhere"))  # no opener at all: the address is still printed
    assert cli.main(["open"]) == 0
    assert capsys.readouterr().out == URL + "\n"


def test_cli_host_runs_serve_and_swallows_only_a_missing_host_module(monkeypatch):
    runs = []

    async def fake_serve(**kwargs):
        runs.append(kwargs)
        return 0

    monkeypatch.setattr(runner, "serve", fake_serve)
    # the missing module (B2 not installed) is the one swallowed case
    monkeypatch.setitem(sys.modules, "dream.bots.host", None)
    assert cli.main(["host"]) == 0
    assert runs[-1]["parent"] is None and runs[-1]["host_factory"] is None
    assert cli.main(["host", "--parent", "4242"]) == 0
    assert runs[-1]["parent"] == 4242
    # an import error inside the host module is never hidden
    monkeypatch.setitem(sys.modules, "dream.bots.host", types.ModuleType("dream.bots.host"))
    with pytest.raises(ImportError):
        cli.main(["host"])
    assert len(runs) == 2
    # a host module that exists supplies the factory
    module = types.ModuleType("dream.bots.host")
    module.BotHost = types.SimpleNamespace(start=lambda server: server)
    monkeypatch.setitem(sys.modules, "dream.bots.host", module)
    assert cli.main(["host"]) == 0
    assert runs[-1]["host_factory"] is module.BotHost.start

    # M11: a dependency missing inside the host module is never hidden either; only the host module itself may be absent
    class MissingDependency:
        """Imports dream.bots.host as a module whose own import fails on a missing dependency."""

        def find_spec(self, name, path=None, target=None):
            return importlib.util.spec_from_loader(name, self) if name == "dream.bots.host" else None

        def create_module(self, spec):
            return None

        def exec_module(self, module):
            raise ModuleNotFoundError("No module named 'b1_missing_dep'", name="b1_missing_dep")

    monkeypatch.delitem(sys.modules, "dream.bots.host", raising=False)
    monkeypatch.setattr(sys, "meta_path", [MissingDependency(), *sys.meta_path])
    with pytest.raises(ModuleNotFoundError) as missing:
        cli.main(["host"])
    assert missing.value.name == "b1_missing_dep"
    assert len(runs) == 3


async def test_serve_full_cycle(bots_root, monkeypatch):
    from dream.bots import paths

    guarded = []
    monkeypatch.setattr(runner, "_set_parent_death_signal", lambda: guarded.append(os.getpid()))
    stopped = []

    class Host:
        async def stop(self):
            stopped.append(True)

    async def host_factory(server):
        server.state_provider = lambda: {"bots": [{"id": "scout"}], "groups": [], "style": "rings"}
        server.brief_provider = lambda: {"needs": 1, "bots": 1, "running": 0}
        return Host()

    stop = asyncio.Event()
    said = []
    task = asyncio.create_task(serve(parent=os.getpid(), host_factory=host_factory, announce=said.append, stop_event=stop))
    try:
        async with asyncio.timeout(10):
            while (found := read_discovery(paths.runner_discovery())) is None:
                if task.done():
                    task.result()
                await asyncio.sleep(0.02)
        base, token = found
        port = int(base.rsplit(":", 1)[1])
        assert said == [f"Bots page: {base}/#token={token}"]
        assert stat.S_IMODE(bots_root.stat().st_mode) == 0o700
        assert stat.S_IMODE(paths.runner_discovery().stat().st_mode) == 0o600
        assert guarded == [os.getpid()]
        assert sandbox_net.OWN_SERVICES[port] == "Bots"
        assert take_lock(paths.runner_lock()) is None  # held by the running serve()
        async with httpx.AsyncClient(trust_env=False) as client:
            async with asyncio.timeout(10):
                while True:  # the host may still be wiring the providers
                    r = await client.get(f"{base}/api/state", headers={"X-Dream-Token": token})
                    assert r.status_code == 200
                    if r.json()["bots"]:
                        break
                    await asyncio.sleep(0.02)
            assert r.json() == {"bots": [{"id": "scout"}], "groups": [], "style": "rings"}
            r = await client.get(f"{base}/api/state?brief=1", headers={"X-Dream-Token": token})
            assert r.json() == {"needs": 1, "bots": 1, "running": 0}
            r = await client.post(f"{base}/api/act", headers={"X-Dream-Token": token}, json={"type": "send"})
            assert r.status_code == 503
            assert (await client.get(f"{base}/api/state")).status_code == 401
            r = await client.get(f"{base}/")
            assert r.status_code == 200 and "bots-live.js" in r.text
    finally:
        stop.set()
        assert await asyncio.wait_for(task, 15) == 0
    assert stopped == [True]
    assert not paths.runner_discovery().exists()
    assert port not in sandbox_net.OWN_SERVICES
    fd = take_lock(paths.runner_lock())
    assert fd is not None  # released
    os.close(fd)
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler  # the loop's handlers were removed again


@pytest.mark.parametrize("signals", [(signal.SIGTERM,), (signal.SIGTERM, signal.SIGTERM), (signal.SIGINT, signal.SIGINT)],
                         ids=["one-term", "two-terms", "two-ints"])
def test_serve_exits_cleanly_on_signals(bots_root, signals):
    """The desktop's close is a SIGTERM and then the parent-death SIGTERM while the host is still stopping (a double
    Ctrl-C in a terminal is the same): the host finishes stopping, the file and the lock go, the exit code is 0."""
    from dream.bots import paths

    child = subprocess.Popen([sys.executable, "-c", SLOW_HOST], stdout=subprocess.PIPE, text=True,
                             env={**os.environ, "DREAM_BOTS_ROOT": str(bots_root)})
    seen = []

    def wait_for(marker):
        while line := child.stdout.readline():
            seen.append(line.rstrip("\n"))
            if seen[-1] == marker:
                return
        pytest.fail(f"the runner ended before {marker!r}: {seen}")

    try:
        wait_for("host ready")
        assert paths.runner_discovery().exists()
        child.send_signal(signals[0])
        wait_for("host.stop start")
        for sig in signals[1:]:
            child.send_signal(sig)  # lands while the host is still stopping
        rest, _ = child.communicate(timeout=30)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
    seen += rest.splitlines()
    assert child.returncode == 0, seen
    assert seen[-2:] == ["host.stop end", "serve returned 0"], seen
    assert not paths.runner_discovery().exists()
    fd = take_lock(paths.runner_lock())
    assert fd is not None  # released
    os.close(fd)


async def test_serve_cleans_up_when_the_host_fails_to_stop(bots_root, monkeypatch):
    """A failing host.stop() still stops the server, removes the discovery file and releases the lock; the failure shows."""
    from dream.bots import paths

    monkeypatch.setattr(runner, "_set_parent_death_signal", lambda: None)

    class Host:
        async def stop(self):
            raise RuntimeError("a bot would not stop")

    async def host_factory(server):
        return Host()

    stop = asyncio.Event()
    task = asyncio.create_task(serve(parent=None, host_factory=host_factory, announce=lambda line: None, stop_event=stop))
    async with asyncio.timeout(10):
        while (found := read_discovery(paths.runner_discovery())) is None:
            if task.done():
                task.result()
            await asyncio.sleep(0.02)
    port = int(found[0].rsplit(":", 1)[1])
    stop.set()
    with pytest.raises(RuntimeError, match="a bot would not stop"):
        await asyncio.wait_for(task, 15)
    assert not paths.runner_discovery().exists()
    assert port not in sandbox_net.OWN_SERVICES
    fd = take_lock(paths.runner_lock())
    assert fd is not None  # released
    os.close(fd)
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


async def test_serve_leaves_another_runners_discovery_alone(bots_root, monkeypatch):
    """The discovery file is removed on exit only while it still carries our pid."""
    from dream.bots import paths

    monkeypatch.setattr(runner, "_set_parent_death_signal", lambda: None)
    stop = asyncio.Event()
    task = asyncio.create_task(serve(parent=None, announce=lambda line: None, stop_event=stop))
    try:
        async with asyncio.timeout(10):
            while read_discovery(paths.runner_discovery()) is None:
                if task.done():
                    task.result()
                await asyncio.sleep(0.02)
        foreign = {"url": URL, "pid": os.getpid() + 1, "version": DISCOVERY_VERSION}
        paths.runner_discovery().write_text(json.dumps(foreign))
    finally:
        stop.set()
        assert await asyncio.wait_for(task, 15) == 0
    assert json.loads(paths.runner_discovery().read_text()) == foreign


def test_empty_state_has_the_pages_keys():
    state = runner.empty_state()
    assert set(state) == {"ENGINES", "PERMISSIONS", "MODELS", "APPS", "LIBRARY", "style", "bots", "groups", "start"}
    assert state["bots"] == [] and state["groups"] == [] and state["style"] == "clouds"
    assert state["APPS"] == {"servers": [], "plugins": [], "skills": 0}
    state["bots"].append("x")
    assert runner.empty_state()["bots"] == []  # a fresh object every call
