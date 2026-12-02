"""DREAM-659 (owner, 2026-11-19): Grok's usage is read and shown; Gemini's usage holds Gemini's limits only.

Model-free: Grok's answer is the shape T3 Code reads (field names, made-up numbers), served by a fake transport."""
import httpx
import pytest

from dream.core import subscription_usage as su
from test_subscription_usage_641 import GROK, _service

MIXED = {"groups": [
    {"displayName": "Gemini Models", "description": "Models within this group: Gemini 4 Neon, Gemini 4 Hydrogen",
     "buckets": [{"bucketId": "gemini-weekly", "window": "weekly", "remainingFraction": 0.75, "resetTime": "2026-11-26T00:00:00Z"}]},
    {"displayName": "Claude and GPT Models", "description": "Models within this group: Claude Sonnet 5.5, GPT-6.2 Sol",
     "buckets": [{"bucketId": "other-weekly", "window": "weekly", "remainingFraction": 0.4, "resetTime": "2026-11-26T00:00:00Z"}]},
    {"displayName": "Premium", "description": "Models within this group: Gemini 4 Hydrogen Deep Think, Claude Opus 5.5",
     "buckets": [{"bucketId": "premium-weekly", "window": "weekly", "remainingFraction": 1, "resetTime": "2026-11-26T00:00:00Z"}]}]}


def test_grok_gives_one_window_for_the_period_with_its_end():
    found = su.parse_grok(GROK)
    window, = found["windows"]
    assert (window["id"], window["label"], window["used_percent"], window["left_percent"]) == ("subscription", "Weekly", 37.5, 62.5)
    assert window["resets_at"] == "2026-11-23T00:00:00+00:00" and window["window_minutes"] == 10080
    assert found["plan"] is None and found["models"] == []


@pytest.mark.parametrize("kind, label", [("USAGE_PERIOD_TYPE_MONTHLY", "Monthly"), ("USAGE_PERIOD_TYPE_OTHER", "Subscription"),
                                         (None, "Subscription")])
def test_grok_names_the_period_it_was_given(kind, label):
    period = {"type": kind, "start": "2026-11-01T00:00:00Z", "end": "2026-12-01T00:00:00Z"}
    window, = su.parse_grok({"config": {"creditUsagePercent": 5, "currentPeriod": period}})["windows"]
    assert window["label"] == label and window["window_minutes"] == 30 * 24 * 60


def test_grok_with_nothing_used_yet_reads_zero_only_for_a_whole_weekly_or_monthly_period():
    period = {"type": "USAGE_PERIOD_TYPE_WEEKLY", "start": "2026-11-16T00:00:00Z", "end": "2026-11-23T00:00:00Z"}
    window, = su.parse_grok({"config": {"currentPeriod": period}})["windows"]
    assert window["used_percent"] == 0.0 and window["left_percent"] == 100.0
    assert su.parse_grok({"config": {"currentPeriod": {**period, "type": "USAGE_PERIOD_TYPE_OTHER"}}})["windows"] == []
    assert su.parse_grok({"config": {"currentPeriod": {**period, "start": None}}})["windows"] == []
    assert su.parse_grok({"config": {"creditUsagePercent": "37"}})["windows"] == []       # a number that is not a number
    assert su.parse_grok({})["windows"] == []
    for answer in (None, [], "text", 7):
        with pytest.raises(ValueError):
            su.parse_grok(answer)


async def test_grok_is_asked_with_its_own_sign_in_and_nothing_that_identifies_the_account_comes_out():
    seen = []
    usage = _service({"cli-chat-proxy.grok.com": (200, GROK)}, seen)
    row = await usage.read("grok")
    assert (row["provider"], row["label"], row["state"]) == ("grok", "Grok", "ready") and len(row["windows"]) == 1
    (method, url, headers), = seen
    assert (method, url) == ("GET", su.GROK_USAGE_URL) and headers["authorization"] == "Bearer token-grok"
    text = str(row)
    assert "SECRET" not in text and "example.test" not in text and "token-" not in text


async def test_a_grok_refusal_over_privacy_mode_says_what_to_do_and_any_other_refusal_is_plain():
    def refusing(body):
        usage = su.SubscriptionUsage(auth=_service({}, []).__dict__["_auth"],
                                     transport=httpx.MockTransport(lambda request: httpx.Response(403, json=body)))
        return usage.read("grok")
    row = await refusing({"error": "forbidden WKE=privacy-mode:legacy"})
    assert row["state"] == "unavailable" and row["error"] == su.GROK_PRIVACY_HINT and row["windows"] == []
    row = await refusing({"error": "forbidden"})
    assert row["state"] == "unavailable" and row["error"] == "The provider did not return usable usage information."
    signed_out = await _service({}, [], signed_out={"grok"}).read("grok")
    assert signed_out["state"] == "signed_out"


# DREAM-834: Dream's own Google sign-in and requests were removed; Gemini runs through Google's own program.
# This was test_gemini_keeps_geminis_own_groups_and_names_gemini_models_only, which read Google's quota answer and
# kept Gemini's own groups. Nothing of Google's is read now, so Gemini's card holds no limits at all.
async def test_gemini_reads_nothing_from_google_even_where_a_service_would_answer():
    seen = []
    row = await _service({"googleapis.com": (200, MIXED)}, seen).read("antigravity")
    assert row["state"] == "unavailable" and row["windows"] == [] and row["models"] == []
    assert seen == []                                                # no request was made, to Google or anyone
    assert not hasattr(su, "parse_antigravity")                      # and nothing is left that reads its answer
