"""DREAM-698: the engine's tested launch for a model fills every field of the load screen it has a value for, with
its reason; without one, Dream says so and keeps its defaults. Model-free: a capability report as the engine prints it."""
from dream.local import model_defaults
from dream.local.model_defaults import NO_TESTED_LAUNCH, recommend

HW = {"devices": [{"integrated": False, "vram_total_mib": 32000}, {"integrated": False, "vram_total_mib": 32000}],
      "ram_total_gb": 128}
TESTED = "docs/MODEL_SETTINGS.md, tested launch 2026-10-18"
LAUNCH = {
    "ctx": {"value": 222222, "why": "the most that fits beside the Q8_0 weights with the request lanes", "source": TESTED},
    "gpus": {"value": 2, "why": "the layer split over both cards", "source": TESTED},
    "parallel": {"value": 8, "why": "request lanes decode together", "source": TESTED},
    "slot_ctx": {"value": 60000, "why": "context of each extra lane; lane 0 keeps the full ctx", "source": TESTED},
    "prefill_chunk": {"value": 2048, "why": "prompt rows read per forward", "source": TESTED},
    "thinking": {"value": True, "why": "the daily mode", "source": TESTED},
    "spec": {"value": True, "why": "the model's own MTP draft head", "source": TESTED},
    "spec_k": {"value": 3, "why": "3 drafted tokens a round", "source": TESTED},
    "int8_kv": {"value": False, "why": "measured slower on this dense model and forces one card and one lane", "source": TESTED},
    "prompt_cache": {"value": True, "why": "later turns reuse the read prompt", "source": "engine default"},
    "repeat_last_n": {"value": 64, "why": "how far back the penalties look", "source": "engine default"},
    "frequency_penalty": {"value": 0, "why": "no card recommends one", "source": "engine default"},
    "seed": {"value": 0, "why": "0 = a new random seed each request", "source": "engine default"},
    "stop": {"value": [], "why": "the chat template ends replies itself", "source": "engine default"},
}


SAMPLING = ["temperature", "top_k", "top_p", "min_p", "repeat_penalty", "repeat_last_n", "presence_penalty",
            "frequency_penalty", "seed", "max_tokens", "stop"]
DEFAULTS = {"temperature": .7, "top_k": 40, "top_p": .95, "min_p": 0., "repeat_penalty": 1., "repeat_last_n": 64,
            "presence_penalty": 0., "frequency_penalty": 0., "seed": 0, "max_tokens": 65000, "stop": [], "threads": 0,
            "prefill_chunk": 512, "parallel": 1, "slot_ctx": 0, "prompt_cache": True, "thinking": True}
MADE = []


def caps(**more):
    """A capability report in the shape the engine prints (as tests/test_load_screen_card.py builds one)."""
    return {"architecture": "qwen35", "supported": True, "max_gpus": 2, "sampling": SAMPLING,
            "load": ["gpus", "ctx", "prefill_chunk", "parallel", "thinking", "slot_ctx", "prompt_cache", "int8_kv",
                     "speculative", "spec_k", "reasoning_effort"],
            "defaults": dict(DEFAULTS), "features": {"prompt_cache": True},
            "reasoning": {"effort_levels": ["low", "medium", "high", "xhigh"], "default_effort": "xhigh",
                          "thinking_description": "on/off; controls model thinking template"}, **more}


def rec(tmp_path, capabilities, hardware=HW):
    from test_model_presets import gguf
    MADE.append(1)
    path = gguf(tmp_path / f"model-{len(MADE)}.gguf", {"general.architecture": "qwen35", "qwen35.context_length": 262144,
                                                        "general.name": "Some Dense Model"})
    return recommend(path, capabilities, hardware=hardware)


