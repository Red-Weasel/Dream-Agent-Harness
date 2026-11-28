"""DREAM-724 (the owner, 2026-11-21: [feedback]): generation speed and
prefill speed on evaluations, as the engine measured them. Model-free."""
from __future__ import annotations

import json
from pathlib import Path

from dream import deepswe_eval, quiz_eval
from test_deepswe_717 import begin, bench  # noqa: F401

STATIC = Path(deepswe_eval.__file__).resolve().parent / "gui" / "static"


def test_the_engine_s_own_timings_become_the_latest_speeds_and_the_session_s_totals():
    speed = quiz_eval._Speed()
    assert speed.line() == {} and speed.totals() == {}
    speed.add({"pp_n": 1000, "pp_ms": 500.0, "gen_n": 200, "gen_ms": 4000.0, "exact": True, "cached": 4000})
    assert speed.line() == {"speed": {"gen": 50.0, "prefill": 2000, "exact": True}}       # exact: the cached part is already left out
    speed.add({"pp_n": 12, "pp_ms": 9.0, "gen_n": 3, "gen_ms": 90.0, "exact": True})      # nearly all cached, a three-token reply
    assert speed.line() == {"speed": {"gen": 50.0, "prefill": 2000, "exact": True}}       # too small to say anything: the last stand
    speed.add({"pp_n": 3000, "pp_ms": 1000.0, "gen_n": 600, "gen_ms": 6000.0, "exact": True})
    assert speed.line() == {"speed": {"gen": 100.0, "prefill": 3000, "exact": True}}
    # the session's speed is all its tokens over all its time, small requests included
    assert speed.totals() == {"gen_tokens": 803, "gen_seconds": 10.1, "gen_tps": 79.6, "prefill_tokens": 4012,
                              "prefill_seconds": 1.5, "prefill_tps": 2659, "speed_exact": True}


def test_without_engine_timings_the_estimate_leaves_out_the_cached_prompt_and_says_it_is_one():
    speed = quiz_eval._Speed()
    speed.add({"pp_n": 9000, "pp_ms": 2000.0, "gen_n": 100, "gen_ms": 2000.0, "exact": False, "cached": 8000})
    assert speed.line() == {"speed": {"gen": 50.0, "prefill": 500, "exact": False}}
    assert speed.totals()["speed_exact"] is False


def test_numbers_that_are_missing_or_wrong_never_fail_a_session():
    speed = quiz_eval._Speed()
    for bad in (None, {}, {"gen_n": "many", "gen_ms": 1}, {"pp_n": 5, "pp_ms": 0}, {"gen_n": 10, "gen_ms": float("nan")}, "x", 7):
        speed.add(bad)
    assert speed.totals().get("gen_tps", 0) == speed.totals().get("gen_tps", 0)            # whatever it holds, it answers
    assert isinstance(speed.line(), dict)


def test_a_run_whose_runner_did_not_copy_the_speeds_still_shows_them(bench, monkeypatch):
    """The run that was going when this was added: its runner keeps writing its record without the speeds, so they
    are read from each finished task's own result when the run is shown."""
    run, folder = begin(monkeypatch, ["a-go-task", "b-ts-task"], {})
    record = json.loads((folder / "run.json").read_text())
    record["status"] = "done"
    record["tasks"][0].update(state="passed", **{"pass": True}, session="finished")
    record["tasks"][1].update(state="failed", **{"pass": False}, session="finished")
    (folder / "run.json").write_text(json.dumps(record))
    for name, used in (("a-go-task", {"gen_tokens": 6000, "gen_seconds": 100.0, "gen_tps": 60.0, "prefill_tokens": 200000,
                                      "prefill_seconds": 100.0, "prefill_tps": 2000, "speed_exact": True}),
                       ("b-ts-task", {"gen_tokens": 2000, "gen_seconds": 100.0, "gen_tps": 20.0, "tool_calls": 3})):
        record_folder = folder / name / f"{name}__abc" / "agent" / "dream"
        record_folder.mkdir(parents=True)
        (record_folder / "result.json").write_text(json.dumps({"ended": "finished", **used}))
    shown = deepswe_eval.load(run["id"])
    assert shown["tasks"][0]["gen_tps"] == 60.0 and shown["tasks"][0]["prefill_tps"] == 2000
    assert shown["tasks"][1]["gen_tps"] == 20.0 and "prefill_tps" not in shown["tasks"][1]
    assert "tool_calls" not in shown["tasks"][1]                                # only the speeds are read this way
    summary = deepswe_eval.summary(shown)
    assert summary["gen_tps"] == 40.0 and summary["prefill_tps"] == 2000        # 8,000 tokens in 200 s: not the mean of 60 and 20
    assert json.loads((folder / "run.json").read_text())["tasks"][0].get("gen_tps") is None   # the run's own record is not rewritten


def test_the_view_and_both_boxes_know_the_speeds():
    nested, drawer = (STATIC / "nested.js").read_text(), (STATIC / "nested-drawer.js").read_text()
    assert "const sp=d.speed;" in nested and "speedHTML,select," in nested and "N.speedHTML?N.speedHTML(l):''" in drawer
    for name in ("deepswe-eval.js", "quiz-eval.js"):
        text = (STATIC / name).read_text()
        assert "const speed = r =>" in text and "runSpeed(rows)" in text and "speed(r)" in text, name
