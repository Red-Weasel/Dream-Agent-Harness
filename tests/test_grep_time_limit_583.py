"""grep cannot be frozen by a pattern that backtracks without end (DREAM-578, DREAM-583)."""
from __future__ import annotations

import time

import pytest

from dream.tools import context as tool_context
from dream.tools import files as files_module
from dream.tools.context import ToolContext, set_context
from dream.tools.files import _runaway_pattern, grep


@pytest.fixture
def ws(tmp_path):
    set_context(ToolContext(store=None, working=None, browser=None,  # type: ignore[arg-type]
                            session_id="t", workspace=tmp_path))
    yield tmp_path
    tool_context._CTX = None


def _text(result) -> str:
    return result["content"][0]["text"]


@pytest.mark.asyncio
async def test_an_ordinary_search_is_unchanged(ws):
    (ws / "a.py").write_text("def alpha():\n    return 1\n\nclass Beta:\n    pass\n")
    result = await grep.handler({"pattern": r"def \w+\(|class (\w+):"})
    assert "a.py:1" in _text(result) and "a.py:4" in _text(result) and "skipped" not in _text(result)


@pytest.mark.asyncio
async def test_a_pattern_that_would_not_finish_is_cut_off_per_line_and_says_so(ws, monkeypatch):
    if files_module._timed_pattern("a") is None:
        pytest.skip("the time-limited regex library is not installed")
    monkeypatch.setattr(files_module, "_GREP_LINE_SECONDS", 0.2)
    (ws / "trap.txt").write_text("\n".join(["a" * 40 + "!"] * 8) + "\nfind me: aab\n")
    started = time.monotonic()
    result = await grep.handler({"pattern": r"(a|aa)+b"})          # overlapping alternatives: exponential on a...a!
    took = time.monotonic() - started
    assert took < 6, took                                          # five slow lines at 0.2 s, not minutes
    text = _text(result)
    assert "took over" in text and "incomplete" in text


def test_without_the_library_the_known_runaway_shapes_are_still_refused():
    assert _runaway_pattern(r"(a+)+b") and _runaway_pattern(r"(\w*\s?)*$")
    assert _runaway_pattern(r"(foo|bar)+") is None and _runaway_pattern(r"def \w+\(") is None
