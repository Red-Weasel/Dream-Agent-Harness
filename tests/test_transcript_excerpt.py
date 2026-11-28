"""Bounded tool excerpts keep an honest "may be cut short" signal (DREAM-499, DREAM-504)."""
from dream.core.transcript import (LEGACY_EXCERPT_CHARS, TOOL_EXCERPT_CHARS, TRUNCATION_MARKER,
                                   record_may_be_truncated, tool_excerpt)


def test_long_results_are_clipped_with_a_visible_marker():
    stored = tool_excerpt("x" * (TOOL_EXCERPT_CHARS + 500))
    assert len(stored) <= TOOL_EXCERPT_CHARS and "[Dream transcript truncated: " in stored
    assert record_may_be_truncated("tool_result", stored)


def test_a_long_result_keeps_how_it_began_and_how_it_ended():
    # DREAM-551: the end of a test run is the evidence; it used to be the part that was not stored.
    log = "collected 500 items\n" + "tests/test_x.py::test_n PASSED\n" * 400 + "500 passed in 12.3s\nExit code: 0"
    stored = tool_excerpt(log)
    assert len(log) > TOOL_EXCERPT_CHARS >= len(stored)
    assert stored.startswith("collected 500 items") and stored.endswith("500 passed in 12.3s\nExit code: 0")
    assert "characters in the middle were not stored" in stored
    assert record_may_be_truncated("tool_result", stored)
    omitted = int(stored.split("truncated: ")[1].split(" characters")[0].replace(",", ""))
    assert omitted == len(log) - (len(stored) - len(stored.split("\n[Dream")[1]) - len("\n[Dream")) - len(stored.split("stored.]\n")[1])


def test_a_result_under_the_cap_is_stored_whole_and_reads_as_complete():
    whole = "y" * (LEGACY_EXCERPT_CHARS + 700)
    assert tool_excerpt(whole) == whole
    assert not record_may_be_truncated("tool_result", whole)


def test_legacy_records_clipped_at_the_old_cap_still_read_as_possibly_truncated():
    # Written before the cap rose: exactly 2,000 characters and, for the oldest, no marker at all.
    assert record_may_be_truncated("tool_result", "z" * LEGACY_EXCERPT_CHARS)
    assert record_may_be_truncated("error", "z" * (LEGACY_EXCERPT_CHARS - len(TRUNCATION_MARKER)) + TRUNCATION_MARKER)


def test_ordinary_prose_is_never_flagged():
    assert not record_may_be_truncated("assistant", "z" * LEGACY_EXCERPT_CHARS)
