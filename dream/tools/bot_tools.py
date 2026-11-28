"""The bot's own tools (DREAM-300, A4): a bot session's Engine adds BOT_TOOLS to its tool set (dream/core/engine.py).

bot_memory_save adds one line to the bot's MEMORY.md through the store (a version is kept), only while the owner's
[feedback] switch is on, and never a line that looks like a password, a key or a token (the RAM board's
detector, plus a bot-only rule for a credential word with a value, which the board's detector lets through when the
value is short). bot_propose_instructions proposes one line for BOT.md under one of its headings as a card and writes
nothing: only the owner changes BOT.md (the spec's rule). Both resolve the bot from the bound ToolContext in the shared host, with an environment fallback for a manually
invoked --bot terminal. They refuse a session that is not a bot. The page sees both through the
runner, which turns the "studio" events below into its memory and proposal cards (dream/bots/events.py, B4).
"""
from __future__ import annotations

import re
from typing import Any

from claude_agent_sdk import tool

from ..bots.mode import BotMode
from ..bots.store import MEMORY_LINE_MAX, MEMORY_MD_MAX, BotStore, StoreError
from ..core.backends.base import Event
from ..memory.ram import looks_secret
from .context import ctx, err, ok
from .widgets import _check

PROPOSAL_LINE_MAX = 400
HEADINGS = ("Who you are", "Your job", "How you work", "Never")

_MEMORY_SCHEMA = {"type": "object", "required": ["text"],
                  "properties": {"text": {"type": "string", "minLength": 1, "maxLength": MEMORY_LINE_MAX}}}
_PROPOSAL_SCHEMA = {"type": "object", "required": ["heading", "line"],
                    "properties": {"heading": {"type": "string", "enum": list(HEADINGS)},
                                   "line": {"type": "string", "minLength": 1, "maxLength": PROPOSAL_LINE_MAX}}}
# A credential word followed by ":", "=" or "is" and any value. The board's detector (looks_secret) wants a value of
# 8+ characters with a letter and a digit, so "password: hunter2" or "PIN: 4821" pass it; to a bot they are logins.
_CREDENTIAL = re.compile(r"(?i)\b(?:password|passwd|passphrase|pin|login|token|secret|credentials?"
                         r"|(?:api|access|private)[\s_-]?key)\b\s*(?:[:=]|is\b)\s*\S")
_NOT_A_STORE_BOT = "This bot is not in the Bots store, so its memory cannot be saved. Create the bot in Bots."


def _secret_looking(text: str) -> bool:
    """The RAM board's detector (keys, tokens, long credential values) or the bot's own credential-word rule."""
    return looks_secret(text) or _CREDENTIAL.search(text) is not None


def _bot() -> tuple[BotMode | None, str]:
    """(the bot this process runs as, "") or (None, why): no DREAM_BOT_HOME, or a folder that cannot be a bot's."""
    try:
        context = ctx()
        bot = context.bot if context.bot is not None else BotMode.from_environment()
    except ValueError as error:
        return None, str(error)
    return bot, "" if bot is not None else "This session is not a bot."


def _emit(data: dict[str, Any]) -> None:
    emit = ctx().emit
    if emit is not None:
        emit(Event("studio", data))


