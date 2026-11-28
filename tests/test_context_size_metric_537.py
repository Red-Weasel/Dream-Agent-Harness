"""DREAM-537: the run summary says how big the conversation is, not only how many tokens the turn spent."""
from types import SimpleNamespace

from dream.telemetry.runtime import RunMeter


def _meter():
    profile = SimpleNamespace(max_run_tokens=None, max_run_seconds=None, max_run_tools=None, max_wall_seconds=None)
    return RunMeter(session_id="s", turn=1, profile=profile)


def test_twelve_requests_on_a_forty_thousand_token_conversation():
    meter = _meter()
    for n in range(12):
        meter.usage({"prompt_tokens": 40_000 + n * 100, "completion_tokens": 50})
    summary = meter.summary()
    assert summary["prompt_tokens"] == sum(40_000 + n * 100 for n in range(12))     # what was spent: 486,600
    assert summary["context_tokens_last"] == 41_100                                # how big the conversation is
    assert summary["context_tokens_peak"] == 41_100


def test_a_compaction_shows_as_a_smaller_last_size_under_the_same_peak():
    meter = _meter()
    for size in (60_000, 90_000, 35_000):
        meter.usage({"prompt_tokens": size, "completion_tokens": 10})
    summary = meter.summary()
    assert (summary["context_tokens_last"], summary["context_tokens_peak"]) == (35_000, 90_000)


def test_a_helpers_request_is_not_the_conversations_size():
    meter = _meter()
    meter.usage({"prompt_tokens": 50_000, "completion_tokens": 10})
    meter.usage({"prompt_tokens": 3_000, "completion_tokens": 10}, phase="context_maintenance")
    assert meter.summary()["context_tokens_last"] == 50_000
