"""Multi-drive GGUF and supported directory-checkpoint scanner with volume tags.

Extends ``machx.list_models``'s single-directory scan across every place a model
might live on this machine — the machx dirs, ``~/.seal/models``, and any mounted
volume under ``/media/<user>`` or ``/mnt`` — and tags each hit with the volume it
came from so the launcher/picker can show *where* a model lives (nvme vs. a USB
stick vs. a mounted disk). ``machx.list_models`` delegates here.
"""

from __future__ import annotations

import getpass
import glob
import json
import os
import re
import struct
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from . import machx

# GGUFs smaller than this are tokenizer/vocab shards, not weights — skip them.
MIN_SIZE_GB = 0.1

# Rented-model cache used by the `seal` tooling; a common off-machx location.
SEAL_MODELS_DIR = Path.home() / ".seal" / "models"


@dataclass(frozen=True)
class LocalModel:
    """A discoverable GGUF file or supported checkpoint directory."""

    name: str      # p.stem
    path: Path
    size_gb: float
    volume: str    # "nvme" | "usb" | "home" | mounted-volume slug


def _slug(label: str) -> str:
    """A tidy lowercase tag from a raw volume/mount label."""
    return "-".join(label.strip().lower().split()) or "disk"


def volume_for(path: Path | str) -> str:
    """Best-effort volume tag for a model path. Total — never raises.

    ``/media/<user>/<LABEL>/…`` → ``usb`` when LABEL mentions USB, else the label
    slug; ``/mnt/<x>/…`` → ``<x>`` slug; anything under ``/home`` → ``home``;
    everything else (root device) → ``nvme``.
    """
    try:
        parts = Path(path).parts
        if len(parts) >= 4 and parts[1] == "media":
            label = parts[3]
            return "usb" if "usb" in label.lower() else _slug(label)
        if len(parts) >= 3 and parts[1] == "mnt":
            return _slug(parts[2])
        if len(parts) >= 2 and parts[1] == "home":
            return "home"
    except Exception:
        return "nvme"
    return "nvme"


def _mounted_volume_roots() -> list[Path]:
    """Every mounted volume under ``/media/<user>`` and ``/mnt``. Never raises."""
    roots: list[Path] = []
    try:
        user = getpass.getuser()
    except Exception:
        user = os.environ.get("USER", "")
    bases = [Path("/mnt")]
    if user:
        bases.insert(0, Path("/media") / user)
    for base in bases:
        try:
            if not base.is_dir():
                continue
            for child in base.iterdir():
                try:
                    if child.is_dir():
                        roots.append(child)
                except OSError:
                    continue
        except OSError:
            continue
    return roots


def _base_roots() -> list[Path]:
    """The default set of directories to scan for GGUFs (before ``extra_roots``)."""
    roots: list[Path] = list(machx._MODEL_DIRS)
    roots.append(SEAL_MODELS_DIR)
    roots.extend(_mounted_volume_roots())
    env = os.environ.get("DREAM_MODELS_DIRS")
    if env:
        roots.extend(Path(p).expanduser() for p in env.split(":") if p.strip())
    return roots


# Bound explicit model-root scans by depth and elapsed time so a large or slow
# directory tree cannot keep the picker waiting indefinitely.
_SCAN_MAX_DEPTH = int(os.environ.get("DREAM_SCAN_MAX_DEPTH", "5"))
_SCAN_BUDGET_S = float(os.environ.get("DREAM_SCAN_BUDGET_S", "4"))
# Mounted volumes are speculative roots. Inspect their top-level names first,
# then search likely model-library directories within a separate bounded scope.
_MODEL_DIR_HINTS = ("model", "gguf", "llm", "weight", "checkpoint", "ollama", "hf")
# Depth INSIDE a directory that already announced itself as a model library.
_VOLUME_MAX_DEPTH = int(os.environ.get("DREAM_VOLUME_SCAN_DEPTH", "6"))
_VOLUME_BUDGET_S = float(os.environ.get("DREAM_VOLUME_SCAN_BUDGET_S", "6"))
# A volume with no obviously-named library still gets a glance, but a shallow one.
_VOLUME_FALLBACK_DEPTH = 2
_VOLUME_FALLBACK_BUDGET_S = 1.0
# Hard ceiling on a whole volume, enforced by abandoning the thread. The
# per-walk budgets cannot bound a syscall that is itself blocked on I/O.
_VOLUME_WALL_CLOCK_S = float(os.environ.get("DREAM_VOLUME_WALL_CLOCK_S", "8"))
_SCAN_SKIP_DIRS = {
    ".git", ".cache", "node_modules", "__pycache__", ".Trash-1000",
    "$RECYCLE.BIN", "System Volume Information", ".snapshots",
}
# DREAM-749: what a training run keeps beside its new model until it finishes. `.writing` holds the model's config and
# index with its weights still being written, so it would otherwise pass for a complete model.
_UNFINISHED_DIR_SUFFIXES = (".writing", ".work")


