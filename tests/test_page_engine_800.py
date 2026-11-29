"""Load model and Unload model from the page, for a Dream used in a browser (DREAM-800).

Owner, 2026-11-29: Load model worked only in the desktop window; a person in a browser (a Mac, Windows, a server)
must be able to load a local model too.

What must hold: the page is given the same models the window's chooser lists; a load is the window's own load,
started as its own process with that model's saved or recommended settings, and only for a model this session
listed; nothing is loaded over a loaded model or beside a load in progress; an unload is the window's own unload
and its words are passed on; a missing engine is said with where Dream looked; a session that ends stops the
model it loaded; a bot never loads or unloads. No engine and no model is started here: every process is a
stand-in."""
import asyncio
import json
import signal
import stat
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from dream.desktop import engine_controls, startup
from dream.local import machx, models as local_models, page_engine
from dream.local.page_engine import PageEngine


class Loader:
    """A stand-in for the load process."""

    def __init__(self):
        self.returncode, self.signals = None, []

    def poll(self):
        return self.returncode

    def send_signal(self, number):
        self.signals.append(number)
        self.returncode = 130

    def wait(self, timeout=None):
        return self.returncode


@pytest.fixture
def machine(monkeypatch, tmp_path):
    """A machine with the engine installed, two model files and one auxiliary file; nothing loaded."""
    state = SimpleNamespace(served=None, spawned=[], ran=[], loader=None, stopped=[])
    files = [SimpleNamespace(path=tmp_path / name, name=name, size_gb=size, volume="disk")
             for name, size in (("alpha.gguf", 17.5), ("beta.gguf", 42.0), ("projector.gguf", 0.9))]
    for item in files:
        item.path.write_bytes(b"x")
    monkeypatch.setattr(machx, "available", lambda: True)
    monkeypatch.setattr(machx, "list_models_detailed", lambda: list(files))
    monkeypatch.setattr(local_models, "model_details", lambda path, shard_count=1: {
        "display_name": Path(path).stem.title(), "quantization": "Q6_K", "format": "GGUF",
        "auxiliary_kind": "projector" if "projector" in str(path) else None})
    monkeypatch.setattr(engine_controls, "served_model", lambda *a, **k: state.served)
    monkeypatch.setattr(startup, "model_settings", lambda path: {
        "selection": {"gpus": 2, "ctx": 65536, "options": {"parallel": 1}}, "identity": "id-" + Path(path).name,
        "revision": 7})

    def spawn(command, **options):
        state.spawned.append((command, options))
        state.loader = Loader()
        return state.loader

    def run(command, **options):
        state.ran.append(command)
        state.served = None
        return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps(
            {"stopped": True, "message": "Unloaded Alpha. Its GPU memory is free."}))
    state.engine = PageEngine(python="/venv/python", spawn=spawn, run=run)
    state.alpha, state.beta = str(files[0].path), str(files[1].path)
    yield state
    state.engine.close()


def test_the_page_is_given_the_models_the_windows_chooser_lists(machine):
    shown = machine.engine.status(with_models=True)
    assert shown["state"] == "empty" and shown["load"] is True and shown["unload"] is False
    assert [(row["id"], row["label"]) for row in shown["models"]] == [
        (machine.alpha, "Alpha · Q6_K · GGUF · 17.5 GB · disk"), (machine.beta, "Beta · Q6_K · GGUF · 42.0 GB · disk")]
    assert machine.engine.status()["models"] == [], "a look that did not ask for the list does not search the disks"


