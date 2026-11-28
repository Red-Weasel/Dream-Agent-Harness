"""Sandman's two tools for the main model (DREAM-739): advice from, and a check by, another of the owner's models.

Neither takes a question. Dream hands the helper the whole conversation (dream.core.sandman), the helper answers in
words and has no tools. Which helper is asked is the owner's list, not the model's choice, unless the owner named
one in words. Whether the owner is asked first is Auto Sandman (dream.core.policy)."""
from __future__ import annotations

from claude_agent_sdk import tool

from .context import bound_context, err, ok

SANDMAN_TOOL_NAMES = frozenset({"sandman_advise", "sandman_verify"})
_HELPER = {"type": "string", "maxLength": 120,
           "description": "Only when the owner named a model to ask (for example \"Grok 4.7\"): that name. "
                          "Leave it out and Dream picks from the owner's helpers."}
_SCHEMA = {"type": "object", "properties": {"helper": _HELPER}, "additionalProperties": False}


async def _call(kind: str, args) -> dict:
    if not isinstance(args, dict) or set(args) - {"helper"}:
        return err("This tool takes no arguments, or only helper (a model's name the owner asked for).")
    helper = args.get("helper")
    if helper is not None and (not isinstance(helper, str) or len(helper) > 120):
        return err("helper is the name of the model the owner asked for, as short text.")
    from ..core.backends.openai_compat import active_worker
    context = bound_context()
    binding = getattr(context, "sandman", None) if context is not None else None
    if binding is None or getattr(context, "bot", None) is not None or active_worker() is not None:
        return err("Sandman belongs to the owner's main conversation; it is not available to a bot or a sub-agent.")
    result = await binding(kind, (helper or "").strip() or None)
    return ok(result["text"])


@tool("sandman_advise",
      "Ask another of the owner's models for advice. It is given this whole conversation automatically (write no "
      "summary and no question), answers in words and cannot run anything. Use it when the owner asks for another "
      "model's advice or opinion, or by yourself when Dream has told you Sandman is on: before committing to an "
      "approach on a long task, when the same error keeps coming back, before changing approach. Takes no arguments; "
      "pass helper only when the owner named the model to ask.", _SCHEMA)
async def sandman_advise(args):
    return await _call("advise", args)


@tool("sandman_verify",
      "Have another of the owner's models check your finished work against what was asked. It is given this whole "
      "conversation automatically, so make the work durable and show its evidence (file contents, test output) "
      "before calling. It answers VERDICT: PASS or VERDICT: NOT YET with what is missing. Use it when the owner asks "
      "for another model to verify or review the work, or by yourself, once, when Dream has told you Sandman is on "
      "and you believe a task is complete. Takes no arguments; pass helper only when the owner named the model.",
      _SCHEMA)
async def sandman_verify(args):
    return await _call("verify", args)


SANDMAN_TOOLS = [sandman_advise, sandman_verify]