def _looks_like_models(name: str) -> bool:
    return any(h in name.lower() for h in _MODEL_DIR_HINTS)


def _volume_ggufs(vol: Path) -> list[Path]:
    """GGUFs on a mounted volume, found by NAME rather than by walking it.

    Runs on a daemon thread with a hard join timeout. The in-loop deadline in
    _find_ggufs cannot help when a single readdir blocks: the syscall itself
    stalls and the deadline is only checked between directories.
    A removable disk is never worth hanging the picker for, so if it does not
    answer in time we abandon it — the thread is read-only and dies with the
    process.
    """
    out: list[Path] = []
    worker = threading.Thread(target=lambda: out.extend(_volume_ggufs_blocking(vol)),
                              daemon=True)
    worker.start()
    worker.join(_VOLUME_WALL_CLOCK_S)
    if worker.is_alive():
        return []  # busy or sleeping disk; the internal roots still scanned fine
    return out


def _volume_ggufs_blocking(vol: Path) -> list[Path]:
    try:
        children = [c for c in vol.iterdir() if c.is_dir()]
    except OSError:
        return []
    libraries = [c for c in children if _looks_like_models(c.name)]
    found: list[Path] = []
    for lib in libraries:
        found.extend(_find_ggufs(lib, max_depth=_VOLUME_MAX_DEPTH,
                                 budget_s=_VOLUME_BUDGET_S))
    # Weights sitting loose at the top, or a drive that names its library
    # something unguessable: one shallow look so an odd layout isn't invisible.
    found.extend(_find_ggufs(vol, max_depth=_VOLUME_FALLBACK_DEPTH,
                             budget_s=_VOLUME_FALLBACK_BUDGET_S))
    # The library pass and the shallow fallback overlap near the top of the
    # drive; dedupe here rather than leaning on the caller to do it.
    return list(dict.fromkeys(found))


def _find_ggufs(
    root: Path, *, max_depth: int = _SCAN_MAX_DEPTH, budget_s: float = _SCAN_BUDGET_S
) -> list[Path]:
    """Bounded GGUF and directory-checkpoint candidates; no tensor reads."""
    found: list[Path] = []
    deadline = time.monotonic() + budget_s
    root_depth = len(root.parts)
    for dirpath, dirnames, filenames in os.walk(root, onerror=lambda _e: None):
        if time.monotonic() > deadline:
            break
        here = Path(dirpath)
        if len(here.parts) - root_depth >= max_depth:
            dirnames[:] = []  # deep enough; don't descend further
        else:
            dirnames[:] = [d for d in dirnames
                           if d not in _SCAN_SKIP_DIRS and not d.startswith(".")
                           and not d.endswith(_UNFINISHED_DIR_SUFFIXES)]
        found.extend(here / f for f in filenames if f.endswith(".gguf"))
        if "config.json" in filenames and "model.safetensors.index.json" in filenames:
            found.append(here)
    return found


