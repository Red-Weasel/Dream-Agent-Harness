"""DREAM-207: the other lane-capable engine models -- Qwen3.8-Flash (qwen4exp), the 35B-A3B class (qwen35moe) and
Qwen3.8-27B (qwen35) -- serve lanes like MiMo-V2.6 and DeepSeek-V4.1, from their own launch settings: since the
owner's plan of 2026-10-01 a model's parallel and sub-agent context are the load screen's, saved per model, and the
retired global engine.parallel / engine.slot_ctx no longer replace them. The rails the DREAM-201 gate listed are each
refused or said before anything loads: their lanes need two cards (engine.cpp: qwen4exp time-slices on one card, the
35B class and the 27B split over both), Qwen3.8-Flash's lanes refuse IE_P2P (whatever its value), INT8 KV serves no
lanes on any model, the 27B with --spec (or IE_QWEN35_LANES=0) takes its slower joint-step path, and its extra lanes
hold 65,536 tokens by default where the others hold 32,768. No engine is started: the launchers' heavy steps are the
fixtures of test_parallel_engine_launch.py."""
from __future__ import annotations

import pytest

from dream.desktop import startup
from dream.local import machx, preflight
from dream.local import settings as local_settings
from dream.local import models as local_models
from dream.local.models import DIRECTORY_ARCHITECTURES, LANE_ARCHITECTURES, LANE_IMAGE_ARCHITECTURES

from test_parallel_engine_launch import (MIMO, RETIRED, V41, _clean, _serve_args, _write_global, cli_launch,  # noqa: F401
                                         desktop_launch)

GGUF = ("qwen4exp", "qwen35moe", "qwen35")
STARTS = {"qwen4exp": "Qwen3.8-Flash", "qwen35moe": "The 35B-A3B class", "qwen35": "Qwen3.8-27B"}   # as a sentence starts
LISTED = "MiMo-V2.6, DeepSeek-V4.1, Qwen3.8-Flash, the 35B-A3B class, Qwen3.8-27B and Inkling 2 Mini"  # DREAM-778
GGUF_HINT = ("requests served at once, in lanes; 1–16 (every extra lane reserves VRAM at load on both cards, and a count "
             "that does not fit is refused with the engine's numbers); 2 or more need two cards; images need 1")
NOTE_2 = ("2 lanes: up to 2 requests, the main model's and sub-agents', run at once; lane 2 holds 16,384 tokens (at most "
          "the context); images need 1 lane, so Dream sends none.")
# DREAM-438 (2026-11-14): Qwen3.8-Flash's engine serves images on every lane, as DeepSeek-V4.1's does, so its notice
# and report say so instead of "images need 1 lane".
NOTE_2_IMAGES = NOTE_2.replace("images need 1 lane, so Dream sends none.",
                               "images still work (an image prompt prefills while the other lanes wait); no routing "
                               "profile is recorded (the engine records one at 1 lane only).")


def note_2(architecture):
    return NOTE_2_IMAGES if architecture in LANE_IMAGE_ARCHITECTURES else NOTE_2


@pytest.fixture(autouse=True)
def _no_engine_switches(monkeypatch):
    for name in ("IE_P2P", "IE_QWEN35_LANES", "IE_Q4E_LANES", "IE_Q35MOE_LANES"):
        monkeypatch.delenv(name, raising=False)


def caps(architecture, **features):
    return {"architecture": architecture, "supported": True, "load": ["gpus", "ctx", "parallel"],
            "defaults": {"parallel": 1}, "features": features}


# --- the table, the names and the load screen's controls -------------------------------------------------------------

def test_the_lanes_table_names_the_five_models_and_v41_and_qwen_flash_take_images_on_lanes():
    assert LANE_ARCHITECTURES == ("mimo_v2", "deepseek_v41", "qwen4exp", "qwen35moe", "qwen35", "inkling2_loop")  # DREAM-778
    assert set(DIRECTORY_ARCHITECTURES) <= set(LANE_ARCHITECTURES)
    names = getattr(local_models, "LANE_MODEL_NAMES", None)          # absent before DREAM-207: the test fails, not the import
    assert names and tuple(names) == LANE_ARCHITECTURES and getattr(local_models, "LANE_MODELS_LISTED", None) == LISTED
    assert LANE_IMAGE_ARCHITECTURES == ("deepseek_v41", "qwen4exp", "inkling2_loop")   # DREAM-438, DREAM-771


