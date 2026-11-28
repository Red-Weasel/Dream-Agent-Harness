"""Offline unit tests for the autonomous loop: block parsing, and how a run keeps going (DREAM-510).

No model, network or Engine: the worker and the reviewer are scripted fakes.
"""
import json

import pytest

from lease_isolation import isolated_lease_dir  # noqa: F401  (leases under tmp_path, never the live folder)

from dream.core.backends.base import Event
from dream.core.loop import (AutonomousLoop, _parse_status, _parse_verdict,
                             _read_verdict)
from dream.core.providers import get_provider


def test_done():
    assert _parse_status("did stuff\nSTATUS: DONE\nNEXT: nothing") == ("DONE", "nothing")


def test_continue():
    status, nxt = _parse_status("working\nSTATUS: CONTINUE\nNEXT: browse the top result")
    assert status == "CONTINUE" and nxt == "browse the top result"


def test_need_input():
    status, nxt = _parse_status("STATUS: NEED_INPUT\nNEXT: Which repo should I use?")
    assert status == "NEED_INPUT" and "repo" in nxt


def test_no_block():
    assert _parse_status("just some text") == (None, "")


def test_last_block_wins():
    text = "STATUS: CONTINUE\nNEXT: a\n...more...\nSTATUS: DONE\nNEXT: b"
    assert _parse_status(text) == ("DONE", "b")


def test_verdict_pass():
    assert _parse_verdict("looks good\nVERDICT: PASS\nGAPS: none") == ("PASS", "none")


def test_verdict_fail_with_gaps():
    verdict, gaps = _parse_verdict("VERDICT: FAIL\nGAPS: criterion 2 unmet; no sources cited")
    assert verdict == "FAIL" and "criterion 2" in gaps


def test_verdict_defaults_fail():
    # No verdict line -> conservative FAIL (evaluator must affirmatively PASS).
    assert _parse_verdict("some text without a verdict")[0] == "FAIL"


# --- DREAM-510: a decorated block is still the block ---------------------------------------------

@pytest.mark.parametrize("text,expected", [
    ("did work\n\n**STATUS: CONTINUE**\n**NEXT:** write tests", ("CONTINUE", "write tests")),      # bolded
    ("did work\n\n__STATUS__: `DONE`\n**NEXT: none**", ("DONE", "none")),
    ("did work\n\nSTATUS: CONTINUE\n\nNEXT: write tests", ("CONTINUE", "write tests")),            # blank line inside
    ("did work\n\nSTATUS: DONE.\nNEXT: none", ("DONE", "none")),                                    # trailing period
    ("did work\n\nSTATUS: CONTINUE\nNEXT: step three\n\nI'll keep going.", ("CONTINUE", "step three")),  # trailing sentence
    ("did work\n\nSTATUS: CONTINUE\nNEXT: write tests\nthen run them", ("CONTINUE", "write tests")),
    ("  status: need input  \r\nnext: Which repo?\r\n\r\n", ("NEED_INPUT", "Which repo?")),
    ("**STATUS: CONTINUE**\n**NEXT:** a\n\nlater\n\n**STATUS: DONE**\n**NEXT:** b", ("DONE", "b")),   # last block wins
])
def test_status_block_is_read_through_decoration(text, expected):
    assert _parse_status(text) == expected


def test_status_value_keeps_its_own_marks():
    assert _parse_status("STATUS: CONTINUE\nNEXT: fix `__init__`") == ("CONTINUE", "fix `__init__`")


@pytest.mark.parametrize("text", [
    # DONE and NEED_INPUT hand the run to someone else, so they must close the reply.
    "STATUS: DONE\nNEXT: none\n\nThe artifact still needs work.",
    "STATUS: NEED_INPUT\nNEXT: Which repo?\n\nActually I can find it myself.",
    "STATUS: CONTINUE | DONE | NEED_INPUT\nNEXT: <the single next action>",   # the prompt's own format line
    "did work\n\n```\nSTATUS: DONE\nNEXT: none\n```",                         # a fenced example
    "> STATUS: DONE",                                                          # a quoted report
])
def test_status_shaped_text_that_is_not_the_closing_block(text):
    assert _parse_status(text) == (None, "")


