"""Gemini through Google's own Antigravity program (`agy`), and nothing else (DREAM-833).

Dream used to send Gemini requests itself, to Antigravity's consumer service, with the user's Antigravity
subscription sign-in and the Antigravity app's client identity (transports/antigravity.py). Google's terms allow
that sign-in in Google's own clients only, and Google disables the service on accounts used otherwise. Decided
2026-12-02: Gemini is the one model that runs through its own program, and nothing looks different.

So every Gemini request Dream makes now starts `agy`, which signs in and talks to Google itself:

- a conversation is a `CliAgentBackend` on `AntigravityAdapter` (core/engine.py), as it was before the shared
  sign-in existed;
- a single question with no tools (Sandman's advice and checks, one-off completions) is one headless `agy` turn in
  an empty folder, in plan mode and its sandbox, answered here in the shape the callers already read;
- the model list is what `agy models` prints.

Dream no longer reads the Google sign-in at all on these paths. A request that needs Dream to run the tools itself
(a Bot) cannot be served this way and is refused in plain words.
"""
from __future__ import annotations

import asyncio
import json
import re
import tempfile
import time
from contextlib import asynccontextmanager
from typing import Any

import httpx

from ...cli_discovery import locate_command
from ...frontier_runtime import generation_timeout

PROGRAM = "agy"
_MODEL_LINE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9_.:-]{0,127})\t(.{1,200})$")
_LIST_TIMEOUT_S = 30.0
_LIST_AGE_S = 600.0
_listed: tuple[float, list[tuple[str, str]]] | None = None
_list_lock = asyncio.Lock()

ONLY_TEXT = ("Answer in words only. Do not run commands, edit files or use any tool: everything you need is in this "
             "message.")


class NotInstalled(RuntimeError):
    """Google's Antigravity program is not on this computer."""


def installed() -> str | None:
    """The path of Google's program, or None. Nothing is started."""
    return locate_command(PROGRAM)


def parse_models(text: str) -> list[tuple[str, str]]:
    """`agy models` prints one `id<TAB>label` per model (read 2026-12-02, version 1.5.22). Anything else on a line,
    and a repeated id, is left out."""
    found, seen = [], set()
    for line in text.splitlines():
        match = _MODEL_LINE.match(line.rstrip("\r"))
        if match and match.group(1) not in seen and match.group(2).isprintable():
            seen.add(match.group(1))
            found.append((match.group(1), match.group(2).strip()))
    return found


