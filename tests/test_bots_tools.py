"""The bot's own tools (DREAM-300, A4): bot_memory_save adds one line to the bot's MEMORY.md through the store, only
while "Can save memories" is on and never a line that looks like a secret; bot_propose_instructions emits a proposal
card and writes nothing. Both read the bot from the runner's environment at call time, so a session without
DREAM_BOT_HOME is refused as "not a bot".

Model-free and display-free: the handlers are called directly inside a bound ToolContext whose `emit` collects the
events (the funnel the runner reads); nothing starts a CLI, a model or a server. The bots root is the conftest's tmp
root (`_isolate_bots`)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from dream import config
from dream.bots.mode import ASKED_READERS, EXCLUDED_TOOLS
from dream.bots.store import MEMORY_MD_MAX, BotStore
from dream.core import policy
from dream.tools import registry
from dream.tools.bot_tools import BOT_TOOLS, HEADINGS, MEMORY_LINE_MAX, PROPOSAL_LINE_MAX, bot_memory_save, bot_propose_instructions
from dream.tools.context import ToolContext, bind_context
from dream.tools.widgets import _check

NAMES = {"bot_memory_save", "bot_propose_instructions"}


def _text(result: dict) -> str:
    return result["content"][0]["text"]


@pytest.fixture
def scout(tmp_path, monkeypatch):
    """A store bot "Scout" and the runner's bot variables (plan section 5; DREAM_BOTS_ROOT is the conftest's), with
    "Can save memories" off as for every new bot, inside a bound tool context that collects the emitted events."""
    store = BotStore()
    bot = store.create("Scout", "# Scout\n\n## Never\n- Guess a price.\n", "claude")
    monkeypatch.setenv("DREAM_BOT_HOME", str(bot.home()))
    monkeypatch.setenv("DREAM_BOT_NAME", bot.name)
    monkeypatch.delenv("DREAM_BOT_CAN_SAVE", raising=False)
    events: list = []
    context = ToolContext(store=None, working=None, browser=None, session_id="bot-test",  # type: ignore[arg-type]
                          workspace=bot.work(), emit=events.append)
    with bind_context(context):
        yield SimpleNamespace(store=store, bot=bot, home=bot.home(), memory=bot.home() / "MEMORY.md",
                              instructions=bot.home() / "BOT.md", events=events)


async def test_memory_save_refuses_without_switch_and_saves_with_it(scout, monkeypatch):
    for off in (None, "0"):     # absent (a bot run by hand) and the runner's "0" (launch_environment, canSave off)
        if off is None:
            monkeypatch.delenv("DREAM_BOT_CAN_SAVE", raising=False)
        else:
            monkeypatch.setenv("DREAM_BOT_CAN_SAVE", off)
        res = await bot_memory_save.handler({"text": "Lists use the template"})
        assert res.get("is_error") and "turned on 'Can save memories'" in _text(res) and "Memory" in _text(res)
    assert scout.memory.read_text() == "" and scout.store.versions(scout.bot, "memory") == [] and scout.events == []
    monkeypatch.setenv("DREAM_BOT_CAN_SAVE", "1")
    res = await bot_memory_save.handler({"text": "  Lists use the template  "})
    assert not res.get("is_error") and _text(res).startswith("Saved to memory:")
    assert scout.memory.read_text().endswith("- Lists use the template\n")
    assert [v["text"] for v in scout.store.versions(scout.bot, "memory")] == [""]
    assert [(e.kind, e.data) for e in scout.events] == [("studio", {"op": "bot_memory", "text": "Lists use the template"})]
    # the card's Undo (B4) removes the line by the event's text, which is the note without the "- " marker
    assert scout.store.remove_memory_line(scout.bot, scout.events[0].data["text"]) is True
    assert scout.memory.read_text() == ""


async def test_memory_save_refuses_secrets_and_bad_lines(scout, monkeypatch):
    monkeypatch.setenv("DREAM_BOT_CAN_SAVE", "1")
    # the RAM board's detector (dream.memory.ram.looks_secret: a credential value of 8+ letters and digits, a GitHub
    # token, a key= value) and the bot's own rule on top of it (a credential word with ":", "=" or "is" and any value),
    # which catches the brief's "password: hunter2" and the plain phrasings the board's value rule lets through
    for secret in ("password: hunter2", "password: hunter2hunter2", "the token is ghp_" + "A1" * 18, "api_key=sk-" + "x1" * 12,
                   "my password is hunter2hunter2", "wifi password: correcthorsebattery", "PIN: 4821",
                   "the login is sam / Hunter22!", "API key = abc"):
        res = await bot_memory_save.handler({"text": secret})
        assert res.get("is_error") and "looks like a password" in _text(res) and "never stores logins" in _text(res), secret
    for bad in ("two\nlines", "cr\rhere", "", "   ", "\n"):
        res = await bot_memory_save.handler({"text": bad})
        assert res.get("is_error"), repr(bad)
    res = await bot_memory_save.handler({"text": "x" * (MEMORY_LINE_MAX + 1)})
    assert res.get("is_error") and str(MEMORY_LINE_MAX) in _text(res)
    for malformed in ({}, {"text": 5}, {"text": None}):
        res = await bot_memory_save.handler(malformed)
        assert res.get("is_error"), malformed
    assert scout.memory.read_text() == "" and scout.store.versions(scout.bot, "memory") == [] and scout.events == []
    # a credential word without a value is prose, not a login: the rule stops at the phrasings above
    res = await bot_memory_save.handler({"text": "Owner prefers a password manager"})
    assert not res.get("is_error") and scout.memory.read_text() == "- Owner prefers a password manager\n"


async def test_memory_cap(scout, monkeypatch):
    monkeypatch.setenv("DREAM_BOT_CAN_SAVE", "1")
    scout.store.save(scout.bot, "memory", "x" * (MEMORY_MD_MAX - 10))      # no newline at the end: the store adds one
    before = scout.memory.read_bytes()
    res = await bot_memory_save.handler({"text": "too much now"})
    assert res.get("is_error") and "full" in _text(res) and "8,000" in _text(res)
    assert scout.memory.read_bytes() == before and scout.events == []
    res = await bot_memory_save.handler({"text": "y" * 6})                 # "\n- yyyyyy\n" lands exactly on the cap
    assert not res.get("is_error") and len(scout.memory.read_text()) == MEMORY_MD_MAX
    res = await bot_memory_save.handler({"text": "z"})
    assert res.get("is_error") and "full" in _text(res) and len(scout.memory.read_text()) == MEMORY_MD_MAX
    assert len(scout.events) == 1
    # a MEMORY.md changed outside Bots (Keep / Revert pending): the store refuses the line and the tool says so
    scout.store.save(scout.bot, "memory", "- kept\n")
    scout.memory.write_text("- edited by hand\n")
    res = await bot_memory_save.handler({"text": "after the hand edit"})
    assert res.get("is_error") and "Keep or Revert" in _text(res)
    assert scout.memory.read_text() == "- edited by hand\n" and len(scout.events) == 1


async def test_propose_emits_a_card_and_writes_nothing(scout):
    before = scout.instructions.read_bytes()
    res = await bot_propose_instructions.handler({"heading": "Never", "line": " Skip chains with more than five locations. "})
    assert not res.get("is_error") and _text(res) == "Proposed to the owner; nothing changes until they apply it."
    assert [(e.kind, e.data) for e in scout.events] == [
        ("studio", {"op": "bot_proposal", "heading": "Never", "line": "Skip chains with more than five locations."})]
    assert scout.instructions.read_bytes() == before and scout.store.versions(scout.bot, "instructions") == []
    assert scout.memory.read_text() == "" and scout.store.versions(scout.bot, "memory") == []
    # an unknown heading is refused by the schema (the SDK validates against it) and by the handler (the local
    # backend does not), as are a line with breaks, a blank or long one, a secret and a missing field
    schema = bot_propose_instructions.input_schema
    assert schema["properties"]["heading"]["enum"] == list(HEADINGS) == ["Who you are", "Your job", "How you work", "Never"]
    assert _check({"heading": "Extras", "line": "x"}, schema) and not _check({"heading": "Your job", "line": "x"}, schema)
    for bad in ({"heading": "Extras", "line": "x"}, {"heading": "never", "line": "x"}, {"heading": "Never", "line": "two\nlines"},
                {"heading": "Never", "line": ""}, {"heading": "Never", "line": "x" * (PROPOSAL_LINE_MAX + 1)},
                {"heading": "Never", "line": "password: hunter2hunter2"}, {"heading": "Never", "line": "password: hunter2"},
                {"heading": "Never", "line": "the login is sam / Hunter22!"}, {"line": "x"}, {"heading": "Never"}, {}):
        res = await bot_propose_instructions.handler(bad)
        assert res.get("is_error"), bad
    assert len(scout.events) == 1 and scout.instructions.read_bytes() == before


async def test_not_a_bot_session(scout, monkeypatch, tmp_path):
    monkeypatch.setenv("DREAM_BOT_CAN_SAVE", "1")
    memory, instructions = scout.memory.read_bytes(), scout.instructions.read_bytes()
    monkeypatch.delenv("DREAM_BOT_HOME")
    for call in (bot_memory_save.handler({"text": "Lists use the template"}),
                 bot_propose_instructions.handler({"heading": "Never", "line": "Guess a price."})):
        res = await call
        assert res.get("is_error") and "not a bot" in _text(res)
    monkeypatch.setenv("DREAM_BOT_HOME", str(tmp_path / "gone"))     # a folder that cannot be a bot's: the mode's words
    res = await bot_memory_save.handler({"text": "Lists use the template"})
    assert res.get("is_error") and "does not exist" in _text(res)
    assert scout.memory.read_bytes() == memory and scout.instructions.read_bytes() == instructions
    assert scout.store.versions(scout.bot, "memory") == [] and scout.events == []


async def test_memory_save_refuses_a_home_outside_the_store(tmp_path, monkeypatch):
    """A bot run by hand without DREAM_BOTS_ROOT (BotMode then accepts any folder; dream/bots/mode.py) from a folder
    named like a store bot: the note never lands in the store bot's MEMORY.md (writes into other bots' homes are
    denied), and the hand-run folder is not written either. The root is $XDG_DATA_HOME/dream/bots, inside tmp_path."""
    monkeypatch.delenv("DREAM_BOTS_ROOT")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    store = BotStore()
    bot = store.create("Scout", "# Scout\n", "claude")
    assert bot.home() == tmp_path / "xdg" / "dream" / "bots" / "scout"
    elsewhere = tmp_path / "elsewhere" / "scout"
    (elsewhere / "work").mkdir(parents=True)
    (elsewhere / "MEMORY.md").write_text("- Own note\n")
    monkeypatch.setenv("DREAM_BOT_HOME", str(elsewhere))
    monkeypatch.setenv("DREAM_BOT_CAN_SAVE", "1")
    events: list = []
    context = ToolContext(store=None, working=None, browser=None, session_id="bot-test",  # type: ignore[arg-type]
                          workspace=elsewhere / "work", emit=events.append)
    with bind_context(context):
        res = await bot_memory_save.handler({"text": "Hand-run note"})
    assert res.get("is_error") and "not in the Bots store" in _text(res)
    assert (bot.home() / "MEMORY.md").read_text() == "" and (elsewhere / "MEMORY.md").read_text() == "- Own note\n"
    assert store.versions(bot, "memory") == [] and events == []


def test_policy_class_is_memory(tmp_path):
    for name in NAMES:
        assert policy.capability(name) == policy.MEMORY
        assert policy.capability(f"mcp__{config.MCP_SERVER_NAME}__{name}") == policy.MEMORY
        assert name in policy.builtin_names()
        for mode in policy.MODES:       # the session's own mind: free in every mode, plan included
            assert policy.decide(name, {"text": "x"}, mode, tmp_path) == ("allow", "")


def test_bot_tools_reach_a_bot_engines_registry(tmp_path, monkeypatch):
    (tmp_path / "custom").mkdir()
    monkeypatch.setattr(config, "CUSTOM_TOOLS_DIR", tmp_path / "custom")    # never the owner's custom tools
    assert {t.name for t in BOT_TOOLS} == {"bot_memory_save", "bot_propose_instructions", "message_bot",
                                           "message_main_conversation"}
    # the build a bot Engine makes (dream/core/engine.py: BOT_TOOLS in extra_tools, the bot's exclusions and asked readers)
    built = registry.build(extra_tools=list(BOT_TOOLS), exclude=EXCLUDED_TOOLS, ask_readers=ASKED_READERS)
    assert NAMES <= set(built["names"]) and built["custom_names"] == [] and not EXCLUDED_TOOLS & set(built["names"])
    assert {config.tool_id(name) for name in NAMES} <= set(built["exempt_tool_ids"])     # pre-approved, like remember
    plain = registry.build()
    assert not NAMES & set(plain["names"])
