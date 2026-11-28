"""SearXNG client with best-effort autostart.

Uses the local SearXNG instance (JSON API already enabled in its settings). If it's
down and autostart is on, Dream tries to launch it from its source checkout using an
interpreter that can import ``searx``. Autostart is best-effort: if it can't, search
returns clear guidance and the agent can still ``browse`` direct URLs.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import anyio
import httpx

from .. import config


class SearxngUnavailable(RuntimeError):
    pass


def _pid_file() -> Path:
    return config.VAR_DIR / "searxng.pid"


def _log_file() -> Path:
    return config.LOG_DIR / "searxng.log"


async def is_up(timeout: float = 2.0) -> bool:
    async with httpx.AsyncClient(timeout=timeout) as client:
        for path in ("/healthz", "/"):
            try:
                r = await client.get(config.SEARXNG_URL + path)
                if r.status_code < 500:
                    return True
            except httpx.HTTPError:
                continue
    return False


def _candidate_pythons() -> list[str]:
    cands: list[str] = []
    if config.SEARXNG_PYTHON:
        cands.append(config.SEARXNG_PYTHON)
    # Common venv locations inside the searxng checkout / alongside it.
    for rel in ("searx-pyenv", ".venv", "venv"):
        for base in (config.SEARXNG_DIR, config.SEARXNG_DIR.parent):
            p = base / rel / "bin" / "python"
            if p.exists():
                cands.append(str(p))
    for name in ("python3.11", "python3", "python"):
        found = shutil.which(name)
        if found:
            cands.append(found)
    # De-dup, preserve order.
    seen: set[str] = set()
    return [c for c in cands if not (c in seen or seen.add(c))]


def _searx_python() -> str | None:
    """First interpreter that can import ``searx`` with the checkout on its path."""
    env = {**os.environ, "PYTHONPATH": str(config.SEARXNG_DIR)}
    for py in _candidate_pythons():
        try:
            r = subprocess.run(
                [py, "-c", "import searx"],
                env=env,
                capture_output=True,
                timeout=15,
            )
            if r.returncode == 0:
                return py
        except (subprocess.SubprocessError, OSError):
            continue
    return None


def _settings_path() -> str | None:
    for name in ("my_settings.yml", "searx/settings.yml"):
        p = config.SEARXNG_DIR / name
        if p.exists():
            return str(p)
    return None


def _spawn(py: str) -> subprocess.Popen:
    """Blocking part of the autostart; run off the event loop."""
    config.LOG_DIR.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        "PYTHONPATH": str(config.SEARXNG_DIR),
        "SEARXNG_BIND_ADDRESS": config.SEARXNG_HOST,
        "SEARXNG_PORT": str(config.SEARXNG_PORT),
    }
    settings = _settings_path()
    if settings:
        env["SEARXNG_SETTINGS_PATH"] = settings
    with _log_file().open("a", encoding="utf-8") as log:
        proc = subprocess.Popen(
            [py, "-m", "searx.webapp"],
            cwd=str(config.SEARXNG_DIR),
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    _pid_file().write_text(str(proc.pid), encoding="utf-8")
    return proc


_start_lock = asyncio.Lock()


async def ensure_up() -> bool:
    """Return True if SearXNG is reachable, starting it if needed and possible.

    The instance is deliberately left running when Dream exits — it's a local service,
    and a warm instance makes the next boot instant. The pid file records the one we
    started so a later boot reuses it instead of stacking a second copy.
    """
    if await is_up():
        return True
    if not config.SEARXNG_AUTOSTART or not config.SEARXNG_DIR.exists():
        return False

    async with _start_lock:
        if await is_up():  # someone else won the race while we waited
            return True
        # Interpreter probing and Popen are blocking — keep them off the loop.
        py = await anyio.to_thread.run_sync(_searx_python)
        if not py:
            return False
        proc = await anyio.to_thread.run_sync(_spawn, py)

        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            if proc.poll() is not None:  # died on startup
                return False
            if await is_up():
                return True
            await asyncio.sleep(0.7)
    return False


def _text(value: Any, maximum: int = 2500) -> str:
    return value[:maximum] if isinstance(value, str) else ""


def _http_url(value: Any) -> str:
    if not isinstance(value, str) or len(value) > 8192 or any(c.isspace() for c in value):
        return ""
    try:
        parsed = urlsplit(value)
        if parsed.scheme in ("http", "https") and parsed.hostname and not parsed.username and not parsed.password:
            return value
    except ValueError:
        pass
    return ""


def _normalize_search(data: Any, query: str, limit: int) -> dict[str, Any]:
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        raise ValueError("Invalid SearXNG response: expected an object with a results list.")
    if data.get("error"):
        raise ValueError("SearXNG response reports a search error.")
    warnings = []
    results = []
    seen = set()
    malformed = 0
    # Do not rank by keyword overlap: legitimate niche results often have short,
    # translated or otherwise different titles. Preserve the upstream ranking.
    for item in data["results"][:200]:
        if not isinstance(item, dict) or not (url := _http_url(item.get("url"))):
            malformed += 1
            continue
        if url in seen:
            continue
        seen.add(url)
        engines = item.get("engines")
        result = {
            "title": _text(item.get("title"), 500), "url": url,
            "content": _text(item.get("content")), "engine": _text(item.get("engine"), 100),
            "engines": [_text(e, 100) for e in engines[:20] if isinstance(e, str)]
            if isinstance(engines, list) else [],
        }
        # image_search uses source/thumbnail URLs and dimensions, not just the
        # page URL. Keep this structured contract through the shared client.
        for key in ("img_src", "thumbnail_src"):
            if value := _http_url(item.get(key)):
                result[key] = value
        for key in ("img_width", "img_height", "width", "height"):
            value = item.get(key)
            if isinstance(value, int) and not isinstance(value, bool) and 0 < value <= 100000:
                result[key] = value
        if isinstance(item.get("resolution"), str):
            result["resolution"] = _text(item["resolution"], 40)
        results.append(result)
        if len(results) == limit:
            break
    if malformed:
        warnings.append(f"Skipped {malformed} malformed or non-HTTP result(s).")
    if len(data["results"]) > 200 and len(results) < limit:
        warnings.append("Result inspection stopped after 200 entries.")
    failures = []
    raw_failures = data.get("unresponsive_engines", [])
    if isinstance(raw_failures, list):
        for failure in raw_failures[:50]:
            if isinstance(failure, (list, tuple)) and len(failure) >= 2:
                failures.append({"engine": _text(failure[0], 100) or "unknown",
                                 "reason": _text(failure[1], 300) or "unavailable"})
            else:
                warnings.append("A search engine failure could not be decoded.")
    else:
        warnings.append("Search engine health details were malformed.")
    # SearXNG can normalize query syntax (for example !engine selectors), so a
    # changed echo is a diagnostic, not proof that every result is unrelated.
    reported_query = _text(data.get("query"), 2048)
    if reported_query and reported_query != query:
        warnings.append("SearXNG reported a different/normalized query; check result relevance.")
    engines = sorted({e for r in results for e in [r["engine"], *r["engines"]] if e})
    normalized = {
        "query": query, "reported_query": reported_query, "results": results,
        "engines": engines, "unresponsive_engines": failures, "warnings": warnings,
        "status": "degraded" if failures or warnings else ("ok" if results else "no_results"),
        "number_of_results": data.get("number_of_results")
        if type(data.get("number_of_results")) is int and data["number_of_results"] >= 0 else None,
    }
    answers = data.get("answers")
    # Current SearXNG serializes Answer objects as dictionaries; older versions
    # returned strings. Keep both without stringifying arbitrary objects.
    normalized["answers"] = [text for answer in answers[:6]
                             if (text := _text(answer.get("answer") if isinstance(answer, dict) else answer, 500))] \
        if isinstance(answers, list) else []
    for key in ("suggestions", "corrections"):
        values = data.get(key)
        normalized[key] = [_text(v, 500) for v in values[:6] if isinstance(v, str)] \
            if isinstance(values, list) else []
    return normalized


async def search(
    query: str,
    categories: str = "general",
    limit: int = 8,
    language: str = "en",
    time_range: str | None = None,
) -> dict[str, Any]:
    """Run a search and return a normalized dict of results.

    Raises ``SearxngUnavailable`` if the instance can't be reached.
    """
    if not isinstance(query, str) or not query.strip() or len(query) > 2048:
        raise ValueError("Search query must be nonempty text of at most 2048 characters.")
    if type(limit) is not int or not 1 <= limit <= 25:
        raise ValueError("Search limit must be an integer from 1 to 25.")
    if time_range not in (None, "", "day", "week", "month", "year"):
        raise ValueError("Search time_range must be day, week, month or year.")
    if not await ensure_up():
        # The model reads this too (web_search, image_search), so it says plainly whether a retry can help
        # (2026-10-12: inside task containers there is no SearXNG to start); the user keeps the diagnosis.
        if config.SEARXNG_AUTOSTART and config.SEARXNG_DIR.exists():
            retry = ("It may still be starting: retry the search once in a minute at most; if that fails, "
                     "continue without web results and say what you could not look up.")
        else:
            retry = ("Retrying the search will not help; continue without web results and say what you could "
                     "not look up.")
        raise SearxngUnavailable(
            f"Web search is unavailable: SearXNG is not reachable at {config.SEARXNG_URL} and could not be "
            f"auto-started. {retry} For the user, to start it:\n"
            f"  cd {config.SEARXNG_DIR} && python -m searx.webapp"
        )

    params: dict[str, str] = {
        "q": query,
        "format": "json",
        "categories": categories,
        "language": language,
    }
    if time_range:
        params["time_range"] = time_range

    async with httpx.AsyncClient(timeout=config.HTTP_TIMEOUT_S) as client:
        async with client.stream("GET", config.SEARXNG_URL + "/search", params=params) as response:
            response.raise_for_status()
            body = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=65536):
                if len(body) + len(chunk) > 4 * 1024 * 1024:
                    raise ValueError("SearXNG response is too large (maximum 4 MiB).")
                body.extend(chunk)
            try:
                data = json.loads(body)
            except (ValueError, UnicodeError) as exc:
                raise ValueError("Invalid SearXNG response: expected JSON.") from exc
    return _normalize_search(data, query, limit)
