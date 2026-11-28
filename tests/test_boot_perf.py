"""Boot latency guards: the web stack must not load until something actually browses.

``dream.tools.context`` pulls in ``dream.web.browser``, so anything eagerly imported at
the top of ``browser.py`` lands in every session's startup path — including the
overwhelming majority that never open a page. camoufox (~160ms) and trafilatura
(~200ms) are the expensive ones. The sys.modules assertions below are the sharp guard;
the timing test is a loose backstop for any *new* heavy import.

Nothing here launches a real browser: the fetch tests replace ``_load_camoufox``, so a
regression to an eager import fails on the missing hook rather than opening Firefox.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import types
from urllib.parse import urlsplit

import pytest

# Cheap to import in-process — that is the whole point of this module.
from dream.core import sandbox_net
from dream.web import browser as browser_mod

_PROBE = """
import sys
import dream.tui.app  # noqa: F401
print(",".join(sorted(m for m in sys.modules if m.split(".")[0] in {"camoufox", "trafilatura"})))
"""


def _run(code: str, *py_args: str) -> subprocess.CompletedProcess[str]:
    # A subprocess is the only honest check: this pytest session has already imported
    # much of the tree itself.
    return subprocess.run(
        [sys.executable, *py_args, "-c", code],
        capture_output=True,
        text=True,
        timeout=180,
    )


def test_tui_import_does_not_pull_in_web_stack():
    proc = _run(_PROBE)
    assert proc.returncode == 0, proc.stderr
    leaked = proc.stdout.strip()
    assert leaked == "", f"importing dream.tui.app eagerly imported: {leaked}"


# The suite's absolute time ceilings were measured on the owner's machine. DREAM_TEST_TIME_SCALE says how many times
# slower this machine is (the CI workflow sets it: its runner measured 2.2 to 2.9 times slower, run 36980971824);
# unset, the ceilings are as measured. The sharp guard above (sys.modules) does not depend on the machine at all.
_TIME_SCALE = float(os.environ.get("DREAM_TEST_TIME_SCALE", "1"))


def _tui_import_us(cache) -> int:
    """`import dream.tui.app` in a fresh interpreter that keeps its bytecode in `cache`: the cumulative microseconds."""
    env = {k: v for k, v in os.environ.items() if k != "PYTHONDONTWRITEBYTECODE"}
    env["PYTHONPYCACHEPREFIX"] = str(cache)
    proc = subprocess.run([sys.executable, "-X", "importtime", "-c", "import dream.tui.app"],
                          capture_output=True, text=True, timeout=180, env=env)
    assert proc.returncode == 0, proc.stderr
    cumulative = None
    for line in proc.stderr.splitlines():
        parts = line.split("|")
        if len(parts) == 3 and parts[2].strip() == "dream.tui.app":
            cumulative = int(parts[1])
    assert cumulative is not None, proc.stderr
    return cumulative


def test_tui_import_stays_under_ceiling(tmp_path):
    # Measured ~290ms here; the ceiling is deliberately loose so it fires only when a
    # genuinely heavy dependency moves back onto the import path, not on a slow box.
    ceiling_us = 500_000 * _TIME_SCALE
    # What a session pays is the import with its bytecode cached. A fresh checkout (CI) or a run that writes no
    # bytecode also pays for compiling every module: 699 ms in CI's one run, 470 to 510 ms here where the cached import
    # is 310 to 330. So the bytecode goes to this test's own folder, one run fills it, and the best of three counts.
    _tui_import_us(tmp_path)
    cumulative = min(_tui_import_us(tmp_path) for _ in range(3))
    assert cumulative < ceiling_us, (f"dream.tui.app import cost {cumulative}us (ceiling {ceiling_us:.0f}us; on a "
                                     "slower machine set DREAM_TEST_TIME_SCALE)")


def test_extract_text_still_works_both_paths():
    # trafilatura path.
    html = (
        "<html><body><article><h1>Headline</h1>"
        + "<p>The quick brown fox jumps over the lazy dog, repeatedly and at length.</p>"
        * 5
        + "</article></body></html>"
    )
    assert "quick brown fox" in browser_mod.extract_text(html, "https://example.com")
    # BeautifulSoup fallback, for markup trafilatura declines to extract.
    bare = "<html><body><p>Hello world.</p><script>x=1</script></body></html>"
    text = browser_mod.extract_text(bare, "https://example.com")
    assert "Hello world" in text
    assert "x=1" not in text


class _FakeCamoufox:
    def __init__(self, **kw):
        self.kwargs = kw

    async def __aenter__(self):
        return _FakeBrowser()

    async def __aexit__(self, *exc):
        return False


class _FakeBrowser:
    async def new_context(self, proxy, **kw):
        return _FakeContext(urlsplit(proxy["server"]))


class _FakeContext:
    def __init__(self, boundary):
        self.boundary = boundary

    async def new_page(self):
        return _FakePage(self.boundary)

    async def close(self):
        pass


class _FakePage:
    url = "https://example.com/final"

    def __init__(self, boundary):
        self._listeners, self._boundary = [], boundary

    def on(self, event, listener):
        self._listeners.append(listener)

    async def goto(self, url, **kw):
        # fetch checks every document received by the address the browser connected to, which must be
        # Dream's network boundary, the proxy the context was given (DREAM-187): the response goes to the
        # listener as Playwright's would.
        async def server_addr():
            return {"ipAddress": self._boundary.hostname, "port": self._boundary.port}

        response = types.SimpleNamespace(status=200, url=url, server_addr=server_addr,
                                         request=types.SimpleNamespace(is_navigation_request=lambda: True))
        for listener in self._listeners:
            listener(response)
        return response

    async def title(self):
        return "Fake"

    async def content(self):
        return "<html><body><p>Fake body text.</p></body></html>"


def _fake_camoufox_module() -> types.ModuleType:
    pkg = types.ModuleType("camoufox")
    api = types.ModuleType("camoufox.async_api")
    api.AsyncCamoufox = _FakeCamoufox
    pkg.async_api = api
    return pkg


def test_load_camoufox_resolves_the_async_api_class(monkeypatch):
    pkg = _fake_camoufox_module()
    monkeypatch.setitem(sys.modules, "camoufox", pkg)
    monkeypatch.setitem(sys.modules, "camoufox.async_api", pkg.async_api)
    assert browser_mod._load_camoufox() is _FakeCamoufox


def test_load_camoufox_raises_when_missing(monkeypatch):
    # None in sys.modules makes the import fail without touching the real package.
    monkeypatch.setitem(sys.modules, "camoufox", None)
    monkeypatch.setitem(sys.modules, "camoufox.async_api", None)
    with pytest.raises(RuntimeError, match="Camoufox is not importable"):
        browser_mod._load_camoufox()


async def test_fetch_launches_through_the_lazy_loader(monkeypatch):
    monkeypatch.setattr(browser_mod, "_load_camoufox", lambda: _FakeCamoufox)
    monkeypatch.setattr(browser_mod.config, "BROWSER_IDLE_SHUTDOWN_S", 0)
    monkeypatch.setattr(browser_mod.netns, "supported", lambda: False)  # a faked launcher never enters the sandbox

    async def public(host):  # the address check must not need DNS here
        return ["93.184.216.34"]

    monkeypatch.setattr(sandbox_net, "_resolve", public)

    b = browser_mod.Browser()
    res = await b.fetch("example.com")
    assert "error" not in res, res
    assert res["status"] == 200
    assert res["title"] == "Fake"
    assert res["final_url"] == "https://example.com/final"
    assert "Fake body text" in res["text"]
    assert b.running
    # The fakes never touch real I/O, so give the reaper task the tick it would
    # normally get before shutdown cancels it.
    await asyncio.sleep(0)
    await b.aclose()
    assert not b.running


async def test_fetch_reports_unavailable_camoufox_as_an_error(monkeypatch):
    """Import failure still surfaces as a fetch error dict, never a raise."""

    def boom():
        raise RuntimeError("Camoufox is not importable: No module named 'camoufox'")

    async def public(host):
        return ["93.184.216.34"]

    # Destination validation runs before the mocked import failure.
    monkeypatch.setattr(sandbox_net, "_resolve", public)
    monkeypatch.setattr(browser_mod, "_load_camoufox", boom)
    res = await browser_mod.Browser().fetch("https://example.com")
    assert "error" in res
    assert "Camoufox is not importable" in res["error"]


def test_get_browser_is_a_singleton():
    assert browser_mod.get_browser() is browser_mod.get_browser()
