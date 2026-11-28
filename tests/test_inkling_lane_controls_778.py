"""DREAM-778 (the engine session, 2026-11-27; the owner couldn't find "Sub-agent context" on Inkling's load screen):
Inkling 2 Mini is a lanes model since DREAM-771/772 (a full-context main lane and sub-agent lanes sized by --slot-ctx).
So the load screen offers it the friendly sub-agent-context and parallel help, and its saved slot_ctx reaches `ie serve`
as --slot-ctx with 2 or more lanes. Model-free."""
from dream.local import models as local_models
from dream.local import settings as local_settings

CAPS = {"architecture": "inkling2_loop", "supported": True, "load": ["gpus", "ctx", "parallel", "slot_ctx"],
        "defaults": {"parallel": 1}, "features": {}}


def test_inkling_is_a_lanes_model_named_for_the_owner():
    assert "inkling2_loop" in local_models.LANE_ARCHITECTURES
    assert local_models.LANE_MODEL_NAMES["inkling2_loop"] == "Inkling 2 Mini"
    assert "inkling2_loop" not in local_models.DIRECTORY_ARCHITECTURES        # resident, not streamed (DREAM-749)


def test_the_load_screen_offers_the_sub_agent_context_right_after_parallel():
    names = [c.name for c in local_settings.available_controls(CAPS)]
    assert names[names.index("parallel") + 1] == "slot_ctx"
    [slot] = [c for c in local_settings.available_controls(CAPS) if c.name == "slot_ctx"]
    assert slot.default == 0 and slot.flag == "--slot-ctx"
    assert slot.hint == ("sub-agent context: tokens each lane after the first holds, used with parallel 2 or more; "
                         "0 = the engine's automatic size; at most the context. The main lane keeps the full context.")
    [parallel] = [c for c in local_settings.available_controls(CAPS) if c.name == "parallel"]
    assert (parallel.minimum, parallel.maximum) == (1, 16)
    assert "the main model keeps the full context" in parallel.hint and "images work on every lane" in parallel.hint
    assert "images need 1" not in parallel.hint        # Inkling takes images on every lane (LANE_IMAGE_ARCHITECTURES)


def test_the_saved_sub_agent_context_reaches_ie_serve_with_two_or_more_lanes():
    options = {"temperature": 0.7, "parallel": 6, "slot_ctx": 66560}
    launched, lanes, note = local_settings.engine_lanes(options, "inkling2_loop", ctx=256000, gpus=2)
    assert launched == options and lanes == 6
    assert local_settings.server_args(launched)[-2:] == ["--slot-ctx", "66560"]
    assert "lanes 2-6 hold 66,560 tokens each" in note and "the main model's and sub-agents', run at once" in note
    assert "images still work" in note                 # LANE_IMAGE_ARCHITECTURES
    assert options == {"temperature": 0.7, "parallel": 6, "slot_ctx": 66560}      # the caller's dict is untouched


def test_one_lane_sends_no_sub_agent_context_and_zero_reads_as_automatic():
    launched, lanes, note = local_settings.engine_lanes({"parallel": 1, "slot_ctx": 66560}, "inkling2_loop",
                                                        ctx=256000, gpus=2)
    assert launched == {"parallel": 1} and lanes is None and note is None
    assert "--slot-ctx" not in local_settings.server_args(launched)
    _, _, note = local_settings.engine_lanes({"parallel": 3}, "inkling2_loop", ctx=256000, gpus=2)
    assert "lanes 2-3 hold the engine's automatic size each" in note