# MachX's safetensors-directory checkpoints: one resident two-card runtime each, host-RAM streaming (engine:
# Engine::ds41_dir / Engine::mimo26_dir); parallel = 1 unless the architecture serves lanes (below).
DIRECTORY_ARCHITECTURES = ("deepseek_v41", "mimo_v2")
# DREAM-749: safetensors folders the engine loads whole (its memory planner says "resident"), so the streaming rules
# that key on DIRECTORY_ARCHITECTURES do not apply to them. They are listed and picked like any other model.
RESIDENT_DIRECTORY_ARCHITECTURES = ("inkling2_loop",)
# DREAM-151: the architectures whose engine serves requests in lanes (engine P4 B4: MiMo-V2.6; DREAM-154: P4 B6b,
# DeepSeek-V4.1, on two cards); their own `parallel` and sub-agent context (slot_ctx) are the load screen's.
# `ie capabilities` cannot tell: it lists "parallel" among the load controls of every architecture. DREAM-207: since
# engine v0.2.0 (kMaxParallel 16) Qwen3.8-Flash (qwen4exp), the 35B-A3B class (qwen35moe) and the 27B (qwen35) serve
# lanes too, with row batching, with their own rails in local/settings.engine_lanes (their lanes need two cards;
# IE_P2P on qwen4exp; --spec and the 65,536-token slot default on the 27B; int8_kv on every lanes model). GLM-5.3 and
# DeepSeek-V4-Flash run --parallel as turns and are not in the table: their own `parallel` (1-16,
# local/settings.CONTROLS) reaches the command as before.
# DREAM-778 (2026-11-27, the engine session): Inkling 2 Mini (inkling2_loop) serves lanes too since DREAM-771/772
# -- a full-context main lane and sub-agent lanes sized by --slot-ctx -- so it is a lanes model here. It stays out
# of DIRECTORY_ARCHITECTURES (resident, not streamed).
LANE_ARCHITECTURES = ("mimo_v2", "deepseek_v41", "qwen4exp", "qwen35moe", "qwen35", "inkling2_loop")
# How Dream names them to the owner: the refusals and notes at launch, the lists in the help and the docs.
LANE_MODEL_NAMES = {"mimo_v2": "MiMo-V2.6", "deepseek_v41": "DeepSeek-V4.1", "qwen4exp": "Qwen3.8-Flash",
                    "qwen35moe": "the 35B-A3B class", "qwen35": "Qwen3.8-27B", "inkling2_loop": "Inkling 2 Mini"}
LANE_MODELS_LISTED = ", ".join(list(LANE_MODEL_NAMES.values())[:-1]) + " and " + list(LANE_MODEL_NAMES.values())[-1]
# DREAM-154: of those, the ones whose engine also takes images at --parallel > 1 (V4.1: an image prompt prefills in a
# serial turn while the other lanes wait, B6b). MiMo-V2.6 takes images at --parallel 1 only (B4), and a model Dream
# cannot name on lanes is treated like it (core/profiles._own_vision).
# DREAM-438 (2026-11-14): Qwen3.8-Flash-Next (`qwen4exp`) has served images on every lane since engine v0.2.33
# ("images on all 4 request lanes" in its load log); Dream had kept them off on its lanes.
# DREAM-771 (2026-11-26, the engine session; the owner: [feedback]): Inkling 2 Mini encodes
# images on card 0 for any lane; its load at --parallel 6 reports /props vision.ready true.
LANE_IMAGE_ARCHITECTURES = ("deepseek_v41", "qwen4exp", "inkling2_loop")


def read_checkpoint_json(path: Path) -> dict:
    """Bound config/index reads without opening any tensor files."""
    with path.open("rb") as stream:
        raw = stream.read(32 * 1024 * 1024 + 1)
    if len(raw) > 32 * 1024 * 1024:
        raise ValueError("Checkpoint metadata exceeds read budget")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("Checkpoint metadata must be an object")
    return value