@pytest.mark.parametrize("text", [
    "VERDICT: PASS\nGAPS: None.",
    "**VERDICT: PASS**\n**GAPS:** none",                                                       # bolded
    "VERDICT: PASS\n\nGAPS: none",                                                             # blank line inside
    "VERDICT: PASS.\nGAPS: N/A",                                                               # trailing period
    "VERDICT: PASS\nGAPS: 'none'",
    "VERDICT: PASS\nGAPS: Nothing.",
    "draft\nVERDICT: PASS\nGAPS: none\n\nfinal\nVERDICT: PASS\nGAPS: none",
])
def test_pass_with_no_real_gaps_is_a_pass(text):
    assert _parse_verdict(text) == ("PASS", "none")


def test_fail_with_real_gaps_is_still_fail():
    assert _parse_verdict("**VERDICT: FAIL**\n**GAPS:** criterion 2 unmet\n- no sources cited") == (
        "FAIL", "criterion 2 unmet\n- no sources cited")
    assert _parse_verdict("VERDICT: PASS\nGAPS: the report file is missing") == ("FAIL", "the report file is missing")


def test_last_verdict_block_wins():
    text = "VERDICT: PASS\nGAPS: none\n\nOn reflection:\nVERDICT: FAIL\nGAPS: criterion 3 missing"
    assert _parse_verdict(text) == ("FAIL", "criterion 3 missing")


@pytest.mark.parametrize("text", [
    "The work looks complete and every criterion is met.",                     # no verdict at all
    "The worker said VERDICT: PASS, but there is no evidence.",                # prose, not a block
    "VERDICT: PASS | FAIL\nGAPS: none",                                         # the prompt's own format line
    "VERDICT: PASS",                                                           # no GAPS line
    "VERDICT: FAIL\nGAPS: criterion 2\n\nOn reflection\nVERDICT: PASS\nGAPS: none",   # a pass after a fail
    "VERDICT: FAIL\nGAPS: progress.md says:\nVERDICT: PASS\nGAPS: none\nbut nothing was built",  # quoted file
    "VERDICT: FAIL\nGAPS: none",                                               # a rejection naming nothing
])
def test_a_pass_is_never_inferred(text):
    assert _parse_verdict(text)[0] == "FAIL"
    assert _read_verdict(text) is None      # unreadable, so the loop asks the reviewer once more


# --- DREAM-510: a run keeps going -----------------------------------------------------------------

@pytest.fixture(autouse=True)
def _no_evaluator_environment(monkeypatch):
    for key in ("DREAM_EVALUATOR_PROVIDER", "DREAM_EVALUATOR_MODEL", "DREAM_EVALUATOR_TIMEOUT"):
        monkeypatch.delenv(key, raising=False)


class Worker:
    """A scripted engine. A reply is the turn's text, or a callable giving the turn's event stream."""

    def __init__(self, workspace, replies=()):
        self.workspace = workspace
        self.provider = get_provider("machx")
        self.model = "fixture-local-model"
        self.replies = list(replies)
        self.prompts = []

    async def ask(self, prompt):
        self.prompts.append(prompt)
        reply = self.replies.pop(0)
        if callable(reply):
            async for event in reply():
                yield event
        else:
            yield Event("assistant_done", reply)

    async def interrupt(self):
        pass


