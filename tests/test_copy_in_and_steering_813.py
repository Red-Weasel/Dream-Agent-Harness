"""DREAM-813: two things that stopped the owner's inference-engine conversations on 2026-11-29.

1. A copy INTO the project from outside asked for approval in Auto (18 minutes waiting on a copy of /tmp/pr5.diff
   into the project). A plain copy only reads its source, and reading never asks, so it is judged as the write
   inside the project it is. Copying OUT of the project, or moving a file from outside, still asks.
2. "This turn already has 32 steering receipts": a long helper-heavy turn filled its 32 slots with Dream's own
   helper reports and then refused the owner's own message. There is no count limit any more."""
import asyncio
from pathlib import Path

from dream.core import policy
from dream.core.steering import SteeringInbox


def test_a_copy_from_outside_into_the_project_follows_the_mode(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    copy_in = {"files": [{"src": "/tmp/pr5.diff", "dest": ".dream/work/pr5.diff"}]}
    assert policy.decide("copy_files", copy_in, "auto", ws)[0] == "allow"
    assert policy.decide("copy_files", copy_in, "accept-edits", ws)[0] == "allow"
    assert policy.decide("copy_files", copy_in, "ask", ws) == ("ask", "write in workspace")
    assert policy.decide("copy_files", copy_in, "plan", ws)[0] == "deny"


def test_writing_or_deleting_outside_still_asks(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    for call in ({"files": [{"src": "a.txt", "dest": "/tmp/elsewhere/a.txt"}]},           # copies out
                 {"files": [{"src": "/tmp/pr5.diff", "dest": "pr5.diff", "move": True}]},  # deletes outside
                 {"files": [{"src": "/tmp/x", "dest": "x"}, {"src": "y", "dest": "/etc/y"}]},
                 {"files": [{"src": "a\x00", "dest": "b"}]}):                              # unresolvable source
        decision, reason = policy.decide("copy_files", call, "auto", ws)
        assert decision == "ask" and reason.startswith("outside workspace"), call


def test_the_owners_message_is_taken_after_many_dream_notes(tmp_path):
    async def run():
        inbox = SteeringInbox(tmp_path / "turn.steering.json", "s", 1, lambda *a, **k: None)
        for i in range(40):
            await inbox.submit(f"helper report {i}", f"{i:032x}", origin="dream:agent")
        receipt = await inbox.submit("status update?", "f" * 32)
        assert receipt["status"] == "pending" and inbox.waiting()
    asyncio.run(run())