def directory_model_files(path: Path) -> list[Path]:
    """Validate the directory format supported by MachX and its complete shard set."""
    config_path = path / "config.json"
    if read_checkpoint_json(config_path).get("model_type") not in DIRECTORY_ARCHITECTURES + RESIDENT_DIRECTORY_ARCHITECTURES:
        raise ValueError("Unsupported directory checkpoint architecture")
    index_path = path / "model.safetensors.index.json"
    weights = read_checkpoint_json(index_path).get("weight_map")
    if not isinstance(weights, dict) or not weights:
        raise ValueError("Checkpoint index has no weight map")
    names = set()
    for name in weights.values():
        if (not isinstance(name, str) or Path(name).name != name
                or not name.endswith(".safetensors")):
            raise ValueError("Invalid checkpoint shard filename")
        names.add(name)
    if len(names) > 4096:
        raise ValueError("Checkpoint shard count exceeds budget")
    shards = [path / name for name in sorted(names)]
    if any(not p.is_file() or p.stat().st_size == 0 for p in shards):
        raise ValueError("Checkpoint shards are missing or empty")
    # Include tokenizer/config and engine-prepared banks in saved-model identity.
    auxiliary = sorted(p for p in path.iterdir()
                       if p.is_file() and p.suffix in {".json", ".ieslot", ".i32"}
                       and p not in (config_path, index_path))
    return [config_path, index_path, *shards, *auxiliary]


# "…-00002-of-00005" — the llama.cpp split-GGUF suffix. A split model is loaded
# by pointing at part 1; the loader reads its index and pulls in the siblings.
_SHARD_RE = re.compile(r"-(\d{5})-of-(\d{5})$")

# Presentation only. These values never replace the path passed to the engine.
_QUANT_RE = re.compile(r"(?i)(?<![a-z0-9])((?:UD-)?(?:IQ\d[_A-Z0-9]*|Q\d[_A-Z0-9]*|BF16|F16|F32|FP16|FP32|MXFP4))(?![a-z0-9])")
_GENERIC_NAMES = {'model', 'models', 'weights', 'gguf', 'ggufs', 'checkpoint', 'checkpoints',
                  'ours', 'source model', 'base model', 'model merged', 'merged'}


def _readable(value: str) -> str:
    return re.sub(r'\s+', ' ', re.sub(r'[_-]+', ' ', value)).strip()


def _identity_name(value: str) -> str:
    """Remove packaging tokens while keeping publisher/model/version words."""
    value = re.sub(r'(?i)(?:[-_. ](?:gguf|safetensors))$', '', value)
    return _readable(_QUANT_RE.sub('', _SHARD_RE.sub('', value))).strip(' .')


