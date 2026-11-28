"""The boot picker: choose an engine before Dream wakes.

Replaces the old forced-MachX flow. Bare ``dream`` lands here: pick Claude,
ChatGPT, Grok or Gemini through its installed CLI, or a local GGUF (MachX).
A provider row can be chosen when its CLI is installed (DREAM-246: found by
``core.cli_discovery``, the lookup the spawning code uses). Whether that CLI is
signed in is not checked here and is never claimed.
"""

from __future__ import annotations

import os
import shutil  # noqa: F401  (kept as a module attribute: tests replace shutil.which through it)
from dataclasses import dataclass, replace
from pathlib import Path

from rich import box as rbox
from rich.console import Console
from rich.table import Table

from ..local import machx
from ..local.launcher import (
    _ask,
    _pick_workspace,
    _run_harness,
    render_model_table,
    serve_and_run,
)
from ..local.models import scan_models
from .render import Renderer


@dataclass
class ProviderRow:
    key: str        # anthropic | codex | grok | antigravity
    label: str      # display name
    status: str     # "installed" | "installed · model <name>" | "not installed"
    ready: bool     # selectable: the CLI is installed. Never a claim of being signed in.
    note: str       # "sign-in not checked" | "install first" | ""


def _cli_installed(name: str) -> bool:
    """Installed, by the lookup the spawning code uses (DREAM-246). Says nothing about sign-in."""
    # Imported here, as this module does for core.moe, so loading the picker loads no more than before.
    from ..core.cli_discovery import find_cli
    return find_cli(name) is not None


def _cli_row(key: str, label: str, cmd: str, detail: str | None = None) -> ProviderRow:
    if _cli_installed(cmd):
        return ProviderRow(key, label, f"installed · {detail}" if detail else "installed", True,
                           "sign-in not checked")
    return ProviderRow(key, label, "not installed", False, "install first")


def _codex_model() -> str | None:
    """Best-effort: the model codex is configured to use, from ~/.codex/config.toml."""
    cfg = Path.home() / ".codex" / "config.toml"
    try:
        for line in cfg.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if s.startswith("model") and "=" in s:
                return s.split("=", 1)[1].strip().strip('"').strip("'")
    except Exception:
        pass
    return None


def detect_providers() -> list[ProviderRow]:
    """The frontier-provider rows with their install status.

    ``ready`` means the CLI is installed and so can be chosen; it does not mean signed
    in. Sign-in is never checked here: no credential file is looked at (a keyring
    sign-in leaves none), so every installed row says so instead of guessing."""
    rows: list[ProviderRow] = [_cli_row("anthropic", "Claude", "claude")]

    # The configured model is a best-effort display detail only; it decides nothing.
    model = _codex_model() if _cli_installed("codex") else None
    rows.append(_cli_row("codex", "ChatGPT", "codex", f"model {model}" if model else None))
    rows.append(_cli_row("grok", "Grok", "grok"))
    rows.append(_cli_row("antigravity", "Gemini · Antigravity", "agy"))

    return rows


def render_picker(console: Console, providers: list[ProviderRow], models: list) -> None:
    """The provider table (numbered 1..N), then the local-model table numbered
    straight after it, so one number space spans both."""
    table = Table(
        box=rbox.ROUNDED, border_style="grey37", header_style="bold #22d3ee",
        title="choose your engine", title_style="dim", padding=(0, 1),
    )
    table.add_column("#", justify="right", style="bold #8b5cf6")
    table.add_column("provider")
    table.add_column("status", style="dim")
    for i, p in enumerate(providers, 1):
        label = p.label if p.ready else f"[dim]{p.label}[/dim]"
        status = p.status if not p.note else f"{p.status}  · {p.note}"
        table.add_row(str(i), label, status)
    console.print(table)
    if models:
        render_model_table(console, models, start=len(providers) + 1)
    else:
        console.print("[dim]  (no local GGUF models found — set DREAM_MODELS_DIRS)[/dim]")


async def run_picker(*, consolidate_on_exit: bool = True, keep_hot: bool = False) -> None:
    """Show the picker and launch the chosen engine. Loops on invalid / not-yet-ready
    choices instead of exiting."""
    console = Console()
    r = Renderer(console)
    r.show_logo()

    providers = detect_providers()
    models: list = []
    if machx.available():
        try:
            models = scan_models()
        except Exception:
            models = []

    render_picker(console, providers, models)

    while True:
        sel = await _ask("choose # (or blank to quit) · ")
        if not sel:
            r.system("nothing chosen — goodnight. 🌙")
            return
        if not sel.isdigit():
            r.error(f"enter a number 1–{len(providers) + len(models)}")
            continue
        n = int(sel)

        if 1 <= n <= len(providers):
            p = providers[n - 1]
            if not p.ready:
                r.system(
                    f"{p.label} can't be chosen yet: {p.status}"
                    f"{' — ' + p.note if p.note else ''}. Pick an installed provider or a local model."
                )
                continue
            # An installed frontier engine. Sign-in was not checked; the engine reports it.
            await _run_harness(
                r, provider=p.key, model=None,
                consolidate_on_exit=consolidate_on_exit, keep_hot=keep_hot,
            )
            return

        midx = n - len(providers) - 1
        if 0 <= midx < len(models):
            m = models[midx]
            await serve_and_run(
                console, r, m.name, m.path,
                consolidate_on_exit=consolidate_on_exit, keep_hot=keep_hot,
            )
            return

        r.error(f"pick a listed number (1–{len(providers) + len(models)})")
