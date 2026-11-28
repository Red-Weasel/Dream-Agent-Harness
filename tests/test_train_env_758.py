"""DREAM-758 (found by the engine session, 2026-11-24): the trainer, and its probe, start without Dream's own Python
settings. With PYTHONSAFEPATH=1 and PYTHONPATH=<Dream> passed on, the trainer's checks of a model's Python answers could
not import the answer, and every Python attempt scored 0. Stand-in trainer; no model, no graphics card."""
import json
import os
from pathlib import Path

from dream import train_runs
from test_train_runs_747 import TRAINER, home, settings, wait_for  # noqa: F401  (home is a fixture)


def test_the_trainer_and_its_probe_start_without_dreams_python_settings(home, monkeypatch):
    seen = home / "engine" / "seen.jsonl"
    trainer = Path(os.environ[train_runs.TOOL_ENV])
    trainer.write_text("import json as _j, os as _o\n"
                       f"open({str(seen)!r}, 'a').write(_j.dumps(sorted(k for k in _o.environ if k.startswith('PYTHON'))) + '\\n')\n"
                       + TRAINER)
    root = Path(train_runs.__file__).resolve().parents[1]
    monkeypatch.setenv("PYTHONSAFEPATH", "1")                    # as Dream's conversation process has them
    monkeypatch.setenv("PYTHONPATH", str(root))
    monkeypatch.setenv("PYTHONUNBUFFERED", "1")
    monkeypatch.setattr(train_runs, "_serving", lambda: None)
    run = train_runs.start(settings(home, max_steps=2))
    assert wait_for(run["id"], "finished", "failed", "stopped")["status"] == "finished"
    calls = [json.loads(line) for line in seen.read_text().splitlines()]
    assert len(calls) == 2 and calls == [[], []]                  # the probe, then the run
    assert os.environ["PYTHONSAFEPATH"] == "1"                     # Dream's own process keeps its settings