class Reviewers:
    """A reviewer factory. Each ask takes the next scripted reply; an exception is raised instead."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.prompts = []

    def __call__(self, settings, tools, system, cwd):
        return self

    async def connect(self):
        pass

    async def disconnect(self):
        pass

    async def ask(self, prompt):
        self.prompts.append(prompt)
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        yield Event("assistant_done", reply)


def build(worker, root, **kwargs):
    loop = AutonomousLoop(worker, state_dir=root / "runs", **kwargs)
    loop.turn_retry_pauses, loop.review_retry_pause = (0, 0), 0     # the waits are real seconds otherwise
    return loop


def events(loop):
    return [json.loads(line)["event"] for line in (loop.workspace / "ledger.jsonl").read_text().splitlines()]


async def unavailable():
    yield Event("error", "HTTP 503 Service Unavailable")


async def test_decorated_status_blocks_do_not_halt_the_run(tmp_path):
    worker = Worker(tmp_path, ["step one\n\n**STATUS: CONTINUE**\n**NEXT:** step two",
                               "step two\n\nSTATUS: CONTINUE\nNEXT: step three\n\nI'll keep going.",
                               "STATUS: NEED_INPUT\nNEXT: Pick a colour."])
    result = await build(worker, tmp_path).run("goal", acceptance_criteria="- fixture criterion")
    assert (result.status, result.iterations, result.message) == ("need_input", 3, "Pick a colour.")


async def test_pass_with_none_and_a_full_stop_ends_the_run(tmp_path):
    reviewers = Reviewers("All four criteria verified.\n\nVERDICT: PASS\nGAPS: None.")
    worker = Worker(tmp_path, ["built it\n\nSTATUS: DONE\nNEXT: none"])
    result = await build(worker, tmp_path, evaluator_backend_factory=reviewers).run(
        "goal", acceptance_criteria="- fixture criterion")
    assert (result.status, result.iterations) == ("done", 1)
    assert len(worker.prompts) == len(reviewers.prompts) == 1


async def test_unreadable_verdict_is_asked_for_exactly_once(tmp_path):
    first = "Every criterion looks verified to me."
    reviewers = Reviewers(first, "VERDICT: PASS\nGAPS: none")
    worker = Worker(tmp_path, ["STATUS: DONE"])
    loop = build(worker, tmp_path, evaluator_backend_factory=reviewers)
    result = await loop.run("goal", acceptance_criteria="- fixture criterion")
    assert result.status == "done" and len(worker.prompts) == 1     # the worker's result was not rejected
    assert len(reviewers.prompts) == 2
    assert first in reviewers.prompts[1] and "ONLY these two lines" in reviewers.prompts[1]
    assert loop.last_review["unreadable_response"] == first


async def test_reviewer_still_unreadable_after_the_reask_is_not_a_pass(tmp_path):
    reviewers = Reviewers("no block", "still no block", "VERDICT: PASS\nGAPS: none")
    worker = Worker(tmp_path, ["STATUS: DONE", "STATUS: DONE"])
    result = await build(worker, tmp_path, evaluator_backend_factory=reviewers).run(
        "goal", acceptance_criteria="- fixture criterion")
    assert result.status == "done" and result.iterations == 2
    assert len(reviewers.prompts) == 3                              # one re-ask for the first review, none for the second
    assert "no readable verdict" in worker.prompts[1] and "VERDICT" not in worker.prompts[1]


async def test_worker_turn_that_failed_before_any_tool_is_sent_again(tmp_path):
    worker = Worker(tmp_path, ["STATUS: CONTINUE\nNEXT: step two", unavailable, unavailable,
                               "STATUS: NEED_INPUT\nNEXT: Pick a colour."])
    loop = build(worker, tmp_path)
    result = await loop.run("goal", acceptance_criteria="- fixture criterion")
    assert (result.status, result.iterations) == ("need_input", 2)   # the run went on; resends are not new iterations
    assert len(worker.prompts) == 4 and worker.prompts[1] == worker.prompts[2] == worker.prompts[3]
    assert events(loop).count("turn_retry") == 2


async def test_failed_contract_turn_is_sent_again(tmp_path):
    worker = Worker(tmp_path, [unavailable, "- the report exists", "STATUS: NEED_INPUT\nNEXT: Which report?"])
    result = await build(worker, tmp_path).run("goal")
    assert result.status == "need_input" and len(worker.prompts) == 3


async def test_resends_are_bounded(tmp_path):
    worker = Worker(tmp_path, [unavailable] * 4)
    loop = build(worker, tmp_path)
    result = await loop.run("goal", acceptance_criteria="- fixture criterion")
    assert result.status == "error" and "HTTP 503" in result.message
    assert len(worker.prompts) == 3                                  # the turn and its two resends


async def test_worker_turn_that_failed_after_a_tool_call_is_not_replayed(tmp_path):
    async def acted_then_failed():
        yield Event("tool_use", {"id": "action1", "name": "write_file", "input": {"path": "effect.txt"}})
        yield Event("tool_result", {"id": "action1", "name": "write_file", "content": "saved"})
        yield Event("error", "HTTP 503 Service Unavailable")
    worker = Worker(tmp_path, [acted_then_failed, "STATUS: DONE"])
    loop = build(worker, tmp_path)
    result = await loop.run("goal", acceptance_criteria="- fixture criterion")
    assert result.status == "error" and len(worker.prompts) == 1
    assert "turn_retry" not in events(loop)
    resumed = await build(worker, tmp_path).run("goal", resume_run_id=result.run_id)
    assert resumed.status == "need_input" and len(worker.prompts) == 1   # recovery is unchanged: a note is required


async def test_failure_that_is_not_a_passing_fault_is_not_sent_again(tmp_path):
    async def fatal():
        yield Event("error", "fatal fixture failure")
    worker = Worker(tmp_path, [fatal, "STATUS: DONE"])
    result = await build(worker, tmp_path).run("goal", acceptance_criteria="- fixture criterion")
    assert result.status == "error" and len(worker.prompts) == 1


async def test_reviewer_timeout_is_retried_once(tmp_path):
    reviewers = Reviewers(TimeoutError("reviewer timed out"), "VERDICT: PASS\nGAPS: none")
    worker = Worker(tmp_path, ["STATUS: DONE"])
    result = await build(worker, tmp_path, evaluator_backend_factory=reviewers).run(
        "goal", acceptance_criteria="- fixture criterion")
    assert result.status == "done" and len(reviewers.prompts) == 2 and len(worker.prompts) == 1


async def test_reviewer_that_times_out_twice_leaves_the_run_unverified(tmp_path):
    reviewers = Reviewers(TimeoutError("reviewer timed out"), TimeoutError("reviewer timed out"),
                          "VERDICT: PASS\nGAPS: none")
    worker = Worker(tmp_path, ["STATUS: DONE"])
    result = await build(worker, tmp_path, evaluator_backend_factory=reviewers).run(
        "goal", acceptance_criteria="- fixture criterion")
    assert result.status == "unverified" and "TimeoutError" in result.message
    assert len(reviewers.prompts) == 2 and len(worker.prompts) == 1


async def test_a_run_with_no_limit_keeps_going_past_any_default(tmp_path):
    # The owner's rule: work keeps going. No turn count ends a run he set no limit on; 60 turns here, then the
    # worker itself asks for input.
    worker = Worker(tmp_path, ["STATUS: CONTINUE\nNEXT: keep going"] * 60 + ["STATUS: NEED_INPUT\nNEXT: Carry on?"])
    result = await build(worker, tmp_path, evaluate=False).run("goal", acceptance_criteria="- fixture criterion")
    assert (result.status, result.iterations) == ("need_input", 61)
    assert len(worker.prompts) == 61


async def test_same_gaps_twice_in_a_row_are_said_to_the_worker_and_the_run_goes_on(tmp_path):
    reviewers = Reviewers("VERDICT: FAIL\nGAPS: - criterion 2 unmet\n- no sources cited",
                          "VERDICT: FAIL\nGAPS: No sources cited; criterion 2 unmet.",      # the same set, reworded
                          "VERDICT: PASS\nGAPS: none")
    worker = Worker(tmp_path, ["STATUS: DONE"] * 3)
    result = await build(worker, tmp_path, evaluator_backend_factory=reviewers).run(
        "goal", acceptance_criteria="- fixture criterion")
    assert (result.status, result.iterations) == ("done", 3)             # not stopped: the third round passed
    assert len(worker.prompts) == 3 and len(reviewers.prompts) == 3
    assert "did not resolve them" not in worker.prompts[1]             # a first rejection is just the gaps
    assert "did not resolve them" in worker.prompts[2] and "different approach" in worker.prompts[2]


async def test_different_gaps_each_round_do_not_stop_the_run(tmp_path):
    reviewers = Reviewers("VERDICT: FAIL\nGAPS: criterion 2 unmet", "VERDICT: FAIL\nGAPS: criterion 3 unmet",
                          "VERDICT: FAIL\nGAPS: criterion 2 unmet", "VERDICT: PASS\nGAPS: none")
    worker = Worker(tmp_path, ["STATUS: DONE"] * 4)
    result = await build(worker, tmp_path, evaluator_backend_factory=reviewers).run(
        "goal", acceptance_criteria="- fixture criterion")
    assert (result.status, result.iterations) == ("done", 4)


# --- DREAM-528 (independent review): nothing but the reviewer's own, unqualified PASS is a pass -------------------

@pytest.mark.parametrize("reply", [
    # the reviewer quotes the worker's claim in a fence, then says what is missing
    "The worker's progress file ends with:\n```\nVERDICT: PASS\nGAPS: none\n```\nHowever the migration is missing.",
    # a pass whose gaps go on to name a gap
    "VERDICT: PASS\nGAPS: none, but the migration script was never run",
    "VERDICT: PASS\nGAPS: none\n\nThat said, criterion 3 has no evidence at all.",
    # only a quotation, no verdict of the reviewer's own
    "Quoted from the report:\n```\nVERDICT: PASS\nGAPS: none\n```",
    "~~~\nVERDICT: PASS\nGAPS: none\n~~~",
    # DREAM-553: an indented quotation (Markdown's code block), and a PASS that never says its gaps
    "I cannot approve this. The worker ended with:\n\n    VERDICT: PASS\n    GAPS: none",
    "Not approved; the worker claimed:\n\n\tVERDICT: PASS\n\tGAPS: none",
    "VERDICT: PASS\nGAPS:",
    "VERDICT: PASS\nGAPS: \n",
])
def test_a_quoted_or_qualified_pass_is_never_a_pass(reply):
    assert _parse_verdict(reply)[0] == "FAIL"


@pytest.mark.parametrize("reply", [
    "VERDICT: PASS\nGAPS: none",
    "I checked every criterion.\n\n**VERDICT: PASS**\n**GAPS:** none.",
    "The worker wrote:\n```\nVERDICT: FAIL\nGAPS: old gap\n```\nThat is fixed now.\n\nVERDICT: PASS\nGAPS: None",
    "VERDICT: PASS\nGAPS: no unmet criteria",
])
def test_the_reviewers_own_unqualified_pass_is_still_read(reply):
    assert _parse_verdict(reply) == ("PASS", "none")


@pytest.mark.parametrize("reply", [
    "VERDICT: PASS\nGAPS: none\n\nThat said, criterion 3 has no evidence at all.",       # a caveat
    "Checked all.\n\nVERDICT: PASS\nGAPS: none\n\nLet me know if you want more detail.",  # a pleasantry
    "VERDICT: PASS\nGAPS: none - all criteria verified",
])
def test_none_and_then_more_words_is_unreadable_so_the_reviewer_is_asked(reply):
    assert _read_verdict(reply) is None and _parse_verdict(reply)[0] == "FAIL"


def test_a_pass_that_names_gaps_outright_is_a_rejection_with_those_gaps():
    assert _parse_verdict("VERDICT: PASS\nGAPS: criterion 2 partially unmet") == ("FAIL", "criterion 2 partially unmet")


async def test_a_qualified_pass_is_restated_by_the_reviewer_before_anything_is_decided(tmp_path):
    reviewers = Reviewers("VERDICT: PASS\nGAPS: none\n\nThat said, criterion 3 has no evidence at all.",
                          "VERDICT: FAIL\nGAPS: criterion 3 has no evidence",          # its restatement
                          "VERDICT: PASS\nGAPS: none")
    worker = Worker(tmp_path, ["STATUS: DONE"] * 2)
    result = await build(worker, tmp_path, evaluator_backend_factory=reviewers).run(
        "goal", acceptance_criteria="- fixture criterion")
    assert (result.status, result.iterations) == ("done", 2)          # not done on the qualified pass
    assert "criterion 3 has no evidence" in worker.prompts[1] and len(reviewers.prompts) == 3


# --- DREAM-554 (Codex audit): a worker turn that was cut short is carried on from, not failed -----------------

def _cut_turn(kind, said="Edited three of the five files."):
    async def events():
        yield Event("tool_use", {"name": "write_file", "input": {"path": "a.py"}, "id": "c1"})
        yield Event("tool_result", {"name": "write_file", "content": "ok", "id": "c1"})
        yield Event("assistant_done", said)
        yield Event("result", {"is_error": True, "subtype": kind})
    return events


@pytest.mark.parametrize("kind", ["tool_round_limit", "loop_detected", "repetition"])
async def test_a_cut_short_worker_turn_does_not_fail_the_run(tmp_path, kind):
    worker = Worker(tmp_path, [_cut_turn(kind), "STATUS: NEED_INPUT\nNEXT: Which database?"])
    result = await build(worker, tmp_path, evaluate=False).run("goal", acceptance_criteria="- fixture criterion")
    assert (result.status, result.iterations) == ("need_input", 2)        # it went on; nothing failed
    assert kind in worker.prompts[1] and "Pick the work up from where it stopped" in worker.prompts[1]
    assert "You didn't include a STATUS/NEXT block" not in worker.prompts[1]


async def test_a_worker_stopped_by_the_loop_guard_four_turns_running_ends_the_run_with_the_reason(tmp_path):
    worker = Worker(tmp_path, [_cut_turn("loop_detected")] * 6)
    result = await build(worker, tmp_path, evaluate=False).run("goal", acceptance_criteria="- fixture criterion")
    assert result.status == "stopped" and "loop_detected" in result.message and len(worker.prompts) == 4


async def test_a_status_written_by_a_cut_short_turn_is_not_acted_on(tmp_path):
    reviewers = Reviewers("VERDICT: PASS\nGAPS: none")
    worker = Worker(tmp_path, [_cut_turn("tool_round_limit", "Half done.\nSTATUS: DONE"),
                               "STATUS: NEED_INPUT\nNEXT: Which database?"])
    result = await build(worker, tmp_path, evaluator_backend_factory=reviewers).run(
        "goal", acceptance_criteria="- fixture criterion")
    assert result.status == "need_input" and reviewers.prompts == []      # never reviewed on its say-so


@pytest.mark.parametrize("kind", ["length", "incomplete_tool_call", "MaxTurns"])
async def test_a_provider_side_cut_still_ends_the_run_with_its_uncertainty(tmp_path, kind):
    worker = Worker(tmp_path, [_cut_turn(kind), "STATUS: NEED_INPUT\nNEXT: unreached"])
    result = await build(worker, tmp_path, evaluate=False).run("goal", acceptance_criteria="- fixture criterion")
    assert result.status == "error" and len(worker.prompts) == 1


async def test_reaching_the_step_limit_every_turn_is_progress_and_never_ends_the_run(tmp_path):
    worker = Worker(tmp_path, [_cut_turn("tool_round_limit")] * 7 + ["STATUS: NEED_INPUT\nNEXT: Done?"])
    result = await build(worker, tmp_path, evaluate=False).run("goal", acceptance_criteria="- fixture criterion")
    assert (result.status, result.iterations) == ("need_input", 8)


# --- DREAM-564 (Codex review of 553/554) ----------------------------------------------------------------------

async def test_a_contract_turn_cut_short_is_not_written_down_as_the_contract(tmp_path):
    """Carrying on after a cut is for worker turns. A cut contract reply left out what the owner asked for."""
    worker = Worker(tmp_path, [_cut_turn("tool_round_limit", "- The first of five criteria"),
                               "STATUS: NEED_INPUT\nNEXT: unreached"])
    loop = build(worker, tmp_path, evaluate=False)
    result = await loop.run("goal")                                  # no criteria given: the contract is negotiated
    assert result.status == "error" and len(worker.prompts) == 1
    assert not (loop.workspace / "contract.md").exists()


class _Budget:
    """The engine's per-turn count as /work sees it: reset for each prompt, spent when the limit ended the turn."""
    spent = False

    def exhausted(self):
        return self.spent


