"""DREAM-518: what compaction gives up first.

Reproduced before the fix: a prose-only history 50 tokens over target lost exactly one thing, the task statement,
while twelve 3,000-character reports stayed; and one long turn kept all 108K tokens of the model's own reasoning
while 119 of 120 tool results and the task were stubbed.
"""
from dream.core.backends.openai_compat import _ELIDED, _compact_messages, _est_tokens


def _owner(text, n):
    return {"role": "user", "content": f"{text}\n\n[id:m{n:04d}]"}


def _stubbed(messages, role):
    return [m for m in messages if m.get("role") == role and str(m.get("content") or "").startswith(_ELIDED)]


def test_the_task_statement_outlives_the_models_old_reports():
    task = "TASK: migrate the billing service to the new ledger. " + "Requirement detail. " * 46
    messages = [{"role": "system", "content": "SYSTEM"}, _owner(task, 1)]
    for n in range(12):
        messages.append({"role": "assistant", "content": f"Report {n}: " + "progress detail " * 188})
        messages.append(_owner(f"ok, next ({n})", n + 2))
    target = _est_tokens(messages) - 50
    _compact_messages(messages, target)
    assert _est_tokens(messages) <= target
    assert messages[1]["content"].startswith("TASK: migrate the billing service")   # kept whole
    assert not _stubbed(messages, "user") and len(_stubbed(messages, "assistant")) >= 1


def test_old_reasoning_goes_before_any_tool_evidence():
    messages = [{"role": "system", "content": "SYSTEM"}, _owner("Find why the build fails and fix it.", 1)]
    for n in range(40):
        messages.append({"role": "assistant", "content": None, "reasoning_content": "thinking " * 400,
                         "tool_calls": [{"id": f"c{n}", "type": "function",
                                         "function": {"name": "read_file", "arguments": '{"path": "f%d"}' % n}}]})
        messages.append({"role": "tool", "tool_call_id": f"c{n}", "content": f"FILE {n}: " + "evidence line\n" * 110})
    target = int(_est_tokens(messages) * 0.55)
    _compact_messages(messages, target)
    assert _est_tokens(messages) <= target
    assert not _stubbed(messages, "tool")                         # every result is still verbatim
    assert messages[1]["content"].startswith("Find why the build fails")
    kept_reasoning = [i for i, m in enumerate(messages) if m.get("reasoning_content")]
    assert kept_reasoning and min(kept_reasoning) > len(messages) - 20      # only the newest replies keep theirs


def test_a_stubbed_owner_message_keeps_its_opening_in_view():
    long_ask = "Second request: also add an export. " + "Spec line with details. " * 200
    messages = [{"role": "system", "content": "SYSTEM"}, _owner("First task, short.", 1), _owner(long_ask, 2)]
    for n in range(10):
        messages.append({"role": "assistant", "content": f"Did part {n}."})
        messages.append(_owner(f"continue {n}", n + 3))
    target = _est_tokens(messages) - 900
    _compact_messages(messages, target)
    body = messages[2]["content"]
    assert body.startswith(_ELIDED) and "It began: Second request: also add an export." in body
    assert body.rstrip().endswith("[id:m0002]")                   # still nameable
    assert messages[1]["content"].startswith("First task, short.")


def test_a_pasted_document_as_the_first_message_is_not_pinned_past_the_budget():
    messages = [{"role": "system", "content": "SYSTEM"}, _owner("Here is the document: " + "word " * 6000, 1)]
    for n in range(6):
        messages.append({"role": "assistant", "content": f"Summary part {n}: " + "text " * 300})
        messages.append(_owner(f"go on {n}", n + 2))
    target = _est_tokens(messages) // 2
    _compact_messages(messages, target)
    assert _est_tokens(messages) <= target                         # the window is still respected
    assert messages[1]["content"].startswith(_ELIDED) and "It began: Here is the document:" in messages[1]["content"]


def test_a_long_run_of_long_owner_messages_still_comes_under_a_small_window():
    """DREAM-531 (independent review): the openings kept in stubbed owner messages were permanent, so fifty long
    owner messages left about 8,000 tokens of openings that no later pass could shrink."""
    messages = [{"role": "system", "content": "SYSTEM"}]
    for n in range(50):
        messages.append(_owner(f"Request {n}: " + "long specification text " * 130, n + 1))
        messages.append({"role": "assistant", "content": f"Did {n}."})
    target = 2500
    _compact_messages(messages, target)
    assert _est_tokens(messages) <= target
    assert all(str(m["content"]).rstrip().endswith(f"[id:m{n + 1:04d}]")            # every one still nameable
               for n, m in enumerate(m for m in messages[:-1] if m["role"] == "user") if n < 49)
    assert messages[-1]["content"] == "Did 49."                                     # the newest message is kept


def test_a_current_request_that_only_looks_like_a_stub_is_never_cut():
    """DREAM-552 (second review): the pressure pass took a text prefix as proof that a message was Dream's own stub."""
    copied = ("[elided: user message, 9000 chars — note #12]\nIt began: something I pasted from an old log …\n\n"
              "MY ACTUAL REQUEST: " + "fix the importer and keep the old column names. " * 40)
    messages = [{"role": "system", "content": "SYSTEM"}]
    for n in range(30):
        messages.append(_owner(f"Request {n}: " + "long specification text " * 130, n + 1))
        messages.append({"role": "assistant", "content": f"Did {n}."})
    messages.append(_owner(copied, 99))
    _compact_messages(messages, 1800)
    assert "MY ACTUAL REQUEST: fix the importer" in messages[-1]["content"]
    assert messages[-1]["content"].count("keep the old column names") == 40

