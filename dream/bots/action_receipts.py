"""Metadata-only receipts around concrete, already-authorized bot handlers.

The host supplies a synchronous durable callback before starting its Engine:
``intent(tool=..., arguments_sha256=...)`` returns a 32-character UUID hex id;
``returned-success/action_id``, ``error/action_id`` and ``interrupted/action_id``
complete that attempt. A successful handler return does not independently verify
an external effect. No arguments, results or exception text cross this interface.

Standalone bot Engines without a host callback retain their existing behavior;
they do not acquire the host's recovery guarantees. Persistence failure latches
this Engine closed for subsequent handler admissions, including other tools.
"""
from __future__ import annotations

import asyncio
import functools
import hashlib
import inspect
import json
import re
from dataclasses import replace

from .recovery import CapacityError


MAX_ARGUMENT_BYTES = 4 * 1024 * 1024
_ACTION_ID = re.compile(r"[0-9a-f]{32}\Z")


class ReceiptPersistenceError(RuntimeError):
    """Execution cannot continue with an incomplete recovery journal."""


class ReceiptCapacityError(ReceiptPersistenceError):
    """Bounded history is full; a terminal write may follow an actual effect."""


def _arguments_digest(arguments: dict) -> str:
    if not isinstance(arguments, dict):
        raise ValueError("Tool arguments must be a JSON object.")
    digest, size = hashlib.sha256(), 0
    try:
        chunks = json.JSONEncoder(sort_keys=True, separators=(",", ":"), allow_nan=False).iterencode(arguments)
        for chunk in chunks:
            encoded = chunk.encode("utf-8")
            size += len(encoded)
            if size > MAX_ARGUMENT_BYTES:
                raise ValueError("Tool arguments exceed the receipt limit.")
            digest.update(encoded)
    except (TypeError, ValueError, RecursionError):
        raise ValueError("Tool arguments must be bounded JSON data.") from None
    return digest.hexdigest()


def _record(engine, callback, event: str, **payload):
    try:
        result = callback(event, **payload)
        if inspect.isawaitable(result):
            if inspect.iscoroutine(result):
                result.close()
            raise TypeError("Action receipt callbacks must persist synchronously.")
        if event == "intent" and (not isinstance(result, str) or not _ACTION_ID.fullmatch(result)):
            raise ValueError("Invalid action receipt acknowledgement.")
        return result
    except CapacityError:
        engine._bot_action_receipt_failed = True
        engine._bot_action_receipt_failure_reason = 'Action history is full. Review this checkpoint before continuing.'
        raise ReceiptCapacityError(engine._bot_action_receipt_failure_reason) from None
    except BaseException as exc:
        # A callback may fail after writing. Never retry its write or assume the
        # previous effect was absent; the host must reconcile the saved intent.
        engine._bot_action_receipt_failed = True
        if not isinstance(exc, Exception):
            raise
        raise ReceiptPersistenceError("Bot action recovery could not be saved. Further actions are blocked.") from None


def wrap_action_receipt(engine, tool):
    """Install inside Engine._wrap_tool so denied calls produce no intent."""
    @functools.wraps(tool.handler)
    async def handler(arguments):
        if getattr(engine, "_bot_action_receipt_failed", False):
            raise ReceiptPersistenceError("Bot action recovery is incomplete. Further actions are blocked.")
        callback = getattr(engine, "_bot_action_receipt", None)
        if callback is None:
            return await tool.handler(arguments)
        action_id = _record(engine, callback, "intent", tool=tool.name,
                            arguments_sha256=_arguments_digest(arguments))
        try:
            result = await tool.handler(arguments)
        except asyncio.CancelledError:
            try:
                _record(engine, callback, "interrupted", action_id=action_id)
            except ReceiptPersistenceError:
                pass  # Preserve cancellation; admission remains latched closed.
            raise
        except BaseException:
            _record(engine, callback, "error", action_id=action_id)
            raise
        failed = not isinstance(result, dict) or bool(result.get("is_error") or result.get("isError"))
        _record(engine, callback, "error" if failed else "returned-success", action_id=action_id)
        return result

    wrapped = replace(tool, handler=handler)
    for key, value in vars(tool).items():
        if key.startswith("_dream_"):
            setattr(wrapped, key, value)
    return wrapped