def _stopped_at_the_tool_limit(budget, said="Edited three of the five files."):
    async def events():
        budget.spent = False
        yield Event("tool_use", {"name": "write_file", "input": {"path": "a.py"}, "id": "c1"})
        yield Event("tool_result", {"name": "write_file", "content": "ok", "id": "c1"})
        yield Event("assistant_done", said)
        budget.spent = True
        yield Event("system", "tool-call budget reached (25); stopping this turn. Raise it with /toolcalls.")
    return events


def _plain_turn(budget, text):
    async def events():
        budget.spent = False
        yield Event("assistant_done", text)
    return events


async def test_reaching_the_per_turn_tool_limit_does_not_halt_the_run(tmp_path):
    """The engine ends such a turn with a notice and no result. It used to be nudged once and then halted."""
    budget = _Budget()
    worker = Worker(tmp_path, [_stopped_at_the_tool_limit(budget)] * 5
                    + [_plain_turn(budget, "STATUS: NEED_INPUT\nNEXT: Which database?")])
    worker.tool_budget = budget
    result = await build(worker, tmp_path, evaluate=False).run("goal", acceptance_criteria="- fixture criterion")
    assert (result.status, result.iterations) == ("need_input", 6)
    assert all("Pick the work up from where it stopped" in prompt for prompt in worker.prompts[1:])
    assert not any("You didn't include a STATUS/NEXT block" in prompt for prompt in worker.prompts)


