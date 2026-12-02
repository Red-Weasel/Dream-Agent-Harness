"""DREAM-641 (owner, 2026-11-19): real usage and what is left, for each signed-in subscription.

Model-free: the three providers' answers are the shapes observed on 2026-11-19 (field names and made-up numbers),
served by a fake transport. Nothing that identifies an account may come out the other end.
"""
import json

import httpx
import pytest

from dream.core import subscription_usage as su

CLAUDE = {"five_hour": None, "seven_day": {"utilization": 31.0, "resets_at": "2026-11-21T20:59:59.666254+00:00"},
          "seven_day_opus": {"utilization": 12.5, "resets_at": "2026-11-21T20:59:59+00:00"}, "seven_day_sonnet": None,
          "extra_usage": {"is_enabled": False}, "limits": [{"kind": "weekly_all", "percent": 31}]}
CHATGPT = {"user_id": "user-SECRET", "account_id": "acct-SECRET", "email": "someone@example.test", "plan_type": "pro",
           "rate_limit": {"allowed": True, "limit_reached": False,
                          "primary_window": {"used_percent": 19, "limit_window_seconds": 604800, "reset_at": 1795325904},
                          "secondary_window": None},
           "model_usage": {"gpt-6-astra": {"available": True}, "gpt-old": {"available": False}}}
GOOGLE = {"groups": [
    {"displayName": "Gemini Models", "description": "Models within this group: Gemini 4 Neon, Gemini 4 Hydrogen",
     "buckets": [{"bucketId": "gemini-weekly", "window": "weekly", "remainingFraction": 0.92, "resetTime": "2026-11-26T00:52:53Z"},
                 {"bucketId": "gemini-5h", "window": "5h", "remainingFraction": 0.5, "resetTime": "2026-11-19T19:39:20Z"}]},
    {"displayName": "Gemini 4 Carbon", "buckets": [{"bucketId": "gemini-carbon-weekly", "window": "weekly",
                                                   "remainingFraction": 1, "disabled": True}]}]}


GROK = {"config": {"creditUsagePercent": 37.5, "currentPeriod": {
    "type": "USAGE_PERIOD_TYPE_WEEKLY", "start": "2026-11-16T00:00:00Z", "end": "2026-11-23T00:00:00Z"}},
        "email": "someone@example.test", "userId": "user-SECRET"}


def test_claude_windows_are_percent_used_with_their_reset():
    found = su.parse_anthropic(CLAUDE)
    assert [(w["id"], w["label"], w["used_percent"], w["left_percent"]) for w in found["windows"]] == [
        ("seven_day", "Weekly", 31.0, 69.0), ("seven_day_opus", "Weekly · Opus", 12.5, 87.5)]
    assert found["windows"][0]["resets_at"].startswith("2026-11-21T20:59:59") and found["windows"][0]["window_minutes"] == 10080
    assert all(w["group"] == "" for w in found["windows"])            # Claude's limits are not in families


def test_chatgpt_gives_the_plan_the_window_and_the_models_usable_now():
    found = su.parse_codex(CHATGPT)
    assert found["plan"] == "pro" and found["models"] == ["gpt-6-astra"] and found["limit_reached"] is False
    window, = found["windows"]
    assert (window["label"], window["used_percent"], window["window_minutes"]) == ("Weekly", 19.0, 10080)
    assert window["resets_at"] == "2026-11-22T05:38:24+00:00"


def test_google_buckets_become_windows_and_a_disabled_family_is_left_out():
    found = su.parse_antigravity(GOOGLE)
    assert [(w["id"], w["group"], w["label"], w["used_percent"]) for w in found["windows"]] == [
        ("gemini-weekly", "Gemini Models", "Weekly", 8.0), ("gemini-5h", "Gemini Models", "5-hour", 50.0)]
    assert found["windows"][0]["models"] == "Gemini 4 Neon, Gemini 4 Hydrogen"


@pytest.mark.parametrize("parse", [su.parse_anthropic, su.parse_codex, su.parse_antigravity])
@pytest.mark.parametrize("answer", [None, [], "text", 7])
def test_an_answer_that_is_not_an_object_is_refused(parse, answer):
    with pytest.raises(ValueError):
        parse(answer)