def test_a_load_is_the_windows_own_load_with_that_models_settings(machine):
    machine.engine.status(with_models=True)
    shown = machine.engine.load(machine.beta)
    command, options = machine.spawned[0]
    folder = machine.engine.folder()
    assert command == ["/venv/python", "-m", "dream.desktop.startup", "load",
                       str(folder / "engine-load-request.json"), str(folder / "engine-load-status.json")]
    assert options["stdin"] is page_engine.subprocess.DEVNULL and options["start_new_session"] is True
    request_file = folder / "engine-load-request.json"
    assert stat.S_IMODE(request_file.stat().st_mode) == 0o600 and stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert stat.S_IMODE((folder / "load.log").stat().st_mode) == 0o600
    request = json.loads(request_file.read_text())
    assert request["choice"]["path"] == machine.beta and request["choice"]["kind"] == "local"
    assert request["choice"]["provider"] == "machx"
    assert (request["selection"], request["identity"], request["revision"]) == (
        {"gpus": 2, "ctx": 65536, "options": {"parallel": 1}}, "id-beta.gguf", 7)
    assert shown == {"state": "loading", "model": None, "models": [], "load": False, "unload": False,
                     "message": "Loading a model…"}
    startup.publish(folder / "engine-load-status.json", "starting", "Checking model settings and available GPU memory…")
    assert machine.engine.status()["message"] == "Checking model settings and available GPU memory…"


@pytest.mark.parametrize("named", ["/etc/passwd", "", None, 7, ["x"]])
def test_only_a_model_this_session_listed_is_loaded(machine, named):
    machine.engine.status(with_models=True)
    with pytest.raises(ValueError, match="Choose a model from the list"):
        machine.engine.load(named)
    assert machine.spawned == []


def test_nothing_is_loaded_over_a_loaded_model_or_beside_a_load(machine):
    machine.engine.status(with_models=True)
    machine.engine.load(machine.alpha)
    with pytest.raises(ValueError, match="already being loaded"):
        machine.engine.load(machine.beta)
    with pytest.raises(ValueError, match="being loaded"):
        machine.engine.unload()
    machine.loader.returncode, machine.served = 0, "alpha"
    with pytest.raises(ValueError, match="already loaded. Unload it first"):
        machine.engine.load(machine.beta)
    assert len(machine.spawned) == 1


def test_two_presses_at_once_start_one_load(machine):
    """Noted by the gate: the check and the start were not one step."""
    import threading
    machine.engine.status(with_models=True)
    real, gate, outcomes = machine.engine._spawn, threading.Event(), []

    def slow(command, **options):
        gate.wait(5)
        return real(command, **options)
    machine.engine._spawn = slow

    def press():
        try:
            outcomes.append(machine.engine.load(machine.alpha)["state"])
        except ValueError as refused:
            outcomes.append(str(refused))
    presses = [threading.Thread(target=press) for _ in range(2)]
    for thread in presses:
        thread.start()
    gate.set()
    for thread in presses:
        thread.join(10)
    assert len(machine.spawned) == 1
    assert sorted(outcomes) == ["A model is already being loaded. Wait for it to finish.", "loading"]


def test_what_the_load_said_at_its_end_is_what_the_page_is_told(machine):
    machine.engine.status(with_models=True)
    machine.engine.load(machine.alpha)
    folder = machine.engine.folder()
    startup.publish(folder / "engine-load-status.json", "error", "GPU 0 is in use by another process. Nothing was loaded.")
    machine.loader.returncode = 1
    refused = machine.engine.status(with_models=True)
    assert refused["state"] == "empty" and refused["message"] == "GPU 0 is in use by another process. Nothing was loaded."
    assert len(refused["models"]) == 2, "he can choose again"
    machine.engine.load(machine.alpha)
    startup.publish(folder / "engine-load-status.json", "ready", "alpha is loaded. Open terminals switch to it at their next message.")
    machine.loader.returncode, machine.served = 0, "alpha"
    loaded = machine.engine.status()
    assert loaded["state"] == "loaded" and loaded["model"] == "alpha" and loaded["unload"] is True
    assert loaded["message"].startswith("alpha is loaded.")
    machine.served = None
    machine.engine.load(machine.alpha)          # a load that dies without a word of its own: its log's tail
    (folder / "load.log").write_text("Traceback ...\nValueError: boom")
    machine.loader.returncode = 1
    assert machine.engine.status()["message"] == "Loading stopped (exit 1). Traceback ...\nValueError: boom"