def model_details(path: Path | str, *, shard_count: int = 1, metadata=None) -> dict:
    """Bounded header/config identity for presentation; no engine or tensor reads.

    Header names can be generic ('Ours') or just a quantization. In that case a
    descriptive filename, then nearest descriptive parent supplies the identity.
    Duplicated names retain distinct paths; callers must never key on this name.
    """
    from .model_defaults import read_metadata
    path = Path(path)
    is_directory = path.is_dir()
    if metadata is None:
        try:
            metadata = read_metadata(path, include_template=False)
        except (OSError, ValueError, struct.error):
            metadata = {}
    raw = _SHARD_RE.sub('', path.name if is_directory else path.stem)
    header_name = metadata.get('general.name')
    # Preserve explicit derivative names: exporters often retain a base model's
    # general.name. Header identity fills in anonymous packaging filenames.
    candidates = [(raw, 'Filename and folder'),
                  (header_name, 'Checkpoint config' if is_directory else 'GGUF header')]
    for parent in list(path.parents)[:3]:
        if parent.name.casefold() in {'models', 'llm models', 'gguf', 'ggufs', 'checkpoints', 'home', 'mnt', 'media'}:
            break
        candidates.append((parent.name, 'Filename and folder'))
    name, source = 'Unidentified model', 'Filename and folder'
    for candidate, origin in candidates:
        if not isinstance(candidate, str):
            continue
        clean = _identity_name(candidate)
        if clean and clean.casefold() not in _GENERIC_NAMES and not clean.isdigit():
            name, source = clean, origin
            break
    quants = _QUANT_RE.findall(raw)
    if not quants and isinstance(header_name, str):
        quants = _QUANT_RE.findall(header_name)
    quantization = ' / '.join(dict.fromkeys(q.upper() for q in quants)) or None
    match = re.search(r'(?i)(?<![a-z0-9])(\d+(?:\.\d+)?B(?:[-_ ]A\d+(?:\.\d+)?B)?)(?![a-z0-9])', f'{raw} {name}')
    parameter = match.group(1).upper().replace('_', '-').replace(' ', '-') if match else metadata.get('general.size_label')
    if not isinstance(parameter, str) or not parameter.strip():
        parameter = None
    variants = list(dict.fromkeys(re.findall(r'(?i)\b(?:abliterated|uncensored|distill|instruct|thinking|preview)\b', raw.replace('_', '-'))))
    variant = metadata.get('general.finetune')
    if not isinstance(variant, str) or not variant.strip():
        variant = ' · '.join(word.title() for word in variants) or None
    # Preserve a filename's explicitly named derivative even with a base header.
    for word in variants:
        if word.casefold() not in name.casefold():
            name += ' ' + word.title()
        else:
            name = re.sub(r'\b' + re.escape(word) + r'\b', word.title(), name, flags=re.IGNORECASE)
    architecture = metadata.get('general.architecture')
    limit = metadata.get(f'{architecture}.context_length')
    limit = limit if type(limit) is int and limit >= 9 else None
    low = raw.lower()
    auxiliary = ('projector' if re.search(r'(?:^|[-_ .])mmproj(?:$|[-_ .])', low)
                 or architecture == 'clip' else
                 'draft' if re.search(r'^mtp(?:$|[-_ .])|(?:^|[-_ .])mtp[-_ .]head(?:$|[-_ .])', low) else None)
    return dict(display_name=name, family=name.split()[0] if name != 'Unidentified model' else None,
                version=metadata.get('general.version'), parameter_size=parameter,
                variant=variant, format='Safetensors' if is_directory else 'GGUF',
                quantization=quantization, architecture=architecture,
                location=volume_for(path), directory=str(path if is_directory else path.parent),
                filename=path.name, shard_count=shard_count, auxiliary_kind=auxiliary,
                metadata_source=source, header_name=header_name, context_limit=limit,
                context_source=('Checkpoint config' if is_directory else 'GGUF header') if limit else None,
                # Architecture support alone cannot prove this file serves images.
                vision=None)


def inspect_model(path: Path | str) -> tuple[LocalModel, dict]:
    """Validate an explicitly picked local file/folder and its complete shard set."""
    selected = Path(path).expanduser().absolute()
    path = selected.resolve(strict=True)
    if path.is_dir():
        files = directory_model_files(path)
        weights = [p for p in files if p.suffix == '.safetensors']
        count, size = len(weights), sum(p.stat().st_size for p in weights) / 1e9
    else:
        if not path.is_file() or selected.suffix.lower() != '.gguf':
            raise ValueError('Choose a GGUF model file or a supported Safetensors model folder.')
        match = _SHARD_RE.search(selected.stem)
        count = int(match.group(2)) if match else 1
        if count < 1 or count > 4096:
            raise ValueError('Model shard count exceeds the supported limit.')
        if match and not 1 <= int(match.group(1)) <= count:
            raise ValueError('Model shard index is outside the declared shard count.')
        if match:
            if selected.suffix != '.gguf':
                raise ValueError('Split GGUF filenames must use the .gguf extension.')
            base = _SHARD_RE.sub('', selected.stem)
            weights = [selected.with_name(f'{base}-{index:05d}-of-{count:05d}{selected.suffix}')
                       for index in range(1, count + 1)]
            selected = weights[0]
            path = selected.resolve()
            sibling_counts = {_SHARD_RE.search(p.stem).group(2) for p in selected.parent.glob(f'{glob.escape(base)}-*-of-*{glob.escape(selected.suffix)}')
                              if _SHARD_RE.search(p.stem) and _SHARD_RE.sub('', p.stem) == base}
            if sibling_counts != {f'{count:05d}'}:
                raise ValueError('Model shards disagree about the complete shard count.')
        else:
            weights = [path]
        if any(not p.is_file() or p.stat().st_size == 0 for p in weights):
            raise ValueError('Model shards are missing or empty. Select a complete model.')
        if match and (path.name != selected.name or
                      any(p.resolve() != (path.parent / p.name).resolve() for p in weights)):
            raise ValueError('Split GGUF links do not preserve named sibling shards. Choose a regular named shard set.')
        size = sum(p.stat().st_size for p in weights) / 1e9
    from .model_defaults import read_metadata
    metadata = read_metadata(path, include_template=False)
    details = model_details(selected, shard_count=count, metadata=metadata)
    details['selected_path'] = str(selected)
    if details['auxiliary_kind']:
        raise ValueError('This is an auxiliary projector or draft file. Choose the main model instead.')
    item = LocalModel(name=details['display_name'], path=path, size_gb=size, volume=volume_for(path))
    return item, details


