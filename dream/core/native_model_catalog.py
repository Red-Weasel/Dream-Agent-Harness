"""Bounded, read-only native CLI model discovery; never generate or sign in.

Only documented ``agy models`` and ``grok models`` commands are executed.
Codex contributes its installed cache, explicitly without an account-availability
claim. Claude contributes isolated SDK initialization metadata, without a query.
No process-wide catalog cache can cross account or configuration changes.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import sys
import tempfile
from typing import Mapping

from .cli_discovery import locate_command, node_child_env

MAX_OUTPUT_BYTES = 262_144
MAX_CACHE_BYTES = 2_000_000
MAX_MODELS = 1000
CACHE_MAX_AGE_SECONDS = 86_400
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,255}(?:\[[0-9]{1,4}[km]\])?")
_AUTH_FAILURE = re.compile(
    r"not (?:logged|signed) in|unauthori[sz]ed|authentication (?:failed|required)|"
    r"please (?:log|sign) in|invalid (?:api key|token)|expired (?:token|credentials)", re.I
)


class CatalogError(ValueError):
    """A fixed, safe error code; raw subprocess output is never returned."""


def _text(value: object) -> bool:
    return (isinstance(value, str) and bool(value.strip()) and len(value) <= 256
            and all(ord(c) >= 32 and ord(c) != 127 and not 0xD800 <= ord(c) <= 0xDFFF
                    for c in value))


def _row(model: str, label: str, source: str, *, freshness: str = "current",
         checked: bool = True, efforts: list[str] | None = None,
         capability: str = "unknown") -> dict:
    return dict(id=model, label=label, efforts=list(efforts or []),
                catalog_source=source, catalog_freshness=freshness,
                availability_checked=checked, capability_status=capability)


def _lines(output: str) -> list[str]:
    if len(output.encode("utf-8")) > MAX_OUTPUT_BYTES:
        raise CatalogError("output_limit")
    output = _ANSI.sub("", output)
    if _AUTH_FAILURE.search(output):
        raise CatalogError("unauthenticated")
    if any(ord(c) < 32 and c not in "\n\r\t" for c in output):
        raise CatalogError("malformed")
    return [line.strip() for line in output.splitlines() if line.strip()]


def _append(rows: dict[str, dict], model: str, label: str, source: str) -> None:
    if not _ID.fullmatch(model) or not _text(label) or model in rows or len(rows) >= MAX_MODELS:
        raise CatalogError("malformed")
    rows[model] = _row(model, label, source)


def parse_antigravity_models(output: str) -> list[dict]:
    """Parse the installed CLI's tab-separated ID / display-name listing.

    Gemini High/Medium/Low variants are complete model IDs. The listing does
    not advertise independent effort controls, including for non-Gemini rows.
    """
    rows: dict[str, dict] = {}
    for line in _lines(output):
        if line.lower() in {"fetching available models...", "available models:",
                            "id\tname", "id\tlabel", "model\tname"}:
            continue
        fields = line.split("\t")
        if len(fields) != 2:
            raise CatalogError("malformed")
        _append(rows, fields[0].strip(), fields[1].strip(), "native_cli:agy_models")
    # DREAM-639: the CLI lists every model the Google plan can reach, other makers' among them. Under Gemini the
    # list is Gemini's own models. (A listing with none of them is kept whole rather than shown empty.)
    own = {model: row for model, row in rows.items() if model.startswith("gemini-")}
    rows = own or rows
    if not rows:
        raise CatalogError("empty")
    return list(rows.values())


def parse_grok_models(output: str) -> list[dict]:
    """Discard banners and notices before the model-list section and parse only that section. DREAM-440: a
    sign-in refresh notice on 2026-11-14 made the whole list unreadable; any line before the section is now
    skipped, while the section itself stays strict so a cut-off list is never returned."""
    rows: dict[str, dict] = {}
    in_models = False
    for line in _lines(output):
        if line == "Available models:":
            if in_models:
                raise CatalogError("malformed")
            in_models = True
            continue
        if not in_models:
            continue
        match = re.fullmatch(r"[-*]\s+(grok-[a-zA-Z0-9._:/-]+)(?:\s+\(default\))?", line)
        if not match:
            raise CatalogError("malformed")
        _append(rows, match[1], match[1], "native_cli:grok_models")
    if not rows:
        raise CatalogError("empty")
    return list(rows.values())


def _freshness(value: object, now: datetime) -> str:
    if not isinstance(value, str) or len(value) > 64:
        return "unknown"
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            return "unknown"
        age = (now - stamp).total_seconds()
    except (ValueError, OverflowError):
        return "unknown"
    if age < 0:
        return "unknown"
    return "recent" if age <= CACHE_MAX_AGE_SECONDS else "stale"


def parse_codex_cache(raw: bytes, *, now: datetime | None = None) -> list[dict]:
    if len(raw) > MAX_CACHE_BYTES:
        raise CatalogError("output_limit")
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        raise CatalogError("malformed") from None
    if not isinstance(data, dict) or not isinstance(data.get("models"), list):
        raise CatalogError("malformed")
    if len(data["models"]) > MAX_MODELS:
        raise CatalogError("output_limit")
    freshness = _freshness(data.get("fetched_at"), now or datetime.now(timezone.utc))
    rows = {}
    for item in data["models"]:
        if not isinstance(item, dict):
            raise CatalogError("malformed")
        if item.get("visibility") != "list":
            continue
        model = item.get("slug")
        label = item.get("display_name", model)
        if not isinstance(model, str) or not _ID.fullmatch(model) or not _text(label) or model in rows:
            raise CatalogError("malformed")
        levels = item.get("supported_reasoning_levels", [])
        if not isinstance(levels, list) or len(levels) > 32:
            raise CatalogError("malformed")
        efforts = []
        for level in levels:
            effort = level.get("effort") if isinstance(level, dict) else None
            if not isinstance(effort, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", effort):
                raise CatalogError("malformed")
            if effort not in efforts:
                efforts.append(effort)
        row = _row(model, label, "installed_codex_cache", freshness=freshness,
                   checked=False, efforts=efforts, capability="cached" if levels else "unknown")
        from .model_catalog import codex_context
        context = codex_context(item)
        if context is not None:
            row.update(context_window=context, context_source="Installed Codex model catalog")
        rows[model] = row
    if not rows:
        raise CatalogError("empty")
    return list(rows.values())


def _read_cache(path: Path) -> bytes:
    # Refuse FIFOs/devices so a local cache path cannot hold a worker forever.
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise CatalogError("malformed")
        return stream.read(MAX_CACHE_BYTES + 1)


def _claude_model_metadata(info: object) -> dict:
    """Allowlist model fields before anything leaves the metadata worker."""
    models = info.get("models") if isinstance(info, dict) else None
    if not isinstance(models, list) or len(models) > MAX_MODELS:
        raise CatalogError("malformed")
    rows = []
    for model in models:
        if not isinstance(model, dict):
            raise CatalogError("malformed")
        rows.append({key: model[key] for key in
                     ("value", "displayName", "supportsEffort", "supportedEffortLevels")
                     if key in model})
    return {"models": rows}


def parse_claude_metadata(output: str) -> list[dict]:
    if len(output.encode("utf-8")) > MAX_OUTPUT_BYTES:
        raise CatalogError("output_limit")
    try:
        data = _claude_model_metadata(json.loads(output))
    except (ValueError, RecursionError):
        raise CatalogError("malformed") from None
    rows = {}
    for model in data["models"]:
        value, label = model.get("value"), model.get("displayName")
        if not isinstance(value, str) or not _ID.fullmatch(value) or not _text(label) or value in rows:
            raise CatalogError("malformed")
        levels = model.get("supportedEffortLevels") if model.get("supportsEffort") is True else None
        if levels is not None and (not isinstance(levels, list) or len(levels) > 32 or any(
                not isinstance(level, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", level)
                for level in levels)):
            raise CatalogError("malformed")
        rows[value] = _row(value, label, "native_cli:claude_sdk_metadata",
                           efforts=list(dict.fromkeys(levels or [])),
                           capability="verified" if levels else "unknown")
    if not rows:
        raise CatalogError("empty")
    return list(rows.values())


async def _claude_metadata(cli_path: str) -> dict:
    """Only connect/get_server_info/disconnect: never call query or receive_response."""
    from claude_agent_sdk import ClaudeSDKClient
    from dream.workflows.frontier_calls import lean_claude_options

    with tempfile.TemporaryDirectory(prefix="dream-model-metadata-") as folder:
        options = lean_claude_options(
            "Read model metadata only. No query or action is authorized.", folder, None, None)
        options.cli_path = cli_path
        async with ClaudeSDKClient(options=options) as client:
            metadata = _claude_model_metadata(await client.get_server_info())
        # Validate before serializing; private initialization fields never leave.
        parse_claude_metadata(json.dumps(metadata))
        return metadata


def _listing_environment(command: str, env: Mapping[str, str] | None) -> tuple[str, dict | None]:
    # Match native execution's desktop/user-bin/nvm discovery. An explicitly
    # injected complete environment remains isolated: never fall back into the
    # real user's CLI installation when its own PATH lacks the requested command.
    found = (locate_command(command) if env is None else
             shutil.which(command, path=env.get("PATH", os.defpath)))
    if not found:
        raise FileNotFoundError
    found = os.path.abspath(found)
    child_env = node_child_env(command, found, env)
    if child_env is None and env is not None:
        child_env = dict(env)
    return found, child_env


async def _run_listing(command: str, env: Mapping[str, str] | None) -> tuple[int, str, str]:
    found, child_env = _listing_environment(command, env)
    return await _run_command([found, "models"], child_env)


async def _run_claude_metadata(env: Mapping[str, str] | None) -> tuple[int, str, str]:
    found, child_env = _listing_environment("claude", env)
    return await _run_command(
        [sys.executable, "-m", "dream.core.native_model_catalog", "--claude-metadata", found], child_env)


async def _run_command(argv: list[str], env: Mapping[str, str] | None) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        env=env, start_new_session=os.name == "posix",
    )
    total = 0

    async def read(stream: asyncio.StreamReader) -> str:
        nonlocal total
        chunks = []
        while chunk := await stream.read(8192):
            total += len(chunk)
            if total > MAX_OUTPUT_BYTES:
                raise CatalogError("output_limit")
            chunks.append(chunk)
        try:
            return b"".join(chunks).decode("utf-8")
        except UnicodeDecodeError:
            raise CatalogError("malformed") from None

    tasks = [asyncio.create_task(read(proc.stdout)), asyncio.create_task(read(proc.stderr))]
    completed = False
    try:
        stdout, stderr = await asyncio.gather(*tasks)
        code = await proc.wait()
        completed = True
        return code, stdout, stderr
    finally:
        # Only our newly-created subprocess/session is terminated on cancellation,
        # timeout, or an output-limit failure. Reap it before handing control back.
        if not completed:
            try:
                if os.name == "posix":
                    os.killpg(proc.pid, signal.SIGKILL)
                elif proc.returncode is None:
                    proc.kill()
            except ProcessLookupError:
                pass
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if not completed:
            # asyncio Process.wait can wait for paused pipe transports even after
            # the child exits. Drain already-buffered bytes after killing our
            # session; never retain them or include them in diagnostics.
            async def drain(stream: asyncio.StreamReader) -> None:
                while await stream.read(8192):
                    pass
            await asyncio.gather(drain(proc.stdout), drain(proc.stderr))
        await proc.wait()


async def discover_native_models(provider: str, *, timeout: float = 8.0,
                                 env: Mapping[str, str] | None = None,
                                 force: bool = False) -> dict:
    """Return current CLI rows, honest cache rows, or an empty diagnostic status.

    ``env`` is an optional complete subprocess environment, also used to locate
    CODEX_HOME. It is never included in the result. Cancellation propagates after
    the owned listing process is reaped. No successful result is globally cached;
    ``force`` is accepted for the shared endpoint contract: every call rediscovers.
    """
    result = dict(provider=provider, transport="native", state="unknown", models=[],
                  error="", checked_at=datetime.now(timezone.utc).isoformat())
    try:
        async with asyncio.timeout(timeout):
            if provider == "codex":
                environ = os.environ if env is None else env
                home = Path(environ.get("CODEX_HOME") or
                            Path(environ.get("HOME") or Path.home()) / ".codex")
                # This is a bounded regular-file read, not an executor job that
                # can outlive request cancellation or hang executor shutdown.
                raw = _read_cache(home / "models_cache.json")
                result.update(state="cached", models=parse_codex_cache(raw))
            elif provider in {"antigravity", "grok", "anthropic", "claude"}:
                if provider in {"anthropic", "claude"}:
                    code, stdout, stderr = await _run_claude_metadata(env)
                    parser = parse_claude_metadata
                else:
                    command = "agy" if provider == "antigravity" else "grok"
                    code, stdout, stderr = await _run_listing(command, env)
                    parser = parse_antigravity_models if provider == "antigravity" else parse_grok_models
                if _AUTH_FAILURE.search(stdout + "\n" + stderr):
                    raise CatalogError("unauthenticated")
                if code:
                    raise CatalogError("command_failed")
                result.update(state="ready", models=parser(stdout))
            else:
                result.update(state="unsupported", error="Native CLI has no supported read-only model listing.")
    except TimeoutError:
        result.update(state="timeout", error="Native model discovery timed out.")
    except FileNotFoundError:
        result.update(state="unavailable", error="Native CLI or model cache is not installed.")
    except OSError:
        result.update(state="unavailable", error="Native model discovery could not read the installed source.")
    except CatalogError as exc:
        state = str(exc)
        messages = {
            "unauthenticated": "Native CLI authentication is unavailable; sign in through the provider.",
            "output_limit": "Native model listing exceeded the safe size limit.",
            "malformed": "Native model listing has an unrecognized or incomplete format.",
            "empty": "Native model source returned no selectable models.",
            "command_failed": "Native model listing failed; check the provider CLI directly.",
        }
        result.update(state=state, error=messages[state])
    return result


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "--claude-metadata":
        raise SystemExit(2)
    try:
        metadata = asyncio.run(asyncio.wait_for(_claude_metadata(sys.argv[2]), timeout=25))
        print(json.dumps(metadata), flush=True)
    except Exception:
        # SDK exceptions can include account details, paths, or credentials.
        print('{"error":"metadata_unavailable"}', flush=True)
        raise SystemExit(1) from None
