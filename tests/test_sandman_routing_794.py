"""Sandman routes work to the owner's other models (DREAM-794).

Owner, 2026-11-28, describing Dream for its front page: [feedback]. Until this item
it only advised and checked. What must hold:

- with Sandman on, the main model may start a helper agent without naming a model, and Dream picks which of the
  owner's models does that kind of work from HIS list of helpers and their roles, in his order;
- the choice is said, with the rule that made it, to the model and so to the owner;
- the main model is never handed its own work, a helper that is off or cannot answer is never chosen, and a
  review goes by preference to another maker's model;
- with Sandman off, or with nobody to give it to, the model is told so in words it can act on, and naming a
  provider and model works exactly as before."""
import json

import pytest

from dream import config
from dream.core import sandman
from dream.tools.agent_tools import agent_start
from dream.tools.context import ToolContext, bind_context

TABLES = {
    "anthropic": [{"id": "claude-fable-5-2", "label": "Fable 5.2", "efforts": ["low", "high"]},
                  {"id": "claude-haiku-5-5", "label": "Haiku 5.5", "efforts": ["low", "high"]}],
    "codex": [{"id": "gpt-6-astra", "label": "Astra 6", "efforts": ["low", "high"]}],
    "grok": [{"id": "grok-4.7", "label": "Grok 4.7", "efforts": []}],
    "antigravity": [{"id": "gemini-3.1-pro", "label": "Gemini 3.1 Pro", "efforts": []}],
}
SIGNED = {"anthropic", "codex", "grok"}
HELPERS = [{"provider": "anthropic", "model": "claude-fable-5-2", "role": "code", "effort": "high"},
           {"provider": "grok", "model": "grok-4.7", "role": "research"},
           {"provider": "codex", "model": "gpt-6-astra", "role": "review"},
           {"provider": "antigravity", "model": "gemini-3.1-pro", "role": "design"},
           {"provider": "anthropic", "model": "claude-haiku-5-5", "on": False}]


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(sandman, "_models", lambda provider: [dict(row) for row in TABLES.get(provider, [])])
    monkeypatch.setattr(sandman, "_signed_in", lambda provider: provider in SIGNED)
    monkeypatch.setattr(sandman, "_served", lambda: None)
    sandman._SEEN.clear()
    sandman.save(HELPERS)
    return tmp_path / "data"


def chosen(work, main=("machx", "Qwen")):
    row, why, passed = sandman.route(work, main=main)
    return (row["model_label"] if row else None), why, passed


def test_each_kind_of_work_goes_to_the_helper_the_owner_gave_that_role(home):
    assert chosen("research")[:2] == ("Grok 4.7", "your Research helper")
    assert chosen("code")[:2] == ("Fable 5.2", "your Code and engineering helper")
    assert chosen("review")[:2] == ("Astra 6", "your Review and verify helper")
    # his Design helper is signed out: it is passed over, and the reason says so truthfully
    label, why, passed = chosen("design")
    assert label == "Fable 5.2" and passed == ["Gemini 3.1 Pro: gemini is not signed in"]
    assert why == ("your helper for Design, Gemini 3.1 Pro, cannot take it (gemini is not signed in); it is the "
                   "first of your helpers that is ready")