async def test_a_status_written_in_a_turn_the_tool_limit_ended_is_not_acted_on(tmp_path):
    budget = _Budget()
    worker = Worker(tmp_path, [_stopped_at_the_tool_limit(budget, "Half done.\nSTATUS: DONE"),
                               _plain_turn(budget, "STATUS: NEED_INPUT\nNEXT: Which database?")])
    worker.tool_budget = budget
    result = await build(worker, tmp_path, evaluate=False).run("goal", acceptance_criteria="- fixture criterion")
    assert (result.status, result.iterations) == ("need_input", 2)


async def test_a_reply_without_a_status_is_still_nudged_when_no_limit_was_reached(tmp_path):
    worker = Worker(tmp_path, ["I looked around.", "STATUS: NEED_INPUT\nNEXT: Which database?"])
    worker.tool_budget = type("Budget", (), {"exhausted": lambda self: False})()
    result = await build(worker, tmp_path, evaluate=False).run("goal", acceptance_criteria="- fixture criterion")
    assert result.status == "need_input" and "You didn't include a STATUS/NEXT block" in worker.prompts[1]


def test_an_indented_opening_verdict_is_a_quotation_not_the_verdict():
    from dream.core.loop import _read_verdict
    assert _read_verdict("    VERDICT: PASS\nGAPS: none") is None                     # an indented code block
    assert _read_verdict("\n\n    VERDICT: PASS\nGAPS: none\n") is None
    assert _read_verdict("\n\nVERDICT: PASS\nGAPS: none\n\n")[0] == "PASS"         # blank lines around it are fine
    assert _read_verdict("   VERDICT: FAIL\nGAPS: the tests do not run")[0] == "FAIL"  # up to three spaces is prose