@pytest.mark.parametrize("architecture", GGUF)
def test_a_gguf_lanes_models_own_control_carries_the_lanes_hint(architecture):
    [control] = [c for c in local_settings.available_controls(caps(architecture)) if c.name == "parallel"]
    assert (control.minimum, control.maximum, control.default) == (1, 16, 1)
    assert control.hint == GGUF_HINT
    assert control.refusal == "parallel must be a whole number from 1 to 16"
    assert local_settings.server_args({"parallel": 16}) == ["--parallel", "16"]
    # MiMo's and V4.1's hints keep the expert-cache words and their own endings
    [mimo] = [c for c in local_settings.available_controls(MIMO) if c.name == "parallel"]
    assert mimo.hint.startswith("requests served at once, in lanes; 1–16 (every extra lane reserves VRAM at load out of "
                                "the expert cache") and mimo.hint.endswith("sub-agent context); images need 1")
    [v41] = [c for c in local_settings.available_controls(V41) if c.name == "parallel"]
    assert v41.hint.endswith("sub-agent context); 2 or more need two cards")
    # GLM keeps the plain control: its engine runs --parallel as turns
    [glm] = [c for c in local_settings.available_controls(caps("glm5next")) if c.name == "parallel"]
    assert glm.hint == "server request slots; 1–16"


@pytest.mark.parametrize("architecture, own", [("mimo_v2", 32768), ("deepseek_v41", 32768), ("qwen4exp", 32768),
                                               ("qwen35moe", 32768), ("qwen35", 65536)])
def test_every_lanes_model_offers_the_sub_agent_context_on_the_load_screen(architecture, own):
    """The owner: [feedback]. The engine advertises --slot-ctx for the 27B
    alone; Dream offers it for every lanes model, right after parallel, default 0 (the engine's own size)."""
    names = [c.name for c in local_settings.available_controls(caps(architecture))]
    assert names[names.index("parallel") + 1] == "slot_ctx"
    [control] = [c for c in local_settings.available_controls(caps(architecture)) if c.name == "slot_ctx"]
    assert control.default == 0 and control.flag == "--slot-ctx"
    assert control.hint == (f"sub-agent context: tokens each lane after the first holds, used with parallel 2 or more; "
                            f"0 = the engine's own ({own:,}); at most the context")
    assert "slot_ctx" not in [c.name for c in local_settings.available_controls(caps("glm5next"))]


# --- a model's own lanes reach its launch; the retired setting changes nothing ---------------------------------------

@pytest.mark.parametrize("architecture", GGUF)
def test_a_gguf_lanes_models_own_parallel_puts_it_on_lanes(architecture):
    options = {"temperature": 0.7, "parallel": 2, "slot_ctx": 16384}
    launched, lanes, note = local_settings.engine_lanes(options, architecture, ctx=32768, gpus=2)
    assert launched == options and lanes == 2 and note == note_2(architecture)
    assert local_settings.lanes_report(2, 2, architecture) == (
        "MachX serving 2 lanes: up to 2 requests run at once"
        + ("" if architecture in LANE_IMAGE_ARCHITECTURES else "; images need 1 lane"))
    assert local_settings.engine_lanes(options, architecture, ctx=32768, gpus=None)[1] == 2     # auto: the engine's
    launched, lanes, note = local_settings.engine_lanes({"parallel": 3}, architecture, ctx=32768, gpus=2)
    assert launched == {"parallel": 3} and lanes == 3 and note.startswith("3 lanes: up to 3 requests")


# (the model's own parallel and sub-agent context) -> the `ie serve` lanes arguments; the retired engine section in the
# file changes none of them.
CASES = [({"parallel": 1}, ["--parallel", "1"]),
         ({"parallel": 1, "slot_ctx": 16384}, ["--parallel", "1"]),
         ({"parallel": 4}, ["--parallel", "4"]),
         ({"parallel": 4, "slot_ctx": 0}, ["--parallel", "4"]),
         ({"parallel": 2, "slot_ctx": 16384}, ["--parallel", "2", "--slot-ctx", "16384"]),
         ({"parallel": 16, "slot_ctx": 4096}, ["--parallel", "16", "--slot-ctx", "4096"])]


def _lanes_args(args):
    i = args.index("--parallel")
    out = args[i:i + 2]
    if "--slot-ctx" in args:
        j = args.index("--slot-ctx")
        out += args[j:j + 2]
    return out


