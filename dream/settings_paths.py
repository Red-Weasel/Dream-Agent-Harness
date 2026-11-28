"""Resolve optional settings overrides without import-time I/O or fallback on errors."""
from __future__ import annotations

import os
from pathlib import Path


class SettingsPathError(ValueError):
    """An explicitly selected settings path cannot safely be used."""


def configured_path(name: str, default: str | Path) -> Path:
    # Keep unresolved ~user visible for diagnostics. Never treat it as a usable
    # relative path: each storage boundary calls require_resolved_path first.
    return Path(os.path.expanduser(os.environ.get(name) or str(default)))


def require_resolved_path(path: str | Path, name: str) -> Path:
    try:
        return Path(path).expanduser()
    except RuntimeError:
        raise SettingsPathError(
            f"{name}: home directory could not be resolved. Set {name} to an absolute "
            f"path or a valid home path. Unset {name} to use its default; no settings were read or changed."
        ) from None


def describe_path(path: str | Path, name: str) -> str:
    try:
        return str(require_resolved_path(path, name))
    except SettingsPathError as exc:
        return str(exc)
