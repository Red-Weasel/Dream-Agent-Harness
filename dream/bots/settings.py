"""The runner's own settings: engine defaults and token ceilings, presentation and action preferences,
in `paths.runner_settings()` (0600, replaced atomically). Never a bot's settings.json.

`read()` validates the file; a damaged one is reported in `read()["problems"]` and replaced by `DEFAULT` in memory, never
rewritten on disk. A stored thinking level the model catalog no longer takes is not damage (the Codex cache and the
catalog change outside Bots): `read()` re-fits that one level, reports it in `problems` and keeps every other setting.
`save(patch)` validates a partial change against the model catalog and deep-merges it in. A default model change without
a level re-fits the stored level to the new model (Rakazo's rule): the nearest level at or below, else the model's first,
else none, so a launch never sends a level the model refuses.
"""
from __future__ import annotations

import copy
from contextlib import contextmanager
import fcntl
import json
import os
import tempfile
import time

from ..core.backends.direct import direct_model_choices
from . import paths
from .engines import ENGINE_IDS, LABEL, PROVIDER

VERSION = 1
STYLES = ("clouds", "rings")
LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")      # the order a re-fit walks
MODEL_MAX = 256
MAX_BYTES = 1_000_000
LOCK_TIMEOUT = 2.0
PREFERENCES = {"theme": "dark", "accent": "gold", "stream_replies": True, "show_tool_activity": True,
               "ask_before_external_email": True, "ask_before_purchases": True, "flag_unexpected_actions": True,
               "context_self_edit": False}
ENGINE_DEFAULT = {"model": None, "effort": None, "context_window": None, "max_output_tokens": None}
DEFAULT = {"version": VERSION, "style": "clouds", "preferences": PREFERENCES,
           "engines": {e: dict(ENGINE_DEFAULT) for e in ENGINE_IDS}}


def read() -> dict:
    """The settings, validated; `DEFAULT` when there is no file yet. A file that cannot be used comes back as `DEFAULT`
    plus a "problems" list that says why; a thinking level the catalog no longer takes comes back re-fitted, with a
    "problems" line per level and everything else kept. The file itself is left as it is either way."""
    return _read()


def _read(*, strict=False) -> dict:
    path = paths.runner_settings()
    try:
        with path.open("rb") as stream:
            raw = stream.read(MAX_BYTES + 1)
    except FileNotFoundError:
        return copy.deepcopy(DEFAULT)
    except OSError as e:
        return _damaged(path, f"it cannot be read ({e.strerror or e})", strict=strict)
    if len(raw) > MAX_BYTES:
        return _damaged(path, "it is larger than 1 MB", strict=strict)
    try:
        return _validated(json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_nonfinite))
    except ValueError as e:       # json.JSONDecodeError is one
        return _damaged(path, str(e), strict=strict)


def save(patch: dict) -> dict:
    """Validate a partial style, preferences, or engine-default patch, merge it under a bounded process lock, write
    them (0600, atomically) and return them. A refused patch (ValueError, naming the engine) changes nothing."""
    if not isinstance(patch, dict) or set(patch) - {"style", "engines", "preferences"}:
        raise ValueError("Settings take 'style' and 'engines' and 'preferences' only.")
    with _locked():
        return _save(patch)


def _save(patch: dict) -> dict:
    current = _read(strict=True)
    current.pop("problems", None)
    if "style" in patch:
        current["style"] = _style(patch["style"])
    if "preferences" in patch:
        current["preferences"].update(_preferences(patch["preferences"]))
    engines = patch.get("engines", {})
    if not isinstance(engines, dict):
        raise ValueError("'engines' must map an engine to its model and effort.")
    for engine, entry in engines.items():
        _shape(engine, entry)
        stored = current["engines"][engine]
        model = _model(engine, entry["model"]) if "model" in entry else stored["model"]
        if "effort" in entry:
            effort = _effort(engine, model, entry["effort"])
        elif "model" in entry:
            effort = _refit(engine, model, stored["effort"])
        else:
            effort = stored["effort"]
        merged = {**stored, **entry, "model": model, "effort": effort}
        clearing_default = entry == {"model": None, "effort": None}
        if engine == 'copilot' and not clearing_default and any(value is not None for value in merged.values()):
            from ..core.copilot_catalog import catalog
            choices = catalog.choices()
            catalog.card(model or (choices[0]['id'] if choices else None))
        _limits(engine, merged)
        current["engines"][engine] = merged
    _write(current)
    return current