def test_else_his_first_helper_for_anything_else_the_first_that_is_ready_in_his_order(home):
    """Found by the gate: other roles were ranked ahead, so "the first that is ready" was not the first."""
    assert chosen("anything")[:2] == ("Fable 5.2", "your helper for any kind of work, Haiku 5.5, cannot take it (it "
                                                   "is switched off); it is the first of your helpers that is ready")
    sandman.save([{"provider": "grok", "model": "grok-4.7", "role": "research"},
                  {"provider": "codex", "model": "gpt-6-astra", "role": "review"},
                  {"provider": "anthropic", "model": "claude-fable-5-2", "role": "code"}])
    assert chosen("anything")[0] == "Grok 4.7", "the first in his order, whatever its role"
    assert chosen("design")[:2] == ("Grok 4.7", "none of your helpers is set to Design; it is the first of your "
                                                "helpers that is ready")
    sandman.save([{"provider": "codex", "model": "gpt-6-astra", "role": "code"},
                  {"provider": "grok", "model": "grok-4.7", "role": "custom", "custom": "my notes"}])
    assert chosen("research")[0] == "Astra 6", "a custom role is not ranked ahead of his order"
    sandman.save([{"provider": "grok", "model": "grok-4.7", "role": "research"},
                  {"provider": "codex", "model": "gpt-6-astra"}])
    assert chosen("anything")[:2] == ("Astra 6", "it takes any kind of work")
    assert chosen("code")[:2] == ("Astra 6", "none of your helpers is set to Code and engineering; it takes any "
                                             "kind of work")
    assert chosen("something else")[0] == "Astra 6", "a kind Dream does not know is work of no named kind"


def test_the_main_model_is_never_handed_its_own_work_and_the_reason_says_why_its_helper_was_passed(home):
    label, why, _ = chosen("code", main=("anthropic", "claude-fable-5-2"))
    assert label == "Grok 4.7"
    assert why == ("your helper for Code and engineering, Fable 5.2, cannot take it (it is the model that is "
                   "asking); it is the first of your helpers that is ready")
    sandman.save([{"provider": "codex", "model": "gpt-6-astra", "role": "review", "on": False},
                  {"provider": "grok", "model": "grok-4.7", "role": "research"}])
    assert chosen("review")[1].startswith("your helper for Review and verify, Astra 6, cannot take it (it is switched off)")
    # found by the gate, second look: the same truthfulness for work of no named kind
    sandman.save([{"provider": "anthropic", "model": "claude-fable-5-2"},
                  {"provider": "grok", "model": "grok-4.7", "role": "research"}])
    assert chosen("anything", main=("anthropic", "claude-fable-5-2"))[:2] == (
        "Grok 4.7", "your helper for any kind of work, Fable 5.2, cannot take it (it is the model that is asking); "
                    "it is the first of your helpers that is ready")
    # ...and "first" is not said of a helper chosen for being another maker's
    sandman.save([{"provider": "anthropic", "model": "claude-fable-5-2", "role": "code"},
                  {"provider": "codex", "model": "gpt-6-astra", "role": "research"}])
    assert chosen("review", main=("anthropic", "claude-haiku-5-5"))[:2] == (
        "Astra 6", "none of your helpers is set to Review and verify; it is the first of your ready helpers from "
                   "another maker than the model whose work it is")
    sandman.save([{"provider": "anthropic", "model": "claude-haiku-5-5", "on": False}])
    assert chosen("code") == (None, "", [])


def test_a_review_goes_by_preference_to_another_makers_model(home):
    sandman.save([{"provider": "anthropic", "model": "claude-fable-5-2"}, {"provider": "codex", "model": "gpt-6-astra"}])
    assert chosen("review", main=("anthropic", "claude-haiku-5-5"))[0] == "Astra 6"
    assert chosen("code", main=("anthropic", "claude-haiku-5-5"))[0] == "Fable 5.2"


def session(tmp_path, received, main=("machx", "Qwen")):
    async def dispatch(payload):
        received.append(payload)
        if payload["action"] == "lead_model":
            return {"provider": main[0], "model": main[1], "mode": "auto"}
        return {"run_id": payload.get("run_id") or "r" * 32, "state": "queued"}
    return ToolContext(None, None, None, "owner", workspace=tmp_path, session_agents=dispatch)


def said(result):
    return result["content"][0]["text"]


