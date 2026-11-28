"""Per-bot state owned by the single host's asyncio loop.

The historical module name is retained for import compatibility. No child process,
terminal, server address or discovery file is part of a bot runtime.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any


@dataclass
class BotRuntime:
    bot_id: str
    engine: str
    instance: Any = None
    state: str = "stopped"
    error: str = ""
    failure_kind: str = "unknown"
    error_turn: str = ""  # Only a matching reviewed turn may acknowledge this error.
    generation: int = 0
    queue: list[dict] = field(default_factory=list)
    task: asyncio.Task | None = None
    turn: asyncio.Task | None = None
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    ready: asyncio.Future | None = None
    turn_active: bool = False
    current: dict | None = None
    last_activity: float = 0.0
    approvals: dict[str, asyncio.Future] = field(default_factory=dict)
    questions: dict[str, asyncio.Future] = field(default_factory=dict)
    always: set[str] = field(default_factory=set)
    paused: bool = False
    reload: bool = False

    @property
    def alive(self) -> bool:
        return self.task is not None and not self.task.done()


BotProcess = BotRuntime  # compatibility for integrations referring to runtime records
