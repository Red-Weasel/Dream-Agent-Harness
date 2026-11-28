"""DREAM-749: the Train tab could not offer the only models the engine can train, because Inkling 2 Mini's folder type
was not among the folder types Dream lists. Model-free: small stand-in folders, no tensors read."""
import json

import pytest

from dream import train_runs
from dream.local import models
from dream.local import settings as local_settings


def folder(path, model_type="inkling2_loop"):
    path.mkdir()
    (path / "config.json").write_text(json.dumps({"model_type": model_type}))
    (path / "model.safetensors.index.json").write_text(json.dumps({"weight_map": {"a": "model-00001-of-00001.safetensors"}}))
    with (path / "model-00001-of-00001.safetensors").open("wb") as out:
        out.truncate(2_000_000_000)
    return path


@pytest.fixture
def library(tmp_path, monkeypatch):
    monkeypatch.setattr(models, "_base_roots", lambda: [tmp_path])
    monkeypatch.setattr(models, "_mounted_volume_roots", lambda: [])
    return tmp_path


def test_an_inkling_folder_is_listed_for_the_train_tab(library):
    made = folder(library / "Inkling-2-Mini")
    assert [row["path"] for row in train_runs.models()] == [str(made)]
    assert models.inspect_model(made)[0].size_gb == pytest.approx(2.0)


def test_a_training_runs_unfinished_folders_are_not_models_until_the_finished_one_appears(library):
    folder(library / "Inkling-2-Mini-trained-20261123-1200.writing")
    folder(library / "Inkling-2-Mini-trained-20261123-1200.work")
    assert models.scan_models() == []
    (library / "Inkling-2-Mini-trained-20261123-1200.writing").rename(library / "Inkling-2-Mini-trained-20261123-1200")
    assert [model.path.name for model in models.scan_models()] == ["Inkling-2-Mini-trained-20261123-1200"]


def test_the_streaming_rules_stay_with_the_architectures_they_were_written_for(library):
    assert "inkling2_loop" not in models.DIRECTORY_ARCHITECTURES        # resident, not streamed (DREAM-749)
    assert "inkling2_loop" in models.LANE_ARCHITECTURES                 # it serves lanes since DREAM-771/772 (DREAM-778)
    folder(library / "Other", model_type="some_other_type")
    assert models.scan_models() == []


def test_the_load_screen_takes_the_effort_levels_the_engine_offers_for_inkling():
    levels = ["none", "minimal", "low", "medium", "high", "xhigh", "max"]
    capabilities = {"architecture": "inkling2_loop", "load": ["reasoning_effort"], "defaults": {"reasoning_effort": "high"},
                    "reasoning": {"default_effort": "high", "effort_levels": levels}}
    control = next(c for c in local_settings.available_controls(capabilities) if c.name == "reasoning_effort")
    assert list(control.choices) == levels and control.default == "medium"      # DREAM-768: Dream's default, not the engine's high
    assert control.source == "Dream's default for this model (DREAM-768)"
    capabilities["reasoning"]["effort_levels"] = ["high", "a-word-no-engine-sends"]
    with pytest.raises(ValueError, match="reasoning effort"):
        local_settings.available_controls(capabilities)
