"""Session-local action protocol. Completion claims remain separate from evidence checks."""
from __future__ import annotations

from typing import Any, Literal

ActionMode = Literal["auto", "required"]
ACTION_NAMES = frozenset({"action_finish", "action_ask"})
ACTION_INSTRUCTIONS = (
    "Use tools to perform the requested work. When finished, call action_finish alone with your answer, "
    "status completed or blocked, and evidence references. Evidence references are claims, not verification. "
    "If user input is needed, call action_ask alone with a concrete question. Do not mix either terminal "
    "action with other tool calls in the same response. These actions do not execute workspace operations."
)
ACTION_SCHEMAS = [
    {"type": "function", "function": {"name": "action_finish",
     "description": "Finish this turn with an answer and explicit completion or blocker claim. Call alone.",
     "parameters": {"type": "object", "properties": {
         "answer": {"type": "string", "minLength": 1, "maxLength": 32000},
         "status": {"type": "string", "enum": ["completed", "blocked"]},
         "evidence": {"type": "array", "maxItems": 32,
                      "items": {"type": "string", "minLength": 1, "maxLength": 2000}}},
         "required": ["answer", "status", "evidence"], "additionalProperties": False}}},
    {"type": "function", "function": {"name": "action_ask",
     "description": "End this turn to ask the user a concrete question. Call alone.",
     "parameters": {"type": "object", "properties": {
         "question": {"type": "string", "minLength": 1, "maxLength": 8000}},
         "required": ["question"], "additionalProperties": False}}},
]


def _text(value: Any, limit: int) -> bool:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        return False
    try:
        value.encode('utf-8', errors='strict')
    except UnicodeEncodeError:
        return False
    return True


def terminal(name: str, arguments: Any) -> dict[str, Any]:
    """Strict bounded control validation, independent of provider schema enforcement."""
    if name not in ACTION_NAMES or not isinstance(arguments, dict):
        raise ValueError("Invalid action terminal")
    expected = {"question"} if name == "action_ask" else {"answer", "status", "evidence"}
    if set(arguments) != expected:
        raise ValueError("Action terminal has missing or unexpected arguments")
    field, limit = ("question", 8000) if name == "action_ask" else ("answer", 32000)
    value = arguments[field]
    if not _text(value, limit):
        raise ValueError(f"Action {field} must be nonempty text within {limit} characters")
    if name == "action_finish":
        if arguments["status"] not in ("completed", "blocked"):
            raise ValueError("Action finish status must be completed or blocked")
        evidence = arguments["evidence"]
        if (not isinstance(evidence, list) or len(evidence) > 32 or
                any(not _text(item, 2000) for item in evidence)):
            raise ValueError("Action evidence must be at most 32 bounded text references")
    return {"kind": "ask" if name == "action_ask" else "finish", **arguments}