@pytest.mark.parametrize("own, after", CASES)
@pytest.mark.parametrize("architecture", [*GGUF, "mimo_v2"])
@pytest.mark.parametrize("retired", [False, True])
def test_the_launch_is_the_models_own_lanes(monkeypatch, tmp_path, architecture, own, after, retired):
    _write_global(RETIRED if retired else {"version": 1})
    options = {"temperature": 0.7, "top_k": 40, "max_tokens": 16384, **own}
    launched, lanes, note = local_settings.engine_lanes(options, architecture, ctx=32768, gpus=2)
    assert _lanes_args(_serve_args(monkeypatch, tmp_path, launched)) == after
    assert options == {"temperature": 0.7, "top_k": 40, "max_tokens": 16384, **own}   # the caller's dict is not changed
    if own["parallel"] > 1:
        assert lanes == own["parallel"] and note.startswith(f"{lanes} lanes: ")
    else:
        assert lanes is None and note is None and "--slot-ctx" not in _serve_args(monkeypatch, tmp_path, launched)


# --- the rails, before anything loads ------------------------------------------------------------------------------

@pytest.mark.parametrize("architecture", GGUF)
def test_gguf_lanes_on_one_card_are_refused_before_loading(architecture):
    with pytest.raises(ValueError) as refused:
        local_settings.engine_lanes({"parallel": 2}, architecture, ctx=32768, gpus=1)
    # DREAM-207 re-check gate: on auto the engine may put the 35B class and the 27B on one card (the auto sentence says
    # to choose 2), so their way out is 2 GPUs alone; Qwen3.8-Flash takes two cards on auto when there are two.
    choose = "choose 2 GPUs or auto" if architecture == "qwen4exp" else "choose 2 GPUs"
    assert str(refused.value) == (f"{STARTS[architecture]} cannot serve 2 lanes here: its lanes need two cards, and this "
                                  f"launch has 1 GPU; {choose}, or set this model's parallel to 1.")
    assert local_settings.engine_lanes({"parallel": 2}, architecture, ctx=32768, gpus=2)[1] == 2
    assert local_settings.engine_lanes({"parallel": 2}, architecture, ctx=32768, gpus=None)[1] == 2
    # one lane on one card is today's launch, nothing said
    assert local_settings.engine_lanes({"parallel": 1}, architecture, ctx=32768, gpus=1) == ({"parallel": 1}, None, None)


@pytest.mark.parametrize("value", ["1", "", "0"])
def test_qwen4exp_lanes_refuse_ie_p2p_before_loading_whatever_its_value(monkeypatch, value):
    monkeypatch.setenv("IE_P2P", value)
    with pytest.raises(ValueError) as refused:
        local_settings.engine_lanes({"parallel": 2}, "qwen4exp", ctx=32768, gpus=2)
    text = str(refused.value)
    assert text.startswith("Qwen3.8-Flash cannot serve 2 lanes here: IE_P2P is set in Dream's environment")
    assert text.endswith("unset IE_P2P or set this model's parallel to 1.")
    for other in ("qwen35moe", "qwen35", "mimo_v2", "deepseek_v41"):     # the other engines' lanes do not read it
        assert local_settings.engine_lanes({"parallel": 2}, other, ctx=32768, gpus=2)[1] == 2
    monkeypatch.delenv("IE_P2P")
    assert local_settings.engine_lanes({"parallel": 2}, "qwen4exp", ctx=32768, gpus=2)[1] == 2


@pytest.mark.parametrize("architecture", ["qwen35", "qwen4exp", "qwen35moe", "mimo_v2", "deepseek_v41"])
def test_int8_kv_with_lanes_is_refused_before_anything_loads(architecture):
    """Today validate_options refuses INT8 KV with parallel above 1 only inside machx.serve (server_args), past the
    launchers' error handling; the lanes refusal comes first, in the launchers' own words."""
    with pytest.raises(ValueError) as refused:
        local_settings.engine_lanes({"parallel": 2, "int8_kv": True}, architecture, ctx=32768, gpus=2)
    assert str(refused.value).endswith("cannot serve 2 lanes here: INT8 KV cache is on, and the engine serves no lanes "
                                       "with it; turn int8_kv off, or set this model's parallel to 1.")
    # one lane with INT8 KV is today's launch here (its one-GPU rule stays validate_options's)
    assert local_settings.engine_lanes({"parallel": 1, "int8_kv": True}, architecture, ctx=32768, gpus=1) == (
        {"parallel": 1, "int8_kv": True}, None, None)