def test_numbers_that_are_not_numbers_make_no_window():
    assert su.parse_anthropic({"seven_day": {"utilization": "31"}, "five_hour": {"utilization": float("nan")}})["windows"] == []
    assert su.parse_codex({"rate_limit": {"primary_window": {"used_percent": True}}})["windows"] == []
    assert su.parse_antigravity({"groups": [{"buckets": [{"bucketId": "x", "remainingFraction": "1"}]}]})["windows"] == []


def _service(answers, seen, signed_out=()):
    def handler(request):
        seen.append((request.method, str(request.url), dict(request.headers)))
        for needle, (status, body) in answers.items():
            if needle in str(request.url):
                return httpx.Response(status, json=body)
        return httpx.Response(404, json={})

    async def auth(provider):
        if provider in signed_out:
            from dream.core.account_model_catalog import SignedOut
            raise SignedOut("no sign-in")
        credential = type("Credential", (), {"access": "token-" + provider, "account": None, "project": "proj-1"})()
        return "identity", None, credential, credential.access

    return su.SubscriptionUsage(auth=auth, transport=httpx.MockTransport(handler))


# DREAM-833: this was test_all_four_are_read_and_nothing_that_identifies_an_account_comes_out. Gemini runs through
# Google's own program, so Dream asks Google nothing for it: its row says so, and the other three are read as before.
async def test_three_are_read_gemini_asks_google_nothing_and_nothing_that_identifies_an_account_comes_out():
    seen = []
    usage = _service({"api.anthropic.com": (200, CLAUDE), "chatgpt.com": (200, CHATGPT),
                      "daily-cloudcode-pa": (200, GOOGLE), "//cloudcode-pa": (200, {"groups": []}),
                      "cli-chat-proxy.grok.com": (200, GROK)}, seen)
    rows = await usage.read_all()
    assert [(row["provider"], row["state"]) for row in rows] == [
        ("anthropic", "ready"), ("codex", "ready"), ("antigravity", "unavailable"), ("grok", "ready")]
    text = json.dumps(rows)
    assert "SECRET" not in text and "example.test" not in text and "token-" not in text and "proj-1" not in text
    assert all(set(row) == {"provider", "label", "state", "error", "plan", "windows", "models", "limit_reached", "checked_at"}
               for row in rows)
    asked = sorted(url.split("/")[2] for _, url, _ in seen)
    assert asked == ["api.anthropic.com", "chatgpt.com", "cli-chat-proxy.grok.com"]     # no request to Google at all
    assert all(headers["authorization"].startswith("Bearer token-") for _, _, headers in seen)
    google = next(row for row in rows if row["provider"] == "antigravity")
    assert google["windows"] == [] and "Antigravity program" in google["error"]


async def test_a_signed_out_or_refusing_provider_is_said_and_the_others_still_answer():
    seen = []
    usage = _service({"api.anthropic.com": (403, {"error": "no"}),
                      "daily-cloudcode-pa": (200, GOOGLE), "//cloudcode-pa": (500, {}),
                      "cli-chat-proxy.grok.com": (200, GROK)}, seen, signed_out={"codex"})
    rows = {row["provider"]: row for row in await usage.read_all()}
    assert rows["codex"]["state"] == "signed_out" and rows["codex"]["windows"] == []
    assert rows["anthropic"]["state"] == "unavailable" and rows["anthropic"]["error"]
    # DREAM-833: Gemini's usage is shown by Google's own program; Dream asks Google nothing for it. The provider
    # that "still answers" here is Grok now (it was Gemini).
    assert rows["antigravity"]["state"] == "unavailable" and rows["antigravity"]["windows"] == []
    assert "Antigravity program" in rows["antigravity"]["error"]
    assert not any("cloudcode-pa" in url for _, url, _ in seen)
    assert rows["grok"]["state"] == "ready" and len(rows["grok"]["windows"]) == 1
    assert not any("chatgpt.com" in url for _, url, _ in seen)          # nothing is asked without a sign-in


async def test_a_reading_is_reused_for_a_minute_and_a_refresh_asks_again():
    seen, now = [], [100.0]
    usage = _service({"api.anthropic.com": (200, CLAUDE)}, seen)
    usage._clock = lambda: now[0]
    await usage.read("anthropic")
    await usage.read("anthropic")
    assert len(seen) == 1
    await usage.read("anthropic", force=True)
    now[0] += su.MAX_AGE + 1
    await usage.read("anthropic")
    assert len(seen) == 3
    with pytest.raises(ValueError):
        await usage.read("someone-else")