def test_an_unload_is_the_windows_own_unload_and_its_words_are_passed_on(machine):
    machine.served = "alpha"
    shown = machine.engine.unload()
    assert machine.ran == [["/venv/python", "-m", "dream.desktop.startup", "unload"]]
    assert shown["state"] == "empty" and shown["message"] == "Unloaded Alpha. Its GPU memory is free."
    assert len(shown["models"]) == 2, "the list comes back with it, to load another"


def test_a_missing_engine_is_said_with_where_dream_looked(machine, monkeypatch):
    monkeypatch.setattr(machx, "available", lambda: False)
    shown = machine.engine.status(with_models=True)
    assert shown["state"] == "missing" and shown["load"] is False and shown["models"] == []
    assert str(machx.IE_BIN) in shown["message"] and "DREAM_MACHX_DIR" in shown["message"]


def test_a_session_that_ends_stops_what_it_started(machine, monkeypatch):
    stopped = []
    monkeypatch.setattr(startup, "_stop_loaded", stopped.append)
    machine.engine.status(with_models=True)
    machine.engine.load(machine.alpha)
    loader, folder = machine.loader, machine.engine.folder()
    (folder / engine_controls.LOADED_MARKER).write_text(json.dumps({"pid": 1, "model": "alpha", "options": {}}))
    status_path = machine.engine.status_path
    machine.engine.close()
    assert loader.signals == [signal.SIGINT], "a load still running is asked to stop, as the window asks"
    assert stopped == [status_path], "and a model it loaded is stopped by the window's own rule"
    assert not folder.exists()
    machine.engine.close()      # closing twice is nothing


# ------------------------------------------------------------------------------------------ the session's side

@pytest.fixture
def app(tmp_path, monkeypatch):
    from dream import config
    from dream.tui import app as app_mod

    monkeypatch.setattr(config, "ensure_dirs", lambda: None)
    monkeypatch.setattr(config, "VAR_DIR", tmp_path)
    monkeypatch.setattr(app_mod.checkpoints, "default_store", Mock(return_value=None))
    monkeypatch.setattr(app_mod, "PromptSession", MagicMock())
    monkeypatch.setattr(app_mod, "Renderer", Mock())
    return app_mod.App(workspace=tmp_path, gui=True)


@pytest.mark.asyncio
async def test_the_session_passes_the_pages_three_requests_on_and_refuses_malformed_ones(app):
    calls = []
    app._page_engine = SimpleNamespace(
        status=lambda with_models=False: calls.append(("status", with_models)) or {"state": "empty"},
        load=lambda model: calls.append(("load", model)) or {"state": "loading"},
        unload=lambda: calls.append(("unload",)) or {"state": "empty"}, close=lambda: calls.append(("close",)))
    assert await app._page_engine_control("local_engine_status", {"action": "local_engine_status", "models": True}) == {"state": "empty"}
    assert await app._page_engine_control("local_engine_load", {"action": "local_engine_load", "id": "/m/a.gguf"}) == {"state": "loading"}
    assert await app._page_engine_control("local_engine_unload", {"action": "local_engine_unload"}) == {"state": "empty"}
    assert calls == [("status", True), ("load", "/m/a.gguf"), ("unload",)]
    for action, payload in (("local_engine_status", {"action": "local_engine_status", "models": "yes"}),
                            ("local_engine_load", {"action": "local_engine_load", "id": "/m/a.gguf", "ctx": 9}),
                            ("local_engine_load", {"action": "local_engine_load"}),
                            ("local_engine_unload", {"action": "local_engine_unload", "force": True})):
        with pytest.raises(ValueError):
            await app._page_engine_control(action, payload)
    assert len(calls) == 3, "a malformed request reaches nothing"


@pytest.mark.asyncio
async def test_a_bot_never_loads_or_unloads_a_model(app):
    app.bot = SimpleNamespace()
    with pytest.raises(ValueError, match="A bot does not load or unload models"):
        await app._page_engine_control("local_engine_load", {"action": "local_engine_load", "id": "/m/a.gguf"})
    assert getattr(app, "_page_engine", None) is None
