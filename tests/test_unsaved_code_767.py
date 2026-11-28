"""DREAM-767 (the engine session, 2026-11-25: a task naming a file often ends with the code in a fenced block in the
reply and no call that saves it -- 10 of 40 held-out failures, with correct code). The follow-through notices it and
says so once; a turn whose call saved the file, a reply without code, or a message naming no file is left alone."""
from __future__ import annotations

import json

import pytest

from test_cache_friendly_head import tool
from test_follow_through_511 import _chat, _notes
from test_schema_deferral import _text_round, _tool_round

pytestmark = pytest.mark.asyncio
CODE = "Here is the corrected file:\n\n```js\nexport const add = (a, b) => a + b;\n```"


async def test_code_left_in_the_reply_is_followed_through_once(tmp_path):
    saved = json.dumps({"path": "solution.mjs", "content": "export const add = (a, b) => a + b;"})
    backend, _ = _chat(tmp_path, [_text_round(CODE), _tool_round("write_file", saved), _text_round("Saved solution.mjs.")],
                       tools=[tool("write_file", "wrote 1 file")])
    events = [ev async for ev in backend.ask("Write the full corrected solution.mjs")]
    assert events[-1].data["subtype"] == "success"
    assert _notes(backend) == ["[Dream] Your turn ended with the code in your reply, but solution.mjs was not saved: "
                               "save it with write_file. If the task is finished, say what is done in one or two lines "
                               "and stop. If you are blocked, say exactly what blocks you. Otherwise make the next tool "
                               "call now."]
    assert [e.data for e in events if e.kind == "assistant_done"][-1] == "Saved solution.mjs."


@pytest.mark.parametrize("prompt, rounds", [
    ("Explain how add works", [_text_round(CODE)]),                                       # no file named
    ("Write the full corrected solution.mjs", [_text_round("Done: nothing needed changing.")]),   # no code in the reply
    ("Write the full corrected solution.mjs",
     [_tool_round("write_file", json.dumps({"path": "src/solution.mjs", "content": "x"})), _text_round(CODE)]),  # saved
])
async def test_left_alone_when_nothing_was_left_unsaved(tmp_path, prompt, rounds):
    backend, _ = _chat(tmp_path, rounds, tools=[tool("write_file", "wrote 1 file")])
    events = [ev async for ev in backend.ask(prompt)]
    assert events[-1].data["subtype"] == "success"
    assert not any("was not saved" in note for note in _notes(backend))