def _group_shards(sized: list[tuple[Path, float]]) -> list[tuple[Path, float, int]]:
    """Collapse split GGUFs into one entry each: (part-1 path, total size, parts).

    Keyed by directory + base name, so two quantisations of the same model in
    sibling directories stay separate. A file with no shard suffix passes
    through untouched.
    """
    groups: dict[tuple[Path, str], list[tuple[int, Path, float]]] = {}
    singles: list[tuple[Path, float, int]] = []
    for path, size in sized:
        m = _SHARD_RE.search(path.stem)
        if not m:
            singles.append((path, size, 1))
            continue
        base = _SHARD_RE.sub("", path.stem)
        groups.setdefault((path.parent, base), []).append((int(m.group(1)), path, size))

    out = list(singles)
    for parts in groups.values():
        parts.sort()
        first = parts[0][1]  # lowest index present — normally 00001
        out.append((first, sum(p[2] for p in parts), len(parts)))
    return out


def scan_models(
    extra_roots: list[Path] | None = None,
    *,
    min_size_gb: float = MIN_SIZE_GB,
) -> list[LocalModel]:
    """GGUF files and supported directory checkpoints, deduped and volume-tagged.

    Filters match ``machx.list_models``: skip files under ``min_size_gb`` and any
    name containing "vocab", dedup by ``Path.resolve()``, and tolerate broken
    symlinks / unreadable files.
    """
    roots = _base_roots()
    if extra_roots:
        roots.extend(extra_roots)
    speculative = {p.resolve() for p in _mounted_volume_roots()}

    seen: set[Path] = set()
    out: list[LocalModel] = []
    for d in roots:
        try:
            if not d.exists():
                continue
            if d.resolve() in speculative:
                candidates = sorted(_volume_ggufs(d))
            else:
                candidates = sorted(_find_ggufs(d))
        except OSError:
            continue
        sized: list[tuple[Path, float]] = []
        for p in candidates:
            try:
                rp = p.resolve()
                if rp in seen:
                    continue
                if p.is_dir():
                    files = directory_model_files(p)
                    size = sum(f.stat().st_size for f in files
                               if f.suffix == ".safetensors") / 1e9
                    seen.add(rp)
                    if size >= min_size_gb:
                        out.append(LocalModel(name=f"{p.name} · Safetensors", path=p,
                                              size_gb=size, volume=volume_for(p)))
                    continue
                if not p.is_file():
                    continue
                size = p.stat().st_size / 1e9
            except (OSError, ValueError):
                continue  # broken symlink / unreadable
            if "vocab" in p.name.lower():
                continue
            seen.add(rp)
            sized.append((p, size))
        # Group split GGUFs BEFORE the size filter: shard 1 of a split model is
        # tiny (it carries the index, not weights), so filtering per-file dropped
        # exactly the file the loader must be pointed at, and listed the useless
        # remainder as N separate "models".
        for path, size, count in _group_shards(sized):
            if size < min_size_gb:
                continue
            name = _SHARD_RE.sub("", path.stem)
            if count > 1:
                name = f"{name}  ({count} parts)"
            out.append(LocalModel(name=name, path=path, size_gb=size,
                                  volume=volume_for(path)))
    return out
