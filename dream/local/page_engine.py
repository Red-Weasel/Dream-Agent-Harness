"""Load model and Unload model in the page, for a Dream used in a browser without the desktop window (DREAM-800).

The owner, 2026-11-29, on hearing that Load model worked only in the desktop window: build it for the browser.

Nothing here decides anything about the GPUs. Everything that does is the desktop window's own machinery, used
the way the window uses it:

- the models are the ones `dream.desktop.startup` finds (`_local_choice` rows of `machx.list_models_detailed`);
- a load is `python -m dream.desktop.startup load REQUEST STATUS`, a process of its own, with the settings saved
  for that model or the engine's recommended ones. Its preflight refuses when the cards cannot be read, are
  busy, are at 85 °C or more, or another process is on them, and its status file says what it is doing;
- an unload is `python -m dream.desktop.startup unload`: it stops only an engine Dream started, politely, and
  never force-kills.

This module starts those, reads what they say, and at the session's end stops a model it loaded (as the window's
session does). A model is loaded only by a path this module itself listed; the page cannot name another file.
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

from ..desktop import engine_controls

ROOT = Path(__file__).resolve().parents[2]


class PageEngine:
    """One session's Load model / Unload model. Its methods block (a status read, a short subprocess): the
    session calls them in a thread."""

    def __init__(self, *, python: str | None = None, spawn=subprocess.Popen, run=subprocess.run) -> None:
        self.python, self._spawn, self._run = python or sys.executable, spawn, run
        self._folder: tempfile.TemporaryDirectory | None = None
        self.loader: Any = None             # the load process while it runs
        self.note = ""                      # the last thing a finished load or an unload said
        self._listed: dict[str, dict] = {}  # the rows last shown to the page, by id
        self._acting = threading.Lock()     # one load or unload at a time: two presses cannot start two loads

    # ------------------------------------------------------------------------------------------ where
    def folder(self) -> Path:
        if self._folder is None:
            self._folder = tempfile.TemporaryDirectory(prefix="dream-engine-")     # mode 0700
        return Path(self._folder.name)

    @property
    def status_path(self) -> Path:
        return self.folder() / engine_controls.LOAD_STATUS

    # --------------------------------------------------------------------------------------- reading
    def models(self) -> list[dict]:
        """The local models that can be loaded: the rows the window's own chooser shows, auxiliary files left out."""
        from ..desktop import startup
        from . import machx
        from .models import model_details
        rows = []
        for item in machx.list_models_detailed():
            try:
                details = model_details(item.path, shard_count=startup._catalog_shard_count(item))
            except (OSError, ValueError):
                continue
            if details.get("auxiliary_kind"):
                continue
            rows.append(startup._local_choice(item, details))
        self._listed = {row["id"]: row for row in rows}
        return [{"id": row["id"], "label": row["label"], "name": row.get("display_name") or row["label"],
                 "size_gb": row.get("size_gb")} for row in rows]

    def _finish(self) -> None:
        """A load process that has ended: keep what it last said."""
        loader = self.loader
        if loader is None or loader.poll() is None:
            return
        self.loader = None
        shown = engine_controls.load_status(self.status_path)
        if shown and shown[0] in ("ready", "error", "ended"):
            self.note = shown[1]
        elif loader.returncode:
            try:
                tail = (self.folder() / "load.log").read_text(errors="replace").strip()[-400:]
            except OSError:
                tail = ""
            self.note = f"Loading stopped (exit {loader.returncode})." + (f" {tail}" if tail else "")

    def status(self, *, with_models: bool = False) -> dict:
        from . import machx
        self._finish()
        if not machx.available():
            return {"state": "missing", "model": None, "models": [], "load": False, "unload": False,
                    "message": (f"The MachX engine was not found at {machx.IE_BIN}. Install it there, or set "
                                "DREAM_MACHX_DIR to where it is, and start Dream again.")}
        if self.loader is not None:
            shown = engine_controls.load_status(self.status_path)
            return {"state": "loading", "model": None, "models": [], "load": False, "unload": False,
                    "message": shown[1] if shown else "Loading a model…"}
        model = engine_controls.served_model()
        if model:
            return {"state": "loaded", "model": model, "models": [], "load": False, "unload": True,
                    "message": self.note or f"Local model: {model}"}
        return {"state": "empty", "model": None, "models": self.models() if with_models else [],
                "load": True, "unload": False, "message": self.note or "No local model is loaded."}

    # ---------------------------------------------------------------------------------------- acting
    def load(self, model_id: Any) -> dict:
        """Start loading one of the listed models with its saved (else recommended) settings."""
        with self._acting:
            return self._load(model_id)

    def _load(self, model_id: Any) -> dict:
        from ..desktop import startup
        self._finish()
        if self.loader is not None:
            raise ValueError("A model is already being loaded. Wait for it to finish.")
        if engine_controls.served_model():
            raise ValueError("A local model is already loaded. Unload it first.")
        row = self._listed.get(model_id) if isinstance(model_id, str) else None
        if row is None and isinstance(model_id, str):
            self.models()                   # the page's list may be older than this object
            row = self._listed.get(model_id)
        if row is None:
            raise ValueError("Choose a model from the list.")
        settings = startup.model_settings(row["path"])
        request = dict(choice=row, selection=settings["selection"], identity=settings["identity"],
                       revision=settings["revision"])
        request_path = self.folder() / engine_controls.LOAD_REQUEST
        request_path.write_text(json.dumps(request))
        request_path.chmod(0o600)
        self.status_path.unlink(missing_ok=True)
        self.note = ""
        (self.folder() / "load.log").touch(mode=0o600)
        with open(self.folder() / "load.log", "wb") as log:
            self.loader = self._spawn(
                engine_controls.load_command(self.python, str(request_path), str(self.status_path)),
                cwd=str(ROOT), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log,
                start_new_session=True)
        return self.status()

    def unload(self) -> dict:
        with self._acting:
            return self._unload()

    def _unload(self) -> dict:
        self._finish()
        if self.loader is not None:
            raise ValueError("A model is being loaded. Wait for it to finish.")
        done = self._run(engine_controls.unload_command(self.python), cwd=str(ROOT), stdin=subprocess.DEVNULL,
                         capture_output=True, text=True, timeout=120)
        said = engine_controls.unload_result(done.returncode, done.stdout, done.stderr)
        self.note = ""
        result = self.status(with_models=True)
        result["message"] = said
        return result

    def close(self) -> None:
        """At the session's end: a load still running is asked to stop, and a model this session loaded is stopped
        if it is still the one serving and no other conversation holds it (the window's own rule)."""
        loader, self.loader = self.loader, None
        if loader is not None and loader.poll() is None:
            import signal
            try:
                loader.send_signal(signal.SIGINT)      # startup's load cleans up its engine on an interrupt
                loader.wait(timeout=30)
            except (OSError, subprocess.SubprocessError):
                pass
        if self._folder is None:
            return
        if (self.folder() / engine_controls.LOADED_MARKER).exists():
            from ..desktop import startup
            try:
                startup._stop_loaded(self.status_path)
            except Exception as problem:  # noqa: BLE001 — closing goes on; say what was left
                print(f"The model loaded from the page may still be running: {problem}", flush=True)
        self._folder.cleanup()
        self._folder = None