async def listed_models(*, force: bool = False) -> list[tuple[str, str]]:
    """The models Google's program says this account has, kept for ten minutes. Raises NotInstalled without the
    program; an empty list when it printed none."""
    global _listed
    async with _list_lock:
        if not force and _listed is not None and time.monotonic() - _listed[0] < _LIST_AGE_S:
            return list(_listed[1])
        program = installed()
        if program is None:
            raise NotInstalled("Google's Antigravity program (agy) is not installed.")
        with tempfile.TemporaryDirectory(prefix="dream-agy-") as folder:
            child = await asyncio.create_subprocess_exec(
                program, "models", cwd=folder, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            try:
                out, _ = await asyncio.wait_for(child.communicate(), _LIST_TIMEOUT_S)
            except BaseException:
                if child.returncode is None:
                    child.kill()
                    await child.wait()
                raise
        models = parse_models(out[:262144].decode("utf-8", "replace")) if child.returncode == 0 else []
        if models:
            _listed = (time.monotonic(), models)
        return models


def _words(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(part.get("text", "") for part in content
                         if isinstance(part, dict) and isinstance(part.get("text"), str))
    return ""


def prompt_of(payload: dict) -> str:
    """One message for the program from a chat request: the instructions, then the conversation in order."""
    parts = [ONLY_TEXT]
    for message in payload.get("messages") or []:
        if not isinstance(message, dict):
            continue
        text = _words(message.get("content")).strip()
        if not text:
            continue
        role = message.get("role")
        parts.append(text if role in ("system", "developer", "user") else f"[Earlier reply]\n{text}")
    return "\n\n".join(parts)


class AntigravityCliTransport:
    """The `open` / `post` / `aclose` surface Dream's one-off callers use, served by one `agy` turn."""
    api = "google-antigravity-cli"

    def __init__(self, *, model: str, timeout: httpx.Timeout | None = None, backend_factory=None):
        self.model = model
        self.timeout = timeout if timeout is not None else generation_timeout()
        self.opened = False
        self._backend_factory = backend_factory
        self._running = None

    async def open(self) -> None:
        if self._backend_factory is None and installed() is None:
            raise NotInstalled("Google's Antigravity program (agy) is not installed.")
        self.opened = True

    def _backend(self, folder: str, model: str):
        if self._backend_factory is not None:
            return self._backend_factory(folder, model)
        from ..antigravity_adapter import AntigravityAdapter
        from ..cli_agent import CliAgentBackend
        return CliAgentBackend(AntigravityAdapter(), system_prompt="", cwd=folder, model=model,
                               sandbox_getter=lambda: "read-only", mcp_config=None)

    async def post(self, payload: dict) -> httpx.Response:
        """One question, one answer, as a chat-completions response. A program that could not answer is a 502 with
        its plain reason; nothing of the account is in either."""
        if payload.get("tools"):
            return httpx.Response(400, json={"error": {"code": "needs_dream_tools", "message": self.REFUSAL}})
        if not self.opened:
            await self.open()
        model = str(payload.get("model") or self.model)
        text, usage, failure = [], None, None
        with tempfile.TemporaryDirectory(prefix="dream-agy-") as folder:
            backend = self._backend(folder, model)
            self._running = backend
            try:
                await backend.connect()
                effort = payload.get("reasoning_effort")
                if effort and hasattr(backend, "set_effort"):
                    try:
                        backend.set_effort(effort)
                    except (ValueError, TypeError):
                        pass                      # the model's own variant already says how hard it thinks
                async for event in backend.ask(prompt_of(payload)):
                    if event.kind == "assistant_done" and isinstance(event.data, str):
                        text.append(event.data)
                    elif event.kind == "error":
                        failure = failure or str(event.data)[:300]
                    elif event.kind == "result" and isinstance(event.data, dict):
                        usage = event.data.get("usage") if isinstance(event.data.get("usage"), dict) else None
                        if event.data.get("is_error"):
                            failure = failure or str(event.data.get("error") or "Antigravity did not answer.")[:300]
            finally:
                self._running = None
                try:
                    await asyncio.wait_for(backend.disconnect(), timeout=10)
                except Exception:
                    pass
        answer = "\n\n".join(part for part in text if part.strip()).strip()
        if failure or not answer:
            body = {"error": {"code": "antigravity_cli", "message": failure or "Antigravity answered with nothing."}}
            return httpx.Response(502, json=body)
        body = {"model": model, "choices": [{"index": 0, "finish_reason": "stop",
                                            "message": {"role": "assistant", "content": answer}}]}
        if usage:
            body["usage"] = {key: value for key, value in usage.items()
                             if key in ("prompt_tokens", "completion_tokens", "total_tokens") and type(value) is int}
        return httpx.Response(200, json=body)

    REFUSAL = ("Gemini runs through Google's Antigravity program in Dream, which uses its own tools. A conversation "
               "with it is started from the chat; this feature needs a model that Dream runs the tools for. Choose "
               "another model here.")

    @asynccontextmanager
    async def stream(self, payload: dict, **_):
        """A request Dream would run the tools for (a Bot's turn). Answered as a refused request, so the caller
        reports it in its usual words instead of failing: nothing is started and nothing is sent."""
        response = httpx.Response(400, json={"error": {"code": "needs_dream_tools", "message": self.REFUSAL}})
        try:
            yield response
        finally:
            await response.aclose()

    async def aclose(self) -> None:
        backend, self._running = self._running, None
        if backend is not None:
            try:
                await backend.disconnect()
            except Exception:
                pass
        self.opened = False
