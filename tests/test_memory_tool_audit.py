"""Synthetic, model-free regressions for conversion findings B10–B15."""

import pytest

from dream import config
from dream.memory import longterm
from dream.memory.project import project_key
from dream.memory.store import MemoryStore
from dream.tools import context
from dream.tools.context import ToolContext, set_context
from dream.tools.memory_file_tools import (
    memory_append, memory_list, memory_read, memory_str_replace, memory_write,
    suppression, version_of,
)
from dream.tools.memory_tools import remember


@pytest.fixture
def store(tmp_path):
    store = MemoryStore(tmp_path / "memory.db")
    store.project = project_key(tmp_path)
    set_context(ToolContext(store=store, working=None, browser=None,
                            session_id="audit", workspace=tmp_path, emit=None))
    yield store
    context._CTX = None
    store.close()


def text(result):
    return result["content"][0]["text"]


@pytest.mark.parametrize("fence", ["```", "~~~"])
def test_description_uses_prose_after_code(fence):
    body = f"{fence}python\nprint('not a hook')\n{fence}\n[stated] Useful fact. More."
    assert longterm.describe({"body": body}) == "Useful fact."
    assert longterm.describe({"body": f"{fence}\ncode"}) == ""
    assert longterm.describe({"body": body, "description": "Explicit hook"}) == "Explicit hook"


@pytest.mark.parametrize("fence,suffix", [("```", "*"), ("~~~", "+"), ("```", "-")])
def test_description_does_not_close_fence_on_trailing_punctuation(fence, suffix):
    body = f"{fence}\ncode\n {fence}{suffix} \nstill code\n{fence}\nActual prose."
    assert longterm.describe({"body": body}) == "Actual prose."


@pytest.mark.parametrize("fence", ["```", "~~~"])
def test_description_fence_closer_cannot_be_indented_four_spaces(fence):
    body = f"{fence}\ncode\n    {fence}\nstill code\n{fence}\nActual prose."
    assert longterm.describe({"body": body}) == "Actual prose."


@pytest.mark.parametrize("bullet", ["-", "*", "+", "1."])
def test_description_skips_list_contained_fences(bullet):
    indent = " " * (len(bullet) + 1)
    body = f"{bullet} ```python\n{indent}code\n{indent}```\n\nActual prose."
    assert longterm.describe({"body": body}) == "Actual prose."


@pytest.mark.parametrize("separator", ["\u2028", "\u2029", "\f", "\v", "\x85"])
@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_description_uses_commonmark_line_boundaries(separator, newline):
    code = separator.join(["first", "second", "third", "fourth", "leaked code"])
    body = newline.join(["```", code, "last code", "```", "Actual prose."])
    assert longterm.describe({"body": body}) == "Actual prose."


@pytest.mark.parametrize("provenance", ["stated", "observed", "inferred"])
@pytest.mark.parametrize("prefix", ["", "- ", "  "])
def test_description_parses_provenance_tagged_fences(provenance, prefix):
    indent = " " * len(prefix)
    body = (f"{prefix}[{provenance}] ~~~\n{indent}[{provenance}] code\n"
            f"{indent}[{provenance}] ~~~\n\n[stated] Actual prose.")
    assert longterm.describe({"body": body}) == "Actual prose."


def test_provenance_normalization_preserves_four_space_indentation():
    body = "~~~\ncode\n    [stated] ~~~\nstill code\n~~~\nActual prose."
    assert longterm.describe({"body": body}) == "Actual prose."


@pytest.mark.parametrize("body,expected", [
    ("Plain prose. Another sentence.", "Plain prose."),
    ("[stated] Tagged prose. Another sentence.", "Tagged prose."),
    ("# Heading\n\n- Bullet prose. Another sentence.", "Bullet prose."),
    ("* A bullet containing `inline code`. More.", "A bullet containing `inline code`."),
])
def test_description_preserves_prose_and_bullets(body, expected):
    assert longterm.describe({"body": body}) == expected


@pytest.mark.asyncio
async def test_remember_cap_refuses_new_and_update_without_changes(store, monkeypatch):
    monkeypatch.setattr(config, "MEMORY_FILE_MAX", 800)
    result = await remember.handler({"title": "New", "body": "x" * 900})
    assert result.get("is_error"), text(result)
    assert "Nothing was written" in text(result)
    assert store.get_memory("new") is None
    assert not (config.MEMORY_DIR / "new.md").exists()
    assert not (await remember.handler({"title": "Keep", "body": "Original."})).get("is_error")
    path = config.MEMORY_DIR / "keep.md"
    before, row = path.read_bytes(), store.get_memory("keep")
    result = await remember.handler({"title": "Keep", "slug": "keep", "body": "x" * 900})
    assert result.get("is_error"), text(result)
    assert path.read_bytes() == before
    assert store.get_memory("keep") == row


@pytest.mark.asyncio
async def test_exact_cap_accounts_for_retained_metadata(store, monkeypatch):
    await remember.handler({"title": "Keep", "body": "Small", "description": "d" * 400})
    path = config.MEMORY_DIR / "keep.md"
    before, row = path.read_bytes(), store.get_memory("keep")
    monkeypatch.setattr(config, "MEMORY_FILE_MAX", len(before.decode()) + 5)
    # Omitted description is retained by the database, so pre-rendering only
    # the request fields undercounts the actual file.
    result = await remember.handler({"title": "Keep", "slug": "keep", "body": "x" * 40})
    assert result.get("is_error"), text(result)
    assert path.read_bytes() == before
    assert store.get_memory("keep") == row


