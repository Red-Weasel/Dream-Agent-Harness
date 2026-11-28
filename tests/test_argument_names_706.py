"""DREAM-706 (the owner, 2026-11-21: [feedback]): each tool's line in the catalog names its arguments from the tool's
own schema, required first and optional ones ending in "?". In his quiz run that day 41 of 626 calls were refused for
wrong argument names; the model had only read `write_file — write or append to a text file`."""
import json

from dream.core import discovery, tool_budget_schemas
from dream.core.backends.openai_compat import _tool_schema
from dream.core.tool_retrieval import tool_text
from dream.tools.native import NATIVE_TOOLS
from dream.tools.registry import _BASE_TOOLS

CATALOG = [_tool_schema(t) for t in {t.name: t for t in [*NATIVE_TOOLS, *_BASE_TOOLS]}.values()]
BY_NAME = {s["function"]["name"]: s for s in CATALOG}


def fn(name, properties, required=()):
    return {"name": name, "description": "Does a thing.",
            "parameters": {"type": "object", "properties": {p: {"type": "string"} for p in properties}, "required": list(required)}}


def test_required_names_first_then_optional_ones_with_a_question_mark():
    assert discovery.signature(fn("t", ["append", "path", "content"], ["content", "path"])) == "(path, content, append?)"
    assert discovery.signature(fn("t", [])) == ""                                    # no named arguments: no brackets
    assert discovery.signature({"name": "t"}) == "" and discovery.signature({"name": "t", "parameters": "x"}) == ""
    assert discovery.catalog_line({"function": fn("bare", [])}) == "bare — Does a thing."
    many = discovery.signature(fn("t", ["must_a", "must_b", *[f"option_{i}" for i in range(40)]], ["must_b", "must_a"]))
    assert many.startswith("(must_a, must_b, option_0?") and many.endswith(", …)")       # every required name; then what fits
    assert len(many) <= discovery.SIGNATURE_CHARS + 8
    wide = discovery.signature(fn("t", [f"required_argument_{i}" for i in range(12)], [f"required_argument_{i}" for i in range(12)]))
    assert wide.count("required_argument_") == 12 and "…" not in wide               # required names are never cut


def test_the_real_tools_lines_carry_their_real_argument_names():
    line = {name: discovery.catalog_line(schema) for name, schema in BY_NAME.items()}
    assert line["write_file"].startswith("write_file(path, content") and " — write or append to a text file" in line["write_file"]
    assert line["str_replace_edit"].startswith("str_replace_edit(path, ")
    assert line["run_bash"].startswith("run_bash(command")
    assert line["list_dir"].startswith("list_dir(path)")
    for name, schema in BY_NAME.items():
        params = schema["function"].get("parameters") or {}
        head = line[name].split(" — ", 1)[0]
        assert discovery.line_name(line[name]) == name                               # the name reads back whole
        shown = [part.strip() for part in head.split("(", 1)[1].rstrip(")").split(",") if part.strip()] if "(" in head else []
        for required in params.get("required") or []:
            if required in (params.get("properties") or {}):
                assert required in shown and required + "?" not in shown, (name, required, shown)
        assert "\n" not in line[name]                                                # still one line a tool


def test_every_built_in_tool_is_still_listed_and_the_parts_that_search_are_untouched():
    surface = discovery.surface(CATALOG)
    assert surface.omitted == 0 and len(surface.listed) == len(CATALOG)
    assert sum(len(discovery.catalog_line(s)) + 1 for s in CATALOG) <= discovery.CATALOG_CHARS
    lookup = json.dumps(surface.tools[0])
    assert "required first, optional ones end in ?" in lookup and "write_file(path, content" in lookup
    # the search model reads the name and the one-liner, never the arguments (the owner's design)
    assert all("(" not in tool_text(s["function"]).split(" ")[0] for s in CATALOG)
    assert tool_text(BY_NAME["write_file"]["function"]) == "write or append to a text file"
    # a word search matches names and descriptions, not argument names
    lines, total = discovery.search(CATALOG, "old_string")
    wanted = [s for s in CATALOG if "old_string" in f"{s['function']['name']} {s['function'].get('description') or ''}".lower()]
    assert total == len(wanted)
    found, _ = discovery.search(CATALOG, "write_file")
    assert any(entry.startswith("write_file(path, content") for entry in found)        # and its result carries the arguments


def test_a_name_reads_back_from_any_line_and_the_older_catalog_is_left_alone():
    assert discovery.line_name("plain_tool — does a thing") == "plain_tool"
    assert discovery.line_name("mcp__server__tool(a, b?) — does (a thing) — twice") == "mcp__server__tool"
    assert discovery.line_name("bare") == "bare"
    assert tool_budget_schemas.catalog_line(BY_NAME["write_file"]).startswith("write_file — ")   # DREAM_DISCOVERY_MODE=default: unchanged


def test_the_start_of_a_line_is_the_shape_the_engine_recognises_a_tool_by():
    """The inference engine finds Dream's catalog tools by line start: the exact name, then at once `(` or ` — `
    (its commit cd5b1a6). A line that begins any other way makes it return every catalog call as text."""
    surface = discovery.surface(CATALOG)
    body = surface.tools[0]["function"]["description"].split("Available:\n", 1)[1].splitlines()
    entries = [line for line in body if discovery.is_entry(line)]
    assert len(entries) == len(CATALOG)
    for line, name in zip(entries, surface.listed):
        assert line.startswith(name + "(") or line.startswith(name + " — "), line[:80]
        assert line == line.lstrip()                                               # nothing before the name
    bare = discovery.catalog_line({"function": {"name": "no_words", "description": "",
                                                "parameters": {"type": "object", "properties": {"a": {}}}}})
    assert bare == "no_words(a?)"                                                  # even with nothing to say: name, then (