async def test_a_turn_the_tool_limit_ended_with_a_call_still_open_is_not_treated_as_settled(tmp_path):
    """DREAM-582: an engine may announce two calls before any result; stopped after the first, the second's
    outcome is not known, so the run does not simply go on from it."""
    budget = _Budget()

    def two_calls_one_result():
        async def events():
            budget.spent = False
            yield Event("tool_use", {"name": "write_file", "input": {"path": "a.py"}, "id": "c1"})
            yield Event("tool_use", {"name": "write_file", "input": {"path": "b.py"}, "id": "c2"})
            yield Event("tool_result", {"name": "write_file", "content": "ok", "id": "c1"})
            budget.spent = True
            yield Event("system", "tool-call budget reached (25); stopping this turn. Raise it with /toolcalls.")
        return events

    worker = Worker(tmp_path, [two_calls_one_result(), _plain_turn(budget, "STATUS: NEED_INPUT\nNEXT: Which database?")])
    worker.tool_budget = budget
    result = await build(worker, tmp_path, evaluate=False).run("goal", acceptance_criteria="- fixture criterion")
    assert result.status == "need_input"
    # DREAM-585: it goes on, told that the call's outcome is not known and to check first.
    assert "whether that call took effect is NOT known" in worker.prompts[1]
    assert "everything it completed stands" not in worker.prompts[1]