def _damaged(path, why: str, *, strict=False) -> dict:
    if strict:
        raise ValueError(f"Settings cannot be saved: repair or restore the existing settings file first ({why}).")
    return {**copy.deepcopy(DEFAULT), "problems": [
        f"The settings file {path} cannot be used: {why}. Bots uses the defaults; repair or restore the file before saving changes."]}


def _validated(data) -> dict:
    if not isinstance(data, dict):
        raise ValueError("it is not a JSON object")
    if type(data.get("version")) is not int or data.get("version") != VERSION:
        raise ValueError(f"its version is {data.get('version')!r}, not {VERSION}")
    if set(data) - {"version", "style", "engines", "preferences"}:
        raise ValueError("it has an unknown setting")
    out = copy.deepcopy(DEFAULT)
    out["style"] = _style(data.get("style", "clouds"))
    out["preferences"].update(_preferences(data.get("preferences", {})))
    engines = data.get("engines", {})
    if not isinstance(engines, dict):
        raise ValueError("'engines' is not an object")
    problems = []
    for engine, entry in engines.items():
        _shape(engine, entry)
        model = _model(engine, entry.get("model"))
        effort = entry.get("effort")
        if effort is not None and not isinstance(effort, str):
            raise ValueError(f"{LABEL[engine]}: the thinking level {effort!r} is not text")
        if engine == 'copilot' and effort is not None and (not effort or len(effort) > 32
                or any(not (c.isascii() and (c.isalnum() or c in '-_')) for c in effort)):
            raise ValueError('GitHub Copilot: invalid saved thinking level.')
        # Discovery can be offline or change independently of this settings file.
        # Preserve a saved selection; request admission validates it against the
        # current account rather than silently choosing a different effort.
        fitted = effort if engine == 'copilot' else _refit(engine, model, effort)
        if fitted != effort:    # a level the catalog no longer takes is not damage: re-fit this one, keep the rest
            problems.append(f"{LABEL[engine]} does not take the thinking level {effort!r} with {model or 'its default model'}. "
                            f"Bots uses {'the level ' + repr(fitted) if fitted else 'no thinking level'} instead; "
                            "the next change in Settings saves it.")
        out["engines"][engine] = {**ENGINE_DEFAULT, **entry, "model": model, "effort": fitted}
        _limits(engine, out["engines"][engine], live_capabilities=engine != 'copilot')
    if problems:
        out["problems"] = problems
    return out


def _style(value) -> str:
    if value not in STYLES:
        raise ValueError("The pictures style must be clouds or rings.")
    return value


def _shape(engine, entry) -> None:
    if engine not in ENGINE_IDS:
        raise ValueError(f"Bots does not know the engine '{engine}'.")
    if not isinstance(entry, dict) or set(entry) - set(ENGINE_DEFAULT):
        raise ValueError(f"{LABEL[engine]}: an engine's settings are 'model' and 'effort', 'context_window' and 'max_output_tokens' only.")


def _preferences(value) -> dict:
    if not isinstance(value, dict) or set(value) - set(PREFERENCES):
        raise ValueError("Unknown preferences setting.")
    for key, entry in value.items():
        if key == "theme":
            valid = isinstance(entry, str) and entry in ("dark", "light", "system")
        elif key == "accent":
            valid = isinstance(entry, str) and entry in ("gold", "black")
        else:
            valid = type(entry) is bool
        if not valid:
            raise ValueError(f"Invalid preference: {key}.")
    return dict(value)


def limit_capabilities(engine: str, model: str | None = None, *, live_capabilities=True) -> dict:
    """Harness bounds, not advertised model capacity. Codex has no wire output cap."""
    supported, maximum = engine != "codex", 128000
    if engine == "claude":
        from ..core.backends.direct import anthropic_model_card
        if model is None:
            model = direct_model_choices(PROVIDER[engine])[0]["id"]
        try:
            maximum = anthropic_model_card(model)["max_output"]
        except ValueError:
            supported = False
    context_max = 2_000_000
    if engine == 'copilot' and live_capabilities:
        from ..core.copilot_catalog import catalog
        try:
            card = catalog.card(model)
        except ValueError:
            card = None
        if card is not None:
            context_max = min(context_max, card['context_window'])
            maximum = min(maximum, card['max_output'])
    return {"context_min": 4096, "context_max": context_max,
            "output_min": 16, "output_max": maximum, "output_limit_supported": supported}