def test_every_field_the_engine_tested_is_filled_with_its_reason(tmp_path):
    out = rec(tmp_path, caps(recommended_launch=LAUNCH))
    assert (out["ctx"], out["gpus"]) == (222222, 2)
    options, sources = out["options"], out["sources"]
    wanted = {"parallel": 8, "slot_ctx": 60000, "prefill_chunk": 2048, "thinking": True, "speculative": True, "spec_k": 3,
              "int8_kv": False, "prompt_cache": True, "repeat_last_n": 64, "frequency_penalty": 0, "seed": 0, "stop": []}
    for name, value in wanted.items():
        if name in options:                       # a field this model's screen has
            assert options[name] == value, name
            assert sources[name].startswith("Engine: "), (name, sources[name])
    assert {"parallel", "slot_ctx", "prefill_chunk", "repeat_last_n", "seed", "stop"} <= set(options)
    assert sources["prefill_chunk"] == f"Engine: Prompt rows read per forward ({TESTED})"
    assert sources["ctx"] == f"Engine: The most that fits beside the Q8_0 weights with the request lanes ({TESTED})"
    assert sources["int8_kv" if "int8_kv" in options else "parallel"].startswith("Engine: ")
    assert NO_TESTED_LAUNCH not in out["notes"]
    assert any("tested setting for this model" in note for note in out["notes"])
    assert options["max_tokens"] <= out["ctx"] // 2                  # bounded by the context actually recommended


def test_no_tested_launch_is_said_in_one_line_and_dreams_defaults_stay(tmp_path):
    plain = rec(tmp_path, caps())                                     # an engine older than the key
    null = rec(tmp_path, caps(recommended_launch=None))               # the key, with nothing tested for this model
    for out in (plain, null):
        assert out["notes"][0] == NO_TESTED_LAUNCH and out["ctx"] == 32768
        assert out["sources"]["ctx"].startswith("Dream conservative starting context")
    assert plain["options"] == null["options"]


def test_a_value_the_screen_would_refuse_is_left_out_and_unknown_fields_are_ignored(tmp_path):
    odd = {**LAUNCH, "parallel": {"value": 999, "why": "x", "source": "y"}, "ctx": {"value": "lots"},
           "made_up_field": {"value": 5, "why": "x"}, "seed": "not an object", "spec_k": {"why": "no value"}}
    out = rec(tmp_path, caps(recommended_launch=odd))
    base = rec(tmp_path, caps())
    assert out["options"]["parallel"] == base["options"]["parallel"]  # 999 is outside 1-16: Dream's default stays
    assert not out["sources"]["parallel"].startswith("Engine: ")
    assert out["ctx"] == 32768 and "made_up_field" not in out["options"]
    assert out["options"]["seed"] == base["options"]["seed"] and out["options"]["spec_k"] == base["options"]["spec_k"]
    assert out["options"]["prefill_chunk"] == 2048                    # the good ones still apply


def test_fewer_cards_than_tested_and_dreams_own_fields(tmp_path):
    one_card = {"devices": HW["devices"][:1], "ram_total_gb": 128}
    out = rec(tmp_path, caps(recommended_launch=LAUNCH), hardware=one_card)
    assert out["gpus"] == 1                                           # never more cards than this machine has
    for name, reason in model_defaults.DREAM_REASONS.items():
        if name in out["options"]:
            assert out["sources"][name] == reason
    assert "context_overflow" in out["options"]


def test_a_recommended_reply_limit_is_taken_and_said_when_dream_bounds_it(tmp_path):
    """The engine recommends the model card's answer budget; the screen's own rule keeps a reply to half the context."""
    budget = {"value": 131072, "why": "the model card's answer budget", "source": "https://huggingface.co/Qwen/Qwen3.8-27B"}
    out = rec(tmp_path, caps(recommended_launch={**LAUNCH, "max_tokens": budget}))
    assert out["options"]["max_tokens"] == 111111                       # half of the recommended 222,222 context
    assert out["sources"]["max_tokens"] == ("Engine: The model card's answer budget (https://huggingface.co/Qwen/Qwen3.8-27B)"
                                            "; Dream keeps it to half the context here: 111,111 of the 131,072 recommended")
    roomy = {**LAUNCH, "ctx": {"value": 262144, "why": "x", "source": "y"}, "max_tokens": budget}
    whole = rec(tmp_path, caps(recommended_launch=roomy))
    assert whole["options"]["max_tokens"] == 131072 and "half the context" not in whole["sources"]["max_tokens"]