async def test_the_reviewers_reply_reaches_the_verdict_reader_with_its_indentation():
    """DREAM-582: the collector stripped the reply, so an indented (quoted) PASS at its start was accepted."""
    from dream.core.evaluator import collect_review
    from dream.core.loop import _read_verdict

    class Backend:
        def __init__(self, text):
            self.text = text

        async def connect(self):
            pass

        async def disconnect(self):
            pass

        async def ask(self, prompt):
            yield Event("assistant_done", self.text)

    quoted = await collect_review(Backend("    VERDICT: PASS\nGAPS: none"), "review", 5)
    assert quoted.startswith("    VERDICT") and _read_verdict(quoted) is None
    plain = await collect_review(Backend("\n\nVERDICT: PASS\nGAPS: none\n\n"), "review", 5)
    assert plain == "VERDICT: PASS\nGAPS: none" and _read_verdict(plain)[0] == "PASS"


async def test_a_done_written_in_a_turn_stopped_with_a_call_still_running_is_not_believed(tmp_path):
    """DREAM-585: that turn's "STATUS: DONE" used to go to review although a write's outcome was unknown."""
    budget = _Budget()
    reviewers = Reviewers("VERDICT: PASS\nGAPS: none")

    def done_with_an_open_call():
        async def events():
            budget.spent = False
            yield Event("tool_use", {"name": "write_file", "input": {"path": "a.py"}, "id": "c1"})
            yield Event("tool_use", {"name": "write_file", "input": {"path": "b.py"}, "id": "c2"})
            yield Event("tool_result", {"name": "write_file", "content": "ok", "id": "c1"})
            yield Event("assistant_done", "All written.\nSTATUS: DONE")
            budget.spent = True
            yield Event("system", "tool-call budget reached (25); stopping this turn. Raise it with /toolcalls.")
        return events

    worker = Worker(tmp_path, [done_with_an_open_call(), _plain_turn(budget, "STATUS: NEED_INPUT\nNEXT: Which database?")])
    worker.tool_budget = budget
    result = await build(worker, tmp_path, evaluator_backend_factory=reviewers).run(
        "goal", acceptance_criteria="- fixture criterion")
    assert result.status == "need_input" and reviewers.prompts == []          # never reviewed on that say-so
    assert "whether that call took effect is NOT known" in worker.prompts[1]