def test_the_27b_with_speculation_on_gets_the_joint_step_notice(monkeypatch):
    plain = local_settings.engine_lanes({"parallel": 2}, "qwen35", ctx=32768, gpus=2)[2]
    assert plain == NOTE_2.replace("16,384 tokens", "the engine's own 65,536 tokens") and "joint-step" not in plain
    launched, lanes, note = local_settings.engine_lanes({"parallel": 2, "speculative": True, "temperature": 0}, "qwen35",
                                                        ctx=32768, gpus=2)
    assert lanes == 2 and launched == {"parallel": 2, "speculative": True, "temperature": 0}
    assert note == plain + (" Speculation is on, so the engine serves these lanes through its joint-step path (63 "
                            "against 108 tok/s at 16 lanes in the engine's measurements): turn speculation off for "
                            "the lanes path.")
    for value in ("0", "00"):                           # the notice names the value set (DREAM-207 gate, round 3)
        monkeypatch.setenv("IE_QWEN35_LANES", value)
        assert local_settings.engine_lanes({"parallel": 2}, "qwen35", ctx=32768, gpus=2)[2] == plain + (
            f" IE_QWEN35_LANES={value} is set in Dream's environment, so the engine serves these lanes through its "
            "joint-step path.")
    for value in ("1", " 0"):                           # lanes on as the engine reads them: only a leading 0 is off
        monkeypatch.setenv("IE_QWEN35_LANES", value)
        assert local_settings.engine_lanes({"parallel": 2}, "qwen35", ctx=32768, gpus=2)[2] == plain
    # the switch is the 27B's; speculation on another lanes model says nothing more
    note = local_settings.engine_lanes({"parallel": 2, "speculative": True, "temperature": 0}, "qwen4exp", ctx=32768, gpus=2)[2]
    assert "joint-step" not in note


@pytest.mark.parametrize("architecture, variable, says", [("qwen4exp", "IE_Q4E_LANES", "time-slices these requests"),
                                                          ("qwen35moe", "IE_Q35MOE_LANES", "one at a time")])
def test_the_engines_own_lanes_switches_in_dreams_environment_are_said(monkeypatch, architecture, variable, says):
    for value in ("0", "0x"):                           # the notice names the value set (DREAM-207 gate, round 3)
        monkeypatch.setenv(variable, value)
        note = local_settings.engine_lanes({"parallel": 2}, architecture, ctx=32768, gpus=2)[2]
        assert note.startswith(note_2(architecture).replace("16,384 tokens", "the engine's own 32,768 tokens"))
        assert f"{variable}={value} is set in Dream's environment" in note and says in note
    for value in ("1", " 0"):                           # lanes on as the engine reads them: only a leading 0 is off
        monkeypatch.setenv(variable, value)
        assert variable not in local_settings.engine_lanes({"parallel": 2}, architecture, ctx=32768, gpus=2)[2]


def auto_note(lanes: int) -> str:
    return (" GPUs are on auto, so the engine picks the card count by fit, and these lanes need two cards: on one card "
            f"it does not serve them as lanes, while its /props still reports {lanes}; choose 2 GPUs.")


@pytest.mark.parametrize("architecture", ["qwen35moe", "qwen35"])
def test_gpus_on_auto_the_sentence_says_the_engine_picks_the_cards_and_these_lanes_need_two(architecture):
    """DREAM-207 gate, known limit 2: with GPUs on auto the engine places the 35B-A3B class and the 27B by fit; on one
    card it serves them no lanes, and /props total_slots echoes --parallel (engine.hpp: parallel() is the option), so
    neither the one-card rail nor lanes_report can tell. The sentence says so and recommends 2 GPUs; the launch itself
    is the engine's choice, as before, and with 2 GPUs chosen nothing more is said."""
    auto = local_settings.engine_lanes({"parallel": 2}, architecture, ctx=32768, gpus=None)
    two = local_settings.engine_lanes({"parallel": 2}, architecture, ctx=32768, gpus=2)
    assert auto[:2] == two[:2] == ({"parallel": 2}, 2)
    assert auto[2] == two[2] + auto_note(2) and "GPUs are on auto" not in two[2]
    assert local_settings.engine_lanes({"parallel": 3}, architecture, ctx=32768, gpus=None)[2].endswith(auto_note(3))
    assert local_settings.engine_lanes({"parallel": 1}, architecture, ctx=32768, gpus=None) == ({"parallel": 1}, None, None)