@pytest.mark.asyncio
async def test_an_agent_started_without_a_model_runs_on_the_model_sandman_picks_and_says_so(home, tmp_path):
    sandman.set_on(True)
    received = []
    with bind_context(session(tmp_path, received)):
        result = await agent_start.handler({"prompt": "Find how other parsers handle blank lines.", "template_id": "researcher"})
    assert not result.get("is_error"), said(result)
    started = [p for p in received if p["action"] == "session_agent_start"][0]
    assert (started["provider"], started["model"]) == ("grok", "grok-4.7")
    body = json.loads(said(result))
    assert body["sandman"] == "Sandman gave this to Grok · Grok 4.7: your Research helper."
    assert list(body)[0] == "sandman", "who was chosen is read first"

    received.clear()
    with bind_context(session(tmp_path, received)):
        await agent_start.handler({"prompt": "Fix the off-by-one in load().", "template_id": "software-engineer"})
    started = [p for p in received if p["action"] == "session_agent_start"][0]
    assert (started["provider"], started["model"], started.get("effort")) == ("anthropic", "claude-fable-5-2", "high"), (
        "the helper's own effort, as the owner set it")
    used = sandman.usage_summary()
    assert {row["label"]: row["jobs"] for row in used} == {"Grok 4.7": 1, "Fable 5.2": 1}, "each is counted as a job"


@pytest.mark.asyncio
async def test_a_start_that_never_happened_is_not_counted_as_a_job(home, tmp_path):
    """Found by the gate: the job was counted before the start's own checks and before the agent was started."""
    sandman.set_on(True)
    with bind_context(session(tmp_path, [])):
        for refused in ({"prompt": "x"}, {"prompt": "x", "template_id": "no-such-template"}):
            assert (await agent_start.handler(refused)).get("is_error")

    async def failing(payload):
        if payload["action"] == "lead_model":
            return {"provider": "machx", "model": "Qwen"}
        raise ValueError("the host refused the start")
    with bind_context(ToolContext(None, None, None, "owner", workspace=tmp_path, session_agents=failing)):
        assert (await agent_start.handler({"prompt": "x", "template_id": "researcher"})).get("is_error")
    assert sandman.usage_summary() == []


@pytest.mark.asyncio
async def test_naming_a_model_works_exactly_as_before_and_is_not_routed(home, tmp_path):
    sandman.set_on(True)
    received = []
    args = {"provider": "codex", "model": "gpt-6-astra", "prompt": "Research it.", "template_id": "researcher"}
    with bind_context(session(tmp_path, received)):
        result = await agent_start.handler(args)
    started = [p for p in received if p["action"] == "session_agent_start"][0]
    assert (started["provider"], started["model"]) == ("codex", "gpt-6-astra")
    assert "sandman" not in json.loads(said(result)) and sandman.usage_summary() == []
    with bind_context(session(tmp_path, [])):
        half = await agent_start.handler({"provider": "codex", "prompt": "x", "template_id": "researcher"})
    assert half.get("is_error") and "Missing required agent tool arguments: provider, model" in said(half)


@pytest.mark.asyncio
async def test_with_sandman_off_or_nobody_to_give_it_to_the_model_is_told_what_to_do(home, tmp_path):
    received = []
    with bind_context(session(tmp_path, received)):
        off = await agent_start.handler({"prompt": "Research it.", "template_id": "researcher"})
    assert off.get("is_error") and "Sandman is off" in said(off)
    assert "Missing required agent tool arguments: provider, model" in said(off)
    assert not [p for p in received if p["action"] == "session_agent_start"]

    sandman.set_on(True)
    sandman.save([{"provider": "antigravity", "model": "gemini-3.1-pro", "role": "research"}])
    with bind_context(session(tmp_path, received)):
        nobody = await agent_start.handler({"prompt": "Research it.", "template_id": "researcher"})
    assert nobody.get("is_error") and "Sandman has no other model to give this to right now" in said(nobody)
    assert "Gemini 3.1 Pro: gemini is not signed in" in said(nobody) and "Do the work yourself" in said(nobody)


def test_the_main_model_is_told_that_the_model_may_be_left_to_dream(home):
    sandman.set_on(True)
    note, _ = sandman.model_note("machx", "Qwen", told=None, present=False)
    assert "call agent_start without provider and model: Dream picks the owner's model for that kind of work" in note
    assert "Models that can be asked now: Fable 5.2 (code and engineering)" in note
