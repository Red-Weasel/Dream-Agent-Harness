"""An external tool's arguments are checked once per call (DREAM-575, second Codex audit)."""
from dream.core import tool_validation as tv


def test_the_record_matches_only_the_same_schema_and_arguments():
    schema = {"type": "object", "properties": {"q": {"type": "string"}}}
    assert not tv.input_already_checked(schema, {"q": "x"})
    token = tv.mark_checked_input(schema, {"q": "x"})
    try:
        assert tv.input_already_checked(schema, {"q": "x"})
        assert tv.input_already_checked(dict(schema), {"q": "x"})                      # equal, not identical
        assert not tv.input_already_checked(schema, {"q": "y"})                        # other arguments
        assert not tv.input_already_checked({"type": "object"}, {"q": "x"})            # another schema
    finally:
        tv.unmark_checked_input(token)
    assert not tv.input_already_checked(schema, {"q": "x"})                            # gone with the call


def test_arguments_that_cannot_be_serialised_are_never_recorded_as_checked():
    schema = {"type": "object"}
    token = tv.mark_checked_input(schema, {"q": float("nan")})
    try:
        assert not tv.input_already_checked(schema, {"q": float("nan")})
    finally:
        tv.unmark_checked_input(token)


async def test_the_record_travels_into_a_task_started_during_the_call():
    import asyncio
    schema = {"type": "object"}
    token = tv.mark_checked_input(schema, {"a": 1})
    try:
        assert await asyncio.create_task(asyncio.sleep(0, result=None)) is None
        assert await asyncio.create_task(_check(schema))
    finally:
        tv.unmark_checked_input(token)


async def _check(schema):
    return tv.input_already_checked(schema, {"a": 1})