def _limits(engine: str, entry: dict, *, live_capabilities=True) -> None:
    caps = limit_capabilities(engine, entry.get("model"), live_capabilities=live_capabilities)
    for key, low, high in (("context_window", caps["context_min"], caps["context_max"]),
                           ("max_output_tokens", caps["output_min"], caps["output_max"])):
        value = entry.get(key)
        if value is not None and (type(value) is not int or not low <= value <= high):
            raise ValueError(f"{LABEL[engine]}: {key} must be null or an integer from {low} to {high}.")
    context, output = entry.get("context_window"), entry.get("max_output_tokens")
    if output is not None and not caps["output_limit_supported"]:
        raise ValueError(f"{LABEL[engine]}: this provider/model does not support a requested output token limit.")
    if context is not None and output is not None and output > context - 1024:
        raise ValueError(f"{LABEL[engine]}: output must leave at least 1024 tokens inside the context window.")
    if engine == "claude" and output is not None and entry.get("effort") not in (None, "off"):
        from ..core.backends.direct import anthropic_model_card
        from ..core.effort import for_anthropic
        model = entry.get("model") or direct_model_choices(PROVIDER[engine])[0]["id"]
        if anthropic_model_card(model)["thinking"] == "budget":
            effort = entry["effort"]
            budget = 1024 if effort == "low" else for_anthropic(effort)["thinking_budget_tokens"]
            if output < budget + 1024:
                raise ValueError(f"Claude: output must allow at least {budget + 1024} tokens for the selected thinking level.")


def _unique_object(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate JSON key")
        out[key] = value
    return out


def _nonfinite(value):
    raise ValueError("nonfinite JSON number")


@contextmanager
def _locked():
    path = paths.runner_settings().with_name(".settings.lock")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    try:
        deadline = time.monotonic() + LOCK_TIMEOUT
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("Settings are being saved by another process; retry shortly.") from None
                time.sleep(.01)
        yield
    finally:
        os.close(fd)


def _model(engine: str, model) -> str | None:
    if model is None:
        return None
    if (not isinstance(model, str) or not model.strip() or len(model) > MODEL_MAX
            or any(ord(c) < 32 or ord(c) == 127 for c in model)):
        raise ValueError(f"{LABEL[engine]}: the model id must be plain text of up to {MODEL_MAX} characters.")
    return model


def _allowed(engine: str, model: str | None) -> tuple[str, ...]:
    """The levels the model takes: the catalog's list when it knows the model, else the five."""
    choices = direct_model_choices(PROVIDER[engine])
    if engine == 'copilot' and model is None and choices:
        model = choices[0]['id']
    known = next((c for c in choices if c["id"] == model), None)
    if engine == 'copilot' and known is None:
        return ()
    return LEVELS if known is None else tuple(known["efforts"])


def _effort(engine: str, model: str | None, effort) -> str | None:
    """None, or a level the model takes (`_allowed`); anything else is refused."""
    if effort is None:
        return None
    allowed = _allowed(engine, model)
    if not isinstance(effort, str) or effort not in allowed:
        options = ", ".join(allowed) if allowed else "none, this model has no thinking level"
        raise ValueError(f"{LABEL[engine]} does not take the thinking level {effort!r} with {model or 'its default model'}. "
                         f"Options: {options}.")
    return effort


def _refit(engine: str, model: str | None, effort: str | None) -> str | None:
    """The stored level when the model takes it (`_allowed`: the catalog's list, or any of the five when the catalog does
    not know the model); else the nearest level at or below it in LEVELS order; else the model's first level; else None."""
    if effort is None:
        return None
    allowed = _allowed(engine, model)
    if effort in allowed:
        return effort
    rank = LEVELS.index(effort) if effort in LEVELS else len(LEVELS)
    below = [level for level in LEVELS[:rank + 1] if level in allowed]
    return below[-1] if below else (allowed[0] if allowed else None)


def _write(data: dict) -> None:
    path = paths.runner_settings()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".settings-", suffix=".json")   # 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        try:
            os.unlink(temp)
        except FileNotFoundError:
            pass
