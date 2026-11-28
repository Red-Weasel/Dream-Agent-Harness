"""DREAM-771 / DREAM-772 (the engine session, 2026-11-26; the owner: [feedback], [feedback]). Inkling 2 Mini takes images on its lanes when the engine says its vision is ready; the owner's own
conversation asks for the engine's full-context main lane, nothing else does, and an engine without one is sent
nothing new. Model-free."""
import pytest

from dream.core import profiles
from test_schema_deferral import _FakeClient, _backend, _text_round


def test_inkling_2_takes_images_on_lanes_and_other_unnamed_families_still_do_not():
    lanes = {"total_slots": 6}
    assert profiles.lanes_refuse_images(lanes, {"architecture": "inkling2_loop"}) is None
    assert profiles.lanes_refuse_images(lanes, {"architecture": "mimo_v2"}) == 6


def engine(main=256_000, lane=32_768, slots=6, *, owner=True):
    b = _backend()
    b._server_props_model = b.model
    b._server_props = {"total_slots": slots, "slot_ctx": lane, "default_generation_settings": {"n_ctx": main}}
    b.main_lane = owner
    return b


@pytest.mark.parametrize("b, sent", [
    (engine(), True),                                   # the owner's chat, an engine with a main lane
    (engine(owner=False), False),                       # a sub-agent, worker, bot or headless run
    (engine(main=32_768), False),                       # an engine whose lanes are all one size (before the main lane)
    (engine(slots=1, lane=0), False),                   # one lane
])
async def test_only_the_owners_conversation_asks_for_the_main_lane_and_only_where_it_exists(b, sent):
    b._client = _FakeClient([_text_round("ok")])
    [e async for e in b.ask("hello")]
    assert [p.get("ie_lane") for p in b._client.payloads] == (["main"] if sent else [None])


def test_the_owners_chat_turn_marks_its_backend_and_a_headless_or_bot_turn_does_not():
    from pathlib import Path
    source = (Path(__file__).resolve().parents[1] / "dream/core/engine.py").read_text()
    assert ("self.backend.main_lane = getattr(self, 'owner_chat', False) is True and getattr(self, 'bot', None) "
            "is None") in source and "self.backend.main_lane = False" in source
    app = (Path(__file__).resolve().parents[1] / "dream/tui/app.py").read_text()
    assert "self.engine.owner_chat = True" in app
    task_run = (Path(__file__).resolve().parents[1] / "dream/task_run.py").read_text()
    assert "owner_chat" not in task_run