def test_the_27b_with_speculation_on_and_gpus_on_auto_says_both_the_joint_step_path_and_the_two_cards():
    """DREAM-207 re-check gate: the auto sentence is not dropped when another notice was said -- the 27B with
    speculation on and GPUs on auto ends with the joint-step notice followed by the auto sentence."""
    note = local_settings.engine_lanes({"parallel": 2, "speculative": True, "temperature": 0}, "qwen35", ctx=32768,
                                       gpus=None)[2]
    assert note.endswith(" Speculation is on, so the engine serves these lanes through its joint-step path (63 against "
                         "108 tok/s at 16 lanes in the engine's measurements): turn speculation off for the lanes path."
                         + auto_note(2))


def test_gpus_on_auto_says_nothing_more_where_the_engine_takes_two_cards_or_dream_holds_them():
    """Qwen3.8-Flash on auto takes two cards when two are there (engine.cpp: min(available, 2)); MiMo-V2.6's and
    DeepSeek-V4.1's cards are the preflight's and the engine's, as before."""
    for architecture in ("qwen4exp", "mimo_v2", "deepseek_v41"):
        assert "GPUs are on auto" not in local_settings.engine_lanes({"parallel": 2}, architecture, ctx=32768,
                                                                     gpus=None)[2], architecture


@pytest.mark.parametrize("off", ["0", "00", "0x"])
def test_ie_p2p_is_not_refused_when_qwen4exp_time_slices_and_the_time_slice_notice_speaks(monkeypatch, off):
    """DREAM-207 gate, known limit 3: with IE_Q4E_LANES starting with 0 the engine keeps the time-sliced path, which runs
    no host handoff, so IE_P2P is no reason to refuse (engine.cpp: the refusal needs n_lanes > 1); the time-slice
    notice is what the launch says. With lanes on, IE_P2P is refused as before."""
    monkeypatch.setenv("IE_P2P", "1")
    monkeypatch.setenv("IE_Q4E_LANES", off)                              # any value starting with 0 (engine.cpp)
    launched, lanes, note = local_settings.engine_lanes({"parallel": 2}, "qwen4exp", ctx=32768, gpus=2)
    assert (launched, lanes) == ({"parallel": 2}, 2)
    assert note.endswith(f"IE_Q4E_LANES={off} is set in Dream's environment, so the engine time-slices these requests "
                         "instead of serving them in lanes.") and "IE_P2P" not in note     # the value set, named
    monkeypatch.setenv("IE_Q4E_LANES", "1")
    with pytest.raises(ValueError, match="unset IE_P2P or set this model's parallel to 1"):
        local_settings.engine_lanes({"parallel": 2}, "qwen4exp", ctx=32768, gpus=2)


def test_ie_p2p_is_still_refused_when_ie_q4e_lanes_only_looks_like_0(monkeypatch):
    """DREAM-207 gate, round 3: the engine reads IE_Q4E_LANES as off only when its first character is 0 (engine.cpp:
    `v && *v == '0'`), so " 0" leaves the lanes on, with their host handoff, which it refuses with IE_P2P. Dream refuses
    that launch too; a value stripped before the check would let it through to the engine's refusal at load. Without
    IE_P2P the lanes are served and no time-slice notice is said."""
    monkeypatch.setenv("IE_P2P", "1")
    monkeypatch.setenv("IE_Q4E_LANES", " 0")
    with pytest.raises(ValueError, match="unset IE_P2P or set this model's parallel to 1"):
        local_settings.engine_lanes({"parallel": 2}, "qwen4exp", ctx=32768, gpus=2)
    monkeypatch.delenv("IE_P2P")
    assert "IE_Q4E_LANES" not in local_settings.engine_lanes({"parallel": 2}, "qwen4exp", ctx=32768, gpus=2)[2]


def test_the_27bs_extra_lanes_default_to_65536_tokens_and_the_others_to_32768():
    assert "lanes 2-3 hold the engine's own 65,536 tokens each" in local_settings.engine_lanes(
        {"parallel": 3}, "qwen35", ctx=131072, gpus=2)[2]
    for architecture in ("qwen4exp", "qwen35moe", "mimo_v2", "deepseek_v41"):
        assert "lanes 2-3 hold the engine's own 32,768 tokens each" in local_settings.engine_lanes(
            {"parallel": 3}, architecture, ctx=131072, gpus=2)[2], architecture