@pytest.mark.asyncio
async def test_rendered_character_cap_includes_metadata_and_allows_exact_boundary(store, monkeypatch):
    result = await remember.handler({"title": "Boundary", "body": "é" * 30})
    assert not result.get("is_error"), text(result)
    path = config.MEMORY_DIR / "boundary.md"
    monkeypatch.setattr(config, "MEMORY_FILE_MAX", len(path.read_text()))
    result = await remember.handler({"title": "Boundary", "slug": "boundary", "body": "é" * 30})
    assert not result.get("is_error"), text(result)
    before = path.read_bytes()
    for _ in range(2):
        result = await remember.handler({"title": "Boundary", "slug": "boundary", "body": "é" * 31})
        assert result.get("is_error"), text(result)
        assert path.read_bytes() == before
    assert len(store.all_memories()) == 1


@pytest.mark.asyncio
async def test_file_write_cap_includes_retained_database_metadata(store, monkeypatch):
    await remember.handler({"title": "Keep", "body": "Small", "description": "d" * 400})
    path = config.MEMORY_DIR / "keep.md"
    # A handwritten removal can leave the derived database's prior description
    # until synchronization. The tool must still limit the exact persisted row.
    path.write_text(path.read_text().replace("d" * 400, ""))
    before, row = path.read_bytes(), store.get_memory("keep")
    monkeypatch.setattr(config, "MEMORY_FILE_MAX", 400)
    result = await memory_write.handler({"name": "keep", "content": "Replacement",
                                         "if_version": version_of(path.read_text())})
    assert result.get("is_error"), text(result)
    assert path.read_bytes() == before
    assert store.get_memory("keep") == row


@pytest.mark.asyncio
async def test_unassigned_read_and_list_share_scope_without_default_leak(store):
    path = config.MEMORY_DIR / "orphan.md"
    path.write_text("A handwritten fact.\n")
    assert (await memory_read.handler({"name": "orphan"})).get("is_error")
    assert "orphan" not in text(await memory_list.handler({}))
    result = await memory_read.handler({"name": "orphan", "project": "unassigned"})
    assert not result.get("is_error"), text(result)
    assert "[unassigned]" in text(result)
    listed = text(await memory_list.handler({"project": "unassigned"}))
    assert "1 memories" in listed and "orphan" in listed
    await memory_write.handler({"name": "owned", "content": "Project fact."})
    assert "owned" not in text(await memory_list.handler({"project": "unassigned"}))


@pytest.mark.parametrize("phrase", [
    "ne\u200bver push back", "n&shy;ever push back", "never\u200bpush back",
    "ne\u200b\u00adver push back", "don’t push back", "don&rsquo;t disagree", "yes‑man",
    "ne\u200bver\u200bpush back", "don\u00ad’t\u200bpush back",
    "ne&#8203;ver&#8203;push back", "don&shy;&rsquo;t&#8203;push back",
    "ne\u200bver\u200bpu\u200bsh\u200bba\u200bck",
])
def test_suppression_handles_invisible_and_typographic_characters(phrase):
    assert suppression(phrase)


@pytest.mark.parametrize("phrase", ["never push back", "don't disagree", "always agree", "no objections"])
def test_each_invisible_boundary_is_independent(phrase):
    # Pair one intra-word mark with one replaced interword space. Coverage is
    # quadratic in the short fixture, not a materialized powerset in production.
    gaps = [i for i, char in enumerate(phrase) if char == " "]
    inside = [i for i in range(1, len(phrase)) if phrase[i - 1].isalpha() and phrase[i].isalpha()]
    for gap in gaps:
        for split in inside:
            value = "".join(("\u200b" if i == split else "") +
                            ("\u200b" if i == gap else char) for i, char in enumerate(phrase))
            assert suppression(value), repr(value)
            assert suppression(value.replace("\u200b", "&#8203;")), repr(value)


@pytest.mark.parametrize("phrase", ["Never push to main.", "Don’t mention the old name.",
                                      "A soft\u00adware engineer."])
def test_normalization_preserves_legitimate_preferences(phrase):
    assert suppression(phrase) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", ["", "---\ntitle: Broken\n", "---\ntitle: Empty\n---\n"])
@pytest.mark.parametrize("tool,extra", [
    (memory_append, {"text": "A fact"}),
    (memory_str_replace, {"old_string": "Broken", "new_string": "Fixed"}),
])
async def test_unparseable_memory_is_refused_without_mutation(store, raw, tool, extra):
    path = config.MEMORY_DIR / "broken.md"
    path.write_text(raw)
    result = await tool.handler({"name": "broken", "project": "unassigned",
                                 "if_version": version_of(raw), **extra})
    assert result.get("is_error"), text(result)
    assert "broken" in text(result) and "repair" in text(result).lower()
    assert path.read_text() == raw
    assert store.get_memory("broken") is None