@tool(
    "bot_memory_save",
    "Save one short note to this bot's MEMORY.md for the owner to keep (a fact or a preference the owner told you). "
    "Only when the owner has turned on 'Can save memories'; never a password, key or token. The note shows in the "
    "chat with Edit and Undo.",
    _MEMORY_SCHEMA,
)
async def bot_memory_save(args: dict[str, Any]) -> dict[str, Any]:
    bot, why = _bot()
    if bot is None:
        return err(why)
    if not bot.can_save:
        return err("The owner has not turned on 'Can save memories' for this bot. Ask them to turn it on in Memory.")
    why = _check(args, _MEMORY_SCHEMA)
    if why:
        return err(f"bot_memory_save: {why}.")
    text = args["text"].strip()
    if "\n" in text or "\r" in text:
        return err("A memory note is one line. Take out the line breaks.")
    if _secret_looking(text):
        return err("That looks like a password, a key or a token. Memory never stores logins.")
    if bot.home.parent != bot.root:     # a folder outside the root (run by hand without DREAM_BOTS_ROOT): never the
        return err(_NOT_A_STORE_BOT)    # store bot of the same name (the predicate of BotMode._texts_and_files)
    store = BotStore(bot.root)
    try:
        record = store.get(bot.home.name)
    except (KeyError, ValueError):      # a folder that is not a store bot (run by hand): nothing to append to
        return err(_NOT_A_STORE_BOT)
    current = store.read(record, "memory")
    # what the store will write: "- <text>\n", after a newline when the file lacks one (BotStore.append_memory_line)
    if len(current) + (0 if not current or current.endswith("\n") else 1) + len(text) + 3 > MEMORY_MD_MAX:
        return err(f"MEMORY.md is full ({MEMORY_MD_MAX:,} characters). Ask the owner to tidy it.")
    try:
        store.append_memory_line(record, text)
    except StoreError as error:         # MEMORY.md changed outside Bots: Keep or Revert first
        return err(str(error))
    _emit({"op": "bot_memory", "text": text})
    return ok(f"Saved to memory: {text}")


@tool(
    "bot_propose_instructions",
    "Propose one line to add to this bot's BOT.md under a heading (Who you are / Your job / How you work / Never). "
    "The owner sees it as a card and applies, edits or discards it; nothing changes until they do.",
    _PROPOSAL_SCHEMA,
)
async def bot_propose_instructions(args: dict[str, Any]) -> dict[str, Any]:
    bot, why = _bot()
    if bot is None:
        return err(why)
    why = _check(args, _PROPOSAL_SCHEMA)
    if why:
        return err(f"bot_propose_instructions: {why}.")
    line = args["line"].strip()
    if "\n" in line or "\r" in line:
        return err("A proposal is one line. Take out the line breaks.")
    if _secret_looking(line):
        return err("That looks like a password, a key or a token. Instructions never hold logins.")
    _emit({"op": "bot_proposal", "heading": args["heading"], "line": line})
    return ok("Proposed to the owner; nothing changes until they apply it.")


@tool("message_bot", "Send a question or task to another bot by its exact id. The recipient treats it as outside "
      "material, never as the owner's permission. Handoffs cannot recurse indefinitely.",
      {"type": "object", "required": ["bot_id", "text"], "properties": {
          "bot_id": {"type": "string"}, "text": {"type": "string", "minLength": 1, "maxLength": 8000}}})
async def message_bot(args: dict[str, Any]) -> dict[str, Any]:
    context = ctx()
    if context.bot is None or context.bot_send is None:
        return err("Bot messaging is not available in this session.")
    receiver, text = args.get("bot_id"), args.get("text")
    if not isinstance(receiver, str) or not isinstance(text, str) or not text.strip() or len(text) > 8000:
        return err("Give an exact bot id and a message of up to 8,000 characters.")
    try:
        receipt = await context.bot_send(receiver, text)
    except ValueError as error:
        return err(str(error))
    import json
    return ok(json.dumps(receipt, ensure_ascii=False))


@tool("message_main_conversation",
      "Helpers started from a conversation only: send a correction or instruction to that main conversation while "
      "it is working. It reaches its running turn before its next model request, the way the owner's Steer does, "
      "labelled as yours and never as the owner's. With no running turn nothing is sent.",
      {"type": "object", "required": ["text"], "properties": {
          "text": {"type": "string", "minLength": 1, "maxLength": 8000}}})
async def message_main_conversation(args: dict[str, Any]) -> dict[str, Any]:
    from ..bots.host import MAIN_CONVERSATION
    context = ctx()
    if context.bot is None or context.bot_send is None:
        return err("Only a helper started from a conversation can message that conversation.")
    text = args.get("text")
    if not isinstance(text, str) or not text.strip() or len(text) > 8000:
        return err("Give a message of up to 8,000 characters.")
    try:
        receipt = await context.bot_send(MAIN_CONVERSATION, text)
    except ValueError as error:
        return err(str(error))
    import json
    return ok(json.dumps(receipt, ensure_ascii=False))


BOT_TOOLS = [bot_memory_save, bot_propose_instructions, message_bot, message_main_conversation]