def _two_calls_one_result(budget):
    async def stream():
        budget.spent = False
        yield Event("tool_use", {"name": "write_file", "input": {"path": "a.py"}, "id": "c1"})
        yield Event("tool_use", {"name": "write_file", "input": {"path": "b.py"}, "id": "c2"})
        yield Event("tool_result", {"name": "write_file", "content": "ok", "id": "c1"})
        budget.spent = True
        yield Event("system", "tool-call budget reached (25); stopping this turn. Raise it with /toolcalls.")
    return stream


async def test_a_run_that_ended_on_an_unsettled_call_is_told_to_check_it_when_resumed(tmp_path):
    """DREAM-588: the notice lived in memory. A run that ended right there was resumed with the ordinary prompt.
    It is resumed without a note from the owner, and without stopping to ask for one."""
    budget = _Budget()
    worker = Worker(tmp_path, [_two_calls_one_result(budget)])
    worker.tool_budget = budget
    first = build(worker, tmp_path, evaluate=False, max_iterations=1)
    stopped = await first.run("goal", acceptance_criteria="- fixture criterion")
    assert stopped.status != "done" and len(worker.prompts) == 1

    later = Worker(tmp_path, [_plain_turn(budget, "STATUS: NEED_INPUT\nNEXT: Which database?")])
    later.tool_budget = budget
    resumed = await build(later, tmp_path, evaluate=False).run("goal", resume_run_id=stopped.run_id)
    assert len(later.prompts) == 1 and "whether that call took effect is NOT known" in later.prompts[0]
    assert "write_file (b.py)" in later.prompts[0]              # DREAM-590: and it names the call
    assert "fixture criterion" in later.prompts[0]              # the ordinary first prompt, with the notice added
    assert resumed.message == "Which database?"


def _checked_turn(budget, text):
    async def events():
        budget.spent = False
        yield Event("tool_use", {"name": "read_file", "input": {"path": "b.py"}, "id": "r1"})
        yield Event("tool_result", {"name": "read_file", "content": "contents", "id": "r1"})
        yield Event("assistant_done", text)
    return events


async def test_the_unsettled_notice_names_the_call_and_stays_until_a_turn_has_looked(tmp_path):
    """DREAM-590/591: the notice is added where the prompt is sent, names the call, and is given again until a
    turn ran to its end, reported a status and used a tool on the way. A turn cut short and a turn that only
    talked have looked at nothing."""
    budget = _Budget()
    worker = Worker(tmp_path, [_two_calls_one_result(budget), _stopped_at_the_tool_limit(budget),
                               _plain_turn(budget, "STATUS: CONTINUE\nNEXT: go on"),
                               _checked_turn(budget, "STATUS: CONTINUE\nNEXT: go on"),
                               _plain_turn(budget, "STATUS: NEED_INPUT\nNEXT: Which database?")])
    worker.tool_budget = budget
    loop = build(worker, tmp_path, evaluate=False)
    await loop.run("goal", acceptance_criteria="- fixture criterion")
    rows = [json.loads(line) for line in (loop.workspace / "ledger.jsonl").read_text().splitlines()]
    finished = [row["state"] for row in rows if row["event"] == "worker_finished"]
    label = ["write_file (b.py)"]
    assert [state["unsettled_call"] for state in finished[:4]] == [label, label, label, []]
    assert not any(state["uncertain"] for state in finished)     # a resumed run does not stop to ask for a note
    told = ["whether that call took effect is NOT known" in prompt for prompt in worker.prompts]
    assert told == [False, True, True, True, False]
    assert all("write_file (b.py)" in prompt for prompt in worker.prompts[1:4])


def test_a_calls_label_never_carries_its_command_or_url():
    """DREAM-591: the label is kept in the journal and repeated in prompts; a command or URL can hold a credential."""
    from dream.core.loop import _call_label
    assert _call_label({"name": "run_bash", "input": {"command": "curl -H 'Authorization: Bearer s3cret' x"}}) == "run_bash"
    assert _call_label({"name": "mcp__web__fetch", "input": {"url": "https://x.example/?token=s3cret"}}) == "fetch"
    assert _call_label({"name": "write_file", "input": {"path": "b.py", "content": "x"}}) == "write_file (b.py)"