# --- the launchers -----------------------------------------------------------------------------------------------

def _gguf_preflight(monkeypatch):
    """A GGUF model goes through the terminal launcher's live preflight (check_live), not the directory models'
    launch_preflight the fixture replaces: answer "fits" so the launch reaches the lanes step."""
    monkeypatch.setattr(preflight, "check_live",
                        lambda size, gpus: preflight.Preflight(preflight.Verdict.FITS, "fits", should_load=True))


async def test_the_terminal_launcher_starts_a_gguf_lanes_model_on_its_own_lanes_and_refuses_one_card(cli_launch,
                                                                                                    monkeypatch):
    _gguf_preflight(monkeypatch)
    cli_launch.caps = caps("qwen35")
    cli_launch.options = {"temperature": 0.7, "parallel": 2, "slot_ctx": 16384}
    await cli_launch.run()
    assert cli_launch.served == [{"temperature": 0.7, "parallel": 2, "slot_ctx": 16384}]
    assert cli_launch.saved[0]["options"] == {"temperature": 0.7, "parallel": 2, "slot_ctx": 16384}
    assert any(line.startswith("2 lanes: up to 2 requests") for line in cli_launch.lines)
    assert not any("does not apply" in line for line in cli_launch.lines)
    ready = next(line for line in cli_launch.lines if line.startswith("MachX ready"))
    assert ready.endswith("MachX serving 2 lanes: up to 2 requests run at once; images need 1 lane")
    assert cli_launch.errors == [] and len(cli_launch.ran) == 1
    cli_launch.served.clear()
    cli_launch.ran.clear()
    cli_launch.lines.clear()
    cli_launch.gpus = 1                                                            # one card: refused before loading
    await cli_launch.run()
    assert cli_launch.served == [] and cli_launch.ran == []
    [error] = cli_launch.errors
    assert error.startswith("Qwen3.8-27B cannot serve 2 lanes here: its lanes need two cards, and this launch has 1 GPU")


async def test_the_terminal_launcher_launches_a_gguf_model_at_parallel_1_as_today(cli_launch, monkeypatch):
    _gguf_preflight(monkeypatch)
    monkeypatch.setattr(machx, "served_lanes", lambda timeout=3.0: pytest.fail("no /props read at one lane"))
    _write_global(RETIRED)
    cli_launch.caps = caps("qwen4exp")
    await cli_launch.run()
    assert cli_launch.served == [{"temperature": 0.7, "parallel": 1}]
    assert [line for line in cli_launch.lines if line.startswith("MachX ready")] == [
        f"MachX ready · serving MiMo-V2.6-Flash-RL on {machx.BASE_URL}"]
    assert not any("lane" in line for line in cli_launch.lines) and cli_launch.errors == []


async def test_the_desktop_starts_a_gguf_lanes_model_on_its_own_lanes_and_refuses_one_card(desktop_launch, tmp_path):
    desktop_launch.settings = {**desktop_launch.settings, "architecture": "qwen35moe", "capabilities": caps("qwen35moe")}
    selection = desktop_launch.request["selection"]
    desktop_launch.request["selection"] = {**selection, "options": {**selection["options"], "parallel": 2,
                                                                     "slot_ctx": 16384}}
    await startup.run(desktop_launch.request, tmp_path / "status.json")
    assert desktop_launch.served == [{"temperature": 0.7, "parallel": 2, "slot_ctx": 16384}]
    assert desktop_launch.saved[0]["options"] == {"temperature": 0.7, "parallel": 2, "slot_ctx": 16384}
    messages = [message for _, message in desktop_launch.published]
    assert any(m.startswith("2 lanes: up to 2 requests") for m in messages)
    assert "MachX serving 2 lanes" in " ".join(messages)
    desktop_launch.served.clear()
    desktop_launch.request["selection"] = {**desktop_launch.request["selection"], "gpus": 1}
    with pytest.raises(ValueError, match="The 35B-A3B class cannot serve 2 lanes here: its lanes need two cards"):
        await startup.run(desktop_launch.request, tmp_path / "status.json")
    assert desktop_launch.served == []
